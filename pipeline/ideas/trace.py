"""Trazabilidad idea → guion → vídeo (y vuelta).

``trace_video(video_id)`` / ``trace_script(script_id)`` devuelven el linaje
completo: vídeo → guion → raw_content → idea (score, motivos, evidencia,
historial) → ítems de origen → runs. Funciona aunque el vídeo no venga de una
idea (devuelve la rama ordinaria: raw_content/source).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional


def _cols(conn, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')")}
    except sqlite3.Error:
        return set()


def _row(conn, table: str, row_id: int) -> Optional[dict]:
    try:
        r = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
    except sqlite3.Error:
        return None
    return dict(r) if r else None


def trace_script(db_path: str, script_id: int) -> dict:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        script = _row(conn, "scripts", script_id)
        if not script:
            return {"found": False, "script_id": script_id}
        raw_id = script.get("raw_content_id")
        raw = _row(conn, "raw_content", raw_id) if raw_id else None
        idea_id = (raw or {}).get("idea_id")
        video = None
        vcols = _cols(conn, "videos")
        if "script_id" in vcols:
            r = conn.execute("SELECT * FROM videos WHERE script_id=? ORDER BY id DESC LIMIT 1",
                             (script_id,)).fetchone()
            if r:
                video = dict(r)
        result: dict[str, Any] = {
            "found": True,
            "script": {k: script.get(k) for k in ("id", "canal", "titulo_selected",
                                                  "raw_content_id", "created_at")},
            "raw_content": ({k: raw.get(k) for k in ("id", "source", "url", "title", "idea_id")}
                            if raw else None),
            "video": ({k: video.get(k) for k in ("id", "title", "status", "yt_video_id",
                                                 "created_at") if k in video} if video else None),
            "origin": _origin(conn, raw, idea_id),
        }
        return result
    finally:
        conn.close()


def trace_video(db_path: str, video_id: int) -> dict:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        video = _row(conn, "videos", video_id)
        if not video:
            return {"found": False, "video_id": video_id}
        script_id = video.get("script_id")
        if script_id:
            out = trace_script(db_path, int(script_id))
            out["video"] = {k: video.get(k) for k in ("id", "title", "status", "yt_video_id")}
            return out
        return {"found": True, "video": {k: video.get(k) for k in ("id", "title", "status")},
                "script": None, "raw_content": None, "origin": {"kind": "unknown"}}
    finally:
        conn.close()


def _origin(conn, raw: Optional[dict], idea_id: Optional[int]) -> dict:
    if not raw:
        return {"kind": "none"}
    if not idea_id:
        return {"kind": "source", "source": raw.get("source")}
    idea = _row(conn, "idea_candidates", int(idea_id))
    if not idea:
        return {"kind": "idea_missing", "idea_id": idea_id}
    items = conn.execute(
        """SELECT i.id, i.source_key, i.title, i.canonical_url, i.metrics_json,
                  l.contribution
           FROM idea_source_links l JOIN source_items i ON i.id = l.source_item_id
           WHERE l.idea_id=?""", (idea_id,)).fetchall()
    runs = conn.execute(
        """SELECT run_id, source_key, target_key, status, new_count, started_at
           FROM source_runs WHERE run_id IN (
             SELECT DISTINCT source_run_id FROM source_items i
             JOIN idea_source_links l ON l.source_item_id = i.id WHERE l.idea_id=?)
           ORDER BY started_at DESC LIMIT 10""", (idea_id,)).fetchall()
    hist = conn.execute(
        "SELECT from_state, to_state, reason, created_at FROM idea_state_history "
        "WHERE idea_id=? ORDER BY id", (idea_id,)).fetchall()
    return {
        "kind": "idea",
        "idea": {k: idea.get(k) for k in ("id", "channel_id", "title", "status",
                                          "score", "score_version", "kind",
                                          "raw_content_id", "script_id", "video_id")},
        "explanation": _json(idea.get("explanation_json")),
        "dossier": _json(idea.get("dossier_json")),
        "sources": [{"item_id": r["id"], "source_key": r["source_key"], "title": r["title"],
                     "url": r["canonical_url"], "contribution": r["contribution"],
                     "metrics": _json(r["metrics_json"])} for r in items],
        "runs": [dict(r) for r in runs],
        "history": [dict(r) for r in hist],
    }


def _json(raw):
    try:
        return json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
