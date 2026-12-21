"""Q:/A: note processor (CEO-1218-SATSETUP fallback spec, from e8).

Trigger : a DataSift note on a seller record whose text starts with "Q:"
          (Rahaf's question marker).
Output  : exactly ONE new note starting "A: (AI draft)" containing
            - a one-line answer
            - what we know, each item labeled FACT / SELLER SAID / ESTIMATE / MISSING
            - one suggested next step
            - "Needs Kaycie? No" or "Needs Kaycie? Yes: <what>, <why>, <by when>"
          plus a trailing dedupe marker line "[ai-qa re:<q_note_id>]".

Guardrails (hard):
  * Draft only. The sole write is Sift.add_note. Never touches status, stage,
    tags, phones or tasks. Never contacts a seller.
  * Never invents comps / values / repairs / history. The brain (75's system
    prompt) enforces FACT/SELLER-SAID/ESTIMATE/MISSING labeling; unknown -> MISSING.
  * If the record can't be read, it posts an "A: (AI draft)" note saying so
    (75 follows up) rather than guessing.
  * Never answers the same Q: twice: dedupe by the Q: note's id via the marker.
  * Uses the shared Sift read pacing (f5/98 share the account key).

Nothing here runs against a seller record before the Saturday demo; the runner
gates that (RUN_AGAINST_SELLERS). Test first on an internal/non-seller record.
"""
from __future__ import annotations

import os
import re

from logging_config import get_logger, log_event
from openrouter_client import (AIUnavailable, OpenRouterClient, SpendCapReached,
                               redact)
from sift_client import Sift, SiftError

LOG = get_logger("ops.qa")

Q_PREFIX = "Q:"
A_PREFIX = "A: (AI draft)"
# CEO-1219-FALLBACK: record-facts-only answer when the model/ZDR route is
# unavailable. Different prefix so Rahaf and 75 can tell the two apart at a
# glance; SAME dedupe marker so it still counts as "this Q: is answered".
FALLBACK_PREFIX = "A: (record facts, AI unavailable)"
MARKER_RE = re.compile(r"\[ai-qa re:([0-9a-zA-Z\-]+)\]")

# e8 condition: the footer lives in CODE (not the brain), so it is always
# present regardless of what the model returns.
FOOTER = "Draft from the AI teammate. Check before acting."
FALLBACK_FOOTER = "Record facts only - AI was unavailable. Check before acting."

# Sunday-gate test switch (CEO-1219-FALLBACK): force the record-only path with
# the model fully bypassed, to prove the fallback on internal ids without an
# actual outage. Default off.
FORCE_RECORD_ONLY = os.environ.get("QA_FORCE_RECORD_ONLY", "0") == "1"


def _text(note: dict) -> str:
    return (note.get("message") or "").strip()


def _q_id(note: dict) -> str:
    """Stable id for a note row (fix #2, CEO-1219-QALIVE).

    DataSift message rows key on 'uuid'; some rows also carry 'id'. The pre-fix
    code read str(note.get("id")), which was the literal 'None' for every row
    (rows have no 'id'), so only the FIRST Q: per record was ever answered - a
    second Q: collided on the shared '[ai-qa re:None]' marker and was suppressed.
    Prefer 'id' when truthy, else 'uuid'; never returns the string 'None'."""
    return str(note.get("id") or note.get("uuid") or "")


