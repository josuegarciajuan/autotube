"""Contrato único del prompt de imagen para miniaturas (dic 2026).

Antes de este módulo el prompt de Pollo se construía concatenando piezas
sueltas (``build_pollo_prompt`` + sufijo por canal + ``BRIGHT_SUFFIX`` +
estrategias A/B + prompt genérico de reintento) y esas piezas se contradecían:
el sufijo pedía «cinematic depth of field» / «negative space in lower third»
mientras los layouts ponen el texto arriba; ``BRIGHT_SUFFIX`` pedía luz alta
mientras ``data_question`` pedía «fondo oscuro/duotono» y el reintento genérico
pedía «mysterious mood, cinematic lighting». Además había frases que invitaban
al modelo a dibujar texto («viral YouTube thumbnail») aunque el overlay lo pinta
Pillow después.

Esta es la única fuente de verdad del prompt:

* orden fijo y presupuesto de caracteres (muy por debajo del límite duro de
  Pollo.ai, ``ai_image_generator.MAX_PROMPT_CHARS = 2000``);
* un solo eje de luz (brillante), sin términos que se contradigan;
* léxico seguro para el filtro de contenido (edad → adulto, gore → insinuado);
* la zona libre para el texto la decide el LAYOUT, no una frase fija;
* las personas por IA se dibujan sin rostro identificable (el rostro real
  viene de stock como chip cuando la política de caras lo decide);
* los negativos van al final como texto (Pollo no acepta un campo aparte).

``validate_prompt`` devuelve la lista de contradicciones (vacía = válido) y se
usa en tests y en runtime antes de gastar créditos.
"""
from __future__ import annotations

import re

from pipeline.title_tokens import normalize

# Límite duro de Pollo.ai = 2000 (ai_image_generator.MAX_PROMPT_CHARS).
# Presupuesto propio: los prompts reales medidos en los sidecars (15-16 dic)
# eran de 1263-1664 chars. 1200 deja margen sin recortar información útil.
MAX_PROMPT_CHARS = 1200
HARD_PROMPT_LIMIT = 2000
MAX_CONCEPT_CHARS = 420
MAX_SUFFIX_CHARS = 320

# Términos que oscurecen o contradicen el eje luminoso del contrato.
DARK_TERMS = (
    "moody", "desaturated", "desaturate", "low key", "low-key",
    "dramatic shadows", "cold desaturated", "murky", "gloomy",
    "dark atmospheric", "dim tungsten", "underexposed", "noir",
)

# Léxico seguro para el filtro de contenido de Pollo.ai (vía commit fbf63bab:
# «adolescente» provocó un rechazo y miniatura negra en el vídeo #518).
_SAFE_LEXICON: tuple[tuple[str, str], ...] = (
    # Edad / menores (ES)
    (r"\badolescen\w*\b", "young adult person"),
    (r"\bniñ[oa]s?\b", "adult person"),
    (r"\bmenores de edad\b", "adult person"),
    (r"\bmenor(?:es)?\b", "adult"),
    (r"\binfancia\b", "adult life"),
    (r"\binfantil\b", "adult"),
    (r"\brecién nacidos?\b", "adult subject"),
    # Edad / menores (EN)
    (r"\bteenagers?\b", "young adult person"),
    (r"\bteens?\b", "young adult"),
    (r"\bchild(?:ren)?\b", "adult person"),
    (r"\bunderage\b", "adult"),
    (r"\bkids?\b", "adult person"),
    # Foco en partes del cuerpo (puede levantar el filtro)
    (r"\bsolo ojos\b", "intense gaze"),
    (r"\bsolo boca\b", "facial expression"),
    (r"\bsolo rostro\b", "face in shadow"),
    (r"\bparcialmente cubierta\b", "intense expression"),
)

# Términos del lado oscuro que jamás deben entrar en el prompt.
_KEEP_ONLY_BRIGHT = (
    "bright, vivid, high key lighting, saturated colors, strong rim light, "
    "high contrast between subject and background, subject in sharp focus, "
    "clean uncluttered background, 16:9 aspect ratio"
)

