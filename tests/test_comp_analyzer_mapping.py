"""Comp analyzer field-mapping + empty-result guards (comp-endpoint-fix-2026-12-18).

The vendor removed Zillow's `similar-sale-homes` endpoint, so comps are now built
from `/search-coordinates` (RECENTLY_SOLD) + a per-comp `/property-details` lookup.
These tests pin the two field mappings that silently broke under the old code and
the rule e8 set: an empty comp set must report "no comps", never a valuation.
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import comp_analyzer as ca  # noqa: E402


# ── date mapping: Zillow dateSold is epoch-MILLISECONDS, not a string ──

def test_parse_sold_date_epoch_ms():
    # 1797235200000 ms == 2026-12-12 UTC-ish; assert it is a real YYYY-MM-DD
    out = ca._parse_sold_date(1797235200000)
    assert len(out) == 10 and out[4] == "-" and out[7] == "-"
    assert out.startswith("202")


def test_parse_sold_date_epoch_seconds_not_rescaled():
    # a 10-digit epoch-seconds value must NOT be divided by 1000
    secs = 1734220800  # ~2024-12
    out = ca._parse_sold_date(secs)
    assert out.startswith("2024-12")


def test_parse_sold_date_string_passthrough_and_empty():
    assert ca._parse_sold_date("2026-11-30T00:00:00") == "2026-11-30"
    assert ca._parse_sold_date("") == ""
    assert ca._parse_sold_date(None) == ""


def test_old_string_slice_would_have_broken_date_filter():
    # Under the old code, str(1797235200000)[:10] == "1797235200" which always
    # sorts LOW against a "2026-..." cutoff and dropped every comp. Guard it.
    cutoff = "2026-06-01"
    assert str(1797235200000)[:10] < cutoff        # the old bug
    assert ca._parse_sold_date(1797235200000) >= cutoff  # fixed


# ── price mapping: unformattedPrice / price / soldPrice, with $ and commas ──

def test_to_float_strips_currency():
    assert ca._to_float("$250,000") == 250000.0
    assert ca._to_float(185000) == 185000.0
    assert ca._to_float(None) == 0.0
    assert ca._to_float("n/a") == 0.0


def _subject():
    return ca.SubjectProperty(address="1 Main", city="KC", state="MO",
                              zip_code="64130", latitude=39.02, longitude=-94.53)


def _item(**kw):
    base = dict(zpid="1", homeType="SINGLE_FAMILY", latitude=39.021,
                longitude=-94.531, dateSold=_recent_epoch_ms())
    base.update(kw)
    return base


def _recent_epoch_ms():
    return int((datetime.now() - timedelta(days=30)).timestamp() * 1000)


def test_price_reads_unformatted_then_price_then_sold():
    subj = _subject()
    cutoff = "2000-01-01"
    # unformattedPrice wins
    c = ca._build_sold_candidates([_item(unformattedPrice=201000, price=1)], subj, 1.0, cutoff)
    assert c and c[0]["sold_price"] == 201000.0
    # falls back to price
    c = ca._build_sold_candidates([_item(price="$199,500")], subj, 1.0, cutoff)
    assert c and c[0]["sold_price"] == 199500.0
    # falls back to soldPrice
    c = ca._build_sold_candidates([_item(soldPrice=175000)], subj, 1.0, cutoff)
    assert c and c[0]["sold_price"] == 175000.0


def test_price_floor_drops_cheap_and_zero():
    subj = _subject()
    c = ca._build_sold_candidates([_item(unformattedPrice=5000)], subj, 1.0, "2000-01-01")
    assert c == []


# ── SFR filter: drop LOT / manufactured / condo / townhouse / multi ──

def test_sfr_filter_keeps_only_single_family():
    subj = _subject()
    cutoff = "2000-01-01"
    for ht in ["LOT", "MANUFACTURED", "CONDO", "TOWNHOUSE", "MULTI_FAMILY", "APARTMENT"]:
        c = ca._build_sold_candidates([_item(homeType=ht, unformattedPrice=150000)], subj, 1.0, cutoff)
        assert c == [], f"{ht} should be dropped"
    for ht in ["SINGLE_FAMILY", "Single Family", "single-family"]:
        c = ca._build_sold_candidates([_item(homeType=ht, unformattedPrice=150000)], subj, 1.0, cutoff)
        assert len(c) == 1, f"{ht} should be kept"
        assert c[0]["home_type"] == ht  # carried through for 75's same-type rule


def test_is_sfr_direct():
    assert ca._is_sfr("SINGLE_FAMILY")
    assert not ca._is_sfr("MANUFACTURED")
    assert not ca._is_sfr("LOT")
    assert not ca._is_sfr("")


# ── date window filter ──

def test_date_window_drops_old_sales():
    subj = _subject()
    old_ms = int((datetime.now() - timedelta(days=400)).timestamp() * 1000)
    cutoff = (datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d")
    c = ca._build_sold_candidates([_item(unformattedPrice=150000, dateSold=old_ms)], subj, 1.0, cutoff)
    assert c == []


def test_distance_filter_drops_far_sales():
    subj = _subject()
    far = _item(unformattedPrice=150000, latitude=40.5, longitude=-95.9)  # ~100+ mi
    c = ca._build_sold_candidates([far], subj, 1.0, "2000-01-01")
    assert c == []


# ── empty-result path: never a valuation ──

def test_calculate_arv_empty_is_no_comps_not_valuation():
    res = ca.calculate_arv(_subject(), [])
    assert res.confidence == "none"
    assert res.confidence_reason == "No comparable sales found"
    assert res.arv_low == 0.0 and res.arv_mid == 0.0 and res.arv_high == 0.0
    assert res.comp_count == 0


def test_fetch_comps_returns_empty_without_api_key():
    assert ca.fetch_comparable_sales(_subject(), api_key="") == []


def test_fetch_comps_returns_empty_without_coordinates():
    subj = ca.SubjectProperty(address="1 Main", city="KC", state="MO", zip_code="64130")
    assert subj.latitude == 0.0
    assert ca.fetch_comparable_sales(subj, api_key="fake-key") == []


def test_fetch_property_details_guards_missing_inputs():
    assert ca.fetch_property_details_by_zpid("", api_key="fake") is None
    assert ca.fetch_property_details_by_zpid("123", api_key="") is None
