"""Drip exit guard — stop DataSift drip-campaign texts the moment a record leaves prospecting.

Why this exists
---------------
DataSift drip campaigns keep running until every step is done or someone
removes the record from the campaign by hand. There is no sequence action
for "remove from drip campaign" (confirmed live 2026-10-16: the sequence
builder's action palette has Run Drip Campaign only), and a status change
does NOT stop a running drip (tested the same day: a record moved from
`prospecting` to `not_interested` stayed `running` with the next SMS queued).

For the Jackson Priority 1 niche flow that is a real problem: the morning
text goes out automatically for five days once Rahaf sets a record to
`prospecting`. If the owner answers and becomes a New Lead or a Not
Interested, the drip would keep texting them. This guard closes that gap.

What it does
------------
1. Search records that are (a) in one of the drip-triggering tags and
   (b) in any status other than `prospecting` / no status, plus (c) records
   flagged DNC/opt-out and (d) prospecting records whose PRIMARY phone is
   marked Wrong/Dead (the drip texts the primary phone; a not-the-owner
   reply leaves status at prospecting, so (a)/(b) never catch it), plus (e) any
   record carrying a holding-cohort "HOLD ..." tag, in any tag and any status
   (CEO-1211-TXT A1, 2026-12-11).
2. List every running drip once (`/drip-campaign-history/`) and look only at records that have one.
3. DELETE every history row that is still `running`. Deleting the row is
   what the UI's "Remove from campaign" does; verified live 2026-10-16.

On send days from 08:00 CT a full pass (full_pass) checks every running drip straight from its record,
tagged or not, adding up across runs. An unchecked seller leaves the drip only when the next text can't wait.

Everything is idempotent and read-before-write; a record with no running
drip costs nothing. All calls go through pm_text_sender.Sift, which paces at
DataSift's documented rate (2026-11-17; the guard used to call raw `requests`
with no pacing and burned the shared 120/min budget every 5 minutes). With
--state, a record whose DNC or wrong phone was recently found harmless is skipped until its entry expires or its status changes; see _Cache. It runs as the second step of the SMS auto-responder
job (.github/workflows/sms-auto-responder.yml), which the Cloudflare Worker in
dispatcher/ starts every 5 minutes, 7:00 AM-10:55 PM Central. Its own GitHub
cron (drip-exit-guard.yml, every 15 minutes) stays as a fallback; GitHub often
runs that hours late, and running twice is harmless.

Usage
-----
    python src/drip_exit_guard.py            # live
    python src/drip_exit_guard.py --dry-run  # report only

    python src/drip_exit_guard.py --state output/watch_state/drip_guard.json

Env: REISIFT_API_KEY (required). Optional: DRIP_GUARD_TAGS (comma list of tag
titles whose records are guarded; default "Priority 1").
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import requests

API = "https://apiv2.reisift.io"
LOG = logging.getLogger("drip_exit_guard")

# Any status that means "a human is now handling this, or has closed it".
# Records with NO status or with `prospecting` are the only ones allowed to
# keep receiving automated texts.
ALLOWED_STATUSES = {None, "", "prospecting"}


def _headers(key: str, override_get: bool = False) -> dict:
    h = {
        "authorization": f"Api-Key {key}",
        "accept": "application/json",
        "content-type": "application/json",
    }
    if override_get:
        # A bare POST to /property/ CREATES a record; the override turns it
        # into a search (same trick the DataSift web app uses).
        h["x-http-method-override"] = "GET"
    return h


_CLIENTS: dict = {}


def _api(key: str):
    """One rate-limited client per key for the whole run, so every call shares one pace."""
    import pm_text_sender as pts
    k = (key, pts.Sift)   # keyed on the class too, so a patched Sift (tests) gets its own client
    if k not in _CLIENTS:
        _CLIENTS[k] = pts.Sift(key)
    return _CLIENTS[k]


def _get(key: str, path: str) -> dict | list:
    # pts.Sift retries 429s with adaptive backoff and raises RuntimeError on other errors.
    return _api(key).call(path)


def tag_uuids(key: str, titles: list[str]) -> list[str]:
    rows = _get(key, "/api/internal/tag/?offset=0&limit=10000&ordering=title")
    rows = rows.get("results", rows)
    by_title = {t["title"]: t["uuid"] for t in rows}
    missing = [t for t in titles if t not in by_title]
    if missing:
        LOG.warning("Tags not found in account, ignoring: %s", missing)
    return [by_title[t] for t in titles if t in by_title]


def hold_tag_uuids(key: str) -> list[str]:
    """Every holding-cohort tag in the account ("HOLD ..." titles, pm_text_sender.is_hold_tag).
    Matched by title prefix so a new HOLD cohort is guarded without a code change (CEO-1211-TXT A1)."""
    import pm_text_sender as pts
    rows = _get(key, "/api/internal/tag/?offset=0&limit=10000&ordering=title")
    rows = rows.get("results", rows)
    return [t["uuid"] for t in rows if pts.is_hold_tag(t.get("title")) and t.get("uuid")]


HOLD_REASON = "HOLD tag"


def untagged_due(now: float | None = None) -> bool:
    """Run the unguarded-drip report about once an hour: on the dispatcher's 5-minute clock that is the
    pass in minutes :00-:04. DRIP_GUARD_UNTAGGED=always forces it (manual/dry runs), =never skips it."""
    mode = os.environ.get("DRIP_GUARD_UNTAGGED", "hourly").lower()
    if mode in ("always", "never"):
        return mode == "always"
    return time.gmtime(now if now is not None else time.time()).tm_min < 5


def untagged_running_drips(key: str, tuuids: list[str], live: dict) -> list[str]:
    """A2 fail-closed report (CEO-1211-TXT, f5 option c): property uuids with a RUNNING drip but none of
    the guarded tags, so the status/DNC/wrong-phone checks above never look at them. Report only, no
    removal: a texting cohort's tag must be added to DRIP_GUARD_TAGS before its first enrollment."""
    guarded = {r["uuid"] for r in search_records(key, {"any_tags": tuuids})}
    return [pu for pu in live if pu not in guarded]


