# Calidad de vídeo y packaging — narración, escenas, thumbnails y títulos (dic 2026)

Estado: **en implementación** (rama `work/20261202093850-calidad-narracion-escenas-packaging`).
Cierra el plan josueCode `e576b0f8` ("Mejora segura de escenas y búsqueda visual en long-form").
Diagnóstico completo: mesas de expertos del 2026-12-02 (resumen abajo).

## Decisiones del usuario (2026-12-02)

1. **Escenas:** activar el pipeline visual nuevo en **todos los canales** (canal2-5) tras tests +
   prueba local; kill-switch por canal (`MEDIA_STRATEGY.longform_visual_optin=false`). Plan
   e576b0f8 → COMPLETED.
2. **Clickbait:** "curiosidad con evidencia". Se permiten NADIE, SECRETO, OCULTO, REAL, PROHIBIDO,
   EXPEDIENTE, ARCHIVO y sufijos (REAL)/(CASO REAL)/(DOCUMENTAL) **solo si el guion lo respalda**.
   Siguen vetados: maldito, increíble, imposible, impactante, shock, exclusivo, inédito,
   cura/curado, milagro, "que nadie te contó", "te dejará sin palabras", violencia/menores.
3. **Voz:** se mantienen las voces de cada canal; se mejora prosodia y guion.

## Diagnóstico (causas medidas)

| Síntoma | Causa raíz |
|---|---|
| Narración repetitiva y sin gancho | Playbook de retención entero en cada lote sin posición → "En los próximos minutos vas a descubrir" ~10×/guion, "Recapitulemos", anclas copiadas literal; capítulos `completed_blocks//3` re-narran el desenlace; reglas que aplanan (hecho por bloque, "se especula", sin preguntas). |
| Voz plana y lenta | Lote de etiquetado (5 bloques, devuelve texto completo, `max_tokens=2048`) se trunca y se descarta entero → tono vacío en 38 % de bloques; perfil de tono sustituye la velocidad del canal; 8/11 tonos ralentizan; pitch ±1-4 Hz. |
| Escenas sin relación | Mismo fallo de etiquetado → `search_query_en = título del vídeo` en 40-95 % de escenas; subescenas heredan la query del bloque; tope de vídeos por RAM (descarga carga el clip entero en memoria); IA antes que stock; ranking ciego en Pixabay. |
| Thumbnails oscuros | Prompts "moody/desaturated/dramatic shadows" + post-proceso que solo resta luz (viñeta 0.35-0.45, gradiente negro 50-65 %, saturación 0.75-0.85) + QC permisiva. Mediana luma 63/255. |
| Texto de miniatura sin tirón | L1 forzado a palabra del título; vetos de NADIE/SECRETO/REAL; L2 "EL CASO REAL" automático. |
| Títulos planos / cortados | Prompt "creíble, sin clickbait"; penalizaciones a mayúsculas y sufijos que dieron el mejor CTR; ~8 escritores de `titulo_final` sin validación final → títulos que acaban en "…tras tus". |

## Bloque N — Narración

- **N1 Etiquetado robusto** (`pipeline/script_generator.py`): lotes de 3, NO devolver `texto`,
  emparejar por `idx`, aceptar parciales y reintentar solo los que faltan (por bloque),
  `max_tokens` suficiente; fallback determinista por bloque (tipo por posición, tono heurístico,
  query desde sustantivos del bloque + ancla de época/tema). **Nunca** `search_query_en = título`.
  `segmentos` siguen exigiendo cobertura 100 % (invariante de integridad).
- **N2 Reglas posicionales** (`prompts/base_prompts.py`): playbook completo solo en el primer lote;
  resto recibe solo la regla de su tramo (0-30 s, 30 s-2 min, núcleo, ~70 % giro, final) + "NO es
  el inicio: prohibido reabrir el gancho o anunciar lo que viene"; mensaje de usuario con tramo y
  minuto aproximado. Anclas descritas por tipo, nunca frases literales a copiar.
- **N3 Capítulos por presupuesto de palabras** y cierre explícito (no re-narrar el desenlace).
- **N4 Story spine** en el esquema: pregunta central, 3 bucles abiertos (capítulo de apertura y
  cierre), giro, revelación final, personajes con edad/fechas fijas; cada lote recibe qué bucles
  abre/cierra y la ficha de hechos fijos + "ya contado".
- **N5 Lint de estilo** (`pipeline/narration_style_lint.py`): lista negra de muletillas
  (máx. 1/guion; "se especula" 0) + 4-gramas repetidos ≥3 → reescritura local del bloque
  conservando hechos (máx. N llamadas, fail-open).
- **N6 Relajar reglas que aplanan:** hecho concreto en ≥2 de cada 3 bloques; recreación marcada una
  vez; 1 pregunta por microgancho; longitud de bloque/frase variable.
- **N7 Prosodia** (`config/voice_resolver.py`, `config/defaults.py` PROSODY_PROFILES, motores TTS):
  `rate = base_canal + delta_tono` acotado [-20 %, +15 %]; perfiles recentrados (media ≈0, pitch
  hasta ±10 Hz); `pause_before_ms` (revelación 700-900 ms) como silencio; pausa entre bloques
  variable por tono.
