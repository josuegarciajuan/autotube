"""The narration-integrity gate must keep unusable videos out of inventory.

The upload gate holds a render that is >2 s shorter than its narration.  The
coverage/repack planners must not count those videos as publishable inventory;
otherwise days look covered while the upload never happens (incident nov 2026).
"""

from pipeline.audio_utils import narration_truncated


def test_narration_truncated_detects_short_render(monkeypatch):
    import pipeline.audio_utils as au

    monkeypatch.setattr(
        au, "media_duration",
        lambda p: 100.0 if str(p).endswith(".mp4") else 103.0,
    )
    assert au.narration_truncated("x.mp4", "x.mp3") is True


def test_narration_truncated_allows_matching_durations(monkeypatch):
    import pipeline.audio_utils as au

    monkeypatch.setattr(
        au, "media_duration",
        lambda p: 100.0 if str(p).endswith(".mp4") else 101.0,
    )
    assert au.narration_truncated("x.mp4", "x.mp3") is False


def test_narration_truncated_fails_open(monkeypatch):
    import pipeline.audio_utils as au

    monkeypatch.setattr(au, "media_duration", lambda p: None)
    assert au.narration_truncated("x.mp4", "x.mp3") is False


def _fake_db(rows):
    class FakeDB:
        def _connect(self):
            class Conn:
                def execute(self, sql, params):
                    class Cur:
                        def fetchall(self):
                            return rows
                    return Cur()

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return Conn()
    return FakeDB()


def _make_files(tmp_path):
    """Vídeos 'a' y 'b' con sus mp3 reales (la readiness exige que existan)."""
    paths = {}
    for name in ("a", "b"):
        v = tmp_path / f"{name}.mp4"
        a = tmp_path / f"{name}.mp3"
        v.write_bytes(b"v")
        a.write_bytes(b"a")
        paths[name] = (str(v), str(a))
    return paths


def test_repack_excludes_truncated_awaiting(monkeypatch, tmp_path):
    """El repack no asigna franjas a vídeos que el gate de subida retendría."""
    import pipeline.publish_scheduler as ps

    files = _make_files(tmp_path)
    monkeypatch.setattr(
        "pipeline.audio_utils.narration_truncated",
        lambda v, a, **k: str(v).endswith("a.mp4"),
    )
    monkeypatch.setattr(
        "api.services.publishable_inventory._has_valid_marker", lambda p: True,
    )
    rows = [
        {"id": 1, "status": "awaiting_upload",
         "video_path": files["a"][0], "audio_path": files["a"][1]},
        {"id": 2, "status": "awaiting_upload",
         "video_path": files["b"][0], "audio_path": files["b"][1]},
        {"id": 3, "status": "uploaded_private", "video_path": "", "audio_path": ""},
    ]
    kept = ps._exclude_truncated_awaiting(_fake_db(rows), rows, "canal2")
    assert [r["id"] for r in kept] == [2, 3]


def test_coverage_pending_excludes_truncated(monkeypatch, tmp_path):
    import api.services.publish_coverage as pc

    files = _make_files(tmp_path)
    monkeypatch.setattr(
        "pipeline.audio_utils.narration_truncated",
        lambda v, a, **k: str(v).endswith("a.mp4"),
    )
    monkeypatch.setattr(
        "api.services.publishable_inventory._has_valid_marker", lambda p: True,
    )
    rows = [
        {"id": 1, "status": "awaiting_upload",
         "video_path": files["a"][0], "audio_path": files["a"][1],
         "target_public_at": "2026-11-12T10:00:00+00:00",
         "yt_video_id": None, "scheduled_upload_at": None},
        {"id": 2, "status": "awaiting_upload",
         "video_path": files["b"][0], "audio_path": files["b"][1],
         "target_public_at": "2026-11-12T12:00:00+00:00",
         "yt_video_id": None, "scheduled_upload_at": None},
    ]
    pending = pc._channel_pending(_fake_db(rows), 4)
    assert [p["id"] for p in pending] == [2]


def test_coverage_pending_excludes_unverified_narration(monkeypatch, tmp_path):
    """Un vídeo sin certificado ASR no cubre un día (incident nov 2026)."""
    import api.services.publish_coverage as pc

    # tests/conftest.py desactiva el gate por defecto: aquí se prueba con el
    # gate ACTIVO (producción), donde un vídeo sin marcador no es publicable.
    monkeypatch.setenv("NARRATION_INTEGRITY_GATE", "true")
    files = _make_files(tmp_path)
    monkeypatch.setattr(
        "pipeline.audio_utils.narration_truncated", lambda v, a, **k: False,
    )
    monkeypatch.setattr(
        "api.services.publishable_inventory._has_valid_marker", lambda p: False,
    )
    rows = [
        {"id": 7, "status": "awaiting_upload",
         "video_path": files["b"][0], "audio_path": files["b"][1],
         "target_public_at": "2026-11-12T12:00:00+00:00",
         "yt_video_id": None, "scheduled_upload_at": None},
    ]
    assert pc._channel_pending(_fake_db(rows), 4) == []
