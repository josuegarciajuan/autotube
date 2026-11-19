"""
Marathon mode: long-form ~1-hour video generation for a round-robin selected channel.

Triggered when the accumulated pipeline queue across all channels exceeds the threshold:
    backlog = awaiting_upload NO-MARATÓN (pendientes de subir; excluye maratones
              y excluye uploaded_private/warming)
    threshold = MARATHON_BACKLOG_PER_CHANNEL × canales con MARATHON_ENABLED=True

Excluir los maratones del backlog rompe el bucle de realimentación (un maratón
generado contaba como backlog y justificaba generar el siguiente).

Separación por canal: el intervalo efectivo es
    max(MARATHON_COOLDOWN_HOURS(canal), MARATHON_MIN_CHANNEL_INTERVAL_HOURS=36h)
de modo que existe un suelo duro de ~1 maratón por canal cada 36h aunque el
cooldown por canal sea 0. La rotación round-robin salta los canales bloqueados
(select_marathon_channel). El reloj arranca al terminar/fallar el maratón
(record_marathon se reescribe a "completed"/"failed").

Selects an eligible channel (MARATHON_ENABLED=True), creates a queued generation_jobs
record, and lets the normal _queue_consumer dispatch it when the worker is available.

The marathon is a long-form video just like any other: it respects the single-worker
serialization invariant. Once generated, it uploads directly (generate_and_upload).
It does NOT create planned_slots — it does not affect the normal planning schedule.
"""

from __future__ import annotations

import logging
import random
import json
from datetime import datetime

logger = logging.getLogger("autotube.marathon")


# ── Public API ─────────────────────────────────────────────────

def _marathon_cooldown_hours(cfg: dict) -> float:
    """Cooldown del canal (MARATHON_COOLDOWN_HOURS) con fallback al default.

    ``0`` es un valor VÁLIDO (= sin cooldown, modo "rueda"): no debe caer al
    default por ser falsy. Solo un valor ausente/vacío/inválido usa el fallback.
    """
    try:
        from config.defaults import MARATHON_COOLDOWN_HOURS as _DEFAULT_COOLDOWN_H
    except ImportError:
        _DEFAULT_COOLDOWN_H = 0
    try:
        raw = cfg.get("MARATHON_COOLDOWN_HOURS", _DEFAULT_COOLDOWN_H)
        if raw is None or str(raw).strip() == "":
            raw = _DEFAULT_COOLDOWN_H
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return max(0.0, float(_DEFAULT_COOLDOWN_H))


def _marathon_min_interval_hours(cfg: dict, db=None) -> float:
    """Suelo duro de separación entre maratones del mismo canal (horas).

    Se lee de ``MARATHON_MIN_CHANNEL_INTERVAL_HOURS`` del config_json con fallback
    al default (36h). ``0`` es válido (= sin suelo) para tests/override manual.

    Durante el MODO DRENAJE de long-forms el suelo baja a
    ``MARATHON_DRAIN_MIN_INTERVAL_HOURS`` (12h): el objetivo operativo es vaciar
    la cola generando maratones (que tardan horas), sin subir la cadencia de
    publicación normal. Fuera del drenaje se mantiene el suelo antiban de 36h.
    """
    try:
        from config.defaults import (
            MARATHON_DRAIN_MIN_INTERVAL_HOURS as _DRAIN_MIN_H,
            MARATHON_MIN_CHANNEL_INTERVAL_HOURS as _DEFAULT_MIN_H,
        )
    except ImportError:
        _DEFAULT_MIN_H = 36
        _DRAIN_MIN_H = 12
    default_h = float(_DEFAULT_MIN_H)
    if db is not None:
        try:
            from api.services.longform_drain import suppressed_channel_ids
            if suppressed_channel_ids(db):
                default_h = float(_DRAIN_MIN_H)
        except Exception:
            pass
    try:
        raw = cfg.get("MARATHON_MIN_CHANNEL_INTERVAL_HOURS", default_h)
        if raw is None or str(raw).strip() == "":
            raw = default_h
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return max(0.0, default_h)


