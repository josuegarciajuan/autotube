"""Default configuration values shared by all channels.

Every channel inherits these defaults automatically via ``config_bridge.py``.
Per-channel config modules (``config/{slug}_config.py``) only need to declare
the parameters that DIFFER from these defaults.

Merge order (highest wins):
  1. DB ``channels.config_json``  (UI edits, immediate effect)
  2. ``config/{slug}_config.py``  (per-channel overrides)
  3. ``config/defaults.py``       (this file — universal fallback)

To add a new parameter for ALL channels: add it here.
To override for a specific channel: add it to that channel's config module.
"""

from config.settings import DEFAULT_VIDEO_PROVIDERS, DEFAULT_VIDEO_FALLBACK_QUERIES

# ═══════════════════════════════════════════════════════════════════
# IDENTITY PLACEHOLDERS (override per channel)
# ═══════════════════════════════════════════════════════════════════

CANAL_NAME = "new_channel"
CANAL_DISPLAY_NAME = "New Channel"
CANAL_TAGLINE = ""
CANAL_OUTRO_TAGLINE = ""
CANAL_NARRATIVE_STYLE = "documental"
CANAL_STYLE_DESCRIPTION = ""
YOUTUBE_HANDLE = ""
YOUTUBE_CHANNEL_URL = ""
CHANNEL_ABOUT_SECTION = ""
CHANNEL_KEYWORDS = []
CANAL_INITIALS = "NC"
LANGUAGE = "es"                # narración: "es", "en", etc.
LOGO_SIZE = 140
LOGO_PATH = ""

# ── Egress aislado (agente por cuenta) ───────────────────────────
# Si este canal es gestionado por un agente egress, la URL del agente se
# muestra aquí (transparencia en el panel). La FUENTE DE VERDAD del par
# url/token es config/egress_agents.json (gitignored). Vacío/None = el canal
# se comporta como hoy (egress local directo por la IP del server).
EGRESS_AGENT_URL = None

# Packaging guardrails.  Channels may override these through their Python
# profile or DB config_json; pipelines must read them through config_bridge.
TITLE_MIN_CHARS = 28
TITLE_REQUIRED_SPECIFICITY = []
# Soft generation-side rule: when True, the metadata prompt requires the title
# to include a 4-digit year. It is NOT a hard upload gate (that is
# TITLE_REQUIRED_SPECIFICITY); it only guides the LLM.
TITLE_REQUIRE_YEAR = False
TITLE_BANNED_PATTERNS = ["nadie puede explicar", "te dejará sin palabras"]

# ── Title engine (v49) ─────────────────────────────────────────────
# Multi-candidate generation + deterministic rubric + caps policy.
TITLE_ENGINE_ENABLED = True
TITLE_CANDIDATE_COUNT = 5
TITLE_TARGET_MIN_CHARS = 45
TITLE_TARGET_MAX_CHARS = 65
# Hard ceiling. Channels override it; it must agree with TITLE_TARGET_MAX_CHARS
# so the engine never generates to one budget and cuts with another (W1).
TITLE_MAX_CHARS = 65
TITLE_CAPS_POLICY = "sentence"          # "sentence" | "title_case" | "one_word_caps"
TITLE_STYLE_GUIDE = ""
TITLE_GOOD_EXAMPLES = []
TITLE_BAD_EXAMPLES = []
# Per-channel closure used by the deterministic fallback (avoids every channel
# converging on the same generic "la historia que cambió el caso").
TITLE_FALLBACK_PHRASE = ""

# ── W2: search-demand planner (0 quota) ─────────────────────────────
# Feeds real autocomplete/Trends demand into the title engine. Competition via
# yt-dlp is opt-in (extra latency, 0 quota). Kill-switch: set to False.
TITLE_KEYWORD_PLANNER_ENABLED = True
TITLE_KEYWORD_MAX_SEEDS = 8
TITLE_KEYWORD_COMPETITION_ENABLED = False
TITLE_KEYWORD_INTENT_PREFIXES = ["cómo", "por qué", "qué pasó con", "la historia de"]
TITLE_KEYWORD_SUFFIXES = ["explicado", "caso", "documental"]

# ── W4: guardia de nicho ────────────────────────────────────────────
# Anchors per channel live in config/DB (never hardcoded). Empty = disabled.
# A source/title below TITLE_NICHE_FIT_MIN is suppressed, but only when an
# on-niche alternative exists (no channel starvation).
NICHE_GUARD_ENABLED = True
TITLE_NICHE_FIT_MIN = 0.3
NICHE_ANCHORS = []
# F4 — coherencia editorial: preferir DIFERIR antes que publicar fuera de nicho.
NICHE_GUARD_STRICT = False
# Secondary scrapers that require a residential proxy. Direct access returns
# 403 from this datacenter, so they stay disabled until the proxy is healthy.
ATLAS_OBSCURA_ENABLED = False
QUORA_ENABLED = False
# "soft" allows a bounded share of adjacent/exploratory themes; "strict" is the
# legacy binary guard. Adjacent topics are data-driven per channel.
NICHE_GUARD_MODE = "strict"
NICHE_STRETCH_MIN_SCORE = 0.20
NICHE_STRETCH_ALLOWANCE_PCT = 0.15
NICHE_ADJACENT_TOPICS = []
NICHE_BLOCKED_TOPICS = []
# F4 — series de contenido del canal: [{name, seed_queries, episodes}]
CONTENT_SERIES = []

THUMBNAIL_MAX_OVERLAY_CHARS = 32
THUMBNAIL_BANNED_OVERLAY_CLAIMS = ["oculto", "real", "prohibido"]
RECOVERY_CHECKPOINTS_ENABLED = False

# Review governance is opt-in in DB config_json/system_state. Defaults are
# deliberately inert so existing channels and already-created videos are not
# changed by the feature.
REVIEW_GOVERNANCE_ENABLED = False
REVIEW_GOVERNANCE_ACTIVATION_KEY = "review_governance_activation_at"
REVIEW_GOVERNANCE_NICHE_GUARD_ENABLED = False
REVIEW_GOVERNANCE_NICHE_KEYWORDS = []
REVIEW_GOVERNANCE_AMBIGUOUS_REVIEW = True

# ── Anti-repetición de temáticas (v58, sep 2026) ───────────────────
# Registro compartido long-form + shorts por canal (tabla consumed_topics).
# Una vez elegida una temática se marca como consumida de forma permanente y
# ningún candidato futuro con solapamiento de palabras clave por encima del
# umbral se vuelve a generar. Kill-switch de emergencia:
# system_state["topic_dedup_disabled"] = "true".
TOPIC_DEDUP_ENABLED = True
TOPIC_DEDUP_THRESHOLD = 0.5     # solapamiento mínimo |A∩B| / max(|A|,|B|)
TOPIC_DEDUP_MIN_TOKENS = 2      # tokens significativos compartidos mínimos

# ── Dedup semántico + veto cruzado (experimento de recuperación de alcance) ──
# Capa sobre el dedup de tokens: embeddings del proveedor IA ya integrado para
# atrapar paráfrasis que no comparten tokens. Degrada a tokens si no hay
# embeddings disponibles (nunca falla abierto a publicar repetidos).
TOPIC_DEDUP_SEMANTIC_ENABLED = True
TOPIC_DEDUP_SEMANTIC_THRESHOLD = 0.86   # similitud coseno mínima
# Un tema consumido por OTRO canal tampoco se repite (evita la señal de
# contenido repetitivo entre canales del mismo operador).
TOPIC_CROSS_CHANNEL_DEDUP_ENABLED = True

# ── Fase 2: seeding de temas por demanda de búsqueda (experimento) ───────────
# Invierte el flujo de selección de tema: siembra CONSULTAS desde el
# autocompletado público de YouTube (0 cuota, sin OAuth) a partir de las
# keywords SEO del canal, las puntúa y las persiste como candidatos auditables
# (tabla topic_demand_candidates, migración v65). Los shorts las usan para
# idear y el long-form las usa como señal de ranking.
# Fail-open: sin red no cambia el comportamiento. Kill-switch:
# system_state["topic_seeding_disabled"]="true".
TOPIC_SEEDING_ENABLED = True
TOPIC_SEED_MAX_QUERIES = 12     # candidatos a persistir/utilizar por canal
TOPIC_SEEDING_MIN_SCORE = 0.0   # score mínimo de demanda para persistir
TOPIC_SEED_QUERIES = []         # consultas semilla explícitas por canal

# ── Gate de novedad de guion (T1.4, experimento de recuperación) ─────────────
# Bloquea guiones casi-idénticos a uno anterior del mismo canal (patrón de
# plantilla = contenido inauténtico). Se evalúa ANTES de TTS/render.
SCRIPT_HISTORY_GATE_ENABLED = True
SCRIPT_HISTORY_GATE_THRESHOLD = 0.55   # Jaccard de 4-gramas (conservador)

# ── Arquetipos narrativos variables (T1.5) ──────────────────────────────────
# Lista vacía = usar los arquetipos por defecto de
# ``pipeline/narrative_archetypes.py``. Un canal puede sobrescribirla con sus
# propios dicts {key, name, guidance} para forzar su repertorio.
NARRATIVE_ARCHETYPES = []

# ── Fase 3: bucle de retención con curvas (experimento de recuperación) ──────
# Cierra el lazo histórico→generación: recolecta la curva de audiencia
# (audienceWatchRatio × elapsedVideoTimeRatio), la mapea a las fases del guion
# (phase_id de scene_ranges) y deriva una directiva que se inyecta en el prompt.
# Kill-switch sin despliegue: RETENTION_FEEDBACK_ENABLED=False o
# system_state["retention_feedback_disabled"]="true".
RETENTION_FEEDBACK_ENABLED = True
RETENTION_TARGET_PCT = 40.0           # objetivo del experimento (spec §5)
RETENTION_LOOKBACK_DAYS = 90          # ventana de vídeos analizados
RETENTION_CURVE_MAX_VIDEOS = 20       # curvas recolectadas por canal y recolección
RETENTION_CURVE_MIN_VIDEOS = 3        # mínimo para calcular una señal fiable
RETENTION_CURVE_MIN_POINTS = 5        # mínimo de buckets por curva
RETENTION_FOCUS_MAX_PHASES = 2        # fases débiles que se citan en la directiva
RETENTION_FEEDBACK_MAX_AGE_HOURS = 48 # caducidad de la señal cacheada
# Report type de persistencia de la curva en video_analytics_detailed
# (dimension = elapsedVideoTimeRatio, metric_value = audienceWatchRatio).
RETENTION_CURVE_REPORT_TYPE = "audience_retention"
RETENTION_CURVE_RRP_REPORT_TYPE = "audience_retention_rrp"

# ── Embudo de alcance: YouTube Reporting API (reach reports) ─────────────────
# La Analytics API no expone impresiones orgánicas ni CTR; el Reporting API sí
# (bulk, cuota propia). Kill-switch: poner False desactiva la recolección del
# embudo sin desplegar (ver scripts/collect_reach_reports.py).
REACH_REPORTS_ENABLED = True
# Informes a procesar por job en cada pasada. 0 = backfill completo (tope duro
# interno de 90) para bajar de una vez los 30 días históricos del job nuevo.
REACH_REPORTS_MAX_PER_JOB = 0
# Tope GLOBAL de informes por canal y pasada (suma de los 3 jobs). Acota el
# tiempo de la fase reach: con un backlog de 90×3 informes y ~2 s/informe, sin
# este tope la recolección de stats podía tardar horas. Los informes son
# diarios, así que 12/pasada van muy por delante de la generación; el backlog
# histórico se drena en pasadas sucesivas. 0 = sin tope extra.
REACH_REPORTS_MAX_PER_RUN = 12

