"""P03.1 — per-subscene visual queries for the long-form pipeline.

The legacy enrichment produces ``search_query_en`` once per narrative block.
Semantic segmentation (P02) can split a block into several subscenes, so all
children inherit the same block query.  This module derives **one query per
final fragment** from that fragment's own narration, using the project's
existing LLM client through the caller-provided ``llm_call`` callable.

Scope / safety:

* Long-form only.  Nothing in the shorts pipeline imports this module.
* **OFF by default**: ``build_fragment_queries(enabled=False)`` returns the
  inherited block query verbatim, exactly like the legacy path.
* It only **produces queries**.  It never mutates scenes, narration, audio,
  TTS, subtitles, providers or publication state.
* No new provider/client is introduced: the caller passes the LLM callable
  (the orchestrator reuses ``ScriptGenerator._call_with_failover``).
* Failures (exception, unparsable payload, wrong cardinality/ids, invalid
  query) degrade to the inherited block query and then to a deterministic
  local variant.  A fragment is never left without a valid alternative.

Integration (P03.2): the orchestrator stores the result on each scene as
``fragment_query`` / ``fragment_query_source``.  ``MediaFetcher`` prioritizes
the valid ``llm`` query in ``_build_query_pool`` (and ``fetch_for_block``),
then falls back to the unchanged legacy pool.  Queries from a P03.1 fallback
are ignored so the legacy output stays byte-equivalent.

P03.3 adds :func:`select_fragment_query` for scenes that declare several
candidates.  Selection stays deterministic (first valid ``llm`` candidate in
declared order) and the provider/benchmark harness lives in
``fragment_query_benchmark`` (opt-in, injected callables, no real calls here).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from pipeline.cinematic_staging import fit_query
from pipeline.era_terms import anachronism_hits, era_anchor
from pipeline.json_repair import parse_json_lenient

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 8
DEFAULT_MAX_QUERY_CHARS = 100
MAX_CONTEXT_CHARS = 600
MAX_ERROR_DETAILS = 20

SOURCE_LLM = "llm"
SOURCE_INHERITED = "inherited"
SOURCE_DETERMINISTIC = "deterministic"

_FRAGMENT_ID_KEYS = ("fragment_id", "media_request_id", "id")
_LOCAL_TEXT_KEYS = ("fragment_text", "texto", "narrative_fragment", "text", "narration")
_INHERITED_QUERY_KEYS = ("search_query_en", "search_context", "query_context")
_PARENT_ID_KEYS = ("parent_block_id", "asset_idx", "block_idx")
_FRAGMENT_QUERY_CANDIDATE_KEYS = (
    "fragment_query_candidates",
    "fragment_queries",
    "query_candidates",
)
_FRAGMENT_QUERY_SOURCE_KEYS = ("fragment_query_source", "query_source", "source")
_FRAGMENT_QUERY_VALUE_KEYS = (
    "query",
    "fragment_query",
    "search_query_en",
    "search_query",
    "text",
)

# Separators that would break provider-side query concatenation.
_INVALID_SEPARATORS = re.compile(r"[|;`{}<>]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

_SPANISH_CHARS = re.compile(r"[áéíóúüñ¿¡]", re.IGNORECASE)
_SPANISH_WORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del",
    "que", "en", "con", "por", "para", "como", "su", "sus", "al", "se",
    "es", "son", "fue", "fueron", "era", "eran", "desde", "entre", "sobre",
    "cuando", "donde", "muy", "mas", "más", "pero", "sin", "tras", "hasta",
    "este", "esta", "estos", "estas", "ese", "esa", "esos", "esas",
})
_SPANISH_SUFFIXES = (
    "ando", "iendo", "ación", "acion", "ición", "icion",
    "mente", "ades", "aban", "aron", "ieron",
)

_NON_CONTENT_WORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "on", "at", "to", "for",
    "with", "from", "by", "as", "is", "are", "was", "were", "be", "been",
    "el", "la", "los", "las", "un", "una", "de", "del", "que", "en", "con",
    "por", "para", "como", "su", "sus", "al", "se", "es", "son", "fue",
})

_SYSTEM_PROMPT = """You are a visual research assistant for a documentary video.

You receive final narration subscenes (fragments) and must write ONE stock
search query in ENGLISH for each fragment.  Return ONLY JSON.

HARD RULES:
1. Exactly one query per fragment id. Use the SAME fragment ids, no extras,
   no missing ids, no duplicates.
2. The query must describe what THIS fragment narrates: its own subject,
   action, place and objects. Do not reuse the parent block query unless the
   fragment really says the same thing.
