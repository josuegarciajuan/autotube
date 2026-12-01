"""P02.2 — long-form scene integration for the semantic visual fragments.

This module is the **only** bridge between the P02.1 segmenter and the
long-form visual pipeline.  It is opt-in through the persisted P01.2 snapshot:
without an enabled snapshot the helper returns ``None`` and the legacy
``VideoEditor._compute_block_ranges`` path remains authoritative.

Responsibilities:

* Convert ``VisualSceneContract`` fragments into the scene-range dictionaries
  already consumed by ``MediaFetcher`` and ``VideoEditor``.
* Preserve narrative identity (``fragment_id``, ``parent_block_id``,
  ``media_request_id``), text, order, timing and WordBoundary traceability.
* Expose the effective visual limits from the **snapshot**, not from mutable
  global config, so resuming a job keeps the same policy.
* Associate each parent-block overlay with exactly one semantic scene and with
  the parent block's original time span (no duplicated overlays).
* Validate temporal continuity and reject orphan/duplicated scenes.

It does not split or merge semantic fragments, does not change numeric limits
and does not touch TTS, subtitles, rendering, scheduling, publication or shorts.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping, Sequence

from pipeline.scene_planner import ScenePlanner

from .contract import (
    ALLOWED_DURATION_EXCEPTION_REASONS,
    SEMANTIC_DURATION_FLOOR_SEC,
    VisualSceneContract,
)
from .segmentation import (
    DEFAULT_LEGACY_SCENE_MIN_SEC,
    EXC_ABOVE_SOFT_MAX_LIMIT,
    SegmentationResult,
    SemanticDurationFloorError,
    segment_narration_for_snapshot,
)

logger = logging.getLogger(__name__)

SEMANTIC_SCENE_KEY = "semantic_fragment"


def is_semantic_scene(scene: Mapping[str, Any] | None) -> bool:
    """True only for scenes produced by :func:`build_semantic_scene_ranges`."""

    return bool(scene) and bool(scene.get(SEMANTIC_SCENE_KEY))


class _SnapshotVisualConfig:
    """Read-only view: snapshot visual fields win over mutable channel config.

    ``ScenePlanner`` reads attributes/dict keys.  This wrapper exposes the
    persisted P01.2 ``visual_fields`` first and falls back to the current
    merged config for fields that are not part of the snapshot (e.g.
    ``SCRIPT_STRUCTURE``).
    """

    __slots__ = ("_base", "_fields")

    def __init__(self, base: Any, snapshot: Any):
        self._base = base
        try:
            fields = dict(getattr(snapshot, "visual_fields", {}) or {})
        except Exception:  # noqa: BLE001 - invalid snapshot handled by caller
            fields = {}
        self._fields = fields

    def __getattr__(self, name: str) -> Any:
        if name in self._fields:
            return self._fields[name]
        base = self._base
        if base is None:
            raise AttributeError(name)
        if isinstance(base, Mapping):
            if name in base:
                return base[name]
            raise AttributeError(name)
        return getattr(base, name)

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"SnapshotVisualConfig(fields={sorted(self._fields)})"


def snapshot_visual_config(config: Any, snapshot: Any) -> Any:
    """Return a config view where the persisted snapshot is authoritative."""

    if snapshot is None or not bool(getattr(snapshot, "enabled", False)):
        return config
    return _SnapshotVisualConfig(config, snapshot)


def _config_value(config: Any, name: str, default: Any = None) -> Any:
    if config is None:
        return default
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)


def _default_planner_config(config: Any) -> Any:
    if config is not None:
        return config
    try:
        from config import defaults as config_defaults

        return config_defaults
    except Exception:  # noqa: BLE001 - isolated single-module use
        return {}


def resolve_scene_tolerance(
    config: Any,
    snapshot: Any = None,
    default: float = 0.15,
) -> float:
    """Resolve ``SCENE_SYNC_TOLERANCE_SEC`` from the snapshot first."""

    value = None
    if snapshot is not None and bool(getattr(snapshot, "enabled", False)):
        try:
            value = dict(getattr(snapshot, "visual_fields", {}) or {}).get(
                "SCENE_SYNC_TOLERANCE_SEC"
            )
        except Exception:  # noqa: BLE001
            value = None
    if value is None:
        value = _config_value(config, "SCENE_SYNC_TOLERANCE_SEC", default)
    try:
        tolerance = float(value)
    except (TypeError, ValueError):
        tolerance = float(default)
    return max(0.0, tolerance)


def _parent_block_id(block: Mapping[str, Any], index: int) -> str:
    raw = block.get("asset_idx")
    if raw is None:
        raw = block.get("block_idx")
    if raw is None:
        raw = index
    return str(raw)


def _block_lookup(blocks: Sequence[Mapping[str, Any]]) -> dict[str, tuple[int, Mapping[str, Any]]]:
    lookup: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for index, block in enumerate(blocks):
        parent_id = _parent_block_id(block, index)
        if parent_id in lookup:
            raise ValueError(
                f"duplicate parent_block_id {parent_id!r}; semantic scene identity "
                "would be ambiguous"
            )
        lookup[parent_id] = (index, block)
    return lookup


def _scene_media_type(block: Mapping[str, Any], fragment: VisualSceneContract) -> str:
    """Keep legacy ``imagen``/``video`` strings used by media_fetcher/editor."""

    raw = block.get("media_tipo", block.get("media_type"))
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    return "video" if fragment.media_type == "video" else "imagen"


def _accepted_word_boundaries(
    word_boundaries: Iterable[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    return [item for item in (word_boundaries or ()) if isinstance(item, Mapping)]


def _fragment_word_timestamps(
    fragment: VisualSceneContract,
    accepted_words: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    start = int(fragment.word_start_index)
    end = int(fragment.word_end_index)
    if start < 0 or end < start or start >= len(accepted_words):
        return []
    return list(accepted_words[start:min(end + 1, len(accepted_words))])


def _fragment_groups(
    fragments: Sequence[VisualSceneContract],
) -> dict[str, list[VisualSceneContract]]:
    groups: dict[str, list[VisualSceneContract]] = {}
    for fragment in fragments:
        groups.setdefault(fragment.parent_block_id, []).append(fragment)
    return groups


def _overlay_fields(
    block: Mapping[str, Any],
    group: Sequence[VisualSceneContract],
    group_position: int,
) -> dict[str, Any]:
    """One overlay per parent block, spanning the parent's original interval."""

    text = str(block.get("onscreen_text") or "").strip()
    if not text or group_position != 0:
        return {"onscreen_text": ""}
    fields: dict[str, Any] = {"onscreen_text": text}
    if len(group) > 1:
        # The parent produced several semantic children: keep the overlay on
        # the first child but preserve the parent's full temporal span.  The
        # VideoEditor overlay builder honours these optional fields.
        fields["overlay_start"] = float(group[0].start_time)
        fields["overlay_end"] = float(group[-1].end_time)
    return fields


