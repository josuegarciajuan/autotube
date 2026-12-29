#!/usr/bin/env python3
"""CLI operativa del motor multifuente de ideas.

Uso (equivale a los comandos ``sources`` / ``ideas`` del spec):

    python3 scripts/ideas_cli.py sources catalog            # sincroniza catálogo a la DB
    python3 scripts/ideas_cli.py sources list               # proveedores y targets
    python3 scripts/ideas_cli.py sources status             # salud + último run + cooldown
    python3 scripts/ideas_cli.py sources probe <provider> [target]
    python3 scripts/ideas_cli.py sources enable <provider> <target>
    python3 scripts/ideas_cli.py sources disable <provider> <target>
    python3 scripts/ideas_cli.py sources pause <provider> [target]
    python3 scripts/ideas_cli.py sources run [--source S] [--target T] [--dry-run] [--force]
    python3 scripts/ideas_cli.py sources inspect-run <run_id>
    python3 scripts/ideas_cli.py ideas list --channel <slug> [--state READY]
    python3 scripts/ideas_cli.py ideas explain <idea-id>
    python3 scripts/ideas_cli.py ideas generate --channel <slug>
    python3 scripts/ideas_cli.py ideas reserve --channel <slug> [--dry-run]
    python3 scripts/ideas_cli.py ideas status               # cobertura por canal

``probe`` y ``run`` hacen peticiones externas REALES (bajo presupuesto: un
target y un lote por defecto). ``--dry-run`` en ``sources run`` no hace red ni
escribe; en ``ideas reserve`` no reserva de verdad.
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


def _store():
    from pipeline.ideas.store import IdeaStore
    return IdeaStore()


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def cmd_catalog(args) -> None:
    from config.ideas_catalog import ensure_catalog
    _print(ensure_catalog(_store()))


def cmd_list(args) -> None:
    from config.ideas_catalog import PROVIDERS
    store = _store()
    targets = store.list_targets(source_key=args.source)
    with store.connect() as conn:
        provs = [dict(r) for r in conn.execute("SELECT source_key, enabled, priority, access_policy, "
                                               "connector_version FROM source_providers ORDER BY priority")]
    _print({"providers": provs or list(PROVIDERS), "targets": [
        {"source_key": t["source_key"], "target_key": t["target_key"], "enabled": t["enabled"],
         "status": t["status"], "label": t["label"], "interval_minutes": t["interval_minutes"]}
        for t in targets]})


def cmd_status(args) -> None:
    store = _store()
    _print({"health": store.list_health(), "recent_runs": store.recent_runs(limit=args.limit)})


def cmd_probe(args) -> None:
    from pipeline.ideas import contract
    store = _store()
    targets = [t for t in store.list_targets(source_key=args.provider, enabled_only=False)
               if not args.target or t["target_key"] == args.target]
    if not targets:
        _print({"ok": False, "error": "target no encontrado en el catálogo (ejecuta sources catalog)"})
        sys.exit(2)
    out = []
    for t in targets[: (1 if args.target else 3)]:
        ctx = contract.SourceContext(
            source_key=t["source_key"], target_key=t["target_key"],
            params={**(t.get("params") or {}), "target_key": t["target_key"]},
            languages=[t.get("language") or "es"], countries=[t.get("country")] if t.get("country") else [],
            limit=min(int(t.get("max_items") or 5), 5), max_requests=2,
            deadline_ts=__import__("time").time() + 60,
        )
        from pipeline.ideas.engine import _make_http  # noqa: PLC0415
        connector = contract.get_connector(t["source_key"], http=_make_http(store, t), context=ctx)
        res = connector.probe(ctx)
        out.append({"source_key": t["source_key"], "target_key": t["target_key"],
                    "ok": res.ok, "status": res.status, "message": res.message, "details": res.details})
        if res.ok:
            store.set_health(t["source_key"], t["target_key"], status=contract.HEALTHY, ok=True,
                             useful=bool((res.details or {}).get("items")))
    _print(out)


def cmd_set_enabled(args, enabled: bool) -> None:
    store = _store()
    with store.connect() as conn:
        cur = conn.execute(
            "UPDATE source_targets SET enabled=?, updated_at=CURRENT_TIMESTAMP WHERE source_key=? AND target_key=?",
            (int(enabled), args.provider, args.target))
        if cur.rowcount == 0:
            _print({"ok": False, "error": "target no encontrado"})
            sys.exit(2)
    _print({"ok": True, "source_key": args.provider, "target_key": args.target, "enabled": enabled})


def cmd_pause(args) -> None:
    store = _store()
    with store.connect() as conn:
        q = "UPDATE source_targets SET enabled=0, suspend_reason=? WHERE source_key=?"
        p = [args.reason or "paused_by_operator", args.provider]
        if args.target:
            q += " AND target_key=?"
            p.append(args.target)
        cur = conn.execute(q, p)
    _print({"ok": True, "paused": cur.rowcount})


def cmd_run(args) -> None:
    from pipeline.ideas.worker import run_once
    res = run_once(force=args.force, dry_run=args.dry_run, source_key=args.source, target_key=args.target)
    _print(res)


def cmd_inspect_run(args) -> None:
    run = _store().get_run(args.run_id)
    _print(run or {"error": "run no encontrado"})


def cmd_ideas_list(args) -> None:
    store = _store()
    channel_id = _channel_id(args.channel)
    ideas = store.list_ideas(channel_id=channel_id, status=args.state, limit=args.limit)
    _print([{k: i[k] for k in ("id", "channel_id", "title", "status", "score", "kind",
                               "source_key", "expiry_at", "reject_reason")} for i in ideas])


def cmd_ideas_explain(args) -> None:
    store = _store()
    idea = store.get_idea(int(args.idea_id))
    if not idea:
        _print({"error": "idea no encontrada"})
        sys.exit(2)
    links = store.idea_links(int(args.idea_id))
    with store.connect() as conn:
        hist = [dict(r) for r in conn.execute(
            "SELECT from_state, to_state, reason, created_at FROM idea_state_history WHERE idea_id=? ORDER BY id",
            (idea["id"],))]
    _print({
        "idea": {k: idea[k] for k in ("id", "channel_id", "title", "angle", "summary", "status",
                                      "score", "score_version", "score_coverage", "kind",
                                      "reject_reason", "expiry_at", "reserved_job_id",
                                      "raw_content_id", "script_id", "video_id")},
        "explanation": json.loads(idea.get("explanation_json") or "{}"),
        "features": json.loads(idea.get("features_json") or "{}"),
        "sources": [{"item_id": l["id"], "source_key": l["source_key"], "contribution": l["contribution"],
                     "title": l["title"], "url": l["canonical_url"], "metrics": json.loads(l["metrics_json"] or "{}")}
                    for l in links],
        "history": hist,
    })


def cmd_ideas_generate(args) -> None:
    from pipeline.ideas.engine import generate_ideas
    slugs = [args.channel] if args.channel else None
    _print(generate_ideas(_store(), channel_slugs=slugs, dry_run=args.dry_run))


def cmd_ideas_reserve(args) -> None:
    from pipeline.ideas import selector
    store = _store()
    cid = _channel_id(args.channel)
    ready = selector.ready_ideas(store, cid, limit=5)
    if not ready:
        _print({"reserved": None, "reason": "sin ideas READY"})
        return
    best = ready[0]
    if args.dry_run:
        _print({"dry_run": True, "would_reserve": best["id"], "title": best["title"],
                "score": best["score"]})
        return
    ok = selector.try_reserve(store, best["id"], job_id=os.getenv("IDEAS_JOB_ID", "cli"))
    _print({"reserved": best["id"] if ok else None, "ok": ok, "title": best["title"]})


def cmd_ideas_status(args) -> None:
    from pipeline.ideas import selector
    from database.db_extended import ExtendedDatabase
    store = _store()
    db = ExtendedDatabase(store.db_path)
    out = []
    for ch in db.get_channels(active_only=True) or []:
        slug = ch.get("slug") if isinstance(ch, dict) else ch[0]
        cid = ch.get("id") if isinstance(ch, dict) else ch[1]
        if not slug or slug == "test":
            continue
        st = selector.reserve_stats(store, cid)
        out.append({"channel_id": cid, "slug": slug, **st, "mode": selector.engine_mode()})
    _print(out)


def cmd_ideas_trace(args) -> None:
    from pipeline.ideas import trace as _trace
    store = _store()
    if args.video:
        out = _trace.trace_video(store.db_path, int(args.video))
    elif args.script:
        out = _trace.trace_script(store.db_path, int(args.script))
    else:
        _print({"error": "indica --video o --script"})
        sys.exit(2)
    _print(out)


def cmd_ideas_recheck(args) -> None:
    """Reevalúa el banco (filtro de nicho estricto + IA/evidencia) sin captar."""
    from pipeline.ideas.engine import generate_ideas
    from pipeline.ideas import evaluate as _eval
    store = _store()
    slugs = [args.channel] if args.channel else None
    stats = generate_ideas(store, channel_slugs=slugs, evaluate=not args.no_llm)
    _print(stats)


def cmd_ideas_recheck_dedup(args) -> None:
    """Revisa las READY contra el dedup semántico del pipeline (dry-run por defecto).

    Las que el pipeline rechazaría por tema ya consumido pasan a REJECTED
    (TOPIC_CONSUMED). Sin --apply solo informa.
    """
    from pipeline.ideas import selector as sel
    from pipeline.ideas.store import IdeaStore
    store = _store()
    cid = _channel_id(args.channel) if args.channel else None
    with store.connect() as conn:
        q = ("SELECT i.id, i.channel_id, i.title, c.slug FROM idea_candidates i "
             "LEFT JOIN channels c ON c.id = i.channel_id WHERE i.status='READY'")
        params: list = []
        if cid is not None:
            q += " AND i.channel_id=?"
            params.append(cid)
        rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    from config.config_bridge import get_channel_config
    from database.db_extended import ExtendedDatabase
    dbx = ExtendedDatabase(store.db_path)
    dups: list[dict] = []
    for r in rows:
        slug = r.get("slug")
        if not slug:
            continue
        try:
            cfg = get_channel_config(slug)
            is_dup, match = dbx.is_topic_consumed_semantic(
                int(r["channel_id"]), r.get("title") or "", config=cfg,
                cross_channel=True)
        except Exception as exc:  # noqa: BLE001
            print(f"recheck-dedup idea {r['id']}: {exc}", file=sys.stderr)
            continue
        if is_dup:
            dups.append({"idea_id": r["id"], "channel": slug,
                         "title": (r.get("title") or "")[:80], "match": match})
    if args.apply:
        for d in dups:
            sel.reject_idea(store, d["idea_id"], reason="TOPIC_CONSUMED",
                            detail=str(d.get("match") or ""))
    _print({"checked": len(rows), "duplicates": len(dups),
            "applied": bool(args.apply), "items": dups[:50]})


def _channel_id(slug: str | None):
    if not slug:
        return None
    from database.db_extended import ExtendedDatabase
    ch = ExtendedDatabase().get_channel_by_slug(slug)
    if not ch:
        _print({"error": f"canal desconocido: {slug}"})
        sys.exit(2)
    return ch["id"] if isinstance(ch, dict) else ch[0]


def main() -> None:
    p = argparse.ArgumentParser(description="Motor multifuente de ideas — CLI operativa")
    sub = p.add_subparsers(dest="group", required=True)

    s = sub.add_parser("sources")
    ss = s.add_subparsers(dest="cmd", required=True)
    ss.add_parser("catalog").set_defaults(func=cmd_catalog)
    sp = ss.add_parser("list"); sp.add_argument("--source"); sp.set_defaults(func=cmd_list)
    sp = ss.add_parser("status"); sp.add_argument("--limit", type=int, default=20); sp.set_defaults(func=cmd_status)
    sp = ss.add_parser("probe"); sp.add_argument("provider"); sp.add_argument("target", nargs="?"); sp.set_defaults(func=cmd_probe)
    sp = ss.add_parser("enable"); sp.add_argument("provider"); sp.add_argument("target")
    sp.set_defaults(func=lambda a: cmd_set_enabled(a, True))
    sp = ss.add_parser("disable"); sp.add_argument("provider"); sp.add_argument("target")
    sp.set_defaults(func=lambda a: cmd_set_enabled(a, False))
    sp = ss.add_parser("pause"); sp.add_argument("provider"); sp.add_argument("target", nargs="?")
    sp.add_argument("--reason"); sp.set_defaults(func=cmd_pause)
    sp = ss.add_parser("run"); sp.add_argument("--source"); sp.add_argument("--target")
    sp.add_argument("--dry-run", action="store_true"); sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_run)
    sp = ss.add_parser("inspect-run"); sp.add_argument("run_id"); sp.set_defaults(func=cmd_inspect_run)

    i = sub.add_parser("ideas")
    ii = i.add_subparsers(dest="cmd", required=True)
    ip = ii.add_parser("list"); ip.add_argument("--channel"); ip.add_argument("--state")
    ip.add_argument("--limit", type=int, default=50); ip.set_defaults(func=cmd_ideas_list)
    ip = ii.add_parser("explain"); ip.add_argument("idea_id"); ip.set_defaults(func=cmd_ideas_explain)
    ip = ii.add_parser("generate"); ip.add_argument("--channel"); ip.add_argument("--dry-run", action="store_true")
    ip.set_defaults(func=cmd_ideas_generate)
    ip = ii.add_parser("reserve"); ip.add_argument("--channel", required=True); ip.add_argument("--dry-run", action="store_true")
    ip.set_defaults(func=cmd_ideas_reserve)
    ip = ii.add_parser("status"); ip.set_defaults(func=cmd_ideas_status)
    ip = ii.add_parser("trace"); ip.add_argument("--video", type=int); ip.add_argument("--script", type=int)
    ip.set_defaults(func=cmd_ideas_trace)
    ip = ii.add_parser("recheck"); ip.add_argument("--channel"); ip.add_argument("--no-llm", action="store_true")
    ip.set_defaults(func=cmd_ideas_recheck)
    ip = ii.add_parser("recheck-dedup"); ip.add_argument("--channel"); ip.add_argument("--apply", action="store_true")
    ip.set_defaults(func=cmd_ideas_recheck_dedup)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