3. Use the parent block text and the previous/next fragment only to resolve
   pronouns and ambiguous references. NEVER invent people, objects, places,
   technologies or events that are not in the narration or ThemeContext.
4. The ThemeContext is a secondary anchor (era, genre, motifs, restrictions).
   It must never replace the fragment's narrative subject.
5. NEVER introduce anachronisms. If the era is historical, do not use modern
   objects or infrastructure (cars, drones, city skylines, modern buildings,
   electric lights, screens, etc.).
6. NEVER include any element listed in "forbidden_elements".
7. The query must be a single line of plain English, between 5 and 10 concrete
   visual keywords, at most {max_chars} characters.
8. Do not add explanations, markdown or comments. JSON only.

Response schema:
{{"queries": [{{"fragment_id": "<id>", "query": "<english keywords>"}}]}}
"""


@dataclass(frozen=True)
class FragmentQuery:
    """One visual query produced for one final long-form subscene."""

    fragment_id: str
    query: str
    source: str = SOURCE_INHERITED
    parent_block_id: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "fragment_id": self.fragment_id,
            "query": self.query,
            "source": self.source,
            "parent_block_id": self.parent_block_id,
            "error": self.error,
        }


@dataclass(frozen=True)
class FragmentQueryCandidate:
    """One declarative query candidate found on a final scene.

    ``source`` is normalised lowercase (``llm`` / ``inherited`` /
    ``deterministic`` / empty).  ``index`` is the original discovery order and
    is used only for deterministic tie-breaking.
    """

    query: str
    source: str = ""
    index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "source": self.source,
            "index": int(self.index),
        }


@dataclass
class FragmentQueryStats:
    """Structured counters for one ``build_fragment_queries`` invocation.

    ``usage`` is exactly what the LLM client reported.  It is ``"unknown"``
    when the client exposes no usage data: this module never invents costs or
    token numbers.
    """

    enabled: bool = False
    batches: int = 0
    llm_calls: int = 0
    errors: int = 0
    fallbacks: int = 0
    llm_queries: int = 0
    invalid_queries: int = 0
    inherited_fallbacks: int = 0
    deterministic_fallbacks: int = 0
    # Herencias descartadas por ser el título del vídeo o una query en español
    invalid_inherited: int = 0
    usage: Any = "unknown"
    errors_detail: list[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        self.errors += 1
        if len(self.errors_detail) < MAX_ERROR_DETAILS:
            self.errors_detail.append(str(message)[:300])

    def record_usage(self, usage: Any) -> None:
        normalised = _normalise_usage(usage)
        if not normalised:
            return
        if not isinstance(self.usage, dict):
            self.usage = {}
        for key, value in normalised.items():
            current = self.usage.get(key)
            if isinstance(value, (int, float)) and isinstance(current, (int, float)):
                self.usage[key] = current + value
            elif key not in self.usage:
                self.usage[key] = value

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "batches": int(self.batches),
            "llm_calls": int(self.llm_calls),
            "errors": int(self.errors),
            "fallbacks": int(self.fallbacks),
            "llm_queries": int(self.llm_queries),
            "invalid_queries": int(self.invalid_queries),
            "inherited_fallbacks": int(self.inherited_fallbacks),
            "deterministic_fallbacks": int(self.deterministic_fallbacks),
            "usage": self.usage if isinstance(self.usage, dict) else "unknown",
            "errors_detail": list(self.errors_detail),
        }


@dataclass
class _FragmentInput:
    fragment_id: str
    parent_block_id: str
    local_text: str
    inherited_query: str
    block_text: str = ""
    previous_text: str = ""
    next_text: str = ""
    # Título del vídeo: nunca puede ser la query visual de una escena.
    video_title: str = ""


class _BatchResponseError(ValueError):
    """Raised when a batch response cannot be matched to its fragments."""


# ── Small normalisation helpers ─────────────────────────────────


def _field(source: Any, *names: str, default: Any = None) -> Any:
    if source is None:
        return default
    for name in names:
        if isinstance(source, Mapping):
            if name in source:
                return source[name]
            # tolerate uppercase/legacy dict keys
            for key, value in source.items():
                if str(key).lower() == str(name).lower():
                    return value
        else:
            if hasattr(source, name):
                return getattr(source, name)
    return default


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if str(item).strip())
    return str(value).strip()


def _scene_local_text(scene: Mapping[str, Any]) -> str:
    for key in _LOCAL_TEXT_KEYS:
        text = _as_text(scene.get(key))
        if text:
            return text
    return ""


def _scene_inherited_query(scene: Mapping[str, Any]) -> str:
    """Return the legacy block query verbatim (no trimming/normalisation)."""

    for key in _INHERITED_QUERY_KEYS:
        value = scene.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return ""


def _scene_fragment_id(scene: Mapping[str, Any], index: int) -> str:
    for key in _FRAGMENT_ID_KEYS:
        value = scene.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return str(index)


def _scene_parent_id(scene: Mapping[str, Any], index: int) -> str:
    for key in _PARENT_ID_KEYS:
        value = scene.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return f"scene_{index}"


def _excerpt(text: str, limit: int = MAX_CONTEXT_CHARS) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:")


def _context_lookup(narrative_context: Any) -> dict[str, str]:
    """Build ``parent_block_id -> block text`` from the caller's context.

    Accepted shapes (all optional): a list of block dicts, a mapping
    ``id -> block`` / ``id -> text``, or a mapping with a ``blocks`` key.
    Unknown shapes are ignored (fail-open, no invented text).
    """

    lookup: dict[str, str] = {}
    source = narrative_context
    if isinstance(source, Mapping) and isinstance(source.get("blocks"), (list, tuple)):
        source = source.get("blocks")
    if not source:
        return lookup
    if isinstance(source, Mapping):
        items: Iterable[tuple[Any, Any]] = source.items()
    elif isinstance(source, (list, tuple)):
        items = enumerate(source)
    else:
        return lookup

    for key, item in items:
        if isinstance(item, Mapping):
            text = _scene_local_text(item)
            parent = _scene_parent_id(item, int(key) if str(key).isdigit() else 0)
            if text:
                lookup[str(key)] = text
                lookup[parent] = text
        else:
            text = _as_text(item)
            if text:
                lookup[str(key)] = text
    return lookup


def _context_query_lookup(narrative_context: Any) -> dict[str, str]:
    """Build ``parent_block_id -> inherited search_query_en`` if available."""

    lookup: dict[str, str] = {}
    source = narrative_context
    if isinstance(source, Mapping) and isinstance(source.get("blocks"), (list, tuple)):
        source = source.get("blocks")
    if not source:
        return lookup
    if isinstance(source, Mapping):
        items: Iterable[tuple[Any, Any]] = source.items()
    elif isinstance(source, (list, tuple)):
        items = enumerate(source)
    else:
        return lookup

    for key, item in items:
        if not isinstance(item, Mapping):
            continue
        query = _scene_inherited_query(item)
        if not query:
            continue
        parent = _scene_parent_id(item, int(key) if str(key).isdigit() else 0)
        lookup[str(key)] = query
        lookup[parent] = query
    return lookup


def _build_fragment_inputs(
    scenes: Sequence[Any],
    narrative_context: Any,
) -> list[_FragmentInput]:
    lookup = _context_lookup(narrative_context)
    query_lookup = _context_query_lookup(narrative_context)
    video_title = ""
    if isinstance(narrative_context, Mapping):
        video_title = _as_text(
            narrative_context.get("title")
            or narrative_context.get("video_title")
            or narrative_context.get("titulo")
        )
    locals_: list[str] = []
    parents: list[str] = []
    inputs: list[_FragmentInput] = []

    for index, raw_scene in enumerate(scenes):
        scene = raw_scene if isinstance(raw_scene, Mapping) else {}
        text = _scene_local_text(scene)
        parent = _scene_parent_id(scene, index)
        locals_.append(text)
        parents.append(parent)
        inputs.append(
            _FragmentInput(
                fragment_id=_scene_fragment_id(scene, index),
                parent_block_id=parent,
                local_text=text,
                inherited_query=(
                    _scene_inherited_query(scene)
                    or query_lookup.get(parent, "")
                ),
                video_title=video_title,
            )
        )

    # Parent block text: explicit context wins; otherwise the concatenation
    # of its fragments is exactly the legacy block narration.
    joined: dict[str, list[str]] = {}
    for parent, text in zip(parents, locals_):
        if text:
            joined.setdefault(parent, []).append(text)

    for index, item in enumerate(inputs):
        block = lookup.get(item.parent_block_id) or " ".join(
            joined.get(item.parent_block_id, ())
        )
        item.block_text = _excerpt(block)
        item.previous_text = _excerpt(locals_[index - 1]) if index > 0 else ""
        item.next_text = (
            _excerpt(locals_[index + 1]) if index + 1 < len(locals_) else ""
        )
    return inputs


def _normalise_usage(usage: Any) -> dict[str, Any] | None:
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        flat = {
            str(key): value
            for key, value in usage.items()
            if isinstance(value, (int, float, str, bool))
        }
        return flat or None
    for method in ("model_dump", "dict", "to_dict"):
        func = getattr(usage, method, None)
        if callable(func):
            try:
                dumped = func()
            except Exception:  # noqa: BLE001 - optional introspection only
                dumped = None
            if isinstance(dumped, Mapping):
                return _normalise_usage(dumped)
    flat = {}
    for attr in (
        "prompt_tokens", "completion_tokens", "total_tokens",
        "input_tokens", "output_tokens",
    ):
        value = getattr(usage, attr, None)
        if isinstance(value, (int, float)):
            flat[attr] = value
    return flat or None


# ── Theme and validation helpers ────────────────────────────────


def _theme_payload(theme_context: Any) -> dict[str, Any]:
    if theme_context is None:
        return {}
    payload: dict[str, Any] = {}
    for name in (
        "era", "era_decade", "genre", "primary_subject", "visual_style",
        "mood", "lighting", "composition",
    ):
        value = _as_text(_field(theme_context, name))
        if value:
            payload[name] = value
    for name in ("key_motifs", "forbidden_elements", "theme_keywords_en"):
        value = _field(theme_context, name) or []
        if isinstance(value, (list, tuple)):
            payload[name] = [str(item).strip() for item in value if str(item).strip()]
        else:
            text = _as_text(value)
            payload[name] = [text] if text else []
    return payload


def _theme_era(theme_context: Any) -> tuple[str, str]:
    return (
        _as_text(_field(theme_context, "era_decade")),
        _as_text(_field(theme_context, "era")),
    )


def _theme_forbidden(theme_context: Any) -> list[str]:
    raw = _field(theme_context, "forbidden_elements") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(item).strip() for item in raw if str(item).strip()]


def _looks_english(text: str) -> bool:
    """Conservative heuristic: reject obvious Spanish narration.

    Stock queries are keyword lists, so an English query can have no English
    function words at all ("merchant weighing gold scale").  We therefore only
    reject clear Spanish signals (accents/ñ, Spanish function words or Spanish
    morphology) instead of requiring an English stopword.
    """

    if _SPANISH_CHARS.search(text):
        return False
    tokens = re.findall(r"[a-z]+", str(text or "").lower())
    if not tokens:
        return False
    if any(token in _SPANISH_WORDS for token in tokens):
        return False
    if any(token.endswith(_SPANISH_SUFFIXES) for token in tokens):
        return False
    return True


def _forbidden_in_query(query: str, theme_context: Any) -> str | None:
    lowered = str(query or "").lower()
    for forbidden in _theme_forbidden(theme_context):
        term = forbidden.lower()
        if not term:
            continue
        if re.search(r"\b" + re.escape(term) + r"\b", lowered):
            return forbidden
    return None


def validate_fragment_query(
    query: Any,
    *,
    max_chars: int = DEFAULT_MAX_QUERY_CHARS,
    theme_context: Any = None,
) -> str | None:
    """Return an error code when ``query`` is not a valid fragment query.

    ``None`` means valid.  The codes are stable and used only for structured
    logging/statistics.
    """

    if not isinstance(query, str):
        return "not_a_string"
    text = query.strip()
    if not text:
        return "empty"
    if "\n" in query or "\r" in query or "\t" in query:
        return "multiline"
    if _CONTROL_CHARS.search(query):
        return "control_chars"
    if _INVALID_SEPARATORS.search(text):
        return "invalid_separator"
    if len(text) > max(1, int(max_chars)):
        return "too_long"
    if not _looks_english(text):
        return "not_english"
    forbidden = _forbidden_in_query(text, theme_context)
    if forbidden:
        return f"forbidden_element:{forbidden}"
    era_decade, era = _theme_era(theme_context)
    try:
        anchor = era_anchor(era_decade, era)
    except Exception:  # noqa: BLE001 - helper is defensive
        anchor = None
    if anchor and anachronism_hits(text):
        return "anachronism"
    return None


def _normalise_query_value(value: Any) -> str:
    """Minimal query normalisation shared by P03.2/P03.3 selection."""

    return re.sub(r"\s+", " ", str(value or "")).strip()


def inherited_query_for_scene(scene: Any) -> str:
    """Return the scene's legacy inherited query (search_query_en/context)."""

    if not isinstance(scene, Mapping):
        return ""
    return _scene_inherited_query(scene)


