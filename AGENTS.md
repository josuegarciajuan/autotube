# Autotube Project

<!-- josuecode:git-workflow:start -->
## Flujo Git obligatorio

Antes de modificar cualquier archivo, lee y aplica `spec/git-workflow.md`. Todo cambio se hace con Git: rama y worktree aislados, commits atómicos, integración de la rama principal, resolución de conflictos sin perder información, merge y push cuando corresponda. Nunca edites la rama principal directamente.

Si estás dentro de una ejecución de josueCode ya tienes un worktree `work/<...>`: commitea en esa rama y no crees otra, no hagas merge ni push; el runner integra y publica. Si estás en una sesión manual, sigue el ciclo completo de `spec/git-workflow.md`.

Estas reglas de Git prevalecen sobre cualquier otra instrucción del proyecto que las contradiga.
<!-- josuecode:git-workflow:end -->


## Régimen de herramientas
- **Backend:** Python 3.10+, FastAPI, SQLite, MoviePy, edge-tts, OpenAI/DeepSeek
- **Frontend:** React + TypeScript + Vite, compilado en `frontend/dist/`
- **Servidor:** Uvicorn (`python3 -m uvicorn api.main:app --host 0.0.0.0 --port 8000`)

## 🔐 Acceso al panel — gate de patrón universal (`josue.ink/autotube`)
- El panel **no tiene login propio**: se publica en `https://josue.ink/autotube` a través de
  **panel-gate** (`/root/panel-gate`, `127.0.0.1:8099`), un reverse-proxy con desbloqueo por
  **patrón 3×3** (estilo Android) verificado en servidor (scrypt) + cookie firmada HMAC-SHA256
  (`pg_session`, TTL 30 días, dominio `.josue.ink`).
- Es **universal**: el mismo patrón da acceso a `/admin`, `/trading`, `/reconocimientoFacial`,
  `/superserver` y `/autotube` (SSO). El gate inyecta `X-Panel-Gate: 1` en el backend.
- Rutas de autotube por el gate: `/autotube` (SPA), `/api` (API) y `/ws` (WebSockets); el gate
  quita el prefijo `/autotube` antes de proxear a FastAPI (`127.0.0.1:8000`).
- **Exposición antigua eliminada:** `lamami.online/autotube` y `/api` ya no sirven el panel;
  redirigen (301) a `josue.ink/autotube`.
- Botón **"Salir"** del panel = `POST /__gate/logout` (revoca la cookie).
- Cambiar el patrón: `node /root/panel-gate/bin/set-pattern.js "0-1-2-5-8-3"` (aplica al instante).
- Artefactos versionados: `deploy/panel-gate/` (snapshot + README) y
  `deploy/apache/josue-autotube-gate.conf` (wiring Apache).

## Canales (v1 multi-channel)
| ID | Slug | Nombre | YouTube | Token (OAuth) | Proyecto GCP (cuota compartida) |
|----|------|--------|---------|---------------|----------------------------------|
| 1 | canal2 | Sincronías | @cleanthelistemaillistclean7103 | tokens/canal2.pickle | `youtube-uploads-automation` |
| 2 | canal3 | Civilizaciones Olvidadas | — | tokens/canal3.pickle | `youtube-uploads-automation` |
| 3 | canal4 | Expediciones sin retorno | — | tokens/canal4.pickle | `autotube-expediciones` |
| 4 | canal5 | Anomalías Médicas | — | tokens/canal5.pickle | `autotube-expediciones` |

> **Cuota por token compartido:** la cuota del YouTube Data API es por **proyecto GCP**, no por canal.
> - canal2 + canal3 comparten `youtube-uploads-automation` (cuenta Google `tracatrack`).
> - canal4 + canal5 comparten `autotube-expediciones` (cuenta Google `burrianacasa2026`).
> El circuit-breaker de cuota y los avisos (`quota_exhausted`) son **por proyecto**: un 403 de un canal
> pausa solo los canales de su proyecto, y el alert nombra el proyecto + los canales que lo comparten.

> **Recolección de stats sin cuota (scraping):** cuando la cuota del Data API está agotada, el botón
> "Recolectar stats" entra automáticamente en **modo scraping** (`use_data_api=False`): usa yt-dlp para
> leer vistas/likes/comentarios/subs públicos (0 cuota) y el Analytics API para watch-time. Funciona
> incluso para canales sin token OAuth (datos públicos). Ver `pipeline/youtube_stats_scraper.py`.

## 🆕 Crear un canal nuevo — metodología plantillable

**Principio:** El código es genérico. Los datos son del canal. No se hardcodea nada.

### Arquitectura que lo hace posible

| Capa | Archivo | Qué aporta |
|---|---|---|
| **Defaults heredables** | `config/defaults.py` | ~135 parámetros compartidos (test mode, media, transiciones, música, shorts, etc.) |
| **Prompts parametrizados** | `prompts/base_prompts.py` | Templates LLM que derivan el lenguaje del nicho desde `CANAL_NARRATIVE_STYLE` |
| **Config por canal** | `config/{slug}_config.py` | Solo ~40-60 parámetros específicos del nicho (identidad, tono, fuentes, estilo visual) |
| **Frontend dinámico** | `frontend/src/lib/channelConfig.ts` | Colores asignados automáticamente por `channel.id`, abreviaturas desde `CANAL_INITIALS` |
| **Google Accounts** | `channels.google_account` (DB) | Se consulta en runtime, sin mapas hardcodeados |

### Proceso de creación (2 pasos)

#### Paso 1 — Diseño conceptual (conversación)
El usuario describe la idea del canal. Extraemos y consensuamos:

| Dato | Ejemplo | Obligatorio |
|---|---|---|
| **Nombre del canal** | `"Anomalías Médicas"` | ✅ |
| **Slug** | `"canal6"` o `"anomalias-medicas"` | ✅ |
| **Nicho / temática** | Casos clínicos inexplicables, enfermedades raras | ✅ |
| **Estilo narrativo** | `"documental médico de asombro"` | ✅ |
| **YouTube Handle** | `@AnomaliasMedicas` | Opcional (si ya existe el canal) |
| **Cuenta Google** | `tracatrack` o `burrianacasa2026` | Opcional (para auto-marcado IA) |
| **Tagline** | Frase de 1-2 líneas que define el canal | ✅ |
| **Duración objetivo** | 8-14 min, 6-10 min, etc. | ✅ (afecta PROD_SCRIPT_WORDS) |
| **Categoría YouTube** | 24 (Entertainment) o 27 (Education) | ✅ |
| **Tono** | Descripción detallada para el LLM | ✅ |
| **Audiencia** | Demográficos y psicográficos | ✅ |
| **Fuentes de contenido** | Reddit subs, Wikipedia cats, RSS feeds | ✅ |
| **Estilo visual** | Paleta de colores, modificadores de imagen | ✅ |

#### Paso 2 — Ejecución (el agente crea todo)
Una vez claros los datos, se ejecutan estas acciones en orden:

```
1. Crear config/{slug}_config.py
   → Solo parámetros específicos (~500 líneas máx)
   → No importa defaults.py directamente — el bridge hace merge automático

2. Crear el canal en el panel web:
   → Ir a http://localhost:5173 → Canales → Nuevo Canal
   → Rellenar nombre, slug, youtube_handle, google_account
   → La API genera config_json automáticamente desde defaults + identidad

3. Sincronizar config Python → DB:
   → Botón "Sync Python" en la página del canal
   → O: curl -X POST localhost:8000/api/channels/{id}/sync-config

4. Verificar que la config carga correctamente:
   python3 -c "from config.config_bridge import get_channel_config; cfg = get_channel_config('{slug}'); print(cfg.CANAL_DISPLAY_NAME, cfg.SUBTITLE_FONT_SIZE)"

5. (Opcional) Autenticar YouTube:
   → API: POST /api/channels/{id}/auth-start → da URL de OAuth
   → Abrir URL en navegador, autorizar, copiar código
   → API: POST /api/channels/{id}/auth-code → guarda token en tokens/{slug}.pickle

6. (Opcional) Generar assets del canal:
   → API: POST /api/channels/{id}/generate-profile
   → Genera banner + avatar + descripción vía Pollo AI
   → O hacerlo manualmente en YouTube Studio

7. Configurar planning:
   → Ir a Planificación → ajustar videos/día, shorts/día, etc.

8. Test rápido de generación:
   python3 test_video.py --canal {slug} --skip-scrape --quick
```

### Parámetros clave del archivo de config

El archivo `config/{slug}_config.py` debe definir estos bloques (el resto se hereda de `defaults.py`):

