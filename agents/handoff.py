"""Paquete de traspaso Forense -> Tasador. Solo campos útiles para valorar."""

from __future__ import annotations

from typing import Any

_LENS_OR_DIRECTIVE_MARKERS = (
    "atención - directiva de resolución pericial",
    "google lens",
    "serpapi",
    "[visión]",
    "búsqueda inversa",
)

_DIMENSION_KEYS = ("length", "width", "height", "diameter")
_GEM_KEYS = ("gem_type", "cut", "estimated_carats", "is_main_stone")
_JEWELRY_KEYS = ("jewelry_typology", "ring_style", "setting_type")
_SERIAL_KEYS = (
    "serial_number_raw",
    "serial_format_analysis",
    "serial_dating_inference",
    "serial_authenticity_impact",
)


def _as_mapping(value: Any) -> dict:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        return dumped if isinstance(dumped, dict) else {}
    if isinstance(value, dict):
        return value
    return {}


def _clean_text(value: Any) -> str:
    text = str(value or "").strip()
    if text.casefold() in {"none", "null", "n/a"}:
        return ""
    return text


def _dedupe_texts(values: list[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        text = _clean_text(raw)
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _details_block(forensic: dict) -> dict:
    raw = forensic.get("detalles_especificos")
    data = _as_mapping(raw)
    return data


def _clean_dimensions(value: Any) -> dict:
    data = _as_mapping(value)
    cleaned: dict[str, float | int | str] = {}
    for key in _DIMENSION_KEYS:
        raw = data.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            cleaned[key] = raw
            continue
        text = _clean_text(raw)
        if text:
            cleaned[key] = text
    return cleaned


def _clean_gemstones(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    stones: list[dict] = []
    for item in value:
        data = _as_mapping(item)
        gem_type = _clean_text(data.get("gem_type"))
        if not gem_type:
            continue
        stone = {
            "gem_type": gem_type,
            "cut": _clean_text(data.get("cut")),
            "estimated_carats": _clean_text(data.get("estimated_carats")),
            "is_main_stone": bool(data.get("is_main_stone")),
        }
        stones.append({key: stone[key] for key in _GEM_KEYS})
    return stones


def _clean_jewelry(value: Any) -> dict:
    data = _as_mapping(value)
    cleaned = {key: _clean_text(data.get(key)) for key in _JEWELRY_KEYS}
    return {key: text for key, text in cleaned.items() if text}


def _clean_serial(value: Any) -> dict:
    data = _as_mapping(value)
    cleaned = {key: _clean_text(data.get(key)) for key in _SERIAL_KEYS}
    return {key: text for key, text in cleaned.items() if text}


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is None or value == "":
            continue
        if isinstance(value, (list, dict)) and not value:
            continue
        return value
    return None


def extract_forensic_domain_fields(forensic: dict | Any | None) -> dict:
    """Lee materiales, gemas, joyería, serie y cotas desde la raíz o `detalles_especificos`."""
    data = _as_mapping(forensic)
    details = _details_block(data)
    domain = _clean_text(details.get("dominio")).casefold()

    materials = list(data.get("primary_materials") or [])
    if domain == "singular":
        materials.extend(details.get("materiales_estimados") or [])

    gemstones = _clean_gemstones(
        _first_present(details.get("detected_gemstones"), data.get("detected_gemstones"))
    )
    jewelry = _clean_jewelry(
        _first_present(details.get("jewelry_details"), data.get("jewelry_details"))
    )
    serial = _clean_serial(
        _first_present(details.get("serial_decoding"), data.get("serial_decoding"))
    )
    has_serial = details.get("has_factory_serial")
    if has_serial is None:
        has_serial = data.get("has_factory_serial")
    dimensions = _clean_dimensions(data.get("dimensions_mm"))

    return {
        "materials": _dedupe_texts(materials),
        "detected_gemstones": gemstones,
        "jewelry_details": jewelry,
        "has_factory_serial": bool(has_serial or serial),
        "serial_decoding": serial,
        "dimensions_mm": dimensions,
    }


def _fact_pair(question: Any, answer: Any) -> dict | None:
    pregunta = _clean_text(question)
    respuesta = _clean_text(answer)
    if not pregunta or not respuesta:
        return None
    folded = f"{pregunta} {respuesta}".casefold()
    if any(marker in folded for marker in _LENS_OR_DIRECTIVE_MARKERS):
        return None
    return {"pregunta": pregunta, "respuesta": respuesta}


def _resolved_expert_facts(forensic: dict, expert_entries: list | None) -> list[dict]:
    facts: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def _push(pair: dict | None) -> None:
        if not pair:
            return
        key = (pair["pregunta"].casefold(), pair["respuesta"].casefold())
        if key in seen:
            return
        seen.add(key)
        facts.append(pair)

    for item in forensic.get("preguntas_resueltas") or []:
        row = _as_mapping(item)
        _push(_fact_pair(row.get("pregunta_original"), row.get("respuesta_usuario")))

    for item in expert_entries or []:
        row = _as_mapping(item)
        note = row.get("text_note") or row.get("respuesta_usuario") or row.get("note")
        question = row.get("pregunta_original") or row.get("direct_question") or "Aporte pericial"
        _push(_fact_pair(question, note))
    return facts


def _usable_user_notes(user_notes: str) -> str:
    text = _clean_text(user_notes)
    if not text:
        return ""
    folded = text.casefold()
    if any(marker in folded for marker in _LENS_OR_DIRECTIVE_MARKERS):
        return ""
    return text


def build_forensic_to_market_handoff(
    forensic_report: dict | Any | None,
    *,
    expert_entries: list | None = None,
    user_notes: str = "",
) -> dict:
    """Payload determinista para el Tasador, sin caja negra ni peticiones RFI crudas."""
    data = _as_mapping(forensic_report)
    domain = extract_forensic_domain_fields(data)
    attributes = data.get("key_attributes")
    if not isinstance(attributes, dict):
        attributes = {}
    attributes = {
        str(key): value
        for key, value in attributes.items()
        if str(key) not in {"internal_reasoning", "global_audit_trail", "expert_requests", "missing_data"}
    }
    facts = _resolved_expert_facts(data, expert_entries)
    # `user_notes` no entra en el JSON: el Tasador las recibe en su propia sección.
    # Solo se descartan aquí si arrastran Lens o la directiva de sistema.
    _usable_user_notes(user_notes)

    peso = data.get("peso_gramos")
    if isinstance(peso, str):
        peso = _clean_text(peso) or None
    if peso == "":
        peso = None

    documentary_references: list[dict] = []
    for item in data.get("documentary_references") or []:
        if hasattr(item, "model_dump"):
            row = item.model_dump()
        elif isinstance(item, dict):
            row = item
        else:
            continue
        if not bool(row.get("verified_by_judge")):
            continue
        url = _clean_text(row.get("url"))
        if not url:
            continue
        documentary_references.append(
            {
                "evidence_scope": _clean_text(row.get("evidence_scope")) or "unverified_legacy",
                "reference_type": _clean_text(row.get("reference_type")) or "official_catalog",
                "source_name": _clean_text(row.get("source_name")),
                "title": _clean_text(row.get("title")),
                "evidence_quote": _clean_text(row.get("evidence_quote")),
                "url": url,
            }
        )

    return {
        "suggested_title": _clean_text(data.get("suggested_title")),
        "taxonomy_key": _clean_text(data.get("taxonomy_key")),
        "category_name": _clean_text(data.get("category_name")),
        "item_type": _clean_text(data.get("item_type")),
        "materials": domain["materials"],
        "purity_or_grade": _clean_text(data.get("purity_or_grade")),
        "peso_gramos": peso,
        "estimated_weight_or_volume": _clean_text(data.get("estimated_weight_or_volume")),
        "dimensions_mm": domain["dimensions_mm"],
        "authenticity_signals": _dedupe_texts(list(data.get("authenticity_signals") or [])),
        "anomalies_detected": _dedupe_texts(list(data.get("anomalies_detected") or [])),
        "technical_summary": _clean_text(data.get("technical_summary")),
        "key_attributes": attributes,
        "jewelry_details": domain["jewelry_details"],
        "detected_gemstones": domain["detected_gemstones"],
        "has_factory_serial": domain["has_factory_serial"],
        "serial_decoding": domain["serial_decoding"],
        "resolved_expert_facts": facts,
        "documentary_references": documentary_references,
    }
