"""Tests for weekly_topup.report(): the Batch-tag-exists warning shows in dry runs too."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from weekly_topup import report  # noqa: E402


def _plan():
    return {"eligible": [{"rung": "X", "line": "SMS Line A", "primary_change": True}],
            "mail_only": [], "rungs_used": [], "rungs_added": [], "rungs_missing": [],
            "pool_by_rung": {"X": 1}, "skipped": {}}


def test_dry_run_warns_when_batch_exists():
    first = report(_plan(), "2026-10-26", 1, batch_exists=True).splitlines()[0]
    assert "Batch 2026-10-26 already exists" in first
    assert "a live run would refuse" in first


def test_live_force_says_overriding():
    first = report(_plan(), "2026-10-26", 1, live=True, batch_exists=True, force=True).splitlines()[0]
    assert "--force is overriding" in first


def test_no_warning_when_batch_missing():
    first = report(_plan(), "2026-10-26", 1).splitlines()[0]
    assert first.startswith("Weekly top-up plan")


def test_report_shows_score_order():
    p = _plan()
    p["eligible"] = [dict(p["eligible"][0], score=16), dict(p["eligible"][0], score=11)]
    assert "batch scores 16 down to 11 (avg 13.5)" in report(p, "2026-10-26", 2)


def test_rungs_include_notice_of_default_lowest_first():
    from weekly_topup import RUNGS
    assert RUNGS[0] == "Jackson - Priority 1 - Absentee + Notice of Default - 1.7 doors per deal"
    assert "Jackson - Priority 1 - Notice of Default - 7.1 doors per deal" in RUNGS


def _index():
    import weekly_topup as w
    idx = w.OwnerIndex.__new__(w.OwnerIndex)
    from collections import defaultdict
    idx.by_owner, idx.by_key, idx.by_phone = defaultdict(set), defaultdict(set), defaultdict(set)
    idx.unreadable = 2
    idx.by_owner["own-1"].add(("declined (not_interested)", "prop-A"))
    idx.by_key["jane doe|123 main"].add(("active (new_lead)", "prop-B"))
    idx.by_phone["8165551234"].add(("tagged 'Do Not Market'", "prop-C"))
    return idx


def test_owner_index_round_trip_blocks_the_same(tmp_path, monkeypatch):
    import weekly_topup as w
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    idx = _index()
    idx.save(w.index_path("2026-11-23"))
    back = w.load_owner_index("2026-11-23")
    assert back is not None and back.unreadable == 2
    d = {"owner": {"uuid": "own-1", "phones": [{"number": "8165551234"}]}}
    assert back.block("prop-X", d) == idx.block("prop-X", d)
    assert "declined" in back.block("prop-X", d) and "Do Not Market" in back.block("prop-X", d)
    assert back.block("prop-A", {"owner": {"uuid": "own-1"}}) is None  # its own property never blocks


def test_stale_or_missing_index_is_rebuilt(tmp_path, monkeypatch):
    import datetime as dt
    import weekly_topup as w
    monkeypatch.setattr(w, "STATE_DIR", tmp_path)
    assert w.load_owner_index("2026-11-23") is None
    _index().save(w.index_path("2026-11-23"))
    later = w.ct_now() + w.INDEX_MAX_AGE + dt.timedelta(minutes=1)
    assert w.load_owner_index("2026-11-23", now=later) is None
    assert w.load_owner_index("2026-11-30") is None  # another Monday's batch
    w.index_path("2026-11-23").write_text("{not json", encoding="utf-8")
    assert w.load_owner_index("2026-11-23") is None


def _rec(tags):
    return {"tags": tags, "status": None, "assigned_to": None, "owner": {"type": "person", "first_name": "Ann"},
            "sms_attempts": 0, "predictivecall_attempts": 0}


def test_obituary_blocked_until_dp_cleared():
    from weekly_topup import skip_reason
    deep = "probate/obituary (deep prospecting)"
    assert skip_reason(_rec(["Obituary P1", "Obit 6mo+"])) == deep                          # not researched yet
    assert skip_reason(_rec(["Obit 6mo+", "DP Researched", "DP Review"]))                   # awaiting review
    assert skip_reason(_rec(["Obit 6mo+", "DP Researched", "Deep Prospecting"]))            # heir case
    assert skip_reason(_rec(["Obit 6mo+", "Probate", "DP Researched"])) == deep             # probate still waits
    assert skip_reason(_rec(["Obituary P1", "Obit 6mo+", "DP Researched"])) != deep         # cleared


# --- SMS line routing and same-batch capacity (2026-11-30) -------------------------------------

STL_CO = "St. Louis County - Notice of Default - 6.0 doors per deal"
STL_CITY = "St. Louis City - Out-of-State + Other Lien - 7.0 doors per deal"
GREENE = "Greene - High Equity + Vacant - 10.8 doors per deal"
JACKSON = "Jackson - Free & Clear + Vacant - 18.9 doors per deal"


def _recs(rung, n, start=0):
    return [{"uuid": f"{rung[:6]}-{i}", "rung": rung} for i in range(start, start + n)]


class _FakeApi:
    """Tags by title, and properties that carry tags: enough for line_load() and apply()'s pre-write checks."""

    def __init__(self, props, histories=None):  # props: {uuid: [tag titles]}
        self.props = props
        self.histories = histories or []
        titles = sorted({t for ts in props.values() for t in ts})
        self.tags = {t: f"tag-{i}" for i, t in enumerate(titles)}
        self.writes = []

    def call(self, path, method="GET", body=None, **kw):
        if path.startswith("/api/internal/tag/"):
            return {"results": [{"title": t, "uuid": u} for t, u in self.tags.items()]}
        if path.startswith("/api/internal/drip-campaign-history/"):
            return {"results": self.histories, "next": None}
        if method != "GET":
            self.writes.append((path, method))
            return {}
        u = path.rstrip("/").rsplit("/", 1)[-1]
        return {"uuid": u, "tags": [{"title": t} for t in self.props[u]]}

    def search(self, must):
        want = {t for t, u in self.tags.items() if u in must.get("any_tags", [])}
        return [{"uuid": u} for u, ts in self.props.items() if want & set(ts)]


