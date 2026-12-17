"""A STOP under review keeps the owner's other numbers off Rahaf's call-back sheet (f5, 2026-12-16)."""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import daily_callbacks as dc  # noqa: E402

A, B = "8165550101", "8165550102"


def _ev(kind, owner, ts): return {"event_type": kind, "timestamp": ts, "source": "internal-api", "payload": {"owner": owner}}


AUTO = [_ev("owner.updated", {"primary_phone": [None, A]}, "2026-12-14 17:31:34"),
        _ev("owner.phone.status.updated", {"phone": A, "status": ["UNKNOWN", "CORRECT"]}, "2026-12-14 17:31:34")]
STOP = [_ev("owner.phone.status.updated", {"phone": A, "status": ["CORRECT", "DNC"]}, "2026-12-16 16:01:50")]


@pytest.mark.parametrize("evs,status,sheet,why", [(AUTO + STOP, "DNC", 0, "STOP under review"), (AUTO[1:] + STOP, "DNC", 0, "DNC / opted out"),
                                                  (AUTO, "CORRECT", 1, "")])
def test_a_callback_from_another_number(monkeypatch, evs, status, sheet, why):
    det = {"uuid": "p1", "status": None, "address": {"street": "1 Test St", "city": "X"}, "tags": [],
           "owner": {"first_name": "Pat", "phones": [{"number": A, "status": status}, {"number": B, "status": "UNKNOWN"}]}}
    sig = {"kind": "missed", "at": dt.datetime(2026, 12, 16, 11, 0), "owners": ["o1"], "number": B, "line": "", "duration": 0}
    monkeypatch.setattr(dc, "candidates", lambda *a: [dict(sig)]); monkeypatch.setattr(dc, "open_tasks", lambda api: {})
    monkeypatch.setattr(dc, "properties_for", lambda api, o: [{"uuid": "p1"}]); monkeypatch.setattr(dc.p, "property_logs", lambda api, u: evs)
    monkeypatch.setattr(dc, "followed_up", lambda *a: False)
    api = type("Api", (), {"call": lambda s, *a, **k: det})()
    r = dc.build(api, dt.datetime(2026, 12, 16), "c", None, dt.date(2026, 12, 16))
    assert len(r["leads"]) == sheet and (not why or [why in d for d in r["dropped"]] == [True])
