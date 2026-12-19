"""Tests for the OpenRouter balance monitor (CEO-1219-ORCONFIG).

Pins the $15 / $10 / $5 alert thresholds, proves each fires exactly once, that
a threshold re-arms only after the balance climbs back over it + the hysteresis
margin (a top-up re-arms the alert), and that the job is read-only and posts
nothing on a dry run. Pure-logic tests on evaluate() plus one job test with a
fake client; no network, no secret, no real OpenRouter call.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import balance_monitor as bm  # noqa: E402
from openrouter_client import BALANCE_THRESHOLDS_USD  # noqa: E402


def _crossed(remaining, fired=None):
    newly, fired_after = bm.evaluate(remaining, fired or set())
    return newly, fired_after


def test_ceo_thresholds_baked_in():
    assert BALANCE_THRESHOLDS_USD == (15.0, 10.0, 5.0)


def test_no_alert_well_above_top_threshold():
    assert _crossed(42.0)[0] == []


def test_first_dip_below_15_fires_only_15():
    newly, fired = _crossed(14.0)
    assert newly == [15.0]
    assert fired == {15.0}


def test_crossing_two_thresholds_at_once_fires_both_high_first():
    # A sharp drop past both 15 and 10 in one run reports both, highest first.
    newly, fired = _crossed(9.5)
    assert newly == [15.0, 10.0]
    assert fired == {15.0, 10.0}


def test_already_fired_threshold_does_not_refire():
    # Balance still under 15 but 15 already fired and has not re-armed.
    newly, fired = _crossed(14.5, fired={15.0})
    assert newly == []
    assert fired == {15.0}


def test_five_is_the_lowest_threshold_for_rahaf_warning():
    # The job adds the plain Rahaf-facing warning only at the lowest threshold.
    assert min(BALANCE_THRESHOLDS_USD) == 5.0
    newly, _ = _crossed(4.0, fired={15.0, 10.0})
    assert newly == [5.0]


def test_rearm_requires_climbing_past_margin():
    # Just back over 15 (within hysteresis) does NOT re-arm.
    _, fired = _crossed(15.0 + bm._REARM_MARGIN_USD - 0.5, fired={15.0})
    assert fired == {15.0}
    # Clearly over 15 + margin (a top-up) re-arms it.
    _, fired2 = _crossed(15.0 + bm._REARM_MARGIN_USD + 0.5, fired={15.0})
    assert fired2 == set()


def test_topup_then_dip_fires_again():
    # Fire at 14, top up well above 15+margin (re-arm), dip again -> fires again.
    _, fired = _crossed(14.0)
    assert fired == {15.0}
    _, fired = _crossed(30.0, fired=fired)
    assert fired == set()
    newly, fired = _crossed(14.0, fired=fired)
    assert newly == [15.0]


class _FakeClient:
    def __init__(self, remaining):
        self._r = remaining

    def fetch_balance(self):
        return {"remaining_usd": self._r, "total_usd": self._r + 1.0,
                "usage_usd": 1.0}


def test_job_is_dry_by_default_and_posts_nothing(tmp_path, monkeypatch):
    posts = []
    monkeypatch.setattr(bm, "_STATE_FILE", tmp_path / "bal.json")
    monkeypatch.setattr(bm, "_chat_post", lambda text: posts.append(text))
    out = bm.balance_monitor_job("t1", orc=_FakeClient(4.0))  # dry_run defaults True
    assert out["ok"] is True
    assert out["crossed"] == [15.0, 10.0, 5.0]
    assert posts == []  # dry run must not ping the Space


def test_job_live_posts_each_threshold_plus_rahaf_warning(tmp_path, monkeypatch):
    posts = []
    monkeypatch.setattr(bm, "_STATE_FILE", tmp_path / "bal.json")
    monkeypatch.setattr(bm, "_chat_post", lambda text: posts.append(text))
    out = bm.balance_monitor_job("t2", dry_run=False, orc=_FakeClient(4.0))
    assert out["crossed"] == [15.0, 10.0, 5.0]
    # 3 threshold alerts + 1 Rahaf warning at the $5 line.
    assert len(posts) == 4
    assert bm.RAHAF_WARNING in posts


def test_job_persists_fired_and_does_not_refire(tmp_path, monkeypatch):
    posts = []
    monkeypatch.setattr(bm, "_STATE_FILE", tmp_path / "bal.json")
    monkeypatch.setattr(bm, "_chat_post", lambda text: posts.append(text))
    bm.balance_monitor_job("r1", dry_run=False, orc=_FakeClient(4.0))
    posts.clear()
    # Second run, still low, nothing re-fires.
    out = bm.balance_monitor_job("r2", dry_run=False, orc=_FakeClient(4.0))
    assert out["crossed"] == []
    assert posts == []


def test_job_survives_unavailable_balance(tmp_path, monkeypatch):
    class _Boom:
        def fetch_balance(self):
            raise RuntimeError("network")

    monkeypatch.setattr(bm, "_STATE_FILE", tmp_path / "bal.json")
    out = bm.balance_monitor_job("e1", dry_run=False, orc=_Boom())
    assert out["ok"] is False
    assert out["error"] == "RuntimeError"
