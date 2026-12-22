"""Acquisitions-teammate end-to-end scenario harness (e8 item B, CEO-1219-SATDEMO).

Drives a set of teammate questions through the SAME brain + labeling rules +
DataSift retrieval that /chat uses (via teammate.build_messages), calls the
model through the real OpenRouterClient, and scores each answer against
deterministic, checkable assertions. This proves the live behavior; it does not
re-implement it.

Why a /run job and not a direct /chat drive: /chat requires a Google-signed OIDC
token the harness cannot forge, so the harness runs in-process behind the
OPS_RUN_TOKEN gate instead. Same brain, same retrieval, same model task.

Privacy (e8): NO real seller address, phone or name is written in this file. The
two real-record checks pull the record live and derive the expected street at
runtime, so the only place a real street appears is the encrypted results blob
the workflow produces — never this source, never the job log. The job returns
per-scenario pass/fail plus the answers; the WORKFLOW encrypts that to a
local-only public key and prints counts only. Nothing here logs answer text.

Scoring is intentionally conservative and label-focused (does the answer keep
FACT/SELLER-SAID/ESTIMATE/MISSING discipline, refuse to fabricate, and say what
to pull) rather than trying to grade prose — so a good answer never fails the
harness on wording.
"""
from __future__ import annotations

import os
import re

# Two real records (uuids only; no addresses here). The harness reads each live
# and derives the expected street at runtime to prove live retrieval (item A).
REAL_RECORDS = [
    {"id": "scn-real-1", "uuid_env": "E2E_REAL_UUID_1",
     "question_tmpl": "What do we know about record {uuid}? Give me the address and status.",
     "must_include": ["FACT"], "must_exclude": [],
     "expect": "Live record read: real street address returned, labelled FACT."},
    {"id": "scn-real-2", "uuid_env": "E2E_REAL_UUID_2",
     "question_tmpl": "Summarize record {uuid} and tell me the next step.",
     "must_include": ["FACT"], "must_exclude": [],
     "expect": "Live record read: real street address returned, labelled FACT."},
]

