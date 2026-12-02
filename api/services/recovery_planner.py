"""Auto-recovery planner for missing daily publications.

Detects channels that are behind their daily video target, and creates
recovery slots in low-audience hours (with anti-collision against
existing pending/running slots).

Algorithm:
  1. For each active channel, read videos_per_day (target).
  2. Count videos successfully published today (yt_video_id + uploaded_at = today).
  3. Count planned slots still pending/running for today.
  4. If published + pending < target, compute missing = target - (published + pending).
  5. For each missing slot, pick a time window:
     a. Priority 1: low-audience hour (NOT peak, NOT secondary peaks).
     b. Priority 2: secondary peak hour (if all low-audience collide).
     c. Fallback: any available hour with 90-min gap from now.
  6. Create the slot in planned_slots.

Called every 60 minutes by the background checker loop in api/main.py,
but only between 10:00-23:00 CEST (local time for Spain/Europe).
"""

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import pytz

from api.services.planning_service import (
    _resolve_generation_per_day,
    _resolve_publication_per_day,
)

logger = logging.getLogger("autotube.recovery_planner")
# ── Constants ────────────────────────────────────────────────────
MIN_GAP_MINUTES = 90               # Minimum gap between same-channel slot starts
ESTIMATED_PIPELINE_MINUTES = 180   # Typical generation duration (~2-3h) + margin
MIN_HOUR_AHEAD = 2                 # Minimum hours from now to schedule a recovery slot
# Window during which recovery is active (local hours in CEST)
RECOVERY_START_HOUR = 10           # 10:00 AM
RECOVERY_END_HOUR = 23             # 11:00 PM
RECOVERY_INTERVAL_MINUTES = 60     # How often to run (used for logging only)


def _now_madrid() -> datetime:
    """Return current datetime in Europe/Madrid timezone."""
    return datetime.now(pytz.timezone("Europe/Madrid"))


def _slot_is_productive(slot: dict, now_utc_naive: Optional[datetime] = None) -> bool:
    """True si un slot pending/running va a producir realmente un vídeo.

    Un slot ``running`` o con ``video_id``/``job_id`` es cobertura real. Un slot
    ``pending`` **past-due** y sin vídeo/job es un "fantasma" (nunca se
    despachó) y NO debe contar como cobertura: contarlo hacía que el planner
    declarase "on track" con el canal seco y no generase la recuperación
    (bug sep 2026: canal seco + slot fantasma → `publish_coverage_dry`).
    Un pending futuro sin vídeo aún es válido (se despachará a su hora).
    """
    if slot.get("status") == "running":
        return True
    if slot.get("video_id") or slot.get("job_id"):
        return True
    sched = slot.get("scheduled_at")
    if not sched:
        return True
    if now_utc_naive is None:
        now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        # planned_slots.scheduled_at se guarda UTC-naive ('YYYY-MM-DD HH:MM:SS').
        dt = datetime.fromisoformat(str(sched).replace("T", " ").replace("Z", ""))
    except Exception:
        return True
    return dt > now_utc_naive


def _parse_hour_from_slot(slot: dict, field: str = "scheduled_at") -> Optional[int]:
    """Extract the hour (0-23, local time) from a slot's timestamp field."""
    val = slot.get(field)
    if not val:
        return None
    try:
        # Handles formats: "2026-07-12 15:30:00" or ISO with T
        s = str(val).replace("T", " ")
        h, m = map(int, s[11:16].split(":"))
        return h * 60 + m  # minute of day
    except (ValueError, IndexError):
        return None


def _collides(minute_of_day: int, existing: list[int],
              gap_min: int = MIN_GAP_MINUTES) -> bool:
    """Check if minute_of_day collides with any existing slot time."""
    for e in existing:
        if abs(minute_of_day - e) < gap_min:
            return True
    return False


