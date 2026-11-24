# P02.1 — Segmentación semántica visual basada en WordBoundary

> **Actualización P02.3 (AGR-015 resuelto).** La política de duración descrita
> en las secciones 4.5, 6 y 9 es histórica. En el modo semántico long-form
> actual rige un suelo técnico absoluto de **2,0 s**; las escenas de 2–8 s son
> válidas con causa obligatoria y se prohíbe fusionar bloques. Ver
> `docs/P02_3_final_validation.md`.

> Checkpoint de la subfase **P02.1**. Construye y prueba un segmentador
> long-form aislado que agrupa frases completas y usa los WordBoundary reales
> como fuente temporal. **No** se conecta al pipeline productivo, **no** se
> modifica `ScenePlanner`, la reconciliación de recursos, TTS, subtítulos,
> render, scheduling, publicación, shorts ni SuperServer. Eso queda para
> P02.2.

## 1. Snapshot

| Campo | Valor |
|---|---|
| Plan | `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6` |
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| Worktree | `/root/.opencode-worktrees/autotube/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial de P02.1 | `6f862fe6c4ec402835120bd76ee4acdaed7fd4af` |
| HEAD de código/tests | `1c66956bbea840b1a7811ed2863f9f3742457a55` |
| HEAD final de la subfase | commit documental que actualiza este archivo (hijo de `1c66956b`); `git rev-parse HEAD` lo muestra |
| Estado inicial | limpio (`git status --short` vacío, `git diff --check` vacío) |

No se accedió al repositorio principal, a bases de datos productivas, a
credenciales, a servicios externos ni a otros worktrees. No se ejecutaron
generaciones, TTS, proveedores, publicaciones, deploys ni reinicios.

## 2. Alcance y no-objetivos

Implementado:

- Segmentación determinista de la narración long-form en frases completas.
- Agrupación flexible con preferencia por **una o dos frases** por fragmento.
- Timelines construidos sobre los WordBoundary reales, con continuidad exacta.
- Contrato visual de P01.2 ampliado de forma **aditiva** y compatible.
- Registro estable de excepciones y de conflictos numéricos (AGR-015).
- Fallbacks explícitos cuando los WordBoundary son insuficientes.
- Tests deterministas, offline y sin proveedores.

No implementado (P02.2):

- Cableado en `orchestrator`/`MediaFetcher`/`VideoEditor`.
- Sustitución de `_compute_block_ranges` en producción.
- Cambios en `ScenePlanner`, reconciliación de assets, dedup o render.
- Activación de la feature en jobs reales, canarios o despliegues.
- Cambios de límites numéricos, flags por defecto o configuración por canal.

## 3. Archivos modificados

Commits funcionales de P02.1:

- `9846dca8` (`feat: segmentación semántica long-form basada en WordBoundary`)
  añade el segmentador, el contrato ampliado y los tests.
- `1c66956b` (`fix: detectar WordBoundary incompletos en segmentación long-form`)
  añade la comprobación simétrica texto↔WordBoundary y su test de regresión.

```text
 pipeline/longform_visual/__init__.py    |   36 ++
 pipeline/longform_visual/contract.py    |   65 ++
 pipeline/longform_visual/segmentation.py | ~1350 (nuevo)
 tests/test_p02_semantic_segmentation.py |  ~650 (nuevo)
