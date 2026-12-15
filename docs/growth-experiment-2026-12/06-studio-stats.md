# Lectura de YouTube Studio (horas YPP reales + suscriptores)

## Qué hace

Al pulsar **«Recolectar stats»** (`POST /api/stats/collect`, también por canal
`POST /api/channels/{id}/collect-stats`) la recolección añade una fase final
`studio` (fail-open, 0 cuota de Data/Analytics API):

1. Abre YouTube Studio con el perfil de navegador de la cuenta Google del canal
   (`tokens/{google_account}_browser_profile`, cuenta por `channels.google_account`).
   Los canales gestionados (egress) delegan en el agente (`browser_action("studio_stats")`);
   si el gateway falla se marca fallo y nunca se abre navegador local (fail-closed).
2. Lee de la pantalla de monetización/elegibilidad YPP las **horas de visualización
   públicas** (últimos 12 meses) y, si no aparecen, de la analítica del canal los
   **suscriptores actuales**.
3. Persiste:
   - `system_state['studio_stats_<slug>']` = `{hours, subscribers, checked_at,
     source:'studio', available, reason, url, stale, last_attempt_at}`;
   - `growth_experiment_state_v1` → `ypp[slug]` vía `growth_controller.set_ypp_hours(...)`
     (`source='studio'`, `available`, `reason`, `subscribers`) **solo canal2-5**;
   - snapshot de suscriptores en `channel_stats_history` + origen etiquetado en
     `system_state['channel_subscribers_origin_<slug>']`.
4. Si Studio falla, no reconoce el texto o hace timeout: se guarda
   `available=false` + `reason` y **NO se sobrescribe** el último valor válido
   (`hours`, `subscribers`, `checked_at` previos se conservan).

La recolección automática por temporizador sigue desactivada:
`STATS_AUTO_COLLECT` permanece hardcodeado a `False`.

## Frescura

Una lectura con `checked_at` de más de **14 días** se marca `stale=true`
(configurable con `STUDIO_STATS_STALE_DAYS`). Timeout por canal:
`STUDIO_STATS_TIMEOUT_S` (por defecto 30 s).

## Origen de los datos

- `growth_experiment.status()['ypp'][slug]` mantiene `hours`, `confirmed_at`,
  `source`, `note` y añade `available`, `reason`, `stale`, `checked_at`,
  `subscribers` (si existe).
- El tablero semanal (`api/services/growth_weekly.py`) expone
  `channels[slug]['ypp_studio']` y la fila «Horas YPP Studio». **Solo** usa horas
  con `source='studio'`; si no hay lectura devuelve `status: 'sin dato'` y nunca
  mezcla la aproximación de Analytics (`long_hours_approx` sigue etiquetado
  «aprox. Analytics, no YPP»).

## API / CLI

- `GET /api/channels/{id}/youtube-stats` incluye `studio` (última foto + `stale`).
- `GET /api/growth-experiment/studio-stats` devuelve la última lectura de canal2-5.
- `POST /api/growth-experiment/ypp` sigue registrando YPP manual.
- `python3 scripts/collect_yt_studio_stats.py --canal canal2` (dry-run de solo
  lectura; `--apply` para persistir).
- `python3 scripts/ypp_hours_compare.py [--json]` (solo lectura): compara horas
  de largos públicos de Analytics vs última lectura de Studio y muestra el delta
  (o «no disponible» si no hay Studio).

## Nota de UI

El frontend no se ha modificado en este cambio (`frontend/dist` no se toca).
Si se quiere mostrar el origen en el panel, consumir los campos `studio` de
`GET /api/channels/{id}/youtube-stats` y `ypp_studio` del dashboard del
experimento y mostrar la etiqueta `source` + `checked_at` (y `stale` si es
`true`). Hasta entonces la UI existente no cambia y el dato queda disponible en
API/informe semanal.

## Limitaciones / no probado en vivo

- Sin acceso a YouTube Studio en esta tarea: los selectores son búsqueda por
  texto localizado es/en sobre `document.body.innerText` (líneas «Horas de
  visualización públicas» / «Public watch hours», «Suscriptores» / «Subscribers»)
  en `https://studio.youtube.com/channel/{uc}/monetization` y la analítica
  `.../analytics/tab-overview/period-default`. YouTube puede cambiar textos o
  el layout; el fallo se reporta explícitamente sin pisar datos previos.
- El parser tolera formatos `1.234,5 h`, `1,234.5 hours`, `1,2 mil h`,
  `1.2K hours`, `2 millones de horas`, etc., y evita el objetivo de 4.000 h.
- Los tests usan Playwright/egress mockeados (`tests/test_yt_studio_stats.py`).
