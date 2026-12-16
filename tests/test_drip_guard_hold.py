"""A1 (CEO-1211-TXT, 2026-12-11): any HOLD-tagged record leaves its running drip."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import drip_exit_guard as g  # noqa: E402

TAGS = [{"uuid": "t-p1", "title": "Priority 1"},
        {"uuid": "t-h1", "title": "HOLD Recovery 2026-12"},
        {"uuid": "t-h2", "title": "hold Active Deal"},
        {"uuid": "t-x", "title": "P1 Hold – Post-Sequence"},
        {"uuid": "t-y", "title": "Holiday pause"}]


def _wire(monkeypatch, searches, drips, removed, hold_fail=False):
    monkeypatch.setattr(g, "_get", lambda key, path: {"results": TAGS})
    monkeypatch.setattr(g, "tag_uuids", lambda key, titles: ["t-p1"])

    def search(key, must, limit=200):
        if "any_tags" in must and must["any_tags"] != ["t-p1"]:
            if hold_fail:
                raise RuntimeError("boom")
            assert sorted(must["any_tags"]) == ["t-h1", "t-h2"]
            return searches.get("hold", [])
        return []
    monkeypatch.setattr(g, "search_records", search)
    monkeypatch.setattr(g, "running_index", lambda key, *_a: {u: list(v) for u, v in drips.items() if v})
    monkeypatch.setattr(g, "remove_history", lambda key, h: removed.append(h) or True)
    import drip_swap
    monkeypatch.setattr(drip_swap, "swap_live", lambda: False)


def test_hold_tag_titles_only_hold_cohorts(monkeypatch):
    monkeypatch.setattr(g, "_get", lambda key, path: {"results": TAGS})
    assert sorted(g.hold_tag_uuids("k")) == ["t-h1", "t-h2"]


def test_hold_record_with_running_drip_is_removed_even_if_prospecting(monkeypatch):
    removed = []
    _wire(monkeypatch, {"hold": [{"uuid": "r1", "status": "prospecting"}, {"uuid": "r2", "status": None}]},
          {"r1": [{"history_uuid": "h1", "name": "P1 drip", "status": "running"}]}, removed)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == ["h1"]
    assert st["removed"] == 1 and st["candidates"] == 1   # r2 has no running drip


def test_hold_dry_run_removes_nothing(monkeypatch):
    removed = []
    _wire(monkeypatch, {"hold": [{"uuid": "r1", "status": "prospecting"}]},
          {"r1": [{"history_uuid": "h1", "name": "P1 drip", "status": "running"}]}, removed)
    st = g._run("k", ["Priority 1"], dry_run=True, cache=g._Cache(None))
    assert removed == [] and st["with_running_drip"] == 1


def test_hold_search_failure_does_not_crash(monkeypatch):
    removed = []
    _wire(monkeypatch, {}, {}, removed, hold_fail=True)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert st.get("hold_unread") == 1 and removed == []


def test_untagged_running_drips_reports_only_unguarded(monkeypatch):
    monkeypatch.setattr(g, "search_records", lambda k, must, limit=200: [{"uuid": "pA"}] if must == {"any_tags": ["t-p1"]} else [])
    assert g.untagged_running_drips("k", ["t-p1"], {"pA": [{}], "pB": [{}]}) == ["pB"]


def test_untagged_due_hourly_and_overrides(monkeypatch):
    monkeypatch.delenv("DRIP_GUARD_UNTAGGED", raising=False)
    assert g.untagged_due(3 * 60) and not g.untagged_due(7 * 60)          # 00:03 yes, 00:07 no
    monkeypatch.setenv("DRIP_GUARD_UNTAGGED", "always")
    assert g.untagged_due(7 * 60)
    monkeypatch.setenv("DRIP_GUARD_UNTAGGED", "never")
    assert not g.untagged_due(3 * 60)


def test_main_fails_closed_when_hold_check_unread(monkeypatch):
    monkeypatch.setenv("REISIFT_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["drip_exit_guard.py"])
    monkeypatch.setattr(g, "run", lambda *a, **k: {"failed": 0, "hold_unread": 1})
    assert g.main() == 1
    monkeypatch.setattr(g, "run", lambda *a, **k: {"failed": 0})
    assert g.main() == 0


def test_unguarded_drips_alert_posts_when_live(monkeypatch):
    import pm_text_sender as pts
    posted = []
    _wire(monkeypatch, {}, {}, [])
    monkeypatch.setenv("DRIP_GUARD_UNTAGGED", "always")
    monkeypatch.setattr(g, "untagged_running_drips", lambda key, tags, live=None: ["abcdef1234"])
    monkeypatch.setattr(pts, "_slack", lambda m: posted.append(m) or True)
    st = g._run("k", ["Priority 1"], dry_run=True, cache=g._Cache(None))
    assert st["untagged_running"] == 1 and posted == []                   # dry run: log only
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert len(posted) == 1 and "abcdef12" in posted[0]


# --- Eligible records keep their drip (e8 review, 2026-12-13) -------------------------------------
# A small fake account: search() applies the same filters DataSift does (tags, status, dnc/opt-out,
# phone status), so each case runs through every branch of _run and must come out untouched.

FAKE_TAGS = [{"uuid": "t-p1", "title": "Priority 1"},
             {"uuid": "t-h1", "title": "HOLD Recovery 2026-12"},
             {"uuid": "t-hh", "title": "Household Leads"},
             {"uuid": "t-hy", "title": "Holiday pause"}]
PRIMARY, SECOND = "8165550101", "8165550102"


def _record(uuid, tags, phones, status="prospecting", dnc=0, opt_out=0, primary=PRIMARY):
    return {"uuid": uuid, "status": status, "tags": tags, "dnc": dnc, "opt_out": opt_out,
            "owner": {"primary_phone": primary, "dnc": bool(dnc), "opt_out": bool(opt_out),
                      "phones": [{"number": n, "status": s, "tags": []} for n, s in phones]}}


def _fake_account(monkeypatch, records, drips, removed):
    by_uuid = {r["uuid"]: r for r in records}

    def get(key, path):
        if path.startswith("/api/internal/tag/"):
            return {"results": FAKE_TAGS}
        return by_uuid[path.rstrip("/").split("/")[-1]]

    def search(key, must, limit=200):
        out = []
        for r in records:
            if "any_tags" in must and not set(must["any_tags"]) & set(r["tags"]):
                continue
            if r["status"] in (must.get("must_not") or {}).get("any_property_status", []):
                continue
            if "any_property_status" in must and r["status"] not in must["any_property_status"]:
                continue
            if must.get("dnc") and not r["dnc"]:
                continue
            if must.get("opt_out") and not r["opt_out"]:
                continue
            if "any_phone_status" in must and not {p["status"] for p in r["owner"]["phones"]} & set(must["any_phone_status"]):
                continue
            out.append({"uuid": r["uuid"], "status": r["status"]})
        return out

    monkeypatch.setattr(g, "_get", get)
    monkeypatch.setattr(g, "tag_uuids", lambda key, titles: ["t-p1"])
    monkeypatch.setattr(g, "search_records", search)
    monkeypatch.setattr(g, "running_index", lambda key, *_a: {u: list(v) for u, v in drips.items() if v})
    monkeypatch.setattr(g, "remove_history", lambda key, h: removed.append(h) or True)
    import drip_swap
    monkeypatch.setattr(drip_swap, "swap_live", lambda: True)


def _drip(h):
    return [{"history_uuid": h, "name": "P1 Niche - Morning Texts", "status": "running"}]


def test_eligible_prospecting_record_keeps_its_drip(monkeypatch):
    """(1) Guarded tag, prospecting, no HOLD, no DNC/opt-out, primary CORRECT: the drip keeps running."""
    removed = []
    _fake_account(monkeypatch, [_record("ok1", ["t-p1"], [(PRIMARY, "CORRECT")])], {"ok1": _drip("h-ok1")}, removed)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == [] and st["removed"] == 0 and st["swapped"] == 0 and st["candidates"] == 0


def test_wrong_secondary_phone_with_good_primary_keeps_its_drip(monkeypatch):
    """(2) A secondary phone marked WRONG puts the record in the wrong-phone search, but the drip texts the
    primary, which is fine: no removal and no primary swap, even with the swap live."""
    removed = []
    rec = _record("ok2", ["t-p1"], [(PRIMARY, "CORRECT"), (SECOND, "WRONG")])
    _fake_account(monkeypatch, [rec], {"ok2": _drip("h-ok2")}, removed)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == [] and st["removed"] == 0 and st["swapped"] == 0 and st["candidates"] == 0


def test_tag_merely_containing_hold_is_not_a_hold(monkeypatch):
    """(3) "Household Leads" and "Holiday pause" contain "hold"/"hol" but do not start with "HOLD ": the
    prefix match is exact, so these records keep their drips while a real HOLD record is removed."""
    import pm_text_sender as pts
    assert not pts.is_hold_tag("Household Leads") and not pts.is_hold_tag("Holiday pause")
    assert pts.is_hold_tag("HOLD Recovery 2026-12") and pts.is_hold_tag("hold Active Deal")
    removed = []
    recs = [_record("ok3", ["t-p1", "t-hh"], [(PRIMARY, "CORRECT")]),
            _record("ok4", ["t-p1", "t-hy"], [(PRIMARY, "CORRECT")]),
            _record("held", ["t-p1", "t-h1"], [(PRIMARY, "CORRECT")])]
    _fake_account(monkeypatch, recs, {"ok3": _drip("h-ok3"), "ok4": _drip("h-ok4"), "held": _drip("h-held")}, removed)
    assert g.hold_tag_uuids("k") == ["t-h1"]
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == ["h-held"] and st["removed"] == 1


def test_unguarded_drip_report_never_removes(monkeypatch):
    """The hourly unguarded-drip check only reports: a running drip outside the guarded tags is posted,
    never removed."""
    import pm_text_sender as pts
    removed = []
    _fake_account(monkeypatch, [], {"loose": _drip("h-loose")}, removed)
    monkeypatch.setenv("DRIP_GUARD_UNTAGGED", "always")
    monkeypatch.setattr(g, "untagged_running_drips", lambda key, tags, live=None: ["loose"])
    monkeypatch.setattr(pts, "_slack", lambda m: True)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == [] and st["removed"] == 0 and st["untagged_running"] == 1


# --- GUARDFIRST (f5 review, 2026-12-16): only running drips are checked, and nothing unchecked looks green ---
import pytest  # noqa: E402


def _main(monkeypatch, *argv):
    monkeypatch.setenv("REISIFT_API_KEY", "k"); monkeypatch.setenv("DRIP_GUARD_UNTAGGED", "never")
    monkeypatch.setattr(sys, "argv", ["x", *argv])
    return g.main()


def _many(monkeypatch, n, running, cost, clock):
    """n DNC-marked prospecting records, `running` of them with a drip; each phone check costs `cost` seconds."""
    rows, checked = [{"uuid": f"u{i:04d}", "status": "prospecting"} for i in range(n)], []
    _wire(monkeypatch, {}, {f"u{i:04d}": _drip(f"h{i}") for i in range(running)}, [])
    monkeypatch.setattr(g, "search_records", lambda k, m, limit=200: [dict(r) for r in rows] if "CORRECT_DNC" in (m.get("any_phone_status") or []) else [])
    monkeypatch.setattr(g.time, "time", lambda: clock[0])
    def why(k, u): clock[0] += cost; checked.append(u)
    monkeypatch.setattr(g, "phone_stop_reason", why)
    monkeypatch.setattr(g, "BUDGET", 150); monkeypatch.setattr(g, "GATHER_BUDGET", 90)
    return checked


def test_records_without_a_drip_cost_nothing(monkeypatch):
    checked = _many(monkeypatch, 600, 20, 2, [1.8e9])
    assert _main(monkeypatch) == 0 and len(checked) == 20


def test_deferral_is_red_and_every_record_is_reached(monkeypatch, tmp_path):
    clock = [1.8e9]; checked = _many(monkeypatch, 400, 400, 2, clock); st = str(tmp_path / "s.json"); codes = []
    monkeypatch.setattr(g, "full_phase", lambda c, now=None: False)
    for i in range(10):
        clock[0] = 1.8e9 + i * 300; codes.append(_main(monkeypatch, "--state", st))
    assert set(codes) == {1} and len(set(checked)) == 400   # was 262 of 400 never checked in 16 hours


@pytest.mark.parametrize("bad", ["opt_out", "dnc", "CORRECT_DNC", "DEAD", "must_not"])
def test_each_failed_search_is_red(monkeypatch, bad):
    _wire(monkeypatch, {}, {"r1": _drip("h1")}, [])
    def search(k, m, limit=200):
        if bad in m or bad in (m.get("any_phone_status") or []): raise RuntimeError("429")
        return []
    monkeypatch.setattr(g, "search_records", search)
    assert _main(monkeypatch) == 1


def test_no_tags_and_unreadable_list_are_red(monkeypatch):
    _wire(monkeypatch, {}, {"r1": _drip("h1")}, []); monkeypatch.setattr(g, "tag_uuids", lambda k, t: [])
    monkeypatch.setattr(g, "search_records", lambda k, m, limit=200: [] if m.get("any_tags") else pytest.fail("unfiltered search"))
    assert _main(monkeypatch) == 1
    def boom(k, *_a): raise RuntimeError("500")
    monkeypatch.setattr(g, "running_index", boom)
    with pytest.raises(RuntimeError): _main(monkeypatch)


def list_row(n, line="A", status="running", started="2026-12-16T15:57:47.619686Z", due="2026-12-17T15:58:22.083801+00:00"):
    """A row of GET /drip-campaign-history/ with the exact keys seen live 2026-12-16 (482 of 482 rows)."""
    return {"uuid": f"h{n}", "drip_campaign": 101, "action": 202, "property": 900000000 + n, "status": status, "started_at": started,
            "completed_at": None, "created": started, "updated": started,
            "details": {"idx": 3, "log": [], "source": "sequence", "started_by": "sequence", "enqueued_at": None, "next_run_at": due,
                        "event_extra_info": {"source": {"uuid": "s", "title": f"P1 Niche - Morning Texts Line {line} (on Prospecting) [1-1-3-1]"}}}}


class LiveShape:
    """DataSift as it really answers: the list gives a property number and no name; only by-property gives both ids."""
    def __init__(self, mp, rows, owners, names=None, status=None):
        self.rows, self.owners, self.reads, self.fail, self.removed, self.posted = rows, owners, [], set(), [], []
        self.names, self.status, self.t = names or {}, status or {}, 1.8e9
        self.searched = []
        import drip_swap, pm_text_sender as pts
        import datetime as dt
        self.now = dt.datetime(2026, 12, 17, 8, 0)
        mp.setattr(g, "_get", self.get); mp.setattr(g, "search_records", self.search); mp.setattr(g, "tag_uuids", lambda k, t: ["t-p1"])
        mp.setattr(g, "remove_history", self.remove); mp.setattr(g.time, "time", lambda: self.t); mp.setattr(g, "BUDGET", 150)
        mp.setattr(pts, "ct_now", lambda: self.now); mp.setattr(pts, "_slack", lambda m: self.posted.append(m) or True)
        mp.setattr(pts, "property_logs", lambda a, u: []); mp.setattr(g, "_api", lambda k: None); mp.setattr(drip_swap, "swap_live", lambda: False)
        mp.setenv("DRIP_GUARD_UNTAGGED", "never")

    def det(self, u): return _record(u, ["t-p1"], [(PRIMARY, "CORRECT")], status=self.status.get(u, "prospecting"))

    def get(self, k, path):
        self.t += 1
        if path.startswith("/api/internal/tag/"):
            return {"results": [{"uuid": "t-p1", "title": "Priority 1"}, {"uuid": "t-a", "title": "SMS Line A"}, {"uuid": "t-b", "title": "SMS Line B"}]}
        if "by-property" in path:
            u = path.split("=")[-1]; self.reads.append(u)
            if u in self.fail: raise RuntimeError("429")
            return {"results": [{"history_uuid": r["uuid"], "name": self.names.get(r["uuid"], "P1 Niche - Morning Texts (5 day)"), "status": r["status"]}
                                for r in self.rows if self.owners.get(r["uuid"]) == u]}
        if "drip-campaign-history" in path:
            off = int(path.split("offset=")[1]); return {"results": self.rows[off:off + 100], "next": "x" if off + 100 < len(self.rows) else None}
        u = path.rstrip("/").split("/")[-1]
        if u.isdigit(): raise RuntimeError("HTTP 404 Not found")
        return self.det(u)

    def search(self, k, must, limit=200):
        self.searched.append(must); us = sorted(set(self.owners.values()))
        if set(must["any_tags"]) & {"t-a", "t-b"}: return [{"uuid": u, "status": self.status.get(u, "prospecting")} for u in us]
        if "must_not" in must: return [{"uuid": u, "status": self.status[u]} for u in us if self.status.get(u, "prospecting") != "prospecting"]
        return []

    def remove(self, k, h): self.removed.append(h); self.rows = [r for r in self.rows if r["uuid"] != h]; return True


def test_live_list_shape_is_matched_once_and_remembered(monkeypatch, tmp_path):
    """The list's property number 404s; e4bf87b would have checked nobody on live data (2026-12-16)."""
    st = str(tmp_path / "s.json"); n = 150
    L = LiveShape(monkeypatch, [list_row(i) for i in range(n)] + [list_row(900, status="completed")], {f"h{i}": f"u{i:04d}" for i in range(n)})
    codes = []
    for _ in range(9):
        codes.append(_main(monkeypatch, "--state", st)); L.t += 300
    assert codes[0] == 1 and codes[-1] == 0 and g.full_result(st, "2026-12-17") == "complete" and not L.removed and not L.posted
    assert len(L.reads) == len(set(L.reads)) == n            # each seller's drips are read once, ever
    assert ["t-a"] in [m["any_tags"] for m in L.searched] and not any("t-b" in m["any_tags"] for m in L.searched)   # only that line's sellers


