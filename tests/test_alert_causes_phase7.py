"""Fase 7 — causas raíz de alertas: ciclo de vida, total/paginación y categorías.

Cubre con DB SQLite temporal:
- create_alert / _maybe_create_alert refrescan título/mensaje/metadata y conservan created_at.
- cierre condicional de upload_pending (subidas hoy / condición cesó).
- cierre condicional de growth_experiment_tick_stale (last_tick reciente).
- deleted_yt_increased no se duplica si el baseline ya está actualizado y no se
  cierra por tiempo.
- get_alerts devuelve total real respetando filtros/silenciadas + paginación offset/limit,
  y añade la categoría derivada sin romper {alerts:[...]}.
"""

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from database.db import init_db
from database.db_extended import ExtendedDatabase
from api.services.lifecycle_monitor import (
    create_alert,
    _maybe_create_alert,
    _auto_resolve_upload_pending,
    _auto_resolve_growth_tick_stale,
    _auto_resolve_stale_warnings,
    alert_category,
)

_EXTRA_DDL = """
CREATE TABLE IF NOT EXISTS system_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL DEFAULT '',
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pipeline_alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type     TEXT NOT NULL CHECK(entity_type IN ('video', 'short', 'system', 'channel')),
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
CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_unique_active
ON pipeline_alerts(entity_type, entity_id, alert_type)
WHERE resolved = 0;

ALTER TABLE videos ADD COLUMN channel_id INTEGER;
ALTER TABLE videos ADD COLUMN status TEXT DEFAULT 'draft';
ALTER TABLE videos ADD COLUMN progress_phase TEXT;
ALTER TABLE videos ADD COLUMN scheduled_upload_at TEXT;
ALTER TABLE videos ADD COLUMN error_message TEXT DEFAULT '';

CREATE TABLE IF NOT EXISTS shorts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id      INTEGER,
    type            TEXT DEFAULT 'clip',
    title           TEXT,
    status          TEXT DEFAULT 'pending',
    youtube_id      TEXT,
    published_at    TIMESTAMP,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def _build_db(tmp_path) -> ExtendedDatabase:
    path = tmp_path / "alert_causes.db"
    init_db(str(path))
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(_EXTRA_DDL)
        conn.commit()
    return ExtendedDatabase(str(path))


# ── 1. create_alert refresca title y conserva created_at ───────────

def test_create_alert_reuse_updates_title_and_preserves_created_at(tmp_path):
    db = _build_db(tmp_path)
    aid = create_alert(
        db, entity_type="system", entity_id=0, alert_type="upload_stalled",
        severity="critical", title="Viejo título", message="viejo",
        metadata={"n": 1},
    )
    assert aid is not None
    with db._connect() as conn:
        conn.execute(
            "UPDATE pipeline_alerts SET created_at='2020-01-01 00:00:00' WHERE id=?",
            (aid,),
        )
        conn.commit()

    again = create_alert(
        db, entity_type="system", entity_id=0, alert_type="upload_stalled",
        severity="critical", title="Nuevo título", message="nuevo",
        metadata={"n": 2},
    )
    assert again is None
    with db._connect() as conn:
        row = conn.execute(
            "SELECT id, title, message, metadata_json, created_at "
            "FROM pipeline_alerts WHERE id=?",
            (aid,),
        ).fetchone()
    assert row["title"] == "Nuevo título"
    assert row["message"] == "nuevo"
    assert json.loads(row["metadata_json"]) == {"n": 2}
    assert row["created_at"] == "2020-01-01 00:00:00"
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pipeline_alerts").fetchone()[0] == 1


def test_maybe_create_alert_reuse_updates_title(tmp_path):
    db = _build_db(tmp_path)
    with db._connect() as conn:
        assert _maybe_create_alert(
            db, conn, "system", 0, None, "some_condition", "warning",
            "Título A", "msg A", {"x": 1},
        ) == 1
        assert _maybe_create_alert(
            db, conn, "system", 0, None, "some_condition", "warning",
            "Título B", "msg B", {"x": 2},
        ) == 0
        conn.commit()
        row = conn.execute(
            "SELECT title, message, metadata_json FROM pipeline_alerts WHERE alert_type='some_condition'"
        ).fetchone()
    assert row["title"] == "Título B"
    assert row["message"] == "msg B"
    assert json.loads(row["metadata_json"]) == {"x": 2}


# ── 2. upload_pending ───────────────────────────────────────────────

def _insert_awaiting(db, vid, scheduled=None):
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO videos (id, canal, video_path, status, scheduled_upload_at)
               VALUES (?, 'canal2', '/tmp/x.mp4', 'awaiting_upload', ?)""",
            (vid, scheduled),
        )
        conn.commit()


