"""Contratos estructurados del consejo forense (Pydantic v2)."""

import re
import time
import unicodedata
from typing import Annotated, Any, Literal, Self, Union

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

# Importes de tasación: el LLM puede devolver 750.0 o "750 €" sin tumbar validación.
ValuationAmount = Union[float, str]

_VALUATION_NON_AMOUNT = frozenset(
    {"", "—", "-", "n/a", "na", "pendiente", "sin inferencia", "sin datos"}
)


def coerce_llm_valuation_amount(value: object) -> float | str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return float(value)
    if isinstance(value, float):
        return value
    text = str(value).strip()
    if not text:
        return ""
    if text.casefold() in _VALUATION_NON_AMOUNT:
        return text
    if re.search(r"[€$£]|\bEUR\b|\bUSD\b", text, re.I):
        return text
    cleaned = re.sub(r"[^\d.,\-+]", "", text.replace("€", ""))
    if not cleaned or cleaned in {"-", "+"}:
        return text
    normalized = cleaned.replace(",", ".")
    if normalized.count(".") > 1:
        normalized = normalized.replace(".", "", normalized.count(".") - 1)
    try:
        return float(normalized)
    except ValueError:
        return text


def format_valuation_amount(value: float | str | None, *, currency: str = "EUR") -> str:
    """Formato moneda para UI y dictamen cuando el campo es numérico nativo."""
    if value is None or value == "":
        return "—"
    if isinstance(value, (int, float)):
        amount = float(value)
        if abs(amount - round(amount)) < 0.05:
            number = f"{int(round(amount)):,}".replace(",", ".")
        else:
            number = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        cur = (currency or "EUR").strip()
        suffix = " €" if cur.upper() == "EUR" else f" {cur}"
        return f"{number}{suffix}"
    text = str(value).strip()
    if text.casefold() in _VALUATION_NON_AMOUNT:
        return text or "—"
    coerced = coerce_llm_valuation_amount(text)
    if isinstance(coerced, float):
        return format_valuation_amount(coerced, currency=currency)
    return text


def format_valuation_band(
    low: float | str | None,
    high: float | str | None,
    *,
    currency: str = "EUR",
) -> str:
    lo = format_valuation_amount(low, currency=currency)
    hi = format_valuation_amount(high, currency=currency)
    if lo == "—" and hi == "—":
        return "—"
    return f"{lo} – {hi}"

# Respuestas JSON del LLM: tolerar claves alucinadas sin tumbar el pipeline.
LLM_RESPONSE_CONFIG = ConfigDict(extra="ignore")

ActionableRequestType = Literal["necesita_foto", "necesita_medida", "verificacion_visual"]

SERIAL_DECODING_FIELD_KEYS: tuple[str, ...] = (
    "serial_number_raw",
    "serial_format_analysis",
    "serial_dating_inference",
    "serial_authenticity_impact",
)

_SERIAL_IMPACT_TOKENS = ("valida", "contradice", "indeterminado")


