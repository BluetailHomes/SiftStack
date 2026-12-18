"""Tests for the single-family-detached property-type gate (CEO-1218-INVDIR).

property_type_verdict() classifies a DataSift property detail as:
  exclude - confirmed condo / mobile / manufactured / multi-unit (off buy box)
  flag    - ambiguous (townhouse, bare UNIT/%/PUD/ATTACHED, or no type info): hold, don't drop
  pass    - single-family detached / no disqualifying signal

enroll_block() turns exclude+flag into a "can't enroll" reason so every enrolling job
(am-start, pm-texts, extra-texts, drip-restart, weekly top-up plan AND apply) is gated
from one point.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pm_text_sender import property_type_verdict, enroll_block  # noqa: E402


def v(**kw):
    return property_type_verdict(kw)


# --- EXCLUDE: confirmed ineligible ------------------------------------------------
def test_condo_in_legal_excluded():
    # The real record 52777ebc: structure_type says "(Single)" but the legal is a condo.
    verdict, reason = v(structure_type="Residential (General) (Single)", units=1,
                        legal_description="87 CLARKWOODTOWNHOUSECOND#2 0.1746% 0001 GP")
    assert verdict == "exclude"
    assert "condo" in reason.lower() or "cond" in reason.lower()


def test_plain_condominium_excluded():
    assert v(legal_description="UNIT 4 THE OAKS CONDOMINIUM")[0] == "exclude"


def test_duplex_structure_excluded():
    assert v(structure_type="Duplex")[0] == "exclude"


def test_units_two_excluded():
    assert v(structure_type="Residential (General) (Single)", units=2)[0] == "exclude"


def test_units_as_float_string_excluded():
    assert v(units="3.0")[0] == "exclude"


def test_mobile_home_excluded():
    assert v(structure_type="Mobile Home")[0] == "exclude"


def test_manufactured_excluded():
    assert v(structure_type="Manufactured Housing")[0] == "exclude"


def test_apartment_structure_excluded():
    assert v(structure_type="Apartment")[0] == "exclude"


# --- FLAG: ambiguous, investigate -------------------------------------------------
def test_townhouse_legal_flagged_not_excluded():
    verdict, reason = v(legal_description="LOT 5 MAPLE TOWNHOUSE ADDN")
    assert verdict == "flag"
    assert "townhouse" in reason.lower() or "ambiguous" in reason.lower()


def test_townhouse_structure_flagged():
    assert v(structure_type="Townhouse")[0] == "flag"


def test_bare_unit_flagged():
    # A UNIT with no subdivision LOT/BLK token reads as a possible condo/attached unit -> flag.
    assert v(legal_description="UNIT 12 THE OAKS")[0] == "flag"


def test_unit_letter_flagged():
    # Letter-suffixed units (no digit) are condo-shaped -> flag.
    assert v(legal_description="UNIT B BUILDING 3")[0] == "flag"


def test_townhome_with_unit_still_flagged():
    # TOWNHOMES is a strong token even when a UNIT plat phrase follows -> still flag.
    assert v(legal_description="LOT 1 THE TOWNHOMES UNIT 5 LOT 5")[0] == "flag"


def test_percentage_interest_flagged():
    assert v(legal_description="LOT 1 50.0% INT")[0] == "flag"


def test_pud_flagged():
    assert v(legal_description="LOT 7 WILLOW PUD")[0] == "flag"


def test_attached_flagged():
    assert v(structure_type="Residential Attached")[0] == "flag"


# --- UNKNOWN: no usable type info -> kept (never drop on missing data), counted separately -------
def test_blank_type_unknown_not_flagged():
    assert v(structure_type="", units=0, legal_description="")[0] == "unknown"


def test_general_only_unknown():
    assert v(structure_type="Residential (General)")[0] == "unknown"


# --- PASS: subdivision plat phases ("UNIT NO <n> ... LOT") are detached homes ----
def test_plat_unit_no_with_lot_not_flagged():
    # 98's live data: "GLASGOW VILLAGE UNIT NO 15 LOT 3" is a detached St. Louis Co. home, not a condo.
    assert v(legal_description="GLASGOW VILLAGE UNIT NO 15 LOT 3")[0] == "pass"


def test_plat_castle_point_not_flagged():
    assert v(legal_description="CASTLE POINT UNIT NO 2 LOT 23")[0] == "pass"


def test_plat_unit_hash_with_block_not_flagged():
    assert v(legal_description="SOME SUB UNIT #4 BLK 7 LOT 2")[0] == "pass"


# --- PASS: single-family detached / no signal ------------------------------------
def test_single_family_structure_passes():
    assert v(structure_type="Single Family Residential", units=1)[0] == "pass"


def test_single_family_residential_lowercase_passes():
    # 98: structure_type also comes as lowercase "single family residential"/"residence" (45 records).
    assert v(structure_type="single family residential", units=1)[0] == "pass"
    assert v(structure_type="single family residence", units=1)[0] == "pass"


def test_condominium_unit_excluded_ae39():
    # ae39de32-shaped record: a "CONDOMINIUM UNIT" legal must EXCLUDE, not merely flag.
    assert v(legal_description="WI CONDOMINIUM UNIT 3")[0] == "exclude"


def test_general_single_passes():
    # The common DataSift label "(General) (Single)" has a single-family signal -> keep.
    assert v(structure_type="Residential (General) (Single)", units=1,
             legal_description="LOT 10 BLK 2 OAKWOOD")[0] == "pass"


def test_clean_legal_passes():
    assert v(structure_type="SFR", units=1, legal_description="LOT 4 BLK 1 SUNNYSIDE")[0] == "pass"


def test_second_in_legal_not_matched():
    # "SECOND" must not trigger the \bCOND\b condo rule.
    assert v(structure_type="Single Family", legal_description="SECOND ADDITION LOT 9")[0] == "pass"


def test_thence_in_legal_not_matched():
    # "thence" must not trigger a townhouse/TH rule.
    assert v(structure_type="Single Family",
             legal_description="BEG AT NE COR THENCE W 100FT")[0] == "pass"


# --- enroll_block integration -----------------------------------------------------
def _base():
    # A record that would otherwise pass enroll_block (no outreach_block / hold / post-seq tag).
    return {"tags": [], "owner": {"uuid": "o1", "type": "person", "first_name": "Pat"}}


def test_enroll_block_stops_condo():
    d = _base() | {"legal_description": "UNIT 2 PARK CONDOMINIUM"}
    assert enroll_block(d) and "buy box" in enroll_block(d)


def test_enroll_block_stops_flagged_townhouse():
    d = _base() | {"structure_type": "Townhouse"}
    assert enroll_block(d) and "type review" in enroll_block(d)


def test_enroll_block_allows_single_family():
    d = _base() | {"structure_type": "Single Family Residential", "units": 1}
    assert enroll_block(d) is None


def test_enroll_block_allows_unknown_type():
    # Missing type info must NOT block enrollment (never drop a lead on missing data).
    d = _base() | {"structure_type": "", "legal_description": ""}
    assert enroll_block(d) is None
