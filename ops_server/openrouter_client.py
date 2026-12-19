"""OpenRouter client for the ops server (CEO-1218-HOLIDAYOPS, budget CEO-1218-SCNUM,
privacy CEO-1219-ORCONFIG + AIPRIVACY-BUILD).

Design points e8 / Kaycie required:
  * Task-chosen model, quality NOT sacrificed for cheapest. `MODELS` maps a
    task to a primary model picked for that job, each with ordered fallbacks.
    Approved initial setup (CEO-1219-ORCONFIG): Sonnet 5.5 (confidential primary),
    GPT-5.5 (confidential ZDR fallback), Haiku 5.5 (sanitized).
  * Two privacy tiers per request (AIPRIVACY-BUILD):
      - CONFIDENTIAL: any identifiable seller info (names, phones, addresses,
        note text, DataSift record data) OR confidential business data
        (ceilings, offer amounts, deal economics). Routes ONLY to verified ZDR
        endpoints: per-request `provider.zdr=true` + `data_collection="deny"`,
        and the model list is filtered to ZDR-eligible models. Fallbacks never
        quietly relax privacy -> if no ZDR model is available the call FAILS
        CLOSED (raises AIUnavailable); callers translate that to Rahaf's exact
        wording. We never retry a CONFIDENTIAL request on a non-ZDR model.
      - SANITIZED: nothing identifiable/confidential. Safety-Retention
        endpoints are allowed (still data_collection="deny" per the MSA).
    Default to CONFIDENTIAL when a task's tier is unknown.
  * Minimize + redact before sending (`redact()`): strip/replace names, full
    phones, emails, street numbers; keep street + last-4 only. Only the
    sanitized form may use Safety-Retention endpoints.
  * ZDR is verified on EVERY confidential call, primary AND fallback: the model
    list is intersected with the live ZDR directory before the request, and the
    model OpenRouter actually used is re-checked against it after the response.
  * Spend caps + monitoring. The HARD cap lives on the OpenRouter account
    (prepaid balance, auto-top-up OFF, plus a usage limit) so requests simply
    fail when spent. This client adds a SOFT in-process guard + a per-run call
    cap (CEO-1219-FLYCOST). `fetch_balance()` reads remaining credit for the
    balance monitor ($15/$10/$5 thresholds).
  * Logs carry ids, model, token counts and cost ONLY. Never prompt/response
    bodies, names, phones or addresses; error paths are scrubbed too.

No secret is logged. OPENROUTER_API_KEY is a GitHub repo secret pushed to Fly.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request

from logging_config import get_logger, log_event

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
ZDR_ENDPOINT = "https://openrouter.ai/api/v1/endpoints/zdr"
CREDITS_ENDPOINT = "https://openrouter.ai/api/v1/credits"
LOG = get_logger("ops.openrouter")

# Privacy tiers (AIPRIVACY-BUILD).
CONFIDENTIAL = "confidential"
SANITIZED = "sanitized"

# Task -> ordered model preference (primary first, then fallbacks). Chosen for
# quality on each task, not price. CEO-1219-ORCONFIG approved initial setup.
MODELS: dict[str, list[str]] = {
    # Seller-guidance / underwriting reasoning (touches seller + deal data).
    "acquisitions_brain": [
        "anthropic/claude-sonnet-5.5",   # confidential primary
        "openai/gpt-5.5",                # confidential ZDR fallback
    ],
    # Q:/A: note drafts on seller records -> confidential.
    "qa_note": [
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-5.5",
    ],
    # Short classification / routing with NO identifiable payload -> sanitized.
    "classify": [
        "anthropic/claude-haiku-5.5",
    ],
}

# Task -> privacy tier. Anything not listed defaults to CONFIDENTIAL (safe default).
TASK_TIER: dict[str, str] = {
    "acquisitions_brain": CONFIDENTIAL,
    "qa_note": CONFIDENTIAL,
    "classify": SANITIZED,
}

SPEND_SOFT_CAP_USD = float(os.environ.get("OPENROUTER_SOFT_CAP_USD", "90"))
# CEO-1219-FLYCOST runaway guard: hard ceiling on calls per client instance. A
# client is built once per job run (and once per Chat request), so this caps
# calls per run and stops a looping job from hammering OpenRouter.
MAX_CALLS_PER_RUN = int(os.environ.get("OPENROUTER_MAX_CALLS_PER_RUN", "40"))

# Balance monitor thresholds (CEO-1219-ORCONFIG), remaining USD. Highest first.
BALANCE_THRESHOLDS_USD = (15.0, 10.0, 5.0)

_ZDR_CACHE_TTL = 1800  # seconds

# Rahaf's exact fail-closed wording (brain s10, authoritative; 75 msg 2026-12-19,
# OK'd by 69 with the Holiday Playbook pointer added per e8 item 3b). Callers that
# catch AIUnavailable surface THIS string verbatim; do not paraphrase.
AI_UNAVAILABLE_MSG = (
    "AI unavailable right now. Your question is saved. Keep going with your "
    "task's instructions and stay inside your limit - see your Holiday Playbook "
    "doc. If it needs Kaycie (a price above your limit, ready to sign, a "
    "contract question), tell the seller you'll get back to them and leave it "
    "for the team.")


class SpendCapReached(RuntimeError):
    pass


class CallCapReached(RuntimeError):
    pass


class AIUnavailable(RuntimeError):
    """Fail-closed: no ZDR endpoint was available for a CONFIDENTIAL request.
    Callers translate this to Rahaf's exact wording (AI_UNAVAILABLE_MSG, brain
    s10). Never retried on a non-ZDR model."""


class AITimeout(RuntimeError):
    """The upstream call (ZDR primary + any server-side ZDR fallback, which
    OpenRouter runs inside the single request) did not finish within the
    caller's deadline. Distinct from AIUnavailable: the request was never
    relaxed off ZDR; it simply ran long. /chat translates this to a short
    'still working, ask again in a minute' reply so it answers inside Google
    Chat's ~30 s sync window (e8, keyless plan). Never retried on a non-ZDR
    model."""


# --- Redaction / minimization (AIPRIVACY-BUILD) ------------------------------

_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)")
_STREET_TYPES = (r"St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|"
                 r"Ct|Court|Way|Pl|Place|Ter|Terrace|Cir|Circle|Pkwy|Hwy|Trl|Trail|"
                 r"Loop|Run|Pass|Path|Row|Sq|Square")
# A leading house number immediately before a street name -> drop the number,
# keep the street (brain s10: street + last-4, no full street address number).
_STREET_NO_RE = re.compile(
    r"\b\d{1,6}\s+(?=(?:[NSEW]\.?\s+)?[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?"
    r"\s+(?:" + _STREET_TYPES + r")\b)")


def _redact_phone(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    last4 = digits[-4:] if len(digits) >= 4 else digits
    return f"[phone ..{last4}]"


def redact(text: str | None, names: list[str] | None = None) -> str:
    """Minimize identifiable info before a prompt leaves the box.
      * emails          -> [email]
      * phone numbers   -> [phone ..NNNN]   (last 4 kept, per brain s10)
      * street numbers  -> removed, street name kept
      * explicit names  -> [name]           (owner/heir names passed by caller)
    Best-effort defence in depth; the brain's labeling rules and upstream
    minimization are the primary control. Never raises."""
    if not text:
        return text or ""
    out = _EMAIL_RE.sub("[email]", text)
    out = _PHONE_RE.sub(_redact_phone, out)
    for n in sorted([n.strip() for n in (names or []) if n and len(n.strip()) >= 3],
                    key=len, reverse=True):
        out = re.sub(re.escape(n), "[name]", out, flags=re.IGNORECASE)
    out = _STREET_NO_RE.sub("", out)
    return out


# --- ZDR directory (verified ZDR endpoints) ----------------------------------

def _http_get_json(url: str, key: str | None = None, timeout: int = 30) -> dict:
    headers = {"content-type": "application/json"}
    if key:
        headers["authorization"] = "Bearer " + key
    req = urllib.request.Request(url, method="GET", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


_zdr_lock = threading.Lock()
_zdr_ids: set[str] | None = None
_zdr_fetched_at = 0.0


def zdr_model_ids(*, force: bool = False) -> set[str]:
    """Live set of ZDR-eligible model ids (field is `model_id`, NOT `id`).
    Cached ~30 min. Public unauthenticated GET; no charge, no secret."""
    global _zdr_ids, _zdr_fetched_at
    with _zdr_lock:
        fresh = (_zdr_ids is not None
                 and (time.time() - _zdr_fetched_at) < _ZDR_CACHE_TTL)
        if fresh and not force:
            return set(_zdr_ids)
    try:
        data = _http_get_json(ZDR_ENDPOINT)
        ids = {r.get("model_id") for r in (data.get("data") or [])
               if r.get("model_id")}
    except Exception as e:  # noqa: BLE001 - never crash on directory fetch
        log_event(LOG, "zdr_directory_error", error=type(e).__name__)
        with _zdr_lock:
            # On failure keep any prior cache; else return empty (fail closed).
            return set(_zdr_ids) if _zdr_ids is not None else set()
    with _zdr_lock:
        _zdr_ids = ids
        _zdr_fetched_at = time.time()
        return set(ids)


class OpenRouterClient:
    def __init__(self, api_key: str | None = None,
                 zdr_ids: set[str] | None = None):
        self.key = (api_key or os.environ.get("OPENROUTER_API_KEY", "")).strip()
        if not self.key:
            raise RuntimeError("OPENROUTER_API_KEY missing")
        self._spent = 0.0
        self._calls = 0
        self._lock = threading.Lock()
        # Tests inject a fixed ZDR set; production fetches the live directory.
        self._zdr_override = zdr_ids

    @property
    def spent_usd(self) -> float:
        return round(self._spent, 4)

    @property
    def calls(self) -> int:
        return self._calls

    def _zdr_set(self) -> set[str]:
        return set(self._zdr_override) if self._zdr_override is not None \
            else zdr_model_ids()

    def fetch_balance(self) -> dict:
        """Remaining prepaid credit (CEO-1219-ORCONFIG balance monitor).
        Returns {remaining_usd, total_usd, usage_usd}. Never logs the key."""
        data = _http_get_json(CREDITS_ENDPOINT, key=self.key)
        d = data.get("data") or {}
        total = float(d.get("total_credits") or 0.0)
        usage = float(d.get("total_usage") or 0.0)
        return {"remaining_usd": round(total - usage, 4),
                "total_usd": round(total, 4), "usage_usd": round(usage, 4)}

    def complete(self, task: str, messages: list[dict], *,
                 max_tokens: int = 1024, temperature: float = 0.2,
                 tier: str | None = None, timeout: float = 120.0) -> str:
        models = MODELS.get(task)
        if not models:
            raise ValueError(f"unknown task {task!r}")
        # Default to CONFIDENTIAL when unsure (safe default).
        tier = tier or TASK_TIER.get(task, CONFIDENTIAL)

        if tier == CONFIDENTIAL:
            zdr = self._zdr_set()
            eligible = [m for m in models if m in zdr]
            if not eligible:
                # Fail closed: never retry a confidential request off-ZDR.
                log_event(LOG, "zdr_fail_closed", task=task, tier=tier,
                          candidates=len(models), eligible=0)
                raise AIUnavailable(
                    f"no ZDR endpoint available for confidential task {task!r}")
            send_models = eligible
            provider = {
                "zdr": True,                 # ZDR endpoints only
                "data_collection": "deny",   # no-training providers only (MSA)
                "allow_fallbacks": True,     # only ever within the ZDR list
                # NOTE: do NOT add "require_parameters": true here. Combined with
                # zdr + data_collection=deny it filters the ZDR-attested endpoint
                # pool to zero and OpenRouter returns 404 "No endpoints found"
                # (verified 2026-12-19). Privacy is already enforced by zdr +
                # data_collection=deny + the post-response ZDR re-check below;
                # require_parameters only gates param *support*, not data policy.
            }
        else:
            send_models = list(models)
            provider = {
                "data_collection": "deny",   # no-training per MSA
                "allow_fallbacks": True,
                # See the note above: require_parameters would 404 the request.
            }

        with self._lock:
            if self._spent >= SPEND_SOFT_CAP_USD:
                log_event(LOG, "spend_soft_cap_block", task=task,
                          spent_usd=self.spent_usd, cap_usd=SPEND_SOFT_CAP_USD)
                raise SpendCapReached(
                    f"soft cap ${SPEND_SOFT_CAP_USD} reached (spent ${self.spent_usd})")
            if self._calls >= MAX_CALLS_PER_RUN:
                log_event(LOG, "call_cap_block", task=task,
                          calls=self._calls, cap=MAX_CALLS_PER_RUN)
                raise CallCapReached(
                    f"per-run call cap {MAX_CALLS_PER_RUN} reached")
            self._calls += 1

        body = {
            "models": send_models,       # OpenRouter tries these in order on failure
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "usage": {"include": True},   # ask OpenRouter to report cost
            "provider": provider,
        }
        req = urllib.request.Request(
            ENDPOINT, data=json.dumps(body).encode(), method="POST",
            headers={
                "authorization": "Bearer " + self.key,
                "content-type": "application/json",
                "http-referer": "https://bluetail-ops.fly.dev",
                "x-title": "Bluetail Acquisitions Teammate",
            })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            # Scrub the error path: log code only, NOT the body (may echo prompt).
            try:
                e.read()
            except Exception:  # noqa: BLE001
                pass
            log_event(LOG, "openrouter_http_error", task=task, tier=tier, code=e.code)
            raise RuntimeError(f"OpenRouter HTTP {e.code}")
        except (socket.timeout, TimeoutError) as e:
            # Ran past the caller's deadline. The request was never relaxed off
            # ZDR; it just ran long. Surface AITimeout so /chat can answer inside
            # Google's ~30 s window without ever reaching for a non-ZDR model.
            log_event(LOG, "openrouter_timeout", task=task, tier=tier,
                      timeout_s=timeout)
            raise AITimeout(f"OpenRouter call exceeded {timeout:.0f}s for {task!r}")
        except urllib.error.URLError as e:
            # A socket timeout can surface wrapped in URLError; treat it as a
            # timeout too (same fail-safe, never off-ZDR).
            if isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)):
                log_event(LOG, "openrouter_timeout", task=task, tier=tier,
                          timeout_s=timeout)
                raise AITimeout(f"OpenRouter call exceeded {timeout:.0f}s for {task!r}")
            log_event(LOG, "openrouter_url_error", task=task, tier=tier,
                      error=type(e).__name__)
            raise RuntimeError("OpenRouter request failed")

        used_model = data.get("model", "?")

        # Verify ZDR on the model actually used (primary AND fallback). If
        # OpenRouter somehow routed a confidential call off-ZDR, fail closed and
        # do NOT return the content.
        if tier == CONFIDENTIAL:
            zdr = self._zdr_set()
            if used_model not in zdr:
                log_event(LOG, "zdr_postcheck_fail", task=task, tier=tier,
                          model=used_model)
                raise AIUnavailable(
                    f"confidential call routed to non-ZDR model {used_model!r}")

        cost = 0.0
        usage = data.get("usage") or {}
        if isinstance(usage.get("cost"), (int, float)):
            cost = float(usage["cost"])
        with self._lock:
            self._spent += cost
        log_event(LOG, "openrouter_complete", task=task, tier=tier,
                  model=used_model, zdr=(tier == CONFIDENTIAL),
                  cost_usd=round(cost, 5), spent_usd=self.spent_usd,
                  prompt_tokens=usage.get("prompt_tokens"),
                  completion_tokens=usage.get("completion_tokens"))

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenRouter returned no choices")
        choice = choices[0]
        content = (choice.get("message") or {}).get("content", "") or ""
        # Fail closed on an empty answer. A reasoning model can spend the whole
        # completion budget on internal reasoning and return empty visible
        # content (finish_reason == "length"); returning "" would silently ship
        # a blank teammate reply. Surface it instead of hiding it.
        if not content.strip():
            finish = choice.get("finish_reason")
            log_event(LOG, "openrouter_empty_content", task=task, tier=tier,
                      model=used_model, finish_reason=finish,
                      completion_tokens=usage.get("completion_tokens"))
            raise RuntimeError(
                f"OpenRouter returned empty content (finish_reason={finish!r}); "
                "raise max_tokens")
        return content
