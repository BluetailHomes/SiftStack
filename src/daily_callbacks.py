"""Rahaf's daily call-back sheet: who reached back out to us since the last business day.

Finds, since 00:00 CT on the previous business day:
  - inbound calls to our lines that we missed (with or without a voicemail);
  - inbound texts the SMS responder classified as wanting a call or a human
    (call_me, interest, price_question, counter, text_only, probate_death), plus canned phone
    replies ("Can I call you later?", "Text me your name") as likely auto-replies;
  - answered outbound calls by the caller of 45s+ with no disposition and no note after.
Drops anything already followed up (a later call or manual text on the record), numbers
marked DNC, and owners who opted out. Deep Prospecting / DP Review records are listed
under "Not for you". Recordings are NOT transcribed by default (CEO-1211-RECPOL, 2026-12-11: no
external AI transcription or processing of recordings without Kaycie's separate authorization).
--transcribe opts in, and is refused unless RECORDING_TRANSCRIBE_APPROVED is "true"; then voicemails
and the 45s+ calls go to OpenRouter (gemini-2.5-pro) to tell a real person from a greeting.

Writes callbacks.json + rahaf_callbacks.html to --out. Creates one DataSift task per
record for Rahaf only when CALLBACK_TASKS_LIVE is "true" AND --create-tasks is passed;
otherwise it prints the tasks it would create. Records with an open task are not given
another. The page is republished to https://claude.ai/artifact/NW2HC42ioN3wheVpw6DSin by
the cloud routine that runs this (the script can't publish artifacts itself).

    python src/daily_callbacks.py --out output/callbacks            # dry run, today
    python src/daily_callbacks.py --since 2026-11-05                 # never transcribes by default
    RECORDING_TRANSCRIBE_APPROVED=true python src/daily_callbacks.py --transcribe   # only with authorization
    python src/daily_callbacks.py --create-tasks                     # needs CALLBACK_TASKS_LIVE=true

Env: REISIFT_API_KEY, CALLBACK_TASKS_LIVE; for --transcribe only: RECORDING_TRANSCRIBE_APPROVED=true and
OPENROUTER_API_KEY.
urllib only (the cloud environment has no requests).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import json
import re
import sys
import urllib.request
from pathlib import Path

import pm_text_sender as p

ARTIFACT_URL = "https://claude.ai/artifact/NW2HC42ioN3wheVpw6DSin"
TRANSCRIBE_MODEL = "google/gemini-2.5-pro"   # Flash invents words on silent audio
MAX_TRANSCRIPTS = 15
TALK_MIN_S = 45
# Dispositions that already settle an answered call.
SETTLED = {"NO_ANSWER", "WRONG", "WRONG_DNC", "DEAD", "DNC", "CORRECT_DNC"}
CALL_CATS = {"call_me", "interest", "price_question", "counter"}
# Phone-generated replies (iPhone/Android "respond with text", driving mode). A real person
# pressed them, but they say nothing about the house, so they rank below a real reply.
_CANNED_RE = re.compile(
    r"^(sorry,? )?(i'?ll call you (back|later)|can i call you (back|later)\??|i'?m driving.*|text me your name\.?|"
    r"i can'?t talk (right )?now.*|call me later\.?|i'?m busy.*|in a meeting.*|who is this\??,? text me your name\.?)$", re.I)
_NEGATIVE_RE = re.compile(
    r"^\W*(no|nope|no thanks?|no thank you)\W*$|not interested|\bstop\b|unsubscribe|remove me|wrong (number|person)|"
    r"don'?t (text|call|contact)|do not (text|call|contact)|\bsold\b|not for sale|leave me alone", re.I)
# A counter that also says not to call ("Do not call. I won't take that") is answered by text.
_NO_CALL_RE = re.compile(
    r"\b(?:don'?t|do not|never|no|quit|won'?t (?:take|answer)(?: any| your)?) (?:\w+ )?(?:phone )?call(?:s|ing)?\b"
    r"|\btext(?:s|ing)? only\b|\bonly text\b|\btext me (?:instead|only)\b", re.I)
_MARKER_RE =re.compile(r"^\[auto-reply ([0-9a-f]{8})\] DRAFT — (\w+)")
GROUPS = [("call", "Call these"), ("text", "Text, don't call"),
          ("auto", "Probably auto-replies · lower priority"), ("skip", "Not for you")]
NOT_FOR_YOU_TAGS = (p.DEEP_PROSPECTING_TAG[1], p.DP_REVIEW_TAG[1])


def _ts(t: dt.datetime) -> str:
    return f"{t.month}/{t.day} at {t:%I:%M %p}".replace(" 0", " ")


def _due_utc(day: dt.date, hour_ct: int) -> str:
    noon = dt.datetime.combine(day, dt.time(12))
    return (dt.datetime.combine(day, dt.time(hour_ct)) - p._central_offset(noon)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------- collect
def candidates(api: p.Sift, start: dt.datetime, caller: str) -> list[dict]:
    """Raw call-back signals from the account feed, one per call or text."""
    evs = p.fetch_events_since(api, start)
    out = []
    # An inbound call fans out to every owner holding that number, so map caller -> owners.
    owners_by_caller: dict[str, list[str]] = {}
    for e in evs:
        c = (e.get("payload") or {}).get("call") or {}
        if c.get("direction") == "inbound" and e.get("resource"):
            lst = owners_by_caller.setdefault(p._d10(c.get("origin_number")), [])
            if e["resource"] not in lst:
                lst.append(e["resource"])
    for g in p.group_inbound_calls(evs):
        if not (g["missed"] if g["final"] else p.call_without_outcome(g, p.ct_now()) and not g["duration"]):
            continue   # answered inbound calls were handled live; one with no outcome at all counts as missed
        out.append({"kind": "voicemail" if g["recording"] else "missed", "at": g["first"], "number": g["caller"],
                    "line": g["line"], "owners": owners_by_caller.get(g["caller"], []), "names": g["names"],
                    "recording": g["recording"]})
    seen_sms = set()
    for e in evs:
        et, pl = e.get("event_type"), e.get("payload") or {}
        if et == "owner.sms.received":
            s = pl.get("sms") or {}
            n = p._d10(s.get("origin_number"))
            if n in p.OUR_LINES or s.get("uuid") in seen_sms:
                continue
            seen_sms.add(s.get("uuid"))
            out.append({"kind": "text", "at": p.to_ct(e["timestamp"]), "number": n, "owners": [e["resource"]] if e.get("resource") else [],
                        "text": (s.get("message") or "").strip(), "sms_uuid": s.get("uuid") or "",
                        "names": [_name(pl)]})
        elif et == "owner.call.answered":
            c = pl.get("call") or {}
            if (c.get("direction") != "outbound" or (c.get("external_user") or {}).get("email") != caller
                    or int(c.get("duration") or 0) < TALK_MIN_S or not c.get("recording")
                    or ((c.get("extra") or {}).get("disposition") or "").upper() in SETTLED):
                continue
            out.append({"kind": "talk", "at": p.to_ct(e["timestamp"]), "number": p._d10(c.get("destination_number")),
                        "owners": [e["resource"]] if e.get("resource") else [], "duration": int(c.get("duration") or 0),
                        "disposition": (c.get("extra") or {}).get("disposition") or "", "recording": c["recording"],
                        "names": [_name(pl)]})
    return [c for c in out if c["at"] is not None]


def _name(pl: dict) -> str:
    o = (pl.get("extra_info") or {}).get("owner") or {}
    return " ".join(x for x in (o.get("first_name"), o.get("last_name")) if x).strip()


def open_tasks(api: p.Sift) -> dict[str, list[dict]]:
    """{property uuid: [open task]} for every open task in the account (the list endpoint
    ignores a property filter, so read them all)."""
    out, off = {}, 0
    while True:
        r = api.call(f"/api/internal/task/?limit=100&offset={off}&completed=false") or {}
        rows = r.get("results") or []
        for t in rows:
            if t.get("assigned_to_property") and not t.get("completed"):
                out.setdefault(t["assigned_to_property"], []).append(t)
        off += 100
        if len(rows) < 100 or off > 5000:
            return out


def properties_for(api: p.Sift, owner_uuid: str) -> list[dict]:
    try:
        return api.search({"owners": [owner_uuid]}, limit=20)
    except RuntimeError:
        return []


def responder_category(api: p.Sift, uuid: str, sms_uuid: str) -> str | None:
    """The SMS responder's classification for this text, from its marker note on the record."""
    try:
        msgs = (api.call(f"/api/internal/property/{uuid}/message/?limit=100") or {}).get("results") or []
    except RuntimeError:
        return None
    for m in msgs:
        mm = _MARKER_RE.match((m.get("message") or "").strip())
        if mm and sms_uuid.startswith(mm.group(1)):
            return mm.group(2)
    return None