def _candidate_query_value(item: Any) -> str:
    if isinstance(item, Mapping):
        for key in _FRAGMENT_QUERY_VALUE_KEYS:
            if key in item:
                value = item.get(key)
                if value is not None:
                    return _normalise_query_value(value)
        return ""
    return _normalise_query_value(item)


def _candidate_source_value(item: Any, scene_source: str) -> str:
    raw: Any = None
    if isinstance(item, Mapping):
        for key in _FRAGMENT_QUERY_SOURCE_KEYS:
            if key in item and item.get(key) is not None:
                raw = item.get(key)
                break
    if raw is None:
        raw = scene_source
    return _normalise_query_value(raw).lower()


def _scene_query_source(scene: Mapping[str, Any]) -> str:
    for key in ("fragment_query_source", "query_source"):
        value = scene.get(key)
        if value is not None and str(value).strip():
            return _normalise_query_value(value).lower()
    return ""


def collect_fragment_query_candidates(scene: Any) -> list[FragmentQueryCandidate]:
    """Collect all declarative fragment-query candidates from a scene.

    Discovery order is deterministic and preserves the P03.2 precedence:

    1. the single ``fragment_query`` field;
    2. ``fragment_query_candidates``;
    3. ``fragment_queries``;
    4. ``query_candidates``.

    Each container may be a string, a candidate mapping or a list/tuple of
    those.  Exact duplicate ``(query, source)`` pairs are removed preserving
    the first appearance.  No query is validated here; selection does that.
    """

    if not isinstance(scene, Mapping):
        return []

    scene_source = _scene_query_source(scene)
    raw_items: list[Any] = []

    single = scene.get("fragment_query")
    if single is not None:
        if isinstance(single, (list, tuple)):
            raw_items.extend(single)
        else:
            raw_items.append(single)

    for key in _FRAGMENT_QUERY_CANDIDATE_KEYS:
        value = scene.get(key)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            raw_items.extend(value)
        elif isinstance(value, Mapping):
            # A candidate object, or a deterministic ``id -> query`` mapping.
            if any(name in value for name in _FRAGMENT_QUERY_VALUE_KEYS):
                raw_items.append(value)
            else:
                raw_items.extend(value.values())
        else:
            raw_items.append(value)

    candidates: list[FragmentQueryCandidate] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(raw_items):
        query = _candidate_query_value(item)
        if not query:
            continue
        source = _candidate_source_value(item, scene_source)
        key = (query, source)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            FragmentQueryCandidate(
                query=query,
                source=source,
                index=index,
            )
        )
    return candidates


