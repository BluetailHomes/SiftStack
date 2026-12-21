"""Tests for the FCC 26-67 opt-out keywords in the SMS responder and pm_text_sender."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pm_text_sender as pm  # noqa: E402
import sms_auto_responder as r  # noqa: E402

FCC_SEVEN = ["STOP", "QUIT", "END", "REVOKE", "OPT OUT", "CANCEL", "UNSUBSCRIBE"]


@pytest.mark.parametrize("text", FCC_SEVEN + ["stop.", " Quit! ", "opt-out", "Opt  Out", "revoke", "Remove me"])
def test_keyword_is_stop(text):
    assert r.is_opt_out_keyword(text)
    assert pm.is_stop(text)


@pytest.mark.parametrize("text", ["Stop texting me about my house", "what's the end date", "", "cancel my appointment"])
def test_longer_wording_goes_to_classifier(text):
    assert not r.is_opt_out_keyword(text)


# "leave ... alone" family (2026-12-21, holiday-safety add; revised after e8 review 12-21). Two branches:
# me/us match anywhere (as "leave me alone" does on main); them/her/him/possessive match only as a command
# (start of message, after sentence punctuation, or after please/just) so caregiver messages are not
# suppressed. Lives here (not the suppression file, which skips where f5's local registry is absent) so it
# runs on main and in CI.
@pytest.mark.parametrize("text", [
    "leave me alone",  # the pre-existing case still matches
    "Leave us alone", "leave my family alone", "Leave me the hell alone", "leave us the hell alone",
    "Please leave my wife alone", "Leave me and my family alone", "Just leave them alone",
    "leave my mother alone", "Leave her alone", "Leave our house alone please", "Leave him alone",
    "Leave my family alone",  # command at start (e8)
    "leave me and my husband and kids alone",  # 5 intervening words, me/us anywhere (e8)
    "leave me, and my family, alone",  # commas, me/us anywhere (e8)
    "Not selling, leave my mom alone",  # command after a comma (e8 review 2 12-21)
])
def test_leave_alone_family_is_opt_out(text):
    assert r.is_opt_out_request(text)


# Benign "leave" wording the family pattern must NOT read as an opt-out. The caregiver cases (e8 review
# 12-21) have "leave <someone> alone" mid-clause, which must fall through to the classifier, never suppress.
@pytest.mark.parametrize("text", [
    "Can you leave a key under the mat", "I'll leave work around 5", "leave the offer with my agent",
    "We leave for vacation on Monday", "alone time is nice but call me", "leave a voicemail anytime",
    "I can't leave my mother alone, call me tomorrow", "I can't leave her alone right now",
    "Don't like to leave him alone so evenings are best", "I don't leave my wife alone, she is sick",
    "Had to leave my dad home alone today, can we talk at 5?",
    # interested sellers the wider me/us span used to catch (e8 review 2 12-21)
    "Leave me a message, I am home alone after 5",
    "leave me an offer for the house alone, not the land",
    "please leave me the price for the house alone",
    "I just leave my mom home alone in the mornings, call then",
])
def test_leave_wording_not_opt_out(text):
    assert not r.is_opt_out_request(text)


@pytest.mark.parametrize("text", FCC_SEVEN)
def test_classify_skips_the_model(monkeypatch, text):
    def boom(*a, **k):
        raise AssertionError("classifier should not be called for a bare keyword")
    monkeypatch.setattr(r, "_ask", boom)
    out = r.classify("rules", {"record": {}, "thread": [], "inbound_number": "8165550100", "inbound_text": text}, "m")
    assert out["category"] == "stop" and out["reply"] == "" and out["phone_status"] == "DNC"
    assert not out["needs_human"]
