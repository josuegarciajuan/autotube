"""Tests de las correcciones de alertas de nov 2026 (raíz TTS + falsas alarmas).

Cubre:
1. ``ab_test_stuck``: no se alerta con ``ENABLE_AB_TESTING`` apagado, se
   resuelven las pendientes y se ignoran vídeos ya publicados.
2. ``shorts_coverage_dry``: se resuelve sola cuando el canal recupera cobertura.
3. ``_auto_retry_if_transient``: un fallo de TTS por cobertura de WordBoundary
   se reintenta; un TTS sin nodos sanos no.
"""
from __future__ import annotations

import sqlite3

import pytest


from database.db_extended import ExtendedDatabase

_EXTRA_DDL = """
CREATE TABLE IF NOT EXISTS channels (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT,
    name        TEXT,
    config_json TEXT
);
CREATE TABLE IF NOT EXISTS videos (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id      INTEGER,
    status          TEXT,
    titulo_final    TEXT,
    error_message   TEXT,
    progress_phase  TEXT,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS video_ab_tests (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id            INTEGER,
    channel_id          INTEGER,
    phase               TEXT,
    yt_video_id         TEXT,
    title_rotated_at    TIMESTAMP,
    thumbnail_rotated_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS pipeline_alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type     TEXT NOT NULL,
    entity_id       INTEGER,
    channel_id      INTEGER,
    alert_type      TEXT NOT NULL,
    severity        TEXT NOT NULL DEFAULT 'warning',
    title           TEXT NOT NULL,
    message         TEXT,
    metadata_json   TEXT,
    acknowledged    BOOLEAN DEFAULT 0,
    resolved        BOOLEAN DEFAULT 0,
    resolved_at     TIMESTAMP,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def _db(tmp_path) -> ExtendedDatabase:
    """BD mínima con las tablas que tocan los chequeos (sin migraciones)."""
    path = tmp_path / "alert_rootfixes.db"
    path.touch()
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(_EXTRA_DDL)
        conn.execute("INSERT INTO channels (id, slug, name) VALUES (1, 'canal2', 'Canal 2')")
        conn.commit()
    return ExtendedDatabase(str(path))


def _add_ab_test(db, video_id: int, status: str) -> None:
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, channel_id, status, titulo_final) VALUES (?, 1, ?, 'x')",
            (video_id, status),
        )
        conn.execute(
            """INSERT INTO video_ab_tests
                   (video_id, channel_id, phase, yt_video_id, title_rotated_at)
               VALUES (?, 1, 'title_rotated', 'YT1', datetime('now', '-100 hours'))""",
            (video_id,),
        )
        conn.commit()


def test_ab_test_stuck_is_skipped_and_resolved_when_feature_off(monkeypatch, tmp_path):
    from api.services import lifecycle_monitor as lm

    db = _db(tmp_path)
    _add_ab_test(db, 2876, "published")
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO pipeline_alerts
                   (entity_type, entity_id, channel_id, alert_type, severity, title, resolved)
               VALUES ('video', 2876, 1, 'ab_test_stuck', 'warning', 'stuck', 0)"""
        )
        conn.commit()

    monkeypatch.setattr(lm, "_ab_testing_enabled", lambda db: False)
    assert lm._check_ab_test_stuck(db) == 0
    with db._connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) AS n FROM pipeline_alerts WHERE alert_type='ab_test_stuck' AND resolved=0"
        ).fetchone()["n"]
    assert left == 0, "las alertas falsas deben resolverse al apagar A/B testing"


def test_ab_test_stuck_skips_published_videos(monkeypatch, tmp_path):
    from api.services import lifecycle_monitor as lm

    db = _db(tmp_path)
    _add_ab_test(db, 2882, "published")
    monkeypatch.setattr(lm, "_ab_testing_enabled", lambda db: True)
    assert lm._check_ab_test_stuck(db) == 0


def test_ab_test_stuck_alerts_for_warming_video(monkeypatch, tmp_path):
    from api.services import lifecycle_monitor as lm

    db = _db(tmp_path)
    _add_ab_test(db, 3000, "uploaded_private")
    monkeypatch.setattr(lm, "_ab_testing_enabled", lambda db: True)
    assert lm._check_ab_test_stuck(db) == 1


