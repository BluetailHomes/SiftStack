"""SMS auto-responder for the Jackson Priority 1 drip (draft mode first).

Watches DataSift's account-wide activity feed for inbound texts, classifies each one
against docs/sms_reply_rules.md with Claude, and either:

  draft mode (default): writes the suggested reply + proposed phone/status changes to the
      record's message board and pings Slack. Nothing is sent to the seller.
  auto mode: (not enabled yet) sends the reply in-thread for the safe categories and applies
      the bookkeeping; hand-raise categories get a holding reply and a human ping.

Idempotent across runs: every handled inbound gets a "[auto-reply <sms-id>]" marker on the
record's message board, so re-polling the same window never double-handles a text.

Usage:
  python src/sms_auto_responder.py --since-minutes 20            # draft mode
  python src/sms_auto_responder.py --since-minutes 1500 --dry-run  # classify only, write nothing
  python src/sms_auto_responder.py --mode auto                     # refuses until SEND is wired

Env: REISIFT_API_KEY (required), ANTHROPIC_API_KEY (required), SLACK_WEBHOOK_URL / GOOGLE_CHAT_WEBHOOK_URL (optional),
     SMS_RESPONDER_MODEL (optional, default claude-sonnet-5-5), OUR_LINES (optional, comma list).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm_client  # noqa: E402

log = logging.getLogger("sms_auto_responder")

BASE = "https://apiv2.reisift.io/api/internal"
RULES_PATH = Path(__file__).resolve().parent.parent / "docs" / "sms_reply_rules.md"
OUT_DIR = Path(__file__).resolve().parent.parent / "output" / "auto_responder"

# Lines Bluetail owns (recognition only: our own tests, inbound texts from these are our own tests).
# Full numbers are kept out of this public repo (Kaycie's rule): they come from the OUR_LINES
# repo secret on GitHub Actions, or OUR_LINES= in the local .env (comma list). Last 4 for reference:
#   morning A-E ..5235 ..3316 ..9952 ..1724 ..1637 | F-K ..3277 ..9978 ..3059 ..1107 ..6610 ..3022
#   afternoon ..4051 ..0226 ..0554 | call ..9485 ..5422 ..0448 ..0146 ..3574 ..9386 ..1645
#   legacy OK/NM ..1708 ..1714 | KC overflow ..3401 ..0577 ..0239 (11-16)
#   STL1-6 ..0848 ..8613 ..8544 ..2873 ..8717 ..1955 (11-29) | OK local ..1896 ..9101 ..1734 ..4156 (12-12)
DEFAULT_OUR_LINES: set[str] = set()   # kept empty on purpose; see OUR_LINES above

CATEGORIES_SAFE = {
    "who_is_this", "pushback", "not_owner", "wrong_number", "text_only",
    "owner_not_selling", "tenant", "rental_owner", "has_realtor", "stop", "scam_question",
}
CATEGORIES_HUMAN = {"call_me", "price_question", "interest", "counter", "probate_death", "already_sold", "unclear"}
ALL_CATEGORIES = CATEGORIES_SAFE | CATEGORIES_HUMAN

# Opt-out keywords. FCC 26-67 (effective 2026-11-25) lets a texter limit opt-outs to reply keywords
# only if all seven work: STOP, QUIT, END, REVOKE, OPT OUT, CANCEL, UNSUBSCRIBE. A reply that is just
# one of these is a stop without asking the classifier. Longer wording ("stop texting me about my
# house") still goes to the classifier and the rulebook.
OPT_OUT_KEYWORDS = {"stop", "quit", "end", "revoke", "opt out", "optout", "cancel", "unsubscribe",
                    "stop all", "remove me"}


def is_opt_out_keyword(text: str) -> bool:
    """True when the whole message is one opt-out keyword (case, punctuation and spacing ignored)."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", text or "")).strip().lower() in OPT_OUT_KEYWORDS


# Opt-out said in words, anywhere in the message (f5 fix a, 2026-12-02): "Stop texting me" is an
# opt-out, not pushback. Text-focused on purpose: "don't call me, text me" is text_only, not a DNC.
_OPT_OUT_PHRASE = re.compile(
    r"\bstop (?:texting|txting|messaging|contacting|sending|bothering|harass\w*)\b"
    r"|\b(?:don'?t|do not|never|quit|no more) (?:text\w*|messag\w*|contact\w*)\b(?! me (?:instead|only))"
    r"|\bremove (?:me|my (?:number|name|info)|this number)\b"
    r"|\btake (?:me|my number|this number|my name) off\b"
    r"|\blose (?:my|this) number\b|\bunsubscribe\b|\bopt (?:me )?out\b|\bno more (?:texts|messages)\b"
    # "leave ... alone" family (2026-12-21, CEO-1214-HOLIDAY holiday-safety add). Two branches so that
    # ordinary caregiver messages ("I can't leave my mother alone, call me tomorrow") and interested
    # sellers ("leave me an offer for the house alone") are NOT read as opt-outs and suppressed (e8 12-21).
    #   me/us: match ANYWHERE, as "leave me alone" does on main, but only when the words between "me/us"
    #     and "alone" are either "and <people>" ("leave me and my family alone") or an intensifier
    #     (tf / the hell|heck|f* / completely / totally / both / all). Arbitrary words in between
    #     ("leave me an offer ... alone", "leave me the price ... alone") no longer match.
    r"|\bleave (?:me|us)(?:,? and(?: \w+){1,6}?,?)?(?: (?:tf|the (?:hell|heck|f\w*)|completely|totally|both|all))? alone\b"
    #   them/her/him/my X/our X: only as a COMMAND -- "leave" starts the message or a clause (incl. after a
    #     comma: "Not selling, leave my mom alone"), or follows please/just. The (?<!\bhome) lookbehind keeps
    #     "home alone" from counting ("I just leave my mom home alone in the mornings"). Otherwise it falls
    #     through to the classifier. Covers "Leave my family alone", "Please leave my wife alone".
    r"|(?:^|[.!?,;]\s*|\bplease |\bjust )leave (?:them|her|him|my \w+|our \w+)(?:,? \w+){0,3}?,?(?<!\bhome) alone\b"
    # G3 (f3/f5 12-02, from Ty's list): "stop it", "stop calling", "no more calls", a sentence ending in Stop
    r"|\bstop it\b|\bstop calling\b|\bno more calls\b"
    r"|(?:^|[.!?,;:]\s*)stop[\s.!]*$")


def is_opt_out_request(text: str) -> bool:
    """A bare opt-out keyword, or an opt-out phrase anywhere in the message."""
    t = re.sub(r"\s+", " ", (text or "").replace("’", "'")).lower()
    return is_opt_out_keyword(text) or bool(_OPT_OUT_PHRASE.search(t))


# Cease-and-desist / legal-threat wording (suppression policy item 4, 2026-12-02): suppressed across
# every number and the owner, never answered, always escalated. "My attorney is handling the estate"
# is NOT a C&D (probate context), so attorney/lawyer only counts with a threat verb.
_CEASE_DESIST = re.compile(
    r"\bcease (?:and|&) desist\b|\bcease and desist\b|\btcpa\b|\blaw ?suit\b|\bi(?:'ll| will) sue\b"
    r"|\bsue you\b|\b(?:my|an?) (?:attorney|lawyer) (?:will|is going to|'ll)\b|\breport(?:ing)? you to\b"
    r"|\blegal action\b|\bharassment\b")


def is_cease_and_desist(text: str) -> bool:
    return bool(_CEASE_DESIST.search(re.sub(r"\s+", " ", (text or "").replace("’", "'")).lower()))


def apply_cease_and_desist(out: dict, text: str) -> dict:
    """A C&D overrides any category: stop, no reply, DNC, human escalation, flagged for the registry."""
    if not is_cease_and_desist(text):
        return out
    out = dict(out or {})
    out.update(category="stop", reply="", phone_status="DNC", property_status="Not Interested",
               needs_human=True, cease_and_desist=True,
               reason="cease-and-desist / legal wording; comprehensive suppression, escalate. "
                      + (out.get("reason") or ""))
    return out


def opt_out_scope(out: dict, prior_status: str | None, matched: bool) -> str | None:
    """Policy 2026-12-02 label for an opt-out (None if the reply isn't one):
    cease_and_desist  -> owner + every number, escalate
    wrong_number      -> recipient said not-owner/wrong number: that number only, owner stays eligible
    confirmed_owner   -> STOP from a record-matched number a person or the seller confirmed CORRECT: owner, all
                         numbers (callers pass UNKNOWN for a mark only DataSift set, pts.correct_source)
    unconfirmed       -> any other STOP: that number + owner paused pending review (register line 80)"""
    if out.get("cease_and_desist"):
        return "cease_and_desist"
    if out.get("category") != "stop" and not out.get("opt_out"):
        return None
    if out.get("category") in SWAP_CATEGORIES:
        return "wrong_number"
    if (prior_status or "").upper() == "CORRECT" and not matched:
        return "confirmed_owner"
    return "unconfirmed"


def apply_opt_out(out: dict, text: str) -> dict:
    """Whatever the classifier said, an opt-out request is honored. A not-owner / wrong-number reply
    that also opts out keeps its category (so the drip swap still runs) but is flagged opt_out, which
    makes the number WRONG_DNC (f5 fix b). Anything else becomes a stop."""
    out = apply_cease_and_desist(out, text)
    if not out or not is_opt_out_request(text) or out.get("category") == "stop":
        return out
    out = dict(out)
    if out.get("category") in ("not_owner", "wrong_number"):
        out["opt_out"] = True
    else:
        out["reason"] = f"opt-out wording overrides {out.get('category')}; " + out.get("reason", "")
        out.update(category="stop", reply="", needs_human=False, property_status="Not Interested")
    out["phone_status"] = "DNC"
    return out

