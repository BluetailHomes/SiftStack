"""Scheduled Q:/A: scan job (CEO-1219-QALIVE, Option B — logs-feed working set).

Finds seller records carrying a Rahaf "Q:" note with no matching "A:" reply and
drafts/posts one answer per pending question (qa_processor), then moves on.

WORKING SET (Option B, e8-approved):
  The account-wide property-log feed drives the set. We take only note-add events
  whose author is rahaf@ AND whose text starts with "Q:", and collect the record
  uuid off each. This is 100%-coverage by construction (every Q: Rahaf writes is a
  log event), and the feed is a FREE in-account read (condition 1: not metered).
  A high-water cursor (newest event timestamp) survives restart in RUN_STATE_DIR;
  if it's lost we fall back to a bounded 10-working-day lookback. The per-Q:
  dedupe marker ([ai-qa re:<id>]) stops any repeat A: note even across restarts.

SAFETY
  * Dry by default. RUN_AGAINST_SELLERS must be "1" in the Fly env before this
    posts to any seller record — gated here AND in job_runner.
  * QA_SCAN_ENABLED must be "1" or the scan is a no-op (off switch without a
    redeploy). QA_SCAN_UUIDS, when set, overrides the feed for internal testing.
  * Sole write is add_note (via qa_processor). Never changes status/stage/tags/
    phones/tasks; never contacts a seller; never answers the same Q: twice.
  * Caps: PER_RUN_CAP=20 answers per run, DAILY_CAP=60 answers per CT day.
  * 429: wait 60s after the first, stop for the day after the second.
  * Logs carry only status, record id, event id — never note text or emails.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import ct_time
from job_runner import RUN_STATE_DIR, RUN_AGAINST_SELLERS
from logging_config import get_logger, log_event
from openrouter_client import OpenRouterClient
from qa_processor import process_record
from sift_client import Sift, SiftError

LOG = get_logger("ops.qa_jobs")

PER_RUN_CAP = 20
DAILY_CAP = 60            # CEO-1219-QALIVE daily number (reported to e8)
LOOKBACK_WORKING_DAYS = 10
NOTE_ADD = "property.message.added"

_CURSOR = RUN_STATE_DIR / "qa_scan_cursor.json"   # {"ts": "<newest UTC ISO seen>"}
_DAILY = RUN_STATE_DIR / "qa_scan_daily.json"      # {"date": "<CT date>", "count": N}


def _brain() -> str:
    path = os.environ.get("OPS_BRAIN_PATH", "")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return ""


def _scan_uuids() -> list[str]:
    raw = os.environ.get("QA_SCAN_UUIDS", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, obj: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj))
    except OSError as e:  # non-fatal: cursor is an optimization, marker is truth
        log_event(LOG, "qa_state_write_failed", path=str(path), error=str(e))


def _daily_count() -> int:
    d = _read_json(_DAILY)
    return int(d.get("count", 0)) if d.get("date") == ct_time.date_key(ct_time.ct_now()) else 0


def _bump_daily(n: int) -> None:
    today = ct_time.date_key(ct_time.ct_now())
    d = _read_json(_DAILY)
    count = (int(d.get("count", 0)) if d.get("date") == today else 0) + n
    _write_json(_DAILY, {"date": today, "count": count})


def _is_q_event(e: dict) -> bool:
    """A note-add by rahaf@ whose text starts with 'Q:'. Text is inspected only
    to classify; it is NEVER logged."""
    if e.get("event_type") != NOTE_ADD:
        return False
    author = ((e.get("author_extra_info") or {}).get("email") or e.get("author") or "").lower()
    if not author.startswith("rahaf@"):
        return False
    pl = e.get("payload") or {}
    text = pl.get("message")
    if isinstance(text, list):
        text = text[-1] if text and isinstance(text[-1], str) else ""
    return isinstance(text, str) and text.strip().startswith("Q:")


def _event_property(e: dict) -> str:
    return e.get("resource", "") if e.get("resource_type", "property") == "property" else ""


def _working_set(api: Sift) -> tuple[list[str], str | None]:
    """Distinct record uuids with a new Rahaf Q: note, newest first, plus the new
    high-water timestamp. Walks the feed until the stored cursor is passed, or
    (cursor lost) until a 10-working-day boundary. Marker dedupe is the real
    safety net, so a slightly wide window is harmless."""
    cur = _read_json(_CURSOR).get("ts")
    floor = None
    if not cur:
        floor = ct_time.working_days_back(ct_time.ct_now(), LOOKBACK_WORKING_DAYS).isoformat()
    seen: list[str] = []
    uniq: set[str] = set()
    newest: str | None = None
    for e in api.account_logs(max_pages=50):
        ts = e.get("timestamp") or ""
        if newest is None:
            newest = ts
        if cur and ts and ts <= cur:
            break
        if floor and ts and ts[:10] < floor:
            break
        if _is_q_event(e):
            uuid = _event_property(e)
            if uuid and uuid not in uniq:
                uniq.add(uuid)
                seen.append(uuid)
    return seen, newest


def qa_scan_job(run_id: str, dry_run: bool) -> dict:
    """Entry point for job_runner.run_job. dry_run is forced True unless
    RUN_AGAINST_SELLERS=1. QA_SCAN_ENABLED gates the whole job."""
    if os.environ.get("QA_SCAN_ENABLED", "0") != "1":
        log_event(LOG, "qa_scan_disabled", run_id=run_id)
        return {"ok": True, "answered": 0, "records": 0, "disabled": True}

    brain = _brain()
    if not brain:
        log_event(LOG, "qa_scan_no_brain", run_id=run_id)
        return {"ok": False, "reason": "brain not loaded", "answered": 0}

    api = Sift()
    orc = OpenRouterClient()
    effective_dry = dry_run or not RUN_AGAINST_SELLERS

    # Internal-test override: a fixed uuid list bypasses the feed (no cursor move).
    override = _scan_uuids()
    new_cursor = None
    if override:
        uuids = override
    else:
        try:
            uuids, new_cursor = _working_set(api)
        except SiftError as e:
            log_event(LOG, "qa_scan_feed_error", run_id=run_id, error=str(e)[:120])
            return {"ok": False, "answered": 0, "records": 0, "error": "feed"}

    # Daily cap: how many more answers are allowed today.
    remaining_today = max(0, DAILY_CAP - _daily_count())
    budget = min(PER_RUN_CAP, remaining_today)
    if budget <= 0:
        log_event(LOG, "qa_scan_daily_cap", run_id=run_id, records=len(uuids))
        # Still advance the cursor so we don't re-walk these next run.
        if new_cursor and not override:
            _write_json(_CURSOR, {"ts": new_cursor})
        return {"ok": True, "answered": 0, "records": len(uuids),
                "dry_run": effective_dry, "daily_cap_hit": True}

    answered = errors = 0
    rate_hits = 0
    stop = False
    for uuid in uuids:
        if answered >= budget or stop:
            break
        try:
            for r in process_record(api, orc, brain, uuid, dry_run=effective_dry):
                if r.get("posted") or r.get("dry_run"):
                    answered += 1
                    log_event(LOG, "qa_scan_answered", run_id=run_id, uuid=uuid,
                              q_id=r.get("q_id"), mode=r.get("mode", "ai"),
                              dry_run=effective_dry)
                if answered >= budget:
                    break
        except SiftError as e:
            if "429" in str(e):
                rate_hits += 1
                log_event(LOG, "qa_scan_rate_limited", run_id=run_id, uuid=uuid,
                          hit=rate_hits)
                if rate_hits == 1:
                    import time
                    time.sleep(60)
                    continue
                stop = True        # second 429: stop for the day
                break
            errors += 1
            log_event(LOG, "qa_scan_record_error", run_id=run_id, uuid=uuid,
                      error=str(e)[:120])
        except Exception as e:  # noqa: BLE001
            errors += 1
            log_event(LOG, "qa_scan_record_error", run_id=run_id, uuid=uuid,
                      error=str(e)[:120])

    # Count only real posts toward the daily cap (dry runs don't consume it).
    if not effective_dry:
        _bump_daily(answered)
    # Advance the high-water cursor only on a clean feed-driven pass (not override,
    # not a mid-run rate-limit stop), so interrupted work is retried next run.
    if new_cursor and not override and not stop:
        _write_json(_CURSOR, {"ts": new_cursor})

    log_event(LOG, "qa_scan_done", run_id=run_id, records=len(uuids),
              answered=answered, errors=errors, dry_run=effective_dry,
              rate_hits=rate_hits, stopped=stop)
    return {"ok": errors == 0 and not stop, "records": len(uuids),
            "answered": answered, "errors": errors, "dry_run": effective_dry}
