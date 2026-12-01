# P02.2 — Integración de duración, ScenePlanner y fallbacks visuales

> **Actualización P02.3 (AGR-015 resuelto).** El tratamiento de las escenas
> semánticas por debajo del mínimo legacy cambió: rige un suelo técnico de
> **2,0 s**, las escenas de 2–8 s se autorizan con causa explícita y no se
> fusionan bloques ni se delega en la reconciliación legacy. Ver
> `docs/P02_3_final_validation.md`.

> Checkpoint de la subfase **P02.2**. Conecta el segmentador semántico de P02.1
> con la planificación visual long-form, la correspondencia
> fragmento→escena→recurso, el fallback vídeo→imagen y los overlays. Todo el
> camino nuevo queda detrás del snapshot P01.2; con el flag apagado (default)
> la ruta legacy es la única que se ejecuta.

## 1. Snapshot

| Campo | Valor |
|---|---|
| Plan | `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6` |
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| Worktree | `/root/.opencode-worktrees/autotube/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial de P02.2 | `ed02b026a77d14cf47dd1fc43fff3e327ee3c5f9` |
| HEAD de código/tests | `195bf8478eb33764b550e57a63dd3c107b385e54` |
| HEAD final de la subfase | commit documental que añade este archivo (hijo de `195bf847`); `git rev-parse HEAD` lo muestra |
| Estado inicial | limpio (`git status --short` vacío, `git diff --check` vacío) |

No se accedió al repositorio principal, a otros worktrees, a bases productivas,
a secretos ni a servicios externos. No se ejecutaron generaciones reales, TTS,
publicaciones, deploys, merges, pushes ni reinicios.

## 2. Archivos modificados

Commit `195bf847` (`feat: integrar segmentación semántica en escenas y recursos long-form`):

```text
 orchestrator.py                            |  71 ++++--
 pipeline/longform_visual/__init__.py       |  16 ++
 pipeline/longform_visual/integration.py    | ~440 (nuevo)
 pipeline/media_fetcher.py                  |  52 ++-
 pipeline/video_editor.py                   |  33 ++-
 tests/test_p02_scene_integration.py        | ~600 (nuevo)
```

El commit documental añade únicamente este informe. Sin cambios en frontend,
TTS, subtítulos, guiones, scheduling, publicación, upload, workers, shorts ni
SuperServer. `.josuecode/ui.json` no aplica: no se ha creado ni modificado
ninguna interfaz web.

## 3. Punto de integración efectivo

`orchestrator.phase_media` delega ahora en
`PipelineOrchestrator._compute_scene_ranges_for_media`:

```text
full_pipeline_worker
  ├─ resolve_job_visual_snapshot(checkpoint)          (P01.2, ya existente)
  └─ PipelineOrchestrator(visual_snapshot=...)
       └─ phase_media()
            └─ _compute_scene_ranges_for_media()
                 ├─ snapshot enabled
                 │    └─ longform_visual.integration.try_build_semantic_scene_ranges()
                 │         ├─ segment_narration_for_snapshot()   (P02.1)
                 │         └─ build_semantic_scene_ranges()
                 └─ snapshot ausente/desactivado/error
                      └─ VideoEditor._compute_block_ranges()     (legacy intacto)
