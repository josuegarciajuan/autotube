"""P02.1 — semantic visual segmentation driven by real WordBoundary timing.

All tests are deterministic and offline: no network, no LLM, no providers, no
database, no TTS and no production service.  They exercise the library in
isolation; P02.1 deliberately does not wire it into the pipeline.
"""

from __future__ import annotations

import inspect
import json
import re
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.longform_visual import (
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    EXC_ABOVE_SOFT_MAX_LIMIT,
    EXC_MISSING_WORD_BOUNDARIES,
    EXC_PARTIAL_WORD_BOUNDARIES,
    EXC_SHORT_SENTENCES_GROUPED,
    EXC_TEMPORAL_FALLBACK_PROPORTIONAL,
    EXC_WORD_BOUNDARY_REPAIRED,
    SegmentationResult,
    SemanticDurationFloorError,
    SemanticSegmentationError,
    VisualSceneContract,
    build_visual_snapshot,
    resolve_longform_visual_config,
    segment_narration,
    segment_narration_for_snapshot,
    split_sentences,
)
from pipeline.longform_visual import segmentation


def _config(
    *,
    image_min: float = 5.0,
    image_max: float = 7.0,
    video_min: float = 4.0,
    video_max: float = 6.0,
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
    }


def _words(text: str, *, step: float = 0.5, start: float = 0.0):
    records = []
    cursor = start
    for token in str(text).split():
        records.append({
            "word": token,
            "start": cursor,
            "end": cursor + step,
        })
        cursor += step
    return records, cursor


def _words_from_spans(tokens: list[str], spans: list[tuple[float, float]]):
    assert len(tokens) == len(spans)
    return [
        {"word": token, "start": start, "end": end}
        for token, (start, end) in zip(tokens, spans)
    ]


def _norm(text: str) -> list[str]:
    return [
        token
        for token in (
            re.sub(r"[^a-z0-9ñ]+", "", piece.lower())
            for piece in re.findall(r"\S+", text)
        )
        if token
    ]


def _assert_contiguous(result: SegmentationResult) -> None:
    report = result.temporal_coverage_report()
    assert report["gaps"] == []
    assert report["overlaps"] == []
    assert report["complete"] is True
    assert result.fragments[0].start_time == pytest.approx(0.0)
    assert result.fragments[-1].end_time == pytest.approx(result.narration_end)
    for left, right in zip(result.fragments, result.fragments[1:]):
        assert right.start_time == pytest.approx(left.end_time)
    assert all(fragment.duration > 0 for fragment in result.fragments)


# ── 1. Short sentence ────────────────────────────────────────────


def test_single_short_sentence_at_technical_floor_uses_agr015_exception():
    text = "Una frase muy corta."
    words, end = _words(text, step=0.5)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen", "search_query_en": "q"}],
        words,
        audio_duration=end,
        config=_config(image_min=5.0, image_max=7.0),
    )

    assert len(result.fragments) == 1
    fragment = result.fragments[0]
    assert fragment.sentence_count == 1
    assert fragment.narrative_fragment == text
    assert fragment.start_time == 0.0
    assert fragment.end_time == pytest.approx(end)
    assert fragment.duration == pytest.approx(2.0)
    assert fragment.requires_policy_decision is False
    assert fragment.duration_policy == "semantic_floor_2s"
    assert fragment.duration_floor_sec == pytest.approx(2.0)
    assert fragment.legacy_min_exception is True
    assert DURATION_EXCEPTION_DOMINANT_SENTENCE in fragment.duration_exception_reasons
    assert DURATION_EXCEPTION_NARRATIVE_CLOSURE in fragment.duration_exception_reasons
    assert DURATION_EXCEPTION_BLOCK_BOUNDARY in fragment.duration_exception_reasons
    assert fragment.timing_source == "word_boundary"
    _assert_contiguous(result)


# ── 2. Two complete sentences ────────────────────────────────────


def test_two_complete_sentences_are_grouped():
    text = "Primera frase completa. Segunda frase completa."
    words, end = _words(text, step=1.0)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert len(result.fragments) == 1
    fragment = result.fragments[0]
    assert fragment.sentence_count == 2
    assert fragment.narrative_fragment == text
    assert EXC_SHORT_SENTENCES_GROUPED not in fragment.exception_reasons
    assert EXC_ABOVE_SOFT_MAX_LIMIT not in fragment.exception_reasons
    assert fragment.requires_policy_decision is False
    _assert_contiguous(result)


