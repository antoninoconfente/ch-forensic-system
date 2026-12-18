"""Juez visual multimodal: una sola llamada Gemini por expediente."""

from __future__ import annotations

import io
import json
import os
import re
import time
from datetime import datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from google.genai import types
from PIL import Image

from agents.market_pricing import parse_price_to_eur
from agents.schemas import MarketComparable
from database.client import log_finops_metric

_MAX_CANDIDATES = 5
_MAX_EVIDENCE_PHOTOS = 3
_HTML_LIMIT = 64 * 1024
_THUMB_LIMIT = int(1.5 * 1024 * 1024)
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}
_META_IMAGE = re.compile(
    r"<meta\b[^>]*(?:property|name)\s*=\s*['\"](?:og:image|twitter:image)['\"][^>]*>",
    re.IGNORECASE,
)
_CONTENT_ATTR = re.compile(r"content\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)
_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*['\"]([^'\"]*)['\"]""")
_LDJSON_BLOCK = re.compile(
    r"<script\b[^>]*type\s*=\s*['\"]application/ld\+json['\"][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_PRICE_AMOUNT_KEYS = {"og:price:amount", "product:price:amount"}
_PRICE_CURRENCY_KEYS = {"og:price:currency", "product:price:currency"}
_KNOWN_CURRENCIES = {"EUR", "USD", "GBP", "CHF"}
_VERDICTS = {"EXACT_VISUAL", "SIMILAR_VISUAL", "VISUAL_MISMATCH"}


def _normalize_url_key(url: str) -> str:
    raw = str(url or "").strip().rstrip(".,);")
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        return ""
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((scheme, host, parts.path.rstrip("/"), parts.query, ""))


def _http_url(url: str) -> str:
    raw = str(url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return raw


def _extract_meta_image(html: str, page_url: str) -> str:
    for tag in _META_IMAGE.findall(html or ""):
        content = _CONTENT_ATTR.search(tag)
        if not content:
            continue
        target = urljoin(page_url, content.group(1).strip())
        if _http_url(target):
            return target
    return ""


def _meta_attrs(tag: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for key, value in _ATTR.findall(tag or ""):
        found.setdefault(key.lower(), value.strip())
    return found


def _parse_amount(raw) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if value > 0 else None
    text = str(raw).strip().replace(" ", "").replace("€", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _format_price(amount: float, currency: str) -> str:
    code = str(currency or "").strip().upper()
    if abs(amount - round(amount)) < 1e-6:
        rendered = str(int(round(amount)))
    else:
        rendered = f"{amount:.2f}"
    return f"{rendered} {code}"


def _currency_from(raw: str, amount_text: str = "") -> str:
    code = str(raw or "").strip().upper()
    if code in _KNOWN_CURRENCIES:
        return code
    if "€" in f"{raw or ''} {amount_text or ''}":
        return "EUR"
    return ""


def _price_from_offer(offer: dict) -> str:
    amount_raw = offer.get("price")
    amount = _parse_amount(amount_raw)
    if amount is None and isinstance(amount_raw, dict):
        amount = _parse_amount(amount_raw.get("price") or amount_raw.get("value"))
        currency = _currency_from(
            str(amount_raw.get("priceCurrency") or offer.get("priceCurrency") or ""),
            str(amount_raw),
        )
    else:
        currency = _currency_from(str(offer.get("priceCurrency") or ""), str(amount_raw or ""))
    if amount is None or not currency:
        return ""
    return _format_price(amount, currency)


def _walk_jsonld_price(node) -> str:
    if isinstance(node, list):
        for item in node:
            found = _walk_jsonld_price(item)
            if found:
                return found
        return ""
    if not isinstance(node, dict):
        return ""
    offers = node.get("offers")
    if isinstance(offers, dict):
        found = _price_from_offer(offers)
        if found:
            return found
    elif isinstance(offers, list):
        for offer in offers:
            if isinstance(offer, dict):
                found = _price_from_offer(offer)
                if found:
                    return found
    for key, value in node.items():
        if key == "offers":
            continue
        if isinstance(value, (dict, list)):
            found = _walk_jsonld_price(value)
            if found:
                return found
    return ""


def _extract_structured_page_price(html: str) -> str:
    """Importe de ficha ya descargada: meta de precio o JSON-LD offers.price."""
    amount_text = ""
    currency_text = ""
    for tag in _META_TAG.findall(html or ""):
        attrs = _meta_attrs(tag)
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if key in _PRICE_AMOUNT_KEYS and not amount_text:
            amount_text = content
        elif key in _PRICE_CURRENCY_KEYS and not currency_text:
            currency_text = content
    amount = _parse_amount(amount_text)
    currency = _currency_from(currency_text, amount_text)
    if amount is not None and currency:
        return _format_price(amount, currency)
    for block in _LDJSON_BLOCK.findall(html or ""):
        try:
            payload = json.loads(block.strip())
        except Exception:
            continue
        found = _walk_jsonld_price(payload)
        if found:
            return found
    return ""


def _probe_result(status: str, *, og_image: str = "", page_price: str = "", http_status: int | None = None) -> dict:
    return {
        "status": status,
        "og_image": og_image,
        "page_price": page_price,
        "http_status": http_status,
    }


def _read_html_prefix(response) -> str:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(4096):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= _HTML_LIMIT:
            break
    return b"".join(chunks).decode("utf-8", errors="ignore")


def _probe_comparable_page(page_url: str) -> dict:
    """Una sola lectura ligera: anti-bot, enlace muerto, og:image y precio de ficha."""
    try:
        with requests.get(
            page_url,
            timeout=3.5,
            stream=True,
            headers=_BROWSER_HEADERS,
        ) as response:
            code = int(response.status_code)
            if code in {403, 429}:
                return _probe_result("blocked", http_status=code)
            if code in {404, 410, 451} or 500 <= code < 600:
                return _probe_result("dead", http_status=code)
            if 200 <= code < 400:
                html = _read_html_prefix(response)
                return _probe_result(
                    "ok",
                    og_image=_extract_meta_image(html, page_url),
                    page_price=_extract_structured_page_price(html),
                    http_status=code,
                )
            return _probe_result("dead", http_status=code)
    except requests.exceptions.Timeout:
        return _probe_result("timeout")
    except requests.exceptions.ConnectionError:
        return _probe_result("dead")
    except Exception:
        return _probe_result("dead")


def _fetch_og_image(page_url: str) -> str:
    try:
        return str(_probe_comparable_page(page_url).get("og_image") or "")
    except Exception:
        return ""


def _fetch_serper_image_fallback(
    title: str,
    page_url: str,
    *,
    case_id: str | None = None,
    user_email: str | None = None,
) -> str:
    api_key = os.getenv("SERPER_API_KEY")
    if not api_key:
        return ""
    host = urlsplit(str(page_url or "")).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = f"{str(title or '')[:90]} {host}".strip()
    if not query:
        return ""
    started = time.perf_counter()
    try:
        response = requests.post(
            "https://google.serper.dev/images",
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            data=json.dumps({"q": query, "num": 3}),
            timeout=5,
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        try:
            log_finops_metric(
                agent_name="TasadorVisual",
                provider="serper",
                operation_type="serper_images_fallback",
                credits_used=1,
                execution_time_ms=elapsed,
                case_id=case_id,
                user_email=user_email,
            )
        except Exception:
            pass
        payload = response.json()
        images = payload.get("images") or payload.get("image_results") or []
        for item in images:
            if not isinstance(item, dict):
                continue
            candidate = str(item.get("imageUrl") or item.get("thumbnailUrl") or "").strip()
            if _http_url(candidate):
                return candidate
    except Exception:
        return ""
    return ""


def _thumbnail_summary(counts: dict[str, int], total: int) -> str:
    considered = min(total, _MAX_CANDIDATES)
    resolved = sum(counts.get(name, 0) for name in ("lens", "serper", "og_image", "serper_images"))
    return (
        f"[VISUAL_JUDGE] Miniaturas resueltas: {resolved}/{considered} "
        f"(lens={counts.get('lens', 0)}, serper={counts.get('serper', 0)}, "
        f"og_image={counts.get('og_image', 0)}, serper_images={counts.get('serper_images', 0)})"
    )


def _resolve_thumbnail_probe(
    comparables: list[MarketComparable],
    lens_visual_matches: list[dict] | None,
    observed_urls: dict[str, str] | None = None,
    serper_thumbnails: dict[str, str] | None = None,
    *,
    case_id: str | None = None,
    user_email: str | None = None,
    max_serper_image_fallbacks: int = 2,
) -> tuple[list[str], dict[str, int], set[int], dict[int, str]]:
    """Cascada de miniaturas más enlaces muertos y precios leídos en la ficha."""
    lens_thumbs: dict[str, str] = {}
    for match in lens_visual_matches or []:
        if not isinstance(match, dict):
            continue
        thumb = str(match.get("thumbnail") or "").strip()
        key = _normalize_url_key(str(match.get("url") or ""))
        if key and _http_url(thumb):
            lens_thumbs[key] = thumb
    observed = observed_urls or {}
    organic = serper_thumbnails or {}
    counts = {"lens": 0, "serper": 0, "og_image": 0, "serper_images": 0, "none": 0}
    fallbacks_used = 0
    resolved: list[str] = []
    dead_indices: set[int] = set()
    page_prices: dict[int, str] = {}
    for index, comp in enumerate(comparables or []):
        if index >= _MAX_CANDIDATES:
            resolved.append("")
            continue
        key = _normalize_url_key(comp.url)
        canonical = observed.get(key) if key else ""
        canon_key = _normalize_url_key(canonical)
        page = _http_url(comp.url)
        thumb = ""
        origin = "none"
        if key and key in lens_thumbs:
            thumb, origin = lens_thumbs[key], "lens"
        elif canon_key and canon_key in lens_thumbs:
            thumb, origin = lens_thumbs[canon_key], "lens"
        if not thumb:
            candidate = ""
            if key:
                candidate = str(organic.get(key) or "")
            if not _http_url(candidate) and canon_key:
                candidate = str(organic.get(canon_key) or "")
            if _http_url(candidate):
                thumb, origin = candidate, "serper"
        if not thumb and page:
            probe = _probe_comparable_page(page)
            page_price = str(probe.get("page_price") or "").strip()
            if page_price:
                page_prices[index] = page_price
            status = str(probe.get("status") or "")
            if status == "dead":
                dead_indices.add(index)
            elif status == "ok" and probe.get("og_image"):
                thumb, origin = str(probe["og_image"]), "og_image"
        if (
            not thumb
            and index not in dead_indices
            and fallbacks_used < max_serper_image_fallbacks
            and (str(comp.title or "").strip() or page)
        ):
            fallbacks_used += 1
            found = _fetch_serper_image_fallback(
                comp.title,
                page or comp.url,
                case_id=case_id,
                user_email=user_email,
            )
            if found:
                thumb, origin = found, "serper_images"
        counts[origin] += 1
        resolved.append(thumb)
    return resolved, counts, dead_indices, page_prices


def resolve_comparable_thumbnails_with_sources(
    comparables: list[MarketComparable],
    lens_visual_matches: list[dict] | None,
    observed_urls: dict[str, str] | None = None,
    serper_thumbnails: dict[str, str] | None = None,
    *,
    case_id: str | None = None,
    user_email: str | None = None,
    max_serper_image_fallbacks: int = 2,
) -> tuple[list[str], dict[str, int]]:
    """Cascada lens → serper orgánico → og:image → Serper Images, con tope de fallbacks."""
    thumbs, counts, _dead, _prices = _resolve_thumbnail_probe(
        comparables,
        lens_visual_matches,
        observed_urls,
        serper_thumbnails,
        case_id=case_id,
        user_email=user_email,
        max_serper_image_fallbacks=max_serper_image_fallbacks,
    )
    return thumbs, counts


def resolve_comparable_thumbnails(
    comparables: list[MarketComparable],
    lens_visual_matches: list[dict] | None,
    observed_urls: dict[str, str] | None = None,
    serper_thumbnails: dict[str, str] | None = None,
    *,
    case_id: str | None = None,
    user_email: str | None = None,
    max_serper_image_fallbacks: int = 2,
) -> list[str]:
    """Miniaturas de los comparables. Mantiene el contrato histórico de lista de URLs."""
    thumbs, _counts = resolve_comparable_thumbnails_with_sources(
        comparables,
        lens_visual_matches,
        observed_urls,
        serper_thumbnails,
        case_id=case_id,
        user_email=user_email,
        max_serper_image_fallbacks=max_serper_image_fallbacks,
    )
    return thumbs


def _vj_log(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def _clean_host(url: str) -> str:
    host = (urlsplit(str(url or "")).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _base_domain(host: str) -> str:
    parts = [part for part in str(host or "").split(".") if part]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _same_site_referer(thumb_url: str, page_url: str) -> str:
    """Referer de la ficha solo si la miniatura vive en el mismo sitio."""
    thumb_host = _clean_host(thumb_url)
    page_host = _clean_host(page_url)
    page = str(page_url or "").strip()
    if not thumb_host or not page_host or not page:
        return ""
    if thumb_host == page_host or _base_domain(thumb_host) == _base_domain(page_host):
        return page
    return ""


def _jpeg_bytes(image: Image.Image, *, max_side: int, quality: int) -> bytes:
    frame = image
    if frame.mode != "RGB":
        frame = frame.convert("RGB")
    frame.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _log_image_failure(source: str, status, exc: Exception | None) -> None:
    http = status if status is not None else "—"
    name = type(exc).__name__ if exc is not None else "HTTPError"
    _vj_log(f"[VISUAL_JUDGE] Fallo cargando imagen ({str(source)[:90]}): HTTP {http} / {name}")


def _fetch_remote_payload(source: str, headers: dict) -> tuple[int | None, bytes | None, Exception | None]:
    try:
        response = requests.get(source, timeout=3.5, headers=headers)
        status = int(response.status_code)
        if status >= 400:
            return status, None, None
        return status, response.content[:_THUMB_LIMIT], None
    except Exception as exc:
        return None, None, exc


def _load_resized_jpeg_bytes(
    source: str,
    *,
    max_side: int,
    quality: int,
    remote: bool,
    referer: str = "",
) -> bytes | None:
    if not remote:
        try:
            image = Image.open(source)
            return _jpeg_bytes(image, max_side=max_side, quality=quality)
        except Exception as exc:
            _log_image_failure(source, None, exc)
            return None

    headers = dict(_BROWSER_HEADERS)
    sent_referer = str(referer or "").strip()
    if sent_referer:
        headers["Referer"] = sent_referer
    status, payload, error = _fetch_remote_payload(source, headers)
    if sent_referer and (error is not None or payload is None):
        status, payload, error = _fetch_remote_payload(source, dict(_BROWSER_HEADERS))
    if error is not None or payload is None:
        _log_image_failure(source, status, error)
        return None
    try:
        image = Image.open(io.BytesIO(payload))
        return _jpeg_bytes(image, max_side=max_side, quality=quality)
    except Exception as exc:
        _log_image_failure(source, status, exc)
        return None


def _identity_brief(handoff: dict | None) -> str:
    payload = handoff if isinstance(handoff, dict) else {}
    materials = payload.get("materials") or []
    if isinstance(materials, list):
        material_text = ", ".join(str(item).strip() for item in materials if str(item).strip())
    else:
        material_text = str(materials or "").strip()
    pieces = ""
    attributes = payload.get("key_attributes") if isinstance(payload.get("key_attributes"), dict) else {}
    for key in ("piece_count", "component_count", "numero_piezas", "n_piezas", "set_size"):
        if str(attributes.get(key) or "").strip():
            pieces = str(attributes.get(key)).strip()
            break
    lines = [
        f"Título: {payload.get('suggested_title') or payload.get('item_type') or '—'}",
        f"Materiales: {material_text or '—'}",
        f"Componentes: {pieces or 'no constan'}",
    ]
    return "Identidad y completitud de la pieza peritada:\n" + "\n".join(lines)


def _clip_note(text: str) -> str:
    words = str(text or "").split()
    return " ".join(words[:18]).strip()


def _prepend_note(existing: str, note: str) -> str:
    clean = _clip_note(note)
    if not clean:
        return existing or ""
    if clean.casefold() in (existing or "").casefold():
        return existing or ""
    return f"{clean} {existing}".strip() if existing else clean


def _unverified(comp: MarketComparable, thumbnail: str) -> MarketComparable:
    return comp.model_copy(
        update={
            "thumbnail_url": thumbnail or comp.thumbnail_url or "",
            "visual_verdict": "UNVERIFIED",
        }
    )


def _apply_verdict(comp: MarketComparable, thumbnail: str, item: dict) -> MarketComparable:
    verdict = str(item.get("visual_verdict") or "").strip().upper()
    if verdict not in _VERDICTS:
        verdict = "UNVERIFIED"
    note = _clip_note(str(item.get("visual_audit_note") or ""))
    completeness = bool(item.get("completeness_mismatch"))
    update = {
        "thumbnail_url": thumbnail or "",
        "visual_verdict": verdict,
        "visual_audit_note": note,
        "visual_completeness_mismatch": completeness,
    }
    if verdict == "EXACT_VISUAL":
        update["match_tier"] = "EXACT_MATCH"
    elif verdict == "SIMILAR_VISUAL":
        current_tier = str(comp.match_tier or "").strip().upper()
        if current_tier == "EXACT_MATCH":
            update["match_tier"] = "CLOSE_VARIANT"
    elif verdict == "VISUAL_MISMATCH":
        update["match_tier"] = "INSUFFICIENT_DATA"
        update["what_differs"] = _prepend_note(comp.what_differs, note)
    if completeness:
        update["what_differs"] = _prepend_note(update.get("what_differs", comp.what_differs), note)
    return comp.model_copy(update=update)


def _price_needs_sync(current: str, verified: str) -> bool:
    text = str(current or "").strip()
    if not text or "no visible" in text.casefold():
        return True
    current_eur = parse_price_to_eur(text)
    verified_eur = parse_price_to_eur(verified)
    if verified_eur is None:
        return False
    if current_eur is None:
        return True
    baseline = max(abs(verified_eur), 0.01)
    return abs(current_eur - verified_eur) / baseline > 0.15


def _apply_probe_findings(
    rows: list[MarketComparable],
    thumbs: list[str],
    dead_indices: set[int],
    page_prices: dict[int, str],
) -> tuple[list[MarketComparable], list[str], list[str]]:
    updated: list[MarketComparable] = []
    next_thumbs = list(thumbs)
    notes: list[str] = []
    for index, comp in enumerate(rows):
        if index in dead_indices:
            original_url = comp.url or ""
            if index < len(next_thumbs):
                next_thumbs[index] = ""
            updated.append(
                comp.model_copy(
                    update={
                        "url": "",
                        "thumbnail_url": "",
                        "visual_verdict": "UNVERIFIED",
                        "match_tier": "INSUFFICIENT_DATA",
                        "what_differs": _prepend_note(comp.what_differs, "Enlace original inaccesible o expirado."),
                    }
                )
            )
            notes.append(
                f"[DEAD_LINK] Enlace inaccesible descartado ({comp.title or 'comparable'}): {original_url}"
            )
            continue
        verified = str(page_prices.get(index) or "").strip()
        if verified and _price_needs_sync(comp.price_estimate, verified):
            previous = comp.price_estimate or "—"
            comp = comp.model_copy(update={"price_estimate": verified})
            notes.append(
                f"[PRICE_SYNC] {comp.title or 'Comparable'}: precio ajustado de '{previous}' "
                f"a '{verified}' según metadatos de la ficha."
            )
        updated.append(comp)
    return updated, next_thumbs, notes


def _parse_judge_payload(raw: str) -> list[dict]:
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("results") or data.get("candidates") or []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def run_visual_judge(
    comparables: list[MarketComparable],
    *,
    evidence_image_paths: list[str] | None,
    lens_visual_matches: list[dict] | None,
    observed_urls: dict[str, str] | None,
    handoff: dict | None,
    client,
    model_name: str,
    case_id: str | None = None,
    user_email: str | None = None,
    serper_thumbnails: dict[str, str] | None = None,
) -> tuple[list[MarketComparable], list[str]]:
    """Una pasada visual. Cualquier fallo deja los comparables en UNVERIFIED."""
    rows = list(comparables or [])
    dead_indices: set[int] = set()
    page_prices: dict[int, str] = {}
    try:
        thumbs, counts, dead_indices, page_prices = _resolve_thumbnail_probe(
            rows,
            lens_visual_matches,
            observed_urls,
            serper_thumbnails,
            case_id=case_id,
            user_email=user_email,
        )
    except Exception:
        thumbs = [""] * len(rows)
        counts = {"lens": 0, "serper": 0, "og_image": 0, "serper_images": 0, "none": 0}
        dead_indices = set()
        page_prices = {}
    while len(thumbs) < len(rows):
        thumbs.append("")
    rows, thumbs, probe_notes = _apply_probe_findings(rows, thumbs, dead_indices, page_prices)
    summary = _thumbnail_summary(counts, len(rows))
    _vj_log(summary)
    for line in probe_notes:
        _vj_log(line)

    main_jpegs: list[bytes] = []
    for path in evidence_image_paths or []:
        candidate = str(path or "").strip()
        if not candidate:
            continue
        loaded = _load_resized_jpeg_bytes(
            candidate,
            max_side=512,
            quality=85,
            remote=bool(_http_url(candidate)),
        )
        if not loaded:
            continue
        main_jpegs.append(loaded)
        if len(main_jpegs) >= _MAX_EVIDENCE_PHOTOS:
            break
    prepared: list[tuple[int, bytes]] = []
    if main_jpegs:
        for index, thumb in enumerate(thumbs[:_MAX_CANDIDATES]):
            if not _http_url(thumb):
                continue
            page_url = rows[index].url if index < len(rows) else ""
            referer = _same_site_referer(thumb, page_url)
            jpeg = _load_resized_jpeg_bytes(
                thumb,
                max_side=384,
                quality=80,
                remote=True,
                referer=referer,
            )
            if jpeg:
                prepared.append((index, jpeg))

    if not main_jpegs or not prepared:
        updated = [_unverified(comp, thumbs[index] if index < len(thumbs) else "") for index, comp in enumerate(rows)]
        resolved_count = sum(1 for thumb in thumbs[:_MAX_CANDIDATES] if _http_url(thumb))
        if not main_jpegs:
            reason = "sin foto principal"
        else:
            reason = f"sin miniaturas descargadas (resueltas={resolved_count})"
        final = f"[VISUAL_JUDGE] Sin llamada multimodal ({reason}). Comparables en UNVERIFIED."
        _vj_log(final)
        return updated, [summary, *probe_notes, final]

    by_index = {index: jpeg for index, jpeg in prepared}
    contents: list = [_identity_brief(handoff)]
    for pos, jpeg in enumerate(main_jpegs, start=1):
        contents.append(f"FOTO DEL EXPEDIENTE {pos} DE {len(main_jpegs)}.")
        contents.append(types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"))
    sent: list[int] = []
    for index, jpeg in prepared:
        sent.append(index)
        title = rows[index].title or rows[index].url or f"comparable {index}"
        contents.append(f"CANDIDATO {len(sent) - 1}: {title}")
        contents.append(types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"))
    contents.append(
        "Devuelve SOLO JSON válido, una lista de objetos, sin markdown:\n"
        '[{"index": 0, "visual_verdict": "EXACT_VISUAL|SIMILAR_VISUAL|VISUAL_MISMATCH", '
        '"completeness_mismatch": false, "visual_audit_note": "máximo 18 palabras en español"}]\n'
        "Comprueba (a) si el diseño, modelo o patrón visual coincide con la foto principal "
        "y (b) si hay una asimetría clara de completitud (solo tazas sin platillos, falta tapa, "
        "sin brazalete o sin caja cuando la pieza peritada sí los tiene). "
        "El index es el de CANDIDATO, empezando en 0."
    )
    started = time.perf_counter()
    _vj_log(
        f"[VISUAL_JUDGE] Invocando Gemini ({model_name}) con {len(main_jpegs)} foto(s) del expediente + {len(prepared)} miniaturas..."
    )
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(temperature=0.1),
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
        try:
            log_finops_metric(
                agent_name="TasadorVisual",
                provider="gemini",
                operation_type="visual_judge",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                execution_time_ms=elapsed,
                case_id=case_id,
                user_email=user_email,
                model_name=model_name,
            )
        except Exception:
            pass
        verdicts = _parse_judge_payload(getattr(response, "text", "") or "")
    except Exception as exc:
        updated = [
            _unverified(comp, thumbs[index]) if index in by_index or index < _MAX_CANDIDATES else comp
            for index, comp in enumerate(rows)
        ]
        detail = f"{type(exc).__name__}: {str(exc)[:140]}"
        failure = f"[VISUAL_JUDGE] Fallo de red o del modelo ({detail}). Comparables en UNVERIFIED."
        _vj_log(failure)
        return updated, [summary, *probe_notes, failure]

    mapped: dict[int, dict] = {}
    for item in verdicts:
        try:
            slot = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= slot < len(sent):
            mapped[sent[slot]] = item

    updated: list[MarketComparable] = []
    notes: list[str] = []
    for index, comp in enumerate(rows):
        thumb = thumbs[index] if index < len(thumbs) else ""
        item = mapped.get(index)
        if item is None:
            if index in by_index or thumb or index < _MAX_CANDIDATES:
                updated.append(_unverified(comp, thumb))
            else:
                updated.append(comp)
            continue
        judged = _apply_verdict(comp, thumb, item)
        updated.append(judged)
        notes.append(
            f"[VISUAL_JUDGE] {judged.title or 'Comparable'}: {judged.visual_verdict}"
            + (" · completitud distinta" if judged.visual_completeness_mismatch else "")
            + (f" · {judged.visual_audit_note}" if judged.visual_audit_note else "")
        )
    if not notes:
        notes.append("[VISUAL_JUDGE] Respuesta sin veredictos aplicables. Comparables en UNVERIFIED.")
    for line in notes:
        _vj_log(line)
    return updated, [summary, *probe_notes, *notes]
