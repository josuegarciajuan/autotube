"""
Per-channel shorts scheduling engine (v12 — dynamic clip scaling).
Computes publish slots/day/channel based on per-channel
shorts_planning_config (shorts_native_per_day + shorts_clips_per_long).

Key v12 changes:
- Native shorts: always 3 per day (configurable per channel)
- Clip shorts: shorts_clips_per_long × N_long_videos_planned_today (dynamic!)
- Native slots: 3-of-4 optimal franjas (daily rotation), spread across day
- Clip slots: anchored to their source long video's target_public_at,
  spread evenly across the remaining day from (long_publish + 45min) to 23:45
- Minimum 30 min spacing between any same-channel shorts
- ±20 min deterministic jitter per channel
- Fair daily rotation across channels
"""

import contextlib as _contextlib_mod
import fcntl as _fcntl_mod
import hashlib
import logging
import os
import random
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo
from api.time_utils import madrid_day_range, MADRID, UTC, parse_utc
from api.services.publish_allocator import (
    Franja,
    FranjaSlot,
    allocate_publish_times,
    assign_franja_slots,
)

logger = logging.getLogger("autotube.shorts_scheduler")

# ── Native short registration (nov 2026) ─────────────────────────
# SQL y parámetros viven juntos y en un solo sitio para que el test pueda
# comprobar la correspondencia columna↔valor. Antes la sentencia mezclaba un
# placeholder suelto con el CASE de ``actual_published_at``: la fecha real se
# guardaba NULL en subidas inmediatas (y ``has_subscribe_cta`` recibía un
# timestamp), lo que falseaba la confirmación de publicación diaria.
_NATIVE_SHORT_INSERT_SQL = """INSERT INTO shorts
   (channel_id, type, title, hook_title, hook_text, topic, duration,
    status, file_path, youtube_id, youtube_url, published_at,
    publish_at, yt_visibility, yt_checked_at, yt_checked_source,
    actual_published_at, has_subscribe_cta,
    longform_linked, longform_linked_at)
   VALUES (?, 'native', ?, ?, ?, ?, ?, ?, ?, ?, ?,
           datetime('now'), ?, ?, datetime('now','localtime'), 'upload',
           CASE WHEN ? IS NULL THEN datetime('now') ELSE NULL END,
           ?, 1, datetime('now','localtime'))"""


def _native_short_insert_params(*, channel_id, title, hook_text, topic,
                                duration_sec, status, video_path, yt_id,
                                url, sched_iso, has_subscribe_cta):
    """Bindings for ``_NATIVE_SHORT_INSERT_SQL`` (orden 1:1 con las columnas)."""
    return (
        channel_id, title, (title or "")[:60], hook_text, topic,
        duration_sec,
        status, str(video_path), yt_id, url or "",
        sched_iso,                       # publish_at
        'scheduled' if sched_iso else 'public',   # yt_visibility
        sched_iso,                       # CASE → actual_published_at
        int(bool(has_subscribe_cta)),    # has_subscribe_cta
    )


# Clip shorts are globally disabled during anti-spam remediation. This is a
# code-level gate, so stale rows or per-channel config cannot re-enable them.
CLIP_SHORTS_ENABLED = False
ALLOWED_SHORT_TYPES = frozenset(("native",))


def short_type_allowed(short_type: str) -> bool:
    """Return whether a short type may be generated or uploaded."""
    return short_type in ALLOWED_SHORT_TYPES


def configured_clip_count(config_row, default: int = 3) -> int:
    """Read a clip count without treating an explicit zero as missing."""
    value = config_row.get("shorts_clips_per_long") if config_row else None
    return default if value is None else int(value)


def _alert_shorts_dispatch_exhausted(detail: str, max_retries: int = 3) -> None:
    """Alerta (deduplicada) cuando el dispatcher de shorts se rinde.

    Anti-bucle (antiban, ago 2026): ninguna acción contra YouTube se rinde en
    silencio. Al agotar el presupuesto de reintentos se alerta al operador.
    create_alert deduplica por (entity_type, entity_id, alert_type), así que
    hay UNA sola alerta sin resolver por este tipo, sin spam en cada tick.
    """
    try:
        from api.services.lifecycle_monitor import create_alert
        from database.db_extended import ExtendedDatabase
        create_alert(
            ExtendedDatabase(),
            entity_type="system", entity_id=None, channel_id=None,
            alert_type="shorts_dispatch_exhausted",
            severity="warning",
            title="Shorts: presupuesto de reintentos agotado — sin slot despachable",
            message=(
                f"El dispatcher de shorts agotó sus {max_retries} reintentos sin "
                f"encontrar un slot válido. {detail} Los slots afectados quedaron "
                f"pendientes/cancelados. Revisa el log 'Shorts dispatch' para "
                f"identificar la causa."
            ),
            metadata={"max_retries": max_retries, "detail": detail},
        )
    except Exception as _alert_exc:
        logger.warning("shorts dispatch alert failed: %s", _alert_exc)

# ── Module-level state for clip source dedup across scheduler invocations ──
# Tracks source videos confirmed to have no usable script text.
# Cleared each calendar day at first invocation.
_VIDEOS_WITHOUT_SCRIPT: set[int] = set()
_VIDEOS_WITHOUT_SCRIPT_DATE: str = ""
# Serializa una única subida de shorts de fondo a la vez (evita doble subida).
import threading as _threading_mod
_SHORT_UPLOAD_BACKGROUND_LOCK = _threading_mod.Lock()
# Lock por CANAL que serializa las subidas del mismo canal a través de CUALQUIER
# vía (válvula, endpoint manual /shorts-queue/upload/{id}, retries). Cierra el
# race check-then-act: sin él, dos invocaciones del mismo canal podían pasar a la
# vez el gate de espaciado (ninguna había escrito aún published_at) y subir dos
# shorts seguidos. Cada canal tiene su propio lock (canales distintos en paralelo).
_CHANNEL_UPLOAD_LOCKS: dict[int, _threading_mod.Lock] = {}
_CHANNEL_UPLOAD_LOCKS_GUARD = _threading_mod.Lock()


def _channel_upload_lock(cid: int) -> _threading_mod.Lock:
    with _CHANNEL_UPLOAD_LOCKS_GUARD:
        return _CHANNEL_UPLOAD_LOCKS.setdefault(cid, _threading_mod.Lock())


@_contextlib_mod.contextmanager
def _short_upload_file_lock(channel_id: int, timeout: int = 1800):
    """Cross-process upload lock for one channel.

    Planned shorts run in subprocess workers, so the in-process
    ``_channel_upload_lock`` is not enough: two workers (or a worker plus the
    manual backlog upload) could otherwise upload for the same channel at the
    same time. ``flock`` is atomic across processes on this host.
    """
    import tempfile
    path = Path(tempfile.gettempdir()) / f"autotube-short-upload-{int(channel_id)}.lock"
    handle = open(path, "a+")
    deadline = time.time() + max(1, int(timeout))
    try:
        while True:
            try:
                _fcntl_mod.flock(handle.fileno(), _fcntl_mod.LOCK_EX | _fcntl_mod.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise TimeoutError(
                        f"upload lock timeout for channel {channel_id}"
                    )
                time.sleep(1)
        yield
    finally:
        try:
            _fcntl_mod.flock(handle.fileno(), _fcntl_mod.LOCK_UN)
        except Exception:
            pass
        handle.close()


# Cooldown after all slots exhausted to prevent log spam and CPU waste
_LAST_ALL_EXHAUSTED_AT: float = 0.0
_ALL_EXHAUSTED_COOLDOWN_SEC = 300  # 5 minutes
# Throttle del log periódico del modo drenaje (no spamear en cada tick)
_LAST_DRAIN_LOG_AT: float = 0.0

# ── Hard spam filter (ago 2026) ─────────────────────────────────
# YouTube removed shorts of this project as spam (post-upload verification
# confirmed missing / "Deleted video"). Retrying only feeds more spam
# signals, so: slot CANCELED, channel shorts BLOCKED for a cooling period.
# Second and later events use a 24-hour total block; all other anti-strike
# controls remain enforced while the block is active.
SHORTS_SPAM_BLOCK_HOURS = 12
SHORTS_SPAM_BLOCK_HOURS_ESCALATED = 24
SHORTS_SPAM_MAX_STRIKES = 2
# Title similarity guard: reject a native short whose title is too similar
# to a recent one (token-overlap ≥ threshold). Near-duplicate titles are a
# classic spam signal.
TITLE_SIMILARITY_THRESHOLD = 0.6
TITLE_SIMILARITY_LOOKBACK_DAYS = 30
TITLE_SIMILARITY_LOOKBACK_LIMIT = 30

# Anti-strike (ago 2026): NUNCA subir un short con el render degradado a fondo
# de color sólido (solid bg = voz TTS + subtítulos sobre color plano = firma
# clásica de "AI slop" que YouTube elimina en segundos). Si la fracción de
# escenas con asset visual real cae por debajo de este umbral, se rechaza el
# render y el slot reintenta (re-genera) con más RAM/assets, en vez de subir.
SHORTS_MIN_VALID_ASSET_RATIO = 0.5


def _autotube_render_process_count() -> int:
    """Count autotube-owned CPU-heavy render processes (ffmpeg + pipeline workers).

    Uses the imageio_ffmpeg binary path (bundled with autotube's moviepy deps)
    and full_pipeline_worker to identify ONLY autotube's render work. The
    system ffmpeg (/usr/bin/ffmpeg) used by other projects (e.g. the CCTV
    stack) is deliberately NOT counted.

    This replaces the global loadavg signal in the shorts defer gate: an
    unrelated project saturating the machine should not starve shorts
    dispatch, while autotube's own heavy renders still gate correctly.
    """
    count = 0
    try:
        import psutil
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmd = " ".join(proc.info.get("cmdline") or [])
                if not cmd:
                    continue
                if ("imageio_ffmpeg" in cmd or "full_pipeline_worker" in cmd
                        or "shorts_worker" in cmd):
                    count += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError):
                continue
    except Exception:
        # Fallback: cannot measure autotube's own load — do not block shorts.
        return 0
    return count


def should_defer_shorts_for_longform_load(
    longform_active: bool, autotube_render_load: int, cpu_count: int | None = None,
    longform_media_jobs: int = 0,
) -> bool:
    """Gate shorts only when AUTOTUBE's own render load is high.

    Uses the count of autotube-owned ffmpeg/worker render processes instead of
    the global loadavg, so an unrelated project (e.g. CCTV) saturating the
    machine does not starve shorts dispatch. The memory gate and the global
    concurrency guard still protect against OOM/CPU contention.

    ``longform_media_jobs`` covers the image phase. With distributed images
    (``AUTOTUBE_DIST_IMAGES=1``, production) the work runs on the SuperServer
    fleet and each local job is charged as ~1 core (mostly I/O wait). Without
    distribution it pins every core from pure Python (no ffmpeg to count), so
    the first job is charged as half the machine and each extra as a quarter
    (extra block capped at the first). This keeps a short render from timing out
    under local SD contention (oct 2026) without starving shorts forever when 2
    concurrent long-forms run with distributed render.
    """
    if not longform_active:
        return False
    cpus = max(int(cpu_count or 1), 1)
    threshold = max(1, int(cpus * 0.85))
    media_jobs = max(0, int(longform_media_jobs))
    if media_jobs:
        # Con imágenes distribuidas (AUTOTUBE_DIST_IMAGES=1) la fase images
        # corre en la flota: el worker local solo espera I/O, así que cada job
        # se cobra como ~1 core. Sin distribución pina todos los cores (SD
        # local): el primero paga media máquina y cada extra un cuarto (tope
        # media máquina). Así 2 renders concurrentes en producción no bloquean
        # SIEMPRE los shorts, pero 3+ (o 2 con SD local) siguen difiriendo.
        _dist_images = str(os.getenv("AUTOTUBE_DIST_IMAGES", "0")).strip().lower() in (
            "1", "true", "yes", "on",
        )
        if _dist_images:
            media_weight = min(media_jobs, 2)
        else:
            first_weight = max(1, cpus // 2)
            extra_weight = max(0, media_jobs - 1) * max(1, cpus // 4)
            media_weight = first_weight + min(extra_weight, first_weight)
    else:
        media_weight = 0
    effective_load = autotube_render_load + media_weight
    return effective_load >= threshold


def short_job_status_for_outcome(outcome: str) -> str:
    """Map a short outcome to a health-aware generation-job status."""
    if outcome == "retry":
        return "retrying"
    if outcome in {"pacing", "quota"}:
        return "deferred"
    return "failed"


def select_safe_standalone_topic(topics, classify, on_reject=None):
    """Select the first safe topic, preserving safety while avoiding starvation."""
    for topic in topics or []:
        verdict = classify(topic)
        if verdict is not None and not verdict.safe:
            if on_reject:
                on_reject(verdict.reason)
            continue
        return topic
    return None
# Cap duro de shorts por canal y día (total native+clip), independiente de la
# config de planning y NO saltable por el force-dispatch/catch-up. El usuario
# pidió explícitamente "1 short al día por canal" tras los strikes.
SHORTS_HARD_PER_CHANNEL_DAILY_CAP = 1


def _safe_publish_at(target_upload_at, channel_slug: str, channel_id: int = None,
                     db=None) -> str | None:
    """Return a future publishAt for a short, or None.

    Guards against a stale target_upload_at (in the past) which YouTube would
    reject. If stale, recalculates to the next peak slot via the publish
    scheduler. Never returns a past publishAt.
    """
    if not target_upload_at:
        return None
    try:
        from pipeline.publish_scheduler import _target_is_stale, ensure_future_target_public_at
        from config.config_bridge import get_channel_config
        ch_cfg = get_channel_config(channel_slug)
        tz = getattr(ch_cfg, "PUBLISH_TIMEZONE", "Europe/Madrid")
        warmup = int(getattr(ch_cfg, "PUBLISH_WARMUP_MIN", 5) or 5)
        if _target_is_stale(target_upload_at, timezone_str=tz, warmup_min=warmup):
            logger.info(
                "[%s] Short publishAt stale (%s) — recalculating to future peak",
                channel_slug, str(target_upload_at)[:19],
            )
            return ensure_future_target_public_at(
                target_upload_at, slug=channel_slug, timezone_str=tz,
                db=db, channel_id=channel_id, warmup_min=warmup,
            )
        return str(target_upload_at)
    except Exception as exc:
        logger.warning("[%s] Short publishAt guard failed; using target as-is: %s",
                       channel_slug, exc)
        return str(target_upload_at)


class _PublishTargetTooEarly(RuntimeError):
    """Rendered far ahead of its franja: defer the slot, never fail the short."""


def _wait_until_publish_target(target, *, slot_id: int | None = None,
                               max_wait_hours: float = 8.0,
                               poll_seconds: float = 20.0,
                               _sleep=time.sleep, _now=None) -> float:
    """Block until ``target`` (the planned public time) has arrived.

    Atomic shorts are rendered ``lead`` minutes before their franja and upload
    immediately when rendering finishes. If rendering is faster than the
    estimated lead, the upload must WAIT until the target instead of publishing
    early (root cause of the "everything at the first franja" incident).

    Raises ``_PublishTargetTooEarly`` when the target is absurdly far away: a
    worker should never be dispatched hours early, and publishing early is worse
    than failing. The caller must REPROGRAM the slot (a planning condition) —
    not mark the short as failed nor emit a critical system alert.
    Returns the seconds actually waited (0 when the target already passed).
    """
    target_dt = parse_utc(target)
    if target_dt is None:
        return 0.0
    now_fn = _now or (lambda: datetime.now(UTC))
    now = now_fn()
    if now >= target_dt:
        return 0.0
    remaining = (target_dt - now).total_seconds()
    max_wait_s = max(0.0, float(max_wait_hours) * 3600.0)
    if max_wait_s and remaining > max_wait_s:
        raise _PublishTargetTooEarly(
            f"short slot {slot_id or '-'} dispatched too early for its publish "
            f"target {target_dt.isoformat()} (wait {remaining/3600:.1f}h > "
            f"{max_wait_hours:.1f}h)"
        )
    logger.info(
        "Short slot %s rendered before its franja — waiting %.0fs until %s",
        slot_id or "-", remaining, target_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
    )
    waited = 0.0
    while True:
        now = now_fn()
        remaining = (target_dt - now).total_seconds()
        if remaining <= 0:
            break
        chunk = min(max(0.05, float(poll_seconds)), remaining)
        _sleep(chunk)
        waited += chunk
    return waited


def _publish_target_is_stale(target, *, grace_minutes: float = 15.0,
                             now=None) -> bool:
    """True when a queued short's target is older than the allowed grace.

    A stale target means the planned franja was missed (backlog, cap, restart).
    It must be REPLANNED to a future franja, never published immediately in the
    first tick of the day (that is exactly the morning avalanche).
    """
    target_dt = parse_utc(target)
    if target_dt is None:
        return True
    now = now or datetime.now(UTC)
    return target_dt < now - timedelta(minutes=max(0.0, float(grace_minutes)))


def _youtube_quota_blocked(db=None, channel_slug: str = "") -> bool:
    """Return True when the channel's PROJECT quota breaker is active.

    Fase cuota (ago 2026): breaker PER PROJECT. Sin channel_slug comprueba si
    TODOS los canales activos tienen su proyecto agotado (un solo proyecto
    agotado ya no paraliza los shorts de los demás canales).

    Anti ping-pong: en los últimos 30 min del día-PT se retienen subidas sin
    fijar breaker (la cuota anterior está agotada con casi total seguridad).
    """
    try:
        from config.settings import YT_REMEDIATION_MODE
        if YT_REMEDIATION_MODE:
            return True
        from api.services.quota_tracker import in_pt_day_end_window
        if in_pt_day_end_window():
            return True
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        if channel_slug:
            return db.is_quota_exhausted_for_channel(channel_slug)
        # Sin canal concreto: solo bloquear si TODOS los canales están agotados
        return db.all_channels_quota_exhausted()
    except Exception as exc:
        logger.debug("Shorts quota guard skipped: %s", exc)
    return False


# ── Hard spam filter helpers ────────────────────────────────────

def _record_short_spam_strike(channel_id: int, channel_slug: str, db=None,
                              video_id: str = None, reason: str = None) -> int:
    """Deprecated compatibility shim. Kept only so stale imports stay harmless.

    A watch-page / availability observation is never a confirmed strike.  All
    enforcement now goes through ``api.services.channel_enforcement``; this
    shim records an informational ``video_removed_unconfirmed`` observation and
    returns 0 (no strike, no block, no pacing change).
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    try:
        from api.services.channel_enforcement import record_watch_page_observation
        record_watch_page_observation(
            db, channel_id=channel_id, video_id=video_id or "",
            visibility="removed", confirmations=1, source="watch_page",
        )
    except Exception as exc:
        logger.warning("[%s] removal observation record failed: %s", channel_slug, exc)
    return 0


def _channel_shorts_spam_blocked(channel_id: int, db=None) -> bool:
    """Return True if the channel's shorts are blocked by a spam strike."""
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    from api.services.channel_policy import get_channel_strike_state
    return get_channel_strike_state(channel_id, db)["strike_active"]


def _shorts_paused(db=None) -> bool:
    """Kill-switch global de shorts (manual). True si `shorts_paused` o
    `scheduler_paused` están activos en system_state."""
    try:
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        return db.get_system_state("shorts_paused") == "true" or \
            db.get_system_state("scheduler_paused") == "true"
    except Exception:
        return False


# ── Modo drenaje (short_drain_mode) ───────────────────────────────
# Cuando hay un backlog de shorts nativos generados y aún sin subir, el
# operador puede activar un MODO DRENAJE: se PAUSA la generación de nuevos
# nativos SOLO en los canales que ya superan el piso (POR CANAL, no global) y
# la válvula de goteo SIGUE subiendo la cola FIFO a su ritmo normal. Así la
# reserva se vacía sin dejar secos a los canales que no tienen backlog.
#
# Persistencia: system_state["short_drain_mode"] == "true". Auto-resume: cuando
# TODOS los canales activos bajan de SHORT_DRAIN_FLOOR_PER_CHANNEL nativos en
# cola, el flag se apaga solo y la fábrica vuelve a generar.
SHORT_DRAIN_FLOOR_PER_CHANNEL = 3


def _channel_queued_native_shorts(cid: int, db=None) -> int:
    """Shorts nativos 'generated' y REALMENTE subibles (archivo en disco,
    sin youtube_id y con marcador ASR válido).

    Cuenta solo lo que la válvula podría subir de verdad: un canal cuya cola
    son shorts sin certificado ASR (p. ej. standalone con el marcador perdido)
    no está "drenando" nada, así que no debe quedar suprimido por el drenaje
    ni impedir su auto-resume.
    """
    import sqlite3 as _sql_qn
    from config.settings import DATABASE_PATH as _DBP_QN
    try:
        with _sql_qn.connect(str(_DBP_QN), timeout=10) as _conn_qn:
            rows = _conn_qn.execute(
                """SELECT file_path FROM shorts
                   WHERE channel_id = ? AND type = 'native'
                     AND status = 'generated'
                     AND file_path IS NOT NULL AND file_path != ''
                     AND (youtube_id IS NULL OR youtube_id = '')""",
                (cid,),
            ).fetchall()
        n = 0
        for (fp,) in rows or []:
            if not fp or not Path(fp).exists():
                continue
            try:
                from pipeline import narration_verify as _nv
                if _nv.upload_gate_enabled() and not _nv.has_valid_video_marker(fp):
                    continue
            except Exception:
                # Si el gate no se puede evaluar, contar (lado conservador: no
                # reanudar el drenaje a ciegas).
                pass
            n += 1
        return n
    except Exception:
        return 0


# ── Reparto justo (round-robin) entre canales ─────────────────────
# get_channels() ordena por created_at DESC, así que el canal activo más
# reciente sale siempre primero en CUALQUIER bucle. Con "break al primer
# despacho" (standalone) o "max_per_pass" (válvula), ese canal acaparaba los
# cupos (caso dic-2026: canal5 generaba todos los standalone). Estos helpers
# ordenan por el último turno: el que lleva más tiempo sin recibir uno, va
# primero. Estado en system_state, sin migración.

def _round_robin_channels(channels: list[dict], db, key: str) -> list[dict]:
    """Ordena canales por su último turno (más antiguo primero)."""
    def _last(ch: dict) -> float:
        cid = int(ch.get("id", 0) or 0)
        try:
            v = db.get_system_state(f"shorts_rr_{key}_{cid}") if db is not None else None
            return float(v) if v else 0.0
        except Exception:
            return 0.0

    return sorted(
        channels or [],
        key=lambda ch: (_last(ch), int(ch.get("id", 0) or 0)),
    )


def _mark_round_robin_turn(db, key: str, channel_id: int) -> None:
    try:
        if db is not None:
            db.set_system_state(f"shorts_rr_{key}_{int(channel_id)}", str(time.time()))
    except Exception:
        pass


def _short_drain_enabled(db=None) -> bool:
    """True si el modo drenaje de shorts está activo (kill-switch manual)."""
    try:
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        return db.get_system_state("short_drain_mode") == "true"
    except Exception:
        return False


def short_drain_backlog(db=None) -> dict:
    """{channel_id: nativos_en_cola} para canales activos (solo tipo native
    subible). Útil para endpoint de estado y para la decisión de auto-resume."""
    out: dict[int, int] = {}
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    try:
        channels = db.get_channels(active_only=True) or []
    except Exception:
        return out
    for ch in channels or []:
        cid = int(ch.get("id", 0) or 0)
        if not cid:
            continue
        out[cid] = _channel_queued_native_shorts(cid, db=db)
    return out


def _short_drain_done(db=None) -> bool:
    """True si todos los canales activos bajaron del piso de drenaje."""
    backlog = short_drain_backlog(db)
    if not backlog:
        return True
    return all(
        count <= SHORT_DRAIN_FLOOR_PER_CHANNEL for count in backlog.values()
    )


def _short_drain_auto_resume(db=None):
    """Si el modo drenaje está activo y el backlog ya bajó del piso, lo apaga
    (auto-resume). Devuelve True si hizo la transición."""
    if not _short_drain_enabled(db):
        return False
    if not _short_drain_done(db):
        return False
    try:
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        db.set_system_state("short_drain_mode", "false")
        logger.info(
            "Modo drenaje de shorts COMPLETADO — backlog bajo piso "
            "(%d/canal) — reanudando generación de nativos",
            SHORT_DRAIN_FLOOR_PER_CHANNEL,
        )
        return True
    except Exception as exc:
        logger.warning("short_drain auto-resume falló: %s", exc)
        return False


def _drain_suppressed_channel_ids(db=None) -> set:
    """Canales cuya generación de nativos queda suprimida por el drenaje.

    El modo drenaje ya NO es un corte global: solo se suprimen los canales que
    YA tienen cola >= piso (``SHORT_DRAIN_FLOOR_PER_CHANNEL``). Los canales
    secos (< piso) siguen generando, de modo que un backlog concentrado en un
    canal (p.ej. canal5 con 44) no deja sin shorts a los demás (canal2/canal3).

    Devuelve un conjunto vacío si el drenaje está apagado.
    """
    if not _short_drain_enabled(db):
        return set()
    try:
        backlog = short_drain_backlog(db)
    except Exception:
        return set()
    return {
        cid for cid, n in backlog.items()
        if int(n or 0) >= SHORT_DRAIN_FLOOR_PER_CHANNEL
    }


# Tope global duro de shorts/día (todos los canales sumados). Evita el volumen
# que dispara el spam de YouTube (histórico: 15-40/día → penalización).
GLOBAL_SHORTS_PER_DAY_CAP = 6


def _global_shorts_daily_cap_reached(db=None) -> bool:
    """True si ya se subieron >= GLOBAL_SHORTS_PER_DAY_CAP shorts hoy (global).

    v48: cuenta por youtube_id (cualquier status publicado o programado), porque
    un short subido como private+publishAt tiene status='scheduled' hasta que el
    reconciliador confirme la publicación. El tope anti-spam mide SUBIDAS, no
    publicaciones.
    """
    try:
        import sqlite3 as _sql_cap
        from config.settings import DATABASE_PATH as _DBP_CAP
        day_start, day_end = madrid_day_range()
        with _sql_cap.connect(str(_DBP_CAP), timeout=10) as _conn_cap:
            row = _conn_cap.execute(
                """SELECT COUNT(*) FROM shorts
                   WHERE youtube_id IS NOT NULL AND youtube_id != ''
                      AND published_at >= ? AND published_at < ?""", (day_start, day_end)
            ).fetchone()
        return (row[0] if row else 0) >= _global_shorts_daily_cap()
    except Exception:
        return False


def _channel_hard_daily_short_cap_reached(channel_id: int, db=None) -> bool:
    """True si el canal ya SUBIÓ hoy >= SHORTS_HARD_PER_CHANNEL_DAILY_CAP shorts.

    Cap duro por canal (native+clip), independiente de la config de planning y
    NO saltable por force-dispatch/catch-up. Cuenta cualquier short con
    youtube_id asignado hoy (subido, aunque sea private programado), porque lo
    que dispara el flag de YouTube es la SUBIDA, no la publicación.

    Fix (cola unificada, ago 2026): se cuenta por `published_at` (fecha real de
    SUBIDA) en vez de `created_at` (fecha de GENERACIÓN). Para shorts generados
    a cola y subidos días después, `created_at` es el día de generación, lo que
    hacía que el tope duro los subestimara y permitiera >1 subida/día. Todas las
    rutas de subida setean `published_at=now` junto a `youtube_id`, así que
    `published_at` refleja siempre la fecha de subida.
    """
    try:
        import sqlite3 as _sql_pc
        from config.settings import DATABASE_PATH as _DBP_PC
        # Con política explícita el cupo aprobado es de NATIVOS: los clips están
        # desactivados permanentemente y una subida legacy de clip no debe
        # consumir el hueco nativo del canal (fix ago 2026).
        _native_only = False
        try:
            from api.services.gradual_resume import get_explicit_delivery_policy
            _native_only = get_explicit_delivery_policy(channel_id, db) is not None
        except Exception:
            pass
        _type_clause = "AND type IN ('native','standalone')" if _native_only else ""
        day_start, day_end = madrid_day_range()
        with _sql_pc.connect(str(_DBP_PC), timeout=10) as _conn_pc:
            row = _conn_pc.execute(
                f"""SELECT COUNT(*) FROM shorts
                   WHERE channel_id = ?
                     AND youtube_id IS NOT NULL
                     AND youtube_id != ''
                     {_type_clause}
                      AND published_at >= ? AND published_at < ?""",
                 (channel_id, day_start, day_end),
            ).fetchone()
        return (row[0] if row else 0) >= _hard_daily_cap(channel_id, db)
    except Exception:
        return False


def _recent_short_titles(channel_id: int,
                         days: int = TITLE_SIMILARITY_LOOKBACK_DAYS,
                         limit: int = TITLE_SIMILARITY_LOOKBACK_LIMIT) -> list[tuple[int, str]]:
    """Return [(short_id, title)] for recent shorts of the channel."""
    import sqlite3 as _sql_titles
    from config.settings import DATABASE_PATH as _DBP_T
    try:
        with _sql_titles.connect(str(_DBP_T), timeout=10) as _conn_t:
            rows = _conn_t.execute(
                """SELECT id, title FROM shorts
                   WHERE channel_id = ? AND title IS NOT NULL AND title != ''
                     AND date(created_at) >= date('now', 'localtime', ?)
                   ORDER BY created_at DESC LIMIT ?""",
                (channel_id, f"-{days} days", limit),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]
    except Exception:
        return []


# Palabras función que NO deben contar como evidencia de título duplicado
# (fix ago 2026). Dos títulos de temas distintos pueden compartir artículos y
# conectores ("el/la/de/que/en/the/of...") y dar un overlap alto sin ser spam.
TITLE_SIMILARITY_STOPWORDS = frozenset({
    "el", "la", "los", "las", "lo", "un", "una", "unos", "unas",
    "y", "o", "u", "e", "de", "del", "que", "quien", "cual", "a", "al",
    "en", "con", "por", "para", "sin", "sobre", "entre", "hasta", "desde",
    "se", "su", "sus", "mi", "tu", "es", "son", "era", "fue", "no", "si",
    "cuando", "como", "mas", "más", "pero", "porque", "también", "hay",
    "the", "and", "of", "to", "in", "for", "on", "with", "at", "from",
    "by", "is", "are", "was", "this", "that", "an",
})


def _titles_too_similar(title_a: str, title_b: str,
                        threshold: float = TITLE_SIMILARITY_THRESHOLD) -> bool:
    """Token-overlap similarity. Near-duplicate titles = spam signal.

    (fix ago 2026) Usa DOS métricas para no debilitar el anti-spam:
    - `meaningful` overlap: solo palabras con contenido (sin stopwords) —
      detecta duplicados reales de contenido y evita falsos positivos por
      palabras función ("EL MISTERIO DE LA CASA..." vs "EL MISTERIO DE LA
      MONTAÑA..." ya NO chocan solo por el patrón de gancho).
    - `raw` overlap ≥ 0.8: red de seguridad para títulos casi idénticos
      literalmente (p. ej. el MISMO título repetido, que daba 1.0 y era el
      caso que se veía en bucle en los logs).
    """
    if not title_a or not title_b:
        return False
    import re as _re_sim
    raw_a = set(_re_sim.findall(r"[a-z0-9áéíóúüñ]+", title_a.lower()))
    raw_b = set(_re_sim.findall(r"[a-z0-9áéíóúüñ]+", title_b.lower()))
    if not raw_a or not raw_b:
        return False
    meaningful_a = raw_a - TITLE_SIMILARITY_STOPWORDS
    meaningful_b = raw_b - TITLE_SIMILARITY_STOPWORDS
    if meaningful_a and meaningful_b:
        meaningful_overlap = len(meaningful_a & meaningful_b) / max(len(meaningful_a), len(meaningful_b))
        if meaningful_overlap >= threshold:
            return True
    raw_overlap = len(raw_a & raw_b) / max(len(raw_a), len(raw_b))
    return raw_overlap >= 0.8


def _recent_longform_titles(channel_id: int,
                            days: int = TITLE_SIMILARITY_LOOKBACK_DAYS,
                            limit: int = TITLE_SIMILARITY_LOOKBACK_LIMIT,
                            exclude_id: Optional[int] = None) -> list[tuple[int, str]]:
    """Return [(video_id, titulo_final)] for recent long-form videos of the channel.

    `exclude_id`: opcional, salta ese vídeo de la lista (evita que un vídeo se
    compare contra su PROPIO título ya guardado en la DB — el bug del falso
    positivo "se parece a long-form #N" donde N es el propio vídeo).
    """
    import sqlite3 as _sql_titles
    from config.settings import DATABASE_PATH as _DBP_T
    try:
        with _sql_titles.connect(str(_DBP_T), timeout=10) as _conn_t:
            sql = """SELECT id, COALESCE(titulo_final, '') FROM videos
                     WHERE channel_id = ? AND titulo_final IS NOT NULL AND titulo_final != ''
                       AND date(created_at) >= date('now', 'localtime', ?)"""
            params: list = [channel_id, f"-{days} days"]
            if exclude_id is not None:
                sql += " AND id != ?"
                params.append(exclude_id)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            rows = _conn_t.execute(sql, params).fetchall()
        return [(r[0], r[1]) for r in rows]
    except Exception:
        return []


def _title_similar_to_recent(channel_id: int, title: str,
                             check_shorts: bool = True,
                             check_longform: bool = True,
                             exclude_longform_id: Optional[int] = None) -> tuple[bool, str]:
    """True si el título se parece a un short o long-form reciente del canal.

    (antiban, ago 2026): los títulos casi duplicados entre shorts y long-form
    son una señal clásica de spam de YouTube. Devuelve (es_similar, descripción
    del conflicto) para logs/alertas.

    `exclude_longform_id`: id del vídeo cuyo título se está comprobando; se
    excluye de la comparación contra long-forms para que un vídeo NUNCA se
    flagge a sí mismo (el título ya está guardado en `videos` cuando se chequea).
    """
    if not title:
        return False, ""
    if check_shorts:
        for prev_id, prev_title in _recent_short_titles(channel_id):
            if _titles_too_similar(title, prev_title):
                return True, f"short #{prev_id} '{prev_title[:50]}'"
    if check_longform:
        for prev_id, prev_title in _recent_longform_titles(
                channel_id, exclude_id=exclude_longform_id):
            if _titles_too_similar(title, prev_title):
                return True, f"long-form #{prev_id} '{prev_title[:50]}'"
    return False, ""


def warn_if_title_similar(channel_id: int, channel_slug: str, video_id: int,
                          title: str, db=None) -> bool:
    """Alerta (una vez por vídeo) si un título long-form se parece a contenido
    reciente del mismo canal. NO bloquea la generación: solo avisa al operador
    (antiban, ago 2026). Devuelve True si era similar.
    """
    try:
        similar, what = _title_similar_to_recent(channel_id, title,
                                                 check_shorts=True, check_longform=True,
                                                 exclude_longform_id=video_id)
        if not similar:
            return False
        logger.warning(
            "[%s] Long-form title similar to recent %s: '%s' — señal de spam, revisar",
            channel_slug, what, str(title)[:60],
        )
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        key = f"title_sim_alert_{video_id}"
        if db.get_system_state(key):
            return True
        db.set_system_state(key, "1")
        from api.services.lifecycle_monitor import create_alert
        create_alert(
            db, entity_type="video", entity_id=video_id, channel_id=channel_id,
            alert_type="title_similarity_warning", severity="warning",
            title=f"Título de vídeo similar a contenido reciente ({channel_slug})",
            message=(
                f"El título del vídeo #{video_id} se parece a {what}. "
                f"Los títulos casi duplicados son una señal clásica de spam de "
                f"YouTube: edita el título antes de publicar si es un duplicado."
            ),
            metadata={"video_id": video_id, "conflict": what},
        )
        return True
    except Exception as exc:
        logger.debug("warn_if_title_similar failed: %s", exc)
        return False

# ── Auto-mark altered content helper (shorts) ─────────────────

def _auto_mark_ia_for_short(yt_id: str, channel_slug: str, account: str, short_id: int):
    """Background thread: mark short as AI-generated content.
    
    No end screens — YouTube doesn't support them on Shorts.
    """
    import time as _time
    from pipeline.youtube_browser import cleanup_browser_thread
    from api.services.egress_delegation import egress_client_for

    _egress = egress_client_for(channel_slug)
    browser = None
    if _egress is None:
        from pipeline.youtube_browser import get_browser
        browser = get_browser(account)

    try:
        _time.sleep(20)  # Wait for YouTube to finish processing
        if _egress is not None:
            _r = _egress.browser_action("mark_altered", account=account,
                                        params={"video_id": yt_id})
            success = bool(_r.get("ok"))
        else:
            from pipeline.youtube_browser import mark_altered_content_robust
            success = mark_altered_content_robust(browser, yt_id, attempts=3)
        if success:
            import sqlite3
            from config.settings import DATABASE_PATH
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=10)
            conn.execute(
                "UPDATE shorts SET manual_altered_content_done = 1 WHERE id = ?",
                (short_id,),
            )
            conn.commit()
            conn.close()
            logger.info("[%s] Altered content marked for short %s", channel_slug, yt_id)
        else:
            logger.warning("[%s] Failed to mark altered content for short %s", channel_slug, yt_id)
    except Exception as e:
        logger.warning("[%s] Auto-mark IA error for short %s: %s", channel_slug, yt_id, e)
    finally:
        cleanup_browser_thread()


# ── Auto-link long-form video to short helper ──────────────────

def _processing_poll_delay(attempt: int) -> int:
    """Backoff del poll de procesado: 15s → 30s (4+) → 60s (10+).

    Reduce llamadas videos.list sin penalizar la espera real de encoding.
    """
    if attempt < 4:
        return 15
    if attempt < 10:
        return 30
    return 60


def _wait_until_processed(channel_slug: str, yt_id: str, timeout: int = 300) -> bool:
    """Poll YouTube Data API until the video finishes processing.

    Checks processingDetails.processingStatus via YouTube Data API v3.
    Waits until status transitions from "processing" to "succeeded" (or fails).

    If the API is unavailable, falls back to exponential backoff sleep
    as a best-effort substitute.

    Args:
        channel_slug: Channel slug for auth.
        yt_id: YouTube video ID to check.
        timeout: Maximum total wait time in seconds (default 5 min).

    Returns:
        True when the video is ready (processingStatus != "processing").
        False if timeout is reached or the API consistently fails.
    """
    import time as _time

    start = _time.monotonic()
    api_attempts = 0
    api_failures = 0

    while True:
        elapsed = _time.monotonic() - start
        if elapsed > timeout:
            logger.warning("[%s] Timeout waiting for video %s to finish processing (%.0fs)",
                           channel_slug, yt_id, elapsed)
            return False

        # ── Try YouTube Data API ────────────────────────────────
        try:
            # Canal gestionado: consultar el estado vía su gateway.
            from api.services.egress_client import get_egress_client
            _egress = get_egress_client(channel_slug)
            if _egress is not None:
                try:
                    st = _egress.get_video_status(yt_id)
                except Exception as _eg_exc:  # noqa: BLE001
                    api_failures += 1
                    logger.warning("[%s] gateway get_video_status falló: %s",
                                   channel_slug, _eg_exc)
                    _time.sleep(min(15, 2 + api_failures))
                    continue
                ps = st.get("processing_status") or st.get("upload_status") or ""
                if ps == "failed":
                    return False
                if ps in ("succeeded", "processed"):
                    return True
                api_attempts += 1
                _time.sleep(5)
                continue

            from pipeline.youtube_uploader import YouTubeUploader
            uploader = YouTubeUploader(account_name=channel_slug, channel_slug=channel_slug)
            if not uploader.authenticate():
                raise RuntimeError("Authentication failed for " + channel_slug)

            service = uploader._get_service()
            resp = service.videos().list(
                part="processingDetails", id=yt_id
            ).execute()

            # ── Track quota (diagnostic) ──────────────────────────
            try:
                from api.services.quota_tracker import track_quota
                track_quota(channel_slug, "videos.list", 1,
                            yt_id=yt_id, caller="shorts_wait_processed")
            except Exception:
                pass

            items = resp.get("items", [])
            if not items:
                # Video not yet visible in API — still processing
                logger.debug("[%s] Video %s not yet visible in API (attempt %d, %.0fs elapsed)",
                             channel_slug, yt_id, api_attempts + 1, elapsed)
                _time.sleep(_processing_poll_delay(api_attempts))
                api_attempts += 1
                continue

            processing = items[0].get("processingDetails", {})
            status = processing.get("processingStatus", "unknown")
            progress = processing.get("processingProgress", {})

            if status == "succeeded":
                logger.info("[%s] Video %s processing complete (API confirmed in %.0fs, %d attempts)",
                            channel_slug, yt_id, elapsed, api_attempts + 1)
                return True

            if status == "failed":
                reason = processing.get("processingFailureReason", "unknown")
                logger.error("[%s] Video %s processing FAILED: %s", channel_slug, yt_id, reason)
                return False

            if status == "terminated":
                logger.warning("[%s] Video %s processing terminated — may have been taken down",
                               channel_slug, yt_id)
                return False

            # Still "processing"
            parts_processed = progress.get("partsProcessed", "?")
            parts_total = progress.get("partsTotal", "?")
            logger.debug("[%s] Video %s still processing (%s/%s parts, attempt %d, %.0fs elapsed)",
                         channel_slug, yt_id, parts_processed, parts_total,
                         api_attempts + 1, elapsed)
            _time.sleep(_processing_poll_delay(api_attempts))
            api_attempts += 1

        except Exception as api_err:
            api_failures += 1
            logger.debug("[%s] API polling failed for %s (failure %d): %s",
                         channel_slug, yt_id, api_failures, api_err)

            if api_failures >= 3:
                # Too many API failures — fall back to time-based wait
                logger.warning("[%s] API polling failed %d times for %s — "
                               "falling back to exponential backoff sleep",
                               channel_slug, api_failures, yt_id)
                remaining = timeout - elapsed
                if remaining <= 0:
                    return False
                # Conservative sleep: wait the remaining estimated processing time
                # capped at 120s (typical short processing takes 30-90s)
                wait = min(remaining, 120)
                logger.info("[%s] Waiting %.0fs (backoff fallback) for video %s",
                            channel_slug, wait, yt_id)
                _time.sleep(wait)
                return True  # Assume ready after backoff
            else:
                _time.sleep(15)


def _auto_link_longform_for_short(short_yt_id: str, channel_slug: str, account: str,
                                   short_id: int, source_video_id: int):
    """Background thread: link the source long-form video as 'Related video' on a Short.

    YouTube API has no endpoint for this — must use YouTube Studio browser automation.
    Only works for clip-type shorts (source_video_id IS NOT NULL).
    """
    import sqlite3
    from config.settings import DATABASE_PATH
    from pipeline.youtube_browser import cleanup_browser_thread

    try:
        # ── Poll API until the Short finishes processing ──────
        # YouTube needs time to transcode and process the Short before
        # the edit page becomes available. Instead of a hardcoded sleep,
        # we query processingDetails via YouTube Data API.
        if not _wait_until_processed(channel_slug, short_yt_id, timeout=300):
            logger.warning("[%s] Short %s did not finish processing in time — skipping longform link",
                           channel_slug, short_yt_id)
            return

        # Resolve the long-form YouTube video ID
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=10)
        row = conn.execute(
            "SELECT yt_video_id FROM videos WHERE id = ? AND yt_video_id IS NOT NULL AND yt_video_id != ''",
            (source_video_id,),
        ).fetchone()
        conn.close()

        if not row or not row[0]:
            logger.warning("[%s] No YouTube ID for source video #%d — cannot link to short %s",
                           channel_slug, source_video_id, short_yt_id)
            return

        longform_yt_id = row[0]

        # ── Aislamiento por grupos: nunca enlazar un short con el long-form de
        # un canal de otro grupo de egress (IP/cuenta distintos). ──
        from api.services import egress_policy as _epol

        try:
            _owner = _epol.channel_of_db_video(source_video_id)
        except Exception:  # noqa: BLE001
            _owner = ""
        _epol.assert_isolated_pair(channel_slug, _owner, "link_longform")

        from api.services.egress_delegation import egress_client_for
        _egress = egress_client_for(channel_slug)
        if _egress is not None:
            _r = _egress.browser_action("link_longform", account=account,
                                        params={"short_yt_id": short_yt_id,
                                                "longform_yt_id": longform_yt_id})
            success = bool(_r.get("ok"))
        else:
            from pipeline.youtube_browser import get_browser
            browser = get_browser(account)
            success = browser.link_longform_video(short_yt_id, longform_yt_id)

        conn2 = sqlite3.connect(str(DATABASE_PATH), timeout=10)
        if success:
            conn2.execute(
                "UPDATE shorts SET longform_linked = 1, longform_linked_at = datetime('now','localtime') WHERE id = ?",
                (short_id,),
            )
            logger.info("[%s] ✅ Long-form video %s linked to short %s",
                        channel_slug, longform_yt_id, short_yt_id)
        else:
            logger.warning("[%s] Failed to link long-form %s to short %s",
                           channel_slug, longform_yt_id, short_yt_id)
        conn2.commit()
        conn2.close()
    except Exception as e:
        logger.warning("[%s] Auto-link longform error for short %s → source #%d: %s",
                       channel_slug, short_yt_id, source_video_id, e)
    finally:
        cleanup_browser_thread()


# ── Timezone defaults ─────────────────────────────────────────
DEFAULT_TIMEZONE = ZoneInfo("Europe/Madrid")
UTC = timezone.utc

# ── Spacing constants ─────────────────────────────────────────
MIN_SHORTS_GAP_MINUTES = 20    # Minimum generation gap between any same-channel shorts (was 35)
SAME_TYPE_SHORTS_PUBLISH_GAP_MINUTES = 240  # native↔native or clip↔clip min publish gap (90→240: anti-spam tras penalización YT)
CROSS_TYPE_SHORTS_PUBLISH_GAP_MINUTES = 20  # v10.3: native↔clip min publish gap (was 0 — allowed overlap)
CROSS_TYPE_SHORTS_ALLOW_OVERLAP = False     # v10.3: enforce cross-type publish gap
CATCH_UP_BYPASS_HOURS = 6      # v10.3: only skip gap if slot is >6h past-due (was: any past-due)
CLIP_DELAY_AFTER_LONG_MINUTES = 45  # Wait 45 min after long publish before clip
CLIP_END_OF_DAY = 23           # Latest clip target hour (local)
CLIP_END_MIN = 45              # Latest clip target minute
DAY_START_MINUTES = 0           # Allow 24h slots (LATAM overnight slots like 02:37)
DAY_END_MINUTES = 24 * 60       # End of day cap

# ── Jitter: asymmetric — more room before peak, tight after ──
JITTER_BEFORE_MIN = 25         # max minutes before target slot
JITTER_AFTER_MIN = 5           # max minutes after target slot

# ── Generation lead time: shorts need realistic buffer ──────
# v10.3 (Aug 2026): Differentiated by type:
#   - native: full pipeline (LLM + TTS + render + upload) → ~3-7 min real
#   - clip pre-render: upload only (~30s)
#   - clip on-the-fly: extract + render + upload (~3-5 min)
SHORT_GEN_LEAD_MIN = 15           # native shorts (was 5)
SHORT_GEN_LEAD_MIN_CLIP = 5       # pre-rendered clip: just upload
SHORT_GEN_LEAD_MIN_CLIP_ONTHEFLY = 15  # on-the-fly clip: extract + render + upload

# ── Shorts cooldown: minimum minutes between same-channel shorts ──
SHORTS_COOLDOWN_MINUTES = 180  # min gap between same-channel shorts (60→180: anti-spam tras penalización YT)


# ── Pacing dinámico (perfil central "strike mode") ──────────────
# Las constantes de arriba son el FALLBACK del perfil "strike" (no cambia el
# comportamiento actual). El perfil activo (system_state["pacing_profile"])
# gobierna estas claves; relajar los strikes = cambiar el perfil y todo se
# reajusta. Ver api/services/pacing_profile.py.

def _pacing_int(key: str, default: int) -> int:
    try:
        from api.services.pacing_profile import get_pacing_value
        return int(get_pacing_value(key, default=default) or default)
    except Exception:
        return default


def _hard_daily_cap(channel_id: int | None = None, db=None, day=None) -> int:
    """Cap diario por canal, con la política explícita como fuente exacta.

    Precedencia: política explícita (valor EXACTO, sin diluir con el perfil
    global) > entitlement de fase post-strike > perfil global. Encima de la base
    se suma el bonus de la fase rotativa del día (máx. +1), que es la autoridad
    de planificación y nunca relaja bloqueos/gaps.
    """
    base = _pacing_int("shorts_per_channel_day", SHORTS_HARD_PER_CHANNEL_DAILY_CAP)
    if channel_id is None:
        return base
    bonus_shorts = 0
    try:
        from api.services.rotation_strategy import bonus_for
        bonus_shorts = int(bonus_for(channel_id, db, day).get("shorts", 0))
    except Exception:
        bonus_shorts = 0
    try:
        from api.services.channel_policy import policy_value
        # policy_value ya incluye el bonus de rotación; se descuenta para no
        # sumarlo dos veces en las ramas que lo añaden explícitamente.
        base = max(0, int(policy_value(
            channel_id, "native_shorts_per_day", db=db,
            default=base + bonus_shorts, day=day,
        ) or 0) - bonus_shorts)
    except Exception:
        pass
    try:
        from api.services.gradual_resume import get_explicit_delivery_policy
        policy = get_explicit_delivery_policy(channel_id, db)
        if policy is not None:
            _explicit = int(policy["native_shorts_per_day"] or 0)
            return _explicit + (bonus_shorts if _explicit > 0 else 0)
    except Exception:
        pass
    try:
        from api.services.gradual_resume import effective_native_shorts_per_day
        _base = max(base, effective_native_shorts_per_day(channel_id, db))
        return _base + (bonus_shorts if _base > 0 else 0)
    except Exception:
        return base + (bonus_shorts if base > 0 else 0)


_GLOBAL_SHORTS_CAP_CACHE: dict = {"ts": 0.0, "value": None, "path": "", "day": ""}


def _global_shorts_daily_cap() -> int:
    """Cap global de shorts/día = SUMA de los topes configurados por canal.

    La Configuración de Programación es la fuente de verdad: no hay una
    constante global que recorte por debajo. Cacheado 30 s (por ruta de DB)
    para no abrir la DB en cada comprobación del bucle de subida.
    """
    import time as _t
    from config.settings import DATABASE_PATH as _DBP
    from api.time_utils import MADRID
    from datetime import datetime as _dt
    _day = _dt.now(MADRID).date().isoformat()
    now = _t.time()
    cached = _GLOBAL_SHORTS_CAP_CACHE
    if (cached["value"] is not None and cached.get("path") == str(_DBP)
            and cached.get("day") == _day and (now - cached["ts"]) < 30):
        return int(cached["value"])
    total = None
    try:
        from database.db_extended import ExtendedDatabase
        from config.settings import DATABASE_PATH
        from api.services.channel_policy import policy_value
        db = ExtendedDatabase(str(DATABASE_PATH))
        acc = 0
        found = False
        for ch in (db.get_channels(active_only=True) or []):
            cid = int(ch.get("id") or 0)
            if not cid:
                continue
            found = True
            try:
                acc += max(0, int(policy_value(
                    cid, "native_shorts_per_day", db=db, default=0, day=_day,
                ) or 0))
            except Exception:
                continue
        # Solo confiamos en la suma si es > 0: un 0 puede venir de esquemas
        # mínimos/fixtures donde el cap por canal no resuelve. Un 0 real (todos
        # los canales a 0 shorts) ya lo bloquea `_hard_daily_cap` por canal.
        if found and acc > 0:
            total = acc
    except Exception:
        total = None
    if total is None:
        total = _pacing_int("shorts_global_day", GLOBAL_SHORTS_PER_DAY_CAP)
    cached["ts"] = now
    cached["value"] = total
    cached["path"] = str(_DBP)
    cached["day"] = _day
    return int(total)


def _shorts_cooldown_minutes() -> int:
    """Cooldown mínimo entre shorts del mismo canal."""
    return _pacing_int("shorts_cooldown_min", SHORTS_COOLDOWN_MINUTES)


def _same_type_gap_minutes() -> int:
    """Gap mínimo de publicación native↔native / clip↔clip."""
    return _pacing_int("shorts_same_type_gap_min", SAME_TYPE_SHORTS_PUBLISH_GAP_MINUTES)


def _cross_type_gap_minutes() -> int:
    """Gap mínimo de publicación native↔clip."""
    return _pacing_int("shorts_cross_type_gap_min", CROSS_TYPE_SHORTS_PUBLISH_GAP_MINUTES)


def _min_shorts_gap_minutes() -> int:
    """Gap mínimo de generación entre shorts del mismo canal."""
    return _pacing_int("shorts_min_gap_min", MIN_SHORTS_GAP_MINUTES)

# ── Native fallback windows (used when no optimal slots available) ──
NATIVE_WINDOWS = [
    (9, 30),     # morning
    (13, 0),     # midday
    (18, 30),    # evening
    (21, 0),     # prime time
]

# v2 (Aug 2026): expanded from 4 to 7 filler windows to support 10 shorts/day.
FILLER_WINDOWS = [
    (2, 0),     # madrugada
    (4, 0),     # madrugada
    (6, 0),     # amanecer
    (11, 0),    # media mañana
    (14, 0),    # mediodía (post-almuerzo)
    (15, 0),    # mediodía
    (16, 0),    # tarde
]


def _local_to_utc(date_str: str, hour: int, minute: int, tz: ZoneInfo) -> str:
    """Convert a naive local datetime (YYYY-MM-DD HH:MM:SS) to UTC string."""
    dt_local = datetime.strptime(
        f"{date_str} {hour:02d}:{minute:02d}:00", "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=tz)
    dt_utc = dt_local.astimezone(UTC)
    return dt_utc.strftime("%Y-%m-%d %H:%M:%S")


def _day_seed(date_str: str, channel_slug: str, slot_idx: int) -> int:
    """Deterministic seed for a date+channel+slot combination."""
    h = hashlib.md5(f"{date_str}::{channel_slug}::{slot_idx}".encode()).hexdigest()
    return int(h[:8], 16)


def _jitter_minutes(date_str: str, channel_slug: str, slot_idx: int,
                    before_min: int = None, after_min: int = None) -> int:
    """Return deterministic asymmetric jitter (-before_min .. +after_min)."""
    if before_min is None:
        before_min = JITTER_BEFORE_MIN
    if after_min is None:
        after_min = JITTER_AFTER_MIN
    seed = _day_seed(date_str, channel_slug, slot_idx)
    return (seed % (before_min + after_min + 1)) - before_min


def _minutes_to_utc_slot(date_str: str, total_min: int,
                          channel_id: int, channel_slug: str,
                          short_type: str, tz: ZoneInfo,
                          long_slot_position: int = None,
                          slot_position: int = 0,
                          gen_lead_min: int = None) -> dict:
    """Convert a PUBLISH minute-of-day (local tz) to a slot dict.

    ``total_min`` is the target public-publish time. ``scheduled_at`` is
    derived by subtracting ``gen_lead_min`` and MAY fall on the previous day
    (a 09:30 publish with a 60-min lead starts at 08:30 the same day; a 00:30
    publish starts at 23:30 the day before). The old implementation clamped
    the start to 00:00, which made early-morning slots fire late.

    ``date_key`` always stays on the PUBLISH day, even when the render starts
    on the previous calendar day.

    Args:
        gen_lead_min: full render+upload lead time in minutes. Defaults to
            SHORT_GEN_LEAD_MIN only for callers without a channel estimate.
    """
    if gen_lead_min is None:
        gen_lead_min = SHORT_GEN_LEAD_MIN
    gen_lead_min = max(0, int(gen_lead_min))

    # Adjust the publish date for slots planned past midnight, keeping date_key
    # as the original planning day.
    overflow_days = total_min // (24 * 60)
    if overflow_days > 0:
        dt_date = date.fromisoformat(date_str) + timedelta(days=overflow_days)
        effective_date_str = dt_date.isoformat()
        total_min = total_min % (24 * 60)
    else:
        effective_date_str = date_str
        total_min = max(0, total_min)

    h, m = total_min // 60, total_min % 60
    target_utc = _local_to_utc(effective_date_str, h, m, tz)

    # Start = publish - lead. Negative totals (early-morning publishes) must
    # roll the START date backwards instead of clamping to midnight.
    sched_total = total_min - gen_lead_min
    sched_date = date.fromisoformat(effective_date_str) + timedelta(
        days=sched_total // (24 * 60)
    )
    sched_min = sched_total % (24 * 60)
    sh, sm = sched_min // 60, sched_min % 60
    sched_utc = _local_to_utc(sched_date.isoformat(), sh, sm, tz)
    return {
        "channel_id": channel_id,
        "date_key": date_str,  # keep original PUBLISH date
        "scheduled_at": sched_utc,
        "target_upload_at": target_utc,  # legacy alias
        "target_publish_at": target_utc,
        "schedule_lead_min": gen_lead_min,
        "short_type": short_type,
        "long_slot_position": long_slot_position,
        "slot_position": slot_position,
        "channel_slug": channel_slug,
    }


def _channel_lead_minutes(db, channel_id: int) -> int:
    """Estimated render+upload lead for planned native shorts (minutes)."""
    try:
        from api.services.shorts_lead_time import estimate_channel_lead_minutes
        return int(estimate_channel_lead_minutes(channel_id, db))
    except Exception as exc:
        logger.debug("[shorts lead] estimate failed for ch=%s: %s", channel_id, exc)
        return SHORT_GEN_LEAD_MIN


def _load_shorts_optimal_windows(db=None, channel_id=None) -> list[tuple]:
    """Load optimal publish windows for shorts (native or clip).

    Returns list of (hour, minute) tuples, sorted by hour.
    Falls back to NATIVE_WINDOWS if no DB or no optimal slots found.
    """
    windows = list(NATIVE_WINDOWS)  # default fallback
    if db is not None and channel_id is not None:
        try:
            optimal_slots = db.get_optimal_publish_slots(
                channel_id, content_type="short",
            )
            if optimal_slots:
                windows = []
                seen = set()
                for s in optimal_slots:
                    h = s.get("target_hour")
                    m = s.get("target_minute", 0)
                    key = (h, m)
                    if h is not None and key not in seen:
                        windows.append((h, m))
                        seen.add(key)
                windows.sort(key=lambda x: (x[0], x[1]))
                if windows:
                    logger.debug(
                        "_load_shorts_optimal_windows: using %d optimal slots for ch=%d",
                        len(windows), channel_id,
                    )
        except Exception:
            pass
    return windows


def _snap_to_optimal_shorts_window(
    anchor_utc: datetime,
    timezone_str: str = "Europe/Madrid",
    db=None,
    channel_id=None,
    min_delay_min: int = 60,
) -> datetime:
    """Snap a UTC datetime to the nearest upcoming optimal shorts publish window.

    v10.3 (Aug 2026): Used by clip pre-render to ensure clips land in
    optimal publishing windows instead of blind 60-min increments.

    Args:
        anchor_utc: UTC datetime to anchor from (e.g., long video target_public_at).
        timezone_str: Channel timezone for local hour calculations.
        db: Database instance for optimal slots lookup.
        channel_id: Channel ID for optimal slots lookup.
        min_delay_min: Minimum delay from anchor before the first clip can publish.
            Default 60 min (to allow pre-render time).

    Returns:
        UTC datetime snapped to the nearest upcoming optimal window.
        If no window is available within 24h, returns anchor + min_delay_min.
    """
    windows = _load_shorts_optimal_windows(db, channel_id)
    if not windows:
        return anchor_utc + timedelta(minutes=min_delay_min)

    tz = ZoneInfo(timezone_str) if timezone_str else UTC
    anchor_local = anchor_utc.astimezone(tz)
    earliest_local = anchor_local + timedelta(minutes=min_delay_min)

    # Try today's windows first, then tomorrow's
    for day_offset in (0, 1):
        for (h, m) in windows:
            candidate = earliest_local.replace(
                hour=h, minute=m, second=0, microsecond=0,
            )
            if day_offset > 0:
                candidate += timedelta(days=day_offset)
            if candidate > earliest_local:
                result_utc = candidate.astimezone(UTC)
                logger.debug(
                    "_snap_to_optimal_shorts_window: snapped %s → %s "
                    "(window %02d:%02d, delay=%d min)",
                    anchor_utc.isoformat()[:16],
                    result_utc.isoformat()[:16],
                    h, m,
                    int((result_utc - anchor_utc).total_seconds() / 60),
                )
                return result_utc

    # Fallback: no window available (shouldn't happen with 4 windows × 2 days)
    return anchor_utc + timedelta(minutes=min_delay_min)


def _resolve_channel_tz(db, channel_id: int, slug: str) -> ZoneInfo:
    """Zona horaria de publicación del canal (DB → config → Madrid)."""
    tz_str = None
    if db is not None:
        try:
            cfg = db.get_channel_planning_config(channel_id) or {}
            tz_str = cfg.get("publish_timezone")
        except Exception:
            tz_str = None
    if not tz_str:
        try:
            from config.config_bridge import get_channel_config
            tz_str = getattr(get_channel_config(slug), "PUBLISH_TIMEZONE", None)
        except Exception:
            tz_str = None
    try:
        return ZoneInfo(tz_str) if tz_str else DEFAULT_TIMEZONE
    except Exception:
        return DEFAULT_TIMEZONE


def _load_shorts_franjas(db, channel_id: int) -> list[Franja]:
    """Franjas rankeadas de shorts (rank 1 = mejor).

    Usa ``optimal_publish_slots`` si existen; si no, las ventanas nativas de
    respaldo. El orden del reloj NO decide la prioridad: eso lo hace el rank.
    """
    if db is not None:
        try:
            slots = db.get_optimal_slots(channel_id, "short") or []
        except Exception:
            slots = []
        if slots:
            return [
                Franja(
                    int(s.get("target_hour", 0) or 0),
                    int(s.get("target_minute", 0) or 0),
                    int(s.get("slot_rank", i + 1) or (i + 1)),
                )
                for i, s in enumerate(slots)
            ]
    return [
        Franja(int(w[0]), int(w[1]), rank=i + 1)
        for i, w in enumerate(NATIVE_WINDOWS)
    ]


def _short_schedule_lead_minutes(db, channel_id: int) -> int:
    """Lead de un short planificado: render + subida.

    El espaciado global se mantiene en la subida (decisión de producto), pero
    NO se suma al lead: si se sumara sin esperar realmente, el short se
    publicaría antes de su franja. Si la espera ocurre, el short publica unos
    minutos más tarde; el plan conserva la franja.
    """
    return _channel_lead_minutes(db, channel_id)


def _build_shorts_slots_for_channel(
    ch: dict,
    date_str: str,
    native_count: int,
    clips_per_long: int,
    long_video_count: int,
    long_target_hours: list[int],
    global_start_pos: int,
    db=None,
    global_busy: list | None = None,
) -> tuple[list[dict], int]:
    """Genera los slots nativos de UN canal con la regla franja-first.

    - N <= F: N franjas distintas (máxima separación, desempate por rank).
    - N > F: todas las franjas y los extras comparten franja (offset 3 min).
    - El gap same-channel no manda al día siguiente.
    - ``global_busy`` es una preferencia para el espaciado entre canales; si
      no hay franja libre, se permite el solape.
    """
    slug = ch["slug"]
    channel_id = ch["id"]
    pos = global_start_pos

    _db = db
    if _db is None:
        from database.db_extended import ExtendedDatabase
        _db = ExtendedDatabase()

    tz = _resolve_channel_tz(_db, channel_id, slug)
    franjas = _load_shorts_franjas(_db, channel_id)
    lead_min = _short_schedule_lead_minutes(_db, channel_id)

    raw_slots: list[FranjaSlot] = []
    if native_count > 0:
        start_day = date.fromisoformat(date_str)
        earliest = datetime.combine(
            start_day, datetime.min.time(), tzinfo=tz,
        )
        # HOY: una franja ya pasada no es planificable. Antes se asignaba desde
        # medianoche y se descartaba después, dejando el hueco sin rellenar con
        # la siguiente franja. El límite es AHORA, no medianoche.
        _now_local = datetime.now(UTC).astimezone(tz)
        if start_day == _now_local.date():
            earliest = max(earliest, _now_local)
        # Si quedan menos franjas futuras que shorts, no apilar todos en
        # la última; se planifican solo las alcanzables.
        franja_times = [
            datetime.combine(start_day, datetime.min.time(), tzinfo=tz).replace(
                hour=int(f.hour), minute=int(f.minute)
            )
            for f in franjas
        ]
        reachable = [t for t in franja_times if t >= earliest]
        # Solo se recorta si alguna franja del día ya pasó (hoy). En fechas
        # futuras se permite N > F con duplicados.
        if any(t < earliest for t in franja_times):
            effective_count = min(native_count, len(reachable))
        else:
            effective_count = native_count
        if effective_count <= 0:
            return [], pos
        raw_slots = assign_franja_slots(
            franjas,
            [(start_day, effective_count)],
            tz=tz,
            earliest=earliest,
            daily_cap=native_count,
            busy=global_busy or [],
            soft_busy=True,
            soft_gap=True,
            overlap_offset_minutes=3,
            busy_spacing_minutes=_global_publish_spacing_minutes(_db),
        )

    slots = []
    for franja_slot in raw_slots:
        target_dt = franja_slot.when
        total_min = target_dt.hour * 60 + target_dt.minute
        pos += 1
        slot = _minutes_to_utc_slot(
            date_str, total_min, channel_id, slug,
            short_type="native",
            tz=tz,
            long_slot_position=None,
            slot_position=pos,
            gen_lead_min=lead_min,
        )
        slot["channel_name"] = ch.get("name", slug)
        slot["slot_rank"] = franja_slot.franja.rank
        slot["franja_dup_index"] = franja_slot.duplicate_index
        slots.append(slot)
        try:
            _db.record_slot_usage(channel_id, "short", franja_slot.franja.rank)
        except Exception:
            pass

    logger.debug(
        "[%s] Built %d shorts slots (franja-first, lead=%dmin)",
        slug, len(slots), lead_min,
    )

    return slots, pos


def _build_filler_slots_for_channel(
    ch: dict,
    date_str: str,
    fillers_needed: int,
    existing_slots: list[dict],
    global_start_pos: int,
) -> tuple[list[dict], int]:
    """Create filler shorts slots to meet MIN_DAILY_SHORTS floor.

    Fillers are scheduled in low-audience windows (FILLER_WINDOWS)
    and do not cannibalize optimal franja slots. They use the same
    collision resolution as regular native slots to avoid overcrowding.

    Args:
        ch: channel dict
        date_str: YYYY-MM-DD
        fillers_needed: how many extra filler slots to create
        existing_slots: already-built slot dicts for this channel (from _build_shorts_slots_for_channel)
        global_start_pos: current slot position counter

    Returns (filler_slots, next_global_pos).
    """
    slug = ch["slug"]
    channel_id = ch["id"]
    pos = global_start_pos
    try:
        from database.db_extended import ExtendedDatabase
        lead_min = _channel_lead_minutes(ExtendedDatabase(), channel_id)
    except Exception:
        lead_min = SHORT_GEN_LEAD_MIN

    # Load channel timezone from config
    tz = DEFAULT_TIMEZONE
    try:
        from config.config_bridge import get_channel_config
        ch_config = get_channel_config(slug)
        tz_str = getattr(ch_config, "PUBLISH_TIMEZONE", None)
        if tz_str:
            tz = ZoneInfo(tz_str)
    except Exception:
        pass

    # Extract existing slot minute-of-day values to avoid collisions
    existing_minutes = []
    for s in existing_slots:
        # Parse slot's target_upload_at minute
        tu = s.get("target_upload_at", "")
        try:
            parts = str(tu).replace("T", " ").split(" ")
            time_part = parts[1].split(":")
            h, m = int(time_part[0]), int(time_part[1])
            existing_minutes.append(h * 60 + m)
        except (ValueError, IndexError):
            pass

    filler_slots = []
    for i in range(fillers_needed):
        # Round-robin through filler windows
        franja_h, franja_m = FILLER_WINDOWS[i % len(FILLER_WINDOWS)]
        base_min = franja_h * 60 + franja_m
        jitter = _jitter_minutes(date_str, f"{slug}_filler", i,
                                 before_min=15, after_min=15)
        total_min = base_min + jitter
        total_min = max(0, min(total_min, 24 * 60 - 1))

        # Resolve collisions with existing slots (same type = native)
        pushed_min = total_min
        for prev_min in sorted(existing_minutes):
            if pushed_min - prev_min < _same_type_gap_minutes():
                pushed_min = prev_min + _same_type_gap_minutes()

        existing_minutes.append(pushed_min)
        existing_minutes.sort()

        slot = _minutes_to_utc_slot(
            date_str, pushed_min, channel_id, slug,
            short_type="native",
            tz=tz,
            long_slot_position=None,
            slot_position=pos + 1,
            gen_lead_min=lead_min,
        )
        pos += 1
        slot["channel_name"] = ch.get("name", slug)
        slot["slot_rank"] = -1  # filler — no optimal slot rank
        slot["is_filler"] = True  # mark so UI/analytics can distinguish
        filler_slots.append(slot)

    logger.debug(
        "[%s] Added %d filler slots (total now %d)",
        slug, len(filler_slots), len(existing_slots) + len(filler_slots),
    )

    return filler_slots, pos


def _get_yesterday_published_count(channel_id: int, date_str: str, db=None) -> int:
    """Count long-form videos published/uploaded on the day before date_str.
    
    Clip shorts are now based on yesterday's published videos (not today's planned).
    Returns the count of videos with status IN ('uploaded','published','uploaded_private')
    for the date_key = (date_str - 1 day).
    """
    from datetime import datetime as _dt, timedelta
    yesterday = (_dt.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        if db is None:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        count = db.count_completed_videos_for_date(channel_id, yesterday)
        return count
    except Exception as exc:
        logger.debug("Yesterday published count lookup failed for ch%d date=%s: %s",
                     channel_id, yesterday, exc)
        return 0


def _get_planned_long_video_count(channel_id: int, date_str: str) -> tuple[int, list[int]]:
    """Get how many long-form videos are planned today for a channel.

    Returns (count, target_hours_cest_list).
    Falls back to deterministic calculation if no planned_slots exist yet.
    """
    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
        # Try planned_slots first (most accurate)
        slots = db.get_planned_slots(date_key=date_str, channel_id=channel_id)
        if slots:
            # Count non-cancelled slots
            active = [s for s in slots if s.get("status") != "cancelled"]
            count = len(active)
            # Extract target upload hours (local tz, parse from DB string)
            hours = []
            for s in active:
                tu = s.get("target_upload_at") or s.get("target_public_at") or s.get("scheduled_at") or ""
                try:
                    parts = tu.replace("T", " ").strip().split(" ")[1].split(":")[:2]
                    h = int(parts[0])
                    hours.append(h)
                except (ValueError, IndexError):
                    pass
            if count > 0:
                logger.debug("Channel %d: %d planned longs today → %s", channel_id, count, hours)
                return count, hours

        # Fallback: compute deterministic videos_per_day from channel config
        ch = db.get_channel(channel_id)
        if not ch:
            return 0, []
        # Use planning_service._resolve_videos_per_day for alternate patterns
        try:
            import json as _json
            config = _json.loads(ch.get("config_json", "{}"))
            pattern = config.get("alternate_pattern")
            if pattern and isinstance(pattern, list) and len(pattern) >= 2:
                day_ordinal = datetime.strptime(date_str, "%Y-%m-%d").toordinal()
                offset = config.get("alternate_offset", 0)
                idx = (day_ordinal + offset) % len(pattern)
                count = pattern[idx]
            else:
                count = config.get("videos_per_day", 0)
        except (ValueError, TypeError, KeyError):
            count = 0

        return max(0, count), []
    except Exception as exc:
        logger.debug("Long video count lookup failed for ch%d: %s", channel_id, exc)
        return 0, []


# ═══════════════════════════════════════════════════════════════════
# v2: Adaptive native/clip distribution
# ═══════════════════════════════════════════════════════════════════

def _load_native_ratio(channel_id: int, db) -> float:
    """Load shorts_native_ratio from DB, falling back to config default."""
    try:
        configs = db.get_shorts_planning_config(channel_id=channel_id)
        if configs and configs[0].get("shorts_native_ratio") is not None:
            ratio = float(configs[0]["shorts_native_ratio"])
            return max(0.10, min(0.90, ratio))
    except Exception:
        pass
    from config.defaults import SHORTS_NATIVE_RATIO
    return SHORTS_NATIVE_RATIO


def _evaluate_adaptive_ratio(channel_id: int, db, current_ratio: float) -> float:
    """Evaluate native vs clip performance and adjust ratio by ±10%.

    Checks every SHORTS_ADAPTIVE_CHECK_DAYS (default 14).
    - If native subs/short > clip * 1.3 → increase native ratio
    - If clip avg_views > native * 1.3 → decrease native ratio
    - Otherwise → maintain
    Clamped to [SHORTS_ADAPTIVE_RATIO_MIN, SHORTS_ADAPTIVE_RATIO_MAX].
    Saves the adjusted ratio back to DB.
    """
    from config.defaults import (
        SHORTS_ADAPTIVE_DISTRIBUTION, SHORTS_ADAPTIVE_CHECK_DAYS,
        SHORTS_ADAPTIVE_RATIO_MIN, SHORTS_ADAPTIVE_RATIO_MAX, SHORTS_ADAPTIVE_STEP,
    )
    if not SHORTS_ADAPTIVE_DISTRIBUTION:
        return current_ratio

    # ── Check if evaluation is due ──
    try:
        last_check_raw = None
        try:
            conn = db._connect()
            row = conn.execute(
                """SELECT value FROM system_state WHERE key = ?""",
                (f"shorts_adaptive_last_check_{channel_id}",),
            ).fetchone()
            conn.close()
            if row:
                last_check_raw = row["value"]
        except Exception:
            pass

        import time as _time
        now_ts = _time.time()
        if last_check_raw:
            last_check_ts = float(last_check_raw)
            days_since = (now_ts - last_check_ts) / 86400
            if days_since < SHORTS_ADAPTIVE_CHECK_DAYS:
                logger.debug(
                    "[shorts_adaptive] ch%d: last check %.1f days ago (<%d) — skipping",
                    channel_id, days_since, SHORTS_ADAPTIVE_CHECK_DAYS,
                )
                return current_ratio
    except Exception:
        pass  # proceed with evaluation if state check fails

    # ── Fetch performance data ──
    try:
        native = db.get_short_type_stats(channel_id, "native", SHORTS_ADAPTIVE_CHECK_DAYS)
        clip = db.get_short_type_stats(channel_id, "clip", SHORTS_ADAPTIVE_CHECK_DAYS)
    except Exception as e:
        logger.warning("[shorts_adaptive] ch%d: stats fetch failed: %s — keeping ratio %.2f",
                       channel_id, e, current_ratio)
        return current_ratio

    # ── Compare ──
    new_ratio = current_ratio
    native_subs = native.get("subs_per_short", 0)
    clip_subs = clip.get("subs_per_short", 0)
    native_views = native.get("avg_views", 0)
    clip_views = clip.get("avg_views", 0)

    logger.info(
        "[shorts_adaptive] ch%d — native: %d shorts, %.1f avg_views, %.1f subs/short | "
        "clip: %d shorts, %.1f avg_views, %.1f subs/short",
        channel_id,
        native.get("total_shorts", 0), native_views, native_subs,
        clip.get("total_shorts", 0), clip_views, clip_subs,
    )

    # Need a minimum of 3 shorts of each type for meaningful comparison
    if native.get("total_shorts", 0) < 3 or clip.get("total_shorts", 0) < 3:
        logger.info(
            "[shorts_adaptive] ch%d: insufficient data (native=%d, clip=%d) — keeping ratio %.2f",
            channel_id,
            native.get("total_shorts", 0), clip.get("total_shorts", 0), current_ratio,
        )
        return current_ratio

    if native_subs > 0 and native_subs > clip_subs * 1.3:
        new_ratio = min(SHORTS_ADAPTIVE_RATIO_MAX, current_ratio + SHORTS_ADAPTIVE_STEP)
        logger.info(
            "[shorts_adaptive] ch%d: native subs/short (%.1f) > clip subs/short (%.1f) ×1.3 "
            "→ INCREASE native ratio %.2f → %.2f",
            channel_id, native_subs, clip_subs, current_ratio, new_ratio,
        )
    elif clip_views > 0 and clip_views > native_views * 1.3:
        new_ratio = max(SHORTS_ADAPTIVE_RATIO_MIN, current_ratio - SHORTS_ADAPTIVE_STEP)
        logger.info(
            "[shorts_adaptive] ch%d: clip avg_views (%.1f) > native avg_views (%.1f) ×1.3 "
            "→ DECREASE native ratio %.2f → %.2f",
            channel_id, clip_views, native_views, current_ratio, new_ratio,
        )
    else:
        logger.info(
            "[shorts_adaptive] ch%d: performance similar — maintaining ratio %.2f",
            channel_id, current_ratio,
        )

    # ── Persist updated ratio and timestamp ──
    if abs(new_ratio - current_ratio) > 0.001:
        try:
            db.update_shorts_planning_config(channel_id, {"shorts_native_ratio": new_ratio})
        except Exception as e:
            logger.warning("[shorts_adaptive] ch%d: failed to persist ratio: %s", channel_id, e)

    try:
        conn = db._connect()
        conn.execute(
            """INSERT OR REPLACE INTO system_state (key, value)
               VALUES (?, ?)""",
            (f"shorts_adaptive_last_check_{channel_id}", str(int(now_ts))),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass

    return new_ratio


def get_shorts_distribution(channel_id: int, db, date_str: str) -> tuple[int, int]:
    """Return (native_count, clip_count) for today based on adaptive ratio.

    Clips are fixed at SHORTS_CLIPS_PER_LONG × yesterday's published long videos.
    Natives fill the rest of the daily quota, floored at SHORTS_MIN_NATIVE_PER_DAY.
    """
    from config.settings import MAX_DAILY_SHORTS
    from config.defaults import SHORTS_CLIPS_PER_LONG, SHORTS_MIN_NATIVE_PER_DAY

    ratio = _evaluate_adaptive_ratio(channel_id, db,
                                    _load_native_ratio(channel_id, db))

    # Clip count is deterministic: clips_per_long × long videos published yesterday
    yesterday_clips = SHORTS_CLIPS_PER_LONG * _get_yesterday_published_count(channel_id, date_str, db)

    total = MAX_DAILY_SHORTS
    # Natives fill the remaining slots (with floor)
    target_natives = max(0, round(total * ratio))
    natives = max(SHORTS_MIN_NATIVE_PER_DAY, target_natives)
    # Real clip capability: don't claim more clips than we can actually produce
    clips = min(yesterday_clips, total)

    logger.info(
        "[shorts_adaptive] ch%d (%s): ratio=%.2f, natives=%d, clips_available=%d, "
        "clips_scheduled=%d, total=%d",
        channel_id, date_str, ratio, natives, yesterday_clips, clips, natives,
    )
    return natives, clips



def _global_publish_spacing_minutes(db) -> int:
    """Separación mínima entre publicaciones de CANALES DISTINTOS (min)."""
    try:
        from api.services.pacing_profile import get_pacing_value
        return max(0, int(get_pacing_value("global_upload_spacing_min", 45, db) or 0))
    except Exception:
        return 45


def _pending_native_distribution_ok(pending: list[dict], db, channel_id: int,
                                    *, min_separation_min: int = 20) -> bool:
    """Whether existing pending native slots are already spread by franja.

    Used to avoid rewriting a correct plan on every reconciliation while still
    repairing the historical bug where every slot sat in the first franja (same
    target/rank or targets only a few minutes apart).
    """
    if len(pending) <= 1:
        return True
    targets = []
    ranks = []
    for slot in pending:
        raw = slot.get("target_publish_at") or slot.get("target_upload_at")
        dt = parse_utc(raw)
        if dt is None:
            return False
        targets.append(dt)
        try:
            ranks.append(int(slot.get("slot_rank") or 0))
        except (TypeError, ValueError):
            ranks.append(0)
    targets.sort()
    span_min = (targets[-1] - targets[0]).total_seconds() / 60.0
    if span_min < min_separation_min:
        return False
    franjas = _load_shorts_franjas(db, channel_id)
    if franjas and len(pending) <= len(franjas):
        positive_ranks = {r for r in ranks if r > 0}
        if len(positive_ranks) < len(pending):
            return False
    return True


def compute_daily_shorts_slots(date_str: str, db=None) -> list[dict]:
    """Compute shorts slots per active channel for a given date (YYYY-MM-DD).

    v2: Native count determined by adaptive native_ratio (35% default).
    Clips are 3 × long_videos_published_yesterday, generated ad-hoc.
    Fillers pad to MIN_DAILY_SHORTS (8) using low-audience windows.
    Timestamps are converted to UTC for storage.

    Returns list of dicts sorted by scheduled_at.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    from config.settings import MIN_DAILY_SHORTS, MAX_DAILY_SHORTS

    # Get active channels
    channels = db.get_channels(active_only=True)
    channels = [ch for ch in channels if ch["slug"] != "test"]

    if len(channels) < 1:
        logger.warning("No active channels found — cannot compute shorts schedule")
        return []

    # Get per-channel shorts configs
    shorts_configs = db.get_shorts_planning_config()
    config_by_chid = {sc["channel_id"]: sc for sc in shorts_configs}

    # ── Quota-aware (ago 2026): cupo de shorts nativos por proyecto GCP ──
    # El reparto del presupuesto automático (6 subidas/día/proyecto) prioriza
    # longs y clips; los nativos se recortan si el proyecto no tiene cupo.
    allocation_ok = False
    native_caps: dict[int, int] = {}
    try:
        from api.services.planning_service import compute_daily_upload_allocation
        alloc = compute_daily_upload_allocation(db, date_str)
        for proj, data in alloc.items():
            for slug, caps in data.get("channels", {}).items():
                for ch in channels:
                    if ch.get("slug") == slug:
                        native_caps[int(ch["id"])] = int(caps.get("native", 0))
                        break
        allocation_ok = True
    except Exception as exc:
        # Fail-closed conservador: si no podemos verificar el cupo del proyecto,
        # NO asumimos techo ilimitado (evita sobre-planificar nativos por encima
        # del tope antiban). Cada canal queda limitado a un mínimo seguro en el loop.
        logger.warning(
            "Shorts planning: quota allocation unavailable (%s) — nativos "
            "limitados conservadoramente a 1/canal", exc,
        )

    all_slots = []
    global_pos = 0
    assigned_global: list[datetime] = []

    for ch in channels:
        ch_id = ch["id"]
        slug = ch["slug"]
        sc = config_by_chid.get(ch_id, {})
        if not sc.get("shorts_enabled", True):
            continue

        native_count = sc.get("shorts_native_per_day", 3)
        clips_per_long = sc.get("shorts_clips_per_long", 3)

        # Fuente ÚNICA: panel "Configuración de Programación" (override) >
        # perfil > fase. El resolver ya incluye el bonus de rotación del día.
        # Antes se usaba effective_native_shorts_per_day(), que no ve el
        # override_json del panel y dejaba el plan en 2/día aunque el panel
        # pidiera 3.
        try:
            from api.services.channel_policy import resolve_channel_policy_values
            native_count = int(resolve_channel_policy_values(
                ch_id, db, day=date_str,
            ).get("native_shorts_per_day", 0) or 0)
        except Exception:
            native_count = int(native_count or 0)
        clips_per_long = 0

        # ── Quota-aware: recortar nativos al cupo del proyecto ──
        cap = native_caps.get(ch_id)
        if cap is not None:
            if cap <= 0:
                logger.info(
                    "[%s] %s: 0 shorts nativos (cupo del proyecto agotado por longs+clips)",
                    slug, date_str,
                )
                continue
            if native_count > cap:
                logger.info(
                    "[%s] %s: shorts nativos %d → %d (cupo del proyecto)",
                    slug, date_str, native_count, cap,
                )
                native_count = cap
        elif not allocation_ok and native_count > 1:
            # Fail-closed: sin información de cupo del proyecto, no asumimos
            # techo ilimitado — limitamos los nativos a un mínimo seguro.
            logger.warning(
                "[%s] %s: allocation de cupo no disponible — nativos %d → 1 (conservador)",
                slug, date_str, native_count,
            )
            native_count = 1

        if native_count == 0 and clips_per_long == 0:
            continue

        # ── Idempotency + repair guard ──────────────────────────────
        # Protected slots are work already done or queued (render finished /
        # running / completed). Pending slots are (re)buildable. We skip only
        # when the day already has ENOUGH protected slots, or when its pending
        # slots are correctly spread across franjas. A clustered legacy plan
        # (all targets in the first franja) is rebuilt instead of preserved.
        protected_native: list[dict] = []
        pending_native: list[dict] = []
        try:
            existing_ch_slots = db.get_shorts_planned_slots(
                date_key=date_str, channel_id=ch_id,
            )
            for s in existing_ch_slots:
                if s.get("short_type") != "native":
                    continue
                status = s.get("status")
                if status in ("running", "completed", "generated") or s.get("short_id"):
                    protected_native.append(s)
                elif status == "pending":
                    pending_native.append(s)
        except Exception:
            protected_native, pending_native = [], []

        if len(protected_native) >= native_count:
            logger.debug(
                "[%s] Skipping %s: %d protected native slots already exist (>=%d configured)",
                slug, date_str, len(protected_native), native_count,
            )
            continue
        if (pending_native
                and len(protected_native) + len(pending_native) >= native_count
                and _pending_native_distribution_ok(pending_native, db, ch_id)):
            logger.debug(
                "[%s] Keeping %s: %d pending native slots already spread by franja",
                slug, date_str, len(pending_native),
            )
            continue

        build_count = max(0, native_count - len(protected_native))
        if build_count <= 0:
            continue

        # Protected slots already occupy franjas: keep the rebuild away from them.
        _protected_busy = []
        for _s in protected_native:
            _raw = _s.get("target_publish_at") or _s.get("target_upload_at")
            _dt = parse_utc(_raw)
            if _dt is not None:
                _protected_busy.append(
                    _dt.astimezone(_resolve_channel_tz(db, ch_id, slug))
                )

        # Dynamic: how many long-form videos were published yesterday?
        # Clip slots are now based on YESTERDAY's published videos, not today's planned.
        yesterday_count = _get_yesterday_published_count(ch_id, date_str, db)
        # No real target hours for yesterday's videos → use empty list (defaults apply)
        long_target_hours: list[int] = []

        channel_slots, global_pos = _build_shorts_slots_for_channel(
            ch, date_str, build_count, clips_per_long,
            yesterday_count, long_target_hours, global_pos,
            db=db,
            global_busy=list(assigned_global) + _protected_busy,
        )
        assigned_global.extend(_protected_busy)
        assigned_global.extend(
            datetime.strptime(s["target_publish_at"], "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=UTC).astimezone(
                _resolve_channel_tz(db, ch["id"], ch["slug"])
            )
            for s in channel_slots
            if s.get("target_publish_at")
        )

        # ── Filler: disabled during quota remediation ──────────────
        # v2: Native shorts count toward the daily floor.
        # Clips are generated ad-hoc after long videos (v26).
        total_planned = native_count

        from config.settings import YT_REMEDIATION_MODE
        if not YT_REMEDIATION_MODE and total_planned < MIN_DAILY_SHORTS:
            fillers_needed = min(
                MIN_DAILY_SHORTS - total_planned,
                MAX_DAILY_SHORTS - total_planned,
            )
            if fillers_needed > 0:
                logger.info(
                    "[%s] Adding %d filler shorts to reach floor (%d < %d): "
                    "planned=%d native",
                    slug, fillers_needed, total_planned, MIN_DAILY_SHORTS,
                    native_count,
                )
                filler_slots, global_pos = _build_filler_slots_for_channel(
                    ch, date_str, fillers_needed, channel_slots, global_pos,
                )
                channel_slots.extend(filler_slots)

        all_slots.extend(channel_slots)

    # El espaciado global ya se aplicó como preferencia en la selección de
    # franjas (global_busy). Aquí no se mueve nada de día.

    # Sort by scheduled_at (start of the atomic render+upload job)
    all_slots.sort(key=lambda s: s["scheduled_at"])

    # Re-number slot positions after final sort
    for pos, s in enumerate(all_slots, 1):
        s["slot_position"] = pos

    return all_slots


def persist_daily_shorts_slots(date_str: str, slots: list[dict], db=None) -> int:
    """Store computed shorts slots, reemplazando solo los canales incluidos.

    La persistencia es por ``(channel_id, date_key)``: replanificar/regenerar
    un canal NO borra los pendientes de otros canales del mismo día. Si
    ``slots`` está vacío no se borra nada (no-op).

    Returns count of stored slots.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    if not slots:
        return 0

    channel_ids = sorted({
        int(s["channel_id"])
        for s in slots
        if s.get("channel_id") is not None
    })
    if channel_ids:
        placeholders = ",".join("?" for _ in channel_ids)
        with db._connect() as conn:
            conn.execute(
                f"""DELETE FROM shorts_planned_slots
                    WHERE date_key = ? AND status = 'pending'
                      AND channel_id IN ({placeholders})""",
                (date_str, *channel_ids),
            )
            conn.commit()

    count = db.create_shorts_planned_slots_batch(slots)
    logger.info("Persisted %d shorts slots for %s", count, date_str)
    return count


def _inject_compensation_native_slots(date_str: str, db) -> int:
    """Inject 2 extra native short slots per channel for today only.
    
    Called from generate_upcoming_shorts() when today's slots already exist
    and would normally be skipped by the early-return guard.
    
    v25: One-day compensation for cancelled clip shorts (2026-07-31).
    Distributes slots across remaining future time windows.
    """
    import sqlite3
    from datetime import datetime, timezone
    from config.settings import DATABASE_PATH
    
    if date_str != '2026-07-31':
        return 0
    
    now_utc = datetime.now(timezone.utc)
    # Future windows from now until 04:00 CEST (02:00 UTC next day)
    # Hour:minute tuples in UTC (CEST = UTC+2)
    future_windows = []
    current_hour = now_utc.hour
    for h in range(current_hour + 1, 24):
        future_windows.append((h, 15))  # hh:15
        future_windows.append((h, 45))  # hh:45
    for h in range(0, 3):  # 00:00–02:00 UTC = 02:00–04:00 CEST
        future_windows.append((h, 15))
        future_windows.append((h, 45))
    
    # Get enabled channels (only active)
    channels = db.get_channels(active_only=True)
    
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    inserted = 0
    slot_idx = 0
    
    for ch in channels:
        ch_id = ch['id']
        slug = ch.get('slug', 'unknown')
        
        # Check if channel already has native slots pending for today
        existing_pending = conn.execute(
            """SELECT COUNT(*) FROM shorts_planned_slots
               WHERE channel_id = ? AND date_key = ? AND short_type = 'native' AND status = 'pending'""",
            (ch_id, date_str),
        ).fetchone()[0]
        
        if existing_pending >= 2:
            continue  # already has enough
        
        needed = 2 - existing_pending
        for n in range(needed):
            if slot_idx >= len(future_windows):
                break
            h, m = future_windows[slot_idx]
            slot_idx += 1
            
            scheduled = f'{date_str} {h:02d}:{m:02d}:00'
            target = f'{date_str} {h:02d}:{m + 5:02d}:00'
            
            # Get max slot_position for this channel+date
            max_pos = conn.execute(
                """SELECT COALESCE(MAX(slot_position), 0) FROM shorts_planned_slots
                   WHERE channel_id = ? AND date_key = ?""",
                (ch_id, date_str),
            ).fetchone()[0]
            
            conn.execute(
                """INSERT INTO shorts_planned_slots
                   (channel_id, date_key, scheduled_at, target_upload_at, short_type,
                    status, slot_position, slot_rank, source_mode)
                   VALUES (?, ?, ?, ?, 'native', 'pending', ?, ?, 'original')""",
                (ch_id, date_str, scheduled, target, max_pos + 1, 9999),
            )
            inserted += 1
    
    conn.commit()
    conn.close()
    logger.info(
        "One-day native compensation: injected %d extra native slots for %s across %d channels",
        inserted, date_str, len(channels),
    )
    return inserted


def normalize_pending_shorts_starts(db=None) -> int:
    """Align every pending native slot's START with the current lead time.

    Slots created before the atomic model had ``scheduled_at`` only 15 minutes
    before the publish target, so a ~45 min render+upload would miss the
    franja. This keeps the target public time and only rewrites the start.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    try:
        pending = db.get_shorts_planned_slots(status="pending")
    except Exception:
        return 0
    leads: dict[int, int] = {}
    updated = 0
    for slot in pending:
        if (slot.get("short_type") or "native") != "native":
            continue
        raw = slot.get("target_publish_at") or slot.get("target_upload_at")
        if not raw:
            continue
        cid = int(slot.get("channel_id") or 0)
        if cid not in leads:
            leads[cid] = _short_schedule_lead_minutes(db, cid)
        lead = leads[cid]
        try:
            target = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
            current = datetime.strptime(
                str(slot.get("scheduled_at"))[:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            continue
        wanted = target - timedelta(minutes=lead)
        if abs((current - wanted).total_seconds()) < 60:
            continue
        try:
            with db._connect() as conn:
                conn.execute(
                    """UPDATE shorts_planned_slots
                          SET scheduled_at = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND status = 'pending'""",
                    (wanted.strftime("%Y-%m-%d %H:%M:%S"), slot["id"]),
                )
                conn.commit()
            updated += 1
        except Exception as exc:
            logger.debug("normalize start failed for slot #%s: %s", slot.get("id"), exc)
    if updated:
        logger.info("Shorts reconcile: %d pending slot start(s) aligned to lead time",
                    updated)
    return updated


def _retime_overdue_pending_slots(db=None, now=None, *,
                                  statuses: tuple[str, ...] = ("pending",),
                                  stale_after_min: int | None = None) -> int:
    """Reparte slots PENDING vencidos (render no llega a la franja).

    Se mantiene el algoritmo per-slot histórico para pendientes. Los slots
    ``generated`` (ya renderizados) se reparten con
    :func:`redistribute_backlog_shorts_slots` en lote por días/cap.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    now_utc = now or datetime.now(UTC)
    moved = 0
    slots_to_retime: list[dict] = []
    for _status in statuses:
        try:
            slots_to_retime.extend(
                db.get_shorts_planned_slots(status=_status) or []
            )
        except Exception:
            continue

    by_channel: dict[int, list[dict]] = {}
    for slot in slots_to_retime:
        if (slot.get("short_type") or "native") != "native":
            continue
        by_channel.setdefault(int(slot["channel_id"]), []).append(slot)

    for channel_id, slots in by_channel.items():
        slug = slots[0].get("channel_slug", "")
        tz = _resolve_channel_tz(db, channel_id, slug)
        lead = _short_schedule_lead_minutes(db, channel_id)
        franjas = _load_shorts_franjas(db, channel_id)
        busy_local = []
        for other in slots:
            raw = other.get("target_publish_at") or other.get("target_upload_at")
            if not raw:
                continue
            try:
                busy_local.append(
                    datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=UTC).astimezone(tz)
                )
            except (ValueError, TypeError):
                continue

        for slot in slots:
            raw = slot.get("target_publish_at") or slot.get("target_upload_at")
            if not raw:
                continue
            try:
                target_utc = datetime.strptime(
                    str(raw)[:19], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=UTC)
            except (ValueError, TypeError):
                continue
            is_generated = (slot.get("status") == "generated")
            if is_generated:
                # Ya está renderizado: no hay lead de render. Solo se
                # replanifica si la franja quedó MUY atrás (backlog); un target
                # recién vencido debe publicarse ya, no moverse.
                grace = timedelta(minutes=max(0, int(stale_after_min or 10)))
                if target_utc >= now_utc - grace:
                    continue
                slot_lead = 0
                earliest = (now_utc + timedelta(minutes=5)).astimezone(tz)
            else:
                if target_utc >= now_utc + timedelta(minutes=lead):
                    continue
                slot_lead = lead
                earliest = (max(now_utc, target_utc)
                            + timedelta(minutes=lead + 5)).astimezone(tz)
            allocated = []
            try:
                for day_offset in range(0, 5):
                    day = earliest.date() + timedelta(days=day_offset)
                    day_earliest = earliest if day_offset == 0 else datetime.combine(
                        day, datetime.min.time(), tzinfo=tz,
                    )
                    candidate_slots = assign_franja_slots(
                        franjas,
                        [(day, 1)],
                        tz=tz,
                        earliest=day_earliest,
                        daily_cap=1,
                        busy=[b for b in busy_local if b != target_utc.astimezone(tz)],
                        soft_busy=True,
                        soft_gap=True,
                        busy_spacing_minutes=_global_publish_spacing_minutes(db),
                    )
                    if candidate_slots:
                        allocated = candidate_slots
                        break
            except Exception as exc:
                logger.debug("[%s] retime allocate failed: %s", slug, exc)
                allocated = []
            if not allocated:
                continue
            new_local = allocated[0].when
            new_rank = int(allocated[0].franja.rank)
            dup_index = int(allocated[0].duplicate_index)

            # Evitar colisión exacta con otro slot del mismo canal/día: si la
            # franja elegida ya está ocupada, se trata como duplicado
            # intencional (misma franja, offset secuencial) y se actualiza el
            # rank para que los guards lo reconozcan.
            try:
                with db._connect() as conn:
                    siblings = conn.execute(
                        """SELECT target_publish_at, slot_rank, franja_dup_index
                           FROM shorts_planned_slots
                           WHERE channel_id = ? AND date_key = ? AND id != ?
                             AND status IN ('pending', 'running', 'generated')
                             AND short_type = 'native'""",
                        (channel_id, new_local.date().isoformat(), slot["id"]),
                    ).fetchall()
                used_times = {str(r["target_publish_at"]) for r in siblings
                              if r["target_publish_at"]}
                same_rank = [int(r["franja_dup_index"] or 0) for r in siblings
                             if int(r["slot_rank"] or 0) == new_rank]
                if same_rank:
                    dup_index = max(same_rank) + 1
                new_local = new_local + timedelta(minutes=3 * max(0, dup_index))
                # Si aun así choca con otra hora, avanzar hasta quedar libre.
                for _ in range(20):
                    candidate = new_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
                    if candidate not in used_times:
                        break
                    dup_index += 1
                    new_local += timedelta(minutes=3)
            except Exception as exc:
                logger.debug("[%s] retime collision check skipped: %s", slug, exc)

            new_utc = new_local.astimezone(UTC)
            start_utc = new_utc - timedelta(minutes=slot_lead)
            try:
                with db._connect() as conn:
                    conn.execute(
                        """UPDATE shorts_planned_slots
                              SET scheduled_at = ?, target_upload_at = ?,
                                  target_publish_at = ?, date_key = ?,
                                  slot_rank = ?, franja_dup_index = ?,
                                  updated_at = CURRENT_TIMESTAMP
                            WHERE id = ? AND status = ?""",
                        (start_utc.strftime("%Y-%m-%d %H:%M:%S"),
                         new_utc.strftime("%Y-%m-%d %H:%M:%S"),
                         new_utc.strftime("%Y-%m-%d %H:%M:%S"),
                         new_local.date().isoformat(), new_rank, dup_index,
                         slot["id"], slot.get("status") or "pending"),
                    )
                    conn.commit()
                busy_local.append(new_local)
                moved += 1
                logger.info(
                    "[%s] Retimed overdue short slot #%s → publish %s (start %s)",
                    slug, slot["id"], new_utc.strftime("%Y-%m-%d %H:%M"),
                    start_utc.strftime("%Y-%m-%d %H:%M"),
                )
            except Exception as exc:
                logger.warning("[%s] retime update failed for #%s: %s",
                               slug, slot["id"], exc)
    if moved:
        logger.info("Shorts reconcile: %d overdue slot(s) retimed", moved)
    return moved


def _native_daily_cap(db, channel_id: int, day: str | None = None) -> int:
    """Shorts nativos/día del canal (panel > perfil > 3 de respaldo)."""
    try:
        from api.services.channel_policy import policy_value
        value = policy_value(
            channel_id, "native_shorts_per_day", db=db, default=0, day=day,
        )
        if value and int(value) > 0:
            return int(value)
    except Exception:
        pass
    try:
        value = db.get_native_shorts_per_day(channel_id)
        if value and int(value) > 0:
            return int(value)
    except Exception:
        pass
    return 3


def _cancel_pending_native_for_day(db, channel_id: int, day_key: str) -> int:
    """Cancela los slots pending (generación) de un canal/día.

    Mientras el canal drena backlog, sus franjas las ocupa el backlog ya
    renderizado: no tiene sentido generar más para ese día.
    """
    try:
        with db._connect() as conn:
            cur = conn.execute(
                """UPDATE shorts_planned_slots
                      SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                    WHERE channel_id = ? AND short_type = 'native'
                      AND status = 'pending' AND date_key = ?""",
                (int(channel_id), str(day_key)[:10]),
            )
            conn.commit()
            return int(cur.rowcount or 0)
    except Exception:
        return 0


def cleanup_stale_completed_shorts_slots(db) -> int:
    """Cancela slots ``completed`` con target futuro de un short publicado OTRO día.

    Si el short se publicó hoy, su slot completed sigue contando capacidad del
    día (el cap anti-spam cuenta subidas). Solo son basura los registros cuyo
    short ya se publicó en un día anterior y quedaron con target futuro.
    """
    try:
        day_start, _day_end = madrid_day_range()
    except Exception:
        return 0
    try:
        import sqlite3
        with db._connect() as conn:
            cur = conn.execute(
                """UPDATE shorts_planned_slots
                      SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                    WHERE status = 'completed' AND short_type = 'native'
                      AND target_publish_at > datetime('now')
                      AND short_id IN (
                          SELECT id FROM shorts
                           WHERE youtube_id IS NOT NULL AND youtube_id != ''
                             AND published_at IS NOT NULL
                             AND published_at < ?)""",
                (day_start,),
            )
            conn.commit()
            return int(cur.rowcount or 0)
    except Exception as exc:
        logger.warning("cleanup completed shorts slots failed: %s", exc)
        return 0


def realign_backlog_shorts_slots(db=None, now=None) -> dict:
    """Re-temporiza el backlog ``generated`` a las franjas ACTUALES.

    Mantiene el reparto por días ya hecho (3/canal/día) y solo reescribe la
    hora/rank de cada slot para que caiga en la franja óptima vigente (5 shorts),
    con la mejor franja siempre y el resto rotando por día. Se llama tras
    "Optimizar franjas" para que el backlog ya renderizado no se quede en las
    franjas antiguas.

    Además cancela slots ``completed`` con target futuro cuyo short ya está
    publicado (registros viejos que robaban capacidad del día).

    Hoy, si ya pasaron franjas, el exceso se empuja al día siguiente libre.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    import sqlite3

    now_utc = now or datetime.now(UTC)
    result = {"realigned": 0, "cancelled_completed": 0, "channels": {}}

    # ── 1. Limpiar completed con target futuro ya publicado ──────────
    try:
        with db._connect() as conn:
            cur = conn.execute(
                """UPDATE shorts_planned_slots
                      SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                    WHERE status = 'completed' AND short_type = 'native'
                      AND target_publish_at > datetime('now')
                      AND short_id IN (
                          SELECT id FROM shorts
                           WHERE youtube_id IS NOT NULL AND youtube_id != ''
                             AND published_at IS NOT NULL)"""
            )
            conn.commit()
            result["cancelled_completed"] = int(cur.rowcount or 0)
    except Exception as exc:
        logger.warning("realign shorts: cleanup completed failed: %s", exc)

    # ── 2. Reunir slots generated desde hoy ──────────────────────────
    try:
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT sps.* FROM shorts_planned_slots sps
                   LEFT JOIN shorts s ON s.id = sps.short_id
                   WHERE sps.status = 'generated' AND sps.short_type = 'native'
                     AND (s.id IS NULL OR s.status = 'generated')
                     AND sps.date_key >= ?""",
                (now_utc.date().isoformat(),),
            ).fetchall()
    except Exception as exc:
        logger.warning("realign shorts: query failed: %s", exc)
        return result

    by_channel: dict[int, list[dict]] = {}
    for row in rows:
        by_channel.setdefault(int(row["channel_id"]), []).append(dict(row))
    if not by_channel:
        return result

    for channel_id, slots in by_channel.items():
        slug = slots[0].get("channel_slug") or ""
        try:
            franjas = _load_shorts_franjas(db, channel_id)
        except Exception:
            franjas = []
        if not franjas:
            continue
        tz = _resolve_channel_tz(db, channel_id, slug)
        today = now_utc.astimezone(tz).date()
        cap = _native_daily_cap(db, channel_id)

        by_day: dict[str, list[dict]] = {}
        for slot in slots:
            dk = str(slot.get("date_key") or "")[:10]
            if dk:
                by_day.setdefault(dk, []).append(slot)
        for dk in by_day:
            by_day[dk].sort(key=lambda s: int(s["id"]))

        extra: list[dict] = []
        realigned_ch = 0
        for dk in sorted(by_day.keys()):
            try:
                day = date.fromisoformat(dk)
            except ValueError:
                continue
            if day < today:
                continue
            day_slots = by_day[dk] + extra
            extra = []
            if not day_slots:
                continue
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=tz)
            earliest = (
                max(midnight, now_utc.astimezone(tz) + timedelta(minutes=5))
                if day == today else midnight
            )
            available = [
                f for f in franjas
                if midnight.replace(hour=int(f.hour), minute=int(f.minute)) >= earliest
            ]
            if not available:
                extra = day_slots
                continue
            k = min(len(day_slots), len(available), cap)
            if k <= 0:
                extra = day_slots
                continue
            try:
                allocated = assign_franja_slots(
                    franjas,
                    [(day, k)],
                    tz=tz,
                    earliest=earliest,
                    daily_cap=k,
                    busy=[],
                    soft_busy=False,
                    soft_gap=False,
                )
            except Exception as exc:
                logger.warning("[%s] realign allocate failed: %s", slug, exc)
                allocated = []
            if not allocated:
                extra = day_slots
                continue
            for franja_slot, slot in zip(allocated, day_slots):
                when_utc = franja_slot.when.astimezone(UTC)
                when_str = when_utc.strftime("%Y-%m-%d %H:%M:%S")
                try:
                    with db._connect() as conn:
                        conn.execute(
                            """UPDATE shorts_planned_slots
                                  SET scheduled_at = ?, target_upload_at = ?,
                                      target_publish_at = ?, date_key = ?,
                                      slot_rank = ?, franja_dup_index = ?,
                                      updated_at = CURRENT_TIMESTAMP
                                WHERE id = ? AND status = 'generated'""",
                            (when_str, when_str, when_str,
                             franja_slot.when.date().isoformat(),
                             int(franja_slot.franja.rank),
                             int(franja_slot.duplicate_index),
                             int(slot["id"])),
                        )
                        conn.commit()
                    realigned_ch += 1
                except Exception as exc:
                    logger.warning("[%s] realign update #%s failed: %s",
                                   slug, slot.get("id"), exc)
            extra = day_slots[len(allocated):]
        if extra:
            logger.warning(
                "[%s] realign: %d slot(s) sin franja futura (se dejan como están)",
                slug, len(extra),
            )
        if realigned_ch:
            result["channels"][slug or str(channel_id)] = realigned_ch
            result["realigned"] += realigned_ch
            logger.info("[%s] Backlog shorts realineado a franjas actuales: %d slot(s)",
                        slug or channel_id, realigned_ch)

    if result["realigned"] or result["cancelled_completed"]:
        logger.info("Shorts realign: %d slots re-temporizados, %d completed viejos cancelados",
                    result["realigned"], result["cancelled_completed"])
    return result


def _assign_slots_to_orphan_shorts(db, now=None) -> int:
    """Crea un slot ``generated`` (vencido) para cada short generado SIN slot.

    Un short ``generated`` sin ninguna fila en ``shorts_planned_slots`` no
    tiene franja: la válvula lo retiene (no se publica a ciegas) y, al no
    existir como slot, ningún replan lo recoloca → se queda en cola para
    siempre (incidente canal5 dic-2026: 11 huérfanos bloqueaban 44 shorts).
    Se crea un slot con target vencido para que ``redistribute`` lo reparta en
    las próximas franjas respetando el cap diario.
    """
    import sqlite3

    now_utc = now or datetime.now(UTC)
    past = (now_utc - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    created = 0
    try:
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT s.id, s.channel_id
                     FROM shorts s
                    WHERE s.type = 'native' AND s.status = 'generated'
                      AND s.file_path IS NOT NULL AND s.file_path != ''
                      AND (s.youtube_id IS NULL OR s.youtube_id = '')
                      AND NOT EXISTS (
                          SELECT 1 FROM shorts_planned_slots sps
                           WHERE sps.short_id = s.id
                             AND sps.status IN ('pending','running','completed','generated')
                      )"""
            ).fetchall()
            for row in rows:
                conn.execute(
                    """INSERT INTO shorts_planned_slots
                       (channel_id, date_key, scheduled_at, target_upload_at,
                        target_publish_at, short_type, status, short_id,
                        slot_position, slot_rank, franja_dup_index, source_mode,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 'native', 'generated', ?, 0, 0, 0,
                               'original', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                    (int(row["channel_id"]), past[:10], past, past, past,
                     int(row["id"])),
                )
                created += 1
            if created:
                conn.commit()
    except Exception as exc:
        logger.warning("Asignación de franja a shorts huérfanos falló: %s", exc)
        return 0
    if created:
        logger.info("Shorts huérfanos (sin franja): %d slot(s) created para replanificar",
                    created)
    return created


def redistribute_backlog_shorts_slots(db=None, now=None, *,
                                      stale_after_min: int = 10,
                                      cancel_orphans: bool = True,
                                      force: bool = False) -> dict:
    """Reparte en lote el backlog de slots ``generated`` (short ya renderizado).

    Modelo de producto (dic 2026): cada canal publica como máximo ``cap``
    shorts al día (3) y tiene 4-5 franjas. El backlog NO puede apilarse en una
    sola franja con offsets de 3 min: se reparte por días completos, ``cap``
    por día, usando franjas distintas (la de mejor rank siempre, el resto rota
    por día). Además:

    - los slots ``generated`` cuyo short ya está ``cancelled``/``failed`` se
      cancelan (slots fantasma que ocupaban franjas);
    - los slots con ``short_id`` nulo (legado/manual) no se cancelan;
    - solo se mueven los targets vencidos más de ``stale_after_min`` (un
      target recién vencido debe publicarse ya, no retrasarse). Con
      ``force=True`` (reparación) también se recolocan los futuros apilados.

    Devuelve ``{"retimed": n, "cancelled_orphans": m, "channels": {...}}``.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    import sqlite3

    now_utc = now or datetime.now(UTC)
    result = {"retimed": 0, "cancelled_orphans": 0, "channels": {}}

    # ── 0. Shorts generados sin slot: darles franja para que entren al reparto ──
    try:
        result["orphan_slots_created"] = _assign_slots_to_orphan_shorts(db, now_utc)
    except Exception as exc:
        logger.warning("redistribute backlog: assign orphan slots failed: %s", exc)

    # ── 1. Cancelar slots fantasma (short cancelled/failed) ──────────
    if cancel_orphans:
        try:
            with db._connect() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT sps.id
                       FROM shorts_planned_slots sps
                       JOIN shorts s ON s.id = sps.short_id
                       WHERE sps.status = 'generated'
                         AND sps.short_type = 'native'
                         AND s.status IN ('cancelled', 'failed')"""
                ).fetchall()
                ids = [int(r["id"]) for r in rows]
                if ids:
                    conn.executemany(
                        "UPDATE shorts_planned_slots "
                        "SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = ?",
                        [(i,) for i in ids],
                    )
                    conn.commit()
                result["cancelled_orphans"] = len(ids)
        except Exception as exc:
            logger.warning("redistribute backlog: cancel orphans failed: %s", exc)

    # ── 2. Reunir slots generated movibles ──────────────────────────
    try:
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT sps.*, s.status AS _short_status
                   FROM shorts_planned_slots sps
                   LEFT JOIN shorts s ON s.id = sps.short_id
                   WHERE sps.status = 'generated'
                     AND sps.short_type = 'native'
                     AND (s.id IS NULL OR s.status = 'generated')"""
            ).fetchall()
    except Exception as exc:
        logger.warning("redistribute backlog: query failed: %s", exc)
        return result

    grace = timedelta(minutes=max(0, int(stale_after_min)))
    by_channel: dict[int, list[dict]] = {}
    for row in rows:
        raw = row["target_publish_at"] or row["target_upload_at"]
        if not raw:
            continue
        try:
            target_utc = datetime.strptime(
                str(raw)[:19], "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        if not force and target_utc >= now_utc - grace:
            continue  # todavía due: la válvula lo sube; no se retrasa
        # force=True (reparación): se recoloca todo el backlog, también el que
        # está apilado en una franja futura o recién vencida.
        by_channel.setdefault(int(row["channel_id"]), []).append(dict(row))

    if not by_channel:
        return result

    spacing = _global_publish_spacing_minutes(db)
    today_local_cache: dict[int, date] = {}

    for channel_id, slots in by_channel.items():
        slug = slots[0].get("channel_slug") or ""
        try:
            franjas = _load_shorts_franjas(db, channel_id)
        except Exception:
            franjas = []
        if not franjas:
            continue
        tz = _resolve_channel_tz(db, channel_id, slug)
        cap = _native_daily_cap(db, channel_id)
        if cap <= 0:
            continue
        today_local = now_utc.astimezone(tz).date()
        today_local_cache[channel_id] = today_local

        # Uso real por día (pendientes/en curso/terminados) para no sobre-pasar
        # el cap al recolocar. Los `generated` que estamos moviendo NO cuentan.
        used: dict[str, int] = {}
        busy: list[datetime] = []
        moving_ids = {int(s["id"]) for s in slots}
        try:
            with db._connect() as conn:
                conn.row_factory = sqlite3.Row
                busy_rows = conn.execute(
                    """SELECT id, date_key, status, target_publish_at, target_upload_at
                       FROM shorts_planned_slots
                       WHERE channel_id = ?
                         AND short_type = 'native'
                         AND status IN ('pending', 'running', 'completed', 'generated')""",
                    (channel_id,),
                ).fetchall()
        except Exception:
            busy_rows = []
        for row in busy_rows:
            if int(row["id"]) in moving_ids:
                continue
            dk = str(row["date_key"] or "")[:10]
            if dk:
                used[dk] = used.get(dk, 0) + 1
            # Los `pending` de días futuros se cancelan si el backlog los
            # necesita; no deben bloquear el reparto por espaciado.
            if str(row["status"]) == "pending":
                continue
            raw = row["target_publish_at"] or row["target_upload_at"]
            dt = parse_utc(raw)
            if dt is not None:
                busy.append(dt.astimezone(tz))

        slots.sort(key=lambda s: (str(s.get("target_publish_at") or ""), int(s["id"])))
        idx = 0
        day = today_local
        retimed_ch = 0
        for _guard in range(0, 366):
            if idx >= len(slots):
                break
            dk = day.isoformat()
            remaining = cap - used.get(dk, 0)
            if remaining <= 0 and idx < len(slots):
                # Liberar capacidad: el backlog ya renderizado sustituye a los
                # slots pending (generación) de ese día.
                freed = _cancel_pending_native_for_day(db, channel_id, dk)
                if freed:
                    used[dk] = max(0, used.get(dk, 0) - freed)
                    remaining = cap - used.get(dk, 0)
            if remaining > 0:
                if day == today_local:
                    earliest = max(
                        datetime.combine(day, datetime.min.time(), tzinfo=tz),
                        now_utc.astimezone(tz) + timedelta(minutes=5),
                    )
                else:
                    earliest = datetime.combine(day, datetime.min.time(), tzinfo=tz)
                k = min(remaining, len(slots) - idx)
                try:
                    allocated = assign_franja_slots(
                        franjas,
                        [(day, k)],
                        tz=tz,
                        earliest=earliest,
                        daily_cap=cap,
                        busy=busy,
                        soft_busy=True,
                        soft_gap=True,
                        busy_spacing_minutes=spacing,
                    )
                except Exception as exc:
                    logger.warning(
                        "[%s] redistribute allocate failed: %s", slug, exc,
                    )
                    allocated = []
                if allocated:
                    for franja_slot, slot in zip(allocated, slots[idx:]):
                        when_utc = franja_slot.when.astimezone(UTC)
                        when_str = when_utc.strftime("%Y-%m-%d %H:%M:%S")
                        try:
                            with db._connect() as conn:
                                conn.execute(
                                    """UPDATE shorts_planned_slots
                                          SET scheduled_at = ?, target_upload_at = ?,
                                              target_publish_at = ?, date_key = ?,
                                              slot_rank = ?, franja_dup_index = ?,
                                              updated_at = CURRENT_TIMESTAMP
                                        WHERE id = ? AND status = 'generated'""",
                                    (when_str, when_str, when_str,
                                     franja_slot.when.date().isoformat(),
                                     int(franja_slot.franja.rank),
                                     int(franja_slot.duplicate_index),
                                     int(slot["id"])),
                                )
                                conn.commit()
                        except Exception as exc:
                            logger.warning(
                                "[%s] redistribute update #%s failed: %s",
                                slug, slot.get("id"), exc,
                            )
                            continue
                        busy.append(franja_slot.when)
                        used[dk] = used.get(dk, 0) + 1
                        idx += 1
                        retimed_ch += 1
                    if idx >= len(slots):
                        break
            day += timedelta(days=1)

        if retimed_ch:
            result["channels"][slug or str(channel_id)] = retimed_ch
            result["retimed"] += retimed_ch
            logger.info(
                "[%s] Backlog shorts redistribuido: %d slot(s) a %d/día",
                slug or channel_id, retimed_ch, cap,
            )

    if result["retimed"] or result["cancelled_orphans"]:
        logger.info(
            "Shorts backlog: %d recolocados, %d slots fantasma cancelados",
            result["retimed"], result["cancelled_orphans"],
        )
    return result


def retime_overdue_shorts_slots(db=None, now=None, *,
                                statuses: tuple[str, ...] = ("pending", "generated"),
                                stale_after_min: int | None = None) -> int:
    """Replanifica slots nativos vencidos.

    - ``pending``: per-slot (el render debe apartarse de una franja ya pasada).
    - ``generated``: en lote por días/cap (nunca apilar el backlog en una
      franja con offsets de 3 min).
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    moved = 0
    if "pending" in statuses:
        try:
            moved += _retime_overdue_pending_slots(
                db, now, statuses=("pending",), stale_after_min=stale_after_min,
            )
        except Exception as exc:
            logger.warning("Pending shorts retime failed: %s", exc)
    if "generated" in statuses:
        try:
            res = redistribute_backlog_shorts_slots(
                db, now=now,
                stale_after_min=int(stale_after_min or 10),
            )
            moved += int(res.get("retimed", 0) or 0)
        except Exception as exc:
            logger.warning("Generated shorts backlog redistribution failed: %s", exc)
    return moved


_LAST_STALE_QUEUE_RETIME_AT = 0.0


def _maybe_retime_stale_queued_shorts(db=None, *, interval_s: float = 300.0,
                                      stale_after_min: int = 10) -> int:
    """Replanifica slots YA GENERADOS cuya franja quedó atrás (backlog).

    Se ejecuta en el tick del dispatcher, ANTES de la válvula de subida. Sin
    esto, un slot `generated` con target de madrugada se drena en el primer
    tick del día (patrón de ráfaga). Con esto, su target se mueve a la próxima
    franja válida y la válvula lo retiene hasta entonces. Throttled para no
    reescribir la cola en cada minuto.
    """
    global _LAST_STALE_QUEUE_RETIME_AT
    now_ts = time.time()
    if now_ts - _LAST_STALE_QUEUE_RETIME_AT < max(0.0, float(interval_s)):
        return 0
    _LAST_STALE_QUEUE_RETIME_AT = now_ts
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    try:
        moved = retime_overdue_shorts_slots(
            db, statuses=("generated",), stale_after_min=stale_after_min,
        )
    except Exception as exc:
        logger.warning("Stale queued short retime failed: %s", exc)
        return 0
    if moved:
        logger.info("Shorts dispatch: %d stale queued slot(s) moved to a future franja",
                    moved)
    return moved


def reconcile_shorts_schedule(db=None, channel_ids=None, start_day=None,
                              horizon_days: int = 7, reason: str = "reconcile") -> dict:
    """ÚNICA entrada de planificación de shorts.

    Calcula el plan del horizonte con el asignador de franjas, deriva la hora
    de inicio restando el lead real de cada canal, reparte las publicaciones
    entre canales y replanifica slots vencidos. Todos los replans (arranque,
    panel, rotación, franjas óptimas, recuperación) deben delegar aquí.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    base_day = datetime.now(DEFAULT_TIMEZONE).date()
    if start_day:
        try:
            base_day = date.fromisoformat(str(start_day)[:10])
        except ValueError:
            pass
    results = {}
    wanted = {int(c) for c in channel_ids} if channel_ids else None

    for day_offset in range(max(1, int(horizon_days))):
        day_str = (base_day + timedelta(days=day_offset)).isoformat()
        try:
            slots = compute_daily_shorts_slots(day_str, db)
            if wanted is not None:
                slots = [s for s in slots if int(s.get("channel_id") or 0) in wanted]

            # Today: drop only slots whose PUBLIC time is already past. A slot
            # whose start passed but whose publish is still in the future must
            # stay (the dispatcher starts it immediately; retime handles stale
            # ones).
            if day_offset == 0 and slots:
                now_utc_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
                future = [
                    s for s in slots
                    if (s.get("target_publish_at") or s.get("target_upload_at") or "")
                    >= now_utc_str
                ]
                dropped = len(slots) - len(future)
                if dropped > 0:
                    logger.info(
                        "Dropped %d shorts slots for %s whose publish time already passed",
                        dropped, day_str,
                    )
                slots = future

            count = persist_daily_shorts_slots(day_str, slots, db) if slots else 0
            results[day_str] = f"{count} slots"
        except Exception as e:
            logger.error("Failed to reconcile shorts schedule for %s: %s", day_str, e)
            results[day_str] = f"ERROR: {e}"

    normalize_pending_shorts_starts(db)
    retime_overdue_shorts_slots(db)
    total = sum(int(v.split()[0]) for v in results.values() if v and v[0].isdigit())
    logger.info(
        "Shorts reconcile (%s): %d days, %d slots", reason, horizon_days, total,
    )
    return results


def generate_upcoming_shorts(days: int = 7, db=None) -> dict:
    """Compat wrapper: delegate to the single reconciliation entry point."""
    return reconcile_shorts_schedule(db=db, horizon_days=days,
                                     reason="generate_upcoming")


def ensure_today_shorts_scheduled(db=None) -> bool:
    """Check if today has pending/running shorts slots. If not, generate them.
    
    Only considers 'pending' and 'running' slots as needing to exist.
    Completed, cancelled, and failed slots are ignored - they don't prevent
    regeneration of new pending slots.
    
    BUT: if there are already completed slots for today, the system has been
    active and the recovery planner is managing deficits. Do NOT blindly
    regenerate — that would create a cancel-regenerate loop with the recovery
    planner. Let recovery handle any gaps.
    
    Returns True if slots exist (existing or newly generated).
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    today = datetime.now(DEFAULT_TIMEZONE).date().isoformat()
    existing = db.get_shorts_planned_slots(date_key=today)

    # Only count pending and running slots as "needs no regeneration"
    active_slots = [s for s in existing if s["status"] in ("pending", "running")]
    if len(active_slots) > 0:
        logger.debug("Today's shorts schedule OK: %d pending/running slots", len(active_slots))
        return True

    # Guard: if there are completed slots for today, the system has been
    # working. Don't regenerate — the recovery planner manages gaps.
    completed_slots = [s for s in existing if s["status"] == "completed"]
    if len(completed_slots) > 0:
        logger.info(
            "Today has %d completed shorts slots — no pending/running. "
            "Deferring to recovery planner (avoids cancel-regenerate loop).",
            len(completed_slots),
        )
        return True

    logger.info("No pending/running shorts slots for today — reconciling schedule")
    result = reconcile_shorts_schedule(
        db=db, start_day=today, horizon_days=1, reason="ensure_today",
    )
    return any(v and v[0].isdigit() and not v.startswith("0 ") for v in result.values())


def cleanup_excessive_shorts_slots(db=None) -> dict:
    """Cancel excessive pending shorts slots for today.
    
    Ensures per-channel native slots <= shorts_native_per_day and
    per-channel clip slots <= shorts_clips_per_long * completed_longs.
    Called at startup to prevent spam after a period of over-generation.
    
    Returns dict with {cancelled_native, cancelled_clip} counts.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    
    today = datetime.now(DEFAULT_TIMEZONE).date().isoformat()
    result = {"cancelled_native": 0, "cancelled_clip": 0}
    
    try:
        configs = db.get_shorts_planning_config()
        for cfg in configs:
            ch_id = cfg["channel_id"]
            if not cfg.get("shorts_enabled", True):
                continue
            
            # Base: override explícito del panel; si no existe, el valor de
            # planificación legado del canal. Encima se suma el bonus rotativo.
            native_max = int(cfg.get("shorts_native_per_day", 3) or 0)
            try:
                from api.services.gradual_resume import get_explicit_delivery_policy
                explicit = get_explicit_delivery_policy(ch_id, db)
                if explicit is not None:
                    native_max = int(explicit["native_shorts_per_day"])
            except Exception:
                pass
            # La rotación suma +1 sobre una base > 0 (nunca la resucita).
            try:
                from api.services.rotation_strategy import bonus_for
                if native_max > 0:
                    native_max += int(bonus_for(ch_id, db, today).get("shorts", 0))
            except Exception:
                pass
            clips_per_long = cfg.get("shorts_clips_per_long", 3)
            
            # Count completed longs for clip target. Usar la conexión del db
            # recibido (nunca DATABASE_PATH global): en tests/worktrees debe
            # operar sobre la misma DB que el planner, no sobre producción.
            with db._connect() as conn:
                long_count = conn.execute(
                    """SELECT COUNT(*) as cnt FROM videos
                       WHERE channel_id = ?
                         AND status IN ('uploaded', 'published', 'uploaded_private')
                         AND DATE(uploaded_at) >= DATE('now', 'localtime', '-1 day')""",
                    (ch_id,),
                ).fetchone()
                clip_max = clips_per_long * (long_count["cnt"] if long_count else 0)

                # Cancel excess native pending slots (keep only first N)
                native_pending = conn.execute(
                    """SELECT id FROM shorts_planned_slots
                       WHERE date_key = ? AND channel_id = ?
                         AND short_type = 'native' AND status = 'pending'
                       ORDER BY scheduled_at ASC""",
                    (today, ch_id),
                ).fetchall()
                native_ids = [r["id"] for r in native_pending]
                if len(native_ids) > native_max:
                    to_cancel = native_ids[native_max:]
                    conn.executemany(
                        "UPDATE shorts_planned_slots SET status = 'cancelled', "
                        "updated_at = datetime('now') WHERE id = ?",
                        [(i,) for i in to_cancel],
                    )
                    result["cancelled_native"] += len(to_cancel)
                    logger.warning(
                        "Cleaned up %d excess native slots for channel #%d (kept %d/%d)",
                        len(to_cancel), ch_id, native_max, len(native_ids),
                    )

                # Cancel excess clip pending slots
                clip_pending = conn.execute(
                    """SELECT id FROM shorts_planned_slots
                       WHERE date_key = ? AND channel_id = ?
                         AND short_type = 'clip' AND status = 'pending'
                       ORDER BY scheduled_at ASC""",
                    (today, ch_id),
                ).fetchall()
                clip_ids = [r["id"] for r in clip_pending]
                if len(clip_ids) > clip_max:
                    to_cancel = clip_ids[clip_max:]
                    conn.executemany(
                        "UPDATE shorts_planned_slots SET status = 'cancelled', "
                        "updated_at = datetime('now') WHERE id = ?",
                        [(i,) for i in to_cancel],
                    )
                    result["cancelled_clip"] += len(to_cancel)
                    logger.warning(
                        "Cleaned up %d excess clip slots for channel #%d (kept %d/%d)",
                        len(to_cancel), ch_id, clip_max, len(clip_ids),
                    )

                conn.commit()
        
        if result["cancelled_native"] > 0 or result["cancelled_clip"] > 0:
            logger.info(
                "Shorts cleanup: cancelled %d native + %d clip excess slots",
                result["cancelled_native"], result["cancelled_clip"],
            )
    except Exception as e:
        logger.error("Shorts cleanup failed: %s", e)
    
    return result


# ── Smart shorts slot dispatcher ───────────────────────────────

def _fill_native_short_queue(db=None, loop=None) -> dict | None:
    """Relleno masivo de la cola de shorts nativos (generar SIN subir, Fase 2).

    Cuando no hay ningún slot nativo DUE para subir, la fábrica de shorts
    genera un nativo más a la cola (``generate_only`` → shorts.status='generated')
    hasta alcanzar MAX_QUEUED_NATIVE_SHORTS_PER_CHANNEL por canal. La válvula
    de goteo (``_upload_queued_native_shorts``) sube la cola paulatinamente
    según el perfil de pacing (1/día por canal en strike), colocando cada
    short en su hora pico.

    Guards: un short a la vez (global), RAM, shorts no pausados. Elige el
    canal con MENOS cola (justicia aproximada). Genera UNO por tick para no
    saturar LLM/RAM — la frecuencia la dicta el tick del scheduler.

    Returns:
        dict con el slot/job despachado, o None si no hay nada que rellenar.
    """
    import random
    from datetime import datetime as _dt_fill, timedelta as _td_fill, timezone as _tz_fill

    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    if _shorts_paused(db):
        return None

    # ── Modo drenaje POR CANAL: solo se suprime la generación de los canales
    # que YA tienen cola >= piso; los canales secos (< piso) siguen generando.
    # Así un backlog concentrado en un canal no deja sin shorts a los demás.
    # La subida la gobierna la válvula (no pasa por aquí). Auto-resume aquí para
    # las llamadas directas a este helper fuera del dispatch.
    if _short_drain_auto_resume(db):
        logger.info("Fill cola nativos: drenaje completado — reanudando")
    _drain_suppressed = _drain_suppressed_channel_ids(db)

    # Gobernador de fábrica (Fase 4): disco bajo o créditos LLM → no generar.
    try:
        from api.services.factory_governor import factory_ok
        if not factory_ok(db):
            logger.debug("Fill cola nativos: gobernador de fábrica bloquea generación")
            return None
    except Exception:
        pass

    # Memoria: el render de un short es ffmpeg in-process (pico 2-4 GB).
    from config.settings import MIN_FREE_FOR_SHORTS_DISPATCH_MB
    if not _memory_ok(min_free_gb=MIN_FREE_FOR_SHORTS_DISPATCH_MB / 1024.0):
        return None

    # Un short a la vez (global)
    try:
        active_global = db.get_active_shorts_job()
    except Exception:
        active_global = None
    if active_global:
        return None

    try:
        from config.defaults import MAX_QUEUED_NATIVE_SHORTS_PER_CHANNEL
        target = int(MAX_QUEUED_NATIVE_SHORTS_PER_CHANNEL or 0)
    except Exception:
        target = 60
    if target <= 0:
        return None

    # Canal con MENOS cola por debajo del tope
    best = None
    try:
        channels = db.get_channels(active_only=True) or []
    except Exception:
        return None
    for ch in channels:
        cid = int(ch.get("id", 0) or 0)
        slug = ch.get("slug", "")
        if not cid:
            continue
        # Drenaje por canal: no rellenar canales ya por encima del piso.
        if cid in _drain_suppressed:
            continue
        try:
            sc_rows = db.get_shorts_planning_config(cid)
            sc = sc_rows[0] if sc_rows else {}
        except Exception:
            sc = {}
        if not sc.get("shorts_enabled", True):
            continue
        # Política explícita de entrega: un canal con cupo nativo 0 no debe
        # acumular más shorts en cola (p. ej. canal3 en strike, 0/día). El 0 es
        # una pausa intencional: la rotación no la resucita.
        try:
            from api.services.gradual_resume import get_explicit_delivery_policy
            _pol = get_explicit_delivery_policy(cid, db)
            if _pol is not None and (
                not _pol["shorts_enabled"]
                or _pol["native_shorts_per_day"] <= 0
            ):
                continue
        except Exception:
            pass
        # Canales spam-bloqueados ya rellenan su cola por su propia ruta
        # (generate_only durante el bloqueo) — no duplicar aquí.
        if _channel_shorts_spam_blocked(cid, db):
            continue
        try:
            queued = db.count_queued_native_shorts(cid)
        except Exception:
            queued = 0
        if queued >= target:
            continue
        if best is None or queued < best["queued"]:
            best = {"channel_id": cid, "slug": slug, "queued": queued}
    if best is None:
        return None

    cid = best["channel_id"]
    slug = best["slug"]

    # Slot nativo FUTURO (mañana en la mejor franja rankeada del canal) — la
    # generación ocurre ahora, la publicación la gobierna la válvula cuando toque.
    tomorrow = date.today() + timedelta(days=1)
    try:
        tz = _resolve_channel_tz(db, cid, slug)
        franjas = _load_shorts_franjas(db, cid)
        start_day = tomorrow
        allocated = allocate_publish_times(
            franjas,
            [(start_day, 1)],
            tz=tz,
            earliest=datetime.combine(
                start_day, datetime.min.time(), tzinfo=tz,
            ),
            min_gap_minutes=0,
            daily_cap=1,
        )
        if not allocated:
            raise RuntimeError("sin franjas disponibles")
        target_dt = allocated[0]
        overflow_days = (target_dt.date() - start_day).days
        total_min = (
            overflow_days * 24 * 60
            + target_dt.hour * 60
            + target_dt.minute
        )
        slot_dict = _minutes_to_utc_slot(
            tomorrow.isoformat(), total_min, cid, slug,
            short_type="native", tz=tz,
        )
        target_upload_at = slot_dict.get("target_upload_at")
        scheduled_at = slot_dict.get("scheduled_at") or _dt_fill.now(_tz_fill.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception as exc:
        logger.debug("Fill: slot time computation failed (%s) — usando ahora+26h", exc)
        target_upload_at = (_dt_fill.now(_tz_fill.utc) + _td_fill(hours=26)).strftime("%Y-%m-%d %H:%M:%S")
        scheduled_at = _dt_fill.now(_tz_fill.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Crear slot + job y despachar en generate_only (cola, sin subir)
    try:
        slot_id = db.create_shorts_slot(
            cid, tomorrow.isoformat(), scheduled_at,
            target_upload_at=target_upload_at, short_type="native",
        )
        job_id = db.create_job(cid, "generate_native_short")
        db.update_job(job_id, status="running")
        db.update_shorts_slot_status(slot_id, "running", job_id=job_id)

        if _shorts_subprocess_enabled():
            # Subprocess worker owns generation + finalization (sep 2026).
            _spawn_short_worker(
                short_type="native", channel_id=cid, channel_slug=slug,
                job_id=job_id, slot_id=slot_id,
                target_upload_at=target_upload_at, generate_only=True,
            )
        else:
            _fill_coro = _dispatch_short_async(
                slot_id=slot_id,
                job_id=job_id,
                channel_id=cid,
                channel_slug=slug,
                short_type="native",
                target_upload_at=target_upload_at,
                generate_only=True,
            )
            if loop is not None:
                import asyncio as _asyncio_fill
                _asyncio_fill.run_coroutine_threadsafe(_fill_coro, loop)
            else:
                import asyncio as _asyncio_fill2
                _asyncio_fill2.create_task(_fill_coro)
    except Exception as exc:
        logger.warning("[%s] Fill native queue failed: %s", slug, exc)
        return None

    logger.info(
        "[%s] Fill cola nativos: slot #%d en cola (pub %s, cola=%d/%d)",
        slug, slot_id, str(target_upload_at)[:16], best["queued"] + 1, target,
    )
    return {"slot_id": slot_id, "job_id": job_id, "channel_slug": slug,
            "short_type": "native", "fill": True}


def _resolve_shorts_coverage_dry(db, channel_id: int, slug: str, reason: str) -> None:
    """Resuelve el aviso `shorts_coverage_dry` del canal cuando ya hay cobertura.

    Antes la alerta se creaba pero nunca se cerraba: quedaba abierta días aunque
    el canal volviera a tener shorts (nov 2026).
    """
    try:
        n = db.resolve_alerts(alert_type="shorts_coverage_dry", channel_id=channel_id)
        if n:
            logger.info("[%s] shorts_coverage_dry resuelta (%s)", slug, reason)
    except Exception as exc:
        logger.debug("[%s] shorts coverage resolve skip: %s", slug, exc)


def check_shorts_daily_coverage(db=None) -> dict:
    """Audita la cobertura diaria de shorts por canal (ago 2026).

    Invariante espejo de publish_coverage pero para shorts: cada canal libre
    debe publicar ``shorts_per_channel_day`` shorts/día. Aquí solo se AUDITA y
    se alerta (1/día por canal) cuando un canal libre tiene 0 shorts publicados
    hoy y NO tiene nada en cola (ni ready/generated ni slot pendiente) — señal
    de que la cobertura de GENERACIÓN de shorts falló (no hay contenido que
    subir). No cambia la semántica del dispatch (los topes y la válvula de
    subida ya garantizan 1/día cuando hay contenido).

    Returns:
        dict {alerted: [slugs], checked: int}.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    today = date.today().isoformat()
    result: dict = {"checked": 0, "alerted": []}

    # Throttle global 1/día (no spam de escaneo).
    try:
        if db.get_system_state("shorts_coverage_last_check") == today:
            return result
        db.set_system_state("shorts_coverage_last_check", today)
    except Exception:
        pass

    try:
        channels = db.get_channels(active_only=True) or []
    except Exception:
        return result

    for ch in channels:
        ch_id = int(ch["id"])
        slug = ch.get("slug", f"canal{ch_id}")
        if slug == "test":
            continue
        try:
            if db.is_channel_spam_blocked(ch_id):
                continue
        except Exception:
            pass

        result["checked"] += 1
        try:
            with db._connect() as conn:
                published_today = conn.execute(
                    """SELECT COUNT(*) AS n FROM shorts
                       WHERE channel_id = ? AND status = 'published'
                         AND date(published_at) = date('now', 'localtime')""",
                    (ch_id,),
                ).fetchone()
                queued = conn.execute(
                    """SELECT COUNT(*) AS n FROM shorts
                       WHERE channel_id = ? AND status IN ('ready','generated')""",
                    (ch_id,),
                ).fetchone()
                slots_today = conn.execute(
                    """SELECT COUNT(*) AS n FROM shorts_planned_slots
                       WHERE channel_id = ? AND date_key = ?
                         AND status IN ('pending','running')""",
                    (ch_id, today),
                ).fetchone()
            pub = int(published_today["n"] or 0) if published_today else 0
            q = int(queued["n"] or 0) if queued else 0
            st = int(slots_today["n"] or 0) if slots_today else 0
        except Exception:
            continue

        if pub > 0:
            # Cobertura cumplida: cualquier aviso de "canal seco" previo ya no aplica.
            _resolve_shorts_coverage_dry(db, ch_id, slug, "publicado hoy")
            continue  # cobertura cumplida

        if q > 0 or st > 0:
            # Hay contenido/plan: la válvula lo subirá dentro de los topes (1/día).
            logger.debug(
                "[%s] Shorts coverage: 0 hoy, pero %d en cola + %d slots — ok (topes)",
                slug, q, st,
            )
            _resolve_shorts_coverage_dry(db, ch_id, slug, "contenido en cola/planificado")
            continue

        # Canal libre sin short publicado hoy y SIN nada en cola → cobertura seca.
        try:
            from api.services.lifecycle_monitor import create_alert
            create_alert(
                db,
                entity_type="channel", entity_id=ch_id, channel_id=ch_id,
                alert_type="shorts_coverage_dry",
                severity="warning",
                title=f"[{slug}] Cobertura de shorts: canal seco hoy",
                message=(
                    f"[{slug}] 0 shorts publicados hoy y sin shorts en cola ni "
                    f"slots planificados. Revisar la generación de shorts "
                    f"(shorts_planning / recovery) — no hay contenido que subir."
                ),
                metadata={"slug": slug, "queued": q, "slots_today": st},
            )
        except Exception as exc:
            logger.debug("[%s] shorts coverage alert skip: %s", slug, exc)
        result["alerted"].append(slug)

    if result["alerted"]:
        logger.warning(
            "Shorts coverage: %d canal(es) secos hoy: %s",
            len(result["alerted"]), ", ".join(result["alerted"]),
        )
    return result


def _intentional_franja_duplicate(slot_id: int, db) -> bool:
    """True si el slot comparte franja con otro slot nativo del mismo canal/día.

    Los duplicados intencionales (N > F) deben poder ejecutarse y subir
    seguidos; los guards de conflicto/cooldown no aplican entre ellos.
    """
    if not slot_id:
        return False
    try:
        with db._connect() as conn:
            row = conn.execute(
                """SELECT channel_id, date_key, slot_rank, franja_dup_index
                   FROM shorts_planned_slots WHERE id = ?""",
                (int(slot_id),),
            ).fetchone()
            if not row:
                return False
            if int(row["franja_dup_index"] or 0) > 0:
                return True
            if int(row["slot_rank"] or 0) <= 0:
                return False  # slot legado sin franja: no eximir guards
            sibling = conn.execute(
                """SELECT 1 FROM shorts_planned_slots
                   WHERE channel_id = ? AND date_key = ? AND slot_rank = ?
                     AND short_type = 'native' AND id != ?
                     AND status IN ('pending', 'running', 'completed')
                   LIMIT 1""",
                (row["channel_id"], row["date_key"], row["slot_rank"], int(slot_id)),
            ).fetchone()
            return sibling is not None
    except Exception:
        return False


_CAP_GATE_REASONS = frozenset({
    "tope duro diario del canal",
    "tope global diario de shorts",
    "objetivo diario de nativos alcanzado",
    "canal con 0 shorts/día",
})


def _is_cap_gate_reason(reason: str) -> bool:
    return str(reason or "").strip() in _CAP_GATE_REASONS


def _defer_cap_blocked_slot(db, slot_id: int, reason: str) -> None:
    """Move a slot +1 day when the daily cap/spacing makes it unrenderable today.

    The planned path is atomic (render only if it can be uploaded), so a
    cap-blocked slot must be deferred, not retried every tick.  Before this,
    force-dispatch bypassed the gate, failed, and emitted
    ``shorts_dispatch_exhausted`` in a loop (slots #40365/#40366).
    """
    import sqlite3
    from config.settings import DATABASE_PATH
    try:
        with sqlite3.connect(str(DATABASE_PATH), timeout=30) as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute(
                """UPDATE shorts_planned_slots
                   SET status='pending',
                       date_key=date(date_key, '+1 day'),
                       scheduled_at=datetime(scheduled_at, '+1 day'),
                       target_upload_at=CASE WHEN target_upload_at IS NOT NULL
                           THEN datetime(target_upload_at, '+1 day') ELSE NULL END,
                       target_publish_at=CASE WHEN target_publish_at IS NOT NULL
                           THEN datetime(target_publish_at, '+1 day') ELSE NULL END,
                       job_id=NULL,
                       error_message=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'""",
                (f"deferred +1 day: {reason}"[:250], int(slot_id)),
            )
            conn.commit()
        logger.info(
            "Shorts slot #%d diferido +1 día por tope (%s)", slot_id, reason,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("No se pudo diferir el slot #%d: %s", slot_id, exc)


def _resolve_shorts_dispatch_exhausted(db=None) -> int:
    """Close the exhaustion alert once a short is dispatched successfully."""
    import sqlite3
    from config.settings import DATABASE_PATH
    try:
        with sqlite3.connect(str(DATABASE_PATH), timeout=10) as conn:
            cur = conn.execute(
                """UPDATE pipeline_alerts SET resolved=1, resolved_at=datetime('now'),
                       acknowledged=1
                   WHERE alert_type='shorts_dispatch_exhausted' AND resolved=0"""
            )
            conn.commit()
            return cur.rowcount
    except Exception:
        return 0


def _resolve_standalone_short_failed(channel_id: int) -> int:
    import sqlite3
    from config.settings import DATABASE_PATH
    try:
        with sqlite3.connect(str(DATABASE_PATH), timeout=10) as conn:
            cur = conn.execute(
                """UPDATE pipeline_alerts SET resolved=1, resolved_at=datetime('now'),
                       acknowledged=1
                   WHERE alert_type='standalone_short_failed'
                     AND channel_id=? AND resolved=0""",
                (int(channel_id),),
            )
            conn.commit()
            return cur.rowcount
    except Exception:
        return 0


def _planned_native_gate(channel_id: int, slug: str, db, *,
                         for_upload: bool = False,
                         allow_same_franja: bool = False) -> tuple[bool, str]:
    """Safety envelope shared by the planned render+upload path.

    Called twice: before starting the render and again immediately before the
    YouTube upload (the render can take tens of minutes, so another upload may
    have consumed the cap/spacing window meanwhile).
    """
    if _channel_shorts_spam_blocked(channel_id, db):
        return False, "canal spam-bloqueado"
    if _youtube_quota_blocked(db=db, channel_slug=slug):
        return False, "cuota de YouTube agotada"
    if _channel_hard_daily_short_cap_reached(channel_id, db):
        return False, "tope duro diario del canal"
    if _global_shorts_daily_cap_reached(db):
        return False, "tope global diario de shorts"
    try:
        from api.services.channel_policy import resolve_channel_policy_values
        policy = resolve_channel_policy_values(channel_id, db)
        target = int(policy.get("native_shorts_per_day", 0) or 0)
        if target <= 0:
            return False, "canal con 0 shorts/día"
        if db.count_native_shorts_published_today(channel_id) >= target:
            return False, "objetivo diario de nativos alcanzado"
    except Exception as exc:
        logger.debug("[%s] planned gate policy skipped: %s", slug, exc)
    if not allow_same_franja:
        try:
            ok, wait = _channel_short_spacing_ok(channel_id, "native", db)
            if not ok and (for_upload or wait > 600):
                return False, f"espaciado mismo-canal ({wait}s)"
        except Exception:
            pass
    return True, ""


def dispatch_next_due_shorts_slot(db=None, loop=None) -> dict | None:
    """Check for due shorts planned slots and dispatch ONE.

    Called every 5 min by the API checker loop.
    Shorts can coexist with long-form generation (AGENTS.md excludes
    shorts from sequential-only limit). Guarded by: one-short-at-a-time,
    per-channel cooldown, and minimum RAM threshold.

    - For native slots: dispatch immediately
    - For clip slots: check if source long video exists (today, completed)
      If not, cancel the slot and retry with the next candidate (up to
      _MAX_CLIP_RETRIES times to avoid wasting scheduler ticks).

    Args:
        db: ExtendedDatabase instance (created if None).
        loop: asyncio event loop for scheduling the async worker. Required
              when called from a thread pool (e.g. via asyncio.to_thread).
              If None, falls back to asyncio.create_task (must be called
              from an active event loop thread).

    Returns:
        dict with dispatched slot info, or None if nothing to do.
    """
    import sqlite3
    from config.settings import DATABASE_PATH

    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    # Kill-switch global de shorts (manual): shorts_paused / scheduler_paused
    if _shorts_paused(db):
        logger.info("Shorts dispatch: shorts pausados por kill-switch (shorts_paused)")
        return None

    # ── Backlog con franja vencida: replanificar ANTES de subir. Sin esto, un
    # short `generated` con target de madrugada se drenaba en el primer tick.
    try:
        _maybe_retime_stale_queued_shorts(db)
    except Exception as exc:
        logger.warning("Shorts dispatch: stale queued retime failed: %s", exc)

    # ── Válvula de goteo PRIMERO: drena la cola de shorts en todos los ticks.
    # Único punto de subida de la cola. Respeta internamente TODOS los topes
    # (cuota por proyecto, tope duro por canal, tope global, cooldown, caps de
    # planning) y el lock de subida por canal. Se lanza en un thread daemon:
    # la subida puede esperar `global_upload_spacing` (sleep de hasta 3600 s) y
    # bloquearía el heartbeat del schedule_checker.
    try:
        from config.settings import SHORTS_QUEUE_VALVE_ENABLED, SHORTS_QUEUE_VALVE_MAX_PER_PASS
        if SHORTS_QUEUE_VALVE_ENABLED:
            _spawn_background_short_upload(db, max_per_pass=SHORTS_QUEUE_VALVE_MAX_PER_PASS)
    except Exception as exc:
        logger.warning("Shorts dispatch: queued upload pasada falló: %s", exc)

    # ── Cola heredada: drenada por la VÁLVULA FIFO de fondo ───────────
    # Los shorts nuevos son trabajos atómicos (render → upload en el mismo
    # worker) y NUNCA entran en la cola. Los shorts `status='generated'` que
    # ya existían se drenan con `_spawn_background_short_upload` (arriba), que
    # aplica TODOS los gates (cuota, tope duro por canal, tope global, cooldown
    # y caps de planning) y el lock de subida por canal. La subida manual sigue
    # disponible desde el panel (POST /api/planning/shorts-queue/upload/{id}).

    # ── Modo drenaje POR CANAL: la válvula YA subió arriba (nunca se frena).
    # Ya NO se corta TODA la generación: solo se suprimen los slots de canales
    # con cola >= piso (vía _drain_suppressed_ids, aplicado en las consultas de
    # slots y en el relleno). Los canales secos (< piso) siguen generando, de
    # modo que un backlog concentrado no deja secos a los demás. El auto-resume
    # sigue apagando el flag cuando TODOS los canales bajan del piso.
    if _short_drain_auto_resume(db):
        logger.info("Shorts dispatch: drenaje completado — fábrica reanudada")
    _drain_suppressed_ids = _drain_suppressed_channel_ids(db)
    if _drain_suppressed_ids:
        global _LAST_DRAIN_LOG_AT
        _now_dl = time.time()
        if _now_dl - _LAST_DRAIN_LOG_AT > 600:
            _LAST_DRAIN_LOG_AT = _now_dl
            _backlog = short_drain_backlog(db)
            logger.info(
                "Shorts dispatch: MODO DRENAJE — generación suprimida en %s "
                "(cola >= %d/canal); el resto sigue generando (cola actual: %s)",
                {cid: _backlog.get(cid, 0) for cid in sorted(_drain_suppressed_ids)},
                SHORT_DRAIN_FLOOR_PER_CHANNEL,
                {cid: n for cid, n in sorted(_backlog.items())},
            )

    # Cuota agotada: no hay dispatch inmediato; la fábrica sigue generando a cola.
    if _youtube_quota_blocked(db):
        logger.info("Shorts dispatch: YouTube quota exhausted — uploads paused")
        try:
            _fill = _fill_native_short_queue(db=db, loop=loop)
            if _fill:
                return _fill
        except Exception as exc:
            logger.warning("Shorts dispatch: fill durante pausa de cuota falló: %s", exc)
        return None

    # Tope global duro de shorts/día (anti-spam YouTube).
    # Solo bloquea el dispatch INMEDIATO (generación+subida atómica): la
    # válvula ya respetó el tope global en el paso anterior.
    if _global_shorts_daily_cap_reached(db):
        logger.info("Shorts dispatch: tope global diario alcanzado (%d shorts) — pausa", _global_shorts_daily_cap())
        # El tope aplica a SUBIDAS; la generación a cola puede seguir.
        try:
            _fill = _fill_native_short_queue(db=db, loop=loop)
            if _fill:
                return _fill
        except Exception as exc:
            logger.warning("Shorts dispatch: fill tras tope global falló: %s", exc)
        return None

    # 1. Sync running slots: mark completed/failed based on short status
    _sync_running_shorts_slots(db)

    # 2. Cancel stale pending slots (>24h past scheduled_at)
    _cancel_stale_shorts_slots(db)

    # 2b. Daily reset of dedup sets
    global _VIDEOS_WITHOUT_SCRIPT, _VIDEOS_WITHOUT_SCRIPT_DATE
    today = date.today().isoformat()
    if _VIDEOS_WITHOUT_SCRIPT_DATE != today:
        _VIDEOS_WITHOUT_SCRIPT.clear()
        _VIDEOS_WITHOUT_SCRIPT_DATE = today

    # 2c. Cooldown: if all slots were recently exhausted, skip this tick to reduce
    #     log spam and wasted DB queries (9 slots × 3 retries × 2 loops = 54 queries)
    global _LAST_ALL_EXHAUSTED_AT
    if _LAST_ALL_EXHAUSTED_AT > 0:
        elapsed = time.time() - _LAST_ALL_EXHAUSTED_AT
        if elapsed < _ALL_EXHAUSTED_COOLDOWN_SEC:
            logger.debug("Shorts dispatch cooldown: all slots exhausted %.0fs ago, skipping tick",
                         elapsed)
            return None
        _LAST_ALL_EXHAUSTED_AT = 0.0  # reset, cooldown expired

    # 3. Allowed concurrency: shorts coexist with long-form generation and uploads.
    #    Per AGENTS.md, shorts are excluded from the sequential-only limit.
    #    Guards #4 (per-channel short job check), #5 (min 1GB RAM), and #6 (per-channel
    #    cooldown) provide sufficient resource protection for low-footprint shorts.
    #
    #    NOTE: Guard #4 moved INSIDE the retry loop (per-channel check) instead of
    #    globally, so different channels can generate shorts in parallel.

    # 4. Memory gate (shorts render = ffmpeg in-process, peak 2-4 GB).
    #    Threshold raised from 1 GB (2026-08-19): 1 GB allowed dispatching
    #    shorts with the system already under pressure, and the kernel
    #    OOM-killed the API (killing in-process shorts with it).
    from config.settings import MIN_FREE_FOR_SHORTS_DISPATCH_MB
    if not _memory_ok(min_free_gb=MIN_FREE_FOR_SHORTS_DISPATCH_MB / 1024.0):
        logger.warning("Low memory — delaying shorts slot dispatch")
        return None

    try:
        if should_defer_shorts_for_longform_load(
            db.count_active_longform_jobs(),
            _autotube_render_process_count(),
            os.cpu_count(),
            longform_media_jobs=db.count_media_phase_longform_jobs(),
        ):
            logger.info("Shorts dispatch deferred: long-form worker plus high autotube render load")
            return None
    except (AttributeError, OSError, TypeError):
        pass

    # 5. Global concurrency guard: only ONE short at a time globally.
    #    Shorts rendering runs in thread pool threads (via asyncio.to_thread),
    #    each consuming significant CPU/RAM (ffmpeg, Kokoro TTS, LLM).
    #    Multiple concurrent shorts exhaust the thread pool and cause system
    #    contention. Limit to 1 globally, regardless of channel.
    active_global = db.get_active_shorts_job()
    if active_global:
        logger.debug(
            "Shorts dispatch deferred: short job #%d already running (channel=%s)",
            active_global.get("id"), active_global.get("channel_slug", "?"),
        )
        return None

    # ── Core dispatch loop (retries on clip cancellations + cooldown skips) ──
    # v25: Changed from fixed for-loop (3 retries) to while-loop where predictable
    # skips (no source channel / no resolved source video) do NOT consume retries.
    # This prevents a handful of unwinnable clip slots at the front of the queue
    # from consuming all retry iterations and blocking the entire dispatch pipeline.
    _MAX_CLIP_RETRIES = 3  # max effective retries (only counts hard failures)
    _skipped_slot_ids: set[int] = set()  # slots skipped due to cooldown/conflict
    _failed_force_ids: set[int] = set()  # force-dispatch: clip slots without source
    _cap_deferred_ids: set[int] = set()  # force-dispatch: deferred by daily cap
    _retry_count = 0  # effective retry counter (only incremented on actual dispatch)

    # ── Pre-filter: cache which channels have completed long videos today ──
    # Clip shorts need a source long video. Pre-computing this avoids wasting
    # retry iterations on clip slots that will never succeed.
    _channels_with_source: set[int] = set()
    _channels_without_source: set[int] = set()
    try:
        today_long = db.get_completed_videos_today_all_channels()
        if today_long:
            for row in today_long:
                _channels_with_source.add(row.get("channel_id", 0))
        # Get all channel IDs that have ANY pending clip slot today
        # to mark channels that are known to lack a source video.
        pending_clip_channels = db.get_channels_with_pending_clip_slots_today()
        for ch_id in pending_clip_channels or []:
            if ch_id not in _channels_with_source:
                _channels_without_source.add(int(ch_id))
    except Exception:
        pass  # non-critical optimization

    while _retry_count < _MAX_CLIP_RETRIES:
        # 6. Get next pending short slot that is due (skip cooldown-blocked slots)
        exclude_list = list(_skipped_slot_ids) if _skipped_slot_ids else None
        next_slot = db.get_next_pending_shorts_slot(
            exclude_slot_ids=exclude_list,
            exclude_channel_ids=list(_drain_suppressed_ids) or None,
        )
        if not next_slot:
            if _skipped_slot_ids:
                logger.warning(
                    "No dispatchable shorts: %d slot(s) skipped (cooldown/conflict) "
                    "— all exhausted. Forcing dispatch of most urgent slot.",
                    len(_skipped_slot_ids),
                )
                # ── Fallback: all eligible slots are blocked by guards. ──────────
                # Try dispatching a slot from a DIFFERENT channel first — the
                # guards (cooldown, same-type gap, per-channel concurrency) are
                # per-channel, so another channel's slot should be unblocked.
                # Only if ALL channels' slots fail the guard checks do we
                # resort to bypassing them.
                #
                # Iterate: skip clip slots without source and retry up to
                # _MAX_CLIP_RETRIES times to find a viable slot.
                # v25: while-loop — predictable source-less skips don't consume retries.
                import time as _time
                _force_retry = 0
                _force_bypass_guards = False  # escalate to bypass only as last resort
                while _force_retry < _MAX_CLIP_RETRIES:
                    if _force_retry > 0:
                        _time.sleep(2)  # back off between retries to reduce log spam
                    force_slot = db.get_next_pending_shorts_slot(
                        exclude_slot_ids=list(_failed_force_ids) if _failed_force_ids else None,
                        exclude_channel_ids=list(_drain_suppressed_ids) or None,
                    )
                    if not force_slot:
                        # ── Escalation: all slots tried, escalate to bypass mode ──
                        if not _force_bypass_guards and _failed_force_ids:
                            logger.warning(
                                "Force dispatch: %d slot(s) from all channels exhausted "
                                "guard checks — escalating to bypass mode",
                                len(_failed_force_ids),
                            )
                            _force_bypass_guards = True
                            _failed_force_ids.clear()
                            _force_retry = 0
                            continue  # restart loop with guard bypass
                        logger.warning(
                            "Force dispatch: no viable slots after %d attempts "
                            "(bypass=%s, failed_ids=%d)",
                            _force_retry, _force_bypass_guards, len(_failed_force_ids),
                        )
                        # Anti-ruido (fix sep 2026): solo alertar cuando hubo
                        # intentos REALES que fallaron los guards. Si no hay
                        # slots pendientes (bloqueo normal de pacing/cooldown/
                        # cuota, p. ej. perfil strike a 1 short/día), NO es un
                        # agotamiento: el dispatcher lo reintentará en el
                        # siguiente tick. Antes se emitía
                        # shorts_dispatch_exhausted con "0 intentos, ninguno".
                        if _failed_force_ids:
                            _alert_shorts_dispatch_exhausted(
                                f"Force dispatch sin slots viables tras {_force_retry} intentos "
                                f"(bypass={_force_bypass_guards}). Slots intentados: "
                                f"{list(sorted(_failed_force_ids))[:20]}."
                            )
                        return None

                    slot_id = force_slot["id"]
                    channel_id = force_slot["channel_id"]
                    slug = force_slot.get("channel_slug", "")
                    short_type_f = force_slot.get("short_type", "native")
                    scheduled_f = force_slot.get("scheduled_at", "?")
                    slot_rank_f = force_slot.get("slot_rank", 0)
                    source_video_id_f = None

                    # Safety guard: skip inactive channels in force dispatch too.
                    if not force_slot.get("channel_active", 1):
                        logger.warning(
                            "Force dispatch: slot #%d (%s) — channel inactive, skipping",
                            slot_id, slug,
                        )
                        _failed_force_ids.add(slot_id)
                        continue

                    # ── HARD spam filter ──
                    # Ningún short se renderiza si no puede subirse: el slot
                    # queda pendiente/replanificado en vez de acumular cola.
                    _spam_gen_only_f = False
                    if short_type_f == "native":
                        if _channel_shorts_spam_blocked(channel_id, db):
                            logger.info(
                                "Force dispatch: slot #%d (%s) — canal spam-bloqueado, "
                                "slot queda pendiente",
                                slot_id, slug,
                            )
                            _failed_force_ids.add(slot_id)
                            continue
                    elif _channel_shorts_spam_blocked(channel_id):
                        logger.warning(
                            "Force dispatch: slot #%d (%s) — channel spam-blocked, CANCELLING",
                            slot_id, slug,
                        )
                        _failed_force_ids.add(slot_id)
                        db.update_shorts_slot_status(
                            slot_id, "cancelled",
                            error_message="channel spam-blocked (YouTube removal)",
                        )
                        continue

                    _allow_dup_f = (
                        short_type_f == "native"
                        and _intentional_franja_duplicate(slot_id, db)
                    )

                    # ── v10.5: Apply same-channel guards even in force dispatch ──
                    # Only bypass these guards as absolute last resort (after
                    # exhausting all channels). This prevents the force dispatch
                    # from becoming an avalanche that publishes shorts back-to-back.
                    if not _force_bypass_guards:
                        # Per-channel short job guard
                        active_ch = db.get_active_shorts_job_for_channel(channel_id)
                        if active_ch:
                            logger.info(
                                "Force dispatch: slot #%d (%s) — channel has active "
                                "job #%d, trying next channel",
                                slot_id, slug, active_ch["id"],
                            )
                            _failed_force_ids.add(slot_id)
                            continue

                        # Per-channel cooldown
                        if not _allow_dup_f and not _channel_shorts_cooldown_ok(channel_id, db):
                            logger.info(
                                "Force dispatch: slot #%d (%s) — cooldown active "
                                "(< %d min), trying next channel",
                                slot_id, slug, _shorts_cooldown_minutes(),
                            )
                            _failed_force_ids.add(slot_id)
                            continue

                        # Same-type/cross-type collision guard
                        target_up = force_slot.get("target_upload_at")
                        if not _allow_dup_f and _same_type_shorts_slot_conflict(
                                channel_id, short_type_f,
                                target_up, db,
                                exclude_slot_id=slot_id,
                                cross_type=True):
                            logger.info(
                                "Force dispatch: slot #%d (%s) — publish conflict, "
                                "trying next channel",
                                slot_id, slug,
                            )
                            _failed_force_ids.add(slot_id)
                            continue

                    if short_type_f == "clip":
                        # Fase 0.2/1.6: clips sin source se CANCELAN (no se saltan en bucle).
                        # Antes quedaban 'pending' para siempre → livelock + spam de logs.
                        if channel_id in _channels_without_source:
                            logger.info(
                                "Force dispatch: clip slot #%d (%s) — channel has "
                                "no completed long videos today, CANCELLING",
                                slot_id, slug,
                            )
                            _failed_force_ids.add(slot_id)
                            db.update_shorts_slot_status(
                                slot_id, "cancelled",
                                error_message="no source: no completed long video today",
                            )
                            continue  # don't consume retry
                        source_video_id_f = _resolve_clip_source(channel_id,
                            force_slot.get("long_slot_position"))
                        if source_video_id_f is None:
                            logger.info(
                                "Force dispatch: clip slot #%d (%s) has no source — CANCELLING",
                                slot_id, slug,
                            )
                            _failed_force_ids.add(slot_id)
                            db.update_shorts_slot_status(
                                slot_id, "cancelled",
                                error_message="no source: clip source video unavailable",
                            )
                            continue  # don't consume retry

                    _force_retry += 1  # only consume retry when we actually dispatch

                    log_msg = (
                        "FORCE DISPATCH: slot #%d %s type=%s (scheduled %s) — "
                        "all other slots blocked by guards"
                    )
                    if _force_bypass_guards:
                        logger.warning(
                            log_msg + " [BYPASSING GUARDS: all channels exhausted]",
                            slot_id, slug, short_type_f, scheduled_f,
                        )
                    else:
                        logger.warning(
                            log_msg + " [different channel — guards passed]",
                            slot_id, slug, short_type_f, scheduled_f,
                        )

                    # ── Gate del trabajo atómico (antes de renderizar) ──
                    _gate_ok_f, _gate_reason_f = (True, "")
                    if short_type_f == "native":
                        _gate_ok_f, _gate_reason_f = _planned_native_gate(
                            channel_id, slug, db,
                            allow_same_franja=_allow_dup_f,
                        )
                    if not _gate_ok_f:
                        if _is_cap_gate_reason(_gate_reason_f):
                            # No es un agotamiento real: el canal ya cubrió su
                            # tope. Se aplaza al día siguiente sin alertar.
                            _defer_cap_blocked_slot(db, slot_id, _gate_reason_f)
                            _cap_deferred_ids.add(slot_id)
                        else:
                            logger.info(
                                "Force dispatch: slot #%d (%s) blocked by gate: %s",
                                slot_id, slug, _gate_reason_f,
                            )
                            _failed_force_ids.add(slot_id)
                        continue

                    db.update_shorts_slot_status(slot_id, "running",
                                                  source_video_id=source_video_id_f)
                    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
                    job_action_f = "generate_native_short" if short_type_f == "native" else "generate_clip_short"
                    job_id_f = db.create_job(channel_id, job_action_f)
                    db.update_job(job_id_f, status="running")
                    db.update_shorts_slot_status(slot_id, "running", job_id=job_id_f,
                                                  source_video_id=source_video_id_f)
                    conn.close()

                    # ── Schedule async worker safely ──
                    # asyncio.create_task fails with RuntimeError when called
                    # from a thread-pool thread (no running event loop). Use
                    # run_coroutine_threadsafe when a loop is provided by the
                    # caller (main.py passes it via asyncio.get_running_loop).
                    if _shorts_subprocess_enabled():
                        _spawn_short_worker(
                            short_type=short_type_f, channel_id=channel_id,
                            channel_slug=slug, job_id=job_id_f, slot_id=slot_id,
                            source_video_id=source_video_id_f,
                            slot_rank=slot_rank_f,
                            target_upload_at=force_slot.get("target_upload_at"),
                            generate_only=_spam_gen_only_f,
                        )
                    else:
                        _short_async_coro = _dispatch_short_async(
                            slot_id=slot_id, job_id=job_id_f,
                            channel_id=channel_id, channel_slug=slug,
                            short_type=short_type_f,
                            source_video_id=source_video_id_f,
                            slot_rank=slot_rank_f,
                            target_upload_at=force_slot.get("target_upload_at"),
                            generate_only=_spam_gen_only_f,
                        )
                        if loop is not None:
                            import asyncio as _asyncio_f
                            _asyncio_f.run_coroutine_threadsafe(_short_async_coro, loop)
                        else:
                            import asyncio as _asyncio_f
                            _asyncio_f.create_task(_short_async_coro)
                    _resolve_shorts_dispatch_exhausted(db)
                    return {
                        "slot_id": slot_id, "job_id": job_id_f,
                        "channel_slug": slug, "short_type": short_type_f,
                    }

                logger.warning("Force dispatch: exhausted %d attempts", _MAX_CLIP_RETRIES)
                _LAST_ALL_EXHAUSTED_AT = time.time()
                # Si todos los bloqueos fueron por tope diario, no es un
                # agotamiento: los slots se aplazaron y no hay que alertar.
                if _failed_force_ids or not _cap_deferred_ids:
                    _alert_shorts_dispatch_exhausted(
                        f"Force dispatch agotó sus {_MAX_CLIP_RETRIES} intentos (todos los "
                        f"slots bloqueados por guards o sin fuente). Slots intentados: "
                        f"{list(sorted(_failed_force_ids))[:20] or 'ninguno'}."
                    )
                return None
            else:
                # Check if there are any pending slots at all (even outside window)
                try:
                    total_pending = db.count_shorts_by_status("pending")
                    if total_pending > 0:
                        next_due = db.get_earliest_pending_short()
                        if next_due:
                            logger.info(
                                "No shorts due yet — next slot: #%d at %s (%d total pending)",
                                next_due["id"], next_due.get("scheduled_at", "?")[:16],
                                total_pending,
                            )
                        else:
                            logger.info("No shorts due — %d pending but none in lookahead", total_pending)
                    else:
                        logger.info("No pending shorts slots at all")
                except Exception:
                    logger.info("No pending shorts slots due")
            return None

        slot_id = next_slot["id"]
        channel_id = next_slot["channel_id"]
        slug = next_slot.get("channel_slug", "")
        short_type = next_slot.get("short_type", "native")
        scheduled = next_slot.get("scheduled_at", "?")
        slot_rank = next_slot.get("slot_rank", 0)
        channel_active = next_slot.get("channel_active", 1)   # channels.active column from JOIN

        # Safety guard: skip inactive channels (should be filtered by
        # get_next_pending_shorts_slot SQL but belt-and-suspenders).
        if not channel_active:
            logger.warning(
                "Shorts slot #%d (%s): channel is inactive — skipping",
                slot_id, slug,
            )
            _skipped_slot_ids.add(slot_id)
            continue

        # ── Hard spam filter ──
        # Un short planificado es atómico: si no puede subirse ahora, no se
        # renderiza. El slot se mantiene pendiente (o se replanifica) en vez de
        # engrosar una cola de subida.
        _spam_gen_only = False
        if short_type == "native" and _channel_shorts_spam_blocked(channel_id, db=db):
            logger.info(
                "Shorts slot #%d (%s): canal spam-bloqueado — slot queda pendiente",
                slot_id, slug,
            )
            _skipped_slot_ids.add(slot_id)
            continue
        if short_type != "native" and _channel_shorts_spam_blocked(channel_id):
            logger.warning(
                "Shorts slot #%d (%s) skipped: channel spam-blocked — CANCELLING clip slot",
                slot_id, slug,
            )
            _skipped_slot_ids.add(slot_id)
            db.update_shorts_slot_status(
                slot_id, "cancelled",
                error_message="channel spam-blocked (YouTube removal)",
            )
            continue

        _allow_dup = (
            short_type == "native"
            and _intentional_franja_duplicate(slot_id, db)
        )

        # 4. Per-channel short job guard — skip to next slot instead of failing.
        #    Different channels can generate shorts in parallel since each has
        #    its own API keys, TTS resources, and render pipeline.
        active_channel_short = db.get_active_shorts_job_for_channel(channel_id)
        if active_channel_short:
            logger.info(
                "Shorts slot #%d (%s) skipped: channel already has active "
                "short job #%d — trying next channel",
                slot_id, slug, active_channel_short["id"],
            )
            _skipped_slot_ids.add(slot_id)
            continue

        # 5. Per-channel cooldown guard — skip to next slot instead of failing
        #    (cooldown de GENERACIÓN: espacia la producción de shorts).
        if not _allow_dup and not _channel_shorts_cooldown_ok(channel_id, db):
            logger.info(
                "Shorts slot #%d (%s) skipped: cooldown active "
                "(last short < %d min ago) — trying next channel",
                slot_id, slug, _shorts_cooldown_minutes(),
            )
            _skipped_slot_ids.add(slot_id)
            continue

        # NOTA (cola unificada): los guards de TOPE DIARIO (hard cap y native
        # daily cap) se eliminan de la GENERACIÓN: generar a cola no consume
        # cap de subida. La válvula de goteo (_upload_queued_shorts) aplica
        # tope duro + tope global + caps de planning en el momento de SUBIR.

        # 8. Publish collision guard — same-type (45 min) + cross-type (20 min)
        target_upload = next_slot.get("target_upload_at")
        if not _allow_dup and _same_type_shorts_slot_conflict(
                channel_id, short_type, target_upload, db,
                exclude_slot_id=slot_id, cross_type=True):
            logger.info(
                "Shorts slot #%d (%s) skipped: publish conflict "
                "(%s within %d min same-type / %d min cross-type) — trying next channel",
                slot_id, slug, short_type,
                _same_type_gap_minutes(),
                _cross_type_gap_minutes(),
            )
            _skipped_slot_ids.add(slot_id)
            continue

        logger.info(
            "Dispatching shorts slot #%d: %s type=%s (scheduled %s)",
            slot_id, slug, short_type, scheduled,
        )

        # 9. For clip slots: check source video dependency (with pre-filter)
        source_video_id = None
        if short_type == "clip":
            # ── v25: Pre-rendered clip check ──
            # If this slot already has a pre-rendered short linked (status='ready',
            # file on disk), skip source resolution entirely. The dispatch path
            # will detect it and upload directly.
            slot_short_id = next_slot.get("short_id")
            if slot_short_id:
                # Verify the short exists and file is on disk
                conn_check = sqlite3.connect(str(DATABASE_PATH), timeout=10)
                conn_check.row_factory = sqlite3.Row
                pre_row = conn_check.execute(
                    "SELECT id, status, file_path FROM shorts WHERE id = ? AND status = 'ready'",
                    (slot_short_id,),
                ).fetchone()
                conn_check.close()
                if pre_row and pre_row["file_path"] and Path(pre_row["file_path"]).exists():
                    source_video_id = next_slot.get("source_video_id")
                    if source_video_id:
                        logger.info(
                            "Shorts slot #%d (%s): pre-rendered clip short #%d ready — "
                            "skipping source resolution, will upload directly",
                            slot_id, slug, slot_short_id,
                        )
                        # Skip the source resolve block below, go directly to dispatch
                    else:
                        logger.warning(
                            "Shorts slot #%d (%s): pre-rendered short #%d but "
                            "no source_video_id on slot — will try normal resolve",
                            slot_id, slug, slot_short_id,
                        )
                        source_video_id = None  # reset, fall through to normal resolve

            # If source_video_id is still None (no pre-render or pre-render check
            # failed), do the normal source resolution.
            if source_video_id is None:
                # Pre-filter: CANCEL clip slots for channels with no completed long
                # videos today (Fase 0.2/1.6) — antes quedaban 'pending' en bucle.
                if channel_id in _channels_without_source:
                    logger.info(
                        "Shorts slot #%d (%s): clip type but channel has "
                        "no completed long videos today — CANCELLING",
                        slot_id, slug,
                    )
                    _skipped_slot_ids.add(slot_id)
                    db.update_shorts_slot_status(
                        slot_id, "cancelled",
                        error_message="no source: no completed long video today",
                    )
                    continue

                long_pos = next_slot.get("long_slot_position")
                source_video_id = _resolve_clip_source(channel_id, long_pos)
                if source_video_id is None:
                    # ── Anti-churn: no reintentar indefinidamente un clip sin fuente.
                    # Si el slot lleva >2h sin poder resolver fuente, se CANCELA
                    # (no se reintenta más); antes quedaba 'pending' en bucle.
                    sched = next_slot.get("scheduled_at")
                    overdue = False
                    try:
                        if sched:
                            from datetime import datetime as _dt_ns
                            _sdt = _dt_ns.strptime(str(sched)[:19], "%Y-%m-%d %H:%M:%S")
                            overdue = (_dt_ns.now() - _sdt).total_seconds() > 7200
                    except Exception:
                        overdue = False
                    if overdue:
                        logger.info(
                            "Shorts slot #%d (%s): clip sin fuente >2h — CANCELLING (anti-churn)",
                            slot_id, slug,
                        )
                        db.update_shorts_slot_status(
                            slot_id, "cancelled",
                            error_message="no source: clip source video unavailable (overdue)",
                        )
                        continue
                    logger.info(
                        "Shorts slot #%d (%s) skipped: clip type but no completed source "
                        "long video available yet (channel=%s, long_slot=%s) — "
                        "keeping pending, retrying later",
                        slot_id, slug, channel_id, long_pos,
                    )
                    _skipped_slot_ids.add(slot_id)
                    continue  # ← retry with next candidate

        # ── Gate del trabajo atómico: no renderizar lo que no se puede subir ──
        _gate_ok, _gate_reason = (True, "")
        if short_type == "native":
            _gate_ok, _gate_reason = _planned_native_gate(
                channel_id, slug, db, allow_same_franja=_allow_dup,
            )
        if not _gate_ok:
            if _is_cap_gate_reason(_gate_reason):
                # Atómico + tope diario: se mueve al día siguiente en vez de
                # reintentarse cada tick y acabar en shorts_dispatch_exhausted.
                _defer_cap_blocked_slot(db, slot_id, _gate_reason)
            else:
                logger.info(
                    "Shorts slot #%d (%s) bloqueado por gate: %s — queda pendiente",
                    slot_id, slug, _gate_reason,
                )
                _skipped_slot_ids.add(slot_id)
            continue

        # All guards passed — this is a dispatchable slot. Only NOW do we
        # consume a retry count (predictable skips like no-source don't count).
        _retry_count += 1

        # 10. Mark slot as running with source_video_id
        db.update_shorts_slot_status(slot_id, "running", source_video_id=source_video_id)

        # 11. Create job record for tracking
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
        job_action = "generate_native_short" if short_type == "native" else "generate_clip_short"
        job_id = db.create_job(channel_id, job_action)

        # Mark job as running immediately
        db.update_job(job_id, status="running")

        # Link job to slot
        db.update_shorts_slot_status(slot_id, "running", job_id=job_id,
                                      source_video_id=source_video_id)
        conn.close()

        # 12. Dispatch the actual generation (fire and forget)
        # ── Schedule async worker safely ──
        # asyncio.create_task fails with RuntimeError when called
        # from a thread-pool thread (no running event loop). Use
        # run_coroutine_threadsafe when a loop is provided.
        if _shorts_subprocess_enabled():
            # Subprocess worker owns generation + finalization (sep 2026).
            _spawn_short_worker(
                short_type=short_type, channel_id=channel_id, channel_slug=slug,
                job_id=job_id, slot_id=slot_id, source_video_id=source_video_id,
                slot_rank=slot_rank,
                target_upload_at=next_slot.get("target_upload_at"),
                generate_only=_spam_gen_only,
            )
        else:
            _short_async_coro = _dispatch_short_async(
                slot_id=slot_id,
                job_id=job_id,
                channel_id=channel_id,
                channel_slug=slug,
                short_type=short_type,
                source_video_id=source_video_id,
                slot_rank=slot_rank,
                target_upload_at=next_slot.get("target_upload_at"),
                generate_only=_spam_gen_only,
            )
            if loop is not None:
                import asyncio as _asyncio2
                _asyncio2.run_coroutine_threadsafe(_short_async_coro, loop)
            else:
                import asyncio
                asyncio.create_task(_short_async_coro)

        _resolve_shorts_dispatch_exhausted(db)
        return {
            "slot_id": slot_id,
            "job_id": job_id,
            "channel_slug": slug,
            "short_type": short_type,
        }

    # Exhausted all retries (e.g. all pending clip slots have no source)
    logger.warning("Shorts dispatch: exhausted %d clip retries — no dispatchable slot", _MAX_CLIP_RETRIES)
    # Anti-bucle (antiban, ago 2026): al agotar el presupuesto de reintentos se
    # alerta al operador en vez de rendirse en silencio (dedup global por tipo).
    _alert_shorts_dispatch_exhausted(
        "Dispatch principal sin slot despachable (p. ej. clips sin vídeo fuente)."
    )
    # La fábrica de cola ya no se usa: los slots planificados son atómicos.
    return None


def _resolve_clip_source(channel_id: int, long_slot_position) -> int | None:
    """Find the completed long video for a clip short.
    
    long_slot_position 1 = first completed video today
    long_slot_position 2 = second completed video today
    
    Returns video_id or None if not available.
    
    v21: Excludes source videos that already have clip shorts published/pending
    today to prevent duplicate clips from the same long-form video.
    """
    import sqlite3
    from database.db_extended import ExtendedDatabase
    from config.settings import DATABASE_PATH
    db = ExtendedDatabase()

    videos = db.get_completed_videos_today(channel_id)
    if not videos:
        return None

    # ── v21: Exclude source videos that already have clip shorts today ──
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    already_used_ids = set()
    try:
        used_rows = conn.execute(
            """SELECT DISTINCT source_video_id FROM shorts
               WHERE channel_id = ?
                 AND type = 'clip'
                 AND source_video_id IS NOT NULL
                 AND status IN ('published', 'uploading', 'ready', 'rendering', 'extracted')
                 AND date(created_at) = date('now', 'localtime')""",
            (channel_id,),
        ).fetchall()
        already_used_ids = {row[0] for row in used_rows}
    finally:
        conn.close()

    # Find the first available video that hasn't been used for clips today
    pos = long_slot_position or 1
    found = None
    for video in videos:
        if video["id"] not in already_used_ids:
            # v22: skip videos known to have no usable script (avoids retry loops)
            if video["id"] in _VIDEOS_WITHOUT_SCRIPT:
                continue
            # v (Aug 2026): skip sources that can't be accessed. A video in
            # 'uploaded_private' has been uploaded but NOT published yet, and its
            # local mp4 was deleted after upload → yt-dlp can't download a private
            # video, producing endless "No short_id returned" retries. Only use
            # sources that still have a local file OR are already public.
            _src_status = (video.get("status") or "").strip()
            _src_path = (video.get("video_path") or "").strip()
            if _src_status == "uploaded_private":
                _local_ok = False
                if _src_path:
                    for _p in (Path(_src_path), Path("/root/autotube") / _src_path):
                        if _p.exists():
                            _local_ok = True
                            break
                if not _local_ok:
                    logger.info(
                        "_resolve_clip_source: skipping #%d (uploaded_private, no local file)",
                        video["id"],
                    )
                    continue
            found = video
            break

    if found:
        logger.info(
            "_resolve_clip_source: selected video #%d (skipped %d already-used today)",
            found["id"], len(already_used_ids),
        )
        return found["id"]

    return None


# ═══════════════════════════════════════════════════════════════════
# Shorts subprocess worker — spawn + finalize (sep 2026)
#
# Los shorts (native/clip/standalone) se generan en un PROCESO INDEPENDIENTE
# (api/services/shorts_worker.py) para que (a) un reinicio del API no mate el
# render, (b) el gate de deploy no se bloquee, y (c) el render no compita por el
# event loop. El worker posee el ciclo completo: genera Y finaliza.
# Kill-switch: SHORTS_USE_SUBPROCESS_WORKER=false → vuelve al modo in-process.
# ═══════════════════════════════════════════════════════════════════

def _shorts_subprocess_enabled() -> bool:
    """Whether shorts run in a detached subprocess worker (default True)."""
    try:
        from config.settings import SHORTS_USE_SUBPROCESS_WORKER
        return bool(SHORTS_USE_SUBPROCESS_WORKER)
    except Exception:
        return True


def _find_pre_rendered_clip(slot_id: int) -> int | None:
    """Return the id of an already-rendered 'ready' clip short linked to ``slot_id``."""
    import sqlite3
    from pathlib import Path
    from config.settings import DATABASE_PATH
    try:
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=10)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT s.id, s.file_path
               FROM shorts s
               JOIN shorts_planned_slots sps ON sps.short_id = s.id
               WHERE sps.id = ?
                 AND s.type = 'clip'
                 AND s.status = 'ready'""",
            (slot_id,),
        ).fetchone()
        conn.close()
        if row and row["file_path"] and Path(row["file_path"]).exists():
            return int(row["id"])
    except Exception as exc:
        logger.debug("Pre-render lookup for slot #%d failed (non-fatal): %s", slot_id, exc)
    return None


def _spawn_short_worker(*, short_type: str, channel_id: int, channel_slug: str,
                        job_id: int, slot_id: int = 0, source_video_id: int = None,
                        target_upload_at: str = None, generate_only: bool = False,
                        slot_rank: int = 0):
    """Launch a detached shorts subprocess worker for one short.

    The worker owns the whole lifecycle (generation + finalization) and survives
    API restarts (``start_new_session=True``). Returns the Popen or None on error.
    """
    import subprocess
    import sys
    from pathlib import Path

    worker_script = Path(__file__).parent / "shorts_worker.py"
    cmd = [
        sys.executable, str(worker_script),
        "--channel-id", str(channel_id),
        "--channel-slug", channel_slug,
        "--job-id", str(job_id),
        "--slot-id", str(slot_id or 0),
        "--slot-rank", str(slot_rank or 0),
        f"--{short_type}",  # --native / --clip / --standalone
    ]
    if short_type == "clip":
        if source_video_id:
            cmd.extend(["--source-video-id", str(source_video_id)])
        pre = _find_pre_rendered_clip(slot_id) if slot_id else None
        if pre:
            cmd.extend(["--pre-rendered-short-id", str(pre)])
    if target_upload_at:
        cmd.extend(["--target-upload-at", str(target_upload_at)])
    if generate_only:
        cmd.append("--generate-only")

    try:
        from config.settings import LOGS_DIR
        log_path = Path(LOGS_DIR) / f"shorts_worker_{job_id}.log"
    except Exception:
        log_path = Path("logs") / f"shorts_worker_{job_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Correlated observability for the dispatch (the worker process sets its
    # own context too; this covers logging done here in the API process).
    try:
        from pipeline.observability import set_context
        set_context(job_id=job_id, channel=channel_slug)
    except Exception:
        pass

    # Optional cgroup isolation (opt-in via WORKER_SYSTEMD_SCOPE=true).
    try:
        from api.services.worker_isolation import wrap_worker_command
        cmd = wrap_worker_command(cmd, job_id)
    except Exception:
        pass

    try:
        proc = subprocess.Popen(
            cmd, start_new_session=True,
            stdout=open(log_path, "w"), stderr=subprocess.STDOUT,
        )
        logger.info(
            "Shorts worker spawned: job=%d type=%s channel=%s pid=%d",
            job_id, short_type, channel_slug, proc.pid,
        )
        return proc
    except Exception as exc:
        logger.error("Failed to spawn shorts worker for job #%d: %s", job_id, exc)
        try:
            from database.db_extended import ExtendedDatabase
            ExtendedDatabase().update_job(
                job_id, status="failed",
                error_msg=f"Shorts worker spawn failed: {exc}"[:300],
            )
        except Exception:
            pass
        return None


def _finalize_short_dispatch(slot_id, job_id, channel_id, short_id=None,
                             exc=None, generate_only=False) -> None:
    """Finalize one short dispatch: link slot, set statuses, retries, defer, alerts.

    Called by the shorts subprocess worker (primary) and by the legacy in-process
    path. Safe when ``slot_id`` is falsy (standalone shorts have no planned slot).
    """
    import sqlite3
    from config.settings import DATABASE_PATH

    try:
        from pipeline.youtube_uploader import SpamRemovalError, QuotaExhaustedError
    except Exception:  # pragma: no cover - import guard
        SpamRemovalError = QuotaExhaustedError = ()  # type: ignore

    def _connect_db():
        return sqlite3.connect(str(DATABASE_PATH), timeout=30)

    # ── 1. Success ──────────────────────────────────────────────
    if short_id:
        _slot_status = "generated" if generate_only else "completed"
        conn = _connect_db()
        try:
            if slot_id:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status = ?, short_id = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (_slot_status, short_id, slot_id),
                )
            conn.execute(
                "UPDATE generation_jobs SET status = 'completed', "
                "result_short_id = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ?",
                (int(short_id), job_id),
            )
            conn.commit()
        finally:
            conn.close()
        logger.info("Short dispatch finalized: job=%d slot=%s short_id=%s (%s)",
                    job_id, slot_id or "-", short_id, _slot_status)
        if not slot_id:
            _resolve_standalone_short_failed(channel_id)
        return

    # ── 2. Spam removal — NEVER retry ───────────────────────────
    if exc is not None and SpamRemovalError and isinstance(exc, SpamRemovalError):
        logger.error(
            "Slot #%s: YouTube REMOVED the short (%s) — spam strike, cancelling",
            slot_id, str(exc)[:200],
        )
        conn = _connect_db()
        try:
            if slot_id:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status='cancelled', "
                    "error_message='YouTube removed short (spam) — no retry', "
                    "updated_at=CURRENT_TIMESTAMP WHERE id = ?", (slot_id,),
                )
            conn.execute(
                "UPDATE generation_jobs SET status='failed', error_msg=?, "
                "finished_at = CURRENT_TIMESTAMP WHERE id = ?",
                (f"SpamRemovalError: {str(exc)[:300]}", job_id),
            )
            conn.commit()
        finally:
            conn.close()
        return

    # ── 3. Quota exhausted — defer ──────────────────────────────
    if exc is not None and QuotaExhaustedError and isinstance(exc, QuotaExhaustedError):
        logger.warning("Shorts dispatch quota exhausted for slot #%s: %s", slot_id, exc)
        conn = _connect_db()
        try:
            if slot_id:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status='pending', "
                    "error_message='YouTube quota exhausted — retry after reset', "
                    "job_id=NULL, scheduled_at=datetime('now','+12 hours'), "
                    "updated_at=CURRENT_TIMESTAMP WHERE id = ?", (slot_id,),
                )
            conn.execute(
                "UPDATE generation_jobs SET status='deferred', error_msg=? WHERE id = ?",
                (f"Quota exhausted: {str(exc)[:300]}", job_id),
            )
            conn.commit()
        finally:
            conn.close()
        return

    # ── 4. Failure without slot (standalone) ────────────────────
    _exc_reason = str(exc)[:300] if exc else ""
    if not slot_id:
        conn = _connect_db()
        try:
            conn.execute(
                "UPDATE generation_jobs SET status='failed', error_msg=?, "
                "finished_at = CURRENT_TIMESTAMP WHERE id = ?",
                (_exc_reason or "No short_id returned (standalone)", job_id),
            )
            conn.commit()
        finally:
            conn.close()
        logger.warning("Standalone short failed (job=%d): %s",
                       job_id, _exc_reason or "no short_id")
        _alert_standalone_failed(channel_id, _exc_reason)
        return

    # ── 5. Failure with slot — retries / defer / cancel ─────────
    conn = _connect_db()
    try:
        retries = 0
        try:
            row = conn.execute(
                "SELECT retry_count FROM shorts_planned_slots WHERE id = ?", (slot_id,)
            ).fetchone()
            retries = int(row[0]) if row and row[0] else 0
        except Exception:
            pass

        if retries < 2:
            # Preserve the REAL reason registered by _native_fail() instead of
            # overwriting it with a generic message (fix oct 2026). The reason is
            # what the operator/alert needs to diagnose the failure (render
            # timeout, TTS, render gate...); previously the first retry wiped it,
            # so every failure surfaced as "No short_id returned". The retry
            # marker is APPENDED, never substituted.
            conn.execute(
                "UPDATE shorts_planned_slots SET status = 'pending', retry_count = ?, "
                "error_message = CASE WHEN COALESCE(error_message,'') = '' "
                "  THEN 'Auto-retry after failure (attempt ' || ? || '/2)' "
                "  ELSE error_message || ' [auto-retry ' || ? || '/2]' END, "
                "job_id = NULL, scheduled_at = datetime('now', '+10 minutes'), "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (retries + 1, retries + 1, retries + 1, slot_id),
            )
            # Mark the attempt as failed (closed) instead of leaving it in
            # 'retrying' forever: the retry re-dispatches a NEW job, so this row
            # would otherwise be reaped 6h later as an "orphaned retry".
            conn.execute(
                "UPDATE generation_jobs SET status = 'failed', "
                "finished_at = CURRENT_TIMESTAMP, "
                "error_msg = CASE WHEN COALESCE(error_msg,'') = '' "
                "  THEN 'No short_id returned (attempt failed; retry ' || ? || '/2 scheduled)' "
                "  ELSE error_msg || ' [retry ' || ? || '/2 scheduled]' END "
                "WHERE id = ?",
                (retries + 1, retries + 1, job_id),
            )
            conn.commit()
            logger.warning("Shorts slot #%s failed (retry %d/2) — rescheduled as pending",
                           slot_id, retries + 1)
            return

        # Preserve the REAL reason registered by _native_fail() (if any).
        _reason = _exc_reason
        try:
            _row = conn.execute(
                "SELECT error_message FROM shorts_planned_slots WHERE id = ?", (slot_id,)
            ).fetchone()
            if _row and _row[0]:
                _reason = _row[0]
        except Exception:
            pass

        # Pacing/quota failures are not definitive: defer instead of cancel.
        _defer_reason = _defer_slot_pacing_reason(slot_id, channel_id)
        if _defer_reason and not _reason:
            _reason = _defer_reason
        if _defer_reason:
            conn.execute(
                "UPDATE shorts_planned_slots SET status = 'pending', "
                "retry_count = 0, job_id = NULL, error_message = ?, "
                "scheduled_at = datetime('now', '+6 hours'), "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (_defer_reason + " — reintento diferido", slot_id),
            )
            conn.execute(
                "UPDATE generation_jobs SET status = 'deferred', error_msg = ? WHERE id = ?",
                (_defer_reason, job_id),
            )
            conn.commit()
            logger.info("Shorts slot #%s deferred (no cancel): %s", slot_id, _defer_reason)
            return

        conn.execute(
            "UPDATE shorts_planned_slots SET status = 'cancelled', "
            "error_message = COALESCE(error_message, 'Exhausted retries (2/2)'), "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (slot_id,),
        )
        conn.execute(
            "UPDATE generation_jobs SET status = 'failed', "
            "error_msg = COALESCE(error_msg, 'No short_id returned (exhausted retries)'), "
            "finished_at = CURRENT_TIMESTAMP "
            "WHERE id = ?", (job_id,),
        )
        conn.commit()
        logger.warning("Shorts slot #%s exhausted retries — cancelled (%s)",
                       slot_id, (_reason or "sin motivo")[:100])
        _alert_short_dispatch_failed(slot_id, channel_id, _reason)
    finally:
        conn.close()


async def _dispatch_short_async(slot_id: int, job_id: int, channel_id: int,
                                 channel_slug: str, short_type: str,
                                 source_video_id: int = None,
                                 slot_rank: int = 0,
                                 target_upload_at: str = None,
                                 generate_only: bool = False):
    """Async wrapper that dispatches the actual short generation and updates DB.

    IMPORTANT: _dispatch_native_short() and _dispatch_clip_short() are
    synchronous functions that block for 5+ minutes (LLM, TTS, ffmpeg).
    They MUST be called via asyncio.to_thread() to avoid blocking the
    uvicorn event loop thread. DO NOT call them synchronously here.

    v10.3: target_upload_at enables scheduled publishing (private + publishAt)
    instead of immediate public.

    vX (spam block): generate_only=True deja el native en cola (status='generated')
    sin subir, para despacharlo al expirar el bloqueo.
    """
    import asyncio
    import sqlite3
    from pathlib import Path
    from config.settings import DATABASE_PATH

    if not short_type_allowed(short_type):
        logger.warning(
            "Shorts slot #%d: type=%s is disabled — cancelling without generation/upload",
            slot_id, short_type,
        )
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
        conn.execute(
            "UPDATE shorts_planned_slots SET status='cancelled', "
            "error_message=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (f"short type disabled: {short_type}", slot_id),
        )
        conn.execute(
            "UPDATE generation_jobs SET status='failed', error_msg=? WHERE id=?",
            (f"short type disabled: {short_type}", job_id),
        )
        conn.commit()
        conn.close()
        return

    try:
        if short_type == "native":
            short_id = await asyncio.to_thread(
                _dispatch_native_short,
                channel_id, channel_slug,
                slot_rank=slot_rank, job_id=job_id,
                target_upload_at=target_upload_at,
                generate_only=generate_only,
                slot_id=slot_id,
            )
        elif short_type == "standalone":
            short_id = await asyncio.to_thread(
                _dispatch_standalone_short,
                channel_id, channel_slug,
                slot_rank=slot_rank, job_id=job_id,
                target_upload_at=target_upload_at,
                generate_only=generate_only,
            )
        else:
            # ── v25: Check for pre-rendered clip ──
            pre_rendered_short_id = None
            pre_rendered_status = None
            try:
                conn_check = sqlite3.connect(str(DATABASE_PATH), timeout=10)
                conn_check.row_factory = sqlite3.Row
                row = conn_check.execute(
                    """SELECT s.id, s.status, s.file_path
                       FROM shorts s
                       JOIN shorts_planned_slots sps ON sps.short_id = s.id
                       WHERE sps.id = ?
                         AND s.type = 'clip'
                         AND s.status = 'ready'""",
                    (slot_id,),
                ).fetchone()
                conn_check.close()
                if row and row["file_path"] and Path(row["file_path"]).exists():
                    pre_rendered_short_id = row["id"]
                    pre_rendered_status = row["status"]
                    logger.info(
                        "Shorts slot #%d: found pre-rendered clip short #%d (status=%s) — "
                        "skipping render, uploading directly",
                        slot_id, pre_rendered_short_id, pre_rendered_status,
                    )
            except Exception as _pr_check_err:
                logger.debug("Pre-render check for slot #%d failed (non-fatal): %s",
                             slot_id, _pr_check_err)

            short_id = await asyncio.to_thread(
                _dispatch_clip_short,
                channel_id, channel_slug, source_video_id,
                slot_rank=slot_rank, job_id=job_id,
                pre_rendered_short_id=pre_rendered_short_id,
                target_upload_at=target_upload_at,
                generate_only=generate_only,
            )

        if short_id:
            # Mark slot as completed (o 'generated' si es generate_only: el
            # short está renderizado y EN COLA, todavía NO publicado — fix ago
            # 2026, antes se marcaba 'completed' y era invisible en Programación).
            _slot_status = "generated" if generate_only else "completed"
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            conn.execute(
                "UPDATE shorts_planned_slots SET status = ?, short_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (_slot_status, short_id, slot_id),
            )
            conn.execute(
                "UPDATE generation_jobs SET status = 'completed' WHERE id = ?",
                (job_id,),
            )
            conn.commit()
            conn.close()
            logger.info("Shorts slot #%d %s: short_id=%d", slot_id, _slot_status, short_id)
        else:
            # ── Retry logic: don't permanently cancel on first failure ──
            # TTS or script failures are often transient (LLM word count,
            # voice speed). Instead of cancelling, set back to 'pending'
            # for up to 2 automatic retries. After 2 failures, cancel permanently.
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            # Row factory necesario para leer `error_message` por nombre más abajo
            # (sin él, `_row["error_message"]` lanzaba TypeError y el motivo real
            # del fallo se perdía → alerta con "desconocido", bug sep 2026).
            conn.row_factory = sqlite3.Row
            # ── Defer explícito del worker ─────────────────────────────
            # Si el worker ya reprogramó el slot (p. ej. renderizado muy por
            # delante de su franja), NO aplicar la lógica genérica de
            # retry/cancel: pisaría el `scheduled_at` correcto y lo reintentaría
            # 10 min después. El job queda 'deferred' a propósito.
            try:
                _job_row = conn.execute(
                    "SELECT status FROM generation_jobs WHERE id = ?", (job_id,),
                ).fetchone()
                if _job_row and str(_job_row[0] or "").lower() == "deferred":
                    conn.close()
                    logger.info(
                        "Shorts slot #%d already deferred by worker — respetando reprogramación",
                        slot_id,
                    )
                    return
            except Exception:
                pass
            retries = 0
            try:
                row = conn.execute(
                    "SELECT retry_count FROM shorts_planned_slots WHERE id = ?",
                    (slot_id,),
                ).fetchone()
                retries = (int(row[0]) if row and row[0] else 0)
            except Exception:
                pass

            if retries < 2:
                # Preserve the REAL reason (see _finalize_short_dispatch): append
                # the retry marker instead of wiping the reason with a generic.
                conn.execute(
                    "UPDATE shorts_planned_slots SET status = 'pending', retry_count = ?, "
                    "error_message = CASE WHEN COALESCE(error_message,'') = '' "
                    "  THEN 'Auto-retry after failure (attempt ' || ? || '/2)' "
                    "  ELSE error_message || ' [auto-retry ' || ? || '/2]' END, "
                    "job_id = NULL, "
                    "scheduled_at = datetime('now', '+10 minutes'), "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (retries + 1, retries + 1, retries + 1, slot_id),
                )
                conn.execute(
                    "UPDATE generation_jobs SET status = 'failed', "
                    "finished_at = CURRENT_TIMESTAMP, "
                    "error_msg = CASE WHEN COALESCE(error_msg,'') = '' "
                    "  THEN 'No short_id returned (attempt failed; retry ' || ? || '/2 scheduled)' "
                    "  ELSE error_msg || ' [retry ' || ? || '/2 scheduled]' END "
                    "WHERE id = ?",
                    (retries + 1, retries + 1, job_id),
                )
                conn.commit()
                conn.close()
                logger.warning(
                    "Shorts slot #%d failed (retry %d/2) — rescheduled as pending",
                    slot_id, retries + 1,
                )
            else:
                # Preservar el motivo REAL registrado por _native_fail() (fix ago 2026:
                # antes se pisaba con el genérico y no había alerta de fallo).
                _reason = ""
                try:
                    _row = conn.execute(
                        "SELECT error_message FROM shorts_planned_slots WHERE id = ?",
                        (slot_id,),
                    ).fetchone()
                    _reason = (_row["error_message"] if _row and _row["error_message"] else "")
                except Exception:
                    _reason = ""
                # ── Fix ago 2026: fallos de PACING/CUOTA no son definitivos ──
                # Si el dispatch devolvió None sin motivo registrado, re-comprobar
                # si un tope/cuota está bloqueando AHORA (cap duro diario, cap
                # global, spam-block, cuota del proyecto). En ese caso el slot NO
                # se cancela: se difiere (pending +6h) con el motivo real, para
                # que la válvula de goteo lo reintente cuando el bloqueo expire.
                # Antes se cancelaba con "Motivo: desconocido" y se perdía el
                # short renderizado.
                _defer_reason = _defer_slot_pacing_reason(slot_id, channel_id)
                if _defer_reason and not _reason:
                    _reason = _defer_reason
                if _defer_reason:
                    conn.execute(
                        "UPDATE shorts_planned_slots SET status = 'pending', "
                        "retry_count = 0, job_id = NULL, "
                        "error_message = ?, "
                        "scheduled_at = datetime('now', '+6 hours'), "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (_defer_reason + " — reintento diferido", slot_id),
                    )
                    conn.execute(
                        "UPDATE generation_jobs SET status = 'deferred', "
                        "error_msg = ? WHERE id = ?",
                        (_defer_reason, job_id),
                    )
                    conn.commit()
                    conn.close()
                    logger.info(
                        "Shorts slot #%d deferred (no cancel): %s",
                        slot_id, _defer_reason,
                    )
                    return
                conn.execute(
                    "UPDATE shorts_planned_slots SET status = 'cancelled', "
                    "error_message = COALESCE(error_message, 'Exhausted retries (2/2)'), "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (slot_id,),
                )
                conn.execute(
                    "UPDATE generation_jobs SET status = 'failed', "
                    "error_msg = COALESCE(error_msg, 'No short_id returned (exhausted retries)') WHERE id = ?",
                    (job_id,),
                )
                conn.commit()
                conn.close()
                logger.warning("Shorts slot #%d exhausted retries — cancelled (%s)",
                               slot_id, _reason[:100] or "sin motivo")
                _alert_short_dispatch_failed(slot_id, channel_id, _reason)
    except __import__("pipeline.youtube_uploader", fromlist=["SpamRemovalError"]).SpamRemovalError as e:
        # ── HARD SPAM FILTER ──
        # YouTube removed the uploaded short. NEVER retry (each retry is a new
        # spam signal). Cancel the slot. El strike se registra UNA sola vez en
        # _verify_upload_exists (punto único de detección), para no doblar el
        # conteo con la ruta long-form.
        logger.error(
            "Shorts slot #%d: YouTube REMOVED the short (%s) — spam strike, cancelling",
            slot_id, str(e)[:200],
        )
        try:
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            conn.execute(
                "UPDATE shorts_planned_slots SET status = 'cancelled', "
                "error_message = 'YouTube removed short (spam) — no retry', "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (slot_id,),
            )
            conn.execute(
                "UPDATE generation_jobs SET status = 'failed', "
                "error_msg = ? WHERE id = ?",
                (f"SpamRemovalError: {str(e)[:300]}", job_id),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass
    except __import__("pipeline.youtube_uploader", fromlist=["QuotaExhaustedError"]).QuotaExhaustedError as e:
        logger.warning("Shorts dispatch quota exhausted for slot #%d: %s", slot_id, e)
        try:
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            conn.execute(
                "UPDATE shorts_planned_slots SET status = 'pending', "
                "error_message = 'YouTube quota exhausted — retry after reset', "
                "job_id = NULL, scheduled_at = datetime('now', '+12 hours'), "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (slot_id,),
            )
            conn.execute(
                "UPDATE generation_jobs SET status = 'deferred', error_msg = ? WHERE id = ?",
                (f"Quota exhausted: {str(e)[:300]}", job_id),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass
    except Exception as e:
        logger.error("Shorts dispatch error for slot #%d: %s", slot_id, e)
        try:
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            retries = 0
            try:
                row = conn.execute(
                    "SELECT retry_count FROM shorts_planned_slots WHERE id = ?",
                    (slot_id,),
                ).fetchone()
                retries = (int(row[0]) if row and row[0] else 0)
            except Exception:
                pass

            if retries < 2:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status = 'pending', retry_count = ?, "
                    "error_message = ?, job_id = NULL, "
                    "scheduled_at = datetime('now', '+10 minutes'), "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (retries + 1, f"Auto-retry after error (attempt {retries+1}/2): {str(e)[:200]}", slot_id),
                )
                conn.execute(
                "UPDATE generation_jobs SET status = 'failed', finished_at = CURRENT_TIMESTAMP, "
                "error_msg = ? WHERE id = ?",
                    (f"Exception (attempt failed; retry {retries+1}/2 scheduled): {str(e)[:300]}", job_id),
                )
                conn.commit()
                logger.warning(
                    "Shorts slot #%d crashed (retry %d/2) — rescheduled as pending: %s",
                    slot_id, retries + 1, str(e)[:100],
                )
            else:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status = 'cancelled', "
                    "error_message = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (f"Exhausted retries after error: {str(e)[:300]}", slot_id),
                )
                conn.execute(
                    "UPDATE generation_jobs SET status = 'failed', error_msg = ? WHERE id = ?",
                    (f"Exception (exhausted retries): {str(e)[:300]}", job_id),
                )
                conn.commit()
                logger.warning("Shorts slot #%d exhausted retries after crash — cancelled: %s", slot_id, str(e)[:100])
                _alert_short_dispatch_failed(slot_id, channel_id, f"Exception: {str(e)[:200]}")
            conn.close()
        except Exception:
            pass
    finally:
        # ── Release memory after EVERY short generation ──────────
        # Without this, Python's heap fragments and the OS never gets
        # pages back. gc.collect() finds unreachable objects;
        # malloc_trim(0) returns freed pages to the OS immediately.
        try:
            import gc
            gc.collect()
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass

        # ── Dispatch-on-completion: immediately try next due short ──
        # Without this, the next short waits for the schedule checker
        # tick (1-5 min). By triggering now, we chain shorts back-to-back
        # and clear the backlog faster.
        #
        # ── Cleanup: sync running slots before chaining, to prevent ──
        #     orphaned 'running' slots from blocking the dispatch loop.
        try:
            _sync_running_shorts_slots(None)  # creates its own db connection
        except Exception:
            pass

        try:
            from config.settings import SHORTS_CHAIN_DISPATCH_ENABLED
            if not SHORTS_CHAIN_DISPATCH_ENABLED:
                return
            import asyncio as _asyncio
            _chain_loop = _asyncio.get_running_loop()
            async def _chain_next():
                await _asyncio.sleep(2)  # let DB changes settle
                try:
                    from api.services.shorts_scheduler import dispatch_next_due_shorts_slot
                    # Run in thread pool to avoid blocking the event loop.
                    # Pass _chain_loop so internal async scheduling uses
                    # run_coroutine_threadsafe instead of create_task.
                    next_result = await _chain_loop.run_in_executor(
                        None,
                        dispatch_next_due_shorts_slot,
                        None,       # db
                        _chain_loop,  # loop
                    )
                    if next_result:
                        logger.info(
                            "Chained next short: slot=%d channel=%s type=%s",
                            next_result["slot_id"], next_result["channel_slug"],
                            next_result["short_type"],
                        )
                    else:
                        logger.info("Chain dispatch: no due slots within 24h lookahead")
                except Exception as _chain_err:
                    logger.warning("Chain dispatch error: %s", _chain_err)
            _asyncio.create_task(_chain_next())
        except Exception:
            pass  # best-effort, never crash the finally block


# ── Short job progress helper ───────────────────────────────────

def _update_short_job_progress(job_id: int | None, progress: int, phase: str):
    """Update progress and phase for a shorts generation_jobs record.
    
    Called at key milestones during short generation so the pipeline
    view shows real-time progress instead of 0%. No-op when job_id is None
    (manual generation endpoints don't create job records).
    """
    if not job_id:
        return
    try:
        import sqlite3
        from config.settings import DATABASE_PATH
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=15)
        conn.execute(
            "UPDATE generation_jobs SET progress = ?, phase = ? WHERE id = ?",
            (progress, phase, job_id),
        )
        conn.commit()
        conn.close()
        logger.info("Short job #%d progress: %d%% (%s)", job_id, progress, phase)
    except Exception as e:
        logger.warning("Short job progress update failed for #%d: %s", job_id, e)


def _native_fail(slot_id: int | None, job_id: int | None, reason: str) -> None:
    """Registra el MOTIVO REAL de un fallo de native short en slot y job.

    (fix ago 2026) Antes cada fallo hacía solo `return None`: el dispatcher
    veía un genérico "No short_id returned" y no se creaba ninguna alerta —
    la barra de generación "saltaba" en silencio. Con esto, el motivo queda
    en `shorts_planned_slots.error_message` y `generation_jobs.error_msg`
    para que `_dispatch_short_async` pueda alertar al agotar los reintentos.
    """
    if not slot_id and not job_id:
        return
    try:
        import sqlite3
        from config.settings import DATABASE_PATH
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=15)
        if slot_id:
            conn.execute(
                "UPDATE shorts_planned_slots SET error_message = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (reason[:300], slot_id),
            )
        if job_id:
            conn.execute(
                "UPDATE generation_jobs SET error_msg = ? WHERE id = ?",
                (reason[:300], job_id),
            )
        conn.commit()
        conn.close()
        logger.warning("[native] short slot #%s job #%s fail: %s", slot_id, job_id, reason)
    except Exception as e:
        logger.warning("Native short fail record failed (slot=%s job=%s): %s",
                       slot_id, job_id, e)


def _persist_short_niche_meta(short_id: int | None, meta: dict | None,
                              conn=None) -> None:
    """Persist semantic niche decision / experiment cohort on a short row."""
    if not short_id or not meta:
        return
    try:
        decision = str(meta.get("decision") or "")[:32]
        fit = float(meta.get("fit") or 0.0)
        stretch = int(meta.get("stretch") or 0)
        pilar = str(meta.get("pilar") or "")[:120]
        cohort = str(meta.get("cohort") or "")[:16]
        sql = (
            "UPDATE shorts SET niche_decision=?, niche_fit_score=?, "
            "niche_stretch=?, niche_pilar=?, experiment_cohort=? WHERE id=?"
        )
        params = (decision, fit, stretch, pilar, cohort, short_id)
        if conn is not None:
            conn.execute(sql, params)
            return
        import sqlite3
        from config.settings import DATABASE_PATH
        with sqlite3.connect(str(DATABASE_PATH), timeout=15) as _c:
            _c.execute(sql, params)
            _c.commit()
    except Exception as exc:  # noqa: BLE001 — metadata never blocks generation
        logger.debug("short niche metadata persist failed (short=%s): %s", short_id, exc)


def _native_defer_to_target(slot_id: int | None, job_id: int | None,
                            target, reason: str) -> None:
    """Reprogram a native short rendered too early for its franja.

    The worker finished far ahead of the publish target (wrong ``scheduled_at``
    or a stale replan). This is a planning condition, not a failure: put the
    slot back to ``pending`` shortly before its target and mark the job
    ``deferred``. Never mark it failed nor emit a critical system alert.
    """
    if not slot_id and not job_id:
        return
    try:
        from datetime import timedelta
        target_dt = parse_utc(target)
        if target_dt is not None:
            new_sched = target_dt - timedelta(hours=1)
        else:
            new_sched = datetime.now(UTC) + timedelta(hours=1)
        sched_txt = new_sched.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        import sqlite3
        from config.settings import DATABASE_PATH
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=15)
        try:
            if slot_id:
                conn.execute(
                    "UPDATE shorts_planned_slots SET status='pending', "
                    "job_id=NULL, error_message=?, scheduled_at=?, "
                    "updated_at=CURRENT_TIMESTAMP WHERE id = ?",
                    (("reprogramado: " + reason)[:300], sched_txt, slot_id),
                )
            if job_id:
                conn.execute(
                    "UPDATE generation_jobs SET status='deferred', error_msg=? "
                    "WHERE id = ?",
                    (("franja no alcanzable — reprogramado: " + reason)[:300], job_id),
                )
            conn.commit()
        finally:
            conn.close()
        logger.warning(
            "[native] short slot #%s job #%s reprogramado a %s (franja lejana): %s",
            slot_id, job_id, sched_txt, reason,
        )
    except Exception as e:
        logger.warning("Native short defer record failed (slot=%s job=%s): %s",
                       slot_id, job_id, e)


def _alert_standalone_failed(channel_id: int, reason: str) -> None:
    """Alerta (deduplicada por canal) cuando los standalone de un canal fallan hoy.

    Gate D (sep 2026): un standalone que falla repetidamente (p. ej. timeout de
    render) debe dejar rastro operativo, no fallar en silencio. Se emite una sola
    alerta por canal y día (entity_id=channel_id) cuando ya hay ≥2 fallos hoy.
    """
    try:
        import sqlite3
        from config.settings import DATABASE_PATH
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        conn = sqlite3.connect(str(DATABASE_PATH), timeout=10)
        fails = conn.execute(
            """SELECT COUNT(*) FROM generation_jobs
               WHERE action = 'generate_standalone_short' AND channel_id = ?
                 AND status = 'failed' AND created_at >= ?""",
            (channel_id, today),
        ).fetchone()[0]
        conn.close()
        if fails < 2:
            return
        from api.services.lifecycle_monitor import create_alert
        from database.db_extended import ExtendedDatabase
        create_alert(
            ExtendedDatabase(),
            entity_type="channel", entity_id=channel_id, channel_id=channel_id,
            alert_type="standalone_short_failed",
            severity="warning",
            title=f"Shorts standalone fallando repetidamente (canal #{channel_id})",
            message=(
                f"{fails} shorts standalone fallidos hoy en el canal #{channel_id}. "
                f"Último motivo: {reason or 'desconocido'}. Revisar carga de CPU/"
                "timeout de render o configuración del canal."
            ),
            metadata={"channel_id": channel_id, "fails_today": fails, "reason": reason},
        )
    except Exception as _alert_exc:
        logger.warning("standalone failed alert error: %s", _alert_exc)


def _is_intentional_short_rejection(reason: str) -> bool:
    """True si el slot felló por un filtro/rechazo ESPERADO del pipeline.

    Rechazos deliberados (filtro anti-strike, dedup de tema, título duplicado,
    audio demasiado largo) NO son fallos accionables: no deben generar una
    alerta warning `short_dispatch_failed` que ensucia el panel. Se registran a
    log y se descartan (fix oct 2026: eran ~12 de 20 warnings abiertos).
    """
    r = (reason or "").lower()
    markers = (
        "contenido no seguro",
        "tema bloqueado por categoría",
        "tema bloqueado por categoria",
        "tema ya consumido",
        "título similar",
        "titulo similar",
        "short audio too long",
        "audio too long",
    )
    return any(m in r for m in markers)


def _alert_short_dispatch_failed(slot_id: int, channel_id: int, reason: str) -> None:
    """Alerta (deduplicada) cuando un slot de short se CANCELA tras agotar reintentos.

    (fix ago 2026) Los fallos de native short eran silenciosos: job 'failed' sin
    alerta. create_alert deduplica por (entity_type, entity_id, alert_type), así
    que hay UNA sola alerta sin resolver por slot.

    (fix oct 2026) Los rechazos intencionales del pipeline (seguridad, dedup de
    tema, título duplicado, audio largo) NO se alertan: no son fallos.
    """
    if _is_intentional_short_rejection(reason):
        logger.info(
            "Short slot #%s cancelado por rechazo intencional (no se alerta): %s",
            slot_id, (reason or "")[:160],
        )
        return
    try:
        from api.services.lifecycle_monitor import create_alert
        from database.db_extended import ExtendedDatabase
        create_alert(
            ExtendedDatabase(),
            entity_type="short", entity_id=slot_id, channel_id=channel_id,
            alert_type="short_dispatch_failed",
            severity="warning",
            title=f"Short cancelado tras reintentos (slot #{slot_id})",
            message=(
                f"El slot de short #{slot_id} se canceló tras agotar los reintentos "
                f"(2/2). Motivo: {reason or 'desconocido'}. El short NO se publicó."
            ),
            metadata={"slot_id": slot_id, "reason": reason},
        )
    except Exception as _alert_exc:
        logger.warning("short dispatch failed alert error: %s", _alert_exc)


def _defer_slot_pacing_reason(slot_id: int, channel_id: int) -> str:
    """Devuelve el motivo de PACING/CUOTA si el slot está bloqueado AHORA.

    (fix ago 2026) Un dispatch de short que devuelve None sin motivo registrado
    suele estar bloqueado por un tope transitorio (cap duro 1/día en perfil
    strike, cap global, spam-block o cuota del proyecto agotada). En ese caso
    el slot NO debe cancelarse: la válvula de goteo lo reintentará cuando el
    bloqueo expire. Devuelve "" si no hay bloqueo de pacing (fallo real).

    Orden de precedencia: spam-block > cap duro diario > cap global > cuota >
    espaciado del mismo canal.
    """
    try:
        from database.db_extended import ExtendedDatabase
        _db_e = ExtendedDatabase()
        if _channel_shorts_spam_blocked(channel_id, _db_e):
            return "bloqueo de spam activo"
        if _channel_hard_daily_short_cap_reached(channel_id, _db_e):
            return "tope duro diario de shorts alcanzado"
        if _global_shorts_daily_cap_reached(_db_e):
            return "tope global diario de shorts alcanzado"
        # Espaciado del mismo canal: un bloqueo de minutos NO es un fallo del
        # short. Antes solo se consultaban caps/cuota, así que tras 2 intentos
        # se CANCELABA el slot aunque faltaran 249 s para poder subir (incident
        # nov 2026, canal4). El render ya está hecho: se difiere y se reintenta.
        try:
            short_type = "native"
            try:
                with _db_e._connect() as _conn:
                    _row = _conn.execute(
                        "SELECT short_type FROM shorts_planned_slots WHERE id = ?",
                        (slot_id,),
                    ).fetchone()
                if _row and _row["short_type"]:
                    short_type = str(_row["short_type"])
            except Exception:
                pass
            _sp_ok, _sp_wait = _channel_short_spacing_ok(channel_id, short_type, _db_e)
            if not _sp_ok:
                return f"espaciado mismo-canal ({_sp_wait}s)"
        except Exception:
            pass
        # Cuota del proyecto del canal (0 cuota, devuelve False sin excepción)
        try:
            slug = ""
            try:
                rows = _db_e._connect().execute(
                    "SELECT slug FROM channels WHERE id = ?", (channel_id,),
                ).fetchone()
                slug = rows["slug"] if rows else ""
            except Exception:
                slug = ""
            if slug and _youtube_quota_blocked(channel_slug=slug):
                return "cuota de YouTube agotada"
        except Exception:
            pass
    except Exception:
        pass
    return ""


# ── Standalone short generation ──────────────────────────────────

def _dispatch_standalone_short(channel_id: int, channel_slug: str,
                                slot_rank: int = 0, job_id: int = None,
                                target_upload_at: str = None,
                                generate_only: bool = False) -> int | None:
    """Generate (y encolar) un standalone Short con trending topic del nicho.

    Cola unificada (ago 2026): si ``generate_only=True`` (lo normal) el short
    se genera y queda con status='generated' en cola; la válvula de goteo lo
    despachará respetando los topes.

    Uses topic discovery (YouTube trending + LLM curation) to find
    high-CTR topics, then delegates to StandaloneShortsPipeline for
    script → TTS → media → render → (cola|upload).
    """
    import logging
    logger = logging.getLogger("autotube.standalone")

    try:
        from database.db_extended import ExtendedDatabase
        _db_s = ExtendedDatabase()
        # HARD per-channel daily cap (anti-strike): solo aplica si se va a SUBIR.
        # Con generate_only (cola) la generación no consume cap de subida; la
        # válvula gateará la subida. Sin generate_only (legacy inmediato) sí.
        if not generate_only and _channel_hard_daily_short_cap_reached(channel_id, _db_s):
            logger.info(
                "[standalone] %s: tope duro diario (%d/día) alcanzado — skip",
                channel_slug, _hard_daily_cap(channel_id, _db_s),
            )
            return None

        from pipeline.shorts_standalone import discover_standalone_topics, run_standalone_short

        # Discover 3 trending topics, pick the best one
        topics = discover_standalone_topics(channel_slug, count=3)
        if not topics:
            logger.warning("[standalone] No topics found for %s", channel_slug)
            return None

        # ── Anti-repetición (v58): descartar temas ya consumidos ──
        try:
            from config.config_bridge import get_channel_config as _gcc_s
            _cfg_s = _gcc_s(channel_slug)
            _kept_topics = []
            for _t in topics:
                _lbl = _t.get("tema") or _t.get("title") or ""
                _dup, _dl = _db_s.is_topic_consumed(channel_id, _lbl, config=_cfg_s)
                if _dup:
                    logger.info(
                        "[standalone] %s: tema ya consumido '%s' ≈ '%s' — descartado",
                        channel_slug, _lbl[:60], (_dl or "")[:60],
                    )
                    try:
                        _db_s.bump_system_counter("topic_dedup_rejected")
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                _kept_topics.append(_t)
            topics = _kept_topics
        except Exception as _td_exc:
            logger.warning("[standalone] topic-dedup check error (fail-open): %s", _td_exc)
        if not topics:
            logger.warning("[standalone] Todos los temas descubiertos ya están consumidos para %s", channel_slug)
            return None

        # ── Guardia semántica de nicho (canal2-5, fail-closed) ──
        try:
            from config.growth_experiment import is_participant as _is_p_sem_so
            if _is_p_sem_so(channel_slug):
                from pipeline.niche_semantic import evaluate_topic as _eval_sem_so
                _kept_sem = []
                for _t in topics:
                    _txt = f"{_t.get('title', '') or ''} {_t.get('tema', '') or ''}".strip()
                    _ev = _eval_sem_so(_db_s, channel_slug, _txt)
                    if _ev.get("applied") and not _ev.get("allowed"):
                        logger.info(
                            "[standalone] %s: tema fuera de nicho descartado '%s' (%s)",
                            channel_slug, _txt[:60], _ev.get("reason") or _ev.get("decision"),
                        )
                        continue
                    _t_copy = dict(_t)
                    if _ev.get("applied"):
                        _t_copy["_niche_meta"] = {
                            "decision": str(_ev.get("decision") or ""),
                            "fit": float(_ev.get("fit") or 0.0),
                            "stretch": 1 if (
                                _ev.get("allowed") and _ev.get("decision") == "stretch"
                            ) else 0,
                            "pilar": str(_ev.get("pilar") or ""),
                            "cohort": "experiment" if _ev.get("allowed") else "",
                        }
                    _kept_sem.append(_t_copy)
                topics = _kept_sem
        except Exception as _sem_so_exc:  # noqa: BLE001
            try:
                from config.growth_experiment import is_participant as _is_p_sem_so2
                if _is_p_sem_so2(channel_slug):
                    logger.warning(
                        "[standalone] %s: semantic niche guard error (fail-closed): %s",
                        channel_slug, _sem_so_exc,
                    )
                    topics = []
            except Exception:
                pass
        if not topics:
            logger.warning("[standalone] Sin temas on-niche para %s", channel_slug)
            return None

        def _classify_topic(candidate):
            from pipeline.content_safety import classify_topic_safety
            return classify_topic_safety(
                topic=candidate.get("title", "") or candidate.get("tema", ""),
                title=candidate.get("title", ""),
                script_texts=[candidate.get("description", ""), candidate.get("hook", "")],
            )

        rejected_reasons = []
        safe_topics = []
        for _candidate in topics:
            _verdict = _classify_topic(_candidate)
            if _verdict is not None and not _verdict.safe:
                rejected_reasons.append(_verdict.reason)
                continue
            safe_topics.append(_candidate)
        if rejected_reasons:
            logger.warning(
                "[standalone] %s: skipped %d unsafe topic(s): %s",
                channel_slug, len(rejected_reasons), "; ".join(rejected_reasons[:3]),
            )
        if not safe_topics:
            logger.warning("[standalone] No safe topics found for %s", channel_slug)
            return None

        # ── Fase 4: el standalone tiene elección editorial propia ──
        # Ordena los temas seguros por señal de tensión del canal. Sort estable:
        # si ningún tema tiene señal, se conserva el orden del descubrimiento.
        try:
            from config.config_bridge import get_channel_config as _gcc_rank
            from pipeline.editorial_policy import editorial_score as _ed_score
            _rank_cfg = _gcc_rank(channel_slug)
            safe_topics.sort(
                key=lambda t: _ed_score(
                    f"{t.get('title', '')} {t.get('tema', '')}", _rank_cfg),
                reverse=True,
            )
        except Exception as _rk_exc:  # noqa: BLE001
            logger.debug("[standalone] editorial ranking skipped: %s", _rk_exc)

        # Un tema puede fallar en guion/TTS/render; probar como máximo dos
        # temas seguros antes de rendir el slot. Antes se rendía al primero y
        # dos fallos seguidos disparaban standalone_short_failed sin causa útil.
        last_error = None
        for _idx, topic in enumerate(safe_topics[:2], start=1):
            logger.info(
                "[standalone] %s: running topic %d/%d '%s'",
                channel_slug, _idx, min(2, len(safe_topics)),
                topic.get("title", "?"),
            )
            try:
                short_id = run_standalone_short(
                    channel_slug=channel_slug,
                    topic=topic,
                    channel_id=channel_id,
                    job_id=job_id,
                    target_upload_at=target_upload_at,
                    generate_only=generate_only,
                    niche_meta=topic.get("_niche_meta"),
                )
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "[standalone] %s: tema %d falló (%s); probando siguiente",
                    channel_slug, _idx, last_error[:200],
                )
                continue
            if short_id:
                return short_id
            last_error = last_error or "run_standalone_short returned None"
            logger.warning(
                "[standalone] %s: tema %d no produjo short (%s); probando siguiente",
                channel_slug, _idx, last_error[:200],
            )

        logger.warning(
            "[standalone] %s: sin short tras %d tema(s) seguros; último motivo: %s",
            channel_slug, min(2, len(safe_topics)), (last_error or "desconocido")[:250],
        )
        return None

    except Exception as e:
        logger.error("[standalone] Dispatch failed for %s: %s", channel_slug, e)
        return None


# ── Native short generation ────────────────────────────────────

def _dispatch_native_short(channel_id: int, channel_slug: str,
                            slot_rank: int = 0, job_id: int = None,
                            target_upload_at: str = None,
                            generate_only: bool = False,
                            slot_id: int = None) -> int | None:
    """Generate and publish a native Short.

    Uses the existing native short generation pipeline (LLM script → TTS → render → upload).

    v10.3: If target_upload_at is provided, uploads as private + publishAt
    (scheduled publishing) instead of immediate public.

    vX (spam block): si ``generate_only=True`` se genera y renderiza el short
    pero NO se sube: queda con status='generated' (en cola) para despacharlo
    gradualmente cuando expire el bloqueo.

    Returns short_id or None on failure.
    """
    import json
    import random
    import re
    import subprocess
    import time
    import sqlite3
    from pathlib import Path
    from config.settings import DATABASE_PATH, LLM_MODEL, OUTPUT_DIR
    from config.config_bridge import get_channel_config

    ch_config = get_channel_config(channel_slug)
    hashtags = getattr(ch_config, "SHORTS_HASHTAGS", ["#Shorts"])
    niche = getattr(ch_config, "CANAL_NARRATIVE_STYLE", "documental")
    display_name = getattr(ch_config, "CANAL_DISPLAY_NAME", channel_slug)
    tagline = getattr(ch_config, "CANAL_TAGLINE", "")

    # 0. Fetch recent topics to avoid repetition
    from database.db_extended import ExtendedDatabase
    dbx = ExtendedDatabase(str(DATABASE_PATH))
    recent_topics = dbx.get_recent_short_topics(channel_id, limit=15)
    # v58: incluir TODO lo consumido por el canal (long-form + shorts) para que
    # el LLM no regenere temas ya tratados.
    try:
        _consumed_labels = dbx.get_consumed_topic_labels(channel_id, limit=60)
        if _consumed_labels:
            recent_topics = list(dict.fromkeys(_consumed_labels + list(recent_topics or [])))[:60]
    except Exception as _cl_exc:
        logger.debug("consumed-topics warning merge skipped: %s", _cl_exc)
    topic_warning = ""
    if recent_topics:
        topic_list = "\n".join(f'  - "{t}"' for t in recent_topics)
        topic_warning = (
            f"\n\n⚠️ IMPORTANTE: NO repitas NINGUNO de estos temas ya publicados recientemente "
            f"en este canal:\n{topic_list}\n\n"
            f"Elige un tema COMPLETAMENTE DIFERENTE y fresco. "
            f"Incluye en el JSON un campo \"tema\" con una frase corta (max 80 chars) que "
            f"identifique claramente de qué trata este Short.\n"
        )
    else:
        topic_warning = (
            f"\n\nIncluye en el JSON un campo \"tema\" con una frase corta (max 80 chars) "
            f"que identifique claramente de qué trata este Short.\n"
        )

    # 0a. Recent TITLES as negatives (fix ago 2026) — el guard de títulos compara
    #     TÍTULOS (overlap ≥ 60%), pero al LLM solo se le pasaban los TEMAS, así
    #     que regeneraba títulos casi idénticos y el slot reintentaba en bucle.
    #     Ahora se listan los títulos recientes con una regla explícita.
    recent_titles: list[str] = []
    try:
        recent_titles = (
            [t for _, t in _recent_short_titles(channel_id)]
            + [t for _, t in _recent_longform_titles(channel_id)]
        )
        # Dedup preservando orden + cap
        recent_titles = list(dict.fromkeys(t for t in recent_titles if t))[:15]
    except Exception:
        recent_titles = []
    title_warning = ""
    if recent_titles:
        title_warning = (
            "\n\n⚠️ TÍTULOS YA USADOS RECIENTEMENTE (NO los repitas):\n"
            + "\n".join(f'  - "{t[:80]}"' for t in recent_titles)
            + "\n\nRegla DURA: tu campo 'titulo' NO debe compartir más del 50% de "
              "palabras con NINGUNO de los títulos anteriores. Inventa un título y "
              "un ángulo NUEVOS (otro tema, otro gancho, otra perspectiva).\n"
        )
    else:
        title_warning = (
            "\n\nGenera un título ORIGINAL que no repita el patrón de títulos "
            "recientes del canal.\n"
        )

    # 0b. Extract visual theme context (v8) — run BEFORE script generation
    #      so the LLM can generate theme-aware search queries
    theme_context = None
    try:
        from pipeline.theme_extractor import ThemeExtractor
        theme_extractor = ThemeExtractor(config=ch_config)
        # Build a synthetic content text from the channel context and topic
        theme_content = (
            f"Short sobre: {niche}. Tagline: {tagline}."
        )
        theme_context = theme_extractor.extract(
            content_text=theme_content[:2000],
            channel_name=display_name,
            channel_theme=tagline,
            niche_keywords=getattr(ch_config, "NICHE_KEYWORDS_ENG", None),
        )
        if theme_context and theme_context.theme_keywords_en:
            logger.info(
                "Shorts theme extracted for %s: genre=%s keywords=%s",
                channel_slug, theme_context.genre, theme_context.theme_keywords_en,
            )
        else:
            theme_context = None
    except Exception as te:
        logger.debug("Shorts theme extraction skipped (non-fatal): %s", te)
        theme_context = None

    # ── Build theme context block for the LLM prompt (v8) ──────
    theme_block = ""
    if theme_context:
        tl = ["\nCONTEXTO TEMÁTICO DEL SHORT (ancla visual para las escenas):"]
        if theme_context.genre and theme_context.genre != "documental":
            tl.append(f"- Género: {theme_context.genre}")
        if theme_context.era and theme_context.era != "atemporal":
            tl.append(f"- Época: {theme_context.era}")
        if theme_context.primary_subject:
            tl.append(f"- Sujeto visual: {theme_context.primary_subject}")
        if theme_context.key_motifs:
            tl.append(f"- Motivos visuales: {', '.join(theme_context.key_motifs[:4])}")
        if theme_context.mood:
            tl.append(f"- Mood: {theme_context.mood}")
        if theme_context.forbidden_elements:
            tl.append(f"- ⛔ NUNCA incluir en search_query_en: {', '.join(theme_context.forbidden_elements)}")
        tl.append("\nUsa este contexto para generar search_query_en ancladas al MISMO mundo visual.")
        theme_block = "\n".join(tl) + "\n"

    # 1. Script via LLM — bucle anti-título-repetido (fix ago 2026)
    #    El guard de títulos rechaza overlaps ≥ 60% con títulos recientes. Antes
    #    eso descartaba TODO el script y el slot reintentaba desde cero con el
    #    mismo prompt (mismos títulos). Ahora se reintenta el LLM hasta 3 veces
    #    con feedback del conflicto ANTES de rendirse.
    from config.llm_client import create_llm_client
    from config.llm_helpers import llm_json_call
    from pipeline.shorts_tts import (
        validate_short_script, MIN_WORD_COUNT as _MIN_WORDS,
        voice_aware_word_budget,
        prosody_budget_params, trim_blocks_sentences,
    )

    # Presupuesto real (prosodia incluida) calculado ANTES del prompt: el LLM
    # debe pedir un guion que quepa. El prompt antiguo pedía 70-85 palabras pero
    # el modelo devolvía 150-250 y el código cortaba frases a mitad.
    _prosody_floor_pct, _avg_pause_ms = prosody_budget_params(ch_config)
    _base_rate = (getattr(ch_config, "TTS_STRATEGY", {}) or {}).get("rate_base", "0%")
    _prompt_blocks = 6
    _prompt_budget = voice_aware_word_budget(
        getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0),
        rate=_base_rate,
        block_count=_prompt_blocks,
        prosody_floor_pct=_prosody_floor_pct,
        avg_pause_ms=_avg_pause_ms,
    )
    # Margen para que un CTA (~7 palabras) aún quepa cuando se añade.
    _prompt_target = max(_MIN_WORDS, _prompt_budget - 5)

    client = create_llm_client(enable_thinking=False)

    MAX_SCRIPT_ATTEMPTS = 3
    conflict_feedback = ""
    script = None
    _semantic_meta: dict = {
        "decision": "", "fit": 0.0, "stretch": 0, "pilar": "", "cohort": "",
    }
    for _attempt in range(MAX_SCRIPT_ATTEMPTS):
        _is_last = (_attempt == MAX_SCRIPT_ATTEMPTS - 1)
        try:
            script = llm_json_call(
                client,
                max_retries=3,
                retry_delay=2.0,
                model=LLM_MODEL,
                messages=[{"role": "user", "content": (
                    f"Genera un Short viral en español de ~50-58 segundos. Presupuesto ESTRICTO: máximo {_prompt_target} palabras totales (mínimo {_MIN_WORDS}). "
                    f"Canal: {display_name} — {niche}. Tagline: {tagline}."
                    f"{topic_warning}"
                    f"{title_warning}"
                    f"{theme_block}"  # v8: visual theme context for query anchoring
                    f"{conflict_feedback}"
                    f"Usa entre 5 y 7 bloques: hook, [desarrollo1, desarrollo2, (desarrollo3 opcional)], climax, cierre. "
                    f"IMPORTANTE: cada bloque debe contener 1-2 FRASES COMPLETAS. NUNCA repartas una frase entre dos bloques. "
                    f"Hook y cierre: 1-2 frases. Reparte unas {max(8, _prompt_target // 6)} palabras por bloque. "
                    f"El total NO debe exceder {_prompt_target} palabras; si no cabe, acorta frases completas (no recortes palabras sueltas). "
                    f"Añade desarrollo3 SOLO si el tema lo justifica (mas variedad visual). "
                    f"PARA CADA BLOQUE genera 'search_query_en': 5-8 keywords EN INGLÉS para buscar "
                    f"imagenes y videos de stock que coincidan EXACTAMENTE con lo narrado en ese momento. "
                    f"Incluye tema + detalles visuales (iluminacion, tipo de plano, atmosfera, accion). "
                    f"NO uses espanol (las APIs de stock no lo entienden). "
                    f"Ademas genera 'theme_keywords_en': 5-8 keywords EN INGLES del tema visual GLOBAL "
                    f"del short para mantener coherencia entre escenas. "
                    f"Para CADA BLOQUE genera 'tono' (como debe sonar la narracion): una de "
                    f"(neutro|suspense|misterio|tension|revelacion|asombro|tristeza|esperanza|reflexion|enfasis|cierre). "
                    f"Devuelve SOLO JSON: "
                    f'{{"tema": "frase corta que identifica el tema (max 80 chars)", '
                    f'"titulo": "...", "hook_text": "frase de gancho 8-12 palabras", '
                    f'"theme_keywords_en": ["global", "theme", "keywords"], '
                    f'"bloques": [{{"tipo": "hook", "tono": "suspense", "texto": "1-2 frases", '
                    f'"search_query_en": "english keywords for stock search"}}, '
                    f'{{"tipo": "desarrollo1", "texto": "1-2 frases completas con contexto y detalle", '
                    f'"search_query_en": "english keywords"}}, '
                    f'{{"tipo": "desarrollo2", "texto": "1-2 frases completas con dato impactante especifico", '
                    f'"search_query_en": "english keywords"}}, '
                    f'{{"tipo": "desarrollo3", "texto": "1-2 frases completas con detalle adicional (opcional)", '
                    f'"search_query_en": "english keywords"}}, '
                    f'{{"tipo": "climax", "texto": "1-2 frases completas con la consecuencia o revelacion", '
                    f'"search_query_en": "english keywords"}}, '
                    f'{{"tipo": "cierre", "texto": "1-2 frases cierre + suscribete", '
                    f'"search_query_en": "english keywords"}}]}}. '
                    f"NADA MAS fuera del JSON. El array bloques debe tener entre 5 y 7 elementos."
                )}],
                temperature=0.9, max_tokens=1800,
            )
        except Exception as e:
            logger.error("Short script generation failed after retries for %s: %s", channel_slug, e)
            _native_fail(slot_id, job_id, f"script LLM error: {str(e)[:200]}")
            return None

        # 1a-bis. Type guard: llm_json_call may return a list (when the LLM
        # outputs a JSON array instead of an object), which would crash
        # validate_short_script below with "'list' has no attribute 'get'".
        if not isinstance(script, dict):
            if not _is_last:
                conflict_feedback = (
                    "❌ La respuesta anterior no era un objeto JSON válido. "
                    "Devuelve SOLO un objeto JSON con el schema indicado.\n"
                )
                continue
            logger.error("Short script generation returned unexpected type %s for %s",
                         type(script).__name__, channel_slug)
            _native_fail(slot_id, job_id, f"script LLM devolvió tipo inesperado: {type(script).__name__}")
            return None

        # 1b. Structural validation + prosody-aware budget enforcement.
        #     A large overshoot is regenerated; a small one is trimmed by
        #     COMPLETE SENTENCES. Words are never chopped mid-sentence.
        errors = validate_short_script(script)
        structural_errors = [
            e for e in errors
            if "too long" not in e and "too short" not in e
            and "words" not in e and "Blocks" not in e and "blocks" not in e
        ]
        if structural_errors:
            if not _is_last:
                conflict_feedback = (
                    f"❌ El script anterior no cumplía el schema: {structural_errors[:2]}. "
                    f"Regénéralo cumpliendo EXACTAMENTE el schema indicado.\n"
                )
                continue
            logger.error("Short script validation failed for %s: %s", channel_slug, structural_errors)
            _native_fail(slot_id, job_id, f"script inválido: {structural_errors[:3]}")
            return None

        bloques_for_trim = script.get("bloques", [])
        total_words = sum(len(b.get("texto", "").split()) for b in bloques_for_trim)

        if total_words > _prompt_budget:
            if total_words > int(_prompt_budget * 1.25) and not _is_last:
                conflict_feedback = (
                    f"❌ El script anterior tiene {total_words} palabras y el máximo es "
                    f"{_prompt_target}. Regénéralo COMPLETO con frases completas y sin "
                    f"pasar del presupuesto.\n"
                )
                logger.warning(
                    "[%s] Script too long (%d > %d) — regenerating (intento %d/%d)",
                    channel_slug, total_words, _prompt_budget,
                    _attempt + 1, MAX_SCRIPT_ATTEMPTS,
                )
                continue

            bloques_for_trim, _trim_report = trim_blocks_sentences(
                bloques_for_trim, max_words=_prompt_budget, allow_word_fallback=False,
            )
            script["bloques"] = bloques_for_trim
            total_words = sum(len(b.get("texto", "").split()) for b in bloques_for_trim)

            if _trim_report.get("needs_regeneration"):
                if not _is_last:
                    conflict_feedback = (
                        f"❌ No se pudo ajustar el guion sin partir frases "
                        f"(quedan {total_words} palabras; máximo {_prompt_target}). "
                        f"Genera uno más corto con frases completas.\n"
                    )
                    continue
                logger.error(
                    "[%s] Script still too long without cutting sentences: %d words",
                    channel_slug, total_words,
                )
                _native_fail(
                    slot_id, job_id,
                    f"guion demasiado largo sin partir frases ({total_words} palabras)",
                )
                return None

            logger.warning(
                "[%s] Script trimmed by complete sentences: %d → %d words "
                "(budget %d; %d sentence(s) removed, %d block(s) dropped)",
                channel_slug, _trim_report.get("initial_words", total_words), total_words,
                _prompt_budget, len(_trim_report.get("removed_sentences") or []),
                len(_trim_report.get("dropped_blocks") or []),
            )
            # Dropping desarrollo3 changes the block count; re-check structure.
            post_errors = [
                e for e in validate_short_script(script)
                if "too long" not in e and "words" not in e
            ]
            if post_errors:
                if not _is_last:
                    conflict_feedback = (
                        f"❌ El guion quedó inválido tras el recorte: {post_errors[:2]}. "
                        f"Regénéralo con 5-7 bloques y el presupuesto indicado.\n"
                    )
                    continue
                _native_fail(slot_id, job_id, f"script inválido tras recorte: {post_errors[:3]}")
                return None
        elif total_words < _MIN_WORDS:
            logger.warning(
                "[%s] Script has only %d words (< %d min) — proceeding anyway",
                channel_slug, total_words, _MIN_WORDS,
            )

        # ── Hard topic-dedup guard (v58): tema ya consumido → regenerar/fail ──
        # Registro compartido long-form + shorts por canal. Evita repetir la
        # misma temática aunque cambie el título (el guard de títulos no lo
        # detecta). Fail-open si el registry falla.
        _topic_candidate = (
            script.get("tema") or script.get("titulo")
            or script.get("title") or ""
        )[:200]
        if _topic_candidate:
            try:
                _topic_dup, _topic_dup_label = dbx.is_topic_consumed(
                    channel_id, _topic_candidate, config=ch_config
                )
            except Exception as _td_exc:
                logger.warning("[%s] topic-dedup check error (fail-open): %s", channel_slug, _td_exc)
                _topic_dup, _topic_dup_label = False, None
            if _topic_dup:
                if not _is_last:
                    conflict_feedback = (
                        f"\n\n❌ RECHAZADO: el tema '{_topic_candidate[:60]}' ya fue "
                        f"tratado antes (≈ '{(_topic_dup_label or '')[:60]}'). "
                        f"Elige un tema COMPLETAMENTE DIFERENTE.\n"
                    )
                    logger.warning(
                        "[%s] Topic already consumed (intento %d/%d): '%s' ≈ '%s' — regenerando",
                        channel_slug, _attempt + 1, MAX_SCRIPT_ATTEMPTS,
                        _topic_candidate[:60], (_topic_dup_label or "")[:60],
                    )
                    continue
                logger.warning(
                    "[%s] Topic already consumed: '%s' ≈ '%s' — rejecting slot",
                    channel_slug, _topic_candidate[:60], (_topic_dup_label or "")[:60],
                )
                _native_fail(slot_id, job_id, "tema ya consumido")
                return None

        # ── Hard spam filter: title similarity guard (dentro del bucle) ──
        # Near-duplicate titles across shorts AND long-form are a classic spam
        # signal. Si choca y quedan intentos → regenerar con feedback; si no,
        # rendirse (el slot reintentará en otro tick).
        _title_candidate = (script.get("titulo") or script.get("title") or "Short")[:100]
        _sim, _sim_what = _title_similar_to_recent(
            channel_id, _title_candidate, check_shorts=True, check_longform=True,
        )
        if _sim:
            if not _is_last:
                conflict_feedback = (
                    f"\n\n❌ RECHAZADO: tu título '{_title_candidate[:60]}' es demasiado "
                    f"parecido a {_sim_what} (ya publicado). Genera un script NUEVO "
                    f"con un tema y un título COMPLETAMENTE distintos (máx 50% "
                    f"palabras compartidas).\n"
                )
                logger.warning(
                    "[%s] Title similar (intento %d/%d): '%s' ~ %s — regenerando con feedback",
                    channel_slug, _attempt + 1, MAX_SCRIPT_ATTEMPTS,
                    _title_candidate[:60], _sim_what,
                )
                continue
            logger.warning(
                "[%s] Title too similar to recent %s: '%s' ~ '%s' — "
                "rejecting script, slot will retry with different content",
                channel_slug, _sim_what, _title_candidate[:60], _title_candidate[:60],
            )
            _native_fail(slot_id, job_id, f"título similar a {_sim_what} (tras {MAX_SCRIPT_ATTEMPTS} intentos)")
            return None

        # ── Hard content-safety filter (anti-strike, DENTRO del bucle) ──
        # Rechaza temas sensibles (menores, autolesión, claims médicos,
        # violencia gráfica, desinformación sanitaria) ANTES de gastar
        # TTS/render/upload. Igual que el guard de títulos: si quedan intentos
        # se REGENERA con feedback en vez de consumir los reintentos del slot y
        # acabar cancelándolo. Antes se evaluaba TRAS el bucle, así que cada
        # tema inseguro generaba un short_dispatch_failed (ruido + slot perdido).
        # Se conserva el comportamiento fail-open si el clasificador falla.
        _cs_topic = (script.get("tema") or "")[:200]
        _cs_title = (script.get("titulo") or script.get("title") or "")[:100]
        _cs_hook = (script.get("hook_text") or "")[:100]
        _cs_bloques = script.get("bloques", [])
        try:
            from pipeline.content_safety import classify_topic_safety
            _cs_textos = [b.get("texto", "") for b in _cs_bloques if isinstance(b, dict)]
            _safety = classify_topic_safety(
                topic=_cs_topic, title=_cs_title,
                script_texts=[_cs_hook] + _cs_textos,
                config=ch_config,
            )
        except Exception as _cs_exc:
            logger.warning("[%s] Content-safety filter error (fail-open): %s", channel_slug, _cs_exc)
            _safety = None
        if _safety is not None and not _safety.safe:
            if not _is_last:
                conflict_feedback = (
                    f"\n\n❌ RECHAZADO por seguridad: el tema '{_cs_topic[:60]}' "
                    f"({_safety.reason}) NO es publicable. Elige un tema "
                    f"COMPLETAMENTE DIFERENTE, sin menores, autolesión/suicidio, "
                    f"claims médicos de cura, violencia gráfica ni desinformación "
                    f"sanitaria.\n"
                )
                logger.warning(
                    "[%s] Contenido rechazado por seguridad (intento %d/%d): '%s' "
                    "— %s — regenerando con feedback",
                    channel_slug, _attempt + 1, MAX_SCRIPT_ATTEMPTS,
                    _cs_title[:60], _safety.reason,
                )
                continue
            logger.warning(
                "[%s] Contenido rechazado por filtro de seguridad: '%s' — %s "
                "(tras %d intentos)",
                channel_slug, _cs_title[:60], _safety.reason, MAX_SCRIPT_ATTEMPTS,
            )
            _native_fail(slot_id, job_id, f"contenido no seguro: {_safety.reason}")
            return None

        # ── Guardia semántica de nicho (canal2-5, fail-closed) ──
        # Se evalúa ANTES de gastar TTS/render. Rechazo → regenerar con
        # feedback si quedan intentos; si se agotan, el slot falla con motivo.
        _semantic_meta = {
            "decision": "", "fit": 0.0, "stretch": 0, "pilar": "", "cohort": "",
        }
        try:
            from config.growth_experiment import is_participant as _is_p_sem
            if _is_p_sem(channel_slug):
                from pipeline.niche_semantic import evaluate_topic as _eval_sem
                _sem_text = f"{_cs_topic} {_cs_title} {_cs_hook}".strip()
                _ev = _eval_sem(dbx, channel_slug, _sem_text)
                if _ev.get("applied"):
                    _sem_decision = str(_ev.get("decision") or "off_niche")
                    _semantic_meta = {
                        "decision": _sem_decision,
                        "fit": float(_ev.get("fit") or 0.0),
                        "stretch": 1 if (
                            _ev.get("allowed") and _sem_decision == "stretch"
                        ) else 0,
                        "pilar": str(_ev.get("pilar") or ""),
                        "cohort": "experiment" if _ev.get("allowed") else "",
                    }
                    if not _ev.get("allowed"):
                        if not _is_last:
                            conflict_feedback = (
                                f"\n\n❌ RECHAZADO por nicho: el tema "
                                f"'{_cs_topic[:60]}' no encaja con el nicho del "
                                f"canal ({_ev.get('reason') or _sem_decision}). "
                                "Elige un tema de los pilares editoriales del "
                                "canal, concreto y específico.\n"
                            )
                            logger.warning(
                                "[%s] Tema fuera de nicho (semántico, intento %d/%d): "
                                "'%s' (%s) — regenerando con feedback",
                                channel_slug, _attempt + 1, MAX_SCRIPT_ATTEMPTS,
                                _cs_title[:60], _ev.get("reason") or _sem_decision,
                            )
                            continue
                        logger.warning(
                            "[%s] Tema fuera de nicho (semántico): '%s' (%s)",
                            channel_slug, _cs_title[:60],
                            _ev.get("reason") or _sem_decision,
                        )
                        _native_fail(
                            slot_id, job_id,
                            f"tema fuera de nicho: {_ev.get('reason') or _sem_decision}",
                        )
                        return None
        except Exception as _sem_exc:  # noqa: BLE001
            try:
                from config.growth_experiment import is_participant as _is_p_sem2
                if _is_p_sem2(channel_slug):
                    if not _is_last:
                        conflict_feedback = (
                            "\n\n❌ RECHAZADO por nicho: no se pudo verificar el "
                            "tema contra el nicho del canal. Elige un tema de "
                            "los pilares editoriales del canal.\n"
                        )
                        continue
                    _native_fail(slot_id, job_id,
                                 "tema fuera de nicho: semantic_guard_error")
                    return None
            except Exception:
                pass
        break  # script válido, título sin conflicto y contenido seguro

    _update_short_job_progress(job_id, 10, "script")

    title = (script.get("titulo") or script.get("title") or "Short")[:100]
    hook_text = (script.get("hook_text") or "")[:100]
    bloques = script.get("bloques", [])
    topic = (script.get("tema") or "")[:200]  # store topic for dedup

    # Expressive prosody (slow per-tono rates + pauses) makes the real audio
    # slower than `rate_base`. Factor the slowest tono and average pause into
    # every pre-TTS budget so shorts are trimmed BEFORE synthesis instead of
    # failing the post-synthesis 58s check ("Short audio too long").
    _prosody_floor_pct, _avg_pause_ms = prosody_budget_params(ch_config)

    # 1c. Subscribe CTA (~40% of native shorts) — programmatic append
    has_subscribe_cta = False
    cta_variants = getattr(ch_config, "SHORTS_SUBSCRIBE_CTA_VARIANTS", [])
    if cta_variants and random.random() < 0.4:
        cta_text = random.choice(cta_variants)
        # ── Word budget guard: skip CTA if script is already long ──
        current_words = sum(len(b.get("texto", "").split()) for b in bloques)
        cta_words = len(cta_text.split())
        _base_rate = (getattr(ch_config, "TTS_STRATEGY", {}) or {}).get("rate_base", "0%")
        _cta_budget = voice_aware_word_budget(
            getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0),
            rate=_base_rate, block_count=len(bloques) + 1,
            prosody_floor_pct=_prosody_floor_pct, avg_pause_ms=_avg_pause_ms,
        )
        if current_words + cta_words > _cta_budget:
            logger.info(
                "[%s] Skipping subscribe CTA — script already %d words (+%d CTA would overflow)",
                channel_slug, current_words, cta_words,
            )
        else:
            bloques.append({
                "tipo": "subscribe_cta",
                "texto": cta_text,
                "search_query_en": "subscribe button youtube channel notification bell",
            })
            has_subscribe_cta = True
            logger.info("[%s] Added subscribe CTA to native short: '%s'", channel_slug, cta_text)

    # ── Pre-TTS safety: drop CTA first, then sentence-aware trim ──
    _tts_budget = voice_aware_word_budget(
        getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0),
        rate=_base_rate, block_count=len(bloques),
        prosody_floor_pct=_prosody_floor_pct, avg_pause_ms=_avg_pause_ms,
    )
    pre_tts_words = sum(len(b.get("texto", "").split()) for b in bloques)
    if pre_tts_words > _tts_budget and has_subscribe_cta:
        # The CTA is optional; drop it before touching the narrative.
        bloques = [b for b in bloques if b.get("tipo") != "subscribe_cta"]
        script["bloques"] = bloques
        has_subscribe_cta = False
        pre_tts_words = sum(len(b.get("texto", "").split()) for b in bloques)
        logger.warning(
            "[%s] Pre-TTS: dropped subscribe CTA to fit the %d-word budget",
            channel_slug, _tts_budget,
        )
    if pre_tts_words > _tts_budget:
        bloques, _pre_report = trim_blocks_sentences(
            bloques, max_words=_tts_budget, allow_word_fallback=False,
        )
        script["bloques"] = bloques
        new_total = sum(len(b.get("texto", "").split()) for b in bloques)
        if _pre_report.get("needs_regeneration") or new_total > _tts_budget:
            logger.error(
                "[%s] Pre-TTS: cannot fit %d words in %d without cutting sentences — aborting",
                channel_slug, new_total, _tts_budget,
            )
            _native_fail(
                slot_id, job_id,
                f"guion no cabe sin partir frases ({new_total} palabras, máximo {_tts_budget})",
            )
            return None
        logger.info(
            "[%s] Pre-TTS re-trim by complete sentences: %d → %d words (budget %d)",
            channel_slug, pre_tts_words, new_total, _tts_budget,
        )

    # 2. Segmented TTS
    output_dir = OUTPUT_DIR / "videos" / "shorts"
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    audio_path = output_dir / f"sched_audio_{channel_slug}_{ts}.mp3"
    srt_path = output_dir / f"sched_audio_{channel_slug}_{ts}.srt"

    from pipeline.shorts_tts import synthesize_shorts_blocks

    def _run_shorts_tts():
        tts_total = len(bloques)
        def _shorts_tts_progress(i_block: int, total: int):
            if total > 0:
                pct = 15 + int((i_block / total) * 8)
                _update_short_job_progress(job_id, pct, "tts")
        return synthesize_shorts_blocks(
            bloques=bloques,
            ch_config=ch_config,
            output_audio_path=audio_path,
            output_srt_path=srt_path,
            progress_cb=_shorts_tts_progress,
        )

    try:
        tts_result = _run_shorts_tts()
    except RuntimeError as e:
        # Post-synthesis length guard fired (the pre-TTS estimate was still
        # optimistic for this voice): trim ~20% harder and retry once before
        # failing the slot.  Mirrors the standalone-shorts retry behaviour.
        if "too long" in str(e).lower():
            _pre_retry_words = sum(len(b.get("texto", "").split()) for b in bloques)
            _retry_budget = max(_MIN_WORDS, int(_pre_retry_words * 0.80))
            logger.warning(
                "[%s] Short audio too long — re-trimming %d→%d words and retrying once: %s",
                channel_slug, _pre_retry_words, _retry_budget, e,
            )
            bloques, _retry_report = trim_blocks_sentences(
                bloques, max_words=_retry_budget, allow_word_fallback=False,
            )
            script["bloques"] = bloques
            if _retry_report.get("needs_regeneration"):
                logger.error(
                    "[%s] Cannot re-trim to %d words without cutting sentences — failing slot",
                    channel_slug, _retry_budget,
                )
                _native_fail(slot_id, job_id, "guion no cabe sin partir frases tras TTS")
                return None
            try:
                tts_result = _run_shorts_tts()
            except RuntimeError as e2:
                logger.error("Short TTS failed after re-trim for %s: %s", channel_slug, e2)
                _native_fail(slot_id, job_id, f"TTS falló: {str(e2)[:200]}")
                return None
        else:
            logger.error("Short TTS failed for %s: %s", channel_slug, e)
            _native_fail(slot_id, job_id, f"TTS falló: {str(e)[:200]}")
            return None
    audio_duration = tts_result["duration_sec"] + 1.5

    _update_short_job_progress(job_id, 25, "tts")

    # 2b. Compute scene_ranges from TTS timestamps (v9 — sub-scene splitting)
    #     Splits blocks longer than SCENE_DURATION_MAX (10s) into sub-scenes
    #     so each sub-scene gets its own distinct visual asset.  Mirrors the
    #     long-form pipeline logic in orchestrator.phase_media().
    from pipeline.video_editor import VideoEditor
    try:
        editor = VideoEditor(ch_config)
        scene_ranges = editor._compute_block_ranges(
            bloques, tts_result.get("timestamps", []),
            audio_duration=tts_result.get("duration_sec"),
        )
        logger.info(
            "[%s] Computed %d scene ranges from %d blocks (TTS=%.1fs)",
            channel_slug, len(scene_ranges), len(bloques),
            tts_result.get("duration_sec", 0),
        )
        # Add 'duracion_sec' for fetch_short_assets_exhaustive compatibility
        for sr in scene_ranges:
            sr["duracion_sec"] = sr.get("duration", 5.0)
        # Guard against timestamps whose units do not match the real audio:
        # if the ranges sum to far more than the TTS audio, discard them and
        # let the renderer use its uniform split (root cause of 900-2400 s
        # "shorts" detected in oct 2026).
        from pipeline.shorts_media import sanitize_short_scene_ranges
        scene_ranges = sanitize_short_scene_ranges(
            scene_ranges, tts_result.get("duration_sec", 0),
            max_duration_sec=getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0),
        )
    except Exception as e:
        logger.warning(
            "[%s] Scene range computation failed — falling back to raw blocks: %s",
            channel_slug, e,
        )
        scene_ranges = None

    # 3. Fetch assets exhaustively (v2) — one distinct asset per scene
    #    (uses scene_ranges when available so sub-scenes each get their own asset).
    #    50-60% video mix, cross-short dedup, query pool with variations
    from pipeline.shorts_media import (
        fetch_short_assets_exhaustive, render_short_hybrid,
        has_sufficient_visual_assets,
        flush_short_asset_history,
        validate_short_render,
    )
    theme_kw = script.get("theme_keywords_en", [])

    # Use scene_ranges as fetch list if available (one asset per sub-scene),
    # otherwise fall back to raw bloques.
    fetch_list = scene_ranges if scene_ranges else bloques

    asset_items = []
    try:
        media_total = len(fetch_list)
        def _shorts_media_progress(i_fetch: int, total: int):
            if total > 0:
                pct = 26 + int((i_fetch / total) * 22)
                _update_short_job_progress(job_id, pct, "media")
        asset_items = fetch_short_assets_exhaustive(
            fetch_list, ch_config, theme_kw,
            theme_ctx=theme_context,  # v8: pass full ThemeContext
            channel_id=channel_id, channel_slug=channel_slug,
            progress_cb=_shorts_media_progress,
        )
        logger.info("Fetched %d assets for Short (fetch_list=%d)",
                    len(asset_items), len(fetch_list))
    except Exception as e:
        logger.warning("Exhaustive asset fetch failed (will use solid bg): %s", e)

    _update_short_job_progress(job_id, 50, "media")

    # 3b. Align assets with scene_ranges for the renderer.
    #     Pass the FULL lists (including None entries) so the renderer can
    #     insert solid-bg filler segments where assets failed — this keeps
    #     the xfade timeline contiguous and offsets cumulative.
    if scene_ranges and len(scene_ranges) == len(asset_items):
        render_assets = asset_items
        render_ranges = scene_ranges
        valid_count = sum(1 for a in asset_items if a is not None)
        logger.info(
            "[%s] %d valid assets + %d filler (from %d scene_ranges)",
            channel_slug, valid_count, len(scene_ranges) - valid_count,
            len(scene_ranges),
        )
    else:
        render_assets = asset_items
        render_ranges = None

    # ── Anti-strike: rechazar renders degradados (solid bg = AI-spam) ──
    # Si no hay assets reales, o la fracción de escenas con visual real es muy
    # baja, NO subir: el resultado sería fondo liso + TTS + subtítulos, que es
    # exactamente la firma que YouTube elimina a los ~20 s. Se devuelve None
    # para que el slot reintente con otra ventana de RAM/assets.
    _valid_assets_total = sum(1 for a in asset_items if a is not None)
    _asset_positions = len(asset_items) if asset_items else 0
    _degraded = not has_sufficient_visual_assets(asset_items, SHORTS_MIN_VALID_ASSET_RATIO)
    if _degraded:
        logger.warning(
            "[%s] Short render DEGRADADO (%d/%d assets reales) — rechazado para no "
            "subir solid-bg (riesgo de strike IA). Slot reintentará.",
            channel_slug, _valid_assets_total, _asset_positions,
        )
        _native_fail(
            slot_id, job_id,
            f"render degradado ({_valid_assets_total}/{_asset_positions} assets reales)",
        )
        return None

    # 4. Render hybrid (video + Ken Burns images + xfade)
    video_path = output_dir / f"sched_short_{channel_slug}_{ts}.mp4"

    color_palette = getattr(ch_config, "COLOR_PALETTE", {})
    def _to_hex(c):
        if isinstance(c, (tuple, list)) and len(c) == 3:
            return f"{int(c[0]):02x}{int(c[1]):02x}{int(c[2]):02x}"
        return str(c).lstrip("#").replace("#", "")
    bg_color = _to_hex(color_palette.get("text_shadow", (10, 10, 26)))

    _short_max_duration = getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0)
    try:
        def _shorts_render_progress(pct: int, phase: str, msg: str):
            _update_short_job_progress(job_id, pct, phase)
        render_short_hybrid(
            asset_items=render_assets,
            audio_path=audio_path,
            output_path=video_path,
            audio_duration=audio_duration,
            bg_color_hex=bg_color,
            srt_path=srt_path if srt_path.exists() else None,
            scene_ranges=render_ranges,
            progress_cb=_shorts_render_progress,
            max_duration_sec=_short_max_duration,
        )
    except Exception as e:
        # Anti-strike: NUNCA subir un render degradado a fondo sólido. Si el
        # render híbrido falla (ffmpeg timeout bajo presión de RAM, etc.), se
        # rechaza y el slot reintenta, en vez de subir solid-bg (AI-spam).
        logger.warning(
            "Hybrid render failed for %s — rejecting slot (no solid-bg upload): %s",
            channel_slug, e,
        )
        _native_fail(slot_id, job_id, f"render híbrido falló: {str(e)[:200]}")
        return None

    if not video_path.exists():
        logger.error("Render produced no output file for %s", channel_slug)
        _native_fail(slot_id, job_id, "render no produjo archivo de salida")
        return None

    # ── Measured duration for the DB + explicit re-check (oct 2026) ──
    # The renderer already validates, but we need the measured audio duration
    # to persist `shorts.duration` (it was always NULL, hiding long artifacts).
    try:
        render_meta = validate_short_render(
            video_path, max_duration_sec=_short_max_duration,
            expected_duration_sec=tts_result.get("duration_sec"),
        )
    except Exception as e:
        logger.error(
            "[%s] Render rejected by duration/format gate: %s", channel_slug, e,
        )
        _native_fail(slot_id, job_id, f"render inválido: {str(e)[:200]}")
        return None

    # Copy the ASR marker from the TTS audio to the rendered video sidecar so
    # the upload gate can validate this exact artifact.
    try:
        from pipeline.narration_verify import link_marker_to_video
        if not link_marker_to_video(audio_path, video_path):
            logger.error(
                "[%s] Rendered short has no valid narration marker — upload will "
                "be held", channel_slug,
            )
    except Exception as _mk_exc:
        logger.warning("[%s] Could not link narration marker: %s", channel_slug, _mk_exc)

    _update_short_job_progress(job_id, 75, "render")

    # ── Fase de job: render completado (base del lead time por canal) ──
    try:
        from datetime import datetime as _dt_log, timezone as _tz_log
        dbx.update_job(
            job_id,
            render_finished_at=_dt_log.now(_tz_log.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as _rf_exc:
        logger.debug("[%s] render_finished_at stamp failed: %s", channel_slug, _rf_exc)

    # ── vX: generate_only — dejar el short en cola (sin subir) ──
    # Durante un bloqueo por spam se genera el native y queda status='generated';
    # la subida la hará _upload_queued_native_shorts al expirar el bloqueo.
    if generate_only:
        try:
            conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
            cursor = conn.execute(
                """INSERT INTO shorts
                   (channel_id, type, title, hook_title, hook_text, topic,
                    duration, status, file_path, has_subscribe_cta)
                   VALUES (?, 'native', ?, ?, ?, ?, ?, 'generated', ?, ?)""",
                (channel_id, title, title[:60], hook_text, topic,
                 render_meta["duration_sec"], str(video_path),
                 int(has_subscribe_cta)),
            )
            short_id = cursor.lastrowid
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error("[%s] Failed to register generated native short: %s", channel_slug, e)
            _native_fail(slot_id, job_id, f"registro de short generado falló: {str(e)[:200]}")
            return None
        _persist_short_niche_meta(short_id, _semantic_meta)
        # Record assets in short_asset_history for cross-short dedup
        if asset_items:
            try:
                flush_short_asset_history(short_id, channel_id, asset_items)
            except Exception as e:
                logger.warning("[%s] Failed to flush short asset history: %s", channel_slug, e)
        # ── Anti-repetición (v58): marcar tema consumido (compartido long+short) ──
        try:
            dbx.mark_topic_consumed(
                channel_id, (topic or title), "native_short", short_id
            )
        except Exception as e:
            logger.warning("[%s] mark_topic_consumed (native) failed: %s", channel_slug, e)
        _update_short_job_progress(job_id, 100, "generated")
        logger.info(
            "[%s] Native Short GENERADO y en cola (status=generated): %s",
            channel_slug, title[:40],
        )
        return short_id

    # ── 4b. Esperar la franja pública ────────────────────────────────
    # El render puede terminar ANTES del target (lead estimado de más). La
    # subida es pública e inmediata, así que hay que esperar aquí: sin esta
    # espera, todos los shorts del día se publicaban en cuanto terminaba el
    # primer render (bug de distribución de franjas).
    _publish_target = target_upload_at
    if not _publish_target and slot_id:
        try:
            with dbx._connect() as _conn:
                _row = _conn.execute(
                    """SELECT target_publish_at, target_upload_at
                         FROM shorts_planned_slots WHERE id = ?""",
                    (slot_id,),
                ).fetchone()
            if _row:
                _publish_target = (_row["target_publish_at"]
                                   or _row["target_upload_at"])
        except Exception as _t_exc:
            logger.debug("[%s] publish target lookup failed: %s",
                         channel_slug, _t_exc)
    if _publish_target:
        try:
            _wait_until_publish_target(_publish_target, slot_id=slot_id)
        except _PublishTargetTooEarly as _wait_exc:
            # Planning condition (dispatched far too early), not a system
            # failure: reprogram the slot instead of failing the short with a
            # critical alert.
            _native_defer_to_target(
                slot_id, job_id, _publish_target,
                f"franja no alcanzable: {str(_wait_exc)[:200]}",
            )
            return None
        except RuntimeError as _wait_exc:
            logger.error("[%s] No se publica el short fuera de su franja: %s",
                         channel_slug, _wait_exc)
            _native_fail(slot_id, job_id, f"franja no alcanzable: {str(_wait_exc)[:200]}")
            return None

    # 5. Upload
    from pipeline.youtube_uploader import YouTubeUploader
    from api.services.egress_client import is_egress_managed
    uploader = YouTubeUploader(account_name=channel_slug, channel_slug=channel_slug)
    if not is_egress_managed(channel_slug):
        if not uploader.authenticate():
            logger.error("YouTube auth failed for %s", channel_slug)
            _native_fail(slot_id, job_id, "autenticación YouTube falló")
            return None

    # Cross-promotion
    from pipeline.shorts_cross_promote import (
        get_best_longform_link, build_short_description, run_post_publish_promotion,
        should_cross_promote,
    )
    longform_url = None
    if getattr(ch_config, "SHORTS_DESCRIPTION_LINK_ENABLED", True):
        longform_url = get_best_longform_link(channel_id)

    channel_url = getattr(ch_config, "YOUTUBE_CHANNEL_URL", "")
    description = build_short_description(
        hook_text=hook_text,
        hashtags=hashtags,
        longform_url=longform_url,
        channel_url=channel_url,
    )
    _update_short_job_progress(job_id, 90, "upload")

    # ── Gate final (el render puede haber durado decenas de minutos) ──
    _gate_ok_up, _gate_reason_up = _planned_native_gate(
        channel_id, channel_slug, dbx, for_upload=True,
        allow_same_franja=_intentional_franja_duplicate(slot_id, dbx),
    )
    if not _gate_ok_up:
        logger.info(
            "[%s] Native short rendered but upload blocked by gate: %s — "
            "slot will be deferred/replanned",
            channel_slug, _gate_reason_up,
        )
        _native_fail(slot_id, job_id, f"subida bloqueada tras render: {_gate_reason_up}")
        return None
    if _youtube_quota_blocked(db=dbx, channel_slug=channel_slug):
        from pipeline.youtube_uploader import QuotaExhaustedError
        raise QuotaExhaustedError("YouTube quota exhausted before native short upload")

    from datetime import datetime as _dt_up, timezone as _tz_up
    _upload_started = _dt_up.now(_tz_up.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        dbx.update_job(job_id, upload_started_at=_upload_started)
    except Exception:
        pass

    # A planned short publishes immediately once rendered. Its public time is
    # guaranteed by starting the atomic job at ``target_publish_at - lead``;
    # there is no second upload queue and no publishAt.
    privacy_mode = "public"
    publish_at = None

    _narration_ok, _narration_reason = _short_narration_integrity_gate(video_path)
    if not _narration_ok:
        logger.error(
            "[%s] Native short held before upload: %s", channel_slug, _narration_reason,
        )
        _native_fail(slot_id, job_id, _narration_reason)
        return None

    try:
        with _short_upload_file_lock(channel_id):
            result = uploader.upload(
                video_path=video_path,
                title=title[:100],
                description=description[:5000],
                tags=hashtags[:60],
                category_id=getattr(ch_config, "YT_CATEGORY_ID", "24"),
                privacy=privacy_mode,
                publish_at=publish_at,
                content_type="short",
            )
    except TimeoutError as _lock_exc:
        logger.warning("[%s] Upload lock timeout: %s", channel_slug, _lock_exc)
        _native_fail(slot_id, job_id, "upload lock timeout (otra subida en curso)")
        return None

    try:
        dbx.update_job(
            job_id,
            upload_finished_at=_dt_up.now(_tz_up.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception:
        pass

    yt_id = result.get("video_id")
    if not yt_id:
        logger.error("Upload failed for %s: no video ID", channel_slug)
        _native_fail(slot_id, job_id, "subida falló: sin video ID")
        return None

    # 6. Register in DB
    # Estado de publicación real (v48): si la subida fue PRIVADA con publishAt
    # futuro, el short AÚN no está público → status='scheduled'. El reconciliador
    # (0 cuota, RSS/yt-dlp) lo flipeará a 'published' cuando confirme que YouTube
    # lo hizo público. published_at SIEMPRE = hora de subida (los caps anti-spam
    # cuentan subidas por date(published_at); nunca debe quedar NULL si hay
    # youtube_id). actual_published_at se fija cuando el reconciliador confirma.
    sched_iso = publish_at  # str ISO o None
    canonical_status = 'scheduled' if sched_iso else 'published'
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    cursor = conn.execute(
        _NATIVE_SHORT_INSERT_SQL,
        _native_short_insert_params(
            channel_id=channel_id, title=title, hook_text=hook_text,
            topic=topic, duration_sec=render_meta["duration_sec"],
            status=canonical_status, video_path=video_path, yt_id=yt_id,
            url=result.get("url", ""), sched_iso=sched_iso,
            has_subscribe_cta=has_subscribe_cta,
        ),
    )
    short_id = cursor.lastrowid
    conn.commit()
    conn.close()
    _persist_short_niche_meta(short_id, _semantic_meta)

    # 6b. Record assets in short_asset_history for cross-short dedup
    if asset_items:
        try:
            flush_short_asset_history(short_id, channel_id, asset_items)
        except Exception as e:
            logger.warning("[%s] Failed to flush short asset history: %s", channel_slug, e)

    # ── Anti-repetición (v58): marcar tema consumido (compartido long+short) ──
    try:
        dbx.mark_topic_consumed(
            channel_id, (topic or title), "native_short", short_id
        )
    except Exception as e:
        logger.warning("[%s] mark_topic_consumed (native published) failed: %s", channel_slug, e)

    # Auto-mark altered content (IA) via browser
    try:
        if getattr(ch_config, "AUTO_MARK_ALTERED_CONTENT", False):
            from pipeline.youtube_browser import get_account_for_channel
            account = get_account_for_channel(channel_slug)
            if account:
                import threading
                threading.Thread(
                    target=_auto_mark_ia_for_short,
                    args=(yt_id, channel_slug, account, short_id),
                    daemon=True
                ).start()
    except Exception as e:
        logger.warning("[%s] Failed to trigger auto-mark IA for short: %s", channel_slug, e)

    # Post-publish cross-promotion
    run_post_publish_promotion(
        channel_slug=channel_slug,
        short_yt_id=yt_id,
        channel_id=channel_id,
        source_yt_id=longform_url.split("v=")[-1] if longform_url else None,
        channel_config=ch_config,
    )

    logger.info("Scheduled native Short published: %s → %s", title[:40], result.get("url", ""))
    return short_id


# ── Cola unificada de shorts generados (válvula de goteo) ────────
# Todos los tipos de shorts (native, standalone, clip pre-renderizado) pasan
# por la cola: se generan con status='generated'/'ready' SIN subir, y esta
# válvula los despacha gradualmente cumpliendo TODOS los topes (cuota por
# proyecto, tope duro por canal, tope global diario, cooldown, caps de
# planning) y respetando la hora pico del slot planificado (private+publishAt).

def _short_narration_integrity_gate(video_path) -> tuple[bool, str]:
    """Fail-closed gate: a short needs a valid ASR narration marker.

    The marker is written by ``pipeline.narration_verify`` after transcribing
    the TTS audio and comparing it with the script.  Old inventory without a
    marker must be verified by ``scripts/verify_narration_inventory.py``.
    """
    from pipeline import narration_verify as nv
    if not nv.upload_gate_enabled():
        return True, ""
    if nv.has_valid_video_marker(video_path):
        return True, ""
    return False, "narración sin verificación ASR"


def _upload_queued_short(short_record: dict, db=None, force_immediate: bool = False) -> bool:
    """Sube UN short en cola y lo marca publicado. Único punto de subida de cola.

    Maneja native/standalone (status='generated') y clip (status='ready').
    Devuelve True si se subió. False (sin error) si un gate lo mantiene en cola.

    force_immediate=True → acción manual del operador: salta cuota, tope duro,
    tope global y espaciado, y fuerza la subida pública inmediata en el uploader.
    """
    from pathlib import Path
    from config.config_bridge import get_channel_config
    from pipeline.youtube_uploader import YouTubeUploader

    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    short_id = int(short_record["id"])
    channel_id = int(short_record["channel_id"])
    short_type = short_record.get("type", "native")
    if short_type != "native":
        logger.warning(
            "Queued short #%s rejected: only native shorts may be uploaded (type=%s)",
            short_record.get("id"), short_type,
        )
        return False
    if not short_type_allowed(short_type):
        logger.warning(
            "Queued short #%d: type=%s is disabled — refusing upload",
            short_id, short_type,
        )
        try:
            with db._connect() as conn:
                conn.execute(
                    "UPDATE shorts SET status='cancelled', "
                    "error_message=? WHERE id=?",
                    (f"short type disabled: {short_type}", short_id),
                )
                conn.commit()
        except Exception:
            pass
        return False
    ch = db.get_channel(channel_id)
    if not ch:
        logger.error("Queued short #%d: canal %d no encontrado", short_id, channel_id)
        return False
    slug = ch["slug"]

    # ── Franja planificada: nunca publicar antes de tiempo ni drenar backlog
    # con target vencido (se replanifica). La subida manual forzada es la única
    # excepción explícita del operador.
    _target_raw = (short_record.get("target_publish_at")
                   or short_record.get("target_upload_at"))
    if not _target_raw:
        # Callers that list the queue without joining slots (p. ej. el endpoint
        # manual) deben respetar igualmente la franja: se resuelve desde el slot.
        try:
            with db._connect() as _tconn:
                _trow = _tconn.execute(
                    """SELECT target_publish_at, target_upload_at
                         FROM shorts_planned_slots
                        WHERE short_id = ? ORDER BY id DESC LIMIT 1""",
                    (short_id,),
                ).fetchone()
            if _trow:
                _target_raw = (_trow["target_publish_at"]
                               or _trow["target_upload_at"])
        except Exception:
            pass
    if not force_immediate:
        _now_utc = datetime.now(UTC)
        _target_dt = parse_utc(_target_raw) if _target_raw else None
        if _target_dt is None:
            logger.info(
                "[%s] Queued short #%d sin franja planificada — se mantiene en cola "
                "(no se publica a ciegas)", slug, short_id,
            )
            return False
        if _target_dt > _now_utc + timedelta(minutes=1):
            logger.debug(
                "[%s] Queued short #%d retenido: su franja %s aún no llegó",
                slug, short_id, _target_dt.strftime("%Y-%m-%d %H:%M"),
            )
            return False
        if _publish_target_is_stale(_target_raw, grace_minutes=15, now=_now_utc):
            logger.info(
                "[%s] Queued short #%d con franja vencida (%s) — se replanifica "
                "a la próxima franja en vez de publicarse en ráfaga",
                slug, short_id, _target_dt.strftime("%Y-%m-%d %H:%M"),
            )
            return False

    file_path = short_record.get("file_path", "")
    if not file_path or not Path(file_path).exists():
        logger.warning("Queued short #%d: archivo no existe (%s) — marcando error", short_id, file_path)
        try:
            with db._connect() as conn:
                conn.execute(
                    "UPDATE shorts SET status='error', error_message='archivo no encontrado' WHERE id=?",
                    (short_id,),
                )
                conn.commit()
        except Exception:
            pass
        return False

    ch_config = get_channel_config(slug)

    # ── Gate ASR de narración (nov 2026) ──
    _narration_ok, _narration_reason = _short_narration_integrity_gate(file_path)
    if not _narration_ok:
        logger.error(
            "[%s] Queued short #%d held: %s", slug, short_id, _narration_reason,
        )
        # Sacar de la cola: reintentarlo en cada tick sólo consumía el turno de
        # la válvula (head-of-line) y proclamaba la misma alerta eternamente.
        # `held` queda fuera de get_queued_shorts; verify_narration_inventory
        # lo vuelve a 'generated' si un marcador válido aparece.
        try:
            with db._connect() as conn:
                cur = conn.execute(
                    "UPDATE shorts SET status='held', error_message=?, "
                    "updated_at=datetime('now') "
                    "WHERE id=? AND status='generated'",
                    (f"narración sin verificación ASR ({_narration_reason})"[:200], short_id),
                )
                conn.commit()
                _just_held = cur.rowcount > 0
        except Exception:
            _just_held = False
        if _just_held:
            try:
                from api.services.lifecycle_monitor import emit_alert
                emit_alert(
                    db, entity_type="short", entity_id=short_id,
                    channel_id=channel_id, alert_type="narration_unverified",
                    severity="critical",
                    title=f"Short sin verificar — {slug}",
                    message="Short en cola sin marcador ASR; retenido (status=held)",
                    metadata={"file_path": str(file_path)},
                )
            except Exception:
                pass
        return False

    # ── Gate de duración/formato antes de subir (oct 2026) ──
    # Cubre renders creados antes de este fix (p. ej. 1080x1920 con 991 s de
    # vídeo y 42 s de audio) y cualquier ruta futura que omita la validación
    # post-render. Un archivo inválido NUNCA llega a YouTube: se marca failed.
    try:
        from pipeline.shorts_media import validate_short_render
        _render_meta = validate_short_render(
            file_path,
            max_duration_sec=getattr(ch_config, "SHORTS_MAX_DURATION_SEC", 58.0),
        )
    except Exception as exc:
        _reason = f"render inválido rechazado antes de subir: {str(exc)[:250]}"
        logger.error("[%s] Queued short #%d %s", slug, short_id, _reason)
        try:
            with db._connect() as conn:
                conn.execute(
                    "UPDATE shorts SET status='failed', error_message=? WHERE id=?",
                    (_reason, short_id),
                )
                conn.commit()
        except Exception as db_exc:
            logger.warning("[%s] No se pudo marcar short #%d como failed: %s",
                           slug, short_id, db_exc)
        try:
            from api.services.lifecycle_monitor import create_alert
            create_alert(
                db,
                entity_type="short", entity_id=short_id, channel_id=channel_id,
                alert_type="short_render_invalid",
                severity="critical",
                title="Short con render inválido bloqueado antes de subir",
                message=_reason,
                metadata={"short_id": short_id, "file_path": file_path},
            )
        except Exception as alert_exc:
            logger.warning("[%s] Alerta de render inválido falló: %s", slug, alert_exc)
        return False

    hashtags = getattr(ch_config, "SHORTS_HASHTAGS", ["#Shorts"])
    source_video_id = short_record.get("source_video_id")

    # Rebuild description (long-form link opcional; para clips, el de su fuente)
    longform_url = None
    try:
        from pipeline.shorts_cross_promote import (
            build_short_description, get_best_longform_link, should_cross_promote,
        )
        if getattr(ch_config, "SHORTS_DESCRIPTION_LINK_ENABLED", True):
            longform_url = get_best_longform_link(
                channel_id, source_video_id=source_video_id,
            )
        channel_url = getattr(ch_config, "YOUTUBE_CHANNEL_URL", "")
        description = build_short_description(
            hook_text=(short_record.get("hook_text") or "")[:100],
            hashtags=hashtags,
            longform_url=longform_url,
            channel_url=channel_url,
        )
    except Exception as exc:
        logger.warning("Queued short #%d: descripción falló (usa hashtags): %s", short_id, exc)
        description = "\n\n".join(hashtags)

    # Quota guard (proyecto del canal) — omitido en subida manual forzada.
    if not force_immediate and _youtube_quota_blocked(channel_slug=slug):
        logger.info("[%s] Queued short upload skipped: cuota bloqueada", slug)
        return False

    # HARD per-channel daily cap (anti-strike): no subir si ya se subió hoy.
    if not force_immediate and _channel_hard_daily_short_cap_reached(channel_id, db):
        logger.info(
            "[%s] Queued short #%d skipped: tope duro diario (%d/día) — se mantiene en cola",
            slug, short_id, _hard_daily_cap(channel_id, db),
        )
        return False

    # Tope GLOBAL diario (anti-spam): todos los canales sumados.
    if not force_immediate and _global_shorts_daily_cap_reached(db):
        logger.info(
            "Queued short #%d (%s) skipped: tope global diario (%d/día) alcanzado — en cola",
            short_id, slug, _global_shorts_daily_cap(),
        )
        return False

    # ── Choke-point gate de espaciado del MISMO canal (UTC) ──
    # Garantiza que ningún llamador (válvula, endpoint manual
    # /shorts-queue/upload/{id}, retries) pueda subir dos shorts del mismo
    # canal muy seguidos. El upload_spacing global solo cubre CANALES DISTINTOS;
    # el mismo canal lo gobierna esta regla. Devolvemos False (queda en cola),
    # nunca borramos. La subida manual forzada lo salta.
    if not force_immediate:
        try:
            _sp_ok, _sp_wait = _channel_short_spacing_ok(channel_id, short_type, db)
            if not _sp_ok:
                logger.info(
                    "[%s] Queued short #%d retenido por espaciado mismo-canal "
                    "(espera ~%ds) — se mantiene en cola",
                    slug, short_id, _sp_wait,
                )
                return False
        except Exception as exc:
            logger.debug("[%s] spacing gate skipped (fail-open): %s", slug, exc)

    # ── Seriálizamos la subida del MISMO canal (anti-race) ──
    # Tomamos el lock del canal ANTES del upload y lo mantenemos hasta escribir
    # published_at, para que ninguna segunda invocación (endpoint manual o una
    # pasada de la válvula recién liberada) pueda solaparse y agrupar shorts.
    # Canales distintos usan locks distintos → siguen subiendo en paralelo.
    # La subida manual forzada espera el lock (bloqueante con timeout) en vez de
    # rechazar, para que el clic nunca quede "sin hacer nada".
    _clk = _channel_upload_lock(channel_id)
    if force_immediate:
        _got_lock = _clk.acquire(timeout=300)
    else:
        _got_lock = _clk.acquire(blocking=False)
    if not _got_lock:
        logger.info(
            "[%s] Queued short #%d retenido: ya hay una subida en curso en este canal",
            slug, short_id,
        )
        return False
    try:
        # Re-check de espaciado YA con el lock del canal adquirido (cierra la
        # ventana TOCTOU: ambas invocaciones pudieron pasar el gate de arriba
        # antes de que ninguna escribiera published_at).
        if not force_immediate:
            try:
                _sp_ok2, _sp_wait2 = _channel_short_spacing_ok(channel_id, short_type, db)
                if not _sp_ok2:
                    logger.info(
                        "[%s] Queued short #%d retenido por espaciado mismo-canal "
                        "(re-check, espera ~%ds)",
                        slug, short_id, _sp_wait2,
                    )
                    return False
            except Exception as exc2:
                logger.debug("[%s] spacing re-check skipped (fail-open): %s", slug, exc2)

        # Re-check de franja con el lock adquirido: si mientras se esperaban
        # los gates el target quedó vencido, se replanifica (no se publica).
        if not force_immediate and _publish_target_is_stale(
                _target_raw, grace_minutes=15):
            logger.info(
                "[%s] Queued short #%d: franja vencida durante la espera — "
                "se replanifica", slug, short_id,
            )
            return False

        from api.services.egress_client import is_egress_managed
        uploader = YouTubeUploader(account_name=slug, channel_slug=slug)
        if not is_egress_managed(slug):
            if not uploader.authenticate():
                logger.error("[%s] YouTube auth failed (queued short #%d)", slug, short_id)
                return False

        title = (short_record.get("title") or short_record.get("hook_title") or "Short")[:100]
        # Slot targets are retained for planning/analytics, never sent to YouTube.
        privacy = "public"
        publish_at = None
        try:
            with _short_upload_file_lock(channel_id):
                result = uploader.upload(
                    video_path=file_path,
                    title=title,
                    description=description[:5000],
                    tags=hashtags[:60],
                    category_id=getattr(ch_config, "YT_CATEGORY_ID", "24"),
                    privacy=privacy,
                    publish_at=publish_at,
                    content_type="short",
                    manual_override=force_immediate,
                )
        except Exception as exc:
            logger.warning("[%s] Queued short #%d upload failed: %s", slug, short_id, exc)
            return False

        yt_id = result.get("video_id")
        if not yt_id:
            logger.error("Queued short #%d upload failed: no video ID", short_id)
            return False

        try:
            with db._connect() as conn:
                slot_row = conn.execute(
                    """SELECT id FROM shorts_planned_slots
                       WHERE short_id = ? AND status IN ('generated', 'completed')
                       ORDER BY id DESC LIMIT 1""",
                    (short_id,),
                ).fetchone()
            with db._connect() as conn:
                # Estado de publicación real (v48): si se subió PRIVADO con publishAt
                # futuro, el short aún no está público → status='scheduled'. El
                # reconciliador (0 cuota) lo flipeará a 'published' cuando confirme la
                # publicación real. published_at SIEMPRE = hora de subida (los caps
                # anti-spam cuentan subidas por date(published_at); NUNCA NULL si hay
                # youtube_id). actual_published_at se fija cuando el reconciliador confirma.
                sched_iso = publish_at if (privacy == "private" and publish_at) else None
                canonical_status = 'scheduled' if sched_iso else 'published'
                yt_vis = 'scheduled' if sched_iso else 'public'
                conn.execute(
                    """UPDATE shorts SET status=?, youtube_id=?, youtube_url=?,
                       duration=?,
                       published_at=COALESCE(published_at, datetime('now')),
                        publish_at=?,
                        yt_visibility=?,
                       yt_checked_at=datetime('now','localtime'),
                       yt_checked_source='upload',
                        actual_published_at=CASE WHEN ? IS NULL THEN datetime('now') ELSE NULL END,
                       error_message='',
                       longform_linked = CASE WHEN ? = 'clip' THEN 1 ELSE longform_linked END,
                       longform_linked_at = CASE WHEN ? = 'clip' THEN datetime('now','localtime')
                                                 ELSE longform_linked_at END
                       WHERE id=?""",
                     (canonical_status, yt_id, result.get("url", ""),
                      _render_meta["duration_sec"],
                      sched_iso, yt_vis,
                     sched_iso,
                     short_type, short_type, short_id),
                )
                # Slot en cola → completado (fix ago 2026: el estado 'generated'
                # lo mantenía visible en Programación).
                if slot_row:
                    conn.execute(
                        """UPDATE shorts_planned_slots
                           SET status='completed', updated_at=CURRENT_TIMESTAMP
                           WHERE id=?""",
                        (slot_row["id"],),
                    )
                conn.commit()
        except Exception as exc:
            logger.warning("Queued short #%d: DB update failed: %s", short_id, exc)
    finally:
        _clk.release()

    # Auto-mark altered content (IA) vía browser (best-effort, en segundo plano)
    try:
        if getattr(ch_config, "AUTO_MARK_ALTERED_CONTENT", False):
            from pipeline.youtube_browser import get_account_for_channel
            account = get_account_for_channel(slug)
            if account:
                import threading
                threading.Thread(
                    target=_auto_mark_ia_for_short,
                    args=(yt_id, slug, account, short_id),
                    daemon=True,
                ).start()
    except Exception:
        pass

    # Clips: auto-link al long-form fuente + borrar MP4 + cross-promote
    if short_type == "clip" and source_video_id:
        try:
            from pipeline.youtube_browser import get_account_for_channel
            account = get_account_for_channel(slug)
            if account:
                import threading
                threading.Thread(
                    target=_auto_link_longform_for_short,
                    args=(yt_id, slug, account, short_id, source_video_id),
                    daemon=True,
                ).start()
        except Exception as e_link:
            logger.warning("[%s] Failed to trigger longform link: %s", slug, e_link)
    # ── v64: Retención 0 días — purga del material del short (native y clip) ──
    # Borra el MP4 del short + assets de short_asset_history (preserva thumbnail).
    try:
        from pipeline.media_retention import purge_entity_media
        _purge_report = purge_entity_media(
            db, "short", short_id, reason="short_upload_success", log=logger,
        )
        if _purge_report.get("errors"):
            logger.warning(
                "[%s] Purga del short #%d con errores: %s",
                slug, short_id, _purge_report["errors"][:3],
            )
    except Exception as _purge_err:
        logger.warning("[%s] Purga de material del short #%d falló: %s",
                       slug, short_id, _purge_err)

    # Cross-promote (source_yt_id para clips)
    try:
        from pipeline.shorts_cross_promote import run_post_publish_promotion
        source_yt_id = None
        if short_type == "clip" and longform_url:
            source_yt_id = longform_url.split("v=")[-1] if "v=" in longform_url else None
        run_post_publish_promotion(
            channel_slug=slug, short_yt_id=yt_id, channel_id=channel_id,
            source_yt_id=source_yt_id, channel_config=ch_config,
        )
    except Exception as exc:
        logger.warning("[%s] Queued short #%d post-publish promotion failed: %s", slug, short_id, exc)

    logger.info("[%s] Queued short #%d (%s) publicado: %s → %s",
                slug, short_id, short_type, title[:40], result.get("url", ""))
    return True


def _upload_queued_native_short(short_record: dict, db=None, force_immediate: bool = False) -> bool:
    """Compat: sube un short nativo en cola. Delega en la válvula unificada."""
    return _upload_queued_short(short_record, db=db, force_immediate=force_immediate)


def _spawn_background_short_upload(db=None, max_per_pass: int = 2) -> None:
    """Lanza la válvula de goteo de shorts en un thread daemon NO bloqueante.

    El scheduler del API llama a esta función en cada tick. La subida de un
    short puede tardar mucho (espera de "global upload spacing" con time.sleep
    de hasta 3600s + subida real a YouTube). Ejecutarla de forma síncrona
    congelaría el loop `schedule_checker` y dejaría su heartbeat stale,
    provocando reinicios en cascada de la API (y matando generaciones).

    Se usa un thread daemon con un lock global para garantizar que solo haya
    UNA pasada de subida de fondo a la vez (evita solapamientos / doble subida).
    Devuelve inmediatamente.
    """
    import threading

    if not _SHORT_UPLOAD_BACKGROUND_LOCK.acquire(blocking=False):
        return  # otra pasada de subida de fondo ya está en marcha

    def _runner():
        try:
            _upload_queued_shorts(db, max_per_pass=max_per_pass)
        except Exception as exc:
            logger.warning("Background short upload runner error: %s", exc)
        finally:
            try:
                _SHORT_UPLOAD_BACKGROUND_LOCK.release()
            except Exception:
                pass

    thread = threading.Thread(
        target=_runner,
        name="short-upload-valve",
        daemon=True,
    )
    thread.start()


def _promote_backlog_into_due_slot(channel_id: int, db=None) -> bool:
    """Con modo drenaje, usa un short YA generado de la cola para cubrir el
    hueco de HOY en vez de dejarlo vacío.

    Contexto (dic 2026): con ``short_drain_mode`` activo, los canales con cola
    >= piso NO despachan sus slots ``pending`` del día (se suprime la
    generación), y la válvula solo sube shorts cuya franja propia ya llegó.
    Los shorts de la cola tienen sus franjas en días FUTUROS (horizonte), así
    que el hueco de hoy quedaba sin publicar (incidente canal3 13-dic: 0/3).

    Toma el primer slot ``pending`` nativo ya vencido del canal, el ``generated``
    más antiguo de la cola con franja futura, mueve la franja de ese short a
    "ahora" (el slot vacío se cancela) y devuelve True para que la válvula lo
    suba en esta pasada. No se publica nada a ciegas ni fuera del plan diario.
    """
    import sqlite3

    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    try:
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            pend = conn.execute(
                """SELECT id, target_publish_at, target_upload_at
                     FROM shorts_planned_slots
                    WHERE channel_id = ? AND short_type = 'native'
                      AND status = 'pending' AND short_id IS NULL
                      AND COALESCE(target_publish_at, target_upload_at)
                          <= datetime('now')
                    ORDER BY COALESCE(target_publish_at, target_upload_at) ASC
                    LIMIT 1""",
                (channel_id,),
            ).fetchone()
            if not pend:
                return False
            sh = conn.execute(
                """SELECT s.id AS short_id, sps.id AS slot_id
                     FROM shorts s
                     JOIN shorts_planned_slots sps ON sps.short_id = s.id
                    WHERE s.channel_id = ? AND s.type = 'native'
                      AND s.status = 'generated'
                      AND s.file_path IS NOT NULL AND s.file_path != ''
                      AND (s.youtube_id IS NULL OR s.youtube_id = '')
                      AND sps.status = 'generated'
                      AND sps.target_publish_at > datetime('now')
                    ORDER BY sps.target_publish_at ASC, s.id ASC
                    LIMIT 1""",
                (channel_id,),
            ).fetchone()
            if not sh:
                return False
            now_utc = datetime.now(UTC)
            now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")
            day_key = now_utc.astimezone(DEFAULT_TIMEZONE).date().isoformat()
            conn.execute(
                """UPDATE shorts_planned_slots
                      SET scheduled_at = ?, target_upload_at = ?,
                          target_publish_at = ?, date_key = ?,
                          updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?""",
                (now_str, now_str, now_str, day_key, int(sh["slot_id"])),
            )
            conn.execute(
                "UPDATE shorts_planned_slots SET status = 'cancelled', "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (int(pend["id"]),),
            )
            conn.commit()
        logger.info(
            "[channel %s] Drenaje: short #%s promovido a franja de hoy (slot %s) "
            "para cubrir el hueco del día",
            channel_id, sh["short_id"], sh["slot_id"],
        )
        return True
    except Exception as exc:
        logger.warning("Promote backlog short failed (channel %s): %s",
                       channel_id, exc)
        return False


def _upload_queued_shorts(db=None, max_per_pass: int = 3) -> int:
    """Válvula de goteo: sube shorts en cola (todos los tipos) gradualmente.

    Único punto de subida de la cola de shorts. Gates por canal: spam-block,
    cooldown, tope de nativos publicados (planning) y tope global diario.
    Cada subida individual vuelve a aplicar cuota + tope duro + tope global.
    Devuelve nº de shorts subidos.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    if _shorts_paused(db):
        return 0

    try:
        channels = _round_robin_channels(
            db.get_channels(active_only=True) or [], db, "valve"
        )
    except Exception:
        return 0

    # Canales con generación suprimida por el modo drenaje (tienen cola >= piso).
    _drain_suppressed = _drain_suppressed_channel_ids(db)

    uploaded = 0
    for ch in channels:
        if uploaded >= max_per_pass:
            break
        if _global_shorts_daily_cap_reached(db):
            break
        cid = int(ch.get("id", 0) or 0)
        slug = ch.get("slug", "")
        if not cid:
            continue
        # ── Política explícita: un canal con shorts 0/día no sube nada.
        # El 0 es una pausa intencional; la rotación solo suma sobre base > 0. ──
        _rotation_shorts = 0
        try:
            from api.services.rotation_strategy import bonus_for
            _rotation_shorts = int(bonus_for(cid, db).get("shorts", 0))
        except Exception:
            _rotation_shorts = 0
        try:
            from api.services.gradual_resume import get_explicit_delivery_policy
            _pol = get_explicit_delivery_policy(cid, db)
            if _pol is not None and (
                not _pol["shorts_enabled"]
                or _pol["native_shorts_per_day"] <= 0
            ):
                continue
        except Exception:
            pass
        # ── Gate robusto: no subir NADA durante el bloqueo ──
        if _channel_shorts_spam_blocked(cid, db):
            continue
        # Cooldown entre SUBIDAS del mismo canal (tiempo desde la última subida,
        # no desde la última generación: la generación ya no sube). Comprobado en
        # UTC (regresión ago-2026: el bloque en línea comparaba el published_at
        # UTC con datetime.now() local, inflando elapsed y desactivando el
        # cooldown → shorts del mismo canal se agrupaban). La cola unificada solo
        # contiene nativos (type='native'), así que aplicamos el same-type gap.
        try:
            _spacing_ok, _wait = _channel_short_spacing_ok(cid, "native", db)
            if not _spacing_ok:
                logger.debug(
                    "[%s] Válvula: cooldown de subida activo (espera ~%ds), "
                    "short en cola retenido",
                    slug, _wait,
                )
                continue
        except Exception:
            pass
        # Tope diario de nativos publicados (planning) + bonus rotativo del día
        try:
            published_today = db.count_native_shorts_published_today(cid)
            native_daily_max = db.get_native_shorts_per_day(cid) + _rotation_shorts
            if published_today >= native_daily_max:
                continue
        except Exception:
            pass
        # Modo drenaje: si el canal tiene cola >= piso, su slot pending de hoy
        # NO se despacha (se suprime la generación) y los shorts de la cola
        # tienen franja en días futuros → el hueco del día quedaba vacío.
        # Promovemos un short ya generado al hueco de hoy antes de consultar.
        if cid in _drain_suppressed:
            try:
                _promote_backlog_into_due_slot(cid, db=db)
            except Exception as exc:
                logger.warning("[%s] promote backlog short error: %s", slug, exc)

        # Siguiente short en cola CUYA FRANJA YA LLEGÓ (orden por target, no
        # por id). No se drena inventario futuro en cada tick.
        # Se evalúan varios candidatos en orden: si el primero lo retiene un
        # gate (huérfano sin franja, ASR, formato...), no debe bloquear a los
        # demás (head-of-line) hasta el siguiente tick.
        queued = db.get_queued_shorts(cid, limit=10, due_only=True)
        if not queued:
            continue
        for _cand in queued:
            try:
                if _upload_queued_short(_cand, db=db):
                    uploaded += 1
                    _mark_round_robin_turn(db, "valve", cid)
                    break
            except Exception as exc:
                logger.warning("[%s] Queued short upload error: %s", slug, exc)
                break

    if uploaded:
        logger.info("Cola de shorts: %d subido(s) esta pasada", uploaded)
    return uploaded


def _upload_queued_native_shorts(db=None, max_per_pass: int = 3) -> int:
    """Compat: válvula de goteo de shorts en cola. Delega en la unificada."""
    return _upload_queued_shorts(db, max_per_pass=max_per_pass)


# ── Clip short generation ──────────────────────────────────────

def _dispatch_clip_short(channel_id: int, channel_slug: str,
                          source_video_id: int, slot_rank: int = 0,
                          job_id: int = None,
                          pre_rendered_short_id: int = None,
                          target_upload_at: str = None,
                          generate_only: bool = False) -> int | None:
    """Extract a clip from a long video and render it to the QUEUE.

    Uses the ShortsExtractor pipeline pattern from api/routers/shorts.py
    (extract-and-publish endpoint).

    v25: If pre_rendered_short_id is provided, skips the LLM extraction and
    rendering phases (the clip was pre-rendered by pre_render_clip_shorts_for_video()
    right after the long-form upload).

    Cola unificada (ago 2026): TODOS los clips terminan con status='ready'
    (en cola, SIN subir). La válvula de goteo (_upload_queued_shorts) es el
    único punto de subida y respeta los topes + la hora pico del slot.
    ``generate_only`` se acepta por compatibilidad de firma (siempre es cola).

    Returns short_id or None on failure.
    """
    if not CLIP_SHORTS_ENABLED:
        logger.info(
            "Clip generation disabled globally: channel=%s source_video=%s",
            channel_slug, source_video_id,
        )
        return None

    import sqlite3
    import json as _json
    import subprocess
    import tempfile
    import time
    from pathlib import Path
    from config.settings import DATABASE_PATH, OUTPUT_DIR
    from config.config_bridge import get_channel_config

    # ── v25: Fast path for pre-rendered clips ──
    if pre_rendered_short_id:
        conn_pre = sqlite3.connect(str(DATABASE_PATH), timeout=30)
        conn_pre.row_factory = sqlite3.Row
        short_row = conn_pre.execute(
            "SELECT * FROM shorts WHERE id = ? AND type = 'clip' AND status = 'ready'",
            (pre_rendered_short_id,),
        ).fetchone()
        conn_pre.close()

        if short_row and short_row["file_path"] and Path(short_row["file_path"]).exists():
            short_data = dict(short_row)
            output_path = Path(short_data["file_path"])
            # Cola unificada (ago 2026): el clip pre-renderizado ya está
            # status='ready' (en cola, SIN subir). NO se sube aquí: la válvula
            # de goteo (_upload_queued_shorts) lo despachará cuando toque,
            # respetando todos los topes y la hora pico del slot.
            logger.info(
                "Clip short #%d: pre-renderizado en cola (status=ready) — "
                "la válvula lo despachará (%s)",
                pre_rendered_short_id, output_path.name,
            )
            _update_short_job_progress(job_id, 100, "queued")
            return pre_rendered_short_id

        else:
            logger.warning(
                "Pre-rendered short #%d not found or file missing — "
                "falling back to full clip generation",
                pre_rendered_short_id,
            )
            # Fall through to normal flow

    # ── Normal flow (no pre-render, or pre-render failed) ──

    logger.info("Clip extraction: channel=%s source_video=%d", channel_slug, source_video_id)

    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")

    video = conn.execute(
        """SELECT v.*, c.slug as channel_slug
           FROM videos v
           JOIN channels c ON v.channel_id = c.id
           WHERE v.id = ?""",
        (source_video_id,),
    ).fetchone()

    if not video:
        conn.close()
        logger.error("Source video #%d not found for clip short", source_video_id)
        return None

    video = dict(video)

    # ── Phase 1: Script + blocks ──
    script_text = ""
    bloques = []
    if video.get("script_id"):
        script_row = conn.execute(
            "SELECT guion, bloques_json FROM scripts WHERE id = ?",
            (video["script_id"],),
        ).fetchone()
        if script_row:
            script_text = script_row["guion"] or ""
            try:
                bloques = _json.loads(script_row["bloques_json"] or "[]") if script_row["bloques_json"] else []
            except Exception:
                bloques = []

    if not script_text and bloques:
        script_text = " ".join(b.get("texto", "") for b in bloques if b.get("texto"))

    if not script_text:
        bloques_raw = video.get("title_options") or "{}"
        try:
            fallback = _json.loads(bloques_raw) if isinstance(bloques_raw, str) else {}
        except Exception:
            fallback = {}
        # title_options is a JSON array (list of title strings), not a dict
        if not isinstance(fallback, dict):
            fallback = {}
        script_text = str(fallback.get("script", "")) or script_text

    if not script_text:
        conn.close()
        _VIDEOS_WITHOUT_SCRIPT.add(source_video_id)
        logger.warning("Source video #%d has no script text — marked as unusable for clips today",
                       source_video_id)
        return None

    _update_short_job_progress(job_id, 10, "script")

    # ── Phase 2: LLM extracts best clip timecodes ──
    # Build approximate word-level timestamps from blocks
    from pipeline.shorts_extractor import ShortsExtractor
    total_duration = video.get("duracion_seg") or 0
    n_blocks = len(bloques) if bloques else 1
    timestamps = []
    for idx, block in enumerate(bloques if bloques else [{"texto": script_text}]):
        texto = block.get("texto", "")
        if not texto:
            continue
        words = texto.split()
        block_start = (idx / n_blocks) * total_duration
        block_end = ((idx + 1) / n_blocks) * total_duration
        word_dur = (block_end - block_start) / max(len(words), 1)
        for wi, word in enumerate(words):
            ts_start = round(block_start + wi * word_dur, 1)
            ts_end = round(ts_start + word_dur, 1)
            timestamps.append({"word": word, "start": ts_start, "end": ts_end})

    # Extract word-level TTS timestamps for subtitle rendering
    tts_word_ts = []
    try:
        td_raw = video.get("timing_data") or "{}"
        td = _json.loads(td_raw) if isinstance(td_raw, str) else td_raw
        tts_word_ts = td.get("phases", {}).get("tts_timestamps", [])
        if not isinstance(tts_word_ts, list):
            tts_word_ts = []
    except Exception:
        pass

    extractor = ShortsExtractor()

    # ── v21: Query existing clip shorts for this source_video to exclude ──
    exclude_ranges = []
    try:
        existing_clips = conn.execute(
            """SELECT start_time, end_time FROM shorts
               WHERE source_video_id = ?
                 AND type = 'clip'
                 AND status IN ('published', 'uploading', 'ready', 'rendering', 'extracted')
               ORDER BY start_time""",
            (source_video_id,),
        ).fetchall()
        exclude_ranges = [(float(r["start_time"]), float(r["end_time"])) for r in existing_clips]
        if exclude_ranges:
            logger.info(
                "Dedup: excluding %d already-published clip ranges for source_video #%d: %s",
                len(exclude_ranges), source_video_id,
                ", ".join(f"{s:.0f}-{e:.0f}s" for s, e in exclude_ranges),
            )
    except Exception as e:
        logger.warning("Dedup query failed (non-fatal): %s", e)

    clips = extractor.extract(script_text=script_text, timestamps=timestamps,
                              max_clips=3, min_clips=1,
                              exclude_ranges=exclude_ranges)

    conn.close()

    if not clips:
        logger.error("No suitable clip found in video #%d", source_video_id)
        return None

    best_clip = clips[0]
    _update_short_job_progress(job_id, 20, "script")

    # ── Phase 3: Find or download source video ──
    source_path, clip_offset = _resolve_source_video(video, best_clip["start_time"],
                                                      best_clip["end_time"])
    if source_path is None:
        logger.error("Cannot access source video file for #%d", source_video_id)
        return None

    # ── v21: Save original clip times BEFORE clip_offset adjustment for DB ──
    # The DB stores the original time range from the long-form video (used for dedup).
    # best_clip may be modified in-place by clip_offset adjustment for rendering.
    db_start_time = best_clip["start_time"]
    db_end_time = best_clip["end_time"]

    if clip_offset > 0:
        clip_duration = best_clip["end_time"] - best_clip["start_time"]
        best_clip["start_time"] = clip_offset
        best_clip["end_time"] = clip_offset + clip_duration

    _update_short_job_progress(job_id, 30, "media")

    # ── Phase 4: Render → Upload → Promote ──
    _downloaded_temp = source_path
    from pipeline.shorts_renderer import ShortsRenderer
    renderer = ShortsRenderer()
    output_path = None

    try:
        # ── v21: Subtitle fallback ──────────────────────────────────────
        # Build proper word-level timestamps for SRT subtitle rendering.
        # Strategy:
        #   1. Use TTS word timestamps from timing_data if available (best quality)
        #   2. When clip_offset > 0 (YouTube download), adjust coordinates
        #   3. Fallback: use block-based approximate timestamps (interpolated)
        render_word_ts = None

        if tts_word_ts:
            # TTS timestamps available — normalize to start_ms/end_ms format
            normalized = []
            for ts in tts_word_ts:
                start_val = float(ts.get("start_ms", ts.get("start", 0)))
                end_val = float(ts.get("end_ms", ts.get("end", 0)))
                normalized.append({
                    "word": ts.get("word", ""),
                    "start_ms": start_val,
                    "end_ms": end_val,
                })

            if clip_offset == 0:
                render_word_ts = normalized
                logger.debug("Subtitle: using TTS timestamps (local file, offset=0)")
            else:
                # Adjust timestamps for downloaded file with padding
                shift_s = clip_offset - db_start_time
                shift_ms = shift_s * 1000
                adjusted = []
                for ts in normalized:
                    new_start = ts["start_ms"] + shift_ms
                    new_end = ts["end_ms"] + shift_ms
                    adjusted.append({
                        "word": ts["word"],
                        "start_ms": new_start,
                        "end_ms": new_end,
                    })
                render_word_ts = adjusted
                logger.info(
                    "Subtitle: adjusted %d TTS timestamps by +%.0fms (offset=%.1f, original=%.1f)",
                    len(adjusted), shift_ms, clip_offset, db_start_time,
                )
        else:
            # ── v21 Fallback: use block-based approximate timestamps ──
            # Convert from {"start": seconds} to {"start_ms": millis} format
            if timestamps:
                block_ts = []
                for ts in timestamps:
                    block_ts.append({
                        "word": ts.get("word", ""),
                        "start_ms": ts["start"] * 1000,
                        "end_ms": ts["end"] * 1000,
                    })
                # If using downloaded file with offset, adjust coordinates
                if clip_offset > 0:
                    shift_s = clip_offset - db_start_time
                    shift_ms = shift_s * 1000
                    adjusted = []
                    for ts in block_ts:
                        new_start = ts["start_ms"] + shift_ms
                        new_end = ts["end_ms"] + shift_ms
                        adjusted.append({
                            "word": ts["word"],
                            "start_ms": new_start,
                            "end_ms": new_end,
                        })
                    block_ts = adjusted
                render_word_ts = block_ts
                logger.info(
                    "Subtitle: using block-based approximate timestamps (%d words, adjusted=%s)",
                    len(block_ts), clip_offset > 0,
                )
            else:
                logger.warning("Subtitle: no timestamps available — clip short will have NO subtitles")

        _update_short_job_progress(job_id, 45, "render")

        output_path = renderer.render(
            source_path, best_clip, word_timestamps=render_word_ts,
        )
        if not output_path or not output_path.exists():
            logger.error("Render produced no output for clip from video #%d", source_video_id)
            return None

        _update_short_job_progress(job_id, 75, "render")

        title = best_clip.get("hook_title", "Short")[:100]
        hook_text = best_clip.get("hook_text", "")

        # ── Cola unificada (ago 2026): el clip renderizado entra en cola con
        # status='ready' (SIN subir). La válvula de goteo (_upload_queued_shorts)
        # lo despachará respetando todos los topes y la hora pico del slot.
        conn2 = sqlite3.connect(str(DATABASE_PATH), timeout=30)
        cursor = conn2.execute(
            """INSERT INTO shorts
               (channel_id, source_video_id, type, title, hook_title, hook_text,
                start_time, end_time, status, file_path)
               VALUES (?, ?, 'clip', ?, ?, ?, ?, ?, 'ready', ?)""",
            (channel_id, source_video_id, title, title[:60], hook_text,
             db_start_time, db_end_time, str(output_path)),
        )
        short_id = cursor.lastrowid
        conn2.commit()
        conn2.close()

        _update_short_job_progress(job_id, 100, "queued")
        logger.info(
            "[%s] Clip short renderizado y EN COLA (status=ready): #%d — la válvula lo despachará",
            channel_slug, short_id,
        )
        return short_id

    except Exception as e:
        logger.error("[%s] Clip short generation failed in phase 4: %s", channel_slug, e)
        return None
    finally:
        if _downloaded_temp and str(_downloaded_temp).startswith("/tmp/"):
            try:
                _downloaded_temp.unlink(missing_ok=True)
            except Exception:
                pass


# ═══════════════════════════════════════════════════════════════════
# v2: Emotional arc scoring for clip short selection
# ═══════════════════════════════════════════════════════════════════

# ── v2: Quick LLM hook text generation (3-5 words) ─────────────

def _generate_hook_overlay_text(scene_text: str, max_words: int = 6) -> str:
    """Generate a short hook overlay text (3-6 words) via LLM for clip shorts.

    Falls back to extracting the first short sentence if LLM fails.
    """
    if not scene_text or len(scene_text.strip()) < 20:
        return ""

    try:
        from config.llm_client import create_llm_client
        from config.llm_helpers import llm_json_call
        from config.settings import LLM_MODEL

        client = create_llm_client(enable_thinking=False)
        result = llm_json_call(
            client,
            max_retries=2,
            retry_delay=1.0,
            model=LLM_MODEL,
            messages=[{
                "role": "user",
                "content": (
                    f"Extrae la frase más impactante y corta (máximo {max_words} palabras, en español) "
                    f"de este texto para usarla como hook visual de un YouTube Short. "
                    f"Responde SOLO JSON: {{\"hook\": \"...\"}}. "
                    f"La frase debe generar curiosidad o asombro inmediato.\n\n"
                    f"Texto: {scene_text[:800]}"
                ),
            }],
            temperature=0.8,
            max_tokens=80,
        )
        hook = (result.get("hook") or "").strip()
        if hook and len(hook.split()) <= max_words + 2:
            return hook
    except Exception as e:
        logger.debug("Hook LLM generation failed (non-fatal): %s", e)

    # Fallback: first short sentence
    import re
    sentences = re.split(r'[.!?]', scene_text[:500])
    for s in sentences:
        words = s.strip().split()
        if 3 <= len(words) <= max_words + 2:
            return s.strip()
    return ""

# Key emotion words (Spanish) mapped to scoring weights.
# These appear in SCRIPT_EMOTIONAL_ARC values across all 4 channels.
_EMOTION_WEIGHTS: dict[str, int] = {
    "asombro": 20, "shock": 22, "impacto": 22,
    "revelación": 20, "revelacion": 20,
    "clímax": 25, "climax": 25,
    "misterio": 15, "intriga": 16, "tensión": 16, "tension": 16,
    "curiosidad": 12, "anticipación": 12, "anticipacion": 12,
    "fascinación": 14, "fascinacion": 14,
    "estupefacción": 18, "estupefaccion": 18,
    "horror": 22, "angustia": 18, "desesperación": 18, "desesperacion": 18,
    "inspiración": 10, "inspiracion": 10, "maravilla": 12,
    "admiración": 10, "admiracion": 10,
    "reflexión": 8, "reflexion": 8, "solemnidad": 8,
    "gratitud": 6, "respeto": 6,
    "empatía": 10, "empatia": 10,
    "esperanza": 8, "comprensión": 8, "comprension": 8,
    "alivio": 8, "duelo": 14,
    "instinto": 10,
}


def _extract_emotion_keywords(emotional_arc: dict) -> list[str]:
    """Extract all emotion keywords from a SCRIPT_EMOTIONAL_ARC config.

    Handles both simple values ("asombro") and compound values
    ("esperanza → inspiración", "alivio amargo / duelo").
    """
    keywords = []
    for val in emotional_arc.values():
        if not isinstance(val, str):
            continue
        # Split on arrows, slashes, or commas
        parts = [p.strip().lower() for p in val.replace("→", ",").replace("/", ",").split(",")]
        for p in parts:
            if p:
                keywords.append(p)
    return keywords


def _has_emotion_keywords(text: str, keywords: list[str]) -> tuple[int, list[str]]:
    """Check how many emotion keywords appear in the text.

    Returns (total_score, matched_keywords).
    """
    total = 0
    matched = []
    text_lower = text.lower()
    for kw in keywords:
        if kw in text_lower or kw in _EMOTION_WEIGHTS:
            weight = _EMOTION_WEIGHTS.get(kw, 5)
            if kw in text_lower:
                total += weight
                matched.append(kw)
    return total, matched


def score_blocks_by_emotional_arc(
    bloques: list[dict],
    emotional_arc: dict,
    total_duration: float,
) -> list[tuple[int, dict, float]]:
    """Score each script block by alignment with the channel's emotional arc.

    Scoring criteria:
      - Position in video (0-100%) matched against EMOTIONAL_ARC percent buckets
      - Emotion keywords in block text matched against arc emotion words
      - Duration estimation (30-60s ideal)

    Returns list of (score, block, position_pct) sorted by score descending.
    """
    if not bloques or not emotional_arc:
        return []

    emotion_keywords = _extract_emotion_keywords(emotional_arc)
    n = len(bloques)

    # Parse arc buckets once
    arc_buckets: list[tuple[float, float, list[str]]] = []
    for pct_key, emo_val in emotional_arc.items():
        if not isinstance(emo_val, str):
            continue
        try:
            clean = pct_key.replace("%", "").strip()
            parts = clean.split("-")
            if len(parts) == 2:
                lo = float(parts[0])
                hi = float(parts[1])
                emos = [e.strip().lower() for e in
                        emo_val.replace("→", ",").replace("/", ",").split(",") if e.strip()]
                arc_buckets.append((lo, hi, emos))
        except (ValueError, IndexError):
            continue

    arc_buckets.sort(key=lambda x: x[0])

    # Position-based base scores (clímax zone gets highest)
    def _position_base(pct: float) -> int:
        if 60 <= pct <= 90:
            return 30  # climax zone
        elif 30 <= pct < 60:
            return 15  # development zone
        elif 10 <= pct < 30:
            return 10  # early development
        else:
            return 5   # hook (0-10%) or close (90-100%)

    scored = []
    for idx, block in enumerate(bloques):
        if not block.get("texto"):
            continue
        text = block["texto"]
        score = 0

        # Position
        pos_pct = (idx / max(n - 1, 1)) * 100 if n > 1 else 50
        score += _position_base(pos_pct)

        # Arc bucket bonus: if the position falls in a bucket, score its emotions
        for lo, hi, emos in arc_buckets:
            if lo <= pos_pct <= hi:
                for e in emos:
                    score += _EMOTION_WEIGHTS.get(e, 5)
                break

        # Emotion keywords in text
        kw_score, matched = _has_emotion_keywords(text, emotion_keywords)
        score += kw_score

        # Duration bonus (approximate: 12 words ≈ 5 seconds)
        word_count = len(text.split())
        approx_dur = word_count * 0.42  # ~2.4 words/sec → 0.42s per word
        if 30 <= approx_dur <= 60:
            score += 10
        elif 20 <= approx_dur <= 80:
            score += 5

        scored.append((score, block, pos_pct))

    scored.sort(reverse=True, key=lambda x: x[0])
    return scored


def select_best_clips_from_blocks(
    clips: list[dict],
    bloques: list[dict],
    emotional_arc: dict,
    total_duration: float,
    max_clips: int = 5,
    min_score: int = 15,
) -> list[dict]:
    """Reorder and filter LLM-returned clips by emotional arc alignment.

    Uses score_blocks_by_emotional_arc to re-rank clips so the most
    emotionally impactful ones are rendered first.
    """
    if not emotional_arc or not bloques:
        return clips[:max_clips]

    # Score each clip by finding the nearest block(s) it overlaps with
    scored_blocks = score_blocks_by_emotional_arc(bloques, emotional_arc, total_duration)
    if not scored_blocks:
        return clips[:max_clips]

    # Map block index → score
    block_score_map = {}
    for idx, (score, block, pct) in enumerate(scored_blocks):
        for bi, b in enumerate(bloques):
            if b.get("texto") == block.get("texto"):
                block_score_map[bi] = score
                break

    # Score each clip based on which blocks it overlaps
    n_blocks = len(bloques)
    clip_scores = []
    for c in clips:
        clip_start = c.get("start_time", 0)
        clip_end = c.get("end_time", clip_start + 60)
        # Approximate block range from timecodes
        block_dur = total_duration / max(n_blocks, 1)
        start_block = max(0, int(clip_start / block_dur))
        end_block = min(n_blocks - 1, int(clip_end / block_dur))

        score = 0
        for bi in range(start_block, end_block + 1):
            score += block_score_map.get(bi, 5)
        score += c.get("ranking", 5) * 2  # LLM ranking still counts
        clip_scores.append((score, c))

    clip_scores.sort(reverse=True, key=lambda x: x[0])
    return [c for s, c in clip_scores if s >= min_score][:max_clips]


def pre_render_clip_shorts_for_video(
    video_id: int, channel_id: int, channel_slug: str,
    video_path: str, script_id: int = None,
) -> list[int]:
    """Pre-render all clip shorts for a long-form video right after generation.

    v26: No longer depends on pre-existing shorts_planned_slots entries.
    Instead reads shorts_clips_per_long from channel config, extracts clips
    via LLM (1 call for all), renders them, and CREATES new shorts_planned_slots
    entries with calculated target_upload_at times.

    The pre-rendered clips wait in the 'Pendiente subida' pipeline column until
    their scheduled upload time, at which point _dispatch_clip_short() detects
    the ready file and skips directly to uploading.

    Returns list of short_ids created, or empty list on failure.
    """
    if not CLIP_SHORTS_ENABLED:
        logger.info("Clip pre-render disabled globally: video #%d", video_id)
        return []

    import sqlite3
    import json as _json
    import time
    from datetime import datetime, timezone as _timezone, timedelta as _timedelta
    from pathlib import Path
    from config.settings import DATABASE_PATH, OUTPUT_DIR

    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")

    try:
        # 0. Guard: skip if this video already has ready clips on disk
        existing_ready = conn.execute(
            """SELECT COUNT(*) as cnt FROM shorts
               WHERE source_video_id = ?
                 AND type = 'clip'
                 AND status = 'ready'""",
            (video_id,),
        ).fetchone()
        if existing_ready and existing_ready["cnt"] > 0:
            logger.info(
                "pre_render: video #%d already has %d ready clips — skipping (already pre-rendered)",
                video_id, existing_ready["cnt"],
            )
            return []

        # 0b. Guard: skip if this video already has slots in shorts_planned_slots
        # (prevents duplicate slot creation across restarts or retries)
        existing_slots = conn.execute(
            """SELECT COUNT(*) as cnt FROM shorts_planned_slots
               WHERE source_video_id = ?
                 AND short_type = 'clip'
                 AND status IN ('pending', 'running', 'completed')""",
            (video_id,),
        ).fetchone()
        if existing_slots and existing_slots["cnt"] > 0:
            logger.info(
                "pre_render: video #%d already has %d clip slot(s) — skipping (already planned)",
                video_id, existing_slots["cnt"],
            )
            return []

        # 1. Determine how many clips to generate from channel config
        max_clips = 3  # default
        try:
            sc_row = conn.execute(
                "SELECT shorts_clips_per_long FROM shorts_planning_config WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if sc_row:
                max_clips = configured_clip_count(dict(sc_row), default=max_clips)
        except Exception:
            pass

        logger.info(
            "pre_render: video #%d → up to %d clip(s) (channel=%s)",
            video_id, max_clips, channel_slug,
        )

        # Get channel timezone for date calculations
        channel_tz = _timezone.utc
        emotional_arc = {}
        try:
            from config.config_bridge import get_channel_config
            ch_config = get_channel_config(channel_slug)
            tz_str = getattr(ch_config, "PUBLISH_TIMEZONE", None)
            if tz_str:
                from zoneinfo import ZoneInfo
                channel_tz = ZoneInfo(tz_str)
            # v2: Load emotional arc for clip scoring
            emotional_arc = getattr(ch_config, "SCRIPT_EMOTIONAL_ARC", {}) or {}
        except Exception:
            pass

        # 2. Load source video metadata (script + blocks + timing)
        source_video = Path(video_path)
        if not source_video.exists():
            logger.error(
                "pre_render: source video file not found: %s — cannot pre-render",
                video_path,
            )
            return []

        # Fetch video metadata from DB
        video_row = conn.execute(
            "SELECT * FROM videos WHERE id = ?", (video_id,),
        ).fetchone()
        if not video_row:
            logger.error("pre_render: video #%d not found in DB", video_id)
            return []
        video = dict(video_row)

        # ── v27: Calculate clip upload schedule ──
        # Clips are scheduled for TODAY (same day as the long video), snapped to
        # the next optimal shorts windows. They are NOT anchored to the long
        # video's target_public_at, which in scheduled mode sits 2-3 days ahead
        # and left clips stuck in 'ready' while recovery planner created doomed
        # duplicate slots. Same-day clips may publish before the long is public.
        now_utc = datetime.now(_timezone.utc)
        anchor = now_utc
        logger.info("pre_render: anchoring clip uploads to now (same-day) — %s", anchor.isoformat())

        # ── v10.3: Calculate clip upload schedule using optimal shorts windows ──
        # Instead of blind 60-min increments, snap each clip to the nearest
        # upcoming optimal shorts publish window (≥60 min after anchor).
        # windows: (9,30), (13,0), (18,30), (21,0) or DB optimal slots.
        # Subsequent clips spread across consecutive windows.
        upload_times = []
        channel_timezone = "Europe/Madrid"
        try:
            from config.config_bridge import get_channel_config
            ch_cfg = get_channel_config(channel_slug)
            channel_timezone = getattr(ch_cfg, "PUBLISH_TIMEZONE", "Europe/Madrid")
        except Exception:
            pass

        # Load optimal windows (or fallback to NATIVE_WINDOWS)
        windows = _load_shorts_optimal_windows(db=None, channel_id=channel_id)
        windows_used = []  # track which windows we've assigned this batch

        for i in range(max_clips):
            if i == 0:
                # First clip: snap to the nearest upcoming optimal window ≥60 min
                target_upload = _snap_to_optimal_shorts_window(
                    anchor, timezone_str=channel_timezone,
                    db=None, channel_id=channel_id,
                    min_delay_min=60,
                )
                # Find which window was used
                tz_obj = ZoneInfo(channel_timezone)
                target_local = target_upload.astimezone(tz_obj)
                used_hour = target_local.hour
                windows_used.append(used_hour)
            else:
                # Subsequent clips: use the next consecutive optimal window
                # Find the window after the previous clip's window
                prev_local = upload_times[-1].astimezone(tz_obj)
                prev_hour = prev_local.hour
                
                # Find the next window after prev_hour
                found = False
                for (wh, wm) in windows:
                    if wh > prev_hour:
                        candidate = prev_local.replace(
                            hour=wh, minute=wm, second=0, microsecond=0,
                        )
                        # Ensure at least some spacing (avoid same-hour issues)
                        if (candidate - prev_local).total_seconds() > 30 * 60:
                            target_upload = candidate.astimezone(UTC)
                            windows_used.append(wh)
                            found = True
                            break
                
                if not found:
                    # Fallback: anchor + 60*(i+1) with a small offset
                    target_upload = anchor + _timedelta(minutes=75 + 75 * (i - 1))

            # Ensure target_upload is not in the past (for immediate mode)
            if target_upload < now_utc:
                target_upload = now_utc + _timedelta(minutes=30 + 60 * i)
            upload_times.append(target_upload)

        if upload_times:
            logger.info(
                "pre_render: clip upload windows: %s → %s",
                anchor.isoformat()[:16],
                ", ".join(t.isoformat()[:16] for t in upload_times),
            )

        # Script + blocks
        script_text = ""
        bloques = []
        if video.get("script_id"):
            script_row = conn.execute(
                "SELECT guion, bloques_json FROM scripts WHERE id = ?",
                (video["script_id"],),
            ).fetchone()
            if script_row:
                script_text = script_row["guion"] or ""
                try:
                    bloques = _json.loads(script_row["bloques_json"] or "[]") if script_row["bloques_json"] else []
                except Exception:
                    bloques = []

        if not script_text and bloques:
            script_text = " ".join(b.get("texto", "") for b in bloques if b.get("texto"))
        if not script_text:
            bloques_raw = video.get("title_options") or "{}"
            try:
                fallback = _json.loads(bloques_raw) if isinstance(bloques_raw, str) else {}
            except Exception:
                fallback = {}
            # title_options is a JSON array (list of title strings), not a dict
            if not isinstance(fallback, dict):
                fallback = {}
            script_text = str(fallback.get("script", "")) or script_text

        if not script_text:
            _VIDEOS_WITHOUT_SCRIPT.add(video_id)
            logger.warning("pre_render: video #%d has no script text — marked as unusable for clips",
                          video_id)
            return []

        # 3. Build approximate word-level timestamps from blocks
        from pipeline.shorts_extractor import ShortsExtractor
        total_duration = video.get("duracion_seg") or 0
        n_blocks = len(bloques) if bloques else 1
        timestamps = []
        for idx, block in enumerate(bloques if bloques else [{"texto": script_text}]):
            texto = block.get("texto", "")
            if not texto:
                continue
            words = texto.split()
            block_start = (idx / n_blocks) * total_duration
            block_end = ((idx + 1) / n_blocks) * total_duration
            word_dur = (block_end - block_start) / max(len(words), 1)
            for wi, word in enumerate(words):
                ts_start = round(block_start + wi * word_dur, 1)
                ts_end = round(ts_start + word_dur, 1)
                timestamps.append({"word": word, "start": ts_start, "end": ts_end})

        # TTS word timestamps for subtitle rendering
        tts_word_ts = []
        try:
            td_raw = video.get("timing_data") or "{}"
            td = _json.loads(td_raw) if isinstance(td_raw, str) else td_raw
            tts_word_ts = td.get("phases", {}).get("tts_timestamps", [])
            if not isinstance(tts_word_ts, list):
                tts_word_ts = []
        except Exception:
            pass

        # 4. Run LLM extraction ONCE — get up to max_clips clips
        extractor = ShortsExtractor()

        # Query existing clips for this video (in case of retry)
        exclude_ranges = []
        existing_clips = conn.execute(
            """SELECT start_time, end_time FROM shorts
               WHERE source_video_id = ?
                 AND type = 'clip'
                 AND status IN ('published', 'uploading', 'ready', 'rendering', 'extracted')
               ORDER BY start_time""",
            (video_id,),
        ).fetchall()
        exclude_ranges = [(float(r["start_time"]), float(r["end_time"])) for r in existing_clips]

        clips = extractor.extract(
            script_text=script_text, timestamps=timestamps,
            max_clips=max_clips, min_clips=1,
            exclude_ranges=exclude_ranges,
        )

        if not clips:
            logger.error("pre_render: LLM returned no clips for video #%d", video_id)
            return []

        # ── v2: Re-rank clips by emotional arc alignment ──
        if emotional_arc and bloques:
            try:
                reordered = select_best_clips_from_blocks(
                    clips, bloques, emotional_arc, total_duration,
                    max_clips=max_clips, min_score=15,
                )
                if reordered:
                    logger.info(
                        "pre_render: emotional arc scoring — %d clips → %d (top scores from %d candidates)",
                        len(clips), len(reordered), len(clips),
                    )
                    clips = reordered
            except Exception as e_arc:
                logger.debug("pre_render: emotional arc scoring failed (non-fatal): %s", e_arc)

        logger.info(
            "pre_render: LLM returned %d clip(s) for video #%d — rendering now",
            len(clips), video_id,
        )

        # 5. Render each clip and save as 'ready'
        from pipeline.shorts_renderer import ShortsRenderer
        renderer = ShortsRenderer()
        short_ids = []

        for clip_idx, clip in enumerate(clips):
            if clip_idx >= max_clips:
                break

            # Build subtitle timestamps for this clip
            render_word_ts = None
            if tts_word_ts:
                normalized = []
                for ts in tts_word_ts:
                    start_val = float(ts.get("start_ms", ts.get("start", 0)))
                    end_val = float(ts.get("end_ms", ts.get("end", 0)))
                    normalized.append({
                        "word": ts.get("word", ""),
                        "start_ms": start_val,
                        "end_ms": end_val,
                    })
                render_word_ts = normalized
            elif timestamps:
                block_ts = []
                for ts in timestamps:
                    block_ts.append({
                        "word": ts.get("word", ""),
                        "start_ms": ts["start"] * 1000,
                        "end_ms": ts["end"] * 1000,
                    })
                render_word_ts = block_ts

            try:
                # v2: Pass hook_text for 3-second overlay on clip
                hook_txt = clip.get("hook_text", "") or clip.get("hook_title", "")
                # If hook_text is too long (>10 words), generate a short one via LLM
                if hook_txt and len(hook_txt.split()) > 10:
                    short_hook = _generate_hook_overlay_text(hook_txt, max_words=6)
                    if short_hook:
                        hook_txt = short_hook
                elif not hook_txt:
                    # Extract scene text and generate hook
                    scene_words = []
                    for ts in (tts_word_ts if tts_word_ts else timestamps):
                        if ts.get("start_ms", 0) / 1000 >= clip.get("start_time", 0) and \
                           ts.get("end_ms", 0) / 1000 <= clip.get("end_time", 0):
                            scene_words.append(ts.get("word", ""))
                    if scene_words:
                        hook_txt = _generate_hook_overlay_text(" ".join(scene_words[:100]))
                output_path = renderer.render(
                    source_video, clip, word_timestamps=render_word_ts,
                    hook_text=hook_txt if hook_txt else None,
                )
            except Exception as render_err:
                logger.error(
                    "pre_render: render failed for clip %d of video #%d: %s",
                    clip_idx + 1, video_id, render_err,
                )
                continue

            if not output_path or not output_path.exists():
                logger.error(
                    "pre_render: no output for clip %d of video #%d",
                    clip_idx + 1, video_id,
                )
                continue

            # Calculate schedule for this clip
            target_upload = upload_times[clip_idx]
            scheduled_at = target_upload - _timedelta(minutes=SHORT_GEN_LEAD_MIN_CLIP)  # upload lead time
            date_key = scheduled_at.astimezone(channel_tz).strftime("%Y-%m-%d")

            # Save to shorts table as 'ready'
            cursor = conn.execute(
                """INSERT INTO shorts
                   (channel_id, source_video_id, type, title, hook_title, hook_text,
                    start_time, end_time, status, file_path, scheduled_date)
                   VALUES (?, ?, 'clip', ?, ?, ?, ?, ?, 'ready', ?, ?)""",
                (
                    channel_id, video_id,
                    clip.get("hook_title", "Short")[:100],
                    clip.get("hook_title", "Short")[:60],
                    clip.get("hook_text", ""),
                    clip.get("start_time", 0),
                    clip.get("end_time", 0),
                    str(output_path),
                    date_key,
                ),
            )
            short_id = cursor.lastrowid

            # ── v26: Create new shorts_planned_slots entry for scheduling ──
            # This slot acts as the upload trigger — the dispatcher picks it up
            # when target_upload_at is due and uploads the pre-rendered clip.
            conn.execute(
                """INSERT INTO shorts_planned_slots
                   (channel_id, date_key, scheduled_at, target_upload_at,
                    short_type, status, slot_position, long_slot_position,
                    source_video_id, short_id)
                   VALUES (?, ?, ?, ?, 'clip', 'pending', ?, ?, ?, ?)""",
                (
                    channel_id, date_key,
                    scheduled_at.strftime("%Y-%m-%d %H:%M:%S"),
                    target_upload.strftime("%Y-%m-%d %H:%M:%S"),
                    clip_idx + 1,    # slot_position
                    clip_idx + 1,    # long_slot_position
                    video_id,        # source_video_id
                    short_id,        # short_id (links ready short for dispatch)
                ),
            )
            slot_id = cursor.lastrowid

            short_ids.append(short_id)
            logger.info(
                "pre_render: clip %d/%d rendered → short #%d (slot #%d) for %s "
                "| upload at %s",
                clip_idx + 1, len(clips), short_id, slot_id, channel_slug,
                target_upload.strftime("%Y-%m-%d %H:%M:%S"),
            )

        conn.commit()
        logger.info(
            "pre_render: video #%d → %d clip shorts pre-rendered (status=ready)",
            video_id, len(short_ids),
        )
        return short_ids

    except Exception as e:
        logger.error("pre_render: unexpected error for video #%d: %s", video_id, e,
                     exc_info=True)
        return []
    finally:
        conn.close()


def _resolve_source_video(video: dict, clip_start: float, clip_end: float):
    """Find or download the source video for clip extraction.
    Returns (Path, offset_seconds) or (None, None)."""
    import subprocess
    import tempfile
    from pathlib import Path

    # 1. Try local file
    if video.get("video_path"):
        for p in [Path(video["video_path"]),
                  Path("/root/autotube") / str(video["video_path"])]:
            if p.exists():
                return p, 0.0

    # 2. Download clip segment from YouTube
    yt_id = video.get("yt_video_id")
    if not yt_id:
        return None, None

    yt_url = video.get("yt_url") or f"https://www.youtube.com/watch?v={yt_id}"
    padding = 3.0
    section_start = max(0, clip_start - padding)
    section_end = clip_end + padding
    section_spec = f"*{section_start:.1f}-{section_end:.1f}"

    # 2. Canal gestionado: la descarga va SIEMPRE por su gateway.
    _slug = video.get("channel_slug")
    if not _slug and video.get("channel_id"):
        try:
            from database.db_extended import ExtendedDatabase
            _ch = ExtendedDatabase().get_channel(int(video["channel_id"]))
            _slug = _ch.get("slug") if _ch else None
        except Exception:
            _slug = None
    if _slug:
        try:
            from api.services.egress_client import is_egress_managed
            _managed_clip = bool(is_egress_managed(_slug))
        except Exception as _mexc:  # noqa: BLE001 — fail-closed
            logger.error("[%s] política de egress no evaluable (%s) — clip bloqueado",
                         _slug, _mexc)
            return None, None
        if _managed_clip:
            from api.services import youtube_gateway
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as _gtmp:
                _gpath = _gtmp.name
            try:
                youtube_gateway.download_clip(_slug, yt_url, section_spec, _gpath)
                logger.info("[%s] clip source vía gateway: %s", _slug, _gpath)
                return Path(_gpath), padding
            except Exception as _gexc:  # noqa: BLE001
                logger.error("[%s] clip vía gateway falló (%s) — se difiere", _slug, _gexc)
                Path(_gpath).unlink(missing_ok=True)
                return None, None

    # 2a. Delegación a nodos residenciales (la casa recibe 403 de YouTube).
    try:
        from pipeline_dist.ytdlp_clip_dist import download_clip_dist
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as _dtmp:
            _dist_path = _dtmp.name
        _dist_ok = download_clip_dist(
            yt_url, section_spec, _dist_path, video_id=yt_id, channel_slug=_slug or "")
        if _dist_ok and Path(_dist_ok).exists() and Path(_dist_ok).stat().st_size > 0:
            logger.info("clip source via fleet (residential IP): %s", _dist_ok)
            return Path(_dist_ok), padding
        Path(_dist_path).unlink(missing_ok=True)
    except Exception as _dist_exc:  # noqa: BLE001 — nunca rompe el pipeline
        logger.debug("ytdlp-clip-dist no disponible (%s) — ruta local", _dist_exc)

    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        result = subprocess.run(
            ["yt-dlp",
             "--download-sections", section_spec,
             "-f", "best[height<=720]/best",
             "--no-playlist",
             "--socket-timeout", "30",
             "--retries", "5",
             "--fragment-retries", "5",
             "--extractor-retries", "3",
             "--file-access-retries", "3",
             "--force-overwrites",
             "--no-warnings",
             "-o", tmp_path,
             yt_url],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0 or not Path(tmp_path).exists():
            logger.error("yt-dlp failed (code %d): %s",
                         result.returncode,
                         result.stderr[-500:] if result.stderr else "(no output)")
            Path(tmp_path).unlink(missing_ok=True)
            return None, None
        return Path(tmp_path), padding
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        return None, None


# ── Internal helpers ───────────────────────────────────────────

def _last_channel_short_upload_utc(channel_id: int, db):
    """Newest shorts.published_at for a channel as an aware-UTC datetime.

    ``shorts.published_at`` is stored in UTC (datetime('now') at upload),
    so it is the source of truth for same-channel spacing. Returns None if
    the channel has never uploaded a short.
    """
    try:
        with db._connect() as conn:
            row = conn.execute(
                """SELECT MAX(published_at) AS last_pub FROM shorts
                   WHERE channel_id = ? AND published_at IS NOT NULL
                     AND youtube_id IS NOT NULL AND youtube_id != ''""",
                (channel_id,),
            ).fetchone()
        raw = row["last_pub"] if row else None
        if not raw:
            return None
        naive = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
        # published_at es UTC (datetime('now')); tratarlo como aware-UTC, jamás local.
        return naive.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


def _channel_short_spacing_required_minutes(channel_id: int, short_type: str,
                                             db) -> int:
    """Minimum minutes a same-channel short must wait since the last upload.

    Enforces the strongest applicable rule (cooldown + type gap + min gap),
    resolved from the central pacing profile. Precedence (stricter wins):
      - shorts_cooldown_min            (any same-channel short)
      - shorts_same_type_gap_min       (same type as the last one)
      - shorts_cross_type_gap_min      (different type)
      - shorts_min_gap_min             (absolute floor for any short)
    """
    required = max(
        _shorts_cooldown_minutes(),
        _min_shorts_gap_minutes(),
    )
    # Conservador: aplicar el mismo-type gap siempre que no sepamos distinguir
    # el tipo del último upload. Para la cola actual todos son 'native', así
    # que el same-type gap es el que manda (native→native).
    if short_type == "native":
        required = max(required, _same_type_gap_minutes())
    else:
        required = max(required, _cross_type_gap_minutes())
    return required


def _channel_short_spacing_ok(channel_id: int, short_type: str, db) -> tuple[bool, int]:
    """True if ``channel_id`` may upload a ``short_type`` now.

    Returns (ok, wait_seconds). wait_seconds is how long to hold before the
    channel's next same-channel short (0 if ok). Uses UTC on both sides so the
    comparison is independent of the server's local timezone (regression:
    ago-2026 the valve compared stored-UTC published_at against local
    datetime.now(), inflating elapsed by the UTC offset and silently disabling
    the cooldown → same-channel shorts clustered back-to-back).
    """
    try:
        last_utc = _last_channel_short_upload_utc(channel_id, db)
        if last_utc is None:
            return True, 0
        required_min = _channel_short_spacing_required_minutes(
            channel_id, short_type, db,
        )
        now_utc = datetime.now(UTC)
        elapsed = (now_utc - last_utc).total_seconds()
        if elapsed >= required_min * 60:
            return True, 0
        wait = int((required_min * 60) - elapsed)
        return False, max(0, wait)
    except Exception:
        # Fail-open on internal errors (never silently break spacing intent
        # into an indefinite block).
        return True, 0


def _channel_shorts_cooldown_ok(channel_id: int, db) -> bool:
    """Check if enough time has passed since the channel's last completed short.

    Returns True if the channel is clear to dispatch another short.
    Returns False if the channel's last completed short was less than
    SHORTS_COOLDOWN_MINUTES (o el cooldown del perfil de pacing) ago.
    """
    last_completed = db.get_channel_last_short_completed_at(channel_id)
    if last_completed is None:
        return True  # No completed shorts yet — always ok

    try:
        last_time = datetime.strptime(last_completed, "%Y-%m-%d %H:%M:%S")
        # updated_at in shorts_planned_slots is stored in UTC
        # (CURRENT_TIMESTAMP / datetime('now')). Treating it as local
        # (DEFAULT_TIMEZONE) shifted it -2h and expired the cooldown early.
        last_utc = last_time.replace(tzinfo=UTC)
        elapsed = (datetime.now(UTC) - last_utc).total_seconds()
        return elapsed >= _shorts_cooldown_minutes() * 60
    except (ValueError, TypeError):
        return True  # Can't parse — let it proceed


def _same_type_shorts_slot_conflict(
    channel_id: int, short_type: str,
    target_upload_at: str, db,
    exclude_slot_id: int | None = None,
    cross_type: bool = False,
) -> bool:
    """Check for same-channel shorts publish collisions.

    v10.3 (Aug 2026): Extended to check:
      - shorts_planned_slots (pending/running/completed same-type, ±45 min)
      - shorts_planned_slots (pending/running/completed cross-type, ±20 min)
      - shorts table (already published, ±gap)
      - Catch-up bypass limited to >6h past-due (was: any past-due)

    Returns True if a collision is detected, False if the slot is clear
    or exempted via catch-up bypass.

    Args:
        channel_id: channel to check
        short_type: 'native' or 'clip'
        target_upload_at: ISO8601 timestamp of the candidate slot
        db: database instance
        exclude_slot_id: optional slot ID to exclude from conflict check
        cross_type: if True, also check cross-type collisions (native↔clip)
    """
    if not target_upload_at:
        return False

    try:
        target_dt = datetime.fromisoformat(
            target_upload_at.replace("Z", "+00:00").replace(" ", "T"))
        # target_upload_at is stored in UTC (see _minutes_to_utc_slot).
        # A naive value must be interpreted as UTC, not local time.
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return False

    # ── v10.3: Limited catch-up bypass ──
    # Only skip gap enforcement if the slot is >6h past-due.
    # Previously any past-due slot was dispatched immediately, causing
    # avalanche clustering. Now we require a meaningful delay.
    now_utc = datetime.now(UTC)
    if target_dt < now_utc:
        hours_late = (now_utc - target_dt).total_seconds() / 3600.0
        if hours_late >= CATCH_UP_BYPASS_HOURS:
            logger.info(
                "Bypassing conflict for severely past-due shorts slot "
                "(target=%s, now=%s, %.1fh late — catch-up mode)",
                target_dt.isoformat()[:16], now_utc.isoformat()[:16], hours_late,
            )
            return False
        else:
            logger.debug(
                "Past-due shorts slot (%sh late) — NOT bypassing, "
                "will enforce spacing (threshold: %sh)",
                f"{hours_late:.1f}", CATCH_UP_BYPASS_HOURS,
            )

    # ── Same-type gap (perfil de pacing) ──
    same_gap = timedelta(minutes=_same_type_gap_minutes())
    # ── Cross-type gap (perfil de pacing) ──
    cross_gap = timedelta(minutes=_cross_type_gap_minutes())

    # ── Check 1: shorts_planned_slots — same-type ──
    window_same_start = (target_dt - same_gap).strftime("%Y-%m-%d %H:%M:%S")
    window_same_end = (target_dt + same_gap).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with db._connect() as conn:
            if exclude_slot_id is not None:
                existing = conn.execute(
                    """SELECT sps.id, sps.short_type, sps.target_upload_at, sps.status
                       FROM shorts_planned_slots sps
                       WHERE sps.channel_id = ?
                         AND sps.short_type = ?
                         AND sps.status IN ('pending', 'running', 'completed')
                         AND sps.target_upload_at IS NOT NULL
                         AND sps.target_upload_at >= ?
                         AND sps.target_upload_at <= ?
                         AND sps.id != ?
                       ORDER BY sps.target_upload_at
                       LIMIT 3""",
                    (channel_id, short_type, window_same_start, window_same_end,
                     exclude_slot_id),
                ).fetchall()
            else:
                existing = conn.execute(
                    """SELECT sps.id, sps.short_type, sps.target_upload_at, sps.status
                       FROM shorts_planned_slots sps
                       WHERE sps.channel_id = ?
                         AND sps.short_type = ?
                         AND sps.status IN ('pending', 'running', 'completed')
                         AND sps.target_upload_at IS NOT NULL
                         AND sps.target_upload_at >= ?
                         AND sps.target_upload_at <= ?
                       ORDER BY sps.target_upload_at
                       LIMIT 3""",
                    (channel_id, short_type, window_same_start, window_same_end),
                ).fetchall()

            if existing:
                logger.debug(
                    "Same-type conflict: %s slot ch=%d has %d nearby same-type "
                    "slots in [%s .. %s]",
                    short_type, channel_id, len(existing),
                    window_same_start, window_same_end,
                )
                return True

            # ── Check 2: shorts_planned_slots — cross-type (if requested) ──
            if cross_type:
                other_type = "clip" if short_type == "native" else "native"
                window_cross_start = (target_dt - cross_gap).strftime("%Y-%m-%d %H:%M:%S")
                window_cross_end = (target_dt + cross_gap).strftime("%Y-%m-%d %H:%M:%S")

                if exclude_slot_id is not None:
                    cross_existing = conn.execute(
                        """SELECT sps.id, sps.short_type, sps.target_upload_at, sps.status
                           FROM shorts_planned_slots sps
                           WHERE sps.channel_id = ?
                             AND sps.short_type = ?
                             AND sps.status IN ('pending', 'running', 'completed')
                             AND sps.target_upload_at IS NOT NULL
                             AND sps.target_upload_at >= ?
                             AND sps.target_upload_at <= ?
                             AND sps.id != ?
                           LIMIT 3""",
                        (channel_id, other_type, window_cross_start, window_cross_end,
                         exclude_slot_id),
                    ).fetchall()
                else:
                    cross_existing = conn.execute(
                        """SELECT sps.id, sps.short_type, sps.target_upload_at, sps.status
                           FROM shorts_planned_slots sps
                           WHERE sps.channel_id = ?
                             AND sps.short_type = ?
                             AND sps.status IN ('pending', 'running', 'completed')
                             AND sps.target_upload_at IS NOT NULL
                             AND sps.target_upload_at >= ?
                             AND sps.target_upload_at <= ?
                           LIMIT 3""",
                        (channel_id, other_type, window_cross_start, window_cross_end),
                    ).fetchall()

                if cross_existing:
                    logger.debug(
                        "Cross-type conflict: %s slot ch=%d has %d nearby %s "
                        "slots in [%s .. %s]",
                        short_type, channel_id, len(cross_existing), other_type,
                        window_cross_start, window_cross_end,
                    )
                    return True

            # ── Check 3: shorts table — already published shorts ──
            # v10.3: Also check recently published shorts. A short that was
            # published 10 min ago with no planned_slot counterpart still
            # occupies the time window and should prevent clustering.
            window_pub_start = (target_dt - same_gap).strftime("%Y-%m-%d %H:%M:%S")
            window_pub_end = (target_dt + same_gap).strftime("%Y-%m-%d %H:%M:%S")

            published = conn.execute(
                """SELECT s.id, s.type, s.published_at
                   FROM shorts s
                   WHERE s.channel_id = ?
                     AND s.status = 'published'
                     AND s.published_at IS NOT NULL
                     AND s.published_at >= ?
                     AND s.published_at <= ?
                   ORDER BY s.published_at
                   LIMIT 5""",
                (channel_id, window_pub_start, window_pub_end),
            ).fetchall()

            for row in published:
                pub_type = row["type"]
                # Same-type check: 45 min gap
                if pub_type == short_type:
                    logger.debug(
                        "Published short conflict: %s slot ch=%d conflicts with "
                        "published %s short #%d at %s",
                        short_type, channel_id, pub_type, row["id"], row["published_at"],
                    )
                    return True
                # Cross-type check: 20 min gap (if cross_type requested)
                elif cross_type:
                    # Parse published_at to compute exact gap
                    try:
                        pub_dt = datetime.fromisoformat(
                            str(row["published_at"]).replace("Z", "+00:00").replace(" ", "T"))
                        if pub_dt.tzinfo is None:
                            pub_dt = pub_dt.replace(tzinfo=DEFAULT_TIMEZONE).astimezone(UTC)
                        gap_min = abs((target_dt - pub_dt).total_seconds()) / 60.0
                        if gap_min < _cross_type_gap_minutes():
                            logger.debug(
                                "Published cross-type conflict: %s slot ch=%d too close "
                                "to published %s short #%d (%.0f min gap < %d min)",
                                short_type, channel_id, pub_type, row["id"],
                                gap_min, _cross_type_gap_minutes(),
                            )
                            return True
                    except (ValueError, TypeError):
                        pass

    except Exception as exc:
        logger.debug("Shorts collision check failed: %s", exc)

    return False


def _sync_running_shorts_slots(db):
    """Check running shorts slots across ALL recent dates: mark completed if their
    short exists, mark failed if their generation job died (e.g. server restart).

    Previously only scanned today's slots, which left server-restart orphans
    stuck in 'running' state indefinitely for previous days.
    """
    today = datetime.now(DEFAULT_TIMEZONE).date()
    all_running = []
    for offset in range(-7, 1):  # scan last 7 days including today
        date_key = (today + timedelta(days=offset)).isoformat()
        slots = db.get_shorts_planned_slots(date_key=date_key, status="running")
        if slots:
            all_running.extend(slots)

    if not all_running:
        return

    for s in all_running:
        slot_id = s["id"]
        short_id = s.get("short_id")
        job_id = s.get("job_id")

        # Case 1: short exists and is published → mark completed
        if short_id:
            short = db.get_short(short_id)
            if short and short.get("status") == "published":
                db.update_shorts_slot_status(slot_id, "completed")
                logger.info("Shorts slot #%d marked completed", slot_id)
                continue

        # Case 2: linked job failed (server restart, error, etc.) → reset to pending
        # Previously these were marked as 'failed' and lost until the recovery
        # planner ran (up to 60 min later, only during active hours). Now they
        # reset to 'pending' with job_id=NULL so the dispatcher picks them up
        # automatically in the next tick.
        if job_id:
            job = db.get_job(job_id)
            if job is None or job.get("status") == "failed":
                # Reset to pending: clear job link + error so the dispatcher
                # sees it as a fresh pending slot. Uses direct SQL because
                # update_shorts_slot_status() skips fields when None is passed.
                import sqlite3 as _sql_sync
                from config.settings import DATABASE_PATH as _DBP
                with _sql_sync.connect(str(_DBP), timeout=30) as _conn:
                    _conn.execute(
                        "UPDATE shorts_planned_slots SET status='pending', "
                        "job_id=NULL, error_message=NULL, updated_at=CURRENT_TIMESTAMP "
                        "WHERE id=?",
                        (slot_id,),
                    )
                    _conn.commit()
                reason = "orphaned after restart" if job is None else "job failed"
                logger.info("Shorts slot #%d reset to pending (%s)", slot_id, reason)


def _cancel_stale_shorts_slots(db):
    """Cancel pending shorts slots that are >24h past their scheduled_at (UTC).
    
    Scans ALL dates (not just today) to catch stuck slots from previous days.
    Threshold is 24h to match the 24h visibility window in
    get_next_pending_shorts_slot(), ensuring slots aren't cancelled before
    they get a fair chance to be dispatched (e.g. after a long-form video
    that took several hours to generate).
    """
    STALE_HOURS = 24
    # Fetch pending slots across all recent dates (past 7 days)
    today = datetime.now(DEFAULT_TIMEZONE).date()
    all_pending = []
    for offset in range(-7, 1):  # from 7 days ago to today
        date_key = (today + timedelta(days=offset)).isoformat()
        pending = db.get_shorts_planned_slots(date_key=date_key, status="pending")
        if pending:
            all_pending.extend(pending)

    if not all_pending:
        return

    now_utc = datetime.now(UTC)
    cancelled = 0
    for s in all_pending:
        try:
            # scheduled_at is stored in UTC (see _minutes_to_utc_slot /
            # pre_render_clip_shorts_for_video). Treating it as local
            # (replace tzinfo=DEFAULT_TIMEZONE) shifted it -2h, so slots were
            # cancelled ~2h before the intended 24h staleness threshold.
            sched = datetime.strptime(
                s["scheduled_at"], "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        if (now_utc - sched).total_seconds() > STALE_HOURS * 3600:
            db.update_shorts_slot_status(s["id"], "cancelled")
            cancelled += 1
            # Also cancel the linked pre-rendered clip short, if still 'ready'.
            # Otherwise it becomes an orphaned 'ready' row (no upload trigger)
            # that stays in the 'Pendiente subida' column forever and blocks
            # clip-source dedup for its long video.
            if s.get("short_id"):
                try:
                    short_row = db.get_short(s["short_id"])
                    if short_row and short_row.get("status") == "ready":
                        import sqlite3 as _sql_cancel
                        from config.settings import DATABASE_PATH as _DBP_CANCEL
                        with _sql_cancel.connect(str(_DBP_CANCEL), timeout=30) as _conn_c:
                            _conn_c.execute(
                                "UPDATE shorts SET status = 'cancelled', "
                                "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (s["short_id"],),
                            )
                            _conn_c.commit()
                except Exception:
                    pass

    if cancelled:
        logger.info("Cancelled %d stale pending shorts slots (>%dh past scheduled)", cancelled, STALE_HOURS)


def _memory_ok(min_free_gb: float = 4.0) -> bool:
    """Check if enough RAM is available for dispatch.
    
    Shorts use minimal RAM (1.0 GB), long-form videos need 4.0 GB.
    """
    try:
        from pipeline.ram_governor import available_mb
        avail_mb = available_mb()
        if avail_mb < 0:
            return True  # Can't determine — let it proceed
        min_free_mb = min_free_gb * 1024
        return avail_mb >= min_free_mb
    except ImportError:
        return True


# ═══════════════════════════════════════════════════════════════════
# Standalone shorts auto-dispatch
# ═══════════════════════════════════════════════════════════════════

def dispatch_standalone_shorts_daily() -> dict:
    """Auto-dispatch standalone shorts for all active channels.

    Creates 1-2 standalone short slots per channel per day (NOT pre-planned
    — generated on demand). This function is called periodically from the
    API background loop.

    ANTI-SATURACIÓN / ANTI-SPAM (ago 2026):
      - Kill-switch global (`shorts_paused`/`scheduler_paused`).
      - Solo UN standalone a la vez GLOBAL (registra generation_jobs y usa
        `get_active_shorts_job`, que ahora incluye `generate_standalone_short`).
      - Gate de RAM (TTS/render pesan 2-4 GB).
      - Salta canales bloqueados por spam.
      - Despacha secuencialmente (sin thread por canal) y solo 1 por tick.

    Returns: {"dispatched": N, "errors": N}
    """
    import logging
    logger = logging.getLogger("autotube.standalone")

    result = {"dispatched": 0, "errors": 0}

    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

        # Kill-switch global de shorts
        if _shorts_paused(db):
            logger.info("[standalone] shorts paused (kill-switch) — skip daily dispatch")
            return result

        # Solo UN short global a la vez (incluye standalone tras el fix de
        # get_active_shorts_job). Evita varios TTS+ffmpeg concurrentes.
        if db.get_active_shorts_job():
            logger.info("[standalone] otro short ya activo — skip daily dispatch")
            return result

        # Gate de RAM: TTS/render necesitan margen.
        from config.settings import MIN_FREE_FOR_TTS_MB
        if not _memory_ok(min_free_gb=MIN_FREE_FOR_TTS_MB / 1024.0):
            logger.warning("[standalone] RAM insuficiente — skip daily dispatch")
            return result

        # Reparto justo: el canal que lleva más tiempo sin turno va primero
        # (get_channels() ordena por created_at DESC y siempre ponía el mismo
        # canal delante, acaparando los 2 cupos diarios).
        channels = _round_robin_channels(db.get_channels(active_only=True), db, "standalone")
        for ch in channels:
            channel_id = ch["id"]
            slug = ch["slug"]

            # Canal penalizado por spam de YouTube: no tocar
            if _channel_shorts_spam_blocked(channel_id, db):
                logger.info("[standalone] %s spam-blocked — skip", slug)
                continue

            # Tope diario POR CANAL (día natural de Madrid).
            from api.time_utils import madrid_day_range as _mdr
            _day_start, _day_end = _mdr()
            conn = __import__("sqlite3").connect(
                str(__import__("config.settings", fromlist=["DATABASE_PATH"]).DATABASE_PATH), timeout=10
            )
            # Gate D (sep 2026): los intentos FALLIDOS también cuentan para el
            # tope diario. Antes solo contaban completed/running/queued, así que
            # un fallo (p. ej. timeout de render) no consumía el cupo y el
            # dispatcher reintentaba cada tick (2 h) indefinidamente, quemando
            # CPU. Incluir failed/retrying/deferred acota los intentos/día.
            # El filtro por channel_id es imprescindible: antes el cupo era
            # global y el primer canal del bucle (el más reciente) se llevaba
            # todos los standalone del día (caso dic-2026: solo canal5).
            today_count = conn.execute(
                """SELECT COUNT(*) FROM generation_jobs
                   WHERE action = 'generate_standalone_short'
                     AND channel_id = ?
                     AND status IN ('completed', 'running', 'queued',
                                    'retrying', 'deferred', 'failed')
                     AND created_at >= ? AND created_at < ?""",
                (channel_id, _day_start, _day_end),
            ).fetchone()[0]
            conn.close()

            conn2 = __import__("sqlite3").connect(
                str(__import__("config.settings", fromlist=["DATABASE_PATH"]).DATABASE_PATH), timeout=10
            )
            row = conn2.execute(
                "SELECT shorts_standalone_per_day FROM shorts_planning_config WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            conn2.close()
            # El 0 es una pausa explícita (`0 or 2` lo convertía en 2 y activaba
            # el standalone en canales que lo tenían desactivado). Sin fila/SQL
            # NULL se usa el default del canal (defaults.py: 0 = desactivado).
            if row is None or row[0] is None:
                try:
                    from config.config_bridge import get_channel_config as _gcc
                    max_per_day = int(getattr(_gcc(slug), "SHORTS_STANDALONE_PER_DAY", 0) or 0)
                except Exception:
                    max_per_day = 0
            else:
                max_per_day = int(row[0])
            if max_per_day <= 0:
                logger.debug("[standalone] %s: standalone desactivado (per_day=0) — skip", slug)
                continue

            if today_count >= max_per_day:
                continue

            # Registra el job para que get_active_shorts_job lo vea como activo
            # y el resto de la cola no despache otro short en paralelo.
            job_id = db.create_job(channel_id, "generate_standalone_short")
            db.update_job(job_id, status="running", progress=0, phase="standalone")

            # Despacha UN standalone y sale.
            # Cola unificada: generate_only=True → el short queda en cola y la
            # válvula de goteo lo sube respetando los topes.
            #
            # sep 2026: en modo subprocess el WORKER posee el ciclo completo
            # (genera + finaliza: enlaza/estados/alertas) y sobrevive reinicios
            # del API; la API solo lanza el proceso. Con el kill-switch off se
            # usa el camino síncrono legacy.
            if _shorts_subprocess_enabled():
                proc = _spawn_short_worker(
                    short_type="standalone", channel_id=channel_id,
                    channel_slug=slug, job_id=job_id, generate_only=True,
                )
                if proc is not None:
                    result["dispatched"] += 1
                    _mark_round_robin_turn(db, "standalone", channel_id)
                    logger.info("[standalone] %s lanzado en worker subprocess pid=%d (%d/%d today)",
                                slug, proc.pid, today_count + 1, max_per_day)
                else:
                    result["errors"] += 1
                    logger.warning("[standalone] %s: no se pudo lanzar el worker", slug)
                break  # solo un standalone por tick (anti-ráfaga)

            try:
                from api.services.shorts_scheduler import _dispatch_standalone_short
                short_id = _dispatch_standalone_short(
                    channel_id, slug, job_id=job_id, generate_only=True,
                )
                if short_id:
                    db.update_job(job_id, status="completed", progress=100)
                    result["dispatched"] += 1
                    _mark_round_robin_turn(db, "standalone", channel_id)
                    logger.info("[standalone] %s OK (%d/%d today)", slug, today_count + 1, max_per_day)
                else:
                    db.update_job(job_id, status="failed", error_msg="No short_id returned (standalone)")
                    result["errors"] += 1
                    logger.warning("[standalone] %s falló (no short_id)", slug)
            except Exception as e:
                db.update_job(job_id, status="failed", error_msg=str(e)[:300])
                result["errors"] += 1
                logger.warning("[standalone] Dispatch error for %s: %s", slug, e)
            break  # solo un standalone por tick (anti-ráfaga)

    except Exception as e:
        logger.warning("[standalone] Daily dispatch failed: %s", e)
        result["errors"] += 1

    return result
