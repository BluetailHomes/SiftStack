"""Proactive OpenRouter balance monitor (CEO-1219-ORCONFIG).

Credits are prepaid (existing $30.83 balance, auto-top-up OFF, $100/mo budget).
When the balance runs down, AI answers pause and Rahaf must fall back to asking
75 via a Q: note. This job is the early warning so that never happens silently.

Each run (and once a day) it:
  * reads remaining credit via OpenRouterClient.fetch_balance() (read-only),
  * alerts e8 (structured log) + the Chat Space at $15 / $10 / $5 remaining,
    ONCE per threshold (state persisted under RUN_STATE_DIR so a crossed
    threshold does not re-alert every run),
  * at $5 also posts a plain Rahaf-facing warning that AI answers may pause and
    to ask 75 in a Q: note,
  * re-arms a threshold once the balance climbs back above it + a small hysteresis
    margin (a top-up should let the next dip alert again).

Stdlib only. No secret is ever logged. OPENROUTER_API_KEY is read from the
environment by OpenRouterClient; 69 never passes it in.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from logging_config import get_logger, log_event
from openrouter_client import BALANCE_THRESHOLDS_USD, OpenRouterClient

LOG = get_logger("ops.balance")

# Reuse the runner's state dir (Fly volume at /data when mounted, else /tmp).
_STATE_DIR = Path(os.environ.get("RUN_STATE_DIR",
                                 "/data" if Path("/data").is_dir() else "/tmp")) / "ops_runs"
try:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
_STATE_FILE = _STATE_DIR / "openrouter_balance_alerts.json"

# Re-arm a threshold once the balance climbs this far back above it (so a top-up
# re-arms the alert, but noise around the exact line does not re-fire).
_REARM_MARGIN_USD = 2.0

# Rahaf-facing warning posted at the lowest ($5) threshold.
RAHAF_WARNING = ("Heads up: the AI teammate's credit is low, so AI answers may "
                 "pause soon. If you don't get an A: note, ask 75 directly in a "
                 "DataSift note (start it with Q:).")


def _load_state() -> dict:
    try:
        return json.loads(_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_FILE.write_text(json.dumps(state))
    except OSError as e:
        log_event(LOG, "balance_state_write_failed", error=type(e).__name__)


def _chat_post(text: str) -> None:
    """Post one line to the Acquisitions Space webhook if wired; never raises.

    Reads GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL ONLY (e8, 2026-12-19): the
    separate GOOGLE_CHAT_WEBHOOK_URL carries texting-response notifications, so
    a Fly alert must never land in the texting Space.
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
    except Exception as e:  # noqa: BLE001 - monitoring must never crash the run
        log_event(LOG, "balance_chat_post_failed", error=type(e).__name__)


def evaluate(remaining_usd: float, fired: set[float]) -> tuple[list[float], set[float]]:
    """Pure decision step (unit-testable, no I/O).

    Returns (newly_crossed_thresholds, updated_fired_set). A threshold fires once
    when remaining <= it and it has not already fired; it re-arms (clears) once
    remaining climbs back above it + hysteresis margin.
    """
    fired = set(fired)
    # Re-arm thresholds the balance has climbed back above.
    for t in BALANCE_THRESHOLDS_USD:
        if t in fired and remaining_usd > t + _REARM_MARGIN_USD:
            fired.discard(t)
    # Fire any newly crossed threshold (highest first so order is stable).
    newly = []
    for t in sorted(BALANCE_THRESHOLDS_USD, reverse=True):
        if remaining_usd <= t and t not in fired:
            newly.append(t)
            fired.add(t)
    return newly, fired


def balance_monitor_job(run_id: str, dry_run: bool = True,
                        orc: OpenRouterClient | None = None) -> dict:
    """Entry point matching the job_runner signature. Read-only.

    dry_run does not change what is read (always read-only) but suppresses the
    outbound Chat posts, so a dry run can be logged without pinging the Space.
    """
    try:
        client = orc or OpenRouterClient()
        bal = client.fetch_balance()
    except Exception as e:  # noqa: BLE001 - a balance read must never crash a run
        log_event(LOG, "balance_monitor_unavailable", run_id=run_id,
                  error=type(e).__name__)
        return {"ok": False, "error": type(e).__name__}

    remaining = bal["remaining_usd"]
    state = _load_state()
    fired_before = {float(t) for t in state.get("fired", [])}
    newly, fired_after = evaluate(remaining, fired_before)

    log_event(LOG, "balance_monitor", run_id=run_id,
              remaining_usd=remaining, usage_usd=bal["usage_usd"],
              total_usd=bal["total_usd"], crossed=newly, dry_run=dry_run)

    for t in newly:
        msg = (f"⚠️ OpenRouter credit low: ~${remaining:.2f} remaining "
               f"(crossed ${t:.0f}). Budget $100/mo, auto-top-up OFF. "
               f"Renew via the key/credits runbook before AI answers pause.")
        log_event(LOG, "balance_threshold_alert", run_id=run_id,
                  threshold_usd=t, remaining_usd=remaining)
        if not dry_run:
            _chat_post(msg)
        # At the lowest threshold, add the plain Rahaf-facing warning.
        if t == min(BALANCE_THRESHOLDS_USD):
            log_event(LOG, "balance_rahaf_warning", run_id=run_id,
                      remaining_usd=remaining)
            if not dry_run:
                _chat_post(RAHAF_WARNING)

    state["fired"] = sorted(fired_after)
    state["last_remaining_usd"] = remaining
    _save_state(state)

    return {"ok": True, "remaining_usd": remaining, "crossed": newly,
            "fired": sorted(fired_after)}
