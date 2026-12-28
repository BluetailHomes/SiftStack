"""Unit tests for the brain loader, DataSift retrieval, the shared teammate
message path, and the e2e scenario scorer (CEO-1219-BRAINSECRET / SATDEMO).

No secret, no network, no real brain file: OPS_BRAIN_B64 / OPS_BRAIN_PATH are set
per-test, Sift is never constructed against a live key, and run_scenarios is
driven with a stub orc. These prove:
  * app.brain() prefers OPS_BRAIN_B64, decodes in-memory, and FAILS CLOSED
    (returns "") on a decode error, on an empty value, and with no source at all
    (e8 condition 2), with a stable sha256 across CRLF/LF,
  * retrieval is uuid-first and flattens DataSift's nested address object,
  * the shared teammate path builds identical [system,user] messages for /chat
    and the e2e harness, and degrades to brain-only when no record is attached,
  * the scenario scorer is case-insensitive containment and run_scenarios skips
    real-record checks cleanly when no api/uuid is present and fails closed with
    no brain.
"""
import base64
import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import app  # noqa: E402
import retrieval  # noqa: E402
import teammate  # noqa: E402
import scenario_e2e  # noqa: E402
import qa_jobs  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_brain_env(monkeypatch):
    """Every test starts with no brain source and a clean loader cache so one
    test's base64 value never leaks into the next."""
    monkeypatch.delenv("OPS_BRAIN_B64", raising=False)
    monkeypatch.delenv("OPS_BRAIN_PATH", raising=False)
    app._BRAIN_CACHE.clear()
    yield
    app._BRAIN_CACHE.clear()


# --------------------------------------------------------------- app.brain()
def test_brain_prefers_b64_and_decodes_in_memory(monkeypatch):
    text = "FACT: Jackson County reference stack.\nSELLER-SAID nothing yet."
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    monkeypatch.setenv("OPS_BRAIN_B64", b64)
    assert app.brain() == text
    assert app.brain_sha256() == hashlib.sha256(
        text.encode("utf-8")).hexdigest()[:12]


def test_brain_b64_decode_error_fails_closed(monkeypatch):
    # Not valid base64 (validate=True rejects the stray punctuation/length).
    monkeypatch.setenv("OPS_BRAIN_B64", "!!!not base64!!!")
    assert app.brain() == ""          # fail closed, no raise
    assert app.brain_sha256() == ""


def test_brain_b64_empty_value_fails_closed(monkeypatch):
    monkeypatch.setenv("OPS_BRAIN_B64", "")   # set but empty -> no source
    assert app.brain() == ""
    assert app.brain_sha256() == ""


def test_brain_no_source_at_all_fails_closed(monkeypatch):
    # autouse fixture already deleted both env vars.
    assert app.brain() == ""
    assert app.brain_sha256() == ""


def test_brain_b64_non_utf8_fails_closed(monkeypatch):
    # Valid base64 of bytes that are not valid UTF-8 -> UnicodeDecodeError path.
    monkeypatch.setenv("OPS_BRAIN_B64", base64.b64encode(b"\xff\xfe").decode())
    assert app.brain() == ""
    assert app.brain_sha256() == ""


def test_brain_sha256_stable_across_crlf(monkeypatch):
    lf = "line one\nline two\n"
    crlf = "line one\r\nline two\r\n"
    monkeypatch.setenv("OPS_BRAIN_B64", base64.b64encode(lf.encode()).decode())
    sha_lf = app.brain_sha256()
    app._BRAIN_CACHE.clear()
    monkeypatch.setenv("OPS_BRAIN_B64", base64.b64encode(crlf.encode()).decode())
    assert app.brain_sha256() == sha_lf     # normalized -> same hash


def test_brain_falls_back_to_path_when_b64_unset(tmp_path, monkeypatch):
    p = tmp_path / "brain.md"
    p.write_text("path brain FACT", encoding="utf-8")
    monkeypatch.setenv("OPS_BRAIN_PATH", str(p))
    assert app.brain() == "path brain FACT"


def test_brain_b64_wins_over_path(tmp_path, monkeypatch):
    p = tmp_path / "brain.md"
    p.write_text("from path", encoding="utf-8")
    monkeypatch.setenv("OPS_BRAIN_PATH", str(p))
    monkeypatch.setenv("OPS_BRAIN_B64",
                       base64.b64encode(b"from b64").decode())
    assert app.brain() == "from b64"


