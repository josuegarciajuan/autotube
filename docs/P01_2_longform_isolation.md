# P01.2 — Aislamiento visual long-form y contrato de escena

> Checkpoint de la subfase **P01.2** (fase P01 — investigación técnica pendiente y
> aislamiento seguro de long-form). Implementa únicamente la frontera de
> integración: opt-in explícito, snapshot inmutable por generación y contrato de
> escena. **No** implementa segmentación semántica, consultas LLM, ranking global,
> nuevos fallbacks ni generación visual.

## 1. Snapshot

| Campo | Valor |
|---|---|
| Plan | `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6` |
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial | `297b82d4ffe0969a655c61b1ea840cb73ccd3bc6` (P01.1) |
| HEAD final de código/tests | `b824ec07fd98ddf40ad6bed25567fb459b3e2084` |
| Commit documental de cierre | commit que añade este documento (padre `b824ec07`); `git rev-parse HEAD` lo muestra |
| Worktree | `/root/.opencode-worktrees/autotube/20261122033558-autotube-plan-e576b0f8` |
| Estado inicial | limpio; baseline P01.1 presente |

No se accedió al repositorio principal ni a datos/procesos de producción. No se
activaron experimentos, canarios ni servicios.

## 2. Diseño del aislamiento

```
full_pipeline_worker.run_job()
  ├─ carga config fusionada (defaults → Python del canal → DB)   worker:1213-1222
  ├─ resuelve snapshot visual UNA vez, antes de test_profile     worker:1225-1259
  │    └─ pipeline.longform_visual.resolve_job_visual_snapshot()
  ├─ persiste snapshot solo si está ENABLED (checkpoint_data)     worker:1240-1245
  └─ PipelineOrchestrator(visual_snapshot=...)                    worker:1382
        └─ phase_media()
             └─ MediaFetcher.fetch_for_script(visual_snapshot=...) orchestrator:2101
                  └─ si snapshot.enabled: construye/valida contratos
                     (nunca cambia tiers, proveedores ni descargas)
```

Principios:

1. **OFF por defecto.** Sin snapshot habilitado, `fetch_for_script` ejecuta la
   ruta legacy sin ninguna rama nueva.
2. **Frontera, no algoritmo.** El bloque P01.2 solo construye metadatos de
   contrato; no elige proveedor, no ordena candidatos, no descarga, no llama a
   un LLM y no genera imágenes.
3. **Long-form exclusivo.** El snapshot se resuelve y se pasa únicamente desde
   el worker long-form y `orchestrator.phase_media`. Shorts no importan el nuevo
   paquete ni reciben el parámetro.
4. **Reversible.** Cambiar el flag afecta solo a generaciones **futuras**. Una
   generación con snapshot persistido lo restaura y conserva su estado.

## 3. Flags y valores por defecto

| Flag / campo | Default | Activación | Alcance |
|---|---|---|---|
| `MEDIA_STRATEGY["longform_visual_optin"]` | `False` | explícita en config de canal/DB | esa configuración |
| `LONGFORM_VISUAL_OPTIN` | unset/false | valor truthy **y** job en `LONGFORM_VISUAL_JOB_IDS` | un job |
| `LONGFORM_VISUAL_JOB_IDS` | vacío (sin scope) | lista de job ids | allowlist del flag env |
| `AUTOTUBE_JOB_ID` | inyectado por el runner | — | identidad del job |
| `MEDIA_SELECTOR` | `legacy` (sin cambios) | gate P01 existente | global |
| `P02_VISUAL_MODE` | `off` (sin cambios) | gate P02 existente | global |
| `P04_SOURCE_ROUTER` | `0` (sin cambios) | gate P04 existente | global |
| `P05_INTEGRATED` | `0` (sin cambios) | gate P05 + `P05_CANARY_JOB_IDS` | job |

Reglas de resolución (`pipeline/longform_visual/config.py`):

- El flag maestro empieza **desactivado**.
- La ruta de entorno es *fail-closed*: un valor no reconocido no activa nada;
  `true` sin `LONGFORM_VISUAL_JOB_IDS` tampoco activa; un job fuera de la
  allowlist tampoco.