def test_shorts_coverage_dry_resolves_when_channel_recovers(tmp_path):
    from api.services.shorts_scheduler import _resolve_shorts_coverage_dry

    db = _db(tmp_path)
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO pipeline_alerts
                   (entity_type, entity_id, channel_id, alert_type, severity, title, resolved)
               VALUES ('channel', 1, 1, 'shorts_coverage_dry', 'warning', 'seco', 0)"""
        )
        conn.commit()

    _resolve_shorts_coverage_dry(db, 1, "canal2", "publicado hoy")

    with db._connect() as conn:
        row = conn.execute(
            "SELECT resolved FROM pipeline_alerts WHERE alert_type='shorts_coverage_dry'"
        ).fetchone()
    assert row["resolved"] == 1


class _FakeDB:
    def __init__(self, error_msg: str):
        self.error = error_msg
        self.requeued = False
        self.retry = 0

    def get_job(self, job_id):
        return {"id": job_id, "status": "failed", "error_msg": self.error}

    def increment_retry(self, job_id):
        self.retry += 1
        return self.retry

    def update_job_requeue(self, job_id, error_msg=None):
        self.requeued = True

    def update_video(self, *a, **kw):
        pass


@pytest.mark.parametrize(
    "error,expected",
    [
        ("Fallo la generacion de voz (TTS): TTS word timestamps do not cover the text (22.2% ordered coverage)", True),
        ("Fallo la generacion de voz (TTS)", True),
        ("TTS segment failed: TTS word timestamps do not cover the text", True),
        ("Fallo la generacion de voz (TTS) [pool no_certified_node node=?]", False),
        ("ScenePlanError: local_fallback_deferred", True),
        ("Alguna excepción desconocida", False),
    ],
)
def test_auto_retry_transient_patterns(monkeypatch, error, expected):
    from api.services import generation_service as gs

    fake = _FakeDB(error)
    monkeypatch.setattr(gs, "_get_db", lambda: fake)
    monkeypatch.setattr(gs.settings, "MAX_RETRY_ATTEMPTS", 3, raising=False)

    gs._auto_retry_if_transient(1, 10)
    assert fake.requeued is expected


def test_error_alerts_resolve_after_no_recurrence(tmp_path):
    """`error_*` se cierra por metadata.last_seen, no por created_at."""
    from api.services.lifecycle_monitor import _auto_resolve_stale_error_alerts

    db = _db(tmp_path)
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO pipeline_alerts
                   (entity_type, alert_type, severity, title, metadata_json, created_at, resolved)
               VALUES ('system', 'error_pipeline_tts_engine', 'critical', 'x', ?, datetime('now'), 0)""",
            ('{"last_seen": "2026-11-16T10:00:00+00:00"}',),
        )
        conn.execute(
            """INSERT INTO pipeline_alerts
                   (entity_type, alert_type, severity, title, metadata_json, created_at, resolved)
               VALUES ('system', 'error_orchestrator', 'critical', 'y', ?, datetime('now'), 0)""",
            ('{"last_seen": "2099-01-01T00:00:00+00:00"}',),
        )
        conn.commit()

    assert _auto_resolve_stale_error_alerts(db) == 1
    with db._connect() as conn:
        rows = dict(conn.execute(
            "SELECT alert_type, resolved FROM pipeline_alerts"
        ).fetchall())
    assert rows["error_pipeline_tts_engine"] == 1
    assert rows["error_orchestrator"] == 0


# ── Script de limpieza de restos ─────────────────────────────────────────────

def test_cleanup_sidecars_include_all_variants(tmp_path):
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "cleanup_failed_tts_leftovers", root / "scripts" / "cleanup_failed_tts_leftovers.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mp3 = tmp_path / "narration_1795063572.mp3"
    names = [p.name for p in mod._with_sidecars(mp3)]
    assert "narration_1795063572.mp3" in names
    assert "narration_1795063572.mp3.narration_ok.json" in names
    assert "narration_1795063572.mp3.asr.json" in names
    assert "narration_1795063572_timestamps.json" in names
    assert "narration_1795063572_subtitles.srt" in names
