"""Lifecycle Monitor — unified event logging + proactive alerts for videos and shorts.

Usage:
    from api.services.lifecycle_monitor import log_event, check_all_health

    # From anywhere in the pipeline:
    log_event(db, entity_type='video', entity_id=1434, channel_id=7,
              event='phase_completed', phase='script', status='completed',
              message='Script generated (34 escenas, 42 bloques)',
              metadata={'duration_ms': 45230})

    # Health check (called periodically by API background task):
    health = check_all_health(db)
    # Returns dict with active alerts created, resolved, etc.
"""

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("autotube.lifecycle")

# ── Task-liveness watchdog (background loops de api/main.py) ───
# Cada loop de fondo debe tocar su heartbeat (touch_task_heartbeat) al menos
# una vez por iteración. Si el heartbeat es más viejo que su timeout, el loop
# se considera muerto/bloqueado y se crea una alerta CRITICA task_stalled.
# (Un scheduler muerto para todo el sistema en silencio — el gap más peligroso.)
TASK_TIMEOUTS = {
    "schedule_checker": 1800,       # loop principal — 30 min (FIX stabilize-scheduler: margen para operaciones largas)
    "publish_verify": 900,          # verificación de publicación (5 min)
    "upload_health_checker": 900,   # monitor de procesamiento YT
    "quota_recovery": 2400,         # recuperación de cuota (loop duerme 1800s)
    "resume_phase": 6 * 3600,       # avance de fases post-strike (6h)
    "redistribution": 3600,         # backfill espejo social
    "queue_consumer": 1200,         # consumidor de cola de jobs
    "health_monitor": 1200,         # este mismo health-check (90s)
    "publish_coverage": 1200,        # cobertura de publicación (10 min)
    "yt_state_reconcile": 900,       # verdad externa de publicación de shorts (5 min)
    "packaging_recovery": 2400,      # requeue de validation_failed (loop duerme 1800s)
    "reminders": 900,                # recordatorios operativos que solo alertan (60s)
    "planning_replan": 600,          # consumo de recomputaciones durables (loop 15s; to_thread puede tardar)
    # editorial_reviews duerme 3600s y ADEMÁS hace trabajo (DB + yt-dlp) al
    # inicio de la siguiente iteración. Con timeout == sleep, cualquier muestra
    # del watchdog en esa ventana lo marcaba stale (~1 vez/h) aunque estuviera
    # sano. Margen amplio para cubrir el trabajo de la iteración.
    "editorial_reviews": 4500,        # revisiones por vídeo + auditoría diaria
    # Reconciliación del marcado IA (loop duerme 1800s + hasta 600s de marcado).
    # Debe ir AL FINAL de las tareas "históricas" para no desplazar los entity_id
    # existentes. Las nuevas van DESPUÉS, sin alterar los índices previos.
    "ia_mark_reconcile": 3600,
    "ideas_ingest": 5400,             # captación de ideas: loop 3600s + to_thread ≤900s
    # ── Loops supervisados que sí laten heartbeat (antes sin registrar, eran
    #    matados por `never_heartbeat` a los 600s). ──
    "retention_feedback": 90000,      # loop duerme 86400s (24h) + trabajo
    "media_retention": 25200,         # loop duerme 21600s (6h) + sweep ≤600s
    "generation_hold_refresh": 25200, # loop duerme 21600s (6h) + refresco
    "rotation_daily": 900,            # materializa la fase del día (loop 300s + replan)
    "render_recovery": 2400,          # reencola renders retenidos por timeline (loop 1800s)
    # Despacho de subidas: loop propio (nov 2026). Duerme 300s por defecto;
    # el timeout cubre una pasada con clasificación + refresco de frescura.
    # Se añade AL FINAL para no desplazar los entity_id existentes.
    "upload_dispatch": 900,
    # Higiene de memoria (dic 2026): malloc_trim periódico para devolver al SO
    # las páginas liberadas de las arenas glibc. Duerme 600s; el timeout cubre
    # un gc.collect() ocasionalmente lento.
    "memory_hygiene": 1800,
    # Informe semanal del experimento growth (lunes): loop que duerme ~1h y
    # escribe el informe una vez por semana. Se añade AL FINAL para no desplazar
    # los entity_id existentes.
    "growth_experiment_weekly": 90000,
}

_TASK_HEARTBEATS_MONOTONIC: dict[str, float] = {}


def get_task_heartbeat_age(task_name: str) -> float | None:
    """Return seconds since the last in-process heartbeat, if known."""
    timestamp = _TASK_HEARTBEATS_MONOTONIC.get(task_name)
    return None if timestamp is None else max(0.0, time.monotonic() - timestamp)


def task_is_stale(task_name: str) -> bool:
    """Return whether a known task heartbeat exceeded its configured timeout."""
    age = get_task_heartbeat_age(task_name)
    return age is not None and age > TASK_TIMEOUTS.get(task_name, float("inf"))

# entity_id estable por task: hash() está randomizado entre procesos, así que
# un mapeo literal garantiza dedup (entity_type+entity_id+alert_type) estable
# aunque la API se reinicie.
_TASK_ENTITY_IDS = {name: idx + 1 for idx, name in enumerate(TASK_TIMEOUTS)}

# ── Fallback journal de alertas ────────────────────────────────
# Cuando la DB no está disponible (worker crasheado, DB bloqueada, etc.), la
# alerta se escribe a este journal en vez de perderse en silencio.
_ALERTS_JOURNAL_PATH = (
    Path(__file__).resolve().parent.parent.parent / "logs" / "alerts_fallback.log"
)

# ── Umbrales de los health-checks nuevos (Fase 1) ──────────────
AWAITING_UPLOAD_STUCK_HOURS = 48
UPLOAD_RETRY_THRESHOLD = 4          # intentos de subida fallidos/48h
SHORT_READY_STUCK_HOURS = 24
CONTENT_SAFETY_REJECTIONS = 3       # fallos de script "sin contenido" /24h
CRITICAL_REVIEW_ALERTS = {"review_visibility_mismatch", "review_exact_duplicate"}

# ── Retención de alertas info diagnósticas ─────────────────────
# Los checkpoints de recuperación, las revisiones editoriales OK y el heartbeat
# de marcado IA son informativos y de alta frecuencia; sin retención se acumulan
# sin fin en el panel. Se retiran solos pasados N días.
INFO_ALERT_RETENTION_DAYS = 2
INFO_ALERT_RETENTION_TYPES = (
    "recovery_checkpoint_",
    "editorial_review_success",
    "ia_mark_health_ok",
    # "✅ Backfill IA completado": éxito de campaña, no fallo. Se limpia solo.
    "ia_backfill_complete",
    # "Mejora desplegada": aviso de estado puntual del plan de mejoras.
    "improvement_deployed",
)

# ── Retención de alertas warning huérfanas ─────────────────────
# Tipos de warning que se emiten como EVENTO puntual (no ligados a una condición
# reevaluable): si su resolver puntual no los cierra (deploy que no vuelve a
# correr, short cancelado por content-safety, packaging retenido), quedaban
# abiertos para siempre. Red de seguridad: se auto-resuelven pasados N días.
# Los resolvers específicos los cierran antes cuando la condición desaparece.
WARNING_ALERT_RETENTION_DAYS = 7
WARNING_ALERT_RETENTION_TYPES = (
    "short_dispatch_failed",
    "deploy_skipped",
    # packaging_invalid NO se cierra por tiempo: es una condición vigente que
    # solo debe resolverse cuando el vídeo sale de validation_failed (requeue).
    "ab_test_ctr_fetch_failed",
)

# ── Categoría conceptual de alertas (derivada, sin cambio de esquema) ──
# Separa "informativo"/"completado" de "problema" para que el panel no trate
# eventos históricos o avisos de estado como incidentes accionables.
# Tipos "vigentes" que NUNCA deben cerrarse por tiempo (solo por condición):
# egress_ip_down, narration_unverified/narration_truncated, packaging_invalid,
# content_safety_starvation, phase_nonfatal.
COMPLETED_ALERT_TYPES = frozenset({
    "ia_backfill_complete",
    "improvement_deployed",
    "editorial_review_success",
})
COMPLETED_ALERT_TYPE_PREFIXES = ("recovery_checkpoint_",)
INFORMATIONAL_ALERT_TYPES = frozenset({
    "upload_pending",
    "ia_mark_health_ok",
    "editorial_review_success",
    "recovery_checkpoint_",
})


def alert_category(alert_type: str, severity: Optional[str] = None) -> str:
    """Clasifica una alerta como ``completed``, ``informational`` o ``problem``.

    Función pura y derivada (no requiere columna nueva en DB). El frontend
    puede seguir usando ``alert_type``; el API expone ``category``.
    """
    atype = str(alert_type or "")
    if atype in COMPLETED_ALERT_TYPES or any(
        atype.startswith(p) for p in COMPLETED_ALERT_TYPE_PREFIXES
    ):
        return "completed"
    if str(severity or "").lower() == "info":
        return "informational"
    if atype in INFORMATIONAL_ALERT_TYPES:
        return "informational"
    return "problem"

# ── Retención de alertas de observabilidad (error_*) ──────────
# Los diagnósticos agregados `error_<módulo>` se emiten por cada ERROR de log y
# no tienen condición reevaluable. Red de seguridad: se cierran pasados N días
# aunque sigan ocurriendo; si el problema persiste, se re-crean (cooldown 24h).
ERROR_ALERT_RETENTION_DAYS = int(os.getenv("ERROR_ALERT_RETENTION_DAYS", "3"))

