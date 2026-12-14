"""National 5-day batch (CEO-1213-ACT/QUAL): lines from the account, area-code assignment, protections,
per-record suppression, legacy reopen. Fictional numbers (555) and uuids only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("OUR_LINES", "8165550101,8165550102,4055550103,9185550104")

import pm_text_sender as pts  # noqa: E402
import weekly_topup as wt  # noqa: E402
import line_registry as lr  # noqa: E402

LINES = {"SMS Line A": {"area": "816"}, "SMS Line B2": {"area": "816"}, "SMS Line OK2": {"area": "405"},
         "SMS Line T1": {"area": "918"}}


def rec(i, phone):
    return {"uuid": f"u{i}", "best_phone": phone}


def test_local_area_first_then_816_then_any_with_cap():
    recs = [rec(i, "4055551234") for i in range(3)] + [rec(9, "2165551234")]
    done, short = wt.assign_lines(recs, LINES, cap=2)
    lines = [r["line"] for r in done]
    assert lines[:2] == ["OK2", "OK2"]            # 405 -> local OK line until full
    assert lines[2] in ("A", "B2")                # then 816 overflow
    assert lines[3] in ("A", "B2") and not done[3]["local"]   # 216 has no local line -> 816
    assert short == []


def test_no_room_goes_to_next_week():
    done, short = wt.assign_lines([rec(i, "9185550000") for i in range(9)], LINES, cap=2)
    assert len(done) == 8 and len(short) == 1
    assert sum(1 for r in done if r["line"] == "T1") == 2


def person(**kw):
    d = {"tags": [], "status": None, "address": {"state": "OH", "county": "Cuyahoga"},
         "owner": {"type": "person", "first_name": "Pat", "phones": []}}
    d["owner"].update(kw.pop("owner", {}))
    d.update(kw)
    return d


def test_national_protections():
    assert wt.national_skip_reason(person()) is None
    assert wt.national_skip_reason(person(owner={"deceased": True})).startswith("owner flagged deceased")
    assert wt.national_skip_reason(person(address={"state": "FL"})).startswith("FL")
    assert wt.national_skip_reason(person(status="not_interested")) == "status not_interested"
    assert wt.national_skip_reason(person(status="Exhausted")) is None
    assert wt.national_skip_reason(person(owner={"dnc": True})) == "dnc/opt_out"
    assert wt.national_skip_reason(person(tags=["HOLD Recovery 2026-12"])).startswith("excluded")
    assert wt.national_skip_reason(person(tags=["Obituary"])).startswith("probate/obituary")
    assert wt.national_skip_reason(person(owner={"first_name": ""})) == "no first name"


def test_ladder_order():
    assert wt.ladder_rank(person(address={"state": "TX", "county": "Harris"})) == 0
    assert wt.ladder_rank(person(address={"state": "OK", "county": "Tulsa"})) == len(wt.NATL_LADDER) - 1
    assert wt.ladder_rank(person(address={"state": "GA", "county": "Fulton"})) == len(wt.NATL_LADDER)


def test_uuid_files_any_format(tmp_path):
    a, b = tmp_path / "q.json", tmp_path / "p.csv"
    u1, u2 = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    a.write_text(f'{{"uuids": ["{u1}", "{u2}"]}}')
    b.write_text(f"property_uuid\n{u2.upper()}\n")
    assert wt.load_uuid_files([str(b), str(a)]) == [u2, u1]


class FakeReg:
    def __init__(self, bad):
        self.bad = bad

    def check(self, number=None, owner_uuid=None, property_uuid=None):
        class D:
            def __init__(s, b): s.b, s.reason = b, "number_opt_out: x"
            def __bool__(s): return s.b
        return D(number in self.bad or owner_uuid in self.bad)


def test_registry_excludes_record_on_any_phone():
    d = person(owner={"uuid": "o1", "phones": [{"number": "8165550111"}, {"number": "8165550112"}]})
    assert wt.registry_hit(FakeReg({"8165550112"}), d, "p1").startswith("suppression registry")
    assert wt.registry_hit(FakeReg({"o1"}), d, "p1")
    assert wt.registry_hit(FakeReg(set()), d, "p1") is None
    assert wt.registry_hit(None, d, "p1") is None


class FakeApi:
    def call(self, path, *a, **k):
        if path.startswith("/api/internal/tag/"):
            return {"results": [{"uuid": "t1", "title": "SMS Line OK2"}, {"uuid": "t2", "title": "Other"}]}
        if path.startswith("/api/internal/drip-campaigns/"):
            sends = [{"type": "send_sms", "details": {"origin_number": "+14055550103"}}] * 5
            return {"results": [{"uuid": "d1", "title": "P1 Niche - Morning Texts (5 day) - Line OK2", "active": True,
                                 "actions": sends}]}
        if path.startswith("/api/internal/sequence/"):
            return {"results": [{"uuid": "s1", "title": "P1 Niche - Morning Texts Line OK2 (on Prospecting)",
                                 "is_active": False, "trigger": "property.status.updated",
                                 "conditions": [{"payload": {"field": "status", "updated_to": "prospecting"}},
                                                {"payload": {"field": "tags_uuid", "values": ["t1"]}}],
                                 "actions": [{"action": "run-drip-campaign", "payload": {"values": ["d1"]}}]}]}
        raise AssertionError(path)


def test_registry_discovers_lines_and_skips_inactive(monkeypatch):
    monkeypatch.setattr(pts, "OUR_LINES", frozenset({"4055550103"}))
    reg = lr.discover(FakeApi())
    assert reg["SMS Line OK2"]["l4"] == "0103" and reg["SMS Line OK2"]["area"] == "405"
    assert lr.usable(reg) == {}                                  # sequence off -> no new records
    reg["SMS Line OK2"]["active"] = True
    assert list(lr.usable(reg)) == ["SMS Line OK2"]
    assert lr.usable(reg, {"0103"}) == {}                         # held by last 4


def test_am_start_gate_reopen_only_with_tag_and_no_running_drip():
    det = {"tags": ["Batch 2026-12-14", "SMS Line A"], "status": None, "assigned_to": pts.CALLER_USER_UUID,
           "owner": {"first_name": "Pat", "primary_phone": "8165550111",
                     "phones": [{"number": "8165550111", "type": "MOBILE", "status": "UNKNOWN"}]}}
    stop = {"hold": False, "blocked": set()}
    done = [{"status": "completed"}]
    assert "drip history" in pts.am_start_gate(det, stop, done, "Batch 2026-12-14")
    det["tags"].append(pts.REOPEN_TAG)
    assert pts.am_start_gate(det, stop, done, "Batch 2026-12-14") is None
    assert "drip history" in pts.am_start_gate(det, stop, [{"status": "running"}], "Batch 2026-12-14")


def test_national_cap_is_18():
    assert wt.NATL_LINE_CAP == 18


def test_market_rules():
    j = person(address={"state": "MO", "county": "Jackson"})
    assert wt.market_rule(j, "u1", set(), set()).endswith("estate/obituary niche only")
    assert wt.market_rule(j, "u1", set(), {"u1"}) is None
    t = person(address={"state": "OK", "county": "Tulsa"})
    assert "preserve" in wt.market_rule(t, "u2", set(), set())
    assert wt.market_rule(t, "u2", {"u2"}, set()) is None
    assert "Sandoval" in wt.market_rule(person(address={"state": "NM", "county": "Sandoval"}), "u3", {"u3"}, set())
    assert wt.market_rule(person(), "u4", set(), set()) is None     # Cuyahoga: open


def test_order_within_group(monkeypatch):
    class A:
        def call(self, path, *a, **k):
            return person(uuid=path.split("/")[-2])
    monkeypatch.setattr(wt, "record_stop", lambda api, u, d: {"hold": False})
    monkeypatch.setattr(wt, "drip_rows", lambda api, u: [])
    import itertools
    n = itertools.count(8165550200)
    monkeypatch.setattr(wt, "_best_primary", lambda phones: str(next(n)))
    class Idx:
        unreadable = 0
        def block(self, u, d): return None
    seen = []
    monkeypatch.setattr(wt, "assign_lines", lambda recs, lines: (seen.extend(recs) or recs, []))
    p = wt.plan_national(A(), ["a", "b", "c"], {}, Idx(), order={"c": 0, "b": 1})
    assert [r["uuid"] for r in seen] == ["c", "b", "a"]


def test_houston_overlay_is_local():
    lines = {"SMS Line HOU4": {"area": "832"}, "SMS Line A": {"area": "816"}}
    done, _ = wt.assign_lines([rec(1, "7135551234"), rec(2, "2815551234")], lines, cap=5)
    assert [r["line"] for r in done] == ["HOU4", "HOU4"] and all(r["local"] for r in done)
