"""El «catch-up» de hoy no puede crear una ráfaga del mismo canal.

Incident context (nov 2026): `remediate_today_public_deficit` adelantaba los
vídeos en calentamiento a HOY para cubrir el déficit del día, escalonándolos
solo 10 minutos entre sí. Con 2+ vídeos en calentando eso produce dos
publicaciones del mismo canal a 10 min: exactamente el patrón que provocó los
strikes de agosto. Ahora cada adelantamiento respeta el hueco de publicación del
canal y lo que no cabe antes de medianoche no se fuerza.
"""

import sqlite3
from datetime import datetime, timezone

import api.services.publish_coverage as pc


class _DB:
    def __init__(self, rows):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE videos (
                id INTEGER PRIMARY KEY, channel_id INTEGER, status TEXT,
                yt_video_id TEXT, target_public_at TEXT, uploaded_at TEXT,
                created_at TEXT, published_at TEXT)"""
        )
        for row in rows:
            self.conn.execute(
                "INSERT INTO videos (id, channel_id, status, yt_video_id, "
                "target_public_at, uploaded_at, created_at, published_at) "
                "VALUES (?,?,?,?,?,?,?,?)", row,
            )
        self.conn.commit()

    def _connect(self):
        return self.conn


class _Uploader:
    calls = []

    def __init__(self, slug):
        self.slug = slug

    def authenticate(self):
        return True

    def set_publish_at(self, yt_id, iso):
        _Uploader.calls.append((yt_id, iso))
        return {"updated": True}


def _rows(target):
    # Dos vídeos ya subidos (uploaded_private) con publicación mañana.
    return [
        (1, 7, "uploaded_private", "yt1", target, "2026-11-27 01:00:00",
         "2026-11-26 01:00:00", None),
        (2, 7, "uploaded_private", "yt2", target, "2026-11-27 02:00:00",
         "2026-11-26 01:00:00", None),
    ]


def test_catchup_respects_same_channel_gap(monkeypatch):
    _Uploader.calls = []
    monkeypatch.setattr("pipeline.youtube_uploader.YouTubeUploader", _Uploader)
    monkeypatch.setattr(
        "api.services.channel_policy.policy_value",
        lambda channel_id, key, **kw: 6 if key == "same_channel_publish_gap_h" else kw.get("default"),
    )
    db = _DB(_rows("2026-11-28T10:00:00+00:00"))
    tz = timezone.utc
    # 10:00 UTC: hay margen para 2 huecos de 6h antes de medianoche.
    out = pc.remediate_today_public_deficit(
        db, "canal5", 7, tz=tz, cap=2,
    )
    assert out["forced"] == 2, out
    stamps = [datetime.fromisoformat(iso) for _, iso in _Uploader.calls]
    assert (stamps[1] - stamps[0]).total_seconds() >= 6 * 3600 - 60, stamps


def test_catchup_stops_when_no_slot_fits_before_midnight(monkeypatch):
    _Uploader.calls = []
    monkeypatch.setattr("pipeline.youtube_uploader.YouTubeUploader", _Uploader)
    monkeypatch.setattr(
        "api.services.channel_policy.policy_value",
        lambda channel_id, key, **kw: 6 if key == "same_channel_publish_gap_h" else kw.get("default"),
    )
    db = _DB(_rows("2026-11-28T10:00:00+00:00"))
    # ... pero el reloj está a las 20:00: solo cabe uno (20:05), el segundo
    # (02:05) ya es mañana y no se fuerza.
    import api.services.publish_coverage as _pc
    real_now = datetime.now

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(_pc, "datetime", _Frozen)
    out = pc.remediate_today_public_deficit(db, "canal5", 7, tz=timezone.utc, cap=2)
    assert out["forced"] == 1, out
