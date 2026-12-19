"""Proactive Fly.io cost monitor (CEO-1219-FLYCOST).

Fly offers NO hard account spending cap, and its own spend alert can arrive
late. So the single-machine config in fly.toml (max_machines_running = 1,
shared-cpu-1x / 512 MB, one region, one volume) is the real cost ceiling, and
this job is the early-warning system that watches for drift away from it.

Once a day it:
  * reads the live machine list via the Fly Machines API (read-only),
  * estimates month-to-date and worst-case monthly cost against the $50 budget,
  * posts a line to the Chat Space (and structured logs for e8) at 50% / 80%,
  * flags drift: if it sees more than one machine, or a machine bigger than the
    approved size, it says so loudly. Actual scale-back is OPT-IN
    (FLY_AUTO_SCALE_BACK=1) and never on by default, because destroying a
    machine is a destructive action and 69 does not take those unprompted.

Stdlib only (urllib) to match the rest of the image. No secret is ever logged.
FLY_API_TOKEN is read from the environment at runtime (pushed to Fly as a
secret by the deploy workflow); it is never passed in by 69.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from logging_config import get_logger, log_event

LOG = get_logger("ops.cost")

APP = os.environ.get("FLY_APP_NAME", "bluetail-ops")
MACHINES_API = os.environ.get("FLY_MACHINES_API", "https://api.machines.dev")
BUDGET_USD = float(os.environ.get("FLY_BUDGET_USD", "50"))

# Approved config (fly.toml). Drift away from this is what we alert on.
APPROVED_MAX_MACHINES = int(os.environ.get("FLY_APPROVED_MAX_MACHINES", "1"))
APPROVED_CPU_KIND = os.environ.get("FLY_APPROVED_CPU_KIND", "shared")
APPROVED_CPUS = int(os.environ.get("FLY_APPROVED_CPUS", "1"))
APPROVED_MEMORY_MB = int(os.environ.get("FLY_APPROVED_MEMORY_MB", "512"))

# Published Fly pricing (approx, USD). shared-cpu-1x base (256 MB) ~ $1.94/mo;
# RAM is ~ $5/GB/mo on top of the vCPU slice. We bias HIGH so the estimate is a
# ceiling, not a floor. shared-cpu-1x @ 512 MB ~= $3.19/mo running 24/7.
_VCPU_MONTH_USD = float(os.environ.get("FLY_VCPU_MONTH_USD", "1.94"))   # 1 shared vCPU, 256 MB incl.
_GB_MONTH_USD = float(os.environ.get("FLY_GB_MONTH_USD", "5.00"))       # extra RAM per GB/mo
_BASE_MEMORY_MB = 256
HOURS_PER_MONTH = 730.0


class CostMonitorError(RuntimeError):
    pass


def _fly_get(path: str) -> list | dict:
    token = os.environ.get("FLY_API_TOKEN", "")
    if not token:
        raise CostMonitorError("FLY_API_TOKEN missing")
    req = urllib.request.Request(
        MACHINES_API.rstrip("/") + path,
        method="GET",
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/json",
                 "User-Agent": "SiftStack ops_server/1.0"},
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise CostMonitorError(f"Fly API {e.code}") from e
        except urllib.error.URLError as e:
            if attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise CostMonitorError(f"Fly API unreachable: {e.reason}") from e
    raise CostMonitorError("Fly API retries exhausted")


def _machine_month_cost(cpu_kind: str, cpus: int, memory_mb: int) -> float:
    """Worst-case (24/7) monthly cost for one machine of this shape, USD."""
    vcpu = max(cpus, 1) * _VCPU_MONTH_USD
    extra_gb = max(memory_mb - _BASE_MEMORY_MB, 0) / 1024.0
    return round(vcpu + extra_gb * _GB_MONTH_USD, 2)


def _frac_of_month_elapsed(now: datetime) -> float:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elapsed_h = (now - start).total_seconds() / 3600.0
    return min(max(elapsed_h / HOURS_PER_MONTH, 0.0), 1.0)


def _summarize(machines: list) -> dict:
    rows = []
    for m in machines:
        guest = (m.get("config") or {}).get("guest") or {}
        rows.append({
            "id": m.get("id", "")[:8],
            "state": m.get("state", ""),
            "region": m.get("region", ""),
            "cpu_kind": guest.get("cpu_kind", "?"),
            "cpus": int(guest.get("cpus", 0) or 0),
            "memory_mb": int(guest.get("memory_mb", 0) or 0),
        })
    return {"count": len(rows), "machines": rows}


def assess(now: datetime | None = None) -> dict:
    """Read live machines and build the cost/drift assessment. Read-only."""
    now = now or datetime.now(timezone.utc)
    machines = _fly_get(f"/v1/apps/{APP}/machines")
    if not isinstance(machines, list):
        raise CostMonitorError("unexpected machines payload")
    summ = _summarize(machines)

    # Worst-case monthly bound: sum each machine's 24/7 cost. The approved
    # ceiling is one approved-size machine.
    worst_case_month = round(
        sum(_machine_month_cost(r["cpu_kind"], r["cpus"], r["memory_mb"])
            for r in summ["machines"]), 2)
    approved_worst_case = _machine_month_cost(
        APPROVED_CPU_KIND, APPROVED_CPUS, APPROVED_MEMORY_MB)

    # Month-to-date estimate = worst-case monthly * fraction of month elapsed.
    # Biased high: assumes machines ran the whole elapsed period (they auto-stop
    # when idle, so true MTD is lower).
    frac = _frac_of_month_elapsed(now)
    mtd_estimate = round(worst_case_month * frac, 2)

    # Drift detection against the approved config.
    drift = []
    if summ["count"] > APPROVED_MAX_MACHINES:
        drift.append(f"{summ['count']} machines (approved {APPROVED_MAX_MACHINES})")
    for r in summ["machines"]:
        if r["cpu_kind"] and r["cpu_kind"] != APPROVED_CPU_KIND:
            drift.append(f"{r['id']} cpu_kind={r['cpu_kind']} (approved {APPROVED_CPU_KIND})")
        if r["cpus"] and r["cpus"] > APPROVED_CPUS:
            drift.append(f"{r['id']} cpus={r['cpus']} (approved {APPROVED_CPUS})")
        if r["memory_mb"] and r["memory_mb"] > APPROVED_MEMORY_MB:
            drift.append(f"{r['id']} memory={r['memory_mb']}MB (approved {APPROVED_MEMORY_MB}MB)")

    pct_of_budget = round(100.0 * mtd_estimate / BUDGET_USD, 1) if BUDGET_USD else 0.0
    # Alert threshold band: 50% / 80% of budget, or any drift.
    band = None
    if drift:
        band = "DRIFT"
    elif pct_of_budget >= 80:
        band = "80%"
    elif pct_of_budget >= 50:
        band = "50%"

    return {
        "app": APP,
        "asof_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "budget_usd": BUDGET_USD,
        "machine_count": summ["count"],
        "machines": summ["machines"],
        "worst_case_month_usd": worst_case_month,
        "approved_worst_case_month_usd": approved_worst_case,
        "mtd_estimate_usd": mtd_estimate,
        "pct_of_budget": pct_of_budget,
        "drift": drift,
        "alert_band": band,
        "within_budget": worst_case_month <= BUDGET_USD,
    }


def _chat_post(text: str) -> None:
    """Post one line to the Acquisitions Space webhook if it's wired; never raises.

    Reads GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL ONLY (e8, 2026-12-19): the
    separate GOOGLE_CHAT_WEBHOOK_URL carries texting-response notifications, so
    a Fly alert must never land in the texting Space.
    """
    url = os.environ.get("GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL", "")
    if not url:
        return
    try:
        data = json.dumps({"text": text}).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "SiftStack ops_server/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as e:  # noqa: BLE001 - monitoring must never crash the run
        log_event(LOG, "cost_chat_post_failed", error=str(e))


def cost_monitor_job(run_id: str, dry_run: bool = True) -> dict:
    """Daily cost-monitor entry point, matching the job_runner signature.

    Read-only: it reads the Fly machine list and reports. It never scales down
    unless FLY_AUTO_SCALE_BACK=1 is explicitly set (off by default) AND a real
    scale-back path is wired; until then drift is alert-only.
    """
    try:
        a = assess()
    except CostMonitorError as e:
        log_event(LOG, "cost_monitor_unavailable", run_id=run_id, error=str(e))
        return {"ok": False, "error": str(e)}

    log_event(LOG, "cost_monitor", run_id=run_id, **{
        k: a[k] for k in ("machine_count", "worst_case_month_usd",
                          "mtd_estimate_usd", "pct_of_budget", "alert_band",
                          "within_budget")})
    if a["drift"]:
        log_event(LOG, "cost_monitor_drift", run_id=run_id, drift=a["drift"])

    # Post to Chat only when something warrants attention (band set).
    if a["alert_band"]:
        head = (f"⚠️ Fly cost {a['alert_band']}: "
                if a["alert_band"] != "DRIFT"
                else "⚠️ Fly config DRIFT: ")
        msg = (f"{head}{a['machine_count']} machine(s), "
               f"MTD ~${a['mtd_estimate_usd']} of ${a['budget_usd']:.0f} "
               f"({a['pct_of_budget']}%), worst-case ~${a['worst_case_month_usd']}/mo.")
        if a["drift"]:
            msg += " Drift: " + "; ".join(a["drift"]) + "."
        _chat_post(msg)

    # Scale-back is opt-in and still unwired: report intent, take no destructive
    # action. CEO-1219-FLYCOST wants scale-back, but 69 does not destroy machines
    # without an explicit, wired path + Kaycie's say-so, so this stays a flag.
    if a["drift"] and os.environ.get("FLY_AUTO_SCALE_BACK") == "1":
        log_event(LOG, "cost_monitor_scaleback_requested", run_id=run_id,
                  note="FLY_AUTO_SCALE_BACK=1 set but scale-back path not wired; "
                       "alert-only")

    return {"ok": True, "assessment": a}
