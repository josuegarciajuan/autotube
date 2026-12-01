"""P02.1 — semantic visual segmentation driven by real WordBoundary timing.

This module is a **library-only** building block for long-form videos.  It is
not wired into the production pipeline in P02.1: ``ScenePlanner``,
``VideoEditor``, media reconciliation, TTS, subtitles, shorts and the phase
order are untouched.  P02.2 owns that integration.

Design rules
------------
* Narration text is never invented, reordered or duplicated.
* Word boundaries are the authoritative timeline.  Sentence cuts are mapped to
  real word starts; pauses belong to the preceding fragment so the timeline is
  contiguous.
* The preferred visual scene contains one or two complete sentences.  More
  sentences are allowed only with an explicit, stable exception reason (very
  short sentences merged to satisfy the existing hard minimum, missing word
  boundaries, etc.).
* AGR-015 (operator-approved): long-form semantic scenes may be shorter than
  the legacy block minimum (8 s by default), but never below a hard technical
  floor of 2.0 s.  Every scene below the legacy minimum must carry at least one
  authorised cause (dominant complete sentence, narrative closure, block
  boundary).  The legacy 8/16 limits remain untouched for legacy and shorts.
  A scene below 2 s is a controlled failure: the planner never fuses blocks,
  invents time or delegates to the legacy duration reconciliation.
* When the data is insufficient, the fallback is explicit.  With no reliable
  word timing at all, proportional allocation over the known audio duration is
  the last resort and every affected fragment is flagged
  ``temporal_fallback_proportional``.  Without an audio duration there is no
  honest timeline and the segmenter raises instead of inventing one.
* The opt-in is the P01.2 snapshot.  ``segment_narration_for_snapshot`` returns
  ``None`` when the snapshot is absent/disabled, which is the only integration
  point exposed to future phases.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence

from .contract import (
    DEFAULT_TIME_TOLERANCE_SEC,
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    DURATION_EXCEPTION_ORDER,
    SEMANTIC_DURATION_FLOOR_SEC,
    VisualSceneContract,
    _normalise_media_type,
)

# ── Stable timing / exception vocabulary ─────────────────────────

TIMING_WORD_BOUNDARY = "word_boundary"
TIMING_REPAIRED_WORD_BOUNDARY = "repaired_word_boundary"
TIMING_WORD_COUNT_PARTITION = "word_count_partition"
TIMING_INTERPOLATED = "interpolated"
TIMING_PROPORTIONAL_FALLBACK = "proportional_fallback"
TIMING_UNAVAILABLE = "unavailable"

EXC_SHORT_SENTENCES_GROUPED = "short_sentences_grouped"
EXC_ABOVE_SOFT_MAX_LIMIT = "above_soft_max_limit"
EXC_BELOW_HARD_MIN_LIMIT = "below_hard_min_limit"
EXC_MISSING_WORD_BOUNDARIES = "missing_word_boundaries"
EXC_PARTIAL_WORD_BOUNDARIES = "partial_word_boundaries"
EXC_WORD_BOUNDARY_REPAIRED = "word_boundary_repaired"
EXC_BLOCK_ALIGNMENT_FALLBACK = "block_alignment_fallback"
EXC_SENTENCE_TIMING_INTERPOLATED = "sentence_timing_interpolated"
EXC_TEMPORAL_FALLBACK_PROPORTIONAL = "temporal_fallback_proportional"
EXC_ZERO_DURATION_SENTENCE_MERGED = "zero_duration_sentence_merged"

REASON_ORDER = (
    EXC_MISSING_WORD_BOUNDARIES,
    EXC_PARTIAL_WORD_BOUNDARIES,
    EXC_WORD_BOUNDARY_REPAIRED,
    EXC_BLOCK_ALIGNMENT_FALLBACK,
    EXC_SENTENCE_TIMING_INTERPOLATED,
    EXC_TEMPORAL_FALLBACK_PROPORTIONAL,
    EXC_ZERO_DURATION_SENTENCE_MERGED,
    EXC_SHORT_SENTENCES_GROUPED,
    EXC_ABOVE_SOFT_MAX_LIMIT,
    EXC_BELOW_HARD_MIN_LIMIT,
)

class SemanticSegmentationError(ValueError):
    """Raised when an honest temporal timeline cannot be produced."""


class SemanticDurationFloorError(SemanticSegmentationError):
    """Raised when a semantic scene would fall below the 2 s technical floor."""


DEFAULT_LEGACY_SCENE_MIN_SEC = 8.0
SEMANTIC_DURATION_POLICY = "semantic_floor_2s"

# ── Public result types ──────────────────────────────────────────


@dataclass(frozen=True)
class NarrationWord:
    """One WordBoundary entry, normalised to seconds.

    ``index`` is the position in the accepted/normalised WordBoundary sequence
    (the value stored in ``VisualSceneContract.word_start_index``); invalid
    non-mapping input entries are reported but cannot occupy a position.
    ``start``/``end`` are ``None`` when the provider did not supply usable
    timing.  The text is always preserved.  ``issues`` records deterministic
    repairs (overlap, zero duration, missing edge) without inventing times.
    """

    index: int
    text: str
    norm: str
    start: float | None
    end: float | None
    issues: tuple[str, ...] = ()

    @property
    def has_timing(self) -> bool:
        return self.start is not None or self.end is not None


@dataclass(frozen=True)
class SentenceSpan:
    """A complete sentence and the WordBoundary interval it covers."""

    block_index: int
    parent_block_id: str
    sentence_index: int
    text: str
    start: float
    end: float
    word_start_index: int
    word_end_index: int
    timing_source: str
    exception_reasons: tuple[str, ...] = ()

    @property
    def duration(self) -> float:
        return float(self.end) - float(self.start)

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_index": int(self.block_index),
            "parent_block_id": str(self.parent_block_id),
            "sentence_index": int(self.sentence_index),
            "text": str(self.text),
            "start": float(self.start),
            "end": float(self.end),
            "word_start_index": int(self.word_start_index),
            "word_end_index": int(self.word_end_index),
            "timing_source": str(self.timing_source),
            "exception_reasons": list(self.exception_reasons),
        }


@dataclass(frozen=True)
class SegmentationResult:
    """Fragments plus the audit trail needed by P02.2 and its tests."""

    fragments: tuple[VisualSceneContract, ...]
    sentences: tuple[SentenceSpan, ...]
    narration_start: float
    narration_end: float
    timing_source: str
    issues: tuple[str, ...] = ()

    def temporal_coverage_report(self, tolerance: float = 1e-6) -> dict[str, Any]:
        """Return gaps/overlaps and coverage relative to the narration window."""

        gaps: list[tuple[float, float]] = []
        overlaps: list[tuple[float, float]] = []
        covered = 0.0
        cursor = float(self.narration_start)
        for fragment in self.fragments:
            start = float(fragment.start_time)
            end = float(fragment.end_time)
            if start > cursor + tolerance:
                gaps.append((cursor, start))
            elif start < cursor - tolerance:
                overlaps.append((start, cursor))
            covered += max(0.0, end - start)
            cursor = max(cursor, end)
        if cursor < float(self.narration_end) - tolerance:
            gaps.append((cursor, float(self.narration_end)))
        elif cursor > float(self.narration_end) + tolerance:
            overlaps.append((float(self.narration_end), cursor))
        expected = max(0.0, float(self.narration_end) - float(self.narration_start))
        return {
            "gaps": gaps,
            "overlaps": overlaps,
            "covered": covered,
            "expected": expected,
            "complete": not gaps and not overlaps and abs(covered - expected) <= tolerance,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "fragments": [fragment.to_dict() for fragment in self.fragments],
            "sentences": [sentence.to_dict() for sentence in self.sentences],
            "narration_start": float(self.narration_start),
            "narration_end": float(self.narration_end),
            "timing_source": str(self.timing_source),
            "issues": list(self.issues),
        }


# ── Internal draft types ─────────────────────────────────────────


@dataclass(frozen=True)
class _TextToken:
    norm: str
    block_index: int


@dataclass
class _Sentence:
    block_index: int
    parent_block_id: str
    sentence_index: int
    text: str
    token_count: int
    token_start: int = 0
    token_end: int = 0
    first_word: int | None = None
    last_word: int | None = None
    boundary: int = 0
    end_boundary: int = 0
    word_start: int = -1
    word_end: int = -1
    start: float = 0.0
    end: float = 0.0
    timing_source: str = TIMING_WORD_BOUNDARY
    boundary_interpolated: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return float(self.end) - float(self.start)


@dataclass(frozen=True)
class _BlockInfo:
    index: int
    parent_block_id: str
    text: str
    search_context: str
    media_type: str
    tipo: str


# ── Text helpers ─────────────────────────────────────────────────

_ABBREVIATIONS = frozenset({
    "sr", "sra", "srta", "dr", "dra", "ud", "uds", "d", "dña",
    "prof", "lic", "ing", "gral", "cap", "col", "mtro", "av",
    "num", "núm", "pag", "pág", "p", "ej", "etc", "vs", "cf",
    "aprox", "vol", "fig", "art", "tel", "ee", "uu", "s", "a", "c",
})

_SENTENCE_END_CHARS = frozenset({".", "!", "?", "…"})
_CLOSERS = frozenset({'"', "'", "”", "’", "»", ")", "]", "}"})
_ORDINAL_MARKERS = frozenset({"º", "ª", "°"})


def _fold(text: str) -> str:
    low = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(ch for ch in low if not unicodedata.combining(ch))


def _norm_token(raw: str) -> str:
    """One surface token → comparable token (accent/punctuation folded)."""

    return re.sub(r"[^a-z0-9ñ]+", "", _fold(raw))


def _is_non_terminal_period(text: str, pos: int) -> bool:
    """Return True for decimal points, abbreviations and initials."""

    if pos > 0 and pos + 1 < len(text):
        previous = text[pos - 1]
        following = text[pos + 1]
        if previous.isdigit() and following.isdigit():
            return True
        if previous.isdigit() and following in _ORDINAL_MARKERS:
            return True

    left = pos - 1
    while left >= 0 and (text[left].isalnum() or text[left] in ".·"):
        left -= 1
    token = _fold(text[left + 1:pos].strip())
    letters = re.sub(r"[^a-z]", "", token)
    if token in _ABBREVIATIONS or letters in _ABBREVIATIONS:
        return True
    # Initials such as "J. R. R. Tolkien" or "p. ej.".
    if len(letters) == 1:
        return True
    return False


def _split_sentence_spans(text: str) -> list[tuple[int, int, str]]:
    """Deterministic sentence splitter with abbreviation/number protection.

    Only ``. ! ? …`` terminate a sentence.  Semicolons/colons are intentionally
    not sentence boundaries (they are clauses, not complete sentences).  A
    narration without punctuation becomes one sentence, which is a valid
    "single sentence" fragment rather than an invented split.
    """

    source = str(text or "")
    if not source.strip():
        return []

    spans: list[tuple[int, int, str]] = []
    start = 0
    index = 0
    length = len(source)

    while index < length:
        char = source[index]
        if char not in _SENTENCE_END_CHARS:
            index += 1
            continue

        run_end = index + 1
        while run_end < length and source[run_end] in _SENTENCE_END_CHARS:
            run_end += 1

        if char == "." and run_end == index + 1 and _is_non_terminal_period(source, index):
            index = run_end
            continue

        closing = run_end
        while closing < length and source[closing] in _CLOSERS:
            closing += 1

        if closing < length and not source[closing].isspace():
            index = run_end
            continue

        piece_start = start
        piece_end = closing
        while piece_start < piece_end and source[piece_start].isspace():
            piece_start += 1
        while piece_end > piece_start and source[piece_end - 1].isspace():
            piece_end -= 1
        if piece_end > piece_start:
            spans.append((piece_start, piece_end, source[piece_start:piece_end]))

        while closing < length and source[closing].isspace():
            closing += 1
        start = closing
        index = closing

    tail_start = start
    tail_end = length
    while tail_start < tail_end and source[tail_start].isspace():
        tail_start += 1
    while tail_end > tail_start and source[tail_end - 1].isspace():
        tail_end -= 1
    if tail_end > tail_start:
        spans.append((tail_start, tail_end, source[tail_start:tail_end]))

    return spans


def split_sentences(text: str) -> list[str]:
    """Public helper used by the tests and future callers."""

    return [piece for _start, _end, piece in _split_sentence_spans(text)]


def _block_text(block: Mapping[str, Any]) -> str:
    for key in ("texto", "text", "narrative_fragment", "fragment_text"):
        value = block.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _block_search_context(block: Mapping[str, Any]) -> str:
    for key in ("search_query_en", "search_context", "query_context"):
        value = block.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _block_media_type(block: Mapping[str, Any], override: str | None) -> str:
    raw = override
    if raw is None:
        raw = block.get("media_tipo", block.get("media_type", "imagen"))
    return _normalise_media_type({"media_type": raw})


def _build_text_model(
    blocks: Sequence[Mapping[str, Any]],
    media_type: str | None = None,
) -> tuple[list[_BlockInfo], list[_Sentence], list[_TextToken]]:
    infos: list[_BlockInfo] = []
    sentences: list[_Sentence] = []
    tokens: list[_TextToken] = []

    for block_index, block in enumerate(blocks):
        raw_parent = block.get("asset_idx")
        if raw_parent is None:
            raw_parent = block.get("block_idx")
        if raw_parent is None:
            raw_parent = block_index
        parent_block_id = str(raw_parent)
        text = _block_text(block)
        infos.append(
            _BlockInfo(
                index=block_index,
                parent_block_id=parent_block_id,
                text=text,
                search_context=_block_search_context(block),
                media_type=_block_media_type(block, media_type),
                tipo=str(block.get("tipo", "desarrollo")),
            )
        )
        if not text:
            continue
        for sentence_index, (char_start, char_end, sentence_text) in enumerate(
            _split_sentence_spans(text)
        ):
            token_start = len(tokens)
            meaningful_tokens = 0
            for match in re.finditer(r"\S+", text[char_start:char_end]):
                norm = _norm_token(match.group())
                if norm:
                    meaningful_tokens += 1
                tokens.append(
                    _TextToken(norm=norm, block_index=block_index)
                )
            token_end = len(tokens)
            sentences.append(
                _Sentence(
                    block_index=block_index,
                    parent_block_id=parent_block_id,
                    sentence_index=sentence_index,
                    text=sentence_text,
                    token_count=meaningful_tokens,
                    token_start=token_start,
                    token_end=token_end,
                )
            )
    return infos, sentences, tokens


# ── WordBoundary normalisation ───────────────────────────────────


def _as_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_word_time(raw: Mapping[str, Any], key: str) -> float | None:
    seconds = _as_seconds(raw.get(key))
    if seconds is not None:
        return seconds
    milliseconds = _as_seconds(raw.get(f"{key}_ms"))
    if milliseconds is not None:
        return milliseconds / 1000.0
    return None


def _normalise_words(
    word_boundaries: Iterable[Mapping[str, Any]] | None,
    *,
    tolerance: float,
) -> tuple[list[NarrationWord], list[str]]:
    """Normalise WordBoundary records without inventing timestamps.

    Overlaps are clamped to the previous end (the timeline must be monotonic).
    Missing edges stay ``None`` and are reported; the sentence boundary logic
    then uses the nearest real word start/end instead of a fabricated value.
    """

    words: list[NarrationWord] = []
    issues: list[str] = []
    previous_end = 0.0

    for input_index, raw in enumerate(word_boundaries or ()):
        if not isinstance(raw, Mapping):
            issues.append(f"word {input_index}: non-mapping WordBoundary ignored")
            continue
        index = len(words)
        text = str(raw.get("word") or raw.get("text") or raw.get("value") or "").strip()
        start = _read_word_time(raw, "start")
        end = _read_word_time(raw, "end")
        local_issues: list[str] = []

        if start is None and end is None:
            local_issues.append("missing_timing")
            issues.append(f"word {input_index}: missing timing")
        else:
            if start is None:
                start = min(previous_end, end) if end is not None else previous_end
                local_issues.append("missing_start_repaired_from_previous")
                issues.append(
                    f"word {input_index}: missing start repaired from previous end"
                )
            if end is None:
                local_issues.append("missing_end_preserved")
                issues.append(f"word {input_index}: missing end preserved")
            if start < 0.0:
                start = 0.0
                local_issues.append("negative_start_clamped")
            if end is not None and end < start:
                issues.append(
                    f"word {input_index}: end < start repaired to zero duration"
                )
                end = start
                local_issues.append("end_before_start_repaired")
            if start < previous_end - tolerance:
                issues.append(f"word {input_index}: overlap clamped to previous end")
                start = previous_end
                local_issues.append("overlap_clamped")
                if end is not None and end < start:
                    end = start
                    local_issues.append("zero_duration_after_clamp")

        if start is not None and end is not None and end <= start:
            local_issues.append("zero_duration")

        if not text:
            issues.append(f"word {input_index}: empty text preserved as invalid entry")

        words.append(
            NarrationWord(
                index=index,
                text=text,
                norm=_norm_token(text),
                start=start,
                end=end,
                issues=tuple(local_issues),
            )
        )
        if end is not None:
            previous_end = max(previous_end, end)
        elif start is not None:
            previous_end = max(previous_end, start)

    return words, issues


def _wordboundary_coverage_issues(
    blocks: Sequence[Mapping[str, Any]],
    words: Sequence[NarrationWord],
) -> list[str]:
    """Reuse the project's symmetric WordBoundary/text coverage check.

    A missing boundary record (not just a missing timestamp) would otherwise
    look like ordinary text and silently shift a sentence anchor.  The check
    is textual only (no ASR/model); numbers are canonicalised on both sides.
    """

    if not words:
        return []
    try:
        from pipeline.narration_verify import wordboundary_report

        report = wordboundary_report(
            list(blocks),
            [{"word": word.text} for word in words],
        )
    except Exception:  # noqa: BLE001 - never fail segmentation on a report
        return []
    if report.get("ok"):
        return []
    return [
        "WordBoundary stream is incomplete for the narration text "
        f"(coverage={report.get('coverage')}, "
        f"max_missing_run={report.get('max_missing_run')}, "
        f"reason={report.get('reason') or 'unknown'})"
    ]


# ── Alignment: text tokens → narrative blocks → WordBoundary ──────


def _assign_words_to_blocks(
    tokens: Sequence[_TextToken],
    words: Sequence[NarrationWord],
    block_count: int,
) -> tuple[list[int], list[str], str]:
    """Assign every WordBoundary to exactly one narrative block.

    The primary strategy is an ordered token alignment.  Only when the
    alignment is unreliable (<50% matched words) does a deterministic
    word-count partition take over; that fallback is explicitly flagged.
    """

    if not words:
        return [], [], TIMING_UNAVAILABLE
    if block_count <= 1:
        return [0] * len(words), [], TIMING_WORD_BOUNDARY

    flat = [token for token in tokens if token.norm]
    word_norms = [word.norm for word in words]
    issues: list[str] = []

    def fallback() -> tuple[list[int], list[str], str]:
        counts = [
            sum(1 for token in flat if token.block_index == block_index)
            for block_index in range(block_count)
        ]
        if sum(counts) <= 0:
            counts = [1] * block_count
        total = sum(counts)
        assignment: list[int] = []
        cumulative = 0
        previous = 0
        for block_index, count in enumerate(counts):
            cumulative += count
            if block_index == block_count - 1:
                end = len(words)
            else:
                end = int(round(cumulative / total * len(words)))
            end = max(previous, min(end, len(words)))
            assignment.extend([block_index] * (end - previous))
            previous = end
        assignment.extend([block_count - 1] * (len(words) - len(assignment)))
        return assignment[:len(words)], [
            "word boundaries could not be aligned to block text; using a "
            "deterministic word-count partition"
        ], TIMING_WORD_COUNT_PARTITION

    if not flat:
        return fallback()

    flat_norms = [token.norm for token in flat]
    if flat_norms == word_norms:
        return [token.block_index for token in flat], [], TIMING_WORD_BOUNDARY

    matcher = difflib.SequenceMatcher(a=flat_norms, b=word_norms, autojunk=False)
    assignment: list[int | None] = [None] * len(words)
    matched = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                assignment[j1 + offset] = flat[i1 + offset].block_index
            matched += max(0, i2 - i1)
            continue
        if tag == "replace":
            flat_len = i2 - i1
            word_len = j2 - j1
            for offset in range(word_len):
                if flat_len <= 0:
                    if i1 > 0:
                        block_index = flat[i1 - 1].block_index
                    elif i1 < len(flat):
                        block_index = flat[i1].block_index
                    else:
                        block_index = block_count - 1
                elif flat_len == word_len:
                    block_index = flat[i1 + offset].block_index
                else:
                    flat_offset = min(
                        int((offset + 0.5) * flat_len / word_len), flat_len - 1
                    )
                    block_index = flat[i1 + flat_offset].block_index
                assignment[j1 + offset] = block_index
            continue
        if tag == "insert":
            if i1 > 0:
                block_index = flat[i1 - 1].block_index
            elif i1 < len(flat):
                block_index = flat[i1].block_index
            else:
                block_index = block_count - 1
            for offset in range(j1, j2):
                assignment[offset] = block_index

    if matched / max(1, len(word_norms)) < 0.5:
        return fallback()

    last_block = 0
    for index, block_index in enumerate(assignment):
        if block_index is None:
            assignment[index] = last_block
        else:
            last_block = int(block_index)
    return [int(value) for value in assignment], issues, TIMING_WORD_BOUNDARY


def _map_tokens_to_words(
    blocks_tokens: Sequence[tuple[int, str]],
    block_word_indices: Sequence[int],
    words: Sequence[NarrationWord],
) -> dict[int, int]:
    """Map global token positions of one block to global word indexes."""

    if not blocks_tokens or not block_word_indices:
        return {}
    token_norms = [norm for _position, norm in blocks_tokens]
    word_norms = [words[index].norm for index in block_word_indices]
    mapping: dict[int, int] = {}

    if token_norms == word_norms:
        for (position, _norm), word_index in zip(blocks_tokens, block_word_indices):
            mapping[position] = word_index
        return mapping

    matcher = difflib.SequenceMatcher(a=token_norms, b=word_norms, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("equal", "replace"):
            token_len = i2 - i1
            word_len = j2 - j1
            if word_len <= 0:
                continue
            for offset in range(token_len):
                if token_len == word_len:
                    word_offset = offset
                else:
                    word_offset = min(
                        int((offset + 0.5) * word_len / token_len), word_len - 1
                    )
                mapping[blocks_tokens[i1 + offset][0]] = block_word_indices[
                    j1 + word_offset
                ]
    return mapping


def _assign_sentence_word_anchors(
    sentences: Sequence[_Sentence],
    tokens: Sequence[_TextToken],
    words: Sequence[NarrationWord],
    word_blocks: Sequence[int],
    block_infos: Sequence[_BlockInfo],
) -> list[str]:
    """Fill each sentence's first/last WordBoundary index."""

    issues: list[str] = []
    for block_index in range(len(block_infos)):
        block_word_indices = [
            index for index, assigned in enumerate(word_blocks) if assigned == block_index
        ]
        block_tokens = [
            (position, token.norm)
            for position, token in enumerate(tokens)
            if token.block_index == block_index and token.norm
        ]
        mapping = _map_tokens_to_words(block_tokens, block_word_indices, words)
        block_sentences = [
            sentence for sentence in sentences if sentence.block_index == block_index
        ]
        for sentence in block_sentences:
            mapped = sorted({
                mapping[position]
                for position in range(sentence.token_start, sentence.token_end)
                if position in mapping
            })
            if mapped:
                sentence.first_word = mapped[0]
                sentence.last_word = mapped[-1]
            else:
                sentence.reasons.append(EXC_SENTENCE_TIMING_INTERPOLATED)
                issues.append(
                    f"block {block_index} sentence {sentence.sentence_index}: "
                    "no word boundary anchored; using token-position interpolation"
                )
    return issues


