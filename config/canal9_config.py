"""Canal 9 — Un Minuto de Locura (local, sin egress todavía)."""

from config._nuevos_2026 import *  # noqa: F401,F403

# ── Identidad ────────────────────────────────────────────────────
CANAL_NAME = "canal9"
CANAL_DISPLAY_NAME = "Un Minuto de Locura"
CANAL_TAGLINE = "Historias intensas en menos de un minuto."
CANAL_OUTRO_TAGLINE = "Un minuto. Un giro. Ninguna salida fácil."
YOUTUBE_HANDLE = "@UnMinutoDeLocura"
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@UnMinutoDeLocura"
CANAL_NARRATIVE_STYLE = "relato breve de suspense con giro final"
CANAL_STYLE_DESCRIPTION = (
    "Relatos breves de suspense y terror con giro final, en menos de un minuto: "
    "una situación límite, una decisión imposible y un desenlace que reencuadra "
    "todo. Para long-form, compilaciones con hilo narrativo (temporada, ranking o "
    "casos conectados), nunca un corta-pega de shorts ya publicados.\n"
    "Alcance editorial (regla dura, dic 2026): los relatos son ficción ORIGINAL y "
    "se presentan como ficción. Nada de 'historia real' sin fuente verificable, "
    "nada de menores en peligro, nada de violencia gráfica ni de autolesión. Los "
    "casos reales, si se usan, van anonimizados, verificados y sin morbo, y son "
    "siempre una minoría del calendario."
)
CHANNEL_ABOUT_SECTION = """Bienvenido a Un Minuto de Locura.

Historias intensas, giros inesperados y decisiones imposibles en menos de un minuto. Relatos originales de suspense y terror breve, contados con ritmo y sin relleno.

Aquí encontrarás:
- Relatos con final inesperado.
- Decisiones imposibles y sus consecuencias.
- Terror breve y suspense en formato corto.
- Compilaciones con hilo narrativo para ver del tirón.

Si te gusta que una historia te atrape en sesenta segundos, este es tu canal."""
CHANNEL_KEYWORDS = [
    "un minuto de locura", "historias con giro", "historias cortas",
    "relatos impactantes", "giros argumentales", "final inesperado",
    "shorts", "suspense", "historias de terror cortas", "decisiones imposibles",
    "microrrelatos", "relatos cortos", "qué harías tú", "suspense en un minuto",
    "cuentos cortos de terror",
]
CANAL_INITIALS = "ML"
LOGO_SIZE = 140

# ── Producción ───────────────────────────────────────────────────
# Compilaciones long-form. Palabras derivadas de la voz real (VOICE_RATE "+8%"
# → 138 ppm × 1,05 = 145 pal/min): 8 min ≈ 1.160, 13 min ≈ 1.884.
PROD_SCRIPT_WORDS_MIN = 1150
PROD_SCRIPT_WORDS_MAX = 1900
PROD_SCRIPT_SCENES_MIN = 10
PROD_SCRIPT_SCENES_MAX = 16
PROD_VIDEO_DURATION_MIN = 8
PROD_VIDEO_DURATION_MAX = 13
VIDEO_AVERAGE_DURATION_MIN = 10
VIDEO_DURATION_DISCREPANCY_MIN = 2.5

# ── Audiencia y tono ─────────────────────────────────────────────
CANAL_TONE = (
    "Dramático, directo y adictivo. Cada frase empuja hacia el siguiente segundo. "
    "Se cuida la dignidad de las personas reales: si el relato se basa en un caso, "
    "se anonimiza y se evita el morbo. Los relatos son ficción original.\n"
    "Reglas editoriales: cada vídeo tiene premisa y giro DISTINTOS al anterior; "
    "no se copia texto de ninguna fuente externa (los relatos de Reddit solo "
    "sirven como premisa, nunca como guion); se varía género, estructura y ritmo "
    "para que el canal no parezca una plantilla; el título nunca promete algo que "
    "la historia no cumple."
)
TARGET_AUDIENCE = (
    "Jóvenes de 16-35 años en España y Latinoamérica, consumidores de shorts, "
    "microdramas, suspense y relatos rápidos."
)
TARGET_AUDIENCE_PSYCHOGRAPHIC = {
    "motivaciones": "Sentir una emoción intensa en poco tiempo y compartir el giro.",
    "miedos": "Aburrirse; que la historia sea predecible o falsa.",
    "habitos": "TikTok, Shorts, Reels; consumen en ráfagas y reenvían.",
    "valores": "Intensidad, justicia narrativa y sorpresa.",
}

# ── Títulos ──────────────────────────────────────────────────────
TITLE_FORMULAS = [
    "Entró a {place}. Lo que encontró cambió todo.",
    "Tenía {time} para decidir. Eligió mal.",
    "Nadie creyó a {person}. Hasta que {event}.",
    "El último mensaje de {person} antes de desaparecer",
    "Un minuto para {action}. {twist}.",
    "Le ofrecieron {thing}. Lo que pasó después no tiene nombre.",
    "La puerta estaba abierta. Ese fue el error.",
    "{person} dijo que estaba solo. No lo estaba.",
    "El giro que nadie vio venir en {case}",
    "Todo terminó en {number} segundos.",
    "¿Qué habrías hecho tú en {case}?",
    "{case} — Parte {number}: lo que nadie esperaba",
]
TITLE_MAX_CHARS = 65