```

El commit documental añade únicamente este informe. No hay cambios en
`frontend/`, `config/defaults.py`, `config/settings.py`, `.josuecode/ui.json`,
shorts, TTS, scheduling, upload, publicación ni SuperServer.

## 4. Algoritmo

### 4.1 Modelo de texto y frases

1. Cada bloque narrativo conserva su orden y su identidad
   (`asset_idx`/`block_idx`/índice).
2. El texto se divide en frases completas con un escáner determinista:
   - terminadores: `.` `!` `?` `…` y secuencias como `...`;
   - no terminan frase: decimales (`3.5`), miles (`1.000`), ordinales
     (`1.º`), iniciales (`J. R. R.`), abreviaturas conocidas (`Dr.`, `Sra.`,
     `p. ej.`, `EE. UU.`, `S. XIX`, `etc.`, etc.);
   - `;` y `:` **no** se consideran fin de frase (son cláusulas, no frases);
   - un bloque sin puntuación produce **una** frase, nunca una división
     inventada.
3. Cada frase guarda el rango de tokens de texto que le corresponde.

### 4.2 Normalización de WordBoundary

1. Se aceptan `start`/`end` en segundos y `start_ms`/`end_ms` en milisegundos.
2. Se conserva el orden de entrada. No se reordena para “arreglar” el audio.
3. Los solapamientos se recortan al final anterior (timeline monotónica) y se
   registran como `word_boundary_repaired`.
4. Un inicio ausente se reconstruye solo desde el final anterior; un final
   ausente se conserva como `None`. No se inventa un timestamp.
5. Los WordBoundary sin timing se conservan para el texto, pero no se usan como
   ancla temporal; las frases afectadas se marcan
   `partial_word_boundaries`.
6. Se reutiliza `narration_verify.wordboundary_report` (sin ASR ni modelo) para
   detectar **registros ausentes** en el stream: si la cobertura cae por debajo
   del umbral vigente o hay una omisión contigua, los fragmentos se marcan
   `partial_word_boundaries`. La comprobación es simétrica con la expansión de
   números, así que no produce falsos positivos por “1935” ↔ “mil novecientos…”.

### 4.3 Alineación texto ↔ bloques ↔ WordBoundary

1. Alineación ordenada de tokens normalizados (acentos/puntuación plegados) con
   `difflib.SequenceMatcher(autojunk=False)`.
2. Si más del 50 % de las palabras no alinean, se usa una partición
   determinista por **número de palabras** (nunca por caracteres) y se marca
   `block_alignment_fallback`.
3. Cada frase obtiene su primera y última palabra anclada. Las frases sin
   ancla se interpolan por número de tokens **entre anclas reales**; si no hay
   anclas, se usa el fallback global explícito.

### 4.4 Timeline

1. Las fronteras entre frases son el **inicio real** de la primera palabra de
   la frase siguiente. La pausa entre frases pertenece a la frase anterior.
2. El primer fragmento empieza en `0.0` (inicio real del audio) y el último
   termina en `audio_duration` cuando se conoce, o en el último final real de
   WordBoundary. Esto preserva silencio inicial, pausas y cola de audio.
3. Si `audio_duration` es menor que el último WordBoundary, se conserva el
   final real de la palabra y se registra el conflicto; nunca se recorta la
   narración.
4. Las frases con duración cero se fusionan con la vecina (texto conservado),
   nunca se descartan.
5. El timeline se valida antes de devolverlo: sin huecos, sin solapamientos,
   duraciones positivas, cobertura exacta `[0, narration_end]`.

### 4.5 Agrupación visual

Por bloque (nunca se cruzan bloques narrativos, para preservar la unidad
semántica y la trazabilidad):

1. Si una frase dura más que el máximo blando, queda sola (no se parte por
   caracteres).
2. Si una frase es válida, se empareja con la siguiente cuando el par cabe en
   el máximo blando; si no, queda sola.
3. Las frases cortas se acumulan hasta alcanzar el mínimo duro. Si para
   alcanzarlo hay que superar el máximo blando, se permite y se registra el
   conflicto.
4. Los grupos que siguen por debajo del mínimo duro se fusionan con el vecino.
5. Si un grupo supera el máximo blando pero existe una partición válida
   (cada parte entre mínimo y máximo), se reparte; si no existe, se conserva y
   se marca la decisión pendiente.

## 5. Contratos P01 reutilizados

Se reutiliza `VisualSceneContract` (`pipeline/longform_visual/contract.py`) y se
añaden solo campos opcionales con defaults compatibles:

| Campo nuevo | Uso |
|---|---|
| `order` | posición global del fragmento en la narración |
| `sentence_count` | número de frases completas agrupadas |
| `exception_reasons` | motivos estables de excepción (tupla) |
| `requires_policy_decision` | conflicto numérico que requiere AGR-015/P02.2 |
| `timing_source` | `word_boundary`, `repaired_word_boundary`, `word_count_partition`, `interpolated`, `proportional_fallback`, `unavailable` |
| `word_start_index` / `word_end_index` | rango inclusivo en la secuencia normalizada de WordBoundary |

Los campos P01 (`parent_block_id`, `fragment_id`, `narrative_fragment`,
`start_time`, `end_time`, `duration`, `search_context`, `media_type`,
`media_request_id`) se conservan sin cambios. `from_dict`/`to_dict` aceptan
payloads antiguos sin los campos nuevos (defaults documentados). No se crea un
modelo paralelo.

## 6. Política de segmentación y excepciones

| Código | Significado | ¿Requiere decisión? |
|---|---|---|
| `short_sentences_grouped` | 3+ frases cortas unidas para respetar el mínimo duro | No (excepción semántica permitida) |
| `above_soft_max_limit` | el fragmento supera el máximo blando | Sí |
| `below_hard_min_limit` | el fragmento no alcanza el mínimo duro | Sí |
| `missing_word_boundaries` | no hay WordBoundary utilizables; fallback explícito | No (datos) |
| `partial_word_boundaries` | algunos WordBoundary no tienen timing | No (datos) |
| `word_boundary_repaired` | solapamiento/orden reparado de forma monotónica | No (datos) |
| `block_alignment_fallback` | alineación texto↔WB insuficiente; partición por palabras | No (datos) |
| `sentence_timing_interpolated` | frontera de frase interpolada entre anclas reales | No (datos) |
| `temporal_fallback_proportional` | sin timing fiable; reparto proporcional sobre audio conocido | No (datos, explícito) |
| `zero_duration_sentence_merged` | frase colapsada fusionada con su vecina | No (datos) |

La preferencia 1–2 frases se cumple salvo excepción registrada. Una escena con
una sola frase **no** es una excepción: la preferencia admite una o dos.

## 7. Evidencia de continuidad temporal

El helper público `SegmentationResult.temporal_coverage_report()` devuelve
`gaps`, `overlaps`, `covered`, `expected` y `complete`. Todos los tests que
construyen un resultado temporal válido comprueban:

- primer `start_time == 0.0`;
- último `end_time == narration_end`;
- `right.start_time == left.end_time` para fragmentos consecutivos;
- `gaps == []`, `overlaps == []`, `complete is True`;
- duración positiva en todos los fragmentos;
- cobertura igual a `narration_end - narration_start`.

## 8. Relación con WordBoundary

- `word_start_index`/`word_end_index` son posiciones **inclusivas** en la
  secuencia normalizada de WordBoundary aceptados.
- Las fronteras usan el inicio real de la palabra; nunca se inventan
  milisegundos ni se divide por longitud de caracteres si hay anclas.
- `timing_source` indica la calidad de la relación temporal.
- Los índices permiten a P02.2 auditar qué palabras originaron cada fragmento.

## 9. Límites numéricos y conflictos AGR-015

P02.1 **no** modifica ningún límite. Se leen los valores vigentes mediante
`ScenePlanner.limits()` (`IMAGE_SCENE_DURATION_MIN/MAX`,
`VIDEO_SCENE_DURATION_MIN/MAX` y fallbacks legacy). Casos reproducibles:

### Caso A — frase larga sin puntuación interna

- Config: `IMAGE_SCENE_DURATION_MIN=5`, `IMAGE_SCENE_DURATION_MAX=7`.
- Entrada: una única frase de ~10 s con WordBoundary reales.
- Resultado: 1 fragmento de 10 s, `above_soft_max_limit`,
  `requires_policy_decision=True`.
- Decisión AGR-015: aceptar la excepción blanda o autorizar una segmentación
  por cláusulas (nueva política semántica). P02.1 no decide.

### Caso B — cuatro frases cortas en un bloque

- Config: mínimo 5 s, máximo blando 7 s.
- Entrada: cuatro frases de ~2 s en un mismo bloque.
- Resultado: un fragmento de ~8 s con 4 frases,
  `short_sentences_grouped` + `above_soft_max_limit`,
  `requires_policy_decision=True`.
- Decisión AGR-015: permitir 8 s, partir por una frontera no-oracional o
  redefinir límites. P02.1 conserva el mínimo duro y no altera el máximo.

### Caso C — bloque con una frase muy corta sin vecino

- Config: mínimo 5 s.
- Entrada: una frase de 0.4 s que ocupa todo su bloque.
- Resultado: `below_hard_min_limit`, `requires_policy_decision=True`.
- Decisión AGR-015/P02.2: permitir escena sub-mínimo, tomar tiempo del bloque
  vecino (rompe la trazabilidad por bloque) o descartar/replanificar.

Estos conflictos se registran; no se resuelven modificando límites en
silencio.

## 10. Tests ejecutados y resultados reales

| Comando | Resultado |
|---|---|
| `python3 -m pytest -q tests/test_p02_semantic_segmentation.py` | **22 passed** |
| `python3 -m pytest -q tests/test_longform_visual_optin.py tests/test_scene_timing.py tests/test_scene_ranges.py` | **47 passed** |
| `python3 -m pytest -q tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py tests/test_media_budget_degrade.py tests/test_config_bridge_canonical.py tests/test_scene_ranges.py tests/test_scene_timing.py` | **91 passed** |
| `python3 -m pytest -q tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py` | **91 passed, 1 skipped** |
| `python3 scripts/check_operational_hardcodes.py` | **0 finding(s)** (exit 0) |
| `python3 -m compileall -q pipeline/longform_visual` | OK |
| `git diff --check` | limpio |

### Cobertura de casos obligatorios

| # | Caso | Test |
|---|---|---|
| 1 | Una frase corta | `test_single_short_sentence_is_one_fragment_with_limit_exception` |
| 2 | Dos frases completas | `test_two_complete_sentences_are_grouped` |
| 3 | Tres o más frases cortas | `test_three_short_sentences_are_grouped_with_explicit_reason` |
| 4 | Una frase larga | `test_long_sentence_is_not_split_without_a_real_boundary` |
| 5 | Narración sin puntuación | `test_narration_without_punctuation_is_one_valid_sentence` |
| 6 | Puntuación ambigua y abreviaturas | `test_sentence_splitter_protects_abbreviations_initials_and_numbers` |
| 7 | Duraciones muy diferentes | `test_very_different_sentence_durations_use_real_word_times` |
| 8 | WordBoundary no uniformes | `test_non_uniform_word_boundaries_are_respected_exactly` |
| 9 | WordBoundary incompletos/inconsistentes | `test_incomplete_and_inconsistent_word_boundaries_are_repaired_and_flagged` |
| 9b | Registro de WordBoundary ausente | `test_missing_wordboundary_record_is_detected_as_incomplete` |
| 10 | Cobertura sin huecos/solapamientos | `test_temporal_coverage_is_contiguous_across_blocks` + helper en todos los tests |
| 11 | Integridad y orden del texto | `test_narration_text_is_preserved_without_loss_or_duplication` |
| 12 | IDs deterministas y únicos | `test_fragment_ids_are_deterministic_unique_and_ordered` |
| 13 | Registro de excepciones | `test_exception_registry_distinguishes_soft_and_hard_limit_conflicts` |
| 14 | Compatibilidad con contrato P01.2 | `test_fragments_are_valid_p01_contracts_and_roundtrip` |
| 15 | Ruta legacy con flags desactivados | `test_disabled_snapshot_never_runs_the_segmenter`, `test_legacy_video_editor_path_is_unchanged_and_does_not_import_p02` |
| 16 | Shorts sin cambios | `test_shorts_pipeline_does_not_adopt_semantic_segmentation` |
| extra | Fallback sin WordBoundary | `test_missing_word_boundaries_use_explicit_proportional_fallback` |
| extra | Cola real de audio preservada | `test_real_audio_tail_is_preserved_without_truncating_narration` |
| extra | Entradas inmutables / sin TTS | `test_segmenter_does_not_mutate_its_inputs_or_touch_tts_audio` |
| extra | Opt-in solo con snapshot enabled | `test_enabled_snapshot_is_the_only_opt_in_entry_point` |

La suite completa `tests/ -q` sigue **NOT_RUN** por el mismo motivo que en P01.3:
incluye tests de workers distribuidos, publicación y egress con posibles
efectos externos. No se declara PASS de lo no ejecutado.

## 11. Compatibilidad legacy

- `pipeline.video_editor` no importa `longform_visual` ni `segment_narration`
  (aserción de código fuente en el test).
- `VideoEditor._compute_block_ranges` conserva su salida determinista; el test
  compara texto, tiempos, `media_request_id` y `is_subscene`.
- `segment_narration_for_snapshot(None/disabled, ...)` devuelve `None` sin
  invocar el segmentador (test con monkeypatch que falla si se llama).
- Sin snapshot enabled no se construyen fragmentos ni se escribe nada.
- `config/defaults.py` y `config/settings.py` no se han tocado.
- Los 26 tests de P01.2 y los tests de escenas/tiempos siguen verdes.

## 12. Shorts sin cambios

- `pipeline/shorts_media.py`, `pipeline/shorts_renderer.py`,
  `pipeline/shorts_native.py`, `api/services/shorts_worker.py` y
  `api/services/shorts_scheduler.py` no contienen `longform_visual` ni
  `segment_narration`.
- `ShortsRenderer.render` y `render_with_moviepy` no aceptan
  `visual_snapshot`, `semantic_fragments` ni `segments`.
- `shorts_native.py` sigue usando el `_compute_block_ranges` legacy.
- Los tests de shorts (Ken Burns, renderer, publicación atómica, `test_shorts`)
  pasan sin regresiones.

## 13. Riesgos y limitaciones

1. **No cableado:** P02.1 no cambia el comportamiento de producción; la
   validación es de librería, no de un job real.
2. **Bloques cortos aislados:** no se permite tomar tiempo del bloque vecino;
   un bloque con una sola frase corta puede quedar por debajo del mínimo duro y
   se marca para P02.2/AGR-015.
3. **Silencio final:** como se preserva el final real del audio, un silencio
   largo puede alargar el último fragmento y disparar `above_soft_max_limit`.
   Es intencional (no recortar narración) y P02.2 debe decidir la política de
   cola/mux.
4. **Puntuación ambigua:** `etc.` y palabras de una letra seguido de punto
   protegen la abreviatura; puede infra-dividir. Es determinista y está
   documentado; no se inventa una frontera.
5. **Formatos de timing:** se aceptan `start/end` y `start_ms/end_ms`. Los
   formatos crudos de proveedor (`offset`/`duration`) no se interpretan aquí;
   el puente TTS ya los normaliza.
6. **Fallback de alineación:** si el texto y los WordBoundary difieren mucho,
   la partición por número de palabras es explícita (`block_alignment_fallback`)
   pero no equivale a una alineación semántica perfecta.
7. **Sin tests con guiones reales:** los tests usan narraciones sintéticas
   deterministas; la validación con canales reales corresponde a P02.2.

## 14. Trabajo pendiente exclusivamente para P02.2

1. Resolver el snapshot P01.2 al inicio del job long-form y, solo si está
   `enabled`, usar `segment_narration` antes de fijar `scene_ranges`.
2. Conectar los fragmentos al `MediaFetcher` manteniendo 1:1 entre fragmento,
   asset y `media_request_id`, y conservar `parent_block_id`/`search_context`.
3. Decidir la política de `ScenePlanner`/`_compute_block_ranges` para long-form
   y la reconciliación de recursos; no reutilizar el camino de shorts.
4. Resolver los conflictos AGR-015 documentados (frase larga, grupo corto
   sobre-máximo, bloque sub-mínimo, silencio final).
5. Añadir validación runtime/feature-flag con job real, canario, métricas y
   rollback; probar reanudación con snapshot persistido.
6. Verificar que `_PHASE_ORDER`, TTS, subtítulos, render, upload, scheduling y
   shorts permanecen intactos.

## 15. Criterios de aceptación

| Criterio | Estado | Evidencia |
|---|---|---|
| **AC-P02-01** Preferencia flexible 1–2 frases implementada y probada | **PASS** | §4.5, §6; tests 1–4, 7, 13 |
| **AC-P02-02** Excepciones justificadas, identificables y reproducibles | **PASS** | §6, §9; `exception_reasons` + `requires_policy_decision`; tests 9, 13 |
| **AC-P02-03** Continuidad temporal e integridad del timeline verificadas | **PASS** | §7; `temporal_coverage_report`; tests 8, 10, 11, extra audio tail |
| **AC-P02-04** Narración íntegra, sin pérdida ni duplicación; TTS intacto | **PASS** | §4.2–§4.4, §11; test de integridad textual, inmutabilidad y ausencia de imports TTS/ffmpeg |

No se declara P02 completada ni se inicia P02.2.

```text
P02_1_READY = YES
```
