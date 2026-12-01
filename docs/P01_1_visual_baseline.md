# P01.1 — Baseline visual y aislamiento seguro de long-form

> Checkpoint de la subfase **P01.1** (fase P01 — investigación técnica pendiente y
> aislamiento seguro de long-form). Este documento **solo contiene investigación**:
> no se ha modificado código funcional, configuración de producción, shorts, TTS,
> renderizador, scheduling, uploads ni bases de datos.

## 0. Identificación del snapshot

| Campo | Valor |
|---|---|
| Plan | `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6` |
| Rama | `work/20261122033558-autotube-plan-e576b0f8` |
| HEAD al iniciar | `de49bdc495105602762e704a21bcdf9edab6d5cf` |
| Worktree | `/root/.opencode-worktrees/autotube/20261122033558-autotube-plan-e576b0f8` |
| Estado inicial | limpio (`git status --short` vacío, `git diff --check` vacío) |
| Evidencia P01.1 previa | no existía `docs/P01_1_visual_baseline.md` |
| Resultado | **P01.1 READY** (ver §14) |

No se ha accedido a `/root/autotube` ni se ha leído/modificado ningún archivo
externo al worktree. La única comprobación externa fue listar el directorio de
caché local de HuggingFace para confirmar la presencia de los pesos de
Stable Diffusion (sin abrir los pesos ni descargar nada). No se han hecho
`checkout`, `reset`, `clean`, `rebase`, `merge`, `push` ni commit de cambios
ajenos.

> **Nota de referencias (P01.3):** los números de línea de este documento
> corresponden al snapshot de P01.1 (`de49bdc4`). Tras la integración de P01.2
> los offsets de `pipeline/media_fetcher.py` se desplazaron; la referencia
> estable es el **nombre de función**, verificado en el código actual.

## 1. Puntos de entrada del flujo long-form

El pipeline de vídeo largo no llama a `MediaFetcher` desde el renderizador, sino
desde el orquestador, que le pasa las **escenas finales** ya cronometradas.

```
orchestrator.PipelineOrchestrator.phase_media()        orchestrator.py:2023
  ├─ scene_ranges = VideoEditor._compute_block_ranges() orchestrator.py:2062-2068
  ├─ _prefetch_ai_images() (no-op local / flota opt-in) orchestrator.py:2082
  └─ MediaFetcher.fetch_for_script(...)                 orchestrator.py:2094-2098
        └─ MediaFetcher(config=self.config)             orchestrator.py:202-205
```

- `orchestrator.py:2094-2098` es el **único punto de entrada long-form** al
  selector de medios por escena. `bloques` y `scene_ranges` se pasan juntos.
- `orchestrator.py:202-205` construye `MediaFetcher(config=self.config)`; el
  `config` es el `SimpleNamespace` que devuelve `get_channel_config(slug)`
  (`orchestrator.py:103-109`, cacheado en el módulo `CHANNEL_CONFIGS`, línea 40).
- Ruta legacy alternativa: `orchestrator.phase_images()` →
  `ImageFetcher.fetch_for_script()` (`orchestrator.py:2175`) solo se usa si el
  guion no tiene `bloques` (`orchestrator.py:2043-2045`). No pasa por
  `MediaFetcher`.
- `MediaFetcher.fetch_for_block()` (`pipeline/media_fetcher.py:1033`) sigue
  existiendo para llamadores por bloque, pero el camino de producción long-form
  es `fetch_for_script`.

Referencias verificadas:

| Elemento | Archivo:línea |
|---|---|
| `PipelineOrchestrator.phase_media` | `orchestrator.py:2023` |
| `fetch_for_script` | `pipeline/media_fetcher.py:1114` |
| `attach_scene_specs` por escena final | `pipeline/media_fetcher.py:1202-1208` |
| Clasificación de escenas | `pipeline/media_fetcher.py:1210-1211` |
| Bucle por escena → tiers | `pipeline/media_fetcher.py:1330-1405` |
| Llamada a `_fetch_with_ai_tiers` | `pipeline/media_fetcher.py:1391` |
| `MediaFetcher(config=...)` | `orchestrator.py:202-205` |

## 2. Orden real de fallbacks

### 2.1 Cadena por escena (`_fetch_with_ai_tiers`, `pipeline/media_fetcher.py:2519`)

La cadena se elige según la clasificación **original** de la escena
(`video_priority` / `stock_image_priority` / `ai_image`) y, si el gobernador de
RAM ha prohibido más vídeo (`force_images`), según `scene_tier`:

| Caso | Orden efectivo | Línea |
|---|---|---|
| `force_images` + `scene_tier="ai"` | `ai_image → stock_image → pollo_ai → placeholder` | 2595-2596 |
| `force_images` + otro tier | `stock_image → ai_image → pollo_ai → placeholder` | 2597-2598 |
| `is_video_priority` | `stock_video → ai_image → stock_image → pollo_ai → placeholder` | 2599-2600 |
| `is_stock_image_priority` | `stock_image → ai_image → stock_video → pollo_ai → placeholder` | 2601-2602 |
| `ai_image` (resto) | `ai_image → stock_image → stock_video → pollo_ai → placeholder` | 2603-2604 |

Notas efectivas:

- El tier `ai_image` **solo** se ejecuta si `self._ai_image_primary` es verdadero
  y el job no está en `_budget_degraded` (línea 2620-2621). Con el `MEDIA_STRATEGY`
  por defecto, `ai_image_primary=True` (`config/defaults.py:597`).
- El tier `pollo_ai` **solo** se ejecuta si `ai_enabled` (que es
  `MEDIA_STRATEGY["ai_image_fallback"]`, leído en `pipeline/media_fetcher.py:301`)
  y `ai_used < ai_max` (línea 2639-2640). `ai_max` sale de
  `ai_max_per_video` (default 5, `config/defaults.py:592`). `ai_used` **solo se
  incrementa cuando Pollo genera**, no cuando `local_sd`/`stable_horde`
  resuelven la escena (línea 2648-2649).
- El tier `placeholder` devuelve `None`; el orquestador decide el hueco final
  (placeholder de render o fusión con la escena vecina).

