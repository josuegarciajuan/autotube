"""Tests del controlador autónomo del experimento de crecimiento.

Sin red. Base SQLite temporal con las tablas mínimas que usa el controlador.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config.growth_experiment as ge
from api.services import growth_controller as gc

STARTED = "2026-01-01T10:00:00"


def _schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            slug TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL DEFAULT '{}',
            active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE channel_delivery_state (
            channel_id INTEGER PRIMARY KEY, state TEXT NOT NULL DEFAULT 'normal',
            override_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT
        );
        CREATE TABLE scheduling_replan_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
            date_key TEXT NOT NULL, reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(channel_id, date_key, reason)
        );
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
            yt_video_id TEXT, actual_published_at TEXT, published_at TEXT,
            target_public_at TEXT, uploaded_at TEXT, created_at TEXT,
            experiment_cohort TEXT DEFAULT ''
        );
        CREATE TABLE shorts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
            youtube_id TEXT, actual_published_at TEXT, published_at TEXT,
            publish_at TEXT, created_at TEXT, title TEXT,
            status TEXT DEFAULT 'published', experiment_cohort TEXT DEFAULT ''
        );
        CREATE TABLE short_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT, short_id INTEGER, yt_video_id TEXT,
            views INTEGER DEFAULT 0, subscribers_gained INTEGER DEFAULT 0
        );
        CREATE TABLE video_reach_daily (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, yt_video_id TEXT,
            date TEXT, impressions INTEGER DEFAULT 0, impressions_ctr REAL DEFAULT 0,
            retention_pct REAL DEFAULT 0, views INTEGER DEFAULT 0, subs_gained INTEGER DEFAULT 0
        );
        CREATE TABLE topic_demand_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, query TEXT,
            source TEXT DEFAULT 'autocomplete', demand_score REAL DEFAULT 0,
            status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()


def _make_db(tmp_path):
    from database.db_extended import ExtendedDatabase

    path = tmp_path / "growth.db"
    conn = sqlite3.connect(path)
    _schema(conn)
    conn.close()
    db = ExtendedDatabase(str(path))
    # Participantes + un canal ajeno que no debe tocarse nunca.
    conn = sqlite3.connect(path)
    for cid, slug in ((1, "canal2"), (2, "canal3"), (3, "canal4"), (4, "canal5"), (9, "canal6")):
        conn.execute(
            "INSERT INTO channels(id, name, slug, config_json, active) VALUES (?,?,?,?,1)",
            (cid, slug, slug, json.dumps({"public_videos_per_day": 2, "native_shorts_per_day": 3})),
        )
        conn.execute(
            "INSERT INTO channel_delivery_state(channel_id, state, override_json) VALUES (?, 'normal', ?)",
            (cid, json.dumps({"public_videos_per_day": 2, "native_shorts_per_day": 3})),
        )
    conn.commit()
    conn.close()
    return db, path


def _seed_reach(conn, channel_id, yt_id, date, imps, ctr, views, subs, ret):
    conn.execute(
        """INSERT INTO video_reach_daily
           (channel_id, yt_video_id, date, impressions, impressions_ctr, retention_pct, views, subs_gained)
           VALUES (?,?,?,?,?,?,?,?)""",
        (channel_id, yt_id, date, imps, ctr, ret, views, subs),
    )


def _seed_baseline_long(conn, channel_id, prefix, date, imps=1000, ctr=5.0, views=100, ret=50):
    for i in range(3):
        yt = f"{prefix}L{i}"
        conn.execute(
            "INSERT INTO videos(channel_id, yt_video_id, published_at) VALUES (?,?,?)",
            (channel_id, yt, date),
        )
        _seed_reach(conn, channel_id, yt, date, imps, ctr, views, 0, ret)


def _seed_baseline_short(conn, channel_id, prefix, date, views=1000, subs=10, imps=5000):
    for i in range(3):
        yt = f"{prefix}S{i}"
        conn.execute(
            "INSERT INTO shorts(channel_id, youtube_id, published_at, title) VALUES (?,?,?,?)",
            (channel_id, yt, date, f"short {i}"),
        )
        _seed_reach(conn, channel_id, yt, date, imps, 0, views, subs, 0)


def _set_started(db, started=STARTED):
    db.set_system_state("growth_experiment_started_at", started)


@pytest.fixture()
def enabled(monkeypatch):
    monkeypatch.setattr(ge, "EXPERIMENT_ENABLED", True)


# ---------------------------------------------------------------------------
# compute_phase
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "days,expected",
    [
        (0, "S1"), (6, "S1"),
        (7, "S2_S3"), (20, "S2_S3"),
        (21, "S4_S6"), (48, "S4_S6"),
        (49, "S7_S8"), (59, "S7_S8"),
        (60, "DONE"),
    ],
)
def test_compute_phase_borders(days, expected):
    start = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    state = {"started_at": STARTED, "phase_override": None}
    now = start + timedelta(days=days)
    assert gc.compute_phase(state, now) == expected


def test_compute_phase_override():
    state = {"started_at": STARTED, "phase_override": "S7_S8"}
    assert gc.compute_phase(state, datetime(2026, 1, 2, tzinfo=timezone.utc)) == "S7_S8"


# ---------------------------------------------------------------------------
# todays_bonus
# ---------------------------------------------------------------------------
def test_todays_bonus_deterministic_by_weekday():
    state = {"channels": {"canal2": {"bonus": {"longs": True, "shorts": True}}}}
    from datetime import date

    assert gc.todays_bonus(state, "canal2", date(2026, 1, 5)) == {"longs": 0, "shorts": 1}  # lun
    assert gc.todays_bonus(state, "canal2", date(2026, 1, 6)) == {"longs": 1, "shorts": 0}  # mar
    assert gc.todays_bonus(state, "canal2", date(2026, 1, 7)) == {"longs": 0, "shorts": 1}  # mié
    assert gc.todays_bonus(state, "canal2", date(2026, 1, 9)) == {"longs": 1, "shorts": 0}  # vie
    assert gc.todays_bonus(state, "canal2", date(2026, 1, 10)) == {"longs": 0, "shorts": 1}  # sáb
    assert gc.todays_bonus(state, "canal2", date(2026, 1, 11)) == {"longs": 0, "shorts": 0}  # dom


def test_todays_bonus_requires_active_flag():
    state = {"channels": {"canal2": {"bonus": {"longs": False, "shorts": False}}}}
    from datetime import date

    assert gc.todays_bonus(state, "canal2", date(2026, 1, 6)) == {"longs": 0, "shorts": 0}
    assert gc.todays_bonus(state, "canal6", date(2026, 1, 6)) == {"longs": 0, "shorts": 0}


# ---------------------------------------------------------------------------
# S1: sin bonus, idempotente
# ---------------------------------------------------------------------------
def test_run_tick_s1_no_bonus_and_idempotent(tmp_path, enabled):
    db, _ = _make_db(tmp_path)
    _set_started(db)  # día 0 → S1
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    first = gc.run_tick(db, now=now)
    assert first["phase"] == "S1"
    assert first["granted"] == []
    state1 = gc.load_state(db)
    assert all(not (ch["bonus"]["longs"] or ch["bonus"]["shorts"]) for ch in state1["channels"].values())
    n_actions = len(state1["actions"])
    n_interv = len(state1["interventions"])

    second = gc.run_tick(db, now=now)
    state2 = gc.load_state(db)
    assert second["phase"] == "S1"
    assert second["granted"] == []
    assert len(state2["actions"]) == n_actions
    # No se duplican intervenciones de fase (last_tick no cuenta como intervención).
    assert len(state2["interventions"]) == n_interv


# ---------------------------------------------------------------------------
# S4_S6: gates sin muestra NO conceden; con muestra sí; cadencia por día
# ---------------------------------------------------------------------------
def _seed_good_cohort(conn, channel_id, now, prefix="C", cohort="experiment"):
    pub = (now - timedelta(days=10)).date().isoformat()
    for i in range(3):
        yt = f"{prefix}L{i}"
        conn.execute(
            "INSERT INTO videos(channel_id, yt_video_id, published_at, experiment_cohort) "
            "VALUES (?,?,?,?)",
            (channel_id, yt, pub, cohort),
        )
        _seed_reach(conn, channel_id, yt, pub, 2000, 5.0, 200, 0, 50)
    for i in range(3):
        yt = f"{prefix}S{i}"
        conn.execute(
            "INSERT INTO shorts(channel_id, youtube_id, published_at, title, experiment_cohort) "
            "VALUES (?,?,?,?,?)",
            (channel_id, yt, pub, f"cshort {i}", cohort),
        )
        _seed_reach(conn, channel_id, yt, pub, 10000, 0, 2000, 20, 0)


def test_run_tick_s4_no_sample_does_not_grant(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)  # started 2026-01-01
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)  # día 30 → S4_S6
    summary = gc.run_tick(db, now=now, dry_run=False)
    assert summary["phase"] == "S4_S6"
    assert summary["granted"] == []
    state = gc.load_state(db)
    assert not state["channels"]["canal2"]["bonus"]["longs"]
    assert not state["channels"]["canal2"]["bonus"]["shorts"]


def test_run_tick_s4_grants_and_writes_bonus_only_bonus_days(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    conn = sqlite3.connect(path)
    # Baseline 28 d previos: 2025-12-04 .. 2025-12-31
    _seed_baseline_long(conn, 1, "B", "2025-12-15")
    _seed_baseline_short(conn, 1, "B", "2025-12-15")
    now = datetime(2026, 1, 27, 12, 0, tzinfo=timezone.utc)  # martes, día 26 → S4_S6
    _seed_good_cohort(conn, 1, now)
    conn.commit()
    conn.close()

    summary = gc.run_tick(db, now=now, dry_run=False)
    assert summary["phase"] == "S4_S6"
    granted = {(g["slug"], g["format"]) for g in summary["granted"]}
    assert ("canal2", "longs") in granted and ("canal2", "shorts") in granted

    # Martes (weekday=1): bonus largo activo → base(2)+1=3; shorts base(3)+0=3.
    cur_l, cur_s = gc._current_base(db, 1)
    assert (cur_l, cur_s) == (3, 3)

    # Jueves de la misma semana (día 28): no hay bonus de largo → base 2.
    now_thu = datetime(2026, 1, 29, 12, 0, tzinfo=timezone.utc)
    gc.run_tick(db, now=now_thu, dry_run=False)
    cur_l, cur_s = gc._current_base(db, 1)
    assert (cur_l, cur_s) == (2, 3)


# ---------------------------------------------------------------------------
# Retirada: caída ≥15 % en 2 ventanas → revoca y restaura baseline
# ---------------------------------------------------------------------------
def test_revoke_restores_baseline(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    # Estado pre-cargado: bonus de largos ya activo, una ventana de caída contada.
    state = gc.load_state(db)
    state["phase"] = "S4_S6"
    state["baseline"]["canal2"] = {
        "long_impr_median": 1000, "long_ctr_pct": 5.0, "long_views_median": 100,
        "long_retention_pct": 50, "short_views_median": 1000, "short_subs_per_1k": 10,
        "short_impr_median": 5000, "short_retention_pct": 0,
        "longs_per_day": 2, "shorts_per_day": 3,
    }
    state["channels"]["canal2"]["override_baseline"] = {
        "public_videos_per_day": 2, "native_shorts_per_day": 3,
    }
    state["channels"]["canal2"]["bonus"] = {"longs": True, "shorts": False}
    state["channels"]["canal2"]["revoked_windows"] = 1
    state["channels"]["canal2"]["last_revoke_window"] = "old-window"
    gc.save_state(db, state)
    # Override actual "boosted".
    from api.services.channel_policy import apply_publish_override

    apply_publish_override(1, db, longs_per_day=3, native_shorts_per_day=3)

    # Cohorte con caída fuerte de impresiones (−50 % vs baseline 1000).
    conn = sqlite3.connect(path)
    pub = (now - timedelta(days=10)).date().isoformat()
    for i in range(3):
        yt = f"D{i}"
        conn.execute(
            "INSERT INTO videos(channel_id, yt_video_id, published_at, experiment_cohort) "
            "VALUES (?,?,?,?)",
            (1, yt, pub, "experiment"),
        )
        _seed_reach(conn, 1, yt, pub, 500, 5.0, 100, 0, 50)
    conn.commit()
    conn.close()

    summary = gc.run_tick(db, now=now, dry_run=False)
    assert "canal2" in summary["revoked"]
    state = gc.load_state(db)
    assert state["channels"]["canal2"]["bonus"]["longs"] is False
    assert state["channels"]["canal2"]["revoked_windows"] == 0
    cur_l, cur_s = gc._current_base(db, 1)
    assert (cur_l, cur_s) == (2, 3)  # baseline exacto restaurado


# ---------------------------------------------------------------------------
# Kill-switch
# ---------------------------------------------------------------------------
def test_kill_switch_restores_and_does_not_touch_when_no_bonus(tmp_path, monkeypatch):
    db, _ = _make_db(tmp_path)
    _set_started(db)
    state = gc.load_state(db)
    state["channels"]["canal2"]["override_baseline"] = {
        "public_videos_per_day": 2, "native_shorts_per_day": 3,
    }
    state["channels"]["canal2"]["bonus"] = {"longs": True, "shorts": True}
    gc.save_state(db, state)
    from api.services.channel_policy import apply_publish_override

    apply_publish_override(1, db, longs_per_day=3, native_shorts_per_day=3)

    monkeypatch.setattr(ge, "EXPERIMENT_ENABLED", False)
    summary = gc.run_tick(db, now=datetime(2026, 1, 31, tzinfo=timezone.utc))
    assert summary["skipped"] == "disabled"
    cur_l, cur_s = gc._current_base(db, 1)
    assert (cur_l, cur_s) == (2, 3)
    state = gc.load_state(db)
    assert state["channels"]["canal2"]["bonus"] == {"longs": False, "shorts": False}


def test_kill_switch_no_bonus_leaves_cadence(tmp_path, monkeypatch):
    db, _ = _make_db(tmp_path)
    _set_started(db)
    monkeypatch.setattr(ge, "EXPERIMENT_ENABLED", False)
    summary = gc.run_tick(db, now=datetime(2026, 1, 31, tzinfo=timezone.utc))
    assert summary["skipped"] == "disabled"
    assert summary["changes"] == []
    cur_l, cur_s = gc._current_base(db, 1)
    assert (cur_l, cur_s) == (2, 3)


# ---------------------------------------------------------------------------
# YPP / status
# ---------------------------------------------------------------------------
def test_set_ypp_rejects_outsider_and_status_scope(tmp_path):
    db, _ = _make_db(tmp_path)
    _set_started(db)
    with pytest.raises(ValueError):
        gc.set_ypp_hours(db, "canal6", 12)
    entry = gc.set_ypp_hours(db, "canal2", 12.5, source="studio")
    assert entry["hours"] == 12.5
    st = gc.status(db)
    assert "canal6" not in st["channels"]
    assert set(st["channels"]) == set(ge.participants())
    assert st["ypp"]["canal2"]["hours"] == 12.5


def test_status_is_read_only(tmp_path):
    db, path = _make_db(tmp_path)
    _set_started(db)
    conn = sqlite3.connect(path)
    before = conn.execute("SELECT COUNT(*) FROM system_state").fetchone()[0]
    conn.close()
    gc.status(db)
    conn = sqlite3.connect(path)
    after = conn.execute("SELECT COUNT(*) FROM system_state").fetchone()[0]
    conn.close()
    assert after == before


# ---------------------------------------------------------------------------
# Cohorte legacy excluida de gates (solo experiment_cohort='experiment')
# ---------------------------------------------------------------------------
def test_gates_ignore_legacy_cohort(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    state = gc.load_state(db)
    state["baseline"]["canal2"] = {
        "long_impr_median": 1000, "long_ctr_pct": 5.0, "long_views_median": 100,
        "long_retention_pct": 50, "short_views_median": 1000, "short_subs_per_1k": 10,
        "short_impr_median": 5000, "short_retention_pct": 0,
        "longs_per_day": 2, "shorts_per_day": 3,
    }
    gc.save_state(db, state)
    conn = sqlite3.connect(path)
    # Solo legacy en la ventana de gates (aunque con métricas buenas) → sin_muestra.
    _seed_good_cohort(conn, 1, now, prefix="OLD", cohort="legacy")
    conn.commit()
    conn.close()
    gate = gc.evaluate_gates(db, gc.load_state(db), "canal2", now=now)
    assert gate["long"]["passed"] is False
    assert gate["long"]["reason"] == "sin_muestra"
    assert gate["short"]["passed"] is False
    assert gate["short"]["reason"] == "sin_muestra"


def test_gates_count_only_experiment_not_legacy(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    state = gc.load_state(db)
    state["baseline"]["canal2"] = {
        "long_impr_median": 1000, "long_ctr_pct": 5.0, "long_views_median": 100,
        "long_retention_pct": 50, "short_views_median": 1000, "short_subs_per_1k": 10,
        "short_impr_median": 5000, "short_retention_pct": 0,
        "longs_per_day": 2, "shorts_per_day": 3,
    }
    gc.save_state(db, state)
    conn = sqlite3.connect(path)
    _seed_good_cohort(conn, 1, now, prefix="EXP", cohort="experiment")
    # Legacy con métricas malísimas no debe hundir la mediana experiment.
    _seed_good_cohort(conn, 1, now, prefix="LEG", cohort="legacy")
    conn.execute("UPDATE video_reach_daily SET impressions=1, views=1 WHERE yt_video_id LIKE 'LEG%'")
    conn.execute("UPDATE video_reach_daily SET views=1 WHERE yt_video_id LIKE 'LEG%'")
    conn.commit()
    conn.close()
    gate = gc.evaluate_gates(db, gc.load_state(db), "canal2", now=now)
    assert gate["long"]["passed"] is True
    assert gate["long"]["metrics"]["n"] == 3


# ---------------------------------------------------------------------------
# Salvaguardas S4: suelo absoluto, drenaje de shorts, frescura del tick
# ---------------------------------------------------------------------------
def _seed_cohort_metrics(conn, channel_id, now, prefix, imps, ctr, views, ret):
    pub = (now - timedelta(days=10)).date().isoformat()
    for i in range(3):
        yt = f"{prefix}{i}"
        conn.execute(
            "INSERT INTO videos(channel_id, yt_video_id, published_at, experiment_cohort) "
            "VALUES (?,?,?, 'experiment')",
            (channel_id, yt, pub),
        )
        _seed_reach(conn, channel_id, yt, pub, imps, ctr, views, 0, ret)


def test_long_gate_absolute_floor_blocks_tiny_median(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    state = gc.load_state(db)
    state["baseline"]["canal2"] = {
        "long_impr_median": 9.0, "long_ctr_pct": 2.39, "long_views_median": 1.0,
        "long_retention_pct": 36.6, "short_views_median": 380.0,
        "short_subs_per_1k": 1.73, "short_impr_median": 53.0,
        "short_retention_pct": 51.9, "longs_per_day": 2, "shorts_per_day": 3,
    }
    gc.save_state(db, state)
    conn = sqlite3.connect(path)
    # +33 % de 9 → 12 impresiones, pero absoluto +3 < suelo 50.
    _seed_cohort_metrics(conn, 1, now, "TINY", 12, 2.39, 2, 36.6)
    conn.commit()
    conn.close()
    gate = gc.evaluate_gates(db, gc.load_state(db), "canal2", now=now)
    assert gate["long"]["passed"] is False
    assert gate["long"]["reason"] == "delta_abs_insuficiente"
    assert gate["long"]["delta"]["impressions_abs"] == 3.0


def test_long_gate_absolute_floor_does_not_block_canal5_normal_case(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    now = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
    state = gc.load_state(db)
    state["baseline"]["canal5"] = {
        "long_impr_median": 578.5, "long_ctr_pct": 1.21, "long_views_median": 11.0,
        "long_retention_pct": 25.8, "short_views_median": 86.5,
        "short_subs_per_1k": 0.8, "short_impr_median": 54.0,
        "short_retention_pct": 29.3, "longs_per_day": 2, "shorts_per_day": 3,
    }
    gc.save_state(db, state)
    conn = sqlite3.connect(path)
    _seed_cohort_metrics(conn, 4, now, "C5", 700, 1.21, 14, 25.8)
    conn.commit()
    conn.close()
    gate = gc.evaluate_gates(db, gc.load_state(db), "canal5", now=now)
    assert gate["long"]["passed"] is True


def test_short_drain_mode_blocks_shorts_bonus(tmp_path, enabled):
    db, path = _make_db(tmp_path)
    _set_started(db)
    conn = sqlite3.connect(path)
    _seed_baseline_long(conn, 1, "B", "2025-12-15")
    _seed_baseline_short(conn, 1, "B", "2025-12-15")
    now = datetime(2026, 1, 27, 12, 0, tzinfo=timezone.utc)
    _seed_good_cohort(conn, 1, now)
    conn.commit()
    conn.close()
    db.set_system_state("short_drain_mode", "true")

    summary = gc.run_tick(db, now=now, dry_run=False)
    assert summary["phase"] == "S4_S6"
    granted = {(g["slug"], g["format"]) for g in summary["granted"]}
    assert ("canal2", "longs") in granted
    assert ("canal2", "shorts") not in granted
    state = gc.load_state(db)
    ch = state["channels"]["canal2"]
    assert ch["bonus"]["shorts"] is False
    assert ch["gate"]["short"]["reason"] == "short_drain_mode_activo"
    assert ch["gate"]["short"].get("drain_blocked") is True
    assert ch["gate"]["short"].get("raw_passed") is True
    assert summary["gates"]["canal2"]["short_reason"] == "short_drain_mode_activo"


def test_status_exposes_tick_freshness(tmp_path):
    db, _ = _make_db(tmp_path)
    _set_started(db)
    state = gc.load_state(db)
    state["last_tick"] = "2020-01-01T00:00:00"
    gc.save_state(db, state)
    st = gc.status(db)
    assert st["last_tick"] == "2020-01-01T00:00:00"
    assert st["tick_age_min"] is not None and st["tick_age_min"] > 120
    assert st["tick_stale"] is True


def test_run_tick_resolves_stale_alert(tmp_path, enabled):
    """Un tick normal cierra la alerta previa growth_experiment_tick_stale."""
    db, path = _make_db(tmp_path)
    _set_started(db)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE pipeline_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT, entity_id INTEGER, channel_id INTEGER,
            alert_type TEXT, severity TEXT, title TEXT, message TEXT,
            metadata_json TEXT, acknowledged INTEGER DEFAULT 0,
            resolved INTEGER DEFAULT 0, resolved_at TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.execute(
        "INSERT INTO pipeline_alerts(entity_type, entity_id, alert_type, severity, title) "
        "VALUES ('system', 0, 'growth_experiment_tick_stale', 'warning', 'tick')"
    )
    conn.commit()
    conn.close()

    gc.run_tick(db, now=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))

    conn = sqlite3.connect(path)
    resolved = conn.execute(
        "SELECT resolved FROM pipeline_alerts WHERE alert_type='growth_experiment_tick_stale'"
    ).fetchone()[0]
    conn.close()
    assert resolved == 1


def test_cli_status_uses_api_then_dropin(monkeypatch, tmp_path):
    from scripts import growth_experiment_control as cli

    db, _ = _make_db(tmp_path)
    _set_started(db)
    monkeypatch.delenv("GROWTH_EXPERIMENT_ENABLED", raising=False)
    monkeypatch.setattr(
        cli, "_fetch_api_status", lambda timeout=3.0: {"enabled": True, "phase": "S4_S6"}
    )
    st = cli._status_live(db, gc)
    assert st["enabled"] is True
    assert st["status_source"] == "api"

    monkeypatch.setattr(cli, "_fetch_api_status", lambda timeout=3.0: None)
    dropin = tmp_path / "30-growth-experiment.conf"
    dropin.write_text(
        "[Service]\nEnvironment=GROWTH_EXPERIMENT_ENABLED=true\n", encoding="utf-8"
    )
    _orig_read_dropin = cli._read_dropin_enabled
    monkeypatch.setattr(
        cli, "_read_dropin_enabled",
        lambda path=cli.DROPIN_PATH: _orig_read_dropin(dropin),
    )
    from config import growth_experiment as ge2
    monkeypatch.setattr(ge2, "EXPERIMENT_ENABLED", False)
    st2 = cli._status_live(db, gc)
    assert st2["enabled"] is True
    assert st2["status_source"] == "dropin"
