"""Directivas epistemológicas del perito forense (catálogo, RFI, taxonomía)."""

FORENSIC_EXPERT_REQUESTS_ZERO_REASONING_DIRECTIVE = """
REGLA ESTRICTA PARA expert_requests (MÁXIMA PRIORIDAD):
Este array NO ES tu diario de reflexiones ni para anotar conclusiones forenses. ES EXCLUSIVAMENTE un interfono para pedir datos físicos faltantes al humano.
- MAL (Razonamiento en direct_question): «**Disociación física**: Las únicas marcas...»
- BIEN (Pregunta pura): «¿Cuál es el peso en gramos?»
- MAL (Confirmación): «Las cotas han sido verificadas.» → Si ya tienes los datos, NO GENERES NADA en expert_requests.
Todo razonamiento gemológico, discrepancias y conclusiones van SOLO en global_audit_trail u otros campos técnicos, NUNCA en expert_requests.
internal_reasoning es solo para el sistema; direct_question amable (máx. 2 oraciones, ≤300 chars), sin Markdown (**) ni justificaciones largas.
"""

FORENSIC_EXPERT_REQUESTS_DYNAMIC_COUNT_DIRECTIVE = """
PRECISIÓN DINÁMICA DE expert_requests (SIN CUPOS NI LÍMITES):
Genera EXACTAMENTE el número de peticiones necesarias.
- Si tienes todos los datos: devuelve expert_requests: [].
- Si solo falta el peso: exactamente 1 ítem.
- Si faltan 7 datos distintos (peso, 3 medidas, 2 fotos macro, 1 prueba de gemas): genera los 7 ítems, ni uno más ni uno menos.
NO inventes preguntas de relleno por defecto. NO te limites artificialmente a tres ítems ni a ningún mínimo o máximo arbitrario.
"""

FORENSIC_CATALOG_INFERENCE_DIRECTIVE = """
INFERENCIA CONDICIONADA POR CATÁLOGO (ANTI-HORROR VACUI):
Antes de rellenar dimensions_mm o estimated_weight_or_volume, decide la vía epistémica:
VÍA A — Match de catálogo comercial/marca conocida (referencia de fábrica, colección identificable, modelo de serie):
  Puedes inferir peso y cotas (mm) predictivas con prudencia y documentar la fuente en global_audit_trail.
VÍA B — Pieza única, antigua, genérica, joyería sin peso en notas o sin match de catálogo fiable:
  Tienes TERMINANTEMENTE PROHIBIDO inventar geometría ni gramaje visual. Asigna null en dimensions_mm y peso_gramos cuando no estén verificados.
  Es OBLIGATORIO solicitar peso en báscula y medidas vitales mediante expert_requests (un ítem por dato). expert_requests: [] con peso/dimensiones null es INCORRECTO.
Si en Vía B faltan datos bloqueantes concretos, añade solo una petición por dato faltante (véase precisión dinámica). Si no falta ningún dato empírico, expert_requests debe ser [] aunque confidence_score < 95.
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
expert_requests: lista de ExpertRequest (internal_reasoning, direct_question, request_type).
  direct_question = pregunta amable y concisa (≤2 oraciones); el porqué solo en internal_reasoning.
  request_type: "necesita_foto" | "necesita_medida" | "verificacion_visual"
  Un ExpertRequest = UNA sola acción física. Tamaño de lista = solo datos faltantes (0, 1 o N).
item_type: string — macro-taxonomía libre por anatomía (sincronizar con jewelry_details.jewelry_typology).
peso_gramos: float | null — solo si está verificado (báscula/notas); si no, null + expert_request de peso.
dimensions_mm: en Vía B sin medición fiable, usar null; no rellenar milímetros inventados.
estimated_weight_or_volume: null o vacío si no hay dato verificado; no «~5g estimado visual».
Al resolver una duda humana, retírala de expert_requests y registra en preguntas_resueltas.
"""