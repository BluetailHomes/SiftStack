"""DataSift marks a number Correct by itself when it becomes the primary (seen live 2026-12-14). Such a mark must not
turn a STOP into an owner opt-out or count as a confirmed contact (f5, 2026-12-16). Shapes copied from live logs."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import pm_text_sender as pts  # noqa: E402
import sms_auto_responder as R  # noqa: E402

N, OTHER = "8165550101", "8165550102"


def st(frm, to, ts, n=N, source="internal-api"):
    return {"event_type": "owner.phone.status.updated", "timestamp": ts, "source": source, "payload": {"owner": {"phone": n, "status": [frm, to]}}}


def prim(ts, n=N, old=None):
    return {"event_type": "owner.updated", "timestamp": ts, "source": "internal-api", "payload": {"owner": {"primary_phone": [old, n]}}}


AUTO = [prim("2026-12-14 17:31:34"), st("UNKNOWN", "CORRECT", "2026-12-14 17:31:34")]
PERSON = [prim("2026-12-14 17:31:34"), st("UNKNOWN", "CORRECT", "2026-12-15 16:00:00", source="smrtphone")]
OLD_CONFIRM = [st("UNKNOWN", "CORRECT", "2026-12-10 16:00:00"), st("CORRECT", "NO_ANSWER", "2026-12-11 16:00:00"),
               prim("2026-12-14 17:31:34"), st("NO_ANSWER", "CORRECT", "2026-12-14 17:31:34")]


@pytest.mark.parametrize("evs,want", [
    (AUTO, "auto"), (AUTO[::-1], "auto"), (PERSON, "confirmed"), (OLD_CONFIRM, "confirmed"), ([], None),
    (AUTO + [st("CORRECT", "CORRECT", "2026-12-15 10:00:00")], "confirmed"),
    ([st("UNKNOWN", "CORRECT", "2026-12-10 16:00:00"), st("CORRECT", "WRONG", "2026-12-11 16:00:00")] + AUTO, "auto"),
    ([prim("2026-12-14 17:31:34", n=OTHER), st("UNKNOWN", "CORRECT", "2026-12-14 17:31:34")], "confirmed"),
    ([{"event_type": "owner.updated", "timestamp": "2026-12-14 17:31:34", "payload": {"owner": {"age": [1, 2]}}}], None)])
def test_where_a_correct_mark_came_from(evs, want):
    assert pts.correct_source(evs, N) == want


@pytest.mark.parametrize("evs,owner_stop", [(AUTO, False), (PERSON, True), (OLD_CONFIRM, True), ([], False)])
def test_stop_policy_after_a_correct_mark(evs, owner_stop):
    evs = evs + [st("CORRECT", "DNC", "2026-12-16 16:01:50")]
    s = pts.stop_policy({}, {N: {"number": N, "status": "DNC"}}, pts.dnc_origins(evs))
    assert s["owner_stop"] is owner_stop and s["hold"] and N in s["blocked"] and (N in s["review"]) is (not owner_stop)


def test_unreadable_log_holds_and_an_owner_opt_out_is_never_downgraded():
    s = pts.stop_policy({}, {N: {"number": N, "status": "CORRECT_DNC"}}, None)
    assert not s["owner_stop"] and s["hold"] and N in s["blocked"]
    for flag in ("dnc", "opt_out"):
        s = pts.stop_policy({flag: True}, {N: {"number": N, "status": "DNC"}}, pts.dnc_origins(AUTO + [st("CORRECT", "DNC", "2026-12-16 16:01:50")]))
        assert s["owner_stop"] and s["hold"]


class DS:
    def __init__(self): self.wrote = []
    def set_phone_status(self, owner, ph, new): self.wrote.append(new); return True


@pytest.mark.parametrize("prior,phone,scope", [("UNKNOWN", "DNC", "unconfirmed"), ("CORRECT", "CORRECT_DNC", "confirmed_owner")])
def test_responder_marks_the_number_either_way(prior, phone, scope):
    out, ds = {"category": "stop"}, DS()
    R.mark_number_dnc_if_stop(ds, {"uuid": "o", "phones": [{"number": N, "status": "CORRECT"}]}, N, out, prior=prior)
    assert ds.wrote == [phone] and R.opt_out_scope(out, prior, False) == scope
    assert R.suppression_class(out, prior, False) == ("owner_opt_out" if prior == "CORRECT" else "number_opt_out")


class FullDS(DS):
    """Just enough DataSift for one STOP to go through handle()."""
    def __init__(self, evs): super().__init__(); self.evs, self.notes = evs, []
    def search(self, must, limit=200): return [{"uuid": "p1", "address": {"street": "1 Test St"}}]
    def property(self, pu):
        return {"uuid": pu, "status": "prospecting", "address": {"street": "1 Test St", "city": "X", "state": "MO"}, "tags": [],
                "owner": {"uuid": "o1", "primary_phone": N, "phones": [{"number": N, "status": "CORRECT", "type": "MOBILE", "tags": []}]}}
    def logs(self, pu): return self.evs
    def post_message(self, pu, text): self.notes.append(text); return True
    def running_drips(self, pu): return []


@pytest.mark.parametrize("evs,phone,scope", [(AUTO, "DNC", "unconfirmed"), (PERSON, "CORRECT_DNC", "confirmed_owner"), ([], "DNC", "unconfirmed")])
def test_a_stop_through_the_whole_responder(monkeypatch, evs, phone, scope):
    ds, rec = FullDS(evs), []
    monkeypatch.setattr(R, "pick_property", lambda *a: {"uuid": "p1"}); monkeypatch.setattr(R, "already_handled", lambda *a: (False, False))
    monkeypatch.setattr(R, "classify", lambda *a: {"category": "stop", "confidence": 1.0, "reply": "", "reason": "x"})
    monkeypatch.setattr(R, "slack", lambda *a, **k: None); monkeypatch.setattr(R, "record_suppression", lambda out, **k: rec.append(k["prior_status"]) or "")
    ev = {"timestamp": "2026-12-16 16:00:52", "resource": "o1", "payload": {"sms": {"uuid": "abcdef12", "origin_number": N, "destination_number": "8165550199", "message": "STOP"}}}
    r = R.handle(ds, "", ev, "draft", False, "m", set())
    assert ds.wrote == [phone] and r["opt_out_scope"] == scope and len(ds.notes) == 1
    assert rec == ["CORRECT" if scope == "confirmed_owner" else "UNKNOWN"]


def test_the_daily_report_does_not_count_an_automatic_mark(monkeypatch):
    evs = [prim("2026-12-16 15:00:00"), st("UNKNOWN", "CORRECT", "2026-12-16 15:00:00"),
           prim("2026-12-16 15:00:00", n=OTHER), st("UNKNOWN", "CORRECT", "2026-12-16 15:00:00", n=OTHER),
           st("CORRECT", "NO_ANSWER", "2026-12-16 17:00:00", n=OTHER, source="smrtphone"),
           st("UNKNOWN", "CORRECT", "2026-12-16 17:30:00", n="8165550103", source="smrtphone")]
    monkeypatch.setattr(pts, "property_logs", lambda api, u: [dict(e) for e in evs])
    det = {"uuid": "p1", "address": {}, "owner": {"phones": [{"number": N, "status": "CORRECT"}, {"number": OTHER, "status": "NO_ANSWER"}, {"number": "8165550103", "status": "CORRECT"}]}}
    api = type("A", (), {"call": lambda s, p, *a, **k: det})()
    m = pts._model_record(api, {"uuid": "p1"}, "2026-12-16", "c", {"selected": 0, "skipped": 0, "errors": 0})
    assert m["phones"][N]["status"] == "UNKNOWN" and m["phones"]["8165550103"]["status"] == "CORRECT"
    assert [(x["phone"], x["frm"], x["to"]) for x in m["marks"]] == [(OTHER, "UNKNOWN", "NO_ANSWER"), ("8165550103", "UNKNOWN", "CORRECT")]


def test_an_automatic_mark_never_hides_the_callers_last_mark(monkeypatch):
    """98, 2026-12-16: confirmed earlier, No Answer today, then set as primary again by the automation."""
    evs = [st("UNKNOWN", "CORRECT", "2026-12-10 16:00:00", source="smrtphone"), st("CORRECT", "NO_ANSWER", "2026-12-16 16:00:00", source="smrtphone"),
           prim("2026-12-16 18:00:00"), st("NO_ANSWER", "CORRECT", "2026-12-16 18:00:00")]
    monkeypatch.setattr(pts, "property_logs", lambda api, u: [dict(e) for e in evs])
    det = {"uuid": "p1", "address": {}, "owner": {"phones": [{"number": N, "status": "CORRECT"}]}}
    m = pts._model_record(type("A", (), {"call": lambda s, p, *a, **k: det})(), {"uuid": "p1"}, "2026-12-16", "c", {"selected": 0, "skipped": 0, "errors": 0})
    assert [x["to"] for x in m["marks"]] == ["NO_ANSWER"] and m["phones"][N]["status"] == "CORRECT"
