import pytest
"""Tests for the inbound call watch (pm_text_sender.group_inbound_calls / call_message / run_call_watch)."""
import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pm_text_sender as pts  # noqa: E402

LINE_A = pts.SMS_LINE_NUMBERS["SMS Line A"]

@pytest.fixture(autouse=True)
def _our_lines(monkeypatch):
    """OUR_LINES now comes from a secret/env; tests use the lines defined in code."""
    monkeypatch.setattr(pts, "OUR_LINES", frozenset(set(pts.SMS_LINE_NUMBERS.values()) | set(pts.PM_LINES) | {pts.CALLBACK_LINE}))

CALLER = "8165550123"   # fictional (555-01xx); never a real seller in this public repo


def _call(utc, event="owner.call.missed", ext="x1", caller=CALLER, line=LINE_A, direction="inbound",
          duration=0, recording=None, first="Jane", last="Testcase", owner="own-1"):
    return {"event_type": event, "timestamp": utc, "resource_type": "owner", "resource": owner,
            "payload": {"call": {"direction": direction, "origin_number": caller,
                                 "destination_number": line, "external_id": ext,
                                 "duration": duration, "recording": recording, "owner": owner},
                        "extra_info": {"owner": {"first_name": first, "last_name": last}}}}


def _api(pages):
    api = MagicMock()

    def call(path):
        i = int(path.split("cursor=")[1]) if "cursor=" in path else 0
        r = {"results": pages[i]}
        if i + 1 < len(pages):
            r["next_cursor"] = str(i + 1)
        return r

    api.call.side_effect = call
    return api


# ---------------------------------------------------------------- line_label

def test_line_label():
    assert pts.line_label(LINE_A) == "SMS Line A"
    assert pts.line_label("+1" + LINE_A) == "SMS Line A"
    assert pts.line_label(pts.CALLBACK_LINE) == "callback line"
    assert pts.line_label("8165550000") == "line"


# ------------------------------------------------------- group_inbound_calls

def test_groups_fanout_by_call_and_merges_names():
    rows = [
        _call("2026-10-26 15:01:00", first="Jane", last="Testcase"),
        _call("2026-10-26 15:01:00", first="Mia", last="Testcase"),
        _call("2026-10-26 15:01:00", first="Jane", last="Testcase"),   # same owner twice
    ]
    [g] = pts.group_inbound_calls(rows)
    assert g["caller"] == CALLER and g["line"] == LINE_A
    assert g["names"] == ["Jane Testcase", "Mia Testcase"]
    assert g["missed"] is True


def test_skips_outbound_internal_and_other_events():
    rows = [
        _call("2026-10-26 15:01:00", direction="outbound", ext="o"),
        _call("2026-10-26 15:01:00", caller=pts.CALLBACK_LINE, ext="i"),   # our own line calling
        _call("2026-10-26 15:01:00", line="8165550000", ext="n"),          # not our line
        {"event_type": "owner.sms.received", "timestamp": "2026-10-26 15:01:00", "payload": {}},
    ]
    assert pts.group_inbound_calls(rows) == []


def test_answered_call_not_missed_and_sorted():
    rows = [_call("2026-10-26 16:00:00", event="owner.call.received", ext="b", duration=95),
            _call("2026-10-26 15:00:00", ext="a")]
    a, b = pts.group_inbound_calls(rows)
    assert a["missed"] is True and b["missed"] is False and b["duration"] == 95


# -------------------------------------------------------------- call_message

def _msg(**kw):
    [g] = pts.group_inbound_calls([_call("2026-10-26 15:01:00", **kw)])
    return pts.call_message(g)


def test_message_outcomes():
    assert _msg().endswith("missed call, no voicemail.")
    assert "left a voicemail. Recording is in smrtPhone (log in to play)." in _msg(recording="http://r")
    assert "answered, 95s." in _msg(event="owner.call.received", duration=95)
    m = _msg()
    assert m.startswith(f"Incoming call: caller …{CALLER[-4:]} (DataSift owner own-1) called SMS Line A")
    assert "10:01 AM" in m


def test_message_unknown_caller():
    assert "(not in DataSift)" in _msg(first="", last="", owner=None)


def test_message_in_datasift_without_owner_uuid():
    assert "(in DataSift)" in _msg(owner=None)


def test_message_never_leaks_name_number_or_recording():
    """The alert goes to the public workflow log, Slack and Chat (12-09 privacy fix)."""
    url = "https://rec.smrtphone.io/abc-0123456789abcdef.mp3"
    for kw in ({}, {"recording": url}, {"recording": url, "event": "owner.call.received", "duration": 80},
               {"owner": None}, {"first": "", "last": "", "owner": None}):
        m = _msg(**kw)
        assert "Jane" not in m and "Testcase" not in m
        assert url not in m and "rec.smrtphone.io" not in m and "http" not in m
        assert CALLER not in m and pts.fmt_phone(CALLER) not in m and CALLER[:6] not in m


def test_message_lists_up_to_three_owners():
    rows = [_call("2026-10-26 15:01:00", owner=f"own-{i}", first=f"N{i}") for i in range(5)]
    [g] = pts.group_inbound_calls(rows)
    assert g["owners"] == [f"own-{i}" for i in range(5)]
    assert "DataSift owner own-0, own-1, own-2 +2 more" in pts.call_message(g)


