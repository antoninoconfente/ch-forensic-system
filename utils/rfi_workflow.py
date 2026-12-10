"""Motor de pausa dinámica (RFI) — basado en expert_requests forenses sin resolver."""

from __future__ import annotations

from utils.parsers import parse_dictamen_sections, pending_actionable_requests

WORKFLOW_AWAITING_EXPERT = "AWAITING_EXPERT"
WORKFLOW_PROCESSING = "PROCESSING"
WORKFLOW_COMPLETED = "COMPLETED"
WORKFLOW_EN_EVALUACION = "EN_EVALUACION"
WORKFLOW_ERROR = "ERROR"


def _has_resolved_rfi_history(meta: dict, question_answers: dict | None = None) -> bool:
    forensic = meta.get("forensic_report") if isinstance(meta.get("forensic_report"), dict) else {}
    for row in forensic.get("preguntas_resueltas") or []:
        if isinstance(row, dict) and str(row.get("pregunta_original") or row.get("respuesta_usuario") or "").strip():
            return True
    evidence = meta.get("expert_evidence") or []
    if isinstance(evidence, list):
        for entry in evidence:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("text_note") or entry.get("pregunta_original") or entry.get("user_prompt") or "").strip():
                return True
            if entry.get("image_paths") or entry.get("evidence_urls"):
                return True
    qa = question_answers if question_answers is not None else meta.get("question_answers") or {}
    if isinstance(qa, dict) and any(str(value or "").strip() for value in qa.values()):
        return True
    trail = meta.get("resolved_audit_trail") or []
    return bool(trail)


def get_expedient_rfi_snapshot(
    metadata: dict,
    dictamen_text: str = "",
    question_answers: dict | None = None,
) -> dict:
    """Única lectura de pausa RFI para orquestador y UI."""
    meta = dict(metadata or {})
    text = dictamen_text or str(meta.get("dictamen_text") or "")
    alerts_part, _rest = parse_dictamen_sections(text)
    pending = pending_actionable_requests(meta, alerts_part, extra_answers=question_answers)
    try:
        from utils.expedient_workflow import market_valuation_is_computed

        market_ready = market_valuation_is_computed(meta.get("market_valuation_report") or {})
    except Exception:
        market_ready = False
    bypassed = bool(meta.get("rfi_bypassed")) and market_ready
    is_paused = bool(pending) and not bypassed

    raw = str(meta.get("workflow_state") or "").upper()
    if raw == "DICTAMINADO":
        raw = WORKFLOW_COMPLETED
    status = str(meta.get("status") or "").lower()
    if is_paused:
        workflow_state = WORKFLOW_AWAITING_EXPERT
    elif raw == WORKFLOW_ERROR or status == "error":
        workflow_state = WORKFLOW_ERROR
    elif status == "dictaminado" or raw == WORKFLOW_COMPLETED:
        workflow_state = WORKFLOW_COMPLETED
    elif raw in (WORKFLOW_PROCESSING, WORKFLOW_EN_EVALUACION, WORKFLOW_ERROR):
        workflow_state = raw
    else:
        workflow_state = WORKFLOW_EN_EVALUACION

    return {
        "workflow_state": workflow_state,
        "pending_requests": pending,
        "pending_count": len(pending),
        "is_paused": is_paused,
        "show_audit_desk": bool(pending) or _has_resolved_rfi_history(meta, question_answers),
    }


def unresolved_forensic_requests(metadata: dict | None, *, alerts_text: str = "") -> list[dict]:
    """Peticiones ActionableRequest del forense aún sin respuesta humana."""
    return get_expedient_rfi_snapshot(metadata or {}, dictamen_text=alerts_text)["pending_requests"]


def should_pause_for_forensic_rfi(metadata: dict, *, alerts_text: str = "") -> bool:
    return bool(get_expedient_rfi_snapshot(metadata, dictamen_text=alerts_text)["is_paused"])


def case_awaiting_expert(metadata: dict | None) -> bool:
    """True si el snapshot canónico marca pausa RFI."""
    meta = dict(metadata or {})
    return bool(
        get_expedient_rfi_snapshot(meta, dictamen_text=str(meta.get("dictamen_text") or ""))["is_paused"]
    )


def expert_rfi_channel_visible(metadata: dict | None) -> bool:
    """True solo en pausa RFI activa (canal reactivo de dudas en UI)."""
    return case_awaiting_expert(metadata)


def mesa_auditoria_visible(
    metadata: dict | None,
    *,
    question_answers: dict | None = None,
) -> bool:
    """Mesa de Auditoría: misma lectura que show_audit_desk del snapshot."""
    meta = dict(metadata or {})
    return bool(
        get_expedient_rfi_snapshot(
            meta,
            dictamen_text=str(meta.get("dictamen_text") or ""),
            question_answers=question_answers,
        )["show_audit_desk"]
    )


def apply_rfi_pause_to_metadata(metadata: dict, *, forensic_report: dict | None = None) -> dict:
    meta = dict(metadata or {})
    meta.pop("pending_rfi", None)
    meta["workflow_state"] = WORKFLOW_AWAITING_EXPERT
    meta["status"] = "awaiting_expert"
    if forensic_report is not None:
        meta["forensic_report"] = forensic_report
    pending = unresolved_forensic_requests(meta)
    trail = list(meta.get("global_audit_trail") or [])
    summary = f"{len(pending)} petición(es)" if pending else "peticiones estructuradas"
    stamp = f"[RFI] Tasación pausada — {summary} en «Resolución de dudas activas»"
    if stamp not in trail:
        trail.append(stamp)
    meta["global_audit_trail"] = trail
    return meta