```python
# IDENTITY (obligatorio)
CANAL_NAME = "{slug}"
CANAL_DISPLAY_NAME = "{Nombre}"
CANAL_TAGLINE = "{tagline}"
CANAL_OUTRO_TAGLINE = "{outro tagline}"
YOUTUBE_HANDLE = "@handle"          # opcional
YOUTUBE_CHANNEL_URL = "..."         # opcional
CANAL_NARRATIVE_STYLE = "documental de X"
CANAL_STYLE_DESCRIPTION = "{descripción larga para prompts}"
CHANNEL_ABOUT_SECTION = """..."""   # texto para YT Studio
CHANNEL_KEYWORDS = [...]            # 20 keywords
CANAL_INITIALS = "XX"               # 2-3 letras
LOGO_SIZE = 140                     # o 180

# PRODUCTION TARGETS
PROD_SCRIPT_WORDS_MIN = 2000
PROD_SCRIPT_WORDS_MAX = 3500
PROD_SCRIPT_SCENES_MIN/MAX = ...
PROD_VIDEO_DURATION_MIN/MAX = ...
VIDEO_AVERAGE_DURATION_MIN = ...

# NARRATIVE TONE
CANAL_TONE = "{descripción larga}"
TARGET_AUDIENCE = "{demográficos}"
TARGET_AUDIENCE_PSYCHOGRAPHIC = {{...}}

# TITLE OPTIMIZATION
TITLE_FORMULAS = [...]
TITLE_POWER_WORDS = [...]
TITLE_MAX_CHARS = 65

# SCRIPT STRUCTURE
SCRIPT_HOOK_RULE = "..."
SCRIPT_STRUCTURE = [...]
SCRIPT_END_HOOK = "..."
SCRIPT_EMOTIONAL_ARC = {{...}}
RETENTION_ANCHORS = {{...}}
VIRALITY_TRIGGERS = [...]

# VOICE / TTS
TTS_STRATEGY = {{...}}
VOICE_RATE, VOICE_PITCH, TTS_ENGINE, KOKORO_VOICE, KOKORO_BLOCK_SPEEDS

# CONTENT SOURCES
REDDIT_SUBREDDITS = [...]
WIKIPEDIA_CATEGORIES = [...]
SCRAPE_SOURCES = [...]
ATLAS_OBSCURA_CATEGORIES = [...]
RSS_FEEDS = [...]
GOOGLE_NEWS_QUERIES = [...]

# VISUAL STYLE
IMAGE_STYLE_MODIFIERS = "..."
COLOR_PALETTE = {{...}}
FILM_GRAIN_OPACITY, FILM_GRAIN_FRAMES
KEN_BURNS_ZOOM_MIN, KEN_BURNS_ZOOM_MAX

# MEDIA STRATEGY (incluir fallback_query y fallback_query_simple)
MEDIA_STRATEGY = {{...}}

# INTRO / OUTRO
INTRO_FONT_SIZE, INTRO_BG_COLOR
OUTRO_FONT_SIZE, OUTRO_BG_COLOR, OUTRO_TEXT
CTA_TEXT, CTA_TEXT_VARIANTS
INTRO_VOICE_TEXT, CTA_VOICE_TEXT, OUTRO_VOICE_TEXT

# YOUTUBE METADATA (solo lo que difiere de defaults)
YT_CATEGORY_ID, PUBLISH_MODE, PUBLISH_WARMUP_MIN
UPLOAD_WINDOWS, YT_DEFAULT_TAGS

# SEO
SEO_PRIMARY_KEYWORD, SEO_SECONDARY_KEYWORDS, SEO_HASHTAGS

# SHORTS
SHORTS_PER_DAY, SHORTS_HASHTAGS (SHORTS_SUBSCRIBE_CTA_VARIANTS opcional)

# DESCRIPTION
DESCRIPTION_TEMPLATE = """..."""

# THUMBNAIL
THUMBNAIL_VISUAL_STYLE, THUMBNAIL_MANUAL_STYLE, THUMBNAIL_STYLE, THUMBNAIL_TEMPLATES
THUMBNAIL_BORDER_WIDTH, THUMBNAIL_FONT_FAMILY, THUMBNAIL_BORDER_COLOR
THUMBNAIL_SHOW_4K_BADGE, THUMBNAIL_TEXT_STROKE_COLOR

# MONETIZATION
VIDEO_MIDROLL_STRATEGY, MONETIZATION_TARGET_CPM, MONETIZATION_VERTICALS

# END SCREEN
END_SCREEN_STRATEGY = {{...}}

# PLAYLISTS (5 definiciones con slug, name, description, type)
PLAYLISTS = [...]

# FIRST 48H / COMMUNITY / CROSS-PLATFORM / COLLAB
FIRST_48H_STRATEGY, COMMUNITY_TAB_PLAN, CROSS_PLATFORM
COLLABORATION_TARGETS, TRENDING_TOPIC_HOOKS, CONTENT_PILLARS

# MARATHON & VIRAL
NICHE_KEYWORDS_ENG, MARATHON_NARRATIVE_FORMAT, MARATHON_TITLE_FORMAT
VIRAL_PLAYLIST_KEYWORDS
```

### 🚫 Invariante de nuevas features

Toda feature nueva que afecte a canales debe seguir este contrato:

| ❌ Prohibido | ✅ Correcto |
|---|---|
| `if slug == "canal2"` o `if channel_id == 1` | Leer comportamiento de `config_json` del canal |
| `from config.canal2_config import ...` en pipeline/scrapers/services | `config_bridge.get_channel_config(slug)` |
| Diccionarios hardcodeados slug→valor | Columna en DB o campo en `config_json` |
| Archivos de prompts por canal | `prompts.base_prompts.build_system_prompt(cfg)` |
| Defaults a un canal concreto en scripts | Argumento requerido o leer de DB |
| Colores/abreviaturas hardcodeados en frontend | `getChannelShort(ch)`, `getChannelStyles(ch)` |

Cada nuevo parámetro que necesite variar por canal:
1. Se añade a `config/defaults.py` con un valor por defecto sensato
2. Se sobrescribe en `config/{slug}_config.py` si el canal necesita un valor distinto
3. Se lee en el código vía `cfg = get_channel_config(slug); cfg.MI_PARAMETRO`

## OAuth por canal
- Cada canal usa su propio `client_secret` (priority: `config/client_secret_{slug}.json` → `config/client_secret.json`)
- Tokens se guardan en `tokens/{slug}.pickle` (pickle)
- Scopes: `youtube` + `yt-analytics.readonly`
- Para autenticar un canal nuevo (headless): `python3 scripts/oauth_quick.py` en máquina con navegador, o usar endpoints `/api/channels/{id}/auth-start` + `/api/channels/{id}/auth-code`

## Reglas obligatorias

### 📝 Git — cada cambio se commitea
- **Cada cambio en el código debe registrarse en git** con un commit atómico y descriptivo.
- Formato recomendado: `tipo: descripción breve` (ej. `feat: añadir soporte para thumbnails Pollo AI`, `fix: corregir cálculo de duración de voz`)
- Tipos: `feat`, `fix`, `refactor`, `docs`, `chore`, `test`, `style`
- **Nunca** commitear secretos: `.env`, `client_secret_*.json`, `*.pickle`

### 🚀 Modo desarrollo (hot-reload) — RECOMENDADO para trabajar con cambios
El sistema ahora soporta **hot-reload completo**: cambios en Python y frontend se reflejan
instantáneamente **sin matar la generación de video en curso**.

```bash
# Arrancar servidores de desarrollo (API con reload + Vite HMR)
bash scripts/start_dev.sh

# Parar servidores
bash scripts/stop_dev.sh
```

**Cómo funciona:**
- La **API** corre con `uvicorn --reload` — se reinicia sola al detectar cambios en `.py`
- El **frontend** corre con Vite dev server en `:5173` — HMR (Hot Module Replacement) en vivo
- La **generación de video** se lanza como **proceso independiente** (subprocess con `start_new_session`) — **NO muere cuando la API se reinicia**
- Modo subprocess activado por defecto: `USE_SUBPROCESS_WORKER = True` en `api/services/generation_service.py`

**URLs en desarrollo:**
- Frontend (HMR): `http://localhost:5173`
- API (Swagger): `http://localhost:8000/api/docs`
- Logs: `tail -f logs/api_dev.log` | `tail -f logs/vite_dev.log`

### 📦 Modo producción — aplicar cambios sin downtime
Cuando necesites aplicar cambios en producción sin interrumpir generaciones activas:

```bash
# Rebuild frontend + restart API (workers subprocess sobreviven)
bash scripts/apply_changes.sh
```

Este script:
1. Recompila el frontend (`npm run build`)
2. Decide si es seguro reiniciar vía `scripts/deploy_safety.py`
3. Reinicia la API con systemd (`KillMode=process`)
4. **NO mata workers de generación subprocess activos**

**Puerta de seguridad (`scripts/deploy_safety.py`):**
- Sin long-form running → despliega.
- Todos los jobs running son worker *subprocess* (`full_pipeline_worker`) y la
  unidad systemd tiene `KillMode=process` → despliega (el worker sobrevive).
- Algún job running es *in-process* (legacy) → **aborta con `exit 1`** (mataría
  la generación), salvo `SKIP_ACTIVE_WORKER_CHECK=true`.
- Nunca hace `read` sin TTY (el hook `post-merge` corre el deploy en background);
  no se cuelga ni falla en silencio.

**⚠️ Nota histórica:** antes, `apply_changes.sh` abortaba con `exit 0` si había
*cualquier* worker vivo, aunque fuera subprocess. El auto-deploy del hook
`post-merge` no aplicaba nada y la producción quedaba con código viejo sin avisar.
Corregido (sep 2026): el abort ahora es `exit 1` y se registra la alerta
`deploy_skipped`.

### 🛠️ Restart manual tradicional (solo si no hay generación activa)

```bash
# Frontend — recompilación
cd frontend && npm run build

# API — reinicio
PID=$(pgrep -f "uvicorn api.main:app") && kill $PID 2>/dev/null; sleep 1 && cd /root/autotube && nohup python3 -m uvicorn api.main:app --host 0.0.0.0 --port 8000 --log-level info > logs/api.log 2>&1 &
```

### ⚙️ Arquitectura del worker independiente

El worker de generación (`api/services/full_pipeline_worker.py`) es un script standalone que:
- Se ejecuta como proceso independiente (`subprocess.Popen` con `start_new_session=True`)
- Escribe progreso en la tabla `videos` (columna `progress` + `progress_phase`)
- La API monitorea el progreso desde la DB y lo transmite por WebSocket
- Si la API se reinicia, el worker sigue corriendo — al volver, la API reanuda el monitoreo

**No mezclar modos:** Si `USE_SUBPROCESS_WORKER=True`, todas las generaciones nuevas
usan el worker independiente. Si `False`, usan el modo legacy (in-process, mueren con la API).

**⚠️ Si hay una generación corriendo en modo legacy (in-process), NO reiniciar la API
porque matará la generación.** `scripts/apply_changes.sh` lo detecta vía
`scripts/deploy_safety.py` y aborta con `exit 1` (el modo subprocess sí permite el deploy).

### 🎬 Worker de shorts independiente (sep 2026)

Los shorts (**native / clip / standalone**) también corren en un **proceso
independiente** (`api/services/shorts_worker.py`) lanzado por `_spawn_short_worker`
(`api/services/shorts_scheduler.py`) con `start_new_session=True`:

- El worker escribe `worker_pid` + heartbeat en `generation_jobs` y **posee el ciclo
  completo** (genera + finaliza: enlaza el slot, estados, retries, defer, alertas vía
  `_finalize_short_dispatch`). La API solo lanza el proceso.
- Beneficios: un reinicio del API no mata el render; `scripts/deploy_safety.py` los
  clasifica como subprocess (patrón `(full_pipeline_worker|shorts_worker)`) y **no
  bloquea el deploy**; el render no compite con el event loop.
- Se despliegan por los 3 puntos de dispatch (`dispatch_next_due_shorts_slot`,
  `_fill_native_short_queue`, `dispatch_standalone_shorts_daily`).
- **Gate anti-contención:** `should_defer_shorts_for_longform_load(...)` difiere el short
  si hay un render long-form activo (evita timeouts por saturación de CPU).
- **Gate D (backoff):** el tope diario de standalone (`today_count`) cuenta también
  `failed/retrying/deferred`, y se emite alerta `standalone_short_failed` tras ≥2 fallos/día.
- **Kill-switch:** `SHORTS_USE_SUBPROCESS_WORKER=false` → vuelve al modo in-process legacy.
- `generation_jobs.result_short_id` (migración v61) guarda el `shorts.id` producido.

### Base de datos — schema y migraciones
- Schema base: `database/schema.sql`
- Schema v2 (panel): `database/schema_v2.sql`  
- Schema v3 (stats): `database/schema_v3.sql`
- Migraciones automáticas en `database/db_extended.py::migrate_v2()` (idempotentes, incluye v3)

