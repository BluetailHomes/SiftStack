"""Narrow pm-texts loader (load_day_calls): account-log paging, call-owner extraction, failure
-> error (never a quiet zero), and the run outcome labels."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import pm_text_sender as pts  # noqa: E402
from test_audit_reliability import FakeSift, _call_ev, _det, OWNER_A, DAY, CALLER  # noqa: E402


class NarrowSift(FakeSift):
    """Adds account logs (paged by cursor) and owner search on top of FakeSift."""

    def __init__(self, acct_pages, owner_props, logs, details, fail_acct=False, **kw):
        super().__init__(logs, details, **kw)
        self.acct_pages, self.owner_props, self.fail_acct = acct_pages, owner_props, fail_acct
        self.searches = []

    def call(self, path, method="GET", body=None, override=None):
        if path.startswith("/api/internal/property/logs/?"):
            if self.fail_acct:
                raise RuntimeError("HTTP 504")
            i = int(path.split("cursor=")[1]) if "cursor=" in path else 0
            nxt = str(i + 1) if i + 1 < len(self.acct_pages) else None
            return {"results": self.acct_pages[i], "next_cursor": nxt}
        return super().call(path, method, body, override)

    def search(self, f):
        self.searches.append(f)
        return [{"uuid": u} for o in f["owners"] for u in self.owner_props.get(o, [])]


def _acct(owner, kind="owner.call.made", via_payload=False):
    e = {"event_type": kind, "timestamp": "2026-10-26T15:00:00Z", "payload": {"call": {}}}
    if via_payload:
        e["payload"]["call"]["owner"] = {"uuid": owner}
    else:
        e.update(resource=owner, resource_type="owner")
    return e


def test_day_bounds_utc_cst_and_cdt():
    assert pts.day_bounds_utc("2026-12-02") == ("2026-12-02T06:00:00", "2026-12-03T06:00:00")
    assert pts.day_bounds_utc("2026-07-15") == ("2026-07-15T05:00:00", "2026-07-16T05:00:00")


def test_call_owner_uuids_reads_resource_and_payload_and_ignores_sms():
    evs = [_acct("o1"), _acct("o2", via_payload=True), _acct("o3", kind="owner.sms.sent"),
           {"event_type": "owner.call.answered", "payload": {"call": {"owner": "o4"}}}]
    assert pts.call_owner_uuids(evs) == {"o1", "o2", "o4"}


def test_load_day_calls_pages_all_logs_and_models_called_records():
    pages = [[_acct("o1")], [_acct("o2"), _acct("o1")]]
    api = NarrowSift(pages, {"o1": ["p1"], "o2": ["p2", "p1"]},
                     {"p1": [_call_ev("c1", "x1", OWNER_A)], "p2": [_call_ev("c2", "x2", OWNER_A)]},
                     {"p1": _det(), "p2": _det()})
    stats = {}
    models = pts.load_day_calls(api, DAY, CALLER, stats)
    assert sorted(m["uuid"] for m in models) == ["p1", "p2"]          # p1 deduped across owners
    assert stats == {"selected": 2, "skipped": 0, "errors": 0, "call_owners": 2}
    assert all(s["property_type"] == "clean" for s in api.searches)


def test_load_day_calls_failed_retrieval_raises_and_counts_error():
    api = NarrowSift([[]], {}, {}, {}, fail_acct=True)
    stats = {}
    with pytest.raises(RuntimeError):
        pts.load_day_calls(api, DAY, CALLER, stats)
    assert stats["errors"] == 1


def test_account_logs_cap_raises_instead_of_truncating():
    api = NarrowSift([[_acct("o1")] * 3, [_acct("o2")] * 3], {}, {}, {})
    with pytest.raises(RuntimeError, match="cap"):
        pts.account_logs(api, "a", "b", cap=4)


def test_load_day_calls_unreadable_record_is_skipped_not_silent():
    api = NarrowSift([[_acct("o1")]], {"o1": ["p1", "p2"]},
                     {"p1": [_call_ev("c1", "x1", OWNER_A)], "p2": []}, {"p1": _det(), "p2": _det()},
                     fail_logs={"p2"})
    stats = {}
    assert [m["uuid"] for m in pts.load_day_calls(api, DAY, CALLER, stats)] == ["p1"]
    assert stats["skipped"] == 1
    assert pts.pm_outcome(stats, 0) == "PARTIAL"


def test_pm_outcome_labels():
    clean = {"selected": 5, "skipped": 0, "errors": 0}
    assert pts.pm_outcome(clean, 3) == "OK"
    assert pts.pm_outcome(clean, 0) == "OK - ZERO ELIGIBLE"
    assert pts.pm_outcome(clean, 0, held_unreadable=1) == "PARTIAL"
    assert pts.pm_outcome({**clean, "errors": 1}, 0) == "PARTIAL"


def test_run_pm_texts_exits_2_and_says_failed_when_logs_unreadable(monkeypatch, capsys, tmp_path):
    from argparse import Namespace
    api = NarrowSift([[]], {}, {}, {}, fail_acct=True)
    monkeypatch.setattr(pts, "Sift", lambda key: api)
    monkeypatch.setattr(pts, "_env", lambda k, *a, **kw: "x")
    monkeypatch.setattr(pts, "STATE_DIR", tmp_path)
    args = Namespace(day=DAY, send=False, full_load=False, force=False, only_between=None, slack=False)
    rc = pts.run_pm_texts(args)
    assert rc == 2
    assert "FAILED" in capsys.readouterr().out


# --- pm_done marker + next-morning pm-check -------------------------------------------------
import json as _json
from argparse import Namespace as _NS


def _marker(folder, day, outcome, sub="run1"):
    d = folder / sub
    d.mkdir(parents=True, exist_ok=True)
    (d / f"pm_done_{day}.json").write_text(_json.dumps({"day": day, "outcome": outcome, "mode": "DRY RUN", "stats": {}}), encoding="utf-8")


def test_pm_marker_problem_states(tmp_path):
    import pm_text_sender as p
    assert "no afternoon-texts run" in p.pm_marker_problem(tmp_path, "2026-12-01")
    _marker(tmp_path, "2026-12-01", "FAILED")
    assert "FAILED" in p.pm_marker_problem(tmp_path, "2026-12-01")
    _marker(tmp_path, "2026-12-01", "PARTIAL", "run2")
    assert "PARTIAL" in p.pm_marker_problem(tmp_path, "2026-12-01")
    _marker(tmp_path, "2026-12-01", "OK - ZERO ELIGIBLE", "run3")   # a clean re-run clears it
    assert p.pm_marker_problem(tmp_path, "2026-12-01") is None


def test_run_pm_check_exit_codes(tmp_path):
    import pm_text_sender as p
    args = _NS(day="2026-12-01", markers=str(tmp_path), slack=False)
    assert p.run_pm_check(args) == 1
    _marker(tmp_path, "2026-12-01", "OK")
    assert p.run_pm_check(args) == 0


def test_marker_written_on_failure_not_on_backtest(tmp_path, monkeypatch):
    import pm_text_sender as p
    monkeypatch.setattr(p, "STATE_DIR", tmp_path)
    p._pm_marker(_NS(day=None), "2026-12-01", "FAILED", "DRY RUN", {"errors": 1})
    assert _json.loads((tmp_path / "pm_done_2026-12-01.json").read_text())["outcome"] == "FAILED"
    p._pm_marker(_NS(day="2026-11-20"), "2026-11-20", "OK", "DRY RUN", {})
    assert not (tmp_path / "pm_done_2026-11-20.json").exists()