def followed_up(evs: list[dict], after: dt.datetime) -> bool:
    """A call by anyone, or a manual text, on the record after the signal."""
    for e in evs:
        t = p.to_ct(e.get("timestamp") or "")
        if t is None or t <= after:
            continue
        pl = e.get("payload") or {}
        if str(e.get("event_type")).startswith("owner.call.") and (pl.get("call") or {}).get("direction") == "outbound":
            return True
        if e.get("event_type") == "owner.sms.sent" and ((pl.get("sms") or {}).get("external_user") or {}).get("email"):
            return True
    return False


def noted_after(evs: list[dict], after: dt.datetime, caller: str) -> bool:
    return any(e.get("event_type") in ("property.message.added", "owner.phone.status.updated")
               and p._who(e) == caller and (p.to_ct(e.get("timestamp") or "") or after) > after for e in evs)


# ----------------------------------------------------------------- transcribe
PROMPT = ("Transcribe this phone recording verbatim. {ctx} Label speakers 'Britney:' and 'Other:'. If it is only a "
          "voicemail greeting, ringing, a robocall or silence, say so plainly. Never invent words you cannot hear; "
          "write [inaudible]. Then end with exactly three lines:\nSUMMARY: who spoke, whether they are the owner, "
          "what they want\nCALLBACK: yes or no (does a person want or expect a call or text back from Britney)\n"
          "NEXT: one short sentence telling Britney what to do next")
