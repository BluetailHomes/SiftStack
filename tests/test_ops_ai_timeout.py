"""The 22 s bounded-wait reply: a slow/hung OpenRouter call must surface as
AITimeout (which the /chat handler turns into "Still working on that — ask me
again in a minute."), not hang the request. urllib raises socket.timeout when
its urlopen timeout elapses; the client must translate that to AITimeout.
"""
import socket
import sys
from pathlib import Path

import pytest

_OPS = Path(__file__).resolve().parents[1] / "ops_server"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

orc = pytest.importorskip("openrouter_client")

_ZDR = {"anthropic/claude-sonnet-5.5", "openai/gpt-5.5", "anthropic/claude-haiku-5.5"}


def test_socket_timeout_becomes_aitimeout(monkeypatch):
    def _boom(*a, **k):
        raise socket.timeout("timed out")

    monkeypatch.setattr(orc.urllib.request, "urlopen", _boom)
    client = orc.OpenRouterClient(api_key="x", zdr_ids=_ZDR)
    with pytest.raises(orc.AITimeout):
        client.complete("acquisitions_brain",
                        [{"role": "user", "content": "hi"}], timeout=0.01)


def test_urlerror_timeout_becomes_aitimeout(monkeypatch):
    import urllib.error

    def _boom(*a, **k):
        raise urllib.error.URLError(socket.timeout("timed out"))

    monkeypatch.setattr(orc.urllib.request, "urlopen", _boom)
    client = orc.OpenRouterClient(api_key="x", zdr_ids=_ZDR)
    with pytest.raises(orc.AITimeout):
        client.complete("acquisitions_brain",
                        [{"role": "user", "content": "hi"}], timeout=0.01)
