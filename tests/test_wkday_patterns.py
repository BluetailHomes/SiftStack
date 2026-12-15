"""CEO-1214-WKDAY/HOLIDAY/WRONGNUM: any-weekday starts on gap-pattern drips generated from each line's master.
Fictional 555 numbers only."""
import datetime as dt
import hashlib
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import line_registry  # noqa: E402
import pm_text_sender as pts  # noqa: E402
import weekly_topup as wt  # noqa: E402

HOLIDAYS_2026 = {dt.date(2026, 1, 1), dt.date(2026, 5, 25), dt.date(2026, 7, 4), dt.date(2026, 9, 7),
                 dt.date(2026, 11, 26), dt.date(2026, 12, 25)}


def _master(origin="+15555550100"):
    texts = [f"Hey {{{{owner.first_name}}}}, text {i} about {{{{property.street}}}}." for i in range(1, 6)]
    acts = [{"uuid": "d0", "type": "delay", "order": 0, "details": {"unit": "hours", "amount": 0}}]
    for i, t in enumerate(texts):
        acts.append({"uuid": f"s{i}", "type": "send_sms", "order": len(acts),
                     "details": {"integration": "smrtphone", "message": t, "origin_number": origin, "send_to_all": False}})
        if i < 4:
            acts.append({"uuid": f"w{i}", "type": "delay", "order": len(acts), "details": {"unit": "days", "amount": 1}})
    return acts


# ---------------------------------------------------------------- calendar
def test_holidays_computed_per_year():
    assert set(pts.send_holidays(2026)) == HOLIDAYS_2026
    h27 = pts.send_holidays(2027)
    assert dt.date(2027, 5, 31) in h27 and dt.date(2027, 9, 6) in h27 and dt.date(2027, 11, 25) in h27


def test_each_weekday_start_this_week_and_christmas_week():
    want = {dt.date(2026, 12, 14): "1-1-1-1", dt.date(2026, 12, 15): "1-1-1-3", dt.date(2026, 12, 16): "1-1-3-1",
            dt.date(2026, 12, 17): "1-3-1-1", dt.date(2026, 12, 18): "3-1-1-1",
            dt.date(2026, 12, 21): "1-1-1-4", dt.date(2026, 12, 22): "1-1-4-1", dt.date(2026, 12, 28): "1-1-1-4"}
    for start, pat in want.items():
        assert pts.gap_pattern(start) == pat, start


def test_full_year_never_weekend_or_holiday_and_fifth_text_weekday():
    d = dt.date(2026, 1, 1)
    patterns = Counter()
    while d <= dt.date(2027, 12, 31):
        if pts.is_send_day(d):
            days = pts.send_days(d)
            pat = pts.gap_pattern(d)
            patterns[pat] += 1
            # the drip's own schedule: start + cumulative gaps lands exactly on the 5 send days
            sched = [d]
            for g in map(int, pat.split("-")):
                sched.append(sched[-1] + dt.timedelta(days=g))
            assert sched == days
            for x in sched:
                assert x.weekday() < 5 and x not in pts.send_holidays(x.year), (d, x)
        d += dt.timedelta(days=1)
    assert patterns["1-1-1-1"] > 0 and len(patterns) < 20   # a small, bounded set of generated drips


def test_no_start_on_weekend_or_holiday():
    assert not pts.is_send_day(dt.date(2026, 12, 19)) and not pts.is_send_day(dt.date(2026, 12, 25))
    assert pts.is_send_day(dt.date(2026, 12, 24))   # Christmas Eve sends normally


def test_next_start_day():
    CST = dt.timezone(dt.timedelta(hours=-6))
    assert wt.next_start_day(dt.datetime(2026, 12, 15, 8, 0, tzinfo=CST)) == dt.date(2026, 12, 15)
    assert wt.next_start_day(dt.datetime(2026, 12, 15, 14, 0, tzinfo=CST)) == dt.date(2026, 12, 16)
    assert wt.next_start_day(dt.datetime(2026, 12, 18, 18, 0, tzinfo=CST)) == dt.date(2026, 12, 21)   # Fri eve -> Mon
    assert wt.next_start_day(dt.datetime(2026, 12, 24, 18, 0, tzinfo=CST)) == dt.date(2026, 12, 28)   # skips 12-25


# ---------------------------------------------------------------- generated drips
def test_pattern_drip_texts_byte_identical_by_hash():
    m = _master()
    h = lambda acts: hashlib.sha256("\x00".join(pts.drip_texts(acts)).encode()).hexdigest()  # noqa: E731
    for pat in ("1-1-1-3", "1-1-3-1", "1-3-1-1", "3-1-1-1", "1-1-1-4", "1-1-2-3"):
        a = pts.pattern_actions(m, pat)
        assert h(a) == h(m) and pts.drip_gaps(a) == pat
        assert [x["details"].get("origin_number") for x in a if x["type"] == "send_sms"] == ["+15555550100"] * 5
        assert a[0]["details"] == m[0]["details"]   # opening delay unchanged


