"""Weekly Jackson P1 top-up ("prep for Monday").

Why this exists
  Every Monday Rahaf's 5-day blitz starts on a fresh batch of Priority 1 records. Getting that
  batch ready was a hand-run routine (see memory note jackson-weekly-topup-routine): pick the next
  rung's list, pull unassigned/no-status records, assign them to Rahaf, tag `Batch YYYY-MM-DD` plus
  one `SMS Line A-K`, set the owner's primary phone to the best Dial First/Second mobile, and point
  presets 01/02 at the new list and Batch tag. am-start (pm_text_sender.py) then sets them
  Prospecting at 9:50 Central, which starts the drip.

Modes
  python src/weekly_topup.py plan                    # dry run: what Monday's batch would be
  python src/weekly_topup.py plan --batch-date 2026-11-02 --target 72 --slack
  python src/weekly_topup.py apply                   # same plan, still writes nothing without --live
  python src/weekly_topup.py apply --live --only-between 18:00-20:00 --slack
  python src/weekly_topup.py validate --slack        # Friday: re-read the batch, write the readiness marker
  python src/weekly_topup.py apply --uuids-file batch.csv --batch-date 2026-11-02   # exactly a reviewed batch

Env: REISIFT_API_KEY; SLACK_WEBHOOK_URL / GOOGLE_CHAT_WEBHOOK_URL for --slack.

Safety rules
  - `plan`, and `apply` without --live, write nothing to DataSift.
  - `apply --live` refuses if that Monday's Batch tag already exists (a rerun would pick a second
    batch); pass --force only after checking what the first run did.
  - The report opens with a warning when that Batch tag already exists, dry runs included, so a
    plan can't look like a batch still waiting to be written.
  - Every write is logged to output/account_backups/topup_write_{date}.json, even on a crash.
  - Status is never set here; am-start owns the status flip (it starts the drip).
  - Suppression is owner-level: a decline, an active lead, a do-not-contact tag or a DNC/opt-out
    on ANY of the owner's properties (matched by owner, name + mailing address, or any phone) keeps
    every one of their properties out. So do Entity Owner / Entity Classification Hold, known equity
    under 30% (unknown equity is kept), and a sale in the last 365 days.
  - `--uuids-file` (a CSV with property_uuid and line columns, in order) pins the batch to exactly
    those records. Each is re-checked; one that fails drops out and nothing is added in its place.
  - `validate` re-reads every record carrying that Monday's Batch tag (not the runner's plan file, so
    a Sunday dry run can't swap in a different batch) and writes output/pm_texts/topup_ready_{date}.json.
    Monday's am-start launches only the records listed there, and nothing when the file is
    missing or not ok, so any failed Friday step means no Monday launch.
"""
from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pm_text_sender as pts  # noqa: E402
from pm_text_sender import (  # noqa: E402
    CALLER_EMAIL, CALLER_USER_UUID, DEEP_PROSPECTING_TAG, DP_REVIEW_TAG, POST_SEQ_HOLD_TAG, PRESET_01_TITLE, STATE_DIR, STOP_REVIEW_TAG, Sift, _all_phones,
    _best_primary, _env, is_send_day, _google_chat, _in_window, _slack, _tag_key, ct_now, drip_rows, enroll_block, is_hold_tag, load_day,
    record_stop, review_tags_problem, PAUSED_LINES, line_capacity, MAX_PER_LINE, CAP_MARGIN, REOPEN_TAG,
)
import top_leads_score  # noqa: E402

PRESET_01_UUID = "4881671f-526c-440f-add2-97564c89d069"
P1_TAG = "Priority 1"
LIST_PREFIX = "Jackson - Priority 1 - "
# P1 rung lists. The batch takes the highest Top Leads score first across every rung (Kaycie
# 2026-11-13, top_leads_score.py); a record's lowest doors-per-deal rung breaks ties (the order used
# from 2026-11-07). Rungs already in presets 01/02 get no head start.
# No rungs defined by age, income or credit (CEO-1217-SRCQUAL, 2026-12-17): "Senior + Vacant" and
# "Bad Credit + Out-of-State" were removed. Their DataSift lists are untouched; the top-up just stops searching them.
_RUNGS = [
    "Out-of-State + Vacant - 12.3 doors per deal",
    "Free & Clear + Out-of-State + Vacant - 10.7 doors per deal",
    "Free & Clear + Vacant - 18.9 doors per deal",
    "High Equity + Vacant - 19.9 doors per deal",
    "Absentee + High Equity + Vacant - 19.4 doors per deal",
    "Absentee + Vacant - 23.8 doors per deal",
    # Added 2026-11-06 (Kaycie): non-Vacant P1 rungs that still have phoned, unworked records.
    "Estate Sale - 13.9 doors per deal",
    # Added 2026-11-13 (Kaycie): the two foreclosure rungs the top-up never searched.
    "Absentee + Notice of Default - 1.7 doors per deal",
    "Notice of Default - 7.1 doors per deal",
]


def doors_per_deal(rung: str) -> float:
    m = re.search(r"([\d.]+) doors per deal", rung)
    return float(m.group(1)) if m else float("inf")


RUNGS = sorted(_RUNGS, key=doors_per_deal)
DEFAULT_TARGET = 150                 # 14 per line on Lines A-K (approved 2026-11-06; was 45 from 2026-10-27)
LINES = tuple("ABCDEFGHIJK")       # even round-robin (F-K added 2026-11-06; D/E ran a light 8-each first week on 10/26)
LINE_CAP = line_capacity(0, 0, 0)    # new records per SMS line per Monday = am-start's own room: 9 at MAX_PER_LINE 20 (was 14 at 30)
# Lines that take new records this week. A paused line's share is dropped, not spread over the others
# (C-suite 2026-12-02: no extra volume elsewhere to compensate), so the target shrinks with it.
OPEN_LINES = tuple(x for x in LINES if f"SMS Line {x}" not in PAUSED_LINES)
MAIL_ONLY_TAG = "Mail Only"
# Ty, Oct 13 workshop [01:49:57]: every probate/obituary record goes to deep prospecting, never
# straight to calling (5% contact on the decedent's numbers vs 60-70% once heirs are found).
DECEASED_TAGS = ("Obituary", "Probate", "Pre-Probate/Deceased")
# Obituary records obituary_dp.py has researched and Kaycie has cleared ("DP Researched", no "DP
# Review" / "Deep Prospecting": no obituary confirmed, or a co-owner/relative died and the owner is
# alive) are callable like P1 (Kaycie 2026-11-15). They come from the P1-neighborhood obituary list,
# which never carries the Priority 1 tag, as one extra source after the rungs.
OBIT_LIST = "83c72451-32c7-4be6-a596-7ed23cf9adb1"   # Jackson - Obituary - P1 Neighborhoods
OBIT_SOURCE = "Obituary P1 - DP cleared"
DP_RESEARCHED_TAG = "DP Researched"
TAG_CHUNK = 50
BACKUP_DIR = STATE_DIR.parent / "account_backups"
MIN_EQUITY = 30.0                    # known equity below this is suppressed; unknown equity is kept
RECENT_SOLD_DAYS = 365               # a sale this recent means the owner on file may be stale
SUPPRESS_TAGS = ("Do Not Market", "ZZ STOP GO", "Entity Owner", "Entity Classification Hold", "Sold", "recently sold", "Negative Equity")
# Statuses on ANY of the owner's properties that keep the owner out of a new batch.
DECLINE_STATUSES = ("not_interested", "Dead Lead", "lost_deal")
ACTIVE_STATUSES = ("new_lead", "No Contact New Lead", "Cold Lead", "Warm Lead", "Hot Lead", "Ghosting Lead",
                   "prospecting", "under_contract", "closed", "Deep Prospecting")
