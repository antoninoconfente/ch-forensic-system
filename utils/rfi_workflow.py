"""Motor de pausa dinámica (RFI) — suspensión hasta datos empíricos del perito."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agents.schemas import ForensicReport

WORKFLOW_AWAITING_EXPERT = "AWAITING_EXPERT"
WORKFLOW_PROCESSING = "PROCESSING"
WORKFLOW_EN_EVALUACION = "EN_EVALUACION"


def _report_dict(report: ForensicReport | dict | None) -> dict:
    if report is None:
        return {}
    if hasattr(report, "model_dump"):
        return report.model_dump()
    return dict(report) if isinstance(report, dict) else {}


def forensic_requests_rfi_pause(report: ForensicReport | dict | None) -> bool:
    data = _report_dict(report)
    if not data:
        return False
    flag = data.get("requires_expert_input")
    if isinstance(flag, str):
        flag = flag.strip().lower() in ("1", "true", "yes", "sí", "si")
    return bool(flag)


def resolve_expert_rfi_question(report: ForensicReport | dict | None) -> str:
    data = _report_dict(report)
    q = str(data.get("expert_question") or "").strip()
    if q:
        return q
    recs = data.get("recomendaciones") or []
    for item in recs:
        if isinstance(item, dict):
            prompt = str(item.get("user_prompt") or "").strip()
            if prompt:
                return prompt
    return "El laboratorio requiere un dato físico o de tipología antes de continuar la tasación."


def case_awaiting_expert(metadata: dict | None) -> bool:
    meta = metadata or {}
    if str(meta.get("workflow_state") or "").upper() == WORKFLOW_AWAITING_EXPERT:
        return True
    if str(meta.get("pending_rfi") or "").strip():
        return True
    forensic = meta.get("forensic_report")
    if isinstance(forensic, dict) and forensic_requests_rfi_pause(forensic):
        pending = str(meta.get("pending_rfi") or resolve_expert_rfi_question(forensic)).strip()
        return bool(pending)
    return False


def apply_rfi_pause_to_metadata(metadata: dict, *, question: str, forensic_report: dict | None = None) -> dict:
    meta = dict(metadata or {})
    meta["workflow_state"] = WORKFLOW_AWAITING_EXPERT
    meta["pending_rfi"] = str(question or "").strip()
    meta["status"] = "awaiting_expert"
    if forensic_report is not None:
        meta["forensic_report"] = forensic_report
    trail = list(meta.get("global_audit_trail") or [])
    stamp = f"[RFI] Tasación pausada — pendiente respuesta: {meta['pending_rfi']}"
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
    forensic = meta.get("forensic_report")
    if isinstance(forensic, dict) and forensic.get("requires_expert_input"):
        forensic = dict(forensic)
        forensic["requires_expert_input"] = False
        meta["forensic_report"] = forensic
    return meta


def build_rfi_pause_dictamen(question: str, *, technical_summary: str = "") -> str:
    q = str(question or "").strip()
    body = (technical_summary or "").strip()
    lines = [
        "## Síntesis pericial (preliminar)",
        "",
        "⏸️ **Tasación pausada por el Laboratorio Forense (RFI).**",
        "",
        f"**Pregunta al perito:** {q}",
        "",
        "Responda en la **Mesa de Auditoría** (pestaña II) mediante «Aportar Prueba Pericial» "
        "con el dato solicitado (peso, medida, tipología u otra evidencia).",
    ]
    if body:
        lines.extend(["", "### Hallazgos forenses hasta la pausa", "", body])
    lines.extend(
        [
            "",
            "---",
            "",
            "### Valoración y coincidencias de mercado",
            "",
            "*Pendiente de datos del perito — sin banda de tasación MoE en esta fase.*",
        ]
    )
    return "\n".join(lines)