```

El snapshot lo resuelve el worker y viaja inmutable al orquestador. La ruta
semántica no vuelve a consultar el flag global ni el `config_json` para
reinterpretar una decisión ya tomada; solo el wrapper de límites visuales lee
los `visual_fields` persistidos.

## 4. Matriz de etapas

| Etapa | Entrada | Salida | Identificadores | Compartido con shorts |
|---|---|---|---|---|
| 1. Narración | `script["bloques"]` | bloques ordenados | `asset_idx`/`block_idx` | Sí (misma estructura de guion) |
| 2. WordBoundary | `audio_data["timestamps"]` | timestamps sin modificar | índice de palabra | Sí (TTS común) |
| 3. Segmentador | bloques + WordBoundary + snapshot | `SegmentationResult` | `fragment_id`, `parent_block_id` | No: solo long-form |
| 4. ScenePlanner | fragmentos + límites del snapshot | `phase_id`, `target_dur`, flags hard/soft | `fragment_id` | No: config por canal |
| 5. Recurso visual | `scene_ranges` | un asset por escena | `media_request_id`, `fragment_id` | No: `MediaFetcher` long-form |
| 6. Fallback | asset vídeo fallido | imagen o placeholder en la misma escena | mismos IDs | No: `_reconcile` long-form |
| 7. Escena final | `scene_ranges` + `media_assets` | segmento de render | índice 1:1 escena/asset | No: `VideoEditor` long-form |
| 8. Overlay | `onscreen_text` del bloque padre | un clip por bloque padre | `overlay_start`/`overlay_end` | No: shorts no usan este overlay |

## 5. Contratos reutilizados

- `VisualSnapshot` / `resolve_job_visual_snapshot` (P01.2): autoridad del
  opt-in y de los límites visuales persistidos.
- `VisualSceneContract` (P01.2 + ampliación P02.1): se conserva **entero**,
  incluidos `sentence_count`, `exception_reasons`, `requires_policy_decision`,
  `timing_source` y los índices de WordBoundary.
- `SegmentationResult` y `SentenceSpan` (P02.1): fuente de fragmentos, texto y
  cobertura temporal.
- Contrato de `scene_range` existente: `start`, `end`, `duration`, `tipo`,
  `phase_id`, `texto`, `fragment_text`, `query_context`, `search_query_en`,
  `media_tipo`, `asset_idx`, `media_request_id`, `word_timestamps`,
  `target_dur`, `soft_exception`.

Campos P02.2 añadidos al `scene_range` (aditivos, JSON-safe):

| Campo | Uso |
|---|---|
| `fragment_id` | identidad estable del fragmento narrativo |
| `parent_block_id` | bloque original |
| `fragment_index` | orden dentro del bloque |
| `fragment_sentence_count` | frases completas del fragmento |
| `semantic_fragment` | marcador que activa el comportamiento P02.2 |
| `semantic_order` | orden global en la narración |
| `semantic_exception_reasons` | motivos P02.1 |
| `requires_policy_decision` | conflicto numérico abierto (AGR-015) |
| `timing_source` | calidad de la relación con WordBoundary |
| `word_start_index` / `word_end_index` | rastro inclusivo en el stream |
| `hard_min_exception` | la escena queda por debajo del mínimo duro |
| `overlay_start` / `overlay_end` | intervalo original del overlay padre |

No se duplica el modelo: los fragmentos siguen siendo
`VisualSceneContract`; los `scene_range` son la representación existente que
consumen `MediaFetcher` y `VideoEditor`.

## 6. Flujo narración → fragmento → escena → recurso

1. `segment_narration_for_snapshot` solo se invoca si el snapshot está
   `enabled`. Un snapshot ausente, desactivado, sin `visual_fields` o un error
   del segmentador cae por completo a `_compute_block_ranges`.
2. `build_semantic_scene_ranges` convierte **cada fragmento en exactamente una
   escena**. No divide ni fusiona fragmentos: la identidad narrativa y la
   cobertura temporal se preservan.
3. `MediaFetcher.fetch_for_script` recibe las escenas y devuelve un asset por
   índice. `media_request_id` es único y ordenado.
4. `_reconcile_actual_image_fallbacks` **no expande** escenas semánticas. Si un
   vídeo acaba siendo imagen, la escena conserva intervalo, IDs, texto,
   contexto y posición; solo cambia el asset asociado.
5. `VideoEditor.build_video(scene_ranges=...)` usa la correspondencia 1:1
   índice escena/asset ya existente. No recalcula rangos.

Invariantes comprobadas:

- intervalo conocido y positivo en cada escena;
- vínculo inequívoco con `fragment_id`;
- un asset lógico por escena (aunque sea placeholder);
- sin escenas huérfanas ni intervalos perdidos;
- sin solapamientos ni duplicaciones temporales;
- `fragment_id` y `media_request_id` únicos;
- orden narrativo determinista.

## 7. Política de duraciones

- **No se modifica ningún límite**: ni mínimos, ni máximos, ni umbrales de
  vídeo, ni defaults legacy.
- `ScenePlanner.limits()` se lee a través de un wrapper que da prioridad a los
  `visual_fields` del snapshot. Cambiar el config global después no altera un
  job cuyo snapshot ya está persistido.
- Un fragmento por encima del máximo blando se conserva como una sola escena:
  `soft_exception=True`, `semantic_exception_reasons` contiene
  `above_soft_max_limit` y `requires_policy_decision=True`.
- Un fragmento por debajo del mínimo duro se conserva con
  `hard_min_exception=True` y `requires_policy_decision=True`; no se emite una
  escena con intervalo inválido.
- Los grupos de 3+ frases cortas conservan
  `short_sentences_grouped` y las frases originales.
- No se reinterpreta un límite duro como blando: el mínimo sigue siendo duro;
  la escena queda marcada para AGR-015/P02.3, no “arreglada” cambiando el
  número.

## 8. Reconciliación vídeo → imagen

Antes de P02.2, `_reconcile_actual_image_fallbacks` podía partir una escena
larga que recibía imagen en varias subescenas. En P02.2, para escenas
marcadas `semantic_fragment=True`:

- no se crea una segunda escena para el mismo fragmento;
- no se cambia `fragment_id`, `media_request_id`, `parent_block_id`,
  `fragment_index`, texto ni `search_query_en`;
- no se altera el intervalo;
- la imagen se asigna a la escena existente;
- si el asset es placeholder, la escena y su posición se conservan;
- siguen activos los gates de seguridad legacy (dedup, límite de placeholders
  consecutivos, ratio de placeholders, unicidad de imágenes y circuit breakers).

Para escenas legacy (`semantic_fragment` ausente) el comportamiento anterior
se mantiene sin cambios.

## 9. Política de overlays

`onscreen_text` es un dato del **bloque padre**. Cuando un bloque produce
varias escenas semánticas:

1. Solo la primera escena hija conserva `onscreen_text`.
2. Esa escena lleva `overlay_start`/`overlay_end` con el intervalo completo del
   bloque padre.
3. Las demás hijas llevan `onscreen_text=""`.
4. `VideoEditor._onscreen_overlay_span()` usa el intervalo del overlay cuando
   existe y, si no, el `start`/`duration` de la escena.
5. `_build_onscreen_text_overlays` produce **un único clip** por bloque padre,
   con su duración original; no se multiplica el texto ni se generan captions.

La ruta legacy no tiene `overlay_start`/`overlay_end` y conserva exactamente el
comportamiento anterior. El generador de subtítulos no se ha tocado.

## 10. Persistencia y reanudación

- El snapshot P01.2 se sigue guardando en `videos.checkpoint_data` mediante
  `_save_checkpoint(video_id, "visual_snapshot", ...)`, sin migraciones.
- El checkpoint de media guarda `scene_ranges`, que ahora incluye los campos
  P02.2 (todos JSON-safe: floats, strings, bools, listas y dicts).
- Un job legacy sin snapshot no crea escenas semánticas al reanudarse.
- Un job habilitado restaura el snapshot y conserva la misma política visual.
- `build_semantic_scene_ranges` es determinista e idempotente: mismas entradas
  y snapshot ⇒ mismos IDs, orden y duraciones; no se duplican escenas ni
  `media_request_id`.
- No se añaden escrituras nuevas ni se sobrescriben checkpoints en cada fase.
- La reanudación que salta la fase de media reutiliza los `scene_ranges`
  persistidos, sin re-planificar ni alterar el trabajo ya hecho.

## 11. Excepciones y decisiones pendientes (AGR-015)

P02.2 **no inventa** una decisión de producto. Los conflictos detectados en
P02.1 siguen registrados y se propagan a la escena:

| Caso | Resultado P02.2 | Decisión pendiente |
|---|---|---|
| Frase única ~10 s vs máximo blando 7 s | una escena, `above_soft_max_limit`, `soft_exception=True` | aceptar soft exception o autorizar corte por cláusulas |
| Cuatro frases cortas ~8 s | una escena con 4 frases, `short_sentences_grouped` + `above_soft_max_limit` | aceptar 8 s, corte no-oracional o revisar límites |
| Frase ~0,4 s vs mínimo 5 s | una escena, `below_hard_min_limit`, `hard_min_exception=True` | permitir sub-mínimo, tomar tiempo del bloque vecino o replanificar |

No hay una incompatibilidad material que impida integrar de forma segura: la
opción conservadora (preservar el fragmento y marcarlo) mantiene intervalos
válidos y no cambia límites. El efecto sobre AC-P02-09 es nulo; el conflicto
de producto queda explícitamente abierto para P02.3/AGR-015.

## 12. Matriz de tests y resultados reales

### Evidencia ejecutada

| Comando | Resultado |
|---|---|
| `pytest -q tests/test_p02_scene_integration.py` | **29 passed** |
| `pytest -q tests/test_p02_scene_integration.py tests/test_p02_semantic_segmentation.py tests/test_longform_visual_optin.py tests/test_scene_timing.py tests/test_scene_ranges.py` | **98 passed** |
| `pytest -q tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py tests/test_media_budget_degrade.py tests/test_config_bridge_canonical.py` | **70 passed** |
| `pytest -q tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py` | **91 passed, 1 skipped** |
| `pytest -q tests/test_checkpoint_resume.py tests/test_full_pipeline_worker_regressions.py tests/test_full_pipeline_worker_upload_only.py tests/test_timing_persistence.py tests/test_collect_timing.py` | **29 passed** |
| `python3 scripts/check_operational_hardcodes.py` | **0 findings** |
| `python3 -m compileall -q pipeline/longform_visual orchestrator.py pipeline/media_fetcher.py pipeline/video_editor.py` | OK |
| `git diff --check` | limpio |

Nota de regresión no relacionada: al ejecutar también
`tests/test_orchestrator.py`, el test preexistente
`TestPhaseGenerateScript::test_accepts_script_above_threshold` falla por el
`NICHE_GUARD_STRICT=True` de `config/canal2_config.py` (la fuente sintética
“source” se considera fuera de nicho y se difiere). No se ha tocado ese flujo en
P02.2 y no se declara PASS para ese test. El resto del bundle de
orquestador/worker/reanudación pasa (29 passed).

### Cobertura P02.2

| Grupo | Tests |
|---|---|
| Integración / opt-in | flag OFF, flag ON, snapshot ausente/inválido, snapshot persistido, contratos, cobertura, WordBoundary, audio/subtítulos |
| Duraciones | bajo mínimo, sobre máximo, frases cortas, frase larga indivisible, intervalos en límites, conflictos sin cambios numéricos |
| Recursos / overlays | vídeo válido, vídeo→imagen, placeholder total, identidad/contexto, 1:1 escena/recurso, overlay único, múltiples hijas, huérfanos/duplicados |
| Regresión | legacy determinista, shorts sin imports, opt-in OFF por defecto, reanudación sin duplicar, idempotencia |

El módulo `tests/test_p02_scene_integration.py` contiene 29 tests deterministas
y offline. La suite completa `tests/` **NOT_RUN** por el mismo motivo que en
P01/P02.1: incluye workers distribuidos, publicación, egress y otras pruebas con
posibles efectos externos. No se declara PASS de lo no ejecutado.

### Evidencia estática (no ejecutada como test funcional)

- `orchestrator._compute_scene_ranges_for_media` es el único punto de entrada
  nuevo y no modifica `_PHASE_ORDER`.
- `MediaFetcher._reconcile_actual_image_fallbacks` solo desvía las escenas
  `semantic_fragment=True`; las legacy conservan el camino anterior.
- `VideoEditor._build_onscreen_text_overlays` solo cambia cuando existen
  `overlay_start`/`overlay_end`; sin ellos el resultado es equivalente al
  anterior.

## 13. Legacy y shorts

- Flag OFF / snapshot ausente: `try_build_semantic_scene_ranges` devuelve
  `None` sin invocar el segmentador; `_compute_scene_ranges_for_media` llama a
  `_compute_block_ranges`.
- Snapshot inválido o error semántico: fail-open a legacy, registrado en log.
- `tests/test_longform_visual_optin.py` (26 tests) sigue verde.
- `tests/test_video_editor.py`, `test_scene_timing.py`, `test_scene_ranges.py`
  siguen verdes.
- Shorts: `pipeline/shorts_media.py`, `shorts_renderer.py`, `shorts_native.py`,
  `api/services/shorts_worker.py` y `shorts_scheduler.py` no importan
  `longform_visual`, `try_build_semantic_scene_ranges` ni
  `semantic_fragment`; no usan el overlay nuevo.

## 14. Criterios de aceptación

| Criterio | Estado | Evidencia |
|---|---|---|
| **AC-P02-02** Excepciones justificadas | **PASS** | §11; flags `soft_exception`, `hard_min_exception`, `semantic_exception_reasons`; tests de duraciones |
| **AC-P02-03** Timeline continuo y correcto | **PASS** | §6; `validate_semantic_scene_ranges`; tests de continuidad, cobertura y huérfanos |
| **AC-P02-06** Fallback coherente fragmento/escena/recurso | **PASS** | §8; skip de resplit semántico; tests vídeo→imagen, placeholder e identidad |
| **AC-P02-07** Overlays sin duplicación indebida | **PASS** | §9; `overlay_start/end`; test de un solo clip y helper de VideoEditor |
| **AC-P02-08** Shorts sin modificaciones | **PASS** | §13; escaneo de fuentes y 91 tests de shorts/editor |
| **AC-P02-09** Límites numéricos conservados | **PASS** | §7; no se modifican defaults ni config; tests de límites y conflictos |

Se mantienen además los criterios P02.1 acreditados (22 tests del segmentador).

## 15. Riesgos residuales

1. **AGR-015 abierto:** la política de cortar frases largas por cláusulas o
   aceptar escenas fuera de rango sigue siendo una decisión de producto.
2. **Duración visual de imágenes:** una imagen semántica por encima del máximo
   blando se conserva como una sola escena (Ken Burns más largo) en lugar de
   resplitear. Es reversible y está marcado.
3. **Snapshot de selección:** P02.2 usa el snapshot para límites y política
   temporal, pero no reemplaza el selector de proveedores P04; esa selección
   conserva el comportamiento P01.2.
4. **Overlay de bloque largo:** un overlay que cubre varias escenas depende de
   que el compositor acepte clips de overlay de mayor duración; los tests
   validan la creación/span, no un render real (no se ejecutaron renders).
5. **Pruebas con guiones reales:** la validación es sintética/determinista; un
   canario real corresponde a P02.3.
6. **DB de escenas:** el guardado de filas de escenas sigue usando la lista
   `escenas` del guion (comportamiento preexistente); el checkpoint de media y
   el render sí usan `scene_ranges` completos.

## 16. Trabajo pendiente de P02.3

1. Decidir AGR-015 para frases largas, grupos sobre-máximo y bloques
   sub-mínimo; si se autoriza corte por cláusulas, implementarlo con
   WordBoundary y tests de integridad.
2. Alinear el guardado de filas de escenas con `scene_ranges` cuando el número
   de fragmentos difiera de `escenas` (sin romper legacy).
3. Validación runtime/canario con un job real, snapshot persistido y reanudación
   en media y video.
4. Medir el efecto de escenas de imagen largas en render/RAM y decidir si se
   permite o se replanifica.
5. Documentar/observar overlays de bloque multi-escena en un render real.

No se declara P02 completa ni se inicia P02.3, P03, P04 ni P05.

```text
P02_2_READY = YES
```