# Zona libre para el texto: la decide el layout (nunca una frase fija).
_TEXT_ZONE_BY_LAYOUT: dict[str, str] = {
    "negative_space_top": "leave the top third clean and uncluttered",
    "artifact_document": "place the main object off-centre and keep the right side clean",
    "split_diagonal": "clean diagonal split composition with two contrasting halves",
    "dark_reveal": "keep a clean band at the bottom of the frame",
}
_DEFAULT_TEXT_ZONE = "keep one clean low-detail area next to the subject"

# Negativos (texto: Pollo.ai no acepta negative prompt aparte).
NEGATIVE_PROMPT = (
    "text, letters, typography, captions, watermark, logo, signature, blurry, "
    "low resolution, dull colors, flat lighting, deformed hands, extra limbs, "
    "nudity, gore, blood"
)


def text_zone_for_layout(layout: str) -> str:
    """Frase de composición de la zona de texto para el layout elegido."""
    return _TEXT_ZONE_BY_LAYOUT.get(str(layout or ""), _DEFAULT_TEXT_ZONE)


def sanitize_concept(text: str) -> str:
    """Aplica el léxico seguro y elimina frases que invitan a dibujar texto."""
    out = " ".join(str(text or "").split())
    for pattern, replacement in _SAFE_LEXICON:
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    # El texto lo pinta Pillow después: el modelo no debe escribirlo.
    out = re.sub(r"\bviral\s+youtube\s+thumbnail\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bno\s+(?:text|letters|logo|watermark)(?:\s+overlay)?\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bwith\s+text\b|\btext\s+overlay\b|\btitle\s+text\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bno\s*,", "", out, flags=re.IGNORECASE)
    out = re.sub(r",\s*,+", ",", out)
    out = re.sub(r"\s+", " ", out).strip(" ,.;")
    return out


def sanitize_suffix(text: str) -> str:
    """Quita del sufijo de estilo los términos que oscurecen o prometen texto."""
    out = sanitize_concept(text)
    low = out.lower()
    for term in DARK_TERMS:
        if term in low:
            out = re.sub(re.escape(term), "", out, flags=re.IGNORECASE)
            low = out.lower()
    # términos de cámara que chocan con la composición del layout
    out = re.sub(r"\bcinematic depth of field\b|\bshallow depth of field\b", "", out, flags=re.IGNORECASE)
    out = " ".join(out.split()).strip(" ,.;")
    return out


