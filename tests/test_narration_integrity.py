"""Narration integrity regression tests (nov 2026).

Covers the four root causes found in production:
- word-chopping guiones into mid-sentence fragments,
- edge-tts timestamps drifting behind the real audio,
- short stock clips collapsing the render timeline,
- long-form scene ranges dropping inter-block pauses,
- LLM ``segmentos`` omitting whole sentences.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


# ── Script trimming ──────────────────────────────────────────────

def test_sentence_trim_never_cuts_mid_sentence():
    from pipeline.shorts_tts import trim_blocks_sentences

    bloques = [
        {"tipo": "hook", "texto": "Primera frase. Segunda frase."},
        {"tipo": "desarrollo1", "texto": "Uno. Dos. Tres. Cuatro."},
        {"tipo": "desarrollo2", "texto": "Cinco. Seis. Siete. Ocho."},
        {"tipo": "climax", "texto": "Nueve. Diez."},
        {"tipo": "cierre", "texto": "Cierre final."},
    ]
    result, report = trim_blocks_sentences(
        bloques, max_words=8, allow_word_fallback=False,
    )
    assert report["initial_words"] > 8
    for block in result:
        txt = block["texto"].strip()
        assert txt, "no block may be left empty"
        # Every narrated fragment ends at a sentence boundary.
        assert txt.endswith((".", "!", "?", "…")), txt
    assert report["needs_regeneration"] is False


def test_sentence_trim_reports_regeneration_when_impossible():
    from pipeline.shorts_tts import trim_blocks_sentences

    bloques = [
        {"tipo": "hook", "texto": "Una sola frase larga con muchas palabras aqui."},
        {"tipo": "desarrollo1", "texto": "Otra sola frase larga con muchas palabras."},
    ]
    result, report = trim_blocks_sentences(
        bloques, max_words=3, allow_word_fallback=False,
    )
    assert report["needs_regeneration"] is True
    assert all(b["texto"].strip() for b in result)


def test_prepare_short_script_uses_complete_sentences():
    from pipeline.shorts_tts import prepare_short_script

    long = " ".join(["palabra"] * 12) + "."
    script = {
        "tema": "t",
        "titulo": "x",
        "hook_text": "hook",
        "bloques": [
            {"tipo": "hook", "texto": "Frase uno. Frase dos."},
            {"tipo": "desarrollo1", "texto": f"Uno. Dos. {long}"},
            {"tipo": "desarrollo2", "texto": f"Cinco. Seis. {long}"},
            {"tipo": "climax", "texto": f"Nueve. Diez. {long}"},
            {"tipo": "cierre", "texto": "Cierre final."},
        ],
    }
    cfg = {"SHORTS_MAX_DURATION_SEC": 58.0}
    out, errors, report = prepare_short_script(script, cfg, max_words=45)
    assert not [e for e in errors if "too long" in e.lower()], errors
    for b in out["bloques"]:
        assert b["texto"].rstrip().endswith((".", "!", "?", "…"))


# ── segmentos coverage ───────────────────────────────────────────

def test_sanitize_segmentos_rejects_omitted_sentence():
    from pipeline.script_generator import ScriptGenerator

    block = "Uno. Dos. Tres."
    assert ScriptGenerator._sanitize_segmentos(block, [
        {"texto": "Uno. Dos."},
    ]) == []
    ok = ScriptGenerator._sanitize_segmentos(block, [
        {"texto": "Uno. Dos."},
        {"texto": "Tres."},
    ])
    assert len(ok) == 2


def test_segment_coverage_requires_exact_sequence_not_99_percent():
    """A long block missing ONE word must fall back to the full text."""
    from config.voice_resolver import split_block_segments
    from pipeline.script_generator import ScriptGenerator

    words = [f"palabra{i}" for i in range(200)]
    block_text = " ".join(words) + "."
    incomplete = [
        {"texto": " ".join(words[:100]) + "."},
        {"texto": " ".join(words[101:]) + "."},  # drops palabra100
    ]
    assert ScriptGenerator._sanitize_segmentos(block_text, incomplete) == []

    cfg = {
        "EXPRESSIVE_NARRATION": True,
        "PROSODY_PROFILES": {"neutro": {"rate": "+0%", "pitch": "+0Hz"}},
        "TONO_DEFAULT": "neutro",
        "TTS_STRATEGY": {},
    }
    segments = split_block_segments(
        {"tipo": "desarrollo", "texto": block_text, "segmentos": incomplete},
        cfg, expressive=True,
    )
    assert len(segments) == 1
    assert segments[0]["texto"] == block_text


def test_compare_words_detects_omitted_phrase_but_tolerates_noise():
    from pipeline.narration_verify import compare_words

    expected = [f"palabra{i}" for i in range(100)]
    # One recognition substitution in a long text is tolerated.
    noisy = list(expected)
    noisy[40] = "palabrax"
    assert compare_words(expected, noisy)["ok"] is True

    # Five consecutive omitted words is an actual missing phrase.
    omitted = expected[:30] + expected[38:]  # drops 8 consecutive words
    report = compare_words(expected, omitted)
    assert report["ok"] is False
    assert report["max_missing_run"] >= 8
    assert any("palabra30" in span for span in report["missing_spans"])


def test_compare_units_detects_missing_sentence_but_tolerates_splits():
    from pipeline.narration_verify import compare_units, normalize_words

    units = [
        "primera frase con varias palabras para la prueba de integridad",
        "segunda frase que no debe desaparecer del audio narrado",
        "tercera frase final con contenido suficiente para comparar",
    ]
    heard_ok = normalize_words(" ".join(units))
    assert compare_units(units, heard_ok)["ok"] is True

    # Word splits/merges and one proper-noun misrecognition are tolerated.
    noisy = normalize_words(
        "primera frase con varias palabras para la prueba de integridad "
        "segunda frase que nodebe desaparecer del audio narrado "
        "tercera frase final con contenido suficiente para comparar"
    )
    assert compare_units(units, noisy)["ok"] is True

    missing = normalize_words(units[0] + " " + units[2])
    report = compare_units(units, missing)
    assert report["ok"] is False
    assert any("segunda" in item["text"] for item in report["bad_units"])


def test_integrity_marker_round_trip(tmp_path):
    from pipeline import narration_verify as nv

    audio = tmp_path / "narration.mp3"
    audio.write_bytes(b"audio")
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    report = {"ok": True, "coverage": 1.0, "reason": "",
              "missing_spans": [], "max_missing_run": 0}
    nv.write_marker(audio, report, video_path=video)
    assert nv.has_valid_audio_marker(audio)
    assert nv.has_valid_video_marker(video)
    assert nv.find_marker_for_video(video) is not None

    # Replacing the media invalidates the marker.
    video.write_bytes(b"changed")
    assert nv.has_valid_video_marker(video) is False


def test_edge_timestamp_coverage_rejects_partial_stream():
    from pipeline.tts_engine import TTSEngine

    text = "uno dos tres cuatro"
    good = [{"word": w} for w in text.split()]
    partial = [{"word": w} for w in text.split()[:2]]
    assert TTSEngine._timestamps_cover_text(text, good)[0] is True
    assert TTSEngine._timestamps_cover_text(text, partial)[0] is False


def test_edge_timestamp_coverage_ignores_number_spelling():
    """Regresión nov 2026: el texto limpio expande solo ALGUNOS números.

    "1845" se enviaba como "mil ochocientos...", pero "19" se quedaba como
    dígito. Al comparar, el lado esperado expandía los dos y el oído ninguno:
    la cobertura caía a ~0.8% en TODOS los bloques y el TTS moría en bucle.
    """
    from pipeline.tts_engine import TTSEngine

    clean_text = "El 19 de mayo de mil ochocientos cuarenta y cinco zarpó"
    # Edge devuelve el dígito tal cual lo recibió.
    words = [{"word": w} for w in clean_text.split()]
    ok, coverage = TTSEngine._timestamps_cover_text(clean_text, words)
    assert ok is True
    assert coverage >= 0.99


def test_edge_timestamp_coverage_detects_dropped_sentence():
    from pipeline.tts_engine import TTSEngine

    text = ("el barco zarpó de inglaterra con ciento veintinueve hombres "
            "y nunca volvió a puerto")
    words = [{"word": w} for w in text.split()]
    dropped = [w for w in words if w["word"] not in
               ("nunca", "volvió", "a", "puerto")]
    assert TTSEngine._timestamps_cover_text(text, dropped)[0] is False


def test_kokoro_rejects_silent_segment():
    import numpy as np
    from pipeline.kokoro_tts import KokoroTTSEngine

    engine = KokoroTTSEngine({})
    silence = np.zeros(24000, dtype=np.float32)
    with pytest.raises(RuntimeError, match="silent"):
        engine._assert_segment_audio(silence, "uno dos tres cuatro")


def test_split_block_segments_falls_back_when_segments_omit_text():
    from config.voice_resolver import split_block_segments

    cfg = {
        "EXPRESSIVE_NARRATION": True,
        "PROSODY_PROFILES": {"neutro": {"rate": "+0%", "pitch": "+0Hz"}},
        "TONO_DEFAULT": "neutro",
        "TTS_STRATEGY": {},
    }
    bloque = {
        "tipo": "desarrollo",
        "texto": "Uno. Dos. Tres.",
        "segmentos": [{"texto": "Uno. Dos.", "tono": "neutro"}],
    }
    segments = split_block_segments(bloque, cfg, expressive=True)
    assert len(segments) == 1
    assert "Tres." in segments[0]["texto"]


# ── Long-form scene ranges ──────────────────────────────────────

def _ts(words, start_s, step=0.5):
    out = []
    for i, word in enumerate(words):
        s = start_s + i * step
        out.append({"word": word, "start_ms": s * 1000, "end_ms": (s + step) * 1000})
    return out


def test_compute_block_ranges_is_contiguous():
    from pipeline.video_editor import VideoEditor

    editor = VideoEditor({})
    bloques = [
        {"tipo": "hook", "texto": "uno dos"},
        {"tipo": "cierre", "texto": "tres cuatro"},
    ]
    timestamps = _ts(["uno", "dos"], 0.0) + _ts(["tres", "cuatro"], 3.0)
    ranges = editor._compute_block_ranges(
        bloques, timestamps, audio_duration=4.0,
    )
    total = sum(r["duration"] for r in ranges)
    # Contiguous ranges cover the full narration span (including the 1s gap).
    assert total == pytest.approx(4.0, abs=0.2)


def test_compute_block_ranges_rejects_timeline_that_drops_narration():
    from pipeline.video_editor import VideoEditor

    editor = VideoEditor({})
    bloques = [{"tipo": "cierre", "texto": "uno dos"}]
    timestamps = _ts(["uno", "dos"], 0.0)
    with pytest.raises(RuntimeError, match="does not cover the narration"):
        editor._compute_block_ranges(bloques, timestamps, audio_duration=20.0)


def test_subscene_ranges_are_contiguous():
    from pipeline.video_editor import VideoEditor

    editor = VideoEditor({})
    words = [
        {"word": f"w{i}", "start": i * 0.5, "end": (i + 1) * 0.5}
        for i in range(10)
    ]
    scene = {
        "start": 0.0, "end": 5.0, "texto": " ".join(w["word"] for w in words),
        "word_timestamps": words, "tipo": "desarrollo", "media_tipo": "imagen",
    }
    subs = editor._semantic_subscene_ranges(scene, max_dur=2.0, count=3)
    assert sum(end - start for start, end, _, _ in subs) == pytest.approx(5.0)


def test_assert_body_timeline_sync_never_rejects_longer_audio():
    """Narration longer than the body is padded, never trimmed."""
    from pipeline.video_editor import VideoEditor

    editor = VideoEditor({"LONGFORM_MAX_TRAILING_AUDIO_SEC": 2.0,
                          "SCENE_SYNC_TOLERANCE_SEC": 0.15})
    editor._assert_body_timeline_sync(40.0, 41.0)  # small trailing silence
    editor._assert_body_timeline_sync(40.0, 50.0)  # would have been truncated before
    with pytest.raises(RuntimeError, match="shorter than the video body"):
        editor._assert_body_timeline_sync(50.0, 40.0)  # TTS dropped a block


# ── Short render validation ────────────────────────────────────

def test_validate_short_render_rejects_truncated_narration(tmp_path, monkeypatch):
    import pipeline.shorts_media as sm

    fake = tmp_path / "short.mp4"
    fake.write_bytes(b"x")
    monkeypatch.setattr(
        sm, "_probe_short_media",
        lambda p: {
            "path": str(p), "exists": True, "bytes": 1,
            "has_video": True, "has_audio": True,
            "width": 1080, "height": 1920,
            "video_duration": 20.0, "audio_duration": 20.0,
            "container_duration": 20.0,
        },
    )
    with pytest.raises(sm.ShortRenderValidationError, match="truncated narration"):
        sm.validate_short_render(fake, expected_duration_sec=30.0)


def test_rescale_short_scene_ranges_matches_audio():
    from pipeline.shorts_media import rescale_short_scene_ranges

    ranges = [{"duration": 10.0}, {"duration": 10.0}]
    scaled = rescale_short_scene_ranges(ranges, 30.0)
    assert sum(r["duration"] for r in scaled) == pytest.approx(30.0)


# ── TTS audio helpers ──────────────────────────────────────────

def test_trim_trailing_silence_keeps_tail():
    import numpy as np
    from pydub import AudioSegment
    from pipeline.audio_utils import trim_trailing_silence

    sr = 16000
    tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(sr) / sr)).astype(np.float32)
    audio = AudioSegment(
        (np.concatenate([tone, np.zeros(sr, dtype=np.float32)]) * 32767)
        .astype(np.int16).tobytes(),
        frame_rate=sr, sample_width=2, channels=1,
    )
    trimmed = trim_trailing_silence(audio, keep_ms=100)
    assert 900 <= len(trimmed) <= 1250


def test_tts_engine_does_not_silently_skip_failed_segment(monkeypatch):
    import pipeline.tts_engine as te

    def _boom(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(te, "_run_async_with_timeout", _boom)
    engine = te.TTSEngine({"voice": "es-ES-AlvaroNeural"})
    with pytest.raises(RuntimeError, match="TTS segment failed"):
        engine._synthesize_with_retry("hola", "+0%", "+0Hz", "+0%", 5)