def test_followup_drip_keeps_running_because_its_name_is_known(monkeypatch, tmp_path):
    L = LiveShape(monkeypatch, [list_row(1), list_row(2)], {"h1": "fu01", "h2": "p101"}, {"h1": "FU W - Line 0101"}, {"fu01": "Warm Lead", "p101": "Warm Lead"})
    for _ in range(2): _main(monkeypatch, "--state", str(tmp_path / "s.json"))
    assert L.removed == ["h2"]


def test_drip_without_a_name_or_seller_is_unchecked_and_named(monkeypatch, tmp_path):
    st = str(tmp_path / "s.json")
    L = LiveShape(monkeypatch, [list_row(1), list_row(2)], {"h1": "u0001"}, {"h1": None})
    for _ in range(3): assert _main(monkeypatch, "--state", st) == 1
    assert not L.posted                                      # still trying
    L.t += 3600; assert _main(monkeypatch, "--state", st) == 1
    assert not L.removed and g.full_result(st, "2026-12-17") == "" and len(L.posted) == 1 and "h1" in L.posted[0] and "h2" in L.posted[0]


def test_unmatchable_drip_is_searched_once_an_hour_not_every_run(monkeypatch, tmp_path):
    """f5, 2026-12-16 (guard_review5 C): one such drip cost about 60 reads every 5 minutes."""
    st = str(tmp_path / "s.json"); n = 80
    L = LiveShape(monkeypatch, [list_row(i) for i in range(n)] + [list_row(999)], {f"h{i}": f"u{i:04d}" for i in range(n)})
    for _ in range(6): assert _main(monkeypatch, "--state", st) == 1; L.t += 240
    assert len(L.reads) == n and not L.removed               # one walk, spread over runs, then quiet but still red
    L.t += 3600
    for _ in range(4): assert _main(monkeypatch, "--state", st) == 1; L.t += 240
    assert n < len(L.reads) < 2 * n and len(L.posted) == 1   # after an hour: one run's worth of reads; one alert in all
    new = list_row(500, started="2026-12-17T16:30:00Z"); L.rows.append(new); L.owners["h500"] = "u0500"   # a new drip is still found at once
    import datetime as dt; L.now = dt.datetime(2026, 12, 17, 10, 31)
    _main(monkeypatch, "--state", st); assert "u0500" in L.reads and g._Cache(st).map["h500"][0] == "u0500"