# ── UTC timestamp helper ──────────────────────────────────────
def _utcnow():
    """Return current UTC datetime as naive (consistent with SQLite CURRENT_TIMESTAMP)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

# ── Phase timeout thresholds (minutes) ──────────────────────────
PHASE_TIMEOUTS = {
    ('video', 'scrape'): 30,
    ('video', 'script'): 60,
    ('video', 'tts'): 240,       # TTS can be slow with many scenes
    ('video', 'media'): 30,
    ('video', 'video'): 180,     # MoviePy renders can take a while
    ('video', 'metadata'): 15,
    ('video', 'upload'): 60,
    ('short', 'script'): 30,
    ('short', 'tts'): 60,
    ('short', 'media'): 30,
    ('short', 'render'): 45,
    ('short', 'upload'): 30,
    ('short', 'extract'): 20,
}

# Un render largo pero VIVO no está atascado. El worker late cada 30 s; si el
# heartbeat es más reciente que esto, la fase progresa aunque supere su timeout
# (p. ej. un render de muchas escenas → falso positivo "stuck", video 2469).
STUCK_HEARTBEAT_STALE_MIN = 15

# Congelación REAL de progreso, independiente del heartbeat. `_check_video_phase_stuck`
# se fía del heartbeat, que sigue latiendo aunque un render/concat distribuido
# delegado esté encallado (el worker espera al motor) → esa fase nunca alertaba.
# Aquí se compara phase+pipeline_phase+progress contra un snapshot en
# `system_state` y se alerta si no cambia en GENERATION_STALL_MIN minutos.
GENERATION_STALL_MIN = int(os.environ.get("GENERATION_STALL_MIN", "25") or 25)
# Las fases de descarga/producción de media pueden tardar legítimamente más de
# 25 min (cientos de assets, proveedores externos). Un umbral único generaba
# falsos críticos que luego se auto-resolvían; el render conserva el umbral
# estricto porque ahí sí indica un subproceso encallado.
GENERATION_STALL_MIN_BY_PHASE = {
    "media": 60,
    "images": 60,
    "script": 45,
    "prep": 60,
}
GENERATION_STALL_WARNING_PHASES = frozenset({"media", "images", "prep", "script"})
GENERATION_STALL_WATCH = os.environ.get(
    "GENERATION_STALL_WATCH", "true"
).strip().lower() not in ("0", "false", "no", "off")

# Videos stuck in uploaded_private (not yet public) for too long
PUBLISH_DELAY_THRESHOLD_HOURS = 48  # warn if uploaded_private > 48h

# Shorts stuck without progressing
SHORT_STUCK_THRESHOLD_MIN = 60

# Cooldown: don't re-create alerts that were recently resolved by the user.
# After bulk-resolving alerts, the health check will suppress recreation
# for this many hours. After cooldown expires, stale alerts will reappear.
ALERT_RESOLVE_COOLDOWN_HOURS = 24

# Failed-video error messages that are transient/intentional and should NOT
# generate a critical alert (case-insensitive substring match against
# generation_jobs.error_msg). E.g. "Aborted by re-test" (A/B re-run) and
# "Server restarted — old process no longer exists" (video gets re-queued).
TRANSIENT_SKIP_PATTERNS = (
    "re-test",
    "server restarted",
    "old process no longer exists",
    # Diferimientos por capacidad (RAM / otro long-form activo): no son un
    # fallo terminal del vídeo → nunca alerta crítica 'failed'.
    "ram too low",
    "local_fallback_deferred",
    "capacity_deferred",
)

# Failed-video error messages that indicate an environment/resource problem
# (OOM, memory guard) rather than a content pipeline failure. These are still
# actionable but demoted from critical to warning to avoid alert fatigue.
ENV_DEMOTE_PATTERNS = (
    "ram insuficiente",
    "oom",
    "memory guard",
)


# ═══════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════

def log_event(db, *,
              entity_type: str,
              entity_id: int,
              channel_id: Optional[int] = None,
              event: str = 'info',
              phase: Optional[str] = None,
              status: str = 'info',
              message: Optional[str] = None,
              metadata: Optional[dict] = None):
    """Log a lifecycle event for a video or short.

    This is the single entry point for all monitoring. Call it from
    pipeline workers, uploaders, schedulers, and generation service.

    Args:
        db: ExtendedDatabase instance
        entity_type: 'video', 'short' or 'system' (system-wide audit events
            such as quota_recovered; requires migration v41+ for the CHECK)
        entity_id: videos.id or shorts.id (0 for system events)
        channel_id: channels.id (optional)
        event: event name e.g. 'phase_started', 'upload_completed'
        phase: pipeline phase e.g. 'scrape', 'script', 'tts'
        status: 'started', 'completed', 'failed', 'warning', 'info'
        message: human-readable description
        metadata: dict with extra info (duration_ms, yt_video_id, etc.)
    """
    try:
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO lifecycle_events
                   (entity_type, entity_id, channel_id, event, phase, status, message, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entity_type,
                    entity_id,
                    channel_id,
                    event,
                    phase,
                    status,
                    message,
                    json.dumps(metadata) if metadata else None,
                ),
            )
            conn.commit()
    except Exception as exc:
        logger.warning("Failed to log lifecycle event: %s", exc)


def _write_alert_journal(alert_type: str, severity: str, title: str,
                         message: Optional[str], metadata: Optional[dict]) -> None:
    """Append an alert to the fallback journal when the DB is unavailable.

    One JSON object per line, readable by scripts and operators. The journal
    guarantees an alert is NEVER lost silently even if SQLite is down.
    """
    try:
        entry = {
            "ts": _utcnow().isoformat(timespec="seconds"),
            "alert_type": alert_type,
            "severity": severity,
            "title": title,
            "message": message,
            "metadata": metadata,
        }
        _ALERTS_JOURNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_ALERTS_JOURNAL_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        logger.error("Could not write alert journal for '%s'", alert_type)


def emit_alert(db=None, *,
               entity_type: str,
               entity_id: Optional[int] = None,
               channel_id: Optional[int] = None,
               alert_type: str,
               severity: str = 'warning',
               title: str,
               message: Optional[str] = None,
               metadata: Optional[dict] = None,
               journal: bool = True) -> Optional[int]:
    """Unified alert emission — safe to call from ANY process.

    Entry point único para toda alerta del sistema (pipeline worker,
    schedulers, API, scripts). Envuelve create_alert() y, si la DB no está
    disponible, escribe la alerta al journal de respaldo
    (logs/alerts_fallback.log) en vez de perderla en silencio.

    Returns:
        alert id si se creó, None si fue deduplicada/cooldown, y None con
        journal si la DB no estaba disponible.
    """
    if db is None:
        try:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        except Exception as exc:
            logger.error("emit_alert: cannot open DB (%s) — journaling '%s'", exc, alert_type)
            db = None
    if db is not None:
        # Probe de disponibilidad: create_alert traga sus propias excepciones
        # internas y devolvería None indistintamente (dedup vs fallo). El probe
        # distingue el caso "DB caída" para poder escribir al journal.
        try:
            with db._connect() as conn:
                conn.execute("SELECT 1").fetchone()
        except Exception as exc:
            logger.error("emit_alert: DB probe failed (%s) — journaling '%s'", exc, alert_type)
            db = None
    if db is not None:
        try:
            return create_alert(
                db, entity_type=entity_type, entity_id=entity_id,
                channel_id=channel_id, alert_type=alert_type,
                severity=severity, title=title, message=message,
                metadata=metadata,
            )
        except Exception as exc:
            logger.error("emit_alert: create_alert raised (%s) — journaling '%s'", exc, alert_type)
            db = None
    if journal and db is None:
        _write_alert_journal(alert_type, severity, title, message, metadata)
        logger.warning("emit_alert journaled (%s/%s): %s", severity, alert_type, title)
    return None


_ALLOWED_REMINDER_SEVERITIES = frozenset({"critical", "warning", "info"})


def reminder_severity(metadata_json) -> str:
    """Severidad de un recordatorio programado (``scheduled_reminders``).

    Lee ``metadata_json["severity"]`` y la valida contra las severidades que el
    panel sabe pintar. Default ``warning`` (comportamiento histórico); así se
    puede programar una alerta **crítica** sin tocar el esquema de la tabla.
    """
    import json as _json
    try:
        meta = _json.loads(metadata_json) if metadata_json else {}
    except (TypeError, ValueError):
        meta = {}
    sev = str((meta or {}).get("severity", "warning") or "warning").strip().lower()
    return sev if sev in _ALLOWED_REMINDER_SEVERITIES else "warning"


def touch_task_heartbeat(task_name: str) -> None:
    """Record liveness heartbeat for a background loop (api/main.py).

    El health monitor compara estos heartbeats contra TASK_TIMEOUTS y crea una
    alerta crítica 'task_stalled' cuando un loop queda en silencio. Best-effort:
    nunca lanza.
    """
    if task_name not in TASK_TIMEOUTS:
        logger.debug("Unknown task heartbeat '%s' — ignored", task_name)
        return
    _TASK_HEARTBEATS_MONOTONIC[task_name] = time.monotonic()
    try:
        from database.db_extended import ExtendedDatabase
        _db = ExtendedDatabase()
        with _db._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO system_state(key, value, updated_at) "
                "VALUES (?, ?, datetime('now'))",
                (f"task_heartbeat_{task_name}", _utcnow().isoformat(timespec="seconds")),
            )
            conn.commit()
    except Exception as exc:
        logger.warning("task heartbeat '%s' failed: %s", task_name, exc)


def check_all_health(db) -> dict:
    """Scan all active entities and generate/update alerts.

    Called periodically by the API background health task.
    Returns summary dict of actions taken.
    """
    created = 0
    resolved = 0

    # Opt-in D+2..D+30 reviews. This only considers videos created after the
    # channel activation timestamp; it never touches slots or existing media.
    try:
        from api.services.review_governance import is_newly_activated_video, schedule_review_tasks, process_due_reviews
        from api.services.yt_state_reconciler import reconcile_recent_videos
        from config.config_bridge import get_channel_config
        with db._connect() as conn:
            candidates = conn.execute(
                """SELECT * FROM videos WHERE status IN ('uploaded','uploaded_private','published','scheduled')
                   AND yt_video_id IS NOT NULL AND yt_video_id != ''"""
            ).fetchall()
        for raw in candidates:
            video = dict(raw)
            cfg = get_channel_config(video.get("canal") or "")
            if is_newly_activated_video(db, video, cfg):
                schedule_review_tasks(db, video["id"], video["channel_id"], video.get("uploaded_at") or video.get("created_at"))
        review_result = process_due_reviews(db)
        created += int(review_result.get("alerts", 0))
        reconcile_recent_videos(db)
    except Exception as exc:
        logger.warning("Review governance check failed: %s", exc)

    # ── Check 1: Videos stuck in a phase ──
    created += _check_video_phase_stuck(db)

    # ── Check 1.5: Frozen generation progress (heartbeat-independent) ──
    created += _check_generation_progress_freeze(db)

    # ── Check 2: Shorts stuck in a phase ──
    created += _check_short_stuck(db)

    # ── Check 3: Videos failed without alert ──
    created += _check_video_failed_unalerted(db)

    # ── Check 4: Shorts failed without alert ──
    created += _check_short_failed_unalerted(db)

    # ── Check 5: Videos uploaded_private too long ──
    created += _check_publish_delayed(db)

    # ── Check 5.5: A/B tests stuck in rotation phase (v31) ──
    created += _check_ab_test_stuck(db)

    # ── Check 6: Auto-resolve alerts for completed entities ──
    resolved += _auto_resolve_completed(db)
    resolved += _auto_resolve_recovery_checkpoints(db)
    resolved += _auto_resolve_stale_info(db)
    resolved += _auto_resolve_stale_warnings(db)
    resolved += _auto_resolve_orphan_alerts(db)
    resolved += _auto_resolve_stale_error_alerts(db)
    resolved += _auto_resolve_condition_alerts(db)
    resolved += _auto_resolve_upload_pending(db)
    resolved += _auto_resolve_growth_tick_stale(db)

    # ── Check 7: Platform auth/token failures (Facebook, Rumble) ──
    created += _check_platform_auth_errors(db)

    # ── Check 8: Auto-resolve platform token alerts when uploads succeed ──
    resolved += _auto_resolve_platform_tokens(db)

    # ── Check 8.5: Reconcile improvement feedback (F3-F8) with content evidence ──
    try:
        from api.services.improvement_feedback import reconcile_status
        reconcile_status(db)
    except Exception as exc:
        logger.debug("improvement feedback reconcile failed: %s", exc)

    # ── Check 9: LLM credits low/exhausted ──
    created += _check_llm_credits(db)

    # ── Check 10: Channel consecutive generation failures (v26) ──
    created += _check_channel_failure_streak(db)
    resolved += _auto_resolve_channel_failure_streak(db)

    # ── Check 11: Background loops alive (task-liveness watchdog) ──
    created += _check_tasks_alive(db)
    resolved += _auto_resolve_spam_false_positives(db)

    # ── Check 12: Videos finished but stuck in awaiting_upload ──
    created += _check_awaiting_upload_stuck(db)

    # ── Check 13: Upload retry loop (same video failing uploads) ──
    created += _check_upload_retry_loop(db)

    # ── Check 14: Last stats collection ended in error ──
    created += _check_stats_collection_failed(db)

    # ── Check 15: Shorts rendered but never uploaded ──
    created += _check_short_ready_stuck(db)

    # ── Check 16: Channel starving for content (all candidates rejected) ──
    created += _check_content_safety_starvation(db)

    # ── Check 17: Cross-platform publish failures (non-auth) ──
    created += _check_platform_publish_failed(db)

    # ── Check 18: Watchdog del backfill IA (proceso parado) ──
    try:
        from api.services.ia_marking_health import check_backfill_running
        _bf = check_backfill_running(db)
        created += 1 if _bf.get("alerted") else 0
        resolved += int(_bf.get("resolved") or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("backfill watchdog check failed: %s", exc)

    logger.info(
        "Health check: %d alerts created, %d resolved",
        created, resolved,
    )
    return {"alerts_created": created, "alerts_resolved": resolved}


def _auto_resolve_recovery_checkpoints(db) -> int:
    """Resolve a checkpoint only when a later durable checkpoint exists.

    A checkpoint is diagnostic, not a failure: resolving it merely records that
    the next review superseded it.  We never resolve on a transient stats read.
    """
    resolved = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT pa.id, pa.entity_id, pa.metadata_json
                   FROM pipeline_alerts pa
                   WHERE pa.resolved=0
                     AND pa.alert_type LIKE 'recovery_checkpoint_%'"""
            ).fetchall()
            for row in rows:
                try:
                    metadata = json.loads(row["metadata_json"] or "{}")
                    hours = int(metadata["checkpoint_hours"])
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    continue
                later = conn.execute(
                    """SELECT 1 FROM recovery_checkpoints
                       WHERE video_id=? AND checkpoint_hours>? LIMIT 1""",
                    (row["entity_id"], hours),
                ).fetchone()
                if not later:
                    continue
                conn.execute(
                    """UPDATE pipeline_alerts SET resolved=1,
                       resolved_at=datetime('now'), acknowledged=1,
                       message=COALESCE(message, '') ||
                       ' [Auto-resuelto: checkpoint posterior ejecutado]'
                       WHERE id=? AND resolved=0""", (row["id"],),
                )
                resolved += 1
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Recovery checkpoint auto-resolve failed: %s", exc)
    return resolved


def _auto_resolve_stale_info(db) -> int:
    """Retira alertas info diagnósticas antiguas para que no se acumulen.

    Solo afecta a tipos informativos de alta frecuencia (checkpoints de
    recuperación, revisiones editoriales OK, heartbeat de marcado IA). Nunca
    toca alertas critical/warning ni tipos de info accionables.
    """
    resolved = 0
    try:
        like_clause = " OR ".join(
            "alert_type LIKE ?" for _ in INFO_ALERT_RETENTION_TYPES
        )
        params = [f"{t}%" for t in INFO_ALERT_RETENTION_TYPES]
        params.append(f"-{INFO_ALERT_RETENTION_DAYS} days")
        with db._connect() as conn:
            cur = conn.execute(
                f"""UPDATE pipeline_alerts
                    SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                        message = COALESCE(message, '') ||
                          ' [Auto-resuelto: retención de alertas info]'
                    WHERE resolved = 0 AND severity = 'info'
                      AND ({like_clause})
                      AND created_at < datetime('now', ?)""",
                params,
            )
            resolved = cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Stale info auto-resolve failed: %s", exc)
    return resolved


def _auto_resolve_stale_warnings(db) -> int:
    """Retira alertas warning huérfanas (evento puntual) pasados N días.

    Red de seguridad para tipos sin condición reevaluable que, si su resolver
    específico no los cierra, quedarían abiertos indefinidamente (p. ej. un
    short cancelado por content-safety o un deploy omitido que ya no aplica).
    Nunca toca alertas critical ni tipos accionables con resolver propio.
    """
    resolved = 0
    try:
        placeholders = ",".join("?" * len(WARNING_ALERT_RETENTION_TYPES))
        params = list(WARNING_ALERT_RETENTION_TYPES)
        params.append(f"-{WARNING_ALERT_RETENTION_DAYS} days")
        with db._connect() as conn:
            cur = conn.execute(
                f"""UPDATE pipeline_alerts
                    SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                        message = COALESCE(message, '') ||
                          ' [Auto-resuelto: retención de alertas warning]'
                    WHERE resolved = 0 AND severity = 'warning'
                      AND alert_type IN ({placeholders})
                      AND created_at < datetime('now', ?)""",
                params,
            )
            resolved = cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Stale warning auto-resolve failed: %s", exc)
    return resolved


