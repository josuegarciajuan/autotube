"""P02.2 — long-form integration of semantic fragments, scenes and resources.

Deterministic and offline: no network, TTS, LLM, providers, DB writes or
production services.  The orchestrator/media-fetcher tests use synthetic scene
lists and fake editors to exercise the integration wiring only.
"""

from __future__ import annotations

import copy
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator import PipelineOrchestrator
from pipeline.longform_visual import (
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    EXC_ABOVE_SOFT_MAX_LIMIT,
    EXC_SHORT_SENTENCES_GROUPED,
    SEMANTIC_SCENE_KEY,
    SemanticDurationFloorError,
    VisualSnapshot,
    build_visual_snapshot,
    resolve_longform_visual_config,
    try_build_semantic_scene_ranges,
    validate_semantic_scene_ranges,
)
from pipeline.media_fetcher import MediaFetcher
from pipeline.video_editor import VideoEditor
import pipeline.video_editor as video_editor_module


def _config(
    *,
    image_min: float = 5.0,
    image_max: float = 7.0,
    video_min: float = 4.0,
    video_max: float = 6.0,
    tolerance: float = 0.15,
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
        "SCENE_SYNC_TOLERANCE_SEC": tolerance,
    }


def _snapshot(enabled: bool = True, config: dict | None = None) -> VisualSnapshot:
    effective = dict(config or _config())
    return build_visual_snapshot(
        effective,
        job_id="p02-2-test",
        env={},
        media_strategy={"longform_visual_optin": enabled},
    )


def _words(text: str, *, step: float = 1.0, start: float = 0.0):
    records = []
    cursor = start
    for token in str(text).split():
        records.append({"word": token, "start": cursor, "end": cursor + step})
        cursor += step
    return records, cursor


def _blocks(*sentences_per_block: str, media_tipo: str = "imagen"):
    blocks = []
    for index, text in enumerate(sentences_per_block):
        blocks.append({
            "texto": text,
            "asset_idx": index,
            "block_idx": index,
            "tipo": "desarrollo",
            "media_tipo": media_tipo,
            "search_query_en": f"query {index}",
        })
    return blocks


def _build(blocks, words, end, snapshot, config=None):
    return try_build_semantic_scene_ranges(
        blocks,
        words,
        audio_duration=end,
        config=config or _config(),
        snapshot=snapshot,
    )


def _assert_contiguous(ranges):
    assert ranges
    assert float(ranges[0]["start"]) == pytest.approx(0.0)
    for left, right in zip(ranges, ranges[1:]):
        assert float(right["start"]) == pytest.approx(float(left["end"]))
    assert all(float(scene["duration"]) > 0 for scene in ranges)


def _fetcher(config: dict | None = None):
    fetcher = object.__new__(MediaFetcher)
    fetcher._config = dict(config or _config())
    return fetcher


def _semantic_scene(
    *,
    duration: float = 10.0,
    media_type: str = "image",
    onscreen_text: str = "",
    overlay_start: float | None = None,
    overlay_end: float | None = None,
):
    scene = {
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "tipo": "desarrollo",
        "media_tipo": media_type,
        "texto": "Una frase narrativa completa.",
        "fragment_text": "Una frase narrativa completa.",
        "search_query_en": "narrative context",
        "media_request_id": "0:0",
        "fragment_id": "0:0",
        "parent_block_id": "0",
        "fragment_index": 0,
        "semantic_fragment": True,
        "semantic_order": 0,
        "semantic_exception_reasons": [EXC_ABOVE_SOFT_MAX_LIMIT],
        "requires_policy_decision": True,
        "onscreen_text": onscreen_text,
    }
    if overlay_start is not None:
        scene["overlay_start"] = overlay_start
    if overlay_end is not None:
        scene["overlay_end"] = overlay_end
    return scene


# ── Integration ─────────────────────────────────────────────────


