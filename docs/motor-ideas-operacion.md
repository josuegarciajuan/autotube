# Guía de operación — Motor multifuente de ideas

## Activación y rollback

| Variable (env) | Default | Efecto |
|---|---|---|
| `IDEA_ENGINE_MODE` | `on` (`config/defaults.py`) | `off` apaga el puente y la captación `shadow` capta/puntúa sin tocar el pool `canary` solo canales con `IDEA_CANARY=1` `on` añade ideas READY al pool |
| `IDEA_INGEST_ENABLED` | `true` | `false` no lanza el loop `ideas_ingest` |
| `IDEA_INGEST_INTERVAL_MINUTES` | 60 | cadencia del loop (mínimo efectivo 300 s) |
| `REDDIT_SOURCE_STATE` | `blocked` | `blocked` = cero peticiones a Reddit |
| `IDEAS_HTTP_TIMEOUT_SEC` / `IDEAS_HTTP_MAX_BYTES` / `IDEAS_HTTP_RETRIES` | 20 / 3 MB / 2 | transporte |
| `IDEAS_BREAKER_COOLDOWN_SEC` | 1800 | cooldown al abrir breaker |
| `STACKEXCHANGE_API_KEY` | vacío | cuota mayor (opcional) |
| `YOUTUBE_API_KEY` | vacío | habilita `youtube_signal` |

Rollback de selección sin perder datos: `IDEA_ENGINE_MODE=off` (no borra tablas).
Rollback de ingesta: `IDEA_INGEST_ENABLED=false`.

## CLI (`scripts/ideas_cli.py`)

```bash
python3 scripts/ideas_cli.py sources catalog                 # sincroniza catálogo (idempotente)
python3 scripts/ideas_cli.py sources list [--source S]
python3 scripts/ideas_cli.py sources status                  # salud + runs recientes
python3 scripts/ideas_cli.py sources probe stackexchange physics:hot   # petición real acotada
python3 scripts/ideas_cli.py sources enable stackexchange physics:month
python3 scripts/ideas_cli.py sources disable rss_generic <target>
python3 scripts/ideas_cli.py sources pause lemmy [target] --reason "..."
python3 scripts/ideas_cli.py sources run [--source S] [--target T] [--dry-run] [--force]
python3 scripts/ideas_cli.py sources inspect-run <run_id>
python3 scripts/ideas_cli.py ideas status
python3 scripts/ideas_cli.py ideas list --channel canal2 --state READY
python3 scripts/ideas_cli.py ideas explain <idea-id>
python3 scripts/ideas_cli.py ideas generate --channel canal2
python3 scripts/ideas_cli.py ideas reserve --channel canal2 --dry-run
```

`--dry-run` en `sources run` no hace red ni escribe. En `ideas reserve --dry-run`
no reserva.

## API (panel «Motor de fuentes»)

`GET /api/ideas/status`, `/providers`, `/targets`, `/runs`, `/ideas?channel=&state=`,
`/ideas/{id}`, `/coverage`; `PUT /api/ideas/targets/{source}/{target} {"enabled":bool}`;
`POST /api/ideas/ideas/{id}/action {"action":"approve|reject|hold"}`;
`POST /api/ideas/run {"source"?, "target"?, "force"?}` (hilo, no bloquea).

`GET /api/sources/health` incluye ahora `ideas` (salud persistida).

## Añadir un feed RSS (sin código)

1. `sources catalog` (registra `RSS_FEEDS` de los canales como targets desactivados).
2. `sources probe rss_generic <target_key>`; si `ok` → `sources enable rss_generic <target_key>`.
3. Para un feed nuevo: añadirlo a `RSS_FEEDS` del canal (config real) y repetir.

## Añadir un proveedor nuevo

1. `pipeline/ideas/connectors/<archivo>.py` con `@contract.register_connector`,
   `source_key`, `capabilities()`, `discover(ctx, cursor)`. Usar `self.http` (SafeHttp).
2. Importarlo en `pipeline/ideas/connectors/__init__.py`.
3. Añadir proveedor y targets (con `verified: False`) en `config/ideas_catalog.py`.
4. Tests offline con fixture en `tests/test_ideas_engine.py`.
5. `sources catalog`, `sources probe`, y solo tras OK `sources enable`.

## Incidentes

- `BLOCKED` / `AUTH_REQUIRED` / `MISCONFIGURED`: suspensión preventiva sin reintento
  automático (`breaker_state=OPEN`); requiere revisión y `sources probe`/`enable`.
- `RATE_LIMITED` / `QUOTA_EXHAUSTED`: cooldown por `retry_after`.
- 5 fallos consecutivos → breaker OPEN (cooldown 30 min).
- Fuente vacía válida ≠ error (`SUCCESS_EMPTY` → HEALTHY).
- Sin ideas READY: el motor no inventa; el orquestador cae al pool existente
  (fuentes scrapeadas / demanda). El déficit se ve en `ideas status` / `/coverage`.