def search_records(key: str, must: dict, limit: int = 200) -> list[dict]:
    return _api(key).search(must, limit)


WRONG_PHONE_STATUSES = {"WRONG", "DEAD", "WRONG_DNC"}


def _digits(n: str | None) -> str:
    return "".join(ch for ch in (n or "") if ch.isdigit())[-10:]


def primary_phone_is_wrong(key: str, property_uuid: str) -> bool:
    d = _get(key, f"/api/internal/property/{property_uuid}/")
    own = d.get("owner") or {}
    primary = _digits(own.get("primary_phone"))
    if not primary:
        return False
    for p in own.get("phones") or []:
        if _digits(p.get("number")) == primary:
            return (p.get("status") or "") in WRONG_PHONE_STATUSES
    return False


def phone_stop_reason(key: str, property_uuid: str) -> str | None:
    """Why a record with a DNC-marked phone must leave its drip, or None to leave it running."""
    import pm_text_sender as pts
    try:
        api = _api(key)
        det = api.call(f"/api/internal/property/{property_uuid}/")
        stop = pts.record_stop(api, property_uuid, det)
    except Exception as e:  # noqa: BLE001
        return f"STOP check unreadable ({str(e)[:80]})"
    if stop["hold"]:
        return f"STOP policy: {stop['why']}"
    if pts._primary_num(det.get("owner") or {}) in stop["blocked"]:
        return "primary phone DNC"
    return None


def running_drips(key: str, property_uuid: str) -> list[dict]:
    d = _get(key, f"/api/internal/drip-campaign-history/by-property/?property_uuid={property_uuid}")
    return [h for h in (d.get("results") or []) if h.get("status") == "running"]


MAP_SHARE = 0.4          # of a run's budget: the most it spends matching drips to sellers
UNMATCHED_MIN = 60       # a drip not matched to a seller this long after the guard first saw it is reported to a person


def running_rows(key: str) -> list[dict]:
    """Every running drip row in the account. Raises on any error. A list row has `uuid` (= `history_uuid` in the
    by-property rows), started_at, details.next_run_at, DataSift's internal property NUMBER (no endpoint takes it)
    and no drip name (seen live 2026-12-16)."""
    out, off = {}, 0
    while True:
        r = _get(key, f"/api/internal/drip-campaign-history/?limit=100&offset={off}")
        rows = r["results"]
        out.update({h["uuid"]: h for h in rows if h["status"] == "running"})
        off += 100
        if not r.get("next") or not rows:
            return list(out.values())
        if off > 20000:
            raise RuntimeError("drip list longer than 20,000 rows; not fully read")


def running_index(key: str, cache: "_Cache", t0: float) -> dict[str, list[dict]]:
    """Every running drip by property uuid (GUARDFIRST, 2026-12-16), as {list row + history_uuid + name}. Only new
    drips cost a lookup: the match is saved in the state file. Drips not matched yet go to cache.unmatched; they
    count as unchecked, never as "nothing running"."""
    rows = running_rows(key)
    cache.map = {h["uuid"]: cache.map[h["uuid"]] for h in rows if h["uuid"] in cache.map}
    # "gave:<id>" = every seller on that drip's line was read and none had it: look again once an hour, not every run.
    new = {h["uuid"]: h for h in rows if h["uuid"] not in cache.map
           and time.time() - cache.walk.get("gave:" + h["uuid"], 0) >= UNMATCHED_MIN * 60}
    if new:
        try:
            _match_new(key, new, cache, t0 + BUDGET * MAP_SHARE)
        except Exception as e:  # noqa: BLE001
            LOG.error("matching drips to sellers failed: %s", e)
    out: dict[str, list[dict]] = {}
    for h in rows:
        if h["uuid"] in cache.map:
            pu, name = cache.map[h["uuid"]]
            out.setdefault(pu, []).append({**h, "history_uuid": h["uuid"], "name": name})
    cache.unmatched = [h for h in rows if h["uuid"] not in cache.map]
    return out


def _match_new(key: str, new: dict[str, dict], cache: "_Cache", deadline: float) -> None:
    """Read sellers' own drip lists until every new drip has its seller and name, or the time is up. Only sellers on
    the new drips' lines, those not read since the drips started first."""
    import pm_text_sender as pts
    rows = _get(key, "/api/internal/tag/?offset=0&limit=10000&ordering=title")["results"]
    lines = {t["title"]: t["uuid"] for t in rows if t["title"].startswith("SMS Line ")}
    want = set()
    for h in new.values():
        title = (((h.get("details") or {}).get("event_extra_info") or {}).get("source") or {}).get("title") or ""
        m = re.search(r"\bLine (\w+)", title)
        want.add(lines.get(f"SMS Line {m.group(1)}") if m else None)
    tags = sorted(lines.values()) if None in want else sorted(want)
    if not tags:
        return
    starts = [pts.to_ct((h.get("started_at") or "").replace("Z", "")) for h in new.values()]
    since = time.time() - min(((pts.ct_now().replace(tzinfo=None) - _naive(t)).total_seconds() for t in starts if t), default=0)
    gave = {u for u in new if "gave:" + u in cache.walk}
    retry = gave == set(new)      # every seller was read once already: one run an hour, longest-ago read first
    known = {pu for pu, _ in cache.map.values()}
    todo = search_records(key, {"any_tags": tags})
    if not retry:                 # the first walk can take several runs: go on where it stopped
        todo = [r for r in todo if cache.walk.get(r["uuid"], 0) < since]
    todo.sort(key=lambda r: (r["uuid"] in known, retry and cache.walk.get(r["uuid"], 0), (r.get("status") or "").lower() != "prospecting",
                             cache.walk.get(r["uuid"], 0), r["uuid"]))
    left, errors = set(new), 0
    finished = True
    for r in todo:
        if not left or time.time() > deadline or errors > READ_OUTAGE:
            finished = False
            break
        try:
            found = _get(key, f"/api/internal/drip-campaign-history/by-property/?property_uuid={r['uuid']}")["results"]
        except Exception as e:  # noqa: BLE001
            LOG.error("drips unreadable for %s: %s", r["uuid"], e)
            errors += 1
            continue
        cache.walk[r["uuid"]] = time.time()
        for x in found:
            if x.get("history_uuid") in left and x.get("name"):   # no name = a follow-up drip can't be told apart
                cache.map[x["history_uuid"]] = [r["uuid"], x["name"]]
                left.discard(x["history_uuid"])
    # An unread seller could be the one, so only a full first walk counts.
    cache.walk.update({"gave:" + u: time.time() for u in left if u in gave or (finished and not errors)})


