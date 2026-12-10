"""The repo is public and any signed-in GitHub user can download its workflow artifacts, so an
artifact may carry only the small run markers a later job reads (no phone numbers, names, streets
or message text). This pins every upload to that allowlist, and checks that each marker a job
downloads is still uploaded by the job it comes from."""
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows"

# path glob -> why it is safe and who reads it
ALLOWED = {
    "output/pm_texts/pm_done_*.json": "afternoon-texts outcome + counts; pm-check reads it",
    "output/pm_texts/audit_posted_*.json": "audit posted yes/no + counts; audit-check reads it",
    "output/pm_texts/topup_ready_*": "record ids, line labels, exclusion reasons; Monday am-start reads it",
}


def _workflows():
    return {p.name: yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(WF.glob("*.yml"))}


def _uploads():
    for name, wf in _workflows().items():
        for job_id, job in (wf.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("actions/upload-artifact"):
                    w = step.get("with") or {}
                    paths = [p.strip() for p in str(w.get("path", "")).splitlines() if p.strip()]
                    yield name, job_id, str(w.get("name", "")), paths


def test_every_artifact_upload_is_a_marker_only():
    bad = [(wf, job, art, p) for wf, job, art, paths in _uploads() for p in paths if p not in ALLOWED]
    assert not bad, "artifact uploads outside the marker allowlist (seller data would be public): %s" % bad


def test_no_whole_folder_uploads():
    for wf, job, art, paths in _uploads():
        for p in paths:
            assert not p.endswith("/"), "%s/%s uploads a whole folder: %s" % (wf, job, p)


def test_markers_that_jobs_download_are_still_uploaded():
    ups = {(art.split("-${{")[0]): paths for _, _, art, paths in _uploads()}
    assert "output/pm_texts/pm_done_*.json" in ups.get("pm-texts", [])          # pm-check
    assert "output/pm_texts/audit_posted_*.json" in ups.get("audit", [])        # audit-check
    assert "output/pm_texts/topup_ready_*" in ups.get("weekly-topup", [])       # Monday am-start
    text = (WF / "pm-text-sender.yml").read_text(encoding="utf-8")
    for needed in ('-n "pm-texts-$RUN"', '-n "audit-$RUN"', '-n "weekly-topup-$RUN"'):
        assert needed in text, needed


def test_no_retired_artifact_names_remain():
    names = {art.split("-${{")[0] for _, _, art, _ in _uploads()}
    assert not names & {"responder-run", "am-start", "holiday-drip-pause"}, names