def test_line_cap_matches_am_start_capacity():
    from pm_text_sender import line_capacity
    from weekly_topup import LINE_CAP
    assert LINE_CAP == line_capacity(0, 0, 0) == 9


def test_st_louis_county_and_city_route_to_stl_lines_only():
    from weekly_topup import LINES, STL_LINES, assign_lines
    recs = _recs(STL_CO, 20) + _recs(STL_CITY, 10) + _recs(GREENE, 15) + _recs(JACKSON, 15) + \
        [{"uuid": "obit-1", "rung": "Obituary P1 - DP cleared"}]
    assert assign_lines(recs) == []
    for r in recs:
        if r["rung"].startswith(("St. Louis County", "St. Louis City")):
            assert r["line"] in STL_LINES, r
        else:
            assert r["line"] in LINES, r


def test_lines_balance_within_each_family():
    from weekly_topup import assign_lines
    recs = _recs(STL_CO, 30) + _recs(JACKSON, 22)
    assign_lines(recs)
    stl = Counter(r["line"] for r in recs if r["rung"] == STL_CO)
    kc = Counter(r["line"] for r in recs if r["rung"] == JACKSON)
    assert set(stl.values()) == {5} and len(stl) == 6
    assert set(kc.values()) == {2} and len(kc) == 11


def test_family_full_holds_records_instead_of_overloading():
    from weekly_topup import LINE_CAP, STL_LINES, assign_lines
    recs = _recs(STL_CO, 6 * LINE_CAP + 5)
    held = assign_lines(recs)
    assert len(held) == 5
    per = Counter(r["line"] for r in recs if "line" in r)
    assert max(per.values()) == LINE_CAP and set(per) == set(STL_LINES)


