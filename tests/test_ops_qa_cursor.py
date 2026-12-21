"""Cursor-safety tests for the Q:/A: scan working set (fix #1, CEO-1219-QALIVE).

The scan's high-water cursor used to be set to the newest event seen on each
clean pass, then the next pass broke the feed walk at the first event <= cursor.
A note written just before a scan but surfaced in the feed a few seconds later
(near-tail feed ordering is not guaranteed) could land just behind the newest
timestamp, so the cursor leapfrogged it and it was never answered.

Fix #1 lags the stored cursor behind the newest event by CURSOR_LAG_SECONDS, so
the next run re-walks the trailing window. These tests prove, with no network:
  * the returned cursor is lagged behind the newest event, and round-trips,
  * a straddled event (ts inside the lag window) is re-walked on the next pass,
    while an event older than the lagged cursor is correctly skipped,
  * the cursor never moves backward,
  * the re-walk does not produce a second answer (the per-Q marker suppresses it),
  * _parse_ts tolerates both the feed's space separator and 'T'/'Z'.
"""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import qa_jobs  # noqa: E402
import qa_processor  # noqa: E402


RAHAF = "rahaf@bluetailhomes.com"
UUID_A = "aaaaaaaa-0000-0000-0000-000000000001"
UUID_B = "bbbbbbbb-0000-0000-0000-000000000002"


def _q_event(uuid: str, ts: str) -> dict:
    return {
        "event_type": qa_jobs.NOTE_ADD,
        "author_extra_info": {"email": RAHAF},
        "resource_type": "property",
        "resource": uuid,
        "timestamp": ts,
        "payload": {"message": "Q: what should I offer?"},
    }


class _FakeApi:
    """Yields a fixed, newest-first event list from account_logs()."""

    def __init__(self, events):
        self._events = events

    def account_logs(self, max_pages: int = 50):
        yield from self._events


def _set_cursor(tmp_path, monkeypatch, value):
    cursor = tmp_path / "qa_scan_cursor.json"
    monkeypatch.setattr(qa_jobs, "_CURSOR", cursor)
    if value is not None:
        cursor.write_text('{"ts": "%s"}' % value)
    return cursor


# ---------------------------------------------------------------- _parse_ts

def test_parse_ts_space_and_t_separators_equal():
    a = qa_jobs._parse_ts("2026-12-21 09:15:00")
    b = qa_jobs._parse_ts("2026-12-21T09:15:00")
    assert a is not None and a == b
    # trailing Z == explicit +00:00
    assert qa_jobs._parse_ts("2026-12-21T09:15:00Z") == qa_jobs._parse_ts(
        "2026-12-21T09:15:00+00:00")


def test_parse_ts_bad_input_returns_none():
    assert qa_jobs._parse_ts("") is None
    assert qa_jobs._parse_ts(None) is None
    assert qa_jobs._parse_ts("not-a-date") is None


# ---------------------------------------------------------------- cursor lag

def test_cursor_is_lagged_behind_newest(tmp_path, monkeypatch):
    _set_cursor(tmp_path, monkeypatch, None)
    newest = "2026-12-21 10:00:00"
    api = _FakeApi([_q_event(UUID_A, newest),
                    _q_event(UUID_B, "2026-12-21 09:00:00")])
    seen, cursor = qa_jobs._working_set(api)
    assert seen == [UUID_A, UUID_B]
    lag = qa_jobs.CURSOR_LAG_SECONDS
    expected = qa_jobs._parse_ts(newest) - dt.timedelta(seconds=lag)
    assert qa_jobs._parse_ts(cursor) == expected
    # strictly behind the newest event
    assert qa_jobs._parse_ts(cursor) < qa_jobs._parse_ts(newest)


def test_straddled_event_is_rewalked_old_event_skipped(tmp_path, monkeypatch):
    # Previous run saw newest=10:00 and stored cursor = 10:00 - 20min = 09:40.
    cursor_val = (qa_jobs._parse_ts("2026-12-21 10:00:00")
                  - dt.timedelta(seconds=qa_jobs.CURSOR_LAG_SECONDS)).isoformat()
    _set_cursor(tmp_path, monkeypatch, cursor_val)
    # New feed: a straddled event at 09:50 (INSIDE the lag window, > cursor) and
    # an old event at 09:30 (< cursor). Only the straddled one must be re-walked.
    api = _FakeApi([_q_event(UUID_A, "2026-12-21 09:50:00"),
                    _q_event(UUID_B, "2026-12-21 09:30:00")])
    seen, _ = qa_jobs._working_set(api)
    assert seen == [UUID_A]           # straddled re-walked
    assert UUID_B not in seen         # older-than-cursor skipped


def test_cursor_never_moves_backward(tmp_path, monkeypatch):
    # Stored cursor is AHEAD of (newest - lag): keep the stored cursor.
    stored = "2026-12-21 09:59:00"
    _set_cursor(tmp_path, monkeypatch, stored)
    api = _FakeApi([_q_event(UUID_A, "2026-12-21 10:00:00")])
    _, cursor = qa_jobs._working_set(api)
    assert qa_jobs._parse_ts(cursor) == qa_jobs._parse_ts(stored)


def test_unparseable_feed_ts_degrades_to_raw_newest(tmp_path, monkeypatch):
    _set_cursor(tmp_path, monkeypatch, None)
    api = _FakeApi([_q_event(UUID_A, "garbage-ts")])
    _, cursor = qa_jobs._working_set(api)
    assert cursor == "garbage-ts"     # raw newest, no lag, still terminates


# -------------------------------------------- re-walk does not double-answer

class _DedupeApi:
    """Record already carries an A: note whose marker matches the only Q.

    With a matching marker present, process_record must answer nothing even when
    the record is re-walked into the working set (straddle). The Q carries a real
    id and the marker references it, so this holds under both fix #1 and fix #2."""

    def __init__(self):
        self.posted = []

    def messages(self, uuid, max_rows=200):
        return [
            {"id": "q1", "message": "Q: what should I offer?"},
            {"message": "A: (AI draft) ...\n\n[ai-qa re:q1]"},
        ]

    def get_property(self, uuid):
        return {}

    def tasks(self, uuid, max_rows=100):
        return []

    def add_note(self, uuid, text):
        self.posted.append((uuid, text))
        return {"ok": True}


def test_rewalk_does_not_double_answer(monkeypatch):
    api = _DedupeApi()

    def _boom(*a, **k):
        raise AssertionError("model must not be called for an already-answered Q")

    orc = type("Orc", (), {"complete": staticmethod(_boom)})()
    out = list(qa_processor.process_record(api, orc, "brain", UUID_A, dry_run=True))
    assert out == []
    assert api.posted == []