- Alerta `ideas_sources_failing` cuando una pasada tiene fuentes fallidas.

## Retención

`source_items` guarda metadata mínima (título, URL, métricas, flags); no se
almacenan cuerpos completos ni PII (autores/perfiles) por defecto.
`source_runs` y `source_item_observations` crecen por ejecución; purgar si hace
falta por antigüedad con SQL sobre `started_at`/`observed_at` (no automatizado).

## Actualización 2026-12-28 (2ª pasada): nicho estricto, IA + evidencia, fuentes por canal

### Flujo de una idea
```
cluster → filtros deterministas → scoring → NEEDS_RESEARCH
        → evaluación IA (español) + evidencia Wikipedia → READY
        → READY → (reserva) RESERVED → SCRIPT_CREATED
```
- **Filtros deterministas**:
  - `SKIPPED_OTHER_CHANNEL`: el ítem pertenece a un target de otro canal.
  - `SIGNAL_ONLY_SOURCE`: el cluster solo viene de fuentes de apoyo (HN, Mastodon,
    Trends, Discourse, Lemmy, Wikimedia). Estas fuentes no crean ideas.
  - `OUT_OF_SCOPE_CHANNEL`: fuente global sin ancla de nicho y el clasificador
    semántico no la admite. **El 0.5 neutro ya no basta.**
  - Un target configurado PARA el canal (`IDEA_TARGETS` del canal) no pasa por
    el filtro de anclas: lo filtra la evaluación con IA (`audience_fit`).
- **NEEDS_RESEARCH → READY** (`pipeline/ideas/evaluate.py`):
  1. El LLM (`ModelPool`) devuelve en JSON: título de trabajo y ángulo en
     español, pregunta central, resumen propio, afirmaciones a verificar,
     `audience_fit`, `narrative_potential`, `risk_flags`. El texto de las
     fuentes va delimitado como DATO (anti prompt-injection).
  2. Se busca evidencia en Wikipedia (es/en, solo `*.wikipedia.org`).
  3. Solo pasa a READY con salida válida + evidencia + sin `risk_flags`.
     Si no: `SCORED` con motivo (`PENDING_EVALUATION`, `LLM_INVALID_JSON`,
     `NO_EVIDENCE`, `LOW_AUDIENCE_FIT`) o `REJECTED/RISK_FLAG`.
  4. Presupuesto diario: `IDEA_LLM_DAILY_BUDGET_USD` (0.50), gasto real en
     `system_state["ideas_llm_spend_<YYYY-MM-DD>"]`. Sin presupuesto → la idea
     queda en SCORED (`PENDING_EVALUATION_BUDGET`).
- **Dossier que recibe el generador de guiones**: título y ángulo en español,
  pregunta central, resumen, extracto de evidencia con URL y la lista
  «Afirmaciones SIN verificar (no afirmar como hechas)».

### Comandos nuevos
```bash
python3 scripts/ideas_cli.py ideas recheck [--channel canal3] [--no-llm]  # re-puntúa y evalúa el banco sin captar
python3 scripts/ideas_cli.py ideas trace --video <id> | --script <id>     # linaje completo
GET /api/ideas/trace?video=<id> | ?script=<id>
GET /api/ideas/metrics?days=7     # snapshots diarios + gasto LLM de hoy
python3 scripts/ideas_e2e_check.py --canal canal3 [--idea-id N]  # selección→guion REAL (sin render/subida)
```
- `recheck` re-puntúa ideas `SCORED`/`REJECTED` no consumidas con el scoring y el
  filtro actuales (importante tras cambiar umbrales o perfiles).
- Al arrancar, el loop cierra runs huérfanos en RUNNING y sincroniza el catálogo,
  y deja una línea `ideas_ingest: ...` en el journal (`uvicorn.error`).

### Alertas (dedupe diario, `pipeline/ideas/alerts.py`)
`ideas_ready_unconsumed` (hay READY y ninguna consumida en 24 h),
`ideas_reserve_low` (<3 READY por canal), `ideas_source_empty` (fuente con 3
pasadas seguidas vacías/fallo), `ideas_sources_failing` (fallos en la pasada).
Snapshot diario en `system_state["ideas_metrics_<day>"]`: ideas por estado,
guiones del día y cuántos salen de ideas y por fuente.

### Perfil de captación por canal (en `config/canalX_config.py`)
`IDEA_THEMES`, `IDEA_SEARCH_SEEDS` (por defecto `NICHE_KEYWORDS_ENG`),
`IDEA_EXCLUDED_THEMES`, `IDEA_TARGETS` (targets propios del canal),
`IDEA_RSS_VERIFIED_URLS` (feeds probados y activables), `IDEA_MIN_SCORE`.
Los targets `legacy_wikipedia` se generan solos desde `WIKIPEDIA_CATEGORIES`.
