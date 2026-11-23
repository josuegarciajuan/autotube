# P01.3 — Auditoría final bloqueante y compatibilidad

> Comprobación final de P01 (P01.1 + P01.2). No implementa P02, no activa
> experimentos, no despliega y no declara cerrada la fase. Decisión final:
> **P01_3_READY_FOR_CLOSURE = YES** (sujeta al supervisor).

## 1. Identificación

| Campo | Valor |
|---|---|
| Plan | `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6` |
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| HEAD inicial de P01.3 | `2150b259fdacf9b9e1aee9358c6b667b26926d6c` |
| Baseline P01.2 | `297b82d4ffe0969a655c61b1ea840cb73ccd3bc6` |
| Worktree | `/root/.opencode-worktrees/autotube/20261122033558-autotube-plan-e576b0f8` |
| Estado inicial | limpio (`git status --short` vacío, `git diff --check` vacío) |

No se accedió al repositorio principal ni a rutas externas. No se ejecutaron
generaciones, proveedores, publicaciones, deploys ni workers de producción.

## 2. Commits auditados

| Commit | Fase | Contenido |
|---|---|---|
| `297b82d4` | P01.1 | `docs/P01_1_visual_baseline.md` |
| `b824ec07` | P01.2 | Código + tests del aislamiento long-form (10 archivos) |
| `6da41cd2` | P01.2 | `docs/P01_2_longform_isolation.md` |
| `6a3b5765` | P01.2 | Corrección de numeración AC en P01.1 |
| `8005eff2` | P01.2 | Precisión del cierre documental |
| `2150b259` | P01.2 | Nota de re-verificación idempotente |

P01.3 añade este documento, una nota de referencias en P01.1, la corrección de
la matriz AC de P01.2 y un test determinista de persistencia durable.

## 3. Matriz de aceptación P01

| Criterio | Estado | Evidencia |
|---|---|---|
| **AC-P01-01** Fallbacks y punto de entrada | **PASS** | `pipeline/media_fetcher.py` (`_fetch_with_ai_tiers` :2565, `_try_video_providers` :2841, `_try_all_video_providers` :2940, `_interleaved_providers` :5005); `orchestrator.phase_media` :2029 → `fetch_for_script` :2100; tiers documentados en P01.1 §2 |
| **AC-P01-02** Comparación legacy vs global | **PASS** | `_fetch_asset_exhaustive` :4232 despacha `legacy` o `semantic`; `_fetch_asset_semantic` :4691; P01.1 §3.1 afirma explícitamente que legacy es secuencial y no una selección global |
| **AC-P01-03** Paneo y activación | **PASS** | `VideoEditor._image_clip_for_block` :2244, `_single_ken_burns_clip` :2381, `_select_ken_burns_profile` :2494; long-form lo usa; shorts usan su propio `zoompan` (`pipeline/shorts_media.py:1675-1689`) |
| **AC-P01-04** Generadores gratuitos | **PARTIAL** | `local_sd` y `stable_horde` localizados y clasificados en P01.1 §5; deps/pesos presentes pero sin generación completa aquí; operatividad externa no exigida para la activación |
| **AC-P01-05** Pollo AI | **PARTIAL** | Adaptador/worker/timeouts/gates y riesgos en P01.1 §6; coste/cuota no verificados; no se invocó |
| **AC-P01-06** Aislamiento explícito y reversible | **PASS** | §5 de este documento; `pipeline/longform_visual/`; tests de la suite P01.2 (26 tests) |
| **AC-P01-07** Equivalencia legacy | **PASS** | §6; `test_legacy_off_path_is_equivalent` + regresiones de MediaFetcher/escenas |
| **AC-P01-08** Shorts intactos | **PASS** | §7; ausencia de imports/flag en rutas de shorts + tests de regresión |
| **AC-P01-09** Evidencia y decisiones | **PASS** | P01.1 §8/§11/§13; tests y exclusiones registrados; investigación reproducible; referencias por función y snapshot |

## 4. Auditoría P01.1 (investigación)

- **AC-P01-01:** el orden real (tiers + ladder de vídeo + dos pasadas de imagen)
  está documentado y es coherente con el código actual. El punto de entrada
  long-form es `orchestrator.phase_media` → `MediaFetcher.fetch_for_script`.
- **AC-P01-02:** el documento no afirma optimalidad global para `legacy`;
  describe el primer éxito por página/proveedor y reserva el pool global para
  `semantic`. Los presupuestos del modo semántico están en
  `config/defaults.py:497-506`.
- **AC-P01-03:** Ken Burns está implementado en `VideoEditor` con `make_frame`,
  perfiles y factores; long-form lo usa. `VideoEditor._compute_block_ranges`
  sigue intacto en P01.2/P01.3.
- **AC-P01-04:** `local_sd`/`stable_horde` figuran como **PARTIAL**, no como
  servicios operativos. No se descargaron modelos ni se hicieron llamadas.