# ── 3. Three or more short sentences ─────────────────────────────


def test_three_short_sentences_are_grouped_with_explicit_reason():
    text = "Uno. Dos. Tres."
    words, end = _words(text, step=1.0)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert len(result.fragments) == 1
    fragment = result.fragments[0]
    assert fragment.sentence_count == 3
    assert EXC_SHORT_SENTENCES_GROUPED in fragment.exception_reasons
    assert fragment.requires_policy_decision is False
    assert fragment.narrative_fragment == text
    _assert_contiguous(result)


# ── 4. One long sentence ─────────────────────────────────────────


def test_long_sentence_is_not_split_without_a_real_boundary():
    text = " ".join(f"palabra{i}" for i in range(18))
    words, end = _words(text, step=0.6)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=5.0, image_max=7.0),
    )

    assert len(result.fragments) == 1
    fragment = result.fragments[0]
    assert fragment.sentence_count == 1
    assert fragment.narrative_fragment == text
    assert EXC_ABOVE_SOFT_MAX_LIMIT in fragment.exception_reasons
    assert fragment.requires_policy_decision is False
    assert fragment.legacy_min_exception is False
    _assert_contiguous(result)


# ── 5. Narration without punctuation ─────────────────────────────


def test_narration_without_punctuation_is_one_valid_sentence():
    text = "esto no tiene puntuacion ni mayusculas en ninguna parte"
    assert split_sentences(text) == [text]
    words, end = _words(text, step=0.8)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=4.0, image_max=7.0),
    )

    assert len(result.fragments) == 1
    assert result.fragments[0].sentence_count == 1
    assert result.fragments[0].narrative_fragment == text
    _assert_contiguous(result)


# ── 6. Ambiguous punctuation, abbreviations and numbers ──────────


def test_sentence_splitter_protects_abbreviations_initials_and_numbers():
    assert split_sentences(
        "El Dr. García llegó a las 3.5 horas. Después habló con la Sra. López."
    ) == [
        "El Dr. García llegó a las 3.5 horas.",
        "Después habló con la Sra. López.",
    ]
    assert split_sentences(
        "La cifra 1.000 creció en EE. UU. durante el S. XIX. Luego cayó."
    ) == [
        "La cifra 1.000 creció en EE. UU. durante el S. XIX.",
        "Luego cayó.",
    ]
    # Initials are not sentence boundaries.
    assert split_sentences("J. R. R. Tolkien escribió. Otra frase.") == [
        "J. R. R. Tolkien escribió.",
        "Otra frase.",
    ]


# ── 7. Very different sentence durations ─────────────────────────


def test_very_different_sentence_durations_use_real_word_times():
    text = "Corta. Una frase bastante mas larga que la anterior."
    words, end = _words(text, step=0.9)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=10.0),
    )

    assert len(result.fragments) == 1
    fragment = result.fragments[0]
    assert fragment.sentence_count == 2
    assert fragment.duration == pytest.approx(end)
    assert result.sentences[0].duration == pytest.approx(0.9)
    assert result.sentences[1].duration == pytest.approx(end - 0.9)
    _assert_contiguous(result)


# ── 8. Non-uniform WordBoundary timing ───────────────────────────


def test_non_uniform_word_boundaries_are_respected_exactly():
    text = "Primera frase aqui. Segunda frase aqui."
    tokens = text.split()
    spans = [
        (0.0, 1.2), (1.3, 2.9), (3.0, 3.4),
        (4.0, 4.3), (4.4, 6.0), (6.2, 7.5),
    ]
    words = _words_from_spans(tokens, spans)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=8.0,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert [(f.start_time, f.end_time) for f in result.fragments] == [
        (0.0, 4.0),
        (4.0, 8.0),
    ]
    assert [s.word_start_index for s in result.sentences] == [0, 3]
    _assert_contiguous(result)


# ── 9. Incomplete / inconsistent WordBoundary ────────────────────


