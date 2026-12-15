"""Tests de S2–S3: registro declarativo I-06..I-12 e implementación acotada."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

import config.growth_experiment as ge
import pipeline.niche_semantic as ns
from api.services import growth_controller as gc


SCHEMA = """
CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE channels (
    id INTEGER PRIMARY KEY, name TEXT, slug TEXT UNIQUE,
    config_json TEXT DEFAULT '{}', active INTEGER DEFAULT 1
);
CREATE TABLE channel_delivery_state (
    channel_id INTEGER PRIMARY KEY, state TEXT DEFAULT 'normal',
    override_json TEXT DEFAULT '{}', updated_at TEXT
);
CREATE TABLE videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, canal TEXT DEFAULT '',
    video_path TEXT DEFAULT '', yt_video_id TEXT, titulo_final TEXT DEFAULT '',
    status TEXT DEFAULT 'draft', created_at TEXT,
    actual_published_at TEXT, published_at TEXT, target_public_at TEXT,
    uploaded_at TEXT, niche_decision TEXT DEFAULT '', niche_fit_score REAL,
    niche_stretch INTEGER DEFAULT 0, niche_pilar TEXT DEFAULT '',
    experiment_cohort TEXT DEFAULT '', experiment_cluster_id TEXT DEFAULT ''
);
CREATE TABLE shorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, title TEXT DEFAULT '',
    status TEXT DEFAULT 'published', youtube_id TEXT, topic TEXT DEFAULT '',
    created_at TEXT, experiment_cluster_id TEXT DEFAULT ''
);
CREATE TABLE short_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, short_id INTEGER, views INTEGER DEFAULT 0
);
CREATE TABLE topic_demand_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, query TEXT,
    source TEXT DEFAULT 'autocomplete', demand_score REAL DEFAULT 0,
    status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    experiment_cluster_id TEXT DEFAULT ''
);
CREATE TABLE video_reach_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, yt_video_id TEXT,
    date TEXT, impressions INTEGER DEFAULT 0, impressions_ctr REAL DEFAULT 0,
    retention_pct REAL DEFAULT 0, views INTEGER DEFAULT 0, subs_gained INTEGER DEFAULT 0
);
CREATE TABLE niche_semantic_cache (
    channel_slug TEXT, text_hash TEXT, normalized_text TEXT,
    decision TEXT, fit REAL, pilar TEXT, reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_slug, text_hash)
);
"""


def _db(tmp_path):
    from database.db_extended import ExtendedDatabase

    path = tmp_path / "s2s3.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO channels(id, name, slug, config_json, active) "
        "VALUES (1, 'canal2', 'canal2', '{}', 1)"
    )
    conn.execute(
        "INSERT INTO channel_delivery_state(channel_id, state, override_json) "
        "VALUES (1, 'normal', '{\"public_videos_per_day\":2,\"native_shorts_per_day\":3}')"
    )
    conn.commit()
    conn.close()
    return ExtendedDatabase(str(path)), path


def _on_niche(slug, text, ident):
    return {"decision": "on_niche", "fit": 0.9, "pilar": "coincidencias", "reason": "ok"}


def test_registry_declares_i06_to_i12_and_exposes_in_status(tmp_path):
    entries = ge.s2_s3_interventions()
    ids = [e["id"] for e in entries]
    assert ids == ["I-06", "I-07", "I-08", "I-09", "I-10", "I-11", "I-12"]
    for e in entries:
        assert e["implementation"] in {"auto", "manual", "activa"}
        assert e["channel"]
        assert e["metric"]
        assert "enabled" in e
        if e["implementation"] == "manual":
            assert e.get("procedure")
    by_id = {e["id"]: e for e in entries}
    assert by_id["I-06"]["implementation"] == "auto"
    assert by_id["I-09"]["implementation"] == "activa"
    assert by_id["I-10"]["implementation"] == "activa"
    assert by_id["I-12"]["implementation"] == "auto"
    for manual_id in ("I-07", "I-08", "I-11"):
        assert by_id[manual_id]["implementation"] == "manual"
    assert "s2_s3_interventions" in ge.snapshot()

    db, _ = _db(tmp_path)
    st = gc.status(db)
    assert [e["id"] for e in st["interventions_s2_s3"]] == ids


def test_intervention_kill_switch(monkeypatch):
    assert ge.intervention_enabled("I-06") is True
    monkeypatch.setenv("GROWTH_INTERVENTION_I06_ENABLED", "false")
    assert ge.intervention_enabled("I-06") is False
    entries = {e["id"]: e for e in ge.s2_s3_interventions()}
    assert entries["I-06"]["enabled"] is False
    assert entries["I-12"]["enabled"] is True


def test_phase_s2_s3_sets_phase_summary_interventions(tmp_path, monkeypatch):
    db, _ = _db(tmp_path)
    monkeypatch.setattr(ge, "EXPERIMENT_ENABLED", True)
    db.set_system_state("growth_experiment_started_at", "2026-01-01T10:00:00")
    state = gc.load_state(db)
    state["phase_override"] = "S2_S3"
    state["channels"]["canal2"]["override_baseline"] = {
        "public_videos_per_day": 2, "native_shorts_per_day": 3,
    }
    gc.save_state(db, state)
    from datetime import datetime, timezone
    summary = gc.run_tick(db, now=datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc))
    assert summary["phase"] == "S2_S3"
    saved = gc.load_state(db)
    ps = saved["phase_summary"]["S2_S3"]
    assert [e["id"] for e in ps["interventions"]] == [
        "I-06", "I-07", "I-08", "I-09", "I-10", "I-11", "I-12"
    ]


def test_i06_seed_idempotent_cluster_and_reaches_orchestrator(tmp_path, monkeypatch):
    monkeypatch.setattr(ns, "_call_classifier", _on_niche)
    db, path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO shorts(id, channel_id, title, status, youtube_id) "
        "VALUES (50, 1, 'Sincronicidad: Jung y las coincidencias', 'published', 'ytS50')"
    )
    conn.execute("INSERT INTO short_stats(short_id, views) VALUES (50, 800)")
    conn.commit()
    conn.close()

    first = gc._seed_topics_from_shorts(db, 1, 10, slug="canal2")
    second = gc._seed_topics_from_shorts(db, 1, 10, slug="canal2")
    assert first == 1
    assert second == 0  # idempotente
    with db._connect() as c:
        row = c.execute(
            "SELECT query, source, experiment_cluster_id FROM topic_demand_candidates"
        ).fetchone()
    assert row["source"] == "shorts_winner"
    assert row["experiment_cluster_id"] == "canal2:short:50"

    # El orquestador lee los candidatos persistidos y los ofrece como content_items.
    import orchestrator
    from pipeline import topic_seeding

    monkeypatch.setattr(topic_seeding, "seed_channel", lambda *a, **k: [])
    orch = object.__new__(orchestrator.PipelineOrchestrator)
    orch.db = db
    orch.canal = "canal2"
    orch.config = SimpleNamespace(CANAL_NAME="canal2")
    orch._demand_candidates = []
    merged = orchestrator.PipelineOrchestrator._seed_topics_from_demand(orch)
    assert len(merged) == 1
    assert merged[0]["source"] == "shorts_winner"
    assert merged[0]["experiment_cluster_id"] == "canal2:short:50"
    items = orchestrator.PipelineOrchestrator._shorts_winner_items(orch, limit=3)
    assert len(items) == 1
    assert items[0]["source"] == "topic_demand"
    assert items[0]["experiment_cluster_id"] == "canal2:short:50"


def test_i12_worker_persists_cluster_id(tmp_path, monkeypatch):
    from api.services.full_pipeline_worker import _persist_niche_metadata

    db, path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO videos(id, channel_id, canal, status) VALUES (77, 1, 'canal2', 'generating')"
    )
    conn.commit()
    conn.close()
    orch = SimpleNamespace(
        canal="canal2", _niche_decision="on_niche", _niche_fit=0.9,
        _niche_stretch=False, _niche_pilar="coincidencias",
        _script_deferred=False, _experiment_cluster_id="canal2:short:50",
    )
    _persist_niche_metadata(db, 77, orch)
    with db._connect() as c:
        row = c.execute(
            "SELECT experiment_cluster_id, experiment_cohort, niche_decision "
            "FROM videos WHERE id=77"
        ).fetchone()
    assert row["experiment_cluster_id"] == "canal2:short:50"
    assert row["experiment_cohort"] == "experiment"
    assert row["niche_decision"] == "on_niche"


def test_i09_canal4_duration_config_aligned_10_18():
    import config.canal4_config as c4
    from config.duration_policy import resolve_duration_range

    policy = resolve_duration_range(c4)
    assert policy.mean_min == 14.0
    assert policy.discrepancy_min == 4.0
    assert policy.min_min == 10.0
    assert policy.max_min == 18.0
    assert policy.issues == ()
    assert c4.PROD_VIDEO_DURATION_MIN == 10
    assert c4.PROD_VIDEO_DURATION_MAX == 18