def test_existing_load_counts_against_the_cap():
    from weekly_topup import LINE_CAP, assign_lines
    load = Counter({f"STL{i}": LINE_CAP - 2 for i in range(1, 7)})   # 12 already on each STL line
    recs = _recs(STL_CO, 20)
    held = assign_lines(recs, load)
    assert len(held) == 20 - 12
    per = Counter(r["line"] for r in recs if "line" in r) + load
    assert max(per.values()) == LINE_CAP


def test_line_load_counts_same_batch_and_drip_restarts_but_not_this_plan():
    from weekly_topup import line_load
    api = _FakeApi({
        "a": ["Batch 2026-12-07", "SMS Line STL1"],
        "b": ["Batch 2026-12-07", "SMS Line STL1"],
        "c": ["Batch 2026-12-07", "SMS Line C"],
        "r": ["Drip Restart", "SMS Line STL1"],
        "x": ["Batch 2026-11-30", "SMS Line STL1"],     # last week's batch: not this Monday's load
    })
    load, src = line_load(api, "Batch 2026-12-07", exclude={"b"})
    assert load == Counter({"STL1": 2, "C": 1})
    assert src == {"this batch, already written": 2, "Drip Restart": 1}


def _hist(line, sent, next_run, status="running"):
    log = [{"action": "send_sms", "status": "ok"}] * sent
    return {"status": status, "details": {"log": log, "next_run_at": next_run,
            "event_extra_info": {"source": {"title": f"P1 Niche - Morning Texts Line {line} (on Prospecting)"}}}}


def test_line_load_counts_running_native_drips_that_reach_the_batch_week():
    from weekly_topup import line_load
    hist = [
        _hist("STL2", 1, "2026-12-01T16:00:00Z"),    # 4 left Tue..Fri 12-04: done before Monday
        _hist("STL3", 1, "2026-12-04T16:00:00Z"),    # restarted late: 4 left Fri..Mon 12-07 -> counts
        _hist("C", 0, "2026-12-07T16:00:00Z"),       # starts Monday -> counts
        _hist("D", 2, None),                         # running, unreadable schedule -> counts
        _hist("E", 5, None),                         # all 5 sent -> no
        _hist("F", 1, "2026-12-08T16:00:00Z", status="completed"),
        {"status": "running", "details": {"event_extra_info": {"source": {"title": "Holiday Fri 11-27"}}}},
    ]
    load, src = line_load(_FakeApi({}, hist), "Batch 2026-12-07")
    assert load == Counter({"STL3": 1, "C": 1, "D": 1})
    assert src == {"running DataSift drip": 3}


def test_running_native_drips_reduce_room_in_the_plan():
    from weekly_topup import LINE_CAP, assign_lines, line_load
    hist = [_hist("STL1", 0, "2026-12-07T16:00:00Z")] * LINE_CAP
    load, _ = line_load(_FakeApi({}, hist), "Batch 2026-12-07")
    recs = _recs(STL_CITY, 6 * LINE_CAP)
    held = assign_lines(recs, load)
    assert len(held) == LINE_CAP and all(r.get("line") != "STL1" for r in recs if "line" in r)


def test_apply_refuses_a_line_outside_the_market_family():
    import pytest
    from weekly_topup import apply
    api = _FakeApi({})
    p = {"eligible": [{"uuid": "u1", "rung": STL_CO, "line": "A"}], "mail_only": []}
    with pytest.raises(RuntimeError, match="outside their market's family"):
        apply(api, p, "2026-12-07")
    assert api.writes == []


def test_apply_counts_records_already_on_the_line():
    import pytest
    from weekly_topup import LINE_CAP, apply
    # A partial earlier write left 10 on STL1; this plan adds 5 more there = 15 > 14.
    api = _FakeApi({f"old{i}": ["Batch 2026-12-07", "SMS Line STL1"] for i in range(10)})
    p = {"eligible": [{"uuid": f"n{i}", "rung": STL_CO, "line": "STL1"} for i in range(5)], "mail_only": []}
    assert 10 + 5 > LINE_CAP
    with pytest.raises(RuntimeError, match="exceeds"):
        apply(api, p, "2026-12-07", force=True)
    assert api.writes == []


