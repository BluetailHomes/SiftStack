"""Dry QALIVE/FALLBACK test runner (69). No posting, no deploy.

Runs the Q: path (process_record dry_run), the /chat path (build_messages +
orc.complete), and the model-off FALLBACK path against local brain. Writes a
report to output/tech_69/<date>/. Logs status/ids only; redacts full phones.
"""
import os, re, sys, json, argparse, datetime, hashlib, pathlib

os.environ.setdefault("QA_SCAN_THREAD", "0")  # never start the scan loop here
sys.path.insert(0, os.path.dirname(__file__))

from sift_client import Sift
from openrouter_client import OpenRouterClient, AIUnavailable, SpendCapReached
from teammate import build_messages, retrieve_context, TEAMMATE_INSTRUCTIONS
import qa_processor as qp

PHONE_RE = re.compile(r"\b\d{3}\D?\d{3}\D?\d{4}\b")
FOOTER_SNIP = qp.FOOTER[:24] if hasattr(qp, "FOOTER") else ""
MARKER_RE = qp.MARKER_RE


def _norm(t):  # mirror app._normalize_brain (strip BOM / CRLF)
    return t.replace("\r\n", "\n").replace("﻿", "").strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", required=True)
    ap.add_argument("--records", nargs="+", required=True)
    ap.add_argument("--chat", nargs="+", default=[])
    ap.add_argument("--out", required=True)
    ap.add_argument("--qnote", default="",
                    help="synthetic Q: text to drive answer_one when the record "
                         "carries no live Q: note (internal dry test)")
    a = ap.parse_args()

    raw = open(a.brain, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()[:12]
    brain = _norm(raw.decode("utf-8"))

    api = Sift()
    orc = OpenRouterClient()
    rep = {"brain_sha_local": sha, "brain_bytes": len(raw),
           "ts": datetime.datetime.now().isoformat(timespec="seconds"),
           "q_path": [], "fallback": [], "chat": [], "last4_check": []}

    def leak(s):
        return PHONE_RE.findall(s or "")

    # A synthetic Q: note lets us exercise answer_one against a record that
    # carries no LIVE Q: note (these internal ids are real seller history, not
    # seeded test records). q_id is stable so the [ai-qa re:<id>] marker shows.
    def _syn(uuid):
        return {"id": f"dryq-{uuid[:8]}", "message": a.qnote}

    def _collect(uuid, force):
        if force:
            os.environ["QA_FORCE_RECORD_ONLY"] = "1"
        else:
            os.environ["QA_FORCE_RECORD_ONLY"] = "0"
        try:
            qp.FORCE_RECORD_ONLY = force  # module read env at import; set directly
            if a.qnote:
                return [qp.answer_one(api, orc, brain, uuid, _syn(uuid),
                                      dry_run=True)]
            return qp.process_record(api, orc, brain, uuid, dry_run=True)
        finally:
            qp.FORCE_RECORD_ONLY = False
            os.environ["QA_FORCE_RECORD_ONLY"] = "0"

    # ---- Q: path (model draft, dry) ----
    for uuid in a.records:
        try:
            res = _collect(uuid, force=False)
        except Exception as e:
            rep["q_path"].append({"uuid": uuid, "error": type(e).__name__,
                                   "detail": str(e)[:120]})
            continue
        for r in res:
            body = r.get("body") or r.get("draft") or ""
            rep["q_path"].append({
                "uuid": uuid, "q_id": r.get("q_id"), "mode": r.get("mode"),
                "posted": r.get("posted", False), "dry_run": r.get("dry_run"),
                "has_footer": bool(FOOTER_SNIP and FOOTER_SNIP in body),
                "has_marker": bool(MARKER_RE.search(body)),
                "body": body})
            rep["last4_check"].append({"uuid": uuid, "src": "q_note",
                                        "full_phone_hits": len(leak(body))})

    # ---- FALLBACK path (model forced off) ----
    for uuid in a.records:
        try:
            res = _collect(uuid, force=True)
        except Exception as e:
            rep["fallback"].append({"uuid": uuid, "error": type(e).__name__,
                                    "detail": str(e)[:120]})
            continue
        for r in res:
            body = r.get("body") or r.get("draft") or ""
            rep["fallback"].append({
                "uuid": uuid, "q_id": r.get("q_id"), "mode": r.get("mode"),
                "posted": r.get("posted", False),
                "has_ai_unavailable_label": qp.FALLBACK_PREFIX in body,
                "has_fallback_footer": qp.FALLBACK_FOOTER in body,
                "has_marker": bool(MARKER_RE.search(body)), "body": body})
            rep["last4_check"].append({"uuid": uuid, "src": "fallback",
                                        "full_phone_hits": len(leak(body))})
    os.environ["QA_FORCE_RECORD_ONLY"] = "0"

    # ---- /chat path ----
    for q in a.chat:
        ctx = retrieve_context(q, run_id="dry")
        msgs = build_messages(brain, q, ctx)
        try:
            ans = orc.complete("acquisitions_brain", msgs,
                               max_tokens=2000, timeout=30.0)
        except AIUnavailable:
            ans = ("AI unavailable - record facts only:\n\n" + ctx.strip()) \
                if (ctx or "").strip() else "[AI_UNAVAILABLE_MSG]"
        except SpendCapReached:
            ans = "[SPEND_CAP]"
        except Exception as e:
            ans = f"[ERR {type(e).__name__}]"
        rep["chat"].append({"q": q, "answer": ans,
                            "ctx_full_phone_hits": len(leak(ctx)),
                            "ans_full_phone_hits": len(leak(ans)),
                            "mentions_A_draft": "A: (AI draft)" in ans})

    out = pathlib.Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False), "utf-8")
    print("WROTE", out, "sha", sha)
    print("q_path", len(rep["q_path"]), "fallback", len(rep["fallback"]),
          "chat", len(rep["chat"]))
    tot = sum(x["full_phone_hits"] for x in rep["last4_check"])
    cleak = sum(x["ctx_full_phone_hits"] + x["ans_full_phone_hits"]
                for x in rep["chat"])
    print("FULL_PHONE_LEAKS note=", tot, "chat=", cleak)
    print("spent_usd", getattr(orc, "spent_usd", "n/a"))


if __name__ == "__main__":
    main()
