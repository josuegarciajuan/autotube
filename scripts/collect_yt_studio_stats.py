#!/usr/bin/env python3
"""Lee a mano las horas YPP reales y suscriptores desde YouTube Studio.

Uso:
    python3 scripts/collect_yt_studio_stats.py --canal canal2            # dry-run (sin escribir)
    python3 scripts/collect_yt_studio_stats.py --canal canal2 --apply    # persiste
    python3 scripts/collect_yt_studio_stats.py                           # canal2-5, dry-run
    python3 scripts/collect_yt_studio_stats.py --apply                   # canal2-5, persiste

Por defecto es **dry-run de solo lectura**: abre Studio con el perfil de la
cuenta Google del canal y muestra el resultado sin escribir en la BD ni en el
estado del experimento. Con ``--apply`` guarda ``system_state['studio_stats_<slug>']``,
actualiza el snapshot de suscriptores y registra las horas YPP en el
experimento (solo canales participantes canal2-5).

No ejecuta recolección automática ni consume cuota de Data/Analytics API.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _db():
    import os
    from config.settings import DATABASE_PATH
    from database.db_extended import ExtendedDatabase

    path = os.getenv("DATABASE_PATH", str(DATABASE_PATH))
    return ExtendedDatabase(str(path))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lectura manual de YouTube Studio (horas YPP + suscriptores).")
    ap.add_argument("--canal", help="slug del canal (p. ej. canal2); por defecto canal2-5")
    ap.add_argument("--apply", action="store_true", help="persiste el resultado (sin esto: dry-run)")
    ap.add_argument("--timeout", type=float, default=None, help="timeout por canal en segundos")
    args = ap.parse_args(argv)

    from config import growth_experiment as ge
    from pipeline.yt_studio_stats import collect_channel_studio_stats, get_stored_studio_stats

    db = _db()
    slugs = [args.canal.strip()] if args.canal else list(ge.participants())
    dry_run = not args.apply

    out = {"dry_run": dry_run, "channels": {}}
    for slug in slugs:
        if dry_run:
            res = collect_channel_studio_stats(
                db, slug=slug, timeout_s=args.timeout, dry_run=True
            )
        else:
            res = collect_channel_studio_stats(
                db, slug=slug, timeout_s=args.timeout, dry_run=False
            )
        out["channels"][slug] = {
            "available": res.get("available"),
            "hours": res.get("hours"),
            "subscribers": res.get("subscribers"),
            "checked_at": res.get("checked_at"),
            "source": res.get("source"),
            "stale": res.get("stale"),
            "reason": res.get("reason"),
            "url": res.get("url"),
            "delegated": res.get("delegated"),
        }
        if not dry_run:
            out.setdefault("stored", {})[slug] = get_stored_studio_stats(db, slug)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
