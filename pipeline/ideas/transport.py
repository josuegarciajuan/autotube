"""Cliente HTTP central y seguro para el motor de ideas.

Compartido por todos los conectores nuevos (los scrapers antiguos no se tocan).
Responsabilidades:

- Timeouts (conexión/lectura/total) y límite de bytes comprimidos y expandidos.
- Verificación TLS.
- User-Agent honesto y codificación segura de parámetros.
- Redirecciones limitadas con revalidación de destino.
- Protección SSRF: solo http/https, sin credenciales en URL, y bloqueo de
  loopback / IP privadas / link-local / metadata cloud / multicast / reservadas.
  La comprobación se repite en cada redirección. ``allow_private=True`` solo
  existe para tests aislados, nunca en producción.
- Cache HTTP condicional ETag / Last-Modified.
- Reintentos con backoff exponencial y jitter (dentro del deadline del contexto).
- Redacción sistemática de secretos en mensajes y logs.
- Parseo seguro de JSON y XML (sin DTD ni entidades externas, con límites).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import random
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Optional

from pipeline.ideas import contract

logger = logging.getLogger(__name__)

USER_AGENT = os.getenv(
    "IDEAS_USER_AGENT",
    "AutotubeIdeasBot/1.0 (content idea discovery; +https://josue.ink/autotube)",
)
DEFAULT_TIMEOUT = float(os.getenv("IDEAS_HTTP_TIMEOUT_SEC", "20"))
DEFAULT_MAX_BYTES = int(os.getenv("IDEAS_HTTP_MAX_BYTES", "3000000"))
DEFAULT_RETRIES = int(os.getenv("IDEAS_HTTP_RETRIES", "2"))
MAX_REDIRECTS = 3

_SECRET_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|apikey|token|secret|password|passwd|bearer|authorization)"
               r"(\s*[:=]\s*|\s+)(?:bearer\s+|token\s+)?[^\s\"'&,;]+"),
    re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"),
]


def redact(text: str) -> str:
    """Elimina secretos y credenciales de un texto destinado a logs o DB."""
    if not text:
        return ""
    out = str(text)
    out = _SECRET_PATTERNS[0].sub(lambda m: m.group(1) + m.group(2) + "***", out)
    out = _SECRET_PATTERNS[1].sub(lambda m: m.group(1) + "***@", out)
    return out


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 6 and ip.ipv4_mapped is not None and _is_forbidden_ip(str(ip.ipv4_mapped)))
    )


def validate_url(url: str, *, allowed_hosts: Optional[set[str]] = None,
                 allow_private: bool = False) -> urllib.parse.ParseResult:
    """Valida esquema, host, credenciales y destino de red (SSRF)."""
    if not url or len(url) > 2048:
        raise contract.SourceSsrfBlocked("url vacía o demasiado larga")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise contract.SourceSsrfBlocked(f"esquema no permitido: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise contract.SourceSsrfBlocked("credenciales incrustadas en URL")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise contract.SourceSsrfBlocked("URL sin host")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise contract.SourceSsrfBlocked(f"host no aprobado: {host}")
    if allow_private:
        return parsed
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".internal"):
        raise contract.SourceSsrfBlocked(f"host interno bloqueado: {host}")
    # Si es literal IP
    try:
        ipaddress.ip_address(host)
        if _is_forbidden_ip(host):
            raise contract.SourceSsrfBlocked(f"IP no permitida: {host}")
        return parsed
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise contract.SourceTimeout(f"DNS falló para {host}: {exc}")
    for info in infos:
        addr = info[4][0]
        if _is_forbidden_ip(addr):
            raise contract.SourceSsrfBlocked(f"{host} resuelve a IP no permitida ({addr})")
    return parsed


def strip_tracking(url: str) -> str:
    """Devuelve la URL canónica sin parámetros de tracking evidentes."""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    tracking = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
        "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "ref_url", "igshid",
        "s", "si", "feature", "pp",
    }
    kept = [(k, v) for k, v in query if k.lower() not in tracking]
    path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (parsed.scheme, host + (f":{parsed.port}" if parsed.port else ""), path,
         urllib.parse.urlencode(kept), "")
    )


@dataclass
class HttpResponse:
    status: int
    url: str
    text: str = ""
    headers: dict = field(default_factory=dict)
    from_cache: bool = False
    elapsed_ms: float = 0.0
    bytes_read: int = 0

    def json(self):
        return parse_json_safe(self.text)


def parse_json_safe(text: str):
    """JSON con límite y sin NaN/Infinity."""
    if not text or len(text) > 50_000_000:
        raise contract.SourceSchemaError("respuesta JSON vacía o demasiado grande")
    try:
        return json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    except (ValueError, TypeError) as exc:
        raise contract.SourceSchemaError(f"JSON inválido: {exc}")


def parse_xml_safe(text: str, max_depth: int = 64) -> ET.Element:
    """XML seguro: rechaza DOCTYPE/ENTITY (XXE, billion laughs) y limita profundidad."""
    if not text:
        raise contract.SourceSchemaError("XML vacío")
    head = text[:4096].lower()
    if "<!doctype" in head or "<!entity" in head:
        raise contract.SourceSchemaError("XML con DTD/ENTITY no permitido")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise contract.SourceSchemaError(f"XML inválido: {exc}")
    stack = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise contract.SourceSchemaError("XML demasiado profundo")
        for child in list(node):
            stack.append((child, depth + 1))
    return root


class SafeHttp:
    """Cliente HTTP compartido. ``get`` devuelve ``HttpResponse`` o lanza SourceError."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_bytes: Optional[int] = None,
        retries: int = DEFAULT_RETRIES,
        allowed_hosts: Optional[set[str]] = None,
        allow_private: bool = False,
        cache_get: Optional[Callable[[str], Optional[dict]]] = None,
        cache_set: Optional[Callable[[str, dict], None]] = None,
        session=None,
    ):
        self.timeout = timeout
        self.max_bytes = int(max_bytes or DEFAULT_MAX_BYTES)
        self.retries = max(0, int(retries))
        self.allowed_hosts = allowed_hosts
        self.allow_private = allow_private
        self.cache_get = cache_get
        self.cache_set = cache_set
        self.session = session
        self.stats = {"requests": 0, "bytes": 0, "http_codes": []}

    # ── session ──
    def _session(self):
        if self.session is None:
            import requests
            self.session = requests.Session()
        return self.session

    def _do_request(self, url: str, headers: dict, timeout: float):
        sess = self._session()
        remaining = self.max_bytes
        with sess.get(url, headers=headers, timeout=float(timeout),
                      stream=True, allow_redirects=False) as resp:
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                total += len(chunk)
                if total > remaining:
                    raise contract.SourceSchemaError("respuesta supera el límite de bytes")
                chunks.append(chunk)
            return resp, b"".join(chunks)

    def get(self, url: str, *, headers: Optional[dict] = None,
            timeout: Optional[float] = None, deadline_ts: Optional[float] = None,
            cache_enabled: bool = True) -> HttpResponse:
        timeout = float(timeout or self.timeout)
        base_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*",
                        "Accept-Language": "es,en;q=0.8"}
        if headers:
            base_headers.update(headers)
        cache_key = url
        # Nota: NO se envían cabeceras condicionales (If-None-Match / If-Modified-Since)
        # porque no se guarda el cuerpo de la respuesta: un 304 dejaría el conector sin
        # datos (incidente wikimedia 304 "sin caché de cuerpo", 2026-12-28). El cache
        # ETag se sigue almacenando pero solo se usa como metadato informativo.
        cached_meta = None
        if cache_enabled and self.cache_get is not None:
            try:
                cached_meta = self.cache_get(cache_key)
            except Exception:  # noqa: BLE001
                cached_meta = None

        last_err: Optional[contract.SourceError] = None
        attempts = self.retries + 1
        for attempt in range(attempts):
            if deadline_ts is not None and time.time() > deadline_ts:
                raise contract.SourceTimeout("deadline alcanzado")
            try:
                resp, body = self._request_follow(url, base_headers, timeout)
                self.stats["requests"] += 1
                self.stats["bytes"] += len(body)
                self.stats["http_codes"].append(resp.status_code)
                status = resp.status_code
                if status == 304:
                    return HttpResponse(status=304, url=url, text="", headers=dict(resp.headers),
                                        from_cache=True)
                if status == 200:
                    text = body.decode(self._charset(resp), errors="replace")
                    if self.cache_set is not None and cache_enabled:
                        try:
                            self.cache_set(cache_key, {
                                "etag": resp.headers.get("ETag"),
                                "last_modified": resp.headers.get("Last-Modified"),
                            })
                        except Exception:  # noqa: BLE001
                            pass
                    return HttpResponse(status=200, url=url, text=text,
                                        headers={k: v for k, v in resp.headers.items()},
                                        bytes_read=len(body))
                if status == 429:
                    ra = _retry_after(resp.headers)
                    if ra is None:
                        ra = 6.0  # p.ej. GDELT: "one request every 5 seconds" sin header
                    raise contract.SourceRateLimited("HTTP 429", retry_after=ra)
                if status == 401:
                    raise contract.SourceAuthRequired("HTTP 401")
                if status == 403:
                    raise contract.SourceBlocked("HTTP 403")
                if status == 404:
                    raise contract.SourceMisconfigured("HTTP 404 (ruta no encontrada)")
                if status == 400 or status == 422:
                    raise contract.SourceMisconfigured(f"HTTP {status} (parámetros inválidos)")
                if status >= 500:
                    raise contract.SourceError("HTTP_5XX", f"HTTP {status}", retryable=True)
                if 300 <= status < 400:
                    raise contract.SourceUnexpectedResponse(f"redirección no seguida ({status})")
                raise contract.SourceHttpError(status)
            except contract.SourceError as exc:
                last_err = exc
                if not exc.retryable or attempt == attempts - 1:
                    raise
                sleep_s = (exc.retry_after if exc.retry_after is not None
                           else min(8.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.3))
                if deadline_ts is not None and time.time() + sleep_s > deadline_ts:
                    raise
                time.sleep(sleep_s)
            except Exception as exc:  # requests errors
                name = type(exc).__name__
                if "Timeout" in name or "ConnectionError" in name:
                    last_err = contract.SourceTimeout(f"{name}: {redact(str(exc))[:160]}")
                    last_err.retryable = True
                else:
                    raise contract.SourceUnexpectedResponse(f"{name}: {redact(str(exc))[:160]}")
                if attempt == attempts - 1:
                    raise last_err
                sleep_s = min(8.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.3)
                if deadline_ts is not None and time.time() + sleep_s > deadline_ts:
                    raise last_err
                time.sleep(sleep_s)
        raise last_err or contract.SourceUnexpectedResponse("sin respuesta")

    def _request_follow(self, url: str, headers: dict, timeout: float):
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            validate_url(current, allowed_hosts=self.allowed_hosts, allow_private=self.allow_private)
            resp, body = self._do_request(current, headers, timeout)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    return resp, body
                current = urllib.parse.urljoin(current, loc)
                if hop == MAX_REDIRECTS:
                    raise contract.SourceUnexpectedResponse("demasiadas redirecciones")
                continue
            return resp, body
        raise contract.SourceUnexpectedResponse("redirección sin destino")

    @staticmethod
    def _charset(resp) -> str:
        ctype = resp.headers.get("Content-Type", "") or ""
        m = re.search(r"charset=([A-Za-z0-9_\-]+)", ctype)
        return m.group(1) if m else "utf-8"

    def looks_like_html(self, resp: HttpResponse) -> bool:
        ctype = (resp.headers.get("Content-Type") or resp.headers.get("content-type") or "").lower()
        if "text/html" in ctype:
            return True
        head = (resp.text or "")[:512].lstrip().lower()
        return head.startswith("<!doctype html") or head.startswith("<html")

    def get_json(self, url: str, **kw) -> tuple[dict | list, HttpResponse]:
        resp = self.get(url, **kw)
        if resp.status == 304:
            raise contract.SourceSchemaError("304 sin caché de cuerpo")
        if self.looks_like_html(resp):
            raise contract.SourceUnexpectedResponse("HTML inesperado (posible challenge/error)")
        return resp.json(), resp


def _retry_after(headers) -> Optional[float]:
    val = None
    try:
        val = headers.get("Retry-After")
    except Exception:  # noqa: BLE001
        return None
    if not val:
        return None
    try:
        return max(0.0, float(str(val).strip()))
    except ValueError:
        return None