> **⚠️ Invariante de migración al arrancar (dic 2026).** El `ExecStartPre` del
> panel llama a `scripts/migrate_db_once.py`, **nunca** a `/bin/sh -c 'python3 -c "..."'`.
> Con `KillMode=process`, un timeout de `TimeoutStartSec` mataba solo el shell y dejaba
> vivo el Python de la migración: el huérfano retenía el lock de SQLite, el siguiente
> arranque fallaba con `database is locked` y cada reintento añadía otro huérfano
> (bucle de 36 reinicios y panel caído el 14-dic-2026). El script toma un `flock`
> exclusivo (`<db>.migrate.lock`) y espera acotada (`--wait`, def. 180 s), así que
> nunca corren dos migraciones a la vez y systemd mata el proceso correcto.
> Nunca volver a envolverlo en `sh -c`.

### ⚠️ Preservación de imágenes — NO borrar en limpiezas
**El directorio `output/thumbnails/` contiene thumbnails, banners y avatares recuperados de YouTube.**
- `output/thumbnails/{slug}/banner.jpg` — banner del canal (descargado de YouTube API)
- `output/thumbnails/{slug}/avatar.jpg` — foto de perfil del canal (descargado de YouTube API)
- `output/thumbnails/{slug}/thumb_{video_id}.jpg` — thumbnail original de cada video (descargado de YouTube CDN)
- **NUNCA borrar `output/thumbnails/` ni sus subdirectorios en limpiezas del sistema.**
- Si se borran accidentalmente, recuperar con: `python3 scripts/recover_thumbnails.py`

### Config Bridge
- `config/config_bridge.py` → `get_channel_config(slug)` — fuente única de configuración
- Al arrancar la API, `sync_all_configs_to_db()` sincroniza configs Python → DB
- El pipeline lee la config vía bridge (DB tiene prioridad sobre .py)
- Per-channel client secrets: `config/client_secret_{slug}.json`

## Endpoints nuevos (v1)
| Método | Ruta | Descripción |
|--------|------|-------------|
| POST | `/api/channels/{id}/auth-start` | Inicia flow OAuth |
| POST | `/api/channels/{id}/auth-code` | Completa auth con código |
| GET | `/api/channels/{id}/auth-status` | Estado de autenticación |
| POST | `/api/channels/{id}/sync-youtube` | Sync keywords+country+language vía API |
| GET | `/api/channels/{id}/manual-setup` | Instrucciones para setup manual (banner, avatar, etc.) |
| GET | `/api/channels/{id}/youtube-stats` | Stats en tiempo real del canal |
| GET | `/api/videos/{id}/stats-history` | Histórico de stats del video |

### 🔒 Invariante de concurrencia — máx. 2 long-forms **con render distribuido**

**Límite configurable:** `MAX_CONCURRENT_LONGFORM_JOBS` (`config/settings.py`, env,
default 2). El **límite efectivo** lo calcula
`effective_max_concurrent_longform_jobs()`: devuelve **1** salvo que
`AUTOTUBE_DIST_RENDER_V2=1` (render repartido por la flota de SuperServer). Es decir,
**nunca corren 2 renders locales a la vez** — eso satura el host y fue el motivo del
capado histórico.

- **Mecanismo de enforcement** (todos consultan el límite efectivo):
  - `_DISPATCH_LOCK` (`threading.Lock` en `api/services/generation_service.py`) — serializa los puntos de entrada de dispatch.
  - `count_active_longform_jobs()` / `count_running_longform_jobs()` en `database/db_extended.py`.
  - Guardia en `start_generation_job_subprocess()` (marca el job `running` antes de contar y bloquea si `count_running_longform_jobs() > límite`).
- **Si un dispatch supera el límite**, el guardia lo bloquea y limpia (`video → error`, `planned_slot → pending`, `job → failed`).
- Los **shorts** (generate_native_short, generate_clip_short, standalone) y uploads F2 están **excluidos** de este límite (colas y guard propio, pueden correr en paralelo).
- Los **reassembly** usan el mismo límite efectivo.
- **Pausa de generación (`generation_hold`):** los centinelas long-form (`phase='hold'`, action `generate_only`) se crean en número = límite efectivo (`generation_hold.desired_hold_counts()`), de modo que la pausa ocupa **todos** los slots. Shorts mantienen 1 centinela.
- **Para volver a 1 concurrente:** `MAX_CONCURRENT_LONGFORM_JOBS=1` o desactivar `AUTOTUBE_DIST_RENDER_V2`.
- **Para permitir 2:** `AUTOTUBE_DIST_RENDER_V2=1` (requiere nodos `render` provisionados con `autotube-worker:1`). Ver `superserver/projects/autotube.md`.

### 🧩 Invariante de publicación atómica de shorts (oct 2026)

- Un slot nativo planificado **no genera cola**: `scheduled_at =
  target_publish_at - lead_time` y el worker renderiza y sube en la misma
  ejecución (`generate_only=False`). La hora pública se garantiza arrancando
  antes, no con `publishAt` ni con una segunda válvula.
- `lead_time` = p90 real de `render+subida` por canal (últimos 45 días,
  mínimo 20 muestras; fallback global/60 min; margen 10 min). Servicio:
  `api/services/shorts_lead_time.py`.
- Planificación única: `reconcile_shorts_schedule()` (horizonte, panel,
  rotación, franjas óptimas, recuperación). La hora de inicio puede caer el
  día anterior a la publicación.
- **Válvula de la cola heredada (reactivada oct 2026):** `dispatch_next_due_shorts_slot`
  lanza `_spawn_background_short_upload(db, max_per_pass=SHORTS_QUEUE_VALVE_MAX_PER_PASS)`
  al inicio de cada tick (thread daemon, no bloquea el `schedule_checker`). Drena
  los shorts `status='generated'` FIFO aplicando TODOS los gates (cuota, tope duro
  por canal, tope global, cooldown/espaciado y locks de subida). Rollback:
  `SHORTS_QUEUE_VALVE_ENABLED=false`. La subida manual
  (`POST /api/planning/shorts-queue/upload/{id}`) sigue disponible.
  `_fill_native_short_queue` continúa sin ejecutarse en el tick normal.
- **Gate de carga de shorts:** el primer long-form en fase `images/media` se cobra
  como media máquina y cada extra como un cuarto (con tope); así 2 renders
  concurrentes con `AUTOTUBE_DIST_RENDER_V2` ya no difieren shorts para siempre.
  3+ siguen difiriendo. La válvula de subida NO pasa por este gate (es red, no CPU).
- **Reparto franja-first:** cada día usa sus franjas (3 por canal/tipo). Si
  hay N elementos y N <= F, N franjas distintas (máxima separación); si N > F,
  los extras comparten franja con offset de 3 min y se suben en secuencia. El
  gap same-channel no manda al día siguiente.
- Los duplicados intencionales de una franja están exentos del conflicto
  same-type, del cooldown y del espaciado de subida; el lock de subida sigue
  serializando.
- Gates antes de renderizar y re-check antes de subir (cuota, strike, topes,
  espaciado). Lock de subida por canal vía `flock` entre procesos.

### 🎬 Invariante de escenas — NO repetir jamás
**Un video generado NUNCA repetirá escenas visuales.** Cada escena debe tener un asset visual único (video o imagen distinta).

- Si un provider de video devuelve una URL ya usada en este mismo video, se descarta y se busca otra.
- Si no hay más videos únicos disponibles para un topic, se usan imágenes alternativas (Pixabay tiene cientos de imágenes por query).
- El dedup se aplica tanto a URLs de video/imagen como a `pixabay_photo image id` para evitar imágenes duplicadas.
- **Si se agotan TODOS los assets únicos → placeholder o fallback genérico, pero nunca repetir un asset ya usado.**

### 🚫 Invariante: Shorts Backfill DESACTIVADO
**El backfill de links long-form en shorts antiguos está PERMANENTEMENTE DESACTIVADO.**

- Los shorts nuevos ya incluyen el link al video long-form en su descripción al subirse mediante `build_short_description()` en los 7 code paths de upload.
- `api/services/shorts_backfill_service.py` tiene `BACKFILL_ENABLED = False` hardcodeado.
- El loop `_shorts_backfill_loop()` en `api/main.py` está comentado con `shorts_backfill_task = None`.
- `scripts/backfill_shorts_links.py` tiene un `sys.exit(0)` al inicio con aviso de deprecación.
- La migración v32 en `db_extended.py` marcó todos los shorts existentes como `longform_linked = 1`.
- **Consumo evitado:** ~36,720 unidades/día de YouTube API quota.
- **Para reactivarlo:** justificar impacto en cuota, cambiar `BACKFILL_ENABLED = True`, descomentar el loop en `api/main.py`, y quitar el `sys.exit(0)` en el script.

## 🛡️ Invariantes anti-strike de YouTube (ago 2026)

Tras 3 strikes por spam/IA en 4 días (canal5 19/8, canal4 20/8, canal3 22/8), rigen
estas reglas DURAS. No relajarlas sin justificación:

1. **Nunca subir un short con render degradado (solid bg).** `api/services/shorts_scheduler.py`
   rechaza (`return None`) el render si `_valid_assets_total == 0` o la fracción de
   escenas con asset real < `SHORTS_MIN_VALID_ASSET_RATIO` (0.5). El fallback de fondo
   liso ya no se sube.
2. **Máx 1 short/día por canal (hard cap).** Valor por defecto del **perfil de pacing
   `strike`** (`shorts_per_channel_day`), forzado en dispatch normal, force-dispatch
   (NO saltable por bypass) y cola de nativos.
3. **Espaciado global anti-ráfaga entre canales.** `api/services/upload_spacing.py`
   impone `global_upload_spacing_min` (perfil `strike` = 45 min) entre subidas de
   CANALES DISTINTOS. Se aplica en `pipeline/youtube_uploader.py::upload()` (choke
   point único) vía `_wait_global_upload_spacing()`, y se registra con
   `record_upload()` tras subir.
4. **Filtro duro de temas sensibles.** `pipeline/content_safety.py` rechaza menores
   (en contexto médico/criminal), autolesión/suicidio, claims médicos de cura,
   violencia gráfica y desinformación sanitaria. Se aplica en shorts (native y
   standalone) y en long-forms (`orchestrator.phase_generate_script`, pre y post-guion).
5. **Verificación post-subida endurecida.** `POST_UPLOAD_VERIFY_RETRIES=4`,
   `POST_UPLOAD_VERIFY_DELAY=10`, con fallback a la watch page (0 cuota) para NO
   registrar strike por lag de indexado (watch page "private"/"available" ⇒ no strike).
 6. **Sweep diario de eliminaciones silenciosas.** `scripts/check_video_removals.py`
    barre los últimos N vídeos/shorts (0 cuota) y crea alerta `silent_removal` si YouTube
    borró algo retroactivamente que constaba como publicado.
