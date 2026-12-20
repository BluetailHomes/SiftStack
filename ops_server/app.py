"""Fly ops server: Google Chat acquisitions teammate + internal job trigger.

Routes
  GET  /health      liveness/readiness (no secrets, safe to expose)
  POST /chat        Google Chat app webhook (two-way teammate, CEO-1218-SATSETUP)
  POST /run         internal job trigger (X-Ops-Token header), runs a named job

The Chat teammate (69 build + 75 brain):
  * DataSift-aware; labels every claim FACT / SELLER-SAID / ESTIMATE / MISSING.
  * Never invents comps / values / repairs / history.
  * Notes-only writes at launch (e8 R-Chat-write); the webhook itself never
    writes to DataSift — it answers in Chat. Record writes go through the Q:/A:
    job path, gated by RUN_AGAINST_SELLERS.
  * Two-way: Rahaf sends a question, gets substantive context-aware guidance.

Brain text loads from OPS_BRAIN_PATH (75's private brain, baked/mounted at deploy
— never committed to the public repo). Without it, the server refuses to answer
substantively rather than inventing.

Request verification: Google Chat sends a signed bearer JWT. Set
CHAT_PROJECT_NUMBER (and CHAT_VERIFY=1) to verify it on Saturday. Until then a
shared secret (CHAT_SHARED_SECRET) gates the endpoint so it is never open.
No secret is ever logged.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.request
from pathlib import Path

from flask import Flask, jsonify, request

from job_runner import RUN_AGAINST_SELLERS, run_job
from logging_config import get_logger, log_event, new_run_id
from openrouter_client import (AI_UNAVAILABLE_MSG, AITimeout, AIUnavailable,
                               CallCapReached, OpenRouterClient, SpendCapReached)
from teammate import build_messages, retrieve_context

LOG = get_logger("ops.app")
app = Flask(__name__)

_BRAIN_CACHE: dict[str, str] = {}


def _normalize_brain(text: str) -> str:
    """Match Path.read_text universal-newline behavior so the sha256 is stable
    no matter whether the brain arrives via file or base64 env (CRLF -> LF)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def brain() -> str:
    # Preferred delivery: base64 in OPS_BRAIN_B64 (staged as a Fly secret at
    # deploy). Keeps 75's private brain out of the public repo and the image,
    # and never writes a brain file to disk. Falls back to OPS_BRAIN_PATH.
    b64 = os.environ.get("OPS_BRAIN_B64", "")
    if b64:
        key = "b64:" + hashlib.sha256(b64.encode("utf-8")).hexdigest()[:16]
        if key not in _BRAIN_CACHE:
            try:
                raw = base64.b64decode(b64, validate=True)
                _BRAIN_CACHE[key] = _normalize_brain(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                log_event(LOG, "brain_b64_decode_failed")
                _BRAIN_CACHE[key] = ""
        return _BRAIN_CACHE[key]
    path = os.environ.get("OPS_BRAIN_PATH", "")
    if path and path not in _BRAIN_CACHE:
        p = Path(path)
        _BRAIN_CACHE[path] = (
            _normalize_brain(p.read_text(encoding="utf-8")) if p.exists() else ""
        )
    return _BRAIN_CACHE.get(path, "")


def brain_sha256() -> str:
    """First 12 hex chars of the loaded brain's sha256, or "" if no brain.

    Lets the 16:30 report confirm the deployed brain is byte-for-byte 75's final
    file (e8 item 3a): /health prints this and 75 compares it to
    `sha256sum chat_brain_75.md`.
    """
    text = brain()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# Brain-missing is a deploy/config fault, not a model outage. Fire ONE alert to
# the Acquisitions Space per process so a wired-up but brain-less server is seen
# fast, without spamming the Space on every Chat request.
_BRAIN_ALERT_SENT = False


def _acq_alert(text: str) -> None:
    """Post one line to the Acquisitions Space webhook if wired; never raises.

    Reads GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL ONLY (e8, 2026-12-19) so an ops
    alert never lands in the texting Space (GOOGLE_CHAT_WEBHOOK_URL).
    """
    url = os.environ.get("GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL", "")
    if not url:
        return
    try:
        data = json.dumps({"text": text}).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "SiftStack ops_server/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as e:  # noqa: BLE001 - alerting must never crash a request
        log_event(LOG, "acq_alert_failed", error=type(e).__name__)


def _orc() -> OpenRouterClient:
    return OpenRouterClient()


# --------------------------------------------------------------- /health
@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "bluetail-ops",
        "brain_loaded": bool(brain()),
        "brain_sha256": brain_sha256(),  # first 12 hex; must match 75's file
        "run_against_sellers": RUN_AGAINST_SELLERS,  # False until Saturday
        "openrouter_key": bool(os.environ.get("OPENROUTER_API_KEY")),
        "datasift_key": bool(os.environ.get("REISIFT_API_KEY")),
    })


