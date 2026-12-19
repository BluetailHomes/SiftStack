"""Live DataSift record retrieval for the acquisitions teammate (e8 item A).

READ-ONLY. Given a record uuid (passed explicitly by a caller, or found in a
teammate's Chat question), this pulls the record + open tasks + recent notes
from DataSift and returns a compact, fully FACT-labelled context block for the
brain. It never writes and never contacts a seller.

Design choices that keep the Saturday demo reliable:
  * uuid-first. get_property(uuid) is the proven-safe read already used by the
    Q:/A: path, so feeding the two real records by uuid proves live retrieval
    with real street names without guessing any schema.
  * The record's address is a NESTED object ({street, city, state, zip}), not a
    flat string, so it is flattened here; otherwise the model would see a dict
    repr instead of the real street address. (The Q:/A: _record_context has the
    same latent dict issue on nested-address records — flagged to 75/e8; not
    touched here to avoid churn on committed+tested code.)
  * Resolving a free-text street address to a uuid is deliberately NOT done by
    guessing the internal-search `must` schema (no address text key is
    documented, and a wrong guess silently returns nothing or 400s). When a
    question has no uuid, retrieval returns nothing and the teammate answers
    from the brain and says exactly what to pull. No broken demo, no fabrication.

Nothing here is gated by RUN_AGAINST_SELLERS: reads are always safe. Only writes
(the Q:/A: note path) are gated, and this module performs none.
"""
from __future__ import annotations

import re

from sift_client import Sift, SiftError

# Full canonical uuid only. A bare 8-hex token is too easy to match in prose
# (and in dollar/zip/date noise), so we require the dashed uuid a caller or a
# pasted record link would carry.
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def find_uuid(text: str) -> str | None:
    """The first canonical record uuid in free text, or None."""
    m = _UUID_RE.search(text or "")
    return m.group(0) if m else None


def _flat_address(rec: dict) -> str:
    """Flatten DataSift's nested address object to one line. Accepts either a
    nested {street,city,state,zip} object or an already-flat string."""
    a = rec.get("property_address")
    if not a:
        a = rec.get("address") or ""
    if isinstance(a, dict):
        parts = [
            a.get("street"),
            a.get("city"),
            a.get("state"),
            a.get("zip") or a.get("zip_code") or a.get("postal_code"),
        ]
        return ", ".join(str(p).strip() for p in parts if p)
    return str(a).strip()


def _note_text(note: dict) -> str:
    # Full phone numbers in note bodies are redacted to the last 4 before the
    # string can reach the model prompt (e8 GO 12-19 ORCONFIG safeguard). Uses
    # the same _redact_phones defined below (resolved at call time).
    return _redact_phones((note.get("message") or "").strip())


# Full US phone numbers in task/note text are redacted to the last 4 before the
# string ever reaches the model prompt (e8 GO 12-19, privacy condition 2). The
# pattern needs a 3-3-4 digit shape, so dollar amounts ($72,000), ZIPs and ISO
# dates are left untouched; already-masked "..0628" fragments are left as-is.
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?(\d{4})(?!\d)")


def _redact_phones(s: str) -> str:
    return _PHONE_RE.sub(lambda m: "..." + m.group(1), s or "")


def record_context(api: Sift, uuid: str, *, max_notes: int = 12,
                   max_tasks: int = 20) -> str:
    """A compact, factual context block for the brain: record fields + open
    tasks + recent notes. Every line is a DataSift FACT; nothing is invented.
    On a read error the block says the record could not be read, so the teammate
    reports MISSING rather than guessing."""
    lines: list[str] = [f"RECORD (FACT): {uuid}"]
    try:
        rec = api.get_property(uuid) or {}
    except SiftError as e:
        return f"RECORD {uuid}: could not be read ({type(e).__name__}). Treat as MISSING."
    if not rec:
        return f"RECORD {uuid}: not found. Treat as MISSING."

    addr = _flat_address(rec)
    if addr:
        lines.append(f"property_address (FACT): {addr}")
    status = rec.get("status") or rec.get("lead_status")
    if status:
        lines.append(f"status (FACT): {status}")
    for k in ("owner_name", "notice_type", "county"):
        v = rec.get(k)
        if v:
            lines.append(f"{k} (FACT): {v}")

    try:
        tks = api.tasks(uuid, max_rows=max_tasks) or []
    except SiftError:
        tks = []
    if tks:
        lines.append("OPEN TASKS (FACT):")
        for t in tks[:max_tasks]:
            title = _redact_phones((t.get("title") or t.get("name") or "").strip())
            due = t.get("due_date") or t.get("due") or ""
            lines.append(f"  - {title} (due {due})" if due else f"  - {title}")
            # The task's instructions/limits live in the notes field; render the
            # WHOLE note (redacted, no truncation) so the teammate can state the
            # authorized decision limit instead of guessing. The $72,000-style
            # "YOUR LIMIT" line sits past char 400 in real tasks, so a note[:400]
            # cut dropped the one fact the answer needed. Tasks are short,
            # team-authored instructions and are phone-redacted above.
            # (/chat task-note fix, e8 GO 12-19; same defect class as Bug B.)
            note = _redact_phones((t.get("notes") or "").strip())
            if note:
                lines.append(f"      note (FACT): {note}")

    try:
        notes = api.messages(uuid, max_rows=max_notes) or []
    except SiftError:
        notes = []
    recent = [f"  - {_note_text(n)[:400]}" for n in notes[:max_notes] if _note_text(n)]
    if recent:
        lines.append("RECENT NOTES (FACT, newest first):")
        lines.extend(recent)

    return "\n".join(lines)
