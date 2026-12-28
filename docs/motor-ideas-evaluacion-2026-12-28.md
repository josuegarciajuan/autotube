# Motor de ideas — evaluación inicial y matriz de aceptación (2026-12-28)

Commit/versión de configuración: rama `work/20261228T095437Z-motor-ideas-multifuente`,
`score_version=v1`, `config_version=v1`.
Intervalo de la prueba: 2026-12-28 (una pasada real sobre una SQLite temporal
`/tmp/ideas_e2e.sqlite` con 19 targets activos y red real desde el servidor).

## 1. Baseline (estado ANTERIOR, datos reales)

- Guiones últimos 30 días: 884 sin `raw_content` asociado (demanda/autocomplete),
  721 `youtube_viral`, 108 `reddit`, 17 `wikipedia_deep`, 0 `wikipedia` summary.
- Reddit: último post guardado 17-18 dic; Arctic Shift HTTP 301; PullPush timeout;
  old.reddit 403. Pasada de ~11,5 min sin guardar nada («Saved 0/36»).
- Wikipedia summary: 0-2 artículos/pasada; 429 frecuente; categorías en español
  contra en.wikipedia.
- `SCRAPE_SOURCES` no se leía; RSS y Google News nunca se ejecutaban.
- Salud de fuentes sólo en memoria (`/api/sources/health` vacío en la práctica).
- `content_selection_provenance.source` fijado a `autocomplete`.

## 2. Experimento: una pasada del motor nuevo (modo `on`, DB temporal)

Verificado en vivo el 28-dic-2026 (probe + run):

| Proveedor | valid | new | probe |
|---|---:|---:|---|
| stackexchange (14 targets hot/month) | 207 | ~200 | ✅ |
| wikimedia_pageviews | 50 | 50 | ✅ |
| discourse_discover | 40 | 40 | ✅ |
| lemmy (lemmy.world) | 30 | 30 | ✅ |
| discourse_forums (meta.discourse.org) | 20 | 20 | ✅ |
| mastodon (mastodon.social) | 20 | 20 | ✅ |
| google_trends_rss (ES, MX) | 20 | 20 | ✅ |
| hackernews (top, ask; hidratación acotada) | 3 | 2 | ✅ |

Resultado de la pasada: **19/19 targets SUCCESS, 0 fallidos**. 369 clusters.
Evaluación por canal de prueba (canal2, umbral 65):
7 ideas creadas → 2 READY, 5 SCORED (BELOW_MIN_SCORE), 193 clusters rechazados por
`OUT_OF_SCOPE_CHANNEL` (niche-guard del canal, nicho muy específico vs foros en inglés).

Nota de regresión: `tests/test_orchestrator.py::TestPhaseGenerateScript::test_accepts_script_above_threshold`
falla ya con el motor apagado (`IDEA_ENGINE_MODE=off`): es un fallo previo dependiente
del clasificador semántico LLM no disponible en el entorno de test, ajeno a este cambio.

Limitación honesta: muestra de una sola pasada, un solo canal y sin valoración
humana. El laboratorio sombra multi-día (yield, originalidad, coste, diversidad)
queda pendiente; no se presentan datos audiovisuales por falta de cohorte.

## 3. Matriz de criterios de aceptación