# Wrong number said in plain words (e8 item 7, CEO-1213-MAXTXT, 2026-12-13): "wrong number", "you have
# the wrong person", "don't know who that is", "not <owner's first name>". It applies the existing
# wrong-number handling to that number only (category wrong_number -> phone WRONG proposal, drip swap/
# removal on the primary); the owner stays eligible on other numbers. A not-owner who also opts out keeps
# wrong_number + opt_out (WRONG_DNC, f5 fix b); a C&D still wins.
_WRONG_NUMBER = re.compile(
    r"\bwrong (?:number|#|num|person|people|guy|lady|house|address|party)\b"
    r"|\b(?:don'?t|do not|dont) know (?:who|what) (?:that|this|you|he|she|they) (?:is|are)\b"
    r"|\b(?:don'?t|do not|dont) know (?:anyone|anybody|nobody|no one) (?:by|named|with) th(?:at|is) name\b"
    r"|\bno (?:one|body) (?:here )?(?:by|named|with) th(?:at|is) name\b"
    r"|\bnot (?:my|our) (?:number|phone)\b")


def is_wrong_number(text: str, first_name: str | None = None) -> bool:
    t = re.sub(r"\s+", " ", (text or "").replace("’", "'")).lower()
    if _WRONG_NUMBER.search(t):
        return True
    name = re.sub(r"[^a-z]", "", (first_name or "").lower())
    if len(name) >= 2:
        n = re.escape(name)
        if re.search(rf"(?:^|[\s,.!?])(?:this is |i'?m |i am |it'?s |its |am )?(?:not|isn'?t|aint|ain'?t) {n}\b", t) \
                or re.search(rf"\bno {n} (?:here|at this number)\b", t) \
                or re.search(rf"\b{n} (?:doesn'?t|does not|dont|don'?t) (?:live here|have this number|use this number)\b", t):
            return True
    return False


def apply_wrong_number(out: dict, text: str, first_name: str | None = None) -> dict:
    if not out or not is_wrong_number(text, first_name) or out.get("cease_and_desist") \
            or out.get("category") in ("not_owner", "wrong_number"):
        return out
    out = dict(out)
    out["reason"] = f"wrong-number wording overrides {out.get('category')}; " + (out.get("reason") or "")
    out.update(category="wrong_number", phone_status="WRONG", property_status="leave",
               reply="Sorry about that, thanks.", needs_human=False)
    return out


# Counter / objection said in plain words (e8, 2026-12-15): a seller turned down our written offer with a
# higher number and the classifier called it "interest", drafting "Glad to hear it". Two rules:
#   price floor ("not going below", "won't take", "at least $X") -> counter, whatever opening/pushback/
#     not-selling label the classifier chose: a seller naming a floor is negotiating, not Not Interested;
#   opens with "No" -> counter only over the upbeat labels (interest, price_question), so "No, not for
#     sale", "No, wrong number" and "No, he passed" keep their own handling.
# No drafted reply, no status change, a human answers. Opt-out and C&D wording still win (applied after).
_MONEY = r"(?:\$\s?\d|\d[\d,.]*\s?(?:k|thousand|grand|mil|million)\b|\d{1,3},\d{3}\b|\b\d{5,7}\b)"
_PRICE_FLOOR = re.compile(
    r"\b(?:not|never|ain'?t) (?:going|gonna go|willing to go|go|dropping) (?:any )?(?:below|lower)\b"
    r"|\b(?:won'?t|will not|can'?t|cannot|wouldn'?t|would not|not) (?:going to |gonna |willing to )?"
    r"(?:go|take|accept|sell|taking|accepting|selling)(?: it)?(?: for)?(?: any| anything)? (?:less|lower|below)\b"
    # Only a refusal of OUR number: "I won't take that", "won't accept your offer", "won't take 90k". A flat
    # refusal ("won't accept any offers", "won't accept solicitations") keeps the classifier's label (f5).
    r"|(?<!\bit )(?<!\bthat )(?<!\bthis )\b(?:won'?t|will not) (?:take|accept) (?:"
    r"(?:that|this|it)\b(?! (?:off|any ?more|kind|sort|type))|(?:your|the|this|that) (?:\w+ )?(?:offer|price|number|amount)\b"
    rf"|(?:any |an )?offers? (?:below|under|less than|lower than) |{_MONEY})"
    rf"|\b(?:at least|no(?:thing)? less than|not? (?:going )?under|minimum(?: of)?) (?:about |around )?{_MONEY}")
_OPENS_WITH_NO = re.compile(
    r"^\W*(?:no|nope|nah)\b(?!\s+(?:problem|prob|worries|rush|hurry|idea|clue|doubt|one|body|mortgage|liens?|repairs?)\b)")
_COUNTER_KEEPS = {"stop", "not_owner", "wrong_number", "tenant", "probate_death", "already_sold", "has_realtor"}


def is_price_floor(text: str) -> bool:
    return bool(_PRICE_FLOOR.search(re.sub(r"\s+", " ", (text or "").replace("\u2019", "'")).lower()))


def apply_counter(out: dict, text: str) -> dict:
    cat = (out or {}).get("category")
    if not out or out.get("cease_and_desist") or cat in _COUNTER_KEEPS:
        return out
    if is_price_floor(text):
        why = "seller named a price floor or turned down the number"
    elif cat in ("interest", "price_question") and _OPENS_WITH_NO.search((text or "").lower()):
        why = "reply opens with No"
    elif cat == "counter":
        why = ""
    else:
        return out
    out = dict(out)
    out["counter"] = True   # followup_update: no Text OK while a price is being negotiated
    if cat == "text_only":  # the no-call preference outranks the label: stays in the "text, don't call" group
        out["reason"] = f"counter/objection from a text-only owner: {why}; " + (out.get("reason") or "")
        out.update(reply="", property_status="leave", needs_human=True)
        return out
    if why:
        out["reason"] = f"counter/objection: {why} (classifier said {cat}); " + (out.get("reason") or "")
    out.update(category="counter", reply="", property_status="leave", needs_human=True)
    return out


def is_manual_send(e: dict) -> bool:
    """A text a person sent by hand in smrtPhone: DataSift logs it with payload.sms.user set (checked
    12-13 on 6 records: Rahaf's hand texts carry user/external_user; drip and smrtPhone-API sends have
    both empty, and every sent text has author "system", so author can't tell them apart)."""
    if e.get("event_type") != "owner.sms.sent":
        return False
    sms = (e.get("payload") or {}).get("sms") or {}
    return bool(sms.get("user"))


# Drip stop (stop_drip_if_needed): any reply from the dripped primary phone, or a STOP from any
# number, pulls the record from its running drip. Applied even in draft mode: removing a record
# from a drip is bookkeeping, not a reply. Added 2026-10-21 for stop-type categories after a
# non-owner said "quit texting me" and stayed queued; widened the same day to every category,
# because a seller who has replied should hear from Rahaf, not from tomorrow's automated text.

STATUS_MAP = {  # rulebook wording -> DataSift status key
    "Not Interested": "not_interested",
    "New Lead": "new_lead",
    "Exhausted": "Exhausted",
    "Prospecting": "prospecting",
}