def test_incomplete_and_inconsistent_word_boundaries_are_repaired_and_flagged():
    text = "Primera frase aquí. Segunda frase aquí. Tercera frase aquí."
    tokens = text.split()
    words = []
    cursor = 0.0
    for index, token in enumerate(tokens):
        if index == 2:
            words.append({"word": token})  # missing timing
            continue
        start = 0.1 if index == 5 else cursor  # out-of-order / overlap
        words.append({"word": token, "start": start, "end": start + 0.5})
        cursor = start + 0.5

    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=5.5,
        config=_config(image_min=2.0, image_max=4.0),
    )

    reasons = {reason for fragment in result.fragments for reason in fragment.exception_reasons}
    assert EXC_PARTIAL_WORD_BOUNDARIES in reasons
    assert EXC_WORD_BOUNDARY_REPAIRED in reasons
    assert any("missing timing" in issue for issue in result.issues)
    assert any("overlap clamped" in issue for issue in result.issues)
    assert result.timing_source == "repaired_word_boundary"
    assert all(fragment.timing_source != "unavailable" for fragment in result.fragments)
    _assert_contiguous(result)


def test_missing_wordboundary_record_is_detected_as_incomplete():
    text = "Primera frase completa. Segunda frase completa."
    tokens = text.split()
    words = []
    cursor = 0.0
    for index, token in enumerate(tokens):
        if index == 3:
            continue  # a whole WordBoundary record is missing
        words.append({"word": token, "start": cursor, "end": cursor + 0.5})
        cursor += 0.5

    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=cursor + 0.5,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert any("WordBoundary stream is incomplete" in issue for issue in result.issues)
    reasons = {reason for fragment in result.fragments for reason in fragment.exception_reasons}
    assert EXC_PARTIAL_WORD_BOUNDARIES in reasons
    _assert_contiguous(result)


# ── 10. Temporal coverage without gaps/overlaps ──────────────────


def test_temporal_coverage_is_contiguous_across_blocks():
    blocks = [
        {"texto": "Frase uno corta. Frase dos corta.", "asset_idx": 0,
         "media_tipo": "imagen", "search_query_en": "q0"},
        {"texto": "Frase tres corta. Frase cuatro corta.", "asset_idx": 1,
         "media_tipo": "imagen", "search_query_en": "q1"},
    ]
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.7, start=cursor)
        words.extend(block_words)

    result = segment_narration(
        blocks,
        words,
        audio_duration=cursor,
        config=_config(image_min=2.0, image_max=4.0),
    )

    assert len(result.fragments) == 4
    _assert_contiguous(result)
    report = result.temporal_coverage_report()
    assert report["covered"] == pytest.approx(report["expected"])
    assert report["expected"] == pytest.approx(cursor)


# ── 11. Text integrity and order ─────────────────────────────────


def test_narration_text_is_preserved_without_loss_or_duplication():
    blocks = [
        {"texto": "El río cruzaba el valle. La niebla cubría todo.", "asset_idx": 0,
         "media_tipo": "imagen"},
        {"texto": "Los viajeros dudaron. Luego siguieron adelante.", "asset_idx": 1,
         "media_tipo": "imagen"},
    ]
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.7, start=cursor)
        words.extend(block_words)

    result = segment_narration(
        blocks,
        words,
        audio_duration=cursor,
        config=_config(image_min=2.0, image_max=5.0),
    )

    expected = _norm(" ".join(block["texto"] for block in blocks))
    actual = _norm(" ".join(fragment.narrative_fragment for fragment in result.fragments))
    assert actual == expected
    assert len(actual) == len(expected)
    _assert_contiguous(result)


# ── 12. Deterministic and unique identifiers ─────────────────────


def test_fragment_ids_are_deterministic_unique_and_ordered():
    blocks = [
        {"texto": "Frase uno aqui. Frase dos aqui.", "asset_idx": 7,
         "media_tipo": "imagen"},
        {"texto": "Frase tres aqui.", "asset_idx": 9, "media_tipo": "video"},
    ]
    words = []
    cursor = 0.0
    for block in blocks:
        block_words, cursor = _words(block["texto"], step=0.8, start=cursor)
        words.extend(block_words)

    first = segment_narration(blocks, words, audio_duration=cursor, config=_config())
    second = segment_narration(blocks, words, audio_duration=cursor, config=_config())

    assert first.to_dict() == second.to_dict()
    assert len({fragment.fragment_id for fragment in first.fragments}) == len(first.fragments)
    assert [fragment.order for fragment in first.fragments] == list(range(len(first.fragments)))
    assert [fragment.parent_block_id for fragment in first.fragments] == ["7", "9"]
    assert [fragment.fragment_id for fragment in first.fragments] == ["7:0", "9:0"]