def test_flag_off_never_invokes_the_semantic_builder(monkeypatch):
    assert resolve_longform_visual_config({}, env={}).enabled is False
    disabled = _snapshot(enabled=False)
    assert disabled.enabled is False

    def forbidden(*_args, **_kwargs):
        raise AssertionError("semantic integration must not run with the flag off")

    monkeypatch.setattr(
        "pipeline.longform_visual.integration.segment_narration_for_snapshot",
        forbidden,
    )
    blocks = _blocks("Primera frase. Segunda frase.")
    words, end = _words(blocks[0]["texto"])

    assert _build(blocks, words, end, disabled) is None
    assert _build(blocks, words, end, None) is None


def test_flag_on_connects_segmenter_and_preserves_fragment_contract():
    blocks = _blocks("Primera frase completa. Segunda frase completa.")
    words, end = _words(blocks[0]["texto"])
    ranges = _build(blocks, words, end, _snapshot())

    assert ranges
    assert len(ranges) == 1
    scene = ranges[0]
    assert scene[SEMANTIC_SCENE_KEY] is True
    assert scene["fragment_id"] == "0:0"
    assert scene["media_request_id"] == "0:0"
    assert scene["parent_block_id"] == "0"
    assert scene["texto"] == blocks[0]["texto"]
    assert scene["fragment_text"] == blocks[0]["texto"]
    assert scene["semantic_order"] == 0
    assert scene["fragment_sentence_count"] == 2
    assert scene["visual_contract"]["fragment_id"] == "0:0"
    assert scene["word_start_index"] == 0
    assert scene["word_end_index"] == len(words) - 1
    assert len(scene["word_timestamps"]) == len(words)


def test_absent_or_invalid_snapshot_is_safe():
    blocks = _blocks("Primera frase.")
    words, end = _words(blocks[0]["texto"])

    assert _build(blocks, words, end, None) is None
    assert _build(blocks, words, end, SimpleNamespace(enabled=False, visual_fields={})) is None
    assert _build(blocks, words, end, SimpleNamespace(enabled=True)) is None
    assert _build(blocks, words, end, SimpleNamespace(enabled=True, visual_fields=None)) is None


def test_resume_with_persisted_snapshot_is_stable_and_idempotent():
    blocks = _blocks(
        "Primera frase completa. Segunda frase completa.",
        "Tercera frase completa.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], start=cursor)
        words.extend(block_words)
    snapshot = _snapshot()
    first = _build(blocks, words, cursor, snapshot)

    restored = VisualSnapshot.from_dict(snapshot.to_dict())
    second = _build(blocks, words, cursor, restored)

    assert first == second
    assert len({scene["fragment_id"] for scene in first}) == len(first)
    assert len({scene["media_request_id"] for scene in first}) == len(first)
    checkpoint = json.loads(json.dumps({"scene_ranges": first}))
    assert checkpoint["scene_ranges"] == first


def test_continuity_and_total_narration_coverage():
    blocks = _blocks(
        "Primera frase corta. Segunda frase corta.",
        "Tercera frase corta. Cuarta frase corta.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.7, start=cursor)
        words.extend(block_words)
    ranges = _build(blocks, words, cursor, _snapshot(config=_config(image_min=2.0, image_max=4.0)))

    _assert_contiguous(ranges)
    assert float(ranges[-1]["end"]) == pytest.approx(cursor)
    assert sum(float(scene["duration"]) for scene in ranges) == pytest.approx(cursor)
    assert len(ranges) == 4


def test_word_boundaries_are_not_mutated_and_are_traceable():
    blocks = _blocks("Primera frase. Segunda frase.")
    words, end = _words(blocks[0]["texto"], step=0.8)
    blocks_before = copy.deepcopy(blocks)
    words_before = copy.deepcopy(words)

    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=2.0, image_max=7.0)))

    assert blocks == blocks_before
    assert words == words_before
    assert ranges[0]["word_timestamps"] == words_before
    assert all(
        left["start"] <= right["start"]
        for left, right in zip(ranges[0]["word_timestamps"], ranges[0]["word_timestamps"][1:])
    )


def test_audio_and_subtitles_are_not_touched_by_the_integration_module():
    source = inspect.getsource(sys.modules["pipeline.longform_visual.integration"])
    for forbidden in ("tts_engine", "AudioSegment", "subprocess", "ffmpeg", ".srt"):
        assert forbidden not in source
    assert "audio_path" not in source


# ── Durations ───────────────────────────────────────────────────