def _answered_q_ids(notes: list[dict]) -> set[str]:
    """Q: note ids already answered, read from the marker on prior answer notes.

    Both the AI-draft (A_PREFIX) and the record-facts fallback (FALLBACK_PREFIX)
    carry the same marker, so both count as "this Q: is answered". The pre-fix
    code only matched A_PREFIX, so a fallback-answered Q: looked pending and
    could be answered twice.

    Migration guard (fix #2, CEO-1219-QALIVE): before this fix every answer wrote
    the literal marker '[ai-qa re:None]'. Historically the None-collision meant at
    most one Q: per record was ever answered - the oldest, since pending_questions
    sorts oldest-first and a later Q: collided on the same 'None' marker and was
    suppressed. So each legacy 'None' marker is mapped to the real id of the
    earliest not-yet-covered Q: note. Without this, once markers switch to real
    ids an already-answered Q: would no longer match and could be answered a
    second time if the record re-enters the working set via a new Q:."""
    done: set[str] = set()
    none_count = 0
    for n in notes:
        t = _text(n)
        if t.startswith(A_PREFIX) or t.startswith(FALLBACK_PREFIX):
            m = MARKER_RE.search(t)
            if m:
                g = m.group(1)
                if g == "None":
                    none_count += 1
                else:
                    done.add(g)
    if none_count:
        q_notes = [n for n in notes if _text(n).startswith(Q_PREFIX)]
        q_notes.sort(key=lambda n: n.get("created_at") or n.get("created") or "")
        mapped = 0
        for n in q_notes:
            if mapped >= none_count:
                break
            qid = _q_id(n)
            if qid and qid not in done:
                done.add(qid)
                mapped += 1
    return done


def pending_questions(notes: list[dict]) -> list[dict]:
    """Q: notes with no matching A: note yet, oldest first."""
    answered = _answered_q_ids(notes)
    out = []
    for n in notes:
        if _text(n).startswith(Q_PREFIX) and _q_id(n) not in answered:
            out.append(n)
    out.sort(key=lambda n: n.get("created_at") or n.get("created") or "")
    return out


def _record_context(api: Sift, uuid: str, notes: list[dict]) -> str:
    """Compact, factual context block for the model: record fields + open tasks
    + recent notes. No fabrication; only what DataSift returns."""
    lines: list[str] = []
    try:
        rec = api.get_property(uuid)
        addr = rec.get("property_address") or rec.get("address") or ""
        status = rec.get("status") or rec.get("lead_status") or ""
        lines.append(f"RECORD: {uuid}")
        if addr:
            lines.append(f"property_address (FACT): {addr}")
        if status:
            lines.append(f"status (FACT): {status}")
        for k in ("city", "state", "zip", "owner_name", "notice_type", "county"):
            v = rec.get(k)
            if v:
                lines.append(f"{k} (FACT): {v}")
    except SiftError as e:
        lines.append(f"record fields unavailable: {e}")
    try:
        tks = api.tasks(uuid, max_rows=20)
        if tks:
            lines.append("OPEN TASKS:")
            for t in tks[:20]:
                title = t.get("title") or t.get("name") or ""
                due = t.get("due_date") or t.get("due") or ""
                lines.append(f"  - {title} (due {due})")
                # Render the task's full notes body too, not just its title.
                # Rahaf's negotiation limits and channel rules live in the task
                # note (e.g. "YOUR LIMIT IS $72,000"), so a title-only render
                # dropped the one fact the answer needed (Bug B). No truncation:
                # tasks are short team-authored instructions, and the whole
                # block is phone/email/street-number redacted at line 130.
                note = (t.get("notes") or t.get("note") or "").strip()
                if note:
                    lines.append(f"      note (FACT): {note}")
    except SiftError:
        pass
    # Per-note budget raised from 400 -> 1500: a ceiling/limit stated in a plain
    # note (not a task) was being clipped mid-sentence, so the Q: answer never
    # saw the number (75 regression: a ceiling note was "cut off"). Still
    # bounded (15 newest notes, 1500 chars each) so the prompt can't blow up, and
    # the whole block is phone/email/street-number redacted before it leaves.
    recent = [f"  - {_text(n)[:1500]}" for n in notes[:15] if _text(n)]
    if recent:
        lines.append("RECENT NOTES (newest first):")
        lines.extend(recent)
    return "\n".join(lines)


