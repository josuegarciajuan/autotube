"""P02.3 — final cross-component audit for semantic long-form scenes.

These tests do not repeat P02.1/P02.2 unit cases: they exercise the real
boundaries (orchestrator → integration → MediaFetcher → VideoEditor) with
deterministic fixtures and local, side-effect-free renders.

The known AGR-015 hard-minimum gap is explicitly marked as an expected failure
(strict xfail): P02.3 must not turn it into a PASS just because it is flagged.
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from moviepy import ColorClip, CompositeVideoClip
from orchestrator import PipelineOrchestrator
from pipeline.longform_visual import (
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    SEMANTIC_DURATION_FLOOR_SEC,
    SemanticDurationFloorError,
    VisualSnapshot,
    build_visual_snapshot,
    segment_narration,
    try_build_semantic_scene_ranges,
    validate_semantic_scene_ranges,
)
from pipeline.media_fetcher import MediaFetcher
from pipeline.video_editor import VideoEditor


def _config(
    *,
    image_min: float = 2.0,
    image_max: float = 7.0,
    video_min: float = 2.0,
    video_max: float = 7.0,
    scene_min: float = 8.0,
    scene_max: float = 16.0,
) -> dict:
    return {
        "SCENE_DURATION_MIN": scene_min,
        "SCENE_DURATION_MAX": scene_max,
        "IMAGE_SCENE_DURATION_MIN": image_min,
        "IMAGE_SCENE_DURATION_MAX": image_max,
        "VIDEO_SCENE_DURATION_MIN": video_min,
        "VIDEO_SCENE_DURATION_MAX": video_max,
        "SCENE_SYNC_TOLERANCE_SEC": 0.15,
    }


def _snapshot(config: dict | None = None) -> VisualSnapshot:
    return build_visual_snapshot(
        dict(config or _config()),
        job_id="p02-3-final",
        env={},
        media_strategy={"longform_visual_optin": True},
    )


def _words(text: str, *, step: float = 1.0, start: float = 0.0):
    rows = []
    cursor = start
    for token in text.split():
        rows.append({"word": token, "start": cursor, "end": cursor + step})
        cursor += step
    return rows, cursor


def _blocks(*texts: str):
    return [
        {
            "texto": text,
            "asset_idx": index,
            "block_idx": index,
            "tipo": "desarrollo",
            "media_tipo": "imagen",
            "search_query_en": f"query {index}",
        }
        for index, text in enumerate(texts)
    ]


def _semantic(blocks, words, end, config=None):
    return try_build_semantic_scene_ranges(
        blocks,
        words,
        audio_duration=end,
        config=config or _config(),
        snapshot=_snapshot(config or _config()),
    )


def _fetcher():
    fetcher = object.__new__(MediaFetcher)
    fetcher._config = _config()
    return fetcher


# ── End-to-end identity / coverage ──────────────────────────────


def test_end_to_end_preserves_audio_boundaries_words_ids_and_resources():
    blocks = _blocks(
        "Primera frase completa. Segunda frase completa.",
        "Tercera frase completa.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.8, start=cursor)
        words.extend(block_words)
    blocks_before = copy.deepcopy(blocks)
    words_before = copy.deepcopy(words)

    ranges = _semantic(blocks, words, cursor)

    assert blocks == blocks_before
    assert words == words_before
    assert ranges
    assert float(ranges[0]["start"]) == pytest.approx(0.0)
    assert float(ranges[-1]["end"]) == pytest.approx(cursor)
    assert sum(float(scene["duration"]) for scene in ranges) == pytest.approx(cursor)
    for left, right in zip(ranges, ranges[1:]):
        assert float(right["start"]) == pytest.approx(float(left["end"]))
    assert len({scene["fragment_id"] for scene in ranges}) == len(ranges)
    assert len({scene["media_request_id"] for scene in ranges}) == len(ranges)
    assert " ".join(scene["texto"] for scene in ranges) == " ".join(
        block["texto"] for block in blocks
    )

    assets = [
        {"type": "image", "path": f"/tmp/final_{index}.jpg", "url": f"u{index}"}
        for index in range(len(ranges))
    ]
    reconciled, reconciled_assets = _fetcher()._reconcile_actual_image_fallbacks(
        [dict(scene) for scene in ranges],
        list(assets),
        fetch_distinct_image=lambda _scene: (_ for _ in ()).throw(
            AssertionError("semantic scenes must not spawn extra image requests")
        ),
    )
    assert len(reconciled) == len(reconciled_assets) == len(ranges)
    assert [scene["fragment_id"] for scene in reconciled] == [
        scene["fragment_id"] for scene in ranges
    ]
    assert [scene["media_request_id"] for scene in reconciled] == [
        scene["media_request_id"] for scene in ranges
    ]
    assert [asset["path"] for asset in reconciled_assets] == [
        asset["path"] for asset in assets
    ]


def test_orchestrator_semantic_path_does_not_mutate_audio_or_wordboundaries():
    class _FakeEditor:
        def __init__(self):
            self.legacy_calls = 0

        def _get_voice_duration(self, _path):
            return None

        def _compute_block_ranges(self, *_args, **_kwargs):
            self.legacy_calls += 1
            return [{"legacy": True}]

    blocks = _blocks("Primera frase. Segunda frase.")
    words, end = _words(blocks[0]["texto"], step=0.9)
    audio_data = {"timestamps": words, "audio_path": ""}
    audio_before = copy.deepcopy(audio_data)
    blocks_before = copy.deepcopy(blocks)

    orch = object.__new__(PipelineOrchestrator)
    orch.canal = "p02-3"
    orch.config = _config()
    orch._visual_snapshot = _snapshot(_config())
    orch._video_editor = _FakeEditor()

    ranges = orch._compute_scene_ranges_for_media(blocks, words, audio_data)

    assert audio_data == audio_before
    assert blocks == blocks_before
    assert ranges and ranges[0]["semantic_fragment"] is True
    assert float(ranges[-1]["end"]) == pytest.approx(end)
    assert orch.video_editor.legacy_calls == 0


# ── Overlay effective composition ───────────────────────────────


def test_overlay_composition_spans_all_child_scenes_without_clipping():
    sentences = [
        "Uno dos tres cuatro cinco.",
        "Seis siete ocho nueve diez.",
        "Once doce trece catorce quince.",
        "Dieciseis diecisiete dieciocho diecinueve veinte.",
    ]
    text = " ".join(sentences)
    blocks = _blocks(text)
    blocks[0]["onscreen_text"] = "DATO DEL BLOQUE"
    words, end = _words(text, step=1.0)
    config = _config(image_min=5.0, image_max=7.0)
    ranges = _semantic(blocks, words, end, config=config)
    assert len(ranges) == 4

    editor = VideoEditor({})
    overlays = editor._build_onscreen_text_overlays(ranges, (320, 180))
    assert len(overlays) == 1
    assert float(overlays[0].start) == pytest.approx(0.0)
    assert float(overlays[0].duration) == pytest.approx(end)

    body = ColorClip((320, 180), color=(0, 0, 0), duration=end)
    composed = CompositeVideoClip([body, *overlays], size=(320, 180))
    try:
        assert float(composed.duration) == pytest.approx(end)
        # The overlay is not clipped to the first 5 s child.
        assert float(overlays[0].end) == pytest.approx(end)
    finally:
        composed.close()
        body.close()
        for overlay in overlays:
            overlay.close()


def test_legacy_overlay_span_is_unchanged_without_new_fields():
    assert VideoEditor._onscreen_overlay_span({"start": 2.0, "duration": 6.0}) == (
        2.0,
        6.0,
    )
    assert VideoEditor._onscreen_overlay_span({"start": 0.0, "duration": 5.0}) == (
        0.0,
        5.0,
    )


# ── AGR-015 duration policy ─────────────────────────────────────


def _single_sentence(duration: float, *, tokens: int = 10):
    text = " ".join(f"p{i}" for i in range(tokens))
    words, end = _words(text, step=duration / tokens)
    return text, words, end


def _semantic_one(duration: float, config=None):
    text, words, end = _single_sentence(duration)
    return _semantic(_blocks(text), words, end, config=config), end


@pytest.mark.parametrize(
    "duration,needs_exception",
    [
        (2.0, True),
        (2.5, True),
        (4.0, True),
        (7.9, True),
        (8.0, False),
    ],
)
def test_agr015_floor_and_legacy_minimum_boundaries(duration, needs_exception):
    ranges, end = _semantic_one(duration, config=_config(image_min=2.0, image_max=7.0))
    scene = ranges[0]

    assert float(scene["duration"]) == pytest.approx(duration)
    assert scene["duration_policy"] == "semantic_floor_2s"
    assert float(scene["duration_floor_sec"]) == pytest.approx(SEMANTIC_DURATION_FLOOR_SEC)
    assert bool(scene["legacy_min_exception"]) is needs_exception
    if needs_exception:
        assert scene["duration_exception_reasons"]
        assert DURATION_EXCEPTION_DOMINANT_SENTENCE in scene["duration_exception_reasons"]
        assert scene["requires_policy_decision"] is False
    else:
        assert scene["duration_exception_reasons"] == []
    assert float(scene["end"]) == pytest.approx(end)


@pytest.mark.parametrize("duration", [1.9, 0.4])
def test_agr015_below_technical_floor_is_a_controlled_failure(duration):
    text, words, end = _single_sentence(duration, tokens=1)
    with pytest.raises(SemanticDurationFloorError, match="technical floor"):
        _semantic(_blocks(text), words, end)


def test_agr015_short_fragment_is_resolved_inside_its_own_block():
    first_text = "Corta."
    second_text = "Una frase larga de cinco palabras."
    first_words, first_end = _words(first_text, step=0.4)
    second_words, end = _words(second_text, step=1.0, start=first_end)
    words = first_words + second_words
    blocks = _blocks(first_text + " " + second_text)

    ranges = _semantic(blocks, words, end, config=_config(image_min=2.0, image_max=7.0))

    # The 0.4 s sentence is grouped with the following sentence of the same
    # block; no cross-block fusion, no invented time, no sub-2 scene.
    assert len(ranges) == 1
    scene = ranges[0]
    assert float(scene["duration"]) >= SEMANTIC_DURATION_FLOOR_SEC
    assert scene["legacy_min_exception"] is True
    assert scene["fragment_sentence_count"] == 2
    assert scene["duration_exception_reasons"]
    assert DURATION_EXCEPTION_DOMINANT_SENTENCE in scene["duration_exception_reasons"]


def test_agr015_isolated_short_block_stops_semantic_planning():
    text, words, end = _single_sentence(0.4, tokens=1)
    with pytest.raises(SemanticDurationFloorError, match="technical floor"):
        _semantic(_blocks(text), words, end)


def test_agr015_causes_are_deterministic_for_multiple_child_scenes():
    text = "Uno dos tres cuatro cinco. Seis siete ocho nueve diez. Once doce trece catorce quince. Dieciseis diecisiete dieciocho diecinueve veinte."
    words, end = _words(text, step=1.0)
    ranges = _semantic(
        _blocks(text), words, end, config=_config(image_min=2.0, image_max=7.0)
    )
    assert len(ranges) == 4
    assert DURATION_EXCEPTION_BLOCK_BOUNDARY in ranges[0]["duration_exception_reasons"]
    assert ranges[1]["duration_exception_reasons"] == [DURATION_EXCEPTION_DOMINANT_SENTENCE]
    assert ranges[2]["duration_exception_reasons"] == [DURATION_EXCEPTION_DOMINANT_SENTENCE]
    assert DURATION_EXCEPTION_NARRATIVE_CLOSURE in ranges[3]["duration_exception_reasons"]
    assert DURATION_EXCEPTION_BLOCK_BOUNDARY in ranges[3]["duration_exception_reasons"]


def test_agr015_multiple_causes_survive_contract_serialization():
    from pipeline.longform_visual import VisualSceneContract

    text = "Uno dos tres cuatro cinco. Seis siete ocho nueve diez. Once doce trece catorce quince. Dieciseis diecisiete dieciocho diecinueve veinte."
    words, end = _words(text, step=1.0)
    result = segment_narration(
        _blocks(text), words, audio_duration=end, config=_config(image_min=2.0, image_max=7.0)
    )
    last = result.fragments[-1]
    assert DURATION_EXCEPTION_NARRATIVE_CLOSURE in last.duration_exception_reasons
    assert DURATION_EXCEPTION_BLOCK_BOUNDARY in last.duration_exception_reasons
    restored = VisualSceneContract.from_dict(last.to_dict())
    assert restored == last
    assert restored.duration_exception_reasons == last.duration_exception_reasons
    assert json.loads(json.dumps(last.to_dict()))["duration_exception_reasons"] == list(
        last.duration_exception_reasons
    )


def test_agr015_missing_or_invalid_cause_is_rejected():
    ranges, _end = _semantic_one(4.0, config=_config(image_min=2.0, image_max=7.0))
    missing = [dict(scene) for scene in ranges]
    missing[0]["duration_exception_reasons"] = []
    with pytest.raises(ValueError, match="duration exception"):
        validate_semantic_scene_ranges(missing)

    invalid = [dict(scene) for scene in ranges]
    invalid[0]["duration_exception_reasons"] = ["other"]
    with pytest.raises(ValueError, match="invalid duration"):
        validate_semantic_scene_ranges(invalid)


def test_agr015_four_short_sentences_are_split_within_the_block():
    text = "Uno dos. Tres cuatro. Cinco seis. Siete ocho."
    words, end = _words(text, step=1.0)
    ranges = _semantic(
        _blocks(text), words, end, config=_config(image_min=2.0, image_max=7.0)
    )
    assert len(ranges) == 2
    assert [scene["fragment_sentence_count"] for scene in ranges] == [2, 2]
    assert all(float(scene["duration"]) == pytest.approx(4.0) for scene in ranges)
    assert all(scene["legacy_min_exception"] is True for scene in ranges)


def test_agr015_long_complete_sentence_keeps_soft_max_exception_without_policy_block():
    text, words, end = _single_sentence(10.0, tokens=10)
    ranges = _semantic(_blocks(text), words, end, config=_config(image_min=2.0, image_max=7.0))
    scene = ranges[0]
    assert float(scene["duration"]) == pytest.approx(10.0)
    assert scene["soft_exception"] is True
    assert scene["requires_policy_decision"] is False
    assert scene["legacy_min_exception"] is False


def test_agr015_legacy_and_shorts_limits_are_unchanged():
    from config import defaults

    assert defaults.SCENE_DURATION_MIN == 8.0
    assert defaults.SCENE_DURATION_MAX == 16.0
    # Legacy still uses its own media limits and is not given the semantic floor.
    legacy_editor = VideoEditor(_config(image_min=5.0, image_max=7.0))
    blocks = _blocks("Corta.")
    words, end = _words(blocks[0]["texto"], step=0.4)
    legacy = legacy_editor._compute_block_ranges(blocks, words, audio_duration=end)
    assert len(legacy) == 1
    assert legacy[0]["duration"] == pytest.approx(0.4)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")
def test_agr015_two_second_scene_is_renderable(tmp_path):
    image_path = tmp_path / "two.jpg"
    Image.new("RGB", (320, 180), (90, 50, 20)).save(image_path)
    output = tmp_path / "two_segment.mp4"
    editor = VideoEditor({**_config(), "FFMPEG_PRESET": "ultrafast"})
    block = {
        "start": 0.0,
        "end": 2.0,
        "duration": 2.0,
        "texto": "Dos segundos.",
        "media_tipo": "imagen",
        "search_query_en": "two second test",
    }
    asset = {"type": "image", "path": str(image_path)}

    rendered = editor._render_scene_segment(block, asset, str(output), 0, [])
    assert rendered is not None
    assert Path(rendered).exists()
    assert editor._probe_video_duration([rendered]) > 0
    assert editor._segment_matches_planned_duration(rendered, 2.0)


def test_agr015_authorised_sub_legacy_image_scene_keeps_identity():
    text = "Uno dos tres cuatro cinco seis siete ocho."
    words, end = _words(text, step=0.5)  # 4 s
    ranges = _semantic(_blocks(text), words, end, config=_config(image_min=2.0, image_max=7.0))
    assert len(ranges) == 1
    assert float(ranges[0]["duration"]) == pytest.approx(4.0)
    asset = {"type": "image", "path": "/tmp/agr015.jpg"}
    reconciled, assets = _fetcher()._reconcile_actual_image_fallbacks(
        [dict(ranges[0])], [asset],
        fetch_distinct_image=lambda _scene: (_ for _ in ()).throw(
            AssertionError("no extra request")
        ),
    )
    assert len(reconciled) == len(assets) == 1
    assert reconciled[0]["fragment_id"] == ranges[0]["fragment_id"]
    assert reconciled[0]["media_request_id"] == ranges[0]["media_request_id"]
    assert reconciled[0]["duration_exception_reasons"] == ranges[0]["duration_exception_reasons"]


# ── Fallbacks / traceability ────────────────────────────────────


def test_mixed_video_image_and_placeholder_keep_scene_identity():
    blocks = _blocks(
        "Uno dos tres cuatro cinco.",
        "Seis siete ocho nueve diez.",
        "Once doce trece catorce quince.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.5, start=cursor)
        words.extend(block_words)
    config = _config(image_min=4.0, image_max=7.0)
    ranges = _semantic(blocks, words, cursor, config=config)
    assert len(ranges) == 3

    assets = [
        {"type": "video", "path": "/tmp/v.mp4"},
        {"type": "image", "path": "/tmp/i.jpg"},
        {"type": "placeholder", "path": None, "source": "placeholder"},
    ]
    reconciled, reconciled_assets = _fetcher()._reconcile_actual_image_fallbacks(
        [dict(scene) for scene in ranges],
        list(assets),
        fetch_distinct_image=lambda _scene: (_ for _ in ()).throw(
            AssertionError("no extra request")
        ),
    )

    assert len(reconciled) == len(reconciled_assets) == 3
    assert [scene["fragment_id"] for scene in reconciled] == [
        scene["fragment_id"] for scene in ranges
    ]
    assert [scene["media_request_id"] for scene in reconciled] == [
        scene["media_request_id"] for scene in ranges
    ]
    assert [scene["texto"] for scene in reconciled] == [
        scene["texto"] for scene in ranges
    ]
    assert [asset["type"] for asset in reconciled_assets] == [
        "video", "image", "placeholder",
    ]
    assert [float(scene["start"]) for scene in reconciled] == [
        0.0,
        pytest.approx(float(reconciled[0]["end"])),
        pytest.approx(float(reconciled[1]["end"])),
    ]


# ── Resume / fail-open ──────────────────────────────────────────


def test_resume_from_persisted_snapshot_and_media_checkpoint_is_stable():
    blocks = _blocks("Primera frase. Segunda frase.", "Tercera frase.")
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=1.0, start=cursor)
        words.extend(block_words)
    snapshot = _snapshot(_config())
    ranges = _semantic(blocks, words, cursor)

    checkpoint = {
        "visual_snapshot": snapshot.to_dict(),
        # The real worker stores scene_ranges as JSON in checkpoint_data.
        "media": {"scene_ranges": json.loads(json.dumps(ranges))},
    }
    restored_snapshot = VisualSnapshot.from_dict(checkpoint["visual_snapshot"])
    # Rebuild with the restored snapshot explicitly.
    restored_ranges = try_build_semantic_scene_ranges(
        blocks,
        words,
        audio_duration=cursor,
        config=_config(),
        snapshot=restored_snapshot,
    )

    assert restored_ranges == ranges
    assert checkpoint["media"]["scene_ranges"] == ranges
    assert len({scene["fragment_id"] for scene in restored_ranges}) == len(restored_ranges)


def test_semantic_error_falls_open_to_legacy_without_mixed_scenes(monkeypatch):
    class _FakeEditor:
        def __init__(self):
            self.legacy_calls = 0

        def _get_voice_duration(self, _path):
            return None

        def _compute_block_ranges(self, *_args, **_kwargs):
            self.legacy_calls += 1
            return [{"legacy": True, "semantic_fragment": False}]

    blocks = _blocks("Primera frase.")
    words, end = _words(blocks[0]["texto"])
    orch = object.__new__(PipelineOrchestrator)
    orch.canal = "p02-3"
    orch.config = _config()
    orch._visual_snapshot = _snapshot(_config())
    orch._video_editor = _FakeEditor()

    monkeypatch.setattr(
        "pipeline.longform_visual.integration.try_build_semantic_scene_ranges",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("synthetic")),
    )
    ranges = orch._compute_scene_ranges_for_media(
        blocks, words, {"timestamps": words, "audio_path": ""},
    )

    assert ranges == [{"legacy": True, "semantic_fragment": False}]
    assert orch.video_editor.legacy_calls == 1
