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
    monkeypatch.setattr(g, "running_drips", lambda key, u: drips.get(u, []))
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
    assert st["removed"] == 1 and st["candidates"] == 2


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
    hist = {"results": [{"status": "running", "property": "pA"}, {"status": "running", "property": {"uuid": "pB"}},
                        {"status": "completed", "property": "pC"}, {"status": "running", "property": "pA"}], "next": None}
    det = {"pA": {"tags": ["Priority 1", "SMS Line A"]}, "pB": {"tags": [{"title": "Some New Cohort"}]}}

    def get(key, path):
        if "drip-campaign-history" in path:
            return hist
        return det[path.rstrip("/").split("/")[-1]]
    monkeypatch.setattr(g, "_get", get)
    assert g.untagged_running_drips("k", ["priority 1", "Obituary P1"]) == ["pB"]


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
    monkeypatch.setattr(g, "untagged_running_drips", lambda key, tags: ["abcdef1234"])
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
    monkeypatch.setattr(g, "running_drips", lambda key, u: drips.get(u, []))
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
    monkeypatch.setattr(g, "untagged_running_drips", lambda key, tags: ["loose"])
    monkeypatch.setattr(pts, "_slack", lambda m: True)
    st = g._run("k", ["Priority 1"], dry_run=False, cache=g._Cache(None))
    assert removed == [] and st["removed"] == 0 and st["untagged_running"] == 1
