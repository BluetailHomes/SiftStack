"""Tests for the OpenRouter key-expiry/rotation monitor (CEO-1219-ORCONFIG).

Pins Kaycie's dates (expiry 2027-06-17, rotate-by 2027-06-01) and the 14/3-day
reminder cadence, and proves each stage fires exactly once. Pure-logic tests on
evaluate(); no network, no secret, no filesystem.
"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops_server"))

import key_expiry_monitor as kem  # noqa: E402

EXPIRY = date(2027, 6, 17)
ROTATE = date(2027, 6, 1)


def _stages(today, fired=None):
    alerts, fired_after = kem.evaluate(today, ROTATE, EXPIRY, fired or set())
    return [a["stage"] for a in alerts], fired_after


def test_ceo_default_dates_baked_in():
    assert kem._DEFAULT_EXPIRY == "2027-06-17"
    assert kem._DEFAULT_ROTATE_BY == "2027-06-01"
    assert kem._REMINDER_DAYS == (14, 3)


def test_no_alert_well_before_window():
    assert _stages(date(2027, 5, 10))[0] == []


def test_t_minus_14_fires():
    assert _stages(date(2027, 5, 18))[0] == ["t_minus_14"]  # exactly 14d before


def test_t_minus_3_fires_and_is_high_severity():
    alerts, _ = kem.evaluate(date(2027, 5, 29), ROTATE, EXPIRY, set())
    assert [a["stage"] for a in alerts] == ["t_minus_3"]
    assert alerts[0]["severity"] == "high"


def test_rotate_overdue_before_hard_expiry():
    assert _stages(date(2027, 6, 2))[0] == ["rotate_overdue"]


def test_expired_after_hard_expiry():
    alerts, _ = kem.evaluate(date(2027, 6, 18), ROTATE, EXPIRY, set())
    assert [a["stage"] for a in alerts] == ["expired"]
    assert alerts[0]["severity"] == "critical"


def test_each_stage_fires_once_only():
    fired = set()
    s1, fired = _stages(date(2027, 5, 18), fired)   # t-14
    s2, fired = _stages(date(2027, 5, 19), fired)   # next day, still inside t-14
    assert s1 == ["t_minus_14"]
    assert s2 == []  # does not re-fire


def test_rotation_renames_stage_keys_so_new_cycle_rearms():
    # After a rotation the dates change; fresh namespace => stage can fire again.
    fired = set()
    _, fired = _stages(date(2027, 5, 18), fired)  # arms t-14 for the old cycle
    new_rotate, new_expiry = date(2027, 11, 30), date(2027, 12, 16)
    alerts, _ = kem.evaluate(date(2027, 11, 17), new_rotate, new_expiry, fired)
    assert [a["stage"] for a in alerts] == ["t_minus_14"]
