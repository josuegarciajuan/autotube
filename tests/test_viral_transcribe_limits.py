"""Tests for viral transcription duration cap and hard timeout (fail-open)."""

import sys
import time
import types

import pytest

from scrapers.youtube_viral import YouTubeViralScraper


@pytest.fixture
def scraper():
    return YouTubeViralScraper(config=None)


def test_audio_duration_ffprobe_parse(monkeypatch):
    fake = types.SimpleNamespace(returncode=0, stdout="120.5\n", stderr="")
    monkeypatch.setattr(
        "scrapers.youtube_viral.subprocess.run",
        lambda *a, **k: fake,
    )
    assert YouTubeViralScraper._audio_duration_sec("/tmp/x.mp3") == pytest.approx(120.5)


def test_transcribe_rejects_audio_over_duration_cap(monkeypatch, scraper):
    monkeypatch.setenv("VIRAL_TRANSCRIBE_MAX_AUDIO_MIN", "45")
    monkeypatch.setattr(scraper, "_audio_duration_sec", lambda p: 46 * 60)
    called = {"subproc": False, "inproc": False}
    monkeypatch.setattr(
        scraper, "_run_transcribe_subprocess",
        lambda *a, **k: called.__setitem__("subproc", True) or "x",
    )
    monkeypatch.setattr(
        scraper, "_transcribe_in_process",
        lambda *a, **k: called.__setitem__("inproc", True) or "x",
    )
    assert scraper._transcribe("/tmp/long.mp3") is None
    assert called == {"subproc": False, "inproc": False}


def test_fetch_transcript_skips_download_for_long_candidate(monkeypatch, scraper):
    monkeypatch.setenv("VIRAL_TRANSCRIBE_MAX_AUDIO_MIN", "45")
    monkeypatch.setattr(scraper, "_fetch_subtitles", lambda url, vid: None)
    called = {"download": False}
    monkeypatch.setattr(
        scraper, "_download_audio",
        lambda url, vid: called.__setitem__("download", True) or "/tmp/x.mp3",
    )
    out = scraper._fetch_transcript({
        "url": "u", "video_id": "v", "duration_sec": 7200,
        "title": "A very long documentary title",
        "description": "description " * 20,
    })
    assert out and "A very long documentary title" in out
    assert called["download"] is False


def test_transcribe_in_process_deadline_returns_none(monkeypatch, scraper):
    class _Seg:
        def __init__(self, text):
            self.text = text

    class _Model:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, *a, **k):
            def _gen():
                while True:
                    time.sleep(0.15)
                    yield _Seg("hello world")
            return _gen(), types.SimpleNamespace(language="en")

    fake_mod = types.ModuleType("faster_whisper")
    fake_mod.WhisperModel = _Model
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_mod)
    monkeypatch.setenv("VIRAL_TRANSCRIBE_SUBPROCESS", "false")
    monkeypatch.setenv("VIRAL_TRANSCRIBE_TIMEOUT_SEC", "0.2")
    monkeypatch.setattr(scraper, "_audio_duration_sec", lambda p: 60)

    t0 = time.monotonic()
    out = scraper._transcribe("/tmp/short.mp3")
    assert out is None
    assert time.monotonic() - t0 < 3


def test_run_transcribe_subprocess_hard_timeout_kills(monkeypatch, scraper):
    monkeypatch.setattr(
        scraper, "_transcribe_cmd",
        lambda audio, output, model="small": [
            sys.executable, "-c", "import time; time.sleep(5)",
        ],
    )
    t0 = time.monotonic()
    out = scraper._run_transcribe_subprocess("/tmp/a.mp3", timeout_sec=0.4)
    assert out is None
    assert time.monotonic() - t0 < 4


def test_run_transcribe_subprocess_success(monkeypatch, scraper):
    script = (
        "import sys, json; "
        "open(sys.argv[1], 'w').write(json.dumps("
        "{'ok': True, 'transcript': 'word ' * 100, 'language': 'en'}))"
    )
    monkeypatch.setattr(
        scraper, "_transcribe_cmd",
        lambda audio, output, model="small": [
            sys.executable, "-c", script, output,
        ],
    )
    out = scraper._run_transcribe_subprocess("/tmp/a.mp3", timeout_sec=10)
    assert out is not None and out.startswith("word ")
