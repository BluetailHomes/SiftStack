"""Blank / junk first-name fallback (CEO 2026-12-01): never invent a name, never send "Hey ," or
"Hey Estate,". Code-sent texts go nameless; records headed for a DataSift drip ({{owner.first_name}})
are held because the live drip copy can't drop the name (nameless drip copy needs Kaycie's approval)."""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pm_text_sender as pts  # noqa: E402
import weekly_topup as wt  # noqa: E402


@pytest.mark.parametrize("raw,want", [
    ("JANE", "Jane"), ("jane", "Jane"), ("  MARY ANN ", "Mary"), ("MARY-ANN", "Mary-Ann"),
    ("O'NEAL", "O'Neal"), ("Jo", "Jo"), ("JANE,", "Jane"),
])
def test_usable_first_names(raw, want):
    assert pts.greeting_name({"first_name": raw}) == want


@pytest.mark.parametrize("raw", [None, "", "   ", "J", "J.", "ESTATE OF JOHN", "Unknown", "CURRENT", "TRUST",
                                 "HEIRS", "MR", "J2", "123", "-", "'"])
def test_unusable_first_names_give_none(raw):
    assert pts.greeting_name({"first_name": raw}) is None


def test_never_borrows_from_last_name_or_company():
    assert pts.greeting_name({"first_name": "", "last_name": "JOHN SMITH", "company": "SMITH JOHN"}) is None
    assert pts.greeting_name(None) is None


def test_nameless_drops_the_empty_slot_only():
    assert pts.nameless(pts.TEMPLATES[1].format(first="", street="1 Main St")).startswith("Hey, it's Britney.")
    assert pts.nameless("Hey Jane, it's Britney.") == "Hey Jane, it's Britney."


def _model(first):
    n = "+18165550001"
    return {"uuid": "u1", "street": "1 MAIN ST", "status": "prospecting", "tags": [], "attempts": 1,
            "attempt_bumps": [dt.datetime(2026, 12, 1, 11)], "owner_first": first, "blocked": None,
            "phones": {n: {"status": "NO_ANSWER", "type": "MOBILE", "tags": ["Dial First"]}},
            "stop": {"hold": False, "blocked": set(), "why": None},
            "calls": [{"ct": dt.datetime(2026, 12, 1, 11), "dir": "outbound", "by": pts.CALLER_EMAIL, "to": n,
                       "from": "", "result": "answered", "dur": 40}],
            "marks": [], "sms_out": [], "sms_in": []}


@pytest.mark.parametrize("first,opening", [("JANE", "Hey Jane, it's Britney."), ("", "Hey, it's Britney."),
                                           ("ESTATE OF JOHN", "Hey, it's Britney."), ("J", "Hey, it's Britney.")])
def test_pm_text_goes_nameless_instead_of_junk(first, opening):
    send, _ = pts.plan_pm_texts([_model(first)], "2026-12-01", pts.CALLER_EMAIL, set())
    assert len(send) == 1 and send[0]["message"].startswith(opening)
    assert " ," not in send[0]["message"] and "Estate" not in send[0]["message"]


def _det(first):
    return {"status": None, "assigned_to": pts.CALLER_USER_UUID, "address": {"street": "1 MAIN ST"},
            "tags": ["Batch 2026-12-07", "SMS Line A", wt.P1_TAG],
            "owner": {"type": "person", "first_name": first, "primary_phone": {"number": "8165550001"},
                      "phones": [{"number": "8165550001", "status": "UNKNOWN", "type": "MOBILE", "tags": ["Dial First"]}]}}


@pytest.mark.parametrize("first", ["", "J", "ESTATE OF JOHN", "Unknown"])
def test_drip_paths_hold_records_without_a_usable_name(first):
    stop = {"hold": False, "blocked": set(), "why": None}
    assert "first name" in pts.am_start_gate(_det(first), stop, [], "Batch 2026-12-07")
    assert wt.skip_reason({**_det(first), "assigned_to": None, "tags": [wt.P1_TAG, wt.RUNGS[0]]}) == "no first name"


def test_drip_paths_still_start_a_real_name():
    stop = {"hold": False, "blocked": set(), "why": None}
    assert pts.am_start_gate(_det("JANE"), stop, [], "Batch 2026-12-07") is None
