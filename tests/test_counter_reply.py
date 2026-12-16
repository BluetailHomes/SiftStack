"""A seller's counter is never drafted as "Glad to hear it" (e8, 2026-12-15). Fictional data only."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("OUR_LINES", "8165550101,8165550102")

import daily_callbacks as C  # noqa: E402
import followup_tracks as ft  # noqa: E402
import sms_auto_responder as R  # noqa: E402

UPBEAT = "Glad to hear it. Britney will reach out shortly to learn a bit about the house."


def run(monkeypatch, text, cat, reply=UPBEAT, status="New Lead", phone="CORRECT"):
    monkeypatch.setattr(R, "_ask", lambda prompt, model: None if cat is None else {
        "category": cat, "reply": reply, "phone_status": phone, "property_status": status,
        "note": "", "needs_human": False, "confidence": 0.9, "reason": "model"})
    ctx = {"record": {"owner_first_name": "Pat"}, "thread": [], "inbound_number": "8165550111", "inbound_text": text}
    return R.classify("", ctx, "m")


@pytest.mark.parametrize("text", [
    "No. I'm not going below $123,000",
    "No. I’m not going below 123000",
    "Not going any lower",
    "I won't take that",
    "I wont take less than 100k",
    "I will not accept your offer",
    "Can't go lower than that",
    "I need at least $99,000",
    "at least 99k",
    "Nothing less than 99,000",
    "No",
    "Nope, what else you got",
])
def test_counter_gets_no_upbeat_draft_and_goes_to_a_human(monkeypatch, text):
    out = run(monkeypatch, text, "interest")
    assert (out["category"], out["reply"], out["property_status"], out["needs_human"]) == ("counter", "", "leave", True)


@pytest.mark.parametrize("cat", ["owner_not_selling", "pushback", "price_question", "call_me", "unclear"])
def test_price_floor_beats_other_labels_and_is_never_not_interested(monkeypatch, cat):
    out = run(monkeypatch, "Not selling, I won't take less than $99,000", cat, status="Not Interested")
    assert out["category"] == "counter" and out["property_status"] == "leave"
    assert R.suppression_class(out, "CORRECT", False) is None


def test_model_chosen_counter_still_has_no_reply(monkeypatch):
    out = run(monkeypatch, "Too low", "counter")
    assert out["category"] == "counter" and out["reply"] == "" and out["needs_human"]


@pytest.mark.parametrize("text,cat", [
    ("No, not for sale", "owner_not_selling"),
    ("No this is his daughter", "not_owner"),
    ("No, she passed away", "probate_death"),
    ("No, we sold it. Wouldn't go lower", "already_sold"),
    ("No, call me", "call_me"),
])
def test_no_keeps_the_specific_category(monkeypatch, text, cat):
    assert run(monkeypatch, text, cat, reply="")["category"] == cat


@pytest.mark.parametrize("text", [
    "No problem, tell me more", "No idea, maybe", "No mortgage on it, maybe", "November maybe", "Not sure, maybe",
    "It won't take long to decide, maybe", "I won't take calls but I might sell", "at least 3 years from now maybe",
])
def test_real_interest_is_untouched(monkeypatch, text):
    out = run(monkeypatch, text, "interest")
    assert out["category"] == "interest" and out["reply"] == UPBEAT


@pytest.mark.parametrize("text", ["No. Stop texting me", "I won't take that. Remove me"])
def test_opt_out_wins(monkeypatch, text):
    out = run(monkeypatch, text, "interest")
    assert out["category"] == "stop" and out["phone_status"] == "DNC" and out["reply"] == ""


def test_wrong_number_and_cease_and_desist_win(monkeypatch):
    assert run(monkeypatch, "No, wrong number", "interest")["category"] == "wrong_number"
    out = run(monkeypatch, "No. I won't take that, my lawyer will sue", "interest")
    assert out["category"] == "stop" and out["cease_and_desist"]


def test_classifier_failure_still_routes_a_counter(monkeypatch):
    out = run(monkeypatch, "not going below $99,000", None)
    assert out["category"] == "counter" and out["classifier_failed"] and out["needs_human"]


def test_counter_reaches_rahafs_callbacks_and_never_enrolls_follow_up_texts():
    assert "counter" in C.CALL_CATS
    assert "counter" not in ft.POSITIVE_NEUTRAL
    assert "counter" in R.ALL_CATEGORIES and "| counter |" in R.load_rules()


# ---------------------------------------------------------------- f5 review of ce9188c (2026-12-15)
@pytest.mark.parametrize("text,cat,cls", [
    ("I won't accept any offers", "owner_not_selling", "not_interested"),
    ("I will not accept any offer, it's not for sale", "owner_not_selling", "not_interested"),
    ("I won't take offers on my home", "owner_not_selling", "not_interested"),
    ("I won't accept solicitations", "pushback", None),
])
def test_flat_refusal_keeps_its_label(monkeypatch, text, cat, cls):
    status = "Not Interested" if cls else "leave"
    out = run(monkeypatch, text, cat, reply="", status=status)
    assert out["category"] == cat and out["property_status"] == status
    assert R.suppression_class(out, "CORRECT", False) == cls


@pytest.mark.parametrize("text", ["I won't take that", "I will not accept your offer", "I won't take 90k",
                                  "I won't accept any offers under 90k"])
def test_refusing_our_number_is_still_a_counter(monkeypatch, text):
    assert run(monkeypatch, text, "owner_not_selling", status="Not Interested")["category"] == "counter"


def callback_group(text, cat):
    import datetime as dt
    return C.classify({"kind": "text", "number": "8165550111", "at": dt.datetime(2026, 12, 15, 11), "text": text,
                       "category": cat})[0]


def test_text_only_owner_naming_a_floor_is_never_put_in_the_call_group(monkeypatch):
    text = "Text only, don't call me. I won't take less than 90k"
    out = run(monkeypatch, text, "text_only")
    assert (out["category"], out["reply"], out["property_status"], out["needs_human"]) == ("text_only", "", "leave", True)
    assert callback_group(text, out["category"]) == "text"


@pytest.mark.parametrize("text", ["Not for sale. Do not call. I won't take that",
                                  "Don’t call me. Not going below 90k", "No calls. I need at least 90k"])
def test_counter_that_says_dont_call_is_texted(monkeypatch, text):
    out = run(monkeypatch, text, "owner_not_selling")
    assert out["category"] == "counter" and callback_group(text, "counter") == "text"


def test_plain_counter_is_in_the_call_group():
    assert callback_group("No. I'm not going below 90k", "counter") == "call"
    assert callback_group("I won't take that, call me", "counter") == "call"


@pytest.mark.parametrize("text,cat", [("I won't take that", "interest"),
                                      ("Text only. I won't take less than 90k", "text_only")])
def test_counter_removes_text_ok(monkeypatch, text, cat):
    class DS:
        removed, added = [], []
        def remove_tags(self, u, t): self.removed += t; return True
        def add_tags(self, u, t): self.added += t; return True
    DS.removed, DS.added = [], []
    monkeypatch.setenv("TEXT_OK_LIVE", "true")
    R.followup_update(DS(), "p", {"tags": ["Text OK"], "status": None}, run(monkeypatch, text, cat), True, False, "8165550101")
    assert "counter" in ft.NEGATIVE and DS.removed == ["Text OK"] and DS.added == []
