"""Juez visual: miniaturas, veredictos y degradación a UNVERIFIED."""

import json

import requests

from agents.schemas import MarketComparable
from agents.visual_judge import (
    _extract_meta_image,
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
    assert "UNVERIFIED" in notes[0]