def _fit_words(text: str, limit: int) -> str:
    """Recorta a ``limit`` chars sin partir palabras."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    out: list[str] = []
    for word in text.split():
        if len(" ".join(out + [word])) > limit:
            break
        out.append(word)
    return " ".join(out).rstrip(" ,.;")


_PERSON_WORDS = re.compile(
    r"\b(?:person|people|man|woman|doctor|nurse|patient|surgeon|scientist|"
    r"figure|stranger|victim|paciente|medico|médico|enfermera|hombre|mujer|persona)\b",
    re.IGNORECASE,
)


def _face_clause(face_mode: str, concept: str = "") -> str:
    mode = str(face_mode or "none").strip().lower()
    if mode == "no_face":
        # Solo tiene sentido si la escena describe a alguien.
        if concept and not _PERSON_WORDS.search(concept):
            return ""
        return "the person is turned away or seen from a distance, face not visible"
    if mode == "face":
        return "expressive realistic face, intense emotion"
    return ""


def build_thumbnail_prompt(
    image_concept: str,
    style_profile: dict | None = None,
    *,
    layout: str = "",
    identity: dict | None = None,
    face_mode: str = "none",
    max_chars: int | None = None,
) -> str:
    """Construye el prompt único de la miniatura.

    Orden: [escena clave] + [zona de texto según layout] + [composición] +
    [luz/color de identidad] + [sufijo de estilo saneado] + [calidad] +
    [negativos]. Nunca supera ``max_chars`` (por defecto 1200) ni 2000.
    """
    style = style_profile or {}
    ident = identity or {}
    budget = int(max_chars or MAX_PROMPT_CHARS)
    budget = max(120, min(budget, HARD_PROMPT_LIMIT - 1))

    concept = _fit_words(sanitize_concept(image_concept), MAX_CONCEPT_CHARS)

    composition_parts = [
        text_zone_for_layout(layout),
        "rule of thirds, single dominant focal point, cinematic still, 16:9",
    ]
    face = _face_clause(face_mode, concept)
    if face:
        composition_parts.insert(1, face)

    light = sanitize_suffix(
        str(ident.get("light") or _KEEP_ONLY_BRIGHT)
    )
    palette = sanitize_suffix(str(ident.get("palette_phrase") or ""))
    marker = sanitize_suffix(str(ident.get("anomaly_marker") or ""))
    marker_clause = (
        f"highlight one strange detail with a {marker}" if marker else ""
    )
    suffix = _fit_words(sanitize_suffix(str(style.get("pollo_prompt_suffix") or "")), MAX_SUFFIX_CHARS)
    quality = (
        "photorealistic, vivid saturated colors, strong rim light, "
        "sharp focus, clean background, high detail"
    )
    negative = f"--no {NEGATIVE_PROMPT}"

    def assemble(parts: list[str]) -> str:
        return ". ".join(p.strip(" .;") for p in parts if p and p.strip(" .;")) + "."

    full = assemble([
        concept, *composition_parts, light, palette, marker_clause, suffix,
        quality, negative,
    ])
    if len(full) <= budget:
        return full

    # Recorte por prioridad: primero el sufijo de estilo, luego paleta/marcador,
    # luego la calidad. La escena, la zona de texto y los negativos se conservan.
    for droppable in (suffix, palette, marker_clause):
        if len(full) <= budget or not droppable:
            continue
        excess = len(full) - budget
        trimmed = _fit_words(droppable, max(0, len(droppable) - excess - 2))
        if droppable == suffix:
            suffix = trimmed
        elif droppable == palette:
            palette = trimmed
        else:
            marker_clause = f"highlight one strange detail with a {trimmed}" if trimmed else ""
        full = assemble([
            concept, *composition_parts, light, palette, marker_clause, suffix,
            quality, negative,
        ])
    if len(full) > budget:
        # último recurso: recortar concepto e identidad manteniendo negativos
        keep = len(quality) + len(negative) + len(text_zone_for_layout(layout)) + 40
        concept = _fit_words(concept, max(60, budget - keep - 160))
        full = assemble([
            concept, text_zone_for_layout(layout), light, quality, negative,
        ])
    return _fit_words(full, min(budget + 8, HARD_PROMPT_LIMIT - 1)) if len(full) > HARD_PROMPT_LIMIT - 1 else full


def validate_prompt(prompt: str) -> list[str]:
    """Devuelve la lista de contradicciones/incumplimientos (vacía = OK)."""
    text = str(prompt or "")
    low = text.lower()
    issues: list[str] = []
    if not text.strip():
        issues.append("empty")
        return issues
    if len(text) > HARD_PROMPT_LIMIT:
        issues.append("too_long")
    if "viral youtube thumbnail" in low:
        issues.append("invites_text")
    # Contradicción de luz: pedir claro y oscuro a la vez.
    has_bright = any(t in low for t in ("bright", "high key", "vivid"))
    has_dark = any(t in low for t in DARK_TERMS)
    if has_bright and has_dark:
        issues.append("contradictory_lighting")
    # Zona de texto fija que choca con layouts de texto arriba.
    if "lower third" in low and "top third" in low:
        issues.append("contradictory_text_zone")
    # Léxico inseguro que haya sobrevivido.
    for pattern, _ in _SAFE_LEXICON:
        if re.search(pattern, text, flags=re.IGNORECASE):
            issues.append("unsafe_lexicon")
            break
    if len(re.findall(r"--no", low)) > 1:
        issues.append("duplicated_negative")
    return issues