def _auto_resolve_stale_error_alerts(db) -> int:
    """Cierra diagnósticos de observabilidad ``error_*`` sin recurrencia.

    Ventana medida desde la ÚLTIMA ocurrencia (``metadata.last_seen`` que
    escribe ``_ErrorAlertSink``), no desde la creación: así una alerta que
    sigue disparando no se cierra a los 3 días, y una que dejó de ocurrir se
    cierra sola sin esperar la retención larga (antes 7 días fijos).
    """
    resolved = 0
    try:
        with db._connect() as conn:
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                       message = COALESCE(message, '') ||
                         ' [Auto-resuelto: sin recurrencia de error_*]'
                   WHERE resolved = 0
                     AND alert_type LIKE 'error\\_%' ESCAPE '\\'
                     AND datetime(COALESCE(
                           json_extract(metadata_json, '$.last_seen'),
                           created_at)) < datetime('now', ?)""",
                (f"-{ERROR_ALERT_RETENTION_DAYS} days",),
            )
            resolved = cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Stale error_* auto-resolve failed: %s", exc)
    return resolved


def _auto_resolve_condition_alerts(db) -> int:
    """Close alerts whose triggering condition has demonstrably cleared.

    These are event-style alerts with an entity: once the video is published,
    requeued, or the channel produced a new video, the warning is historical.
    """
    resolved = 0
    try:
        with db._connect() as conn:
            # publish_verify_exhausted: video now public (reconciler truth).
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                       message=COALESCE(message,'') ||
                         ' [Auto-resuelto: vídeo confirmado público]'
                   WHERE resolved=0 AND alert_type='publish_verify_exhausted'
                     AND entity_type='video' AND entity_id IN (
                       SELECT id FROM videos
                       WHERE yt_visibility='public' OR status='published'
                     )"""
            )
            resolved += cur.rowcount

            # failed: video requeued or later completed; the failure alert served
            # its purpose. Keep it for genuinely abandoned videos.
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                       message=COALESCE(message,'') ||
                         ' [Auto-resuelto: vídeo reencolado/publicado]'
                   WHERE resolved=0 AND alert_type='failed'
                     AND entity_type='video' AND entity_id IN (
                       SELECT id FROM videos
                       WHERE status IN ('published','ready')
                          OR progress_phase='queued_retry'
                     )"""
            )
            resolved += cur.rowcount

            # title_similarity_warning: video published; editorial warning is
            # historical (a changed title cannot be detected reliably here).
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                       message=COALESCE(message,'') ||
                         ' [Auto-resuelto: vídeo publicado]'
                   WHERE resolved=0 AND alert_type='title_similarity_warning'
                     AND entity_type='video' AND entity_id IN (
                       SELECT id FROM videos WHERE status='published'
                     )"""
            )
            resolved += cur.rowcount

            # topic_off_niche_deferred: a later video was produced for the
            # channel, so the starvation condition cleared.
            cur = conn.execute(
                """UPDATE pipeline_alerts AS a
                   SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                       message=COALESCE(a.message,'') ||
                         ' [Auto-resuelto: canal volvió a generar]'
                   WHERE a.resolved=0 AND a.alert_type='topic_off_niche_deferred'
                     AND a.entity_type='system' AND a.entity_id IS NOT NULL
                     AND EXISTS (
                       SELECT 1 FROM videos v
                       WHERE v.channel_id=a.entity_id
                         AND v.created_at > a.created_at
                         AND v.status IN ('generating','ready','awaiting_upload',
                                          'uploaded_private','warming','scheduled','published')
                     )"""
            )
            resolved += cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Condition auto-resolve failed: %s", exc)
    return resolved


def _auto_resolve_upload_pending(db) -> int:
    """Cierra ``upload_pending`` cuando hoy ya hay subidas o la condición cesó.

    ``upload_pending`` (info) la crea ``scripts/daily_health_report.py`` cuando
    hay 0 subidas hoy pero quedan vídeos ``awaiting_upload`` programados para
    más tarde. Deja de aplicar en cuanto hoy hay alguna subida, o cuando el
    backlog baja de 5 o ya no quedan pendientes para hoy.
    """
    try:
        with db._connect() as conn:
            open_alert = conn.execute(
                """SELECT 1 FROM pipeline_alerts
                   WHERE resolved = 0 AND alert_type = 'upload_pending' LIMIT 1"""
            ).fetchone()
            if not open_alert:
                return 0

            reason = None
            try:
                uploads_today = int(db.count_today_uploads() or 0)
            except Exception:
                uploads_today = 0
            if uploads_today > 0:
                reason = "hoy ya hay subidas"
            else:
                try:
                    row = conn.execute(
                        """SELECT
                             (SELECT COUNT(*) FROM videos WHERE status='awaiting_upload') AS backlog,
                             (SELECT COUNT(*) FROM videos
                              WHERE status='awaiting_upload'
                                AND (scheduled_upload_at IS NULL
                                     OR scheduled_upload_at >= datetime('now'))) AS pending_due"""
                    ).fetchone()
                    backlog = int(row["backlog"] or 0)
                    pending_due = int(row["pending_due"] or 0)
                    if backlog < 5 or pending_due == 0:
                        reason = "ya no hay subidas pendientes para hoy"
                except Exception:
                    # Esquemas mínimos sin scheduled_upload_at: no cerramos por
                    # "condición cesó" si no podemos comprobarla.
                    reason = None

            if not reason:
                return 0
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                       message = COALESCE(message, '') || ?
                   WHERE resolved = 0 AND alert_type = 'upload_pending'""",
                (f" [Auto-resuelto: {reason}]",),
            )
            if cur.rowcount:
                conn.commit()
            return cur.rowcount
    except Exception as exc:
        logger.warning("upload_pending auto-resolve failed: %s", exc)
        return 0


def _auto_resolve_growth_tick_stale(db) -> int:
    """Cierra ``growth_experiment_tick_stale`` si ``last_tick`` es reciente.

    El estado del experimento vive en ``system_state['growth_experiment_state_v1']``.
    Si su ``last_tick`` está dentro del umbral de frescura, la condición de
    "tick atrasado" ya cesó y la alerta se resuelve.
    """
    try:
        with db._connect() as conn:
            open_alert = conn.execute(
                """SELECT 1 FROM pipeline_alerts
                   WHERE resolved = 0
                     AND alert_type = 'growth_experiment_tick_stale' LIMIT 1"""
            ).fetchone()
            if not open_alert:
                return 0
            raw = conn.execute(
                "SELECT value FROM system_state WHERE key = 'growth_experiment_state_v1'"
            ).fetchone()
            if not raw or not raw["value"]:
                return 0
            try:
                state = json.loads(raw["value"])
            except (TypeError, ValueError):
                return 0
            last_tick = state.get("last_tick") if isinstance(state, dict) else None
            if not last_tick:
                return 0
            from api.services.growth_controller import _tick_age_info
            info = _tick_age_info(last_tick, None)
            if info.get("tick_stale"):
                return 0
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                       message = COALESCE(message, '') || ?
                   WHERE resolved = 0
                     AND alert_type = 'growth_experiment_tick_stale'""",
                (" [Auto-resuelto: tick reciente]",),
            )
            if cur.rowcount:
                conn.commit()
            return cur.rowcount
    except Exception as exc:
        logger.warning("growth tick-stale auto-resolve failed: %s", exc)
        return 0


def _auto_resolve_orphan_alerts(db) -> int:
    """Resuelve alertas activas cuya entidad (video/short) ya no existe.

    Un vídeo/short interrumpido por un reinicio puede borrarse de la BD y dejar
    sus alertas huérfanas para siempre. Sin este barrido, el panel acumula ruido
    de entidades inexistentes.
    """
    resolved = 0
    try:
        with db._connect() as conn:
            cur = conn.execute(
                """
                UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                       message = COALESCE(message, '') ||
                         ' [Auto-resuelto: entidad inexistente]'
                 WHERE resolved = 0
                   AND entity_id IS NOT NULL
                   AND (
                     (entity_type = 'video' AND entity_id NOT IN (SELECT id FROM videos))
                     OR
                     (entity_type = 'short' AND entity_id NOT IN (SELECT id FROM shorts))
                   )
                """
            )
            resolved = cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Orphan alert auto-resolve failed: %s", exc)
    return resolved


def create_alert(db, *,
                 entity_type: str,
                 entity_id: Optional[int] = None,
                 channel_id: Optional[int] = None,
                 alert_type: str,
                 severity: str = 'warning',
                 title: str,
                 message: Optional[str] = None,
                 metadata: Optional[dict] = None) -> Optional[int]:
    """Create a pipeline alert. Returns alert id or None if duplicate."""
    try:
        with db._connect() as conn:
            # ── Cooldown: suppress alert if recently resolved by user ──
            recently_resolved = conn.execute(
                """SELECT id FROM pipeline_alerts
                   WHERE entity_type = ? AND entity_id IS ? AND alert_type = ?
                     AND resolved = 1
                     AND resolved_at > datetime('now', ?)
                   LIMIT 1""",
                (entity_type, entity_id, alert_type,
                 f'-{ALERT_RESOLVE_COOLDOWN_HOURS} hours'),
            ).fetchone()
            if recently_resolved:
                return None

            # Dedup: don't create same alert for same entity if unresolved
            existing = conn.execute(
                """SELECT id FROM pipeline_alerts
                   WHERE entity_type = ? AND entity_id IS ?
                     AND alert_type = ? AND resolved = 0
                   ORDER BY created_at DESC LIMIT 1""",
                (entity_type, entity_id, alert_type),
            ).fetchone()
            if existing:
                # Reutiliza la alerta abierta: refresca título, mensaje y
                # metadata, pero conserva created_at (primera detección).
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET title = ?, message = ?, metadata_json = ?
                       WHERE id = ?""",
                    (title, message, json.dumps(metadata) if metadata else None, existing["id"]),
                )
                conn.commit()
                return None  # Not new

            cursor = conn.execute(
                """INSERT INTO pipeline_alerts
                   (entity_type, entity_id, channel_id, alert_type, severity, title, message, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entity_type, entity_id, channel_id,
                    alert_type, severity, title, message,
                    json.dumps(metadata) if metadata else None,
                ),
            )
            conn.commit()
            alert_id = cursor.lastrowid
            logger.info("Alert #%d: [%s] %s (%s/%s)", alert_id, severity, title, entity_type, entity_id)
            return alert_id
    except Exception as exc:
        logger.error("Failed to create alert: %s", exc)
        return None


def acknowledge_alert(db, alert_id: int) -> bool:
    """Mark alert as acknowledged by user."""
    try:
        with db._connect() as conn:
            conn.execute(
                "UPDATE pipeline_alerts SET acknowledged = 1 WHERE id = ?",
                (alert_id,),
            )
            conn.commit()
        return True
    except Exception:
        return False


def resolve_alert(db, alert_id: int) -> bool:
    """Mark alert as resolved."""
    try:
        with db._connect() as conn:
            row = conn.execute("SELECT alert_type, severity FROM pipeline_alerts WHERE id=?", (alert_id,)).fetchone()
            if row and (row["alert_type"] in CRITICAL_REVIEW_ALERTS or row["severity"] == "critical" and row["alert_type"].startswith("review_")):
                return False
            conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now')
                   WHERE id = ?""",
                (alert_id,),
            )
            conn.commit()
        return True
    except Exception:
        return False


def resolve_all_alerts(db, severity: Optional[str] = None) -> int:
    """Bulk-resolve unresolved alerts, optionally filtered by severity.
    Returns the number of rows updated."""
    try:
        with db._connect() as conn:
            if severity:
                sql = """UPDATE pipeline_alerts
                         SET resolved = 1, resolved_at = datetime('now'),
                             acknowledged = 1
                         WHERE resolved = 0 AND severity = ?
                           AND alert_type NOT IN ('review_visibility_mismatch','review_exact_duplicate')"""
                cur = conn.execute(sql, (severity,))
            else:
                sql = """UPDATE pipeline_alerts
                         SET resolved = 1, resolved_at = datetime('now'),
                             acknowledged = 1
                         WHERE resolved = 0
                           AND alert_type NOT IN ('review_visibility_mismatch','review_exact_duplicate')"""
                cur = conn.execute(sql)
            conn.commit()
            return cur.rowcount
    except Exception:
        return 0


# ═══════════════════════════════════════════════════════════════
# Internal health checks
# ═══════════════════════════════════════════════════════════════

def _resolve_stuck_alert(conn, video_id: int) -> int:
    """Cierra la alerta 'stuck' de un vídeo que en realidad está progresando."""
    try:
        cur = conn.execute(
            """UPDATE pipeline_alerts
               SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                   message = COALESCE(message, '') ||
                     ' [Auto-resuelto: fase viva (heartbeat fresco)]'
               WHERE entity_type = 'video' AND entity_id = ?
                 AND alert_type = 'stuck' AND resolved = 0""",
            (video_id,),
        )
        return cur.rowcount
    except Exception:
        return 0


def _check_video_phase_stuck(db) -> int:
    """Alert on videos stuck in generating status with no progress."""
    created = 0
    try:
        with db._connect() as conn:
            # Get videos that are in 'generating' status and haven't had
            # a lifecycle event in the last N minutes (varies by phase)
            rows = conn.execute(
                """SELECT v.id, v.canal, v.channel_id, v.progress_phase, v.progress,
                          g.id as job_id, g.last_heartbeat_at, g.pipeline_phase
                   FROM videos v
                   LEFT JOIN generation_jobs g ON g.video_id = v.id AND g.status = 'running'
                   WHERE v.status = 'generating'
                   ORDER BY v.id"""
            ).fetchall()

            for row in rows:
                phase = row["progress_phase"] or "unknown"
                entity_type = "video"
                timeout = PHASE_TIMEOUTS.get((entity_type, phase), 60)

                # Edad del heartbeat: una fase larga pero viva NO está atascada.
                hb_age_min = None
                if row["last_heartbeat_at"]:
                    try:
                        hb = datetime.strptime(row["last_heartbeat_at"], "%Y-%m-%d %H:%M:%S")
                        hb_age_min = (_utcnow() - hb).total_seconds() / 60
                    except (ValueError, TypeError):
                        hb_age_min = None
                heartbeat_alive = (
                    hb_age_min is not None and hb_age_min <= STUCK_HEARTBEAT_STALE_MIN
                )

                # Check last lifecycle event for this phase
                last_event = conn.execute(
                    """SELECT created_at, status FROM lifecycle_events
                       WHERE entity_type = 'video' AND entity_id = ?
                         AND phase = ? AND event LIKE '%started%'
                       ORDER BY created_at DESC LIMIT 1""",
                    (row["id"], phase),
                ).fetchone()

                stuck = False
                reason = ""
                meta = {"phase": phase}
                if not last_event:
                    # No start event logged yet — check job heartbeat
                    if hb_age_min is not None and hb_age_min > timeout:
                        stuck = True
                        meta = {"phase": phase, "stuck_minutes": int(hb_age_min),
                                "job_id": row["job_id"]}
                        reason = (f"No progress for {int(hb_age_min)} min "
                                  f"(timeout: {timeout} min)")
                else:
                    # Start event exists: alerta solo si superó el timeout Y el
                    # heartbeat está congelado (si no, el render sigue vivo).
                    try:
                        started_at = datetime.strptime(
                            last_event["created_at"][:19], "%Y-%m-%d %H:%M:%S")
                        elapsed_min = (_utcnow() - started_at).total_seconds() / 60
                        if (elapsed_min > timeout and last_event["status"] == "started"
                                and not heartbeat_alive):
                            stuck = True
                            meta = {"phase": phase, "elapsed_minutes": int(elapsed_min)}
                            reason = (f"Phase started {int(elapsed_min)} min ago "
                                      f"(timeout: {timeout} min)")
                    except (ValueError, TypeError):
                        pass

                if stuck:
                    created += _maybe_create_alert(
                        db, conn, "video", row["id"], row["channel_id"],
                        "stuck", "warning",
                        f"Video #{row['id']} stuck in phase '{phase}'",
                        reason, meta,
                    )
                elif heartbeat_alive:
                    # La fase avanza (heartbeat fresco): no hay atasco, cierra
                    # cualquier alerta previa (p. ej. falso positivo de render largo).
                    _resolve_stuck_alert(conn, row["id"])
            conn.commit()
    except Exception as exc:
        logger.warning("Video stuck check failed: %s", exc)
    return created


def _check_short_stuck(db) -> int:
    """Alert on shorts stuck in rendering/generating."""
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT s.id, s.channel_id, s.status, s.type,
                          ss.scheduled_at
                   FROM shorts s
                   LEFT JOIN shorts_planned_slots ss ON ss.short_id = s.id AND ss.status = 'running'
                   WHERE s.status IN ('extracting', 'rendering', 'uploading')
                   ORDER BY s.id"""
            ).fetchall()

            for row in rows:
                status_val = row["status"]
                phase_map = {
                    "extracting": "extract",
                    "rendering": "render",
                    "uploading": "upload",
                }
                phase = phase_map.get(status_val, "render")
                timeout = PHASE_TIMEOUTS.get(("short", phase), 60)

                last_event = conn.execute(
                    """SELECT created_at, status FROM lifecycle_events
                       WHERE entity_type = 'short' AND entity_id = ?
                         AND event LIKE '%started%'
                       ORDER BY created_at DESC LIMIT 1""",
                    (row["id"],),
                ).fetchone()

                if last_event:
                    try:
                        started_at = datetime.strptime(last_event["created_at"][:19], "%Y-%m-%d %H:%M:%S")
                        elapsed_min = (_utcnow() - started_at).total_seconds() / 60
                        if elapsed_min > timeout and last_event["status"] == "started":
                            created += _maybe_create_alert(
                                db, conn, "short", row["id"], row["channel_id"],
                                "stuck", "warning",
                                f"Short #{row['id']} stuck in '{status_val}'",
                                f"Stuck for {int(elapsed_min)} min (timeout: {timeout} min)",
                                {"status": status_val, "elapsed_minutes": int(elapsed_min)},
                            )
                    except (ValueError, TypeError):
                        pass
    except Exception as exc:
        logger.warning("Short stuck check failed: %s", exc)
    return created