def test_group_keeps_private_fields_for_callback_sheet():
    """daily_callbacks (private Doc) still gets names, the full number and the recording."""
    [g] = pts.group_inbound_calls([_call("2026-10-26 15:01:00", recording="http://r")])
    assert g["names"] == ["Jane Testcase"] and g["caller"] == CALLER and g["recording"] == "http://r"


# ---------------------------------------------------------- fetch_events_since

def test_fetch_pages_and_stops_at_cutoff():
    p1 = [_call("2026-10-26 16:00:00")]
    p2 = [_call("2026-10-26 15:30:00"), _call("2026-10-26 14:00:00")]
    p3 = [_call("2026-10-26 15:59:00")]                      # never fetched
    api = _api([p1, p2, p3])
    got = pts.fetch_events_since(api, dt.datetime(2026, 10, 26, 10, 0))   # 10:00 CT = 15:00 UTC
    assert len(got) == 2
    assert api.call.call_count == 2


# ------------------------------------------------------------- run_call_watch

def _run(rows, now, monkeypatch, no_post=False, day=None):
    monkeypatch.setenv("REISIFT_API_KEY", "x")
    args = SimpleNamespace(day=day, window_min=6, no_post=no_post)
    chat, slack = MagicMock(), MagicMock()
    with patch.object(pts, "ct_now", return_value=now), \
         patch.object(pts, "Sift", return_value=_api([rows])), \
         patch.object(pts, "_google_chat", chat), patch.object(pts, "_slack", slack):
        assert pts.run_call_watch(args) == 0
    return chat, slack


NOW = dt.datetime(2026, 10, 26, 10, 5)   # CT


def test_posts_recent_call_only(monkeypatch):
    rows = [_call("2026-10-26 15:02:00", ext="new"), _call("2026-10-26 14:50:00", ext="old")]
    chat, slack = _run(rows, NOW, monkeypatch)
    chat.assert_called_once()
    assert "10:02 AM" in chat.call_args.args[0]
    slack.assert_called_once_with(chat.call_args.args[0])


def test_no_post_prints_only(monkeypatch, capsys):
    chat, slack = _run([_call("2026-10-26 15:02:00")], NOW, monkeypatch, no_post=True)
    chat.assert_not_called()
    slack.assert_not_called()
    out = capsys.readouterr().out
    assert "CALL: Incoming call: caller …" in out
    assert "Testcase" not in out and pts.fmt_phone(CALLER) not in out


# ------------------------------------------------------- run_call_watch --state

def _run_state(rows, now, monkeypatch, state):
    monkeypatch.setenv("REISIFT_API_KEY", "x")
    args = SimpleNamespace(day=None, window_min=6, no_post=False, state=str(state))
    chat = MagicMock()
    with patch.object(pts, "ct_now", return_value=now), \
         patch.object(pts, "Sift", return_value=_api([rows])), \
         patch.object(pts, "_google_chat", chat), patch.object(pts, "_slack", MagicMock()):
        assert pts.run_call_watch(args) == 0
    return chat.call_count


def test_state_posts_call_a_skipped_run_missed_and_never_twice(monkeypatch, tmp_path):
    state = tmp_path / "cw.json"
    # 10:05 CT run: nothing yet.
    assert _run_state([], NOW, monkeypatch, state) == 0
    # Call ends 10:08 CT (15:08 UTC); the 10:10 run is skipped; the 10:25 run is 17 min later,
    # outside the 6-min window, but the state looks back to 10:03.
    rows = [_call("2026-10-26 15:08:00", ext="late")]
    assert _run_state(rows, NOW + dt.timedelta(minutes=20), monkeypatch, state) == 1
    # Overlapping next run sees the same call: not posted again.
    assert _run_state(rows, NOW + dt.timedelta(minutes=25), monkeypatch, state) == 0


def test_no_state_file_uses_window(monkeypatch, tmp_path):
    rows = [_call("2026-10-26 14:50:00", ext="old")]   # 9:50 CT, outside the 6-min window
    assert _run_state(rows, NOW, monkeypatch, tmp_path / "none.json") == 0


# ------------------------------------------------ calls that never get an outcome (75, 2026-12-16)

def test_a_call_without_an_outcome_is_posted_once_after_ten_minutes(monkeypatch, tmp_path):
    state, at = tmp_path / "s.json", lambda m: NOW + dt.timedelta(minutes=m)
    rows = [_call("2026-10-26 15:05:00", event="owner.call.received", ext="r1")]
    assert [_run_state(rows, at(m), monkeypatch, state) for m in (1, 6, 11, 16, 21)] == [0, 0, 1, 0, 0]


def test_a_call_with_a_late_outcome_is_posted_once(monkeypatch, tmp_path):
    state, at = tmp_path / "s.json", lambda m: NOW + dt.timedelta(minutes=m)
    utc = lambda m: f"2026-10-26 15:{5 + m:02d}:00"
    rec, end = _call(utc(0), event="owner.call.received", ext="r1"), _call(utc(3), ext="r1")
    assert _run_state([rec], at(1), monkeypatch, state) == 0
    assert [_run_state([end, rec], at(m), monkeypatch, state) for m in (6, 11, 16)] == [1, 0, 0]


def test_the_message_says_no_outcome():
    g = pts.group_inbound_calls([_call("2026-10-26 15:01:00", event="owner.call.received")])[0]
    assert "no outcome recorded" in pts.call_message(g)