- Un `LONGFORM_VISUAL_OPTIN=false` explícito actúa como kill-switch incluso si
  la config del canal lo activa.
- Ningún flag existente se reutiliza ni se combina para activar P01.2.

## 4. Punto de entrada afectado

| Elemento | Archivo:línea |
|---|---|
| `PipelineOrchestrator.__init__(..., visual_snapshot=None)` | `orchestrator.py:79-95` |
| `phase_media` → `fetch_for_script` | `orchestrator.py:2094-2102` |
| `MediaFetcher.fetch_for_script(..., visual_snapshot=None)` | `pipeline/media_fetcher.py:1114-1124` |
| Construcción de contratos (solo si enabled) | `pipeline/media_fetcher.py:1222-1256` |
| Resolución del snapshot en el worker | `api/services/full_pipeline_worker.py:1224-1259` |
| Paso del snapshot al orquestador | `api/services/full_pipeline_worker.py:1382` |

`VideoEditor._compute_block_ranges`, el renderizador, los proveedores y las rutas
de shorts **no** se han modificado.

## 5. Contrato visual

`pipeline/longform_visual/contract.py::VisualSceneContract` (dataclass frozen)
representa una petición visual por escena final:

| Campo | Tipo | Origen legacy |
|---|---|---|
| `parent_block_id` | `str` | `asset_idx` (o `block_idx`/índice) |
| `fragment_id` | `str` | `fragment_id` o `media_request_id` |
| `narrative_fragment` | `str` | `fragment_text` / `query_context` / `texto` |
| `start_time` | `float` s | `start` o `start_ms/1000` |
| `end_time` | `float` s | `end` o `end_ms/1000` |
| `duration` | `float` s | `duration` o `end-start` |
| `search_context` | `str` | `search_query_en` / `search_context` / `query_context` |
| `media_type` | `str` | `media_tipo` normalizado (`image/video/placeholder/unknown`) |
| `media_request_id` | `str` | existente o `<block>:<index>` |

Invariantes validadas:

- `parent_block_id`, `fragment_id` y `media_request_id` no vacíos.
- `start_time >= 0`.
- `end_time > start_time`.
- `duration > 0`.
- `abs(duration - (end_time - start_time)) <= tolerancia`.
- `media_request_id` único dentro de la generación (`build_visual_contracts`).

Tolerancia: `SCENE_SYNC_TOLERANCE_SEC` (default **0.15 s**), la convención ya
usada por `VideoEditor` (`pipeline/video_editor.py:1244,1832,1889`). No se
introduce precisión nueva.

El contrato acepta timestamps legacy en milisegundos, no crea subescenas y no
activa las duraciones objetivo de P02.

## 6. Serialización y persistencia

- `VisualSceneContract.to_dict()` / `from_dict()` (JSON-safe).
- `VisualSnapshot.to_dict()` / `from_dict()` (JSON-safe, `schema_version=1`).
- Persistencia: `videos.checkpoint_data` con la clave `visual_snapshot`
  (`SNAPSHOT_CHECKPOINT_KEY`), mediante `_save_checkpoint(video_id, "visual_snapshot", ...)`.
  **Sin migraciones de DB ni infraestructura nueva.**
- Solo se persiste cuando el snapshot está **enabled**. Las generaciones legacy
  no escriben nada.
- El snapshot contiene solo una allowlist de campos visuales y `MEDIA_STRATEGY`
  saneado: cualquier clave con pinta de credencial (`TOKEN`, `SECRET`, `COOKIE`,
  `API_KEY`, etc.) se elimina. `api_key_env` (nombre de variable, no secreto) se
  conserva.
- `snapshot_id` = hash SHA-256 truncado del payload canónico; `from_dict` lo
  recalcula y rechaza un payload manipulado.

## 7. Comportamiento de reanudación

`resolve_job_visual_snapshot()` devuelve `(snapshot, status)`:

