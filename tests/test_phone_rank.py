"""CEO-1214-ENRICH phone ranking: Dial First > Dial Second > unscored/inconclusive (native order) > Dial Third;
Dial Fourth, Drop and litigator never auto-selected. Fictional 555 numbers only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import drip_swap as s  # noqa: E402
import pm_text_sender as pts  # noqa: E402


def _ph(n, tags=(), status=None, typ="MOBILE"):
    return {"number": n, "type": typ, "status": status, "tags": list(tags)}


def _pick(*phones, **kw):
    return pts._best_primary({p["number"]: p for p in phones}, **kw)


def test_each_tier_in_order():
    first, second, uns, third = (_ph("5550001", ["Dial First"]), _ph("5550002", ["Dial Second"]),
                                 _ph("5550003", ["smartskip"]), _ph("5550004", ["Dial Third"]))
    assert _pick(third, uns, second, first) == "5550001"
    assert _pick(third, uns, second) == "5550002"
    assert _pick(third, uns) == "5550003"
    assert _pick(third) == "5550004"


def test_unscored_ties_keep_native_order():
    assert _pick(_ph("5550009"), _ph("5550008"), _ph("5550007")) == "5550009"


def test_no_tag_alone_never_disqualifies():
    assert _pick(_ph("5550001")) == "5550001"


def test_fourth_drop_litigator_never_auto_selected():
    for tags in (["Dial Fourth"], ["Drop"], ["Litigator Risk - DNC"], ["Dial First", "Litigator Risk - DNC"]):
        assert _pick(_ph("5550001", tags)) is None, tags


def test_protections_before_score():
    assert _pick(_ph("5550001", ["Dial First"], status="DNC")) is None
    assert _pick(_ph("5550001", ["Dial First"], status="WRONG")) is None
    assert _pick(_ph("5550001", ["Dial First"], typ="LANDLINE")) is None
    assert _pick(_ph("5550001", ["Dial First"], status="DEAD"), _ph("5550002")) == "5550002"


def test_dict_tags():
    assert _pick({"number": "5550001", "type": "MOBILE", "tags": [{"title": "Drop"}]}) is None
    assert _pick({"number": "5550001", "type": "MOBILE", "tags": [{"title": "Dial Second"}]}) == "5550001"


def test_scored_only_keeps_old_meaning_for_enrich():
    assert _pick(_ph("5550001"), _ph("5550002", ["Dial Third"]), scored_only=True) is None
    assert _pick(_ph("5550001"), _ph("5550002", ["Dial Second"]), scored_only=True) == "5550002"


def test_opt_out_never_moves_to_alternate_number():
    det = {"uuid": "p1", "status": "prospecting", "tags": [], "owner": {
        "uuid": "o1", "primary_phone": "5550001", "opt_out": True,
        "phones": [_ph("5550001", ["Dial First"]), _ph("5550002", ["Dial First"]), _ph("5550003")]}}
    d = s.decide(det, [], {"hold": True, "why": "owner opted out", "blocked": {"5550001"}})
    assert d["action"] == "remove" and d["target"] is None