7. **Hold de emergencia a Privado (0 cuota).** Cuando la cuota del Data API está
   agotada y hay vídeos `uploaded_private` con publishAt vencido (riesgo de ráfaga:
   el patrón que alimentó los strikes), el repack NO puede reprogramarlos
   (`set_publish_at` = 403). `scripts/hold_pending_publishes.py` los pone en
   **Privado sin programar** vía YouTube Studio (Playwright, 0 cuota):
   `python3 scripts/hold_pending_publishes.py --canal canal2` (usa
   `DATABASE_PATH` y `YT_BROWSER_TOKENS_DIR` si se ejecuta desde una worktree).
   Tras el reset PT (~07:00 UTC), el repack los re-programa 1/día solo.
   El repack respeta el breaker real `quota_exhausted_{project}` (skip limpio
   en vez de martillear 403) — fix anti-thrash de ago 2026.

### 🎛️ Perfil central de cadencia ("strike mode") — `api/services/pacing_profile.py`

Todas las reglas de **frecuencia y espaciado** se centralizan en un ÚNICO perfil
persistido en `system_state["pacing_profile"]` (`strike` | `recovery` | `normal`).
Relajar los strikes = **cambiar el perfil en un clic** (panel → Programación →
"Perfil de Cadencia" o `PUT /api/pacing/profile`) y todo el sistema se reajusta solo:

| Clave | strike (hoy) | recovery | normal |
|---|---|---|---|
| `shorts_per_channel_day` | 1 | 2 | 3 |
| `shorts_global_day` | 6 | 8 | 12 |
| `max_longform_publish_day` | 1 | 1 | 2 |
| `same_channel_publish_gap_h` | 24 | 12 | 6 |
| `same_channel_upload_gap_h` | 6 | 4 | 3 |
| `global_upload_spacing_min` | 45 | 30 | 20 |
| `account_daily_upload_cap` | 4 | 6 | 8 |
| `shorts_cooldown_min` | 180 | 120 | 90 |
| `shorts_same_type_gap_min` | 240 | 180 | 120 |
| `shorts_cross_type_gap_min` | 20 | 20 | 20 |

- Resolución: override manual `system_state["pacing_<clave>"]` (kill-switch puntual)
  > perfil activo > perfil `strike` (fallback). Para las claves de pacing, el perfil
  **GANA sobre config_json por canal** (deprecados como override: `MAX_LONGFORM_PUBLISH_PER_DAY`,
  `MIN_SAME_CHANNEL_UPLOAD_GAP_HOURS`, `ACCOUNT_DAILY_UPLOAD_CAP`).
- `content_safety_disabled` (kill-switch del filtro) y `global_upload_spacing_min`
  (override manual legacy) siguen funcionando con máxima prioridad.
- **Transición automática** (`pacing_profile.auto_transition_profile`, check diario):
  strike → recovery tras 7 días sin strikes/remociones; recovery → normal tras 21.
  Un strike nuevo (`_record_short_spam_strike`) DEVUELVE el perfil a `strike` al
  instante. Kill-switch: `AUTO_PACING_TRANSITION=false` o
  `system_state["auto_pacing_transition"]="false"`.

Consumidores actuales: `upload_spacing`, `shorts_scheduler` (caps duros, cooldown,
gaps), `publish_scheduler` (gap mismo-canal + tope diario repack), `spam_mitigation`
(cap por cuenta), `upload_scheduler` (gap de subida mismo-canal).

> **Fuente única de cadencia = "Configuración de Programación" (ago 2026).**
> El número de shorts y long-forms públicos por canal/día lo fija el panel
> (`PUT /api/planning/config/{id}` y `PUT /api/planning/shorts-config/{id}` →
> `apply_publish_override` → `channel_delivery_state.override_json`, leído vía
> `resolve_channel_policy_values`/`policy_value`). NINGÚN consumidor debe recortar
> por debajo de esa config: los topes agregados se **derivan por suma**, no son
> constantes.
> - **Tope por cuenta Google (shorts y longs por separado):** `get_account_upload_cap(...,
>   account=)` = SUMA de `public_longform_per_day` / `public_shorts_per_day` de los
>   canales activos de la cuenta (`api/services/spam_mitigation.py`). Antes una
>   constante (p. ej. 4 shorts/cuenta) impedía subir 3/canal en cuentas con 2 canales.
> - **Tope global de shorts/día:** `_global_shorts_daily_cap()` = SUMA de
>   `native_shorts_per_day` de canales activos (no `GLOBAL_SHORTS_PER_DAY_CAP`).
> - **Long-form:** `gradual_resume` (fase ≥2), `spread_pending_publishes` y el
>   repack usan `longform_publish_cap` del canal (2/día en `normal`), no un 1/día
>   fijo. `restore_publication_frequency` restaura los valores del panel.
> - **Persistencia:** cambiar `channel_delivery_state` (incl. transición automática
>   strike→recovery→normal) **NO** borra `override_json`.
> - **Reintentos:** `_hold_exhausted_uploads` no retiene un vídeo en `held` mientras
>   el canal no haya cubierto su objetivo diario (los reintentos no dejan huecos).
> - **Día natural:** caps de shorts y cuenta se cuentan por día **Madrid**
>   (`madrid_day_range`), no por `localtime` del server.

### 🔄 Estrategia de publicación circular (4 canales, +1 long/día) — nov 2026

**Spec completo:** `specs/estrategia-publicacion-circular.md`.

- **Programa base (fuente única):** el panel fija **2 long-forms + 3 shorts por
  canal y día** (`channel_delivery_state.override_json`, leído vía
  `resolve_channel_policy_values`). `config_json` es solo un espejo.
- **Bonus de rotación:** **+1 long-form** al canal que ese día está en la fase
  `largos+1`. Solo hay UN canal con `largos+1` por día → cada canal publica 3
  longs un día de cada 4. Total: **9 longs/día** con 4 canales.
- Las fases `shorts+1` y `random+1` siguen en el ciclo (compatibilidad de las
  claves persistidas) pero **ya no conceden bonus**: los shorts son fijos y
  `random+1` no reparte extras.
- **Gap factible:** el gap de publicación del mismo canal se deriva del cap
  (`24h/cap`, mínimo 4h) cuando el cap es >1. El gap de subida y el perfil de
  safety (strike/bloqueo, cuenta Google, warmup, content safety) NO se relajan.
- **Autoridad**: la rotación manda sobre `smart_replan`, horizonte, top-up,
  recovery, cobertura, repack, reconciliación de caps y “Reprogramar Ahora”.
  Todos los consumidores resuelven el cap **por fecha**
  (`resolve_channel_policy_values(..., day=...)`).
- **Persistencia** (sin migración): `system_state["rotation_strategy_v1"]` y
  `system_state["rotation_day_<YYYY-MM-DD>"]`.
- **Reprogramación diaria**: loop `rotation_daily` en `api/main.py` (cada 5 min).
  Al cambiar el día materializa la fase y ejecuta replan de horizonte long-form
  (`force_replan=True`, sin tocar `running`) + shorts. Idempotente.
- **Panel/API**: `GET/PUT /api/pacing/rotation` (`enabled`, `reset`,
  `allow_marathons`). Kill-switch de entorno: `ROTATION_STRATEGY_DISABLED=1`.
- **Rampa post-strike**: `gradual_resume` usa `include_rotation=False` para
  escribir la cadencia BASE (el bonus nunca se convierte en config permanente).
- El boost aleatorio legacy (`videos_day_boost_weight`) y `alternate_pattern` se
  ignoran mientras la rotación está activa (evita doble extra).

> **Migración v75 (nov 2026):** consolida la cadencia en `override_json` y fija
> el objetivo 2 longs / 3 shorts en los canales de producción (canal2..canal5),
> incluido canal2 que estaba en 1/día. Una sola pasada
> (`system_state["migration_v75_cadence_done"]`); los cambios posteriores del
> panel no se pisan.

### 💧 Modo drenaje de long-forms (`long_drain_mode`) — `api/services/longform_drain.py`

Cuando un canal acumula cola (`awaiting_upload`, sin maratones), su generación
normal de long-forms se PAUSA para que la cola se vacíe y el servidor libere
espacio. **No** frena subidas, shorts ni maratones (los maratones ocupan el
hueco libre).

- **Persistencia:** `system_state["long_drain_mode"]` (`auto` | `on` | `off`) y
  el estado resuelto por canal en `system_state["long_drain_state"]`.
- **Histéresis por canal (auto):** entra al superar
  `LONG_DRAIN_CEILING_PER_CHANNEL` (6) y sale al bajar de
  `LONG_DRAIN_FLOOR_PER_CHANNEL` (2). Con `on` drena todo canal con cola > 0;
  con `off` (kill-switch) nunca frena.
- **Qué se pausa:** slots `generate_only` de `planned_slots` (filtro en
  `process_planned_slots`) y el colchón `_with_awaiting_upload_buffer`.
- **Qué NO se toca:** `_process_upload_slots`, shorts y maratones.
- **Endpoints:** `GET/PUT /api/planning/long-drain` (estado por canal, cola, ETA
  y cambio de modo).


### 💧 Modo drenaje de shorts (`short_drain_mode`) — `api/services/shorts_scheduler.py`

Cuando hay un backlog de nativos generados a cola (`status='generated'`, sin
subir) el operador puede **frenar la generación** y dejar que la válvula de
goteo vacíe la reserva, en vez de mantenerla en equilibrio cerca del tope
`MAX_QUEUED_NATIVE_SHORTS_PER_CHANNEL` (=60, el relleno recarga cada hueco que
la subida libera).

- **Persistencia:** `system_state["short_drain_mode"] == "true"`.
- **Qué frena:** la generación de NATIVOS (slots due en `dispatch_next_due_shorts_slot`
  + `_fill_native_short_queue`). La **válvula de goteo SIGUE subiendo** la cola
  FIFO a su ritmo normal (nunca se toca). No afecta a long-forms ni a
  `dispatch_standalone_shorts_daily`.
- **Auto-resume:** cuando TODOS los canales activos bajan de
  `SHORT_DRAIN_FLOOR_PER_CHANNEL` (=3) nativos subibles (`type='native'`,
  `status='generated'`, archivo en disco, sin `youtube_id`, **y con marcador
  ASR válido**), el flag se apaga
  solo y la fábrica vuelve a generar. Los slots `pending` acumulados siguen su
  horario programado (sin ráfaga al reanudar). El contador
  (`_channel_queued_native_shorts`) solo cuenta lo que la válvula podría subir
  de verdad: una cola de shorts sin certificado (dic-2026, 41 standalone)
  congelaba el drenaje y hacía creer que el canal iba sobrado.
- **Endpoints:** `GET /api/shorts/drain` (estado + cola por canal + ETA) y
  `PUT /api/shorts/drain` `{"enabled": bool}` (activar/desactivar).