def _channel_in_marathon_cooldown(db, channel_id: int, cfg: dict, now: datetime | None = None) -> bool:
    """True si el canal maratoneó hace menos que su intervalo mínimo efectivo.

    Intervalo efectivo = ``max(MARATHON_COOLDOWN_HOURS, MARATHON_MIN_CHANNEL_INTERVAL_HOURS)``.
    El suelo de 36h (default) se aplica SIEMPRE: con ``MARATHON_COOLDOWN_HOURS=0``
    un canal que acaba de maratonear sigue bloqueado ~36h, de modo que la cadencia
    real es como máximo ~1 maratón por canal cada 1.5 días.
    """
    try:
        cooldown_h = max(
            _marathon_cooldown_hours(cfg),
            _marathon_min_interval_hours(cfg, db),
        )
        if cooldown_h <= 0:
            return False
        last = db.get_last_marathon(channel_id)
        if not last or not last.get("date"):
            return False
        last_dt = datetime.strptime(str(last["date"]), "%Y-%m-%d %H:%M:%S")
        now = now or datetime.now()
        if (now - last_dt).total_seconds() < cooldown_h * 3600:
            return True
    except Exception:
        pass
    return False


def _eligible_channels(db) -> list[tuple[str, int, dict]]:
    """Canales activos con MARATHON_ENABLED=True → [(slug, channel_id, cfg)].

    Fuente única de elegibilidad para el umbral de backlog y la rotación.
    """
    channels = db.get_channels(active_only=True)
    if not channels:
        return []
    eligible: list[tuple[str, int, dict]] = []
    for ch in channels:
        ch_id = ch.id if hasattr(ch, 'id') else ch.get("id", 0)
        slug = ch.slug if hasattr(ch, 'slug') else ch.get("slug", "?")
        cfg_raw = ch.config_json if hasattr(ch, 'config_json') else ch.get("config_json", "{}")
        try:
            cfg = json.loads(cfg_raw) if isinstance(cfg_raw, str) else (cfg_raw or {})
        except (json.JSONDecodeError, TypeError):
            cfg = {}
        if not cfg.get("MARATHON_ENABLED", False):
            logger.debug("Marathon: %s disabled (MARATHON_ENABLED=False)", slug)
            continue
        eligible.append((slug, ch_id, cfg))
    return eligible


def _marathon_backlog_per_channel(db=None) -> int:
    """Umbral de backlog por canal (para disparar maratones) desde el perfil de pacing.

    El umbral se mantiene conservador (=4) en los tres perfiles: los maratones ya
    no se amplifican al relajar los strikes (evita sobre-generación).
    """
    try:
        from api.services.pacing_profile import get_pacing_value
        return int(get_pacing_value(
            "marathon_backlog_per_channel",
            default=4, db=db,
        ) or 4)
    except Exception:
        from config.defaults import MARATHON_BACKLOG_PER_CHANNEL
        return int(MARATHON_BACKLOG_PER_CHANNEL or 4)


def _marathon_publish_target(slug: str, channel_id: int, cfg: dict, db=None) -> str | None:
    """Return a future publishAt for a scheduled marathon.

    Marathons have no planned_slot, so they must seed their own target before
    the queued ``generate_and_upload`` worker reaches the upload phase.
    """
    if str(cfg.get("PUBLISH_MODE", "immediate")).lower() != "scheduled":
        return None
    from pipeline.publish_scheduler import ensure_future_target_public_at

    target_hour = cfg.get("PUBLISH_TARGET_HOUR")
    return ensure_future_target_public_at(
        None,
        slug=slug,
        timezone_str=cfg.get("PUBLISH_TIMEZONE", "Europe/Madrid"),
        primary_keyword=cfg.get("SEO_PRIMARY_KEYWORD", ""),
        secondary_keywords=cfg.get("SEO_SECONDARY_KEYWORDS", []),
        target_hour=int(target_hour) if target_hour is not None else None,
        jitter_min=int(cfg.get("PUBLISH_JITTER_MIN", 0) or 0),
        warmup_min=int(cfg.get("PUBLISH_WARMUP_MIN", 60) or 60),
        db=db,
        channel_id=channel_id,
    )


