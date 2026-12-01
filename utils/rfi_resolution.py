"""Persistencia de respuestas RFI (expert_requests) y evidencias por petición."""

from __future__ import annotations

import os

from agents.schemas import expert_request_direct_question, forensic_expert_requests_from_dict
from utils.parsers import _answer_text_present


def evidence_urls_for_request(item: dict | None) -> list[str]:
    """Lista canónica de rutas/URLs (migra evidence_url legado)."""
    if not isinstance(item, dict):
        return []
    urls = item.get("evidence_urls")
    if isinstance(urls, list):
        out = [str(u).strip() for u in urls if str(u or "").strip()]
        if out:
            return out
    legacy = str(item.get("evidence_url") or "").strip()
    return [legacy] if legacy else []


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
    """Añade evidence_path a expert_requests[].evidence_urls (sin sobrescribir)."""
    forensic = dict(forensic or {})
    prompt_key = str(user_prompt or "").strip()
    path = str(evidence_path or "").strip()
    if not prompt_key or not path:
        return forensic
    updated: list[dict] = []
    for item in forensic_expert_requests_from_dict(forensic):
        row = dict(item) if isinstance(item, dict) else {}
        if expert_request_direct_question(row) == prompt_key:
            urls = evidence_urls_for_request(row)
            if path not in urls:
                urls.append(path)
            row["evidence_urls"] = urls
            row.pop("evidence_url", None)
        updated.append(row)
    forensic["expert_requests"] = updated
    return forensic


def finalize_expert_requests_after_responses(
    forensic: dict | None,
    *,
    pending_questions: list[str],
    answers_by_index: dict,
    files_by_index: dict | None = None,
    evidence_paths_by_prompt: dict[str, str | list[str]] | None = None,
) -> dict:
    """Marca peticiones respondidas, archiva en preguntas_resueltas y retira de expert_requests activas."""
    forensic = dict(forensic or {})
    files_by_index = files_by_index or {}
    evidence_paths_by_prompt = evidence_paths_by_prompt or {}

    def paths_for_prompt(q: str) -> list[str]:
        raw = evidence_paths_by_prompt.get(q)
        if isinstance(raw, list):
            return [str(p).strip() for p in raw if str(p or "").strip()]
        if raw:
            return [str(raw).strip()]
        return []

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
        ev_paths = paths_for_prompt(q)
        upload_list = upload if isinstance(upload, list) else ([upload] if upload else [])

        if _answer_text_present(answer):
            resolved_prompts.add(q)
            entry = indexed.get(q) or {"pregunta_original": q, "respuesta_usuario": ""}
            entry["pregunta_original"] = q
            entry["respuesta_usuario"] = answer
            entry["is_resolved"] = True
            merged_urls = list(ev_paths)
            entry["evidence_urls"] = merged_urls
            if entry.get("evidence_url"):
                entry.pop("evidence_url", None)
            indexed[q] = entry
        elif upload_list or ev_paths:
            resolved_prompts.add(q)
            entry = indexed.get(q) or {"pregunta_original": q, "respuesta_usuario": ""}
            entry["pregunta_original"] = q
            entry["respuesta_usuario"] = answer or "Evidencia fotográfica adjunta en mesa de auditoría."
            entry["is_resolved"] = True
            entry["evidence_urls"] = list(ev_paths)
            indexed[q] = entry

    remaining: list[dict] = []
    for item in forensic_expert_requests_from_dict(forensic):
        row = dict(item) if isinstance(item, dict) else {}
        prompt = expert_request_direct_question(row)
        if not prompt:
            continue
        if prompt in resolved_prompts:
            if prompt not in indexed:
                indexed[prompt] = {
                    "pregunta_original": prompt,
                    "respuesta_usuario": str(row.get("respuesta_usuario") or ""),
                    "is_resolved": True,
                    "evidence_urls": evidence_urls_for_request(row) or paths_for_prompt(prompt),
                }
            continue
        if row.get("is_resolved"):
            continue
        remaining.append(row)

    forensic["preguntas_resueltas"] = list(indexed.values())
    forensic["expert_requests"] = remaining
    return forensic


def uploads_for_index(files_by_index: dict, index: int) -> list[tuple[str, bytes]]:
    """Normaliza files_by_index: un índice puede tener una tupla o una lista de tuplas."""
    raw = (files_by_index or {}).get(index)
    if raw is None:
        return []
    if isinstance(raw, list):
        return [tuple(u) for u in raw if u]
    return [tuple(raw)]