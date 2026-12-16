"""Canal 8 — Internet Oculto (local, sin egress todavía)."""

from config._nuevos_2026 import *  # noqa: F401,F403

# ── Identidad ────────────────────────────────────────────────────
CANAL_NAME = "canal8"
CANAL_DISPLAY_NAME = "Internet Oculto"
CANAL_TAGLINE = "Misterios, Backrooms y rincones de internet que no deberían existir."
CANAL_OUTRO_TAGLINE = "La red es más profunda de lo que parece."
YOUTUBE_HANDLE = "@InternetOculto"
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@InternetOculto"
CANAL_NARRATIVE_STYLE = "documental de misterio digital"
CANAL_STYLE_DESCRIPTION = (
    "Documental de misterio digital: casos reales de internet, lost media, "
    "Backrooms, ARGs, webs abandonadas y leyendas de foros. Contexto, fechas "
    "y fuentes; se separa lo documentado de lo especulativo.\n"
    "Alcance editorial (regla dura, dic 2026): SÍ lost media encontrada, ARGs, "
    "Backrooms y espacios liminales, webs abandonadas, misterios resueltos e "
    "historia de memes y foros. NO muertes reales ni sucesos con víctimas "
    "(nada de casos tipo Elisa Lam), NO autolesión ni retos peligrosos "
    "(Blue Whale, Momo), NO menores identificables, NO doxxing y NO "
    "creepypasta presentada como hechos reales: la ficción se etiqueta como "
    "ficción en título y descripción."
)
CHANNEL_ABOUT_SECTION = """Bienvenido a Internet Oculto.

Exploramos los misterios que nacen en la red: Backrooms, lost media, ARGs, webs abandonadas, leyendas de foros y fenómenos digitales que nadie ha explicado del todo.

Cada vídeo documenta lo que se sabe, lo que se dice y lo que sigue sin respuesta. Con fechas, capturas y fuentes, sin morbo fácil.

Aquí encontrarás:
- Casos de internet sin resolver.
- Lost media y archivos recuperados.
- Backrooms, espacios liminales y estética analógica.
- ARGs, webs raras y leyendas de foros.

Si alguna vez te has preguntado qué hay detrás de la red que usas, este es tu canal."""
CHANNEL_KEYWORDS = [
    "internet oculto", "backrooms", "lost media", "misterios de internet",
    "arg", "webs abandonadas", "leyendas urbanas",
    "foros misteriosos", "internet misterioso", "iceberg de internet",
    "analog horror", "liminal spaces", "lost media explicado",
    "archivos perdidos", "misterio digital", "documental de internet",
]
CANAL_INITIALS = "IO"
LOGO_SIZE = 140

# ── Producción ───────────────────────────────────────────────────
# Palabras derivadas de la voz real (VOICE_RATE "-6%" → 159 ppm × 1,05 =
# 167 pal/min): 12 min ≈ 2.004, 20 min ≈ 3.339. El rango anterior (9-15 min con
# 2.000-3.400 palabras) era incoherente: esas palabras son 14-23 min de audio.
PROD_SCRIPT_WORDS_MIN = 2000
PROD_SCRIPT_WORDS_MAX = 3350
PROD_SCRIPT_SCENES_MIN = 14
PROD_SCRIPT_SCENES_MAX = 24
PROD_VIDEO_DURATION_MIN = 12
PROD_VIDEO_DURATION_MAX = 20
VIDEO_AVERAGE_DURATION_MIN = 16
VIDEO_DURATION_DISCREPANCY_MIN = 4

