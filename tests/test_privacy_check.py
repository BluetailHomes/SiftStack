"""scripts/privacy_check.py: blocks real (known) values, passes fictional ones, never prints the value."""
import importlib.util
import json
import pathlib
import time

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "privacy_check", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "privacy_check.py")
pc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pc)


@pytest.fixture
def store(tmp_path, monkeypatch):
    known = [pc._h("phone", "8165550199"), pc._h("addr", "1234 sample"), pc._h("email", "seller@mail.test")]
    s = tmp_path / "privacy_hashes.json"
    s.write_text(json.dumps({"built": time.time(), "files": 1, "hashes": known}))
    monkeypatch.setattr(pc, "STORE", s)
    return s


def _diff(*lines):
    return "+++ b/docs/x.md\n@@ -0,0 +1,%d @@\n" % len(lines) + "\n".join("+" + l for l in lines) + "\n"


def test_blocks_known_phone_in_any_format(store, capsys):
    assert pc.check(_diff("call (816) 555-0199 today")) == 1
    assert pc.check(_diff("raw 8165550199")) == 1
    out = capsys.readouterr().out
    assert "0199" not in out and "docs/x.md:1" in out


def test_blocks_known_address_and_email(store, capsys):
    assert pc.check(_diff("owner at 1234 Sample St")) == 1
    assert pc.check(_diff("mail seller@mail.test")) == 1
    assert "Sample" not in capsys.readouterr().out


def test_passes_fictional_values_and_times(store):
    assert pc.check(_diff("fixture 8165550100 at 12 Example Ave", "start 9:50 AM CT", "team@bluetailhomes.com")) == 0


def test_removed_lines_are_ignored(store):
    assert pc.check("+++ b/a.py\n@@ -1 +1 @@\n-old 8165550199\n+new line\n") == 0


def test_no_store_skips(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "STORE", tmp_path / "missing.json")
    assert pc.check(_diff("8165550199")) == 0
