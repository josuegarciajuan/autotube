"""Canal 7 — ¿Sabías Esto? (local, sin egress todavía)."""

from config._nuevos_2026 import *  # noqa: F401,F403

# ── Identidad ────────────────────────────────────────────────────
CANAL_NAME = "canal7"
CANAL_DISPLAY_NAME = "¿Sabías Esto?"
CANAL_TAGLINE = "Datos, curiosidades e historias que no conocías."
CANAL_OUTRO_TAGLINE = "Cada vídeo, un dato nuevo para contar."
YOUTUBE_HANDLE = "@SabiasEsto"
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@SabiasEsto"
CANAL_NARRATIVE_STYLE = "curiosidades documentales de asombro con ángulo mito/realidad"
CANAL_STYLE_DESCRIPTION = (
    "Documental de curiosidades rápido y visual con un ángulo propio: se parte "
    "de algo que la gente cree o usa a diario (un objeto, una palabra, una "
    "costumbre), se cuenta su origen real y se corrige el mito donde lo haya. "
    "Mezcla cosas cotidianas, historia hispana, ciencia y naturaleza, siempre "
    "con dos fuentes independientes que se citan en la descripción."
)
CHANNEL_ABOUT_SECTION = """Bienvenido a ¿Sabías Esto?

Un canal para descubrir de dónde vienen de verdad las cosas que usamos todos los días: objetos, palabras, costumbres e historias que casi nadie conoce. Cada vídeo te deja una idea nueva para contar en una cena, con las fuentes a la vista.

Aquí encontrarás:
- El origen real de cosas que usas a diario.
- Mitos que creías ciertos y lo que ocurrió de verdad.
- Curiosidades de España y Latinoamérica que nadie te cuenta.
- Explicaciones claras, sin relleno y con dos fuentes por dato.

Si te gusta aprender algo nuevo cada día, este es tu canal."""
CHANNEL_KEYWORDS = [
    "sabías esto", "datos curiosos", "curiosidades", "cosas que no sabías",
    "datos asombrosos", "historia", "ciencia", "naturaleza", "tecnología",
    "rarezas del mundo", "cultura general", "aprender cosas nuevas",
    "datos impactantes", "curiosidades del mundo", "documental corto",
    "¿sabías que", "datos históricos", "ciencia para curiosos",
]
CANAL_INITIALS = "SE"
LOGO_SIZE = 140

# ── Producción ───────────────────────────────────────────────────
# Palabras derivadas de la voz real (VOICE_RATE "+0%" → 150 ppm × 1,05 de
# colchón = 157 pal/min): 8 min ≈ 1.260, 12 min ≈ 1.890.
PROD_SCRIPT_WORDS_MIN = 1250
PROD_SCRIPT_WORDS_MAX = 1900
PROD_SCRIPT_SCENES_MIN = 10
PROD_SCRIPT_SCENES_MAX = 16
PROD_VIDEO_DURATION_MIN = 8
PROD_VIDEO_DURATION_MAX = 12
VIDEO_AVERAGE_DURATION_MIN = 10
VIDEO_DURATION_DISCREPANCY_MIN = 2

# ── Audiencia y tono ─────────────────────────────────────────────
CANAL_TONE = (
    "Cercano, rápido y asombrado. Explica como si le contaras un dato increíble "
    "a un amigo: primero el gancho, luego el contexto y al final el porqué. "
    "Sin pedantería y sin exagerar lo que no está demostrado.\n"
    "Reglas editoriales duras: cada dato va respaldado por DOS fuentes "
    "independientes citadas en la descripción; si solo hay una, el dato no se "
    "publica. Nada de absolutos sin verificar ('el único', 'el primero', "
    "'nadie'). Si un mito se desmonta, se dice con claridad y con la evidencia. "
    "Cada vídeo tiene un ángulo propio (mito corregido, origen, comparación), "
    "nunca una lista de datos sueltos."
)
TARGET_AUDIENCE = (
    "Jóvenes y adultos de 18-45 años en España y Latinoamérica, curiosos "
    "generales que consumen vídeos cortos y documentales ligeros."
)
TARGET_AUDIENCE_PSYCHOGRAPHIC = {
    "motivaciones": "Aprender algo nuevo y tener temas interesantes que contar.",
    "miedos": "Perder el tiempo con contenido repetitivo o falso.",
    "habitos": "YouTube, TikTok, Instagram; consumen en móvil y comparten datos.",
    "valores": "Curiosidad, aprendizaje continuo y conversación.",
}