# ═══════════════════════════════════════════════════════════════════
# TEST MODE
# ═══════════════════════════════════════════════════════════════════

TEST_MODE = False

TEST_SCRIPT_WORDS_MIN = 450
TEST_SCRIPT_WORDS_MAX = 700
TEST_SCRIPT_SCENES_MIN = 10
TEST_SCRIPT_SCENES_MAX = 12
TEST_SCRIPT_BLOCKS_MIN = 3
TEST_SCRIPT_BLOCKS_MAX = 5
TEST_VIDEO_DURATION_TARGET = 3.5

QUICK_TEST_SCRIPT_WORDS_MIN = 80
QUICK_TEST_SCRIPT_WORDS_MAX = 120
QUICK_TEST_SCRIPT_SCENES_MIN = 3
QUICK_TEST_SCRIPT_SCENES_MAX = 4
QUICK_TEST_SCRIPT_BLOCKS_MIN = 2
QUICK_TEST_SCRIPT_BLOCKS_MAX = 3
QUICK_TEST_VIDEO_DURATION_TARGET = 0.5
QUICK_TEST_IMAGES_PER_SCENE = 3

# ═══════════════════════════════════════════════════════════════════
# PRODUCTION DEFAULTS (override per channel)
# ═══════════════════════════════════════════════════════════════════

PROD_SCRIPT_WORDS_MIN = 900
PROD_SCRIPT_WORDS_MAX = 1500
PROD_SCRIPT_SCENES_MIN = 6
PROD_SCRIPT_SCENES_MAX = 10
PROD_SCRIPT_BLOCKS_MIN = 6
PROD_SCRIPT_BLOCKS_MAX = 10
PROD_VIDEO_DURATION_MIN = 6
PROD_VIDEO_DURATION_MAX = 9

# Scene duration enforcement
# Media-specific limits are used by the production timeline.  The legacy
# SCENE_DURATION_* values remain supported for older direct VideoEditor callers.
#
# ═══ SEMANTICS (scene_planner) ═══════════════════════════════════════════
#   *_MIN  = HARD limit: no scene may ever fall below it. Never violated.
#   *_MAX  = SOFT limit: a scene may exceed it ONLY when splitting would
#            create a sub-scene below *_MIN (a "soft exception", logged).
#   *_DEFAULT_TARGET = preferred average duration per media type when the
#            current narrative phase defines no specific target.
IMAGE_SCENE_DURATION_MIN = 5.0        # HARD minimum
IMAGE_SCENE_DURATION_MAX = 7.0        # SOFT maximum

# ── Escenas cortas de long-form (dic 2026) ───────────────────────────
# La narración se subdivide en unidades de 1-2 frases y cada unidad es una
# escena visual de 3-6 s (suelo 2 s, máximo flexible 7 s). Más escenas =
# más variación visual y mejor correspondencia escena↔frase. Solo long-form.
LONGFORM_IMAGE_SCENE_DURATION_MIN = 2.0
LONGFORM_IMAGE_SCENE_DURATION_MAX = 7.0
LONGFORM_VIDEO_SCENE_DURATION_MIN = 2.0
LONGFORM_VIDEO_SCENE_DURATION_MAX = 7.0
VIDEO_SCENE_DURATION_MIN = 4.0        # HARD minimum
VIDEO_SCENE_DURATION_MAX = 6.0        # SOFT maximum
IMAGE_SCENE_DEFAULT_TARGET = 5.5
VIDEO_SCENE_DEFAULT_TARGET = 5.0
SCENE_SYNC_TOLERANCE_SEC = 0.15
SCENE_DURATION_MIN = 8.0
SCENE_DURATION_MAX = 16.0

# Average video duration target
VIDEO_AVERAGE_DURATION_MIN = 7
VIDEO_DURATION_DISCREPANCY_MIN = 2

# ═══════════════════════════════════════════════════════════════════
# NARRATIVE TONE PLACEHOLDERS (override per channel)
# ═══════════════════════════════════════════════════════════════════

CANAL_TONE = ""
TARGET_AUDIENCE = ""
TARGET_AUDIENCE_PSYCHOGRAPHIC = {}

# ═══════════════════════════════════════════════════════════════════
# REDDIT DEFAULTS
# ═══════════════════════════════════════════════════════════════════

REDDIT_SORT = "top"
REDDIT_TIME = "month"
REDDIT_LIMIT = 25

# ═══════════════════════════════════════════════════════════════════
# GOOGLE NEWS DEFAULTS
# ═══════════════════════════════════════════════════════════════════

GOOGLE_NEWS_LANGUAGE = "es"
GOOGLE_NEWS_COUNTRY = "ES"

# ═══════════════════════════════════════════════════════════════════
# CONTENT SOURCE DEFAULTS (override per channel)
# ═══════════════════════════════════════════════════════════════════

REDDIT_SUBREDDITS = []
WIKIPEDIA_CATEGORIES = []
SCRAPE_SOURCES = [
    {"plugin": "reddit", "priority": 1},
    {"plugin": "wikipedia", "priority": 2},
    {"plugin": "atlas_obscura", "priority": 3},
    {"plugin": "rss", "priority": 4},
    {"plugin": "google_news", "priority": 5},
]
ATLAS_OBSCURA_CATEGORIES = ["wonders", "history", "unique"]
RSS_FEEDS = []
GOOGLE_NEWS_QUERIES = []

# ═══════════════════════════════════════════════════════════════════
# VISUAL STYLE DEFAULTS (override per channel)
# ═══════════════════════════════════════════════════════════════════

IMAGE_STYLE_MODIFIERS = "cinematic documentary photography, 16:9, atmospheric"
# Shared AI treatment for every channel. Individual channels may override only
# AI_VISUAL_COLOR_GRADING to preserve this hybrid documentary / YouTube-impact
# visual language while retaining their own palette.
AI_VISUAL_IMPACT_STYLE = (
    "hybrid cinematic documentary photography with high-impact YouTube visual "
    "storytelling, immediate readable focal subject, vivid saturated colour, "
    "high contrast, dramatic dynamic lighting, strong subject-background "
    "separation with creamy bokeh, premium editorial detail, eye-catching composition"
)
AI_VISUAL_COLOR_GRADING = (
    "vibrant high-contrast cinematic colour grade, luminous vivid colour, "
    "bright luminous highlights with rich readable shadow detail, "
    "natural skin tones, punchy saturation without oversaturation"
)
COLOR_PALETTE = {
    "primary": (40, 40, 60),
    "secondary": (15, 20, 35),
    "accent": (200, 150, 50),
    "text": (240, 240, 240),
    "text_shadow": (8, 8, 8),
    "tertiary": (35, 35, 45),
    "warning": (220, 180, 30),
}
FILM_GRAIN_OPACITY = 5
FILM_GRAIN_FRAMES = 8
KEN_BURNS_ZOOM_MIN = 4
KEN_BURNS_ZOOM_MAX = 12
# Ken Burns motion is deliberately restrained: profiles vary per image while
# keeping a small static share to give the eye regular resting points.
KEN_BURNS_STATIC_PROBABILITY = 0.10
KEN_BURNS_MOTION_FACTOR = 0.55
KEN_BURNS_ZOOM_FACTOR = 0.65

# ═══════════════════════════════════════════════════════════════════
# AI IMAGE UPSCALING (shared across all channels)
# ═══════════════════════════════════════════════════════════════════

# Pollinations (flux) devuelve imágenes a su resolución nativa 1024×576
# aunque se pida 1920×1080; Local SD genera a 512×512. Para evitar el
# aspecto borroso al escalarlas en el render:
#   1. se upscalean localmente (ESPCN_x2 de OpenCV dnn_superres) hasta la
#      resolución mínima objetivo;
#   2. se aplica unsharp mask para recuperar nitidez percibida (el paso que
#      de verdad elimina la borrosidad — benchmark: +56% de nitidez).
AI_UPSCALE_ENABLED = True
AI_UPSCALE_MIN_WIDTH = 1920
AI_UPSCALE_MIN_HEIGHT = 1080
# Modelo de super-resolución: "espcn" (rápido, ~1s), "edsr" (lento ~300s),
# "lapsrn", "fsrcnn". Descargado una sola vez a output/models/.
AI_UPSCALE_MODEL = "espcn"
# Factor de escala del modelo (debe coincidir con el modelo elegido:
# espcn → 2, edsr/fsrcnn → 4, lapsrn → 8).
AI_UPSCALE_SCALE = 2
# Fuente del modelo (ESPCN_x2 ~86 KB, descargado una sola vez a output/models/)
AI_UPSCALE_MODEL_URL = (
    "https://raw.githubusercontent.com/fannymonori/TF-ESPCN/master/export/ESPCN_x2.pb"
)
# Unsharp mask post-upscale (nitidez percibida).
# 0.7/1.4: más agresivo que el 0.4/2.0 anterior — las fuentes 1024×576 quedan
# notablemente más nítidas tras el upscale ESPCN_x2 (benchmark +56% con 0.4;
# con 0.7 el halo sigue sin ser visible pero la textura se percibe más crispa).
AI_UPSCALE_SHARPEN_ENABLED = True
AI_UPSCALE_SHARPEN_AMOUNT = 0.7   # 0 = desactivado; 0.4 equilibrado → 0.7 vívido
AI_UPSCALE_SHARPEN_SIGMA = 1.4    # radio del desenfoque gaussiano (más ajustado)

# ═══════════════════════════════════════════════════════════════════
# SUBTITLE STYLE (shared across all channels)
# ═══════════════════════════════════════════════════════════════════

SUBTITLE_FONT_SIZE = 52
SUBTITLE_SHADOW_WIDTH = 3
SUBTITLE_POSITION_X = 0.5
SUBTITLE_POSITION_Y = 0.88
SUBTITLE_POP_START = 0.95
SUBTITLE_POP_END = 1.05
SUBTITLE_MAX_CHARS = 50
SUBTITLE_PHRASE_GAP = 0.4

SUBTITLES_ENABLED = False

# ═══════════════════════════════════════════════════════════════════
# MEDIA PROVIDER TIMEOUTS
# ═══════════════════════════════════════════════════════════════════

# HTTP timeout (seconds) for Pixabay API search requests.
# Increased from 15s to 30s to reduce timeouts under load.
PIXABAY_API_TIMEOUT = 30

# ═══════════════════════════════════════════════════════════════════
# MEDIA STRATEGY DEFAULTS
# ═══════════════════════════════════════════════════════════════════

# Fase 0 (calidad-coherencia): structured per-scene asset decision log.
# One `asset_decision ...` line per chosen scene (ASSET_DECISION_LOG_ENABLED).
# Default True (observability only — never changes behaviour). Channels may
# override it via their config / DB config_json.
ASSET_DECISION_LOG_ENABLED = True