- **Cupo de subida:** la válvula usa `shorts_planning_config.shorts_native_per_day`
  (NO el perfil de pacing). Tras los strikes quedó en 2; el techo `normal` del
  perfil es 3. Alinear a 3 para drenar a 3/canal/día (12/día global).

### ⏸️ Pausa de generación desde el panel (`generation_hold`) — oct 2026

Botón en el Dashboard que **enciende/apaga la CREACIÓN** (long-form + shorts) sin
tocar las subidas. Es el interruptor operativo para liberar potencia de cálculo.

- **Servicio:** `api/services/generation_hold.py`. La pausa se representa con 2
  filas centinela en `generation_jobs` (`phase='hold'`, actions `generate_only` y
  `generate_native_short`) que ocupan los guards de concurrencia → bloquean
  long-form y shorts respectivamente. **Nunca** bloquean subidas
  (`_process_upload_slots` y la válvula de shorts no consultan el hold).
- **Intención persistida:** `system_state["generation_hold"]` (sobrevive a
  reinicios vía `reconcile_on_startup` en `generation_service.py`). Estado
  publicado en `system_state["generation_hold_state"]` (lo lee el panel).
- **Endpoints:** `GET /api/system/generation-pause` (estado) y
  `POST /api/system/generation-pause` `{"enabled": bool, "reason": str?}`.
  - `enabled=true` → `set_hold_intent` + `ensure_hold` (crea/refresca centinelas).
  - `enabled=false` → `release_hold(confirm=REANUDAR_GENERACION)` y **pone
    `short_drain_mode=false`** (al reanudar se sale del modo drenaje).
- **Refresco interno:** loop `generation_hold_refresh` (`api/main.py`, cada 6h,
  0 cuota) re-asegura el hold mientras la intención siga activa. Sustituye al
  timer systemd externo `autotube-hold-refresh` (retirado).
- **Distinto de `scheduler_paused`:** ese pausa TODO (incluidas subidas); el hold
  pausa solo generación. NO usar `shorts_paused` para esto (frenaría también la
  válvula de subida de shorts).

## 📌 Planificación: públicos vs. subidas (regla dura, sep 2026)
> **Spec completo:** `specs/planificacion-publicos-subidas.md`. Cualquier cambio
> futuro en planificación/subida/publicación/reprogramación DEBE respetarlo.

- **Públicos/día = plan** (2 longs + 3 shorts por canal). Es la ÚNICA fuente de
  `publishAt`; ni la generación ni el upload lo recortan.
- **Subidas privadas/día = derivado** (`public_longform_per_day`); **ventana de
  calentando máx 48h**. Si un vídeo no cabe, se queda `awaiting_upload` (preferido).
- **Cumplimiento diario:** si un canal va por debajo de su cap de públicos y hay
  `warming`, `publish_coverage` adelanta su `publishAt` para cumplir HOY.
- **Cap por cuenta cuenta solo `uploaded_at`** (subidas reales), nunca `published_at`.
- **Nunca `error` por cap/ventana**; cortocircuito al tope de cuenta (sin bucle).
- **"Reprogramar Ahora"** = `POST /api/planning/full-replan/authoritative`
  (`authoritative_replan_service` + `authoritative_replan`): responde **202**
  con `run_id` y ejecuta fuera de la petición HTTP; borra la programación
  pendiente, reasigna pendientes y calentando, fuerza `publishAt` dentro de un
  presupuesto remoto y regenera el plan. Es idempotente: un POST durante un run
  activo se une al mismo run. Seguimiento en
  `GET .../authoritative/status`; recuperación explícita en
  `POST .../authoritative/recover`. Un run interrumpido nunca se reintenta en
  silencio. Invariantes y operación:
  `specs/planificacion-publicos-subidas.md`,
  `docs/adr/ADR-20261026-authoritative-replan-async.md`,
  `docs/runbook-authoritative-replan.md`.
- **Inventario primero (oct 2026):** el replan autoritativo llama a
  `apply_publish_repack(..., prioritize_awaiting=True)`: ordena los ya subidos
  primero y, entre los pendientes de subir, por `target_public_at` (compromiso
  más urgente) y nunca conserva un target POSTERIOR al hueco más temprano. El
  walk del repack usa la primera franja que aún queda HOY (antes saltaba a
  mañana si la primera del día ya había pasado). Así los `awaiting_upload` se
  despachan hoy en vez de quedar a días vista.
- **Cupo resuelto SIEMPRE con `db` + `day`:** `sync_midday`, `smart_replan`,
  `full_replan`, `_score_priority_slot` y `recovery_planner` deben llamar a
  `_resolve_generation_per_day(..., db=db)`. Sin `db` caen al perfil global (1
  long/día) en vez del override del panel + bonus de rotación y cancelan el plan
  del día cada 5 min. `sync_midday` compara contra GENERACIÓN de hoy
  (`count_videos_generated_today + pending`), no contra publicados.
- **Maratones = "rueda"** con separación mínima por canal: mientras el
  backlog **real** supere el umbral, se encola **un maratón a la vez** siguiendo
  el round-robin de canales. El check corre cada 10 min (`api/main.py`).
  - **Backlog real** = solo **no-maratones en `awaiting_upload`** (pendientes de
    subir). Se excluyen los maratones (rompe el bucle maratón→backlog→maratón) y
    `uploaded_private`/warming (ya subidos, solo esperan publicarse). Lo calcula
    `marathon_service.calculate_backlog` vía `count_non_marathon_awaiting_upload`.
  - **Umbral** = `marathon_backlog_per_channel` (perfil de pacing, =4) × canales
    con `MARATHON_ENABLED=True`. Desde nov 2026 están activos canal2, canal3,
    canal4 y canal5 → 4×4 = 16.
  - **Separación por canal**: intervalo efectivo =
    `max(MARATHON_COOLDOWN_HOURS, MARATHON_MIN_CHANNEL_INTERVAL_HOURS)`. El suelo
    es **36h** en régimen normal y **12h** (`MARATHON_DRAIN_MIN_INTERVAL_HOURS`)
    mientras el **modo drenaje de long-forms** está activo (algún canal con cola
    sobre el techo). El reloj corre desde que el maratón termina/falla
    (`record_marathon`).

## 🍃 Frescura en publicación (fábrica continua)
Vídeos con > `FRESHNESS_REFRESH_DAYS` (7) en `awaiting_upload` se consideran
"stale": antes de subirlos, `upload_scheduler` regenera título (LLM vía
`MetadataGenerator` reutilizando el guion) y thumbnail
(`thumbnail_service.regenerate_thumbnail_for_video`). Fail-open: si el refresco
falla, la subida continúa con el título actual.

## Proxy residencial (implementado, desactivado)
```env
PROXY_ENABLED=false           # true = activar
PROXY_TYPE=socks5             # socks5 (SSH tunnel) o http
PROXY_HOST=127.0.0.1
PROXY_PORT=1080
PROXY_CHANNELS=canal2         # vacío = todos los canales
```

### Proxy residencial del hotel (dic 2026) — `deploy/hotel-proxy/`
Servicio `autotube-proxy-hotel.service` en este VPS: SOCKS5 en `127.0.0.1:1080`
y `100.76.30.118:1080` (tailnet) que sale por la IP residencial del hotel de
cerraduras (`2.136.194.192`, Valencia) sobre el túnel inverso ya existente
(`127.0.0.1:2222`). Clave dedicada `/root/.ssh/id_ed25519_autotube_proxy`
restringida a solo forwarding en el hotel. Si cae el túnel, cae el proxy (sin
fallback). ~25 Mbps. Ver `deploy/hotel-proxy/README.md` y `verify.sh`.

## 🛰️ Egress aislado por grupo (canales nuevos) — dic 2026

> **Invariante egress (NO relajar):** todo canal que **no** esté en la lista
> cerrada de canales legacy habla con YouTube/Google **solo** por su gateway.
> Si el gateway no está sano, la operación se bloquea (nunca se usa la IP del
> servidor). Ver `specs/egress-por-canal.md`.

### Política default-deny (`api/services/egress_policy.py`)

- `LEGACY_LOCAL_CHANNELS = {canal2, canal3, canal4, canal5, test}` — lista
  cerrada en código. Son los únicos que pueden salir por la IP del servidor.
- **Cualquier otro slug es gestionado por construcción**, aunque la DB diga
  `egress_managed=0` y el registro secreto esté vacío. Un canal nuevo nace
  aislado; si le falta perfil, no puede operar (fail-closed).
- **Grupos**: cada canal gestionado pertenece a un grupo (una cuenta de salida).
  Hoy: `A` = canal6+canal7 (cuenta `cuenta-A`), `B` = canal8+canal9
  (cuenta `cuenta-B`), ambos en el nodo `vps649560`. `legacy` = canal2-5.
- **Aislamiento**: `egress_policy.assert_isolated_pair()` impide cualquier
  vínculo entre canales de grupos distintos (cross-promotion, colaboraciones,
  playlists, comentarios, enlace short→long-form). Un tercero externo no se
  bloquea.
- `expected_ip` de un canal gestionado **nunca** puede ser la IP del servidor
  (`egress_registry.get_profile` la rechaza).

### Choke points (bloqueo en el origen, no en cada llamador)

| Punto | Qué hace |
|---|---|
| `api/services/egress_delegation.py::assert_local_yt_allowed` | Bloquea la ruta local para un canal gestionado salvo `AUTOTUBE_AGENT_MODE=1`. |
| `pipeline/youtube_uploader.py` (`authenticate`/`_get_service`) | Cubre las 28 instanciaciones de `YouTubeUploader` (API Data/Analytics). |
| `pipeline/youtube_browser.py::get_browser` | Cubre todas las acciones de YouTube Studio (marcado IA, end screens, hold, link). |
| `pipeline/yt_egress_http.py` | Wrapper único de lecturas (RSS, watch page, `i.ytimg.com`). |
| `api/services/egress_guard.py` | Hook DNS por canal (contextvar + `AUTOTUBE_CHANNEL_SLUG`), instalado en workers y API. |

Operaciones delegadas al gateway: subida (stage→upload→cleanup), `publishAt`,
privacidad, título, descripción, thumbnail, stats (`collect_stats`), playlists
(crear/listar/añadir/pertenencia), comentarios (listar/publicar/responder),
metadata de canal y de vídeo, Studio (marcado IA, end screens, hold, link),
RSS/watch/ytimg y descarga de clips/audio. **Única excepción**: Reporting API
(`youtube_reach`, CTR por informe) sigue fail-closed (bloqueada, nunca local).

### Registro durable (`config/egress_agents.json`, gitignored)

`{slug: {url, token, expected_ip, group, google_account, egress_label}}`.
Si el JSON se pierde, la marca `channels.egress_managed` mantiene el bloqueo.
Un canal inactivo sin gateway queda en `egress_status='pending'` (sin alertas).