### 2.2 Cadena de vídeo de stock (`_try_video_providers`, `pipeline/media_fetcher.py:2795`)

Ventana de duración: `min_dur = max(target_dur*0.8, 1.0)`,
`max_dur = target_dur*4.0` (líneas 2824-2826).

Ladder real (primer éxito gana, **no** comparación global):

1. Query exacta → todos los proveedores de vídeo activos (línea 2829).
2. Hasta 2 variaciones de query por dedup agotado (líneas 2834-2841).
3. Query simplificada (líneas 2843-2849).
4. `video_fallback_queries` genéricas de `MEDIA_STRATEGY` (líneas 2851-2857).
5. YouTube CC con licencia liberal, solo si el proveedor `youtube_cc` está
   registrado (líneas 2859-2889). En la configuración por defecto actual
   `youtube_cc` está retirado (`config/settings.py:470-479`), por lo que este
   paso normalmente no existe.

Dentro de cada intento, `_try_all_video_providers` (`pipeline/media_fetcher.py:2894`)
recorre `self.video_providers` **en orden** y acepta el primer asset que:

- no esté en `skip_urls` (dedup intra-vídeo),
- no esté en el dedup cross-vídeo por filename (`_cross_video_used_filenames`),
- descargue correctamente.

No hay umbral numérico de relevancia en esta ruta: la calidad se ordena, no se
filtra. El orden de `self.video_providers` lo fija
`_build_video_provider_chain` (`pipeline/media_fetcher.py:979`) a partir de
`MEDIA_STRATEGY["video_providers"]` (default en `config/settings.py:470-479`):
`pexels → pixabay → mixkit → coverr`, saltando los que necesitan API key y no la
tienen (`_NO_KEY_PROVIDERS = {mixkit, coverr, youtube_cc}`,
`pipeline/media_fetcher.py:83`).

Circuit breaker (`_try_all_video_providers`):

- fallo duro (excepción de red/404/DNS) → proveedor deshabilitado para la fase
  (líneas 3027-3032);
- fallo blando (sin resultados / descarga fallida) → proveedor saltado en esta
  escena; a los 5 fallos blandos en escenas distintas, deshabilitado para la
  fase (líneas 3029-3031, 3045-3054).

> Hay código muerto después del `return None` de `_try_all_video_providers`
> (líneas 3057-3120): una versión antigua con `_vp_fail_streak` que **no se
> ejecuta**. La implementación efectiva es la primera. No se ha tocado.

### 2.3 Cadena de imagen (`_interleaved_providers`, `pipeline/media_fetcher.py:4959`)

`_fetch_asset_exhaustive` (`pipeline/media_fetcher.py:4186`) hace dos pasadas:

1. **Primarios** (exhaustivos por query): si `want_video=True`,
   `video_providers + [pixabay]`; si `want_video=False`,
   `[pixabay] + video_providers` (líneas 4985-4990).
2. **Sparing** (`unsplash`) solo si los primarios no dieron nada (líneas
   4254-4284). Preserva el presupuesto de Unsplash (~45-50 req/h).

En cada pasada: para cada query → para cada proveedor → páginas 1..N, se pide
una página, se ordena **solo esa página** y se descarga el primer candidato
válido. Si ninguna página/proveedor/query resuelve, devuelve `None` y se pasa al
siguiente tier.

Aceptación por página (`_try_download_best_candidate`,
`pipeline/media_fetcher.py:3992`):

1. `rank_candidates` (acción + contexto + era + narrativa + `must_avoid`) decide
   el orden una sola vez; si falla, fail-open a `_legacy_relevance_order`.
2. Se descartan duplicados (`_is_asset_duplicate`), anacronismos para escena
   histórica y, opcionalmente, candidatos sin match de acción
   (`require_action_match`, default `False`).
3. Se prefieren imágenes con ancho declarado ≥ `min_stock_image_width` (1280);
   las de baja resolución se aceptan al final con `quality_flag="low_res"`.
4. `VISUAL_VERIFY_MODE` (`off|observe|enforce`) puede descartar candidatos
   (logo confirmado / baja resolución) dentro de un presupuesto por escena.

**Conclusión importante:** con `MEDIA_SELECTOR=legacy` (default contractual) el
algoritmo es **secuencial por página y por proveedor**. No compara candidatos de
todos los proveedores entre sí. Llamarlo "selección global" sería incorrecto.

## 3. Comparación entre proveedores y paginación

| Proveedor | Tipo | Credencial | Paginación efectiva | Evidencia |
|---|---|---|---|---|
| Pexels vídeo | vídeo | `PEXELS_API_KEY` | `search_page(page, per_page=50)`, `per_page` API ≤80 | `pipeline/providers/pexels.py:146-215` |
| Pixabay vídeo | vídeo | `PIXABAY_API_KEY` | `search_page(page, per_page=50)`, API ≤200 | `pipeline/providers/pixabay.py:171-246` |
| Mixkit | vídeo | sin clave | `search_page` con slice local; `total_available=len(assets)` | `pipeline/providers/mixkit.py:141-222` |
| Coverr | vídeo | sin clave | `search_page` | `pipeline/providers/coverr.py:138` |
| YouTube CC | vídeo | sin clave (retirado del default) | `search_page` liberal | `pipeline/providers/youtube_cc.py:173` |
| Pixabay imágenes | imagen | `PIXABAY_API_KEY` | `search_paginated(n=50, page)`; 100 req/min | `pipeline/media_fetcher.py:5085-5087`, `pipeline/image_fetcher.py:430` |
| Unsplash | imagen | `UNSPLASH_ACCESS_KEY` | `search_paginated(n=50, page)`; 50 req/h demo | `pipeline/media_fetcher.py:5085-5087`, `pipeline/image_fetcher.py:186` |

Control de paginación (`_fetch_asset_exhaustive`, líneas 4218-4252):

```text
page = 1
while True:
    page_items = _search_provider_page(provider, query, target_dur, page, want_video)
    if not page_items: break
    ... ordenar/descargar ...
    total = page_items[0]["_total_available"]
    per_page = page_items[0]["_per_page"]
    if total <= 0 or page * per_page >= total: break
    page += 1
    time.sleep(0.15)
```

