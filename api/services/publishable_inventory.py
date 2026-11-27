"""Single source of truth: is a finished long-form actually publishable?

Incident nov 2026: the upload queue showed "30 vídeos pendientes" while only a
handful could ever be uploaded. Every consumer counted rows by ``status`` alone:

* ``publish_coverage`` treated them as publication coverage → days looked
  covered and no repack/catch-up fired.
* ``longform_drain`` treated them as backlog → generation was paused to "drain"
  a queue that could not drain.
* ``packaging_recovery`` re-queued them without re-checking the narration
  marker → requeue → reject → requeue loop (439 holds in 3 days).
* the upload scheduler selected the oldest one, hit the gate and returned
  without trying the next valid candidate.

This module answers one question — "does this render have everything the final
upload gate will demand?" — without side effects, so planning, coverage, drain
and dispatch agree. Temporal conditions (upload window, quota, spacing, 48 h
warmup) are NOT part of readiness: those are re-evaluated at dispatch time.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger("autotube.publishable_inventory")

READY = "ready"
MISSING_FILE = "missing_file"
NARRATION_UNVERIFIED = "narration_unverified"
NARRATION_TRUNCATED = "narration_truncated"

#: Reasons that mean "needs work before it can ever be published".
_BLOCKING_KINDS = (
    MISSING_FILE,
    NARRATION_UNVERIFIED,
    NARRATION_TRUNCATED,
)


def _marker_required() -> bool:
    try:
        from pipeline import narration_verify as nv
        return bool(nv.upload_gate_enabled())
    except Exception:  # noqa: BLE001 — gate disabled/unavailable: fail open
        return False


def _has_valid_marker(audio_path: str) -> bool:
    try:
        from pipeline import narration_verify as nv
        return bool(nv.has_valid_audio_marker(audio_path))
    except Exception as exc:  # noqa: BLE001 — never block on probe errors
        logger.debug("ASR marker probe failed for %s: %s", audio_path, exc)
        return True


def _truncated(video_path: str, audio_path: str) -> bool:
    try:
        from pipeline.audio_utils import narration_truncated
        return bool(narration_truncated(video_path, audio_path))
    except Exception as exc:  # noqa: BLE001 — never block on probe errors
        logger.debug("Truncated-narration probe failed for %s: %s", video_path, exc)
        return False


def longform_readiness(video: dict) -> dict:
    """Return ``{prepared, kind, reason}`` for a long-form row.

    ``prepared=True`` means the final upload gate would have nothing to object
    to at the packaging/narration level. It does not mean "upload it now".
    """
    video = video or {}
    video_path = str(video.get("video_path") or "")
    audio_path = str(video.get("audio_path") or "")

    # Sin ruta registrada no hay nada que verificar (las consultas de despacho
    # exigen video_path != ''). Se trata como "no evaluable" en vez de bloquear:
    # la readiness nunca debe ser más estricta que el gate que representa.
    if video_path and not Path(video_path).is_file():
        return {"prepared": False, "kind": MISSING_FILE,
                "reason": "archivo de vídeo ausente"}

    if audio_path and _truncated(video_path, audio_path):
        return {"prepared": False, "kind": NARRATION_TRUNCATED,
                "reason": "render más corto que la narración"}

    if audio_path and _marker_required() and not _has_valid_marker(audio_path):
        return {"prepared": False, "kind": NARRATION_UNVERIFIED,
                "reason": "narración sin verificación ASR válida"}

    return {"prepared": True, "kind": READY, "reason": ""}


def longform_is_publishable(video: dict) -> bool:
    return bool(longform_readiness(video).get("prepared"))


def is_blocking(kind: str) -> bool:
    return kind in _BLOCKING_KINDS


# ── Shorts ──────────────────────────────────────────────────────

def short_readiness(short: dict) -> dict:
    """Return ``{prepared, kind, reason}`` for a queued short row."""
    short = short or {}
    file_path = str(short.get("file_path") or "")
    if file_path and not Path(file_path).is_file():
        return {"prepared": False, "kind": MISSING_FILE,
                "reason": "archivo de short ausente"}
    if _marker_required():
        try:
            from pipeline import narration_verify as nv
            if not nv.has_valid_video_marker(file_path):
                return {"prepared": False, "kind": NARRATION_UNVERIFIED,
                        "reason": "short sin verificación ASR válida"}
        except Exception as exc:  # noqa: BLE001
            logger.debug("short marker probe failed for %s: %s", file_path, exc)
    return {"prepared": True, "kind": READY, "reason": ""}


# ── Counters used by planning/coverage/drain ────────────────────

def count_publishable_longforms(db, channel_id: int, *,
                                statuses=("awaiting_upload",),
                                exclude_marathons: bool = False) -> int:
    """Long-forms in ``statuses`` that would actually pass the upload gate."""
    try:
        placeholders = ",".join("?" * len(statuses))
        extra = " AND COALESCE(is_marathon, 0) = 0" if exclude_marathons else ""
        with db._connect() as conn:
            rows = conn.execute(
                f"SELECT id, video_path, audio_path FROM videos "
                f"WHERE channel_id = ? AND status IN ({placeholders}){extra}",
                (int(channel_id), *statuses),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 — telemetry must never break dispatch
        logger.debug("count_publishable_longforms failed: %s", exc)
        return 0
    return sum(1 for r in rows if longform_is_publishable(dict(r)))


def unpublishable_longforms(db, channel_id: int, *, statuses=("awaiting_upload",)) -> list[dict]:
    """Rows in ``statuses`` that the upload gate would reject, with the reason."""
    out: list[dict] = []
    try:
        placeholders = ",".join("?" * len(statuses))
        with db._connect() as conn:
            rows = conn.execute(
                f"SELECT id, video_path, audio_path FROM videos "
                f"WHERE channel_id = ? AND status IN ({placeholders})",
                (int(channel_id), *statuses),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("unpublishable_longforms failed: %s", exc)
        return out
    for r in rows:
        row = dict(r)
        readiness = longform_readiness(row)
        if not readiness.get("prepared"):
            out.append({**row, **readiness})
    return out