| Situación | Resultado |
|---|---|
| Checkpoint con `visual_snapshot` | `restored` — se usa el snapshot guardado, aunque el flag actual haya cambiado |
| Job nuevo + opt-in activo | `created` — snapshot enabled; el worker lo persiste |
| Job nuevo + opt-in inactivo | `disabled` — snapshot disabled; el worker lo descarta y usa legacy |
| Reanudación **sin** snapshot | `resume_without_snapshot` — no se crea uno retroactivamente; la generación sigue legacy |

Esto garantiza que una generación ya iniciada no cambie de modo por editar el
flag después. **Límite explícito:** el cableado se implementa en el worker
subprocess long-form (ruta de producción). Las generaciones *in-process*
legacy (`generation_service`/otros llamadores de `PipelineOrchestrator`) no
crean snapshot y siguen en legacy; no se declara resuelto para esa ruta.

## 8. Prueba de aislamiento entre jobs

`tests/test_longform_visual_optin.py`:

- `test_snapshot_is_scoped_to_one_job`: con `LONGFORM_VISUAL_JOB_IDS=101`, el job
  101 queda enabled y el 202 disabled.
- `test_snapshots_do_not_contaminate_each_other`: mutar el config de origen
  después del primer snapshot no altera el primero; el segundo refleja la
  mutación y obtiene otro `snapshot_id`.
- `test_snapshot_is_immutable_and_integrity_checked`: dataclass frozen,
  `MappingProxyType`/tuplas anidadas, y rechazo de payload manipulado.

## 9. Evidencia legacy OFF

`test_legacy_off_path_is_equivalent` ejecuta `MediaFetcher.fetch_for_script`
dos veces (sin snapshot y con snapshot disabled) con el tier de stock mockeado:

- mismas llamadas al tier (`query_pool`, `want_video`, `target_dur`,
  `force_images`),
- mismos assets/rutas resultantes,
- `fetcher._visual_snapshot is None`, sin contratos adjuntos,
- generación de IA y Pollo prohibidas por aserción,
- filtro LLM prohibido por aserción.

Además `test_existing_flags_do_not_enable_longform_optin` demuestra que
`MEDIA_SELECTOR`/P02/P04/P05 no activan el nuevo flujo.

## 10. Evidencia shorts sin cambios

`test_shorts_do_not_adopt_longform_contract`:

- `ShortsRenderer.render` y `render_short_hybrid` no aceptan `visual_snapshot`.
- `pipeline/shorts_media.py`, `pipeline/shorts_renderer.py`,
  `api/services/shorts_worker.py` y `api/services/shorts_scheduler.py` no
  importan `longform_visual` ni leen `LONGFORM_VISUAL_OPTIN`.
- `LongformVisualConfig().enabled is False`.

Además se ejecutaron los tests de shorts (Ken Burns, renderer, validación,
publicación atómica) sin regresiones.

## 11. Tests ejecutados y resultados

| Comando | Resultado real |
|---|---|
| `pytest tests/test_longform_visual_optin.py -q` | **25 passed** in 2.29s |
| `pytest "tests/test_media_fetcher.py::TestSceneRangesSync::test_media_tipo_synced_after_fetch" -q` | **1 passed** in 1.20s (antes colgaba por `local_sd` real) |
| `pytest tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py tests/test_stable_horde_provider.py -q` | **15 passed** in 1.14s |
| `pytest tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py tests/test_media_budget_degrade.py tests/test_config_bridge_canonical.py tests/test_scene_ranges.py tests/test_scene_timing.py -q` | **91 passed** in 5.77s |
| `pytest tests/test_checkpoint_resume.py tests/test_full_pipeline_worker_regressions.py tests/test_full_pipeline_worker_upload_only.py tests/test_orchestrator.py tests/test_timing_persistence.py tests/test_collect_timing.py -q` | **35 passed** in 13.44s |
| `pytest tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py` + módulos P01–P05 (ver nota) | **254 passed, 1 skipped** in 17.83s |
| Suite segura P01.1 + P01.2 (34 módulos, incluido el test antes peligroso) | **590 passed, 1 skipped** in 29.13s |
| `python3 scripts/check_operational_hardcodes.py` | `Operational hardcode gate: 0 finding(s)` (exit 0) |

