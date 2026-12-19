"""Scheduled Q:/A: scan job (CEO-1218-SATSETUP fallback path).

Finds seller records carrying a Rahaf "Q:" note with no matching "A: (AI draft)"
reply and drafts one answer per pending question, per e8's Q:/A: spec.

SAFETY
  * Dry by default. RUN_AGAINST_SELLERS must be "1" in the Fly env before this
    touches any seller record — gated here AND in job_runner. Until the Saturday
    demo it runs dry (drafts logged, nothing posted) and only against internal
    test records.
  * Sole write is add_note (via qa_processor.answer_one). Never changes status,
    stage, tags, phones or tasks; never contacts a seller; never answers the same
    Q: twice (dedupe by note id).
  * Shares DataSift read pacing with f5/98 through the Sift client.

The set of records to scan comes from QA_SCAN_UUIDS (comma-separated) for the
pilot. A query-based sweep is a later step, added only once the demo passes and
e8/Kaycie sign off on the scope.
"""
from __future__ import annotations

import os

from job_runner import RUN_AGAINST_SELLERS
from logging_config import get_logger, log_event
from openrouter_client import OpenRouterClient
from qa_processor import process_record
from sift_client import Sift

LOG = get_logger("ops.qa_jobs")


def _brain() -> str:
    path = os.environ.get("OPS_BRAIN_PATH", "")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return ""


def _scan_uuids() -> list[str]:
    raw = os.environ.get("QA_SCAN_UUIDS", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


def qa_scan_job(run_id: str, dry_run: bool) -> dict:
    """Entry point for job_runner.run_job. dry_run is forced True unless
    RUN_AGAINST_SELLERS=1; even then the pilot list is internal records only."""
    uuids = _scan_uuids()
    brain = _brain()
    if not brain:
        log_event(LOG, "qa_scan_no_brain", run_id=run_id)
        return {"ok": False, "reason": "brain not loaded", "answered": 0}
    if not uuids:
        log_event(LOG, "qa_scan_no_targets", run_id=run_id)
        return {"ok": True, "answered": 0, "records": 0}

    api = Sift()
    orc = OpenRouterClient()
    effective_dry = dry_run or not RUN_AGAINST_SELLERS
    answered = 0
    errors = 0
    for uuid in uuids:
        try:
            # process_record returns one result dict per pending Q: on the record.
            for r in process_record(api, orc, brain, uuid, dry_run=effective_dry):
                if r.get("posted") or r.get("dry_run"):
                    answered += 1
        except Exception as e:  # noqa: BLE001
            errors += 1
            log_event(LOG, "qa_scan_record_error", run_id=run_id, uuid=uuid, error=str(e))
    log_event(LOG, "qa_scan_done", run_id=run_id, records=len(uuids),
              answered=answered, errors=errors, dry_run=effective_dry)
    return {"ok": errors == 0, "records": len(uuids), "answered": answered,
            "errors": errors, "dry_run": effective_dry}