def test_unmatched_drip_due_now_is_named_at_once(monkeypatch, tmp_path):
    L = LiveShape(monkeypatch, [list_row(1, due="2026-12-17T14:10:00+00:00")], {})   # 08:10 Central
    assert _main(monkeypatch, "--state", str(tmp_path / "s.json")) == 1 and len(L.posted) == 1 and not L.removed


def test_new_drips_are_red_but_not_alerted_until_an_hour_of_tries(monkeypatch, tmp_path):
    import datetime as dt
    st = str(tmp_path / "s.json"); new = list_row(1, started="2026-12-17T16:00:00Z", due="2026-12-18T16:00:00Z")
    L = LiveShape(monkeypatch, [new], {}); L.now = dt.datetime(2026, 12, 17, 10, 5)
    assert _main(monkeypatch, "--state", st) == 1 and not L.posted
    assert g.full_result(st, "2026-12-17") == "complete"     # started today: am-start checked it
    L.now = dt.datetime(2026, 12, 17, 11, 6); L.t += 3600
    assert _main(monkeypatch, "--state", st) == 1 and len(L.posted) == 1


def test_matching_stops_when_reads_are_refused_and_reads_new_sellers_first(monkeypatch, tmp_path):
    us = {f"h{i}": f"u{i:04d}" for i in range(20)}
    L = LiveShape(monkeypatch, [list_row(i) for i in range(20)], us); L.fail = set(us.values())
    assert _main(monkeypatch, "--state", str(tmp_path / "s.json")) == 1 and len(L.reads) == g.READ_OUTAGE + 1 and not L.removed
    c = g._Cache(None); c.walk = {"u0000": L.t - 10}; L.fail = set(); L.reads = []   # read an hour and more after the drips started
    g.running_index("k", c, L.t); assert "u0000" not in L.reads and [h["uuid"] for h in c.unmatched] == ["h0"]
    L.t += 3600; L.reads = []; g.running_index("k", c, L.t); assert L.reads == ["u0000"] and not c.unmatched   # tried again an hour later