def test_pattern_actions_refuses_a_changed_master():
    m = _master()
    m[2]["details"]["amount"] = 2
    try:
        pts.pattern_actions(m, "1-1-1-3")
        assert False
    except ValueError:
        pass


def test_drip_line_maps_pattern_sequences_to_their_line():
    h = {"details": {"event_extra_info": {"source": {"title": "P1 Niche - Morning Texts Line C (on Prospecting) [1-1-1-3]"}}}}
    assert pts.drip_line(h) == "SMS Line C"


class FakeAcct:
    """Drips, sequences and tags of one line; records every write."""

    def __init__(self):
        self.tags = [{"uuid": "t-line", "title": "SMS Line Z9"}]
        self.drips = [{"uuid": "dm", "title": "P1 Niche - Morning Texts (5 day) - Line Z9", "folder": "11111111-1111-4111-8111-111111111111", "active": True,
                       "actions": _master()}]
        self.seqs = [{"uuid": "sm", "title": "P1 Niche - Morning Texts Line Z9 (on Prospecting)", "folder": {"uuid": "22222222-2222-4222-8222-222222222222", "title": "default"},   # as the server returns it
                      "is_active": True, "trigger": "property.status.updated",
                      "conditions": [{"condition": "from_to", "payload": {"field": "status", "updated_to": "prospecting"}},
                                     {"condition": "has_all", "payload": {"field": "tags_uuid", "values": ["t-line"]}}],
                      "actions": [{"action": "run-drip-campaign", "payload": {"values": ["dm"]}}]}]
        self.writes = []

    def call(self, path, method="GET", body=None):
        if method != "GET":
            if method == "POST" and "folder" in (body or {}) and not isinstance(body["folder"], str):
                raise RuntimeError(f"HTTP 400 POST {path}: folder Must be a valid UUID.")   # 2026-12-15
            self.writes.append((method, path))
        if path.startswith("/api/internal/tag/"):
            if method == "POST":
                self.tags.append({"uuid": f"t{len(self.tags)}", "title": body["title"]})
            return {"results": self.tags}
        if path.startswith("/api/internal/drip-campaigns/"):
            if method == "POST":
                self.drips.append({**body, "uuid": f"d{len(self.drips)}"})
            return {"results": self.drips}
        if path.startswith("/api/internal/sequence/"):
            if method == "POST":
                self.seqs.append({**body, "uuid": f"s{len(self.seqs)}"})
            if method == "PATCH":
                u = path.split("/")[4]
                next(q for q in self.seqs if q["uuid"] == u).update(body)
            return {"results": self.seqs}
        raise AssertionError(path)


REG = {"SMS Line Z9": {"drip": "dm", "seq": "sm"}}


def test_ensure_pattern_creates_once_and_is_idempotent():
    a = FakeAcct()
    dry = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=False, reg=REG)
    assert dry["ok"] and len(dry["created"]) == 5 and a.writes == []   # 2 tags, master gate, drip, sequence
    res = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    assert res["ok"] and len(res["created"]) == 5
    d = next(x for x in a.drips if x["title"].endswith("[1-1-1-3]"))
    assert pts.drip_texts(d["actions"]) == pts.drip_texts(_master()) and pts.drip_gaps(d["actions"]) == "1-1-1-3"
    q = next(x for x in a.seqs if x["title"].endswith("[1-1-1-3]"))
    vals = [c["payload"]["values"] for c in q["conditions"] if c["condition"] == "has_all"][0]
    tag = next(t["uuid"] for t in a.tags if t["title"] == "Start Gaps 1-1-1-3")
    assert vals == ["t-line", tag] and q["actions"][0]["payload"]["values"] == [d["uuid"]]
    n = len(a.writes)
    again = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    assert again["ok"] and again["created"] == [] and len(a.writes) == n   # re-run creates nothing


def test_ensure_master_pattern_only_extends_master_sequence():
    a = FakeAcct()
    res = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-1", live=True, reg=REG)
    assert res["ok"] and len(a.drips) == 1   # no new drip for the master pattern
    vals = [c["payload"]["values"] for c in a.seqs[0]["conditions"] if c["condition"] == "has_all"][0]
    assert vals[0] == "t-line" and len(vals) == 2
    assert a.drips[0]["actions"] == _master()   # master drip never edited


def test_existing_generated_drip_that_differs_is_an_error_not_edited():
    a = FakeAcct()
    pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    d = next(x for x in a.drips if x["title"].endswith("[1-1-1-3]"))
    d["actions"][1]["details"]["message"] = "changed"
    n = len(a.writes)
    res = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    assert not res["ok"] and len(a.writes) == n


def test_line_registry_ignores_pattern_sequences(monkeypatch):
    a = FakeAcct()
    pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-1", live=True, reg=REG)
    pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    a.drips[0]["actions"][1]["details"]["origin_number"] = "+15555550100"
    monkeypatch.setattr(pts, "OUR_LINES", {"5555550100"}, raising=False)
    reg = line_registry.discover(a)
    assert list(reg) == ["SMS Line Z9"] and reg["SMS Line Z9"]["seq"] == "sm"


