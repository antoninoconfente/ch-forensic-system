"""Orquestador base del consejo de expertos (roadmap 2.1)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from agents.forensic_appraiser import UniversalForensicAgent
from agents.handoff import build_forensic_to_market_handoff
from agents.logistics_arbitrage import LogisticsArbitrageAgent
from agents.market_analyst import MarketIntelligenceAgent
from agents.market_pricing import parse_price_to_eur
from auth.supabase_auth import get_current_user_email
from agents.schemas import (
    SERIAL_DECODING_FIELD_KEYS,
    ForensicReport,
    LogisticsArbitrageReport,
    MarketComparable,
    MarketValuationReport,
    ResolvedRequest,
    coerce_llm_valuation_amount,
    deduplicate_forensic_expert_requests,
    expert_request_direct_question,
    prune_expert_requests_against_resolved,
    format_valuation_amount,
    format_valuation_band,
    infer_parent_domain,
    serial_decoding_dict,
)
from utils.audit_trail import propagate_audit_trail_to_root, sync_master_global_audit_trail
from utils.expedient_workflow import apply_expedient_state_transition, market_valuation_is_computed
from utils.parsers import pending_actionable_requests
from agents.rag_interceptor import (
    build_gallery_precedents_context_block,
    build_investigation_payload_from_rag_match,
    run_rag_intercept,
)
from utils.rfi_workflow import (
    WORKFLOW_AWAITING_EXPERT,
    WORKFLOW_COMPLETED,
    WORKFLOW_EN_EVALUACION,
    WORKFLOW_ERROR,
    apply_pipeline_error_to_metadata,
    apply_rfi_pause_to_metadata,
    build_rfi_pause_dictamen,
    build_resolved_requests_context_block,
    clear_rfi_pause_from_metadata,
    get_expedient_rfi_snapshot,
)
from utils.expert_evidence import (
    build_expert_resolution_prompt_block,
    expert_evidence_image_paths,
    normalize_expert_evidence,
)
from utils.gemini_api import GeminiAPIError, append_api_metrics_lines
from utils.lens_search import get_visual_context_and_matches
from utils.markdown_format import renumber_markdown_headers
from utils.user_notify import notify_ai_error
from src.research.ai_agent import LocalAIAgent

# FinOps / QA: bypass temporal de agentes aún no productivos (revertir → False).
BYPASS_INACTIVE_AGENTS = True

_DICTAMEN_INTEGRADO_BYPASS_PLACEHOLDER = (
    "## Dictamen integrado (bypass temporal)\n\n"
    "Buyer Search y narrativa MoE legada suspendidas por FinOps. "
    "Peritaje forense y tasación de mercado permanecen activos.\n"
)


def _collect_case_folder_images(case_folder: str) -> list[str]:
    folder = Path(str(case_folder or ""))
    if not folder.is_dir():
        return []
    allowed = {".jpg", ".jpeg", ".png", ".webp"}
    found = [path for path in folder.rglob("*") if path.is_file() and path.suffix.lower() in allowed]
    return [
        str(path)
        for path in sorted(found, key=lambda path: path.relative_to(folder).as_posix().casefold())
    ]


def _resolve_evidence_source(raw: str) -> str:
    """Ruta local, URL http o clave de Storage firmada. Vacío si no se puede abrir."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        return text
    try:
        if Path(text).is_file():
            return text
    except OSError:
        return ""
    try:
        from database.client import get_signed_evidence_url

        return str(get_signed_evidence_url(text) or "").strip()
    except Exception:
        return ""


def _dedupe_evidence_sources(values) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        if isinstance(value, dict):
            value = value.get("url")
        resolved = _resolve_evidence_source(str(value or ""))
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        found.append(resolved)
    return found


def _resolve_recalc_evidence_images(
    case_folder: str,
    metadata: dict | None,
    preferred_paths: list[str] | None = None,
) -> list[str]:
    """Fotos ya materializadas, luego las de la carpeta y, al final, las claves firmadas."""
    preferred = _dedupe_evidence_sources(preferred_paths)
    if preferred:
        return preferred
    local = _collect_case_folder_images(case_folder)
    if local:
        return local
    meta = metadata if isinstance(metadata, dict) else {}
    raw_urls = meta.get("evidence_urls")
    values = list(raw_urls) if isinstance(raw_urls, list) else []
    image_path = meta.get("image_path")
    if isinstance(image_path, str):
        values.append(image_path)
    elif isinstance(image_path, list):
        values.extend(item for item in image_path if isinstance(item, str))
    return _dedupe_evidence_sources(values)


def _image_path_signature(paths: list | None) -> list[str]:
    """Rutas únicas y ordenadas. Ignora vacíos."""
    unique = {
        str(path or "").strip()
        for path in (paths or [])
        if str(path or "").strip()
    }
    return sorted(unique)


def _format_peso_gramos(value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:g} g"
    text = str(value).strip()
    return f"{text} g" if text and text.lower() not in {"none", "null", "n/a"} else "—"


def _format_dimensions_mm(value) -> str:
    data = {}
    if value is None:
        return "—"
    if hasattr(value, "model_dump"):
        data = value.model_dump()
    elif isinstance(value, dict):
        data = value
    else:
        text = str(value).strip()
        return text if text and text.lower() not in {"none", "null"} else "—"
    labels = (
        ("length", "largo"),
        ("width", "ancho"),
        ("height", "alto"),
        ("diameter", "diámetro"),
    )
    parts: list[str] = []
    for key, label in labels:
        raw = data.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, (int, float)):
            parts.append(f"{label} {raw:g} mm")
        else:
            text = str(raw).strip()
            if text and text.lower() not in {"none", "null"}:
                parts.append(f"{label} {text} mm")
    return ", ".join(parts) if parts else "—"


def _md_value(value, fallback: str = "—") -> str:
    text = str(value).strip() if value is not None else ""
    if not text or text.lower() in {"none", "null", "n/a"}:
        return fallback
    return text.replace("|", "/")


def _prior_resolved_entries(prior: dict | ForensicReport | None) -> list[ResolvedRequest]:
    entries: list[ResolvedRequest] = []
    if isinstance(prior, ForensicReport):
        entries = list(prior.preguntas_resueltas or [])
    elif isinstance(prior, dict):
        for item in prior.get("preguntas_resueltas") or []:
            if isinstance(item, dict):
                try:
                    entries.append(ResolvedRequest.model_validate(item))
                except Exception:
                    continue
    return entries


def merge_preguntas_resueltas(prior: dict | ForensicReport | None, report: ForensicReport) -> ForensicReport:
    """Fusiona historial de preguntas respondidas (prior + nuevas, sin perder claves previas)."""
    by_question: dict[str, ResolvedRequest] = {}
    for req in _prior_resolved_entries(prior) + list(report.preguntas_resueltas or []):
        key = str(req.pregunta_original or "").strip()
        if key:
            by_question[key] = req
    return report.model_copy(update={"preguntas_resueltas": list(by_question.values())})


def merge_forensic_historical_fields(
    prior: dict | ForensicReport | None, report: ForensicReport
) -> ForensicReport:
    report = merge_global_audit_trail(prior, report)
    return merge_preguntas_resueltas(prior, report)


def apply_user_resolutions_to_forensic_dict(
    prior_forensic: dict | None,
    pending_questions: list[str],
    answers_by_index: dict,
    files_by_index: dict | None = None,
    *,
    resolved_edits: dict[str, str] | None = None,
    resolved_files: dict[str, tuple[str, bytes]] | None = None,
    evidence_paths_by_prompt: dict[str, str] | None = None,
) -> dict:
    """Persiste respuestas de la mesa antes del re-peritaje (respaldo si el LLM no las copia)."""
    from utils.parsers import _answer_text_present, _is_substantive_answer
    from utils.rfi_resolution import finalize_expert_requests_after_responses

    forensic = dict(prior_forensic or {})
    indexed: dict[str, dict] = {
        str(r.get("pregunta_original") or "").strip(): r
        for r in (forensic.get("preguntas_resueltas") or [])
        if isinstance(r, dict) and str(r.get("pregunta_original") or "").strip()
    }
    resolved_edits = resolved_edits or {}
    resolved_files = resolved_files or {}
    for question, answer in resolved_edits.items():
        q = str(question or "").strip()
        if not q:
            continue
        text = answer.strip() if isinstance(answer, str) else ""
        prior = indexed.get(q) or {"pregunta_original": q, "respuesta_usuario": ""}
        if _is_substantive_answer(text):
            indexed[q] = {"pregunta_original": q, "respuesta_usuario": text}
        elif text:
            indexed[q] = {"pregunta_original": q, "respuesta_usuario": text}
        elif q in indexed:
            indexed[q] = {**prior, "pregunta_original": q}
        if resolved_files.get(q) and not _is_substantive_answer(indexed[q].get("respuesta_usuario", "")):
            indexed[q]["respuesta_usuario"] = (
                "Evidencia fotográfica adjunta en mesa de auditoría."
            )
    for question, _upload in resolved_files.items():
        q = str(question or "").strip()
        if not q or q in resolved_edits:
            continue
        if q not in indexed:
            indexed[q] = {"pregunta_original": q, "respuesta_usuario": ""}
        if not _is_substantive_answer(str(indexed[q].get("respuesta_usuario") or "")):
            indexed[q]["respuesta_usuario"] = (
                "Evidencia fotográfica adjunta en mesa de auditoría."
            )
    files_by_index = files_by_index or {}
    ev_by_prompt = dict(evidence_paths_by_prompt or {})
    for index, question in enumerate(pending_questions or []):
        q = str(question or "").strip()
        if not q:
            continue
        answer = answers_by_index.get(index, "")
        answer = answer.strip() if isinstance(answer, str) else ""
        ev_raw = ev_by_prompt.get(q, "")
        if isinstance(ev_raw, list):
            ev_list = [str(p).strip() for p in ev_raw if str(p or "").strip()]
        else:
            ev_list = [str(ev_raw).strip()] if str(ev_raw or "").strip() else []
        if _answer_text_present(answer):
            row = {"pregunta_original": q, "respuesta_usuario": answer, "is_resolved": True}
            if ev_list:
                row["evidence_urls"] = ev_list
            indexed[q] = row
    forensic["preguntas_resueltas"] = list(indexed.values())
    forensic = finalize_expert_requests_after_responses(
        forensic,
        pending_questions=pending_questions,
        answers_by_index=answers_by_index,
        files_by_index=files_by_index,
        evidence_paths_by_prompt=ev_by_prompt,
    )
    return forensic