# The two playbook sections the fallback must ALWAYS quote, embedded in CODE so
# they ship inside the Fly image and never depend on a runtime file being
# present. Verbatim from output/revenue_75/2026-12-19/rahaf_holiday_playbook.md
# sections 1 (ORDER OF WORK) and 5 (WHAT WAITS FOR KAYCIE); 75 confirmed this
# matches Rahaf's live Doc. Quoted, never paraphrased (CEO-1219-FALLBACK).
_PLAYBOOK_EMBEDDED = (
    "1. ORDER OF WORK (every day)\n"
    "1) Voicemails, missed calls and new texts. Answer anyone who reached out first.\n"
    "2) Sellers you're negotiating with.\n"
    "3) Offers we've sent: follow up as your task says.\n"
    "4) Callbacks and promised dates.\n"
    "5) Top 100 tasks for sellers who already talked to us, in number order.\n"
    "Your DataSift tasks hold the details: the number to use, your limit, and "
    "what to say. If the task and this page disagree, the task wins.\n"
    "\n"
    "5. WHAT WAITS FOR KAYCIE (write a Q: note, then keep working)\n"
    "- Any price above your task's limit, or a seller who wants an offer where "
    "your task has no number.\n"
    "- A seller ready to sign, or anything about a contract, closing date or "
    "deposit.\n"
    "- Repairs, letting someone stay in the house, or any other change to terms.\n"
    "Don't promise a closing, a date or a higher price. Don't use pressure."
)


def _holiday_playbook() -> str:
    """The holiday playbook text, quoted verbatim in the fallback note. Prefers
    the full file at OPS_HOLIDAY_PLAYBOOK_PATH (matches the live Doc); when that
    file is absent - e.g. it was not shipped into the Fly image - falls back to
    the two sections embedded in code, so the fallback ALWAYS quotes a playbook
    and never says 'not on record'. Bounded so a note can't blow up. Quoted,
    never paraphrased (CEO-1219-FALLBACK)."""
    path = os.environ.get("OPS_HOLIDAY_PLAYBOOK_PATH", "")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            txt = fh.read().strip()
            if txt:
                return txt[:4000]
    return _PLAYBOOK_EMBEDDED


def _fmt_address(rec: dict) -> str:
    """One plain address line (street, city, state, zip) - never a raw dict with
    lat/long. DataSift usually returns property_address as a string, but when it
    is a geo object we pull the postal fields and drop coordinates (75 ask)."""
    addr = rec.get("property_address") or rec.get("address") or ""
    if isinstance(addr, dict):
        street = (addr.get("street") or addr.get("line1") or addr.get("address")
                  or addr.get("full") or "")
        city = addr.get("city") or rec.get("city") or ""
        state = addr.get("state") or rec.get("state") or ""
        zc = (addr.get("zip") or addr.get("zipcode") or addr.get("postal_code")
              or rec.get("zip") or "")
        parts = [str(p).strip() for p in (street, city, state, zc) if p]
        return ", ".join(parts)
    # Plain string already; append top-level city/state/zip if not present.
    addr = str(addr).strip()
    extra = [str(rec.get(k) or "").strip() for k in ("city", "state", "zip")]
    for e in extra:
        if e and e.lower() not in addr.lower():
            addr = f"{addr}, {e}" if addr else e
    return addr


def _fmt_vacant(rec: dict) -> str:
    """'yes' / 'no' / 'not on record' for the vacant flag.

    75 regression: in this API the flag sits INSIDE the property address
    object under the 'address' key (address.vacant), not at the record top
    level, so the old top-level-only read returned 'not on record' even when
    the record said vacant=True (Cleveland). Read the property address object
    first, then fall back to any top-level field, and say 'not on record' only
    when the value is genuinely absent/null (never when it is a real False).
    Only the PROPERTY address is read here - never owner.address.vacant, which
    is the owner's mailing address and a different fact."""
    addr = rec.get("address") or rec.get("property_address")
    sources: list[dict] = []
    if isinstance(addr, dict):
        sources.append(addr)
    sources.append(rec)
    for src in sources:
        for k in ("vacant", "is_vacant", "vacancy", "property_vacant"):
            v = src.get(k)
            if isinstance(v, bool):
                return "yes" if v else "no"
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return "yes" if v else "no"
            if isinstance(v, str) and v.strip():
                s = v.strip().lower()
                if s in ("yes", "true", "vacant", "1", "y"):
                    return "yes"
                if s in ("no", "false", "occupied", "0", "n"):
                    return "no"
    return "not on record"


