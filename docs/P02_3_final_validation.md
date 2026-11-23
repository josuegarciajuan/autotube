# P02.3 — Validación final de segmentación, sincronización y regresiones

> Auditoría final bloqueante de P02. No implementa P03/P04/P05, no activa
> producción, no modifica límites ni workers. El checkpoint de auditoría queda
> completado, pero **P02 no queda lista para cierre** por el conflicto de
> mínimo duro (AGR-015) y por la suite completa no acreditada.

## A. Estado Git

| Campo | Valor |
|---|---|
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial | `d1c2d9f05edf5963b98ff1703d6c369c0fab60ad` |
| HEAD de código/tests | `0b9cb0083916fdf5bc1b38dff4a7af3d91a19968` |
| HEAD final | commit documental que añade este archivo (hijo de `0b9cb008`); `git rev-parse HEAD` lo muestra |
| Worktree | limpio; `git diff --check` sin errores |
| Commits P02.3 | `0b9cb008` (`test: validación final P02.3 y fixture de nicho`) + commit documental |

Archivos modificados en P02.3:

- `tests/test_p02_final_validation.py` — nuevo módulo de invariantes entre
  componentes (11 tests + 1 xfail estricto).
- `tests/test_orchestrator.py` — corrección del fixture de nicho (sin cambiar
  la política del canal).
- `docs/P02_3_final_validation.md` — este informe.

No hay cambios de código productivo en P02.3. No se han tocado shorts, TTS,
guiones, subtítulos, publicación, scheduling, cuotas, workers, SuperServer,
defaults, límites, proveedores, infraestructura ni frontend.

## B. Matriz de aceptación

| Criterio | Evidencia | Resultado |
|---|---|---|
| **AC-P02-01** Preferencia 1–2 frases | P02.1: 22 tests; integración conserva `fragment_sentence_count` y agrupación | **PASS** |
| **AC-P02-02** Excepciones justificadas | `below_hard_min_limit` en escena de 0,4 s no está justificada como válida; xfail estricto | **BLOCKED** |
| **AC-P02-03** Timeline correcto | Cobertura, contigüidad, primer/último extremo y suma de duraciones verificados en P02.2/P02.3 | **PASS** |
| **AC-P02-04** Audio íntegro | Timestamps y audio inmutables en tests de orquestador/segmentador; no hay recorte | **PASS** |
| **AC-P02-05** Subtítulos y timestamps | Sin cambios en generador; `test_video_editor`, `test_voice_timing`, `test_narration_integrity` verdes | **PASS** |
| **AC-P02-06** Fallback coherente | Vídeo/imagen/placeholder conservan escena, IDs, texto, intervalo y orden | **PASS** (con limitación DB documentada) |
| **AC-P02-07** Overlays correctos | Composición real: 1 overlay, 0–20 s, sobre 4 escenas hijas de 5 s; sin clipping | **PASS** |
| **AC-P02-08** Shorts intactos | 91 tests PASS/1 SKIP; sin imports ni campos semánticos en shorts | **PASS** |
| **AC-P02-09** Límites conservados | Parámetros numéricos intactos, pero la ruta semántica emite una escena < mínimo duro | **BLOCKED** |

AC-P02-02 y AC-P02-09 no se convierten en PASS por existir una marca
`hard_min_exception`. La marca documenta el conflicto; no lo resuelve.

## C. Pruebas

### Ejecutadas

| Comando | Resultado real |
|---|---|
| `pytest -q tests/test_p02_final_validation.py` | **11 passed, 1 xfailed** |
| `pytest -q tests/test_p02_semantic_segmentation.py tests/test_p02_scene_integration.py tests/test_p02_final_validation.py tests/test_longform_visual_optin.py tests/test_scene_timing.py tests/test_scene_ranges.py` | **109 passed, 1 xfailed** |
| `pytest -q tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py tests/test_media_budget_degrade.py tests/test_config_bridge_canonical.py` | **70 passed** |
| `pytest -q tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py` | **91 passed, 1 skipped** |
| `pytest -q tests/test_orchestrator.py` | **6 passed** |
| `pytest -q tests/test_checkpoint_resume.py tests/test_full_pipeline_worker_regressions.py tests/test_full_pipeline_worker_upload_only.py tests/test_timing_persistence.py tests/test_collect_timing.py` | **29 passed** |
| Suite segura adicional (voice/narración/música/ScenePlanner/contexto/render/video offset) | **126 passed** |
| `python3 scripts/check_operational_hardcodes.py` | **0 findings** |
| `python3 -m compileall -q pipeline/longform_visual` | OK |
| `git diff --check` | limpio |

