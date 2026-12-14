#!/usr/bin/env python3
"""Aplica ``init_db()`` + ``migrate_v2()`` UNA sola vez, bajo lock exclusivo.

Contexto (incidente dic-2026)
-----------------------------
``autotube-panel.service`` ejecutaba la migración como ``ExecStartPre`` a través
de ``/bin/sh -c 'python3 -c "..."'``. Con ``KillMode=process``, cuando systemd
agotaba ``TimeoutStartSec`` mataba **solo el shell** y dejaba vivo el Python de
la migración. Ese huérfano seguía con la base SQLite bloqueada, el siguiente
intento moría con ``sqlite3.OperationalError: database is locked`` y cada
reinicio añadía otro huérfano: el panel entró en un bucle de 36 reinicios
fallidos y FastAPI nunca llegó a escuchar en :8000 (Bad Gateway en el gate).

Este script convierte el paso de migración en un proceso único y acotado:

* ``flock`` exclusivo sobre ``<db>.migrate.lock`` → nunca dos migraciones a la
  vez, ni siquiera si systemd relanza el servicio en paralelo.
* Espera acotada (``--wait``) en lugar de bloquear para siempre.
* Al ejecutarse sin ``/bin/sh`` de por medio, el proceso que systemd mata por
  timeout ES el Python: no quedan huérfanos reteniendo el lock de SQLite.

Uso:
    python3 scripts/migrate_db_once.py            # servicio (systemd)
    python3 scripts/migrate_db_once.py --wait 60  # espera máxima por el lock

Códigos de salida: 0 = esquema al día, 1 = no se pudo migrar (el ``-`` del
``ExecStartPre`` permite arrancar igualmente; la API reintenta en el siguiente
arranque y los scripts de operación pueden invocarlo a mano).
"""

from __future__ import annotations

import argparse
import fcntl
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_WAIT_SEC = 180


def _acquire_lock(lock_path: str, wait_sec: int):
    """Abre el lockfile y toma un flock exclusivo (no bloqueante + espera acotada)."""
    fh = open(lock_path, "w")
    deadline = time.monotonic() + max(0, wait_sec)
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(1.0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wait",
        type=int,
        default=DEFAULT_WAIT_SEC,
        help=f"Segundos máximos esperando el lock de migración (def. {DEFAULT_WAIT_SEC}).",
    )
    args = parser.parse_args()

    from config.settings import DATABASE_PATH

    lock_path = f"{DATABASE_PATH}.migrate.lock"
    lock_fh = _acquire_lock(lock_path, args.wait)
    if lock_fh is None:
        print(
            f"[migrate_db_once] otra migración sigue en curso tras {args.wait}s "
            f"(lock: {lock_path}); se omite este intento",
            file=sys.stderr,
        )
        return 1

    try:
        from database.db import init_db
        from database.db_extended import migrate_v2

        started = time.monotonic()
        init_db()
        migrate_v2()
        print(
            f"[migrate_db_once] esquema al día en {time.monotonic() - started:.1f}s "
            f"(db: {DATABASE_PATH})",
            file=sys.stderr,
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - el fallo debe ser visible y acotado
        print(f"[migrate_db_once] migración fallida: {exc!r}", file=sys.stderr)
        return 1
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