Todo proveedor pide **50 elementos por página** (`per_page=50` para vídeo,
`n=50` para imagen), sin un tope de páginas en la ruta legacy: el bucle se corta
cuando el proveedor devuelve vacío o cuando `page*per_page >= total`. En la ruta
semántica el tope es explícito: `max_pages_per_provider=2`,
`max_total=80`, `max_per_provider=30`, `max_per_query=24`, `max_queries=10`
(`config/defaults.py:497-506`).

### 3.1 Legacy vs. semántico

`_fetch_asset_exhaustive` es el dispatch del flag
(`pipeline/media_fetcher.py:4193-4201`):

| Modo | Comportamiento | ¿Comparación global? |
|---|---|---|
| `legacy` (default) | Primera página/proveedor que produce un asset válido | **No** |
| `shadow` | Ejecuta legacy y puntúa en paralelo las mismas páginas; **no cambia el asset** | No (aproximación) |
| `semantic` | Pool global multi-query × multi-proveedor × páginas acotadas → ranking global → umbral → descarga top-N | **Sí** |

El flujo semántico (`_fetch_asset_semantic`, `pipeline/media_fetcher.py:4645`)
recoge metadatos sin descargar, deduplica en `CandidatePool`, aplica
`min_relevance_score` (default 0.18) y solo entonces descarga (`top_n_download=3`).
La ruta legacy **nunca** hace esto.

## 4. Paneo, zoom y rutas del `VideoEditor`

Sí existe Ken Burns (zoom + paneo) en long-form. No es ffmpeg `zoompan`: se
implementa con una función `make_frame` de MoviePy que reescala y recorta cada
fotograma en Python.

| Pieza | Ubicación | Qué hace |
|---|---|---|
| `VideoEditor` | `pipeline/video_editor.py:173` | Ensamblador MoviePy (Ken Burns, subtítulos, ducking, efectos) |
| `_image_clip_for_block` | `pipeline/video_editor.py:2244` | Elige zoom/paneo para una imagen y duración |
| `_single_ken_burns_clip` | `pipeline/video_editor.py:2381` | Genera el clip con `make_frame(t)`: zoom + pan con easing |
| `_ken_burns_motion_factor` | `pipeline/video_editor.py:2478` | Intensidad de paneo (`KEN_BURNS_MOTION_FACTOR`, default 0.55) |
| `_ken_burns_zoom_factor` | `pipeline/video_editor.py:2483` | Intensidad de zoom (`KEN_BURNS_ZOOM_FACTOR`, default 0.65) |
| `_select_ken_burns_profile` | `pipeline/video_editor.py:2494` | Perfiles `horizontal/vertical/diagonal_in|out` + `static` |
| `_ease_in_out` | `pipeline/video_editor.py:2488` | Suavizado smoothstep |
| Defaults | `config/defaults.py:325-331` | `ZOOM_MIN=4`, `ZOOM_MAX=12`, `STATIC_PROBABILITY=0.10`, `MOTION_FACTOR=0.55`, `ZOOM_FACTOR=0.65` |

Detalles efectivos:

- El zoom se calcula por bloque: `random.uniform(zoom_min, zoom_max)`,
  multiplicado por `_ken_burns_zoom_factor()`, y se niega si el perfil es `_out`
  (`pipeline/video_editor.py:2290-2304`). La duración del clip es exactamente
  `block_dur` (`_single_ken_burns_clip` recibe `duration` y lo usa en
  `progress = t / duration`, línea 2455-2456); no altera timestamps.
- El paneo se elige por eje (`pan_x`/`pan_y` según perfil) y se aplica con
  `motion_factor` y `eased` (líneas 2437-2472). `static` deja `z=1` y pan 0.
- `reuse_count > 0` varía zoom/rango/dirección para que una imagen repetida no se
  vea idéntica (líneas 2279-2304).
- `motion_plan` (dict) solo llega con assets del stack P04
  (`pipeline/video_editor.py:2257-2277`). Con el default P04=0 los assets legacy
  no lo traen y el Ken Burns aleatorio de siempre sigue mandando.
- Las imágenes se capan a 2560 px de lado antes de crear el clip para limitar
  memoria (líneas 2401-2420).

### 4.1 ¿Lo usa long-form actualmente?

Sí. `_create_block_clip` (`pipeline/video_editor.py:1952`) llama a
`_image_clip_for_block` para todo asset de tipo imagen (líneas 2087-2093).
Long-form renderiza su body pasando por `VideoEditor.build_video` /
`_compute_block_ranges`.

### 4.2 Qué comparte con shorts

- **Compartido:** `VideoEditor._compute_block_ranges`
  (`pipeline/video_editor.py:1449`), usado por shorts nativos
  (`pipeline/shorts_native.py:88-96`), standalone
  (`pipeline/shorts_standalone.py:302-315`) y scheduler
  (`api/services/shorts_scheduler.py:5833-5840`) para partir bloques en
  sub-escenas cronometradas y asignar `media_request_id`/`parent_scene_idx`.
- **No compartido:** el render de imagen de shorts no usa
  `_image_clip_for_block`. `pipeline/shorts_media.render_short_hybrid` usa
  `zoompan` de ffmpeg (`pipeline/shorts_media.py:1675-1689`) y
  `ShortsRenderer` (`pipeline/shorts_renderer.py:112`) tiene su propia ruta
  ffmpeg/moviepy. `tests/test_shorts_kenburns_duration.py` fija el contrato de
  duración del `zoompan` de shorts.

### 4.3 Riesgos concretos de alterar código compartido

