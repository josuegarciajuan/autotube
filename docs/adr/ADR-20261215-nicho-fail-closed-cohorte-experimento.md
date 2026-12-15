# ADR-20261215 — Nicho fail-closed, cohorte experimento/legacy y YPP real desde Studio

- **Estado:** aceptado
- **Fecha:** 2026-12-15
- **Contexto:** experimento de crecimiento `growth-identidad-clusters-2026-12`
  (canal2–canal5), en curso desde 2026-12-11.

## Contexto

La auditoría de cierre de la fase S1 detectó dos problemas que invalidaban la
medición del experimento:

1. **Fuga de nicho.** El veto editorial heredado (`pipeline/niche_guard.py`)
   trocea las frases en tokens sueltos: un título con «psicología» pasaba como
   on-niche para canal5 aunque el tema fuera criminal o paranormal. Se observaron
   largos y shorts publicados o planificados fuera del núcleo declarado de cada
   canal (deriva temática), lo que contamina afinidad, CTR y horas.
2. **Contaminación de la cohorte.** Los vídeos/shorts generados antes de activar
   las reglas (o con la guardia todavía permisiva) comparten tablas y métricas con
   los producidos bajo el experimento; los gates y el informe los mezclaban,
   comparando material «legacy» con material experimental.
3. **Horas YPP sin fuente real.** Las horas de largos de Analytics son una
   aproximación y no equivalen a las horas públicas que computan para YPP. El
   registro manual (I-04) estaba vacío y la proyección de monetización no tenía
   dato fiable ni trazabilidad de origen.
4. **Salvaguardas de gates.** Un gate relativo (+15 %) podía dispararse con
   medianas mínimas (p. ej. 9 impresiones), el bonus de shorts no respetaba el
   drenaje activo y no había detección de tick atrasado.

## Decisión

1. **Guardia semántica de nicho fail-closed para participantes** (lista cerrada
   `config.growth_experiment.EXPERIMENT_SLUGS`). `pipeline/niche_semantic.py`
   clasifica con LLM contra la `EDITORIAL_IDENTITY` del canal
   (`on_niche` | `stretch` | `off_niche`). `off_niche`, `stretch` con
   `fit < NICHE_SEMANTIC_STRETCH_MIN_FIT` (0.5) y **cualquier fallo/timeout/JSON
   inválido** se rechazan (fail-closed). Los no participantes no se tocan
   (fail-open legacy). Resultados en caché persistente
   `niche_semantic_cache` por `(slug, sha1(texto normalizado))`. La decisión
   (`niche_pilar`, decisión semántica) se persiste en drafts, errores y
   diferidos (`videos`/`shorts`) y se integra en orquestador, shorts y sembrado.
   Purga de planificación no generada: `scripts/purge_off_niche_planned.py`
   (dry-run por defecto; `--apply`; nunca toca `awaiting_upload`/`ready`/
   `published` ni filas con archivo).
2. **Cohorte `experiment_cohort`** (`'experiment'` | `'legacy'` | `''`) en
   `videos` y `shorts` (migración v77), con backfill sellado de lo ya existente
   como `legacy`. Decisión operativa: **lo ya generado se mantiene y se sube
   (legacy, no puntúa en gates)**; los drafts/planificados aún no generados se
   pueden cancelar si están fuera de nicho. Gates e informes filtran solo
   `experiment_cohort='experiment'`.
3. **Suelos absolutos y salvaguardas de gates.** Además del +15 % relativo,
   medianas mínimas (`LONGFORM_BONUS_GATES.impressions_median_7d_min_abs=50`,
   `views_median_7d_min_delta_abs=2`; `SHORTS_BONUS_GATES` = 15/15). El bonus de
   shorts no se concede con `short_drain_mode` activo. El estado del controlador
   expone frescura (`last_tick`, `tick_age_min`, `tick_stale`,
   `GROWTH_EXPERIMENT_TICK_STALE_MIN`=120) y emite alerta
   `growth_experiment_tick_stale`. El CLI `--status` declara la fuente real
   (`env` | `api` | `dropin` | `local`).
4. **Tablero e informe semanal automáticos.** `api/services/growth_weekly.py`,
   `GET /api/growth-experiment/dashboard`, `scripts/growth_experiment_weekly.py`
   (`--write`/`--update-doc`) y loop lunes `growth_experiment_weekly` que genera
   `reports/growth-experiment-weekly-<YYYY-WW>.md` (0 cuota, fail-open,
   kill-switch `GROWTH_EXPERIMENT_WEEKLY_ENABLED=false`).