class DataSift:
    def __init__(self, key: str):
        self.key = key
        self.h = {"authorization": f"Api-Key {key}", "content-type": "application/json"}
        self.s = {**self.h, "x-http-method-override": "GET"}

    def _req(self, method: str, url: str, **kw) -> requests.Response:
        for i in range(8):
            r = requests.request(method, url, headers=kw.pop("headers", self.h), timeout=40, **kw)
            if r.status_code == 429 or "throttled" in r.text[:120]:
                time.sleep(3 * (i + 1))
                continue
            return r
        return r

    def get(self, path: str, **params):
        r = self._req("GET", BASE + path, params=params)
        return r.json() if r.status_code == 200 else {}

    def search(self, query: dict, limit: int = 20) -> list[dict]:
        r = self._req("POST", BASE + "/property/", headers=self.s,
                      json={"limit": limit, "offset": 0, "query": query})
        if r.status_code != 200:   # an error is not "no record": the text must be retried (f5, 2026-12-16)
            raise RuntimeError(f"record search failed ({r.status_code})")
        return r.json().get("results", [])

    def property(self, uuid: str) -> dict:
        return self.get(f"/property/{uuid}/")

    def logs(self, uuid: str) -> list[dict]:
        return self.get(f"/property/{uuid}/logs/").get("data", [])

    def messages(self, uuid: str) -> list[dict]:
        """Every message-board note on the record, all pages. Raises on a failed read: the
        handled-check must fail closed. Reading only page 1, or treating an error as an empty
        board, made the responder re-handle the same texts every poll (2026-11-11: 250+ duplicate
        drafts on 525 E 3rd St in 3 hours)."""
        out, offset = [], 0
        while True:
            r = self._req("GET", f"{BASE}/property/{uuid}/message/", params={"limit": 100, "offset": offset})
            if r.status_code != 200:
                raise RuntimeError(f"message board read failed ({r.status_code}) for {uuid}")
            d = r.json()
            page = d.get("results") or []
            out += page
            if not d.get("next") or not page:
                return out
            offset += len(page)

    def post_message(self, uuid: str, text: str) -> bool:
        return self._req("POST", f"{BASE}/property/{uuid}/message/", json={"message": text}).status_code in (200, 201)

    def running_drips(self, uuid: str) -> list[dict]:
        d = self.get("/drip-campaign-history/by-property/", property_uuid=uuid)
        if "results" not in d:   # an error is not "no drip": stop_drip_if_needed says "check by hand"
            raise RuntimeError("drip history read failed")
        return [h for h in (d["results"] or []) if h.get("status") == "running"]

    def remove_drip(self, history_uuid: str) -> bool:
        """Same DELETE the UI's "Remove from campaign" sends (verified live 2026-10-16)."""
        return self._req("DELETE", f"{BASE}/drip-campaign-history/{history_uuid}/").status_code in (200, 204)

    def add_tags(self, uuid: str, titles: list[str]) -> bool:
        """PATCH tags is append-only and takes tag TITLES (memory: tag write semantics)."""
        return self._req("PATCH", f"{BASE}/property/{uuid}/", json={"tags": titles}).status_code in (200, 201)

    def remove_tags(self, uuid: str, titles: list[str]) -> bool:
        return self._req("POST", f"{BASE}/property/{uuid}/remove-tags/", json={"tags": titles}).status_code in (200, 201)

    def set_status(self, uuid: str, status: str) -> bool:
        return self._req("POST", f"{BASE}/property/{uuid}/status/", json={"status": status}).status_code in (200, 201)

    def set_phone_status(self, owner_uuid: str, phone: dict, status: str) -> bool:
        """Set one phone's status with the UI's own upsert call; only the phone listed is touched
        (PATCH /owner/ ignores status; same call as drip_exit_guard.mark_phone_wrong)."""
        tags = [t.get("title", t) if isinstance(t, dict) else t for t in phone.get("tags") or []]
        body = {"phones": [{"number": phone["number"], "type": phone.get("type") or "UNKNOWN", "tags": tags,
                            "status": status, "is_connected": phone.get("is_connected", True),
                            "verified": phone.get("verified", False)}]}
        return self._req("POST", f"{BASE}/owner/{owner_uuid}/upsert-phones/", json=body).status_code in (200, 201)

    # 300 pages = 30,000 events. 30 pages (3,000) was too few: a cohort add logged 3,950 events in
    # 5 minutes on 12-12, which would push an earlier STOP out of reach for good (f5, 2026-12-13).
    FEED_MAX_PAGES = 300
    FEED_BUDGET_S = 150   # stay well inside the 5-minute step limit; past it, stop and alert instead

    def feed(self, since: dt.datetime, max_pages: int | None = None) -> list[dict]:
        """Account-wide log feed, newest first, cursor-paginated. Returns inbound SMS events since `since`.
        Sets self.feed_truncated when the page cap ran out before reaching `since` (texts may be unread)."""
        out, cursor = [], None
        self.feed_truncated = False
        self.manual_sends = []
        t0 = time.monotonic()
        for _ in range(max_pages or self.FEED_MAX_PAGES):
            if time.monotonic() - t0 > self.FEED_BUDGET_S:
                self.feed_truncated = True
                return out
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self.get("/property/logs/", **params)
            if "results" not in page:   # error page (get() returns {}): don't treat it as the end
                self.feed_truncated = True
                return out
            res = page["results"]
            if not res:
                break
            for e in res:
                ts = dt.datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
                if ts < since:
                    return out
                if e.get("event_type") == "owner.sms.received":
                    out.append(e)
                elif is_manual_send(e):
                    self.manual_sends.append(e)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        else:
            self.feed_truncated = True
        return out

    def feed_resumable(self, ckpt: dict, now: dt.datetime, fallback: dt.datetime) -> tuple[list[dict], dict, str]:
        """Checkpointed read (CEO-1216-IDEMP). ckpt = {"read_to": ts, "todo": [{"cursor", "until"}]}.
        Newest stretch first (read_to -> now), then whatever earlier runs left unread. A stretch leaves `todo`
        only when it was read to its end; an error or the time budget keeps its cursor for the next run.
        Returns (inbound events, next checkpoint, problem); problem "" = everything up to `now` was read.
        Each event carries "_cursor" (the page it came from) so a failed one can be re-read."""
        fmt = "%Y-%m-%d %H:%M:%S"
        try:
            start = dt.datetime.strptime(ckpt["read_to"], fmt).replace(tzinfo=dt.timezone.utc) - dt.timedelta(minutes=FEED_OVERLAP_MIN)
        except (KeyError, TypeError, ValueError):
            start = fallback
        # Stretches without a page marker all start at the newest page, so one read down to the oldest covers them (7).
        old = [dict(t) for t in ckpt.get("todo") or []]
        top = min([start.strftime(fmt)] + [t["until"] for t in old if not t.get("cursor")])
        todo = [{"cursor": None, "until": top}] + [t for t in old if t.get("cursor")]
        out, left, problem, stop = [], [], "", False
        self.manual_sends = []
        t0 = time.monotonic()
        for n, seg in enumerate(todo):
            cursor, until = seg["cursor"], seg["until"]
            while True:
                if not stop and time.monotonic() - t0 > self.FEED_BUDGET_S:
                    problem, stop = f"time budget ({self.FEED_BUDGET_S}s) used up", True
                if stop:
                    left.append({**seg, "cursor": cursor, "until": until})
                    break
                page = self.get("/property/logs/", limit=100, **({"cursor": cursor} if cursor else {}))
                if "results" not in page:
                    problem = "DataSift returned an error page"
                    if n == 0:   # the newest stretch failed: DataSift trouble, not a bad marker; keep everything
                        stop = True
                        continue
                    # This marker failed while the newest stretch read fine. Go on with the other stretches; after
                    # MARKER_TRIES restart this one from the newest page, same end (a rejected marker never blocks).
                    fails = seg.get("fails", 0) + 1 if cursor == seg["cursor"] else 1
                    left.append({"cursor": None, "until": until} if fails >= MARKER_TRIES
                                else {"cursor": cursor, "until": until, "fails": fails})
                    break
                for e in page["results"]:
                    if e["timestamp"] < until:
                        break
                    if e.get("event_type") == "owner.sms.received":
                        out.append({**e, "_cursor": cursor, "_ckpt": True})
                    elif is_manual_send(e):
                        self.manual_sends.append(e)
                else:
                    if page["results"] and page.get("next_cursor"):
                        cursor = page["next_cursor"]
                        continue
                break
        return out, {"read_to": now.strftime(fmt), "todo": left}, problem

    def sent_from_line(self, line: str, since: dt.datetime, until: dt.datetime, max_pages: int = 60,
                       cursor: str | None = None) -> list[dict]:
        """Outbound SMS events sent from one of our lines between `since` and `until`, newest first.
        `cursor` starts at a known feed page (the reply's own), so an old reply doesn't page from now."""
        out = []
        for _ in range(max_pages):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self.get("/property/logs/", **params)
            if "results" not in page:
                raise RuntimeError("sent-text log read failed")
            res = page["results"]
            if not res:
                break
            for e in res:
                ts = dt.datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
                if ts > until:
                    continue
                if ts < since:
                    return out
                sms = (e.get("payload") or {}).get("sms") or {}
                if e.get("event_type") == "owner.sms.sent" and digits(sms.get("origin_number")) == line:
                    out.append(e)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return out


def load_rules() -> str:
    return RULES_PATH.read_text(encoding="utf-8")


def last4(n: str | None) -> str:
    """'…1234' for the PUBLIC workflow log (public repo): never a full phone number there."""
    d = digits(n)
    return "…" + (d[-4:] if d else "????")


def log_line(r: dict) -> str:
    """One line per inbound text for the PUBLIC workflow log. No street address, no message text, no
    suggested reply and only the last 4 digits of the number; the property uuid identifies the record."""
    c = r.get("classification") or {}
    return "%s | property %s | from %s | %s%s" % (
        r.get("ts"), r.get("property") or "-", last4(r.get("from")),
        c.get("category", r.get("why")), " [HUMAN]" if c.get("needs_human") else "")

# Metro the seller hears in "a small local team here in [area]" (2026-12-02): the old reply said
# Kansas City to every owner, which is untrue for St. Louis, Springfield and OK records.
AREA_BY_COUNTY = {
    ("MO", "jackson"): "Kansas City", ("MO", "clay"): "Kansas City", ("MO", "platte"): "Kansas City",
    ("MO", "cass"): "Kansas City", ("KS", "johnson"): "Kansas City", ("KS", "wyandotte"): "Kansas City",
    ("MO", "st. louis"): "St. Louis", ("MO", "st louis"): "St. Louis", ("MO", "st. louis city"): "St. Louis",
    ("MO", "st louis city"): "St. Louis", ("MO", "greene"): "Springfield",
    ("OK", "oklahoma"): "Oklahoma City", ("OK", "tulsa"): "Tulsa",
    ("NM", "bernalillo"): "Albuquerque", ("NM", "sandoval"): "Albuquerque",
}


def market_area(addr: dict) -> str:
    """Metro name for the reply's [area]; falls back to the record's city."""
    county = (addr.get("county") or "").lower().replace(" county", "").strip()
    return AREA_BY_COUNTY.get(((addr.get("state") or "").upper(), county)) or (addr.get("city") or "").strip()


def inbound_fingerprint(ev: dict) -> str:
    """Identity of one inbound text, independent of which record the feed hangs it on (2026-12-02).
    DataSift can log the same reply twice, once per record the number sits on (11725 Troost and an
    address-less ghost record drew 9 double drafts, 11-18 to 11-23). Keyed on sender, our line,
    body and second, so two different people texting about one property (probate families) never
    collapse into one."""
    sms = (ev.get("payload") or {}).get("sms") or {}
    body = " ".join((sms.get("message") or "").split()).lower()
    return "|".join([digits(sms.get("origin_number")), digits(sms.get("destination_number")),
                     ev.get("timestamp", "")[:19], body])


