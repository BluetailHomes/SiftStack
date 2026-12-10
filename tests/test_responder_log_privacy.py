"""The responder's workflow log is PUBLIC (public repo): no street address, no message text, no
suggested reply and only the last 4 digits of any phone number. All data here is fictional."""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import sms_auto_responder as r  # noqa: E402

NUMBER = "8165550123"
STREET = "123 Testcase Ln"
TEXT = "Yes I might sell, call me at home on Testcase Ln"
REPLY = "Thanks Jane, is 123 Testcase Ln still yours?"


def _result(**more):
    res = {"ts": "2026-12-10T15:00:00Z", "from": NUMBER, "text": TEXT, "action": "draft",
           "property": "prop-uuid-1", "street": STREET,
           "classification": {"category": "interested", "needs_human": True, "reply": REPLY}}
    res.update(more)
    return res


def _assert_private(line: str):
    assert NUMBER not in line and "555-0123" not in line and "5550123" not in line
    assert STREET not in line and "Testcase" not in line
    assert "might sell" not in line and "Thanks" not in line


def test_last4():
    assert r.last4(NUMBER) == "…0123"
    assert r.last4("+1 (816) 555-0123") == "…0123"
    assert r.last4(None) == "…????"


def test_log_line_keeps_only_safe_fields():
    line = r.log_line(_result())
    _assert_private(line)
    assert "prop-uuid-1" in line and "…0123" in line and "interested" in line and "[HUMAN]" in line


def test_log_line_unmatched_and_skipped():
    line = r.log_line({"ts": "t", "from": NUMBER, "text": TEXT, "action": "skip", "why": "already handled"})
    _assert_private(line)
    assert "property -" in line and "already handled" in line


class _DS:
    def __init__(self, fail=False):
        self.fail = fail

    def set_phone_status(self, owner_uuid, ph, status):
        if self.fail:
            raise RuntimeError("boom")
        return True


def _owner():
    return {"uuid": "own-1", "phones": [{"number": NUMBER, "status": "UNKNOWN"}]}


def test_dnc_mark_logs_last4_only(caplog):
    with caplog.at_level(logging.INFO, logger="sms_auto_responder"):
        line = r.mark_number_dnc_if_stop(_DS(), _owner(), NUMBER, {"category": "stop"})
    assert "0123" in line and NUMBER not in line
    assert caplog.records and all(NUMBER not in rec.getMessage() for rec in caplog.records)
    assert any("…0123" in rec.getMessage() for rec in caplog.records)


def test_dnc_mark_failure_logs_and_returns_last4_only(caplog):
    with caplog.at_level(logging.INFO, logger="sms_auto_responder"):
        line = r.mark_number_dnc_if_stop(_DS(fail=True), _owner(), NUMBER, {"category": "stop"})
    assert "FAILED" in line and "0123" in line and NUMBER not in line
    assert caplog.records and all(NUMBER not in rec.getMessage() for rec in caplog.records)


def test_add_number_dnc_returns_last4_only(caplog):
    owner = {"uuid": "own-1", "phones": []}
    with caplog.at_level(logging.INFO, logger="sms_auto_responder"):
        ok = r.add_number_dnc_if_stop(_DS(), owner, NUMBER, {"category": "stop"})
        bad = r.add_number_dnc_if_stop(_DS(fail=True), owner, NUMBER, {"category": "stop"})
    assert "0123" in ok and NUMBER not in ok
    assert "0123" in bad and NUMBER not in bad
    assert all(NUMBER not in rec.getMessage() for rec in caplog.records)
