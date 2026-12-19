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

import json
import os
from pathlib import Path

from flask import Flask, jsonify, request

from job_runner import RUN_AGAINST_SELLERS, run_job
from logging_config import get_logger, log_event, new_run_id
from openrouter_client import CallCapReached, OpenRouterClient, SpendCapReached

LOG = get_logger("ops.app")
app = Flask(__name__)

_BRAIN_CACHE: dict[str, str] = {}


def brain() -> str:
    path = os.environ.get("OPS_BRAIN_PATH", "")
    if path and path not in _BRAIN_CACHE:
        p = Path(path)
        _BRAIN_CACHE[path] = p.read_text(encoding="utf-8") if p.exists() else ""
    return _BRAIN_CACHE.get(path, "")


def _orc() -> OpenRouterClient:
    return OpenRouterClient()


# --------------------------------------------------------------- /health
@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "bluetail-ops",
        "brain_loaded": bool(brain()),
        "run_against_sellers": RUN_AGAINST_SELLERS,  # False until Saturday
        "openrouter_key": bool(os.environ.get("OPENROUTER_API_KEY")),
        "datasift_key": bool(os.environ.get("REISIFT_API_KEY")),
    })


# ----------------------------------------------------------------- /chat
def _verify_chat_request() -> bool:
    """Shared-secret gate now; swap to Google JWT verification on Saturday when
    CHAT_VERIFY=1 and CHAT_PROJECT_NUMBER is set."""
    if os.environ.get("CHAT_VERIFY") == "1":
        # Saturday: verify the Google-issued bearer JWT (audience=project number)
        # against https://www.googleapis.com/service_accounts/v1/metadata/x509/
        # chat@system.gserviceaccount.com. Left as a deliberate build step so the
        # scaffold never ships a half-checked verifier.
        return _verify_google_jwt(request.headers.get("Authorization", ""))
    secret = os.environ.get("CHAT_SHARED_SECRET", "")
    if not secret:
        return False
    return request.headers.get("X-Chat-Secret", "") == secret


def _verify_google_jwt(auth_header: str) -> bool:  # wired Saturday
    return False


@app.post("/chat")
def chat():
    if not _verify_chat_request():
        log_event(LOG, "chat_unauthorized")
        return jsonify({"text": "Unauthorized."}), 401
    event = request.get_json(silent=True) or {}
    etype = event.get("type", "")
    run_id = new_run_id()

    if etype == "ADDED_TO_SPACE":
        return jsonify({"text": "Acquisitions Teammate is here. Ask me about a "
                                "record, a number, or next steps. I label "
                                "FACT / SELLER-SAID / ESTIMATE / MISSING and "
                                "never invent comps or values."})
    if etype != "MESSAGE":
        return jsonify({})

    text = ((event.get("message") or {}).get("text") or "").strip()
    sender = ((event.get("message") or {}).get("sender") or {}).get("displayName", "")
    log_event(LOG, "chat_message", run_id=run_id, sender=sender, chars=len(text))

    sys_prompt = brain()
    if not sys_prompt:
        return jsonify({"text": "My brain file isn't loaded yet, so I won't guess. "
                                "Ping 69/75 to finish setup."})
    sys_prompt += ("\n\nYou are answering a teammate in Google Chat, never a "
                   "seller. Be substantive and specific. Label every claim "
                   "FACT / SELLER-SAID / ESTIMATE / MISSING. Never invent comps, "
                   "values, repairs or history; unknown = MISSING. If you need a "
                   "record read you don't have, say exactly what to pull.")
    try:
        answer = _orc().complete(
            "acquisitions_brain",
            [{"role": "system", "content": sys_prompt},
             {"role": "user", "content": text}],
            max_tokens=900)
    except SpendCapReached:
        answer = ("I've hit the OpenRouter spend guard for now. Tell 69 — the "
                  "cap can be raised with Kaycie's OK.")
    except CallCapReached:
        answer = ("I've hit the per-run call guard for now. Tell 69 — it resets "
                  "on the next run.")
    except Exception as e:  # noqa: BLE001
        log_event(LOG, "chat_error", run_id=run_id, error=str(e))
        answer = "Something went wrong reaching the model. 69 has the logs."
    return jsonify({"text": answer})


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
    return jsonify({"error": f"unknown job {job!r}"}), 400


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