El **xfail estricto** es intencionado:

`test_semantic_path_should_not_emit_a_scene_below_the_hard_minimum`

Exige que ninguna escena semántica quede por debajo del mínimo duro. Falla hoy
porque la escena de 0,4 s se conserva. No se declara PASS.

### Suite completa

`FULL_SUITE=NOT_RUN`. No se ejecutó `pytest tests/` completo porque incluye
módulos con riesgo de efectos externos o de estado:

- `test_dist_*`, `test_short_render_dist`, `test_shorts_subprocess_worker`:
  subprocesos/spool distribuido.
- `test_egress_*`, `test_verify_egress`, `test_gateway_contract`: VPS/red.
- `test_publish_*`, `test_upload_*`, `test_youtube_*`, `test_yt_state_*`,
  `test_quota_*`: publicación/API/cuotas.
- `test_scheduler_*`, `test_planning_*`, `test_authoritative_replan_*`,
  `test_safe_full_replan`: DB y estado de planificación.
- `test_playwright_*`, `test_browser_*`: drivers de navegador.
- `test_tts_*`: edge-tts/red.
- `test_stats_*`, `test_reach_*`, `test_analytics_*`: APIs externas.
- `test_pipeline_e2e`, `test_generate_v2`, `test_full_pipeline_*`: generación
  completa.

No se afirma cumplimiento pleno de AR-021. No se ocultaron fallos con flags.

### Test de orchestrator señalado

Reproducido en HEAD actual:

- El fixture original usaba `title="Test"`, `text="source"` y el guion mock
  `titulo_options=["Título test"]`.
- `pipeline.niche_guard.niche_decision("Test source", cfg_canal2)` devuelve
  `off_niche`; con `NICHE_GUARD_STRICT=True` el orquestador difiere el guion.
- No es un efecto de P02: el guardia se ejecuta antes de la fase de media y no
  importa el código P02.
- Corrección aplicada: fixture on-niche (`Sincronicidades reales`,
  `Coincidencias imposibles documentadas…`) y título mock on-niche. No se
  desactivó `NICHE_GUARD_STRICT` ni se cambió la política del canal.
- Resultado: `tests/test_orchestrator.py` **6 passed**.

## D. Auditoría de seguridad

### Legacy

- Snapshot OFF/ausente: `try_build_semantic_scene_ranges` devuelve `None` sin
  ejecutar el segmentador; se usa `_compute_block_ranges`.
- Snapshot inválido o error semántico: fail-open a una lista legacy **pura**
  (sin mezclar escenas semánticas), verificado en P02.3.
- `_PHASE_ORDER`, TTS, subtítulos, guiones, scheduling y publicación intactos.

### Shorts

- No importan `longform_visual`, `try_build_semantic_scene_ranges` ni
  `semantic_fragment`.
- No usan `overlay_start`/`overlay_end`.
- 91 tests de VideoEditor/shorts PASS, 1 SKIP ajeno.

### Snapshot y reversibilidad

- OFF → legacy; ON → semántico; ausente → legacy; inválido → legacy.
- Snapshot persistido restaurado con `VisualSnapshot.from_dict` produce las
  mismas escenas e IDs.
- Cambiar el config mutable no altera los límites de un job con snapshot
  persistido.
- No se activa por defecto ni se modifica `config/defaults.py`.

### Reanudación

- `scene_ranges` semánticos son JSON-safe y se persisten en el checkpoint de
  media; el snapshot se persiste en `checkpoint_data`.
- Reconstrucción desde snapshot restaurado + checkpoint: mismos IDs, intervalos,
  textos y asignaciones; sin solicitudes duplicadas.
- 29 tests de checkpoint/worker PASS.

