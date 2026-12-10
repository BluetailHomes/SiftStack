"""Responder <-> f5's suppression registry, plus f5's three fixes (2026-12-02). No network."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import sms_auto_responder as R  # noqa: E402
S = pytest.importorskip("suppression")  # registry is local-only (f5); skip where it isn't installed

N = "8165550001"


# ---------- fix (a): opt-out said in words ----------
@pytest.mark.parametrize("text", [
    "Stop texting me", "Please stop messaging me!", "Don't text this number again", "do not contact me",
    "Remove me from your list", "Take my number off your list", "lose my number", "Unsubscribe",
    "opt me out", "Leave me alone", "STOP", "No more texts please", "Don’t text me",
])
def test_opt_out_phrases(text):
    assert R.is_opt_out_request(text)


@pytest.mark.parametrize("text", [
    "Don't call me, text me instead", "Can you stop by Tuesday?", "who is this", "Yes it's mine",
    "I stopped by the house", "Text me the offer", "not interested right now", "Call me after 5",
])
def test_not_opt_outs(text):
    assert not R.is_opt_out_request(text)


def test_pushback_with_opt_out_wording_becomes_stop():
    out = R.apply_opt_out({"category": "pushback", "reply": "Sorry to bother you!", "phone_status": "leave",
                           "needs_human": False}, "Stop texting me")
    assert out["category"] == "stop" and out["reply"] == "" and out["phone_status"] == "DNC"


# ---------- fix (b): not owner + quit -> WRONG_DNC, number opt-out ----------
class FakeDS:
    def __init__(self):
        self.writes = []

    def set_phone_status(self, owner_uuid, ph, status):
        self.writes.append((ph["number"], status))
        return True


def test_not_owner_plus_quit_marks_wrong_dnc():
    out = R.apply_opt_out({"category": "not_owner", "reply": "", "phone_status": "WRONG"},
                          "Wrong person, stop texting me")
    assert out["category"] == "not_owner" and out["opt_out"]
    owner = {"uuid": "o1", "phones": [{"number": N, "status": "UNKNOWN"}]}
    ds = FakeDS()
    line = R.mark_number_dnc_if_stop(ds, owner, N, out)
    assert ds.writes == [(N, "WRONG_DNC")] and "WRONG_DNC" in line
    assert owner["phones"][0]["status"] == "WRONG_DNC"  # in-memory, for the swap that follows
    assert R.suppression_class(out, "UNKNOWN", False) == "number_opt_out"


def test_plain_not_owner_is_not_dnc():
    owner = {"uuid": "o1", "phones": [{"number": N, "status": "UNKNOWN"}]}
    ds = FakeDS()
    assert R.mark_number_dnc_if_stop(ds, owner, N, {"category": "not_owner"}) == ""
    assert ds.writes == []


# ---------- fix (c): swap_drip never overwrites a DNC with WRONG ----------
@pytest.mark.parametrize("status", ["CORRECT_DNC", "WRONG_DNC", "DNC"])
def test_swap_drip_leaves_dnc_alone(monkeypatch, status):
    import drip_swap
    import pm_text_sender
    monkeypatch.setattr(drip_swap, "handle", lambda *a, **k: {"line": "Drip: swapped"})
    monkeypatch.setattr(pm_text_sender, "Sift", lambda key: None)
    ds = FakeDS(); ds.key = "k"
    owner = {"uuid": "o1", "phones": [{"number": N, "status": status}]}
    line = R.swap_drip(ds, "p1", [{"history_uuid": "h"}], owner, N, None, "not_owner")
    assert ds.writes == [] and line == "Drip: swapped"


# ---------- registry classes and the write ----------
@pytest.mark.parametrize("out,prior,matched,cls", [
    ({"category": "stop"}, "CORRECT", False, "owner_opt_out"),
    ({"category": "stop"}, "UNKNOWN", False, "number_opt_out"),
    ({"category": "stop"}, "CORRECT", True, "number_opt_out"),      # line-matched: holder unknown
    ({"category": "not_owner", "opt_out": True}, "CORRECT", False, "number_opt_out"),
    ({"category": "wrong_number"}, "UNKNOWN", False, "wrong_number"),
    ({"category": "owner_not_selling"}, "CORRECT", False, "not_interested"),
    ({"category": "interest"}, "CORRECT", False, None),
    ({"category": "unclear"}, None, False, None),
])
def test_suppression_class(out, prior, matched, cls):
    assert R.suppression_class(out, prior, matched) == cls


def test_registry_off_by_default(monkeypatch):
    monkeypatch.delenv("SUPPRESSION_REGISTRY", raising=False)
    assert R.record_suppression({"category": "stop"}, number=N, owner_uuid="o1", property_uuid="p1",
                                prior_status="CORRECT", matched=False, quote="STOP", event_id="e1") == ""
    assert R.suppression_check(N, owner_uuid="o1", property_uuid="p1") is None


def test_records_and_blocks(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    line = R.record_suppression({"category": "stop"}, number=N, owner_uuid="o1", property_uuid="p1",
                                prior_status="UNKNOWN", matched=False, quote="Stop texting me",
                                event_id="e1", registry=reg)
    assert line.startswith("Suppression: number_opt_out")
    # the same number on a different record is blocked too
    d = R.suppression_check(N, owner_uuid="o2", property_uuid="p2", registry=reg)
    assert d.blocked and d.level == "hard"
    # recording the same STOP again adds evidence, not a second entry
    R.record_suppression({"category": "stop"}, number=N, owner_uuid="o1", property_uuid="p1",
                         prior_status="UNKNOWN", matched=False, quote="STOP", event_id="e2", registry=reg)
    act = list(reg.active())   # number_opt_out + the owner review hold, each once
    assert sorted(e["class"] for e in act) == ["number_opt_out", "owner_review_hold"]
    assert all(e["evidence"] == ["event:e1", "event:e2"] for e in act)


def test_wrong_number_is_owner_scoped(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    R.record_suppression({"category": "wrong_number"}, number=N, owner_uuid="o1", property_uuid="p1",
                         prior_status="UNKNOWN", matched=False, quote="wrong number", event_id="e1", registry=reg)
    assert R.suppression_check(N, owner_uuid="o1", property_uuid="p1", registry=reg).blocked
    assert not R.suppression_check(N, owner_uuid="o9", property_uuid="p9", registry=reg).blocked


def test_wrong_number_stop_records_both_and_owner_stays_eligible(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    out = R.apply_opt_out({"category": "not_owner", "reply": "", "phone_status": "WRONG"}, "Wrong person, stop texting me")
    assert out.get("opt_out")
    line = R.record_suppression(out, number=N, owner_uuid="o1", property_uuid="p1", prior_status="UNKNOWN",
                                matched=False, quote="Wrong person, stop texting me", event_id="e1", registry=reg)
    assert "number_opt_out" in line and "wrong_number" in line
    classes = sorted(e["class"] for e in reg.active())
    assert classes == ["number_opt_out", "wrong_number"]
    assert all(e["source"] == "sms_inbound" and e["recorded_by"] == "4c" for e in reg.active())
    assert R.suppression_check(N, owner_uuid="o2", property_uuid="p2", registry=reg).level == "hard"
    assert not R.suppression_check("9135550000", owner_uuid="o1", property_uuid="p1", registry=reg).blocked


def test_confirmed_owner_stop_blocks_owner_and_later_numbers(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    R.record_suppression({"category": "stop"}, number=N, owner_uuid="o1", property_uuid="p1",
                         prior_status="CORRECT", matched=False, quote="STOP", event_id="e1", registry=reg)
    assert R.suppression_check("9135550000", owner_uuid="o1", property_uuid=None, registry=reg).level == "hard"


def test_check_fails_safe_on_registry_error():
    class Broken:
        def check(self, *a, **k):
            raise RuntimeError("bad key")
    d = R.suppression_check(N, owner_uuid="o1", property_uuid="p1", registry=Broken())
    assert d.blocked and d.level == "hard" and "bad key" in d.reason


def test_check_fails_safe_when_registry_cannot_load(monkeypatch):
    monkeypatch.setenv("SUPPRESSION_REGISTRY", "true")
    monkeypatch.setenv("SUPPRESSION_KEY", "x")
    monkeypatch.setattr(S, "Registry", lambda *a, **k: (_ for _ in ()).throw(OSError("missing file")))
    d = R.suppression_check(N, owner_uuid="o1", property_uuid="p1")
    assert d.blocked and "missing file" in d.reason


# ---------- G2/G3 (f3 via f5, 12-02): classifier failure never loses an opt-out ----------
def _classify_failing(monkeypatch, text):
    monkeypatch.setattr(R, "_ask", lambda *a, **k: None)
    return R.classify("rules", {"record": {}, "thread": [], "inbound_number": N, "inbound_text": text}, "m")


@pytest.mark.parametrize("text", ["please stop texting me", "Not interested. Stop", "stop it", "never text me",
                                  "no more calls", "Stop calling me", "I said no, STOP!"])
def test_opt_out_survives_classifier_failure(monkeypatch, text):
    out = _classify_failing(monkeypatch, text)
    assert out["category"] == "stop" and out["phone_status"] == "DNC" and out["reply"] == ""
    assert out["needs_human"] and out["classifier_failed"]


def test_classifier_failure_flags_a_human(monkeypatch):
    out = _classify_failing(monkeypatch, "what would you pay for it")
    assert out["category"] == "unclear" and out["needs_human"] and out["phone_status"] == "leave"


@pytest.mark.parametrize("text", ["Please don't stop", "We stopped renting it", "Stop by anytime after 5"])
def test_g3_does_not_overreach(text):
    assert not R.is_opt_out_request(text)


# ---------- policy 2026-12-02: opt-out scope labels + C&D ----------
@pytest.mark.parametrize("text", [
    "This is a formal notice to cease and desist all calls, text messages, and mailings",
    "Cease & desist or I'll sue", "This is a TCPA violation", "My lawyer will be contacting you",
    "I'm reporting you to the FCC", "This is harassment",
])
def test_cease_and_desist_detected(text):
    out = R.apply_opt_out({"category": "pushback", "reply": "Sorry!", "needs_human": False}, text)
    assert out["cease_and_desist"] and out["category"] == "stop" and out["reply"] == "" and out["needs_human"]


@pytest.mark.parametrize("text", [
    "My attorney is handling the estate", "Talk to my lawyer about the probate", "Stop", "Wrong number",
])
def test_not_cease_and_desist(text):
    assert not R.is_cease_and_desist(text)


@pytest.mark.parametrize("out,prior,matched,scope", [
    ({"category": "stop", "cease_and_desist": True}, "UNKNOWN", False, "cease_and_desist"),
    ({"category": "not_owner", "opt_out": True}, "CORRECT", False, "wrong_number"),
    ({"category": "stop"}, "CORRECT", False, "confirmed_owner"),
    ({"category": "stop"}, "CORRECT", True, "unconfirmed"),
    ({"category": "stop"}, "UNKNOWN", False, "unconfirmed"),
    ({"category": "interest"}, "CORRECT", False, None),
])
def test_opt_out_scope(out, prior, matched, scope):
    assert R.opt_out_scope(out, prior, matched) == scope


def test_cease_and_desist_blocks_owner_and_number_everywhere(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    out = R.apply_opt_out({"category": "unclear"}, "cease and desist all contact")
    line = R.record_suppression(out, number=N, owner_uuid="o1", property_uuid="p1", prior_status="UNKNOWN",
                                matched=False, quote="cease and desist", event_id="e1", registry=reg)
    assert "owner_opt_out" in line and "C&D" in line
    assert R.suppression_check("9135550000", owner_uuid="o1", property_uuid=None, registry=reg).level == "hard"
    assert R.suppression_check(N, owner_uuid="o2", property_uuid="p2", registry=reg).level == "hard"
    assert all("cease_and_desist" in (e.get("flags") or []) for e in reg.active())


def test_unconfirmed_stop_holds_owner_for_review(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    line = R.record_suppression({"category": "stop"}, number=N, owner_uuid="o1", property_uuid="p1",
                                prior_status="UNKNOWN", matched=False, quote="STOP", event_id="e1", registry=reg)
    assert line.startswith("Suppression: number_opt_out") and "owner_review_hold" in line
    assert sorted(e["class"] for e in reg.active()) == ["number_opt_out", "owner_review_hold"]
    # policy item 5: no other number reaches the owner while the review is pending
    d = R.suppression_check("9135550000", owner_uuid="o1", property_uuid=None, registry=reg)
    assert d.blocked and d.level == "review"
    # the hold is not an opt-out: another owner on a different number is untouched
    assert not R.suppression_check("9135550000", owner_uuid="o2", property_uuid="p2", registry=reg).blocked


def test_unconfirmed_stop_without_owner_id_is_flagged(tmp_path):
    reg = S.Registry(tmp_path / "r.json", key="test")
    line = R.record_suppression({"category": "stop"}, number=N, owner_uuid=None, property_uuid=None,
                                prior_status=None, matched=True, quote="STOP", event_id="e1", registry=reg)
    assert "OWNER HOLD NOT RECORDED" in line
    assert [e["class"] for e in reg.active()] == ["number_opt_out"]


def test_wrong_number_plus_stop_is_wrong_number_scope_not_unconfirmed():
    out = R.apply_opt_out({"category": "wrong_number", "reply": ""}, "wrong number, stop texting me")
    assert R.opt_out_scope(out, "UNKNOWN", False) == "wrong_number"
    # if the classifier fails, the fallback is the stricter unconfirmed path
    assert R.opt_out_scope(R.classifier_failed("wrong number, stop texting me"), "UNKNOWN", False) == "unconfirmed"
