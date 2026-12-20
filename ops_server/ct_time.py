"""Central-time helpers for the Q:/A: scheduler (CEO-1219-QALIVE).

The scan runs on Fly itself (no laptop, no GitHub cron). The gate is weekdays
only, 9 AM - 7 PM Central, and it skips the two hard no-text holidays Kaycie
named for the model (12-25, 1-1). These are *scheduling* gates: they decide
when the scan fires, not whether a given record may be answered.

Self-contained: ops_server deploys standalone on Fly, so this does NOT import
from the repo's src/ package. Uses zoneinfo America/Chicago (tzdata ships in the
Fly Linux image and is present locally), which handles the CST/CDT switch for
free - no hand-rolled offset table.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

CENTRAL = ZoneInfo("America/Chicago")

# Hard holidays the scan skips entirely (month, day). Kept deliberately to the
# two Kaycie named for the model gate (CEO-1219-QALIVE). Year-independent.
SKIP_HOLIDAYS = {(12, 25), (1, 1)}

SCAN_START_HOUR = 9   # 9 AM CT inclusive
SCAN_END_HOUR = 19    # 7 PM CT exclusive
SLOT_MINUTES = 15     # one scan every 15 minutes


def ct_now() -> dt.datetime:
    """Timezone-aware 'now' in America/Chicago."""
    return dt.datetime.now(CENTRAL)


def is_holiday(when: dt.datetime) -> bool:
    return (when.month, when.day) in SKIP_HOLIDAYS


def in_scan_window(when: dt.datetime) -> bool:
    """True when the scan is allowed to fire: Mon-Fri, 9 AM <= t < 7 PM CT,
    and not one of the skip holidays."""
    if when.weekday() >= 5:            # 5 = Sat, 6 = Sun
        return False
    if is_holiday(when):
        return False
    return SCAN_START_HOUR <= when.hour < SCAN_END_HOUR


def slot_key(when: dt.datetime) -> str:
    """A per-15-minute slot key, e.g. '2026-12-22T09:15'. Used as job_runner's
    slot so a restart (or the second gunicorn worker) cannot fire the same
    15-minute window twice."""
    minute = (when.minute // SLOT_MINUTES) * SLOT_MINUTES
    return f"{when:%Y-%m-%dT%H}:{minute:02d}"


def date_key(when: dt.datetime) -> str:
    """CT calendar-date key, e.g. '2026-12-22'. Keys the per-day answer cap."""
    return f"{when:%Y-%m-%d}"


def working_days_back(when: dt.datetime, n: int) -> dt.date:
    """The CT date `n` working days (Mon-Fri) before `when`'s date. The bounded
    lookback used when the high-water cursor is lost (restart with no state)."""
    d = when.date()
    steps = 0
    while steps < n:
        d -= dt.timedelta(days=1)
        if d.weekday() < 5:
            steps += 1
    return d
