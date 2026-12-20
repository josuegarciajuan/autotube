"""Soporte de proxy upstream (SOCKS5) para todo el tráfico del agente egress.

Configuración (``agent_config.json`` o env)::

    "upstream_proxy": "socks5h://100.76.30.118:1080"

Con ``upstream_proxy`` definido, TODO el tráfico hacia YouTube/Google del
agente sale por ese proxy (por ejemplo el proxy residencial del hotel en la
IP de tailnet del servidor principal). Si el proxy cae, las operaciones fallan
(fail-closed: el agente nunca cae a la IP del datacenter del nodo).

El formato recomendado es ``socks5h://host:port`` (DNS resuelto en el proxy).
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

if TYPE_CHECKING:  # pragma: no cover
    from egress_agent.config import AgentConfig

logger = logging.getLogger("egress_agent.net")

_VALID_SCHEMES = ("socks5", "socks5h")


class UpstreamProxyError(RuntimeError):
    """El proxy upstream está mal configurado o no se puede usar."""


def parse_proxy(url: str) -> tuple[str, int]:
    """Valida ``socks5[h]://host:port`` y devuelve ``(host, port)``."""
    raw = (url or "").strip()
    if not raw:
        raise UpstreamProxyError("upstream_proxy vacío")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _VALID_SCHEMES:
        raise UpstreamProxyError(
            f"upstream_proxy debe ser socks5:// o socks5h:// (recibido: {raw!r})"
        )
    host = parsed.hostname or ""
    try:
        port = int(parsed.port or 0)
    except ValueError as exc:
        raise UpstreamProxyError(f"puerto de upstream_proxy inválido: {raw!r}") from exc
    if not host or not (0 < port < 65536):
        raise UpstreamProxyError(f"upstream_proxy inválido (falta host/puerto): {raw!r}")
    return host, port


def proxy_url(cfg: "AgentConfig") -> str:
    url = (getattr(cfg, "upstream_proxy", "") or "").strip()
    if url:
        parse_proxy(url)  # valida pronto
    return url


def requests_proxies(cfg: "AgentConfig") -> Optional[dict]:
    """Proxies para ``requests`` (SOCKS5 con DNS remoto vía PySocks)."""
    url = proxy_url(cfg)
    if not url:
        return None
    return {"http": url, "https": url}


def make_httplib2(cfg: "AgentConfig", timeout: Optional[float] = None):
    """Crea un ``httplib2.Http`` con el proxy upstream si está configurado."""
    import httplib2

    http = httplib2.Http(timeout=timeout)
    url = proxy_url(cfg)
    if url:
        host, port = parse_proxy(url)
        http.proxy_info = httplib2.ProxyInfo(
            proxy_type=httplib2.socks.PROXY_TYPE_SOCKS5,
            proxy_host=host,
            proxy_port=port,
            proxy_rdns=True,
        )
    return http


def effective_playwright_proxy(cfg: "AgentConfig") -> dict:
    """Proxy para Playwright: ``playwright_proxy`` explícito o el upstream."""
    explicit = getattr(cfg, "playwright_proxy", None) or {}
    if explicit:
        return explicit
    url = proxy_url(cfg)
    if not url:
        return {}
    # Chromium usa socks5:// (SOCKS5 resuelve el DNS en el proxy).
    return {"server": url.replace("socks5h://", "socks5://", 1)}


def ytdlp_proxy_args(cfg: "AgentConfig") -> list[str]:
    """Argumentos ``--proxy`` para invocaciones directas de yt-dlp."""
    url = proxy_url(cfg)
    return ["--proxy", url] if url else []


def apply_proxy_env(cfg: "AgentConfig") -> None:
    """Exporta el proxy a variables de entorno estándar para librerías hijas.

    Cubre ``requests`` (trust_env), ``yt-dlp`` (urllib getproxies) y las
    constantes ``PROXY_*`` que lee ``pipeline.youtube_uploader`` para httplib2.
    Se llama al arrancar el agente (antes de importar el servidor).
    """
    url = proxy_url(cfg)
    if not url:
        return
    host, port = parse_proxy(url)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        os.environ[key] = url
    # Compatibilidad con el pipeline de autotube (httplib2 / uploader).
    os.environ["PROXY_ENABLED"] = "true"
    os.environ["PROXY_TYPE"] = "socks5"
    os.environ["PROXY_HOST"] = host
    os.environ["PROXY_PORT"] = str(port)
    existing = [c.strip() for c in os.environ.get("PROXY_CHANNELS", "").split(",") if c.strip()]
    slug = getattr(cfg, "slug", "") or ""
    if slug and slug not in existing:
        existing.append(slug)
    if existing:
        os.environ["PROXY_CHANNELS"] = ",".join(existing)
    logger.info("upstream_proxy activo: %s (canales=%s)", url, os.environ.get("PROXY_CHANNELS", ""))
