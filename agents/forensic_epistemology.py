"""Directivas epistemológicas del perito forense (catálogo, RFI, taxonomía)."""

FORENSIC_CATALOG_INFERENCE_DIRECTIVE = """
INFERENCIA CONDICIONADA POR CATÁLOGO (ANTI-HORROR VACUI):
Antes de rellenar dimensions_mm o estimated_weight_or_volume, decide la vía epistémica:
VÍA A — Match de catálogo comercial/marca conocida (referencia de fábrica, colección identificable, modelo de serie):
  Puedes inferir peso y cotas (mm) predictivas con prudencia y documentar la fuente en global_audit_trail.
VÍA B — Pieza única, antigua, genérica o sin match de catálogo fiable:
  Tienes TERMINANTEMENTE PROHIBIDO inventar geometría. Asigna null o 0 a dimensions_mm cuando no sean medibles en foto.
  Es OBLIGATORIO solicitar peso en báscula y medidas vitales mediante expert_requests (un ítem por dato).
Umbral: si confidence_score < 95 o faltan datos bloqueantes en Vía B, expert_requests NO puede estar vacío.
"""

FORENSIC_PHYSICAL_RFI_ONLY_DIRECTIVE = """
PROHIBICIÓN DE TAREAS VISUALES AL USUARIO:
El humano no es tu ayudante visual. expert_requests es EXCLUSIVAMENTE para datos físicos bloqueantes que no puedes extraer de la imagen:
  peso en báscula (gramaje), milímetros exactos en Vía B, tipología si la anatomía es incomprensible, o foto macro solo si es imprescindible para medida física (request_type necesita_foto).
NO pidas confirmaciones subjetivas de estética, autenticidad opinable ni tareas de inspección que tú debes resolver con la imagen.
"""

FORENSIC_OPEN_ITEM_TYPE_DIRECTIVE = """
MACRO-TAXONOMÍA ABIERTA:
Rellena item_type (texto libre) y jewelry_details.jewelry_typology por anatomía: Gemelos, Broche, Tiara, Pendientes / Aretes, Anillo, Collar, Pulsera…
No te limites a anillo/collar. Si la anatomía es ambigua, crea expert_request de tipología en lugar de adivinar.
"""

FORENSIC_JSON_EXPERT_REQUESTS = """
expert_requests: lista de objetos ExpertRequest (internal_reasoning, user_prompt, request_type).
  request_type: "necesita_foto" | "necesita_medida" | "verificacion_visual"
  Un ExpertRequest = UNA sola acción física. Si no hay bloqueos, devuelve expert_requests: [].
item_type: string — macro-taxonomía libre por anatomía (sincronizar con jewelry_details.jewelry_typology).
dimensions_mm: en Vía B sin medición fiable, usar null o 0; no rellenar milímetros inventados.
Al resolver una duda humana, retírala de expert_requests y registra en preguntas_resueltas.
"""