def test_scene_below_legacy_min_at_floor_is_authorised_with_causes():
    blocks = _blocks("Dos palabras.")
    words, end = _words(blocks[0]["texto"], step=1.0)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))

    scene = ranges[0]
    assert scene["duration"] == pytest.approx(2.0)
    assert scene["legacy_min_exception"] is True
    assert scene["hard_min_exception"] is True
    assert scene["requires_policy_decision"] is False
    assert scene["duration_policy"] == "semantic_floor_2s"
    assert scene["duration_floor_sec"] == pytest.approx(2.0)
    assert DURATION_EXCEPTION_DOMINANT_SENTENCE in scene["duration_exception_reasons"]
    assert DURATION_EXCEPTION_NARRATIVE_CLOSURE in scene["duration_exception_reasons"]
    assert DURATION_EXCEPTION_BLOCK_BOUNDARY in scene["duration_exception_reasons"]


def test_scene_below_technical_floor_is_a_controlled_failure():
    blocks = _blocks("Corta.")
    words, end = _words(blocks[0]["texto"], step=0.4)
    with pytest.raises(SemanticDurationFloorError, match="technical floor"):
        _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))


def test_scene_above_soft_max_is_preserved_and_flagged():
    text = " ".join(f"palabra{i}" for i in range(18))
    blocks = _blocks(text)
    words, end = _words(text, step=0.6)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))

    scene = ranges[0]
    assert len(ranges) == 1
    assert scene["soft_exception"] is True
    assert scene["requires_policy_decision"] is False
    assert scene["legacy_min_exception"] is False
    assert EXC_ABOVE_SOFT_MAX_LIMIT in scene["semantic_exception_reasons"]
    assert scene["duration"] == pytest.approx(end)


def test_short_sentences_grouped_in_one_scene_are_traceable():
    blocks = _blocks("Uno. Dos. Tres.")
    words, end = _words(blocks[0]["texto"], step=1.0)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=2.0, image_max=7.0)))

    assert len(ranges) == 1
    assert ranges[0]["fragment_sentence_count"] == 3
    assert EXC_SHORT_SENTENCES_GROUPED in ranges[0]["semantic_exception_reasons"]


def test_long_indivisible_sentence_is_not_split_by_integration_or_fallback():
    text = " ".join(f"palabra{i}" for i in range(18))
    blocks = _blocks(text)
    words, end = _words(text, step=0.6)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))
    assert len(ranges) == 1

    fetcher = _fetcher(_config(image_min=5.0, image_max=7.0))
    called = []
    reconciled, assets = fetcher._reconcile_actual_image_fallbacks(
        ranges,
        [{"type": "image", "path": "/tmp/only.jpg", "url": "only"}],
        fetch_distinct_image=lambda scene: called.append(scene) or {"type": "image", "path": "/tmp/x.jpg"},
    )

    assert called == []
    assert len(reconciled) == 1
    assert reconciled[0]["fragment_id"] == "0:0"
    assert reconciled[0]["duration"] == pytest.approx(ranges[0]["duration"])


def test_intervals_near_limits_are_valid_without_new_numeric_changes():
    blocks = _blocks(
        "uno dos tres cuatro cinco seis siete ocho nueve diez. "
        "once doce trece catorce quince dieciseis diecisiete dieciocho "
        "diecinueve veinte."
    )
    words, end = _words(blocks[0]["texto"], step=0.5)
    config = _config(image_min=5.0, image_max=7.0)
    ranges = _build(blocks, words, end, _snapshot(config=config), config=config)

    assert ranges
    assert [scene["duration"] for scene in ranges] == [pytest.approx(5.0), pytest.approx(5.0)]
    assert all(scene["fragment_sentence_count"] == 1 for scene in ranges)
    assert all(EXC_ABOVE_SOFT_MAX_LIMIT not in r["semantic_exception_reasons"] for r in ranges)
    assert config == _config(image_min=5.0, image_max=7.0)
    assert config["IMAGE_SCENE_DURATION_MIN"] == 5.0
    assert config["IMAGE_SCENE_DURATION_MAX"] == 7.0


# ── Resources / overlays ────────────────────────────────────────


