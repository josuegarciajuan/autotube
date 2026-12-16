"""Canal 6 — Viral o Falso (local, sin egress todavía)."""

from config._nuevos_2026 import *  # noqa: F401,F403  (estructuras comunes)

# ── Identidad ────────────────────────────────────────────────────
CANAL_NAME = "canal6"
CANAL_DISPLAY_NAME = "Viral o Falso"
CANAL_TAGLINE = "Lo que se hace viral no siempre es verdad. Lo comprobamos."
CANAL_OUTRO_TAGLINE = "No te fíes del titular. Comprueba la fuente."
YOUTUBE_HANDLE = "@ViralOFalso"
YOUTUBE_CHANNEL_URL = "https://www.youtube.com/@ViralOFalso"
CANAL_NARRATIVE_STYLE = "fact-checking documental rápido"
CANAL_STYLE_DESCRIPTION = (
    "Periodismo de verificación en formato documental corto: se presenta la "
    "afirmación viral, se rastrean sus fuentes, se muestran las pruebas y se "
    "llega a un veredicto claro. Tono sobrio, sin gritos ni sensacionalismo."
)
CHANNEL_ABOUT_SECTION = """Bienvenido a Viral o Falso.

Cada semana analizamos los vídeos, capturas y noticias que más se comparten para separar lo verdadero de lo falso. Mostramos las fuentes, explicamos el contexto y te damos las claves para no caer en bulos.

Sin gritos, sin milagros y sin titulares engañosos: solo verificación.

Aquí encontrarás:
- Casos virales de la semana, comprobados.
- Bulos clásicos que siguen circulando.
- Deepfakes, IA y manipulaciones explicadas.
- Herramientas para verificar por ti mismo.

Si quieres saber si algo es real antes de compartirlo, este es tu canal."""
CHANNEL_KEYWORDS = [
    "viral o falso", "es real o falso", "verificación de hechos", "bulos",
    "fake news ejemplos", "noticias falsas", "desmentir bulos", "verificar vídeos",
    "periodismo", "deepfake", "imagen creada con IA",
    "manipulación digital", "redes sociales", "actualidad", "comprobar fuentes",
    "engaños virales", "mito o realidad",
]
CANAL_INITIALS = "VF"
LOGO_SIZE = 140

# ── Producción ───────────────────────────────────────────────────
# Palabras derivadas de la voz real (VOICE_RATE "+2%" → 147 ppm × 1,05 =
# 154 pal/min): 8 min ≈ 1.235, 12 min ≈ 1.853.
PROD_SCRIPT_WORDS_MIN = 1200
PROD_SCRIPT_WORDS_MAX = 1900
PROD_SCRIPT_SCENES_MIN = 10
PROD_SCRIPT_SCENES_MAX = 16
PROD_VIDEO_DURATION_MIN = 8
PROD_VIDEO_DURATION_MAX = 12
VIDEO_AVERAGE_DURATION_MIN = 10
VIDEO_DURATION_DISCREPANCY_MIN = 2

# ── Audiencia y tono ─────────────────────────────────────────────
CANAL_TONE = (
    "Periodístico, escéptico y claro. Explica sin condescendencia, muestra las "
    "fuentes y distingue hechos de interpretaciones. No ridiculiza a quien cae "
    "en un bulo: le enseña a comprobarlo.\n"
    "Reglas editoriales duras: no se reproduce el bulo con fidelidad, se muestra "
    "recortado, marcado como FALSO y contextualizado; solo se desmontan claims de "
    "salud con fuente de autoridad sanitaria y NUNCA se da consejo médico ni "
    "diagnóstico; no se cubren elecciones sin doble fuente; se verifica la "
    "afirmación, no se ataca a la persona; cada vídeo muestra las fuentes en "
    "pantalla y en la descripción."
)
TARGET_AUDIENCE = (
    "Adultos de 25-55 años en España y Latinoamérica, con hábitos digitales, "
    "que consumen redes sociales y desconfían de la desinformación."
)
TARGET_AUDIENCE_PSYCHOGRAPHIC = {
    "motivaciones": "Entender la actualidad y no ser engañados.",
    "miedos": "Compartir algo falso y quedar mal; ser manipulados.",
    "habitos": "WhatsApp, X, TikTok y YouTube; leen titulares y comparten rápido.",
    "valores": "Pensamiento crítico, transparencia y fuentes verificables.",
}