# ── Sentence timeline ────────────────────────────────────────────


def _narration_end(
    words: Sequence[NarrationWord],
    audio_duration: float | None,
    tolerance: float,
) -> tuple[float, list[str]]:
    issues: list[str] = []
    valid_ends = [word.end for word in words if word.end is not None]
    valid_starts = [word.start for word in words if word.start is not None]
    last_word_end = max([*valid_ends, *valid_starts], default=0.0)

    if audio_duration is not None:
        audio_end = _as_seconds(audio_duration)
        if audio_end is None or audio_end <= 0:
            raise SemanticSegmentationError(
                f"audio_duration must be a positive number, got {audio_duration!r}"
            )
        if last_word_end > audio_end + tolerance:
            issues.append(
                "audio_duration is shorter than the last word boundary; "
                "the real word end is preserved to avoid trimming narration"
            )
            return float(last_word_end), issues
        return float(audio_end), issues

    if last_word_end <= 0:
        raise SemanticSegmentationError(
            "cannot build a timeline: a positive audio_duration is required when "
            "WordBoundary timing is unavailable"
        )
    return float(last_word_end), issues


def _boundary_word_index(
    sentence: _Sentence,
    total_words: int,
) -> int | None:
    if sentence.first_word is None:
        return None
    return min(int(sentence.first_word), total_words)