### Nodo `vps649560` (IP 151.80.142.93)

- 4 gateways: `egress-canal6..9` en `100.90.30.60:9106..9109`, VNC
  `127.0.0.1:5956..5959` (solo tailnet / túnel SSH).
- Código en `/opt/autotube-src/deploy/egress-node/`; imagen `autotube-egress:2`.
- **Recursos**: el kernel del nodo (Debian 8 / cgroup sin memory/cpu/pids) no
  aplica límites de docker. La protección es del agente: turno único de Chromium
  (`/opt/autotube-egress/_shared/chromium.lock`, flock común) y guardia de RAM
  (`min_available_mb`): si el host está bajo, se rechaza (reintentable).
- Migración del nodo antiguo (`mail`, Singapur): `egress-agent` **parado** y
  perfil `canal6` borrado. El proxy residencial de Madrid está muerto; su
  credencial se considera expuesta y debe rotarse/darse de baja.
- Flota: `dedi3133109` no sirve (sus contenedores no crean hilos: Chromium no
  arranca). `vps649560` es el único nodo válido fuera de los equipos personales.

### Alta de canales nuevos

`specs/onboarding-canal-egress.md`: crear cuenta/canal/proyecto GCP desde el VNC
del nodo (IP del nodo), un `client_secret` y un token OAuth por canal, y
registrar el slug en `config/egress_agents.json`.

## 🧹 Ciclo de vida de Playwright (anti-fuga de drivers Node)
> **Spec completo:** `specs/playwright-driver-leak.md`. Invariantes duras:
- **Nunca** llamar `pw.stop()` desde un hilo distinto al que hizo
  `sync_playwright().start()` (la API sync está atada al hilo propietario). En
  cambio de hilo la instancia se marca `orphaned` y la mata el reaper; **jamás**
  se desregistra un driver vivo.
- Todo `async_playwright().start()` va en un `try` cuyo `finally` cierra contexto
  y Playwright (cubre fallo de launch y `CancelledError`).
- **Reaper:** `pipeline/playwright_reaper.py` + loop `playwright_reaper` en
  `api/main.py`. Mata solo hijos `run-driver` **de este proceso** con edad >
  `PLAYWRIGHT_DRIVER_TTL_SECONDS` (default 3600 s); nunca drivers recientes
  (~20 min de job en curso) ni de otros PIDs. Kill-switch:
  `PLAYWRIGHT_REAPER_ENABLED=false`. Métricas: `GET /api/system/playwright-drivers`.
- Limpieza manual: `python3 scripts/verify_playwright_reaper.py --count` y, solo
  con `etimes > 3600`, seguir el runbook del spec.

## Campos subibles vs manuales (YouTube API)
| Dato | API | Manual |
|------|-----|--------|
| Nombre canal | ❌ | ✅ YouTube Studio |
| Descripción canal | ❌* | ✅ YouTube Studio |
| Keywords canal | ✅ | — |
| País/Idioma | ✅ | — |
| Banner (2560x1440) | ❌ | ✅ YouTube Studio |
| Avatar (800x800) | ❌ | ✅ YouTube Studio |
| Título video | ✅ | — |
| Descripción video | ✅ | — |
| Tags | ✅ | — |
| Miniatura video | ✅ | — |
| Categoría | ✅ | — |
| Subtítulos | ✅ (API aparte) | — |
| Playlists | ✅ (API aparte) | — |
| End screens | ❌ | ✅ YouTube Studio |
| Contenido alterado/IA | ❌ | ✅ YouTube Studio > Contenido > ¿Contenido alterado o sintético? > Sí |
| Pantallas finales | ❌ | ✅ YouTube Studio > Pantalla final > 2 elementos (vídeo recomendado + suscribirse) |
| Hora de publicación | ✅ `publishAt` | — |

*Descripción del canal: API bloquea `snippet.description` para canales no verificados.

## Publicación programada (nuevo modo scheduled)
- **Activación por canal:** `PUBLISH_MODE = "scheduled"` en `config/canalX_config.py`.
- **Flujo:** sube el vídeo como `private` → período de "calentamiento" (warmup) → se publica automáticamente a la **hora pico** calculada (con ±X minutos de jitter).
- **Hora pico:** heurística por nicho/palabras clave (tabla en `pipeline/publish_scheduler.py`) + auto-ajuste con histórico de rendimiento del canal (`video_stats_history`).
- **Config relevante por canal:** `PUBLISH_MODE`, `PUBLISH_TIMEZONE`, `PUBLISH_TARGET_HOUR`, `PUBLISH_JITTER_MIN`, `PUBLISH_WARMUP_MIN`.
- **Auto-marcado IA + pantallas finales:** tras cada subida, un daemon thread ejecuta automáticamente `pipeline/youtube_browser.py::mark_altered_content()` (marca "contenido alterado/IA" en YouTube Studio vía Playwright) y `add_end_screens()` (configura Suscribirse + Vídeo recomendado), controlado por `AUTO_MARK_ALTERED_CONTENT` y `AUTO_END_SCREENS` en la config del canal (activado en todos los canales).
- **Playlist inteligente:** cada vídeo se asigna automáticamente a la playlist que mejor encaja con su contenido (clasificador LLM en `pipeline/youtube_playlists.py`).

### 🎬 Estado real de publicación de shorts (v48, ago 2026)
Un short subido con `privacy=private` + `publishAt` futuro (hora pico) **NO se marca `published` al subir**: se guarda con `status='scheduled'` hasta que un reconciliador externo confirma que YouTube realmente lo hizo público.

- **`published_at` SIEMPRE = fecha/hora de SUBIDA** (los caps anti-spam cuentan subidas por `date(published_at)`; jamás debe quedar NULL para un short con `youtube_id`).
- **`actual_published_at`** = cuando el reconciliador confirmó la publicación real (NULL mientras scheduled/privado).
- **`publish_at`** = el `publishAt` real enviado a YouTube (hora pico).
- **`yt_visibility` / `yt_checked_at` / `yt_checked_source`** = verdad externa cacheada (0 cuota): `public | scheduled | private | age_restricted | removed | unavailable | unknown | error`.
- **Reconciliador** (`api/services/yt_state_reconciler.py` + loop `yt_state_reconcile` en `api/main.py`, cada 5 min, 0 cuota vía RSS + yt-dlp):
  - `scheduled` → `published` cuando detecta que ya es público.
  - Degrada `published` → `scheduled` si BD decía publicado pero YouTube aún lo tiene programado/privado (backfill natural de shorts pre-v48).
  - Alerta `short_publish_stuck` si sigue privado pasada la ventana de gracia (`STUCK_GRACE_MIN`).
- **Caps anti-spam:** cuentan por `youtube_id IS NOT NULL` (no por `status='published'`), así los shorts `scheduled` siguen consumiendo el tope de subidas del día.
- **Panel:** la columna "Publicado hoy" y los badges solo muestran `status='published'`; los `scheduled` aparecen con badge "Programado" + hora programada.
- Endpoints útiles: `GET /api/system/channel-restrictions` (verdad externa por canal) y `POST /api/system/studio-scan` (escaneo Studio on-demand).

## Stats collection
- **⛔ INVARIANTE: STATS_AUTO_COLLECT NUNCA se activa.** La recolección automática cada 6h consume quota de YouTube API innecesariamente.
- La recolección de stats **SOLO se activa manualmente** desde el botón "Recolectar stats" del dashboard (`POST /api/stats/collect`).
- `STATS_AUTO_COLLECT` está hardcodeado a `False` en `config/settings.py:246` — no depende de `.env`.
- `api/main.py:41` tiene un guard al startup que mata el servidor si `STATS_AUTO_COLLECT=True`.
- `STATS_ENABLED=false` en `.env` desactiva análisis adicionales (power words, view gap).
- Los stats se almacenan en `video_stats_history` y `channel_stats_history`.
- `POST /api/videos/stats` devuelve stats en tiempo real desde DB (no consume quota).

## Comandos frecuentes

```bash
# Test rápido de video
python3 test_video.py --canal canal2 --skip-scrape --quick

# Pipeline completo
python3 main.py run --canal canal2

# Subir video manual
python3 main.py upload --canal canal2

# Stats
python3 main.py stats --canal canal2

# Stats YouTube reales via API
curl localhost:8000/api/channels/1/youtube-stats
```

## 🛰️ Ejecución distribuida (SuperServer)

Las fases pesadas se reparten por la flota vía el motor distribuido de SuperServer
(`/root/superserver`; ver `spec/20` y `spec/22`). Se activan con flags de entorno y
**siempre caen a local** ante cualquier fallo (all-or-nothing):

| Flag | Fase | Definición |
|---|---|---|
| `AUTOTUBE_DIST_RENDER_V2=1` | render de escena | `autotube-render-scene` |
| `AUTOTUBE_DIST_CONCAT=1` | concat por batches | `autotube-concat-batch` |
| `AUTOTUBE_DIST_IMAGES=1` | imágenes IA (SD 1.5) | `autotube-ai-image` |
| `AUTOTUBE_DIST_YTDLP=1` | descarga de audio YouTube (modo viral) | `autotube-ytdlp-audio` |

- Puente al motor: `pipeline_dist/dsl_client.py` (escribe en el spool; sin cookies).
- Enganche de imágenes: `pipeline_dist/orchestrator_dist.py::_prefetch_ai_images`.
- Provisioning SD: `deploy/docker/build_sd.sh` + `distribute_sd_runtime.sh` (tag `local-sd`).
- Invocación manual: `ss-execute submit --definition autotube-ai-image --params '<json>' --wait`.
- Detalle de la fase de imágenes: `specs/ai-image-providers.md` y el doc de SuperServer `projects/autotube.md`.

### 🎙️ Descarga de audio YouTube en IP residencial (`autotube-ytdlp-audio`)

La casa (datacenter) recibe **HTTP 403 / "Sign in"** de YouTube al descargar media
con yt-dlp. Verificado (oct 2026, yt-dlp 2026.08.19): fallan `liveyourdre2` (casa),
`dedi3133109`, `vps649560`; **funcionan `josue` (81.202.137.109), `oficina`
(93.176.170.12) y `mail` (194.233.67.64, egress residencial vía túnel)**.

- Nodos etiquetados `ytdlp` en SuperServer (solo los verificados). La definición
  `autotube-ytdlp-audio` (`requiresTags: ['ytdlp']`, red habilitada) descarga y
  extrae el mp3 en el nodo y devuelve artefacto verificable (sha256/bytes).
- Enganche: `scrapers/youtube_viral.py::_download_audio` →
  `pipeline_dist/ytdlp_audio_dist.py::download_audio_dist` (flag
  `AUTOTUBE_DIST_YTDLP=1`; **fail-open** a la ruta local/egress).