def _fallback_answer(api: Sift, uuid: str, q_text: str, q_id: str,
                     notes: list[dict]) -> str:
    """Build a record-facts-ONLY answer (no model output, no recommendation, no
    inferred numbers). Verified record facts + open tasks with their text
    (offer limits verbatim) + the holiday playbook quoted. Anything not on the
    record is stated as 'not on record'. (CEO-1219-FALLBACK)"""
    lines = [FALLBACK_PREFIX,
             "The AI teammate could not be reached, so this is only what the "
             "record already holds - no estimate, no recommendation.",
             ""]

    # --- Record facts (address street / status / tags), 'not on record' if missing
    facts: list[str] = []
    try:
        rec = api.get_property(uuid)
        addr = _fmt_address(rec)
        status = rec.get("status") or rec.get("lead_status") or ""
        tags = rec.get("tags") or rec.get("tag_names") or []
        if isinstance(tags, list):
            tags = [str(t.get("name") if isinstance(t, dict) else t) for t in tags]
        facts.append(f"address: {addr}" if addr else "address: not on record")
        facts.append(f"status: {status}" if status else "status: not on record")
        facts.append(f"vacant: {_fmt_vacant(rec)}")
        facts.append(f"tags: {', '.join(tags)}" if tags else "tags: not on record")
    except SiftError:
        facts.append("record fields: not on record (read failed)")
    lines.append("Record facts:")
    lines += [f"- {f}" for f in facts]
    lines.append("")

    # --- Open tasks WITH their full note text (this is where offer limits live)
    lines.append("Open tasks:")
    try:
        tks = api.tasks(uuid, max_rows=20)
        if tks:
            for t in tks[:20]:
                title = t.get("title") or t.get("name") or ""
                due = t.get("due_date") or t.get("due") or ""
                lines.append(f"- {title} (due {due})" if title else "- (untitled task)")
                note = (t.get("notes") or t.get("note") or "").strip()
                lines.append(f"    note: {note}" if note else "    note: not on record")
        else:
            lines.append("- none open")
    except SiftError:
        lines.append("- not on record (read failed)")
    lines.append("")

    # --- Holiday playbook, quoted verbatim
    pb = _holiday_playbook()
    lines.append("Holiday playbook:")
    lines.append(pb if pb else "not on record")
    lines.append("")

    body = "\n".join(lines)
    # Last-4 only / no raw phones or emails, same as the model path.
    names = re.findall(r"owner_name \(FACT\): (.+)", body)
    body = redact(body, names=names)
    return f"{body}\n\n{FALLBACK_FOOTER}\n\n[ai-qa re:{q_id}]"


