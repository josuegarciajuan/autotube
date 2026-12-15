#!/usr/bin/env python3
"""Purga planificación off-niche de canal2-5 (dry-run por defecto).

Decisión del operador: lo YA GENERADO se mantiene y se subirá (legacy); lo
PLANIFICADO o aún NO GENERADO sí se puede cancelar/modificar.

Qué hace (solo canales participantes ``canal2..canal5``):

* Revisa ``videos`` en ``status='draft'`` sin archivo generado ni ``yt_video_id``.
* Revisa slots ``planned_slots.status='pending'`` cuyo vídeo enlazado sea un
  draft sin archivo generado.
* Revisa ``shorts`` en ``status IN ('pending','draft')`` sin archivo ni
  ``youtube_id`` y sus ``shorts_planned_slots`` pending.

Si el tema (título/topic) es ``off_niche`` o ``stretch`` con ``fit < 0.5``
según la guardia semántica (``pipeline.niche_semantic``), se cancela/marca y se
registra el motivo. Usa la caché persistente; solo llama al LLM en miss de
caché. Idempotente: una segunda ejecución no encuentra nada que cancelar.

NUNCA toca: ``awaiting_upload``, ``ready``, ``published``, ``uploaded_private``,
``scheduled``, ``generating``, ni ninguna fila con archivo generado.

Uso:
    python3 scripts/purge_off_niche_planned.py           # dry-run
    python3 scripts/purge_off_niche_planned.py --apply   # aplica
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

AUDIT_KEY = "purge_off_niche_planned_last"
PROTECTED_VIDEO_STATUSES = {
    "awaiting_upload", "ready", "published", "uploaded_private", "scheduled",
    "generating", "warming", "unlisted", "private_quality_issue",
    "validation_failed", "deleted_on_yt",
}


def _db():
    from config.settings import DATABASE_PATH
    from database.db_extended import ExtendedDatabase

    path = os.getenv("DATABASE_PATH", str(DATABASE_PATH))
    return ExtendedDatabase(str(path))


def _extract_topic_from_video(row) -> str:
    """Best-effort topic/title of a draft video (empty if unknown)."""
    try:
        d = dict(row)
    except Exception:
        return ""
    for key in ("titulo_final", "titulo"):
        val = " ".join(str(d.get(key) or "").split())
        if val:
            return val[:300]
    opts = d.get("title_options")
    if opts:
        try:
            parsed = json.loads(opts) if isinstance(opts, str) else opts
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, str) and item.strip():
                        return " ".join(item.split())[:300]
            elif isinstance(parsed, str) and parsed.strip():
                return " ".join(parsed.split())[:300]
        except (ValueError, TypeError):
            if str(opts).strip():
                return " ".join(str(opts).split())[:300]
    cp_raw = d.get("checkpoint_data")
    if cp_raw:
        try:
            cp = json.loads(cp_raw) if isinstance(cp_raw, str) else cp_raw
            if isinstance(cp, dict):
                script = cp.get("script") if isinstance(cp.get("script"), dict) else cp
                for key in ("titulo_selected", "titulo", "title"):
                    val = script.get(key) if isinstance(script, dict) else None
                    if isinstance(val, str) and val.strip():
                        return " ".join(val.split())[:300]
                opts2 = script.get("titulo_options") if isinstance(script, dict) else None
                if isinstance(opts2, list):
                    for item in opts2:
                        if isinstance(item, str) and item.strip():
                            return " ".join(item.split())[:300]
        except (ValueError, TypeError):
            pass
    return ""


def _extract_topic_from_short(row) -> str:
    try:
        d = dict(row)
    except Exception:
        return ""
    for key in ("topic", "title", "hook_title"):
        val = " ".join(str(d.get(key) or "").split())
        if val:
            return val[:300]
    return ""


def _row_get(row, key, default=""):
    try:
        val = row[key]
        return default if val is None else val
    except Exception:
        try:
            d = dict(row)
            return d.get(key, default) if d.get(key) is not None else default
        except Exception:
            return default


def _has_artifact(row, path_key: str) -> bool:
    if str(_row_get(row, path_key, "") or "").strip():
        return True
    if str(_row_get(row, "youtube_id", "") or _row_get(row, "yt_video_id", "") or "").strip():
        return True
    return False


def _evaluate(db, slug: str, topic: str) -> dict:
    try:
        from pipeline.niche_semantic import evaluate_topic
        return evaluate_topic(db, slug, topic)
    except Exception as exc:  # noqa: BLE001 — fail-closed for participants
        return {
            "applied": True, "allowed": False, "decision": "off_niche",
            "fit": 0.0, "pilar": None, "reason": f"semantic_guard_error: {exc}",
        }


def run(apply: bool = False) -> dict:
    from config.growth_experiment import participants

    db = _db()
    summary = {
        "apply": bool(apply),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "channels": {},
        "cancelled_videos": [],
        "cancelled_slots": [],
        "cancelled_shorts": [],
        "cancelled_short_slots": [],
        "skipped": {"no_topic": 0, "protected": 0, "on_niche": 0},
    }
    slugs = list(participants())

    with db._connect() as conn:
        conn.row_factory = sqlite3.Row
        ch_rows = conn.execute(
            f"SELECT id, slug FROM channels WHERE slug IN ({','.join('?' * len(slugs))})",
            slugs,
        ).fetchall()
        channels = [(int(r["id"]), str(r["slug"])) for r in ch_rows]

    for cid, slug in channels:
        ch_stat = {
            "videos_draft": 0, "slots_pending": 0, "shorts_pending": 0,
            "cancelled": 0,
        }
        summary["channels"][slug] = ch_stat
        # ── 1. Draft videos ──────────────────────────────────────────
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            drafts = conn.execute(
                "SELECT * FROM videos WHERE channel_id = ? AND status = 'draft'",
                (cid,),
            ).fetchall()
        for row in drafts:
            ch_stat["videos_draft"] += 1
            vid = int(_row_get(row, "id", 0) or 0)
            if _row_get(row, "status") in PROTECTED_VIDEO_STATUSES or _has_artifact(row, "video_path"):
                summary["skipped"]["protected"] += 1
                continue
            topic = _extract_topic_from_video(row)
            if not topic:
                summary["skipped"]["no_topic"] += 1
                continue
            ev = _evaluate(db, slug, topic)
            if not ev.get("applied") or ev.get("allowed"):
                summary["skipped"]["on_niche"] += 1
                continue
            reason = f"cancelado por nicho ({ev.get('decision')}): {ev.get('reason') or ''}"[:400]
            entry = {
                "channel": slug, "video_id": vid, "topic": topic[:120],
                "decision": ev.get("decision"), "fit": ev.get("fit"),
                "pilar": ev.get("pilar"), "reason": ev.get("reason"),
                "cached": bool(ev.get("cached")),
            }
            summary["cancelled_videos"].append(entry)
            ch_stat["cancelled"] += 1
            if apply:
                with db._connect() as conn:
                    conn.execute(
                        """UPDATE videos
                           SET status='discarded', niche_decision='off_niche',
                               niche_fit_score=?, niche_stretch=0,
                               niche_pilar=?, error_message=?
                           WHERE id = ? AND status = 'draft'
                             AND COALESCE(video_path, '') = ''
                             AND COALESCE(yt_video_id, '') = ''""",
                        (
                            float(ev.get("fit") or 0.0),
                            str(ev.get("pilar") or "")[:120],
                            reason, vid,
                        ),
                    )
                    conn.execute(
                        """UPDATE planned_slots SET status='cancelled'
                           WHERE video_id = ? AND status = 'pending'""",
                        (vid,),
                    )
                    conn.commit()

        # ── 2. Pending long-form slots linked to draft videos ───────
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            slots = conn.execute(
                """SELECT ps.id AS slot_id, ps.video_id, v.*
                   FROM planned_slots ps
                   JOIN videos v ON v.id = ps.video_id
                   WHERE ps.channel_id = ? AND ps.status = 'pending'""",
                (cid,),
            ).fetchall()
        for row in slots:
            ch_stat["slots_pending"] += 1
            slot_id = int(_row_get(row, "slot_id", 0) or 0)
            vid = int(_row_get(row, "video_id", 0) or 0)
            vstatus = str(_row_get(row, "status", "") or "")
            if vstatus != "draft" or _has_artifact(row, "video_path"):
                summary["skipped"]["protected"] += 1
                continue
            topic = _extract_topic_from_video(row)
            if not topic:
                summary["skipped"]["no_topic"] += 1
                continue
            ev = _evaluate(db, slug, topic)
            if not ev.get("applied") or ev.get("allowed"):
                summary["skipped"]["on_niche"] += 1
                continue
            reason = f"slot cancelado por nicho ({ev.get('decision')}): {ev.get('reason') or ''}"[:400]
            summary["cancelled_slots"].append({
                "channel": slug, "slot_id": slot_id, "video_id": vid,
                "topic": topic[:120], "decision": ev.get("decision"),
                "fit": ev.get("fit"), "reason": ev.get("reason"),
                "cached": bool(ev.get("cached")),
            })
            ch_stat["cancelled"] += 1
            if apply:
                with db._connect() as conn:
                    conn.execute(
                        "UPDATE planned_slots SET status='cancelled' "
                        "WHERE id = ? AND status = 'pending'",
                        (slot_id,),
                    )
                    conn.commit()

        # ── 3. Shorts pending/draft (sin archivo ni youtube_id) ─────
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            shorts_rows = conn.execute(
                """SELECT * FROM shorts
                   WHERE channel_id = ? AND status IN ('pending','draft')""",
                (cid,),
            ).fetchall()
        for row in shorts_rows:
            ch_stat["shorts_pending"] += 1
            sid = int(_row_get(row, "id", 0) or 0)
            if _row_get(row, "status") in PROTECTED_VIDEO_STATUSES or _has_artifact(row, "file_path"):
                summary["skipped"]["protected"] += 1
                continue
            topic = _extract_topic_from_short(row)
            if not topic:
                summary["skipped"]["no_topic"] += 1
                continue
            ev = _evaluate(db, slug, topic)
            if not ev.get("applied") or ev.get("allowed"):
                summary["skipped"]["on_niche"] += 1
                continue
            reason = f"short cancelado por nicho ({ev.get('decision')}): {ev.get('reason') or ''}"[:400]
            summary["cancelled_shorts"].append({
                "channel": slug, "short_id": sid, "topic": topic[:120],
                "decision": ev.get("decision"), "fit": ev.get("fit"),
                "reason": ev.get("reason"), "cached": bool(ev.get("cached")),
            })
            ch_stat["cancelled"] += 1
            if apply:
                with db._connect() as conn:
                    conn.execute(
                        """UPDATE shorts
                           SET status='cancelled', niche_decision='off_niche',
                               niche_fit_score=?, niche_stretch=0,
                               niche_pilar=?, error_message=?
                           WHERE id = ? AND status IN ('pending','draft')
                             AND COALESCE(file_path, '') = ''
                             AND COALESCE(youtube_id, '') = ''""",
                        (
                            float(ev.get("fit") or 0.0),
                            str(ev.get("pilar") or "")[:120],
                            reason, sid,
                        ),
                    )
                    conn.execute(
                        """UPDATE shorts_planned_slots SET status='cancelled'
                           WHERE short_id = ? AND status = 'pending'""",
                        (sid,),
                    )
                    conn.commit()

        # ── 4. Pending short slots linked to draft/pending shorts ──
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            sps = conn.execute(
                """SELECT sps.id AS slot_id, sps.short_id, s.*
                   FROM shorts_planned_slots sps
                   JOIN shorts s ON s.id = sps.short_id
                   WHERE sps.channel_id = ? AND sps.status = 'pending'""",
                (cid,),
            ).fetchall()
        for row in sps:
            slot_id = int(_row_get(row, "slot_id", 0) or 0)
            sid = int(_row_get(row, "short_id", 0) or 0)
            sstatus = str(_row_get(row, "status", "") or "")
            if sstatus not in ("pending", "draft") or _has_artifact(row, "file_path"):
                summary["skipped"]["protected"] += 1
                continue
            topic = _extract_topic_from_short(row)
            if not topic:
                summary["skipped"]["no_topic"] += 1
                continue
            ev = _evaluate(db, slug, topic)
            if not ev.get("applied") or ev.get("allowed"):
                summary["skipped"]["on_niche"] += 1
                continue
            reason = f"slot short cancelado por nicho ({ev.get('decision')}): {ev.get('reason') or ''}"[:400]
            summary["cancelled_short_slots"].append({
                "channel": slug, "slot_id": slot_id, "short_id": sid,
                "topic": topic[:120], "decision": ev.get("decision"),
                "fit": ev.get("fit"), "reason": ev.get("reason"),
                "cached": bool(ev.get("cached")),
            })
            ch_stat["cancelled"] += 1
            if apply:
                with db._connect() as conn:
                    conn.execute(
                        "UPDATE shorts_planned_slots SET status='cancelled' "
                        "WHERE id = ? AND status = 'pending'",
                        (slot_id,),
                    )
                    conn.commit()

    if apply:
        try:
            db.set_system_state(AUDIT_KEY, json.dumps(summary, ensure_ascii=False))
        except Exception:
            pass
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Purga planificación off-niche (canal2-5). Dry-run por defecto."
    )
    ap.add_argument("--apply", action="store_true", help="Aplica los cambios")
    ap.add_argument("--dry-run", action="store_true", help="Fuerza dry-run")
    args = ap.parse_args(argv)
    apply = bool(args.apply and not args.dry_run)
    summary = run(apply=apply)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    if not apply:
        print("\n(dry-run: no se ha escrito nada; usa --apply para aplicar)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