def select_fragment_query(
    scene: Any,
    theme_context: Any = None,
    *,
    enabled: bool = False,
    max_chars: int = DEFAULT_MAX_QUERY_CHARS,
) -> FragmentQuery | None:
    """Deterministically select one valid ``llm`` fragment query.

    Selection rules (P03.3, preserving P03.2):

    * ``enabled=False`` (default) never selects anything;
    * only candidates whose source is ``llm`` (or absent, for P03.2
      compatibility) are eligible;
    * every candidate must pass :func:`validate_fragment_query`;
    * the first eligible candidate in discovery order wins
      (``fragment_query`` → candidate list order).

    Returns ``None`` when no eligible/valid candidate exists, so callers can
    fall back to the unchanged P03.2/legacy behavior.
    """

    if not enabled or not isinstance(scene, Mapping):
        return None

    parent_block_id = _scene_parent_id(scene, 0)
    fragment_id = _scene_fragment_id(scene, 0)
    limit = max(1, int(max_chars or DEFAULT_MAX_QUERY_CHARS))

    for candidate in collect_fragment_query_candidates(scene):
        if candidate.source and candidate.source != SOURCE_LLM:
            continue
        error = validate_fragment_query(
            candidate.query, max_chars=limit, theme_context=theme_context,
        )
        if error:
            continue
        return FragmentQuery(
            fragment_id=fragment_id,
            query=candidate.query,
            source=SOURCE_LLM,
            parent_block_id=parent_block_id,
        )
    return None


