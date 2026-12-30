"""Reserva/actualización segura de ``planned_slots.target_public_at``.

``planned_slots`` tiene el índice único parcial
``uq_active_planned_public_target`` sobre
``(channel_id, target_public_at, franja_dup_index)`` para filas
``pending``/``running``. Varios escritores (replan de ``optimal_slots_calculator``
y ``publish_repack``) movían targets con UPDATEs directos y colisionaban con
otras filas activas (running, pendientes no procesadas o varios slots del mismo
vídeo). Este módulo centraliza:

* lectura de TODOS los slots activos del canal (no solo los que se mueven);
* resolución de un destino libre para cada actualización;
* liberación temporal única de las filas procesadas + escritura final, dentro
  de una única transacción ``BEGIN IMMEDIATE``;
* protección de los slots ``running`` y sus targets (nunca se mueven);
* soporte para varios slots por vídeo (agrupados por ``video_id``).

No cambia el esquema ni el índice único.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Iterable

ACTIVE_STATUSES = ("pending", "running")
DEFAULT_STEP_MINUTES = 3
DEFAULT_MAX_SHIFTS = 200
_TEMP_BASE = datetime(1900, 1, 1, tzinfo=dt_timezone.utc)


@dataclass
class SlotResolution:
    slot_id: int
    target: str
    franja_dup_index: int
    shifted: int = 0
    skipped: bool = False
    reason: str = ""
    original_target: str = ""

    def as_dict(self) -> dict:
        return {
            "slot_id": int(self.slot_id),
            "target": self.target,
            "franja_dup_index": int(self.franja_dup_index or 0),
            "shifted": int(self.shifted or 0),
            "skipped": bool(self.skipped),
            "reason": self.reason,
            "original_target": self.original_target,
        }


def _parse_target_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def canonical_target(value: Any) -> str:
    """Canonical UTC ISO key used for collision comparisons."""
    dt = _parse_target_dt(value)
    if dt is not None:
        return dt.isoformat()
    return str(value or "").strip()


def _row_get(row: Any, key: str, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _row_to_dict(row: Any) -> dict:
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except Exception:
        return {
            "id": _row_get(row, "id"),
            "channel_id": _row_get(row, "channel_id"),
            "video_id": _row_get(row, "video_id"),
            "status": _row_get(row, "status"),
            "target_public_at": _row_get(row, "target_public_at"),
            "franja_dup_index": _row_get(row, "franja_dup_index", 0),
        }


def load_active_planned_slots(conn, channel_id: int, *, channel_sql: bool = True) -> list[dict]:
    """Load every active (pending/running) planned slot for a channel.

    Returns dictionaries with normalized ``franja_dup_index`` (0 when the column
    is absent in a legacy/lightweight test schema). Missing table -> [].
    """
    try:
        info = conn.execute("PRAGMA table_info(planned_slots)").fetchall()
        cols = set()
        for row in info:
            try:
                cols.add(str(row[1]))
            except Exception:
                cols.add(str(_row_get(row, "name", "")))
        if not cols:
            return []
        has_dup = "franja_dup_index" in cols
        has_video = "video_id" in cols
        has_channel = "channel_id" in cols
        select_parts = [
            "id",
            "channel_id" if has_channel else "NULL AS channel_id",
            "video_id" if has_video else "NULL AS video_id",
            "status",
            "target_public_at",
            "franja_dup_index" if has_dup else "0 AS franja_dup_index",
        ]
        sql = (
            "SELECT " + ", ".join(select_parts) + " FROM planned_slots "
            "WHERE status IN ('pending','running')"
        )
        params: list[Any] = []
        if channel_sql and has_channel:
            sql += " AND channel_id = ?"
            params.append(int(channel_id))
        rows = conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.OperationalError:
        return []
    except Exception:
        return []

    out = []
    for row in rows:
        data = _row_to_dict(row)
        try:
            data["id"] = int(data.get("id"))
        except Exception:
            continue
        try:
            data["channel_id"] = int(data["channel_id"]) if data.get("channel_id") is not None else None
        except Exception:
            data["channel_id"] = None
        try:
            data["video_id"] = int(data["video_id"]) if data.get("video_id") is not None else None
        except Exception:
            data["video_id"] = None
        try:
            data["franja_dup_index"] = int(data.get("franja_dup_index") or 0)
        except Exception:
            data["franja_dup_index"] = 0
        out.append(data)
    return out


class _Occupancy:
    def __init__(self, rows: Iterable[dict], *, strict_timestamps: bool = False):
        self.strict = bool(strict_timestamps)
        self.keys: Counter = Counter()
        self.timestamps: Counter = Counter()
        for row in rows:
            self.add(row.get("target_public_at"), row.get("franja_dup_index", 0))

    def add(self, target, dup):
        if target is None:
            return
        raw = str(target).strip()
        if not raw:
            return
        canon = canonical_target(raw)
        self.keys[(canon, int(dup or 0))] += 1
        self.timestamps[canon] += 1

    def remove(self, target, dup):
        if target is None:
            return
        raw = str(target).strip()
        if not raw:
            return
        canon = canonical_target(raw)
        key = (canon, int(dup or 0))
        if self.keys.get(key, 0) > 0:
            self.keys[key] -= 1
            if self.keys[key] <= 0:
                del self.keys[key]
        if self.timestamps.get(canon, 0) > 0:
            self.timestamps[canon] -= 1
            if self.timestamps[canon] <= 0:
                del self.timestamps[canon]

    def conflicts(self, target: str, dup: int) -> bool:
        canon = canonical_target(target)
        if self.keys.get((canon, int(dup or 0)), 0) > 0:
            return True
        if self.strict and self.timestamps.get(canon, 0) > 0:
            return True
        return False


def _resolve_one(
    desired: str,
    dup: int,
    occupancy: _Occupancy,
    *,
    step_minutes: int,
    max_shifts: int,
) -> SlotResolution:
    raw = str(desired or "").strip()
    if not raw:
        return SlotResolution(
            slot_id=0, target="", franja_dup_index=int(dup or 0),
            skipped=True, reason="empty_target", original_target=raw,
        )
    base_dt = _parse_target_dt(raw)
    if not occupancy.conflicts(raw, dup):
        return SlotResolution(
            slot_id=0, target=raw, franja_dup_index=int(dup or 0),
            shifted=0, original_target=raw,
        )
    if base_dt is None:
        return SlotResolution(
            slot_id=0, target="", franja_dup_index=int(dup or 0),
            skipped=True, reason="invalid_target", original_target=raw,
        )
    for shift in range(1, max(0, int(max_shifts)) + 1):
        cand = base_dt + timedelta(minutes=int(step_minutes) * shift)
        iso = cand.astimezone(dt_timezone.utc).isoformat()
        if not occupancy.conflicts(iso, dup):
            return SlotResolution(
                slot_id=0, target=iso, franja_dup_index=int(dup or 0),
                shifted=shift, original_target=raw,
            )
    return SlotResolution(
        slot_id=0, target="", franja_dup_index=int(dup or 0),
        shifted=int(max_shifts), skipped=True, reason="no_free_target",
        original_target=raw,
    )


def resolve_slot_target_updates(
    active_rows: list[dict],
    updates: list[dict],
    *,
    strict_timestamps: bool = False,
    step_minutes: int = DEFAULT_STEP_MINUTES,
    max_shifts: int = DEFAULT_MAX_SHIFTS,
) -> list[SlotResolution]:
    """Resolve independent slot updates releasing every processed pending row.

    All ids present in ``updates`` that are still ``pending`` are released from
    the occupancy set at once; every other active row (including ``running``
    rows, untouched pending rows and ids absent from ``updates``) stays occupied.
    Updates are processed in order. Running ids are never modified.
    """
    by_id = {int(row["id"]): row for row in active_rows if row.get("id") is not None}
    occupancy = _Occupancy(active_rows, strict_timestamps=strict_timestamps)

    processed_ids: list[int] = []
    seen_ids: set[int] = set()
    for upd in updates or []:
        try:
            sid = int(upd.get("slot_id"))
        except Exception:
            continue
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        row = by_id.get(sid)
        if row is not None and row.get("status") == "pending":
            processed_ids.append(sid)
    for sid in processed_ids:
        row = by_id[sid]
        occupancy.remove(row.get("target_public_at"), row.get("franja_dup_index", 0))

    out: list[SlotResolution] = []
    resolved_ids: set[int] = set()
    group_effective: dict[Any, str] = {}
    for upd in updates or []:
        try:
            sid = int(upd.get("slot_id"))
        except Exception:
            continue
        if sid in resolved_ids:
            continue
        resolved_ids.add(sid)
        row = by_id.get(sid)
        if row is None:
            out.append(SlotResolution(
                slot_id=sid, target="", franja_dup_index=0, skipped=True,
                reason="not_active",
            ))
            continue
        if row.get("status") != "pending":
            reason = "running_protected" if row.get("status") == "running" else "not_pending"
            out.append(SlotResolution(
                slot_id=sid,
                target=str(row.get("target_public_at") or ""),
                franja_dup_index=int(row.get("franja_dup_index", 0) or 0),
                skipped=True, reason=reason,
                original_target=str(row.get("target_public_at") or ""),
            ))
            continue

        group = upd.get("group")
        desired = upd.get("target")
        if group is not None and group in group_effective:
            desired = group_effective[group]
        dup = upd.get("franja_dup_index")
        if dup is None:
            dup = row.get("franja_dup_index", 0)
        dup = int(dup or 0)

        res = _resolve_one(
            str(desired or ""), dup, occupancy,
            step_minutes=step_minutes, max_shifts=max_shifts,
        )
        res.slot_id = sid
        if res.skipped:
            # Skipped rows keep their original target and remain occupied.
            occupancy.add(row.get("target_public_at"), row.get("franja_dup_index", 0))
        else:
            occupancy.add(res.target, res.franja_dup_index)
            if group is not None and group not in group_effective:
                group_effective[group] = res.target
        out.append(res)
    return out


def resolve_video_target_updates(
    active_rows: list[dict],
    video_updates: list[dict],
    *,
    strict_timestamps: bool = False,
    step_minutes: int = DEFAULT_STEP_MINUTES,
    max_shifts: int = DEFAULT_MAX_SHIFTS,
) -> list[dict]:
    """Resolve target updates grouped by ``video_id``, all-or-nothing per video.

    Each entry in ``video_updates`` is
    ``{"video_id": int, "target": str, "old_target": str | None}``.
    Updates are simulated sequentially (like the caller's commit order): a
    video's pending slots are released at its turn, its primary slot (the one
    matching ``old_target`` when present, else the lowest id) takes the resolved
    target and the remaining pending slots mirror it (or shift if their unique
    key collides). If any slot of the video cannot be placed, NONE of that
    video's slots move (``has_conflict=True``). Running slots are never touched.
    """
    current_rows = [dict(row) for row in active_rows]
    occupancy = _Occupancy(current_rows, strict_timestamps=strict_timestamps)
    results: list[dict] = []

    for vu in video_updates or []:
        try:
            vid = int(vu.get("video_id"))
        except Exception:
            continue
        requested = str(vu.get("target") or "")
        old_target = vu.get("old_target")
        pending = [
            row for row in current_rows
            if row.get("video_id") == vid and row.get("status") == "pending"
        ]
        pending.sort(key=lambda r: int(r.get("id") or 0))
        primary = None
        if old_target:
            old_c = canonical_target(old_target)
            matches = [
                row for row in pending
                if row.get("target_public_at") is not None
                and canonical_target(row.get("target_public_at")) == old_c
            ]
            if matches:
                primary = matches[0]
        if primary is None and pending:
            primary = pending[0]

        ordered = []
        if primary is not None:
            ordered.append(primary)
        ordered.extend(row for row in pending if row is not primary)

        for row in pending:
            occupancy.remove(row.get("target_public_at"), row.get("franja_dup_index", 0))

        resolutions: list[SlotResolution] = []
        skipped: list[dict] = []
        applied: list[tuple[dict, SlotResolution]] = []
        group_effective: str | None = None
        primary_res: SlotResolution | None = None
        conflict = False

        for idx, row in enumerate(ordered):
            sid = int(row.get("id"))
            dup = int(row.get("franja_dup_index", 0) or 0)
            if conflict:
                res = SlotResolution(
                    slot_id=sid, target="", franja_dup_index=dup, skipped=True,
                    reason="group_conflict",
                    original_target=str(row.get("target_public_at") or ""),
                )
                skipped.append(res.as_dict())
                resolutions.append(res)
                if idx == 0:
                    primary_res = res
                continue
            desired = requested if idx == 0 else (group_effective or requested)
            res = _resolve_one(
                desired, dup, occupancy,
                step_minutes=step_minutes, max_shifts=max_shifts,
            )
            res.slot_id = sid
            res.original_target = str(row.get("target_public_at") or "")
            if res.skipped:
                conflict = True
                skipped.append(res.as_dict())
                resolutions.append(res)
                if idx == 0:
                    primary_res = res
                continue
            occupancy.add(res.target, res.franja_dup_index)
            applied.append((row, res))
            if idx == 0:
                primary_res = res
                group_effective = res.target
            resolutions.append(res)

        if conflict:
            # All-or-nothing per video: undo simulated occupancy additions and
            # keep every pending row on its original target.
            for row, res in applied:
                occupancy.remove(res.target, res.franja_dup_index)
            for row in pending:
                occupancy.add(row.get("target_public_at"), row.get("franja_dup_index", 0))
            resolved_target = None
        else:
            for row, res in applied:
                row["target_public_at"] = res.target
            if not pending:
                resolved_target = requested
            elif primary_res is not None and not primary_res.skipped:
                resolved_target = primary_res.target
            else:
                resolved_target = None

        results.append({
            "video_id": vid,
            "requested_target": requested,
            "resolved_target": resolved_target,
            "has_slots": bool(pending),
            "slot_ids": [int(r.get("id")) for r in ordered],
            "resolutions": resolutions,
            "skipped": skipped,
            "has_conflict": bool(conflict),
            "primary_skipped": bool(pending and primary_res is not None and primary_res.skipped),
        })
    return results


def _apply_resolutions(
    conn,
    channel_id: int,
    resolutions: list[SlotResolution],
) -> int:
    """Two-phase write on an already-open connection (no commit here)."""
    resolved = [r for r in resolutions if not r.skipped]
    if not resolved:
        return 0

    active = load_active_planned_slots(conn, channel_id)
    active_by_id = {int(r["id"]): r for r in active if r.get("id") is not None}
    has_dup_col = True
    try:
        has_dup_col = any(
            str(_row_get(row, "name", _row_get(row, 1, ""))) == "franja_dup_index"
            for row in conn.execute("PRAGMA table_info(planned_slots)").fetchall()
        )
    except Exception:
        pass
    used_keys = {
        (canonical_target(r.get("target_public_at")), int(r.get("franja_dup_index", 0) or 0))
        for r in active if r.get("target_public_at")
    }

    # Phase 1 — unique temporary release. Placeholders are deterministic and
    # guaranteed not to collide with any active key (including rows not moved).
    temp_rows: list[tuple[int, str]] = []
    for res in resolved:
        sid = int(res.slot_id)
        row = active_by_id.get(sid) or {}
        old_dup = int(row.get("franja_dup_index", 0) or 0)
        offset = max(1, sid)
        while True:
            ph = (_TEMP_BASE + timedelta(minutes=offset)).astimezone(dt_timezone.utc).isoformat()
            key = (canonical_target(ph), old_dup)
            if key not in used_keys:
                used_keys.add(key)
                temp_rows.append((sid, ph))
                break
            offset += 1
    for sid, placeholder in temp_rows:
        conn.execute(
            "UPDATE planned_slots SET target_public_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (placeholder, sid),
        )

    # Phase 2 — final assignment.
    updated = 0
    for res in resolved:
        if has_dup_col:
            cur = conn.execute(
                "UPDATE planned_slots SET target_public_at = ?, franja_dup_index = ? "
                "WHERE id = ? AND status = 'pending'",
                (res.target, int(res.franja_dup_index or 0), int(res.slot_id)),
            )
        else:
            cur = conn.execute(
                "UPDATE planned_slots SET target_public_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (res.target, int(res.slot_id)),
            )
        try:
            updated += int(cur.rowcount or 0)
        except Exception:
            pass
    return updated


def apply_slot_target_updates(
    conn,
    channel_id: int,
    updates: list[dict],
    *,
    strict_timestamps: bool = False,
    step_minutes: int = DEFAULT_STEP_MINUTES,
    max_shifts: int = DEFAULT_MAX_SHIFTS,
) -> tuple[list[SlotResolution], int]:
    """Resolve + atomically write independent slot updates on ``conn``.

    The caller owns the transaction/commit. Run under ``BEGIN IMMEDIATE`` for
    cross-process atomicity (``db_extended``/callers do this).
    """
    active = load_active_planned_slots(conn, channel_id)
    resolutions = resolve_slot_target_updates(
        active, updates,
        strict_timestamps=strict_timestamps,
        step_minutes=step_minutes,
        max_shifts=max_shifts,
    )
    # A pending row that was released could not be resolved: abort the whole
    # write to avoid leaving a partial reassignment (or a duplicate with the
    # unresolved row's old target).
    active_ids = {int(r["id"]) for r in active if r.get("id") is not None}
    unresolved_pending = any(
        r.skipped and r.reason in ("no_free_target", "invalid_target", "empty_target")
        and int(r.slot_id) in active_ids
        for r in resolutions
    )
    if unresolved_pending:
        return resolutions, 0
    updated = _apply_resolutions(conn, channel_id, resolutions)
    return resolutions, updated


def apply_video_target_update(
    conn,
    channel_id: int,
    video_update: dict,
    *,
    strict_timestamps: bool = False,
    step_minutes: int = DEFAULT_STEP_MINUTES,
    max_shifts: int = DEFAULT_MAX_SHIFTS,
) -> tuple[dict, int]:
    """Resolve + write one video's pending planned_slots on ``conn``.

    The caller owns the transaction/commit. Returns ``(result, updated_rows)``.
    If the video has slots and any resolution conflicts, nothing is written.
    """
    active = load_active_planned_slots(conn, channel_id)
    results = resolve_video_target_updates(
        active, [video_update],
        strict_timestamps=strict_timestamps,
        step_minutes=step_minutes,
        max_shifts=max_shifts,
    )
    result = results[0] if results else {
        "video_id": video_update.get("video_id"),
        "requested_target": video_update.get("target"),
        "resolved_target": video_update.get("target"),
        "has_slots": False, "slot_ids": [], "resolutions": [],
        "skipped": [], "has_conflict": False, "primary_skipped": False,
    }
    if result.get("has_conflict"):
        return result, 0
    updated = _apply_resolutions(conn, channel_id, result.get("resolutions") or [])
    return result, updated


def begin_immediate_if_needed(conn) -> None:
    """Start ``BEGIN IMMEDIATE`` unless the connection is already in a tx."""
    try:
        if getattr(conn, "in_transaction", False):
            return
    except Exception:
        pass
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "within a transaction" in msg:
            return
        raise
