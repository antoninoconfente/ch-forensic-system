"""Fase 1 — bypass semántico antes del enjambre multi-agente (caché pgvector)."""

from __future__ import annotations

import copy
import os
from typing import Any

from agents.schemas import coerce_llm_valuation_amount, format_valuation_band
from database.client import generate_text_embedding, search_similar_historical_case
from utils.audit_trail import propagate_audit_trail_to_root, sync_master_global_audit_trail
from utils.expedient_workflow import apply_expedient_state_transition
from utils.markdown_format import renumber_markdown_headers
from utils.rfi_workflow import WORKFLOW_COMPLETED

def _resolve_similarity_threshold(explicit: float | None) -> float:
    if explicit is not None:
        return float(explicit)
    try:
        return float(os.getenv("RAG_INTERCEPTOR_THRESHOLD", "0.95"))
    except (TypeError, ValueError):
        return 0.95


def _market_banner_from_dict(market: dict | None) -> dict[str, Any]:
    if not isinstance(market, dict) or not market:
        return {}
    cur = str(market.get("currency") or market.get("valuation_currency") or "EUR").strip()
    low_c = coerce_llm_valuation_amount(
        market.get("estimated_value_low")
        if market.get("estimated_value_low") not in (None, "")
        else market.get("valuation_low")
    )
    high_c = coerce_llm_valuation_amount(
        market.get("estimated_value_high")
        if market.get("estimated_value_high") not in (None, "")
        else market.get("valuation_high")
    )
    if (low_c == "" or low_c is None) and (high_c == "" or high_c is None):
        return {}
    label = format_valuation_band(low_c, high_c, currency=cur)
    out: dict[str, Any] = {"market_value_range": label}
    try:
        low_f = float(low_c) if isinstance(low_c, (int, float)) else float(str(low_c).replace(",", "."))
        high_f = float(high_c) if isinstance(high_c, (int, float)) else float(str(high_c).replace(",", "."))
        out["market_valuation_low"] = low_f
        out["market_valuation_high"] = high_f
        out["min_price"] = low_f
        out["max_price"] = high_f
    except (TypeError, ValueError):
        pass
    return out


def compose_intercept_query_text(
    evidencia_texto: str,
    *,
    evidencia_imagen_url: str = "",
    object_description: str = "",
) -> str:
    """Texto de consulta para embedding (notas del perito + contexto visual declarado)."""
    chunks: list[str] = []
    desc = (object_description or "").strip()
    if desc:
        chunks.append(f"Objeto / clasificación visual: {desc}")
    body = (evidencia_texto or "").strip()
    if body:
        chunks.append(body)
    img = (evidencia_imagen_url or "").strip()
    if img:
        chunks.append(f"Referencia evidencia fotográfica: {img}")
    return "\n".join(chunks).strip()


def run_rag_bypass(
    evidencia_texto: str,
    evidencia_imagen_url: str,
    *,
    object_description: str = "",
    exclude_case_id: str | None = None,
    similarity_threshold: float | None = None,
) -> dict[str, Any] | None:
    """
    a) Embedding del intake forense inicial.
    b) Búsqueda en galería histórica (pgvector).
    c) Si similitud > umbral, devuelve ForensicReport y dossier técnico del caso origen.
    d) Si no hay match, None.
    """
    query_text = compose_intercept_query_text(
        evidencia_texto,
        evidencia_imagen_url=evidencia_imagen_url,
        object_description=object_description,
    )
    if len(query_text.strip()) < 12:
        return None
    vector = generate_text_embedding(query_text)
    if not vector:
        return None
    threshold = _resolve_similarity_threshold(similarity_threshold)
    match = search_similar_historical_case(
        vector,
        threshold=threshold,
        exclude_case_id=exclude_case_id,
    )
    return match


