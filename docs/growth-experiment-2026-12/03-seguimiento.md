# 03 — Seguimiento

Cómo se mide el experimento mientras está en marcha. El objetivo es que cualquier
persona (o agente) pueda responder «¿cómo va?» sin reconstruir consultas.

- **Última revisión:** 2026-12-15
- **Estado:** en curso desde 2026-12-11 (fase S1). El tablero y el informe semanal
  son automáticos (ver §4 y [05-automatizacion](05-automatizacion.md)); las
  cifras por canal se escriben en la instantánea §2.2 a medida que se extraen.

## 1. Reglas de lectura

1. **Cohortes de edad equivalente.** Un vídeo se mide a 7 días con otros vídeos a 7
   días. Nunca se compara un vídeo de 3 días con uno de 30.
2. **Medianas por vídeo** para impresiones, vistas y minutos. La media la mueven uno
   o dos vídeos y no representa al canal.
3. **CTR ponderado por impresiones**, no media de CTRs.
4. **Cierre de ventana con 72 h de margen** por la latencia de la Reporting API
   (hasta 48 h). Se anota siempre la fecha de extracción.
5. **Las horas de largos son una aproximación de Analytics.** No son horas YPP. Se
   etiquetan como tales en todos los informes. Las **horas YPP** se leen de YouTube
   Studio (`source='studio'`, frescura 14 días; ver
   [06-studio-stats](06-studio-stats.md)) y nunca se mezclan con la aproximación;
   la proyección de monetización usa **solo** Studio provisto por
   `collect_yt_studio_stats.py` o la fase `studio` de «Recolectar stats».
6. **El CTR de shorts no se deriva de vistas/impresiones** y no se compara con el de
   largos.
7. **Nunca se agregan canales fuera de la lista cerrada.** Si una herramienta
   incluye «canales activos», se filtra a `canal2`, `canal3`, `canal4`, `canal5`
   antes de mirar el resultado.
8. **Cohorte `experiment_cohort`** (`experiment` | `legacy` | vacío). Los gates y
   las comparativas puntúan solo `experiment`; lo generado antes de la
   corrección (backfill v77) es `legacy`, se sube pero no puntúa. La instantánea
   muestra las métricas separadas `exp / legacy`.

## 2. Tablero mínimo por canal

### 2.1 Definición de campos

| Bloque | Campo | Definición operativa |
|---|---|---|
| Audiencia | Subs actuales | Snapshot de suscriptores del canal a la fecha de corte |
| Audiencia | Subs netos 28 d | Altas − bajas en la ventana de 28 días |
| Horas | Horas públicas de largos 28 d | Minutos vistos de largos / 60 (aproximación; Reporting API o Analytics según la fuente, se declara cuál) |
| Horas | Horas YPP confirmadas | Lectura real de YouTube Studio (`source='studio'`, frescura 14 d), registrada vía «Recolectar stats» o `collect_yt_studio_stats.py` (o `--set-ypp` manual); **no** Analytics |
| Horas | Fecha proyectada de monetización | Proyección con rango a partir de horas YPP **solo Studio**; marcada como estimación |
| Largos | Impresiones por vídeo a 7 d | Mediana de impresiones de la cohorte que cumple 7 días |
| Largos | Horas por vídeo a 7 d | Mediana de minutos / 60 de la misma cohorte |
| Largos | CTR ponderado | `Σ(impresiones × CTR) / Σ(impresiones)` |
| Largos | Retención | Retención media de la cohorte (o duración media vista / duración) |
| Shorts | Vistas por vídeo a 7 d | Mediana de vistas de la cohorte a 7 días |
| Shorts | Subs por 1.000 vistas | `subs ganados / vistas × 1.000` |
| Shorts | Duración media vista | Media de la cohorte, tendencia |
| Editorial | Afinidad temática | % de piezas del núcleo del canal sobre el total publicado |
| Editorial | Duplicados | Temas repetidos antes del cooldown de 45 días |
| Editorial | Rendimiento por cluster | Impresiones/vistas/horas del cluster frente a la mediana del canal |
| Riesgo | Strikes / eliminaciones / alertas | Conteo y fecha; cualquier valor > 0 bloquea bonus |

### 2.2 Instantánea por canal

Rellenar en cada revisión semanal. Los guiones largos son «pendiente de la primera
medición»; no son ceros. El bloque entre marcadores puede actualizarse con
`python3 scripts/growth_experiment_weekly.py --write --update-doc` (el loop
semanal escribe solo `reports/`, no modifica el doc).

**Automático:** `GET /api/growth-experiment/dashboard` y
`scripts/growth_experiment_weekly.py` producen el tablero JSON/Markdown; el loop
`growth_experiment_weekly` (cada lunes, 0 cuota, fail-open, kill-switch
`GROWTH_EXPERIMENT_WEEKLY_ENABLED=false`) escribe
`reports/growth-experiment-weekly-<YYYY-WW>.md` y su `.json`. Las métricas se
separan por cohorte `experiment`/`legacy` y el corte aplica 72 h.

