"""OpenRouter API-key expiry / rotation monitor (CEO-1219-ORCONFIG).

The OpenRouter key Kaycie created expires 2027-06-17 (180 days). Kaycie's
direction: rotate it by 2027-06-01, with advance reminders at 14 and 3 days
before the rotation target. This job is the standing reminder so the key is
never allowed to lapse silently (which would pause every AI answer).

Each run (and once a day) it:
  * computes days until the rotation target and the hard expiry,
  * emits reminders at 14 days and 3 days before the rotation target, plus a
    past-rotation-due reminder and an expired alarm,
  * fires each stage ONCE (state persisted under RUN_STATE_DIR) so a reminder
    does not repeat every run,
  * alerts e8 (structured log) + the Chat Space.

Config via env (with the CEO-set defaults baked in as fallbacks):
  OPENROUTER_KEY_EXPIRY   ISO date the key expires        (default 2027-06-17)
  OPENROUTER_KEY_ROTATE_BY ISO date to rotate by          (default 2027-06-01)

Read-only, stdlib only. No secret is ever read or logged; this job only reasons
about dates. The renewal runbook (owner: 69) lives in docs/claude/.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

from logging_config import get_logger, log_event

LOG = get_logger("ops.keyexpiry")

_STATE_DIR = Path(os.environ.get("RUN_STATE_DIR",
                                 "/data" if Path("/data").is_dir() else "/tmp")) / "ops_runs"
try:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
_STATE_FILE = _STATE_DIR / "openrouter_key_expiry_alerts.json"

# CEO-set dates (CEO-1219-ORCONFIG); env overrides for later rotations.
_DEFAULT_EXPIRY = "2027-06-17"
_DEFAULT_ROTATE_BY = "2027-06-01"

# Reminder stages: days before the rotation target.
_REMINDER_DAYS = (14, 3)


def _parse_date(value: str, fallback: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except (ValueError, AttributeError):
        return date.fromisoformat(fallback)


def _load_state() -> dict:
    try:
        return json.loads(_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_FILE.write_text(json.dumps(state))
    except OSError as e:
        log_event(LOG, "key_expiry_state_write_failed", error=type(e).__name__)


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
        log_event(LOG, "key_expiry_chat_post_failed", error=type(e).__name__)


def evaluate(today: date, rotate_by: date, expiry: date,
             fired: set[str]) -> tuple[list[dict], set[str]]:
    """Pure decision step (unit-testable, no I/O).

    Returns (new_alerts, updated_fired_stage_set). Each alert is a dict with
    stage, severity, and message text. A stage fires once; stages never re-arm
    (a key only moves forward in time), but rotating the key changes the configured
    dates, which produces fresh stage keys, so the new cycle alerts again.
    """
    fired = set(fired)
    days_to_rotate = (rotate_by - today).days
    days_to_expiry = (expiry - today).days
    # Stage keys are namespaced by the target dates so a rotation (new dates)
    # yields new keys and the next cycle alerts cleanly.
    ns = f"{rotate_by.isoformat()}|{expiry.isoformat()}"
    alerts: list[dict] = []

    def _fire(stage: str, severity: str, msg: str) -> None:
        key = f"{ns}#{stage}"
        if key not in fired:
            fired.add(key)
            alerts.append({"stage": stage, "severity": severity, "message": msg})

    if days_to_expiry < 0:
        _fire("expired", "critical",
              f"🔴 OpenRouter API key EXPIRED {abs(days_to_expiry)}d ago "
              f"(expiry {expiry.isoformat()}). AI answers will fail until a new "
              f"key is deployed. See the key-renewal runbook.")
    elif days_to_rotate < 0:
        _fire("rotate_overdue", "high",
              f"🟠 OpenRouter key rotation OVERDUE by {abs(days_to_rotate)}d "
              f"(target {rotate_by.isoformat()}, hard expiry {expiry.isoformat()} "
              f"in {days_to_expiry}d). Rotate now per the runbook.")
    else:
        for d in sorted(_REMINDER_DAYS):  # 3 before 14 so the nearer one wins order
            if days_to_rotate <= d:
                _fire(f"t_minus_{d}", "info" if d > 3 else "high",
                      f"🔑 OpenRouter key rotation due in {days_to_rotate}d "
                      f"(target {rotate_by.isoformat()}, hard expiry "
                      f"{expiry.isoformat()}). Kaycie creates the new key + stores "
                      f"it as a GitHub secret; 69 redeploys, verifies, then revokes "
                      f"the old key. See the key-renewal runbook.")
                break
    return alerts, fired


def key_expiry_monitor_job(run_id: str, dry_run: bool = True) -> dict:
    """Entry point matching the job_runner signature. Read-only; no secret read."""
    expiry = _parse_date(os.environ.get("OPENROUTER_KEY_EXPIRY", ""), _DEFAULT_EXPIRY)
    rotate_by = _parse_date(os.environ.get("OPENROUTER_KEY_ROTATE_BY", ""), _DEFAULT_ROTATE_BY)
    today = datetime.now(timezone.utc).date()

    state = _load_state()
    fired_before = set(state.get("fired", []))
    alerts, fired_after = evaluate(today, rotate_by, expiry, fired_before)

    log_event(LOG, "key_expiry_monitor", run_id=run_id,
              today=today.isoformat(), rotate_by=rotate_by.isoformat(),
              expiry=expiry.isoformat(),
              days_to_rotate=(rotate_by - today).days,
              days_to_expiry=(expiry - today).days,
              new_alerts=[a["stage"] for a in alerts], dry_run=dry_run)

    for a in alerts:
        log_event(LOG, "key_expiry_alert", run_id=run_id,
                  stage=a["stage"], severity=a["severity"])
        if not dry_run:
            _chat_post(a["message"])

    state["fired"] = sorted(fired_after)
    state["last_checked"] = today.isoformat()
    _save_state(state)

    return {"ok": True, "today": today.isoformat(),
            "days_to_rotate": (rotate_by - today).days,
            "days_to_expiry": (expiry - today).days,
            "new_alerts": [a["stage"] for a in alerts]}
