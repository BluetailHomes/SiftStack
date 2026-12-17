"""Seller links never reach Slack, Google Chat or the record note (2026-12-17). Fictional data only."""
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("OUR_LINES", "8165550101,8165550102")

import sms_auto_responder as R  # noqa: E402

OURS = "https://app.reisift.io/records/properties/abc/details"


@pytest.mark.parametrize("link", ["https://scam.example/a?b=1", "HTTP://scam.example", "www.scam.example", "bit.ly/3xYz", "scam.com",
                                  "pay-me.xyz", "sub.scam.co.uk/x", "https://app.reisift.io.scam.example/records/",
                                  "https://app.reisift.io@scam.example/x", "ftp://scam.example/f", "<https://scam.example|app.reisift.io>",
                                  "http:/scam.example", "scam.com?x=1", "scam.com:8080/x", "scam.vip", "scam.store", "xn--scam-abc.xn--p1ai",
                                  "scam\u043f.\u0440\u0444", "\u0441\u0430\u0439\u0442.\u0440\u0444/scam", "203.0.113.9/scam"])
def test_links_are_removed(link):
    out = R.strip_links(f"look {link} now")
    assert "scam" not in out and "bit.ly" not in out and "pay-me" not in out and R.LINK_REMOVED in out and out.startswith("look ")


@pytest.mark.parametrize("text", ["No Thanks", "ok.thanks", "Call me at 8 p.m. tomorrow", "bob.smith@gmail.com", "$5.50/month", "yes/no", "",
                                  "123 Main St. Unit 4", "Not interested.Stop", "stop.Do not text", "Call.me", "I.live here", "Sold it.Sorry", OURS])
def test_ordinary_text_emails_and_our_own_links_stay(text):
    assert R.strip_links(text) == text


def test_every_post_is_stripped_for_both_webhooks():
    sent = []
    with patch.dict(os.environ, {"SLACK_WEBHOOK_URL": "s", "GOOGLE_CHAT_WEBHOOK_URL": "g"}), \
            patch.object(R.requests, "post", side_effect=lambda u, json, timeout: sent.append(json["text"]) or type("X", (), {"status_code": 200})()):
        assert R.slack(f"> https://scam.example/x\nSuggested: (none)\n{OURS}", needs_human=True)
    assert len(sent) == 2 and all("scam" not in t and OURS in t and R.LINK_REMOVED in t for t in sent)


@pytest.mark.parametrize("sep", [",", "|", "](", ";", " "])
def test_a_link_glued_to_ours_is_still_removed(sep):
    out = R.strip_links(f"{OURS}{sep}https://scam.example/x")
    assert out.startswith(OURS) and "scam" not in out and R.LINK_REMOVED in out


def test_nothing_is_left_after_a_bare_domain():
    assert R.strip_links("go scam.com?x=1 ok") == f"go {R.LINK_REMOVED} ok"


def test_the_whole_note_is_cleaned_including_the_models_words():
    posted = []
    ds = type("D", (), {"post_message": lambda self, u, n: posted.append(n) or True})()
    R.post_note(ds, "p1", "[auto-reply 12345678] DRAFT\nOwner texted: 'https://scam.example'\nWhy: seller sent scam.com/x")
    assert posted[0].startswith("[auto-reply 12345678]") and "scam" not in posted[0]


def test_public_log_never_quotes_model_output_or_the_webhook(caplog):
    with patch.dict(os.environ, {"SLACK_WEBHOOK_URL": "https://hooks.example/SECRET"}, clear=False), \
            patch.object(R.requests, "post", side_effect=R.requests.ConnectionError("url: /SECRET")):
        R.slack("x")
    assert "SECRET" not in caplog.text and "ConnectionError" in caplog.text
    src = Path(R.__file__).read_text(encoding="utf-8")
    assert "%.300s" not in src
