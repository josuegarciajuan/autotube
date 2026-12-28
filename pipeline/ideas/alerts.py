"""Alertas operativas del motor de ideas (agrupadas y dedupe por día)."""

from __future__ import annotations

import datetime as _dt
import logging

from pipeline.ideas.store import IdeaStore

logger = logging.getLogger(__name__)


def _emit(alert_type: str, severity: str, title: str, message: str, entity_id: int = 0):
    try:
        from api.services.lifecycle_monitor import emit_alert
        emit_alert(alert_type=alert_type, severity=severity, title=title, message=message,
                   entity_type="ideas_engine", entity_id=entity_id)
    except Exception:  # noqa: BLE001
        logger.info("ideas alert %s: %s — %s", alert_type, title, message)


def _once_per_day(store: IdeaStore, key: str, day: str) -> bool:
    state_key = f"ideas_alert_{key}_{day}"
    if store.get_state(state_key) == "1":
        return False
    store.set_state(state_key, "1")
    return True


def check_and_alert(store: IdeaStore, channels: list[dict]) -> dict:
    day = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    sent = {"unconsumed": 0, "reserve_low": 0, "source_empty": 0}
    now_iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=24)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    for ch in channels:
        cid = ch["channel_id"]
        slug = (ch.get("profile") or {}).get("slug") or str(cid)
        with store.connect() as conn:
            ready = conn.execute(
                "SELECT COUNT(*) FROM idea_candidates WHERE channel_id=? AND status='READY'",
                (cid,)).fetchone()[0]
            consumed_recent = conn.execute(
                """SELECT COUNT(*) FROM idea_candidates
                   WHERE channel_id=? AND status IN ('RESERVED','SCRIPT_CREATED','PRODUCED')
                     AND updated_at >= ?""", (cid, cutoff)).fetchone()[0]
        if ready > 0 and consumed_recent == 0 and _once_per_day(store, f"unconsumed_{slug}", day):
            _emit("ideas_ready_unconsumed", "warning",
                  f"Ideas READY sin consumir en {slug}",
                  f"{ready} idea(s) READY y ninguna consumida en 24 h ({slug})")
            sent["unconsumed"] += 1
        if ready < 3 and _once_per_day(store, f"reserve_low_{slug}", day):
            _emit("ideas_reserve_low", "info",
                  f"Reserva de ideas baja en {slug}",
                  f"Solo {ready} idea(s) READY (objetivo mínimo 3) para {slug}")
            sent["reserve_low"] += 1
    # fuente con 3 pasadas seguidas vacías
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT source_key, target_key FROM source_targets WHERE enabled=1""").fetchall()
        for r in rows:
            last3 = conn.execute(
                """SELECT status FROM source_runs WHERE source_key=? AND target_key=?
                   AND status IN ('SUCCESS','SUCCESS_EMPTY','PARTIAL','FAILED')
                   ORDER BY started_at DESC LIMIT 3""",
                (r["source_key"], r["target_key"])).fetchall()
            if len(last3) == 3 and all(x["status"] in ("SUCCESS_EMPTY", "FAILED") for x in last3):
                key = f"source_empty_{r['source_key']}_{r['target_key']}"
                if _once_per_day(store, key, day):
                    _emit("ideas_source_empty", "warning",
                          f"Fuente sin resultados: {r['source_key']}/{r['target_key']}",
                          "3 pasadas seguidas sin ítems válidos (vacío o error)")
                    sent["source_empty"] += 1
    return sent


def record_metrics(store: IdeaStore, day: str | None = None) -> None:
    """Snapshot diario de métricas del motor en ``system_state['ideas_metrics_<day>']``."""
    day = day or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    with store.connect() as conn:
        by_status = {r[0]: r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM idea_candidates GROUP BY status").fetchall()}
        ideas_in_scripts = conn.execute(
            "SELECT COUNT(*) FROM raw_content WHERE idea_id IS NOT NULL AND used=1").fetchone()[0]
        scripts_total = conn.execute(
            "SELECT COUNT(*) FROM scripts WHERE date(created_at)=date('now')").fetchone()[0]
        scripts_from_ideas = conn.execute(
            """SELECT COUNT(*) FROM scripts s JOIN raw_content r ON r.id = s.raw_content_id
               WHERE r.idea_id IS NOT NULL AND date(s.created_at)=date('now')""").fetchone()[0]
        by_source = {r[0]: r[1] for r in conn.execute(
            """SELECT r.source, COUNT(*) FROM scripts s JOIN raw_content r ON r.id = s.raw_content_id
               WHERE date(s.created_at)=date('now') GROUP BY r.source""").fetchall()}
    metrics = {
        "date": day, "ideas_by_status": by_status,
        "ideas_consumed_raw_content": ideas_in_scripts,
        "scripts_today": scripts_total, "scripts_from_ideas_today": scripts_from_ideas,
        "scripts_today_by_source": by_source,
    }
    import json
    store.set_state(f"ideas_metrics_{day}", json.dumps(metrics, ensure_ascii=False))
