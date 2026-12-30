"""Punto único de validación del título final (P1, dic 2026).

Regresión medida: en producción había títulos guardados/subidos cortados a
media frase («África antes de la esclavitud: las civilizaciones que borraron»,
«…la verdad oculta tras tus», «…en solo?», «…que la NASA?»). Había ~8
escritores distintos de ``titulo_final`` (refresco de frescura, recuperación
de título, programador de subidas, promoción, ciclo de vida…) y ninguno
validaba el resultado.

Este módulo ofrece :func:`finalize_title`, que acepta un título sólo si es una
frase completa y publicable, y devuelve una alternativa válida en caso
contrario. Se aplica en dos capas:

1. ``database/db_extended.update_video`` — al escribir ``titulo_final``.
2. ``pipeline/youtube_uploader`` — última defensa antes de publicar.

Nunca recorta por caracteres: un título que no cabe se rechaza y se usa el
anterior válido o un fallback completo.
"""
from __future__ import annotations

import logging
import re

from pipeline.title_tokens import (
    CONNECTOR_TAIL_WORDS,
    is_accented_complete_word,
    is_complete_title,
    normalize,
)

logger = logging.getLogger(__name__)

MIN_TITLE_CHARS = 10   # un título más corto que esto no es publicable
MAX_TITLE_CHARS = 100

# Terminaciones que delatan un corte a mitad de cláusula.
_DANGLING_TAILS = frozenset({
    "que", "tras", "tu", "tus", "su", "sus", "el", "la", "los", "las",
    "un", "una", "de", "del", "al", "en", "con", "por", "para", "y", "o",
    "pero", "como", "solo", "sin", "sobre", "entre", "hasta", "desde",
})

_PUNCT_TAIL = (",", ";", ":", "-", "—", "–", "…", "(", "[", "«", '"', "'")


def _normalized_tail(title: str) -> str:
    words = re.findall(r"[\wáéíóúñüÁÉÍÓÚÑÜ]+", title)
    if not words:
        return ""
    raw_last = words[-1].lower()
    # Palabras tónicas con tilde («él»/«tú»/«mí»/«sí», interrogativos «qué»,
    # «cómo»…, y pretéritos como «cambió») son cierres válidos; tras
    # normalizar colisionarían con conectores/verbos átonos («el», «que»,
    # «cambio») y se rechazarían como conector colgante.
    if is_accented_complete_word(raw_last):
        return ""
    return normalize(words[-1])