# ------------------------------------------------ qa_jobs._brain() delegation
# The scheduled QA scan must read the SAME brain the /chat path does. The old
# qa_jobs._brain() read OPS_BRAIN_PATH only, so on Fly (deploy stages only
# OPS_BRAIN_B64) the scan saw "" and silently no-op'd (the 12-22 breakage).
# These assert it now delegates to app.brain(): B64-first and fail-closed.
def test_qa_brain_reads_b64_like_app(monkeypatch):
    text = "FACT: scan and chat share one brain."
    monkeypatch.setenv("OPS_BRAIN_B64",
                       base64.b64encode(text.encode("utf-8")).decode("ascii"))
    assert qa_jobs._brain() == text
    assert qa_jobs._brain() == app.brain()   # identical source


def test_qa_brain_fails_closed_with_no_source():
    # autouse fixture deleted both env vars -> scan must see "", not raise.
    assert qa_jobs._brain() == ""


def test_qa_brain_fails_closed_on_bad_b64(monkeypatch):
    monkeypatch.setenv("OPS_BRAIN_B64", "!!!not base64!!!")
    assert qa_jobs._brain() == ""


# --------------------------------------------------------------- retrieval
def test_find_uuid_matches_canonical_dashed_only():
    uuid = "1234abcd-12ab-34cd-56ef-1234567890ab"
    assert retrieval.find_uuid(f"look at {uuid} please") == uuid
    assert retrieval.find_uuid("no uuid here, just $12,345 and zip 64101") is None
    assert retrieval.find_uuid("") is None
    assert retrieval.find_uuid("deadbeef is 8 hex but not a uuid") is None


def test_flat_address_handles_nested_dict():
    rec = {"address": {"street": "123 Main St", "city": "Kansas City",
                       "state": "MO", "zip": "64101"}}
    assert retrieval._flat_address(rec) == "123 Main St, Kansas City, MO, 64101"


def test_flat_address_handles_flat_string_and_zip_aliases():
    assert retrieval._flat_address({"property_address": "9 Oak Ave"}) == "9 Oak Ave"
    rec = {"address": {"street": "5 Elm", "postal_code": "73101"}}
    assert retrieval._flat_address(rec) == "5 Elm, 73101"
    assert retrieval._flat_address({}) == ""


class _FakeSift:
    def __init__(self, rec=None, raise_on_get=False, tasks=None, notes=None):
        self._rec = rec or {}
        self._raise = raise_on_get
        self._tasks = tasks or []
        self._notes = notes or []

    def get_property(self, uuid):
        if self._raise:
            raise retrieval.SiftError("boom")
        return self._rec

    def tasks(self, uuid, max_rows=20):
        return self._tasks

    def messages(self, uuid, max_rows=12):
        return self._notes


def test_record_context_builds_fact_block():
    rec = {"address": {"street": "123 Main St", "city": "KC",
                       "state": "MO", "zip": "64101"},
           "status": "Warm Lead", "owner_name": "Estate of X"}
    block = retrieval.record_context(_FakeSift(rec), "u-1")
    assert "RECORD (FACT): u-1" in block
    assert "property_address (FACT): 123 Main St, KC, MO, 64101" in block
    assert "status (FACT): Warm Lead" in block


def test_record_context_read_error_degrades_to_missing():
    block = retrieval.record_context(_FakeSift(raise_on_get=True), "u-9")
    assert "could not be read" in block
    assert "MISSING" in block


def test_record_context_renders_task_notes_and_redacts_phones():
    # The decision limit lives in the task's `notes` field (Bug B). It must be
    # rendered, the dollar amount must survive, and a full phone number in the
    # note must be redacted to the last 4 (e8 GO privacy condition 2).
    rec = {"address": {"street": "123 Example St", "city": "Testville",
                       "state": "ZZ"}}
    tasks = [{"title": "Call seller 555-555-0628",
              "due_date": "2027-04-01",
              "notes": "YOUR LIMIT IS $72,000. Text only at 555-555-0628."}]
    block = retrieval.record_context(_FakeSift(rec, tasks=tasks), "u-1")
    assert "OPEN TASKS (FACT):" in block
    assert "note (FACT): YOUR LIMIT IS $72,000." in block
    # dollar amount preserved
    assert "$72,000" in block
    # full phone redacted to last 4 in both title and note; raw 7-digit gone
    assert "816-555-0628" not in block
    assert "...0628" in block


def test_record_context_renders_full_task_note_past_400_chars():
    # Real tasks put the authorized ceiling well past char 400: the
    # "YOUR LIMIT IS $72,000" line sits at ~char 419, after a long context
    # preamble. The old note[:400] cut dropped it, so the teammate never saw
    # the limit while a grep-for-"72,000" test still passed on a different
    # field. The whole note must survive. (/chat task-note fix, e8 GO 12-19.)
    rec = {"address": {"street": "123 Example St", "city": "Testville",
                       "state": "ZZ"}}
    preamble = "Context: " + ("seller background and condition notes. " * 12)
    assert len(preamble) > 400
    note_body = preamble + "YOUR LIMIT IS $72,000. Do not exceed."
    assert note_body.index("$72,000") > 400
    tasks = [{"title": "Follow up on written offer",
              "due_date": "2027-04-01",
              "notes": note_body}]
    block = retrieval.record_context(_FakeSift(rec, tasks=tasks), "u-1")
    # The limit past char 400 reaches the prompt in full, not truncated.
    assert "YOUR LIMIT IS $72,000. Do not exceed." in block
    assert "$72,000" in block