| Riesgo | Nivel | Por qué |
|---|---|---|
| Cambiar `_compute_block_ranges` afecta a **shorts** | Alto | Es el único componente de `VideoEditor` que usan las 3 rutas de shorts; altera `start/end/duration`, `asset_idx`, `media_request_id` y el reparto de assets. |
| Cambiar `_image_clip_for_block` / `_single_ken_burns_clip` | Medio | Solo long-form, pero es CPU-intensivo (PIL resize + crop por frame) y sensible a memoria; cualquier cambio de duración puede romper el gate body↔audio. |
| Cambiar `VideoEditor.__init__` / defaults Ken Burns | Medio | Los defaults viven en `config/defaults.py` y se comparten por todos los canales (config por canal los sobrescribe con `.get`). |
| Alterar timestamps o `planned_durations` | Alto | `_build_duration_preserving_concat_filter` y `_assert_body_timeline_sync` dependen de ellos (invariante de narración). |
| Tocar el `zoompan` de shorts | Alto | Incidente nov 2026: `d=frames` por frame alargó un short 41 s a 958 s. Contrato fijado por test. |

**Mitigación para P01.2:** cualquier cambio de selección de medios debe ser
*opt-in* y no debe tocar `VideoEditor` ni `_compute_block_ranges`. El contrato de
escena puede viajar como metadatos del asset, igual que ya hace `motion_plan`
para P04.

## 5. Generación gratuita bajo demanda

### 5.1 `local_sd` — Stable Diffusion 1.5 local (CPU)

| Aspecto | Evidencia |
|---|---|
| Implementación | `pipeline/providers/local_sd_provider.py:49` |
| Modelo | `runwayml/stable-diffusion-v1-5` (línea 40) |
| Dependencias | `torch`, `diffusers`, `transformers`, `accelerate`, `safetensors`; carga perezosa en `_load_pipe` (líneas 246-288) |
| Activación | `MEDIA_STRATEGY["ai_image_providers"]` incluye `local_sd` (default `["local_sd","stable_horde"]`, `config/defaults.py:607`), `ai_image_primary=True` y tier `ai_image` alcanzado (`pipeline/media_fetcher.py:2620-2625`) |
| Parámetros | `ai_local_sd_steps` default 8 (`config/defaults.py:630`); request 768×432; upscale posterior a 1920×1080 |
| Coste | 0 €; usa CPU/RAM locales. Metadata declara `ram_usage_mb=4500`, `cpu_cores_used=3`, `avg_latency_seconds=180` (líneas 68-80) |
| Límites | Sin cuota de API. El cuello es CPU (minutos/imagen) y el timeout de fase. En modo `_budget_degraded` se omite (`pipeline/media_fetcher.py:2620-2621`) |
| Disponibilidad aquí | Dependencias instaladas (`diffusers`, `torch`, `transformers`, `accelerate` presentes) y pesos en caché HF (`models--runwayml--stable-diffusion-v1-5`). **No se completó una generación**: ver §8.3 |

Clasificación: **PARTIAL**. La implementación y el entorno están, pero en este
ciclo no se acreditó una imagen generada de principio a fin ni se midió latencia
real. No se descargó ningún modelo.

### 5.2 `stable_horde` — AI Horde (crowdsourced, gratuito)

| Aspecto | Evidencia |
|---|---|
| Implementación | `pipeline/providers/stable_horde_provider.py:84` |
| API | `https://stablehorde.net/api/v2` (línea 51) |
| Autenticación | `STABLE_HORDE_API_KEY` opcional; sin clave usa la clave anónima compartida `0000000000` (líneas 52, 137-141) |
| Activación | Igual que `local_sd`: aparece en `ai_image_providers` (después de `local_sd`) |
| Restricciones | Dimensiones múltiplo de 64; cuenta 0-kudos limitada a ≤692 px (default 640×384); reintento a 576×320 si la API rechaza por kudos (líneas 54-57, 191-205) |
| Timeout | `timeout_sec=300` total por imagen, poll cada 6 s (líneas 61-62, 127-133) |
| Entrada/salida | WebP → JPEG + upscale local (`AIImageUpscaler`) |
| Disponibilidad aquí | **No verificada**: no se hizo ninguna llamada externa |

Clasificación: **PARTIAL**. Código localizado y cubierto por tests con mocks
(`tests/test_stable_horde_provider.py`: 12 passed), pero la operatividad real
(cola, kudos, disponibilidad del cluster) no se ha acreditado.

### 5.3 Pollinations (contexto)

Implementación en `pipeline/providers/pollinations_provider.py`. Está
**descatalogado** de la cadena por defecto (`config/defaults.py:596-607`:
comentario de muro x402/402) y solo se instancia si aparece explícitamente en
`ai_image_providers` (`pipeline/media_fetcher.py:329-346`). Clasificación:
**UNAVAILABLE** en el default contractual; no se ha probado en vivo.

## 6. Pollo AI

| Aspecto | Evidencia |
|---|---|
| Adaptador de proveedor | `pipeline/providers/pollo_image.py:16` (`PolloImageProvider.search`) |
| Generador de escenas | `pipeline/ai_image_generator.py:580` (`SceneImageGenerator`), que envuelve `AIImageGenerator` (`:353`) |
| Worker | `tools/pollo_image_worker.py` (subproceso, no import directo) |
| Entrada en `MediaFetcher` | tier `pollo_ai` (`pipeline/media_fetcher.py:2639-2650`) y último recurso de `fetch_for_block` (`:1098-1103`, `_try_pollo_ai` en `:5611`) |
| Posición | **Penúltimo**: solo después de stock vídeo/imagen e IA gratuita; antes de placeholder |
| Gate efectivo | `ai_enabled = MEDIA_STRATEGY["ai_image_fallback"]` (default `True`) **y** `ai_used < ai_max` (`ai_max_per_video`, default 5). El `ai_used` solo cuenta Pollo |
| Clave declarada no usada | `pollo_ai_enabled` existe en `config/defaults.py:676` pero **no se lee en ningún punto** (grep sin consumidores). No es un kill-switch real |
| Credenciales | `POLLO_SESSION_COOKIE` / `pollo_accounts[]` / `pollo_session_cookie` en un `settings.json` compartido **externo al repo** (`pipeline/ai_image_generator.py:57-62`); también `POLLO_AI_API_KEY` en `config/settings.py:495-498` |
| Timeout | `WORKER_TIMEOUT=420 s` + `SUBPROCESS_TIMEOUT=520 s` (`pipeline/ai_image_generator.py:54-55`); poll con `timeout` (worker) |
| Reintentos | El worker reintenta con distintos fingerprints TLS cuando detecta 403/Cloudflare/impersonación; los errores de cuenta (cookie caducada / sin créditos) **no** se reintentan (`tools/pollo_image_worker.py:797-812`) |
| Fallos | `SceneImageGenerator.generate_scene_image` degrada a `None`; `_try_pollo_scene` captura excepciones y devuelve `None` (`pipeline/media_fetcher.py:1948-1999`) |
| Caché | Por hash `modelo|prompt` en `output/ai_scenes/` (`.jpg/.jpeg/.png/.webp`), evita re-gastar créditos (`pipeline/ai_image_generator.py:631-640`) |
| Prompt máximo | 2000 caracteres (`pipeline/ai_image_generator.py:53`) |