OWNER_BLOCK_TAGS = ("Do Not Market", "ZZ STOP GO", STOP_REVIEW_TAG[1], POST_SEQ_HOLD_TAG[1])


def _rows(resp):
    if isinstance(resp, dict):
        return resp.get("results") or resp.get("data") or []
    return resp or []


def next_monday(today: dt.date) -> dt.date:
    return today + dt.timedelta(days=(7 - today.weekday()) % 7 or 7) if today.weekday() else today


def next_start_day(now: dt.datetime) -> dt.date:
    """The send day a batch written/validated now would start on (CEO-1214-WKDAY): today when it is a
    send day and am-start (9:50 CT) hasn't run yet (before 9:40), else the next send day. A Friday-evening
    run therefore still targets Monday (Tuesday when Monday is a holiday)."""
    d = now.date()
    if is_send_day(d) and (now.hour, now.minute) < (9, 40):
        return d
    d += dt.timedelta(days=1)
    while not is_send_day(d):
        d += dt.timedelta(days=1)
    return d


def line_plan(n: int) -> list[str]:
    return [OPEN_LINES[i % len(OPEN_LINES)] for i in range(n)]


def _d10(n) -> str:
    return re.sub(r"\D", "", str(n or ""))[-10:]


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", str(s or "").lower())).strip()


def owner_key(o: dict) -> str | None:
    """Name + mailing street + ZIP, to match one owner filed under different owner uuids."""
    a = (o or {}).get("address") or {}
    nm = _norm(f"{o.get('first_name') or ''} {o.get('last_name') or ''} {o.get('company') or ''}")
    st = _norm(a.get("street"))
    return f"{nm}|{st}|{str(a.get('zip5') or a.get('postal_code') or '')[:5]}" if nm and st else None


def suppress_reason(d: dict, today: dt.date | None = None) -> str | None:
    """Why this record must never be enrolled (whatever its assignment), or None.
    Unknown equity and an unknown sale date are kept, never dropped."""
    o = d.get("owner") or {}
    keys = {_tag_key(t) for t in d.get("tags") or []}
    for t in SUPPRESS_TAGS:
        if _tag_key(t) in keys:
            return f"tagged {t!r}"
    if o.get("deceased"):
        return "owner flagged deceased"
    if any(so.get("dnc") or so.get("opt_out") for so in d.get("secondary_owners") or []):
        return "secondary owner dnc/opt_out"
    for n, ph in _all_phones(d).items():
        if any("litig" in str(t).lower() for t in ph.get("tags") or []):
            return f"litigator tag on ...{_d10(n)[-4:]}"
    try:
        eq = float(d["equity_percent"]) if d.get("equity_percent") not in (None, "") else None
    except (TypeError, ValueError):
        eq = None
    if eq is not None and eq < MIN_EQUITY:
        return f"equity {eq:.1f}% < {MIN_EQUITY:.0f}%"
    try:
        sold = dt.date.fromisoformat(str(d.get("last_sold"))[:10]) if d.get("last_sold") else None
    except ValueError:
        sold = None
    if sold and ((today or ct_now().date()) - sold).days <= RECENT_SOLD_DAYS:
        return f"sold {sold} (within {RECENT_SOLD_DAYS} days)"
    return None


class OwnerIndex:
    """Who must not get a new batch because of ANOTHER property: built from every record in the
    account with a decline or active status, an owner block tag, or an owner DNC/opt-out flag, keyed
    by owner uuid (secondary owners too), name + mailing address, and every phone on the record."""

    def __init__(self, api: Sift):
        self.by_owner, self.by_key, self.by_phone = defaultdict(set), defaultdict(set), defaultdict(set)
        self.unreadable = 0
        tag_by_key = {_tag_key(t): u for t, u in tag_uuids(api).items() if t}
        labels: dict[str, set] = defaultdict(set)
        searches = [(f"declined ({s})", {"any_property_status": [s]}) for s in DECLINE_STATUSES]
        searches += [(f"active ({s})", {"any_property_status": [s]}) for s in ACTIVE_STATUSES]
        searches += [(f"tagged {t!r}", {"any_tags": [tag_by_key[_tag_key(t)]]}) for t in OWNER_BLOCK_TAGS
                     if _tag_key(t) in tag_by_key]
        searches += [(f"owner {k}", {k: 1}) for k in ("dnc", "opt_out")]
        for label, must in searches:
            for r in api.search(must):
                labels[r["uuid"]].add(label)
        # Search rows carry one phone; the detail has all of them and the secondary owners.
        for u, labs in labels.items():
            try:
                d = api.call(f"/api/internal/property/{u}/")
            except RuntimeError:
                self.unreadable += 1
                continue
            o = d.get("owner") or {}
            for ow in [o] + list(d.get("secondary_owners") or []):
                if ow.get("uuid"):
                    self.by_owner[ow["uuid"]] |= {(l, u) for l in labs}
            if k := owner_key(o):
                self.by_key[k] |= {(l, u) for l in labs}
            for n in _all_phones(d):
                self.by_phone[_d10(n)] |= {(l, u) for l in labs}

    def save(self, path) -> None:
        """Write the index so the validate step (same job, minutes later) can reuse it instead of
        re-reading ~1,000 records; see load_owner_index()."""
        dump = lambda m: {k: sorted(map(list, v)) for k, v in m.items()}  # noqa: E731
        path.write_text(json.dumps({"built": ct_now().isoformat(), "unreadable": self.unreadable,
                                          "by_owner": dump(self.by_owner), "by_key": dump(self.by_key),
                                          "by_phone": dump(self.by_phone)}), encoding="utf-8")

    @classmethod
    def from_saved(cls, data: dict) -> "OwnerIndex":
        self = cls.__new__(cls)
        load = lambda m: defaultdict(set, {k: {tuple(x) for x in v} for k, v in m.items()})  # noqa: E731
        self.by_owner, self.by_key, self.by_phone = load(data["by_owner"]), load(data["by_key"]), load(data["by_phone"])
        self.unreadable = data.get("unreadable", 0)
        return self

    def block(self, uuid: str, d: dict) -> str | None:
        """Why this owner is held because of another property, or None."""
        o = d.get("owner") or {}
        hits = set(self.by_owner.get(o.get("uuid"), ())) if o.get("uuid") else set()
        if k := owner_key(o):
            hits |= self.by_key.get(k, set())
        for n in _all_phones(d):
            hits |= self.by_phone.get(_d10(n), set())
        hits = sorted({l for l, pu in hits if pu != uuid})
        return f"owner-level: {', '.join(hits)} on another property" if hits else None


INDEX_MAX_AGE = dt.timedelta(hours=3)  # apply -> validate in one Friday job is well under this


def index_path(batch_date: str):
    return STATE_DIR / f"owner_index_{batch_date}.json"


