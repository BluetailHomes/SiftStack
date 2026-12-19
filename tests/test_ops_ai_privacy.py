"""Privacy-posture tests for the OpenRouter client (AIPRIVACY-BUILD / MSA).

The DataSift MSA bars Data in a third-party AI unless a no-training contract
applies. These tests prove, without any real network call, that:
  * every confidential request carries provider.zdr=true + data_collection=deny
    and is sent ONLY to ZDR-eligible models,
  * a confidential request fails closed (raises, sends nothing) when no ZDR
    endpoint is available -- it is never retried off-ZDR,
  * a post-check fails closed if OpenRouter routes a confidential call to a
    non-ZDR model (the content is not returned),
  * even sanitized (non-identifiable) tasks still send data_collection=deny,
  * the API key is sent only in the auth header, never in the JSON body.

No secret and no real request: urlopen is monkeypatched to capture the body.
"""
import json
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import openrouter_client as orc  # noqa: E402

ZDR_SET = {"anthropic/claude-sonnet-5.5", "openai/gpt-5.5",
           "anthropic/claude-haiku-5.5"}


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _capture(monkeypatch, used_model="anthropic/claude-sonnet-5.5"):
    """Patch urlopen to record the request and return a canned ZDR response."""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = json.loads(req.data.decode())
        return _Resp({
            "model": used_model,
            "usage": {"cost": 0.0, "prompt_tokens": 1, "completion_tokens": 1},
            "choices": [{"message": {"content": "ok"}}],
        })

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return seen


def _client():
    return orc.OpenRouterClient(api_key="sk-test-key", zdr_ids=set(ZDR_SET))


def test_confidential_request_sends_zdr_and_deny(monkeypatch):
    seen = _capture(monkeypatch)
    out = _client().complete("acquisitions_brain", [{"role": "user", "content": "hi"}])
    assert out == "ok"
    prov = seen["body"]["provider"]
    assert prov["zdr"] is True
    assert prov["data_collection"] == "deny"
    # require_parameters was dropped (546c8a6): combined with zdr +
    # data_collection=deny it 404s the ZDR-attested endpoint. Privacy is
    # enforced by zdr + data_collection=deny + the post-response ZDR re-check,
    # so the key must NOT be sent.
    assert "require_parameters" not in prov
    # Only ZDR-eligible models are offered.
    assert set(seen["body"]["models"]) <= ZDR_SET


def test_confidential_fails_closed_with_no_zdr_endpoint(monkeypatch):
    seen = _capture(monkeypatch)
    client = orc.OpenRouterClient(api_key="sk-test-key", zdr_ids=set())
    with pytest.raises(orc.AIUnavailable):
        client.complete("qa_note", [{"role": "user", "content": "hi"}])
    # Nothing was sent: never relaxed off ZDR.
    assert seen == {}


def test_confidential_postcheck_rejects_non_zdr_routing(monkeypatch):
    # OpenRouter claims it answered on a model outside the ZDR set.
    _capture(monkeypatch, used_model="some/non-zdr-model")
    with pytest.raises(orc.AIUnavailable):
        _client().complete("acquisitions_brain", [{"role": "user", "content": "hi"}])


def test_sanitized_task_still_denies_data_collection(monkeypatch):
    seen = _capture(monkeypatch, used_model="anthropic/claude-haiku-5.5")
    out = _client().complete("classify", [{"role": "user", "content": "x"}])
    assert out == "ok"
    prov = seen["body"]["provider"]
    assert prov["data_collection"] == "deny"
    # Sanitized tier does not force zdr, but must never train.
    assert "zdr" not in prov or prov.get("zdr") is True


def test_unknown_task_fails_closed_sends_nothing(monkeypatch):
    # An unmapped task raises before any request -- it never silently sends
    # seller data to an unscoped model.
    seen = _capture(monkeypatch)
    with pytest.raises(ValueError):
        _client().complete("totally_unknown_task", [{"role": "user", "content": "x"}])
    assert seen == {}


def test_key_only_in_auth_header_never_in_body(monkeypatch):
    seen = _capture(monkeypatch)
    _client().complete("acquisitions_brain", [{"role": "user", "content": "hi"}])
    assert seen["headers"]["authorization"] == "Bearer sk-test-key"
    assert "sk-test-key" not in json.dumps(seen["body"])
