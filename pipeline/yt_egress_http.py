"""Wrapper único de lecturas HTTP a Google/YouTube con egress por canal.

Regla: cualquier lectura de YouTube/Google **relacionada con un canal nuestro**
(RSS del canal, watch page, miniaturas ``i.ytimg.com``, feeds) debe salir por la
IP del canal. Para un canal gestionado se delega al gateway; para un canal legacy
se ejecuta en local (comportamiento actual).

Este módulo es el punto de entrada que deben usar los scrapers y utilidades de
lectura. Las escrituras autenticadas (subida, metadatos, Studio) van por
``pipeline/youtube_uploader.py`` y ``pipeline/youtube_browser.py``, que también
bloquean el camino local para canales gestionados.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import requests

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def current_slug() -> str:
    """Slug del canal en contexto (worker) o ``AUTOTUBE_CHANNEL_SLUG``."""
    try:
        from api.services.egress_guard import current_channel

        slug = current_channel()
        if slug:
            return slug
    except Exception:  # noqa: BLE001
        pass
    return os.getenv("AUTOTUBE_CHANNEL_SLUG", "").strip()


def is_google_youtube_url(url: str) -> bool:
    try:
        from urllib.parse import urlparse

        from api.services.egress_guard import _is_denied

        host = urlparse(url).hostname or ""
        return _is_denied(host)
    except Exception:  # noqa: BLE001
        return False


def fetch_text(slug: Optional[str], url: str, timeout: int = 30,
               headers: Optional[dict] = None, http_get=None) -> str:
    """GET de texto; delega al gateway si el canal es gestionado."""
    from api.services.egress_delegation import egress_client_for

    client = egress_client_for(slug) if slug else None
    if client is not None:
        res = client.fetch(url, timeout=timeout)
        if not res.get("ok"):
            from api.services.egress_client import EgressAgentUnavailableError

            raise EgressAgentUnavailableError(
                f"fetch {slug}: {res.get('error', 'sin detalle')}"
            )
        return (res.get("result") or {}).get("text", "")

    h = {"User-Agent": _USER_AGENT, "Accept-Language": "es-ES,es;q=0.9"}
    if headers:
        h.update(headers)
    getter = http_get or requests.get
    resp = getter(url, timeout=timeout, headers=h)
    status = getattr(resp, "status_code", 200)
    if status != 200:
        raise RuntimeError(f"HTTP {status} al leer {url}")
    # ``requests`` expone ``.text``; otros transportes (tests/librerías) solo
    # traen ``.content``.
    text = getattr(resp, "text", None)
    if text is None:
        content = getattr(resp, "content", b"") or b""
        text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
    return text


def fetch_bytes(slug: Optional[str], url: str, timeout: int = 30) -> Optional[bytes]:
    """GET binario (miniaturas); delega al gateway si el canal es gestionado."""
    from api.services.egress_delegation import egress_client_for

    client = egress_client_for(slug) if slug else None
    if client is not None:
        return client.fetch_bytes(url, timeout=timeout)

    try:
        resp = requests.get(url, timeout=timeout,
                            headers={"User-Agent": _USER_AGENT,
                                     "Cache-Control": "no-cache"})
        if resp.status_code != 200:
            return None
        return resp.content
    except Exception as exc:  # noqa: BLE001
        logger.debug("yt_egress_http: fetch_bytes failed %s: %s", url, exc)
        return None