# ----------------------------------------------------------------- /chat
# Kaycie configured this app as a Google Chat app with a "common HTTP endpoint
# URL" and NO "Authentication Audience" field — that is the Workspace add-on
# HTTP style (verified against Google docs 2026-12-19, CEO-1219-SATSETUP). For
# that config Google signs each request with a standard OIDC ID token, NOT the
# classic chat@system self-signed JWT. Verified against
# https://developers.google.com/workspace/chat/verify-requests-from-chat :
#   * iss   = https://accounts.google.com (enforced by verify_oauth2_token)
#   * aud   = the exact HTTP endpoint URL we configured (CHAT_ENDPOINT_URL)
#   * email = service-<project#>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com
#             (the Chat app's per-project add-on service account), email_verified
# The classic chat@system / aud=project-number token is NEVER sent for this
# config, so we do not accept it. Real two-way Chat REQUIRES this JWT path — Chat
# cannot send a custom X-Chat-Secret header. The shared-secret path only gates
# synthetic/test callers before CHAT_VERIFY is on, so the endpoint is never open.
_ADDON_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


def _addon_sa_email(project_number: str) -> str:
    """The add-on service-account email Google signs this config's token with."""
    return f"service-{project_number}@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"


def _chat_auth_decision(*, verify_flag: bool, auth_header: str,
                        x_chat_secret: str, shared_secret: str,
                        endpoint_url: str, project_number: str,
                        jwt_verifier) -> bool:
    """Pure gate logic (no Flask, unit-testable).

    * CHAT_VERIFY on  -> require a valid Google OIDC ID token (aud == endpoint
      URL, email == the add-on service account). The shared secret is NOT
      accepted in this mode; a real Chat caller cannot send one, so accepting
      it would be a bypass.
    * CHAT_VERIFY off -> shared-secret gate only, so the endpoint is never open.
    """
    if verify_flag:
        if not endpoint_url or not project_number:
            return False
        return bool(jwt_verifier(auth_header, endpoint_url,
                                 _addon_sa_email(project_number)))
    if not shared_secret:
        return False
    return x_chat_secret == shared_secret


def _verify_chat_request() -> bool:
    return _chat_auth_decision(
        verify_flag=os.environ.get("CHAT_VERIFY") == "1",
        auth_header=request.headers.get("Authorization", ""),
        x_chat_secret=request.headers.get("X-Chat-Secret", ""),
        shared_secret=os.environ.get("CHAT_SHARED_SECRET", ""),
        endpoint_url=os.environ.get("CHAT_ENDPOINT_URL", ""),
        project_number=os.environ.get("CHAT_PROJECT_NUMBER", ""),
        jwt_verifier=_verify_google_jwt)


def _verify_google_jwt(auth_header: str, endpoint_url: str,
                       allowed_email: str) -> bool:
    """Verify the add-on OIDC ID token: Google signature + iss (both done by
    verify_oauth2_token, which pins Google's OAuth2 certs and accepts only
    accounts.google.com), audience == our exact endpoint URL, not expired, email
    == the add-on service account, and email_verified.

    verify_oauth2_token takes the audience itself; we do NOT pass a certs_url
    (that is the classic chat@system path only). Imported lazily so the rest of
    the app (and the shared-secret path) never depends on google-auth. Any
    failure -> False (fail closed). On a 401 we log only the reason and the
    claim NAMES / iss / aud / email — never the token or any message text."""
    if not auth_header.lower().startswith("bearer "):
        log_event(LOG, "chat_jwt_denied", reason="no_bearer")
        return False
    token = auth_header[7:].strip()
    if not token:
        log_event(LOG, "chat_jwt_denied", reason="empty_token")
        return False
    try:
        from google.auth.transport import requests as g_requests
        from google.oauth2 import id_token as g_id_token
    except Exception:  # noqa: BLE001 - dependency missing -> fail closed
        log_event(LOG, "chat_jwt_denied", reason="lib_missing")
        return False
    try:
        info = g_id_token.verify_oauth2_token(
            token, g_requests.Request(), audience=endpoint_url)
    except Exception as e:  # noqa: BLE001 - bad sig / aud / exp -> fail closed
        # error type name only (e.g. ValueError) — never the token or its text.
        log_event(LOG, "chat_jwt_denied", reason="verify_failed",
                  error=type(e).__name__)
        return False
    # Signature/aud/exp/iss are now valid; these claims are Google's, not
    # secrets, so logging their values on a mismatch is safe and useful.
    if info.get("iss") not in _ADDON_ISSUERS:
        log_event(LOG, "chat_jwt_denied", reason="bad_iss", iss=info.get("iss"))
        return False
    if info.get("email") != allowed_email:
        log_event(LOG, "chat_jwt_denied", reason="bad_email",
                  email=info.get("email"), aud=info.get("aud"))
        return False
    if info.get("email_verified") is not True:
        log_event(LOG, "chat_jwt_denied", reason="email_unverified",
                  email=info.get("email"))
        return False
    return True