def _clean_inherited(query: str) -> str:
    text = str(query or "")
    text = re.sub(r"\s+", " ", text.replace("\n", " ").replace("\r", " ").replace("\t", " "))
    return text.strip()


_ES_QUERY_STOPWORDS = frozenset("""
    el la los las un una unos unas de del al y o pero que en con por para se su
    sus le les lo como mas muy sin sobre entre cuando donde porque aunque tras
    desde hasta este esta estos estas ese esa esos esas no ni ya tambien solo
    mas
""".split())


def _looks_spanish(text: str) -> bool:
    """True when the query looks Spanish (useless for EN stock providers)."""
    words = re.findall(r"[a-záéíóúñü]+", str(text or "").lower())
    if not words:
        return True
    hits = sum(1 for w in words if w in _ES_QUERY_STOPWORDS)
    accent = any(ch in "áéíóúñ¿¡" for ch in str(text or "").lower())
    return accent or (len(words) >= 3 and hits / len(words) >= 0.34)


def _is_title_like(query: str, video_title: str) -> bool:
    """True when the query is the video title (or very close to it).

    El etiquetado fallido ponía el TÍTULO del vídeo como ``search_query_en``;
    todas las escenas heredaban esa consulta y acababan con assets que no
    tenían nada que ver con lo narrado (40-95 % de las escenas medidas).
    """
    q = str(query or "").strip().lower()
    t = str(video_title or "").strip().lower()
    if not q:
        return True
    if t and q == t:
        return True
    if t:
        qw = set(re.findall(r"\w+", q))
        tw = set(re.findall(r"\w+", t))
        if tw and len(qw & tw) / len(tw) >= 0.6:
            return True
    return False