def test_a_walk_longer_than_an_hour_still_finishes(monkeypatch, tmp_path):
    st = str(tmp_path / "s.json"); n = 900     # about 60 reads a run: 75 minutes or more
    L = LiveShape(monkeypatch, [list_row(999)], {f"x{i}": f"u{i:04d}" for i in range(n)})
    for _ in range(20): _main(monkeypatch, "--state", st); L.t += 240
    assert len(L.reads) == len(set(L.reads)) == n


def test_list_is_read_to_the_end_or_raises(monkeypatch):
    pages = {0: {"results": [list_row(1)], "next": "x"}, 100: {"results": [list_row(2), list_row(3, status="completed")], "next": None}}
    monkeypatch.setattr(g, "_get", lambda k, path: pages[int(path.split("offset=")[1])])
    assert [h["uuid"] for h in g.running_rows("k")] == ["h1", "h2"]
    for bad in ({"detail": "error"}, {"results": [{"history_uuid": "h1", "status": "running"}], "next": None}):
        monkeypatch.setattr(g, "_get", lambda k, path, bad=bad: bad)
        with pytest.raises(KeyError): g.running_index("k", g._Cache(None), 0)



class Full:
    """60+ running drips, a 2 s record read, 150 s budget, a movable Central clock."""
    def __init__(self, mp, tmp, recs, at=(8, 0)):
        import datetime as dt
        import pm_text_sender as pts
        self.removed, self.posted, self.reads, self.bad, self.stuck, self.tagged = [], [], [], set(), set(), []
        self.t, self.st, self.mp = 1.8e9, str(tmp / "s.json"), mp
        self.now = dt.datetime(2026, 12, 17, *at); self.recs = recs; self.live = {u: self.drip(u) for u in recs}
        _fake_account(mp, list(recs.values()), self.live, self.removed)
        get = g._get
        def slow(k, path):
            u = path.rstrip("/").split("/")[-1]
            if u in recs:
                self.t += 2; self.reads.append(u)
                if u in self.bad: raise RuntimeError("429")
            return get(k, path)
        mp.setattr(g, "_get", slow); mp.setattr(g.time, "time", lambda: self.t); mp.setattr(g, "BUDGET", 150); mp.setattr(g, "GATHER_BUDGET", 90)
        mp.setattr(g, "running_index", lambda k, *_a: {u: list(v) for u, v in self.live.items()})
        def rm(k, h):
            if h in self.stuck: return False
            self.removed.append(h); self.live.pop(h[2:], None); return True
        mp.setattr(g, "remove_history", rm); mp.setattr(pts, "_slack", lambda m: self.posted.append(m) or True)
        mp.setattr(pts, "ct_now", lambda: self.now); mp.setattr(pts, "property_logs", lambda a, u: [])
        api = type("A", (), {"call": lambda s, path, *a: self.tagged.append((path, *a)) or {"results": []}})()
        mp.setattr(g, "_api", lambda k: api)
        import drip_swap; mp.setattr(drip_swap, "swap_live", lambda: False)

    def drip(self, u, due="09:50", started="2026-12-16 15:50:00", name="P1 Niche - Morning Texts"):
        h, m = map(int, due.split(":"))   # Central -> UTC (+6 in December)
        return [{"history_uuid": "h-" + u, "name": name, "status": "running", "started_at": started,
                 "details": {"next_run_at": f"2026-12-17T{h + 6:02d}:{m:02d}:00Z"}}]

    def run(self, minutes=5):
        import datetime as dt
        rc = _main(self.mp, "--state", self.st); self.t += 300; self.now += dt.timedelta(minutes=minutes); return rc

    @property
    def result(self): return g.full_result(self.st, "2026-12-17")


