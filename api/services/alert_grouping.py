"""Agrupación de alertas por causa (server-side).

El panel acumula decenas de alertas individuales que son la misma causa
repetida (p. ej. 89 ``phase_nonfatal`` de pantallas finales en vídeos
distintos). Este módulo es puro (sin DB) y colapsa las alertas en grupos
por causa para que la UI y el StatusBar cuenten *causas*, no filas.

Contrato:
- ``cause_key(alert) -> str``: clave estable de causa a partir de
  ``alert_type`` + ``message``.
- ``cause_label(key) -> str``: etiqueta legible de la causa.
- ``group_alerts(alerts) -> list[dict]``: grupos ordenados
  (problem antes que info, severidad y ``latest_at`` desc).
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from api.services.lifecycle_monitor import alert_category

# ── Catálogo de causas ────────────────────────────────────────────
CAUSE_LABELS: dict[str, str] = {
    "end_screens_config_failed": "Pantallas finales no configuradas",
    "script_candidates_exhausted": "Sin candidatos nuevos para guion",
    "generation_capacity_ram": "Diferido por falta de RAM",
    "render_capacity_deferred": "Render diferido por capacidad",
    "generation_failed_other": "Otros fallos de generación",
    "longform_age_restricted": "Long-form con restricción de edad",
    "longform_removed": "Long-form retirado de YouTube",
    "packaging_invalid": "Vídeos retenidos por packaging",
    "title_similarity": "Títulos similares",
    "content_safety_starvation": "Canales sin contenido nuevo",
    "narration_unverified": "Narración sin verificar",
    "planned_slots_collision": "Colisiones de planificación",
}

_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
_CATEGORY_RANK = {"problem": 0, "informational": 1, "completed": 2}

_ITEM_FIELDS = (
    "id",
    "alert_type",
    "severity",
    "title",
    "message",
    "created_at",
    "entity_type",
    "entity_id",
    "channel_id",
    "acknowledged",
    "resolved",
    "entity_title",
    "entity_slug",
)


def _field(alert: Any, name: str, default=None):
    if isinstance(alert, dict):
        return alert.get(name, default)
    try:
        return alert[name]
    except (KeyError, IndexError, TypeError):
        return getattr(alert, name, default)


def cause_key(alert: Any) -> str:
    """Clave de causa para una alerta (``alert_type`` + ``message``)."""
    atype = str(_field(alert, "alert_type") or "")
    raw_msg = _field(alert, "message") or ""
    msg = str(raw_msg)
    msg_l = msg.lower()

    if atype == "phase_nonfatal" and "pantallas finales" in msg_l:
        return "end_screens_config_failed"

    if atype == "failed":
        if "tema ya consumido" in msg_l:
            return "script_candidates_exhausted"
        if "ram too low" in msg_l:
            return "generation_capacity_ram"
        if "local_fallback_deferred" in msg_l or "render:" in msg_l:
            return "render_capacity_deferred"
        return "generation_failed_other"

    if atype == "longform_visibility_mismatch":
        if "age_restricted" in msg_l:
            return "longform_age_restricted"
        if "removed" in msg_l:
            return "longform_removed"
        return atype

    if atype == "packaging_invalid":
        return "packaging_invalid"
    if atype == "title_similarity_warning":
        return "title_similarity"
    if atype == "content_safety_starvation":
        return "content_safety_starvation"
    if atype == "narration_unverified":
        return "narration_unverified"

    if atype.startswith("error_") and (
        "unique constraint failed: planned_slots" in msg_l
    ):
        return "planned_slots_collision"

    return atype


def cause_label(key: str) -> str:
    """Etiqueta legible para una clave de causa."""
    if key in CAUSE_LABELS:
        return CAUSE_LABELS[key]
    text = str(key or "").replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else text


def _severity_rank(sev: Optional[str]) -> int:
    return _SEVERITY_RANK.get(str(sev or "").lower(), 3)


def _max_severity(severities: Iterable[str]) -> str:
    sevs = [str(s or "").lower() or "info" for s in severities]
    if not sevs:
        return "info"
    return min(sevs, key=_severity_rank)


def _normalize_item(alert: Any) -> dict:
    item = {f: _field(alert, f) for f in _ITEM_FIELDS}
    return item


def _ts_key(value) -> str:
    return str(value) if value is not None else ""


def group_alerts(alerts: Iterable[Any]) -> list[dict]:
    """Agrupa alertas por causa y devuelve los grupos ordenados.

    Orden: ``problem`` antes que ``informational``/``completed``; dentro de
    cada categoría, severidad (critical > warning > info) y ``latest_at``
    descendente.
    """
    buckets: dict[str, list[Any]] = {}
    for alert in alerts:
        key = cause_key(alert)
        buckets.setdefault(key, []).append(alert)

    groups: list[dict] = []
    for key, items in buckets.items():
        normalized = [_normalize_item(a) for a in items]
        normalized.sort(
            key=lambda i: (_ts_key(i.get("created_at")), i.get("id") or 0),
            reverse=True,
        )

        severities = [i.get("severity") for i in normalized]
        severity = _max_severity(severities)

        categories = {
            alert_category(i.get("alert_type"), i.get("severity"))
            for i in normalized
        }
        if "problem" in categories:
            category = "problem"
        elif "informational" in categories:
            category = "informational"
        elif "completed" in categories:
            category = "completed"
        else:
            category = alert_category(
                normalized[0].get("alert_type") if normalized else key,
                severity,
            )

        entities = {
            (i.get("entity_type"), i.get("entity_id"))
            for i in normalized
            if i.get("entity_id") is not None
        }

        timestamps = [
            _ts_key(i.get("created_at"))
            for i in normalized
            if i.get("created_at") is not None
        ]
        first_at = min(timestamps) if timestamps else None
        latest_at = max(timestamps) if timestamps else None

        alert_types = sorted(
            {str(i.get("alert_type") or "") for i in normalized}
        )

        latest_item = normalized[0] if normalized else {}
        message = latest_item.get("message") or ""

        groups.append(
            {
                "key": key,
                "label": cause_label(key),
                "category": category,
                "severity": severity,
                "count": len(normalized),
                "entity_count": len(entities),
                "first_at": first_at,
                "latest_at": latest_at,
                "alert_types": alert_types,
                "message": message,
                "items": normalized,
            }
        )

    # Orden estable en dos pasadas: latest_at desc y luego
    # (category, severity) asc.
    groups.sort(key=lambda g: _ts_key(g.get("latest_at")), reverse=True)
    groups.sort(
        key=lambda g: (
            _CATEGORY_RANK.get(g["category"], 9),
            _severity_rank(g["severity"]),
        )
    )
    return groups


def summarize_groups(groups: list[dict]) -> dict:
    """Resumen agregado de grupos para endpoints (alert-groups / status-bar)."""
    critical_groups = sum(1 for g in groups if g.get("severity") == "critical")
    warning_groups = sum(1 for g in groups if g.get("severity") == "warning")
    info_groups = sum(1 for g in groups if g.get("severity") == "info")
    problem_groups = sum(1 for g in groups if g.get("category") == "problem")
    total_alerts = sum(int(g.get("count") or 0) for g in groups)
    return {
        "groups": groups,
        "total_groups": len(groups),
        "problem_groups": problem_groups,
        "critical_groups": critical_groups,
        "warning_groups": warning_groups,
        "info_groups": info_groups,
        "total_alerts": total_alerts,
    }