def title_problem(title: str, *, max_chars: int = MAX_TITLE_CHARS) -> str | None:
    """Return a short reason when the title is not publishable, else None."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return "empty"
    if len(text) < MIN_TITLE_CHARS:
        return "too_short"
    if len(text) > max_chars:
        return "too_long"
    if text.endswith(_PUNCT_TAIL) or text.endswith(".."):
        return "dangling_punctuation"
    tail = _normalized_tail(text)
    if tail in CONNECTOR_TAIL_WORDS or tail in _DANGLING_TAILS:
        return "dangling_connector"
    if text.count("¿") != text.count("?"):
        return "unbalanced_question"
    if text.count("(") != text.count(")") or text.count("«") != text.count("»"):
        return "unbalanced_brackets"
    if text.count('"') % 2 != 0:
        return "unbalanced_quotes"
    try:
        complete, reason = is_complete_title(text)
        if not complete:
            return f"incomplete_title:{reason}"
    except Exception:  # pragma: no cover - defensivo
        pass
    # NOTA (dic 2026): aquí había una heurística `dangling_relative_clause`
    # («… que <verbo conjugado>» al final) que rechazaba oraciones de relativo
    # COMPLETAS y correctas («…61 pasajeros que no volaron», «…que nadie pudo
    # haber grabado», «…los seis que no volvieron»). Bloqueó long-forms y shorts
    # en producción. La firma real del corte por caracteres ya la cubren
    # `too_long`, `dangling_connector` e `is_complete_title`.
    # Secciones pegadas tipo "| LA REINA QUE SE VOLVIÓ" sin cierre
    if "|" in text:
        last_segment = text.rsplit("|", 1)[-1].strip()
        if last_segment and (
            _normalized_tail(last_segment) in _DANGLING_TAILS
            or last_segment.endswith(_PUNCT_TAIL)
        ):
            return "dangling_section"
    return None


# ── Limpieza de sufijos basura (dic 2026) ────────────────────────────
# Regresión medida en producción: muchos títulos salían con un sufijo
# inventado en Title Case pegado por el generador de turnos:
#   «… | La Historia Perturbador», «… — El Misterio Pronóstico»,
#   «… | Real para Siempre», «… | ¿La Verdad Severa?», «(CASO REAL) (CASO REAL)».
# Antes title_problem los RECHAZABA y se perdía el título entero (caía a
# fallback). Aquí se elimina el sufijo basura conservando la frase buena.
_GARBAGE_SEGMENT_WORDS: frozenset[str] = frozenset({
    "real", "caso", "documental", "increible", "severo", "severa", "siempre",
    "pronostico", "remision", "perturbador", "perturbadora", "permanente",
    "definitiva", "definitivo", "historia", "verdad", "secreto", "secreta",
    "misterio", "oculto", "oculta", "asombroso", "asombrosa", "unico", "unica",
    "grabado", "enterrado", "filtrado", "primera", "primero", "para", "fin",
    "la", "el", "lo", "los", "las", "que", "unica", "definitiva", "historia",
    "increible", "verdadero", "increibles", "asombrosas", "impactante",
})
_SEGMENT_STOPWORDS = frozenset({
    "de", "del", "la", "el", "lo", "los", "las", "y", "para", "que", "un",
    "una", "al", "en", "con", "por", "a", "o", "su",
})
_REPEATED_PAREN_RE = re.compile(r"\s*\(([^)]{2,40})\)(?:\s*\(\s*\1\s*\))+", re.IGNORECASE)


def _looks_like_garbage_segment(segment: str) -> bool:
    raw = str(segment or "").strip().strip("¿?¡!.,;:-—–")
    if not raw:
        return False
    words = re.findall(r"[\wáéíóúñüÁÉÍÓÚÑÜ']+", raw)
    if not words or len(words) > 6:
        return False
    normalized = [normalize(w) for w in words]
    if not any(w in _GARBAGE_SEGMENT_WORDS for w in normalized):
        return False
    return all(w in _SEGMENT_STOPWORDS or word[:1].isupper() for word, w in zip(words, normalized))


def clean_title(title: str) -> str:
    """Quita sufijos basura Title Case y paréntesis repetidos, sin tocar la frase."""
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text:
        return text
    text = _REPEATED_PAREN_RE.sub(r" (\1)", text).strip()
    for separator in (" | ", " — ", " – ", " - "):
        if separator not in text:
            continue
        head, tail = text.rsplit(separator, 1)
        head = head.strip()
        if len(head) >= MIN_TITLE_CHARS and _looks_like_garbage_segment(tail):
            text = head
    return text.strip()


def is_publishable_title(title: str, *, max_chars: int = MAX_TITLE_CHARS) -> bool:
    return title_problem(title, max_chars=max_chars) is None


def finalize_title(
    title: str,
    *,
    fallback: str | None = None,
    previous: str | None = None,
    max_chars: int = MAX_TITLE_CHARS,
    label: str = "title_guard",
) -> str | None:
    """Return a publishable title, or ``None`` when nothing valid is available.

    Order: the candidate itself → ``fallback`` → ``previous``. Nothing is
    truncated by characters: an invalid candidate is rejected, never patched,
    so a half sentence can't slip into the upload. Antes de validar se pasan
    los sufijos basura inventados (``clean_title``).
    """
    for raw in (title, fallback, previous):
        if not raw:
            continue
        candidate = clean_title(raw)
        problem = title_problem(candidate, max_chars=max_chars)
        if problem is None:
            return candidate
        logger.warning(
            "%s: título rechazado (%s): %r", label, problem, str(raw)[:120],
        )
    return None


def guard_title_or_keep(
    candidate: str,
    current: str | None = None,
    *,
    max_chars: int = MAX_TITLE_CHARS,
    label: str = "title_guard",
) -> str | None:
    """Keep ``current`` when ``candidate`` is not publishable."""
    chosen = finalize_title(candidate, previous=current, max_chars=max_chars, label=label)
    if chosen is None and candidate and current != candidate:
        logger.error(
            "%s: ni el nuevo ni el actual son válidos; se mantiene el actual (%r)",
            label, (current or "")[:120],
        )
        return current
    return chosen
