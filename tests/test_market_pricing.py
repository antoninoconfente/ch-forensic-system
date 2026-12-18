"""Motor híbrido de precios y prioridad del contrato de tasación."""

from agents.market_pricing import (
    compute_statistical_anchor,
    detect_valuation_red_flags,
    enforce_comparable_price_type,
    parse_price_to_eur,
)
from agents.schemas import MarketComparable, MarketValuationReport
from utils.parsers import _extract_true_market_valuation


def _comp(**kwargs) -> MarketComparable:
    payload = {
        "source": "eBay",
        "title": "Lote",
        "price_estimate": "100 EUR",
        "price_type": "active_listing",
        "match_tier": "CLOSE_VARIANT",
        "lot_format": "single_item",
    }
    payload.update(kwargs)
    return MarketComparable.model_validate(payload)


def test_ebay_listing_is_reclassified_off_sold_auction():
    comp = _comp(
        url="https://www.ebay.com/itm/123456",
        price_type="sold_auction",
        title="Juego de café",
    )
    updated, note = enforce_comparable_price_type(comp)
    assert updated.price_type == "active_listing"
    assert note and note.startswith("[PRICE_TYPE_GUARD]")
    assert comp.price_type == "sold_auction"


def test_ebay_source_without_url_ignores_sold_wording():
    comp = _comp(
        url="",
        source="eBay",
        price_type="sold_auction",
        notes="Lote vendido sold site:ebay.com",
    )
    updated, note = enforce_comparable_price_type(comp)
    assert updated.price_type == "active_listing"
    assert note and note.startswith("[PRICE_TYPE_GUARD]")


def test_closed_auction_houses_keep_sold_auction():
    for source, url in (
        ("Catawiki", "https://www.catawiki.com/l/99"),
        ("Christie's", "https://www.christies.com/lot/1"),
    ):
        updated, note = enforce_comparable_price_type(
            _comp(source=source, url=url, price_type="sold_auction", title="Rematado")
        )
        assert updated.price_type == "sold_auction"
        assert note is None


def test_visual_mismatch_is_excluded_and_completeness_caps_weight():
    mismatch = _comp(
        price_estimate="1000 EUR",
        price_type="active_listing",
        match_tier="EXACT_MATCH",
        visual_verdict="VISUAL_MISMATCH",
    )
    incomplete = _comp(
        source="Catawiki",
        url="https://www.catawiki.com/l/2",
        price_estimate="200 EUR",
        price_type="sold_auction",
        match_tier="CLOSE_VARIANT",
        visual_completeness_mismatch=True,
    )
    anchor = compute_statistical_anchor([mismatch, incomplete])
    excluded = next(row for row in anchor["comparables"] if row["excluded_by_visual_judge"])
    kept = next(row for row in anchor["comparables"] if row["completeness_mismatch"])
    assert excluded["weight"] == 0.0
    assert anchor["exact_count"] == 0
    assert anchor["valid_count"] == 1
    assert kept["weight"] <= 0.20
    assert anchor["close_count"] == 1


def test_fx_and_active_listing_discount():
    assert parse_price_to_eur("305 EUR") == 305
    assert parse_price_to_eur("1.250 €") == 1250
    assert abs(parse_price_to_eur("US $330.00") - 303.6) < 0.01
    assert abs(parse_price_to_eur("£220") - 257.4) < 0.01
    assert parse_price_to_eur("100-150 EUR") == 125
    anchor = compute_statistical_anchor(
        [_comp(price_estimate="100 EUR", price_type="active_listing", match_tier="EXACT_MATCH")]
    )
    assert abs(anchor["comparables"][0]["effective_eur"] - 65) < 0.01
    assert anchor["confidence_cap"] == 80


def test_similar_visual_exact_match_tier_counts_as_close_for_confidence_cap():
    anchor = compute_statistical_anchor(
        [
            _comp(
                match_tier="EXACT_MATCH",
                visual_verdict="SIMILAR_VISUAL",
                price_estimate="100 EUR",
                price_type="sold_auction",
                source="Catawiki",
                url="https://www.catawiki.com/l/1",
            ),
        ]
    )
    assert anchor["exact_count"] == 0
    assert anchor["close_count"] >= 1
    assert anchor["confidence_cap"] <= 60
    assert anchor["confidence_cap"] != 80


def test_confidence_cap_follows_match_tier():
    exact = compute_statistical_anchor(
        [
            _comp(price_estimate="100 EUR", price_type="sold_auction", match_tier="EXACT_MATCH", source="Christie's", url="https://www.christies.com/lot/1"),
            _comp(price_estimate="120 EUR", price_type="sold_auction", match_tier="EXACT_MATCH", source="Sotheby's", url="https://www.sothebys.com/lot/2"),
        ]
    )
    assert exact["confidence_cap"] == 95
    close = compute_statistical_anchor(
        [
            _comp(match_tier="CLOSE_VARIANT", price_type="sold_auction", source="Bonhams", url="https://www.bonhams.com/lot/1"),
            _comp(match_tier="CLOSE_VARIANT", price_estimate="140 EUR", price_type="sold_auction", source="Phillips", url="https://www.phillips.com/lot/2"),
        ]
    )
    assert close["confidence_cap"] == 70
    proxy = compute_statistical_anchor(
        [_comp(match_tier="CATEGORY_PROXY", price_type="sold_auction", source="Catawiki", url="https://www.catawiki.com/l/1")]
    )
    assert proxy["confidence_cap"] == 50
    empty = compute_statistical_anchor([])
    assert empty["confidence_cap"] == 35
    assert empty["valid_count"] == 0


def test_red_flag_on_inflated_band_versus_ebay_net_prices():
    comps = [
        _comp(title="Juego completo", price_estimate="305 EUR", url="https://www.ebay.com/itm/1"),
        _comp(title="Juego incompleto", price_estimate="120 EUR", url="https://www.ebay.com/itm/2"),
        _comp(title="Pieza suelta", price_estimate="85 EUR", url="https://www.ebay.com/itm/3"),
    ]
    anchor = compute_statistical_anchor(comps)
    assert abs(anchor["max_effective_eur"] - 198.25) < 0.02
    report = MarketValuationReport.model_validate(
        {
            "estimated_value_low": 320,
            "estimated_value_high": 450,
            "recommended_acquisition_ceiling": 280,
            "external_comparables": [comp.model_dump() for comp in comps],
        }
    )
    flags = detect_valuation_red_flags(report, anchor, has_intrinsic_floor=False)
    assert any("1.6" in flag or "×" in flag for flag in flags)
    assert any("450" in flag for flag in flags)


def test_structured_market_contract_beats_markdown_regex():
    markdown = "Mercado Secundario | 900 € – 1.200 €"
    valued = _extract_true_market_valuation(
        markdown,
        {
            "market_valuation_report": {
                "estimated_value_low": 111,
                "estimated_value_high": 145,
                "currency": "EUR",
            }
        },
    )
    assert "900" not in valued["display"]
    assert "111" in valued["display"]
    banner = _extract_true_market_valuation(
        markdown,
        {
            "market_value_range": "320 € – 450 €",
            "market_valuation_low": 320,
            "market_valuation_high": 450,
            "market_valuation_report": {
                "estimated_value_low": 320,
                "estimated_value_high": 450,
                "currency": "EUR",
            },
        },
    )
    assert banner["display"] == "320 € – 450 €"
    historical = _extract_true_market_valuation("Fair Market Value 200 € – 300 €", {})
    assert "200" in historical["display"]
    assert "300" in historical["display"]
