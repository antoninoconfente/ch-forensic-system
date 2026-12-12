"""Juez visual multimodal: una sola llamada Gemini por expediente."""

from __future__ import annotations

import io
import json
import os
import re
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from google.genai import types
from PIL import Image

from agents.schemas import MarketComparable
from database.client import log_finops_metric

_MAX_CANDIDATES = 5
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


def _fetch_og_image(page_url: str) -> str:
    try:
        with requests.get(
            page_url,
            timeout=3.5,
            stream=True,
            headers=_BROWSER_HEADERS,
        ) as response:
            if response.status_code >= 400:
                return ""
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(4096):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total >= _HTML_LIMIT:
                    break
        html = b"".join(chunks).decode("utf-8", errors="ignore")
        return _extract_meta_image(html, page_url)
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
            found = _fetch_og_image(page)
            if found:
                thumb, origin = found, "og_image"
        if (
            not thumb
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
    return resolved, counts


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


def _jpeg_bytes(image: Image.Image, *, max_side: int, quality: int) -> bytes:
    frame = image
    if frame.mode != "RGB":
        frame = frame.convert("RGB")
    frame.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _load_resized_jpeg_bytes(source: str, *, max_side: int, quality: int, remote: bool) -> bytes | None:
    try:
        if remote:
            response = requests.get(source, timeout=3.5, headers=_BROWSER_HEADERS)
            if response.status_code >= 400:
                return None
            payload = response.content[:_THUMB_LIMIT]
            image = Image.open(io.BytesIO(payload))
        else:
            image = Image.open(source)
        return _jpeg_bytes(image, max_side=max_side, quality=quality)
    except Exception:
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
    elif verdict == "VISUAL_MISMATCH":
        update["match_tier"] = "INSUFFICIENT_DATA"
        update["what_differs"] = _prepend_note(comp.what_differs, note)
    if completeness:
        update["what_differs"] = _prepend_note(update.get("what_differs", comp.what_differs), note)
    return comp.model_copy(update=update)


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
    try:
        thumbs, counts = resolve_comparable_thumbnails_with_sources(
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
    while len(thumbs) < len(rows):
        thumbs.append("")
    summary = _thumbnail_summary(counts, len(rows))

    evidence = ""
    for path in evidence_image_paths or []:
        if str(path or "").strip():
            evidence = str(path).strip()
            break
    main_jpeg = _load_resized_jpeg_bytes(evidence, max_side=512, quality=85, remote=False) if evidence else None
    prepared: list[tuple[int, bytes]] = []
    if main_jpeg:
        for index, thumb in enumerate(thumbs[:_MAX_CANDIDATES]):
            if not _http_url(thumb):
                continue
            jpeg = _load_resized_jpeg_bytes(thumb, max_side=384, quality=80, remote=True)
            if jpeg:
                prepared.append((index, jpeg))

    if not main_jpeg or not prepared:
        updated = [_unverified(comp, thumbs[index] if index < len(thumbs) else "") for index, comp in enumerate(rows)]
        reason = "sin foto principal" if not main_jpeg else "sin miniaturas descargadas"
        return updated, [summary, f"[VISUAL_JUDGE] Sin llamada multimodal ({reason}). Comparables en UNVERIFIED."]

    by_index = {index: jpeg for index, jpeg in prepared}
    contents: list = [
        _identity_brief(handoff),
        "FOTO PRINCIPAL DEL EXPEDIENTE.",
        types.Part.from_bytes(data=main_jpeg, mime_type="image/jpeg"),
    ]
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
    except Exception:
        updated = [
            _unverified(comp, thumbs[index]) if index in by_index or index < _MAX_CANDIDATES else comp
            for index, comp in enumerate(rows)
        ]
        return updated, [summary, "[VISUAL_JUDGE] Fallo de red o del modelo. Comparables en UNVERIFIED."]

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
    return updated, [summary, *notes]