def report_unmatched(cache: "_Cache", dry_run: bool, now) -> None:
    """Name drips whose seller is still unknown when the next text is close or an hour of tries has failed."""
    import datetime as dt
    named, late = cache.full.setdefault("named_drips", []), []
    for h in cache.unmatched:
        due, first = next_text([h]), cache.walk.setdefault("drip:" + h["uuid"], time.time())
        if h["uuid"] not in named and (not due or due <= now + dt.timedelta(minutes=NEXT_RUN_MIN)
                                       or time.time() - first >= UNMATCHED_MIN * 60):
            late.append(h["uuid"])
    if late:
        _post_once(cache, "unmatched:" + late[0], f":rotating_light: Drip guard: {len(late)} running drip(s) could not be matched to a seller, so "
                   "their protections are NOT checked and their texts can still go out. Drip history ids: " + ", ".join(u[:8] for u in late), dry_run)
        if not dry_run:
            named += late


def remove_history(key: str, history_uuid: str) -> bool:
    try:
        _api(key).call(f"/api/internal/drip-campaign-history/{history_uuid}/", "DELETE")
        return True
    except Exception as e:  # noqa: BLE001
        LOG.error("DELETE drip history %s failed: %s", history_uuid, e)
        return False


class _Cache:
    """Negative results from recent runs, so the 5-minute guard stops re-reading the same records.

    phone_ok:   the record's DNC-marked phone did not make it a stop candidate.
    primary_ok: the record's Wrong/Dead phone is not the primary. Kept apart from phone_ok (2026-12-16): one
                check passing must not skip the other.
    Each entry stores the record's status at the time ("sig"); a status change makes it stale at
    once. TTLs: 60 min for a closed (non-prospecting) status, whose drip can only restart through
    a status change back to prospecting (sig changes); 10 min for prospecting/no status. A drip
    sends at most one text a day. The full pass before texting ignores this memory. Positive
    results are never cached. No path = no cache (the old behaviour)."""

    CLOSED_TTL, OPEN_TTL, KEEP = 3600, 600, 86400

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.d: dict = {"phone_ok": {}, "primary_ok": {}}
        self.full: dict = {}     # today's full pass: see full_phase()
        self.map: dict = {}      # running drip history uuid -> [property uuid, drip name]
        self.walk: dict = {}     # property uuid -> when its own drip list was last read
        self.unmatched: list = []   # this run's running drips without a known seller
        self.hits = 0
        self._puts = 0
        if self.path and self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.d = {k: dict(raw.get(k) or {}) for k in ("phone_ok", "primary_ok")}
                self.full = raw.get("full") if isinstance(raw.get("full"), dict) else {}
                self.map, self.walk = dict(raw.get("map") or {}), dict(raw.get("walk") or {})
            except Exception as e:  # noqa: BLE001
                LOG.warning("guard state unreadable, starting fresh: %s", e)

    @staticmethod
    def _sig(r: dict) -> str:
        return r.get("status") or ""

    def _ttl(self, r: dict) -> int:
        return self.OPEN_TTL if (r.get("status") or None) in ALLOWED_STATUSES else self.CLOSED_TTL

    def fresh(self, kind: str, r: dict) -> bool:
        if not self.path:
            return False
        e = self.d[kind].get(r["uuid"])
        ok = bool(e) and e.get("sig") == self._sig(r) and time.time() - e.get("at", 0) < self._ttl(r)
        self.hits += ok
        return ok

    def last_wrong(self, r: dict) -> float:
        return (self.d["primary_ok"].get(r["uuid"]) or {}).get("at", 0)

    def last(self, r: dict) -> float:
        """When this record's phones were last checked (0 = never), for longest-waiting-first order."""
        return (self.d["phone_ok"].get(r["uuid"]) or {}).get("at", 0)

    def put(self, kind: str, r: dict) -> None:
        if self.path:
            self.d[kind][r["uuid"]] = {"sig": self._sig(r), "at": int(time.time())}
            # Save every 25 new entries (2026-11-30): a run the step timeout kills used to lose its
            # whole cache, so every run started cold and the guard timed out forever.
            self._puts += 1
            if self._puts % 25 == 0:
                self.save()

    def drop(self, uuid: str) -> None:
        for v in self.d.values():
            v.pop(uuid, None)

    def save(self) -> None:
        if not self.path:
            return
        cut = time.time() - self.KEEP
        for kind in self.d:
            self.d[kind] = {u: e for u, e in self.d[kind].items() if e.get("at", 0) > cut}
        self.walk = {u: at for u, at in self.walk.items() if at > cut}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({**self.d, "full": self.full, "map": self.map, "walk": self.walk}), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            LOG.warning("could not save guard state: %s", e)


PRIMARY_WRONG = "primary phone wrong/dead"
PRIMARY_CLEARED = "primary phone cleared after a Wrong mark"