def load_owner_index(batch_date: str, now: dt.datetime | None = None) -> OwnerIndex | None:
    """The index the apply step saved for this batch, if it was built in the last INDEX_MAX_AGE.
    Anything missing, unreadable or stale means None, and validate rebuilds it from DataSift."""
    try:
        data = json.loads(index_path(batch_date).read_text(encoding="utf-8"))
        age = (now or ct_now()) - dt.datetime.fromisoformat(data["built"])
        if dt.timedelta(0) <= age <= INDEX_MAX_AGE:
            return OwnerIndex.from_saved(data)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def dp_cleared(tags: list[str]) -> bool:
    """Researched by obituary_dp.py and released by Kaycie: no heir case, nothing awaiting review."""
    return DP_RESEARCHED_TAG in tags and DP_REVIEW_TAG[1] not in tags and DEEP_PROSPECTING_TAG[1] not in tags


def skip_reason(d: dict) -> str | None:
    """Why a property detail can't go into the batch, or None if it can (phone checked separately)."""
    tags = [t if isinstance(t, str) else (t.get("title") or "") for t in (d.get("tags") or [])]
    o = d.get("owner") or {}
    if enroll_block(d):
        return "excluded (STOP review / post-sequence hold / no direct outreach)"
    if d.get("assigned_to"):
        return "assigned"
    if d.get("status"):
        return "has status"
    if "Mail Only" in tags:
        return "already Mail Only"
    if any(t in DECEASED_TAGS or t.startswith("Obit ") for t in tags) and not (
            dp_cleared(tags) and not any(t in ("Probate", "Pre-Probate/Deceased") for t in tags)):
        return "probate/obituary (deep prospecting)"
    if any(t.startswith("Batch ") or t.startswith("SMS Line") for t in tags):
        return "batch/line tag"
    if o.get("type") != "person":
        return "not person"
    if not (o.get("first_name") or "").strip():
        return "no first name"
    if o.get("dnc") or o.get("opt_out"):
        return "dnc/opt_out"
    if (d.get("sms_attempts") or 0) or (d.get("predictivecall_attempts") or 0):
        return "prior text/dialer attempts"
    return suppress_reason(d)


def load_presets(api: Sift) -> tuple[dict, dict]:
    presets = _rows(api.call("/api/internal/filter-preset/?limit=500"))
    p01 = [p for p in presets if p.get("uuid") == PRESET_01_UUID]
    if not p01 or not (p01[0].get("title") or "").startswith(PRESET_01_TITLE):
        sys.exit(f"Preset 01 ({PRESET_01_UUID}) not found or renamed")
    p01 = p01[0]
    p02 = [p for p in presets if (p.get("title") or "").startswith("02.") and p.get("folder") == p01.get("folder")]
    if len(p02) != 1:
        sys.exit(f"Expected one '02.' preset in preset 01's folder, found {len(p02)}")
    return p01, p02[0]


def load_pinned(path: str) -> dict:
    """{property_uuid: line} in file order, from a reviewed batch CSV (property_uuid, line columns)."""
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    pinned = {r["property_uuid"].strip(): r["line"].strip().upper() for r in rows if (r.get("property_uuid") or "").strip()}
    if len(pinned) != len(rows) or any(ln not in OPEN_LINES for ln in pinned.values()):
        sys.exit(f"{path}: every row needs a unique property_uuid and a line in {OPEN_LINES} (paused lines take no new records)")
    return pinned


# ------------------------------------------------------------------ national batch (CEO-1213-ACT/QUAL)
# Monday 12-14 onward: the batch is exactly the records on 98's qualified list and 75's preserve list
# (CEO-1213-QUAL; files of property uuids), each re-checked here against every seller protection,
# then put on a line by the area code of the number we will text: local lines first, then 816, then
# any line. 18 new records per line per week = one 5-day drip text a day each, with CAP_MARGIN (2)
# left for replies and follow-ups (e8 12-13). Lines come from the account (line_registry.py).
NATL_LINE_CAP = MAX_PER_LINE - CAP_MARGIN
NATL_OVERFLOW_AREA = "816"
NATL_GUARD_TAG = "NATL Cohort"   # in DRIP_GUARD_TAGS (both workflows) since 6900fe5
NATL_STATUSES_OK = (None, "", "Exhausted")   # Exhausted is cleared on apply so Prospecting fires the drip
# Enrollment order when lines run short (e8 12-13 ladder): (state, county words) in rank order.
NATL_LADDER = [("TX", ("harris",)), ("OH", ("cuyahoga",)), ("OK", ("oklahoma", "cleveland", "canadian", "logan",
               "pottawatomie", "grady", "mcclain", "lincoln", "kingfisher")), ("WI", ("milwaukee",)),
               ("IL", ("st. clair", "saint clair", "st clair")), ("IN", ("st. joseph", "saint joseph", "st joseph")),
               ("NM", ("bernalillo", "sandoval")), ("OH", ("stark",)),
               ("MO", ("jackson", "clay", "platte", "cass")), ("KS", ("johnson", "wyandotte")), ("OK", ("tulsa",))]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def load_uuid_files(paths: list[str]) -> list[str]:
    """Property uuids from each file in order (any format: one per line, CSV or JSON), de-duplicated."""
    out, seen = [], set()
    for path in paths:
        with open(path, encoding="utf-8") as f:
            for u in UUID_RE.findall(f.read().lower()):
                if u not in seen:
                    seen.add(u)
                    out.append(u)
    return out


def ladder_rank(d: dict) -> int:
    a = d.get("address") or {}
    st, county = (a.get("state") or "").upper(), (a.get("county") or "").lower()
    for i, (s_, words) in enumerate(NATL_LADDER):
        if st == s_ and any(w in county for w in words):
            return i
    return len(NATL_LADDER)


def national_skip_reason(d: dict) -> str | None:
    """Seller protections + what the 5-day text needs; no geographic or other discretionary filter
    beyond FL (Kaycie 12-13) and the CEO's current SUPPRESS_TAGS/equity policy (suppress_reason)."""
    tags = [t if isinstance(t, str) else (t.get("title") or "") for t in (d.get("tags") or [])]
    o = d.get("owner") or {}
    st = d.get("status"); st = st.get("title") if isinstance(st, dict) else st
    if enroll_block(d):
        return "excluded (STOP review / HOLD / post-sequence hold / no direct outreach)"
    if o.get("deceased"):
        return "owner flagged deceased (heir/DP route)"
    if any(t in DECEASED_TAGS or t.startswith("Obit ") for t in tags) and not (
            dp_cleared(tags) and not any(t in ("Probate", "Pre-Probate/Deceased") for t in tags)):
        return "probate/obituary (deep prospecting)"
    if ((d.get("address") or {}).get("state") or "").upper() == "FL":
        return "FL (no FL enrollment)"
    if (st or None) not in NATL_STATUSES_OK:
        return f"status {st}"
    if o.get("type") != "person":
        return "not person"
    if not (o.get("first_name") or "").strip():
        return "no first name"
    if o.get("dnc") or o.get("opt_out"):
        return "dnc/opt_out"
    if "Mail Only" in tags:
        return "already Mail Only"
    return suppress_reason(d)


