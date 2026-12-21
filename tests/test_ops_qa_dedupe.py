"""Fix #2 (CEO-1219-QALIVE): QA note dedupe keys on the real row id/uuid.

Before the fix, qa_processor read str(note.get("id")) for every DataSift
message row. Live rows have no 'id' (they key on 'uuid'), so the id was the
literal string 'None' for every note: only the FIRST Q: per record was ever
answered (a second Q: collided on the shared '[ai-qa re:None]' marker and was
suppressed), and every AI marker written was literally '[ai-qa re:None]'.

These tests cover:
  * pending_questions / markers use the real uuid when there is no 'id';
  * a second Q: on the same record is answered exactly once;
  * the fallback-prefix answer note counts as "answered";
  * the legacy '[ai-qa re:None]' migration guard treats the oldest Q: as
    already answered, so switching markers to real ids does NOT cause a
    second answer to an already-answered Q:.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import qa_processor as qp  # noqa: E402

BRAIN = "Bluetail answer standards: label every claim FACT/SELLER SAID/ESTIMATE/MISSING."


def _marker(note_text: str) -> str:
    m = re.search(r"\[ai-qa re:([^\]]+)\]", note_text)
    return m.group(1) if m else ""


class _FakeApi:
    """In-memory Sift stand-in. messages() returns the live note list; add_note()
    appends a posted note so a re-read sees it (dedupe recheck path)."""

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


def test_q_id_prefers_id_else_uuid_never_none():
    assert qp._q_id({"id": "abc"}) == "abc"
    assert qp._q_id({"uuid": "u1"}) == "u1"
    assert qp._q_id({"id": None, "uuid": "u1"}) == "u1"
    assert qp._q_id({}) == ""  # never the string "None"


def test_pending_uses_uuid_when_no_id():
    notes = [{"uuid": "u1", "message": "Q: first?"}]
    assert [qp._q_id(n) for n in qp.pending_questions(notes)] == ["u1"]


def test_marker_carries_real_uuid_not_none():
    api = _FakeApi([{"uuid": "u1", "message": "Q: what should I offer?"}])
    orc = _FakeOrc()
    qp.process_record(api, orc, BRAIN, "rec", dry_run=False)
    assert len(api.posted) == 1
    assert "[ai-qa re:u1]" in api.posted[0]
    assert "[ai-qa re:None]" not in api.posted[0]


def test_two_questions_each_answered_once():
    notes = [
        {"uuid": "u1", "message": "Q: first?", "created_at": "2026-12-20T09:00:00Z"},
        {"uuid": "u2", "message": "Q: second?", "created_at": "2026-12-20T10:00:00Z"},
    ]
    api = _FakeApi(notes)
    orc = _FakeOrc()
    qp.process_record(api, orc, BRAIN, "rec", dry_run=False)
    assert len(api.posted) == 2
    assert sorted(_marker(p) for p in api.posted) == ["u1", "u2"]
    # A second pass answers nothing (both now carry a real-id marker).
    before = len(api.posted)
    qp.process_record(api, orc, BRAIN, "rec", dry_run=False)
    assert len(api.posted) == before


def test_fallback_prefix_note_counts_as_answered():
    notes = [
        {"uuid": "u1", "message": "Q: first?"},
        {"uuid": "a1", "message": qp.FALLBACK_PREFIX + "\nfacts\n\n[ai-qa re:u1]"},
    ]
    assert qp.pending_questions(notes) == []


def test_legacy_none_marker_maps_to_oldest_q():
    # One Q: already answered by a LEGACY '[ai-qa re:None]' note; a NEW Q: arrives.
    notes = [
        {"uuid": "u1", "message": "Q: first?", "created_at": "2026-12-20T09:00:00Z"},
        {"uuid": "aOld", "message": "A: (AI draft)\nold answer\n\n[ai-qa re:None]",
         "created_at": "2026-12-20T09:05:00Z"},
        {"uuid": "u2", "message": "Q: second?", "created_at": "2026-12-21T09:00:00Z"},
    ]
    answered = qp._answered_q_ids(notes)
    assert "u1" in answered            # legacy None mapped to the oldest Q:
    assert "None" not in answered      # the literal 'None' is never an answer id
    assert [qp._q_id(n) for n in qp.pending_questions(notes)] == ["u2"]


def test_legacy_none_guard_blocks_second_answer_end_to_end():
    notes = [
        {"uuid": "u1", "message": "Q: first?", "created_at": "2026-12-20T09:00:00Z"},
        {"uuid": "aOld", "message": "A: (AI draft)\nold answer\n\n[ai-qa re:None]",
         "created_at": "2026-12-20T09:05:00Z"},
        {"uuid": "u2", "message": "Q: second?", "created_at": "2026-12-21T09:00:00Z"},
    ]
    api = _FakeApi(notes)
    orc = _FakeOrc()
    qp.process_record(api, orc, BRAIN, "rec", dry_run=False)
    # Only the NEW Q: is answered; the already-answered oldest Q: is left alone.
    assert len(api.posted) == 1
    assert "[ai-qa re:u2]" in api.posted[0]


def test_legacy_none_with_single_q_is_fully_answered():
    # The exact live shape: one Q:, one legacy None answer, no new Q:. Nothing pending.
    notes = [
        {"uuid": "u1", "message": "Q: only?", "created_at": "2026-12-20T09:00:00Z"},
        {"uuid": "aOld", "message": "A: (AI draft)\nans\n\n[ai-qa re:None]",
         "created_at": "2026-12-20T09:05:00Z"},
    ]
    assert qp.pending_questions(notes) == []