# ── Audiencia y tono ─────────────────────────────────────────────
CANAL_TONE = (
    "Intrigante, cinematográfico y preciso. El misterio se construye con datos, "
    "no con gritos. Se distingue claramente entre hechos documentados, teorías "
    "y especulación, con la fórmula 'se sabe / se dice / sin respuesta'. Nada de "
    "contenido ilegal, gore o acoso.\n"
    "Reglas editoriales: cada vídeo muestra al menos tres fuentes; siempre hay "
    "un ángulo propio y un cierre que aporta (nunca un resumen de otro vídeo); "
    "se alternan formatos (caso, iceberg, lost media) para no parecer plantilla; "
    "las recreaciones con imagen IA se rotulan como recreación."
)
TARGET_AUDIENCE = (
    "Jóvenes y adultos de 16-35 años en España y Latinoamérica, consumidores de "
    "misterio, creepypasta, ARGs y cultura de internet."
)
TARGET_AUDIENCE_PSYCHOGRAPHIC = {
    "motivaciones": "Explorar lo desconocido y sentir que descubren algo oculto.",
    "miedos": "Que el contenido sea falso, sensacionalista o repetido.",
    "habitos": "YouTube, TikTok, foros, wikis y comunidades de misterio.",
    "valores": "Curiosidad, escepticismo y respeto por las fuentes.",
}

# ── Títulos ──────────────────────────────────────────────────────
TITLE_FORMULAS = [
    "El misterio de {case} que internet no pudo resolver",
    "El rabbit hole más oscuro de {topic}",
    "La lost media más buscada de internet",
    "La lost media de {thing} que apareció {years} años después",
    "{number} webs que no deberían existir",
    "El ARG que se volvió real: {case}",
    "Nadie sabe quién creó {case}",
    "La historia oculta detrás de {case}",
    "{case}: lo que se sabe y lo que no",
    "El iceberg de {topic}: lo que hay debajo",
]
TITLE_MAX_CHARS = 60

# ── Voz ──────────────────────────────────────────────────────────
TTS_ENGINE = "edgetts"
VOICE_ID = "es-ES-ElviraNeural"
VOICE_RATE = "-6%"
VOICE_PITCH = "-2Hz"
# Sin intro hablada: el gancho va en la primera frase del guion.
INTRO_VOICE_TEXT = ""

# ── Fuentes ──────────────────────────────────────────────────────
REDDIT_SUBREDDITS = [
    "InternetMysteries", "Backrooms", "UnresolvedMysteries", "lostmedia",
    "ARG", "LiminalSpace", "AnalogHorror", "ObscureMedia",
]
WIKIPEDIA_CATEGORIES = [
    "Backrooms", "Lost media", "Alternate reality games", "Creepypasta",
    "Internet memes", "Urban legends", "Liminal spaces",
    "Internet mysteries", "Misterios de internet",
]
SCRAPE_SOURCES = [
    {"plugin": "reddit", "priority": 1},
    {"plugin": "wikipedia", "priority": 2},
    {"plugin": "rss", "priority": 3},
    {"plugin": "google_news", "priority": 4},
    {"plugin": "atlas_obscura", "priority": 5},
]
ATLAS_OBSCURA_CATEGORIES = ["unique", "technology", "history"]
# URLs comprobadas (1-dic-2026) con feedparser: devuelven entradas.
RSS_FEEDS = [
    "https://knowyourmeme.com/newsfeed.rss",
    "https://blog.archive.org/feed/",
]
GOOGLE_NEWS_QUERIES = [
    "backrooms misterio", "lost media encontrado", "misterio internet",
    "arg viral explicado", "web abandonada misteriosa",
    "juego de realidad alternativa", "webs abandonadas", "archive.org vídeo recuperado",
]

# ── Estilo visual ────────────────────────────────────────────────
COLOR_PALETTE = {
    "primary": (0, 220, 180), "secondary": (8, 10, 18),
    "accent": (200, 40, 160), "text": (230, 240, 245),
    "text_shadow": (0, 0, 0), "tertiary": (20, 28, 38),
    "warning": (255, 200, 60),
}
IMAGE_STYLE_MODIFIERS = (
    "liminal space photography, glitch aesthetic, CRT scanlines, dark web "
    "mystery, neon green and magenta accents, cinematic, eerie, 16:9, "
    "high contrast, atmospheric, no text artifacts"
)
FILM_GRAIN_OPACITY = 10
KEN_BURNS_ZOOM_MIN = 3
KEN_BURNS_ZOOM_MAX = 9
THUMBNAIL_VISUAL_STYLE = (
    "Dark liminal corridor or glitch screen, neon green/magenta accents, "
    "central eerie object, bold white text, VHS/CRT texture, high contrast, "
    "mystery and depth."
)
# Identidad visual propia de miniatura (dic 2026): eje de luz único,
# paleta y marcador de anomalía para el prompt de imagen.
THUMBNAIL_IDENTITY = {
    "light": 'neon bright glow, vivid colors, high key, strong rim light',
    "palette_phrase": 'neon green and magenta palette',
    "anomaly_marker": 'neon green glitch frame around the detail',
}

