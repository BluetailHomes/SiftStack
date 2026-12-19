"""Offline unit tests for the Fly cost monitor (CEO-1219-FLYCOST).

Pure math + drift detection; no network (the Fly API read is not exercised
here). Confirms the approved single-machine config stays well under the $50
budget and that config drift is detected and banded.
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_OPS = Path(__file__).resolve().parents[1] / "ops_server"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

cm = pytest.importorskip("cost_monitor")


def _machine(mid, cpu_kind="shared", cpus=1, memory_mb=512, state="started", region="den"):
    return {"id": mid, "state": state, "region": region,
            "config": {"guest": {"cpu_kind": cpu_kind, "cpus": cpus, "memory_mb": memory_mb}}}


def test_approved_machine_well_under_budget():
    approved = cm._machine_month_cost("shared", 1, 512)
    assert approved == pytest.approx(3.19, abs=0.01)
    assert approved <= cm.BUDGET_USD


def test_worst_case_bound_one_approved_machine_under_50():
    # One approved machine 24/7 is the ceiling; must be <= $50.
    assert cm._machine_month_cost("shared", 1, 512) <= 50.0


def test_assess_no_drift_single_approved_machine(monkeypatch):
    monkeypatch.setattr(cm, "_fly_get", lambda path: [_machine("aaaaaaaa11")])
    a = cm.assess(now=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    assert a["machine_count"] == 1
    assert a["drift"] == []
    assert a["within_budget"] is True
    assert a["alert_band"] is None
    assert a["worst_case_month_usd"] <= a["budget_usd"]


def test_assess_detects_extra_machine(monkeypatch):
    monkeypatch.setattr(cm, "_fly_get",
                        lambda path: [_machine("aaaaaaaa11"), _machine("bbbbbbbb22")])
    a = cm.assess(now=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    assert a["machine_count"] == 2
    assert any("2 machines" in d for d in a["drift"])
    assert a["alert_band"] == "DRIFT"


def test_assess_detects_oversized_machine(monkeypatch):
    monkeypatch.setattr(cm, "_fly_get",
                        lambda path: [_machine("bbbbbbbb22", cpu_kind="performance",
                                                cpus=2, memory_mb=2048)])
    a = cm.assess(now=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    assert a["drift"]  # cpu_kind, cpus and memory all over the approved config
    assert a["alert_band"] == "DRIFT"


def test_month_fraction_bounds():
    jan1 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    assert cm._frac_of_month_elapsed(jan1) == pytest.approx(0.0, abs=1e-6)
    midmonth = datetime(2026, 1, 16, 1, 0, tzinfo=timezone.utc)  # ~15.04 days
    f = cm._frac_of_month_elapsed(midmonth)
    assert 0.4 < f < 0.6


def test_missing_token_raises(monkeypatch):
    monkeypatch.delenv("FLY_API_TOKEN", raising=False)
    with pytest.raises(cm.CostMonitorError):
        cm._fly_get("/v1/apps/bluetail-ops/machines")


def test_job_handles_unavailable_fly(monkeypatch):
    def boom(path):
        raise cm.CostMonitorError("FLY_API_TOKEN missing")
    monkeypatch.setattr(cm, "_fly_get", boom)
    out = cm.cost_monitor_job(run_id="testrun00000", dry_run=True)
    assert out["ok"] is False
    assert "missing" in out["error"]