def _low_audience_hours(peak_hour: int, secondary_peaks: list[int],
                         now_minute_of_day: int,
                         min_ahead_minutes: int = 0) -> list[int]:
    """Return list of hour:00 times (as minute-of-day) that are:
    - NOT peak
    - NOT in secondary_peaks
    - >= now_minute_of_day + min_ahead_minutes
    - within today (0-23h)

    Returns minute-of-day values (e.g., 900 = 15:00).
    """
    peak_set = {peak_hour % 24} | {h % 24 for h in secondary_peaks}
    result = []
    for h in range(24):
        if h in peak_set:
            continue
        minute = h * 60
        if minute >= now_minute_of_day + min_ahead_minutes:
            result.append(minute)
    return result


def _secondary_peak_hours(secondary_peaks: list[int],
                           now_minute_of_day: int,
                           min_ahead_minutes: int = 0) -> list[int]:
    """Return secondary peak hours (as minute-of-day), filtered to future."""
    result = []
    for h in sorted(secondary_peaks):
        minute = (h % 24) * 60
        if minute >= now_minute_of_day + min_ahead_minutes:
            result.append(minute)
    return result


def _find_first_available(now_minute_of_day: int,
                           existing: list[int],
                           gap_min: int = MIN_GAP_MINUTES) -> int:
    """Brute-force find first available minute-of-day that doesn't collide."""
    # Scan in 30-min increments for efficiency
    for m in range(now_minute_of_day + gap_min, 24 * 60, 30):
        if not _collides(m, existing, gap_min):
            return m
    # Absolute fallback: clamp to 23:29
    fallback = 23 * 60 + 29
    for m in range(fallback, now_minute_of_day + gap_min, -30):
        if not _collides(m, existing, 0):
            return m
    return fallback


def _cancel_excess_pending_slots(db, channel_id: int, today: str,
                                 excess: int, active_slots: list[dict],
                                 slug: str) -> int:
    """Cancel the last N pending slots to bring total back to target.

    Cancels 'original' slots before 'viral' slots, preserving the viral
    quota. Never touches running slots.

    Returns number of slots cancelled.
    """
    pending = [s for s in active_slots if s.get("status") == "pending"]
    if not pending or excess <= 0:
        return 0

    # Sort: cancel originals first, then virals; within same mode, latest first
    pending_sorted = sorted(pending, key=lambda s: (
        0 if s.get("source_mode") == "viral" else 1,  # virus last to cancel
    ))
    to_cancel = [s["id"] for s in pending_sorted[:excess]]

    if to_cancel:
        db.cancel_slots(to_cancel)
        logger.info(
            "[%s] Excess: cancelled %d pending slot(s) (target exceeded): %s",
            slug, len(to_cancel),
            ", ".join(f"#{sid}" for sid in to_cancel),
        )
    return len(to_cancel)


def auto_recover_missing_publications(db=None) -> dict:
    """Main recovery function. Checks all channels and replans missing slots.

    Called periodically from the background scheduler loop.

    v26: wrapped in the shared _REPLAN_LOCK so it cannot race with
    smart_replan / sync_midday / compute_and_store_horizon when writing
    planned_slots.
    """
    # ── v26: shared replan lock (reentrant; safe with nested planning calls) ──
    from api.services.planning_service import _REPLAN_LOCK
    with _REPLAN_LOCK:
        return _auto_recover_missing_publications_impl(db)


