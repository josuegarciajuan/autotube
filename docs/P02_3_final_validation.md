# P02.3 — Validación final de segmentación, sincronización y regresiones

> Auditoría final de P02 con **AGR-015 resuelto por el operador**. Implementa
> la política de duración semántica aprobada, la verifica con componentes
> reales y cierra la matriz de aceptación. No activa producción, no inicia
> P03/P04/P05 y no modifica los límites legacy 8/16.

## A. Estado Git

| Campo | Valor |
|---|---|
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial de la implementación AGR-015 | `3cd438c3bb3ddb07deb55728b424d12ceb4f95a5` |
| HEAD de código/tests | `6e62ca452b4f3c466d68175e88c9dd16668042b8` |
| HEAD final | commit documental que actualiza este informe (hijo de `6e62ca45`); `git rev-parse HEAD` lo muestra |
| Worktree | limpio; `git diff --check` sin errores |

Commits relevantes:

- P02.3 previos: `0b9cb008` (tests/fixture) y `3cd438c3` (informe inicial).
- Implementación AGR-015: `6e62ca45` (`feat: aplicar política AGR-015 de mínimos semánticos`).
- Actualización documental: commit que añade esta versión del informe.

Archivos modificados por la implementación AGR-015:

- `pipeline/longform_visual/contract.py`
- `pipeline/longform_visual/segmentation.py`
- `pipeline/longform_visual/integration.py`
- `pipeline/longform_visual/__init__.py`
- `orchestrator.py`
- `tests/test_p02_semantic_segmentation.py`
- `tests/test_p02_scene_integration.py`
- `tests/test_p02_final_validation.py`
- `docs/P02_1_semantic_segmentation.md` (nota de política vigente)
- `docs/P02_2_scene_integration.md` (nota de política vigente)
- `docs/P02_3_final_validation.md`

Sin cambios en frontend, TTS, guiones, subtítulos, publicación, scheduling,
cuotas, workers, SuperServer, proveedores, infraestructura o shorts. No aplica
`.josuecode/ui.json`.

## B. Decisión AGR-015 implementada

La decisión del operador se aplica **exclusivamente** al modo semántico
long-form opt-in:

1. **Suelo técnico absoluto:** 2,0 s. Una escena semántica `< 2,0 s` es
   inválida y detiene controladamente la planificación semántica.
2. **Mínimo legacy:** 8,0 s (`SCENE_DURATION_MIN`) sigue siendo el umbral de
   excepción. Una escena semántica de 2–8 s es válida, pero debe llevar causa.
3. **Máximos legacy:** `SCENE_DURATION_MIN/MAX = 8/16` permanecen intactos para
   legacy por bloques y Shorts.
4. **Causas obligatorias:** `dominant_complete_sentence`,
   `narrative_closure`, `block_boundary`. Se conservan de forma determinista y
   serializable; no se aceptan `other`, `unknown` ni `duration_override`.
5. **Sin fusión entre bloques:** la agrupación solo ocurre dentro del mismo
   bloque narrativo.
6. **Sin delegación legacy:** un conflicto de suelo no se resuelve llamando a
   `_enforce_scene_durations`; se detiene la planificación semántica.
7. **Sin cambios de audio/TTS/subtítulos:** los cortes usan WordBoundary y
   timestamps reales; no se inventa tiempo.

### Implementación real

- `VisualSceneContract` incorpora `duration_policy`, `duration_floor_sec`,
  `legacy_min_exception` y `duration_exception_reasons` (aditivos, con
  defaults legacy compatibles).
- El segmentador agrupa con el suelo 2 s y el máximo blando del medio; el
  mínimo legacy 8 s ya no se usa como mínimo duro de agrupación.
- Cada fragmento < 8 s recibe causas deterministas:
  - `dominant_complete_sentence`: siempre (el fragmento contiene una o más
    frases completas);
  - `narrative_closure`: último fragmento de la narración o último fragmento
    de un bloque `cierre`/`reflexion`;
  - `block_boundary`: primer o último fragmento de su bloque padre.
- Si concurren causas se conservan en el orden determinista anterior.
- Un fragmento aislado < 2 s lanza `SemanticDurationFloorError`. El
  orquestador lo propaga y **no** cae a legacy; la fase de media falla de forma
  controlada.
- `validate_semantic_scene_ranges` rechaza escenas < 2 s, escenas < 8 s sin
  causa, causas inválidas y causas sin `legacy_min_exception=True`.