def _audit_trail_from_prior(prior, field: str = "global_audit_trail") -> list[str]:
    if prior is None:
        return []
    if hasattr(prior, field):
        raw = getattr(prior, field, None) or []
    elif isinstance(prior, dict):
        raw = prior.get(field) or []
    else:
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def merge_global_audit_trail(prior: dict | ForensicReport | None, report: ForensicReport) -> ForensicReport:
    """Concatena la caja negra previa con entradas nuevas (sin sobrescribir historial)."""
    prior_entries = _audit_trail_from_prior(prior)
    new_entries = [str(x).strip() for x in (report.global_audit_trail or []) if str(x).strip()]
    return report.model_copy(update={"global_audit_trail": prior_entries + new_entries})


def merge_market_audit_trail(
    prior: dict | MarketValuationReport | None, report: MarketValuationReport
) -> MarketValuationReport:
    prior_entries = _audit_trail_from_prior(prior)
    new_entries = [str(x).strip() for x in (report.global_audit_trail or []) if str(x).strip()]
    return report.model_copy(update={"global_audit_trail": prior_entries + new_entries})


def _market_visual_support_metrics(market_dump: dict | None) -> tuple[int, int]:
    """Comparables con precio parseable y sin VISUAL_MISMATCH; más confidence_score del informe."""
    if not isinstance(market_dump, dict):
        return 0, 0
    valid_count = 0
    for raw in market_dump.get("external_comparables") or []:
        if not isinstance(raw, dict):
            continue
        try:
            comp = MarketComparable.model_validate(raw)
        except ValidationError:
            continue
        verdict = str(comp.visual_verdict or "").strip().upper()
        if verdict == "VISUAL_MISMATCH":
            continue
        if parse_price_to_eur(str(comp.price_estimate or "")) is not None:
            valid_count += 1
    try:
        confidence_score = int(market_dump.get("confidence_score") or 0)
    except (TypeError, ValueError):
        confidence_score = 0
    return valid_count, confidence_score


def merge_logistics_audit_trail(
    prior: dict | LogisticsArbitrageReport | None, report: LogisticsArbitrageReport
) -> LogisticsArbitrageReport:
    prior_entries = _audit_trail_from_prior(prior)
    new_entries = [str(x).strip() for x in (report.global_audit_trail or []) if str(x).strip()]
    return report.model_copy(update={"global_audit_trail": prior_entries + new_entries})


def _resolve_expedient_title(report: ForensicReport, *, fallback: str = "") -> str:
    """Título canónico del expediente desde ForensicReport.suggested_title."""
    title = str(report.suggested_title or "").strip()
    if not title:
        seed = (
            str(report.category_name or "").strip()
            or str(report.item_type or "").strip()
            or str(fallback or "").strip()
            or "Pieza identificada"
        )
        title = seed
    return " ".join(title.split()[:6])


def _materialize_forensic_for_storage(
    report: ForensicReport,
    *,
    prior_forensic: dict | ForensicReport | None = None,
    resolved_audit_trail: list | None = None,
) -> dict:
    """Serializa forense sobrescribiendo expert_requests (sin fantasmas)."""
    merged = report
    if prior_forensic is not None:
        merged = merge_preguntas_resueltas(prior_forensic, merged)
    merged = deduplicate_forensic_expert_requests(merged)
    merged = prune_expert_requests_against_resolved(merged)
    data = _forensic_report_dict(merged)
    data["expert_requests"] = list(data.get("expert_requests") or [])
    # El historial humano vive en resolved_audit_trail (metadatos), no en el informe forense.
    _ = resolved_audit_trail  # conservado en pipeline_meta / draft_extras
    data["preguntas_resueltas"] = []
    return data


def _forensic_report_dict(report: ForensicReport) -> dict:
    data = report.model_dump(mode="json")
    if not data.get("parent_domain"):
        try:
            from database.client import get_domain_rubric

            row = get_domain_rubric(report.taxonomy_key)
            if row and row.parent_domain:
                data["parent_domain"] = row.parent_domain
            else:
                data["parent_domain"] = infer_parent_domain(report.taxonomy_key)
        except Exception:
            data["parent_domain"] = infer_parent_domain(report.taxonomy_key)
    return data


def _sync_forensic_expert_requests_for_storage(
    forensic_dump: dict,
    parsed_forensic: ForensicReport,
    pending_views: list[dict],
) -> dict:
    """Garantiza expert_requests serializables en dossier/BD (Mesa de Auditoría)."""
    forensic = dict(forensic_dump or {})
    stored_reqs: list[dict] = []
    for req in parsed_forensic.expert_requests or []:
        if hasattr(req, "model_dump"):
            stored_reqs.append(req.model_dump(mode="json"))
        elif isinstance(req, dict):
            stored_reqs.append(dict(req))
    if not stored_reqs and pending_views:
        for row in pending_views:
            prompt = expert_request_direct_question(row)
            if not prompt:
                continue
            stored_reqs.append(
                {
                    "internal_reasoning": str(
                        row.get("internal_reasoning")
                        or "Dato físico requerido para cierre pericial."
                    ).strip(),
                    "direct_question": prompt,
                    "request_type": str(row.get("request_type") or "verificacion_visual"),
                    "is_resolved": False,
                    "evidence_urls": list(row.get("evidence_urls") or []),
                }
            )
    forensic["expert_requests"] = stored_reqs
    return forensic


