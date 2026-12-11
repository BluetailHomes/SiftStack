"""Public-log privacy filter for GitHub Actions (69, 2026-12-10).

The repo is public, so every workflow log is public too. Each workflow sets
PYTHONPATH=.github/log_privacy, which makes Python load this file at start-up. Under
GitHub Actions it wraps stdout/stderr so a line never reaches the log with:
  - a phone number   -> "...1234"   (last 4 digits, the house rule)
  - an email address -> "<email>"
  - a street address -> "<street>", plus the "| First name |" field our reports put after it
Slack/Chat messages and files are NOT touched (they are private); only the console log is.
Outside GitHub Actions (local runs, tests) it does nothing unless LOG_PRIVACY=1.
"""
import os
import re
import sys

_SUFFIX = (r"St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|Blvd|Boulevard|Ter|Terr|Terrace|Pl|Place|"
           r"Way|Cir|Circle|Pkwy|Parkway|Hwy|Highway|Trl|Trail|Sq|Square|Loop|Pt|Point|Run|Row|Path|Pike|Plz|Plaza|"
           r"Xing|Crossing|Cv|Cove|Holw|Hollow|Hts|Heights|Rdg|Ridge|Mnr|Manor|Aly|Alley")
STREET = re.compile(r"(?<![\d:.])\b\d{1,6}\s+(?!(?:AM|PM)\b)(?:[NSEW]\.?\s+|North\s+|South\s+|East\s+|West\s+)?"
                    r"(?:(?:\d+(?:st|nd|rd|th)|[A-Za-z][A-Za-z'.-]*)\s+){0,4}(?:" + _SUFFIX + r")\b\.?"
                    r"(?:\s+(?:[NSEW]|NE|NW|SE|SW))?(?:\s*(?:#|Apt\.?|Unit)\s*[A-Za-z0-9-]+)?"
                    r"(?:\s*\|\s*(?!\(no)[A-Za-z][A-Za-z' .-]{0,30}?(?=\s*\|))?", re.I)
PHONE = re.compile(r"(?<![\w.:/-])(?:\+?1[\s.-]?)?\(?[2-9]\d\d\)?[\s.-]?[2-9]\d\d[\s.-]?(\d{4})(?![\w-])")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _street(m):
    return "<street> | <name>" if "|" in m.group(0) else "<street>"


def redact(text: str) -> str:
    text = EMAIL.sub("<email>", text)
    text = PHONE.sub(lambda m: "..." + m.group(1), text)
    return STREET.sub(_street, text)


class _Redacting:
    def __init__(self, stream):
        self._s = stream

    def write(self, text):
        return self._s.write(redact(text) if isinstance(text, str) else text)

    def writelines(self, lines):
        for ln in lines:
            self.write(ln)

    def __getattr__(self, name):          # flush, reconfigure, buffer, encoding, isatty, fileno ...
        return getattr(self._s, name)


def install():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name)
        if s is not None and not isinstance(s, _Redacting):
            setattr(sys, name, _Redacting(s))


if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("LOG_PRIVACY") == "1":
    install()
