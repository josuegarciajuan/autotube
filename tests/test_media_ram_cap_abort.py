"""Tests for the opt-in RAM-safety-cap abort flag in media_fetcher."""

from pipeline.media_fetcher import _ram_cap_should_abort


def test_default_does_not_abort(monkeypatch):
    monkeypatch.delenv("MEDIA_RAM_CAP_ABORT", raising=False)
    assert _ram_cap_should_abort(25, 25, True) is False
    assert _ram_cap_should_abort(30, 25, True) is False


def test_flag_aborts_only_for_remaining_video_scene(monkeypatch):
    monkeypatch.setenv("MEDIA_RAM_CAP_ABORT", "true")
    assert _ram_cap_should_abort(25, 25, True) is True
    assert _ram_cap_should_abort(25, 25, False) is False
    assert _ram_cap_should_abort(24, 25, True) is False
