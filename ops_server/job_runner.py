"""Scheduled-job runner with a run-lock (CEO-1218-HOLIDAYOPS: off-laptop runs,
no duplicate runs, recovery, monitoring).

A "job" is a named callable run on a schedule (Fly cron / internal scheduler)
or triggered via the /run endpoint. The run-lock gives two guarantees:
  * No two instances of the same job run concurrently (file lock).
  * A job will not run twice in the same slot (a per-job last-slot marker).

Lock/marker files live under RUN_STATE_DIR (a Fly volume at /data when mounted,
else /tmp so a fresh machine still starts). Everything here only *reads* DataSift
unless the job itself is told dry_run=False AND is allowed to write (notes only).

Nothing runs against seller records before the Saturday demo: RUN_AGAINST_SELLERS
defaults to "0" (dry), and must be set deliberately (Saturday) to enable writes.
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

from logging_config import get_logger, log_event, new_run_id

LOG = get_logger("ops.runner")
RUN_STATE_DIR = Path(os.environ.get("RUN_STATE_DIR",
                                    "/data" if Path("/data").is_dir() else "/tmp")) / "ops_runs"
RUN_STATE_DIR.mkdir(parents=True, exist_ok=True)

# Dry by default. Saturday the demo operator sets RUN_AGAINST_SELLERS=1.
RUN_AGAINST_SELLERS = os.environ.get("RUN_AGAINST_SELLERS", "0") == "1"


class LockBusy(RuntimeError):
    pass


@contextmanager
def run_lock(job: str, stale_seconds: int = 3600):
    """Exclusive per-job lock. A lock older than stale_seconds is reclaimed
    (crash recovery). Raises LockBusy if another live run holds it."""
    lock = RUN_STATE_DIR / f"{job}.lock"
    if lock.exists():
        age = time.time() - lock.stat().st_mtime
        if age < stale_seconds:
            raise LockBusy(f"{job} locked ({int(age)}s old)")
        log_event(LOG, "lock_reclaimed_stale", job=job, age_s=int(age))
        lock.unlink(missing_ok=True)
    lock.write_text(str(os.getpid()))
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _slot_marker(job: str, slot: str) -> Path:
    return RUN_STATE_DIR / f"{job}.slot"


def already_ran_slot(job: str, slot: str) -> bool:
    """True if `job` already ran its `slot` (e.g. a date or hour key)."""
    p = _slot_marker(job, slot)
    return p.exists() and p.read_text().strip() == slot


def mark_slot(job: str, slot: str) -> None:
    _slot_marker(job, slot).write_text(slot)


def run_job(job: str, fn, *, slot: str | None = None,
            stale_seconds: int = 3600, **kwargs) -> dict:
    """Run `fn(run_id=..., dry_run=..., **kwargs)` under lock + slot guard.
    Returns a structured result dict; never raises past the logger."""
    run_id = new_run_id()
    dry = not RUN_AGAINST_SELLERS
    if slot and already_ran_slot(job, slot):
        log_event(LOG, "job_slot_already_done", job=job, slot=slot, run_id=run_id)
        return {"job": job, "run_id": run_id, "skipped": "slot_done", "slot": slot}
    try:
        with run_lock(job, stale_seconds=stale_seconds):
            log_event(LOG, "job_start", job=job, run_id=run_id, dry_run=dry, slot=slot)
            t0 = time.time()
            result = fn(run_id=run_id, dry_run=dry, **kwargs)
            if slot:
                mark_slot(job, slot)
            log_event(LOG, "job_done", job=job, run_id=run_id,
                      seconds=round(time.time() - t0, 1), dry_run=dry)
            return {"job": job, "run_id": run_id, "dry_run": dry, "result": result}
    except LockBusy as e:
        log_event(LOG, "job_lock_busy", job=job, run_id=run_id, detail=str(e))
        return {"job": job, "run_id": run_id, "skipped": "locked"}
    except Exception as e:  # noqa: BLE001 - runner must not crash the server
        log_event(LOG, "job_error", job=job, run_id=run_id, error=str(e))
        return {"job": job, "run_id": run_id, "error": str(e)}
