#!/usr/bin/env python3
"""CLI de control del experimento ``growth-identidad-clusters-2026-12``.

Uso:
    python3 scripts/growth_experiment_control.py --status
    python3 scripts/growth_experiment_control.py --tick            # dry-run
    python3 scripts/growth_experiment_control.py --tick --apply    # escribe
    python3 scripts/growth_experiment_control.py --set-ypp canal2=12.5
    python3 scripts/growth_experiment_control.py --phase S4_S6     # / auto

Lee ``DATABASE_PATH`` del entorno (o el por defecto de settings).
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


def _db():
    from config.settings import DATABASE_PATH
    from database.db_extended import ExtendedDatabase

    path = os.getenv("DATABASE_PATH", str(DATABASE_PATH))
    return ExtendedDatabase(str(path))


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Control del experimento de crecimiento.")
    ap.add_argument("--status", action="store_true", help="estado (solo lectura)")
    ap.add_argument("--tick", action="store_true", help="ejecuta un ciclo (dry-run por defecto)")
    ap.add_argument("--apply", action="store_true", help="con --tick: escribe de verdad")
    ap.add_argument("--set-ypp", metavar="SLUG=HORAS", help="registra horas YPP")
    ap.add_argument("--phase", metavar="FASE", help="S1|S2_S3|S4_S6|S7_S8|auto")
    args = ap.parse_args(argv)

    from api.services import growth_controller

    db = _db()

    if args.set_ypp:
        try:
            slug, hours = args.set_ypp.split("=", 1)
            entry = growth_controller.set_ypp_hours(db, slug.strip(), float(hours))
        except ValueError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 2
        _print({"ypp": entry})
        return 0

    if args.phase is not None:
        state = growth_controller.load_state(db)
        phase = args.phase.strip()
        if phase.lower() in {"auto", "none", ""}:
            state["phase_override"] = None
        elif phase in growth_controller.PHASES:
            state["phase_override"] = phase
        else:
            print(f"❌ Fase inválida: {phase}", file=sys.stderr)
            return 2
        growth_controller.save_state(db, state)
        _print(growth_controller.status(db))
        return 0

    if args.tick:
        dry_run = not args.apply
        summary = growth_controller.run_tick(db, dry_run=dry_run)
        _print(summary)
        if dry_run:
            print("\n(dry-run: no se ha escrito nada; usa --apply para aplicar)")
        return 0

    # default / --status
    _print(growth_controller.status(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