def _fill_sentence_boundaries(
    sentences: Sequence[_Sentence],
    total_words: int,
) -> list[int]:
    """Resolve a monotonic word-index boundary per sentence.

    Known anchors are real first WordBoundary positions.  Long runs without an
    anchor are distributed by token count **between real anchors** (never by
    character length), and marked as interpolated.
    """

    issues: list[str] = []
    count = len(sentences)
    boundaries: list[int | None] = [0] * count
    for index in range(1, count):
        previous = int(boundaries[index - 1] or 0)
        boundary = _boundary_word_index(sentences[index], total_words)
        if boundary is None:
            boundaries[index] = None
        elif boundary < previous:
            issues.append(
                f"sentence {index}: word boundary moved backwards; clamped"
            )
            boundaries[index] = previous
            sentences[index].reasons.append(EXC_WORD_BOUNDARY_REPAIRED)
        else:
            boundaries[index] = boundary

    index = 1
    while index < count:
        if boundaries[index] is not None:
            index += 1
            continue
        run_start = index - 1
        while index < count and boundaries[index] is None:
            sentences[index].boundary_interpolated = True
            sentences[index].timing_source = TIMING_INTERPOLATED
            sentences[index].reasons.append(EXC_SENTENCE_TIMING_INTERPOLATED)
            index += 1
        run_end = index
        before = int(boundaries[run_start] or 0)
        after = (
            int(boundaries[run_end])
            if run_end < count and boundaries[run_end] is not None
            else total_words
        )
        after = max(before, min(after, total_words))
        run = list(range(run_start + 1, run_end))
        if not run:
            continue
        weights = [max(1, sentences[item].token_count) for item in run]
        total_weight = sum(weights)
        accumulated = 0
        span = after - before
        for item, weight in zip(run, weights):
            accumulated += weight
            boundaries[item] = min(
                after, before + int(round(span * accumulated / total_weight))
            )

    result = [int(value or 0) for value in boundaries]
    for index in range(1, count):
        result[index] = max(result[index], result[index - 1])
        result[index] = min(result[index], total_words)
    return result


