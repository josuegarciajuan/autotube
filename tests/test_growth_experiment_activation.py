"""Activación del experimento growth-identidad-clusters (Fase 1 / I-01/I-02).

Sin red, sin API y **sin tocar la BD de producción**: los tests de config
sustituyen la lectura de ``channels.config_json`` por ``None`` para evaluar la
lista declarada en ``config/{slug}_config.py``; el test de sellado usa una BD
SQLite temporal con solo la tabla ``system_state``.
"""
from __future__ import annotations

import sqlite3

import pytest

import config.config_bridge as bridge
from pipeline.niche_guard import niche_decision

EXPECTED_BLOCKED_TERMS: dict[str, set[str]] = {
    "canal2": {"futbol", "baloncesto", "tenis", "rescate", "rescates", "naufragio"},
    "canal3": {
        "inteligencia artificial",
        "criptomoneda",
        "criptomonedas",
        "futbol",
    },
    "canal4": {"podrias", "gamer", "gameplay"},
    "canal5": {
        "asesinato",
        "asesinatos",
        "crimen",
        "crimenes",
        "fantasma",
        "fantasmas",
        "paranormal",
        "cementerio",
    },
}


@pytest.fixture()
def python_only_configs(monkeypatch):
    """Fuerza a que la config efectiva sea la del módulo Python (sin DB)."""
    monkeypatch.setattr(bridge, "_load_db_config", lambda slug: None)
    monkeypatch.setattr(bridge, "_config_cache", {})
    yield
    bridge._config_cache.clear()


def _cfg(slug: str):
    return bridge.get_channel_config(slug, force_reload=True)


@pytest.mark.parametrize("slug", sorted(EXPECTED_BLOCKED_TERMS))
def test_blocked_topics_configured_per_channel(slug, python_only_configs):
    cfg = _cfg(slug)
    blocked = list(getattr(cfg, "NICHE_BLOCKED_TOPICS", []) or [])
    assert blocked, f"{slug}: NICHE_BLOCKED_TOPICS no puede estar vacío"
    missing = EXPECTED_BLOCKED_TERMS[slug] - set(blocked)
    assert not missing, f"{slug}: faltan términos de bloqueo {sorted(missing)}"


def test_off_niche_titles_are_rejected(python_only_configs):
    from scripts.growth_experiment_start import OFF_NICHE_EXAMPLES

    for slug, titles in OFF_NICHE_EXAMPLES.items():
        cfg = _cfg(slug)
        for title in titles:
            decision, _score = niche_decision(title, cfg)
            assert decision == "off_niche", f"{slug}: '{title}' quedó en {decision}"


def test_on_niche_titles_are_not_blocked(python_only_configs):
    from scripts.growth_experiment_start import ON_NICHE_EXAMPLES

    for slug, titles in ON_NICHE_EXAMPLES.items():
        cfg = _cfg(slug)
        for title in titles:
            decision, _score = niche_decision(title, cfg)
            assert decision != "off_niche", f"{slug}: '{title}' bloqueado ({decision})"


# ---------------------------------------------------------------------------
# Regresiones del matcher de vetos: token exacto, nunca prefijo
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "slug,title,expected_off_niche",
    [
        # El veto por prefijo bloqueaba cualquier título con "video".
        ("canal4", "El video de Phoenix de 2018: cámara, testigos y un análisis", False),
        # "fantasmas" es veto exacto del canal médico.
        (
            "canal5",
            "¿Fantasmas en hospitales? Los registros que la ciencia teme",
            True,
        ),
        # "fantasma" ya no arrastra "fantástico"/"fantasía"; el núcleo médico pasa.
        (
            "canal5",
            "Insomnio familiar fatal: la enfermedad priónica que mata en meses",
            False,
        ),
        ("canal3", "¿Solo 5 trabajos sobrevivirán a la IA en 2030?", True),
        (
            "canal2",
            "Estambul 2005: la final que cambió el destino del Liverpool",
            True,
        ),
    ],
)
def test_veto_matcher_regressions(slug, title, expected_off_niche, python_only_configs):
    cfg = _cfg(slug)
    decision, _score = niche_decision(title, cfg)
    if expected_off_niche:
        assert decision == "off_niche", f"{slug}: '{title}' quedó en {decision}"
    else:
        assert decision != "off_niche", f"{slug}: '{title}' bloqueado ({decision})"


def test_blocked_topic_requires_exact_token_not_prefix():
    """`videojuego` no puede vetar `video` (cfg falsa, sin config/*)."""
    from types import SimpleNamespace

    from pipeline.niche_guard import niche_fit_score

    cfg = SimpleNamespace(
        NICHE_GUARD_ENABLED=True,
        NICHE_ANCHORS=["video"],
        NICHE_ADJACENT_TOPICS=[],
        NICHE_BLOCKED_TOPICS=["videojuego"],
        NICHE_GUARD_MODE="soft",
        TITLE_NICHE_FIT_MIN=0.3,
        NICHE_STRETCH_MIN_SCORE=0.20,
    )
    assert niche_fit_score("video", cfg) >= 0.6

    cfg_exact = SimpleNamespace(**{**vars(cfg), "NICHE_BLOCKED_TOPICS": ["video"]})
    assert niche_fit_score("video", cfg_exact) == 0.0


# ---------------------------------------------------------------------------
# Sellado idempotente (BD temporal, tabla system_state mínima)
# ---------------------------------------------------------------------------
def _tmp_db(tmp_path):
    from database.db_extended import ExtendedDatabase

    path = tmp_path / "growth.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE system_state ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT)"
    )
    conn.commit()
    conn.close()
    return ExtendedDatabase(str(path))


def test_dry_run_writes_nothing(tmp_path):
    from scripts.growth_experiment_start import STARTED_AT_KEY, seal_start

    db = _tmp_db(tmp_path)
    result = seal_start(db, apply=False, now="2026-12-11T10:00:00")
    assert result["sealed"] is False
    assert result["already_sealed"] is False
    assert result["started_at"] == "2026-12-11T10:00:00"
    assert db.get_system_state(STARTED_AT_KEY) is None


def test_seal_is_idempotent_and_audits_once(tmp_path):
    from scripts.growth_experiment_start import (
        INTERVENTION_TEXT,
        INTERVENTIONS_KEY,
        STARTED_AT_KEY,
        seal_start,
    )

    db = _tmp_db(tmp_path)
    first = seal_start(db, apply=True, now="2026-12-11T10:00:00")
    assert first["sealed"] is True
    assert first["intervention_added"] is True
    assert db.get_system_state(STARTED_AT_KEY) == "2026-12-11T10:00:00"

    second = seal_start(db, apply=True, now="2026-12-12T23:59:59")
    assert second["already_sealed"] is True
    assert second["sealed"] is False
    assert second["intervention_added"] is False
    # La fecha original NO se pisa y la intervención no se duplica.
    assert db.get_system_state(STARTED_AT_KEY) == "2026-12-11T10:00:00"
    import json

    interventions = json.loads(db.get_system_state(INTERVENTIONS_KEY))
    assert [e["text"] for e in interventions] == [INTERVENTION_TEXT]
    assert interventions[0]["at"] == "2026-12-11T10:00:00"
