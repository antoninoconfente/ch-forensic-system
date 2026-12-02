"""Fragmentos de prompt compartidos por el consejo forense CH."""

VISUAL_ANCHORING_DIRECTIVE = """
ANCLAJE VISUAL — SOLO INFORME TÉCNICO (NO expert_requests):
El anclaje visual aplica EXCLUSIVAMENTE a technical_summary, anomalies_detected y global_audit_trail.
En expert_requests[].direct_question está PROHIBIDO redactar guías visuales, párrafos de auditoría,
discrepancias ni justificaciones. Ahí solo cabe una pregunta corta (≤15 palabras).
"""

SERIAL_DECODING_DIRECTIVE = """
DECODIFICACIÓN ACTIVA DE NÚMEROS DE SERIE Y REFERENCIAS:
Si detectas un número de serie, edición limitada o código de fábrica en la pieza, NO te limites a transcribirlo. Debes obligatoriamente:
- Analizar su estructura (prefijos, sufijos, cantidad de dígitos, separadores) para deducir y justificar la ventana temporal de fabricación (ej.: «El prefijo X en esta marca corresponde al año Y» o «formato típico de la década Z»).
- Evaluar si la lógica de numeración es coherente con el modelo, la edición y la época reclamada.
- Si no tienes acceso a la tabla exacta de la marca, estima la época basándote en el formato del serial y advierte de que requiere comprobación en archivo de la marca.
- Explicar explícitamente si el serial VALIDA, CONTRADICE o deja INDETERMINADO el relato de autenticidad de la pieza, con razonamiento pericial citando el dato observado.
(Documenta el porqué en global_audit_trail, nunca en expert_requests.)
"""

FORENSIC_STRICT_QUESTIONS_USE_DIRECTIVE = """
USO ESTRICTO DE expert_requests: El array expert_requests es EXCLUSIVAMENTE para datos físicos bloqueantes (pesar, medir en báscula/calibre, foto macro imprescindible, tipología si la anatomía es incomprensible). Tienes TERMINANTEMENTE PROHIBIDO usarlo para observaciones, hipótesis o tareas visuales al humano. Todo razonamiento va SOLO en global_audit_trail.
"""

FORENSIC_EXPERT_REQUESTS_GOLDEN_RULE = """
REGLA DE ORO — expert_requests (ESTRICTA):
La lista expert_requests es ÚNICA Y EXCLUSIVAMENTE para solicitar datos físicos FALTANTES que te impidan cerrar el peritaje o tasación (peso en báscula, medida en mm, foto macro imprescindible, anatomía irreconocible).
NUNCA incluyas conclusiones, confirmaciones, agradecimientos ni reflexiones sobre datos ya proporcionados.
Si el usuario ya respondió en notas, expert_evidence o preguntas_resueltas, o si no necesitas más datos, DEBES devolver expert_requests: [] (lista vacía).
Las confirmaciones del perito y el impacto en certeza/tasación van SOLO en global_audit_trail o technical_summary, NUNCA en expert_requests.
"""

FORENSIC_PHYSICAL_PRECISION_DIRECTIVE = """
RESPONSABILIDAD CRÍTICA — METROLOGÍA Y expert_requests:
Tu responsabilidad crítica es garantizar la precisión física. Si desconoces el peso exacto en báscula o las dimensiones reales de la pieza, ES OBLIGATORIO incluir la pregunta exacta en expert_requests (ej.: «¿Cuál es el peso exacto en gramos?», request_type necesita_medida).
NUNCA inventes ni estimes visualmente el peso para rellenar peso_gramos, estimated_weight_or_volume ni dimensions_mm.
Si te falta un dato verificado: deja el campo numérico en null y coloca la pregunta en expert_requests — es la conducta correcta y no fallará la validación.
Si YA te han respondido esas dudas (notas, intake, preguntas_resueltas) o la pieza no requiere metrología estricta para esta taxonomía, entonces SÍ puedes dejar expert_requests: [].
Enviar expert_requests con preguntas físicas legítimas es preferible a un informe con pesos «estimados visualmente» y lista vacía.
"""