def build_semantic_scene_ranges(
    result: SegmentationResult,
    blocks: Sequence[Mapping[str, Any]],
    word_boundaries: Iterable[Mapping[str, Any]] | None,
    *,
    config: Any = None,
    planner: ScenePlanner | None = None,
    tolerance: float = 0.15,
) -> list[dict[str, Any]]:
    """Convert P02.1 fragments to the existing scene-range contract.

    The returned dictionaries are consumed unchanged by
    ``MediaFetcher.fetch_for_script`` and ``VideoEditor.build_video``.  No
    fragment is split or merged here: doing so would break the logical
    scene/resource identity that P02.2 must preserve.
    """

    if not isinstance(result, SegmentationResult):
        raise TypeError("result must be a SegmentationResult")
    if not result.fragments:
        raise ValueError("semantic segmentation produced no fragments")
    if not blocks:
        raise ValueError("narrative blocks are required")

    tolerance = max(0.0, float(tolerance))
    effective_planner = planner or ScenePlanner(_default_planner_config(config))
    lookup = _block_lookup(blocks)
    groups = _fragment_groups(result.fragments)
    group_positions = {parent_id: 0 for parent_id in groups}
    accepted_words = _accepted_word_boundaries(word_boundaries)
    total_duration = max(0.0, float(result.narration_end) - float(result.narration_start))

    scenes: list[dict[str, Any]] = []
    for fragment in result.fragments:
        parent_id = fragment.parent_block_id
        if parent_id not in lookup:
            raise ValueError(
                f"fragment {fragment.fragment_id!r} references unknown parent "
                f"block {parent_id!r}"
            )
        block_index, block = lookup[parent_id]
        group = groups[parent_id]
        group_position = group_positions[parent_id]
        group_positions[parent_id] += 1

        tipo = str(block.get("tipo", "desarrollo"))
        media_type = _scene_media_type(block, fragment)
        phase_id = effective_planner.resolve_phase(
            {
                "phase_id": block.get("phase_id"),
                "tipo": tipo,
                "start": fragment.start_time,
            },
            total_duration,
        )
        _media_hard_min, soft_max = effective_planner.limits(media_type)
        target_dur = effective_planner.target(phase_id, media_type)
        duration = float(fragment.duration)
        above_soft = (
            EXC_ABOVE_SOFT_MAX_LIMIT in fragment.exception_reasons
            or duration > soft_max + tolerance
        )
        is_subscene = len(group) > 1
        overlay = _overlay_fields(block, group, group_position)

        scene: dict[str, Any] = {
            # ── Existing contract consumed by MediaFetcher/VideoEditor ──
            "start": float(fragment.start_time),
            "end": float(fragment.end_time),
            "duration": duration,
            "tipo": tipo,
            "phase_id": phase_id,
            "texto": fragment.narrative_fragment,
            "fragment_text": fragment.narrative_fragment,
            "query_context": fragment.narrative_fragment,
            "media_tipo": media_type,
            "media_duracion": block.get("media_duracion") or target_dur,
            "search_query_en": (
                fragment.search_context
                or str(block.get("search_query_en", "") or "")
            ),
            "asset_idx": block_index,
            "block_idx": block_index,
            "word_timestamps": _fragment_word_timestamps(fragment, accepted_words),
            "is_subscene": is_subscene,
            "parent_tipo": tipo,
            "target_dur": float(target_dur),
            "soft_exception": bool(above_soft),
            # Backwards-compatible alias for the old field; AGR-015 uses the
            # legacy block minimum (8 s) as the exception threshold.
            "hard_min_exception": bool(fragment.legacy_min_exception),
            "media_request_id": fragment.media_request_id,
            # ── P02.2 semantic identity / traceability ──
            "fragment_id": fragment.fragment_id,
            "parent_block_id": fragment.parent_block_id,
            "fragment_index": group_position,
            "fragment_sentence_count": int(fragment.sentence_count),
            "semantic_fragment": True,
            "semantic_order": int(fragment.order),
            "semantic_exception_reasons": list(fragment.exception_reasons),
            "requires_policy_decision": False,
            "timing_source": fragment.timing_source,
            "word_start_index": int(fragment.word_start_index),
            "word_end_index": int(fragment.word_end_index),
            "duration_policy": fragment.duration_policy,
            "duration_floor_sec": float(fragment.duration_floor_sec),
            "legacy_min_exception": bool(fragment.legacy_min_exception),
            "duration_exception_reasons": list(fragment.duration_exception_reasons),
            "visual_contract": fragment.to_dict(),
        }
        scene.update(overlay)
        scenes.append(scene)

    validate_semantic_scene_ranges(scenes, result)
    logger.info(
        "P02.2 semantic scene ranges: %d fragments from %d blocks "
        "(coverage %.2fs, snapshot policy authoritative)",
        len(scenes),
        len(lookup),
        result.narration_end - result.narration_start,
    )
    return scenes