def assign_lines(recs: list[dict], lines: dict[str, dict], cap: int = NATL_LINE_CAP,
                 overflow_area: str = NATL_OVERFLOW_AREA) -> tuple[list[dict], list[dict]]:
    """Put each record (in order) on the least-loaded line of its own area code, else the overflow
    area, else any line with room. Returns (assigned, no_room). `lines` = {tag: {"area": ...}}."""
    load = Counter()
    by_area = defaultdict(list)
    for tag, v in sorted(lines.items()):
        by_area[AREA_GROUPS.get(v["area"], v["area"])].append(tag)
    every = sorted(lines)
    done, short = [], []
    for rec in recs:
        area = re.sub(r"\D", "", rec.get("best_phone") or "")[-10:][:3]
        area = AREA_GROUPS.get(area, area)
        pick = None
        for pool in (by_area.get(area, []), by_area.get(overflow_area, []), every):
            room = [t for t in pool if load[t] < cap]
            if room:
                pick = min(room, key=lambda t: (load[t], t))
                break
        if not pick:
            short.append(rec)
            continue
        load[pick] += 1
        rec["line"] = pick[len("SMS Line "):]
        rec["local"] = AREA_GROUPS.get(lines[pick]["area"], lines[pick]["area"]) == area
        done.append(rec)
    return done, short


def registry_hit(registry, d: dict, uuid: str) -> str | None:
    """f5's master suppression registry (local, hashed numbers): any active entry on any phone of the
    record, its owner or the property excludes this record only (e8 12-13: isolate per record)."""
    if registry is None:
        return None
    o = d.get("owner") or {}
    numbers = [n for n in _all_phones(d)] or [None]
    for n in numbers:
        dec = registry.check(digits(n) if n else None, owner_uuid=o.get("uuid"), property_uuid=uuid)
        if dec:
            return f"suppression registry ({dec.reason.split(':')[0]})"
    return None


# CEO market rules (e8 relay 12-13 18:10 MT): (state, county word) -> which records may enroll.
NATL_PRESERVE_ONLY = [("OK", "tulsa"), ("MO", "clay"), ("MO", "platte"), ("MO", "cass"), ("NM", "bernalillo")]
NATL_ESTATE_ONLY = [("MO", "jackson")]
NATL_NONE = [("NM", "sandoval")]
NATL_NO_LINE_AREAS = {"505"}
# Area codes that overlay one market count as local to each other (Houston: 713/832/281/346).
AREA_GROUPS = {a: "713" for a in ("713", "832", "281", "346")}


def market_rule(d: dict, uuid: str, preserved: set[str], estate: set[str]) -> str | None:
    a = d.get("address") or {}
    st, county = (a.get("state") or "").upper(), (a.get("county") or "").lower()
    hit = lambda rules: any(st == s_ and w in county for s_, w in rules)  # noqa: E731
    if hit(NATL_NONE):
        return "market rule: no new enrollment (Sandoval)"
    if hit(NATL_PRESERVE_ONLY) and uuid not in preserved:
        return "market rule: existing opportunities only (not on 75's preserve list)"
    if hit(NATL_ESTATE_ONLY) and uuid not in preserved and uuid not in estate:
        return "market rule: Jackson estate/obituary niche only"
    return None


def plan_national(api: Sift, uuids: list[str], lines: dict[str, dict], idx: OwnerIndex,
                  blocked_numbers: set[str] | None = None, registry=None,
                  preserved: set[str] | None = None, estate: set[str] | None = None,
                  order: dict[str, float] | None = None) -> dict:
    """`order`: optional within-group rank per uuid (lower first; e8 12-13: 98's score within a cohort,
    75's reason ladder for preserve records). Missing uuids go after ranked ones, in list order."""
    """Same shape as plan(): eligible (with line), mail_only, skipped counts. No rungs, no presets change."""
    blocked_numbers = blocked_numbers or set()
    skipped, cands = Counter(), []
    for i, u in enumerate(uuids):
        try:
            d = api.call(f"/api/internal/property/{u}/")
        except RuntimeError as e:
            skipped["record no longer exists" if "HTTP 404" in str(e) else "record unreadable"] += 1
            continue
        if why := national_skip_reason(d) or (market_rule(d, u, preserved, estate or set())
                                                if preserved is not None else None):
            skipped[why] += 1
            continue
        # CEO 12-13 18:34 MT: fresh qualified probate/obituary records start ahead of backlog, then ladder order.
        cands.append((0 if u in (estate or ()) else 1, ladder_rank(d), (order or {}).get(u, float("inf")), i, u, d))
    cands.sort(key=lambda t: t[:4])
    eligible, mail_only = [], []
    for _fresh, _rank, _ord, _i, u, d in cands:
        why = idx.block(u, d)
        if not why:
            stop = record_stop(api, u, d)
            if stop["hold"]:
                why = "STOP policy hold"
        if not why:
            try:
                hist = drip_rows(api, u)
                why = "running drip" if any(h.get("status") == "running" for h in hist) else None
            except RuntimeError:
                hist, why = [], "drip history unreadable"
        o = d.get("owner") or {}
        best = _best_primary({p["number"]: p for p in (o.get("phones") or [])})
        if not why and best and digits(best) in blocked_numbers:
            why = "number blocked in f5's suppression registry"
        if not why:
            why = registry_hit(registry, d, u)
        if why:
            skipped[why] += 1
            continue
        addr = d.get("address") or {}
        rec = {"uuid": u, "rung": f"{addr.get('state')}/{addr.get('county')}", "score": None, "signals": [],
               "owner_uuid": o.get("uuid"), "name": f"{o.get('first_name') or ''} {o.get('last_name') or ''}".strip(),
               "address": addr.get("street"), "best_phone": best, "current_primary": o.get("primary_phone"),
               "status": (d.get("status") or {}).get("title") if isinstance(d.get("status"), dict) else d.get("status"),
               "reopen": bool(hist),
               "old_tags": [t if isinstance(t, str) else (t.get("title") or "") for t in (d.get("tags") or [])
                            if (t if isinstance(t, str) else (t.get("title") or "")).startswith(("SMS Line ", "Batch "))]}
        if best and any(e["best_phone"] == best or (rec["owner_uuid"] and e["owner_uuid"] == rec["owner_uuid"]) for e in eligible):
            skipped["owner or number already in batch"] += 1
        elif best:
            eligible.append(rec)
        else:
            skipped["no eligible mobile (First/Second/unscored/Third)"] += 1
    eligible, short = assign_lines(eligible, {t: v for t, v in lines.items() if v["area"] not in NATL_NO_LINE_AREAS})
    if short:
        skipped["no line room this week (next Monday)"] = len(short)
    for rec in eligible:
        cur = rec["current_primary"]
        cur = cur.get("number") if isinstance(cur, dict) else cur
        rec["primary_change"] = str(cur or "")[-10:] != str(rec["best_phone"])[-10:]
    return {"preset_01": None, "preset_02": None, "p1_tag": None, "rungs_used": [], "rungs_added": [],
            "rungs_added_uuids": [], "rungs_missing": [], "pool_by_rung": {"national lists": len(uuids)},
            "eligible": eligible, "mail_only": mail_only, "skipped": dict(skipped), "pinned": True,
            "national": True, "short": [r["uuid"] for r in short], "index_unreadable": idx.unreadable}


