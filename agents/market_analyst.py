"""Agente de inteligencia de mercado con RAG sobre expedientes históricos."""

from __future__ import annotations

import json
import os
import re
import requests
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import ValidationError

from urllib.parse import parse_qs, urlsplit, urlunsplit

from agents.council_prompts import (
    GLOBAL_AUDIT_TRAIL_JSON_HINT,
    MARKET_CASCADE_STRATEGY_DIRECTIVE,
    MARKET_COMPARABLE_STRUCTURE_DIRECTIVE,
    MARKET_FORENSIC_HYPOTHESIS_ALIGNMENT_DIRECTIVE,
    MARKET_HONESTY_AND_COVERAGE_DIRECTIVE,
    MARKET_JSON_PROSE_DIRECTIVE,
    MARKET_PRICE_ANCHOR_DIRECTIVE,
    MARKET_QUOTED_GEM_ASSETS_FORMULA_DIRECTIVE,
    MODO_AUDITOR_MARKET_DIRECTIVE,
    PRECEDENTS_NATURAL_LANGUAGE_DIRECTIVE,
    STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE,
    WEB_RAG_QUALITY_DIRECTIVE,
)
from agents.handoff import build_forensic_to_market_handoff
from agents.market_pricing import (
    compute_statistical_anchor,
    detect_valuation_red_flags,
    enforce_comparable_price_type,
)
from agents.visual_judge import run_visual_judge
from agents.schemas import ForensicReport, MarketComparable, MarketValuationReport
from utils.gemini_api import GeminiAPIError, api_metrics_line_from_response, append_api_metrics_lines
from auth.supabase_auth import get_current_user_email
from database.client import (
    create_system_alert,
    log_finops_metric,
    search_similar_cases,
)

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _market_log(step: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {step}", flush=True)


def _is_gemini_transient_error(exc: Exception) -> bool:
    message = str(exc or "").upper()
    return "503" in message or "UNAVAILABLE" in message or "429" in message


_GEMINI_RETRY_DELAYS_SEC = (2, 4)


def _resolve_gemini_api_key() -> str:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def _web_market_context_empty(web_market_context: str | None) -> bool:
    text = (web_market_context or "").strip()
    return not text or text == "—"


def _strip_json_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


_HTTP_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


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
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, host, path, parts.query, ""))


_LOT_PATH_MARKERS = ("/itm/", "/l/", "/listing/", "/lot/", "/product/", "/products/")
_DIRECTORY_PATH_MARKERS = ("/search", "/category/", "/categories/", "/browse/")
_SEARCH_QUERY_KEYS = {"q", "query", "s"}


def _is_non_lot_directory_url(url: str) -> bool:
    """True cuando la URL es un directorio, una categoría o un buscador interno."""
    raw = str(url or "").strip()
    if not raw:
        return False
    parts = urlsplit(raw)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parts.path or "/").lower()
    query = (parts.query or "").lower()
    if "ebay." in host:
        if path.startswith(("/b/", "/sch/", "/n/", "/e/")) or "_nkw=" in query:
            return True
    if host.endswith("etsy.com") and path.startswith(("/search", "/market/", "/c/")):
        return True
    if host.endswith("catawiki.com") and path.startswith(("/c/", "/s/", "/a/")):
        return True
    if any(marker in path for marker in _DIRECTORY_PATH_MARKERS):
        return True
    has_lot_id = any(marker in path for marker in _LOT_PATH_MARKERS)
    query_keys = {key.lower() for key in parse_qs(parts.query)}
    if not has_lot_id and query_keys & _SEARCH_QUERY_KEYS:
        return True
    return False