def _time_at_word(
    word_index: int,
    words: Sequence[NarrationWord],
    narration_end: float,
) -> float | None:
    if word_index >= len(words):
        return narration_end
    for index in range(max(0, word_index), len(words)):
        if words[index].start is not None:
            return float(words[index].start)
    for index in range(min(word_index, len(words) - 1), -1, -1):
        if words[index].end is not None:
            return float(words[index].end)
    return None


def _apply_timeline(
    sentences: Sequence[_Sentence],
    boundaries: Sequence[int],
    words: Sequence[NarrationWord],
    narration_end: float,
) -> list[str]:
    issues: list[str] = []
    count = len(sentences)
    times: list[float] = []
    previous = 0.0
    for index in range(count):
        if index == 0:
            value = 0.0
        else:
            value = _time_at_word(boundaries[index], words, narration_end)
            if value is None:
                value = previous
                issues.append(
                    f"sentence {index}: no usable word start; boundary collapsed"
                )
                sentences[index].reasons.append(EXC_SENTENCE_TIMING_INTERPOLATED)
                sentences[index].timing_source = TIMING_INTERPOLATED
        value = max(previous, min(float(value), narration_end))
        times.append(value)
        previous = value

    for index, sentence in enumerate(sentences):
        sentence.start = times[index]
        sentence.end = narration_end if index == count - 1 else times[index + 1]
        if sentence.end < sentence.start:
            sentence.end = sentence.start
        sentence.boundary = boundaries[index]
        sentence.end_boundary = (
            boundaries[index + 1] if index + 1 < count else len(words)
        )
        if sentence.end_boundary > sentence.boundary:
            sentence.word_start = sentence.boundary
            sentence.word_end = sentence.end_boundary - 1
        else:
            sentence.word_start = -1
            sentence.word_end = -1
    return issues