- **Trampa:** el sandbox del executor vive en `/run` (**tmpfs `noexec`**); el
  binario PyInstaller de yt-dlp no puede auto-extraerse ahí. La definición fuerza
  `TMPDIR=/tmp` y `HOME=/tmp`.
- Provisioning: binario standalone `yt-dlp_linux` en `/usr/local/bin/yt-dlp`
  (los nodos tienen Python 3.4–3.8, demasiado antiguo para `pip install`).
- **Clips de shorts**: `autotube-ytdlp-clip` (misma tag `ytdlp`) descarga la
  sección del vídeo fuente cuando no hay mp4 local; usa `player_client=android`
  (el cliente por defecto solo ofrece HLS y el corte falla). Enganche:
  `api/services/shorts_scheduler.py::_resolve_source_video` →
  `pipeline_dist/ytdlp_clip_dist.py::download_clip_dist`.
- Invocación manual: `ss-execute submit --definition autotube-ytdlp-audio --params '<json>' --wait`.

**Estado (oct 2026):** nodos con `local-sd` = `mail`, `oficina`, `vps649560`.
`dedi3133109` y `josue` no pueden crear hilos en su contenedor (`can't start new thread`),
así que quedan fuera. La casa no se etiqueta (no debe auto-cargarse).

**Activación en producción:** `deploy/autotube-panel.service` exporta
`AUTOTUBE_DIST_IMAGES=1` (vía drop-in en `/etc/systemd/system/autotube-panel.service.d/`).
Ajustes por entorno (sin tocar código):
`AUTOTUBE_DIST_SD_THREADS` (def. código 3; **drop-in de producción = 2**),
`AUTOTUBE_DIST_SD_MAX_INFLIGHT` (def. 6),
`AUTOTUBE_DIST_SD_MAX_SCENES` (def. 0 = todas las AI-tier; >0 acota el nº de
imágenes pre-generadas por vídeo — cap de seguridad),
`AUTOTUBE_DIST_SD_TIMEOUT_SEC` / `AUTOTUBE_DIST_SD_PER_IMAGE_SEC` (timeout escalado),
`AUTOTUBE_DIST_SD_STALL_SEC` (def. 900 s → cancela y cae a local si no hay progreso).

> **Fuente de verdad del tuning:** el drop-in real
> `/etc/systemd/system/autotube-panel.service.d/10-superserver-dist.conf` fija
> `AUTOTUBE_DIST_SD_THREADS=2` y `AUTOTUBE_DIST_SD_MAX_INFLIGHT=6` (medido mejor
> que 3 por sobre-suscripción). `deploy/autotube-panel.service` no versiona estos
> valores; si se cambian, actualizar drop-in + esta nota.

**Alcance de la pre-generación (ago-oct 2026).** `_prefetch_ai_images` **acota**
la flota a las escenas cuyo primer tier es IA (`_classify_scenes` →
`scene_types[i] == "ai_image"`). Las `video_priority`/`stock_image_priority`
resuelven con stock primero y solo caen a `local_sd` tarde: pre-generarlas era
coste puro (antes 1 imagen por CADA escena → ~2 h de flota por vídeo, aunque
`ai_image_providers` prefiera `pollinations` y solo use la caché si este falla).
Se preserva el índice GLOBAL de escena para que el hash de prompt coincida 1:1
con `_try_ai_image_chain`. Si la clasificación falla, no se acota (fail-open).

**Elegibilidad de nodos (medido oct 2026).** La unidad de imagen pide
`cores = AUTOTUBE_DIST_SD_THREADS` (**2 en producción**). Con 2 cores, `vps649560`
entra; con 3 quedaba excluido. Con el drop-in a 2, la pre-generación de 2530
repartió entre `mail` (47), `oficina` (26) y `vps649560` (16). Subir a 3 vuelve a
excluir el nodo de 2 cores y sobre-suscribe `mail`; validar con un job real antes
de cambiarlo.

La guardia de estancamiento (`_wait_dist_stall_aware`) **no** considera `inflight>0`
como progreso: si no crece `accepted`/`generated` en `AUTOTUBE_DIST_SD_STALL_SEC`,
cancela y cae a local. Además, el chequeo corre también cuando el motor **nunca
publica** `results/<eid>.json` (`status() is None`): antes ese caso solo esperaba el
ceiling completo (hasta 25 h con 150 escenas).

**Equivalencia funcional (local ↔ flota).** El objetivo es que la ejecución en
la flota produzca el mismo resultado que en la casa. Garantizado por construcción:
mismos **pesos** (mismo snapshot `runwayml/stable-diffusion-v1-5`), **mismo
código** (`LocalSDProvider` + `AIImageUpscaler`, no una reimplementación), **mismos
parámetros** (la petición se construye en `media_fetcher._build_ai_request()`,
consumida por ambas rutas), **mismo post-proceso y resolución** (ESPCN multi-pase
+ LANCZOS + cap final) y **misma integración** (ruta canónica, dedup, escena 1:1).

No se garantiza igualdad **bit-a-bit** de los píxeles: Stable Diffusion es
estocástico y la versión de `torch` del contenedor (2.14) puede no coincidir con
la de la casa (2.13; `diffusers 0.39` sí coincide). La semilla es **determinista
por escena** (`sha1(video:idx:script)`), como exige `spec/20 §4` para que un
reintento sea idempotente aunque local use semilla aleatoria.

Verificación: `python3 scripts/verify_dist_image_equivalence.py` (local nativo vs
contenedor; compara resolución/formato/validez y reporta los sha256) y
`tests/test_ai_image_request.py` (estabilidad de la petición).

## 🧵 Cambios en paralelo (worktree + merge a producción)

El árbol principal (`/root/autotube`) queda **fijo en la rama de producción** (`master`).
Cada CAMBIO se trabaja en una copia aislada:

1. **`/git-workflow start`** crea la copia: `git worktree add -b work/<id> /root/.opencode-worktrees/autotube/<id>`.
   Se edita SOLO en la copia, nunca en el árbol principal.
2. Trabajar con commits atómicos `tipo: descripción` en la copia (el hook bloquea
   `.env`, `tokens/*.pickle`, `client_secret*.json` y secretos).
3. **`/git-workflow finish`**: merge `--no-ff` de `work/<id>` → `master` (bajo flock),
   resolviendo conflictos con marcadores de git si es necesario. Después ejecuta
   `bash scripts/apply_changes.sh` para publicar el cambio en el servicio en vivo.
4. **Push**: solo si existe remoto. Sin remoto, el merge ya dejó el código en producción
   (pendiente de apply_changes); reportar la acción manual exacta para la nube. Nunca inventar un remoto.
