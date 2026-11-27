"""Global upload spacing must not starve a long-form upload forever.

Incident nov 2026: a canal2 upload stayed 74 minutes in the 30-second wait loop
("restan ~1507s" → "restan ~1778s") because every shorts upload reset the
window. Meanwhile nothing else could be uploaded (MAX_CONCURRENT_UPLOADS=1), so
the whole publication queue stopped draining.

Contract now: the gap is snapshotted once on entry, the total wait is bounded,
and the upload proceeds (with a warning) if the window keeps moving.
"""

from types import SimpleNamespace

import pipeline.youtube_uploader as yu


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.slept += seconds


class _Uploader:
    channel_slug = "canal2"
    account_name = "canal2"


def _patch_clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(yu, "time", SimpleNamespace(
        monotonic=clock.monotonic, sleep=clock.sleep, time=lambda: clock.now,
    ))
    return clock


def test_growing_window_does_not_extend_the_wait(monkeypatch):
    clock = _patch_clock(monkeypatch)
    # Cada consulta devuelve MÁS hueco (otra subida acaba de entrar).
    values = iter([1800, 3600, 7200, 9999])
    monkeypatch.setattr(
        "api.services.upload_spacing.remaining_spacing_seconds",
        lambda channel: next(values, 9999),
    )
    monkeypatch.setenv("GLOBAL_UPLOAD_SPACING_MAX_WAIT_SEC", "900")

    yu.YouTubeUploader._wait_global_upload_spacing(_Uploader())

    assert clock.slept <= 905, f"esperó {clock.slept}s pese al tope de 900s"
    assert clock.slept >= 890, "debe respetar el hueco tomado al entrar"


def test_short_gap_is_waited_and_then_proceeds(monkeypatch):
    clock = _patch_clock(monkeypatch)
    monkeypatch.setattr(
        "api.services.upload_spacing.remaining_spacing_seconds",
        lambda channel: 60,
    )
    monkeypatch.setenv("GLOBAL_UPLOAD_SPACING_MAX_WAIT_SEC", "900")

    yu.YouTubeUploader._wait_global_upload_spacing(_Uploader())

    assert 55 <= clock.slept <= 65


def test_no_wait_when_window_is_free(monkeypatch):
    clock = _patch_clock(monkeypatch)
    monkeypatch.setattr(
        "api.services.upload_spacing.remaining_spacing_seconds",
        lambda channel: 0,
    )
    yu.YouTubeUploader._wait_global_upload_spacing(_Uploader())
    assert clock.slept == 0


def test_kill_switch_zero_disables_the_wait(monkeypatch):
    clock = _patch_clock(monkeypatch)
    monkeypatch.setattr(
        "api.services.upload_spacing.remaining_spacing_seconds",
        lambda channel: 1800,
    )
    monkeypatch.setenv("GLOBAL_UPLOAD_SPACING_MAX_WAIT_SEC", "0")
    yu.YouTubeUploader._wait_global_upload_spacing(_Uploader())
    assert clock.slept == 0