def apply_pipeline_error_to_metadata(metadata: dict, error_message: str) -> dict:
    """Marca expediente en ERROR tras fallo fatal del orquestador (evita PROCESSING colgado)."""
    meta = dict(metadata or {})
    meta.pop("pending_rfi", None)
    msg = str(error_message or "").strip() or "Error desconocido del pipeline"
    meta["workflow_state"] = WORKFLOW_ERROR
    meta["status"] = "error"
    trail = list(meta.get("global_audit_trail") or [])
    stamp = f"[ORQUESTADOR] Pipeline abortado — {msg[:480]}"
    if stamp not in trail:
        trail.append(stamp)
    meta["global_audit_trail"] = trail
    return meta


def clear_rfi_pause_from_metadata(metadata: dict) -> dict:
    meta = dict(metadata or {})
    meta.pop("pending_rfi", None)
    meta["workflow_state"] = WORKFLOW_PROCESSING
    if str(meta.get("status") or "").lower() == "awaiting_expert":
        meta["status"] = "draft"
    return meta


def resolve_rfi_workflow_state(
    metadata: dict,
    *,
    dictamen_text: str = "",
    force_paused: bool = False,
) -> dict:
    """Sincroniza workflow_state/status con dudas pendientes reales (despierta o pausa)."""
    meta = dict(metadata or {})
    text = dictamen_text or meta.get("dictamen_text") or ""
    if force_paused or should_pause_for_forensic_rfi(meta, alerts_text=text):
        return apply_rfi_pause_to_metadata(meta, forensic_report=meta.get("forensic_report"))
    return clear_rfi_pause_from_metadata(meta)


def build_resolved_requests_context_block(
    prior_forensic: dict | None,
    question_answers: dict | None = None,
    *,
    audit_trail: list | None = None,
) -> str:
    """Contexto para re-peritaje: datos ya resueltos en Mesa (no re-preguntar)."""
    from utils.parsers import _answer_text_present, _is_substantive_answer
    from utils.resolved_audit_trail import bootstrap_resolved_audit_trail, normalize_resolved_audit_entry

    prior = dict(prior_forensic or {})
    qa = dict(question_answers or {})
    lines = [
        "=== CONTEXTO ADICIONAL — DATOS YA RESUELTOS (resolved_requests) ===",
        "El orquestador ya registró estas respuestas. NO las repitas en expert_requests.",
        "Si con esto puedes cerrar el peritaje físico, devuelve expert_requests: [].",
    ]
    seen: set[str] = set()
    trail_source = list(audit_trail or [])
    if not trail_source:
        trail_source = bootstrap_resolved_audit_trail(
            {"forensic_report": prior, "resolved_audit_trail": audit_trail}
        )
    for row in trail_source:
        entry = normalize_resolved_audit_entry(row if isinstance(row, dict) else None)
        if not entry:
            continue
        q = entry["pregunta_original"]
        a = entry.get("respuesta_usuario") or ""
        if not q or q.casefold() in seen:
            continue
        seen.add(q.casefold())
        if a:
            lines.append(f"- {q} → {a}")
    for row in prior.get("preguntas_resueltas") or []:
        if not isinstance(row, dict):
            continue
        q = str(row.get("pregunta_original") or "").strip()
        a = str(row.get("respuesta_usuario") or "").strip()
        if not q or q.casefold() in seen:
            continue
        seen.add(q.casefold())
        if a:
            lines.append(f"- {q} → {a}")
    for question, answer in qa.items():
        q = str(question or "").strip()
        a = str(answer or "").strip()
        if not q or q.casefold() in seen:
            continue
        if not _is_substantive_answer(a) and not _answer_text_present(a):
            continue
        seen.add(q.casefold())
        lines.append(f"- {q} → {a}")
    return "" if len(lines) <= 3 else "\n".join(lines)


def build_rfi_pause_dictamen(
    pending_requests: list[dict],
    *,
    technical_summary: str = "",
) -> str:
    lines = [
        "## Síntesis pericial (preliminar)",
        "",
        "⏸️ **Tasación pausada por el Laboratorio Forense (RFI).**",
        "",
        "Responda cada petición en **Mesa de Auditoría → Resolución de dudas activas** "
        "(respuesta + foto si aplica) y pulse **Actualizar Expediente y Recalcular**.",
        "",
        "**Peticiones pendientes:**",
    ]
    for index, item in enumerate(pending_requests or [], start=1):
        from agents.schemas import expert_request_direct_question

        prompt = expert_request_direct_question(item)
        if prompt:
            lines.append(f"{index}. {prompt}")
    if len(lines) == 8:
        lines.append("1. El perito debe completar los datos solicitados en el informe forense.")
    body = (technical_summary or "").strip()
    if body:
        lines.extend(["", "### Hallazgos forenses hasta la pausa", "", body])
    lines.extend(
        [
            "",
            "---",
            "",
            "### Valoración y coincidencias de mercado",
            "",
            "*Pendiente de respuestas estructuradas — sin banda de tasación MoE en esta fase.*",
        ]
    )
    return "\n".join(lines)