#!/usr/bin/env python3
"""Sella el inicio del experimento ``growth-identidad-clusters-2026-12``.

Alcance EXCLUSIVO canal2-5 (ver ``config/growth_experiment.py``). Deja rastro
auditable en ``system_state``:

* ``growth_experiment_started_at`` — fecha/hora UTC de sellado (ISO
  ``%Y-%m-%dT%H:%M:%S``). **Idempotente**: si ya existe, NO se pisa.
* ``growth_experiment_interventions`` — lista JSON con la misma forma que
  ``api/services/experiment_report.log_intervention``
  (``{"at": ..., "text": ...}``), con la entrada I-01 de la Fase 1.

Uso:

    # Dry-run (por defecto): muestra qué haría, no escribe nada.
    python3 scripts/growth_experiment_start.py

    # Sella de verdad (idempotente: una segunda ejecución no cambia nada).
    python3 scripts/growth_experiment_start.py --apply

Salida: exit 0 salvo error de escritura con ``--apply``. La comprobación de
nicho es fail-open: si falla, se informa del error pero el sellado continúa.

Nota operativa: ``get_channel_config`` da prioridad a
``channels.config_json`` (DB) sobre el módulo Python. Si la DB aún guarda una
copia antigua de ``NICHE_BLOCKED_TOPICS``, el script muestra la diferencia y
recuerda cómo sincronizar (botón «Sync Python» /
``POST /api/channels/{id}/sync-config``). El sellado NO modifica la DB de
configuración de canales.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import DATABASE_PATH  # noqa: E402

STARTED_AT_KEY = "growth_experiment_started_at"
INTERVENTIONS_KEY = "growth_experiment_interventions"
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"

INTERVENTION_TEXT = (
    "I-01 Fase 1 iniciada: instrumentación, límites editoriales "
    "(NICHE_BLOCKED_TOPICS por canal) y baseline 28d. Sin bonus de volumen."
)

# Títulos reales publicados fuera de identidad (evidencia nov-dic 2026).
# Deben quedar en ``off_niche`` con las listas de bloqueo activas.
OFF_NICHE_EXAMPLES: dict[str, list[str]] = {
    "canal2": [
        "Estambul 2005: la final que cambió el destino del Liverpool",
    ],
    "canal3": [
        "¿Solo 5 trabajos sobrevivirán a la IA en 2030?",
    ],
    "canal4": [
        "¿Podrías sobrevivir 24 horas perdido en la naturaleza sin nada?",
    ],
    "canal5": [
        "El Asesinato Sin Resolver de Annie Nichols",
        "La esfera de 2.360 kg que se mueve sola en un cementerio",
    ],
}

# Controles on-niche: NO deben bloquearse (guardia contra falsos positivos).
ON_NICHE_EXAMPLES: dict[str, list[str]] = {
    "canal2": [
        "Sincronicidad: Carl Jung y las coincidencias significativas",
    ],
    "canal3": [
        "Mecanismo de Anticitera: la máquina de la antigua Grecia",
    ],
    "canal4": [
        "La expedición Franklin: 129 hombres sin rastro en el Ártico",
    ],
    "canal5": [
        "Insomnio familiar fatal: la enfermedad priónica que mata en meses",
    ],
}


# ---------------------------------------------------------------------------
# Sellado (función pura sobre la DB inyectada; testeable sin subprocess)
# ---------------------------------------------------------------------------
def _utc_stamp(now: datetime | str | None = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).strftime(TS_FORMAT)
    if isinstance(now, datetime):
        when = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc).strftime(TS_FORMAT)
    return str(now)


def _load_interventions(db) -> list:
    raw = db.get_system_state(INTERVENTIONS_KEY)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def seal_start(db, apply: bool = True, now: datetime | str | None = None) -> dict:
    """Sella el inicio del experimento. Idempotente.

    Devuelve un dict con ``started_at`` (el valor final sellado o el que se
    escribiría), ``already_sealed``, ``sealed`` (True solo si esta llamada
    escribió la fecha), ``intervention_added`` y ``apply``.
    Con ``apply=False`` no escribe nada.
    """
    proposed = _utc_stamp(now)
    existing = db.get_system_state(STARTED_AT_KEY)
    result = {
        "started_at": existing or proposed,
        "already_sealed": bool(existing),
        "sealed": False,
        "intervention_added": False,
        "apply": bool(apply),
        "intervention_text": INTERVENTION_TEXT,
    }
    if not apply:
        return result

    if not existing:
        db.set_system_state(STARTED_AT_KEY, proposed)
        result["sealed"] = True

    # La bitácora se garantiza aunque el sellado ya exista (auditoría), y es
    # idempotente: no se duplica la entrada si ya está registrada.
    interventions = _load_interventions(db)
    if not any(
        isinstance(entry, dict) and entry.get("text") == INTERVENTION_TEXT
        for entry in interventions
    ):
        interventions.append({"at": result["started_at"], "text": INTERVENTION_TEXT})
        db.set_system_state(
            INTERVENTIONS_KEY, json.dumps(interventions, ensure_ascii=False)
        )
        result["intervention_added"] = True
    return result


# ---------------------------------------------------------------------------
# Informe (dry-run y --apply imprimen lo mismo)
# ---------------------------------------------------------------------------
def _snapshot_summary() -> dict:
    from config import growth_experiment as ge

    snap = ge.snapshot()
    return {
        "id": snap.get("id"),
        "enabled": snap.get("enabled"),
        "slugs": snap.get("slugs"),
        "bonus": snap.get("bonus"),
        "gates": sorted((snap.get("gates") or {}).keys()),
    }


def _python_blocked_terms(slug: str) -> list | None:
    """Lista declarada en ``config/{slug}_config.py`` (sin override de la DB)."""
    try:
        from config.config_bridge import _load_python_module

        mod = _load_python_module(slug)
        if mod is None:
            return None
        return list(getattr(mod, "NICHE_BLOCKED_TOPICS", []) or [])
    except Exception:
        return None


def _print_niche_checks() -> None:
    """Comprobación rápida (fail-open: el llamador captura excepciones)."""
    from config.config_bridge import get_channel_config
    from pipeline.niche_guard import niche_decision

    for slug in OFF_NICHE_EXAMPLES:
        cfg = get_channel_config(slug)
        effective = list(getattr(cfg, "NICHE_BLOCKED_TOPICS", []) or [])
        py_terms = _python_blocked_terms(slug)
        print(
            f"  {slug}: NICHE_GUARD_STRICT={getattr(cfg, 'NICHE_GUARD_STRICT', None)} "
            f"NICHE_GUARD_MODE={getattr(cfg, 'NICHE_GUARD_MODE', None)} "
            f"anchors={len(getattr(cfg, 'NICHE_ANCHORS', []) or [])}"
        )
        print(f"    NICHE_BLOCKED_TOPICS (efectiva)={effective}")
        if py_terms is not None and py_terms != effective:
            print(
                "    ⚠ config.py declara "
                f"{py_terms} pero la DB manda: sincroniza con el botón "
                "«Sync Python» o POST /api/channels/{id}/sync-config."
            )
        # La comprobación evalúa la lista DECLARADA en Python (la que se está
        # desplegando), no una copia obsoleta de la DB.
        check_cfg = copy.copy(cfg)
        if py_terms is not None:
            setattr(check_cfg, "NICHE_BLOCKED_TOPICS", py_terms)
        for title in OFF_NICHE_EXAMPLES.get(slug, []):
            decision, score = niche_decision(title, check_cfg)
            flag = "ok" if decision == "off_niche" else "⚠ NO bloqueado"
            print(f"    [{flag}] {decision} ({score:.2f}) · {title}")
        for title in ON_NICHE_EXAMPLES.get(slug, []):
            decision, score = niche_decision(title, check_cfg)
            flag = "ok" if decision != "off_niche" else "⚠ falso positivo"
            print(f"    [control {flag}] {decision} ({score:.2f}) · {title}")


def _print_report(result: dict) -> None:
    print("=" * 72)
    print("Experimento growth-identidad-clusters-2026-12 — sellado de inicio")
    print("=" * 72)
    print(f"Fecha sellada: {result['started_at']}")
    if result["already_sealed"]:
        print("Estado: ya estaba sellado (no se pisa la fecha).")
    elif result["sealed"]:
        print("Estado: sellado en esta ejecución.")
    else:
        print("Estado: dry-run, no se ha escrito nada (usa --apply).")
    if result["intervention_added"]:
        intervention_state = "añadida."
    elif not result["apply"]:
        intervention_state = "no se escribe (dry-run)."
    else:
        intervention_state = "ya registrada (no se duplica)."
    print(f"Intervención I-01: {intervention_state}")

    print("\nSnapshot declarativo:")
    print(json.dumps(_snapshot_summary(), ensure_ascii=False, indent=2))

    print("\nGuardia de nicho por canal (canal2-5, lista cerrada):")
    try:
        _print_niche_checks()
    except Exception as exc:  # fail-open: never abort the sealing
        print(f"  ⚠ comprobación de nicho no disponible: {exc}")

    print("\nIntervención registrada:")
    print(f"  {INTERVENTION_TEXT}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sella el inicio del experimento growth-identidad-clusters (idempotente)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="escribe en system_state (sin este flag es dry-run)",
    )
    args = parser.parse_args(argv)

    from database.db_extended import ExtendedDatabase

    db = ExtendedDatabase(str(DATABASE_PATH))
    try:
        result = seal_start(db, apply=args.apply)
    except Exception as exc:
        print(f"❌ Error escribiendo el sellado: {exc}", file=sys.stderr)
        return 1

    _print_report(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