def plan(api: Sift, target: int, pinned: dict | None = None, idx: OwnerIndex | None = None) -> dict:
    """With `pinned` ({uuid: line}), take exactly those records on those lines, in that order: each
    still goes through every check, and one that fails or isn't in a P1 rung just drops out."""
    p01, p02 = load_presets(api)
    lists = {(l.get("title") or l.get("name") or ""): l for l in _rows(api.call("/api/internal/list/?limit=999"))}
    used_uuids = set(p01["filters"]["must"].get("any_lists") or [])

    rungs, missing = [], []
    for r in RUNGS:
        lst = lists.get(LIST_PREFIX + r)
        if not lst:
            missing.append(r)
            continue
        rungs.append({"name": r, "uuid": lst["uuid"], "count": lst.get("properties_count") or lst.get("count"),
                      "used": lst["uuid"] in used_uuids})
    used = [r for r in rungs if r["used"]]

    tags = _rows(api.call("/api/internal/tag/?offset=0&limit=10000&ordering=title"))
    p1_uuid = next((t["uuid"] for t in tags if t.get("title") == P1_TAG), None)
    if not p1_uuid:
        sys.exit(f"Tag '{P1_TAG}' not found")

    base = copy.deepcopy(p01["filters"]["must"])
    for k in ("any_tags", "assigned_to", "predictivecall_attempts"):
        base.pop(k, None)
    base["phone"] = 1
    # P1's review tags stay out of the search even before preset 01 carries them; skip_reason()
    # checks each detail again.
    never = base.setdefault("must_not", {}).setdefault("any_tags", [])
    never += [u for u, _ in (STOP_REVIEW_TAG, POST_SEQ_HOLD_TAG) if u not in never]
    # Holding cohorts ("HOLD ...") stay out of the search too; enroll_block() re-checks each detail.
    never += [t["uuid"] for t in tags if is_hold_tag(t.get("title")) and t.get("uuid") and t["uuid"] not in never]

    # Cleared obituary records: last source, so a P1 rung wins a tie. Same base filters, but searched
    # on the obituary list + "DP Researched" instead of a rung list + Priority 1; skip_reason()
    # re-checks that nothing is awaiting review or tagged Deep Prospecting.
    by_title = {t.get("title"): t["uuid"] for t in tags}
    if researched := by_title.get(DP_RESEARCHED_TAG):
        held = [by_title[t] for t in (DP_REVIEW_TAG[1], DEEP_PROSPECTING_TAG[1]) if t in by_title]
        must = copy.deepcopy(base)
        must["must_not"]["any_tags"] = never + [u for u in held if u not in never]
        must.update(any_lists=[OBIT_LIST], any_tags=[researched])
        rungs.append({"name": OBIT_SOURCE, "uuid": OBIT_LIST, "count": None, "used": OBIT_LIST in used_uuids,
                      "must": must})

    # Every rung is searched; a record belongs to its lowest doors-per-deal rung (RUNGS is sorted).
    idx = idx or OwnerIndex(api)
    if pinned is not None:
        target = len(pinned)
    eligible, mail_only, skipped, seen, pool_by_rung = [], [], Counter(), set(), {}
    cands = []  # (uuid, rung, rung position) in doors-per-deal order
    for pos, r in enumerate(rungs):
        must = r.get("must") or dict(base, any_lists=[r["uuid"]], any_tags=[p1_uuid])
        # Search rows don't carry assigned_to/status reliably; skip_reason() checks the detail.
        rows = api.search(must)
        pool_by_rung[r["name"]] = len(rows)
        for row in rows:
            u = row["uuid"]
            if u in seen or (pinned is not None and u not in pinned):
                continue
            seen.add(u)
            cands.append((u, r, pos))

    # Score every candidate that passes the record-level checks, then walk them highest score first
    # (ties: lowest doors-per-deal rung, then search order) through the costlier owner/drip checks.
    scored = []
    for i, (u, r, pos) in enumerate(cands):
        try:
            d = api.call(f"/api/internal/property/{u}/")
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
            skipped["record no longer exists"] += 1
            continue
        if why := skip_reason(d):
            skipped[why] += 1
            continue
        s = top_leads_score.score(d)
        scored.append((-s["score"], pos, i, u, r, d, s))
    scored.sort(key=lambda t: t[:3])

    took_by_rung = Counter()
    for _neg, _pos, _i, u, r, d, s in scored:
        if len(eligible) >= target:
            break
        why = idx.block(u, d)
        if not why:
            stop = record_stop(api, u, d)
            if stop["hold"]:
                why = "STOP policy hold"
        if not why:
            try:
                why = "has drip history" if drip_rows(api, u) else None
            except RuntimeError:
                why = "drip history unreadable"
        if why:
            skipped[why] += 1
            continue
        o = d.get("owner") or {}
        addr = d.get("address")
        rec = {"uuid": u, "rung": r["name"], "score": s["score"], "signals": s["signals"],
               "owner_uuid": o.get("uuid"),
               "name": f"{o.get('first_name') or ''} {o.get('last_name') or ''}".strip(),
               "address": addr.get("street") if isinstance(addr, dict) else addr,
               "best_phone": _best_primary({p["number"]: p for p in (o.get("phones") or [])}),
               "current_primary": o.get("primary_phone")}
        if rec["best_phone"] and any(e["best_phone"] == rec["best_phone"] or (rec["owner_uuid"] and e["owner_uuid"] == rec["owner_uuid"]) for e in eligible):
            skipped["owner or number already in batch"] += 1
        elif rec["best_phone"]:
            eligible.append(rec)
            took_by_rung[r["uuid"]] += 1
        else:
            mail_only.append(rec)
    # A rung not yet in presets 01/02 is added once it supplies a record.
    added = [r for r in rungs if not r["used"] and took_by_rung[r["uuid"]]]

    if pinned is None:
        for rec, ln in zip(eligible, line_plan(len(eligible))):
            rec["line"] = ln
    else:
        order = list(pinned)
        eligible.sort(key=lambda rec: order.index(rec["uuid"]))
        for rec in eligible:
            rec["line"] = pinned[rec["uuid"]]
        if missing_pinned := [u for u in pinned if u not in seen]:
            skipped["pinned record not in a P1 rung search"] = len(missing_pinned)
        if mail_only:  # a pinned record that lost its phone is held, not moved to Mail Only
            skipped["pinned record has no usable phone"] = len(mail_only)
            mail_only = []
    for rec in eligible:
        cur = rec["current_primary"]
        cur = cur.get("number") if isinstance(cur, dict) else cur
        rec["primary_change"] = str(cur or "")[-10:] != str(rec["best_phone"])[-10:]

    return {"preset_01": p01["uuid"], "preset_02": p02["uuid"], "p1_tag": p1_uuid,
            "rungs_used": [r["name"] for r in used], "rungs_added": [r["name"] for r in added],
            "rungs_added_uuids": [r["uuid"] for r in added],
            "rungs_missing": missing, "pool_by_rung": pool_by_rung, "eligible": eligible,
            "mail_only": mail_only, "skipped": dict(skipped), "pinned": pinned is not None,
            "index_unreadable": idx.unreadable}