def ok(u, **k): return _record(u, k.pop("tags", ["t-p1"]), k.pop("phones", [(PRIMARY, "CORRECT")]), **k)


def test_full_pass_adds_up_across_runs_without_false_alerts(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {f"u{i:03d}": ok(f"u{i:03d}") for i in range(200)})
    codes = [f.run() for _ in range(4)]
    assert codes == [1, 1, 0, 0] and f.result == "complete" and len(f.reads) == 200 and not f.posted and not f.removed


def test_full_pass_finds_protections_the_searches_miss(monkeypatch, tmp_path):
    recs = {"good": ok("good", tags=["other"]), "stat": ok("stat", tags=["other"], status="dead"),
            "dnc1": ok("dnc1", tags=["other"], dnc=1), "hold": ok("hold", tags=["HOLD Recovery 2026-12"]),
            "wrg1": ok("wrg1", status=None, phones=[(PRIMARY, "WRONG")]), "wrg2": ok("wrg2", status="warm lead", phones=[(PRIMARY, "DEAD")])}
    f = Full(monkeypatch, tmp_path, recs); import drip_swap
    monkeypatch.setattr(drip_swap, "preview", lambda *a, **k: {"action": "remove", "target": "", "why": "w"})
    monkeypatch.setattr(g, "untagged_running_drips", lambda *a: [])
    assert f.run() == 0
    gone = set(f.removed)
    assert {"h-dnc1", "h-hold", "h-wrg1", "h-wrg2"} <= gone and not {"h-good", "h-stat"} & gone