# ── Títulos ──────────────────────────────────────────────────────
TITLE_FORMULAS = [
    "¿Es real {claim}? Lo comprobamos",
    "{claim}: la verdad detrás del vídeo viral",
    "No, {claim} no es lo que parece",
    "El bulo de {topic} que todos compartieron",
    "{number} señales de que {claim} es falso",
    "Lo que {source} no te contó sobre {claim}",
    "Verificado: {claim} es {verdict}",
    "La manipulación de {topic} que se hizo viral",
    "¿Quién creó el bulo de {claim}?",
    "{claim}: lo que dice la evidencia",
]
TITLE_MAX_CHARS = 65

# ── Voz ──────────────────────────────────────────────────────────
TTS_ENGINE = "edgetts"
VOICE_ID = "es-ES-AlvaroNeural"
VOICE_RATE = "+2%"
VOICE_PITCH = "+0Hz"
# Sin intro hablada: el gancho va en la primera frase del guion.
INTRO_VOICE_TEXT = ""

# Fuentes citadas en metadatos: reales, nunca inventadas (canal de verificación).
FICTIONAL_SOURCES_IN_METADATA = False

# ── Fuentes ──────────────────────────────────────────────────────
REDDIT_SUBREDDITS = [
    "IsItBullshit", "OutOfTheLoop", "InternetMyths", "QuitYourBullshit",
    "DataIsBeautiful", "science", "todayilearned", "worldnews",
]
WIKIPEDIA_CATEGORIES = [
    "Fact-checking", "Misinformation", "Urban legends", "Media manipulation",
    "Deepfakes", "Internet fraud", "Conspiracy theories", "Propaganda",
    "Verificación de hechos", "Desinformación",
]
SCRAPE_SOURCES = [
    {"plugin": "reddit", "priority": 1},
    {"plugin": "wikipedia", "priority": 2},
    {"plugin": "rss", "priority": 3},
    {"plugin": "google_news", "priority": 4},
]
ATLAS_OBSCURA_CATEGORIES = ["unique", "technology"]
# URLs comprobadas (1-dic-2026) con feedparser: devuelven entradas.
# AFP, AP, Reuters, Político Animal y Politifact responden 403/401/404/504.
RSS_FEEDS = [
    "https://maldita.es/malditobulo/feed/",
    "https://www.newtral.es/feed/",
    "https://verifica.efe.com/feed/",
    "https://chequeado.com/feed/",
    "https://colombiacheck.com/feed",
    "https://verificado.com.mx/feed/",
    "https://verificat.cat/feed/",
    "https://www.snopes.com/fact-check/feed/",
    "https://www.bbc.com/news/reality_check/rss.xml",
    "https://fullfact.org/feed/all/",
]
GOOGLE_NEWS_QUERIES = [
    "bulo viral desmentido", "fake news verificada", "noticia falsa desmentida",
    "verificación viral", "manipulación vídeo viral", "deepfake desmentido",
]

# ── Estilo visual ────────────────────────────────────────────────
COLOR_PALETTE = {
    "primary": (200, 30, 45), "secondary": (12, 20, 38),
    "accent": (0, 180, 220), "text": (245, 245, 250),
    "text_shadow": (4, 6, 12), "tertiary": (30, 40, 55),
    "warning": (255, 190, 60),
}
IMAGE_STYLE_MODIFIERS = (
    "periodistic documentary photography, fact-checking graphics, split screen "
    "true/false, clean newsroom lighting, red and cyan accents, realistic, "
    "16:9, high contrast, sharp, no text artifacts"
)
FILM_GRAIN_OPACITY = 3
KEN_BURNS_ZOOM_MIN = 3
KEN_BURNS_ZOOM_MAX = 8
THUMBNAIL_VISUAL_STYLE = (
    "Split composition with a clear seal: 'VERIFICADO' (cyan) or 'FALSO' (red) "
    "stamp over a claim/evidence element, central magnifying glass, bold white "
    "text, high contrast, documentary news aesthetic. Never use URGENT/breaking "
    "news red-yellow alert styling: it mimics disinformation channels."
)
# Identidad visual propia de miniatura (dic 2026): eje de luz único,
# paleta y marcador de anomalía para el prompt de imagen.
THUMBNAIL_IDENTITY = {
    "light": 'studio bright light, vivid colors, high key, strong rim light',
    "palette_phrase": 'red and white palette',
    "anomaly_marker": 'bold red underline marker',
}

