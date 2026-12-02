"""Holding-cohort guard ("HOLD ..." tags, Kaycie via siftstack-98 2026-12-01): HOLD beats normal
eligibility in every job that adds SMS Line / Batch tags, sets prospecting, texts, or enriches.
"P1 Hold – Post-Sequence" keeps its own, narrower behaviour; "Holiday ..." tags are not HOLD tags."""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import p1_enrich  # noqa: E402
import pm_text_sender as pts  # noqa: E402
import weekly_topup as wt  # noqa: E402

HOLD = "HOLD STL Pilot 2026-11"
PRIMARY = "8165550001"
POST_SEQ = pts.POST_SEQ_HOLD_TAG[1]


def _det(tags, status=None, assigned=None):
    return {"status": status, "assigned_to": assigned, "tags": list(tags), "address": {"street": "1 MAIN ST"},
            "owner": {"type": "person", "first_name": "JANE", "primary_phone": {"number": PRIMARY},
                      "phones": [{"number": PRIMARY, "status": "UNKNOWN", "type": "MOBILE", "tags": ["Dial First"]}]}}


def test_prefix_matches_hold_cohorts_only():
    for t in (HOLD, "hold stl pilot", "Hold Greene test", {"title": "HOLD X"}):
        assert pts.is_hold_tag(t), t
    for t in (POST_SEQ, "P1 Hold - Post-Sequence", "Holiday Fri 11-27 Line H", "Holiday Fri 11-27 - Last Text",
              "HOLD", "Threshold", "Priority 1", None, ""):
        assert not pts.is_hold_tag(t), t


def test_hold_plus_p1_plus_rung_is_excluded_from_topup_and_enrich():
    d = _det([HOLD, wt.P1_TAG, wt.RUNGS[0]])
    assert wt.skip_reason(d) is not None
    kind, nums = p1_enrich.classify(d)
    assert kind.startswith("skip:") and nums == []


def test_clean_record_without_hold_is_still_eligible():
    assert pts.enroll_block(_det([wt.P1_TAG, wt.RUNGS[0]])) is None


def test_hold_plus_batch_and_line_never_starts_at_am_start():
    det = _det([HOLD, "Batch 2026-12-07", "SMS Line STL1", wt.P1_TAG], assigned=pts.CALLER_USER_UUID)
    stop = {"hold": False, "blocked": set(), "why": None}
    why = pts.am_start_gate(det, stop, [], "Batch 2026-12-07")
    assert why and "holding cohort" in why
    # same record without HOLD would start
    det["tags"].remove(HOLD)
    assert pts.am_start_gate(det, stop, [], "Batch 2026-12-07") is None


def test_hold_blocks_extra_texts_and_drip_swap_gate():
    # plan_extra_texts and drip_swap both refuse on enroll_block(det)
    assert "holding cohort" in pts.enroll_block(_det([HOLD, "SMS Line A"], status="prospecting"))


def _model(tags, blocked):
    n = "+1" + PRIMARY
    return {"uuid": "u1", "street": "1 MAIN ST", "status": "prospecting", "tags": tags, "attempts": 1,
            "attempt_bumps": [dt.datetime(2026, 12, 1, 11)], "owner_first": "Jane", "blocked": blocked,
            "phones": {n: {"status": "NO_ANSWER", "type": "MOBILE", "tags": ["Dial First"]}},
            "stop": {"hold": False, "blocked": set(), "why": None},
            "calls": [{"ct": dt.datetime(2026, 12, 1, 11), "dir": "outbound", "by": pts.CALLER_EMAIL, "to": n,
                       "from": "", "result": "answered", "dur": 40}],
            "marks": [], "sms_out": [], "sms_in": []}


def test_hold_record_gets_no_pm_text_but_post_sequence_still_does():
    held = {"tags": [HOLD]}
    m_hold = _model([HOLD], pts.outreach_block(held) or pts.hold_cohort(held))
    send, skipped = pts.plan_pm_texts([m_hold], "2026-12-01", pts.CALLER_EMAIL, set())
    assert not send and "holding cohort" in skipped[0]["why"]
    post = {"tags": [POST_SEQ]}
    m_post = _model([POST_SEQ], pts.outreach_block(post) or pts.hold_cohort(post))
    send, skipped = pts.plan_pm_texts([m_post], "2026-12-01", pts.CALLER_EMAIL, set())
    assert len(send) == 1 and not skipped


def test_post_sequence_tag_unchanged():
    why = pts.enroll_block(_det([POST_SEQ]))
    assert why and "finished its sequence" in why and "holding cohort" not in why
    assert pts.outreach_block(_det([POST_SEQ])) is None


def test_hold_counts_as_line_load_but_never_as_a_batch_start():
    """A HOLD record that somehow carries Batch + SMS Line tags still occupies its line in the top-up's
    load (conservative), and validate()/apply() re-check enroll_block before anything is written."""
    assert wt.skip_reason(_det([HOLD, "Batch 2026-12-07", "SMS Line STL1"])) is not None


def test_topup_plan_drops_hold_record_and_filters_hold_tags_at_search_level():
    from unittest.mock import patch
    import test_friday_safeguards as fs
    held, clean = fs._fresh("8165550301", owner={"uuid": "o-h"}), fs._fresh("8165550302", owner={"uuid": "o-c"})
    held["tags"] = [*held["tags"], HOLD]
    tags = fs.FakeApi.TAGS + [{"uuid": "t-p1", "title": wt.P1_TAG}, {"uuid": "H1", "title": HOLD},
                              {"uuid": "HOL", "title": "Holiday Fri 11-27 Line H"}]
    api = fs.PlanApi({"held": held, "clean": clean}, tags=tags)
    musts, search = [], api.search
    api.search = lambda must, *a, **k: (musts.append(must), search(must, *a, **k))[1]
    p01 = {"uuid": wt.PRESET_01_UUID, "filters": {"must": {"any_lists": ["L0"]}}}
    with patch.object(wt, "load_presets", return_value=(p01, {"uuid": "p02"})):
        p = wt.plan(api, 10)
    assert [r["uuid"] for r in p["eligible"]] == ["clean"]
    rung = [m for m in musts if "must_not" in m]
    assert rung and all("H1" in m["must_not"]["any_tags"] and "HOL" not in m["must_not"]["any_tags"] for m in rung)