# Same sender, same line, same words within this many seconds = the phone sent it twice
# (2422 Park, 24 s apart on 11-24). A later repeat is a new message and gets its own draft.
RESEND_SECONDS = 120
SEEN_KEEP_HOURS = 72


# Events can reach the log a little late, so each checkpointed read steps back this far. Re-read texts are
# caught by the message-board markers (already_handled).
FEED_OVERLAP_MIN = 60
CHECKPOINT_FALLBACK_MIN = 1440   # no saved position (first run, lost cache): read a day, not 3 hours
MARKER_TRIES = 3                 # runs a failing page marker gets before its stretch restarts from the newest page
TEXT_TRIES = 6                   # runs a failing text gets before one alert hands it to a person
DONE_KEEP_DAYS = 7


def event_key(ev: dict, key: str) -> str:
    """Keyed hash of one inbound text, so the cached checkpoint holds no number or message."""
    return hmac.new(key.encode(), inbound_fingerprint(ev).encode(), hashlib.sha256).hexdigest()[:24]


def load_checkpoint(path: Path) -> dict:
    """{} when missing or unreadable: the run then falls back to --since-minutes."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_checkpoint(path: Path, ckpt: dict) -> None:
    """Whole-file swap, so a run killed mid-write never leaves a broken checkpoint. No seller data in it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ckpt), encoding="utf-8")
    os.replace(tmp, path)


def load_seen(path: Path | None) -> dict:
    if not path or not path.exists():
        return {}
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=SEEN_KEEP_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    return {k: v for k, v in seen.items() if (v.get("ts") or "") >= cut}


def duplicate_of(ev: dict, seen: dict) -> str | None:
    """The fingerprint this event duplicates (exact, or a resend within RESEND_SECONDS), else None."""
    fp = inbound_fingerprint(ev)
    if fp in seen:
        return fp
    sender, line, ts, body = fp.split("|", 3)
    try:
        at = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    for k in seen:
        s2, l2, t2, b2 = k.split("|", 3)
        if (s2, l2, b2) == (sender, line, body) and body:
            try:
                if abs((dt.datetime.strptime(t2, "%Y-%m-%d %H:%M:%S") - at).total_seconds()) <= RESEND_SECONDS:
                    return k
            except ValueError:
                continue
    return None


def digits(n: str | None) -> str:
    return re.sub(r"\D", "", n or "")[-10:]


def pick_property(ds: DataSift, owner_uuid: str, texted_address_hint: str | None) -> dict | None:
    props = ds.search({"must": {"owners": [owner_uuid]}}, limit=20)
    if not props:
        return None
    def rank(p):
        tags = p.get("tags") or []
        st = p.get("status"); st = st.get("title") if isinstance(st, dict) else st
        street = (p.get("address") or {}).get("street") or ""
        hint = 2 if texted_address_hint and street.lower() in texted_address_hint.lower() else 0
        return (hint, 1 if st == "prospecting" else 0, 1 if any(str(t).startswith("Batch") for t in tags) else 0)
    return sorted(props, key=rank, reverse=True)[0]


# Unmatched replies (added 2026-10-26): a reply from a number on no DataSift record lands on a blank
# owner smrtPhone creates, with no property. We match it back through the text we sent from the same
# line shortly before. A reply we can't place is flagged once, in the run that first sees it (no saved
# state: same idea as call-watch's lookback window).
LINE_MATCH_HOURS = 24
UNMATCHED_FLAG_WINDOW_MIN = 6


def _street_named(street: str, text: str) -> bool:
    """True if the reply names the street: its house number or its street name (4+ letters)."""
    toks = street.lower().split()
    if not toks:
        return False
    num = toks[0] if toks[0].isdigit() else ""
    name = toks[1] if num and len(toks) > 1 else (toks[0] if not num else "")
    t = text.lower()
    return bool((num and re.search(rf"\b{num}\b", t)) or (len(name) >= 4 and re.search(rf"\b{re.escape(name)}\b", t)))


def match_by_line(ds: DataSift, sms: dict, ts: str, cursor: str | None = None) -> tuple[dict | None, dict]:
    """Find the property behind a reply from an unknown number, via our recent texts from the line it
    replied to. Returns (candidate or None, info). A candidate is {"prop", "owner", "to", "text"}.
    One property texted from that line in the window: use it. Several: use one only if the reply names
    its street. Otherwise None, and info["candidates"] lists what was texted."""
    line = digits(sms.get("destination_number"))
    at = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    info: dict = {"line": line, "candidates": []}
    if not line:
        return None, info
    cands: dict[str, dict] = {}
    for e in ds.sent_from_line(line, at - dt.timedelta(hours=LINE_MATCH_HOURS), at, **({"cursor": cursor} if cursor else {})):
        s = (e.get("payload") or {}).get("sms") or {}
        owner_uuid = e.get("resource") or s.get("owner")
        if not owner_uuid:
            continue
        p = pick_property(ds, owner_uuid, s.get("message"))
        if p and p["uuid"] not in cands:
            cands[p["uuid"]] = {"prop": p, "owner": owner_uuid, "to": digits(s.get("destination_number")),
                                "text": s.get("message") or ""}
    info["candidates"] = list(cands.values())
    if len(cands) == 1:
        return info["candidates"][0], info
    text = sms.get("message") or ""
    named = [c for c in cands.values() if _street_named((c["prop"].get("address") or {}).get("street") or "", text)]
    if len(named) == 1:
        return named[0], info
    return None, info


def post_note(ds: DataSift, prop_uuid: str, note: str) -> None:
    """Post the handled-marker note, or tell a human what it said and raise so the text is retried
    (f5, 2026-12-16: a lost note also lost its "DNC: FAILED, mark it by hand" line)."""
    note = strip_links(note)   # the seller's quote, and the model's reply/note/reason, which may repeat it
    head = note.split("]")[0] + "]"   # "[auto-reply xxxxxxxx]"
    for i in range(3):
        try:
            if ds.post_message(prop_uuid, note):
                return
        except requests.RequestException as e:   # timeout: it may have been saved
            log.warning("note post unclear: %s", e)
        if i < 2:
            time.sleep(5)
        # SAFERETRY: look before posting again. An unreadable board raises: no second copy on a guess.
        if any(head in (m.get("message") or "") for m in ds.messages(prop_uuid)):
            return
    slack(f"*Could not save this note on the record; it will be retried. This first note has the right opt-out scope*\n{note}\n"
          f"https://app.reisift.io/records/properties/{prop_uuid}/details", needs_human=True)
    raise RuntimeError("message board post failed")


def add_number_dnc_if_stop(ds: DataSift, owner: dict, number: str, out: dict) -> str:
    """STOP from a number not on the record (a line-matched reply): add that number to the owner as
    DNC (scope unconfirmed) or WRONG_DNC. Only that number is touched. Returns a one-line summary, or "" if not a STOP."""
    if out.get("category") != "stop":
        return ""
    if any(digits(p.get("number")) == number for p in owner.get("phones") or []):
        return mark_number_dnc_if_stop(ds, owner, number, out, matched=True)
    if not owner.get("uuid"):
        return f"DNC: could not add {number[-4:]}, mark it by hand"
    new = dnc_status_for(out, None, matched=True)
    try:
        ok = ds.set_phone_status(owner["uuid"], {"number": number}, new)
    except Exception as e:  # noqa: BLE001
        log.warning("DNC add failed for %s: %s", last4(number), e)
        ok = False
    return (f"DNC: added {number[-4:]} to the owner as {new}" if ok
            else f"DNC: FAILED to add {number[-4:]} as {new}, mark it by hand")


def flag_unmatched(sms: dict, ts: str, info: dict, dry_run: bool, any_age: bool = False) -> bool:
    """Post an unplaceable reply to Slack + Google Chat, once. Without a checkpoint, "once" = only while it is
    UNMATCHED_FLAG_WINDOW_MIN old. With one (any_age) the caller remembers what was flagged, so an overnight
    reply is flagged too, and an alert nobody received raises so it is retried."""
    at = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    if dry_run or (not any_age and dt.datetime.now(dt.timezone.utc) - at > dt.timedelta(minutes=UNMATCHED_FLAG_WINDOW_MIN)):
        return False
    cands = info.get("candidates") or []
    line = info.get("line") or "?"
    if cands:
        lst = "\n".join(f"• {(c['prop'].get('address') or {}).get('street')} (we texted {c['to']}) "
                        f"https://app.reisift.io/records/properties/{c['prop']['uuid']}/details" for c in cands[:8])
        where = f"It could be any of these, texted from {line} in the last {LINE_MATCH_HOURS}h:\n{lst}"
    else:
        where = f"We sent nothing from {line} in the last {LINE_MATCH_HOURS}h, so it can't be matched."
    sent = slack(f"*Reply from an unknown number — needs a human*\n{digits(sms.get('origin_number'))} texted {line}:\n"
                 f"> {sms.get('message') or ''}\n{where}", needs_human=True)
    if any_age and sent is False:
        raise RuntimeError("unknown-number alert not delivered")
    return True


def build_thread(logs: list[dict], inbound_number: str) -> list[dict]:
    """Chronological SMS thread with the inbound number (last 12 messages)."""
    thread = []
    for e in reversed(logs):
        if e.get("event_type") not in ("owner.sms.sent", "owner.sms.received"):
            continue
        sms = (e.get("payload") or {}).get("sms") or {}
        other = sms.get("destination_number") if sms.get("direction") == "outbound" else sms.get("origin_number")
        if digits(other) != inbound_number:
            continue
        thread.append({"when": e["timestamp"], "from": "us" if sms.get("direction") == "outbound" else "owner",
                       "text": sms.get("message") or ""})
    return thread[-12:]


