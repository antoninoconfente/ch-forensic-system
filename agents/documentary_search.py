"""Buscador documental forense universal: plan dual → embudo abierto → lector → juez."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from google import genai
from google.genai import types

from agents.schemas import DocumentaryReference, ForensicReport
from database.client import log_finops_metric

DEFAULT_DOCUMENTARY_MODEL = "gemini-3.8-flash"
_MAX_CANDIDATES = 8
_MAX_HTML_BYTES = 180_000
_EXCERPT_CHARS = 2400
_QUOTE_MAX = 220
_MAX_LENS_CANDIDATES = 2
_MAX_SERPER_TRACKS = 6


def _resolve_model_name(model_name: str | None) -> str:
    return (
        (model_name or "").strip()
        or (os.getenv("GEMINI_MODEL") or "").strip()
        or DEFAULT_DOCUMENTARY_MODEL
    )

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}
_EXACT_BLOCKED_HOSTS = {
    "etsy.com",
    "catawiki.com",
    "drouot.com",
    "invaluable.com",
    "liveauctioneers.com",
    "1stdibs.com",
    "wallapop.com",
    "todocoleccion.net",
    "milanuncios.com",
    "chairish.com",
    "rubylane.com",
    "worthpoint.com",
    "poshmark.com",
    "mercari.com",
    "instagram.com",
    "facebook.com",
    "tiktok.com",
    "youtube.com",
    "reddit.com",
    "x.com",
    "twitter.com",
}
_WILDCARD_BLOCKED_LABELS = {
    "ebay",
    "barnebys",
    "chrono24",
    "vinted",
    "amazon",
    "mercadolibre",
    "pamono",
    "pinterest",
}
_ROOT_PATH_TOKENS = {
    "",
    "en",
    "fr",
    "es",
    "de",
    "it",
    "en-us",
    "en-gb",
    "fr-fr",
    "es-es",
    "home",
    "index.html",
    "index.php",
}
_PRICE_DROP = {
    "precio",
    "price",
    "sold",
    "eur",
    "usd",
    "gbp",
    "remate",
    "subasta",
    "auction",
    "valor",
    "buy",
    "sale",
    "€",
    "$",
    "£",
}
_STOPWORDS = {
    "the",
    "and",
    "con",
    "para",
    "del",
    "los",
    "las",
    "una",
    "uno",
    "que",
    "por",
    "with",
    "from",
    "de",
    "la",
    "el",
    "a",
    "en",
    "of",
    "for",
    "to",
    "on",
}
_OPEN_EXCLUSIONS = (
    "-site:ebay.com -site:etsy.com -site:catawiki.com "
    "-site:invaluable.com -site:liveauctioneers.com "
    "-site:1stdibs.com -site:pinterest.com"
)
_REF_TYPES = {"official_catalog", "museum_archive", "pattern_catalog", "hallmark_registry"}
_TYPE_PRIORITY = {
    "museum_archive": 0,
    "official_catalog": 1,
    "hallmark_registry": 2,
    "pattern_catalog": 3,
}
_SCOPE_RANK = {"object_proof": 0, "hallmark_proof": 1, "context_reference": 2}
_JUDGE_LIST_KEYS = ("verdicts", "results", "items", "candidates", "evaluations")
_TRACKING_QUERY_EXACT = {
    "srsltid",
    "gclid",
    "fbclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
}
_DRILL_NAV_DROP = frozenset(
    {
        "cart",
        "login",
        "privacy",
        "cookie",
        "contact",
        "account",
        "about",
        "help",
        "support",
        "signin",
        "signup",
        "register",
        "wishlist",
    }
)
_ROLE_LABEL_MAX = 40


def _doc_log(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def _host(url: str) -> str:
    host = (urlsplit(str(url or "")).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _host_is(host: str, canonical: str) -> bool:
    return host == canonical or host.endswith("." + canonical)


def _is_root_documentary_path(path: str) -> bool:
    cleaned = (path or "").strip("/").lower()
    if cleaned in _ROOT_PATH_TOKENS:
        return True
    parts = [part for part in cleaned.split("/") if part]
    return len(parts) == 1 and parts[0] in _ROOT_PATH_TOKENS


def _is_blocked_documentary_url(url: str) -> bool:
    raw = str(url or "").strip()
    host = _host(raw)
    if not host:
        return True
    labels = host.split(".")
    if any(label in _WILDCARD_BLOCKED_LABELS for label in labels):
        return True
    if any(_host_is(host, canonical) for canonical in _EXACT_BLOCKED_HOSTS):
        return True
    parts = urlsplit(raw)
    path = (parts.path or "").lower()
    if _is_root_documentary_path(path):
        return True
    if any(token in path for token in ("/search", "/sch/", "/b/", "/market/")):
        return True
    keys = {key.lower() for key, _value in parse_qsl(parts.query, keep_blank_values=True)}
    if "q" in keys or "s" in keys or "_nkw" in keys:
        return True
    return False


def _sanitize_documentary_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    parts = urlsplit(raw)
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_QUERY_EXACT and not key.lower().startswith("utm_")
    ]
    query = urlencode(kept) if kept else ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _url_key(url: str) -> str:
    parts = urlsplit(_sanitize_documentary_url(str(url or "").strip()))
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), parts.query, ""))


def _forensic_dict(forensic: ForensicReport | dict) -> dict:
    if isinstance(forensic, ForensicReport):
        return forensic.model_dump(mode="json")
    return dict(forensic or {})


_TECH_PATENT_COUNTRY_RE = re.compile(
    r"\b(?:US|CH|GB|DE|FR|EP|WO)\s?-?\d{5,9}[A-Z]?\b",
    re.IGNORECASE,
)
_TECH_PATENT_KEYWORD_RE = re.compile(
    r"\b(?:patent|patente|brevet|calibre|caliber)\b",
    re.IGNORECASE,
)
_TECH_DIGITS_RE = re.compile(r"\b\d{5,9}\b")


def _is_technical_identifier_query(query: str) -> bool:
    """True si la consulta es búsqueda de patente/código técnico (sin -site: Serper)."""
    text = str(query or "").strip()
    if not text:
        return False
    if _TECH_PATENT_COUNTRY_RE.search(text):
        return True
    if _TECH_PATENT_KEYWORD_RE.search(text) and _TECH_DIGITS_RE.search(text):
        return True
    return False


_COUNTRY_PATENT_VERBOSE_RE = re.compile(
    r"\b(US|CH|GB|DE|FR|EP|WO)\s*(?:PAT\.?|PATENT)?\s*(?:No\.?|Nº|#)?\s*(\d{5,9}[A-Z]?)\b",
    re.IGNORECASE,
)
_COUNTRY_PATENT_TIGHT_RE = re.compile(
    r"\b(US|CH|GB|DE|FR|EP|WO)(\d{5,9}[A-Z]?)\b",
    re.IGNORECASE,
)
_PATENT_BARE_NUMBER_RE = re.compile(
    r"\bPAT\.?\s*(?:No\.?|Nº|#)?\s*(\d{5,9})\b",
    re.IGNORECASE,
)


def _technical_identifier_source_text(forensic: dict) -> str:
    chunks: list[str] = []
    for key in ("serial_decoding", "key_attributes"):
        block = forensic.get(key)
        if not isinstance(block, dict):
            continue
        for value in block.values():
            if isinstance(value, str) and value.strip():
                chunks.append(value.strip())
            elif isinstance(value, list):
                chunks.extend(str(item).strip() for item in value if str(item or "").strip())
            elif value is not None and not isinstance(value, (dict, list)):
                chunks.append(str(value).strip())
    return " ".join(chunks)


def _extract_technical_identifiers(forensic: dict) -> list[str]:
    """Patentes/códigos técnicos deduplicados (prefijo país primero, luego numéricos puros)."""
    text = _technical_identifier_source_text(forensic)
    if not text:
        return []
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(token: str) -> None:
        key = token.strip()
        if not key:
            return
        fold = key.casefold()
        if fold in seen:
            return
        seen.add(fold)
        ordered.append(key)

    for match in _COUNTRY_PATENT_VERBOSE_RE.finditer(text):
        _add(f"{match.group(1).upper()}{match.group(2)}")
    for match in _COUNTRY_PATENT_TIGHT_RE.finditer(text):
        _add(f"{match.group(1).upper()}{match.group(2)}")
    for match in _PATENT_BARE_NUMBER_RE.finditer(text):
        number = match.group(1)
        if not any(number in item for item in ordered):
            _add(number)
    return ordered


def _documentary_serper_query(query: str) -> str:
    clean = str(query or "").strip()
    if not clean:
        return clean
    if _is_technical_identifier_query(clean):
        return clean
    return f"{clean} {_OPEN_EXCLUSIONS}".strip()


def _clean_query_text(text: str) -> str:
    words: list[str] = []
    for word in re.findall(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9'\"._:-]{1,}", str(text or "")):
        key = word.casefold().strip("\"'")
        if key in _PRICE_DROP or key in _STOPWORDS:
            continue
        words.append(word.strip("\"'"))
    return " ".join(words).strip()


def _parse_json_payload(raw: str) -> Any:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
        if not match:
            return None
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            return None


def _resolve_client(client: Any | None) -> Any | None:
    if client is not None:
        return client
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        return genai.Client(api_key=api_key)
    except Exception as exc:
        _doc_log(f"[DOC_REF] Cliente Gemini no disponible: {exc}")
        return None


def _gemini_json(
    client: Any,
    *,
    prompt: str,
    temperature: float,
    operation_type: str,
    case_id: str | None,
    user_email: str | None,
    model_name: str | None = None,
) -> Any | None:
    resolved_model = _resolve_model_name(model_name)
    started = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=resolved_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=temperature,
                response_mime_type="application/json",
            ),
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
        try:
            log_finops_metric(
                agent_name="ForenseDocumental",
                provider="gemini",
                operation_type=operation_type,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                execution_time_ms=elapsed,
                case_id=case_id,
                user_email=user_email,
                model_name=resolved_model,
            )
        except Exception:
            pass
        raw_text = getattr(response, "text", "") or ""
        parsed = _parse_json_payload(raw_text)
        if parsed is None:
            _doc_log(f"[DOC_REF] JSON inválido en {operation_type}: {raw_text[:280]!r}")
        return parsed
    except Exception as exc:
        _doc_log(f"[DOC_REF] Gemini ({operation_type}, {resolved_model}) falló: {exc}")
        return None


def _fallback_query_plan(forensic: dict) -> tuple[str, str]:
    title = str(forensic.get("suggested_title") or "").strip()
    title_bits = [token for token in _clean_query_text(title).split() if token][:4]
    object_tokens = (title_bits + ["catalogue", "archive"])[:6]
    object_query = " ".join(object_tokens).strip()
    if not object_query:
        object_query = _clean_query_text(title) or "catalogue archive"

    technical_ids = _extract_technical_identifiers(forensic)
    if technical_ids:
        hallmark_query = f"{technical_ids[0]} patent"
    else:
        hallmark_bits = (title_bits + ["museum", "archive"])[:6]
        hallmark_query = " ".join(hallmark_bits).strip() or f"{title_bits[0]} museum archive".strip()
    return object_query.strip(), hallmark_query.strip()


def _plan_documentary_queries(
    forensic: dict,
    *,
    client: Any | None,
    case_id: str | None,
    user_email: str | None,
    model_name: str | None = None,
) -> tuple[str, str, list[str]]:
    traces: list[str] = []
    existing = [
        _clean_query_text(str(item or ""))
        for item in (forensic.get("documentary_queries") or [])
        if str(item or "").strip()
    ]
    existing = [item for item in existing if item]
    if existing:
        object_query = existing[0]
        hallmark_query = existing[1] if len(existing) > 1 else existing[0]
        traces.append(f"[DOC_REF] Plan dual reutilizado del Forense: A={object_query!r} · B={hallmark_query!r}")
        return object_query, hallmark_query, traces

    resolved = _resolve_client(client)
    if resolved is not None:
        attributes = forensic.get("key_attributes") if isinstance(forensic.get("key_attributes"), dict) else {}
        serial = forensic.get("serial_decoding") if isinstance(forensic.get("serial_decoding"), dict) else {}
        signals = forensic.get("authenticity_signals") or []
        prompt = (
            "Eres un perito documental universal (relojería, porcelana, vidrio, metalistería, "
            "óptica, joyería u objeto singular). Formula exactamente 2 consultas de búsqueda web "
            "quirúrgicas y ABIERTAS (sin operadores site: inventados, sin palabras de precio, "
            "subasta ni marketplace). Devuelve SOLO JSON válido:\n"
            '{"object_query":"...","hallmark_query":"..."}\n'
            "- object_query: ficha oficial del fabricante, archivo del diseñador, museo o catálogo "
            "de colección/referencia en el idioma técnico original de la manufactura o en inglés "
            '(ej. "Iittala" "Ultima Thule" "Tapio Wirkkala" glass design archive OR catalogue).\n'
            "- hallmark_query: si serial_decoding, key_attributes o authenticity_signals contienen "
            "identificadores técnicos literales (número de patente p. ej. US PAT 2354561 o PAT 3810750, "
            "número de calibre, código de modelo/referencia o contraste exacto), formula UNA consulta "
            "corta de 2 a 4 tokens con UN solo código limpio por consulta (PROHIBIDO operador OR en patentes; "
            "no mezcles varias patentes en la misma consulta). Normaliza prefijos de país (US PAT No 2354561 "
            "→ US2354561; patente suiza PAT 3810750 → CH3810750 o 3810750) y orienta a registros de patente "
            "(p. ej. US2354561 lighter patent o CH3810750 patent). "
            "PROHIBIDO añadir términos divulgativos o de compraventa (dating guide, price guide, "
            "identification guide, vintage, value, worth). Si hay punzón, sello, serie o transición "
            "de taller sin patente/código explícito, documenta exactamente esa marca/sello; si NO hay "
            "punzón ni serie visible, formula una segunda vía complementaria de archivo/museo/diseñador "
            "(sin forzar palabras de punzón inexistentes).\n\n"
            f"suggested_title: {forensic.get('suggested_title') or ''}\n"
            f"category_name: {forensic.get('category_name') or ''}\n"
            f"authenticity_signals: {signals}\n"
            f"technical_summary: {forensic.get('technical_summary') or ''}\n"
            f"key_attributes: {attributes}\n"
            f"serial_decoding: {serial}\n"
        )
        payload = _gemini_json(
            resolved,
            prompt=prompt,
            temperature=0.1,
            operation_type="documentary_query_plan",
            case_id=case_id,
            user_email=user_email,
            model_name=model_name,
        )
        if isinstance(payload, dict):
            object_query = _clean_query_text(str(payload.get("object_query") or ""))
            hallmark_query = _clean_query_text(str(payload.get("hallmark_query") or ""))
            if object_query or hallmark_query:
                if not object_query:
                    object_query = hallmark_query
                if not hallmark_query:
                    hallmark_query = object_query
                traces.append(
                    f"[DOC_REF] Plan dual Gemini: A={object_query!r} · B={hallmark_query!r}"
                )
                return object_query, hallmark_query, traces

    object_query, hallmark_query = _fallback_query_plan(forensic)
    traces.append(f"[DOC_REF] Plan dual fallback: A={object_query!r} · B={hallmark_query!r}")
    return object_query, hallmark_query, traces


def _serper_documentary_search(
    query: str,
    *,
    case_id: str | None,
    user_email: str | None,
) -> list[dict]:
    api_key = os.getenv("SERPER_API_KEY")
    if not api_key or not query:
        return []
    started = time.perf_counter()
    try:
        response = requests.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            data=json.dumps({"q": query, "num": 8}),
            timeout=8,
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        try:
            log_finops_metric(
                agent_name="ForenseDocumental",
                provider="serper",
                operation_type="documentary_search",
                credits_used=1,
                execution_time_ms=elapsed,
                case_id=case_id,
                user_email=user_email,
            )
        except Exception:
            pass
        payload = response.json()
        organic = payload.get("organic") or []
        return [item for item in organic if isinstance(item, dict)]
    except Exception as exc:
        _doc_log(f"[DOC_REF] Consulta Serper no disponible: {exc}")
        return []


def _strip_html_to_excerpt(raw_html: str) -> str:
    text = str(raw_html or "")
    text = re.sub(
        r"<(script|style|noscript|svg|nav|header|footer|aside)\b[^>]*>[\s\S]*?</\1>",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:_EXCERPT_CHARS]


def _fetch_documentary_page(url: str) -> tuple[str, str, str]:
    try:
        with requests.get(
            url,
            timeout=4.5,
            stream=True,
            headers=_BROWSER_HEADERS,
        ) as response:
            status = int(response.status_code)
            if status in {403, 429}:
                return "blocked_snippet_only", "", ""
            if status in {404, 410, 451} or 500 <= status < 600:
                return "dead", "", ""
            if not (200 <= status < 400):
                return "dead", "", ""
            content_type = str(response.headers.get("Content-Type") or "").lower()
            path = (urlsplit(url).path or "").lower()
            if "application/pdf" in content_type or path.endswith(".pdf"):
                return "pdf_snippet_only", "", ""
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(8192):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total >= _MAX_HTML_BYTES:
                    break
            raw = b"".join(chunks)
            encoding = response.encoding or "utf-8"
            try:
                decoded = raw.decode(encoding, errors="replace")
            except LookupError:
                decoded = raw.decode("utf-8", errors="replace")
            excerpt = _strip_html_to_excerpt(decoded)
            if not excerpt:
                return "dead", "", ""
            return "ok", excerpt, decoded
    except requests.exceptions.Timeout:
        return "blocked_snippet_only", "", ""
    except requests.exceptions.ConnectionError:
        return "dead", "", ""
    except Exception:
        return "dead", "", ""


def _fetch_documentary_excerpt(url: str) -> tuple[str, str]:
    status, excerpt, _raw = _fetch_documentary_page(url)
    return status, excerpt


def _candidate_shell(
    *,
    url: str,
    title: str,
    snippet: str,
    source_name: str,
    origin: str,
    level: int,
) -> dict | None:
    clean_url = _sanitize_documentary_url(str(url or "").strip())
    if not clean_url.startswith(("http://", "https://")):
        return None
    if _is_blocked_documentary_url(clean_url):
        return None
    host = _host(clean_url)
    return {
        "url": clean_url,
        "title": (title or host).strip(),
        "snippet": str(snippet or "").strip(),
        "source_name": (source_name or host).strip(),
        "origin": origin,
        "level": level,
        "host": host,
        "key": _url_key(clean_url),
        "fetch_status": "",
        "excerpt": "",
    }


def _pick_diverse(
    rows: list[dict],
    limit: int,
    *,
    seen_keys: set[str],
    seen_hosts: set[str],
    max_per_host: int = 1,
) -> list[dict]:
    host_counts: dict[str, int] = {host: max_per_host for host in seen_hosts}
    picked: list[dict] = []
    for item in rows:
        if len(picked) >= limit:
            break
        if item["key"] in seen_keys:
            continue
        host = item["host"]
        if host_counts.get(host, 0) >= max_per_host:
            continue
        picked.append(item)
        seen_keys.add(item["key"])
        seen_hosts.add(host)
        host_counts[host] = host_counts.get(host, 0) + 1
    return picked


def _collect_candidates(
    forensic: dict,
    *,
    lens_visual_matches: list[dict] | None,
    object_query: str,
    hallmark_query: str,
    case_id: str | None,
    user_email: str | None,
) -> tuple[list[dict], list[str], int]:
    """Lens nunca bloquea Serper: Pista A/B siempre se ejecutan en abierto."""
    del forensic  # universal funnel; no discipline routing
    traces: list[str] = []
    serper_calls = 0

    lens_rows: list[dict] = []
    lens_keys: set[str] = set()
    for match in lens_visual_matches or []:
        if not isinstance(match, dict):
            continue
        row = _candidate_shell(
            url=str(match.get("url") or "").strip(),
            title=str(match.get("title") or "").strip(),
            snippet=str(match.get("snippet") or "").strip(),
            source_name=str(match.get("source") or "").strip(),
            origin="lens",
            level=0,
        )
        if not row or row["key"] in lens_keys:
            continue
        lens_keys.add(row["key"])
        lens_rows.append(row)

    serper_by_key: dict[str, dict] = {}

    def _add_serper(row: dict | None) -> None:
        if not row:
            return
        previous = serper_by_key.get(row["key"])
        if previous is None:
            serper_by_key[row["key"]] = row
            return
        if row["level"] < previous["level"]:
            serper_by_key[row["key"]] = row
            return
        if row["level"] == previous["level"]:
            prev_rank = int(previous.get("rank", 999))
            prev_track = int(previous.get("track_idx", 999))
            new_rank = int(row.get("rank", 999))
            new_track = int(row.get("track_idx", 999))
            if (new_rank, new_track) < (prev_rank, prev_track):
                serper_by_key[row["key"]] = row

    tracks: list[tuple[str, str]] = []
    if object_query:
        tracks.append(("A", object_query))
    if (
        hallmark_query
        and hallmark_query.casefold() != (object_query or "").casefold()
    ):
        tracks.append(("B", hallmark_query))

    for track_idx, (label, query) in enumerate(tracks[:2]):
        open_query = _documentary_serper_query(query)
        organic = _serper_documentary_search(
            open_query, case_id=case_id, user_email=user_email
        )
        serper_calls += 1
        traces.append(f"[DOC_REF] Pista {label}: {open_query} -> {len(organic)} resultados")
        _doc_log(f"[DOC_REF] Pista {label}: {open_query} -> {len(organic)} resultados")
        for rank, item in enumerate(organic):
            shell = _candidate_shell(
                url=str(item.get("link") or "").strip(),
                title=str(item.get("title") or "").strip(),
                snippet=str(item.get("snippet") or "").strip(),
                source_name=_host(str(item.get("link") or "")),
                origin="serper_doc",
                level=1,
            )
            if shell is None:
                continue
            shell["rank"] = rank
            shell["track_idx"] = track_idx
            _add_serper(shell)

    serper_rows = sorted(
        serper_by_key.values(),
        key=lambda item: (
            item["level"],
            int(item.get("rank", 999)),
            int(item.get("track_idx", 999)),
        ),
    )
    seen_keys: set[str] = set()
    seen_hosts: set[str] = set()
    picked = _pick_diverse(
        serper_rows,
        min(_MAX_SERPER_TRACKS, _MAX_CANDIDATES),
        seen_keys=seen_keys,
        seen_hosts=seen_hosts,
        max_per_host=1,
    )
    remaining = _MAX_CANDIDATES - len(picked)
    if remaining > 0 and lens_rows:
        picked.extend(
            _pick_diverse(
                lens_rows,
                min(_MAX_LENS_CANDIDATES, remaining),
                seen_keys=seen_keys,
                seen_hosts=seen_hosts,
                max_per_host=1,
            )
        )
    return picked[:_MAX_CANDIDATES], traces, serper_calls


def _enrich_with_excerpts(candidates: list[dict]) -> list[dict]:
    live: list[dict] = []
    for row in candidates:
        status, excerpt, raw_html = _fetch_documentary_page(row["url"])
        row = dict(row)
        row["fetch_status"] = status
        row["excerpt"] = excerpt
        row["raw_html"] = raw_html if status == "ok" else ""
        if status == "dead":
            _doc_log(f"[DOC_REF] Candidato muerto descartado: {row['url']}")
            continue
        if status == "blocked_snippet_only" and not str(row.get("snippet") or "").strip():
            _doc_log(f"[DOC_REF] Timeout/bloqueo sin snippet descartado: {row['url']}")
            continue
        live.append(row)
        _doc_log(f"[DOC_REF] Candidato vivo ({status}): {row['url']}")
    return live


def _forensic_brief(forensic: dict) -> str:
    attributes = forensic.get("key_attributes") if isinstance(forensic.get("key_attributes"), dict) else {}
    serial = forensic.get("serial_decoding") if isinstance(forensic.get("serial_decoding"), dict) else {}
    signals = forensic.get("authenticity_signals") or []
    return (
        f"suggested_title: {forensic.get('suggested_title') or ''}\n"
        f"category_name: {forensic.get('category_name') or ''}\n"
        f"taxonomy_key: {forensic.get('taxonomy_key') or ''}\n"
        f"authenticity_signals: {signals}\n"
        f"technical_summary: {forensic.get('technical_summary') or ''}\n"
        f"key_attributes: {attributes}\n"
        f"serial_decoding: {serial}\n"
    )


def _unwrap_judge_payload(payload: Any) -> list | None:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in _JUDGE_LIST_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            return value
    for value in payload.values():
        if isinstance(value, list):
            return value
    return None


def _clamp_tier(value: object, *, default: int = 0) -> int:
    try:
        tier = int(value)
    except (TypeError, ValueError):
        tier = default
    return max(0, min(3, tier))


def _drill_piece_terms(forensic: dict, object_query: str) -> list[str]:
    terms: list[str] = []
    for raw in (
        forensic.get("suggested_title"),
        forensic.get("category_name"),
        forensic.get("item_type"),
        object_query,
    ):
        text = str(raw or "").strip().casefold()
        if not text:
            continue
        for token in re.split(r"[^\w\u00c0-\u024f]+", text):
            token = token.strip()
            if len(token) < 3 or token in {"the", "and", "for", "with"}:
                continue
            if token not in terms:
                terms.append(token)
    return terms[:12]


def _extract_internal_drilldown_candidates(
    parent: dict,
    forensic: dict,
    *,
    object_query: str,
    seen_keys: set[str],
) -> list[dict]:
    html_body = str(parent.get("raw_html") or "")
    if not html_body:
        return []
    terms = _drill_piece_terms(forensic, object_query)
    if not terms:
        return []
    parent_url = parent["url"]
    parent_host = parent["host"]
    scored: list[tuple[int, dict]] = []
    for match in re.finditer(
        r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>',
        html_body,
        flags=re.IGNORECASE,
    ):
        href = str(match.group(1) or "").strip()
        anchor = re.sub(r"<[^>]+>", " ", match.group(2) or "")
        anchor = re.sub(r"\s+", " ", html_lib.unescape(anchor)).strip().casefold()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        resolved = _sanitize_documentary_url(urljoin(parent_url, href))
        if not resolved.startswith(("http://", "https://")):
            continue
        if _host(resolved) != parent_host:
            continue
        if _is_blocked_documentary_url(resolved):
            continue
        key = _url_key(resolved)
        if key in seen_keys:
            continue
        path_text = (urlsplit(resolved).path or "").casefold()
        blob = f"{path_text} {anchor}"
        if any(token in blob for token in _DRILL_NAV_DROP):
            continue
        hits = sum(1 for term in terms if term in blob)
        if hits <= 0:
            continue
        shell = _candidate_shell(
            url=resolved,
            title=anchor[:120] or parent.get("title") or parent_host,
            snippet="",
            source_name=parent.get("source_name") or parent_host,
            origin=parent.get("origin") or "serper_doc",
            level=int(parent.get("level") or 1) + 1,
        )
        if shell is None:
            continue
        shell["parent_key"] = parent["key"]
        scored.append((hits, shell))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["url"]))
    picked: list[dict] = []
    used_keys: set[str] = set()
    for _score, row in scored:
        if row["key"] in used_keys:
            continue
        picked.append(row)
        used_keys.add(row["key"])
        if len(picked) >= 3:
            break
    return picked


def _rank_and_select_approved(approved: list[dict], max_refs: int) -> list[dict]:
    if not approved:
        return []
    drop_parents: set[str] = set()
    for item in approved:
        if int(item.get("evidence_tier") or 0) == 3 and item.get("parent_key"):
            drop_parents.add(str(item["parent_key"]))
    pool = [row for row in approved if row["key"] not in drop_parents]
    ordered = sorted(
        pool,
        key=lambda item: (
            -_clamp_tier(item.get("evidence_tier"), default=0),
            _TYPE_PRIORITY.get(str(item.get("reference_type") or ""), 9),
            _SCOPE_RANK.get(str(item.get("evidence_scope") or ""), 9),
            item.get("url") or "",
        ),
    )
    tier2plus = [row for row in ordered if _clamp_tier(row.get("evidence_tier")) >= 2]
    tier1 = [row for row in ordered if _clamp_tier(row.get("evidence_tier")) == 1]

    picked: list[dict] = []
    seen_keys: set[str] = set()
    seen_hosts: set[str] = set()

    def _take(rows: list[dict], *, allow_repeat_host: bool) -> None:
        for row in rows:
            if len(picked) >= max_refs:
                return
            if row["key"] in seen_keys:
                continue
            if row["host"] in seen_hosts and not allow_repeat_host:
                continue
            picked.append(row)
            seen_keys.add(row["key"])
            seen_hosts.add(row["host"])

    if len(tier2plus) >= max_refs:
        for allow_repeat in (False, True):
            _take(tier2plus, allow_repeat_host=allow_repeat)
            if len(picked) >= max_refs:
                break
        return picked[:max_refs]

    if tier2plus:
        for allow_repeat in (False, True):
            _take(tier2plus, allow_repeat_host=allow_repeat)
            if len(picked) >= max_refs:
                break
        return picked[:max_refs]

    if tier1:
        return tier1[:1]
    return []


def _documentary_models_from_rows(rows: list[dict]) -> list[DocumentaryReference]:
    models: list[DocumentaryReference] = []
    for row in rows:
        models.append(
            DocumentaryReference.model_validate(
                {
                    "url": row["url"],
                    "title": row["title"],
                    "source_name": row["source_name"],
                    "reference_type": row["reference_type"],
                    "origin": row["origin"],
                    "verification_note": row["verification_note"],
                    "evidence_quote": row["evidence_quote"],
                    "evidence_scope": row["evidence_scope"],
                    "verified_by_judge": True,
                    "evidence_tier": _clamp_tier(row.get("evidence_tier")),
                    "role_label": str(row.get("role_label") or "").strip()[:_ROLE_LABEL_MAX],
                }
            )
        )
    return models


def _normalize_judge_row(item: dict, row: dict) -> dict | None:
    verdict = str(item.get("verdict") or "").strip().upper()
    reason = str(item.get("reason") or "").strip()
    quote = str(item.get("evidence_quote") or "").strip()[:_QUOTE_MAX]
    ref_type = str(item.get("reference_type") or "").strip()
    role_label = str(item.get("role_label") or "").strip()[:_ROLE_LABEL_MAX]
    raw_tier = item.get("evidence_tier")
    tier_missing = raw_tier is None
    tier = 0
    if raw_tier is not None:
        try:
            tier = int(raw_tier)
            if tier <= 0:
                return None
        except (TypeError, ValueError):
            tier_missing = True
            tier = 0

    if verdict == "REJECT":
        return None
    if not quote:
        return None

    if verdict == "CONTEXT_REF":
        tier = 1
        scope = "context_reference"
        if ref_type not in _REF_TYPES:
            ref_type = "museum_archive"
    elif verdict in {"OBJECT_PROOF", "HALLMARK_PROOF"}:
        scope = "object_proof" if verdict == "OBJECT_PROOF" else "hallmark_proof"
        if tier_missing:
            tier = 2
        elif tier not in {1, 2, 3}:
            tier = 2
        if ref_type not in _REF_TYPES:
            ref_type = "hallmark_registry" if scope == "hallmark_proof" else "official_catalog"
    else:
        return None

    if tier <= 0:
        return None

    note = reason or (
        "Prueba de objeto/catálogo verificada por el Juez Documental."
        if scope == "object_proof"
        else (
            "Prueba de punzón/marca verificada por el Juez Documental."
            if scope == "hallmark_proof"
            else "Contexto documental verificable citado por el Juez Documental."
        )
    )
    approved = {
        "url": row["url"],
        "title": row["title"],
        "source_name": row["source_name"],
        "reference_type": ref_type,
        "origin": row["origin"],
        "verification_note": note,
        "evidence_quote": quote,
        "evidence_scope": scope,
        "verified_by_judge": True,
        "evidence_tier": tier,
        "role_label": role_label,
        "host": row["host"],
        "key": row["key"],
    }
    if row.get("parent_key"):
        approved["parent_key"] = row["parent_key"]
    return approved


def _judge_documentary_candidates(
    forensic: dict,
    candidates: list[dict],
    *,
    client: Any | None,
    case_id: str | None,
    user_email: str | None,
    model_name: str | None = None,
) -> tuple[list[dict], list[str]]:
    traces: list[str] = []
    if not candidates:
        return [], traces

    resolved = _resolve_client(client)
    if resolved is None:
        traces.append("[DOC_REF] Juez Documental omitido: sin cliente Gemini (abstención segura).")
        return [], traces

    candidate_blocks: list[str] = []
    for index, row in enumerate(candidates):
        body = row.get("excerpt") or row.get("snippet") or ""
        candidate_blocks.append(
            f"CANDIDATO {index}:\n"
            f"url: {row['url']}\n"
            f"title: {row['title']}\n"
            f"source: {row['source_name']}\n"
            f"fetch_status: {row['fetch_status']}\n"
            f"snippet: {row.get('snippet') or ''}\n"
            f"contenido:\n{body}\n"
        )
    prompt = (
        "Eres el Juez Documental de Evidencia de un laboratorio forense de antigüedades. "
        "Lee el expediente y el contenido real de cada candidato. "
        "Devuelve DIRECTAMENTE un array JSON `[...]` sin texto adicional, uno por candidato:\n"
        '[{"index":0,"evidence_tier":3,'
        '"verdict":"OBJECT_PROOF|HALLMARK_PROOF|CONTEXT_REF|REJECT",'
        '"reference_type":"official_catalog|museum_archive|pattern_catalog|hallmark_registry",'
        '"role_label":"FICHA DE MUSEO",'
        '"evidence_quote":"cita literal breve <=220 chars del contenido/snippet",'
        '"reason":"en 1 frase clara en español: qué aporta la fuente y cuál es su alcance"}]\n'
        "JERARQUÍA EPISTÉMICA (evidence_tier):\n"
        "- Tier 3 (prueba primaria dedicada): ficha individual de objeto en museo, ficha exacta de "
        "producto/SKU/referencia en web oficial del fabricante (aunque haya botón de compra), o ficha "
        "dedicada al punzón/sello/calibre exacto. verdict=OBJECT_PROOF o HALLMARK_PROOF.\n"
        "- Tier 2 (colección o serie oficial): página oficial de la serie/colección completa del "
        "fabricante o archivo de serie del diseñador. verdict=OBJECT_PROOF.\n"
        "- Tier 1 (contexto documental sustantivo): la fuente debe aportar documentación "
        "sustantiva sobre el modelo, serie, mecanismo, patente o hito técnico concreto de la pieza "
        "peritada (exposición museística que cite el modelo/pieza, o monografía/artículo de archivo "
        "sobre esa serie/mecanismo concreto). Si la página no trata específicamente el modelo, "
        "mecanismo o periodo de la pieza, NO es Tier 1. verdict=CONTEXT_REF; prohibido Tier 2 o 3.\n"
        "- Tier 0 (REJECT): portadas/homepages, tiendas de terceros, subastas/marketplaces, "
        "biografías generales sin modelo concreto, u otro modelo/serie distinto; también "
        "páginas-listado, guías generales o enciclopedias multimodelo que agrupan decenas de "
        "modelos/series de una marca donde la pieza peritada solo aparece como mención de una línea "
        "o pie de foto sin ficha ni desarrollo técnico propio (esto NO excluye registros técnicos "
        "especializados de punzones/sellos que documenten el punzón concreto de la pieza: "
        "HALLMARK_PROOF); rechaza páginas de historia general de la marca, cronologías "
        "institucionales, páginas heritage o about del fabricante que solo narran orígenes generales "
        "o citan otros modelos/décadas ajenos a la pieza peritada (p. ej. historia que cita un modelo "
        "de 1924 para un objeto de los años 50–60 sin documentar este último). Ante la duda entre "
        "un texto histórico genérico de marca y abstenerse, emite REJECT (búsqueda negativa honesta).\n"
        "- role_label: MAYÚSCULAS breve y honesto en español (máx. 40 caracteres), p. ej. "
        "FICHA DE MUSEO, FICHA OFICIAL DE PRODUCTO, CATÁLOGO OFICIAL DE COLECCIÓN, "
        "REGISTRO DE PUNZÓN / MARCA, EXPOSICIÓN MUSEÍSTICA, MONOGRAFÍA DE ARCHIVO.\n"
        "- evidence_quote debe ser cita verificable del texto entregado; NUNCA inventada.\n\n"
        f"EXPEDIENTE:\n{_forensic_brief(forensic)}\n"
        + "\n".join(candidate_blocks)
    )
    payload = _gemini_json(
        resolved,
        prompt=prompt,
        temperature=0.0,
        operation_type="documentary_judge",
        case_id=case_id,
        user_email=user_email,
        model_name=model_name,
    )
    verdicts = _unwrap_judge_payload(payload)
    if not verdicts:
        detail = f"{type(payload).__name__}: {str(payload)[:240]!r}"
        line = f"[DOC_REF] Juez Documental devolvió formato inesperado ({detail})"
        _doc_log(line)
        traces.append("[DOC_REF] Juez Documental sin veredictos válidos (abstención segura).")
        return [], traces

    approved: list[dict] = []
    for item in verdicts:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index < 0 or index >= len(candidates):
            continue
        row = candidates[index]
        verdict = str(item.get("verdict") or "").strip().upper()
        reason = str(item.get("reason") or "").strip()
        normalized = _normalize_judge_row(item, row)
        if normalized is None:
            if verdict == "REJECT" or _clamp_tier(item.get("evidence_tier"), default=0) <= 0:
                line = f"[DOC_REF] REJECT {row['url']}: {reason or 'sin motivo'}"
            else:
                line = f"[DOC_REF] Sin evidence_quote o veredicto inválido → REJECT {row['url']}"
            traces.append(line)
            _doc_log(line)
            continue
        approved.append(normalized)
        line = (
            f"[DOC_REF] {verdict} tier={normalized['evidence_tier']} "
            f"{row['url']}: {normalized['evidence_quote']}"
        )
        traces.append(line)
        _doc_log(line)
    return approved, traces


def _plan_rescue_query(
    forensic: dict,
    *,
    prior_queries: list[str],
    rejected_summary: list[str],
    client: Any | None,
    case_id: str | None,
    user_email: str | None,
    model_name: str | None,
) -> str | None:
    resolved = _resolve_client(client)
    if resolved is None:
        return None
    prior_block = "\n".join(f"- {q}" for q in prior_queries if q) or "(ninguna)"
    reject_block = "\n".join(f"- {line}" for line in rejected_summary[:6] if line) or "(sin detalle)"
    prompt = (
        "Las consultas documentales previas no hallaron ficha dedicada (Tier 3) ni colección "
        "oficial (Tier 2); a menudo por serie descatalogada o idioma incorrecto.\n"
        f"CONSULTAS PREVIAS:\n{prior_block}\n"
        f"MOTIVOS DE RECHAZO / FRACASO:\n{reject_block}\n"
        f"EXPEDIENTE:\n{_forensic_brief(forensic)}\n"
        "Si el expediente (serial_decoding/key_attributes) tiene patentes, referencias o códigos que "
        "no se buscaron de forma literal y limpia en las consultas previas, prioriza UNA consulta "
        "corta con UN solo identificador (sin operador OR): código normalizado + patent/patente "
        "(2–4 tokens, p. ej. US2354561 patent). Si una consulta previa con nombre de marca dio 0 resultados, "
        "repite solo el código de patente sin forzar el nombre comercial (US2354561 patent o CH3810750 patent), "
        "porque muchas patentes históricas figuran a nombre del inventor o taller fabricante. "
        "(PROHIBIDO dating guide, price guide, identification guide, vintage, value, worth). "
        "En caso contrario, formula UNA sola consulta quirúrgica en el idioma original de la "
        "manufactura o país del diseñador (o combinando diseñador/fábrica + tipología nativa + "
        "archivo/museo/catálogo histórico), sin palabras de precio ni subasta y sin repetir "
        "consultas previas.\n"
        'Devuelve SOLO JSON {"rescue_query":"..."}'
    )
    payload = _gemini_json(
        resolved,
        prompt=prompt,
        temperature=0.15,
        operation_type="documentary_rescue_plan",
        case_id=case_id,
        user_email=user_email,
        model_name=model_name,
    )
    if not isinstance(payload, dict):
        return None
    query = str(payload.get("rescue_query") or "").strip()
    return query or None


def _best_tier2_parent(approved: list[dict]) -> dict | None:
    parents = [
        row
        for row in approved
        if _clamp_tier(row.get("evidence_tier")) == 2
        and str(row.get("reference_type") or "") in {"official_catalog", "pattern_catalog"}
    ]
    if not parents:
        return None
    parents.sort(
        key=lambda item: (
            -_clamp_tier(item.get("evidence_tier")),
            _TYPE_PRIORITY.get(str(item.get("reference_type") or ""), 9),
            item.get("url") or "",
        )
    )
    return parents[0]


_GAP_BRAND_KEY_HINTS = (
    "marca",
    "brand",
    "fabricante",
    "maker",
    "manufacturer",
    "firma",
    "casa",
    "autor",
)
_GAP_USELESS_BRAND = frozenset(
    {"", "-", "—", "n/a", "na", "no determinado", "desconocido", "sin marca"}
)


def _brand_value_usable(raw: object) -> str:
    text = str(raw or "").strip()
    if text.casefold() in _GAP_USELESS_BRAND:
        return ""
    return text


def _extract_gap_identity(forensic: dict) -> tuple[str, str, str]:
    sample_title = str(forensic.get("suggested_title") or "").strip()
    category = str(
        forensic.get("category_name") or forensic.get("taxonomy_key") or "General"
    ).strip()
    brand = ""
    attrs = forensic.get("key_attributes")
    if isinstance(attrs, dict):
        for key, value in attrs.items():
            key_fold = str(key or "").casefold()
            if not any(hint in key_fold for hint in _GAP_BRAND_KEY_HINTS):
                continue
            picked = _brand_value_usable(value)
            if picked:
                brand = picked
                break
    elif isinstance(attrs, list):
        for item in attrs:
            if isinstance(item, dict):
                for key, value in item.items():
                    key_fold = str(key or "").casefold()
                    if not any(hint in key_fold for hint in _GAP_BRAND_KEY_HINTS):
                        continue
                    picked = _brand_value_usable(value)
                    if picked:
                        brand = picked
                        break
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                key_fold = str(item[0] or "").casefold()
                if any(hint in key_fold for hint in _GAP_BRAND_KEY_HINTS):
                    picked = _brand_value_usable(item[1])
                    if picked:
                        brand = picked
                        break
            if brand:
                break
    if not brand:
        brand = "Sin marca identificada"
    return brand, category, sample_title


def resolve_documentary_references(
    forensic_report: ForensicReport | dict,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
    max_refs: int = 2,
    client: Any | None = None,
    model_name: str | None = None,
) -> tuple[list[DocumentaryReference], list[str], str]:
    """Plan dual → embudo abierto universal → lector HTML → juez de evidencia."""
    forensic = _forensic_dict(forensic_report)
    traces: list[str] = []

    object_query, hallmark_query, plan_traces = _plan_documentary_queries(
        forensic,
        client=client,
        case_id=case_id,
        user_email=user_email,
        model_name=model_name,
    )
    traces.extend(plan_traces)

    candidates, search_traces, serper_calls = _collect_candidates(
        forensic,
        lens_visual_matches=lens_visual_matches,
        object_query=object_query,
        hallmark_query=hallmark_query,
        case_id=case_id,
        user_email=user_email,
    )
    traces.extend(search_traces)

    live = _enrich_with_excerpts(candidates)
    audited = len(live)
    seen_keys: set[str] = {row["key"] for row in live}

    approved_r1, judge_traces = _judge_documentary_candidates(
        forensic,
        live,
        client=client,
        case_id=case_id,
        user_email=user_email,
        model_name=model_name,
    )
    traces.extend(judge_traces)

    tier3_r1 = sum(1 for row in approved_r1 if _clamp_tier(row.get("evidence_tier")) == 3)
    approved_all = list(approved_r1)
    rejected_lines = [line for line in judge_traces if "REJECT" in line]

    if tier3_r1 < max_refs:
        parent = _best_tier2_parent(approved_r1)
        if parent is not None:
            parent_live = next((row for row in live if row["key"] == parent["key"]), None)
            drill_parent = dict(parent)
            if parent_live is not None:
                drill_parent["raw_html"] = parent_live.get("raw_html") or ""
                drill_parent["level"] = parent_live.get("level", drill_parent.get("level", 1))
                drill_parent["origin"] = parent_live.get("origin", drill_parent.get("origin"))
            child_candidates = _extract_internal_drilldown_candidates(
                drill_parent,
                forensic,
                object_query=object_query,
                seen_keys=seen_keys,
            )
            if not child_candidates:
                drill_terms = " ".join(_drill_piece_terms(forensic, object_query)[:5])
                site_query = f"site:{drill_parent['host']} {drill_terms} {_OPEN_EXCLUSIONS}".strip()
                serper_rows = _serper_documentary_search(
                    site_query,
                    case_id=case_id,
                    user_email=user_email,
                )
                serper_calls += 1
                for hit in serper_rows[:6]:
                    shell = _candidate_shell(
                        url=str(hit.get("link") or ""),
                        title=str(hit.get("title") or ""),
                        snippet=str(hit.get("snippet") or ""),
                        source_name=drill_parent.get("source_name") or drill_parent["host"],
                        origin="serper_doc",
                        level=int(drill_parent.get("level") or 1) + 1,
                    )
                    if shell is None or shell["key"] in seen_keys:
                        continue
                    if _host(shell["url"]) != drill_parent["host"]:
                        continue
                    shell["parent_key"] = drill_parent["key"]
                    child_candidates.append(shell)
                    if len(child_candidates) >= 3:
                        break
            _doc_log(
                f"[DOC_REF] Drill-down sobre {drill_parent['url']}: {len(child_candidates)} candidato(s) hijo(s)"
            )
            if child_candidates:
                for row in child_candidates:
                    seen_keys.add(row["key"])
                child_live = _enrich_with_excerpts(child_candidates)
                audited += len(child_live)
                approved_drill, drill_traces = _judge_documentary_candidates(
                    forensic,
                    child_live,
                    client=client,
                    case_id=case_id,
                    user_email=user_email,
                    model_name=model_name,
                )
                traces.extend(drill_traces)
                rejected_lines.extend(line for line in drill_traces if "REJECT" in line)
                approved_all.extend(approved_drill)

    best_tier = max((_clamp_tier(row.get("evidence_tier")) for row in approved_all), default=0)
    if best_tier < 2:
        prior = [q for q in (object_query, hallmark_query) if q]
        rescue_query = _plan_rescue_query(
            forensic,
            prior_queries=prior,
            rejected_summary=rejected_lines,
            client=client,
            case_id=case_id,
            user_email=user_email,
            model_name=model_name,
        )
        if not rescue_query:
            prior_blob = " ".join(prior).casefold()
            for ident in _extract_technical_identifiers(forensic):
                if ident.casefold() in prior_blob:
                    continue
                if any(ident.casefold() in str(q or "").casefold() for q in prior):
                    continue
                rescue_query = f"{ident} patent"
                traces.append(
                    f"[DOC_REF] Rescate determinista (plan Gemini omitido): {rescue_query!r}"
                )
                break
        if rescue_query:
            rescue_search = _documentary_serper_query(rescue_query)
            rescue_hits = _serper_documentary_search(
                rescue_search,
                case_id=case_id,
                user_email=user_email,
            )
            serper_calls += 1
            rescue_candidates: list[dict] = []
            for hit in rescue_hits:
                shell = _candidate_shell(
                    url=str(hit.get("link") or ""),
                    title=str(hit.get("title") or ""),
                    snippet=str(hit.get("snippet") or ""),
                    source_name=str(hit.get("source") or _host(str(hit.get("link") or ""))),
                    origin="serper_doc",
                    level=1,
                )
                if shell is None or shell["key"] in seen_keys:
                    continue
                rescue_candidates.append(shell)
                seen_keys.add(shell["key"])
                if len(rescue_candidates) >= 4:
                    break
            _doc_log(
                f"[DOC_REF] Ronda de rescate: {rescue_query} -> {len(rescue_candidates)} candidato(s) nuevo(s)"
            )
            if rescue_candidates:
                rescue_live = _enrich_with_excerpts(rescue_candidates)
                audited += len(rescue_live)
                approved_rescue, rescue_traces = _judge_documentary_candidates(
                    forensic,
                    rescue_live,
                    client=client,
                    case_id=case_id,
                    user_email=user_email,
                    model_name=model_name,
                )
                traces.extend(rescue_traces)
                approved_all.extend(approved_rescue)

    picked = _rank_and_select_approved(approved_all, max_refs)
    refs = _documentary_models_from_rows(picked)

    if refs:
        scopes = ", ".join(sorted({ref.evidence_scope for ref in refs}))
        search_summary = (
            f"Búsqueda documental positiva: {len(refs)} prueba(s) verificada(s) "
            f"({scopes}) tras {serper_calls} consulta(s) Serper y {audited} página(s) auditada(s)."
        )
    else:
        search_summary = (
            f"Búsqueda documental negativa: {serper_calls} consulta(s) Serper y "
            f"{audited} página(s) auditada(s) sin hallar ficha pública indexada "
            "que acredite el objeto o el punzón con prueba literal."
        )
        gap_brand, gap_category, gap_title = _extract_gap_identity(forensic)
        try:
            from database.client import record_documentary_gap

            gap_row = record_documentary_gap(
                gap_brand,
                gap_category,
                case_id=case_id,
                sample_title=gap_title,
            )
            if gap_row:
                traces.append(
                    f"[DOC_REF] Laguna registrada en radar: {gap_brand} · {gap_category} "
                    f"(impacto={gap_row['hit_count']})"
                )
        except Exception as exc:
            _doc_log(f"[DOC_REF] Registro de laguna omitido (DB): {exc}")
        traces.append(f"[DOC_REF] {search_summary}")
    for line in traces:
        if line.startswith("[DOC_REF]"):
            _doc_log(line)
    return refs, traces, search_summary


_DOC_REF_PRUNE_V31_TRACE = (
    "[DOC_REF] Poda v3.1: descartada referencia Tier 1 de relleno al existir prueba primaria (Tier >= 2)."
)


def _stored_ref_tier(item: object) -> int:
    if isinstance(item, DocumentaryReference):
        return _clamp_tier(item.evidence_tier)
    if isinstance(item, dict):
        return _clamp_tier(item.get("evidence_tier"))
    return 0


def _prune_v31_tier1_padding(dump: dict) -> bool:
    refs = dump.get("documentary_references") or []
    if not isinstance(refs, list) or not refs:
        return False
    has_tier2plus = False
    has_tier1 = False
    for item in refs:
        if isinstance(item, DocumentaryReference):
            if not item.verified_by_judge:
                continue
        elif isinstance(item, dict):
            if not bool(item.get("verified_by_judge")):
                continue
        else:
            continue
        tier = _stored_ref_tier(item)
        if tier >= 2:
            has_tier2plus = True
        elif tier == 1:
            has_tier1 = True
    if not (has_tier2plus and has_tier1):
        return False
    kept = [item for item in refs if _stored_ref_tier(item) >= 2]
    if len(kept) == len(refs):
        return False
    serialized: list = []
    for item in kept:
        if isinstance(item, DocumentaryReference):
            serialized.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            serialized.append(dict(item))
        else:
            serialized.append(item)
    dump["documentary_references"] = serialized
    summary = str(dump.get("documentary_search_summary") or "")
    new_count = len(kept)
    if summary:
        match = re.search(r"(\d+)\s+prueba\(s\)", summary)
        if match and int(match.group(1)) != new_count:
            dump["documentary_search_summary"] = re.sub(
                r"\d+\s+prueba\(s\)",
                f"{new_count} prueba(s)",
                summary,
                count=1,
            )
    trail = [
        str(line).strip()
        for line in (dump.get("global_audit_trail") or [])
        if str(line).strip()
    ]
    if _DOC_REF_PRUNE_V31_TRACE not in trail:
        trail.append(_DOC_REF_PRUNE_V31_TRACE)
    dump["global_audit_trail"] = trail
    return True


def _has_current_documentary_pass(dump: dict) -> bool:
    """Omite re-ejecución si hay prueba oficial verificada (verified_by_judge y evidence_tier >= 2)."""
    existing = dump.get("documentary_references") or []
    if not isinstance(existing, list):
        return False
    for item in existing:
        if isinstance(item, DocumentaryReference):
            if item.verified_by_judge and _clamp_tier(item.evidence_tier) >= 2:
                return True
            continue
        if not isinstance(item, dict):
            continue
        if not bool(item.get("verified_by_judge")):
            continue
        if _clamp_tier(item.get("evidence_tier")) >= 2:
            return True
    return False


def backfill_documentary_references(
    forensic: ForensicReport | dict | None,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
    client: Any | None = None,
    model_name: str | None = None,
) -> dict | None:
    """Re-evalúa si no hay pruebas verificadas (permite reintentar búsqueda negativa)."""
    if isinstance(forensic, ForensicReport):
        dump = forensic.model_dump(mode="json")
    elif isinstance(forensic, dict) and forensic:
        dump = dict(forensic)
    else:
        return None
    if _has_current_documentary_pass(dump):
        _prune_v31_tier1_padding(dump)
        return dump
    refs, lines, search_summary = resolve_documentary_references(
        dump,
        lens_visual_matches=lens_visual_matches,
        case_id=case_id,
        user_email=user_email,
        client=client,
        model_name=model_name,
    )
    dump["documentary_references"] = [ref.model_dump(mode="json") for ref in refs]
    dump["documentary_search_summary"] = search_summary
    trail = [
        str(line).strip()
        for line in (dump.get("global_audit_trail") or [])
        if str(line).strip()
    ]
    for line in lines:
        if line not in trail:
            trail.append(line)
    dump["global_audit_trail"] = trail
    return dump
