"""TEMPORARY (delete before merge): runs the morning-start code with every write blocked. Prints counts only."""
import argparse
import contextlib
import io
import logging
import os
import sys
import tempfile
import time
import traceback
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import drip_swap  # noqa: E402,F401  (the modules the real morning start loads)
import line_registry  # noqa: E402,F401
import pm_text_sender as pts  # noqa: E402
import workflow_run_guard  # noqa: E402,F401

PACE, MAX_ROWS = 3.0, 5   # seconds per DataSift call; records read per search


def refuse(*_a, **_k):
    raise SystemExit("BLOCKED: this check must never write or post")


class NextStep(Exception):
    """The start went on past the alert; stop there."""


def args(send, guard_state):
    return argparse.Namespace(send=send, force=False, slack=False, only_between=None, ready_file="none.json",
                              batch_date=None, guard_state=guard_state, ignore_line_room=False)


def alert():
    """The alert code only runs in a real start, so it is run here up to the next line. No key, no network."""
    assert not os.environ.get("REISIFT_API_KEY"), "this step must not have the key"
    assert "AM_START_LIVE" not in os.environ, "this is a self-check, not a live start"
    posted = []
    def stop(_day):
        raise NextStep
    pts.urllib.request.urlopen = refuse
    pts.Sift = refuse
    pts._slack = posted.append
    pts.is_send_day = lambda _d: True
    pts.gap_pattern = stop
    try:
        pts.run_am_start(args(True, "no-such-file.json"))
    except NextStep:
        pass
    else:
        raise SystemExit("the start did not reach the step after the alert")
    assert len(posted) == 1 and "no full drip protection check" in posted[0]
    print("alert step OK: 1 alert prepared (not posted), and the start went on")


def plan():
    """The whole start without its send option, with reads capped and paced and every write refused."""
    call, n = pts.Sift.call, [0]
    def read_only(self, path, method="GET", body=None, override=None):
        if not (method == "GET" or (method == "POST" and override == "GET" and path == "/api/internal/property/")):
            refuse()
        n[0] += 1
        time.sleep(PACE)
        return call(self, path, method, body, override)
    pts.Sift.call = read_only
    pts.Sift.search = lambda self, must, limit=200: _few(self, must)
    pts._slack = refuse
    urlopen, api_host = pts.urllib.request.urlopen, urllib.parse.urlparse(pts.API).hostname
    def datasift_only(req, *a, **k):
        url = req if isinstance(req, str) else req.full_url
        if urllib.parse.urlparse(url).hostname != api_host:
            refuse()
        return urlopen(req, *a, **k)
    pts.urllib.request.urlopen = datasift_only
    assert "requests" not in sys.modules, "the launch code must not load requests"
    sys.modules["requests"] = None   # any later import fails instead of opening another way out
    logging.disable(logging.CRITICAL)   # public logs: only the two lines below may be printed
    pts.STATE_DIR = Path(tempfile.mkdtemp())
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = pts.run_am_start(args(False, None))
    except Exception as ex:  # noqa: BLE001 - the message could hold record details, so only where it broke
        tb = traceback.extract_tb(ex.__traceback__)[-1]
        raise SystemExit(f"FAILED: {type(ex).__name__} at {Path(tb.filename).name}:{tb.lineno}") from None
    text = out.getvalue()
    assert "DRY RUN" in text and "LIVE" not in text.splitlines()[0]
    print(f"plan step finished, rc {rc}: {n[0]} reads, 0 writes; would start {text.count('  START ')}, would hold {text.count('  HOLD ')}")


def guard():
    """The new drip guard as a dry run, twice (empty memory, then the memory the first pass saved), to time it. Counts and seconds only."""
    import requests
    import drip_exit_guard as g
    call, n = pts.Sift.call, [0]
    def read_only(self, path, method="GET", body=None, override=None):
        if not (method == "GET" or (method == "POST" and override == "GET" and path == "/api/internal/property/")):
            refuse()
        n[0] += 1
        return call(self, path, method, body, override)
    pts.Sift.call = read_only
    pts._slack = g._swap_primary = lambda *a, **k: False   # no alert, no phone swap
    requests.sessions.Session.request = refuse
    urlopen, api_host = pts.urllib.request.urlopen, urllib.parse.urlparse(pts.API).hostname
    def once(req, *a, **k):
        if urllib.parse.urlparse(req if isinstance(req, str) else req.full_url).hostname != api_host:
            refuse()
        try:
            return urlopen(req, *a, **k)
        except pts.urllib.error.HTTPError as e:
            if e.code == 429:
                raise SystemExit(f"STOPPED at the first 429, after {n[0]} reads") from None
            raise
    pts.urllib.request.urlopen = once
    assert not os.environ.get("DRIP_SWAP_LIVE") and not os.environ.get("SLACK_WEBHOOK_URL")
    logging.disable(logging.CRITICAL)
    state = str(Path(tempfile.mkdtemp()) / "guard.json")
    tags = [t for t in os.environ["DRIP_GUARD_TAGS"].split(",") if t]
    for label in ("empty memory", "saved memory"):
        n[0], t0 = 0, time.time()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                st = g.run(os.environ["REISIFT_API_KEY"], tags, True, state)
        except Exception as ex:  # noqa: BLE001
            tb = traceback.extract_tb(ex.__traceback__)[-1]
            raise SystemExit(f"FAILED: {type(ex).__name__} at {Path(tb.filename).name}:{tb.lineno}") from None
        print(f"guard, {label}: {time.time() - t0:.0f} s, {n[0]} reads, 0 writes |", {k: v for k, v in st.items() if isinstance(v, int)})


def _few(api, must):
    r = api.call("/api/internal/property/", "POST", {"limit": MAX_ROWS, "offset": 0, "query": {"must": must}}, override="GET")
    return (r.get("results") or [])[:MAX_ROWS]


{"alert": alert, "plan": plan, "guard": guard}[sys.argv[1]]()
