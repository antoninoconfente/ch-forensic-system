"""Buscador documental forense en 4 etapas: plan → embudo → lector → juez."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests
from google import genai
from google.genai import types

from agents.schemas import DocumentaryReference, ForensicReport
from database.client import log_finops_metric

_JUDGE_MODEL = "gemini-2.5-flash"
_MAX_CANDIDATES = 5
_MAX_HTML_BYTES = 180_000
_EXCERPT_CHARS = 2400
_QUOTE_MAX = 220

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
_SCOPE_RANK = {"object_proof": 0, "hallmark_proof": 1}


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
    # Single locale segment like /en/ or /fr-fr/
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


def _url_key(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), parts.query, ""))


def _forensic_dict(forensic: ForensicReport | dict) -> dict:
    if isinstance(forensic, ForensicReport):
        return forensic.model_dump(mode="json")
    return dict(forensic or {})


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
) -> Any | None:
    started = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=_JUDGE_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=temperature),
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
                model_name=_JUDGE_MODEL,
            )
        except Exception:
            pass
        return _parse_json_payload(getattr(response, "text", "") or "")
    except Exception as exc:
        _doc_log(f"[DOC_REF] Gemini ({operation_type}) falló: {exc}")
        return None


def _fallback_query_plan(forensic: dict) -> tuple[str, str]:
    signals = forensic.get("authenticity_signals") or []
    signal_text = " ".join(str(item or "") for item in signals if not isinstance(item, dict))
    title = str(forensic.get("suggested_title") or "").strip()
    category = str(forensic.get("category_name") or "").strip()
    object_bits = _clean_query_text(f"{title} {category} catalogue").split()
    hallmark_bits = _clean_query_text(f"{signal_text} {title} mark hallmark").split()
    object_query = " ".join(object_bits[:10])
    hallmark_query = " ".join(hallmark_bits[:12])
    if not object_query:
        object_query = title or category
    if not hallmark_query:
        hallmark_query = f"{title} mark".strip()
    return object_query.strip(), hallmark_query.strip()


def _plan_documentary_queries(
    forensic: dict,
    *,
    client: Any | None,
    case_id: str | None,
    user_email: str | None,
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
            "Eres un perito documental. Formula exactamente 2 consultas de búsqueda web "
            "quirúrgicas (sin palabras de precio, subasta ni marketplace). "
            "Devuelve SOLO JSON válido:\n"
            '{"object_query":"...","hallmark_query":"..."}\n'
            "- object_query: catálogo oficial, ficha de museo o patrón/calibre del objeto "
            "(idioma técnico de la manufactura; puedes usar catalogue o filetype:pdf si aplica).\n"
            "- hallmark_query: punzón, sello, número de serie o transición histórica exacta.\n\n"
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


def _discipline_domain_filter(forensic: dict) -> str:
    blob = " ".join(
        str(forensic.get(key) or "")
        for key in ("taxonomy_key", "category_name", "technical_summary", "item_type")
    ).casefold()
    if any(token in blob for token in ("reloj", "watch", "horolog", "calibre")):
        return (
            "(site:mikrolisk.de OR site:ranfft.de OR site:watch-wiki.net OR "
            "site:archive.org OR site:metmuseum.org OR site:collections.vam.ac.uk)"
        )
    if any(
        token in blob
        for token in ("porcel", "ceramic", "limoges", "loza", "faience", "gres")
    ):
        return (
            "(site:porcelainmarksandmore.com OR site:infofaience.com OR "
            "site:themarksproject.org OR site:pop.culture.gouv.fr OR site:madparis.fr OR "
            "site:collections.vam.ac.uk OR site:metmuseum.org)"
        )
    if any(
        token in blob
        for token in ("joyer", "jewel", "plata", "silver", "oro", "gold", "gem")
    ):
        return (
            "(site:925-1000.com OR site:silvercollection.it OR site:hallmarkresearch.com OR "
            "site:langantiques.com OR site:pop.culture.gouv.fr OR "
            "site:collections.vam.ac.uk OR site:metmuseum.org)"
        )
    return (
        "(site:metmuseum.org OR site:collections.vam.ac.uk OR site:britishmuseum.org OR "
        "site:pop.culture.gouv.fr OR site:europeana.eu OR site:madparis.fr OR "
        "site:rijksmuseum.nl)"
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


def _fetch_documentary_excerpt(url: str) -> tuple[str, str]:
    try:
        with requests.get(
            url,
            timeout=4.5,
            stream=True,
            headers=_BROWSER_HEADERS,
        ) as response:
            status = int(response.status_code)
            if status in {403, 429}:
                return "blocked_snippet_only", ""
            if status in {404, 410, 451} or 500 <= status < 600:
                return "dead", ""
            if not (200 <= status < 400):
                return "dead", ""
            content_type = str(response.headers.get("Content-Type") or "").lower()
            path = (urlsplit(url).path or "").lower()
            if "application/pdf" in content_type or path.endswith(".pdf"):
                return "pdf_snippet_only", ""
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
                return "dead", ""
            return "ok", excerpt
    except requests.exceptions.Timeout:
        return "dead", ""
    except requests.exceptions.ConnectionError:
        return "dead", ""
    except Exception:
        return "dead", ""


def _candidate_shell(
    *,
    url: str,
    title: str,
    snippet: str,
    source_name: str,
    origin: str,
    level: int,
) -> dict | None:
    clean_url = str(url or "").strip()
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


def _collect_candidates(
    forensic: dict,
    *,
    lens_visual_matches: list[dict] | None,
    object_query: str,
    hallmark_query: str,
    case_id: str | None,
    user_email: str | None,
) -> tuple[list[dict], list[str], int]:
    traces: list[str] = []
    by_key: dict[str, dict] = {}
    serper_calls = 0

    def _add(row: dict | None) -> None:
        if not row:
            return
        previous = by_key.get(row["key"])
        if previous is None or row["level"] < previous["level"]:
            by_key[row["key"]] = row

    for match in lens_visual_matches or []:
        if not isinstance(match, dict):
            continue
        _add(
            _candidate_shell(
                url=str(match.get("url") or "").strip(),
                title=str(match.get("title") or "").strip(),
                snippet=str(match.get("snippet") or "").strip(),
                source_name=str(match.get("source") or "").strip(),
                origin="lens",
                level=0,
            )
        )

    domain_filter = _discipline_domain_filter(forensic)
    level1_seed = hallmark_query or object_query
    if level1_seed and len(by_key) < _MAX_CANDIDATES:
        query = f"{level1_seed} {domain_filter}".strip()
        organic = _serper_documentary_search(query, case_id=case_id, user_email=user_email)
        serper_calls += 1
        traces.append(f"[DOC_REF] Nivel 1 repositorios: {query}")
        for item in organic:
            _add(
                _candidate_shell(
                    url=str(item.get("link") or "").strip(),
                    title=str(item.get("title") or "").strip(),
                    snippet=str(item.get("snippet") or "").strip(),
                    source_name=_host(str(item.get("link") or "")),
                    origin="serper_doc",
                    level=1,
                )
            )

    if len(by_key) < _MAX_CANDIDATES:
        for label, query in (
            ("hallmark", hallmark_query),
            ("object", object_query),
        ):
            if not query or serper_calls >= 3 or len(by_key) >= _MAX_CANDIDATES:
                break
            open_query = f"{query} {_OPEN_EXCLUSIONS}".strip()
            organic = _serper_documentary_search(
                open_query, case_id=case_id, user_email=user_email
            )
            serper_calls += 1
            traces.append(f"[DOC_REF] Nivel 2 abierta ({label}): {open_query}")
            for item in organic:
                _add(
                    _candidate_shell(
                        url=str(item.get("link") or "").strip(),
                        title=str(item.get("title") or "").strip(),
                        snippet=str(item.get("snippet") or "").strip(),
                        source_name=_host(str(item.get("link") or "")),
                        origin="serper_doc",
                        level=2,
                    )
                )

    ordered = sorted(
        by_key.values(),
        key=lambda item: (item["level"], item["host"], item["url"]),
    )
    # Prefer variety of hosts, prioritize level 1
    picked: list[dict] = []
    seen_hosts: set[str] = set()
    for allow_repeat in (False, True):
        for item in ordered:
            if len(picked) >= _MAX_CANDIDATES:
                break
            if item["host"] in seen_hosts and not allow_repeat:
                continue
            picked.append(item)
            seen_hosts.add(item["host"])
        if len(picked) >= _MAX_CANDIDATES:
            break
    return picked[:_MAX_CANDIDATES], traces, serper_calls


def _enrich_with_excerpts(candidates: list[dict]) -> list[dict]:
    live: list[dict] = []
    for row in candidates:
        status, excerpt = _fetch_documentary_excerpt(row["url"])
        row = dict(row)
        row["fetch_status"] = status
        row["excerpt"] = excerpt
        if status == "dead":
            _doc_log(f"[DOC_REF] Candidato muerto descartado: {row['url']}")
            continue
        live.append(row)
        _doc_log(f"[DOC_REF] Candidato vivo ({status}): {row['url']}")
    return live


def _forensic_brief(forensic: dict) -> str:
    attributes = forensic.get("key_attributes") if isinstance(forensic.get("key_attributes"), dict) else {}
    signals = forensic.get("authenticity_signals") or []
    return (
        f"suggested_title: {forensic.get('suggested_title') or ''}\n"
        f"category_name: {forensic.get('category_name') or ''}\n"
        f"taxonomy_key: {forensic.get('taxonomy_key') or ''}\n"
        f"authenticity_signals: {signals}\n"
        f"technical_summary: {forensic.get('technical_summary') or ''}\n"
        f"key_attributes: {attributes}\n"
    )


def _judge_documentary_candidates(
    forensic: dict,
    candidates: list[dict],
    *,
    client: Any | None,
    case_id: str | None,
    user_email: str | None,
    max_refs: int,
) -> tuple[list[DocumentaryReference], list[str]]:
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
        "Devuelve SOLO JSON válido: una lista de objetos, uno por candidato evaluado:\n"
        '[{"index":0,"verdict":"OBJECT_PROOF|HALLMARK_PROOF|REJECT",'
        '"reference_type":"official_catalog|museum_archive|pattern_catalog|hallmark_registry",'
        '"evidence_quote":"cita literal breve <=220 chars del contenido/snippet",'
        '"reason":"motivo breve en español"}]\n'
        "REGLAS:\n"
        "- REJECT cualquier portada comercial de marca, tienda online de artículos actuales, "
        "guía genérica introductoria (ej. cómo leer marcas de Limoges sin documentar el "
        "fabricante/sello concreto), página sin relación específica con el modelo/calibre/"
        "punzón peritado, o mención vaga de región/estilo.\n"
        "- OBJECT_PROOF solo si documenta el modelo, referencia, calibre, colección o patrón "
        "específico de la pieza.\n"
        "- HALLMARK_PROOF solo si documenta el punzón, sello, marca de fábrica, datación de "
        "transición o taller específico identificado en la pieza.\n"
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
    )
    if not isinstance(payload, list) or not payload:
        traces.append("[DOC_REF] Juez Documental sin veredictos válidos (abstención segura).")
        return [], traces

    approved: list[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index < 0 or index >= len(candidates):
            continue
        verdict = str(item.get("verdict") or "").strip().upper()
        reason = str(item.get("reason") or "").strip()
        quote = str(item.get("evidence_quote") or "").strip()[:_QUOTE_MAX]
        ref_type = str(item.get("reference_type") or "").strip()
        if ref_type not in _REF_TYPES:
            ref_type = "hallmark_registry" if verdict == "HALLMARK_PROOF" else "official_catalog"
        row = candidates[index]
        if verdict == "REJECT":
            line = f"[DOC_REF] REJECT {row['url']}: {reason or 'sin motivo'}"
            traces.append(line)
            _doc_log(line)
            continue
        if verdict not in {"OBJECT_PROOF", "HALLMARK_PROOF"}:
            line = f"[DOC_REF] Veredicto desconocido ({verdict}) → REJECT {row['url']}"
            traces.append(line)
            _doc_log(line)
            continue
        if not quote:
            line = f"[DOC_REF] Sin evidence_quote → REJECT {row['url']}"
            traces.append(line)
            _doc_log(line)
            continue
        scope = "object_proof" if verdict == "OBJECT_PROOF" else "hallmark_proof"
        note = reason or (
            "Prueba de objeto/catálogo verificada por el Juez Documental."
            if scope == "object_proof"
            else "Prueba de punzón/marca verificada por el Juez Documental."
        )
        approved.append(
            {
                "url": row["url"],
                "title": row["title"],
                "source_name": row["source_name"],
                "reference_type": ref_type,
                "origin": row["origin"],
                "verification_note": note,
                "evidence_quote": quote,
                "evidence_scope": scope,
                "verified_by_judge": True,
                "host": row["host"],
                "rank": _SCOPE_RANK.get(scope, 9),
                "key": row["key"],
            }
        )
        line = f"[DOC_REF] {verdict} {row['url']}: {quote}"
        traces.append(line)
        _doc_log(line)

    ordered = sorted(approved, key=lambda item: (item["rank"], item["url"]))
    picked: list[dict] = []
    seen_keys: set[str] = set()
    seen_hosts: set[str] = set()
    for allow_repeat in (False, True):
        for item in ordered:
            if len(picked) >= max_refs:
                break
            if item["key"] in seen_keys:
                continue
            if item["host"] in seen_hosts and not allow_repeat:
                continue
            # Prefer one OBJECT_PROOF + one HALLMARK_PROOF when available
            if picked and not allow_repeat:
                scopes = {row["evidence_scope"] for row in picked}
                if item["evidence_scope"] in scopes and any(
                    other["evidence_scope"] not in scopes
                    and other["key"] not in seen_keys
                    for other in ordered
                ):
                    continue
            picked.append(item)
            seen_keys.add(item["key"])
            seen_hosts.add(item["host"])
        if len(picked) >= max_refs:
            break

    models: list[DocumentaryReference] = []
    for row in picked[:max_refs]:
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
                }
            )
        )
    return models, traces


def resolve_documentary_references(
    forensic_report: ForensicReport | dict,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
    max_refs: int = 2,
    client: Any | None = None,
) -> tuple[list[DocumentaryReference], list[str], str]:
    """Plan dual → embudo disciplinar → lector HTML → juez de evidencia."""
    forensic = _forensic_dict(forensic_report)
    traces: list[str] = []

    object_query, hallmark_query, plan_traces = _plan_documentary_queries(
        forensic,
        client=client,
        case_id=case_id,
        user_email=user_email,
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
    refs, judge_traces = _judge_documentary_candidates(
        forensic,
        live,
        client=client,
        case_id=case_id,
        user_email=user_email,
        max_refs=max_refs,
    )
    traces.extend(judge_traces)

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
        traces.append(f"[DOC_REF] {search_summary}")
    for line in traces:
        if line.startswith("[DOC_REF]"):
            _doc_log(line)
    return refs, traces, search_summary


def _has_current_documentary_pass(dump: dict) -> bool:
    summary = str(dump.get("documentary_search_summary") or "").strip()
    if summary:
        return True
    existing = dump.get("documentary_references") or []
    if not isinstance(existing, list):
        return False
    for item in existing:
        if isinstance(item, DocumentaryReference) and item.verified_by_judge:
            return True
        if isinstance(item, dict) and bool(item.get("verified_by_judge")):
            return True
    return False


def backfill_documentary_references(
    forensic: ForensicReport | dict | None,
    *,
    lens_visual_matches: list[dict] | None = None,
    case_id: str | None = None,
    user_email: str | None = None,
    client: Any | None = None,
) -> dict | None:
    """Rellena o re-evalúa referencias v1 legacy; no repite si el buscador v2 ya corrió."""
    if isinstance(forensic, ForensicReport):
        dump = forensic.model_dump(mode="json")
    elif isinstance(forensic, dict) and forensic:
        dump = dict(forensic)
    else:
        return None
    if _has_current_documentary_pass(dump):
        return dump
    refs, lines, search_summary = resolve_documentary_references(
        dump,
        lens_visual_matches=lens_visual_matches,
        case_id=case_id,
        user_email=user_email,
        client=client,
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
