"""Persistencia de respuestas RFI (expert_requests) y evidencias por petición."""

from __future__ import annotations

import os

from agents.schemas import forensic_expert_requests_from_dict
from utils.parsers import _answer_text_present


def write_rfi_evidence_file(case_id: str, file_bytes: bytes, original_name: str) -> str:
    ext = os.path.splitext(original_name or "")[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        ext = ".jpg"
    folder = os.path.join("data", "temp", "cloud", case_id or "case", "rfi_evidence")
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, f"rfi_{os.urandom(3).hex()}{ext}")
    with open(dest, "wb") as handle:
        handle.write(file_bytes or b"")
    return dest


def patch_expert_request_evidence(
    forensic: dict | None,
    user_prompt: str,
    evidence_path: str,
) -> dict:
    forensic = dict(forensic or {})
    prompt_key = str(user_prompt or "").strip()
    updated: list[dict] = []
    for item in forensic_expert_requests_from_dict(forensic):
        row = dict(item) if isinstance(item, dict) else {}
        if str(row.get("user_prompt") or "").strip() == prompt_key:
            row["evidence_url"] = evidence_path
        updated.append(row)
    forensic["expert_requests"] = updated
    return forensic


def finalize_expert_requests_after_responses(
    forensic: dict | None,
    *,
    pending_questions: list[str],
    answers_by_index: dict,
    files_by_index: dict | None = None,
    evidence_paths_by_prompt: dict[str, str] | None = None,
) -> dict:
    """Marca peticiones respondidas, archiva en preguntas_resueltas y retira de expert_requests activas."""
    forensic = dict(forensic or {})
    files_by_index = files_by_index or {}
    evidence_paths_by_prompt = evidence_paths_by_prompt or {}

    indexed: dict[str, dict] = {
        str(r.get("pregunta_original") or "").strip(): dict(r)
        for r in (forensic.get("preguntas_resueltas") or [])
        if isinstance(r, dict) and str(r.get("pregunta_original") or "").strip()
    }

    resolved_prompts: set[str] = set()

    for index, question in enumerate(pending_questions or []):
        q = str(question or "").strip()
        if not q:
            continue
        answer = answers_by_index.get(index, "")
        answer = answer.strip() if isinstance(answer, str) else ""
        upload = files_by_index.get(index)
        ev_path = evidence_paths_by_prompt.get(q, "")
        if not ev_path and upload:
            ev_path = ""  # path filled by caller in preguntas_resueltas after file write
        has_file = bool(upload) or bool(ev_path)

        if _answer_text_present(answer):
            resolved_prompts.add(q)
            entry = indexed.get(q) or {"pregunta_original": q, "respuesta_usuario": ""}
            entry["pregunta_original"] = q
            entry["respuesta_usuario"] = answer
            entry["is_resolved"] = True
            if ev_path:
                entry["evidence_url"] = ev_path
            elif has_file:
                entry.setdefault(
                    "evidence_url",
                    str(evidence_paths_by_prompt.get(q) or "").strip(),
                )
            indexed[q] = entry

    remaining: list[dict] = []
    for item in forensic_expert_requests_from_dict(forensic):
        row = dict(item) if isinstance(item, dict) else {}
        prompt = str(row.get("user_prompt") or "").strip()
        if not prompt:
            continue
        if prompt in resolved_prompts:
            if prompt not in indexed:
                indexed[prompt] = {
                    "pregunta_original": prompt,
                    "respuesta_usuario": str(row.get("respuesta_usuario") or ""),
                    "is_resolved": True,
                    "evidence_url": str(row.get("evidence_url") or evidence_paths_by_prompt.get(prompt, "")),
                }
            continue
        if row.get("is_resolved"):
            continue
        remaining.append(row)

    forensic["preguntas_resueltas"] = list(indexed.values())
    forensic["expert_requests"] = remaining
    return forensic