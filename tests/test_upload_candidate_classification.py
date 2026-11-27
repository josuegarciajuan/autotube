"""Upload dispatch must drop blocked candidates before selecting one.

Incident nov 2026: with 30 videos "awaiting_upload" and not a single upload job
running, the scheduler selected the oldest video, hit the narration gate and
returned — discarding the whole pass without trying a valid candidate. The tests
below pin the classification step that now removes those rows first.
"""

import json

from api.services import upload_scheduler as us


class _FakeDB:
    def __init__(self):
        self.videos: dict[int, dict] = {}

    def update_video(self, video_id, **kwargs):
        self.videos.setdefault(video_id, {}).update(kwargs)

    def _connect(self):
        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, *a, **k):
                class Cur:
                    def fetchone(self):
                        return None
                return Cur()
        return Conn()


def _row(video_id, path, audio, slug="canal2", status="awaiting_upload"):
    return {
        "id": video_id, "channel_id": 3, "canal": slug,
        "video_path": path, "audio_path": audio, "yt_video_id": None,
        "publish_mode": "scheduled", "status": status,
    }


def test_unverified_narration_is_held_out_of_the_queue(monkeypatch, tmp_path):
    monkeypatch.setenv("NARRATION_INTEGRITY_GATE", "true")
    good = tmp_path / "good.mp4"
    good.write_bytes(b"v")
    good_audio = tmp_path / "good.mp3"
    good_audio.write_bytes(b"a")
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"v")
    bad_audio = tmp_path / "bad.mp3"
    bad_audio.write_bytes(b"a")

    monkeypatch.setattr(
        "api.services.publishable_inventory._has_valid_marker",
        lambda p: str(p).endswith("good.mp3"),
    )
    monkeypatch.setattr(
        "pipeline.audio_utils.narration_truncated", lambda v, a, **k: False,
    )
    monkeypatch.setattr(
        "api.services.lifecycle_monitor.emit_alert", lambda *a, **k: None,
    )

    db = _FakeDB()
    rows = [_row(1, str(bad), str(bad_audio)), _row(2, str(good), str(good_audio))]
    blocked = us._hold_unpublishable_candidates(db, rows)

    assert blocked == {1}, "el vídeo sin certificado ASR debe salir de la cola"
    assert db.videos[1]["status"] == "validation_failed"
    assert 2 not in db.videos  # el válido no se toca


def test_already_uploaded_video_is_corrected_not_resubmitted(monkeypatch):
    db = _FakeDB()
    row = _row(9, "/tmp/x.mp4", "/tmp/x.mp3")
    row["yt_video_id"] = "abc"
    row["publish_mode"] = "scheduled"

    blocked = us._hold_unpublishable_candidates(db, [row])

    assert blocked == {9}
    assert db.videos[9]["status"] == "uploaded_private"


def test_missing_file_marks_error(monkeypatch):
    monkeypatch.setattr(
        "api.services.publishable_inventory._has_valid_marker", lambda p: True,
    )
    db = _FakeDB()
    blocked = us._hold_unpublishable_candidates(
        db, [_row(5, "/tmp/does-not-exist.mp4", "")],
    )
    assert blocked == {5}
    assert db.videos[5]["status"] == "error"