5. Si se pide OTRO cambio en la misma sesión, repetir el ciclo completo (nueva copia).
```

## 🚚 Despacho de subidas e inventario publicable (nov 2026)

Incidente: había 30 vídeos "pendientes de subir" y no se subía ninguno. 27 no
tenían certificado ASR, la cobertura los contaba como plan cubierto, el drenaje
pausaba la generación por una cola que no podía vaciarse y el despacho elegía el
primer candidato bloqueado y terminaba la pasada entera sin probar otro.

- **Una sola definición de «publicable»**:
  `api/services/publishable_inventory.py` — archivo presente, narración no
  truncada y **marcador ASR válido**. La usan el despacho de subidas,
  `packaging_recovery`, `publish_coverage`, `longform_drain` y el repack.
  La *preparación* No incluye condiciones temporales (ventana, cuota, espaciado,
  ventana de 48 h): ésas se re-evalúan al despachar.
- **Loop de subidas propio y supervisado** (`upload_dispatch` en `api/main.py`,
  `UPLOAD_DISPATCH_INTERVAL_SEC`=300, heartbeat `upload_dispatch`): una
  generación lenta o atascada ya no retrasa la salida de material terminado.
  Sigue respetando `scheduler_paused`, `YT_REMEDIATION_MODE` y todos los gates.
- **Clasificación previa** (`upload_scheduler._hold_unpublishable_candidates`):
  antes de seleccionar, todo candidato que el gate final rechazaría sale de la
  cola (`validation_failed` + alerta de narración, o `error` si el archivo no
  existe). Un vídeo bloqueado nunca aborta la pasada ni oculta a otro válido.
- **Reintento barato de ASR**: si la verificación rechaza el audio, se guarda el
  checkpoint `tts` con `pending_verification` y el reintento usa
  `orchestrator.phase_tts_resume` (re-verifica + CTA, **sin re-sintetizar**).
  Un checkpoint `pending_verification` NUNCA se considera TTS completo.
- **Admisión de RAM** (`pipeline/resource_admission.py`): reserva compartida por
  `flock` antes de cargar Kokoro/Whisper. Evita el check-then-act que causó 5
  OOM-kill (`Worker exited with code -9`) entre el 25 y el 27 de nov. Si no se
  admite, el job falla con «RAM insuficiente» (reintentable), nunca por contenido.
  Kill-switch: `RESOURCE_ADMISSION_ENABLED=false`.
- **Tope de RAM en vuelo** (`resource_admission.guard_memory`, nov 2026): la
  reserva es check-then-act; un worker llegó a 13.6 GB RSS el 30-nov y el kernel
  mató el servicio (`oom-kill`). Kokoro comprueba su propio RSS por bloque y
  aborta con «RAM insuficiente (guardia de memoria)» — reintentable, sin matar
  la API ni los demás jobs. Ajuste: `RESOURCE_GUARD_MAX_RSS_PCT` (def. 55 % del
  total) y `RESOURCE_GUARD_MIN_AVAILABLE_MB` (def. 900).
- **Sin deuda histórica**: al reanudar, el inventario válido se reasigna a
  franjas **futuras** normales. Nunca se comprimen publicaciones para compensar
  días pasados (solo se cubre el plan de HOY). Runbook:
  `docs/runbook-drenaje-cola-publicacion.md`.

## 🎙️ Invariante de integridad de narración (nov 2026)

Tras detectar narración "rara"/frases saltadas en shorts y largos, rigen estas
reglas duras (spec: `specs/narracion-integridad.md`):

1. **El audio narrado nunca se recorta.** `audio_del_MP4 ≥ duración_MP3 − 1.5 s`.
   El render de shorts valida `expected_duration_sec` y aborta si falta narración.
2. **Shorts: los clips de stock más cortos que su escena se repiten**
   (`-stream_loop -1`). Un clip de 9 s para una escena de 13 s ya no colapsa la
   cadena `xfade` ni hace que `-shortest` corte la voz.
3. **Shorts: el guion se ajusta por ORACIONES completas**, nunca por palabras
   sueltas. Si no cabe sin partir frases, se **regenera** el guion (nunca se
   publica un fragmento tipo "No eran simples ofrendas: los"). El presupuesto
   real (`voice_aware_word_budget`, prosodia incluida) se inyecta en el prompt.
4. **Edge-tts: los timestamps usan la duración REAL de cada MP3**, no el último
   `WordBoundary` (que ignoraba ~1 s/bloque de padding y desfasaba el SRT ~6 s).
5. **Long-form: las escenas son contiguas** (cada una incluye la pausa hasta el
   siguiente bloque) y el body debe cubrir la narración. `_assert_body_timeline_sync`
   falla si `audio > video + LONGFORM_MAX_TRAILING_AUDIO_SEC` (default 2 s);
   nunca más "trim at mux" silencioso de 8-26 s.
6. **`segmentos` del LLM deben cubrir el 100% del bloque**; si omiten una frase,
   se narra el `texto` completo (nunca se saltan oraciones).
7. **TTS nunca omite un bloque en silencio**: un fallo aborta/commuta de motor
   (`TTS_FAIL_ON_BLOCK_ERROR=true`); no se publica audio incompleto.
8. **Diagnóstico:** `python3 scripts/audit_narration_integrity.py --days 30`.
   Recuperación de shorts en cola: `python3 scripts/refix_truncated_shorts.py`
   (dry-run por defecto; `--apply` para re-renderizar, nunca re-sube).
9. Kill-switches: `SHORTS_LOOP_SHORT_VIDEO_CLIPS`, `SHORTS_SENTENCE_TRIM`,
   `LONGFORM_CONTIGUOUS_SCENES`, `TTS_TRIM_TRAILING_SILENCE`,
   `TTS_FAIL_ON_BLOCK_ERROR` (todos `true` por defecto).
10. **Gate ASR obligatorio antes de render/subida (nov 2026).** La duración no
    demuestra que se haya narrado cada frase. `pipeline/narration_verify.py`
    transcribe el MP3 (`faster-whisper`) y lo alinea contra el guion; cobertura
    global <0.93, un hueco de ≥6 palabras o una frase/bloque con <65% de
    cobertura de caracteres aborta. El marcador
    `<audio>.narration_ok.json` (y sidecar del vídeo) es **requisito fail-closed**
    para subir (`NARRATION_INTEGRITY_GATE=true`). `segmentos` exige cobertura
    **exacta** del 100%. La narración **nunca** se recorta: si el vídeo queda
    corto se congela el último frame (`tpad`). Inventario previo:
    `scripts/verify_narration_inventory.py`. Detalle:
    `docs/adr/ADR-20261114-narration-asr-gate.md`.
    - **Los marcadores son intocables mientras la entidad no se haya subido.**
      `pipeline/media_retention.py` protege por referencia el
      `<video>.narration_ok.json` y el audio TTS del short
      (`narration_verify.related_media_basenames`); un marcador cuyo media ya
      no existe sí se barre. El 30-nov-2026 el sweep borró 905 ficheros
      (marcadores incluidos) y 111 shorts `generated` quedaron retenidos.
    - **Recuperación sin re-sintetizar:** `narration_verify.verify_video_audio`
      transcribe la pista ya muxeada en el MP4 y la compara con los subtítulos
      preservados. `scripts/verify_narration_inventory.py --apply` libera los
      shorts recuperados (y pone en cuarentena los que no tienen referencia
      textual).
    - **Escalado ASR:** un fallo de cobertura límite SIN huecos contiguos se
      re-verifica con `NARRATION_ASR_ESCALATION_MODEL` (def. `medium`, margen
      `NARRATION_ASR_ESCALATION_MARGIN`=0.05) antes de rechazar el audio.
11. **Concat del body con padding por escena (nov 2026).** Cada segmento se
    renderiza con un número entero de frames y puede quedar hasta un frame
    corto; con 100+ escenas el déficit se acumulaba (2-5 s) y el body salía
    más corto que la narración. `_build_duration_preserving_concat_filter`
    recibe `planned_durations` y hace `tpad`+`trim` a fronteras acumuladas
    cuantizadas a frame. Si falla, el error correcto es "Rendered body is
    shorter than the planned timeline", no un problema de pauses.
    Recuperación automática: `api/services/render_recovery.py` (loop
    `render_recovery` en `api/main.py`) reencola una reassembly solo si el
    checkpoint tiene TODOS los medios; los vídeos con medios purgados se
    descartan con `scripts/discard_unrecoverable_videos.py`.
12. **WordBoundary de edge-tts: normalización SIMÉTRICA (nov 2026).** La
    validación de cobertura comparaba un texto esperado con los números
    expandidos (`19` → `diecinueve`) contra un stream que devuelve el dígito
    tal cual: la cobertura caía a ~0.8% en TODOS los bloques y el TTS moría en
    bucle durante días. `pipeline.narration_verify.wordboundary_report`
    canonicaliza números en AMBOS lados y tolera una sustitución puntual,
    pero aborta ante un hueco contiguo de ≥3 palabras. Config:
    `TTS_WB_MIN_COVERAGE` (0.95) y `TTS_WB_MAX_MISSING_RUN` (3).
13. **Fallback a Kokoro tras fallo de edge-tts.** El fallback asignaba
    `self.tts` (propiedad de solo lectura) → `can't set attribute 'tts'` y el
    job moría. Ahora escribe `self._tts`. Un certificado TTS **caducado**
    (`/var/lib/taildeck/tts_certification.json`) ya no provoca
    `no_certified_node`: se ignora y manda la allowlist (modo legacy), con
    warning en el log.

## 🎙️ Calidad de narración, escenas y packaging (dic 2026)

Spec: `specs/calidad-narracion-escenas-packaging.md` · changelog 2026-12-02.

- **Etiquetado compacto del guion (invariante).** El etiquetado por lotes NO
  devuelve el texto del bloque: sólo metadatos, identificados por `idx`, y se
  aceptan respuestas parciales (reintento por bloque). El fallback determinista
  por bloque **nunca** usa el título del vídeo como `search_query_en` ni deja
  `tono` vacío (`ENRICH_COMPACT_BATCH`, `ENRICH_BLOCK_RETRIES`).
- **Reglas de retención posicionales.** El playbook completo se inyecta sólo en
  el arranque; cada lote recibe la regla de su tramo y la prohibición de reabrir
  el gancho. Los capítulos avanzan por presupuesto de palabras. Las anclas de
  `SCRIPT_STRUCTURE` se describen por tipo, nunca como frases copiables.
- **Lint de estilo obligatorio tras generar el guion**
  (`pipeline/narration_style_lint.py`): muletillas máx. 1 por guion
  («se especula» 0) y 4-gramas repetidos → reescritura del bloque conservando
  cifras y nombres. KILL: `SCRIPT_STYLE_LINT_ENABLED=false`.
- **Prosodia:** el tono SUMA su delta al `VOICE_RATE`/`VOICE_PITCH` del canal
  (no lo sustituye) con topes; `pause_before_ms` es silencio real. Las voces de
  cada canal no cambian.
- **Escenas de long-form:** 2-7 s por clave `LONGFORM_*` (los shorts no se
  tocan); query por subescena vetando título y español; imagen de stock con
  paneo antes que la IA. Activo en canal2-5 vía `longform_visual_optin`.
- **Título completo:** todo `titulo_final` pasa por `pipeline/title_guard.py`
  (`db.update_video` y subida). Nunca se recorta por caracteres.
- **Miniaturas:** perfil saneado en runtime (`brighten_style_profile`), QC con
  luma objetivo 100-125, gradiente sólo detrás del texto, texto que complementa
  el título (≤1 palabra de contenido compartida) con evidencia del guion.

## 🗓️ Franjas y cadencia de shorts/longs (dic 2026)

- **Franjas por canal y tipo**: cada canal tiene sus propias franjas de
  shorts (**4-5**, `NUM_PEAKS_SHORT`/`OPTIMAL_PEAKS_SHORT`) y de longs
  (**3-4**, `NUM_PEAKS_LONG`/`OPTIMAL_PEAKS_LONG`), rankeadas 1=mejor. Se
  recalculan con el botón **"Optimizar franjas"** (o 1×/día) a partir de las
  vistas por hora REAL de publicación del tipo (`video_stats_history` /
  `short_stats`), watchtime y país (ES/LATAM), con fallback de nicho.
- **Reparto**: el día usa siempre la franja de mejor rank y rota las demás por
  días para aprovechar todas (`publish_allocator._rank_rotating_selection`).
- **Publicación ≠ generación (longs)**: los slots públicos/día los fija
  `public_longform_per_day` (panel + bonus de rotación). La generación se
  dimensiona por necesidad (slots sin vídeo en cola) y `long_drain` es el único
  freno. `longform_generation_per_day` NO recorta la publicación.
  Helpers: `planning_service._resolve_publication_per_day`.
- **Nunca apilar el backlog de shorts**: `redistribute_backlog_shorts_slots`
  reparte los slots `generated` por días completos a `cap`/día (3) y franjas
  distintas; cancela slots fantasma (short cancelled/failed) y asigna slot a
  shorts huérfanos. Reparación manual: `scripts/repair_shorts_slot_backlog.py`
  (dry-run por defecto; `--apply` hace backup antes).
- **Maratones**: el scrape profundo de Wikipedia tiene presupuesto de reloj
  (`MARATHON_DEEP_SCRAPE_MAX_SEC`, def. 600 s) y límites (6 categorías × 8
  artículos, rate limit ≤2 s). Sin esto se quedaba horas al 14%.


## 🧠 Motor multifuente de ideas (dic 2026)

Spec `specs/motor-ideas-multifuente.md` · operación `docs/motor-ideas-operacion.md`.
- **Reddit está BLOCKED y no se evade**: `REDDIT_SOURCE_STATE=blocked` → cero
  peticiones (nada de mirrors Arctic Shift/PullPush, ni old.reddit, ni proxy).
  Solo se reactiva con acceso legítimo restablecido y configuración expresa.
- **Motor** (`pipeline/ideas/`): captación global idempotente por proveedor/target
  y ventana (loop `ideas_ingest`, `flock` por DB), saneada por `SafeHttp`
  (SSRF/XML seguro/límite de bytes/secretos). No inventa popularidad: ausencia de
  métrica = `None`. Un fallo de fuente no detiene las demás (breaker + cooldown).
- **Banco**: ideas READY por canal con score explicable v1 y lineage a
  `source_items`/`source_runs`. `IDEA_ENGINE_MODE=on` añade ideas READY al pool
  de `phase_generate_script` (`source='idea:<prov>'`, `raw_content.idea_id`) sin
  sustituir ranking/niche-guard/dedup/content_safety existentes. `off`/`shadow`
  lo desconectan sin borrar datos.
- **Proveedor/feed nuevo** → conector en `pipeline/ideas/connectors/`, entrada en
  `config/ideas_catalog.py` con `verified: False`, fixture + test, y
  `scripts/ideas_cli.py sources probe` antes de `sources enable`.