def answer_one(api: Sift, orc: OpenRouterClient, brain: str, uuid: str,
               q_note: dict, *, dry_run: bool) -> dict:
    """Draft and (unless dry_run) post ONE A: note for one Q: note."""
    q_id = _q_id(q_note)
    q_text = _text(q_note)

    # Fail closed with no brain (e8 item 3b): no brain = no standards, so never
    # draft. Post nothing and do NOT mark the Q: answered, so a later run with a
    # brain loaded retries. Mirrors the /chat no-brain guard.
    if not (brain or "").strip():
        log_event(LOG, "qa_no_brain", uuid=uuid, q_id=q_id)
        return {"uuid": uuid, "q_id": q_id, "error": "no_brain"}

    notes = api.messages(uuid, max_rows=100)

    # Re-check dedupe right before writing (another run may have answered it).
    if q_id in _answered_q_ids(notes):
        log_event(LOG, "qa_already_answered", uuid=uuid, q_id=q_id)
        return {"uuid": uuid, "q_id": q_id, "skipped": "already_answered"}

    # Forced record-only path (Sunday-gate test switch): bypass the model
    # entirely and post the fallback note, so the record-only path can be proven
    # on internal ids without a real outage. (CEO-1219-FALLBACK)
    if FORCE_RECORD_ONLY:
        note = _fallback_answer(api, uuid, q_text, q_id, notes)
        if dry_run:
            log_event(LOG, "qa_dry_run", uuid=uuid, q_id=q_id,
                      chars=len(note), mode="record_only_forced")
            return {"uuid": uuid, "q_id": q_id, "dry_run": True,
                    "draft": note, "mode": "record_only"}
        api.add_note(uuid, note)
        log_event(LOG, "qa_posted", uuid=uuid, q_id=q_id,
                  chars=len(note), mode="record_only_forced")
        return {"uuid": uuid, "q_id": q_id, "posted": True, "mode": "record_only"}

    context = _record_context(api, uuid, notes)
    # Minimize + redact before the prompt leaves the box (CEO-1219-ORCONFIG #6).
    # qa_note is a CONFIDENTIAL task: it routes ZDR-only, but we still strip
    # identifiers the model doesn't need. Collect explicit owner names so the
    # redactor can replace them, then scrub phones / emails / street numbers.
    names = re.findall(r"owner_name \(FACT\): (.+)", context)
    context = redact(context, names=names)
    q_text_safe = redact(q_text, names=names)
    system = (brain + "\n\n"
              "You are drafting an internal note, never a seller message. "
              "Label every claim FACT / SELLER SAID / ESTIMATE / MISSING. "
              "Never invent comps, values, repairs or history; unknown = MISSING. "
              "Output EXACTLY this shape:\n"
              "A: (AI draft)\n"
              "<one-line answer>\n"
              "What we know:\n"
              "- <item> [FACT|SELLER SAID|ESTIMATE|MISSING]\n"
              "Next step: <one step>\n"
              "Needs Kaycie? No   (or: Yes: <what>, <why>, <by when>)")
    user = f"Rahaf's question:\n{q_text_safe}\n\nRecord context:\n{context}"

    try:
        draft = orc.complete("qa_note",
                             [{"role": "system", "content": system},
                              {"role": "user", "content": user}],
                             max_tokens=2000).strip()
    except AIUnavailable as e:
        # CEO-1219-FALLBACK: the model/ZDR route is unavailable, but Rahaf still
        # gets a plain answer built from retrieved data ONLY (record facts, open
        # tasks incl. offer limits verbatim, holiday playbook quoted). No model
        # output, no recommendation, no inferred numbers. SAME dedupe marker, so
        # this Q: is marked answered and won't be double-posted later.
        log_event(LOG, "qa_ai_unavailable", uuid=uuid, q_id=q_id, detail=str(e))
        note = _fallback_answer(api, uuid, q_text, q_id, notes)
        if dry_run:
            log_event(LOG, "qa_dry_run", uuid=uuid, q_id=q_id,
                      chars=len(note), mode="record_only")
            return {"uuid": uuid, "q_id": q_id, "dry_run": True,
                    "draft": note, "mode": "record_only"}
        api.add_note(uuid, note)
        log_event(LOG, "qa_posted", uuid=uuid, q_id=q_id,
                  chars=len(note), mode="record_only")
        return {"uuid": uuid, "q_id": q_id, "posted": True, "mode": "record_only"}
    except SpendCapReached as e:
        log_event(LOG, "qa_spend_cap", uuid=uuid, q_id=q_id, detail=str(e))
        return {"uuid": uuid, "q_id": q_id, "error": "spend_cap"}

    if not draft.startswith(A_PREFIX):
        draft = A_PREFIX + "\n" + draft
    # Footer lives in code (e8 condition), appended regardless of model output.
    note = f"{draft}\n\n{FOOTER}\n\n[ai-qa re:{q_id}]"

    if dry_run:
        log_event(LOG, "qa_dry_run", uuid=uuid, q_id=q_id, chars=len(note))
        return {"uuid": uuid, "q_id": q_id, "dry_run": True, "draft": note}

    api.add_note(uuid, note)
    log_event(LOG, "qa_posted", uuid=uuid, q_id=q_id, chars=len(note))
    return {"uuid": uuid, "q_id": q_id, "posted": True}


def process_record(api: Sift, orc: OpenRouterClient, brain: str, uuid: str,
                   *, dry_run: bool) -> list[dict]:
    """Answer every pending Q: on one record (one A: note each, dedup-safe)."""
    notes = api.messages(uuid, max_rows=100)
    results = []
    for q in pending_questions(notes):
        results.append(answer_one(api, orc, brain, uuid, q, dry_run=dry_run))
    return results