def test_set_pattern_tag_leaves_exactly_one():
    class A:
        writes = []

        def call(self, path, method="GET", body=None):
            if method == "GET":
                return {"tags": ["SMS Line A", "Start Gaps 1-1-1-1"]}
            self.writes.append((method, path, body))
    a = A()
    pts.set_pattern_tag(a, "p1", "1-1-1-3")
    assert a.writes == [("POST", "/api/internal/property/p1/remove-tags/", {"tags": ["Start Gaps 1-1-1-1"]}),
                        ("PATCH", "/api/internal/property/p1/", {"tags": ["Start Gaps 1-1-1-3"]})]


# ---------------------------------------------------------------- per-line cap across overlapping cohorts
def test_line_cap_holds_with_starts_every_weekday():
    """One line, three weeks, am-start every send day starting as many records as line_capacity allows.
    Worst case (DataSift double-sends every text) stays at or under MAX_PER_LINE on every calendar day."""
    drips = []          # each: list of send dates
    sends = Counter()
    d = dt.date(2026, 12, 14)
    while d <= dt.date(2027, 1, 8):
        if pts.is_send_day(d):
            running = sum(1 for s in drips if s[0] < d <= s[-1])
            sent_before = 0   # am-start runs at 9:50, before most of the day's sends
            n = pts.line_capacity(0, sent_before, running)
            for _ in range(n):
                drips.append(pts.send_days(d))
        d += dt.timedelta(days=1)
    for s in drips:
        for x in s:
            sends[x] += 1
    for day, n in sends.items():
        assert 2 * n <= pts.MAX_PER_LINE, (day, n)
        assert day.weekday() < 5 and day not in pts.send_holidays(day.year)


def _matches(seq, rec_tag_uuids):
    """Does a status->Prospecting record with these tags satisfy every has_all condition of seq?"""
    return all(set((c.get("payload") or {}).get("values") or []) <= rec_tag_uuids
               for c in seq.get("conditions") or [] if c.get("condition") == "has_all")


def test_non_master_pattern_gates_master_first_exactly_one_sequence_matches():
    """f5 12-14: starting with an UNPATCHED master, a Tuesday (1-1-1-3) record must match only its
    pattern sequence, never the master too; a Monday (1-1-1-1) record only the master."""
    a = FakeAcct()
    assert pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)["ok"]
    tag = {t["title"]: t["uuid"] for t in a.tags}
    for pat in ("1-1-1-3", "1-1-1-1"):
        rec = {"t-line", tag[f"Start Gaps {pat}"]}
        hits = [q["title"] for q in a.seqs if _matches(q, rec)]
        assert len(hits) == 1, (pat, hits)
    # a record with only the line tag (no Start Gaps) starts nothing once the master is gated
    assert [q for q in a.seqs if _matches(q, {"t-line"})] == []


def test_pattern_held_when_master_gate_not_confirmed():
    a = FakeAcct()
    real = a.call

    def no_patch(path, method="GET", body=None):
        if method == "PATCH":   # DataSift silently ignores the master edit
            a.writes.append((method, path))
            return {}
        return real(path, method, body)
    a.call = no_patch
    res = pts.ensure_pattern(a, "SMS Line Z9", "1-1-1-3", live=True, reg=REG)
    assert not res["ok"] and "master" in res["why"]
    assert not any(d["title"].endswith("[1-1-1-3]") for d in a.drips)   # nothing created for the pattern


# ---------------------------------------------------------------- 2026-12-15 folder failure + rehearsal
def test_generated_drip_and_sequence_post_the_folder_uuid():
    a = FakeAcct()
    assert pts.ensure_pattern(a, "SMS Line Z9", "1-1-3-1", live=True, reg=REG)["ok"]
    assert a.drips[-1]["folder"] == a.drips[0]["folder"]
    assert a.seqs[-1]["folder"] == a.seqs[0]["folder"]["uuid"]


def _rehearsal_acct(monkeypatch):
    a = FakeAcct()
    a.drips[0]["actions"] = _master("+15555550100")
    monkeypatch.setattr(pts, "OUR_LINES", {"5555550100"}, raising=False)
    return a


def test_rehearsal_runs_the_create_path_without_writing(monkeypatch):
    a = _rehearsal_acct(monkeypatch)
    bad, writes = pts.rehearse_patterns(a, ["SMS Line Z9"], "1-1-3-1")
    assert bad == {} and len(writes) == 5 and a.writes == [] and len(a.seqs) == 1


def test_rehearsal_catches_the_1215_failure(monkeypatch):
    a = _rehearsal_acct(monkeypatch)
    monkeypatch.setattr(pts, "folder_uuid", lambda o: o.get("folder"))   # the old behaviour
    bad, _ = pts.rehearse_patterns(a, ["SMS Line Z9"], "1-1-1-3")
    assert "valid UUID" in bad["SMS Line Z9"] and a.writes == []


def test_rehearsal_reports_an_unknown_line(monkeypatch):
    bad, _ = pts.rehearse_patterns(_rehearsal_acct(monkeypatch), ["SMS Line Q1"], "1-1-3-1")
    assert "no master" in bad["SMS Line Q1"]