# ── Títulos ──────────────────────────────────────────────────────
TITLE_FORMULAS = [
    "¿Sabías que {fact}?",
    "El dato de {topic} que casi nadie conoce",
    "El origen de {thing} que nunca te contaron",
    "Por qué {fenomeno} ocurre (y no es lo que crees)",
    "No, {mito}: lo que de verdad ocurre",
    "Lo que te enseñaron mal sobre {topic}",
    "De dónde viene {thing} de verdad",
    "El error histórico detrás de {thing}",
    "{number} cosas que usas a diario y no sabías de dónde vienen",
    "¿Por qué {question}? La respuesta te va a sorprender",
]
TITLE_MAX_CHARS = 65

# ── Voz ──────────────────────────────────────────────────────────
TTS_ENGINE = "edgetts"
VOICE_ID = "es-MX-JorgeNeural"
VOICE_RATE = "+0%"
VOICE_PITCH = "+2Hz"
# Sin intro hablada: el gancho va en la primera frase del guion.
INTRO_VOICE_TEXT = ""

# Fuentes citadas en metadatos: reales, nunca inventadas (canal de datos).
FICTIONAL_SOURCES_IN_METADATA = False

# ── Fuentes ──────────────────────────────────────────────────────
REDDIT_SUBREDDITS = [
    "todayilearned", "interestingasfuck", "Damnthatsinteresting",
    "YouShouldKnow", "AskHistorians", "science", "NatureIsFuckingLit",
    "etymology", "mildlyinteresting", "educationalgifs",
]
WIKIPEDIA_CATEGORIES = [
    "Curiosities", "Lists of unsolved problems", "History", "Science",
    "Nature", "Technology", "Culture", "World records",
    "Curiosidades", "Historia", "Ciencia", "Naturaleza",
]
SCRAPE_SOURCES = [
    {"plugin": "reddit", "priority": 1},
    {"plugin": "wikipedia", "priority": 2},
    {"plugin": "rss", "priority": 3},
    {"plugin": "google_news", "priority": 4},
    {"plugin": "atlas_obscura", "priority": 5},
]
ATLAS_OBSCURA_CATEGORIES = ["history", "science", "unique", "technology"]
# URLs comprobadas (1-dic-2026) con feedparser: devuelven entradas.
RSS_FEEDS = [
    "https://www.muyinteresante.es/feed",
    "https://www.quo.es/feed/",
    "https://naukas.com/feed/",
    "https://www.abc.es/rss/2.0/ciencia/",
    "https://e00-elmundo.uecdn.es/elmundo/rss/ciencia.xml",
    "https://www.20minutos.es/rss/ciencia/",
]
GOOGLE_NEWS_QUERIES = [
    "curiosidad científica", "dato histórico sorprendente", "descubrimiento asombroso",
    "récord mundial curioso", "curiosidad animal", "dato desconocido",
    "mito desmentido ciencia", "origen de la palabra", "descubrimiento arqueológico España",
]

# ── Estilo visual ────────────────────────────────────────────────
COLOR_PALETTE = {
    "primary": (250, 200, 40), "secondary": (20, 35, 70),
    "accent": (255, 120, 30), "text": (250, 250, 250),
    "text_shadow": (8, 10, 18), "tertiary": (40, 55, 85),
    "warning": (255, 90, 60),
}
IMAGE_STYLE_MODIFIERS = (
    "bright curiosity documentary, bold graphic facts, colorful infographics, "
    "dynamic composition, editorial photography, 16:9, high saturation, clean, "
    "sharp, no text artifacts"
)
FILM_GRAIN_OPACITY = 2
KEN_BURNS_ZOOM_MIN = 4
KEN_BURNS_ZOOM_MAX = 10
THUMBNAIL_VISUAL_STYLE = (
    "Big bold number or question mark, central object, bright yellow and blue "
    "palette, clean infographic style, white text with dark stroke, high "
    "curiosity, no clutter."
)
# Identidad visual propia de miniatura (dic 2026): eje de luz único,
# paleta y marcador de anomalía para el prompt de imagen.
THUMBNAIL_IDENTITY = {
    "light": 'sunny bright light, vivid colors, high key, strong rim light',
    "palette_phrase": 'yellow and blue palette',
    "anomaly_marker": 'bold yellow question highlight',
}