CTX = {"voicemail": "It is a voicemail someone left on a small Kansas City real-estate team's line after a missed call.",
       "talk": "It is a call by Britney, a real-estate investor's rep, to a homeowner."}


def transcribe(url: str, kind: str, key: str) -> dict:
    try:
        audio = urllib.request.urlopen(urllib.request.Request(url, headers={"user-agent": "SiftStack daily_callbacks/1.0"}),
                                       timeout=60).read()
        body = {"model": TRANSCRIBE_MODEL, "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT.format(ctx=CTX[kind])},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(audio).decode(), "format": "mp3"}}]}]}
        req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {key}", "content-type": "application/json"})
        text = json.loads(urllib.request.urlopen(req, timeout=300).read())["choices"][0]["message"]["content"]
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}
    field = lambda k: next((ln.split(":", 1)[1].strip() for ln in text.splitlines() if ln.upper().startswith(k + ":")), "")
    return {"transcript": text, "summary": field("SUMMARY"), "next": field("NEXT"),
            "callback": field("CALLBACK").lower().startswith("y")}


# ----------------------------------------------------------------- build
def phone_buttons(det: dict, first: str | None, stop: dict) -> list[dict]:
    """The number they used first, then up to two other dialable numbers."""
    phones = p._all_phones(det)
    out = []
    if first:
        st = ((phones.get(first) or {}).get("status") or "").upper()
        out.append({"n": first, "lbl": "Call", "cls": "wrong" if st in ("WRONG", "DEAD") else ""})
    for n, ph in phones.items():
        d = p._d10(n)
        if d == first or d in stop["blocked"] or (ph.get("status") or "").upper() in p.BAD_MARKS or len(out) >= 3:
            continue
        out.append({"n": d, "lbl": "", "cls": "alt"})
    return out