def report(p: dict, batch_date: str, target: int, live: bool = False, batch_exists: bool = False,
           force: bool = False) -> str:
    el = p["eligible"]
    mode = "LIVE" if live else "DRY RUN, nothing written"
    lines = []
    if batch_exists:  # warn in dry runs too, so a plan can't look like a batch still waiting to be written
        lines.append(f"Batch {batch_date} already exists, " +
                     ("--force is overriding that and writing anyway" if live and force else
                      "a live run would refuse (this week's batch may already be written)"))
    lines += [f"Weekly top-up plan for {batch_date} ({mode}): "
             f"{len(el)} of {target} ready, {len(p['mail_only'])} Mail Only"]
    if len(el) < target:
        lines.append(f"  SHORT by {target - len(el)}: ran out of rungs")
    lines.append("  Rungs already in presets 01/02: " + (", ".join(p["rungs_used"]) or "none"))
    lines.append("  Rungs to add: " + (", ".join(p["rungs_added"]) or "none"))
    if p["rungs_missing"]:
        lines.append("  Lists not found: " + ", ".join(p["rungs_missing"]))
    by_rung = Counter(r["rung"] for r in el)
    for name, n in p["pool_by_rung"].items():
        lines.append(f"    {name}: {n} in list with a phone, taking {by_rung.get(name, 0)}")
    if scores := [r["score"] for r in el if r.get("score") is not None]:
        lines.append(f"  Order: highest Top Leads score first; batch scores {max(scores)} down to {min(scores)} "
                     f"(avg {sum(scores) / len(scores):.1f})")
    lines.append("  Lines: " + ", ".join(f"{k} {v}" for k, v in sorted(Counter(r["line"] for r in el).items())))
    lines.append(f"  Primary phone changes: {sum(r['primary_change'] for r in el)}")
    if p["skipped"]:
        lines.append("  Skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(p["skipped"].items())))
    verb = "Tagging" if live else "Would tag"
    lines.append(f"  {verb} 'Batch {batch_date}', assign to Rahaf, and point presets 01/02 at it.")
    return "\n".join(lines)


def digits(v) -> str:
    if isinstance(v, dict):
        v = v.get("number")
    return "".join(c for c in str(v or "") if c.isdigit())[-10:]


def tag_uuids(api: Sift) -> dict:
    return {t.get("title"): t["uuid"] for t in _rows(api.call("/api/internal/tag/?offset=0&limit=10000&ordering=title"))}


def ensure_tag(api: Sift, title: str) -> str:
    uuid = tag_uuids(api).get(title)
    if uuid:
        return uuid
    api.call("/api/internal/tag/", "POST", {"title": title})
    uuid = tag_uuids(api).get(title)
    if not uuid:
        raise RuntimeError(f"Tag '{title}' was not created")
    return uuid


def add_tags(api: Sift, uuids: list[str], titles: list[str]) -> int:
    """Tag exactly these properties. The uuids must sit inside query.must: a top-level
    `properties` key is ignored and the tag then lands on every record in the account."""
    n = 0
    for i in range(0, len(uuids), TAG_CHUNK):
        chunk = uuids[i:i + TAG_CHUNK]
        body = {"query": {"must": {"properties": chunk}, "ordering": ["-list_count"]}, "tags": titles}
        assert body["query"]["must"]["properties"] == chunk
        r = api.call("/api/internal/property/add-tags/", "POST", body)
        n += (r or {}).get("count", 0) if isinstance(r, dict) else 0
    return n


def check(api: Sift, rec: dict, batch_title: str, d: dict | None = None) -> list[str]:
    d = d or api.call(f"/api/internal/property/{rec['uuid']}/")
    tags = [t if isinstance(t, str) else t.get("title") for t in (d.get("tags") or [])]
    lines = [t for t in tags if t and t.startswith("SMS Line")]
    a = d.get("assigned_to")
    a = a.get("uuid") if isinstance(a, dict) else a
    problems = []
    if a != CALLER_USER_UUID:
        problems.append(f"assigned_to={a}")
    if batch_title not in tags:
        problems.append("no batch tag")
    if lines != [f"SMS Line {rec['line']}"]:
        problems.append(f"line tags={lines}")
    if digits((d.get("owner") or {}).get("primary_phone")) != digits(rec["best_phone"]):
        problems.append(f"primary={(d.get('owner') or {}).get('primary_phone')}")
    if d.get("status"):
        problems.append(f"status={d.get('status')}")
    return problems


def apply(api: Sift, p: dict, batch_date: str, force: bool = False) -> str:
    """Write the plan to DataSift. Returns a summary line block for Slack."""
    batch_title = f"Batch {batch_date}"
    el, mail = p["eligible"], p["mail_only"]
    per_line = Counter(r["line"] for r in el)
    cap = NATL_LINE_CAP if p.get("national") else LINE_CAP
    if max(per_line.values(), default=0) > cap:
        raise RuntimeError(f"Line load {dict(per_line)} exceeds {cap}/line; add a line or lower --target")
    if p.get("index_unreadable"):
        raise RuntimeError(f"{p['index_unreadable']} records behind the owner-level check were unreadable")
    if batch_title in tag_uuids(api) and not force:
        raise RuntimeError(f"Tag '{batch_title}' already exists: this week's batch may already be written "
                           "(rerun with --force only after checking)")

    log = {"batch_date": batch_date, "started": ct_now().isoformat(), "assigned": [], "primary": [],
           "tagged": {}, "mail_only": [], "presets": {}, "errors": []}
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    log_path = BACKUP_DIR / f"topup_write_{batch_date}.json"
    try:
        batch_uuid = ensure_tag(api, batch_title)
        log["batch_tag_uuid"] = batch_uuid
        for rec in el:
            try:
                if rec.get("old_tags"):   # a past campaign's line/batch tags: exactly one line tag must remain
                    api.call(f"/api/internal/property/{rec['uuid']}/remove-tags/", "POST", {"tags": rec["old_tags"]})
                    log.setdefault("untagged", []).append({"uuid": rec["uuid"], "tags": rec["old_tags"]})
                if rec.get("status") == "Exhausted":   # Prospecting must be a change to fire the line's sequence
                    api.call(f"/api/internal/property/{rec['uuid']}/status/", "POST", {"status": None})
                    log.setdefault("status_cleared", []).append(rec["uuid"])
                api.call(f"/api/internal/property/{rec['uuid']}/", "PATCH", {"assigned_to": CALLER_USER_UUID})
                log["assigned"].append(rec["uuid"])
                if rec["primary_change"]:
                    api.call(f"/api/internal/owner/{rec['owner_uuid']}/", "PATCH", {"primary_phone": rec["best_phone"]})
                    log["primary"].append({"owner": rec["owner_uuid"], "old": rec["current_primary"],
                                           "new": rec["best_phone"]})
            except Exception as e:  # keep going; the read-back reports the record
                log["errors"].append({"uuid": rec["uuid"], "step": "assign/primary", "error": str(e)})
        for ln in sorted(per_line):
            uu = [r["uuid"] for r in el if r["line"] == ln]
            if uu:
                log["tagged"][ln] = add_tags(api, uu, [batch_title, f"SMS Line {ln}"])
        if p.get("national") and el:   # guarded tag: drip_exit_guard watches status/DNC/HOLD on these records
            log["guard_tag"] = add_tags(api, [r["uuid"] for r in el], [NATL_GUARD_TAG])
        if reopen := [r["uuid"] for r in el if r.get("reopen")]:
            ensure_tag(api, REOPEN_TAG)
            log["reopen"] = add_tags(api, reopen, [REOPEN_TAG])
        if mail:
            ensure_tag(api, MAIL_ONLY_TAG)
            add_tags(api, [r["uuid"] for r in mail], [MAIL_ONLY_TAG])
            log["mail_only"] = [r["uuid"] for r in mail]

        p01, p02 = load_presets(api)
        for pr in ((p01, p02) if not p.get("national") else ()):   # national: Rahaf's P1 presets untouched
            old = copy.deepcopy(pr["filters"])
            filt = copy.deepcopy(pr["filters"])
            filt["must"]["any_tags"] = [batch_uuid]
            lists = filt["must"].setdefault("any_lists", [])
            lists += [u for u in p["rungs_added_uuids"] if u not in lists]
            api.call(f"/api/internal/filter-preset/{pr['uuid']}/", "PATCH", {"filters": filt})
            log["presets"][pr["uuid"]] = {"title": pr.get("title"), "old": old, "new": filt}
    finally:
        log["finished"] = ct_now().isoformat()
        log_path.write_text(json.dumps(log, indent=1, default=str), encoding="utf-8")
        print(f"Write log saved to {log_path}")

    bad = {}
    for rec in el:
        problems = check(api, rec, batch_title)
        if problems:
            bad[rec["uuid"]] = problems
    out = [f"  Wrote: {len(log['assigned'])} assigned, {len(log['primary'])} primary phones, "
           f"{len(log['mail_only'])} Mail Only, presets 01/02 -> {batch_title}"]
    if log["errors"]:
        out.append(f"  WRITE ERRORS on {len(log['errors'])} records, see {log_path.name}")
    out.append(f"  Read-back: {len(el) - len(bad)} of {len(el)} OK" if not bad else
               f"  Read-back PROBLEMS on {len(bad)} of {len(el)}: " +
               "; ".join(f"{u[:8]} {', '.join(v)}" for u, v in list(bad.items())[:8]))
    return "\n".join(out)


def validate(api: Sift, batch_date: str, idx: OwnerIndex | None = None) -> tuple[dict, str]:
    """Re-read every record carrying that Monday's Batch tag and write the readiness marker am-start
    needs. The tag, not a plan file, defines the batch, so a later dry run can't change it.
    A record is ready only if the write landed (assigned, Batch + one line tag, primary = its best
    mobile, no status), the STOP policy allows it, its primary is not DNC, it has no drip history, it
    passes suppress_reason() and the owner-level check, and no other batch record shares its primary
    number or owner. ok=False (Monday launches nothing) when the Batch tag is missing, the exclusion
    tags can't be confirmed, any record can't be read, or no record is ready. An excluded record
    just drops out."""
    batch_title = f"Batch {batch_date}"
    marker = {"ok": False, "batch_date": batch_date, "checked": ct_now().isoformat(), "uuids": [], "lines": {},
              "excluded": {}, "problem": None}
    el, details, unread = [], {}, []
    try:
        batch_uuid = tag_uuids(api).get(batch_title)
        if not batch_uuid:
            marker["problem"] = f"tag {batch_title!r} not found (no batch written)"
        for row in api.search({"any_tags": [batch_uuid]}) if batch_uuid else []:
            u = row["uuid"]
            try:
                d = api.call(f"/api/internal/property/{u}/")
            except RuntimeError as e:
                unread.append(u)
                marker["excluded"][u] = [f"unreadable: {str(e)[:80]}"]
                continue
            tags = [t if isinstance(t, str) else t.get("title") for t in (d.get("tags") or [])]
            lines = [t for t in tags if t and t.startswith("SMS Line ")]
            o = d.get("owner") or {}
            el.append({"uuid": u, "line": lines[0][len("SMS Line "):] if len(lines) == 1 else "?",
                       "owner_uuid": o.get("uuid"),
                       "best_phone": _best_primary({p["number"]: p for p in (o.get("phones") or [])})})
            details[u] = d
        # Fail closed when the exclusion tags can't be confirmed: a renamed tag would match nothing.
        if not marker["problem"]:
            marker["problem"] = review_tags_problem(api)
        idx = idx or OwnerIndex(api)
    except RuntimeError as e:
        marker["problem"] = marker["problem"] or f"batch or owner-level search failed: {str(e)[:80]}"
        idx = None
    numbers, owners = Counter(digits(r.get("best_phone")) for r in el), Counter(r.get("owner_uuid") for r in el)
    for rec in el:
        d = details[rec["uuid"]]
        try:
            problems = check(api, rec, batch_title, d)
            if not rec["best_phone"]:
                problems.append("no eligible mobile (First/Second/unscored/Third)")
            if why := enroll_block(d):
                problems.append(why)
            if (d.get("owner") or {}).get("dnc") or (d.get("owner") or {}).get("opt_out"):
                problems.append("owner dnc/opt_out")
            if why := suppress_reason(d):
                problems.append(why)
            if idx and (why := idx.block(rec["uuid"], d)):
                problems.append(why)
            if rec["best_phone"] and numbers[digits(rec["best_phone"])] > 1:
                problems.append(f"primary ...{digits(rec['best_phone'])[-4:]} is on {numbers[digits(rec['best_phone'])]} batch records")
            if rec.get("owner_uuid") and owners[rec["owner_uuid"]] > 1:
                problems.append(f"owner has {owners[rec['owner_uuid']]} batch records")
            stop = record_stop(api, rec["uuid"], d)
            if stop["hold"]:
                problems.append(f"STOP hold ({stop['why']})")
            if digits((d.get("owner") or {}).get("primary_phone")) in stop["blocked"]:
                problems.append("primary DNC")
            hist = drip_rows(api, rec["uuid"])
            tags_now = [t if isinstance(t, str) else t.get("title") for t in (d.get("tags") or [])]
            if any(h.get("status") == "running" for h in hist):
                problems.append("has a running drip")
            elif hist and REOPEN_TAG not in tags_now:
                problems.append("has drip history")
        except RuntimeError as e:
            unread.append(rec["uuid"])
            problems = [f"unreadable: {str(e)[:80]}"]
        if problems:
            marker["excluded"][rec["uuid"]] = problems
        else:
            marker["uuids"].append(rec["uuid"])
            marker["lines"][rec["uuid"]] = f"SMS Line {rec['line']}"
    per_line = Counter(marker["lines"].values())
    if not marker["problem"]:
        if unread:
            marker["problem"] = f"{len(unread)} records unreadable"
        elif idx and idx.unreadable:
            marker["problem"] = f"{idx.unreadable} records behind the owner-level check unreadable"
        elif max(per_line.values(), default=0) > NATL_LINE_CAP:
            marker["problem"] = f"line load {dict(per_line)} exceeds {NATL_LINE_CAP}"
        elif not marker["uuids"]:
            marker["problem"] = "no record passed validation"
        else:
            # 12-15: am-start died creating a line's gap pattern, a step nothing exercised before 9:50.
            # Rehearse it here, in memory only, for that day's pattern on every line in the batch.
            pattern = pts.gap_pattern(dt.date.fromisoformat(batch_date))
            try:
                bad, writes = pts.rehearse_patterns(api, marker["lines"].values(), pattern)
            except RuntimeError as e:
                bad, writes = {"all lines": f"drips/sequences unreadable: {str(e)[:120]}"}, []
            marker["pattern_rehearsal"] = {"pattern": pattern, "lines": len(per_line), "failed": bad, "would_create": len(writes)}
            if bad:
                marker["problem"] = f"gap pattern {pattern} would fail on " + "; ".join(f"{k}: {v}" for k, v in bad.items())[:400]
    marker["ok"] = not marker["problem"]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"topup_ready_{batch_date}.json").write_text(json.dumps(marker, indent=1), encoding="utf-8")
    head = (f":white_check_mark: Monday {batch_date} preview: {len(marker['uuids'])} records ready to start at 9:50 AM CT"
            if marker["ok"] else f":x: Monday {batch_date} will NOT launch: {marker['problem']}")
    out = [head, "  By line (ceiling; Monday starts fewer if a line has less room): " +
           (", ".join(f"{k[4:]} {v}" for k, v in sorted(per_line.items())) or "none")]
    for u, why in list(marker["excluded"].items())[:15]:
        out.append(f"  EXCLUDED {u[:8]}: {', '.join(why)}")
    return marker, "\n".join(out)