def _swap_primary(key: str, r: dict, drips: list[dict], dry_run: bool, swap_on: bool, stats: dict) -> bool:
    """Wrong/cleared primary with a running drip. Returns True when handled here; False means fall
    through to the old remove-every-drip path (swap not live, or a 'remove' decision when live --
    apply() removes those itself, so True there too)."""
    import drip_swap
    import pm_text_sender as pts
    pu = r["uuid"]
    try:
        api = _api(key)
        if not swap_on or dry_run:
            d = drip_swap.preview(api, pu, det=r.get("_det"))
            LOG.info("%s %s: would %s%s (%s)", "DRY RUN" if dry_run else "SWAP NOT LIVE", pu, d["action"],
                     f" to ...{d['target'][-4:]}" if d["target"] else "", d["why"])
            if swap_on and d["action"] != "remove":
                stats["swapped" if d["action"] == "swap" else "restarts"] += 1
                return True  # dry run of a live swap: don't also log a removal
            return False
        why = "was marked Wrong/Dead" if r["_reason"] == PRIMARY_WRONG else "was cleared after a Wrong mark"
        res = drip_swap.handle(api, pu, drips, why, det=r.get("_det"))
    except Exception as e:  # noqa: BLE001
        LOG.error("swap failed for %s, removing the drip instead: %s", pu, e)
        return False
    key_ = {"swap": "swapped", "restart": "restarts", "remove": "removed"}[res["action"]]
    stats[key_] += len(drips) if res["action"] == "remove" else 1
    if not res["ok"]:
        stats["failed"] += 1
    return True


def keep_followup(h: dict, status) -> bool:
    """A follow-up track drip on a status that track allows (see followup_tracks.FU_KEEP_STATUSES)."""
    import followup_tracks as ft
    return (h.get("name") or "").startswith("FU ") and (status or None) in ft.FU_KEEP_STATUSES


FULL_FROM, FULL_END = "08:00", "19:00"   # Central, send days
NEXT_RUN_MIN = 15        # an unchecked seller whose next text is due within this can't wait for the next run
CUTOFF_CAP = int(os.environ.get("DRIP_GUARD_CUTOFF_CAP", "10"))   # unchecked sellers removed per day, at most (Kaycie's number)
READ_OUTAGE = 3          # more unreadable records than this in one run = DataSift trouble: alert, remove nobody unchecked
CUTOFF_TAG = "Drip Check Unfinished"


def full_phase(cache: _Cache, now=None) -> bool:
    """True while today's full pass still has sellers to check (GUARDFIRST). State, reset each send day:
    {"day", "list": the running drips started before today, "ok": checked, "cut": removed unchecked,
     "named": ids already alerted, "alerted": alerts already sent, "result": "" or "complete"}."""
    import pm_text_sender as pts
    now = now or pts.ct_now()
    if not cache.path or not pts.is_send_day(now.date()) or not FULL_FROM <= f"{now:%H:%M}" < FULL_END:
        return False
    if cache.full.get("day") != now.date().isoformat():
        cache.full = {"day": now.date().isoformat(), "list": None, "ok": [], "cut": [], "named": [], "alerted": [], "result": ""}
    return not cache.full.get("result")


def _naive(t):
    return t.replace(tzinfo=None) if t else None


def next_text(drips: list[dict]):
    """When this record's next drip text is due (Central), or None when DataSift doesn't say."""
    import pm_text_sender as pts
    ts = [_naive(pts.to_ct((h.get("details") or {}).get("next_run_at") or "")) for h in drips]
    return None if None in ts or not ts else min(ts)


def started_today(drips: list[dict], now) -> bool:
    import pm_text_sender as pts
    ts = [pts.to_ct((h.get("started_at") or "").replace("Z", "")) for h in drips]
    return bool(ts) and all(t and t.date() == now.date() for t in ts)


def full_result(path: str, day: str) -> str:
    """"complete" when that day's full pass finished, else "" (also when the state is unreadable)."""
    c = _Cache(path)
    return str(c.full.get("result") or "") if c.full.get("day") == day else ""


def protection_reason(key: str, det: dict) -> str | None:
    """The recorded protection that must stop this record's drip, or None. Read straight from the record, so it
    covers untagged drips, no-status records and follow-up drips. Never status alone. Raises when unreadable."""
    import drip_swap
    import pm_text_sender as pts
    if any(pts.is_hold_tag(t if isinstance(t, str) else (t or {}).get("title")) for t in det.get("tags") or []):
        return HOLD_REASON
    own = det["owner"]
    if det.get("dnc") or det.get("opt_out") or own.get("dnc") or own.get("opt_out"):
        return "dnc/opt-out"
    stop = pts.record_stop(_api(key), det["uuid"], det)
    if stop["hold"]:
        return f"STOP policy: {stop['why']}"
    if pts._primary_num(own) in stop["blocked"]:
        return "primary phone DNC"
    problem = drip_swap.primary_problem(det)
    if problem == "wrong" or (problem == "cleared" and drip_swap.swap_live()):
        return PRIMARY_WRONG if problem == "wrong" else PRIMARY_CLEARED
    return None


def _post_once(cache: _Cache, what: str, msg: str, dry_run: bool) -> None:
    """One chat alert per problem per day; the run stays red every time."""
    LOG.error("%s", msg)
    if dry_run or what in cache.full.get("alerted", []):
        return
    import pm_text_sender as pts
    if pts._slack(msg) is not False:
        cache.full.setdefault("alerted", []).append(what)


def unchecked(stats: dict) -> int:
    """How many checks did not happen. Above 0 = the run is incomplete and must not look green."""
    return sum(int(stats.get(k) or 0) for k in ("deferred", "unread", "search_failed", "no_tags", "hold_unread",
                                                "untagged_unread", "full_left", "unmatched"))


