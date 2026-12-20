"""Proxy upstream SOCKS5 del agente egress (canales nuevos por IP residencial)."""
from __future__ import annotations

import pytest

from egress_agent.config import AgentConfig
from egress_agent import net


def _cfg(**kw) -> AgentConfig:
    base = dict(slug="canal6", upstream_proxy="socks5h://100.76.30.118:1080")
    base.update(kw)
    return AgentConfig(**base)


def test_parse_proxy_valida_esquema_host_puerto():
    assert net.parse_proxy("socks5h://100.76.30.118:1080") == ("100.76.30.118", 1080)
    assert net.parse_proxy("socks5://127.0.0.1:1080") == ("127.0.0.1", 1080)
    for bad in ("", "http://100.76.30.118:1080", "socks5h://100.76.30.118", "socks5h://:1080"):
        with pytest.raises(net.UpstreamProxyError):
            net.parse_proxy(bad)


def test_sin_proxy_no_configura_nada():
    cfg = _cfg(upstream_proxy="")
    assert net.proxy_url(cfg) == ""
    assert net.requests_proxies(cfg) is None
    assert net.effective_playwright_proxy(cfg) == {}
    assert net.ytdlp_proxy_args(cfg) == []


def test_requests_proxies_usa_socks5h():
    assert net.requests_proxies(_cfg()) == {
        "http": "socks5h://100.76.30.118:1080",
        "https": "socks5h://100.76.30.118:1080",
    }


def test_playwright_proxy_deriva_del_upstream_y_respeta_explicito():
    assert net.effective_playwright_proxy(_cfg()) == {
        "server": "socks5://100.76.30.118:1080"
    }
    explicit = {"server": "http://10.0.0.1:8080"}
    assert net.effective_playwright_proxy(_cfg(playwright_proxy=explicit)) == explicit


def test_ytdlp_proxy_args():
    assert net.ytdlp_proxy_args(_cfg()) == ["--proxy", "socks5h://100.76.30.118:1080"]


def test_make_httplib2_configura_socks5_remoto():
    http = net.make_httplib2(_cfg(), timeout=12)
    pi = http.proxy_info
    assert pi is not None
    assert (pi.proxy_host, pi.proxy_port) == ("100.76.30.118", 1080)
    assert pi.proxy_rdns is True


def test_apply_proxy_env_exporta_variables(monkeypatch):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
              "all_proxy", "PROXY_ENABLED", "PROXY_TYPE", "PROXY_HOST", "PROXY_PORT",
              "PROXY_CHANNELS"):
        monkeypatch.delenv(k, raising=False)
    net.apply_proxy_env(_cfg())
    import os
    assert os.environ["HTTPS_PROXY"] == "socks5h://100.76.30.118:1080"
    assert os.environ["PROXY_ENABLED"] == "true"
    assert os.environ["PROXY_TYPE"] == "socks5"
    assert os.environ["PROXY_HOST"] == "100.76.30.118"
    assert os.environ["PROXY_PORT"] == "1080"
    assert "canal6" in os.environ["PROXY_CHANNELS"].split(",")


def test_config_from_json_lee_upstream_proxy(tmp_path):
    import json
    p = tmp_path / "agent_config.json"
    p.write_text(json.dumps({
        "slug": "canal6",
        "upstream_proxy": "socks5h://100.76.30.118:1080",
    }))
    cfg = AgentConfig.from_json(str(p))
    assert cfg.upstream_proxy == "socks5h://100.76.30.118:1080"
