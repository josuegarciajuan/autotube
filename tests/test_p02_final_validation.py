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
    EXC_BELOW_HARD_MIN_LIMIT,
    VisualSnapshot,
    build_visual_snapshot,
    try_build_semantic_scene_ranges,
)
from pipeline.media_fetcher import MediaFetcher
from pipeline.video_editor import VideoEditor


def _config(
    *,
    image_min: float = 2.0,
    image_max: float = 7.0,
    video_min: float = 2.0,
    video_max: float = 7.0,
) -> dict:
    return {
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


# ── Hard-minimum audit (AGR-015) ────────────────────────────────


def test_legacy_merges_a_short_block_but_semantic_path_keeps_the_hard_min_gap():
    """Characterises the unresolved AGR-015 gap with independent expectations."""

    config = _config(image_min=5.0, image_max=7.0)
    blocks = _blocks(
        "Corta.",
        "Una frase mucho mas larga que ocupa bastante tiempo en la narracion completa.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.4, start=cursor)
        words.extend(block_words)

    legacy_editor = VideoEditor(config)
    legacy = legacy_editor._compute_block_ranges(blocks, words, audio_duration=cursor)
    assert len(legacy) == 1
    assert legacy[0]["duration"] == pytest.approx(cursor)
    assert legacy[0]["duration"] >= config["IMAGE_SCENE_DURATION_MIN"]

    semantic = _semantic(blocks, words, cursor, config=config)
    assert len(semantic) == 2
    assert semantic[0]["duration"] == pytest.approx(0.4)
    assert semantic[0]["hard_min_exception"] is True
    assert EXC_BELOW_HARD_MIN_LIMIT in semantic[0]["semantic_exception_reasons"]


def test_legacy_single_short_block_also_exposes_the_preexisting_hard_min_gap():
    """The min is not an end-to-end renderer guard, even on the legacy path."""

    config = _config(image_min=5.0, image_max=7.0)
    blocks = _blocks("Corta.")
    words, cursor = _words(blocks[0]["texto"], step=0.4)
    legacy = VideoEditor(config)._compute_block_ranges(
        blocks, words, audio_duration=cursor,
    )

    assert len(legacy) == 1
    assert legacy[0]["duration"] == pytest.approx(0.4)
    assert legacy[0]["duration"] < config["IMAGE_SCENE_DURATION_MIN"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "AGR-015 blocker: the semantic opt-in path emits a 0.4 s scene below the "
        "hard minimum instead of using an authorised merge"
    ),
)
def test_semantic_path_should_not_emit_a_scene_below_the_hard_minimum():
    config = _config(image_min=5.0, image_max=7.0)
    blocks = _blocks(
        "Corta.",
        "Una frase mucho mas larga que ocupa bastante tiempo en la narracion completa.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.4, start=cursor)
        words.extend(block_words)
    semantic = _semantic(blocks, words, cursor, config=config)

    assert all(
        float(scene["duration"]) >= config["IMAGE_SCENE_DURATION_MIN"]
        for scene in semantic
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg unavailable")
def test_renderer_accepts_a_short_interval_but_that_does_not_authorise_it(tmp_path):
    """Technical viability only: the product hard-min contract is still open."""

    image_path = tmp_path / "short.jpg"
    Image.new("RGB", (320, 180), (90, 50, 20)).save(image_path)
    output = tmp_path / "short_segment.mp4"
    editor = VideoEditor({**_config(), "FFMPEG_PRESET": "ultrafast"})
    block = {
        "start": 0.0,
        "end": 0.4,
        "duration": 0.4,
        "texto": "Corta.",
        "media_tipo": "imagen",
        "search_query_en": "short test",
    }
    asset = {"type": "image", "path": str(image_path)}

    rendered = editor._render_scene_segment(block, asset, str(output), 0, [])

    assert rendered is not None
    assert Path(rendered).exists()
    assert editor._probe_video_duration([rendered]) > 0
    assert editor._segment_matches_planned_duration(rendered, 0.4)


def test_concat_preserves_the_planned_short_duration_without_audio_loss():
    filter_complex, _label = VideoEditor._build_duration_preserving_concat_filter(
        1, film_grain_opacity=0, vignette_intensity=0,
        planned_durations=[0.4], fps=24,
    )
    assert "tpad=stop_mode=clone" in filter_complex
    assert "trim=start=0:end=0.4" in filter_complex or "trim=start=0:end=0.399" in filter_complex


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
        block_words, cursor = _words(block["texto"], step=0.8, start=cursor)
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
