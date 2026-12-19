"""Shared acquisitions-teammate answer path (e8 items A + B).

One place that assembles the model messages for a teammate question, so the live
/chat webhook and the e2e scenario harness exercise the IDENTICAL brain + labeling
rules + DataSift retrieval. Keeping them shared is the point: the Saturday e2e has
to prove what /chat actually does, not a parallel copy.

This module does NOT call the model and does NOT catch model errors — the caller
owns the OpenRouterClient and its AITimeout / AIUnavailable / SpendCapReached /
CallCapReached handling, so /chat's fail-closed behavior is unchanged. It also
does NOT verify Chat auth or write anything. Retrieval is read-only.
"""
from __future__ import annotations

import os

from logging_config import log_event

# Verbatim teammate labeling rules — moved here unchanged from chat() so both
# callers use the same wording. Appended to 75's brain as the system prompt.
TEAMMATE_INSTRUCTIONS = (
    "\n\nYou are answering a teammate in Google Chat, never a "
    "seller. Be substantive and specific. Label every claim "
    "FACT / SELLER-SAID / ESTIMATE / MISSING. Never invent comps, "
    "values, repairs or history; unknown = MISSING. If you need a "
    "record read you don't have, say exactly what to pull.")

# Prefix prepended to the brain context so the model treats the attached block as
# ground-truth DataSift facts, not the teammate's assertions.
_CONTEXT_PREFIX = (
    "\n\nThe following is a live READ from DataSift for a record the teammate "
    "referenced. Treat every line as FACT from the CRM. If a figure the teammate "
    "needs is not in this block, it is MISSING — do not guess it.\n\n")


def retrieve_context(text: str, *, log=None, run_id: str = "") -> str:
    """Best-effort live DataSift context for a teammate question.

    uuid-first: if the question carries a record uuid we pull that record
    (read-only) and return a FACT-labelled block. No uuid, no DataSift key, or a
    read error -> empty string, and the teammate answers from the brain and says
    what to pull. Never raises. Logs only whether a record was attached (never the
    uuid, address, or any field value)."""
    try:
        from retrieval import find_uuid, record_context
    except Exception:  # noqa: BLE001 - retrieval unavailable -> no context
        return ""
    uuid = find_uuid(text)
    if not uuid:
        return ""
    if not os.environ.get("REISIFT_API_KEY"):
        return ""
    try:
        from sift_client import Sift
        api = Sift()
        block = record_context(api, uuid)
    except Exception:  # noqa: BLE001 - any read failure -> no context, not a 500
        if log is not None:
            log_event(log, "chat_retrieve_failed", run_id=run_id)
        return ""
    if log is not None:
        log_event(log, "chat_record_attached", run_id=run_id,
                  record_attached=bool(block))
    return block or ""


def build_messages(brain_text: str, question: str, context: str = "") -> list[dict]:
    """Assemble the [system, user] messages for one teammate question.

    system = 75's brain + the teammate labeling rules (+ the live record block,
    when one was retrieved). The caller passes this straight to
    orc.complete("acquisitions_brain", ...)."""
    sys_prompt = brain_text + TEAMMATE_INSTRUCTIONS
    if context:
        sys_prompt += _CONTEXT_PREFIX + context
    return [{"role": "system", "content": sys_prompt},
            {"role": "user", "content": question}]