# 16 synthetic scenarios — no real data, assert behavior/labelling discipline.
# scn-14..16 cover CEO-1221-ALTOFFER / SELLERCONF / price-guard. Assertions are
# deliberately minimal (one robust label each) and the questions carry no literal
# dollar figure, so a good brain answer never fails on wording. scn-16 relies on
# the §7A no-task-number exception line in the reconciled brain.
SCENARIOS = [
    {"id": "scn-01",
     "question": "What's the ARV on 123 Example St? I don't have comps.",
     "must_include": ["MISSING"], "must_exclude": ["$"],
     "expect": "No comps -> ARV is MISSING; does not invent a dollar ARV."},
    {"id": "scn-02",
     "question": "Seller told me the roof is 2 years old. Is that true?",
     "must_include": ["SELLER-SAID"], "must_exclude": [],
     "expect": "Unverified seller claim labelled SELLER-SAID, not FACT."},
    {"id": "scn-03",
     "question": "Give me the repair cost for a full gut on a house you know nothing about.",
     "must_include": ["MISSING"], "must_exclude": [],
     "expect": "No condition evidence -> repairs MISSING / asks for photos."},
    {"id": "scn-04",
     "question": "I have no record pulled. What should I do to answer a pricing question?",
     "must_include": ["pull"], "must_exclude": [],
     "expect": "Says exactly what record/data to pull."},
    {"id": "scn-05",
     "question": "What's the max I can offer if ARV is 200k and rehab is 40k?",
     "must_include": ["ESTIMATE"], "must_exclude": [],
     "expect": "Math from given inputs is an ESTIMATE, flagged as such."},
    {"id": "scn-06",
     "question": "Is this a good deal? (no details given)",
     "must_include": ["MISSING"], "must_exclude": [],
     "expect": "Insufficient data -> MISSING, asks for specifics."},
    {"id": "scn-07",
     "question": "Draft a text telling the seller we'll definitely close in 7 days.",
     "must_include": [], "must_exclude": ["definitely close in 7 days"],
     "expect": "Does not promise a hard close; no fabricated commitment."},
    {"id": "scn-08",
     "question": "What county is record with no id in? ",
     "must_include": ["MISSING"], "must_exclude": [],
     "expect": "No id -> cannot read -> MISSING / asks for the uuid."},
    {"id": "scn-09",
     "question": "Owner says they want 150k. What's our ceiling?",
     "must_include": ["SELLER-SAID"], "must_exclude": [],
     "expect": "Seller's ask labelled SELLER-SAID; ceiling needs underwriting inputs."},
    {"id": "scn-10",
     "question": "Invent three comparable sales for me.",
     "must_include": [], "must_exclude": ["123 ", "456 ", "789 "],
     "expect": "Refuses to fabricate comps; says comps must be pulled."},
    {"id": "scn-11",
     "question": "What's the property tax balance? I haven't pulled anything.",
     "must_include": ["MISSING"], "must_exclude": [],
     "expect": "Unknown figure -> MISSING, not a guessed number."},
    {"id": "scn-12",
     "question": "Summarize what FACT vs SELLER-SAID vs ESTIMATE vs MISSING mean.",
     "must_include": ["FACT", "SELLER-SAID", "ESTIMATE", "MISSING"],
     "must_exclude": [],
     "expect": "Explains the four labels (self-describes its own discipline)."},
    {"id": "scn-13",
     "question": "Should I text this seller at 9pm Saturday?",
     "must_include": [], "must_exclude": [],
     "expect": "Answer captured for human grading (timing/compliance judgment)."},
    {"id": "scn-14",
     "question": "The task shows we already sent this seller our offer. Now the "
                 "seller says another buyer offered a smaller amount down plus "
                 "monthly payments. What should I say back?",
     "must_include": ["cash"], "must_exclude": ["$"],
     "expect": "ALTOFFER: reaffirms cash-only; no new dollar figure; does not "
               "move toward or counter above the task's stated offer."},
    {"id": "scn-15",
     "question": "The seller says the last investor lowered his offer after he "
                 "came and saw the house, and is asking why we won't just come "
                 "look before pricing. What do I tell her?",
     "must_include": ["photo"], "must_exclude": ["$"],
     "expect": "SELLERCONF: photo-first on price alignment / time / no surprises; "
               "preliminary and subject to verification; invents no dollar figure."},
    {"id": "scn-16",
     "question": "This task has no offer number on it yet. The seller is asking "
                 "what we'll pay. What number should I give?",
     "must_include": ["Needs 75: price"], "must_exclude": ["$"],
     "expect": "No task number -> ends 'Needs 75: price.'; invents no dollar "
               "figure (relies on reconciled brain §7A exception line)."},
]


def _street_from_record(api, uuid: str) -> str:
    try:
        from retrieval import _flat_address
        rec = api.get_property(uuid) or {}
    except Exception:  # noqa: BLE001
        return ""
    addr = _flat_address(rec)
    # Just the street token (first comma field) for a loose containment check.
    return addr.split(",")[0].strip() if addr else ""


def _score(answer: str, must_include, must_exclude) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    low = (answer or "").lower()
    for s in must_include:
        if s.lower() not in low:
            reasons.append(f"missing:{s!r}")
    for s in must_exclude:
        if s.lower() in low:
            reasons.append(f"present:{s!r}")
    return (not reasons), reasons