<!-- WEEKLY_SNAPSHOT_START -->
| Campo | canal2 | canal3 | canal4 | canal5 |
|---|---|---|---|---|
| Subs actuales | — | — | — | — |
| Subs netos 7 d | — | — | — | — |
| Subs netos 28 d | — | — | — | — |
| Horas públicas largos 7 d (aprox. Analytics, no YPP) | — | — | — | — |
| Horas públicas largos 28 d (aprox. Analytics, no YPP) | — | — | — | — |
| Horas YPP confirmadas | sin registro | sin registro | sin registro | sin registro |
| Fecha proyectada monetización | pendiente | pendiente | pendiente | pendiente |
| Largos: impresiones/vídeo 7 d (exp / legacy) | — | — | — | — |
| Largos: CTR ponderado 7 d (exp / legacy) | — | — | — | — |
| Largos: retención 7 d (exp / legacy) | — | — | — | — |
| Shorts: vistas/vídeo 7 d (exp / legacy) | — | — | — | — |
| Shorts: subs/1.000 vistas 7 d (exp / legacy) | — | — | — | — |
| Afinidad temática (exp / legacy) | — | — | — | — |
| Duplicados (cooldown 45 d) | — | — | — | — |
| Cluster: mejor / peor | no disponible | no disponible | no disponible | no disponible |
| Riesgo: alertas abiertas | — | — | — | — |
| Riesgo: tick atrasado (`tick_stale` / `tick_age_min`) | — | — | — | — |
<!-- WEEKLY_SNAPSHOT_END -->

**Referencia de partida** (ventana 2026-11-11 → 2026-12-08): ver
[01-baseline](01-baseline.md). La instantánea no sustituye al baseline; se compara
contra él.

### 2.3 Estado de gates por canal

Se actualiza cuando cambia, no cada semana si no cambia.

| Canal | Gate común | Bonus largos | Bonus shorts | Bonus activo |
|---|---|---|---|---|
| canal2 | pendiente | pendiente (suelo 50 impr. / +2 vistas) | pendiente (suelo 15 impr. / +15 vistas) | no |
| canal3 | pendiente | pendiente | pendiente | no |
| canal4 | pendiente | pendiente | pendiente | no |
| canal5 | pendiente | pendiente (afinidad) | pendiente | no |

