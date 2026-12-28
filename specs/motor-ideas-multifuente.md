# Motor multifuente de descubrimiento, validación y selección de ideas

Estado: **implementado (dic 2026), activo por defecto** (`IDEA_ENGINE_MODE=on`).
ADR: `docs/adr/ADR-20261228-motor-ideas-multifuente.md`.
Operación: `docs/motor-ideas-operacion.md`. Fuentes: `docs/motor-ideas-fuentes.md`.
Evaluación: `docs/motor-ideas-evaluacion-2026-12-28.md`.

## 1. Problema que resuelve

Reddit (fuente social principal) está bloqueado desde el servidor (429/403) y los
fallbacks YouTube/Wikipedia rinden poco (Wikipedia summary: 0-2 artículos/pasada;
Arctic Shift 301, PullPush timeout). La ruta «original» dependía del autocompletado
de Google. El motor añade fuentes independientes y combinables, sin depender de
Reddit ni eludir bloqueos, y un banco persistente de ideas evaluadas.

## 2. Arquitectura (dentro del monolito FastAPI + SQLite)

Paquete `pipeline/ideas/`:

| Módulo | Responsabilidad |
|---|---|
| `contract.py` | `SourceConnector`, `SourceContext`, `DiscoveryBatch`, `ProbeResult`, errores tipificados, registro de conectores |
| `transport.py` | `SafeHttp` compartido: timeouts, límite de bytes, TLS, redirecciones revalidadas, **SSRF**, cache ETag/Last-Modified, retry+backoff, redacción de secretos, JSON/XML seguros (sin DTD/ENTITY) |
| `normalize.py` | ítem canónico schema v1; ausencia de métrica = `None` (nunca 0); fechas UTC; URL canónica sin tracking; fingerprint |
| `connectors/` | 14 conectores (tabla en `docs/motor-ideas-fuentes.md`) |
| `store.py` | tablas v79 (`source_*`, `topic_clusters`, `idea_candidates`, `idea_source_links`, `idea_evidence`, `idea_claims`, `idea_state_history`) |
| `clustering.py` | agrupación por URL/fingerprint/similitud textual; familia de fuente (dedupe federado) |
| `scoring.py` | score explicable y versionado (v1), 2 perfiles evergreen/trending |
| `engine.py` | `ingest_due` (breaker, intervalo, idempotencia) + `generate_ideas` (evaluación por canal) |
| `selector.py` | reserva atómica con lease, puente a `raw_content`, modos del motor |
| `worker.py` | `run_once` bajo `flock` por DB; recupera leases vencidos |

Integración:

- **Loop** `ideas_ingest` en `api/main.py` (supervisado, heartbeat; cada 60 min;
  `IDEA_INGEST_ENABLED=false` lo apaga). Llamada a `worker.run_once` en un hilo.
- **Orquestador** (`phase_generate_script`): si `IDEA_ENGINE_MODE` lo permite, las
  ideas READY se materializan como filas `raw_content` (`source='idea:<proveedor>'`,
  `raw_content.idea_id`) y se **añaden** al pool existente; pasan por el mismo
  ranking Fase 4, niche-guard, dedup semántico y content_safety. Antes de generar
  se reserva la idea (`try_reserve`, un solo worker gana); si hay guion → `consume`
  (`SCRIPT_CREATED`), si falla → `release`.
- **Provenance**: `content_selection_provenance.source` deja de estar fijado a
  `"autocomplete"` y guarda la fuente real del candidato elegido.
- **Reddit**: `REDDIT_SOURCE_STATE=blocked` (default). Ni `scrapers/reddit.py::scrape`
  ni el orquestador realizan peticiones (cero mirrors, cero `old.reddit`, cero
  proxy).
- **API**: `api/routers/ideas.py` (`/api/ideas/*`); `GET /api/sources/health`
  incluye la salud persistida (`ideas`).