def _proportional_timeline(
    sentences: Sequence[_Sentence],
    boundaries: Sequence[int],
    words: Sequence[NarrationWord],
    narration_end: float,
) -> list[str]:
    """Explicit last-resort timeline when no WordBoundary has timing."""

    weights = [max(1, sentence.token_count) for sentence in sentences]
    total = sum(weights) or 1
    accumulated = 0
    previous = 0.0
    for index, sentence in enumerate(sentences):
        accumulated += weights[index]
        if index == len(sentences) - 1:
            end = narration_end
        else:
            end = narration_end * accumulated / total
        sentence.start = previous
        sentence.end = max(previous, end)
        previous = sentence.end
        sentence.boundary = boundaries[index] if index < len(boundaries) else 0
        sentence.end_boundary = (
            boundaries[index + 1]
            if index + 1 < len(boundaries)
            else len(words)
        )
        if sentence.end_boundary > sentence.boundary:
            sentence.word_start = sentence.boundary
            sentence.word_end = sentence.end_boundary - 1
        else:
            sentence.word_start = -1
            sentence.word_end = -1
        sentence.timing_source = TIMING_PROPORTIONAL_FALLBACK
        sentence.reasons.append(EXC_TEMPORAL_FALLBACK_PROPORTIONAL)
    return ["WordBoundary timing unavailable; proportional timeline flagged"]


def _merge_sentences(
    first: _Sentence,
    second: _Sentence,
    *,
    reason: str,
) -> _Sentence:
    first.text = f"{first.text} {second.text}".strip()
    first.end = second.end
    first.end_boundary = second.end_boundary
    if first.word_start < 0 <= second.word_start:
        first.word_start = second.word_start
    if second.word_end >= 0:
        first.word_end = max(first.word_end, second.word_end)
    for reason_code in second.reasons:
        if reason_code not in first.reasons:
            first.reasons.append(reason_code)
    if reason not in first.reasons:
        first.reasons.append(reason)
    if second.timing_source != TIMING_WORD_BOUNDARY:
        first.timing_source = second.timing_source
    return first


def _repair_zero_durations(
    sentences: list[_Sentence],
    narration_end: float,
    tolerance: float,
) -> list[_Sentence]:
    """Merge zero/negative-duration sentences instead of inventing cuts."""

    positive = [sentence for sentence in sentences if sentence.duration > tolerance]
    if not positive:
        raise SemanticSegmentationError(
            "all sentence spans collapsed to zero duration; refusing to invent "
            "a timeline"
        )

    merged: list[_Sentence] = []
    pending: _Sentence | None = None
    for sentence in sentences:
        if sentence.duration <= tolerance:
            if merged:
                _merge_sentences(
                    merged[-1], sentence, reason=EXC_ZERO_DURATION_SENTENCE_MERGED
                )
            elif pending is None:
                pending = sentence
            else:
                pending = _merge_sentences(
                    pending, sentence, reason=EXC_ZERO_DURATION_SENTENCE_MERGED
                )
            continue
        if pending is not None:
            sentence = _merge_sentences(
                pending, sentence, reason=EXC_ZERO_DURATION_SENTENCE_MERGED
            )
            pending = None
        merged.append(sentence)
    if pending is not None:
        if merged:
            _merge_sentences(
                merged[-1], pending, reason=EXC_ZERO_DURATION_SENTENCE_MERGED
            )
        else:
            raise SemanticSegmentationError("cannot repair the sentence timeline")

    # Keep the real narration boundaries after merging.
    if merged:
        merged[0].start = 0.0
        merged[-1].end = narration_end
        for index, sentence in enumerate(merged):
            sentence.start = max(sentence.start, 0.0)
            if index + 1 < len(merged):
                sentence.end = max(sentence.start, merged[index + 1].start)
            else:
                sentence.end = max(sentence.start, narration_end)
    return merged


# ── Grouping: preferred 1–2 sentences, exceptions when limits conflict ──


def _group_duration(group: Sequence[_Sentence]) -> float:
    if not group:
        return 0.0
    return float(group[-1].end) - float(group[0].start)


def _valid_partition(
    group: Sequence[_Sentence],
    floor_min: float,
    soft_max: float,
    tolerance: float,
) -> list[list[_Sentence]] | None:
    """Return a valid 1–2+ chunk partition, or None when the floor blocks it."""

    count = len(group)
    if count < 2:
        return None
    reachable: list[list[int] | None] = [None] * (count + 1)
    reachable[0] = []
    for start in range(count):
        if reachable[start] is None:
            continue
        for end in range(start + 1, count + 1):
            duration = float(group[end - 1].end) - float(group[start].start)
            if duration > soft_max + tolerance:
                break
            if duration < floor_min - 1e-6:
                continue
            if reachable[end] is None:
                reachable[end] = [*reachable[start], end]
    if reachable[count] is None:
        return None
    chunks: list[list[_Sentence]] = []
    start = 0
    for end in reachable[count]:
        chunks.append(list(group[start:end]))
        start = end
    return chunks if len(chunks) > 1 else None


