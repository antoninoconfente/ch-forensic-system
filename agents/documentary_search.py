"""Fuentes documentales del Forense: catálogo oficial, museo y registro de punzones."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests

from agents.schemas import DocumentaryReference, ForensicReport
from database.client import log_finops_metric

_ABSTENTION = (
    "[DOC_REF] Sin fuente documental oficial, museo o registro de punzones verificado "
    "(abstención honesta)."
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
_MUSEUM_HOSTS = {
    "metmuseum.org",
    "vam.ac.uk",
    "britishmuseum.org",
    "louvre.fr",
    "madparis.fr",
    "rijksmuseum.nl",
    "europeana.eu",
    "pop.culture.gouv.fr",
}
_HALLMARK_HOSTS = {
    "porcelainmarksandmore.com",
    "infofaience.com",
    "925-1000.com",
    "silvercollection.it",
    "hallmarkresearch.com",
    "mikrolisk.de",
    "ranfft.de",
    "themarksproject.org",
    "watch-wiki.net",
}
_PATTERN_HOSTS = {
    "replacements.com",
    "chinasearch.co.uk",
    "limoges-france.com",
}
_QUERY_DROP = {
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
}
_HALLMARK_TERMS = ("hallmark", "backstamp", "punzon", "poincon", "marques", "marks")
_PATTERN_TERMS = ("catalog", "catalogue", "pattern", "collection")
_TYPE_RANK = {
    "official_catalog": 0,
    "museum_archive": 1,
    "pattern_catalog": 2,
    "hallmark_registry": 3,
}
_TYPE_NOTE = {
    "official_catalog": "Web oficial de la manufactura o de la marca.",
    "museum_archive": "Archivo o colección de museo.",
    "pattern_catalog": "Catálogo de patrón o modelo.",
    "hallmark_registry": "Registro de marcas o punzones.",
}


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
    if any(token in path for token in ("/search", "/sch/", "/b/", "/market/")):
        return True
    keys = {key.lower() for key, _value in parse_qsl(parts.query, keep_blank_values=True)}
    if "q" in keys or "s" in keys or "_nkw" in keys:
        return True
    return False


def _contains_term(blob: str, terms: tuple[str, ...]) -> bool:
    folded = blob.casefold()
    return any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", folded) for term in terms)


def _classify_documentary_source(
    url: str,
    title: str,
    snippet: str,
    maker_tokens: list[str],
) -> tuple[str, str] | None:
    if _is_blocked_documentary_url(url):
        return None
    host = _host(url)
    blob = f"{url} {title} {snippet}"
    path = (urlsplit(url).path or "").lower()
    if (
        host.endswith(".museum")
        or any(_host_is(host, canonical) for canonical in _MUSEUM_HOSTS)
        or any(label in {"musee", "museum", "museo", "collections"} for label in host.split("."))
        or "musee" in host
        or "museum" in host
        or "museo" in host
    ):
        return "museum_archive", _TYPE_NOTE["museum_archive"]
    if any(_host_is(host, canonical) for canonical in _HALLMARK_HOSTS):
        return "hallmark_registry", _TYPE_NOTE["hallmark_registry"]
    if any(_host_is(host, canonical) for canonical in _PATTERN_HOSTS) or _contains_term(
        f"{path} {title}", _PATTERN_TERMS
    ):
        return "pattern_catalog", _TYPE_NOTE["pattern_catalog"]
    labels = set(host.split("."))
    for token in maker_tokens:
        clean = str(token or "").strip().casefold()
        if len(clean) < 4:
            continue
        if clean in labels or host.startswith(clean + "."):
            return "official_catalog", _TYPE_NOTE["official_catalog"]
    if _contains_term(blob, _HALLMARK_TERMS):
        return "hallmark_registry", _TYPE_NOTE["hallmark_registry"]
    return None


def _probe_documentary_url(url: str) -> str:
    try:
        with requests.get(
            url,
            timeout=3.5,
            stream=True,
            headers=_BROWSER_HEADERS,
        ) as response:
            status = int(response.status_code)
            if status in {403, 429}:
                return "blocked_assumed_live"
            if status in {404, 410, 451} or 500 <= status < 600:
                return "dead"
            if 200 <= status < 400:
                total = 0
                for chunk in response.iter_content(1024):
                    total += len(chunk or b"")
                    if total >= 4096:
                        break
                return "ok"
            return "dead"
    except requests.exceptions.Timeout:
        return "timeout"
    except requests.exceptions.ConnectionError:
        return "dead"
    except Exception:
        return "dead"


def _forensic_dict(forensic: ForensicReport | dict) -> dict:
    if isinstance(forensic, ForensicReport):
        return forensic.model_dump(mode="json")
    return dict(forensic or {})


def _content_words(*chunks: str) -> list[str]:
    words: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for word in re.findall(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9'-]{2,}", str(chunk or "")):
            key = word.casefold()
            if key in _QUERY_DROP or key in seen:
                continue
            seen.add(key)
            words.append(word)
    return words


def _maker_tokens(forensic: dict) -> list[str]:
    attributes = forensic.get("key_attributes") if isinstance(forensic.get("key_attributes"), dict) else {}
    attribute_text = " ".join(str(value or "") for value in attributes.values())
    signals = forensic.get("authenticity_signals") or []
    signal_text = " ".join(str(item or "") for item in signals if not isinstance(item, dict))
    words = _content_words(
        str(forensic.get("suggested_title") or ""),
        str(forensic.get("category_name") or ""),
        attribute_text,
        signal_text,
    )
    return [word for word in words if len(word) >= 4]


def _build_documentary_query(forensic: dict) -> str:
    words = _maker_tokens(forensic)[:8]
    folded = {word.casefold() for word in words}
    for extra in ("backstamp", "mark", "catalogue"):
        if len(words) >= 12:
            break
        if extra not in folded:
            words.append(extra)
            folded.add(extra)
    return " ".join(words[:12])


def _url_key(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), parts.query, ""))


def _candidate(
    url: str,
    title: str,
    snippet: str,
    source_name: str,
    origin: str,
    maker_tokens: list[str],
) -> dict | None:
    if _is_blocked_documentary_url(url):
        return None
    classified = _classify_documentary_source(url, title, snippet, maker_tokens)
    if classified is None:
        return None
    reference_type, note = classified
    probe = _probe_documentary_url(url)
    if probe in {"dead", "timeout"}:
        return None
    if probe == "blocked_assumed_live":
        note = f"{note} Respuesta 403/429; se acepta como ficha viva."
    elif probe != "ok":
        return None
    host = _host(url)
    return {
        "url": url,
        "title": title or host,
        "source_name": source_name or host,
        "reference_type": reference_type,
        "origin": origin,
        "verification_note": note,
        "host": host,
        "rank": _TYPE_RANK.get(reference_type, 9),
        "key": _url_key(url),
    }


def _select_references(candidates: list[dict], max_refs: int) -> list[dict]:
    ordered = sorted(candidates, key=lambda item: (item["rank"], item["url"]))
    picked: list[dict] = []
    seen_keys: set[str] = set()
    seen_hosts: set[str] = set()

    def _take(allow_repeat_host: bool) -> None:
        for item in ordered:
            if len(picked) >= max_refs:
                return
            if item["key"] in seen_keys:
                continue
            if item["host"] in seen_hosts and not allow_repeat_host:
                variety_left = any(
                    other["host"] not in seen_hosts and other["key"] not in seen_keys
                    for other in ordered
                )
                if variety_left:
                    continue
            picked.append(item)
            seen_keys.add(item["key"])
            seen_hosts.add(item["host"])

    _take(False)
    _take(True)
    return picked[:max_refs]


def _to_models(rows: list[dict]) -> list[DocumentaryReference]:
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
                }
            )
        )
    return models


def _trace_for(row: dict) -> str:
    return (
        f"[DOC_REF] {row['reference_type']} vía {row['origin']}: "
        f"{row['title']} — {row['url']}"
    )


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


def resolve_documentary_references(
    forensic_report: ForensicReport | dict,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
    max_refs: int = 2,
) -> tuple[list[DocumentaryReference], list[str]]:
    """Lens primero. Una sola consulta Serper solo si Lens no deja ninguna fuente válida."""
    forensic = _forensic_dict(forensic_report)
    tokens = _maker_tokens(forensic)
    lens_rows: list[dict] = []
    for match in lens_visual_matches or []:
        if not isinstance(match, dict):
            continue
        row = _candidate(
            str(match.get("url") or "").strip(),
            str(match.get("title") or "").strip(),
            str(match.get("snippet") or "").strip(),
            str(match.get("source") or "").strip(),
            "lens",
            tokens,
        )
        if row:
            lens_rows.append(row)
    chosen = _select_references(lens_rows, max_refs)
    traces = [_trace_for(row) for row in chosen]
    if chosen:
        for line in traces:
            _doc_log(line)
        return _to_models(chosen), traces

    query = _build_documentary_query(forensic)
    organic = _serper_documentary_search(query, case_id=case_id, user_email=user_email)
    if organic:
        traces.append(f"[DOC_REF] Consulta documental Serper: {query}")
    serper_rows: list[dict] = []
    for item in organic:
        row = _candidate(
            str(item.get("link") or "").strip(),
            str(item.get("title") or "").strip(),
            str(item.get("snippet") or "").strip(),
            _host(str(item.get("link") or "")),
            "serper_doc",
            tokens,
        )
        if row:
            serper_rows.append(row)
    chosen = _select_references(serper_rows, max_refs)
    if chosen:
        traces.extend(_trace_for(row) for row in chosen)
        for line in traces:
            _doc_log(line)
        return _to_models(chosen), traces
    traces.append(_ABSTENTION)
    for line in traces:
        _doc_log(line)
    return [], traces


def backfill_documentary_references(
    forensic: ForensicReport | dict | None,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
) -> dict | None:
    """Rellena referencias solo si el expediente cerrado aún no las tiene."""
    if isinstance(forensic, ForensicReport):
        dump = forensic.model_dump(mode="json")
    elif isinstance(forensic, dict) and forensic:
        dump = dict(forensic)
    else:
        return None
    existing = dump.get("documentary_references") or []
    if isinstance(existing, list) and any(existing):
        return dump
    refs, lines = resolve_documentary_references(
        dump,
        lens_visual_matches=lens_visual_matches,
        case_id=case_id,
        user_email=user_email,
    )
    dump["documentary_references"] = [ref.model_dump(mode="json") for ref in refs]
    trail = [str(line).strip() for line in (dump.get("global_audit_trail") or []) if str(line).strip()]
    for line in lines:
        if line not in trail:
            trail.append(line)
    dump["global_audit_trail"] = trail
    return dump
