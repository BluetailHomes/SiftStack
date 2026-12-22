"""QA-scan brain-source fix (ops-qa-brain-fix-2026-12-22).

The bug: qa_jobs._brain() read ONLY the on-disk OPS_BRAIN_PATH, but the Fly
deploy delivers the brain ONLY as OPS_BRAIN_B64 (no file is written), so the
scheduled qa_scan_job saw an empty brain on every run and returned
{"ok": False, "reason": "brain not loaded"} -- posting nothing -- even though
/health and /chat (which used app.brain(), B64-first) looked healthy.

The fix routes both callers through the shared brain_loader.load_brain(), which
is B64-first then path-fallback. These tests pin that:

  * _brain() returns a non-empty brain when ONLY OPS_BRAIN_B64 is set;
  * qa_scan_job gets past the "brain not loaded" gate in that same env;
  * a Q: note yields an A: draft in dry-run (nothing posted).

Fakes mirror tests/test_ops_qa_dedupe.py so the two stay in lockstep.
"""
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import brain_loader  # noqa: E402
import qa_jobs  # noqa: E402

BRAIN = "Bluetail answer standards: label every claim FACT/SELLER SAID/ESTIMATE/MISSING."
BRAIN_B64 = base64.b64encode(BRAIN.encode("utf-8")).decode("ascii")


class _FakeApi:
    """In-memory Sift stand-in (same shape as test_ops_qa_dedupe._FakeApi)."""

    def __init__(self, notes):
        self._notes = [dict(n) for n in notes]
        self.posted = []

    def messages(self, uuid, max_rows=100):
        return [dict(n) for n in self._notes]

    def add_note(self, uuid, note):
        self.posted.append(note)
        self._notes.append({"uuid": f"posted-{len(self.posted)}", "message": note})

    def get_property(self, uuid):
        return {"property_address": "123 Example St", "status": "Lead",
                "owner_name": "Owner Name"}

    def tasks(self, uuid, max_rows=20):
        return []


class _FakeOrc:
    def __init__(self):
        self.calls = 0

    def complete(self, task, messages, max_tokens=2000):
        self.calls += 1
        return ("A: (AI draft)\none-line answer\nWhat we know:\n"
                "- addr [FACT]\nNext step: call\nNeeds Kaycie? No")


@pytest.fixture(autouse=True)
def _brain_env(monkeypatch):
    """Only OPS_BRAIN_B64 is set -- exactly what the Fly deploy delivers. The
    on-disk path is explicitly absent so a regression to the old path-only
    loader would fail these tests."""
    monkeypatch.setenv("OPS_BRAIN_B64", BRAIN_B64)
    monkeypatch.delenv("OPS_BRAIN_PATH", raising=False)
    brain_loader._BRAIN_CACHE.clear()
    yield
    brain_loader._BRAIN_CACHE.clear()


def test_brain_loads_from_b64_only():
    """The unit-level regression: the shared loader (and thus _brain()) returns
    the real brain when ONLY OPS_BRAIN_B64 is set."""
    assert qa_jobs._brain() == BRAIN
    assert brain_loader.load_brain() == BRAIN


def test_qa_scan_job_passes_brain_gate_with_b64_only(monkeypatch):
    """qa_scan_job must NOT short-circuit with "brain not loaded" when the brain
    is present only as OPS_BRAIN_B64. (The old path-only _brain() returned ""
    here and the job posted nothing on every run.)"""
    monkeypatch.setenv("QA_SCAN_ENABLED", "1")
    monkeypatch.setenv("QA_SCAN_UUIDS", "rec-1")       # bypass the feed + cursor
    monkeypatch.setattr(qa_jobs, "_daily_count", lambda: 0)
    monkeypatch.setattr(qa_jobs, "Sift", lambda: _FakeApi([]))
    monkeypatch.setattr(qa_jobs, "OpenRouterClient", _FakeOrc)

    res = qa_jobs.qa_scan_job("test-run", dry_run=True)

    assert res.get("reason") != "brain not loaded"
    assert res.get("ok") is True
    assert res.get("dry_run") is True
    assert res.get("records") == 1


def test_qa_scan_job_drafts_answer_in_dry_run(monkeypatch):
    """A record carrying one pending Q: note produces exactly one A: draft in
    dry-run, and nothing is posted to the record."""
    monkeypatch.setenv("QA_SCAN_ENABLED", "1")
    monkeypatch.setenv("QA_SCAN_UUIDS", "rec-1")
    monkeypatch.setattr(qa_jobs, "_daily_count", lambda: 0)

    api = _FakeApi([{"uuid": "q1", "message": "Q: what should I offer?"}])
    orc = _FakeOrc()
    monkeypatch.setattr(qa_jobs, "Sift", lambda: api)
    monkeypatch.setattr(qa_jobs, "OpenRouterClient", lambda: orc)

    res = qa_jobs.qa_scan_job("test-run", dry_run=True)

    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["answered"] == 1          # the Q: was drafted
    assert orc.calls == 1                # the model was asked once
    assert api.posted == []              # dry-run posts nothing to the seller