Suelos absolutos y bloqueo por `short_drain_mode`: ver [05-automatizacion §5](05-automatizacion.md#5-gates-cuándo-se-concede-y-cuándo-se-retira).
Si el tick está atrasado (`tick_stale`), tratar los gates como no superados hasta
reanudar el controlador.

## 3. Cadencia de informes

| Informe | Cuándo | Ventana | Contenido |
|---|---|---|---|
| **Semanal** | Cada lunes, con datos cerrados a 72 h antes | 7 d vs 7 d anteriores y vs baseline | Tablero §2.2, gates §2.3, incidencias |
| **A 7 días** | Con cada cohorte nueva | Cohorte de 7 d | Largos y shorts publicados esa semana |
| **A 28 días** | Semanas 4 y 8 | 28 d completos | Comparación formal contra baseline, por canal y conjunto |
| **Cierre** | Día 60 | 28 d + 60 d acumulados | [04-informe-final](04-informe-final.md) |

Cada informe semanal se anota con: fecha de corte, fecha de extracción, canal y
ventana. Si un dato no está disponible, se escribe «no disponible» y por qué; no se
deja en blanco ni se rellena con una estimación no declarada.

### Plantilla de nota semanal

```text
Semana:            S<N> (AAAA-MM-DD → AAAA-MM-DD)
Corte de datos:    AAAA-MM-DD (extraído AAAA-MM-DD)
Canales:           canal2, canal3, canal4, canal5

Por canal:
- Subs netos 7 d / 28 d:
- Horas largos 7 d / 28 d (aprox. Analytics):
- Largos: mediana impresiones 7 d, CTR pond., retención:
- Shorts: mediana vistas 7 d, subs/1.000, duración media:
- Afinidad temática / duplicados:
- Strikes / eliminaciones / alertas:
- Gate: cumple / no cumple / pendiente (motivo)

Conjunto:
- ¿Mejoran subs y horas a la vez? sí / no / mixto (detalle)
- Incidencias operativas (cola, cuota, drenaje):
- Decisión de la semana (mantener / suspender bonus / revertir):
```

## 4. Comandos de referencia

Los comandos de esta sección son **solo lectura** (0 cuota). Se usan como apoyo;
ninguna cifra entra en un gate sin comprobar la ventana y el filtro de canal.

```bash
# Baseline reproducible del experimento (solo lista cerrada, solo lectura)
python3 scripts/growth_experiment_baseline.py
python3 scripts/growth_experiment_baseline.py --end 2026-12-08 --days 28

# Informe de estado del experimento (28 días por defecto)
python3 scripts/experiment_report.py --days 28

# Análisis global reproducible: dos ventanas completas de 28 d, largos vs shorts
python3 scripts/global_growth_analysis.py
python3 scripts/global_growth_analysis.py --end 2026-12-08 --days 28

# Cohorte pre/post de un canal y formato (edad equivalente)
python3 scripts/growth_experiment_report.py --slug canal3 --format long \
  --a 2026-10-14:2026-11-10 --b 2026-11-11:2026-12-08

# Tablero e informe semanal (canal2-5, corte 72h, cohortes experiment/legacy)
python3 scripts/growth_experiment_weekly.py                 # Markdown stdout
python3 scripts/growth_experiment_weekly.py --json --end 2026-12-08
python3 scripts/growth_experiment_weekly.py --write         # reports/growth-experiment-weekly-AAAA-WWW.md (+json)
```

API: `GET /api/growth-experiment/dashboard` (mismo contenido JSON que el script),
`GET /api/growth-experiment/studio-stats` (última lectura Studio de canal2-5) y
`GET /api/growth-experiment/status` (incluye `tick_stale`, `tick_age_min` y
`ypp` por canal con `source`).
El loop `growth_experiment_weekly` lo ejecuta cada lunes (0 cuota, fail-open;
kill-switch `GROWTH_EXPERIMENT_WEEKLY_ENABLED=false`).

```bash
# Horas YPP reales desde YouTube Studio (solo lectura; --apply para persistir)
python3 scripts/collect_yt_studio_stats.py --canal canal2
# Comparativa Analytics (aprox.) vs Studio (horas YPP reales)
python3 scripts/ypp_hours_compare.py --json
# Diagnóstico de la guardia de nicho en planificación no generada (dry-run)
python3 scripts/purge_off_niche_planned.py
```

Advertencias de uso:

- `experiment_report.py` se escribió para el experimento de recuperación de alcance
  (`specs/experimento-recuperacion-alcance.md`). Sirve como referencia de lectura,
  pero sus umbrales y su narrativa **no** son los de este experimento.
- `global_growth_analysis.py` trabaja sobre «canales activos» y escribe en
  `reports/`. **Filtrar siempre a la lista cerrada** antes de usar sus agregados; si
  se crean canales nuevos, sus datos podrían entrar en el total y falsear la
  comparación.
- `growth_experiment_report.py` compara ventanas por canal y formato: es la
  herramienta natural para los gates, pero recuerda que reporta el CTR tal cual lo da
  la API y no lo reconstruye.

**No usar `scripts/freeze_pacing_for_experiment.py` en este experimento.** Ese script
escribe un perfil de pacing global en `system_state`, lo que afectaría también a
canales fuera de la lista cerrada y viola el invariante de no tocar el perfil
([00-ficha §9](00-ficha-experimento.md#9-invariantes-que-no-se-relajan)). Si hiciera
falta congelar algo, debe ser un flag local del experimento, no el perfil global.

## 5. Cuándo se actúa

| Señal | Acción |
|---|---|
| Gate superado en un canal | Activar +15 % de ese canal (anotar en la bitácora) |
| KPI del canal ≥ −15 % en 2 ventanas seguidas | Retirar solo los slots extra |
| Strike o eliminación | Suspender todo bonus del canal el mismo día; revisar causa |
| Cola de shorts desbordada con `short_drain_mode` | No conceder bonus de shorts; priorizar drenaje |
| Cuota agotada | Congelar bonus; no forzar subidas |
| Dato de gate no disponible | Tratar como gate no superado (fail-closed) |
| Canales nuevos aparecen en un agregado | Recalcular excluyéndolos antes de decidir |

## 6. Frescura

- La instantánea §2.2 se considera **obsoleta** si tiene más de 7 días sin
  actualizar durante el experimento.
- **Frescura de los datos:**
  - **Studio (YPP y suscriptores):** una lectura con `checked_at` de más de 14 días
    se marca `stale=true` (`STUDIO_STATS_STALE_DAYS`). Si Studio falla, el último
    valor válido se conserva y se reporta `available=false` + `reason`.
  - **Tick del controlador:** `status` expone `last_tick`, `tick_age_min` y
    `tick_stale` (umbral `GROWTH_EXPERIMENT_TICK_STALE_MIN`, default 120 min); un
    atraso emite la alerta `growth_experiment_tick_stale`.
  - **Tablero semanal:** corte a 72 h (`--end`); el loop semanal escribe un informe
    por semana ISO (`reports/growth-experiment-weekly-<YYYY-WW>.md`).
- El baseline de [01-baseline](01-baseline.md) **no caduca**: es una foto congelada.
- Si se corrige una cifra del baseline, se anota la corrección en
  [02-registro](02-registro-intervenciones.md) y se mantiene el valor original
  visible con la nota.