def _council_log(step: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {step}", flush=True)


def _build_fatal_pipeline_response(
    case_id: str,
    exc: Exception,
    *,
    prior_extras: dict | None = None,
    partial: dict | None = None,
) -> dict:
    """Único cierre en ERROR: evita PROCESSING infinito en UI."""
    message = str(exc).strip() or exc.__class__.__name__
    _council_log(f"[ORQUESTADOR] Error fatal — {message}")
    meta = apply_pipeline_error_to_metadata(dict(prior_extras or {}), message)
    dictamen = f"[ERR_ORCHESTRATOR_FATAL]: {message}"
    cid = (case_id or "").strip()
    if cid:
        try:
            from database.client import persist_orchestration_checkpoint

            persist_orchestration_checkpoint(
                cid,
                meta,
                dictamen_text=dictamen,
                status="error",
            )
        except Exception as persist_exc:
            _council_log(f"[ORQUESTADOR] Persistencia ERROR fallida: {persist_exc}")
    out = {
        "dictamen_text": dictamen,
        "forensic_report": meta.get("forensic_report"),
        "market_valuation_report": None,
        "logistics_arbitrage_report": None,
        "draft_extras": {
            "workflow_state": WORKFLOW_ERROR,
            "suggested_status": "error",
            "global_audit_trail": meta.get("global_audit_trail") or [],
        },
        "workflow_state": WORKFLOW_ERROR,
        "suggested_status": "error",
        "status": "error",
        "ai_connection_errors": [message],
        "pipeline_error": True,
        "rfi_paused": False,
        "pending_rfi_count": 0,
    }
    if partial:
        out.update({k: v for k, v in partial.items() if k not in out})
    return out


def _orchestrator_halt_for_rfi(
    *,
    parsed_forensic: ForensicReport,
    prior_extras: dict,
    expert_entries: list,
    pending_rfi_requests: list[dict],
    expedient_custom_title: str,
    case_id: str,
    object_description: str,
    ai_connection_errors: list[str],
) -> dict:
    """Único HALT RFI: sin tasador ni logística; persistencia y AWAITING_EXPERT."""
    from utils.resolved_audit_trail import bootstrap_resolved_audit_trail

    audit_trail = bootstrap_resolved_audit_trail(prior_extras)
    forensic_dump = _materialize_forensic_for_storage(
        parsed_forensic,
        resolved_audit_trail=audit_trail,
    )
    forensic_dump = _sync_forensic_expert_requests_for_storage(
        forensic_dump,
        parsed_forensic,
        pending_rfi_requests,
    )
    dictamen_text = build_rfi_pause_dictamen(
        pending_rfi_requests,
        technical_summary=parsed_forensic.technical_summary or "",
    )
    dictamen_text = _append_forensic_dictamen(dictamen_text, parsed_forensic)
    dictamen_text = renumber_markdown_headers(dictamen_text)
    expert_request_count = len(forensic_dump.get("expert_requests") or [])
    _council_log(f"[RFI] Persistiendo forense parcial con {expert_request_count} expert_request(s)")
    draft_extras: dict = {
        "domain_taxonomy": parsed_forensic.taxonomy_key,
        "forensic_report": forensic_dump,
        "cad_blueprint": _merge_cad_seed(parsed_forensic),
        "object_description_hint": parsed_forensic.category_name,
        "custom_title": expedient_custom_title,
        "successful_queries": [],
        "expert_evidence": expert_entries,
        "lens_visual_context": prior_extras.get("lens_visual_context") or "",
        "lens_visual_matches": list(prior_extras.get("lens_visual_matches") or []),
        "lens_analyzed_paths": list(prior_extras.get("lens_analyzed_paths") or []),
        "workflow_state": WORKFLOW_AWAITING_EXPERT,
        "suggested_status": "awaiting_expert",
        "resolved_audit_trail": audit_trail,
        "question_answers": prior_extras.get("question_answers") or {},
        "resolved_questions": prior_extras.get("resolved_questions") or [],
    }
    pipeline_meta = apply_rfi_pause_to_metadata(
        {
            **prior_extras,
            "resolved_audit_trail": audit_trail,
            "forensic_report": forensic_dump,
            "expert_evidence": expert_entries,
            "question_answers": prior_extras.get("question_answers") or {},
            "resolved_questions": prior_extras.get("resolved_questions") or [],
            "custom_title": expedient_custom_title or prior_extras.get("custom_title"),
            "object_description": object_description or prior_extras.get("object_description"),
        },
        forensic_report=forensic_dump,
    )
    pipeline_meta["dictamen_text"] = dictamen_text
    draft_extras["workflow_state"] = pipeline_meta.get("workflow_state")
    propagate_audit_trail_to_root(pipeline_meta)
    sync_master_global_audit_trail(pipeline_meta)
    if pipeline_meta.get("master_global_audit_trail"):
        draft_extras["master_global_audit_trail"] = pipeline_meta["master_global_audit_trail"]
    if pipeline_meta.get("global_audit_trail"):
        draft_extras["global_audit_trail"] = pipeline_meta["global_audit_trail"]
    draft_extras.setdefault("question_answers", prior_extras.get("question_answers") or {})
    draft_extras.setdefault("resolved_audit_trail", audit_trail)

    cid = (case_id or "").strip()
    if cid:
        try:
            from database.client import persist_orchestration_checkpoint

            persist_orchestration_checkpoint(
                cid,
                pipeline_meta,
                dictamen_text=dictamen_text,
                status="awaiting_expert",
            )
        except Exception as exc:
            _council_log(f"[ORQUESTADOR] Checkpoint RFI no persistido: {exc}")

    return {
        "dictamen_text": dictamen_text,
        "forensic_report": forensic_dump,
        "market_valuation_report": None,
        "logistics_arbitrage_report": None,
        "draft_extras": draft_extras,
        "custom_title": expedient_custom_title,
        "workflow_state": WORKFLOW_AWAITING_EXPERT,
        "suggested_status": "awaiting_expert",
        "status": "awaiting_expert",
        "master_global_audit_trail": pipeline_meta.get("master_global_audit_trail"),
        "global_audit_trail": pipeline_meta.get("global_audit_trail"),
        "ai_connection_errors": ai_connection_errors,
        "rfi_paused": True,
        "pending_rfi_count": len(pending_rfi_requests or []),
        "orchestrator_halt": "RFI",
        "resolved_audit_trail": audit_trail,
    }


def _merge_expedient_metadata(case_id: str, prior_case_extras: dict | None) -> dict:
    """Fusiona extras en memoria con el dossier persistido en BD (si existe)."""
    merged = dict(prior_case_extras or {})
    cid = (case_id or "").strip()
    if not cid:
        return merged
    try:
        from database.client import get_case_expedient_metadata

        stored = get_case_expedient_metadata(cid)
        if stored:
            return {**stored, **merged}
    except Exception as exc:
        print(f"[RAG INTERCEPTOR] Aviso al cargar expediente {cid}: {exc}", flush=True)
    return merged


def _primary_evidence_path(image_paths: list | None) -> str:
    for src in image_paths or []:
        if src:
            return str(src)
    return ""


def _record_ai_failure(ai_errors: list[str], phase: str, exc: Exception) -> None:
    msg = str(exc).strip() or phase
    ai_errors.append(msg)
    notify_ai_error(msg)
    _council_log(f"[MoE] {phase} falló: {exc}")


def _forensic_serial_context(report: ForensicReport) -> str:
    """Texto estructurado para que el dictamen legacy use DATACIÓN y autenticidad por serie."""
    attrs = serial_decoding_dict(report)
    parts: list[str] = []
    for key in SERIAL_DECODING_FIELD_KEYS:
        val = (attrs.get(key) or "").strip()
        if val:
            parts.append(f"  · {key}: {val}")
    legacy_attrs = report.key_attributes or {}
    for key, val in legacy_attrs.items():
        if key in SERIAL_DECODING_FIELD_KEYS or not str(val).strip():
            continue
        if "serial" in key.casefold() or "serie" in key.casefold():
            parts.append(f"  · {key}: {val}")
    if not parts:
        summary = (report.technical_summary or "").strip()
        if "serial" in summary.casefold() or "serie" in summary.casefold():
            parts.append(f"  · technical_summary: {summary}")
        else:
            return ""
    return "[DECODIFICACIÓN DE SERIE — SALIDA AGENTE FORENSE]\n" + "\n".join(parts) + "\n"


def _forensic_serial_dictamen_appendix(report: ForensicReport) -> str:
    """Refuerzo al pie del dictamen cuando el JSON forense trae campos de serie."""
    attrs = serial_decoding_dict(report)
    raw = (attrs.get("serial_number_raw") or "").strip()
    fmt = (attrs.get("serial_format_analysis") or "").strip()
    dating = (attrs.get("serial_dating_inference") or "").strip()
    auth = (attrs.get("serial_authenticity_impact") or "").strip()
    if not any((raw, fmt, dating, auth)):
        return ""
    lines = [
        "\n\n---",
        "#### Decodificación de serie (peritaje forense)",
    ]
    if raw:
        lines.append(f"- **Número / referencia:** `{raw}`")
    if fmt:
        lines.append(f"- **Estructura:** {fmt}")
    lines.append("")
    lines.append("**DATACIÓN (lectura de serie)**")
    lines.append(dating or "Sin ventana temporal deducible solo por formato — verificar archivo de marca.")
    lines.append("")
    lines.append("**VERIFICACIÓN DE AUTENTICIDAD (coherencia del serial)**")
    lines.append(
        auth or "Indeterminado: el serial no confirma ni desmiente el relato sin tabla de numeración del fabricante."
    )
    return "\n".join(lines)


def _forensic_protocol_block(report: ForensicReport, rubric_version: int | None = None) -> str:
    dims = report.dimensions_mm
    dim_bits = []
    dim_rows = ()
    if dims is not None:
        dim_rows = (
            ("L", dims.length),
            ("A", dims.width),
            ("H", dims.height),
            ("Ø", dims.diameter),
        )
    for label, val in dim_rows:
        if val is not None:
            dim_bits.append(f"{label}={val} mm")
    dim_line = ", ".join(dim_bits) if dim_bits else "Pendiente de cotas verificadas en mano"

    attrs = "\n".join(f"  · {k}: {v}" for k, v in (report.key_attributes or {}).items()) or "  · —"
    materials = ", ".join(report.primary_materials) if report.primary_materials else "Por confirmar"
    signals = "\n".join(f"  - {s}" for s in report.authenticity_signals) or "  - —"
    anomalies = "\n".join(f"  - {a}" for a in report.anomalies_detected) or "  - Ninguna crítica"

    version_note = f" (protocolo v{rubric_version})" if rubric_version else ""
    base = (
        f"[BLOQUE FORENSE UNIVERSAL — {report.taxonomy_key}{version_note}]\n"
        f"Categoría pericial: {report.category_name}\n"
        f"Materiales primarios: {materials}\n"
        f"Pureza / grado: {report.purity_or_grade or '—'}\n"
        f"Peso verificado (g): {report.peso_gramos if report.peso_gramos is not None else '—'}\n"
        f"Peso / volumen (texto): {report.estimated_weight_or_volume or '—'}\n"
        f"Cotas forenses: {dim_line}\n"
        f"Atributos clave:\n{attrs}\n"
        f"Señales de autenticidad:\n{signals}\n"
        f"Anomalías:\n{anomalies}\n"
        f"Confianza forense: {report.confidence_score}%\n"
        f"Resumen técnico: {report.technical_summary}\n"
    )
    serial_ctx = _forensic_serial_context(report)
    if serial_ctx:
        base = base.rstrip() + "\n" + serial_ctx
    if report.expert_requests:
        user_lines = "\n".join(
            f"  {i}. [{r.request_type}] {r.direct_question}"
            for i, r in enumerate(report.expert_requests, 1)
        )
        base = (
            base.rstrip()
            + "\n[PETICIONES AL PERITO — TEXTO PÚBLICO]\n"
            + user_lines
            + "\n"
        )
    # global_audit_trail: no se inyecta al dictamen legacy (caja negra solo admin / JSON persistido).
    return base


def _merge_cad_seed(report: ForensicReport) -> dict:
    """Semilla CAD compatible con ui/blueprints (cotas en mm, sin categorías fijas)."""
    cad: dict = {}
    dims = report.dimensions_mm
    if report.peso_gramos is not None and "weight_g" not in cad:
        cad["weight_g"] = str(report.peso_gramos)
    if dims is not None:
        if dims.diameter is not None:
            cad["cota_a_mm"] = str(dims.diameter)
        if dims.width is not None:
            cad["cota_b_mm"] = str(dims.width)
        if dims.height is not None:
            cad["cota_c_mm"] = str(dims.height)
        if dims.length is not None:
            cad["cota_d_mm"] = str(dims.length)

    attrs = report.key_attributes or {}
    for key, value in attrs.items():
        lower = key.casefold()
        if "peso" in lower and value:
            cad.setdefault("weight_g", str(value))
        if "gema" in lower or "piedra" in lower:
            cad.setdefault("extra_observations", str(value))

    if report.estimated_weight_or_volume and "weight_g" not in cad:
        cad.setdefault("weight_g", report.estimated_weight_or_volume)

    if report.primary_materials:
        cad.setdefault(
            "extra_observations",
            f"Materiales: {', '.join(report.primary_materials)}",
        )
    item_type = str(report.item_type or "").strip()
    if item_type:
        cad.setdefault("jewelry_type", item_type)
    jewelry = report.jewelry_details
    if jewelry is not None:
        if jewelry.jewelry_typology:
            cad.setdefault("jewelry_type", jewelry.jewelry_typology)
        if jewelry.ring_style:
            cad["shank_profile"] = jewelry.ring_style
        if jewelry.setting_type:
            cad["setting_arch"] = jewelry.setting_type
    for attr_key, cad_key in (
        ("tipologia_objeto", "jewelry_type"),
        ("ring_style", "shank_profile"),
        ("setting_type", "setting_arch"),
        ("engaste", "setting_arch"),
    ):
        val = str((attrs or {}).get(attr_key) or "").strip()
        if val:
            cad.setdefault(cad_key, val)
    cad["forensic_taxonomy"] = report.taxonomy_key
    cad["forensic_category"] = report.category_name
    return cad


_MARKET_DICTAMEN_MARKER = "INTELIGENCIA DE MERCADO"


def _strip_prior_market_section(text: str, marker: str = _MARKET_DICTAMEN_MARKER) -> str:
    if not text or marker not in text:
        return str(text or "")
    return str(text).split(marker, 1)[0].rstrip()


def _merge_market_intelligence_into_notes(notes: str, report: MarketValuationReport | None) -> str:
    if report is None:
        return notes
    block = _market_intelligence_block(report)
    if not block:
        return notes
    cleaned = _strip_prior_market_section(notes)
    return f"{cleaned}\n\n{block}"


def _market_intelligence_block(report: MarketValuationReport | None) -> str:
    if report is None:
        return ""
    internals = "\n".join(
        f"  - {item.title} ({item.similarity_or_relevance}) · {item.notes[:180]}"
        for item in (report.internal_precedents_used or [])
    ) or "  - Sin precedentes internos indexados"
    externals = "\n".join(
        f"  - {item.title}: {item.price_estimate} · {item.notes[:140]}"
        for item in (report.external_comparables or [])
    ) or "  - Sin comparables externos destacados"
    cur = report.currency or "EUR"
    low = format_valuation_amount(report.estimated_value_low, currency=cur)
    high = format_valuation_amount(report.estimated_value_high, currency=cur)
    ceiling = format_valuation_amount(report.recommended_acquisition_ceiling, currency=cur)
    return (
        "[BLOQUE INTELIGENCIA DE MERCADO — RAG GALERÍA CH]\n"
        f"Rango estimado: {low} — {high}\n"
        f"Techo adquisición recomendado: {ceiling}\n"
        f"Tendencia de demanda: {report.demand_trend}\n"
        f"Precedentes internos (pgvector):\n{internals}\n"
        f"Comparables externos:\n{externals}\n"
        f"Razonamiento: {report.pricing_rationale}\n"
    )


def _market_banner_fields_from_dump(market: dict | MarketValuationReport | None) -> dict:
    """Proyecta la tasación MoE a campos que consumen NiceGUI (cabecera / autosave)."""
    if market is None:
        return {}
    if hasattr(market, "model_dump"):
        data = market.model_dump()
    elif isinstance(market, dict):
        data = dict(market)
    else:
        return {}
    cur = str(data.get("currency") or data.get("valuation_currency") or "EUR").strip()
    low_c = coerce_llm_valuation_amount(
        data.get("estimated_value_low") if data.get("estimated_value_low") not in (None, "") else data.get("valuation_low")
    )
    high_c = coerce_llm_valuation_amount(
        data.get("estimated_value_high") if data.get("estimated_value_high") not in (None, "") else data.get("valuation_high")
    )
    if (low_c == "" or low_c is None) and (high_c == "" or high_c is None):
        return {}
    range_label = format_valuation_band(low_c, high_c, currency=cur)
    try:
        low_f = float(low_c) if isinstance(low_c, (int, float)) else float(str(low_c).replace(",", "."))
        high_f = float(high_c) if isinstance(high_c, (int, float)) else float(str(high_c).replace(",", "."))
    except (TypeError, ValueError):
        low_f = high_f = None
    out = {"market_value_range": range_label, "market_valuation_report": data}
    if low_f is not None:
        out["market_valuation_low"] = low_f
        out["min_price"] = low_f
    if high_f is not None:
        out["market_valuation_high"] = high_f
        out["max_price"] = high_f
    return out


def _inject_header_market_band(dictamen_text: str, report: MarketValuationReport | None) -> str:
    """Inserta banda canónica al final del dictamen (prioridad en parsers de cabecera)."""
    if report is None or str(dictamen_text or "").startswith("[ERR"):
        return dictamen_text
    fields = _market_banner_fields_from_dump(report)
    low_f = fields.get("market_valuation_low")
    high_f = fields.get("market_valuation_high")
    if low_f is None or high_f is None:
        return dictamen_text
    low_i, high_i = int(round(low_f)), int(round(high_f))
    line = (
        f"\n\n---\n"
        f"**Mercado Secundario Minorista** | {low_i} € – {high_i} €\n"
    )
    return f"{dictamen_text.rstrip()}{line}"


def _close_investigation_state(
    stored: dict,
    draft_extras: dict,
    dictamen_text: str,
    market_dump: dict | None,
) -> tuple[dict, dict, dict, bool, int]:
    """Único cierre: transición de expediente y sello COMPLETED si hay tasación válida."""
    stored = apply_expedient_state_transition(stored, dictamen_text)
    draft_extras["workflow_state"] = stored.get("workflow_state")
    if str(stored.get("status") or "").lower() == "dictaminado":
        draft_extras["suggested_status"] = "dictaminado"
    projection = _seal_investigation_completion(
        stored,
        draft_extras,
        market_dump=market_dump if isinstance(market_dump, dict) else None,
    )
    draft_extras["workflow_state"] = stored.get("workflow_state")
    pending = pending_actionable_requests(stored, dictamen_text)
    paused = str(stored.get("workflow_state") or "").upper() == WORKFLOW_AWAITING_EXPERT
    return stored, draft_extras, projection, paused, len(pending)


def _rfi_contract(
    *,
    workflow_state: str,
    status: str,
    suggested_status: str | None,
    rfi_paused: bool,
    pending_rfi_count: int,
) -> dict:
    return {
        "workflow_state": workflow_state,
        "status": status,
        "suggested_status": suggested_status,
        "rfi_paused": bool(rfi_paused),
        "pending_rfi_count": int(pending_rfi_count or 0),
    }


def _seal_investigation_completion(
    pipeline_meta: dict,
    draft_extras: dict,
    *,
    market_dump: dict | None,
) -> dict:
    """Cierra la máquina de estados tras tasación completa (sin RFI)."""
    from utils.expedient_workflow import market_valuation_is_computed

    projection = _market_banner_fields_from_dump(market_dump)
    if projection:
        pipeline_meta.update({k: v for k, v in projection.items() if k != "market_valuation_report"})
        draft_extras.update({k: v for k, v in projection.items() if k != "market_valuation_report"})
    if not market_valuation_is_computed(market_dump or {}):
        return projection
    pipeline_meta["status"] = "dictaminado"
    pipeline_meta["workflow_state"] = WORKFLOW_COMPLETED
    draft_extras["workflow_state"] = WORKFLOW_COMPLETED
    draft_extras["suggested_status"] = "dictaminado"
    _council_log("[MoE] Pipeline cerrado — status=dictaminado, workflow=COMPLETED")
    return projection


def _append_market_dictamen(dictamen_text: str, report: MarketValuationReport | None) -> str:
    if not report:
        return dictamen_text

    marcador_mercado = "## 📈 INTELIGENCIA DE MERCADO Y ARBITRAJE"
    if marcador_mercado in dictamen_text:
        dictamen_text = dictamen_text.split(marcador_mercado)[0]

    currency = _md_value(getattr(report, "currency", None), "EUR")
    low = _md_value(getattr(report, "estimated_value_low", None))
    high = _md_value(getattr(report, "estimated_value_high", None))
    ceiling = _md_value(getattr(report, "recommended_acquisition_ceiling", None))
    verdict = _md_value(getattr(report, "investment_verdict", None), "Pendiente de análisis de inversión.")
    impact = _md_value(getattr(report, "conservation_impact_note", None))
    demand = _md_value(getattr(report, "demand_trend", None))
    liquidity = _md_value(getattr(report, "liquidity_speed", None))
    confidence = getattr(report, "confidence_score", None)
    confidence_label = f"{confidence}%" if confidence not in (None, "") else "—"
    rationale = _md_value(getattr(report, "pricing_rationale", None), "Sin justificación adicional.")
    block = f"""
{marcador_mercado}

### Veredicto de Inversión

{verdict}

### Métricas financieras ({currency})

| Indicador | Importe | Notas |
| :--- | :--- | :--- |
| Valor de Mercado | {low} – {high} | Precio realista estimado en mercado secundario. |
| Techo de adquisición | {ceiling} | No superar este coste para garantizar margen. |
| Impacto del estado | {impact} | Penalización o plusvalía por estado de conservación. |

### Termómetro del Mercado

- Nivel de demanda: {demand}
- Liquidez estimada: {liquidity}
- Confianza de la tasación: {confidence_label}

### Justificación y análisis de valor

{rationale}
"""
    return f"{dictamen_text.rstrip()}\n\n{block}"


def _append_forensic_dictamen(dictamen_text: str, report: ForensicReport) -> str:
    if str(dictamen_text).startswith("[ERR"):
        return dictamen_text

    marcador_forense = "## 🔎 PERITAJE FORENSE Y FICHA TÉCNICA"
    if marcador_forense in dictamen_text:
        dictamen_text = dictamen_text.split(marcador_forense)[0]

    # Formatear listas a texto limpio
    materiales = ", ".join(report.primary_materials) if report.primary_materials else "No especificados"
    anomalias = ", ".join(report.anomalies_detected) if report.anomalies_detected else "Ninguna detectada"
    title = _md_value(getattr(report, "suggested_title", None), "Pieza sin título")
    category = _md_value(getattr(report, "category_name", None))
    item_type = _md_value(getattr(report, "item_type", None))
    purity = _md_value(getattr(report, "purity_or_grade", None))
    summary = _md_value(getattr(report, "technical_summary", None), "Sin resumen técnico.")
    serial = "Sí" if getattr(report, "has_factory_serial", False) else "No"

    block = f"""
{marcador_forense}

### {title}

### Especificaciones Físicas

| Característica | Detalle |
| :--- | :--- |
| Categoría / tipo | {category} — {item_type} |
| Materiales y ley | {materiales} (pureza: {purity}) |
| Peso / medidas | {_format_peso_gramos(report.peso_gramos)} / {_format_dimensions_mm(report.dimensions_mm)} |
| Identificación | Serie o referencia visible: {serial} |

### Estado de conservación y anomalías

{anomalias}

### Resumen técnico

{summary}
"""
    # Mantener el apéndice de la serie si existe
    block += _forensic_serial_dictamen_appendix(report)
    return f"{dictamen_text.rstrip()}\n\n{block}"


def _logistics_intelligence_block(report: LogisticsArbitrageReport | None) -> str:
    if report is None:
        return ""
    alerts = "\n".join(f"  - {a}" for a in (report.regulatory_alerts or [])) or "  - Ninguna alerta crítica"
    cites = "SÍ — revisión CITES/patrimonio" if report.cites_or_restricted_materials else "No detectada en esta fase"
    routes = "\n".join(
        (
            f"  - {r.hub_city}: venta est. {r.estimated_sale_price:.0f} EUR | "
            f"comisión {r.auction_or_broker_fee_pct:.1f}% | aranceles/IVA {r.import_duty_vat_pct:.1f}% | "
            f"transporte+seguro {r.shipping_insurance_cost:.0f} EUR | neto {r.net_proceeds_estimate:.0f} EUR"
        )
        for r in (report.route_comparison or [])
    ) or "  - Sin rutas calculadas"
    return (
        "[BLOQUE LOGÍSTICA Y ARBITRAJE INTERNACIONAL]\n"
        f"HS Code estimado: {report.hs_code_estimate} — {report.hs_code_description}\n"
        f"Alertas regulatorias:\n{alerts}\n"
        f"CITES / materiales restringidos: {cites}\n"
        f"Hub primario: {report.recommended_primary_hub} · Respaldo: {report.recommended_backup_hub}\n"
        f"Precio máximo compra recomendado: {report.recommended_max_buy_price:.2f} EUR\n"
        f"Comparativa de plazas:\n{routes}\n"
        f"Margen neto: {report.net_margin_rationale}\n"
    )


def _append_logistics_dictamen(dictamen_text: str, report: LogisticsArbitrageReport | None) -> str:
    if report is None or str(dictamen_text).startswith("[ERR"):
        return dictamen_text

    table_lines = [
        "| Plaza | Venta est. (EUR) | Comisión % | Aranceles/IVA % | Transporte+seguro | Neto (EUR) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for row in report.route_comparison or []:
        table_lines.append(
            f"| {row.hub_city} | {row.estimated_sale_price:.0f} | {row.auction_or_broker_fee_pct:.1f} | "
            f"{row.import_duty_vat_pct:.1f} | {row.shipping_insurance_cost:.0f} | {row.net_proceeds_estimate:.0f} |"
        )
    table = "\n".join(table_lines)
    cites_line = (
        "**⚠️ CITES / materiales restringidos:** Sí — requiere despacho especializado.\n"
        if report.cites_or_restricted_materials
        else "**CITES / materiales restringidos:** No señalados en esta fase.\n"
    )
    alerts = "\n".join(f"- {a}" for a in (report.regulatory_alerts or [])) or "- Sin alertas adicionales"
    block = (
        "\n\n---\n"
        "### 🌍 Logística, Aduanas y Arbitraje Internacional\n"
        f"- **HS Code estimado:** `{report.hs_code_estimate}` — {report.hs_code_description}\n"
        f"{cites_line}"
        f"- **Hub recomendado:** {report.recommended_primary_hub} (respaldo: {report.recommended_backup_hub})\n"
        f"- **Precio máximo de compra:** {report.recommended_max_buy_price:.2f} EUR\n\n"
        f"**Alertas regulatorias:**\n{alerts}\n\n"
        f"**Comparativa de plazas internacionales:**\n{table}\n\n"
        f"**Razonamiento de margen neto:** {report.net_margin_rationale}\n"
    )
    return f"{dictamen_text.rstrip()}{block}"


class ExpertCouncilOrchestrator:
    """Coordina el agente forense universal y el dictamen legado compatible con NiceGUI."""

    def __init__(
        self,
        forensic_agent: UniversalForensicAgent | None = None,
        legacy_agent: LocalAIAgent | None = None,
        market_agent: MarketIntelligenceAgent | None = None,
        logistics_agent: LogisticsArbitrageAgent | None = None,
    ):
        self.forensic_agent = forensic_agent or UniversalForensicAgent()
        self.legacy_agent = legacy_agent
        self.market_agent = market_agent or MarketIntelligenceAgent()
        self.logistics_agent = logistics_agent or LogisticsArbitrageAgent()

    def run_investigation(
        self,
        object_description: str,
        context_notes: str,
        image_paths: list | None,
        case_id: str,
        legacy_agent: LocalAIAgent | None = None,
        supplemental_instructions: str = "",
        prior_forensic_report: dict | None = None,
        prior_case_extras: dict | None = None,
        user_email: str | None = None,
    ) -> dict:
        print("[TEST RAG] Orquestador iniciado", flush=True)
        merged_extras = dict(prior_case_extras or {})
        if (user_email or "").strip():
            merged_extras["user_email"] = (user_email or "").strip()
        try:
            return self._run_investigation_pipeline(
                object_description=object_description,
                context_notes=context_notes,
                image_paths=image_paths,
                case_id=case_id,
                legacy_agent=legacy_agent,
                supplemental_instructions=supplemental_instructions,
                prior_forensic_report=prior_forensic_report,
                prior_case_extras=merged_extras,
                user_email=(user_email or merged_extras.get("user_email") or "").strip() or None,
            )
        except Exception as exc:
            prior_extras = _merge_expedient_metadata(case_id, prior_case_extras)
            return _build_fatal_pipeline_response(
                case_id,
                exc,
                prior_extras=prior_extras,
            )

    def _run_investigation_pipeline(
        self,
        *,
        object_description: str,
        context_notes: str,
        image_paths: list | None,
        case_id: str,
        legacy_agent: LocalAIAgent | None = None,
        supplemental_instructions: str = "",
        prior_forensic_report: dict | None = None,
        prior_case_extras: dict | None = None,
        user_email: str | None = None,
    ) -> dict:
        agent = legacy_agent or self.legacy_agent
        if agent is None:
            return {
                "dictamen_text": "[ERR_L2_ORCHESTRATOR_NO_AGENT]: Agente legado no configurado.",
                "forensic_report": None,
                "market_valuation_report": None,
                "logistics_arbitrage_report": None,
                "draft_extras": {},
                **_rfi_contract(
                    workflow_state=WORKFLOW_ERROR,
                    status="error",
                    suggested_status="error",
                    rfi_paused=False,
                    pending_rfi_count=0,
                ),
            }

        prior_extras = _merge_expedient_metadata(case_id, prior_case_extras)
        if (user_email or "").strip():
            prior_extras["user_email"] = (user_email or "").strip()
        pipeline_user_email = (prior_extras.get("user_email") or "").strip() or get_current_user_email()
        if pipeline_user_email:
            prior_extras["user_email"] = pipeline_user_email
        if (case_id or "").strip():
            prior_extras["case_id"] = (case_id or "").strip()
        from utils.resolved_audit_trail import bootstrap_resolved_audit_trail

        resolved_audit_trail = bootstrap_resolved_audit_trail(prior_extras)
        prior_extras["resolved_audit_trail"] = resolved_audit_trail

        rag_gallery_precedents: list[dict] = []
        # RAG: antes de expert_requests, estados de workflow y llamadas a agentes.
        if not prior_forensic_report:
            try:
                rag_outcome = run_rag_intercept(
                    evidencia_texto=context_notes,
                    evidencia_imagen_url=_primary_evidence_path(image_paths),
                    object_description=(
                        str(prior_extras.get("custom_title") or "").strip()
                        or object_description
                    ),
                    exclude_case_id=(case_id or "").strip() or None,
                    expedient_meta=prior_extras,
                )
                rag_gallery_precedents = list(rag_outcome.get("precedents") or [])
                rag_match = rag_outcome.get("bypass_match")
                if rag_match:
                    score = float(rag_match.get("similarity") or 0.0)
                    source = rag_match.get("case_id")
                    print(
                        f"[RAG INTERCEPTOR] 🟢 BYPASS ESTRICTO activado. "
                        f"case_id={source} top_score={score:.4f}",
                        flush=True,
                    )
                    return build_investigation_payload_from_rag_match(
                        rag_match,
                        target_case_id=case_id,
                        object_description=object_description,
                    )
                precedent_block = build_gallery_precedents_context_block(rag_gallery_precedents)
                if precedent_block:
                    context_notes = f"{precedent_block}\n\n{context_notes}"
                    print(
                        f"[RAG INTERCEPTOR] 🟡 Sin bypass · {len(rag_gallery_precedents)} "
                        "precedente(s) inyectados al contexto de agentes.",
                        flush=True,
                    )
                else:
                    print("[RAG INTERCEPTOR] 🟡 Objeto inédito. Despertando enjambre...", flush=True)
            except Exception as e:
                print(
                    f"[RAG INTERCEPTOR] 🔴 ERROR CRÍTICO: {e}. Fallback al enjambre.",
                    flush=True,
                )

        expert_entries = normalize_expert_evidence(prior_extras.get("expert_evidence"))
        expert_directive = build_expert_resolution_prompt_block(expert_entries)
        clean_user_notes = context_notes
        if prior_forensic_report:
            resolved_block = build_resolved_requests_context_block(
                prior_forensic_report if isinstance(prior_forensic_report, dict) else None,
                prior_extras.get("question_answers"),
                audit_trail=resolved_audit_trail,
            )
            if resolved_block:
                context_notes = f"{resolved_block}\n\n{context_notes}"
        if expert_directive:
            context_notes = f"{expert_directive}\n\n{context_notes}"
            if supplemental_instructions:
                supplemental_instructions = f"{expert_directive}\n\n{supplemental_instructions}"
            else:
                supplemental_instructions = expert_directive

        paths = list(image_paths or [])
        for extra_path in expert_evidence_image_paths(expert_entries):
            if extra_path and extra_path not in paths:
                paths.append(extra_path)
        forensic_report: ForensicReport | None = None
        market_report: MarketValuationReport | None = None
        logistics_report: LogisticsArbitrageReport | None = None
        rubric_version: int | None = None
        successful_queries: list[str] = []
        forensic_dump = None
        market_dump = None
        logistics_dump = None
        ai_connection_errors: list[str] = []

        _council_log("[CONSEJO 1/3] Agente forense universal · protocolo y peritaje multimodal")

        current_lens_sig = _image_path_signature(paths)
        cached_lens_context = str(prior_extras.get("lens_visual_context") or "").strip()
        cached_lens_matches = prior_extras.get("lens_visual_matches") or []
        if not isinstance(cached_lens_matches, list):
            cached_lens_matches = []
        cached_lens_paths = prior_extras.get("lens_analyzed_paths") or []
        cached_sig = set(_image_path_signature(cached_lens_paths if isinstance(cached_lens_paths, list) else []))
        lens_cache_covers_paths = bool(cached_sig) and set(current_lens_sig).issubset(cached_sig)
        if prior_forensic_report and lens_cache_covers_paths and (cached_lens_context or cached_sig):
            lens_context = cached_lens_context
            prior_extras["lens_visual_matches"] = cached_lens_matches
            _council_log(
                "[VISIÓN] Caché Google Lens reutilizada (sin fotografías nuevas en reanudación RFI)."
            )
        else:
            lens_context, lens_matches = get_visual_context_and_matches(
                paths,
                case_id=case_id,
                user_email=pipeline_user_email,
            )
            prior_extras["lens_visual_context"] = lens_context or ""
            prior_extras["lens_visual_matches"] = list(lens_matches or [])
            prior_extras["lens_analyzed_paths"] = current_lens_sig
            _council_log("[VISIÓN] Búsqueda inversa ejecutada y guardada en caché del expediente.")
        if lens_context and lens_context not in context_notes:
            context_notes = f"{lens_context}\n\n{context_notes}"

        try:
            forensic_report = self.forensic_agent.appraise(
                object_description,
                context_notes,
                paths,
                case_id=case_id,
                expert_resolution_directive=expert_directive,
                user_email=pipeline_user_email,
                lens_visual_matches=list(prior_extras.get("lens_visual_matches") or []),
            )
        except Exception as exc:
            _record_ai_failure(ai_connection_errors, "Agente forense", exc)
            forensic_report = None
        if forensic_report is not None:
            from database.client import get_domain_rubric

            row = get_domain_rubric(forensic_report.taxonomy_key)
            rubric_version = int(row.version) if row else 1

        enriched_notes = context_notes
        if forensic_report is not None:
            enriched_notes = (
                f"{context_notes}\n\n{_forensic_protocol_block(forensic_report, rubric_version)}"
            )
        if supplemental_instructions:
            enriched_notes = f"{enriched_notes}\n\n{supplemental_instructions}"

        parsed_forensic: ForensicReport | None = None
        if forensic_report is not None:
            try:
                parsed_forensic = (
                    forensic_report
                    if isinstance(forensic_report, ForensicReport)
                    else ForensicReport.model_validate(forensic_report)
                )
            except ValidationError as exc:
                _record_ai_failure(ai_connection_errors, "Validación forense (Pydantic)", exc)
                parsed_forensic = None

        expedient_custom_title = ""
        if parsed_forensic is not None:
            if prior_forensic_report is not None:
                parsed_forensic = merge_preguntas_resueltas(prior_forensic_report, parsed_forensic)
            parsed_forensic = deduplicate_forensic_expert_requests(parsed_forensic)
            parsed_forensic = prune_expert_requests_against_resolved(parsed_forensic)
            expedient_custom_title = _resolve_expedient_title(parsed_forensic, fallback=object_description)
            _council_log(f"[FORENSE] Título de expediente — {expedient_custom_title}")

        pending_rfi_requests: list[dict] = []
        if parsed_forensic is not None:
            probe_meta = {
                "forensic_report": _materialize_forensic_for_storage(
                    parsed_forensic,
                    resolved_audit_trail=resolved_audit_trail,
                ),
                "question_answers": prior_extras.get("question_answers") or {},
            }
            pending_rfi_requests = pending_actionable_requests(probe_meta, "")
        if parsed_forensic is not None and pending_rfi_requests:
            _council_log(
                f"[RFI] HALT orquestador — {len(pending_rfi_requests)} expert_request(s); "
                "tasador y logística prohibidos hasta Mesa de Auditoría"
            )
            return _orchestrator_halt_for_rfi(
                parsed_forensic=parsed_forensic,
                prior_extras=prior_extras,
                expert_entries=expert_entries,
                pending_rfi_requests=pending_rfi_requests,
                expedient_custom_title=expedient_custom_title,
                case_id=case_id,
                object_description=object_description,
                ai_connection_errors=ai_connection_errors,
            )

        _council_log("[CONSEJO 2/3] Inteligencia de mercado · RAG galería + Tool Calling Tasador")
        _council_log("[2/4] Búsqueda web delegada al Tool Calling del Tasador (FinOps bypass)")
        web_context = "—"
        successful_queries: list[str] = []

        try:
            market_handoff = build_forensic_to_market_handoff(
                parsed_forensic,
                expert_entries=expert_entries,
            )
            market_model = self.market_agent.analyze(
                parsed_forensic,
                object_description,
                clean_user_notes,
                web_context,
                case_id,
                prior_market_report=prior_extras.get("market_valuation_report"),
                expert_resolution_directive=expert_directive,
                user_email=pipeline_user_email,
                expert_entries=expert_entries,
                forensic_handoff=market_handoff,
                lens_visual_matches=list(prior_extras.get("lens_visual_matches") or []),
                evidence_image_paths=list(paths or []),
            )
        except ValidationError as exc:
            _record_ai_failure(ai_connection_errors, "Validación tasación (Pydantic)", exc)
            market_model = None
        except Exception as exc:
            _record_ai_failure(ai_connection_errors, "Agente de tasación", exc)
            market_model = None
        if market_model is not None:
            market_report = market_model
            if prior_extras.get("market_valuation_report"):
                market_report = merge_market_audit_trail(
                    prior_extras.get("market_valuation_report"), market_report
                )
            enriched_notes = _merge_market_intelligence_into_notes(enriched_notes, market_report)
            if web_context:
                enriched_notes = f"{enriched_notes}\n\n[CONTEXTO WEB DE MERCADO]\n{web_context}"

        _council_log("[CONSEJO 3/3] Logística, aduanas y arbitraje internacional")
        if BYPASS_INACTIVE_AGENTS:
            _council_log(
                "[CONSEJO 3/3] Logística y aduanas · [DORMIDO/BYPASS TEMPORAL FinOps]"
            )
            logistics_model = None
        else:
            try:
                logistics_model = self.logistics_agent.analyze(
                    parsed_forensic,
                    market_report,
                    object_description,
                    context_notes,
                    case_id,
                )
            except Exception as exc:
                _record_ai_failure(ai_connection_errors, "Agente logístico", exc)
                logistics_model = None
        logistics_report = logistics_model
        if prior_extras.get("logistics_arbitrage_report"):
            logistics_report = merge_logistics_audit_trail(
                prior_extras.get("logistics_arbitrage_report"), logistics_report
            )
        enriched_notes = f"{enriched_notes}\n\n{_logistics_intelligence_block(logistics_report)}"

        _council_log("[MoE] Dictamen integrado · tasación y Buyer Search (agente legado)")
        if BYPASS_INACTIVE_AGENTS:
            _council_log("[MoE] Dictamen integrado · [DORMIDO/BYPASS TEMPORAL FinOps]")
            dictamen_text = _DICTAMEN_INTEGRADO_BYPASS_PLACEHOLDER
        else:
            try:
                dictamen_text = agent.analyze_evidence(
                    object_description=object_description,
                    context_notes=enriched_notes,
                    image_paths=paths,
                    case_id=case_id,
                    persist_case=False,
                )
            except GeminiAPIError as exc:
                _record_ai_failure(ai_connection_errors, "Dictamen integrado (Gemini)", exc)
                dictamen_text = f"[ERR_L3_GEMINI_INFERENCE_FAILED]: {exc}"
            except Exception as exc:
                _record_ai_failure(ai_connection_errors, "Dictamen integrado", exc)
                dictamen_text = f"[ERR_L3_GEMINI_INFERENCE_FAILED]: {exc}"
        if str(dictamen_text or "").startswith("[ERR"):
            notify_ai_error(str(dictamen_text))
            if str(dictamen_text) not in ai_connection_errors:
                ai_connection_errors.append(str(dictamen_text))

        if parsed_forensic is not None and prior_forensic_report:
            parsed_forensic = merge_forensic_historical_fields(prior_forensic_report, parsed_forensic)

        if parsed_forensic is not None:
            forensic_dump = _materialize_forensic_for_storage(
                parsed_forensic,
                resolved_audit_trail=resolved_audit_trail,
            )
        elif forensic_report is not None:
            try:
                if hasattr(forensic_report, "model_dump"):
                    forensic_dump = _forensic_report_dict(ForensicReport.model_validate(forensic_report))
                else:
                    forensic_dump = dict(forensic_report)
            except ValidationError as exc:
                _record_ai_failure(ai_connection_errors, "Validación forense al serializar (Pydantic)", exc)
                forensic_dump = dict(forensic_report) if isinstance(forensic_report, dict) else None

        if market_report is not None:
            market_dump = market_report.model_dump()
        if logistics_report is not None:
            logistics_dump = logistics_report.model_dump()

        if parsed_forensic is not None:
            dictamen_text = _append_forensic_dictamen(dictamen_text, parsed_forensic)
        dictamen_text = _append_market_dictamen(dictamen_text, market_report)
        dictamen_text = _inject_header_market_band(dictamen_text, market_report)
        dictamen_text = _append_logistics_dictamen(dictamen_text, logistics_report)
        dictamen_text = renumber_markdown_headers(dictamen_text)

        draft_extras: dict = {}
        if parsed_forensic is not None:
            draft_extras = {
                "domain_taxonomy": parsed_forensic.taxonomy_key,
                "forensic_report": _materialize_forensic_for_storage(
                    parsed_forensic,
                    resolved_audit_trail=resolved_audit_trail,
                ),
                "cad_blueprint": _merge_cad_seed(parsed_forensic),
                "object_description_hint": parsed_forensic.category_name,
                "custom_title": expedient_custom_title,
                "successful_queries": successful_queries,
                "expert_evidence": expert_entries,
                "resolved_audit_trail": resolved_audit_trail,
                "question_answers": prior_extras.get("question_answers") or {},
                "resolved_questions": prior_extras.get("resolved_questions") or [],
            }
        elif expert_entries:
            draft_extras = {"expert_evidence": expert_entries}
        if market_dump is not None:
            draft_extras["market_valuation_report"] = market_dump
        if logistics_dump is not None:
            draft_extras["logistics_arbitrage_report"] = logistics_dump
        if expert_entries:
            draft_extras["expert_evidence"] = expert_entries
        draft_extras["question_answers"] = prior_extras.get("question_answers") or {}
        draft_extras["resolved_audit_trail"] = list(resolved_audit_trail or [])
        draft_extras.setdefault("resolved_questions", prior_extras.get("resolved_questions") or [])
        if pipeline_user_email:
            draft_extras["user_email"] = pipeline_user_email
        draft_extras["lens_visual_context"] = prior_extras.get("lens_visual_context") or ""
        draft_extras["lens_visual_matches"] = list(prior_extras.get("lens_visual_matches") or [])
        draft_extras["lens_analyzed_paths"] = list(prior_extras.get("lens_analyzed_paths") or [])
        dossier_seed = {
            "forensic_report": forensic_dump or prior_forensic_report or {},
            "market_valuation_report": market_dump or prior_extras.get("market_valuation_report") or {},
            "logistics_arbitrage_report": logistics_dump or prior_extras.get("logistics_arbitrage_report") or {},
            "expert_evidence": expert_entries,
        }
        legacy_metrics = agent.drain_api_metrics()
        if legacy_metrics:
            dossier_seed["global_audit_trail"] = append_api_metrics_lines(
                dossier_seed.get("global_audit_trail"),
                legacy_metrics,
            )
        propagate_audit_trail_to_root(dossier_seed)
        sync_master_global_audit_trail(dossier_seed)
        if dossier_seed.get("master_global_audit_trail"):
            draft_extras["master_global_audit_trail"] = dossier_seed["master_global_audit_trail"]
        if dossier_seed.get("global_audit_trail"):
            draft_extras["global_audit_trail"] = dossier_seed["global_audit_trail"]

        pipeline_meta = {
            **dossier_seed,
            "domain_taxonomy": draft_extras.get("domain_taxonomy") or "",
            "question_answers": prior_extras.get("question_answers") or {},
            "resolved_questions": prior_extras.get("resolved_questions") or [],
            "resolved_audit_trail": resolved_audit_trail,
            "status": prior_extras.get("status") or "draft",
        }
        if pipeline_user_email:
            pipeline_meta["user_email"] = pipeline_user_email
        pipeline_meta["lens_visual_context"] = prior_extras.get("lens_visual_context") or ""
        pipeline_meta["lens_visual_matches"] = list(prior_extras.get("lens_visual_matches") or [])
        pipeline_meta["lens_analyzed_paths"] = list(prior_extras.get("lens_analyzed_paths") or [])
        pipeline_meta, draft_extras, banner_projection, rfi_paused, pending_rfi_count = (
            _close_investigation_state(
                pipeline_meta,
                draft_extras,
                dictamen_text,
                market_dump if isinstance(market_dump, dict) else None,
            )
        )

        if (case_id or "").strip() and forensic_dump:
            from database.client import sync_case_embedding_from_expedient

            try:
                sync_case_embedding_from_expedient(case_id, pipeline_meta, dictamen_text)
            except Exception as exc:
                print(f"[RAG] Indexación post-MoE omitida ({case_id}): {exc}", flush=True)

        return {
            "dictamen_text": dictamen_text,
            "forensic_report": forensic_dump,
            "market_valuation_report": market_dump,
            "logistics_arbitrage_report": logistics_dump,
            "draft_extras": draft_extras,
            "custom_title": expedient_custom_title or draft_extras.get("custom_title"),
            "status": pipeline_meta.get("status"),
            "workflow_state": pipeline_meta.get("workflow_state"),
            "suggested_status": draft_extras.get("suggested_status"),
            "market_value_range": banner_projection.get("market_value_range")
            or draft_extras.get("market_value_range"),
            "market_valuation_low": banner_projection.get("market_valuation_low")
            or draft_extras.get("market_valuation_low"),
            "market_valuation_high": banner_projection.get("market_valuation_high")
            or draft_extras.get("market_valuation_high"),
            "min_price": banner_projection.get("min_price") or draft_extras.get("min_price"),
            "max_price": banner_projection.get("max_price") or draft_extras.get("max_price"),
            "master_global_audit_trail": draft_extras.get("master_global_audit_trail"),
            "global_audit_trail": draft_extras.get("global_audit_trail"),
            "resolved_audit_trail": resolved_audit_trail,
            "ai_connection_errors": ai_connection_errors,
            **_rfi_contract(
                workflow_state=str(pipeline_meta.get("workflow_state") or WORKFLOW_EN_EVALUACION),
                status=str(pipeline_meta.get("status") or "draft"),
                suggested_status=draft_extras.get("suggested_status"),
                rfi_paused=rfi_paused,
                pending_rfi_count=pending_rfi_count,
            ),
        }

    def recalculate_market_and_buyers(
        self,
        *,
        case_id: str,
        metadata: dict,
        object_description: str,
        context_notes: str,
        dictamen_text: str,
        case_folder: str,
        legacy_agent: LocalAIAgent | None = None,
        force_bypass: bool = False,
        user_email: str | None = None,
        evidence_image_paths: list[str] | None = None,
    ) -> dict:
        """Recálculo parcial: tasación MoE + dictamen buyers; preserva global_audit_trail."""
        agent = legacy_agent or self.legacy_agent
        if agent is None:
            return {
                "dictamen_text": "[ERR] Agente legado no configurado.",
                "market_valuation_report": metadata.get("market_valuation_report"),
                **_rfi_contract(
                    workflow_state=str((metadata or {}).get("workflow_state") or WORKFLOW_ERROR),
                    status=str((metadata or {}).get("status") or "error"),
                    suggested_status="error",
                    rfi_paused=False,
                    pending_rfi_count=0,
                ),
            }

        metadata = dict(metadata or {})
        if (user_email or "").strip():
            metadata["user_email"] = (user_email or "").strip()
        prior_market = metadata.get("market_valuation_report") or {}
        pipeline_user_email = (metadata.get("user_email") or "").strip() or get_current_user_email()
        if pipeline_user_email:
            metadata["user_email"] = pipeline_user_email
        if (case_id or "").strip():
            metadata["case_id"] = (case_id or "").strip()
        parsed_forensic: ForensicReport | None = None
        forensic_raw = metadata.get("forensic_report") or {}
        expert_entries = normalize_expert_evidence(metadata.get("expert_evidence"))
        expert_directive = build_expert_resolution_prompt_block(expert_entries)
        clean_user_notes = context_notes
        ai_connection_errors: list[str] = []
        valuation_preserved_from_prior = False
        rfi_snapshot = get_expedient_rfi_snapshot(
            metadata,
            dictamen_text,
            metadata.get("question_answers"),
        )
        pending_recalc = list(rfi_snapshot.get("pending_requests") or [])
        rfi_blocked = bool(rfi_snapshot.get("is_paused")) and not expert_directive and not force_bypass

        # Bloqueo solo si no hay override manual y no hay evidencia
        if rfi_blocked:
            _council_log(
                f"[RFI] Recálculo mercado bloqueado — {len(pending_recalc)} expert_request(s) pendientes sin respuesta"
            )
            return {
                "dictamen_text": dictamen_text,
                "market_valuation_report": prior_market or None,
                "ai_connection_errors": ai_connection_errors,
                "orchestrator_halt": "RFI",
                "global_audit_trail": metadata.get("global_audit_trail"),
                "master_global_audit_trail": metadata.get("master_global_audit_trail"),
                "pending_rfi_questions": [
                    expert_request_direct_question(rec)
                    for rec in pending_recalc
                    if expert_request_direct_question(rec)
                ],
                "valuation_preserved_from_prior": False,
                **_rfi_contract(
                    workflow_state=WORKFLOW_AWAITING_EXPERT,
                    status="awaiting_expert",
                    suggested_status="awaiting_expert",
                    rfi_paused=True,
                    pending_rfi_count=len(pending_recalc),
                ),
            }
        elif pending_recalc and (expert_directive or force_bypass):
            motivo = "Evidencia experta detectada" if expert_directive else "Override manual forzado"
            _council_log(f"[RFI] Bypass de barrera: {motivo}. Desbloqueando recálculo de mercado.")
        if isinstance(forensic_raw, dict) and forensic_raw:
            try:
                parsed_forensic = ForensicReport.model_validate(forensic_raw)
            except ValidationError as exc:
                _record_ai_failure(ai_connection_errors, "Validación forense (Pydantic)", exc)
                parsed_forensic = None
            except Exception:
                parsed_forensic = None

        _council_log("[2/4] Búsqueda web delegada al Tool Calling del Tasador (FinOps bypass)")
        web_context = "—"
        successful_queries: list[str] = []

        from agents.documentary_search import backfill_documentary_references

        updated_forensic_dump = backfill_documentary_references(
            parsed_forensic if parsed_forensic is not None else forensic_raw,
            lens_visual_matches=list(metadata.get("lens_visual_matches") or []),
            case_id=case_id,
            user_email=pipeline_user_email,
            client=getattr(self.forensic_agent, "client", None),
            model_name=getattr(self.forensic_agent, "model_name", None),
        )
        forensic_for_market = updated_forensic_dump or parsed_forensic or forensic_raw

        try:
            market_handoff = build_forensic_to_market_handoff(
                forensic_for_market,
                expert_entries=expert_entries,
            )
            market_model = self.market_agent.analyze(
                parsed_forensic,
                object_description,
                clean_user_notes,
                web_context,
                case_id,
                prior_market_report=None,
                expert_resolution_directive=expert_directive,
                user_email=pipeline_user_email,
                expert_entries=expert_entries,
                forensic_handoff=market_handoff,
                lens_visual_matches=list(metadata.get("lens_visual_matches") or []),
                evidence_image_paths=_resolve_recalc_evidence_images(
                    case_folder,
                    metadata,
                    preferred_paths=evidence_image_paths,
                ),
            )
        except ValidationError as exc:
            _record_ai_failure(ai_connection_errors, "Validación tasación (Pydantic)", exc)
            market_model = None
        except Exception as exc:
            _record_ai_failure(ai_connection_errors, "Agente de tasación", exc)
            market_model = None
        market_report: MarketValuationReport | None = market_model
        if market_report is not None and prior_market:
            market_report = merge_market_audit_trail(prior_market, market_report)
        preserved_market_dump: dict | None = None
        if market_report is not None:
            new_dump_probe = market_report.model_dump()
            prior_valid = isinstance(prior_market, dict) and market_valuation_is_computed(prior_market)
            new_valid = market_valuation_is_computed(new_dump_probe)
            prior_valid_count, prior_conf = _market_visual_support_metrics(prior_market)
            new_valid_count, new_conf = _market_visual_support_metrics(new_dump_probe)
            visual_evidence_degraded = new_valid_count == 0 and (
                prior_valid_count > 0 or prior_conf > new_conf
            )
            if prior_valid and (not new_valid or visual_evidence_degraded):
                valuation_preserved_from_prior = True
                guard_line = (
                    "[VALUATION_GUARD] Recálculo sin comparables visuales válidos: se preserva la "
                    "valoración previa consolidada para evitar degradación a EN EVALUACIÓN."
                )
                preserved_market_dump = dict(prior_market)
                mkt_trail = [
                    str(line).strip()
                    for line in (preserved_market_dump.get("global_audit_trail") or [])
                    if str(line).strip()
                ]
                for line in new_dump_probe.get("global_audit_trail") or []:
                    text = str(line).strip()
                    if text and text not in mkt_trail:
                        mkt_trail.append(text)
                if guard_line not in mkt_trail:
                    mkt_trail.append(guard_line)
                preserved_market_dump["global_audit_trail"] = mkt_trail

        notes_for_legacy = clean_user_notes
        if expert_directive:
            notes_for_legacy = f"{expert_directive}\n\n{notes_for_legacy}"
        if market_report is not None and not valuation_preserved_from_prior:
            notes_for_legacy = _merge_market_intelligence_into_notes(notes_for_legacy, market_report)
        if web_context:
            notes_for_legacy = f"{notes_for_legacy}\n\n[CONTEXTO WEB DE MERCADO]\n{web_context}"

        if valuation_preserved_from_prior:
            updated_dictamen = dictamen_text
        else:
            try:
                updated_dictamen = agent.update_appraisal(
                    case_folder, object_description, notes_for_legacy
                )
            except Exception as exc:
                _record_ai_failure(ai_connection_errors, "Recálculo dictamen legacy", exc)
                updated_dictamen = f"[ERR] {exc}"
        if (
            market_report is not None
            and updated_dictamen
            and not str(updated_dictamen).startswith("[ERR")
            and not valuation_preserved_from_prior
        ):
            updated_dictamen = _append_market_dictamen(updated_dictamen, market_report)
            updated_dictamen = _inject_header_market_band(updated_dictamen, market_report)
            updated_dictamen = renumber_markdown_headers(updated_dictamen)

        stored = dict(metadata)
        if updated_forensic_dump:
            stored["forensic_report"] = updated_forensic_dump
        if preserved_market_dump is not None:
            stored["market_valuation_report"] = preserved_market_dump
            stored.setdefault("market_valuation", preserved_market_dump)
            guard_line = (
                "[VALUATION_GUARD] Recálculo sin comparables visuales válidos: se preserva la "
                "valoración previa consolidada para evitar degradación a EN EVALUACIÓN."
            )
            root_trail = list(stored.get("global_audit_trail") or [])
            if guard_line not in root_trail:
                root_trail.append(guard_line)
            stored["global_audit_trail"] = root_trail
        elif market_report is not None:
            stored["market_valuation_report"] = market_report.model_dump()
            stored.setdefault("market_valuation", stored["market_valuation_report"])
        if successful_queries:
            stored["successful_queries"] = list(
                dict.fromkeys((metadata.get("successful_queries") or []) + successful_queries)
            )
        legacy_metrics = agent.drain_api_metrics()
        if legacy_metrics:
            stored["global_audit_trail"] = append_api_metrics_lines(
                stored.get("global_audit_trail"),
                legacy_metrics,
            )
        propagate_audit_trail_to_root(stored)
        sync_master_global_audit_trail(stored)

        refreshed_dictamen = updated_dictamen or dictamen_text
        if valuation_preserved_from_prior:
            refreshed_dictamen = dictamen_text
        market_dump_rec = stored.get("market_valuation_report")
        if market_report is not None and not valuation_preserved_from_prior:
            market_dump_rec = market_report.model_dump()
        market_closed = market_report is not None and refreshed_dictamen and not str(
            refreshed_dictamen
        ).startswith("[ERR")
        if force_bypass and market_closed:
            stored["rfi_bypassed"] = True
            trail = list(stored.get("global_audit_trail") or [])
            stamp = "[RFI] Override manual: tasación forzada sin datos pendientes del perito."
            if stamp not in trail:
                trail.append(stamp)
            stored["global_audit_trail"] = trail
            stored = clear_rfi_pause_from_metadata(stored)
        draft_for_close = dict(stored)
        stored, draft_for_close, banner_projection, rfi_paused, pending_rfi_count = (
            _close_investigation_state(
                stored,
                draft_for_close,
                refreshed_dictamen,
                market_dump_rec if isinstance(market_dump_rec, dict) else None,
            )
        )
        if (case_id or "").strip() and stored.get("forensic_report"):
            from database.client import sync_case_embedding_from_expedient

            try:
                sync_case_embedding_from_expedient(case_id, stored, refreshed_dictamen)
            except Exception as exc:
                print(f"[RAG] Indexación post-recálculo omitida ({case_id}): {exc}", flush=True)

        return {
            "dictamen_text": refreshed_dictamen,
            "market_valuation_report": stored.get("market_valuation_report"),
            **(
                {"forensic_report": stored.get("forensic_report")}
                if stored.get("forensic_report")
                else {}
            ),
            **_rfi_contract(
                workflow_state=str(stored.get("workflow_state") or WORKFLOW_EN_EVALUACION),
                status=str(stored.get("status") or "draft"),
                suggested_status=draft_for_close.get("suggested_status")
                or (
                    "dictaminado"
                    if str(stored.get("workflow_state") or "").upper() == WORKFLOW_COMPLETED
                    else None
                ),
                rfi_paused=rfi_paused,
                pending_rfi_count=pending_rfi_count,
            ),
            "rfi_bypassed": bool(stored.get("rfi_bypassed")),
            "market_value_range": banner_projection.get("market_value_range") or stored.get("market_value_range"),
            "market_valuation_low": banner_projection.get("market_valuation_low")
            or stored.get("market_valuation_low"),
            "market_valuation_high": banner_projection.get("market_valuation_high")
            or stored.get("market_valuation_high"),
            "min_price": banner_projection.get("min_price") or stored.get("min_price"),
            "max_price": banner_projection.get("max_price") or stored.get("max_price"),
            "global_audit_trail": stored.get("global_audit_trail"),
            "master_global_audit_trail": stored.get("master_global_audit_trail"),
            "successful_queries": stored.get("successful_queries"),
            "ai_connection_errors": ai_connection_errors,
            "valuation_preserved_from_prior": valuation_preserved_from_prior,
            "pending_rfi_questions": [
                expert_request_direct_question(rec)
                for rec in pending_recalc
                if expert_request_direct_question(rec)
            ],
        }