def build(api: p.Sift, start: dt.datetime, caller: str, transcribe_key: str | None, today: dt.date) -> dict:
    raw = candidates(api, start, caller)
    tasks = open_tasks(api)
    by_prop: dict[str, dict] = {}
    unmatched, dropped = [], []
    cache: dict[str, tuple] = {}
    n_trans = 0
    for c in sorted(raw, key=lambda c: c["at"]):
        props, seen_p = [], set()
        for o in c["owners"]:
            for pr in properties_for(api, o):
                if pr["uuid"] not in seen_p:
                    seen_p.add(pr["uuid"])
                    props.append(pr)
        if not props:
            unmatched.append(c)
            continue
        for pr in props:
            u = pr["uuid"]
            if u not in cache:
                det = api.call(f"/api/internal/property/{u}/")
                evs = p.property_logs(api, u)
                cache[u] = (det, evs, p.stop_policy(det.get("owner") or {}, p._all_phones(det), p.dnc_origins(evs)))
            det, evs, stop = cache[u]
            street = (det.get("address") or {}).get("street") or ""
            if stop["owner_stop"] or c["number"] in stop["blocked"]:
                dropped.append(f"{street}: {c['kind']} from ...{c['number'][-4:]} (DNC / opted out)")
                continue
            if stop["hold"]:   # a STOP nobody has confirmed as the owner's: no other number until it is reviewed (f5)
                dropped.append(f"{street}: {c['kind']} from ...{c['number'][-4:]} (STOP under review: {stop['why']})")
                continue
            if followed_up(evs, c["at"]):
                dropped.append(f"{street}: {c['kind']} {_ts(c['at'])} already followed up")
                continue
            if c["kind"] == "talk" and noted_after(evs, c["at"], caller):
                dropped.append(f"{street}: {c['duration']}s call already noted or marked")
                continue
            if c["kind"] == "text":
                c["category"] = responder_category(api, u, c["sms_uuid"])
            by_prop.setdefault(u, {"det": det, "stop": stop, "signals": []})["signals"].append(c)

    leads = []
    for u, rec in by_prop.items():
        det, stop, sigs = rec["det"], rec["stop"], rec["signals"]
        owner = det.get("owner") or {}
        who = " ".join(x for x in (owner.get("first_name"), owner.get("last_name")) if x).strip().title() or "Owner"
        a = det.get("address") or {}
        addr = ", ".join(x for x in (a.get("street"), a.get("city")) if x)
        tags = {p._tag_key(t) for t in det.get("tags") or []}
        group, notes = None, []
        for s in sigs:
            if s.get("recording") and transcribe_key and n_trans < MAX_TRANSCRIPTS:
                s["tx"] = transcribe(s["recording"], "voicemail" if s["kind"] == "voicemail" else "talk", transcribe_key)
                n_trans += 1
            g, line = classify(s)
            if g:
                notes.append(line)
                group = g if group is None else min(group, g, key=[k for k, _ in GROUPS].index)
        if group is None:
            why = "; ".join(f"{s['kind']}: " + ((s.get("tx") or {}).get("summary") or (s.get("tx") or {}).get("error")
                                               or s.get("text") or "not transcribed") for s in sigs)
            dropped.append(f"{a.get('street')}: nothing to call back ({why[:300]})")
            continue
        if any(p._tag_key(t) in tags for t in NOT_FOR_YOU_TAGS):
            group = "skip"
            notes.append("This record is in deep prospecting, so the owner may be deceased. Don't call it; Kaycie reviews it.")
        first = next((s["number"] for s in sigs if classify(s)[0]), None)
        btns = phone_buttons(det, first, stop)
        if group == "text":
            btns = [dict(b, lbl="Text") if i == 0 else b for i, b in enumerate(btns[:1])]
        elif group == "auto" and btns and any("name" in (s.get("text") or "").lower() for s in sigs):
            btns[0]["lbl"] = "Text"
        existing = [t["title"] for t in tasks.get(u, []) if (t.get("assigned_to_user") or {}).get("uuid") == p.CALLER_USER_UUID]
        lead = {"uuid": u, "group": group, "who": who, "addr": addr, "numbers": btns, "notes": notes,
                "open_tasks": existing}
        if group != "skip":
            prefix = {"call": "Call-back", "text": "TEXT ONLY", "auto": "Call-back (low priority)"}[group]
            lead["task"] = {"title": f"{prefix}: {who} - {a.get('street') or ''}".strip(" -"),
                            "notes": " ".join(notes) + (" Numbers: " + ", ".join(p.fmt_phone(b["n"]) for b in btns) if btns else ""),
                            "due_date": _due_utc(today, 10 if group in ("call", "text") else 14)}
        leads.append(lead)
    order = [k for k, _ in GROUPS]
    leads.sort(key=lambda l: (order.index(l["group"]), l["who"]))
    for c in unmatched:
        if c["kind"] == "voicemail" and transcribe_key and n_trans < MAX_TRANSCRIPTS:
            c["tx"] = transcribe(c["recording"], "voicemail", transcribe_key)
            n_trans += 1
    stray = [{"number": c["number"], "kind": c["kind"], "at": _ts(c["at"]), "names": c.get("names") or [],
              "text": c.get("text") or (c.get("tx") or {}).get("summary") or ""}
             for c in unmatched if c["kind"] in ("voicemail", "text") and c["number"] not in p.OUR_LINES
             and (c["kind"] == "text" or (c.get("tx") or {}).get("callback"))]
    return {"since": start.isoformat(timespec="minutes"), "built": p.ct_now().isoformat(timespec="minutes"),
            "day": today.isoformat(), "leads": leads, "stray": stray, "dropped": dropped,
            "transcripts": n_trans, "signals": len(raw)}