- **AC-P01-05:** Pollo AI figura como **PARTIAL**; se documentan gates
  (`ai_image_fallback` + `ai_max_per_video`), timeout 420 s, reintentos TLS,
  caché y dependencia externa; coste/cuota quedan como incertidumbre.
- **AC-P01-09:** baseline de tests, gate de hardcodes, exclusiones y supuestos
  están registrados. Los números de línea de P01.1 llevan una nota de offset
  (referencia estable = nombre de función).

## 5. AC-P01-06 — Aislamiento explícito y reversible

Verificado directamente en código y tests:

1. **OFF por defecto:** `resolve_longform_visual_config({}, env={})` devuelve
   `enabled=False`; `build_visual_snapshot(..., env={}).enabled` es `False`.
2. **Opt-in explícito:** clave `longform_visual_optin` (config de canal) o
   `LONGFORM_VISUAL_OPTIN` **con** job en `LONGFORM_VISUAL_JOB_IDS`. Un valor
   no reconocido o sin allowlist no activa nada.
3. **Shorts:** `pipeline/shorts_media.py`, `pipeline/shorts_renderer.py`,
   `api/services/shorts_worker.py` y `api/services/shorts_scheduler.py` no
   importan `longform_visual` ni leen el flag.
4. **Defaults compartidos intactos:** `MEDIA_SELECTOR=legacy`,
   `P02_VISUAL_MODE=off`, `P04_SOURCE_ROUTER=0`, `P05_INTEGRATED=0` resueltos
   con env vacío; `config/defaults.py` no cambió.
5. **Aislamiento entre generaciones:** snapshots independientes; mutar el config
   de origen no altera el snapshot previo (`test_snapshots_do_not_contaminate_each_other`).
6. **Configuración fijada por generación:** el worker resuelve el snapshot antes
   de `apply_test_profile` y lo pasa al orquestador.
7. **Reanudación:** `visual_snapshot` se guarda en `videos.checkpoint_data` con
   `_save_checkpoint` y se restaura con `_load_checkpoint`; el test
   `test_checkpoint_helpers_persist_and_restore_snapshot` ejercita el round-trip
   JSON real de los helpers. Una reanudación sin snapshot no se auto-activa.
8. **Desactivación:** `LONGFORM_VISUAL_OPTIN=false` actúa como kill-switch y no
   modifica generaciones ya iniciadas (snapshot persistido).
9. **Contrato:** `VisualSceneContract` tipado, validado y serializable.
10. **P02–P05 no se ejecutan:** el snapshot solo registra sus flags; no se
    invoca el selector visual, ni el router P04, ni P05. El test de defaults
    verifica `legacy/off/0/0`.

**Límite documentado:** el snapshot se cablea en el worker subprocess long-form
(ruta de producción). Los llamadores *in-process* legacy no crean snapshot y
permanecen en la ruta legacy. No bloquea AC-P01-06 porque el alcance exigido es
el aislamiento long-form y la alternativa es segura (legacy).

**Precedencia:** `get_channel_config` aplica defaults → Python del canal → DB.
`test_snapshot_captures_merged_config_precedence` verifica que DB gana en campos
de nivel superior y que una clave explícita de `MEDIA_STRATEGY` del Python del
canal conserva su autoridad (semántica existente de `_merge_policy_dict`).

## 6. AC-P01-07 — Equivalencia legacy

`test_legacy_off_path_is_equivalent` ejecuta el mismo `fetch_for_script` con y
sin un snapshot deshabilitado, mockeando el tier de stock y prohibiendo IA/Pollo/
LLM:

- mismos argumentos de búsqueda por escena (`query_pool`, `want_video`,
  `target_dur`, `force_images`);
- mismos assets y rutas;
- sin contratos adjuntos ni snapshot activo;
- sin llamadas adicionales a IA/Pollo/LLM (aserción que falla si ocurren).

Además:

- `git diff 297b82d4..HEAD -- pipeline/video_editor.py` está vacío;
- `pipeline/media_fetcher.py` solo añade el bloque opt-in (sin tocar tiers,
  orden de proveedores, paginación ni fallbacks);
- `test_scene_timing.py` y `test_scene_ranges.py` pasan (timestamps/orden);
- los IDs legacy (`media_request_id`) no se reescriben; el contrato solo los lee.

## 7. AC-P01-08 — Shorts intactos

- `git diff --name-only 297b82d4..HEAD` no incluye archivos de shorts, TTS,
  render compartido, scheduling, upload ni SuperServer.
- `ShortsRenderer.render` y `render_short_hybrid` no aceptan `visual_snapshot`.
- `test_shorts_do_not_adopt_longform_contract` comprueba ausencia de imports y
  de lectura del flag.
