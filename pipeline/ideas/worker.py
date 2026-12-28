"""Ejecución de una pasada del motor de ideas (captación + evaluación).

Toma un ``flock`` exclusivo por base de datos: dos procesos (API y worker CLI)
nunca ejecutan la captación a la vez. Recupera leases vencidos antes de evaluar.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from contextlib import contextmanager
from typing import Optional

from pipeline.ideas.store import IdeaStore

logger = logging.getLogger(__name__)


@contextmanager
def _db_lock(db_path: str, timeout: float = 5.0):
    lock_path = db_path + ".ideas.lock"
    fh = open(lock_path, "a+")
    acquired = False
    try:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.time() > deadline:
                    break
                time.sleep(0.2)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()
        else:
            fh.close()


def _close_stale_runs(store: IdeaStore, older_than_minutes: int = 15) -> int:
    """Cierra runs que quedaron en RUNNING (proceso muerto/hilo colgado).

    Un run RUNNING huérfano no bloquea nada, pero ensucia la salud y puede
    repetirse; se marca FAILED_TIMEOUT para que la siguiente pasada lo reintente.
    """
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    with store.connect() as conn:
        cur = conn.execute(
            """UPDATE source_runs SET status='FAILED', error_code='STALE_RUNNING',
               error_message='run huérfano en RUNNING (proceso interrumpido)',
               finished_at=?
               WHERE status='RUNNING' AND started_at IS NOT NULL AND started_at < ?""",
            (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), cutoff))
        return cur.rowcount or 0


def startup_tasks(db_path: Optional[str] = None) -> dict:
    """Tareas de arranque del motor (idempotentes, sin red): catálogo + runs huérfanos."""
    from config.ideas_catalog import ensure_catalog
    store = IdeaStore(db_path)
    catalog = ensure_catalog(store)
    stale = _close_stale_runs(store)
    return {"catalog_targets": catalog.get("targets_total"),
            "catalog_added": catalog.get("targets_added"),
            "targets_disabled": catalog.get("targets_disabled"),
            "stale_runs_closed": stale}


def run_once(*, force: bool = False, dry_run: bool = False,
             source_key: Optional[str] = None, target_key: Optional[str] = None,
             db_path: Optional[str] = None) -> dict:
    """Una pasada completa. Devuelve resumen JSON-serializable."""
    from config.ideas_catalog import ensure_catalog
    from pipeline.ideas import engine, selector

    store = IdeaStore(db_path)
    with _db_lock(store.db_path) as acquired:
        if not acquired:
            return {"skipped": "lock_busy"}
        catalog = ensure_catalog(store)
        recovered = selector.recover_expired_leases(store)
        stale = _close_stale_runs(store)
        result = engine.run_all(store, force=force, dry_run=dry_run,
                                source_key=source_key, target_key=target_key)
        result["catalog_targets"] = catalog.get("targets_total")
        result["leases_recovered"] = recovered
        result["stale_runs_closed"] = stale
        try:
            ing = result.get("ingest") or {}
            failed = ing.get("failed") or []
            if failed:
                from api.services.lifecycle_monitor import emit_alert
                emit_alert(
                    alert_type="ideas_sources_failing",
                    severity="warning",
                    title=f"{len(failed)} fuente(s) de ideas fallaron",
                    message=", ".join(f"{f['source_key']}/{f['target_key']}:{f.get('error_code')}"
                                      for f in failed[:5]),
                    entity_type="ideas_engine", entity_id=0,
                )
        except Exception:  # noqa: BLE001
            pass
        try:
            from pipeline.ideas import alerts as _alerts
            from pipeline.ideas.engine import channel_contexts
            chans = channel_contexts(store)
            result["alerts"] = _alerts.check_and_alert(store, chans)
            _alerts.record_metrics(store)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ideas alerts/metrics fallaron: %s", exc)
        return result


def summary_line(result: dict) -> str:
    ing = result.get("ingest") or {}
    ideas = result.get("ideas") or {}
    ran = ing.get("ran") or []
    evaluated = ideas.get("evaluated") or {}
    return (f"targets ran={len(ran)} failed={len(ing.get('failed') or [])} "
            f"ideas_new={ideas.get('ideas_created', 0)} needs_research={ideas.get('needs_research', 0)} "
            f"evaluated={evaluated.get('evaluated', 0)} ready={evaluated.get('ready', 0)} "
            f"demoted={ideas.get('demoted', 0)} skipped={len(ing.get('skipped') or [])}")


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    res = run_once(force="--force" in os.sys.argv)
    print(json.dumps(res, ensure_ascii=False, default=str)[:4000])
    print(summary_line(res))