# ── Voz ──────────────────────────────────────────────────────────
TTS_ENGINE = "edgetts"
VOICE_ID = "es-MX-DaliaNeural"
VOICE_RATE = "+8%"
VOICE_PITCH = "+2Hz"
# Sin intro hablada: la primera frase ya es el conflicto.
INTRO_VOICE_TEXT = ""

# ── Fuentes ──────────────────────────────────────────────────────
# Solo como PREMISA (nunca texto): los subs de relatos personales
# (nosleep, TrueOffMyChest, AmITheAsshole, tifu) se quitan para no copiar
# historias ajenas ni basar el canal en contenido reutilizado.
REDDIT_SUBREDDITS = [
    "WritingPrompts", "ShortScaryStories", "TwoSentenceHorror",
]
WIKIPEDIA_CATEGORIES = [
    "Urban legends", "Paradojas", "Experimentos psicológicos",
    "Dilemas éticos", "Leyendas urbanas", "Paradojas lógicas",
]
SCRAPE_SOURCES = [
    {"plugin": "reddit", "priority": 1},
    {"plugin": "wikipedia", "priority": 2},
    {"plugin": "google_news", "priority": 3},
]
ATLAS_OBSCURA_CATEGORIES = ["unique"]
RSS_FEEDS = []
GOOGLE_NEWS_QUERIES = [
    "historia real increíble", "suceso extraño", "rescate increíble",
    "decisión difícil historia real", "misterio cotidiano",
]

# ── Estilo visual ────────────────────────────────────────────────
COLOR_PALETTE = {
    "primary": (255, 70, 40), "secondary": (25, 10, 40),
    "accent": (255, 210, 0), "text": (250, 245, 240),
    "text_shadow": (0, 0, 0), "tertiary": (45, 20, 60),
    "warning": (255, 120, 40),
}
IMAGE_STYLE_MODIFIERS = (
    "dramatic vertical microdrama, cinematic close-ups, high contrast, red and "
    "yellow accents, intense lighting, shallow depth of field, 9:16, realistic "
    "emotion, no text artifacts"
)
FILM_GRAIN_OPACITY = 6
KEN_BURNS_ZOOM_MIN = 5
KEN_BURNS_ZOOM_MAX = 12
THUMBNAIL_VISUAL_STYLE = (
    "Vertical dramatic close-up, red and yellow palette, bold white text with "
    "black stroke, one clear emotion, high contrast, sense of urgency."
)
# Identidad visual propia de miniatura (dic 2026): eje de luz único,
# paleta y marcador de anomalía para el prompt de imagen.
THUMBNAIL_IDENTITY = {
    "light": 'high energy bright light, vivid colors, high key, strong rim light',
    "palette_phrase": 'red and yellow palette',
    "anomaly_marker": 'bold yellow arrow marker',
}

THUMBNAIL_MANUAL_STYLE = "Vertical close-up, red/yellow, bold text, urgency, one face or object."
THUMBNAIL_BORDER_COLOR = (255, 70, 40)
THUMBNAIL_TEXT_STROKE_COLOR = (0, 0, 0)
THUMBNAIL_BORDER_WIDTH = 6
THUMBNAIL_FONT_FAMILY = "DejaVuSans-Bold"
THUMBNAIL_SHOW_4K_BADGE = False

# ── Prompts Pollo AI (banner/logo) ───────────────────────────────
AI_NEGATIVE_PROMPT = 'text, letters, words, typography, watermark, logo, signature, blurry, low quality, deformed, extra limbs, cluttered'
AI_BANNER_PROMPT = 'Dramatic cinematic YouTube channel banner background, 16:9, intense red and yellow palette, close-up of a clock and a lightning bolt, high contrast, sense of urgency, cinematic depth, center safe area for title, no text, no letters, no watermark.'
AI_AVATAR_PROMPT = 'Minimalist emblem for a microdrama channel, stylized broken clock combined with a lightning bolt, red and yellow on dark purple, bold geometric, centered, no text, no letters, no watermark, vector-like logo.'
AI_LOGO_STYLE = 'red/yellow, broken clock, lightning, urgency, dramatic, bold geometric'

# ── Intro / CTA / outro ──────────────────────────────────────────
INTRO_FONT_SIZE = 68
INTRO_BG_COLOR = (25, 10, 40)
OUTRO_FONT_SIZE = 58
OUTRO_BG_COLOR = (25, 10, 40)
OUTRO_TEXT = "Suscríbete"
CTA_TEXT = (
    "Si este giro te ha dejado helado, suscríbete para el siguiente.\n"
    "¿Qué habrías hecho tú? Te leemos en comentarios."
)
CTA_VOICE_TEXT = "Si este giro te ha dejado helado, suscríbete. Y cuéntanos qué habrías hecho tú."
OUTRO_VOICE_TEXT = "Gracias por un minuto de locura. Hasta la próxima historia."