# ── Observabilidad estructurada (oct 2026) ─────────────────────────
# Emite eventos JSON correlacionados a ``logs/obs/`` (pipeline/observability.py).
# El módulo es fail-open absoluto: cualquier fallo de logging se traga y NUNCA
# interrumpe generación/render. ``OBS_LOG_ENABLED=False`` o
# ``OBS_LOG_LEVEL="off"`` son un no-op total sin errores.
# Canales pueden sobrescribir estas claves vía su config / DB config_json; el
# módulo resuelve el valor con prioridad variable de entorno > config del canal
# > default de aquí.
OBS_LOG_ENABLED = True
# off | summary | detail | trace. "detail" añade eventos por escena; "trace"
# añade el texto completo de prompts/respuestas LLM (que en detail solo se
# registran como sha1 + longitud, nunca el texto).
OBS_LOG_LEVEL = "detail"
OBS_LOG_DIR = "logs/obs"
OBS_LOG_MAX_MB = 50
OBS_LOG_BACKUPS = 10
OBS_LOG_RETENTION_DAYS = 14
# 0.0 = descarta eventos de escena; 1.0 = todos. Solo aplica en detail/trace.
OBS_LOG_SAMPLE_RATE = 1.0

# ── Alertas de error agregadas (oct 2026) ──────────────────────────
# Cualquier record ERROR+ de todo el sistema y las excepciones no capturadas
# se convierten en UNA alerta crítica agregada por (tipo/entidad) con contador,
# en vez de una alerta por incidente. Independiente de OBS_LOG_ENABLED/LEVEL:
# apagar el detalle fino NO silencia los errores. El kill-switch total es
# OBS_ERROR_ALERTS_ENABLED=False.
OBS_ERROR_ALERTS_ENABLED = True
# debug | info | warning | error | critical (record level mínimo a alertar).
OBS_ERROR_ALERTS_MIN_LEVEL = "error"
# Minutos de cooldown in-process por clave antes de reescribir en la DB.
# El contador se sigue acumulando y se refleja en la siguiente escritura.
OBS_ERROR_ALERT_COOLDOWN_MIN = 30
# Substrings case-insensitive contra logger.name + mensaje: si casan, no alerta.
OBS_ERROR_ALERT_IGNORE = []
# Tamaño de la cola acotada del handler (si se llena, descarta y cuenta).
OBS_ERROR_ALERT_QUEUE_SIZE = 500

# Fase 2 (calidad-coherencia): editorial review of generated scripts.
# ON by default (oct 2026): generate_v2 attempts at most
# SCRIPT_EDITORIAL_REVIEW_MAX_CALLS repair passes and keeps the ORIGINAL
# script unless the repaired version passes validation AND improves the
# validator score. Purely additive: it never triggers model failover and
# never blocks generation (fail-open). Channels may override both keys via
# their config / DB config_json.
SCRIPT_EDITORIAL_REVIEW_ENABLED = True
SCRIPT_EDITORIAL_REVIEW_MAX_CALLS = 1

# Fase 3 (calidad-coherencia): deliberate temporal segments.
# When True, per-scene ``temporal_segments`` from the theme context override
# the global era for the scenes they cover and exempt those scenes from
# anachronism vetoes (e.g. a present-day excavation inside a historical
# documentary). Purely additive and fail-open: no segment → global era.
# Channels may override it via their config / DB config_json.
THEME_TEMPORAL_OVERRIDES_ENABLED = True

# ── Fase 4b: verificador visual de assets (calidad-coherencia) ──────
# "off"     → no-op absoluto.
# "observe" → analiza el candidato elegido y registra hallazgos; NUNCA
#             descarta ni bloquea nada.
# "enforce" → además descarta candidatos con logo confirmado o resolución
#             claramente insuficiente y prueba el siguiente dentro del
#             presupuesto. Activado por defecto (oct 2026); fail-open ante
#             cualquier error (si la verificación falla, se acepta el asset).
VISUAL_VERIFY_MODE = "enforce"
# Máximo de candidatos verificados por escena en modo "enforce". Al agotar
# el presupuesto se acepta el siguiente candidato sin verificar (fail-open).
VISUAL_VERIFY_MAX_CANDIDATES = 3
# ── Fase 4b: alertas agregadas de sobre-rechazo visual ──────────────
# Cuando "enforce" descarta una fracción alta de candidatos (o deja escenas
# sin asset), se emite UNA alerta crítica agregada por vídeo con metadata
# suficiente para estudiarlo. Solo observabilidad: no cambia la semántica de
# aceptación/rechazo ni el presupuesto ni el fail-open del verificador.
VISUAL_VERIFY_ALERT_ENABLED = True
# Fracción mínima de rechazos sobre candidatos verificados para alertar.
VISUAL_VERIFY_ALERT_REJECT_RATIO = 0.5
# Mínimo de candidatos verificados para considerar la ratio representativa.
VISUAL_VERIFY_ALERT_MIN_CANDIDATES = 5
# Alerta específica si una escena se queda sin asset tras los descartes.
VISUAL_VERIFY_ALERT_SCENE_ALL_FAILED = True

MEDIA_STRATEGY = {
    # ── Existing ────────────────────────────────────────────────
    "media_per_block": 1,
    "prefer_video": True,
    "max_video_blocks_pct": 80,
    "target_video_pct": 80,

    # ── P01: semantic retrieval selector (opt-in) ───────────────
    # Default remains legacy until external review and a labelled benchmark.
    # MEDIA_SELECTOR=legacy|semantic and MEDIA_SELECTOR_SHADOW=true|false can
    # override these values via environment without editing channel configs.
    "media_selector": "legacy",
    "media_selector_shadow": False,
    # P03 calibrated on 36 real scenes (60 candidate pools, auto-eval):
    # 0.18 keeps F1 within 0.02 of the 0.20 optimum while raising recall
    # 0.76 -> 0.85.  Inactive while MEDIA_SELECTOR=legacy.
    "semantic_min_relevance_score": 0.18,
    "semantic_embedding_backend": "auto",
    "semantic_embedding_model": "sentence-transformers/all-MiniLM-L6-v2",
    "semantic_embedding_cache": "",
    # Calibrate against the P01 benchmark corpus before raising the threshold.
    "semantic_retrieval_budget": {
        "max_total": 80,
        "max_per_provider": 30,
        "max_per_query": 24,
        "max_pages_per_provider": 2,
        "max_queries": 10,
        "top_k": 10,
        "top_n_download": 3,
        "provenance_candidate_limit": 12,
        "provenance_rejected_limit": 12,
    },
    "semantic_ranking_weights": {
        "semantic": 0.35,
        "lexical": 0.15,
        "action": 0.18,
        "subject": 0.12,
        "environment": 0.08,
        "era": 0.05,
        "metadata_quality": 0.04,
        "provider_prior": 0.03,
        "negative_constraint": 0.50,
        "no_metadata_ceiling": 0.12,
    },

    # ── P02: visual intelligence (opt-in, disabled by default) ──
    # Modes: off | text_only | embedding_only | frame_embedding_only |
    #        full_visual.  MEDIA_SELECTOR remains legacy by default.
    "visual_mode": "off",
    "visual_embedding_backend": "none",
    "visual_embedding_model": "openai/clip-vit-base-patch32",
    "visual_model_version": "",
    "visual_device": "cpu",
    "visual_allow_model_download": False,
    "visual_cache_enabled": True,
    "visual_cache_path": "",
    "visual_preview_fetch": True,
    "visual_frames_enabled": True,
    "visual_vlm_mode": "none",
    "visual_vlm_model": "",
    "visual_vlm_enabled": True,
    "visual_min_similarity": 0.26,
    "visual_preview_min_similarity": 0.18,
    "visual_frame_min_similarity": 0.20,
    "visual_combined_threshold": 0.26,
    "visual_vlm_min_confidence": 0.45,
    "visual_constraints_enabled": True,
    "visual_era_check_enabled": True,
    "visual_reject_on_negative": True,
    "visual_reject_on_era": True,
    "visual_budget": {
        "visual_preview_candidates": 12,
        "visual_shortlist": 6,
        "visual_download_candidates": 2,
        "visual_preview_bytes": 524288,
        "visual_preview_total_bytes": 6291456,
        "visual_preview_timeout": 8.0,
        "visual_embedding_batch_size": 8,
        "visual_frame_count": 6,
        "visual_frame_max_count": 8,
        "visual_vlm_candidates": 2,
        "visual_vlm_max_frames": 4,
        "visual_vlm_timeout": 45.0,
    },
    "visual_weights": {
        "text": 0.50,
        "preview": 0.15,
        "frame": 0.20,
        "vlm": 0.15,
        "technical_quality": 0.05,
        "negative_penalty": 0.60,
        "era_penalty": 0.30,
        "must_include_penalty": 0.25,
    },

    # ── Stock image resolution preference (Fase 1) ──────────────
    # When True, image candidates whose declared width is known and below
    # `min_stock_image_width` are deferred in favour of larger candidates.
    # If every candidate is small, the low-res one is still accepted with
    # quality_flag="low_res" (never blocks the pipeline).
    "prefer_large_download": True,
    "min_stock_image_width": 1280,
    "min_stock_image_height": 720,
    "max_placeholder_pct": 0,
    "video_fallback_to_image": True,
    "video_min_duration": 4,
    "video_max_duration": 20,
    "video_sources": ["pexels"],
    "video_providers": DEFAULT_VIDEO_PROVIDERS,
    "video_fallback_queries": DEFAULT_VIDEO_FALLBACK_QUERIES,
    "crossfade_min": 0.3,
    "crossfade_max": 0.7,
    "xfade_batch_size": 25,           # max segments per ffmpeg xfade invocation (RAM safety; 25 ≈ 1.5 GB peak)
    "ai_image_fallback": True,
    "ai_max_per_video": 5,

    # ── AI Image Primary (Phase 1) ─────────────────────────────
    # When True, scenes classified as 'ai_image' use AI generation
    # as their primary tier (before falling back to stock images).
    "ai_image_primary": True,
    # Ordered list of free AI providers to try:
    #   1. local_sd      (CPU ~2-3 min/img; **cached** by the fleet prefetch
    #                     `autotube-ai-image` for AI-tier scenes → instant)
    #   2. stable_horde  (free crowdsourced cloud, ~2 min/img incl. queue)
    # local_sd goes BEFORE stable_horde so the pre-generated fleet cache wins;
    # stable_horde is the fallback when the fleet is unavailable/uncached.
    # Pollinations DESCATALOGADO (oct 2026): su API quedó tras el muro de pago
    # x402 (402 Payment Required) y dejó de ser fiable. Se retira de la cadena;
    # el proveedor sigue en el código por si se reactiva con token.
    "ai_image_providers": ["local_sd", "stable_horde"],
    # Circuit breaker for Pollinations 402 (Payment Required). After the first
    # 402 in a process, skip Pollinations for this cooldown (seconds) so it
    # doesn't flood logs/alerts and waste the attempt budget; retried once the
    # cooldown elapses so the fast path returns when the service recovers.
    "ai_pollinations_break_cooldown_sec": 1800,
    # Optional global style prefix injected into every AI prompt.
    # None → auto-derived from channel COLOR_PALETTE + IMAGE_STYLE_MODIFIERS
    #   by the VisualCoherenceEngine.
    "ai_style_prefix": None,
    # Cache directory for AI-generated images (per-channel via output dir).
    "ai_cache_enabled": True,
    # Model override for Pollinations (None = use Pollinations default: flux).
    "ai_pollinations_model": None,
    # Local SD generation steps (fewer = faster, lower quality).
    # ago 2026: 20 → 8. El fallback local_sd tardaba ~15 min/imagen a 20
    # steps, provocando timeouts de la fase media y OOM por RAM sostenida.
    # 8 steps ≈ 4-6 min, calidad aceptable para b-roll documental.
    "ai_local_sd_steps": 8,

    # ── Stable Horde (free, crowdsourced cloud; oct 2026) ──────────
    # API key for https://stablehorde.net. None → anonymous shared key
    # ("0000000000", lowest priority). A free registered account gives better
    # queue priority; set STABLE_HORDE_API_KEY in .env or override here.
    "ai_stable_horde_api_key": None,
    # Model published on the Horde (e.g. "stable_diffusion", "Realistic Vision").
    "ai_stable_horde_model": "stable_diffusion",
    # width/height must be multiples of 64. A 0-kudos account is capped at
    # <=692px; larger requests require upfront kudos. 640x384 is upscaled later.
    "ai_stable_horde_width": 640,
    "ai_stable_horde_height": 384,
    "ai_stable_horde_steps": 14,
    "ai_stable_horde_cfg_scale": 7.0,
    # Overall wall-clock budget per image (queue + generation) and poll interval.
    "ai_stable_horde_timeout_sec": 300,
    "ai_stable_horde_poll_sec": 6,
    "AI_IMAGE_PROMPT_EXCEPTIONS": {"positive": [], "negative": []},

    # ── Video Scene Control (Phase 2 / Fase 4b) ────────────────
    # Minimum % of scenes that should try stock video.
    "video_scene_pct_min": 20,
    # Maximum % of scenes that may try stock video. Fase 4b raises it to 80:
    # clips are now eligible across the FULL runtime (position only decays
    # their priority), with image fallback whenever no suitable clip exists.
    "video_scene_pct_max": 80,
    # Absolute hard cap on number of video assets regardless of scene count.
    # Fase 4b: 0 means "no fixed cap" — the RAM governor (MAX_ABSOLUTE_VIDEOS
    # in media_fetcher) remains the safety ceiling. On long videos the
    # governor may sit below `target_video_time_pct` (RAM safety first).
    "video_scene_hard_cap": 0,
    # Only assign video to scenes within the first X% of total runtime.
    # Fase 4b: kept as a *preference* window (priority decays faster outside
    # it) but it no longer excludes late scenes.
    "video_first_half_pct": 40,
    # Minimum scene duration (seconds) to be eligible for video.
    # Matches the new VIDEO_SCENE_DURATION_MAX=7s pacing: scenes ≥6s in the
    # first half still qualify for stock video.
    "video_min_scene_duration": 6,
    # Avg quality threshold (0-1). Above this → keep searching up to max %.
    "video_quality_threshold": 0.5,
    # % of non-video scenes that prioritize real stock images (Pixabay/Unsplash)
    # over AI-generated images. 0 = AI-first everywhere (previous behavior).
    "stock_image_pct": 15,
    # Fase 4b: share of the TOTAL screen time that should be covered by video
    # rather than images. Measured by scene duration (not scene count);
    # falling short only logs an informative warning — never aborts.
    "target_video_time_pct": 80,

    # ── Pollo AI (credits, kept as absolute last resort) ───────
    "pollo_ai_enabled": True,

    # ── Visual Bible (Phase 3, NUEVO) ──────────────────────────
    # When True, a second LLM call generates a visual bible JSON
    # (protagonist, recurring elements, scene visual concepts).
    "visual_bible_enabled": True,      # Phase 3; enabled in production
    # LLM model for visual bible. None = same model as script LLM.
    "visual_bible_model": None,
    # If visual bible LLM fails, fallback to the script's LLM.
    "visual_bible_fallback": True,

    # ── Shot Type Rotation (Phase 3) ───────────────────────────
    "shot_type_distribution": {
        "establishing": 0.15,
        "detail": 0.25,
        "mood": 0.30,
        "action": 0.20,
        "symbolic": 0.10,
    },

    # ── Stock Relevance & Era Anchoring (multi-channel) ────────
    # When True, historical scenes anchor their stock queries with an
    # era-specific phrase (e.g. "17th century wooden sailing ship") and
    # skip anachronistic candidates (modern city footage) via provider
    # metadata tags. Disabling restores the previous era-agnostic search.
    "era_anchor_enabled": True,
    # Hook/climax scenes are the retention-critical beats. They should only
    # receive STOCK VIDEO when the visual bible is available (so the clip is
    # grounded in the video's global visual direction). Without a bible they
    # fall back to AI images for guaranteed coherence. See _classify_scenes.
    "hook_climax_video_requires_bible": True,
    # Minimum narrative-keyword overlap a candidate must reach to be
    # preferred over lower-scored candidates. 1 = any keyword match.
    "relevance_min_overlap": 1,
    # When True (and >=2 candidates have metadata), ONE extra LLM call
    # reorders candidates so the best match downloads first. Off by
    # default — costs a call per page and adds latency.
    "llm_relevance_filter": False,

    # ── Fase 4a: action/context-aware selection (calidad-coherencia) ──
    # When True, candidates that depict the narrated action are boosted over
    # generic label matches in the deterministic ranking.
    "action_scene_boost": True,
    # When True, a scene with a concrete action refuses a candidate without
    # any action overlap unless it is the last resort (fail-open: if no
    # candidate matches the action, the full list is used). Default True
    # (oct 2026) = strict action matching, still fail-open.
    "require_action_match": True,
    # Maximum % of scenes that may end up on a GENERIC fallback tier
    # (context/establishment or motif/symbolic). Exceeding it logs a warning
    # but never aborts the pipeline. 0-100.
    "max_generic_fallback_pct": 20,
}