def full_pass(key: str, live: dict, act, dry_run: bool, cache: _Cache, stats: dict, t0: float) -> None:
    """Check every drip that was running at the day's first run, once, adding up across the 5-minute runs and
    soonest next text first. A seller still unchecked leaves the drip only when the next text is due before the
    next run could check them, at most CUTOFF_CAP a day, and never when DataSift is refusing reads. Everyone past
    those limits is reported to a person. Sellers started today are not in the list (am-start checked them)."""
    import datetime as dt
    import drip_swap
    import pm_text_sender as pts
    f, now = cache.full, _naive(pts.ct_now())
    # Added to on every run: a drip from before today can get its seller matched late (lost state file).
    f["list"] = sorted(set(f.get("list") or []) | {u for u, h in live.items() if not started_today(h, now)})
    usual = max(now, now.replace(hour=9, minute=50, second=0, microsecond=0))   # no date given = the usual send time
    due = {u: next_text(live[u]) or usual for u in f["list"] if u in live}
    ok, left, errors, good, protected = set(f["ok"]), [], 0, 0, set()
    for pu in sorted((u for u in due if u not in ok), key=lambda u: (due[u], u)):
        if time.time() - t0 > BUDGET:
            left.append(pu)
            continue
        try:
            det = _get(key, f"/api/internal/property/{pu}/")
            det.setdefault("uuid", pu)
            why = protection_reason(key, det)
        except Exception as e:  # noqa: BLE001
            LOG.error("full check unreadable for %s: %s", pu, e)
            errors += 1
            left.append(pu)
            continue
        good += 1
        if why:
            st = det.get("status")
            if not act({"uuid": pu, "status": st.get("title") if isinstance(st, dict) else st, "_reason": why, "_det": det}):
                left.append(pu)        # act() already named this one: protected, and still on the drip
                protected.add(pu)
                continue
        ok.add(pu)
    urgent = [u for u in left if u not in protected and due[u] <= now + dt.timedelta(minutes=NEXT_RUN_MIN)]
    # One refused read can use up the run (Sift.call retries a 429 up to 12 times), so few failures can still be an
    # outage: also when at least as many reads failed as worked (f5, 2026-12-16).
    outage = errors > READ_OUTAGE or 0 < errors >= good
    room = 0 if outage or dry_run else max(0, CUTOFF_CAP - len(f["cut"]))
    off = []
    for pu in urgent[:room]:
        if not all([remove_history(key, h["history_uuid"]) for h in live[pu]]):
            continue
        off.append(pu)
        try:
            drip_swap._ensure_tag(_api(key), CUTOFF_TAG)
            _api(key).call(f"/api/internal/property/{pu}/", "PATCH", {"tags": [CUTOFF_TAG]})   # append-only
        except Exception as e:  # noqa: BLE001
            LOG.error("could not tag %s: %s", pu, e)
    f["cut"] += off
    stats["cutoff_removed"] = len(off)
    if off:
        _post_once(cache, "off:" + off[0], f":warning: Drip guard: {len(off)} seller(s) taken off their texts because the next text was due "
                   f"before today's protection check could reach them (tag \"{CUTOFF_TAG}\"). They lose the rest of the sequence unless "
                   "followed up by hand: " + ", ".join(u[:8] for u in off), dry_run)
    still = [u for u in urgent if u not in off and u not in f["named"]]
    if still and not dry_run:
        why = ("DataSift is refusing reads, so nobody was removed" if outage
               else f"the daily limit of {CUTOFF_CAP} removals is used up" if len(f["cut"]) >= CUTOFF_CAP else "the removal failed")
        _post_once(cache, "still:" + still[0], f":rotating_light: Drip guard: {len(still)} seller(s) are STILL ON their texts without today's "
                   f"protection check ({why}) and the next text is due now. Check them by hand: " + ", ".join(u[:8] for u in still), dry_run)
        f["named"] += still
    left = [u for u in left if u not in off]
    stats["full_left"] = len(left)
    stats["unchecked_ids"] += left
    if not dry_run:
        f["ok"] = sorted(ok)
        if not left and all(started_today([h], now) for h in cache.unmatched):
            f["result"] = "complete"
    LOG.info("full check before texting: %d of %d done", len(due) - len(left), len(due))


def run(key: str, tags: list[str], dry_run: bool, state_path: str | None = None) -> dict:
    cache = _Cache(state_path)
    phase = full_phase(cache)
    try:
        return _run(key, tags, dry_run, cache, phase)
    except Exception as e:  # noqa: BLE001
        import pm_text_sender as pts
        if phase and f"{pts.ct_now():%H:%M}" >= "08:50":   # nothing can be removed either when DataSift can't be read: a person has to act
            _post_once(cache, "unreadable", ":rotating_light: Drip guard: DataSift could not be read, so today's protection check has not "
                       f"run and drip texts can still go out. Treat every running drip as unchecked. ({str(e)[:120]})", dry_run)
        raise
    finally:
        cache.save()


# Time budget (2026-11-30): the workflow step is killed at 7 minutes. Past GATHER_BUDGET the guard
# stops reading more phone/primary checks; past BUDGET it stops altogether and saves the cache. Since
# 2026-12-16 (GUARDFIRST) only records with a running drip are looked at, the longest-waiting first, so a
# deferred one is at the front of the next run, and any deferral makes the run red. Nothing here assumes a
# deferral is safe: full_pass must reach every running drip before its next text, or say who it didn't reach.
BUDGET = int(os.environ.get("DRIP_GUARD_BUDGET_S", "330"))
GATHER_BUDGET = int(BUDGET * 0.6)


