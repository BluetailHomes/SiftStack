"""OpenRouter client for the ops server (CEO-1218-HOLIDAYOPS, budget CEO-1218-SCNUM).

Design points e8 required:
  * Task-chosen model, quality NOT sacrificed for cheapest. `MODELS` maps a
    task to a primary model picked for that job, each with ordered fallbacks.
  * Privacy / provider settings: no-training per the DataSift MSA. Every request
    sends `provider.data_collection="deny"` so OpenRouter only routes to
    providers that do not retain/train on the payload, and `allow_fallbacks`
    stays within that constraint.
  * Spend caps + monitoring. The HARD cap lives on the OpenRouter account
    ($20 prepaid, auto-top-up OFF, plus a $100 usage limit) so requests simply
    fail when spent. This client adds a SOFT in-process guard: it sums the
    `usage` cost OpenRouter reports and refuses new calls once SPEND_SOFT_CAP_USD
    is reached, emitting a structured alert first.
  * Fallback models: the `models` array lets OpenRouter retry the next model on
    provider error, and we also catch and try our own list.

No secret is logged. OPENROUTER_API_KEY is a GitHub repo secret pushed to Fly.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

from logging_config import get_logger, log_event

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
LOG = get_logger("ops.openrouter")

# Task -> ordered model preference (primary first, then fallbacks). Chosen for
# quality on each task, not price. Tune on Saturday against 75's scenarios.
MODELS: dict[str, list[str]] = {
    # Seller-guidance / underwriting reasoning: highest-quality reasoning model.
    "acquisitions_brain": [
        "anthropic/claude-opus-4.1",
        "anthropic/claude-sonnet-4.5",
        "openai/gpt-4.1",
    ],
    # Q:/A: note drafts: strong but cheaper; falls back up in quality on error.
    "qa_note": [
        "anthropic/claude-sonnet-4.5",
        "anthropic/claude-opus-4.1",
        "openai/gpt-4.1-mini",
    ],
    # Short classification / routing: cheapest acceptable.
    "classify": [
        "anthropic/claude-haiku-4.5",
        "openai/gpt-4.1-mini",
    ],
}

SPEND_SOFT_CAP_USD = float(os.environ.get("OPENROUTER_SOFT_CAP_USD", "90"))
# CEO-1219-FLYCOST runaway guard: hard ceiling on calls per client instance. A
# client is built once per job run (and once per Chat request), so this caps
# calls per run and stops a looping job from hammering OpenRouter. Generous
# enough for a normal qa_scan pilot batch; a real batch that needs more raises
# it deliberately via env.
MAX_CALLS_PER_RUN = int(os.environ.get("OPENROUTER_MAX_CALLS_PER_RUN", "40"))


class SpendCapReached(RuntimeError):
    pass


class CallCapReached(RuntimeError):
    pass


class OpenRouterClient:
    def __init__(self, api_key: str | None = None):
        self.key = (api_key or os.environ.get("OPENROUTER_API_KEY", "")).strip()
        if not self.key:
            raise RuntimeError("OPENROUTER_API_KEY missing")
        self._spent = 0.0
        self._calls = 0
        self._lock = threading.Lock()

    @property
    def spent_usd(self) -> float:
        return round(self._spent, 4)

    @property
    def calls(self) -> int:
        return self._calls

    def complete(self, task: str, messages: list[dict], *,
                 max_tokens: int = 1024, temperature: float = 0.2) -> str:
        models = MODELS.get(task)
        if not models:
            raise ValueError(f"unknown task {task!r}")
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
            "models": models,            # OpenRouter tries these in order on failure
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "usage": {"include": True},   # ask OpenRouter to report cost
            "provider": {
                "data_collection": "deny",   # no-training providers only (MSA)
                "allow_fallbacks": True,
                "require_parameters": True,
            },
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
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            txt = e.read().decode(errors="replace")[:300]
            log_event(LOG, "openrouter_http_error", task=task, code=e.code, detail=txt)
            raise RuntimeError(f"OpenRouter HTTP {e.code}: {txt}")

        used_model = data.get("model", "?")
        cost = 0.0
        usage = data.get("usage") or {}
        if isinstance(usage.get("cost"), (int, float)):
            cost = float(usage["cost"])
        with self._lock:
            self._spent += cost
        log_event(LOG, "openrouter_complete", task=task, model=used_model,
                  cost_usd=round(cost, 5), spent_usd=self.spent_usd,
                  prompt_tokens=usage.get("prompt_tokens"),
                  completion_tokens=usage.get("completion_tokens"))

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenRouter returned no choices")
        return (choices[0].get("message") or {}).get("content", "") or ""
