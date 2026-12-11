"""Public-log filter (.github/log_privacy/sitecustomize.py). Fictional values only."""
import importlib.util
import io
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("log_privacy", ROOT / ".github" / "log_privacy" / "sitecustomize.py")
lp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lp)


def test_pm_texts_plan_line_loses_street_name_and_full_phone():
    line = "  0100 -> ...0101 (Dial First) | 12 Example Ave | Dale | day 2 | vm 10:15 32s"
    out = lp.redact(line)
    assert "Example" not in out and "Dale" not in out
    assert out == "  0100 -> ...0101 (Dial First) | <street> | <name> | day 2 | vm 10:15 32s"


def test_phones_keep_last_four_emails_hidden():
    out = lp.redact("call (816) 555-0142 or 816.555.0143 or 18165550144, mail a.b@example.com")
    assert out == "call ...0142 or ...0143 or ...0144, mail <email>"


def test_streets_with_directions_and_units():
    assert lp.redact("at 2370 S Bramble Rd Apt 4, KC") == "at <street>, KC"
    assert lp.redact("START 31 Example Ter | Nora | 0100 | primary ...0101") == "START <street> | <name> | 0100 | primary ...0101"
    assert lp.redact("HOLD  12 Example Ave | (no name) | why") == "HOLD  <street> | (no name) | why"


def test_leaves_ordinary_log_lines_alone():
    for s in ["run 48666538058 ok", "9:50 AM CT", "2026-12-10T22:50:58Z", "uuid 0206ce0e-4362-4b3c-b123-4561480bc7cc",
              "checked: 14 owners, 3 records", "Spent: ~$1.20", "https://github.com/x/y/actions/runs/48662992939"]:
        assert lp.redact(s) == s, s


def test_wrapper_passes_attributes_through():
    w = lp._Redacting(io.StringIO())
    w.write("x 816-555-0142\n"); w.flush()
    assert w.getvalue() == "x ...0142\n"


def test_active_in_actions_via_pythonpath():
    env = {**os.environ, "PYTHONPATH": str(ROOT / ".github" / "log_privacy"), "GITHUB_ACTIONS": "true"}
    code = "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('to 816-555-0142 at 12 Example Ave | Dale | day 1')"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout
    assert out.strip() == "to ...0142 at <street> | <name> | day 1"


def test_inactive_locally():
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_ACTIONS", "LOG_PRIVACY")}
    env["PYTHONPATH"] = str(ROOT / ".github" / "log_privacy")
    out = subprocess.run([sys.executable, "-c", "print('816-555-0142')"], env=env, capture_output=True, text=True).stdout
    assert out.strip() == "816-555-0142"
