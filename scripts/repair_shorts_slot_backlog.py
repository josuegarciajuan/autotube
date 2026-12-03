#!/usr/bin/env python3
"""Repara el backlog de slots de shorts (dic 2026).

Problema: el retime histórico apilaba TODO el backlog de slots `generated` en
una sola franja con offsets de 3 min (`franja_dup_index` hasta 42). Con 3
publicaciones/día por canal y un cooldown de 180 min, el canal solo podía subir
1 short/día. Además, los slots cuyo short ya estaba cancelado (fantasmas)
seguían ocupando franja.

Este script:
  1. (apply) crea un backup consistente de la DB antes de tocar nada;
  2. lista/cancela slots `generated` cuyo short está cancelled/failed;
  3. asigna un slot a shorts `generated` huérfanos (sin ningún slot);
  4. reparte los slots reales por días completos a `cap`/día y franjas distintas.

Uso:
    python3 scripts/repair_shorts_slot_backlog.py            # dry-run
    python3 scripts/repair_shorts_slot_backlog.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _connect(db_path: str):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _backup(db_path: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = f"{db_path}.bak-shortsfix-{stamp}"
    src = _connect(db_path)
    out = sqlite3.connect(dst)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    return dst


def _preview(conn) -> dict:
    phantoms = conn.execute(
        """SELECT COUNT(*) FROM shorts_planned_slots sps
           JOIN shorts s ON s.id = sps.short_id
           WHERE sps.status='generated' AND sps.short_type='native'
             AND s.status IN ('cancelled','failed')"""
    ).fetchone()[0]
    movable = conn.execute(
        """SELECT COUNT(*) FROM shorts_planned_slots sps
           LEFT JOIN shorts s ON s.id = sps.short_id
           WHERE sps.status='generated' AND sps.short_type='native'
             AND (s.id IS NULL OR s.status='generated')
             AND sps.target_publish_at IS NOT NULL"""
    ).fetchone()[0]
    orphans = conn.execute(
        """SELECT COUNT(*) FROM shorts s
           WHERE s.type='native' AND s.status='generated'
             AND s.file_path IS NOT NULL AND s.file_path != ''
             AND (s.youtube_id IS NULL OR s.youtube_id='')
             AND NOT EXISTS (
                 SELECT 1 FROM shorts_planned_slots sps
                 WHERE sps.short_id = s.id
                   AND sps.status IN ('pending','running','completed','generated')
             )"""
    ).fetchone()[0]
    return {"phantom_slots": phantoms, "movable_slots": movable, "orphan_shorts": orphans}


def _assign_orphan_slots(conn, db) -> list[int]:
    """Crea un slot `generated` (vencido) para shorts generados sin slot."""
    rows = conn.execute(
        """SELECT s.id, s.channel_id FROM shorts s
           WHERE s.type='native' AND s.status='generated'
             AND s.file_path IS NOT NULL AND s.file_path != ''
             AND (s.youtube_id IS NULL OR s.youtube_id='')
             AND NOT EXISTS (
                 SELECT 1 FROM shorts_planned_slots sps
                 WHERE sps.short_id = s.id
                   AND sps.status IN ('pending','running','completed','generated')
             )"""
    ).fetchall()
    created = []
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
        "%Y-%m-%d %H:%M:%S")
    for row in rows:
        conn.execute(
            """INSERT INTO shorts_planned_slots
               (channel_id, date_key, scheduled_at, target_upload_at,
                target_publish_at, short_type, status, short_id, slot_position,
                slot_rank, franja_dup_index, source_mode, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'native', 'generated', ?, 0, 0, 0,
                       'original', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (int(row["channel_id"]), past[:10], past, past, past, int(row["id"])),
        )
        created.append(int(row["id"]))
    conn.commit()
    return created


def run(db_path: str, apply: bool = False, stale_min: int = 10) -> dict:
    from database.db_extended import ExtendedDatabase
    from api.services.shorts_scheduler import redistribute_backlog_shorts_slots

    out: dict = {"applied": False, "db": db_path}
    conn = _connect(db_path)
    try:
        out["preview"] = _preview(conn)
        if not apply:
            out["mode"] = "dry-run"
            return out
    finally:
        conn.close()

    out["backup"] = _backup(db_path)
    db = ExtendedDatabase(db_path)

    conn = _connect(db_path)
    try:
        orphans = _assign_orphan_slots(conn, db)
    finally:
        conn.close()
    out["orphan_slots_created"] = len(orphans)

    # 1) Limpiar completed viejos y alinear a franjas actuales.
    try:
        from api.services.shorts_scheduler import realign_backlog_shorts_slots
        out["realign_pre"] = realign_backlog_shorts_slots(db)
    except Exception as exc:  # noqa: BLE001
        out["realign_pre_error"] = str(exc)

    # 2) Repartir por días/cap (rellena los huecos de hoy que dejaron los
    #    completed cancelados).
    res = redistribute_backlog_shorts_slots(
        db, stale_after_min=stale_min, cancel_orphans=True, force=True,
    )
    out.update(res)

    # 3) Re-alinear (idempotente) a las franjas vigentes.
    try:
        from api.services.shorts_scheduler import realign_backlog_shorts_slots
        out["realign"] = realign_backlog_shorts_slots(db)
    except Exception as exc:  # noqa: BLE001
        out["realign_error"] = str(exc)

    out["applied"] = True
    out["mode"] = "apply"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="aplica los cambios (por defecto solo dry-run)")
    ap.add_argument("--db", default=None, help="ruta de la DB (def. DATABASE_PATH)")
    ap.add_argument("--stale-min", type=int, default=10,
                    help="minutos de gracia para considerar vencido un target")
    args = ap.parse_args()

    if args.db:
        db_path = args.db
    else:
        from config.settings import DATABASE_PATH
        db_path = str(DATABASE_PATH)

    result = run(db_path, apply=args.apply, stale_min=args.stale_min)
    import json
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