### Fallback

- Vídeo válido: se conserva.
- Vídeo→imagen: una sola escena, mismos `fragment_id`, `media_request_id`,
  `parent_block_id`, texto, contexto e intervalo.
- Placeholder total: la escena conserva posición e identidad.
- No se crean escenas/requests extra para escenas semánticas; el resplit de
  imagen solo aplica a legacy.

### Overlays

- Un bloque padre con 4 escenas hijas produce **un solo overlay** de 0 a 20 s.
- Composición real con MoviePy: `CompositeVideoClip` mantiene 20 s; el overlay
  no se recorta al primer hijo de 5 s.
- Legacy sin `overlay_start`/`overlay_end` mantiene `(start, duration)`.

### Timestamps y sincronización

- Los WordBoundary se pasan sin mutar; el primer fragmento empieza en 0 y el
  último termina en el final real del audio.
- Intervalos contiguos, sin huecos ni solapamientos; la suma cubre la narración.
- Los subtítulos siguen usando el listado global de timestamps; no se ha
  modificado su generador ni se han convertido captions en overlays.

### AGR-015 — mínimo duro

**Hechos verificados:**

1. El mínimo duro solo lo aplica `VideoEditor._enforce_scene_durations` (ruta
   legacy). La integración semántica no lo invoca y `hard_min_exception` no lo
   consume ningún componente.
2. Con bloques 0,4 s + 5,2 s, la ruta legacy fusiona y produce **una escena de
   5,6 s**. La ruta semántica produce **0,4 s + 5,2 s**. Es una diferencia
   específica de P02, no solo una marca informativa.
3. Incluso legacy deja una escena de 0,4 s si es el único bloque: el mínimo no
   es un guard end-to-end, es una política de planificación con un hueco
   preexistente.
4. El renderizador sí acepta técnicamente 0,4 s: render local determinista,
   `_probe_video_duration` > 0 y `_segment_matches_planned_duration(..., 0.4)`
   True. El concat añade `tpad`/`trim` a la duración planificada.
5. Por tanto no hay hueco/solape/desincronización técnica, pero **sí se viola el
   contrato de producto que declara `*_MIN` como duro**.

**Conclusión:** una marca `below_hard_min_limit` **no demuestra** que una escena
sub-mínimo sea aceptable. No existe una corrección segura dentro de P02.3 sin
tomar una decisión material:

- autorizar escenas sub-mínimo en modo semántico;
- autorizar una fusión entre bloques con identidad compuesta y política de
  overlays;
- permitir que la ruta semántica delegue en la reconciliación legacy (cambia
  identidad/cobertura semántica);
- o modificar los límites (prohibido en esta fase).

No se ha tomado ninguna de esas decisiones. AGR-015 sigue abierto.

### Registros de escenas en DB

- `api/services/full_pipeline_worker.py` y
  `api/services/generation_service.py` siguen recorriendo `escenas` del guion y
  toman `scene_range[i]` por índice. Si `len(escenas) != len(scene_ranges)`,
  `video_scenes` puede quedar incompleto o desalineado.
- El render y la reanudación usan `media_scene_ranges` (lista completa), por lo
  que no se altera el timeline ni el checkpoint.
- Es una discrepancia de observabilidad/consultas, no un fallo del render. Su
  corrección exige tocar workers/generation service, prohibido en P02.3; se
  registra como riesgo residual y trabajo posterior.

## E. Conclusión

El checkpoint de auditoría P02.3 está completado. La integración es reversible,
legacy/shorts están intactos, los fallbacks y overlays son coherentes, y el
timeline/audio/subtítulos no se corrompen. Sin embargo:

- **AC-P02-02 BLOCKED** por una excepción de mínimo duro no justificada.
- **AC-P02-09 BLOCKED** porque la ruta semántica no respeta el contrato de
  mínimo duro, aunque no cambie parámetros.
- `FULL_SUITE=NOT_RUN`, por lo que AR-021 no se acredita plenamente.

```text
P02_3_AUDIT_COMPLETE=YES
P02_READY_FOR_SUPERVISOR_CLOSURE=NO
```

No se declara P02 cerrada. No se inicia P03.
