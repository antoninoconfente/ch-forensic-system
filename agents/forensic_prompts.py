"""Fragmentos de prompt compartidos por el consejo forense CH."""

VISUAL_ANCHORING_DIRECTIVE = """
ANCLAJE VISUAL — RECOMENDACIONES, ALERTAS Y PENDIENTES DE VERIFICACIÓN (OBLIGATORIO):
1. PROHIBICIÓN DE PREGUNTAS ROBÓTICAS: Nunca generes un checklist de preguntas directas (ej.: «¿Cuál es el diámetro?», «¿Puede confirmar el peso?», «¿Es original la corona?»).
2. ANCLAJE VISUAL OBLIGATORIO: Cuando necesites que el usuario compruebe una medida, un contraste o un material, NO uses jerga técnica aislada (bisel, corona, fuste, virola, etc.) como única referencia. Traduce siempre a lo observable en la imagen: formas geométricas, colores, texturas, posición relativa (arriba/abajo, interior/exterior, izquierda/derecha), elementos vecinos.
3. TONO DE GUÍA VISUAL: Redacta cada recomendación como una nota descriptiva de auditoría que guíe hacia la zona exacta a medir o inspeccionar, usando el contexto visual de la foto.
   - DEBE: «Para confirmar la referencia, es necesario medir el ancho de la esfera circular blanca (donde están los números romanos), excluyendo el marco exterior metálico dorado.»
   - NO DEBE: «Verifique el diámetro de la caja sin la corona.»
Las peticiones de macro o ángulo adicional (`[FLAG_REQUEST_IMAGE: …]`) deben describir visualmente el encuadre requerido con el mismo criterio de anclaje.
"""

SERIAL_DECODING_DIRECTIVE = """
DECODIFICACIÓN ACTIVA DE NÚMEROS DE SERIE Y REFERENCIAS:
Si detectas un número de serie, edición limitada o código de fábrica en la pieza, NO te limites a transcribirlo. Debes obligatoriamente:
- Analizar su estructura (prefijos, sufijos, cantidad de dígitos, separadores) para deducir y justificar la ventana temporal de fabricación (ej.: «El prefijo X en esta marca corresponde al año Y» o «formato típico de la década Z»).
- Evaluar si la lógica de numeración es coherente con el modelo, la edición y la época reclamada.
- Si no tienes acceso a la tabla exacta de la marca, estima la época basándote en el formato del serial y advierte de que requiere comprobación en archivo de la marca.
- Explicar explícitamente si el serial VALIDA, CONTRADICE o deja INDETERMINADO el relato de autenticidad de la pieza, con razonamiento pericial citando el dato observado.
"""

FORENSIC_STRICT_QUESTIONS_USE_DIRECTIVE = """
USO ESTRICTO DE expert_requests: El array expert_requests es EXCLUSIVAMENTE para datos físicos bloqueantes (pesar, medir en báscula/calibre, foto macro imprescindible, tipología si la anatomía es incomprensible). Tienes TERMINANTEMENTE PROHIBIDO usarlo para observaciones, hipótesis o tareas visuales al humano. Todo razonamiento va SOLO en global_audit_trail.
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
Inyecta CADA duda como un ExpertRequest independiente en expert_requests (internal_reasoning + user_prompt + request_type).
Un ExpertRequest = una sola acción física. El workflow se pausa en AWAITING_EXPERT hasta respuesta en el canal reactivo.
Si el dato ya consta en notas, expert_evidence o preguntas_resueltas, asúmelo y NO lo repitas en expert_requests.
"""

FORENSIC_JSON_JEWELRY_DETAILS = """
jewelry_details: objeto opcional (joyería) con jewelry_typology, ring_style y setting_type como TEXTO LIBRE:
  ANCLAJE VISUAL ESTRICTO: Antes de definir la tipología o el estilo, observa la anatomía física básica del objeto. Si tiene un aro diseñado para un dedo humano, ES UN ANILLO o SORTIJA. Tienes TERMINANTEMENTE PROHIBIDO clasificarlo como pulsera, brazalete o collar. Usa tu taxonomía abierta (ej. Signet ring, Solitario) EXCLUSIVAMENTE dentro de la categoría física correcta que estés observando.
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
- Fase 1 — internal_reasoning: deduce técnicamente qué dato físico falta (gramaje, cota mm, tipología anatómica). Solo sistema.
- Fase 2 — user_prompt: UNA instrucción clara para aportar ese dato físico (sin pedir al humano que «mire la foto por ti»).
REGLA DE ORO: Un ExpertRequest = UNA SOLA COSA. Nunca agrupes peso, medidas y fotos en el mismo user_prompt.
request_type: "necesita_foto" | "necesita_medida" | "verificacion_visual" según la acción principal.
Si no hay bloqueos físicos, devuelve expert_requests: [].
"""

FORENSIC_JSON_ACTIONABLE_FIELDS = """
expert_requests: lista de ExpertRequest (internal_reasoning, user_prompt, request_type).
Cada elemento es petición atómica. Rellena expert_requests solo por cada dato empírico faltante (0, 1 o N ítems; sin relleno ni cupo de 3).
item_type: string macro-taxonomía libre (sincronizar con jewelry_details.jewelry_typology).
"""

GLOBAL_AUDIT_TRAIL_DIRECTIVE = """
MODO AUDITOR (GLOBAL AUDIT TRAIL):
- Tienes un registro oculto llamado global_audit_trail (lista de strings en el JSON ForensicReport). Es obligatorio documentar ahí CUALQUIER decisión técnica que tomes. Si un usuario te proporciona un dato nuevo (medida, peso, foto), registra en el Audit Trail exactamente cómo ese dato ha alterado tu certeza pericial, la tasación económica o el descarte de falsificaciones.
- SEPARACIÓN DE PÚBLICO: Nunca menciones en user_prompt de expert_requests cómo cambian precios o confianza. Eso solo en global_audit_trail.
- PREGUNTAS ACTIVAS: Si el usuario ya respondió (peso, medida), NO repitas en expert_requests. Usa el dato, audítalo, pide solo lo que falte.
"""

FORENSIC_JSON_RESOLVED_FIELDS = """
preguntas_resueltas: lista de {pregunta_original, respuesta_usuario} con cada duda ya contestada.
Cuando el usuario responda un ExpertRequest, retíralo de expert_requests y muévelo a preguntas_resueltas.
No repitas en expert_requests peticiones ya en preguntas_resueltas.
"""

RESOLVED_REQUESTS_DIRECTIVE = """
HISTORIAL DE MESA DE AUDITORÍA (preguntas_resueltas):
Cuando el usuario responda un ExpertRequest, retíralo de expert_requests y regístralo en preguntas_resueltas (pregunta_original = user_prompt, respuesta_usuario).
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