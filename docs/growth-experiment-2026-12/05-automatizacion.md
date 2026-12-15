# 05 — Automatización del experimento (controlador autónomo)

> **Alcance EXCLUSIVO: canal2, canal3, canal4 y canal5.** El controlador comprueba la
> pertenencia a la lista cerrada (`config/growth_experiment.py`) antes de actuar. Un
> canal creado después **no participa**: no recibe bonus, no entra en métricas y no se
> ve afectado. Los canales nuevos requieren su propia estrategia.

Este documento describe cómo el experimento se aplica solo, sin intervención manual.
El contrato funcional (fases, gates, objetivos) está en [00-ficha](00-ficha-experimento.md)
y [02-registro-intervenciones](02-registro-intervenciones.md).

## 1. Componentes

| Componente | Ruta | Función |
|---|---|---|
| Declaración del experimento | `config/growth_experiment.py` | Lista cerrada de participantes, constantes, gates, kill-switch |
| Controlador | `api/services/growth_controller.py` | Fase, baseline, gates, cadencia diaria, YPP, estado, intervenciones S2–S3 |
| Tablero semanal | `api/services/growth_weekly.py` | `GET /api/growth-experiment/dashboard` + `scripts/growth_experiment_weekly.py`; loop lunes `growth_experiment_weekly` (0 cuota, fail-open) |
| Loop en la API | `api/main.py` → `growth_experiment_tick` | Ejecuta `run_tick` cada 30 min (0 cuota) |
| Studio stats | `pipeline/yt_studio_stats.py` | Lee horas YPP públicas y suscriptores de YouTube Studio (Playwright; fail-open sin pisar dato previo); fase `studio` de «Recolectar stats» |
| API | `api/routers/growth_experiment.py` | `/api/growth-experiment/{status,tick,ypp,phase,dashboard,interventions,studio-stats}` |
| CLI | `scripts/growth_experiment_control.py` | `--status` (con `status_source`: `env\|api\|dropin\|local`), `--tick [--apply]`, `--set-ypp`, `--phase` |
| CLI semanal | `scripts/growth_experiment_weekly.py` | `--json`, `--end`, `--write`, `--update-doc` |
| CLI Studio | `scripts/collect_yt_studio_stats.py`, `scripts/ypp_hours_compare.py` | Lectura/persistencia de Studio y comparativa Analytics vs Studio |
| Sellado del inicio | `scripts/growth_experiment_start.py` | Registra `growth_experiment_started_at` (idempotente) |
| Baseline reproducible | `scripts/growth_experiment_baseline.py` | Informe de partida (solo lectura) |

## 2. Estado persistido

`system_state["growth_experiment_state_v1"]` guarda:

- `started_at`, `phase`, `phase_since`, `phase_override`, `last_tick`, `completed`.
- `baseline` por canal (medianas de impresiones/CTR de largos, vistas y subs/1.000 de
  shorts de los 28 días previos) y `override_baseline` (cadencia base capturada).
- `channels` por canal: bonus activo por formato, último gate, ventanas de revocación,
  fechas de concesión/retiro.
- `ypp` por canal (horas confirmadas, `source` = `studio` o `manual`,
  `checked_at`, `available`, `reason`, `subscribers`). La última lectura cruda de
  Studio vive en `system_state['studio_stats_<slug>']` (frescura 14 d).
- `actions` (una por fase+canal+acción) e `interventions` (bitácora).

## 3. Fases automáticas

Se calculan desde `growth_experiment_started_at` (sellado: 2026-12-11T10:19:38Z):

| Fase | Días | Qué hace el controlador |
|---|---|---|
| `S1` | 0–6 | Captura baseline y `override_baseline`. No concede bonus. |
| `S2_S3` | 7–20 | Siembra temas de canal2 desde sus shorts ganadores (`topic_demand_candidates`, etiqueta `shorts_winner`). Registra packaging/duración ya activos en canal3–canal5. Sin bonus. |
| `S4_S6` | 21–48 | Evalúa gates cada tick y concede/retira bonus por formato y canal. |
| `S7_S8` | 49–59 | Congela bonus (no concede nuevos), mantiene los concedidos y genera `phase_summary`. |
| `DONE` | ≥60 | Retira todos los bonus, restaura la cadencia base y marca el experimento completado. |

`phase_override` permite forzar una fase (`--phase`) o volver al cálculo automático
(`--phase auto`).

## 4. El +15 % como días de bonus

Los overrides de cadencia son enteros, así que el bonus se aplica por días, no con
decimales:

| Formato | Días (Madrid) | Efecto semanal |
|---|---|---|
| Largos | martes y viernes | +2 largos/semana |
| Shorts | lunes, miércoles y sábado | +3 shorts/semana |

Cada tick escribe la cadencia del día con `apply_publish_override` **solo si difiere**
del objetivo: `override_baseline + bonus_del_día`. Fuera de los días de bonus, en fases
sin bonus o con el experimento desactivado, se restaura exactamente `override_baseline`.

> **Nota operativa:** mientras el experimento esté activo, un cambio manual de cadencia
> hecho desde el panel para un canal participante se revierte en el siguiente tick
> (≤30 min). Es el precio de que la cadencia sea determinista. El kill-switch lo detiene.

## 5. Gates (cuándo se concede y cuándo se retira)

Cohortes de 7 días (vídeos publicados hace 8–14 días):

