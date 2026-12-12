"""Juez visual: miniaturas, veredictos y degradación a UNVERIFIED."""

import json

import requests

from agents.market_analyst import _is_non_lot_directory_url
from agents.schemas import MarketComparable
from agents.visual_judge import (
    _extract_meta_image,
    _fetch_serper_image_fallback,
    resolve_comparable_thumbnails,
    run_visual_judge,
)


def _comp(**kwargs) -> MarketComparable:
    payload = {
        "source": "eBay",
        "title": "Taza",
        "url": "https://www.ebay.com/itm/1",
        "price_estimate": "80 EUR",
        "price_type": "active_listing",
        "match_tier": "CLOSE_VARIANT",
    }
    payload.update(kwargs)
    return MarketComparable.model_validate(payload)


def test_historical_comparable_accepts_empty_visual_fields():
    comp = MarketComparable.model_validate({"title": "Lote antiguo", "source": "Catawiki"})
    assert comp.thumbnail_url == ""
    assert comp.visual_verdict == ""
    assert comp.visual_completeness_mismatch is False
    coerced = MarketComparable.model_validate(
        {"visual_verdict": "no-existe", "visual_completeness_mismatch": "sí"}
    )
    assert coerced.visual_verdict == ""
    assert coerced.visual_completeness_mismatch is True


def test_og_image_and_lens_thumbnail_reuse(monkeypatch):
    page = "https://shop.example/lot/9"
    html = '<html><head><meta property="og:image" content="/thumb.jpg"></head></html>'
    assert _extract_meta_image(html, page) == "https://shop.example/thumb.jpg"

    called = {"n": 0}

    def _boom(*_args, **_kwargs):
        called["n"] += 1
        raise requests.Timeout("lento")

    monkeypatch.setattr("agents.visual_judge.requests.get", _boom)
    monkeypatch.setattr("agents.visual_judge._fetch_serper_image_fallback", lambda *_args, **_kwargs: "")
    lens = [{"url": "https://www.ebay.com/itm/1", "thumbnail": "https://img.example/a.jpg", "title": "Taza"}]
    thumbs = resolve_comparable_thumbnails([_comp()], lens, {})
    assert thumbs == ["https://img.example/a.jpg"]
    assert called["n"] == 0

    bare = _comp(url="https://shop.example/lot/9", source="Tienda")
    resolved = resolve_comparable_thumbnails([bare], [], {})
    assert resolved == [""]