THUMBNAIL_MANUAL_STYLE = "Liminal/glitch, neon green/magenta, bold text, VHS texture."
THUMBNAIL_BORDER_COLOR = (0, 220, 180)
THUMBNAIL_TEXT_STROKE_COLOR = (0, 0, 0)
THUMBNAIL_BORDER_WIDTH = 6
THUMBNAIL_FONT_FAMILY = "DejaVuSans-Bold"
THUMBNAIL_SHOW_4K_BADGE = False

# ── Prompts Pollo AI (banner/logo) ───────────────────────────────
AI_NEGATIVE_PROMPT = 'text, letters, words, typography, watermark, logo, signature, blurry, low quality, deformed, extra limbs, cluttered'
AI_BANNER_PROMPT = 'Dark cinematic YouTube channel banner background, 16:9, liminal empty corridor at night, CRT scanlines and subtle glitch, neon green and magenta accents, mysterious atmosphere, fog, depth, center safe area for title, no text, no letters, no watermark.'
AI_AVATAR_PROMPT = 'Minimalist emblem for an internet mystery channel, stylized glitchy keyhole and eye/portal, neon green and magenta on near-black, CRT texture, bold geometric, centered, no text, no letters, no watermark, vector-like logo.'
AI_LOGO_STYLE = 'liminal corridor, glitch, CRT, neon green/magenta, dark, mysterious'

# ── Intro / CTA / outro ──────────────────────────────────────────
INTRO_FONT_SIZE = 62
INTRO_BG_COLOR = (8, 10, 18)
OUTRO_FONT_SIZE = 54
OUTRO_BG_COLOR = (8, 10, 18)
OUTRO_TEXT = "Suscríbete"
CTA_TEXT = (
    "Si este misterio te ha atrapado, suscríbete para el siguiente.\n"
    "¿Conoces otro rincón oculto de internet? Cuéntanoslo en comentarios."
)
CTA_VOICE_TEXT = "Si te ha atrapado este misterio, suscríbete. Y cuéntanos qué otro rincón de internet deberíamos investigar."
OUTRO_VOICE_TEXT = "Gracias por explorar con nosotros. La red es más profunda de lo que parece."

# ── YouTube / SEO ────────────────────────────────────────────────
YT_CATEGORY_ID = "24"  # Entertainment
PUBLISH_MODE = "scheduled"
# Franjas (hora Madrid). Long en prime time de finde/entre semana; shorts
# repartidos en tres franjas. Se validan con Analytics a las 4-6 semanas.
UPLOAD_WINDOWS = [
    {"start": 21, "end": 22},
    {"start": 14, "end": 15},
    {"start": 19, "end": 20},
]
YT_DEFAULT_TAGS = [
    "internet oculto", "backrooms", "lost media", "misterios de internet",
    "arg", "creepypasta", "leyendas urbanas", "analog horror",
    "liminal spaces", "iceberg de internet", "documental", "español",
]
SEO_PRIMARY_KEYWORD = "misterios de internet"
SEO_SECONDARY_KEYWORDS = [
    "lost media explicado", "iceberg de internet", "arg explicado",
    "casos sin resolver de internet", "analog horror explicado",
    "webs abandonadas", "backrooms explicado",
]
# 2-3 hashtags por vídeo: los temáticos solo cuando el vídeo va de eso.
SEO_HASHTAGS = ["#InternetOculto", "#LostMedia", "#MisteriosDeInternet"]
SHORTS_PER_DAY = 1
SHORTS_HASHTAGS = ["#shorts", "#InternetOculto", "#Misterio"]

