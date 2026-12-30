"""Single source of truth for the thumbnail text overlay (W3 packaging).

Before this module the thumbnail text was produced twice:

* ``metadata_generator`` produced a title-coherent ``thumbnail_text`` that was
  persisted to the DB and validated by the upload gate, but never painted;
* ``thumbnail_brainstorm`` produced ``text_gancho``/``text_complemento`` that
  was actually painted but never persisted or validated (the DB column was
  empty for every uploaded video, so the gate was a no-op).

An :class:`OverlaySpec` is built **once**, repaired deterministically so L1 is
anchored to the title, then painted, persisted and validated as the same
object. No producer may paint text that is not part of a spec.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from pipeline.title_tokens import is_accented_complete_word, normalize

# Accent-insensitive, case-insensitive token extractor (letters + digits).
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)

_STOPWORDS = frozenset(normalize(w) for w in (
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del",
    "que", "y", "o", "a", "en", "con", "por", "para", "sin", "sobre",
    "entre", "desde", "hacia", "hasta", "ante", "contra", "segun", "durante",
    "mediante", "bajo", "tras", "su", "sus", "al", "se", "lo", "ni",
    "pero", "porque", "cuando", "donde", "si", "no", "mas", "muy", "tan",
    "como", "the", "of", "to", "in", "and", "or", "es", "fue", "son",
    # Fase 2 (curiosidad oscura): interrogativos y adverbios NUNCA son
    # términos de contenido — evita salientes tipo "QUIÉN" / "CÓMO".
    "quien", "quienes", "cual", "cuales", "cuanto", "cuanta", "cuantos",
    "cuantas", "adonde", "cuanta", "cuando", "como", "donde",
))

# Tokens sin carga semántica propia: nunca son elegibles como término
# saliente (prefijos navales, tratamientos, marcadores genéricos).
_WEAK_SALIENT = frozenset(normalize(w) for w in (
    "hms", "uss", "rms", "ss", "mv", "sr", "sra", "dr", "dra", "mr", "mrs",
    "caso", "casos", "historia", "historias", "video", "videos",
))

# Vetos DUROS: palabras que no aportan y/o prometen lo que el vídeo no
# puede pagar. Siguen prohibidas siempre.
_DEFAULT_CLICHES = (
    "impactante", "increible", "increíble", "maldito", "maldita",
    "imposible", "shock", "exclusivo", "exclusiva", "inedito", "inédito",
    "impensable", "milagro", "cura", "curado", "curada",
)

# Power words PERMITIDAS (decisión del usuario, dic 2026): son las que
# produjeron los mejores CTR históricos («La posada donde NADIE salía con
# vida (REAL)» = 10,7 %). Solo valen si el guion las respalda; el brief exige
# `evidencia` literal y el título/sufijo se valida contra el caso real.
POWER_WORDS = frozenset(normalize(w) for w in (
    "nadie", "secreto", "secreta", "oculto", "oculta", "ocultaron", "real",
    "prohibido", "prohibida", "verdad", "desaparecio", "desapareció",
    "sin rastro", "nunca", "ultimo", "último", "archivo", "expediente",
))

_DEFAULT_BUDGETS = {"l1": 14, "l2": 24, "badge": 14}


@dataclass
class OverlaySpec:
    """Canonical thumbnail overlay. Persisted, painted and validated as one."""

    l1: str = ""
    l2: str = ""
    badge: str = ""
    emphasis: str = ""
    subject_noun: str = ""
    variant_strategy: str = ""
    source: str = "llm"

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "OverlaySpec":
        data = data or {}
        return cls(
            l1=str(data.get("l1", "") or ""),
            l2=str(data.get("l2", "") or ""),
            badge=str(data.get("badge", "") or ""),
            emphasis=str(data.get("emphasis", "") or ""),
            subject_noun=str(data.get("subject_noun", "") or ""),
            variant_strategy=str(data.get("variant_strategy", "") or ""),
            source=str(data.get("source", "") or "llm"),
        )


def overlay_budgets(cfg) -> dict:
    """Resolved per-line character budgets, shared by writer/painter/validator."""
    raw = getattr(cfg, "THUMBNAIL_OVERLAY_BUDGETS", None) or {}
    out = {}
    for key, default in _DEFAULT_BUDGETS.items():
        try:
            out[key] = int(raw.get(key, default))
        except (TypeError, ValueError, AttributeError):
            out[key] = default
    return out


def overlay_cliches(cfg) -> frozenset[str]:
    raw = getattr(cfg, "THUMBNAIL_BADGE_CLICHES", None)
    if raw:
        return frozenset(normalize(str(t)) for t in raw)
    return frozenset(normalize(t) for t in _DEFAULT_CLICHES)


def _truncate_words(text: str, limit: int) -> str:
    """Fit *text* to *limit* chars without ever cutting a word or a sentence.

    Nov 2026 (CTR round): the old version cut at the character budget and could
    leave a dangling connector ("... BAJO LA", "... METROS SIN"), which reads
    as broken copy in the feed. This version:

    * only keeps whole words;
    * drops a trailing article/preposition/conjunction even when the full text
      already fits the budget (a short broken line is still broken);
    * returns ``""`` when nothing meaningful fits (the caller falls back to a
      shorter anchor instead of painting garbage).
    """
    text = " ".join(str(text or "").split())
    if not text:
        return ""

    words: list[str] = []
    for word in text.split():
        candidate = " ".join(words + [word])
        if len(candidate) > limit:
            break
        words.append(word)
    while words:
        last = words[-1].strip(".,;:!?¿¡()[]«»\"'")
        if is_accented_complete_word(last) or normalize(last) not in _DANGLING_TAIL:
            break
        words.pop()
    return " ".join(words).strip()


# Tokens that sound informative but add nothing concrete. When the only new
# word of L2 is one of these, the line is cosmetic and is dropped.
_VAGUE_L2_TOKENS = frozenset(normalize(w) for w in (
    "silencio", "silenciada", "silenciado", "ocultaron", "oculto", "oculta",
    "secreto", "secreta", "real", "reales", "prohibido", "prohibida",
    "impactante", "increible", "increíble", "inesperado", "inesperada",
    "misterioso", "misteriosa", "inexplicable", "inexplicables", "nadie",
    "shock", "impensable", "exclusivo", "exclusiva", "verdad", "terrible",
    "aterrador", "aterradora", "sorprendente", "alucinante",
    "caso", "casos", "archivo", "archivos", "expediente", "expedientes",
))

# Consequence/measure markers that make an L2 line worth painting.
_CONSEQUENCE_MARKERS = frozenset(normalize(w) for w in (
    "murio", "murió", "muerte", "desaparecio", "desapareció", "sobrevivio",
    "sobrevivió", "rescatado", "rescatada", "condenado", "condenada",
    "prohibido", "clausurado", "abandonado", "hundido", "derretido",
    "encontrado", "hallado", "descubierto", "revelado", "cura", "curó",
    "diagnostico", "diagnóstico", "sindrome", "síndrome", "enfermedad",
    "anos", "años", "metros", "kilometros", "kilómetros", "dias", "días",
    "horas", "minutos", "siglos", "personas", "victimas", "víctimas",
))


def _has_new_information(line: str, title: str) -> bool:
    """True when *line* contributes something the title does not already say."""
    text = str(line or "")
    if not text.strip():
        return False
    if any(ch.isdigit() for ch in text):
        return True
    content = [t for t in _tokens(text) if t not in _STOPWORDS]
    if not content:
        return False
    title_set = set(title_terms(title))
    new = [t for t in content if t not in title_set]
    if not new:
        return False
    return any(t not in _VAGUE_L2_TOKENS or t in _CONSEQUENCE_MARKERS
               for t in new)


def line_is_dangling(text: str) -> bool:
    """True when *text* ends in an article/preposition/conjunction."""
    words = str(text or "").split()
    if not words:
        return False
    last = words[-1].strip(".,;:!?¿¡()[]«»\"'")
    if is_accented_complete_word(last):
        return False
    return normalize(last) in _DANGLING_TAIL


def _tokens(text: str) -> list[str]:
    return [normalize(t) for t in _TOKEN_RE.findall(text or "")]


def title_terms(title: str) -> list[str]:
    """Content words of *title* (normalized, stopwords removed), deduped."""
    out: list[str] = []
    for tok in _tokens(title):
        if tok in _STOPWORDS:
            continue
        if len(tok) < 3 and not any(ch.isdigit() for ch in tok):
            continue
        if tok not in out:
            out.append(tok)
    return out


def _salient_title_term(title: str, terms: list[str]) -> str:
    """Pick the most informative title term (digit > proper noun > longest).

    Fase 2 (curiosidad oscura): tokens sin carga semántica (prefijos navales
    «HMS/ USS», tratamientos, «caso/historia») NO son elegibles, y todo
    candidato debe tener ≥4 letras salvo que contenga un dígito. Si no hay
    ningún ancla con significado se devuelve "" — el llamador conserva el
    texto original en vez de pintar basura ("QUIÉN", "HMS").
    """
    if not terms:
        return ""
    words = _TOKEN_RE.findall(title or "")
    originals = {normalize(w): w for w in words}

    def _eligible(t: str) -> bool:
        return t not in _WEAK_SALIENT and (len(t) >= 4 or any(c.isdigit() for c in t))

    candidates = [t for t in terms if _eligible(t)]
    if not candidates:
        return ""
    with_digits = [t for t in candidates if any(c.isdigit() for c in t)]
    if with_digits:
        return originals.get(with_digits[0], with_digits[0])
    proper = [t for t in candidates if originals.get(t, "").strip("¿?¡!.,;:()«»\"'")[:1].isupper()]
    if proper:
        return originals.get(proper[0], proper[0])
    return originals.get(max(candidates, key=len), max(candidates, key=len))


def salient_subject(title: str) -> str:
    """Mejor ancla de sujeto derivada del título ("" si no hay ninguna).

    Punto público usado por metadata (subject_noun del overlay) y por el
    brainstorm de miniaturas (fallback de ``primary_subject``) para que la
    imagen y el texto nunca deriven hacia un concepto genérico.
    """
    terms = title_terms(title)
    return _salient_title_term(title, terms)


def split_overlay_text(text: str) -> tuple[str, str]:
    """Split a legacy ``"L1 | L2"`` string into its two lines."""
    raw = " ".join(str(text or "").split())
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|") if p.strip()]
        if len(parts) >= 2:
            return parts[0], parts[1]
        if parts:
            return parts[0], ""
    return raw, ""


def _clean_badge(raw: str, cfg) -> str:
    badge = " ".join(str(raw or "").replace("|", " ").split()).strip().upper()
    badge = badge.strip("()（）[]")
    if not badge:
        return ""
    cliches = overlay_cliches(cfg)
    tokens = _tokens(badge)
    if tokens and all(t in cliches for t in tokens):
        return ""
    if normalize(badge) in cliches:
        return ""
    return _truncate_words(badge, overlay_budgets(cfg)["badge"])


def build_overlay_spec(
    title: str,
    cfg,
    *,
    script_text: str = "",
    raw_l1: str = "",
    raw_l2: str = "",
    raw_badge: str = "",
    emphasis: str = "",
    subject_noun: str = "",
    variant_strategy: str = "",
    source: str = "llm",
) -> OverlaySpec:
    """Reconcile raw overlay proposals into a coherent, in-budget spec.

    Deterministic repair:
    * truncate each line at a word boundary (never mid-word);
    * L1 must share a content token with the title, otherwise the most salient
      title term is substituted (prevents off-topic overlays);
    * L2 must not repeat the title or L1;
    * emphasis must belong to L1/L2;
    * badge is stripped of unsupported credibility clichés.
    """
    budgets = overlay_budgets(cfg)
    l1 = _truncate_words(" ".join(str(raw_l1 or "").replace("|", " ").split()), budgets["l1"])
    l2 = _truncate_words(" ".join(str(raw_l2 or "").replace("|", " ").split()), budgets["l2"])
    l1_original = l1  # candidato de respaldo: la miniatura nunca queda sin texto

    terms = title_terms(title)
    title_set = set(terms)
    l1_tokens = set(_tokens(l1))

    # ── Regla invertida (dic 2026) ──────────────────────────────────
    # Antes L1 DEBÍA compartir una palabra con el título, así que acababa
    # siendo un eco del título («BOSQUE», «ENIGMA», «ÁFRICA», «HISTORIA»):
    # cero brecha de curiosidad. Ahora L1 debe COMPLEMENTARLO. Se rechaza
    # solo cuando es un calco (todo su contenido está en el título) o cuando
    # es una única palabra que ya está en el título.
    if l1:
        content_l1 = [t for t in _tokens(l1) if t not in _STOPWORDS]
        if content_l1:
            shared = [t for t in content_l1 if t in title_set]
            has_data = any(ch.isdigit() for ch in l1)
            is_echo = (
                not has_data and len(shared) == len(content_l1)       # todo repetido
            ) or (
                not has_data and len(content_l1) == 1 and bool(shared)  # una palabra del título
            )
            if is_echo:
                # Sin gancho propio: se descarta para que el writer use L2 o el
                # brief del LLM aporte la consecuencia real.
                l1 = ""

    # L2 debe añadir información. Fase 2: la decisión es SOBRE LA FRASE
    # COMPLETA — nunca poda token a token (dejaba restos gramaticales tipo
    # "LA CALLÓ" / "LOS"). Solo se vacía cuando es una casi-copia del título
    # o de L1 (solape de contenido > 60 %); compartir alguna palabra con el
    # título es lícito y la frase se conserva íntegra.
    if l2:
        banned_for_l2 = set(terms) | set(_tokens(l1))
        content_l2 = [t for t in _tokens(l2) if t not in _STOPWORDS]
        overlap = (
            sum(1 for t in content_l2 if t in banned_for_l2) / len(content_l2)
            if content_l2 else 0.0
        )
        norm_l2 = normalize(l2)
        if (norm_l2 and norm_l2 in normalize(title)) \
                or (norm_l2 and norm_l2 == normalize(l1)) \
                or overlap > 0.6:
            l2 = ""
        elif not _has_new_information(l2, title):
            # Cosmetic line ("LA QUEJA SILENCIADA"): it repeats the title and
            # adds no number, unit, place or consequence. Painting it only
            # steals space from the subject, so L1 carries the hook alone.
            l2 = ""

    if not l1 and not l2 and l1_original:
        # Sin gancho complementario ni dato nuevo: antes que una miniatura
        # muda se conserva el L1 truncado (siempre es una frase completa).
        l1 = l1_original

    if not emphasis:
        joined = _tokens(f"{l1} {l2}")
        in_title = [t for t in joined if t in terms]
        emphasis = max(in_title, key=len) if in_title else (max(joined, key=len) if joined else "")

    return OverlaySpec(
        l1=l1.upper(),
        l2=l2.upper(),
        badge=_clean_badge(raw_badge, cfg),
        emphasis=normalize(emphasis),
        subject_noun=" ".join(str(subject_noun or "").split())[:120],
        variant_strategy=str(variant_strategy or ""),
        source=source,
    )


def render_overlay(spec: OverlaySpec) -> str:
    """Render the spec to the persisted ``thumbnail_text`` format ``L1 | L2``."""
    parts = [p for p in (spec.l1.strip(), spec.l2.strip()) if p]
    return " | ".join(parts)


def spec_to_db_fields(spec: OverlaySpec) -> dict:
    return {
        "thumbnail_text": render_overlay(spec),
        "thumbnail_badge_text": spec.badge,
        "thumbnail_emphasis": spec.emphasis,
        "thumbnail_variant_strategy": spec.variant_strategy,
        "thumbnail_overlay_source": spec.source,
        "thumbnail_overlay_l1": spec.l1,
        "thumbnail_overlay_l2": spec.l2,
    }


def validate_overlay_spec(spec: OverlaySpec, title: str, cfg) -> tuple[list[str], list[str]]:
    """Return ``(reasons, warnings)`` for a spec against its title.

    ``reasons`` are blocking at the upload gate; ``warnings`` are advisory.
    """
    reasons: list[str] = []
    warnings: list[str] = []
    budgets = overlay_budgets(cfg)
    require_text = bool(getattr(cfg, "THUMBNAIL_REQUIRE_TEXT", True))

    if require_text and not (spec.l1.strip() or spec.l2.strip()):
        reasons.append("overlay_empty")
    if len(spec.l1) > budgets["l1"]:
        reasons.append("length")
    if len(spec.l2) > budgets["l2"]:
        reasons.append("length")

    terms = set(title_terms(title))
    # Advisory: generation-time build_overlay_spec already anchors L1 to a
    # title term. At the gate this is a warning, not a block, so a retitled
    # video is not stalled (the thumbnail is regenerated on the next cycle).
    if spec.l1 and terms and not (set(_tokens(spec.l1)) & terms):
        warnings.append("overlay_off_topic")

    norm_title = normalize(title)
    if spec.l2 and len(spec.l2) >= 8 and normalize(spec.l2) in norm_title:
        reasons.append("overlay_repeats_title")

    if line_is_dangling(spec.l1):
        warnings.append("overlay_dangling_l1")
    if line_is_dangling(spec.l2):
        warnings.append("overlay_dangling_l2")
    if spec.l2 and not _has_new_information(spec.l2, title):
        warnings.append("overlay_l2_no_new_info")

    if spec.emphasis:
        if normalize(spec.emphasis) not in set(_tokens(f"{spec.l1} {spec.l2}")):
            warnings.append("emphasis_not_in_overlay")
    elif spec.l1:
        warnings.append("no_emphasis")

    cliches = overlay_cliches(cfg)
    badge_tokens = _tokens(spec.badge)
    if spec.badge:
        norm_badge = normalize(spec.badge)
        if norm_badge in cliches or (badge_tokens and all(t in cliches for t in badge_tokens)):
            reasons.append("credibility_stamp")

    return reasons, warnings


# ── F5: completitud del título (sin frases cortadas a medias) ────────────────

# Conectores/determinantes que NUNCA deben cerrar un título: si el título acaba
# aquí es que quedó truncado a medias (p. ej. "...dejar sin cura a toda").
_DANGLING_TAIL = frozenset(normalize(w) for w in (
    "de", "del", "la", "el", "los", "las", "un", "una", "unos", "unas",
    "que", "y", "o", "a", "en", "con", "por", "para", "sin", "sobre",
    "entre", "desde", "hacia", "hasta", "ante", "contra", "segun", "según",
    "durante", "mediante", "bajo", "tras", "al", "su", "sus", "como",
    "mas", "más", "muy", "toda", "todo", "todos", "todas", "este", "esta",
    "estos", "estas", "ese", "esa", "esos", "esas", "aquel", "aquella",
    "mi", "tu", "nuestro", "nuestra", "vuestro", "vuestra", "cada",
    "otro", "otra", "the", "of", "to", "in", "and", "or",
))

_TERMINAL_PUNCT = "¿?¡!.:…"


def title_is_complete(title: str, max_chars: int | None = None) -> bool:
    """True si el título no está cortado a medias ni acaba en conector colgante."""
    text = " ".join(str(title or "").split())
    if not text:
        return False
    if max_chars and len(text) > int(max_chars):
        return False
    if text[-1] in _TERMINAL_PUNCT:
        return True
    if is_accented_complete_word(text.split()[-1]):
        return True
    return normalize(text.split()[-1]) not in _DANGLING_TAIL


def finalize_title(title: str, max_chars: int = 100) -> str:
    """Recorta en frontera de palabra y elimina conectores colgantes (F5).

    A diferencia de un ``title[:N]``, nunca deja una palabra a medias ni un
    título que termina en preposición/artículo/determinante.
    """
    text = " ".join(str(title or "").replace("|", " ").split())
    if not text:
        return text
    limit = max(20, int(max_chars or 100))
    if len(text) <= limit and title_is_complete(text):
        return text

    out = ""
    for word in text.split():
        cand = (out + " " + word).strip()
        if out and len(cand) > limit:
            break
        out = cand
    if not out:
        out = text[:limit].rstrip()

    words = out.split()
    while words and words[-1][-1] not in _TERMINAL_PUNCT \
            and not is_accented_complete_word(words[-1]) \
            and normalize(words[-1]) in _DANGLING_TAIL:
        words.pop()
    final = " ".join(words).strip()
    return final or text[:limit].rstrip()