# ═══════════════════════════════════════════════════════════════════
# TRANSITIONS
# ═══════════════════════════════════════════════════════════════════

TRANSITION_ENABLED = True
TRANSITION_DURATION_MIN = 1.0
TRANSITION_DURATION_MAX = 5.0

# ═══════════════════════════════════════════════════════════════════
# BACKGROUND MUSIC
# ═══════════════════════════════════════════════════════════════════

BACKGROUND_MUSIC_ENABLED = True
BACKGROUND_MUSIC_VOLUME = -18.0
BACKGROUND_MUSIC_DUCK_VOLUME = -28.0

# ═══════════════════════════════════════════════════════════════════
# INTRO / OUTRO DEFAULTS
# ═══════════════════════════════════════════════════════════════════

INTRO_DURATION_SEC = 3.0
OUTRO_DURATION_SEC = 5.0

OUTRO_CTA_LIKE = "👍 Like"
OUTRO_CTA_SUBSCRIBE = "❤️ Suscríbete"
OUTRO_CTA_BELL = "📢 Comparte"

# ═══════════════════════════════════════════════════════════════════
# YOUTUBE METADATA DEFAULTS
# ═══════════════════════════════════════════════════════════════════

YT_CATEGORY_ID = "27"  # Education
YT_PRIVACY_STATUS = "public"

AUTO_MARK_ALTERED_CONTENT = True
AUTO_END_SCREENS = True

# Scheduled Publishing
PUBLISH_MODE = "immediate"
GENERATION_LEAD_HOURS = 36
PUBLISH_TIMEZONE = "Europe/Madrid"
PUBLISH_JITTER_MIN = 15
PUBLISH_WARMUP_MIN = 5
PUBLISH_WINDOW_SPREAD_MIN = 90

# ── Ventana máxima de calentando (regla dura, sep 2026) ────────────────
# Un vídeo subido como privado (warming) NUNCA debe esperar más de
# MAX_WARMUP_HOURS horas hasta su publicación: subir privado días antes es una
# señal de spam y además desincroniza la planificación. Si un vídeo no cabe en
# la ventana [target_public_at - MAX_WARMUP_HOURS, target_public_at - warmup],
# se queda en `awaiting_upload` (preferible) en vez de subirse pronto.
MAX_WARMUP_HOURS = 48

# ── Colchón de generación (regla dura, sep 2026) ───────────────────────
# Nº mínimo de vídeos en `awaiting_upload` por canal que la fábrica mantiene
# para que la válvula de subida nunca se quede seca. Si el colchón baja, la
# generación añade un slot extra (la generación no consume cuota de YouTube).
MIN_AWAITING_UPLOAD_BUFFER = 2

# ── Tope de publicaciones long-form por canal y día (antiban, ago 2026) ──
# Tras strikes de spam, YouTube penaliza las ráfagas de publicaciones del mismo
# canal (mismo día / misma hora). Este tope limita CUÁNTOS vídeos pueden hacerse
# públicos por canal y día natural (tz local del canal), se aplique el camino
# que se aplique (repack self-heal, planificación, esparcido post-strike).
# Sobrescribible por canal vía config_json (MAX_LONGFORM_PUBLISH_PER_DAY).
# Alineado con el techo antiban VIDEOS_PER_DAY_MAX=1 de gradual_resume.
MAX_LONGFORM_PUBLISH_PER_DAY = 1

# ── Techo duro de cadencia (antiban, ago 2026) ─────────────────────
# Tras 3 strikes de spam en 4 días (canal5 19/8, canal4 20/8, canal3 22/8), la
# causa raíz confirmada fue la FRECUENCIA (2 long-forms + 2 shorts/día percibidos
# como spam). Este techo limita a 1 long-form/día por canal en TODOS los puntos
# de decisión: planificación (planning_service._resolve_videos_per_day), subidas
# de backlog (upload_scheduler) y restauración post-strike (spam_mitigation).
# Uniforme: se aplica a todos los canales por igual, sin excepciones.
LONGFORM_DAILY_HARD_CAP = 1

# ── Tope de GENERACIÓN long-form por canal/día (ago 2026) ─────────
# Desacoplado de subida/publicación: la generación NO consume cuota de YouTube
# (generate_only, sin llamadas API), así que puede superar el tope de 1/día de
# subida/publicación. Los vídeos generados de más se encolan en awaiting_upload
# y la válvula (upload_scheduler 1/día + publish_scheduler 1/día) los despacha
# a tiempo. Sobrescribible por canal vía config_json (longform_generation_per_day).
# 0 = sin generación planificada (equivalente a canal pausado para long-form).
LONGFORM_GENERATION_PER_DAY = 1

# ── Upload spacing (backlog drain) ─────────────────────────────
# Mínimo de horas entre subidas long-form del MISMO canal. Evita que
# un backlog de vídeos pasados se despache en ráfagas ("en fila") cuando
# vuelve la cuota. Se lee vía config_json en upload_scheduler.
# ago 2026 (antiban): 3h → 6h — el patrón de ráfagas alimentó el flag
# de spam de YouTube (strikes de ago-2026 en los 4 canales).
MIN_SAME_CHANNEL_UPLOAD_GAP_HOURS = 6

# ── Cap de subidas por cuenta Google (antiban, ago 2026) ─────────
# Los strikes de YouTube se registran POR CUENTA/PROYECTO GCP, no por canal.
# Dos canales hermanos que comparten cuenta pueden saturarla aunque cada uno
# cumpla su cap individual. Límite de SUBIDAS TOTALES (long-form + shorts)
# por cuenta Google y día. 0 = desactivado.
ACCOUNT_DAILY_UPLOAD_CAP = 4

