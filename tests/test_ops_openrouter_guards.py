"""Offline tests for the OpenRouter runaway guards (CEO-1219-FLYCOST / SCNUM).

The soft spend cap and the per-run call cap both raise inside the lock BEFORE
any network call, so these need no HTTP mock.
"""
import sys
from pathlib import Path

import pytest

_OPS = Path(__file__).resolve().parents[1] / "ops_server"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

orc = pytest.importorskip("openrouter_client")


def _client():
    return orc.OpenRouterClient(api_key="test-key-not-used")


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        orc.OpenRouterClient(api_key="")


def test_unknown_task_rejected():
    with pytest.raises(ValueError):
        _client().complete("not_a_task", [{"role": "user", "content": "hi"}])


def test_call_cap_blocks_before_network():
    c = _client()
    c._calls = orc.MAX_CALLS_PER_RUN  # at the cap
    with pytest.raises(orc.CallCapReached):
        c.complete("classify", [{"role": "user", "content": "hi"}])


def test_spend_cap_blocks_before_network():
    c = _client()
    c._spent = orc.SPEND_SOFT_CAP_USD  # at the cap
    with pytest.raises(orc.SpendCapReached):
        c.complete("classify", [{"role": "user", "content": "hi"}])


def test_caps_are_sane_defaults():
    assert orc.MAX_CALLS_PER_RUN >= 1
    assert orc.SPEND_SOFT_CAP_USD > 0