Nota de la fila 254: módulos exactos
`tests/test_video_editor.py tests/test_shorts.py tests/test_shorts_atomic_publish.py
tests/test_p01_semantic_retrieval.py tests/test_p02_visual_intelligence.py
tests/test_p03_benchmark.py tests/test_p04_source_fallback.py
tests/test_p05_integrated_selection.py`.

### Test peligroso corregido

`tests/test_media_fetcher.py::TestSceneRangesSync::test_media_tipo_synced_after_fetch`:

- se fijó `ai_image_primary=False`, `ai_image_fallback=False`,
  `ai_max_per_video=0` en su `MEDIA_STRATEGY`;
- se añadieron guardias que lanzan `AssertionError` si el test llega a
  `_try_ai_image_chain` o `_try_pollo_scene`;
- el tier de stock sigue mockeado, por lo que el test valida el comportamiento
  sin inferencia real.

No se cambió lógica productiva para satisfacer el test.

### Suite completa `tests/ -q`

**NOT_RUN.** No se puede garantizar que toda la suite sea libre de efectos
externos: incluye tests de workers distribuidos (`test_dist_*`) que lanzan
subprocesos, scripts de política de publicación y auditorías de egress que
invocan procesos. Se usó la selección segura de P01.1 ampliada (590 tests) y se
documentan las exclusiones. No se declara PASS para lo no ejecutado.

### Re-verificación idempotente (2026-11-23)

Se repitió la comprobación sin cambios de código: **25 passed**
(`tests/test_longform_visual_optin.py`), **15 passed** (shorts Ken Burns,
renderer y `stable_horde`), **1 passed** (test de MediaFetcher aislado, antes
peligroso), **91 passed** (MediaFetcher/config/escenas) y hardcode gate con
**0 findings**. Worktree limpio; `git diff --check` sin errores. Sin cambios
funcionales ni activación de funcionalidades futuras.

## 12. Diff y archivos modificados

Commit `b824ec07` (`feat: aislamiento opt-in y snapshot visual por generación long-form`):

```text
 api/services/full_pipeline_worker.py |  41 +++
 docs/P01_1_visual_baseline.md        |  17 +-
 orchestrator.py                      |   9 +-
 pipeline/longform_visual/__init__.py |  56 ++++
 pipeline/longform_visual/config.py   | 122 ++++++++
 pipeline/longform_visual/contract.py | 250 +++++++++++++++
 pipeline/longform_visual/snapshot.py | 341 ++++++++++++++++++++
 pipeline/media_fetcher.py            |  46 +++
 tests/test_longform_visual_optin.py  | 592 +++++++++++++++++++++++++++++++++++
 tests/test_media_fetcher.py          |  25 +-
 10 files changed, 1485 insertions(+), 14 deletions(-)
```

Los commits documentales de cierre añaden este archivo y una corrección de
supuestos en `docs/P01_1_visual_baseline.md`; no tocan código ni tests.

## 13. Notas de decisión

1. **No reutilizar flags existentes.** Se creó un flag maestro propio,
   desactivado por defecto, en vez de combinar `MEDIA_SELECTOR`/P02/P04/P05.
2. **Entorno con doble llave.** `LONGFORM_VISUAL_OPTIN` no basta: exige job id y
   allowlist. Esto cumple "sin habilitación automática por mera presencia".
3. **Snapshot en el worker, antes de `apply_test_profile`.** Así una mutación
   global de test mode no altera el snapshot visual.
4. **Solo se persiste si está enabled.** Minimiza escrituras y mantiene intactas
   las generaciones legacy.
5. **Reanudación sin snapshot no se auto-activa.** Evita cambiar el modo de una
   generación ya iniciada.
6. **Contrato aditivo.** Se adjunta como `scene["visual_contract"]`; el
   renderizador y el selector lo ignoran. No se renombró ningún campo legacy.
7. **Corrección documental P01.1.** Se reordenaron las descripciones oficiales
   AC-P01-01..05/09 conservando hallazgos y estados PARTIAL.

## 14. Riesgos pendientes