THUMBNAIL_MANUAL_STYLE = "Claim + VERIFICADO/FALSO seal, evidence, magnifying glass, bold sans-serif, no clutter."
THUMBNAIL_BORDER_COLOR = (200, 30, 45)
THUMBNAIL_TEXT_STROKE_COLOR = (0, 0, 0)
THUMBNAIL_BORDER_WIDTH = 6
THUMBNAIL_FONT_FAMILY = "DejaVuSans-Bold"
THUMBNAIL_SHOW_4K_BADGE = False

# ── Prompts Pollo AI (banner/logo) ───────────────────────────────
AI_NEGATIVE_PROMPT = 'text, letters, words, typography, watermark, logo, signature, blurry, low quality, deformed, extra limbs, cluttered'
AI_BANNER_PROMPT = 'Cinematic YouTube channel banner background, 16:9, dramatic split composition red versus cyan, a large magnifying glass over fragmented news screens, evidence markers, subtle digital glitch, clean newsroom atmosphere, high contrast, professional documentary style, no text, no letters, no watermark, center safe area for title.'
AI_AVATAR_PROMPT = 'Minimalist emblem for a fact-checking channel, a stylized magnifying glass combined with a check mark and an X, red and cyan palette, dark navy background, bold geometric shapes, high contrast, centered, no text, no letters, no watermark, clean vector-like logo.'
AI_LOGO_STYLE = 'red/cyan split, evidence, magnifying glass, check/cross, newsroom, bold geometric'

# ── Intro / CTA / outro ──────────────────────────────────────────
INTRO_FONT_SIZE = 64
INTRO_BG_COLOR = (12, 20, 38)
OUTRO_FONT_SIZE = 56
OUTRO_BG_COLOR = (12, 20, 38)
OUTRO_TEXT = "Suscríbete"
CTA_TEXT = (
    "Antes de compartir, comprueba. Si este vídeo te ha ayudado, suscríbete.\n"
    "¿Has visto otro bulo? Déjalo en comentarios y lo investigamos."
)
CTA_VOICE_TEXT = "Antes de compartir, comprueba. Suscríbete para más verificaciones."
OUTRO_VOICE_TEXT = "Gracias por ver. No te fíes del titular: comprueba la fuente."

# ── YouTube / SEO ────────────────────────────────────────────────
# Categoría 27 (Educación) en vez de 25 (Noticias y política): el contenido es
# verificación evergreen, y muchos anunciantes excluyen noticias/política por
# defecto. Cambiar a "25" solo si se decide cubrir actualidad partidista.
YT_CATEGORY_ID = "27"  # Education
PUBLISH_MODE = "scheduled"
# Franjas (hora Madrid). Long 18-20; shorts a media tarde y tras el prime.
UPLOAD_WINDOWS = [
    {"start": 18, "end": 20},
    {"start": 14, "end": 15},
    {"start": 21, "end": 22},
]
YT_DEFAULT_TAGS = [
    "viral o falso", "verificación", "fact checking", "bulos", "fake news",
    "noticias falsas", "desinformación", "deepfake", "verificar vídeos",
    "periodismo", "actualidad", "español",
]
SEO_PRIMARY_KEYWORD = "es real o falso"
SEO_SECONDARY_KEYWORDS = [
    "viral o falso", "bulos desmentidos", "verificación de hechos",
    "cómo detectar un deepfake", "fake news ejemplos", "mito o realidad",
    "imagen creada con IA", "búsqueda inversa de imágenes",
]
SEO_HASHTAGS = ["#ViralOFalso", "#Bulos", "#Verificación"]
SHORTS_PER_DAY = 1
SHORTS_HASHTAGS = ["#shorts", "#ViralOFalso", "#Bulos"]