def test_visual_verdicts_and_network_failure(monkeypatch):
    monkeypatch.setattr("agents.visual_judge.log_finops_metric", lambda **_kwargs: None)
    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", lambda *_args, **_kwargs: b"\xff\xd8\xff")

    class _Response:
        text = json.dumps(
            [
                {
                    "index": 0,
                    "visual_verdict": "EXACT_VISUAL",
                    "completeness_mismatch": False,
                    "visual_audit_note": "mismo patrón de café",
                },
                {
                    "index": 1,
                    "visual_verdict": "VISUAL_MISMATCH",
                    "completeness_mismatch": True,
                    "visual_audit_note": "solo tazas sin platillos",
                },
            ]
        )
        usage_metadata = None

    class _Models:
        def generate_content(self, **_kwargs):
            return _Response()

    class _Client:
        models = _Models()

    comps = [
        _comp(title="Juego completo", url="https://www.catawiki.com/l/1", source="Catawiki"),
        _comp(title="Solo tazas", url="https://www.ebay.com/itm/2"),
    ]
    updated, lines = run_visual_judge(
        comps,
        evidence_image_paths=["/tmp/pieza.jpg"],
        lens_visual_matches=[
            {"url": "https://www.catawiki.com/l/1", "thumbnail": "https://img.example/1.jpg"},
            {"url": "https://www.ebay.com/itm/2", "thumbnail": "https://img.example/2.jpg"},
        ],
        observed_urls={},
        handoff={"suggested_title": "Juego de café", "materials": ["porcelana"]},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    assert updated[0].visual_verdict == "EXACT_VISUAL"
    assert updated[0].match_tier == "EXACT_MATCH"
    assert updated[0].thumbnail_url == "https://img.example/1.jpg"
    assert updated[1].visual_verdict == "VISUAL_MISMATCH"
    assert updated[1].match_tier == "INSUFFICIENT_DATA"
    assert updated[1].visual_completeness_mismatch is True
    assert "platillos" in updated[1].what_differs
    assert any(line.startswith("[VISUAL_JUDGE]") for line in lines)

    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", lambda *_args, **_kwargs: None)
    degraded, notes = run_visual_judge(
        [_comp()],
        evidence_image_paths=["/tmp/pieza.jpg"],
        lens_visual_matches=[{"url": "https://www.ebay.com/itm/1", "thumbnail": "https://img.example/a.jpg"}],
        observed_urls={},
        handoff={},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    assert degraded[0].visual_verdict == "UNVERIFIED"
    assert degraded[0].thumbnail_url == "https://img.example/a.jpg"
    assert notes[0].startswith("[VISUAL_JUDGE] Miniaturas resueltas:")
    assert any("UNVERIFIED" in line for line in notes)


def test_directory_urls_are_filtered_and_lot_pages_pass():
    assert _is_non_lot_directory_url("https://www.ebay.com/b/Porcelain/123")
    assert _is_non_lot_directory_url("https://www.ebay.com/sch/i.html?_nkw=taza")
    assert _is_non_lot_directory_url("https://www.etsy.com/search?q=limoges")
    assert _is_non_lot_directory_url("https://www.etsy.com/market/coffee_set")
    assert not _is_non_lot_directory_url("https://www.ebay.com/itm/123456")
    assert not _is_non_lot_directory_url("https://www.catawiki.com/l/9988")
    assert not _is_non_lot_directory_url("https://www.liveauctioneers.com/listing/42")


def test_thumbnail_cascade_priority_and_fallback_cap(monkeypatch):
    calls = {"og": 0, "images": 0}

    def _og(page_url: str) -> str:
        calls["og"] += 1
        if "og-hit" in page_url:
            return "https://img.example/og.jpg"
        return ""

    def _images(title: str, page_url: str, *, case_id=None, user_email=None) -> str:
        calls["images"] += 1
        if "images-hit" in page_url:
            return "https://img.example/serper.jpg"
        return ""

    monkeypatch.setattr("agents.visual_judge._fetch_og_image", _og)
    monkeypatch.setattr("agents.visual_judge._fetch_serper_image_fallback", _images)
    comps = [
        _comp(title="Lens", url="https://www.catawiki.com/l/1"),
        _comp(title="Serper", url="https://www.drouot.com/lot/2"),
        _comp(title="Open Graph", url="https://shop.example/og-hit/3"),
        _comp(title="Images", url="https://shop.example/images-hit/4"),
        _comp(title="Vacío", url="https://shop.example/miss/5"),
        _comp(title="Fuera de cupo", url="https://shop.example/extra/6"),
    ]
    thumbs = resolve_comparable_thumbnails(
        comps,
        [{"url": "https://www.catawiki.com/l/1", "thumbnail": "https://img.example/lens.jpg"}],
        {},
        {"https://drouot.com/lot/2": "https://img.example/organic.jpg"},
        max_serper_image_fallbacks=2,
    )
    assert thumbs[0] == "https://img.example/lens.jpg"
    assert thumbs[1] == "https://img.example/organic.jpg"
    assert thumbs[2] == "https://img.example/og.jpg"
    assert thumbs[3] == "https://img.example/serper.jpg"
    assert thumbs[4] == ""
    assert thumbs[5] == ""
    assert calls["images"] == 2
    assert calls["og"] == 3


def test_serper_image_fallback_degrades_cleanly(monkeypatch):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    assert _fetch_serper_image_fallback("Taza", "https://www.ebay.com/itm/1") == ""

    monkeypatch.setenv("SERPER_API_KEY", "test-key")

    def _boom(*_args, **_kwargs):
        raise requests.Timeout("serper caído")

    monkeypatch.setattr("agents.visual_judge.requests.post", _boom)
    assert _fetch_serper_image_fallback("Taza", "https://www.ebay.com/itm/1") == ""
