"""The Fly ops monitors must post ONLY to the Acquisitions Space webhook.

e8 / Kaycie, 2026-12-19: GOOGLE_CHAT_WEBHOOK_URL carries the texting-response
notifications (sms-auto-responder, pm_text_sender, weekly_topup). A Fly alert
(balance/cost/key-expiry) must never land in that Space. The three monitors read
GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL only. This suite would fail the moment any
monitor reaches for the texting webhook.
"""
import os
import sys
from pathlib import Path

import pytest

_OPS = Path(__file__).resolve().parents[1] / "ops_server"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

balance_monitor = pytest.importorskip("balance_monitor")
cost_monitor = pytest.importorskip("cost_monitor")
key_expiry_monitor = pytest.importorskip("key_expiry_monitor")

ACQ_URL = "https://chat.googleapis.com/ACQUISITIONS/webhook"
TEXTING_URL = "https://chat.googleapis.com/TEXTING/webhook"

MONITORS = [balance_monitor, cost_monitor, key_expiry_monitor]


class _Capture:
    """Records the URL urlopen was handed; returns a no-op context manager."""
    def __init__(self):
        self.urls = []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b""


@pytest.fixture
def capture(monkeypatch):
    cap = _Capture()
    for mod in MONITORS:
        monkeypatch.setattr(mod.urllib.request, "urlopen", cap)
    return cap


@pytest.mark.parametrize("mod", MONITORS, ids=lambda m: m.__name__)
def test_monitor_posts_to_acquisitions_webhook(mod, monkeypatch, capture):
    monkeypatch.setenv("GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL", ACQ_URL)
    monkeypatch.setenv("GOOGLE_CHAT_WEBHOOK_URL", TEXTING_URL)  # decoy
    mod._chat_post("alert")
    assert capture.urls == [ACQ_URL]
    assert TEXTING_URL not in capture.urls


@pytest.mark.parametrize("mod", MONITORS, ids=lambda m: m.__name__)
def test_monitor_silent_without_acquisitions_webhook(mod, monkeypatch, capture):
    # Only the texting webhook is set -> the monitor must NOT post anywhere.
    monkeypatch.delenv("GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("GOOGLE_CHAT_WEBHOOK_URL", TEXTING_URL)
    mod._chat_post("alert")
    assert capture.urls == []


def test_no_monitor_source_references_texting_webhook():
    # Static guard: the monitor modules name the acquisitions var only.
    for mod in MONITORS:
        src = Path(mod.__file__).read_text(encoding="utf-8")
        # Allow the name inside a comment explaining the separation, but it must
        # never be the subject of an os.environ.get(...) read.
        assert 'os.environ.get("GOOGLE_CHAT_WEBHOOK_URL"' not in src
        assert "GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL" in src