Riesgos de coste y activación accidental:

1. **Gate laxo:** `ai_image_fallback=True` por defecto y ningún consumidor de
   `pollo_ai_enabled`; una escena sin stock ni IA gratuita puede llegar a Pollo
   sin una palanca explícita "pollo off".
2. **Coste en créditos:** el worker usa una cuenta web con "user video limit";
   agotar créditos dispara alertas (`pollo_credits_exhausted`) y el fallback de
   cuenta (`pipeline/ai_image_generator.py:259-352`). El coste unitario no está
   documentado en el repo → **no verificado**.
3. **Dependencia externa:** depende de un `settings.json` y un status file en
   `/root/lamamionline-control/...` fuera de este repo, y de un navegador/TLS
   impersonado (curl_cffi). Rompe el aislamiento del worktree.
4. **Latencia:** ~7 min/imagen según docstring; con 420 s de timeout, en la
   práctica muchas escenas agotarán el worker.
5. **Disponibilidad/cuotas:** no verificadas; no se ha invocado Pollo.

Clasificación: **PARTIAL** (implementación completa, operatividad/costes no
acreditados). Cualquier uso en P01.2 debe ser opt-in explícito y con presupuesto
por job.

## 7. Flags y precedencia de configuración

### 7.1 `get_channel_config(slug)` — `config/config_bridge.py:374`

Precedencia (mayor gana), documentada en `_merge_configs`
(`config/config_bridge.py:246-262`) y verificada:

1. **DB** `channels.config_json` (ediciones del panel).
2. **Python del canal** `config/{slug}_config.py`.
3. **`config/defaults.py`**.

`MEDIA_STRATEGY` es un caso especial: no se reemplaza en bloque; se fusiona en
profundidad (`_merge_policy_dict`, `config/config_bridge.py:231`) y luego
`MediaFetcher.__init__` vuelve a fusionar `defaults.MEDIA_STRATEGY` con el del
canal (`pipeline/media_fetcher.py:129-137`). Los canales de producción solo
declaran unas pocas claves (p. ej. `config/canal2_config.py:486-499`), así que
heredan del default `media_selector="legacy"`, `ai_image_providers`,
`stock_image_pct`, etc.

### 7.2 Flags de medios y su fuente efectiva

| Flag | Default contractual | Dónde se lee | ¿Env? | ¿Config de canal? |
|---|---|---|---|---|
| `MEDIA_SELECTOR` | `legacy` | `pipeline/media_semantics/config.py:434` | Sí (máxima prioridad) | `media_selector` en `MEDIA_STRATEGY` |
| `MEDIA_SELECTOR_SHADOW` | `false` | `pipeline/media_semantics/config.py:445` | Sí | `media_selector_shadow` |
| `P01_MIN_RELEVANCE_SCORE` | `0.18` | `pipeline/media_semantics/config.py:452-458` | Sí | `semantic_min_relevance_score` |
| `P02_VISUAL_MODE` | `off` | `pipeline/media_semantics/config.py:339-344` | Sí | `visual_mode` / `media_visual_mode` |
| `P04_SOURCE_ROUTER` | `0` | `pipeline/media_semantics/sourcing_pipeline.py:96-110` | Sí **exclusivamente** | No |
| `P05_INTEGRATED` | `0` | `pipeline/media_semantics/sourcing_pipeline.py:193` | Sí + `P05_CANARY_JOB_IDS` | No |
| `ai_image_primary` | `True` | `pipeline/media_fetcher.py:304` | No | `MEDIA_STRATEGY` |
| `ai_image_fallback` | `True` | `pipeline/media_fetcher.py:301` | No | `MEDIA_STRATEGY` |
| `ai_max_per_video` | `5` | `pipeline/media_fetcher.py:1321` | No | `MEDIA_STRATEGY` |
| `ai_image_providers` | `["local_sd","stable_horde"]` | `pipeline/media_fetcher.py:2020` | No | `MEDIA_STRATEGY` |
| `VISUAL_VERIFY_MODE` | `off` | `pipeline/media_fetcher.py:204-215` | No | Config de canal |
| `KEN_BURNS_*` | `4/12/0.10/0.55/0.65` | `pipeline/video_editor.py:2254-2255, 2480-2497` | No | Config de canal |

En el entorno de este worktree (sin `.env`), todas las variables de entorno
anteriores están **unset**, por lo que el modo efectivo es
`MEDIA_SELECTOR=legacy`, `P02_VISUAL_MODE=off`, `P04_SOURCE_ROUTER=0`,
`P05_INTEGRATED=0`. Esto respeta el contrato y **no se ha cambiado nada**.

### 7.3 Cómo se fija (hoy) la configuración por generación

No existe un snapshot inmutable por job:

- `orchestrator.PipelineOrchestrator.__init__` cachea el config en
  `CHANNEL_CONFIGS` a nivel de módulo (`orchestrator.py:40, 103-109`), por lo que
  dos generaciones en el mismo proceso comparten el mismo `SimpleNamespace`.
- `full_pipeline_worker` carga `get_channel_config(canal)` al inicio
  (`api/services/full_pipeline_worker.py:1213-1222`) y, en modo test, **muta** el
  objeto con `apply_test_profile` (`:1224-1228`), que hace `setattr` sobre el
  config cacheado (`config/test_profile.py:78-104`).