def validate_semantic_scene_ranges(
    scene_ranges: Sequence[Mapping[str, Any]],
    result: SegmentationResult | None = None,
    *,
    tolerance: float = 1e-6,
) -> None:
    """Reject orphan, duplicate, gapped or non-semantic final scenes."""

    if not scene_ranges:
        raise ValueError("semantic scene ranges cannot be empty")
    seen_media: set[str] = set()
    seen_fragments: set[str] = set()
    previous_end: float | None = None

    for scene in scene_ranges:
        if scene.get(SEMANTIC_SCENE_KEY) is not True:
            raise ValueError("scene is missing the semantic_fragment marker")
        for field in (
            "fragment_id",
            "parent_block_id",
            "media_request_id",
            "texto",
        ):
            if not str(scene.get(field) or "").strip():
                raise ValueError(f"semantic scene is missing {field}")
        try:
            start = float(scene["start"])
            end = float(scene["end"])
            duration = float(scene["duration"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("semantic scene has invalid timing") from exc
        if start < 0.0 or end <= start:
            raise ValueError(
                f"semantic scene {scene.get('fragment_id')!r} has invalid interval"
            )
        if abs(duration - (end - start)) > max(1e-9, float(tolerance)):
            raise ValueError(
                f"semantic scene {scene.get('fragment_id')!r} duration mismatch"
            )
        policy = str(scene.get("duration_policy", "semantic_floor_2s"))
        floor = float(scene.get("duration_floor_sec", SEMANTIC_DURATION_FLOOR_SEC))
        if policy == "semantic_floor_2s" and duration < floor - 1e-6:
            raise SemanticDurationFloorError(
                f"semantic scene {scene.get('fragment_id')!r} lasts {duration:.3f}s "
                f"< {floor:.1f}s technical floor"
            )
        legacy_min_exception = bool(scene.get("legacy_min_exception", False))
        duration_reasons = tuple(scene.get("duration_exception_reasons") or ())
        invalid_reasons = set(duration_reasons) - ALLOWED_DURATION_EXCEPTION_REASONS
        if invalid_reasons:
            raise ValueError(
                f"semantic scene {scene.get('fragment_id')!r} has invalid duration "
                f"exception reasons {sorted(invalid_reasons)}"
            )
        if duration < DEFAULT_LEGACY_SCENE_MIN_SEC - 1e-6:
            if not legacy_min_exception or not duration_reasons:
                raise ValueError(
                    f"semantic scene {scene.get('fragment_id')!r} is below "
                    f"{DEFAULT_LEGACY_SCENE_MIN_SEC:.1f}s without an authorised "
                    "duration exception cause"
                )
        if legacy_min_exception and not duration_reasons:
            raise ValueError(
                f"semantic scene {scene.get('fragment_id')!r} uses the legacy "
                "minimum exception without a cause"
            )
        if duration_reasons and not legacy_min_exception:
            raise ValueError(
                f"semantic scene {scene.get('fragment_id')!r} has duration causes "
                "without legacy_min_exception=True"
            )
        media_id = str(scene["media_request_id"])
        fragment_id = str(scene["fragment_id"])
        if media_id in seen_media:
            raise ValueError(f"duplicate media_request_id {media_id!r}")
        if fragment_id in seen_fragments:
            raise ValueError(f"duplicate fragment_id {fragment_id!r}")
        seen_media.add(media_id)
        seen_fragments.add(fragment_id)
        if previous_end is not None and abs(start - previous_end) > max(1e-6, tolerance):
            raise ValueError(
                f"semantic scene timeline is not contiguous at {fragment_id!r}"
            )
        previous_end = end

    if result is not None:
        if abs(float(scene_ranges[0]["start"]) - float(result.narration_start)) > max(
            1e-6, tolerance
        ):
            raise ValueError("semantic scene timeline does not start at narration start")
        if abs(float(scene_ranges[-1]["end"]) - float(result.narration_end)) > max(
            1e-6, tolerance
        ):
            raise ValueError("semantic scene timeline does not end at narration end")
        expected_ids = [fragment.fragment_id for fragment in result.fragments]
        actual_ids = [str(scene["fragment_id"]) for scene in scene_ranges]
        if expected_ids != actual_ids:
            raise ValueError(
                "semantic scenes do not match the segmented fragments "
                "(orphan, duplicate or reordered scene)"
            )
        for scene, fragment in zip(scene_ranges, result.fragments):
            if str(scene["texto"]) != fragment.narrative_fragment:
                raise ValueError(
                    f"semantic scene {fragment.fragment_id!r} lost its narration text"
                )
            if str(scene["parent_block_id"]) != fragment.parent_block_id:
                raise ValueError(
                    f"semantic scene {fragment.fragment_id!r} lost its parent block"
                )
            if bool(scene.get("legacy_min_exception")) != fragment.legacy_min_exception:
                raise ValueError(
                    f"semantic scene {fragment.fragment_id!r} lost its AGR-015 "
                    "duration exception flag"
                )
            if list(scene.get("duration_exception_reasons") or ()) != list(
                fragment.duration_exception_reasons
            ):
                raise ValueError(
                    f"semantic scene {fragment.fragment_id!r} lost its AGR-015 "
                    "duration exception causes"
                )


def try_build_semantic_scene_ranges(
    blocks: Sequence[Mapping[str, Any]],
    word_boundaries: Iterable[Mapping[str, Any]] | None,
    *,
    audio_duration: float | None,
    config: Any,
    snapshot: Any,
    tolerance: float | None = None,
) -> list[dict[str, Any]] | None:
    """Opt-in entry point used by the long-form orchestrator.

    Returns ``None`` when the snapshot is absent, disabled or invalid.  Any
    failure in segmentation/conversion is raised to the caller, which is
    expected to fail open to the legacy timeline.  The function never mutates
    the input blocks or WordBoundary records.
    """

    if snapshot is None or not bool(getattr(snapshot, "enabled", False)):
        return None
    visual_fields = getattr(snapshot, "visual_fields", None)
    if not isinstance(visual_fields, Mapping):
        # A malformed/foreign snapshot must not silently enable the new path.
        logger.warning("P02.2 ignoring invalid visual snapshot (missing visual_fields)")
        return None

    effective_config = snapshot_visual_config(config, snapshot)
    resolved_tolerance = (
        resolve_scene_tolerance(effective_config, snapshot)
        if tolerance is None
        else max(0.0, float(tolerance))
    )
    result = segment_narration_for_snapshot(
        snapshot,
        blocks,
        word_boundaries,
        audio_duration=audio_duration,
        config=effective_config,
        tolerance=resolved_tolerance,
    )
    if result is None:
        return None
    return build_semantic_scene_ranges(
        result,
        blocks,
        word_boundaries,
        config=effective_config,
        tolerance=resolved_tolerance,
    )


__all__ = [
    "SEMANTIC_SCENE_KEY",
    "build_semantic_scene_ranges",
    "is_semantic_scene",
    "resolve_scene_tolerance",
    "snapshot_visual_config",
    "try_build_semantic_scene_ranges",
    "validate_semantic_scene_ranges",
]