DESCRIPTION_TEMPLATE = """🌐 {titulo}
———

{descripcion_seo}

📌 EN ESTE VÍDEO
- Qué se sabe del caso
- Cómo nació y dónde apareció
- Las teorías y las pruebas
- Lo que sigue sin explicación

———

🎙️ Internet Oculto — misterios, Backrooms y rincones de la red que no deberían existir.

📚 Fuentes: archivos, capturas, hilos originales, wikis y medios especializados.
⚠️ Distinguimos hechos documentados de especulación. No publicamos contenido ilegal ni acoso.

🔔 Suscríbete para el siguiente misterio.
💬 ¿Conoces otro caso? Déjalo en comentarios.

#InternetOculto #Backrooms #LostMedia #Misterio"""

# ── Monetización ─────────────────────────────────────────────────
# Entretenimiento/misterio con audiencia ES+LatAm: el RPM real está muy lejos
# del CPM teórico y el contenido perturbador limita anunciantes.
MONETIZATION_TARGET_CPM = 2.0
MONETIZATION_VERTICALS = [
    "entretenimiento", "tecnología", "videojuegos", "cultura digital", "educación",
]

# ── Playlists ────────────────────────────────────────────────────
PLAYLISTS = [
    {"slug": "backrooms-liminal", "name": "Backrooms y liminal",
     "description": "Backrooms, espacios liminales y estética analógica.",
     "type": "main"},
    {"slug": "lost-media", "name": "Lost media",
     "description": "Archivos, vídeos y webs que se creían perdidos.",
     "type": "thematic"},
    {"slug": "iceberg-de-internet", "name": "Iceberg de internet",
     "description": "Series por niveles: lo que hay debajo de cada tema.",
     "type": "thematic"},
    {"slug": "archivo-oculto", "name": "Archivo Oculto",
     "description": "Casos recuperados de los archivos de la red.",
     "type": "thematic"},
    {"slug": "args-webs-raras", "name": "ARGs y webs raras",
     "description": "Juegos de realidad alternativa y webs que no deberían existir.",
     "type": "thematic"},
    {"slug": "leyendas-de-foros", "name": "Leyendas de foros",
     "description": "Historias que nacieron en foros y nunca se olvidaron.",
     "type": "thematic"},
    {"slug": "internet-sin-explicar", "name": "Internet sin explicar",
     "description": "Casos que siguen abiertos.",
     "type": "onboarding"},
]

CONTENT_PILLARS = [
    {"name": "Caso de internet", "ratio": 45,
     "desc": "Un misterio digital con contexto, fechas y fuentes."},
    {"name": "Lost media", "ratio": 25,
     "desc": "Archivos perdidos, recuperados o nunca encontrados."},
    {"name": "Leyendas y ARGs", "ratio": 15,
     "desc": "Historias de foros, juegos de realidad alternativa y webs raras."},
    {"name": "Iceberg (serie)", "ratio": 15,
     "desc": "Formato serializado por niveles que engancha a la siguiente parte."},
]
NICHE_KEYWORDS_ENG = [
    "internet's deepest rabbit hole",
    "darkest lost media",
    "unsolved internet mysteries documentary",
    "internet mysteries still unsolved",
    "lost media found after years",
    "alternate reality game explained",
    "abandoned websites mystery",
    "analog horror explained origin",
    "backrooms origin explained",
    "disturbing things from around the internet",
    "internet iceberg explained",
    "mysterious youtube channels unsolved",
    "creepypasta true story origin",
    "lost media mystery solved",
]
# Umbrales del modo viral ajustados al nicho: los canales grandes publican
# poco (Nexpo ~0,3 vídeos/semana) y la lost media es evergreen, así que
# 500k/29 días/600 s dejarían casi todo fuera.
VIRAL_MIN_VIEWS = 150000
VIRAL_MAX_AGE_DAYS = 180
VIRAL_MIN_DURATION_SEC = 480
VIRAL_PLAYLIST_KEYWORDS = [
    "backrooms", "lost media", "internet mystery", "arg", "iceberg",
]
