"""Diferimiento por capacidad (RAM / otro long-form activo).

Un trabajo bloqueado por falta de capacidad (RAM baja, otro render long-form en
curso, límite de concurrencia) NO es un fallo de ejecución: se re-encola con un
presupuesto propio de diferimientos que no consume ``MAX_RETRY_ATTEMPTS`` ni deja
el vídeo en error terminal.

El consumidor de la cola (``_queue_consumer``) aplica el backoff natural (su
intervalo de tick) y los gates reales de capacidad (límite de long-forms + RAM)
antes de relanzar el job, así que el diferimiento nunca provoca un render local
simultáneo.
"""
from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

# Errores que significan "espera por capacidad", no "fallo de ejecución".
CAPACITY_DEFERRAL_PATTERNS = (
    "local_fallback_deferred",
    "ram too low",
    "capacity_deferred",
)

_DEFERRED_NOTE_RE = re.compile(r"\[deferred (\d+)/(\d+)", re.IGNORECASE)


def max_capacity_deferrals() -> int:
    """Presupuesto de diferimientos por job (no cuenta como reintento)."""
    try:
        return max(1, int(os.getenv("MAX_CAPACITY_DEFERRALS", "50") or 50))
    except (TypeError, ValueError):
        return 50


def is_capacity_deferral_error(error_msg: str | None) -> bool:
    """True si el error representa una espera por capacidad recuperable."""
    low = str(error_msg or "").lower()
    return any(p in low for p in CAPACITY_DEFERRAL_PATTERNS)


def _state_key(job_id: int) -> str:
    return f"capacity_deferral_count_{int(job_id)}"


def get_deferral_count(db, job_id: int, error_msg: str | None = None) -> int:
    """Diferimientos consumidos por este job (persistido, fallback en error_msg)."""
    try:
        raw = db.get_system_state(_state_key(job_id))
        if raw is not None:
            return max(0, int(str(raw).strip() or 0))
    except Exception:
        pass
    m = _DEFERRED_NOTE_RE.search(str(error_msg or ""))
    if m:
        try:
            return max(0, int(m.group(1)))
        except (TypeError, ValueError):
            pass
    return 0


def bump_deferral_count(db, job_id: int, error_msg: str | None = None) -> int:
    nxt = get_deferral_count(db, job_id, error_msg) + 1
    try:
        db.set_system_state(_state_key(job_id), str(nxt))
    except Exception:
        pass
    return nxt


def defer_job(
    db,
    job_id: int,
    video_id: int | None,
    reason: str,
    *,
    phase: str = "capacity",
) -> bool:
    """Re-encola el job como diferido por capacidad (sin tocar retry_count).

    Devuelve ``True`` si quedó re-encolado (``status='queued'`` para el queue
    consumer) o ``False`` si se agotó el presupuesto de diferimientos (el
    llamante decide entonces el fallo terminal).
    """
    reason = str(reason or "capacidad insuficiente").strip()
    count = bump_deferral_count(db, job_id, reason)
    limit = max_capacity_deferrals()
    if count > limit:
        logger.warning(
            "Job #%s: presupuesto de diferimientos por capacidad agotado (%d/%d): %s",
            job_id, count, limit, reason[:200],
        )
        return False

    note = (
        f"capacity_deferred ({phase}): {reason[:360]} "
        f"[deferred {count}/{limit} queued]"
    )
    db.update_job_requeue(job_id, error_msg=note[:500])
    if video_id is not None:
        try:
            current_status = None
            try:
                v = db.get_video(video_id)
                if isinstance(v, dict):
                    current_status = v.get("status")
            except Exception:
                current_status = None
            # Conservar estados no terminales específicos (p. ej. uploading);
            # nunca dejar el vídeo en 'error' por una espera de capacidad.
            new_status = (
                "uploading" if current_status == "uploading" else "generating"
            )
            db.update_video(
                video_id,
                status=new_status,
                progress_phase="queued_retry",
                error_message=note[:450],
            )
        except Exception:
            try:
                db.update_video(
                    video_id, progress_phase="queued_retry",
                    error_message=note[:450],
                )
            except Exception:
                pass
    logger.info(
        "Job #%s diferido por capacidad (deferred %d/%d, fase=%s): %s",
        job_id, count, limit, phase, reason[:200],
    )
    return True
