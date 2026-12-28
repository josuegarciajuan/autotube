#!/usr/bin/env python3
"""Prueba de extremo a extremo: selección de tema (idea READY) → guion real.

Ejecuta SOLO la fase ``phase_generate_script`` del orquestador real (misma
selección, ranking, niche-guard, dedup, content_safety, reserva de idea y
generación de guion con el LLM real). NO hace TTS, render ni subida.

Uso:
    python3 scripts/ideas_e2e_check.py --canal canal3
    python3 scripts/ideas_e2e_check.py --canal canal2 --idea-id 25

Devuelve JSON con: idea elegida (si la hubo), score, qué texto recibió el
generador, script generado, estado final de la idea, provenance y trace.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--canal", required=True)
    ap.add_argument("--idea-id", type=int, default=None,
                    help="Opcional: obliga a intentar esta idea (debe estar READY)")
    args = ap.parse_args()

    from pipeline.ideas.store import IdeaStore
    from pipeline.ideas import selector, trace as _trace

    store = IdeaStore()
    db_path = store.db_path
    ready_before = selector.ready_ideas(store, _cid(db_path, args.canal), limit=20)
    before_ids = [i["id"] for i in ready_before]
    if args.idea_id is not None and args.idea_id not in before_ids:
        print(json.dumps({"error": f"idea {args.idea_id} no está READY",
                          "ready_ids": before_ids}, ensure_ascii=False))
        sys.exit(2)

    from orchestrator import PipelineOrchestrator
    orch = PipelineOrchestrator(canal=args.canal, db_path=db_path)
    result = orch.phase_generate_script()

    report = {
        "canal": args.canal,
        "db": db_path,
        "ready_before": before_ids,
        "script_generated": bool(result),
        "selected_source": getattr(orch, "_last_selected_source", None),
        "script_failure_reason": getattr(orch, "_script_failure_reason", ""),
    }
    if result:
        script_id = result.get("id")
        report["script"] = {
            "id": script_id,
            "title": result.get("titulo") or (result.get("titulo_options") or [None])[0],
            "words": len((result.get("guion") or "").split()),
        }
        tr = _trace.trace_script(db_path, int(script_id)) if script_id else {}
        report["trace"] = tr
        # ¿qué idea se consumió?
        origin = (tr or {}).get("origin") or {}
        if origin.get("kind") == "idea":
            idea = origin.get("idea") or {}
            report["idea_selected"] = {
                "id": idea.get("id"), "title": idea.get("title"), "status": idea.get("status"),
                "score": idea.get("score"), "kind": idea.get("kind"),
            }
            report["dossier_text_received_by_generator"] = (
                tr.get("raw_content") or {}).get("title")
            report["contributing_sources"] = [
                {"source_key": s.get("source_key"), "title": s.get("title"),
                 "contribution": s.get("contribution")} for s in origin.get("sources", [])]
    # estado de las ideas READY implicadas
    report["ideas_status"] = [
        {"id": i["id"], "title": i.get("title"), "status": i.get("status"),
         "raw_content_id": i.get("raw_content_id"), "script_id": i.get("script_id")}
        for i in store.list_ideas(channel_id=_cid(db_path, args.canal), limit=30)
        if i["id"] in before_ids or (report.get("idea_selected") or {}).get("id") == i["id"]
    ]
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


def _cid(db_path: str, slug: str) -> int:
    from database.db_extended import ExtendedDatabase
    ch = ExtendedDatabase(db_path).get_channel_by_slug(slug)
    if not ch:
        print(json.dumps({"error": f"canal desconocido: {slug}"}))
        sys.exit(2)
    return ch["id"] if not isinstance(ch, dict) else ch["id"]


if __name__ == "__main__":
    main()