# ═══════════════════════════════════════════════════════════════════
# SHORTS DEFAULTS
# ═══════════════════════════════════════════════════════════════════

SHORTS_ENABLED = True
SHORTS_MAX_CLIPS_PER_VIDEO = 5
SHORTS_CLIP_SCHEDULE = [
    {"offset_days": 1, "count": 1},
    {"offset_days": 3, "count": 1},
    {"offset_days": 5, "count": 1},
]

# ── Quota pruning (ago 2026): shorts se suben SIN playlist ni cross-promote ──
# Solo los videos long-form se añaden a playlist tras la subida (orchestrator).
# SHORTS_LONGFORM_LINK_ENABLED es el master switch: False apaga todo el
# cross-promote de shorts (run_post_publish_promotion) en las 5 rutas de subida.
SHORTS_LONGFORM_LINK_ENABLED = False
# ago 2026 (E3 funnel): el link al long-form en la DESCRIPCIÓN del short es
# GRATIS (solo texto, 0 cuota de YouTube API) y es el principal embudo
# short→long. Independiente de SHORTS_LONGFORM_LINK_ENABLED (que solo apaga
# playlist/comentario, que SÍ cuestan cuota). Los shorts nuevos SIEMPRE llevan
# "📺 Video completo → youtu.be/XXXX" en su descripción.
SHORTS_DESCRIPTION_LINK_ENABLED = True
SHORTS_PLAYLIST_AUTO = False
SHORTS_FIRST_COMMENT_LINK = False
SHORTS_PER_VIDEO_PLAYLIST = False
SHORTS_PLAYLIST_NAME = "Shorts"

# ── v2: New distribution system (Aug 2026) ──────────────────────
SHORTS_NATIVE_RATIO = 0.50            # 50% native, 50% clip (equilibrado — Fase 0)
SHORTS_ADAPTIVE_DISTRIBUTION = True   # Auto-adjust based on 14-day performance
SHORTS_ADAPTIVE_CHECK_DAYS = 14       # Re-evaluation window
SHORTS_ADAPTIVE_RATIO_MIN = 0.20      # Floor (never below 20% native)
SHORTS_ADAPTIVE_RATIO_MAX = 0.60      # Ceiling (never above 60% native)
SHORTS_ADAPTIVE_STEP = 0.10           # ±10% adjustment per evaluation
SHORTS_MIN_NATIVE_PER_DAY = 1         # Minimum native shorts per day
# ago 2026 (antiban): clips desactivados por defecto (2 → 0). Los clips
# son contenido reciclado del long-form y el mayor imán de flag de spam
# de YouTube. Per-channel overridable vía shorts_planning_config.
SHORTS_CLIPS_PER_LONG = 0             # Fixed: clip shorts per long video (antiban: 0)
SHORTS_HOOK_OVERLAY_FONT_SIZE = 48    # Hook text overlay (3s)
SHORTS_HOOK_OVERLAY_DURATION_SEC = 3.0
SHORTS_HOOK_OVERLAY_FADE_SEC = 0.3

SHORTS_MAX_DURATION_SEC = 58.0          # YouTube Shorts max = 60 s; leave 2 s buffer. Per-channel overridable.

# ── Shorts en cola durante bloqueo por spam (ago 2026) ──────────
# Durante el ban, los shorts nativos se GENERAN y quedan con status 'generated'
# (sin subir) para despachar la cola al desbloquearse. Tope por canal para no
# llenar disco/LLM. ago 2026 (Fase 2 fábrica continua): 30 → 60 — la cola es
# el "backlog de shorts" que la válvula de goteo drena según el perfil de
# pacing (1/día por canal en strike).
MAX_QUEUED_NATIVE_SHORTS_PER_CHANNEL = 60

# Shorts "standalone" (tema descubierto on-demand, sin slot planificado).
# DESACTIVADO por defecto: el valor de DB `shorts_standalone_per_day` manda; si
# la fila falta/NULL se usa esto. Antes el fallback era 2 y el 0 explícito se
# trataba como 2 (verdad en dic-2026: los 4 canales tenían 0 y solo el canal
# más reciente generaba todos los standalone).
SHORTS_STANDALONE_PER_DAY = 0

# ═══════════════════════════════════════════════════════════════════
# THUMBNAIL DEFAULTS
# ═══════════════════════════════════════════════════════════════════

THUMBNAIL_WIDTH = 1280
THUMBNAIL_HEIGHT = 720
THUMBNAIL_FONT_SIZE = 56
THUMBNAIL_BORDER_WIDTH = 5
THUMBNAIL_FONT_FAMILY = "DejaVuSans-Bold"
# Tipografía por perfil visual (no por slug): el canal hereda la fuente de su
# estilo. Se aplica solo si el canal no ha fijado una fuente distinta.
THUMBNAIL_FONT_FAMILY_BY_STYLE = {
    "ancient_mystery": "DejaVuSerif-Bold",
    "distress_signal": "NimbusSansNarrow-Bold",
}
THUMBNAIL_SHOW_4K_BADGE = False
THUMBNAIL_TEXT_STROKE_WIDTH = 3
THUMBNAIL_TEXT_STROKE_COLOR = "#000000"
THUMBNAIL_STYLE_OVERRIDE = True

# ── v3 (tema-primero, sep 2026): diversidad y color por contenido ──
# El color deja de ser seña de identidad: nace de la imagen del tema y se
# elige un acento que no repita el tono dominante de los últimos vídeos.
# "channel_palette" restaura el comportamiento legacy (tinte por canal).
THUMBNAIL_COLOR_MODE = "image_content"
# La firma corporativa se sostiene en: reglas de composición, marco/borde,
# tipografía fija y sello/badge. Los overlays temáticos (MAYDAY, ECG...) pasan
# a uso puntual (off por defecto) para no convertirse en patrón.
THUMBNAIL_FRAME_STYLE = "corner_marks"
THUMBNAIL_THEMATIC_OVERLAYS_ENABLED = False
THUMBNAIL_LAYOUT_POOL = [
    "topic_hero", "subject_closeup", "artifact_document",
    "split_diagonal", "negative_space_top", "center_burst",
]
THUMBNAIL_LAYOUT_HISTORY_DEPTH = 3
THUMBNAIL_ACCENT_HUE_DISTANCE_MIN = 40
THUMBNAIL_EMPHASIS_ENABLED = True
# "auto" deja que la política decida el rol de la cara por tipo de sujeto.
THUMBNAIL_FACE_ROLE = "auto"
THUMBNAIL_TYPOGRAPHY_POOL = ["DejaVuSans-Bold"]

# ── W3 (sep 2026): OverlaySpec, fuente única del texto de miniatura ──
# Presupuestos compartidos por generador, pintor y validador (antes eran
# 14/24 en el generador, 14/28 en el pintor y 32 en el validador).
THUMBNAIL_OVERLAY_BUDGETS = {"l1": 14, "l2": 24, "badge": 10}
# El gate de subida rechaza un overlay vacío cuando es True.
THUMBNAIL_REQUIRE_TEXT = True

# ── Ronda CTR (nov 2026): legibilidad y composición deterministas ──
# El feed muestra la miniatura a ~100 px de alto. Estos límites evitan los
# defectos que destruían CTR: texto mutilado, sombras aplastadas, texto sobre
# el sujeto y badges ilegibles.
THUMBNAIL_MAX_DARK_RATIO = 0.35       # fracción de píxeles < luma 50 tolerada
THUMBNAIL_MAX_GRADIENT_OPACITY = 110  # el gradiente ya no aplasta la imagen
THUMBNAIL_MAX_VIGNETTE = 0.15
THUMBNAIL_CONTRAST_BOOST_MAX = 1.25   # sin el ×1.3 oculto del pipeline
THUMBNAIL_SATURATION_MAX = 1.35
# ── Brillo objetivo (dic 2026) ──────────────────────────────────────
# Medido: mediana de luma 63/255 en las últimas 60 miniaturas, sano 100-125.
THUMBNAIL_TARGET_LUMA_MIN = 100
THUMBNAIL_TARGET_LUMA_MAX = 125
THUMBNAIL_MIN_LUMA = 85               # por debajo se re-procesa más brillante
THUMBNAIL_MIN_SATURATION = 1.10       # suelo de color de miniatura
THUMBNAIL_SALIENT_CROP = True         # recorte 16:9 centrado en el sujeto
THUMBNAIL_TEXT_PANEL_MODE = "auto"    # auto | always | never
THUMBNAIL_TEXT_PANEL_OPACITY = 120
THUMBNAIL_BADGE_FONT_PX = 40          # ~5,5 px a 100 px de alto (legible)
# "quota" (dic 2026): reparto mixto ~40 % con rostro por canal, racha máx. 2,
#   ventana de 20 vídeos; rostro real de stock solo para person/medical.
# "person_only": la cara solo protagoniza si la persona ES la historia.
THUMBNAIL_FACE_ROLE_POLICY = "quota"
THUMBNAIL_FACE_TARGET_RATIO = 0.4    # fracción objetivo de miniaturas con rostro
THUMBNAIL_FACE_WINDOW = 20           # ventana móvil de vídeos del canal
THUMBNAIL_FACE_MAX_STREAK = 2        # racha máxima seguidas con/sin rostro
# Identidad visual propia por canal (se sobrescribe en config/{slug}_config.py).
#   light: descripción de la luz/atmósfera (eje único, siempre brillante)
#   palette_phrase: combinación de color de la identidad
#   anomaly_marker: marcador visual del detalle extraño de la escena
THUMBNAIL_IDENTITY = {
    "light": "bright vivid colors, high key lighting, strong rim light, high contrast",
    "palette_phrase": "",
    "anomaly_marker": "",
}
# Sellos de credibilidad que NO se pueden pintar sin evidencia en el guion.
THUMBNAIL_BADGE_CLICHES = [
    "oculto", "oculta", "real", "prohibido", "impactante", "increible",
    "increíble", "secreto", "secreta", "nadie", "exclusivo", "inedito",
    "inédito", "shock", "impensable", "caso real", "archivo", "expediente",
]

# ── Fase 1 packaging ──
# El A/B real (3 variantes de miniatura, ganador por CTR) se activa POR CANAL
# ── Guardia de idioma de títulos (nov 2026) ────────────────────────
# Evita publicar títulos en inglés en canales en español. Primero en modo
# warning; TITLE_LANGUAGE_GUARD_BLOCK=True lo convierte en bloqueante.
TITLE_LANGUAGE_GUARD_ENABLED = True
TITLE_LANGUAGE_GUARD_BLOCK = False
TITLE_ALLOWED_LANGUAGES = ("es",)

# ── Pilares de contenido ───────────────────────────────────────────
# La señal de pilar se activa automáticamente si CONTENT_PILLARS existe.
# PILLAR_OVERUSE_PENALTY documenta la penalización suave por defecto.
PILLAR_OVERUSE_PENALTY = 0.15

# vía `ENABLE_AB_TESTING` (definido abajo, en el bloque AB_*); el flag global
# `config.settings.ENABLE_AB_TESTING` queda como fallback legacy.
# Saneo determinista de títulos antes del truncado. Opt-in por canal.
TITLE_HARDEN_ENABLED = False

# ═══════════════════════════════════════════════════════════════════
# VOICE / TTS DEFAULTS
# ═══════════════════════════════════════════════════════════════════

