"""Offline tests for the Google Chat add-on HTTP auth + payload + reply wrapper
(CEO-1219-SATSETUP, add-on model verified against Google docs 2026-12-19).

Covers:
  * _chat_auth_decision gate logic (verify-off shared secret; verify-on JWT).
  * _addon_sa_email derivation.
  * _verify_google_jwt strict checks (aud via verify_oauth2_token, email ==
    add-on SA, email_verified, iss) with google-auth faked in sys.modules.
  * /chat end-to-end: add-on messagePayload reply is wrapped in
    hostAppDataAction.chatDataAction.createMessageAction.message; the classic
    fallback stays a plain {"text": ...}.
"""
import sys
import types
from pathlib import Path

import pytest

_OPS = Path(__file__).resolve().parents[1] / "ops_server"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

app_mod = pytest.importorskip("app")  # needs flask; skipped if absent


# ---------------------------------------------------------------- gate logic
def test_shared_secret_gate_when_verify_off():
    d = app_mod._chat_auth_decision(
        verify_flag=False, auth_header="", x_chat_secret="s3cret",
        shared_secret="s3cret", endpoint_url="", project_number="",
        jwt_verifier=lambda *a: pytest.fail("JWT path must not run when off"))
    assert d is True


def test_shared_secret_mismatch_denied():
    assert app_mod._chat_auth_decision(
        verify_flag=False, auth_header="", x_chat_secret="wrong",
        shared_secret="s3cret", endpoint_url="", project_number="",
        jwt_verifier=lambda *a: True) is False


def test_empty_shared_secret_never_open():
    assert app_mod._chat_auth_decision(
        verify_flag=False, auth_header="", x_chat_secret="",
        shared_secret="", endpoint_url="", project_number="",
        jwt_verifier=lambda *a: True) is False


def test_verify_on_rejects_shared_secret_and_calls_jwt():
    seen = {}

    def fake_verifier(auth_header, endpoint_url, allowed_email):
        seen["endpoint_url"] = endpoint_url
        seen["allowed_email"] = allowed_email
        return True

    # A shared secret present must NOT let the caller in under verify-on.
    d = app_mod._chat_auth_decision(
        verify_flag=True, auth_header="Bearer tok", x_chat_secret="s3cret",
        shared_secret="s3cret", endpoint_url="https://bluetail-ops.fly.dev/chat",
        project_number="1070069419923", jwt_verifier=fake_verifier)
    assert d is True
    assert seen["endpoint_url"] == "https://bluetail-ops.fly.dev/chat"
    assert seen["allowed_email"] == (
        "service-1070069419923@gcp-sa-gsuiteaddons.iam.gserviceaccount.com")


def test_verify_on_needs_endpoint_and_project():
    assert app_mod._chat_auth_decision(
        verify_flag=True, auth_header="Bearer tok", x_chat_secret="",
        shared_secret="", endpoint_url="", project_number="1070069419923",
        jwt_verifier=lambda *a: True) is False
    assert app_mod._chat_auth_decision(
        verify_flag=True, auth_header="Bearer tok", x_chat_secret="",
        shared_secret="", endpoint_url="https://x/chat", project_number="",
        jwt_verifier=lambda *a: True) is False


def test_addon_sa_email():
    assert app_mod._addon_sa_email("1070069419923") == (
        "service-1070069419923@gcp-sa-gsuiteaddons.iam.gserviceaccount.com")


# ----------------------------------------------------- _verify_google_jwt
_URL = "https://bluetail-ops.fly.dev/chat"
_SA = "service-1070069419923@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"


