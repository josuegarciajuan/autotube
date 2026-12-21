"""Guardia para scripts operativos que contactan YouTube/Google directamente.

Los scripts legacy solo pueden operar sobre canales de ``LEGACY_LOCAL_CHANNELS``
(canal2-5/test). Si reciben un canal gestionado deben abortar: jamás pueden
salir por la IP del servidor principal ni saltarse el gateway.
"""
from __future__ import annotations

import sys


class ScriptEgressBlocked(SystemExit):
    pass


def guard_local_script(slug: str | None, script: str = "") -> None:
    """Aborta el script si *slug* es gestionado o no es legacy local.

    Fail-closed: si la política no se puede evaluar, también aborta.
    """
    from api.services.egress_policy import is_legacy_local

    s = (slug or "").strip()
    if not s or is_legacy_local(s):
        return
    name = script or (sys.argv[0] if sys.argv else "script")
    print(
        f"❌ {name}: el canal '{s}' es gestionado (egress aislado) y este script "
        f"solo admite canales legacy locales (canal2-5/test). Usa el gateway o "
        f"una herramienta delegada. Operación BLOQUEADA (fail-closed).",
        file=sys.stderr,
    )
    raise SystemExit(2)


def guard_legacy_or_die(slug: str | None, script: str = "") -> None:
    guard_local_script(slug, script)