def _check_generation_progress_freeze(db) -> int:
    """Alerta cuando un long-form running deja de avanzar (fase+progreso congelados).

    Complementa ``_check_video_phase_stuck``: ese se fía del heartbeat, que sigue
    latiendo aunque un render/concat distribuido delegado esté encallado (el
    worker solo espera al motor), de modo que la fase congelada nunca alertaba.
    Aquí se guarda en ``system_state['gen_stall_watch']`` la firma
    ``phase|pipeline_phase|progress`` de cada job y se alerta si no cambia en
    ``GENERATION_STALL_MIN`` minutos, sin mirar el heartbeat.

    Al avanzar (o desaparecer el job) se resuelve la alerta previa. Pasado
    ``WORKER_STALL_TIMEOUT_MIN`` (default 60 min) con un worker vivo verificado,
    se mata el worker y el job se marca reintentable (ver
    ``api/services/worker_stall_guard.py``); el kill se ejecuta fuera de la
    conexión del snapshot para no retener el lock de escritura de SQLite.
    """
    if not GENERATION_STALL_WATCH:
        return 0
    created = 0
    kill_candidates: list[tuple[int, int | None, float]] = []
    try:
        now = _utcnow()
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT g.id AS job_id, g.video_id, g.channel_id, g.phase,
                          g.pipeline_phase, g.progress
                   FROM generation_jobs g
                   WHERE g.status = 'running'
                     AND g.action NOT IN ('generate_native_short', 'generate_clip_short',
                                          'generate_standalone_short', 'upload_only')"""
            ).fetchall()

            snap_row = conn.execute(
                "SELECT value FROM system_state WHERE key = 'gen_stall_watch'"
            ).fetchone()
            try:
                snap = json.loads(snap_row["value"]) if snap_row and snap_row["value"] else {}
            except (TypeError, ValueError):
                snap = {}
            if not isinstance(snap, dict):
                snap = {}

            active_ids = set()
            for row in rows:
                jid = str(row["job_id"])
                active_ids.add(jid)
                sig = (f"{row['phase'] or ''}|{row['pipeline_phase'] or ''}|"
                       f"{row['progress']}")
                entry = snap.get(jid)
                if not entry or entry.get("sig") != sig:
                    # Avanzó (o es la primera vez): reinicia el reloj y cierra
                    # cualquier alerta de estancamiento previa de este vídeo.
                    snap[jid] = {"sig": sig,
                                 "since": now.strftime("%Y-%m-%d %H:%M:%S"),
                                 "video_id": row["video_id"]}
                    if row["video_id"]:
                        conn.execute(
                            """UPDATE pipeline_alerts SET resolved = 1,
                                   resolved_at = datetime('now')
                               WHERE entity_type = 'video' AND entity_id = ?
                                 AND alert_type = 'generation_stalled'
                                 AND resolved = 0""",
                            (row["video_id"],),
                        )
                    continue

                try:
                    since = datetime.strptime(entry["since"][:19], "%Y-%m-%d %H:%M:%S")
                except (ValueError, TypeError, KeyError):
                    since = now
                stalled_min = (now - since).total_seconds() / 60.0
                phase_key = str(row["phase"] or "").lower()
                stall_threshold = GENERATION_STALL_MIN_BY_PHASE.get(
                    phase_key, GENERATION_STALL_MIN,
                )
                severity = (
                    "warning" if phase_key in GENERATION_STALL_WARNING_PHASES
                    else "critical"
                )
                if stalled_min >= stall_threshold and row["video_id"]:
                    created += _maybe_create_alert(
                        db, conn, "video", row["video_id"], row["channel_id"],
                        "generation_stalled", severity,
                        f"Video #{row['video_id']} sin avanzar {int(stalled_min)} min",
                        (f"Job #{row['job_id']} fase '{row['phase']}/"
                         f"{row['pipeline_phase']}' congelada en {row['progress']}% "
                         f"durante {int(stalled_min)} min (worker vivo pero sin "
                         f"avanzar; posible subproceso distribuido encallado)."),
                        {"job_id": row["job_id"], "phase": row["phase"],
                         "pipeline_phase": row["pipeline_phase"],
                         "progress": row["progress"],
                         "stalled_minutes": int(stalled_min)},
                    )
                # ── Kill + requeue a long-frozen job with a verified live worker ──
                # El heartbeat del worker sigue latiendo aunque su hilo principal
                # esté colgado, así que el detector de huérfanos no lo toca. Si la
                # firma de progreso no cambia durante WORKER_STALL_TIMEOUT_MIN
                # (default 60 min), matamos el worker y marcamos el job como
                # reintentable (bounded por MAX_RETRY_ATTEMPTS).
                try:
                    from api.services import worker_stall_guard as _wsg
                    kill_at = _wsg.effective_timeout_min(stall_threshold)
                    if _wsg.kill_enabled() and stalled_min >= kill_at:
                        # Evita reintentos de kill cada 90s si el PID no es
                        # verificable o el kill no cambió el estado.
                        last_kill = entry.get("kill_attempt_at", "")
                        try:
                            last_kill_age = (
                                now - datetime.strptime(last_kill[:19], "%Y-%m-%d %H:%M:%S")
                            ).total_seconds()
                        except Exception:
                            last_kill_age = 1e9
                        if last_kill_age >= 300:
                            entry["kill_attempt_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
                            snap[jid] = entry
                            kill_candidates.append((
                                row["job_id"], row["video_id"], stalled_min,
                            ))
                except Exception as _kill_exc:
                    logger.warning(
                        "Stalled-worker kill check failed for job #%s: %s",
                        row["job_id"], _kill_exc,
                    )

            # Olvida jobs que ya no están running y cierra su alerta de
            # estancamiento. Antes solo se borraba la entrada: si el job fallaba
            # o terminaba, 'generation_stalled' quedaba abierta para siempre
            # (video #2738, 22-oct-2026).
            for jid in list(snap.keys()):
                if jid in active_ids:
                    continue
                vid = (snap.get(jid) or {}).get("video_id")
                if not vid:
                    try:
                        _jr = conn.execute(
                            "SELECT video_id FROM generation_jobs WHERE id=?",
                            (int(jid),),
                        ).fetchone()
                        vid = _jr["video_id"] if _jr else None
                    except Exception:
                        vid = None
                if vid:
                    try:
                        conn.execute(
                            """UPDATE pipeline_alerts SET resolved = 1,
                                   resolved_at = datetime('now')
                               WHERE entity_type = 'video' AND entity_id = ?
                                 AND alert_type = 'generation_stalled'
                                 AND resolved = 0""",
                            (vid,),
                        )
                    except Exception:
                        pass
                snap.pop(jid, None)

            conn.execute(
                "INSERT OR REPLACE INTO system_state(key, value, updated_at) "
                "VALUES ('gen_stall_watch', ?, datetime('now'))",
                (json.dumps(snap),),
            )
            conn.commit()

        # Kill + requeue AFTER releasing the snapshot connection (avoids
        # SQLite write-lock contention with the guard's own DB updates).
        if kill_candidates:
            from api.services import worker_stall_guard as _wsg
            for _job_id, _video_id, _stalled_min in kill_candidates:
                try:
                    _wsg.handle_stalled_job(
                        db, {"job_id": _job_id, "video_id": _video_id},
                        _stalled_min,
                    )
                except Exception as _kill_exc:
                    logger.warning(
                        "Stalled-worker kill failed for job #%s: %s",
                        _job_id, _kill_exc,
                    )
    except Exception as exc:
        logger.warning("Generation progress freeze check failed: %s", exc)
    return created


def _check_video_failed_unalerted(db) -> int:
    """Alert on videos with error status that don't have an alert yet."""
    created = 0
    try:
        with db._connect() as conn:
            # Join the LATEST failed generation_jobs row per video. A video can
            # accumulate many failed job rows (retries, restarts); a plain LEFT
            # JOIN picks an arbitrary row and produces misleading alert messages
            # (e.g. "Unknown error" when the real cause was an OOM abort).
            rows = conn.execute(
                """SELECT v.id, v.channel_id, v.canal, v.progress_phase,
                          v.error_message as video_error,
                          g.error_msg, g.id as job_id
                   FROM videos v
                   JOIN generation_jobs g ON g.video_id = v.id
                     AND g.id = (
                         SELECT MAX(g2.id) FROM generation_jobs g2
                         WHERE g2.video_id = v.id AND g2.status = 'failed'
                     )
                    WHERE v.status = 'error'
                      AND v.id NOT IN (
                          -- Cualquier alerta 'failed' previa (resuelta O no):
                          -- un fallo terminal ya reportado al operador no debe
                          -- re-alertarse cada 24h (bucle de fatiga). Sin esto,
                          -- los vídeos en 'error' permanente (sin reintento)
                          -- re-creaban la alerta tras el cooldown de 24h.
                          SELECT entity_id FROM pipeline_alerts
                          WHERE entity_type = 'video'
                          AND alert_type = 'failed'
                      )
                      AND v.created_at > datetime('now', '-7 days')
                    ORDER BY v.id DESC LIMIT 20"""
            ).fetchall()

            for row in rows:
                error_msg = row["error_msg"] or "Unknown error"
                error_lower = error_msg.lower()

                # ── Transitorio por reinicio: job con error_msg vacío y vídeo
                # marcado 'interrupted' por el startup-recovery. Antes generaba
                # alertas críticas espurias "Unknown error" (fix ago 2026: el
                # worker muerto por SIGTERM/SIGKILL no siempre escribe el
                # error_msg del job; el recovery marca el vídeo 'interrupted').
                # Coherente con TRANSIENT_SKIP_PATTERNS ("server restarted").
                if not row["error_msg"] and (row["progress_phase"] or "") == "interrupted":
                    continue

                # ── Recuperado por Glass Box: el job falló con error_msg vacío
                # ("Unknown error") pero el vídeo fue reencolado. No es un fallo
                # vigente → no crear alerta crítica espuria.
                if "__glass_box_recovered__" in (row["video_error"] or ""):
                    continue

                # Skip transient/intentional failures (no alert).
                if any(p in error_lower for p in TRANSIENT_SKIP_PATTERNS):
                    continue

                # Demote environment/resource failures to warning.
                severity = "critical"
                if any(p in error_lower for p in ENV_DEMOTE_PATTERNS):
                    severity = "warning"

                first_line = error_msg.split('\n')[0].strip()
                short_msg = first_line[:100] + "..." if len(first_line) > 100 else first_line
                created += _maybe_create_alert(
                    db, conn, "video", row["id"], row["channel_id"],
                    "failed", severity,
                    f"Video #{row['id']} failed: {short_msg}",
                    error_msg,
                    {"phase": row["progress_phase"], "job_id": row["job_id"]},
                )
    except Exception as exc:
        logger.warning("Video failed check failed: %s", exc)
    return created