def test_record_context_redacts_phones_in_recent_notes():
    # Full phone numbers in a note body must be redacted to the last 4 before
    # the note reaches the prompt (e8 GO 12-19 ORCONFIG safeguard); the $ limit
    # and the note text itself must survive.
    rec = {"address": {"street": "123 Example St", "city": "Testville",
                       "state": "ZZ"}}
    notes = [{"message": "Seller texted from 555-555-0628, wants $72,000."}]
    block = retrieval.record_context(_FakeSift(rec, notes=notes), "u-1")
    assert "RECENT NOTES (FACT, newest first):" in block
    assert "wants $72,000" in block
    assert "555-555-0628" not in block
    assert "...0628" in block


def test_redact_phones_leaves_amounts_zips_dates():
    s = "$72,000 offer, zip 64101, due 2027-04-01, call 8165550628"
    out = retrieval._redact_phones(s)
    assert "$72,000" in out
    assert "64101" in out
    assert "2027-04-01" in out
    assert "8165550628" not in out
    assert "...0628" in out


# --------------------------------------------------------------- teammate
def test_build_messages_appends_labeling_rules():
    msgs = teammate.build_messages("BRAIN", "what should I offer?")
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[0]["content"].startswith("BRAIN")
    # The four labels must all be present (exact hyphenated SELLER-SAID token).
    for label in ("FACT", "SELLER-SAID", "ESTIMATE", "MISSING"):
        assert label in msgs[0]["content"]
    assert msgs[1] == {"role": "user", "content": "what should I offer?"}


def test_build_messages_includes_context_block_when_present():
    msgs = teammate.build_messages("BRAIN", "q", context="RECORD (FACT): u-1")
    assert "live READ from DataSift" in msgs[0]["content"]
    assert "RECORD (FACT): u-1" in msgs[0]["content"]


def test_build_messages_no_context_has_no_record_prefix():
    msgs = teammate.build_messages("BRAIN", "q")
    assert "live READ from DataSift" not in msgs[0]["content"]


def test_retrieve_context_empty_without_uuid(monkeypatch):
    monkeypatch.setenv("REISIFT_API_KEY", "x")
    assert teammate.retrieve_context("no record id in this question") == ""


def test_retrieve_context_empty_without_key(monkeypatch):
    monkeypatch.delenv("REISIFT_API_KEY", raising=False)
    uuid = "1234abcd-12ab-34cd-56ef-1234567890ab"
    assert teammate.retrieve_context(f"pull {uuid}") == ""


# --------------------------------------------------------------- scenario scorer
def test_score_case_insensitive_containment():
    ok, reasons = scenario_e2e._score("This is a FACT and a missing bit",
                                      ["fact", "MISSING"], ["seller-said"])
    assert ok and reasons == []


def test_score_reports_missing_and_present():
    ok, reasons = scenario_e2e._score("only an estimate here",
                                      ["FACT"], ["estimate"])
    assert not ok
    assert "missing:'FACT'" in reasons
    assert "present:'estimate'" in reasons


class _StubOrc:
    def __init__(self, answer):
        self.answer = answer

    def complete(self, task, messages, max_tokens=900, timeout=22.0):
        return self.answer


def test_run_scenarios_fails_closed_with_no_brain():
    out = scenario_e2e.run_scenarios(_StubOrc("x"), "")
    assert out["ok"] is False
    assert out["error"] == "no_brain"


def test_run_scenarios_skips_real_records_without_api(monkeypatch):
    # No api -> every REAL_RECORDS entry is reported skip, never crashes.
    monkeypatch.delenv("E2E_REAL_UUID_1", raising=False)
    monkeypatch.delenv("E2E_REAL_UUID_2", raising=False)
    # An answer carrying all four labels passes the all-labels scenario; most
    # others will fail, but we only assert the skip accounting + no exception.
    out = scenario_e2e.run_scenarios(
        _StubOrc("FACT SELLER-SAID ESTIMATE MISSING pull"), "BRAIN", api=None)
    assert out["counts"]["skipped"] == len(scenario_e2e.REAL_RECORDS)
    assert out["counts"]["total"] == len(scenario_e2e.SCENARIOS) + \
        len(scenario_e2e.REAL_RECORDS)
    assert "ok" in out
