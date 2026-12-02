"""Lines B/I/J paused for NEW enrollment (C-suite 2026-12-02): top-up never assigns them, am-start and
the Monday drip restart never start a record on them, and the other lines don't absorb their share."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import drip_swap as ds  # noqa: E402
import pm_text_sender as pts  # noqa: E402
import weekly_topup as wt  # noqa: E402

PAUSED = {"SMS Line B", "SMS Line I", "SMS Line J"}


def test_paused_set_is_exactly_the_three_numbers():
    assert pts.PAUSED_LINES == PAUSED
    assert {pts.SMS_LINE_NUMBERS[t] for t in PAUSED} == {"8169553316", "8163291107", "8166436610"}


def test_topup_round_robin_skips_paused_lines():
    plan = wt.line_plan(200)
    assert not {"B", "I", "J"} & set(plan)
    assert set(plan) == {"A", "C", "D", "E", "F", "G", "H", "K"}


def test_no_compensating_volume_on_open_lines():
    cap = len(wt.OPEN_LINES) * wt.LINE_CAP
    assert wt.LINE_CAP == 9 and cap == 8 * 9   # 72 at the provisional 20/day cap
    per = {ln: wt.line_plan(cap).count(ln) for ln in wt.OPEN_LINES}
    assert max(per.values()) <= wt.LINE_CAP


def _det(line):
    return {"status": None, "assigned_to": pts.CALLER_USER_UUID, "tags": ["Batch 2026-12-07", line],
            "owner": {"first_name": "JANE", "primary_phone": {"number": "8165550001"},
                      "phones": [{"number": "8165550001", "status": "UNKNOWN", "type": "MOBILE", "tags": ["Dial First"]}]}}


STOP = {"hold": False, "blocked": set(), "why": None}


def test_am_start_holds_records_on_paused_lines():
    for line in PAUSED:
        assert "paused" in pts.am_start_gate(_det(line), STOP, [], "Batch 2026-12-07")
    assert pts.am_start_gate(_det("SMS Line A"), STOP, [], "Batch 2026-12-07") is None


def test_monday_restart_holds_records_on_paused_lines():
    d = _det("SMS Line I")
    d["status"] = "prospecting"
    assert "paused" in ds.restart_gate(d, STOP, [])