def _install_fake_google(monkeypatch, *, info=None, raises=None):
    """Fake google.oauth2.id_token + google.auth.transport.requests so the lazy
    import inside _verify_google_jwt resolves offline."""
    captured = {}

    def verify_oauth2_token(token, request_obj, audience=None):
        captured["token"] = token
        captured["audience"] = audience
        if raises is not None:
            raise raises
        return info

    idt = types.ModuleType("google.oauth2.id_token")
    idt.verify_oauth2_token = verify_oauth2_token
    oauth2 = types.ModuleType("google.oauth2")
    oauth2.id_token = idt
    transport = types.ModuleType("google.auth.transport")
    req = types.ModuleType("google.auth.transport.requests")
    req.Request = lambda: object()
    transport.requests = req
    gauth = types.ModuleType("google.auth")
    gauth.transport = transport
    google = types.ModuleType("google")
    google.oauth2 = oauth2
    google.auth = gauth
    for name, mod in {
        "google": google, "google.auth": gauth,
        "google.auth.transport": transport,
        "google.auth.transport.requests": req,
        "google.oauth2": oauth2, "google.oauth2.id_token": idt,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return captured


def test_jwt_valid(monkeypatch):
    cap = _install_fake_google(monkeypatch, info={
        "iss": "https://accounts.google.com", "email": _SA,
        "email_verified": True, "aud": _URL})
    assert app_mod._verify_google_jwt("Bearer abc.def.ghi", _URL, _SA) is True
    assert cap["audience"] == _URL           # aud passed as the endpoint URL
    assert cap["token"] == "abc.def.ghi"     # bearer stripped


def test_jwt_no_bearer_prefix(monkeypatch):
    _install_fake_google(monkeypatch, info={"email": _SA})
    assert app_mod._verify_google_jwt("abc.def", _URL, _SA) is False


def test_jwt_bad_signature_or_aud_fails_closed(monkeypatch):
    _install_fake_google(monkeypatch, raises=ValueError("bad audience"))
    assert app_mod._verify_google_jwt("Bearer t", _URL, _SA) is False


def test_jwt_wrong_email_denied(monkeypatch):
    _install_fake_google(monkeypatch, info={
        "iss": "https://accounts.google.com",
        "email": "attacker@evil.example", "email_verified": True, "aud": _URL})
    assert app_mod._verify_google_jwt("Bearer t", _URL, _SA) is False


def test_jwt_email_unverified_denied(monkeypatch):
    _install_fake_google(monkeypatch, info={
        "iss": "https://accounts.google.com", "email": _SA,
        "email_verified": False, "aud": _URL})
    assert app_mod._verify_google_jwt("Bearer t", _URL, _SA) is False


def test_jwt_bad_issuer_denied(monkeypatch):
    _install_fake_google(monkeypatch, info={
        "iss": "https://accounts.evil.example", "email": _SA,
        "email_verified": True, "aud": _URL})
    assert app_mod._verify_google_jwt("Bearer t", _URL, _SA) is False


def test_jwt_lib_missing_fails_closed(monkeypatch):
    # Force the lazy import to fail (dependency absent) -> fail closed.
    for name in ("google.oauth2.id_token", "google.auth.transport.requests"):
        monkeypatch.setitem(sys.modules, name, None)
    assert app_mod._verify_google_jwt("Bearer t", _URL, _SA) is False


# ----------------------------------------------------- /chat end-to-end
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("CHAT_VERIFY", "0")
    monkeypatch.setenv("CHAT_SHARED_SECRET", "test-secret")
    monkeypatch.setattr(app_mod, "brain", lambda: "BRAIN TEXT")

    class _Orc:
        def complete(self, *a, **k):
            return "FACT: here is the answer."

    monkeypatch.setattr(app_mod, "_orc", lambda: _Orc())
    app_mod.app.testing = True
    return app_mod.app.test_client()


_HDR = {"X-Chat-Secret": "test-secret"}


def test_chat_addon_message_reply_is_wrapped(client):
    body = {"chat": {"messagePayload": {"message": {
        "text": "what should I offer?",
        "sender": {"displayName": "Rahaf"}}}}}
    r = client.post("/chat", json=body, headers=_HDR)
    assert r.status_code == 200
    data = r.get_json()
    # Add-on config requires the full wrapper; a bare {"text"} would show nothing.
    msg = data["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]
    assert msg["text"] == "FACT: here is the answer."
    assert "text" not in data  # not a bare classic reply


def test_chat_addon_added_to_space_welcome_wrapped(client):
    body = {"chat": {"addedToSpacePayload": {"space": {"name": "spaces/x"}}}}
    r = client.post("/chat", json=body, headers=_HDR)
    data = r.get_json()
    msg = data["hostAppDataAction"]["chatDataAction"]["createMessageAction"]["message"]
    assert "Acquisitions Teammate" in msg["text"]


def test_chat_classic_fallback_plain_text(client):
    body = {"type": "MESSAGE", "message": {
        "text": "hi", "sender": {"displayName": "Rahaf"}}}
    r = client.post("/chat", json=body, headers=_HDR)
    data = r.get_json()
    assert data["text"] == "FACT: here is the answer."
    assert "hostAppDataAction" not in data


def test_chat_unauthorized_without_secret(client):
    r = client.post("/chat", json={"chat": {"messagePayload": {"message": {}}}})
    assert r.status_code == 401


# ----------------------------------------------------- no-brain fail-closed
def test_chat_no_brain_fails_closed_and_alerts_once(monkeypatch):
    """With no brain, /chat must return the AI_UNAVAILABLE_MSG (never a model
    answer) and fire exactly one Acquisitions-Space alert per process."""
    monkeypatch.setenv("CHAT_VERIFY", "0")
    monkeypatch.setenv("CHAT_SHARED_SECRET", "test-secret")
    monkeypatch.setattr(app_mod, "brain", lambda: "")  # no brain loaded
    monkeypatch.setattr(app_mod, "_BRAIN_ALERT_SENT", False, raising=False)

    def _orc_must_not_run():
        pytest.fail("the model must not be called when the brain is missing")

    monkeypatch.setattr(app_mod, "_orc", _orc_must_not_run)

    alerts = []
    monkeypatch.setattr(app_mod, "_acq_alert", lambda t: alerts.append(t))

    app_mod.app.testing = True
    c = app_mod.app.test_client()
    body = {"chat": {"messagePayload": {"message": {
        "text": "what should I offer?", "sender": {"displayName": "Rahaf"}}}}}

    r1 = c.post("/chat", json=body, headers=_HDR)
    msg1 = r1.get_json()["hostAppDataAction"]["chatDataAction"][
        "createMessageAction"]["message"]["text"]
    assert msg1 == app_mod.AI_UNAVAILABLE_MSG
    r2 = c.post("/chat", json=body, headers=_HDR)  # second request
    assert r2.status_code == 200
    assert len(alerts) == 1  # alert fires once per process, not per request
    assert "NO brain" in alerts[0]


def test_brain_sha256_matches_and_empty(monkeypatch):
    import hashlib
    monkeypatch.setattr(app_mod, "brain", lambda: "hello brain")
    assert app_mod.brain_sha256() == hashlib.sha256(
        b"hello brain").hexdigest()[:12]
    monkeypatch.setattr(app_mod, "brain", lambda: "")
    assert app_mod.brain_sha256() == ""


def test_health_reports_brain_sha256(monkeypatch):
    monkeypatch.setattr(app_mod, "brain", lambda: "hello brain")
    app_mod.app.testing = True
    c = app_mod.app.test_client()
    data = c.get("/health").get_json()
    assert data["brain_loaded"] is True
    assert data["brain_sha256"] == app_mod.brain_sha256()
    assert len(data["brain_sha256"]) == 12


def test_brain_b64_env_loads_and_is_crlf_stable(monkeypatch):
    """OPS_BRAIN_B64 delivery (Fly secret) decodes to brain text; the sha256
    is identical whether the source bytes were LF or CRLF, so /health can
    confirm the deployed brain matches 75's final file regardless of newlines."""
    import base64 as _b64
    import hashlib
    text = "line one\nline two\n"
    app_mod._BRAIN_CACHE.clear()
    monkeypatch.delenv("OPS_BRAIN_PATH", raising=False)
    monkeypatch.setenv("OPS_BRAIN_B64", _b64.b64encode(text.encode()).decode())
    assert app_mod.brain() == text
    expected = hashlib.sha256(text.encode()).hexdigest()[:12]
    assert app_mod.brain_sha256() == expected
    # CRLF source bytes -> same normalized text and sha (universal-newline parity)
    app_mod._BRAIN_CACHE.clear()
    crlf = text.replace("\n", "\r\n").encode()
    monkeypatch.setenv("OPS_BRAIN_B64", _b64.b64encode(crlf).decode())
    assert app_mod.brain() == text
    assert app_mod.brain_sha256() == expected
    # bad base64 fails closed (empty brain), never raises
    app_mod._BRAIN_CACHE.clear()
    monkeypatch.setenv("OPS_BRAIN_B64", "not-valid-base64!!!")
    assert app_mod.brain() == ""
    assert app_mod.brain_sha256() == ""
    app_mod._BRAIN_CACHE.clear()