def _chat_reply(text: str, *, addon: bool):
    """Add-on HTTP config requires the reply wrapped in
    hostAppDataAction.chatDataAction.createMessageAction.message; a bare
    {"text": ...} is rejected for this config and Chat shows nothing. Classic
    (non-add-on) callers get the plain Message, kept only as a cheap fallback."""
    if addon:
        return jsonify({"hostAppDataAction": {"chatDataAction": {
            "createMessageAction": {"message": {"text": text}}}}})
    return jsonify({"text": text})


_WELCOME = ("Acquisitions Teammate is here. Ask me about a record, a number, or "
            "next steps. I label FACT / SELLER-SAID / ESTIMATE / MISSING and "
            "never invent comps or values.")


@app.post("/chat")
def chat():
    if not _verify_chat_request():
        log_event(LOG, "chat_unauthorized")
        return jsonify({"text": "Unauthorized."}), 401
    body = request.get_json(silent=True) or {}
    run_id = new_run_id()

    # Add-on HTTP config wraps everything under a top-level "chat" object with a
    # *Payload key. Fall back to the classic type/message shape if "chat" is
    # absent (cheap; this config does not send it, but a misconfig shouldn't 500).
    addon = isinstance(body.get("chat"), dict)
    if addon:
        cev = body["chat"]
        if "messagePayload" in cev:
            msg = (cev.get("messagePayload") or {}).get("message") or {}
            text = (msg.get("text") or "").strip()
            sender = (msg.get("sender") or {}).get("displayName", "")
        elif "addedToSpacePayload" in cev:
            return _chat_reply(_WELCOME, addon=True)
        else:
            return _chat_reply("", addon=True)
    else:
        etype = body.get("type", "")
        if etype == "ADDED_TO_SPACE":
            return _chat_reply(_WELCOME, addon=False)
        if etype != "MESSAGE":
            return jsonify({})
        msg = body.get("message") or {}
        text = (msg.get("text") or "").strip()
        sender = (msg.get("sender") or {}).get("displayName", "")

    # Never log the message text or Rahaf's question; sender id + length only.
    log_event(LOG, "chat_message", run_id=run_id, sender=sender, chars=len(text))

    sys_prompt = brain()
    if not sys_prompt:
        # Fail closed (e8 item 3b): with no brain there are no standards, so we
        # never answer substantively. Same wording as a model outage, plus a
        # one-time Space alert because a brain-less server is a deploy fault.
        global _BRAIN_ALERT_SENT
        log_event(LOG, "chat_no_brain", run_id=run_id)
        if not _BRAIN_ALERT_SENT:
            _BRAIN_ALERT_SENT = True
            _acq_alert("⚠️ ops_server has NO brain file loaded "
                       "(OPS_BRAIN_PATH missing/empty) - the acquisitions "
                       "teammate is failing closed. 69/75 to redeploy.")
        return _chat_reply(AI_UNAVAILABLE_MSG, addon=addon)
    # Live DataSift retrieval (e8 item A): if the question names a record uuid,
    # pull it read-only and attach a FACT block so the answer is about the real
    # record. No uuid / no key / read error -> no block, and the brain tells the
    # teammate what to pull. retrieve_context never raises and logs no field data.
    context = retrieve_context(text, log=LOG, run_id=run_id)
    messages = build_messages(sys_prompt, text, context)
    try:
        # Google Chat drops the sync reply after ~30s. The ZDR primary +
        # server-side ZDR fallback are one HTTP call, so one urlopen timeout
        # bounds the whole thing; 22s leaves headroom inside the window.
        # 3500 tokens: the brain is a reasoning model and spends part of the
        # budget on internal reasoning. 900 was too tight -- a long reasoning
        # pass consumed the whole budget and returned empty content. 2000 then
        # truncated a long answer mid-sentence (finish_reason=length): the
        # reasoning pass left too little for the visible answer on a full
        # inbound-first question. 3500 leaves room for reasoning + a complete
        # visible answer + the "Needs Kaycie?" line; measured latency stays
        # well inside the 22s timeout / ~30s Chat window.
        answer = _orc().complete(
            "acquisitions_brain", messages, max_tokens=3500, timeout=22.0)
    except AITimeout:
        # The call never relaxed off ZDR; it just didn't finish in time. Tell
        # the teammate to retry rather than drop a non-ZDR answer or fail hard.
        log_event(LOG, "chat_timeout", run_id=run_id)
        answer = "Still working on that — ask me again in a minute."
    except AIUnavailable:
        # CEO-1219-FALLBACK: no ZDR endpoint for this confidential answer, but
        # Rahaf still gets the record facts we already retrieved (no model
        # output, no recommendation, no inferred numbers). If nothing was
        # retrieved, fall back to the exact brain s10 wording. Never a non-ZDR
        # model. `context` is already phone/email/street-number redacted by
        # retrieve_context.
        log_event(LOG, "chat_ai_unavailable", run_id=run_id)
        if (context or "").strip():
            answer = ("AI unavailable - record facts only (no estimate, no "
                      "recommendation):\n\n" + context.strip())
        else:
            answer = AI_UNAVAILABLE_MSG
    except SpendCapReached:
        answer = ("I've hit the OpenRouter spend guard for now. Tell 69 — the "
                  "cap can be raised with Kaycie's OK.")
    except CallCapReached:
        answer = ("I've hit the per-run call guard for now. Tell 69 — it resets "
                  "on the next run.")
    except Exception as e:  # noqa: BLE001
        # Scrub: log the exception TYPE only. str(e) from the HTTP/model layer
        # can carry request content (prompt, model id, our reply) — never log it.
        log_event(LOG, "chat_error", run_id=run_id, error=type(e).__name__)
        answer = "Something went wrong reaching the model. 69 has the logs."
    return _chat_reply(answer, addon=addon)