THUMBNAIL_MANUAL_STYLE = "Yellow/blue, big number, question mark, bold sans-serif, high contrast."
THUMBNAIL_BORDER_COLOR = (250, 200, 40)
THUMBNAIL_TEXT_STROKE_COLOR = (20, 35, 70)
THUMBNAIL_BORDER_WIDTH = 6
THUMBNAIL_FONT_FAMILY = "DejaVuSans-Bold"
THUMBNAIL_SHOW_4K_BADGE = False

# ── Prompts Pollo AI (banner/logo) ───────────────────────────────
AI_NEGATIVE_PROMPT = 'text, letters, words, typography, watermark, logo, signature, blurry, low quality, deformed, extra limbs, cluttered'
AI_BANNER_PROMPT = 'Bright cinematic YouTube channel banner background, 16:9, playful yellow and deep blue palette, floating lightbulb, question mark made of light, small everyday objects orbiting, clean infographic style, energetic, high saturation, center safe area for title, no text, no letters, no watermark.'
AI_AVATAR_PROMPT = 'Minimalist emblem for a curiosity channel, stylized glowing lightbulb forming a subtle question mark, yellow and deep blue palette, dark blue background, bold geometric, centered, no text, no letters, no watermark, vector-like logo.'
AI_LOGO_STYLE = 'yellow/deep blue, lightbulb, question mark, infographic, bright, bold geometric'

# ── Intro / CTA / outro ──────────────────────────────────────────
INTRO_FONT_SIZE = 66
INTRO_BG_COLOR = (20, 35, 70)
OUTRO_FONT_SIZE = 56
OUTRO_BG_COLOR = (20, 35, 70)
OUTRO_TEXT = "Suscríbete"
CTA_TEXT = (
    "Si hoy has aprendido algo nuevo, suscríbete y activa la campana.\n"
    "¿Conocías este dato? Cuéntanoslo en comentarios."
)
CTA_VOICE_TEXT = "Si has aprendido algo nuevo, suscríbete. Y cuéntanos qué dato te ha sorprendido más."
OUTRO_VOICE_TEXT = "Gracias por aprender con nosotros. Hasta el próximo dato."

# ── YouTube / SEO ────────────────────────────────────────────────
YT_CATEGORY_ID = "24"  # Entertainment
PUBLISH_MODE = "scheduled"
# Franjas (hora Madrid). Long 18-20 cubre tarde ES y mediodía de México;
# shorts a media tarde y a última hora. Se validan con Analytics a las 4 semanas.
UPLOAD_WINDOWS = [
    {"start": 18, "end": 20},
    {"start": 13, "end": 14},
    {"start": 20, "end": 21},
]
YT_DEFAULT_TAGS = [
    "sabías esto", "datos curiosos", "curiosidades", "datos asombrosos",
    "historia", "ciencia", "naturaleza", "cultura general", "documental",
    "aprender", "español", "datos impactantes",
]
SEO_PRIMARY_KEYWORD = "curiosidades del mundo"
SEO_SECONDARY_KEYWORDS = [
    "cosas que no sabías", "datos curiosos", "mitos que creías ciertos",
    "origen de las cosas", "curiosidades de España", "por qué ocurre",
    "sabías esto", "historia sorprendente",
]
SEO_HASHTAGS = [
    "#SabíasEsto", "#Curiosidades", "#CosasQueNoSabías", "#MitoOVerdad",
    "#Historia", "#Ciencia",
]
SHORTS_PER_DAY = 1
SHORTS_HASHTAGS = [
    "#shorts", "#SabíasEsto", "#CosasQueNoSabías", "#DatosCuriosos",
]

