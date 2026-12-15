"""Tests del tablero e informe semanal del experimento growth (canal2-5)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone

import pytest

import config.growth_experiment as ge
from api.services import growth_weekly as gw


SCHEMA = """
CREATE TABLE channels (
    id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT
);
CREATE TABLE videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, canal TEXT DEFAULT '',
    yt_video_id TEXT, status TEXT DEFAULT 'published', titulo_final TEXT DEFAULT '',
    published_at TEXT, actual_published_at TEXT, target_public_at TEXT,
    uploaded_at TEXT, created_at TEXT, experiment_cohort TEXT DEFAULT '',
    niche_decision TEXT DEFAULT '', niche_fit_score REAL,
    niche_pilar TEXT DEFAULT ''
);
CREATE TABLE shorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, title TEXT DEFAULT '',
    topic TEXT DEFAULT '', status TEXT DEFAULT 'published', youtube_id TEXT,
    published_at TEXT, publish_at TEXT, actual_published_at TEXT, created_at TEXT,
    experiment_cohort TEXT DEFAULT '', niche_decision TEXT DEFAULT '',
    niche_pilar TEXT DEFAULT ''
);
CREATE TABLE video_reach_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, yt_video_id TEXT,
    date TEXT, impressions INTEGER DEFAULT 0, impressions_ctr REAL DEFAULT 0,
    retention_pct REAL DEFAULT 0, watch_minutes REAL DEFAULT 0,
    subs_gained INTEGER DEFAULT 0, views INTEGER DEFAULT 0,
    traffic_source TEXT DEFAULT '', source TEXT DEFAULT 'reporting_api',
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP, engaged_views INTEGER DEFAULT 0,
    subs_lost INTEGER DEFAULT 0
);
CREATE TABLE channel_stats_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
    subscribers INTEGER, total_views INTEGER, video_count INTEGER,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE consumed_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
    topic_label TEXT, topic_norm TEXT, tokens_json TEXT,
    source TEXT, ref_id INTEGER, created_at TEXT
);
CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE pipeline_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, resolved INTEGER DEFAULT 0
);
"""


def _conn(tmp_path):
    path = tmp_path / "weekly.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO channels(id, slug, name) VALUES (1, 'canal2', 'Sincronías')")
    conn.execute("INSERT INTO channels(id, slug, name) VALUES (2, 'canal3', 'Civilizaciones')")
    conn.execute("INSERT INTO channels(id, slug, name) VALUES (3, 'canal4', 'Expediciones')")
    conn.execute("INSERT INTO channels(id, slug, name) VALUES (4, 'canal5', 'Anomalías')")
    conn.execute("INSERT INTO channels(id, slug, name) VALUES (9, 'canal6', 'Canal Nuevo')")
    conn.commit()
    return conn


END = date(2026, 1, 7)
# Cohorte 7d: publicadas hace 8-14 días respecto a END → 2025-12-24..2025-12-30
PUB = "2025-12-26"


def _seed_channel_data(conn, cid=1, prefix="c2"):
    # Largos cohorte 7d: 3 experiment + 3 legacy (métricas muy distintas).
    for i in range(3):
        yt_e = f"{prefix}EXP_L{i}"
        conn.execute(
            """INSERT INTO videos(channel_id, yt_video_id, published_at, status,
                                  experiment_cohort, niche_decision, niche_fit_score, niche_pilar)
               VALUES (?, ?, ?, 'published', 'experiment', 'on_niche', 0.9, 'coincidencias')""",
            (cid, yt_e, PUB),
        )
        conn.execute(
            """INSERT INTO video_reach_daily(channel_id, yt_video_id, date, impressions,
                   impressions_ctr, retention_pct, watch_minutes, subs_gained, views, subs_lost)
               VALUES (?, ?, ?, 1000, 5.0, 40.0, 60.0, 0, 100, 0)""",
            (cid, yt_e, END.isoformat()),
        )
        yt_l = f"{prefix}LEG_L{i}"
        conn.execute(
            """INSERT INTO videos(channel_id, yt_video_id, published_at, status,
                                  experiment_cohort, niche_decision, niche_fit_score)
               VALUES (?, ?, ?, 'published', 'legacy', 'off_niche', 0.1)""",
            (cid, yt_l, PUB),
        )
        conn.execute(
            """INSERT INTO video_reach_daily(channel_id, yt_video_id, date, impressions,
                   impressions_ctr, retention_pct, watch_minutes, subs_gained, views, subs_lost)
               VALUES (?, ?, ?, 200, 2.0, 20.0, 10.0, 1, 20, 0)""",
            (cid, yt_l, END.isoformat()),
        )
        # Shorts cohorte 7d: 2 experiment + 2 legacy.
        if i < 2:
            ys_e = f"{prefix}EXP_S{i}"
            conn.execute(
                """INSERT INTO shorts(channel_id, youtube_id, title, published_at, status,
                                      experiment_cohort, niche_decision)
                   VALUES (?, ?, ?, ?, 'published', 'experiment', 'on_niche')""",
                (cid, ys_e, f"short exp {i}", PUB),
            )
            conn.execute(
                """INSERT INTO video_reach_daily(channel_id, yt_video_id, date, impressions,
                       impressions_ctr, retention_pct, watch_minutes, subs_gained, views, subs_lost)
                   VALUES (?, ?, ?, 500, 0, 50.0, 0, 5, 1000, 0)""",
                (cid, ys_e, END.isoformat()),
            )
            ys_l = f"{prefix}LEG_S{i}"
            conn.execute(
                """INSERT INTO shorts(channel_id, youtube_id, title, published_at, status,
                                      experiment_cohort, niche_decision)
                   VALUES (?, ?, ?, ?, 'published', 'legacy', 'off_niche')""",
                (cid, ys_l, f"short leg {i}", PUB),
            )
            conn.execute(
                """INSERT INTO video_reach_daily(channel_id, yt_video_id, date, impressions,
                       impressions_ctr, retention_pct, watch_minutes, subs_gained, views, subs_lost)
                   VALUES (?, ?, ?, 100, 0, 10.0, 0, 0, 100, 0)""",
                (cid, ys_l, END.isoformat()),
            )
    # Piezas recientes (ventana 7d) para afinidad temática: exp on_niche + legacy off.
    conn.execute(
        """INSERT INTO videos(channel_id, canal, titulo_final, published_at, status,
                              experiment_cohort, niche_decision)
           VALUES (?, 'canal2', 'Tema reciente exp', '2026-01-02', 'published', 'experiment', 'on_niche')""",
        (cid,),
    )
    conn.execute(
        """INSERT INTO videos(channel_id, canal, titulo_final, published_at, status,
                              experiment_cohort, niche_decision)
           VALUES (?, 'canal2', 'Tema reciente legacy', '2026-01-02', 'published', 'legacy', 'off_niche')""",
        (cid,),
    )
    # Snapshot de suscriptores.
    conn.execute(
        "INSERT INTO channel_stats_history(channel_id, subscribers, fetched_at) VALUES (?, 1234, ?)",
        (cid, "2026-01-05 08:00:00"),
    )
    # Duplicado semántico dentro de 45 días en consumed_topics.
    conn.execute(
        """INSERT INTO consumed_topics(channel_id, topic_label, topic_norm, tokens_json,
               source, ref_id, created_at)
           VALUES (?, 'La expedición perdida del Ártico', 'la expedicion perdida del artico',
                   '["expedicion","perdida","artico"]', 'longform', 1, '2025-12-20 10:00:00')""",
        (cid,),
    )
    conn.execute(
        """INSERT INTO consumed_topics(channel_id, topic_label, topic_norm, tokens_json,
               source, ref_id, created_at)
           VALUES (?, 'La expedición perdida del Ártico', 'la expedicion perdida del artico',
                   '["expedicion","perdida","artico"]', 'longform', 2, '2026-01-02 10:00:00')""",
        (cid,),
    )
    conn.execute(
        """INSERT INTO system_state(key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (
            "growth_experiment_state_v1",
            json.dumps({
                "phase": "S1",
                "channels": {
                    "canal2": {
                        "bonus": {"longs": False, "shorts": False},
                        "gate": {"long": {"passed": False, "reason": "sin_muestra"},
                                 "short": {"passed": False, "reason": "sin_muestra"}},
                        "last_eval": "2026-01-07T10:00:00",
                    }
                },
            }),
        ),
    )
    conn.commit()