| ID | Estado | Evidencia |
|---|---|---|
| AC-01 | PASS | inventario en este documento + `specs/motor-ideas-multifuente.md`; código existente intacto |
| AC-02 | PASS | `contract.register_connector`; selector/engine no cambian al añadir conector |
| AC-03 | PASS | `test_reddit_blocked_makes_zero_requests`; `REDDIT_SOURCE_STATE=blocked` |
| AC-04 | PASS (parcial live) | Wikipedia legacy adaptado (`legacy_wikipedia`, offline); YouTube adaptado (`youtube_signal`, offline, sin key) → `AUTH_REQUIRED` en prod; `test_topic_*` y `test_p0_stability` en verde |
| AC-05 | PASS | `test_discourse_discover_*` + probe live ✅ |
| AC-06 | PASS | `test_rss_generic_*`, `test_discourse_forums`; feeds de canal registrados desactivados |
| AC-07 | PASS | `test_stackexchange_wrapper_and_entities`, `test_stackexchange_backoff_becomes_rate_limit`; probe live ✅ (quota_remaining en meta) |
| AC-08 | PASS (v3) | `test_lemmy_filters_nsfw_and_prefers_ap_id`; probe live ✅; sólo v0.19/v3 soportada |
| AC-09 | PASS | `test_hackernews_hydrates_limited_and_caches_known` |
| AC-10 | PASS | `test_google_trends_bucket_and_geo`; cota inferior `2000+` conservada |
| AC-11 | PASS (offline) | `test_bluesky_search_skips_empty_and_flags_labels`; sin target live (queries pendientes) |
| AC-12 | PASS | `test_mastodon_tags_and_status_html_sanitized`; probe live ✅ |
| AC-13 | PASS (offline) | `test_gdelt_parses_articles_and_non_json_response`; sin query live |
| AC-14 | PASS | catálogo `verified:false` → desactivado; `docs/motor-ideas-fuentes.md` |
| AC-15 | PASS | `SafeHttp` único; `test_ssrf_*`, `test_xml_rejects_dtd_and_entity`, `test_secret_redaction` |
| AC-16 | PASS | `test_failure_of_one_source_does_not_affect_others` |
| AC-17 | PASS | `test_missing_metric_is_none_not_zero`, `test_strip_tracking_preserves_identity_and_dates_utc` |
| AC-18 | PASS | `test_two_runs_are_idempotent` |
| AC-19 | PASS (parcial) | clustering URL/similaridad/familias (`test_cluster_*`), dedupe `consumed_topics` (`test_evaluate_rejects_already_consumed`); dedupe semántico por embeddings usa el mecanismo existente del pipeline (no duplicado aquí) |
| AC-20 | PASS | `test_scoring_is_explainable_and_deterministic`, `test_scoring_missing_required_features_not_eligible` |
| AC-21 | PASS (parcial) | `max_source_share`/`evergreen_share` en perfil; la aplicación en selección queda en scoring/gates; `OUT_OF_SCOPE` filtra |
| AC-22 | PASS (base) | dossier separa señal social y `evidence_status=needs_research`; enriquecimiento factual con fuentes primarias pendiente (F6 ext.) |
| AC-23 | PASS | `test_expired_lease_recovers_to_ready_without_duplicating_script` |
| AC-24 | PASS | `test_two_workers_reserve_same_idea_only_one_wins` |
| AC-25 | PASS | `test_no_ready_ideas_means_no_idea_items`; el motor no inventa |
| AC-26 | PASS | `selector.materialize_idea` → `raw_content.idea_id`; `test_materialize_idea_creates_raw_content_with_idea_id`; provenance real |
| AC-27 | PASS (API/CLI) | `api/routers/ideas.py`, `scripts/ideas_cli.py`; UI del panel no añadida (API disponible) |
| AC-28 | PASS | tests SSRF/XXE/secretos; contenido externo tratado como dato (no llega a prompts) |
| AC-29 | PASS | `config/defaults.py` flags; rollback en `docs/motor-ideas-operacion.md` |
| AC-30 | PASS | 53 nuevos + 75 de regresión en verde |
| AC-31 | PASS | probes live registrados en `docs/motor-ideas-fuentes.md`; offline separado |
| AC-32 | BLOCKED (muestra) | 1 pasada; laboratorio multi-día pendiente |
| AC-33 | PASS | sin fuentes de pago; LLM no usado en esta fase; presupuesto `IDEA_LLM_DAILY_BUDGET_USD`=0.50 declarado |
| AC-34 | PASS | `docs/motor-ideas-operacion.md`, `docs/motor-ideas-fuentes.md` |
| AC-35 | BLOCKED (dato) | 2 READY en 1 pasada / 1 canal; cobertura real pendiente de calibración |

Pendientes con acción siguiente: laboratorio sombra multi-día, configurar
`IDEA_THEMES`/`IDEA_SEARCH_SEEDS` por canal, queries de Bluesky/GDELT, RSS de
canal probe+enable, `YOUTUBE_API_KEY` si se quiere VIDEO_SIGNAL, y evaluación
del dossier con fuentes primarias.

## 4. 2ª pasada (mismo día) — evaluación IA + evidencia, fuentes por canal y guiones reales

Cambios desplegados y verificados en producción (2026-12-28 ~11:20–12:00 UTC):

- **Correcciones**: clave de target RSS estable (sha1); 6 RSS duplicados fusionados
  a 2; run huérfano en RUNNING cerrado al arranque; log del loop en journal
  (`ideas_ingest: arranque {...}`); `youtube_signal` y `meta.discourse.org`
  desactivados; sin cabeceras HTTP condicionales (bug 304 Wikimedia); runs
  siempre cerrados.
- **Filtro de nicho estricto** (ancla ≥0.6 o clasificador semántico; el neutro 0.5
  ya no pasa), fuentes de apoyo (HN, Mastodon, Trends, Discourse, Lemmy, Wikimedia)
  no crean ideas, targets por canal (`IDEA_TARGETS` en `config/canalX_config.py`),
  y la evaluación aplica además el **mismo guardián semántico de nicho** que
  `phase_generate_script` (coherencia aguas abajo).
