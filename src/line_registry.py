"""Which SMS lines can start a 5-day prospecting drip, read from the account (CEO-1213-ACT, 2026-12-13).

A line is usable for new enrollment when DataSift has a status->prospecting sequence whose only tag
condition is one "SMS Line ..." tag and whose action runs a 5-day drip, the drip's sending number is
in OUR_LINES (repo secret / local .env; full numbers never live in this public repo), and the line is
not held (paused, failed health check, or not verified on the A2P campaign). No fixed line count:
a new number joins once its tag/drip/sequence exist and it is not held.
"""
from __future__ import annotations

import re

import pm_text_sender as pts

LINE_TAG_PREFIX = "SMS Line "


def _rows(r) -> list[dict]:
    return (r.get("results") or r.get("data") or []) if isinstance(r, dict) else (r or [])


def discover(api) -> dict[str, dict]:
    """{line tag: {l4, number, area, drip, drip_title, seq, seq_title, active}} for every line whose
    prospecting sequence + drip exist (active or not). number is "" when OUR_LINES lacks it."""
    tags = {t.get("uuid"): t.get("title") or "" for t in _rows(api.call("/api/internal/tag/?offset=0&limit=10000&ordering=title"))}
    drips = {d.get("uuid"): d for d in _rows(api.call("/api/internal/drip-campaigns/?limit=500"))}
    ours = {n[-4:]: n for n in pts.OUR_LINES}
    out = {}
    for s in _rows(api.call("/api/internal/sequence/?limit=500")):
        if s.get("trigger") != "property.status.updated":
            continue
        conds = s.get("conditions") or []
        to_pros = any((c.get("payload") or {}).get("updated_to") == "prospecting" for c in conds)
        line_tags = [tags.get(u, "") for c in conds if (c.get("payload") or {}).get("field") == "tags_uuid"
                     for u in (c["payload"].get("values") or [])]
        # WKDAY (12-14): a line's master sequence may also require "Start Gaps 1-1-1-1"; a generated
        # pattern sequence (any other Start Gaps tag) is not a line of its own.
        gaps = [t for t in line_tags if t.startswith(pts.PATTERN_TAG_PREFIX)]
        line_tags = [t for t in line_tags if not t.startswith(pts.PATTERN_TAG_PREFIX)]
        if any(g != pts.pattern_tag(pts.MASTER_PATTERN) for g in gaps):
            continue
        if not to_pros or len(line_tags) != 1 or not line_tags[0].startswith(LINE_TAG_PREFIX):
            continue
        run = [v for a in s.get("actions") or [] if a.get("action") == "run-drip-campaign"
               for v in (a.get("payload") or {}).get("values") or []]
        if len(run) != 1 or run[0] not in drips:
            continue
        d = drips[run[0]]
        sends = [a for a in d.get("actions") or [] if a.get("type") == "send_sms"]
        origins = {pts._d10((a.get("details") or {}).get("origin_number")) for a in sends}
        if len(sends) < 5 or len(origins) != 1:
            continue
        l4 = next(iter(origins))[-4:]
        out[line_tags[0]] = {"l4": l4, "number": ours.get(l4, ""), "area": ours.get(l4, "")[:3],
                             "drip": d.get("uuid"), "drip_title": d.get("title"), "drip_active": bool(d.get("active")),
                             "seq": s.get("uuid"), "seq_title": s.get("title"), "active": bool(s.get("is_active"))}
    return out


def usable(reg: dict[str, dict], held: set[str] | frozenset = frozenset()) -> dict[str, dict]:
    """Lines that may take new records: number known, sequence and drip active, not held."""
    return {t: v for t, v in reg.items()
            if v["number"] and v["active"] and v["drip_active"] and t not in held and v["l4"] not in held}


def area_of(number: str | None) -> str:
    d = re.sub(r"\D", "", number or "")[-10:]
    return d[:3] if len(d) == 10 else ""
