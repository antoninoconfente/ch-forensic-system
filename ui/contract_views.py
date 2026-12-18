"""Vistas de expediente gobernadas por ForensicReport y MarketValuationReport."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlsplit

from nicegui import ui

from agents.handoff import extract_forensic_domain_fields
from agents.schemas import format_valuation_amount, format_valuation_band

_FORENSIC_MARKERS = (
    "suggested_title",
    "technical_summary",
    "expert_requests",
    "category_name",
    "detalles_especificos",
)
_SERIAL_LABELS = (
    ("serial_number_raw", "Número de serie"),
    ("serial_format_analysis", "Formato"),
    ("serial_dating_inference", "Datación"),
    ("serial_authenticity_impact", "Impacto en autenticidad"),
)
_DIMENSION_LABELS = (
    ("length", "largo"),
    ("width", "ancho"),
    ("height", "alto"),
    ("diameter", "Ø"),
)
_MATCH_TIER_LABELS = {
    "EXACT_MATCH": "Coincidencia exacta",
    "CLOSE_VARIANT": "Variante cercana",
    "CATEGORY_PROXY": "Referencia de categoría",
    "INSUFFICIENT_DATA": "Datos insuficientes",
}
_PRICE_TYPE_LABELS = {
    "sold_auction": "Remate vendido",
    "active_listing": "Anuncio activo",
    "catalog_estimate": "Estimación de catálogo",
}
_VISUAL_VERDICT_LABELS = {
    "EXACT_VISUAL": "Visual exacto",
    "SIMILAR_VISUAL": "Visual similar",
    "VISUAL_MISMATCH": "Descartado visualmente",
    "UNVERIFIED": "Sin verificación visual",
}
_LOT_FORMAT_LABELS = {
    "single_item": "Pieza suelta",
    "complete_set": "Conjunto completo",
    "incomplete_set": "Conjunto incompleto",
    "mixed_lot": "Lote mixto",
}
_COVERAGE_LABELS = {
    "direct_comparables": "Comparables directos",
    "close_variants_only": "Solo variantes cercanas",
    "archive_rarity_candidate": "Candidato a rareza de archivo",
    "fantasy_or_anomaly_risk": "Riesgo de fantasía o anomalía",
    "unindexed_vintage": "Vintage sin índice",
}


def _as_dict(value: Any) -> dict:
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        return dumped if isinstance(dumped, dict) else {}
    return dict(value) if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    text = str(value or "").strip()
    if text.casefold() in {"none", "null", "n/a"}:
        return ""
    return text


def _has_value(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def forensic_contract_ready(forensic_report: Any) -> bool:
    data = _as_dict(forensic_report)
    return bool(data) and any(key in data for key in _FORENSIC_MARKERS)


def market_contract_ready(market_report: Any) -> bool:
    data = _as_dict(market_report)
    if not data:
        return False
    if any(
        _has_value(data.get(key))
        for key in (
            "estimated_value_low",
            "estimated_value_high",
            "valuation_low",
            "valuation_high",
            "pricing_rationale",
            "investment_verdict",
            "recommended_acquisition_ceiling",
            "acquisition_ceiling",
        )
    ):
        return True
    return any(
        isinstance(data.get(key), list) and bool(data.get(key))
        for key in ("external_comparables", "internal_precedents_used")
    )


def logistics_contract_ready(report: Any) -> bool:
    data = _as_dict(report)
    if not data:
        return False
    if any(_text(data.get(key)) for key in ("hs_code_estimate", "recommended_primary_hub", "net_margin_rationale")):
        return True
    routes = data.get("route_comparison")
    alerts = data.get("regulatory_alerts")
    return bool(routes) or bool(alerts) or bool(data.get("cites_or_restricted_materials"))


_CONTAMINATED_PRECEDENT_MARKERS = (
    "expediente exp-ch-",
    "none - none",
    "none – none",
    "pendiente - pendiente",
    "pendiente – pendiente",
    "### 1.",
    "alertas de excepción",
    "alertas de excepcion",
    "sin archivar",
    "consultar banda en dictamen histórico",
    "consultar banda en dictamen historico",
)


def _heading(title: str, level: int = 3) -> None:
    tag = "h2" if int(level) == 2 else "h3"
    ui.html(f"<{tag}>{html.escape(title)}</{tag}>")


def _prose(text: str) -> None:
    ui.html(f"<p class='m-0'>{html.escape(text)}</p>")


def _editorial_table(headers: list[str], rows: list[list[str]]) -> None:
    visible = [row for row in rows if any(_text(cell) for cell in row)]
    if not visible or not headers:
        return
    head = "".join(f"<th>{html.escape(header)}</th>" for header in headers)
    body = ""
    for row in visible:
        cells = "".join(f"<td>{html.escape(_text(cell) or '—')}</td>" for cell in row)
        body += f"<tr>{cells}</tr>"
    ui.html(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")


def _spec_table(rows: list[tuple[str, str]]) -> None:
    visible = [(label, value) for label, value in rows if _text(value)]
    if not visible:
        return
    body = "".join(
        "<div class='spec-row'>"
        f"<span class='spec-label'>{html.escape(label)}</span>"
        f"<span class='spec-value'>{html.escape(value)}</span>"
        "</div>"
        for label, value in visible
    )
    ui.html(f"<div class='spec-table w-full'>{body}</div>")


def _bullet_block(title: str, items: list[str], empty: str) -> None:
    _heading(title)
    cleaned = [_text(item) for item in items if _text(item)]
    if not cleaned:
        _prose(empty)
        return
    lis = "".join(f"<li>{html.escape(item)}</li>" for item in cleaned)
    ui.html(f"<ul class='m-0 pl-4'>{lis}</ul>")


def _precedent_is_contaminated(row: dict) -> bool:
    blob = " ".join(
        str(row.get(key) or "")
        for key in ("source", "title", "price_estimate", "similarity_or_relevance", "notes")
    ).casefold()
    return any(marker in blob for marker in _CONTAMINATED_PRECEDENT_MARKERS)


def _format_peso(value: Any) -> str:
    if isinstance(value, bool) or value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        return f"{value:g} g"
    text = _text(value)
    return f"{text} g" if text else ""


def _format_dimensions(dimensions: dict) -> str:
    parts: list[str] = []
    for key, label in _DIMENSION_LABELS:
        raw = dimensions.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            rendered = f"{raw:g}"
        else:
            rendered = _text(raw)
        if not rendered:
            continue
        parts.append(f"{label} {rendered} mm" if key != "diameter" else f"Ø {rendered} mm")
    return ", ".join(parts)


def _market_numbers(report: dict) -> dict[str, Any]:
    low = report.get("estimated_value_low")
    if not _has_value(low):
        low = report.get("valuation_low")
    high = report.get("estimated_value_high")
    if not _has_value(high):
        high = report.get("valuation_high")
    ceiling = report.get("recommended_acquisition_ceiling")
    if not _has_value(ceiling):
        ceiling = report.get("acquisition_ceiling")
    currency = _text(report.get("currency") or report.get("valuation_currency")) or "EUR"
    return {"low": low, "high": high, "ceiling": ceiling, "currency": currency}


def _render_forensic_block(forensic_report: dict) -> None:
    domain = extract_forensic_domain_fields(forensic_report)
    title = _text(forensic_report.get("suggested_title")) or "Ficha pericial"
    _heading("Ficha pericial", level=2)
    ui.html(
        f"<div class='editorial-serif text-xl text-[#141413] leading-snug'>{html.escape(title)}</div>"
    )
    materials = ", ".join(domain.get("materials") or [])
    purity = _text(forensic_report.get("purity_or_grade"))
    if materials and purity:
        materials = f"{materials} (pureza: {purity})"
    elif purity:
        materials = f"Pureza: {purity}"
    category = _text(forensic_report.get("category_name"))
    item_type = _text(forensic_report.get("item_type"))
    identity = " — ".join(part for part in (category, item_type) if part)
    peso = _format_peso(forensic_report.get("peso_gramos"))
    measures = _format_dimensions(domain.get("dimensions_mm") or {})
    weight_line = " / ".join(part for part in (peso, measures) if part)
    serial = domain.get("serial_decoding") or {}
    serial_flag = "Sí" if domain.get("has_factory_serial") else "No"
    serial_raw = _text(serial.get("serial_number_raw"))
    identification = f"Serie o referencia visible: {serial_flag}"
    if serial_raw:
        identification = f"{identification} · {serial_raw}"
    _heading("Especificaciones físicas")
    _editorial_table(
        ["Característica", "Detalle"],
        [
            ["Categoría / tipo", identity],
            ["Materiales y ley", materials],
            ["Peso / medidas", weight_line],
            ["Identificación", identification],
        ],
    )
    _DOC_LABELS = {
        "official_catalog": "CATÁLOGO OFICIAL",
        "museum_archive": "MUSEO / ARCHIVO",
        "pattern_catalog": "CATÁLOGO DE PATRÓN",
        "hallmark_registry": "REGISTRO DE MARCA / PUNZÓN",
    }
    _SCOPE_LABELS = {
        "object_proof": "PRUEBA DE OBJETO / CATÁLOGO",
        "hallmark_proof": "PRUEBA DE PUNZÓN / MARCA",
        "context_reference": "CONTEXTO DOCUMENTAL",
    }
    doc_refs = [
        ref
        for ref in (forensic_report.get("documentary_references") or [])
        if isinstance(ref, dict) and _text(ref.get("url"))
    ]
    search_summary = _text(forensic_report.get("documentary_search_summary"))
    if doc_refs or search_summary:
        _heading("Referencias documentales y catálogo")
        if not doc_refs and search_summary:
            with ui.column().classes("w-full gap-1 px-4 py-3").style(
                "border:1px solid rgba(20,20,19,0.12);background:#F8F6F2"
            ):
                ui.html(
                    "<span class='micro-coord block'>"
                    "CADENA DE CUSTODIA DOCUMENTAL · BÚSQUEDA NEGATIVA"
                    "</span>"
                )
                ui.html(
                    f"<p class='m-0 text-sm text-[#625E57] leading-relaxed'>"
                    f"{html.escape(search_summary)}</p>"
                )
        for ref in doc_refs:
            url = _safe_http_url(_text(ref.get("url")))
            if not url:
                continue
            scope = _text(ref.get("evidence_scope"))
            role_label = _text(ref.get("role_label"))
            label = role_label or _SCOPE_LABELS.get(scope) or _DOC_LABELS.get(
                _text(ref.get("reference_type")), "CATÁLOGO OFICIAL"
            )
            try:
                evidence_tier = int(ref.get("evidence_tier"))
            except (TypeError, ValueError):
                evidence_tier = 0
            source_name = _text(ref.get("source_name"))
            title = _text(ref.get("title")) or source_name or "Referencia documental"
            quote = _text(ref.get("evidence_quote"))
            note = _text(ref.get("verification_note"))
            header_extra = ""
            border = "rgba(20,20,19,0.18)"
            context_note = ""
            if evidence_tier == 2 and "COLECCI" not in label.upper():
                header_extra = " · COLECCIÓN OFICIAL"
            elif evidence_tier == 1:
                if not role_label:
                    label = "CONTEXTO DOCUMENTAL"
                border = "rgba(20,20,19,0.10)"
                context_note = (
                    "<span class='micro-coord block text-[#8A857C]'>CONTEXTO DE APOYO</span>"
                )
            with ui.column().classes("w-full gap-1 px-4 py-3").style(
                f"border:1px solid {border};background:#F8F6F2"
            ):
                ui.html(
                    "<span class='micro-coord block'>"
                    f"{html.escape(label)}"
                    f"{html.escape(header_extra)}"
                    f"{(' · ' + html.escape(source_name)) if source_name else ''}"
                    "</span>"
                )
                if context_note:
                    ui.html(context_note)
                ui.html(
                    "<div class='editorial-serif text-base text-[#141413] leading-snug'>"
                    f"{html.escape(title)}</div>"
                )
                if quote:
                    ui.html(
                        "<blockquote class='m-0 border-l-2 border-[#141413]/30 pl-3 "
                        "italic text-sm text-[#3F3C37] leading-relaxed'>"
                        f"{html.escape(quote)}</blockquote>"
                    )
                if note and note.casefold() != quote.casefold():
                    ui.html(
                        f"<p class='m-0 text-sm text-[#625E57] leading-relaxed'>{html.escape(note)}</p>"
                    )
                ui.link("Ver referencia ↗", url, new_tab=True).classes(
                    "text-sm text-[#141413] underline decoration-[#141413]/40"
                )
    if serial:
        _heading("Decodificación de serie")
        _editorial_table(
            ["Parámetro", "Lectura"],
            [[label, _text(serial.get(key))] for key, label in _SERIAL_LABELS],
        )
    _bullet_block(
        "SEÑALES DE AUTENTICIDAD",
        list(forensic_report.get("authenticity_signals") or []),
        "Sin señales de autenticidad registradas.",
    )
    _bullet_block(
        "ESTADO DE CONSERVACIÓN Y ANOMALÍAS",
        list(forensic_report.get("anomalies_detected") or []),
        "Sin anomalías registradas.",
    )
    _heading("Resumen técnico")
    _prose(_text(forensic_report.get("technical_summary")) or "Sin resumen técnico en el contrato.")


def _safe_http_url(url: str) -> str:
    raw = str(url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return raw


def _coverage_notice(market_report: dict) -> None:
    status = _text(market_report.get("market_coverage_status"))
    note = _text(market_report.get("market_coverage_note"))
    if not note and status in {"", "direct_comparables"}:
        return
    label = _COVERAGE_LABELS.get(status) or "Cobertura de mercado"
    note_html = (
        f"<p class='m-0 mt-1 text-sm text-[#141413] leading-relaxed'>{html.escape(note)}</p>"
        if note
        else ""
    )
    ui.html(
        "<div class='my-2 py-3 pl-4 pr-3' style='border-left:2px solid #141413;background:#EAE4D7'>"
        f"<span class='micro-coord block'>{html.escape(label)}</span>"
        f"{note_html}"
        "</div>"
    )


def _split_comparables_by_visual_verdict(items: list[dict]) -> tuple[list[dict], list[dict]]:
    active_items = [
        row for row in items if _text(row.get("visual_verdict")) != "VISUAL_MISMATCH"
    ]
    discarded_items = [
        row for row in items if _text(row.get("visual_verdict")) == "VISUAL_MISMATCH"
    ]
    return active_items, discarded_items


def _render_comparable_card(row: dict, *, visual_mismatch: bool = False) -> None:
    source = _text(row.get("source")) or "Fuente no indicada"
    name = _text(row.get("title")) or "Comparable"
    price = _text(row.get("price_estimate"))
    relevance = _text(row.get("similarity_or_relevance"))
    notes = _text(row.get("notes"))
    matches = _text(row.get("what_matches"))
    differs = _text(row.get("what_differs"))
    meta_bits = [source]
    for label in (
        _MATCH_TIER_LABELS.get(_text(row.get("match_tier")), ""),
        _PRICE_TYPE_LABELS.get(_text(row.get("price_type")), ""),
        _LOT_FORMAT_LABELS.get(_text(row.get("lot_format")), ""),
        _VISUAL_VERDICT_LABELS.get(_text(row.get("visual_verdict")), ""),
    ):
        if label:
            meta_bits.append(label)
    lot_url = _safe_http_url(_text(row.get("url")))
    thumb_url = _safe_http_url(_text(row.get("thumbnail_url")))
    visual_note = _text(row.get("visual_audit_note"))
    price_html = (
        f"<span class='text-sm font-semibold text-[#141413] whitespace-nowrap'>{html.escape(price)}</span>"
        if price
        else ""
    )
    if matches or differs:
        lines = []
        if matches:
            lines.append(f"<strong>Coincide:</strong> {html.escape(matches)}")
        if differs:
            lines.append(f"<strong>Difiere:</strong> {html.escape(differs)}")
        if notes and notes.casefold() not in {matches.casefold(), differs.casefold()}:
            lines.append(html.escape(notes))
        body_html = "".join(
            f"<p class='m-0 mt-1.5 text-sm text-[#141413]/85 leading-relaxed'>{line}</p>"
            for line in lines
        )
    else:
        if relevance and relevance.casefold() == price.casefold():
            relevance = ""
        if notes and notes.casefold() in {price.casefold(), relevance.casefold()}:
            notes = ""
        narrative = " ".join(part for part in (relevance, notes) if part)
        body_html = (
            f"<p class='m-0 mt-1.5 text-sm text-[#141413]/85 leading-relaxed'>{html.escape(narrative)}</p>"
            if narrative
            else ""
        )
    if visual_note and visual_note.casefold() not in differs.casefold():
        body_html += (
            "<p class='m-0 mt-1.5 text-sm text-[#141413]/85 leading-relaxed'>"
            f"<strong>Auditoría visual:</strong> {html.escape(visual_note)}</p>"
        )
    card_classes = "w-full gap-1 border-b border-[#B8B2A4] py-4"
    if visual_mismatch:
        card_classes += " opacity-65"
    thumb_html = ""
    if thumb_url:
        thumb_html = (
            f"<img src='{html.escape(thumb_url, quote=True)}' alt='' loading='lazy' "
            "class='w-[72px] h-[72px] shrink-0 object-cover border border-[#B8B2A4] bg-[#EAE4D7]' />"
        )
    with ui.column().classes(card_classes):
        with ui.row().classes("w-full items-start gap-4"):
            if thumb_html:
                ui.html(thumb_html)
            with ui.column().classes("min-w-0 flex-1 gap-1"):
                with ui.row().classes("w-full justify-between items-baseline gap-4 flex-wrap"):
                    with ui.column().classes("gap-0"):
                        ui.html(
                            f"<span class='micro-coord block'>{html.escape(' · '.join(meta_bits))}</span>"
                        )
                        ui.html(
                            "<div class='editorial-serif text-xl text-[#141413] leading-snug'>"
                            f"{html.escape(name)}</div>"
                        )
                        if lot_url:
                            ui.link("Ver lote ↗", lot_url, new_tab=True).classes(
                                "text-sm text-[#141413] underline decoration-[#141413]/40"
                            )
                    if price_html:
                        ui.html(price_html)
                if body_html:
                    ui.html(body_html)


def _render_comparables(title: str, rows: list, *, is_internal: bool = False) -> None:
    items = [row for row in rows if isinstance(row, dict)]
    if is_internal:
        items = [row for row in items if not _precedent_is_contaminated(row)]
    if not items:
        return
    if is_internal:
        _heading(title)
        for row in items:
            _render_comparable_card(row, visual_mismatch=False)
        return

    active_items, discarded_items = _split_comparables_by_visual_verdict(items)
    if not active_items and not discarded_items:
        return
    _heading(title)
    for row in active_items:
        _render_comparable_card(row, visual_mismatch=False)
    if not active_items and discarded_items:
        ui.html(
            "<p class='text-sm text-[#141413]/75 m-0 mt-2'>"
            "Todos los lotes recuperados fueron descartados por divergencia visual en la auditoría."
            "</p>"
        )
    if discarded_items:
        with ui.expansion(
            f"Ver {len(discarded_items)} lote(s) descartados por auditoría visual"
        ).classes("w-full border border-[#B8B2A4]/60 bg-[#F8F6F2] mt-2"):
            for row in discarded_items:
                _render_comparable_card(row, visual_mismatch=True)


def _render_market_sections(market_report: dict, *, compact: bool) -> None:
    numbers = _market_numbers(market_report)
    currency = numbers["currency"]
    band = format_valuation_band(numbers["low"], numbers["high"], currency=currency)
    ceiling = format_valuation_amount(numbers["ceiling"], currency=currency)
    verdict = _text(market_report.get("investment_verdict")) or "Sin veredicto de inversión en el contrato."
    impact = _text(market_report.get("conservation_impact_note")) or "Sin nota de conservación."
    demand = _text(market_report.get("demand_trend")) or "Sin lectura de demanda."
    liquidity = _text(market_report.get("liquidity_speed")) or "—"
    confidence = market_report.get("confidence_score")
    confidence_label = f"{confidence} %" if confidence not in (None, "") else "—"
    rationale = _text(market_report.get("pricing_rationale")) or "Sin justificación de valor en el contrato."

    _heading("Veredicto de inversión")
    _prose(verdict)
    _heading(f"Métricas financieras ({currency})")
    _editorial_table(
        ["Indicador", "Importe", "Notas"],
        [
            ["Valor de mercado", band, "Precio realista estimado en mercado secundario."],
            [
                "Techo de adquisición",
                ceiling if ceiling != "—" else "",
                "No superar este coste para garantizar margen.",
            ],
            [
                "Impacto de conservación",
                impact,
                "Penalización o plusvalía por estado de conservación.",
            ],
        ],
    )
    _heading("Termómetro del mercado")
    _spec_table(
        [
            ("Nivel de demanda", demand),
            ("Liquidez", liquidity),
            ("Confianza de la tasación", confidence_label),
        ]
    )
    _heading("Justificación y análisis de valor")
    _prose(rationale)
    if compact:
        return
    _coverage_notice(market_report)
    _render_comparables(
        "Comparables externos de mercado",
        list(market_report.get("external_comparables") or []),
    )
    _render_comparables(
        "Precedentes internos de galería",
        list(market_report.get("internal_precedents_used") or []),
        is_internal=True,
    )


def render_market_valuation_contract(market_report: dict, *, fallback_markdown: str = "") -> None:
    report = _as_dict(market_report)
    with ui.column().classes("editorial-reader w-full gap-4"):
        if not market_contract_ready(report):
            ui.markdown(fallback_markdown or "").classes("w-full")
            return
        _render_market_sections(report, compact=False)


def render_synthesis_contract(
    forensic_report: dict,
    market_report: dict,
    *,
    awaiting_rfi: bool,
    fallback_sintesis: str = "",
    fallback_mercado: str = "",
) -> None:
    forensic = _as_dict(forensic_report)
    market = _as_dict(market_report)
    with ui.column().classes("editorial-reader w-full gap-5"):
        if not forensic_contract_ready(forensic):
            ui.markdown(fallback_sintesis or "").classes("w-full")
            if fallback_mercado and not awaiting_rfi:
                _heading("Valoración y coincidencias de mercado")
                ui.markdown(fallback_mercado).classes("w-full")
            return
        _render_forensic_block(forensic)
        if not awaiting_rfi and market_contract_ready(market):
            _heading("Valoración de mercado secundario", level=2)
            _render_market_sections(market, compact=True)


def render_full_dossier_contract(
    forensic_report: dict,
    market_report: dict,
    logistics_report: dict | None = None,
    *,
    fallback_markdown: str = "",
) -> None:
    forensic = _as_dict(forensic_report)
    market = _as_dict(market_report)
    logistics = _as_dict(logistics_report)
    with ui.column().classes("editorial-reader w-full gap-8"):
        if not forensic_contract_ready(forensic):
            ui.markdown(fallback_markdown or "").classes("w-full")
            return
        _render_forensic_block(forensic)
        if market_contract_ready(market):
            _heading("Inteligencia de mercado", level=2)
            _render_market_sections(market, compact=False)
        if logistics_contract_ready(logistics):
            from ui.detail_discipline import render_logistics_arbitrage_report

            _heading("Logística y arbitraje", level=2)
            render_logistics_arbitrage_report(logistics, "—")


def _catalog_match(text: str, options: list[str] | tuple[str, ...]) -> str:
    folded = _text(text).casefold()
    if not folded:
        return ""
    for option in options:
        label = str(option)
        if label.casefold() in folded or folded in label.casefold():
            return label
    return ""


def _first_carat(value: str) -> float | None:
    match = re.search(r"(\d+(?:[.,]\d+)?)", value or "")
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None


def _blank_if_missing(value: Any) -> bool:
    return value in (None, "", 0, 0.0)


def resolve_laboratory_inputs(
    forensic_report: Any,
    saved_gem: dict | None,
    saved_cad: dict | None,
    dictamen_text: str,
    *,
    lab_active: bool,
) -> tuple[dict, dict]:
    """Precarga el laboratorio con el contrato forense y completa huecos desde el dictamen."""
    from src.research.gemology import GEM_SPECIES, METALS, SUBJECTS, normalize_gemology_data
    from ui.blueprints import _infer_cad_defaults_from_dictamen
    from utils.parsers import _auto_seed_gemology_from_dictamen

    raw_gem = saved_gem if isinstance(saved_gem, dict) else {}
    user_saved = bool(raw_gem.get("_user_saved"))
    forensic = _as_dict(forensic_report)
    domain = extract_forensic_domain_fields(forensic)
    gem = normalize_gemology_data(raw_gem)
    if user_saved:
        gem["_user_saved"] = True
    cad = dict(saved_cad or {})

    def _apply_json_gem(target: dict) -> None:
        if user_saved or not lab_active:
            return
        materials = " ".join(domain.get("materials") or [])
        purity = _text(forensic.get("purity_or_grade"))
        metal_kind = _catalog_match(f"{materials} {purity}", METALS)
        if metal_kind:
            target.setdefault("metal", {})
            target["metal"]["kind"] = metal_kind
        peso = forensic.get("peso_gramos")
        if isinstance(peso, (int, float)) and not isinstance(peso, bool) and peso > 0:
            target.setdefault("metal", {})
            target["metal"]["grams"] = float(peso)
        stones = domain.get("detected_gemstones") or []
        if stones:
            target["applies"] = True
            if "Gema" in SUBJECTS:
                target["subject"] = "Gema"
            main = next((stone for stone in stones if stone.get("is_main_stone")), stones[0])
            species = _catalog_match(_text(main.get("gem_type")), GEM_SPECIES)
            if species:
                target.setdefault("gem", {})
                target["gem"]["species"] = species
            carat = _first_carat(_text(main.get("estimated_carats")))
            if carat:
                target.setdefault("gem", {})
                target["gem"]["carat"] = carat
        setting = _text((domain.get("jewelry_details") or {}).get("setting_type"))
        if setting:
            target["setting"] = setting

    def _apply_json_cad(target: dict) -> None:
        jewelry = domain.get("jewelry_details") or {}
        item_type = _text(forensic.get("item_type")) or _text(jewelry.get("jewelry_typology"))
        if item_type and _blank_if_missing(target.get("jewelry_type")):
            target["jewelry_type"] = item_type
        ring_style = _text(jewelry.get("ring_style"))
        if ring_style and _blank_if_missing(target.get("shank_profile")):
            target["shank_profile"] = ring_style
        setting = _text(jewelry.get("setting_type"))
        if setting and _blank_if_missing(target.get("setting_arch")):
            target["setting_arch"] = setting
        peso = forensic.get("peso_gramos")
        if isinstance(peso, (int, float)) and not isinstance(peso, bool) and _blank_if_missing(target.get("weight_g")):
            target["weight_g"] = f"{peso:g}"
        dimensions = domain.get("dimensions_mm") or {}
        mapping = (
            ("diameter", "cota_a_mm"),
            ("width", "cota_b_mm"),
            ("length", "cota_b_mm"),
            ("height", "cota_c_mm"),
        )
        for source_key, cad_key in mapping:
            raw = dimensions.get(source_key)
            if raw in (None, "") or not _blank_if_missing(target.get(cad_key)):
                continue
            if source_key == "length" and dimensions.get("width") not in (None, ""):
                continue
            rendered = f"{raw:g}" if isinstance(raw, (int, float)) and not isinstance(raw, bool) else _text(raw)
            if rendered:
                target[cad_key] = rendered
        stones = [stone for stone in (domain.get("detected_gemstones") or []) if isinstance(stone, dict)]
        main = next((stone for stone in stones if stone.get("is_main_stone")), stones[0] if stones else None)
        if main and _blank_if_missing(target.get("central_species")):
            target["central_species"] = _text(main.get("gem_type"))
        if main and _blank_if_missing(target.get("central_cut")) and _text(main.get("cut")):
            target["central_cut"] = _text(main.get("cut"))
        secondary = [stone for stone in stones if not stone.get("is_main_stone")]
        if secondary and target.get("side_count") in (None, ""):
            target["side_count"] = len(secondary)

    if lab_active and not user_saved:
        seeded = _auto_seed_gemology_from_dictamen(dictamen_text, gem)
        _apply_json_gem(seeded)
        gem = seeded
    elif not lab_active and not user_saved:
        gem["applies"] = False

    _apply_json_cad(cad)
    inferred = _infer_cad_defaults_from_dictamen(dictamen_text, {})
    for key, value in inferred.items():
        if _blank_if_missing(cad.get(key)) and not _blank_if_missing(value):
            cad[key] = value
    return gem, cad