def _open_upload_pending(db):
    create_alert(
        db, entity_type="system", entity_id=0, alert_type="upload_pending",
        severity="info", title="Subidas pendientes para hoy", message="pendiente",
    )


def _is_resolved(db, alert_type):
    with db._connect() as conn:
        row = conn.execute(
            "SELECT resolved FROM pipeline_alerts WHERE alert_type=? AND resolved=0 LIMIT 1",
            (alert_type,),
        ).fetchone()
    return row is None


def test_upload_pending_stays_open_while_condition_applies(tmp_path):
    db = _build_db(tmp_path)
    for i in range(6):
        _insert_awaiting(db, i + 1)
    _open_upload_pending(db)
    assert _auto_resolve_upload_pending(db) == 0
    assert not _is_resolved(db, "upload_pending")


def test_upload_pending_resolves_when_today_has_uploads(tmp_path):
    db = _build_db(tmp_path)
    for i in range(6):
        _insert_awaiting(db, i + 1)
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO videos (id, canal, video_path, status, yt_video_id, uploaded_at)
               VALUES (100, 'canal2', '/tmp/ok.mp4', 'published', 'YT100', datetime('now'))"""
        )
        conn.commit()
    _open_upload_pending(db)
    assert _auto_resolve_upload_pending(db) == 1
    assert _is_resolved(db, "upload_pending")


def test_upload_pending_resolves_when_condition_ceased(tmp_path):
    db = _build_db(tmp_path)
    _insert_awaiting(db, 1)  # backlog < 5
    _open_upload_pending(db)
    assert _auto_resolve_upload_pending(db) == 1
    assert _is_resolved(db, "upload_pending")


# ── 3. growth_experiment_tick_stale ────────────────────────────────

def _set_state_last_tick(db, last_tick):
    db.set_system_state(
        "growth_experiment_state_v1",
        json.dumps({"last_tick": last_tick}),
    )


def _open_tick_stale(db):
    create_alert(
        db, entity_type="system", entity_id=0,
        alert_type="growth_experiment_tick_stale", severity="warning",
        title="Experimento growth: tick atrasado", message="atrasado",
    )


def test_growth_tick_stale_resolves_with_recent_last_tick(tmp_path):
    db = _build_db(tmp_path)
    _open_tick_stale(db)
    recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    _set_state_last_tick(db, recent)
    assert _auto_resolve_growth_tick_stale(db) == 1
    assert _is_resolved(db, "growth_experiment_tick_stale")


def test_growth_tick_stale_stays_open_when_last_tick_old(tmp_path):
    db = _build_db(tmp_path)
    _open_tick_stale(db)
    _set_state_last_tick(db, "2020-01-01T00:00:00")
    assert _auto_resolve_growth_tick_stale(db) == 0
    assert not _is_resolved(db, "growth_experiment_tick_stale")


# ── 4. deleted_yt_increased ─────────────────────────────────────────

def _insert_deleted(db, vid):
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO videos (id, canal, video_path, status)
               VALUES (?, 'canal2', '/tmp/x.mp4', 'deleted_on_yt')""",
            (vid,),
        )
        conn.commit()


def test_deleted_yt_no_alert_when_baseline_already_updated(tmp_path):
    from api.services.spam_mitigation import check_deleted_yt_watchdog

    db = _build_db(tmp_path)
    _insert_deleted(db, 1)
    _insert_deleted(db, 2)
    # Primera ejecución: inicializa baseline sin alertar.
    first = check_deleted_yt_watchdog(db)
    assert first["alerted"] is False
    assert db.get_system_state("deleted_yt_baseline") == "2"
    # Segunda ejecución con el mismo total: baseline ya actualizado → no alerta.
    second = check_deleted_yt_watchdog(db)
    assert second["alerted"] is False
    with db._connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM pipeline_alerts WHERE alert_type='deleted_yt_increased'"
        ).fetchone()[0] == 0


def test_deleted_yt_alert_created_once_and_not_time_resolved(tmp_path):
    from api.services.spam_mitigation import check_deleted_yt_watchdog

    db = _build_db(tmp_path)
    _insert_deleted(db, 1)
    assert check_deleted_yt_watchdog(db)["alerted"] is False
    _insert_deleted(db, 2)
    assert check_deleted_yt_watchdog(db)["alerted"] is True
    # Re-ejecución inmediata: sin duplicado.
    assert check_deleted_yt_watchdog(db)["alerted"] is False
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT id, resolved FROM pipeline_alerts WHERE alert_type='deleted_yt_increased'"
        ).fetchall()
    assert len(rows) == 1
    # Aunque sea antiguo, la retención de warnings NO lo cierra por tiempo.
    with db._connect() as conn:
        conn.execute(
            "UPDATE pipeline_alerts SET created_at=datetime('now','-30 days')"
        )
        conn.commit()
    assert _auto_resolve_stale_warnings(db) == 0
    with db._connect() as conn:
        assert conn.execute(
            "SELECT resolved FROM pipeline_alerts WHERE alert_type='deleted_yt_increased'"
        ).fetchone()[0] == 0


