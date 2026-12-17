"""Follow-up tracks for sellers who texted back (CEO-1213-MAXTXT D2/D3, 2026-12-13).

A seller who replies positively or neutrally gets the tag "Text OK" from the SMS responder, plus
"SMS Thread <last4>" naming the line the conversation is on. This job (a step of the SMS
auto-responder workflow) then starts that record on ONE native DataSift follow-up drip, sent from
the same line, chosen by the record's status:

  E  engaged, went quiet (status below New Lead)   days 1, 7, 15          texts A, C, B
  W  Warm Lead                                     days 3, 10, 24, 45     texts C, A, D, E, then D/E every 42 days
  WD Warm Lead coming from E (e8 gap a)            days 0, 21             texts D, E, then D/E every 42 days
  C  Cold Lead                                     days 14, 42, 91        texts C, D, E, then D/E every 91 days
  New Lead or later, Not Interested, Dead/Sold:    no track (exits)

Days and texts are 75's (output/revenue_75/2026-12-13/maxtxt_followup_timing_75_to_69.md, RETUNED
DAYS); the wording is the approved S1/S2 text minus the STOP line (CEO-1213-MSG). Enrollment is
native: the job adds the tag "FU <track> <last4>", and that line's sequence (trigger: tag added)
runs the line's drip. Drip delays are calendar days at the enrollment's clock time, so this job only
enrolls on weekdays 10:00-17:00 CT, and only on a start weekday where every step lands Mon-Fri
(start-day alignment, accepted by e8 12-13). The 20-texts-per-line-per-day cap counts these drips
together with the P1 morning-text drips.

Exits: any reply (the responder removes the running drip and the track tag), STOP/DNC, wrong
number, HOLD, Rahaf texting by hand (the responder sees payload.sms.user set on a sent text), and a
status of New Lead or later (drip_exit_guard keeps follow-up drips only on FU_KEEP_STATUSES).
No FL records. Writes happen only when TEXT_OK_LIVE is "true"; otherwise the job prints its plan.

  python src/followup_tracks.py              # plan only (dry run unless TEXT_OK_LIVE=true)
  python src/followup_tracks.py setup --lines 3316,5235   # create tags/drips/sequences (dry unless --live)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pm_text_sender as pts  # noqa: E402

LOG = logging.getLogger("followup_tracks")

TEXT_OK_TAG = "Text OK"
THREAD_TAG_PREFIX = "SMS Thread "
FU_TAG_RE = re.compile(r"^FU (E|W|WD|C) (\d{4})$", re.I)
DRIP_FOLDER = "8047fe0a-dc6e-41f5-9942-b76d6ccf41db"
SEQ_FOLDER = "b8ff56f6-ae03-43a6-8f9e-f781ba3e32c5"

TEXTS = {   # approved S1/S2 wording minus the STOP line (75's file; no edits)
    "A": "Hi {{owner.first_name}}, it's Britney with Bluetail Homes. Following up on {{property.street}}. "
         "What would you want for it if we could close on your timeline?",
    "B": "Hi {{owner.first_name}}, no pressure at all. If selling {{property.street}} ever makes sense, "
         "text me here and I'll make it easy.",
    "C": "Hi {{owner.first_name}}, Britney here. Checking in on {{property.street}}. Anything change on your end?",
    "D": "Hi {{owner.first_name}}, still happy to make you a cash offer on {{property.street}} whenever the timing's right.",
    "E": "Hi {{owner.first_name}}, hope all's well. Want me to put a fresh number together on {{property.street}}?",
}
CYCLE_REPEATS = 8   # D/E repeats after the last step (Warm: 8 x 42 d ~ 11 months; Cold: 8 x 91 d ~ 2 years)

# track -> (days, texts, cycle interval in days or 0)
TRACKS = {
    "E": ([1, 7, 15], ["A", "C", "B"], 0),
    "W": ([3, 10, 24, 45], ["C", "A", "D", "E"], 42),
    "WD": ([0, 21], ["D", "E"], 42),
    "C": ([14, 42, 91], ["C", "D", "E"], 91),
}

E_STATUSES = {None, "", "prospecting", "Exhausted", "Deep Prospecting", "Return Mail", "Auction Date Passed"}
FU_KEEP_STATUSES = E_STATUSES | {"Warm Lead", "Cold Lead"}
ENROLL_HOURS = (10, 17)   # Central, weekdays; drip steps fire at the enrollment's clock time
PER_LINE_DAY_CAP = pts.MAX_PER_LINE - pts.CAP_MARGIN
POSITIVE_NEUTRAL = {"interest", "call_me", "price_question", "who_is_this", "text_only", "scam_question",
                    "probate_death"}
NEGATIVE = {"owner_not_selling", "stop", "not_owner", "wrong_number", "tenant", "already_sold", "pushback",
            "counter"}


def live() -> bool:
    return os.environ.get("TEXT_OK_LIVE", "").strip().lower() == "true"


# ------------------------------------------------------------------ schedule (pure)
def all_days(track: str) -> list[int]:
    days, texts, cycle = TRACKS[track]
    out = list(days)
    if cycle:
        out += [days[-1] + cycle * (i + 1) for i in range(CYCLE_REPEATS)]
    return out


def all_texts(track: str) -> list[str]:
    days, texts, cycle = TRACKS[track]
    return list(texts) + (["D", "E"] * CYCLE_REPEATS)[:CYCLE_REPEATS] if cycle else list(texts)


def allowed_starts(track: str) -> set[int]:
    """Weekdays (Mon=0) on which a start keeps every step of the track on Mon-Fri."""
    return {s for s in range(5) if all((s + d) % 7 < 5 for d in all_days(track))}


def can_start(track: str, now_ct: dt.datetime) -> bool:
    return (now_ct.weekday() in allowed_starts(track) and ENROLL_HOURS[0] <= now_ct.hour < ENROLL_HOURS[1]
            and not pts.no_text_day(now_ct.date()))


def next_start(track: str, now_ct: dt.datetime) -> dt.date:
    """The date this job would next enroll a record on `track` (today if it can start now)."""
    if can_start(track, now_ct):
        return now_ct.date()
    d = now_ct.date() + dt.timedelta(days=0 if now_ct.hour < ENROLL_HOURS[0] else 1)
    for _ in range(14):
        if d.weekday() in allowed_starts(track) and not pts.no_text_day(d):
            return d
        d += dt.timedelta(days=1)
    raise ValueError(f"track {track} has no allowed start weekday")


def send_dates(track: str, start: dt.date) -> list[dt.date]:
    return [start + dt.timedelta(days=d) for d in all_days(track)]


def drip_actions(track: str, origin: str) -> list[dict]:
    acts, prev = [], 0
    for day, key in zip(all_days(track), all_texts(track)):
        delay = day - prev
        acts.append({"type": "delay", "details": {"amount": delay, "unit": "days"} if delay
                     else {"amount": 0, "unit": "minutes"}})
        acts.append({"type": "send_sms", "details": {"integration": "smrtphone", "message": TEXTS[key],
                                                     "origin_number": "+1" + origin, "send_to_all": False}})
        prev = day
    for i, a in enumerate(acts):
        a["order"] = i
    return acts


def tag_title(track: str, l4: str) -> str:
    return f"FU {track} {l4}"


def drip_title(track: str, l4: str) -> str:
    return f"FU {track} - Line {l4}"


def seq_title(track: str, l4: str) -> str:
    return f"FU {track} - Line {l4} (on tag)"


# ------------------------------------------------------------------ record decisions (pure)
def _title(t) -> str:
    return t if isinstance(t, str) else ((t or {}).get("title") or "")


def status_of(det: dict) -> str | None:
    s = det.get("status")
    return (s.get("title") if isinstance(s, dict) else s) or None


def track_for_status(status: str | None, had_e: bool) -> str | None:
    if status == "Warm Lead":
        return "WD" if had_e else "W"
    if status == "Cold Lead":
        return "C"
    if status in E_STATUSES:
        return "E"
    return None


def thread_line(tags: list) -> str | None:
    lines = [_title(t)[len(THREAD_TAG_PREFIX):].strip() for t in tags if _title(t).startswith(THREAD_TAG_PREFIX)]
    lines = [x for x in lines if re.fullmatch(r"\d{4}", x)]
    return lines[-1] if len(lines) == 1 else None


def fu_tags(tags: list) -> list[tuple[str, str]]:
    out = []
    for t in tags:
        m = FU_TAG_RE.match(_title(t))
        if m:
            out.append((m.group(1).upper(), m.group(2)))
    return out


def protection_block(det: dict) -> str | None:
    """Seller-specific protections only (no discretionary filters): HOLD/review tags, owner DNC/opt-out,
    Do Not Market/Litigator, a primary phone that is DNC/Wrong/Dead or missing, FL (commercially
    deprioritized by Kaycie 12-13)."""
    if why := pts.enroll_block(det):
        return why
    own = det.get("owner") or {}
    if own.get("dnc") or own.get("opt_out"):
        return "owner DNC/opt-out"
    keys = {pts._tag_key(t) for t in det.get("tags") or []}
    if keys & {"do not market", "litigator"}:
        return "Do Not Market/Litigator tag"
    if ((det.get("address") or {}).get("state") or "").upper() == "FL":
        return "FL (no FL enrollment, 12-13)"
    primary = pts._d10(own.get("primary_phone"))
    if not primary:
        return "no primary phone"
    st = next((p.get("status") for p in own.get("phones") or [] if pts._d10(p.get("number")) == primary), None)
    if (st or "").upper() in {"DNC", "CORRECT_DNC", "WRONG_DNC", "WRONG", "DEAD"}:
        return f"primary phone {st}"
    return None


def decide(det: dict, running: list[dict], now_ct: dt.datetime) -> dict:
    """What to do with one "Text OK" record. Pure; the caller applies it.
    action: none | enroll | wait | remove (+ enroll) ; reasons for the report."""
    tags = det.get("tags") or []
    status = status_of(det)
    out = {"status": status, "action": "none", "remove": [], "add_tag": None, "track": None, "start": None}
    fu_running = [h for h in running if (h.get("name") or "").startswith("FU ")]
    if why := protection_block(det):
        out.update(why=why, remove=fu_running)
        out["action"] = "remove" if fu_running else "none"
        return out
    l4 = thread_line(tags)
    if not l4:
        out["why"] = "no single SMS Thread tag"
        return out
    had = fu_tags(tags)
    track = track_for_status(status, had_e=any(t == "E" for t, _ in had))
    if track is None:
        out.update(why=f"status {status!r}: exits automation", remove=fu_running)
        out["action"] = "remove" if fu_running else "none"
        return out
    out["track"] = track
    want = drip_title(track, l4)
    if any(h.get("name") == want for h in fu_running):
        out["why"] = "already on its track"
        return out
    wrong = [h for h in fu_running if h.get("name") != want and not (track == "WD" and h.get("name") == drip_title("W", l4))]
    if track == "WD" and any(h.get("name") == drip_title("W", l4) for h in fu_running):
        out["why"] = "already on Warm"
        return out
    done = {t for t, line in had if line == l4}
    if (track in done or (track == "WD" and "W" in done) or (track == "W" and "WD" in done)) and not wrong:
        out["why"] = "track already run (tag present, drip finished or removed)"
        return out
    out["remove"] = wrong
    if any(h.get("status") == "running" and not (h.get("name") or "").startswith("FU ") for h in running):
        out.update(action="remove" if wrong else "none", why="another drip is running (P1/legacy); waits")
        return out
    start = next_start(track, now_ct)
    out.update(add_tag=tag_title(track, l4), start=start.isoformat(),
               action="enroll" if start == now_ct.date() else ("remove" if wrong else "wait"),
               why="ready" if start == now_ct.date() else f"next allowed start {start:%a %m-%d}")
    return out


def load_by_line_day(histories: list[dict], line_of_history, today: dt.date) -> Counter:
    """Projected texts per (line last4, date) from running drips. `line_of_history(h)` returns
    (l4, [future send dates]) or None."""
    c = Counter()
    for h in histories:
        r = line_of_history(h)
        if not r:
            continue
        l4, dates = r
        for d in dates:
            if d >= today:
                c[(l4, d)] += 1
    return c


def fits_cap(load: Counter, l4: str, dates: list[dt.date], cap: int = PER_LINE_DAY_CAP) -> bool:
    return all(load[(l4, d)] + 1 <= cap for d in dates)


# ------------------------------------------------------------------ live I/O
def _rows(r) -> list[dict]:
    return (r.get("results") or r.get("data") or []) if isinstance(r, dict) else (r or [])


def tag_uuid(api, title: str) -> str | None:
    rows = _rows(api.call("/api/internal/tag/?offset=0&limit=10000&ordering=title"))
    return next((t["uuid"] for t in rows if (t.get("title") or "") == title), None)


def add_tags(api, uuid: str, titles: list[str]) -> None:
    api.call(f"/api/internal/property/{uuid}/", method="PATCH", body={"tags": titles})   # append-only, titles


def remove_tags(api, uuid: str, titles: list[str]) -> None:
    api.call(f"/api/internal/property/{uuid}/remove-tags/", method="POST", body={"tags": titles})


def _p1_future_dates(h: dict, today: dt.date) -> list[dt.date]:
    """P1 morning-text drip: one text a weekday from next_run_at until 5 are sent."""
    c = pts.classify_drip(h, pts.ct_now())
    if c["state"] in ("completed",) or not c.get("next"):
        return []
    d = dt.datetime.strptime(c["next"][4:14], "%Y-%m-%d").date()
    out, left = [], pts.DRIP_SENDS - c["sent"]
    while left > 0:
        if d.weekday() < 5:
            out.append(d)
            left -= 1
        d += dt.timedelta(days=1)
    return out


def projected_load(api, our_lines: dict[str, str], today: dt.date) -> Counter:
    """(l4, date) -> texts already scheduled by running P1 and FU drips (account drip history).
    An unreadable line list raises: enrolling on an undercounted line would pass its daily cap."""
    l4_by_tag = {tag: num[-4:] for tag, num in pts.SMS_LINE_NUMBERS.items()}
    for tag, v in pts.map_line_titles(api).items():
        l4_by_tag.setdefault(tag, v["l4"])
    load = Counter()
    off = 0
    while True:
        r = api.call(f"/api/internal/drip-campaign-history/?limit=100&offset={off}")
        rows = r.get("results") or []
        for h in rows:
            if h.get("status") != "running":
                continue
            src = (((h.get("details") or {}).get("event_extra_info") or {}).get("source") or {}).get("title") or ""
            m = re.match(r"FU (E|W|WD|C) - Line (\d{4})", src)
            if m:
                track, l4 = m.group(1), m.group(2)
                start = (pts.to_ct((h.get("started_at") or "").replace("Z", "")) or pts.ct_now()).date()
                for d in send_dates(track, start):
                    if d >= today:
                        load[(l4, d)] += 1
                continue
            line = pts.drip_line(h)
            if line and line in l4_by_tag:
                for d in _p1_future_dates(h, today):
                    load[(l4_by_tag[line], d)] += 1
        off += 100
        if not r.get("next") or not rows or off > 20000:
            return load


def run(api, write: bool, limit: int = 200) -> dict:
    now = pts.ct_now()
    tu = tag_uuid(api, TEXT_OK_TAG)
    report = {"live": write, "now_ct": now.strftime("%a %Y-%m-%d %H:%M"), "rows": [], "counts": Counter()}
    if not tu:
        report["error"] = f"tag {TEXT_OK_TAG!r} not in the account"
        return report
    recs = api.search({"any_tags": [tu]}, limit=limit)
    load = None
    for r in recs:
        det = api.call(f"/api/internal/property/{r['uuid']}/")
        running = [h for h in (pts.drip_rows(api, r["uuid"])) if h.get("status") == "running"]
        d = decide(det, running, now)
        row = {"property": r["uuid"], "status": d["status"], "track": d["track"], "action": d["action"],
               "start": d["start"], "why": d.get("why"), "remove": [h.get("name") for h in d["remove"]],
               "line": thread_line(det.get("tags") or [])}
        if d["action"] == "enroll":
            if load is None:
                load = projected_load(api, {}, now.date())
            dates = send_dates(d["track"], now.date())
            if not fits_cap(load, row["line"], dates):
                row.update(action="wait", why=f"line {row['line']} would pass {PER_LINE_DAY_CAP}/day")
            else:
                for x in dates:
                    load[(row["line"], x)] += 1
        if write:
            for h in d["remove"]:
                api.call(f"/api/internal/drip-campaign-history/{h['history_uuid']}/", method="DELETE")
            if row["action"] == "enroll":
                add_tags(api, r["uuid"], [d["add_tag"]])
        report["rows"].append(row)
        report["counts"][row["action"]] += 1
    return report


# ------------------------------------------------------------------ setup (DataSift objects)
def setup(api, l4s: list[str], write: bool, activate: bool) -> list[str]:
    """Idempotent by title: per line and track, a tag, a drip and an (inactive unless --activate) sequence."""
    lines = {n[-4:]: n for n in pts.OUR_LINES}
    tags = {t.get("title"): t.get("uuid") for t in _rows(api.call("/api/internal/tag/?offset=0&limit=10000&ordering=title"))}
    drips = {d.get("title"): d.get("uuid") for d in _rows(api.call("/api/internal/drip-campaigns/?limit=500"))}
    seqs = {s.get("title"): s for s in _rows(api.call("/api/internal/sequence/?limit=500"))}
    out = []
    for need in (TEXT_OK_TAG,):
        if need not in tags:
            out.append(f"create tag {need!r}")
            if write:
                tags[need] = api.call("/api/internal/tag/", method="POST", body={"title": need}).get("uuid")
    for l4 in l4s:
        if l4 not in lines:
            out.append(f"line {l4}: not in OUR_LINES, skipped")
            continue
        for title in (THREAD_TAG_PREFIX + l4,):
            if title not in tags:
                out.append(f"create tag {title!r}")
                if write:
                    tags[title] = api.call("/api/internal/tag/", method="POST", body={"title": title}).get("uuid")
        for track in TRACKS:
            tt, dtitle, stitle = tag_title(track, l4), drip_title(track, l4), seq_title(track, l4)
            if tt not in tags:
                out.append(f"create tag {tt!r}")
                if write:
                    tags[tt] = api.call("/api/internal/tag/", method="POST", body={"title": tt}).get("uuid")
            if dtitle not in drips:
                out.append(f"create drip {dtitle!r} ({len(all_days(track))} texts)")
                if write:
                    drips[dtitle] = api.call("/api/internal/drip-campaigns/", method="POST", body={
                        "title": dtitle, "folder": DRIP_FOLDER, "active": True,
                        "actions": drip_actions(track, lines[l4])}).get("uuid")
            if stitle not in seqs:
                out.append(f"create sequence {stitle!r} ({'active' if activate else 'inactive'})")
                if write:
                    seqs[stitle] = api.call("/api/internal/sequence/", method="POST", body={
                        "title": stitle, "is_active": activate, "folder": SEQ_FOLDER, "trigger": "property.tags.added",
                        "conditions": [{"condition": "has_all", "payload": {"field": "tags_uuid", "label": "property.tags",
                                                                           "values": [tags[tt]], "resource": True}}],
                        "actions": [{"action": "run-drip-campaign", "payload": {"field": "lists", "label": "run.drip.campaign",
                                                                               "values": [drips[dtitle]]}}]})
            elif activate and not seqs[stitle].get("is_active"):
                out.append(f"activate sequence {stitle!r}")
                if write:
                    api.call(f"/api/internal/sequence/{seqs[stitle]['uuid']}/", method="PATCH", body={"is_active": True})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "setup", "starts"])
    ap.add_argument("--lines", default="")
    ap.add_argument("--live", action="store_true", help="setup only: write the objects")
    ap.add_argument("--activate", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if a.cmd == "starts":
        for t in TRACKS:
            print(t, sorted(allowed_starts(t)), all_days(t))
        return 0
    api = pts.Sift(pts._env("REISIFT_API_KEY"))
    if a.cmd == "setup":
        for line in setup(api, [x.strip()[-4:] for x in a.lines.split(",") if x.strip()], a.live, a.activate):
            print(("" if a.live else "DRY ") + line)
        return 0
    rep = run(api, live())
    for r in rep["rows"]:
        LOG.info("%s %s line %s %s -> %s %s%s", "LIVE" if rep["live"] else "DRY", r["property"][:8], r["line"],
                 r["status"], r["action"], r["track"] or "", f" start {r['start']}" if r["start"] else "")
    LOG.info("follow-up tracks: %s", dict(rep["counts"]) or "no Text OK records")
    if rep.get("error"):
        LOG.warning(rep["error"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
