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
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STATUS_URL_DEFAULT = "http://127.0.0.1:8000/api/growth-experiment/status"
DROPIN_PATH = Path("/etc/systemd/system/autotube-panel.service.d/30-growth-experiment.conf")


def _db():
    from config.settings import DATABASE_PATH
    from database.db_extended import ExtendedDatabase

    path = os.getenv("DATABASE_PATH", str(DATABASE_PATH))
    return ExtendedDatabase(str(path))


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _fetch_api_status(timeout: float = 3.0) -> dict | None:
    """Lee el estado real del proceso de producción (misma fuente que el panel)."""
    import urllib.request

    url = os.getenv("GROWTH_EXPERIMENT_STATUS_URL", STATUS_URL_DEFAULT)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _read_dropin_enabled(path: Path = DROPIN_PATH) -> bool | None:
    """Fallback: lee GROWTH_EXPERIMENT_ENABLED del drop-in de systemd."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    pattern = re.compile(
        r'Environment\s*=\s*"?GROWTH_EXPERIMENT_ENABLED\s*=\s*([^"\s]+)"?'
    )
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = pattern.search(line)
        if m:
            return m.group(1).strip().lower() in {"1", "true", "yes", "on"}
    return None


def _status_live(db, growth_controller) -> dict:
    """--status con el ``enabled`` REAL de producción.

    Si ``GROWTH_EXPERIMENT_ENABLED`` está en el entorno del CLI, manda el CLI.
    Si no (caso normal: el env vive en el drop-in de systemd), consulta la API
    local de producción y, si no responde, lee el drop-in como fallback.
    """
    from config import growth_experiment as ge

    if "GROWTH_EXPERIMENT_ENABLED" in os.environ:
        st = growth_controller.status(db)
        st["status_source"] = "env"
        return st
    api_status = _fetch_api_status()
    if api_status is not None:
        api_status["status_source"] = "api"
        return api_status
    drop = _read_dropin_enabled()
    if drop is not None:
        ge.EXPERIMENT_ENABLED = drop
        st = growth_controller.status(db)
        st["status_source"] = "dropin"
        return st
    st = growth_controller.status(db)
    st["status_source"] = "local"
    return st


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
    _print(_status_live(db, growth_controller))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