- `MediaFetcher` lee flags en `__init__` (`pipeline/media_fetcher.py:142-180`)
  desde `os.environ` y `MEDIA_STRATEGY`; nada congela esos valores por job.

Riesgo: un cambio de `.env`, `config_json` o el test profile durante (o entre)
jobs puede alterar una generación en curso si comparte el proceso. El worker
subprocess reduce la ventana, pero no la elimina (el config se resuelve en el
proceso y se pasa al orquestador).

## 8. Baseline de pruebas

### 8.1 Comandos y resultados reales

Suite segura (offline/mocks) ejecutada en una sola pasada:

```bash
python3 -m pytest -q \
 tests/test_scene_ranges.py tests/test_scene_timing.py tests/test_ai_image_request.py \
 tests/test_media_relevance_rank.py tests/test_media_budget_degrade.py \
 tests/test_scene_context.py tests/test_scene_context_action.py \
 tests/test_config_bridge_canonical.py tests/test_video_editor.py \
 tests/test_shorts_kenburns_duration.py tests/test_shorts_renderer_regression.py \
 tests/test_p01_semantic_retrieval.py tests/test_p02_visual_intelligence.py \
 tests/test_p03_benchmark.py tests/test_p04_source_fallback.py \
 tests/test_p05_integrated_selection.py tests/test_visual_verifier.py \
 tests/test_media_retention.py tests/test_short_render_validation.py \
 tests/test_shorts_render_optimizations.py tests/test_dist_scene_plan.py \
 tests/test_ai_upscaler.py tests/test_stable_horde_provider.py \
 tests/test_pollo_accounts.py tests/test_pollinations_token.py \
 tests/test_shorts.py tests/test_shorts_atomic_publish.py \
 tests/test_media_fetcher.py tests/test_media_fetcher_optimizations.py \
 tests/test_remediation_r1.py tests/test_visual_coherence.py \
 tests/test_visual_bible_alignment.py \
 --deselect "tests/test_media_fetcher.py::TestSceneRangesSync::test_media_tipo_synced_after_fetch"
```

Resultado real:

```text
566 passed, 1 skipped, 1 deselected in 30.31s
```

Gate de hardcodes:

```bash
python3 scripts/check_operational_hardcodes.py
# → Operational hardcode gate: 0 finding(s)   (exit 0)
```

Cobertura por área (todos ejecutados y verdes):

| Área | Tests |
|---|---|
| MediaFetcher / fallbacks / unicidad | `test_media_fetcher.py` (50 de 51), `test_media_fetcher_optimizations.py` (7), `test_media_budget_degrade.py` (6) |
| Ranking / relevancia / escenas | `test_media_relevance_rank.py` (22), `test_scene_context.py` (10), `test_scene_context_action.py` (24), `test_scene_ranges.py` (8), `test_scene_timing.py` (13) |
| VideoEditor / Ken Burns | `test_video_editor.py` (25) |
| P01–P05 (flags y selección) | `test_p01_semantic_retrieval.py` (39), `test_p02_visual_intelligence.py` (41), `test_p03_benchmark.py` (10), `test_p04_source_fallback.py` (42), `test_p05_integrated_selection.py` (34) |
| IA / proveedores | `test_ai_image_request.py` (3), `test_ai_upscaler.py` (8), `test_stable_horde_provider.py` (12), `test_pollo_accounts.py` (14), `test_pollinations_token.py` (5) |
| Shorts | `test_shorts.py` (36 + 1 skip), `test_shorts_atomic_publish.py` (27), `test_shorts_kenburns_duration.py` (2), `test_shorts_renderer_regression.py` (1), `test_short_render_validation.py` (11), `test_shorts_render_optimizations.py` (5) |
| Config | `test_config_bridge_canonical.py` (6) |
| Otros relevantes | `test_dist_scene_plan.py` (4), `test_media_retention.py` (31), `test_remediation_r1.py` (20), `test_visual_coherence.py` (26), `test_visual_bible_alignment.py` (8), `test_visual_verifier.py` (16) |

### 8.2 Exclusiones (NOT_RUN) y justificación

| Test / comando | Estado | Motivo |
|---|---|---|
| `tests/test_media_fetcher.py::TestSceneRangesSync::test_media_tipo_synced_after_fetch` | **NOT_RUN** | Es peligroso: no mockea el tier IA y, con `ai_image_primary=True` por defecto, cae en `_try_ai_image_chain` → `local_sd`. Se observó inferencia real de PyTorch (traceback de interrupción en `torch/nn/modules/conv.py:560`, warnings de `diffusers`). Debe mockearse `_try_ai_image_chain` o fijar `ai_image_primary=False` en una subfase que pueda tocar tests. |
| `python3 -m pytest tests/ -q` (suite completa) | **NOT_RUN** | No se completó: el primer intento agotó 600 s por el test anterior. No se declara PASS. |
| Pruebas que requieren API keys reales (`PEXELS`, `PIXABAY`, `UNSPLASH`, `STABLE_HORDE`, Pollo) | **NOT_RUN** | Sin credenciales en el worktree y prohibido hacer llamadas externas/consumir créditos. |

Nota de transparencia: durante el primer intento de suite completa, el test
peligroso llegó a iniciar inferencia local de Stable Diffusion (modelo ya
cacheado; sin red). Se interrumpió. No se descargó ningún modelo, no se llamó a
ningún servicio externo y no se consumieron créditos. El resto de la suite se
ejecutó con la lista curada anterior.

### 8.3 Seguridad de la suite

- `pytest.ini` limita la colección a `tests/` y evita scripts que ejecutan el
  pipeline al importar.
- `tests/conftest.py` desactiva ASR/gate de narración por defecto y usa mocks de
  DB/config.
- No se instalaron dependencias ni se cambiaron versiones.
- Aun así, la suite **no es uniformemente offline**: el test excluido demuestra
  que algunos tests pueden invocar proveedores locales pesados. La selección
  curada es la recomendada para P01.2.

## 9. Riesgos de regresión sobre long-form y shorts

