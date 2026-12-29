"""Selector y puente banco de ideas → pipeline de guiones existente.

- Una idea READY se materializa como fila de ``raw_content`` con
  ``source='idea:<proveedor>'``, el dossier propio en ``text`` y ``idea_id``.
  Así ``script_generator``, ``mark_content_used`` y la provenance existentes
  siguen funcionando sin falsificar que la idea viene de Reddit.
- Reserva atómica por ``UPDATE ... WHERE status='READY'`` (un solo worker gana).
  Lease con TTL; las reservas vencidas se devuelven a READY.
- Modo del motor: ``off`` / ``shadow`` / ``canary`` / ``on`` (IDEA_ENGINE_MODE).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from pipeline.ideas.store import IdeaStore

logger = logging.getLogger(__name__)


def engine_mode() -> str:
    mode = (os.getenv("IDEA_ENGINE_MODE") or "").strip().lower()
    if not mode:
        try:
            from config.defaults import IDEA_ENGINE_MODE as mode
        except Exception:  # noqa: BLE001
            mode = "on"
    return (mode or "on").lower()


def mode_allows_channel(slug: str, cfg) -> bool:
    mode = engine_mode()
    if mode in ("off", "0", "false", "shadow"):
        return False
    if mode == "canary":
        return bool(getattr(cfg, "IDEA_CANARY", False))
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _future_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ready_ideas(store: IdeaStore, channel_id: int, limit: int = 5) -> list[dict]:
    now = _now_iso()
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM idea_candidates
               WHERE channel_id=? AND status='READY'
                 AND (expiry_at IS NULL OR expiry_at > ?)
               ORDER BY score DESC, id ASC LIMIT ?""", (channel_id, now, limit)).fetchall()
    return [dict(r) for r in rows]


def _dossier_text(idea: dict) -> str:
    """Dossier editorial en español que recibe el generador de guion.

    Es material PROPIO del motor (resumen + evidencia + afirmaciones a no
    afirmar), no el texto de la fuente. El generador nunca debe narrar como
    hechos las afirmaciones de ``claims_not_verified``.
    """
    try:
        dossier = json.loads(idea.get("dossier_json") or "{}")
    except ValueError:
        dossier = {}
    title = idea.get("title") or ""
    summary = idea.get("summary") or dossier.get("summary") or ""
    angle = dossier.get("editorial_angle") or idea.get("angle") or ""
    question = dossier.get("central_question") or idea.get("premise") or ""
    lines = [title, "", f"Pregunta central: {question}", f"Enfoque editorial: {angle}",
             f"Resumen: {summary}"]
    evidence = dossier.get("evidence") or []
    extract = dossier.get("evidence_extract")
    if extract:
        lines += ["", "Evidencia (resumen de referencia):", str(extract)[:900]]
    for ev in evidence[:3]:
        lines.append(f"Fuente: {ev.get('publisher')} — {ev.get('url')}")
    claims = dossier.get("claims_not_verified") or []
    if claims:
        lines += ["", "Afirmaciones SIN verificar (no afirmar como hechas):"]
        lines += [f"- {c}" for c in claims[:8]]
    lines += [
        "",
        "Notas: idea propia del motor de fuentes. Escribe el guion en español y en "
        "estilo original; apóyate en la evidencia y no presentes como ciertas las "
        "afirmaciones no verificadas.",
    ]
    return "\n".join(lines).strip()