def _check_short_failed_unalerted(db) -> int:
    """Alert on failed shorts without alerts."""
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT s.id, s.channel_id, s.type, s.error_message
                   FROM shorts s
                   WHERE s.status = 'failed'
                     AND s.id NOT IN (
                         SELECT entity_id FROM pipeline_alerts
                         WHERE entity_type = 'short' AND resolved = 0
                         AND alert_type = 'failed'
                     )
                     AND s.created_at > datetime('now', '-7 days')
                   ORDER BY s.id DESC LIMIT 20"""
            ).fetchall()

            for row in rows:
                error_msg = row["error_message"] or "Unknown error"
                short_msg = error_msg[:80] + "..." if len(error_msg) > 80 else error_msg
                created += _maybe_create_alert(
                    db, conn, "short", row["id"], row["channel_id"],
                    "failed", "critical",
                    f"Short #{row['id']} ({row['type']}) failed: {short_msg}",
                    error_msg,
                    {"type": row["type"]},
                )
    except Exception as exc:
        logger.warning("Short failed check failed: %s", exc)
    return created


def _check_publish_delayed(db) -> int:
    """Warn about videos stuck in uploaded_private state too long."""
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT v.id, v.channel_id, v.titulo_final, v.uploaded_at, v.target_public_at
                   FROM videos v
                   WHERE v.status = 'uploaded_private'
                     AND v.uploaded_at < datetime('now', ?)
                     -- v26: Only alert if target_public_at has already passed.
                     -- Videos with future targets are correctly waiting for YouTube's
                     -- native scheduledPublishTime to fire; these are NOT stuck.
                     AND (v.target_public_at IS NULL
                          OR v.target_public_at < datetime('now'))
                     AND v.id NOT IN (
                         SELECT entity_id FROM pipeline_alerts
                         WHERE entity_type = 'video' AND resolved = 0
                         AND alert_type = 'publish_delayed'
                     )
                   ORDER BY v.uploaded_at""",
                (f'-{PUBLISH_DELAY_THRESHOLD_HOURS} hours',),
            ).fetchall()

            for row in rows:
                title = row["titulo_final"] or f"Video #{row['id']}"
                created += _maybe_create_alert(
                    db, conn, "video", row["id"], row["channel_id"],
                    "publish_delayed", "warning",
                    f"Video '{title[:60]}' no se ha publicado",
                    f"Subido como privado hace >{PUBLISH_DELAY_THRESHOLD_HOURS}h. Target: {row['target_public_at'] or 'N/A'}",
                    {"uploaded_at": row["uploaded_at"], "target_public_at": row["target_public_at"]},
                )
    except Exception as exc:
        logger.warning("Publish delayed check failed: %s", exc)
    return created


def _ab_testing_enabled(db) -> bool:
    """True si el A/B testing está activo (global o por canal).

    Cuando está apagado no hay worker que ejecute el second check: alertar de
    tests "stuck" es una falsa alarma (pasó en nov 2026 con ENABLE_AB_TESTING=false).
    """
    try:
        from config.settings import ENABLE_AB_TESTING as global_flag
    except Exception:
        global_flag = False
    if global_flag:
        return True
    try:
        with db._connect() as conn:
            rows = conn.execute("SELECT config_json FROM channels").fetchall()
        for row in rows:
            try:
                cfg = json.loads(row[0] or "{}")
            except Exception:
                continue
            if cfg.get("ENABLE_AB_TESTING"):
                return True
    except Exception:
        pass
    return False


def _check_ab_test_stuck(db) -> int:
    """Alert on A/B tests stuck in rotation phase >72h without second check.

    Detects videos that had their title or thumbnail changed via A/B testing
    but haven't progressed to the second check phase within 72 hours. This
    usually indicates the ABTestWorker is not running or has crashed.

    Se saltan los vídeos ya publicados (el test solo tiene sentido mientras el
    vídeo está en calentamiento) y el chequeo entero si ENABLE_AB_TESTING está
    apagado.
    """
    created = 0
    if not _ab_testing_enabled(db):
        # A/B testing apagado: las alertas pendientes son falsas por definición.
        try:
            n = db.resolve_alerts(alert_type="ab_test_stuck")
            if n:
                logger.info("ab_test_stuck: %d alerta(s) resueltas (A/B testing apagado)", n)
        except Exception as exc:
            logger.debug("ab_test_stuck resolve skip: %s", exc)
        return 0
    try:
        with db._connect() as conn:
            rows = conn.execute("""
                SELECT vab.id, vab.video_id, vab.channel_id, vab.phase,
                       vab.yt_video_id, vab.title_rotated_at, vab.thumbnail_rotated_at,
                       v.titulo_final, ch.slug as channel_slug
                FROM video_ab_tests vab
                JOIN videos v ON vab.video_id = v.id
                JOIN channels ch ON vab.channel_id = ch.id
                WHERE vab.phase IN ('title_rotated', 'thumbnail_rotated')
                  AND COALESCE(v.status, '') NOT IN ('published', 'discarded')
                  AND (
                    (vab.phase = 'title_rotated' AND vab.title_rotated_at IS NOT NULL AND vab.title_rotated_at < datetime('now', '-72 hours'))
                    OR
                    (vab.phase = 'thumbnail_rotated' AND vab.thumbnail_rotated_at IS NOT NULL AND vab.thumbnail_rotated_at < datetime('now', '-72 hours'))
                  )
            """).fetchall()
            
            for row in rows:
                row_dict = dict(row)
                video_id = row_dict["video_id"]
                channel_id = row_dict["channel_id"]
                phase = row_dict["phase"]
                yt_id = row_dict.get("yt_video_id", "?")
                rotated_at = row_dict.get("title_rotated_at") or row_dict.get("thumbnail_rotated_at") or "?"
                what_changed = "título" if phase == "title_rotated" else "miniatura"
                
                create_alert(
                    db,
                    entity_type='video',
                    entity_id=video_id,
                    channel_id=channel_id,
                    alert_type='ab_test_stuck',
                    severity='warning',
                    title=f'A/B test stuck en {phase} para video {video_id}',
                    message=(
                        f'El test del video {video_id} (YT: {yt_id}) '
                        f'lleva >72h en fase {phase} desde {rotated_at}. '
                        f'Se cambió el {what_changed} pero nunca se ejecutó el second check. '
                        f'Verificar que ENABLE_AB_TESTING=true y que el scheduler está corriendo.'
                    ),
                )
                created += 1
    except Exception as exc:
        logger.warning("AB test stuck check failed: %s", exc)
    return created


def _auto_resolve_completed(db) -> int:
    """Auto-resolve alerts for entities that have since completed successfully."""
    resolved = 0
    try:
        with db._connect() as conn:
            # A deliberate reassemble cancellation leaves the video in error
            # while a replacement job is queued.  It is operationally being
            # retried, not a new terminal failure.
            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                   WHERE pa.resolved = 0 AND pa.alert_type = 'failed'
                     AND (v.error_message LIKE '%operator%'
                          OR pa.message LIKE '%operator%')
                     AND (v.error_message LIKE '%reintent%'
                          OR pa.message LIKE '%reintent%')
                     AND EXISTS (
                         SELECT 1 FROM generation_jobs gj
                         WHERE gj.video_id = v.id
                           AND gj.action = 'reassemble'
                           AND gj.status IN ('queued', 'running')
                     )"""
            ).fetchall()
            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: reintento de reassemble en cola]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # ── Fallo transitorio ya reencolado ──────────────────────────────
            # Un `failed`/`error_*` deja de ser vigente en cuanto el worker
            # programa un reintento (progress_phase='queued_retry' o un job
            # queued/running para el vídeo). Antes la alerta seguía CRÍTICA
            # hasta que el vídeo terminaba (o 7 días), aunque el reintento ya
            # estuviera en marcha: el operador veía fallos que el sistema ya
            # estaba resolviendo solo (#2760/#2761).
            rows = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id
                   WHERE pa.entity_type = 'video' AND pa.resolved = 0
                     AND (pa.alert_type = 'failed' OR pa.alert_type LIKE 'error_%')
                     AND (
                       v.progress_phase = 'queued_retry'
                       OR EXISTS (
                         SELECT 1 FROM generation_jobs gj
                         WHERE gj.video_id = v.id
                           AND gj.status IN ('queued', 'running')
                       )
                     )"""
            ).fetchall()
            for alert in rows:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: reintento en curso]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # ── Agrupar diagnósticos derivados bajo la alerta canónica ──────
            # Un mismo fallo genera 'failed' + 'error_<módulo>' (worker,
            # orchestrator...). Para el operador son el MISMO problema: se
            # conserva 'failed' como alerta activa y los derivados pasan a
            # resueltos con la nota de agrupación (sin perder el traceback).
            rows = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   WHERE pa.resolved = 0
                     AND pa.entity_type IN ('video', 'short')
                     AND pa.alert_type LIKE 'error_%'
                     AND EXISTS (
                       SELECT 1 FROM pipeline_alerts f
                       WHERE f.resolved = 0
                         AND f.alert_type = 'failed'
                         AND f.entity_type = pa.entity_type
                         AND f.entity_id = pa.entity_id
                     )"""
            ).fetchall()
            for alert in rows:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Agrupado: mismo fallo que la alerta failed]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve alerts for videos that are now uploaded/published.
            # Incluye 'failed': si el vídeo ya no está en 'error' (p.ej. recuperado
            # por Glass Box y reencolado), el fallo que originó la alerta ya no es
            # vigente. Antes las alertas 'failed' quedaban eternas tras una
            # recuperación (bug 2026-09-15).
            alerts = conn.execute(
                """SELECT pa.id, pa.entity_id, pa.alert_type
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                    WHERE pa.resolved = 0
                      AND v.status NOT IN ('error', 'generating', 'draft', 'validation_failed')
                      AND (
                        pa.alert_type IN ('stuck', 'timeout', 'awaiting_upload_stuck', 'failed', 'packaging_invalid')
                        OR pa.alert_type LIKE 'error_%'
                      )"""
            ).fetchall()

            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resolved: video completed]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve long-form visibility mismatches once DB and YouTube agree
            # again (p.ej. el verificador de publicación actualizó privacy_status
            # a 'public'). Sin esto, un lag benigno ya curado dejaba la alerta
            # crítica abierta para siempre.
            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                    WHERE pa.resolved = 0
                      AND pa.alert_type = 'longform_visibility_mismatch'
                      AND v.yt_visibility IS NOT NULL
                      AND v.yt_visibility != ''
                      AND lower(v.yt_visibility) = lower(COALESCE(v.privacy_status, ''))"""
            ).fetchall()

            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resolved: visibilidad BD=YouTube]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve alerts for shorts that are now published
            alerts = conn.execute(
                """SELECT pa.id, pa.entity_id, pa.alert_type
                   FROM pipeline_alerts pa
                   JOIN shorts s ON s.id = pa.entity_id AND pa.entity_type = 'short'
                   WHERE pa.resolved = 0
                     AND s.status = 'published'
                     AND pa.alert_type IN ('stuck', 'timeout')"""
            ).fetchall()

            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resolved: short published]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve publish_delayed alerts for videos that are now public.
            # These alerts were created while the video was stuck in
            # uploaded_private, but the video later published (natively via
            # YouTube scheduledPublishTime or a manual resume). Without this,
            # they linger unresolved forever.
            alerts = conn.execute(
                """SELECT pa.id, pa.entity_id, pa.alert_type
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                   WHERE pa.resolved = 0
                     AND v.status IN ('published', 'uploaded', 'ready')
                     AND pa.alert_type = 'publish_delayed'"""
            ).fetchall()

            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resolved: video published]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve publish_not_detected alerts for videos that did finally
            # go public (e.g. a previously-unlisted orphan that was published
            # manually). These are only resolved once status = 'published';
            # an 'uploaded'/unlisted video is still genuinely unconfirmed.
            alerts = conn.execute(
                """SELECT pa.id, pa.entity_id, pa.alert_type
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                   WHERE pa.resolved = 0
                     AND v.status = 'published'
                     AND pa.alert_type = 'publish_not_detected'"""
            ).fetchall()

            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resolved: video published]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Resolve auto-mark IA failures once the video/short is finally
            # marked (or the video no longer exists on YouTube, making the mark
            # moot). Without this the warning lingers after the backfill fixes it.
            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                   WHERE pa.resolved = 0
                     AND pa.alert_type = 'altered_content_mark_failed'
                     AND (COALESCE(v.manual_altered_content_done, 0) = 1
                          OR v.status IN ('deleted_on_yt', 'discarded', 'removed')
                          OR lower(COALESCE(v.yt_visibility, '')) IN ('removed', 'unavailable'))"""
            ).fetchall()
            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: marcado IA realizado o vídeo ya no en YouTube]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN shorts s ON s.id = pa.entity_id AND pa.entity_type = 'short'
                   WHERE pa.resolved = 0
                     AND pa.alert_type = 'altered_content_mark_failed'
                     AND (COALESCE(s.manual_altered_content_done, 0) = 1
                          OR s.status IN ('deleted_on_yt', 'discarded'))"""
            ).fetchall()
            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: marcado IA realizado o short ya no en YouTube]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            # Variante channel/global de altered_content_mark_failed: se creaba
            # cuando el ítem no estaba en `videos` (p. ej. un short antes del fix).
            # Se resuelve cuando el ítem referenciado (metadata.video_id) ya está
            # marcado o ya no está en YouTube. Sin esto, la alerta quedaba eterna
            # porque el resolver por id solo cubría entity_type video/short.
            try:
                alerts = conn.execute(
                    """SELECT id, metadata_json FROM pipeline_alerts
                       WHERE resolved = 0
                         AND alert_type = 'altered_content_mark_failed'
                         AND entity_type NOT IN ('video', 'short')"""
                ).fetchall()
                for alert in alerts:
                    try:
                        yt_id = (json.loads(alert["metadata_json"] or "{}") or {}).get("video_id")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        yt_id = None
                    if not yt_id:
                        continue
                    item = conn.execute(
                        """SELECT manual_altered_content_done AS done, status, yt_visibility
                           FROM videos WHERE yt_video_id=? LIMIT 1""", (yt_id,)
                    ).fetchone()
                    if item is None:
                        item = conn.execute(
                            """SELECT manual_altered_content_done AS done, status, yt_visibility
                               FROM shorts WHERE youtube_id=? LIMIT 1""", (yt_id,)
                        ).fetchone()
                    if item is None:
                        continue
                    marked = int(item["done"] or 0) == 1
                    gone = str(item["status"] or "") in ("deleted_on_yt", "discarded", "removed") \
                        or str(item["yt_visibility"] or "").lower() in ("removed", "unavailable")
                    if not (marked or gone):
                        continue
                    conn.execute(
                        """UPDATE pipeline_alerts
                           SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                               message = COALESCE(message, '') ||
                                 ' [Auto-resuelto: marcado IA realizado o ítem ya no en YouTube]'
                           WHERE id = ?""",
                        (alert["id"],),
                    )
                    resolved += 1
            except Exception as exc:  # noqa: BLE001
                # Esquemas reducidos (tests) pueden no tener youtube_id/yt_visibility
                # en shorts: no debe abortar el resto de auto-resolves.
                logger.debug("Channel altered-mark auto-resolve skipped: %s", exc)

            # Resuelve diagnósticos agregados de observabilidad (error_*) cuyo
            # run ya terminó. La causa terminal real, si existe, la conserva su
            # propia alerta 'failed'.
            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN videos v ON v.id = pa.entity_id AND pa.entity_type = 'video'
                   WHERE pa.resolved = 0
                     AND pa.alert_type LIKE 'error_%'
                     AND v.status NOT IN ('error', 'generating', 'draft', 'validation_failed')"""
            ).fetchall()
            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: run del vídeo terminado]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            alerts = conn.execute(
                """SELECT pa.id
                   FROM pipeline_alerts pa
                   JOIN shorts s ON s.id = pa.entity_id AND pa.entity_type = 'short'
                   WHERE pa.resolved = 0
                     AND pa.alert_type LIKE 'error_%'
                     AND s.status IN ('published', 'discarded', 'deleted_on_yt', 'cancelled')"""
            ).fetchall()
            for alert in alerts:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: run del short terminado]'
                       WHERE id = ?""",
                    (alert["id"],),
                )
                resolved += 1

            conn.commit()
    except Exception as exc:
        logger.warning("Auto-resolve failed: %s", exc)
    return resolved