def _initial_groups(
    sentences: Sequence[_Sentence],
    floor_min: float,
    soft_max: float,
    tolerance: float,
) -> list[list[_Sentence]]:
    groups: list[list[_Sentence]] = []
    index = 0
    count = len(sentences)
    while index < count:
        sentence = sentences[index]
        duration = sentence.duration
        if duration > soft_max + tolerance:
            groups.append([sentence])
            index += 1
            continue
        if duration >= floor_min - 1e-6:
            if index + 1 < count:
                combined = float(sentences[index + 1].end) - float(sentence.start)
                if combined <= soft_max + tolerance:
                    groups.append([sentence, sentences[index + 1]])
                    index += 2
                    continue
            groups.append([sentence])
            index += 1
            continue

        end = index
        total = duration
        while total < floor_min - 1e-6 and end + 1 < count:
            end += 1
            total = float(sentences[end].end) - float(sentence.start)
            if total >= floor_min - 1e-6:
                break
        groups.append(list(sentences[index:end + 1]))
        index = end + 1
    return groups


def _merge_below_floor(
    groups: list[list[_Sentence]],
    floor_min: float,
    tolerance: float,
) -> list[list[_Sentence]]:
    result: list[list[_Sentence]] = []
    index = 0
    while index < len(groups):
        group = groups[index]
        if _group_duration(group) < floor_min - 1e-6:
            if result:
                result[-1] = [*result[-1], *group]
            elif index + 1 < len(groups):
                groups[index + 1] = [*group, *groups[index + 1]]
            else:
                result.append(group)
            index += 1
            continue
        result.append(group)
        index += 1
    return result


def _group_reasons(
    group: Sequence[_Sentence],
    *,
    floor_min: float,
    legacy_min: float,
    soft_max: float,
    tolerance: float,
) -> tuple[tuple[str, ...], bool, bool]:
    reasons: list[str] = []
    for sentence in group:
        for reason in sentence.reasons:
            if reason not in reasons:
                reasons.append(reason)
    duration = _group_duration(group)
    if len(group) > 2 and EXC_SHORT_SENTENCES_GROUPED not in reasons:
        reasons.append(EXC_SHORT_SENTENCES_GROUPED)
    requires_policy_decision = False
    if duration > soft_max + tolerance:
        reasons.append(EXC_ABOVE_SOFT_MAX_LIMIT)
        # Soft max is a soft contract; a complete sentence may exceed it when
        # splitting would break semantic integrity.  This is not an unresolved
        # product decision (AGR-015 resolves the hard minimum only).
    if duration < floor_min - 1e-6:
        reasons.append(EXC_BELOW_HARD_MIN_LIMIT)
        requires_policy_decision = True
    ordered = [reason for reason in REASON_ORDER if reason in reasons]
    ordered.extend(reason for reason in reasons if reason not in ordered)
    legacy_min_exception = duration < legacy_min - 1e-6
    return tuple(ordered), requires_policy_decision, legacy_min_exception


def _select_groups(
    sentences: Sequence[_Sentence],
    *,
    floor_min: float,
    soft_max: float,
    tolerance: float,
) -> list[list[_Sentence]]:
    groups = _initial_groups(sentences, floor_min, soft_max, tolerance)
    groups = _merge_below_floor(groups, floor_min, tolerance)

    rebalanced: list[list[_Sentence]] = []
    for group in groups:
        if (
            len(group) > 1
            and _group_duration(group) > soft_max + tolerance
        ):
            partition = _valid_partition(group, floor_min, soft_max, tolerance)
            if partition:
                rebalanced.extend(partition)
                continue
        rebalanced.append(group)
    return rebalanced


def _assign_duration_exception_reasons(
    fragments: Sequence[VisualSceneContract],
    block_infos: Sequence[_BlockInfo],
    legacy_min: float,
) -> list[VisualSceneContract]:
    """Apply the operator-approved AGR-015 duration policy to fragments.

    Every semantic scene below the legacy block minimum must carry at least one
    authorised cause.  The causes are deterministic and serialisable; the
    technical 2 s floor is enforced before this function builds a contract.
    """

    if not fragments:
        return []
    block_tipo = {
        info.parent_block_id: info.tipo for info in block_infos
    }
    groups: dict[str, list[VisualSceneContract]] = {}
    for fragment in fragments:
        groups.setdefault(fragment.parent_block_id, []).append(fragment)
    last_fragment_id = fragments[-1].fragment_id

    updated: list[VisualSceneContract] = []
    for fragment in fragments:
        if fragment.duration < SEMANTIC_DURATION_FLOOR_SEC - 1e-6:
            raise SemanticDurationFloorError(
                f"semantic scene {fragment.fragment_id!r} lasts "
                f"{fragment.duration:.3f}s < {SEMANTIC_DURATION_FLOOR_SEC:.1f}s "
                "technical floor"
            )
        if not fragment.legacy_min_exception:
            updated.append(fragment)
            continue

        group = groups[fragment.parent_block_id]
        reasons: list[str] = [DURATION_EXCEPTION_DOMINANT_SENTENCE]
        if fragment.fragment_id in (group[0].fragment_id, group[-1].fragment_id):
            reasons.append(DURATION_EXCEPTION_BLOCK_BOUNDARY)
        if fragment.fragment_id == last_fragment_id or (
            block_tipo.get(fragment.parent_block_id, "") in ("cierre", "reflexion")
            and fragment.fragment_id == group[-1].fragment_id
        ):
            reasons.append(DURATION_EXCEPTION_NARRATIVE_CLOSURE)
        ordered = tuple(
            reason for reason in DURATION_EXCEPTION_ORDER if reason in reasons
        )
        if not ordered:
            raise SemanticSegmentationError(
                f"semantic scene {fragment.fragment_id!r} uses the legacy minimum "
                "exception without an authorised cause"
            )
        if fragment.duration < legacy_min - 1e-6 and not ordered:
            raise SemanticSegmentationError(
                f"semantic scene {fragment.fragment_id!r} is below {legacy_min:.1f}s "
                "without a duration exception cause"
            )
        updated.append(replace(fragment, duration_exception_reasons=ordered))
    return updated


# ── Public API ───────────────────────────────────────────────────


def _planner(config: Any):
    from pipeline.scene_planner import ScenePlanner

    if config is None:
        try:
            from config import defaults as config  # type: ignore[no-redef]
        except Exception:  # noqa: BLE001 - pure fallback for isolated tests
            config = {}
    return ScenePlanner(config)


def _config_value(config: Any, name: str, default: Any = None) -> Any:
    if config is None:
        return default
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)