def test_valid_video_resource_is_preserved():
    scene = _semantic_scene(duration=5.0, media_type="video")
    asset = {"type": "video", "path": "/tmp/clip.mp4", "url": "clip"}
    ranges, assets = _fetcher()._reconcile_actual_image_fallbacks(
        [scene], [asset], fetch_distinct_image=lambda _scene: None,
    )

    assert ranges == [scene]
    assert assets == [asset]
    assert ranges[0]["fragment_id"] == "0:0"


def test_failed_video_replaced_by_image_keeps_scene_identity():
    scene = _semantic_scene(duration=10.0, media_type="video")
    scene["fragment_id"] = "4:2"
    scene["media_request_id"] = "4:2"
    scene["parent_block_id"] = "4"
    scene["texto"] = "Texto narrativo original."
    scene["search_query_en"] = "original context"
    asset = {"type": "image", "path": "/tmp/fallback.jpg", "url": "fallback"}

    def must_not_fetch(_scene):
        raise AssertionError("semantic image fallback must not create a second scene")

    ranges, assets = _fetcher()._reconcile_actual_image_fallbacks(
        [scene], [asset], fetch_distinct_image=must_not_fetch,
    )

    assert len(ranges) == 1
    assert len(assets) == 1
    assert assets[0]["path"] == "/tmp/fallback.jpg"
    assert ranges[0]["fragment_id"] == "4:2"
    assert ranges[0]["media_request_id"] == "4:2"
    assert ranges[0]["parent_block_id"] == "4"
    assert ranges[0]["texto"] == "Texto narrativo original."
    assert ranges[0]["search_query_en"] == "original context"
    assert ranges[0]["start"] == 0.0
    assert ranges[0]["end"] == 10.0
    assert ranges[0]["soft_exception"] is True


def test_all_resources_failed_keeps_placeholder_scene_and_position():
    scene = _semantic_scene(duration=4.0)
    placeholder = {"type": "placeholder", "path": None, "duration": None, "source": "placeholder"}
    ranges, assets = _fetcher()._reconcile_actual_image_fallbacks(
        [scene], [placeholder], fetch_distinct_image=lambda _scene: None,
    )

    assert len(ranges) == 1
    assert len(assets) == 1
    assert ranges[0]["fragment_id"] == "0:0"
    assert assets[0]["type"] == "placeholder"
    assert ranges[0]["start"] == 0.0
    assert ranges[0]["end"] == 4.0


def test_scene_and_resource_assignment_is_one_to_one_and_ordered():
    blocks = _blocks(
        "Uno dos tres. Cuatro cinco seis.",
        "Siete ocho nueve. Diez once doce.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=1.0, start=cursor)
        words.extend(block_words)
    ranges = _build(blocks, words, cursor, _snapshot(config=_config(image_min=2.0, image_max=7.0)))
    assets = [
        {"type": "image", "path": f"/tmp/{index}.jpg", "url": f"u{index}"}
        for index in range(len(ranges))
    ]
    reconciled, reconciled_assets = _fetcher()._reconcile_actual_image_fallbacks(
        [dict(scene) for scene in ranges],
        list(assets),
        fetch_distinct_image=lambda _scene: None,
    )

    assert len(reconciled) == len(reconciled_assets) == len(ranges)
    assert [scene["fragment_id"] for scene in reconciled] == [
        scene["fragment_id"] for scene in ranges
    ]
    assert [asset["path"] for asset in reconciled_assets] == [asset["path"] for asset in assets]
    assert len({scene["media_request_id"] for scene in reconciled}) == len(reconciled)


def test_media_fetcher_preserves_the_rich_semantic_contract(monkeypatch):
    blocks = _blocks("Primera frase completa. Segunda frase completa.")
    words, end = _words(blocks[0]["texto"], step=0.8)
    config = SimpleNamespace(
        CANAL_NAME="p02-2-contract",
        MEDIA_STRATEGY={
            "stock_image_pct": 100,
            "video_scene_pct_min": 0,
            "video_scene_pct_max": 0,
            "ai_image_primary": False,
            "ai_image_fallback": False,
            "ai_max_per_video": 0,
            "prefer_video": False,
            "video_providers": [],
        },
        **_config(image_min=2.0, image_max=7.0),
    )
    snapshot = build_visual_snapshot(
        config,
        job_id="p02-2-contract",
        env={},
        media_strategy={**config.MEDIA_STRATEGY, "longform_visual_optin": True},
    )
    ranges = try_build_semantic_scene_ranges(
        blocks, words, audio_duration=end, config=config, snapshot=snapshot,
    )
    assert len(ranges) == 1

    fetcher = MediaFetcher(config=config)
    monkeypatch.setattr(fetcher, "_load_cross_video_filenames", lambda: set())
    monkeypatch.setattr(
        fetcher,
        "_fetch_asset_exhaustive",
        lambda scene, query_pool, want_video, target_dur, ctx, force_images=False: {
            "path": f"/tmp/{scene.get('fragment_id')}.jpg",
            "type": "image",
            "duration": None,
            "source": "pixabay_photo",
        },
    )
    monkeypatch.setattr(
        fetcher, "_try_ai_image_chain",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("AI forbidden")),
    )
    monkeypatch.setattr(
        fetcher, "_try_pollo_scene",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Pollo forbidden")),
    )
    monkeypatch.setattr(
        fetcher, "_llm_relevance_filter",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("LLM forbidden")),
    )

    assets = fetcher.fetch_for_script(
        bloques=blocks,
        scene_ranges=[dict(scene) for scene in ranges],
        visual_snapshot=snapshot,
    )

    assert len(assets) == 1
    assert fetcher._visual_contracts[0].fragment_id == "0:0"
    assert fetcher._visual_contracts[0].sentence_count == 2
    assert len(fetcher._visual_contracts[0].exception_reasons) == 0


