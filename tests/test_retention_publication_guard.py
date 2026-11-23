"""Guard de publicación en la retención de material de AutoTube.

Regla del operador: **nunca** borrar el material de un vídeo o short que aún no
esté confirmado como público en YouTube. Una subida privada, programada o en
revisión puede necesitar el MP4 local.

El test no abre la BD real: construye una SQLite temporal y ejercita la
selección de entidades de ``cleanup_residuals_batch``.
"""

import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_module():
    path = ROOT / "scripts" / "cleanup_residuals_batch.py"
    spec = importlib.util.spec_from_file_location("cleanup_residuals_batch", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDB:
    def __init__(self, conn):
        self._conn = conn

    def _connect(self):
        return self._conn


def _db(tmp_path):
    conn = sqlite3.connect(tmp_path / "at.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE channels (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY, channel_id INTEGER, yt_video_id TEXT,
            yt_visibility TEXT, status TEXT, actual_published_at TEXT,
            published_verified_at TEXT, published_at TEXT
        );
        CREATE TABLE shorts (
            id INTEGER PRIMARY KEY, channel_id INTEGER, youtube_id TEXT,
            status TEXT, yt_visibility TEXT, actual_published_at TEXT,
            published_at TEXT
        );
        INSERT INTO channels (id, slug) VALUES (1, 'canal1');
        """
    )
    return conn


def test_videos_only_confirmed_public(tmp_path):
    mod = _load_module()
    conn = _db(tmp_path)
    conn.executemany(
        """INSERT INTO videos
           (id, channel_id, yt_video_id, yt_visibility, status,
            actual_published_at, published_verified_at, published_at)
           VALUES (?,1,?,?,?,?,?,?)""",
        [
            # público confirmado por visibilidad
            (1, "yt1", "public", "published", None, None, "2026-11-01"),
            # público confirmado por fecha real de publicación
            (2, "yt2", "", "published", "2026-11-02 10:00:00", None, "2026-11-02"),
            # solo subido en privado: NO se toca
            (3, "yt3", "private", "uploaded_private", None, None, "2026-11-03"),
            # programado sin publicar: NO se toca
            (4, "yt4", "", "published", None, None, "2026-11-04"),
            # sin id de YouTube: NO se toca
            (5, "", "", "awaiting_upload", None, None, None),
        ],
    )
    conn.commit()
    got = sorted(mod._uploaded_videos(_FakeDB(conn)))
    assert got == [1, 2], got


def test_shorts_only_confirmed_public(tmp_path):
    mod = _load_module()
    conn = _db(tmp_path)
    conn.executemany(
        """INSERT INTO shorts
           (id, channel_id, youtube_id, status, yt_visibility,
            actual_published_at, published_at)
           VALUES (?,1,?,?,?,?,?)""",
        [
            (1, "s1", "published", "public", None, "2026-11-01"),
            (2, "s2", "published", "", "2026-11-02 09:00:00", "2026-11-02"),
            (3, "s3", "scheduled", "private", None, "2026-11-03"),
            (4, "s4", "published", "", None, "2026-11-04"),
            (5, "", "generated", "", None, None),
        ],
    )
    conn.commit()
    got = sorted(mod._uploaded_shorts(_FakeDB(conn)))
    assert got == [1, 2], got


def test_channel_filter(tmp_path):
    mod = _load_module()
    conn = _db(tmp_path)
    conn.execute("INSERT INTO channels (id, slug) VALUES (2, 'canal2')")
    conn.executemany(
        """INSERT INTO videos
           (id, channel_id, yt_video_id, yt_visibility, status,
            actual_published_at, published_verified_at, published_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        [
            (1, 1, "a", "public", "published", None, None, "2026-11-01"),
            (2, 2, "b", "public", "published", None, None, "2026-11-01"),
        ],
    )
    conn.commit()
    got = mod._uploaded_videos(_FakeDB(conn), canal="canal2")
    assert got == [2], got