def _run(key: str, tags: list[str], dry_run: bool, cache: _Cache, phase: bool = False) -> dict:
    t0 = time.time()
    stats = {"candidates": 0, "with_running_drip": 0, "removed": 0, "failed": 0, "unread": 0,
             "swapped": 0, "restarts": 0, "cached": 0, "deferred": 0, "search_failed": 0, "running": 0, "unchecked_ids": []}
    # The ordinary checks get at most half of a full-pass run, so they can't starve it.
    budget, gather = (BUDGET * 0.5, min(GATHER_BUDGET, BUDGET * 0.4)) if phase else (BUDGET, GATHER_BUDGET)
    live = running_index(key, cache, t0)   # raises when unreadable: the run is red, never "nothing running"
    stats["running"] = len(live)
    stats["unmatched"] = len(cache.unmatched)
    stats["unchecked_ids"] += ["drip " + h["uuid"] for h in cache.unmatched]
    if cache.unmatched:
        import pm_text_sender as pts
        report_unmatched(cache, dry_run, _naive(pts.ct_now()))
    tuuids = tag_uuids(key, tags)
    if not tuuids:
        LOG.error("No guard tags resolved; NOTHING was checked.")
        stats["no_tags"] = 1

    def skip(r: dict, kind: str) -> None:
        stats[kind] += 1
        stats["unchecked_ids"].append(r["uuid"])

    # Records in the guarded tags whose status is anything but prospecting/none.
    # DataSift's search has no "status is not null" filter, so ask for every
    # active status explicitly via must_not on the allowed ones, then filter
    # client-side on the row's own status field as a belt-and-suspenders.
    # Without guard tags every tag search below would run unfiltered, so none of them runs (the run is red).
    find = search_records if tuuids else (lambda *_a, **_k: [])
    must = {"any_tags": tuuids, "must_not": {"any_property_status": ["prospecting"]}}
    try:
        rows = find(key, must)
    except Exception as e:  # noqa: BLE001
        LOG.error("status search failed: %s", e)
        stats["search_failed"] += 1
        rows = []
    rows = [r for r in rows if (r.get("status") or None) not in ALLOWED_STATUSES and r["uuid"] in live]
    LOG.info("%d guarded records with a running drip in a non-prospecting status", len(rows))

    # STOP / opt-out safety net, regardless of status: an owner flagged DNC or
    # opt-out, or any phone on the record carrying a DNC status (a STOP reply
    # synced from smrtPhone, or a litigator number marked DNC by hand), must
    # never keep receiving automated texts.
    # A DNC mark on some phone is not by itself an owner opt-out (pm_text_sender's STOP policy,
    # 2026-10-27): the drip only texts the primary, so it stops when the owner opted out, the STOP
    # is ambiguous (held for review), or the primary itself is DNC. A record that can't be read
    # is stopped anyway (fail safe).
    # A status row whose follow-up drip would stay is NOT settled: it still goes through every protection search
    # below (f5, 2026-12-16: Warm/Cold Lead with an opt-out or HOLD kept its drip). Rows that lose all drips
    # for their status anyway need no further reads.
    status_rows = rows
    rows = []
    seen = {r["uuid"] for r in status_rows if not any(keep_followup(h, r.get("status")) for h in live[r["uuid"]])}
    for extra in (
        {"any_tags": tuuids, "dnc": 1},
        {"any_tags": tuuids, "opt_out": 1},
        {"any_tags": tuuids, "any_phone_status": ["DNC", "CORRECT_DNC", "WRONG_DNC"]},
    ):
        try:
            found = [r for r in find(key, extra) if r["uuid"] in live and r["uuid"] not in seen]
        except Exception as e:  # noqa: BLE001
            LOG.error("opt-out search failed for %s: %s", extra, e)
            stats["search_failed"] += 1
            continue
        for r in sorted(found, key=cache.last):   # longest-waiting first
            if "any_phone_status" in extra:
                if cache.fresh("phone_ok", r):
                    continue
                if time.time() - t0 > gather:
                    skip(r, "deferred")
                    continue
                why = phone_stop_reason(key, r["uuid"])
                if not why:
                    cache.put("phone_ok", r)
                    continue
                r["_reason"] = why
            else:
                r["_reason"] = "dnc/opt-out"
            seen.add(r["uuid"])
            rows.append(r)
    # HOLD safety net (CEO-1211-TXT A1, 2026-12-11): a record in ANY holding cohort ("HOLD ..." tag)
    # gets no automated texts, whatever its status and whether or not it carries a guarded tag. A HOLD
    # added while a drip is running removes the drip before its next scheduled text (one text a day,
    # 5-minute guard). Not cached as phone_ok; only the no-running-drip result is cached, keyed on status.
    try:
        huuids = hold_tag_uuids(key)
        if not huuids:
            LOG.warning("no HOLD tags found in the account; HOLD safety net has nothing to check")
        for r in (search_records(key, {"any_tags": huuids}, limit=1000) if huuids else []):
            if r["uuid"] in seen or r["uuid"] not in live:
                continue
            r["_reason"] = HOLD_REASON
            seen.add(r["uuid"])
            rows.append(r)
    except Exception as e:  # noqa: BLE001
        LOG.warning("HOLD search failed: %s", e)
        stats["hold_unread"] = 1
    # Primary phone marked WRONG/DEAD while the record is still prospecting: the drip texts the
    # primary phone, so it would keep texting a number a human (or the auto-responder's draft)
    # already said is not the owner. Search rows do not carry phone statuses reliably, so each
    # candidate's full record is read over GET; only prospecting records are checked, so this is
    # the active batch, not the whole tag. Added 2026-10-21.
    try:
        wrong = find(key, {"any_tags": tuuids, "any_property_status": ["prospecting"],
                            "any_phone_status": sorted(WRONG_PHONE_STATUSES)})
    except Exception as e:  # noqa: BLE001
        LOG.error("wrong-phone search failed: %s", e)
        stats["search_failed"] += 1
        wrong = []
    # Primary swap (2026-11-13, DRIP_SWAP_LIVE): instead of removing the drip, move the primary to
    # the next Dial First/Second mobile (see drip_swap.py). DataSift may CLEAR the primary when it is
    # marked Wrong; such a record still has a Wrong phone, so it is in this search too. A cleared
    # primary is only acted on when the swap is live (the old guard never touched it).
    import drip_swap
    swap_on = drip_swap.swap_live()
    for r in sorted((r for r in wrong if r["uuid"] in live and r["uuid"] not in seen), key=lambda r: cache.last_wrong(r)):
        if cache.fresh("primary_ok", r):
            continue
        if time.time() - t0 > gather:
            skip(r, "deferred")
            continue
        try:
            det = _get(key, f"/api/internal/property/{r['uuid']}/")
            problem = drip_swap.primary_problem(det)
            if problem == "wrong" or (problem == "cleared" and swap_on):
                seen.add(r["uuid"])
                r["_reason"] = PRIMARY_WRONG if problem == "wrong" else PRIMARY_CLEARED
                r["_det"] = det
                rows.append(r)
            else:
                cache.put("primary_ok", r)
        except Exception as e:  # noqa: BLE001
            LOG.error("primary-phone check failed for %s: %s", r["uuid"], e)
            skip(r, "unread")
    stats["candidates"] = len({r["uuid"] for r in rows + status_rows})
    LOG.info("%d candidates after adding DNC/opt-out and wrong-primary-phone records", len(rows))

    def act(r: dict) -> bool:
        """Take one record off its drip(s) for its reason. True unless a removal failed (it is STILL on the drip)."""
        pu, before = r["uuid"], stats["failed"]
        drips = live[pu]
        cache.drop(pu)
        stats["with_running_drip"] += 1
        if r.get("_reason") in (PRIMARY_WRONG, PRIMARY_CLEARED):
            if (r.get("status") or "").lower() != "prospecting":   # 75 picks the next number there: only stop the drip
                _post_once(cache, f"primary:{pu}", f":warning: Drip guard: {pu[:8]} ({r.get('status') or 'no status'}) has a bad primary "
                           "number, so it is coming off its texts. The primary was not changed; choose the next number by hand.", dry_run)
            elif _swap_primary(key, r, drips, dry_run, swap_on, stats):
                drips = []
        if not r.get("_reason"):
            # Status-only candidate: a follow-up drip ("FU ...", followup_tracks.py) is meant to run on
            # Warm/Cold Lead and below-New-Lead records, so only drips that aren't follow-ups, or a
            # follow-up on a status outside FU_KEEP_STATUSES (New Lead or later, Not Interested, Dead...)
            # are removed. Every protection reason (_reason set) still removes all drips.
            drips = [h for h in drips if not keep_followup(h, r.get("status"))]
        for h in drips:
            label = f"{r.get('_reason') or r.get('status')} / {h.get('name')} / next={h.get('next_step')} in {h.get('next_in')}"
            if dry_run:
                LOG.info("DRY RUN would remove %s from drip (%s)", pu, label)
            elif remove_history(key, h["history_uuid"]):
                stats["removed"] += 1
                LOG.info("Removed %s from drip (%s)", pu, label)
            else:
                stats["failed"] += 1
                LOG.error("Failed to remove %s (%s)", pu, label)
        if stats["failed"] > before:
            _post_once(cache, f"failed:{pu}", f":rotating_light: Drip guard: {pu[:8]} should be off its texts "
                       f"({r.get('_reason') or r.get('status')}) but the removal FAILED. It is STILL on the drip; take it off by hand.", dry_run)
            return False
        return True

    # Opt-out / wrong-primary records first: they are the most urgent if the budget runs out.
    with_reason = {r["uuid"] for r in rows}
    rows += [r for r in status_rows if r["uuid"] not in with_reason]
    rows.sort(key=lambda r: 0 if r.get("_reason") else 1)
    handled = set()
    for r in rows:
        if time.time() - t0 > budget:
            skip(r, "deferred")
            continue
        if act(r) and (r.get("_reason") or not any(keep_followup(h, r.get("status")) for h in live[r["uuid"]])):
            handled.add(r["uuid"])   # off every drip; a kept follow-up drip still needs its protections checked
    if phase:
        full_pass(key, {u: h for u, h in live.items() if u not in handled or dry_run}, act, dry_run, cache, stats, t0)
    stats["cached"] = cache.hits
    if tuuids and untagged_due() and time.time() - t0 < BUDGET:
        try:
            loose = untagged_running_drips(key, tuuids, live)
            stats["untagged_running"] = len(loose)
            if loose:
                msg = (f":warning: Drip exit guard: {len(loose)} running drip(s) on records with none of the guarded tags "
                       f"({', '.join(tags)}), so status/DNC/wrong-number removal does not watch them. Add the cohort's tag "
                       f"to DRIP_GUARD_TAGS in drip-exit-guard.yml and sms-auto-responder.yml. Records: "
                       + ", ".join(u[:8] for u in loose[:25]))
                LOG.warning("UNGUARDED DRIPS: %s", msg)
                if not dry_run:
                    import pm_text_sender as pts
                    pts._slack(msg)
        except Exception as e:  # noqa: BLE001
            LOG.warning("untagged-drip report failed: %s", e)
            stats["untagged_unread"] = 1
    if stats["deferred"]:
        LOG.error("time budget (%ss) reached: %d records with a running drip NOT checked this run: %s", BUDGET,
                  stats["deferred"], ", ".join(u[:8] for u in stats["unchecked_ids"][:60]))
    return stats