# ── YouTube / SEO ────────────────────────────────────────────────
YT_CATEGORY_ID = "24"  # Entertainment
PUBLISH_MODE = "scheduled"
# Franjas de shorts (hora Madrid): comida, prime time y última hora.
UPLOAD_WINDOWS = [
    {"start": 13, "end": 14},
    {"start": 20, "end": 21},
    {"start": 22, "end": 23},
]
YT_DEFAULT_TAGS = [
    "un minuto de locura", "historias con giro", "historias cortas",
    "relatos cortos", "suspense", "giros argumentales", "final inesperado",
    "shorts", "terror breve", "decisiones imposibles", "español",
]
SEO_PRIMARY_KEYWORD = "historias con giro"
SEO_SECONDARY_KEYWORDS = [
    "historias de terror cortas", "final inesperado", "microrrelatos",
    "qué harías tú", "suspense en un minuto", "historias cortas con final inesperado",
    "microdramas",
]
SEO_HASHTAGS = ["#UnMinutoDeLocura", "#Historias", "#GiroInesperado"]
SHORTS_PER_DAY = 1
SHORTS_HASHTAGS = ["#shorts", "#UnMinutoDeLocura", "#Historias"]

DESCRIPTION_TEMPLATE = """⏱️ {titulo}
———

{descripcion_seo}

📌 EN ESTE VÍDEO
- La situación límite
- La decisión imposible
- El giro que lo cambia todo
- Lo que queda después

———

🎙️ Un Minuto de Locura — historias intensas en menos de un minuto.

📚 Relatos originales de ficción. Los casos reales, cuando los hay, se verifican, se anonimizan y se contextualizan.
⚠️ Contenido de ficción/suspense. No se explotan tragedias reales sin respeto.

🔔 Suscríbete para el siguiente giro.
💬 ¿Qué habrías hecho tú? Déjalo en comentarios.

#UnMinutoDeLocura #Historias #GiroInesperado"""

# ── Monetización ─────────────────────────────────────────────────
# El RPM de shorts es de céntimos (≈0,03 USD en España) y este objetivo solo
# aplica al long-form. El dinero y las horas YPP llegan por las compilaciones.
MONETIZATION_TARGET_CPM = 3.0
MONETIZATION_VERTICALS = [
    "entretenimiento", "streaming", "videojuegos", "apps", "consumo joven",
]

# ── Playlists ────────────────────────────────────────────────────
PLAYLISTS = [
    {"slug": "microdramas", "name": "Microdramas",
     "description": "Historias intensas con giro en menos de un minuto.",
     "type": "main"},
    {"slug": "finales-inesperados", "name": "Finales inesperados",
     "description": "Relatos que terminan donde no esperabas.",
     "type": "thematic"},
    {"slug": "historias-reales", "name": "Historias reales",
     "description": "Casos reales contados con respeto y contexto.",
     "type": "thematic"},
    {"slug": "terror-en-un-minuto", "name": "Terror en un minuto",
     "description": "Suspense y terror breve.",
     "type": "thematic"},
    {"slug": "decisiones-imposibles", "name": "Decisiones imposibles",
     "description": "Elegir mal nunca fue tan fácil.",
     "type": "onboarding"},
    {"slug": "temporadas", "name": "Temporadas",
     "description": "Relatos serializados: sigue la historia desde el principio.",
     "type": "thematic"},
]

CONTENT_PILLARS = [
    {"name": "Relato original con giro", "ratio": 70,
     "desc": "Ficción breve con situación límite y giro final, siempre original."},
    {"name": "Historia real verificada", "ratio": 15,
     "desc": "Un caso real, con fuente, anonimizado y contextualizado."},
    {"name": "Final alternativo", "ratio": 15,
     "desc": "La misma historia con otro desenlace."},
]
NICHE_KEYWORDS_ENG = [
    "plot twist short story",
    "short story with a twist ending",
    "60 second horror story",
    "two sentence horror",
    "micro drama vertical series",
    "cliffhanger short drama",
    "moral dilemma story",
    "what would you do dilemma",
    "scary stories under one minute",
    "unexpected ending short film",
    "one minute short film",
    "revenge story short",
    "true story twist",
    "animated horror stories",
]
# El modo viral (scrapers/youtube_viral.py) descubre vídeos LONG-FORM con un
# mínimo de duración; ningún short del feed pasaría el filtro y lo que
# llegaría no serviría para este formato. Se desactiva: los temas salen de
# Reddit (premisa), Wikipedia y noticias verificadas.
VIRAL_ENABLED = False
VIRAL_PLAYLIST_KEYWORDS = [
    "plot twist", "short story", "suspense", "unexpected ending",
]