def test_outside_channel_not_in_dashboard(tmp_path):
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    _seed_channel_data(conn, cid=9, prefix="c6")
    dash = gw.build_dashboard(conn, end=END)
    assert list(dash["channels"].keys()) == list(ge.participants())
    assert "canal6" not in dash["channels"]
    assert set(dash["summary"]["channels"]) == set(ge.participants())
    # Datos de canal6 no contaminan el conjunto: experiment long n=3, no 6.
    assert dash["summary"]["cohorts"]["experiment"]["long_7d"]["n"] == 3
    conn.close()


def test_cohort_separation_experiment_vs_legacy(tmp_path):
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    dash = gw.build_dashboard(conn, end=END)
    ch = dash["channels"]["canal2"]
    exp = ch["cohorts"]["experiment"]["long_7d"]
    leg = ch["cohorts"]["legacy"]["long_7d"]
    assert exp["available"] and leg["available"]
    assert exp["n"] == 3 and leg["n"] == 3
    assert exp["median_impressions"] == 1000.0
    assert leg["median_impressions"] == 200.0
    assert exp["weighted_ctr_pct"] == 5.0
    assert leg["weighted_ctr_pct"] == 2.0
    assert exp["retention_pct"] == 40.0
    # Shorts separados
    assert ch["cohorts"]["experiment"]["short_7d"]["median_views"] == 1000.0
    assert ch["cohorts"]["legacy"]["short_7d"]["median_views"] == 100.0
    # Afinidad por cohorte
    assert ch["thematic_affinity"]["experiment"]["affinity_pct"] == 100.0
    assert ch["thematic_affinity"]["legacy"]["affinity_pct"] == 0.0
    # Duplicados detectados dentro del cooldown de 45 días
    assert ch["duplicate_topics"]["available"] is True
    assert ch["duplicate_topics"]["duplicates"] >= 1
    # Gates del controlador
    assert ch["gates"]["available"] is True
    assert ch["gates"]["gate"]["long"]["reason"] == "sin_muestra"
    conn.close()