def _legacy_scene_min(config: Any) -> float:
    """Legacy block minimum (8 s by default), kept only as exception threshold."""

    try:
        value = float(
            _config_value(config, "SCENE_DURATION_MIN", DEFAULT_LEGACY_SCENE_MIN_SEC)
        )
    except (TypeError, ValueError):
        value = DEFAULT_LEGACY_SCENE_MIN_SEC
    return max(SEMANTIC_DURATION_FLOOR_SEC, value)


def _combine_timing_sources(fragments: Sequence[VisualSceneContract]) -> str:
    sources = {fragment.timing_source for fragment in fragments}
    if TIMING_PROPORTIONAL_FALLBACK in sources:
        return TIMING_PROPORTIONAL_FALLBACK
    if TIMING_INTERPOLATED in sources:
        return TIMING_INTERPOLATED
    if TIMING_REPAIRED_WORD_BOUNDARY in sources:
        return TIMING_REPAIRED_WORD_BOUNDARY
    if TIMING_WORD_COUNT_PARTITION in sources:
        return TIMING_WORD_COUNT_PARTITION
    return TIMING_WORD_BOUNDARY


def segment_narration(
    blocks: Sequence[Mapping[str, Any]],
    word_boundaries: Iterable[Mapping[str, Any]] | None,
    *,
    audio_duration: float | None = None,
    config: Any = None,
    media_type: str | None = None,
    tolerance: float = DEFAULT_TIME_TOLERANCE_SEC,
) -> SegmentationResult:
    """Build visual fragments for one long-form narration.

    Args:
        blocks: Narrative blocks (``texto`` + optional ``asset_idx``,
            ``media_tipo``, ``search_query_en``).  Their order is preserved.
        word_boundaries: Real TTS WordBoundary records (``word`` +
            ``start``/``end`` or ``start_ms``/``end_ms``).
        audio_duration: Real narration MP3 duration in seconds, when known.
        config: Channel config (mapping or namespace) used **only** to read the
            existing scene limits via ``ScenePlanner``.
        media_type: Optional override for every block (defaults per block).
        tolerance: Existing ``SCENE_SYNC_TOLERANCE_SEC`` convention.

    Returns:
        ``SegmentationResult`` with one ``VisualSceneContract`` per fragment.

    Raises:
        SemanticSegmentationError: when no honest timeline can be produced.
    """

    if not blocks:
        raise SemanticSegmentationError("at least one narrative block is required")

    tolerance = max(0.0, float(tolerance))
    block_infos, sentences, tokens = _build_text_model(blocks, media_type=media_type)
    if not sentences:
        raise SemanticSegmentationError("narrative blocks do not contain any text")

    words, word_issues = _normalise_words(word_boundaries, tolerance=tolerance)
    narration_end, end_issues = _narration_end(words, audio_duration, tolerance)
    coverage_issues = _wordboundary_coverage_issues(blocks, words)
    issues: list[str] = [*word_issues, *coverage_issues, *end_issues]

    has_timing = any(word.has_timing for word in words)
    word_blocks, alignment_issues, alignment_source = _assign_words_to_blocks(
        tokens, words, len(block_infos)
    )
    issues.extend(alignment_issues)
    if alignment_source == TIMING_WORD_COUNT_PARTITION:
        issues.append(EXC_BLOCK_ALIGNMENT_FALLBACK)

    anchor_issues = _assign_sentence_word_anchors(
        sentences, tokens, words, word_blocks, block_infos
    )
    issues.extend(anchor_issues)
    total_words = len(words)
    boundaries = _fill_sentence_boundaries(sentences, total_words)

    if not has_timing:
        timeline_issues = _proportional_timeline(
            sentences, boundaries, words, narration_end
        )
    else:
        timeline_issues = _apply_timeline(
            sentences, boundaries, words, narration_end
        )
    issues.extend(timeline_issues)

    if word_issues or coverage_issues:
        for sentence in sentences:
            if any(
                "missing timing" in issue
                or "missing start" in issue
                or "missing end" in issue
                or "WordBoundary stream is incomplete" in issue
                for issue in word_issues
            ) or coverage_issues:
                if EXC_PARTIAL_WORD_BOUNDARIES not in sentence.reasons:
                    sentence.reasons.append(EXC_PARTIAL_WORD_BOUNDARIES)
            if any("overlap" in issue or "end < start" in issue for issue in word_issues):
                if EXC_WORD_BOUNDARY_REPAIRED not in sentence.reasons:
                    sentence.reasons.append(EXC_WORD_BOUNDARY_REPAIRED)
                if sentence.timing_source == TIMING_WORD_BOUNDARY:
                    sentence.timing_source = TIMING_REPAIRED_WORD_BOUNDARY
    if alignment_source == TIMING_WORD_COUNT_PARTITION:
        for sentence in sentences:
            if EXC_BLOCK_ALIGNMENT_FALLBACK not in sentence.reasons:
                sentence.reasons.append(EXC_BLOCK_ALIGNMENT_FALLBACK)
            if sentence.timing_source == TIMING_WORD_BOUNDARY:
                sentence.timing_source = TIMING_WORD_COUNT_PARTITION
    if not has_timing:
        for sentence in sentences:
            if EXC_MISSING_WORD_BOUNDARIES not in sentence.reasons:
                sentence.reasons.append(EXC_MISSING_WORD_BOUNDARIES)

    sentences = _repair_zero_durations(sentences, narration_end, tolerance)

    planner = _planner(config)
    legacy_min = _legacy_scene_min(config)
    floor_min = SEMANTIC_DURATION_FLOOR_SEC
    fragments: list[VisualSceneContract] = []
    seen_ids: set[str] = set()
    order = 0
    index = 0
    while index < len(sentences):
        block_index = sentences[index].block_index
        run_end = index + 1
        while run_end < len(sentences) and sentences[run_end].block_index == block_index:
            run_end += 1
        run = sentences[index:run_end]
        block_info = block_infos[block_index]
        _media_hard_min, soft_max = planner.limits(block_info.media_type)
        groups = _select_groups(
            run, floor_min=floor_min, soft_max=soft_max, tolerance=tolerance
        )

        for local_index, group in enumerate(groups):
            start = float(group[0].start)
            end = float(group[-1].end)
            if end <= start:
                raise SemanticSegmentationError(
                    f"block {block_index} fragment {local_index}: non-positive duration"
                )
            duration = end - start
            if duration < floor_min - 1e-6:
                raise SemanticDurationFloorError(
                    f"block {block_index} fragment {local_index} lasts "
                    f"{duration:.3f}s < {floor_min:.1f}s technical floor; "
                    "the semantic planner cannot produce a valid scene without "
                    "fusing blocks or inventing time"
                )
            reasons, requires_policy, legacy_exception = _group_reasons(
                group,
                floor_min=floor_min,
                legacy_min=legacy_min,
                soft_max=soft_max,
                tolerance=tolerance,
            )
            word_start = min(
                (sentence.word_start for sentence in group if sentence.word_start >= 0),
                default=-1,
            )
            word_end = max(
                (sentence.word_end for sentence in group if sentence.word_end >= 0),
                default=-1,
            )
            if word_start < 0:
                word_end = -1
            timing_source = TIMING_WORD_BOUNDARY
            if any(
                sentence.timing_source == TIMING_PROPORTIONAL_FALLBACK
                for sentence in group
            ):
                timing_source = TIMING_PROPORTIONAL_FALLBACK
            elif any(
                sentence.timing_source == TIMING_INTERPOLATED for sentence in group
            ):
                timing_source = TIMING_INTERPOLATED
            elif any(
                sentence.timing_source == TIMING_REPAIRED_WORD_BOUNDARY
                for sentence in group
            ):
                timing_source = TIMING_REPAIRED_WORD_BOUNDARY
            elif any(
                sentence.timing_source == TIMING_WORD_COUNT_PARTITION
                for sentence in group
            ):
                timing_source = TIMING_WORD_COUNT_PARTITION

            fragment_id = f"{block_info.parent_block_id}:{local_index}"
            if fragment_id in seen_ids:
                raise SemanticSegmentationError(
                    f"duplicate fragment id {fragment_id!r}; parent_block_id values "
                    "must be unique"
                )
            seen_ids.add(fragment_id)
            fragments.append(
                VisualSceneContract(
                    parent_block_id=block_info.parent_block_id,
                    fragment_id=fragment_id,
                    narrative_fragment=" ".join(
                        sentence.text for sentence in group
                    ).strip(),
                    start_time=start,
                    end_time=end,
                    duration=end - start,
                    search_context=block_info.search_context,
                    media_type=block_info.media_type,
                    media_request_id=fragment_id,
                    order=order,
                    sentence_count=len(group),
                    exception_reasons=reasons,
                    requires_policy_decision=requires_policy,
                    timing_source=timing_source,
                    word_start_index=word_start,
                    word_end_index=word_end,
                    duration_policy=SEMANTIC_DURATION_POLICY,
                    duration_floor_sec=floor_min,
                    legacy_min_exception=legacy_exception,
                    duration_exception_reasons=(
                        (DURATION_EXCEPTION_DOMINANT_SENTENCE,)
                        if legacy_exception
                        else ()
                    ),
                )
            )
            order += 1
        index = run_end

    fragments = _assign_duration_exception_reasons(fragments, block_infos, legacy_min)
    _validate_fragments(fragments, narration_end)
    _validate_text_integrity(fragments, block_infos)

    public_sentences = tuple(
        SentenceSpan(
            block_index=sentence.block_index,
            parent_block_id=sentence.parent_block_id,
            sentence_index=sentence.sentence_index,
            text=sentence.text,
            start=sentence.start,
            end=sentence.end,
            word_start_index=sentence.word_start,
            word_end_index=sentence.word_end,
            timing_source=sentence.timing_source,
            exception_reasons=tuple(
                reason for reason in REASON_ORDER if reason in sentence.reasons
            ) + tuple(
                reason for reason in sentence.reasons if reason not in REASON_ORDER
            ),
        )
        for sentence in sentences
    )

    return SegmentationResult(
        fragments=tuple(fragments),
        sentences=public_sentences,
        narration_start=0.0,
        narration_end=narration_end,
        timing_source=_combine_timing_sources(fragments),
        issues=tuple(dict.fromkeys(issues)),
    )