def classify(s: dict) -> tuple[str | None, str]:
    """(group, note) for one signal; group None means no call-back is owed."""
    n, at = p.fmt_phone(s["number"]), _ts(s["at"])
    tx = s.get("tx") or {}
    if s["kind"] == "missed":
        return "call", f"Called us from {n} on {at} and we missed it. No voicemail."
    if s["kind"] == "voicemail":
        if tx.get("error") or not tx:
            return "call", f"Called us from {n} on {at} and left a voicemail (not transcribed). Listen in DataSift first."
        if not tx.get("callback"):
            return None, ""
        return "call", f"Called us from {n} on {at} and left a voicemail: {tx.get('summary')} {tx.get('next')}".strip()
    if s["kind"] == "talk":
        if not tx.get("callback"):
            return None, ""
        return "call", f"On {at} you talked {s['duration']}s on {n} with no note after. {tx.get('summary')} {tx.get('next')}".strip()
    text, cat = s.get("text") or "", s.get("category")
    quote = f"“{text[:160]}”"
    if _CANNED_RE.match(text):
        return "auto", f"{quote} came from {n} on {at}. That's a phone's canned reply, so it may be automatic. Try once more."
    if cat == "counter" and _NO_CALL_RE.search(text.replace("\u2019", "'")):
        return "text", f"Texted {quote} from {n} on {at}. They asked not to be called. Reply in the existing thread."
    if cat in CALL_CATS:
        return "call", f"Texted {quote} from {n} on {at}."
    if cat == "text_only":
        return "text", f"Texted {quote} from {n} on {at}. They want texts, not calls. Reply in the existing thread."
    if cat == "probate_death":
        return "skip", f"Texted {quote} from {n} on {at}."
    if cat is None and not _NEGATIVE_RE.search(text):
        # The responder only polls 7 AM-11 PM CT and can miss a run; don't lose a real reply.
        return "call", f"Texted {quote} from {n} on {at}. No auto-reply note on this one, so read the thread first."
    return None, ""