def _check_platform_auth_errors(db) -> int:
    """Alert when cross-platform uploads fail with authentication errors.

    Scans platform_videos for recent failures matching token expiration,
    invalid credentials, or permission-denied patterns (HTTP 401/403).
    Creates one alert per channel+platform combination via system alerts
    with entity_id = channel_id for per-channel dedup.
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT pv.channel_id, pv.platform, pv.error_message,
                          pv.created_at, ch.name as channel_name, ch.slug
                   FROM platform_videos pv
                   JOIN channels ch ON ch.id = pv.channel_id
                   WHERE pv.status = 'failed'
                     AND (
                         pv.error_message LIKE '%token%'
                         OR pv.error_message LIKE '%401%'
                         OR pv.error_message LIKE '%403%'
                         OR pv.error_message LIKE '%auth%'
                         OR pv.error_message LIKE '%expired%'
                         OR pv.error_message LIKE '%permission%'
                         OR pv.error_message LIKE '%invalid%'
                         OR pv.error_message LIKE '%Not authenticated%'
                         OR pv.error_message LIKE '%credentials%'
                     )
                     AND pv.created_at > datetime('now', '-14 days')
                   ORDER BY pv.created_at DESC
                """
            ).fetchall()

            for row in rows:
                alert_type = f"platform_token_expired_{row['platform']}"
                channel_id = row["channel_id"]

                # Dedup: already an unresolved alert for this channel+platform?
                existing = conn.execute(
                    """SELECT id FROM pipeline_alerts
                       WHERE entity_type = 'system'
                         AND entity_id = ?
                         AND alert_type = ?
                         AND resolved = 0
                       LIMIT 1""",
                    (channel_id, alert_type),
                ).fetchone()
                if existing:
                    # Update message to reflect latest error
                    conn.execute(
                        "UPDATE pipeline_alerts SET message = ? WHERE id = ?",
                        (_build_platform_token_message(row), existing["id"]),
                    )
                    continue

                # Was there a successful upload AFTER this failure?
                success = conn.execute(
                    """SELECT id FROM platform_videos
                       WHERE channel_id = ? AND platform = ?
                         AND status = 'published'
                         AND uploaded_at > ?
                       LIMIT 1""",
                    (channel_id, row["platform"], row["created_at"]),
                ).fetchone()
                if success:
                    continue  # already fixed

                # Create alert
                platform_label = row["platform"].title()
                ch_name = row["channel_name"] or "?"
                title = f"Token de {platform_label} expirado/revocado — {ch_name}"
                message = _build_platform_token_message(row)
                metadata = {
                    "platform": row["platform"],
                    "channel_slug": row["slug"],
                    "last_error": row["error_message"][:500] if row["error_message"] else "",
                }

                created += _maybe_create_alert(
                    db, conn,
                    entity_type="system",
                    entity_id=channel_id,
                    channel_id=channel_id,
                    alert_type=alert_type,
                    severity="critical",
                    title=title,
                    message=message,
                    metadata=metadata,
                )

            conn.commit()
    except Exception as exc:
        logger.warning("Platform auth check failed: %s", exc)
    return created


# ═══════════════════════════════════════════════════════════════
# Check 17: Cross-platform publish failures (non-auth)
# ═══════════════════════════════════════════════════════════════

# Patrones que ya cubre _check_platform_auth_errors (no duplicar alertas).
_PLATFORM_AUTH_PATTERNS = (
    "token", "401", "403", "auth", "expired", "permission",
    "invalid", "not authenticated", "credentials",
)


def _build_platform_failed_message(row: dict) -> str:
    """Build a human-readable alert message for a non-auth platform failure."""
    platform = row["platform"].title()
    ch_name = row.get("channel_name") or "?"
    error = (row.get("error_message") or "Error desconocido")[:300]
    return (
        f"El último intento de publicar en {platform} para el canal "
        f"«{ch_name}» falló (error no-auth):\n\n{error}\n\n"
        f"🔧 Revisar credenciales/config de la plataforma en "
        f"Canales → {ch_name} → Cuentas Sociales → {platform}, "
        f"o la política de contenido de la plataforma."
    )


def _check_platform_publish_failed(db) -> int:
    """Alert on cross-platform publish failures that are NOT auth-related.

    Los fallos de auth ya tienen su alerta (platform_token_expired_*). Los
    fallos no-auth (rate limit, media rechazada, error de la plataforma,
    publisher no disponible...) quedaban en silencio. Dedup por
    (channel, platform) y auto-resuelve cuando una subida posterior triunfa.
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT pv.channel_id, pv.platform, pv.error_message,
                          pv.created_at, ch.name as channel_name, ch.slug
                   FROM platform_videos pv
                   JOIN channels ch ON ch.id = pv.channel_id
                   WHERE pv.status = 'failed'
                     AND pv.error_message IS NOT NULL
                     AND pv.created_at > datetime('now', '-14 days')
                   ORDER BY pv.created_at DESC
                """
            ).fetchall()

            for row in rows:
                err = (row["error_message"] or "").lower()
                if any(p in err for p in _PLATFORM_AUTH_PATTERNS):
                    continue  # ya lo cubre platform_token_expired_*
                alert_type = f"platform_publish_failed_{row['platform']}"
                channel_id = row["channel_id"]

                # ¿Hubo una subida exitosa DESPUÉS de este fallo? → arreglado
                success = conn.execute(
                    """SELECT id FROM platform_videos
                       WHERE channel_id = ? AND platform = ?
                         AND status = 'published' AND uploaded_at > ?
                       LIMIT 1""",
                    (channel_id, row["platform"], row["created_at"]),
                ).fetchone()
                if success:
                    conn.execute(
                        """UPDATE pipeline_alerts
                           SET resolved = 1, resolved_at = datetime('now'),
                               message = message || ' [Auto-resuelto: subida posterior OK]'
                           WHERE entity_type = 'system' AND entity_id = ?
                             AND alert_type = ? AND resolved = 0""",
                        (channel_id, alert_type),
                    )
                    continue

                existing = conn.execute(
                    """SELECT id FROM pipeline_alerts
                       WHERE entity_type = 'system' AND entity_id = ?
                         AND alert_type = ? AND resolved = 0 LIMIT 1""",
                    (channel_id, alert_type),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE pipeline_alerts SET message = ? WHERE id = ?",
                        (_build_platform_failed_message(dict(row)), existing["id"]),
                    )
                    continue

                platform_label = row["platform"].title()
                ch_name = row["channel_name"] or "?"
                created += _maybe_create_alert(
                    db, conn, "system", channel_id, channel_id,
                    alert_type, "warning",
                    f"Publicación en {platform_label} falló — {ch_name}",
                    _build_platform_failed_message(dict(row)),
                    {"platform": row["platform"], "channel_slug": row["slug"],
                     "last_error": (row["error_message"] or "")[:500]},
                )
            conn.commit()
    except Exception as exc:
        logger.warning("Platform publish-failed check failed: %s", exc)
    return created


def _build_platform_token_message(row: dict) -> str:
    """Build a human-readable alert message for a platform auth failure."""
    platform = row.get("platform", "?").title()
    ch_name = row.get("channel_name", "?")
    error = (row.get("error_message") or "Error de autenticación desconocido")[:300]
    ch_id = row.get("channel_id", 0)

    return (
        f"El último intento de publicar en {platform} para el canal "
        f"«{ch_name}» falló con un error de autenticación.\n\n"
        f"Error: {error}\n\n"
        f"🔧 Acción requerida: renovar el token/API key en "
        f"Canales → {ch_name} → Cuentas Sociales → {platform}.\n"
        f"Luego probar la conexión con el botón «Probar».\n\n"
        f"Las siguientes generaciones de video NO se publicarán "
        f"en {platform} hasta que el token sea renovado y validado."
    )


def _auto_resolve_platform_tokens(db) -> int:
    """Auto-resolve platform token alerts when a subsequent upload succeeds.

    If a cross-platform upload publishes successfully AFTER the alert
    was created, the token issue has been fixed and we auto-resolve.
    """
    resolved = 0
    try:
        with db._connect() as conn:
            alerts = conn.execute(
                """SELECT id, channel_id, alert_type, created_at
                   FROM pipeline_alerts
                   WHERE alert_type LIKE 'platform_token_expired_%'
                     AND resolved = 0
                """
            ).fetchall()

            for alert in alerts:
                alert_type = alert["alert_type"]
                platform = alert_type.replace("platform_token_expired_", "")
                channel_id = alert["channel_id"]

                # Check for successful upload after alert was created
                success = conn.execute(
                    """SELECT id FROM platform_videos
                       WHERE channel_id = ? AND platform = ?
                         AND status = 'published'
                         AND uploaded_at > ?
                       LIMIT 1""",
                    (channel_id, platform, alert["created_at"]),
                ).fetchone()

                if success:
                    conn.execute(
                        """UPDATE pipeline_alerts
                           SET resolved = 1, resolved_at = datetime('now'),
                               message = message || '\n[Auto-resuelto: nuevo upload exitoso en ' || ? || ']'
                           WHERE id = ?""",
                        (platform, alert["id"]),
                    )
                    resolved += 1
                    logger.info(
                        "Auto-resolved %s alert #%d (channel %s published to %s)",
                        alert_type, alert["id"], channel_id, platform,
                    )

            conn.commit()
    except Exception as exc:
        logger.warning("Platform token auto-resolve failed: %s", exc)
    return resolved