def test_window_closed_72h(tmp_path):
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    # Sin --end: corte = hoy - 3 días
    dash = gw.build_dashboard(conn, today=date(2026, 1, 10))
    assert dash["cutoff"]["cutoff_days"] == 3
    assert dash["cutoff"]["cutoff_date"] == "2026-01-07"
    assert dash["windows"]["recent_7d"] == ["2026-01-01", "2026-01-07"]
    assert dash["windows"]["cohort_7d_published"] == ["2025-12-24", "2025-12-30"]
    # Con --end explícito se respeta
    dash2 = gw.build_dashboard(conn, end="2026-01-05")
    assert dash2["cutoff"]["cutoff_date"] == "2026-01-05"
    conn.close()


def test_no_disponible_when_data_missing(tmp_path):
    conn = _conn(tmp_path)
    dash = gw.build_dashboard(conn, end=END)
    ch = dash["channels"]["canal2"]
    assert ch["subs"]["net_7d"]["available"] is False
    assert ch["subs"]["net_7d"]["status"] == "no disponible"
    assert ch["subs"]["net_7d"]["reason"]
    assert ch["subs"]["subscribers_now"]["available"] is False
    assert ch["cohorts"]["experiment"]["long_7d"]["available"] is False
    assert ch["cohorts"]["experiment"]["long_7d"]["status"] == "no disponible"
    assert ch["thematic_affinity"]["experiment"]["available"] is False
    assert ch["duplicate_topics"]["available"] is False
    assert ch["by_pillar"]["available"] is False
    assert ch["by_pillar"]["status"] == "no disponible"
    assert ch["gates"]["available"] is False
    assert ch["gates"]["reason"]
    # hours label always honest even when unavailable
    assert ch["long_hours_approx"]["windows"]["recent_7d"]["all"]["available"] is False
    assert ch["long_hours_approx"]["label"] == "aprox. Analytics, no YPP"
    conn.close()