def test_one_parent_overlay_is_preserved_without_duplication():
    sentences = [
        "Uno dos tres cuatro cinco.",
        "Seis siete ocho nueve diez.",
        "Once doce trece catorce quince.",
        "Dieciseis diecisiete dieciocho diecinueve veinte.",
    ]
    text = " ".join(sentences)
    blocks = _blocks(text)
    blocks[0]["onscreen_text"] = "DATO CLAVE"
    words, end = _words(text, step=1.0)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))

    assert len(ranges) == 4
    overlays = [scene for scene in ranges if scene.get("onscreen_text")]
    assert len(overlays) == 1
    assert overlays[0]["onscreen_text"] == "DATO CLAVE"
    assert overlays[0]["overlay_start"] == pytest.approx(0.0)
    assert overlays[0]["overlay_end"] == pytest.approx(end)
    assert all(not scene.get("onscreen_text") for scene in ranges[1:])

    # The renderer sees one overlay clip over the parent's original span.
    assert VideoEditor._onscreen_overlay_span(ranges[0]) == pytest.approx((0.0, end))
    assert VideoEditor._onscreen_overlay_span(ranges[1]) == pytest.approx((ranges[1]["start"], ranges[1]["duration"]))


def test_video_editor_creates_exactly_one_overlay_for_multiple_semantic_children(monkeypatch):
    sentences = [
        "Uno dos tres cuatro cinco.",
        "Seis siete ocho nueve diez.",
        "Once doce trece catorce quince.",
        "Dieciseis diecisiete dieciocho diecinueve veinte.",
    ]
    text = " ".join(sentences)
    blocks = _blocks(text)
    blocks[0]["onscreen_text"] = "DATO CLAVE"
    words, end = _words(text, step=1.0)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))
    assert len(ranges) == 4

    class _FakeClip:
        def __init__(self, _array, duration=0):
            self.duration = duration
            self.start = 0.0

        def with_start(self, start):
            self.start = start
            return self

    monkeypatch.setattr(video_editor_module, "ImageClip", _FakeClip)
    monkeypatch.setattr("pipeline.thumbnail_maker._find_font", lambda *_a, **_k: None)

    editor = VideoEditor({})
    clips = editor._build_onscreen_text_overlays(ranges, (320, 180))

    assert len(clips) == 1
    assert clips[0].start == pytest.approx(0.0)
    assert clips[0].duration == pytest.approx(end)