def _deterministic_query(
    item: _FragmentInput,
    theme_context: Any,
    *,
    max_chars: int,
) -> str:
    """No-LLM, no-network query from local text + ThemeContext."""

    pieces: list[str] = []

    def add(value: str) -> None:
        token = str(value or "").strip(" ,.;:-")
        if not token or token in pieces:
            return
        if _forbidden_in_query(token, theme_context):
            return
        pieces.append(token)

    for token in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]+", item.local_text):
        lowered = token.lower()
        if len(token) < 3 or lowered in _NON_CONTENT_WORDS:
            continue
        add(token)

    payload = _theme_payload(theme_context)
    for keyword in payload.get("theme_keywords_en", [])[:2]:
        add(keyword)
    era_decade, era = _theme_era(theme_context)
    try:
        anchor = era_anchor(era_decade, era)
    except Exception:  # noqa: BLE001
        anchor = None
    if anchor:
        add(anchor)
    add(payload.get("primary_subject", ""))

    if not pieces:
        pieces = ["documentary", "scene"]

    # Keep only the first complete words that fit the provider limit.
    query = fit_query(" ".join(pieces), max_chars)
    if not query:
        query = fit_query("documentary scene", max_chars) or "documentary scene"
    return query


def _fallback_query(
    item: _FragmentInput,
    theme_context: Any,
    stats: FragmentQueryStats,
    *,
    max_chars: int,
    error: str,
) -> FragmentQuery:
    stats.fallbacks += 1

    inherited = _clean_inherited(item.inherited_query)
    if inherited and _looks_spanish(inherited):
        stats.invalid_inherited += 1
        inherited = ""
    if inherited and _is_title_like(inherited, item.video_title):
        stats.invalid_inherited += 1
        inherited = ""
    if inherited:
        fitted = fit_query(inherited, max_chars)
        if fitted:
            stats.inherited_fallbacks += 1
            return FragmentQuery(
                fragment_id=item.fragment_id,
                query=fitted,
                source=SOURCE_INHERITED,
                parent_block_id=item.parent_block_id,
                error=error,
            )

    deterministic = _deterministic_query(item, theme_context, max_chars=max_chars)
    stats.deterministic_fallbacks += 1
    return FragmentQuery(
        fragment_id=item.fragment_id,
        query=deterministic,
        source=SOURCE_DETERMINISTIC,
        parent_block_id=item.parent_block_id,
        error=error,
    )


# ── LLM invocation / response parsing ───────────────────────────


def _parse_json_payload(content: Any) -> Any:
    if isinstance(content, (Mapping, list)):
        return content
    text = _as_text(content)
    if not text:
        raise ValueError("empty LLM content")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        repaired = parse_json_lenient(text)
        if repaired is None:
            raise
        return repaired


def _extract_response_payload(response: Any) -> tuple[Any, Any]:
    """Return ``(payload, usage)`` from the project's LLM response shapes."""

    usage = None
    if isinstance(response, (Mapping, list)):
        if isinstance(response, Mapping):
            usage = response.get("usage")
        return response, usage
    if isinstance(response, str):
        return _parse_json_payload(response), usage

    direct_queries = getattr(response, "queries", None)
    if isinstance(direct_queries, list):
        usage = getattr(response, "usage", None)
        return {"queries": direct_queries}, usage

    choices = getattr(response, "choices", None)
    if choices:
        usage = getattr(response, "usage", None)
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None)
        if content is None:
            content = getattr(choices[0], "text", None)
        return _parse_json_payload(content), usage

    for attr in ("content", "text", "payload", "data"):
        value = getattr(response, attr, None)
        if value is not None:
            usage = getattr(response, "usage", None)
            return _parse_json_payload(value), usage

    raise ValueError(f"unsupported LLM response type: {type(response).__name__}")


