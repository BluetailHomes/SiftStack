"""Responder feed paging: a burst of >3,000 log events must not hide an earlier STOP (f5, 2026-12-13)."""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import sms_auto_responder as r  # noqa: E402

NOW = dt.datetime(2026, 12, 14, 16, 0, tzinfo=dt.timezone.utc)


def _events(n_burst: int):
    """Newest first: n_burst non-SMS events in the last 4 minutes, then a STOP 10 min ago, then old events."""
    ev = []
    for i in range(n_burst):
        ts = NOW - dt.timedelta(seconds=240 * i / max(n_burst, 1))
        ev.append({"timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"), "event_type": "property.tags.added"})
    ev.append({"timestamp": (NOW - dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
               "event_type": "owner.sms.received", "payload": {"sms": {"message": "STOP"}}})
    for i in range(300):
        ev.append({"timestamp": (NOW - dt.timedelta(hours=4, minutes=i)).strftime("%Y-%m-%d %H:%M:%S"),
                   "event_type": "owner.call.made"})
    return ev


class FakeDS(r.DataSift):
    def __init__(self, events, fail_at=None):
        super().__init__("k")
        self.events, self.calls, self.fail_at = events, 0, fail_at

    def get(self, path, **params):
        assert path == "/property/logs/"
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at:
            return {}
        start = int(params.get("cursor") or 0)
        page = self.events[start:start + params["limit"]]
        nxt = start + params["limit"]
        return {"results": page, "next_cursor": str(nxt) if nxt < len(self.events) else None}


SINCE = NOW - dt.timedelta(minutes=180)


def test_stop_behind_3950_event_burst_is_read():
    ds = FakeDS(_events(3950))
    out = ds.feed(SINCE)
    assert [e["payload"]["sms"]["message"] for e in out] == ["STOP"]
    assert ds.feed_truncated is False
    assert ds.calls == 40   # stops at the checkpoint (first event older than `since`), not at a fixed page count


def test_old_cap_would_have_missed_it():
    ds = FakeDS(_events(3950))
    assert ds.feed(SINCE, max_pages=30) == []
    assert ds.feed_truncated is True   # and now says so instead of returning quietly


def test_error_page_is_not_end_of_feed():
    ds = FakeDS(_events(3950), fail_at=5)
    assert ds.feed(SINCE) == []
    assert ds.feed_truncated is True


def test_time_budget_flags_truncation(monkeypatch):
    ds = FakeDS(_events(3950))
    monkeypatch.setattr(r.DataSift, "FEED_BUDGET_S", -1)
    ds.feed(SINCE)
    assert ds.feed_truncated is True


def test_quiet_feed_not_truncated():
    ds = FakeDS(_events(0))
    out = ds.feed(SINCE)
    assert len(out) == 1 and ds.feed_truncated is False and ds.calls == 1