def test_multiple_child_scenes_keep_parent_and_unique_request_ids():
    sentences = [
        "Uno dos tres cuatro cinco.",
        "Seis siete ocho nueve diez.",
        "Once doce trece catorce quince.",
        "Dieciseis diecisiete dieciocho diecinueve veinte.",
    ]
    text = " ".join(sentences)
    blocks = _blocks(text)
    words, end = _words(text, step=1.0)
    ranges = _build(blocks, words, end, _snapshot(config=_config(image_min=5.0, image_max=7.0)))

    assert len(ranges) > 2
    assert {scene["parent_block_id"] for scene in ranges} == {"0"}
    assert all(scene["is_subscene"] is True for scene in ranges)
    assert len({scene["fragment_id"] for scene in ranges}) == len(ranges)
    assert len({scene["media_request_id"] for scene in ranges}) == len(ranges)
    assert [scene["fragment_index"] for scene in ranges] == list(range(len(ranges)))
    assert " ".join(scene["texto"] for scene in ranges) == text


def test_orphan_duplicate_or_gapped_scene_is_rejected():
    blocks = _blocks(
        "Primera frase. Segunda frase. Tercera frase. Cuarta frase.",
        "Quinta frase.",
    )
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], start=cursor)
        words.extend(block_words)
    ranges = _build(blocks, words, cursor, _snapshot(config=_config(image_min=1.0, image_max=4.0)))
    assert len(ranges) >= 3

    duplicate = [dict(scene) for scene in ranges]
    duplicate[1]["fragment_id"] = duplicate[0]["fragment_id"]
    with pytest.raises(ValueError, match="duplicate fragment_id"):
        validate_semantic_scene_ranges(duplicate)

    gapped = [dict(scene) for scene in ranges]
    gapped[1]["start"] = float(gapped[1]["start"]) + 0.5
    gapped[1]["duration"] = float(gapped[1]["end"]) - float(gapped[1]["start"])
    with pytest.raises(ValueError):
        validate_semantic_scene_ranges(gapped)

    orphan = [ranges[0], *ranges[2:]]
    with pytest.raises(ValueError):
        validate_semantic_scene_ranges(orphan)


# ── Orchestrator wiring ─────────────────────────────────────────


class _FakeEditor:
    def __init__(self):
        self.legacy_calls = 0

    def _get_voice_duration(self, _path):
        return None

    def _compute_block_ranges(self, *_args, **_kwargs):
        self.legacy_calls += 1
        return [{"legacy": True}]


def _orchestrator(config: dict, snapshot):
    orch = object.__new__(PipelineOrchestrator)
    orch.canal = "p02-2-test"
    orch.config = config
    orch._visual_snapshot = snapshot
    orch._video_editor = _FakeEditor()
    return orch


def test_orchestrator_uses_semantic_path_when_snapshot_enabled():
    blocks = _blocks("Una frase de tres palabras.")
    words, end = _words(blocks[0]["texto"], step=1.0)
    snapshot = _snapshot(config=_config(image_min=2.0, image_max=10.0))
    orch = _orchestrator(_config(image_min=5.0, image_max=7.0), snapshot)

    ranges = orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})

    assert ranges and ranges[0][SEMANTIC_SCENE_KEY] is True
    assert orch.video_editor.legacy_calls == 0
    assert ranges[0]["legacy_min_exception"] is True
    assert ranges[0]["duration_exception_reasons"]


def test_orchestrator_aborts_floor_violation_instead_of_legacy():
    blocks = _blocks("Corta.")
    words, end = _words(blocks[0]["texto"], step=0.4)
    snapshot = _snapshot(config=_config(image_min=2.0, image_max=7.0))
    orch = _orchestrator(_config(image_min=5.0, image_max=7.0), snapshot)

    with pytest.raises(SemanticDurationFloorError, match="technical floor"):
        orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})
    assert orch.video_editor.legacy_calls == 0


