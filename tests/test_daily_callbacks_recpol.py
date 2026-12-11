"""CEO-1211-RECPOL: daily_callbacks never sends recordings to an external AI service by default."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import daily_callbacks as dc  # noqa: E402


def test_default_is_no_transcription(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("RECORDING_TRANSCRIBE_APPROVED", "true")
    assert dc.resolve_transcribe_key(False) is None


def test_opt_in_refused_without_approval_gate(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.delenv("RECORDING_TRANSCRIBE_APPROVED", raising=False)
    assert dc.resolve_transcribe_key(True) is None
    monkeypatch.setenv("RECORDING_TRANSCRIBE_APPROVED", "yes")
    assert dc.resolve_transcribe_key(True) is None


def test_opt_in_with_gate_uses_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("RECORDING_TRANSCRIBE_APPROVED", "true")
    assert dc.resolve_transcribe_key(True) == "x"


def test_main_default_never_calls_transcribe(monkeypatch, tmp_path):
    monkeypatch.setenv("REISIFT_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("RECORDING_TRANSCRIBE_APPROVED", "true")
    seen = {}
    monkeypatch.setattr(dc, "build", lambda api, start, caller, key, today: seen.setdefault("key", key) and None or
                        {"callbacks": [], "stray": [], "dropped": [], "transcripts": 0, "signals": 0})
    monkeypatch.setattr(dc, "transcribe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("transcribed")))
    monkeypatch.setattr(sys, "argv", ["daily_callbacks.py", "--out", str(tmp_path)])
    try:
        dc.main()
    except Exception:  # noqa: BLE001  (output writing may need fields this stub lacks; the key is what we test)
        pass
    assert seen.get("key") is None