# ----------------------------------------------------------------- render
def render(data: dict, template: str) -> str:
    day = dt.date.fromisoformat(data["day"])
    label = f"{day:%A} {day.month}/{day.day}"
    e = html.escape
    parts = []
    for key, title in GROUPS:
        rows = [l for l in data["leads"] if l["group"] == key]
        if not rows:
            continue
        parts.append(f'  <section>\n    <h2>{e(title)}</h2>')
        for l in rows:
            cid = f"{data['day']}-{l['uuid'][:8]}"
            cls = {"auto": "lead low", "skip": "lead skip"}.get(key, "lead")
            btns = "".join(f'<button class="num {b["cls"]}" data-n="{b["n"]}">'
                           + (f'<span class="lbl">{e(b["lbl"])}</span>' if b["lbl"] else "")
                           + f'{e(p.fmt_phone(b["n"]))}</button>' for b in l["numbers"])
            check = "" if key == "skip" else f'<label class="check"><input type="checkbox"> Done</label>'
            extra = (f'<p class="note muted">Already has a task: {e("; ".join(l["open_tasks"][:2]))}</p>' if l["open_tasks"] else "")
            parts.append(
                f'    <article class="{cls}"{"" if key == "skip" else f" data-id={chr(34)}{cid}{chr(34)}"}>\n'
                f'      <div class="top">\n        <div><p class="who">{e(l["who"])}</p><span class="addr">{e(l["addr"])}</span></div>\n'
                f'        {check}\n      </div>\n'
                + (f'      <div class="dial">{btns}</div>\n' if btns and key != "skip" else "")
                + "".join(f'      <p class="note">{e(n)}</p>\n' for n in l["notes"]) + (f"      {extra}\n" if extra else "")
                + '    </article>')
        parts.append("  </section>")
    if data["stray"]:
        parts.append('  <section>\n    <h2>Not on a DataSift record</h2>')
        for s in data["stray"]:
            parts.append(f'    <article class="lead low"><div class="top"><div><p class="who">{e(p.fmt_phone(s["number"]))}</p>'
                         f'<span class="addr">{e(s["kind"])} on {e(s["at"])}</span></div></div>'
                         f'<p class="note">{e(s["text"] or "No message.")} Look the number up before calling.</p></article>')
        parts.append("  </section>")
    if not parts:
        parts.append('  <section><p class="intro">No call-backs since the last business day. Nobody called or texted back '
                     'without a follow-up.</p></section>')
    n_tasks = sum(1 for l in data["leads"] if l.get("task"))
    built = dt.datetime.fromisoformat(data["built"])
    out = template.replace("{{TITLE}}", f"Rahaf Call-backs {day.month}/{day.day}")
    out = out.replace("{{LABEL}}", e(f"{n_tasks} also in DataSift as tasks · due {label}" if data.get("tasks_live") else f"Daily sheet · {label}"))
    out = out.replace("{{H1}}", e(f"Call-backs for {label}"))
    out = out.replace("{{INTRO}}", e("People who called or texted back since the last business day and haven't heard from us yet. "
                                     "Tap a number to copy it."))
    out = out.replace("{{BODY}}", "\n".join(parts))
    out = out.replace("{{FOOTER}}", e(f"Built {_ts(built)} CT from DataSift call and text logs. "
                                      "\"Done\" checkmarks are saved only in this browser."))
    return out


def create_tasks(api: p.Sift, data: dict) -> list[dict]:
    made = []
    for l in data["leads"]:
        t = l.get("task")
        if not t or l["open_tasks"]:
            continue
        body = {"title": t["title"][:200], "notes": t["notes"], "due_date": t["due_date"], "all_day": False,
                "assigned_to_user": p.CALLER_USER_UUID, "assigned_to_property": l["uuid"]}
        r = api.call("/api/internal/task/", "POST", body)
        made.append({"property": l["uuid"], "task": (r or {}).get("uuid"), "title": t["title"]})
    return made