DESCRIPTION_TEMPLATE = """💡 {titulo}
———

{descripcion_seo}

📌 EN ESTE VÍDEO
- El dato que casi nadie conoce
- De dónde viene y por qué importa
- La explicación sin relleno
- Una curiosidad extra para contar

———

🎙️ ¿Sabías Esto? — datos, curiosidades e historias que no conocías.

📚 Fuentes: cada dato se respalda con un mínimo de dos fuentes independientes citadas en este texto.
⚠️ Si detectas un error, escríbenos: corregimos con transparencia.

🔔 Suscríbete para aprender algo nuevo cada día.
💬 ¿Ya lo sabías? Déjanos tu comentario.

#SabíasEsto #Curiosidades #CosasQueNoSabías #MitoOVerdad"""

# ── Monetización ─────────────────────────────────────────────────
# Objetivo prudente para audiencia mixta ES/LatAm (RPM real muy por debajo del
# CPM teórico). Se sube solo si el histórico del canal lo respalda.
MONETIZATION_TARGET_CPM = 3.0
MONETIZATION_VERTICALS = [
    "educación", "tecnología", "consumo", "viajes", "cultura",
]

# ── Playlists ────────────────────────────────────────────────────
PLAYLISTS = [
    {"slug": "datos-que-no-sabias", "name": "Datos que no sabías",
     "description": "Curiosidades sorprendentes explicadas en minutos.",
     "type": "main"},
    {"slug": "historia-en-minutos", "name": "Historia en minutos",
     "description": "Historias y hechos históricos que parecen increíbles.",
     "type": "thematic"},
    {"slug": "ciencia-para-curiosos", "name": "Ciencia para curiosos",
     "description": "Fenómenos científicos explicados de forma sencilla.",
     "type": "thematic"},
    {"slug": "rarezas-del-mundo", "name": "Rarezas del mundo",
     "description": "Lugares, animales y objetos que no parecen reales.",
     "type": "thematic"},
    {"slug": "mitos-y-verdades", "name": "Mitos y verdades",
     "description": "Lo que creíamos cierto y lo que ocurrió de verdad.",
     "type": "thematic"},
    {"slug": "cosas-cotidianas", "name": "Cosas cotidianas",
     "description": "El origen de los objetos y costumbres de cada día.",
     "type": "thematic"},
    {"slug": "sabias-que-shorts", "name": "¿Sabías que? — Shorts",
     "description": "Datos rápidos para llevar en el bolsillo.",
     "type": "onboarding"},
]

CONTENT_PILLARS = [
    {"name": "Cosas cotidianas y su origen", "ratio": 40,
     "desc": "Un objeto, palabra o costumbre de cada día y de dónde viene de verdad."},
    {"name": "Mito vs realidad", "ratio": 30,
     "desc": "Una creencia extendida, la evidencia y lo que ocurrió en realidad."},
    {"name": "Curiosidades hispanas", "ratio": 20,
     "desc": "Historia, palabras y gastronomía de España y Latinoamérica."},
    {"name": "Ciencia cotidiana", "ratio": 10,
     "desc": "Por qué ocurre algo que vemos todos los días."},
]
NICHE_KEYWORDS_ENG = [
    "things you didn't know about everyday objects",
    "origin of everyday things",
    "history facts that sound fake",
    "common myths debunked",
    "misconceptions explained",
    "why is it like that explained",
    "weird origins of traditions",
    "etymology of words explained",
    "history's biggest misconceptions",
    "facts about countries you didn't know",
    "inventions that were made by accident",
    "science of everyday things",
    "unexpected history of",
    "forgotten history facts",
]
# Umbrales del modo viral ajustados al nicho (defaults 500k/29 días/600 s
# apenas dejan pasar vídeos de divulgación y fuerzan fallback a original).
VIRAL_MIN_VIEWS = 300000
VIRAL_MAX_AGE_DAYS = 60
VIRAL_MIN_DURATION_SEC = 420
VIRAL_PLAYLIST_KEYWORDS = [
    "fun facts", "did you know", "curiosities", "history", "science",
]