def _invoke_llm(
    llm_call: Callable[..., Any],
    messages: list[dict[str, str]],
    *,
    max_chars: int,
    batch_size: int,
) -> tuple[Any, Any]:
    kwargs = {
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max(512, min(4096, 256 + batch_size * 160)),
        "response_format": {"type": "json_object"},
    }
    try:
        response = llm_call(**kwargs)
    except TypeError as exc:
        # Small test doubles sometimes accept only ``messages``.  Retry only
        # for a signature mismatch, never to hide a genuine call failure.
        if "unexpected keyword" not in str(exc) and "positional argument" not in str(exc):
            raise
        response = llm_call(messages)
    return _extract_response_payload(response)


def _query_rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in ("queries", "fragments", "results", "bloques"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        # ``{fragment_id: "query"}`` is unambiguous only if every value is a
        # string; the caller validates the id set.  ``usage`` is metadata, not
        # a query row.
        data = {key: value for key, value in payload.items() if key != "usage"}
        if data and all(isinstance(value, str) for value in data.values()):
            return [
                {"fragment_id": str(key), "query": value}
                for key, value in data.items()
            ]
    raise _BatchResponseError("LLM payload has no query list")


def _match_batch_response(
    payload: Any,
    batch: Sequence[_FragmentInput],
) -> dict[str, str]:
    rows = _query_rows(payload)
    expected = [item.fragment_id for item in batch]
    if len(rows) != len(batch):
        raise _BatchResponseError(
            f"cardinality mismatch: got {len(rows)} queries for {len(batch)} fragments"
        )

    matched: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise _BatchResponseError("query row is not an object")
        fragment_id = _field(row, *_FRAGMENT_ID_KEYS)
        query = _field(row, "query", "search_query_en", "search_query", "text")
        if fragment_id is None or str(fragment_id).strip() == "":
            raise _BatchResponseError("query row is missing fragment_id")
        if query is None:
            raise _BatchResponseError(f"query row {fragment_id!r} is missing query")
        key = str(fragment_id).strip()
        if key in matched:
            raise _BatchResponseError(f"duplicate fragment_id {key!r}")
        matched[key] = str(query)

    if set(matched) != set(expected):
        missing = sorted(set(expected) - set(matched))
        extra = sorted(set(matched) - set(expected))
        raise _BatchResponseError(
            f"fragment id mismatch (missing={missing[:5]}, extra={extra[:5]})"
        )
    return matched


def _messages_for_batch(
    batch: Sequence[_FragmentInput],
    theme_context: Any,
    *,
    max_chars: int,
) -> list[dict[str, str]]:
    theme = _theme_payload(theme_context)
    fragments = [
        {
            "fragment_id": item.fragment_id,
            "parent_block_id": item.parent_block_id,
            "narration": item.local_text,
            "parent_block_narration": item.block_text,
            "previous_narration": item.previous_text,
            "next_narration": item.next_text,
        }
        for item in batch
    ]
    user_payload = {"theme_context": theme, "fragments": fragments}
    system_prompt = _SYSTEM_PROMPT.format(max_chars=int(max_chars))
    if theme:
        # Keep the restrictions visible to the model even if a caller only
        # inspects/forwards the system message.
        system_prompt += (
            "\nTHEME CONTEXT (secondary anchor; respect era and forbidden "
            "elements):\n"
            + json.dumps(theme, ensure_ascii=False, sort_keys=True)
        )
    return [
        {
            "role": "system",
            "content": system_prompt,
        },
        {
            "role": "user",
            "content": json.dumps(user_payload, ensure_ascii=False, indent=2),
        },
    ]


def _disabled_results(
    scenes: Sequence[Any],
    narrative_context: Any = None,
) -> list[FragmentQuery]:
    query_lookup = _context_query_lookup(narrative_context)
    results: list[FragmentQuery] = []
    for index, raw_scene in enumerate(scenes):
        scene = raw_scene if isinstance(raw_scene, Mapping) else {}
        parent = _scene_parent_id(scene, index)
        results.append(
            FragmentQuery(
                fragment_id=_scene_fragment_id(scene, index),
                query=(
                    _scene_inherited_query(scene)
                    or query_lookup.get(parent, "")
                ),
                source=SOURCE_INHERITED,
                parent_block_id=parent,
            )
        )
    return results


# ── Public API ──────────────────────────────────────────────────


def build_fragment_queries(
    scenes: Sequence[Any],
    narrative_context: Any = None,
    theme_context: Any = None,
    llm_call: Callable[..., Any] | None = None,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    enabled: bool = False,
    max_query_chars: int = DEFAULT_MAX_QUERY_CHARS,
    stats: FragmentQueryStats | None = None,
) -> list[FragmentQuery]:
    """Return one visual query per final long-form subscene.

    Args:
        scenes: Final scene ranges (P02 semantic scenes or legacy ranges).
            Each item is read read-only; nothing is mutated.
        narrative_context: Blocks or ``parent_block_id -> text`` mapping used
            to give the LLM the block window (pronoun resolution).
        theme_context: Existing ``ThemeContext`` (dataclass or mapping).
        llm_call: Existing project LLM callable.  Receives ``messages`` and
            returns a parsed JSON dict, a raw JSON string, or an
            OpenAI-compatible response object.  ``None`` forces fallback.
        batch_size: Fragments per LLM call.  Ids are always explicit and
            validated; a mismatch degrades that whole batch to fallback.
        enabled: Opt-in flag.  ``False`` (default) returns the inherited block
            query verbatim and never calls the LLM.
        max_query_chars: Provider query limit (reuses ``fit_query``).
        stats: Optional collector; filled with counters and reported usage.

    Returns:
        List of :class:`FragmentQuery` in the same order as ``scenes``.
    """

    stats = stats if stats is not None else FragmentQueryStats()
    stats.enabled = bool(enabled)
    if not scenes:
        return []

    if not enabled:
        return _disabled_results(scenes, narrative_context)

    limit = max(1, int(max_query_chars or DEFAULT_MAX_QUERY_CHARS))
    size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
    inputs = _build_fragment_inputs(scenes, narrative_context)
    results: list[FragmentQuery] = []

    for start in range(0, len(inputs), size):
        batch = inputs[start:start + size]
        stats.batches += 1
        batch_label = f"batch {stats.batches}"

        if llm_call is None:
            message = f"{batch_label}: no LLM callable provided"
            stats.add_error(message)
            logger.warning("P03.1 fragment queries: %s", message)
            for item in batch:
                results.append(
                    _fallback_query(
                        item, theme_context, stats, max_chars=limit, error=message,
                    )
                )
            continue

        stats.llm_calls += 1
        try:
            payload, usage = _invoke_llm(
                llm_call,
                _messages_for_batch(batch, theme_context, max_chars=limit),
                max_chars=limit,
                batch_size=size,
            )
            stats.record_usage(usage)
            matched = _match_batch_response(payload, batch)
        except Exception as exc:  # noqa: BLE001 - fail-open to fallback
            message = f"{batch_label}: {type(exc).__name__}: {exc}"
            stats.add_error(message)
            logger.warning("P03.1 fragment query batch failed: %s", message)
            for item in batch:
                results.append(
                    _fallback_query(
                        item, theme_context, stats, max_chars=limit, error=message,
                    )
                )
            continue

        for item in batch:
            raw_query = matched[item.fragment_id]
            error = validate_fragment_query(
                raw_query, max_chars=limit, theme_context=theme_context,
            )
            if error:
                stats.invalid_queries += 1
                message = f"{batch_label}: fragment {item.fragment_id}: {error}"
                stats.add_error(message)
                logger.warning("P03.1 invalid fragment query: %s", message)
                results.append(
                    _fallback_query(
                        item, theme_context, stats, max_chars=limit, error=error,
                    )
                )
                continue

            stats.llm_queries += 1
            results.append(
                FragmentQuery(
                    fragment_id=item.fragment_id,
                    query=raw_query.strip(),
                    source=SOURCE_LLM,
                    parent_block_id=item.parent_block_id,
                )
            )

    logger.info(
        "P03.1 fragment queries: %d fragments, %d LLM queries, %d fallbacks, "
        "%d errors, %d calls, usage=%s",
        len(results),
        stats.llm_queries,
        stats.fallbacks,
        stats.errors,
        stats.llm_calls,
        stats.usage,
    )
    return results


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_QUERY_CHARS",
    "FragmentQueryCandidate",
    "FragmentQuery",
    "FragmentQueryStats",
    "SOURCE_DETERMINISTIC",
    "SOURCE_INHERITED",
    "SOURCE_LLM",
    "build_fragment_queries",
    "collect_fragment_query_candidates",
    "inherited_query_for_scene",
    "select_fragment_query",
    "validate_fragment_query",
]
