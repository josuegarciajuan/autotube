"""Agrupación de alertas por causa (server-side) + endpoint y status-bar.

Cubre con DB SQLite temporal:
- group_alerts: 3 phase_nonfatal de pantallas finales -> 1 grupo count 3.
- failed: 2 dedup ('tema ya consumido') + 1 RAM -> 2 grupos.
- planned_slots collision agrupa dos alert_types error_* distintos.
- cause_key/cause_label y resto de reglas.
- get_alert_groups: total_groups/critical_groups, filtro por severidad,
  silenced excluido, entity_title/entity_slug.
- status-bar: critical_alerts = grupos críticos (no filas) + critical_alert_rows.
"""

import json
import sqlite3

import pytest

from database.db import init_db
from database.db_extended import ExtendedDatabase
from api.services.alert_grouping import (
    cause_key,
    cause_label,
    group_alerts,
    summarize_groups,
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

CREATE TABLE IF NOT EXISTS generation_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    status          TEXT DEFAULT 'pending',
    video_id        INTEGER,
    phase           TEXT
);
"""


def _build_db(tmp_path) -> ExtendedDatabase:
    path = tmp_path / "alert_grouping.db"
    init_db(str(path))
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(_EXTRA_DDL)
        conn.execute(
            "INSERT INTO videos (id, canal, video_path, status, titulo_final) "
            "VALUES (5, 'canal2', '/tmp/v.mp4', 'error', 'Vídeo Cinco')"
        )
        conn.commit()
    return ExtendedDatabase(str(path))


def _alert(alert_type, message="", severity="warning", **kw):
    base = {
        "id": kw.pop("id", 1),
        "alert_type": alert_type,
        "severity": severity,
        "title": kw.pop("title", "t"),
        "message": message,
        "created_at": kw.pop("created_at", "2026-01-01 10:00:00"),
        "entity_type": kw.pop("entity_type", "system"),
        "entity_id": kw.pop("entity_id", None),
        "channel_id": kw.pop("channel_id", None),
        "acknowledged": kw.pop("acknowledged", 0),
        "resolved": kw.pop("resolved", 0),
        "entity_title": kw.pop("entity_title", None),
        "entity_slug": kw.pop("entity_slug", None),
    }
    base.update(kw)
    return base


# ── 1. Reglas de causa ──────────────────────────────────────────────

def test_cause_key_rules():
    assert cause_key(_alert(
        "phase_nonfatal", "No se pudieron configurar las pantallas finales para YT1"
    )) == "end_screens_config_failed"
    assert cause_key(_alert("failed", "tema ya consumido 'foo'")) == "script_candidates_exhausted"
    assert cause_key(_alert("failed", "RAM too low: 3 active + 1.2 GB free")) == "generation_capacity_ram"
    assert cause_key(_alert("failed", "local_fallback_deferred after attempts")) == "render_capacity_deferred"
    assert cause_key(_alert("failed", "render: timeout")) == "render_capacity_deferred"
    assert cause_key(_alert("failed", "boom")) == "generation_failed_other"
    assert cause_key(_alert("longform_visibility_mismatch", "BD=public; YouTube=age_restricted")) == "longform_age_restricted"
    assert cause_key(_alert("longform_visibility_mismatch", "BD=public; YouTube=removed")) == "longform_removed"
    assert cause_key(_alert("longform_visibility_mismatch", "otra cosa")) == "longform_visibility_mismatch"
    assert cause_key(_alert("packaging_invalid", "x")) == "packaging_invalid"
    assert cause_key(_alert("title_similarity_warning", "x")) == "title_similarity"
    assert cause_key(_alert("content_safety_starvation", "x")) == "content_safety_starvation"
    assert cause_key(_alert("narration_unverified", "x")) == "narration_unverified"
    assert cause_key(_alert(
        "error_optimal_slots", "UNIQUE constraint failed: planned_slots.channel_id"
    )) == "planned_slots_collision"
    assert cause_key(_alert("stuck", "x")) == "stuck"


def test_cause_labels():
    assert cause_label("end_screens_config_failed") == "Pantallas finales no configuradas"
    assert cause_label("planned_slots_collision") == "Colisiones de planificación"
    assert cause_label("stuck") == "Stuck"


# ── 2. Agrupación ───────────────────────────────────────────────────

def test_group_three_end_screens_alerts_into_one():
    alerts = [
        _alert("phase_nonfatal", "No se pudieron configurar las pantallas finales para YT%d" % i,
               severity="warning", entity_type="video", entity_id=i, id=i,
               created_at=f"2026-01-0{i} 10:00:00")
        for i in (1, 2, 3)
    ]
    groups = group_alerts(alerts)
    assert len(groups) == 1
    g = groups[0]
    assert g["key"] == "end_screens_config_failed"
    assert g["label"] == "Pantallas finales no configuradas"
    assert g["count"] == 3
    assert g["entity_count"] == 3
    assert g["severity"] == "warning"
    assert g["category"] == "problem"
    assert g["first_at"] == "2026-01-01 10:00:00"
    assert g["latest_at"] == "2026-01-03 10:00:00"
    assert g["alert_types"] == ["phase_nonfatal"]
    assert len(g["items"]) == 3
    # items ordenados más reciente primero
    assert g["items"][0]["entity_id"] == 3
    assert set(g["items"][0]) == {
        "id", "alert_type", "severity", "title", "message", "created_at",
        "entity_type", "entity_id", "channel_id", "acknowledged", "resolved",
        "entity_title", "entity_slug",
    }


def test_group_failed_dedup_and_ram_into_two_groups():
    alerts = [
        _alert("failed", "tema ya consumido 'x'", severity="warning", entity_type="short", entity_id=1, id=1),
        _alert("failed", "tema ya consumido 'y'", severity="warning", entity_type="short", entity_id=2, id=2),
        _alert("failed", "RAM too low: 2 active + 0.9 GB free", severity="critical", entity_type="video", entity_id=3, id=3),
    ]
    groups = group_alerts(alerts)
    assert len(groups) == 2
    by_key = {g["key"]: g for g in groups}
    assert by_key["script_candidates_exhausted"]["count"] == 2
    assert by_key["script_candidates_exhausted"]["entity_count"] == 2
    assert by_key["generation_capacity_ram"]["count"] == 1
    assert by_key["generation_capacity_ram"]["severity"] == "critical"
    # critical (problem) primero
    assert groups[0]["key"] == "generation_capacity_ram"


def test_planned_slots_collision_merges_two_alert_types():
    alerts = [
        _alert("error_optimal_slots", "sqlite3.IntegrityError: UNIQUE constraint failed: planned_slots.channel_id, planned_slots.target_public_at", severity="critical", id=1),
        _alert("error_publish_repack", "UNIQUE constraint failed: planned_slots.channel_id, planned_slots.target_public_at", severity="critical", id=2),
    ]
    groups = group_alerts(alerts)
    assert len(groups) == 1
    g = groups[0]
    assert g["key"] == "planned_slots_collision"
    assert g["count"] == 2
    assert g["alert_types"] == ["error_optimal_slots", "error_publish_repack"]
    assert g["label"] == "Colisiones de planificación"


def test_group_ordering_problem_before_info_and_severity():
    alerts = [
        _alert("upload_pending", "pend", severity="info", id=1,
               created_at="2026-01-05 10:00:00"),
        _alert("failed", "boom", severity="warning", id=2,
               created_at="2026-01-01 10:00:00"),
        _alert("failed", "RAM too low", severity="critical", id=3,
               created_at="2026-01-02 10:00:00"),
    ]
    groups = group_alerts(alerts)
    assert [g["key"] for g in groups] == [
        "generation_capacity_ram",
        "generation_failed_other",
        "upload_pending",
    ]


def test_summarize_groups_counts():
    alerts = [
        _alert("failed", "RAM too low", severity="critical", id=1),
        _alert("phase_nonfatal", "pantallas finales", severity="warning", id=2),
        _alert("upload_pending", "p", severity="info", id=3),
    ]
    summary = summarize_groups(group_alerts(alerts))
    assert summary["total_groups"] == 3
    assert summary["problem_groups"] == 2
    assert summary["critical_groups"] == 1
    assert summary["warning_groups"] == 1
    assert summary["info_groups"] == 1
    assert summary["total_alerts"] == 3


# ── 3. Endpoint GET /monitor/alert-groups ───────────────────────────

def _seed(db):
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, canal, video_path, status, titulo_final) "
            "VALUES (6, 'canal2', '/tmp/v6.mp4', 'error', 'Vídeo Seis')"
        )
        conn.execute(
            "INSERT INTO shorts (id, channel_id, title) VALUES (7, 1, 'Short Siete')"
        )
        conn.execute(
            "INSERT INTO system_state(key, value) VALUES ('silenced_alert_types', ?)",
            (json.dumps(["silenced_type"]),),
        )
        rows = [
            # entity_type, entity_id, channel_id, alert_type, severity, title, message, resolved, created
            ("video", 5, 1, "phase_nonfatal", "warning", "end 1",
             "No se pudieron configurar las pantallas finales para YT1", 0, "2026-01-04 10:00:00"),
            ("video", 6, 1, "phase_nonfatal", "warning", "end 2",
             "No se pudieron configurar las pantallas finales para YT2", 0, "2026-01-03 10:00:00"),
            ("short", 7, 1, "failed", "critical", "ram",
             "RAM too low: 2 active", 0, "2026-01-05 10:00:00"),
            ("system", 0, None, "upload_pending", "info", "pend", "p", 0, "2026-01-02 10:00:00"),
            ("system", 0, None, "silenced_type", "critical", "oculta", "x", 0, "2026-01-01 10:00:00"),
            ("video", 5, 1, "failed", "critical", "resuelta", "boom", 1, "2026-01-06 10:00:00"),
        ]
        conn.executemany(
            """INSERT INTO pipeline_alerts
               (entity_type, entity_id, channel_id, alert_type, severity, title,
                message, resolved, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.commit()


def _call_groups(db, monkeypatch, **kw):
    import api.routers.monitor as mon
    monkeypatch.setattr(mon, "get_db", lambda: db)
    params = {"status": "active", "severity": None, "channel_id": None}
    params.update(kw)
    return mon.get_alert_groups(**params)


def test_alert_groups_endpoint_counts_and_filters(tmp_path, monkeypatch):
    db = _build_db(tmp_path)
    _seed(db)

    res = _call_groups(db, monkeypatch)
    # Activas visibles: 2 end_screens (agrupadas), 1 ram (critical), 1 info
    assert res["total_groups"] == 3
    assert res["problem_groups"] == 2
    assert res["critical_groups"] == 1
    assert res["warning_groups"] == 1
    assert res["info_groups"] == 1
    assert res["total_alerts"] == 4
    by_key = {g["key"]: g for g in res["groups"]}
    assert by_key["end_screens_config_failed"]["count"] == 2
    end_items = by_key["end_screens_config_failed"]["items"]
    assert end_items[0]["entity_title"] == "Vídeo Cinco"
    assert end_items[0]["entity_slug"] == "canal2"
    assert by_key["generation_capacity_ram"]["items"][0]["entity_title"] == "Short Siete"
    # silenced_type excluido
    assert "silenced_type" not in by_key

    only_crit = _call_groups(db, monkeypatch, severity="critical")
    assert only_crit["total_groups"] == 1
    assert only_crit["critical_groups"] == 1
    assert only_crit["groups"][0]["key"] == "generation_capacity_ram"

    by_channel = _call_groups(db, monkeypatch, channel_id=1)
    assert by_channel["total_groups"] == 2
    assert {g["key"] for g in by_channel["groups"]} == {
        "end_screens_config_failed", "generation_capacity_ram",
    }
    no_alerts = _call_groups(db, monkeypatch, channel_id=999)
    assert no_alerts["total_groups"] == 0


# ── 4. Status bar: grupos críticos ──────────────────────────────────

def test_status_bar_counts_critical_groups(tmp_path, monkeypatch):
    import api.routers.monitor as mon

    db = _build_db(tmp_path)
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, canal, video_path, status, titulo_final) "
            "VALUES (6, 'canal2', '/tmp/v6.mp4', 'error', 'Vídeo Seis')"
        )
        conn.execute(
            "INSERT INTO shorts (id, channel_id, title) VALUES (7, 1, 'Short Siete')"
        )
        rows = [
            # Dos filas de la MISMA causa crítica (phase_nonfatal/pantallas)
            ("video", 5, 1, "phase_nonfatal", "critical", "e1",
             "No se pudieron configurar las pantallas finales para YT1"),
            ("video", 6, 1, "phase_nonfatal", "critical", "e2",
             "No se pudieron configurar las pantallas finales para YT2"),
            # Otra causa crítica distinta
            ("short", 7, 1, "failed", "critical", "ram", "RAM too low: 2 active"),
            # Una fila de tipo silenciado (no debe contar)
            ("system", 0, None, "silenced_type", "critical", "oculta", "x"),
        ]
        conn.executemany(
            """INSERT INTO pipeline_alerts
               (entity_type, entity_id, channel_id, alert_type, severity, title, message)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.execute(
            "INSERT INTO system_state(key, value) VALUES ('silenced_alert_types', ?)",
            (json.dumps(["silenced_type"]),),
        )
        conn.commit()

    monkeypatch.setattr(mon, "get_db", lambda: db)
    monkeypatch.setattr("pipeline.ram_governor.available_mb", lambda: 2048)
    mon._STATUS_BAR_CACHE.clear()
    try:
        res = mon.get_status_bar()
    finally:
        mon._STATUS_BAR_CACHE.clear()

    assert res["critical_alerts"] == 2  # 2 causas críticas, no 3 filas
    assert res["critical_alert_rows"] == 3