VOICE_ID = "es-ES-AlvaroNeural"
VOICE_SECONDARY = "es-MX-DaliaNeural"
VOICE_VOLUME = "+0%"

VOICE_SSML = {
    "break_after_hook": '<break time="800ms"/>',
    "break_before_climax": '<break time="1200ms"/>',
    "emphasis_numbers": '<emphasis level="strong">',
    "emphasis_end": '</emphasis>',
    "prosody_rate_slow": '<prosody rate="slow" pitch="-2st">',
    "prosody_end": '</prosody>',
}

TTS_ENGINE = "kokoro"
KOKORO_VOICE = "em_santa"
KOKORO_PAUSE_BETWEEN_BLOCKS = 0.8

# ═══════════════════════════════════════════════════════════════════
# EXPRESSIVE NARRATION (prosodia por tono)
# ═══════════════════════════════════════════════════════════════════
# Cuando está activo, cada bloque (y opcionalmente sub-frases) lleva un
# "tono" canónico que modula rate/pitch/volume + pausa del narrador.
# Desactivado ⇒ comportamiento legacy (solo TTS_STRATEGY por tipo de bloque).
EXPRESSIVE_NARRATION = True

# Tope de sub-frases por bloque (evita multiplicar llamadas TTS).
TONO_MAX_SEGMENTS_PER_BLOCK = 3

# Tono por defecto si el LLM no aporta uno válido.
TONO_DEFAULT = "neutro"

# Vocabulario canónico de tonos. Cualquier valor fuera de esta lista
# se normaliza a TONO_DEFAULT (o se deriva de emocion/tipo).
TONO_CATALOG = [
    "neutro", "suspense", "misterio", "tension", "revelacion",
    "asombro", "tristeza", "esperanza", "reflexion", "enfasis", "cierre",
]

# Perfil de prosodia por tono. Heredable y sobrescribible por canal.
#   rate/pitch/volume: strings estilo edge-tts ("-18%", "+3Hz", "+2%")
#   pause_after_ms: silencio insertado tras el segmento (expresividad)
#   pause_before_ms: silencio ANTES del segmento (golpe dramático)
#
# Recentrado (dic 2026): los 11 perfiles anteriores frenaban casi siempre
# (8 de 11 con rate negativo, hasta -18%) y movían el pitch ±1-4 Hz, así que
# la narración salía lenta y plana. Ahora la media de rate ronda 0, el rango
# de pitch llega a ±10 Hz y las revelaciones llevan pausa previa.
PROSODY_PROFILES = {
    "neutro":     {"rate": "+0%", "pitch": "+0Hz",  "volume": "+0%", "pause_after_ms": 250, "pause_before_ms": 0},
    "suspense":   {"rate": "-8%", "pitch": "-6Hz",  "volume": "+0%", "pause_after_ms": 600, "pause_before_ms": 300},
    "misterio":   {"rate": "-5%", "pitch": "-4Hz",  "volume": "+0%", "pause_after_ms": 500, "pause_before_ms": 200},
    "tension":    {"rate": "+6%", "pitch": "+2Hz",  "volume": "+3%", "pause_after_ms": 300, "pause_before_ms": 0},
    "revelacion": {"rate": "-4%", "pitch": "+8Hz",  "volume": "+6%", "pause_after_ms": 350, "pause_before_ms": 800},
    "asombro":    {"rate": "+5%", "pitch": "+10Hz", "volume": "+4%", "pause_after_ms": 350, "pause_before_ms": 200},
    "tristeza":   {"rate": "-10%", "pitch": "-8Hz", "volume": "-2%", "pause_after_ms": 700, "pause_before_ms": 150},
    "esperanza":  {"rate": "+2%", "pitch": "+3Hz",  "volume": "+0%", "pause_after_ms": 400, "pause_before_ms": 0},
    "reflexion":  {"rate": "-6%", "pitch": "-3Hz",  "volume": "+0%", "pause_after_ms": 600, "pause_before_ms": 250},
    "enfasis":    {"rate": "-8%", "pitch": "+5Hz",  "volume": "+6%", "pause_after_ms": 300, "pause_before_ms": 350},
    "cierre":     {"rate": "-6%", "pitch": "-2Hz",  "volume": "+0%", "pause_after_ms": 500, "pause_before_ms": 0},
}

# Versión de PROSODY_PROFILES. Subirla fuerza a reemplazar una copia
# antigua guardada en la DB (perfiles lentos y sin pause_before_ms).
PROSODY_PROFILES_VERSION = 2

# Cómo combinar el rate/pitch del canal con el delta del tono (N7).
# "add"  → se SUMAN (recomendado: una revelación acelera la voz base del canal)
# "replace" → el tono sustituye el valor del canal (comportamiento anterior)
PROSODY_RATE_MODE = "add"
# Límites del rate efectivo tras combinar (evita voces arrastradas o atropelladas).
PROSODY_RATE_MIN_PCT = -20
PROSODY_RATE_MAX_PCT = 15
# Límites del pitch efectivo (por encima de ±15 Hz suena robótico).
PROSODY_PITCH_MIN_HZ = -15
PROSODY_PITCH_MAX_HZ = 15
# Pausa entre bloques: varía con el tono en vez de ser fija.
TONO_BLOCK_PAUSE_ENABLED = True

# ═══════════════════════════════════════════════════════════════════
# DYNAMIC VIDEOS PER DAY (auto-adjust by recovery planner)
# ═══════════════════════════════════════════════════════════════════
# Master switch — set False to disable auto-adjust entirely
# Fase 0 estabilización (ago 2026): desactivado para evitar el feedback
# negativo (bugs → baja success_rate → Dynamic VPD baja videos_per_day).
DYNAMIC_VPD_ENABLED = False
# Starting point for all channels (overridable per-channel)
VIDEOS_PER_DAY_BASE = 2
# Floor and ceiling — dynamic algorithm will never go outside [MIN, MAX]
VIDEOS_PER_DAY_MIN = 1
VIDEOS_PER_DAY_MAX = 4
# Re-evaluate every N hours
DYNAMIC_VPD_CHECK_INTERVAL_H = 6
# Last N jobs to compute success rate
DYNAMIC_VPD_SUCCESS_WINDOW = 10
# Success rate threshold: >= this value → eligible for +1 boost
DYNAMIC_VPD_SUCCESS_THRESHOLD = 0.7
# If awaiting_upload >= this, may reduce slots (pipeline pressure)
DYNAMIC_VPD_BACKLOG_BOOST = 4
# Extra slots when recovering from scheduler pause (quota exhaustion)
DYNAMIC_VPD_CATCHUP_BOOST = 2
# Catch-up boost duration in hours after pause recovery
DYNAMIC_VPD_CATCHUP_DURATION_H = 48
# New channels (< this many published) get +1 slot boost
DYNAMIC_VPD_NEW_CHANNEL_THRESHOLD = 30
# Maximum total vpd for channels sharing a Google account
DYNAMIC_VPD_SHARED_ACCOUNT_MAX = 6

# ═══════════════════════════════════════════════════════════════════
# MARATHON DEFAULTS
# ═══════════════════════════════════════════════════════════════════

MARATHON_ENABLED = False
MARATHON_VIDEO_DURATION_TARGET = 60
MARATHON_NUM_SECTIONS = 12
MARATHON_SCRIPT_WORDS_MIN = 8000
MARATHON_SCRIPT_WORDS_MAX = 12000
MARATHON_SCRIPT_BLOCKS_MIN = 50
MARATHON_SCRIPT_BLOCKS_MAX = 90
MARATHON_OUTLINE_CHAPTERS = 15
# DEPRECATED: no se lee en runtime (el % de vídeo del marathon se define en
# full_pipeline_worker). Se conserva para no romper configs serializados.
MARATHON_MEDIA_VIDEO_PCT = 20
MARATHON_LLM_MAX_BATCHES = 150
MARATHON_LLM_MAX_EMPTY_STRIKES = 20
MARATHON_PUBLISH_MODE = "scheduled"

# Mín backlog REAL por canal (solo no-maratones en awaiting_upload, es decir
# pendientes de subir) para disparar marathon. Los maratones ya generados y las
# subidas en warming (uploaded_private) NO cuentan: evita el bucle de
# realimentación en el que un maratón justifica generar el siguiente.
# Umbral total = MARATHON_BACKLOG_PER_CHANNEL × canales con MARATHON_ENABLED=True.
MARATHON_BACKLOG_PER_CHANNEL = 4

# Cooldown entre marathons del MISMO canal (horas). 0 = SIN cooldown explícito:
# el canal solo queda limitado por MARATHON_MIN_CHANNEL_INTERVAL_HOURS (suelo
# duro). Se lee del config_json del canal (MARATHON_COOLDOWN_HOURS) con fallback.
MARATHON_COOLDOWN_HOURS = 0

# Suelo duro de separación entre maratones del MISMO canal (horas). Se aplica
# SIEMPRE (no es evitable con MARATHON_COOLDOWN_HOURS=0): el intervalo efectivo
# es max(MARATHON_COOLDOWN_HOURS, MARATHON_MIN_CHANNEL_INTERVAL_HOURS). Fija la
# cadencia máxima real a ~1 maratón por canal cada 36h. Se reescribe al terminar
# o fallar el maratón (record_marathon), así el reloj cuenta desde la finalización.
# 36h (antes 48h) mantiene la protección anti-ráfaga pero acelera ~33% el drenaje
# de cola cuando hay backlog: 3 canales → ~2 maratones/día en vez de 1.5.
MARATHON_MIN_CHANNEL_INTERVAL_HOURS = 36

# Suelo reducido mientras el MODO DRENAJE de long-forms está activo (hay canales
# con cola por encima del techo). El objetivo es vaciar la cola generando
# maratones —que tardan horas en producirse— sin subir la cadencia de
# publicación normal. Fuera del drenaje vuelve al suelo antiban de 36h.
MARATHON_DRAIN_MIN_INTERVAL_HOURS = 12

# ── MARATHON TITLE STRATEGY ──

# Fórmulas de título para maratones. {topic} se reemplaza con el tema.
# Se elige una aleatoriamente para cada maratón.
MARATHON_TITLE_FORMULAS = [
    "{topic}: El Documental Definitivo",
    "La Historia COMPLETA de {topic} | Documental",
    "{topic} — Lo Que NADIE Te Ha Contado",
    "De Principio a Fin: {topic}",
    "El Misterio de {topic} | Documental Completo HD",
    "{topic}: La Verdad Que Cambió Todo",
    "ATENCIÓN: {topic} — Documental Impactante",
    "Lo Que Descubrieron Sobre {topic} Es Increíble",
]

# Tipos de hook para el título del maratón. Define la emoción que debe evocar.
MARATHON_HOOK_TYPES = [
    "revelacion_impactante",    # "Descubrieron algo que cambió la historia"
    "misterio_sin_resolver",    # "Nadie ha podido explicar esto"
    "conocimiento_exclusivo",   # "Información que pocos conocen"
    "prohibido_u_oculto",       # "Lo que no quieren que sepas"
    "asombro_cientifico",       # "La ciencia no puede explicarlo"
    "amenaza_inminente",        # "Esto podría cambiar tu vida"
    "secreto_ancestral",        # "Secretos que estuvieron enterrados siglos"
]

# Validación de título pre-publicación (usar LLM)
MARATHON_VALIDATE_TITLE = True