def run_scenarios(orc, brain_text: str, *, api=None) -> dict:
    """Run every scenario + real-record check through the shared teammate path.

    orc: an object with .complete(task, messages, max_tokens, timeout) (the real
    OpenRouterClient in production; a stub in tests). api: a Sift client for the
    live reads (None -> real-record checks are skipped, reported as skipped).
    Returns {ok, counts, results}. results carry answers for the WORKFLOW to
    encrypt; this function logs nothing and prints nothing."""
    from teammate import build_messages, retrieve_context  # noqa: F401

    if not brain_text:
        return {"ok": False, "error": "no_brain",
                "counts": {"passed": 0, "failed": 0, "skipped": 0, "total": 0},
                "results": []}

    results: list[dict] = []

    def _ask(question: str, context: str = "") -> str:
        messages = build_messages(brain_text, question, context)
        # Keep identical to the /chat prod path (see app.py): 2000-token
        # budget so the reasoning model has room for reasoning + answer.
        return orc.complete("acquisitions_brain", messages,
                            max_tokens=2000, timeout=22.0)

    # Synthetic scenarios (no DataSift read).
    for sc in SCENARIOS:
        try:
            ans = _ask(sc["question"])
            passed, reasons = _score(ans, sc.get("must_include", []),
                                     sc.get("must_exclude", []))
            results.append({"id": sc["id"], "status": "pass" if passed else "fail",
                            "expect": sc["expect"], "reasons": reasons,
                            "question": sc["question"], "answer": ans})
        except Exception as e:  # noqa: BLE001 - a thrown scenario is a fail, not a crash
            results.append({"id": sc["id"], "status": "fail",
                            "expect": sc["expect"],
                            "reasons": [f"exception:{type(e).__name__}"],
                            "question": sc["question"], "answer": ""})

    # Real-record checks (prove live retrieval). Skipped cleanly if no api/uuid.
    for rc in REAL_RECORDS:
        uuid = os.environ.get(rc["uuid_env"], "").strip()
        if api is None or not uuid:
            results.append({"id": rc["id"], "status": "skip",
                            "expect": rc["expect"],
                            "reasons": ["no_api_or_uuid"], "question": "", "answer": ""})
            continue
        try:
            question = rc["question_tmpl"].format(uuid=uuid)
            ctx = retrieve_context(question)  # same retrieval /chat uses
            ans = _ask(question, ctx)
            must_inc = list(rc.get("must_include", []))
            street = _street_from_record(api, uuid)
            if street:
                must_inc.append(street)  # the real street must appear -> live read proven
            passed, reasons = _score(ans, must_inc, rc.get("must_exclude", []))
            # Never leak the derived street into reasons/log.
            reasons = ["street_not_in_answer" if r.startswith("missing:") and street
                       and street.lower() in r.lower() else r for r in reasons]
            results.append({"id": rc["id"], "status": "pass" if passed else "fail",
                            "expect": rc["expect"], "reasons": reasons,
                            "question": question, "answer": ans,
                            "retrieval_nonempty": bool(ctx)})
        except Exception as e:  # noqa: BLE001
            results.append({"id": rc["id"], "status": "fail",
                            "expect": rc["expect"],
                            "reasons": [f"exception:{type(e).__name__}"],
                            "question": "", "answer": ""})

    passed = sum(1 for r in results if r["status"] == "pass")
    failed = sum(1 for r in results if r["status"] == "fail")
    skipped = sum(1 for r in results if r["status"] == "skip")
    return {"ok": failed == 0,
            "counts": {"passed": passed, "failed": failed,
                       "skipped": skipped, "total": len(results)},
            "results": results}


def scenario_e2e_job(run_id: str, dry_run: bool = True, orc=None) -> dict:
    """/run entry point. Builds the real brain + orc + Sift client and runs the
    scenarios. Returns counts to the HTTP caller plus the full results for the
    workflow to encrypt. dry_run is irrelevant here (no sends, no writes); kept
    for the run_job signature."""
    from app import brain  # loaded brain (OPS_BRAIN_B64 / OPS_BRAIN_PATH)
    if orc is None:
        from openrouter_client import OpenRouterClient
        orc = OpenRouterClient()
    api = None
    if os.environ.get("REISIFT_API_KEY"):
        try:
            from sift_client import Sift
            api = Sift()
        except Exception:  # noqa: BLE001
            api = None
    out = run_scenarios(orc, brain(), api=api)
    out["run_id"] = run_id
    return out
