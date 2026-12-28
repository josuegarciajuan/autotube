# ADR-20261228 — Motor multifuente de ideas

Estado: aceptada. Fecha: 2026-12-28.

## Contexto

Reddit está bloqueado (429/403). Arctic Shift 301, PullPush timeout, old.reddit 403.
Wikipedia summary devuelve 0-2 artículos/pasada y consultaba en.wikipedia fijo.
`SCRAPE_SOURCES` estaba definido en todos los canales pero no se leía; RSS y
Google News nunca se ejecutaban. La salud de fuentes vivía en memoria del worker.
`content_selection_provenance.source` estaba fijado a `"autocomplete"`.

## Decisiones

1. **Monolito + SQLite**, paquete `pipeline/ideas/`. Sin Redis, Postgres, base
   vectorial ni microservicios.
2. **Captación global, evaluación por canal.** Un trabajo por proveedor/target y
   ventana (idempotente por `schedule_key`), `flock` por DB. El scoring y los gates
   son por canal.
3. **Migración v79 aditiva** (`IF NOT EXISTS`, columna `raw_content.idea_id`).
   Rollback = `IDEA_ENGINE_MODE=off` + `IDEA_INGEST_ENABLED=false`; las tablas
   nuevas se ignoran.
4. **Reddit = BLOCKED sin evasión.** Se retiran mirrors de terceros, old.reddit y
   proxy del camino activo (`REDDIT_SOURCE_STATE=blocked`). La fuente se mantiene
   sólo si un acceso legítimo se restablece.
5. **Motor en `on` por defecto** (decisión del operador, 2026-12-28). El banco
   solo añade candidatos al pool; gates existentes (ranking, niche-guard, dedup,
   content_safety) siguen decidiendo. `shadow` no toca el pool; `canary` requiere
   `IDEA_CANARY=1`; `off` desactiva.
6. **Puente sin falsificar origen**: idea → `raw_content` con `source='idea:<prov>'`
   y `idea_id`. No se disfraza de Reddit.
7. **LLM fuera del camino crítico**: scoring determinista, mismas entradas →
   mismo ranking. La evaluación con LLM y el dossier verificativo quedan para una
   fase posterior con presupuesto `IDEA_LLM_DAILY_BUDGET_USD`.
8. **Transporte nuevo aislado** (`SafeHttp`) con SSRF, límites de bytes, XML sin
   DTD, redirecciones revalidadas y redacción de secretos. Los scrapers legacy no
   se modifican.
9. **Egress**: la captación es global, no en nombre de un canal; Google Trends se
   consulta desde el worker de ideas (no ligado a cuenta ni egress de canal6-9).

## Consecuencias

- El pipeline gana una fuente de candidatos desacoplada y auditable, sin tocar
  render, subida ni publicación.
- Hay que revisar periódicamente los targets (`docs/motor-ideas-fuentes.md`) y
  calibrar `IDEA_THEMES`/`IDEA_MIN_SCORE` por canal.

## Addendum 2026-12-28 (2ª pasada)

- **YouTube como fuente nueva desactivado** por decisión del operador; el modo
  viral existente no se toca.
- **Fuentes de apoyo** (HN, Mastodon, Trends, Discourse, Lemmy, Wikimedia) solo
  refuerzan; no crean ideas por sí solas.
- **Nicho estricto**: el neutro 0.5 no basta. Un target configurado para un
  canal está curado por el operador y su filtro final es la evaluación IA.
- **IA en el camino crítico de READY** (no así en scoring): una idea solo es
  READY con evaluación válida en español + evidencia Wikipedia + sin flags de
  riesgo. Presupuesto diario acotado; fallo de IA deja SCORED.
- **Bluesky (403) y GDELT (timeout)** quedan inactivos: conector implementado,
  activación cuando el acceso se restablezca.