def already_handled(ds: DataSift, prop_uuid: str, sms_uuid: str) -> tuple[bool, bool]:
    """(this sms handled, any auto-reply already today)"""
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    msgs = ds.messages(prop_uuid)
    this = any(f"[auto-reply {sms_uuid[:8]}]" in (m.get("message") or "") for m in msgs)
    today_any = any("[auto-reply " in (m.get("message") or "") and (m.get("created") or "")[:10] == today for m in msgs)
    return this, today_any


SYSTEM = """You classify an inbound text from a property owner for a small local real-estate team and
draft the reply, following the rulebook exactly. The seller-facing name is Britney. Output JSON only:
{"category": <one of the rulebook ids>, "reply": <the rulebook reply with [address], [first name] and [area]
 (record.area, never another city) filled in,
 or "" if the rulebook says none>, "phone_status": "leave"|"CORRECT"|"WRONG"|"DNC",
 "property_status": "leave"|"Not Interested"|"New Lead"|"Exhausted", "note": <short note for the record or "">,
 "needs_human": true|false, "confidence": 0.0-1.0, "reason": <one sentence>}
Rules you must not break: never include a dollar amount in a reply; never mark Not Interested unless the owner
speaks in first person from the number we texted; a question is never Not Interested; if the message is from
someone who is not the owner, category is not_owner; if unsure, category unclear with needs_human true and an
empty reply. Keep the reply under 300 characters and in the rulebook's words."""