def materialize_idea(store: IdeaStore, idea: dict, canal: str) -> Optional[int]:
    """Inserta (o reutiliza) la fila raw_content de la idea. Devuelve raw_content_id."""
    if idea.get("raw_content_id"):
        return int(idea["raw_content_id"])
    from database.db import Database
    db = Database(store.db_path)
    source_key = idea.get("source_key") or "engine"
    url = f"idea://{idea['id']}"
    row_id = db.insert_raw_content(
        source=f"idea:{source_key}", url=url, title=idea.get("title") or "idea",
        text=_dossier_text(idea), subreddit=None, score=float(idea.get("score") or 0),
        canal=canal,
    )
    if row_id is None:
        with store.connect() as conn:
            r = conn.execute("SELECT id FROM raw_content WHERE url=? AND canal=?",
                             (url, canal)).fetchone()
        row_id = r["id"] if r else None
    if row_id:
        with store.connect() as conn:
            conn.execute("UPDATE idea_candidates SET raw_content_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (row_id, idea["id"]))
            try:
                conn.execute("UPDATE raw_content SET idea_id=? WHERE id=?", (idea["id"], row_id))
            except sqlite3.OperationalError:
                pass
    return row_id


def reject_idea(store: IdeaStore, idea_id: int, reason: str = "TOPIC_CONSUMED",
                detail: str = "") -> bool:
    """Rechaza una idea que el pipeline descartó (p.ej. tema ya consumido).

    Sin esto una idea READY rechazada por el dedup del pipeline seguía en READY
    y se volvía a ofrecer en cada pasada (bucle READY → rechazo → READY:
    «Sin guion: 5 candidatos rechazados (dedup=5)» en canal2, dic-2026).
    """
    if not idea_id:
        return False
    try:
        with store.connect() as conn:
            for from_state in ("READY", "RESERVED"):
                cur = conn.execute(
                    """UPDATE idea_candidates SET status='REJECTED', reject_reason=?,
                       reserved_job_id=NULL, lease_until=NULL,
                       updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status=?""",
                    (reason[:64], int(idea_id), from_state))
                if cur.rowcount > 0:
                    conn.execute(
                        "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) "
                        "VALUES (?,?,?,?)",
                        (int(idea_id), from_state, "REJECTED",
                         (reason + (f": {detail[:120]}" if detail else ""))[:200]))
                    return True
    except sqlite3.Error as exc:  # noqa: BLE001
        logger.debug("ideas selector: reject_idea falló: %s", exc)
    return False


def reject_used_ready_ideas(store: IdeaStore, channel_id: int | None = None) -> int:
    """READY cuyo raw_content ya está marcado used=1 → REJECTED (red de seguridad)."""
    rejected = 0
    try:
        q = """SELECT i.id FROM idea_candidates i
                 JOIN raw_content rc ON rc.id = i.raw_content_id
                WHERE i.status='READY' AND rc.used = 1"""
        args: list = []
        if channel_id is not None:
            q += " AND i.channel_id=?"
            args.append(int(channel_id))
        with store.connect() as conn:
            rows = conn.execute(q, args).fetchall()
        for r in rows:
            if reject_idea(store, r["id"], reason="TOPIC_CONSUMED", detail="raw_content used"):
                rejected += 1
    except sqlite3.Error as exc:  # noqa: BLE001
        logger.debug("ideas selector: reject_used_ready_ideas falló: %s", exc)
    return rejected


def idea_content_items(store: IdeaStore, channel_id: int, canal: str, limit: int = 5) -> list[dict]:
    """Ideas READY convertidas en filas de ``raw_content`` (formato content_item)."""
    try:
        reject_used_ready_ideas(store, channel_id)
    except Exception:  # noqa: BLE001
        pass
    items: list[dict] = []
    for idea in ready_ideas(store, channel_id, limit=limit):
        rid = materialize_idea(store, idea, canal)
        if not rid:
            continue
        # Si el raw_content ya se consumió (usado por otro guion), la idea no
        # debe volver a ofrecerse: se rechaza y se sigue.
        try:
            with store.connect() as conn:
                r = conn.execute("SELECT used FROM raw_content WHERE id=?", (rid,)).fetchone()
            if r and r["used"]:
                reject_idea(store, idea["id"], reason="TOPIC_CONSUMED",
                            detail="raw_content used")
                continue
        except sqlite3.Error:
            pass
        items.append({
            "id": rid, "source": f"idea:{idea.get('source_key') or 'engine'}",
            "url": f"idea://{idea['id']}", "title": idea.get("title") or "",
            "text": _dossier_text(idea), "score": float(idea.get("score") or 0),
            "subreddit": None, "canal": canal, "idea_id": idea["id"],
            "idea_score": float(idea.get("score") or 0), "kind": idea.get("kind"),
        })
    return items


def try_reserve(store: IdeaStore, idea_id: int, job_id: str, ttl_seconds: float = 7200.0) -> bool:
    """Reserva atómica: solo un consumidor gana la idea."""
    now = _now_iso()
    lease = _future_iso(ttl_seconds)
    with store.connect() as conn:
        cur = conn.execute(
            """UPDATE idea_candidates
               SET status='RESERVED', reserved_job_id=?, lease_until=?, reserved_at=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status='READY'
                 AND (expiry_at IS NULL OR expiry_at > ?)""",
            (job_id, lease, now, idea_id, now))
        if cur.rowcount > 0:
            conn.execute(
                "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                (idea_id, "READY", "RESERVED", f"job={job_id}"))
            return True
    return False


def release(store: IdeaStore, idea_id: int, reason: str = "released") -> bool:
    with store.connect() as conn:
        cur = conn.execute(
            """UPDATE idea_candidates SET status='READY', reserved_job_id=NULL, lease_until=NULL,
               updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='RESERVED'""", (idea_id,))
        if cur.rowcount > 0:
            conn.execute(
                "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                (idea_id, "RESERVED", "READY", reason))
            return True
    return False


def consume(store: IdeaStore, idea_id: int, *, script_id: Optional[int] = None,
            video_id: Optional[int] = None, status: str = "SCRIPT_CREATED") -> bool:
    with store.connect() as conn:
        cur = conn.execute(
            """UPDATE idea_candidates SET status=?, script_id=COALESCE(?, script_id),
               video_id=COALESCE(?, video_id), updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status IN ('RESERVED','SCRIPT_PENDING','READY')""",
            (status, script_id, video_id, idea_id))
        if cur.rowcount > 0:
            conn.execute(
                "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                (idea_id, "RESERVED", status, "scripted"))
            return True
    return False


def recover_expired_leases(store: IdeaStore) -> int:
    """Reservas vencidas → READY (nunca duplica guion: solo si no hay script_id)."""
    now = _now_iso()
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT id FROM idea_candidates
               WHERE status='RESERVED' AND lease_until IS NOT NULL AND lease_until < ?
                 AND script_id IS NULL""", (now,)).fetchall()
        recovered = 0
        for r in rows:
            cur = conn.execute(
                """UPDATE idea_candidates SET status='READY', reserved_job_id=NULL,
                   lease_until=NULL, updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='RESERVED'""", (r["id"],))
            if cur.rowcount > 0:
                conn.execute(
                    "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                    (r["id"], "RESERVED", "READY", "lease_expired"))
                recovered += 1
    return recovered


def mark_idea_consumed_for_content(store: IdeaStore, raw_content_id: Optional[int],
                                   script_id: Optional[int] = None) -> bool:
    """Cuando el pipeline marca un raw_content como usado, actualiza la idea."""
    if not raw_content_id:
        return False
    with store.connect() as conn:
        row = conn.execute("SELECT idea_id FROM raw_content WHERE id=?", (raw_content_id,)).fetchone()
        if not row or not row["idea_id"]:
            return False
        idea_id = row["idea_id"]
    return consume(store, idea_id, script_id=script_id)


def release_idea_for_content(store: IdeaStore, raw_content_id: Optional[int], reason: str = "script_failed") -> bool:
    if not raw_content_id:
        return False
    with store.connect() as conn:
        row = conn.execute("SELECT idea_id FROM raw_content WHERE id=?", (raw_content_id,)).fetchone()
        if not row or not row["idea_id"]:
            return False
        idea_id = row["idea_id"]
    return release(store, idea_id, reason=reason)


def reserve_stats(store: IdeaStore, channel_id: int) -> dict:
    """Cobertura aproximada de la reserva para el panel."""
    now = _now_iso()
    with store.connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n,
                      SUM(CASE WHEN kind='evergreen' THEN 1 ELSE 0 END) AS ev,
                      SUM(CASE WHEN kind='trending' THEN 1 ELSE 0 END) AS tr
               FROM idea_candidates
               WHERE channel_id=? AND status='READY' AND (expiry_at IS NULL OR expiry_at > ?)""",
            (channel_id, now)).fetchone()
    return {"ready": int(row["n"] or 0), "evergreen": int(row["ev"] or 0),
            "trending": int(row["tr"] or 0)}
