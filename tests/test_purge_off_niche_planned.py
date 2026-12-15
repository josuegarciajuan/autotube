"""Tests de la purga de planificación off-niche (canal2-5) y cohortes."""
from __future__ import annotations

import json
import sqlite3

import pytest

import pipeline.niche_semantic as ns


def _schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            slug TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL DEFAULT '{}',
            active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
            canal TEXT DEFAULT '', video_path TEXT DEFAULT '', yt_video_id TEXT,
            titulo_final TEXT DEFAULT '', title_options TEXT DEFAULT '',
            checkpoint_data TEXT DEFAULT '{}', status TEXT DEFAULT 'draft',
            error_message TEXT DEFAULT '', created_at TEXT,
            niche_decision TEXT DEFAULT '', niche_fit_score REAL,
            niche_stretch INTEGER DEFAULT 0, niche_pilar TEXT DEFAULT '',
            experiment_cohort TEXT DEFAULT ''
        );
        CREATE TABLE planned_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
            date_key TEXT, scheduled_at TEXT, status TEXT DEFAULT 'pending',
            video_id INTEGER
        );
        CREATE TABLE shorts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
            type TEXT DEFAULT 'clip', title TEXT DEFAULT '', hook_title TEXT DEFAULT '',
            topic TEXT DEFAULT '', status TEXT DEFAULT 'pending',
            file_path TEXT DEFAULT '', youtube_id TEXT DEFAULT '', created_at TEXT,
            error_message TEXT DEFAULT '', niche_decision TEXT DEFAULT '',
            niche_fit_score REAL, niche_stretch INTEGER DEFAULT 0,
            niche_pilar TEXT DEFAULT '', experiment_cohort TEXT DEFAULT ''
        );
        CREATE TABLE shorts_planned_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
            date_key TEXT, scheduled_at TEXT, short_type TEXT DEFAULT 'native',
            status TEXT DEFAULT 'pending', short_id INTEGER, source_video_id INTEGER
        );
        CREATE TABLE niche_semantic_cache (
            channel_slug TEXT NOT NULL, text_hash TEXT NOT NULL,
            normalized_text TEXT DEFAULT '', decision TEXT NOT NULL,
            fit REAL DEFAULT 0, pilar TEXT DEFAULT '', reason TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (channel_slug, text_hash)
        );
        """
    )
    conn.commit()


def _make_db(tmp_path, monkeypatch):
    from database.db_extended import ExtendedDatabase

    path = tmp_path / "purge.db"
    conn = sqlite3.connect(path)
    _schema(conn)
    for cid, slug in ((1, "canal2"), (4, "canal5"), (9, "canal6")):
        conn.execute(
            "INSERT INTO channels(id, name, slug, config_json, active) VALUES (?,?,?,?,1)",
            (cid, slug, slug, "{}"),
        )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return ExtendedDatabase(str(path)), path


def _oracle(slug, text, ident):
    low = (text or "").lower()
    if any(w in low for w in ("auschwitz", "vaticano", "psicolog")):
        return {"decision": "off_niche", "fit": 0.1, "pilar": None, "reason": "deriva"}
    if "síndrome" in low or "sindrome" in low:
        return {"decision": "on_niche", "fit": 0.9, "pilar": "síndromes raros", "reason": "ok"}
    return {"decision": "stretch", "fit": 0.4, "pilar": None, "reason": "dudoso"}


def _seed_off_niche_and_protected(conn):
    # Draft off-niche con slot pending → debe cancelarse.
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, titulo_final, status) "
        "VALUES (100, 4, 'canal5', 'Auschwitz: lo que nadie te contó', 'draft')"
    )
    conn.execute(
        "INSERT INTO planned_slots(id, channel_id, status, video_id) "
        "VALUES (200, 4, 'pending', 100)"
    )
    # Draft on-niche → se queda.
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, titulo_final, status) "
        "VALUES (101, 4, 'canal5', 'El síndrome de Alicia', 'draft')"
    )
    conn.execute(
        "INSERT INTO planned_slots(id, channel_id, status, video_id) "
        "VALUES (201, 4, 'pending', 101)"
    )
    # Draft con archivo generado → NUNCA se toca aunque sea off-niche.
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, titulo_final, status, video_path) "
        "VALUES (102, 4, 'canal5', 'Auschwitz con archivo', 'draft', '/tmp/x.mp4')"
    )
    # Vídeo awaiting_upload off-niche → NUNCA se toca.
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, titulo_final, status) "
        "VALUES (103, 4, 'canal5', 'Auschwitz awaiting', 'awaiting_upload')"
    )
    # Publicado / generando → nunca.
    for vid, st in ((104, "published"), (105, "generating"), (106, "ready")):
        conn.execute(
            "INSERT INTO videos(id, channel_id, canal, titulo_final, status) "
            "VALUES (?, 4, 'canal5', 'Auschwitz', ?)",
            (vid, st),
        )
    # Short pending off-niche con slot → cancelar short y slot.
    conn.execute(
        "INSERT INTO shorts(id, channel_id, title, topic, status) "
        "VALUES (300, 4, 'Auschwitz en 50s', 'psicología genérica', 'pending')"
    )
    conn.execute(
        "INSERT INTO shorts_planned_slots(id, channel_id, status, short_id) "
        "VALUES (400, 4, 'pending', 300)"
    )
    # Short generated con archivo → nunca.
    conn.execute(
        "INSERT INTO shorts(id, channel_id, title, topic, status, file_path) "
        "VALUES (301, 4, 'Auschwitz generado', 'Auschwitz', 'generated', '/tmp/s.mp4')"
    )
    # Canal no participante: off-niche pero intacto.
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, titulo_final, status) "
        "VALUES (500, 9, 'canal6', 'Auschwitz en canal6', 'draft')"
    )
    conn.commit()


def test_purge_dry_run_does_not_write(tmp_path, monkeypatch):
    from scripts import purge_off_niche_planned as purge

    monkeypatch.setattr(ns, "_call_classifier", _oracle)
    db, path = _make_db(tmp_path, monkeypatch)
    conn = sqlite3.connect(path)
    _seed_off_niche_and_protected(conn)
    conn.close()

    summary = purge.run(apply=False)
    assert len(summary["cancelled_videos"]) == 1
    assert len(summary["cancelled_shorts"]) == 1
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT status FROM videos WHERE id=100").fetchone()[0] == "draft"
    assert conn.execute("SELECT status FROM planned_slots WHERE id=200").fetchone()[0] == "pending"
    assert conn.execute("SELECT status FROM shorts WHERE id=300").fetchone()[0] == "pending"
    # No audit key written en dry-run.
    row = conn.execute("SELECT value FROM system_state WHERE key=?", (purge.AUDIT_KEY,)).fetchone()
    assert row is None
    conn.close()


def test_purge_apply_cancels_only_off_niche_planned_and_is_idempotent(tmp_path, monkeypatch):
    from scripts import purge_off_niche_planned as purge

    monkeypatch.setattr(ns, "_call_classifier", _oracle)
    db, path = _make_db(tmp_path, monkeypatch)
    conn = sqlite3.connect(path)
    _seed_off_niche_and_protected(conn)
    conn.close()

    summary = purge.run(apply=True)
    assert summary["cancelled_videos"][0]["video_id"] == 100
    assert summary["cancelled_shorts"][0]["short_id"] == 300
    conn = sqlite3.connect(path)
    # Draft off-niche cancelado y con motivo.
    row = conn.execute(
        "SELECT status, niche_decision, error_message FROM videos WHERE id=100"
    ).fetchone()
    assert row[0] == "discarded"
    assert row[1] == "off_niche"
    assert "nicho" in row[2]
    assert conn.execute("SELECT status FROM planned_slots WHERE id=200").fetchone()[0] == "cancelled"
    # On-niche intacto.
    assert conn.execute("SELECT status FROM videos WHERE id=101").fetchone()[0] == "draft"
    assert conn.execute("SELECT status FROM planned_slots WHERE id=201").fetchone()[0] == "pending"
    # Con archivo o protegidos intactos.
    for vid in (102, 103, 104, 105, 106):
        assert conn.execute("SELECT status FROM videos WHERE id=?", (vid,)).fetchone()[0] != "discarded"
    # Short off-niche cancelado; generated intacto.
    assert conn.execute("SELECT status FROM shorts WHERE id=300").fetchone()[0] == "cancelled"
    assert conn.execute("SELECT status FROM shorts_planned_slots WHERE id=400").fetchone()[0] == "cancelled"
    assert conn.execute("SELECT status FROM shorts WHERE id=301").fetchone()[0] == "generated"
    # No participante intacto.
    assert conn.execute("SELECT status FROM videos WHERE id=500").fetchone()[0] == "draft"
    audit = conn.execute("SELECT value FROM system_state WHERE key=?", (purge.AUDIT_KEY,)).fetchone()
    assert audit is not None
    assert json.loads(audit[0])["apply"] is True
    conn.close()

    # Idempotencia: segunda pasada no cancela nada nuevo.
    second = purge.run(apply=True)
    assert second["cancelled_videos"] == []
    assert second["cancelled_slots"] == []
    assert second["cancelled_shorts"] == []
    assert second["cancelled_short_slots"] == []


def test_migration_v77_backfills_legacy_once_sealed():
    import logging
    from database.db_extended import _migrate_v77

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
        CREATE TABLE channels (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY, channel_id INTEGER,
            niche_pilar TEXT DEFAULT '', experiment_cohort TEXT DEFAULT ''
        );
        CREATE TABLE shorts (
            id INTEGER PRIMARY KEY, channel_id INTEGER,
            niche_decision TEXT DEFAULT '', niche_fit_score REAL,
            niche_stretch INTEGER DEFAULT 0, niche_pilar TEXT DEFAULT '',
            experiment_cohort TEXT DEFAULT ''
        );
        INSERT INTO channels(id, slug) VALUES (1, 'canal2'), (2, 'canal6');
        INSERT INTO videos(id, channel_id) VALUES (10, 1), (11, 2);
        INSERT INTO shorts(id, channel_id) VALUES (20, 1), (21, 2);
        """
    )
    log = logging.getLogger("test_v77")
    _migrate_v77(conn, log)
    assert conn.execute("SELECT experiment_cohort FROM videos WHERE id=10").fetchone()[0] == "legacy"
    assert conn.execute("SELECT experiment_cohort FROM videos WHERE id=11").fetchone()[0] == ""
    assert conn.execute("SELECT experiment_cohort FROM shorts WHERE id=20").fetchone()[0] == "legacy"
    assert conn.execute("SELECT experiment_cohort FROM shorts WHERE id=21").fetchone()[0] == ""
    row = conn.execute(
        "SELECT value FROM system_state WHERE key='experiment_cohort_backfill_v1'"
    ).fetchone()
    assert row and str(row[0]) == "1"

    # Pasada sellada: una fila nueva posterior no se re-marca en una 2ª ejecución.
    conn.execute("INSERT INTO videos(id, channel_id) VALUES (12, 1)")
    _migrate_v77(conn, log)
    assert conn.execute("SELECT experiment_cohort FROM videos WHERE id=12").fetchone()[0] == ""