# ── 13. Exception registry ───────────────────────────────────────


def test_exception_registry_distinguishes_soft_and_hard_limit_conflicts():
    short_text = "Uno. Dos. Tres."
    short_words, short_end = _words(short_text, step=1.0)
    short_result = segment_narration(
        [{"texto": short_text, "media_tipo": "imagen"}],
        short_words,
        audio_duration=short_end,
        config=_config(image_min=2.0, image_max=7.0),
    )
    assert EXC_SHORT_SENTENCES_GROUPED in short_result.fragments[0].exception_reasons
    assert short_result.fragments[0].requires_policy_decision is False

    long_text = " ".join(f"palabra{i}" for i in range(18))
    long_words, long_end = _words(long_text, step=0.6)
    long_result = segment_narration(
        [{"texto": long_text, "media_tipo": "imagen"}],
        long_words,
        audio_duration=long_end,
        config=_config(image_min=5.0, image_max=7.0),
    )
    assert EXC_ABOVE_SOFT_MAX_LIMIT in long_result.fragments[0].exception_reasons
    assert long_result.fragments[0].requires_policy_decision is False
    assert long_result.fragments[0].legacy_min_exception is False

    tiny_text = "Corta."
    tiny_words, tiny_end = _words(tiny_text, step=0.4)
    with pytest.raises(SemanticDurationFloorError, match="technical floor"):
        segment_narration(
            [{"texto": tiny_text, "media_tipo": "imagen"}],
            tiny_words,
            audio_duration=tiny_end,
            config=_config(image_min=5.0, image_max=7.0),
        )


def test_missing_word_boundaries_use_explicit_proportional_fallback():
    text = "Primera frase. Segunda frase. Tercera frase."
    with pytest.raises(SemanticSegmentationError, match="audio_duration"):
        segment_narration(
            [{"texto": text, "media_tipo": "imagen"}],
            [],
            config=_config(image_min=2.0, image_max=4.0),
        )

    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        [],
        audio_duration=6.0,
        config=_config(image_min=2.0, image_max=4.0),
    )
    assert result.timing_source == "proportional_fallback"
    assert EXC_MISSING_WORD_BOUNDARIES in result.fragments[0].exception_reasons
    assert EXC_TEMPORAL_FALLBACK_PROPORTIONAL in result.fragments[0].exception_reasons
    _assert_contiguous(result)


def test_real_audio_tail_is_preserved_without_truncating_narration():
    text = "Una frase con final de audio."
    words, words_end = _words(text, step=0.5)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=words_end + 1.5,
        config=_config(image_min=2.0, image_max=8.0),
    )

    assert result.narration_end == pytest.approx(words_end + 1.5)
    assert result.fragments[-1].end_time == pytest.approx(words_end + 1.5)
    _assert_contiguous(result)


def test_segmenter_does_not_mutate_its_inputs_or_touch_tts_audio():
    blocks = [{"texto": "Primera frase. Segunda frase.", "media_tipo": "imagen"}]
    words, end = _words(blocks[0]["texto"], step=0.8)
    blocks_before = deepcopy(blocks)
    words_before = deepcopy(words)

    segment_narration(
        blocks,
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert blocks == blocks_before
    assert words == words_before
    source = inspect.getsource(segmentation)
    for forbidden in ("tts_engine", "AudioSegment", "subprocess", "ffmpeg"):
        assert forbidden not in source


# ── 14. Compatibility with the P01.2 contract ────────────────────


def test_fragments_are_valid_p01_contracts_and_roundtrip():
    text = "Primera frase corta. Segunda frase corta."
    words, end = _words(text, step=0.8)
    result = segment_narration(
        [{"texto": text, "media_tipo": "imagen", "search_query_en": "q"}],
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=7.0),
    )

    for fragment in result.fragments:
        assert isinstance(fragment, VisualSceneContract)
        assert fragment.duration_matches_tolerance()
        assert fragment.parent_block_id
        assert fragment.fragment_id
        assert fragment.media_request_id
        assert fragment.narrative_fragment
        payload = fragment.to_dict()
        assert set(payload) >= {
            "parent_block_id", "fragment_id", "narrative_fragment",
            "start_time", "end_time", "duration", "search_context",
            "media_type", "media_request_id", "order", "sentence_count",
            "exception_reasons", "requires_policy_decision",
            "timing_source", "word_start_index", "word_end_index",
        }
        assert VisualSceneContract.from_dict(payload) == fragment
        assert json.loads(json.dumps(payload)) == payload

    # A pre-P02.1 payload keeps working with documented defaults.
    legacy = {
        "parent_block_id": "0",
        "fragment_id": "0:0",
        "narrative_fragment": "texto",
        "start_time": 0.0,
        "end_time": 2.0,
        "duration": 2.0,
        "search_context": "q",
        "media_type": "image",
        "media_request_id": "0:0",
    }
    restored = VisualSceneContract.from_dict(legacy)
    assert restored.order == 0
    assert restored.sentence_count == 1
    assert restored.exception_reasons == ()
    assert restored.timing_source == "word_boundary"
    assert restored.word_start_index == -1