- **CLI**: `scripts/ideas_cli.py`.

## 3. Decisiones de diseño

Ver ADR. Resumen: monolito + SQLite (sin infra nueva); captación global y scoring
por canal; transporte nuevo aislado (los scrapers legacy no se tocan); migración
v79 aditiva; `IDEA_ENGINE_MODE=on` por defecto (el banco solo aporta candidatos,
nunca sustituye gates); LLM fuera del camino crítico (scoring determinista).

## 4. Flujo de estados de una idea

```
cluster → evaluate → READY | SCORED (bajo umbral) | REJECTED (motivo)
READY → (reserva atómica) RESERVED → SCRIPT_CREATED
RESERVED vencida (lease, sin script) → READY
```

Motivos de rechazo trazables: `OUT_OF_SCOPE_CHANNEL`, `EXCLUDED_THEME`,
`ALREADY_PUBLISHED`, `DUPLICATE_IDEA`, `FALTAN_REQUERIDAS:*`,
`COBERTURA_INSUFICIENTE`, `BELOW_MIN_SCORE` (SCORED).

## 5. Scoring v1

Features en [0,1] o `None`: R (nicho), N (novedad), V (valor narrativo),
E (evidencia), P (popularidad normalizada por proveedor), F (frescura),
M (momento, solo con ≥2 observaciones), C (señal cruzada por familias),
D (diversidad), S (saturación), K (riesgo).

`score = 100·Σw·x/Σw − 10·S − 10·(1−cobertura) − 20·K`, con R/N/V obligatorias y
cobertura mínima 0.45. Pesos por perfil (evergreen/trending) en `scoring.WEIGHTS`.
La explicación completa se guarda en `idea_candidates.explanation_json`.

## 6. Pruebas

`tests/test_ideas_engine.py` (53 tests offline; fixtures en `tests/fixtures/ideas/`).
Cubren contrato, SSRF/XXE/secretos, HTML-in-200, normalización (None ≠ 0), cada
conector con fixtures, idempotencia, breaker/cooldown, clustering federado,
scoring explicable, dedupe contra `consumed_topics`, reserva concurrente, lease
vencida y puente `raw_content`.

## 7. Límites conocidos

- Scoring y umbrales son hipótesis iniciales; requieren calibración por canal con
  `IDEA_THEMES`/`IDEA_SEARCH_SEEDS` y datos reales del laboratorio sombra.
- Relevance usa el niche-guard del canal: un canal muy nichado rechaza mucho
  contenido en inglés de foros generales (`OUT_OF_SCOPE_CHANNEL`).
- `bluesky_doc`/`gdelt_doc`/`bluesky` requieren queries configuradas; sin ellas no
  tienen targets activos.
- `youtube_signal` requiere `YOUTUBE_API_KEY` (no activado).
- Momentum aún no se calcula (M=None; hay observaciones persistidas por run).

## 8. Segunda pasada (2026-12-28): evaluación IA + evidencia y perfil por canal

- **Estado:** `NEEDS_RESEARCH` tras el scoring; `READY` solo tras evaluación IA
  en español + evidencia Wikipedia (`pipeline/ideas/evaluate.py`).
- **Nicho estricto** (ancla ≥0.6 o clasificador semántico) para fuentes globales;
  targets por canal (`IDEA_TARGETS` en `config/canalX_config.py`) con relevancia
  base 0.7 y filtro final por `audience_fit`.
- **Fuentes de apoyo** (`config/ideas_catalog.py::SIGNAL_ONLY`) no crean ideas.
- **Inactivas comprobadas en vivo:** `bluesky` (403), `gdelt_doc` (timeout),
  `youtube_signal` (decisión del operador), `archaeology.org` RSS (HTML).
- **Trazabilidad y vigilancia:** `ideas trace`, `scripts/ideas_e2e_check.py`,
  `/api/ideas/metrics`, alertas en `pipeline/ideas/alerts.py`.