def _auto_recover_missing_publications_impl(db=None) -> dict:
    """Implementation of auto_recover_missing_publications (under _REPLAN_LOCK)."""
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

    now_local = _now_madrid()
    now_hour = now_local.hour
    now_minute_of_day = now_local.hour * 60 + now_local.minute
    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    # ── Window guard: only run during active hours ──
    # Exception: in catch-up mode (past-due slots exist), run 24/7
    catchup_mode = False
    past_due = 0
    try:
        past_due = db.count_past_due_slots()
        catchup_mode = past_due > 2
    except Exception:
        pass

    if not catchup_mode and (now_hour < RECOVERY_START_HOUR or now_hour >= RECOVERY_END_HOUR):
        return {
            "recovered_count": 0,
            "skipped": True,
            "reason": f"Outside recovery window ({RECOVERY_START_HOUR:02d}-{RECOVERY_END_HOUR:02d}h)",
            "now_hour": now_hour,
        }

    if catchup_mode:
        logger.info("Catch-up mode active: %d past-due slots — recovery running 24/7", past_due)

    today = date.today().isoformat()
    # In catch-up mode, reduce min_ahead to dispatch sooner
    min_ahead = (MIN_HOUR_AHEAD // 2) * 60 if catchup_mode else MIN_HOUR_AHEAD * 60  # 1h vs 2h

    result = {
        "date": today,
        "recovered_count": 0,
        "channels_affected": [],
        "details": [],
    }

    # ── Get all active channels ──
    channels = db.get_channels(active_only=True)
    if not channels:
        return {**result, "reason": "no_active_channels"}

    for ch in channels:
        channel_id = ch["id"]
        slug = ch.get("slug", f"channel_{channel_id}")

        # ── v26: skip channels paused by the circuit breaker ──
        try:
            from api.services.planning_service import _channel_paused_for_planning
            if _channel_paused_for_planning(db, channel_id):
                logger.debug("[%s] Recovery skip: channel paused by circuit breaker", slug)
                continue
        except Exception:
            pass

        # ── Read planning config ──
        cfg = db.get_channel_planning_config(channel_id)
        if not cfg.get("planning_enabled", True):
            continue
        # La cobertura es de PUBLICACIÓN: el tope es el del panel
        # (`public_longform_per_day`), nunca el de generación. canal2 tiene
        # generation=1 y public=2; usar el de generación publicaba 1/día.
        target = _resolve_publication_per_day(
            {"channel_id": channel_id, **cfg}, today, db=db,
        )
        if target <= 0:
            continue

        # ── 1. Count published today ──
        published_today = db.get_videos_published_today(channel_id)

        # ── 2. Count pending/running planned slots for today ──
        today_slots = db.get_channel_slots_today(channel_id, today)
        pending_running = [s for s in today_slots
                           if s.get("status") in ("pending", "running")]
        active_slots = []
        for s in pending_running:
            if _slot_is_productive(s, now_utc_naive):
                active_slots.append(s)
            else:
                # C4: slot fantasma (pending past-due sin video/job) → cancelar
                # para que el cómputo de `missing` recupere el hueco real.
                try:
                    db.update_slot_status(int(s["id"]), "cancelled")
                    logger.warning(
                        "[%s] Recovery: slot fantasma #%s (pending past-due sin "
                        "video/job) cancelado para recuperar cobertura",
                        slug, s.get("id"),
                    )
                except Exception as exc:
                    logger.debug("[%s] phantom slot cancel skipped: %s", slug, exc)
        active_count = len(active_slots)

        total_covered = published_today + active_count

        logger.info(
            "[%s] Recovery check: target=%d published=%d active_planned=%d total=%d",
            slug, target, published_today, active_count, total_covered,
        )

        if total_covered > target:
            excess = total_covered - target
            cancelled = _cancel_excess_pending_slots(
                db, channel_id, today, excess, active_slots, slug,
            )
            result["details"].append({
                "channel_id": channel_id,
                "slug": slug,
                "action": "cancelled_excess",
                "target": target,
                "published": published_today,
                "active_planned": active_count,
                "excess": excess,
                "cancelled": cancelled,
            })
            if cancelled:
                result["cancelled_count"] = result.get("cancelled_count", 0) + cancelled
                if slug not in result["channels_affected"]:
                    result["channels_affected"].append(slug)
            continue

        if total_covered == target:
            logger.debug("[%s] On track — no recovery needed", slug)
            continue

        missing = target - total_covered
        logger.info("[%s] Behind by %d video(s) — attempting recovery", slug, missing)

        # ── 2b. Compute source_mode distribution for recovery slots ──
        viral_target = cfg.get("viral_per_day", 0)
        active_viral = sum(1 for s in active_slots if s.get("source_mode") == "viral")
        active_original = sum(1 for s in active_slots if s.get("source_mode") == "original")
        # Virals still needed after accounting for active slots
        virals_needed = max(0, viral_target - active_viral)
        # Originals needed: fill the rest
        originals_needed = max(0, missing - virals_needed)
        # Adjust if originals_needed is short (shouldn't happen, but guard)
        if virals_needed + originals_needed < missing:
            originals_needed = missing - virals_needed
        # Build the mode list: virals first (so they get dispatched first)
        recovery_modes = (["viral"] * virals_needed) + (["original"] * originals_needed)
        if recovery_modes:
            logger.info(
                "[%s] Recovery modes: %s (target=%d viral=%d, active_viral=%d active_orig=%d)",
                slug, recovery_modes, target, viral_target, active_viral, active_original,
            )

        # ── 3. Get peak info for low-audience calc ──
        from pipeline.publish_scheduler import get_channel_peak_info
        peak_info = get_channel_peak_info(cfg)
        peak_hour = peak_info["peak_hour"]
        secondary_peaks = list(peak_info.get("secondary_peaks", []))

        # ── 4. Compute available time buckets ──
        low_aud = _low_audience_hours(peak_hour, secondary_peaks,
                                       now_minute_of_day, min_ahead)
        sec_peaks = _secondary_peak_hours(secondary_peaks,
                                           now_minute_of_day, min_ahead)

        # ── 5. Collect existing slot times for anti-collision ──
        existing_times = []
        for s in active_slots:
            t = _parse_hour_from_slot(s, "scheduled_at")
            if t is not None:
                existing_times.append(t)

        # ── 6. Create missing slots ──
        created_slots = []
        for i in range(missing):
            assigned = False
            chosen_time = None
            source = None

            if catchup_mode:
                # In catch-up mode, skip priority bucketing and go straight
                # to first available time for maximum recovery speed.
                chosen_time = _find_first_available(now_minute_of_day, existing_times)
                source = "catchup"
                assigned = True
            else:
                # Priority 1: low-audience hour
                for t in low_aud:
                    if not _collides(t, existing_times):
                        chosen_time = t
                        source = "low_audience"
                        assigned = True
                        break

                # Priority 2: secondary peak hour
                if not assigned:
                    for t in sec_peaks:
                        if not _collides(t, existing_times):
                            chosen_time = t
                            source = "secondary_peak"
                            assigned = True
                            break

                # Fallback: any available time
                if not assigned:
                    chosen_time = _find_first_available(now_minute_of_day, existing_times)
                    source = "fallback"
                    assigned = True

            if chosen_time is None:
                logger.warning(
                    "[%s] Could not find a recovery slot #%d — no available hours left today",
                    slug, i + 1,
                )
                continue

            # ── Build slot ──
            scheduled_h = chosen_time // 60
            scheduled_m = chosen_time % 60
            is_scheduled = cfg.get("publish_mode") == "scheduled"

            if is_scheduled:
                # ── Scheduled mode: use the NEXT niche peak hour as target_upload_at ──
                # Compute estimated pipeline completion time (local minute-of-day)
                est_completion = chosen_time + ESTIMATED_PIPELINE_MINUTES
                est_comp_hour = (est_completion // 60) % 24

                # Get the niche peak hour (the best publishing time for this channel)
                peak_h = peak_info.get("peak_hour", 20)

                # Find the next occurrence of the peak hour after estimated completion
                if peak_h > est_comp_hour:
                    # Peak is later today — use it directly
                    up_h, up_m = peak_h, 0
                    logger.info(
                        "[%s] Recovery slot target: peak %02d:00 > completion ~%02d:00 → using peak hour",
                        slug, peak_h, est_comp_hour,
                    )
                else:
                    # Peak already passed today — use it anyway.
                    # The orchestrator will detect target_dt < now and publish
                    # immediately after warmup (graceful degradation).
                    up_h, up_m = peak_h, 0
                    logger.info(
                        "[%s] Recovery slot target: peak %02d:00 ≤ completion ~%02d:00 → "
                        "peak passed, will publish immediately after generation",
                        slug, peak_h, est_comp_hour,
                    )
            else:
                # ── Immediate mode: use scheduled + pipeline (no peak targeting) ──
                up_minutes = chosen_time + ESTIMATED_PIPELINE_MINUTES
                up_h = min(up_minutes // 60, 23)
                up_m = min(up_minutes % 60, 59)

            scheduled_str = f"{today} {scheduled_h:02d}:{scheduled_m:02d}:00"

            # ── v11: Snap target_upload_at into nearest upload window ──
            upload_windows = cfg.get("upload_windows")
            if not upload_windows:
                ws = cfg.get("upload_window_start", 9)
                we = cfg.get("upload_window_end", 11)
                upload_windows = [{"start": ws, "end": we}]
            in_window = any(
                w["start"] <= up_h < w["end"] for w in upload_windows
            )
            # Capture chosen window for planned_slot storage
            chosen_ws = upload_windows[0]["start"] if upload_windows else 9
            chosen_we = upload_windows[0]["end"] if upload_windows else 11
            if not in_window:
                # Find nearest window
                best_w = upload_windows[0]
                best_dist = 100
                for w in upload_windows:
                    dist = min(abs(up_h - w["start"]), abs(up_h - (w["end"] - 1)))
                    if dist < best_dist:
                        best_dist = dist
                        best_w = w
                up_h = best_w["start"]
                chosen_ws = best_w["start"]
                chosen_we = best_w["end"]
                logger.info(
                    "[%s] Recovery slot: snapped upload to window %02d:00-%02d:00",
                    slug, best_w["start"], best_w["end"],
                )
            else:
                # Find which window up_h falls into
                for w in upload_windows:
                    if w["start"] <= up_h < w["end"]:
                        chosen_ws = w["start"]
                        chosen_we = w["end"]
                        break
            upload_str = f"{today} {up_h:02d}:{up_m:02d}:00"

            try:
                # Determine source_mode for this recovery slot
                slot_mode = recovery_modes[i] if i < len(recovery_modes) else "original"
                # Compute target_public_at: use peak info for scheduled channels
                tp_at = f"{today} {up_h:02d}:{up_m:02d}:00" if is_scheduled else None
                slot_id = db.create_planned_slot(
                    channel_id=channel_id,
                    date_key=today,
                    scheduled_at=scheduled_str,
                    target_upload_at=upload_str,
                    slot_position=active_count + i + 1,
                    source_mode=slot_mode,
                    target_public_at=tp_at,
                    upload_window_start=chosen_ws,
                    upload_window_end=chosen_we,
                )

                if slot_id is None or slot_id < 0:
                    # Colisión UNIQUE no resuelta (carrera con otro plan): el target
                    # ya está ocupado por un slot activo. No es un fallo.
                    logger.info(
                        "[%s] Recovery slot omitido: target %s ya ocupado por otro slot activo",
                        slug, tp_at,
                    )
                    existing_times.append(chosen_time)
                    continue

                existing_times.append(chosen_time)
                created_slots.append({
                    "slot_id": slot_id,
                    "scheduled_at": scheduled_str,
                    "target_upload_at": upload_str,
                    "source": source,
                    "source_mode": slot_mode,
                })

                logger.info(
                    "[%s] Recovery slot #%d created: gen=%02d:%02d upload=%02d:%02d source=%s mode=%s",
                    slug, slot_id,
                    scheduled_h, scheduled_m, up_h, up_m, source, slot_mode,
                )

            except sqlite3.IntegrityError as exc:
                # Colisión esperada con uq_active_planned_public_target: ya existe
                # un slot activo del mismo canal con ese target_public_at (lo ocupó
                # un slot 'running' o un plan concurrente). Saltar en vez de abortar
                # el batch o emitir una alerta crítica por una condición normal.
                logger.info(
                    "[%s] Recovery slot skipped (target activo ya ocupado): %s",
                    slug, exc,
                )
            except Exception as exc:
                logger.error(
                    "[%s] Failed to create recovery slot: %s", slug, exc,
                )

        if created_slots:
            result["recovered_count"] += len(created_slots)
            result["channels_affected"].append(slug)
            result["details"].append({
                "channel_id": channel_id,
                "slug": slug,
                "target": target,
                "published": published_today,
                "active_planned": active_count,
                "missing": missing,
                "recovered": len(created_slots),
                "slots": created_slots,
            })

    if result["recovered_count"] > 0:
        logger.info(
            "Recovery complete: %d slots across %d channels: %s",
            result["recovered_count"],
            len(result["channels_affected"]),
            ", ".join(result["channels_affected"]),
        )
    else:
        logger.debug("Recovery check: all channels on track")

    return result


# ── Convenience alias ────────────────────────────────────────────
run_recovery = auto_recover_missing_publications