def build_investigation_payload_from_rag_match(
    match: dict[str, Any],
    *,
    target_case_id: str,
    object_description: str = "",
) -> dict[str, Any]:
    """Materializa la respuesta de run_investigation tras un bypass RAG exitoso."""
    source_id = str(match.get("case_id") or "")
    similarity = float(match.get("similarity") or 0.0)
    forensic = copy.deepcopy(match.get("forensic_report") or {})
    if isinstance(forensic, dict):
        forensic["expert_requests"] = []
    expedient_title = ""
    if isinstance(forensic, dict):
        expedient_title = str(forensic.get("suggested_title") or "").strip()
    if not expedient_title:
        meta_title = str((match.get("expedient_metadata") or {}).get("custom_title") or "").strip()
        expedient_title = meta_title or str(object_description or "").strip()
    expedient_title = " ".join(expedient_title.split()[:6]) if expedient_title else ""
    market = copy.deepcopy(match.get("market_valuation_report") or {})
    logistics = copy.deepcopy(match.get("logistics_arbitrage_report") or {})
    dictamen = (match.get("dictamen_text") or "").strip()
    stamp = (
        f"[RAG INTERCEPTOR] Bypass semántico activado — clonado desde expediente **{source_id}** "
        f"(similitud coseno {similarity:.3f}). Recomendada validación visual humana."
    )
    dictamen = renumber_markdown_headers(
        f"## Nota de caché semántica\n\n{stamp}\n\n---\n\n{dictamen}".strip()
    )
    taxonomy = (
        forensic.get("taxonomy_key")
        if isinstance(forensic, dict)
        else None
    ) or match.get("taxonomy_key") or ""
    trail = list(forensic.get("global_audit_trail") or []) if isinstance(forensic, dict) else []
    trail.append(stamp)
    if isinstance(forensic, dict):
        forensic["global_audit_trail"] = trail

    draft_extras: dict[str, Any] = {
        "domain_taxonomy": taxonomy,
        "custom_title": expedient_title,
        "forensic_report": forensic,
        "market_valuation_report": market,
        "logistics_arbitrage_report": logistics,
        "cad_blueprint": copy.deepcopy(
            (match.get("expedient_metadata") or {}).get("cad_blueprint") or {}
        ),
        "object_description_hint": (
            (forensic.get("category_name") if isinstance(forensic, dict) else None)
            or object_description
            or ""
        ),
        "successful_queries": [],
        "expert_evidence": [],
        "rag_bypass": True,
        "rag_bypass_source_case_id": source_id,
        "rag_bypass_similarity": similarity,
        "workflow_state": WORKFLOW_COMPLETED,
        "suggested_status": "dictaminado",
    }
    pipeline_meta = {
        "forensic_report": forensic,
        "market_valuation_report": market,
        "logistics_arbitrage_report": logistics,
        "domain_taxonomy": taxonomy,
        "status": "draft",
        "global_audit_trail": trail,
    }
    propagate_audit_trail_to_root(pipeline_meta)
    sync_master_global_audit_trail(pipeline_meta)
    if pipeline_meta.get("master_global_audit_trail"):
        draft_extras["master_global_audit_trail"] = pipeline_meta["master_global_audit_trail"]
    if pipeline_meta.get("global_audit_trail"):
        draft_extras["global_audit_trail"] = pipeline_meta["global_audit_trail"]

    banner = _market_banner_from_dict(market if isinstance(market, dict) else None)
    draft_extras.update(banner)

    pipeline_meta = apply_expedient_state_transition(pipeline_meta, dictamen)
    pipeline_meta["status"] = "dictaminado"
    pipeline_meta["workflow_state"] = WORKFLOW_COMPLETED
    draft_extras["workflow_state"] = WORKFLOW_COMPLETED
    draft_extras["suggested_status"] = "dictaminado"

    return {
        "dictamen_text": dictamen,
        "custom_title": expedient_title,
        "status": "dictaminado",
        "forensic_report": forensic,
        "market_valuation_report": market or None,
        "logistics_arbitrage_report": logistics or None,
        "draft_extras": draft_extras,
        "workflow_state": WORKFLOW_COMPLETED,
        "suggested_status": "dictaminado",
        **banner,
        "master_global_audit_trail": draft_extras.get("master_global_audit_trail"),
        "global_audit_trail": draft_extras.get("global_audit_trail"),
        "ai_connection_errors": [],
        "rag_bypassed": True,
        "rag_bypass_source_case_id": source_id,
    }