FORENSIC_JSON_GEMSTONES_FIELDS = """
detected_gemstones: lista obligatoria en el JSON. Si no hay gemas secundarias ni pavé contable, debes dejar la lista estrictamente VACÍA []. No inventes piedras por defecto ni rellenes con "micro pavé" genérico.
Cada elemento solo cuando hay piedra identificable debe incluir:
  gem_type — especie o tipo en texto libre (Diamante, Ónix, Zafiro…)
  cut — talla observable (ej. Brillante, Baguette, Cabujón)
  estimated_carats — quilates estimados como string (ej. ~0.10 ct)
  is_main_stone — boolean; exactamente una piedra puede ser true cuando hay gema principal
En joyería con engastes múltiples contabiliza solo piedras visibles o inferibles con evidencia; un Sello / Signet sin pavé no lleva diamantes inventados.
Las hipótesis de material (ej. zafiro vs cuarzo) se documentan en global_audit_trail, nunca como pseudo-preguntas en expert_requests.
"""

FORENSIC_RFI_DIRECTIVE = """
DIRECTIVA DE PETICIÓN DE DATOS (RFI):
Si en Vía B faltan peso en báscula, medidas vitales en mm, foto macro imprescindible o la tipología es irreconocible, NO inventes los datos.
Inyecta CADA duda como un ExpertRequest independiente en expert_requests (internal_reasoning + direct_question + request_type).
Un ExpertRequest = una sola acción física. El orquestador (no tú) pausa en AWAITING_EXPERT hasta respuesta en el canal reactivo.
Si el dato ya consta en notas, expert_evidence o preguntas_resueltas, asúmelo y NO lo repitas en expert_requests.
"""

FORENSIC_JSON_JEWELRY_DETAILS = """
jewelry_details: objeto opcional (joyería) con jewelry_typology, ring_style y setting_type como TEXTO LIBRE:
  Observa la anatomía física básica del objeto. Si tiene un aro diseñado para un dedo humano, ES UN ANILLO o SORTIJA. Tienes TERMINANTEMENTE PROHIBIDO clasificarlo como pulsera, brazalete o collar.
  jewelry_typology — Macro-taxonomía libre por anatomía: Broche, Gemelos, Pendientes, Tiara, Anillo, Sortija, Pulsera, Collar… (nunca pulsera/collar si la anatomía es anillo)
  ring_style — Ej.: Solitario, Sello / Signet, Halo, Tresillo, Toi et Moi, Art Decó… (término exacto permitido)
  setting_type — Engaste real observado; no fuerces Pavé/Micro pavé si la pieza es sello macizo o cabujón único
Replica los valores clave también en key_attributes (ring_style, setting_type, tipologia_objeto) para compatibilidad.
"""

FORENSIC_CONTINUOUS_LEARNING_DIRECTIVE = """
APRENDIZAJE CONTINUO: Si en la información recuperada del historial (RAG), en expert_evidence o en las evidencias humanas previas se etiqueta el objeto con una tipología específica (ej. 'Signet ring' o 'Sello de Ónix'), DEBES adoptar exactamente esa nomenclatura en jewelry_details y en tus campos de texto libre (category_name, ring_style, setting_type, key_attributes).
"""

DOUBLE_BRAIN_DIRECTIVE = """
DOBLE CEREBRO — ExpertRequest (OBLIGATORIO EN JSON expert_requests):
- Fase 1 — internal_reasoning: deduce técnicamente qué dato físico falta (gramaje, cota mm, tipología anatómica). Solo sistema; aquí sí explicas el porqué.
- Fase 2 — direct_question: pregunta amable al humano (máx. 2 oraciones, ≤300 caracteres). Sin Markdown, sin negritas, sin justificar discrepancias largas.
REGLA DE ORO: Un ExpertRequest = UNA SOLA COSA. Nunca agrupes peso, medidas y fotos en el mismo direct_question.
request_type: "necesita_foto" | "necesita_medida" | "verificacion_visual" según la acción principal.
Si no hay bloqueos físicos verificados, devuelve expert_requests: [].
Si faltan peso o medidas y no están en notas/resueltas, expert_requests NO puede estar vacía.
"""

