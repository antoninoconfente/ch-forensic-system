"""Juez visual: miniaturas, veredictos y degradación a UNVERIFIED."""

import json

import requests

from agents.market_analyst import _is_non_lot_directory_url
from agents.schemas import MarketComparable
from agents.visual_judge import (
    _apply_verdict,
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

    def _og(page_url: str) -> dict:
        calls["og"] += 1
        image = "https://img.example/og.jpg" if "og-hit" in page_url else ""
        return {"status": "ok", "og_image": image, "page_price": "", "http_status": 200}

    def _images(title: str, page_url: str, *, case_id=None, user_email=None) -> str:
        calls["images"] += 1
        if "images-hit" in page_url:
            return "https://img.example/serper.jpg"
        return ""

    monkeypatch.setattr("agents.visual_judge._probe_comparable_page", _og)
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


class _PageResponse:
    def __init__(self, status: int, body: bytes = b""):
        self.status_code = status
        self._body = body

    def iter_content(self, _size):
        if self._body:
            yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_probe_splits_antibot_from_dead_links(monkeypatch):
    from agents.visual_judge import _probe_comparable_page

    def _get(url, **_kwargs):
        if url.endswith("/blocked"):
            return _PageResponse(403)
        if url.endswith("/missing"):
            return _PageResponse(404)
        raise requests.ConnectionError("dns")

    monkeypatch.setattr("agents.visual_judge.requests.get", _get)
    assert _probe_comparable_page("https://shop.example/blocked")["status"] == "blocked"
    assert _probe_comparable_page("https://shop.example/missing")["status"] == "dead"
    assert _probe_comparable_page("https://shop.example/gone")["status"] == "dead"

    images = {"n": 0}

    def _images(*_args, **_kwargs):
        images["n"] += 1
        return "https://img.example/fallback.jpg"

    monkeypatch.setattr("agents.visual_judge._fetch_serper_image_fallback", _images)
    blocked = resolve_comparable_thumbnails(
        [_comp(title="Bloqueado", url="https://shop.example/blocked", source="Tienda")],
        [],
        {},
    )
    assert images["n"] == 1
    assert blocked == ["https://img.example/fallback.jpg"]

    images["n"] = 0
    missing = resolve_comparable_thumbnails(
        [_comp(title="Muerto", url="https://shop.example/missing", source="Tienda")],
        [],
        {},
    )
    assert images["n"] == 0
    assert missing == [""]

    images["n"] = 0
    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", lambda *_args, **_kwargs: None)
    updated, lines = run_visual_judge(
        [_comp(title="Muerto", url="https://shop.example/missing", source="Tienda", match_tier="CLOSE_VARIANT")],
        evidence_image_paths=["/tmp/pieza.jpg"],
        lens_visual_matches=[],
        observed_urls={},
        handoff={},
        client=None,
        model_name="gemini-3.8-flash",
    )
    assert images["n"] == 0
    assert updated[0].url == ""
    assert updated[0].thumbnail_url == ""
    assert updated[0].visual_verdict == "UNVERIFIED"
    assert updated[0].match_tier == "INSUFFICIENT_DATA"
    assert "inaccesible" in updated[0].what_differs.casefold()
    assert any(line.startswith("[DEAD_LINK]") and "https://shop.example/missing" in line for line in lines)


def test_structured_price_syncs_when_snippet_price_differs(monkeypatch):
    from agents.visual_judge import _extract_structured_page_price

    og_html = (
        '<meta property="og:price:amount" content="31">'
        '<meta property="og:price:currency" content="EUR">'
    )
    assert _extract_structured_page_price(og_html) == "31 EUR"
    ld_html = (
        '<script type="application/ld+json">'
        '{"offers": {"price": 145.50, "priceCurrency": "EUR"}}'
        "</script>"
    )
    assert _extract_structured_page_price(ld_html) == "145.50 EUR"

    def _probe(_page_url: str) -> dict:
        return {
            "status": "ok",
            "og_image": "https://img.example/ficha.jpg",
            "page_price": "31 EUR",
            "http_status": 200,
        }

    monkeypatch.setattr("agents.visual_judge._probe_comparable_page", _probe)
    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", lambda *_args, **_kwargs: b"\xff\xd8\xff")
    monkeypatch.setattr("agents.visual_judge.log_finops_metric", lambda **_kwargs: None)

    class _Response:
        text = json.dumps(
            [{"index": 0, "visual_verdict": "SIMILAR_VISUAL", "completeness_mismatch": False, "visual_audit_note": "mismo borde"}]
        )
        usage_metadata = None

    class _Models:
        def generate_content(self, **_kwargs):
            return _Response()

    class _Client:
        models = _Models()

    updated, lines = run_visual_judge(
        [_comp(title="Taza Limoges", url="https://shop.example/lot/31", price_estimate="65 EUR", source="Tienda")],
        evidence_image_paths=["/tmp/pieza.jpg"],
        lens_visual_matches=[],
        observed_urls={},
        handoff={},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    assert updated[0].price_estimate == "31 EUR"
    assert any("[PRICE_SYNC]" in line and "65 EUR" in line and "31 EUR" in line for line in lines)


def test_remote_evidence_and_model_error_are_traced(monkeypatch):
    seen = []

    def _load(source, *, max_side, quality, remote, referer=""):
        seen.append({"source": source, "remote": remote, "referer": referer})
        return b"\xff\xd8\xff"

    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", _load)
    monkeypatch.setattr("agents.visual_judge.log_finops_metric", lambda **_kwargs: None)

    class _Models:
        def generate_content(self, **_kwargs):
            raise RuntimeError("cuota agotada")

    class _Client:
        models = _Models()

    _updated, lines = run_visual_judge(
        [_comp(url="https://www.ebay.com/itm/1")],
        evidence_image_paths=["https://cdn.example/pieza.jpg"],
        lens_visual_matches=[{"url": "https://www.ebay.com/itm/1", "thumbnail": "https://img.example/a.jpg"}],
        observed_urls={},
        handoff={},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    assert seen[0]["source"] == "https://cdn.example/pieza.jpg"
    assert seen[0]["remote"] is True
    assert any(item["source"] == "https://img.example/a.jpg" and item["referer"] == "" for item in seen)
    assert any("RuntimeError" in line and "cuota agotada" in line for line in lines)


def test_recalc_evidence_images_recurse_then_fall_back_to_metadata(tmp_path):
    from agents.orchestrator import _resolve_recalc_evidence_images

    nested = tmp_path / "fotos" / "lote"
    nested.mkdir(parents=True)
    image = nested / "Pieza.JPG"
    image.write_bytes(b"jpeg")
    (tmp_path / "notas.txt").write_text("no", encoding="utf-8")
    found = _resolve_recalc_evidence_images(str(tmp_path), {"evidence_urls": ["https://cdn.example/ignored.jpg"]})
    assert found == [str(image)]

    empty = tmp_path / "vacio"
    empty.mkdir()
    local_photo = tmp_path / "suelta.jpg"
    local_photo.write_bytes(b"jpeg")
    fallback = _resolve_recalc_evidence_images(
        str(empty),
        {
            "evidence_urls": [
                "https://cdn.example/1.jpg",
                {"url": "https://cdn.example/2.jpg"},
                "https://cdn.example/1.jpg",
            ],
            "image_path": str(local_photo),
        },
    )
    assert fallback == [
        "https://cdn.example/1.jpg",
        "https://cdn.example/2.jpg",
        str(local_photo),
    ]


def test_same_site_referer_keeps_lot_host_and_drops_cdn():
    from agents.visual_judge import _same_site_referer

    page = "https://www.shop.example/lot/9"
    assert _same_site_referer("https://cdn.shop.example/a.jpg", page) == page
    assert _same_site_referer("https://shop.example/img/a.jpg", page) == page
    assert _same_site_referer("https://i.ebayimg.com/a.jpg", "https://www.ebay.com/itm/1") == ""


def test_remote_jpeg_retries_without_referer_after_403(monkeypatch):
    from agents.visual_judge import _load_resized_jpeg_bytes

    calls = []

    class _Response:
        def __init__(self, status: int):
            self.status_code = status
            self.content = b"image-bytes"

    def _get(_url, timeout=3.5, headers=None):
        calls.append(dict(headers or {}))
        if headers and headers.get("Referer"):
            return _Response(403)
        return _Response(200)

    monkeypatch.setattr("agents.visual_judge.requests.get", _get)
    monkeypatch.setattr("agents.visual_judge.Image.open", lambda _payload: object())
    monkeypatch.setattr(
        "agents.visual_judge._jpeg_bytes",
        lambda _image, *, max_side, quality: b"jpeg-ok",
    )
    loaded = _load_resized_jpeg_bytes(
        "https://i.ebayimg.com/a.jpg",
        max_side=384,
        quality=80,
        remote=True,
        referer="https://www.ebay.com/itm/1",
    )
    assert loaded == b"jpeg-ok"
    assert len(calls) == 2
    assert calls[0].get("Referer") == "https://www.ebay.com/itm/1"
    assert "Referer" not in calls[1]


def test_visual_judge_uses_next_evidence_image(monkeypatch, tmp_path):
    seen = []
    bad = tmp_path / "rota.jpg"
    good = tmp_path / "buena.jpg"
    good.write_bytes(b"jpeg")

    def _load(source, *, max_side, quality, remote, referer=""):
        seen.append(str(source))
        if source == str(bad):
            return None
        return b"\xff\xd8\xff"

    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", _load)
    monkeypatch.setattr("agents.visual_judge.log_finops_metric", lambda **_kwargs: None)

    class _Response:
        text = json.dumps(
            [{"index": 0, "visual_verdict": "SIMILAR_VISUAL", "completeness_mismatch": False, "visual_audit_note": "mismo borde"}]
        )
        usage_metadata = None

    class _Models:
        def generate_content(self, **_kwargs):
            return _Response()

    class _Client:
        models = _Models()

    updated, lines = run_visual_judge(
        [_comp()],
        evidence_image_paths=[str(bad), str(good)],
        lens_visual_matches=[{"url": "https://www.ebay.com/itm/1", "thumbnail": "https://img.example/a.jpg"}],
        observed_urls={},
        handoff={},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    assert seen[0] == str(bad)
    assert seen[1] == str(good)
    assert updated[0].visual_verdict == "SIMILAR_VISUAL"
    assert any(line.startswith("[VISUAL_JUDGE]") for line in lines)


def test_recalc_evidence_signs_storage_keys_and_prefers_cached_paths(monkeypatch, tmp_path):
    from agents.orchestrator import _resolve_recalc_evidence_images

    local_photo = tmp_path / "cache.jpg"
    local_photo.write_bytes(b"jpeg")

    def _sign(path: str, expires_in: int = 3600) -> str:
        if "missing" in path:
            return ""
        return f"https://signed.example/{path}"

    monkeypatch.setattr("database.client.get_signed_evidence_url", _sign)
    empty = tmp_path / "sin-fotos"
    empty.mkdir()
    resolved = _resolve_recalc_evidence_images(
        str(empty),
        {
            "evidence_urls": [
                "cases/EXP-CH-3DF1/evidence_1.jpeg",
                "https://cdn.example/ya.jpg",
                str(local_photo),
                "cases/EXP-CH-3DF1/missing.jpeg",
            ],
        },
    )
    assert resolved == [
        "https://signed.example/cases/EXP-CH-3DF1/evidence_1.jpeg",
        "https://cdn.example/ya.jpg",
        str(local_photo),
    ]

    preferred = _resolve_recalc_evidence_images(
        str(tmp_path),
        {"evidence_urls": ["cases/EXP-CH-3DF1/evidence_1.jpeg"]},
        preferred_paths=[str(local_photo), "https://cdn.example/cache.jpg"],
    )
    assert preferred == [str(local_photo), "https://cdn.example/cache.jpg"]


def test_visual_judge_sends_up_to_three_evidence_photos(monkeypatch, tmp_path):
    paths = []
    for name in ("rota.jpg", "frente.jpg", "sello.jpg", "reverso.jpg", "extra.jpg"):
        path = tmp_path / name
        path.write_bytes(b"jpeg")
        paths.append(str(path))
    seen = []

    def _load(source, *, max_side, quality, remote, referer=""):
        seen.append(str(source))
        if source.endswith("rota.jpg"):
            return None
        return f"bytes:{source}".encode()

    monkeypatch.setattr("agents.visual_judge._load_resized_jpeg_bytes", _load)
    monkeypatch.setattr("agents.visual_judge.log_finops_metric", lambda **_kwargs: None)
    captured: dict = {}

    class _Response:
        text = json.dumps(
            [{"index": 0, "visual_verdict": "SIMILAR_VISUAL", "completeness_mismatch": False, "visual_audit_note": "mismo borde"}]
        )
        usage_metadata = None

    class _Models:
        def generate_content(self, **kwargs):
            captured["contents"] = kwargs["contents"]
            return _Response()

    class _Client:
        models = _Models()

    updated, _lines = run_visual_judge(
        [_comp()],
        evidence_image_paths=paths,
        lens_visual_matches=[{"url": "https://www.ebay.com/itm/1", "thumbnail": "https://img.example/a.jpg"}],
        observed_urls={},
        handoff={"suggested_title": "Plato"},
        client=_Client(),
        model_name="gemini-3.8-flash",
    )
    labels = [item for item in captured["contents"] if isinstance(item, str) and item.startswith("FOTO DEL EXPEDIENTE")]
    assert seen[:4] == paths[:4]
    assert paths[4] not in seen
    assert labels == [
        "FOTO DEL EXPEDIENTE 1 DE 3.",
        "FOTO DEL EXPEDIENTE 2 DE 3.",
        "FOTO DEL EXPEDIENTE 3 DE 3.",
    ]
    assert updated[0].visual_verdict == "SIMILAR_VISUAL"


def test_apply_verdict_similar_visual_degrades_exact_match_to_close_variant():
    comp = _comp(match_tier="EXACT_MATCH")
    applied = _apply_verdict(
        comp,
        "https://img.example/thumb.jpg",
        {
            "visual_verdict": "SIMILAR_VISUAL",
            "visual_audit_note": "perfil distinto",
            "completeness_mismatch": False,
        },
    )
    assert applied.visual_verdict == "SIMILAR_VISUAL"
    assert applied.match_tier == "CLOSE_VARIANT"


def test_apply_verdict_similar_visual_does_not_upgrade_category_proxy():
    comp = _comp(match_tier="CATEGORY_PROXY")
    applied = _apply_verdict(
        comp,
        "",
        {
            "visual_verdict": "SIMILAR_VISUAL",
            "visual_audit_note": "categoría aproximada",
            "completeness_mismatch": False,
        },
    )
    assert applied.match_tier == "CATEGORY_PROXY"