def mark_phone_wrong(key: str, property_uuid: str, number: str) -> bool:
    """Set one phone on the record's owner to WRONG via the UI's own upsert call
    (PATCH /owner/ ignores status; see memory note datasift-owner-phone-write-api)."""
    d = _get(key, f"/api/internal/property/{property_uuid}/")
    own = d.get("owner") or {}
    ph = next((p for p in own.get("phones") or [] if _digits(p.get("number")) == _digits(number)), None)
    if not ph:
        LOG.error("phone %s not on record %s", number, property_uuid)
        return False
    tags = [t.get("title", t) if isinstance(t, dict) else t for t in ph.get("tags") or []]
    body = {"phones": [{"number": ph["number"], "type": ph.get("type") or "UNKNOWN", "tags": tags, "status": "WRONG",
                        "is_connected": ph.get("is_connected", True), "verified": ph.get("verified", False)}]}
    r = requests.post(API + f"/api/internal/owner/{own['uuid']}/upsert-phones/", headers=_headers(key), json=body, timeout=30)
    LOG.info("upsert-phones %s -> WRONG: HTTP %s", number, r.status_code)
    return r.status_code in (200, 201)


def run_one(key: str, property_uuid: str, mark_wrong: str | None, note: str | None, dry_run: bool) -> dict:
    """Pull one record from every running drip, optionally marking a phone WRONG and leaving a note."""
    stats = {"candidates": 1, "with_running_drip": 0, "removed": 0, "failed": 0}
    if mark_wrong and not dry_run and not mark_phone_wrong(key, property_uuid, mark_wrong):
        stats["failed"] += 1
    drips = running_drips(key, property_uuid)
    stats["with_running_drip"] = 1 if drips else 0
    for h in drips:
        label = f"{h.get('name')} / next={h.get('next_step')} in {h.get('next_in')}"
        if dry_run:
            LOG.info("DRY RUN would remove %s from drip (%s)", property_uuid, label)
        elif remove_history(key, h["history_uuid"]):
            stats["removed"] += 1
            LOG.info("Removed %s from drip (%s)", property_uuid, label)
        else:
            stats["failed"] += 1
            LOG.error("Failed to remove %s (%s)", property_uuid, label)
    if note and not dry_run:
        r = requests.post(API + f"/api/internal/property/{property_uuid}/message/", headers=_headers(key),
                          json={"message": note}, timeout=30)
        LOG.info("note posted: HTTP %s", r.status_code)
    return stats


