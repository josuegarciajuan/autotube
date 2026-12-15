#!/usr/bin/env python3
"""Tablero e informe semanal del experimento ``growth-identidad-clusters-2026-12``.

Solo canal2-5, solo lectura (0 cuota). Datos cerrados a 72 h (corte = hoy-3
días). Separación por cohorte ``experiment`` vs ``legacy``.

Uso:
    python3 scripts/growth_experiment_weekly.py                 # Markdown por stdout
    python3 scripts/growth_experiment_weekly.py --json          # JSON por stdout
    python3 scripts/growth_experiment_weekly.py --write         # escribe reports/...
    python3 scripts/growth_experiment_weekly.py --write --update-doc
    python3 scripts/growth_experiment_weekly.py --end 2026-12-08 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def db_path() -> str:
    return os.getenv("DATABASE_PATH", str(ROOT / "autotube.db"))


def _open_ro():
    conn = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("SELECT 1")
    return conn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=(
            "Tablero semanal del experimento growth (canal2-5, datos cerrados "
            "a 72 h, cohortes experiment/legacy). Solo lectura."
        )
    )
    ap.add_argument("--end", default=None,
                    help="Fecha de corte YYYY-MM-DD (default: hoy - 3 días)")
    ap.add_argument("--json", action="store_true",
                    help="Imprimir el tablero en JSON por stdout")
    ap.add_argument("--write", action="store_true",
                    help="Escribir reports/growth-experiment-weekly-<YYYY-WW>.md y .json")
    ap.add_argument("--update-doc", action="store_true",
                    help="Con --write, actualizar la instantánea del doc si hay marcadores")
    ap.add_argument("--out-dir", default="reports",
                    help="Directorio de salida para --write (default: reports)")
    args = ap.parse_args(argv)

    from api.services.growth_weekly import (
        _render_weekly_markdown, build_dashboard, write_weekly_report,
    )

    try:
        conn = _open_ro()
    except sqlite3.Error as exc:
        print(f"ERROR de conexión a la BD: {exc}", file=sys.stderr)
        return 1

    try:
        if args.write:
            result = write_weekly_report(
                conn, end=args.end, out_dir=args.out_dir,
                update_doc=bool(args.update_doc),
            )
            dashboard = result["dashboard"]
            if args.json:
                print(json.dumps(dashboard, ensure_ascii=False, indent=2, default=str))
            else:
                print(f"Semana: {result['week']}")
                print(f"Corte: {result['cutoff_date']}")
                print(f"Markdown: {result['markdown_path']}")
                print(f"JSON: {result['json_path']}")
                if result.get("doc_updated"):
                    print("Doc 03-seguimiento actualizado.")
        else:
            dashboard = build_dashboard(conn, end=args.end)
            if args.json:
                print(json.dumps(dashboard, ensure_ascii=False, indent=2, default=str))
            else:
                print(_render_weekly_markdown(dashboard))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