def test_pinned_csv_accepts_stl_lines(tmp_path):
    from weekly_topup import load_pinned
    f = tmp_path / "b.csv"
    f.write_text("property_uuid,line\nu1,stl3\nu2,K\n", encoding="utf-8")
    assert load_pinned(str(f)) == {"u1": "STL3", "u2": "K"}


# --- validate primary-phone selection: _best_textable_mobile (CEO-1212-CLAR2) ---
# Validate must accept the same primary am_start_gate accepts: any usable MOBILE, not only a
# Dial First/Second-tagged one. Dial tier orders the choice but does not gate it.
from weekly_topup import _best_textable_mobile  # noqa: E402


def _ph(number, type="MOBILE", status="CORRECT", tags=None):
    return {number: {"type": type, "status": status, "tags": tags or []}}


def test_unscored_correct_mobile_passes():
    # No Dial tag at all, just a usable CORRECT mobile -> selected (was rejected before the fix).
    assert _best_textable_mobile(_ph("111", tags=[])) == "111"


def test_dial_third_only_passes():
    # CEO-1214-ENRICH: a usable mobile whose only tag is Dial Third is still textable
    # (Dial Third is the lowest auto-select priority, but it IS selectable).
    assert _best_textable_mobile(_ph("222", tags=["Dial Third"])) == "222"


def test_never_auto_tags_excluded():
    # CEO-1214-ENRICH: Dial Fourth, Drop and litigator-tagged numbers are NEVER auto-selected.
    assert _best_textable_mobile(_ph("333", tags=["Dial Fourth"])) is None
    assert _best_textable_mobile(_ph("334", tags=["Drop"])) is None
    assert _best_textable_mobile(_ph("335", tags=["Litigator Risk - DNC"])) is None
    # ...even when their own status is otherwise usable and no other phone exists.
    assert _best_textable_mobile(_ph("336", status="CORRECT", tags=["Dial Fourth"])) is None


def test_unscored_beats_dial_third():
    # CEO-1214-ENRICH order: Dial First > Dial Second > unscored > Dial Third.
    phones = {}
    phones.update(_ph("t3", tags=["Dial Third"]))
    phones.update(_ph("un", tags=[]))
    assert _best_textable_mobile(phones) == "un"


def test_dial_third_used_when_only_option():
    # Excluded tags dropped; Dial Third is selected only when it's the sole remaining candidate.
    phones = {}
    phones.update(_ph("x4", tags=["Dial Fourth"]))   # excluded
    phones.update(_ph("x3", tags=["Dial Third"]))    # last resort
    assert _best_textable_mobile(phones) == "x3"


def test_landline_only_excluded():
    assert _best_textable_mobile(_ph("444", type="LANDLINE", tags=["Dial First"])) is None
    assert _best_textable_mobile(_ph("555", type="LANDLINE", tags=[])) is None


def test_bad_mark_mobile_excluded():
    for mark in ("WRONG", "DEAD", "DNC", "CORRECT_DNC", "WRONG_DNC"):
        assert _best_textable_mobile(_ph("666", status=mark, tags=["Dial First"])) is None


def test_dial_tier_orders_the_choice():
    # Among usable mobiles, Dial First beats Dial Second beats an untagged CORRECT mobile.
    phones = {}
    phones.update(_ph("aaa", tags=["Dial Second"]))
    phones.update(_ph("bbb", tags=["Dial First"]))
    phones.update(_ph("ccc", tags=[]))
    assert _best_textable_mobile(phones) == "bbb"


def test_correct_preferred_among_untagged():
    # With no Dial tags, a CORRECT mobile is chosen over an unscored (status None) one.
    phones = {}
    phones.update(_ph("ddd", status=None, tags=[]))
    phones.update(_ph("eee", status="CORRECT", tags=[]))
    assert _best_textable_mobile(phones) == "eee"