def _maybe_create_alert(db, conn, entity_type, entity_id, channel_id,
                        alert_type, severity, title, message, metadata,
                        dedup_title_like: Optional[str] = None) -> int:
    """Create alert if not already existing for this entity+type. Returns 1 if created, 0 if dup.

    ``dedup_title_like``: cuando varios recursos comparten la misma clave
    (entity_type, entity_id, alert_type) restringe el dedup y el cooldown a las
    alertas cuyo título contiene ese texto. Evita que alertas de proveedores
    distintos (p.ej. DeepSeek y OpenAI) se sobreescriban el mensaje entre sí.
    """
    title_clause = " AND title LIKE ?" if dedup_title_like else ""
    title_param = (f"%{dedup_title_like}%",) if dedup_title_like else ()

    # ── Cooldown: suppress alert if recently resolved by user ──
    recently_resolved = conn.execute(
        f"""SELECT id FROM pipeline_alerts
            WHERE entity_type = ? AND entity_id IS ? AND alert_type = ?
              AND resolved = 1
              AND resolved_at > datetime('now', ?)
              {title_clause}
            LIMIT 1""",
        (entity_type, entity_id, alert_type,
         f'-{ALERT_RESOLVE_COOLDOWN_HOURS} hours', *title_param),
    ).fetchone()
    if recently_resolved:
        return 0

    # Dedup: don't create same alert for same entity if unresolved
    existing = conn.execute(
        f"""SELECT id FROM pipeline_alerts
            WHERE entity_type = ? AND entity_id IS ? AND alert_type = ? AND resolved = 0
              {title_clause}
            LIMIT 1""",
        (entity_type, entity_id, alert_type, *title_param),
    ).fetchone()
    if existing:
        # Update the existing alert (título/mensaje/metadata; conserva created_at)
        conn.execute(
            """UPDATE pipeline_alerts
               SET title = ?, message = ?, metadata_json = ?
               WHERE id = ?""",
            (title, message, json.dumps(metadata) if metadata else None, existing["id"]),
        )
        return 0

    conn.execute(
        """INSERT INTO pipeline_alerts
           (entity_type, entity_id, channel_id, alert_type, severity, title, message, metadata_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (entity_type, entity_id, channel_id, alert_type, severity, title, message,
         json.dumps(metadata) if metadata else None),
    )
    return 1


# ═══════════════════════════════════════════════════════════════
# Check 9: LLM credits low/exhausted
# ═══════════════════════════════════════════════════════════════

def _resolve_credit_alerts(db, conn, provider: str, alert_types) -> int:
    """Resolve unresolved credit alerts for a provider (e.g. after balance recovers)."""
    resolved = 0
    try:
        ph = ",".join("?" * len(alert_types))
        rows = conn.execute(
            f"""SELECT id FROM pipeline_alerts
                WHERE entity_type = 'system'
                  AND alert_type IN ({ph})
                  AND title LIKE ? AND resolved = 0""",
            (*alert_types, f"%{provider}%"),
        ).fetchall()
        for r in rows:
            cur = conn.execute(
                "UPDATE pipeline_alerts SET resolved = 1, resolved_at = datetime('now') WHERE id = ?",
                (r["id"],),
            )
            resolved += cur.rowcount
    except Exception as exc:
        logger.warning("Credit alert auto-resolve failed for %s: %s", provider, exc)
    return resolved


# entity_id estable por proveedor: el índice único de pipeline_alerts es
# (entity_type, entity_id, alert_type), así que DeepSeek y OpenAI necesitan
# entity_id distintos para que sus alertas de crédito coexistan en vez de
# sobreescribirse (bug observado: alerta #2189 con título OpenAI y mensaje DeepSeek).
_LLM_CREDIT_ALERT_ENTITY_ID = {"deepseek": 1, "openai": 2}


def _check_llm_credits(db) -> int:
    """Check DeepSeek balance and OpenAI quota errors every 12h.
    
    Creates alerts when:
    - DeepSeek balance < threshold (llm_credit_low, severity: warning)
    - DeepSeek balance = 0 or error (llm_credit_exhausted, severity: critical)
    - OpenAI errors detected (llm_credit_exhausted, severity: critical)
    
    Returns number of alerts created.
    """
    created = 0
    try:
        from api.services.llm_credit_checker import check_all_llm_credits
        status = check_all_llm_credits(db)
    except Exception as exc:
        logger.warning("LLM credit check failed: %s", exc)
        return 0

    try:
        with db._connect() as conn:
            # ── DeepSeek ──
            ds = status.get("deepseek")
            if ds:
                ds_status = ds.get("status", "unknown")
                if ds_status == "exhausted":
                    existing = conn.execute(
                        """SELECT id FROM pipeline_alerts
                           WHERE entity_type = 'system' AND alert_type = 'llm_credit_exhausted'
                             AND title LIKE '%DeepSeek%' AND resolved = 0 LIMIT 1"""
                    ).fetchone()
                    if not existing:
                        balance = ds.get("balance_usd", 0)
                        created += _maybe_create_alert(
                            db, conn,
                            entity_type="system", entity_id=_LLM_CREDIT_ALERT_ENTITY_ID["deepseek"], channel_id=None,
                            alert_type="llm_credit_exhausted",
                            severity="critical",
                            title="DeepSeek sin créditos — generación de scripts detenida",
                            message=(
                                f"La cuenta de DeepSeek se ha quedado SIN créditos.\n\n"
                                f"Saldo actual: ${balance:.2f} USD.\n\n"
                                f"🔧 Acción requerida: recargar créditos en platform.deepseek.com.\n"
                                f"Hasta entonces, las generaciones de video FALLARÁN "
                                f"(DeepSeek es el proveedor principal de scripts)."
                            ),
                            metadata={"provider": "deepseek", "balance_usd": balance},
                            dedup_title_like="DeepSeek",
                        )
                elif ds_status == "low":
                    existing = conn.execute(
                        """SELECT id FROM pipeline_alerts
                           WHERE entity_type = 'system' AND alert_type = 'llm_credit_low'
                             AND title LIKE '%DeepSeek%' AND resolved = 0 LIMIT 1"""
                    ).fetchone()
                    if not existing:
                        balance = ds.get("balance_usd", 0)
                        created += _maybe_create_alert(
                            db, conn,
                            entity_type="system", entity_id=_LLM_CREDIT_ALERT_ENTITY_ID["deepseek"], channel_id=None,
                            alert_type="llm_credit_low",
                            severity="warning",
                            title="DeepSeek créditos bajos — recargar pronto",
                            message=(
                                f"La cuenta de DeepSeek tiene créditos bajos.\n\n"
                                f"Saldo actual: ${balance:.2f} USD "
                                f"(umbral de aviso: $2.00 USD).\n\n"
                                f"🔧 Acción recomendada: recargar créditos en "
                                f"platform.deepseek.com para evitar interrupción "
                                f"de las generaciones automáticas."
                            ),
                            metadata={"provider": "deepseek", "balance_usd": balance},
                            dedup_title_like="DeepSeek",
                        )
                elif ds_status == "healthy":
                    # Saldo recuperado → auto-resolver alertas de crédito abiertas
                    created += _resolve_credit_alerts(
                        db, conn, provider="DeepSeek",
                        alert_types=("llm_credit_low", "llm_credit_exhausted"),
                    )

            # ── OpenAI ──
            oa = status.get("openai")
            if oa:
                oa_status = oa.get("status", "unknown")
                if oa_status == "exhausted":
                    existing = conn.execute(
                        """SELECT id FROM pipeline_alerts
                           WHERE entity_type = 'system' AND alert_type = 'llm_credit_exhausted'
                             AND title LIKE '%OpenAI%' AND resolved = 0 LIMIT 1"""
                    ).fetchone()
                    if not existing:
                        err_count = oa.get("error_count_7d", 0)
                        last_err = oa.get("last_error", "")[:300]
                        created += _maybe_create_alert(
                            db, conn,
                            entity_type="system", entity_id=_LLM_CREDIT_ALERT_ENTITY_ID["openai"], channel_id=None,
                            alert_type="llm_credit_exhausted",
                            severity="critical",
                            title="OpenAI sin créditos/quota — fallback de scripts caído",
                            message=(
                                f"La API de OpenAI está devolviendo errores de cuota/creditos.\n\n"
                                f"Errores detectados (7d): {err_count}\n"
                                f"Último error: {last_err}\n\n"
                                f"🔧 Acción requerida: verificar billing en "
                                f"platform.openai.com o añadir método de pago.\n"
                                f"Sin OpenAI, el fallback automático (DeepSeek → OpenAI) "
                                f"no funcionará."
                            ),
                            metadata={"provider": "openai", "error_count_7d": err_count},
                            dedup_title_like="OpenAI",
                        )
                elif oa_status == "healthy":
                    # Cuota recuperada → auto-resolver alertas de crédito abiertas
                    created += _resolve_credit_alerts(
                        db, conn, provider="OpenAI",
                        alert_types=("llm_credit_low", "llm_credit_exhausted"),
                    )

            conn.commit()
    except Exception as exc:
        logger.warning("LLM credit alert check failed: %s", exc)

    return created


# ═══════════════════════════════════════════════════════════════
# Convenience helper for pipeline workers
# ═══════════════════════════════════════════════════════════════

def log_phase_start(db, entity_type: str, entity_id: int, phase: str,
                    channel_id: Optional[int] = None, message: Optional[str] = None):
    """Shorthand for logging phase start."""
    log_event(db,
              entity_type=entity_type, entity_id=entity_id, channel_id=channel_id,
              event=f'{phase}_started', phase=phase, status='started',
              message=message or f'{phase.title()} phase started')


def log_phase_end(db, entity_type: str, entity_id: int, phase: str,
                  channel_id: Optional[int] = None, message: Optional[str] = None,
                  duration_ms: Optional[int] = None, extra_meta: Optional[dict] = None):
    """Shorthand for logging phase completion."""
    meta = extra_meta or {}
    if duration_ms is not None:
        meta['duration_ms'] = duration_ms
    log_event(db,
              entity_type=entity_type, entity_id=entity_id, channel_id=channel_id,
              event=f'{phase}_completed', phase=phase, status='completed',
              message=message or f'{phase.title()} phase completed',
              metadata=meta if meta else None)


def log_phase_error(db, entity_type: str, entity_id: int, phase: str,
                    error: str, channel_id: Optional[int] = None,
                    extra_meta: Optional[dict] = None):
    """Shorthand for logging phase failure."""
    meta = extra_meta or {}
    meta['error'] = error
    log_event(db,
              entity_type=entity_type, entity_id=entity_id, channel_id=channel_id,
              event=f'{phase}_failed', phase=phase, status='failed',
              message=error,
              metadata=meta)


# ═══════════════════════════════════════════════════════════════
# Check 10: Channel consecutive generation failures (v26)
# ═══════════════════════════════════════════════════════════════

def _check_channel_failure_streak(db) -> int:
    """Alert when a channel accumulates consecutive permanent generation failures.

    Complements the circuit breaker in planning_service: the breaker pauses
    the channel (videos_per_day=0 + cancel slots); this check guarantees a
    well-documented alert exists even if the breaker path was not triggered
    (e.g. after a restart, or when the failure window expired between ticks).

    Returns number of alerts created.
    """
    created = 0
    try:
        from api.services.planning_service import (
            count_channel_consecutive_failures,
            CHANNEL_CONSECUTIVE_FAILURES,
            CHANNEL_FAILURE_WINDOW_H,
        )
    except Exception as exc:
        logger.debug("Failure-streak check: planning_service import failed: %s", exc)
        return 0

    try:
        channels = db.get_channels(active_only=True)
    except Exception as exc:
        logger.warning("Failure-streak check: cannot load channels: %s", exc)
        return 0

    for ch in channels:
        ch_id = ch["id"]
        slug = ch["slug"]
        try:
            failures = count_channel_consecutive_failures(db, ch_id)
        except Exception:
            continue
        if failures < CHANNEL_CONSECUTIVE_FAILURES:
            continue

        try:
            created += 1 if create_alert(
                db,
                entity_type="channel",
                entity_id=ch_id,
                channel_id=ch_id,
                alert_type="consecutive_failures",
                severity="critical",
                title=(
                    f"Canal {slug}: {failures} fallos consecutivos de generación — "
                    f"revisar creación de vídeos"
                ),
                message=(
                    f"El canal {slug} acumula {failures} fallos PERMANENTES consecutivos "
                    f"de generación long-form (umbral: {CHANNEL_CONSECUTIVE_FAILURES} en "
                    f"{CHANNEL_FAILURE_WINDOW_H}h).\n\n"
                    f"🔧 El planificador puede haber bajado videos_per_day a 0 (canal pausado). "
                    f"Cuando el fallo de creación esté SOLVENTADO, vuelve a subir "
                    f"videos_per_day en Planificación del canal."
                ),
                metadata={
                    "failures": failures,
                    "threshold": CHANNEL_CONSECUTIVE_FAILURES,
                    "window_h": CHANNEL_FAILURE_WINDOW_H,
                    "source": "health_monitor",
                },
            ) else 0
        except Exception as exc:
            logger.warning("Failure-streak alert for %s failed: %s", slug, exc)

    return created


def _auto_resolve_channel_failure_streak(db) -> int:
    """Cierra la alerta ``consecutive_failures`` cuando la racha baja del umbral."""
    resolved = 0
    try:
        from api.services.planning_service import (
            count_channel_consecutive_failures,
            CHANNEL_CONSECUTIVE_FAILURES,
        )
    except Exception:
        return 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT DISTINCT entity_id FROM pipeline_alerts
                   WHERE resolved = 0 AND alert_type = 'consecutive_failures'
                     AND entity_type = 'channel' AND entity_id IS NOT NULL"""
            ).fetchall()
            for row in rows:
                ch_id = row["entity_id"]
                try:
                    failures = count_channel_consecutive_failures(db, ch_id)
                except Exception:
                    continue
                if failures >= CHANNEL_CONSECUTIVE_FAILURES:
                    continue
                cur = conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: racha de fallos recuperada]'
                       WHERE resolved = 0 AND alert_type = 'consecutive_failures'
                         AND entity_type = 'channel' AND entity_id = ?""",
                    (ch_id,),
                )
                resolved += cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Channel failure-streak auto-resolve failed: %s", exc)
    return resolved


# ═══════════════════════════════════════════════════════════════
# Check 11: Task-liveness watchdog (background loops)
# ═══════════════════════════════════════════════════════════════

def _check_tasks_alive(db) -> int:
    """Alert when a background loop's heartbeat is stale (task dead/stalled).

    Cada loop de api/main.py toca su heartbeat vía touch_task_heartbeat().
    Si el heartbeat supera su timeout, el loop está muerto o bloqueado y el
    sistema entero puede estar parado en silencio → alerta CRITICA.
    """
    created = 0
    try:
        with db._connect() as conn:
            _resolve_recovered_task_alerts(db, conn)
            for task_name, timeout_s in TASK_TIMEOUTS.items():
                row = conn.execute(
                    "SELECT value FROM system_state WHERE key = ?",
                    (f"task_heartbeat_{task_name}",),
                ).fetchone()
                if not row or not row["value"]:
                    continue  # nunca hizo heartbeat — no es nuestra señal
                try:
                    hb = datetime.fromisoformat(row["value"])
                except (ValueError, TypeError):
                    continue
                age_s = (_utcnow() - hb).total_seconds()
                if age_s <= timeout_s:
                    continue
                created += _maybe_create_alert(
                    db, conn, "system", _TASK_ENTITY_IDS[task_name], None,
                    "task_stalled", "critical",
                    f"Loop de fondo '{task_name}' sin respuesta",
                    (f"Sin heartbeat desde hace {int(age_s)}s (timeout: {timeout_s}s). "
                     "El loop de la API puede estar muerto o bloqueado — "
                     "revisar logs/api_dev.log o logs/api.log y reiniciar la API."),
                    {"task": task_name, "age_s": int(age_s), "timeout_s": timeout_s},
                )
    except Exception as exc:
        logger.warning("Task-liveness check failed: %s", exc)
    return created


def _resolve_recovered_task_alerts(db, conn) -> int:
    """Resolve liveness alerts once a valid, fresh heartbeat is observed.

    Also auto-resolves generic `error_autotube_watchdog` alerts whose message
    references the recovered task (fix oct 2026: the watchdog emits a generic
    error_* alert in addition to task_stalled; the generic alert had no
    auto-resolution path and lingered even after the heartbeat recovered).
    """
    resolved = 0
    for task_name, timeout_s in TASK_TIMEOUTS.items():
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = ?",
            (f"task_heartbeat_{task_name}",),
        ).fetchone()
        if not row or not row["value"]:
            continue
        try:
            heartbeat = datetime.fromisoformat(row["value"])
            age_s = (_utcnow() - heartbeat).total_seconds()
        except (TypeError, ValueError):
            continue
        if age_s < 0 or age_s > timeout_s:
            continue
        # Resolver por ID seleccionado primero: un UPDATE con varios predicados
        # sobre la misma tabla podía no casar bajo contención de WAL (el panel
        # mostraba alertas de watchdog ya recuperadas). UPDATE ... WHERE id IN
        # es determinista y no depende del plan del índice parcial.
        IDs: list[int] = []

        rows = conn.execute(
            """SELECT id FROM pipeline_alerts
               WHERE entity_type = 'system' AND entity_id = ?
                 AND alert_type = 'task_stalled' AND resolved = 0""",
            (_TASK_ENTITY_IDS[task_name],),
        ).fetchall()
        IDs.extend(int(r["id"]) for r in rows)

        # El watchdog de tareas emite además diagnósticos de observabilidad
        # (`error_autotube_task_watchdog`) y por loop (`task_stalled_loop_<t>`).
        # Ambos se quedaban abiertos para siempre aunque el heartbeat volviera.
        rows = conn.execute(
            """SELECT id FROM pipeline_alerts
               WHERE entity_type = 'system' AND resolved = 0
                 AND (
                   alert_type IN ('error_autotube_watchdog',
                                  'error_autotube_task_watchdog')
                   OR alert_type = ?
                 )
                 AND (message LIKE ? OR title LIKE ?)""",
            (f"task_stalled_loop_{task_name}", f'%{task_name}%', f'%{task_name}%'),
        ).fetchall()
        IDs.extend(int(r["id"]) for r in rows)

        if IDs:
            placeholders = ",".join("?" * len(IDs))
            cur = conn.execute(
                f"""UPDATE pipeline_alerts
                    SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                        message = COALESCE(message, '') ||
                          ' [Auto-resuelto: heartbeat recuperado]'
                    WHERE id IN ({placeholders}) AND resolved = 0""",
                tuple(IDs),
            )
            resolved += cur.rowcount
    if resolved:
        conn.commit()
    return resolved


def _auto_resolve_spam_false_positives(db) -> int:
    """Close strike alerts explicitly invalidated by post-upload verification."""
    resolved = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT key, value FROM system_state
                   WHERE key LIKE 'spam_block_verification_%'"""
            ).fetchall()
            for row in rows:
                try:
                    channel_id = int(row["key"].rsplit("_", 1)[1])
                    verification = json.loads(row["value"] or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if verification.get("status") != "cleared_false_positive":
                    continue
                cur = conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: verificación confirmó falso positivo]'
                       WHERE entity_type = 'channel' AND entity_id = ?
                         AND alert_type = 'spam_strike' AND resolved = 0""",
                    (channel_id,),
                )
                resolved += cur.rowcount
            if resolved:
                conn.commit()
    except Exception as exc:
        logger.warning("Spam false-positive auto-resolve failed: %s", exc)
    return resolved


# ═══════════════════════════════════════════════════════════════
# Check 12: Videos finished but stuck in awaiting_upload
# ═══════════════════════════════════════════════════════════════

def _check_awaiting_upload_stuck(db) -> int:
    """Alert when a finished video sits in 'awaiting_upload' too long.

    Un video generado OK que nunca se sube (scheduler parado, subida fallando
    sin marcar error) no debe quedarse en silencio. Se excluyen videos cuyo
    proyecto GCP tiene la cuota agotada (esperar es lo esperado) y los que
    tienen scheduled_upload_at futuro (esperan su hora programada).
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT v.id, v.channel_id, v.canal, v.titulo_final,
                          v.generation_finished_at, v.scheduled_upload_at
                   FROM videos v
                   WHERE v.status = 'awaiting_upload'
                     AND (v.scheduled_upload_at IS NULL
                          OR v.scheduled_upload_at < datetime('now'))
                     AND COALESCE(v.generation_finished_at, v.created_at)
                         < datetime('now', ?)
                     AND v.id NOT IN (
                         SELECT entity_id FROM pipeline_alerts
                         WHERE entity_type = 'video' AND resolved = 0
                         AND alert_type = 'awaiting_upload_stuck'
                     )
                   ORDER BY v.id DESC LIMIT 20""",
                (f'-{AWAITING_UPLOAD_STUCK_HOURS} hours',),
            ).fetchall()

            for row in rows:
                try:
                    if db.is_channel_spam_blocked(row["channel_id"]):
                        continue  # canal bloqueado por spam: la espera es esperada
                except Exception:
                    pass  # fail-open: un fallo del guard no silencia el health-check
                try:
                    if db.is_quota_exhausted_for_channel(row["canal"]):
                        continue  # cuota agotada: esperar es lo esperado
                except Exception:
                    pass
                title = row["titulo_final"] or f"Video #{row['id']}"
                created += _maybe_create_alert(
                    db, conn, "video", row["id"], row["channel_id"],
                    "awaiting_upload_stuck", "warning",
                    f"Video '{title[:60]}' sin subir desde hace >{AWAITING_UPLOAD_STUCK_HOURS}h",
                    (f"Generado pero en 'awaiting_upload' >{AWAITING_UPLOAD_STUCK_HOURS}h "
                     "sin fecha de subida pendiente. El upload scheduler no lo "
                     "despacha — revisar scheduler o errores de subida."),
                    {"phase": "upload",
                     "finished_at": row["generation_finished_at"],
                     "scheduled_upload_at": row["scheduled_upload_at"]},
                )
    except Exception as exc:
        logger.warning("Awaiting-upload stuck check failed: %s", exc)
    return created


# ═══════════════════════════════════════════════════════════════
# Check 13: Upload retry loop
# ═══════════════════════════════════════════════════════════════

def _check_upload_retry_loop(db) -> int:
    """Alert when a video keeps failing upload attempts (retry loop).

    Si un video acumula >= UPLOAD_RETRY_THRESHOLD jobs de subida fallidos en
    48h, la subida no progresa (token, política YT, cuota...) y hay que mirarlo.
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT v.id, v.channel_id, v.canal, v.titulo_final,
                          COUNT(g.id) as fail_count, MAX(g.created_at) as last_fail_at
                   FROM videos v
                   JOIN generation_jobs g ON g.video_id = v.id
                     AND g.status = 'failed'
                     AND g.action = 'upload_only'
                     AND g.created_at > datetime('now', '-48 hours')
                   WHERE v.status IN ('awaiting_upload', 'ready', 'uploaded_private')
                   GROUP BY v.id
                   HAVING fail_count >= ?
                   ORDER BY fail_count DESC LIMIT 10""",
                (UPLOAD_RETRY_THRESHOLD,),
            ).fetchall()

            for row in rows:
                title = row["titulo_final"] or f"Video #{row['id']}"
                created += _maybe_create_alert(
                    db, conn, "video", row["id"], row["channel_id"],
                    "upload_retry_loop", "warning",
                    f"Video '{title[:60]}' en bucle de reintentos de subida "
                    f"({row['fail_count']} fallos/48h)",
                    (f"{row['fail_count']} intentos de subida fallidos en 48h "
                     f"(umbral: {UPLOAD_RETRY_THRESHOLD}). La subida no progresa — "
                     "revisar error_msg del último job (cuota, token, política YT)."),
                    {"fail_count": row["fail_count"], "last_fail_at": row["last_fail_at"]},
                )
    except Exception as exc:
        logger.warning("Upload retry-loop check failed: %s", exc)
    return created


# ═══════════════════════════════════════════════════════════════
# Check 14: Stats collection ended in error
# ═══════════════════════════════════════════════════════════════

def _check_stats_collection_failed(db) -> int:
    """Alert when the last on-demand stats collection ended in error.

    Lee system_state['stats_collection_state'] (persistido por
    api/services/stats_collection_service.py::StatsCollectionCoordinator).
    Auto-resuelve cuando una recolección posterior termina en 'success'/'idle'.
    """
    created = 0
    try:
        with db._connect() as conn:
            raw = conn.execute(
                "SELECT value FROM system_state WHERE key = 'stats_collection_state'"
            ).fetchone()
            if not raw or not raw["value"]:
                return 0
            try:
                state = json.loads(raw["value"])
            except (json.JSONDecodeError, TypeError):
                return 0
            status = state.get("status")
            if status in ("success", "idle"):
                # Auto-resolver alertas previas cuando la recolección ya funciona
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'),
                           message = message || ' [Auto-resuelto: recolección OK]'
                       WHERE alert_type = 'stats_collection_failed' AND resolved = 0"""
                )
                conn.commit()
                return 0
            if status != "error":
                return 0
            err = state.get("error") or "error desconocido"
            created += _maybe_create_alert(
                db, conn, "system", 0, None,
                "stats_collection_failed", "warning",
                "Recolección de stats falló",
                (f"La última recolección de stats terminó en error: {err}. "
                 "Reintentar desde el dashboard o revisar tokens/cuota."),
                {"error": str(err)[:500], "finished_at": state.get("finished_at")},
            )
    except Exception as exc:
        logger.warning("Stats collection check failed: %s", exc)
    return created


