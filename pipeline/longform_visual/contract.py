"""Typed, validated and serialisable scene contract for the long-form boundary.

The contract is built **from existing scene ranges** (legacy blocks or
`VideoEditor._compute_block_ranges` output). It does not create new fragments,
change timings or call any provider. It is intentionally provider-agnostic so
P02–P05 can consume it later without leaking provider details into the scene
identity.

Timing tolerance reuses the project's existing ``SCENE_SYNC_TOLERANCE_SEC``
(default 0.15 s). No extra precision is invented.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

DEFAULT_TIME_TOLERANCE_SEC = 0.15
ALLOWED_MEDIA_TYPES = frozenset({"image", "video", "placeholder", "unknown"})
ALLOWED_TIMING_SOURCES = frozenset({
    "word_boundary",
    "repaired_word_boundary",
    "word_count_partition",
    "interpolated",
    "proportional_fallback",
    "unavailable",
})
ALLOWED_DURATION_POLICIES = frozenset({"legacy", "semantic_floor_2s"})

# AGR-015 (operator-approved): semantic long-form scenes may be shorter than
# the legacy 8 s block minimum, but never below the 2 s technical floor.  Every
# such scene must carry at least one of these causes.
DURATION_EXCEPTION_DOMINANT_SENTENCE = "dominant_complete_sentence"
DURATION_EXCEPTION_NARRATIVE_CLOSURE = "narrative_closure"
DURATION_EXCEPTION_BLOCK_BOUNDARY = "block_boundary"
DURATION_EXCEPTION_ORDER = (
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
)
ALLOWED_DURATION_EXCEPTION_REASONS = frozenset(DURATION_EXCEPTION_ORDER)
SEMANTIC_DURATION_FLOOR_SEC = 2.0

_IMAGE_TYPES = frozenset({"imagen", "image", "photo", "foto", "stock_image", "ai_image"})
_VIDEO_TYPES = frozenset({"video", "clip", "stock_video"})
_PLACEHOLDER_TYPES = frozenset({"placeholder", "none", "sin_media"})


class VisualContractError(ValueError):
    """Raised when a scene cannot be represented by the visual contract."""


def _as_float(value: Any, field: str) -> float:
    if value is None or isinstance(value, bool):
        raise VisualContractError(f"{field} must be a number, got {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise VisualContractError(f"{field} must be a number, got {value!r}") from exc


def _seconds(scene: Mapping[str, Any], prefix: str) -> float | None:
    """Read ``start``/``end`` (seconds) or legacy ``start_ms``/``end_ms``."""
    value = scene.get(prefix)
    if value is not None:
        return _as_float(value, prefix)
    value_ms = scene.get(f"{prefix}_ms")
    if value_ms is not None:
        return _as_float(value_ms, f"{prefix}_ms") / 1000.0
    return None


def _normalise_media_type(scene: Mapping[str, Any]) -> str:
    raw = scene.get("media_type")
    if raw is None:
        raw = scene.get("media_tipo")
    if raw is None:
        return "image"
    normalised = str(raw).strip().lower()
    if normalised in _IMAGE_TYPES:
        return "image"
    if normalised in _VIDEO_TYPES:
        return "video"
    if normalised in _PLACEHOLDER_TYPES:
        return "placeholder"
    # Legacy values are tolerated as opaque, never silently renamed to image.
    return "unknown"


@dataclass(frozen=True)
class VisualSceneContract:
    """One visual request for one final scene.

    ``parent_block_id`` is the original narrative block (legacy ``asset_idx``).
    ``fragment_id`` / ``media_request_id`` are stable within the generation;
    sub-scenes already receive ``"<block>:<index>"`` from the timing layer.
    """

    parent_block_id: str
    fragment_id: str
    narrative_fragment: str
    start_time: float
    end_time: float
    duration: float
    search_context: str
    media_type: str
    media_request_id: str
    # ── P02.1 additive metadata (optional; legacy payloads round-trip) ──
    # ``order`` is the fragment position in the narration, while
    # ``sentence_count`` records how many complete sentences were grouped.
    # ``exception_reasons`` holds the historical P02.1 semantic exceptions.
    # AGR-015 duration exceptions live in ``legacy_min_exception`` +
    # ``duration_exception_reasons`` so they are never confused with the
    # historical reasons.  ``timing_source`` and the inclusive WordBoundary
    # indexes keep the fragment traceable to the authoritative timeline.
    order: int = 0
    sentence_count: int = 1
    exception_reasons: tuple[str, ...] = ()
    requires_policy_decision: bool = False
    timing_source: str = "word_boundary"
    word_start_index: int = -1
    word_end_index: int = -1
    # ── P02.3 AGR-015 duration policy (additive) ──
    duration_policy: str = "legacy"
    duration_floor_sec: float = 0.0
    legacy_min_exception: bool = False
    duration_exception_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not str(self.parent_block_id).strip():
            raise VisualContractError("parent_block_id is required")
        if not str(self.fragment_id).strip():
            raise VisualContractError("fragment_id is required")
        if not str(self.media_request_id).strip():
            raise VisualContractError("media_request_id is required")
        if self.media_type not in ALLOWED_MEDIA_TYPES:
            raise VisualContractError(
                f"media_type {self.media_type!r} is not one of {sorted(ALLOWED_MEDIA_TYPES)}"
            )
        start = _as_float(self.start_time, "start_time")
        end = _as_float(self.end_time, "end_time")
        duration = _as_float(self.duration, "duration")
        if start < 0.0:
            raise VisualContractError(f"start_time must be >= 0, got {start}")
        if end <= start:
            raise VisualContractError(
                f"end_time ({end}) must be greater than start_time ({start})"
            )
        if duration <= 0.0:
            raise VisualContractError(f"duration must be > 0, got {duration}")
        if int(self.order) < 0:
            raise VisualContractError(f"order must be >= 0, got {self.order}")
        if int(self.sentence_count) < 1:
            raise VisualContractError(
                f"sentence_count must be >= 1, got {self.sentence_count}"
            )
        if self.timing_source not in ALLOWED_TIMING_SOURCES:
            raise VisualContractError(
                f"timing_source {self.timing_source!r} is not one of "
                f"{sorted(ALLOWED_TIMING_SOURCES)}"
            )
        reasons = self.exception_reasons
        if isinstance(reasons, str):
            reasons = (reasons,) if reasons.strip() else ()
        else:
            reasons = tuple(str(reason) for reason in (reasons or ()) if str(reason).strip())
        object.__setattr__(self, "exception_reasons", reasons)
        start_word = int(self.word_start_index)
        end_word = int(self.word_end_index)
        if (start_word == -1) != (end_word == -1):
            raise VisualContractError(
                "word_start_index and word_end_index must both be -1 or both be >= 0"
            )
        if start_word != -1 and (start_word < 0 or end_word < start_word):
            raise VisualContractError(
                "word indexes must satisfy 0 <= word_start_index <= word_end_index"
            )
        object.__setattr__(self, "word_start_index", start_word)
        object.__setattr__(self, "word_end_index", end_word)
        if self.duration_policy not in ALLOWED_DURATION_POLICIES:
            raise VisualContractError(
                f"duration_policy {self.duration_policy!r} is not one of "
                f"{sorted(ALLOWED_DURATION_POLICIES)}"
            )
        floor = _as_float(self.duration_floor_sec, "duration_floor_sec")
        if floor < 0.0:
            raise VisualContractError("duration_floor_sec must be >= 0")
        if self.duration_policy == "semantic_floor_2s" and floor < SEMANTIC_DURATION_FLOOR_SEC:
            raise VisualContractError(
                "semantic_floor_2s duration_policy requires duration_floor_sec >= 2.0"
            )
        duration_reasons = self.duration_exception_reasons
        if isinstance(duration_reasons, str):
            duration_reasons = (duration_reasons,) if duration_reasons.strip() else ()
        else:
            duration_reasons = tuple(
                str(reason) for reason in (duration_reasons or ()) if str(reason).strip()
            )
        invalid = set(duration_reasons) - ALLOWED_DURATION_EXCEPTION_REASONS
        if invalid:
            raise VisualContractError(
                f"invalid duration exception reasons: {sorted(invalid)}"
            )
        if self.legacy_min_exception and not duration_reasons:
            raise VisualContractError(
                "legacy_min_exception requires at least one duration exception reason"
            )
        if duration_reasons and not self.legacy_min_exception:
            raise VisualContractError(
                "duration exception reasons require legacy_min_exception=True"
            )
        if self.duration_policy == "semantic_floor_2s" and duration < floor - 1e-6:
            raise VisualContractError(
                f"semantic scene duration {duration} is below the technical floor {floor}"
            )
        object.__setattr__(self, "duration_floor_sec", floor)
        object.__setattr__(self, "duration_exception_reasons", duration_reasons)

    def duration_matches_tolerance(self, tolerance: float = DEFAULT_TIME_TOLERANCE_SEC) -> bool:
        if tolerance < 0.0:
            raise VisualContractError("tolerance must be >= 0")
        expected = float(self.end_time) - float(self.start_time)
        return abs(float(self.duration) - expected) <= float(tolerance) + 1e-9

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_block_id": str(self.parent_block_id),
            "fragment_id": str(self.fragment_id),
            "narrative_fragment": str(self.narrative_fragment),
            "start_time": float(self.start_time),
            "end_time": float(self.end_time),
            "duration": float(self.duration),
            "search_context": str(self.search_context),
            "media_type": str(self.media_type),
            "media_request_id": str(self.media_request_id),
            "order": int(self.order),
            "sentence_count": int(self.sentence_count),
            "exception_reasons": list(self.exception_reasons),
            "requires_policy_decision": bool(self.requires_policy_decision),
            "timing_source": str(self.timing_source),
            "word_start_index": int(self.word_start_index),
            "word_end_index": int(self.word_end_index),
            "duration_policy": str(self.duration_policy),
            "duration_floor_sec": float(self.duration_floor_sec),
            "legacy_min_exception": bool(self.legacy_min_exception),
            "duration_exception_reasons": list(self.duration_exception_reasons),
        }

    @classmethod
    def from_dict(
        cls,
        payload: Mapping[str, Any],
        *,
        tolerance: float = DEFAULT_TIME_TOLERANCE_SEC,
    ) -> "VisualSceneContract":
        if not isinstance(payload, Mapping):
            raise VisualContractError("visual contract payload must be a mapping")
        try:
            contract = cls(
                parent_block_id=str(payload["parent_block_id"]),
                fragment_id=str(payload["fragment_id"]),
                narrative_fragment=str(payload.get("narrative_fragment", "")),
                start_time=payload["start_time"],
                end_time=payload["end_time"],
                duration=payload["duration"],
                search_context=str(payload.get("search_context", "")),
                media_type=str(payload.get("media_type", "unknown")),
                media_request_id=str(payload["media_request_id"]),
                order=payload.get("order", 0),
                sentence_count=payload.get("sentence_count", 1),
                exception_reasons=payload.get("exception_reasons", ()),
                requires_policy_decision=bool(payload.get("requires_policy_decision", False)),
                timing_source=str(payload.get("timing_source", "word_boundary")),
                word_start_index=payload.get("word_start_index", -1),
                word_end_index=payload.get("word_end_index", -1),
                duration_policy=str(payload.get("duration_policy", "legacy")),
                duration_floor_sec=payload.get("duration_floor_sec", 0.0),
                legacy_min_exception=bool(payload.get("legacy_min_exception", False)),
                duration_exception_reasons=payload.get("duration_exception_reasons", ()),
            )
        except KeyError as exc:
            raise VisualContractError(f"missing contract field: {exc}") from exc
        if not contract.duration_matches_tolerance(tolerance):
            raise VisualContractError(
                "duration does not match end_time - start_time within tolerance "
                f"{tolerance}s"
            )
        return contract


def build_visual_contract(
    scene: Mapping[str, Any],
    index: int = 0,
    *,
    tolerance: float = DEFAULT_TIME_TOLERANCE_SEC,
) -> VisualSceneContract:
    """Build one validated contract from a legacy/final scene range."""
    if not isinstance(scene, Mapping):
        raise VisualContractError(f"scene {index} must be a mapping")

    parent_raw = scene.get("asset_idx")
    if parent_raw is None:
        parent_raw = scene.get("block_idx")
    if parent_raw is None:
        parent_raw = index
    parent_block_id = str(parent_raw)

    media_request_id = str(scene.get("media_request_id") or "").strip()
    if not media_request_id:
        media_request_id = f"{parent_block_id}:{index}"

    fragment_id = str(scene.get("fragment_id") or media_request_id)

    narrative_fragment = str(
        scene.get("fragment_text")
        or scene.get("query_context")
        or scene.get("texto")
        or scene.get("narrative_fragment")
        or ""
    )

    start = _seconds(scene, "start")
    end = _seconds(scene, "end")
    raw_duration = scene.get("duration")
    duration = _as_float(raw_duration, "duration") if raw_duration is not None else None

    if start is None and end is None and duration is None:
        raise VisualContractError(
            f"scene {index} has no start/end/duration timing information"
        )
    if start is None:
        start = 0.0
    if end is None:
        if duration is None:
            raise VisualContractError(f"scene {index} has no end_time or duration")
        end = start + duration
    if duration is None:
        duration = end - start

    if abs(duration - (end - start)) > float(tolerance) + 1e-9:
        raise VisualContractError(
            f"scene {index} duration {duration} does not match end_time - "
            f"start_time ({end - start}) within {tolerance}s"
        )

    search_context = str(
        scene.get("search_query_en")
        or scene.get("search_context")
        or scene.get("query_context")
        or ""
    )

    return VisualSceneContract(
        parent_block_id=parent_block_id,
        fragment_id=fragment_id,
        narrative_fragment=narrative_fragment,
        start_time=start,
        end_time=end,
        duration=duration,
        search_context=search_context,
        media_type=_normalise_media_type(scene),
        media_request_id=media_request_id,
    )


def build_visual_contracts(
    scenes: Iterable[Mapping[str, Any]],
    *,
    tolerance: float = DEFAULT_TIME_TOLERANCE_SEC,
) -> list[VisualSceneContract]:
    """Build one contract per scene and enforce unique media request ids."""
    contracts: list[VisualSceneContract] = []
    seen: set[str] = set()
    for index, scene in enumerate(scenes):
        contract = build_visual_contract(scene, index=index, tolerance=tolerance)
        if contract.media_request_id in seen:
            raise VisualContractError(
                f"duplicate media_request_id {contract.media_request_id!r}"
            )
        seen.add(contract.media_request_id)
        contracts.append(contract)
    return contracts