def segment_narration_for_snapshot(
    snapshot: Any,
    blocks: Sequence[Mapping[str, Any]],
    word_boundaries: Iterable[Mapping[str, Any]] | None,
    **kwargs: Any,
) -> SegmentationResult | None:
    """Opt-in gate used by future phases (P02.2).

    A missing/disabled P01.2 snapshot returns ``None`` and never touches the
    narration data, which is how the legacy path stays byte-for-byte in charge
    while the flag is off.
    """

    if snapshot is None or not bool(getattr(snapshot, "enabled", False)):
        return None
    return segment_narration(blocks, word_boundaries, **kwargs)


def _validate_fragments(
    fragments: Sequence[VisualSceneContract],
    narration_end: float,
) -> None:
    if not fragments:
        raise SemanticSegmentationError("segmentation produced no fragments")
    tolerance = 1e-6
    if abs(float(fragments[0].start_time)) > tolerance:
        raise SemanticSegmentationError(
            f"first fragment starts at {fragments[0].start_time}, expected 0"
        )
    cursor = 0.0
    for fragment in fragments:
        if fragment.start_time > cursor + tolerance:
            raise SemanticSegmentationError(
                f"timeline gap before fragment {fragment.fragment_id}: "
                f"{cursor} → {fragment.start_time}"
            )
        if fragment.start_time < cursor - tolerance:
            raise SemanticSegmentationError(
                f"timeline overlap at fragment {fragment.fragment_id}: "
                f"{fragment.start_time} < {cursor}"
            )
        cursor = max(cursor, float(fragment.end_time))
    if abs(cursor - float(narration_end)) > tolerance:
        raise SemanticSegmentationError(
            f"fragment timeline ends at {cursor}, narration ends at {narration_end}"
        )


def _validate_text_integrity(
    fragments: Sequence[VisualSceneContract],
    block_infos: Sequence[_BlockInfo],
) -> None:
    expected = [
        token
        for block in block_infos
        for token in (_norm_token(piece) for piece in re.findall(r"\S+", block.text))
        if token
    ]
    actual = [
        token
        for fragment in fragments
        for token in (
            _norm_token(piece) for piece in re.findall(r"\S+", fragment.narrative_fragment)
        )
        if token
    ]
    if expected != actual:
        raise SemanticSegmentationError(
            "fragment text does not preserve the narration words or their order"
        )


__all__ = [
    "EXC_ABOVE_SOFT_MAX_LIMIT",
    "EXC_BELOW_HARD_MIN_LIMIT",
    "EXC_BLOCK_ALIGNMENT_FALLBACK",
    "EXC_MISSING_WORD_BOUNDARIES",
    "EXC_PARTIAL_WORD_BOUNDARIES",
    "EXC_SENTENCE_TIMING_INTERPOLATED",
    "EXC_SHORT_SENTENCES_GROUPED",
    "EXC_TEMPORAL_FALLBACK_PROPORTIONAL",
    "EXC_WORD_BOUNDARY_REPAIRED",
    "EXC_ZERO_DURATION_SENTENCE_MERGED",
    "NarrationWord",
    "REASON_ORDER",
    "SegmentationResult",
    "SemanticSegmentationError",
    "SentenceSpan",
    "TIMING_INTERPOLATED",
    "TIMING_PROPORTIONAL_FALLBACK",
    "TIMING_REPAIRED_WORD_BOUNDARY",
    "TIMING_UNAVAILABLE",
    "TIMING_WORD_BOUNDARY",
    "TIMING_WORD_COUNT_PARTITION",
    "segment_narration",
    "segment_narration_for_snapshot",
    "split_sentences",
]