def run_friday(key: str, live: bool, slack: bool) -> int:
    """Friday prep: classify every P1 morning-text drip, and stop only the weekend-bound ones.

    completed      all five texts sent (or DataSift says completed): nothing to do
    delayed        next text is due today (late, maybe after 7 PM): leave it; DataSift sends it
    weekend-bound  next text falls on Saturday or Sunday: remove (only with --live)
    later-weekday  next text is a later weekday: leave it
    failed/other   not running: listed for review, never touched
    A drip whose remaining texts would spill into the weekend is flagged needs_review, not removed."""
    import pm_text_sender as pts
    now = pts.ct_now()
    api = pts.Sift(key)
    unmapped = ""
    try:   # without this, drips on KC/OK/CLE/HOU... lines are left out of the report
        if not pts.map_line_titles(api):
            unmapped = "the account returned no line sequences"
    except Exception as e:  # noqa: BLE001
        unmapped = str(e)[:200]
    try:
        rows = pts.drip_histories(api)
    except Exception as e:  # noqa: BLE001
        msg = f":x: Friday drip check {now:%Y-%m-%d}: drip histories unreadable ({str(e)[:200]}). Friday prep stops here."
        print(msg)
        if slack:
            pts._slack(msg)
        return 1
    found = []
    for h in rows:
        c = pts.classify_drip(h, now)
        found.append({**c, "property": h.get("property"), "started_at": h.get("started_at")})
    groups: dict[str, list[dict]] = {}
    for c in found:
        groups.setdefault(c["state"], []).append(c)
    removed, failed = [], []
    for c in groups.get("weekend-bound", []):
        if live:
            (removed if remove_history(key, c["history_uuid"]) else failed).append(c)
    out = [f"Friday drip check {now:%a %Y-%m-%d %H:%M} CT ({'LIVE' if live else 'DRY RUN'}): {len(found)} P1 drips; "
           + ", ".join(f"{k} {len(v)}" for k, v in sorted(groups.items()))]
    if unmapped:
        out.append(f":warning: INCOMPLETE: line list unreadable ({unmapped}); only lines A-K and STL are counted here.")
    for state in ("delayed", "weekend-bound", "failed", "unknown"):
        for c in groups.get(state, []):
            out.append(f"  {state.upper():13} {c['line'] or '?'} | property {c['property']} | sent {c['sent']}/{pts.DRIP_SENDS}"
                       f" | next {c['next'] or '-'}{' (after 7 PM)' if c['after_hours'] else ''}")
    review = [c for c in found if c["needs_review"] and c["state"] not in ("failed",)]
    for c in review:
        out.append(f"  REVIEW        {c['line'] or '?'} | property {c['property']} | {c['state']}, sent {c['sent']}, next {c['next']}")
    if live:
        out.append(f"Removed {len(removed)} weekend-bound drips; {len(failed)} removals failed")
    elif groups.get("weekend-bound"):
        out.append(f"Dry run: would remove {len(groups['weekend-bound'])} weekend-bound drips")
    report = "\n".join(out)
    print(report)
    pts.STATE_DIR.mkdir(parents=True, exist_ok=True)
    (pts.STATE_DIR / f"friday_drips_{now:%Y-%m-%d}.json").write_text(json.dumps(
        {"live": live, "at": now.isoformat(), "incomplete": unmapped or None, "drips": found,
         "removed": [c["history_uuid"] for c in removed], "failed": [c["history_uuid"] for c in failed]},
        indent=1, default=str), encoding="utf-8")
    if slack:
        pts._slack(report)
    return 1 if failed or unmapped else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="report only, delete nothing")
    ap.add_argument("--property", help="one record uuid: remove it from every running drip, ignoring status")
    ap.add_argument("--mark-wrong", help="with --property: also set this phone number to WRONG")
    ap.add_argument("--note", help="with --property: message-board note to leave on the record")
    ap.add_argument("--tags", default=os.environ.get("DRIP_GUARD_TAGS", "Priority 1"),
                    help="comma-separated tag titles to guard (default: Priority 1)")
    ap.add_argument("--friday", action="store_true",
                    help="Friday prep: classify P1 drips; report only unless --live")
    ap.add_argument("--live", action="store_true", help="with --friday: remove weekend-bound drips")
    ap.add_argument("--slack", action="store_true", help="with --friday: post the report to Slack")
    ap.add_argument("--state", help="JSON file that remembers recent no-drip / phone-ok checks between runs")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    key = os.environ.get("REISIFT_API_KEY", "")
    if not key:
        LOG.error("REISIFT_API_KEY is not set")
        return 2
    if a.friday:
        return run_friday(key, a.live, a.slack)
    if a.property:
        stats = run_one(key, a.property, a.mark_wrong, a.note, a.dry_run)
        LOG.info("Done: %s", stats)
        return 1 if stats["failed"] else 0
    tags = [t.strip() for t in a.tags.split(",") if t.strip()]
    stats = run(key, tags, a.dry_run, a.state)
    LOG.info("Done: %s", {k: v for k, v in stats.items() if k != "unchecked_ids"})
    if unchecked(stats):
        # Fail closed and visible (f5, 2026-12-11; GUARDFIRST, 2026-12-16): any check that did not run turns
        # the job red and names what was not checked. The next 5-minute run starts with those.
        LOG.error("guard INCOMPLETE: %s", {k: stats.get(k) for k in ("deferred", "unread", "search_failed", "no_tags",
                                                                     "hold_unread", "untagged_unread", "full_left", "unmatched") if stats.get(k)})
        return 1
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
