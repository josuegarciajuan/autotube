"""Normalización determinista de ítems capturados.

- Limpia Unicode, entidades HTML y espacios sin dañar el significado.
- Conserva métricas originales con unidades y la hora de observación.
- Ausencia de métrica != cero: ``None`` se mantiene, ``metrics_available`` lista
  lo que sí se observó.
- Fechas siempre en UTC ISO8601; si no hay fecha, ``None`` (nunca se inventa).
- Huella determinista del contenido normalizado.
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

from pipeline.ideas.transport import strip_tracking

SCHEMA_VERSION = 1

_WS_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")

METRIC_KEYS = (
    "votes", "score", "views", "comments", "answers", "likes", "reposts",
    "replies", "trend_volume_estimate", "provider_rank",
)

# Señales tipadas: nunca se comparan en bruto entre proveedores distintos.
CONTRIBUTION_DISCOVERY = "DISCOVERY"
CONTRIBUTION_CORROBORATION = "CORROBORATION"
CONTRIBUTION_TREND_SIGNAL = "TREND_SIGNAL"
CONTRIBUTION_COMPETITOR_SIGNAL = "COMPETITOR_SIGNAL"
CONTRIBUTION_REFERENCE = "REFERENCE"


def strip_url_key(url: str) -> str:
    return strip_tracking(url or "")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_utc_iso(value: Any) -> Optional[str]:
    """Convierte epoch (s/ms), ISO o RFC822 a UTC ISO8601. ``None`` si no se sabe."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milisegundos
            ts /= 1000.0
        if ts <= 0:
            return None
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return None
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def clean_text(text: Any, max_len: int = 2000) -> str:
    """Texto plano saneado y acotado (sin HTML activo ni entidades)."""
    if text is None:
        return ""
    s = str(text)
    s = _TAG_RE.sub(" ", s)
    s = html.unescape(s)
    s = unicodedata.normalize("NFC", s)
    s = s.replace("\u00a0", " ")
    s = "".join(ch for ch in s if ch == "\n" or ch == "\t" or unicodedata.category(ch)[0] != "C")
    s = _WS_RE.sub(" ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def clean_title(text: Any, max_len: int = 300) -> str:
    return clean_text(text, max_len=max_len)


def fingerprint(*parts: Any) -> str:
    raw = "\x1f".join(clean_text(p, 3000).lower() for p in parts if p is not None)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def parse_approx_traffic(raw: Any) -> Optional[dict]:
    """'2,000+' -> cota inferior con el string original. Nunca un número exacto."""
    if raw is None or raw == "":
        return None
    s = str(raw).strip()
    digits = re.sub(r"[^0-9]", "", s)
    if not digits:
        return None
    return {"raw": s, "lower_bound": int(digits), "unit": "searches", "estimated": True}


def make_youtube_like_url(host: str, path: str) -> str:
    return f"https://{host}/{path.lstrip('/')}"


def build_item(
    *,
    source_key: str,
    source_instance: str,
    external_id: str,
    title: str,
    canonical_url: str = "",
    external_url: Optional[str] = None,
    content_type: str = "unknown",
    description: Optional[str] = None,
    language: Optional[str] = None,
    published_at: Any = None,
    updated_at: Any = None,
    community_key: Optional[str] = None,
    source_category: Optional[str] = None,
    source_tags: Optional[list] = None,
    metrics: Optional[dict] = None,
    provider_rank: Optional[int] = None,
    rights_policy: str = "metadata_and_reference_only",
    access_method: str = "official_api",
    flags: Optional[list] = None,
    provider_metadata: Optional[dict] = None,
    run_id: str = "",
    observed_at: Optional[str] = None,
) -> dict:
    """Construye el ítem canónico (schema_version 1)."""
    if not external_id:
        raise ValueError("external_id obligatorio")
    observed = observed_at or utc_now_iso()
    clean_title_s = clean_title(title)
    clean_desc = clean_text(description, 800) if description else None
    canon = strip_tracking(canonical_url or external_url or "")
    ext = strip_tracking(external_url or "") or None
    all_metrics = {k: None for k in METRIC_KEYS}
    raw_metrics = {}
    for k, v in (metrics or {}).items():
        if v is None:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            raw_metrics[k] = v
            if k in all_metrics:
                all_metrics[k] = v
    if provider_rank is not None and all_metrics.get("provider_rank") is None:
        raw_metrics["provider_rank"] = provider_rank
        all_metrics["provider_rank"] = provider_rank
    available = sorted(k for k, v in all_metrics.items() if v is not None)
    fp = fingerprint(title, canon or external_id, description or "")
    return {
        "schema_version": SCHEMA_VERSION,
        "source_key": source_key,
        "source_instance": source_instance,
        "external_id": str(external_id),
        "canonical_url": canon or None,
        "external_url": ext,
        "content_type": content_type,
        "title": clean_title_s,
        "description": clean_desc,
        "language": cleaner_lang(language),
        "language_confidence": None,
        "published_at": to_utc_iso(published_at),
        "updated_at": to_utc_iso(updated_at),
        "first_seen_at": observed,
        "last_seen_at": observed,
        "observed_at": observed,
        "community_key": community_key,
        "source_category": source_category,
        "source_tags": [clean_text(t, 60) for t in (source_tags or []) if t][:20],
        "metrics": all_metrics,
        "metrics_available": available,
        "raw_metrics": raw_metrics,
        "rights_policy": rights_policy,
        "access_method": access_method,
        "flags": list(flags or []),
        "source_run_id": run_id,
        "content_fingerprint": fp,
        "provider_metadata": provider_metadata or {},
    }


def cleaner_lang(lang: Any) -> Optional[str]:
    if not lang:
        return None
    s = str(lang).strip().lower().replace("_", "-")
    m = re.match(r"^([a-z]{2,3})(-[a-z0-9]{2,8})?$", s)
    return s if m else None
