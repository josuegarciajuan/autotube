"""A TTS checkpoint with unverified audio must not be treated as complete.

Incident nov 2026: an ASR rejection aborted the TTS phase, the audio was thrown
away and the retry paid for another full synthesis. Now the audio is kept with
``pending_verification`` and the retry re-verifies it; this test pins the
contract that such a checkpoint never lets the pipeline skip TTS and render an
unverified narration.
"""

import json

from api.services.full_pipeline_worker import _restore_tts_checkpoint


def _audio(tmp_path):
    audio = tmp_path / "narration_1.mp3"
    audio.write_bytes(b"audio")
    (tmp_path / "narration_1_timestamps.json").write_text(
        json.dumps([{"start_ms": 0, "end_ms": 1000}]), encoding="utf-8",
    )
    return audio


def test_pending_verification_audio_is_not_a_complete_checkpoint(tmp_path):
    audio = _audio(tmp_path)
    restored = _restore_tts_checkpoint({
        "audio_path": str(audio),
        "pending_verification": True,
    })
    assert restored is None, (
        "un audio sin verificar debe obligar a reanudar en la fase TTS"
    )


def test_verified_audio_restores_timestamps(tmp_path):
    audio = _audio(tmp_path)
    restored = _restore_tts_checkpoint({
        "audio_path": str(audio),
        "pending_verification": False,
    })
    assert restored is not None
    assert restored["timestamps"] == [{"start_ms": 0, "end_ms": 1000}]


def test_missing_audio_file_regresses_to_tts(tmp_path):
    restored = _restore_tts_checkpoint({
        "audio_path": str(tmp_path / "gone.mp3"),
        "pending_verification": False,
    })
    assert restored is None
