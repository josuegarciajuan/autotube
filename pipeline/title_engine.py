"""Title engine for long-form videos.

Replaces the old "generate one title then force a power word into it" flow
with a scored, multi-candidate pipeline:

1. Build N candidates (LLM, parametrised per channel) with a deterministic
   fallback from ``script.titulo_options`` + a complete natural template.
2. Score every candidate with a deterministic 7-criterion rubric (0-14) plus
   explicit penalties (banned tokens, dangling tails, injected ``|``/``[]``,
   excessive caps, clickbait suffix, length out of band).
3. Ask an LLM judge to pick the best candidate, falling back to the highest
   rubric score (tie-break: closest to the centre of the target length band).
4. Format the winner deterministically via :func:`apply_caps_policy`, always
   truncating on a word boundary — never mid-word.

The engine never mutates or degrades a title. If the LLM fails, the
deterministic path still returns a complete, grammatical title.
"""

from __future__ import annotations

import json
import logging
import re

from pipeline.title_tokens import (
    CONNECTOR_TAIL_WORDS,
    KNOWN_ACRONYMS,
    contains_banned_token,
    has_dangling_tail,
    is_all_caps,
    is_complete_title,
    normalize,
    uppercase_words,
)

logger = logging.getLogger(__name__)

# ── Clickbait suffix detection (mirrors metadata_generator._SPAM_TITLE_SUFFIXES) ──
def _is_documented_case(config, text: str) -> bool:
    """True cuando el canal permite sufijos de caso real documentado."""
    value = getattr(config, "TITLE_ALLOW_REAL_SUFFIX", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


_CLICKBAIT_SUFFIX_RE = re.compile(
    r"\(\s*(?:real|caso real|documental|revelaci[oó]n|impactante|archivos cia|expediente)\s*\)",
    re.IGNORECASE,
)

_EMPTY_PRONOUNS = frozenset({
    "esto", "esta", "estos", "estas", "eso", "esa", "esos", "esas",
    "aquello", "aquella", "aquellos", "aquellas",
})

_LETTERS_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

_SENTENCE_STOPWORDS = frozenset(normalize(w) for w in (
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del",
    "que", "y", "o", "a", "en", "con", "por", "para", "sin", "sobre",
    "entre", "desde", "hacia", "su", "sus", "al", "se", "lo", "ni",
    "pero", "porque", "cuando", "donde", "si", "no", "mas", "muy", "tan",
    "como", "the", "of", "to", "in", "and", "or", "is", "this", "that",
))

# AP-style minor words kept lowercase in title case (unless first/last).
_TITLE_CASE_MINOR = frozenset(normalize(w) for w in (
    "a", "al", "and", "as", "at", "but", "by", "con", "de", "del", "el",
    "en", "for", "from", "in", "la", "las", "los", "ni", "o", "of", "on",
    "or", "para", "por", "sin", "sobre", "the", "to", "un", "una", "unos",
    "unas", "y",
))

_CURIOSITY_MARKERS = (
    "nunca", "jamas", "sin explicacion", "inexplicable", "secreto",
    "oculto", "oculto", "descubrio", "descubrieron", "revelo", "cambio",
    "misterio", "paradoja", "contradice", "contradiccion", "no podia",
    "nadie", "enigma", "desconocido", "extrano", "anomalia", "aun",
)

_STAKES_STRONG = (
    "muerte", "murio", "muert", "peligro", "desapareci", "nunca regres",
    "sobrevivio", "salvo", "condeno", "perdio", "arruino", "colapso",
    "catastrofe", "tragedia", "riesgo", "amenaza", "ultima", "ultimo",
    "unico", "sin retorno", "trampa", "error fatal", "devasto",
)

_STAKES_MILD = ("cambio", "impacto", "sorprendio", "transformo", "marco", "desafio")


# ═══════════════════════════════════════════════════════════════════
# Deterministic formatting helpers
# ═══════════════════════════════════════════════════════════════════

def truncate_title_at_word(title: str, max_chars: int) -> str:
    """Truncate *title* to <= *max_chars* without splitting a word.

    If the text is a single token longer than the budget, it is returned
    intact (never cut mid-word).
    """
    text = " ".join(str(title or "").split())
    if not text:
        return ""
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        return text
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        return cut[: cut.rfind(" ")].rstrip(" .,;:·•–—|-/")
    return text


def _remove_injected_markers(text: str) -> str:
    """Drop ``|`` and square brackets (never valid in a long-form title)."""
    cleaned = str(text or "").replace("|", " ").replace("[", " ").replace("]", " ")
    return " ".join(cleaned.split())


def _strip_clickbait_suffix_safe(title: str) -> str:
    """Lazily reuse metadata_generator's clickbait-suffix stripper."""
    try:
        from pipeline.metadata_generator import _strip_clickbait_suffix
        return _strip_clickbait_suffix(title)
    except Exception:  # pragma: no cover - defensive (circular-import safety)
        return title


def _map_letters(text: str, fn) -> str:
    tokens = _LETTERS_RE.findall(text)
    total = len(tokens)
    state = [0]

    def repl(match: re.Match) -> str:
        index = state[0]
        state[0] += 1
        return fn(match.group(0), index, total)

    return _LETTERS_RE.sub(repl, text)


def _sentence_word(word: str, index: int, total: int) -> str:
    if word.upper() in KNOWN_ACRONYMS:
        return word.upper()
    if word.isupper():
        lower = word.lower()
        return lower[0].upper() + lower[1:] if index == 0 else lower
    # Internal capital → brand/camelCase (YouTube, iPhone) — preserve.
    if any(c.isupper() for c in word[1:]):
        return word
    lower = word.lower()
    if index == 0:
        return lower[0].upper() + lower[1:]
    if word[0].isupper() and lower not in _SENTENCE_STOPWORDS:
        return word[0].upper() + lower[1:]
    return lower


def _to_sentence_case(text: str) -> str:
    """Spanish sentence case: first letter + proper nouns + acronyms."""
    return _map_letters(text, _sentence_word)


def _title_word(word: str, index: int, total: int) -> str:
    if word.upper() in KNOWN_ACRONYMS:
        return word.upper()
    if any(c.isupper() for c in word[1:]) and not word.isupper():
        return word  # camelCase brand
    lower = word.lower()
    if index == 0 or index == total - 1:
        return lower[0].upper() + lower[1:]
    if lower in _TITLE_CASE_MINOR or len(lower) < 4:
        return lower
    return lower[0].upper() + lower[1:]


def _to_title_case(text: str) -> str:
    """AP-ish Title Case (principal words capitalised, short words lower)."""
    return _map_letters(text, _title_word)


def _to_one_word_caps(text: str) -> str:
    """Sentence case leaving ONE already-emphasised word uppercase."""
    emphasized = None
    for word in uppercase_words(text):
        if word.upper() not in KNOWN_ACRONYMS:
            emphasized = word
            break
    base = _to_sentence_case(text)
    if emphasized:
        pattern = re.compile(
            r"(?<![^\W\d_])" + re.escape(emphasized) + r"(?![^\W\d_])",
            re.IGNORECASE,
        )
        base = pattern.sub(emphasized.upper(), base, count=1)
    return base


def apply_caps_policy(title: str, config, *, truncate: bool = True) -> str:
    """Apply ``TITLE_CAPS_POLICY`` deterministically.

    Policies: ``sentence`` (default), ``title_case``, ``one_word_caps``.
    Always removes ``|``/``[``/``]``. When ``truncate`` is True (default,
    legacy behaviour) it also word-truncates to ``TITLE_MAX_CHARS``. The
    TitleEngine calls it with ``truncate=False`` so a candidate is either
    complete or rejected — never cut mid-phrase (W1 packaging).
    """
    policy = str(getattr(config, "TITLE_CAPS_POLICY", "sentence") or "sentence").lower()
    text = _remove_injected_markers(title)
    text = _strip_clickbait_suffix_safe(text)
    text = " ".join(text.split())
    if not text:
        return ""
    if policy == "title_case":
        text = _to_title_case(text)
    elif policy == "one_word_caps":
        text = _to_one_word_caps(text)
    else:
        text = _to_sentence_case(text)
    if not truncate:
        return text
    hard_max = int(getattr(config, "TITLE_MAX_CHARS", 100) or 100)
    return truncate_title_at_word(text, hard_max)


# ═══════════════════════════════════════════════════════════════════
# Deterministic fallback title
# ═══════════════════════════════════════════════════════════════════

def _parse_json_list(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    else:
        parsed = raw or []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if isinstance(x, (str, int, float)) and str(x).strip()]


def _channel_fallback_phrase(config) -> str:
    """Channel-specific closure for the deterministic fallback.

    Before W1 every channel converged on the same generic
    "la historia que cambió el caso" whenever validation rejected candidates,
    which amplified the "repetitive/template" signal the reach experiment is
    fighting. The phrase now derives from the channel narrative.
    """
    explicit = str(getattr(config, "TITLE_FALLBACK_PHRASE", "") or "").strip()
    if explicit:
        return explicit
    narrative = str(getattr(config, "CANAL_NARRATIVE_STYLE", "") or "").lower()
    if "medic" in narrative or "clinic" in narrative:
        return "la pregunta clínica que aún no tiene respuesta"
    if "arqueolog" in narrative or "civiliz" in narrative:
        return "el hallazgo que la historia aún no sabe explicar"
    if "superviven" in narrative or "expedic" in narrative:
        return "lo que ocurrió cuando ya no había vuelta atrás"
    if "asombro" in narrative or "sincron" in narrative:
        return "la coincidencia que nadie ha podido explicar"
    return "la historia que todavía no tiene explicación"


def deterministic_fallback_title(script: dict, config, keyword_plan=None) -> str:
    """Return a complete, grammatical fallback title within the hard budget.

    Never mutates via truncation: if the keyword+phrase form does not fit, the
    complete phrase alone is used; if even that does not fit, a short generic
    complete title is returned (W1 packaging).
    """
    script = script or {}
    keyword = ""
    if keyword_plan is not None:
        keyword = str(getattr(keyword_plan, "primary", "") or "").strip()
    if not keyword:
        keywords = _parse_json_list(script.get("keywords") or script.get("keywords_json"))
        keyword = keywords[0] if keywords else str(
            getattr(config, "SEO_PRIMARY_KEYWORD", "") or ""
        ).strip()

    phrase = _channel_fallback_phrase(config)
    hard_max = int(getattr(config, "TITLE_MAX_CHARS", 65) or 65)
    candidates = []
    if keyword:
        candidates.append(f"{keyword[:1].upper() + keyword[1:]}: {phrase}")
    candidates.append(phrase[:1].upper() + phrase[1:])
    for cand in candidates:
        if (len(cand) <= hard_max and is_complete_title(cand)[0]
                and not contains_banned_token(cand)):
            return cand
    return "Un caso sin explicación"


# ═══════════════════════════════════════════════════════════════════
# Rubric
# ═══════════════════════════════════════════════════════════════════

def _has_number_or_year(text: str) -> bool:
    return bool(re.search(r"\b\d+\b", text)) or bool(
        re.search(r"\b(?:1[0-9]{3}|20[0-9]{2})\b", text)
    )


def _proper_nouns(text: str) -> list[str]:
    out: list[str] = []
    for i, word in enumerate(text.split()):
        core = word.strip("¿?¡!.,;:()«»\"'")
        if not core or core.isupper():
            continue
        if i == 0 or not core[0].isupper():
            continue
        if normalize(core) in CONNECTOR_TAIL_WORDS:
            continue
        if any(c.islower() for c in core[1:]):
            out.append(core)
    return out


def _primary_keyword(script: dict, config) -> str:
    script = script or {}
    keywords = _parse_json_list(script.get("keywords") or script.get("keywords_json"))
    if keywords:
        return keywords[0]
    return str(getattr(config, "SEO_PRIMARY_KEYWORD", "") or "").strip()


def score_title(title: str, script: dict, config, keyword_plan=None) -> tuple[int, dict]:
    """Deterministic rubric (search-intent aware) plus penalties.

    Returns ``(final_score, breakdown)`` where ``breakdown`` contains each
    criterion, the penalty map, and the totals. ``keyword_plan`` (W2) adds the
    real search-demand dimensions ``search_intent`` and ``searchable_entity``.
    """
    text = " ".join(str(title or "").split())
    words = text.split()
    first_norm = normalize(words[0]).strip("¿?¡!.,;:()«»\"'") if words else ""
    norm = normalize(text)
    proper = _proper_nouns(text)
    has_fact = _has_number_or_year(text)

    # 1. Subject clarity — reject empty demonstratives ("Esto/Esta/Estos").
    if not text:
        subject = 0
    elif first_norm in _EMPTY_PRONOUNS:
        subject = 0
    elif len(words) >= 3:
        subject = 2
    else:
        subject = 1

    # 2. Primary keyword in the first three words.
    keyword = _primary_keyword(script, config)
    if not keyword:
        keyword_front = 1
    else:
        norm_kw = normalize(keyword)
        first3 = " ".join(norm.split()[:3])
        kw_tokens = [t for t in norm_kw.split() if len(t) >= 4]
        if norm_kw in first3 or any(t in first3.split() for t in kw_tokens):
            keyword_front = 2
        elif norm_kw in norm:
            keyword_front = 1
        else:
            keyword_front = 0

    # 2b. Search intent (W2) — the planned real query is present and front.
    plan_primary = ""
    if keyword_plan is not None:
        plan_primary = str(getattr(keyword_plan, "primary", "") or "").strip()
    if not plan_primary:
        search_intent = 1
    else:
        plan_norm = normalize(plan_primary)
        idx = norm.find(plan_norm)
        if idx != -1 and idx <= 50:
            search_intent = 3
        else:
            plan_tokens = {t for t in plan_norm.split() if len(t) >= 4}
            overlap = len(plan_tokens & set(norm.split())) / max(1, len(plan_tokens))
            search_intent = 2 if overlap >= 0.6 else (1 if overlap > 0 else 0)

    # 2c. Searchable entity — a proper noun / number / planned entity.
    plan_entities = []
    if keyword_plan is not None:
        plan_entities = [str(e) for e in (getattr(keyword_plan, "entities", []) or [])]
    if plan_entities and any(normalize(e) in norm for e in plan_entities):
        searchable_entity = 2
    elif has_fact or proper:
        searchable_entity = 1
    else:
        searchable_entity = 0

    # 3. Curiosity — real unknown / revelation / contradiction.
    if any(p in norm.split() for p in _EMPTY_PRONOUNS):
        curiosity = 0
    elif any(m in norm for m in _CURIOSITY_MARKERS):
        curiosity = 2
    elif text.rstrip().endswith("?"):
        curiosity = 1 if len(words) >= 4 else 0
    else:
        curiosity = 1

    # 4. Stakes — tension / consequence.
    if any(m in norm for m in _STAKES_STRONG):
        stakes = 2
    elif any(m in norm for m in _STAKES_MILD):
        stakes = 1
    else:
        stakes = 0

    # 5. Specificity — number / year / proper noun / place.
    if has_fact or proper:
        specificity = 2
    elif len(words) >= 5:
        specificity = 1
    else:
        specificity = 0

    # 6. Evidence — verifiable detail, not an empty adjective.
    if has_fact and proper:
        evidence = 2
    elif has_fact or proper:
        evidence = 1
    else:
        evidence = 0

    # 7. Thumbnail synergy — offers a concrete, non-redundant angle.
    if not text:
        thumbnail = 0
    elif first_norm in _EMPTY_PRONOUNS:
        thumbnail = 1
    elif has_fact or proper:
        thumbnail = 2
    else:
        thumbnail = 1

    criteria = {
        "subject_clarity": subject,
        "keyword_front": keyword_front,
        "search_intent": search_intent,
        "searchable_entity": searchable_entity,
        "curiosity": curiosity,
        "stakes": stakes,
        "specificity": specificity,
        "evidence": evidence,
        "thumbnail_synergy": thumbnail,
    }
    criteria_total = sum(criteria.values())

    # ── Deterministic penalties ──
    t_min = int(getattr(config, "TITLE_TARGET_MIN_CHARS", 45) or 45)
    t_max = int(getattr(config, "TITLE_TARGET_MAX_CHARS", 65) or 65)
    hard_max = int(getattr(config, "TITLE_MAX_CHARS", 65) or 65)
    band_max = min(t_max, hard_max)
    penalties: dict[str, int] = {}
    if len(text) < t_min or len(text) > band_max:
        penalties["length"] = -3
    if keyword_plan is not None and plan_primary and search_intent == 0:
        penalties["keyword_absent"] = -4
    # W4: suppress titles that clearly fall outside the channel niche.
    try:
        from pipeline.niche_guard import is_guard_enabled, is_on_niche
        if is_guard_enabled(config) and text and not is_on_niche(text, config):
            penalties["off_niche"] = -8
    except Exception:  # noqa: BLE001 — never break scoring
        pass
    if contains_banned_token(text):
        penalties["banned_token"] = -6
    if has_dangling_tail(text):
        penalties["dangling_tail"] = -4
    if "|" in text or "[" in text or "]" in text:
        penalties["injected_suffix"] = -4
    # Dic 2026: el gancho en mayúsculas es un recurso de CTR («NADIE salió
    # con vida»). Se permiten hasta DOS palabras en mayúsculas.
    if len(uppercase_words(text)) > 2:
        penalties["excessive_caps"] = -2
    if is_all_caps(text):
        penalties["all_caps"] = -5
    suffix_match = _CLICKBAIT_SUFFIX_RE.search(text)
    if suffix_match:
        suffix = suffix_match.group(0).lower()
        # (REAL)/(CASO REAL)/(DOCUMENTAL) se permiten cuando el caso es real
        # documentado: son el patrón de los títulos con mejor CTR histórico.
        allowed = "(real)" in suffix or "caso real" in suffix or "documental" in suffix
        if allowed and _is_documented_case(config, text):
            pass
        else:
            penalties["clickbait_suffix"] = -3
    # Language guard: avoid English titles on Spanish channels.
    try:
        from pipeline.title_language import is_title_language_ok
        if text and not is_title_language_ok(text, config):
            penalties["wrong_language"] = -8
    except Exception:  # noqa: BLE001 — never break scoring
        pass

    final = max(0, criteria_total + sum(penalties.values()))
    breakdown = dict(criteria)
    breakdown["criteria_total"] = criteria_total
    breakdown["penalties"] = penalties
    breakdown["total"] = final
    return final, breakdown


# ═══════════════════════════════════════════════════════════════════
# Prompt builders
# ═══════════════════════════════════════════════════════════════════

_CANDIDATE_SYSTEM = (
    "Eres un editor de títulos de documentales para YouTube en español. "
    "Escribes titulares concretos, creíbles y gramaticalmente perfectos. "
    "Nunca usas promesas vacías, ni frases cortadas, ni sufijos de credibilidad."
)

_CAPS_INSTRUCTIONS = {
    "sentence": "Frase normal en español: solo la primera letra y los nombres propios en mayúscula.",
    "title_case": "Title Case (cada palabra principal en mayúscula), como pide este canal.",
    "one_word_caps": "Frase normal con UNA sola palabra clave en MAYÚSCULAS para enfatizar.",
}


def _build_candidate_prompt(config, script: dict, source_content: dict, count: int,
                            keyword_plan=None) -> tuple[str, str]:
    name = getattr(config, "CANAL_DISPLAY_NAME", getattr(config, "CANAL_NAME", "canal"))
    style = getattr(config, "CANAL_NARRATIVE_STYLE", "documental")
    tone = str(getattr(config, "CANAL_TONE", ""))[:400]
    guide = str(getattr(config, "TITLE_STYLE_GUIDE", "") or "")
    formulas = getattr(config, "TITLE_FORMULAS", []) or []
    good = getattr(config, "TITLE_GOOD_EXAMPLES", []) or []
    bad = getattr(config, "TITLE_BAD_EXAMPLES", []) or []
    policy = str(getattr(config, "TITLE_CAPS_POLICY", "sentence") or "sentence").lower()
    t_min = int(getattr(config, "TITLE_TARGET_MIN_CHARS", 45) or 45)
    t_max = int(getattr(config, "TITLE_TARGET_MAX_CHARS", 70) or 70)
    hard_max = int(getattr(config, "TITLE_MAX_CHARS", 65) or 65)
    band_max = min(t_max, hard_max)

    guion = str(script.get("guion", "") or "")[:2500]
    keyword = _primary_keyword(script, config)
    source_title = ""
    if source_content:
        source_title = str(source_content.get("title", "") or "")
    if not keyword:
        keyword = source_title[:80]

    # W2: real search demand. The primary query must survive into the title.
    plan_primary = ""
    plan_secondary: list[str] = []
    if keyword_plan is not None:
        plan_primary = str(getattr(keyword_plan, "primary", "") or "").strip()
        plan_secondary = [str(s).strip() for s in (getattr(keyword_plan, "secondary", []) or []) if str(s).strip()]
        if plan_primary:
            keyword = plan_primary

    formulas_str = "\n".join(f"  - {f}" for f in formulas[:8]) or "  (sin fórmulas configuradas)"
    good_str = "\n".join(f"  - {g}" for g in good[:5]) or "  (sin ejemplos)"
    bad_str = "\n".join(f"  - {b}" for b in bad[:5]) or "  (sin ejemplos)"
    guide_str = guide or "(sin guía adicional para este canal)"

    plan_block = ""
    if plan_primary:
        plan_block = (
            "\nCONSULTA REAL DE BÚSQUEDA (prioridad SEO):\n"
            f"  - PRINCIPAL (debe aparecer tal cual o casi tal cual, en los primeros 50 caracteres): {plan_primary}\n"
        )
        if plan_secondary:
            plan_block += "  - SECUNDARIAS (úsalas si encajan con naturalidad): " + ", ".join(plan_secondary[:5]) + "\n"

    user = f"""CANAL: {name}
NICHO: {style}
TONO: {tone}

ESTILO DE TITULARES (guía del canal):
{guide_str}

FÓRMULAS VÁLIDAS (orientativas, no las copies literalmente):
{formulas_str}

BUENOS EJEMPLOS (imita el registro, no el tema):
{good_str}

MALOS EJEMPLOS (nunca hagas esto):
{bad_str}

TEMA / KEYWORD PRINCIPAL: {keyword or "(deducir del guion)"}
TÍTULO DE LA FUENTE (si existe): {source_title or "(sin fuente)"}
{plan_block}
GUION (fragmento):
{guion}

REGLAS OBLIGATORIAS:
- Devuelve exactamente {count} títulos DISTINTOS, en español.
- LÍMITE DURO: {band_max} caracteres. Cuenta los caracteres de cada título.
  Si no caben la premisa + el detalle + el desenlace, ELIMINA la parte final
  completa; NUNCA recortes una frase a la mitad ni dejes un conector o un
  verbo sin complemento al final. El gancho debe quedar en los primeros 40.
- Capitalización: {_CAPS_INSTRUCTIONS.get(policy, _CAPS_INSTRUCTIONS["sentence"])}
- Sin emojis. PROHIBIDOS los sufijos vacíos (IMPACTANTE), (REVELACIÓN), (SHOCK).
  PERMITIDOS si el vídeo documenta un caso real: (REAL), (CASO REAL), (DOCUMENTAL).
- Prohibido terminar en preposición, artículo, conector o verbo transitivo sin objeto.
- Prohibido usar '|' o '[' ']'.
- Permito hasta DOS palabras en MAYÚSCULAS para el gancho (p. ej. NADIE, REAL).
- Un número/cifra/nombre propio al frente cuando exista.
- Oculta la RESPUESTA, no el TEMA. ~70% hecho concreto (nombre, lugar, cifra, año)
  + 30% incógnita que el vídeo resuelve.
- Una sola idea por título. Sin promesas que el vídeo no cumpla.
- Curiosidad honesta: tensión, contradicción o consecuencia real. Power words
  permitidas: nadie, secreto, oculto, prohibido, verdad, desapareció, sin rastro.
  Prohibido: maldito, increíble, imposible, milagro, cura, superlativos sin dato.
- FÓRMULAS DE ALTO CTR (elige la que mejor encaje; el vídeo DEBE cumplir lo que
  la fórmula promete, es la frontera con el clickbait engañoso de YouTube):
  (1) cifra/plazo + duda: «9 años escondida: ¿por qué nadie la buscó?»;
  (2) contradicción: «El remedio que alivió el dolor y mató a 3 pacientes»;
  (3) pregunta imposible: «¿Qué vio el piloto 12 minutos antes de desaparecer?»;
  (4) objeto clave: «La caja que nadie abrió en 80 años»;
  (5) negación sorpresa: «No era un tumor: los médicos se equivocaron 7 años».
  Coloca la palabra clave al inicio (primeros 40 caracteres) y el hueco de
  curiosidad al final. El título y el texto de la miniatura se COMPLEMENTAN:
  nunca digas lo mismo en ambos.

Responde SOLO con JSON: {{"candidates": ["título 1", "título 2", ...]}}"""

    return _CANDIDATE_SYSTEM, user


# ═══════════════════════════════════════════════════════════════════
# TitleEngine
# ═══════════════════════════════════════════════════════════════════

class TitleEngine:
    """Generate, score and select the long-form title for a video script."""

    def __init__(self, config):
        self.config = config

    # ── Public API ────────────────────────────────────────────────

    def generate(
        self,
        script: dict,
        source_content: dict = None,
        use_llm: bool = True,
        keyword_plan=None,
    ) -> dict:
        """Return ``{selected_title, candidates, rationale}``.

        ``use_llm=False`` forces the deterministic fallback path (used by
        failure-recovery callers and tests). ``keyword_plan`` is an optional
        ``KeywordPlan`` (W2) carrying real search demand.

        Candidates are rendered **without truncation** and only complete,
        in-budget titles become eligible; an oversized/incomplete candidate is
        sent to a single compression pass or discarded. The selected title is
        never a mid-phrase cut (W1 packaging).
        """
        script = script or {}
        raw_candidates: list[tuple[str, str]] = []

        if use_llm:
            for title in self._llm_generate_candidates(
                script, source_content, keyword_plan=keyword_plan
            ):
                raw_candidates.append((title, "llm"))

        if not raw_candidates:
            raw_candidates = self._fallback_candidates(
                script, source_content, keyword_plan=keyword_plan
            )

        candidates = self._collect_candidates(raw_candidates, script, keyword_plan)

        # One compression pass for oversized/incomplete LLM candidates.
        if not candidates and use_llm:
            oversized = self._oversized_candidates(raw_candidates)
            if oversized:
                for title in self._compress_candidates(
                    oversized, script, keyword_plan=keyword_plan
                ):
                    raw_candidates.append((title, "compressed"))
                candidates = self._collect_candidates(raw_candidates, script, keyword_plan)

        if not candidates:
            fallback = deterministic_fallback_title(script, self.config, keyword_plan)
            score, breakdown = score_title(fallback, script, self.config, keyword_plan)
            candidates = [{
                "title": fallback,
                "rubric_score": score,
                "rubric_breakdown": breakdown,
                "source": "deterministic",
            }]

        best_index, rationale = self._llm_judge(
            candidates, script, self.config, use_llm=use_llm
        )
        chosen = candidates[best_index]
        selected_title = chosen["title"]  # already rendered, complete, in budget

        # Language safety net (blocking only when the operator enables it).
        try:
            from pipeline.title_language import is_title_language_ok
            if (selected_title
                    and not is_title_language_ok(selected_title, self.config)
                    and bool(getattr(self.config, "TITLE_LANGUAGE_GUARD_BLOCK", False))):
                localised = [
                    c for c in candidates
                    if is_title_language_ok(c["title"], self.config)
                ]
                if localised:
                    localised.sort(key=lambda c: -c["rubric_score"])
                    chosen = localised[0]
                    selected_title = chosen["title"]
                else:
                    selected_title = deterministic_fallback_title(
                        script, self.config, keyword_plan
                    )
                    chosen = {
                        "title": selected_title,
                        "rubric_score": 0,
                        "rubric_breakdown": {},
                        "source": "deterministic_language_fallback",
                    }
                rationale = (
                    "Título sustituido por el guardia de idioma "
                    "(se detectó inglés y el canal exige español)."
                )
        except Exception:  # noqa: BLE001
            pass

        # Final safety net: never ship a banned/incomplete/over-budget title.
        hard_max = int(getattr(self.config, "TITLE_MAX_CHARS", 65) or 65)
        if (not selected_title
                or contains_banned_token(selected_title)
                or not is_complete_title(selected_title)[0]
                or len(selected_title) > hard_max):
            clean = [
                c for c in candidates
                if not contains_banned_token(c["title"]) and is_complete_title(c["title"])[0]
            ]
            if clean:
                clean.sort(key=lambda c: (-c["rubric_score"], len(c["title"])))
                chosen = clean[0]
                selected_title = chosen["title"]
            else:
                selected_title = deterministic_fallback_title(script, self.config, keyword_plan)
                chosen = {
                    "title": selected_title,
                    "rubric_score": 0,
                    "rubric_breakdown": {},
                    "source": "deterministic",
                }
            if not rationale:
                rationale = "Selección determinista por descarte de candidatos inválidos."
                if chosen in candidates:
                    best_index = candidates.index(chosen)

        return {
            "selected_title": selected_title,
            "candidates": candidates,
            "rationale": rationale,
        }

    # ── Candidate rendering / integrity ───────────────────────────

    def _collect_candidates(
        self, raw_candidates: list[tuple[str, str]], script: dict, keyword_plan=None
    ) -> list[dict]:
        """Render candidates without truncation; keep only complete + in-budget."""
        hard_max = int(getattr(self.config, "TITLE_MAX_CHARS", 65) or 65)
        out: list[dict] = []
        seen: set[str] = set()
        for title, source in raw_candidates:
            rendered = apply_caps_policy(title, self.config, truncate=False)
            rendered = " ".join(rendered.split())
            if not rendered:
                continue
            key = normalize(rendered)
            if key in seen:
                continue
            seen.add(key)
            ok, _reason = is_complete_title(rendered)
            if not ok or len(rendered) > hard_max or contains_banned_token(rendered):
                continue
            score, breakdown = score_title(rendered, script, self.config, keyword_plan)
            out.append({
                "title": rendered,
                "rubric_score": score,
                "rubric_breakdown": breakdown,
                "source": source,
            })
        return out

    def _oversized_candidates(self, raw_candidates: list[tuple[str, str]]) -> list[str]:
        """Candidates that fail only because of length/completeness."""
        hard_max = int(getattr(self.config, "TITLE_MAX_CHARS", 65) or 65)
        out: list[str] = []
        seen: set[str] = set()
        for title, _source in raw_candidates:
            rendered = apply_caps_policy(title, self.config, truncate=False)
            rendered = " ".join(rendered.split())
            if not rendered or len(rendered) > hard_max * 2:
                continue
            ok, _reason = is_complete_title(rendered)
            if len(rendered) <= hard_max and ok:
                continue
            key = normalize(rendered)
            if key in seen:
                continue
            seen.add(key)
            out.append(rendered)
        return out[:6]

    def _compress_candidates(
        self, titles: list[str], script: dict, keyword_plan=None
    ) -> list[str]:
        """Single LLM pass: rewrite each title to fit the budget, staying complete."""
        try:
            from config.llm_client import create_llm_client
            from config.llm_helpers import llm_json_call
            from config.settings import LLM_MODEL_CREATIVE
        except Exception as exc:  # pragma: no cover - import safety
            logger.warning("TitleEngine: LLM imports unavailable for compression: %s", exc)
            return []

        hard_max = int(getattr(self.config, "TITLE_MAX_CHARS", 65) or 65)
        keyword = ""
        if keyword_plan is not None:
            keyword = str(getattr(keyword_plan, "primary", "") or "")
        if not keyword:
            keyword = _primary_keyword(script, self.config)

        listing = "\n".join(f"- {t}" for t in titles)
        user = f"""Comprime cada titular para que quepa en {hard_max} caracteres MÁXIMO, sin cortar ninguna frase por la mitad.

CONSULTA PRINCIPAL A CONSERVAR (si existe): {keyword or "(ninguna)"}

TITULARES A COMPRIMIR:
{listing}

REGLAS:
- Conserva la consulta principal y el dato concreto (cifra/nombre/lugar) si existe.
- Elimina la parte MENOS importante (normalmente la cláusula final), nunca palabras sueltas.
- Gramática COMPLETA: prohibido terminar en conector (de, la, que, y...) o en verbo sin complemento.
- Sin emojis, sin sufijos tipo (REAL)/(IMPACTANTE), sin '|' ni corchetes.
- Devuelve exactamente {len(titles)} títulos, uno por línea de entrada.

Responde SOLO con JSON: {{"candidates": ["título 1", ...]}}"""

        try:
            client = create_llm_client(enable_thinking=False, timeout=60.0, max_retries=1)
            result = llm_json_call(
                client,
                max_retries=1,
                retry_delay=1.0,
                model=LLM_MODEL_CREATIVE,
                messages=[
                    {"role": "system", "content": "Eres un editor de titulares de YouTube en español. Comprimes sin romper la gramática."},
                    {"role": "user", "content": user},
                ],
                temperature=0.4,
                max_tokens=500,
            )
        except Exception as exc:
            logger.warning("TitleEngine: compression call failed: %s", exc)
            return []

        if not isinstance(result, dict):
            return []
        raw = result.get("candidates") or result.get("titles") or []
        if isinstance(raw, str):
            raw = _parse_json_list(raw)
        if not isinstance(raw, list):
            return []
        return [str(t).strip() for t in raw if str(t).strip()]

    # ── Candidate generation ──────────────────────────────────────

    def _llm_generate_candidates(self, script: dict, source_content: dict,
                                 keyword_plan=None) -> list[str]:
        try:
            from config.llm_client import create_llm_client
            from config.llm_helpers import llm_json_call
            from config.settings import LLM_MODEL_CREATIVE
        except Exception as exc:  # pragma: no cover - import safety
            logger.warning("TitleEngine: LLM imports unavailable: %s", exc)
            return []

        count = int(getattr(self.config, "TITLE_CANDIDATE_COUNT", 5) or 5)
        system, user = _build_candidate_prompt(
            self.config, script, source_content, count, keyword_plan=keyword_plan
        )
        try:
            client = create_llm_client(enable_thinking=False, timeout=90.0, max_retries=2)
            result = llm_json_call(
                client,
                max_retries=2,
                retry_delay=1.0,
                model=LLM_MODEL_CREATIVE,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.9,
                max_tokens=700,
            )
        except Exception as exc:
            logger.warning("TitleEngine: candidate LLM call failed: %s", exc)
            return []

        if not isinstance(result, dict):
            return []
        raw = result.get("candidates") or result.get("titles") or []
        if isinstance(raw, str):
            raw = _parse_json_list(raw)
        if not isinstance(raw, list):
            return []
        return [str(t).strip() for t in raw if str(t).strip()][:count]

    def _fallback_candidates(
        self, script: dict, source_content: dict, keyword_plan=None
    ) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for title in _parse_json_list(script.get("titulo_options"))[:8]:
            out.append((title, "script"))
        selected = script.get("titulo_selected") or script.get("selected_title")
        if selected:
            out.append((str(selected), "script"))
        if source_content:
            source_title = source_content.get("title")
            if source_title:
                out.append((str(source_title), "source"))
        out.append((deterministic_fallback_title(script, self.config, keyword_plan), "deterministic"))
        return out

    # ── Judge ─────────────────────────────────────────────────────

    def _deterministic_best(self, candidates: list[dict]) -> int:
        t_min = int(getattr(self.config, "TITLE_TARGET_MIN_CHARS", 45) or 45)
        t_max = int(getattr(self.config, "TITLE_TARGET_MAX_CHARS", 70) or 70)
        hard_max = int(getattr(self.config, "TITLE_MAX_CHARS", 100) or 100)
        center = (t_min + min(t_max, hard_max)) / 2.0

        def key(item: tuple[int, dict]):
            index, cand = item
            return (-cand["rubric_score"], abs(len(cand["title"]) - center), index)

        return min(enumerate(candidates), key=key)[0]

    def _llm_judge(
        self,
        candidates: list[dict],
        script: dict,
        config,
        use_llm: bool = True,
    ) -> tuple[int, str]:
        if not use_llm or len(candidates) < 2:
            best = self._deterministic_best(candidates)
            return best, self._fallback_rationale(candidates, best)

        try:
            from config.llm_client import create_llm_client
            from config.llm_helpers import llm_json_call
            from config.settings import LLM_MODEL_CREATIVE

            listing = []
            for i, cand in enumerate(candidates):
                listing.append(
                    f'[{i}] "{cand["title"]}" (rubric {cand["rubric_score"]}/14)'
                )
            listing_str = "\n".join(listing)
            keyword = _primary_keyword(script, config)
            user = (
                f"TEMA: {keyword or '(deducir)'}\n\n"
                f"CANDIDATOS:\n{listing_str}\n\n"
                "Elige el mejor título para maximizar clics SIN prometer más de lo "
                "que el vídeo entrega. Prioriza claridad + incógnita real + detalle "
                "concreto. Descarta promesas vacías, frases cortadas y exceso de "
                'mayúsculas. Responde SOLO JSON: {"best_index": <int>, '
                '"rationale": "<motivo breve en español>"}'
            )
            client = create_llm_client(enable_thinking=False, timeout=60.0, max_retries=2)
            result = llm_json_call(
                client,
                max_retries=2,
                retry_delay=1.0,
                model=LLM_MODEL_CREATIVE,
                messages=[
                    {"role": "system", "content": "Eres un editor jefe de YouTube. Eliges el mejor titular."},
                    {"role": "user", "content": user},
                ],
                temperature=0.3,
                max_tokens=250,
            )
            if isinstance(result, dict):
                index = result.get("best_index")
                if isinstance(index, str) and index.strip().isdigit():
                    index = int(index.strip())
                if isinstance(index, int) and 0 <= index < len(candidates):
                    rationale = str(result.get("rationale", "") or "").strip()
                    return index, rationale or self._fallback_rationale(candidates, index)
        except Exception as exc:
            logger.warning("TitleEngine: judge LLM call failed: %s", exc)

        best = self._deterministic_best(candidates)
        return best, self._fallback_rationale(candidates, best)

    @staticmethod
    def _fallback_rationale(candidates: list[dict], index: int) -> str:
        if not candidates or not (0 <= index < len(candidates)):
            return "Selección determinista."
        cand = candidates[index]
        return (
            f"Selección determinista: mayor rubric ({cand['rubric_score']}/14) "
            f"con longitud más cercana al centro de la banda objetivo."
        )