def _ask(prompt: str, model: str) -> dict | None:
    """One Claude call with a tolerant JSON parse (allows newlines inside strings)."""
    import anthropic
    tool = {
        "name": "classify_reply",
        "description": "Record the classification and drafted reply for one inbound text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": sorted(ALL_CATEGORIES)},
                "reply": {"type": "string"},
                "phone_status": {"type": "string", "enum": ["leave", "CORRECT", "WRONG", "DNC"]},
                "property_status": {"type": "string", "enum": ["leave", "Not Interested", "New Lead", "Exhausted"]},
                "note": {"type": "string"},
                "needs_human": {"type": "boolean"},
                "confidence": {"type": "number"},
                "reason": {"type": "string"},
            },
            "required": ["category", "reply", "phone_status", "property_status", "note", "needs_human", "confidence", "reason"],
        },
    }
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        resp = client.messages.create(model=model, max_tokens=700,
                                      system=SYSTEM + "\nAlways answer by calling the classify_reply tool.",
                                      tools=[tool], messages=[{"role": "user", "content": prompt}])
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                return dict(block.input)
        text = llm_client._extract_response_text(resp.content).strip()
    except Exception as e:  # noqa: BLE001
        log.warning("Anthropic call failed: %s", e)
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1]):
        try:
            return json.loads(candidate, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
    log.warning("unparseable classifier output (%d characters)", len(text))   # public log: it can quote the seller
    return None


def classifier_failed(text: str, first_name: str | None = None) -> dict:
    """G2 (f3/f5 12-02): the model failed twice. Never a silent return: a human is flagged in Google Chat,
    and opt-out wording is still honored (stop + DNC). The model runs first on phrases on purpose, so a
    not-owner who also says "stop texting me" keeps wrong_number + opt_out (f5 fix b) when it works."""
    if is_cease_and_desist(text):
        return apply_cease_and_desist({"confidence": 0.0, "note": "", "classifier_failed": True}, text)
    if is_opt_out_request(text):
        return {"category": "stop", "reply": "", "phone_status": "DNC", "property_status": "Not Interested",
                "note": "", "needs_human": True, "confidence": 0.0, "classifier_failed": True,
                "reason": "classifier failed; opt-out wording honored without it (check if wrong number)"}
    if is_wrong_number(text, first_name):   # after opt-out on purpose: a failed classifier keeps the stricter STOP path
        return {"category": "wrong_number", "reply": "", "phone_status": "WRONG", "property_status": "leave",
                "note": "", "needs_human": True, "confidence": 0.0, "classifier_failed": True,
                "reason": "classifier failed; wrong-number wording applied without it"}
    return apply_counter({"category": "unclear", "reply": "", "phone_status": "leave", "property_status": "leave",
                          "note": "", "needs_human": True, "confidence": 0.0, "classifier_failed": True,
                          "reason": "classifier failed twice; a human must read this reply"}, text)


def classify(rules: str, ctx: dict, model: str) -> dict:
    if is_cease_and_desist(ctx["inbound_text"]):
        return apply_cease_and_desist({"confidence": 1.0, "note": ""}, ctx["inbound_text"])
    if is_opt_out_keyword(ctx["inbound_text"]):
        return {"category": "stop", "reply": "", "phone_status": "DNC", "property_status": "Not Interested",
                "note": "", "needs_human": False, "confidence": 1.0,
                "reason": "opt-out keyword (FCC 26-67); not sent to the classifier"}
    prompt = (
        "RULEBOOK:\n" + rules + "\n\nRECORD:\n" + json.dumps(ctx["record"], indent=1)
        + "\n\nTHREAD (oldest first):\n" + "\n".join(f"[{m['when']}] {m['from']}: {m['text']}" for m in ctx["thread"])
        + f"\n\nINBOUND TO CLASSIFY (from {ctx['inbound_number']}): {ctx['inbound_text']!r}\n"
    )
    out = _ask(prompt, model)
    if not out or out.get("category") not in ALL_CATEGORIES:
        log.warning("classifier returned unusable output; retrying once")
        out = _ask(prompt + "\nReturn ONLY the JSON object, no prose, no line breaks inside strings.", model)
    if not out or out.get("category") not in ALL_CATEGORIES:
        return classifier_failed(ctx["inbound_text"], (ctx.get("record") or {}).get("owner_first_name"))
    out = apply_wrong_number(out, ctx["inbound_text"], (ctx.get("record") or {}).get("owner_first_name"))
    out = apply_counter(out, ctx["inbound_text"])
    out = apply_opt_out(out, ctx["inbound_text"])
    if re.search(r"\$\s?\d", out.get("reply") or ""):
        out["reply"], out["needs_human"], out["category"] = "", True, "unclear"
    if out["category"] in CATEGORIES_HUMAN:
        out["needs_human"] = True
    return out


# A seller's text can be a scam link. Alerts quote it, so someone could click it and the chat app may fetch a
# preview by itself (2026-12-17). Only our own DataSift record links stay. Email addresses are left alone.
# Bare domains without a path match only a list of endings, without everyday words (me, us, do, live...):
# "Not interested.Stop" or "stop.Do not text" must reach people whole.
_LINK_RE = re.compile(
    r"https://app\.reisift\.io/[\w/-]+"                                                       # ours: kept, alone
    r"|(?:[a-z][a-z0-9+.-]*://|https?:/|www\.)\S+"                                          # scheme:// or www.
    r"|(?<![@\w.-])(?:[\w-]+\.)+(?:xn--[\w-]+|[^\W\d_]{2,})(?::\d+)?/\S*"                   # domain.tld/path
    r"|(?<![\w.-])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?/\S*"                                     # 1.2.3.4/path
    r"|(?<![@\w.-])(?:[\w-]+\.)+(?:com|net|org|info|biz|co|io|xyz|top|link|site|online|shop|club|app|ly|gl|cc|ru|cn"
    r"|vip|icu|store|click|tk|page|de|uk|xn--[\w-]+|[^\W\d_a-z]{2,})\b(?!@)(?:[:?#]\S+)?",
    re.I)
LINK_REMOVED = "[link removed]"


def strip_links(text: str) -> str:
    """`text` with every link replaced, except links to our own DataSift records."""
    return _LINK_RE.sub(lambda m: m.group() if m.group().lower().startswith("https://app.reisift.io/") else LINK_REMOVED, text or "")


def slack(text: str, needs_human: bool = False) -> bool:
    """Post to the chat webhooks. Slack gets every draft; Google Chat (Rahaf's space) gets only the
    drafts flagged needs-a-human, unless GOOGLE_CHAT_ALL=true. True if at least one post was accepted."""
    ok, text = False, strip_links(text)
    for name, env in (("Slack", "SLACK_WEBHOOK_URL"), ("Google Chat", "GOOGLE_CHAT_WEBHOOK_URL")):
        url = os.environ.get(env)
        if not url:
            continue
        if env == "GOOGLE_CHAT_WEBHOOK_URL" and not needs_human and os.environ.get("GOOGLE_CHAT_ALL", "").lower() != "true":
            continue
        try:
            ok = requests.post(url, json={"text": text}, timeout=15).status_code < 300 or ok
        except Exception as e:  # noqa: BLE001
            log.warning("%s post failed: %s", name, type(e).__name__)   # the full error can hold the webhook address
    return ok


def handle(ds: DataSift, rules: str, ev: dict, mode: str, dry_run: bool, model: str, our_lines: set[str]) -> dict:
    sms = (ev.get("payload") or {}).get("sms") or {}
    inbound_number = digits(sms.get("origin_number"))
    result = {"ts": ev["timestamp"], "from": inbound_number, "text": sms.get("message"), "action": "skip"}
    if inbound_number in our_lines:
        result["why"] = "from our own line"
        return result
    owner_uuid = ev.get("resource") or sms.get("owner")
    prop = pick_property(ds, owner_uuid, None)
    matched = None
    if not prop:
        matched, info = match_by_line(ds, sms, ev["timestamp"], ev.get("_cursor"))
        if not matched:
            result["why"] = "no property for owner; line match failed"
            result["flagged"] = flag_unmatched(sms, ev["timestamp"], info, dry_run, any_age=bool(ev.get("_ckpt")))
            return result
        prop, owner_uuid = matched["prop"], matched["owner"]
        result["matched_via_line"] = matched["to"]
    pu = prop["uuid"]
    d = ds.property(pu)
    st = d.get("status"); st = st.get("title") if isinstance(st, dict) else st
    logs = ds.logs(pu)
    if matched:
        # The reply sits on smrtPhone's blank owner, so the record's log only has our side (to the
        # number we texted); add the reply itself.
        thread = build_thread(logs, matched["to"]) + [{"when": ev["timestamp"], "from": "owner",
                                                        "text": sms.get("message") or ""}]
    else:
        thread = build_thread(logs, inbound_number)
    hint = next((m["text"] for m in reversed(thread) if m["from"] == "us"), "")
    if not matched and len(ds.search({"must": {"owners": [owner_uuid]}}, limit=5)) > 1 and hint:
        prop = pick_property(ds, owner_uuid, hint) or prop
        if prop["uuid"] != pu:
            pu = prop["uuid"]; d = ds.property(pu); logs = ds.logs(pu); thread = build_thread(logs, inbound_number)
            st = d.get("status"); st = st.get("title") if isinstance(st, dict) else st
    own = d.get("owner") or {}
    phones = {digits(p["number"]): p.get("status") for p in own.get("phones", [])}
    ctx = {
        "record": {
            "address": d['address'].get('street'), "city": d['address'].get('city'),
            "owner_first_name": own.get("first_name"), "owner_last_name": own.get("last_name"),
            "property_status": st, "inbound_number_status": phones.get(inbound_number),
            "inbound_is_primary": digits(own.get("primary_phone")) == inbound_number,
            "inbound_number_note": (f"not on this record; matched by our text to {matched['to']} from the same line"
                                    if matched else ""),
            "area": market_area(d["address"]),
            "tags": [t for t in d.get("tags", []) if str(t).startswith(("Batch", "SMS Line", "Priority"))],
        },
        "thread": thread, "inbound_number": inbound_number, "inbound_text": sms.get("message") or "",
    }
    result.update(property=pu, street=d["address"].get("street"), status=st)
    ev["_property"] = pu   # for the give-up alert when a later step fails
    try:
        handled, today_any = (False, False) if dry_run else already_handled(ds, pu, sms.get("uuid", ""))
    except RuntimeError as e:
        log.warning("%s; skipping this text until the next poll", e)
        result["why"] = "message board unreadable"
        return result
    if handled:
        result["why"] = "already handled"
        return result
    marker = f"[auto-reply {sms.get('uuid', '')[:8]}]"
    if not (sms.get("message") or "").strip():
        # A photo (MMS) reaches DataSift as an inbound text with no body; the image itself only
        # lives in smrtPhone. Nothing to classify: leave one short marker so it is handled once,
        # and ping Slack only for the first photo note on this record today.
        result.update(action="photo", why="empty inbound (photo/MMS)")
        if dry_run:
            return result
        post_note(ds, pu, f"{marker} PHOTO — owner sent a photo/MMS from {inbound_number}. "
                            "Open the conversation in smrtPhone to see it (photos don't show in DataSift).")
        if not today_any:
            slack(f"*Photo received* {d['address'].get('street')} from {inbound_number}. View it in smrtPhone.\n"
                  f"https://app.reisift.io/records/properties/{pu}/details")
        return result
    out = classify(rules, ctx, model)
    if not out:
        result["why"] = "classifier failed"
        return result
    if today_any:
        out["needs_human"] = True
        out["reason"] = "second inbound today; " + out.get("reason", "")
    if matched:
        out["needs_human"] = True
    result.update(classification=out, action="draft" if mode == "draft" else "auto")
    if dry_run:
        return result
    note = (f"{marker} DRAFT — {out['category']} (confidence {out.get('confidence', 0):.2f})"
            f"{' — NEEDS A HUMAN' if out.get('needs_human') else ''}\n"
            f"Owner texted from {inbound_number}: {ctx['inbound_text']!r}\n"
            f"Suggested reply: {out.get('reply') or '(none)'}\n"
            f"Proposed: phone {inbound_number[-4:]} -> {out.get('phone_status')}; status -> {out.get('property_status')}"
            f"{'; note: ' + out['note'] if out.get('note') else ''}\nWhy: {out.get('reason', '')}")
    if mode == "auto":
        raise NotImplementedError("auto mode needs the send-SMS call wired; run in draft mode")
    if matched:
        note = note.replace("Owner texted from", f"Matched by line (we texted {matched['to']}); reply came from", 1)
    prior_status = next((p.get("status") for p in own.get("phones") or []
                         if digits(p.get("number")) == inbound_number), None)
    if (prior_status or "").upper() == "CORRECT":
        import pm_text_sender as pts
        if pts.correct_source(logs, inbound_number) != "confirmed":   # DataSift marks a new primary Correct by itself
            prior_status = "UNKNOWN"
    if matched:
        dnc_line = add_number_dnc_if_stop(ds, own, inbound_number, out)
    else:
        dnc_line = mark_number_dnc_if_stop(ds, own, inbound_number, out, prior=prior_status)
    if dnc_line:
        note += "\n" + dnc_line
        result["dnc"] = dnc_line
    reg_line = record_suppression(out, number=inbound_number, owner_uuid=own.get("uuid") or owner_uuid,
                                  property_uuid=pu, prior_status=prior_status, matched=bool(matched),
                                  quote=ctx["inbound_text"], event_id=sms.get("uuid") or ev.get("uuid", ""))
    if reg_line:
        result["suppression"] = reg_line
    scope = opt_out_scope(out, prior_status, bool(matched))
    if scope:
        result["opt_out_scope"] = scope
        note += f"\nOpt-out scope: {scope}" + (" (owner paused pending review)" if scope == "unconfirmed" else "")
    drip_line = stop_drip_if_needed(ds, pu, out, ctx["record"]["inbound_is_primary"], own, inbound_number, d)
    if drip_line:
        note += "\n" + drip_line
        result["drip"] = drip_line
    fu_line = followup_update(ds, pu, d, out, ctx["record"]["inbound_is_primary"], bool(matched),
                              digits(sms.get("destination_number")))
    if fu_line:
        note += "\n" + fu_line
        result["followup"] = fu_line
    post_note(ds, pu, note)
    slack(f"*Auto-reply draft* {d['address'].get('street')} — {out['category']}"
          f"{' — needs a human' if out.get('needs_human') else ''}\n"
          f"> {ctx['inbound_text']}\nSuggested: {out.get('reply') or '(none)'}\n"
          f"{dnc_line + chr(10) if dnc_line else ''}"
          f"{drip_line + chr(10) if drip_line else ''}"
          f"https://app.reisift.io/records/properties/{pu}/details", needs_human=bool(out.get("needs_human")) or out.get("category") == "stop")
    return result


DNC_STATUSES = {"CORRECT_DNC", "WRONG_DNC", "DNC"}


def registry_on() -> bool:
    """f5's master suppression registry (src/suppression.py) is local-only until its Actions storage
    and SUPPRESSION_KEY are decided, so the responder only writes to it when SUPPRESSION_REGISTRY is
    "true" and the key is set. The DataSift phone-status write above stays the live behavior."""
    return os.environ.get("SUPPRESSION_REGISTRY", "").lower() == "true" and bool(os.environ.get("SUPPRESSION_KEY"))


def suppression_class(out: dict, prior_status: str | None, matched: bool) -> str | None:
    """Which registry class a classified reply belongs to (f5's classes, 2026-12-02):
    an opt-out from the owner's own confirmed number (status CORRECT, record-matched) -> owner_opt_out;
    any other opt-out, including not-owner + quit -> number_opt_out; wrong number / not owner ->
    wrong_number (owner-scoped); owner not selling -> not_interested (campaign stop)."""
    cat = out.get("category")
    scope = opt_out_scope(out, prior_status, matched)
    if scope:
        return "owner_opt_out" if scope in ("confirmed_owner", "cease_and_desist") else "number_opt_out"
    if cat in SWAP_CATEGORIES:
        return "wrong_number"
    if cat == "owner_not_selling":
        return "not_interested"
    return None


def record_suppression(out: dict, *, number: str, owner_uuid: str | None, property_uuid: str,
                       prior_status: str | None, matched: bool, quote: str, event_id: str,
                       registry=None) -> str:
    """Write the reply to f5's registry (one writer). Never talks to smrtPhone. "" = nothing recorded."""
    cls = suppression_class(out, prior_status, matched)
    if not cls or (registry is None and not registry_on()):
        return ""
    try:
        if registry is None:
            from suppression import Registry
            registry = Registry()
        scope = opt_out_scope(out, prior_status, matched)
        kw = dict(reason=(quote or out.get("category") or "")[:80], source="sms_inbound",
                  recorded_by="4c", evidence=[f"event:{event_id}"] if event_id else [])
        if scope == "cease_and_desist":
            kw["flags"] = ["cease_and_desist"] + (["litigator"] if out.get("litigator") else [])
        extra = ""
        if scope == "cease_and_desist":
            # policy item 4: comprehensive. Owner (all numbers) + this number on any other record.
            e = registry.record("owner_opt_out", number=number, owner_uuid=owner_uuid,
                                property_uuid=property_uuid, **kw)
            n = registry.record("number_opt_out", number=number, **kw)
            extra = f" + number_opt_out {n['id']} (C&D, escalate)"
        elif cls == "number_opt_out":
            e = registry.record(cls, number=number, **kw)
            if out.get("category") in SWAP_CATEGORIES:
                # policy item 1: a wrong-party STOP opts out that number only; wrong_number is
                # owner-scoped bookkeeping, so the owner stays eligible on other numbers.
                w = registry.record("wrong_number", number=number, owner_uuid=owner_uuid,
                                    property_uuid=property_uuid, **kw)
                extra = f" + wrong_number {w['id']}"
            elif scope == "unconfirmed":
                # policy item 3: number_opt_out + owner_review_hold (f5 73a10e6). check() blocks the
                # owner on every number while the hold is active; a named reviewer releases it.
                if owner_uuid or property_uuid:
                    h = registry.record("owner_review_hold", owner_uuid=owner_uuid,
                                        property_uuid=property_uuid, **kw)
                    extra = f" + owner_review_hold {h['id']} (owner paused pending review)"
                else:
                    extra = " + OWNER HOLD NOT RECORDED (no owner/property id), review by hand"
        elif cls == "not_interested":
            e = registry.record(cls, property_uuid=property_uuid, owner_uuid=owner_uuid, **kw)
        else:
            e = registry.record(cls, number=number, owner_uuid=owner_uuid, property_uuid=property_uuid, **kw)
        registry.save()
    except Exception as e:  # noqa: BLE001
        log.warning("suppression registry write failed (%s): %s", cls, e)
        return f"Suppression: registry write FAILED ({cls})"
    return f"Suppression: {cls} {e['id']}{extra}"


def suppression_check(number: str, *, owner_uuid: str | None, property_uuid: str | None,
                      campaign: str | None = None, registry=None):
    """Ask the registry before any send or courtesy text. None when the registry is off.
    Fails safe (f5 policy 2026-12-02): if the registry can't load or check() raises, the answer is a
    hard block whose reason names the error, so the caller stops the send and surfaces it."""
    if registry is None and not registry_on():
        return None
    try:
        if registry is None:
            from suppression import Registry
            registry = Registry()
        return registry.check(number, owner_uuid=owner_uuid, property_uuid=property_uuid, campaign=campaign)
    except Exception as e:  # noqa: BLE001
        from suppression import Decision
        log.error("suppression check failed, blocking: %s", e)
        return Decision(True, "hard", f"registry error, blocked: {type(e).__name__}: {e}")


def dnc_status_for(out: dict, old: str | None, matched: bool) -> str:
    """DataSift phone status for an opt-out (f5 policy 2026-12-02): WRONG_DNC when the number was
    already Wrong/Dead or the reply says wrong number / not the owner; CORRECT_DNC only when the
    owner is confirmed (scope confirmed_owner); plain DNC otherwise (unconfirmed STOP, and C&D from
    a number we never confirmed), so we never assert ownership we don't know."""
    if (old or "") in ("WRONG", "DEAD") or out.get("category") in SWAP_CATEGORIES:
        return "WRONG_DNC"
    if opt_out_scope(out, old, matched) == "confirmed_owner":
        return "CORRECT_DNC"
    return "DNC"


def mark_number_dnc_if_stop(ds: DataSift, owner: dict, number: str, out: dict, matched: bool = False,
                            prior: str | None = None) -> str:
    """On a STOP, mark just the texting number DNC (applied even in draft mode, like the drip stop):
    status from dnc_status_for (WRONG_DNC / CORRECT_DNC / DNC). Other phones, the record status,
    lists and the owner's dnc/opt-out flags are left alone, so the property stays in marketing.
    Returns a one-line summary, or "" if untouched."""
    if out.get("category") != "stop" and not out.get("opt_out"):
        return ""
    ph = next((p for p in owner.get("phones") or [] if digits(p.get("number")) == number), None)
    if not ph or not owner.get("uuid"):
        return f"DNC: {number[-4:]} is not on this record's phone list, mark it by hand"
    old = ph.get("status") or "UNKNOWN"
    if old in DNC_STATUSES:
        return ""
    new = dnc_status_for(out, prior or old, matched)   # prior = UNKNOWN when nobody confirmed the Correct mark
    try:
        ok = ds.set_phone_status(owner["uuid"], ph, new)
    except Exception as e:  # noqa: BLE001
        log.warning("DNC write failed for %s: %s", last4(number), e)
        ok = False
    if ok:
        ph["status"] = new  # so a later swap_drip in this run sees the DNC and leaves it alone
    log.info("%s %s %s -> %s", "marked" if ok else "FAILED to mark", last4(number), old, new)
    return f"DNC: phone {number[-4:]} {old} -> {new}" if ok else f"DNC: FAILED to mark {number[-4:]} {new}, mark it by hand"


SWAP_CATEGORIES = {"wrong_number", "not_owner"}


def stop_drip_if_needed(ds: DataSift, prop_uuid: str, out: dict, inbound_is_primary: bool,
                        owner: dict | None = None, inbound_number: str = "", det: dict | None = None) -> str:
    """Remove the record from any running drip when the inbound comes from the number we drip.
    The drip texts only the primary phone, so ANY reply from it (whatever the category: a question,
    an interested owner, a not-the-owner, a STOP) ends the automated morning texts; a human takes it
    from there. A reply from any other number, STOP included, leaves the drip running: that number
    was never being texted, and a STOP from it only gets that number marked DNC.

    Primary swap (2026-11-13, only when DRIP_SWAP_LIVE is "true"): a wrong_number / not_owner reply
    from the primary marks that number WRONG and hands the drip to the next Dial First/Second mobile
    (drip_swap.py): already texted -> it becomes primary, drip removed until f5 clears it; never texted ->
    drip removed, tagged Drip Restart for Monday's full 5-day start; none -> drip removed as before.
    Returns a one-line summary, or "" if untouched."""
    cat = out.get("category")
    if not inbound_is_primary:
        return ""
    try:
        drips = ds.running_drips(prop_uuid)
    except Exception as e:  # noqa: BLE001
        log.warning("drip history read failed for %s: %s", prop_uuid, e)
        return "Drip: could not read drip history, check by hand"
    if not drips:
        return ""
    if cat in SWAP_CATEGORIES and owner and inbound_number:
        import drip_swap
        if drip_swap.swap_live():
            line = swap_drip(ds, prop_uuid, drips, owner, inbound_number, det, cat)
            if line:
                return line
    names = []
    for h in drips:
        ok = ds.remove_drip(h["history_uuid"])
        names.append(f"{h.get('name')}{'' if ok else ' (REMOVE FAILED)'}")
        log.info("%s drip %s for %s (%s)", "removed" if ok else "FAILED to remove", h.get("name"), prop_uuid, cat)
    return f"Drip: removed from {', '.join(names)} ({cat})"


def swap_drip(ds: DataSift, prop_uuid: str, drips: list[dict], owner: dict, number: str,
              det: dict | None, cat: str) -> str:
    """Mark the replying primary WRONG, then let drip_swap move/restart/remove. "" = fall back to removal."""
    import drip_swap
    import pm_text_sender as pts
    ph = next((p for p in owner.get("phones") or [] if digits(p.get("number")) == number), None)
    mark = ""
    if ph and owner.get("uuid") and (ph.get("status") or "") not in {"WRONG", "DEAD"} | DNC_STATUSES:
        try:
            ok = ds.set_phone_status(owner["uuid"], ph, "WRONG")
        except Exception as e:  # noqa: BLE001
            log.warning("WRONG mark failed for %s: %s", last4(number), e)
            ok = False
        mark = f"Phone {number[-4:]} -> WRONG. " if ok else f"FAILED to mark {number[-4:]} WRONG, mark it by hand. "
    try:
        res = drip_swap.handle(pts.Sift(ds.key), prop_uuid, drips, f"replied {cat.replace('_', ' ')}",
                               wrong=number, slack=False, note=False)
    except Exception as e:  # noqa: BLE001
        log.error("drip swap failed for %s, removing instead: %s", prop_uuid, e)
        return ""
    return mark + res["line"]


def followup_update(ds: DataSift, pu: str, det: dict, out: dict, inbound_is_primary: bool, matched: bool,
                    line: str) -> str:
    """Follow-up tracks (followup_tracks.py; only when TEXT_OK_LIVE is "true"). Any reply ends the
    record's current track (the running drip was already removed above when the reply came from the
    primary) and clears its track tag so it can re-enter. A positive/neutral reply from the primary
    adds "Text OK" + "SMS Thread <line>"; an interested reply also sets New Lead (the New Lead card).
    A negative reply or any opt-out removes "Text OK". Returns a one-line summary or ""."""
    import followup_tracks as ft
    if not ft.live():
        return ""
    tags = [ft._title(t) for t in det.get("tags") or []]
    cat = out.get("category")
    remove = [t for t in tags if ft.FU_TAG_RE.match(t)]
    add, parts = [], []
    if out.get("opt_out") or out.get("counter") or cat in ft.NEGATIVE:
        if ft.TEXT_OK_TAG in tags:
            remove.append(ft.TEXT_OK_TAG)
    elif cat in ft.POSITIVE_NEUTRAL and inbound_is_primary and not matched and len(line) == 10:
        add = [ft.TEXT_OK_TAG, ft.THREAD_TAG_PREFIX + line[-4:]]
        remove += [t for t in tags if t.startswith(ft.THREAD_TAG_PREFIX) and t != add[1]]
        st = det.get("status"); st = st.get("title") if isinstance(st, dict) else st
        if out.get("property_status") == "New Lead" and (st or None) in ft.FU_KEEP_STATUSES:
            parts.append("status -> New Lead" if ds.set_status(pu, "new_lead") else "status New Lead FAILED, set it by hand")
    if remove:
        parts.append(("removed tags " if ds.remove_tags(pu, remove) else "FAILED to remove tags ") + ", ".join(remove))
    if add:
        parts.append(("added tags " if ds.add_tags(pu, add) else "FAILED to add tags ") + ", ".join(add))
    return ("Follow-up: " + "; ".join(parts)) if parts else ""


MANUAL_EXIT_LOOKBACK_MIN = 20


def manual_send_exits(ds: DataSift, events: list[dict], seen: dict | None = None) -> list[str]:
    """Rahaf texted a seller by hand: take that record off its follow-up drip and out of the tracks
    ("Text OK" and track tags removed) until the seller replies again. Only when TEXT_OK_LIVE."""
    import followup_tracks as ft
    if not ft.live():
        return []
    lines, done = [], set()
    seen = {} if seen is None else seen
    for e in events:
        # Only recent hand texts: the responder re-reads 180 min every 5 minutes, and a record already
        # taken off its track needs no second look. 20 minutes covers a skipped or cancelled run.
        if (e.get("timestamp") or "") < (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=MANUAL_EXIT_LOOKBACK_MIN)).strftime("%Y-%m-%d %H:%M:%S"):
            continue
        sid = "manual|||" + str(((e.get("payload") or {}).get("sms") or {}).get("uuid") or e.get("uuid") or e.get("id"))
        if sid in seen:
            continue
        seen[sid] = {"ts": e.get("timestamp")}
        owner = e.get("resource") or ((e.get("payload") or {}).get("sms") or {}).get("owner")
        if not owner:
            continue
        for prop in ds.search({"must": {"owners": [owner]}}, limit=5):
            pu = prop["uuid"]
            if pu in done:
                continue
            done.add(pu)
            det = ds.property(pu)
            tags = [ft._title(t) for t in det.get("tags") or []]
            fu = [t for t in tags if ft.FU_TAG_RE.match(t)] + ([ft.TEXT_OK_TAG] if ft.TEXT_OK_TAG in tags else [])
            drips = [h for h in ds.running_drips(pu) if (h.get("name") or "").startswith("FU ")]
            if not fu and not drips:
                continue
            res = [f"{h.get('name')}{'' if ds.remove_drip(h['history_uuid']) else ' (REMOVE FAILED)'}" for h in drips]
            ok = ds.remove_tags(pu, fu) if fu else True
            msg = (f"[follow-up] Rahaf texted by hand: off the follow-up track"
                   f"{' (drip ' + ', '.join(res) + ')' if res else ''}; tags removed: {', '.join(fu) or 'none'}"
                   f"{'' if ok else ' (TAG REMOVE FAILED)'}. It restarts when the seller replies.")
            ds.post_message(pu, msg)
            lines.append(f"{pu[:8]}: {msg}")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-minutes", type=int, default=20)
    ap.add_argument("--mode", choices=["draft", "auto"], default="draft")
    ap.add_argument("--dry-run", action="store_true", help="classify only; write nothing")
    ap.add_argument("--model", default=os.environ.get("SMS_RESPONDER_MODEL", "claude-sonnet-5-5"))
    ap.add_argument("--state", type=Path, default=None,
                    help="JSON of inbound fingerprints already drafted (dedupe across records and polls)")
    ap.add_argument("--checkpoint", type=Path, default=None,
                    help="JSON with how far the feed was read; resumes there instead of re-reading --since-minutes. "
                         "Any unread part or failed text exits 4 (incomplete), never 0")
    ap.add_argument("-v", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.v else logging.INFO, format="%(levelname)s %(message)s")
    key = os.environ.get("REISIFT_API_KEY")
    if not key:
        log.error("REISIFT_API_KEY not set"); return 2
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.error("ANTHROPIC_API_KEY not set"); return 2
    our_lines = set(DEFAULT_OUR_LINES) | {digits(x) for x in os.environ.get("OUR_LINES", "").split(",") if x.strip()}
    if not our_lines:
        log.error("OUR_LINES not set (repo secret / env): our own test texts would be drafted as seller replies"); return 2
    ds = DataSift(key); rules = load_rules()
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(minutes=a.since_minutes)
    ckpt, problem = None, ""
    if a.checkpoint:
        old = load_checkpoint(a.checkpoint)
        if not old:
            log.warning("no checkpoint found; reading the last %d minutes", CHECKPOINT_FALLBACK_MIN)
        events, ckpt, problem = ds.feed_resumable(old, now, now - dt.timedelta(minutes=CHECKPOINT_FALLBACK_MIN))
        cut = (now - dt.timedelta(days=DONE_KEEP_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        ckpt["done"] = {k: v for k, v in (old.get("done") or {}).items() if v >= cut}   # handled, flagged or handed to a person
        ckpt["tries"] = dict(old.get("tries") or {})
        log.info("checkpoint: read from %s, %d stretch(es) left", old.get("read_to") or "lookback", len(ckpt["todo"]))
        if problem:
            log.error("inbound read INCOMPLETE: %s; the next run resumes where this one stopped", problem)
            slack(f":warning: SMS responder: inbound read incomplete ({problem}). The next run resumes there.", needs_human=False)
    else:
        events = ds.feed(since)
    log.info("inbound texts since %s: %d", since.strftime("%H:%M UTC"), len(events))
    if getattr(ds, "feed_truncated", False):
        # Fail visible: older inbound texts (a STOP among them) were not read this run.
        log.error("inbound feed cap (%d pages / %ds) reached before %s: older texts were NOT read",
                  ds.FEED_MAX_PAGES, ds.FEED_BUDGET_S, since.strftime("%H:%M UTC"))
        slack(f":warning: SMS responder: the DataSift log feed hit its {ds.FEED_MAX_PAGES}-page / {ds.FEED_BUDGET_S}s cap before "
              f"{since.strftime('%H:%M UTC')}. Inbound texts older than the cap were not read this run; "
              "check recent replies (STOPs especially) by hand.", needs_human=True)
    results, failed = [], 0
    seen = load_seen(a.state)
    for ev in sorted(events, key=lambda e: e["timestamp"]):
        ek = event_key(ev, key) if ckpt is not None else ""
        if ek and ek in ckpt["done"]:
            seen.setdefault(inbound_fingerprint(ev), {"ts": ev["timestamp"]})   # a resend arriving next run is still a resend
            continue
        dup = duplicate_of(ev, seen)
        if dup:
            if ek:
                ckpt["done"][ek] = ev["timestamp"]
            sms = (ev.get("payload") or {}).get("sms") or {}
            results.append({"ts": ev["timestamp"], "from": digits(sms.get("origin_number")),
                            "text": sms.get("message"), "action": "skip", "why": "duplicate inbound",
                            "duplicate_of": seen[dup].get("property")})
            continue
        try:
            r = handle(ds, rules, ev, a.mode, a.dry_run, a.model, our_lines)
        except NotImplementedError as e:
            log.error(str(e)); return 3
        except Exception as e:  # noqa: BLE001
            log.exception("failed on event %s: %s", ev.get("id"), e)
            r = {"ts": ev["timestamp"], "action": "error", "why": str(e)[:200]}
        results.append(r)
        if r.get("action") not in ("error",) and r.get("why") not in ("classifier failed", "message board unreadable"):
            # Retry-able failures stay unseen so the next poll tries again.
            seen[inbound_fingerprint(ev)] = {"ts": ev["timestamp"], "property": r.get("property")}
            if ckpt is not None:
                ckpt["tries"].pop(ek, None)
                ckpt["done"][ek] = ev["timestamp"]   # the overlap re-reads it; don't look its record up again
        elif ckpt is not None:
            failed += 1
            ckpt["tries"][ek] = tries = ckpt["tries"].get(ek, 0) + 1
            sms, pu = (ev.get("payload") or {}).get("sms") or {}, ev.get("_property") or r.get("property")
            if tries >= TEXT_TRIES and not a.dry_run and slack(
                    f"*A reply could not be processed after {tries} tries — needs a human*\n{digits(sms.get('origin_number'))} texted "
                    f"{digits(sms.get('destination_number'))} at {ev['timestamp']} UTC:\n> {sms.get('message') or ''}\n"
                    + (f"https://app.reisift.io/records/properties/{pu}/details" if pu else "No record found yet."), needs_human=True):
                ckpt["done"][ek] = ev["timestamp"]
                del ckpt["tries"][ek]
            else:   # also when the alert itself failed: never dropped silently
                ckpt["todo"].append({"cursor": ev.get("_cursor"), "until": ev["timestamp"]})   # re-read its page next run
        log.info("%s", log_line(r))
    if not a.dry_run:
        try:
            for line in manual_send_exits(ds, getattr(ds, "manual_sends", []), seen):
                log.info("%s", line)
        except Exception as e:  # noqa: BLE001
            log.warning("manual-send exit check failed: %s", e)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    (OUT_DIR / f"run_{stamp}.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    if a.state and not a.dry_run:
        a.state.parent.mkdir(parents=True, exist_ok=True)
        a.state.write_text(json.dumps(seen, indent=0), encoding="utf-8")
    if ckpt is not None:
        if not a.dry_run:   # saved only after every text above was handled: a killed run re-reads, never skips
            uniq = {(t["cursor"], t["until"]): t for t in ckpt["todo"]}
            save_checkpoint(a.checkpoint, {**ckpt, "todo": list(uniq.values())})
        if problem or failed:
            log.error("run INCOMPLETE: %s", "; ".join(x for x in (problem, f"{failed} text(s) to retry" if failed else "") if x))
            return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