5. **Horas YPP reales desde YouTube Studio, etiquetadas por origen.**
   `pipeline/yt_studio_stats.py` lee horas públicas (12 meses) y suscriptores
   desde Studio vía Playwright con el perfil de navegador de la cuenta; los
   canales gestionados delegan en el gateway de egress. Se integra al final de
   «Recolectar stats» (`_collect_youtube_stats`, fase `studio`, `source='studio'`),
   persiste `system_state['studio_stats_<slug>']` y
   `growth_experiment_state_v1.ypp[slug]` (solo canal2-5), con frescura de 14
   días (`STUDIO_STATS_STALE_DAYS`). Si falla, no sobrescribe el último valor
   válido. `STATS_AUTO_COLLECT` sigue desactivado. El tablero y la proyección YPP
   usan **solo** horas con `source='studio'`; nunca se mezclan con la
   aproximación de Analytics (`long_hours_approx`, etiquetada como tal).
6. **Intervenciones S2–S3 declarativas** (`S2_S3_INTERVENTIONS` en
   `config/growth_experiment.py`, `GET /api/growth-experiment/interventions`):
   I-06 (siembra `shorts_winner` → orquestador) e I-12 (asociación
   `experiment_cluster_id`, migración v78) `auto`; I-09 `activa` (canal4 10–18
   min); I-07, I-08 e I-11 `manual` con procedimiento documentado.

## Alternativas consideradas

- **Ampliar la lista de palabras vetadas (`NICHE_BLOCKED_TOPICS`).** No escala:
  el problema es semántico (frase compuesta) y depende del contexto; ya había
  fallado por matching por prefijo.
- **Descartar todo lo ya generado.** Coste operativo alto (vídeos y shorts
  terminados) sin ganancia de medición: basta aislarlo en cohorte `legacy`.
- **Seguir con registro manual de horas YPP (`--set-ypp`).** Sin captura
  automática el dato queda vacío o desactualizado y no se puede proyectar; se
  mantiene como override manual, no como fuente principal.
- **Usar horas de Analytics como horas YPP.** No son la misma métrica (públicas
  de largos vs horas que computan en YPP, con ventana de 12 meses); mezclarlas
  daría una proyección optimista y no auditable.
- **Que un fallo del clasificador deje pasar el tema.** Es la vía por la que se
  coló la deriva en S1; fail-closed prefiere diferir/rechazar antes que publicar
  fuera de nicho.

## Consecuencias y riesgos

- **Coste LLM acotado con caché.** Cada texto nuevo se clasifica una vez por
  canal; los aciertos de caché son 0 coste. Los fallos de red/timeout
  **rechazan** temas (fail-closed) y pueden provocar diferidos o menos temas
  disponibles; es esperado y reintentable.
- **Dependencia de los selectores de YouTube Studio.** Playwright lee textos
  localizados (es/en) sobre la página de monetización/analítica; un cambio de
  layout o idioma hace fallar la lectura, que se reporta (`available=false` +
  `reason`) sin pisar el último dato válido. La frescura de 14 días marca
  `stale=true`.
- **Datos previos al backfill.** Lo anterior a la migración v77 es `legacy` y no
  entra en gates; las conclusiones del experimento se basan solo en cohorte
  `experiment`, con muestras iniciales pequeñas.
- **Fail-closed puede rechazar temas dudosos.** Se mitiga con
  `NICHE_SEMANTIC_STRETCH_MIN_FIT` y revisando diferidos; nunca abriendo el
  fallo por defecto.

## Kill-switches

| Variable | Efecto |
|---|---|
| `NICHE_SEMANTIC_GUARD_ENABLED=0` | Desactiva la guardia semántica (reabre la fuga de nicho; no recomendado) |
| `NICHE_SEMANTIC_STRETCH_MIN_FIT` | Umbral de `fit` para aceptar `stretch` (default 0.5) |
| `NICHE_SEMANTIC_TIMEOUT_SEC` | Timeout por clasificación LLM (default 20 s) |
| `GROWTH_INTERVENTION_I06_ENABLED=0` | Desactiva la siembra desde shorts ganadores |
| `GROWTH_INTERVENTION_I12_ENABLED=0` | Desactiva la asociación `experiment_cluster_id` |
| `GROWTH_EXPERIMENT_WEEKLY_ENABLED=0` | No ejecuta el loop semanal (API/CLI siguen) |
| `GROWTH_EXPERIMENT_TICK_STALE_MIN` | Umbral de atraso del tick (default 120 min) |
| `STUDIO_STATS_STALE_DAYS` / `STUDIO_STATS_TIMEOUT_S` | Frescura (14 d) y timeout (30 s) de la lectura Studio |

## Operación

- Seguimiento y comandos: `docs/growth-experiment-2026-12/03-seguimiento.md`.
- Automatización y gates: `docs/growth-experiment-2026-12/05-automatizacion.md`.
- Studio stats: `docs/growth-experiment-2026-12/06-studio-stats.md`.
- Registro de intervenciones: `docs/growth-experiment-2026-12/02-registro-intervenciones.md`.
- Implementación: `pipeline/niche_semantic.py`, `api/services/growth_controller.py`,
  `api/services/growth_weekly.py`, `pipeline/yt_studio_stats.py`,
  `scripts/purge_off_niche_planned.py`, `scripts/growth_experiment_weekly.py`,
  `scripts/collect_yt_studio_stats.py`, `scripts/ypp_hours_compare.py`.