# ------------------------------------------------------------------ /run
@app.post("/run")
def run():
    if request.headers.get("X-Ops-Token", "") != os.environ.get("OPS_RUN_TOKEN", "\0"):
        return jsonify({"error": "unauthorized"}), 401
    job = (request.get_json(silent=True) or {}).get("job", "")
    if job == "qa_scan":
        from qa_jobs import qa_scan_job  # local import keeps webhook cold-start light
        return jsonify(run_job("qa_scan", qa_scan_job, slot=None))
    if job == "cost_monitor":
        from datetime import datetime, timezone
        from cost_monitor import cost_monitor_job  # local import; read-only Fly read
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")  # once per UTC day
        return jsonify(run_job("cost_monitor", cost_monitor_job, slot=day))
    if job == "balance_monitor":
        from datetime import datetime, timezone
        from balance_monitor import balance_monitor_job  # read-only credit read
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")  # once per UTC day
        return jsonify(run_job("balance_monitor", balance_monitor_job, slot=day))
    if job == "key_expiry_monitor":
        from datetime import datetime, timezone
        from key_expiry_monitor import key_expiry_monitor_job  # read-only, no secret
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")  # once per UTC day
        return jsonify(run_job("key_expiry_monitor", key_expiry_monitor_job, slot=day))
    if job == "scenario_e2e":
        # e8 item B: run the teammate scenarios through the live brain+retrieval.
        # slot=None so it can re-run on demand. The full results (with answers)
        # come back in THIS HTTP body for the workflow to encrypt; run_job logs
        # no payload, so nothing sensitive reaches the Fly log.
        from scenario_e2e import scenario_e2e_job
        return jsonify(run_job("scenario_e2e", scenario_e2e_job, slot=None))
    return jsonify({"error": f"unknown job {job!r}"}), 400


# ------------------------------------------------------------ in-process scan
# CEO-1219-QALIVE: the Q:/A: scan runs on Fly itself (no laptop, no GitHub cron,
# no Cloudflare trigger). A daemon thread wakes every ~60s and, when inside the
# weekday 9AM-7PM CT window (holidays skipped), fires qa_scan through run_job
# with the rolling 15-min slot key. Started at MODULE scope so it runs under
# gunicorn (not only `python app.py`). With 2 gunicorn workers both threads
# start; job_runner's run_lock + slot marker make only one execute per slot, and
# the [ai-qa re:<id>] marker is the second dedupe net. QA_SCAN_ENABLED is read
# per-run inside qa_scan_job, so the scan is an off-by-default no-op until the
# Fly secret is set (and the thread adds no cost while idle).
def _scan_loop() -> None:
    import time
    import ct_time
    from qa_jobs import qa_scan_job
    while True:
        try:
            now = ct_time.ct_now()
            if ct_time.in_scan_window(now):
                run_job("qa_scan", qa_scan_job, slot=ct_time.slot_key(now))
        except Exception as e:  # noqa: BLE001 - never let the loop die
            log_event(LOG, "scan_loop_error", error=type(e).__name__)
        time.sleep(60)


def _start_scan_thread() -> None:
    import threading
    t = threading.Thread(target=_scan_loop, name="qa-scan", daemon=True)
    t.start()
    log_event(LOG, "scan_thread_started")


# Spawn once per worker process at import. Guarded by an env flag so tests and
# one-off CLI runs don't start a background loop.
if os.environ.get("QA_SCAN_THREAD", "1") == "1":
    _start_scan_thread()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