1. **Cableado in-process:** otros llamadores de `PipelineOrchestrator` no crean
   snapshot. Es seguro (legacy), pero el opt-in no aplica ahí; documentado.
2. **Contrato fail-open:** si una escena legacy no tiene tiempos válidos, se
   registra el error y no se adjuntan contratos, pero la generación continúa con
   el selector legacy. Es intencional para no romper producción.
3. **Tolerancia temporal:** se reutiliza 0.15 s; si un canal configura otra
   `SCENE_SYNC_TOLERANCE_SEC`, el snapshot la respeta.
4. **`test_dist_*` y suite completa:** no ejecutados; requieren revisión aparte
   de efectos externos.
5. **Campos sensibles en `MEDIA_STRATEGY`:** se eliminan del snapshot; si una
   fase futura necesita una credencial, debe leerla del entorno, no del snapshot.

## 15. Reversibilidad y procedimiento de desactivación

- **Desactivar para generaciones futuras:** quitar
  `MEDIA_STRATEGY["longform_visual_optin"]` o ponerlo en `False`; alternativa
  inmediata: `LONGFORM_VISUAL_OPTIN=false` (kill-switch, tiene prioridad).
- **Sin reiniciar generaciones en curso:** el snapshot ya resuelto manda.
- **Reanudaciones:** usan el snapshot persistido; no se re-resuelve el flag.
- **Rollback de código:** eliminar el argumento `visual_snapshot` y el bloque de
  contrato deja la ruta legacy exacta; al ser parámetros opcionales con default
  `None`, el resto de llamadores no cambia.
- **Sin migración inversa:** no hay cambios de schema; la clave de checkpoint es
  aditiva y se ignora si el código no la lee.

## 16. Matriz de aceptación P01.2

> La numeración oficial de AC-P01-06..08 se recibió en P01.3. Esta tabla se
> corrigió para alinearla, conservando toda la evidencia y los tests originales.

| Criterio | Qué exige | Evidencia | Estado |
|---|---|---|---|
| **AC-P01-06** | Aislamiento explícito y reversible: opt-in OFF por defecto, sin propagación a shorts, snapshot inmutable por generación, reanudación coherente, contrato tipado/serializable, sin activar P02–P05 | §3-§8, §15; `pipeline/longform_visual/{config,snapshot,contract}.py`; tests `test_default_disabled`, `test_env_activation_requires_job_scope`, `test_snapshot_is_immutable_and_integrity_checked`, `test_checkpoint_helpers_persist_and_restore_snapshot`, `test_resume_restores_snapshot_and_never_retro_enables` | **VERIFIED** (worker subprocess; límite in-process documentado en §7/§14) |
| **AC-P01-07** | Equivalencia legacy con opt-in OFF: mismo punto de entrada, orden de proveedores/fallbacks, escenas, timestamps, IDs y entradas del renderizador; sin LLM/IA/Pollo adicionales | §9; `test_legacy_off_path_is_equivalent`, `test_media_fetcher.py`, `test_scene_timing.py`, `test_scene_ranges.py` | **VERIFIED** |
| **AC-P01-08** | Shorts intactos: no adoptan contrato ni flag, sin cambios de duración/zoompan/timestamps/publicación/upload ni defaults | §10; `test_shorts_do_not_adopt_longform_contract`, `test_shorts_kenburns_duration.py`, `test_shorts_renderer_regression.py`, `test_shorts_atomic_publish.py`; `git diff` sin archivos de shorts | **VERIFIED** |

## 17. Cierre

- Código funcional nuevo: sí (frontera P01.2), sin activar ninguna capacidad
  futura.
- Defaults contractuales intactos: `MEDIA_SELECTOR=legacy`,
  `P02_VISUAL_MODE=off`, `P04_SOURCE_ROUTER=0`, `P05_INTEGRATED=0`.
- Shorts: sin cambios.
- Tests relevantes: verdes.
- Hardcode gate: 0 findings.
- **P01.2 READY** con el límite explícito del cableado in-process (§7, §14).
- No se declara terminada P01 ni se inicia P01.3.