def resolve_transcribe_key(requested: bool) -> str | None:
    """The OpenRouter key to transcribe with, or None (the default). CEO-1211-RECPOL: recordings are never
    sent to an external AI service unless transcription was requested AND RECORDING_TRANSCRIBE_APPROVED is
    "true" (Kaycie's separate authorization)."""
    if not requested:
        return None
    if (p._env("RECORDING_TRANSCRIBE_APPROVED") or "").lower() != "true":
        print("--transcribe refused: RECORDING_TRANSCRIBE_APPROVED is not 'true' (CEO-1211-RECPOL); "
              "voicemails are listed without transcripts", file=sys.stderr)
        return None
    key = p._env("OPENROUTER_API_KEY") or None
    if not key:
        print("OPENROUTER_API_KEY missing: voicemails will be listed without transcripts", file=sys.stderr)
    return key


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", help="YYYY-MM-DD (CT) to start from; default 00:00 of the previous business day")
    ap.add_argument("--out", default=str(p.ROOT / "output" / "callbacks"))
    ap.add_argument("--transcribe", action="store_true",
                    help="send recordings to OpenRouter for transcripts (refused unless RECORDING_TRANSCRIBE_APPROVED=true)")
    ap.add_argument("--no-transcribe", action="store_true", help="kept for old callers; no transcription is the default")
    ap.add_argument("--create-tasks", action="store_true", help="create DataSift tasks (also needs CALLBACK_TASKS_LIVE=true)")
    a = ap.parse_args()
    now = p.ct_now()
    start_day = dt.date.fromisoformat(a.since) if a.since else p.prev_business_day(now.date())
    start = dt.datetime.combine(start_day, dt.time(0), tzinfo=now.tzinfo)
    api = p.Sift(p._env("REISIFT_API_KEY") or sys.exit("REISIFT_API_KEY missing"))
    key = resolve_transcribe_key(a.transcribe and not a.no_transcribe)
    data = build(api, start, p.CALLER_EMAIL, key, now.date())
    live = a.create_tasks and p._env("CALLBACK_TASKS_LIVE").lower() == "true"
    data["tasks_live"] = live
    if live:
        data["tasks_created"] = create_tasks(api, data)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "callbacks.json").write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    template = (Path(__file__).resolve().parent / "templates" / "rahaf_callbacks.html").read_text(encoding="utf-8")
    (out / "rahaf_callbacks.html").write_text(render(data, template), encoding="utf-8")

    print(f"{data['signals']} signals since {start:%a %m/%d %H:%M} CT; {len(data['leads'])} records on the sheet; "
          f"{len(data['stray'])} not in DataSift; {data['transcripts']} transcribed; {len(data['dropped'])} dropped")
    for l in data["leads"]:
        print(f"  [{l['group']}] {l['who']} - {l['addr']}" + (f"  (open task: {l['open_tasks'][0]})" if l["open_tasks"] else ""))
        for n in l["notes"]:
            print(f"      {n}")
    for d in data["dropped"]:
        print(f"  dropped: {d}")
    pending = [l for l in data["leads"] if l.get("task") and not l["open_tasks"]]
    if live:
        print(f"Created {len(data['tasks_created'])} tasks for Rahaf.")
    else:
        print(f"DRY RUN: would create {len(pending)} tasks" + ("" if a.create_tasks else " (pass --create-tasks)")
              + ("" if p._env("CALLBACK_TASKS_LIVE").lower() == "true" else "; CALLBACK_TASKS_LIVE is not \"true\""))
        for l in pending:
            print(f"    {l['task']['due_date']}  {l['task']['title']}")
    print(f"Wrote {out / 'rahaf_callbacks.html'}  (publish to {ARTIFACT_URL})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
