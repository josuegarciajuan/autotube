"""Publish repack service — reprogramar publicaciones de un canal con gaps >=3h.

(ago 2026) El clamp con cap duro de 24h apilaba muchos vídeos del mismo canal en
el mismo instante cuando el backlog era denso (p. ej. 8 vídeos a la misma hora).
Este servicio recalcula TODAS las publicaciones pendientes del canal en una sola
pasada (repack_channel_publish_times) con separación >= SAME_CHANNEL_PUBLISH_GAP_HOURS
y, si no es dry-run:

1. Reprograma en YouTube (videos().update status.publishAt) los vídeos ya subidos
   como private (uploaded_private / warming / scheduled).
2. Actualiza DB: videos.target_public_at, planned_slots.target_public_at,
   video_lifecycle_actions.go_public.scheduled_for y (para awaiting_upload) el
   scheduled_upload_at para que la subida quepa antes de la publicación.
3. Registra cada cambio en scheduled_publish_logger (event "rescheduled").

Si YouTube rechaza (quota/auth/HTTP) el vídeo se deja como está: publicará solo
a su hora original. Nunca se fuerza una publicación manual.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from api.time_utils import parse_utc
from pipeline.publish_scheduler import MAX_PUBLISH_AHEAD_SAFETY_HOURS

logger = logging.getLogger("autotube.publish_repack")


def _policy(db, channel_id: int) -> dict:
    from api.services.channel_policy import resolve_channel_policy_values
    return resolve_channel_policy_values(channel_id, db=db)

# Máximo de llamadas videos.update por invocación (self-heal lo acota; el
# endpoint manual puede pasarlo a None = todas).
DEFAULT_MAX_YT_UPDATES = None

REQUIRES_YT_STATUSES = ("uploaded_private", "warming", "scheduled")


def _channel_cfg(db, channel_id: int) -> dict:
    try:
        ch = db.get_channel(channel_id)
        if ch and ch.get("config_json"):
            return json.loads(ch["config_json"] or "{}")
    except Exception:
        pass
    return {}


def _validate_repack_plan(
    plan: list[dict],
    *,
    gap_hours: int,
    max_per_day: int,
    max_warmup_hours: int,
    warmup_min: int,
    timezone_str: str,
    daily_cap_fn=None,
) -> list[str]:
    """Valida el plan COMPLETO antes de tocar YouTube o la DB.

    Reglas: sin duplicados ni gaps < ``gap_hours``, cap diario respetado,
    publicación después de subida+calentamiento y ventana de calentando
    ≤ ``max_warmup_hours``. Devuelve la lista de errores (vacía = válido).
    """
    from api.time_utils import parse_utc
    from pipeline.publish_scheduler import _parse_target_public_at
    import pytz

    errors: list[str] = []
    parsed: list[tuple] = []
    for item in plan or []:
        new_dt = _parse_target_public_at(str(item.get("new_target") or ""), timezone_str)
        if new_dt is None:
            errors.append(f"#{item.get('video_id')}: target inválido")
            continue
        parsed.append((new_dt, item))

    if len(parsed) != len(plan or []):
        return errors

    parsed.sort(key=lambda pair: pair[0])

    # 1. Gap entre publicaciones consecutivas.
    for (prev_dt, prev), (cur_dt, cur) in zip(parsed, parsed[1:]):
        delta_h = (cur_dt - prev_dt).total_seconds() / 3600.0
        if delta_h < gap_hours:
            errors.append(
                f"#{prev.get('video_id')}→#{cur.get('video_id')}: "
                f"gap {delta_h:.1f}h < {gap_hours}h"
            )

    # 2. Cap diario en la zona del canal.
    try:
        tz = pytz.timezone(timezone_str)
    except pytz.UnknownTimeZoneError:
        tz = pytz.UTC
    per_day: dict = {}
    for new_dt, item in parsed:
        if item.get("is_marathon"):
            continue
        day = new_dt.astimezone(tz).date()
        per_day[day] = per_day.get(day, 0) + 1
    for day, count in per_day.items():
        cap = int(daily_cap_fn(day)) if callable(daily_cap_fn) else int(max_per_day)
        if cap > 0 and count > cap:
            errors.append(f"{day}: {count} publicaciones > cap {cap}")

    # 3. Orden subida + calentamiento → publicación, y ventana ≤48h.
    max_warm = max(1, int(max_warmup_hours)) * 3600
    for new_dt, item in parsed:
        status = item.get("status")
        upload_raw = None
        if status in ("awaiting_upload", "ready"):
            upload_raw = item.get("adjusted_upload_at") or item.get("scheduled_upload_at")
        elif status in ("uploaded_private", "warming"):
            upload_raw = item.get("uploaded_at")
        upload_dt = parse_utc(upload_raw) if upload_raw else None
        if upload_dt is None:
            continue
        if new_dt < upload_dt + timedelta(minutes=max(0, int(warmup_min))):
            errors.append(
                f"#{item.get('video_id')}: publica antes de subida+calentamiento"
            )
        if (new_dt - upload_dt).total_seconds() > max_warm:
            errors.append(
                f"#{item.get('video_id')}: warmup "
                f"{(new_dt - upload_dt).total_seconds() / 3600:.0f}h > {max_warmup_hours}h"
            )

    return errors


def _pre_resolve_planned_targets(
    db,
    channel_id: int,
    changes: list[dict],
    *,
    force_yt: bool,
    slug: str,
) -> tuple[list[dict], dict]:
    """Resolve planned_slots target collisions BEFORE touching YouTube/DB.

    The plan target may already belong to another active planned slot (running,
    an untouched pending slot, or another slot of the same video). Resolve each
    applicable change sequentially against all active slots; if no free target
    exists the item is excluded (no YouTube call, no DB write). The effective
    target is propagated to ``item['new_target']`` before validation and apply.
    """
    from api.services.planned_slot_targets import (
        canonical_target,
        load_active_planned_slots,
        resolve_video_target_updates,
    )

    applicable = [
        item for item in changes
        if item.get("changed") or (force_yt and item.get("requires_yt_update"))
    ]
    stats = {"target_conflict": 0, "target_shifted": 0}
    if not applicable:
        return changes, stats

    try:
        with db._connect() as conn:
            active = load_active_planned_slots(conn, channel_id)
    except Exception as exc:
        logger.debug("[%s] planned_slots preflight skipped: %s", slug, exc)
        return changes, stats

    video_updates = [
        {
            "video_id": int(item["video_id"]),
            "target": item["new_target"],
            "old_target": item.get("old_target") or "",
        }
        for item in applicable
    ]
    results = resolve_video_target_updates(active, video_updates, strict_timestamps=False)
    by_video = {int(r["video_id"]): r for r in results}
    applicable_obj_ids = {id(item) for item in applicable}

    kept: list[dict] = []
    for item in changes:
        if id(item) in applicable_obj_ids:
            res = by_video.get(int(item["video_id"]))
            if res and res.get("has_slots"):
                if res.get("has_conflict") or not res.get("resolved_target"):
                    stats["target_conflict"] += 1
                    logger.warning(
                        "[%s] repack: #%s excluido — planned_slots sin destino "
                        "libre (%s)",
                        slug, item.get("video_id"), res.get("skipped"),
                    )
                    continue
                effective = res["resolved_target"]
                if canonical_target(effective) != canonical_target(item["new_target"]):
                    stats["target_shifted"] += 1
                    logger.info(
                        "[%s] repack: #%s target %s desplazado a %s para evitar "
                        "colisión con planned_slots activo",
                        slug, item.get("video_id"),
                        str(item["new_target"])[:19], str(effective)[:19],
                    )
                    item["new_target"] = effective
        kept.append(item)
    return kept, stats


def apply_publish_repack(
    db,
    channel_id: int,
    slug: str,
    dry_run: bool = False,
    max_yt_updates: int | None = DEFAULT_MAX_YT_UPDATES,
    quota_gate: bool = True,
    force_yt: bool = False,
    gap_hours: int | None = None,
    safety_ahead_hours: int | None = None,
    prioritize_awaiting: bool = False,
) -> dict:
    """Repack y (opcionalmente) aplicar el nuevo horario de publicación.

    Args:
        db: ExtendedDatabase.
        channel_id: ID del canal.
        slug: slug del canal (log).
        dry_run: si True, solo calcula y devuelve el plan.
        max_yt_updates: límite de llamadas videos.update (None = todas).
        quota_gate: si True, salta si el proyecto del canal no tiene capacidad
            libre (usado por la autogestión; el endpoint manual lo desactiva).
        force_yt: si True, reprograma en YouTube TODOS los vídeos ya subidos
            aunque su target_public_at en DB ya coincida con el plan (resync
            tras una desincronización DB/YT, p. ej. por límite de updates en
            pasadas anteriores).
        gap_hours: separación mínima entre publicaciones del mismo canal.
            None → SAME_CHANNEL_PUBLISH_GAP_HOURS (3h, histórico). Pasar un
            valor mayor (p. ej. 24) convierte el repack en "máx 1 publicación
            por día" — el techo antiban.
        safety_ahead_hours: horizonte máximo de reprogramación (None → 120h).
            Con gaps grandes y backlogs densos hay que subirlo (p. ej. 720h)
            o el cap recorta y vuelve a apilar vídeos en el mismo instante.
        prioritize_awaiting: si True, el repack ordena primero los ya subidos y,
            entre los que hay que subir, los `awaiting_upload`/`ready` más
            antiguos por `created_at` (inventario primero). Además no conserva
            targets posteriores al hueco más temprano calculado.

    Returns:
        dict con {channel_id, slug, total, rescheduled, no_change,
        yt_attempted, yt_succeeded, yt_failed, yt_skipped_limit,
        quota_skipped, details: [...]}

        ``yt_attempted`` cuenta VÍDEOS cuyo update remoto se intentó (no
        reintentos HTTP internos). Los omitidos por ``max_yt_updates`` no tocan
        la DB, de modo que YouTube y la DB siguen apuntando al mismo target.
    """
    from pipeline.publish_scheduler import repack_channel_publish_times

    cfg = _channel_cfg(db, channel_id)
    tz_str = cfg.get("PUBLISH_TIMEZONE", "Europe/Madrid")
    warmup = int(cfg.get("PUBLISH_WARMUP_MIN", 120) or 120)

    # ── Bloqueo por spam: no reprogramar publicaciones de canales bloqueados ──
    # Un canal penalizado no debe ver su publishAt movido hacia el bloqueo; las
    # publicaciones pendientes ya fueron retenidas (hold) hasta tras el bloqueo.
    try:
        if db.is_channel_spam_blocked(channel_id):
            logger.info("[%s] repack skipped: canal bloqueado por spam (no se reprograma)", slug)
            return {
                "channel_id": channel_id, "slug": slug,
                "total": 0, "rescheduled": 0, "no_change": 0,
                "yt_failed": 0, "quota_skipped": 0, "skipped_spam": 1, "details": [],
            }
    except Exception:
        pass

    # ── Cuota (solo cuando quota_gate=True) ──
    if quota_gate:
        try:
            from api.services.quota_tracker import (
                get_channel_project,
                project_has_free_capacity,
                is_quota_exhausted_for_channel,
            )
            project = get_channel_project(slug)
            # 1) Circuit-breaker real (403 detectado por el dispatcher): la
            #    reserva local (get_daily_usage) NO siempre refleja el 403 real,
            #    así que sin este check el repack martillea set_publish_at
            #    condenados (403) cada minuto. (ago 2026: anti-thrash)
            try:
                raw = db.get_system_state(f"quota_exhausted_{project}")
                if raw:
                    logger.info(
                        "[%s] repack skipped: project %s con cuota EXHAUSTADA (breaker) — "
                        "se reintentará tras el reset PT",
                        slug, project,
                    )
                    return {
                        "channel_id": channel_id, "slug": slug,
                        "total": 0, "rescheduled": 0, "no_change": 0,
                        "yt_failed": 0, "quota_skipped": 1, "details": [],
                    }
            except Exception:
                pass
            # 2) Breaker per-channel (misma señal, por slug)
            try:
                if is_quota_exhausted_for_channel(slug):
                    logger.info(
                        "[%s] repack skipped: cuota agotada (is_quota_exhausted_for_channel)",
                        slug,
                    )
                    return {
                        "channel_id": channel_id, "slug": slug,
                        "total": 0, "rescheduled": 0, "no_change": 0,
                        "yt_failed": 0, "quota_skipped": 1, "details": [],
                    }
            except Exception:
                pass
            # 3) Reserva local (margen de seguridad adicional)
            if not project_has_free_capacity(project, min_free_pct=10.0):
                logger.info("[%s] repack skipped: project %s sin capacidad libre", slug, project)
                return {
                    "channel_id": channel_id, "slug": slug,
                    "total": 0, "rescheduled": 0, "no_change": 0,
                    "yt_failed": 0, "quota_skipped": 1, "details": [],
                }
        except Exception:
            pass

    # ── 1. Calcular el plan ──
    plan = repack_channel_publish_times(
        db, channel_id, slug,
        timezone_str=tz_str, warmup_min=warmup,
        gap_hours=gap_hours if gap_hours is not None else _policy(db, channel_id)["same_channel_publish_gap_h"],
        safety_ahead_hours=safety_ahead_hours if safety_ahead_hours is not None else MAX_PUBLISH_AHEAD_SAFETY_HOURS,
        prioritize_awaiting=prioritize_awaiting,
    )
    if not plan:
        return {
            "channel_id": channel_id, "slug": slug,
            "total": 0, "rescheduled": 0, "no_change": 0,
            "yt_failed": 0, "quota_skipped": 0, "details": [],
        }

    # ── 2. Filtrar solo cambios reales ──
    changes = []
    now_utc = datetime.now(timezone.utc)
    for item in plan:
        new = item["new_target"]
        old = item["old_target"]
        # A past target means the video is already due / awaiting verification.
        # Re-scheduling it produces YouTube 400 invalidPublishAt and loops every
        # minute (video 2773, oct 2026). Let publish verification handle it.
        if item.get("status") in ("uploaded_private", "warming", "scheduled"):
            old_dt = parse_utc(old) if old else None
            if old_dt is not None and old_dt <= now_utc:
                logger.info(
                    "[%s] repack: skip #%s — target %s ya pasó; lo resuelve publish_verify",
                    slug, item.get("video_id"), old[:19],
                )
                continue
        # Normalizar comparación: old puede venir en formato naive local
        if old and _normalize_iso(old) == _normalize_iso(new):
            item["changed"] = False
        else:
            item["changed"] = True
        changes.append(item)

    result = {
        "channel_id": channel_id, "slug": slug,
        "total": len(changes),
        "rescheduled": 0, "no_change": sum(1 for c in changes if not c["changed"]),
        "yt_attempted": 0, "yt_succeeded": 0, "yt_failed": 0,
        "yt_skipped_limit": 0, "yt_rollback": 0, "yt_db_mismatch": 0,
        "db_failed": 0, "quota_skipped": 0,
        "target_conflict": 0, "target_shifted": 0,
        "details": [dict(c) for c in changes],
    }

    # ── Resolver colisiones de planned_slots ANTES de YouTube/validar ──
    changes, _target_stats = _pre_resolve_planned_targets(
        db, channel_id, changes, force_yt=force_yt, slug=slug,
    )
    result["target_conflict"] = _target_stats["target_conflict"]
    result["target_shifted"] = _target_stats["target_shifted"]
    result["total"] = len(changes)
    result["details"] = [dict(c) for c in changes]

    # ── Validar el plan COMPLETO antes de tocar YouTube/DB ──────────
    try:
        policy = _policy(db, channel_id)
    except Exception:
        policy = {}
    gap_eff = int(
        gap_hours if gap_hours is not None
        else (policy.get("same_channel_publish_gap_h") or 3)
    )
    cap_eff = int(policy.get("longform_publish_cap", 1) or 0)
    warmup_cap = int(policy.get("max_warmup_hours", 48) or 48)

    # Cap por fecha (rotación). ``_policy`` resuelve hoy; validar todo el plan
    # contra un único cap recortaría/abortaría los días con bonus.
    _cap_cache: dict = {}

    def _cap_for_validation(day) -> int:
        key = day.isoformat() if hasattr(day, "isoformat") else str(day)[:10]
        if key not in _cap_cache:
            try:
                from api.services.channel_policy import policy_value
                _cap_cache[key] = int(policy_value(
                    channel_id, "longform_publish_cap", db=db,
                    default=cap_eff, day=key,
                ) or 0)
            except Exception:
                _cap_cache[key] = cap_eff
        return int(_cap_cache[key])

    def _validate(plan_items: list[dict]) -> list[str]:
        return _validate_repack_plan(
            plan_items,
            gap_hours=gap_eff,
            max_per_day=cap_eff,
            max_warmup_hours=warmup_cap,
            warmup_min=warmup,
            timezone_str=tz_str,
            daily_cap_fn=_cap_for_validation,
        )

    validation_errors = _validate(changes)
    result["plan_valid"] = not validation_errors
    result["validation_errors"] = validation_errors
    result["skipped_invalid"] = []

    # ── Errores por-ítem: NO abortar el canal entero (#2724) ─────────
    # Un solo vídeo con `target < subida + warmup` (o fuera de la ventana de
    # calentamiento) hacía que se descartara el repack COMPLETO del canal. Se
    # excluyen SOLO esos ítems, se revalida el resto y se aplican los válidos.
    # Si quedan errores sistémicos (gap/cap) o la revalidación falla, se aborta
    # como antes (no se toca YouTube ni la DB).
    if validation_errors:
        import re as _re
        _item_err_re = _re.compile(
            r"^#(\d+): (?:publica antes de subida\+calentamiento|warmup )"
        )
        invalid_ids = {
            int(m.group(1))
            for m in (_item_err_re.match(err) for err in validation_errors)
            if m
        }
        if invalid_ids:
            valid_changes = [
                c for c in changes if int(c.get("video_id") or 0) not in invalid_ids
            ]
            remaining_errors = _validate(valid_changes)
            if not remaining_errors:
                result["skipped_invalid"] = sorted(invalid_ids)
                result["plan_valid"] = True
                result["validation_errors"] = []
                validation_errors = []
                changes = valid_changes
                logger.warning(
                    "[%s] repack: %d ítem(s) inválido(s) excluido(s) "
                    "(#%s) — se aplican los %d válidos",
                    slug, len(invalid_ids),
                    ", #".join(str(i) for i in sorted(invalid_ids)),
                    len(valid_changes),
                )
            else:
                validation_errors = remaining_errors
        if validation_errors:
            logger.warning(
                "[%s] repack ABORTADO: plan inválido (%d error(es)) — no se toca "
                "YouTube ni la DB: %s",
                slug, len(validation_errors), "; ".join(validation_errors[:5]),
            )
            result["plan_valid"] = False
            result["validation_errors"] = validation_errors
            if not dry_run:
                return result

    if dry_run:
        logger.info("[%s] repack DRY-RUN: %d cambios propuestos (%d sin cambio)",
                    slug, result["rescheduled"] + sum(1 for c in changes if c["changed"]),
                    result["no_change"])
        return result

    # ── 3. Aplicar ──
    yt_attempted = 0
    uploader_cache = {}

    for item in changes:
        # force_yt: aunque la DB ya coincida, resincronizar YouTube
        if not item["changed"] and not (force_yt and item["requires_yt_update"]):
            continue
        video_id = item["video_id"]
        new_target = item["new_target"]
        old_target = item["old_target"] or new_target

        # ── 3a. Reprogramar en YouTube (solo ya subidos) ──
        if item["requires_yt_update"]:
            if max_yt_updates is not None and yt_attempted >= max_yt_updates:
                result["yt_skipped_limit"] += 1
                logger.info(
                    "[%s] repack: límite de %d updates alcanzado — #%d pospuesto "
                    "(no se toca DB para no desincronizar con YouTube)",
                    slug, max_yt_updates, video_id,
                )
                # NO actualizar DB: si se dejara el nuevo target sin reprogramar
                # YouTube, el vídeo publicaría a la hora antigua mientras la DB
                # mostraría la nueva → desincronización. Se pospone a la
                # siguiente pasada (el canal sigue en _channels_need_repack).
                continue
            else:
                yt_attempted += 1
                try:
                    from pipeline.youtube_uploader import YouTubeUploader
                    up = uploader_cache.get(slug)
                    if up is None:
                        up = YouTubeUploader(slug)
                        if not up.authenticate():
                            raise RuntimeError("auth fallida")
                        uploader_cache[slug] = up
                    res = up.set_publish_at(item["yt_video_id"], new_target)
                    if not res.get("updated"):
                        raise RuntimeError(f"respuesta inesperada: {res}")
                    result["yt_succeeded"] += 1
                except Exception as exc:
                    logger.warning(
                        "[%s] ⚠️ YouTube rechazó reprogramar #%d (%s) — publicará solo a %s",
                        slug, video_id, exc, old_target[:19],
                    )
                    result["yt_failed"] += 1
                    continue  # no tocar DB: YT manda

        # ── 3b. Actualizar DB ──
        try:
            from api.services.planned_slot_targets import (
                apply_video_target_update,
                begin_immediate_if_needed,
                canonical_target,
            )

            with db._connect() as conn:
                begin_immediate_if_needed(conn)
                # Safe planned_slots update: releases ALL pending slots of the
                # video together, preserves running slots and resolves target
                # collisions atomically. If the effective target differs from
                # the one already sent to YouTube (concurrent writer), abort the
                # transaction so the caller rolls YouTube back: never leave a
                # partial/mismatched state.
                slot_res, _slot_rows = apply_video_target_update(
                    conn,
                    channel_id,
                    {
                        "video_id": int(video_id),
                        "target": new_target,
                        "old_target": item.get("old_target") or "",
                    },
                    strict_timestamps=False,
                    step_minutes=3,
                )
                if slot_res.get("has_slots"):
                    if slot_res.get("has_conflict") or not slot_res.get("resolved_target"):
                        raise RuntimeError(
                            f"planned_slots target conflict for video {video_id}: "
                            f"{slot_res.get('skipped')}"
                        )
                    if canonical_target(slot_res["resolved_target"]) != canonical_target(new_target):
                        raise RuntimeError(
                            f"planned_slots target changed concurrently for video "
                            f"{video_id}: {new_target} -> {slot_res['resolved_target']}"
                        )

                conn.execute(
                    "UPDATE videos SET target_public_at = ? WHERE id = ?",
                    (new_target, video_id),
                )
                if item.get("adjusted_upload_at"):
                    conn.execute(
                        "UPDATE videos SET scheduled_upload_at = ? WHERE id = ?",
                        (item["adjusted_upload_at"], video_id),
                    )
                conn.execute(
                    """UPDATE video_lifecycle_actions SET scheduled_for = ?
                       WHERE video_id = ? AND action_type = 'go_public'
                         AND status = 'pending'""",
                    (new_target, video_id),
                )
                # ── Re-programado OK: limpiar hold de emergencia y resetear ──
                # contadores de verificación (antiban, ago 2026). El verifier
                # (database.db_extended._verify_published_status_bg) omite los
                # vídeos con marcador publish_hold_done_{yt_id}; sin limpiarlo,
                # un vídeo retenido se saltaría la verificación para siempre
                # aunque ya tenga un nuevo target. El reset de retry_count/
                # retry_at da presupuesto fresco (3 intentos) al nuevo ciclo.
                try:
                    conn.execute(
                        "DELETE FROM system_state WHERE key = ?",
                        (f"publish_hold_done_{item['yt_video_id']}",),
                    )
                    conn.execute(
                        "UPDATE videos SET published_retry_count = 0, "
                        "published_retry_at = NULL WHERE id = ?",
                        (video_id,),
                    )
                except Exception:
                    pass
                conn.commit()
        except Exception as exc:
            result["db_failed"] += 1
            logger.error("[%s] repack: DB update failed #%d: %s", slug, video_id, exc)
            # YouTube already moved but the DB still holds the old target.
            # Best effort: put YouTube back where the DB says it is. If that
            # rollback also fails, record the mismatch explicitly for the next
            # force_yt pass / operator review.
            if (
                item["requires_yt_update"]
                and item.get("changed")
                and old_target
                and old_target != new_target
            ):
                try:
                    up.set_publish_at(item["yt_video_id"], old_target)
                    result["yt_rollback"] += 1
                    logger.warning(
                        "[%s] repack: rollback de YouTube OK para #%d → %s "
                        "(la DB conserva el target anterior)",
                        slug, video_id, old_target[:19],
                    )
                except Exception as rollback_exc:
                    result["yt_db_mismatch"] += 1
                    logger.critical(
                        "[%s] repack: MISMATCH DB/YouTube en #%d (yt=%s): "
                        "YouTube=%s, DB=%s, rollback falló: %s",
                        slug, video_id, item["yt_video_id"],
                        new_target[:19], old_target[:19], rollback_exc,
                    )
            continue

        # ── 3c. Log ──
        try:
            from api.services.scheduled_publish_logger import log_publish_event
            log_publish_event(
                event="rescheduled",
                slug=slug,
                video_title=f"#{video_id}",
                yt_video_id=item["yt_video_id"] or "-",
                db_video_id=video_id,
                target_public_at=old_target,
                actual_public_at=new_target,
                local_time=f"(repack: {old_target[:19]} → {new_target[:19]})",
            )
        except Exception:
            pass

        result["rescheduled"] += 1
        logger.info(
            "[%s] 🔁 Repack #%d: %s → %s (yt=%s)",
            slug, video_id, old_target[:19], new_target[:19],
            item["yt_video_id"] or "-",
        )

    result["yt_attempted"] = yt_attempted
    return result


def _normalize_iso(ts: str) -> str:
    """Normaliza un timestamp a forma ISO UTC comparable (corta a minuto)."""
    from pipeline.publish_scheduler import _parse_target_public_at
    parsed = _parse_target_public_at(ts, "Europe/Madrid")
    if parsed is None:
        return str(ts)[:16]
    return parsed.strftime("%Y-%m-%dT%H:%M")
