"""public_log() must keep owner names, streets and obituary details out of the public Actions log.

public_log is a blocklist of known report-line shapes: any NEW report line that can carry a name or
address must be added to it, and to the fixtures below.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import obituary_dp  # noqa: E402
import p1_enrich  # noqa: E402

NAMES = ["Zelda Quixote", "Quixote", "4471 Fakewood Ter Llc", "Fakewood", "Hollowbrook", "Ysolde Marrow", "Marrow"]


def _clean(text):
    return [n for n in NAMES if n in text]


def test_p1_enrich_report_names_stay_out_of_public_log():
    p = {"counts": {"ready": 1, "entity": 1},
         "owners": [{"trace": True, "unscored": ["8165550100"]}],
         "entities": [{"owner": "4471 Fakewood Ter Llc"}, {"owner": "Zelda Quixote Trust"}]}
    res = {"traced": 1, "trace_hits": 0, "trace_numbers": 0, "scored": 1, "tiers": {}, "score_errors": 0,
           "litigator": 0, "written": 0, "failed": ["Zelda Quixote", "Ysolde Marrow"], "now_ready": 0}
    for r in (None, res):
        full = p1_enrich.report(p, r, r is not None, 10, 10)
        pub = p1_enrich.public_log(full)
        assert _clean(pub) == [], pub
        assert "Not traced (needs a person / decision-maker): 2" in pub
    assert "Failed: 2 owner(s)" in p1_enrich.public_log(p1_enrich.report(p, res, True, 10, 10))
    # Slack (the full text) keeps the detail
    assert "Zelda Quixote" in p1_enrich.report(p, res, True, 10, 10)


def test_obituary_dp_report_names_stay_out_of_public_log():
    recs = [{"owner": {"first_name": "Zelda", "last_name": "Quixote"}, "address": {"street": "12 Hollowbrook Ln"},
             "last_obituary_date": "2026-11-01"},
            {"owner": {"first_name": "Ysolde", "last_name": "Marrow"}, "address": {"street": "9 Fakewood Ter"}}]
    p = {"records": recs, "counts": {"eligible": 2}}
    args = SimpleNamespace(live=True, screen=False, max_records=10, max_skip=10, max_score=10)
    res = {"classes": {"heir": 1}, "skip_rows": 1, "order": None, "scored": 0, "phones_added": 0, "written": 0,
           "error": None, "failed": ["Zelda Quixote", "Ysolde Marrow: HTTP 500"]}
    for r in (None, res):
        full = obituary_dp.report(p, r, args)
        pub = obituary_dp.public_log(full)
        assert _clean(pub) == [], pub
        assert "2 record line(s) omitted" in pub
    assert "Failed: 2 record(s)" in obituary_dp.public_log(obituary_dp.report(p, res, args))