IDS = ("a0000001", "b0000002", "c0000003")


def test_unchecked_seller_leaves_only_when_the_next_text_cannot_wait(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {u: ok(u) for u in (*IDS, "a0000000")}, at=(9, 25)); monkeypatch.setattr(g, "BUDGET", 1)   # one read a run
    f.live["b0000002"] = f.drip("b0000002", due="09:51"); f.live["c0000003"] = f.drip("c0000003", due="16:00")
    f.live["a0000000"] = f.drip("a0000000", due="09:49")
    assert f.run() == 1 and not f.removed and not f.posted               # 09:25: still time to check them
    f.run(); assert f.reads == ["a0000000", "a0000001"]
    f.now = f.now.replace(minute=40); monkeypatch.setattr(g, "BUDGET", -1)
    assert f.run() == 1 and f.removed == ["h-b0000002"]                  # text due 09:51, out of time
    assert len(f.posted) == 1 and "b0000002" in f.posted[0] and "c0000003" not in f.posted[0]
    assert ("/api/internal/property/b0000002/", "PATCH", {"tags": [g.CUTOFF_TAG]}) in f.tagged and f.result == ""
    monkeypatch.setattr(g, "BUDGET", 150); assert f.run() == 0 and f.result == "complete" and f.removed == ["h-b0000002"]


