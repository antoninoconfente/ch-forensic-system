"""Agente forense universal con biblioteca evolutiva de protocolos (cloud)."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import ValidationError

from agents.council_prompts import STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE
from agents.documentary_search import resolve_documentary_references
from agents.forensic_epistemology import (
    FORENSIC_CATALOG_INFERENCE_DIRECTIVE,
    FORENSIC_EXPERT_REQUESTS_DYNAMIC_COUNT_DIRECTIVE,
    FORENSIC_EXPERT_REQUESTS_ZERO_REASONING_DIRECTIVE,
    FORENSIC_JSON_EXPERT_REQUESTS,
    FORENSIC_OPEN_ITEM_TYPE_DIRECTIVE,
    FORENSIC_PHYSICAL_RFI_ONLY_DIRECTIVE,
)
from agents.forensic_prompts import (
    DOUBLE_BRAIN_DIRECTIVE,
    FORENSIC_JSON_ACTIONABLE_FIELDS,
    FORENSIC_JSON_SUGGESTED_TITLE,
    FORENSIC_SUGGESTED_TITLE_DIRECTIVE,
    FORENSIC_JSON_AUDIT_TRAIL_FIELDS,
    FORENSIC_CONTINUOUS_LEARNING_DIRECTIVE,
    FORENSIC_JSON_GEMSTONES_FIELDS,
    FORENSIC_JSON_JEWELRY_DETAILS,
    FORENSIC_JSON_RESOLVED_FIELDS,
    FORENSIC_JSON_SERIAL_FIELDS,
    FORENSIC_EXPERT_REQUESTS_GOLDEN_RULE,
    FORENSIC_PHYSICAL_PRECISION_DIRECTIVE,
    FORENSIC_RFI_DIRECTIVE,
    FORENSIC_STRICT_QUESTIONS_USE_DIRECTIVE,
    GLOBAL_AUDIT_TRAIL_DIRECTIVE,
    RESOLVED_REQUESTS_DIRECTIVE,
    SERIAL_DECODING_DIRECTIVE,
    VISUAL_ANCHORING_DIRECTIVE,
)
from agents.schemas import (
    ExpertRequest,
    ForensicReport,
    SynthesizedRubric,
    TaxonomyGuess,
    infer_parent_domain,
    normalize_snake_key,
)
from utils.gemini_api import GeminiAPIError, api_metrics_line_from_response, append_api_metrics_lines
from auth.supabase_auth import get_current_user_email
from database.client import (
    _merge_unique_strings,
    get_domain_rubric,
    list_existing_rubrics_summary,
    list_rubrics_by_parent_domain,
    log_finops_metric,
    upsert_domain_rubric,
)

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _forensic_log(step: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {step}", flush=True)


def _resolve_gemini_api_key() -> str:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def _strip_json_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_model_json(raw: str, model_cls):
    payload = json.loads(_strip_json_fence(raw))
    return model_cls.model_validate(payload)


def _lenient_forensic_report_from_json(
    raw: str,
    *,
    taxonomy_key: str,
    category_name: str,
    display_name: str,
) -> ForensicReport | None:
    """Recupera informe parcial si falla validación estricta (descarta expert_requests inválidos)."""
    try:
        payload = json.loads(_strip_json_fence(raw))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    reqs = payload.get("expert_requests") or []
    valid_reqs: list[dict] = []
    if isinstance(reqs, list):
        for item in reqs:
            if not isinstance(item, dict):
                continue
            try:
                valid_reqs.append(ExpertRequest.model_validate(item).model_dump())
            except ValidationError:
                continue
    payload["expert_requests"] = valid_reqs
    payload.setdefault("taxonomy_key", taxonomy_key)
    payload.setdefault("category_name", category_name or display_name)
    seed = str(payload.get("category_name") or category_name or display_name or "Pieza").strip()
    payload.setdefault("suggested_title", " ".join(seed.split()[:6]))
    try:
        report = ForensicReport.model_validate(payload)
    except ValidationError:
        return None
    if report.taxonomy_key != taxonomy_key:
        report = report.model_copy(update={"taxonomy_key": taxonomy_key})
    return report


class UniversalForensicAgent:
    """Consulta o sintetiza protocolos por taxonomía y ejecuta peritaje multimodal."""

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
        self._finops_tokens_in = 0
        self._finops_tokens_out = 0

    def reset_api_metrics(self) -> None:
        self._api_metrics_buffer = []

    def drain_api_metrics(self) -> list[str]:
        lines = list(self._api_metrics_buffer or [])
        self._api_metrics_buffer = []
        return lines

    def appraise(
        self,
        object_description: str,
        context_notes: str = "",
        image_paths: list | None = None,
        case_id: str = "DEFAULT",
        expert_resolution_directive: str = "",
        user_email: str | None = None,
        lens_visual_matches: list[dict] | None = None,
    ) -> ForensicReport | None:
        if not self.client:
            _forensic_log("[FORENSE] Sin cliente Gemini; se omite peritaje estructurado.")
            return None

        resolved_email = (user_email or "").strip() or get_current_user_email()
        self.reset_api_metrics()
        self._finops_tokens_in = 0
        self._finops_tokens_out = 0
        t0 = time.perf_counter()
        report: ForensicReport | None = None
        try:
            notes = context_notes
            if (expert_resolution_directive or "").strip():
                notes = f"{expert_resolution_directive.strip()}\n\n{notes}"
            usable = [p for p in (image_paths or []) if p and os.path.exists(p)]
            _forensic_log("[FORENSE A] Identificando taxonomía disciplinar de la pieza…")
            taxonomy = self._identify_taxonomy(object_description, notes, usable, case_id)
            if taxonomy is None:
                _forensic_log("[FORENSE A] No se pudo inferir taxonomía; abortando peritaje estructurado.")
                return None

            reuse_tag = "reutilizada" if taxonomy.reuses_existing_key else "nueva/especializada"
            _forensic_log(
                f"[FORENSE A] Taxonomía ({reuse_tag}): {taxonomy.taxonomy_key} "
                f"· familia {taxonomy.parent_domain} · {taxonomy.display_name}"
            )
            rubric = self._load_or_synthesize_rubric(taxonomy, object_description, notes, usable)

            _forensic_log("[FORENSE B] Peritaje multimodal con protocolo vigente…")
            report = self._run_forensic_analysis(
                taxonomy.taxonomy_key,
                taxonomy.display_name,
                taxonomy.category_name,
                object_description,
                notes,
                rubric,
                usable,
                case_id,
                expert_resolution_directive=expert_resolution_directive,
            )
            _forensic_log(f"[FORENSE B] Peritaje listo ({time.perf_counter() - t0:.1f}s)")
            if report is not None:
                try:
                    refs, doc_lines, search_summary = resolve_documentary_references(
                        report,
                        lens_visual_matches=lens_visual_matches,
                        case_id=case_id,
                        user_email=resolved_email,
                        client=self.client,
                        model_name=self.model_name,
                    )
                    trail = list(report.global_audit_trail or [])
                    for line in doc_lines:
                        if line not in trail:
                            trail.append(line)
                    report = report.model_copy(
                        update={
                            "documentary_references": refs,
                            "documentary_search_summary": search_summary,
                            "global_audit_trail": trail,
                        }
                    )
                except Exception as exc:
                    _forensic_log(f"[FORENSE] Referencias documentales omitidas: {exc}")

            if report and report.new_protocol_insights:
                _forensic_log(
                    f"[FORENSE B] Fusionando {len(report.new_protocol_insights)} insight(s) en biblioteca…"
                )
                upsert_domain_rubric(
                    {
                        "taxonomy_key": report.taxonomy_key,
                        "parent_domain": taxonomy.parent_domain,
                        "display_name": taxonomy.display_name,
                        "inspection_checklist": report.new_protocol_insights,
                        "authenticity_red_flags": report.anomalies_detected,
                        "cad_measurement_guide": rubric.get("cad_measurement_guide") or "",
                    }
                )
            if report is not None and self._api_metrics_buffer:
                trail = append_api_metrics_lines(report.global_audit_trail, list(self._api_metrics_buffer))
                report = report.model_copy(update={"global_audit_trail": trail})
                self._api_metrics_buffer = []
            return report
        finally:
            execution_time_ms = int((time.perf_counter() - t0) * 1000)
            log_finops_metric(
                agent_name="Forense",
                provider="gemini",
                operation_type="llm_multimodal",
                tokens_in=self._finops_tokens_in,
                tokens_out=self._finops_tokens_out,
                execution_time_ms=execution_time_ms,
                case_id=case_id,
                user_email=resolved_email,
                model_name=self.model_name,
            )

    def _load_or_synthesize_rubric(
        self,
        taxonomy: TaxonomyGuess,
        object_description: str,
        context_notes: str,
        image_paths: list,
    ) -> dict:
        stored = get_domain_rubric(taxonomy.taxonomy_key)
        if stored is not None:
            _forensic_log(
                f"[FORENSE A] Protocolo en biblioteca v{stored.version} recuperado."
            )
            rubric = {
                "taxonomy_key": normalize_snake_key(stored.taxonomy_key),
                "parent_domain": normalize_snake_key(
                    stored.parent_domain or taxonomy.parent_domain
                ),
                "display_name": stored.display_name,
                "version": stored.version,
                "inspection_checklist": list(stored.inspection_checklist or []),
                "authenticity_red_flags": list(stored.authenticity_red_flags or []),
                "cad_measurement_guide": stored.cad_measurement_guide or "",
            }
            rubric.update(self._family_rubric_context(rubric["parent_domain"], rubric["taxonomy_key"]))
            return rubric

        _forensic_log("[FORENSE A] Taxonomía inédita · sintetizando rúbrica inicial…")
        synthesized = self._synthesize_rubric(
            taxonomy, object_description, context_notes, image_paths
        )
        if synthesized is None:
            fallback = {
                "taxonomy_key": taxonomy.taxonomy_key,
                "parent_domain": taxonomy.parent_domain,
                "display_name": taxonomy.display_name,
                "inspection_checklist": [],
                "authenticity_red_flags": [],
                "cad_measurement_guide": "",
            }
            fallback.update(self._family_rubric_context(taxonomy.parent_domain, taxonomy.taxonomy_key))
            return fallback

        payload = synthesized.model_dump()
        payload["parent_domain"] = taxonomy.parent_domain
        upsert_domain_rubric(payload)
        _forensic_log("[FORENSE A] Rúbrica nueva persistida en PostgreSQL.")
        payload.update(self._family_rubric_context(taxonomy.parent_domain, taxonomy.taxonomy_key))
        return payload

    def _family_rubric_context(self, parent_domain: str, exclude_taxonomy_key: str) -> dict:
        parent = normalize_snake_key(parent_domain)
        exclude = normalize_snake_key(exclude_taxonomy_key)
        siblings = list_rubrics_by_parent_domain(parent)
        family_checklist: list[str] = []
        family_flags: list[str] = []
        family_guides: list[str] = []
        sibling_labels: list[str] = []
        for sibling in siblings:
            sib_key = normalize_snake_key(sibling.taxonomy_key)
            if sib_key == exclude:
                continue
            sibling_labels.append(f"{sib_key} ({sibling.display_name})")
            family_checklist.extend(list(sibling.inspection_checklist or []))
            family_flags.extend(list(sibling.authenticity_red_flags or []))
            guide = (sibling.cad_measurement_guide or "").strip()
            if guide:
                family_guides.append(guide)
        if siblings:
            _forensic_log(
                f"[FORENSE A] Herencia familiar {parent}: {len(sibling_labels)} rúbrica(s) hermana(s) fusionadas."
            )
        return {
            "family_parent_domain": parent,
            "family_sibling_rubrics": sibling_labels,
            "family_inspection_checklist": _merge_unique_strings([], family_checklist),
            "family_authenticity_red_flags": _merge_unique_strings([], family_flags),
            "family_cad_guides": family_guides,
        }

    def _identify_taxonomy(
        self,
        object_description: str,
        context_notes: str,
        image_paths: list,
        case_id: str,
    ) -> TaxonomyGuess | None:
        catalog = list_existing_rubrics_summary()
        catalog_lines = [
            f"- {row['taxonomy_key']} | familia={row['parent_domain']} | {row['display_name']} | v{row['version']}"
            for row in catalog
        ]
        catalog_text = "\n".join(catalog_lines) if catalog_lines else "(biblioteca vacía)"

        system = (
            "Eres el arquitecto taxonómico forense CH. Tu misión es REUTILIZAR protocolos existentes antes de inventar claves nuevas. "
            "Devuelve SOLO JSON TaxonomyGuess con: taxonomy_key, parent_domain, display_name, category_name, rationale, reuses_existing_key (bool). "
            "REGLAS ESTRICTAS:\n"
            "1) taxonomy_key y parent_domain SIEMPRE en UPPER_SNAKE_CASE ASCII (sin tildes).\n"
            "2) parent_domain es la familia padre corta (ej. RELOJERIA, DESTILADOS, JOYERIA, FILATELIA).\n"
            "3) Si la pieza pertenece a la misma especialidad que una taxonomy_key existente (misma inspección física y geometría CAD), "
            "DEBES devolver exactamente esa taxonomy_key existente con reuses_existing_key=true.\n"
            "4) Crea una taxonomy_key NUEVA solo si las reglas de inspección física o la geometría CAD cambian sustancialmente "
            "(ej. reloj de sobremesa vs. reloj de pulsera), pero con el mismo parent_domain (ej. ambos RELOJERIA).\n"
            "5) No dupliques familias por diferencias de redacción: unifica bajo la clave existente más específica compatible.\n\n"
            f"{STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE}"
        )
        prompt = (
            f"Caso {case_id}\n"
            f"Descripción operativa: {object_description}\n"
            f"Notas del perito: {context_notes}\n\n"
            f"=== RÚBRICAS EXISTENTES EN POSTGRESQL ===\n{catalog_text}\n\n"
            "Triaje: reutiliza taxonomy_key existente o propone una nueva especializada con parent_domain coherente."
        )
        raw = self._generate_json(system, prompt, image_paths)
        if not raw:
            return None
        try:
            guess = _parse_model_json(raw, TaxonomyGuess)
            return self._reconcile_taxonomy_guess(guess, catalog)
        except (json.JSONDecodeError, ValidationError) as exc:
            _forensic_log(f"[FORENSE A] JSON taxonomía inválido: {exc}")
            return None

    def _reconcile_taxonomy_guess(self, guess: TaxonomyGuess, catalog: list[dict]) -> TaxonomyGuess:
        canonical_key = normalize_snake_key(guess.taxonomy_key)
        parent = normalize_snake_key(guess.parent_domain or infer_parent_domain(canonical_key))
        by_key = {row["taxonomy_key"]: row for row in catalog}

        if canonical_key in by_key:
            row = by_key[canonical_key]
            return guess.model_copy(
                update={
                    "taxonomy_key": row["taxonomy_key"],
                    "parent_domain": row["parent_domain"],
                    "reuses_existing_key": True,
                }
            )

        if guess.reuses_existing_key and catalog:
            parent_rows = [row for row in catalog if row["parent_domain"] == parent]
            if len(parent_rows) == 1:
                row = parent_rows[0]
                _forensic_log(
                    f"[FORENSE A] Reutilización forzada → {row['taxonomy_key']} (única clave en familia {parent})."
                )
                return guess.model_copy(
                    update={
                        "taxonomy_key": row["taxonomy_key"],
                        "parent_domain": row["parent_domain"],
                        "reuses_existing_key": True,
                    }
                )

        return guess.model_copy(
            update={
                "taxonomy_key": canonical_key,
                "parent_domain": parent,
            }
        )

    def _synthesize_rubric(
        self,
        taxonomy: TaxonomyGuess,
        object_description: str,
        context_notes: str,
        image_paths: list,
    ) -> SynthesizedRubric | None:
        system = (
            "Eres arquitecto de protocolos forenses universales. Genera una rúbrica completa para la taxonomía "
            "indicada sin suponer otra disciplina. Devuelve SOLO JSON válido SynthesizedRubric con: taxonomy_key, "
            "parent_domain, display_name, inspection_checklist (lista de strings), authenticity_red_flags (lista), "
            "cad_measurement_guide (texto con vistas y cotas que el plano CAD debe proyectar para esta disciplina).\n\n"
            f"{VISUAL_ANCHORING_DIRECTIVE}\n"
            "Cada ítem de inspection_checklist y authenticity_red_flags debe ser una nota de auditoría visual anclada "
            "(sin preguntas ni interrogantes).\n\n"
            f"{STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE}"
        )
        prompt = (
            f"Taxonomía: {taxonomy.taxonomy_key} — familia {taxonomy.parent_domain} — {taxonomy.display_name}\n"
            f"Categoría pieza: {taxonomy.category_name}\n"
            f"Objeto: {object_description}\n"
            f"Notas: {context_notes}\n"
        )
        raw = self._generate_json(system, prompt, image_paths)
        if not raw:
            return None
        try:
            rubric = _parse_model_json(raw, SynthesizedRubric)
            if rubric.taxonomy_key != taxonomy.taxonomy_key:
                rubric = rubric.model_copy(update={"taxonomy_key": taxonomy.taxonomy_key})
            if not rubric.display_name:
                rubric = rubric.model_copy(update={"display_name": taxonomy.display_name})
            rubric = rubric.model_copy(update={"parent_domain": taxonomy.parent_domain})
            return rubric
        except (json.JSONDecodeError, ValidationError) as exc:
            _forensic_log(f"[FORENSE A] JSON rúbrica inválido: {exc}")
            return None

    def _run_forensic_analysis(
        self,
        taxonomy_key: str,
        display_name: str,
        category_name: str,
        object_description: str,
        context_notes: str,
        rubric: dict,
        image_paths: list,
        case_id: str,
        expert_resolution_directive: str = "",
    ) -> ForensicReport | None:
        checklist = _merge_unique_strings(
            rubric.get("family_inspection_checklist"),
            rubric.get("inspection_checklist"),
        )
        red_flags = _merge_unique_strings(
            rubric.get("family_authenticity_red_flags"),
            rubric.get("authenticity_red_flags"),
        )
        cad_guide = rubric.get("cad_measurement_guide") or ""
        family_guides = rubric.get("family_cad_guides") or []
        family_parent = rubric.get("family_parent_domain") or ""
        family_siblings = rubric.get("family_sibling_rubrics") or []

        resolution_header = ""
        if (expert_resolution_directive or "").strip():
            resolution_header = f"{expert_resolution_directive.strip()}\n\n"

        system = (
            f"{resolution_header}"
            f"{FORENSIC_EXPERT_REQUESTS_ZERO_REASONING_DIRECTIVE}\n\n"
            f"{FORENSIC_EXPERT_REQUESTS_DYNAMIC_COUNT_DIRECTIVE}\n\n"
            "Eres perito forense universal CH. Aplica estrictamente el protocolo disciplinar entregado. "
            "No inventes categorías fuera de la taxonomía dada. Devuelve SOLO JSON ForensicReport con todos los campos, "
            "incluyendo peso_gramos (float o null), dimensions_mm (length, width, height, diameter en mm o null), "
            "estimated_weight_or_volume (null si no verificado), "
            "new_protocol_insights solo si descubres criterios técnicos nuevos transferibles a futuros casos.\n\n"
            f"{SERIAL_DECODING_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_SERIAL_FIELDS}\n\n"
            f"{FORENSIC_SUGGESTED_TITLE_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_SUGGESTED_TITLE}\n\n"
            f"{DOUBLE_BRAIN_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_ACTIONABLE_FIELDS}\n\n"
            f"{GLOBAL_AUDIT_TRAIL_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_AUDIT_TRAIL_FIELDS}\n\n"
            f"{RESOLVED_REQUESTS_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_RESOLVED_FIELDS}\n\n"
            f"{FORENSIC_STRICT_QUESTIONS_USE_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_GEMSTONES_FIELDS}\n\n"
            f"{FORENSIC_JSON_JEWELRY_DETAILS}\n\n"
            f"{FORENSIC_CATALOG_INFERENCE_DIRECTIVE}\n\n"
            f"{FORENSIC_PHYSICAL_RFI_ONLY_DIRECTIVE}\n\n"
            f"{FORENSIC_EXPERT_REQUESTS_GOLDEN_RULE}\n\n"
            f"{FORENSIC_PHYSICAL_PRECISION_DIRECTIVE}\n\n"
            f"{FORENSIC_OPEN_ITEM_TYPE_DIRECTIVE}\n\n"
            f"{FORENSIC_RFI_DIRECTIVE}\n\n"
            f"{FORENSIC_JSON_EXPERT_REQUESTS}\n\n"
            f"{FORENSIC_CONTINUOUS_LEARNING_DIRECTIVE}\n\n"
            f"{VISUAL_ANCHORING_DIRECTIVE}\n"
            "Usa anomalies_detected y new_protocol_insights solo para hallazgos técnicos; "
            "las peticiones al perito van SOLO en expert_requests (ExpertRequest), cada una con direct_question. "
            "El impacto económico y de confianza solo en global_audit_trail.\n\n"
            "documentary_queries: rellena 1–2 consultas documentales quirúrgicas en el idioma técnico "
            "de la manufactura (sin palabras de precio ni subasta). Pista A = modelo/catálogo/museo; "
            "Pista B = punzón/sello/historia de taller. Array vacío solo si no hay identidad documental útil.\n\n"
            f"{STRICT_PLAIN_TEXT_OUTPUT_DIRECTIVE}"
        )
        prompt = (
            f"Caso {case_id}\n"
            f"Taxonomía: {taxonomy_key} ({display_name})\n"
            f"Categoría: {category_name}\n"
            f"Objeto: {object_description}\n"
            f"Notas perito: {context_notes}\n\n"
            f"=== INSPECTION CHECKLIST ===\n" + "\n".join(f"- {x}" for x in checklist) + "\n\n"
            f"=== RED FLAGS ===\n" + "\n".join(f"- {x}" for x in red_flags) + "\n\n"
            f"=== GUÍA CAD (subcategoría) ===\n{cad_guide}\n\n"
            f"=== ESTÁNDARES FAMILIA {family_parent} (hermanas: {', '.join(family_siblings) or '—'}) ===\n"
            + "\n".join(f"---\n{block}" for block in family_guides)
            + "\n"
        )
        raw = self._generate_json(system, prompt, image_paths)
        if not raw:
            return None
        repair_suffix = ""
        for attempt in range(2):
            try:
                report = _parse_model_json(raw, ForensicReport)
                if report.taxonomy_key != taxonomy_key:
                    report = report.model_copy(update={"taxonomy_key": taxonomy_key})
                if not report.category_name:
                    report = report.model_copy(update={"category_name": category_name or display_name})
                if not str(report.suggested_title or "").strip():
                    seed = str(report.category_name or category_name or display_name or "Pieza").strip()
                    report = report.model_copy(update={"suggested_title": " ".join(seed.split()[:6])})
                return report
            except json.JSONDecodeError as exc:
                _forensic_log(f"[FORENSE B] JSON informe inválido: {exc}")
                return None
            except ValidationError as exc:
                if attempt == 0:
                    repair_suffix = (
                        f"\n\n=== CORRECCIÓN OBLIGATORIA (validación esquema) ===\n{exc}\n"
                        "Si has_factory_serial=true, serial_decoding debe incluir los cuatro campos "
                        "y serial_authenticity_impact debe contener valida, contradice o indeterminado. "
                        "cada ExpertRequest debe incluir direct_question (amable, ≤2 oraciones, ≤300 chars, sin Markdown). "
                        "Incluye suggested_title (máx. 6 palabras, título comercial descriptivo)."
                    )
                    raw = self._generate_json(system, prompt + repair_suffix, image_paths)
                    if not raw:
                        _forensic_log(f"[FORENSE B] Informe no cumple esquema: {exc}")
                        return _lenient_forensic_report_from_json(
                            raw if isinstance(raw, str) else "",
                            taxonomy_key=taxonomy_key,
                            category_name=category_name,
                            display_name=display_name,
                        )
                    continue
                _forensic_log(f"[FORENSE B] Informe no cumple esquema; intento leniente: {exc}")
                partial = _lenient_forensic_report_from_json(
                    raw,
                    taxonomy_key=taxonomy_key,
                    category_name=category_name,
                    display_name=display_name,
                )
                if partial is not None:
                    return partial
                return None
        return None

    def _accumulate_usage_from_response(self, response) -> None:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        prompt_count = getattr(meta, "prompt_token_count", None)
        candidates_count = getattr(meta, "candidates_token_count", None)
        if prompt_count is not None:
            self._finops_tokens_in += int(prompt_count)
        if candidates_count is not None:
            self._finops_tokens_out += int(candidates_count)

    def _generate_json(self, system_instruction: str, prompt: str, image_paths: list) -> str | None:
        contents: list = []
        for path in image_paths:
            try:
                gemini_file = self.client.files.upload(file=path)
                contents.append(gemini_file)
            except Exception as exc:
                _forensic_log(f"[FORENSE] Imagen omitida (File API) {path}: {exc}")
        contents.append(prompt)

        for attempt in range(3):
            try:
                response = self.client.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.15,
                        response_mime_type="application/json",
                    ),
                )
                metric_line = api_metrics_line_from_response(response)
                if metric_line:
                    self._api_metrics_buffer.append(metric_line)
                self._accumulate_usage_from_response(response)
                return (response.text or "").strip()
            except Exception as exc:
                _forensic_log(f"[FORENSE] Inferencia JSON intento {attempt + 1}: {exc}")
                if attempt >= 2:
                    _forensic_log(f"[FORENSE] Inferencia JSON agotada (sin excepción de flujo): {exc}")
                    return None
                time.sleep(2 * (attempt + 1))
        return None