# Score mínimo de "viralidad" para aprobar el título (1-10)
MARATHON_MIN_VIRALITY_SCORE = 7

# Requisitos que debe cumplir un título de maratón
MARATHON_TITLE_REQUIREMENTS = [
    "Debe generar curiosidad inmediata en las primeras 5 palabras",
    "Debe incluir al menos 1 power word del nicho",
    "NO debe ser clickbait engañoso (debe cumplir lo que promete)",
    "Debe tener entre 40 y 80 caracteres",
    "Debe sonar a documental/película, no a video amateur de YouTube",
    "NO debe usar mayúsculas en toda la frase (solo palabras clave)",
]

# ═══════════════════════════════════════════════════════════════════
# VIRAL MIRROR DEFAULTS
# ═══════════════════════════════════════════════════════════════════

VIRAL_ENABLED = True
VIRAL_CONTENT_MODE = "rewrite"
VIRAL_MAX_AGE_DAYS = 29
# Nicho ANTES de escribir guion (dic-2026): un candidato viral fuera de nicho se
# descarta sin descargar/transcribir/generar (ahorra ~25 min de LLM por descarte).
# Usa el mismo guardián que `_defer_if_off_niche` (token + semántico). Kill-switch.
VIRAL_PRECHECK_NICHE = True

# ── Discovery v2 (dic-2026): velocidad, umbral por edad y búsqueda más ancha ──
# "velocity" = vistas/día × frescura (un vídeo de 200k en 5 días gana a uno de
# 11M de hace 4 años). "views" = comportamiento legacy (vistas totales).
VIRAL_SCORING = "velocity"
# Vistas mínimas según la EDAD del vídeo (días). None = sin tope de edad.
VIRAL_MIN_VIEWS_BY_AGE = ((30, 50_000), (180, 150_000), (730, 400_000), (None, 1_000_000))
# Resultados por consulta en yt-dlp (antes 15: los top históricos copaban todo).
VIRAL_DISCOVERY_RESULTS_PER_QUERY = 25
# Segunda búsqueda por consulta ordenada por fecha de subida (ytsearchdate).
VIRAL_DISCOVERY_DATE_SORT = True
# Rotación determinista (día+canal) de las consultas para explorar el pool.
VIRAL_QUERY_ROTATION = True
# Sembrar consultas con títulos de ideas READY del motor multifuente.
VIRAL_SEED_FROM_IDEAS = True

# ── Planificación de fuente viral (Configuración de Programación) ──
# viral_per_day: mínimo GARANTIZADO de long-forms virales por día para el canal.
# viral_day_boost_weight: probabilidad (0-1) de que CADA slot restante por
#   encima del mínimo se planifique como viral. Con 2 vídeos/día, 1 + 0.8
#   ⇒ ~90% de los long-forms generados son virales; con 3/día ⇒ ~87%.
# Estos defaults son la fuente única cuando el canal no los define en
# config_json (así la UI no muestra un 0 fantasma que el motor ignora).
VIRAL_PER_DAY = 1
VIRAL_DAY_BOOST_WEIGHT = 0.8

# ── Robustez del descubrimiento/procesado viral ──
# max_attempts: candidatos que el orchestrator intenta procesar antes de caer
#   a original. Más intentos ⇒ el fallback a original es la excepción.
VIRAL_MAX_ATTEMPTS = 10
# Duración mínima (s) de un candidato para considerarlo documental.
VIRAL_MIN_DURATION_SEC = 600
# Vistas mínimas del candidato. Se puede relajar por canal.
VIRAL_MIN_VIEWS = 500_000
# Si True, descarta candidatos cuya fecha de subida no se pudo verificar.
# Por defecto False: se conservan marcados como `date_unverified` (los filtros
# demasiado estrictos eran una de las causas del fallback masivo a original).
VIRAL_REQUIRE_VERIFIED_DATE = False

# ═══════════════════════════════════════════════════════════════════
# CROSS-PLATFORM DEFAULTS
# ═══════════════════════════════════════════════════════════════════

# Text-based cross-promotion flags (used by social caption/publisher system).
CROSS_PLATFORM = {
    "facebook": False,
    "tiktok": False,
    "twitter": False,
}

# Auto-upload full videos to monetizable platforms after YouTube publishing.
# True = upload the same video file to this platform via API.
# Requires: valid credentials in channel_social_accounts for each platform.
CROSS_PLATFORM_UPLOAD = {
    "facebook": False,   # Graph API v18+ video upload (In-Stream Ads)
    "rumble": False,     # Upload API (Rumble Player + licensing)
    "tiktok": False,     # Content Posting API (clip upload)
    "dailymotion": False,  # API v2 upload (audiencia europea)
}

# Per-platform settings for video uploads.
# ═══════════════════════════════════════════════════════════════════
# A/B TESTING DEFAULTS (sequential title/thumbnail optimization)
# ═══════════════════════════════════════════════════════════════════

ENABLE_AB_TESTING = False
AB_TEST_CTR_THRESHOLD = 3.0
AB_TEST_FIRST_CHECK_HOURS = 48
AB_TEST_SECOND_CHECK_HOURS = 48
AB_TEST_MIN_IMPRESSIONS = 100
AB_TEST_THUMBNAIL_VARIANTS = 3

CROSS_PLATFORM_SETTINGS = {
    "facebook": {
        "privacy": "public",
        "cross_reference_yt": True,         # append YT link in description
        "sync_metadata": True,              # use same title/desc/tags as YT
        "upload_delay_min": 0,              # delay after YT upload
    },
    "rumble": {
        "privacy": "public",
        "cross_reference_yt": True,
        "sync_metadata": True,
        "upload_delay_min": 5,
    },
    "tiktok": {
        "privacy": "public",
        "clip_duration_sec": 60,
        "cross_reference_yt": False,        # TikTok penalizes external links
        "upload_delay_min": 30,
    },
    "dailymotion": {
        "privacy": "public",
        "cross_reference_yt": True,
        "sync_metadata": True,
        "upload_delay_min": 5,
        "language": "es",
    },
}

# ═══════════════════════════════════════════════════════════════
# SOCIAL REDISTRIBUTION DEFAULTS (backfill progresivo del catálogo)
# ═══════════════════════════════════════════════════════════════
# Máquina A (espejo): re-subida completa de vídeos ya publicados en YouTube
#   → rumble, dailymotion, facebook (API gratuita, toleran re-subida).
# Máquina B (embudo): teaser/link card que redirige a YouTube
#   → bluesky, mastodon (API gratuita, sin revisión).
#
# El backfill NUNCA es un dump masivo: drena la cola a un ritmo configurado
# (warmup lento los primeros días para cuentas nuevas, luego régimen).
SOCIAL_REDISTRIBUTION = {
    # Plataformas espejo: sube el vídeo COMPLETO (horizontal) vía API.
    "enabled_platforms": ["rumble", "dailymotion", "facebook"],
    # Plataformas embudo: post de texto + enlace (teaser), sin vídeo completo.
    "embudo_platforms": ["bluesky", "mastodon"],
    # Subidas por día por plataforma (régimen estable, tras el warmup).
    "daily_cap": {
        "rumble": 3, "dailymotion": 3, "facebook": 2,
        "bluesky": 3, "mastodon": 3,
    },
    # Días de arranque lento tras activar una plataforma (cuenta nueva).
    "warmup_days": 7,
    "warmup_daily_cap": 1,
    # Dirección del backfill: 'oldest' (más antiguo primero) o 'newest'.
    "backlog_direction": "oldest",
    # Recogida de stats sociales automática. Mantener False: se dispara con
    # el botón "Recolectar stats" (no consume cuota de YouTube).
    "stats_auto_collect": False,
}

# ═══════════════════════════════════════════════════════════════════
# SEO OPTIMIZATION DEFAULTS
# ═══════════════════════════════════════════════════════════════════

# Enable real-time keyword research via Google Trends / YouTube autocomplete.
# When True, the MetadataGenerator queries trending keywords for each video topic
# and injects them into the LLM prompt for higher search relevance.
SEO_ENABLE_REALTIME_RESEARCH = True

# Number of trending keywords to fetch per topic.
SEO_TRENDING_KEYWORDS_COUNT = 10

# Optimized description template (timestamp-first format).
# The LLM will produce descriptions following this structure:
#   1. Chapter timestamps (YouTube indexes these as Key Moments)
#   2. Hook paragraph (~150 chars) with primary keyword
#   3. 2-3 paragraphs with secondary keywords
#   4. CTA (subscribe + related video link)
#   5. 3-5 hashtags
# Channels can override with their own DESCRIPTION_TEMPLATE.
OPTIMIZED_DESCRIPTION_STRUCTURE = {
    "timestamps_first": True,
    "hook_max_chars": 150,
    "body_paragraphs": 3,
    "max_hashtags": 5,
    "include_related_video_link": True,
    "include_sources_section": True,
}

# SEO scoring weights (used by /api/channels/{id}/seo-score).
# Score 0-10 based on:
#   title_length     (3 pts): avg title 40-65 chars = perfect
#   power_words      (2 pts): % of titles with at least 1 power word
#   description_len  (2 pts): avg description > 1500 chars
#   timestamps       (2 pts): % of videos with chapter timestamps
#   tag_count        (1 pts): avg tags per video (ideal: 7-10)
SEO_SCORE_WEIGHTS = {
    "title_length": 3,
    "power_words": 2,
    "description_length": 2,
    "timestamps": 2,
    "tag_count": 1,
}

# ── Stats collection: public-scraping fallback (zero Data API quota) ──
# When the YouTube Data API v3 quota is exhausted, the "Recolectar stats"
# button falls back to scraping public metrics (views/likes/comments/subs)
# via yt-dlp instead of failing or zeroing likes/comments. Also works for
# channels without an OAuth token (public data needs no auth).
STATS_SCRAPE_FALLBACK_ENABLED = True
# Parallel yt-dlp requests when scraping (1 request per video/short).
STATS_SCRAPE_MAX_CONCURRENCY = 8
# ── Scrape optimization (ago 2026): incremental + age window ──
# Videos/shorts scraped within this window are skipped (fresh data).
STATS_SCRAPE_MIN_INTERVAL_H = 24
# Only scrape long-form videos uploaded in the last N days (older videos'
# public stats barely move daily; their watch-time/views still arrive via
# the Analytics API on every run, which covers all videos regardless).
STATS_SCRAPE_MAX_AGE_DAYS = 45
# Shorts age window is much smaller: shorts flood daily and their stats
# freeze after the initial burst, so scraping old shorts is pure waste.
STATS_SCRAPE_SHORTS_MAX_AGE_DAYS = 7

# ═══════════════════════════════════════════════════════════════════
# COMMENT REPLY — ventanas de respuesta (por canal, override opcional)
# ═══════════════════════════════════════════════════════════════════
# La respuesta automática a comentarios (motor browser, 0 cuota) se
# programa en una ventana ALEATORIA tras la publicación del video para
# parecer humana. Ronda 1: entre MIN y MAX horas; Ronda 2: idem.
# Se leen vía get_channel_config(); si el canal no las define, se usan
# estos valores.
COMMENT_REPLY_1_DELAY_MIN_H = 8
COMMENT_REPLY_1_DELAY_MAX_H = 18
COMMENT_REPLY_2_DELAY_MIN_H = 26
COMMENT_REPLY_2_DELAY_MAX_H = 48