def _http_thumbnail(url: str) -> str:
    raw = str(url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return raw


def _search_live_auction_records_structured(
    query: str,
) -> tuple[str, list[str], dict[str, str], int]:
    """Texto para el LLM, enlaces de ficha, miniaturas orgánicas y directorios descartados."""
    _market_log(f"[TOOL CALL] Ejecutando búsqueda de mercado: '{query}'")
    api_key = os.getenv("SERPER_API_KEY")
    if not api_key:
        _market_log("[TOOL CALL ERROR] SERPER_API_KEY no encontrada en variables de entorno.")
        return "Error: SERPER_API_KEY no encontrada en variables de entorno.", [], {}, 0

    try:
        url = "https://google.serper.dev/search"
        payload = json.dumps({"q": query, "num": 8})
        headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
        response = requests.post(url, headers=headers, data=payload, timeout=10)
        data = response.json()

        results: list[str] = []
        links: list[str] = []
        thumbnails: dict[str, str] = {}
        filtered_count = 0
        for item in data.get("organic", []):
            link = str(item.get("link") or "").strip()
            if not link:
                continue
            if _is_non_lot_directory_url(link):
                filtered_count += 1
                continue
            if len(links) >= 5:
                continue
            links.append(link)
            thumb = _http_thumbnail(str(item.get("imageUrl") or item.get("thumbnailUrl") or ""))
            key = _normalize_url_key(link)
            if thumb and key:
                thumbnails[key] = thumb
            results.append(f"- {item.get('title')}: {item.get('snippet')} ({item.get('link')})")

        if not results and filtered_count > 0:
            return (
                "Solo aparecieron páginas de categoría/directorio (filtradas); "
                "prueba otra consulta más específica en casas de subastas.",
                [],
                thumbnails,
                filtered_count,
            )
        if not results:
            return f"No se encontraron resultados en web para: {query}", [], {}, filtered_count
        _market_log(f"[TOOL CALL OK] {len(results)} resultados de ficha recibidos de Serper.")
        return "Resultados web:\n" + "\n".join(results), links, thumbnails, filtered_count
    except Exception as exc:
        return f"Error de conexión en búsqueda web: {exc}", [], {}, 0


def _search_live_auction_records_with_urls(query: str) -> tuple[str, list[str]]:
    """Texto para el LLM y enlaces literales devueltos por Serper."""
    text, links, _thumbnails, _filtered = _search_live_auction_records_structured(query)
    return text, links


_NOBLE_MATERIAL_MARKERS = (
    "oro",
    "plata",
    "platino",
    "paladio",
    "gold",
    "silver",
    "platinum",
    "diamante",
    "esmeralda",
    "rubí",
    "rubi",
    "zafiro",
    "jade",
    "marfil",
)
_BRAND_ATTRIBUTE_KEYS = {
    "maker",
    "brand",
    "firma",
    "autor",
    "author",
    "manufacturer",
    "designer",
    "fabricante",
}
_INTRINSIC_FLOOR_MARKERS = ("oro", "gold", "platino", "platinum", "plata", "silver", "diamante")


def search_documentary_archive(query: str) -> tuple[str, list[str]]:
    """Una consulta Serper de archivo, sin palabras de precio."""
    cleaned = re.sub(r"\b(precio|price|sold|eur|usd|gbp)\b", " ", str(query or ""), flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "Consulta documental vacía.", []
    return _search_live_auction_records_with_urls(cleaned)


def _handoff_brand(handoff: dict) -> str:
    attributes = handoff.get("key_attributes") if isinstance(handoff.get("key_attributes"), dict) else {}
    for key, value in attributes.items():
        if str(key).casefold() in _BRAND_ATTRIBUTE_KEYS and str(value or "").strip():
            return str(value).strip()
    return ""


def _handoff_has_noble_material(handoff: dict) -> bool:
    blob = " ".join(str(item) for item in (handoff.get("materials") or [])).casefold()
    blob = f"{blob} {str(handoff.get('purity_or_grade') or '').casefold()}"
    if any(marker in blob for marker in _NOBLE_MATERIAL_MARKERS):
        return True
    return bool(handoff.get("detected_gemstones"))


def _existence_pivot_query(handoff: dict) -> str:
    brand = _handoff_brand(handoff)
    has_serial = bool(handoff.get("has_factory_serial")) or bool(handoff.get("serial_decoding"))
    if not brand and not has_serial and not _handoff_has_noble_material(handoff):
        return ""
    item = str(handoff.get("item_type") or handoff.get("category_name") or "").strip()
    subject = brand or str(handoff.get("suggested_title") or "").strip()
    query = " ".join(part for part in (subject, item) if part).strip()
    if not query:
        return ""
    return f"{query} catalog OR archive OR museum OR reference"


def _has_intrinsic_value_floor(handoff: dict) -> bool:
    if handoff.get("detected_gemstones"):
        return True
    if str(handoff.get("purity_or_grade") or "").strip():
        return True
    blob = " ".join(str(item) for item in (handoff.get("materials") or [])).casefold()
    return any(marker in blob for marker in _INTRINSIC_FLOOR_MARKERS)


def search_live_auction_records(query: str) -> str:
    """
    Busca en internet precios reales, remates históricos y lotes activos.

    REGLA CRÍTICA PARA LA QUERY:
    Debes usar formato estricto de palabras clave de Google, NUNCA lenguaje natural ni preguntas.
    Prioriza casas de subastas y archivos de remates reales.
    Busca en el idioma de origen de la manufactura cuando corresponda
    (francés para Limoges, alemán para Meissen, inglés para relojería internacional).
    EJEMPLO CORRECTO: "Limoges jeu de café vendu site:catawiki.com"
    EJEMPLO CORRECTO: "Meissen Kaffeeservice Zuschlag site:drouot.com"
    EJEMPLO CORRECTO: "Montblanc 149 sold site:invaluable.com"
    EJEMPLO CORRECTO: "Iittala Ultima Thule site:liveauctioneers.com"
    EJEMPLO CORRECTO: "porcelain coffee set sold site:barnebys.com"
    site:ebay.com y site:etsy.com son último recurso (Nivel 3, anuncios activos sujetos a descuento de liquidez).
    Nunca cites páginas de categoría o de búsqueda.
    EJEMPLO INCORRECTO: "¿A cuánto se vendió una pipa Captain Black?"
    """
    text, _links = _search_live_auction_records_with_urls(query)
    return text


class MarketIntelligenceAgent:
    """Combina precedentes internos (pgvector) con comparables externos."""

    def __init__(self, model_name: str = "gemini-3.8-flash"):
        self.model_name = model_name
        api_key = _resolve_gemini_api_key()
        if api_key:
            self.client = genai.Client(api_key=api_key)
        else:
            try:
                self.client = genai.Client()
            except Exception:
                self.client = None
        self._api_metrics_buffer: list[str] = []
        self._tool_calls_count = 0
        self._tool_calls_with_results = 0
        self._finops_tokens_in = 0
        self._finops_tokens_out = 0
        self._executed_queries: list[str] = []
        self._serper_time_ms: int = 0
        self._observed_serper_urls: dict[str, str] = {}
        self._observed_serper_thumbnails: dict[str, str] = {}
        self._filtered_directory_urls_count: int = 0

    def reset_api_metrics(self) -> None:
        self._api_metrics_buffer = []
        self._observed_serper_urls = {}
        self._observed_serper_thumbnails = {}
        self._filtered_directory_urls_count = 0

    def drain_api_metrics(self) -> list[str]:
        lines = list(self._api_metrics_buffer or [])
        self._api_metrics_buffer = []
        return lines

    def analyze(
        self,
        forensic_report: ForensicReport | None,
        object_description: str,
        context_notes: str,
        web_market_context: str,
        case_id: str,
        prior_market_report: dict | None = None,
        expert_resolution_directive: str = "",
        user_email: str | None = None,
        expert_entries: list | None = None,
        forensic_handoff: dict | None = None,
        lens_visual_matches: list[dict] | None = None,
        evidence_image_paths: list[str] | None = None,
    ) -> MarketValuationReport | None:
        t0 = time.perf_counter()
        self._tool_calls_count = 0
        self._tool_calls_with_results = 0
        self._finops_tokens_in = 0
        self._finops_tokens_out = 0
        self._executed_queries = []
        self._serper_time_ms = 0
        self._observed_serper_urls = {}
        self._observed_serper_thumbnails = {}
        self._filtered_directory_urls_count = 0
        resolved_email = (user_email or "").strip() or None
        if not resolved_email and isinstance(prior_market_report, dict):
            resolved_email = (prior_market_report.get("user_email") or "").strip() or None
        if not resolved_email:
            resolved_email = get_current_user_email()
        precedents: list = []
        internal_seed: list[MarketComparable] = []

        try:
            handoff = forensic_handoff if isinstance(forensic_handoff, dict) and forensic_handoff else (
                build_forensic_to_market_handoff(
                    forensic_report,
                    expert_entries=expert_entries,
                )
            )
            query = self._build_rag_query(handoff, object_description)
            _market_log("[MERCADO] Consultando memoria vectorial de galería (pgvector)…")
            precedents = search_similar_cases(
                query,
                limit=3,
                exclude_case_id=case_id,
                min_similarity=0.72,
                taxonomy_key=(handoff.get("taxonomy_key") or None),
                only_completed=True,
            )
            if precedents:
                _market_log(f"[MERCADO] {len(precedents)} precedente(s) interno(s) recuperado(s).")
            else:
                _market_log("[MERCADO] Sin precedentes internos (galería vacía o RAG no disponible).")

            internal_seed = self._precedents_to_comparables(precedents)
            if self.client is None:
                return self._fallback_report(internal_seed, web_market_context)

            self.reset_api_metrics()
            self._register_context_urls(web_market_context)
            lens_block = self._register_lens_matches(lens_visual_matches)
            resolution_header = ""
            if (expert_resolution_directive or "").strip():
                resolution_header = f"{expert_resolution_directive.strip()}\n\n"
            system = (
            f"{resolution_header}"
            "Eres el analista de mercado senior de Curiosities Hunter. Sintetiza valoración estructurada "
            "combinando precedentes internos reales (galería CH) y señales web externas. "
            "Devuelve SOLO JSON válido MarketValuationReport. "
            "confidence_score debe ser un entero entre 0 y 100 (ej. 75), nunca una fracción 0.0–1.0 (nunca 0.75). "
            "HERRAMIENTA WEB EN VIVO: Dispones de la función `search_live_auction_records(query)`. "
            "Si el contexto mercado web está vacío ('—') o carece de precios rematados reales, DEBES invocar "
            "`search_live_auction_records` (máximo 2 o 3 consultas cortas de palabras clave estilo Google, "
            "nunca preguntas largas) ANTES de redactar el JSON final. "
            "internal_precedents_used debe basarse en los precedentes internos suministrados (source='CH_GALLERY'). "
            "external_comparables en señales web/catálogo. Si no hay precedentes internos, deja la lista vacía sin error.\n\n"
            f"{MARKET_COMPARABLE_STRUCTURE_DIRECTIVE}\n\n"
            f"{MODO_AUDITOR_MARKET_DIRECTIVE}\n\n"
            f"{MARKET_JSON_PROSE_DIRECTIVE}\n\n"
            f"{PRECEDENTS_NATURAL_LANGUAGE_DIRECTIVE}\n\n"
            f"{WEB_RAG_QUALITY_DIRECTIVE}\n\n"
            f"{MARKET_CASCADE_STRATEGY_DIRECTIVE}\n\n"
            f"{MARKET_PRICE_ANCHOR_DIRECTIVE}\n\n"
            f"{MARKET_HONESTY_AND_COVERAGE_DIRECTIVE}\n\n"
            f"{MARKET_FORENSIC_HYPOTHESIS_ALIGNMENT_DIRECTIVE}\n\n"
            f"{MARKET_QUOTED_GEM_ASSETS_FORMULA_DIRECTIVE}\n\n"
            f"{STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE}\n\n"
            f"{GLOBAL_AUDIT_TRAIL_JSON_HINT}"
            )
            precedents_prompt = self._precedents_for_prompt(precedents)
            prior_anchor = ""
            if isinstance(prior_market_report, dict) and prior_market_report:
                prior_anchor = (
                    "\nBanda de valoración previa del expediente (mantener si comparables débiles):\n"
                    f"- Bajo: {prior_market_report.get('estimated_value_low', '—')}\n"
                    f"- Alto: {prior_market_report.get('estimated_value_high', '—')}\n"
                    f"- Techo adquisición: {prior_market_report.get('recommended_acquisition_ceiling', '—')}\n"
                )
            prompt = (
                f"Caso activo: {case_id}\n"
                f"Descripción: {object_description}\n"
                f"Notas del usuario:\n{context_notes or '—'}\n\n"
                f"Paquete forense para tasación:\n{json.dumps(handoff, ensure_ascii=False)}\n\n"
                f"Precedentes internos recuperados (usar solo para razonar; no citar IDs ni similitudes numéricas al usuario):\n"
                f"{json.dumps(precedents_prompt, ensure_ascii=False, indent=2)}\n\n"
                f"Contexto mercado web (ya filtrado; no cites buscadores ni traductores):\n"
                f"{web_market_context or '—'}\n\n"
                f"Comparables internos semilla:\n{json.dumps([c.model_dump() for c in internal_seed], ensure_ascii=False)}"
                f"{prior_anchor}"
                f"{lens_block}"
            )

            search_tool = self._wrap_search_tool(case_id, resolved_email)
            raw = self._generate_json(
                system,
                prompt,
                search_tool=search_tool,
                case_id=case_id,
                user_email=resolved_email,
            )
            if not raw:
                return self._fallback_report(internal_seed, web_market_context)

            report = MarketValuationReport.model_validate(json.loads(_strip_json_fence(raw)))
            report = self._finalize_priced_report(
                report,
                handoff if isinstance(handoff, dict) else {},
                case_id=case_id,
                user_email=resolved_email,
                lens_visual_matches=lens_visual_matches,
                evidence_image_paths=evidence_image_paths,
                search_tool=search_tool,
            )
            if self._api_metrics_buffer:
                trail = append_api_metrics_lines(report.global_audit_trail, list(self._api_metrics_buffer))
                report = report.model_copy(update={"global_audit_trail": trail})
                self._api_metrics_buffer = []
            return report
        except ValidationError as exc:
            from utils.user_notify import notify_ai_error

            notify_ai_error(f"Validación MarketValuationReport: {exc}")
            _market_log(f"[MERCADO] Pydantic inválido: {exc}")
            create_system_alert(
                alert_type="LOGICAL_CONFLICT",
                severity="medium",
                message=f"MarketValuationReport inválido tras inferencia: {exc}",
                case_id=case_id,
                user_email=resolved_email,
                metadata_json={"error_trace": str(exc)},
            )
            return self._fallback_report(internal_seed, web_market_context)
        except json.JSONDecodeError as exc:
            _market_log(f"[MERCADO] JSON inválido: {exc}")
            create_system_alert(
                alert_type="LOGICAL_CONFLICT",
                severity="medium",
                message=f"JSON inválido en tasación: {exc}",
                case_id=case_id,
                user_email=resolved_email,
                metadata_json={"error_trace": str(exc)},
            )
            return self._fallback_report(internal_seed, web_market_context)
        finally:
            self._record_finops_metric(t0, case_id, resolved_email)
            self._maybe_knowledge_gap_alert(
                case_id,
                resolved_email,
                precedents,
                web_market_context,
            )

    def _register_lens_matches(self, matches: list[dict] | None) -> str:
        lines: list[str] = []
        for match in matches or []:
            if not isinstance(match, dict):
                continue
            url = str(match.get("url") or "").strip()
            if url:
                self._remember_observed_url(url, overwrite=False)
            title = str(match.get("title") or "").strip()
            if not title and not url:
                continue
            source = str(match.get("source") or "Google Lens").strip()
            price = str(match.get("price_raw") or "").strip()
            lines.append(f"- {title or 'Sin título'} | {source} | {price or 'sin precio'} | {url}")
        if not lines:
            return ""
        return (
            "\n\nCandidatos visuales de Google Lens. Suelen ser anuncios activos (Nivel 3) "
            "y quedan sujetos al descuento de liquidez; no los trates como remate vendido "
            "salvo confirmación explícita de cierre:\n"
            + "\n".join(lines[:8])
        )

    def _apply_price_type_guards(self, report: MarketValuationReport) -> MarketValuationReport:
        cleaned = []
        trail = list(report.global_audit_trail or [])
        for comp in report.external_comparables or []:
            updated, note = enforce_comparable_price_type(comp)
            cleaned.append(updated)
            if note and note not in trail:
                trail.append(note)
        return report.model_copy(update={"external_comparables": cleaned, "global_audit_trail": trail})

    def _run_existence_pivot(self, handoff: dict) -> str:
        query = _existence_pivot_query(handoff)
        if not query:
            return ""
        text, links = search_documentary_archive(query)
        for link in links:
            self._remember_observed_url(link, overwrite=True)
        excerpt = " ".join(str(text or "").split())[:280]
        return f"[EXISTENCE_PIVOT] Consulta documental: {query}. Resultado: {excerpt or 'sin texto'}"

    def _visual_mismatch_rejection_summary(self, comparables: list[MarketComparable]) -> str:
        lines: list[str] = []
        for comp in comparables or []:
            if str(comp.visual_verdict or "").strip().upper() != "VISUAL_MISMATCH":
                continue
            title = str(comp.title or comp.url or "Comparable").strip()
            reason = str(
                comp.visual_audit_note or comp.what_differs or ""
            ).strip()
            lines.append(f"- {title}: {reason or 'descarte visual'}")
        return "\n".join(lines[:12]) if lines else "- Sin detalle de rechazo"

    def _merge_audit_trail_prefixes(
        self,
        primary: list[str],
        secondary: list[str],
        prefixes: tuple[str, ...],
    ) -> list[str]:
        merged = list(primary)
        seen = set(merged)
        for line in secondary:
            text = str(line or "").strip()
            if not text or not any(text.startswith(prefix) for prefix in prefixes):
                continue
            if text not in seen:
                merged.append(text)
                seen.add(text)
        return merged

    def _run_visual_mismatch_rescue(
        self,
        report: MarketValuationReport,
        handoff: dict,
        *,
        search_tool,
        case_id: str,
        user_email: str | None,
        lens_visual_matches: list[dict] | None,
        evidence_image_paths: list[str] | None,
    ) -> MarketValuationReport:
        rejection_summary = self._visual_mismatch_rejection_summary(
            list(report.external_comparables or [])
        )
        system = (
            "Eres el analista de mercado senior de Curiosities Hunter. "
            "La primera ronda de comparables externos fue rechazada por el Juez Visual. "
            "Ejecuta UNA sola ronda de búsqueda web con `search_live_auction_records` (máximo 2 consultas) "
            "para hallar lotes o anuncios que eviten exactamente esos errores (forma, material, "
            "completitud del conjunto, perfil correcto frente a lote mixto). "
            "Devuelve SOLO JSON válido MarketValuationReport con external_comparables renovados. "
            "No reutilices URLs ya rechazadas. "
            "Anclaje estricto de marca/fabricante: todas las consultas en search_live_auction_records "
            "y todos los lotes en external_comparables deben ser obligatoriamente de la misma "
            "marca/manufactura del paquete forense; PROHIBIDO incluir firmas competidoras aunque "
            "compartan forma. "
            "Exclusión negativa de modelos ya rechazados: si MOTIVOS DE RECHAZO VISUAL señalan "
            "modelos o variantes concretas (p. ej. Rollagas, Unique, Ados), usa operadores negativos "
            "(-Rollagas -Unique) en las consultas de rescate junto con rasgos distintivos del expediente "
            "(silueta, perfil, mecanismo, material).\n\n"
            f"{MARKET_COMPARABLE_STRUCTURE_DIRECTIVE}\n\n"
            f"{STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE}\n\n"
            f"{GLOBAL_AUDIT_TRAIL_JSON_HINT}"
        )
        prompt = (
            f"Caso activo: {case_id}\n"
            f"Paquete forense:\n{json.dumps(handoff, ensure_ascii=False)}\n\n"
            f"MOTIVOS DE RECHAZO VISUAL (evitar):\n{rejection_summary}\n\n"
            f"Informe previo (referencia, sustituye external_comparables):\n"
            f"{json.dumps(report.model_dump(), ensure_ascii=False)}"
        )
        raw = self._generate_json(
            system,
            prompt,
            search_tool=search_tool,
            case_id=case_id,
            user_email=user_email,
            use_tools=True,
        )
        if not raw:
            raise ValueError("rescate visual sin JSON")
        rescue_report = MarketValuationReport.model_validate(json.loads(_strip_json_fence(raw)))
        rescue_report = self._sanitize_comparable_urls(rescue_report)
        rescue_report = self._apply_price_type_guards(rescue_report)
        rescue_judged, rescue_visual_lines = run_visual_judge(
            list(rescue_report.external_comparables or []),
            evidence_image_paths=evidence_image_paths,
            lens_visual_matches=lens_visual_matches,
            observed_urls=self._observed_serper_urls,
            handoff=handoff,
            client=self.client,
            model_name=self.model_name,
            case_id=case_id,
            user_email=user_email,
            serper_thumbnails=self._observed_serper_thumbnails,
        )
        rescue_anchor = compute_statistical_anchor(rescue_judged)
        trail = list(report.global_audit_trail or [])
        for line in rescue_visual_lines:
            if line not in trail:
                trail.append(line)
        prefix_merge = self._merge_audit_trail_prefixes(
            trail,
            list(rescue_report.global_audit_trail or []),
            ("[VISUAL_JUDGE]", "[URL_GUARD]", "[PRICE_TYPE_GUARD]"),
        )
        if int(rescue_anchor.get("valid_count") or 0) > 0:
            valid_n = int(rescue_anchor["valid_count"])
            prefix_merge.append(
                f"[VISUAL_RESCUE] Ronda de rescate visual completada: {valid_n} comparable(s) válidos recuperados."
            )
            adopted = rescue_report.model_copy(
                update={
                    "external_comparables": rescue_judged,
                    "global_audit_trail": prefix_merge,
                }
            )
            return adopted
        prefix_merge.append(
            "[VISUAL_RESCUE] Ronda de rescate visual ejecutada sin nuevos comparables válidos."
        )
        return report.model_copy(update={"global_audit_trail": prefix_merge})

    def _self_audit_report(
        self,
        report: MarketValuationReport,
        anchor: dict,
        red_flags: list[str],
        existence_note: str,
        handoff: dict,
        *,
        case_id: str,
        user_email: str | None,
    ) -> MarketValuationReport:
        system = (
            "Eres el tasador revisando tu propio JSON de MarketValuationReport. "
            "Devuelve SOLO JSON válido, sin herramientas. "
            "Dos salidas válidas: "
            "(a) Autocorregir estimated_value_low, estimated_value_high, recommended_acquisition_ceiling, "
            "market_coverage_status, pricing_rationale e investment_verdict para alinearlos con los comparables "
            "netos en EUR. No contradigas el valor de lote con una multiplicación lineal de piezas sueltas. "
            "(b) Mantener una prima solo si el paquete forense aporta evidencia física concreta "
            "(punzón, serial, metal noble o gema identificada). Déjala explícita en pricing_rationale "
            "y asume que la confianza quedará limitada por el techo determinista. "
            "No inventes URLs: copia url solo si ya estaba en el JSON. "
            "No añadas ni sustituyas elementos en external_comparables que no estuvieran ya en reporte_actual."
        )
        prompt = json.dumps(
            {
                "reporte_actual": report.model_dump(),
                "ancla_eur": anchor,
                "banderas_rojas": red_flags,
                "pivote_existencia": existence_note,
                "forense": handoff,
            },
            ensure_ascii=False,
        )
        try:
            raw = self._generate_json(
                system,
                prompt,
                search_tool=None,
                case_id=case_id,
                user_email=user_email,
                use_tools=False,
            )
            if not raw:
                return report
            revised = MarketValuationReport.model_validate(json.loads(_strip_json_fence(raw)))
        except Exception as exc:
            _market_log(f"[MERCADO] Auto-revisión descartada: {exc}")
            return report
        revised = self._sanitize_comparable_urls(revised)
        revised = self._apply_price_type_guards(revised)
        revised = self._restore_visual_judgement(revised, report.external_comparables)
        trail = list(revised.global_audit_trail or [])
        for line in report.global_audit_trail or []:
            if line.startswith((
                "[URL_GUARD]",
                "[PRICE_TYPE_GUARD]",
                "[EXISTENCE_PIVOT]",
                "[VISUAL_JUDGE]",
                "[DEAD_LINK]",
                "[PRICE_SYNC]",
            )) and line not in trail:
                trail.append(line)
        trail.append("[SELF_AUDIT] Auto-revisión ejecutada sobre la banda y la cobertura de mercado.")
        return revised.model_copy(update={"global_audit_trail": trail})

    def _finalize_priced_report(
        self,
        report: MarketValuationReport,
        handoff: dict,
        *,
        case_id: str,
        user_email: str | None,
        lens_visual_matches: list[dict] | None = None,
        evidence_image_paths: list[str] | None = None,
        search_tool=None,
    ) -> MarketValuationReport:
        report = self._sanitize_comparable_urls(report)
        report = self._apply_price_type_guards(report)
        if self._filtered_directory_urls_count > 0:
            trail = list(report.global_audit_trail or [])
            filter_line = (
                "[URL_FILTER] Descartadas "
                f"{self._filtered_directory_urls_count} URLs de categoría/directorio antes de la tasación."
            )
            if filter_line not in trail:
                trail.append(filter_line)
            report = report.model_copy(update={"global_audit_trail": trail})
        judged, visual_lines = run_visual_judge(
            list(report.external_comparables or []),
            evidence_image_paths=evidence_image_paths,
            lens_visual_matches=lens_visual_matches,
            observed_urls=self._observed_serper_urls,
            handoff=handoff,
            client=self.client,
            model_name=self.model_name,
            case_id=case_id,
            user_email=user_email,
            serper_thumbnails=self._observed_serper_thumbnails,
        )
        trail = list(report.global_audit_trail or [])
        for line in visual_lines:
            if line not in trail:
                trail.append(line)
        report = report.model_copy(update={"external_comparables": judged, "global_audit_trail": trail})
        preliminary = compute_statistical_anchor(report.external_comparables)
        mismatch_present = any(
            str(comp.visual_verdict or "").strip().upper() == "VISUAL_MISMATCH"
            for comp in report.external_comparables or []
        )
        if (
            int(preliminary.get("valid_count") or 0) == 0
            and mismatch_present
            and search_tool is not None
            and self.client is not None
        ):
            try:
                report = self._run_visual_mismatch_rescue(
                    report,
                    handoff,
                    search_tool=search_tool,
                    case_id=case_id,
                    user_email=user_email,
                    lens_visual_matches=lens_visual_matches,
                    evidence_image_paths=evidence_image_paths,
                )
            except Exception as exc:
                _market_log(f"[MERCADO] Rescate visual omitido: {exc}")
                fail_trail = list(report.global_audit_trail or [])
                rescue_fail = (
                    "[VISUAL_RESCUE] Ronda de rescate visual ejecutada sin nuevos comparables válidos."
                )
                if rescue_fail not in fail_trail:
                    fail_trail.append(rescue_fail)
                report = report.model_copy(update={"global_audit_trail": fail_trail})
        preliminary = compute_statistical_anchor(report.external_comparables)
        existence_note = ""
        if preliminary["exact_count"] == 0 and preliminary["close_count"] == 0:
            existence_note = self._run_existence_pivot(handoff)
            if existence_note:
                trail = list(report.global_audit_trail or [])
                trail.append(existence_note)
                report = report.model_copy(update={"global_audit_trail": trail})
        anchor = compute_statistical_anchor(report.external_comparables)
        red_flags = detect_valuation_red_flags(
            report,
            anchor,
            has_intrinsic_floor=_has_intrinsic_value_floor(handoff),
        )
        if red_flags or existence_note:
            report = self._self_audit_report(
                report,
                anchor,
                red_flags,
                existence_note,
                handoff,
                case_id=case_id,
                user_email=user_email,
            )
        anchor = compute_statistical_anchor(report.external_comparables)
        current = int(report.confidence_score or 0)
        cap = int(anchor["confidence_cap"])
        if current > cap:
            trail = list(report.global_audit_trail or [])
            trail.append(
                f"[CONFIDENCE_CAP] Confianza {current} limitada a {cap} "
                f"por evidencia real (exactos={anchor['exact_count']}, "
                f"variantes={anchor['close_count']}, válidos={anchor['valid_count']})."
            )
            report = report.model_copy(update={"confidence_score": cap, "global_audit_trail": trail})
        return report

    def _restore_visual_judgement(
        self,
        revised: MarketValuationReport,
        judged: list[MarketComparable],
    ) -> MarketValuationReport:
        judged_list = list(judged or [])
        if not judged_list:
            return revised

        prior_by_url: dict[str, MarketComparable] = {}
        prior_by_title: dict[str, MarketComparable] = {}
        for comp in judged_list:
            url_key = _normalize_url_key(comp.url)
            title_key = (comp.title or "").strip().casefold()
            if url_key:
                prior_by_url[url_key] = comp
            if title_key:
                prior_by_title[title_key] = comp

        def _judged_match(comp: MarketComparable) -> MarketComparable | None:
            url_key = _normalize_url_key(comp.url)
            title_key = (comp.title or "").strip().casefold()
            if url_key and url_key in prior_by_url:
                return prior_by_url[url_key]
            if title_key and title_key in prior_by_title:
                return prior_by_title[title_key]
            return None

        restored: list[MarketComparable] = []
        dropped = 0
        for comp in revised.external_comparables or []:
            prior = _judged_match(comp)
            if prior is None:
                dropped += 1
                continue
            update = {
                "thumbnail_url": prior.thumbnail_url,
                "visual_verdict": prior.visual_verdict,
                "visual_audit_note": prior.visual_audit_note,
                "visual_completeness_mismatch": prior.visual_completeness_mismatch,
            }
            if prior.visual_verdict in {"EXACT_VISUAL", "VISUAL_MISMATCH"}:
                update["match_tier"] = prior.match_tier
            elif str(prior.visual_verdict or "").strip().upper() == "SIMILAR_VISUAL":
                if str(comp.match_tier or "").strip().upper() == "EXACT_MATCH":
                    prior_tier = str(prior.match_tier or "").strip().upper()
                    update["match_tier"] = (
                        prior.match_tier if prior_tier != "EXACT_MATCH" else "CLOSE_VARIANT"
                    )
            if prior.visual_verdict == "VISUAL_MISMATCH" or prior.visual_completeness_mismatch:
                update["what_differs"] = prior.what_differs
            if "enlace original inaccesible o expirado" in (prior.what_differs or "").casefold():
                update["url"] = ""
                update["thumbnail_url"] = ""
                update["visual_verdict"] = "UNVERIFIED"
                update["match_tier"] = "INSUFFICIENT_DATA"
                update["what_differs"] = prior.what_differs
            restored.append(comp.model_copy(update=update))

        trail = list(revised.global_audit_trail or [])
        if dropped:
            drop_line = (
                "[SELF_AUDIT] Descartado comparable no auditado visualmente tras auto-revisión."
            )
            if drop_line not in trail:
                trail.append(drop_line)
        return revised.model_copy(update={"external_comparables": restored, "global_audit_trail": trail})

    def _remember_observed_url(self, url: str, *, overwrite: bool = False) -> None:
        canonical = str(url or "").strip().rstrip(".,);")
        key = _normalize_url_key(canonical)
        if not key:
            return
        if overwrite or key not in self._observed_serper_urls:
            self._observed_serper_urls[key] = canonical

    def _register_context_urls(self, web_market_context: str) -> None:
        for match in _HTTP_URL_RE.findall(str(web_market_context or "")):
            self._remember_observed_url(match, overwrite=False)

    def _sanitize_comparable_urls(self, report: MarketValuationReport) -> MarketValuationReport:
        cleaned = []
        trail = list(report.global_audit_trail or [])
        for comp in report.external_comparables or []:
            url = str(comp.url or "").strip()
            if not url:
                cleaned.append(comp)
                continue
            key = _normalize_url_key(url)
            canonical = self._observed_serper_urls.get(key) if key else None
            if canonical:
                cleaned.append(comp.model_copy(update={"url": canonical}))
                continue
            cleaned.append(comp.model_copy(update={"url": ""}))
            trail.append(
                f"[URL_GUARD] Enlace descartado por no coincidir con resultados reales de Serper: {url}"
            )
        return report.model_copy(update={"external_comparables": cleaned, "global_audit_trail": trail})

    def _wrap_search_tool(self, case_id: str, user_email: str | None):
        def search_tool_bound(query: str) -> str:
            self._tool_calls_count += 1
            q = (query or "").strip()
            if q:
                self._executed_queries.append(q)
            try:
                t_serper = time.perf_counter()
                result, links, thumbnails, filtered_count = _search_live_auction_records_structured(query)
                self._serper_time_ms += int((time.perf_counter() - t_serper) * 1000)
                self._filtered_directory_urls_count += filtered_count
                for key, thumb in (thumbnails or {}).items():
                    if key and thumb:
                        self._observed_serper_thumbnails[key] = thumb
                for link in links:
                    self._remember_observed_url(link, overwrite=True)
            except Exception as exc:
                create_system_alert(
                    alert_type="TOOL_CALL_ERROR",
                    severity="high",
                    message=f"Excepción en search_live_auction_records: {exc}",
                    case_id=case_id,
                    user_email=user_email,
                    metadata_json={"query": query},
                )
                return f"Error de conexión en búsqueda web: {exc}"

            if "SERPER_API_KEY no encontrada" in result or result.startswith("Error de conexión"):
                create_system_alert(
                    alert_type="TOOL_CALL_ERROR",
                    severity="high",
                    message=result[:1000],
                    case_id=case_id,
                    user_email=user_email,
                    metadata_json={"query": query},
                )
            elif result.startswith("Resultados web:"):
                self._tool_calls_with_results += 1
            return result

        search_tool_bound.__name__ = search_live_auction_records.__name__
        search_tool_bound.__doc__ = search_live_auction_records.__doc__
        return search_tool_bound

    def _record_finops_metric(
        self,
        t0: float,
        case_id: str,
        user_email: str | None,
    ) -> None:
        execution_time_ms = int((time.perf_counter() - t0) * 1000)
        log_finops_metric(
            agent_name="Tasador",
            provider="gemini",
            operation_type="llm_text",
            tokens_in=self._finops_tokens_in,
            tokens_out=self._finops_tokens_out,
            tool_calls_count=self._tool_calls_count,
            execution_time_ms=execution_time_ms,
            case_id=case_id,
            user_email=user_email,
            model_name=self.model_name,
        )
        executed_queries = list(self._executed_queries or [])
        if executed_queries:
            log_finops_metric(
                agent_name="Tasador",
                provider="serper",
                operation_type="web_search",
                credits_used=len(executed_queries),
                execution_time_ms=self._serper_time_ms,
                case_id=case_id,
                user_email=user_email,
            )

    def _maybe_knowledge_gap_alert(
        self,
        case_id: str,
        user_email: str | None,
        precedents: list,
        web_market_context: str,
    ) -> None:
        if not precedents and self._tool_calls_with_results == 0 and (
            self._tool_calls_count > 0 or _web_market_context_empty(web_market_context)
        ):
            create_system_alert(
                alert_type="KNOWLEDGE_GAP",
                severity="medium",
                message=(
                    "Tasador sin precedentes internos ni resultados web útiles en búsquedas en vivo."
                ),
                case_id=case_id,
                user_email=user_email,
                metadata_json={
                    "tool_calls_count": self._tool_calls_count,
                    "web_context_empty": _web_market_context_empty(web_market_context),
                },
            )

    def _capture_usage_from_response(self, response) -> None:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        prompt_count = getattr(meta, "prompt_token_count", None)
        candidates_count = getattr(meta, "candidates_token_count", None)
        if prompt_count is not None:
            self._finops_tokens_in = int(prompt_count)
        if candidates_count is not None:
            self._finops_tokens_out = int(candidates_count)

    def _build_rag_query(self, handoff: dict, object_description: str) -> str:
        payload = handoff if isinstance(handoff, dict) else {}
        materials = payload.get("materials") or []
        if isinstance(materials, list):
            materials_text = ", ".join(str(item).strip() for item in materials if str(item).strip())
        else:
            materials_text = str(materials or "").strip()
        lines = [
            str(payload.get("suggested_title") or "").strip() or object_description,
            str(payload.get("category_name") or "").strip(),
            str(payload.get("item_type") or "").strip(),
            materials_text,
            str(payload.get("purity_or_grade") or "").strip(),
            str(payload.get("technical_summary") or "").strip(),
        ]
        for fact in list(payload.get("resolved_expert_facts") or [])[:4]:
            if not isinstance(fact, dict):
                continue
            answer = str(fact.get("respuesta") or "").strip()
            if answer:
                lines.append(answer[:180])
        return "\n".join(part for part in lines if part)

    def _clean_precedent_text(self, raw: str) -> str:
        text = str(raw or "")
        text = re.sub(r"[⚠️📌🔬⚖️💎🏛️💰📊🧭🛡️✨⏳⚡💬🔄🎯📈🔎📋🌡️📝💶]", "", text)
        text = re.sub(r"(?m)^#{1,6}\s*", "", text)
        text = text.replace("**", "")
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _precedent_text_usable(self, raw: str) -> bool:
        folded = str(raw or "").strip().casefold()
        if not folded:
            return False
        head = folded[:180]
        if head.startswith("alertas de excepci") or "alertas de excepci" in head:
            return False
        if any(
            token in folded
            for token in (
                "none - none",
                "none – none",
                "pendiente - pendiente",
                "pendiente – pendiente",
                "sin archivar",
                "consultar banda en dictamen",
            )
        ):
            return False
        return bool(self._clean_precedent_text(raw))

    def _precedents_for_prompt(self, precedents: list[dict]) -> list[dict]:
        rows: list[dict] = []
        for row in precedents or []:
            summary = (row.get("summary_text") or row.get("dictamen_excerpt") or row.get("title") or "").strip()
            if not self._precedent_text_usable(summary):
                continue
            cleaned = self._clean_precedent_text(summary)
            if not cleaned:
                continue
            rows.append({"summary": cleaned[:600]})
        return rows

    def _precedents_to_comparables(self, precedents: list[dict]) -> list[MarketComparable]:
        comparables: list[MarketComparable] = []
        for row in precedents or []:
            summary = (row.get("summary_text") or row.get("dictamen_excerpt") or "").strip()
            title = (row.get("title") or "").strip()
            if not self._precedent_text_usable(summary) and not self._precedent_text_usable(title):
                continue
            cleaned = self._clean_precedent_text(summary)
            clean_title = self._clean_precedent_text(title) or "Pieza similar en galería CH"
            if not cleaned:
                continue
            comparables.append(
                MarketComparable(
                    source="CH_GALLERY",
                    title=clean_title,
                    price_estimate="",
                    similarity_or_relevance="Precedente interno de la misma familia, con extracto ya saneado.",
                    notes=cleaned[:500],
                )
            )
        return comparables

    def _fallback_report(
        self,
        internal_seed: list[MarketComparable],
        web_market_context: str,
    ) -> MarketValuationReport:
        return MarketValuationReport(
            estimated_value_low="Pendiente",
            estimated_value_high="Pendiente",
            recommended_acquisition_ceiling="Pendiente",
            currency="EUR",
            demand_trend="Sin inferencia automática",
            internal_precedents_used=internal_seed,
            external_comparables=[],
            pricing_rationale=(web_market_context or "Sin síntesis LLM; usar dictamen legado.")[:1500],
        )

    def _generate_json(
        self,
        system_instruction: str,
        prompt: str,
        search_tool=search_live_auction_records,
        case_id: str | None = None,
        user_email: str | None = None,
        use_tools: bool = True,
    ) -> str | None:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                config_kwargs = {
                    "system_instruction": system_instruction,
                    "temperature": 0.2,
                }
                if use_tools and search_tool is not None:
                    config_kwargs["tools"] = [search_tool]
                    _market_log("[MERCADO] Iniciando razonamiento de tasación (Tool Calling habilitado)...")
                else:
                    _market_log("[MERCADO] Auto-revisión de tasación (sin herramientas)...")
                chat = self.client.chats.create(
                    model=self.model_name,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                response = chat.send_message(prompt)
                self._capture_usage_from_response(response)
                metric_line = api_metrics_line_from_response(response)
                if metric_line:
                    self._api_metrics_buffer.append(metric_line)
                return (response.text or "").strip()
            except Exception as exc:
                last_exc = exc
                _market_log(f"[MERCADO] Inferencia intento {attempt + 1}: {exc}")
                transient = _is_gemini_transient_error(exc)
                if transient and attempt < 2:
                    time.sleep(_GEMINI_RETRY_DELAYS_SEC[attempt])
                    continue
                create_system_alert(
                    alert_type="FINOPS_TIMEOUT",
                    severity="high",
                    message=f"Error Gemini en Tasador: {exc}",
                    case_id=case_id,
                    user_email=user_email,
                    metadata_json={"error_trace": str(exc)},
                )
                raise GeminiAPIError(str(exc)) from exc
        if last_exc is not None:
            raise GeminiAPIError(str(last_exc)) from last_exc
        return None