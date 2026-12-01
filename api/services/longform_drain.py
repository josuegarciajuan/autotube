"""Modo drenaje de long-forms (``long_drain_mode``) — nov 2026.

Problema: la fábrica generaba long-forms más rápido de lo que se publicaban y
la cola ``awaiting_upload`` crecía sin límite (42 vídeos en 2 canales, con
targets a 9 días vista). Mientras tanto el servidor acumulaba medios y la
publicación diaria seguía limitada por la cadencia del panel.

Mientras un canal tiene cola, este modo PAUSA la GENERACIÓN de long-forms
normales de ese canal (slots ``generate_only``). No toca:

  * las subidas (``upload_scheduler`` / ``_process_upload_slots``),
  * los shorts (valvulería y planificación propias),
  * los maratones (son ``generation_jobs`` fuera de ``planned_slots``), que
    pasan a ocupar el hueco de generación mientras la cola se vacía.

Estados (``system_state["long_drain_mode"]``):

  * ``auto`` (default): histéresis por canal — entra al superar
    ``LONG_DRAIN_CEILING_PER_CHANNEL`` y sale al bajar de
    ``LONG_DRAIN_FLOOR_PER_CHANNEL`` (evita oscilar cada tick).
  * ``on``: fuerza drenaje en todo canal con cola > 0.
  * ``off``: kill-switch; la generación normal no se frena nunca.

El estado resuelto por canal se persiste en ``system_state["long_drain_state"]``
y se publica en ``GET /api/planning/long-drain``.
"""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger("autotube.longform_drain")

CEILING_PER_CHANNEL = int(os.getenv("LONG_DRAIN_CEILING_PER_CHANNEL", "6") or 6)
FLOOR_PER_CHANNEL = int(os.getenv("LONG_DRAIN_FLOOR_PER_CHANNEL", "2") or 2)
MODE_KEY = "long_drain_mode"
STATE_KEY = "long_drain_state"
VALID_MODES = ("auto", "on", "off")


def _db(db=None):
    if db is not None:
        return db
    from database.db_extended import ExtendedDatabase
    return ExtendedDatabase()


def queued_longs(channel_id: int, db=None) -> int:
    """Long-forms en cola de subida **publicables** (se excluyen maratones).

    nov 2026: se cuentan solo los que pasan el gate final (archivo, narración
    verificada y no truncada). Contar filas ``awaiting_upload`` a secas pausaba
    la generación para "drenar" una cola que no podía vaciarse: 27 de 30
    vídeos no tenían certificado ASR y el drenaje quedaba atascado.
    """
    db = _db(db)
    try:
        from api.services.publishable_inventory import count_publishable_longforms
        with db._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) FROM videos
                   WHERE channel_id = ?
                     AND status = 'awaiting_upload'
                     AND COALESCE(is_marathon, 0) = 0""",
                (int(channel_id),),
            ).fetchone()
        raw = int(row[0]) if row else 0
        if raw == 0:
            return 0
        publishable = count_publishable_longforms(
            db, int(channel_id), exclude_marathons=True,
        )
        if publishable < raw:
            logger.info(
                "long_drain: canal %s tiene %d en cola pero solo %d publicables "
                "(el resto está retenido por el gate de narración)",
                channel_id, raw, publishable,
            )
        return publishable
    except Exception:  # noqa: BLE001 — nunca romper el despacho por telemetría
        return 0


def backlog(db=None) -> dict[int, int]:
    """``{channel_id: longs en cola}`` para canales activos."""
    db = _db(db)
    out: dict[int, int] = {}
    try:
        channels = db.get_channels(active_only=True) or []
    except Exception:
        return out
    for ch in channels:
        cid = int(ch.get("id", 0) or 0)
        if not cid or (ch.get("slug") or "") == "test":
            continue
        out[cid] = queued_longs(cid, db=db)
    return out


def get_mode(db=None) -> str:
    db = _db(db)
    try:
        raw = str(db.get_system_state(MODE_KEY) or "auto").strip().lower()
    except Exception:
        raw = "auto"
    return raw if raw in VALID_MODES else "auto"


def set_mode(db, value: str) -> str:
    value = str(value or "auto").strip().lower()
    if value not in VALID_MODES:
        raise ValueError(f"modo inválido: {value} (auto|on|off)")
    db.set_system_state(MODE_KEY, value)
    # Un cambio de modo invalida el estado resuelto para que el siguiente tick
    # lo recalcule sin arrastrar la histéresis del modo anterior.
    db.set_system_state(STATE_KEY, "{}")
    return value


def _load_state(db) -> dict[int, bool]:
    try:
        raw = db.get_system_state(STATE_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    out: dict[int, bool] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            try:
                out[int(key)] = bool(value)
            except (TypeError, ValueError):
                continue
    return out


def _save_state(db, state: dict[int, bool]) -> None:
    try:
        db.set_system_state(
            STATE_KEY,
            json.dumps({str(k): bool(v) for k, v in state.items()}, sort_keys=True),
        )
    except Exception:
        logger.debug("long_drain: no se pudo persistir el estado", exc_info=True)


def sync(db=None) -> dict[int, bool]:
    """Recalcula (con histéresis) qué canales están en drenaje y lo persiste."""
    db = _db(db)
    mode = get_mode(db)
    counts = backlog(db)
    if mode == "off":
        state = {cid: False for cid in counts}
    elif mode == "on":
        state = {cid: n > 0 for cid, n in counts.items()}
    else:
        previous = _load_state(db)
        state = {}
        for cid, n in counts.items():
            was = bool(previous.get(cid, False))
            if was:
                state[cid] = n > FLOOR_PER_CHANNEL
            else:
                state[cid] = n > CEILING_PER_CHANNEL
    _save_state(db, state)
    return state


def is_channel_in_drain(channel_id: int, db=None) -> bool:
    db = _db(db)
    mode = get_mode(db)
    if mode == "off":
        return False
    state = _load_state(db)
    cid = int(channel_id)
    if cid in state:
        return bool(state[cid])
    # Sin estado previo: decide sin histéresis y persiste en el siguiente sync.
    n = queued_longs(cid, db=db)
    return n > (0 if mode == "on" else CEILING_PER_CHANNEL)


def suppressed_channel_ids(db=None) -> set[int]:
    """Canales cuya GENERACIÓN normal queda pausada ahora mismo."""
    db = _db(db)
    if get_mode(db) == "off":
        return set()
    return {cid for cid, active in sync(db).items() if active}


def status(db=None) -> dict:
    """Estado completo para el panel (``GET /api/planning/long-drain``)."""
    db = _db(db)
    mode = get_mode(db)
    counts = backlog(db)
    state = sync(db)
    channels = []
    try:
        rows = db.get_channels(active_only=True) or []
    except Exception:
        rows = []
    for ch in rows:
        cid = int(ch.get("id", 0) or 0)
        if not cid or cid not in counts:
            continue
        n = counts[cid]
        channels.append({
            "channel_id": cid,
            "slug": ch.get("slug"),
            "name": ch.get("name"),
            "queued_longs": n,
            "draining": bool(state.get(cid, False)),
            "eta_days": round(n / 2.0, 1) if n else 0,
        })
    return {
        "mode": mode,
        "ceiling_per_channel": CEILING_PER_CHANNEL,
        "floor_per_channel": FLOOR_PER_CHANNEL,
        "channels": channels,
        "total_queued": sum(counts.values()),
    }