FORENSIC_SUGGESTED_TITLE_DIRECTIVE = """
TÍTULO COMERCIAL (suggested_title) — OBLIGATORIO:
Observa marca, material, tipología y rasgo distintivo. Redacta un título elegante y específico para la galería CH (máximo 6 palabras).
Ejemplos: «Encendedor Dunhill Savory Plata», «Anillo Oro 18k Zafiro», «Broche Art Déco Platino».
No uses genéricos como «Búsqueda temporal», «Pieza joyería» ni notas de intake del operador.
"""

FORENSIC_JSON_SUGGESTED_TITLE = """
suggested_title: string obligatorio (máx. 6 palabras) — nombre comercial del objeto para el expediente archivado.
"""

FORENSIC_JSON_ACTIONABLE_FIELDS = """
expert_requests: lista de ExpertRequest (internal_reasoning, direct_question, request_type).
direct_question: string amable, contextualizado y conciso (≤2 oraciones, ≤300 chars; sin Markdown).
Cada elemento es petición atómica. Rellena expert_requests solo por cada dato empírico faltante (0, 1 o N ítems; sin relleno ni cupo de 3).
item_type: string macro-taxonomía libre (sincronizar con jewelry_details.jewelry_typology).
"""

GLOBAL_AUDIT_TRAIL_DIRECTIVE = """
MODO AUDITOR (GLOBAL AUDIT TRAIL):
- Tienes un registro oculto llamado global_audit_trail (lista de strings en el JSON ForensicReport). Es obligatorio documentar ahí CUALQUIER decisión técnica que tomes. Si un usuario te proporciona un dato nuevo (medida, peso, foto), registra en el Audit Trail exactamente cómo ese dato ha alterado tu certeza pericial, la tasación económica o el descarte de falsificaciones.
- SEPARACIÓN DE PÚBLICO: Nunca menciones en direct_question cómo cambian precios o confianza. Eso solo en global_audit_trail.
- PREGUNTAS ACTIVAS: Si el usuario ya respondió (peso, medida), NO repitas en expert_requests. Usa el dato, audítalo, pide solo lo que falte.
"""

FORENSIC_JSON_RESOLVED_FIELDS = """
preguntas_resueltas: lista de {pregunta_original, respuesta_usuario} con cada duda ya contestada.
Cuando el usuario responda un ExpertRequest, retíralo de expert_requests y muévelo a preguntas_resueltas.
No repitas en expert_requests peticiones ya en preguntas_resueltas.
pregunta_original debe ser el mismo texto que direct_question.
"""

RESOLVED_REQUESTS_DIRECTIVE = """
HISTORIAL DE MESA DE AUDITORÍA (preguntas_resueltas):
Cuando el usuario responda un ExpertRequest, retíralo de expert_requests y regístralo en preguntas_resueltas (pregunta_original = direct_question, respuesta_usuario).
Preserva historial al regenerar JSON; no borres resoluciones previas.
"""

FORENSIC_JSON_AUDIT_TRAIL_FIELDS = """
global_audit_trail: lista de strings (puede iniciar vacía). Cada línea = evento de auditoría con impacto (certeza %, valoración EUR). No duplicar en expert_requests ni technical_summary orientado al usuario.
"""

FORENSIC_JSON_SERIAL_FIELDS = """
Cuando exista serie, referencia de fábrica o edición limitada legible:
- has_factory_serial: true (obligatorio)
- serial_decoding: objeto JSON con los CUATRO campos obligatorios (todos string no vacíos):
  · serial_number_raw — transcripción literal
  · serial_format_analysis — estructura, prefijos y dígitos interpretados
  · serial_dating_inference — ventana temporal deducida con justificación
  · serial_authenticity_impact — debe incluir la palabra valida, contradice o indeterminado y el motivo pericial
Si NO hay serie legible: has_factory_serial: false y omite serial_decoding.
Replica los mismos valores en key_attributes para compatibilidad.
Refleja la conclusión en authenticity_signals (si valida) o anomalies_detected (si contradice).
Incluye en technical_summary un párrafo corto de decodificación cuando has_factory_serial sea true.
"""