- `MediaFetcher` sigue sin resplitear escenas semánticas; `VideoEditor` acepta
  duraciones de 2 s y el concat las ajusta a la duración planificada.

## C. Matriz de aceptación

| Criterio | Evidencia | Resultado |
|---|---|---|
| **AC-P02-01** Preferencia flexible 1–2 frases | P02.1 + grouping con suelo 2 s y máximo blando; 4 frases cortas se reparten en 2+2 cuando cabe | **PASS** |
| **AC-P02-02** Excepciones justificadas | Causas obligatorias, serializadas y validadas; 0,4 s aislado bloquea; causa ausente rechazada | **PASS** |
| **AC-P02-03** Timeline contiguo | Cobertura, contigüidad, extremos y suma de duraciones en P02.1/P02.2/P02.3 | **PASS** |
| **AC-P02-04** Audio íntegro | WordBoundary/audio inmutables; sin recorte; tests de orquestador y segmentador | **PASS** |
| **AC-P02-05** Subtítulos y timestamps | Sin cambios; tests de VideoEditor, voice timing y narración | **PASS** |
| **AC-P02-06** Fallback coherente | Vídeo→imagen→placeholder conserva IDs, texto, contexto e intervalo; 4 s validado | **PASS** |
| **AC-P02-07** Overlays | Composición real: 1 overlay 0–20 s sobre 4 escenas de 5 s, sin clipping | **PASS** |
| **AC-P02-08** Shorts intactos | 91 PASS/1 SKIP; sin imports ni campos semánticos | **PASS** |
| **AC-P02-09** Límites conservados | `SCENE_DURATION_MIN/MAX=8/16` intactos; política semántica 2 s aislada por snapshot | **PASS** |

## D. Caso de 0,4 segundos

- **Dentro de un bloque:** se agrupa con la frase siguiente del mismo bloque si
  el conjunto alcanza los 2 s. No hay fusión de bloques ni tiempo inventado.
- **Bloque aislado:** no existe salida temporal válida; se lanza
  `SemanticDurationFloorError` y el orquestador aborta la planificación
  semántica sin llamar a legacy. No se emite una escena inválida.
- No se usa `hard_min_exception` como justificación automática de una escena
  < 2 s.
- El renderizador acepta 2,0 s (test local real); el concat mantiene la
  duración planificada con `tpad`/`trim`.

## E. Pruebas ejecutadas

| Comando | Resultado real |
|---|---|
| `pytest -q tests/test_p02_semantic_segmentation.py tests/test_p02_scene_integration.py tests/test_p02_final_validation.py tests/test_longform_visual_optin.py tests/test_scene_timing.py tests/test_scene_ranges.py` | **124 passed** |
| `pytest -q tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py tests/test_media_budget_degrade.py tests/test_config_bridge_canonical.py` | **70 passed** |
| `pytest -q tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py` | **91 passed, 1 skipped** |
| `pytest -q tests/test_orchestrator.py` | **6 passed** |
| `pytest -q tests/test_checkpoint_resume.py tests/test_full_pipeline_worker_regressions.py tests/test_full_pipeline_worker_upload_only.py tests/test_timing_persistence.py tests/test_collect_timing.py` | **29 passed** |
| Suite segura adicional (voice/narración/música/ScenePlanner/contexto/render/video offset) | **126 passed** |
| `python3 scripts/check_operational_hardcodes.py` | **0 findings** |
| `python3 -m compileall -q pipeline/longform_visual orchestrator.py` | OK |
| `git diff --check` | limpio |

### Cobertura AGR-015

`tests/test_p02_final_validation.py` incluye:

- 2,0 s válido; 2,5 s, 4,0 s y 7,9 s válidos con causa.
- 8,0 s sin excepción al mínimo legacy.
- 1,9 s y 0,4 s aislados → `SemanticDurationFloorError`.
- 0,4 s resuelto dentro del mismo bloque.
- Causas `dominant_complete_sentence`, `narrative_closure`, `block_boundary`.
- Causa múltiple determinista, serialización y restauración.
- Causa ausente/inválida rechazada.
- 4 frases cortas repartidas 2+2 sin superar el máximo blando.
- Frase larga de 10 s conservada con `soft_exception` (máximo blando, sin
  decisión de producto pendiente).