def test_weekly_report_write_renders_template_and_no_disponible(tmp_path):
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    out = tmp_path / "reports"
    result = gw.write_weekly_report(conn, end=END, out_dir=out)
    assert result["week"] == "2026-W02"
    md_path = out / "growth-experiment-weekly-2026-W02.md"
    json_path = out / "growth-experiment-weekly-2026-W02.json"
    assert md_path.exists() and json_path.exists()
    text = md_path.read_text(encoding="utf-8")
    assert "Nota semanal" in text
    assert "Instantánea por canal" in text
    assert "Estado de gates por canal" in text
    assert "aprox. Analytics, no YPP" in text
    assert "legacy" in text and "exp" in text or "experiment" in text
    assert "no disponible" in text  # canal3/4/5 sin datos
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["scope"] == "canal2-5"
    conn.close()


def test_ypp_studio_projection_uses_only_studio_source(tmp_path):
    """La proyección YPP solo acepta origen studio; sin Studio → 'sin dato'."""
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    conn.execute(
        """INSERT INTO system_state(key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (
            "studio_stats_canal2",
            json.dumps({
                "hours": 500.0,
                "subscribers": 1234,
                "checked_at": "2026-01-05T10:00:00",
                "source": "studio",
                "available": True,
            }),
        ),
    )
    # canal3: solo hay una fuente 'analytics' en el estado del controlador → NO cuenta.
    conn.execute(
        """INSERT INTO system_state(key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (
            "growth_experiment_state_v1",
            json.dumps({
                "phase": "S1",
                "channels": {},
                "ypp": {
                    "canal3": {
                        "hours": 700.0,
                        "confirmed_at": "2026-01-05T10:00:00",
                        "source": "analytics",
                    }
                },
            }),
        ),
    )
    conn.commit()
    dash = gw.build_dashboard(
        conn, end="2026-01-07", today=date(2026, 1, 7),
        now=datetime(2026, 1, 7, 12, 0, tzinfo=timezone.utc),
    )
    c2 = dash["channels"]["canal2"]["ypp_studio"]
    assert c2["available"] is True
    assert c2["hours"] == 500.0
    assert c2["source"] == "studio"
    assert c2["stale"] is False
    assert c2["progress_pct"] == 12.5

    c3 = dash["channels"]["canal3"]["ypp_studio"]
    assert c3["available"] is False
    assert c3["status"] == "sin dato"

    # El breakdown Analytics sigue etiquetado como aprox. y no se mezcla.
    assert dash["channels"]["canal2"]["long_hours_approx"]["label"] == "aprox. Analytics, no YPP"
    assert dash["summary"]["ypp_studio"]["canal2"]["hours"] == 500.0
    md = gw._render_weekly_markdown(dash)
    assert "Horas YPP Studio" in md
    assert "sin dato" in md
    conn.close()


def test_update_snapshot_doc_only_with_markers(tmp_path):
    conn = _conn(tmp_path)
    _seed_channel_data(conn, cid=1)
    dash = gw.build_dashboard(conn, end=END)
    conn.close()
    doc = tmp_path / "03-seguimiento.md"
    doc.write_text("intro\n<!-- WEEKLY_SNAPSHOT_START -->\nSTALE_CONTENT\n<!-- WEEKLY_SNAPSHOT_END -->\nfin\n")
    assert gw.update_snapshot_doc(dash, doc) is True
    text = doc.read_text(encoding="utf-8")
    assert "STALE_CONTENT" not in text
    assert "| Campo | canal2 |" in text
    assert "Subs actuales" in text
    # Idempotente: segunda pasada no cambia nada.
    assert gw.update_snapshot_doc(dash, doc) is False
    # Sin marcadores no toca el fichero.
    doc2 = tmp_path / "doc2.md"
    doc2.write_text("sin marcadores")
    assert gw.update_snapshot_doc(dash, doc2) is False
    assert doc2.read_text() == "sin marcadores"