def test_orchestrator_snapshot_wins_over_mutable_config_limits():
    blocks = _blocks("uno dos tres cuatro cinco seis siete ocho nueve")
    words, end = _words(blocks[0]["texto"], step=1.0)
    # Snapshot says soft max 10 s; the mutable channel config says 7 s.
    snapshot = _snapshot(config=_config(image_min=2.0, image_max=10.0, scene_min=8.0))
    orch = _orchestrator(_config(image_min=5.0, image_max=7.0, scene_min=8.0), snapshot)

    ranges = orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})

    assert ranges[0]["soft_exception"] is False
    assert EXC_ABOVE_SOFT_MAX_LIMIT not in ranges[0]["semantic_exception_reasons"]


def test_orchestrator_falls_back_to_legacy_when_snapshot_disabled():
    blocks = _blocks("Primera frase.")
    words, end = _words(blocks[0]["texto"])
    orch = _orchestrator(_config(), None)

    ranges = orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})

    assert ranges == [{"legacy": True}]
    assert orch.video_editor.legacy_calls == 1


def test_orchestrator_falls_back_to_legacy_with_invalid_snapshot():
    blocks = _blocks("Primera frase.")
    words, end = _words(blocks[0]["texto"])
    orch = _orchestrator(_config(), SimpleNamespace(enabled=True))

    ranges = orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})

    assert ranges == [{"legacy": True}]
    assert orch.video_editor.legacy_calls == 1


def test_orchestrator_fails_open_to_legacy_on_semantic_error(monkeypatch):
    blocks = _blocks("Primera frase.")
    words, end = _words(blocks[0]["texto"])
    snapshot = _snapshot()
    orch = _orchestrator(_config(), snapshot)

    def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic semantic failure")

    monkeypatch.setattr(
        "pipeline.longform_visual.integration.try_build_semantic_scene_ranges",
        broken,
    )
    ranges = orch._compute_scene_ranges_for_media(blocks, words, {"timestamps": words})

    assert ranges == [{"legacy": True}]
    assert orch.video_editor.legacy_calls == 1


# ── Regression / isolation ──────────────────────────────────────


def test_legacy_overlay_span_and_optin_defaults_are_unchanged():
    assert VideoEditor._onscreen_overlay_span({"start": 3.0, "duration": 4.0}) == (3.0, 4.0)
    assert VideoEditor._onscreen_overlay_span({"start": 3.0, "duration": 0.0}) == (3.0, 0.0)
    assert build_visual_snapshot({}, job_id="p02-2-default", env={}).enabled is False
    assert resolve_longform_visual_config({}, env={}).enabled is False


def test_shorts_pipeline_does_not_import_p02_2_integration():
    root = Path(__file__).resolve().parent.parent
    for relative in (
        "pipeline/shorts_media.py",
        "pipeline/shorts_renderer.py",
        "pipeline/shorts_native.py",
        "api/services/shorts_worker.py",
        "api/services/shorts_scheduler.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert "longform_visual" not in source, relative
        assert "try_build_semantic_scene_ranges" not in source, relative
        assert "semantic_fragment" not in source, relative


def test_planning_is_idempotent_and_does_not_duplicate_requests():
    blocks = _blocks("Primera frase. Segunda frase.", "Tercera frase.")
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], start=cursor)
        words.extend(block_words)
    snapshot = _snapshot(config=_config(image_min=1.0, image_max=7.0))

    first = _build(blocks, words, cursor, snapshot)
    second = _build(blocks, words, cursor, snapshot)
    assert first == second

    fetcher = _fetcher()
    scene_a = [dict(scene) for scene in first]
    scene_b = [dict(scene) for scene in first]
    assets_a = [{"type": "image", "path": f"/tmp/a{i}.jpg"} for i in range(len(scene_a))]
    assets_b = [{"type": "image", "path": f"/tmp/b{i}.jpg"} for i in range(len(scene_b))]
    reconciled_a, _ = fetcher._reconcile_actual_image_fallbacks(
        scene_a, assets_a, fetch_distinct_image=lambda _s: None,
    )
    reconciled_b, _ = fetcher._reconcile_actual_image_fallbacks(
        scene_b, assets_b, fetch_distinct_image=lambda _s: None,
    )
    assert [s["fragment_id"] for s in reconciled_a] == [s["fragment_id"] for s in reconciled_b]
    assert [s["media_request_id"] for s in reconciled_a] == [
        s["media_request_id"] for s in reconciled_b
    ]
