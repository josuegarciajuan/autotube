"""Contrato común de conectores del motor de ideas.

Un conector es un productor independiente de información: devuelve datos,
metadatos y errores tipificados. Nunca selecciona qué vídeo publicar, nunca
lanza la generación de guiones y nunca decide el estado global del sistema.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# ── Tipos de fuente ────────────────────────────────────────────────
SOCIAL_DISCOVERY = "SOCIAL_DISCOVERY"
SEARCH_TREND = "SEARCH_TREND"
VIDEO_SIGNAL = "VIDEO_SIGNAL"
KNOWLEDGE_DISCOVERY = "KNOWLEDGE_DISCOVERY"
NEWS_DISCOVERY = "NEWS_DISCOVERY"
DOMAIN_DISCOVERY = "DOMAIN_DISCOVERY"
FACTUAL_EVIDENCE = "FACTUAL_EVIDENCE"


# ── Errores tipificados ────────────────────────────────────────────
class SourceError(Exception):
    """Error tipificado de un conector.

    ``code`` es estable (se guarda en ``source_runs.error_code`` y decide el
    breaker). ``retryable`` indica si tiene sentido reintentar.
    """

    def __init__(self, code: str, message: str = "", *, retryable: bool = False,
                 retry_after: Optional[float] = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.retry_after = retry_after


class SourceTimeout(SourceError):
    def __init__(self, message: str = "timeout"):
        super().__init__("TIMEOUT", message, retryable=True)


class SourceRateLimited(SourceError):
    def __init__(self, message: str = "rate limited", retry_after: Optional[float] = None):
        super().__init__("RATE_LIMITED", message, retryable=True, retry_after=retry_after)


class SourceAuthRequired(SourceError):
    def __init__(self, message: str = "auth required"):
        super().__init__("AUTH_REQUIRED", message, retryable=False)


class SourceBlocked(SourceError):
    def __init__(self, message: str = "access blocked"):
        super().__init__("BLOCKED", message, retryable=False)


class SourceQuotaExhausted(SourceError):
    def __init__(self, message: str = "quota exhausted", retry_after: Optional[float] = None):
        super().__init__("QUOTA_EXHAUSTED", message, retryable=True, retry_after=retry_after)


class SourceMisconfigured(SourceError):
    def __init__(self, message: str = "misconfigured"):
        super().__init__("MISCONFIGURED", message, retryable=False)


class SourceSchemaError(SourceError):
    def __init__(self, message: str = "schema error"):
        super().__init__("SCHEMA_ERROR", message, retryable=False)


class SourceUnexpectedResponse(SourceError):
    def __init__(self, message: str = "unexpected response"):
        super().__init__("UNEXPECTED_RESPONSE", message, retryable=True)


class SourcePolicyBlocked(SourceError):
    def __init__(self, message: str = "policy blocked"):
        super().__init__("POLICY_BLOCKED", message, retryable=False)


class SourceSsrfBlocked(SourceError):
    def __init__(self, message: str = "destination not allowed"):
        super().__init__("SSRF_BLOCKED", message, retryable=False)


class SourceHttpError(SourceError):
    def __init__(self, status: int, message: str = ""):
        retryable = status >= 500
        super().__init__(f"HTTP_{status}", message or f"HTTP {status}", retryable=retryable)


# ── Estado de salud ────────────────────────────────────────────────
HEALTHY = "HEALTHY"
DEGRADED = "DEGRADED"
RATE_LIMITED = "RATE_LIMITED"
BLOCKED = "BLOCKED"
AUTH_REQUIRED = "AUTH_REQUIRED"
DISABLED = "DISABLED"
MISCONFIGURED = "MISCONFIGURED"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
UNVERIFIED = "UNVERIFIED"

# Estados que exigen revisión humana: no se reintenta solo (nunca HALF_OPEN).
MANUAL_STATES = frozenset({BLOCKED, AUTH_REQUIRED, DISABLED, MISCONFIGURED, UNVERIFIED})


# ── Resultados ─────────────────────────────────────────────────────
SUCCESS = "SUCCESS"
SUCCESS_EMPTY = "SUCCESS_EMPTY"
PARTIAL = "PARTIAL"


@dataclass
class DiscoveryBatch:
    """Lote devuelto por un conector."""

    items: list[dict] = field(default_factory=list)
    next_cursor: Optional[str] = None
    has_more: bool = False
    status: str = SUCCESS
    warnings: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.status != PARTIAL and not self.items:
            self.status = SUCCESS_EMPTY


@dataclass
class ProbeResult:
    ok: bool
    status: str = HEALTHY
    message: str = ""
    details: dict = field(default_factory=dict)


@dataclass
class Capabilities:
    source_type: str = SOCIAL_DISCOVERY
    discover: bool = True
    search: bool = False
    enrich: bool = False
    supported_languages: list[str] = field(default_factory=list)
    supported_filters: list[str] = field(default_factory=list)
    engagement_metrics: bool = False
    allowed_access_modes: list[str] = field(default_factory=lambda: ["official_api", "public_feed"])
    requires_credentials: bool = False
    rights_policy: str = "metadata_and_reference_only"

    def to_dict(self) -> dict:
        return {
            "source_type": self.source_type,
            "discover": self.discover,
            "search": self.search,
            "enrich": self.enrich,
            "supported_languages": self.supported_languages,
            "supported_filters": self.supported_filters,
            "engagement_metrics": self.engagement_metrics,
            "allowed_access_modes": self.allowed_access_modes,
            "requires_credentials": self.requires_credentials,
            "rights_policy": self.rights_policy,
        }


@dataclass
class SourceContext:
    """Contexto de ejecución de un trabajo de captación.

    Global por proveedor/target/ventana: no se multiplica por canal. Los temas
    e idiomas son los de la audiencia agregada de los canales activos.
    """

    source_key: str = ""
    target_key: str = ""
    params: dict = field(default_factory=dict)
    languages: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    seeds: list[str] = field(default_factory=list)
    mode: str = "discovery"  # discovery | targeted | verification
    limit: int = 30
    max_requests: int = 4
    timeout_seconds: float = 20.0
    max_response_bytes: int = 3_000_000
    deadline_ts: Optional[float] = None
    correlation_id: str = ""
    config_version: str = "v1"
    extra: dict = field(default_factory=dict)


class SourceConnector:
    """Interfaz base. Los conectores concretos solo implementan lo que soportan."""

    source_key: str = ""
    connector_version: str = "1.0.0"

    def __init__(self, http=None, context: Optional[SourceContext] = None):
        if http is None:
            from pipeline.ideas.transport import SafeHttp
            http = SafeHttp(max_bytes=(context.max_response_bytes if context else None))
        self.http = http

    def capabilities(self) -> Capabilities:  # pragma: no cover - overridden
        return Capabilities()

    def discover(self, ctx: SourceContext, cursor: Optional[str] = None) -> DiscoveryBatch:
        raise SourceMisconfigured(f"{self.source_key}: discover no soportado")

    def search(self, query: str, ctx: SourceContext, cursor: Optional[str] = None) -> DiscoveryBatch:
        raise SourceMisconfigured(f"{self.source_key}: search no soportado")

    def enrich(self, ref: dict, ctx: SourceContext) -> dict:
        raise SourceMisconfigured(f"{self.source_key}: enrich no soportado")

    def probe(self, ctx: SourceContext) -> ProbeResult:
        try:
            batch = self.discover(ctx, cursor=None)
            return ProbeResult(
                ok=True,
                message=f"{len(batch.items)} items ({batch.status})",
                details={"status": batch.status, "items": len(batch.items)},
            )
        except SourceError as exc:
            return ProbeResult(ok=False, status=_health_for_error(exc), message=exc.message,
                               details={"code": exc.code})
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(ok=False, status=DEGRADED, message=str(exc)[:200],
                               details={"code": "UNEXPECTED"})


def _health_for_error(exc: SourceError) -> str:
    return {
        "AUTH_REQUIRED": AUTH_REQUIRED,
        "BLOCKED": BLOCKED,
        "QUOTA_EXHAUSTED": QUOTA_EXHAUSTED,
        "MISCONFIGURED": MISCONFIGURED,
        "POLICY_BLOCKED": DISABLED,
        "RATE_LIMITED": RATE_LIMITED,
        "SCHEMA_ERROR": DEGRADED,
        "SSRF_BLOCKED": MISCONFIGURED,
    }.get(exc.code, DEGRADED)


# ── Registro ───────────────────────────────────────────────────────
_CONNECTORS: dict[str, type] = {}


def register_connector(cls: type) -> type:
    if not getattr(cls, "source_key", ""):
        raise ValueError(f"{cls.__name__} sin source_key")
    _CONNECTORS[cls.source_key] = cls
    return cls


def registered_connectors() -> dict[str, type]:
    _ensure_loaded()
    return dict(_CONNECTORS)


def get_connector(source_key: str, http=None, context: Optional[SourceContext] = None) -> SourceConnector:
    _ensure_loaded()
    if source_key not in _CONNECTORS:
        raise SourceMisconfigured(f"conector desconocido: {source_key}")
    return _CONNECTORS[source_key](http=http, context=context)


_LOADED = False


def _ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from pipeline.ideas import connectors as _c  # noqa: F401  (registra todo)