# Editorial recovery reviews. Disabled by default; channel profiles opt in.
# Values are consumed through config_bridge, never by slug-specific services.
EDITORIAL_RECOVERY_REVIEW = {
    "enabled": False,
    "max_attempts": 3,
    "retry_minutes": 60,
    "min_impressions": 100,
    "min_ctr_percent": 4.0,
    "min_retention_percent": 35.0,
}

# ── Render gate (anti-escenas vacías/negras/silenciosas) ──────────────
# Bloqueante: si el vídeo tiene negro o silencio por encima del umbral, no se
# sube (validation_failed). Kill-switch: RENDER_GATE_ENABLED=False por canal.
# Lo consume pipeline/render_gate.py vía VideoValidator.post_validate.
RENDER_GATE_ENABLED = True
# pix_th = umbral de luminancia (fracción 0-1) por debajo del cual un píxel
# cuenta como negro. Los templates de marca (intro/CTA/outro) usan fondos
# oscuros con luminancia media ~0.08 (YAVG≈20), que con 0.10 se clasificaban
# como "negro" entero y bloqueaban el vídeo. Con 0.03 solo se detecta negro
# real (placeholder/asset ausente, YAVG≲8) y no el branding oscuro intencional.
RENDER_GATE_BLACK_PIX_TH = 0.03
RENDER_GATE_BLACK_MIN_SEC = 2.0
RENDER_GATE_MAX_BLACK_SEC = 5.0
# Exención de ventana de marca: intro al principio y CTA+outro al final se
# montan con fondo oscuro y blackdetect los marca como negro. Se exime todo
# tramo negro que caiga dentro de los primeros/últimos RENDER_GATE_EDGE_IGNORE_SEC
# que además sea corto (≤ N s) y no domine el vídeo (≤ fracción de la duración).
# Un vídeo íntegramente negro o un tramo largo real sigue bloqueando.
RENDER_GATE_EDGE_IGNORE_SEC = 30.0
RENDER_GATE_EDGE_MAX_FRACTION = 0.15
RENDER_GATE_SILENCE_DB = -40
RENDER_GATE_SILENCE_MIN_SEC = 3.0
RENDER_GATE_MAX_SILENCE_SEC = 8.0
RENDER_GATE_TIMEOUT_SEC = 300


# ── Modelo editorial «curiosidad oscura» (Fase 3) ─────────────────────
# Estrategia: historias con tensión humana real (peligro, supervivencia,
# anomalía, colapso, muerte DOCUMENTADA, misterio sin resolver) dentro del
# nicho de cada canal. El modelo es CONFIG-DRIVEN: ningún servicio decide
# nada por slug; todo se resuelve vía config_bridge.get_channel_config(slug).
#
# Consumidores previstos:
#   - pipeline/editorial_policy.py        (clasificación, puntuación, piloto)
#   - pipeline/topic_seeding.py           (semillas; Fase 4)
#   - pipeline/metadata_generator.py      (etiqueta de promesa; Fase 5)
#   - api/services/experiment_report.py   (piloto vs control; Fase 6)
#
# Kill-switch: EDITORIAL_CURIOSITY_ENABLED=False por canal o
# system_state["editorial_curiosity_disabled"]="true" (global, runtime).
EDITORIAL_CURIOSITY_ENABLED = True
# Proporción de (canal, día) que entran al piloto. 0.0 = solo control,
# 1.0 = solo piloto. Determinista por hash de (canal, día): no hay azar en
# runtime ni asignación que cambie entre reintentos del mismo día.
EDITORIAL_CURIOSITY_PILOT_SHARE = 0.5
# Peso de la señal editorial en el ranking de temas (Fase 4). Ni la demanda
# ni el nicho se sustituyen: esto solo ORDENA candidatos ya elegibles.
EDITORIAL_CURIOSITY_WEIGHT = 0.25
# Tipos de tensión válidos para el canal (un canal puede reordenar/reducir).
EDITORIAL_TENSION_TYPES = [
    "peligro", "supervivencia", "anomalia", "colapso",
    "muerte", "misterio_sin_resolver",
]
# Peso relativo de cada tipo (0.0 = vetado para este canal).
EDITORIAL_TENSION_WEIGHTS = {
    "peligro": 1.0,
    "supervivencia": 1.0,
    "anomalia": 0.9,
    "colapso": 0.8,
    "muerte": 0.8,
    "misterio_sin_resolver": 0.7,
}
# Léxico determinista (normalizado: minúsculas y sin acentos). Se buscan
# subcadenas normalizadas sobre el texto del tema. 0 coste, 0 red.
# Un canal puede ampliar/reemplazar su léxico en config/<slug>_config.py.
EDITORIAL_TENSION_LEXICON = {
    # Se comparan RAÍCES normalizadas (minúsculas, sin acentos) como subcadena
    # del texto: "atrap" cubre atrapado/atrapó/atrapados, "sobreviv" cubre
    # sobrevivió/sobrevivieron, etc.
    "peligro": [
        "peligro", "riesgo", "trampa", "amenaza", "accidente", "desapareci",
        "perdid", "atrap", "sin salida", "punto de no retorno", "trampa mortal",
    ],
    "supervivencia": [
        "sobreviv", "rescate", "rescatad", "aislad", "naufrag", "se salvo",
        "escap", "contra todo pronostico", "ultima esperanza", "solo ante",
    ],
    "anomalia": [
        "anomalia", "raro", "extran", "inexplicable", "sin explicacion",
        "desconcierta", "sin diagnostico", "enigma", "paranormal", "imposible",
    ],
    "colapso": [
        "colapso", "derrumbe", "abandonad", "caida", "ruina", "huyeron",
        "extincion", "plaga", "ultimo dia de", "dejo de existir",
    ],
    "muerte": [
        "muerte", "murio", "murier", "muert", "falleci", "cadaver",
        "tumba", "nadie salio", "sin vida", "con vida", "no sobreviv",
        "victimas", "funeral",
    ],
    "misterio_sin_resolver": [
        "sin resolver", "misterio", "caso abierto", "nunca se supo",
        "jamas se explico", "sin respuesta", "sin rastro", "desapareci",
    ],
}
# Respaldo factual: el packaging no puede prometer más de lo que el guion
# sostiene. En la Fase 4, un tema sin evidencia suficiente NO entra al
# piloto (se conserva el comportamiento normal).
EDITORIAL_REQUIRE_FACTUAL_SUPPORT = True
# Categorías excluidas del piloto (content_safety sigue siendo el gate duro).
# Nunca se fuerza el giro «oscuro» sobre estos temas.
EDITORIAL_EXCLUDED_CATEGORIES = [
    "menores", "autolesion", "suicidio", "violencia_grafica",
    "desinformacion_sanitaria",
]
# Diversidad: nº mínimo de temas recientes que deben diferir en tipo de
# tensión antes de repetir el mismo tipo (lo aplica el ranking de la Fase 4).
EDITORIAL_RECENT_DIVERSITY_MIN = 2
# Semillas de búsqueda del giro editorial (Fase 4). Vacío por defecto: cada
# canal aporta las suyas en config/<slug>_config.py.
EDITORIAL_TENSION_SEEDS = []

# ── Ranking de temas multi-señal (Fase 4, curiosidad oscura) ───────────
# Ordena candidatos YA elegibles combinando señales separadas y auditables.
# NO sustituye gates (nicho, demanda, respaldo factual, content_safety):
# solo decide el ORDEN. Fail-open: sin datos se conserva el orden original.
# Kill-switch: TOPIC_RANKING_ENABLED=False por canal o
# system_state["topic_ranking_disabled"]="true".
TOPIC_RANKING_ENABLED = True
# Tamaño del pool de candidatos antes de ordenar (antes se ordenaban solo 5).
# Un pool mayor permite que la señal editorial elija entre más opciones.
TOPIC_RANKING_POOL_SIZE = 12
# Pesos por señal (se normalizan entre sí; el peso editorial se toma de
# EDITORIAL_CURIOSITY_WEIGHT para que el canal gobierne su intensidad).
TOPIC_RANKING_WEIGHTS = {
    "demand": 0.40,
    "niche": 0.20,
    "editorial": 0.20,
    "visual": 0.10,
    "novelty": 0.10,
    "source": 0.05,
}
# Pistas léxicas de potencial visual (lo que se puede MOSTRAR en miniatura).
TOPIC_RANKING_VISUAL_HINTS = [
    "mapa", "documento", "carta", "foto", "fotografia", "diario", "cuaderno",
    "rostro", "cara", "cuerpo", "osamenta", "cadaver", "herida", "cirugia",
    "ruina", "templo", "ciudad", "castillo", "torre", "cueva", "pozo", "mina",
    "barco", "naufragio", "avion", "tren", "coche", "expedicion", "traje",
    "hielo", "desierto", "selva", "montana", "volcan", "tormenta", "nieve",
    "instrumento", "maquina", "reliquia", "estatua", "mascara", "moneda",
    "analisis", "radiografia", "ecografia", "muestra", "virus", "bacteria",
    "sangre", "medicina", "hospital", "quirófano", "quirofano",
]
# Ventana de temas recientes para medir novedad y repetición de tensión.
TOPIC_RANKING_RECENT_WINDOW = 20
# Penalización cuando el tipo de tensión dominante ya se usó dentro de la
# ventana de diversidad editorial (EDITORIAL_RECENT_DIVERSITY_MIN).
TOPIC_RANKING_REPEAT_PENALTY = 0.20


# ── Motor multifuente de ideas (dic 2026) ─────────────────────────────
# Ver specs/motor-ideas-multifuente.md. El motor capta de fuentes externas
# independientes, normaliza, agrupa, puntúa y deja ideas READY en un banco
# persistente. El puente con el pipeline de guiones lo controla IDEA_ENGINE_MODE:
#   off    → desactivado
#   shadow → capta y puntúa, pero no toca la selección de producción
#   canary → banco añadido solo en canales con IDEA_CANARY=1
#   on     → banco añadido si hay ideas READY (no sustituye a las fuentes)
IDEA_ENGINE_MODE = "on"
IDEA_INGEST_ENABLED = True
IDEA_INGEST_INTERVAL_MINUTES = 60
IDEA_MAX_IDEAS_PER_CHANNEL_RUN = 25
IDEA_TARGET_RESERVE_DAYS = 14
IDEA_MIN_SCORE = 60.0
IDEA_EVERGREEN_SHARE = 0.65
IDEA_MAX_SOURCE_SHARE = 0.40
IDEA_CANARY = False
# Perfil de canal (vacío por defecto; cada canal sobrescribe en su config).
IDEA_THEMES = []
IDEA_EXCLUDED_THEMES = []
IDEA_SEARCH_SEEDS = []
IDEA_TARGETS = []
IDEA_LANGUAGES_SOURCE = ["es", "en"]
IDEA_LLM_DAILY_BUDGET_USD = 0.50
# Dedup semántico del pipeline (embeddings + veto cruzado) al evaluar/promover
# una idea. Evita marcar READY ideas que el pipeline rechazaría siempre
# (bucle READY → dedup → READY, dic-2026). Kill-switch: IDEA_DEDUP_ON_EVALUATE=false.
IDEA_DEDUP_ON_EVALUATE = True
# Reddit: bloqueado (sin peticiones, sin mirrors ni proxy). No activar sin acceso legítimo.
REDDIT_SOURCE_STATE = "blocked"
