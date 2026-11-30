"""Motor de pausa dinámica (RFI) — basado en expert_requests forenses sin resolver."""

from __future__ import annotations

from utils.parsers import pending_actionable_requests

WORKFLOW_AWAITING_EXPERT = "AWAITING_EXPERT"
WORKFLOW_PROCESSING = "PROCESSING"
WORKFLOW_EN_EVALUACION = "EN_EVALUACION"


def unresolved_forensic_requests(metadata: dict | None, *, alerts_text: str = "") -> list[dict]:
    """Peticiones ActionableRequest del forense aún sin respuesta humana."""
    return pending_actionable_requests(metadata or {}, alerts_text)


def should_pause_for_forensic_rfi(metadata: dict, *, alerts_text: str = "") -> bool:
    return bool(unresolved_forensic_requests(metadata, alerts_text=alerts_text))


def case_awaiting_expert(metadata: dict | None) -> bool:
    meta = dict(metadata or {})
    meta.pop("pending_rfi", None)
    if str(meta.get("workflow_state") or "").upper() == WORKFLOW_AWAITING_EXPERT:
        return True
    if str(meta.get("status") or "").lower() == "awaiting_expert":
        return True
    dictamen = str(meta.get("dictamen_text") or "")
    return should_pause_for_forensic_rfi(meta, alerts_text=dictamen)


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


def clear_rfi_pause_from_metadata(metadata: dict) -> dict:
    meta = dict(metadata or {})
    meta.pop("pending_rfi", None)
    meta["workflow_state"] = WORKFLOW_PROCESSING
    if str(meta.get("status") or "").lower() == "awaiting_expert":
        meta["status"] = "draft"
    return meta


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
        prompt = str(item.get("user_prompt") or "").strip()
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