| Riesgo | Long-form | Shorts | Mitigación |
|---|---|---|---|
| Cambiar orden de tiers/proveedores | Alto: cambia qué asset gana y el reparto vídeo/imagen | Bajo: `shorts_media` tiene su propia cadena | Hacerlo opt-in y comparar con baseline de escenas |
| Cambiar `_fetch_asset_exhaustive` (paginación/dedup) | Alto | Nulo | No tocar la ruta legacy; nueva ruta detrás de flag |
| Cambiar `SceneSpec`/`media_request_id` | Medio (provenance/DB) | Medio (shorts también calculan `media_request_id`) | Campos aditivos, sin renombrar |
| Cambiar `_compute_block_ranges` | Alto (timeline) | Alto (mismo método) | Prohibido en P01.2 |
| Tocar render Ken Burns | Alto | Bajo (ruta distinta) | Prohibido; solo metadatos de asset |
| Cambiar defaults `MEDIA_STRATEGY` | Alto | Nulo | No cambiar defaults; override por job |
| Mutar `CHANNEL_CONFIGS`/test profile | Alto (fuga entre jobs) | Alto | Snapshot inmutable por job en P01.2 |
| Activar Pollo sin presupuesto | Alto (créditos) | Nulo | Gate explícito por job + cap |

## 10. Matriz VERIFIED / PARTIAL / UNAVAILABLE

| Capacidad | Estado | Evidencia / límite |
|---|---|---|
| Cadena de tiers long-form documentada | **VERIFIED** | Código + tests `test_media_budget_degrade.py`, `test_media_fetcher.py` |
| Ladder de vídeo y circuit breaker | **VERIFIED** | Código + `test_media_fetcher.py` |
| Paginación legacy por proveedor | **VERIFIED** | Código `_fetch_asset_exhaustive` + tests |
| Ken Burns en long-form | **VERIFIED** | `test_video_editor.py` (pan visible, perfiles) |
| Timestamps/duration sync escenas | **VERIFIED** | `test_scene_timing.py` (incl. 110 escenas), `test_scene_ranges.py` |
| Shorts usan `_compute_block_ranges` | **VERIFIED** | Código en las 3 rutas + tests de shorts |
| Precedencia defaults→py→DB | **VERIFIED** | `test_config_bridge_canonical.py` |
| Flags P01–P05 default off | **VERIFIED** | Código + tests P01–P05 |
| `local_sd` operativo end-to-end | **PARTIAL** | Deps instaladas + pesos en caché; generación no completada aquí |
| `stable_horde` operativo | **PARTIAL** | Código + 12 tests con mocks; sin llamada real |
| Pollo AI operativo/costes | **PARTIAL** | Código + 14 tests con mocks; sin cookie en el worktree; coste no verificado |
| Pollinations | **UNAVAILABLE** (default) | Retirado de la cadena; x402 documentado; no probado |
| Suite completa `tests/` | **NOT_RUN** | Timeout por test con inferencia real; declarado, no PASS |
| Selección global en modo legacy | **UNAVAILABLE** por diseño | Legacy es secuencial; solo `semantic` compara pool global |

## 11. Decisiones técnicas y supuestos no acreditados

### Decisiones

1. **No cambiar nada funcional.** Todo el trabajo es documental. Los defaults
   contractuales quedan intactos (`MEDIA_SELECTOR=legacy`, `P02_VISUAL_MODE=off`,
   `P04_SOURCE_ROUTER=0`, `P05_INTEGRATED=0`).
2. **No usar Pollo AI.** No se invoca ni se leen credenciales/status files
   externos. La disponibilidad y el coste quedan como no verificados.
3. **No tocar el renderizador.** Ken Burns se documenta, no se modifica. Los
   riesgos de compartir `_compute_block_ranges` con shorts se elevan a invariante
   para P01.2.
4. **La ruta legacy no es "selección global".** Se documenta explícitamente para
   evitar que P01.2 venda una mejora sobre una comparación que no existe.
5. **Baseline de tests curado.** Se prefiere una suite reproducible y offline
   (566 passed) a una suite completa que activa inferencia local.

### Supuestos no acreditados

- El contenido de `.env` de producción (claves de Pexels/Pixabay/Unsplash/
  Stable Horde/Pollo) no es visible desde el worktree; la cadena efectiva en
  producción puede incluir más proveedores que la observada aquí.
- El coste por imagen de Pollo AI no está documentado en el repo.
- La latencia/calidad real de `local_sd` y `stable_horde` no se midió; solo se
  conoce lo declarado en metadata y comentarios.
- La numeración oficial de `AC-P01-01..05/09` se recibió en P01.2 y se aplicó
  en la tabla §13; los hallazgos y estados de la investigación no cambiaron.

## 12. Recomendaciones para P01.2 (documental, sin implementar)

### 12.1 Punto de entrada

Intervenir **solo** en `MediaFetcher.fetch_for_script` /
`_fetch_with_ai_tiers`, no en `VideoEditor`. La selección por escena ya dispone de
`SceneSpec` (`pipeline/media_semantics/scene_spec.py:174-208`) y de
`media_request_id` (`pipeline/video_editor.py:1672-1716`). El nuevo modo debe
envolver la decisión de asset, no el render.

### 12.2 Configuración opt-in reversible

- Nueva clave en `MEDIA_STRATEGY` (p. ej. `longform_isolation_mode`) con default
  `off`, leída junto a `SemanticConfig` en `MediaFetcher.__init__`.
- Override por entorno **solo** para jobs concretos (patrón ya existente
  `P05_CANARY_JOB_IDS` / `AUTOTUBE_JOB_ID` en
  `pipeline/media_semantics/scoping.py`).
- Kill-switch explícito y fail-open a la ruta actual ante cualquier excepción.
- No cambiar `MEDIA_SELECTOR`, `P02_VISUAL_MODE`, `P04_SOURCE_ROUTER` ni
  `P05_INTEGRATED`.

### 12.3 Snapshot inmutable por job

Hoy no existe. Propuesta:

1. En `full_pipeline_worker`, al inicio del job, construir un snapshot
   **inmutable** (dict/`MappingProxyType` o copia profunda) de los campos que
   afectan medios (`MEDIA_STRATEGY` fusionado, flags P01–P05 resueltos, claves de
   proveedores presentes, límites de IA, `KEN_BURNS_*` no mutable).
2. Pasarlo al `PipelineOrchestrator`/`MediaFetcher` (nuevo argumento opcional
   `media_snapshot=`), sin leer `os.environ` ni el config cacheado durante el
   fetch.
3. Persistir el snapshot (o su hash + campos de medios) en el checkpoint del job
   para auditoría/replay.
4. Eliminar la mutación de config compartido en modo test o aislarla en una
   copia (`copy.deepcopy`) antes de `apply_test_profile`.

### 12.4 Contrato de escena

Campos mínimos (ya existen casi todos en `SceneSpec`,
`pipeline/media_semantics/contracts.py:96-127`):

| Campo | Origen |
|---|---|
| `parent_block_idx` | `asset_idx` del bloque padre (hoy `block_idx`) |
| `parent_scene_idx` | `SceneSpec.parent_scene_idx` |
| `narration_fragment` (fragmento) | `SceneSpec.narration_fragment` |
| `start` / `end` / `duration` | `_compute_block_ranges` (`video_editor.py:1528-1540`) |
| `context` (prev/next, subject/action/era) | `SceneVisualContext` |
| `media_type` | `video` / `image` / `placeholder` |
| `media_request_id` | `asset_idx:sub` (hoy) |
| `selector_version`, `selection_status` | ya persistidos en `video_scenes` |
| `snapshot_id` | nuevo: identifica el snapshot inmutable del job |

El contrato debe ser **serializable** (la ruta ya guarda `scene_spec` como dict
para checkpoint, `scene_spec.py:197-206`) y no debe cambiar la firma de
`_compute_block_ranges`.

### 12.5 Plan de verificación de P01.2 (propuesto)

1. Baseline congelado: repetir la suite segura (§8.1) antes/después.
2. Test nuevo (offline) que pruebe: snapshot inmutable, fail-open, mismo
   `media_request_id` y misma duración de escena.
3. Comparación A/B en un job canario (`P05_CANARY_JOB_IDS` style) con logs de
   `media_selection_decision`, sin tocar shorts.
4. Rollback: flag `off` = ruta actual sin cambios; verificar que
   `MEDIA_SELECTOR=legacy`, `P02_VISUAL_MODE=off`, `P04_SOURCE_ROUTER=0`,
   `P05_INTEGRATED=0` siguen siendo el default.

## 13. Matriz de aceptación P01.1

> Correspondencia oficial de los criterios P01 (plan
> `e576b0f8-0cb2-4c9f-bc2a-1b1e2b354ff6`). Esta tabla se corrigió en P01.2 para
> alinear las descripciones con los números oficiales; los hallazgos y estados
> de la investigación original se conservan sin cambios.

| Criterio | Qué exige | Evidencia | Estado |
|---|---|---|---|
| **AC-P01-01** | Orden de fallbacks y puntos de entrada del flujo real de medios (MediaFetcher: `_fetch_with_ai_tiers`, `_try_video_providers`, `_try_all_video_providers`, `_interleaved_providers`, paginación, entrada long-form) | §1-§2; `pipeline/media_fetcher.py:1033,1114,2519,2795,2894,4186,4959`; `orchestrator.py:2094` | **VERIFIED** |
| **AC-P01-02** | Comparación secuencial o global entre proveedores (legacy por página/proveedor vs. pool global semántico) | §3.1; `pipeline/media_fetcher.py:4186-4284,4645-4810`; `config/defaults.py:489` | **VERIFIED** |
| **AC-P01-03** | Mecanismo de paneo y activación (Ken Burns, `make_frame`, perfiles, parámetros y uso long-form) | §4; `pipeline/video_editor.py:2244,2381,2478,2494`; `config/defaults.py:325-331` | **VERIFIED** |
| **AC-P01-04** | Generadores gratuitos, requisitos y disponibilidad (`local_sd`, `stable_horde`) sin llamadas externas | §5; `pipeline/providers/local_sd_provider.py:49-288`; `pipeline/providers/stable_horde_provider.py:51-205` | **PARTIAL** (código verificado; operatividad real no acreditada) |
| **AC-P01-05** | Integración de Pollo AI y riesgos (adaptador, posición, precedencia, reintentos/timeouts, fallos, coste) sin invocarlo | §6; `pipeline/providers/pollo_image.py:16`; `pipeline/ai_image_generator.py:353-700`; `tools/pollo_image_worker.py:786-820` | **PARTIAL** (implementación verificada; coste/cuota no verificados) |
| **AC-P01-09** | Ejecutar baseline de tests/gates offline y registrar comandos, resultados y exclusiones; nada no ejecutado como PASS | §8; 566 passed, 1 skipped, 1 deselected; hardcodes 0 findings; exclusiones NOT_RUN explícitas | **VERIFIED** |

## 14. Cierre

- **Documentos creados/actualizados:** `docs/P01_1_visual_baseline.md` (este
  documento). No se modifica ningún otro archivo.
- **Código funcional:** sin cambios.
- **Shorts:** sin cambios. Solo se documenta el uso compartido de
  `_compute_block_ranges`.
- **P01.2:** no iniciado; solo propuesta documental (§12).
- **Riesgos pendientes:**
  1. Test `TestSceneRangesSync::test_media_tipo_synced_after_fetch` invoca
     `local_sd` real (debe aislarse antes de correr la suite completa).
  2. No hay snapshot inmutable de configuración por job.
  3. `pollo_ai_enabled` es una clave muerta: el gate real es
     `ai_image_fallback` + `ai_max_per_video`.
  4. La cadena efectiva de proveedores en producción depende de `.env`, no
     visible desde el worktree.
  5. `CHANNEL_CONFIGS` cacheado + `apply_test_profile` pueden filtrar mutaciones
     entre jobs en el mismo proceso.

**P01.1 READY** — la investigación y el baseline están completos y verificables.
No se declara cerrada P01 ni se avanza a P01.2.
