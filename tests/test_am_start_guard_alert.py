"""am-start's "no full protection check today" alert never blocks or breaks the start (GUARDFIRST, 2026-12-16)."""
import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import pm_text_sender as pts  # noqa: E402


class Reached(Exception):
    pass


@pytest.mark.parametrize("state,alerts", [
    ({"full": {"day": "2026-12-17", "result": "complete"}}, 0), ({"full": {"day": "2026-12-17", "result": ""}}, 1),
    ({"full": {"day": "2026-12-16", "result": "complete"}}, 1), ({"full": None}, 1), ([], 1), (None, 1), ("{bad", 1)])
def test_alert_then_the_start_goes_on(monkeypatch, tmp_path, state, alerts):
    p, posted = tmp_path / "g.json", []
    if state is not None:
        p.write_text(state if isinstance(state, str) else json.dumps(state))
    monkeypatch.setattr(pts, "ct_now", lambda: dt.datetime(2026, 12, 17, 9, 50)); monkeypatch.setattr(pts, "_slack", lambda m: posted.append(m))
    def reached(d): raise Reached
    monkeypatch.setattr(pts, "gap_pattern", reached)   # the next step of the start
    a = argparse.Namespace(send=True, force=False, only_between="09:40-12:00", batch_date=None, guard_state=str(p), slack=True, ready_file="x")
    with pytest.raises(Reached):
        pts.run_am_start(a)
    assert len(posted) == alerts


def test_morning_start_modules_load_without_requests():
    """pm-text-sender.yml's am-start job installs no packages."""
    code = ("import sys; sys.modules['requests'] = None; sys.path.insert(0, r'%s'); "
            "import pm_text_sender, workflow_run_guard, drip_swap, line_registry" % SRC)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