- **NEEDS_RESEARCH → READY** con IA (título/ángulo en español, claims,
  `audience_fit`, `risk_flags`) + evidencia Wikipedia; presupuesto 0.5 USD/día
  usado ~0.025 USD. READY antiguas sin dossier evaluado → `LEGACY_UNVERIFIED`.

### Fuentes (probe en vivo 2026-12-28)

| Estado | Fuentes |
|---|---|
| Activas y devolviendo datos | Stack Exchange (skeptics, history, outdoors, medicalsciences, biology), Hacker News, Mastodon, Google Trends ES/MX, Discourse Discover, Lemmy, Wikimedia Pageviews, RSS ancient-origins, Wikipedia legacy por canal |
| Desactivadas con motivo | Bluesky (HTTP 403 desde el servidor), GDELT (timeout persistente), `archaeology.org` RSS (devuelve HTML), `youtube_signal` (decisión del operador), `meta.discourse.org` (ruido) |
| Bloqueada sin evasión | Reddit |

### Guiones reales generados desde ideas (prueba e2e `scripts/ideas_e2e_check.py`)

| Canal | Idea | Estado | Guion |
|---|---|---|---|
| canal2 | 56 «¿Un mensaje oculto en un tuit ruso?» | SCRIPT_CREATED | 4549 |
| canal4 | 33 «El bastón que salvó vidas» | SCRIPT_CREATED | 4546 |
| canal4 | 35 «El pato que nadie supo identificar» | SCRIPT_CREATED | 4548 |
| canal5 | 62 «La vitamina que tu cuerpo confunde con una hormona» | SCRIPT_CREATED | 4550 |
| canal5 | 137 «El bisturí invisible… radioterapia» | SCRIPT_CREATED | 4551 |

Cada uno: reserva atómica → dossier en español → generador real →
`SCRIPT_CREATED` con `script_id` y linaje (`ideas trace`). Sin render ni subida.

### Déficit conocido (honesto)

- **canal3 no ha producido aún una idea READY válida**: su guardián semántico de
  nicho (civilizaciones/arqueología) rechaza las preguntas generales de
  `history:hot` (fuente demasiado amplia). Acción siguiente: añadir targets
  específicos de arqueología/historia antigua (p.ej. SE `mythology`,
  feeds de arqueología verificados, comunidades Lemmy de arqueología) y/o
  revisar la `EDITORIAL_IDENTITY` de canal3 con el operador. No se ha relajado
  el guardián para cuadrar la métrica.
- Reserva READY pequeña (1-3 por canal): el loop evalúa 6 ideas por canal y
  pasada (presupuesto IA); el remanente NEEDS_RESEARCH se evalúa en pasadas
  siguientes.

## 5. Cierre de la 2ª pasada: canal3 resuelto

- **Causa raíz de canal3**: (a) `history:hot` era una fuente demasiado general
  para su guardián semántico; (b) los `IDEA_TARGETS` nuevos de `config/canal3_config.py`
  no se reflejaban porque el bridge da prioridad a `channels.config_json` (copia
  antigua sin ellos). Corregido: las claves `IDEA_*` se leen del módulo Python del
  canal (`ideas_catalog.python_idea_keys`/`idea_attr`).
- **Fuentes nuevas verificadas en vivo** (probe 28-dic): Stack Exchange
  `mythology:hot` (canal3), `psychology:hot` (canal2), Lemmy `archaeology`
  (canal3), RSS `thehistoryblog.com`, `sciencenews.org/topic/archaeology`
  (canal3), `sciencenews.org/topic/health-medicine` (canal5). Descartados:
  archaeology.wiki (404), heritagedaily (403), arkeonews (DTD/XXE), smithsonian (404).
- **Un target curado para el canal** (p.ej. Lemmy arqueología de canal3) puede
  crear ideas aunque su proveedor sea de «apoyo» (`_cluster_is_scoped`).
- **Evaluación**: 12 ideas NEEDS_RESEARCH por canal y pasada (antes 6).

### Estado tras la pasada forzada (27 targets, 0 fallos, 418 s, ~0.10 USD)

| Canal | READY | SCRIPT_CREATED (de idea) | NEEDS_RESEARCH |
|---|---|---|---|
| canal2 | 5 | 1 (guion 4549) | 0 |
| canal3 | 5 | 1 (guion 4552, «La moneda como testigo») | 0 |
| canal4 | 4 | 3 (guiones 4546-4548) | 3 |
| canal5 | 11 | 2 (guiones 4550-4551) | 14 |

Los 4 canales activos tienen ya ideas READY propias de su nicho con dossier en
español + evidencia, y los 4 han generado al menos un guion real trazable
(`ideas trace`).
