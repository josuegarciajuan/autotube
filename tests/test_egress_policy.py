"""Tests de la política default-deny de egress por canal.

Invariantes cubiertos:
- Los canales legacy (canal2-5) son los ÚNICOS que pueden salir por el servidor.
- Un canal nuevo (canal6..) es gestionado aunque la DB/registro digan lo
  contrario → perfil incompleto = bloqueo (fail-closed).
- ``expected_ip`` = IP del servidor nunca se acepta para un canal gestionado.
- Canales de grupos distintos no pueden interrelacionarse.
- Los choke points (uploader/navegador) no abren red local para un canal
  gestionado fuera del modo agente.
"""
from __future__ import annotations

import pytest

from api.services import egress_policy as pol
from api.services import egress_registry as reg
from api.services.egress_client import EgressAgentUnavailableError
from api.services.egress_registry import EgressConfigurationError


@pytest.fixture()
def fake_world(monkeypatch):
    """DB/registro en memoria: canal2-5 legacy, canal6-9 gestionados."""
    rows = {
        "canal2": {"slug": "canal2", "google_account": "tracatrack", "egress_managed": 0},
        "canal3": {"slug": "canal3", "google_account": "tracatrack", "egress_managed": 0},
        "canal6": {"slug": "canal6", "google_account": "cuenta-A",
                   "egress_account": "cuenta-A", "egress_group": "A",
                   "egress_managed": 1},
        "canal7": {"slug": "canal7", "google_account": "cuenta-A",
                   "egress_account": "cuenta-A", "egress_group": "A",
                   "egress_managed": 1},
        "canal8": {"slug": "canal8", "google_account": "cuenta-B",
                   "egress_account": "cuenta-B", "egress_group": "B",
                   "egress_managed": 1},
    }
    agents = {}
    monkeypatch.setattr(pol, "_db_row", lambda slug: rows.get(slug))
    monkeypatch.setattr(pol, "_registry_entry", lambda slug: agents.get(slug) or {})
    monkeypatch.setattr(pol, "_db_channels", lambda: list(rows.values()))
    monkeypatch.setattr(reg, "_db_channel", lambda slug: rows.get(slug))
    monkeypatch.setattr(reg, "_load_agents", lambda: agents)
    return {"rows": rows, "agents": agents}


def test_legacy_channels_are_local(fake_world):
    for slug in ("canal2", "canal3", "canal4", "canal5", "test"):
        assert pol.is_legacy_local(slug) is True
        assert pol.must_use_gateway(slug) is False
        assert pol.requires_gateway(slug) is False


def test_new_channel_is_managed_by_default(fake_world):
    assert pol.must_use_gateway("canal6") is True
    assert pol.requires_gateway("canal6") is True
    # Incluso si la DB dijera que no es gestionado (default-deny).
    fake_world["rows"]["canal6"]["egress_managed"] = 0
    assert reg.is_egress_managed("canal6") is True


def test_account_label_is_not_a_channel(fake_world):
    """``YouTubeUploader("tracatrack")`` (cuenta legacy) no se confunde con canal."""
    assert pol.requires_gateway("tracatrack") is False
    assert pol.known_channel("tracatrack") is False


def test_env_cannot_expand_legacy_allowlist(fake_world, monkeypatch):
    monkeypatch.setenv("AUTOTUBE_EGRESS_LOCAL_CHANNELS", "canal6,canal_malo")
    assert pol.is_legacy_local("canal6") is False
    assert pol.is_legacy_local("canal_malo") is False
    assert pol.must_use_gateway("canal6") is True


def test_unknown_nonlegacy_requires_gateway_even_without_db(fake_world):
    """DB/registro caídos no degradan un canal no legacy a local."""
    fake_world["rows"].clear()
    fake_world["agents"].clear()
    assert pol.requires_gateway("canal6") is True
    assert pol.requires_gateway("slug_nuevo") is True


def test_missing_profile_blocks_managed_channel(fake_world):
    with pytest.raises(EgressConfigurationError):
        reg.get_profile("canal6")


def test_server_ip_is_rejected_as_expected_ip(fake_world):
    fake_world["agents"]["canal6"] = {
        "url": "http://gateway", "token": "t", "expected_ip": "92.113.151.136",
    }
    with pytest.raises(EgressConfigurationError):
        reg.get_profile("canal6")


def test_complete_profile_resolves_group_and_account(fake_world):
    fake_world["agents"]["canal6"] = {
        "url": "http://gateway", "token": "t", "expected_ip": "151.80.142.93",
    }
    profile = reg.get_profile("canal6")
    assert profile is not None
    assert profile.group == "A"
    assert profile.google_account == "cuenta-A"


def test_isolation_between_groups(fake_world):
    with pytest.raises(pol.EgressIsolationError):
        pol.assert_isolated_pair("canal2", "canal6", "cross promotion")
    with pytest.raises(pol.EgressIsolationError):
        pol.assert_isolated_pair("canal6", "canal8", "collab")
    # Mismo grupo: permitido.
    pol.assert_isolated_pair("canal6", "canal7", "cross promotion")
    pol.assert_isolated_pair("canal2", "canal3", "cross promotion")
    # Un tercero externo no tiene grupo: no se bloquea.
    pol.assert_isolated_pair("canal6", "OtroCanalCualquiera", "collab")


def test_choke_point_blocks_managed_channel(fake_world, monkeypatch):
    from api.services import egress_delegation as deleg

    monkeypatch.delenv("AUTOTUBE_AGENT_MODE", raising=False)
    fake_world["agents"]["canal6"] = {
        "url": "http://gateway", "token": "t", "expected_ip": "151.80.142.93",
    }
    with pytest.raises(EgressAgentUnavailableError):
        deleg.assert_local_yt_allowed("canal6", "youtube API service")
    # Legacy sigue permitido.
    deleg.assert_local_yt_allowed("canal2", "youtube API service")


def test_choke_point_allows_agent_mode(fake_world, monkeypatch):
    from api.services import egress_delegation as deleg

    monkeypatch.setenv("AUTOTUBE_AGENT_MODE", "1")
    deleg.assert_local_yt_allowed("canal6", "youtube API service")


def test_uploader_service_blocked_for_managed_channel(fake_world, monkeypatch):
    monkeypatch.delenv("AUTOTUBE_AGENT_MODE", raising=False)
    fake_world["agents"]["canal6"] = {
        "url": "http://gateway", "token": "t", "expected_ip": "151.80.142.93",
    }
    from pipeline.youtube_uploader import YouTubeUploader

    up = YouTubeUploader(account_name="canal6", channel_slug="canal6")
    with pytest.raises(EgressAgentUnavailableError):
        up._get_service()


def test_browser_blocked_for_managed_account(fake_world, monkeypatch):
    monkeypatch.delenv("AUTOTUBE_AGENT_MODE", raising=False)
    fake_world["agents"]["canal6"] = {
        "url": "http://gateway", "token": "t", "expected_ip": "151.80.142.93",
    }
    from pipeline import youtube_browser

    assert pol.managed_account_slug("cuenta-A") == "canal6"
    with pytest.raises(EgressAgentUnavailableError):
        youtube_browser.get_browser("cuenta-A")
    assert youtube_browser.get_browser.__name__ == "get_browser"
