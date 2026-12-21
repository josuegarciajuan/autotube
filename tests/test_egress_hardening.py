"""Tests del endurecimiento del egress aislado (dic 2026).

Cubren:
- default-deny duro aunque falten DB/registro;
- allowlist legacy inmutable;
- guard DNS fail-closed ante excepción;
- identidad de cuenta en el agente;
- WebRTC tri-estado (unknown no es seguro);
- flota yt-dlp genérica rechazada para canales gestionados;
- guardia de scripts legacy.
"""
from __future__ import annotations

import pytest


def test_policy_requires_gateway_when_backends_fail(monkeypatch):
    from api.services import egress_policy as pol

    monkeypatch.setattr(pol, "_db_channels",
                        lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    monkeypatch.setattr(pol, "_safe_agents",
                        lambda: (_ for _ in ()).throw(RuntimeError("reg down")))
    assert pol.requires_gateway("canal6") is True
    assert pol.requires_gateway("canal_nuevo") is True
    # Legacy sigue permitido (no necesita backend).
    assert pol.requires_gateway("canal2") is False


def test_guard_fails_closed_if_policy_raises(monkeypatch):
    from api.services import egress_guard as guard
    import api.services.egress_client as ec

    monkeypatch.setattr(
        ec, "is_egress_managed",
        lambda slug: (_ for _ in ()).throw(RuntimeError("policy error")),
    )
    assert guard._is_managed("canal6") is True


def test_webrtc_unknown_is_not_safe(monkeypatch):
    from egress_agent import browser as bmod

    class Page:
        def evaluate(self, _js):
            raise RuntimeError("evaluate falló")

    assert bmod._webrtc_status(Page()) == "unknown"
    assert bmod._detect_webrtc_disabled(Page()) is False


def test_webrtc_leaking_detected():
    from egress_agent import browser as bmod

    class Page:
        def evaluate(self, _js):
            return ["192.168.1.10"]

    assert bmod._webrtc_status(Page()) == "leaking"
    assert bmod._detect_webrtc_disabled(Page()) is False


def test_agent_browser_action_rejects_other_account():
    from fastapi.testclient import TestClient
    from egress_agent.config import AgentConfig
    from egress_agent.server import create_app

    cfg = AgentConfig(
        slug="canal6", google_account="cuenta-A", auth_token="tok",
        expected_ip="1.2.3.4", upstream_proxy="socks5h://127.0.0.1:1080",
        egress_verify=False,
    )
    app = create_app(cfg)
    client = TestClient(app)
    r = client.post(
        "/browser/action",
        headers={"X-Agent-Token": "tok"},
        json={"action": "studio_scan", "account": "cuenta-B", "params": {}},
    )
    assert r.status_code == 403
    assert "no pertenece" in r.text


def test_agent_studio_stats_is_known_action(monkeypatch):
    from egress_agent import browser as bmod
    from egress_agent.config import AgentConfig

    monkeypatch.setattr(bmod, "_get_browser", lambda cfg, account="": (object(), lambda: None))
    res = bmod.run_browser_action(
        AgentConfig(slug="canal6", google_account="cuenta-A"), "studio_stats", {}
    )
    assert res["ok"] is False
    assert "yt_channel_id" in res["error"]


def test_ytdlp_dist_refuses_managed_channel(monkeypatch):
    from pipeline_dist import ytdlp_audio_dist as aud
    from pipeline_dist import ytdlp_clip_dist as clip

    monkeypatch.setenv("AUTOTUBE_DIST_YTDLP", "1")
    import api.services.egress_client as ec
    monkeypatch.setattr(ec, "is_egress_managed", lambda slug: True)
    assert aud.download_audio_dist(
        "https://youtu.be/x", "x", "/tmp/out.mp3", channel_slug="canal6",
    ) is None
    assert clip.download_clip_dist(
        "https://youtu.be/x", "*1-2", "/tmp/out.mp4", video_id="x",
        channel_slug="canal6",
    ) is None


def test_legacy_script_guard_blocks_managed(monkeypatch):
    from scripts.egress_script_guard import guard_local_script
    from api.services import egress_policy as pol

    monkeypatch.setattr(pol, "is_legacy_local", lambda s: s in {"canal2"})
    guard_local_script("canal2", "test.py")
    with pytest.raises(SystemExit):
        guard_local_script("canal6", "test.py")


def test_install_sh_passes_proxy_env_to_container():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    text = (root / "deploy" / "egress-node" / "install.sh").read_text()
    run_block = text.split("ExecStart=/usr/bin/docker run", 1)[1].split("$IMAGE", 1)[0]
    assert "$PROXY_ENV" in run_block
    assert "--proxy-url" in text
    assert "socks5" in text


def test_navegador_sh_requires_proxy_and_disables_quic():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    text = (root / "deploy" / "egress-node" / "navegador.sh").read_text()
    assert "EGRESS_PROXY_SERVER no definido" in text
    assert "--disable-quic" in text
    assert "--proxy-server" in text