# ── 15. Legacy path with the opt-in disabled ─────────────────────


def test_disabled_snapshot_never_runs_the_segmenter(monkeypatch):
    assert resolve_longform_visual_config({}, env={}).enabled is False
    snapshot = build_visual_snapshot({}, job_id="p02-1", env={})
    assert snapshot.enabled is False

    def forbidden(*_args, **_kwargs):
        raise AssertionError("segment_narration must not run while the opt-in is off")

    monkeypatch.setattr(segmentation, "segment_narration", forbidden)
    assert segment_narration_for_snapshot(
        snapshot,
        [{"texto": "Una frase."}],
        [{"word": "Una", "start": 0.0, "end": 0.5}],
        audio_duration=1.0,
    ) is None


def test_enabled_snapshot_is_the_only_opt_in_entry_point():
    snapshot = build_visual_snapshot(
        {},
        job_id="p02-1-enabled",
        env={},
        media_strategy={"longform_visual_optin": True},
    )
    assert snapshot.enabled is True

    text = "Primera frase. Segunda frase."
    words, end = _words(text, step=0.8)
    result = segment_narration_for_snapshot(
        snapshot,
        [{"texto": text, "media_tipo": "imagen"}],
        words,
        audio_duration=end,
        config=_config(image_min=2.0, image_max=7.0),
    )

    assert isinstance(result, SegmentationResult)
    assert result.fragments


def test_legacy_video_editor_path_is_unchanged_and_does_not_import_p02():
    from pipeline.video_editor import VideoEditor

    config = _config()
    editor = VideoEditor(config)
    blocks = [
        {"texto": "Primera frase completa. Segunda frase completa.",
         "tipo": "desarrollo", "media_tipo": "imagen", "search_query_en": "q0"},
        {"texto": "Tercera frase.", "tipo": "cierre",
         "media_tipo": "imagen", "search_query_en": "q1"},
    ]
    timestamps = []
    cursor = 0.0
    for block in blocks:
        for token in block["texto"].split():
            timestamps.append({"word": token, "start": cursor, "end": cursor + 0.5})
            cursor += 0.5

    legacy = editor._compute_block_ranges(blocks, timestamps)

    assert len(legacy) == 1
    assert legacy[0]["start"] == 0.0
    assert legacy[0]["end"] == pytest.approx(cursor)
    assert legacy[0]["texto"] == " ".join(block["texto"] for block in blocks)
    assert legacy[0]["media_request_id"] == "0:0"
    assert legacy[0]["is_subscene"] is False

    source = inspect.getsource(sys.modules["pipeline.video_editor"])
    assert "longform_visual" not in source
    assert "segment_narration" not in source


# ── 16. Shorts are untouched ─────────────────────────────────────


def test_shorts_pipeline_does_not_adopt_semantic_segmentation():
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
        assert "segment_narration" not in source, relative

    from pipeline.shorts_renderer import ShortsRenderer

    for method in (ShortsRenderer.render, ShortsRenderer.render_with_moviepy):
        parameters = inspect.signature(method).parameters
        assert "visual_snapshot" not in parameters
        assert "semantic_fragments" not in parameters
        assert "segments" not in parameters

    shorts_native = (root / "pipeline/shorts_native.py").read_text(encoding="utf-8")
    assert "_compute_block_ranges" in shorts_native