DESCRIPTION_TEMPLATE = """🔎 {titulo}
———

{descripcion_seo}

📌 EN ESTE VÍDEO
- Qué se hizo viral y por qué
- Qué dicen las fuentes originales
- Dónde está la manipulación o el matiz
- Veredicto y cómo comprobarlo tú mismo

———

🎙️ Viral o Falso — comprobamos lo que se comparte sin verificar.

📚 Fuentes: se muestran en pantalla y se citan en este texto (medios originales, verificadores, registros públicos).
⚠️ Si detectas un error, escríbenos: corregimos con transparencia en público.

🔔 Suscríbete para no compartir bulos.
💬 ¿Has visto otro caso? Déjalo en comentarios.

#ViralOFalso #FactChecking #Bulos #FakeNews"""

# ── Monetización ─────────────────────────────────────────────────
# Audiencia mixta ES+LatAm con CPM por audiencia de 1-5 USD: un objetivo de 2-4
# es realista; 8 era teórico.
MONETIZATION_TARGET_CPM = 3.0
MONETIZATION_VERTICALS = [
    "medios y educación", "tecnología e IA", "seguridad digital",
    "finanzas responsables", "consumo",
]

# ── Playlists ────────────────────────────────────────────────────
PLAYLISTS = [
    {"slug": "viral-o-falso-casos", "name": "Viral o Falso — Casos",
     "description": "Los casos virales más compartidos, comprobados uno a uno.",
     "type": "main"},
    {"slug": "bulos-clasicos", "name": "Bulos Clásicos",
     "description": "Mentiras que siguen circulando años después.",
     "type": "thematic"},
    {"slug": "deepfakes-ia", "name": "Deepfakes e IA",
     "description": "Vídeos manipulados y cómo detectarlos.",
     "type": "thematic"},
    {"slug": "verificacion-paso-a-paso", "name": "Verificación Paso a Paso",
     "description": "Herramientas y métodos para comprobar una noticia.",
     "type": "onboarding"},
    {"slug": "actualidad-desmentida", "name": "Actualidad Desmentida",
     "description": "Los bulos de la semana, explicados.",
     "type": "thematic"},
]

CONTENT_PILLARS = [
    {"name": "Caso viral de la semana", "ratio": 50,
     "desc": "Una afirmación viral, sus fuentes y el veredicto."},
    {"name": "Bulos clásicos", "ratio": 30,
     "desc": "Mentiras recurrentes que conviene conocer."},
    {"name": "Herramientas de verificación", "ratio": 20,
     "desc": "Cómo comprobar vídeos, imágenes y cuentas."},
]
# Orden = prioridad: youtube_viral.py consume solo las 8 primeras por sesión
# (VIRAL_MAX_QUERIES). Se buscan vídeos virales verificables, no ensayos.
NICHE_KEYWORDS_ENG = [
    "viral video debunked",
    "fake viral video exposed",
    "is this real viral video",
    "deepfake or real",
    "AI generated viral video fake",
    "viral claim fact check",
    "viral scam exposed",
    "old footage passed off as new",
    "internet hoax explained",
    "viral photo manipulated",
    "common myths debunked",
    "viral challenge scam",
]
# Umbrales del modo viral ajustados al nicho: un debunk de 5-12 min rara vez
# pasa de 500k en 29 días y el bulo caduca en días.
VIRAL_MIN_VIEWS = 150000
VIRAL_MAX_AGE_DAYS = 45
VIRAL_MIN_DURATION_SEC = 300
VIRAL_PLAYLIST_KEYWORDS = [
    "fact checking", "viral news", "debunked", "fake news", "deepfake",
]