- **Largos:** mediana de impresiones ≥ +15 % sobre baseline; horas por largo no empeoran;
  CTR y retención no caen más del 10 %. **Suelo absoluto** además del +15 %:
  `LONGFORM_BONUS_GATES["impressions_median_7d_min_abs"]=50` y
  `views_median_7d_min_delta_abs=2` (evita que una mediana de 9 impresiones como la de
  canal2 dispare el gate; no bloquea canal3/5).
- **Shorts:** mediana de vistas ≥ +15 %; suscriptores por 1.000 vistas no empeoran;
  duración media vista estable o creciente. **Suelo absoluto:**
  `SHORTS_BONUS_GATES["impressions_median_7d_min_abs"]=15` y
  `views_median_7d_min_delta_abs=15`.
- **Muestra mínima:** menos de 3 piezas → `sin_muestra` y **no se concede** (fail-closed).
- **Cohorte:** los gates y los informes solo cuentan `experiment_cohort='experiment'`;
  lo ya generado queda como `legacy` (se sube, no puntúa en gates).
- **Drenaje activo:** si `system_state["short_drain_mode"]=="true"` NO se concede bonus
  de shorts (el gate queda con `reason="short_drain_mode_activo"`).
- **Retirada:** caída ≥15 % del KPI principal en **dos ventanas consecutivas**; solo se
  retira el bonus, la cadencia base continúa.
- **Frescura del tick:** `status()` expone `last_tick`, `tick_age_min` y `tick_stale`
  (umbral `GROWTH_EXPERIMENT_TICK_STALE_MIN`, default 120 min). Si un tick detecta
  atraso, emite la alerta `growth_experiment_tick_stale`.

## 6. Kill-switches

| Variable | Efecto |
|---|---|
| `GROWTH_EXPERIMENT_ENABLED=0` | El controlador no aplica nada; si había bonus, restaura la cadencia base |
| `GROWTH_EXPERIMENT_LOOP_ENABLED=0` | No arranca el loop (sigue disponible la API y el CLI) |
| `GROWTH_EXPERIMENT_TICK_SEC` | Intervalo del loop (default 1800 s, mínimo 60) |
| `GROWTH_EXPERIMENT_TICK_STALE_MIN` | Umbral de atraso (`tick_stale` + alerta `growth_experiment_tick_stale`, default 120 min) |
| `GROWTH_EXPERIMENT_WEEKLY_ENABLED=0` | Desactiva el loop semanal de los lunes (API/CLI siguen disponibles) |
| `STUDIO_STATS_STALE_DAYS` / `STUDIO_STATS_TIMEOUT_S` | Frescura (14 d) y timeout (30 s) de la lectura de Studio |
| `NICHE_SEMANTIC_GUARD_ENABLED=0` | Desactiva la guardia semántica fail-closed de canal2–5 (no recomendado) |
| `GROWTH_INTERVENTION_I06_ENABLED=0` / `GROWTH_INTERVENTION_I12_ENABLED=0` | Desactivan siembra `shorts_winner` / asociación `experiment_cluster_id` |

Ambas variables viven en el drop-in
`/etc/systemd/system/autotube-panel.service.d/30-growth-experiment.conf`. Cambiarlas
requiere `daemon-reload` + reinicio del servicio.

## 7. Operación diaria

```bash
# Estado (solo lectura; consulta la API de producción si el env no está en el shell
# y reporta status_source: env | api | dropin | local)
python3 scripts/growth_experiment_control.py --status

# Simulación sin escribir
python3 scripts/growth_experiment_control.py --tick

# Aplicar ahora (normalmente lo hace el loop cada 30 min)
python3 scripts/growth_experiment_control.py --tick --apply

# Horas YPP: lectura real desde YouTube Studio (lo normal es «Recolectar stats»)
python3 scripts/collect_yt_studio_stats.py --canal canal2          # dry-run
python3 scripts/collect_yt_studio_stats.py --canal canal2 --apply  # persiste
python3 scripts/ypp_hours_compare.py --json                        # Analytics vs Studio

# Setter manual de override si hiciera falta (por canal)
python3 scripts/growth_experiment_control.py --set-ypp canal3=520

# Forzar fase o volver al cálculo automático
python3 scripts/growth_experiment_control.py --phase S4_S6
python3 scripts/growth_experiment_control.py --phase auto
```

Equivalentes por API: `GET /api/growth-experiment/status`,
`POST /api/growth-experiment/tick`, `POST /api/growth-experiment/ypp`,
`POST /api/growth-experiment/phase`, `GET /api/growth-experiment/studio-stats`,
`GET /api/growth-experiment/interventions`.

## 8. Límites conocidos

- Las horas YPP **no** se obtienen de Analytics: se leen de YouTube Studio con la
  fase `studio` de «Recolectar stats» o `collect_yt_studio_stats.py` (`source='studio'`,
  frescura 14 d; ver [06-studio-stats](06-studio-stats.md)). `--set-ypp` queda como
  override manual. Si Studio falla o no hay lectura reciente, la proyección devuelve
  «sin dato» y nunca se mezcla con la aproximación de Analytics. La lectura depende
  de los textos localizados de Studio y puede romperse si cambia el layout.
- Los gates usan cohortes pequeñas al principio (3–6 piezas por ventana); por eso exigen
  umbrales y no conceden sin muestra.
- El controlador **no** toca el perfil de pacing, la seguridad, el espaciado de subidas ni
  `content_safety`; solo escribe la cadencia diaria del canal vía `apply_publish_override`.
- La rotación circular sigue sumando su +1 largo aparte; el baseline se captura con
  `include_rotation=False` para no contarlo dos veces.