def normalize_snake_key(value: str) -> str:
    """UPPER_SNAKE_CASE ASCII sin tildes ni caracteres especiales."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.upper()
    text = re.sub(r"[^A-Z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text


def infer_parent_domain(taxonomy_key: str) -> str:
    parts = normalize_snake_key(taxonomy_key).split("_")
    return parts[0] if parts else normalize_snake_key(taxonomy_key)


def coerce_locale_decimal(value: object) -> float | None:
    """Normaliza '31,63' → 31.63 antes de validación Pydantic."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or text.casefold() in _VALUATION_NON_AMOUNT:
        return None
    text = text.replace(",", ".")
    text = re.sub(r"[^\d.\-+]", "", text)
    if not text or text in (".", "-", "+"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def coerce_locale_int(value: object) -> int | None:
    parsed = coerce_locale_decimal(value)
    if parsed is None:
        return None
    return int(round(parsed))


class SerialDecoding(BaseModel):
    """Decodificación pericial obligatoria cuando la pieza tiene número de serie o referencia de fábrica."""

    model_config = LLM_RESPONSE_CONFIG

    serial_number_raw: str = Field(..., min_length=1, description="Transcripción literal del serial")
    serial_format_analysis: str = Field(..., min_length=1, description="Estructura, prefijos y longitud")
    serial_dating_inference: str = Field(..., min_length=1, description="Ventana temporal deducida con justificación")
    serial_authenticity_impact: str = Field(
        ...,
        min_length=3,
        description="Juicio valida | contradice | indeterminado con motivo",
    )

    @field_validator(
        "serial_number_raw",
        "serial_format_analysis",
        "serial_dating_inference",
        "serial_authenticity_impact",
    )
    @classmethod
    def strip_nonempty(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Campo de decodificación de serie vacío")
        return text

    @field_validator("serial_authenticity_impact")
    @classmethod
    def impact_must_state_verdict(cls, value: str) -> str:
        low = value.casefold()
        if not any(token in low for token in _SERIAL_IMPACT_TOKENS):
            raise ValueError(
                "serial_authenticity_impact debe contener valida, contradice o indeterminado y el motivo"
            )
        return value


class DimensionsMm(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    length: float | None = Field(default=None, description="Largo en mm")
    width: float | None = Field(default=None, description="Ancho en mm")
    height: float | None = Field(default=None, description="Alto o espesor en mm")
    diameter: float | None = Field(default=None, description="Diámetro en mm")

    @field_validator("length", "width", "height", "diameter", mode="before")
    @classmethod
    def normalize_mm_numbers(cls, value: object) -> float | None:
        return coerce_locale_decimal(value)


class ResolvedRequest(BaseModel):
    """Pregunta ya respondida en la Mesa de Auditoría."""

    model_config = LLM_RESPONSE_CONFIG

    pregunta_original: str = Field(description="La pregunta visual que se le hizo al usuario.")
    respuesta_usuario: str = Field(description="Lo que respondió el usuario.")

    @field_validator("pregunta_original", "respuesta_usuario")
    @classmethod
    def strip_resolved(cls, value: str) -> str:
        return str(value or "").strip()


class ExpertEvidenceEntry(BaseModel):
    """Prueba pericial aportada manualmente por el experto humano."""

    model_config = LLM_RESPONSE_CONFIG

    text_note: str = Field(..., min_length=1, description="Conclusión de laboratorio o estado actualizado.")
    image_paths: list[str] = Field(
        default_factory=list,
        description="Rutas locales o URLs de respaldo (test, pieza limpia, macro).",
    )
    timestamp: float = Field(
        default_factory=time.time,
        description="Marca temporal del anexo.",
    )

    @field_validator("text_note", mode="before")
    @classmethod
    def strip_note(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("image_paths", mode="before")
    @classmethod
    def coerce_image_paths(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            return [text] if text else []
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
        return out

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_image_path(cls, data):
        if not isinstance(data, dict):
            return data
        legacy = str(data.get("image_path") or "").strip()
        paths = data.get("image_paths")
        if paths is None:
            data["image_paths"] = [legacy] if legacy else []
        elif legacy and legacy not in (paths if isinstance(paths, list) else []):
            merged = list(paths) if isinstance(paths, list) else []
            if legacy not in merged:
                merged.append(legacy)
            data["image_paths"] = merged
        data.pop("image_path", None)
        return data


class ActionableRequest(BaseModel):
    """Doble cerebro: razonamiento forense interno + petición visible al usuario."""

    model_config = LLM_RESPONSE_CONFIG

    internal_reasoning: str = Field(
        description=(
            "Fase 1: Razonamiento forense técnico. Invisible para el usuario final."
        ),
    )
    direct_question: str = Field(
        ...,
        max_length=300,
        description=(
            "Haz la pregunta de forma amable, profesional y contextualizada, pero concisa. "
            "Máximo 2 oraciones. Ejemplo: 'Para poder valorar correctamente la pieza, "
            "¿podría indicarme el peso en gramos?' NO uses Markdown ni escribas reflexiones largas."
        ),
    )
    request_type: ActionableRequestType = Field(
        description="Tipo de acción solicitada al usuario.",
    )
    is_resolved: bool = Field(
        default=False,
        description="True cuando el perito respondió (texto y/o evidencia) en Mesa de Auditoría.",
    )
    evidence_urls: list[str] = Field(
        default_factory=list,
        description="Rutas o URLs de evidencias fotográficas asociadas a esta petición RFI (1:N).",
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_request_fields(cls, data):
        if isinstance(data, dict):
            if not str(data.get("direct_question") or "").strip():
                legacy = (
                    str(data.get("direct_question_max_15_words") or "").strip()
                    or str(data.get("user_prompt") or "").strip()
                )
                if legacy:
                    data["direct_question"] = legacy
            data.pop("user_prompt", None)
            data.pop("direct_question_max_15_words", None)
            urls = data.get("evidence_urls")
            if not isinstance(urls, list):
                legacy_ev = str(data.get("evidence_url") or "").strip()
                data["evidence_urls"] = [legacy_ev] if legacy_ev else []
            else:
                data["evidence_urls"] = [str(u).strip() for u in urls if str(u or "").strip()]
            data.pop("evidence_url", None)
        return data

    @field_validator("direct_question", mode="before")
    @classmethod
    def normalize_direct_question(cls, value: object) -> str:
        text = str(value or "").strip()
        text = re.sub(r"\*+", "", text)
        text = re.sub(r"#+\s*", "", text)
        text = re.sub(r"^\s*[-•]\s+", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            raise ValueError("ExpertRequest requiere direct_question no vacía")
        return text

    @field_validator("direct_question")
    @classmethod
    def check_direct_question_length(cls, v: str) -> str:
        if len(v) > 300:
            raise ValueError(
                "TEXTO DEMASIADO LARGO (máx. 300 caracteres). Máximo 2 oraciones amables, sin justificaciones."
            )
        sentences = [s.strip() for s in re.split(r"[.!?]+", v) if s.strip()]
        if len(sentences) > 2:
            raise ValueError(
                "MÁXIMO 2 ORACIONES en direct_question. Pregunta amable y concisa, sin reflexiones largas."
            )
        return v

    @field_validator("internal_reasoning")
    @classmethod
    def strip_nonempty_internal(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("ActionableRequest requiere internal_reasoning no vacío")
        return text


# Contrato canónico RFI: cada duda al perito es un ExpertRequest (misma forma que ActionableRequest).
ExpertRequest = ActionableRequest


def expert_request_direct_question(item: dict | ActionableRequest | None) -> str:
    """Texto visible de la duda (direct_question canónico; legado)."""
    if item is None:
        return ""
    if isinstance(item, ActionableRequest):
        return str(item.direct_question or "").strip()
    if isinstance(item, dict):
        return str(
            item.get("direct_question")
            or item.get("direct_question_max_15_words")
            or item.get("user_prompt")
            or ""
        ).strip()
    if hasattr(item, "direct_question"):
        return str(getattr(item, "direct_question", "") or "").strip()
    return ""


def forensic_expert_requests_from_dict(forensic: dict | None) -> list:
    """Lee peticiones pendientes del informe (canónico expert_requests, legacy recomendaciones)."""
    if not isinstance(forensic, dict):
        return []
    raw = forensic.get("expert_requests")
    if raw is None:
        raw = forensic.get("recomendaciones") or forensic.get("active_questions")
    return list(raw) if isinstance(raw, list) else []


class JewelryForensicDetails(BaseModel):
    """Taxonomía híbrida de joyería: catálogo orientativo + texto libre."""

    model_config = LLM_RESPONSE_CONFIG

    jewelry_typology: str = Field(
        default="",
        description=(
            "Tipología de pieza (texto libre). Clasifica por anatomía funcional: "
            "aguja + cierre → Broche; puños → Gemelos; orejas → Pendientes / Aretes; "
            "corona de cabeza → Tiara / Diadema; aro en dedo → Anillo / Sortija. "
            "Usa el término técnico exacto que observas."
        ),
    )
    ring_style: str = Field(
        default="",
        description=(
            "Describe el estilo técnico. Ejemplos comunes: Solitario, Sello / Signet, Halo, "
            "Tresillo, Toi et Moi, Alianza, Art Decó, Catedral, Bypass. "
            "Eres libre de usar el término técnico exacto si no está en esta lista."
        ),
    )
    setting_type: str = Field(
        default="",
        description=(
            "Engaste principal u observación de montura. Ejemplos: Garras, Bisel, Cabujón, "
            "Canasta, Carril, Pavé (solo si aplica a toda la montura), Sin piedra, Sello macizo. "
            "Texto libre permitido; no fuerces 'micro pavé' en anillos sello u otras piezas sin pavé."
        ),
    )

    @field_validator("jewelry_typology", "ring_style", "setting_type", mode="before")
    @classmethod
    def strip_jewelry_text(cls, value):
        return str(value or "").strip()


class DetectedGemstone(BaseModel):
    """Piedra estructurada detectada en peritaje forense (joyería)."""

    model_config = LLM_RESPONSE_CONFIG

    gem_type: str = Field(
        ...,
        min_length=1,
        description=(
            "Especie o tipo en texto libre (Diamante, Ónix, Zafiro, Cuarzo…). "
            "No inventes piedras por defecto ni listes pavé genérico sin conteo individual."
        ),
    )
    cut: str = Field(default="", description="Talla observable (ej. Brillante, Cabujón).")
    estimated_carats: str = Field(
        default="",
        description="Quilates estimados como string legible (ej. ~0.10 ct).",
    )
    is_main_stone: bool = Field(
        default=False,
        description="True si es la gema principal de la pieza (como máximo una).",
    )

    @field_validator("gem_type", "cut", "estimated_carats", mode="before")
    @classmethod
    def strip_gem_text(cls, value):
        return str(value or "").strip()

    @field_validator("is_main_stone", mode="before")
    @classmethod
    def coerce_main_stone(cls, value):
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in ("1", "true", "yes", "sí", "si", "principal")


class SynthesizedRubric(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    taxonomy_key: str = Field(..., min_length=3, max_length=128)
    parent_domain: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(..., min_length=2, max_length=256)
    inspection_checklist: list[str] = Field(default_factory=list)
    authenticity_red_flags: list[str] = Field(default_factory=list)
    cad_measurement_guide: str = Field(default="")

    @field_validator("taxonomy_key", "parent_domain")
    @classmethod
    def normalize_keys(cls, value: str) -> str:
        return normalize_snake_key(value)


class DetallesJoyeria(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    dominio: Literal["joyeria"] = "joyeria"
    jewelry_details: JewelryForensicDetails | None = Field(default=None)
    detected_gemstones: list[DetectedGemstone] = Field(default_factory=list)


class DetallesRelojeria(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    dominio: Literal["relojeria"] = "relojeria"
    has_factory_serial: bool = Field(default=False)
    serial_decoding: SerialDecoding | None = Field(default=None)


class ObjetoSingular(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    dominio: Literal["singular"] = "singular"
    descripcion_tecnica_libre: str = Field(default="")
    materiales_estimados: list[str] = Field(default_factory=list)
    sugiere_nueva_categoria: bool = Field(default=False)
    nombre_categoria_sugerida: str | None = Field(default=None)
    campos_estructurales_sugeridos: list[str] = Field(default_factory=list)


_DOC_REFERENCE_TYPES = {"official_catalog", "museum_archive", "pattern_catalog", "hallmark_registry"}
_DOC_REFERENCE_ORIGINS = {"lens", "serper_doc"}
_DOC_EVIDENCE_SCOPES = {"object_proof", "hallmark_proof", "context_reference", "unverified_legacy"}


class DocumentaryReference(BaseModel):
    """Fuente documental verificada: catálogo, museo o registro de punzones."""

    model_config = LLM_RESPONSE_CONFIG

    url: str = Field(..., min_length=8)
    title: str = Field(default="")
    source_name: str = Field(default="")
    reference_type: Literal["official_catalog", "museum_archive", "pattern_catalog", "hallmark_registry"] = Field(
        default="official_catalog"
    )
    origin: Literal["lens", "serper_doc"] = Field(default="lens")
    verification_note: str = Field(default="")
    evidence_quote: str = Field(
        default="",
        description="Cita literal breve extraída del contenido real de la página que acredita el objeto o el punzón.",
    )
    evidence_scope: Literal["object_proof", "hallmark_proof", "context_reference", "unverified_legacy"] = Field(
        default="unverified_legacy"
    )
    verified_by_judge: bool = Field(default=False)
    evidence_tier: int = Field(
        default=0,
        ge=0,
        le=3,
        description=(
            "Nivel de evidencia: 3=ficha dedicada objeto/museo/punzón, "
            "2=colección/serie oficial, 1=contexto/exposición/enciclopedia, 0=legacy/sin nivel."
        ),
    )
    role_label: str = Field(
        default="",
        description=(
            "Etiqueta editorial breve y honesta del papel de la fuente "
            "(ej. 'FICHA DE MUSEO', 'FICHA OFICIAL DE PRODUCTO', 'CATÁLOGO OFICIAL DE COLECCIÓN', "
            "'EXPOSICIÓN MUSEÍSTICA', 'REFERENCIA ENCICLOPÉDICA')."
        ),
    )

    @field_validator(
        "url",
        "title",
        "source_name",
        "verification_note",
        "evidence_quote",
        "role_label",
        mode="before",
    )
    @classmethod
    def strip_documentary_text(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("url")
    @classmethod
    def require_http_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("La URL documental debe usar http:// o https://")
        return value


class ForensicReport(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    taxonomy_key: str
    category_name: str
    suggested_title: str = Field(
        ...,
        description=(
            "Un título comercial corto y descriptivo para el objeto "
            "(ej. 'Encendedor Dunhill Savory Plata', 'Anillo Oro 18k con Zafiro'). Máximo 6 palabras."
        ),
    )
    primary_materials: list[str] = Field(default_factory=list)
    purity_or_grade: str | None = Field(
        default=None,
        description="Ley/pureza (texto). Null si indeterminado.",
    )
    peso_gramos: float | None = Field(
        default=None,
        description=(
            "Peso en gramos solo si consta en báscula o notas verificadas. "
            "Null si desconocido (usar expert_requests, no estimar visualmente)."
        ),
    )
    estimated_weight_or_volume: str | None = Field(
        default=None,
        description=(
            "Resumen legible de peso/volumen solo con dato verificado. "
            "Null si falta báscula; no rellenar con estimaciones visuales."
        ),
    )
    detalles_especificos: Annotated[
        Union[DetallesJoyeria, DetallesRelojeria, ObjetoSingular],
        Field(discriminator="dominio"),
    ]
    key_attributes: dict[str, Any] = Field(default_factory=dict)
    dimensions_mm: DimensionsMm | None = Field(
        default=None,
        description="Milímetros verificados. Null o campos null si no hay medición fiable.",
    )
    authenticity_signals: list[str] = Field(default_factory=list)
    anomalies_detected: list[str] = Field(default_factory=list)
    new_protocol_insights: list[str] = Field(default_factory=list)
    confidence_score: int = Field(default=0, ge=0, le=100)
    technical_summary: str = ""
    item_type: str = Field(
        default="",
        description=(
            "Macro-taxonomía en texto libre por anatomía funcional (Broche, Gemelos, Tiara, "
            "Pendientes, Anillo…). Replica coherencia con detalles_especificos (rama joyería)."
        ),
    )
    expert_requests: list[ExpertRequest] = Field(
        default_factory=list,
        description=(
            "Lista ESTRICTA y DINÁMICA de preguntas directas al humano (RFI). Solicitar solo datos empíricos "
            "(peso, mm, fotos macro). El agente forense NO pausa el pipeline: el orquestador lee esta lista "
            "y decide HALT. 0 ítems si no falta nada; N ítems atómicos si faltan varias mediciones."
        ),
    )
    global_audit_trail: list[str] = Field(
        default_factory=list,
        description=(
            "CAJA NEGRA (Solo Admin): Registro inmutable de decisiones. Documenta aquí el impacto "
            "de cualquier dato nuevo. Ej: 'El usuario confirmó 16mm de cota Z. Impacto: Se valida Ref. "
            "11071, aumentando certeza pericial al 92% y subiendo valoración a 550€'."
        ),
    )
    preguntas_resueltas: list[ResolvedRequest] = Field(
        default_factory=list,
        description="Historial de preguntas ya respondidas.",
    )
    documentary_references: list[DocumentaryReference] = Field(default_factory=list)
    documentary_queries: list[str] = Field(
        default_factory=list,
        description=(
            "Hasta 2 consultas documentales quirúrgicas en el idioma técnico de la manufactura "
            "(sin palabras de precio): Pista A para modelo/catálogo/museo y Pista B para "
            "punzón/sello/transición histórica."
        ),
    )
    documentary_search_summary: str = Field(
        default="",
        description=(
            "Constancia pericial del resultado documental "
            "(o de búsqueda negativa en cadena de custodia)."
        ),
    )

    @field_validator("documentary_references", mode="before")
    @classmethod
    def coerce_documentary_references(cls, value: object) -> list:
        if value is None or not isinstance(value, list):
            return []
        kept: list = []
        for item in value:
            if len(kept) >= 2:
                break
            if isinstance(item, DocumentaryReference):
                kept.append(item)
                continue
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if len(url) < 8 or not url.startswith(("http://", "https://")):
                continue
            row = dict(item)
            row["url"] = url
            row["title"] = str(row.get("title") or "").strip()
            row["source_name"] = str(row.get("source_name") or "").strip()
            row["verification_note"] = str(row.get("verification_note") or "").strip()
            row["evidence_quote"] = str(row.get("evidence_quote") or "").strip()
            row["role_label"] = str(row.get("role_label") or "").strip()
            try:
                tier = int(row.get("evidence_tier"))
            except (TypeError, ValueError):
                tier = 0
            row["evidence_tier"] = max(0, min(3, tier))
            if row.get("reference_type") not in _DOC_REFERENCE_TYPES:
                row["reference_type"] = "official_catalog"
            if row.get("origin") not in _DOC_REFERENCE_ORIGINS:
                row["origin"] = "lens"
            if row.get("evidence_scope") not in _DOC_EVIDENCE_SCOPES:
                row["evidence_scope"] = "unverified_legacy"
            row["verified_by_judge"] = bool(row.get("verified_by_judge"))
            kept.append(row)
        return kept

    @field_validator("documentary_queries", mode="before")
    @classmethod
    def coerce_documentary_queries(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        kept: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if not text or text in kept:
                continue
            kept.append(text)
            if len(kept) >= 3:
                break
        return kept

    @field_validator("documentary_search_summary", mode="before")
    @classmethod
    def coerce_documentary_search_summary(cls, value: object) -> str:
        return str(value or "").strip()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def missing_data(self) -> list[ExpertRequest]:
        """Alias legible roadmap 2.1: datos físicos bloqueantes (= expert_requests activos)."""
        return list(self.expert_requests or [])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def jewelry_details(self) -> JewelryForensicDetails | None:
        if getattr(self.detalles_especificos, "dominio", None) == "joyeria":
            return self.detalles_especificos.jewelry_details
        return None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def detected_gemstones(self) -> list[DetectedGemstone]:
        if getattr(self.detalles_especificos, "dominio", None) == "joyeria":
            return self.detalles_especificos.detected_gemstones
        return []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def has_factory_serial(self) -> bool:
        if getattr(self.detalles_especificos, "dominio", None) == "relojeria":
            return self.detalles_especificos.has_factory_serial
        return False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def serial_decoding(self) -> SerialDecoding | None:
        if getattr(self.detalles_especificos, "dominio", None) == "relojeria":
            return self.detalles_especificos.serial_decoding
        return None

    @field_validator("purity_or_grade", "estimated_weight_or_volume", mode="before")
    @classmethod
    def allow_optional_text_fields(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.casefold() in _VALUATION_NON_AMOUNT:
            return None
        return text

    @field_validator("peso_gramos", mode="before")
    @classmethod
    def coerce_peso_gramos(cls, value: object) -> float | None:
        return coerce_locale_decimal(value)

    @field_validator("dimensions_mm", mode="before")
    @classmethod
    def coerce_dimensions_mm(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if isinstance(value, dict):
            dm = dict(value)
            for key in ("length", "width", "height", "diameter"):
                if key in dm:
                    dm[key] = coerce_locale_decimal(dm.get(key))
            return dm
        return value

    @field_validator("global_audit_trail", mode="before")
    @classmethod
    def coerce_global_audit_trail(cls, value):
        if value is None:
            return []
        if not isinstance(value, list):
            return []
        return [str(x).strip() for x in value if str(x).strip()]

    @field_validator("taxonomy_key")
    @classmethod
    def normalize_taxonomy(cls, value: str) -> str:
        return normalize_snake_key(value)

    @field_validator("suggested_title", mode="before")
    @classmethod
    def normalize_suggested_title(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("suggested_title")
    @classmethod
    def clamp_suggested_title_words(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("ForensicReport requiere suggested_title no vacío")
        words = text.split()
        if len(words) > 6:
            return " ".join(words[:6])
        return text

    @model_validator(mode="before")
    @classmethod
    def coerce_serial_decoding(cls, data):
        if not isinstance(data, dict):
            return data
        if not str(data.get("suggested_title") or "").strip():
            seed = (
                str(data.get("category_name") or "").strip()
                or str(data.get("item_type") or "").strip()
                or "Pieza identificada"
            )
            data["suggested_title"] = " ".join(seed.split()[:6])
        attrs = dict(data.get("key_attributes") or {})
        legacy_sd = data.get("serial_decoding")
        if isinstance(legacy_sd, dict):
            for key in SERIAL_DECODING_FIELD_KEYS:
                val = legacy_sd.get(key)
                if val is not None and str(val).strip():
                    attrs[key] = str(val).strip()

        # TODO: migrar a validador de rama (DetallesRelojeria)
        has_flag = data.get("has_factory_serial")
        if has_flag is None:
            has_flag = bool(str(attrs.get("serial_number_raw") or "").strip())
        if not has_flag:
            has_flag = any(str(attrs.get(k) or "").strip() for k in SERIAL_DECODING_FIELD_KEYS[1:])
        has_flag = bool(has_flag)

        if has_flag and not legacy_sd:
            if all(str(attrs.get(k) or "").strip() for k in SERIAL_DECODING_FIELD_KEYS):
                legacy_sd = {k: str(attrs[k]).strip() for k in SERIAL_DECODING_FIELD_KEYS}
        data["key_attributes"] = attrs

        raw_reqs = data.get("expert_requests")
        if raw_reqs is None:
            raw_reqs = data.get("recomendaciones") or data.get("active_questions")
        if raw_reqs is None:
            data["expert_requests"] = []
        elif isinstance(raw_reqs, list):
            cleaned_reqs: list[dict] = []
            for item in raw_reqs:
                if not isinstance(item, dict):
                    continue
                row = dict(item)
                if not str(row.get("direct_question") or "").strip():
                    legacy_q = (
                        str(row.get("direct_question_max_15_words") or "").strip()
                        or str(row.get("user_prompt") or "").strip()
                    )
                    if legacy_q:
                        row["direct_question"] = legacy_q
                row.pop("user_prompt", None)
                row.pop("direct_question_max_15_words", None)
                cleaned_reqs.append(row)
            data["expert_requests"] = cleaned_reqs
        else:
            data["expert_requests"] = []
        resolved_keys = {
            str(r.get("pregunta_original") or "").strip().casefold()
            for r in (data.get("preguntas_resueltas") or [])
            if isinstance(r, dict) and str(r.get("pregunta_original") or "").strip()
        }
        filtered_reqs: list[dict] = []
        for row in data.get("expert_requests") or []:
            if not isinstance(row, dict):
                continue
            dq = str(row.get("direct_question") or row.get("user_prompt") or "").strip()
            if dq.casefold() in resolved_keys or expert_request_looks_like_reflection(dq):
                continue
            filtered_reqs.append(row)
        data["expert_requests"] = filtered_reqs
        data.pop("recomendaciones", None)
        data.pop("active_questions", None)
        data.pop("expert_question", None)
        data.pop("requires_expert_input", None)
        data.pop("requires_human", None)
        data.pop("pending_rfi", None)
        item_type = str(data.get("item_type") or "").strip()
        jd = data.get("jewelry_details")
        if not item_type and isinstance(jd, dict):
            item_type = str(jd.get("jewelry_typology") or "").strip()
        if item_type:
            data["item_type"] = item_type

        if "confidence_score" in data:
            coerced_score = coerce_locale_int(data.get("confidence_score"))
            if coerced_score is not None:
                data["confidence_score"] = max(0, min(100, coerced_score))

        if data.get("peso_gramos") is not None:
            data["peso_gramos"] = coerce_locale_decimal(data.get("peso_gramos"))

        ew = data.get("estimated_weight_or_volume")
        if ew is not None and str(ew).strip().casefold() in (
            "null",
            "n/a",
            "desconocido",
            "estimado",
            "sin datos",
        ):
            data["estimated_weight_or_volume"] = None
        elif isinstance(ew, str) and ew.strip().casefold().startswith(("~", "aprox", "estim")):
            low = ew.casefold()
            if "báscula" not in low and "bascula" not in low and "verificado" not in low:
                data["estimated_weight_or_volume"] = None

        dm = data.get("dimensions_mm")
        if dm is None or dm == "":
            data["dimensions_mm"] = None
        elif isinstance(dm, dict):
            for key in ("length", "width", "height", "diameter"):
                if key in dm:
                    dm[key] = coerce_locale_decimal(dm.get(key))

        if data.get("global_audit_trail") is None:
            data["global_audit_trail"] = []

        raw_resolved = data.get("preguntas_resueltas")
        if raw_resolved is None:
            data["preguntas_resueltas"] = []
        elif isinstance(raw_resolved, list):
            data["preguntas_resueltas"] = [item for item in raw_resolved if isinstance(item, dict)]
        else:
            data["preguntas_resueltas"] = []

        raw_gems = data.get("detected_gemstones")
        if raw_gems is None:
            raw_gems = []
        elif isinstance(raw_gems, list):
            raw_gems = [item for item in raw_gems if isinstance(item, dict)]
        else:
            raw_gems = []

        jd = data.get("jewelry_details")
        if jd is None or jd == "":
            jd = None
        elif isinstance(jd, dict) and not any(str(v or "").strip() for v in jd.values()):
            jd = None

        if not data.get("detalles_especificos"):
            parent = infer_parent_domain(str(data.get("taxonomy_key") or ""))
            if parent in ("JOYERIA", "JEWELRY", "GEMOLOGY", "GEM") or jd or raw_gems:
                data["detalles_especificos"] = {
                    "dominio": "joyeria",
                    "jewelry_details": jd,
                    "detected_gemstones": raw_gems,
                }
            elif parent in ("RELOJERIA", "WATCH", "WATCHES", "HOROLOGY") or has_flag or legacy_sd:
                data["detalles_especificos"] = {
                    "dominio": "relojeria",
                    "has_factory_serial": has_flag,
                    "serial_decoding": legacy_sd,
                }
            else:
                data["detalles_especificos"] = {"dominio": "singular"}
        for legacy_key in ("has_factory_serial", "serial_decoding", "jewelry_details", "detected_gemstones"):
            data.pop(legacy_key, None)

        return data

    @model_validator(mode="after")
    def require_serial_when_flagged(self) -> Self:
        # TODO: migrar a validador de rama — exigir serial_decoding si has_factory_serial
        # if self.has_factory_serial and self.serial_decoding is None:
        #     raise ValueError(
        #         "has_factory_serial=true exige serial_decoding con los cuatro campos de análisis pericial"
        #     )
        de = self.detalles_especificos
        if isinstance(de, DetallesRelojeria) and de.serial_decoding is not None:
            merged = dict(self.key_attributes)
            for key, val in de.serial_decoding.model_dump().items():
                merged[key] = val
            object.__setattr__(self, "key_attributes", merged)
        return self


def serial_decoding_dict(report: ForensicReport | dict) -> dict[str, str]:
    """Vista unificada de decodificación de serie (estructurada o legado en key_attributes)."""
    if isinstance(report, ForensicReport):
        de = report.detalles_especificos
        if isinstance(de, DetallesRelojeria) and de.serial_decoding is not None:
            return de.serial_decoding.model_dump()
        data = report.key_attributes or {}
    else:
        forensic = report or {}
        de_raw = forensic.get("detalles_especificos")
        if isinstance(de_raw, dict) and de_raw.get("dominio") == "relojeria":
            sd = de_raw.get("serial_decoding")
            if isinstance(sd, dict):
                return {k: str(sd.get(k) or "").strip() for k in SERIAL_DECODING_FIELD_KEYS}
        sd = forensic.get("serial_decoding")
        if isinstance(sd, dict):
            return {k: str(sd.get(k) or "").strip() for k in SERIAL_DECODING_FIELD_KEYS}
        data = forensic.get("key_attributes") or {}
    return {k: str(data.get(k) or "").strip() for k in SERIAL_DECODING_FIELD_KEYS}


_REFLECTION_NOT_RFI_MARKERS = (
    "confirmamos",
    "según lo",
    "según la",
    "queda claro",
    "ya indicó",
    "ya indicaste",
    "gracias",
    "conclusión",
    "reflexión",
    "de acuerdo con",
    "como ya",
    "dato confirmado",
)


def expert_request_looks_like_reflection(prompt: str) -> bool:
    """Filtra pseudo-preguntas que son conclusiones (Etapa 2.2)."""
    text = str(prompt or "").strip()
    if not text:
        return True
    low = text.casefold()
    if any(marker in low for marker in _REFLECTION_NOT_RFI_MARKERS):
        return True
    if "?" not in text and len(text) > 160:
        return True
    return False


def prune_expert_requests_against_resolved(report: ForensicReport) -> ForensicReport:
    """Retira expert_requests ya cubiertas en preguntas_resueltas o que son reflexiones."""
    resolved = {
        str(r.pregunta_original or "").strip().casefold()
        for r in (report.preguntas_resueltas or [])
        if str(r.pregunta_original or "").strip()
    }
    kept: list[ExpertRequest] = []
    for req in report.expert_requests or []:
        prompt = expert_request_direct_question(req)
        key = prompt.casefold()
        if not prompt or key in resolved or expert_request_looks_like_reflection(prompt):
            continue
        kept.append(req)
    if len(kept) == len(report.expert_requests or []):
        return report
    return report.model_copy(update={"expert_requests": kept})


def deduplicate_forensic_expert_requests(report: ForensicReport) -> ForensicReport:
    """Colapsa expert_requests duplicadas (misma direct_question normalizada)."""
    seen: set[str] = set()
    kept: list[ExpertRequest] = []
    for req in report.expert_requests or []:
        key = expert_request_direct_question(req).casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(req)
    if len(kept) == len(report.expert_requests or []):
        return report
    return report.model_copy(update={"expert_requests": kept})


class TaxonomyGuess(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    taxonomy_key: str
    parent_domain: str
    display_name: str
    category_name: str = ""
    rationale: str = ""
    reuses_existing_key: bool = False

    @field_validator("taxonomy_key", "parent_domain")
    @classmethod
    def normalize_keys(cls, value: str) -> str:
        return normalize_snake_key(value)


_MATCH_TIERS = {"", "EXACT_MATCH", "CLOSE_VARIANT", "CATEGORY_PROXY", "INSUFFICIENT_DATA"}
_PRICE_TYPES = {"", "sold_auction", "active_listing", "catalog_estimate", "unknown"}
_LOT_FORMATS = {"", "single_item", "complete_set", "incomplete_set", "mixed_lot", "unknown"}
_VISUAL_VERDICTS = {"", "EXACT_VISUAL", "SIMILAR_VISUAL", "VISUAL_MISMATCH", "UNVERIFIED"}
_VISUAL_VERDICT_ALIASES = {
    "EXACTVISUAL": "EXACT_VISUAL",
    "SIMILARVISUAL": "SIMILAR_VISUAL",
    "VISUALMISMATCH": "VISUAL_MISMATCH",
    "UNVERIFIED": "UNVERIFIED",
}
_COVERAGE_STATUSES = {
    "",
    "direct_comparables",
    "close_variants_only",
    "archive_rarity_candidate",
    "fantasy_or_anomaly_risk",
    "unindexed_vintage",
}
_MATCH_TIER_ALIASES = {
    "EXACT": "EXACT_MATCH",
    "EXACTMATCH": "EXACT_MATCH",
    "CLOSE": "CLOSE_VARIANT",
    "CLOSEVARIANT": "CLOSE_VARIANT",
    "VARIANT": "CLOSE_VARIANT",
    "PROXY": "CATEGORY_PROXY",
    "CATEGORY": "CATEGORY_PROXY",
    "CATEGORYPROXY": "CATEGORY_PROXY",
    "INSUFFICIENT": "INSUFFICIENT_DATA",
    "INSUFFICIENTDATA": "INSUFFICIENT_DATA",
}
_PRICE_TYPE_ALIASES = {
    "sold": "sold_auction",
    "soldauction": "sold_auction",
    "auction": "sold_auction",
    "remate": "sold_auction",
    "vendido": "sold_auction",
    "active": "active_listing",
    "activelisting": "active_listing",
    "listing": "active_listing",
    "anuncio": "active_listing",
    "catalog": "catalog_estimate",
    "catalogestimate": "catalog_estimate",
    "estimate": "catalog_estimate",
    "estimacion": "catalog_estimate",
}
_LOT_FORMAT_ALIASES = {
    "single": "single_item",
    "singleitem": "single_item",
    "item": "single_item",
    "pieza": "single_item",
    "complete": "complete_set",
    "completeset": "complete_set",
    "set": "complete_set",
    "conjunto": "complete_set",
    "incomplete": "incomplete_set",
    "incompleteset": "incomplete_set",
    "mixed": "mixed_lot",
    "mixedlot": "mixed_lot",
}


def _enum_token(value: object, *, uppercase: bool = False) -> str:
    text = re.sub(r"[\s\-]+", "_", str(value or "").strip())
    text = re.sub(r"[^A-Za-z0-9_]+", "", text)
    text = re.sub(r"_+", "_", text).strip("_")
    if not text:
        return ""
    return text.upper() if uppercase else text.lower()


def _coerce_closed_enum(
    value: object,
    allowed: set[str],
    aliases: dict[str, str],
    *,
    uppercase: bool = False,
    unknown_fallback: str = "",
) -> str:
    token = _enum_token(value, uppercase=uppercase)
    if not token:
        return ""
    if token in allowed:
        return token
    compact = token.replace("_", "")
    mapped = aliases.get(compact)
    if mapped in allowed:
        return mapped
    return unknown_fallback


class MarketComparable(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    source: str = Field(default="", description="Origen: CH_GALLERY, web, subasta, catálogo…")
    title: str = Field(default="", description="Título breve del comparable.")
    price_estimate: str = Field(default="", description="Precio o banda en prosa (ej. ~12.500 EUR).")
    similarity_or_relevance: str = Field(default="", description="Por qué es comparable en prosa.")
    notes: str = Field(default="", description="Notas adicionales en prosa.")
    url: str = Field(
        default="",
        description="URL literal verificada del lote o anuncio, o vacío si no existe.",
    )
    match_tier: Literal["", "EXACT_MATCH", "CLOSE_VARIANT", "CATEGORY_PROXY", "INSUFFICIENT_DATA"] = Field(
        default="",
        description="Nivel honesto de coincidencia con la pieza peritada.",
    )
    price_type: Literal["", "sold_auction", "active_listing", "catalog_estimate", "unknown"] = Field(
        default="",
        description="Naturaleza del precio: remate vendido, anuncio activo o estimación de catálogo.",
    )
    lot_format: Literal["", "single_item", "complete_set", "incomplete_set", "mixed_lot", "unknown"] = Field(
        default="",
        description="Formato del lote comparable frente a la pieza analizada.",
    )
    what_matches: str = Field(
        default="",
        description="Elementos que sí coinciden con la pieza peritada.",
    )
    what_differs: str = Field(
        default="",
        description="Diferencias clave respecto a la pieza peritada (patrón, nº de piezas, época, estado, firma).",
    )
    thumbnail_url: str = Field(
        default="",
        description="URL verificada de la miniatura del comparable.",
    )
    visual_verdict: Literal["", "EXACT_VISUAL", "SIMILAR_VISUAL", "VISUAL_MISMATCH", "UNVERIFIED"] = Field(
        default="",
        description="Veredicto del Juez Visual Multimodal.",
    )
    visual_audit_note: str = Field(
        default="",
        description="Observación breve del Juez Visual sobre identidad y completitud.",
    )
    visual_completeness_mismatch: bool = Field(
        default=False,
        description="True si la imagen del comparable muestra ausencia de componentes clave respecto a la pieza peritada.",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_comparable_honesty(cls, data):
        if not isinstance(data, dict):
            return data
        if not str(data.get("url") or "").strip() and str(data.get("link") or "").strip():
            data["url"] = str(data.get("link")).strip()
        data.pop("link", None)
        data["match_tier"] = _coerce_closed_enum(
            data.get("match_tier"),
            _MATCH_TIERS,
            _MATCH_TIER_ALIASES,
            uppercase=True,
            unknown_fallback="",
        )
        data["price_type"] = _coerce_closed_enum(
            data.get("price_type"),
            _PRICE_TYPES,
            _PRICE_TYPE_ALIASES,
            unknown_fallback="unknown" if _enum_token(data.get("price_type")) else "",
        )
        data["lot_format"] = _coerce_closed_enum(
            data.get("lot_format"),
            _LOT_FORMATS,
            _LOT_FORMAT_ALIASES,
            unknown_fallback="unknown" if _enum_token(data.get("lot_format")) else "",
        )
        data["visual_verdict"] = _coerce_closed_enum(
            data.get("visual_verdict"),
            _VISUAL_VERDICTS,
            _VISUAL_VERDICT_ALIASES,
            uppercase=True,
            unknown_fallback="",
        )
        flag = data.get("visual_completeness_mismatch")
        if isinstance(flag, str):
            data["visual_completeness_mismatch"] = flag.strip().casefold() in {"1", "true", "yes", "si", "sí"}
        else:
            data["visual_completeness_mismatch"] = bool(flag)
        return data


class MarketValuationReport(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    estimated_value_low: ValuationAmount = Field(
        default="",
        description="Banda baja Mercado Secundario / FMV Escenario A (no liquidación).",
    )
    estimated_value_high: ValuationAmount = Field(
        default="",
        description="Banda alta Mercado Secundario / FMV Escenario A (no liquidación).",
    )
    recommended_acquisition_ceiling: ValuationAmount = ""
    currency: str = "EUR"
    # Alias frecuentes del LLM (también mapeados en model_validator before)
    valuation_low: ValuationAmount = ""
    valuation_high: ValuationAmount = ""
    valuation_currency: str = ""
    acquisition_ceiling: ValuationAmount = ""
    investment_verdict: str = Field(
        default="",
        description=(
            "Veredicto de Inversión: Recomendación final de 2 líneas "
            "(ej. pieza estable, oportunidad especulativa, alto riesgo)."
        ),
    )
    conservation_impact_note: str = Field(
        default="",
        description=(
            "Impacto de Conservación: Penalización o plusvalía estimada por el estado "
            "(ej. -15% por esfera restaurada)."
        ),
    )
    liquidity_speed: str = Field(
        default="Media",
        description="Liquidez: Velocidad estimada de venta (ej. Alta (1-4 semanas), Baja (meses)).",
    )
    confidence_score: int = Field(
        default=80,
        ge=0,
        le=100,
        description="Confianza de la tasación en base a los comparables encontrados.",
    )
    demand_trend: str = ""
    internal_precedents_used: list[MarketComparable] = Field(
        default_factory=list,
        description=(
            "Lista de precedentes usados. IMPORTANTE: No devuelvas strings. Debes devolver una lista de objetos "
            "JSON válidos con la estructura de MarketComparable (source, title, price_estimate, "
            "similarity_or_relevance, notes)."
        ),
    )
    external_comparables: list[MarketComparable] = Field(
        default_factory=list,
        description=(
            "Comparables externos. IMPORTANTE: No devuelvas strings; solo objetos MarketComparable válidos."
        ),
    )
    pricing_rationale: str = ""
    market_coverage_status: Literal[
        "",
        "direct_comparables",
        "close_variants_only",
        "archive_rarity_candidate",
        "fantasy_or_anomaly_risk",
        "unindexed_vintage",
    ] = Field(
        default="",
        description="Diagnóstico de cobertura de mercado cruzado con el informe forense.",
    )
    market_coverage_note: str = Field(
        default="",
        description="Explicación breve y honesta de la cobertura encontrada y su cruce con autenticidad/anomalías forenses.",
    )
    global_audit_trail: list[str] = Field(
        default_factory=list,
        description="CAJA NEGRA: Documenta aquí todas tus decisiones técnicas y de mercado.",
    )

    @staticmethod
    def _coerce_comparable_list(raw) -> list[dict]:
        if not isinstance(raw, list):
            return []
        out: list[dict] = []
        for item in raw:
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, str) and item.strip():
                text = item.strip()
                out.append(
                    {
                        "source": "CH_GALLERY",
                        "title": text[:240],
                        "price_estimate": "",
                        "similarity_or_relevance": text,
                        "notes": "",
                    }
                )
        return out

    @model_validator(mode="before")
    @classmethod
    def normalize_llm_valuation_aliases(cls, data):
        if not isinstance(data, dict):
            return data
        for key in ("internal_precedents_used", "external_comparables"):
            data[key] = cls._coerce_comparable_list(data.get(key))
        pairs = (
            ("valuation_low", "estimated_value_low"),
            ("valuation_high", "estimated_value_high"),
            ("valuation_currency", "currency"),
            ("acquisition_ceiling", "recommended_acquisition_ceiling"),
        )
        for alias, canonical in pairs:
            alias_raw = data.get(alias)
            canon_raw = data.get(canonical)
            alias_empty = alias_raw is None or alias_raw == "" or str(alias_raw).strip() == ""
            canon_empty = canon_raw is None or canon_raw == "" or str(canon_raw).strip() == ""
            if not alias_empty and canon_empty:
                data[canonical] = alias_raw
        coverage = _coerce_closed_enum(
            data.get("market_coverage_status"),
            _COVERAGE_STATUSES,
            {},
            unknown_fallback="",
        )
        data["market_coverage_status"] = coverage
        return data

    @field_validator(
        "estimated_value_low",
        "estimated_value_high",
        "recommended_acquisition_ceiling",
        "valuation_low",
        "valuation_high",
        "acquisition_ceiling",
        mode="before",
    )
    @classmethod
    def coerce_valuation_fields(cls, value: object) -> float | str:
        return coerce_llm_valuation_amount(value)

    @field_validator("confidence_score", mode="before")
    @classmethod
    def normalize_confidence_score(cls, value: object) -> int:
        if value is None or value == "":
            return 80
        num: float | None = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            num = float(value)
        elif isinstance(value, str):
            text = value.strip().replace("%", "").strip()
            if not text:
                return 80
            try:
                num = float(text.replace(",", "."))
            except ValueError:
                return 80
        else:
            return 80
        if 0.0 <= num <= 1.0:
            return max(0, min(100, int(round(num * 100))))
        return max(0, min(100, int(round(num))))

    @field_validator("global_audit_trail", mode="before")
    @classmethod
    def coerce_market_audit_trail(cls, value):
        if value is None or not isinstance(value, list):
            return []
        return [str(x).strip() for x in value if str(x).strip()]

    @field_validator("pricing_rationale", "demand_trend", mode="before")
    @classmethod
    def reject_json_blob_in_prose(cls, value):
        text = str(value or "").strip()
        if not text:
            return ""
        if text.startswith("{") or text.startswith("[") or '"user_prompt"' in text:
            return (
                "Valoración en revisión editorial: el modelo intentó devolver estructura JSON "
                "en un campo de prosa; reformule en lenguaje natural."
            )
        return text


class MarketRouteOption(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    hub_city: str = ""
    buyer_profile: str = ""
    estimated_sale_price: float = 0.0
    auction_or_broker_fee_pct: float = 0.0
    shipping_insurance_cost: float = 0.0
    import_duty_vat_pct: float = 0.0
    net_proceeds_estimate: float = 0.0
    transit_notes: str = ""


class LogisticsArbitrageReport(BaseModel):
    model_config = LLM_RESPONSE_CONFIG

    hs_code_estimate: str = ""
    hs_code_description: str = ""
    regulatory_alerts: list[str] = Field(default_factory=list)
    cites_or_restricted_materials: bool = False
    recommended_primary_hub: str = ""
    recommended_backup_hub: str = ""
    route_comparison: list[MarketRouteOption] = Field(default_factory=list)
    recommended_max_buy_price: float = 0.0
    net_margin_rationale: str = ""
    global_audit_trail: list[str] = Field(
        default_factory=list,
        description="CAJA NEGRA: Documenta aquí todas tus decisiones técnicas y de mercado.",
    )

    @field_validator("global_audit_trail", mode="before")
    @classmethod
    def coerce_logistics_audit_trail(cls, value):
        if value is None or not isinstance(value, list):
            return []
        return [str(x).strip() for x in value if str(x).strip()]