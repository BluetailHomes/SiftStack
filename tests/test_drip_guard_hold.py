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