- Regresiones verdes: `test_shorts_kenburns_duration.py`,
  `test_shorts_renderer_regression.py`, `test_shorts.py`,
  `test_shorts_atomic_publish.py`.

## 8. Auditoría del contrato visual

`pipeline/longform_visual/contract.py`:

- Campos: `parent_block_id`, `fragment_id`, `narrative_fragment`, `start_time`,
  `end_time`, `duration`, `search_context`, `media_type`, `media_request_id`.
- Validación: IDs no vacíos, `start_time >= 0`, `end_time > start_time`,
  `duration > 0`, coherencia con tolerancia 0.15 s, unicidad de
  `media_request_id`.
- Serialización: `to_dict`/`from_dict` con rechazo de payload inválido.
- Compatibilidad legacy: acepta `start`/`end` o `start_ms`/`end_ms` y
  `media_tipo` (`imagen`/`video`/placeholder).
- No crea subescenas ni cambia la segmentación; solo adjunta metadatos cuando
  el opt-in está activo.

## 9. Inventario de pruebas ejecutadas en P01.3

| Comando | Resultado real |
|---|---|
| `pytest tests/test_longform_visual_optin.py -q` | **26 passed** in 2.73s |
| `pytest tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py tests/test_stable_horde_provider.py -q` | **15 passed** in 1.44s |
| Test peligroso (aislado) | **1 passed** in 1.01s |
| MediaFetcher + config + escenas | **91 passed** in 12.14s |
| Worker/checkpoint/orquestador | **35 passed** in 12.96s |
| VideoEditor + shorts + P01–P05 | **254 passed, 1 skipped** in 22.05s |
| Suite segura ampliada (34 módulos) | **593 passed, 1 skipped** in 33.91s |
| `scripts/check_operational_hardcodes.py` | **0 finding(s)** |
| `git diff --check` | limpio |

El test peligroso
`tests/test_media_fetcher.py::TestSceneRangesSync::test_media_tipo_synced_after_fetch`
está aislado con `ai_image_primary=False`, `ai_image_fallback=False`,
`ai_max_per_video=0` y aserciones que fallan si se invoca
`_try_ai_image_chain` o `_try_pollo_scene`. No se declara PASS de ningún test
no ejecutado.

## 10. Gates de seguridad, secretos y hardcodes

- Hardcode gate: **0 findings**.
- Diff de P01.2 sin claves/secretos reales; el snapshot elimina claves con
  pinta de credencial.
- Sin cambios en `config/defaults.py` ni `config/settings.py`.
- Sin slugs/IDs de canal nuevos en código funcional (las coincidencias de
  `canal[0-9]` en `orchestrator.py` son comentarios preexistentes).
- Sin cambios en `frontend/` ni `.josuecode/ui.json`.
- Sin cambios en scheduling, publicación, upload, SuperServer ni shorts.

## 11. Exclusiones y limitaciones

- `pytest tests/ -q` completo: **NOT_RUN**. La suite contiene tests de workers
  distribuidos (`test_dist_*`) que lanzan subprocesos, scripts de publicación y
  auditorías de egress. No se puede garantizar ausencia de efectos externos en
  este entorno; se usó la selección segura y no se declara PASS.
- Operatividad real de `local_sd`/`stable_horde` y costes/cuotas de Pollo AI:
  **PARTIAL**, no verificados externamente y no exigidos para la activación.
- Llamadores *in-process* de `PipelineOrchestrator`: no crean snapshot; ruta
  legacy segura.

## 12. Riesgos pendientes

1. Activación futura del opt-in solo está cableada en el worker subprocess.
2. El contrato es fail-open ante escenas legacy sin tiempos válidos (no rompe
   la generación, pero no adjunta contratos).
3. La suite completa queda fuera de esta auditoría por riesgo de efectos
   externos.
4. `pollo_ai_enabled` sigue siendo una clave sin consumidores (hallazgo P01.1,
   no corregido para no ampliar alcance).

## 13. Cambios realizados en P01.3

- `docs/P01_3_final_verification.md`: este informe.
- `docs/P01_1_visual_baseline.md`: nota de offset de líneas (sin cambiar
  hallazgos).
- `docs/P01_2_longform_isolation.md`: alineación de la matriz AC-P01-06..08 con
  la numeración oficial de P01.3.
- `tests/test_longform_visual_optin.py`: test determinista del round-trip durable
  `checkpoint_data` (`_save_checkpoint` → `_load_checkpoint` → restauración).

No hay cambios funcionales en P01.3.

## 14. Decisión técnica

Todos los criterios esenciales de P01 están acreditados. AC-P01-04 y AC-P01-05
permanecen **PARTIAL** por disponibilidad/coste externos no verificados, lo cual
era el requisito explícito de P01 (identificar y documentar la limitación), no
un bloqueo. No hay regresiones conocidas en legacy ni en shorts.

```text
P01_3_READY_FOR_CLOSURE: YES
```
