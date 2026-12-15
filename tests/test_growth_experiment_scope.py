"""Tests del alcance declarativo del experimento growth-identidad-clusters.

Sin red ni base de datos: solo comprueba que el andamiaje hace imposible aplicar
el experimento a canales ajenos por accidente.
"""
from __future__ import annotations

import importlib
import json

import pytest

import config.growth_experiment as ge

EXPECTED = {"canal2", "canal3", "canal4", "canal5"}
NEW_CHANNELS = ["canal6", "canal7", "canal8", "canal9", "canal10", "nuevo-canal"]


def _reload_with_env(monkeypatch, value: str | None):
    if value is None:
        monkeypatch.delenv("GROWTH_EXPERIMENT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("GROWTH_EXPERIMENT_ENABLED", value)
    return importlib.reload(ge)


def test_is_participant_accepts_four_slugs_and_normalizes():
    for slug in EXPECTED:
        assert ge.is_participant(slug)
        assert ge.is_participant(f"  {slug.upper()}  ")
    assert not ge.is_participant(None)
    assert not ge.is_participant("")
    assert not ge.is_participant("   ")


@pytest.mark.parametrize("slug", NEW_CHANNELS)
def test_new_channels_are_not_participants(slug):
    assert not ge.is_participant(slug)
    assert not ge.is_participant(slug.upper())


def test_participants_exact_and_deterministic():
    got = ge.participants()
    assert isinstance(got, tuple)
    assert set(got) == EXPECTED
    assert got == tuple(sorted(EXPECTED))
    assert ge.participants() == ge.participants()


def test_experiment_active_defaults_false(monkeypatch):
    mod = _reload_with_env(monkeypatch, None)
    try:
        assert mod.EXPERIMENT_ENABLED is False
        assert mod.experiment_active("canal2") is False
    finally:
        _reload_with_env(monkeypatch, None)


def test_experiment_active_requires_env_and_participant(monkeypatch):
    mod = _reload_with_env(monkeypatch, "true")
    try:
        assert mod.EXPERIMENT_ENABLED is True
        for slug in EXPECTED:
            assert mod.experiment_active(slug) is True
        assert mod.experiment_active("canal6") is False
        assert mod.experiment_active(None) is False
    finally:
        _reload_with_env(monkeypatch, None)


def test_editorial_identity_scope():
    assert ge.editorial_identity("canal6") is None
    assert ge.editorial_identity(None) is None
    for slug in EXPECTED:
        identity = ge.editorial_identity(slug)
        assert isinstance(identity, dict)
        assert {"name", "promise", "pillars", "off_niche", "primary_lever"} <= set(
            identity
        )
        assert identity["pillars"]
        assert identity["off_niche"]


def test_assert_participant_rejects_outsiders():
    assert ge.assert_participant("  Canal2 ") == "canal2"
    with pytest.raises(ValueError):
        ge.assert_participant("canal6")
    with pytest.raises(ValueError):
        ge.assert_participant(None)


def test_snapshot_is_json_serializable_and_complete():
    snap = ge.snapshot()
    encoded = json.dumps(snap, ensure_ascii=False)
    assert len(encoded) > 0
    assert snap["id"] == ge.EXPERIMENT_ID
    assert set(snap["slugs"]) == EXPECTED
    assert "gates" in snap and "governor" in snap
    assert snap["governor"]["mode"] == "earned"
    assert snap["governor"]["base_untouched"] is True
    assert snap["governor"]["revocable"] is True


def test_agreed_design_constants():
    assert ge.BONUS_MAX_PCT == 15
    assert ge.MAX_BONUS_LONGFORM_PER_WEEK == 2
    assert ge.MAX_BONUS_SHORTS_PER_WEEK == 3
    assert sum(ge.EDITORIAL_MIX.values()) == 100
    assert set(ge.EDITORIAL_MIX) == {"proven", "adjacent", "exploratory"}
    assert 45 <= ge.SEMANTIC_COOLDOWN_DAYS <= ge.SEMANTIC_COOLDOWN_MAX_DAYS <= 60
    assert ge.BASE_LONGFORM_PER_DAY == 2
    assert ge.BASE_SHORTS_PER_DAY == 3


def test_gate_values():
    long_gates = dict(ge.LONGFORM_BONUS_GATES)
    short_gates = dict(ge.SHORTS_BONUS_GATES)
    assert long_gates["impressions_median_7d_min_delta_pct"] == 15
    assert long_gates["views_median_7d_min_delta_pct"] == 15
    assert long_gates["watch_hours_per_longform"] == "no_empeora"
    assert long_gates["ctr_pct_max_drop"] == 10
    assert long_gates["retention_pct_max_drop"] == 10
    assert long_gates["impressions_median_7d_min_abs"] > 0
    assert long_gates["views_median_7d_min_delta_abs"] > 0
    assert short_gates["subs_per_1000_views"] == "no_empeora"
    assert short_gates["avg_view_duration"] == "estable_o_creciente"
    assert short_gates["impressions_median_7d_min_abs"] > 0
    assert short_gates["views_median_7d_min_delta_abs"] > 0
    assert dict(ge.BONUS_REVOKE_RULE)["kpi_principal_max_drop_pct"] == 15
    assert dict(ge.BONUS_REVOKE_RULE)["consecutive_windows"] == 2