# ═══════════════════════════════════════════════════════════════
# Check 15: Shorts rendered but never uploaded
# ═══════════════════════════════════════════════════════════════

def _check_short_ready_stuck(db) -> int:
    """Alert when a rendered short sits in 'ready' past its schedule.

    Cola unificada (ago 2026): los clips terminan 'ready' EN COLA, sin subir;
    la válvula de goteo (_upload_queued_shorts) los sube gradualmente
    respetando topes (1/día en perfil strike), cooldowns y cuota. Un short
    'ready' con archivo válido NO está atascado: está esperando su turno.

    Solo se alerta al HUÉRFANO real: status 'ready' pero SIN archivo en disco
    (render fallido/borrado) o con slot cancelado — el scheduler no puede
    subirlo y nadie más lo va a hacer.
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT s.id, s.channel_id, s.title, s.scheduled_date, s.created_at,
                          s.file_path
                   FROM shorts s
                   WHERE s.status = 'ready'
                     AND s.created_at < datetime('now', ?)
                     AND (s.scheduled_date IS NULL
                          OR s.scheduled_date <= date('now'))
                     AND (s.file_path IS NULL OR s.file_path = '')
                     AND s.id NOT IN (
                         SELECT entity_id FROM pipeline_alerts
                         WHERE entity_type = 'short' AND resolved = 0
                         AND alert_type = 'short_ready_stuck'
                     )
                   ORDER BY s.id DESC LIMIT 20""",
                (f'-{SHORT_READY_STUCK_HOURS} hours',),
            ).fetchall()

            for row in rows:
                title = row["title"] or f"Short #{row['id']}"
                created += _maybe_create_alert(
                    db, conn, "short", row["id"], row["channel_id"],
                    "short_ready_stuck", "warning",
                    f"Short '{title[:60]}' huérfano (sin archivo renderizado)",
                    (f"Short en 'ready' desde hace >{SHORT_READY_STUCK_HOURS}h con fecha "
                     f"programada {row['scheduled_date'] or 'sin fecha'} ya pasada y "
                     "SIN archivo en disco — no puede subirse. Revisar render."),
                    {"scheduled_date": row["scheduled_date"], "created_at": row["created_at"]},
                )
    except Exception as exc:
        logger.warning("Short ready-stuck check failed: %s", exc)
    return created


# ═══════════════════════════════════════════════════════════════
# Check 16: Channel starving for content (all candidates rejected)
# ═══════════════════════════════════════════════════════════════

def _check_content_safety_starvation(db) -> int:
    """Alert when a channel repeatedly fails script generation with no content.

    Proxy de inanición de contenido: >= CONTENT_SAFETY_REJECTIONS fallos de
    script 'sin contenido disponible' en 24h (todos los candidatos rechazados
    por seguridad o fuentes vacías). Indica fuentes degradadas o un nicho
    sistemáticamente bloqueado por el filtro anti-strike.
    """
    created = 0
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT v.channel_id, v.canal, COUNT(*) as cnt,
                          MAX(v.created_at) as last_at
                   FROM videos v
                   WHERE v.status = 'error'
                     AND v.progress_phase = 'script'
                     AND v.error_message LIKE '%contenido disponible%'
                     AND v.created_at > datetime('now', '-24 hours')
                   GROUP BY v.channel_id
                   HAVING cnt >= ?
                   ORDER BY cnt DESC""",
                (CONTENT_SAFETY_REJECTIONS,),
            ).fetchall()

            for row in rows:
                slug = row["canal"] or f"channel #{row['channel_id']}"
                created += _maybe_create_alert(
                    db, conn, "channel", row["channel_id"], row["channel_id"],
                    "content_safety_starvation", "warning",
                    f"Canal {slug}: {row['cnt']} guiones fallidos sin contenido (24h)",
                    (f"{row['cnt']} fallos de script en 24h por 'sin contenido disponible' "
                     "(todos los candidatos rechazados por seguridad o fuentes vacías). "
                     "Revisar subreddits/fuentes del canal y el filtro de seguridad."),
                    {"count": row["cnt"], "last_at": row["last_at"]},
                )
    except Exception as exc:
        logger.warning("Content-safety starvation check failed: %s", exc)
    return created
