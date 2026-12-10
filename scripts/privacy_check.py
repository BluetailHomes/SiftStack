"""Local pre-commit privacy check: block staged lines that contain REAL seller data.

The repo is public. This compares every added line in a commit against our own seller data
(the gitignored output/ folder), stored only as SHA-256 hashes inside .git/ (never committed,
never plaintext). It blocks:
  - a phone number (any format, incl. 10 bare digits) that exists in our data;
  - an email that exists in our data (our own domains excepted);
  - a street address (number + street) that exists in our data;
and it never prints the value, only the file, line number and kind.

    python scripts/privacy_check.py --build     # (re)build .git/info/privacy_hashes.json from output/
    git diff --cached -U0 | python scripts/privacy_check.py   # what the pre-commit hook runs

Added 2026-12-10 (Kaycie approved F1). Our own business lines (the line maps in src/) are excluded
at build time. Fictional fixtures (555-01xx, "12 Example Ave"-style examples not in our data) pass.
"""
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
GIT_DIR = pathlib.Path(subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=ROOT,
                                      capture_output=True, text=True).stdout.strip() or ".git")
if not GIT_DIR.is_absolute():
    GIT_DIR = ROOT / GIT_DIR
STORE = GIT_DIR / "info" / "privacy_hashes.json"
MAX_AGE_DAYS = 7

PHONE = re.compile(r"(?<![\d.])(?:\+?1[\s.-]?)?\(?([2-9]\d\d)\)?[\s.-]?([2-9]\d\d)[\s.-]?(\d{4})(?![\d.])")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ADDR = re.compile(r"\b(\d{2,6})\s+((?:[NSEW]\.?\s+)?[A-Z][A-Za-z0-9]+(?:\s+[A-Z][A-Za-z0-9]+)*)\s+"
                  r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|Blvd|Ter|Terrace|Pl|Place|Way|Cir|Pkwy)\b", re.I)
OWN_DOMAINS = ("bluetailhomes.com", "bluetailrealestate.com")
# "9:50 AM CT" reads like "50 AM Ct"; a bare time word is never an address.
NOT_STREETS = {"am", "pm", "noon"}
OWN_LINE_FILES = ("src/pm_text_sender.py", "src/sms_auto_responder.py", "src/drip_exit_guard.py")


def _h(kind, value):
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def _addr_key(m):
    street = re.sub(r"\s+", " ", m.group(2)).lower()
    return None if street in NOT_STREETS else m.group(1) + " " + street


def build():
    own = set()
    for f in OWN_LINE_FILES:
        p = ROOT / f
        if p.exists():
            own.update("".join(m.groups()) for m in PHONE.finditer(p.read_text("utf-8", "replace")))
    hashes, n = set(), 0
    for p in (ROOT / "output").rglob("*"):
        if p.suffix.lower() not in (".csv", ".json", ".tsv", ".jsonl") or not p.is_file():
            continue
        if p.stat().st_size > 60_000_000:
            continue
        t = p.read_text("utf-8", "replace"); n += 1
        for m in PHONE.finditer(t):
            num = "".join(m.groups())
            if num not in own:
                hashes.add(_h("phone", num))
        for e in EMAIL.findall(t):
            if not e.lower().endswith(OWN_DOMAINS):
                hashes.add(_h("email", e.lower()))
        for m in ADDR.finditer(t):
            k = _addr_key(m)
            if k:
                hashes.add(_h("addr", k))
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps({"built": time.time(), "files": n, "hashes": sorted(hashes)}))
    print(f"privacy_check: built {len(hashes)} hashes from {n} local files -> {STORE}")


def check(diff_text):
    if not STORE.exists():
        print("privacy_check: no hash store yet; run  python scripts/privacy_check.py --build  (check skipped)")
        return 0
    data = json.loads(STORE.read_text())
    if time.time() - data.get("built", 0) > MAX_AGE_DAYS * 86400:
        print("privacy_check: hash store is over 7 days old; rebuild with --build (checking anyway)")
    known = set(data["hashes"])
    hits, path, lineno = [], "?", 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else raw[4:]
            continue
        if raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw); lineno = int(m.group(1)) - 1 if m else 0
            continue
        if not raw.startswith("+"):
            continue
        lineno += 1
        line = raw[1:]
        kinds = set()
        if any(_h("phone", "".join(m.groups())) in known for m in PHONE.finditer(line)):
            kinds.add("phone")
        if any(_h("email", e.lower()) in known for e in EMAIL.findall(line)):
            kinds.add("email")
        if any((k := _addr_key(m)) and _h("addr", k) in known for m in ADDR.finditer(line)):
            kinds.add("address")
        if kinds:
            hits.append(f"  {path}:{lineno}  real {', '.join(sorted(kinds))} (value not shown)")
    if hits:
        print("BLOCKED - real seller data in staged changes (matched against our own data, hashed):")
        print("\n".join(hits[:20]))
        print("Replace it with fictional values (555-01xx phones, made-up names/addresses) or keep it in a gitignored file.")
        return 1
    return 0


if __name__ == "__main__":
    if "--root" in sys.argv:  # build from another checkout's output/ (e.g. the main working copy)
        ROOT = pathlib.Path(sys.argv[sys.argv.index("--root") + 1]).resolve()
    if "--build" in sys.argv:
        build()
        sys.exit(0)
    sys.exit(check(sys.stdin.read()))