# ── 5. get_alerts: total, paginación, categorías ───────────────────

def _seed_monitor_alerts(db):
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, canal, video_path, status, titulo_final) "
            "VALUES (5, 'canal2', '/tmp/v.mp4', 'error', 'Vídeo Cinco')"
        )
        conn.execute(
            "INSERT INTO system_state(key, value) VALUES ('silenced_alert_types', ?)",
            (json.dumps(["silenced_type"]),),
        )
        alerts = [
            # entity_type, entity_id, channel_id, alert_type, severity, title, resolved, created
            ("video", 5, 1, "failed", "critical", "crit 1", 0, "2026-01-04 10:00:00"),
            ("video", 5, 1, "stuck", "warning", "warn 1", 0, "2026-01-03 10:00:00"),
            ("system", 0, None, "upload_pending", "info", "pend", 0, "2026-01-02 10:00:00"),
            ("system", 0, None, "silenced_type", "critical", "oculta", 0, "2026-01-01 10:00:00"),
            ("system", 0, None, "improvement_deployed", "info", "hecho", 0, "2026-01-05 10:00:00"),
            ("video", 5, 1, "failed", "critical", "resuelta", 1, "2026-01-06 10:00:00"),
        ]
        conn.executemany(
            """INSERT INTO pipeline_alerts
               (entity_type, entity_id, channel_id, alert_type, severity, title,
                resolved, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            alerts,
        )
        conn.commit()


def _call_get_alerts(db, monkeypatch, **kw):
    import api.routers.monitor as mon
    monkeypatch.setattr(mon, "get_db", lambda: db)
    params = dict(
        status="active", severity=None, entity_type=None, channel_id=None,
        limit=50, offset=0, alert_type=None,
    )
    params.update(kw)
    return mon.get_alerts(**params)


def test_get_alerts_total_respects_filters_and_silenced(tmp_path, monkeypatch):
    db = _build_db(tmp_path)
    _seed_monitor_alerts(db)
    res = _call_get_alerts(db, monkeypatch)
    # 5 activas, pero 1 silenciada → 4 visibles
    assert res["total"] == 4
    assert len(res["alerts"]) == 4
    assert {a["alert_type"] for a in res["alerts"]} == {
        "failed", "stuck", "upload_pending", "improvement_deployed",
    }
    by_type = {a["alert_type"]: a for a in res["alerts"]}
    assert by_type["upload_pending"]["category"] == "informational"
    assert by_type["improvement_deployed"]["category"] == "completed"
    assert by_type["failed"]["category"] == "problem"
    # entity_title presente en alertas de vídeo
    assert by_type["failed"]["entity_title"] == "Vídeo Cinco"


def test_get_alerts_pagination_total_independent_of_limit(tmp_path, monkeypatch):
    db = _build_db(tmp_path)
    _seed_monitor_alerts(db)
    page1 = _call_get_alerts(db, monkeypatch, limit=2, offset=0)
    page2 = _call_get_alerts(db, monkeypatch, limit=2, offset=2)
    assert page1["total"] == 4 and page2["total"] == 4
    assert len(page1["alerts"]) == 2 and len(page2["alerts"]) == 2
    ids1 = {a["id"] for a in page1["alerts"]}
    ids2 = {a["id"] for a in page2["alerts"]}
    assert ids1.isdisjoint(ids2)
    assert ids1 | ids2 == {a["id"] for a in _call_get_alerts(db, monkeypatch)["alerts"]}

    # Filtro de severidad también se refleja en total.
    only_crit = _call_get_alerts(db, monkeypatch, severity="critical", limit=1)
    assert only_crit["total"] == 1
    assert len(only_crit["alerts"]) == 1

    # Filtro por alert_type.
    one_type = _call_get_alerts(db, monkeypatch, alert_type="upload_pending")
    assert one_type["total"] == 1


def test_alert_category_classification():
    assert alert_category("ia_backfill_complete", "info") == "completed"
    assert alert_category("recovery_checkpoint_48h", "info") == "completed"
    assert alert_category("upload_pending", "info") == "informational"
    assert alert_category("phase_nonfatal", "warning") == "problem"
    assert alert_category("egress_ip_down", "critical") == "problem"