def test_soonest_next_text_is_checked_first(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {u: ok(u) for u in IDS}); f.live["c0000003"] = f.drip("c0000003", due="09:00")
    f.run(); assert f.reads[0] == "c0000003"


def test_daily_cap_then_a_person_gets_the_rest_once(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {f"u{i:07d}": ok(f"u{i:07d}") for i in range(400)}, at=(9, 40)); monkeypatch.setattr(g, "BUDGET", 20)
    assert f.run(1) == 1 and len(f.removed) == 10
    named = [m for m in f.posted if "STILL ON" in m]
    assert len(named) == 1 and "daily limit of 10" in named[0]
    f.run(1); assert len(f.removed) == 10 and len(f.posted) == 2          # no repeat alerts


def test_refused_reads_remove_nobody_and_alert(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {f"u{i:07d}": ok(f"u{i:07d}") for i in range(30)}, at=(9, 40)); f.bad = set(f.recs)
    assert f.run() == 1 and not f.removed and len(f.posted) == 1 and "refusing reads" in f.posted[0]


def test_slow_ordinary_checks_cannot_starve_the_full_pass(monkeypatch, tmp_path):
    recs = {f"u{i:03d}": ok(f"u{i:03d}", phones=[(PRIMARY, "CORRECT"), (SECOND, "DNC")]) for i in range(130)}
    f = Full(monkeypatch, tmp_path, recs)
    def slow(k, u): f.t += 5; return None
    monkeypatch.setattr(g, "phone_stop_reason", slow); monkeypatch.setattr(g, "protection_reason", lambda k, d: None)
    for _ in range(10): f.run()
    assert f.result == "complete" and not f.removed and not f.posted


def test_sellers_started_today_are_never_cut(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {u: ok(u) for u in IDS}, at=(9, 0)); f.bad = {"a0000001"}; f.run()
    for i in range(100):
        u = f"n{i:07d}"; f.recs[u] = ok(u); f.live[u] = f.drip(u, due="09:55", started="2026-12-17 15:50:00")
    f.now = f.now.replace(hour=9, minute=55); f.bad |= set(f.recs)
    for _ in range(3): f.run()
    assert not f.removed and len(f.posted) == 1 and "a0000001" in f.posted[0]   # the one stuck record only, as an alert
    g2 = Full(monkeypatch, tmp_path / "lost", {"n1": ok("n1")}, at=(9, 55)); (tmp_path / "lost").mkdir()   # first run after am-start
    g2.live["n1"] = g2.drip("n1", due="09:55", started="2026-12-17 15:50:00"); g2.bad = {"n1"}
    assert g2.run() == 0 and not g2.removed