- 2 s renderizable y concat con duración planificada.
- Fallback imagen con escena de 4 s e identidad estable.
- Legacy/Shorts 8/16 intactos.

### Suite completa

`FULL_SUITE=NOT_RUN`. No se ejecutó `pytest tests/` completo por módulos con
riesgo de efectos externos o de estado:

- `test_dist_*`, `test_short_render_dist`, `test_shorts_subprocess_worker`:
  subprocesos/spool distribuido.
- `test_egress_*`, `test_verify_egress`, `test_gateway_contract`: VPS/red.
- `test_publish_*`, `test_upload_*`, `test_youtube_*`, `test_yt_state_*`,
  `test_quota_*`: publicación/API/cuotas.
- `test_scheduler_*`, `test_planning_*`, `test_authoritative_replan_*`,
  `test_safe_full_replan`: DB/estado de planificación.
- `test_playwright_*`, `test_browser_*`: drivers de navegador.
- `test_tts_*`: edge-tts/red.
- `test_stats_*`, `test_reach_*`, `test_analytics_*`: APIs externas.
- `test_pipeline_e2e`, `test_generate_v2`, `test_full_pipeline_*`: generación
  completa.

No se declara PASS sobre estas verificaciones omitidas. AR-021 queda
parcialmente acreditada por el conjunto seguro; el supervisor puede decidir el
cierre con esta limitación documentada.

### Test de orchestrator

Ya corregido en `0b9cb008` como defecto de fixture:

- El fixture anterior era off-niche (`Test` / `source` / `Título test`).
- `NICHE_GUARD_STRICT=True` difería correctamente el guion.
- Se usó contenido on-niche; no se desactivó la protección.
- Resultado actual: **6 passed**.

## F. Auditoría de seguridad

### Legacy y Shorts

- `SCENE_DURATION_MIN/MAX = 8/16` intactos en `config/defaults.py`.
- Snapshot OFF/ausente: `try_build_semantic_scene_ranges` devuelve `None`; se
  usa `_compute_block_ranges`.
- Snapshot inválido o error semántico: fail-open a legacy puro (sin mezclar
  escenas). La excepción de suelo **no** hace fail-open.
- Shorts no importan el contrato semántico ni usan `overlay_start/overlay_end`;
  91 PASS/1 SKIP.

### Snapshot y reanudación

- Snapshot persistido restaura política, IDs, intervalos y causas.
- Checkpoint JSON conserva `duration_policy`, `legacy_min_exception` y
  `duration_exception_reasons`.
- Cambiar el config mutable no altera los límites de un job con snapshot.
- 29 tests de checkpoint/worker PASS.

### Fallbacks y overlays

- Vídeo válido, vídeo→imagen y placeholder conservan identidad, intervalo,
  `media_request_id`, `fragment_id`, `parent_block_id` y contexto.
- No se generan escenas/requests extra para escenas semánticas.
- Overlay único 0–20 s atraviesa 4 escenas de 5 s; composición real sin
  clipping; legacy sin campos nuevos conserva `(start, duration)`.

### Timestamps y sincronización

- WordBoundary sin mutar; primer fragmento en 0 y último en el final real del
  audio.
- Intervalos contiguos, cobertura completa, sin huecos/solapamientos.
- Subtítulos siguen usando el listado global de timestamps; sin cambios.

### Riesgo residual de DB

`api/services/full_pipeline_worker.py` y `api/services/generation_service.py`
siguen guardando filas de `video_scenes` desde `escenas` del guion, no desde
todos los `scene_ranges`. El render y la reanudación usan la lista completa de
media checkpoint, por lo que no se rompe el timeline; la diferencia es de
observabilidad/consultas. Su corrección exige tocar workers, fuera del alcance
permitido de P02.3.

## G. Conclusión

La política AGR-015 está implementada, probada y aislada al modo semántico
long-form. Los nueve criterios AC-P02 están acreditados con evidencia ejecutada.
No quedan defectos bloqueantes dentro de P02. La suite completa no se ejecutó
por riesgo externo, pero el conjunto seguro es amplio y no hay PASS inventados.

```text
P02_3_AUDIT_COMPLETE=YES
P02_READY_FOR_SUPERVISOR_CLOSURE=YES
FULL_SUITE=NOT_RUN
```

No se declara P02 cerrada desde OpenCode. La decisión final corresponde al
supervisor. No se inicia P03.
