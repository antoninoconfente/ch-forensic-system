"""Libro mayor inmutable de respuestas RFI (fuera del ForensicReport mutable)."""

from __future__ import annotations

import time
from typing import Any


def _question_key(text: str) -> str:
    return str(text or "").strip().casefold()


def normalize_resolved_audit_entry(row: dict | None) -> dict | None:
    if not isinstance(row, dict):
        return None
    q = str(row.get("pregunta_original") or row.get("question") or "").strip()
    if not q:
        return None
    ans = str(row.get("respuesta_usuario") or row.get("answer") or "").strip()
    urls = row.get("evidence_urls")
    if not isinstance(urls, list):
        urls = [str(row.get("evidence_url") or "").strip()] if str(row.get("evidence_url") or "").strip() else []
    urls = [str(u).strip() for u in urls if str(u or "").strip()]
    return {
        "pregunta_original": q,
        "respuesta_usuario": ans,
        "evidence_urls": urls,
        "resolved_at": float(row.get("resolved_at") or row.get("timestamp") or time.time()),
        "source": str(row.get("source") or "mesa_auditoria").strip(),
    }


def merge_resolved_audit_trail(
    existing: list | None,
    additions: list | None,
) -> list[dict]:
    """Fusiona entradas por pregunta (actualiza respuesta/evidencia; nunca borra otras preguntas)."""
    by_q: dict[str, dict] = {}
    for raw in list(existing or []) + list(additions or []):
        entry = normalize_resolved_audit_entry(raw if isinstance(raw, dict) else None)
        if not entry:
            continue
        key = _question_key(entry["pregunta_original"])
        prior = by_q.get(key)
        if prior:
            merged_urls = list(prior.get("evidence_urls") or [])
            for u in entry.get("evidence_urls") or []:
                if u not in merged_urls:
                    merged_urls.append(u)
            entry["evidence_urls"] = merged_urls
            if not entry.get("respuesta_usuario") and prior.get("respuesta_usuario"):
                entry["respuesta_usuario"] = prior["respuesta_usuario"]
            entry["resolved_at"] = max(
                float(prior.get("resolved_at") or 0),
                float(entry.get("resolved_at") or 0),
            )
        by_q[key] = entry
    return sorted(by_q.values(), key=lambda row: float(row.get("resolved_at") or 0))


def bootstrap_resolved_audit_trail(metadata: dict | None) -> list[dict]:
    """Migra legado desde forensic_report.preguntas_resueltas si el libro mayor está vacío."""
    meta = dict(metadata or {})
    trail = merge_resolved_audit_trail(meta.get("resolved_audit_trail"), None)
    if trail:
        return trail
    forensic = meta.get("forensic_report") if isinstance(meta.get("forensic_report"), dict) else {}
    legacy = forensic.get("preguntas_resueltas") or []
    migrated = [
        normalize_resolved_audit_entry({**row, "source": "migracion_forense"})
        for row in legacy
        if isinstance(row, dict)
    ]
    return merge_resolved_audit_trail(None, [e for e in migrated if e])


def ensure_resolved_audit_trail_on_metadata(metadata: dict | None) -> dict:
    meta = dict(metadata or {})
    meta["resolved_audit_trail"] = bootstrap_resolved_audit_trail(meta)
    return meta


def resolved_prompt_keys_from_trail(trail: list | None) -> set[str]:
    keys: set[str] = set()
    for row in trail or []:
        entry = normalize_resolved_audit_entry(row if isinstance(row, dict) else None)
        if entry:
            keys.add(_question_key(entry["pregunta_original"]))
    return keys


def append_mesa_resolutions_to_audit_trail(
    existing: list | None,
    *,
    pending_questions: list[str] | None,
    answers_by_index: dict | None,
    evidence_paths_by_prompt: dict[str, list[str]] | None = None,
    resolved_edits: dict[str, str] | None = None,
    resolved_files: dict[str, tuple[str, bytes] | None] | None = None,
) -> list[dict]:
    """Registra en el libro mayor las respuestas enviadas desde Mesa de Auditoría."""
    from utils.parsers import _answer_text_present, _is_substantive_answer

    additions: list[dict] = []
    ev_map = dict(evidence_paths_by_prompt or {})
    now = time.time()

    for index, question in enumerate(pending_questions or []):
        q = str(question or "").strip()
        if not q:
            continue
        answer = answers_by_index.get(index, "") if answers_by_index else ""
        answer = answer.strip() if isinstance(answer, str) else ""
        if not _answer_text_present(answer):
            continue
        additions.append(
            {
                "pregunta_original": q,
                "respuesta_usuario": answer,
                "evidence_urls": list(ev_map.get(q) or []),
                "resolved_at": now,
                "source": "mesa_rfi_pendiente",
            }
        )

    for question, answer in (resolved_edits or {}).items():
        q = str(question or "").strip()
        if not q:
            continue
        text = answer.strip() if isinstance(answer, str) else ""
        if not _is_substantive_answer(text) and not _answer_text_present(text):
            continue
        additions.append(
            {
                "pregunta_original": q,
                "respuesta_usuario": text,
                "evidence_urls": [],
                "resolved_at": now,
                "source": "mesa_historial_edicion",
            }
        )

    for question, upload in (resolved_files or {}).items():
        q = str(question or "").strip()
        if not q or upload is None:
            continue
        additions.append(
            {
                "pregunta_original": q,
                "respuesta_usuario": "Evidencia fotográfica actualizada en mesa de auditoría.",
                "evidence_urls": list(ev_map.get(q) or []),
                "resolved_at": now,
                "source": "mesa_historial_evidencia",
            }
        )

    return merge_resolved_audit_trail(existing, additions)


def carry_forward_resolved_audit_trail(
    prior_meta: dict | None,
    target: dict | None,
) -> list[dict]:
    """Copia el libro mayor al payload de salida sin depender del forense."""
    trail = bootstrap_resolved_audit_trail(prior_meta)
    if isinstance(target, dict):
        target["resolved_audit_trail"] = list(trail)
    return trail