@pytest.mark.parametrize("status", ["Warm Lead", "Cold Lead"])
@pytest.mark.parametrize("what", ["dnc", "opt_out", "hold", "wrong primary"])
@pytest.mark.parametrize("hour", [8, 20])   # in the full pass, and in an ordinary run
def test_status_never_hides_a_protection_on_a_follow_up_drip(monkeypatch, tmp_path, status, what, hour):
    kw = {"dnc": {"dnc": 1}, "opt_out": {"opt_out": 1}, "hold": {"tags": ["t-p1", "t-h1", "HOLD Recovery 2026-12"]},
          "wrong primary": {"phones": [(PRIMARY, "WRONG")]}}[what]
    f = Full(monkeypatch, tmp_path, {"w": ok("w", status=status, **kw), "fine": ok("fine", status=status)}, at=(hour, 0))
    for u in ("w", "fine"): f.live[u] = f.drip(u, name="FU Warm")
    import drip_swap
    monkeypatch.setattr(drip_swap, "swap_live", lambda: True)
    monkeypatch.setattr(drip_swap, "handle", lambda *a, **k: pytest.fail("primary must not be swapped here"))
    monkeypatch.setattr(g, "hold_tag_uuids", lambda k: ["t-h1"]); f.run()
    assert f.removed == ([] if what == "wrong primary" and hour == 20 else ["h-w"])   # ordinary runs: Prospecting only


def test_protected_seller_whose_removal_fails_is_named(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {"d0000001": ok("d0000001", dnc=1)}); f.stuck = {"h-d0000001"}
    assert f.run() == 1 and f.result == "" and any("d0000001" in m and "STILL on the drip" in m for m in f.posted)


def test_failed_search_is_red_but_the_full_pass_still_covers_everyone(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {"a": ok("a"), "d": ok("d", dnc=1)})
    def boom(*a, **k): raise RuntimeError("429")
    monkeypatch.setattr(g, "search_records", boom)
    assert f.run() == 1 and f.removed == ["h-d"] and f.result == "complete"


def test_unreadable_datasift_alerts_a_person_once_and_dry_run_changes_nothing(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {"a": ok("a")}, at=(9, 40)); good = g.running_index
    def boom(k, *_a): raise RuntimeError("500")
    monkeypatch.setattr(g, "running_index", boom)
    for _ in range(2):
        with pytest.raises(RuntimeError): f.run()
    assert len(f.posted) == 1 and "every running drip" in f.posted[0]
    monkeypatch.setattr(g, "running_index", good); f.bad = {"a"}
    assert _main(monkeypatch, "--state", f.st, "--dry-run") == 1 and not f.removed and f.result == ""


def test_full_phase_times(tmp_path):
    import datetime as dt
    c = g._Cache(str(tmp_path / "s.json")); at = lambda d, h, m: g.full_phase(c, dt.datetime(2026, 12, d, h, m))  # noqa: E731
    assert [at(17, 7, 59), at(17, 8, 0), at(17, 13, 0), at(17, 19, 0), at(19, 8, 5)] == [False, True, True, False, False]
    assert not g.full_phase(g._Cache(None), dt.datetime(2026, 12, 17, 8, 5))


def test_no_next_text_date_means_the_usual_send_time(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {f"u{i:07d}": ok(f"u{i:07d}") for i in range(130)})
    for u in f.live: f.live[u] = _drip("h-" + u)                          # no details at all
    for _ in range(4): f.run()
    assert f.result == "complete" and not f.removed and not f.posted
    f = Full(monkeypatch, tmp_path, {"x": ok("x")}, at=(9, 40)); f.st += "2"; f.live["x"] = _drip("h-x"); monkeypatch.setattr(g, "BUDGET", -1)
    f.run(); assert f.removed == ["h-x"]


@pytest.mark.parametrize("cost", [80, 200])
def test_slow_refusals_count_as_an_outage(monkeypatch, tmp_path, cost):
    """Sift.call retries a 429 for minutes, so a run sees only 1-3 failures before its time is up."""
    f = Full(monkeypatch, tmp_path, {f"u{i:07d}": ok(f"u{i:07d}") for i in range(130)}, at=(9, 40))
    def refused(k, path):
        if "/property/" in path: f.t += cost; raise RuntimeError("429")
        return {"results": FAKE_TAGS}
    monkeypatch.setattr(g, "_get", refused)
    assert f.run() == 1 and not f.removed and len(f.posted) == 1 and "refusing reads" in f.posted[0]


def test_a_few_failures_among_many_good_reads_is_not_an_outage(monkeypatch, tmp_path):
    f = Full(monkeypatch, tmp_path, {f"u{i:07d}": ok(f"u{i:07d}") for i in range(30)}, at=(9, 40)); f.bad = {"u0000003"}
    assert f.run() == 0 and f.removed == ["h-u0000003"] and "STILL ON" not in "".join(f.posted)