- **N8 Métricas** `scripts/audit_script_quality.py`: muletillas/1000 palabras, 4-gramas repetidos,
  CV longitud de frase, % frases ≤8 palabras, % bloques con tono, % query==título.

## Bloque E — Escenas (cierra P04.2-P05 del plan e576b0f8)

- **E1** = N1 (arreglo de la causa dominante, activo por defecto).
- **E2** `fragment_queries._fallback_query`: vetar título y queries en español.
- **E3 Descarga en streaming** de vídeo (`iter_content` → `.part` → rename, límite de bytes) y
  recorte a la duración de escena en long-form; tope de vídeos por presupuesto de MB con el
  gobernador de RAM como freno de emergencia.
- **E4 Lore visual común**: era, geografía, protagonistas con descriptor visual en inglés,
  paleta/atmósfera, motivos, prohibidos; query por subescena = núcleo (sujeto+acción de la frase,
  nombres → descriptor visual) + contexto vecino si es ambiguo + ancla del lore si falta;
  filtro de genéricos (>50 % palabras de lore/genéricas → rechazar); motivos como rescate.
- **E5 (P04.2)** imagen de stock con paneo/Ken Burns antes que IA en long-form.
- **E6 (P04.3)** generación gratuita (local_sd en flota, verificada) → Pollo → placeholder.
- **E7 Ranking léxico** (tags de Pixabay, penalización de genéricos, diversidad de autor);
  CLIP solo en sombra.
- **E8 Duraciones long-form** 3-6 s objetivo, máx. flexible 7 s, mínimo 2 s, solo vía
  `MEDIA_STRATEGY.longform_visual` (shorts intactos).
- **E9 (P04.4)** tests de cada salto de la cadena + regresión shorts.
- **E10 (P05)** activación `longform_visual_optin=true` + `P04_VIDEO_JOINT_EVAL` en canal2-5.

## Bloque P — Packaging

- **P1 `pipeline/title_guard.py`**: choke point de título completo (sin conector colgante, `¿`/`(`
  balanceados, 30-65 chars, nunca recorte por caracteres) en `update_video(titulo_final=…)` y en
  la subida/actualización de título; si falla, título previo válido o regenerar.
- **P2 Estilos brillantes**: prompts sin moody/dark/desaturated; sufijo común
  "bright, vivid, high key, saturated, strong rim light, high contrast subject vs background";
  estilo `vivid_reveal` como fallback; crear `ancient_mystery`; paletas por canal (canal2 azul
  eléctrico/magenta, canal3 dorado/turquesa, canal4 blanco/azul hielo/naranja, canal5
  blanco/cian/rojo alerta).
- **P3 Post-proceso**: auto-levels, curva S suave, levantar sombras, saturación ≥1.10 (≤1.35),
  viñeta ≤0.15, gradiente solo detrás del texto, sin franja superior.
- **P4 QC**: luma objetivo 100-125; <85 → re-proceso más brillante (2 intentos); `dark_ratio(luma<50)>0.35` = too_dark.
- **P5 Tipografía**: Anton (OFL) en `assets/fonts/`, texto blanco/amarillo con trazo negro ~10 %,
  palabra clave en color de acento.
- **P6 Texto de miniatura**: 2-4 palabras (≤22 chars) que complementan el título (consecuencia,
  cifra, negación, ocultación, pregunta); ≤1 palabra de contenido compartida con el título;
  `evidencia` literal del guion obligatoria; sin "EL CASO REAL" automático.
- **P7 Títulos**: 8 candidatos, 40-60 chars (máx. 65), 70 % hecho concreto + 30 % incógnita,
  1-2 MAYÚSCULAS, sufijos (REAL)/(CASO REAL)/(DOCUMENTAL) sin penalización si es caso real;
  puntuación conjunta título + texto de miniatura (complementariedad).
- **P8 Tokens**: separar vetos duros de power words permitidas; `content_safety` clickbait solo
  sobre vetos duros.

## Invariantes que NO cambian

Integridad de narración (ASR gate, segmentos 100 %, sin recortes), content safety de temas,
dedup de escenas, límites de concurrencia y RAM, planificación/publicación/anti-strike, shorts
(segmentación y queries), egress.

## Nota de activación (2026-12-02)

- Activo en producción vía config de canal (llega a la DB al arrancar porque
  `sync_config_to_db` fusiona `MEDIA_STRATEGY` en profundidad con Python como
  ganador de las claves que define): `longform_visual_optin`,
  `longform_visual_stock_before_ai` y `LONGFORM_{IMAGE,VIDEO}_SCENE_DURATION_*`.
- **P04.1 (evaluación conjunta de vídeo) queda OFF**: su activación exige
  `P04_VIDEO_JOINT_EVAL=1` en el entorno más un job id, por diseño fail-closed.
  Activarlo requiere una validación real antes (latencia/cuota entre proveedores).
- Kill-switch de todo el bloque visual por canal: `longform_visual_optin=false`
  + reinicio de la API.