def marathon_backlog_deep(db=None, active_channels: int | None = None) -> bool:
    """True si el backlog REAL supera el umbral del perfil de pacing.

    backlog = no-maratones en awaiting_upload (pendientes de subir)
    umbral  = marathon_backlog_per_channel(perfil) × canales con MARATHON_ENABLED

    El parámetro ``active_channels`` se mantiene por compatibilidad (tests); si
    es ``None`` se cuentan internamente solo los canales elegibles de maratón.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    if active_channels is None:
        try:
            active_channels = len(_eligible_channels(db))
        except Exception:
            active_channels = 0
    per_ch = _marathon_backlog_per_channel(db)
    return active_channels > 0 and calculate_backlog(db) >= per_ch * active_channels


def _queued_marathon_dispatchable(db) -> bool:
    """True si hay un maratón ENCOLADO cuyo canal está libre (puede despacharse ya).

    La fábrica continua de slots DEBE ceder el turno al maratón encolado cuando
    el backlog es profundo: el maratón aporta más watch-time por video.
    """
    try:
        with db._connect() as conn:
            row = conn.execute(
                """SELECT gj.id, gj.channel_id FROM generation_jobs gj
                   JOIN videos v ON gj.video_id = v.id
                   WHERE v.is_marathon = 1 AND gj.status = 'queued'
                   ORDER BY gj.id ASC LIMIT 1""",
            ).fetchone()
            if not row:
                return False
        return db.get_running_job_for_channel(row["channel_id"]) is None
    except Exception:
        return False


def calculate_backlog(db) -> int:
    """Backlog REAL que dispara maratones: no-maratones en ``awaiting_upload``.

    Excluye:
      - maratones (``is_marathon=1``): rompe el bucle de realimentación en el que
        un maratón generado contaba como backlog y justificaba generar el siguiente.
      - ``uploaded_private`` (warming): ya están subidos, solo esperan publicarse;
        no son presión de generación.

    past_due planned_slots tampoco cuentan — miden retraso de planificación, no
    acumulación del pipeline.
    """
    try:
        return int(db.count_non_marathon_awaiting_upload())
    except Exception:
        try:
            return int(db.count_all_awaiting_upload())
        except Exception:
            return 0


def select_marathon_channel(db) -> tuple[str, int, dict] | None:
    """Select the next channel for a marathon video.

    Uses a deterministic rotation that gets shuffled on each new iteration.
    Channels are eligible if MARATHON_ENABLED=True. Los canales dentro de su
    intervalo mínimo efectivo (``max(cooldown, MARATHON_MIN_CHANNEL_INTERVAL_HOURS)``,
    suelo 36h) se saltan — la rotación round-robin los omite sin romper el orden.

    Returns:
        (slug, channel_id, config_json) or None if no channel eligible.
    """
    all_eligible = _eligible_channels(db)
    if not all_eligible:
        return None

    # ── Filtro de separación por canal (cooldown + suelo duro 36h) ──
    eligible = [
        item for item in all_eligible
        if not _channel_in_marathon_cooldown(db, item[1], item[2])
    ]
    skipped_cooldown = len(all_eligible) - len(eligible)
    if skipped_cooldown:
        logger.debug(
            "Marathon: %d channel(s) skipped (cooldown/min-interval), %d eligible",
            skipped_cooldown, len(eligible),
        )

    if not eligible:
        logger.debug("Marathon: no eligible channels (%d enabled, %d blocked)",
                     len(all_eligible), skipped_cooldown)
        return None

    # ── Rotation: shuffle order on first run, persist for restarts ──
    rotation = db.get_marathon_rotation_order()

    if not rotation or len(rotation) == 0:
        random.shuffle(eligible)
        rotation = [slug for slug, _, _ in eligible]
        db.set_marathon_rotation_order(rotation)
        logger.info("Marathon: new rotation order: %s", " → ".join(rotation))

    # Pop the first eligible (non-cooldown) slug from the persisted rotation,
    # preserving round-robin: cooldown channels are simply skipped.
    selected = None
    for i, rotation_slug in enumerate(rotation):
        match = None
        for slug, ch_id, cfg in eligible:
            if slug == rotation_slug:
                match = (slug, ch_id, cfg)
                break
        if match is not None:
            selected = match
            rotation.pop(i)
            break

    if selected is None:
        logger.warning(
            "Marathon: no rotation slug is currently eligible, rebuilding rotation"
        )
        random.shuffle(eligible)
        rotation = [slug for slug, _, _ in eligible]
        db.set_marathon_rotation_order(rotation)
        if rotation:
            selected_slug = rotation.pop(0)
            for slug, ch_id, cfg in eligible:
                if slug == selected_slug:
                    selected = (slug, ch_id, cfg)
                    break

    # Push selected to end of rotation and save
    if selected:
        rotation.append(selected[0])
        db.set_marathon_rotation_order(rotation)

    return selected


def _pick_free_marathon_channel(db) -> tuple[str, int, dict] | None:
    """Siguiente canal de la rotación que esté libre AHORA.

    Salta canales ocupados (job activo, running o queued) y en cooldown. Antes
    `check_and_dispatch_marathon` tomaba una única elección y, si ese canal
    estaba ocupado, el maratón se difería al tick siguiente; con un render de
    horas el maratón nunca arrancaba (nov 2026).
    """
    tried: set[int] = set()
    try:
        max_attempts = max(1, len(_eligible_channels(db))) + 1
    except Exception:
        max_attempts = 5
    for _attempt in range(max_attempts):
        candidate = select_marathon_channel(db)
        if candidate is None:
            return None
        cand_slug, cand_id, cand_cfg = candidate
        if cand_id in tried:
            return None
        tried.add(cand_id)
        if _channel_in_marathon_cooldown(db, cand_id, cand_cfg):
            logger.debug("Marathon: channel %s in cooldown — next", cand_slug)
            continue
        try:
            busy = db.get_active_job_for_channel(cand_id)
        except Exception:
            busy = None
        if busy:
            logger.info(
                "Marathon: canal %s ocupado (job #%s) — probando el siguiente de "
                "la rotación", cand_slug, (busy or {}).get("id"),
            )
            continue
        return candidate
    return None


def check_and_dispatch_marathon(db) -> dict | None:
    """Main entry point: check backlog and enqueue a marathon if conditions are met.

    Condition: no-maratones en awaiting_upload (backlog real, pendientes de subir)
               >= marathon_backlog_per_channel(perfil) × canales con MARATHON_ENABLED.

    Los maratones y las subidas en warming (uploaded_private) NO cuentan: evita
    el bucle de realimentación que disparaba maratones en cadena.

    Called by the schedule checker loop every ~60 minutes.
    Does NOT create planned_slots or fire subprocesses directly.
    Creates a queued generation_jobs record → the normal _queue_consumer
    picks it up when the single long-form worker is free.

    Returns:
        dict with dispatch info if a marathon was enqueued, or None.
    """
    from config.settings import YT_REMEDIATION_MODE

    if YT_REMEDIATION_MODE:
        logger.info("Marathon: remediation mode active — generation is held until backlog preflight")
        return None

    # ── Rotación circular: los maratones publican muchos longs fuera del plan
    # diario, así que se inhiben mientras la estrategia esté activa. Kill-switch
    # explícito: strategy["allow_marathons"]=true o desactivar la rotación.
    try:
        from api.services.rotation_strategy import get_strategy, is_enabled
        _rotation = get_strategy(db)
        if is_enabled(db) and not bool((_rotation or {}).get("allow_marathons", False)):
            logger.info("Marathon: rotation strategy active — dispatch suppressed")
            return None
    except Exception:
        pass

    # 1. Backlog REAL: solo no-maratones pendientes de subir.
    backlog = calculate_backlog(db)

    # 2. Umbral: per-channel × canales con MARATHON_ENABLED=True.
    eligible_count = len(_eligible_channels(db))
    min_backlog = _marathon_backlog_per_channel(db) * eligible_count

    if eligible_count == 0 or backlog < min_backlog:
        logger.debug(
            "Marathon: backlog=%d < %d (per_ch=%d × canales_elegibles=%d), skipping",
            backlog, min_backlog, _marathon_backlog_per_channel(db), eligible_count,
        )
        return None

    logger.info(
        "Marathon: backlog=%d >= %d (per_ch=%d × canales_elegibles=%d) — evaluating candidates",
        backlog, min_backlog, _marathon_backlog_per_channel(db), eligible_count,
    )

    # 2. Guard: don't enqueue if there's already a queued or running marathon job
    #    (prevents duplicate marathon jobs piling up)
    if _has_pending_marathon(db):
        logger.debug("Marathon: already has a pending marathon job — skipping")
        return None

    # 3. Elegir canal: round-robin con salto de canales OCUPADOS.
    # Antes se tomaba UNA sola elección y, si ese canal tenía un job activo, el
    # maratón se difería al siguiente tick (10 min). Con un render long-form de
    # horas en el canal elegido, el maratón no arrancaba nunca (nov 2026: 5
    # maratones seguidos diferidos por el mismo job). Ahora se prueba la
    # rotación hasta encontrar un canal libre.
    selected = _pick_free_marathon_channel(db)
    if selected is None:
        logger.info("Marathon: deferred — ningún canal elegible libre ahora")
        return None

    slug, channel_id, cfg = selected

    # 4. Build marathon config from channel config
    marathon_cfg = {
        "duration_target": cfg.get("MARATHON_VIDEO_DURATION_TARGET", 60),
        "num_sections": cfg.get("MARATHON_NUM_SECTIONS", 12),
        "narrative_format": cfg.get("MARATHON_NARRATIVE_FORMAT", "top_cases"),
        "title_formulas": cfg.get("MARATHON_TITLE_FORMULAS", []),
        "hook_types": cfg.get("MARATHON_HOOK_TYPES", []),
        "validate_title": cfg.get("MARATHON_VALIDATE_TITLE", True),
        "min_virality_score": cfg.get("MARATHON_MIN_VIRALITY_SCORE", 7),
        "outline_chapters": cfg.get("MARATHON_OUTLINE_CHAPTERS", 15),
        "media_video_pct": cfg.get("MARATHON_MEDIA_VIDEO_PCT", 20),
        "script_words_min": cfg.get("MARATHON_SCRIPT_WORDS_MIN", 8000),
        "script_words_max": cfg.get("MARATHON_SCRIPT_WORDS_MAX", 12000),
        "script_blocks_min": cfg.get("MARATHON_SCRIPT_BLOCKS_MIN", 50),
        "script_blocks_max": cfg.get("MARATHON_SCRIPT_BLOCKS_MAX", 90),
        "llm_max_batches": cfg.get("MARATHON_LLM_MAX_BATCHES", 150),
        "llm_max_empty_strikes": cfg.get("MARATHON_LLM_MAX_EMPTY_STRIKES", 20),
    }

    # 5. Guard final (TOCTOU): el canal elegido no debe tener job activo.
    active = db.get_active_job_for_channel(channel_id)
    if active:
        logger.info("Marathon: deferred — channel %s has active job #%d", slug, active["id"])
        return None

    # 6. Create video record (no planned_slot — marathon is outside the planning system)
    # Use PUBLISH_MODE from channel config (defaults to scheduled as in MARATHON_PUBLISH_MODE)
    marathon_publish_mode = cfg.get("PUBLISH_MODE", cfg.get("MARATHON_PUBLISH_MODE", "scheduled"))
    marathon_target_public_at = _marathon_publish_target(
        slug, channel_id, cfg, db=db
    )
    with db._connect() as conn:
        cursor = conn.execute(
            """INSERT INTO videos 
               (canal, channel_id, video_path, status, progress, publish_mode,
                target_public_at, is_marathon, marathon_config, created_at)
               VALUES (?, ?, '', 'generating', 0, ?, ?, 1, ?, CURRENT_TIMESTAMP)""",
            (slug, channel_id, marathon_publish_mode, marathon_target_public_at,
             json.dumps(marathon_cfg)),
        )
        conn.commit()
        video_id = cursor.lastrowid

    # 7. Create queued job — _queue_consumer dispatches when worker is free
    #    If the channel's GCP project quota is exhausted, use generate_only so
    #    the marathon is generated and stored locally, then uploaded when that
    #    project recovers (per-project breaker — Fase cuota ago 2026).
    _quota_exhausted = False
    try:
        _quota_exhausted = db.is_quota_exhausted_for_channel(slug)
    except Exception:
        pass
    action = "generate_only" if _quota_exhausted else "generate_and_upload"
    job_id = db.create_job(channel_id, action, video_id)
    if _quota_exhausted:
        logger.info("[MARATHON] Quota exhausted — dispatching as generate_only (no upload)")
    db.update_job(job_id, status="queued")

    # 8. Record marathon dispatch
    db.record_marathon(channel_id, "running")

    logger.info(
        "[MARATHON] Enqueued! channel=%s duration=%dmin sections=%d format=%s job=%d video=%d backlog=%d",
        slug, marathon_cfg["duration_target"], marathon_cfg["num_sections"],
        marathon_cfg["narrative_format"], job_id, video_id, backlog,
    )

    return {
        "dispatched": True,
        "channel": slug,
        "channel_id": channel_id,
        "job_id": job_id,
        "video_id": video_id,
        "marathon_config": marathon_cfg,
        "backlog": backlog,
    }


# ── Internal helpers ───────────────────────────────────────────

def _has_pending_marathon(db) -> bool:
    """Check if there's already a queued, running, or recently-failed marathon job.

    Recently-failed marathons (within 4 hours) are treated as "pending" to prevent
    the dispatcher from spawning duplicate marathons after an API restart kills
    all workers. Without this guard, all marathons become 'failed' on restart and
    the dispatcher sees zero pending → creates more → restart kills more → loop.
    """
    try:
        with db._connect() as conn:
            # Active jobs (queued/running)
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs gj "
                "JOIN videos v ON gj.video_id = v.id "
                "WHERE v.is_marathon = 1 "
                "AND gj.status IN ('queued', 'running')"
            ).fetchone()
            if row and row["cnt"] > 0:
                return True

            # Recently-failed marathon jobs (within 4 hours)
            # Prevents re-spawning after API restart turns all running → failed
            row2 = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs gj "
                "JOIN videos v ON gj.video_id = v.id "
                "WHERE v.is_marathon = 1 "
                "AND gj.status = 'failed' "
                "AND gj.created_at > datetime('now', 'localtime', '-4 hours')"
            ).fetchone()
            return row2["cnt"] > 0 if row2 else False
    except Exception:
        return False