def kpi_week(api: Sift, batch_date: str) -> str:
    """Weekly KPI section for the Mon-Fri before `batch_date` (Slack only)."""
    try:
        import kpi_scorecard
        mon = dt.date.fromisoformat(batch_date) - dt.timedelta(days=7)
        days = {d: load_day(api, d, CALLER_EMAIL) for d in ((mon + dt.timedelta(days=i)).isoformat() for i in range(5))}
        return "\n" + kpi_scorecard.weekly_lines(days, CALLER_EMAIL)
    except Exception as e:
        return f"\n(KPI scorecard failed: {e})"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan", help="dry run: build Monday's batch and report it")
    pa = sub.add_parser("apply", help="build the batch and write it (only with --live)")
    pv = sub.add_parser("validate", help="re-read the written batch and write Monday's readiness marker")
    for s in (pp, pa, pv):
        s.add_argument("--batch-date", help="Monday the batch starts (default: next Monday, Central)")
        s.add_argument("--target", type=int, default=DEFAULT_TARGET)
        s.add_argument("--slack", action="store_true", help="post the report to Slack and Google Chat")
    pa.add_argument("--live", action="store_true", help="actually write to DataSift")
    pa.add_argument("--force", action="store_true", help="write even if this Monday's Batch tag exists")
    for s in (pa, pv):
        s.add_argument("--only-between", help="HH:MM-HH:MM Central; do nothing outside it")
    for s in (pp, pa):
        s.add_argument("--uuids-file", help="CSV (property_uuid, line) of a reviewed batch: take exactly those")
        s.add_argument("--national", help="comma list of files of property uuids (QUAL list, preserve list): "
                                          "the national batch, lines by area code (CEO-1213-ACT/QUAL)")
        s.add_argument("--preserve", help="75's preserve-list file (market rules: preserve-only counties)")
        s.add_argument("--estate", help="file(s) of estate/obituary-cohort uuids (Jackson estate-only rule)")
        s.add_argument("--hold-lines", default="", help="comma list of line tags or last-4s that take no new records")
        s.add_argument("--blocked-numbers-file", help="local file of 10-digit numbers blocked in f5's registry")
        s.add_argument("--registry", help="path to f5's suppression.py; checks data/suppression/registry.json "
                                          "(SUPPRESSION_KEY in env) for every phone/owner/property of each record")
    args = ap.parse_args()

    if getattr(args, "only_between", None) and not _in_window(args.only_between):
        print(f"Outside window {args.only_between} Central (now {ct_now():%H:%M}); skipping.")
        return 0
    live = args.cmd == "apply" and args.live
    api = Sift(_env("REISIFT_API_KEY") or sys.exit("REISIFT_API_KEY missing"))
    batch_date = args.batch_date or next_start_day(ct_now()).isoformat()
    if args.cmd == "validate":
        idx = load_owner_index(batch_date)
        print("Owner-level index: " + ("reused from the apply step" if idx else "rebuilding from DataSift"))
        marker, text = validate(api, batch_date, idx=idx)
        print(text)
        if args.slack:
            _slack(text)
            _google_chat(text)
        return 0 if marker["ok"] else 1
    idx = OwnerIndex(api)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        idx.save(index_path(batch_date))
    except OSError as e:
        print(f"Could not save the owner-level index ({e}); validate will rebuild it.")
    if getattr(args, "national", None):
        import line_registry
        held = {h.strip() if not h.strip().isdigit() else h.strip()[-4:] for h in args.hold_lines.split(",") if h.strip()}
        held |= set(PAUSED_LINES)
        lines = line_registry.usable(line_registry.discover(api), held)
        print("Lines taking new records: " + ", ".join(f"{t[9:]} (...{v['l4']}, {v['area']})" for t, v in sorted(lines.items())))
        blocked = set()
        if args.blocked_numbers_file:
            with open(args.blocked_numbers_file, encoding="utf-8") as f:
                blocked = {digits(x) for x in f.read().split() if len(digits(x)) == 10}
        registry = None
        if args.registry:
            import importlib.util
            spec = importlib.util.spec_from_file_location("suppression", args.registry)
            sup = importlib.util.module_from_spec(spec)
            sys.modules["suppression"] = sup   # dataclasses need the module registered before exec
            spec.loader.exec_module(sup)
            registry = sup.Registry(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                  "data", "suppression", "registry.json"), key=_env("SUPPRESSION_KEY"))
            sup.number_hash("0000000000", registry.key)   # fails here (no plan) if the key is missing
            print(f"Suppression registry: {sum(1 for _ in registry.active())} active entries")
        files = [x.strip() for x in args.national.split(",") if x.strip()]
        preserved = set(load_uuid_files([args.preserve])) if args.preserve else None
        estate = set(load_uuid_files([x for x in (args.estate or "").split(",") if x]))
        p = plan_national(api, load_uuid_files(files + ([args.preserve] if args.preserve else [])), lines, idx,
                          blocked, registry, preserved, estate)
        args.target = len(lines) * NATL_LINE_CAP
    elif args.target > len(OPEN_LINES) * LINE_CAP:
        print(f"Target {args.target} lowered to {len(OPEN_LINES) * LINE_CAP}: {len(OPEN_LINES)} open lines x {LINE_CAP} "
              f"(paused: {', '.join(sorted(PAUSED_LINES)) or 'none'})")
        args.target = len(OPEN_LINES) * LINE_CAP
    if not getattr(args, "national", None):
        p = plan(api, args.target, pinned=load_pinned(args.uuids_file) if args.uuids_file else None, idx=idx)
    exists = f"Batch {batch_date}" in tag_uuids(api)
    text = report(p, batch_date, args.target, live=live, batch_exists=exists,
                  force=getattr(args, "force", False))
    print(text)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out = STATE_DIR / f"topup_plan_{batch_date}.json"
    out.write_text(json.dumps(dict(p, batch_date=batch_date, target=args.target, assignee=CALLER_USER_UUID,
                                   generated=ct_now().isoformat()), indent=1, default=str), encoding="utf-8")
    print(f"Plan saved to {out}")
    rc = 0
    if live:
        try:
            result = apply(api, p, batch_date, force=args.force)
        except Exception as e:
            result, rc = f"  TOP-UP FAILED: {e}", 1
        print(result)
        text += "\n" + result
    if args.slack:
        _slack(text + kpi_week(api, batch_date))
        _google_chat(text)
    return rc


if __name__ == "__main__":
    sys.exit(main())
