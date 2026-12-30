"""Extended Database class for Autotube v2 panel.

Adds channel management, video scene tracking, and generation jobs
on top of the existing Database class.
"""

import importlib
import json
import logging
import sqlite3
import os
import threading
from datetime import datetime, timedelta, timezone as _dt_timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Optional

from config.settings import DATABASE_PATH
from database.db import Database, init_db as _init_db

logger = logging.getLogger(__name__)

# ── Published status verification (FREE channel-wall scraping) ────
# Videos uploaded with scheduledPublishTime (publishAt) are set to
# 'uploaded_private' with a future target_public_at. When that time
# passes, a background thread checks the channel's PUBLIC RSS feed
# (quota-free, no API). If the video appears there → it is public → mark
# it. If absent → retry on a fixed interval, and raise a system alert once
# the video has been missing past a grace window (_PUBLISH_GRACE_MINUTES).
_PUBLISH_VERIFY_LOCK = threading.Lock()
_PUBLISH_VERIFY_INFLIGHT: set = set()   # video ids being verified right now
_PUBLISH_RETRY_MINUTES = 20             # fixed interval between wall-scrape checks
_PUBLISH_GRACE_MINUTES = 180            # grace window past reference time before raising alert
# ago 2026 (antiban): tope de reintentos de verificación por vídeo. Comportamiento
# humano: máximo 3 intentos (3 × 20 min = ~1h) y se desiste — comprobación final
# vía yt-dlp (0 cuota) y alerta `publish_verify_exhausted`. NUNCA un bucle de
# peticiones contra YouTube; el vídeo queda marcado para revisión del operador.
_PUBLISH_VERIFY_MAX_RETRIES = 3
# Cooldown tras desistir (antiban, ago 2026): el vídeo desistido NO se vuelve a
# verificar durante esta ventana (24h). Sin esto, _maybe_trigger_publish_verification
# re-dispara cada 5 min indefinidamente (published_retry_at queda en el pasado y
# published_verified_at en NULL), martilleando YouTube con wall-scrapes + yt-dlp.
# El repack (con cuota libre) re-programa el vídeo a futuro; al pasar el nuevo
# target, la verificación se reanuda de forma natural.
_PUBLISH_DESIST_COOLDOWN_MINUTES = 1440
_CHANNEL_LAST_VERIFY: dict[str, datetime] = {}  # per-channel rate-limit: last trigger time
_CHANNEL_VERIFY_COOLDOWN = 120          # seconds — min gap between verifications per channel


def _parse_utc_datetime(raw) -> Optional[datetime]:
    """Parse an ISO/RFC3339 timestamp into an aware UTC datetime, or None."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt_timezone.utc)
        return dt.astimezone(_dt_timezone.utc)
    except (ValueError, TypeError):
        return None


def _format_local(dt: datetime, tz_name: str) -> Optional[str]:
    """Render an aware datetime in the given IANA timezone for human logs."""
    if dt is None:
        return None
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        return None


def _ytdlp_confirm_public(yt_video_id: str, channel_slug: str = "") -> Optional[bool]:
    """Confirma (0 cuota) si un vídeo está público vía watch-page.

    Devuelve True/False, o None si el estado no se pudo determinar (gateway
    caído). En un canal gestionado NUNCA se usa yt-dlp local.
    """
    try:
        from api.services.egress_client import get_egress_client
        _client = get_egress_client(channel_slug) if channel_slug else None
    except Exception:  # noqa: BLE001
        return None

    if _client is not None:
        try:
            res = _client.ytdlp("watch_status", {"yt_id": yt_video_id})
        except Exception:  # noqa: BLE001
            return None
        if not res.get("ok"):
            return None
        return (res.get("result") or {}).get("status") == "available"

    import subprocess
    try:
        out = subprocess.run(
            ["yt-dlp", "--skip-download", "--no-warnings", "--print", "%(id)s",
             f"https://www.youtube.com/watch?v={yt_video_id}"],
            capture_output=True, text=True, timeout=30,
        )
        return out.returncode == 0 and out.stdout.strip() == yt_video_id
    except Exception:
        return False


def _verify_published_status_bg(video_id: int, channel_slug: str, yt_video_id: str):
    """Background verification via FREE channel-wall scraping (public RSS feed).

    Replaces the old YouTube Data API check (videos.list part=status, 1 unit)
    and the "force go_public" fallback (videos.update, 50 units). Zero quota.

    Logic:
      - Fetch the channel's public RSS feed (most recent ~15 uploads).
      - If yt_video_id is present → video is PUBLIC → mark it published.
      - If absent → schedule a fixed 20-min retry. Once the video has been
        missing longer than _PUBLISH_GRACE_MINUTES past its reference time
        (target_public_at, or uploaded_at for orphaned videos), raise a system
        alert so an operator can investigate the root cause.

    Rich logging is emitted at every decision point (target vs now in UTC,
    retry count, feed size, elapsed time) so the alert can point at the log
    for meaningful debugging info.
    """
    vlog = logger.getChild("publish_verify")

    # ═══ Dedup guard ══════════════════════════════════════════════════
    with _PUBLISH_VERIFY_LOCK:
        if video_id in _PUBLISH_VERIFY_INFLIGHT:
            vlog.debug("[%s] Verify #%d already in-flight — skipping", channel_slug, video_id)
            return
        _PUBLISH_VERIFY_INFLIGHT.add(video_id)

    try:
        now_utc = datetime.now(_dt_timezone.utc)
        db = ExtendedDatabase()
        video = db.get_video(video_id) or {}

        # ── Hold de emergencia (antiban, ago 2026): vídeo retenido a Privado ──
        # Si existe publish_hold_done_{yt_id}, el vídeo fue puesto en 'Privado
        # sin programar' (0 cuota) durante una agotación de cuota para evitar el
        # patrón de ráfaga. No está público POR DISEÑO: verificar y alertar
        # (publish_not_detected / publish_verify_exhausted) sería un falso
        # positivo. El marcador se limpia en publish_repack al re-programar, así
        # que la verificación se reanuda cuando el vídeo vuelve a tener un
        # target real.
        if yt_video_id:
            try:
                if db.get_system_state(f"publish_hold_done_{yt_video_id}"):
                    vlog.info(
                        "[%s] Video #%d (yt=%s) retenido (hold de emergencia) — "
                        "verificación omitida",
                        channel_slug, video_id, yt_video_id,
                    )
                    return
            except Exception as _hold_exc:
                vlog.debug("[%s] hold check skipped: %s", channel_slug, _hold_exc)

        # ── Resolve the channel timezone for human-readable logs ──
        tz_name = "UTC"
        try:
            from config.config_bridge import get_channel_config
            cfg = get_channel_config(channel_slug)
            tz_name = getattr(cfg, "PUBLISH_TIMEZONE", "Europe/Madrid") or "Europe/Madrid"
        except Exception:
            tz_name = "Europe/Madrid"

        vlog.info(
            "[%s] 🔎 Wall-scrape verify for video #%d (yt=%s) — now=%s UTC (%s)",
            channel_slug, video_id, yt_video_id, now_utc.isoformat(),
            _format_local(now_utc, tz_name),
        )

        # ── Resolve the channel_id needed for the RSS feed ──
        channel_id = None
        try:
            ch = db.get_channel_by_slug(channel_slug)
            channel_id = ch.get("yt_channel_id") if ch else None
        except Exception as exc:
            vlog.warning("[%s] Could not resolve channel row for #%d: %s",
                         channel_slug, video_id, str(exc)[:200])

        if not channel_id:
            vlog.warning(
                "[%s] No yt_channel_id for #%d (yt=%s) — cannot scrape wall; retry in %dmin",
                channel_slug, video_id, yt_video_id, _PUBLISH_RETRY_MINUTES,
            )
            _schedule_publish_retry(video_id, _PUBLISH_RETRY_MINUTES)
            return

        # ── Free wall scrape (RSS) ──
        public_ids = {}
        try:
            from pipeline.youtube_wall_scraper import FeedUnavailable
            from api.services.egress_client import get_egress_client
            _client = get_egress_client(channel_slug) if channel_slug else None
            if _client is not None:
                _rss = _client.ytdlp("rss", {"channel_id": channel_id})
                if not _rss.get("ok"):
                    raise RuntimeError(_rss.get("error", "rss vía gateway falló"))
                public_ids = _rss.get("result") or {}
            else:
                from pipeline.youtube_wall_scraper import fetch_channel_public_video_ids
                public_ids = fetch_channel_public_video_ids(
                    channel_id, raise_on_http_error=True
                )
        except FeedUnavailable as exc:
            # Feed down is not evidence that the video is private. Reintentar
            # sin consumir el presupuesto de 3 intentos (el 404/500 duró días
            # en oct 2026 y agotó verificaciones de vídeos que sí eran públicos).
            vlog.warning(
                "[%s] RSS feed DOWN for #%d: %s — retry in %dmin (no retry consumed)",
                channel_slug, video_id, str(exc)[:200], _PUBLISH_RETRY_MINUTES,
            )
            _schedule_publish_retry(
                video_id, _PUBLISH_RETRY_MINUTES, count_attempt=False
            )
            return
        except Exception as exc:
            vlog.warning("[%s] Wall-scrape exception for #%d: %s — retry in %dmin",
                         channel_slug, video_id, str(exc)[:200], _PUBLISH_RETRY_MINUTES)
            _schedule_publish_retry(video_id, _PUBLISH_RETRY_MINUTES)
            return

        # ── Found in the feed → public ──
        if yt_video_id in public_ids:
            published_at = public_ids.get(yt_video_id)
            _mark_video_published(video_id, channel_slug, yt_video_id, published_at=published_at)
            return

        # ── Not public yet — compute elapsed vs reference time ──
        # Reference: target_public_at for warming videos, uploaded_at for orphaned.
        ref_str = video.get("target_public_at") or video.get("uploaded_at")
        ref_dt = _parse_utc_datetime(ref_str)
        elapsed_min = None
        if ref_dt is not None:
            elapsed_min = (now_utc - ref_dt).total_seconds() / 60.0

        retry_count = _get_retry_count(video_id)

        vlog.info(
            "[%s] Video #%d (yt=%s) NOT yet public — feed=%d entries | "
            "ref=%s (%s) | now=%s | elapsed=%.1fmin | retries=%d",
            channel_slug, video_id, yt_video_id, len(public_ids),
            ref_str, _format_local(ref_dt, tz_name) if ref_dt else "?",
            now_utc.isoformat(),
            elapsed_min if elapsed_min is not None else -1.0,
            retry_count,
        )

        # ── RSS blind spot: fuera del feed → confirmación vía yt-dlp (0 cuota) ──
        # Si el vídeo lleva pasado el grace period y no aparece en el feed (el
        # feed RSS solo conserva ~15 entradas), la watch page con yt-dlp decide:
        # público → marcar publicado; no público → alerta (flujo previo).
        if elapsed_min is not None and elapsed_min >= _PUBLISH_GRACE_MINUTES:
            try:
                _confirmed = _ytdlp_confirm_public(yt_video_id, channel_slug)
                if _confirmed is True:
                    vlog.info(
                        "[%s] ✅ Video #%d (yt=%s) confirmado público vía watch-page "
                        "(fallback: feed RSS limitado a ~15 entradas)",
                        channel_slug, video_id, yt_video_id,
                    )
                    _mark_video_published(video_id, channel_slug, yt_video_id)
                    return
                if _confirmed is None:
                    vlog.warning(
                        "[%s] confirmación de publicación no disponible (gateway) — "
                        "retry in %dmin", channel_slug, _PUBLISH_RETRY_MINUTES,
                    )
                    _schedule_publish_retry(video_id, _PUBLISH_RETRY_MINUTES)
                    return
            except Exception as yt_exc:
                vlog.debug("[%s] watch-page fallback skipped: %s", channel_slug, yt_exc)

        # ── Raise system alert once grace period is exceeded ──
        if elapsed_min is not None and elapsed_min >= _PUBLISH_GRACE_MINUTES:
            _raise_publish_not_detected_alert(
                video_id, channel_slug, yt_video_id, channel_id,
                ref_str, elapsed_min, retry_count, len(public_ids),
            )

        _schedule_publish_retry(video_id, _PUBLISH_RETRY_MINUTES)

    finally:
        with _PUBLISH_VERIFY_LOCK:
            _PUBLISH_VERIFY_INFLIGHT.discard(video_id)


def _mark_video_published(video_id: int, channel_slug: str, yt_video_id: str,
                          published_at: Optional[str] = None):
    """Update DB: mark video as published after the wall scrape confirms it's public."""
    vlog = logger.getChild("publish_verify")

    db = ExtendedDatabase()
    now_iso = datetime.now(_dt_timezone.utc).isoformat()

    try:
        video = db.get_video(video_id)
        target = video.get("target_public_at") if video else None

        db.update_video(
            video_id,
            status="published",
            privacy_status="public",
            published_at=published_at or target or now_iso,
            published_verified_at=now_iso,
        )
        vlog.info(
            "[%s] ✅ Video #%d confirmed public (yt=%s) at %s",
            channel_slug, video_id, yt_video_id,
            published_at or target or now_iso,
        )
    except Exception as e:
        vlog.error("[%s] Failed to update video #%d: %s",
                   channel_slug, video_id, e)


def _raise_publish_not_detected_alert(video_id: int, channel_slug: str,
                                      yt_video_id: str, channel_id: str,
                                      ref_str: str, elapsed_min: float,
                                      retry_count: int, feed_entries: int):
    """Raise a system alert: video has not appeared public past the grace window.

    The alert message points the operator at the 'autotube.publish_verify' log
    for the rich per-check info (target vs now, retries, feed size, elapsed).
    """
    vlog = logger.getChild("publish_verify")
    try:
        from api.services.lifecycle_monitor import create_alert

        db = ExtendedDatabase()
        video = db.get_video(video_id) or {}
        channel_db_id = video.get("channel_id")
        title = (video.get("titulo_final") or f"Video #{video_id}")[:60]

        message = (
            f"No se detectó público tras {elapsed_min:.0f} min del target ({ref_str}). "
            f"yt={yt_video_id} | channel_id={channel_id} | retries={retry_count} | "
            f"feed_entries={feed_entries}. "
            "Revisar logs 'autotube.publish_verify' para el detalle por chequeo."
        )
        metadata = {
            "video_id": video_id,
            "yt_video_id": yt_video_id,
            "channel_slug": channel_slug,
            "channel_id": channel_id,
            "reference_at": ref_str,
            "elapsed_minutes": round(elapsed_min, 1),
            "retry_count": retry_count,
            "feed_entries": feed_entries,
        }
        alert_id = create_alert(
            db,
            entity_type="video",
            entity_id=video_id,
            channel_id=channel_db_id,
            alert_type="publish_not_detected",
            severity="warning",
            title=f"Video '{title}' no aparece público en el canal",
            message=message,
            metadata=metadata,
        )
        if alert_id:
            vlog.warning(
                "[%s] ⚠️ Alert #%d: video #%d not public after %.0f min (yt=%s)",
                channel_slug, alert_id, video_id, elapsed_min, yt_video_id,
            )
        else:
            vlog.info("[%s] Alert for #%d already exists (dedup) — not re-created",
                      channel_slug, video_id)
    except Exception as e:
        vlog.error("[%s] Failed to raise alert for #%d: %s",
                   channel_slug, video_id, str(e)[:200])


def _schedule_publish_retry(video_id: int, delay_minutes: int,
                            count_attempt: bool = True):
    """Schedule a retry verification in `delay_minutes` minutes.

    Anti-bucle (antiban, ago 2026): comportamiento humano — máximo
    _PUBLISH_VERIFY_MAX_RETRIES intentos (~1h) y si no se confirma se DESISTE:
    comprobación final vía yt-dlp (0 cuota, cubre el punto ciego del feed RSS)
    y, si sigue sin aparecer, alerta `publish_verify_exhausted` + se deja de
    consultar YouTube. El vídeo queda marcado para revisión del operador.
    """
    db = ExtendedDatabase()
    if count_attempt and _get_retry_count(video_id) >= _PUBLISH_VERIFY_MAX_RETRIES:
        vlog = logger.getChild("publish_verify")
        video = db.get_video(video_id)
        yt_video_id = (video or {}).get("yt_video_id") or ""
        slug = (video or {}).get("canal") or (video or {}).get("channel_slug") or "?"
        vlog.warning(
            "Video #%d: verificación alcanzó el tope de %d reintentos — desistiendo",
            video_id, _PUBLISH_VERIFY_MAX_RETRIES,
        )
        # ── Última comprobación 0-cuota: si está público, marcarlo (no alertar) ──
        try:
            if yt_video_id and _ytdlp_confirm_public(yt_video_id):
                vlog.info(
                    "[%s] ✅ Video #%d confirmado público vía yt-dlp en el último intento",
                    slug, video_id,
                )
                _mark_video_published(video_id, slug, yt_video_id)
                return
        except Exception as _yt_final:
            vlog.debug("yt-dlp final check skipped: %s", _yt_final)
        # ── Desistir: alerta + detener (no más peticiones contra YouTube) ──
        try:
            from api.services.lifecycle_monitor import create_alert
            retry_count = _get_retry_count(video_id)
            target_txt = (video or {}).get("target_public_at") or "—"
            create_alert(
                db,
                entity_type="video", entity_id=video_id,
                channel_id=(video or {}).get("channel_id"),
                alert_type="publish_verify_exhausted",
                severity="warning",
                title=f"Vídeo #{video_id} sin confirmar tras {_PUBLISH_VERIFY_MAX_RETRIES} intentos",
                message=(
                    f"La verificación de publicación (wall-scrape RSS) desistió tras "
                    f"{retry_count} reintentos sin encontrar el vídeo público "
                    f"(yt={yt_video_id or '?'}, canal={slug}).\n"
                    f"target_public_at: {target_txt}\n"
                    f"El check final yt-dlp (0 cuota) tampoco lo confirmó público.\n"
                    f"Puede estar aún procesándose, ser privado, haberse eliminado, o "
                    f"haber quedado fuera del feed RSS. Revisa en YouTube Studio el "
                    f"estado real (watch: https://youtube.com/watch?v={yt_video_id or '?'}) "
                    f"y resuélvelo manualmente."
                ),
                metadata={
                    "video_id": video_id,
                    "slug": slug,
                    "yt_video_id": yt_video_id,
                    "channel_id": (video or {}).get("channel_id"),
                    "retry_count": retry_count,
                    "target_public_at": target_txt,
                    "final_ytdlp_check": "negative",
                },
            )
        except Exception as _al_exc:
            vlog.warning("publish_verify_exhausted alert failed: %s", _al_exc)
        # ── Cooldown de desistencia (antiban, ago 2026): detener el re-disparo ──
        # Sin este backoff el bucle de 5 min re-dispara la verificación para
        # siempre. Fijamos el próximo intento a _PUBLISH_DESIST_COOLDOWN_MINUTES
        # vista: si el vídeo se re-programa (repack con cuota libre), su
        # target_public_at pasa a futuro y la verificación se reanuda cuando
        # llegue; si no, no se vuelve a consultar YouTube hasta pasado el
        # cooldown.
        try:
            desist_at = datetime.now(_dt_timezone.utc) + timedelta(minutes=_PUBLISH_DESIST_COOLDOWN_MINUTES)
            with db._connect() as conn:
                conn.execute(
                    "UPDATE videos SET published_retry_at = ? WHERE id = ?",
                    (desist_at.isoformat(), video_id),
                )
                conn.commit()
            vlog.info(
                "Video #%d: cooldown de desistencia aplicado (próximo intento en %d min)",
                video_id, _PUBLISH_DESIST_COOLDOWN_MINUTES,
            )
        except Exception as _cd_exc:
            vlog.debug("desist cooldown update failed: %s", _cd_exc)
        return
    retry_at = datetime.now(_dt_timezone.utc) + timedelta(minutes=delay_minutes)
    with db._connect() as conn:
        conn.execute(
            "UPDATE videos SET published_retry_at = ?, "
            "published_retry_count = COALESCE(published_retry_count, 0) + ? "
            "WHERE id = ?",
            (retry_at.isoformat(), 1 if count_attempt else 0, video_id),
        )
        conn.commit()


def _get_retry_count(video_id: int) -> int:
    """Count existing verification retries for this video."""
    db = ExtendedDatabase()
    with db._connect() as conn:
        row = conn.execute(
            "SELECT published_retry_count FROM videos WHERE id = ?",
            (video_id,),
        ).fetchone()
        return int(row[0]) if row and row[0] else 0


def _maybe_trigger_publish_verification(video: dict):
    """Check if a warming video should trigger a (quota-free) wall-scrape check.

    Conditions:
    - target_public_at is in the past (YouTube should have published by now)
    - Not already being verified (in-flight set)
    - No retry pending (published_retry_at is NULL or in the past)
    - Has a valid yt_video_id

    If all conditions met, spawns a daemon thread that scrapes the channel's
    public RSS feed to detect whether the video is public.
    """
    target_str = video.get("target_public_at")
    yt_video_id = video.get("yt_video_id")
    channel_slug = video.get("channel_slug", "")
    video_id = video.get("video_id")
    retry_at_str = video.get("published_retry_at")
    verified_at_str = video.get("published_verified_at")
    
    if not target_str or not yt_video_id or not video_id:
        return  # can't verify without these

    # ── Vídeos retenidos (hold a Privado por cuota agotada): NO verificar ──
    # (ago 2026) Cuando el repack no puede reprogramar (cuota agotada) el hold
    # pone el vídeo en Privado sin programar (marcador publish_hold_done_{yt_id}).
    # Su target_public_at puede quedar vencido en DB, pero el vídeo está PRIVADO
    # a propósito: verificar generaría alertas publish_not_detected falsas y
    # martillearía el wall-scrape sin sentido. Se reanuda solo tras el repack
    # (el repack re-programa el target y el vídeo vuelve a 'calentando' real).
    try:
        db = ExtendedDatabase()
        with db._connect() as _vconn:
            _held = _vconn.execute(
                "SELECT 1 FROM system_state WHERE key = ?",
                (f"publish_hold_done_{yt_video_id}",),
            ).fetchone()
        if _held:
            vlog = logger.getChild("publish_verify")
            vlog.debug(
                "Video #%d (yt=%s): retenido (hold a Privado) — verificación omitida",
                video_id, yt_video_id,
            )
            return
    except Exception:
        pass
    
    # Parse target_public_at
    try:
        # Handle ISO8601 with TZ offset
        target_dt = datetime.fromisoformat(str(target_str).replace("Z", "+00:00").replace(" ", "T"))
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=_dt_timezone.utc)
    except (ValueError, TypeError):
        return
    
    # ── Only verify if target has passed ──
    now_utc = datetime.now(_dt_timezone.utc)
    if target_dt > now_utc:
        return  # not time yet
    
    # ── Rate-limit: max 1 verification trigger per channel per cycle ──
    # Prevents N concurrent threads from scraping the same channel feed
    # when multiple videos on the same channel are all warming.
    if channel_slug:
        last = _CHANNEL_LAST_VERIFY.get(channel_slug)
        if last and (now_utc - last).total_seconds() < _CHANNEL_VERIFY_COOLDOWN:
            return  # wait for next cycle
        _CHANNEL_LAST_VERIFY[channel_slug] = now_utc
    
    # ── Don't verify if already confirmed ──
    if verified_at_str:
        return
    
    # ── Respect retry schedule ──
    if retry_at_str:
        try:
            retry_dt = datetime.fromisoformat(str(retry_at_str).replace("Z", "+00:00").replace(" ", "T"))
            if retry_dt.tzinfo is None:
                retry_dt = retry_dt.replace(tzinfo=_dt_timezone.utc)
            if retry_dt > now_utc:
                return  # retry not due yet
        except (ValueError, TypeError):
            pass
    
    # ── Don't verify if already in-flight ──
    with _PUBLISH_VERIFY_LOCK:
        if video_id in _PUBLISH_VERIFY_INFLIGHT:
            return
    
    # ── Spawn daemon thread ──
    vlog = logger.getChild("publish_verify")
    vlog.info(
        "[%s] Triggering publish verification for video #%d (target was %s, now %s)",
        channel_slug, video_id,
        target_dt.strftime("%H:%M"),
        now_utc.strftime("%H:%M"),
    )
    t = threading.Thread(
        target=_verify_published_status_bg,
        args=(video_id, channel_slug, yt_video_id),
        daemon=True,
    )
    t.start()


def _maybe_trigger_orphaned_verification(video_id: int, channel_slug: str, yt_video_id: str):
    """Verify an orphaned 'uploaded' video that has no target_public_at.

    These are videos uploaded in 'immediate' mode that were never transitioned
    to 'published' (and may still be unlisted/private on YT). Unlike warming
    videos, we don't check target_public_at — we verify if uploaded_at is old
    enough (>1h) to give YouTube time to finish processing, then scrape the
    channel wall. An unlisted video will never appear in the public feed, so
    after the grace window it will raise a system alert for investigation
    (shared root cause with the warming flow).
    """
    now_utc = datetime.now(_dt_timezone.utc)
    
    # ── Rate-limit: max 1 orphan verification per channel per cycle ──
    orphan_key = f"{channel_slug}_orphan"
    last = _CHANNEL_LAST_VERIFY.get(orphan_key)
    if last and (now_utc - last).total_seconds() < _CHANNEL_VERIFY_COOLDOWN:
        return
    _CHANNEL_LAST_VERIFY[orphan_key] = now_utc
    
    # ── Don't verify if already in-flight ──
    with _PUBLISH_VERIFY_LOCK:
        if video_id in _PUBLISH_VERIFY_INFLIGHT:
            return
        _PUBLISH_VERIFY_INFLIGHT.add(video_id)
    
    # ── Only verify if uploaded >1h ago (let YouTube finish processing) ──
    db = ExtendedDatabase()
    video = db.get_video(video_id)

    # ── Skip unlisted videos with no scheduled publish ────────────────
    # An 'unlisted' video never appears in the public wall feed, so the
    # quota-free wall-scrape verification can never confirm it and would
    # raise a perpetual false `publish_not_detected` alert. Only verify
    # videos that were actually meant to go public (scheduled warm-ups).
    if video and not video.get("target_public_at") and \
            str(video.get("privacy_status", "")).lower() == "unlisted":
        with _PUBLISH_VERIFY_LOCK:
            _PUBLISH_VERIFY_INFLIGHT.discard(video_id)
        return

    uploaded_at = video.get("uploaded_at") if video else None
    if uploaded_at:
        try:
            up_dt = datetime.fromisoformat(str(uploaded_at).replace("Z", "+00:00").replace(" ", "T"))
            if up_dt.tzinfo is None:
                up_dt = up_dt.replace(tzinfo=_dt_timezone.utc)
            if (now_utc - up_dt).total_seconds() < 3600:
                with _PUBLISH_VERIFY_LOCK:
                    _PUBLISH_VERIFY_INFLIGHT.discard(video_id)
                return  # too recent, wait
        except (ValueError, TypeError):
            pass
    
    vlog = logger.getChild("publish_verify")
    vlog.info(
        "[%s] 🔍 Orphaned video #%d (yt=%s) — triggering verification",
        channel_slug, video_id, yt_video_id,
    )
    t = threading.Thread(
        target=_verify_published_status_bg,
        args=(video_id, channel_slug, yt_video_id),
        daemon=True,
    )
    t.start()


SCHEMA_V2_PATH = Path(__file__).parent / "schema_v2.sql"


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def normalize_media_paths(conn, logger):
    """Idempotent: normalize video_path, thumbnail_path, and image_path to
    project-root-relative form (e.g. 'output/videos/foo.mp4').

    Converts absolute paths under the project root (like
    /root/autotube/output/...) to relative form, removes duplicate
    'output/' prefixes, and leaves external paths (/tmp/...) as-is.
    """
    pr = str(PROJECT_ROOT)

    def _normalize(stored):
        if not stored or not isinstance(stored, str):
            return stored
        # Already relative: nothing to do.
        if not stored.startswith("/"):
            # Strip accidental 'output/output/…' double prefix
            if stored.startswith("output/output/"):
                return stored[len("output/"):]
            return stored
        # Absolute path under project root → relativize
        if stored.startswith(pr):
            return Path(stored).relative_to(pr).as_posix()
        # External absolute path (e.g. /tmp/…) → keep as-is
        return stored

    updates = 0
    for table, col, id_col in [
        ("videos", "video_path", "id"),
        ("videos", "thumbnail_path", "id"),
        ("scenes", "image_path", "id"),
    ]:
        # Skip tables that don't exist yet
        exists = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()[0]
        if not exists:
            continue

        rows = conn.execute(
            f"SELECT {id_col}, {col} FROM {table} WHERE {col} IS NOT NULL AND {col} != '' AND {col} != 'pending'"
        ).fetchall()
        for row in rows:
            old = row[col]
            new = _normalize(old)
            if new != old:
                conn.execute(
                    f"UPDATE {table} SET {col} = ? WHERE {id_col} = ?",
                    (new, row[id_col]),
                )
                updates += 1

    if updates:
        logger.info("Migration: normalized %d media paths to relative form", updates)


def _rel_media_path(path) -> str:
    """Normaliza una ruta de media a forma relativa al proyecto.

    Acepta rutas absolutas bajo ``PROJECT_ROOT`` (las relativiza) y devuelve las
    relativas tal cual (quitando el doble prefijo ``output/output/``). Rutas
    externas (p.ej. ``/tmp/...``) se devuelven sin tocar. Fuente única para que
    los locks de media y el preflight comparen en el mismo espacio.
    """
    if not path or not isinstance(path, str):
        return str(path) if path is not None else ""
    pr = str(PROJECT_ROOT)
    if not path.startswith("/"):
        if path.startswith("output/output/"):
            return path[len("output/"):]
        return path
    if path.startswith(pr):
        try:
            return Path(path).relative_to(pr).as_posix()
        except ValueError:
            return path
    return path


def normalize_reach_date(value) -> str:
    """Normaliza la fecha del Reporting API a ISO ``YYYY-MM-DD``.

    El CSV real de YouTube llega como ``YYYYMMDD``; los tests y el resto del
    código usan ISO. Sin normalizar, ``date >= date('now', '-30 days')`` compara
    formatos distintos y el filtro del embudo no aplica (bug de medición).
    """
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[0:4]}-{text[4:6]}-{text[6:8]}"
    return text


def migrate_v2(db_path: str = None):
    """Run v2 schema migration (idempotent)."""
    import logging
    logger = logging.getLogger(__name__)
    
    if db_path is None:
        db_path = str(DATABASE_PATH)
    
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    
    # Run new schema
    if SCHEMA_V2_PATH.exists():
        with open(SCHEMA_V2_PATH) as f:
            conn.executescript(f.read())
    
    # Add new columns to videos (idempotent via try/except)
    new_columns = [
        ("status", "TEXT DEFAULT 'draft'"),
        ("progress", "INTEGER DEFAULT 0"),
        ("progress_phase", "TEXT"),
        ("description", "TEXT"),
        ("tags_json", "TEXT"),
        ("title_options", "TEXT"),
        ("channel_id", "INTEGER REFERENCES channels(id)"),
        ("checkpoint_data", "TEXT DEFAULT '{}'"),
        ("timing_data", "TEXT DEFAULT '{}'"),
        # ── Scheduled publishing (v7 migration) ──
        ("publish_mode", "TEXT DEFAULT 'immediate'"),
        ("target_public_at", "TIMESTAMP"),
        ("published_at", "TIMESTAMP"),
        ("peak_source", "TEXT"),
        ("auto_playlist_id", "INTEGER"),
        ("auto_playlist_name", "TEXT"),
        ("target_playlist_id", "INTEGER REFERENCES youtube_playlists(id)"),
        ("target_playlist_slug", "TEXT"),
        ("manual_altered_content_done", "INTEGER DEFAULT 0"),
        ("manual_end_screens_done", "INTEGER DEFAULT 0"),
        # ── Generation lifecycle timestamps ──
        ("generation_started_at", "TIMESTAMP"),
        ("generation_finished_at", "TIMESTAMP"),
        ("scheduled_upload_at", "TEXT"),
        # ── Marathon mode (v1.0) ──
        ("is_marathon", "INTEGER DEFAULT 0"),
        ("marathon_config", "TEXT"),
        # ── Egress aislado (transferencia al VPS) ──
        ("egress_transfer_state", "TEXT"),       # transferring | staged | done
        ("vps_staged_path", "TEXT"),             # ruta del archivo en el VPS
        # Idempotencia de subida delegada (nov 2026): evita duplicados si el
        # server cae entre el upload del gateway y el UPDATE de la DB.
        ("egress_upload_ref", "TEXT"),
        ("egress_upload_state", "TEXT"),         # pending | uploading | done | failed
        ("egress_remote_video_id", "TEXT"),
    ]
    existing = {row[1] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
    for col_name, col_def in new_columns:
        if col_name not in existing:
            try:
                conn.execute(f"ALTER TABLE videos ADD COLUMN {col_name} {col_def}")
            except sqlite3.OperationalError:
                pass

    # Add bloques_json column to scripts (v2 migration)
    existing_scripts = {row[1] for row in conn.execute("PRAGMA table_info(scripts)").fetchall()}
    if "bloques_json" not in existing_scripts:
        try:
            conn.execute("ALTER TABLE scripts ADD COLUMN bloques_json TEXT")
            logger.info("Migration: added bloques_json column to scripts")
        except sqlite3.OperationalError:
            pass

    # Add profile columns to channels (idempotent)
    profile_columns = [
        ("description", "TEXT"),
        ("banner_url", "TEXT"),
        ("avatar_url", "TEXT"),
        ("yt_channel_id", "TEXT"),
        ("yt_channel_url", "TEXT"),
        # ── Egress aislado por canal (nov 2026) ──────────────────────────
        # La marca durable vive aquí, no solo en config/egress_agents.json:
        # si el JSON secreto se pierde, el canal SIGUE bloqueado (fail-closed).
        ("egress_managed", "INTEGER NOT NULL DEFAULT 0"),
        ("egress_mode", "TEXT"),
        ("egress_expected_ip", "TEXT"),
        ("egress_label", "TEXT"),
        ("egress_status", "TEXT DEFAULT 'unmanaged'"),
        ("egress_last_verified_at", "TIMESTAMP"),
        ("egress_last_ip", "TEXT"),
        ("egress_gateway_version", "TEXT"),
        ("egress_notes", "TEXT"),
        # ── Política default-deny por grupos (dic 2026) ──────────────────
        ("egress_group", "TEXT"),
        ("egress_account", "TEXT"),
    ]
    existing_ch = {row[1] for row in conn.execute("PRAGMA table_info(channels)").fetchall()}
    for col_name, col_def in profile_columns:
        if col_name not in existing_ch:
            try:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to channels", col_name)
            except sqlite3.OperationalError:
                pass

    # Run v3 schema (stats history tables + channel_templates)
    schema_v3 = Path(__file__).parent / "schema_v3.sql"
    if schema_v3.exists():
        with open(schema_v3) as f:
            conn.executescript(f.read())
        logger.info("Migration: v3 schema applied")

    # Run v4 schema (shorts tables)
    schema_v4 = Path(__file__).parent / "schema_v4.sql"
    if schema_v4.exists():
        with open(schema_v4) as f:
            conn.executescript(f.read())
        logger.info("Migration: v4 schema applied")

    # Run v5 schema (promotion/lifecycle tables)
    schema_v5 = Path(__file__).parent / "schema_v5.sql"
    if schema_v5.exists():
        with open(schema_v5) as f:
            conn.executescript(f.read())
        logger.info("Migration: v5 schema applied")

    # Run v6 schema (viral mirror support) — idempotent per-column ALTER
    _migrate_v6(conn, logger)

    # Run v7 schema (channel_daily_watchtime for YPP monetization tracking)
    _migrate_v7(conn, logger)

    # Run v8 schema (streaks, badges, system_events for dashboard v3)
    schema_v8 = Path(__file__).parent / "schema_v8.sql"
    if schema_v8.exists():
        with open(schema_v8) as f:
            conn.executescript(f.read())
        logger.info("Migration: v8 schema applied")

    # Run v9 schema (video_asset_history cross-video dedup)
    schema_v9 = Path(__file__).parent / "schema_v9.sql"
    if schema_v9.exists():
        with open(schema_v9) as f:
            conn.executescript(f.read())
        logger.info("Migration: v9 schema applied")

    # Run v10 schema (Smart Scheduling v2: pipeline_phase + peak_ram_mb)
    # Idempotent column additions (ALTER TABLE in SQLite is not idempotent)
    existing_gj_v10 = {row[1] for row in conn.execute("PRAGMA table_info(generation_jobs)").fetchall()}
    v10_gj_columns = [
        ("pipeline_phase", "TEXT DEFAULT NULL"),
    ]
    for col_name, col_def in v10_gj_columns:
        if col_name not in existing_gj_v10:
            try:
                conn.execute(f"ALTER TABLE generation_jobs ADD COLUMN {col_name} {col_def}")
                logger.info("Migration v10: added %s column to generation_jobs", col_name)
            except sqlite3.OperationalError:
                pass

    existing_v_v10 = {row[1] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
    v10_v_columns = [
        ("peak_ram_mb", "INTEGER DEFAULT NULL"),
    ]
    for col_name, col_def in v10_v_columns:
        if col_name not in existing_v_v10:
            try:
                conn.execute(f"ALTER TABLE videos ADD COLUMN {col_name} {col_def}")
                logger.info("Migration v10: added %s column to videos", col_name)
            except sqlite3.OperationalError:
                pass

    # Index for pipeline_phase lookups (idempotent via IF NOT EXISTS)
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_pipeline_phase "
            "ON generation_jobs(pipeline_phase, status)"
        )
    except Exception:
        pass

    # ── channel_tts_lock: cross-process mutex for Kokoro TTS ──
    # Prevents concurrent Kokoro TTS workers on the same channel,
    # which would cause RTF degradation and 600s timeouts.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_tts_lock (
            channel_id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL,
            locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE
        )
    """)
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tts_lock_channel ON channel_tts_lock(channel_id)")
    except Exception:
        pass

    # ── v4.1: Migrate shorts_planning_config to new column schema ──
    _migrate_shorts_planning_config(conn, logger)
    
    # Add target_time column to shorts_schedule (idempotent)
    existing_ss = {row[1] for row in conn.execute("PRAGMA table_info(shorts_schedule)").fetchall()}
    if "target_time" not in existing_ss:
        try:
            conn.execute("ALTER TABLE shorts_schedule ADD COLUMN target_time TEXT")
            logger.info("Migration: added target_time column to shorts_schedule")
        except sqlite3.OperationalError:
            pass

    # Add heartbeat + retry columns to generation_jobs (idempotent)
    existing_gj = {row[1] for row in conn.execute("PRAGMA table_info(generation_jobs)").fetchall()}
    gj_columns = [
        ("last_heartbeat_at", "TIMESTAMP"),
        ("retry_count", "INTEGER DEFAULT 0"),
        ("worker_pid", "INTEGER"),
    ]
    for col_name, col_def in gj_columns:
        if col_name not in existing_gj:
            try:
                conn.execute(f"ALTER TABLE generation_jobs ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to generation_jobs", col_name)
            except sqlite3.OperationalError:
                pass

    # Seed shorts_planning_config for existing channels
    channels = conn.execute("SELECT id, slug FROM channels WHERE active = 1").fetchall()
    for ch in channels:
        exists = conn.execute(
            "SELECT COUNT(*) as c FROM shorts_planning_config WHERE channel_id = ?",
            (ch["id"],),
        ).fetchone()
        if exists["c"] == 0:
            # All channels: 5 native + 5 clips per long video (v13)
            conn.execute(
                """INSERT INTO shorts_planning_config
                   (channel_id, shorts_native_per_day, shorts_clip_per_day, shorts_clips_per_long, shorts_enabled)
                   VALUES (?, 5, 2, 5, 1)""",
                (ch["id"],),
            )
    conn.commit()
    
    # ── v12 one-time: bump channels to a minimum of 2 native + 2 clips_per_long ──
    # Fase 0 (ago 2026): el floor se bajó de 3 a 2 para respetar el objetivo
    # 50/50 (2 nativos + 2 clips) sin que el restart lo revierta a 3.
    # ago 2026 (antiban): SOLO inicializa filas legacy (shorts_clips_per_long
    # NULL) — ya NO fuerza native >= 2, porque la rebaja de frecuencia por
    # strike (spam_mitigation._reduce_one_channel → native=1, clips=0) se
    # revertía en cada arranque de la API.
    conn.execute("""
        UPDATE shorts_planning_config
        SET shorts_native_per_day = 2,
            shorts_clips_per_long = COALESCE(shorts_clips_per_long, 2)
        WHERE shorts_clips_per_long IS NULL
    """)
    conn.commit()
    
    # ── v13: fill NULL shorts_planning_config rows with default (5 native/day) ──
    conn.execute("""
        UPDATE shorts_planning_config
        SET shorts_native_per_day = COALESCE(shorts_native_per_day, 5),
            shorts_clips_per_long = COALESCE(shorts_clips_per_long, 5)
        WHERE shorts_native_per_day IS NULL
           OR shorts_clips_per_long IS NULL
    """)
    updated = conn.total_changes
    if updated:
        logger.info(
            "Migration v13: filled NULL shorts_planning_config rows with defaults", updated
        )
    conn.commit()
    
    # Add topic column to shorts for native short topic deduplication (idempotent)
    existing_shorts = {row[1] for row in conn.execute("PRAGMA table_info(shorts)").fetchall()}
    if "topic" not in existing_shorts:
        try:
            conn.execute("ALTER TABLE shorts ADD COLUMN topic TEXT")
            logger.info("Migration: added topic column to shorts")
        except sqlite3.OperationalError:
            pass

    # Add has_subscribe_cta column to shorts for native short CTA tracking (idempotent)
    if "has_subscribe_cta" not in existing_shorts:
        try:
            conn.execute("ALTER TABLE shorts ADD COLUMN has_subscribe_cta BOOLEAN DEFAULT 0")
            logger.info("Migration: added has_subscribe_cta column to shorts")
        except sqlite3.OperationalError:
            pass

    # Add estimated_minutes_watched to channel_stats_history (idempotent)
    existing_csh = {row[1] for row in conn.execute("PRAGMA table_info(channel_stats_history)").fetchall()}
    if "estimated_minutes_watched" not in existing_csh:
        try:
            conn.execute("ALTER TABLE channel_stats_history ADD COLUMN estimated_minutes_watched REAL DEFAULT 0")
            logger.info("Migration: added estimated_minutes_watched column to channel_stats_history")
        except sqlite3.OperationalError:
            pass

    # Create short_stats table for tracking shorts YouTube metrics (v5 migration)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS short_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            short_id INTEGER NOT NULL REFERENCES shorts(id) ON DELETE CASCADE,
            yt_video_id TEXT NOT NULL,
            views INTEGER DEFAULT 0,
            likes INTEGER DEFAULT 0,
            comments INTEGER DEFAULT 0,
            estimated_minutes_watched REAL DEFAULT 0,
            average_view_duration REAL DEFAULT 0,
            embeddable INTEGER DEFAULT 1,
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ss_short ON short_stats(short_id, fetched_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ss_ytid ON short_stats(yt_video_id, fetched_at)")
    logger.info("Migration: short_stats table ensured")

    # Add embeddable column to video_stats_history (idempotent)
    existing_vsh = {row[1] for row in conn.execute("PRAGMA table_info(video_stats_history)").fetchall()}
    if "embeddable" not in existing_vsh:
        try:
            conn.execute("ALTER TABLE video_stats_history ADD COLUMN embeddable INTEGER DEFAULT 1")
            logger.info("Migration: added embeddable column to video_stats_history")
        except sqlite3.OperationalError:
            pass

    # Add embeddable column to short_stats (idempotent)
    existing_ss_cols = {row[1] for row in conn.execute("PRAGMA table_info(short_stats)").fetchall()}
    if "embeddable" not in existing_ss_cols:
        try:
            conn.execute("ALTER TABLE short_stats ADD COLUMN embeddable INTEGER DEFAULT 1")
            logger.info("Migration: added embeddable column to short_stats")
        except sqlite3.OperationalError:
            pass

    # v2: Add short_type and subscribers_gained to short_stats (idempotent)
    if "short_type" not in existing_ss_cols:
        try:
            conn.execute("ALTER TABLE short_stats ADD COLUMN short_type TEXT DEFAULT 'clip'")
            logger.info("Migration: added short_type column to short_stats")
        except sqlite3.OperationalError:
            pass
    if "subscribers_gained" not in existing_ss_cols:
        try:
            conn.execute("ALTER TABLE short_stats ADD COLUMN subscribers_gained INTEGER DEFAULT 0")
            logger.info("Migration: added subscribers_gained column to short_stats")
        except sqlite3.OperationalError:
            pass

    # Ensure channel_templates table exists (idempotent — may also be in schema_v3.sql)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            segment_type TEXT NOT NULL CHECK(segment_type IN ('intro', 'cta', 'outro')),
            video_path TEXT,
            image_path TEXT,
            config_json TEXT,
            generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE,
            UNIQUE(channel_id, segment_type)
        )
    """)
    
    # ── v6: shorts_planned_slots table for per-slot shorts scheduling ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shorts_planned_slots (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id          INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            date_key            TEXT NOT NULL,
            scheduled_at        TIMESTAMP NOT NULL,
            target_upload_at    TIMESTAMP,
            status              TEXT NOT NULL DEFAULT 'pending',
            short_type          TEXT NOT NULL DEFAULT 'native',
            slot_position       INTEGER DEFAULT 0,
            long_slot_position  INTEGER,
            source_video_id     INTEGER REFERENCES videos(id) ON DELETE SET NULL,
            short_id            INTEGER REFERENCES shorts(id) ON DELETE SET NULL,
            job_id              INTEGER REFERENCES generation_jobs(id) ON DELETE SET NULL,
            retry_count         INTEGER DEFAULT 0,
            created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sps_date ON shorts_planned_slots(date_key, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sps_channel ON shorts_planned_slots(channel_id, date_key)")
    # ── v22: retry_count for native short auto-retry on TTS/script failures ──
    try:
        conn.execute("ALTER TABLE shorts_planned_slots ADD COLUMN retry_count INTEGER DEFAULT 0")
        logger.info("Migration: retry_count added to shorts_planned_slots")
    except sqlite3.OperationalError:
        pass  # column already exists
    logger.info("Migration: shorts_planned_slots table ensured")

    # ── system_state: simple key-value persistence for in-memory state ──
    # Used by stats collector to survive API restarts (last_collection ts, collection state)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS system_state (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL DEFAULT '',
            updated_at  TEXT DEFAULT (datetime('now'))
        )
    """)
    logger.info("Migration: system_state table ensured")

    # Seed channels from active channel configs (idempotent — only inserts missing slugs)
    from config.settings import ACTIVE_CHANNELS
    channel_seeds = {}
    for slug in ACTIVE_CHANNELS:
        try:
            mod = importlib.import_module(f"config.{slug}_config")
            name = getattr(mod, "CANAL_DISPLAY_NAME", slug.capitalize())
            channel_seeds[slug] = name
        except ImportError:
            logger.warning("No config module for slug=%s, skipping seed", slug)
    
    # Insert any missing channels
    for slug, name in channel_seeds.items():
        exists = conn.execute(
            "SELECT COUNT(*) as cnt FROM channels WHERE slug = ?", (slug,)
        ).fetchone()
        if exists["cnt"] == 0:
            conn.execute(
                "INSERT INTO channels (name, slug, config_json, active) VALUES (?, ?, ?, ?)",
                (name, slug, "{}", 1),
            )
            logger.info("Migration: seeded channel %s (%s)", slug, name)
    
    # Fallback: if channels table is still empty, seed at least one from settings
    row_empty = conn.execute("SELECT COUNT(*) as cnt FROM channels").fetchone()
    if row_empty["cnt"] == 0 and ACTIVE_CHANNELS:
        conn.execute(
            "INSERT INTO channels (name, slug, config_json, active) VALUES (?, ?, ?, ?)",
            (ACTIVE_CHANNELS[0].capitalize(), ACTIVE_CHANNELS[0], "{}", 1),
        )
        conn.execute("UPDATE videos SET channel_id = 1 WHERE channel_id IS NULL")
        logger.warning("Migration: channels table empty — bootstrapped with %s", ACTIVE_CHANNELS[0])

    # Add google_account column to channels (idempotent)
    if "google_account" not in existing_ch:
        try:
            conn.execute("ALTER TABLE channels ADD COLUMN google_account TEXT")
            logger.info("Migration: added google_account column to channels")
        except sqlite3.OperationalError:
            pass

    # ── v26: seed google_account from operator-supplied migration data ──
    # The old slug→account map was intentionally removed. Existing installs
    # may provide LEGACY_CHANNEL_GOOGLE_ACCOUNTS as JSON for this idempotent
    # migration; new channels are configured directly in the DB.
    from config.settings import LEGACY_CHANNEL_GOOGLE_ACCOUNTS
    _legacy_accounts = LEGACY_CHANNEL_GOOGLE_ACCOUNTS
    for slug, account in _legacy_accounts.items():
        conn.execute(
            "UPDATE channels SET google_account = ? WHERE slug = ? AND google_account IS NULL",
            (account, slug),
        )
    logger.info("Migration: seeded google_account for existing channels")

    # Seed yt_studio_url from yt_channel_id where available
    studio_urls = {}
    for slug in [ch["slug"] for ch in conn.execute("SELECT slug FROM channels WHERE active=1").fetchall()]:
        ch_info = conn.execute("SELECT slug, yt_channel_id FROM channels WHERE slug=?", (slug,)).fetchone()
        if ch_info and ch_info["yt_channel_id"]:
            studio_urls[slug] = f"https://studio.youtube.com/channel/{ch_info['yt_channel_id']}/editing/profile"
    for slug, url in studio_urls.items():
        conn.execute(
            "UPDATE channels SET yt_studio_url = ? WHERE slug = ? AND yt_studio_url IS NULL",
            (url, slug),
        )
    logger.info("Migration: seeded yt_studio_url for %d channels from yt_channel_id", len(studio_urls))

    # Check which channels need profile seeding (missing description, banner, or avatar)
    channels_needing_profile: list[str] = []
    all_channels = conn.execute("SELECT slug, description, banner_url, avatar_url FROM channels").fetchall()
    for ch in all_channels:
        if not any([ch["description"], ch["banner_url"], ch["avatar_url"]]):
            channels_needing_profile.append(ch["slug"])
    if channels_needing_profile:
        logger.info("Channels needing profile seeding: %s", channels_needing_profile)

    # ── v6: Monetization + Milestones + Analytics columns & tables ──
    # Add monetization columns to channels (idempotent)
    ch_mon_columns = [
        ("cpm_min", "REAL"),
        ("cpm_max", "REAL"),
        ("monetization_vertical", "TEXT"),
        ("ypp_status", "TEXT DEFAULT 'not_eligible'"),
    ]
    for col_name, col_def in ch_mon_columns:
        if col_name not in existing_ch:
            try:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to channels", col_name)
            except sqlite3.OperationalError:
                pass

    # Add yt_studio_url column to channels (idempotent)
    if "yt_studio_url" not in existing_ch:
        try:
            conn.execute("ALTER TABLE channels ADD COLUMN yt_studio_url TEXT")
            logger.info("Migration: added yt_studio_url column to channels")
        except sqlite3.OperationalError:
            pass

    # Add revenue columns to channel_stats_history (idempotent)
    csh_rev_columns = [
        ("estimated_revenue_min", "REAL DEFAULT 0"),
        ("estimated_revenue_max", "REAL DEFAULT 0"),
    ]
    for col_name, col_def in csh_rev_columns:
        if col_name not in existing_csh:
            try:
                conn.execute(f"ALTER TABLE channel_stats_history ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to channel_stats_history", col_name)
            except sqlite3.OperationalError:
                pass

    # Add revenue columns to video_stats_history (idempotent)
    existing_vsh = {row[1] for row in conn.execute("PRAGMA table_info(video_stats_history)").fetchall()}
    vsh_rev_columns = [
        ("estimated_revenue_min", "REAL DEFAULT 0"),
        ("estimated_revenue_max", "REAL DEFAULT 0"),
    ]
    for col_name, col_def in vsh_rev_columns:
        if col_name not in existing_vsh:
            try:
                conn.execute(f"ALTER TABLE video_stats_history ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to video_stats_history", col_name)
            except sqlite3.OperationalError:
                pass

    # Create channel_milestones table (idempotent)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_milestones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            metric_type TEXT NOT NULL,
            target_value REAL NOT NULL,
            label TEXT NOT NULL,
            tier TEXT DEFAULT 'standard',
            sort_order INTEGER DEFAULT 0,
            status TEXT DEFAULT 'in_progress',
            achieved_at TEXT,
            UNIQUE(channel_id, metric_type, target_value)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cm_channel ON channel_milestones(channel_id, status)")

    # Create video_analytics_detailed table (idempotent)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS video_analytics_detailed (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            yt_video_id TEXT NOT NULL,
            report_type TEXT NOT NULL,
            dimension TEXT,
            metric_value REAL NOT NULL,
            fetched_at TEXT DEFAULT (datetime('now','localtime'))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vad_video ON video_analytics_detailed(video_id, report_type)")
    logger.info("Migration: v6 tables ensured (channel_milestones, video_analytics_detailed)")

    # Seed CPM values from channel configs if channels already exist
    try:
        from config.config_bridge import get_channel_config
        for ch in conn.execute("SELECT id, slug, cpm_min, cpm_max FROM channels WHERE active=1").fetchall():
            slug = ch["slug"]
            if ch["cpm_min"] is not None and ch["cpm_max"] is not None:
                continue  # Already has CPM
            try:
                cfg = get_channel_config(slug)
                cpm_str = str(getattr(cfg, "MONETIZATION_TARGET_CPM", ""))
                # Parse "$5–$12 USD" → (5.0, 12.0)
                import re
                nums = re.findall(r'(\d+)', cpm_str)
                if len(nums) >= 2:
                    cpm_min, cpm_max = float(nums[0]), float(nums[1])
                    vertical = ", ".join(getattr(cfg, "MONETIZATION_VERTICALS", []))
                    conn.execute(
                        "UPDATE channels SET cpm_min=?, cpm_max=?, monetization_vertical=? WHERE slug=?",
                        (cpm_min, cpm_max, vertical, slug),
                    )
                    logger.info("Migration: seeded CPM for %s (%.0f-%.0f USD)", slug, cpm_min, cpm_max)
            except Exception:
                pass
    except Exception as exc:
        logger.warning("Migration: CPM seeding skipped — %s", exc)
    conn.commit()

    # ── v4: Normalize media paths to project-root-relative form ──
    normalize_media_paths(conn, logger)

    # ── v9: 3-phase pipeline (generate → upload → publish) ──
    _migrate_v9(conn, logger)

    # ── v10: optimal publish slots (data-driven peak hour calculation) ──
    _migrate_v10(conn, logger)

    # ── v11: media_file_locks (prevents cross-job file deletion race) ──
    _migrate_v11(conn, logger)

    # ── v12: dispatch backoff (failed_attempts + last_failed_at on planned_slots) ──
    _migrate_v12(conn, logger)

    # ── v13: fix optimal_publish_slots CHECK constraint (1-3 → 1-5) ──
    _migrate_v13(conn, logger)

    # ── v14: social media accounts & post log ──
    _migrate_v14(conn, logger)

    # ── v15: shorts_planned_slots slot_rank tracking ──
    _migrate_v15(conn, logger)

    # ── v16: short_asset_history (cross-short asset dedup) ──
    _migrate_v16(conn, logger)

    # ── v17: shorts.longform_linked (YouTube Studio "Related video" tracking) ──
    _migrate_v17(conn, logger)

    # ── v18: lifecycle_events + pipeline_alerts (unified monitoring) ──
    _migrate_v18(conn, logger)

    # ── v19: planned_slots target_public_at + go_public_at columns ──
    _migrate_v19(conn, logger)

    # ── v20: channel_insights (AI self-optimization analysis) ──
    _migrate_v20(conn, logger)

    # ── v21: UNIQUE partial index on shorts(source_video_id, start_time, end_time) ──
    _migrate_v21(conn, logger)

    # ── v22: script_generation_attempts + scripts.emergency_mode ──
    _migrate_v22(conn, logger)

    # ── v23: videos.published_verified_at + published_retry_at ──
    _migrate_v23(conn, logger)

    # ── v24: raw_content UNIQUE(url, canal) instead of global UNIQUE(url) ──
    _migrate_v24(conn, logger)

    # ── v25: performance indexes for dashboard/monitor/pipeline queries ──
    _migrate_v25(conn, logger)
    
    # ── v26: upload_health_checks + yt_failed_ids (post-upload processing monitoring) ──
    _migrate_v26(conn, logger)
    
    # ── v27: platform_videos (cross-platform video publishing to FB/Rumble/TikTok) ──
    _migrate_v27(conn, logger)
    
    # ── v28: videos.error_message column ──
    _migrate_v28(conn, logger)
    
    # ── v29: llm_credit_status (credit/balance monitoring for DeepSeek, OpenAI, YouTube) ──
    _migrate_v29(conn, logger)
    
    # ── v30: channel_demographics + analytics_data_exists in video_stats_history ──
    _migrate_v30(conn, logger)
    
    # ── v31: A/B testing tables (video_ab_tests, title_formula_performance) ──
    _migrate_v31(conn, logger)
    
    # ── v32: Shorts backfill disablement cleanup ──
    _migrate_v32(conn, logger)
    
    # ── v33: Cleanup zero-valued channel_stats_history rows (false valleys) ──
    _migrate_v33(conn, logger)
    
    # ── v34: Thumbnail verification column ──
    _migrate_v34(conn, logger)
    
    # ── v35: YouTube API quota tracking log ──
    _migrate_v35(conn, logger)
    
    # ── v36: Performance indexes for dashboard/pipeline speed ──
    _migrate_v36(conn, logger)
    
    # ── v37: Cleanup stale/noisy pipeline_alerts (publish_delayed + re-test) ──
    _migrate_v37(conn, logger)

    # ── v38: Atomic YouTube quota reservations ──
    _migrate_v38(conn, logger)

    # ── v39: Safe full-replan single-use confirmations ──
    _migrate_v39(conn, logger)

    # ── v40: pipeline_alerts CHECK allows 'channel' (circuit breaker) ──
    _migrate_v40(conn, logger)
    
    # ── v41: lifecycle_events CHECK allows 'system' (quota audit events) ──
    _migrate_v41(conn, logger)

    # ── v42: Cancel doomed UNLINKED pending clip slots (v27 shorts fix) ──
    _migrate_v42(conn, logger)

    # ── v43: progress detail counters (upload bytes / scene x/y) ──
    _migrate_v43(conn, logger)

    # ── v44: social redistribution (platform stats + pacing) ──
    _migrate_v44(conn, logger)

    # ── v45: thumbnail_style por video (loop CTR→estilo, D2 ago 2026) ──
    _migrate_v45(conn, logger)

    # ── v46: social account identity fields (email, login password, notes) ──
    _migrate_v46(conn, logger)

    # ── v47: channel contact identity (signup email + phone) ──
    _migrate_v47(conn, logger)

    # ── v48: shorts real-publication visibility (publish_at + yt_visibility) ──
    # Verdad sobre el estado real de publicación de los shorts. Hasta ahora se
    # marcaba status='published' + published_at=now al SUBIR (aunque la subida
    # fuese privada con publishAt futuro), y nunca se verificaba que el short
    # realmente se publicara. Estas columnas cachean la verdad externa (y la
    # hora programada) para que la UI distinga "programado" de "publicado".
    _migrate_v48(conn, logger)

    # ── v49: durable recovery experiment checkpoints ──
    _migrate_v49(conn, logger)

    # ── v50: analytics completeness + collection-runs ledger + operator reminders ──
    # Impresiones/CTR/retención persistentes en toda recolección manual; estado
    # por canal (nunca ceros falsos) y recordatorios que SOLO alertan.
    _migrate_v50(conn, logger)

    # ── v51: delivery-state and atomic scheduling claims ──
    _migrate_v51(conn, logger)

    # ── v52: explicit, channel-scoped enforcement evidence ──
    _migrate_v52(conn, logger)

    # ── v53: atomic Google-account upload reservations ──
    _migrate_v53(conn, logger)

    # ── v54: split account upload budget per content type (long/short) ──
    _migrate_v54(conn, logger)

    # ── v55: thumbnail diversity (color_key, face_role, subject) ──
    _migrate_v55(conn, logger)

    # ── v56: durable, quota-free editorial review checkpoints (ESR) ──
    _migrate_v56(conn, logger)

    # ── v57: review governance ledger + long-form external visibility ──
    _migrate_v57(conn, logger)

    # ── v58: consumed_topics — shared anti-repetition registry ──
    _migrate_v58(conn, logger)

    # ── v59: altered-content skip columns (backfill IA robusto) ──
    _migrate_v59(conn, logger)

    # ── v60: embudo de alcance (Reporting API reach reports) ──
    _migrate_v60(conn, logger)

    # ── v61: result_short_id en generation_jobs (shorts en worker subprocess) ──
    _migrate_v61(conn, logger)

    # ── v62: OverlaySpec persistido (W3 packaging) ──
    _migrate_v62(conn, logger)

    # ── v63: atribución de estrategia A/B de miniatura (W6) ──
    _migrate_v63(conn, logger)

    # ── v64: purga de material (retención 0 días) — sellos purged_at ──
    _migrate_v64(conn, logger)

    # ── v65: candidatos de tema por demanda de búsqueda (Fase 2 experimento) ──
    _migrate_v65(conn, logger)

    # ── v66: medición fiable del embudo (F1) — fechas ISO + engaged_views + tráfico ──
    _migrate_v66(conn, logger)

    # ── v67: trazabilidad de selección editorial (F3) ──
    _migrate_v67(conn, logger)

    # ── v68: normalización de banner_url/avatar_url al endpoint estático canónico ──
    _migrate_v68(conn, logger)

    # ── v69: publicación atómica de shorts — objetivo público + fases de job ──
    _migrate_v69(conn, logger)

    # ── v70: reparto franja-first — índice de duplicado por franja ──
    _migrate_v70(conn, logger)

    # ── v71: desglose de ranking editorial + piloto/control (Fase 4) ──
    _migrate_v71(conn, logger)

    # ── v72: P01 — identidad de escena final + provenance de selección de media ──
    _migrate_v72(conn, logger)

    # ── v73: soft niche — score/decisión por vídeo (exploración acotada) ──
    _migrate_v73(conn, logger)

    # ── v74: thumbnail QC — legibilidad/packaging por vídeo (nov 2026) ──
    _migrate_v74(conn, logger)

    # ── v77: nicho semántico + cohorte legacy/experiment (dic 2026) ──
    _migrate_v77(conn, logger)

    # ── v78: cluster short→largo del experimento (I-12) ──
    _migrate_v78(conn, logger)

    # ── v79: motor multifuente de ideas (captación, banco de ideas, evidencia) ──
    _migrate_v79(conn, logger)

    # ── v80: motor de ideas — targets por canal + limpieza de duplicados RSS ──
    _migrate_v80(conn, logger)

    # ── v81: shorts.script_text (referencia de narración para re-verificar ASR) ──
    _migrate_v81(conn, logger)

    conn.commit()
    conn.close()
    
    # Generate channel profiles (description, banner, avatar) for any channel lacking them
    if channels_needing_profile:
        for slug in channels_needing_profile:
            _seed_channel_profile(slug)

    # Ensure content_schedules table exists (idempotent — adds video_id column if missing)
    _migrate_content_schedules(db_path)


def _migrate_shorts_planning_config(conn, logger):
    """Migrate shorts_planning_config to v4.1 column schema (idempotent).
    
    Adds shorts_native_per_day and shorts_clip_per_day columns,
    migrates data from old shorts_per_day column, and keeps old columns
    (SQLite does not support DROP COLUMN easily).
    """
    # Check if the table exists
    table_exists = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='shorts_planning_config'"
    ).fetchone()[0]
    if not table_exists:
        return
    
    existing = {row[1] for row in conn.execute("PRAGMA table_info(shorts_planning_config)").fetchall()}
    
    # Add new columns if missing
    new_columns = [
        ("shorts_native_per_day", "INTEGER DEFAULT 3"),
        ("shorts_clip_per_day", "INTEGER DEFAULT 2"),
        ("shorts_clips_per_long", "INTEGER DEFAULT 3"),
        ("shorts_standalone_per_day", "INTEGER DEFAULT 2"),
        ("shorts_native_ratio", "REAL DEFAULT 0.35"),
    ]
    had_old_column = "shorts_per_day" in existing
    columns_added = False
    
    for col_name, col_def in new_columns:
        if col_name not in existing:
            try:
                conn.execute(f"ALTER TABLE shorts_planning_config ADD COLUMN {col_name} {col_def}")
                logger.info("Migration: added %s column to shorts_planning_config", col_name)
                columns_added = True
            except sqlite3.OperationalError:
                pass
    
    # Migrate data from old shorts_per_day if it exists and new columns were just created
    if had_old_column and columns_added:
        # Rough migration: clips = min(old_value, 2), native = max(1, old_value - 2)
        updated = conn.execute("""
            UPDATE shorts_planning_config
            SET shorts_clip_per_day = MIN(shorts_per_day, 2),
                shorts_native_per_day = MAX(1, shorts_per_day - 2)
        """).rowcount
        if updated:
            logger.info(
                "Migration: migrated %d shorts_planning_config rows "
                "(shorts_per_day → native/clip split)", updated
            )
    elif had_old_column:
        # New columns already existed — just migrate data if nulls remain
        updated = conn.execute("""
            UPDATE shorts_planning_config
            SET shorts_clip_per_day = COALESCE(shorts_clip_per_day, MIN(shorts_per_day, 2)),
                shorts_native_per_day = COALESCE(shorts_native_per_day, MAX(1, shorts_per_day - 2))
            WHERE shorts_clip_per_day IS NULL OR shorts_native_per_day IS NULL
        """).rowcount
        if updated:
            logger.info(
                "Migration: backfilled %d shorts_planning_config rows with null new columns",
                updated
            )


def _seed_channel_profile(slug: str):
    """Generate banner, avatar, and description for a channel on first creation."""
    import logging
    _log = logging.getLogger(__name__)

    try:
        from pipeline.channel_profile_generator import generate_channel_profile
        from config.settings import DATABASE_PATH
        import sqlite3

        _log.info("Generating channel profile for %s...", slug)
        profile = generate_channel_profile(slug)

        conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            """UPDATE channels
               SET description = ?,
                   banner_url = ?,
                   avatar_url = ?,
                   updated_at = CURRENT_TIMESTAMP
               WHERE slug = ?""",
            (profile["description"], profile["banner_url"], profile["avatar_url"], slug),
        )
        conn.commit()
        conn.close()

        _log.info(
            "%s profile seeded: desc=%d chars, banner=%s, avatar=%s",
            slug,
            len(profile["description"]),
            profile["banner_url"][-40:] if profile["banner_url"] else "(none)",
            profile["avatar_url"][-40:] if profile["avatar_url"] else "(none)",
        )

    except Exception as exc:
        _log.warning("Failed to seed %s profile: %s", slug, exc)


def _migrate_content_schedules(db_path: str = None):
    """Ensure content_schedules table exists with correct schema (idempotent)."""
    import logging
    _log = logging.getLogger(__name__)
    
    if db_path is None:
        from config.settings import DATABASE_PATH
        db_path = str(DATABASE_PATH)
    
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    
    # Create table if it doesn't exist
    conn.execute("""
        CREATE TABLE IF NOT EXISTS content_schedules (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id    INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            content_id    INTEGER REFERENCES raw_content(id) ON DELETE SET NULL,
            action        TEXT NOT NULL DEFAULT 'generate_and_upload',
            schedule_type TEXT NOT NULL DEFAULT 'recurring',
            interval_h    INTEGER DEFAULT 24,
            next_run_at   TIMESTAMP,
            last_run_at   TIMESTAMP,
            video_id      INTEGER REFERENCES videos(id) ON DELETE SET NULL,
            active        BOOLEAN DEFAULT 1,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_schedules_next ON content_schedules(active, next_run_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_schedules_channel ON content_schedules(channel_id)")
    
    # Add video_id column to existing tables (idempotent)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(content_schedules)").fetchall()}
    if "video_id" not in existing:
        try:
            conn.execute("ALTER TABLE content_schedules ADD COLUMN video_id INTEGER REFERENCES videos(id) ON DELETE SET NULL")
            _log.info("Migration: added video_id column to content_schedules")
        except sqlite3.OperationalError:
            pass
    
    conn.commit()
    conn.close()


def _migrate_v6(conn, logger):
    """Idempotent v6 migration: add viral columns to raw_content and source_mode to planned_slots.

    Uses per-column existence checks (PRAGMA table_info) to avoid "duplicate column" errors.
    """
    import sqlite3

    # ── raw_content viral columns ──────────────────────────────
    existing_rc = {row[1] for row in conn.execute("PRAGMA table_info(raw_content)").fetchall()}
    viral_columns = [
        ("source_mode", "TEXT DEFAULT 'original'"),
        ("viral_original_title", "TEXT"),
        ("viral_original_description", "TEXT"),
        ("viral_original_thumbnail_url", "TEXT"),
        ("viral_original_video_url", "TEXT"),
        ("viral_views", "INTEGER DEFAULT 0"),
        ("viral_upload_date", "TEXT"),
        ("viral_duration_sec", "INTEGER DEFAULT 0"),
        ("viral_channel_name", "TEXT"),
        ("viral_score", "REAL DEFAULT 0.0"),
        ("viral_script_es", "TEXT"),
        ("viral_meta_json", "TEXT"),
    ]
    added = 0
    for col_name, col_def in viral_columns:
        if col_name not in existing_rc:
            try:
                conn.execute(f"ALTER TABLE raw_content ADD COLUMN {col_name} {col_def}")
                added += 1
            except sqlite3.OperationalError as e:
                logger.debug("v6 raw_content.%s: %s", col_name, e)

    # Create indexes for viral queries (idempotent)
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_raw_source_mode ON raw_content(source_mode)",
        "CREATE INDEX IF NOT EXISTS idx_raw_viral_score ON raw_content(viral_score)",
    ]:
        try:
            conn.execute(idx_sql)
        except sqlite3.OperationalError:
            pass

    if added > 0:
        logger.info("Migration v6: added %d viral columns to raw_content", added)
    else:
        logger.debug("Migration v6: viral columns already present in raw_content")

    # ── planned_slots source_mode ──────────────────────────────
    existing_ps = {row[1] for row in conn.execute("PRAGMA table_info(planned_slots)").fetchall()}
    if "source_mode" not in existing_ps:
        try:
            conn.execute("ALTER TABLE planned_slots ADD COLUMN source_mode TEXT DEFAULT 'original'")
            logger.info("Migration v6: added source_mode column to planned_slots")
        except sqlite3.OperationalError as e:
            logger.debug("v6 planned_slots.source_mode: %s", e)

    # ── shorts_planned_slots source_mode ───────────────────────
    try:
        existing_sps = {row[1] for row in conn.execute("PRAGMA table_info(shorts_planned_slots)").fetchall()}
    except sqlite3.OperationalError:
        existing_sps = set()
    if "source_mode" not in existing_sps:
        try:
            conn.execute("ALTER TABLE shorts_planned_slots ADD COLUMN source_mode TEXT DEFAULT 'original'")
            logger.info("Migration v6: added source_mode column to shorts_planned_slots")
        except sqlite3.OperationalError as e:
            logger.debug("v6 shorts_planned_slots.source_mode: %s", e)

    # ── videos source_url + source_mode (viral original video reference) ──
    existing_vid = {row[1] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
    if "source_url" not in existing_vid:
        try:
            conn.execute("ALTER TABLE videos ADD COLUMN source_url TEXT")
            logger.info("Migration v6: added source_url column to videos")
        except sqlite3.OperationalError as e:
            logger.debug("v6 videos.source_url: %s", e)
    if "source_mode" not in existing_vid:
        try:
            conn.execute("ALTER TABLE videos ADD COLUMN source_mode TEXT DEFAULT 'original'")
            logger.info("Migration v6: added source_mode column to videos")
        except sqlite3.OperationalError as e:
            logger.debug("v6 videos.source_mode: %s", e)
    # Backfill source_mode from source_url for existing records
    conn.execute(
        "UPDATE videos SET source_mode = 'viral' WHERE source_url IS NOT NULL AND source_url != '' AND (source_mode IS NULL OR source_mode = '' OR source_mode = 'original')"
    )
    conn.execute(
        "UPDATE videos SET source_mode = 'original' WHERE source_mode IS NULL OR source_mode = ''"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_source_mode ON videos(source_mode)")

    # ── v11: scheduled_upload_at for randomized upload dispatch ──
    if "scheduled_upload_at" not in existing_vid:
        try:
            conn.execute("ALTER TABLE videos ADD COLUMN scheduled_upload_at TEXT")
            logger.info("Migration v11: added scheduled_upload_at column to videos")
        except sqlite3.OperationalError as e:
            logger.debug("v11 videos.scheduled_upload_at: %s", e)

    conn.commit()


def _migrate_v7(conn, logger):
    """Idempotent v7 migration: channel_daily_watchtime table for 365-day watch time tracking.

    Stores daily estimatedMinutesWatched and subscribersGained from YouTube Analytics API
    to compute cumulative watch hours for YPP monetization progress.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_daily_watchtime (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            date TEXT NOT NULL,
            estimated_minutes_watched REAL DEFAULT 0.0,
            subscribers_gained INTEGER DEFAULT 0,
            UNIQUE(channel_id, date)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_cdw_channel_date
        ON channel_daily_watchtime(channel_id, date)
    """)
    conn.commit()
    logger.info("Migration v7: channel_daily_watchtime table ensured")


def _migrate_v9(conn, logger):
    """Idempotent v9 migration: 3-phase pipeline (generate → upload → publish).
    
    Adds:
      - planned_slots.target_public_at (peak publish time, separate from target_upload_at which now = upload window time)
      - planned_slots.upload_window_start / upload_window_end (per-slot upload window, denormalized for queries)
      - Channel config_json defaults: GENERATION_LEAD_HOURS, UPLOAD_WINDOW_START, UPLOAD_WINDOW_END
    """
    # ── planned_slots: target_public_at ──────────────────────────
    existing_ps = {row[1] for row in conn.execute("PRAGMA table_info(planned_slots)").fetchall()}
    
    ps_columns = [
        ("target_public_at", "TIMESTAMP"),
        ("upload_window_start", "INTEGER DEFAULT 9"),  # hour (0-23)
        ("upload_window_end", "INTEGER DEFAULT 11"),   # hour (0-23)
    ]
    added = 0
    for col_name, col_def in ps_columns:
        if col_name not in existing_ps:
            try:
                conn.execute(f"ALTER TABLE planned_slots ADD COLUMN {col_name} {col_def}")
                added += 1
                logger.info("Migration v9: added %s column to planned_slots", col_name)
            except Exception as e:
                logger.debug("v9 planned_slots.%s: %s", col_name, e)
    
    if added > 0:
        # Backfill target_public_at from target_upload_at for existing pending slots
        conn.execute("""
            UPDATE planned_slots 
            SET target_public_at = target_upload_at 
            WHERE target_public_at IS NULL AND target_upload_at IS NOT NULL
        """)
        logger.info("Migration v9: backfilled target_public_at from target_upload_at")
    
    # ── Seed channel config_json defaults for existing active channels ──
    channels = conn.execute("SELECT id, slug, config_json FROM channels WHERE active = 1").fetchall()
    seeded = 0
    for ch in channels:
        try:
            config = json.loads(ch["config_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            config = {}
        
        modified = False
        defaults = {
            "GENERATION_LEAD_HOURS": 36,
            "UPLOAD_WINDOW_START": 9,
            "UPLOAD_WINDOW_END": 11,
        }
        for key, val in defaults.items():
            if key not in config:
                config[key] = val
                modified = True
        
        if modified:
            conn.execute(
                "UPDATE channels SET config_json = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False), ch["id"]),
            )
            seeded += 1
    
    if seeded > 0:
        logger.info("Migration v9: seeded 3-phase config defaults for %d channels", seeded)

    # ── Create index for pending slot queries by target_public_at ──
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ps_target_public ON planned_slots(target_public_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ps_window ON planned_slots(upload_window_start, upload_window_end)"
    )
    conn.commit()
    logger.info("Migration v9: complete (added %d columns, seeded %d channels)", added, seeded)


def _migrate_v12(conn, logger):
    """Idempotent v12 migration: dispatch backoff columns on planned_slots.

    Adds failed_attempts and last_failed_at to prevent infinite retry loops
    when a slot dispatch fails due to transient conditions (low RAM, concurrency).
    Slots that fail repeatedly get exponential cooldown to avoid hundreds of
    wasted attempts per day.

    Also adds FIRST_COMMENT_ENABLED config default to settings.
    """
    existing_ps = {row[1] for row in conn.execute("PRAGMA table_info(planned_slots)").fetchall()}
    ps_columns = [
        ("failed_attempts", "INTEGER DEFAULT 0"),
        ("last_failed_at", "TIMESTAMP"),
    ]
    for col_name, col_def in ps_columns:
        if col_name not in existing_ps:
            try:
                conn.execute(f"ALTER TABLE planned_slots ADD COLUMN {col_name} {col_def}")
                logger.info("Migration v12: added %s column to planned_slots", col_name)
            except Exception as e:
                logger.debug("v12 planned_slots.%s: %s", col_name, e)
    conn.commit()
    logger.info("Migration v12: complete")


def _migrate_v13(conn, logger):
    """Idempotent v13 migration: fix optimal_publish_slots CHECK constraint.

    The original v10 migration code had CHECK(slot_rank BETWEEN 1 AND 5)
    but some databases were created with CHECK(slot_rank BETWEEN 1 AND 3),
    causing the optimal slots calculator to fail when generating 4 peak slots
    (NUM_PEAKS_SHORT was 4).

    This migration recreates the table with the correct 1-5 range if the
    constraint is currently 1-3. Uses table recreation since SQLite doesn't
    support ALTER TABLE for CHECK constraints.
    """
    # Check current constraint
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='optimal_publish_slots'"
    ).fetchone()

    if not row:
        logger.debug("Migration v13: optimal_publish_slots doesn't exist yet — skipping")
        return

    ddl = row[0] or ""
    if "BETWEEN 1 AND 5" in ddl:
        logger.debug("Migration v13: constraint already 1-5 — nothing to do")
        return

    logger.info("Migration v13: fixing optimal_publish_slots CHECK constraint (1-3 → 1-5)")

    # Step 1: create new table with correct constraint
    conn.execute("""
        CREATE TABLE optimal_publish_slots_new (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id          INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            content_type        TEXT NOT NULL DEFAULT 'long',
            slot_rank           INTEGER NOT NULL CHECK(slot_rank BETWEEN 1 AND 5),
            target_hour         INTEGER NOT NULL,
            target_minute       INTEGER NOT NULL DEFAULT 0,
            timezone            TEXT NOT NULL,
            score               REAL DEFAULT 0.0,
            confidence          REAL DEFAULT 0.0,
            audience_focus      TEXT DEFAULT 'blend',
            metrics_snapshot    TEXT DEFAULT '{}',
            data_sources        TEXT DEFAULT '{}',
            audience_split      TEXT DEFAULT '{}',
            calculated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            used_count          INTEGER DEFAULT 0,
            total_views_result  INTEGER DEFAULT 0,
            avg_views_result    REAL DEFAULT 0.0,
            UNIQUE(channel_id, content_type, slot_rank)
        )
    """)

    # Step 2: copy data
    conn.execute(
        "INSERT INTO optimal_publish_slots_new "
        "SELECT * FROM optimal_publish_slots"
    )

    # Step 3: drop old table
    conn.execute("DROP TABLE optimal_publish_slots")

    # Step 4: rename
    conn.execute(
        "ALTER TABLE optimal_publish_slots_new "
        "RENAME TO optimal_publish_slots"
    )

    # Step 5: recreate indexes
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ops_channel "
        "ON optimal_publish_slots(channel_id, content_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ops_calculated "
        "ON optimal_publish_slots(calculated_at)"
    )

    conn.commit()
    logger.info("Migration v13: optimal_publish_slots constraint fixed (1-5)")


def _migrate_v14(conn, logger):
    """Idempotent v14 migration: social media accounts & post log tables."""
    import os
    schema_v14 = Path(__file__).parent / "schema_v14.sql"
    if schema_v14.exists():
        logger.debug("Migration v14: running schema_v14.sql")
        with open(schema_v14) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v14: social media tables created")
    else:
        logger.warning("Migration v14: schema_v14.sql not found")


def _migrate_v15(conn, logger):
    """Idempotent v15 migration: slot_rank column in shorts_planned_slots."""
    # Add slot_rank if it doesn't exist (SQLite ignores ALTER errors via try/except)
    try:
        conn.execute(
            "ALTER TABLE shorts_planned_slots ADD COLUMN slot_rank INTEGER DEFAULT 0"
        )
        conn.commit()
        logger.info("Migration v15: shorts_planned_slots.slot_rank column added")
    except Exception:
        # Column already exists — idempotent
        logger.debug("Migration v15: slot_rank column already exists")


def _migrate_v16(conn, logger):
    """Idempotent v16 migration: short_asset_history for cross-short dedup."""
    schema_v16 = Path(__file__).parent / "schema_v16.sql"
    if schema_v16.exists():
        logger.debug("Migration v16: running schema_v16.sql")
        with open(schema_v16) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v16: short_asset_history table created")
    else:
        logger.warning("Migration v16: schema_v16.sql not found")


def _migrate_v17(conn, logger):
    """Idempotent v17 migration: add longform_linked column to shorts table.

    Tracks whether the YouTube Studio "Related video" native link has been set
    to connect a Short with its source long-form video. Only applicable for
    clip-type shorts (source_video_id IS NOT NULL).
    """
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info(shorts)").fetchall()}
    except sqlite3.OperationalError:
        logger.debug("Migration v17: shorts table does not exist yet — skipping")
        return

    v17_columns = [
        ("longform_linked", "BOOLEAN DEFAULT 0"),
        ("longform_linked_at", "TEXT"),
    ]
    added = 0
    for col_name, col_def in v17_columns:
        if col_name not in existing:
            try:
                conn.execute(f"ALTER TABLE shorts ADD COLUMN {col_name} {col_def}")
                added += 1
            except sqlite3.OperationalError as e:
                logger.debug("v17 shorts.%s: %s", col_name, e)

    if added > 0:
        logger.info("Migration v17: added %d column(s) to shorts (longform_linked)", added)
    else:
        logger.debug("Migration v17: longform_linked columns already present in shorts")


def _migrate_v18(conn, logger):
    """Idempotent v18 migration: lifecycle_events + pipeline_alerts monitoring tables."""
    schema_v18 = Path(__file__).parent / "schema_v18.sql"
    if schema_v18.exists():
        logger.debug("Migration v18: running schema_v18.sql (lifecycle_events + pipeline_alerts)")
        with open(schema_v18) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v18: lifecycle_events and pipeline_alerts tables created")

        # ── Backfill suppression: seed acknowledged alerts for pre-existing error videos ──
        # Without this, the health monitor would create a critical alert for every video
        # that was already in error status before monitoring was deployed (backfill explosion).
        existing_errors = conn.execute(
            "SELECT id, channel_id FROM videos WHERE status = 'error'"
        ).fetchall()
        if existing_errors:
            seeded = 0
            for row in existing_errors:
                try:
                    conn.execute(
                        """INSERT OR IGNORE INTO pipeline_alerts
                           (entity_type, entity_id, channel_id, alert_type, severity,
                            title, message, acknowledged, resolved, resolved_at, created_at)
                           VALUES ('video', ?, ?, 'failed', 'critical',
                                   'Pre-existing error (seeded on v18 migration)',
                                   'Video was already in error status before monitoring system deployment. '
                                   'This alert is pre-seeded as resolved to prevent backfill noise.',
                                   1, 1, datetime('now'), datetime('now'))""",
                        (row["id"], row["channel_id"]),
                    )
                    seeded += conn.total_changes
                except Exception:
                    pass
            conn.commit()
            if seeded > 0:
                logger.info("Migration v18: seeded %d acknowledged alerts for pre-existing error videos", seeded)
    else:
        logger.warning("Migration v18: schema_v18.sql not found")


def _migrate_v19(conn, logger):
    """Idempotent v19 migration: ensure planned_slots has target_public_at column.
    
    The upload_scheduler writes recalculated target_public_at to planned_slots
    (line 445 in upload_scheduler.py). This column may be missing on older schemas.
    Also adds go_public_at for lifecycle action reconciliation.
    """
    try:
        conn.execute("ALTER TABLE planned_slots ADD COLUMN target_public_at TIMESTAMP")
        logger.info("Migration v19: added target_public_at column to planned_slots")
    except Exception:
        pass  # column already exists
    
    try:
        conn.execute("ALTER TABLE planned_slots ADD COLUMN go_public_at TIMESTAMP")
        logger.info("Migration v19: added go_public_at column to planned_slots")
    except Exception:
        pass  # column already exists


def _migrate_v20(conn, logger):
    """Idempotent v20: channel_insights table for AI analysis results.

    Also applies v20.1 additions (heartbeat, retry, phase_detail) if missing.
    NOTE: ALTER TABLE must run BEFORE executescript() — schema_v20.sql's
    CREATE INDEX references heartbeat_at which may not exist yet on tables
    created by a previous migration run without the column.
    """
    # v20.1: add resilience columns BEFORE executescript (idempotent)
    # so CREATE INDEX doesn't fail on missing columns in pre-existing tables.
    for col, col_type in [
        ("heartbeat_at", "TIMESTAMP"),
        ("retry_count", "INTEGER DEFAULT 0"),
        ("phase_detail", "TEXT"),
    ]:
        try:
            conn.execute(
                f"ALTER TABLE channel_insights ADD COLUMN {col} {col_type}"
            )
        except Exception:
            pass  # column already exists
    # v20.1: add heartbeat index — safe now columns exist
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ci_heartbeat "
            "ON channel_insights(heartbeat_at)"
        )
    except Exception:
        pass

    schema_v20 = Path(__file__).parent / "schema_v20.sql"
    if schema_v20.exists():
        with open(schema_v20) as f:
            conn.executescript(f.read())
    logger.info("Migration: v20 schema applied (channel_insights)")


def _migrate_v21(conn, logger):
    """Idempotent v21: UNIQUE partial index on shorts(source_video_id, start_time, end_time)
    
    Prevents duplicate clip shorts from the same source video at the same time range.
    The WHERE clause ensures NULL source_video_id (native shorts) are excluded.
    """
    try:
        # Clean any pre-existing duplicates before creating the constraint.
        # Keep the oldest short and delete newer duplicates for each (source_video_id, start_time, end_time).
        conn.execute("""
            DELETE FROM shorts
            WHERE id NOT IN (
                SELECT MIN(id) FROM shorts
                WHERE source_video_id IS NOT NULL
                GROUP BY source_video_id, start_time, end_time
            )
            AND source_video_id IS NOT NULL
        """)
        deleted = conn.total_changes
        if deleted > 0:
            logger.warning(
                "Migration v21: cleaned %d duplicate clip short(s) before adding UNIQUE constraint",
                deleted,
            )

        # Create partial UNIQUE index (SQLite 3.8.0+ supports WHERE on indexes)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_shorts_unique_clip
            ON shorts(source_video_id, start_time, end_time)
            WHERE source_video_id IS NOT NULL
        """)
        logger.info("Migration v21: UNIQUE partial index on shorts(source_video_id, start_time, end_time) created")
    except Exception as e:
        logger.error("Migration v21 failed: %s", e)
        raise


def _migrate_v22(conn, logger):
    """Idempotent v22: script_generation_attempts table + scripts.emergency_mode column.
    
    - script_generation_attempts: structured failure logging per model/attempt
    - scripts.emergency_mode: flag for scripts generated in emergency mode (all models failed)
    """
    # ── Create table (idempotent via CREATE TABLE IF NOT EXISTS) ──
    schema_v22 = Path(__file__).parent / "schema_v22.sql"
    if schema_v22.exists():
        with open(schema_v22) as f:
            sql = f.read()
        # Run CREATE TABLE / CREATE INDEX (already idempotent)
        # ALTER TABLE ADD COLUMN is NOT idempotent in SQLite — check first.
        for stmt_text in sql.split(";"):
            stmt_text = stmt_text.strip()
            if not stmt_text:
                continue
            # A semicolon-delimited chunk may START with comment lines
            # (schema_v22.sql has comments before CREATE TABLE).  Strip the
            # comment LINES so the real statement is not skipped.
            _kept = []
            for _ln in stmt_text.split("\n"):
                if _ln.strip().startswith("--"):
                    continue
                _kept.append(_ln)
            stmt_text = "\n".join(_kept).strip()
            if not stmt_text:
                continue
            if stmt_text.upper().startswith("ALTER TABLE"):
                col_name = "emergency_mode"
                existing = conn.execute(
                    f"PRAGMA table_info('scripts')"
                ).fetchall()
                col_names = [row[1] for row in existing]
                if col_name not in col_names:
                    conn.execute(stmt_text)
            else:
                conn.execute(stmt_text)
    logger.info("Migration: v22 schema applied (script_generation_attempts + emergency_mode)")


def _migrate_v23(conn, logger):
    """Idempotent v23: videos.published_verified_at + published_retry_at columns.
    
    Supports the hybrid time+API verification system:
    - When target_public_at has passed, a background thread verifies via YouTube API
    - published_verified_at tracks last successful verification timestamp
    - published_retry_at schedules the next retry if YouTube hasn't published yet
    """
    # Check columns exist before adding (SQLite ALTER TABLE is not idempotent)
    existing = conn.execute("PRAGMA table_info('videos')").fetchall()
    col_names = [row[1] for row in existing]
    
    for col in ["published_verified_at", "published_retry_at", "published_retry_count"]:
        if col not in col_names:
            default = "INTEGER NOT NULL DEFAULT 0" if col == "published_retry_count" else "TIMESTAMP"
            conn.execute(f"ALTER TABLE videos ADD COLUMN {col} {default}")
    
    logger.info("Migration: v23 schema applied (published verification columns)")


def _migrate_v24(conn, logger):
    """Idempotent v24: Fix raw_content.url UNIQUE constraint to per-channel.

    Before: url TEXT NOT NULL UNIQUE (global — prevents different channels
            from indexing the same YouTube viral video).
    After:  url TEXT NOT NULL, UNIQUE(url, canal) (per-channel dedup).

    Recreates the table with the corrected constraint, preserving all
    row IDs so foreign key references from scripts.raw_content_id remain valid.
    """
    # Check if already applied — look for our explicit unique index
    existing = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_raw_unique_url_canal'"
    ).fetchone()
    if existing:
        logger.info("Migration: v24 already applied (idx_raw_unique_url_canal exists)")
        return

    # Check all columns exist in raw_content (columns from v4/v6 migrations)
    expected_cols = [
        "id", "source", "subreddit", "url", "title", "text",
        "score", "scraped_at", "used", "canal",
        "status", "scheduled_at", "source_mode",
        "viral_original_title", "viral_original_description",
        "viral_original_thumbnail_url", "viral_original_video_url",
        "viral_views", "viral_upload_date", "viral_duration_sec",
        "viral_channel_name", "viral_score", "viral_script_es", "viral_meta_json",
    ]
    existing_cols_info = conn.execute("PRAGMA table_info('raw_content')").fetchall()
    existing_cols = [row[1] for row in existing_cols_info]

    # Build column list from what actually exists
    cols_present = [c for c in expected_cols if c in existing_cols]
    cols_absent = [c for c in expected_cols if c not in existing_cols]
    if cols_absent:
        logger.warning("Migration v24: columns missing in raw_content: %s", cols_absent)

    col_list = ", ".join(cols_present)
    select_cols = ", ".join(cols_present)

    logger.info("Migration v24: recreating raw_content with UNIQUE(url, canal)...")

    # Disable FK checks for this connection (we preserve all IDs)
    conn.execute("PRAGMA foreign_keys = 0")

    # Build CREATE TABLE dynamically based on available columns
    create_sql = """CREATE TABLE raw_content_v24 (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        source      TEXT NOT NULL,
        subreddit   TEXT,"""
    if "url" in cols_present:
        create_sql += "\n        url         TEXT NOT NULL,"
    if "title" in cols_present:
        create_sql += "\n        title       TEXT NOT NULL,"
    if "text" in cols_present:
        create_sql += "\n        text        TEXT NOT NULL,"
    if "score" in cols_present:
        create_sql += "\n        score       INTEGER DEFAULT 0,"
    if "scraped_at" in cols_present:
        create_sql += "\n        scraped_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
    if "used" in cols_present:
        create_sql += "\n        used        BOOLEAN DEFAULT 0,"
    if "canal" in cols_present:
        create_sql += "\n        canal       TEXT DEFAULT 'canal2',"
    for col in ["status", "scheduled_at", "source_mode"]:
        if col in cols_present:
            if col == "source_mode":
                create_sql += f"\n        {col} TEXT DEFAULT 'original',"
            elif col in ("status", "scheduled_at"):
                create_sql += f"\n        {col} TEXT,"
    viral_cols = [
        "viral_original_title", "viral_original_description",
        "viral_original_thumbnail_url", "viral_original_video_url",
        "viral_channel_name", "viral_upload_date", "viral_script_es", "viral_meta_json",
    ]
    viral_int_cols = ["viral_views", "viral_duration_sec"]
    viral_real_cols = ["viral_score"]
    for col in viral_cols:
        if col in cols_present:
            create_sql += f"\n        {col} TEXT,"
    for col in viral_int_cols:
        if col in cols_present:
            create_sql += f"\n        {col} INTEGER DEFAULT 0,"
    for col in viral_real_cols:
        if col in cols_present:
            create_sql += f"\n        {col} REAL DEFAULT 0.0,"
    # NEW: per-channel unique constraint
    create_sql += "\n        UNIQUE(url, canal)\n    )"

    # Execute table migration
    conn.execute(create_sql)

    # Copy data
    insert_sql = f"INSERT OR IGNORE INTO raw_content_v24 ({col_list}) SELECT {select_cols} FROM raw_content"
    conn.execute(insert_sql)

    row_count = conn.execute("SELECT COUNT(*) FROM raw_content_v24").fetchone()[0]
    logger.info("Migration v24: copied %d rows to new table", row_count)

    # Drop old table and rename
    conn.execute("DROP TABLE raw_content")
    conn.execute("ALTER TABLE raw_content_v24 RENAME TO raw_content")

    # Recreate indexes
    conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_unused ON raw_content(canal, used, scraped_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_source ON raw_content(source)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_url ON raw_content(url)")
    if "source_mode" in cols_present:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_source_mode ON raw_content(source_mode)")
    if "viral_score" in cols_present:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_viral_score ON raw_content(viral_score)")

    # Explicit unique index as migration checkpoint
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_raw_unique_url_canal ON raw_content(url, canal)")

    # Re-enable FK checks
    conn.execute("PRAGMA foreign_keys = 1")

    logger.info("Migration: v24 schema applied (raw_content UNIQUE(url, canal))")


def _migrate_v25(conn, logger):
    """Idempotent v25: Add performance indexes for dashboard, monitor, and pipeline queries.

    These indexes eliminate full table scans on videos, generation_jobs, shorts,
    and video_stats_history — the three most expensive tables for the dashboard.
    """
    indexes = [
        # P0: videos by status+channel — eliminates full scan on every dashboard/monitor/pipeline load
        ("idx_videos_status_channel", "videos", "(status, channel_id)"),
        # P0: videos by created_at — time-range filters in dashboard, cleanup, monitor
        ("idx_videos_created_at", "videos", "(created_at)"),
        # P1: scheduled publishing queries (target_public_at IS NOT NULL)
        ("idx_videos_target_public",
         "videos", "(target_public_at) WHERE target_public_at IS NOT NULL"),
        # P1: generation_jobs by status — count_active_jobs, count_active_longform_jobs
        ("idx_jobs_status", "generation_jobs", "(status)"),
        # P2: shorts by channel+type — native short topic dedup
        ("idx_shorts_channel_type", "shorts", "(channel_id, type)"),
        # P2: video_stats_history partial index — accelerates MAX(id) WHERE views>0 pattern
        ("idx_vsh_video_views",
         "video_stats_history", "(video_id, views) WHERE views > 0"),
        # P3: channel_stats_history by fetched_at for delta calculation in channel row loop
        ("idx_csh_fetched_at", "channel_stats_history", "(channel_id, fetched_at)"),
    ]

    created = 0
    for idx_name, table, columns in indexes:
        # Check if index already exists
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name = ?",
            (idx_name,)
        ).fetchone()
        if existing:
            continue
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table}{columns}")
            created += 1
        except Exception as exc:
            logger.warning("Migration v25: failed to create %s: %s", idx_name, exc)

    if created:
        logger.info("Migration: v25 created %d performance indexes", created)
    else:
        logger.info("Migration: v25 already applied (all indexes exist)")


def _migrate_v26(conn, logger):
    """Idempotent v26: upload_health_checks table + videos.yt_failed_ids.

    upload_health_checks: post-upload processing monitoring.
    Schedules API checks at 5min, 30min, 2h after upload to detect
    YouTube encoding failures that happen after initial verification.

    videos.yt_failed_ids: JSON array of previous yt_video_ids for
    uploads that failed processing, preserving history across retries.
    """
    # ── upload_health_checks table ──
    conn.execute("""
        CREATE TABLE IF NOT EXISTS upload_health_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER REFERENCES videos(id),
            yt_video_id TEXT NOT NULL,
            channel_slug TEXT NOT NULL,
            check_at TIMESTAMP NOT NULL,
            attempt INTEGER DEFAULT 1,
            status TEXT DEFAULT 'pending',
            result TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_health_checks_pending "
        "ON upload_health_checks(status, check_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_health_checks_video "
        "ON upload_health_checks(video_id)"
    )

    # ── videos.yt_failed_ids column ──
    existing = conn.execute("PRAGMA table_info('videos')").fetchall()
    col_names = [row[1] for row in existing]
    if "yt_failed_ids" not in col_names:
        conn.execute("ALTER TABLE videos ADD COLUMN yt_failed_ids TEXT DEFAULT ''")

    logger.info("Migration: v26 schema applied (upload_health_checks + yt_failed_ids)")


def _migrate_v27(conn, logger):
    """Idempotent v27: platform_videos table for cross-platform video publishing.

    Tracks full video uploads to non-YouTube platforms (Facebook, Rumble, TikTok)
    for monetization diversification and traffic sourcing.
    """
    import os
    schema_v27 = os.path.join(os.path.dirname(__file__), "schema_v27.sql")
    if os.path.exists(schema_v27):
        with open(schema_v27) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v27: platform_videos table created")
    else:
        logger.warning("Migration v27: schema_v27.sql not found")


def _migrate_v28(conn, logger):
    """Idempotent v28: videos.error_message column for tracking upload failure reasons."""
    existing = conn.execute("PRAGMA table_info('videos')").fetchall()
    col_names = [row[1] for row in existing]
    if "error_message" not in col_names:
        conn.execute("ALTER TABLE videos ADD COLUMN error_message TEXT DEFAULT ''")
        logger.info("Migration v28: videos.error_message column added")
    else:
        logger.info("Migration v28: already applied")


def _migrate_v29(conn, logger):
    """Idempotent v29: llm_credit_status table for DeepSeek/OpenAI/YouTube quota monitoring."""
    from pathlib import Path as _P
    schema_v19 = _P(__file__).parent / "schema_v19.sql"
    if schema_v19.exists():
        logger.info("Migration v29: running schema_v19.sql (llm_credit_status)")
        with open(schema_v19) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v29: applied")
    else:
        logger.warning("Migration v29: schema_v19.sql not found")


def _migrate_v30(conn, logger):
    """Idempotent v30: channel_demographics table + analytics_data_exists in video_stats_history."""
    import os

    # 1. Create channel_demographics table
    schema_v30 = os.path.join(os.path.dirname(__file__), "schema_v30.sql")
    if os.path.exists(schema_v30):
        with open(schema_v30) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v30: channel_demographics table created (or already exists)")
    else:
        logger.warning("Migration v30: schema_v30.sql not found")

    # 2. Add analytics_data_exists column to video_stats_history (idempotent)
    existing_vsh = {row[1] for row in conn.execute("PRAGMA table_info(video_stats_history)").fetchall()}
    if "analytics_data_exists" not in existing_vsh:
        try:
            conn.execute("ALTER TABLE video_stats_history ADD COLUMN analytics_data_exists INTEGER DEFAULT 0")
            logger.info("Migration v30: added analytics_data_exists column to video_stats_history")
        except Exception as exc:
            logger.warning("Migration v30: failed to add analytics_data_exists: %s", exc)
    else:
        logger.info("Migration v30: analytics_data_exists already exists")


def _migrate_v31(conn, logger):
    """Idempotent v31 migration: A/B testing tables for sequential title/thumbnail optimization.
    
    Creates:
      - video_ab_tests: per-video state machine for sequential A/B testing
      - title_formula_performance: accumulated learnings per formula type
    
    Protocol:
      Día 0: Upload with title_v1 + 1 thumbnail
      Día 2 (+48h): If CTR < threshold, rotate thumbnail or title (never both)
      Día 4 (+48h more): Compare CTR_v1 vs CTR_v2, keep winner
    """
    import os
    
    # 1. Run schema file (CREATE TABLE IF NOT EXISTS — idempotent)
    schema_v31 = os.path.join(os.path.dirname(__file__), "schema_v31.sql")
    if os.path.exists(schema_v31):
        with open(schema_v31) as f:
            conn.executescript(f.read())
        conn.commit()
        logger.info("Migration v31: AB testing tables created (or already exist)")
    else:
        logger.warning("Migration v31: schema_v31.sql not found")
    
    # 2. Add ctr + impressions columns to video_stats_history (idempotent)
    existing_vsh = {row[1] for row in conn.execute("PRAGMA table_info(video_stats_history)").fetchall()}
    vsh_columns = [
        ("ctr", "REAL"),
        ("impressions", "INTEGER"),
    ]
    for col_name, col_def in vsh_columns:
        if col_name not in existing_vsh:
            try:
                conn.execute(f"ALTER TABLE video_stats_history ADD COLUMN {col_name} {col_def}")
                logger.info("Migration v31: added %s column to video_stats_history", col_name)
            except Exception as exc:
                logger.warning("Migration v31: failed to add %s: %s", col_name, exc)
    
    conn.commit()


def _migrate_v32(conn, logger):
    """Idempotent v32 migration: mark all published shorts as longform_linked.
    
    BACKGROUND: The shorts backfill service consumed ~36k YT API quota units/day
    by calling videos().update() for 15 shorts every 30 min. This was permanently
    disabled because ALL new shorts already include long-form links at upload time
    via build_short_description() in all 7 upload code paths.
    
    This migration:
    1. Marks all published shorts as longform_linked=1 (description already has the link)
    2. Sets system_state.shorts_backfill_completed = "true"
    
    Zero YouTube API calls — database-only.
    """
    import time as _time
    
    # 1. Mark all published shorts with youtube_ids as already linked
    result = conn.execute("""
        UPDATE shorts 
        SET longform_linked = 1, 
            longform_linked_at = datetime('now','localtime')
        WHERE status = 'published' 
          AND youtube_id IS NOT NULL 
          AND youtube_id != ''
          AND (longform_linked = 0 OR longform_linked IS NULL)
    """)
    updated = conn.rowcount if hasattr(conn, 'rowcount') else result.rowcount
    if updated:
        logger.info("Migration v32: marked %d published shorts as longform_linked=1", updated)
    else:
        logger.debug("Migration v32: no shorts needed longform_linked update")
    
    # 2. Set backfill state to completed
    try:
        conn.execute("""
            INSERT OR REPLACE INTO system_state (key, value, updated_at)
            VALUES ('shorts_backfill_completed', 'true', datetime('now','localtime'))
        """)
        conn.execute("""
            INSERT OR REPLACE INTO system_state (key, value, updated_at)
            VALUES ('shorts_backfill_updated', ?, datetime('now','localtime'))
        """, (str(updated if updated else 0),))
        logger.info("Migration v32: shorts_backfill state marked as completed")
    except Exception as exc:
        logger.debug("Migration v32: system_state update skipped (%s)", exc)
    
    conn.commit()


def _migrate_v33(conn, logger):
    """Idempotent v33 migration: delete zero-valued channel_stats_history rows
    that create false valleys in dashboard growth charts.

    Root cause: when the YT Data API fails and falls back to Analytics API,
    channel_analytics dicts often lack subscriberCount/viewCount, so
    insert_channel_stats() stored rows with subscribers=0 + total_views=0.

    This migration only targets channels that have at least one non-zero
    snapshot (to avoid deleting legitimate initial-zero rows).
    """
    # Delete zero rows for channels that have at least one non-zero snapshot
    result = conn.execute("""
        DELETE FROM channel_stats_history
        WHERE id IN (
            SELECT csh.id FROM channel_stats_history csh
            WHERE csh.subscribers = 0 AND csh.total_views = 0
              AND csh.channel_id IN (
                  SELECT DISTINCT channel_id FROM channel_stats_history
                  WHERE subscribers > 0 OR total_views > 0
              )
        )
    """)
    deleted = conn.rowcount if hasattr(conn, 'rowcount') else result.rowcount
    if deleted:
        logger.info(
            "Migration v33: deleted %d zero-valued channel_stats_history rows (false valleys)",
            deleted,
        )
    else:
        logger.debug(
            "Migration v33: no zero-valued channel_stats_history rows to clean up"
        )

    conn.commit()


def _migrate_v34(conn, logger):
    """Idempotent v34 migration: add thumbnail_verified column to videos.

    Tracks whether the custom thumbnail has been verified post-upload.
    0 = not verified yet (may or may not have been uploaded)
    1 = verified successfully present on YT
    """
    try:
        conn.execute(
            "ALTER TABLE videos ADD COLUMN thumbnail_verified INTEGER DEFAULT 0"
        )
        logger.info("Migration v34: added thumbnail_verified column to videos")
    except sqlite3.OperationalError:
        pass  # column already exists — idempotent
    conn.commit()


def _migrate_v35(conn, logger):
    """Idempotent v35 migration: yt_quota_log table for YouTube API quota tracking.

    Passive accounting — no behavioral changes. Records every YT Data API call
    with its quota cost, channel, operation, and success/error status.

    Used by api/services/quota_tracker.py for real-time quota monitoring.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS yt_quota_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            channel_slug    TEXT NOT NULL DEFAULT 'unknown',
            operation       TEXT NOT NULL,
            units           INTEGER NOT NULL DEFAULT 0,
            yt_id           TEXT DEFAULT '',
            success         INTEGER NOT NULL DEFAULT 1,
            error           TEXT DEFAULT '',
            caller          TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_ytquota_channel_date
        ON yt_quota_log(channel_slug, timestamp)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_ytquota_date
        ON yt_quota_log(timestamp)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_ytquota_operation
        ON yt_quota_log(operation, timestamp)
    """)
    conn.commit()
    logger.info("Migration v35: yt_quota_log table ensured")


def _migrate_v36(conn, logger):
    """Idempotent v36: performance indexes for dashboard and pipeline speed.

    Targets:
      - video_stats_history: partial indexes for views>0 / likes>0 filter patterns
        that cause full table scans in get_dashboard_data() channels query.
      - generation_jobs: composite index on (action, status) for
        count_active_longform_jobs / count_running_longform_jobs.
      - videos: composite index on (status, video_path) for pipeline_status.
      - shorts: index on (status, published_at) for engagement queries.
      - channel_stats_history: partial index for subscribers>0 on delta lookups.
    """
    indexes = [
        # P0: video_stats_history partial indexes for channels subquery patterns
        # Each channel row runs MAX(id) WHERE views > 0 — without this it's a full table scan
        ("idx_vsh_video_views_partial",
         "video_stats_history", "(video_id, views) WHERE views > 0"),
        ("idx_vsh_video_likes_partial",
         "video_stats_history", "(video_id, likes) WHERE likes > 0"),
        ("idx_vsh_video_comments_partial",
         "video_stats_history", "(video_id, comments) WHERE comments > 0"),

        # P0: generation_jobs action+status composite — used per tick in dispatch loop
        ("idx_jobs_action_status",
         "generation_jobs", "(action, status)"),

        # P1: videos status+video_path for pipeline_status query
        ("idx_videos_status_path",
         "videos", "(status, video_path) WHERE video_path IS NOT NULL AND video_path != ''"),

        # P1: shorts status+published_at for engagement / dashboard queries
        ("idx_shorts_status_published",
         "shorts", "(status, published_at) WHERE status = 'published'"),

        # P2: channel_stats_history partial for delta lookups with non-zero values
        ("idx_csh_subs_partial",
         "channel_stats_history",
         "(channel_id, fetched_at) WHERE subscribers > 0"),

        # P2: short_stats partial for views / likes — mirrors v25 video_stats_history pattern
        ("idx_ss_short_views_partial",
         "short_stats", "(short_id, views) WHERE views > 0"),
        ("idx_ss_short_likes_partial",
         "short_stats", "(short_id, likes) WHERE likes > 0"),
    ]

    created = 0
    for idx_name, table, columns in indexes:
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name = ?",
            (idx_name,)
        ).fetchone()
        if existing:
            continue
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table}{columns}")
            created += 1
        except Exception as exc:
            logger.warning("Migration v36: failed to create %s: %s", idx_name, exc)

    if created:
        logger.info("Migration v36: created %d performance indexes", created)
    else:
        logger.info("Migration v36: all indexes already exist")


def _migrate_v37(conn, logger):
    """Idempotent v37 migration: clean up stale/noisy pipeline_alerts.

    Resolves two classes of alerts that were left active incorrectly:

    1. publish_delayed alerts for videos that have since published. The
       lifecycle_monitor's _auto_resolve_completed() now handles these going
       forward, but historical rows need a one-time backfill.

    2. failed alerts caused by intentional A/B re-tests ("Aborted by re-test"),
       which are not real failures and should never have raised a critical alert.
    """
    # ── 1. publish_delayed for already-published videos ──
    result = conn.execute("""
        UPDATE pipeline_alerts
        SET resolved = 1,
            resolved_at = datetime('now'),
            acknowledged = 1,
            message = message || ' [v37: video ya publicado]'
        WHERE resolved = 0
          AND alert_type = 'publish_delayed'
          AND entity_type = 'video'
          AND entity_id IN (
              SELECT id FROM videos
              WHERE status IN ('published', 'uploaded', 'ready')
          )
    """)
    published_cleaned = conn.rowcount if hasattr(conn, 'rowcount') else result.rowcount

    # ── 2. failed alerts from intentional A/B re-tests ──
    result = conn.execute("""
        UPDATE pipeline_alerts
        SET resolved = 1,
            resolved_at = datetime('now'),
            acknowledged = 1,
            message = message || ' [v37: abort intencional re-test]'
        WHERE resolved = 0
          AND alert_type = 'failed'
          AND (title LIKE '%re-test%' OR message LIKE '%re-test%')
    """)
    retest_cleaned = conn.rowcount if hasattr(conn, 'rowcount') else result.rowcount

    conn.commit()

    total = published_cleaned + retest_cleaned
    if total:
        logger.info(
            "Migration v37: resolved %d stale alerts (%d publish_delayed, %d re-test)",
            total, published_cleaned, retest_cleaned,
        )
    else:
        logger.debug("Migration v37: no stale alerts to clean up")


def _migrate_v38(conn, logger):
    """Idempotent v38: atomic project-level YouTube quota reservations."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS yt_quota_reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            quota_day_pt TEXT NOT NULL,
            operation TEXT NOT NULL,
            content_class TEXT NOT NULL,
            units INTEGER NOT NULL CHECK(units > 0),
            status TEXT NOT NULL DEFAULT 'reserved',
            reference_id TEXT NOT NULL DEFAULT '',
            expires_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finalized_at TEXT
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_yt_quota_reservation_reference
        ON yt_quota_reservations(project_id, quota_day_pt, operation, reference_id)
        WHERE reference_id != ''
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_yt_quota_reservation_budget
        ON yt_quota_reservations(project_id, quota_day_pt, status)
    """)
    conn.commit()
    logger.info("Migration v38: yt_quota_reservations table ensured")


def _migrate_v39(conn, logger):
    """Idempotent v39: persisted confirmations for safe full replans."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS safe_replan_confirmations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            snapshot_hash TEXT NOT NULL,
            plan_json TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_safe_replan_confirmations_expiry
        ON safe_replan_confirmations(expires_at, used_at)
    """)
    conn.commit()
    logger.info("Migration v39: safe_replan_confirmations table ensured")


def _migrate_v40(conn, logger):
    """Idempotent v40: extend pipeline_alerts.entity_type CHECK to allow 'channel'.

    The channel circuit breaker (v26) creates per-channel alerts with
    entity_type='channel', but the original CHECK only allowed
    ('video', 'short', 'system'). SQLite cannot ALTER a CHECK constraint,
    so the table is rebuilt in place (data-preserving) with the wider CHECK.

    Uses the 12-step SQLite table-rebuild pattern:
      create new table → copy rows → drop old → rename → recreate indexes.
    """
    try:
        # Inspect the current CHECK to detect whether the migration already ran
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='pipeline_alerts'"
        ).fetchone()
        cur_sql = sql[0] if sql else ""
        if "entity_type IN ('video', 'short', 'system', 'channel')" in cur_sql:
            logger.debug("Migration v40: pipeline_alerts already allows 'channel'")
            return
        if "pipeline_alerts" not in cur_sql:
            logger.debug("Migration v40: pipeline_alerts table missing — nothing to do")
            return

        logger.info("Migration v40: rebuilding pipeline_alerts to allow entity_type='channel'")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            CREATE TABLE pipeline_alerts_new (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type     TEXT NOT NULL CHECK(entity_type IN ('video', 'short', 'system', 'channel')),
                entity_id       INTEGER,
                channel_id      INTEGER REFERENCES channels(id) ON DELETE SET NULL,
                alert_type      TEXT NOT NULL,
                severity        TEXT NOT NULL DEFAULT 'warning',
                title           TEXT NOT NULL,
                message         TEXT,
                metadata_json   TEXT,
                acknowledged    BOOLEAN DEFAULT 0,
                resolved        BOOLEAN DEFAULT 0,
                resolved_at     TIMESTAMP,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE SET NULL
            )
        """)
        conn.execute("""
            INSERT INTO pipeline_alerts_new (
                id, entity_type, entity_id, channel_id, alert_type, severity,
                title, message, metadata_json, acknowledged, resolved,
                resolved_at, created_at
            )
            SELECT id, entity_type, entity_id, channel_id, alert_type, severity,
                   title, message, metadata_json, acknowledged, resolved,
                   resolved_at, created_at
            FROM pipeline_alerts
        """)
        conn.execute("DROP TABLE pipeline_alerts")
        conn.execute("ALTER TABLE pipeline_alerts_new RENAME TO pipeline_alerts")
        # Recreate the original indexes exactly (incl. the partial unique one).
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_active ON pipeline_alerts(acknowledged, resolved, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_entity ON pipeline_alerts(entity_type, entity_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_severity ON pipeline_alerts(severity, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_channel ON pipeline_alerts(channel_id, created_at)")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_unique_active
            ON pipeline_alerts(entity_type, entity_id, alert_type)
            WHERE resolved = 0
        """)
        conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys=ON")
        logger.info("Migration v40: pipeline_alerts rebuilt — 'channel' entity type enabled")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        logger.warning("Migration v40: failed (%s) — channel alerts will not be available", exc)


def _migrate_v41(conn, logger):
    """Idempotent v41: extend lifecycle_events.entity_type CHECK to allow 'system'.

    System-level audit events (e.g. quota_recovered) are logged via
    log_event() with entity_type='system' from api/main.py and
    api/routers/system.py, but the original CHECK only allowed
    ('video', 'short'). SQLite cannot ALTER a CHECK constraint,
    so the table is rebuilt in place (data-preserving) with the wider CHECK
    — same pattern as v40 for pipeline_alerts.
    """
    try:
        # Inspect the current CHECK to detect whether the migration already ran
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='lifecycle_events'"
        ).fetchone()
        cur_sql = sql[0] if sql else ""
        if "entity_type IN ('video', 'short', 'system')" in cur_sql:
            logger.debug("Migration v41: lifecycle_events already allows 'system'")
            return
        if "lifecycle_events" not in cur_sql:
            logger.debug("Migration v41: lifecycle_events table missing — nothing to do")
            return

        logger.info("Migration v41: rebuilding lifecycle_events to allow entity_type='system'")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            CREATE TABLE lifecycle_events_new (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type     TEXT NOT NULL CHECK(entity_type IN ('video', 'short', 'system')),
                entity_id       INTEGER NOT NULL,
                channel_id      INTEGER REFERENCES channels(id) ON DELETE SET NULL,
                event           TEXT NOT NULL,
                phase           TEXT,
                status          TEXT NOT NULL DEFAULT 'started',
                message         TEXT,
                metadata_json   TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO lifecycle_events_new (
                id, entity_type, entity_id, channel_id, event, phase, status,
                message, metadata_json, created_at
            )
            SELECT id, entity_type, entity_id, channel_id, event, phase, status,
                   message, metadata_json, created_at
            FROM lifecycle_events
        """)
        conn.execute("DROP TABLE lifecycle_events")
        conn.execute("ALTER TABLE lifecycle_events_new RENAME TO lifecycle_events")
        # Recreate the original indexes exactly.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_entity ON lifecycle_events(entity_type, entity_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_channel ON lifecycle_events(channel_id, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_event ON lifecycle_events(event, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_time ON lifecycle_events(created_at)")
        conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys=ON")
        logger.info("Migration v41: lifecycle_events rebuilt — 'system' entity type enabled")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
            conn.execute("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        logger.warning("Migration v41: failed (%s) — system lifecycle events will not be available", exc)


def _migrate_v42(conn, logger):
    """Idempotent v42: cancel doomed UNLINKED pending clip slots (v27 cleanup).

    Under the v26/v27 model, clip shorts are pre-rendered right after the long
    video is generated, and pre_render_clip_shorts_for_video() creates a
    shorts_planned_slots row LINKED to the ready short (short_id NOT NULL).
    Pending clip slots with short_id IS NULL are therefore anomalous: they were
    created by the legacy recovery planner referencing scheduled-publish
    (private) source videos that yt-dlp cannot download once the local MP4 is
    gone — every dispatch attempt failed and the slot was retried until
    cancelled, wasting scheduler ticks.

    This migration cancels such doomed slots (idempotent; nothing to do once
    they are gone). A slot is kept only when its source is genuinely uncovered
    AND the local MP4 still exists (dispatch can extract from the file).
    """
    try:
        rows = conn.execute(
            """SELECT id, source_video_id FROM shorts_planned_slots
               WHERE short_type = 'clip'
                 AND status = 'pending'
                 AND short_id IS NULL"""
        ).fetchall()
        cancelled = 0
        for row in rows:
            slot_id = row["id"]
            src = row["source_video_id"]
            doomed = False
            if src is None:
                doomed = True  # no source at all → can never dispatch
            else:
                # Covered by a ready/published short or another pending/running
                # slot for the same source → duplicate → cancel.
                cov = conn.execute(
                    """SELECT
                         (SELECT COUNT(*) FROM shorts
                           WHERE type = 'clip'
                             AND status IN ('ready', 'published')
                             AND source_video_id = ?) AS s_cnt,
                         (SELECT COUNT(*) FROM shorts_planned_slots
                           WHERE short_type = 'clip'
                             AND status IN ('pending', 'running')
                             AND source_video_id = ?
                             AND id != ?) AS p_cnt""",
                    (src, src, slot_id),
                ).fetchone()
                if cov and (cov["s_cnt"] or cov["p_cnt"]):
                    doomed = True
                else:
                    # Uncovered source: keep only if the local MP4 exists.
                    vid = conn.execute(
                        "SELECT video_path FROM videos WHERE id = ?", (src,)
                    ).fetchone()
                    local_ok = False
                    if vid and vid["video_path"]:
                        try:
                            local_ok = os.path.exists(vid["video_path"])
                        except Exception:
                            local_ok = False
                    doomed = not local_ok
            if doomed:
                conn.execute(
                    """UPDATE shorts_planned_slots
                       SET status = 'cancelled',
                           error_message = 'cancelled: unlinked clip slot without fulfilled source (v42 cleanup)',
                           updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (slot_id,),
                )
                cancelled += 1
        conn.commit()
        if cancelled:
            logger.info(
                "Migration v42: cancelled %d doomed unlinked clip slot(s)", cancelled,
            )
        else:
            logger.debug("Migration v42: no doomed unlinked clip slots to cancel")
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.warning("Migration v42: failed (%s)", exc)


def _migrate_v43(conn, logger):
    """Idempotent v43: progress detail counters on videos.

    progress_current / progress_total let the subprocess worker persist
    granular counters (upload bytes done/total, or scene x/y during render)
    so the API monitor can broadcast them to the progress bar even when the
    generation runs in a separate process.
    """
    for col, col_type in [
        ("progress_current", "INTEGER"),
        ("progress_total", "INTEGER"),
    ]:
        try:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {col} {col_type}")
            logger.info("Migration v43: added videos.%s", col)
        except Exception:
            pass  # column already exists


def _migrate_v44(conn, logger):
    """Idempotent v44: social redistribution — stats + pacing.

    Extends the cross-platform publishing system (v27) with:
    - Snapshot stats columns on platform_videos (fast UI display).
    - platform_video_stats time-series table (espejo de video_stats_history).
    - redistribution_state per-channel/platform pacing (warmup, daily cap,
      backoff) para el backfill progresivo sin riesgo de ban.
    """
    # 1. Snapshot stats columns on platform_videos (idempotent)
    pv_cols = {row[1] for row in conn.execute("PRAGMA table_info('platform_videos')").fetchall()}
    for col, col_type in [
        ("views", "INTEGER DEFAULT 0"),
        ("likes", "INTEGER DEFAULT 0"),
        ("comments", "INTEGER DEFAULT 0"),
        ("reposts", "INTEGER DEFAULT 0"),
        ("queue_order", "INTEGER"),
    ]:
        if col not in pv_cols:
            try:
                conn.execute(f"ALTER TABLE platform_videos ADD COLUMN {col} {col_type}")
                logger.info("Migration v44: added platform_videos.%s", col)
            except Exception as exc:
                logger.warning("Migration v44: failed to add platform_videos.%s: %s", col, exc)

    # 2. platform_video_stats time-series table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS platform_video_stats (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            platform_video_id  INTEGER NOT NULL REFERENCES platform_videos(id) ON DELETE CASCADE,
            platform           TEXT    NOT NULL,
            views              INTEGER DEFAULT 0,
            likes              INTEGER DEFAULT 0,
            comments           INTEGER DEFAULT 0,
            reposts            INTEGER DEFAULT 0,
            fetched_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pvs_platform_video "
        "ON platform_video_stats(platform_video_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pvs_platform "
        "ON platform_video_stats(platform)"
    )

    # 3. redistribution_state pacing table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS redistribution_state (
            channel_id       INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            platform         TEXT    NOT NULL,
            daily_cap        INTEGER DEFAULT 3,
            warmup_until     TIMESTAMP,
            backoff_until    TIMESTAMP,
            last_publish_at  TIMESTAMP,
            updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (channel_id, platform)
        )
    """)
    conn.commit()
    logger.info("Migration v44: redistribution tables ensured")


def _migrate_v45(conn, logger):
    """Idempotent v45 migration: thumbnail_style/layout columns en videos.

    Cierra el loop CTR→estilo (D2, ago 2026): con la instrumentación de CTR
    (video_stats_history.ctr, B1) cada video guarda el estilo visual de su
    miniatura (p.ej. "distress_signal") y su layout (p.ej. "split_face") para
    poder medir qué packaging genera mejor CTR e iterar con datos.
    """
    try:
        conn.execute(
            "ALTER TABLE videos ADD COLUMN thumbnail_style TEXT DEFAULT ''"
        )
        logger.info("Migration v45: added thumbnail_style column to videos")
    except sqlite3.OperationalError:
        pass  # column already exists — idempotent
    try:
        conn.execute(
            "ALTER TABLE videos ADD COLUMN thumbnail_layout TEXT DEFAULT ''"
        )
        logger.info("Migration v45: added thumbnail_layout column to videos")
    except sqlite3.OperationalError:
        pass  # column already exists — idempotent
    conn.commit()


def _migrate_v46(conn, logger):
    """Idempotent v46: social account identity fields.

    Extends channel_social_accounts so each platform credential can carry the
    full account identity used during signup (kept at hand inside Autotube):
    - account_email            → email used to register the account (plain).
    - account_email_password   → password of that email (Fernet-encrypted).
    - account_password         → login password of the platform web UI (Fernet).
    - notes                    → free notes (recovery info, phone, etc.).

    encrypted_password stays untouched: it remains the API token/key consumed
    by the publishers (rumble key, dailymotion client JSON, fb page token,
    bluesky app password, mastodon token).
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info('channel_social_accounts')").fetchall()}
    for col, col_type in [
        ("account_email", "TEXT"),
        ("account_email_password", "TEXT"),
        ("account_password", "TEXT"),
        ("notes", "TEXT"),
    ]:
        if col not in cols:
            try:
                conn.execute(
                    f"ALTER TABLE channel_social_accounts ADD COLUMN {col} {col_type}"
                )
                logger.info("Migration v46: added channel_social_accounts.%s", col)
            except Exception as exc:
                logger.warning("Migration v46: failed to add channel_social_accounts.%s: %s", col, exc)
    conn.commit()
    logger.info("Migration v46: social account identity fields ensured")


def _migrate_v47(conn, logger):
    """Idempotent v47: channel-level signup identity (contact email + phone).

    Each channel carries the email account created for it (used to register
    its social media accounts) and the phone number used to create that email.
    Stored at channel level (not per-platform) so the Redes tab can show the
    identity used during signup. Values are plain (non-secret) contact data;
    platform credentials keep living in channel_social_accounts (encrypted).
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info('channels')").fetchall()}
    for col, col_type in [
        ("contact_email", "TEXT"),
        ("contact_phone", "TEXT"),
    ]:
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {col} {col_type}")
                logger.info("Migration v47: added channels.%s", col)
            except Exception as exc:
                logger.warning("Migration v47: failed to add channels.%s: %s", col, exc)
    conn.commit()
    logger.info("Migration v47: channel contact identity fields ensured")


def _migrate_v48(conn, logger):
    """Idempotent v48: shorts real-publication visibility fields.

    Adds columns to track the REAL publication truth of each short:
      - publish_at      : scheduled publish time (ISO). Set at upload when the
                          short is uploaded private + publishAt. NULL if immediate.
      - yt_visibility   : last known real status on YouTube
                          ('public' | 'scheduled' | 'private' | 'age_restricted'
                           | 'removed' | 'unavailable' | '').
      - yt_checked_at   : ISO timestamp of the last external reconciliation.
      - yt_checked_source : how it was verified ('rss' | 'ytdlp' | 'data_api' | 'studio').
      - actual_published_at : when the reconciliador confirmed the short is really
                          public on YouTube (ISO). NULL while scheduled/private.

    Status semantics (ago 2026): a short uploaded PRIVATE with a future publishAt
    is written with status='scheduled' (NOT 'published'); the reconciliador flips
    it to 'published' only once the external truth confirms it is public (0 cuota,
    RSS/yt-dlp). published_at always keeps the UPLOAD timestamp (the anti-spam caps
    count subidas by date(published_at), so it must never be NULLed for a short
    that has a youtube_id).
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info('shorts')").fetchall()}
    for col, col_type in [
        ("publish_at", "TEXT"),
        ("yt_visibility", "TEXT DEFAULT ''"),
        ("yt_checked_at", "TEXT"),
        ("yt_checked_source", "TEXT DEFAULT ''"),
        ("actual_published_at", "TEXT"),
    ]:
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE shorts ADD COLUMN {col} {col_type}")
                logger.info("Migration v48: added shorts.%s", col)
            except Exception as exc:
                logger.warning("Migration v48: failed to add shorts.%s: %s", col, exc)
    conn.commit()
    logger.info("Migration v48: shorts real-publication visibility fields ensured")


def _migrate_v49(conn, logger):
    """Idempotent v49: durable recovery checkpoint ledger."""
    schema = Path(__file__).parent / "schema_v49.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
    columns = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    for column in ("thumbnail_text", "thumbnail_badge_text"):
        if column not in columns:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {column} TEXT DEFAULT ''")
    conn.commit()
    if schema.exists():
        logger.info("Migration v49: recovery checkpoints table ensured")


def _seed_default_reminders(conn, logger):
    """Seed the one-shot operator follow-ups (audit CO, ago 2026).

    INSERT OR IGNORE + unique(entity_type, entity_id) ⇒ se insertan UNA vez,
    aunque migrate_v2 se ejecute en cada arranque. Al vencer, el loop
    `reminders` de api/main.py las emite como alerta de sistema
    (scheduled_reminder_due) para revisión humana — nunca ejecuta nada en
    silencio.
    """
    try:
        now = datetime.utcnow()
        defaults = [
            (1, 1, "Revisión stats: cobertura OAuth y métricas Analytics",
             "Verificar cobertura de impresiones/CTR/retención tras el despliegue: "
             "canales sin token o sin scope yt-analytics.readonly figuran como "
             "'requiere autorización'. Corregir autorizaciones y re-recolectar "
             "desde el dashboard.",
             1),
            (2, 7, "Revisión distribución: impresiones, indexación y estados",
             "Comparar impresiones confirmadas vs 0, estados de publicación "
             "(deleted_on_yt, uploaded_private, unlisted) y restricciones por canal. "
             "Diagnosticar distribución ANTES de tocar packaging. No confundir "
             "cero impresiones con mal CTR.",
             7),
            (3, 14, "Revisión packaging: CTR y coherencia título-miniatura",
             "Evaluar CTR por vídeo y coherencia título-miniatura. Con poco tráfico, "
             "no concluir con <500 impresiones por variante o <7 días de exposición. "
             "No ejecutar A/B de título y miniatura a la vez.",
             14),
            (4, 30, "Decisión editorial: topic-market fit, retención y pilares",
             "Evaluar retención ponderada, pilares con fit y abandonos. Decidir "
             "mantener/iterar/abandonar ángulos. No aumentar volumen como solución "
             "automática.",
             30),
        ]
        for entity_id, offset_days, title, message, days in defaults:
            due_at = (now + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
            conn.execute(
                """INSERT OR IGNORE INTO scheduled_reminders
                   (entity_type, entity_id, title, message, alert_type, due_at, status, metadata_json)
                   VALUES ('system', ?, ?, ?, 'scheduled_reminder_due', ?, 'pending', ?)""",
                (entity_id, title, message, due_at,
                 json.dumps({"offset_days": offset_days, "scope": "audit_follow_up"})),
            )
        logger.info("Migration v50: default operator reminders ensured (T+1/7/14/30)")
    except Exception as exc:
        logger.warning("Migration v50: could not seed default reminders: %s", exc)


def _migrate_v50(conn, logger):
    """Idempotent v50: analytics completeness + collection-runs ledger + reminders.

    1. video_stats_history: añade retention_pct (retención media %) y
       analytics_window_days (ventana analizada) para que el dashboard muestre
       retención persistida con semántica real de ventana.
    2. stats_collection_runs: ledger por canal de cada recolección manual.
    3. scheduled_reminders: recordatorios operativos que solo alertan.
    """
    # ── 1. video_stats_history columns ──
    try:
        vsh = {row[1] for row in conn.execute("PRAGMA table_info(video_stats_history)").fetchall()}
        for col, ddl in (("retention_pct", "REAL DEFAULT 0"),
                         ("analytics_window_days", "INTEGER DEFAULT 365")):
            if col not in vsh:
                try:
                    conn.execute(f"ALTER TABLE video_stats_history ADD COLUMN {col} {ddl}")
                    logger.info("Migration v50: added video_stats_history.%s", col)
                except sqlite3.OperationalError as exc:
                    logger.warning("Migration v50: failed to add %s: %s", col, exc)
    except Exception as exc:
        logger.warning("Migration v50: video_stats_history check failed: %s", exc)

    # ── 2. Tables ──
    schema = Path(__file__).parent / "schema_v50.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
        logger.info("Migration v50: stats_collection_runs + scheduled_reminders ensured")

    # ── 3. Seed operator reminders (one-shot) ──
    _seed_default_reminders(conn, logger)
    conn.commit()
    logger.info("Migration v50: complete")


def _migrate_v51(conn, logger):
    """Idempotent v51: DB-owned delivery profiles, claims and replan ledger."""
    profile_schema = Path(__file__).parent / "schema_v51.sql"
    # Create the relation first so older v51 deployments can receive the new
    # global-shorts column before the seed INSERT is replayed.
    conn.execute("""CREATE TABLE IF NOT EXISTS delivery_profiles (
        state TEXT PRIMARY KEY CHECK(state IN ('strike','recovery','normal')),
        public_videos_per_day INTEGER NOT NULL CHECK(public_videos_per_day >= 0),
        native_shorts_per_day INTEGER NOT NULL DEFAULT 1,
        global_shorts_per_day INTEGER NOT NULL DEFAULT 6,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    profile_columns = {row[1] for row in conn.execute("PRAGMA table_info(delivery_profiles)")}
    if "global_shorts_per_day" not in profile_columns:
        conn.execute("ALTER TABLE delivery_profiles ADD COLUMN global_shorts_per_day INTEGER NOT NULL DEFAULT 6")
    # Policy values belong to the migration/data model, not scheduler code.
    conn.executescript(profile_schema.read_text(encoding="utf-8"))
    conn.execute("""CREATE TABLE IF NOT EXISTS channel_delivery_state (
        channel_id INTEGER PRIMARY KEY REFERENCES channels(id) ON DELETE CASCADE,
        state TEXT NOT NULL DEFAULT 'strike' CHECK(state IN ('strike','recovery','normal')),
        override_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS scheduling_replan_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
        date_key TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(channel_id, date_key, reason)
    )""")
    # Migrate the previous system_state representation without overwriting
    # explicit rows already created by an operator.
    conn.execute("""INSERT OR IGNORE INTO channel_delivery_state(channel_id, state, override_json)
        SELECT c.id, COALESCE(ss.value, 'strike'),
               COALESCE(ov.value, '{}')
        FROM channels c
        LEFT JOIN system_state ss ON ss.key = 'channel_delivery_state_' || c.id
        LEFT JOIN system_state ov ON ov.key = 'channel_delivery_override_' || c.id""")
    # Existing duplicate active targets are diagnosed and deterministically
    # cancelled before the unique protection is installed.
    duplicate_slots = conn.execute("""SELECT COUNT(*) FROM (SELECT id,
        ROW_NUMBER() OVER (PARTITION BY channel_id,target_public_at ORDER BY id) rn
        FROM planned_slots WHERE status IN ('pending','running') AND target_public_at IS NOT NULL)
        WHERE rn > 1""").fetchone()[0]
    duplicate_jobs = conn.execute("""SELECT COUNT(*) FROM (SELECT id,
        ROW_NUMBER() OVER (PARTITION BY video_id ORDER BY id) rn FROM generation_jobs
        WHERE action='upload_only' AND status IN ('queued','running') AND video_id IS NOT NULL)
        WHERE rn > 1""").fetchone()[0]
    conn.execute("""UPDATE planned_slots SET status='cancelled'
        WHERE id IN (SELECT duplicate_id FROM (
          SELECT id AS duplicate_id, ROW_NUMBER() OVER
            (PARTITION BY channel_id, target_public_at ORDER BY id) AS rn
          FROM planned_slots
          WHERE status IN ('pending','running') AND target_public_at IS NOT NULL
        ) WHERE rn > 1)""")
    conn.execute("""UPDATE generation_jobs SET status='failed', error_msg='v51 duplicate cleanup'
        WHERE id IN (SELECT duplicate_id FROM (
          SELECT id AS duplicate_id, ROW_NUMBER() OVER
            (PARTITION BY video_id ORDER BY id) AS rn
          FROM generation_jobs
          WHERE action='upload_only' AND status IN ('queued','running') AND video_id IS NOT NULL
        ) WHERE rn > 1)""")
    conn.execute("""INSERT INTO system_state(key,value) VALUES('scheduling_v51_duplicate_cleanup',?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
        (json.dumps({"planned_slots": duplicate_slots, "upload_jobs": duplicate_jobs}),))
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_active_planned_public_target
        ON planned_slots(channel_id, target_public_at)
        WHERE status IN ('pending','running') AND target_public_at IS NOT NULL""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_active_upload_job_per_video
        ON generation_jobs(video_id)
        WHERE action='upload_only' AND status IN ('queued','running') AND video_id IS NOT NULL""")
    for table, columns in {
        "planned_slots": (("claimed_by", "TEXT"), ("claimed_at", "TEXT")),
        "videos": (("upload_claimed_by", "TEXT"), ("upload_claimed_at", "TEXT")),
    }.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, ddl in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_planned_slots_claim ON planned_slots(status, claimed_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_upload_claim ON videos(status, upload_claimed_at)")
    conn.commit()
    logger.info("Migration v51: delivery claims ensured")


def _migrate_v52(conn, logger):
    """Persist enforcement evidence without rewriting historical audit rows.

    Old alerts are deliberately imported as ``inferred`` and non-enforcing:
    they remain visible, but cannot retroactively change a channel's pacing.
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS channel_enforcement_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
        classification TEXT NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        source TEXT NOT NULL,
        scope TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        enforced INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_enforcement_events_channel_time
        ON channel_enforcement_events(channel_id, occurred_at)""")
    # Compatibility import is idempotent and never deletes or updates alerts.
    conn.execute("""INSERT INTO channel_enforcement_events
        (channel_id, classification, evidence_json, source, scope, occurred_at, enforced)
        SELECT channel_id, 'inferred',
               COALESCE(metadata_json, '{}'), 'legacy_pipeline_alerts',
               'channel_id:' || channel_id, created_at, 0
          FROM pipeline_alerts p
         WHERE channel_id IS NOT NULL
           AND alert_type IN ('spam_strike', 'silent_removal')
           AND NOT EXISTS (
               SELECT 1 FROM channel_enforcement_events e
                WHERE e.source='legacy_pipeline_alerts'
                  AND e.channel_id=p.channel_id
                  AND e.occurred_at=p.created_at
           )""")
    conn.commit()
    logger.info("Migration v52: explicit channel enforcement evidence ensured")


def _migrate_v53(conn, logger):
    """Reserve account upload capacity atomically across all channels."""
    conn.execute("""CREATE TABLE IF NOT EXISTS account_upload_reservations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account TEXT NOT NULL,
        date_key TEXT NOT NULL,
        content_key TEXT NOT NULL,
        claimant TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'reserved'
            CHECK(state IN ('reserved', 'consumed')),
        reserved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT NOT NULL,
        UNIQUE(account, date_key, content_key)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_account_upload_reservations_day
        ON account_upload_reservations(account, date_key, state)""")
    conn.commit()
    logger.info("Migration v53: account upload reservations ensured")


def _migrate_v54(conn, logger):
    """Split the account upload budget per content type (long/short).

    Longs y shorts tienen pools independientes de cupo diario por cuenta
    Google, de modo que un tipo jamás ocupa el cupo del otro. La columna
    ``content_type`` distingue las reservas; las filas legacy (pre-v54) se
    asumen 'long' (default) y son transitorias (consumed/expiran por día).
    """
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(account_upload_reservations)").fetchall()]
        if "content_type" not in cols:
            conn.execute(
                """ALTER TABLE account_upload_reservations
                   ADD COLUMN content_type TEXT NOT NULL DEFAULT 'long'"""
            )
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_account_upload_reservations_type
                   ON account_upload_reservations(account, date_key, content_type, state)"""
            )
            conn.commit()
            logger.info("Migration v54: content_type column added to account_upload_reservations")
        else:
            logger.info("Migration v54: content_type already present, skipped")
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Migration v54 failed (non-fatal): %s", exc)


def _migrate_v55(conn, logger):
    """Idempotent v55: thumbnail diversity columns (tema-primero, sep 2026).

    Guarda por vídeo el tono dominante, el rol de la cara y el sujeto concreto
    de la miniatura. Junto con ``thumbnail_style``/``thumbnail_layout`` (v45)
    permite que cada nueva miniatura evite repetir el layout y el color de las
    anteriores del mismo canal.
    """
    for column in ("thumbnail_color_key", "thumbnail_face_role", "thumbnail_subject"):
        try:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {column} TEXT DEFAULT ''")
            logger.info("Migration v55: added %s column to videos", column)
        except sqlite3.OperationalError:
            pass  # already present — idempotent
    conn.commit()


def _migrate_v56(conn, logger):
    """Idempotent v56: scheduled read-only editorial review ledger (ESR)."""
    schema = Path(__file__).parent / "schema_v56.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
        conn.commit()
        logger.info("Migration v56: editorial review checkpoints ensured")


def _migrate_v57(conn, logger):
    """Idempotent v57: review governance ledger + long-form external visibility."""
    schema = Path(__file__).parent / "schema_v57.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
    columns = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    for column, definition in (
        ("yt_visibility", "TEXT DEFAULT ''"),
        ("yt_checked_at", "TEXT"),
        ("yt_checked_source", "TEXT DEFAULT ''"),
        ("actual_published_at", "TEXT"),
    ):
        if column not in columns:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {column} {definition}")
    conn.commit()
    logger.info("Migration v57: review tasks and long-form visibility ensured")



def _migrate_v58(conn, logger):
    """Idempotent v58: consumed_topics anti-repetition registry (long+shorts)."""
    schema = Path(__file__).parent / "schema_v58.sql"
    if schema.exists():
        conn.executescript(schema.read_text(encoding="utf-8"))
        conn.commit()
        logger.info("Migration v58: consumed_topics registry ensured")


def _migrate_v59(conn, logger):
    """Idempotent v59: marcado IA — columnas de skip/intentos.

    El backfill se atascaba reintentando indefinidamente ítems que YouTube ya
    había eliminado (``deleted_on_yt``/``unavailable``) y abortaba la sesión
    diaria sin avanzar. Estas columnas permiten descartar ítems no aplicables
    con un motivo auditable, sin falsear ``manual_altered_content_done``.
    """
    new_columns = [
        ("manual_altered_content_skip", "INTEGER DEFAULT 0"),
        ("manual_altered_content_skip_reason", "TEXT"),
        ("manual_altered_content_attempts", "INTEGER DEFAULT 0"),
        ("manual_altered_content_skip_at", "TEXT"),
    ]
    added = 0
    for table in ("videos", "shorts"):
        try:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.OperationalError:
            logger.debug("Migration v59: %s table does not exist yet — skipping", table)
            continue
        for column, definition in new_columns:
            if column not in existing:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    added += 1
                except sqlite3.OperationalError as e:
                    logger.debug("v59 %s.%s: %s", table, column, e)
    conn.commit()
    logger.info("Migration v59: altered-content skip columns ensured (%d added)", added)


def _migrate_v60(conn, logger):
    """Idempotent v60: embudo de alcance (Reporting API reach reports).

    La Analytics API no expone impresiones orgánicas ni su CTR; el Reporting API
    las sirve en bulk por vídeo y día. Estas tablas guardan la serie diaria del
    embudo (impresiones → CTR → retención → watch/subs) y el registro de reportes
    ya descargados para no reprocesarlos.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS video_reach_daily (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            yt_video_id TEXT NOT NULL,
            date TEXT NOT NULL,                       -- YYYY-MM-DD (día YouTube)
            impressions INTEGER DEFAULT 0,            -- video_thumbnail_impressions
            impressions_ctr REAL DEFAULT 0,           -- % clicks/impresiones (0-100)
            retention_pct REAL DEFAULT 0,             -- average_view_duration_percentage
            watch_minutes REAL DEFAULT 0,
            subs_gained INTEGER DEFAULT 0,
            views INTEGER DEFAULT 0,
            traffic_source TEXT,
            source TEXT DEFAULT 'reporting_api',
            fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(channel_id, yt_video_id, date)
        );
        CREATE INDEX IF NOT EXISTS idx_vrd_channel_date
            ON video_reach_daily(channel_id, date);
        CREATE INDEX IF NOT EXISTS idx_vrd_video
            ON video_reach_daily(yt_video_id, date);

        CREATE TABLE IF NOT EXISTS reach_reports_seen (
            report_id TEXT PRIMARY KEY,
            job_id TEXT,
            report_type_id TEXT,
            downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()
    logger.info("Migration v60: video_reach_daily + reach_reports_seen ensured")


def _migrate_v61(conn, logger):
    """Idempotent v61: columnas para shorts generados en worker subprocess.

    ``generation_jobs.result_short_id`` guarda el ``shorts.id`` producido por el
    worker de shorts (que corre en proceso independiente y no puede devolverlo
    por valor de retorno). Sirve para observabilidad y para enlazar el slot si
    hiciera falta; la finalización la hace el propio worker.
    """
    added = 0
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info(generation_jobs)")}
    except sqlite3.OperationalError:
        logger.debug("Migration v61: generation_jobs table does not exist yet — skipping")
        return
    if "result_short_id" not in existing:
        try:
            conn.execute("ALTER TABLE generation_jobs ADD COLUMN result_short_id INTEGER")
            added += 1
        except sqlite3.OperationalError as exc:
            logger.debug("Migration v61: could not add result_short_id (%s)", exc)
    if added:
        conn.commit()
        logger.info("Migration v61: added result_short_id to generation_jobs")
    else:
        logger.debug("Migration v61: result_short_id already present")


def _migrate_v62(conn, logger):
    """Idempotent v62: OverlaySpec columns for the painted thumbnail text (W3).

    ``thumbnail_emphasis``, ``thumbnail_variant_strategy`` and
    ``thumbnail_overlay_source`` let the painted overlay be persisted and
    attributed (CTR per strategy/emphasis), closing the loop where the image
    text used to be neither stored nor validated.
    """
    for column in (
        "thumbnail_emphasis",
        "thumbnail_variant_strategy",
        "thumbnail_overlay_source",
    ):
        try:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {column} TEXT DEFAULT ''")
            logger.info("Migration v62: added %s column to videos", column)
        except sqlite3.OperationalError:
            pass  # already present — idempotent
    conn.commit()


def _migrate_v63(conn, logger):
    """Idempotent v63: A/B thumbnail strategy attribution (W6).

    ``video_ab_tests.thumbnail_variant_strategies`` stores one strategy label
    per variant so CTR can be attributed to a strategy and the active video's
    ``thumbnail_variant_strategy`` can follow the A/B rotation.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(video_ab_tests)")}
    except sqlite3.OperationalError:
        logger.debug("Migration v63: video_ab_tests table does not exist yet — skipping")
        return
    if "thumbnail_variant_strategies" not in cols:
        try:
            conn.execute(
                "ALTER TABLE video_ab_tests ADD COLUMN thumbnail_variant_strategies TEXT DEFAULT '[]'"
            )
            conn.commit()
            logger.info("Migration v63: added thumbnail_variant_strategies to video_ab_tests")
        except sqlite3.OperationalError as exc:
            logger.debug("Migration v63: could not add thumbnail_variant_strategies (%s)", exc)


def _migrate_v64(conn, logger):
    """Idempotent v64: sellos de purga de material (retención 0 días).

    Añade ``purged_at`` a las tablas que referencian assets en disco y
    ``media_purged_at`` a las entidades (videos/shorts). Al purgar el material
    de una entidad ya subida se sella la fecha y se vacían las columnas de
    ruta para no dejar referencias colgantes (las filas se conservan; los
    ``asset_url`` quedan intactos para el dedup cross-video).
    """
    specs = [
        ("video_scenes", ["purged_at"]),
        ("video_asset_history", ["purged_at"]),
        ("short_asset_history", ["purged_at"]),
        ("videos", ["media_purged_at"]),
        ("shorts", ["media_purged_at"]),
    ]
    for table, columns in specs:
        try:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.OperationalError:
            logger.debug("Migration v64: table %s does not exist yet — skipping", table)
            continue
        if not existing:
            logger.debug("Migration v64: table %s has no columns yet — skipping", table)
            continue
        for column in columns:
            if column in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                logger.info("Migration v64: added %s.%s", table, column)
            except sqlite3.OperationalError as exc:
                logger.debug("Migration v64: could not add %s.%s (%s)", table, column, exc)
    conn.commit()


def _migrate_v65(conn, logger):
    """Idempotent v65: candidatos de tema por demanda de búsqueda (Fase 2).

    Fase 2 del experimento de recuperación de alcance: invierte el flujo de
    selección de tema (demanda de búsqueda primero). Guarda las consultas
    semilla y las sugerencias de autocompletado con su score, para que la
    decisión sea auditable y no dependa de la memoria del operador.
    """
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS topic_demand_candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                source TEXT DEFAULT 'autocomplete',
                demand_score REAL DEFAULT 0.0,
                status TEXT DEFAULT 'new',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_topic_demand_channel "
            "ON topic_demand_candidates(channel_id, demand_score DESC, "
            "created_at DESC)"
        )
        logger.info("Migration v65: topic_demand_candidates ensured")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v65 failed: %s", exc)
    conn.commit()


def _migrate_v66(conn, logger):
    """Idempotent v66 (F1): medición fiable del embudo de alcance.

    - Normaliza ``video_reach_daily.date`` a ISO (el CSV real llega ``YYYYMMDD``;
      sin esto el filtro ``date >= date('now', '-30 days')`` no aplica).
    - Añade ``engaged_views`` (distinto de ``views``; clave en Shorts) y
      ``subs_lost``.
    - Crea ``video_reach_traffic_daily`` para no descartar el informe de fuentes
      de tráfico (antes se marcaba como visto sin persistir nada).
    - Fusiona colisiones de fecha al normalizar (suma; CTR y retención
      ponderados), nunca sobrescribe.
    """
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(video_reach_daily)")}
        if "engaged_views" not in cols:
            conn.execute(
                "ALTER TABLE video_reach_daily ADD COLUMN engaged_views INTEGER DEFAULT 0"
            )
        if "subs_lost" not in cols:
            conn.execute(
                "ALTER TABLE video_reach_daily ADD COLUMN subs_lost INTEGER DEFAULT 0"
            )
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v66: adding columns failed: %s", exc)

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS video_reach_traffic_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                yt_video_id TEXT NOT NULL,
                date TEXT NOT NULL,
                traffic_source TEXT NOT NULL,
                views INTEGER DEFAULT 0,
                watch_minutes REAL DEFAULT 0,
                avg_view_duration_pct REAL DEFAULT 0,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(channel_id, yt_video_id, date, traffic_source)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_vrt_channel_date "
            "ON video_reach_traffic_daily(channel_id, date)"
        )
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v66: traffic table failed: %s", exc)

    # ── Normalizar fechas no-ISO (con fusión de colisiones) ──
    try:
        rows = conn.execute(
            "SELECT id, channel_id, yt_video_id, date FROM video_reach_daily "
            "WHERE date IS NOT NULL "
            "AND date GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    _COLS = ("impressions", "impressions_ctr", "retention_pct",
             "watch_minutes", "subs_gained", "views", "engaged_views", "subs_lost")
    merged = 0
    for r in rows:
        src_id, cid, vid, raw_date = r[0], r[1], r[2], r[3]
        iso = normalize_reach_date(raw_date)
        if iso == raw_date:
            continue
        dup = conn.execute(
            "SELECT id FROM video_reach_daily "
            "WHERE channel_id=? AND yt_video_id=? AND date=? AND id!=?",
            (cid, vid, iso, src_id),
        ).fetchone()
        if not dup:
            conn.execute("UPDATE video_reach_daily SET date=? WHERE id=?", (iso, src_id))
            continue
        dst = conn.execute(
            "SELECT id," + ",".join(_COLS) + " FROM video_reach_daily WHERE id=?",
            (dup[0],),
        ).fetchone()
        src = conn.execute(
            "SELECT " + ",".join(_COLS) + " FROM video_reach_daily WHERE id=?",
            (src_id,),
        ).fetchone()
        d = dict(zip(_COLS, dst[1:]))
        s = dict(zip(_COLS, src))
        imp = float(d["impressions"] or 0) + float(s["impressions"] or 0)
        clicks = (float(d["impressions"] or 0) * float(d["impressions_ctr"] or 0)
                  + float(s["impressions"] or 0) * float(s["impressions_ctr"] or 0))
        watch = float(d["watch_minutes"] or 0) + float(s["watch_minutes"] or 0)
        ret = (float(d["retention_pct"] or 0) * float(d["watch_minutes"] or 0)
               + float(s["retention_pct"] or 0) * float(s["watch_minutes"] or 0))
        conn.execute(
            """UPDATE video_reach_daily SET
                 impressions=?, impressions_ctr=?, retention_pct=?,
                 watch_minutes=?, subs_gained=?, views=?, engaged_views=?,
                 subs_lost=?, date=?
               WHERE id=?""",
            (
                int(imp),
                round(clicks / imp, 6) if imp else 0,
                round(ret / watch, 2) if watch else max(
                    float(d["retention_pct"] or 0), float(s["retention_pct"] or 0)
                ),
                watch,
                int(d["subs_gained"] or 0) + int(s["subs_gained"] or 0),
                int(d["views"] or 0) + int(s["views"] or 0),
                int(d["engaged_views"] or 0) + int(s["engaged_views"] or 0),
                int(d["subs_lost"] or 0) + int(s["subs_lost"] or 0),
                iso, dst[0],
            ),
        )
        conn.execute("DELETE FROM video_reach_daily WHERE id=?", (src_id,))
        merged += 1
    if merged:
        logger.info("Migration v66: fusionadas %d fila(s) de fecha duplicada", merged)
    conn.commit()


def _migrate_v67(conn, logger):
    """Idempotent v67 (F3): trazabilidad de la selección editorial.

    Registra, por cada guion generado, por qué se eligió ese tema (ruta,
    consulta de demanda, score, encaje con el nicho, novedad). Sin esto no se
    puede auditar si la estrategia search-first llegó realmente al contenido.
    """
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS content_selection_provenance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL DEFAULT 'script',
                entity_id INTEGER,
                channel_id INTEGER,
                route TEXT,
                topic TEXT,
                demand_query TEXT,
                source TEXT,
                demand_score REAL DEFAULT 0.0,
                niche_fit REAL DEFAULT 0.0,
                novelty_ok INTEGER DEFAULT 1,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_csp_channel "
            "ON content_selection_provenance(channel_id, created_at DESC)"
        )
        logger.info("Migration v67: content_selection_provenance ensured")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v67 failed: %s", exc)
    conn.commit()


def _migrate_v68(conn, logger):
    """Idempotent v68: normalize channel banner/avatar URLs.

    Legacy `channels.banner_url` / `avatar_url` rows point to
    ``/autotube/thumbnails/<slug>/<file>`` (an old nginx rule that no longer
    exists) or to ``/thumbnails/<slug>/<file>``. Behind Apache → panel-gate,
    ``/autotube`` is stripped and FastAPI has no ``/thumbnails`` route, so the
    SPA catch-all returns HTML. Normalize them to the canonical static route
    served by the API: ``/api/static/output/thumbnails/<slug>/<file>``.

    Only rows carrying a legacy prefix are touched, so re-running is a no-op.
    """
    canonical = "/api/static/output/thumbnails/"
    legacy_prefixes = ("/autotube/thumbnails/", "/thumbnails/")

    try:
        for column in ("banner_url", "avatar_url"):
            updated = 0
            for legacy in legacy_prefixes:
                # Exact-prefix match keeps unrelated values (e.g. https URLs)
                # untouched; the NOT LIKE guard makes the second pass idempotent
                # even though the canonical path itself contains "/thumbnails/".
                cur = conn.execute(
                    f"""
                    UPDATE channels
                       SET {column} = REPLACE({column}, ?, ?)
                     WHERE {column} LIKE ?
                       AND {column} NOT LIKE '/api/static/%'
                    """,
                    (legacy, canonical, f"{legacy}%"),
                )
                updated += cur.rowcount if cur.rowcount > 0 else 0
            if updated:
                logger.info(
                    "Migration v68: normalized %d %s row(s)", updated, column
                )
        conn.commit()
        logger.info("Migration v68: channel media URLs normalized")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v68 failed: %s", exc)
        conn.commit()


def _migrate_v10(conn, logger):
    """Idempotent v10 migration: optimal_publish_slots for data-driven peak hour calculation.

    Stores 3 optimal publish slots per channel per content type (long / short),
    calculated daily from YouTube Analytics viewer activity by hour + historical
    video performance data. Supports Spain + LATAM audience split detection.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS optimal_publish_slots (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id          INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            content_type        TEXT NOT NULL DEFAULT 'long',
            slot_rank           INTEGER NOT NULL CHECK(slot_rank BETWEEN 1 AND 5),
            target_hour         INTEGER NOT NULL,
            target_minute       INTEGER NOT NULL DEFAULT 0,
            timezone            TEXT NOT NULL,
            score               REAL DEFAULT 0.0,
            confidence          REAL DEFAULT 0.0,
            audience_focus      TEXT DEFAULT 'blend',
            metrics_snapshot    TEXT DEFAULT '{}',
            data_sources        TEXT DEFAULT '{}',
            audience_split      TEXT DEFAULT '{}',
            calculated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            used_count          INTEGER DEFAULT 0,
            total_views_result  INTEGER DEFAULT 0,
            avg_views_result    REAL DEFAULT 0.0,
            UNIQUE(channel_id, content_type, slot_rank)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ops_channel "
        "ON optimal_publish_slots(channel_id, content_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ops_calculated "
        "ON optimal_publish_slots(calculated_at)"
    )
    conn.commit()
    logger.info("Migration v10: optimal_publish_slots table ensured")


def _migrate_v11(conn, logger):
    """Idempotent v11 migration: media_file_locks table.

    Tracks which files are owned by which active generation jobs,
    so the pipeline cleanup never deletes files that another job
    is still using (race condition fix for black-screen bug).
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS media_file_locks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      INTEGER NOT NULL REFERENCES generation_jobs(id) ON DELETE CASCADE,
            file_path   TEXT NOT NULL,
            locked_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(job_id, file_path)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mfl_job "
        "ON media_file_locks(job_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mfl_path "
        "ON media_file_locks(file_path)"
    )
    conn.commit()
    logger.info("Migration v11: media_file_locks table ensured")


def _pid_alive(pid) -> bool:
    """True si el proceso ``pid`` sigue vivo. None/0/vacío → False."""
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:  # noqa: BLE001 — ESRCH (muerto) o EPERM: no reclamar
        return False


def reap_stale_short_retrying(conn, timeout_minutes: int = 360) -> list:
    """Reclama jobs de shorts atascados en 'retrying' sin worker vivo.

    El camino de reintento de shorts marca el job como 'retrying' antes de
    re-despacharlo, pero ante un crash/kill/deploy la fila nunca se cierra y se
    acumula indefinidamente (observado oct-2026: 3500+ huérfanos). Marca como
    'failed' los jobs ``generate_*short`` en 'retrying' con antigüedad >
    ``timeout_minutes`` cuyo ``worker_pid`` no está vivo.

    Devuelve la lista de dicts reclamados para el informe del janitor.
    """
    rows = conn.execute(
        """
        SELECT id AS job_id, worker_pid, channel_id, action,
               CAST((julianday('now') - julianday(COALESCE(started_at, created_at))) * 1440 AS INTEGER) AS elapsed_min
        FROM generation_jobs
        WHERE status = 'retrying'
          AND action LIKE 'generate_%short'
          AND (julianday('now') - julianday(COALESCE(started_at, created_at))) * 1440 > ?
        """,
        (int(timeout_minutes),),
    ).fetchall()

    reaped: list = []
    for row in rows:
        r = dict(row)
        if _pid_alive(r.get("worker_pid")):
            continue
        conn.execute(
            "UPDATE generation_jobs SET status='failed', "
            "error_msg='Orphaned retry: no live worker', "
            "finished_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='retrying'",
            (r["job_id"],),
        )
        reaped.append(r)
    return reaped


class ExtendedDatabase(Database):
    """Extended DB with channel, video scene, and job management."""

    # ── YouTube quota reservations ──────────────────────────────

    def reserve_youtube_quota(
        self,
        *,
        project_id: str,
        quota_day_pt: str,
        operation: str,
        content_class: str,
        units: int,
        reference_id: str,
        automatic_budget: int,
    ) -> dict:
        """Atomically reserve quota before a YouTube API operation.

        Reservations, rather than completed uploads, are the admission source
        of truth. This closes the race where several workers all observe spare
        budget and start 1,600-unit uploads concurrently.
        """
        if units <= 0 or automatic_budget <= 0:
            return {"granted": False, "reason": "invalid_budget"}

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """SELECT id, status FROM yt_quota_reservations
                       WHERE project_id=? AND quota_day_pt=? AND operation=?
                         AND reference_id=?""",
                    (project_id, quota_day_pt, operation, reference_id),
                ).fetchone()
                if existing:
                    if existing["status"] == "consumed":
                        conn.commit()
                        return {"granted": False, "reason": "already_consumed"}
                    conn.commit()
                    return {
                        "granted": existing["status"] == "reserved",
                        "reservation_id": existing["id"],
                        "reason": "existing_reservation",
                    }

                used = conn.execute(
                    """SELECT COALESCE(SUM(units), 0) AS total
                       FROM yt_quota_reservations
                       WHERE project_id=? AND quota_day_pt=?
                         AND status IN ('reserved', 'consumed')""",
                    (project_id, quota_day_pt),
                ).fetchone()["total"]
                if int(used or 0) + units > automatic_budget:
                    conn.commit()
                    return {
                        "granted": False,
                        "reason": "automatic_budget_exhausted",
                        "used_units": int(used or 0),
                        "budget_units": automatic_budget,
                    }

                cursor = conn.execute(
                    """INSERT INTO yt_quota_reservations
                       (project_id, quota_day_pt, operation, content_class, units,
                        status, reference_id, expires_at)
                       VALUES (?, ?, ?, ?, ?, 'reserved', ?, datetime('now', '+2 hours'))""",
                    (project_id, quota_day_pt, operation, content_class, units, reference_id),
                )
                conn.commit()
                return {"granted": True, "reservation_id": cursor.lastrowid}
            except Exception:
                conn.rollback()
                raise

    def finalize_youtube_quota_reservation(self, reservation_id: int, *, consumed: bool) -> None:
        """Finalize a reservation after the API attempt; failures may cost quota."""
        status = "consumed" if consumed else "released"
        with self._connect() as conn:
            conn.execute(
                """UPDATE yt_quota_reservations
                   SET status=?, finalized_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='reserved'""",
                (status, reservation_id),
            )
            conn.commit()

    def expire_youtube_quota_reservations(self) -> int:
        """Release stale reservations from workers that never reached YouTube."""
        with self._connect() as conn:
            count = conn.execute(
                """UPDATE yt_quota_reservations
                   SET status='released', finalized_at=CURRENT_TIMESTAMP
                   WHERE status='reserved' AND expires_at IS NOT NULL
                     AND expires_at <= datetime('now')"""
            ).rowcount
            conn.commit()
        return count
    
    # ── Channels ──────────────────────────────────────────────
    
    def create_channel(self, name: str, slug: str, config: dict = None) -> Optional[int]:
        with self._connect() as conn:
            try:
                cursor = conn.execute(
                    "INSERT INTO channels (name, slug, config_json) VALUES (?, ?, ?)",
                    (name, slug, json.dumps(config or {}, ensure_ascii=False)),
                )
                conn.commit()
                ch_id = cursor.lastrowid
                # Create output dirs for this channel
                from config.settings import OUTPUT_DIR
                for d in ["audio", "images", "videos", "thumbnails"]:
                    (OUTPUT_DIR / d / slug).mkdir(parents=True, exist_ok=True)
                return ch_id
            except sqlite3.IntegrityError:
                return None
    
    def update_channel(self, channel_id: int, name: str = None, slug: str = None, 
                       config: dict = None, active: bool = None,
                       google_account: str = None) -> bool:
        fields, values = [], []
        if name is not None:
            fields.append("name = ?"); values.append(name)
            fields.append("updated_at = CURRENT_TIMESTAMP")
        if slug is not None:
            fields.append("slug = ?"); values.append(slug)
            fields.append("updated_at = CURRENT_TIMESTAMP")
        if config is not None:
            fields.append("config_json = ?"); values.append(json.dumps(config, ensure_ascii=False))
            fields.append("updated_at = CURRENT_TIMESTAMP")
        if active is not None:
            fields.append("active = ?"); values.append(active)
        if google_account is not None:
            fields.append("google_account = ?"); values.append(google_account)
        if not fields:
            return False
        values.append(channel_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE channels SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True

    # ── Egress aislado (nov 2026) ─────────────────────────────────────
    def set_channel_egress_status(self, slug: str, status: str,
                                  last_ip: str = None,
                                  gateway_version: str = None) -> bool:
        """Persiste el estado del gateway egress de un canal.

        ``status`` ∈ ``unmanaged | provisioning | up | down | error | suspended``.
        """
        fields = ["egress_status = ?", "updated_at = CURRENT_TIMESTAMP"]
        values: list = [status]
        if last_ip is not None:
            fields.append("egress_last_ip = ?")
            values.append(last_ip)
        if gateway_version is not None:
            fields.append("egress_gateway_version = ?")
            values.append(gateway_version)
        if status == "up":
            fields.append("egress_last_verified_at = CURRENT_TIMESTAMP")
        values.append(slug)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE channels SET {', '.join(fields)} WHERE slug = ?", values
            )
            conn.commit()
            return cur.rowcount > 0

    def set_channel_egress_managed(self, channel_id: int, managed: bool,
                                   expected_ip: str = None, mode: str = None,
                                   label: str = None, status: str = None,
                                   group: str = None, account: str = None) -> bool:
        """Marca/desmarca un canal como gestionado (flag durable en DB)."""
        fields = ["egress_managed = ?", "updated_at = CURRENT_TIMESTAMP"]
        values: list = [1 if managed else 0]
        if expected_ip is not None:
            fields.append("egress_expected_ip = ?")
            values.append(expected_ip)
        if mode is not None:
            fields.append("egress_mode = ?")
            values.append(mode)
        if label is not None:
            fields.append("egress_label = ?")
            values.append(label)
        if status is not None:
            fields.append("egress_status = ?")
            values.append(status)
        if group is not None:
            fields.append("egress_group = ?")
            values.append(group)
        if account is not None:
            fields.append("egress_account = ?")
            values.append(account)
        values.append(channel_id)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE channels SET {', '.join(fields)} WHERE id = ?", values
            )
            conn.commit()
            return cur.rowcount > 0

    def get_egress_managed_channels(self) -> list[dict]:
        """Canales con la marca durable de egress gestionado."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channels WHERE egress_managed = 1 ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_channel_profile_fields(
        self,
        channel_id: int,
        description: str = None,
        banner_url: str = None,
        avatar_url: str = None,
        yt_channel_id: str = None,
        yt_channel_url: str = None,
    ) -> bool:
        """Update channel visual profile fields (description, banner, avatar)."""
        fields, values = [], []
        if description is not None:
            fields.append("description = ?"); values.append(description)
        if banner_url is not None:
            fields.append("banner_url = ?"); values.append(banner_url)
        if avatar_url is not None:
            fields.append("avatar_url = ?"); values.append(avatar_url)
        if yt_channel_id is not None:
            fields.append("yt_channel_id = ?"); values.append(yt_channel_id)
        if yt_channel_url is not None:
            fields.append("yt_channel_url = ?"); values.append(yt_channel_url)
        if not fields:
            return False
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(channel_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE channels SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True
    
    def delete_channel(self, channel_id: int) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM planned_slots WHERE channel_id = ?", (channel_id,))
            conn.execute("DELETE FROM video_scenes WHERE video_id IN (SELECT id FROM videos WHERE channel_id = ?)", (channel_id,))
            conn.execute("DELETE FROM videos WHERE channel_id = ?", (channel_id,))
            conn.execute("DELETE FROM generation_jobs WHERE channel_id = ?", (channel_id,))
            conn.execute("DELETE FROM content_schedules WHERE channel_id = ?", (channel_id,))
            conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            conn.commit()
        return True
    
    def get_channel(self, channel_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        return dict(row) if row else None
    
    def get_channels(self, active_only: bool = False) -> list[dict]:
        with self._connect() as conn:
            q = "SELECT * FROM channels"
            if active_only:
                q += " WHERE active = 1"
            q += " ORDER BY created_at DESC"
            rows = conn.execute(q).fetchall()
        return [dict(r) for r in rows]
    
    def get_channel_by_slug(self, slug: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None

    def get_overlapping_scheduled_videos(
        self,
        channel_id: int,
        status: str = "uploaded_private",
        target_public_at: str = None,
    ) -> list[dict]:
        """Find videos with the same target_public_at in a given status.

        Used by fix_canal4_overlap.py to detect and remediate batches of
        videos that were scheduled at identical publish times.

        Args:
            channel_id: Channel to check.
            status: Video status filter (default: uploaded_private).
            target_public_at: Specific target to look for. If None,
                              finds all groups with >=2 videos sharing
                              the same target_public_at.

        Returns:
            List of video dicts sorted by id ascending.
        """
        with self._connect() as conn:
            if target_public_at:
                rows = conn.execute(
                    """SELECT v.* FROM videos v
                       WHERE v.channel_id = ?
                         AND v.status = ?
                         AND v.target_public_at = ?
                       ORDER BY v.id ASC""",
                    (channel_id, status, target_public_at),
                ).fetchall()
            else:
                # Find all groups where 2+ videos share the same target
                rows = conn.execute(
                    """SELECT v.* FROM videos v
                       WHERE v.channel_id = ?
                         AND v.status = ?
                         AND v.target_public_at IN (
                           SELECT target_public_at FROM videos
                           WHERE channel_id = ? AND status = ?
                             AND target_public_at IS NOT NULL
                           GROUP BY target_public_at
                           HAVING COUNT(*) >= 2
                         )
                       ORDER BY v.target_public_at, v.id ASC""",
                    (channel_id, status, channel_id, status),
                ).fetchall()
        return [dict(r) for r in rows]

    # ── Videos (extended) ────────────────────────────────────
    
    def get_videos(self, channel_id: int = None, status: str = None, limit: int = 50,
                    offset: int = 0, playlist_id: int = None,
                    source_mode: str = None) -> list[dict]:
        with self._connect() as conn:
            q = ("SELECT v.*, c.name as channel_name, "
                 "yp.name as target_playlist_name "
                 "FROM videos v "
                 "LEFT JOIN channels c ON v.channel_id = c.id "
                 "LEFT JOIN youtube_playlists yp ON v.target_playlist_id = yp.id "
                 "WHERE 1=1")
            params = []
            if channel_id is not None:
                q += " AND v.channel_id = ?"
                params.append(channel_id)
            if playlist_id is not None:
                q += " AND v.target_playlist_id = ?"
                params.append(playlist_id)
            if source_mode:
                q += " AND v.source_mode = ?"
                params.append(source_mode)
            if status:
                q += " AND v.status = ?"
                params.append(status)
            else:
                # Exclude videos deleted from YouTube (soft-delete),
                # failed/error videos, and cancelled videos by default to
                # keep listings clean. Pass the status explicitly to see them.
                q += " AND v.status NOT IN ('deleted_on_yt', 'error', 'cancelled')"
            q += " ORDER BY v.created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]
    
    def get_video(self, video_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT v.*, c.name as channel_name, "
                "yp.name as target_playlist_name "
                "FROM videos v "
                "LEFT JOIN channels c ON v.channel_id = c.id "
                "LEFT JOIN youtube_playlists yp ON v.target_playlist_id = yp.id "
                "WHERE v.id = ?", (video_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_videos_published_today(self, channel_id: int) -> int:
        """Count videos successfully uploaded/published today for a channel.

        Used by the recovery planner to determine how many of today's
        target videos have already been published.

        Returns count of videos where:
        - channel_id matches
        - uploaded_at is today (local time)
        - yt_video_id is not null (successfully uploaded to YouTube)
        - status is one of: uploaded, uploaded_private, published
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM videos
                   WHERE channel_id = ?
                     AND DATE(uploaded_at) = DATE('now', 'localtime')
                     AND yt_video_id IS NOT NULL
                     AND status IN ('uploaded', 'uploaded_private', 'published')""",
                (channel_id,),
            ).fetchone()
        return row["cnt"] if row else 0
    
    def update_video(self, video_id: int, **kwargs) -> bool:
        allowed = ["titulo_final", "description", "tags_json", "title_options",
                    "privacy_status", "status", "progress", "progress_phase",
                    "video_path", "thumbnail_path", "audio_path", "duracion_seg",
                    "script_id", "channel_id", "canal", "checkpoint_data", "timing_data",
                    "source_url", "source_mode",
                    # ── Custom thumbnail verification (v64) ──
                    # Without this key the verifier's update was silently
                    # dropped and every cycle re-set the same thumbnail,
                    # burning quota (50 units per call).
                    "thumbnail_verified",
                    # ── Scheduled publishing ──
                    "publish_mode", "target_public_at", "published_at",
                    "peak_source", "auto_playlist_id", "auto_playlist_name",
                    "target_playlist_id", "target_playlist_slug",
                    "manual_altered_content_done", "manual_end_screens_done",
                    "manual_altered_content_skip", "manual_altered_content_skip_reason",
                    "manual_altered_content_attempts", "manual_altered_content_skip_at",
                    "generation_started_at", "generation_finished_at",
                    "scheduled_upload_at",
                    # ── Published verification (v23) ──
                    "published_verified_at", "published_retry_at",
                    "published_retry_count",
                    # ── Cache-busting for frontend ──
                    "updated_at",
                    # ── Error diagnostics (v26) ──
                    "error_message",
                    # ── Progress detail counters (v43) ──
                    "progress_current", "progress_total",
                    # ── Packaging overlay / OverlaySpec (v49/v62) ──
                    # These were silently dropped before (not in `allowed`),
                    # which is why thumbnail_text was empty for every uploaded
                    # video and the upload gate's overlay check was a no-op.
                    "thumbnail_text", "thumbnail_badge_text",
                    "thumbnail_emphasis", "thumbnail_variant_strategy",
                    "thumbnail_overlay_source",
                    # ── Thumbnail QC (v74) ──
                    "thumbnail_qc_score", "thumbnail_qc_issues",
                    "thumbnail_pipeline_version",
                    "thumbnail_overlay_l1", "thumbnail_overlay_l2"]
        
        # ── Guard: never overwrite status to 'error' if video was already uploaded ──
        # A video with a YouTube ID was successfully published. Pipeline failures
        # (zombie threads, orphan detector races) must not overwrite that fact.
        if kwargs.get("status") == "error":
            existing = self.get_video(video_id)
            if existing and existing.get("yt_video_id"):
                logger.warning(
                    "Rejecting status='error' for video #%d: "
                    "already uploaded to YouTube (yt_video_id=%s)",
                    video_id, existing["yt_video_id"])
                kwargs = {k: v for k, v in kwargs.items() if k != "status"}
        
        fields, values = [], []
        ignored = []
        for k, v in kwargs.items():
            if k in allowed and v is not None:
                fields.append(f"{k} = ?")
                if isinstance(v, (list, dict)):
                    values.append(json.dumps(v, ensure_ascii=False))
                else:
                    values.append(v)
            elif v is not None:
                ignored.append(k)
        if not fields:
            if ignored:
                logger.warning(
                    "update_video(%s) ignored: no updatable columns in %s",
                    video_id, sorted(ignored),
                )
            return False
        if ignored:
            logger.debug(
                "update_video(%s) ignored non-updatable columns: %s",
                video_id, sorted(ignored),
            )
        # ── Choke point de título (P1, dic 2026) ──────────────────
        # Los títulos cortados a media frase («…las civilizaciones que
        # borraron») se colaban por ~8 escritores distintos de titulo_final.
        # Aquí se rechaza el valor inválido y se conserva el anterior.
        if "titulo_final" in fields:
            idx = fields.index("titulo_final")
            candidate = values[idx]
            guarded = self._guard_title(video_id, candidate)
            if guarded is None:
                fields.pop(idx)
                values.pop(idx)
                if not fields:
                    logger.error(
                        "update_video(%s): titulo_final rechazado y sin otros cambios",
                        video_id,
                    )
                    return False
            else:
                values[idx] = guarded

        values.append(video_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE videos SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True

    def _guard_title(self, video_id: int, candidate):
        """Devuelve un título publicable o None si no hay ninguno válido."""
        try:
            from pipeline.title_guard import guard_title_or_keep
        except Exception:  # pragma: no cover - import defensivo
            return candidate
        current = None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT titulo_final FROM videos WHERE id = ?", (video_id,)
                ).fetchone()
            if row:
                current = row["titulo_final"] if not isinstance(row, tuple) else row[0]
        except Exception:  # pragma: no cover - defensivo
            current = None
        if candidate == current:
            return candidate
        try:
            kept = guard_title_or_keep(candidate, current, label=f"update_video({video_id})")
        except Exception as exc:  # pragma: no cover - fail-open
            logger.warning("title_guard falló para el vídeo %s: %s", video_id, exc)
            return candidate
        if kept is None:
            return None
        return kept

    def claim_upload_video(self, video_id: int, claimant: str) -> bool:
        """Atomically reserve an awaiting-upload video for one dispatcher."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """UPDATE videos SET status='uploading', upload_claimed_by=?,
                   upload_claimed_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='awaiting_upload'
                     AND (yt_video_id IS NULL OR yt_video_id='')""",
                (claimant, video_id),
            ).rowcount
            conn.commit()
        return updated == 1

    def reserve_account_upload_slot(self, account: str, content_key: str,
                                    claimant: str, ttl_minutes: int = 180, *,
                                    content_type: str = "long") -> bool:
        """Atomically reserve one daily upload slot for a Google account.

        The reservation spans all channels linked to the account and closes the
        check-then-upload race between concurrent workers. Expired reservations
        are removed before counting so crashed workers do not consume capacity
        permanently.

        ``content_type`` ("long" | "short") selects an INDEPENDENT daily pool:
        longs and shorts never compete for the same budget (ago 2026). A short
        no longer reserves/consumes a long-form slot nor vice versa — an active
        shorts drain can't starve longs and, critically, pending long-forms no
        longer block shorts out of their own pool. Each type counts only its own
        real uploads today + its own active reservations against its own cap.

        Timestamps are compared by their Madrid calendar day (parsed, not raw
        string) because ``videos.published_at`` is stored as ISO-8601
        ("2026-09-09T03:17:39+00:00") while ``uploaded_at``/``shorts`` and the
        ``madrid_day_range()`` bounds use space-separated UTC-naive text. A
        naive string comparison counts yesterday's ISO publications as "today"
        ('T' > ' ') and inflates the used budget.
        """
        account = str(account or "").strip()
        content_key = str(content_key or "").strip()
        if not account or not content_key:
            return True
        content_type = str(content_type or "long").lower()
        if content_type not in ("long", "short"):
            content_type = "long"
        from api.services.spam_mitigation import get_account_upload_cap
        # La cuenta es la fuente del tope: SUMA de los topes configurados de sus
        # canales (Configuración de Programación), nunca una constante.
        cap = get_account_upload_cap(self, content_type=content_type, account=account)
        if cap <= 0:
            return True
        from api.time_utils import madrid_date, MADRID
        now = datetime.now(_dt_timezone.utc)
        target_date = madrid_date(now)
        date_key = target_date.isoformat()
        expires_at = (now + timedelta(minutes=max(1, int(ttl_minutes)))).isoformat()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """DELETE FROM account_upload_reservations
                   WHERE account=? AND date_key=? AND state='reserved'
                     AND expires_at <= ?""",
                (account, date_key, now.isoformat()),
            )
            # ── Reservas huérfanas (oct 2026) ──────────────────────────
            # Un hilo daemon (válvula de shorts) o un worker que muere con un
            # reinicio deja la reserva 'reserved' hasta el TTL (180 min):
            # bloquea el mismo content_key y consume cupo, lo que se reporta
            # como un falso "daily upload cap" y deja la cola atascada. Si el
            # claimant es `uploader:<pid>:...` y ese PID ya no existe, se
            # libera. Margen de 5 min para no tocar reservas recién creadas.
            _stale_before = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            for _row in conn.execute(
                """SELECT id, claimant, content_key FROM account_upload_reservations
                   WHERE account=? AND date_key=? AND state='reserved'
                     AND datetime(reserved_at) <= datetime(?)""",
                (account, date_key, _stale_before),
            ).fetchall():
                _claimant = str(_row[1] or "")
                _parts = _claimant.split(":")
                if (len(_parts) < 2 or _parts[0] != "uploader"
                        or not _parts[1].isdigit()):
                    continue
                try:
                    os.kill(int(_parts[1]), 0)
                    _alive = True
                except ProcessLookupError:
                    _alive = False
                except PermissionError:
                    _alive = True
                except Exception:
                    continue
                if not _alive:
                    logger.warning(
                        "Liberando reserva huérfana de subida: account=%s key=%s "
                        "claimant=%s (proceso muerto)",
                        account, _row[2], _claimant,
                    )
                    conn.execute(
                        "DELETE FROM account_upload_reservations WHERE id=?",
                        (_row[0],),
                    )
            # Solo una reserva EN VUELO (state='reserved') del mismo contenido
            # debe bloquear: evita el doble dispatch simultáneo. Una reserva ya
            # 'consumed' NO bloquea un reintento (su subida ya se contabiliza en
            # `uploaded`); antes se contaba como activa y, sumada al recuento de
            # subidas reales, disparaba un falso "daily upload cap".
            duplicate = conn.execute(
                """SELECT 1 FROM account_upload_reservations
                   WHERE account=? AND date_key=? AND content_key=?
                     AND state='reserved'""",
                (account, date_key, content_key),
            ).fetchone()
            if duplicate:
                conn.commit()
                return False

            channel_ids = [
                int(row[0]) for row in conn.execute(
                    "SELECT id FROM channels WHERE TRIM(COALESCE(google_account, ''))=?",
                    (account,),
                ).fetchall()
            ]
            uploaded = self._count_account_uploads_today(
                conn, channel_ids, content_type, target_date,
            )
            active = conn.execute(
                """SELECT COUNT(*) FROM account_upload_reservations
                   WHERE account=? AND date_key=? AND content_type=?
                     AND state='reserved'""",
                (account, date_key, content_type),
            ).fetchone()[0]
            used = uploaded + active

            # ── Hard daily cap for this account + content type ──
            # Pools long/short independientes: no se comparte sobrante y no hay
            # bloque de prioridad long-form (causa del hambre de shorts).
            if used >= cap:
                conn.commit()
                return False
            conn.execute(
                """INSERT INTO account_upload_reservations
                   (account, date_key, content_key, claimant, expires_at, content_type)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (account, date_key, content_key, claimant, expires_at, content_type),
            )
            conn.commit()
        return True

    def _count_account_uploads_today(self, conn, channel_ids: list[int],
                                     content_type: str, target_date):
        """Count REAL uploads of ``content_type`` today (Madrid) for the account.

        Robust to mixed timestamp formats: parses each stored value and compares
        its Madrid calendar day instead of raw-string comparison against
        ``madrid_day_range()`` bounds.

        - long: counts rows in ``videos`` whose uploaded_at OR published_at falls
          on ``target_date`` (only published/uploaded states).
        - short: counts rows in ``shorts`` whose published_at falls on
          ``target_date`` (only uploaded/published/scheduled states).
        """
        if not channel_ids:
            return 0
        placeholders = ",".join("?" for _ in channel_ids)
        from api.time_utils import parse_utc, MADRID
        count = 0
        if content_type == "long":
            # Cap de SUBIDAS: solo cuentan las subidas reales (uploaded_at).
            # Contar también published_at agotaba el cupo con publicaciones de
            # privados de días previos y bloqueaba las subidas nuevas (ago 2026).
            rows = conn.execute(
                f"""SELECT uploaded_at FROM videos
                    WHERE channel_id IN ({placeholders})
                      AND status IN ('uploaded','uploaded_private','published','warming')""",
                channel_ids,
            ).fetchall()
            for (uploaded_at,) in rows:
                dt = parse_utc(uploaded_at)
                if dt is not None and dt.astimezone(MADRID).date() == target_date:
                    count += 1
        else:
            rows = conn.execute(
                f"""SELECT published_at FROM shorts
                    WHERE channel_id IN ({placeholders})
                      AND status IN ('uploaded','published','scheduled')""",
                channel_ids,
            ).fetchall()
            for (published_at,) in rows:
                dt = parse_utc(published_at)
                if dt is not None and dt.astimezone(MADRID).date() == target_date:
                    count += 1
        return count

    def finalize_account_upload_slot(self, account: str, content_key: str) -> bool:
        """Mark a reserved slot consumed after the upload request succeeds."""
        from api.time_utils import madrid_date
        date_key = madrid_date(datetime.now(_dt_timezone.utc)).isoformat()
        with self._connect() as conn:
            updated = conn.execute(
                """UPDATE account_upload_reservations SET state='consumed'
                   WHERE account=? AND date_key=? AND content_key=? AND state='reserved'""",
                (account, date_key, content_key),
            ).rowcount
            conn.commit()
        return updated == 1

    def release_account_upload_slot(self, account: str, content_key: str) -> bool:
        """Release a reservation when no upload request was sent."""
        from api.time_utils import madrid_date
        date_key = madrid_date(datetime.now(_dt_timezone.utc)).isoformat()
        with self._connect() as conn:
            deleted = conn.execute(
                """DELETE FROM account_upload_reservations
                   WHERE account=? AND date_key=? AND content_key=? AND state='reserved'""",
                (account, date_key, content_key),
            ).rowcount
            conn.commit()
        return deleted == 1

    def get_delivery_profile(self, state: str) -> dict | None:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM delivery_profiles WHERE state=?", (state,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            # Minimal adapters used by transition/replan tests may expose the
            # legacy schema without migration-only tables. Seed only the
            # delivery profile relation instead of rerunning every migration.
            with self._connect() as conn:
                schema = Path(__file__).parent / "schema_v51.sql"
                conn.executescript(schema.read_text(encoding="utf-8"))
                conn.commit()
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM delivery_profiles WHERE state=?", (state,)).fetchone()
        return dict(row) if row else None

    def set_channel_delivery_state_atomic(self, channel_id: int, state: str,
                                          horizon_days: int = 7) -> bool:
        if state not in ("strike", "recovery", "normal"):
            raise ValueError(f"Unknown delivery state: {state}")
        today = datetime.now(_dt_timezone.utc).astimezone(ZoneInfo("Europe/Madrid")).date()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT state FROM channel_delivery_state WHERE channel_id=?", (channel_id,)).fetchone()
            if old and old[0] == state:
                conn.commit()
                return False
            # Cambiar de estado NO borra la config del panel (override_json):
            # la Configuración de Programación es la fuente de verdad y debe
            # sobrevivir a una transición automática strike→recovery→normal.
            # El bloqueo por strike se aplica aparte (strike_active), no vía cap.
            conn.execute("""INSERT INTO channel_delivery_state(channel_id,state,override_json)
                VALUES(?,?, '{}') ON CONFLICT(channel_id) DO UPDATE SET state=excluded.state,
                updated_at=CURRENT_TIMESTAMP""", (channel_id, state))
            for offset in range(max(1, horizon_days)):
                day = (today + timedelta(days=offset)).isoformat()
                conn.execute("""INSERT OR IGNORE INTO scheduling_replan_requests
                    (channel_id,date_key,reason) VALUES (?,?,?)""",
                    (channel_id, day, "delivery_state_changed"))
            conn.commit()
        return True

    def set_channel_delivery_override_atomic(self, channel_id: int, override: dict,
                                             horizon_days: int = 7) -> bool:
        if not isinstance(override, dict):
            raise ValueError("override must be an object")
        allowed = {"public_videos_per_day", "longs_per_day", "native_shorts_per_day"}
        value = {k: override[k] for k in allowed if k in override}
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT override_json FROM channel_delivery_state WHERE channel_id=?", (channel_id,)).fetchone()
            old = json.loads(row[0] or "{}") if row else {}
            if old == value:
                conn.commit()
                return False
            # Un override del panel no debe degradar el canal a 'strike': si la
            # fila no existe se crea en 'normal' (neutro); si existe, se
            # preserva su estado actual (ON CONFLICT solo toca override_json).
            conn.execute("""INSERT INTO channel_delivery_state(channel_id,state,override_json)
                VALUES(?, 'normal', ?) ON CONFLICT(channel_id) DO UPDATE SET override_json=excluded.override_json,
                updated_at=CURRENT_TIMESTAMP""", (channel_id, json.dumps(value)))
            today = datetime.now(_dt_timezone.utc).astimezone(ZoneInfo("Europe/Madrid")).date()
            for offset in range(max(1, horizon_days)):
                conn.execute("INSERT OR IGNORE INTO scheduling_replan_requests(channel_id,date_key,reason) VALUES(?,?,?)",
                             (channel_id, (today + timedelta(days=offset)).isoformat(), "public_override_changed"))
            conn.commit()
        return True

    def cleanup_scheduling_duplicates(self) -> dict:
        """Cancel duplicate active targets and return an operator diagnostic."""
        with self._connect() as conn:
            rows = conn.execute("""SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY channel_id,target_public_at,franja_dup_index ORDER BY id) rn
                FROM planned_slots WHERE status IN ('pending','running') AND target_public_at IS NOT NULL
            ) WHERE rn > 1""").fetchall()
            ids = [row[0] for row in rows]
            if ids:
                conn.executemany("UPDATE planned_slots SET status='cancelled' WHERE id=?", ((i,) for i in ids))
            conn.execute("""DROP INDEX IF EXISTS uq_active_planned_public_target""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_active_planned_public_target
                ON planned_slots(channel_id, target_public_at, franja_dup_index)
                WHERE status IN ('pending','running') AND target_public_at IS NOT NULL""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_active_upload_job_per_video
                ON generation_jobs(video_id)
                WHERE action='upload_only' AND status IN ('queued','running') AND video_id IS NOT NULL""")
            conn.commit()
        return {"planned_slots_cancelled": len(ids), "duplicate_slot_ids": ids}

    def reconcile_active_public_slot_caps(self) -> dict:
        """Cancel excess pending slots by normalized public date.

        ``date_key`` is the generation/publication-plan date and is therefore
        not suitable for a publication cap. Running slots are always retained;
        pending excess rows are cancelled in deterministic target/id order.
        """
        from api.time_utils import parse_utc, MADRID
        with self._connect() as conn:
            rows = [dict(row) for row in conn.execute("""SELECT * FROM planned_slots
                WHERE status IN ('pending','running') AND target_public_at IS NOT NULL""").fetchall()]
        groups = {}
        for row in rows:
            parsed = parse_utc(row["target_public_at"])
            day = parsed.astimezone(MADRID).date().isoformat() if parsed else str(row["target_public_at"])[:10]
            groups.setdefault((int(row["channel_id"]), day), []).append(row)
        cancelled = []
        for (channel_id, _day), group in groups.items():
            try:
                from api.services.channel_policy import policy_value
                # Cap por FECHA: la rotación cambia el objetivo de cada día.
                # Usar el cap de hoy recortaría el bonus de los días futuros.
                cap = max(0, int(policy_value(
                    channel_id, "longform_publish_cap", db=self, default=0,
                    day=_day,
                ) or 0))
            except Exception:
                cap = 0
            ordered = sorted(group, key=lambda row: (
                0 if row["status"] == "running" else 1,
                str(row["target_public_at"]), str(row.get("scheduled_at") or ""), int(row["id"]),
            ))
            kept = 0
            for row in ordered:
                if row["status"] == "running" or kept < cap:
                    kept += 1
                else:
                    cancelled.append(int(row["id"]))
        if cancelled:
            with self._connect() as conn:
                conn.executemany("UPDATE planned_slots SET status='cancelled' WHERE id=? AND status='pending'",
                                 ((slot_id,) for slot_id in cancelled))
                conn.commit()
        return {"cancelled": len(cancelled), "cancelled_slot_ids": cancelled,
                "groups": len(groups)}
    
    def mark_video_uploaded(self, video_id, yt_video_id, yt_url, status: str = 'uploaded',
                            thumbnail_verified: int | None = None):
        """Mark a video as uploaded to YouTube. Supports scheduled mode statuses.

        Custom-thumbnail truth (oct 2026): do NOT assume the thumbnail was
        applied. ``thumbnails().set()`` can return 200 while YouTube keeps its
        auto-generated frame, so callers pass the *real* outcome via
        ``thumbnail_verified`` (1 = confirmed applied, 0 = failed/unknown).

        When ``thumbnail_verified`` is omitted the column is left untouched
        (historical callers). Any video left at 0 is repaired by
        ``thumbnail_verification_service`` on a later cycle.
        """
        with self._connect() as conn:
            if thumbnail_verified is None:
                conn.execute(
                    "UPDATE videos SET yt_video_id=?, yt_url=?, uploaded_at=CURRENT_TIMESTAMP, "
                    "status=? WHERE id=?",
                    (yt_video_id, yt_url, status, video_id),
                )
            else:
                conn.execute(
                    "UPDATE videos SET yt_video_id=?, yt_url=?, uploaded_at=CURRENT_TIMESTAMP, "
                    "status=?, thumbnail_verified=? WHERE id=?",
                    (yt_video_id, yt_url, status, int(thumbnail_verified), video_id),
                )
            conn.commit()
    
    def delete_video(self, video_id: int) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM video_scenes WHERE video_id = ?", (video_id,))
            conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
            conn.commit()
        return True

    # Tables that reference videos.id without a guaranteed FK cascade. The
    # connection does not enable PRAGMA foreign_keys, so dependants must be
    # removed explicitly to avoid orphan rows.
    _VIDEO_DEPENDANT_TABLES = (
        "video_scenes", "generation_jobs", "video_stats_history",
        "video_analytics_detailed", "video_playlists", "video_lifecycle_actions",
        "video_asset_history", "script_generation_attempts",
        "upload_health_checks", "video_ab_tests", "recovery_checkpoints",
        "editorial_reviews", "video_review_tasks", "media_selection_decisions",
        "planned_slots", "content_schedules", "comment_log",
    )

    def list_dead_video_ids(self, channel_id: Optional[int] = None,
                            older_than_days: int = 7,
                            statuses: tuple = ("error",)) -> list[int]:
        """Ids of never-uploaded videos in the given statuses older than X days."""
        statuses = tuple(statuses or ("error",))
        placeholders = ",".join("?" * len(statuses))
        q = (
            f"SELECT id FROM videos WHERE status IN ({placeholders}) "
            "AND (yt_video_id IS NULL OR yt_video_id = '') "
            "AND COALESCE(updated_at, created_at) < datetime('now', ?)"
        )
        params: list = list(statuses) + [f"-{int(older_than_days)} days"]
        if channel_id is not None:
            q += " AND channel_id = ?"
            params.append(channel_id)
        with self._connect() as conn:
            return [r["id"] for r in conn.execute(q, tuple(params)).fetchall()]

    def delete_dead_video_cascade(self, video_id: int) -> dict:
        """Delete a never-uploaded video row and every row referencing it.

        Media files are NOT touched here (the caller purges them first via
        ``pipeline.media_retention``). Uploaded rows are refused: YouTube is the
        source of truth and must never disappear from the panel.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT yt_video_id FROM videos WHERE id = ?", (video_id,)
            ).fetchone()
            if not row:
                return {"deleted": False, "reason": "not_found"}
            if (row["yt_video_id"] or "").strip():
                return {"deleted": False, "reason": "uploaded"}

            counts: dict = {}
            job_ids = [r[0] for r in conn.execute(
                "SELECT id FROM generation_jobs WHERE video_id = ?", (video_id,)
            ).fetchall()]
            for table in self._VIDEO_DEPENDANT_TABLES:
                try:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE video_id = ?", (video_id,)
                    )
                    counts[table] = cur.rowcount
                except Exception:
                    # Table may not exist in older schemas: ignore, the videos
                    # row deletion below is the authoritative action.
                    continue
            # Never delete a short that merely pointed at this source video.
            for table, col in (("shorts", "source_video_id"),
                               ("shorts_planned_slots", "source_video_id")):
                try:
                    conn.execute(
                        f"UPDATE {table} SET {col} = NULL WHERE {col} = ?",
                        (video_id,),
                    )
                except Exception:
                    continue
            for job_id in job_ids:
                try:
                    conn.execute(
                        "DELETE FROM media_file_locks WHERE job_id = ?", (job_id,)
                    )
                except Exception:
                    continue
            cur = conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
            counts["videos"] = cur.rowcount
            conn.commit()
        return {"deleted": bool(counts.get("videos")), "counts": counts}

    def cleanup_error_videos(self, channel_id: int, older_than_days: int = 7) -> int:
        """Delete videos with status='error' older than X days.
        
        ON DELETE CASCADE handles video_scenes, video_stats_history, etc.
        Returns count of deleted rows.
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """DELETE FROM videos
                   WHERE channel_id = ?
                     AND status = 'error'
                     AND created_at < datetime('now', '-' || ? || ' days')""",
                (channel_id, older_than_days),
            )
            conn.commit()
            return cursor.rowcount

    def count_error_videos(self, channel_id: int, older_than_days: int = 7) -> int:
        """Count videos with status='error' older than X days (for dry-run preview)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM videos
                   WHERE channel_id = ?
                     AND status = 'error'
                     AND created_at < datetime('now', '-' || ? || ' days')""",
                (channel_id, older_than_days),
            ).fetchone()
            return row["cnt"] if row else 0

    def cleanup_drafts(self, max_age_hours: int = 72, max_per_channel: int = 10) -> int:
        """Delete draft videos older than max_age_hours, and cap at max_per_channel.

        Drafts are planned video slots that never started generation.
        They accumulate when pipeline jobs fail silently or slots are
        created but never dispatched. This function prevents unbounded
        accumulation that wastes DB space and confuses the scheduler.

        Returns total count of deleted rows.
        """
        deleted = 0
        with self._connect() as conn:
            # Step 1: delete drafts older than max_age_hours
            cursor = conn.execute(
                """DELETE FROM videos
                   WHERE status = 'draft'
                     AND created_at < datetime('now', '-' || ? || ' hours')""",
                (max_age_hours,),
            )
            deleted += cursor.rowcount
            # Step 2: cap per channel — keep newest max_per_channel, delete rest
            cursor = conn.execute(
                """DELETE FROM videos WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY canal ORDER BY created_at DESC
                               ) as rn
                        FROM videos WHERE status = 'draft'
                    ) WHERE rn > ?
                )""",
                (max_per_channel,),
            )
            deleted += cursor.rowcount
            conn.commit()
        return deleted

    def count_drafts(self) -> dict:
        """Count draft videos per channel. Returns {canal: count} dict."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT canal, COUNT(*) as cnt FROM videos
                   WHERE status = 'draft' GROUP BY canal"""
            ).fetchall()
        return {r["canal"]: r["cnt"] for r in rows}

    # ── Video Scenes ─────────────────────────────────────────
    
    def insert_scenes_batch(self, video_id: int, scenes: list[dict]):
        base_columns = (
            "video_id", "scene_order", "description", "script_text", "audio_path",
            "image_path", "image_url", "subtitle_text", "duration_ms",
        )
        extra_columns = (
            "block_idx", "final_scene_idx", "parent_scene_idx",
            "media_request_id", "narration_fragment", "selector_version",
            "selection_status",
        )
        use_extra = False
        with self._connect() as conn:
            try:
                existing = {
                    row[1] for row in conn.execute("PRAGMA table_info('video_scenes')")
                }
                use_extra = all(col in existing for col in extra_columns)
            except sqlite3.OperationalError:
                use_extra = False

            columns = base_columns + (extra_columns if use_extra else ())
            sql = (
                f"INSERT INTO video_scenes ({','.join(columns)}) "
                f"VALUES ({','.join('?' for _ in columns)})"
            )
            for i, scene in enumerate(scenes):
                values = [
                    video_id, i, scene.get("description"), scene.get("script_text"),
                    scene.get("audio_path"), scene.get("image_path"),
                    scene.get("image_url"), scene.get("subtitle_text"),
                    scene.get("duration_ms"),
                ]
                if use_extra:
                    values.extend(scene.get(col) for col in extra_columns)
                conn.execute(sql, values)
            conn.commit()
    
    def get_scenes(self, video_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM video_scenes WHERE video_id = ? ORDER BY scene_order",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    
    def update_scene(self, scene_id: int, **kwargs) -> bool:
        allowed = ["script_text", "description", "image_path", "image_url",
                    "audio_path", "subtitle_text", "duration_ms", "scene_order"]
        fields, values = [], []
        for k, v in kwargs.items():
            if k in allowed and v is not None:
                fields.append(f"{k} = ?")
                values.append(v)
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(scene_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE video_scenes SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True
    
    # ── Generation Jobs ──────────────────────────────────────
    
    def create_job(self, channel_id: int, action: str, video_id: int = None) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO generation_jobs (channel_id, video_id, action) VALUES (?, ?, ?)",
                (channel_id, video_id, action),
            )
            conn.commit()
            return cursor.lastrowid
    
    def update_job(self, job_id: int, **kwargs) -> bool:
        allowed = ["status", "progress", "phase", "error_msg", "video_id",
                   "pipeline_phase", "last_heartbeat_at", "retry_count", "worker_pid",
                   "started_at", "result_short_id", "render_finished_at",
                   "upload_started_at", "upload_finished_at"]
        fields, values = [], []
        for k, v in kwargs.items():
            if k in allowed and v is not None:
                fields.append(f"{k} = ?")
                values.append(v)
        if kwargs.get("status") == "running":
            if "started_at" not in kwargs:
                fields.append("started_at = COALESCE(started_at, CURRENT_TIMESTAMP)")
            # Reset finished_at when job is (re)started — prevents inconsistent
            # state where finished_at is set but status is still 'running'
            fields.append("finished_at = NULL")
        if kwargs.get("status") in ("completed", "failed"):
            fields.append("finished_at = CURRENT_TIMESTAMP")
        # Clear stale error_msg when job succeeds (fixes ghost orphan errors)
        if kwargs.get("status") == "completed":
            if "error_msg" not in kwargs:
                fields.append("error_msg = NULL")
        values.append(job_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE generation_jobs SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True
    
    def get_job(self, job_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM generation_jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None
    
    def get_active_jobs(self) -> list[dict]:
        """Return ALL jobs with status 'queued' or 'running'.

        No stale-zombie filter here: a running job is a running job, even if it
        has been alive >60 min without a heartbeat (long reassembles/slow renders
        legitimately exceed that). Hiding them made the bottom progress bar
        disappear mid-generation. Zombie cleanup is the orphan detector's job
        (ORPHAN_TIMEOUT_MINUTES, marks dead jobs 'failed' in the DB), and the
        frontend auto-dismisses bars that show no activity (stuck detection).
        """
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT * FROM generation_jobs 
                WHERE status IN ('queued', 'running')
                ORDER BY created_at DESC
            """).fetchall()
        return [dict(r) for r in rows]
    
    def update_heartbeat(self, job_id: int) -> None:
        """Update the last_heartbeat_at timestamp for a running job.
        
        Called every ~30s by the video render thread to signal the
        orphan detector that the render is still alive.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE generation_jobs SET last_heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
                (job_id,),
            )
            conn.commit()
    
    def get_next_queued_job(self) -> Optional[dict]:
        """Return the oldest queued job (FIFO), or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None
    
    def increment_retry(self, job_id: int) -> int:
        """Increment retry_count and return the new value."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE generation_jobs SET retry_count = retry_count + 1 WHERE id = ?",
                (job_id,),
            )
            conn.commit()
            row = conn.execute(
                "SELECT retry_count FROM generation_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return row["retry_count"] if row else 0
    
    def update_job_requeue(self, job_id: int, error_msg: str = None) -> None:
        """Reset a failed job to 'queued' for retry, preserving the error message."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE generation_jobs SET status='queued', finished_at=NULL, "
                "started_at=NULL, error_msg=? WHERE id=?",
                (error_msg, job_id),
            )
            conn.commit()
    
    def get_channel_jobs(self, channel_id: int, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM generation_jobs WHERE channel_id = ? ORDER BY created_at DESC LIMIT ?",
                (channel_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    
    # ── Stats ────────────────────────────────────────────────
    
    def get_dashboard_stats(self) -> dict:
        with self._connect() as conn:
            channels = conn.execute("SELECT COUNT(*) as c FROM channels WHERE active=1").fetchone()["c"]
            total_videos = conn.execute("SELECT COUNT(*) as c FROM videos").fetchone()["c"]
            uploaded = conn.execute("SELECT COUNT(*) as c FROM videos WHERE yt_video_id IS NOT NULL").fetchone()["c"]
            generating = conn.execute("SELECT COUNT(*) as c FROM videos WHERE status='generating'").fetchone()["c"]
            ready = conn.execute("SELECT COUNT(*) as c FROM videos WHERE status='ready'").fetchone()["c"]
            content = conn.execute("SELECT COUNT(*) as c FROM raw_content WHERE used=0").fetchone()["c"]
            scripts = conn.execute("SELECT COUNT(*) as c FROM scripts WHERE used=0").fetchone()["c"]
        
        return {
            "channels": channels,
            "total_videos": total_videos,
            "uploaded_videos": uploaded,
            "generating_videos": generating,
            "ready_videos": ready,
            "unused_content": content,
            "unused_scripts": scripts,
        }
    
    def get_pipeline_logs(self, channel_id: int = None, limit: int = 30) -> list[dict]:
        with self._connect() as conn:
            if channel_id:
                canal = self.get_channel(channel_id)
                canal_name = canal["slug"] if canal else None
                if canal_name:
                    rows = conn.execute(
                        "SELECT * FROM pipeline_log WHERE canal = ? ORDER BY created_at DESC LIMIT ?",
                        (canal_name, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM pipeline_log ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pipeline_log ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]
    
    def log_pipeline_event(self, canal: str, phase: str, status: str, message: str = None, 
                           content_id: int = None, duration_ms: int = None):
        """Insert a row into pipeline_log (used by orphan detector and other utilities)."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO pipeline_log (canal, phase, status, message, content_id, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (canal, phase, status, message, content_id, duration_ms),
            )
            conn.commit()

    # ── Script Generation Attempts (v22 model pool failover logging) ──

    def log_generation_attempt(
        self,
        canal: str,
        model_name: str,
        attempt_number: int,
        pool_position: int,
        success: bool,
        error_type: str = None,
        error_message: str = None,
        phase: str = "blocks",
        video_id: int = None,
        content_id: int = None,
        tokens_input: int = None,
        tokens_output: int = None,
        cost_estimate: float = None,
        duration_ms: int = None,
    ):
        """Log a single script generation attempt for failover pattern analysis."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO script_generation_attempts
                   (video_id, content_id, canal, model_name, attempt_number,
                    pool_position, success, error_type, error_message, phase,
                    tokens_input, tokens_output, cost_estimate, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    video_id, content_id, canal, model_name,
                    attempt_number, pool_position,
                    1 if success else 0,
                    error_type,
                    (error_message or "")[:500],
                    phase,
                    tokens_input, tokens_output, cost_estimate, duration_ms,
                ),
            )
            conn.commit()

    def get_generation_failure_patterns(self, canal: str = None, days: int = 7) -> dict:
        """Aggregate script generation failures for pattern analysis.

        Returns:
            dict with total_attempts, total_failures, by_model, by_error_type,
            emergency_activations, and recent_attempts.
        """
        canal_filter = "AND canal = ?" if canal else ""
        params = (canal,) if canal else ()

        with self._connect() as conn:
            # Totals
            total = conn.execute(
                f"SELECT COUNT(*) FROM script_generation_attempts WHERE 1=1 {canal_filter}",
                params,
            ).fetchone()[0]
            failed = conn.execute(
                f"SELECT COUNT(*) FROM script_generation_attempts WHERE success = 0 {canal_filter}",
                params,
            ).fetchone()[0]

            # By model
            by_model_rows = conn.execute(
                f"""SELECT model_name,
                           COUNT(*) as total,
                           SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) as failures
                    FROM script_generation_attempts
                    WHERE 1=1 {canal_filter}
                    GROUP BY model_name
                    ORDER BY failures DESC""",
                params,
            ).fetchall()
            by_model = [
                {
                    "model": r[0],
                    "total_attempts": r[1],
                    "failures": r[2],
                    "rate": round(r[2] / max(1, r[1]), 2),
                }
                for r in by_model_rows
            ]

            # By error type
            by_error_rows = conn.execute(
                f"""SELECT error_type, COUNT(*) as cnt
                    FROM script_generation_attempts
                    WHERE success = 0 AND error_type IS NOT NULL {canal_filter}
                    GROUP BY error_type
                    ORDER BY cnt DESC""",
                params,
            ).fetchall()
            by_error_type = [
                {"type": r[0], "count": r[1]} for r in by_error_rows
            ]

            # By phase
            by_phase_rows = conn.execute(
                f"""SELECT phase, COUNT(*) as total,
                           SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) as failures
                    FROM script_generation_attempts
                    WHERE 1=1 {canal_filter}
                    GROUP BY phase
                    ORDER BY failures DESC""",
                params,
            ).fetchall()
            by_phase = [
                {
                    "phase": r[0],
                    "total_attempts": r[1],
                    "failures": r[2],
                    "rate": round(r[2] / max(1, r[1]), 2),
                }
                for r in by_phase_rows
            ]

            # Emergency activations (scripts with emergency_mode=1)
            emergency_count = conn.execute(
                "SELECT COUNT(*) FROM scripts WHERE emergency_mode = 1"
            ).fetchone()[0]

            # Recent attempts (last 50)
            recent_rows = conn.execute(
                f"""SELECT model_name, attempt_number, success, error_type,
                           error_message, phase, duration_ms, created_at
                    FROM script_generation_attempts
                    WHERE 1=1 {canal_filter}
                    ORDER BY created_at DESC LIMIT 50""",
                params,
            ).fetchall()
            recent_attempts = [
                {
                    "model": r[0],
                    "attempt": r[1],
                    "success": bool(r[2]),
                    "error_type": r[3],
                    "error_message": r[4],
                    "phase": r[5],
                    "duration_ms": r[6],
                    "created_at": r[7],
                }
                for r in recent_rows
            ]

        return {
            "total_attempts": total,
            "total_failures": failed,
            "failure_rate": round(failed / max(1, total), 3),
            "by_model": by_model,
            "by_error_type": by_error_type,
            "by_phase": by_phase,
            "emergency_activations": emergency_count,
            "recent_attempts": recent_attempts,
        }
    
    # ── Orphan Detection ─────────────────────────────────────
    
    # Heartbeat-based orphan detection: a job is declared dead only if its last
    # heartbeat was >N min ago (configurable via env).  Defaults have been raised
    # to 120 min (2h) for all phases to prevent false-positive orphan detection
    # during long renders (50+ scene segments can take 40-90 min with MoviePy).
    HEARTBEAT_ORPHAN_TIMEOUT_MINUTES = int(
        __import__("os").getenv("HEARTBEAT_ORPHAN_TIMEOUT_MIN", "60")
    )
    NONVIDEO_HEARTBEAT_ORPHAN_MIN = int(
        __import__("os").getenv("NONVIDEO_HEARTBEAT_ORPHAN_MIN", "30")
    )
    
    # Legacy fallback: jobs without heartbeat support use started_at-based timeout
    VIDEO_PHASE_TIMEOUT_MINUTES = 120  # 2h — max ceiling for renders that never emitted heartbeat
    DEFAULT_ORPHAN_TIMEOUT_MINUTES = 60  # 1h — general fallback timeout

    def cleanup_orphaned_jobs(self, timeout_minutes: int = None) -> dict:
        """Detect and clean up orphaned generation jobs and videos.
        
        Four types of orphans:
        1a. Video-phase jobs stuck in 'running' with stale heartbeat (or no
            heartbeat + started > VIDEO_PHASE_TIMEOUT_MINUTES).
        1b. Non-video-phase jobs stuck in 'running' (30 min heartbeat timeout
            or 120 min started_at fallback).
        2.  Videos in 'generating' with no active job for > timeout_minutes.
        3.  Videos in 'error' with job still 'running' (zombie-thread race).
        
        Per-row error handling:
        Each orphan row is processed in its own savepoint.  If a single row
        fails (e.g., pipeline_log INSERT locked, foreign key violation on a
        cascade-deleted channel), the error is logged at DEBUG with full
        traceback and the next row continues — no single orphan can abort
        the entire cleanup phase.
        
        Pipeline log INSERTs are retried up to 3 times with exponential
        backoff (0.3s → 0.6s → 1.2s) for transient SQLITE_BUSY / locked
        database errors.
        
        Expected error cases:
          - sqlite3.OperationalError (database locked): INSERT into pipeline_log
            fails under high write concurrency; retried with backoff.
          - sqlite3.IntegrityError: channel or video row was cascade-deleted
            between the SELECT and the UPDATE; caught, logged, and skipped.
          - OSError (ProcessLookupError): worker PID already dead when
            attempting SIGTERM/kill; caught silently (expected).
          - sqlite3.ProgrammingError: connection closed mid-transaction by a
            concurrent close event; per-row savepoints contain the damage.
        
        Returns a dict with counts of cleaned items and accumulated errors.
        """
        import logging
        import time as _time
        logger = logging.getLogger("autotube.orphans")
        
        if timeout_minutes is None:
            default_timeout = self.DEFAULT_ORPHAN_TIMEOUT_MINUTES
        else:
            default_timeout = timeout_minutes
        
        result = {"jobs_failed": 0, "videos_reset": 0, "details": [], "errors": []}
        
        # ── Pre-validate DB connection health ─────────────────
        # Verify the database file exists and is writable before
        # starting the long-running orphan scan.  Catches readonly
        # filesystem or missing DB early.
        try:
            if not os.path.exists(DATABASE_PATH):
                raise FileNotFoundError(
                    f"Database file not found: {DATABASE_PATH}"
                )
            if not os.access(DATABASE_PATH, os.W_OK):
                raise PermissionError(
                    f"Database file not writable: {DATABASE_PATH}"
                )
        except (FileNotFoundError, PermissionError) as exc:
            logger.error("Orphan cleanup aborted: %s", exc)
            result["errors"].append({
                "phase": "pre_validation",
                "error": str(exc),
            })
            return result
        
        # ── Helper: retry pipeline_log INSERT with backoff ────
        def _retry_pipeline_log_insert(conn, canal: str, message: str):
            """Insert into pipeline_log with exponential backoff.
            
            Expected transient errors:
              - sqlite3.OperationalError: database is locked (another writer).
              - sqlite3.OperationalError: disk I/O error.
            
            On permanent failure (max retries exhausted), raises
            the last exception for the per-row catch block to handle.
            """
            last_exc = None
            for attempt in range(3):
                try:
                    conn.execute(
                        """INSERT INTO pipeline_log (canal, phase, status, message)
                           VALUES (?, 'orphan_detector', 'error', ?)""",
                        (canal, message),
                    )
                    return  # success
                except sqlite3.OperationalError as exc:
                    last_exc = exc
                    if attempt < 2:
                        delay = 0.3 * (2 ** attempt)  # 0.3s → 0.6s → 1.2s
                        logger.debug(
                            "pipeline_log INSERT retry %d/3 for %s: %s",
                            attempt + 1, canal, exc,
                            exc_info=True,
                        )
                        _time.sleep(delay)
            raise last_exc
        
        # ── Helper: process one orphan row in its own savepoint ──
        def _process_orphan_row(conn, r: dict, orphan_type: str, message: str):
            """Execute UPDATEs + pipeline_log INSERT for one orphan row.
            
            Each row runs in a SAVEPOINT so a failure affects only
            that row.  On error the savepoint is rolled back and
            the error is accumulated in result["errors"].
            """
            sp_name = f"sp_orphan_{orphan_type}_{r.get('job_id', r.get('video_id', '?'))}"
            try:
                conn.execute(f"SAVEPOINT {sp_name}")
                
                # Mark job as failed
                if orphan_type in ("orphan_job", "inconsistent_job", "zombie_thread_job"):
                    error_msg = (
                        f"Orphaned: process lost after {r['elapsed_sec']}s"
                        if orphan_type == "orphan_job"
                        else f"Video failed: associated video #{r['video_id']} is in 'error' state "
                             f"(phase={r.get('video_progress_phase', '?')}, elapsed={r['elapsed_sec']}s)"
                        if orphan_type == "zombie_thread_job"
                        else "Inconsistent state: running with finished_at"
                    )
                    conn.execute(
                        "UPDATE generation_jobs SET status='failed', "
                        "error_msg=COALESCE(?, error_msg), finished_at=CURRENT_TIMESTAMP WHERE id=?",
                        (error_msg, r.get("job_id")),
                    )
                
                # Mark associated video as error if still 'generating'
                vid = r.get("video_id")
                vid_status = r.get("video_status")
                if vid and vid_status in ("generating", None) and orphan_type != "zombie_thread_job":
                    yt_check = conn.execute(
                        "SELECT yt_video_id FROM videos WHERE id=?", (vid,)
                    ).fetchone()
                    if not (yt_check and yt_check[0]):  # skip if already uploaded
                        conn.execute(
                            "UPDATE videos SET status='error', progress_phase='orphaned' WHERE id=?",
                            (vid,),
                        )
                        result["videos_reset"] += 1
                
                # Zombie jobs don't reset the video (it's already 'error')
                if orphan_type == "zombie_thread_job":
                    pass  # video stays as-is
                
                # Insert pipeline_log with retry
                _retry_pipeline_log_insert(conn, r.get("channel_slug", "unknown"), message)
                
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                return True
            except Exception as exc:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                except Exception:
                    pass  # savepoint may not exist if error was before creation
                logger.debug(
                    "Orphan row %s failed: %s",
                    orphan_type, exc,
                    exc_info=True,
                )
                result["errors"].append({
                    "type": orphan_type,
                    "entity_id": r.get("job_id") or r.get("video_id"),
                    "channel": r.get("channel_slug", "?"),
                    "error": str(exc),
                })
                return False
        
        with self._connect() as conn:
            # ── Type 1: Jobs stuck in 'running' beyond timeout ──
            # Separate queries for video phase vs other phases.
            # Video phase uses heartbeat when available (>20 min w/o heartbeat = dead).
            # Fallback to started_at for jobs that never emitted a heartbeat.
            
            # Type 1a: Video-phase jobs — heartbeat-aware orphan detection
            # A video job is orphaned if:
            #   (a) It has heartbeats but the last one was >20 min ago, OR
            #   (b) It has NEVER emitted a heartbeat AND started >480 min ago (legacy fallback)
            orphan_video_jobs = conn.execute("""
                SELECT j.id as job_id, j.video_id, j.channel_id, j.phase, j.started_at,
                       j.last_heartbeat_at, j.worker_pid,
                       cast((julianday('now') - julianday(j.started_at)) * 86400 as integer) as elapsed_sec,
                       c.slug as channel_slug, v.status as video_status
                  FROM generation_jobs j
                  JOIN channels c ON j.channel_id = c.id
                  LEFT JOIN videos v ON j.video_id = v.id
                  WHERE j.status = 'running'
                    AND j.finished_at IS NULL
                    AND j.started_at IS NOT NULL
                    AND j.phase = 'video'
                     AND (
                         -- Heartbeat mode: last heartbeat > configured timeout → truly dead
                         (j.last_heartbeat_at IS NOT NULL
                          AND (julianday('now') - julianday(j.last_heartbeat_at)) * 1440 > ?)
                         OR
                         -- Legacy fallback: no heartbeat ever + started >VIDEO_PHASE_TIMEOUT min ago
                         (j.last_heartbeat_at IS NULL
                          AND (julianday('now') - julianday(j.started_at)) * 1440 > ?)
                     )
            """, (self.HEARTBEAT_ORPHAN_TIMEOUT_MINUTES, self.VIDEO_PHASE_TIMEOUT_MINUTES,)).fetchall()
            
            # Type 1b: Non-video-phase jobs — heartbeat-aware when available,
            # fallback to generous started_at timeout when no heartbeats exist.
            orphan_jobs = conn.execute("""
                SELECT j.id as job_id, j.video_id, j.channel_id, j.phase, j.started_at,
                       j.last_heartbeat_at, j.worker_pid,
                       cast((julianday('now') - julianday(j.started_at)) * 86400 as integer) as elapsed_sec,
                       c.slug as channel_slug, v.status as video_status
                  FROM generation_jobs j
                  JOIN channels c ON j.channel_id = c.id
                  LEFT JOIN videos v ON j.video_id = v.id
                  WHERE j.status = 'running'
                    AND j.finished_at IS NULL
                    AND j.started_at IS NOT NULL
                     AND j.phase != 'video'
                     AND j.phase != 'hold'
                     AND (
                         -- Heartbeat mode: last heartbeat > N min ago → truly dead
                         (j.last_heartbeat_at IS NOT NULL
                          AND (julianday('now') - julianday(j.last_heartbeat_at)) * 1440 > ?)
                         OR
                          -- Legacy fallback: no heartbeat ever + started >120 min (2h) ago
                          -- 2h is enough for upload + metadata after a long render
                          (j.last_heartbeat_at IS NULL
                           AND (julianday('now') - julianday(j.started_at)) * 1440 > 120)
                     )
            """, (self.NONVIDEO_HEARTBEAT_ORPHAN_MIN,)).fetchall()
            
            # Combine video-phase and non-video orphans for processing
            all_orphan_jobs = list(orphan_video_jobs) + list(orphan_jobs)
            
            for row in all_orphan_jobs:
                r = dict(row)
                logger.warning(
                    "Orphan job #%d (channel=%s, video=%s, phase=%s, elapsed=%ds, pid=%s): marking as failed",
                    r["job_id"], r["channel_slug"], r["video_id"], r["phase"], r["elapsed_sec"],
                    r.get("worker_pid", "?"),
                )
                
                # ── Kill the orphaned worker process if we have its PID ──
                worker_pid = r.get("worker_pid")
                if worker_pid:
                    try:
                        import os as _os
                        import signal as _signal
                        logger.warning(
                            "Orphan job #%d: sending SIGTERM to worker PID %d",
                            r["job_id"], worker_pid,
                        )
                        _os.kill(worker_pid, _signal.SIGTERM)
                        _time.sleep(2)
                        try:
                            _os.kill(worker_pid, 0)  # check if still alive
                            logger.warning(
                                "Orphan job #%d: worker PID %d still alive after SIGTERM — sending SIGKILL",
                                r["job_id"], worker_pid,
                            )
                            _os.kill(worker_pid, _signal.SIGKILL)
                        except OSError:
                            pass  # process already dead — expected
                    except OSError as exc:
                        logger.debug(
                            "Orphan job #%d: could not kill PID %d: %s",
                            r["job_id"], worker_pid, exc,
                            exc_info=True,
                        )
                
                # ── Process row in its own savepoint ──────────
                if _process_orphan_row(
                    conn, r, "orphan_job",
                    f"Job #{r['job_id']} orphaned after {r['elapsed_sec']}s (phase={r['phase']})",
                ):
                    result["jobs_failed"] += 1
                    result["details"].append({
                        "type": "orphan_job",
                        "job_id": r["job_id"],
                        "video_id": r["video_id"],
                        "channel": r["channel_slug"],
                        "elapsed_sec": r["elapsed_sec"],
                        "phase": r["phase"],
                    })
            
            # ── Type 1b: Jobs with inconsistent state (running + finished_at set) ──
            # These happen when update_job() set finished_at on a 'failed' transition
            # but status was later reverted to 'running' without clearing finished_at.
            inconsistent_jobs = conn.execute("""
                SELECT j.id as job_id, j.video_id, j.channel_id, j.phase, j.started_at, j.finished_at,
                       j.error_msg,
                       cast((julianday('now') - julianday(j.started_at)) * 86400 as integer) as elapsed_sec,
                       c.slug as channel_slug, v.status as video_status
                FROM generation_jobs j
                JOIN channels c ON j.channel_id = c.id
                LEFT JOIN videos v ON j.video_id = v.id
                WHERE j.status = 'running'
                  AND j.finished_at IS NOT NULL
                  AND j.phase != 'hold'
                   AND (julianday('now') - julianday(j.finished_at)) * 1440 > ?
            """, (default_timeout,)).fetchall()
            
            for row in inconsistent_jobs:
                r = dict(row)
                logger.warning(
                    "Inconsistent job #%d (channel=%s, video=%s, phase=%s, elapsed_since_finish=%ds): "
                    "status=running but finished_at is set — marking as failed",
                    r["job_id"], r["channel_slug"], r["video_id"], r["phase"], r["elapsed_sec"]
                )
                
                # Per-row savepoint with non-blocking error handling
                if _process_orphan_row(
                    conn, r, "inconsistent_job",
                    f"Inconsistent job #{r['job_id']}: running with finished_at set "
                    f"({r['elapsed_sec']}s since finish, "
                    f"error={r['error_msg'][:80] if r['error_msg'] else 'unknown'})",
                ):
                    result["jobs_failed"] += 1
                    result["details"].append({
                        "type": "inconsistent_job",
                        "job_id": r["job_id"],
                        "video_id": r["video_id"],
                        "channel": r["channel_slug"],
                        "elapsed_sec": r["elapsed_sec"],
                        "phase": r["phase"],
                        "error_msg": r["error_msg"][:200] if r["error_msg"] else None,
                    })
            
            # ── Type 2: Videos in 'generating' with no active job ──
            orphan_videos = conn.execute("""
                SELECT v.id as video_id, v.channel_id, v.created_at,
                       cast((julianday('now') - julianday(v.created_at)) * 86400 as integer) as elapsed_sec,
                       c.slug as channel_slug
                FROM videos v
                JOIN channels c ON v.channel_id = c.id
                WHERE v.status = 'generating'
                  AND NOT EXISTS (
                    SELECT 1 FROM generation_jobs j
                    WHERE j.video_id = v.id AND j.status IN ('queued', 'running')
                  )
                   AND (julianday('now') - julianday(v.created_at)) * 1440 > ?
            """, (default_timeout,)).fetchall()
            
            for row in orphan_videos:
                r = dict(row)
                logger.warning(
                    "Orphan video #%d (channel=%s, elapsed=%ds): no active job — marking as error",
                    r["video_id"], r["channel_slug"], r["elapsed_sec"]
                )
                
                # Per-row savepoint (video-only orphan, no job row)
                sp_name = f"sp_orphan_video_{r['video_id']}"
                try:
                    conn.execute(f"SAVEPOINT {sp_name}")
                    
                    # Guard: never overwrite status if video was already uploaded
                    yt_check = conn.execute(
                        "SELECT yt_video_id FROM videos WHERE id=?", (r["video_id"],)
                    ).fetchone()
                    if yt_check and yt_check[0]:
                        logger.warning(
                            "Skipping orphan error for video #%d: already uploaded (yt=%s)",
                            r["video_id"], yt_check[0])
                    else:
                        conn.execute(
                            "UPDATE videos SET status='error', progress_phase='orphaned' WHERE id=?",
                            (r["video_id"],),
                        )
                    
                    _retry_pipeline_log_insert(
                        conn, r["channel_slug"],
                        f"Video #{r['video_id']} orphaned after {r['elapsed_sec']}s (no active job)",
                    )
                    
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    result["videos_reset"] += 1
                    result["details"].append({
                        "type": "orphan_video",
                        "video_id": r["video_id"],
                        "channel": r["channel_slug"],
                        "elapsed_sec": r["elapsed_sec"],
                    })
                except Exception as exc:
                    try:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    except Exception:
                        pass
                    logger.debug(
                        "Orphan video #%d failed: %s",
                        r["video_id"], exc,
                        exc_info=True,
                    )
                    result["errors"].append({
                        "type": "orphan_video",
                        "video_id": r["video_id"],
                        "channel": r.get("channel_slug", "?"),
                        "error": str(exc),
                    })
            
            # ── Type 3: Videos in 'error' with job still 'running' ──
            # This catches the race condition where a zombie pipeline thread
            # overwrites the job's "failed" status back to "running" after the
            # error handler already marked the video as "error".
            #
            # GRACE PERIOD (v2.1): skip jobs started within the last 5 minutes.
            # During API restart, startup recovery code may temporarily set a
            # video to 'error' based on historical job data before the worker
            # reconnection loop runs.  If the current job is brand-new (<5 min),
            # it's almost certainly a legitimate upload_only/generate_only job
            # that was re-dispatched after a stuck detection, not a zombie
            # thread — killing it would destroy in-flight work.
            ZOMBIE_GRACE_MINUTES = 5
            zombie_led_jobs = conn.execute("""
                SELECT j.id as job_id, j.video_id, j.channel_id, j.phase,
                       j.started_at, j.progress,
                       cast((julianday('now') - julianday(j.started_at)) * 86400 as integer) as elapsed_sec,
                       c.slug as channel_slug, v.status as video_status,
                       v.progress_phase as video_progress_phase
                FROM generation_jobs j
                JOIN channels c ON j.channel_id = c.id
                JOIN videos v ON j.video_id = v.id
                WHERE j.status = 'running'
                  AND v.status = 'error'
                  AND j.action != 'reassemble'
                  AND (julianday('now') - julianday(j.started_at)) * 1440 > ?
            """, (ZOMBIE_GRACE_MINUTES,)).fetchall()
            
            for row in zombie_led_jobs:
                r = dict(row)
                logger.warning(
                    "Zombie-thread job #%d (channel=%s, video=#%d, phase=%s, "
                    "elapsed=%ds): video is 'error' but job is still 'running' — marking job as failed",
                    r["job_id"], r["channel_slug"], r["video_id"],
                    r["phase"], r["elapsed_sec"]
                )
                
                if _process_orphan_row(
                    conn, r, "zombie_thread_job",
                    f"Zombie-thread job #{r['job_id']} resolved: video #{r['video_id']} "
                    f"was already 'error' ({r['video_progress_phase']}) after {r['elapsed_sec']}s",
                ):
                    result["jobs_failed"] += 1
                    result["details"].append({
                        "type": "zombie_thread_job",
                        "job_id": r["job_id"],
                        "video_id": r["video_id"],
                        "channel": r["channel_slug"],
                        "elapsed_sec": r["elapsed_sec"],
                        "video_progress_phase": r["video_progress_phase"],
                    })
            
            # ── Type 4: Short jobs stuck in 'retrying' without a live worker ──
            # El reintento de shorts deja filas 'retrying' que nunca se cierran
            # ante crash/kill/deploy y se acumulan (3500+ observados). Reclámalas
            # pasadas >6h si su worker PID ya no existe.
            try:
                reaped = reap_stale_short_retrying(conn, timeout_minutes=360)
                for r in reaped:
                    logger.warning(
                        "Orphan short-retry job #%d (channel=%s, action=%s, "
                        "elapsed=%dmin): marking as failed (no live worker)",
                        r["job_id"], r.get("channel_id"), r.get("action"),
                        r["elapsed_min"],
                    )
                    result["details"].append({
                        "type": "short_retry_orphan",
                        "job_id": r["job_id"],
                        "elapsed_min": r["elapsed_min"],
                    })
                result["jobs_failed"] += len(reaped)
            except Exception as exc:  # noqa: BLE001 — el janitor nunca aborta
                result["errors"].append({
                    "phase": "short_retry_orphans", "error": str(exc),
                })
            
            conn.commit()
        
        if result["jobs_failed"] > 0 or result["videos_reset"] > 0:
            logger.info(
                "Orphan cleanup complete: %d jobs failed, %d videos reset, %d errors",
                result["jobs_failed"], result["videos_reset"], len(result["errors"])
            )
        
        if result["errors"]:
            logger.warning(
                "Orphan cleanup: %d per-row error(s) occurred (details in result['errors'])",
                len(result["errors"]),
            )
        
        return result

    # ── Video Stats History ────────────────────────────────────

    def update_video_thumbnail_style(self, video_id: int, style: str,
                                     layout: str = "", *,
                                     color_key: str = "",
                                     face_role: str = "",
                                     subject: str = "",
                                     overlay: str = "",
                                     badge: str = "",
                                     emphasis: str = "",
                                     variant_strategy: str = "",
                                     overlay_source: str = "") -> bool:
        """Registra el estilo, layout y diversidad de la miniatura de un video.

        D2 (ago 2026): cierra el loop CTR→estilo. Con CTR ya instrumentado
        (B1), permite agregar CTR promedio por estilo de miniatura y saber
        qué packaging funciona. ``style`` = visual_style (p.ej. "distress_signal"),
        ``layout`` = plantilla de composición (p.ej. "split_face").

        v3 (tema-primero, sep 2026): ``color_key`` (bucket de tono dominante),
        ``face_role`` (protagonist|secondary|none) y ``subject`` permiten la
        guardia anti-repetición entre miniaturas consecutivas del canal.
        """
        if not video_id or not style:
            return False
        try:
            with self._connect() as conn:
                tables = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
                sets = ["thumbnail_style = ?", "thumbnail_layout = ?"]
                params: list = [style, layout or ""]
                for column, value in (
                    ("thumbnail_color_key", color_key),
                    ("thumbnail_face_role", face_role),
                    ("thumbnail_subject", subject),
                    # W3: painted overlay + attribution (v62).
                    ("thumbnail_text", overlay),
                    ("thumbnail_badge_text", badge),
                    ("thumbnail_emphasis", emphasis),
                    ("thumbnail_variant_strategy", variant_strategy),
                    ("thumbnail_overlay_source", overlay_source),
                ):
                    # Defensive: older DBs before migrations v55/v62 keep the
                    # legacy column set instead of failing.
                    if column in tables:
                        sets.append(f"{column} = ?")
                        params.append(value or "")
                conn.execute(
                    f"UPDATE videos SET {', '.join(sets)}, "
                    f"updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (*params, video_id),
                )
                conn.commit()
            return True
        except Exception:
            return False

    def get_recent_thumbnail_context(self, channel_id: int, limit: int = 3) -> list[dict]:
        """Últimas miniaturas del canal (nuevas primero) para la guardia de diversidad.

        Devuelve layout, tono dominante, rol de cara y sujeto de cada uno de los
        últimos vídeos con miniatura generada. 0 coste (solo DB).
        """
        if not channel_id:
            return []
        try:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
                wanted = [c for c in (
                    "thumbnail_layout", "thumbnail_color_key",
                    "thumbnail_face_role", "thumbnail_subject",
                ) if c in cols]
                if not wanted:
                    return []
                rows = conn.execute(
                    f"""SELECT {', '.join(wanted)} FROM videos
                        WHERE channel_id = ?
                          AND (thumbnail_path IS NOT NULL AND thumbnail_path != '')
                        ORDER BY id DESC LIMIT ?""",
                    (channel_id, int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def get_thumbnail_style_ctr(self, channel_id: int) -> list[dict]:
        """CTR promedio por estilo de miniatura (packaging loop, D2 ago 2026).

        Agrega el último snapshot de ctr/impressions de cada video publicado
        agrupado por videos.thumbnail_style. Solo estilos con >=1 video con
        datos; ordenados por CTR desc.
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT v.thumbnail_style AS style,
                          COUNT(*) AS videos,
                          ROUND(AVG(vsh.ctr), 2) AS avg_ctr,
                          SUM(vsh.impressions) AS total_impressions,
                          SUM(vsh.views) AS total_views
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id AND vsh2.views > 0
                   )
                   WHERE v.channel_id = ?
                     AND v.yt_video_id IS NOT NULL
                     AND v.thumbnail_style IS NOT NULL
                     AND v.thumbnail_style != ''
                    GROUP BY v.thumbnail_style
                   ORDER BY avg_ctr DESC""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    _THUMB_CTR_DIMENSIONS = {
        "style": "thumbnail_style",
        "layout": "thumbnail_layout",
        "color_key": "thumbnail_color_key",
        "variant_strategy": "thumbnail_variant_strategy",
        "emphasis": "thumbnail_emphasis",
    }

    def get_thumbnail_ctr_by(self, channel_id: int, dimension: str = "style",
                             min_impressions: int = 500) -> list[dict]:
        """CTR promedio por dimensión de packaging (W7, cierra el bucle A/B).

        ``dimension`` ∈ {style, layout, color_key, variant_strategy, emphasis}.
        Solo agrega grupos con impresiones suficientes para no concluir sobre
        muestras ruidosas. 0 coste (solo DB).
        """
        column = self._THUMB_CTR_DIMENSIONS.get(str(dimension))
        if not column or not channel_id:
            return []
        try:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
                if column not in cols:
                    return []
                rows = conn.execute(
                    f"""SELECT v.{column} AS value,
                               COUNT(*) AS videos,
                               ROUND(AVG(vsh.ctr), 2) AS avg_ctr,
                               SUM(vsh.impressions) AS total_impressions,
                               SUM(vsh.views) AS total_views
                        FROM videos v
                        JOIN video_stats_history vsh ON vsh.id = (
                            SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                            WHERE vsh2.video_id = v.id AND vsh2.views > 0
                        )
                        WHERE v.channel_id = ?
                          AND v.yt_video_id IS NOT NULL
                          AND v.{column} IS NOT NULL
                          AND v.{column} != ''
                        GROUP BY v.{column}
                        HAVING SUM(vsh.impressions) >= ?
                        ORDER BY avg_ctr DESC""",
                    (channel_id, int(min_impressions)),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def insert_video_stats(self, video_id: int, yt_video_id: str, stats: dict) -> int | None:
        """Insert a snapshot of YouTube video statistics."""
        # ago 2026: ctr/impressions (packaging) se persisten si vienen en el dict
        # (la Analytics API devuelve fracción; la columna ctr guarda porcentaje).
        impressions = int(stats.get("impressions", 0) or 0)
        ctr_raw = stats.get("ctr", stats.get("impressionsClickThroughRate", 0) or 0)
        try:
            ctr_pct = round(float(ctr_raw) * 100, 2) if float(ctr_raw) <= 1 else round(float(ctr_raw), 2)
        except (TypeError, ValueError):
            ctr_pct = 0.0
        # v50: retención media (%) y ventana analizada se persisten en el snapshot
        # para que el dashboard muestre retención real (no solo vista pública).
        try:
            retention_pct = float(
                stats.get("retention_pct", stats.get("averageViewPercentage", 0)) or 0
            )
        except (TypeError, ValueError):
            retention_pct = 0.0
        try:
            window_days = int(stats.get("analytics_window_days", 365) or 365)
        except (TypeError, ValueError):
            window_days = 365
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO video_stats_history
                   (video_id, yt_video_id, views, likes, comments,
                    estimated_minutes_watched, average_view_duration,
                    subscribers_gained, estimated_revenue_min, estimated_revenue_max,
                    embeddable, impressions, ctr, retention_pct, analytics_window_days)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    video_id,
                    yt_video_id,
                    int(stats.get("viewCount", 0)),
                    int(stats.get("likeCount", 0)),
                    int(stats.get("commentCount", 0)),
                    float(stats.get("estimatedMinutesWatched", 0)),
                    float(stats.get("averageViewDuration", 0)),
                    int(stats.get("subscribersGained", 0)),
                    float(stats.get("estimated_revenue_min", 0)),
                    float(stats.get("estimated_revenue_max", 0)),
                    1 if stats.get("embeddable", True) else 0,
                    impressions,
                    ctr_pct,
                    retention_pct,
                    window_days,
                ),
            )
            conn.commit()
            return cursor.lastrowid

    def insert_short_stats(self, short_id: int, yt_video_id: str, stats: dict,
                           short_type: str = None) -> int | None:
        """Insert a snapshot of YouTube statistics for a short."""
        with self._connect() as conn:
            # Resolve short_type if not explicitly provided
            if short_type is None:
                resolved_type = stats.get("short_type") or "clip"
            else:
                resolved_type = short_type
            cursor = conn.execute(
                """INSERT INTO short_stats
                   (short_id, yt_video_id, views, likes, comments,
                    estimated_minutes_watched, average_view_duration,
                    subscribers_gained, short_type, embeddable)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    short_id,
                    yt_video_id,
                    int(stats.get("viewCount", 0)),
                    int(stats.get("likeCount", 0)),
                    int(stats.get("commentCount", 0)),
                    float(stats.get("estimatedMinutesWatched", 0)),
                    float(stats.get("averageViewDuration", 0)),
                    int(stats.get("subscribersGained", 0)),
                    resolved_type,
                    1 if stats.get("embeddable", True) else 0,
                ),
            )
            conn.commit()
            return cursor.lastrowid

    def get_video_stats_history(self, video_id: int, days: int = 30) -> list[dict]:
        """Get stats history for a video over the last N days."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM video_stats_history
                   WHERE video_id = ?
                     AND fetched_at >= datetime('now', ?)
                   ORDER BY fetched_at ASC""",
                (video_id, f"-{days} days"),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_video_packaging_snapshot(self, video_id: int, yt_video_id: str,
                                        impressions: int, ctr_pct: float,
                                        window_days: int = 30) -> bool:
        """v50: sobreescribe impresiones/CTR del snapshot más reciente con los
        valores de ventana 30d del deep analytics (la fuente que importa para
        packaging). El bulk query (365d) es la base; el deep la afina a 30d."""
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    """UPDATE video_stats_history
                       SET impressions = ?, ctr = ?, analytics_window_days = ?
                       WHERE id = (
                           SELECT MAX(id) FROM video_stats_history
                           WHERE video_id = ? AND yt_video_id = ?
                       )""",
                    (int(impressions or 0), round(float(ctr_pct or 0), 2),
                     int(window_days), video_id, yt_video_id),
                )
                conn.commit()
                return cur.rowcount > 0
        except Exception as exc:
            logger.debug("update_video_packaging_snapshot failed: %s", exc)
            return False

    # ── Stats collection runs ledger (v50) ────────────────────

    def record_stats_collection_run(self, channel_id: int, status: str,
                                    deep: bool = False, use_data_api: bool = True,
                                    result: dict = None,
                                    started_at: str = None) -> int | None:
        """Persist the outcome of a per-channel stats collection (manual button).

        ``status`` ∈ collected | public_only | requires_authorization |
        quota_limited | failed. Nunca se guarda "éxito" si faltan métricas:
        el dashboard usa este ledger para mostrar cobertura real por canal.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    """INSERT INTO stats_collection_runs
                       (channel_id, started_at, finished_at, status, deep, use_data_api, result_json)
                       VALUES (?, ?, datetime('now'), ?, ?, ?, ?)""",
                    (channel_id, started_at, status, int(deep), int(use_data_api),
                     json.dumps(result or {}, ensure_ascii=False, default=str)),
                )
                conn.commit()
                return cursor.lastrowid
        except Exception as exc:
            logger.debug("record_stats_collection_run failed: %s", exc)
            return None

    def get_latest_stats_collection_run(self, channel_id: int) -> dict | None:
        """Most recent collection run for a channel (for coverage status)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM stats_collection_runs
                   WHERE channel_id = ? ORDER BY created_at DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_stats_collection_runs(self, channel_id: int = None, limit: int = 20) -> list[dict]:
        """Recent collection runs (all channels or one)."""
        with self._connect() as conn:
            if channel_id is not None:
                rows = conn.execute(
                    """SELECT * FROM stats_collection_runs
                       WHERE channel_id = ? ORDER BY created_at DESC LIMIT ?""",
                    (channel_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM stats_collection_runs
                       ORDER BY created_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ── Scheduled reminders — follow-ups that ONLY alert (v50) ──

    def create_scheduled_reminder(self, title: str, message: str, due_at: str,
                                  entity_id: int = None, entity_type: str = 'system',
                                  alert_type: str = 'scheduled_reminder_due',
                                  metadata: dict = None) -> int | None:
        """Create a one-shot operator reminder.

        Al vencer, el loop `reminders` de api/main.py emite una alerta de
        sistema. NUNCA ejecuta acciones de contenido, stats ni configuración.
        """
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    """INSERT INTO scheduled_reminders
                       (entity_type, entity_id, title, message, alert_type, due_at, status, metadata_json)
                       VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                    (entity_type, entity_id or 0, title, message, alert_type, due_at,
                     json.dumps(metadata or {}, ensure_ascii=False, default=str)),
                )
                conn.commit()
                return cursor.lastrowid
        except Exception as exc:
            logger.debug("create_scheduled_reminder failed: %s", exc)
            return None

    def get_due_scheduled_reminders(self, now_iso: str = None) -> list[dict]:
        """Reminders pending whose due_at has passed (ISO UTC)."""
        if now_iso is None:
            now_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S")
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM scheduled_reminders
                   WHERE status = 'pending' AND due_at <= ?
                   ORDER BY due_at ASC LIMIT 50""",
                (now_iso,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_scheduled_reminder_alerted(self, reminder_id: int, alert_id: int = None) -> bool:
        """Transition pending → alerted after the alert was emitted."""
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE scheduled_reminders
                   SET status = 'alerted', alert_id = ?, resolved_at = datetime('now')
                   WHERE id = ? AND status = 'pending'""",
                (alert_id, reminder_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def resolve_scheduled_reminder(self, reminder_id: int) -> bool:
        """Mark a reminder as resolved (operator reviewed the follow-up).

        Cierra también la alerta de sistema asociada (``alert_id``); sin esto el
        aviso quedaba abierto en el panel aunque el operador ya lo hubiese
        revisado (bug sep 2026).
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT alert_id FROM scheduled_reminders WHERE id = ?", (reminder_id,)
            ).fetchone()
            cur = conn.execute(
                """UPDATE scheduled_reminders
                   SET status = 'resolved', resolved_at = datetime('now')
                   WHERE id = ? AND status = 'alerted'""",
                (reminder_id,),
            )
            if cur.rowcount and row and row["alert_id"]:
                conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                           message = COALESCE(message, '') ||
                             ' [Auto-resuelto: recordatorio revisado]'
                       WHERE id = ? AND resolved = 0""",
                    (row["alert_id"],),
                )
            conn.commit()
            return cur.rowcount > 0

    def list_scheduled_reminders(self, status: str = None, limit: int = 50) -> list[dict]:
        """List reminders, optionally filtered by status."""
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    """SELECT * FROM scheduled_reminders
                       WHERE status = ? ORDER BY due_at DESC LIMIT ?""",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM scheduled_reminders
                       ORDER BY due_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ── Scrape eligibility (incremental + age window) ─────────
    # ago 2026: the public-scrape fallback used to re-scrape EVERY video and
    # short on every run when the Data API quota was exhausted (~9 min for
    # all channels). These helpers bound the work: skip items scraped within
    # `min_interval_h` hours (fresh) and items older than `max_age_days`
    # (their stats barely move; the Analytics API still refreshes all videos).

    def get_scrape_eligible_video_ids(self, channel_id: int,
                                      min_interval_h: int = 24,
                                      max_age_days: int = 45) -> set[int]:
        """DB ids of videos eligible for public scraping this run.

        A video qualifies when it has a YouTube id, was uploaded within the
        last ``max_age_days`` days, and has NO row in ``video_stats_history``
        fresher than ``min_interval_h`` hours.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT v.id FROM videos v
                   WHERE v.channel_id = ?
                     AND v.yt_video_id IS NOT NULL
                     AND COALESCE(v.uploaded_at, v.created_at)
                         >= datetime('now', ?)
                     AND NOT EXISTS (
                         SELECT 1 FROM video_stats_history h
                         WHERE h.video_id = v.id
                           AND h.fetched_at >= datetime('now', ?)
                     )""",
                (channel_id,
                 f"-{int(max_age_days)} days",
                 f"-{int(min_interval_h)} hours"),
            ).fetchall()
        return {r["id"] for r in rows}

    def get_scrape_eligible_short_ids(self, channel_id: int,
                                      min_interval_h: int = 24,
                                      max_age_days: int = 7) -> set[int]:
        """DB ids of shorts eligible for public scraping this run.

        A short qualifies when it is published, has a YouTube id, was
        created/published within the last ``max_age_days`` days, and has NO
        row in ``short_stats`` fresher than ``min_interval_h`` hours.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT s.id FROM shorts s
                   WHERE s.channel_id = ?
                     AND s.status = 'published'
                     AND s.youtube_id IS NOT NULL
                     AND COALESCE(s.published_at, s.created_at)
                         >= datetime('now', ?)
                     AND NOT EXISTS (
                         SELECT 1 FROM short_stats h
                         WHERE h.short_id = s.id
                           AND h.fetched_at >= datetime('now', ?)
                     )""",
                (channel_id,
                 f"-{int(max_age_days)} days",
                 f"-{int(min_interval_h)} hours"),
            ).fetchall()
        return {r["id"] for r in rows}

    # ── Bulk Analytics Updates ─────────────────────────────────

    def batch_update_video_analytics(
        self, video_id_map: dict[str, int], analytics_data: dict[str, dict]
    ) -> int:
        """Update estimated_minutes_watched, average_view_duration, subscribers_gained
        for multiple videos from a single Analytics API call.

        ago 2026: además persiste `impressions` y `ctr` (% clicks/impresiones) —
        las dos métricas del packaging (primer factor del algoritmo de YouTube)
        que hasta ahora quedaban a 0 en video_stats_history. La API devuelve
        impressionsClickThroughRate como fracción (0.05 = 5%) y se convierte a
        porcentaje para la columna ctr.

        Args:
            video_id_map: Dict mapping yt_video_id → internal video id.
            analytics_data: Dict mapping yt_video_id → {estimatedMinutesWatched,
                            averageViewDuration, subscribersGained, impressions,
                            impressionsClickThroughRate}

        Returns:
            Number of rows updated.
        """
        if not analytics_data or not video_id_map:
            return 0

        # Diagnostic: compare what we have in analytics vs video_id_map
        analytics_keys = set(analytics_data.keys())
        map_keys = set(video_id_map.keys())
        in_analytics_not_in_map = analytics_keys - map_keys
        in_map_not_in_analytics = map_keys - analytics_keys
        logger = logging.getLogger("autotube.db")
        logger.info(
            "batch_update_video_analytics: analytics=%d videos, map=%d videos, "
            "shared=%d, in_analytics_not_in_map=%d, in_map_not_in_analytics=%d",
            len(analytics_keys), len(map_keys),
            len(analytics_keys & map_keys),
            len(in_analytics_not_in_map), len(in_map_not_in_analytics),
        )
        if in_analytics_not_in_map:
            logger.warning(
                "batch_update_video_analytics: %d yt_video_ids in analytics but "
                "NOT in video_id_map (first 5): %s",
                len(in_analytics_not_in_map),
                list(in_analytics_not_in_map)[:5],
            )

        with self._connect() as conn:
            updated = 0
            skipped_no_data = 0
            skipped_no_row = 0
            for yt_id, aid in video_id_map.items():
                data = analytics_data.get(yt_id)
                if not data:
                    skipped_no_data += 1
                    continue
                emw = float(data.get("estimatedMinutesWatched", 0))
                avd = float(data.get("averageViewDuration", 0))
                subg = int(float(data.get("subscribersGained", 0)))
                impressions = int(float(data.get("impressions", 0) or 0))
                ctr_frac = float(data.get("impressionsClickThroughRate", 0) or 0)
                ctr_pct = round(ctr_frac * 100, 2)  # fracción → porcentaje
                # v50: retención media (%) + ventana analizada se persisten en el
                # snapshot (averageViewPercentage viene del bulk query).
                try:
                    retention_pct = round(float(data.get("averageViewPercentage", 0) or 0), 2)
                except (TypeError, ValueError):
                    retention_pct = 0.0
                try:
                    window_days = int(data.get("analytics_window_days", 365) or 365)
                except (TypeError, ValueError):
                    window_days = 365
                has_analytics = 1 if emw > 0 or data.get("averageViewPercentage", "0") != "0" else 0
                cursor = conn.execute(
                    """UPDATE video_stats_history
                       SET estimated_minutes_watched = ?,
                           average_view_duration = ?,
                           subscribers_gained = ?,
                           impressions = ?,
                           ctr = ?,
                           retention_pct = ?,
                           analytics_window_days = ?,
                           analytics_data_exists = ?
                       WHERE id = (
                           SELECT MAX(id) FROM video_stats_history
                           WHERE video_id = ? AND yt_video_id = ?
                       )""",
                    (emw, avd, subg, impressions, ctr_pct, retention_pct,
                     window_days, has_analytics, aid, yt_id),
                )
                if cursor.rowcount > 0:
                    updated += 1
                else:
                    skipped_no_row += 1
                    logger.debug(
                        "batch_update: no video_stats_history row for video_id=%d yt=%s",
                        aid, yt_id,
                    )
            conn.commit()
            logger.info(
                "batch_update_video_analytics: updated=%d, skipped_no_data=%d, "
                "skipped_no_row=%d, total_in_map=%d",
                updated, skipped_no_data, skipped_no_row, len(video_id_map),
            )
        return updated

    def batch_update_short_analytics(
        self, short_id_map: dict[str, int], analytics_data: dict[str, dict]
    ) -> int:
        """Update estimated_minutes_watched, average_view_duration and subscribers_gained
        for shorts from bulk analytics data.

        Args:
            short_id_map: Dict mapping youtube_id → internal short id.
            analytics_data: Dict mapping yt_video_id → {estimatedMinutesWatched,
                            averageViewDuration, subscribersGained}

        Returns:
            Number of rows updated.
        """
        if not analytics_data or not short_id_map:
            return 0

        with self._connect() as conn:
            count = 0
            for yt_id, sid in short_id_map.items():
                data = analytics_data.get(yt_id)
                if not data:
                    continue
                subg = int(float(data.get("subscribersGained", 0)))
                cursor = conn.execute(
                    """UPDATE short_stats
                       SET estimated_minutes_watched = ?,
                           average_view_duration = ?,
                           subscribers_gained = ?
                       WHERE id = (
                           SELECT MAX(id) FROM short_stats
                           WHERE short_id = ? AND yt_video_id = ?
                       )""",
                    (
                        float(data.get("estimatedMinutesWatched", 0)),
                        float(data.get("averageViewDuration", 0)),
                        subg,
                        sid,
                        yt_id,
                    ),
                )
                # `conn.total_changes` es acumulativo por conexión: sumarlo en
                # cada iteración inflaba el contador. Solo cuenta esta fila.
                if cursor.rowcount > 0:
                    count += cursor.rowcount
            conn.commit()
        return count

    # ── Daily Watchtime (YPP tracking) ─────────────────────────

    def upsert_daily_watchtime(self, channel_id: int, daily_data: list[dict]) -> int:
        """Insert or update daily watch time records for a channel.

        Args:
            channel_id: Channel ID.
            daily_data: List of {date, estimatedMinutesWatched, subscribersGained}.

        Returns:
            Number of rows inserted/updated.
        """
        if not daily_data:
            return 0
        with self._connect() as conn:
            count = 0
            for row in daily_data:
                conn.execute(
                    """INSERT INTO channel_daily_watchtime
                       (channel_id, date, estimated_minutes_watched, subscribers_gained)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(channel_id, date) DO UPDATE SET
                           estimated_minutes_watched = excluded.estimated_minutes_watched,
                           subscribers_gained = excluded.subscribers_gained""",
                    (
                        channel_id,
                        row["date"],
                        row["estimatedMinutesWatched"],
                        row.get("subscribersGained", 0),
                    ),
                )
                count += 1
            conn.commit()
        return count

    def get_channel_daily_watchtime(
        self, channel_id: int, days: int = 365
    ) -> list[dict]:
        """Get daily watch time data for a channel.

        Args:
            channel_id: Channel ID.
            days: Lookback window in days.

        Returns:
            List of {date, estimated_minutes_watched, subscribers_gained}.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT date, estimated_minutes_watched, subscribers_gained
                   FROM channel_daily_watchtime
                   WHERE channel_id = ?
                   ORDER BY date ASC""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_watch_time_summary(self, channel_id: int) -> dict:
        """Get watch time summary for YPP monetization tracking.

        Returns cumulative watch hours, daily average, and 365-day projection.
        """
        with self._connect() as conn:
            # Total watch time from latest channel stats
            latest = conn.execute(
                """SELECT estimated_minutes_watched, subscribers
                   FROM channel_stats_history
                   WHERE channel_id = ?
                   ORDER BY fetched_at DESC, id DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()

            # Daily breakdown from channel_daily_watchtime
            daily = conn.execute(
                """SELECT date, estimated_minutes_watched, subscribers_gained
                   FROM channel_daily_watchtime
                   WHERE channel_id = ?
                     AND date >= date('now', '-365 days')
                   ORDER BY date ASC""",
                (channel_id,),
            ).fetchall()

            # Compute per-video watch hours
            video_watch = conn.execute(
                """SELECT v.id, v.titulo_final, v.yt_video_id, v.yt_url,
                          vsh.estimated_minutes_watched, vsh.views, vsh.likes
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id
                   )
                   WHERE v.channel_id = ? AND v.yt_video_id IS NOT NULL
                     AND vsh.estimated_minutes_watched > 0
                   ORDER BY vsh.estimated_minutes_watched DESC""",
                (channel_id,),
            ).fetchall()

        total_minutes = latest["estimated_minutes_watched"] if latest else 0
        total_hours = round(total_minutes / 60.0, 1)

        daily_data = [dict(r) for r in daily]
        cumulative_hours = 0.0
        for d in daily_data:
            cumulative_hours += d["estimated_minutes_watched"] / 60.0
            d["watch_hours"] = round(d["estimated_minutes_watched"] / 60.0, 2)
            d["cumulative_hours"] = round(cumulative_hours, 1)

        # Daily average from the LAST 30 CALENDAR DAYS (the docstring said 30
        # but the code averaged the whole retained history, distorting the
        # projection to 4,000 h). Include zero days present in the table so a
        # drop in watch time is reflected instead of filtered away.
        daily_avg_hours = 0.0
        cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        recent_daily = [d for d in daily_data if str(d.get("date") or "") >= cutoff]
        if recent_daily:
            daily_avg_hours = round(
                sum(d["estimated_minutes_watched"] for d in recent_daily)
                / len(recent_daily)
                / 60.0,
                2,
            )

        # Projection to 4000h
        ypp_target = 4000
        remaining_hours = max(0, ypp_target - total_hours)
        estimated_days = None
        if daily_avg_hours > 0 and remaining_hours > 0:
            estimated_days = round(remaining_hours / daily_avg_hours)

        video_data = []
        for v in video_watch:
            vd = dict(v)
            vd["watch_hours"] = round((vd["estimated_minutes_watched"] or 0) / 60.0, 1)
            video_data.append(vd)

        return {
            "channel_id": channel_id,
            "total_watch_hours": total_hours,
            "ypp_target_hours": ypp_target,
            "ypp_progress_pct": round(min(100, total_hours / ypp_target * 100), 1),
            "remaining_hours": remaining_hours,
            "daily_avg_hours": daily_avg_hours,
            "estimated_days_to_4000h": estimated_days,
            # Analytics publica con 48-72 h de retraso: la UI puede explicar
            # "datos diarios hasta X" sin confundirlo con un fallo.
            "daily_latest_date": daily_data[-1]["date"] if daily_data else None,
            "daily_breakdown": daily_data,
            "top_videos_by_watchtime": video_data[:10],
        }

    # ── Channel Stats History ──────────────────────────────────

    def insert_channel_stats(self, channel_id: int, stats: dict) -> int | None:
        """Insert a snapshot of YouTube channel statistics."""
        emw = stats.get("estimatedMinutesWatched")
        emw_val = float(emw) if emw is not None and emw not in (0, "0") else 0.0
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO channel_stats_history
                   (channel_id, subscribers, total_views, video_count, estimated_minutes_watched,
                    estimated_revenue_min, estimated_revenue_max)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    channel_id,
                    int(stats.get("subscriberCount", 0)),
                    int(stats.get("viewCount", 0)),
                    int(stats.get("videoCount", 0)),
                    emw_val,
                    float(stats.get("estimated_revenue_min", 0)),
                    float(stats.get("estimated_revenue_max", 0)),
                ),
            )
            conn.commit()
            return cursor.lastrowid

    def get_channel_stats_history(self, channel_id: int, days: int = 30) -> list[dict]:
        """Get stats history for a channel over the last N days."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM channel_stats_history
                   WHERE channel_id = ?
                     AND fetched_at >= datetime('now', ?)
                   ORDER BY fetched_at ASC""",
                (channel_id, f"-{days} days"),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Optimal Publish Slots (v10) ────────────────────────────

    def upsert_optimal_slot(self, channel_id: int, content_type: str, slot_rank: int,
                             target_hour: int, timezone: str, score: float = 0.0,
                             confidence: float = 0.0, target_minute: int = 0,
                             audience_focus: str = 'blend', metrics_snapshot: str = '{}',
                             data_sources: str = '{}', audience_split: str = '{}') -> int | None:
        """Insert or update a single optimal publish slot."""
        # Clamp slot_rank to valid range [1, 5] — calculator may produce
        # out-of-range values during migrations or edge cases
        slot_rank = max(1, min(5, int(slot_rank)))
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO optimal_publish_slots
                   (channel_id, content_type, slot_rank, target_hour, target_minute, timezone,
                    score, confidence, audience_focus, metrics_snapshot, data_sources,
                    audience_split, calculated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                   ON CONFLICT(channel_id, content_type, slot_rank) DO UPDATE SET
                    target_hour=excluded.target_hour,
                    target_minute=excluded.target_minute,
                    timezone=excluded.timezone,
                    score=excluded.score,
                    confidence=excluded.confidence,
                    audience_focus=excluded.audience_focus,
                    metrics_snapshot=excluded.metrics_snapshot,
                    data_sources=excluded.data_sources,
                    audience_split=excluded.audience_split,
                    calculated_at=datetime('now')""",
                (channel_id, content_type, slot_rank, target_hour, target_minute, timezone,
                 score, confidence, audience_focus, metrics_snapshot, data_sources,
                 audience_split),
            )
            conn.commit()
            return cursor.lastrowid

    def get_optimal_slots(self, channel_id: int, content_type: str = None) -> list[dict]:
        """Get all optimal publish slots for a channel, optionally filtered by content_type.
        
        Returns slots ordered by slot_rank (1=best, 2, 3).
        Only returns slots calculated within the last 48 hours.
        """
        with self._connect() as conn:
            if content_type:
                rows = conn.execute(
                    """SELECT * FROM optimal_publish_slots
                       WHERE channel_id = ? AND content_type = ?
                         AND calculated_at >= datetime('now', '-48 hours')
                       ORDER BY slot_rank ASC""",
                    (channel_id, content_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM optimal_publish_slots
                       WHERE channel_id = ?
                         AND calculated_at >= datetime('now', '-48 hours')
                       ORDER BY content_type, slot_rank ASC""",
                    (channel_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_optimal_slot_assignment(self, channel_id: int, content_type: str) -> dict | None:
        """Get the next optimal slot to use using epsilon-greedy strategy.
        
        70% of the time: round-robin (pick next least-used slot)
        30% of the time: exploitation (pick slot with best avg_views_result)
        Falls back to slot_rank=1 if no data.
        
        Returns the selected slot row or None.
        """
        import random
        slots = self.get_optimal_slots(channel_id, content_type)
        if not slots:
            return None
        
        # Exploitation 30%: pick slot with best real performance
        if random.random() < 0.3:
            best = max(slots, key=lambda s: s.get("avg_views_result", 0) or 0)
            if best.get("used_count", 0) > 0:
                return best
        
        # Exploration 70%: round-robin (least-used among the 3)
        return min(slots, key=lambda s: s.get("used_count", 0))

    def record_slot_usage(self, channel_id: int, content_type: str, slot_rank: int) -> bool:
        """Increment used_count for a slot. Called when a video/short is assigned to this slot."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE optimal_publish_slots
                   SET used_count = used_count + 1
                   WHERE channel_id = ? AND content_type = ? AND slot_rank = ?""",
                (channel_id, content_type, slot_rank),
            )
            conn.commit()
            return True

    def record_slot_result(self, channel_id: int, content_type: str, slot_rank: int,
                            video_views: int) -> bool:
        """Record actual view results for a slot assignment.
        
        Updates total_views_result and recalculates moving average.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT used_count, total_views_result FROM optimal_publish_slots
                   WHERE channel_id = ? AND content_type = ? AND slot_rank = ?""",
                (channel_id, content_type, slot_rank),
            ).fetchone()
            if not row:
                return False
            used = (row["used_count"] or 0)
            total = (row["total_views_result"] or 0) + video_views
            avg = total / max(used, 1)
            conn.execute(
                """UPDATE optimal_publish_slots
                   SET total_views_result = ?, avg_views_result = ?
                   WHERE channel_id = ? AND content_type = ? AND slot_rank = ?""",
                (total, avg, channel_id, content_type, slot_rank),
            )
            conn.commit()
            return True

    def clear_stale_optimal_slots(self, channel_id: int = None) -> int:
        """Delete optimal slots older than 7 days. Returns count deleted."""
        with self._connect() as conn:
            if channel_id:
                cursor = conn.execute(
                    """DELETE FROM optimal_publish_slots
                       WHERE channel_id = ?
                         AND calculated_at < datetime('now', '-7 days')""",
                    (channel_id,),
                )
            else:
                cursor = conn.execute(
                    """DELETE FROM optimal_publish_slots
                       WHERE calculated_at < datetime('now', '-7 days')"""
                )
            conn.commit()
            return cursor.rowcount

    def get_channel_latest_stats(self, channel_id: int) -> dict | None:
        """Get the most recent stats snapshot for a single channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM channel_stats_history
                   WHERE channel_id = ?
                   ORDER BY fetched_at DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["metrics_available"] = any(result.get(k) is not None for k in ("subscribers", "total_views", "video_count"))
        return result

    def get_video_latest_stats(self, video_id: int) -> dict | None:
        """Get the most recent stats snapshot for a single video."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM video_stats_history
                   WHERE video_id = ?
                   ORDER BY fetched_at DESC LIMIT 1""",
                (video_id,),
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["metrics_available"] = any(result.get(k) is not None for k in ("views", "likes", "comments", "estimated_minutes_watched"))
        return result

    def has_recovery_checkpoint(self, video_id: int, checkpoint_hours: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM recovery_checkpoints WHERE video_id=? AND checkpoint_hours=?",
                (video_id, checkpoint_hours),
            ).fetchone()
        return row is not None

    def is_recovery_enabled(self, channel_id: int | None, slug: str) -> bool:
        """Resolve recovery opt-in through the channel bridge, never slug maps."""
        try:
            from config.config_bridge import get_channel_config
            return bool(getattr(get_channel_config(slug), "RECOVERY_CHECKPOINTS_ENABLED", False))
        except Exception:
            return False

    def create_recovery_alert(self, **kwargs) -> int | None:
        """Claim a checkpoint and emit its visible alert atomically."""
        import json
        metadata = kwargs.get("metadata", {})
        with self._connect() as conn:
            try:
                # Unavailable metrics are deliberately not marked complete:
                # the next scheduler tick may retry after a local stats sync.
                if metadata.get("classification") != "metrics_unavailable":
                    conn.execute(
                        "INSERT INTO recovery_checkpoints(video_id, channel_id, checkpoint_hours) VALUES (?, ?, ?)",
                        (kwargs["entity_id"], kwargs.get("channel_id"), metadata["checkpoint_hours"]),
                    )
                existing = conn.execute(
                    "SELECT id FROM pipeline_alerts WHERE entity_type='video' AND entity_id=? AND alert_type=? AND resolved=0",
                    (kwargs["entity_id"], kwargs["alert_type"]),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE pipeline_alerts SET message=?, metadata_json=? WHERE id=?",
                        (kwargs.get("message"), json.dumps(metadata, ensure_ascii=False), existing["id"]),
                    )
                    conn.commit()
                    return existing["id"] if metadata.get("classification") != "metrics_unavailable" else None
                cur = conn.execute(
                    """INSERT INTO pipeline_alerts
                       (entity_type, entity_id, channel_id, alert_type, severity, title, message, metadata_json)
                       VALUES ('video', ?, ?, ?, ?, ?, ?, ?)""",
                    (kwargs["entity_id"], kwargs.get("channel_id"), kwargs["alert_type"],
                     kwargs.get("severity", "info"), kwargs["title"], kwargs.get("message"),
                     json.dumps(metadata, ensure_ascii=False)),
                )
                conn.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError:
                conn.rollback()
                return None
    
    def create_alert(self, *, entity_type: str = "system", entity_id: int | None = None,
                     channel_id: int | None = None, alert_type: str,
                     severity: str = "warning", title: str, message: str = "",
                     metadata: dict | None = None) -> int | None:
        """Create (or refresh) an active alert; idempotent per entity/type."""
        import json
        with self._connect() as conn:
            existing = conn.execute(
                """SELECT id FROM pipeline_alerts
                   WHERE entity_type = ? AND entity_id IS ?
                     AND alert_type = ? AND resolved = 0""",
                (entity_type, entity_id, alert_type),
            ).fetchone()
            payload = json.dumps(metadata or {}, ensure_ascii=False)
            if existing:
                conn.execute(
                    "UPDATE pipeline_alerts SET message=?, metadata_json=?, severity=? WHERE id=?",
                    (message, payload, severity, existing["id"]),
                )
                conn.commit()
                return existing["id"]
            cur = conn.execute(
                """INSERT INTO pipeline_alerts
                   (entity_type, entity_id, channel_id, alert_type, severity,
                    title, message, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (entity_type, entity_id, channel_id, alert_type, severity,
                 title, message, payload),
            )
            conn.commit()
            return cur.lastrowid

    def resolve_alerts(self, *, alert_type: str,
                       channel_id: int | None = None) -> int:
        """Resolve active alerts of a type (optionally scoped to a channel)."""
        with self._connect() as conn:
            if channel_id is None:
                cur = conn.execute(
                    "UPDATE pipeline_alerts SET resolved=1, resolved_at=CURRENT_TIMESTAMP "
                    "WHERE alert_type=? AND resolved=0",
                    (alert_type,),
                )
            else:
                cur = conn.execute(
                    "UPDATE pipeline_alerts SET resolved=1, resolved_at=CURRENT_TIMESTAMP "
                    "WHERE alert_type=? AND channel_id=? AND resolved=0",
                    (alert_type, channel_id),
                )
            conn.commit()
            return cur.rowcount

    def get_all_channels_latest_stats(self) -> list[dict]:
        """Get the most recent stats snapshot for every channel (one row per channel)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT csh.*, ch.name as channel_name, ch.slug as channel_slug,
                          (SELECT COUNT(*) FROM shorts s WHERE s.channel_id = ch.id AND s.status = 'published') as shorts_published,
                          (SELECT COUNT(*) FROM shorts s WHERE s.channel_id = ch.id) as shorts_total,
                          (SELECT COALESCE(SUM(vsh.likes), 0) FROM videos v
                             JOIN video_stats_history vsh ON vsh.id = (
                               SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                               WHERE vsh2.video_id = v.id AND vsh2.likes > 0
                             )
                             WHERE v.channel_id = ch.id) as total_likes,
                          (SELECT COALESCE(SUM(vsh.views), 0) FROM videos v
                             JOIN video_stats_history vsh ON vsh.id = (
                               SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                               WHERE vsh2.video_id = v.id AND vsh2.views > 0
                             )
                              WHERE v.channel_id = ch.id AND v.yt_video_id IS NOT NULL) as longform_views,
                           (SELECT COALESCE(SUM(ss.views), 0) FROM shorts s
                              JOIN short_stats ss ON ss.id = (
                                SELECT MAX(ss2.id) FROM short_stats ss2
                                WHERE ss2.short_id = s.id AND ss2.views > 0
                              )
                              WHERE s.channel_id = ch.id AND s.status = 'published' AND s.youtube_id IS NOT NULL) as shorts_views,
                           (SELECT COALESCE(SUM(ss.likes), 0) FROM shorts s
                              JOIN short_stats ss ON ss.id = (
                                SELECT MAX(ss2.id) FROM short_stats ss2
                                WHERE ss2.short_id = s.id AND ss2.likes > 0
                              )
                              WHERE s.channel_id = ch.id AND s.status = 'published' AND s.youtube_id IS NOT NULL) as shorts_likes
                    FROM channel_stats_history csh
                    JOIN channels ch ON ch.id = csh.channel_id
                    WHERE csh.id IN (
                       SELECT MAX(csh2.id) FROM channel_stats_history csh2
                       GROUP BY csh2.channel_id
                   )
                   ORDER BY ch.name"""
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Monetization ──────────────────────────────────────────

    def get_channel_monetization(self, channel_id: int) -> dict | None:
        """Get monetization config (cpm_min, cpm_max, vertical) for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, slug, cpm_min, cpm_max, monetization_vertical, ypp_status FROM channels WHERE id = ?",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_channel_monetization(self, channel_id: int, cpm_min: float = None,
                                     cpm_max: float = None, vertical: str = None) -> bool:
        """Update CPM config for a channel."""
        fields, values = [], []
        if cpm_min is not None:
            fields.append("cpm_min = ?"); values.append(cpm_min)
        if cpm_max is not None:
            fields.append("cpm_max = ?"); values.append(cpm_max)
        if vertical is not None:
            fields.append("monetization_vertical = ?"); values.append(vertical)
        if not fields:
            return False
        values.append(channel_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE channels SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        return True

    def get_channel_revenue_total(self, channel_id: int) -> dict:
        """Sum estimated revenue from latest video stats for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(vsh.estimated_revenue_min), 0) as total_min,
                          COALESCE(SUM(vsh.estimated_revenue_max), 0) as total_max,
                          COALESCE(SUM(vsh.views), 0) as total_longform_views
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id AND vsh2.views > 0
                   )
                   WHERE v.channel_id = ? AND v.yt_video_id IS NOT NULL""",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else {"total_min": 0, "total_max": 0, "total_longform_views": 0}

    # ── Milestones ───────────────────────────────────────────

    def upsert_channel_milestone(self, channel_id: int, metric_type: str,
                                  target_value: float, label: str, tier: str = "standard",
                                  sort_order: int = 0, status: str = "in_progress",
                                  achieved_at: str = None) -> int:
        """Insert or update a channel milestone row."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO channel_milestones
                   (channel_id, metric_type, target_value, label, tier, sort_order, status, achieved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(channel_id, metric_type, target_value) DO UPDATE SET
                       status = excluded.status,
                       achieved_at = COALESCE(excluded.achieved_at, channel_milestones.achieved_at)""",
                (channel_id, metric_type, target_value, label, tier, sort_order, status, achieved_at),
            )
            conn.commit()
            return cursor.lastrowid

    def get_channel_milestones(self, channel_id: int) -> list[dict]:
        """Get all milestones for a channel, ordered by sort_order."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM channel_milestones
                   WHERE channel_id = ? ORDER BY sort_order""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_all_upcoming_milestones(self, limit: int = 8) -> list[dict]:
        """Get milestones not yet achieved across all active channels."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT cm.*, ch.name as channel_name, ch.slug as channel_slug
                   FROM channel_milestones cm
                   JOIN channels ch ON cm.channel_id = ch.id
                   WHERE cm.status = 'in_progress' AND ch.active = 1
                   ORDER BY cm.sort_order LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Video Analytics Detailed ─────────────────────────────

    def insert_video_analytics_batch(self, video_id: int, yt_video_id: str,
                                      report_type: str, rows_data: list[dict]) -> int:
        """Insert analytics rows (traffic sources, demographics, etc.) for a video."""
        count = 0
        with self._connect() as conn:
            # Remove old data for this video+report_type before inserting fresh
            conn.execute(
                "DELETE FROM video_analytics_detailed WHERE video_id = ? AND report_type = ?",
                (video_id, report_type),
            )
            for item in rows_data:
                conn.execute(
                    """INSERT INTO video_analytics_detailed
                       (video_id, yt_video_id, report_type, dimension, metric_value)
                       VALUES (?, ?, ?, ?, ?)""",
                    (video_id, yt_video_id, report_type,
                     item.get("dimension"), item.get("metric_value", 0)),
                )
                count += 1
            conn.commit()
        return count

    def get_video_analytics(self, video_id: int) -> list[dict]:
        """Get all analytics data for a video."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM video_analytics_detailed
                   WHERE video_id = ? ORDER BY report_type, metric_value DESC""",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_video_retention_curve(
        self, video_id: int, report_type: str = "audience_retention"
    ) -> list[dict]:
        """Get a video's audience-retention curve ordered by elapsed ratio.

        ``dimension`` stores ``elapsedVideoTimeRatio`` (0..1) as TEXT, so the
        generic `get_video_analytics` ordering (metric_value DESC) scrambles it.
        This reader orders by the numeric ratio and returns
        ``[{"elapsed": float, "watch_ratio": float}, ...]``.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT dimension, metric_value FROM video_analytics_detailed
                   WHERE video_id = ? AND report_type = ?
                   ORDER BY CAST(dimension AS REAL) ASC""",
                (video_id, report_type),
            ).fetchall()
        curve = []
        for r in rows:
            try:
                elapsed = float(r["dimension"])
            except (TypeError, ValueError):
                continue
            curve.append({
                "elapsed": elapsed,
                "watch_ratio": float(r["metric_value"] or 0.0),
            })
        return curve

    # ── Channel-level Analytics Queries ────────────────────────

    def insert_channel_demographics(self, channel_id: int, demographics: list[dict]) -> int:
        """Store audience demographics data for a channel.

        Deletes previous data for this channel before inserting fresh snapshot.
        """
        count = 0
        with self._connect() as conn:
            conn.execute("DELETE FROM channel_demographics WHERE channel_id = ?", (channel_id,))
            for d in demographics:
                conn.execute(
                    """INSERT OR IGNORE INTO channel_demographics
                       (channel_id, age_group, gender, views_pct)
                       VALUES (?, ?, ?, ?)""",
                    (channel_id, d["age_group"], d["gender"], d["views_pct"]),
                )
                count += 1
            conn.commit()
        return count

    def get_channel_demographics(self, channel_id: int) -> list[dict]:
        """Get the latest audience demographics snapshot for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT age_group, gender, views_pct, fetched_at
                   FROM channel_demographics
                   WHERE channel_id = ?
                   ORDER BY fetched_at DESC""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_ctr_summary(self, channel_id: int, days: int = 30) -> dict:
        """Windowed CTR and retention summary from the Reporting API.

        Uses ``video_reach_daily`` (per-day reach) instead of all-time
        aggregates. CTR is weighted by impressions and zero-impression rows
        are treated as absent data, not as 0% CTR. The window ends on the
        latest day available for the channel, so it stays a complete
        ``days``-day window even if collection lags.
        """
        offset = f"-{max(1, int(days)) - 1} days"
        with self._connect() as conn:
            bounds = conn.execute(
                "SELECT MAX(date) AS end FROM video_reach_daily WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            end_date = bounds["end"] if bounds else None
            if not end_date:
                return {
                    "channel_id": channel_id,
                    "window_days": days,
                    "window_start": None,
                    "window_end": None,
                    "avg_ctr_30d": 0,
                    "avg_retention_30d": 0,
                    "total_impressions_30d": 0,
                    "ctr_video_count": 0,
                    "retention_video_count": 0,
                    "videos": [],
                }
            start_row = conn.execute(
                "SELECT date(?, ?) AS start", (end_date, offset)
            ).fetchone()
            window_start = start_row["start"] if start_row else None
            agg = conn.execute(
                """SELECT MIN(date) data_start, MAX(date) end,
                          COALESCE(SUM(impressions), 0) impressions,
                          COALESCE(SUM(views), 0) views,
                          COALESCE(SUM(CASE WHEN impressions > 0
                                            THEN impressions * impressions_ctr
                                            ELSE 0 END), 0) ctr_num,
                          COUNT(DISTINCT CASE WHEN impressions > 0
                                              THEN yt_video_id END) ctr_videos
                   FROM video_reach_daily
                   WHERE channel_id = ? AND date >= date(?, ?)""",
                (channel_id, end_date, offset),
            ).fetchone()
            video_rows = conn.execute(
                """SELECT r.yt_video_id,
                          COALESCE(MAX(v.titulo_final), MAX(s.title), r.yt_video_id) title,
                          SUM(r.impressions) impressions,
                          SUM(r.views) views,
                          SUM(CASE WHEN r.impressions > 0
                                   THEN r.impressions * r.impressions_ctr ELSE 0 END) ctr_num
                   FROM video_reach_daily r
                   LEFT JOIN videos v
                     ON v.channel_id = r.channel_id AND v.yt_video_id = r.yt_video_id
                   LEFT JOIN shorts s
                     ON s.channel_id = r.channel_id AND s.youtube_id = r.yt_video_id
                   WHERE r.channel_id = ? AND r.date >= date(?, ?)
                   GROUP BY r.yt_video_id
                   HAVING impressions > 0
                   ORDER BY impressions DESC
                   LIMIT 50""",
                (channel_id, end_date, offset),
            ).fetchall()
            # Retention is NOT taken from video_reach_daily.retention_pct:
            # that column stores values well above 100 (max 11.862), so it is
            # not a percentage. Use the latest proper retention snapshot from
            # video_stats_history (0-100), weighted by views.
            ret_rows = conn.execute(
                """WITH ranked AS (
                       SELECT video_id, retention_pct, views,
                              ROW_NUMBER() OVER (
                                  PARTITION BY video_id
                                  ORDER BY fetched_at DESC, id DESC
                              ) rn
                       FROM video_stats_history
                       WHERE retention_pct > 0 AND retention_pct <= 100
                   )
                   SELECT v.yt_video_id, r.retention_pct, r.views
                   FROM videos v
                   JOIN ranked r ON r.video_id = v.id AND r.rn = 1
                   WHERE v.channel_id = ?""",
                (channel_id,),
            ).fetchall()

        impressions = agg["impressions"] or 0
        ret_den = sum((r["views"] or 0) for r in ret_rows)
        ret_num = sum((r["retention_pct"] or 0) * (r["views"] or 0) for r in ret_rows)
        retention_by_yt = {
            r["yt_video_id"]: round(r["retention_pct"] or 0, 2) for r in ret_rows
        }
        return {
            "channel_id": channel_id,
            "window_days": days,
            "window_start": window_start,
            "data_start": agg["data_start"],
            "window_end": agg["end"],
            "avg_ctr_30d": (
                round((agg["ctr_num"] or 0) / impressions, 2)
                if impressions else 0
            ),
            "avg_retention_30d": (
                round(ret_num / ret_den, 2) if ret_den else 0
            ),
            "retention_source": "latest_video_stats_snapshot",
            "total_impressions_30d": int(impressions),
            "ctr_video_count": agg["ctr_videos"] or 0,
            "retention_video_count": len(ret_rows),
            "videos": [
                {
                    "id": vr["yt_video_id"],
                    "title": vr["title"],
                    "ctr": (
                        round((vr["ctr_num"] or 0) / vr["impressions"] * 100, 2)
                        if vr["impressions"] else 0
                    ),
                    "retention": retention_by_yt.get(vr["yt_video_id"], 0),
                    "impressions": int(vr["impressions"] or 0),
                    "views": int(vr["views"] or 0),
                }
                for vr in video_rows
            ],
        }

    def get_all_channels_ctr_summary(self, days: int = 30) -> dict:
        """Batch windowed CTR+retention summary for all channels."""
        offset = f"-{max(1, int(days)) - 1} days"
        with self._connect() as conn:
            rows = conn.execute(
                """WITH bounds AS (
                       SELECT channel_id, MAX(date) end_date
                       FROM video_reach_daily GROUP BY channel_id
                   )
                   SELECT r.channel_id,
                          SUM(r.impressions) impressions,
                          SUM(CASE WHEN r.impressions > 0
                                   THEN r.impressions * r.impressions_ctr ELSE 0 END) ctr_num,
                          COUNT(DISTINCT CASE WHEN r.impressions > 0
                                              THEN r.yt_video_id END) ctr_videos
                   FROM video_reach_daily r
                   JOIN bounds b ON b.channel_id = r.channel_id
                   WHERE r.date >= date(b.end_date, ?)
                   GROUP BY r.channel_id""",
                (offset,),
            ).fetchall()
            ret_rows = conn.execute(
                """WITH ranked AS (
                       SELECT video_id, retention_pct, views,
                              ROW_NUMBER() OVER (
                                  PARTITION BY video_id
                                  ORDER BY fetched_at DESC, id DESC
                              ) rn
                       FROM video_stats_history
                       WHERE retention_pct > 0 AND retention_pct <= 100
                   )
                   SELECT v.channel_id,
                          SUM(r.retention_pct * r.views) ret_num,
                          SUM(r.views) ret_den,
                          COUNT(*) ret_videos
                   FROM videos v
                   JOIN ranked r ON r.video_id = v.id AND r.rn = 1
                   GROUP BY v.channel_id"""
            ).fetchall()
        ret_map = {r["channel_id"]: r for r in ret_rows}

        result = {}
        for r in rows:
            impressions = r["impressions"] or 0
            ret = ret_map.get(r["channel_id"])
            ret_den = (ret["ret_den"] or 0) if ret else 0
            result[r["channel_id"]] = {
                "window_days": days,
                "avg_ctr_30d": (
                    round((r["ctr_num"] or 0) / impressions, 2)
                    if impressions else 0
                ),
                "avg_retention_30d": (
                    round((ret["ret_num"] or 0) / ret_den, 2) if ret_den else 0
                ),
                "total_impressions_30d": int(impressions),
                "ctr_video_count": r["ctr_videos"] or 0,
                "retention_video_count": (ret["ret_videos"] or 0) if ret else 0,
            }
        return result

    def get_channel_traffic_summary(self, channel_id: int) -> list[dict]:
        """Get aggregated traffic source breakdown for a channel.

        Aggregates all video_analytics_detailed rows with report_type='traffic_source'.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT vad.dimension as source,
                          SUM(vad.metric_value) as total_views,
                          COUNT(DISTINCT vad.video_id) as video_count
                   FROM video_analytics_detailed vad
                   JOIN videos v ON v.id = vad.video_id
                   WHERE v.channel_id = ? AND vad.report_type = 'traffic_source'
                   GROUP BY vad.dimension
                   ORDER BY total_views DESC""",
                (channel_id,),
            ).fetchall()

        results = [dict(r) for r in rows]
        total_views = sum(r["total_views"] for r in results) or 1

        return [
            {
                "source": r["source"],
                "views": int(r["total_views"]),
                "pct": round(r["total_views"] / total_views * 100, 1),
                "video_count": r["video_count"],
            }
            for r in results
        ]

    def get_channels_ctr_retention(self, channel_ids: list[int]) -> dict[int, dict]:
        """Get CTR and retention aggregates for multiple channels at once.

        Returns: {channel_id: {avg_ctr, avg_retention, total_impressions}}
        """
        result = {}
        with self._connect() as conn:
            for cid in channel_ids:
                row = conn.execute(
                    """SELECT
                          AVG(CASE WHEN vad.report_type = 'ctr' AND vad.metric_value > 0
                              THEN vad.metric_value END) as avg_ctr,
                          AVG(CASE WHEN vad.report_type = 'retention_pct' AND vad.metric_value > 0
                              THEN vad.metric_value END) as avg_retention,
                          COALESCE(SUM(CASE WHEN vad.report_type = 'impressions'
                              THEN vad.metric_value END), 0) as total_impressions
                       FROM video_analytics_detailed vad
                       JOIN videos v ON v.id = vad.video_id
                       WHERE v.channel_id = ?""",
                    (cid,),
                ).fetchone()
                result[cid] = {
                    "avg_ctr": round(row["avg_ctr"] or 0, 2),
                    "avg_retention": round(row["avg_retention"] or 0, 2),
                    "total_impressions": int(row["total_impressions"] or 0),
                }
        return result

    # ── Embudo de alcance (Reporting API reach reports, v60) ──

    def upsert_video_reach_daily(
        self,
        channel_id: int,
        yt_video_id: str,
        date: str,
        *,
        impressions: int | None = None,
        impressions_ctr: float | None = None,
        retention_pct: float | None = None,
        watch_minutes: float | None = None,
        subs_gained: int | None = None,
        subs_lost: int | None = None,
        engaged_views: int | None = None,
        views: int | None = None,
        traffic_source: str | None = None,
        source: str = "reporting_api",
    ) -> None:
        """Upsert de una fila del embudo por vídeo/día.

        Los campos no aportados se conservan (COALESCE con el valor existente):
        el reach report solo trae impresiones/CTR y el basic report trae
        retención/watch/subs, así que se escriben en pasadas distintas.

        La fecha se normaliza a ISO (``YYYYMMDD`` → ``YYYY-MM-DD``) para que los
        filtros por ventana del embudo apliquen de verdad.
        """
        date = normalize_reach_date(date)
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO video_reach_daily
                     (channel_id, yt_video_id, date, impressions, impressions_ctr,
                      retention_pct, watch_minutes, subs_gained, subs_lost,
                      engaged_views, views, traffic_source, source, fetched_at)
                   VALUES (?, ?, ?, COALESCE(?,0), COALESCE(?,0), COALESCE(?,0),
                           COALESCE(?,0), COALESCE(?,0), COALESCE(?,0), COALESCE(?,0),
                           COALESCE(?,0), ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id, yt_video_id, date) DO UPDATE SET
                     impressions = COALESCE(?, video_reach_daily.impressions),
                     impressions_ctr = COALESCE(?, video_reach_daily.impressions_ctr),
                     retention_pct = COALESCE(?, video_reach_daily.retention_pct),
                     watch_minutes = COALESCE(?, video_reach_daily.watch_minutes),
                     subs_gained = COALESCE(?, video_reach_daily.subs_gained),
                     subs_lost = COALESCE(?, video_reach_daily.subs_lost),
                     engaged_views = COALESCE(?, video_reach_daily.engaged_views),
                     views = COALESCE(?, video_reach_daily.views),
                     traffic_source = COALESCE(?, video_reach_daily.traffic_source),
                     source = ?,
                     fetched_at = CURRENT_TIMESTAMP""",
                (
                    channel_id, yt_video_id, date, impressions, impressions_ctr,
                    retention_pct, watch_minutes, subs_gained, subs_lost,
                    engaged_views, views, traffic_source, source,
                    impressions, impressions_ctr, retention_pct, watch_minutes,
                    subs_gained, subs_lost, engaged_views, views,
                    traffic_source, source,
                ),
            )
            conn.commit()

    def upsert_video_reach_daily_batch(self, rows: list[dict]) -> int:
        """Upsert de muchas filas del embudo en UNA transacción.

        El sync de reach reports escribía una conexión (y 8 PRAGMAs) por fila:
        un informe de 200 filas = 200 conexiones/commits contra SQLite, lo que
        con los render workers en paralelo dominaba el tiempo de la fase (30-60
        min por canal). Aquí se conserva la semántica exacta del upsert
        individual (COALESCE: los campos no aportados no pisan los existentes).

        Cada dict admite las mismas claves que ``upsert_video_reach_daily``.
        Devuelve el número de filas procesadas.
        """
        if not rows:
            return 0
        params = []
        for r in rows:
            params.append((
                r["channel_id"], r["yt_video_id"],
                normalize_reach_date(r["date"]),
                r.get("impressions"), r.get("impressions_ctr"),
                r.get("retention_pct"), r.get("watch_minutes"),
                r.get("subs_gained"), r.get("subs_lost"),
                r.get("engaged_views"), r.get("views"),
                r.get("traffic_source"), r.get("source", "reporting_api"),
                # bloque del ON CONFLICT (mismos valores → COALESCE)
                r.get("impressions"), r.get("impressions_ctr"),
                r.get("retention_pct"), r.get("watch_minutes"),
                r.get("subs_gained"), r.get("subs_lost"),
                r.get("engaged_views"), r.get("views"),
                r.get("traffic_source"), r.get("source", "reporting_api"),
            ))
        with self._connect() as conn:
            conn.executemany(
                """INSERT INTO video_reach_daily
                     (channel_id, yt_video_id, date, impressions, impressions_ctr,
                      retention_pct, watch_minutes, subs_gained, subs_lost,
                      engaged_views, views, traffic_source, source, fetched_at)
                   VALUES (?, ?, ?, COALESCE(?,0), COALESCE(?,0), COALESCE(?,0),
                           COALESCE(?,0), COALESCE(?,0), COALESCE(?,0), COALESCE(?,0),
                           COALESCE(?,0), ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id, yt_video_id, date) DO UPDATE SET
                     impressions = COALESCE(?, video_reach_daily.impressions),
                     impressions_ctr = COALESCE(?, video_reach_daily.impressions_ctr),
                     retention_pct = COALESCE(?, video_reach_daily.retention_pct),
                     watch_minutes = COALESCE(?, video_reach_daily.watch_minutes),
                     subs_gained = COALESCE(?, video_reach_daily.subs_gained),
                     subs_lost = COALESCE(?, video_reach_daily.subs_lost),
                     engaged_views = COALESCE(?, video_reach_daily.engaged_views),
                     views = COALESCE(?, video_reach_daily.views),
                     traffic_source = COALESCE(?, video_reach_daily.traffic_source),
                     source = ?,
                     fetched_at = CURRENT_TIMESTAMP""",
                params,
            )
            conn.commit()
        return len(params)

    def get_seen_reach_report_ids(self, job_id: Optional[str] = None) -> set[str]:
        """IDs de informes ya descargados (en una sola consulta).

        Sustituye a N llamadas a ``reach_report_seen`` durante el sync (~300
        conexiones por canal). Si se pasa ``job_id``, acota a ese job.
        """
        with self._connect() as conn:
            if job_id:
                rows = conn.execute(
                    "SELECT report_id FROM reach_reports_seen WHERE job_id = ?",
                    (job_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT report_id FROM reach_reports_seen"
                ).fetchall()
        return {r[0] for r in rows if r and r[0]}

    def reach_report_seen(self, report_id: str) -> bool:
        """True si el reporte bulk ya se descargó (evita reprocesarlo)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM reach_reports_seen WHERE report_id = ?", (report_id,)
            ).fetchone()
        return row is not None

    def mark_reach_report_seen(
        self, report_id: str, job_id: str = "", report_type_id: str = ""
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO reach_reports_seen
                     (report_id, job_id, report_type_id) VALUES (?, ?, ?)""",
                (report_id, job_id, report_type_id),
            )
            conn.commit()

    def get_channel_funnel(self, channel_id: int, days: int = 30) -> dict:
        """Embudo agregado del canal: impresiones → clics → vistas → watch → subs.

        Lee de ``video_reach_daily`` (Reporting API). Incluye conversión entre
        etapas para localizar dónde se pierde el alcance.
        """
        with self._connect() as conn:
            agg = conn.execute(
                """SELECT
                     COALESCE(SUM(impressions), 0) AS impressions,
                     COALESCE(SUM(impressions * impressions_ctr / 100.0), 0) AS clicks,
                     COALESCE(SUM(views), 0) AS views,
                     COALESCE(SUM(watch_minutes), 0) AS watch_minutes,
                     COALESCE(SUM(subs_gained), 0) AS subs_gained,
                     ROUND(AVG(CASE WHEN retention_pct > 0 THEN retention_pct END), 2) AS retention_pct,
                     COUNT(DISTINCT yt_video_id) AS videos
                   FROM video_reach_daily
                   WHERE channel_id = ?
                     AND date >= date('now', ?)""",
                (channel_id, f"-{days} days"),
            ).fetchone()

            videos = conn.execute(
                """SELECT yt_video_id,
                          SUM(impressions) AS impressions,
                          ROUND(SUM(impressions * impressions_ctr / 100.0), 0) AS clicks,
                          SUM(views) AS views,
                          ROUND(SUM(watch_minutes), 1) AS watch_minutes,
                          SUM(subs_gained) AS subs_gained,
                          ROUND(AVG(CASE WHEN retention_pct > 0 THEN retention_pct END), 2) AS retention_pct
                   FROM video_reach_daily
                   WHERE channel_id = ? AND date >= date('now', ?)
                   GROUP BY yt_video_id
                   ORDER BY impressions DESC
                   LIMIT 100""",
                (channel_id, f"-{days} days"),
            ).fetchall()

        impressions = int(agg["impressions"] or 0)
        clicks = int(agg["clicks"] or 0)
        views = int(agg["views"] or 0)
        watch_minutes = float(agg["watch_minutes"] or 0)
        subs = int(agg["subs_gained"] or 0)

        def _pct(num, den):
            return round(num / den * 100, 2) if den else None

        return {
            "channel_id": channel_id,
            "days": days,
            "impressions": impressions,
            "clicks": clicks,
            "views": views,
            "watch_hours": round(watch_minutes / 60.0, 1),
            "subs_gained": subs,
            "ctr_pct": _pct(clicks, impressions),
            "retention_pct": float(agg["retention_pct"]) if agg["retention_pct"] else None,
            "video_count": int(agg["videos"] or 0),
            "conversion": {
                "impression_to_click_pct": _pct(clicks, impressions),
                "click_to_view_pct": _pct(views, clicks),
                "view_to_sub_pct": _pct(subs, views),
            },
            "videos": [dict(r) for r in videos],
        }

    def get_daily_reach_series(self, days: int = 30) -> dict[int, dict]:
        """Serie diaria agregada de impresiones/CTR/views por canal (sparklines).

        Returns: {channel_id: {"impressions": [...], "ctr": [...], "views": [...]}}
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT channel_id, date,
                          SUM(impressions) AS impressions,
                          SUM(impressions * impressions_ctr / 100.0) AS clicks,
                          SUM(views) AS views
                   FROM video_reach_daily
                   WHERE date >= date('now', ?)
                   GROUP BY channel_id, date
                   ORDER BY channel_id, date""",
                (f"-{days} days",),
            ).fetchall()

        out: dict[int, dict] = {}
        for r in rows:
            cid = r["channel_id"]
            bucket = out.setdefault(cid, {"impressions": [], "ctr": [], "views": []})
            imp = int(r["impressions"] or 0)
            clk = float(r["clicks"] or 0)
            bucket["impressions"].append(imp)
            bucket["ctr"].append(round(clk / imp, 2) if imp else 0)
            bucket["views"].append(int(r["views"] or 0))
        return out

    # ── Fuentes de tráfico por vídeo/día (F1) ────────────────

    def upsert_video_reach_traffic_daily(
        self, channel_id: int, yt_video_id: str, date: str, traffic_source: str,
        *, views: int = 0, watch_minutes: float = 0.0,
        avg_view_duration_pct: float = 0.0,
    ) -> None:
        """Persiste la fuente de tráfico agregada por vídeo/día/fuente.

        El informe ``channel_traffic_source_a3`` es la fuente de verdad de esa
        fecha: se reemplaza (no se acumula) para que reprocesarlo sea idempotente.
        """
        if not traffic_source:
            return
        date = normalize_reach_date(date)
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO video_reach_traffic_daily
                     (channel_id, yt_video_id, date, traffic_source, views,
                      watch_minutes, avg_view_duration_pct, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id, yt_video_id, date, traffic_source)
                   DO UPDATE SET views=excluded.views,
                                 watch_minutes=excluded.watch_minutes,
                                 avg_view_duration_pct=excluded.avg_view_duration_pct,
                                 fetched_at=CURRENT_TIMESTAMP""",
                (channel_id, yt_video_id, date, traffic_source,
                 int(views or 0), float(watch_minutes or 0),
                 float(avg_view_duration_pct or 0)),
            )
            conn.commit()

    def upsert_video_reach_traffic_daily_batch(self, rows: list[dict]) -> int:
        """Upsert de muchas filas de tráfico en UNA transacción (ver batch reach).

        Cada dict admite las mismas claves que
        ``upsert_video_reach_traffic_daily`` (se ignoran las filas sin
        ``traffic_source``). Devuelve el número de filas procesadas.
        """
        params = [
            (
                r["channel_id"], r["yt_video_id"],
                normalize_reach_date(r["date"]), r["traffic_source"],
                int(r.get("views") or 0), float(r.get("watch_minutes") or 0),
                float(r.get("avg_view_duration_pct") or 0),
            )
            for r in rows
            if r.get("traffic_source")
        ]
        if not params:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """INSERT INTO video_reach_traffic_daily
                     (channel_id, yt_video_id, date, traffic_source, views,
                      watch_minutes, avg_view_duration_pct, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id, yt_video_id, date, traffic_source)
                   DO UPDATE SET views=excluded.views,
                                 watch_minutes=excluded.watch_minutes,
                                 avg_view_duration_pct=excluded.avg_view_duration_pct,
                                 fetched_at=CURRENT_TIMESTAMP""",
                params,
            )
            conn.commit()
        return len(params)

    def get_channel_traffic_sources(self, channel_id: int, days: int = 30) -> list[dict]:
        """Vistas por fuente de tráfico del canal en la ventana (ISO dates)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT traffic_source,
                          SUM(views) AS views,
                          ROUND(SUM(watch_minutes), 1) AS watch_minutes
                   FROM video_reach_traffic_daily
                   WHERE channel_id = ? AND date >= date('now', ?)
                   GROUP BY traffic_source
                   ORDER BY views DESC""",
                (channel_id, f"-{int(days)} days"),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Growth Data for Charts ───────────────────────────────

    def get_channel_growth_data(self, channel_id: int, days: int = 30) -> list[dict]:
        """Get daily stats snapshots for a channel's growth chart."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT DATE(fetched_at) as date_key,
                          MAX(subscribers) as subscribers,
                          MAX(total_views) as total_views,
                          MAX(estimated_minutes_watched) as watch_minutes,
                          MAX(estimated_revenue_min) as revenue_min,
                          MAX(estimated_revenue_max) as revenue_max
                   FROM channel_stats_history
                   WHERE channel_id = ?
                     AND fetched_at >= datetime('now', ?)
                     AND subscribers > 0  -- skip zero-rows from failed API fetches (false valleys)
                   GROUP BY DATE(fetched_at)
                   ORDER BY date_key ASC""",
                (channel_id, f"-{days} days"),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_content_ranking(self, channel_id: int, limit: int = 20) -> list[dict]:
        """Rank videos by views with revenue, retention and packaging data."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT v.id, v.titulo_final, v.yt_video_id, v.yt_url, v.duracion_seg,
                          v.created_at,
                          vsh.views, vsh.likes, vsh.comments,
                          vsh.estimated_minutes_watched, vsh.average_view_duration,
                          vsh.subscribers_gained, vsh.estimated_revenue_min,
                          vsh.estimated_revenue_max, vsh.fetched_at as stats_updated,
                          vsh.impressions, vsh.ctr
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id AND vsh2.views > 0
                   )
                   WHERE v.channel_id = ? AND v.yt_video_id IS NOT NULL
                   ORDER BY vsh.views DESC LIMIT ?""",
                (channel_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_dashboard_data(self, channel_id: int = None) -> dict:
        """Unified dashboard data: KPIs, channels, pipeline, upcoming, top videos.
        If channel_id is provided, filters all data to that channel."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row

            ch_filter = "AND v.channel_id = ?" if channel_id else ""
            ch_params = (channel_id,) if channel_id else ()

            # ── Engagement per channel (likes + comments from latest video stats, real Data API v3 data) ──
            engagement_sql = f"""SELECT v.channel_id,
                          COALESCE(SUM(vsh.likes + vsh.comments), 0) as engagement
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id AND (vsh2.likes > 0 OR vsh2.comments > 0)
                   )
                   WHERE v.yt_video_id IS NOT NULL {ch_filter.replace('v.channel_id', 'v.channel_id')}
                   GROUP BY v.channel_id"""
            engagement_by_channel = conn.execute(engagement_sql, ch_params).fetchall()
            engagement_map = {r["channel_id"]: r["engagement"] for r in engagement_by_channel}

            # ── Engagement from shorts (likes + comments from latest short_stats) ──
            shorts_eng_sql = f"""SELECT s.channel_id,
                          COALESCE(SUM(ss.likes + ss.comments), 0) as engagement
                   FROM shorts s
                   JOIN short_stats ss ON ss.id = (
                       SELECT MAX(ss2.id) FROM short_stats ss2
                       WHERE ss2.short_id = s.id AND (ss2.likes > 0 OR ss2.comments > 0)
                   )
                   WHERE s.status = 'published' AND s.youtube_id IS NOT NULL
                     {ch_filter.replace('v.channel_id', 's.channel_id')}
                   GROUP BY s.channel_id"""
            shorts_engagement_by_channel = conn.execute(shorts_eng_sql, ch_params).fetchall()
            shorts_engagement_map = {r["channel_id"]: r["engagement"] for r in shorts_engagement_by_channel}

            # ── Channel comparison with latest stats ──
            ch_where = "AND ch.id = ?" if channel_id else ""
            channels_sql = f"""SELECT ch.id, ch.name, ch.slug, ch.active,
                          ch.cpm_min, ch.cpm_max, ch.monetization_vertical, ch.ypp_status,
                          csh.subscribers, csh.total_views, csh.video_count,
                          csh.estimated_minutes_watched, csh.fetched_at as stats_updated,
                          csh.estimated_revenue_min, csh.estimated_revenue_max,
                          (SELECT COUNT(*) FROM videos v WHERE v.channel_id = ch.id AND v.yt_video_id IS NOT NULL) as uploaded_videos,
                          (SELECT COUNT(*) FROM shorts s WHERE s.channel_id = ch.id AND s.status = 'published') as shorts_published,
                          (SELECT COUNT(*) FROM shorts s WHERE s.channel_id = ch.id) as shorts_total,
                          (SELECT COALESCE(SUM(vsh.likes), 0) FROM videos v
                             JOIN video_stats_history vsh ON vsh.id = (
                               SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                               WHERE vsh2.video_id = v.id AND vsh2.likes > 0
                             )
                             WHERE v.channel_id = ch.id AND v.yt_video_id IS NOT NULL) as total_likes,
                          (SELECT COALESCE(SUM(vsh.views), 0) FROM videos v
                             JOIN video_stats_history vsh ON vsh.id = (
                               SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                               WHERE vsh2.video_id = v.id AND vsh2.views > 0
                             )
                              WHERE v.channel_id = ch.id AND v.yt_video_id IS NOT NULL) as longform_views,
                           (SELECT COALESCE(SUM(ss.views), 0) FROM shorts s
                              JOIN short_stats ss ON ss.id = (
                                SELECT MAX(ss2.id) FROM short_stats ss2
                                WHERE ss2.short_id = s.id AND ss2.views > 0
                              )
                              WHERE s.channel_id = ch.id AND s.status = 'published' AND s.youtube_id IS NOT NULL) as shorts_views,
                           (SELECT COALESCE(SUM(ss.likes), 0) FROM shorts s
                              JOIN short_stats ss ON ss.id = (
                                SELECT MAX(ss2.id) FROM short_stats ss2
                                WHERE ss2.short_id = s.id AND ss2.likes > 0
                              )
                              WHERE s.channel_id = ch.id AND s.status = 'published' AND s.youtube_id IS NOT NULL) as shorts_likes
                    FROM channels ch
                   LEFT JOIN channel_stats_history csh ON csh.id = (
                       SELECT MAX(csh2.id) FROM channel_stats_history csh2 WHERE csh2.channel_id = ch.id
                   )
                   WHERE ch.active = 1 {ch_where}
                   ORDER BY ch.name"""
            channels = conn.execute(channels_sql, ch_params).fetchall()

            channels_data = []
            total_subscribers = 0
            total_views = 0
            total_engagement_longform = 0
            total_engagement_shorts = 0
            total_shorts_published = 0
            total_likes = 0
            total_longform_views = 0
            total_shorts_views = 0
            total_revenue_min = 0
            total_revenue_max = 0
            total_watch_hours = 0.0
            total_watch_hours_prev = 0.0
            subscribers_prev = 0
            views_prev = 0
            engagement_prev = 0

            # ── Batch: previous channel stats (~7 days ago) — single query for ALL channels ──
            # Eliminates N+1 query pattern (was 3 queries per channel in Python loop)
            prev_channel_stats = conn.execute(
                """SELECT csh.channel_id, csh.subscribers, csh.total_views,
                          csh.estimated_minutes_watched
                   FROM channel_stats_history csh
                   INNER JOIN (
                       SELECT channel_id, MAX(id) as max_id
                       FROM channel_stats_history
                       WHERE fetched_at <= datetime('now', '-7 days')
                         AND subscribers > 0
                       GROUP BY channel_id
                   ) latest ON csh.id = latest.max_id"""
            ).fetchall()
            prev_stats_map = {}
            for row in prev_channel_stats:
                prev_stats_map[row["channel_id"]] = {
                    "subscribers": row["subscribers"] or 0,
                    "total_views": row["total_views"] or 0,
                    "watch_minutes": row["estimated_minutes_watched"] or 0,
                }

            # ── Batch: previous longform engagement (~7 days ago) — single query ──
            prev_eng_rows = conn.execute(
                """SELECT v.channel_id,
                          COALESCE(SUM(vsh.likes + vsh.comments), 0) as engagement
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id
                         AND (vsh2.likes > 0 OR vsh2.comments > 0)
                         AND vsh2.fetched_at <= datetime('now', '-7 days')
                   )
                   WHERE v.yt_video_id IS NOT NULL
                   GROUP BY v.channel_id"""
            ).fetchall()
            prev_eng_map = {r["channel_id"]: (r["engagement"] or 0) for r in prev_eng_rows}

            # ── Batch: previous shorts engagement (~7 days ago) — single query ──
            prev_shorts_eng_rows = conn.execute(
                """SELECT s.channel_id,
                          COALESCE(SUM(ss.likes + ss.comments), 0) as engagement
                   FROM shorts s
                   JOIN short_stats ss ON ss.id = (
                       SELECT MAX(ss2.id) FROM short_stats ss2
                       WHERE ss2.short_id = s.id
                         AND (ss2.likes > 0 OR ss2.comments > 0)
                         AND ss2.fetched_at <= datetime('now', '-7 days')
                   )
                   WHERE s.status = 'published' AND s.youtube_id IS NOT NULL
                   GROUP BY s.channel_id"""
            ).fetchall()
            prev_shorts_eng_map = {r["channel_id"]: (r["engagement"] or 0) for r in prev_shorts_eng_rows}

            for ch in channels:
                ch_dict = dict(ch)
                ch_dict["engagement"] = engagement_map.get(ch_dict["id"], 0)
                ch_dict["shorts_engagement"] = shorts_engagement_map.get(ch_dict["id"], 0)
                channels_data.append(ch_dict)
                total_subscribers += (ch_dict["subscribers"] or 0)
                total_views += (ch_dict["total_views"] or 0)
                total_engagement_longform += ch_dict["engagement"]
                total_engagement_shorts += ch_dict["shorts_engagement"]
                total_shorts_published += (ch_dict["shorts_published"] or 0)
                total_likes += (ch_dict["total_likes"] or 0)
                total_longform_views += (ch_dict["longform_views"] or 0)
                total_shorts_views += (ch_dict["shorts_views"] or 0)
                total_revenue_min += (ch_dict.get("estimated_revenue_min") or 0)
                total_revenue_max += (ch_dict.get("estimated_revenue_max") or 0)

                # Compute YPP progress per channel
                subs = ch_dict.get("subscribers") or 0
                watch_hours = round((ch_dict.get("estimated_minutes_watched") or 0) / 60.0, 1)
                ch_dict["ypp_subs_pct"] = min(100, round(subs / 10, 1))  # target 1000
                ch_dict["ypp_hours_pct"] = min(100, round(watch_hours / 40, 1))  # target 4000
                ch_dict["watch_hours"] = watch_hours
                total_watch_hours += watch_hours

                # Look up previous snapshot from batch results (no DB query)
                prev = prev_stats_map.get(ch_dict["id"])
                if prev:
                    subscribers_prev += prev["subscribers"]
                    views_prev += prev["total_views"]
                    total_watch_hours_prev += round(prev["watch_minutes"] / 60.0, 1)

                # Look up previous engagement from batch results
                ch_eng_prev = prev_eng_map.get(ch_dict["id"], 0)
                engagement_prev += ch_eng_prev

                # Look up previous shorts engagement from batch results
                ch_shorts_prev = prev_shorts_eng_map.get(ch_dict["id"], 0)
                engagement_prev += ch_shorts_prev

            def _delta_pct(current, previous):
                if previous and previous > 0 and current is not None and current > 0:
                    return round((current - previous) / previous * 100, 1)
                return None

            # ── Pipeline: videos generating or ready ──
            pipe_where = "AND v.channel_id = ?" if channel_id else ""
            pipeline = conn.execute(
                f"""SELECT v.id, v.titulo_final, v.status, v.progress, v.progress_phase,
                          v.created_at, c.name as channel_name, c.slug as channel_slug
                   FROM videos v
                   JOIN channels c ON v.channel_id = c.id
                   WHERE v.status IN ('generating', 'ready', 'reassembling') {pipe_where.replace('v.channel_id', 'v.channel_id')}
                   ORDER BY v.created_at DESC LIMIT 10""",
                ch_params,
            ).fetchall()

            in_prod_where = "AND channel_id = ?" if channel_id else ""
            in_production = conn.execute(
                f"SELECT COUNT(*) as c FROM videos WHERE status = 'generating' {in_prod_where}",
                ch_params,
            ).fetchone()["c"]
            ready_count = conn.execute(
                f"SELECT COUNT(*) as c FROM videos WHERE status = 'ready' {in_prod_where}",
                ch_params,
            ).fetchone()["c"]

            # ── Upcoming schedules ──
            up_where = "AND cs.channel_id = ?" if channel_id else ""
            upcoming = conn.execute(
                f"""SELECT cs.*, c.name as channel_name, c.slug as channel_slug,
                           v.titulo_final as video_title
                    FROM content_schedules cs
                    JOIN channels c ON cs.channel_id = c.id
                    LEFT JOIN videos v ON cs.video_id = v.id
                    WHERE cs.active = 1 AND cs.next_run_at > datetime('now','localtime') {up_where}
                    ORDER BY cs.next_run_at ASC LIMIT 8""",
                ch_params,
            ).fetchall()

            # ── Top 25 videos + 25 shorts by views (ranked together, tagged by kind) ──
            # Two queries (long-form + shorts) feed the dashboard "Top videos" section so
            # the frontend can filter by type. Each row carries a `kind` tag ('video'|'short').
            top_where = "AND v.channel_id = ?" if channel_id else ""
            top_short_where = "AND s.channel_id = ?" if channel_id else ""
            top_videos = conn.execute(
                f"""SELECT v.id, v.titulo_final, v.yt_video_id, v.yt_url, v.duracion_seg,
                           v.video_path, v.created_at, c.name as channel_name, c.slug as channel_slug,
                           vsh.views, vsh.likes, vsh.comments, vsh.estimated_minutes_watched,
                           vsh.average_view_duration, vsh.estimated_revenue_min,
                           vsh.estimated_revenue_max, vsh.fetched_at as stats_updated,
                           'video' as kind
                    FROM videos v
                    JOIN channels c ON v.channel_id = c.id
                    JOIN video_stats_history vsh ON vsh.id = (
                        SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                        WHERE vsh2.video_id = v.id AND vsh2.views > 0
                    )
                    WHERE 1=1 {top_where}
                      AND NOT (v.duracion_seg IS NULL AND (v.video_path IS NULL OR v.video_path = ''))
                    ORDER BY vsh.views DESC LIMIT 25""",
                ch_params,
            ).fetchall()

            top_shorts = conn.execute(
                f"""SELECT s.id, s.title as titulo_final, s.youtube_id as yt_video_id,
                           s.youtube_url as yt_url, CAST(s.duration AS INTEGER) as duracion_seg,
                           s.file_path as video_path, COALESCE(s.published_at, s.created_at) as created_at,
                           c.name as channel_name, c.slug as channel_slug,
                           ss.views, ss.likes, ss.comments, ss.estimated_minutes_watched,
                           ss.average_view_duration, NULL as estimated_revenue_min,
                           NULL as estimated_revenue_max, ss.fetched_at as stats_updated,
                           'short' as kind
                    FROM shorts s
                    JOIN channels c ON s.channel_id = c.id
                    JOIN short_stats ss ON ss.id = (
                        SELECT MAX(ss2.id) FROM short_stats ss2
                        WHERE ss2.short_id = s.id AND ss2.views > 0
                    )
                    WHERE s.status = 'published' {top_short_where}
                    ORDER BY ss.views DESC LIMIT 25""",
                ch_params,
            ).fetchall()

            # ── Sparkline data for KPI cards (last 8 days) ──
            # Replaced 8-day × 3-query loop (24 queries) with 3 UNION ALL batch queries
            sparkline_subscribers = []
            sparkline_views = []
            sparkline_engagement = []
            sparkline_watch_hours = []

            spark_ch_filter = "AND csh.channel_id = ?" if channel_id else ""

            # Build 8 date-point UNION ALL blocks for each metric type
            spark_union_blocks = []
            spark_day_indexes = []
            for days_ago in range(7, -1, -1):
                spark_day_indexes.append(days_ago)
                spark_union_blocks.append(f"""SELECT {days_ago} as days_ago,
                        SUM(csh.subscribers) as subs, SUM(csh.total_views) as views,
                        SUM(csh.estimated_minutes_watched) as watch_minutes
                 FROM channel_stats_history csh
                 INNER JOIN (
                     SELECT channel_id, MAX(id) as max_id
                     FROM channel_stats_history
                     WHERE fetched_at <= datetime('now', '-{days_ago} days')
                       AND subscribers > 0  -- skip zero-rows from failed API fetches
                     GROUP BY channel_id
                 ) latest ON csh.id = latest.max_id
                 WHERE 1=1 {spark_ch_filter}""")

            spark_sql = "\nUNION ALL\n".join(spark_union_blocks)
            spark_rows = conn.execute(spark_sql, ch_params * 8).fetchall()
            spark_data: dict = {}
            for r in spark_rows:
                da = r["days_ago"]
                spark_data[da] = {
                    "subs": r["subs"] or 0,
                    "views": r["views"] or 0,
                    "watch_minutes": r["watch_minutes"] or 0,
                }

            # Longform engagement per day
            eng_union_blocks = []
            eng_where = "AND v.channel_id = ?" if channel_id else ""
            for days_ago in range(7, -1, -1):
                eng_union_blocks.append(f"""SELECT {days_ago} as days_ago,
                        COALESCE(SUM(vsh.likes + vsh.comments), 0) as engagement
                 FROM videos v
                 JOIN video_stats_history vsh ON vsh.id = (
                     SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                     WHERE vsh2.video_id = v.id
                       AND (vsh2.likes > 0 OR vsh2.comments > 0)
                       AND vsh2.fetched_at <= datetime('now', '-{days_ago} days')
                 )
                 WHERE v.yt_video_id IS NOT NULL {eng_where}""")
            eng_sql = "\nUNION ALL\n".join(eng_union_blocks)
            eng_rows = conn.execute(eng_sql, ch_params * 8).fetchall()
            eng_data: dict = {}
            for r in eng_rows:
                eng_data[r["days_ago"]] = r["engagement"] or 0

            # Shorts engagement per day
            shorts_eng_union_blocks = []
            shorts_eng_where = "AND s.channel_id = ?" if channel_id else ""
            for days_ago in range(7, -1, -1):
                shorts_eng_union_blocks.append(f"""SELECT {days_ago} as days_ago,
                        COALESCE(SUM(ss.likes + ss.comments), 0) as engagement
                 FROM shorts s
                 JOIN short_stats ss ON ss.id = (
                     SELECT MAX(ss2.id) FROM short_stats ss2
                     WHERE ss2.short_id = s.id
                       AND (ss2.likes > 0 OR ss2.comments > 0)
                       AND ss2.fetched_at <= datetime('now', '-{days_ago} days')
                 )
                 WHERE s.status = 'published' AND s.youtube_id IS NOT NULL {shorts_eng_where}""")
            shorts_eng_sql = "\nUNION ALL\n".join(shorts_eng_union_blocks)
            shorts_eng_rows = conn.execute(shorts_eng_sql, ch_params * 8).fetchall()
            shorts_eng_data: dict = {}
            for r in shorts_eng_rows:
                shorts_eng_data[r["days_ago"]] = r["engagement"] or 0

            # ── Embudo de alcance (Reporting API, v60): impresiones + CTR ──
            sparkline_impressions: list = []
            sparkline_ctr: list = []
            reach_where = "AND channel_id = ?" if channel_id else ""
            reach_spark_rows: list = []
            total_impressions = 0
            reach_ctr = 0.0
            impressions_prev = 0
            reach_ctr_prev = 0.0
            try:
                # Últimos 8 días CON datos reales del Reporting API. El informe
                # puede llegar con 1-3 días de latencia; rellenar por fecha fija
                # dejaba una cola de ceros que el frontend pintaba como caída.
                reach_spark_rows = conn.execute(
                    f"""SELECT date,
                               SUM(impressions) AS imp,
                               SUM(impressions * impressions_ctr / 100.0) AS clicks
                        FROM video_reach_daily
                        WHERE 1=1 {reach_where}
                        GROUP BY date ORDER BY date DESC LIMIT 8""",
                    ch_params,
                ).fetchall()
                reach_tot = conn.execute(
                    f"""SELECT COALESCE(SUM(impressions), 0) AS imp,
                               COALESCE(SUM(impressions * impressions_ctr / 100.0), 0) AS clicks
                        FROM video_reach_daily
                        WHERE date >= date('now', '-30 days') {reach_where}""",
                    ch_params,
                ).fetchone()
                total_impressions = int(reach_tot["imp"] or 0)
                reach_ctr = (
                    round(float(reach_tot["clicks"] or 0) / total_impressions * 100, 2)
                    if total_impressions else 0.0
                )
                # Periodo anterior (30-60 días atrás) para el % de crecimiento.
                # Mismo criterio: CTR ponderado por impresiones, no media simple.
                reach_prev_tot = conn.execute(
                    f"""SELECT COALESCE(SUM(impressions), 0) AS imp,
                               COALESCE(SUM(impressions * impressions_ctr / 100.0), 0) AS clicks
                        FROM video_reach_daily
                        WHERE date >= date('now', '-60 days')
                          AND date < date('now', '-30 days') {reach_where}""",
                    ch_params,
                ).fetchone()
                impressions_prev = int(reach_prev_tot["imp"] or 0)
                reach_ctr_prev = (
                    round(float(reach_prev_tot["clicks"] or 0) / impressions_prev * 100, 2)
                    if impressions_prev else 0.0
                )
            except sqlite3.OperationalError:
                # Migración v60 pendiente: el dashboard degrada a ceros sin romper.
                pass

            for days_ago in range(7, -1, -1):
                sd = spark_data.get(days_ago, {})
                sparkline_subscribers.append(sd.get("subs", 0))
                sparkline_views.append(sd.get("views", 0))
                sparkline_engagement.append(
                    (eng_data.get(days_ago, 0)) + (shorts_eng_data.get(days_ago, 0))
                )
                sparkline_watch_hours.append(
                    round(sd.get("watch_minutes", 0) / 60.0, 1)
                )

            # Serie de reach: solo los días que tienen datos (más antiguo → más reciente).
            for _r in reversed(reach_spark_rows):
                _imp = int(_r["imp"] or 0)
                _clk = float(_r["clicks"] or 0)
                sparkline_impressions.append(_imp)
                sparkline_ctr.append(round(_clk / _imp * 100, 2) if _imp else 0)

            # ── Helper: build action history from timestamps ──
            def _build_action_history(row_dict: dict) -> list:
                history = []
                if row_dict.get("generation_started_at"):
                    history.append({"action": "Generándose", "date": str(row_dict["generation_started_at"])})
                if row_dict.get("generation_finished_at"):
                    history.append({"action": "Generado", "date": str(row_dict["generation_finished_at"])})
                if row_dict.get("uploaded_at"):
                    history.append({"action": "Subido", "date": str(row_dict["uploaded_at"])})
                if row_dict.get("published_at"):
                    history.append({"action": "Publicado", "date": str(row_dict["published_at"])})
                return history

            # ── Recent videos (last 10), ordered by most recent action ──
            rec_where = "AND v.channel_id = ?" if channel_id else ""
            recent_videos_rows = conn.execute(
                f"""SELECT v.id, v.titulo_final, v.yt_video_id, v.yt_url, v.duracion_seg,
                           v.uploaded_at, v.published_at,
                           v.generation_started_at, v.generation_finished_at,
                           v.status, v.created_at,
                           c.name as channel_name, c.slug as channel_slug
                    FROM videos v
                    JOIN channels c ON v.channel_id = c.id
                    WHERE 1=1 {rec_where}
                    ORDER BY COALESCE(v.published_at, v.uploaded_at,
                                     v.generation_finished_at, v.generation_started_at,
                                     v.created_at) DESC
                    LIMIT 10""",
                ch_params,
            ).fetchall()
            recent_videos = []
            for r in recent_videos_rows:
                d = dict(r)
                d["action_history"] = _build_action_history(d)
                recent_videos.append(d)

            # ── Videos with activity today, ordered by most recent action ──
            today_videos_rows = conn.execute(
                f"""SELECT v.id, v.titulo_final, v.yt_video_id, v.yt_url, v.duracion_seg,
                           v.uploaded_at, v.published_at,
                           v.generation_started_at, v.generation_finished_at,
                           v.status, v.created_at,
                           c.name as channel_name, c.slug as channel_slug
                    FROM videos v
                    JOIN channels c ON v.channel_id = c.id
                    WHERE COALESCE(v.published_at, v.uploaded_at,
                                  v.generation_finished_at, v.generation_started_at,
                                  v.created_at) >= datetime('now', 'localtime', '-1 day')
                      {rec_where}
                    ORDER BY COALESCE(v.published_at, v.uploaded_at,
                                     v.generation_finished_at, v.generation_started_at,
                                     v.created_at) DESC
                    LIMIT 10""",
                ch_params,
            ).fetchall()
            today_videos = []
            for r in today_videos_rows:
                d = dict(r)
                d["action_history"] = _build_action_history(d)
                today_videos.append(d)

            # ── Recent shorts (last 10, all statuses) ──
            recs_where = "AND s.channel_id = ?" if channel_id else ""
            recent_shorts = conn.execute(
                f"""SELECT s.id, s.title, s.youtube_id, s.youtube_url, s.duration, s.published_at,
                           s.status, s.publish_at, s.yt_visibility,
                           c.name as channel_name, c.slug as channel_slug
                    FROM shorts s
                    JOIN channels c ON s.channel_id = c.id
                    WHERE 1=1 {recs_where}
                    ORDER BY COALESCE(s.published_at, s.created_at) DESC
                    LIMIT 10""",
                ch_params,
            ).fetchall()

            # ── Heatmap data: daily views last 30 days per channel ──
            # Replaced per-day × per-channel loop (~120 queries) with single batch query
            heatmap_sql = f"""WITH day_latest AS (
                SELECT vsh.video_id, MAX(vsh.fetched_at) as max_fetched
                FROM video_stats_history vsh
                JOIN videos v ON v.id = vsh.video_id
                WHERE vsh.fetched_at >= datetime('now', '-30 days')
                  AND v.yt_video_id IS NOT NULL
                  {ch_filter.replace('v.channel_id', 'v.channel_id')}
                GROUP BY vsh.video_id, date(vsh.fetched_at)
            )
            SELECT v.channel_id,
                   date(vsh.fetched_at) as day,
                   COALESCE(SUM(vsh.views), 0) as total_views
            FROM day_latest dl
            JOIN video_stats_history vsh ON vsh.video_id = dl.video_id AND vsh.fetched_at = dl.max_fetched
            JOIN videos v ON v.id = vsh.video_id
            GROUP BY v.channel_id, day
            ORDER BY day"""
            heatmap_rows = conn.execute(heatmap_sql, ch_params).fetchall()

            # Build heatmap_data: ensure all 30 days present, even if no data
            heatmap_data = []
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            # Group by day for fast lookup
            day_map: dict = {}
            for row in heatmap_rows:
                d = row["day"]
                if d not in day_map:
                    day_map[d] = {}
                day_map[d][str(row["channel_id"])] = row["total_views"]
            for days_back in range(29, -1, -1):
                target = today - timedelta(days=days_back)
                day_date = target.strftime("%Y-%m-%d")
                per_channel = day_map.get(day_date, {})
                heatmap_data.append({
                    "date": day_date,
                    "total_views": sum(per_channel.values()) if per_channel else 0,
                    "channels": per_channel,
                })

            # ── Streaks: rachas activas ──
            streaks_sql = "SELECT * FROM streaks"
            streaks_params = ()
            if channel_id:
                streaks_sql += " WHERE channel_id = ?"
                streaks_params = (channel_id,)
            streaks = [dict(r) for r in conn.execute(streaks_sql, streaks_params).fetchall()]

            # ── Badges: logros desbloqueados ──
            badges_sql = "SELECT * FROM badges"
            badges_params = ()
            if channel_id:
                badges_sql += " WHERE channel_id = ?"
                badges_params = (channel_id,)
            badges = [dict(r) for r in conn.execute(badges_sql, badges_params).fetchall()]

            # ── Shorts pipeline: today's status counts ──
            # v2: Completed = shorts actually published today (by published_at).
            # Pending/running/cancelled/failed = shorts_planned_slots for today.
            # This avoids the date_key mismatch (planning date ≠ publication date).
            shorts_pipe_where = "AND ch.id = ?" if channel_id else ""
            
            # Completed: count from shorts table by actual publication date
            completed_row = conn.execute(
                f"""SELECT COUNT(*) as cnt FROM shorts s
                    JOIN channels ch ON s.channel_id = ch.id
                    WHERE s.status = 'published'
                      AND DATE(s.published_at) = date('now', 'localtime')
                      AND ch.active = 1 {shorts_pipe_where}""",
                ch_params,
            ).fetchone()
            
            # Pending/running/cancelled/failed: count from shorts_planned_slots
            # (these don't have published_at yet, so date_key is the best filter)
            shorts_pipeline = conn.execute(
                f"""SELECT sps.status, COUNT(*) as count
                    FROM shorts_planned_slots sps
                    JOIN channels ch ON sps.channel_id = ch.id
                    WHERE sps.date_key = date('now', 'localtime')
                      AND ch.active = 1 {shorts_pipe_where}
                    GROUP BY sps.status""",
                ch_params,
            ).fetchall()
            shorts_pipeline_data = {}
            for r in shorts_pipeline:
                shorts_pipeline_data[r["status"]] = r["count"]
            
            # Override 'completed' with actual published count (more accurate than date_key)
            shorts_pipeline_data["completed"] = completed_row["cnt"] if completed_row else 0

        return {
            "global_kpis": {
                "subscribers": {
                    "value": total_subscribers,
                    "delta": _delta_pct(total_subscribers, subscribers_prev),
                },
                "total_views": {
                    "value": total_views,
                    "delta": _delta_pct(total_views, views_prev),
                    "breakdown": {
                        "longform": total_longform_views,
                        "shorts": total_shorts_views,
                    },
                },
                "engagement": {
                    "value": total_engagement_longform + total_engagement_shorts,
                    "delta": _delta_pct(total_engagement_longform + total_engagement_shorts, engagement_prev),
                    "breakdown": {
                        "longform": total_engagement_longform,
                        "shorts": total_engagement_shorts,
                    },
                },
                "total_likes": {
                    "value": total_likes,
                    "delta": None,
                },
                "shorts": {
                    "value": total_shorts_published,
                    "delta": None,
                },
                "in_production": {
                    "value": in_production + ready_count,
                    "generating": in_production,
                    "ready": ready_count,
                },
                "watch_hours": {
                    "value": total_watch_hours,
                    "delta": _delta_pct(total_watch_hours, total_watch_hours_prev),
                },
                # Embudo de alcance (Reporting API reach): impresiones de
                # miniatura 30d y su CTR. Alimentan los signos vitales del panel.
                # `available=false` = aún sin informes del Reporting API (~48 h
                # tras crear el job): el 0 NO es un dato real.
                "impressions": {
                    "value": total_impressions,
                    "delta": _delta_pct(total_impressions, impressions_prev),
                    "available": total_impressions > 0,
                },
                "ctr": {
                    "value": reach_ctr,
                    "delta": _delta_pct(reach_ctr, reach_ctr_prev),
                    "available": total_impressions > 0,
                },
                "reach": {
                    "available": total_impressions > 0,
                    "source": "reporting_api" if total_impressions > 0 else "pending",
                },
                "sparkline_subscribers": sparkline_subscribers,
                "sparkline_views": sparkline_views,
                "sparkline_engagement": sparkline_engagement,
                "sparkline_watch_hours": sparkline_watch_hours,
                "sparkline_impressions": sparkline_impressions,
                "sparkline_ctr": sparkline_ctr,
            },
            "channels": channels_data,
            "pipeline": [dict(r) for r in pipeline],
            "shorts_pipeline": shorts_pipeline_data,
            "upcoming": [dict(r) for r in upcoming],
            "top_videos": [dict(r) for r in top_videos] + [dict(r) for r in top_shorts],
            "recent_videos": recent_videos,
            "recent_shorts": [dict(r) for r in recent_shorts],
            "today_videos": today_videos,
            "ypp_progress": channels_data,
            "revenue_overview": {
                "total_min": round(total_revenue_min, 2),
                "total_max": round(total_revenue_max, 2),
                "avg_cpm_min": round(total_revenue_min / max(total_longform_views, 1) * 1000, 2),
                "avg_cpm_max": round(total_revenue_max / max(total_longform_views, 1) * 1000, 2),
            },
            "heatmap_data": heatmap_data,
            "streaks": streaks,
            "badges": badges,
            "today_actions": self._get_today_actions(conn, channel_id, ch_params),
            # ── SEO / CTR summary (batched — avoids N×2 client requests) ──
            "seo_summary": self._build_seo_summary(conn, channels_data),
            # ── Social networks summary (batched — views brought by each network) ──
            "social_summary": self._build_social_summary(conn, channel_id),
        }

    def _get_today_actions(self, conn, channel_id=None, ch_params=()):
        """Return a unified timeline of actions that occurred today.

        Each action represents a discrete event: video generated, video uploaded,
        video published, short generated, short published. Multiple actions can
        refer to the same entity (e.g. a video generated and uploaded the same day).

        Includes errored generations so operators can still see they were attempted.
        """
        v_where = "AND v.channel_id = ?" if channel_id else ""
        s_where = "AND s.channel_id = ?" if channel_id else ""

        sql = f"""
            -- Videos generated today (any status, including errors)
            SELECT v.id as entity_id, 'video' as entity_type,
                   'generated' as action,
                   v.created_at as action_at,
                   v.titulo_final as title, v.status,
                   c.name as channel_name, c.slug as channel_slug,
                   v.yt_video_id as yt_id
            FROM videos v
            JOIN channels c ON v.channel_id = c.id
            WHERE v.created_at >= datetime('now', 'localtime', '-1 day')
              {v_where.replace('v.channel_id', 'v.channel_id')}

            UNION ALL

            -- Videos uploaded today
            SELECT v.id, 'video',
                   'uploaded',
                   v.uploaded_at,
                   v.titulo_final, v.status,
                   c.name, c.slug,
                   v.yt_video_id
            FROM videos v
            JOIN channels c ON v.channel_id = c.id
            WHERE v.uploaded_at IS NOT NULL
              AND v.uploaded_at >= datetime('now', 'localtime', '-1 day')
              {v_where.replace('v.channel_id', 'v.channel_id')}

            UNION ALL

            -- Videos made public today
            SELECT v.id, 'video',
                   'published',
                   v.published_at,
                   v.titulo_final, v.status,
                   c.name, c.slug,
                   v.yt_video_id
            FROM videos v
            JOIN channels c ON v.channel_id = c.id
            WHERE v.published_at IS NOT NULL
              AND v.published_at >= datetime('now', 'localtime', '-1 day')
              {v_where.replace('v.channel_id', 'v.channel_id')}

            UNION ALL

            -- Shorts generated today
            SELECT s.id, 'short',
                   'generated',
                   s.created_at,
                   s.title, s.status,
                   c.name, c.slug,
                   s.youtube_id
            FROM shorts s
            JOIN channels c ON s.channel_id = c.id
            WHERE s.created_at >= datetime('now', 'localtime', '-1 day')
              {s_where.replace('s.channel_id', 's.channel_id')}

            UNION ALL

            -- Shorts uploaded today (published OR scheduled; published_at = subida)
            SELECT s.id, 'short',
                   CASE WHEN s.status = 'published' THEN 'published'
                        WHEN s.status = 'scheduled' THEN 'scheduled'
                        ELSE 'uploaded' END,
                   s.published_at,
                   s.title, s.status,
                   c.name, c.slug,
                   s.youtube_id
            FROM shorts s
            JOIN channels c ON s.channel_id = c.id
            WHERE s.published_at IS NOT NULL
              AND s.published_at >= datetime('now', 'localtime', '-1 day')
              {s_where.replace('s.channel_id', 's.channel_id')}

            ORDER BY action_at DESC
        """
        rows = conn.execute(sql, ch_params * 5).fetchall()
        return [dict(r) for r in rows]

    def _build_seo_summary(self, conn, channels_data: list[dict]) -> dict:
        """Build a lightweight SEO+CTR summary for all channels in the dashboard.

        v50: la fuente es `video_stats_history` (el snapshot fiable que escribe
        el bulk analytics en CADA recolección) + el ledger `stats_collection_runs`
        para cobertura real por canal. Antes se leía solo de
        `video_analytics_detailed` (escrito únicamente en modo deep) → el
        dashboard mostraba ceros aunque los datos existieran.

        Returns dict mapping channel_id → { seo_score, avg_ctr_30d,
        avg_retention_30d, total_impressions_30d, avg_view_duration_30d,
        ctr_video_count, retention_video_count, analytics_status,
        last_collection_at }.
        """
        if not channels_data:
            return {}

        channel_ids = [ch["id"] for ch in channels_data]
        placeholders = ",".join("?" * len(channel_ids))

        # ── Latest snapshot per video, within the last 30 days ──
        agg_rows = conn.execute(
            f"""SELECT v.channel_id,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN vsh.impressions > 0 THEN 1 ELSE 0 END) AS imp_cnt,
                       COALESCE(SUM(vsh.impressions), 0) AS total_imp,
                       ROUND(AVG(CASE WHEN vsh.impressions > 0 THEN vsh.ctr END), 2) AS avg_ctr,
                       ROUND(AVG(CASE WHEN vsh.retention_pct > 0 THEN vsh.retention_pct END), 2) AS avg_ret,
                       ROUND(AVG(CASE WHEN vsh.average_view_duration > 0 THEN vsh.average_view_duration END), 2) AS avg_avd,
                       MAX(vsh.fetched_at) AS last_fetch
                FROM video_stats_history vsh
                JOIN videos v ON v.id = vsh.video_id
                WHERE v.channel_id IN ({placeholders})
                  AND v.yt_video_id IS NOT NULL
                  AND vsh.id IN (
                      SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                      WHERE vsh2.video_id = vsh.video_id
                        AND vsh2.fetched_at >= datetime('now', '-30 days')
                  )
                GROUP BY v.channel_id""",
            channel_ids,
        ).fetchall()
        agg_map = {r["channel_id"]: dict(r) for r in agg_rows}

        # ── v60: embudo de alcance real (Reporting API reach) ──
        # Es la fuente fiable de impresiones orgánicas + CTR (la Analytics API no
        # las expone). Si hay datos de embudo, mandan sobre el snapshot.
        reach_map: dict[int, dict] = {}
        try:
            reach_rows = conn.execute(
                f"""SELECT channel_id,
                           COALESCE(SUM(impressions), 0) AS total_imp,
                           COALESCE(SUM(impressions * impressions_ctr / 100.0), 0) AS clicks,
                           ROUND(AVG(CASE WHEN retention_pct > 0 THEN retention_pct END), 2) AS avg_ret,
                           COUNT(DISTINCT CASE WHEN impressions > 0 THEN yt_video_id END) AS imp_videos,
                           MAX(fetched_at) AS last_fetch
                    FROM video_reach_daily
                    WHERE channel_id IN ({placeholders})
                      AND date >= date('now', '-30 days')
                    GROUP BY channel_id""",
                channel_ids,
            ).fetchall()
            reach_map = {r["channel_id"]: dict(r) for r in reach_rows}
        except sqlite3.OperationalError:
            reach_map = {}

        # ── Coverage: latest collection run per channel ──
        cov_rows = conn.execute(
            f"""SELECT s1.channel_id, s1.status, s1.created_at
                FROM stats_collection_runs s1
                JOIN (
                    SELECT channel_id, MAX(created_at) AS max_ts
                    FROM stats_collection_runs
                    WHERE channel_id IN ({placeholders})
                    GROUP BY channel_id
                ) s2 ON s2.channel_id = s1.channel_id AND s2.max_ts = s1.created_at""",
            channel_ids,
        ).fetchall()
        cov_map = {r["channel_id"]: dict(r) for r in cov_rows}

        # ── Build summary per channel ──
        result = {}
        for ch in channels_data:
            ch_id = ch["id"]
            agg = agg_map.get(ch_id, {})
            cov = cov_map.get(ch_id, {})
            reach = reach_map.get(ch_id, {})
            has_data = bool(agg.get("cnt"))
            reach_imp = int(reach.get("total_imp") or 0)

            if reach_imp > 0:
                # Embudo real: impresiones + CTR + retención del Reporting API.
                avg_ctr_30d = round(float(reach.get("clicks") or 0) / reach_imp * 100, 2)
                avg_ret_30d = reach.get("avg_ret") or 0
                total_imp_30d = reach_imp
                imp_video_count = int(reach.get("imp_videos") or 0)
                has_data = True
            else:
                avg_ctr_30d = agg.get("avg_ctr") if has_data else 0
                avg_ret_30d = agg.get("avg_ret") if has_data else 0
                total_imp_30d = int(agg.get("total_imp") or 0) if has_data else 0
                imp_video_count = int(agg.get("imp_cnt") or 0) if has_data else 0

            result[ch_id] = {
                "channel_id": ch_id,
                "channel_name": ch.get("name", ""),
                "channel_slug": ch.get("slug", ""),
                "avg_ctr_30d": avg_ctr_30d,
                "avg_retention_30d": avg_ret_30d,
                "avg_view_duration_30d": agg.get("avg_avd") if has_data else 0,
                "total_impressions_30d": total_imp_30d,
                "impression_video_count": imp_video_count,
                "ctr_video_count": imp_video_count,
                "retention_video_count": int(agg.get("cnt") or 0) if has_data else 0,
                "analytics_status": cov.get("status", "no_data"),
                "last_collection_at": str(cov.get("created_at", "")) if cov else "",
                "has_analytics_data": has_data,
                # Embudo de alcance: false hasta que el Reporting API publique
                # informes (~48 h tras crear el job). Evita leer 0 como dato real.
                "has_reach_data": reach_imp > 0,
                "reach_status": "reporting_api" if reach_imp > 0 else "pending",
                # Origen del embudo (auditoría): reporting_api vs snapshot
                "reach_source": "reporting_api" if reach_imp > 0 else "snapshot",
            }
        return result

    def _build_social_summary(self, conn, channel_id: int = None) -> dict:
        """Aggregate per-channel × per-platform social stats + global totals.

        Single batched query on ``platform_videos`` (Rumble, Dailymotion,
        Facebook, Bluesky, Mastodon). Returns:
          {
            "per_channel": {channel_id: {platform: {...}, "totals": {...}}},
            "by_platform": {platform: {published, views, likes, comments, reposts}},
            "totals": {published, views, likes, comments, reposts},
            "views_share": {platform: pct},   # % of total social views per platform
            "top_platform": "rumble" | None,
          }
        """
        where = "WHERE status = 'published'"
        params: tuple = ()
        if channel_id:
            where = "WHERE status = 'published' AND channel_id = ?"
            params = (channel_id,)

        rows = conn.execute(
            f"""SELECT channel_id, platform,
                       COUNT(*) as published,
                       COALESCE(SUM(views), 0) as views,
                       COALESCE(SUM(likes), 0) as likes,
                       COALESCE(SUM(comments), 0) as comments,
                       COALESCE(SUM(reposts), 0) as reposts
                FROM platform_videos
                {where}
                GROUP BY channel_id, platform
                ORDER BY channel_id, platform""",
            params,
        ).fetchall()

        per_channel: dict = {}
        by_platform: dict = {}
        totals = {"published": 0, "views": 0, "likes": 0, "comments": 0, "reposts": 0}

        for r in rows:
            row = dict(r)
            ch_id = row["channel_id"]
            platform = row["platform"]
            entry = {
                "published": row["published"],
                "views": row["views"],
                "likes": row["likes"],
                "comments": row["comments"],
                "reposts": row["reposts"],
            }
            per_channel.setdefault(ch_id, {})[platform] = entry
            ch_totals = per_channel.setdefault(ch_id, {}).setdefault("totals", {})
            for k in entry:
                ch_totals[k] = ch_totals.get(k, 0) + entry[k]

            bp = by_platform.setdefault(
                platform, {"published": 0, "views": 0, "likes": 0, "comments": 0, "reposts": 0}
            )
            for k in entry:
                bp[k] += entry[k]
            for k in totals:
                totals[k] += entry[k]

        views_share = {}
        total_views = totals["views"] or 0
        for platform, bp in by_platform.items():
            views_share[platform] = round((bp["views"] / total_views * 100), 1) if total_views else 0

        top_platform = max(by_platform, key=lambda p: by_platform[p]["views"]) if by_platform else None

        return {
            "per_channel": per_channel,
            "by_platform": by_platform,
            "totals": totals,
            "views_share": views_share,
            "top_platform": top_platform,
        }

    # ── Channel Templates ─────────────────────────────────────

    def get_channel_templates(self, channel_id: int) -> list[dict]:
        """Get all templates for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_templates WHERE channel_id = ?", (channel_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_channel_template(self, channel_id: int, segment_type: str) -> Optional[dict]:
        """Get a specific template for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_templates WHERE channel_id = ? AND segment_type = ?",
                (channel_id, segment_type)
            ).fetchone()
            return dict(row) if row else None

    # ── Planning Slots ──────────────────────────────────────────
    
    def create_planned_slot(self, channel_id: int, date_key: str, scheduled_at: str,
                            target_upload_at: str = None, slot_position: int = 0,
                            source_mode: str = "original",
                            target_public_at: str = None,
                            upload_window_start: int = 9,
                            upload_window_end: int = 11) -> int:
        """Create a planned slot. Returns slot id.

        Idempotente ante colisión con ``uq_active_planned_public_target``
        (mismo ``(channel_id, target_public_at)`` con un slot pending/running):
        en vez de propagar ``IntegrityError`` (que disparaba una alerta crítica
        ``error_autotube_recovery_planner`` por un evento transitorio), devuelve
        el id del slot activo ya existente. Si no se encuentra (carrera), -1.
        """
        with self._connect() as conn:
            try:
                cursor = conn.execute(
                    """INSERT INTO planned_slots (channel_id, date_key, scheduled_at,
                       target_upload_at, target_public_at, upload_window_start, upload_window_end,
                       slot_position, source_mode)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (channel_id, date_key, scheduled_at, target_upload_at,
                     target_public_at, upload_window_start, upload_window_end,
                     slot_position, source_mode),
                )
                conn.commit()
                return cursor.lastrowid
            except sqlite3.IntegrityError:
                if target_public_at is None:
                    raise
                row = conn.execute(
                    """SELECT id FROM planned_slots
                       WHERE channel_id = ? AND target_public_at = ?
                         AND status IN ('pending', 'running')
                       ORDER BY id LIMIT 1""",
                    (channel_id, target_public_at),
                ).fetchone()
                return int(row[0]) if row else -1
    
    def create_planned_slots_batch(self, slots: list[dict]) -> int:
        """Insert multiple slots. Collisions with active targets are skipped.

        ``uq_active_planned_public_target`` prohíbe dos slots activos con el mismo
        ``(channel_id, target_public_at)``. Un slot 'running' o un plan
        concurrente puede ocupar el target: se salta esa fila en vez de abortar
        todo el batch (que dejaba 0 slots y rompía el horizonte/replan).
        """
        count = 0
        skipped = 0
        with self._connect() as conn:
            for s in slots:
                try:
                    conn.execute(
                        """INSERT INTO planned_slots (channel_id, date_key, scheduled_at,
                           target_upload_at, target_public_at, upload_window_start, upload_window_end,
                           slot_position, source_mode, franja_dup_index)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (s["channel_id"], s["date_key"], s["scheduled_at"],
                         s.get("target_upload_at"), s.get("target_public_at"),
                         s.get("upload_window_start", 9), s.get("upload_window_end", 11),
                         s.get("slot_position", 0),
                         s.get("source_mode", "original"),
                         int(s.get("franja_dup_index", 0) or 0)),
                    )
                    count += 1
                except sqlite3.IntegrityError:
                    skipped += 1
                    continue
            conn.commit()
        if skipped:
            logger.info(
                "create_planned_slots_batch: %d slot(s) skipped (target activo ya ocupado)",
                skipped,
            )
        return count

    def claim_planned_slot(self, slot_id: int, claimant: str) -> bool:
        """Atomically transition one pending slot to running.

        Selection and claim are intentionally separate: callers may rank
        candidates in Python, but only this conditional UPDATE owns the slot.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """UPDATE planned_slots SET status='running', claimed_by=?,
                   claimed_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'""",
                (claimant, slot_id),
            ).rowcount
            conn.commit()
        return updated == 1
    
    def get_planned_slots(self, date_key: str = None, channel_id: int = None,
                          status: str = None) -> list[dict]:
        """Get planned slots with optional filters."""
        q = """SELECT ps.*, c.name as channel_name, c.slug as channel_slug
               FROM planned_slots ps
               JOIN channels c ON ps.channel_id = c.id
               WHERE 1=1"""
        params = []
        if date_key:
            q += " AND ps.date_key = ?"; params.append(date_key)
        if channel_id:
            q += " AND ps.channel_id = ?"; params.append(channel_id)
        if status:
            q += " AND ps.status = ?"; params.append(status)
        q += " ORDER BY ps.scheduled_at ASC"
        with self._connect() as conn:
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]
    
    def get_planned_slot_for_video(self, video_id: int) -> dict | None:
        """Get the planned_slot linked to a video via generation_jobs."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT ps.* FROM planned_slots ps
                   JOIN generation_jobs gj ON ps.job_id = gj.id
                   WHERE gj.video_id = ?
                   ORDER BY ps.id DESC LIMIT 1""",
                (video_id,),
            ).fetchone()
        return dict(row) if row else None
    
    def get_planned_slots_week(self, start_date: str, end_date: str,
                                channel_id: int = None) -> list[dict]:
        """Get planned slots for a date range."""
        q = """SELECT ps.*, c.name as channel_name, c.slug as channel_slug
               FROM planned_slots ps
               JOIN channels c ON ps.channel_id = c.id
               WHERE ps.date_key >= ? AND ps.date_key <= ?"""
        params = [start_date, end_date]
        if channel_id:
            q += " AND ps.channel_id = ?"; params.append(channel_id)
        q += " ORDER BY ps.date_key, ps.scheduled_at ASC"
        with self._connect() as conn:
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]
    
    # ── Dispatch backoff helpers (v12) ────────────────────────────────────
    
    @staticmethod
    def _is_slot_in_cooldown(slot: dict) -> bool:
        """Check if a pending slot is in cooldown after a failed dispatch attempt.
        
        Returns True if the slot should be skipped (too recent failure).
        Exponential backoff: attempt 1 → 5min, 2 → 15min, 3+ → 60min.
        Slots with 3+ failed_attempts and no successful retry are considered
        poisoned and will be cancelled by _cancel_stale_slots().
        """
        failed = slot.get("failed_attempts", 0) or 0
        if failed <= 0:
            return False
        last = slot.get("last_failed_at")
        if not last:
            return False
        try:
            from datetime import datetime, timedelta
            last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            # Exponential backoff: attempt 1 → 5min, 2 → 15min, 3+ → 60min
            _COOLDOWNS = [5, 15, 60]
            idx = min(failed - 1, len(_COOLDOWNS) - 1)
            cooldown_min = _COOLDOWNS[max(0, idx)]
            if datetime.now(tz=last_dt.tzinfo) - last_dt < timedelta(minutes=cooldown_min):
                return True
        except (ValueError, TypeError):
            pass
        return False
    
    # Adjust import to make helper usable as module-level, but it's a staticmethod
    # so it also works via ExtendedDatabase._is_slot_in_cooldown().
    
    def get_next_pending_slot(self) -> dict | None:
        """Get the next pending slot that is due (scheduled_at <= now), 
        ordered by scheduled_at. Returns None if none.
        
        Skips slots in dispatch cooldown (recently failed with exponential backoff).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT ps.*, c.name as channel_name, c.slug as channel_slug
                   FROM planned_slots ps
                   JOIN channels c ON ps.channel_id = c.id
                   WHERE ps.status = 'pending'
                      AND ps.scheduled_at <= datetime('now')
                    ORDER BY ps.scheduled_at ASC LIMIT 20"""
            ).fetchall()
        for row in rows:
            slot = dict(row)
            if not self._is_slot_in_cooldown(slot):
                return slot
        return None
    
    def get_next_available_slot(self, max_future_hours: int = 36) -> dict | None:
        """Get the first pending slot whose target_public_at is within
        max_future_hours from now. Supports pull-forward dispatch.
        
        Unlike get_next_pending_slot(), this does NOT require scheduled_at <= now,
        allowing generation to start early when the worker is idle.
        
        ORDERING: Past-due slots (scheduled_at <= now) come first, sorted by
        target_public_at ASC (earliest upload date = most urgent). Pull-forward
        slots (future scheduled_at within lead window) come after, also sorted
        by target_public_at ASC. This ensures the video that should have been
        published earliest gets generated first.
        
        IMPORTANT: excludes slots where date_key is in the past (yesterday or
        earlier). Past-date slots have missed their upload window entirely and
        should be cancelled, not dispatched.
        
        Skips slots in dispatch cooldown (v12 backoff).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT ps.*, c.name as channel_name, c.slug as channel_slug
                   FROM planned_slots ps
                   JOIN channels c ON ps.channel_id = c.id
                   WHERE ps.status = 'pending'
                       AND ps.date_key >= date('now', 'localtime')
                      AND (
                          -- Due slot: scheduled_at has passed
                          ps.scheduled_at <= datetime('now')
                          OR
                          -- Pull-forward: target upload is within the lead window
                          (ps.target_public_at IS NOT NULL
                           AND ps.target_public_at <= datetime('now', ? || ' hours'))
                      )
                   ORDER BY
                      CASE WHEN ps.scheduled_at <= datetime('now') THEN 0 ELSE 1 END,
                      COALESCE(ps.target_public_at, ps.target_upload_at) ASC
                   LIMIT 20""",
                (f"+{max_future_hours}",),
            ).fetchall()
        for row in rows:
            slot = dict(row)
            if not self._is_slot_in_cooldown(slot):
                return slot
        return None
    
    def get_priority_slot_candidates(self, max_future_hours: int = 36,
                                     limit: int = 20) -> list[dict]:
        """Get pending slots due or within pull-forward window, for priority scoring.
        
        Returns ALL matching slots (not just one) so the dispatcher can score
        them and pick the best one. Includes channel slug and extra metadata.
        
        ORDERED by target_public_at ASC so the scorer can prioritize by date urgency.
        
        Skips slots in dispatch cooldown (v12 backoff).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT ps.*, c.name as channel_name, c.slug as channel_slug,
                          c.config_json
                   FROM planned_slots ps
                   JOIN channels c ON ps.channel_id = c.id
                   WHERE ps.status = 'pending'
                      AND ps.date_key >= date('now', 'localtime')
                      AND (
                          ps.scheduled_at <= datetime('now')
                          OR
                          (ps.target_public_at IS NOT NULL
                           AND ps.target_public_at <= datetime('now', ? || ' hours'))
                      )
                    ORDER BY
                      CASE WHEN ps.scheduled_at <= datetime('now') THEN 0 ELSE 1 END,
                      COALESCE(ps.target_public_at, ps.target_upload_at) ASC
                    LIMIT ?""",
                (f"+{max_future_hours}", limit),
            ).fetchall()
        candidates = [dict(r) for r in rows]
        # Filter out slots in cooldown
        return [s for s in candidates if not self._is_slot_in_cooldown(s)]

    def get_continuous_generation_candidates(self, limit: int = 20) -> list[dict]:
        """Pending slots in GENERATION order with NO time window (continuous factory).

        Fábrica continua (Fase 1): el siguiente video que debe publicarse antes
        (target_public_at ASC) se genera primero, sin importar lo lejos que esté
        su publicación. A diferencia de get_priority_slot_candidates, NO limita a
        la ventana de pull-forward: genera por delante para llenar la cola
        (awaiting_upload) mientras la válvula de publicación la drena.

        Skips slots in dispatch cooldown (v12 backoff).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT ps.*, c.name as channel_name, c.slug as channel_slug,
                          c.config_json
                   FROM planned_slots ps
                   JOIN channels c ON ps.channel_id = c.id
                   WHERE ps.status = 'pending'
                     AND ps.date_key >= date('now', 'localtime')
                   ORDER BY COALESCE(ps.target_public_at, ps.target_upload_at) ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        candidates = [dict(r) for r in rows]
        # Filter out slots in cooldown
        return [s for s in candidates if not self._is_slot_in_cooldown(s)]
    
    def count_videos_generated_today(self, channel_id: int) -> int:
        """Count videos generated, uploading, or uploaded today for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM videos
                   WHERE channel_id = ?
                     AND date(created_at) = date('now', 'localtime')
                     AND status IN ('generating', 'awaiting_upload', 'uploading',
                                    'uploaded', 'uploaded_private', 'published')""",
                (channel_id,),
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_completed_videos_for_date(self, channel_id: int, date_key: str) -> int:
        """Count long-form videos published/uploaded for a specific date_key.
        
        Used by shorts scheduler to determine how many clip slots to create
        (2 clips per long-form video published yesterday).
        
        Counts by actual upload/publish date (v.uploaded_at), NOT by planning
        date (planned_slots.date_key), because videos are often completed on a
        different day than they were planned.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM videos v
                   WHERE v.channel_id = ? AND date(v.uploaded_at) = ?
                   AND v.status IN ('uploaded', 'published', 'uploaded_private')""",
                (channel_id, date_key),
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_awaiting_upload(self, channel_id: int) -> int:
        """Count videos in awaiting_upload status for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM videos WHERE channel_id=? AND status='awaiting_upload'",
                (channel_id,),
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_slots_by_status(self, date_key: str, status: str) -> int:
        """Count slots by status for a specific date."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM planned_slots WHERE date_key = ? AND status = ?",
                (date_key, status),
            ).fetchone()
        return row["cnt"] if row else 0
    
    def get_channel_slots_today(self, channel_id: int, date_key: str) -> list[dict]:
        """Get all slots (any status) for a channel on a specific date."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM planned_slots
                   WHERE channel_id = ? AND date_key = ?
                   ORDER BY scheduled_at ASC""",
                (channel_id, date_key),
            ).fetchall()
        return [dict(r) for r in rows]
    
    def update_slot_status(self, slot_id: int, status: str,
                           job_id: int = None, video_id: int = None) -> bool:
        """Update a planned slot's status and optionally link job/video."""
        fields = ["status = ?"]
        values = [status]
        if job_id is not None:
            fields.append("job_id = ?"); values.append(job_id)
        if video_id is not None:
            fields.append("video_id = ?"); values.append(video_id)
        values.append(slot_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE planned_slots SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
        return True
    
    def update_slot_source_mode(self, slot_id: int, source_mode: str) -> bool:
        """Update a planned slot's source_mode ('original' or 'viral')."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE planned_slots SET source_mode = ? WHERE id = ?",
                (source_mode, slot_id),
            )
            conn.commit()
        return True

    def increment_slot_failed_attempts(self, slot_id: int) -> int:
        """Record a failed dispatch attempt on a slot and return new attempt count.
        
        Increments failed_attempts, sets last_failed_at to now, and resets
        job_id to NULL (so the next dispatch creates a fresh job).
        
        Returns the new failed_attempts count.
        """
        with self._connect() as conn:
            conn.execute(
                """UPDATE planned_slots 
                   SET failed_attempts = COALESCE(failed_attempts, 0) + 1,
                       last_failed_at = datetime('now', 'localtime'),
                       job_id = NULL
                   WHERE id = ?""",
                (slot_id,),
            )
            conn.commit()
            row = conn.execute(
                "SELECT failed_attempts FROM planned_slots WHERE id = ?", (slot_id,)
            ).fetchone()
            return (row["failed_attempts"] or 0) if row else 0

    def record_slot_dispatch_failure(self, job_id: int) -> str | None:
        """Record a failed dispatch on the slot linked to this job.
        
        Finds the slot by job_id, increments failed_attempts, sets last_failed_at.
        If failed_attempts >= 3, cancels the slot permanently.
        Otherwise resets to 'pending' so it can be retried after cooldown.
        
        Returns: 'cancelled' if slot was cancelled (permanent), 
                 'cooldown' if reset to pending with backoff,
                 None if no slot found for this job.
        """
        with self._connect() as conn:
            # Find the slot linked to this job
            slot_row = conn.execute(
                "SELECT id, failed_attempts FROM planned_slots WHERE job_id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
            if not slot_row:
                return None
            slot_id = slot_row["id"]
            prev_failed = slot_row["failed_attempts"] or 0
            new_failed = prev_failed + 1

            # Exponential backoff: attempt 1→5min, 2→15min, 3+→cancel
            if new_failed >= 4:  # 4th+ attempt = permanently cancel
                conn.execute(
                    "UPDATE planned_slots SET status = 'cancelled', job_id = NULL, "
                    "failed_attempts = ?, last_failed_at = datetime('now', 'localtime') "
                    "WHERE id = ?",
                    (new_failed, slot_id),
                )
                conn.commit()
                return 'cancelled'
            else:
                # Reset to pending with backoff info
                conn.execute(
                    "UPDATE planned_slots SET status = 'pending', job_id = NULL, "
                    "failed_attempts = ?, last_failed_at = datetime('now', 'localtime') "
                    "WHERE id = ?",
                    (new_failed, slot_id),
                )
                conn.commit()
                return 'cooldown'

    def cancel_slots(self, slot_ids: list[int]) -> int:
        """Cancel multiple planned slots. Returns count."""
        if not slot_ids:
            return 0
        placeholders = ",".join(["?" for _ in slot_ids])
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE planned_slots SET status = 'cancelled' WHERE id IN ({placeholders})",
                slot_ids,
            )
            conn.commit()
            return cursor.rowcount
    
    def prune_old_slots(self, before_date: str = None) -> dict:
        """Delete cancelled/skipped slots from before the given date (default: yesterday).
        
        Also prunes today's cancelled/skipped slots if the count exceeds the noise
        threshold (>50), which indicates replan churn rather than genuine cancellations.
        
        Returns a dict with counts of deleted rows from each table.
        Only prunes slots with status cancelled or skipped — never touches
        pending, running, or completed slots.
        """
        import logging
        from datetime import date as _dt, timedelta as _td
        logger = logging.getLogger("autotube.prune")
        
        if before_date is None:
            before_date = (_dt.today() - _td(days=1)).isoformat()
        
        result = {"planned_slots_deleted": 0, "shorts_planned_slots_deleted": 0,
                   "today_noise_cleared": 0, "today_shorts_noise_cleared": 0}
        
        MAX_TODAY_CANCELLED = 50  # Above this threshold, today's cancelled are replan noise
        
        with self._connect() as conn:
            # ── Prune planned_slots from old dates ──
            cursor = conn.execute(
                """DELETE FROM planned_slots
                    WHERE status IN ('cancelled', 'skipped')
                      AND date_key < ?""",
                (before_date,),
            )
            result["planned_slots_deleted"] = cursor.rowcount
            
            # ── Safety valve: prune today's excessive cancelled planned_slots ──
            today = _dt.today().isoformat()
            today_count = conn.execute(
                "SELECT COUNT(*) FROM planned_slots WHERE status IN ('cancelled','skipped') AND date_key = ?",
                (today,),
            ).fetchone()[0]
            
            if today_count > MAX_TODAY_CANCELLED:
                cursor_today = conn.execute(
                    """DELETE FROM planned_slots
                        WHERE status IN ('cancelled', 'skipped')
                          AND date_key = ?""",
                    (today,),
                )
                result["today_noise_cleared"] = cursor_today.rowcount
                logger.warning(
                    "Cleared %d excessive cancelled slots from today (threshold: %d)",
                    cursor_today.rowcount, MAX_TODAY_CANCELLED,
                )
            
            # ── Prune shorts_planned_slots ──
            try:
                cursor2 = conn.execute(
                    """DELETE FROM shorts_planned_slots
                        WHERE status IN ('cancelled', 'skipped', 'failed')
                          AND date_key < ?""",
                    (before_date,),
                )
                result["shorts_planned_slots_deleted"] = cursor2.rowcount
                
                # Safety valve for shorts too
                today_shorts = conn.execute(
                    "SELECT COUNT(*) FROM shorts_planned_slots WHERE status IN ('cancelled','skipped','failed') AND date_key = ?",
                    (today,),
                ).fetchone()[0]
                if today_shorts > MAX_TODAY_CANCELLED:
                    cursor_st = conn.execute(
                        """DELETE FROM shorts_planned_slots
                            WHERE status IN ('cancelled', 'skipped', 'failed')
                              AND date_key = ?""",
                        (today,),
                    )
                    result["today_shorts_noise_cleared"] = cursor_st.rowcount
            except Exception:
                pass  # Table may not exist
            
            conn.commit()
        
        total_deleted = result["planned_slots_deleted"] + result["today_noise_cleared"] + result["shorts_planned_slots_deleted"] + result["today_shorts_noise_cleared"]
        if total_deleted:
            logger.info(
                "Slot prune: %d planned-old + %d planned-today + %d shorts-old + %d shorts-today deleted",
                result["planned_slots_deleted"], result["today_noise_cleared"],
                result["shorts_planned_slots_deleted"], result["today_shorts_noise_cleared"],
            )
        
        return result
    
    def get_channel_planning_config(self, channel_id: int) -> dict:
        """Extract planning-related fields from channel config_json."""
        ch = self.get_channel(channel_id)
        if not ch:
            return {}
        try:
            config = json.loads(ch.get("config_json", "{}"))
        except (json.JSONDecodeError, TypeError):
            config = {}
        # Defaults universales para planificación viral: si el canal no los
        # define en config_json, la UI y el motor DEBEN coincidir (antes la UI
        # mostraba 0 y el planner usaba 1). Ver config/defaults.py.
        try:
            from config import defaults as _plan_defaults
            _viral_per_day_def = int(getattr(_plan_defaults, "VIRAL_PER_DAY", 1))
            _viral_boost_def = float(getattr(_plan_defaults, "VIRAL_DAY_BOOST_WEIGHT", 0.8))
        except Exception:
            _viral_per_day_def, _viral_boost_def = 1, 0.8
        # None/vacío → default; un 0 explícito se respeta. Datos inválidos → default.
        _raw_vpd = config.get("viral_per_day")
        try:
            _viral_per_day = _viral_per_day_def if _raw_vpd is None else max(0, int(_raw_vpd))
        except (TypeError, ValueError):
            _viral_per_day = _viral_per_day_def
        _raw_boost = config.get("viral_day_boost_weight")
        try:
            _viral_boost = _viral_boost_def if _raw_boost is None else max(0.0, min(1.0, float(_raw_boost)))
        except (TypeError, ValueError):
            _viral_boost = _viral_boost_def
        return {
            "channel_id": channel_id,
            "channel_name": ch.get("name", ""),
            "slug": ch.get("slug", ""),
            "videos_per_day": config.get("videos_per_day", 1),
            "public_videos_per_day": config.get("public_videos_per_day", config.get("videos_per_day", 1)),
            "upload_capacity_per_day": config.get("upload_capacity_per_day", config.get("videos_per_day", 1)),
            "planning_enabled": config.get("planning_enabled", True),
            # ── Generación long-form/día (ago 2026): desacoplado de subida/
            # publicación. La generación no consume cuota; >1 encola backlog que
            # la válvula (1/día) drena. None → fallback legacy (1/día).
            "longform_generation_per_day": config.get(
                "longform_generation_per_day",
                config.get("LONGFORM_GENERATION_PER_DAY"),
            ),
            # ── Scheduled publishing config ──
            "publish_mode": config.get("PUBLISH_MODE", "immediate"),
            "publish_target_hour": config.get("PUBLISH_TARGET_HOUR"),
            "publish_jitter_min": config.get("PUBLISH_JITTER_MIN", 20),
            "publish_warmup_min": config.get("PUBLISH_WARMUP_MIN", 120),
            "publish_timezone": config.get("PUBLISH_TIMEZONE", "Europe/Madrid"),
            "seo_primary_keyword": config.get("SEO_PRIMARY_KEYWORD", ""),
            "seo_secondary_keywords": config.get("SEO_SECONDARY_KEYWORDS", []),
            # ── Alternate pattern (e.g. [2, 3] → alternates 2/3 daily) ──
            "alternate_pattern": config.get("alternate_pattern"),
            "alternate_offset": config.get("alternate_offset", 0),
            # ── Source mode distribution (videos_per_day = total, viral_per_day = how many viral) ──
            "viral_per_day": _viral_per_day,
            # ── Random daily boost weights (v9.1) ──
            "videos_day_boost_weight": config.get("videos_day_boost_weight", 0.7),
            "viral_day_boost_weight": _viral_boost,
            # ── 3-phase pipeline config (v9) ──
            "upload_window_start": config.get("UPLOAD_WINDOW_START", 9),
            "upload_window_end": config.get("UPLOAD_WINDOW_END", 11),
            "generation_lead_hours": config.get("GENERATION_LEAD_HOURS", 36),
            # ── Multi-window upload (v11) ──
            "upload_windows": config.get("UPLOAD_WINDOWS", [
                {"start": config.get("UPLOAD_WINDOW_START", 9),
                 "end": config.get("UPLOAD_WINDOW_END", 11)}
            ]),
            "publish_window_spread_min": config.get("PUBLISH_WINDOW_SPREAD_MIN",
                                                     config.get("PUBLISH_JITTER_MIN", 20)),
        }
    
    _UNSET = object()  # sentinel to distinguish "not passed" from "explicitly clear"

    def update_channel_planning_config(self, channel_id: int,
                                        videos_per_day: int = None,
                                        planning_enabled: bool = None,
                                        alternate_pattern: list = _UNSET,
                                        alternate_offset: int = None,
                                        viral_per_day: int = None,
                                        upload_window_start: int = None,
                                        upload_window_end: int = None,
                                        generation_lead_hours: int = None,
                                        upload_windows: list = None,
                                        publish_window_spread_min: int = None,
                                        videos_day_boost_weight: float = None,
                                         viral_day_boost_weight: float = None,
                                         longform_generation_per_day: int = None,
                                         public_videos_per_day: int = None,
                                         upload_capacity_per_day: int = None) -> bool:
        """Update planning fields in channel config_json.

        Pass alternate_pattern=None (the Python value) to explicitly clear it.
        Omit the parameter (leaving it at sentinel _UNSET) to leave untouched.
        """
        ch = self.get_channel(channel_id)
        if not ch:
            return False
        try:
            config = json.loads(ch.get("config_json", "{}"))
        except (json.JSONDecodeError, TypeError):
            config = {}
        if videos_per_day is not None:
            config["videos_per_day"] = max(0, min(10, videos_per_day))
        if public_videos_per_day is not None:
            config["public_videos_per_day"] = max(0, min(10, public_videos_per_day))
        if upload_capacity_per_day is not None:
            config["upload_capacity_per_day"] = max(0, min(20, upload_capacity_per_day))
        if longform_generation_per_day is not None:
            config["longform_generation_per_day"] = max(0, min(10, longform_generation_per_day))
        if planning_enabled is not None:
            config["planning_enabled"] = planning_enabled
        if alternate_pattern is not self._UNSET:
            config["alternate_pattern"] = alternate_pattern  # None → cleared
        if alternate_offset is not None:
            config["alternate_offset"] = alternate_offset
        if viral_per_day is not None:
            # Clamp solo al rango admisible (0-10). El planner acota en lectura
            # con min(viral_per_day, total_slots_del_dia) en _build_source_mode_sequence.
            # NO se ata a videos_per_day (campo legacy ya no es el total real).
            config["viral_per_day"] = max(0, min(10, viral_per_day))
        if upload_window_start is not None:
            config["UPLOAD_WINDOW_START"] = max(0, min(23, upload_window_start))
        if upload_window_end is not None:
            config["UPLOAD_WINDOW_END"] = max(0, min(23, upload_window_end))
        if generation_lead_hours is not None:
            config["GENERATION_LEAD_HOURS"] = max(1, min(72, generation_lead_hours))
        if upload_windows is not None:
            # Validate structure
            valid = []
            for w in upload_windows:
                if isinstance(w, dict) and "start" in w and "end" in w:
                    valid.append({"start": max(0, min(23, int(w["start"]))),
                                  "end": max(0, min(23, int(w["end"])))})
            config["UPLOAD_WINDOWS"] = valid if valid else [{"start": 9, "end": 11}]
        if publish_window_spread_min is not None:
            config["PUBLISH_WINDOW_SPREAD_MIN"] = max(10, min(180, publish_window_spread_min))
        if videos_day_boost_weight is not None:
            config["videos_day_boost_weight"] = round(max(0.0, min(1.0, videos_day_boost_weight)), 2)
        if viral_day_boost_weight is not None:
            config["viral_day_boost_weight"] = round(max(0.0, min(1.0, viral_day_boost_weight)), 2)
        return self.update_channel(channel_id, config=config)
    
    def get_active_job(self) -> dict | None:
        """Check if any generation job is currently running or queued. Returns it or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE status IN ('running','queued') LIMIT 1"
            ).fetchone()
        return dict(row) if row else None
    
    def get_active_shorts_job(self) -> dict | None:
        """Check if any short generation job is running/queued. Returns it or None.
        
        Distinct from get_active_job() which blocks on ANY job. Shorts can run
        concurrently with long-form videos (2-column model: 1 video + 1 short).
        
        DEPRECATED for dispatch gating: use get_active_shorts_job_for_channel()
        instead to allow per-channel parallelism. Still used by monitoring/UI.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE status IN ('running','queued') "
                "AND action IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short') LIMIT 1"
            ).fetchone()
        return dict(row) if row else None
    
    def get_active_shorts_job_for_channel(self, channel_id: int) -> dict | None:
        """Check if a short job is active for a SPECIFIC channel.
        
        Per-channel gating allows different channels to generate shorts in parallel,
        since each channel has its own API keys, TTS resources, and render pipeline.
        Only blocks the SAME channel to prevent double-dispatch and resource collision.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT gj.* FROM generation_jobs gj "
                "JOIN shorts_planned_slots sps ON sps.job_id = gj.id "
                "WHERE gj.status IN ('running','queued') "
                "AND gj.action IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short') "
                "AND sps.channel_id = ? LIMIT 1",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None
    
    def get_active_job_for_channel(self, channel_id: int) -> dict | None:
        """Check if a generation job is active for a specific channel. Returns it or None.
        
        This replaces the global get_active_job() guard with a per-channel check,
        allowing parallel generation across different channels while preventing
        concurrent Kokoro TTS for the same channel.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE channel_id = ? AND status IN ('running','queued') LIMIT 1",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None
    
    def get_running_job_for_channel(self, channel_id: int) -> dict | None:
        """Check if a generation job is RUNNING for a specific channel.
        
        Unlike get_active_job_for_channel, this only checks 'running' status,
        NOT 'queued'. Used by the queue consumer so a queued marathon job
        does not block itself from being dispatched.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs WHERE channel_id = ? AND status = 'running' LIMIT 1",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None
    
    def count_active_jobs(self) -> int:
        """Count ALL generation jobs currently running or queued.
        
        Counts every job type (long-form, shorts, clips, uploads, reassemble).
        Used for global checks: startup recovery, viral slot cancellation,
        system stabilization, and progress monitoring.
        
        Counts both 'running' AND 'queued' to close the TOCTOU race window:
        a job created by process_planned_slots() may briefly be 'queued'
        before the async task sets it to 'running'. If another dispatcher
        checks during that window, it must see the pending job.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status IN ('running', 'queued')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_active_longform_jobs(self) -> int:
        """Count long-form generation jobs currently running or queued.
        
        Excludes shorts (native, clip) and upload_only jobs. Used by the
        2-column dispatch model: up to 1 long-form + 1 short can run
        concurrently without interfering with each other.
        
        Counts both 'running' AND 'queued' to close the TOCTOU race window.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status IN ('running', 'queued') "
                "AND action NOT IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short', 'upload_only')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_running_longform_jobs(self) -> int:
        """Count long-form generation jobs currently running only (not queued).
        
        Used by the queue consumer to decide whether to dispatch a new job.
        Must exclude 'queued' so that a marathon job enqueued via the
        normal FIFO dispatch does not block itself.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status = 'running' "
                "AND action NOT IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short', 'upload_only')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_render_phase_jobs(self) -> int:
        """Count long-form generation jobs currently in the render phase.
        
        The render phase (pipeline_phase='render') is the most RAM-intensive
        part of generation. Phase pipelining allows ONE job in render while
        another job runs prep phases (scrape→script→TTS→media).
        
        Returns count of running long-form jobs with pipeline_phase='render'.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status IN ('running', 'queued') "
                "AND pipeline_phase = 'render' "
                "AND action NOT IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short', 'upload_only')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_media_phase_longform_jobs(self) -> int:
        """Count running long-form jobs in a CPU-heavy media phase.

        The ``images``/``media`` phase runs local Stable Diffusion on CPU
        (~5-8 min/image when Pollinations is walled) and peaks every core; a
        short render dispatched concurrently times out under that contention
        (oct 2026). This signal complements ``count_render_phase_jobs`` (RAM)
        and the ffmpeg-process counter (which misses pure-Python local SD).
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status = 'running' "
                "AND phase IN ('images', 'media') "
                "AND action NOT IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short', 'upload_only')"
            ).fetchone()
        return row["cnt"] if row else 0

    def count_active_upload_jobs(self) -> int:
        """Count upload_only jobs currently running or queued."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status IN ('running', 'queued') "
                "AND action = 'upload_only'"
            ).fetchone()
        return row["cnt"] if row else 0

    def count_active_shorts_jobs(self) -> int:
        """Count short-generation jobs (native/clip/standalone) running or queued.

        Mirrors ``count_active_longform_jobs`` for the shorts side of the
        2-column dispatch model. Shorts are excluded from the long-form
        concurrency guard, so they need their own counter (e.g. for spawn
        guards and monitoring). Standalone/native/clip only — NOT upload_only.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM generation_jobs "
                "WHERE status IN ('running', 'queued') "
                "AND action IN ('generate_native_short', 'generate_clip_short', "
                "'generate_standalone_short')"
            ).fetchone()
        return row["cnt"] if row else 0

    def count_today_uploads(self) -> int:
        """Count uploads to YouTube today: long-form + shorts.

        Fase 0.2 (ago 2026): red de seguridad global. Cuenta
        - long-form: videos con yt_video_id subidos hoy
        - shorts:    shorts con youtube_id publicados hoy
        Ambos usan videos.insert (1600 unidades de cuota) — se contabilizan juntos.

        El día natural es **Madrid** (invariante sep 2026). Antes se comparaba
        ``date(uploaded_at)`` (UTC) contra ``date('now','localtime')`` (Madrid),
        lo que descuadraba las subidas de la franja 00:00-02:00 Madrid (p. ej.
        una subida a las 00:21 Madrid = 22:21 UTC del día anterior no contaba).
        Ahora se usan los bounds UTC-naive de ``madrid_day_range()``.
        """
        from api.time_utils import madrid_day_range
        day_start, day_end = madrid_day_range()
        with self._connect() as conn:
            long_n = conn.execute(
                "SELECT COUNT(*) FROM videos "
                "WHERE yt_video_id IS NOT NULL AND yt_video_id != '' "
                "AND uploaded_at IS NOT NULL "
                "AND substr(replace(uploaded_at, 'T', ' '), 1, 19) >= ? "
                "AND substr(replace(uploaded_at, 'T', ' '), 1, 19) < ?",
                (day_start, day_end),
            ).fetchone()[0]
            short_n = conn.execute(
                "SELECT COUNT(*) FROM shorts "
                "WHERE youtube_id IS NOT NULL AND youtube_id != '' "
                "AND published_at IS NOT NULL "
                "AND substr(replace(published_at, 'T', ' '), 1, 19) >= ? "
                "AND substr(replace(published_at, 'T', ' '), 1, 19) < ?",
                (day_start, day_end),
            ).fetchone()[0]
        return (long_n or 0) + (short_n or 0)
    
    def count_past_due_slots(self) -> int:
        """Count pending planned_slots whose scheduled_at is in the past.
        
        Used by the scheduler loop to determine catch-up mode and adaptive
        sleep interval.  More past-due slots = faster tick = faster recovery.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM planned_slots "
                "WHERE status = 'pending' "
                "AND scheduled_at <= datetime('now')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def count_past_due_shorts_slots(self) -> int:
        """Count pending shorts_planned_slots whose scheduled_at is in the past.
        
        Mirrors count_past_due_slots() but for the shorts queue. The scheduler
        loop uses the combined past-due count (long-form + shorts) to determine
        adaptive sleep interval. Without this, a shorts-only backlog would be
        ignored and the dispatch tick would stay at the default 5 minutes,
        dispatching at most 12 shorts/hour instead of accelerating for catch-up.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM shorts_planned_slots "
                "WHERE status = 'pending' "
                "AND scheduled_at <= datetime('now')"
            ).fetchone()
        return row["cnt"] if row else 0
    
    def get_active_upload_job_for_channel(self, channel_id: int) -> dict | None:
        """Check if a channel already has an active upload_only job."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM generation_jobs "
                "WHERE status IN ('running', 'queued') "
                "AND action = 'upload_only' "
                "AND channel_id = ? LIMIT 1",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else None
    
    # ── Cross-process TTS lock for Kokoro ────────────────────────
    
    def acquire_tts_lock(self, channel_id: int, job_id: int) -> bool:
        """Acquire the TTS lock for a channel. Returns True if acquired, False if already locked.
        
        This prevents two subprocess workers from running Kokoro TTS simultaneously
        for the same channel, which would cause RTF degradation and timeouts.
        Uses a DB table with UNIQUE constraint as a cross-process mutex.

        Before acquiring, cleans up any stale locks (>30 min old) to prevent
        permanent lock leaks after process crashes.
        """
        try:
            with self._connect() as conn:
                # Clean up stale locks (>30 minutes old) before attempting acquire
                conn.execute(
                    "DELETE FROM channel_tts_lock "
                    "WHERE locked_at < datetime('now', '-30 minutes')"
                )
                conn.commit()
                conn.execute(
                    "INSERT INTO channel_tts_lock (channel_id, job_id, locked_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                    (channel_id, job_id),
                )
                conn.commit()
            return True
        except Exception:
            return False
    
    def release_tts_lock(self, channel_id: int, job_id: int) -> None:
        """Release the TTS lock for a channel."""
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM channel_tts_lock WHERE channel_id = ? AND job_id = ?",
                    (channel_id, job_id),
                )
                conn.commit()
        except Exception:
            pass
    
    def is_tts_locked(self, channel_id: int) -> bool:
        """Check if the TTS lock is held for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM channel_tts_lock WHERE channel_id = ? LIMIT 1",
                (channel_id,),
            ).fetchone()
        return row is not None

    # ── Media file locks (v11: cross-job file deletion prevention) ──

    def lock_media_files(self, job_id: int, file_paths: list) -> int:
        """Register locks on media files for a job. Idempotent via UNIQUE constraint.
        Returns the number of files locked.

        Paths are normalized to project-root-relative form BEFORE storing so that
        ``_preflight_cleanup`` (which iterates ``output/*`` as absolute Paths) can
        match them. Antes se guardaban tal cual y, si llegaban absolutas, el
        preflight nunca las reconocía → borraba el media de otros jobs en curso
        (black-screen renders, oct 2026).
        """
        if not file_paths:
            return 0
        locked = 0
        try:
            with self._connect() as conn:
                for fp in file_paths:
                    try:
                        conn.execute(
                            "INSERT OR IGNORE INTO media_file_locks (job_id, file_path) VALUES (?, ?)",
                            (job_id, _rel_media_path(fp)),
                        )
                        locked += 1
                    except Exception:
                        pass
                conn.commit()
        except Exception:
            pass
        return locked

    def get_oldest_active_job_start_epoch(self) -> float | None:
        """Epoch (UTC) de inicio del job running/queued más antiguo, o None.

        Usado por el preflight para no borrar clips de un job que lleva horas en
        la fase de media (cuyos locks aún no existen): se preserva todo lo escrito
        desde que arrancó el job activo más antiguo.
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT MIN(created_at) FROM generation_jobs "
                    "WHERE status IN ('running', 'queued')"
                ).fetchone()
            if not row or not row[0]:
                return None
            from datetime import datetime, timezone
            raw = str(row[0]).replace("Z", "+00:00")
            try:
                dt = datetime.fromisoformat(raw)
            except ValueError:
                dt = datetime.strptime(str(row[0])[:19], "%Y-%m-%d %H:%M:%S")
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    def unlock_media_files(self, job_id: int) -> int:
        """Release all media file locks for a job. Returns count of released locks."""
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM media_file_locks WHERE job_id = ?",
                    (job_id,),
                )
                conn.commit()
                return cur.rowcount
        except Exception:
            return 0

    def get_locked_file_paths(self) -> set:
        """Get all file paths locked by currently active jobs (running/queued).

        Devuelve rutas normalizadas (relativas al proyecto) para que el preflight
        las compare en el mismo espacio, incluso si alguna fila fue escrita con
        ruta absoluta antes del fix de oct 2026.
        """
        try:
            with self._connect() as conn:
                rows = conn.execute("""
                    SELECT DISTINCT ml.file_path
                    FROM media_file_locks ml
                    JOIN generation_jobs gj ON ml.job_id = gj.id
                    WHERE gj.status IN ('running', 'queued')
                """).fetchall()
                return {_rel_media_path(row[0]) for row in rows} if rows else set()
        except Exception:
            return set()

    def get_error_video_media_paths(self, max_age_hours: int = 48) -> set:
        """Collect media asset paths referenced by recent error-state videos.

        Used by the preflight cleanup to avoid deleting clips (output/video_clips)
        that a failed video will still need if it is reassembled. Without this,
        a video that failed assembly has no running/queued job (thus no
        media_file_locks), so the next worker's preflight deletes its clips and
        the reassembly aborts on the placeholder-ratio gate.
        """
        import json as _json
        paths: set = set()
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT id, checkpoint_data
                       FROM videos
                       WHERE status = 'error'
                         AND created_at > datetime('now', ?)
                       ORDER BY id DESC
                       LIMIT 100""",
                    (f'-{max_age_hours} hours',),
                ).fetchall()
            for row in rows:
                cp_raw = row["checkpoint_data"] or "{}"
                try:
                    cp = _json.loads(cp_raw) if isinstance(cp_raw, str) else (cp_raw or {})
                except (ValueError, TypeError):
                    continue
                media = cp.get("media") or {}
                for a in media.get("assets", []) or []:
                    p = a.get("path")
                    if p:
                        paths.add(_rel_media_path(str(p)))
        except Exception:
            pass
        return paths

    def cleanup_stale_locks(self) -> int:
        """Delete locks for jobs that have finished (completed/failed/cancelled).
        Returns number of locks cleaned."""
        try:
            with self._connect() as conn:
                cur = conn.execute("""
                    DELETE FROM media_file_locks
                    WHERE job_id NOT IN (
                        SELECT id FROM generation_jobs WHERE status IN ('running', 'queued')
                    )
                """)
                conn.commit()
                return cur.rowcount
        except Exception:
            return 0

    def upsert_channel_template(self, channel_id: int, segment_type: str,
                                 video_path: str, image_path: str = None,
                                 config_json: str = None) -> int:
        """Insert or update a channel template. Returns template id."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM channel_templates WHERE channel_id = ? AND segment_type = ?",
                (channel_id, segment_type)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE channel_templates SET video_path=?, image_path=?, config_json=?, generated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (video_path, image_path, config_json, existing["id"])
                )
                return existing["id"]
            else:
                cursor = conn.execute(
                    "INSERT INTO channel_templates (channel_id, segment_type, video_path, image_path, config_json) VALUES (?,?,?,?,?)",
                    (channel_id, segment_type, video_path, image_path, config_json)
                )
                return cursor.lastrowid
    
    # ── Shorts ────────────────────────────────────────────────

    def get_shorts(
        self, channel_id: int = None, status: str = None,
        type_filter: str = None, limit: int = 50, offset: int = 0
    ) -> list[dict]:
        """List shorts with optional filters."""
        with self._connect() as conn:
            q = """SELECT s.*, c.slug as channel_slug, c.name as channel_name,
                   v.titulo_final as source_title
                   FROM shorts s
                   JOIN channels c ON s.channel_id = c.id
                   LEFT JOIN videos v ON s.source_video_id = v.id
                   WHERE 1=1"""
            params = []
            if channel_id is not None:
                q += " AND s.channel_id = ?"; params.append(channel_id)
            if status:
                q += " AND s.status = ?"; params.append(status)
            if type_filter:
                q += " AND s.type = ?"; params.append(type_filter)
            q += " ORDER BY s.created_at DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_short(self, short_id: int) -> Optional[dict]:
        """Get a single short by ID."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT s.*, c.slug as channel_slug, c.name as channel_name,
                   v.titulo_final as source_title
                   FROM shorts s
                   JOIN channels c ON s.channel_id = c.id
                   LEFT JOIN videos v ON s.source_video_id = v.id
                   WHERE s.id = ?""",
                (short_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_clips_for_video(self, video_id: int) -> list[dict]:
        """Get all clip shorts for a source video."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM shorts WHERE source_video_id = ? AND type = 'clip' ORDER BY ranking",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_today_pending_shorts(self, channel_id: int = None) -> list[dict]:
        """Get all shorts scheduled for publication today."""
        from datetime import date
        today = date.today().isoformat()
        with self._connect() as conn:
            q = """SELECT s.*, c.slug as channel_slug, c.name as channel_name
                   FROM shorts s
                   JOIN channels c ON s.channel_id = c.id
                   WHERE s.scheduled_date = ? AND s.status = 'pending'"""
            params = [today]
            if channel_id is not None:
                q += " AND s.channel_id = ?"; params.append(channel_id)
            q += " ORDER BY s.ranking ASC"
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_recent_short_topics(self, channel_id: int, limit: int = 15) -> list[str]:
        """Get recently published native short topics for a channel.

        Returns a de-duplicated list of topic strings ordered most-recent-first.
        Used to avoid repeating themes across successive native shorts.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT topic FROM shorts
                   WHERE channel_id = ? AND type = 'native' AND topic IS NOT NULL AND topic != ''
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (channel_id, limit),
            ).fetchall()
        return [r["topic"] for r in rows]

    # ── consumed_topics: shared anti-repetition registry (long-form + shorts) ──

    def _topic_dedup_disabled(self) -> bool:
        """Kill-switch de emergencia vía system_state."""
        try:
            return (self.get_system_state("topic_dedup_disabled") or "").lower() == "true"
        except Exception:
            return False

    def mark_topic_consumed(self, channel_id: int, label: str, source: str,
                            ref_id: int | None = None) -> bool:
        """Registra una temática como consumida (idempotente).

        Returns True si se insertó una fila nueva, False si ya existía o el
        label no tenía tokens significativos.
        """
        from pipeline.topic_dedup import (
            normalize_topic, topic_tokens, tokens_to_json,
        )
        label = (label or "").strip()
        if not channel_id or not label:
            return False
        norm = normalize_topic(label)
        toks = topic_tokens(label)
        if not norm or not toks:
            return False
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO consumed_topics
                       (channel_id, topic_label, topic_norm, tokens_json, source, ref_id)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (channel_id, label[:300], norm, tokens_to_json(toks),
                     (source or "unknown")[:40], ref_id),
                )
                conn.commit()
                return cur.rowcount > 0
        except Exception as exc:
            logger.warning("mark_topic_consumed failed (ch=%s): %s", channel_id, exc)
            return False

    def get_consumed_topics(self, channel_id: int, limit: int | None = None) -> list[dict]:
        """Devuelve las temáticas consumidas de un canal (más recientes primero)."""
        try:
            with self._connect() as conn:
                q = ("SELECT id, topic_label, topic_norm, tokens_json, source, "
                     "ref_id, created_at FROM consumed_topics WHERE channel_id = ? "
                     "ORDER BY created_at DESC")
                params: list = [channel_id]
                if limit is not None:
                    q += " LIMIT ?"
                    params.append(limit)
                rows = conn.execute(q, params).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            logger.warning("get_consumed_topics failed (ch=%s): %s", channel_id, exc)
            return []

    def save_topic_demand_candidates(self, channel_id: int,
                                     candidates: list[dict],
                                     source: str = "autocomplete") -> int:
        """Persiste candidatos de demanda de búsqueda (Fase 2). Devuelve nº filas.

        Fail-open: cualquier error se registra y devuelve 0.
        """
        if not channel_id or not candidates:
            return 0
        inserted = 0
        try:
            with self._connect() as conn:
                existing_cols = {
                    row[1] for row in conn.execute(
                        "PRAGMA table_info('topic_demand_candidates')"
                    )
                }
                has_cluster = "experiment_cluster_id" in existing_cols
                for c in candidates:
                    if not isinstance(c, dict):
                        continue
                    q = " ".join(str(c.get("query") or "").split())
                    if not q:
                        continue
                    q_stored = q[:300]
                    # Idempotente por (channel_id, query): si ya existe una
                    # fila (nueva, usada o rechazada) no se reinserta como
                    # 'new', lo que resucitaría temas ya consumidos/rechazados
                    # en cada pasada de seeding.
                    exists = conn.execute(
                        """SELECT 1 FROM topic_demand_candidates
                           WHERE channel_id = ? AND LOWER(query) = LOWER(?)
                           LIMIT 1""",
                        (channel_id, q_stored),
                    ).fetchone()
                    if exists:
                        continue
                    if has_cluster:
                        conn.execute(
                            """INSERT INTO topic_demand_candidates
                               (channel_id, query, source, demand_score, status,
                                experiment_cluster_id)
                               VALUES (?, ?, ?, ?, 'new', ?)""",
                            (channel_id, q_stored,
                             str(c.get("source") or source)[:40],
                             float(c.get("demand_score") or 0.0),
                             str(c.get("experiment_cluster_id") or "")[:120]),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO topic_demand_candidates
                               (channel_id, query, source, demand_score, status)
                               VALUES (?, ?, ?, ?, 'new')""",
                            (channel_id, q_stored,
                             str(c.get("source") or source)[:40],
                             float(c.get("demand_score") or 0.0)),
                        )
                    inserted += 1
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("save_topic_demand_candidates failed (ch=%s): %s",
                           channel_id, exc)
        return inserted

    def get_recent_topic_demand_candidates(self, channel_id: int,
                                           limit: int = 20,
                                           min_score: float = 0.0,
                                           exclude_statuses: tuple | list | None = None
                                           ) -> list[dict]:
        """Candidatos de demanda de un canal (mayor demanda primero).

        ``exclude_statuses`` opcional permite pedir solo candidatos vivos
        (p. ej. excluir ``used`` y ``rejected``) sin que éstos consuman el
        ``LIMIT`` antes de filtrar en Python.
        """
        try:
            with self._connect() as conn:
                existing_cols = {
                    row[1] for row in conn.execute(
                        "PRAGMA table_info('topic_demand_candidates')"
                    )
                }
                has_cluster = "experiment_cluster_id" in existing_cols
                cluster_sel = (
                    "experiment_cluster_id" if has_cluster else "'' AS experiment_cluster_id"
                )
                where = "channel_id = ? AND demand_score >= ?"
                params: list = [channel_id, float(min_score)]
                excluded = [str(s).strip().lower() for s in (exclude_statuses or []) if str(s).strip()]
                if excluded:
                    placeholders = ",".join("?" for _ in excluded)
                    where += f" AND LOWER(COALESCE(status, 'new')) NOT IN ({placeholders})"
                    params.extend(excluded)
                params.append(int(limit))
                rows = conn.execute(
                    f"""SELECT id, query, source, demand_score, status, created_at,
                               {cluster_sel}
                        FROM topic_demand_candidates
                        WHERE {where}
                        ORDER BY demand_score DESC, created_at DESC
                        LIMIT ?""",
                    tuple(params),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_recent_topic_demand_candidates failed (ch=%s): %s",
                           channel_id, exc)
            return []

    def count_topic_demand_candidates(self, channel_id: int) -> int:
        """Nº total de candidatos de demanda persistidos para un canal."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM topic_demand_candidates "
                    "WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
            return int(row["n"]) if row else 0
        except Exception:  # noqa: BLE001
            return 0

    def mark_topic_demand_used(self, channel_id: int, query: str) -> int:
        """Marca como 'used' el candidato de demanda que originó el tema elegido."""
        if not query:
            return 0
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE topic_demand_candidates SET status='used' "
                    "WHERE channel_id=? AND LOWER(query)=LOWER(?) AND status!='used'",
                    (channel_id, str(query)[:300]),
                )
                conn.commit()
                return cur.rowcount
        except Exception as exc:  # noqa: BLE001
            logger.debug("mark_topic_demand_used failed: %s", exc)
            return 0

    def mark_topic_demand_rejected(self, channel_id: int, query: str) -> int:
        """Marca como 'rejected' un candidato de demanda descartado.

        Se usa para rechazos deterministas (seguridad de contenido, nicho
        semántico): el candidato no debe volver a ofrecerse al canal.
        Idempotente y con scope por canal.
        """
        if not query:
            return 0
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE topic_demand_candidates SET status='rejected' "
                    "WHERE channel_id=? AND LOWER(query)=LOWER(?) "
                    "AND LOWER(COALESCE(status,'new')) NOT IN ('used','rejected')",
                    (channel_id, str(query)[:300]),
                )
                conn.commit()
                return cur.rowcount
        except Exception as exc:  # noqa: BLE001
            logger.debug("mark_topic_demand_rejected failed: %s", exc)
            return 0

    def get_suppressed_topic_demand_queries(self, channel_id: int) -> list[str]:
        """Queries de demanda ya consumidas o rechazadas para un canal."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT query FROM topic_demand_candidates
                       WHERE channel_id = ? AND LOWER(COALESCE(status,'new'))
                             IN ('used','rejected')""",
                    (channel_id,),
                ).fetchall()
            return [str(r["query"]) for r in rows if r["query"]]
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_suppressed_topic_demand_queries failed: %s", exc)
            return []

    def record_selection_provenance(
        self, *, channel_id: int, entity_type: str = "script",
        entity_id: int | None = None, route: str = "", topic: str = "",
        demand_query: str = "", source: str = "", demand_score: float = 0.0,
        niche_fit: float = 0.0, novelty_ok: bool = True, reason: str = "",
        signals_json: str = "", editorial_label: str = "", pilot_group: str = "",
    ) -> bool:
        """Registra por qué se eligió un tema (F3, trazabilidad auditable).

        Fase 4: además del motivo, guarda el desglose de señales del ranking
        (``signals_json``), la etiqueta editorial y el grupo piloto/control.
        """
        try:
            with self._connect() as conn:
                conn.execute(
                    """INSERT INTO content_selection_provenance
                         (entity_type, entity_id, channel_id, route, topic,
                          demand_query, source, demand_score, niche_fit,
                          novelty_ok, reason, signals_json, editorial_label,
                          pilot_group)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entity_type, entity_id, channel_id, (route or "")[:40],
                     (topic or "")[:300], (demand_query or "")[:200],
                     (source or "")[:60], float(demand_score or 0),
                     float(niche_fit or 0), 1 if novelty_ok else 0,
                     (reason or "")[:500], (signals_json or "")[:2000],
                     (editorial_label or "")[:80], (pilot_group or "")[:20]),
                )
                conn.commit()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("record_selection_provenance failed: %s", exc)
            return False

    def get_recent_selection_signals(self, channel_id: int,
                                     limit: int = 20) -> list[dict]:
        """Recent provenance rows (signals_json) for pillar-usage tracking."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT signals_json FROM content_selection_provenance
                       WHERE channel_id = ?
                       ORDER BY id DESC LIMIT ?""",
                    (channel_id, int(limit)),
                ).fetchall()
            return [{"signals_json": r[0]} for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_recent_selection_signals failed: %s", exc)
            return []

    def get_recent_topic_titles(self, channel_id: int, limit: int = 20) -> list[str]:
        """Títulos de los últimos vídeos del canal (novedad/diversidad, F4).

        Incluye borradores recientes: lo que no debe repetirse es el TEMA ya
        elegido, no solo lo publicado. Fail-open: ``[]`` ante cualquier error.
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT titulo_final FROM videos
                        WHERE channel_id = ? AND titulo_final IS NOT NULL
                          AND TRIM(titulo_final) != ''
                        ORDER BY id DESC LIMIT ?""",
                    (channel_id, int(limit)),
                ).fetchall()
            return [str(r[0]) for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_recent_topic_titles failed: %s", exc)
            return []

    def get_recent_selection_provenance(self, channel_id: int,
                                        limit: int = 50) -> list[dict]:
        """Procedencia de las últimas selecciones de un canal (F3)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM content_selection_provenance WHERE channel_id=? "
                    "ORDER BY id DESC LIMIT ?",
                    (channel_id, int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_recent_selection_provenance failed: %s", exc)
            return []

    # ── P01: media selection provenance ──────────────────────

    _MSD_COLUMNS = (
        "video_id", "channel_id", "scene_idx", "block_idx", "parent_scene_idx",
        "media_request_id", "origin", "narration_fragment", "selector_version", "status",
        "threshold", "final_score", "rejection_reason", "fallback_used",
        "fallback_reason", "scene_spec_json", "queries_json", "providers_json",
        "candidates_json", "rejected_json", "winner_json", "winner_provider",
        "winner_url", "candidate_count", "download_attempts_json", "timing_ms",
        "cost_json",
    )

    def insert_media_selection_decisions(
        self, video_id: int, records: list[dict]
    ) -> int:
        """Persist P01 selection decisions for one video (idempotent per call)."""
        if not records:
            return 0
        columns = self._MSD_COLUMNS
        placeholders = ",".join("?" for _ in columns)
        sql = (
            f"INSERT INTO media_selection_decisions ({','.join(columns)}) "
            f"VALUES ({placeholders})"
        )
        inserted = 0
        try:
            with self._connect() as conn:
                for record in records:
                    values = []
                    for column in columns:
                        if column == "video_id":
                            values.append(video_id)
                        else:
                            values.append(record.get(column))
                    conn.execute(sql, values)
                    inserted += 1
                conn.commit()
        except Exception as exc:  # fail-open: provenance must never block render
            logger.warning("insert_media_selection_decisions failed: %s", exc)
        return inserted

    def get_media_selection_decisions(self, video_id: int) -> list[dict]:
        """Return every P01 media-selection decision recorded for a video."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM media_selection_decisions "
                    "WHERE video_id = ? ORDER BY scene_idx, id",
                    (video_id,),
                ).fetchall()
            return [dict(row) for row in rows]
        except Exception as exc:
            logger.debug("get_media_selection_decisions failed: %s", exc)
            return []

    def get_consumed_topic_signatures(self, channel_id: int) -> list[tuple[str, set]]:
        """Lista ``(label, tokens)`` para chequeos de similitud."""
        from pipeline.topic_dedup import tokens_from_json
        return [
            (row["topic_label"], tokens_from_json(row.get("tokens_json")))
            for row in self.get_consumed_topics(channel_id)
        ]

    def get_consumed_topic_labels(self, channel_id: int, limit: int = 60) -> list[str]:
        """Etiquetas de temas consumidos (long+short), más recientes primero.

        Se usa para avisar al LLM de TODO lo ya tratado por el canal, no solo
        de los últimos 15 shorts.
        """
        return [r["topic_label"] for r in self.get_consumed_topics(channel_id, limit=limit)]

    def is_topic_consumed(self, channel_id: int, label: str, config=None
                          ) -> tuple[bool, str | None]:
        """¿Esta temática ya fue consumida en el canal?

        Respeta el flag de canal ``TOPIC_DEDUP_ENABLED`` y el kill-switch
        ``system_state['topic_dedup_disabled']``.
        """
        from pipeline.topic_dedup import (
            get_dedup_settings, topic_tokens, is_topic_duplicate,
        )
        enabled, threshold, min_shared = get_dedup_settings(config)
        if not enabled or self._topic_dedup_disabled():
            return False, None
        tokens = topic_tokens(label or "")
        if not tokens:
            return False, None
        return is_topic_duplicate(
            tokens, self.get_consumed_topic_signatures(channel_id),
            threshold=threshold, min_shared=min_shared,
        )

    def filter_consumed_topics(self, channel_id: int, labels: list[str], config=None
                               ) -> dict:
        """Filtra una lista de etiquetas contra el registro.

        Carga las firmas una sola vez. Returns:
            ``{"kept": [...], "rejected": [(label, matched_label), ...]}``
        """
        from pipeline.topic_dedup import (
            get_dedup_settings, topic_tokens, find_best_duplicate,
        )
        enabled, threshold, min_shared = get_dedup_settings(config)
        if not enabled or self._topic_dedup_disabled():
            return {"kept": list(labels), "rejected": []}
        signatures = self.get_consumed_topic_signatures(channel_id)
        kept: list[str] = []
        rejected: list[tuple[str, str]] = []
        for label in labels:
            tokens = topic_tokens(label or "")
            matched, _sim = find_best_duplicate(
                tokens, signatures, threshold=threshold, min_shared=min_shared,
            )
            if matched:
                rejected.append((label, matched))
            else:
                kept.append(label)
        return {"kept": kept, "rejected": rejected}

    def get_consumed_topic_signatures_all_channels(
        self, exclude_channel_id: int | None = None
    ) -> list[dict]:
        """Firmas de temas consumidos de TODOS los canales (veto cruzado).

        Evita que canal3 y canal4 (u otros) publiquen el mismo tema con títulos
        distintos, patrón que refuerza la señal de "contenido repetitivo".
        """
        try:
            with self._connect() as conn:
                if exclude_channel_id:
                    rows = conn.execute(
                        "SELECT channel_id, topic_label, tokens_json "
                        "FROM consumed_topics WHERE channel_id != ?",
                        (exclude_channel_id,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT channel_id, topic_label, tokens_json "
                        "FROM consumed_topics"
                    ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            logger.warning("get_consumed_topic_signatures_all_channels failed: %s", exc)
            return []

    def _dedup_entries(self, channel_id: int, cross_channel: bool) -> list:
        """Entradas contra las que comparar (canal propio ± resto de canales)."""
        entries: list = self.get_consumed_topics(channel_id)
        if cross_channel:
            entries = entries + self.get_consumed_topic_signatures_all_channels(
                exclude_channel_id=channel_id
            )
        return entries

    def is_topic_consumed_semantic(self, channel_id: int, label: str, config=None,
                                   cross_channel: bool = False
                                   ) -> tuple[bool, str | None]:
        """Dedup por tokens + embeddings (T1.1) con veto cruzado opcional (T1.2).

        Respeta ``TOPIC_DEDUP_ENABLED``, ``TOPIC_DEDUP_SEMANTIC_ENABLED``,
        ``TOPIC_CROSS_CHANNEL_DEDUP_ENABLED`` y el kill-switch
        ``system_state['topic_dedup_disabled']``.
        """
        from pipeline.topic_dedup import get_dedup_settings
        from pipeline.topic_semantic import detect_duplicate, get_semantic_settings

        enabled, threshold, min_shared = get_dedup_settings(config)
        if not enabled or self._topic_dedup_disabled():
            return False, None
        label = (label or "").strip()
        if not label:
            return False, None
        use_cross = cross_channel and bool(
            getattr(config, "TOPIC_CROSS_CHANNEL_DEDUP_ENABLED", True)
        ) if config is not None else cross_channel
        entries = self._dedup_entries(channel_id, use_cross)
        sem_enabled, sem_threshold = get_semantic_settings(config)
        is_dup, matched, _method = detect_duplicate(
            label, entries,
            token_threshold=threshold, min_shared=min_shared,
            semantic_threshold=sem_threshold, use_semantic=sem_enabled,
        )
        return is_dup, matched

    def filter_consumed_topics_semantic(self, channel_id: int, labels: list[str],
                                        config=None, cross_channel: bool = False
                                        ) -> dict:
        """Filtra una lista de etiquetas con dedup semántico + veto cruzado."""
        from pipeline.topic_dedup import get_dedup_settings
        from pipeline.topic_semantic import detect_duplicate, get_semantic_settings

        enabled, threshold, min_shared = get_dedup_settings(config)
        if not enabled or self._topic_dedup_disabled():
            return {"kept": list(labels), "rejected": []}
        use_cross = cross_channel and bool(
            getattr(config, "TOPIC_CROSS_CHANNEL_DEDUP_ENABLED", True)
        ) if config is not None else cross_channel
        entries = self._dedup_entries(channel_id, use_cross)
        sem_enabled, sem_threshold = get_semantic_settings(config)
        kept: list[str] = []
        rejected: list[tuple[str, str]] = []
        for label in labels:
            is_dup, matched, _method = detect_duplicate(
                label or "", entries,
                token_threshold=threshold, min_shared=min_shared,
                semantic_threshold=sem_threshold, use_semantic=sem_enabled,
            )
            if is_dup and matched:
                rejected.append((label, matched))
            else:
                kept.append(label)
        return {"kept": kept, "rejected": rejected}

    def backfill_consumed_topics(self, channel_id: int | None = None) -> int:
        """Siembra el registro con long-forms y shorts nativos ya existentes.

        Idempotente (INSERT OR IGNORE). Guarda un flag por canal en
        ``system_state`` para no repetir el barrido en cada arranque.
        Returns el nº de temas insertados.
        """
        inserted = 0
        try:
            with self._connect() as conn:
                if channel_id is None:
                    rows = conn.execute("SELECT id FROM channels").fetchall()
                    channel_ids = [r["id"] for r in rows]
                else:
                    channel_ids = [channel_id]

            for ch_id in channel_ids:
                flag_key = f"consumed_topics_backfill_v1_{ch_id}"
                if self.get_system_state(flag_key) == "true":
                    continue

                # Long-forms: título final publicado.
                try:
                    with self._connect() as conn:
                        vids = conn.execute(
                            """SELECT id, COALESCE(titulo_final, '') AS label
                               FROM videos
                               WHERE canal = (SELECT slug FROM channels WHERE id = ?)
                                 AND titulo_final IS NOT NULL AND titulo_final != ''""",
                            (ch_id,),
                        ).fetchall()
                except Exception:
                    vids = []

                for v in vids:
                    if self.mark_topic_consumed(ch_id, v["label"], "longform", v["id"]):
                        inserted += 1

                # Shorts nativos/standalone (NO clips: derivan del long-form).
                try:
                    with self._connect() as conn:
                        shorts = conn.execute(
                            """SELECT id, COALESCE(NULLIF(topic, ''), title) AS label
                               FROM shorts
                               WHERE channel_id = ? AND type = 'native'
                                 AND COALESCE(NULLIF(topic, ''), title) IS NOT NULL
                                 AND COALESCE(NULLIF(topic, ''), title) != ''""",
                            (ch_id,),
                        ).fetchall()
                except Exception:
                    shorts = []

                for s in shorts:
                    if self.mark_topic_consumed(ch_id, s["label"], "native_short", s["id"]):
                        inserted += 1

                self.set_system_state(flag_key, "true")

            if inserted:
                logger.info("consumed_topics backfill: %d topics seeded", inserted)
        except Exception as exc:
            logger.warning("backfill_consumed_topics failed: %s", exc)
        return inserted

    def get_shorts_stats(self) -> dict:
        """Get aggregate shorts statistics including YouTube metrics."""
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) as c FROM shorts").fetchone()["c"]
            published = conn.execute(
                "SELECT COUNT(*) as c FROM shorts WHERE status = 'published'"
            ).fetchone()["c"]
            pending = conn.execute(
                "SELECT COUNT(*) as c FROM shorts WHERE status = 'pending'"
            ).fetchone()["c"]
            ready = conn.execute(
                "SELECT COUNT(*) as c FROM shorts WHERE status = 'ready'"
            ).fetchone()["c"]
            by_type = {}
            for row in conn.execute(
                "SELECT type, COUNT(*) as cnt FROM shorts GROUP BY type"
            ).fetchall():
                by_type[row["type"]] = row["cnt"]

            # YouTube metrics for published shorts
            yt_stats = conn.execute(
                """SELECT COALESCE(SUM(ss.views), 0) as total_views,
                          COALESCE(SUM(ss.likes), 0) as total_likes,
                          COALESCE(SUM(ss.comments), 0) as total_comments
                   FROM shorts s
                   JOIN short_stats ss ON ss.id = (SELECT MAX(ss2.id) FROM short_stats ss2
                                                    WHERE ss2.short_id = s.id)
                   WHERE s.status = 'published' AND s.youtube_id IS NOT NULL"""
            ).fetchone()

            # Per-channel shorts stats with YouTube metrics
            per_channel = []
            for row in conn.execute(
                """SELECT s.channel_id, c.name as channel_name, c.slug as channel_slug,
                          COUNT(*) as total, SUM(CASE WHEN s.status = 'published' THEN 1 ELSE 0 END) as published,
                          COALESCE(SUM(yt.views), 0) as total_views,
                          COALESCE(SUM(yt.likes), 0) as total_likes
                   FROM shorts s
                   JOIN channels c ON s.channel_id = c.id
                   LEFT JOIN (
                     SELECT s2.id, ss.views, ss.likes
                     FROM shorts s2
                     JOIN short_stats ss ON ss.id = (SELECT MAX(ss2.id) FROM short_stats ss2
                                                      WHERE ss2.short_id = s2.id)
                     WHERE s2.status = 'published' AND s2.youtube_id IS NOT NULL
                   ) yt ON yt.id = s.id
                   GROUP BY s.channel_id
                   ORDER BY c.name"""
            ).fetchall():
                per_channel.append(dict(row))
        # ── Subscribe CTA stats ──
        cta_count = conn.execute(
            "SELECT COUNT(*) as c FROM shorts WHERE has_subscribe_cta = 1 AND status = 'published'"
        ).fetchone()["c"]
        native_published = conn.execute(
            "SELECT COUNT(*) as c FROM shorts WHERE type = 'native' AND status = 'published'"
        ).fetchone()["c"]
        cta_pct = round(cta_count / max(native_published, 1) * 100, 1)

        return {
            "total": total,
            "published": published,
            "pending": pending,
            "ready": ready,
            "by_type": by_type,
            "total_views": yt_stats["total_views"] if yt_stats else 0,
            "total_likes": yt_stats["total_likes"] if yt_stats else 0,
            "total_comments": yt_stats["total_comments"] if yt_stats else 0,
            "per_channel": per_channel,
            "cta_count": cta_count,
            "native_published": native_published,
            "cta_pct": cta_pct,
        }

    def get_channel_shorts_stats(self, channel_id: int) -> dict:
        """Get shorts aggregate stats for a specific channel including YouTube metrics."""
        with self._connect() as conn:
            counts = {}
            for row in conn.execute(
                "SELECT status, COUNT(*) as cnt FROM shorts WHERE channel_id = ? GROUP BY status",
                (channel_id,)
            ).fetchall():
                counts[row["status"]] = row["cnt"]

            yt_stats = conn.execute(
                """SELECT COALESCE(SUM(ss.views), 0) as total_views,
                          COALESCE(SUM(ss.likes), 0) as total_likes,
                          COALESCE(SUM(ss.comments), 0) as total_comments
                   FROM shorts s
                   JOIN short_stats ss ON ss.id = (SELECT MAX(ss2.id) FROM short_stats ss2
                                                    WHERE ss2.short_id = s.id)
                   WHERE s.channel_id = ? AND s.status = 'published' AND s.youtube_id IS NOT NULL""",
                (channel_id,)
            ).fetchone()

            cta_count = conn.execute(
                "SELECT COUNT(*) as c FROM shorts WHERE channel_id = ? AND has_subscribe_cta = 1 AND status = 'published'",
                (channel_id,)
            ).fetchone()["c"]
            native_published_count = conn.execute(
                "SELECT COUNT(*) as c FROM shorts WHERE channel_id = ? AND type = 'native' AND status = 'published'",
                (channel_id,)
            ).fetchone()["c"]

        cta_pct = round(cta_count / max(native_published_count, 1) * 100, 1)

        return {
            "total": sum(counts.values()),
            "published": counts.get("published", 0),
            "pending": counts.get("pending", 0),
            "ready": counts.get("ready", 0),
            "rendering": counts.get("rendering", 0),
            "failed": counts.get("failed", 0),
            "total_views": yt_stats["total_views"] if yt_stats else 0,
            "total_likes": yt_stats["total_likes"] if yt_stats else 0,
            "total_comments": yt_stats["total_comments"] if yt_stats else 0,
            "cta_count": cta_count,
            "native_published": native_published_count,
            "cta_pct": cta_pct,
        }
    
    def get_short_type_stats(self, channel_id: int, short_type: str, days: int = 14) -> dict:
        """Get aggregated performance stats for a specific short type (native/clip).

        Returns dict with counts, avg views, avg likes, avg view duration,
        total subscribers gained, and a simple CTR proxy (avg_view_duration ratio).
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(DISTINCT s.id) as total_shorts,
                          AVG(ss.views) as avg_views,
                          AVG(ss.likes) as avg_likes,
                          SUM(ss.views) as total_views,
                          SUM(ss.likes) as total_likes,
                          AVG(ss.average_view_duration) as avg_view_duration,
                          SUM(ss.subscribers_gained) as total_subs_gained,
                          AVG(CASE WHEN ss.views > 0
                              THEN CAST(ss.subscribers_gained AS REAL) / ss.views
                              ELSE 0 END) as subs_per_view_avg
                   FROM shorts s
                   JOIN short_stats ss ON ss.id = (
                       SELECT MAX(ss2.id) FROM short_stats ss2
                       WHERE ss2.short_id = s.id
                   )
                   WHERE s.channel_id = ?
                     AND s.type = ?
                     AND s.status = 'published'
                     AND s.published_at >= datetime('now', '-' || ? || ' days')
                """,
                (channel_id, short_type, days),
            ).fetchone()

            if not row or not row["total_shorts"]:
                return {
                    "total_shorts": 0,
                    "avg_views": 0,
                    "avg_likes": 0,
                    "total_views": 0,
                    "total_likes": 0,
                    "avg_view_duration": 0,
                    "total_subs_gained": 0,
                    "subs_per_short": 0,
                    "short_type": short_type,
                    "days": days,
                }

            total = int(row["total_shorts"])
            return {
                "total_shorts": total,
                "avg_views": round(row["avg_views"] or 0, 1),
                "avg_likes": round(row["avg_likes"] or 0, 1),
                "total_views": int(row["total_views"] or 0),
                "total_likes": int(row["total_likes"] or 0),
                "avg_view_duration": round(row["avg_view_duration"] or 0, 1),
                "total_subs_gained": int(row["total_subs_gained"] or 0),
                "subs_per_short": round((row["total_subs_gained"] or 0) / max(total, 1), 1),
                "subs_per_view_avg": round(row["subs_per_view_avg"] or 0, 4),
                "short_type": short_type,
                "days": days,
            }
    
    def get_channel_videos_aggregate(self, channel_id: int) -> dict:
        """Aggregate stats from long-form videos for a specific channel.

        Returns sum of views/likes/comments from latest video_stats_history
        snapshot for each uploaded video, plus video count.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(vsh.views), 0) as total_views,
                          COALESCE(SUM(vsh.likes), 0) as total_likes,
                          COALESCE(SUM(vsh.comments), 0) as total_comments,
                          COUNT(DISTINCT v.id) as video_count
                   FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id AND vsh2.views > 0
                   )
                   WHERE v.channel_id = ? AND v.yt_video_id IS NOT NULL""",
                (channel_id,),
            ).fetchone()
        return dict(row) if row else {"total_views": 0, "total_likes": 0, "total_comments": 0, "video_count": 0}

    # ═══════════════════════════════════════════════════════════════
    # v5 — Promotion / Lifecycle
    # ═══════════════════════════════════════════════════════════════

    # ── YouTube Playlists ──────────────────────────────────────────

    def upsert_youtube_playlist(self, channel_id: int, slug: str,
                                 yt_playlist_id: str, name: str = None,
                                 playlist_type: str = 'thematic') -> int:
        """Insert or update a cached YouTube playlist ID. Returns row id."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO youtube_playlists (channel_id, slug, yt_playlist_id, name, playlist_type)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(channel_id, slug) DO UPDATE SET
                     yt_playlist_id = excluded.yt_playlist_id,
                     name = excluded.name,
                     playlist_type = excluded.playlist_type""",
                (channel_id, slug, yt_playlist_id, name, playlist_type),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id FROM youtube_playlists WHERE channel_id = ? AND slug = ?",
                (channel_id, slug),
            ).fetchone()
            return row["id"] if row else 0

    def get_channel_youtube_playlists(self, channel_id: int) -> list[dict]:
        """Get all cached playlists for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM youtube_playlists WHERE channel_id = ? ORDER BY playlist_type, name",
                (channel_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_playlist_by_slug(self, channel_id: int, slug: str) -> Optional[dict]:
        """Get a cached playlist by channel + slug."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_playlists WHERE channel_id = ? AND slug = ?",
                (channel_id, slug),
            ).fetchone()
            return dict(row) if row else None

    def add_video_to_playlist_db(self, video_id: int, playlist_db_id: int,
                                  yt_playlist_item_id: str = None) -> int:
        """Record that a video was added to a playlist. Idempotent."""
        with self._connect() as conn:
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO video_playlists (video_id, playlist_id, yt_playlist_item_id)
                       VALUES (?, ?, ?)""",
                    (video_id, playlist_db_id, yt_playlist_item_id),
                )
                conn.commit()
            except Exception:
                pass
            row = conn.execute(
                "SELECT id FROM video_playlists WHERE video_id = ? AND playlist_id = ?",
                (video_id, playlist_db_id),
            ).fetchone()
            return row["id"] if row else 0

    def get_video_playlists_db(self, video_id: int) -> list[dict]:
        """Get all playlist assignments for a video (with playlist details)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT vp.*, yp.slug as playlist_slug, yp.name as playlist_name,
                          yp.playlist_type, yp.yt_playlist_id
                   FROM video_playlists vp
                   JOIN youtube_playlists yp ON vp.playlist_id = yp.id
                   WHERE vp.video_id = ?
                   ORDER BY vp.added_at""",
                (video_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_video_playlists(self, video_id: int) -> int:
        """Remove all playlist assignments for a video. Returns deleted count."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM video_playlists WHERE video_id = ?", (video_id,)
            )
            conn.commit()
            return cursor.rowcount

    # ── Lifecycle Actions ──────────────────────────────────────────

    def create_lifecycle_action(self, video_id: int, action_type: str,
                                 channel_id: int, yt_video_id: str = None,
                                 scheduled_for: str = None,
                                 config_json: str = None) -> int:
        """Create a pending lifecycle action. Returns the new row id."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO video_lifecycle_actions
                   (video_id, action_type, channel_id, yt_video_id, scheduled_for, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (video_id, action_type, channel_id, yt_video_id, scheduled_for, config_json),
            )
            conn.commit()
            return cursor.lastrowid

    def get_due_lifecycle_actions(self) -> list[dict]:
        """Get all pending lifecycle actions whose scheduled_for has passed.

        scheduled_for is stored as ISO8601 UTC (with +00:00 suffix).
        SQLite's datetime() strips timezone offsets, so the comparison
        must use datetime('now') (UTC) — NOT 'localtime' which would
        mis-compare UTC-stored times against local time (2h early in CEST).
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT vla.*, c.slug as channel_slug
                   FROM video_lifecycle_actions vla
                   JOIN channels c ON vla.channel_id = c.id
                   WHERE vla.status = 'pending'
                     AND datetime(vla.scheduled_for) <= datetime('now')
                   ORDER BY vla.scheduled_for ASC
                   LIMIT 50""",
            ).fetchall()
            return [dict(r) for r in rows]

    def get_video_lifecycle_actions(self, video_id: int,
                                     status: str = None) -> list[dict]:
        """Get all lifecycle actions for a video, optionally filtered by status."""
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    """SELECT * FROM video_lifecycle_actions
                       WHERE video_id = ? AND status = ?
                       ORDER BY scheduled_for ASC""",
                    (video_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM video_lifecycle_actions
                       WHERE video_id = ?
                       ORDER BY scheduled_for ASC""",
                    (video_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def update_lifecycle_action_status(self, action_id: int, status: str,
                                        executed_at: str = None,
                                        result_json: str = None,
                                        error_message: str = None,
                                        retry_count: int = None,
                                        scheduled_for: str = None) -> bool:
        """Update a lifecycle action's status and results."""
        with self._connect() as conn:
            parts = ["status = ?"]
            params: list = [status]

            if executed_at is not None:
                parts.append("executed_at = ?")
                params.append(executed_at)
            if result_json is not None:
                parts.append("result_json = ?")
                params.append(result_json)
            if error_message is not None:
                parts.append("error_message = ?")
                params.append(error_message)
            if retry_count is not None:
                parts.append("retry_count = ?")
                params.append(retry_count)
            if scheduled_for is not None:
                parts.append("scheduled_for = ?")
                params.append(scheduled_for)

            params.append(action_id)
            conn.execute(
                f"UPDATE video_lifecycle_actions SET {', '.join(parts)} WHERE id = ?",
                params,
            )
            conn.commit()
            return True

    def cancel_pending_lifecycle_actions(self, video_id: int) -> int:
        """Cancel all pending actions for a video. Returns cancelled count."""
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE video_lifecycle_actions SET status = 'cancelled'
                   WHERE video_id = ? AND status = 'pending'""",
                (video_id,),
            )
            conn.commit()
            return cursor.lastrowid

    # ── View Gap Monitor ────────────────────────────────────────────
    # Compares YouTube channel total views vs DB-tracked views to
    # detect untracked viral content.

    def get_db_known_views_sum(self, channel_id: int) -> dict:
        """Sum of latest known views for all videos + shorts of a channel.

        Returns dict with longform_views, shorts_views, total, and video_count.
        Includes all privacy statuses except deleted_on_yt so that unlisted
        and private videos are accounted for in the comparison.
        """
        with self._connect() as conn:
            # Long-form: latest view count per video
            longform = conn.execute(
                """SELECT COALESCE(SUM(vsh.views), 0) FROM videos v
                   JOIN video_stats_history vsh ON vsh.id = (
                       SELECT MAX(vsh2.id) FROM video_stats_history vsh2
                       WHERE vsh2.video_id = v.id
                   )
                   WHERE v.channel_id = ?
                     AND v.yt_video_id IS NOT NULL
                     AND v.status != 'deleted_on_yt'""",
                (channel_id,),
            ).fetchone()[0]

            # Shorts: latest view count per short
            shorts = conn.execute(
                """SELECT COALESCE(SUM(ss.views), 0) FROM shorts s
                   JOIN short_stats ss ON ss.id = (
                       SELECT MAX(ss2.id) FROM short_stats ss2
                       WHERE ss2.short_id = s.id
                   )
                   WHERE s.channel_id = ?
                     AND s.youtube_id IS NOT NULL
                     AND s.status = 'published'""",
                (channel_id,),
            ).fetchone()[0]

            # Known video count
            video_count = conn.execute(
                """SELECT COUNT(*) FROM videos
                   WHERE channel_id = ? AND yt_video_id IS NOT NULL
                   AND status != 'deleted_on_yt'""",
                (channel_id,),
            ).fetchone()[0]

            return {
                "longform_views": int(longform or 0),
                "shorts_views": int(shorts or 0),
                "total": int((longform or 0) + (shorts or 0)),
                "video_count": video_count,
            }

    def get_known_yt_ids(self, channel_id: int) -> set[str]:
        """All YouTube video IDs known to the system for a channel.

        Covers both videos.yt_video_id and shorts.youtube_id.
        """
        with self._connect() as conn:
            video_rows = conn.execute(
                "SELECT yt_video_id FROM videos WHERE channel_id = ? AND yt_video_id IS NOT NULL",
                (channel_id,),
            ).fetchall()
            short_rows = conn.execute(
                "SELECT youtube_id FROM shorts WHERE channel_id = ? AND youtube_id IS NOT NULL",
                (channel_id,),
            ).fetchall()
        return {r[0] for r in video_rows} | {r[0] for r in short_rows}

    def register_unregistered_video(self, channel_id: int, video_data: dict,
                                     slug: str = "") -> int | None:
        """Create a minimal video row for a YT-discovered video not in our system.

        Args:
            channel_id: The channel DB id.
            video_data: Dict with yt_video_id, title, published_at, thumbnail_url,
                        privacy_status, thumbnail_path.
            slug: Channel slug for the 'canal' legacy column.

        Returns the new video id, or None if already registered.
        """
        with self._connect() as conn:
            # Skip if already registered
            existing = conn.execute(
                "SELECT id FROM videos WHERE yt_video_id = ? AND channel_id = ?",
                (video_data["yt_video_id"], channel_id),
            ).fetchone()
            if existing:
                return None

            cursor = conn.execute(
                """INSERT INTO videos
                   (canal, channel_id, video_path, yt_video_id,
                    titulo_final, status, source_mode, created_at,
                    privacy_status, thumbnail_path)
                   VALUES (?, ?, '', ?, ?, 'unregistered', 'yt_scan',
                           datetime('now'), ?, ?)""",
                (
                    slug,
                    channel_id,
                    video_data["yt_video_id"],
                    video_data.get("title", f"YT Scan: {video_data['yt_video_id']}"),
                    video_data.get("privacy_status", "public"),
                    video_data.get("thumbnail_path", ""),
                ),
            )
            conn.commit()
            return cursor.lastrowid

    def get_unregistered_videos(self, channel_id: int = None,
                                 limit: int = 50) -> list[dict]:
        """List videos discovered via YT scan that aren't in our pipeline."""
        with self._connect() as conn:
            q = """SELECT v.*, c.name as channel_name, c.slug as channel_slug
                   FROM videos v
                   LEFT JOIN channels c ON v.channel_id = c.id
                   WHERE v.source_mode = 'yt_scan'
                   AND v.status = 'unregistered'"""
            params = []
            if channel_id is not None:
                q += " AND v.channel_id = ?"
                params.append(channel_id)
            q += " ORDER BY v.created_at DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_channel_latest_lifecycle(self, channel_id: int,
                                      limit: int = 30) -> list[dict]:
        """Get recent lifecycle actions for a channel's videos."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT vla.*, v.titulo_final as video_title
                   FROM video_lifecycle_actions vla
                   LEFT JOIN videos v ON vla.video_id = v.id
                   WHERE vla.channel_id = ?
                   ORDER BY vla.created_at DESC
                   LIMIT ?""",
                (channel_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Comment Log ────────────────────────────────────────────────

    def log_comment(self, video_id: int, yt_video_id: str,
                     yt_comment_id: str, comment_type: str = 'first',
                     parent_comment_id: str = None,
                     comment_text: str = None) -> int:
        """Record a posted comment. Returns new row id."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO comment_log (video_id, yt_video_id, yt_comment_id,
                   parent_comment_id, comment_type, comment_text)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (video_id, yt_video_id, yt_comment_id,
                 parent_comment_id, comment_type, comment_text),
            )
            conn.commit()
            return cursor.lastrowid

    def get_video_comments_log(self, video_id: int) -> list[dict]:
        """Get all comments posted for a video via the promotion system."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM comment_log
                   WHERE video_id = ?
                   ORDER BY posted_at DESC""",
                (video_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def has_first_comment(self, video_id: int) -> bool:
        """Check if a first comment has already been posted for this video."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM comment_log WHERE video_id = ? AND comment_type = 'first'",
                (video_id,),
            ).fetchone()
            return row["cnt"] > 0 if row else False

    # ── Shorts Planning Config ────────────────────────────────────

    def get_shorts_planning_config(self, channel_id: int = None) -> list[dict]:
        """Get shorts planning config for active channels, optionally filtered."""
        with self._connect() as conn:
            if channel_id:
                rows = conn.execute(
                    """SELECT spc.*, c.slug, c.name
                       FROM shorts_planning_config spc
                       JOIN channels c ON spc.channel_id = c.id
                       WHERE spc.channel_id = ?""",
                    (channel_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT spc.*, c.slug, c.name
                       FROM shorts_planning_config spc
                       JOIN channels c ON spc.channel_id = c.id
                       WHERE c.active = 1
                       ORDER BY c.name"""
                ).fetchall()
        configs = []
        for row in rows:
            r = dict(row)
            configs.append({
                "channel_id": r["channel_id"],
                "name": r["name"],
                "slug": r["slug"],
                "shorts_enabled": bool(r.get("shorts_enabled", 1)),
                "shorts_native_per_day": r.get("shorts_native_per_day", 3),
                "shorts_clip_per_day": r.get("shorts_clip_per_day", 2),
                "shorts_clips_per_long": r.get("shorts_clips_per_long", 3),
                "shorts_per_day": r.get("shorts_per_day", r.get("shorts_native_per_day", 3)),
                "shorts_native_ratio": r.get("shorts_native_ratio", 0.35),
            })
        return configs

    def update_shorts_planning_config(self, channel_id: int, data: dict) -> bool:
        """Update shorts planning config for one channel.
        
        Accepted keys: shorts_enabled, shorts_native_per_day, shorts_clip_per_day,
        shorts_clips_per_long, shorts_per_day, shorts_native_ratio.
        """
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(shorts_planning_config)").fetchall()}
            fields = []
            values = []

            for k, v in data.items():
                col = None
                if k == "shorts_enabled":
                    col = "shorts_enabled"
                    v = 1 if v else 0
                elif k == "shorts_native_per_day":
                    col = "shorts_native_per_day"
                elif k == "shorts_clip_per_day":
                    col = "shorts_clip_per_day"
                elif k == "shorts_clips_per_long":
                    col = "shorts_clips_per_long"
                    v = max(0, min(5, v))
                elif k == "shorts_per_day":
                    col = "shorts_per_day"
                    v = max(1, min(15, v))
                elif k == "shorts_native_ratio":
                    col = "shorts_native_ratio"
                    v = max(0.10, min(0.90, float(v)))
                if col and col in columns:
                    fields.append(f"{col} = ?")
                    values.append(v)

            if not fields:
                return False

            fields.append("updated_at = datetime('now','localtime')")
            values.append(channel_id)
            conn.execute(
                f"UPDATE shorts_planning_config SET {', '.join(fields)} WHERE channel_id = ?",
                values,
            )
            conn.commit()
            return True

    # ── Shorts Planned Slots ───────────────────────────────────────

    def create_shorts_slot(self, channel_id: int, date_key: str, scheduled_at: str,
                           target_upload_at: str = None, short_type: str = 'native',
                           long_slot_position: int = None, source_video_id: int = None,
                           slot_position: int = 0, target_publish_at: str = None,
                           franja_dup_index: int = 0) -> int:
        """Create a single shorts planned slot. Returns slot id.

        ``target_upload_at`` is the legacy name; ``target_publish_at`` is the
        canonical public-publish target. Both are written with the same value
        while old readers still exist.
        """
        target_publish_at = target_publish_at or target_upload_at
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            cursor = conn.execute(
                """INSERT INTO shorts_planned_slots
                   (channel_id, date_key, scheduled_at, target_upload_at,
                    target_publish_at, short_type,
                    long_slot_position, source_video_id, slot_position,
                    franja_dup_index)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (channel_id, date_key, scheduled_at, target_upload_at,
                 target_publish_at, short_type,
                 long_slot_position, source_video_id, slot_position,
                 int(franja_dup_index or 0)),
            )
            conn.commit()
            return cursor.lastrowid

    def create_shorts_planned_slots_batch(self, slots: list[dict]) -> int:
        """Insert multiple shorts slots atomically. Returns count inserted."""
        count = 0
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            for s in slots:
                conn.execute(
                    """INSERT INTO shorts_planned_slots
                       (channel_id, date_key, scheduled_at, target_upload_at,
                        target_publish_at, short_type, slot_position,
                        long_slot_position, source_video_id, slot_rank,
                        franja_dup_index)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (s["channel_id"], s["date_key"], s["scheduled_at"],
                     s.get("target_upload_at"),
                     s.get("target_publish_at") or s.get("target_upload_at"),
                     s["short_type"],
                     s.get("slot_position", 0), s.get("long_slot_position"),
                     s.get("source_video_id"), s.get("slot_rank", 0),
                     int(s.get("franja_dup_index", 0) or 0)),
                )
                count += 1
            conn.commit()
        return count

    def get_shorts_planned_slots(self, date_key: str = None, channel_id: int = None,
                                  status: str = None) -> list[dict]:
        """Get shorts planned slots with optional filters."""
        q = """SELECT sps.*, c.name as channel_name, c.slug as channel_slug
               FROM shorts_planned_slots sps
               JOIN channels c ON sps.channel_id = c.id
               WHERE 1=1"""
        params = []
        if date_key:
            q += " AND sps.date_key = ?"; params.append(date_key)
        if channel_id:
            q += " AND sps.channel_id = ?"; params.append(channel_id)
        if status:
            q += " AND sps.status = ?"; params.append(status)
        q += " ORDER BY sps.scheduled_at ASC"
        with self._connect() as conn:
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_shorts_planned_slots_week(self, start_date: str, end_date: str,
                                       channel_id: int = None) -> list[dict]:
        """Get shorts planned slots for a date range."""
        q = """SELECT sps.*, c.name as channel_name, c.slug as channel_slug
               FROM shorts_planned_slots sps
               JOIN channels c ON sps.channel_id = c.id
               WHERE sps.date_key >= ? AND sps.date_key <= ?"""
        params = [start_date, end_date]
        if channel_id:
            q += " AND sps.channel_id = ?"; params.append(channel_id)
        q += " ORDER BY sps.date_key, sps.scheduled_at ASC"
        with self._connect() as conn:
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_next_pending_shorts_slot(
        self,
        exclude_slot_ids: list[int] | None = None,
        exclude_channel_ids: list[int] | None = None,
    ) -> dict | None:
        """Get the next pending short slot that is due (scheduled_at <= now + 10min),
        ordered by target_upload_at ASC (nearest upload date first). Returns
        None if none.

        Shorts with the closest target_upload_at are generated first, ensuring
        that the most time-sensitive shorts are interleaved between long-form
        videos without missing their publish window.
        
        Includes slots scheduled within the last 24 hours (not just today)
        so that overdue slots from yesterday are still catchable.
        Slots older than 24h are excluded to prevent truly obsolete slots
        from blocking the dispatch queue.
        
        Lookahead: only slots with scheduled_at <= now + 10 min are considered
        due. This prevents dispatching slots hours before their scheduled time
        (which caused avalanche clustering when combined with the 45-min
        same-type gap). The 10-min grace window accounts for scheduler tick
        latency.
        
        Args:
            exclude_slot_ids: Optional list of slot IDs to skip. Used by the
                dispatch loop to skip past channels blocked by cooldown.
            exclude_channel_ids: Optional list of channel IDs to skip. Used by
                the short-drain mode to suppress generation only for channels
                whose native queue is already at/above the drain floor, while
                letting dry channels keep generating.
        """
        with self._connect() as conn:
            query = """SELECT sps.*, c.name as channel_name, c.slug as channel_slug, c.active as channel_active
                       FROM shorts_planned_slots sps
                       JOIN channels c ON sps.channel_id = c.id
                       WHERE sps.status = 'pending'
                            AND sps.short_type IN ('native', 'standalone')
                            AND c.active = 1
                            AND sps.scheduled_at >= datetime('now','-24 hours')
                            AND sps.scheduled_at <= datetime('now','+10 minutes')"""
            params: list = []
            if exclude_slot_ids:
                placeholders = ",".join("?" for _ in exclude_slot_ids)
                query += f" AND sps.id NOT IN ({placeholders})"
                params.extend(exclude_slot_ids)
            if exclude_channel_ids:
                placeholders = ",".join("?" for _ in exclude_channel_ids)
                query += f" AND sps.channel_id NOT IN ({placeholders})"
                params.extend(exclude_channel_ids)
            query += " ORDER BY COALESCE(sps.target_upload_at, sps.scheduled_at) ASC LIMIT 1"
            row = conn.execute(query, params).fetchone()
        return dict(row) if row else None

    def count_shorts_slots_by_status(self, date_key: str, status: str) -> int:
        """Count shorts slots by status for a specific date."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM shorts_planned_slots
                   WHERE date_key = ? AND status = ?""",
                (date_key, status),
            ).fetchone()
        return row["cnt"] if row else 0

    def get_shorts_published_today(self, channel_id: int) -> int:
        """Count shorts uploaded today for a channel (published OR scheduled).

        Used by the shorts recovery planner to determine how many of today's
        target shorts have already been dispatched/subidos. v48: un short subido
        como private+publishAt tiene status='scheduled' hasta que el reconciliador
        confirma la publicación, pero YA consume el hueco de subida de hoy.

        Returns count of shorts where:
        - channel_id matches
        - youtube_id IS NOT NULL (successfully uploaded to YouTube)
        - status IN ('published', 'scheduled')
        - published_at is today (local time, = fecha de subida)
        """
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM shorts
                   WHERE channel_id = ?
                     AND youtube_id IS NOT NULL
                     AND status IN ('published', 'scheduled')
                     AND DATE(published_at) = DATE('now', 'localtime')""",
                (channel_id,),
            ).fetchone()
        return row["cnt"] if row else 0

    def get_channel_shorts_slots_today(self, channel_id: int, date_key: str) -> list[dict]:
        """Get all shorts slots for a channel on a specific date."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM shorts_planned_slots
                   WHERE channel_id = ? AND date_key = ?
                   ORDER BY scheduled_at ASC""",
                (channel_id, date_key),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_last_short_completed_at(self, channel_id: int) -> str | None:
        """Get updated_at of the most recent completed short slot for a channel.

        Used by the cooldown guard to enforce minimum spacing between
        short generations per channel. Scans all dates, not just today.

        Returns ISO timestamp string or None if no completed shorts.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT updated_at FROM shorts_planned_slots
                   WHERE channel_id = ? AND status = 'completed'
                   ORDER BY updated_at DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
        return row["updated_at"] if row and row["updated_at"] else None

    def count_native_shorts_published_today(self, channel_id: int) -> int:
        """Count native shorts UPLOADED today (by published_at=subida, not date_key).

        v48: incluye status='scheduled' (private+publishAt aún no público) porque
        ya consume el hueco de subida del día (anti-spam). Usado por el cap de
        dispatch para no exceder shorts_native_per_day.
        """
        # Día natural de Madrid (no `localtime` del server): el cap de cuenta y
        # los perfiles de pacing cuentan por día Madrid; usar otra frontera
        # inflaba/desinflaba el cupo y permitía o bloqueaba de más.
        from api.time_utils import madrid_day_range
        day_start, day_end = madrid_day_range()
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM shorts
                   WHERE channel_id = ?
                     AND type = 'native'
                     AND status IN ('published', 'scheduled')
                     AND published_at >= ? AND published_at < ?""",
                (channel_id, day_start, day_end),
            ).fetchone()
        return row["cnt"] if row else 0

    def get_native_shorts_per_day(self, channel_id: int) -> int:
        """Get the configured shorts_native_per_day for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT shorts_native_per_day FROM shorts_planning_config
                   WHERE channel_id = ?""",
                (channel_id,),
            ).fetchone()
        return int(row["shorts_native_per_day"]) if row and row["shorts_native_per_day"] else 3

    def count_queued_native_shorts(self, channel_id: int) -> int:
        """Shorts nativos generados y en cola (status='generated', sin subir)."""
        return self.count_queued_shorts(channel_id)

    def count_queued_shorts(self, channel_id: int) -> int:
        """Shorts en cola listos para subir (generados, sin youtube_id).

        Cola unificada (ago 2026): native/standalone con status='generated' y
        clip pre-renderizados con status='ready'. Todos tienen archivo en disco.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS cnt FROM shorts
                   WHERE channel_id = ?
                      AND type IN ('native', 'standalone')
                      AND status = 'generated'
                     AND file_path IS NOT NULL AND file_path != ''
                     AND (youtube_id IS NULL OR youtube_id = '')""",
                (channel_id,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_queued_native_shorts(self, channel_id: int, limit: int = 1) -> list[dict]:
        """Shorts nativos en cola (status='generated') listos para subir.

        Devuelve los más antiguos primero (FIFO). Solo los que tienen archivo
        en disco y aún sin youtube_id.
        """
        return self.get_queued_shorts(channel_id, limit=limit)

    def get_queued_shorts(self, channel_id: int, limit: int = 1,
                          due_only: bool = False) -> list[dict]:
        """Shorts nativos en cola listos para subir, ordenados por franja.

        Los clips están desactivados permanentemente y no pueden entrar en la
        cola. ``standalone`` fue un tipo histórico de generación y ya no se
        acepta como tipo persistido: las nuevas filas usan ``native``.

        Cada short se enlaza con su slot planificado (``short_id``) para
        conocer su ``target_publish_at``. El orden es por HORA DE PUBLICACIÓN,
        no por id: una cola FIFO ciega publicaba todo el backlog en la primera
        oportunidad del día (bug de distribución de franjas).

        ``due_only=True`` devuelve solo shorts cuya franja ya llegó. La válvula
        de subida lo usa para no drenar inventario futuro en cada tick. Los
        shorts sin slot/franja NO entran en ``due_only`` (no se publican a
        ciegas): se quedan en cola hasta que el replanificador les asigne una.
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            query = """SELECT s.id, s.channel_id, s.type, s.title, s.hook_title,
                              s.hook_text, s.topic, s.source_video_id,
                              s.file_path, s.status, s.created_at,
                              sps.id AS slot_id,
                              sps.target_publish_at AS target_publish_at,
                              sps.scheduled_at AS scheduled_at
                       FROM shorts s
                       LEFT JOIN shorts_planned_slots sps
                         ON sps.id = (
                              SELECT MAX(x.id) FROM shorts_planned_slots x
                               WHERE x.short_id = s.id
                         )
                       WHERE s.channel_id = ?
                         AND s.type = 'native'
                         AND s.status = 'generated'
                         AND s.file_path IS NOT NULL AND s.file_path != ''
                         AND (s.youtube_id IS NULL OR s.youtube_id = '')"""
            if due_only:
                # Un short generado SIN slot (huérfano) también es subible: se
                # trata como due por su fecha de creación. Antes `due_only`
                # exigía slot y esos shorts quedaban atrapados para siempre.
                query += (" AND (sps.target_publish_at IS NULL"
                          " OR sps.target_publish_at <= datetime('now'))")
                # Los huérfanos (sin franja) NO pueden publicarse
                # (`_upload_queued_short` los retiene) y, ordenados por fecha
                # de creación, iban primero y bloqueaban toda la cola del canal
                # (head-of-line). Se devuelven al final: los due con franja
                # real salen primero.
                query += (" ORDER BY CASE WHEN sps.target_publish_at IS NULL"
                          " THEN 1 ELSE 0 END ASC,"
                          " COALESCE(sps.target_publish_at, s.created_at) ASC,"
                          " s.id ASC LIMIT ?")
            else:
                query += (" ORDER BY COALESCE(sps.target_publish_at, s.created_at) ASC,"
                          " s.id ASC LIMIT ?")
            rows = conn.execute(query, (channel_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_queued_generated_shorts(self) -> list[dict]:
        """Todos los shorts nativos 'generated' (en cola, sin subir), FIFO.

        (fix ago 2026) Expone la cola real de shorts renderizados que aún no se
        han publicado (p. ej. durante bloqueos de spam o cuota) para que la
        vista Programación la muestre. Solo los que tienen archivo en disco y
        aún sin youtube_id.
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT s.id, s.channel_id, s.title, s.hook_title, s.created_at,
                          s.file_path, c.name as channel_name, c.slug as channel_slug
                   FROM shorts s
                   JOIN channels c ON s.channel_id = c.id
                   WHERE s.type = 'native' AND s.status = 'generated'
                     AND s.file_path IS NOT NULL AND s.file_path != ''
                     AND (s.youtube_id IS NULL OR s.youtube_id = '')
                   ORDER BY s.id ASC""",
            ).fetchall()
        return [dict(r) for r in rows]

    def update_shorts_slot_status(self, slot_id: int, status: str,
                                   source_video_id: int = None,
                                   short_id: int = None,
                                   job_id: int = None,
                                   error_message: str = None) -> bool:
        """Update a shorts planned slot's status and optionally link references."""
        fields = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
        values = [status]
        if source_video_id is not None:
            fields.append("source_video_id = ?"); values.append(source_video_id)
        if short_id is not None:
            fields.append("short_id = ?"); values.append(short_id)
        if job_id is not None:
            fields.append("job_id = ?"); values.append(job_id)
        if error_message is not None:
            fields.append("error_message = ?"); values.append(error_message)
        values.append(slot_id)
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute(
                f"UPDATE shorts_planned_slots SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
        return True

    def cancel_shorts_slots(self, slot_ids: list[int]) -> int:
        """Cancel multiple shorts slots. Returns count."""
        if not slot_ids:
            return 0
        placeholders = ",".join(["?" for _ in slot_ids])
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout=30000")
            cursor = conn.execute(
                f"""UPDATE shorts_planned_slots
                   SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                   WHERE id IN ({placeholders})""",
                slot_ids,
            )
            conn.commit()
            return cursor.rowcount

    def get_pipeline_status(self) -> dict:
        """Return full pipeline status for the visual scheduling view.

        Returns 7 sections:
        - planned:        video slots pending today (not dispatched yet)
        - generating:     long-form videos currently being generated
        - awaiting_upload: videos generated locally, waiting for F2 upload window
        - warming:        videos uploaded as private waiting to go public
        - published_24h:  videos & shorts published (public) in the last 24 hours
        - shorts:         { pending, generating, completed }
        """
        result = {
            "planned": [], "generating": [], "awaiting_upload": [], "warming": [],
            "published_24h": [],
            "shorts": {"pending": [], "generating": [], "completed": [], "ready_to_upload": []},
        }
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row

            # ── 1. Planned (pending slots for today, not dispatched yet) ──
            planned = conn.execute(
                """SELECT
                    ps.id as slot_id,
                    ps.channel_id,
                    ps.scheduled_at,
                    ps.target_upload_at,
                    ps.target_public_at,
                    ps.date_key,
                    ps.upload_window_start,
                    ps.upload_window_end,
                    ps.slot_position,
                    ps.source_mode,
                    ps.created_at as planned_at,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM planned_slots ps
                   JOIN channels ch ON ch.id = ps.channel_id
                     WHERE ps.scheduled_at <= datetime('now', 'localtime', '+24 hours')
                       AND ps.status = 'pending'
                     AND ps.video_id IS NULL
                   ORDER BY ps.scheduled_at ASC""",
            ).fetchall()
            result["planned"] = [dict(r) for r in planned]

            # ── 2. Generating (active pipeline jobs) ──
            generating = conn.execute(
                """SELECT
                    v.id as video_id,
                    v.channel_id,
                    v.status,
                    v.progress,
                    v.progress_phase,
                    v.target_public_at,
                    v.publish_mode,
                    v.created_at,
                    v.generation_started_at,
                    v.generation_finished_at,
                    v.source_mode,
                    v.is_marathon,
                    ps.scheduled_at as plan_start,
                    ps.target_upload_at as plan_upload,
                    ps.created_at as planned_at,
                    gj.id as job_id,
                    gj.status as job_status,
                    gj.progress as job_progress,
                    gj.phase as job_phase,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM videos v
                   JOIN channels ch ON ch.id = v.channel_id
                   LEFT JOIN generation_jobs gj ON gj.video_id = v.id AND gj.status = 'running'
                   LEFT JOIN planned_slots ps ON ps.video_id = v.id
                    WHERE v.status = 'generating' OR gj.id IS NOT NULL
                   ORDER BY v.created_at ASC""",
            ).fetchall()
            result["generating"] = [dict(r) for r in generating]

            # ── 3. Awaiting Upload (F1 complete, waiting for F2 upload window) ──
            # JOIN planned_slots ONCE instead of per-video subquery (N+1 fix)
            awaiting = conn.execute(
                """SELECT
                    v.id as video_id,
                    v.channel_id,
                    v.status,
                    v.titulo_final,
                    v.target_public_at,
                    v.scheduled_upload_at,
                    v.publish_mode,
                    v.progress,
                    v.progress_phase,
                    v.created_at,
                    v.generation_started_at,
                    v.generation_finished_at,
                    v.source_mode,
                    v.is_marathon,
                    ch.name as channel_name,
                    ch.slug as channel_slug,
                    ps.scheduled_at as plan_start,
                    ps.created_at as planned_at,
                    ps.target_upload_at as slot_target_upload_at
                   FROM videos v
                   JOIN channels ch ON ch.id = v.channel_id
                   LEFT JOIN planned_slots ps ON ps.video_id = v.id
                   WHERE v.status IN ('awaiting_upload', 'uploading')
                     AND v.video_path IS NOT NULL
                     AND v.video_path != ''
                   GROUP BY v.id
                   ORDER BY v.created_at ASC""",
            ).fetchall()
            awaiting_list = []
            for r in awaiting:
                d = dict(r)
                # Prefer scheduled_upload_at (set by upload_scheduler), fallback to planned_slot
                if not d.get("scheduled_upload_at"):
                    d["target_upload_at"] = d.pop("slot_target_upload_at", None)
                else:
                    d["target_upload_at"] = d["scheduled_upload_at"]
                    d.pop("slot_target_upload_at", None)
                awaiting_list.append(d)
            result["awaiting_upload"] = awaiting_list

            # ── 4. Warming (uploaded private, waiting for YouTube auto-publish) ──
            # Videos with scheduledPublishTime (publishAt) are uploaded as private.
            # YouTube auto-publishes at target_public_at. We show them in "calentando"
            # until the verification confirms they're public (published_at IS NULL).
            warming = conn.execute(
                """SELECT
                    v.id as video_id,
                    v.channel_id,
                    v.status,
                    v.privacy_status,
                    v.yt_video_id,
                    v.titulo_final,
                    v.target_public_at,
                    v.uploaded_at,
                    v.publish_mode,
                    v.peak_source,
                    v.auto_playlist_id,
                    v.auto_playlist_name,
                    v.manual_altered_content_done,
                    v.manual_end_screens_done,
                    v.published_verified_at,
                    v.published_retry_at,
                    v.published_at,
                    v.created_at,
                    v.generation_started_at,
                    v.generation_finished_at,
                    v.source_mode,
                    v.is_marathon,
                    ps.scheduled_at as plan_start,
                    ps.target_upload_at as plan_upload,
                    ps.created_at as planned_at,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM videos v
                   JOIN channels ch ON ch.id = v.channel_id
                   LEFT JOIN planned_slots ps ON ps.video_id = v.id
                   WHERE v.status = 'uploaded_private'
                     AND v.published_at IS NULL
                   ORDER BY v.target_public_at ASC""",
            ).fetchall()
            result["warming"] = [dict(r) for r in warming]

            # ── Marcar vídeos RETENIDOS (hold a Privado por cuota agotada) ──
            # (ago 2026) Tras un hold (scripts/hold_pending_publishes.py) el vídeo
            # está privado SIN programación en YouTube, pero su target_public_at
            # puede quedar vencido en DB. La UI debe mostrarlo como "Privado
            # (retenido)" y NO como "Publicando..." (que es una alarma falsa).
            try:
                with self._connect() as _wconn:
                    _held_rows = _wconn.execute(
                        "SELECT key FROM system_state WHERE key LIKE 'publish_hold_done_%'"
                    ).fetchall()
                _held_ids = {
                    str(r[0]).replace("publish_hold_done_", "")
                    for r in _held_rows if r and r[0]
                }
            except Exception:
                _held_ids = set()
            for _w in result["warming"]:
                _w["held"] = bool(_w.get("yt_video_id") and _w["yt_video_id"] in _held_ids)

            # ── Verification disabled in get_pipeline_status() ──
            # _publish_verify_loop() in api/main.py handles this as a background task
            # every 5 minutes, avoiding per-60s-poll YT API thread spawning.
            # ── 4b. Orphaned 'uploaded' videos (no target_public_at, no published_at) ──
            # Videos uploaded in 'immediate' mode (marathon, viral, or legacy code paths)
            # that were never transitioned to 'published'. Verify directly via YouTube API.
            orphaned = conn.execute(
                """SELECT
                    v.id as video_id,
                    v.channel_id,
                    v.yt_video_id,
                    v.titulo_final,
                    v.uploaded_at,
                    v.publish_mode,
                    v.created_at,
                    ch.slug as channel_slug,
                    ch.name as channel_name
                   FROM videos v
                   JOIN channels ch ON ch.id = v.channel_id
                   WHERE v.status = 'uploaded'
                     AND v.yt_video_id IS NOT NULL
                     AND v.yt_video_id != ''
                     AND v.published_at IS NULL
                   ORDER BY v.uploaded_at DESC""",
            ).fetchall()
            result["orphaned"] = [dict(r) for r in orphaned]
            # Orphaned verification disabled — handled by background _publish_verify_loop()
            # ── 5. Shorts pending (slots for today, not dispatched yet) ──
            # v26: Exclude slots that already have a short_id linked (pre-rendered
            # clip shorts). Those appear in ready_to_upload section (Pendiente subida).
            shorts_pending = conn.execute(
                """SELECT
                    sps.id as slot_id,
                    sps.channel_id,
                    sps.date_key,
                    sps.scheduled_at,
                    sps.target_upload_at,
                    sps.short_type,
                    sps.slot_position,
                    sps.long_slot_position,
                    sps.source_video_id,
                    sps.status,
                    sps.source_mode,
                    sps.created_at as planned_at,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM shorts_planned_slots sps
                   JOIN channels ch ON ch.id = sps.channel_id
                    WHERE sps.date_key >= date('now', 'localtime')
                      AND sps.date_key <= date('now', 'localtime', '+1 day')
                      AND sps.status = 'pending'
                       AND sps.short_id IS NULL
                     ORDER BY sps.scheduled_at ASC""",
            ).fetchall()
            result["shorts"]["pending"] = [dict(r) for r in shorts_pending]

            # ── 5. Shorts generating (running slots with job progress) ──
            shorts_generating = conn.execute(
                """SELECT
                    sps.id as slot_id,
                    sps.channel_id,
                    sps.date_key,
                    sps.scheduled_at,
                    sps.target_upload_at,
                    sps.short_type,
                    sps.slot_position,
                    sps.long_slot_position,
                    sps.source_video_id,
                    sps.status,
                    sps.job_id,
                    sps.source_mode,
                    sps.created_at as planned_at,
                    s.created_at as real_start,
                    gj.status as job_status,
                    gj.progress as job_progress,
                    gj.phase as job_phase,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM shorts_planned_slots sps
                   JOIN channels ch ON ch.id = sps.channel_id
                   LEFT JOIN generation_jobs gj ON gj.id = sps.job_id
                   LEFT JOIN shorts s ON s.id = sps.short_id
                   WHERE sps.status = 'running'
                   ORDER BY sps.scheduled_at ASC""",
            ).fetchall()
            result["shorts"]["generating"] = [dict(r) for r in shorts_generating]

            # ── 6. Shorts completed today ──
            shorts_completed = conn.execute(
                """SELECT
                    sps.id as slot_id,
                    sps.channel_id,
                    sps.date_key,
                    sps.scheduled_at,
                    sps.target_upload_at,
                    sps.short_type,
                    sps.slot_position,
                    sps.long_slot_position,
                    sps.source_video_id,
                    sps.status,
                    sps.short_id,
                    sps.source_mode,
                    sps.created_at as planned_at,
                    s.created_at as real_start,
                    s.published_at as real_publish,
                    s.publish_at as plan_upload,
                    s.actual_published_at,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM shorts_planned_slots sps
                   JOIN channels ch ON ch.id = sps.channel_id
                   LEFT JOIN shorts s ON s.id = sps.short_id
                    WHERE sps.date_key >= date('now', 'localtime')
                      AND sps.date_key <= date('now', 'localtime', '+1 day')
                      AND sps.status = 'completed'
                   ORDER BY sps.scheduled_at ASC""",
            ).fetchall()
            result["shorts"]["completed"] = [dict(r) for r in shorts_completed]

            # ── 6b. Shorts ready to upload (pre-rendered clips waiting for publication time) ──
            # v25: Clips pre-rendered by pre_render_clip_shorts_for_video() after long-form upload.
            # These have a rendered MP4 on disk and need only uploading.
            shorts_ready = conn.execute(
                """SELECT
                    sps.id as slot_id,
                    sps.channel_id,
                    sps.date_key,
                    sps.scheduled_at,
                    sps.target_upload_at,
                    sps.short_type,
                    sps.slot_position,
                    sps.long_slot_position,
                    sps.source_video_id,
                    sps.status,
                    sps.short_id,
                    sps.source_mode,
                    sps.created_at as planned_at,
                    s.title,
                    s.file_path,
                    s.status as short_status,
                    s.created_at as real_start,
                    ch.name as channel_name,
                    ch.slug as channel_slug
                   FROM shorts_planned_slots sps
                   JOIN channels ch ON ch.id = sps.channel_id
                   JOIN shorts s ON s.id = sps.short_id
                    WHERE sps.status = 'pending'
                      AND s.status = 'ready'
                      AND sps.short_id IS NOT NULL
                    ORDER BY sps.target_upload_at ASC""",
            ).fetchall()
            result["shorts"]["ready_to_upload"] = [dict(r) for r in shorts_ready]

            # ── 7. Published in last 24h (both long-form videos & shorts) ──
            published = conn.execute(
                """SELECT id, channel_id, channel_name, channel_slug,
                          title, youtube_id, published_at, content_type,
                          created_at, planned_at, plan_start, plan_upload, plan_publish,
                          real_start, real_end, real_upload, real_publish,
                          source_mode, is_marathon
                   FROM (
                       -- Long-form videos
                       SELECT v.id, v.channel_id,
                              ch.name AS channel_name, ch.slug AS channel_slug,
                              v.titulo_final AS title, v.yt_video_id AS youtube_id,
                              v.published_at, 'video' AS content_type,
                              v.created_at AS created_at,
                              v.generation_started_at AS real_start,
                              v.generation_finished_at AS real_end,
                              v.uploaded_at AS real_upload,
                              v.published_at AS real_publish,
                              v.target_public_at AS plan_publish,
                              v.source_mode,
                              v.is_marathon,
                              ps.scheduled_at AS plan_start,
                              ps.target_upload_at AS plan_upload,
                              ps.created_at AS planned_at
                         FROM videos v
                         JOIN channels ch ON ch.id = v.channel_id
                         LEFT JOIN planned_slots ps ON ps.video_id = v.id
                        WHERE v.privacy_status = 'public'
                          AND v.published_at IS NOT NULL
                          AND v.published_at >= datetime('now', 'localtime', '-1 day')

                        UNION ALL

                       -- Shorts
                       SELECT s.id, s.channel_id,
                              ch2.name AS channel_name, ch2.slug AS channel_slug,
                              s.title AS title, s.youtube_id AS youtube_id,
                              s.published_at,
                              CASE s.type WHEN 'native' THEN 'native' ELSE 'clip' END AS content_type,
                              s.created_at AS created_at,
                              s.created_at AS real_start,
                              NULL AS real_end,
                              s.published_at AS real_upload,
                              s.published_at AS real_publish,
                              COALESCE(sps.target_upload_at, s.publish_at) AS plan_publish,
                              COALESCE(sps.source_mode, 'original') AS source_mode,
                              0 AS is_marathon,
                              sps.scheduled_at AS plan_start,
                              sps.target_upload_at AS plan_upload,
                              sps.created_at AS planned_at
                         FROM shorts s
                         JOIN channels ch2 ON ch2.id = s.channel_id
                         LEFT JOIN shorts_planned_slots sps ON sps.short_id = s.id
                        WHERE s.status = 'published'
                          AND s.published_at IS NOT NULL
                          AND s.published_at >= datetime('now', 'localtime', '-1 day')
                   )
                   ORDER BY published_at DESC""",
            ).fetchall()
            result["published_24h"] = [dict(r) for r in published]

        return result

    def get_completed_videos_today(self, channel_id: int) -> list[dict]:
        """Get completed videos for a channel, ordered by created_at.
        Searches today first; falls back to yesterday if none found today.
        Used by clip shorts dispatch to find source long videos."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, titulo_final, yt_video_id, created_at, status, video_path
                   FROM videos
                   WHERE channel_id = ?
                     AND COALESCE(date(uploaded_at), date(created_at)) = date('now', 'localtime')
                     AND status IN ('uploaded', 'uploaded_private', 'published')
                   ORDER BY created_at ASC""",
                (channel_id,),
            ).fetchall()
        if rows:
            return [dict(r) for r in rows]
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, titulo_final, yt_video_id, created_at, status, video_path
                   FROM videos
                   WHERE channel_id = ?
                     AND COALESCE(date(uploaded_at), date(created_at)) = date('now', '-1 day', 'localtime')
                     AND status IN ('uploaded', 'uploaded_private', 'published')
                   ORDER BY created_at ASC""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    
    def get_completed_videos_today_all_channels(self) -> list[dict]:
        """Get completed videos for ALL channels (today + yesterday as fallback).
        Returns one row per video (earliest created_at per channel wins) so
        the pre-filter correctly marks channels that have ANY recent source video.
        Used by shorts dispatcher to pre-filter which channels have source videos for clips."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, channel_id
                   FROM (
                       SELECT id, channel_id, created_at,
                              ROW_NUMBER() OVER (PARTITION BY channel_id ORDER BY created_at ASC) AS rn
                       FROM videos
                       WHERE COALESCE(date(uploaded_at), date(created_at))
                             IN (date('now', 'localtime'), date('now', '-1 day', 'localtime'))
                         AND status IN ('uploaded', 'uploaded_private', 'published')
                   )
                   WHERE rn = 1
                   ORDER BY channel_id""",
            ).fetchall()
        return [dict(r) for r in rows]
    
    def get_channels_with_pending_clip_slots_today(self) -> list[int]:
        """Get channel IDs that have pending clip slots scheduled for today.
        Used to pre-mark channels that definitely lack source videos for clips."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT DISTINCT sps.channel_id
                   FROM shorts_planned_slots sps
                   WHERE sps.status = 'pending'
                     AND sps.short_type = 'clip'
                     AND sps.date_key = date('now', 'localtime')""",
            ).fetchall()
        return [int(r["channel_id"]) for r in rows]

    def count_shorts_by_status(self, status: str = "pending") -> int:
        """Count ALL short planned slots by status across all dates."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM shorts_planned_slots WHERE status = ?",
                (status,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_earliest_pending_short(self) -> dict | None:
        """Get the earliest pending short slot (by scheduled_at), regardless of lookahead.
        Used for diagnostics: shows how far away the next slot is."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT sps.id, sps.scheduled_at, c.slug as channel_slug
                   FROM shorts_planned_slots sps
                   JOIN channels c ON sps.channel_id = c.id
                   WHERE sps.status = 'pending'
                   ORDER BY sps.scheduled_at ASC LIMIT 1""",
            ).fetchone()
        return dict(row) if row else None

    # ── system_state helpers ───────────────────────────────────

    def get_system_state(self, key: str) -> str | None:
        """Read a key from system_state. Returns None if not found."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def set_system_state(self, key: str, value: str) -> None:
        """Upsert a key-value pair into system_state."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO system_state (key, value, updated_at)
                   VALUES (?, ?, datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value,
                     updated_at = excluded.updated_at""",
                (key, value),
            )
            conn.commit()

    def bump_system_counter(self, key: str, delta: int = 1) -> int:
        """Incrementa un contador entero en system_state y devuelve el nuevo valor.

        Se usa para métricas secundarias del experimento (p. ej. temas
        rechazados por dedup/novedad) sin necesidad de tabla propia.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = ?", (key,)
            ).fetchone()
            try:
                current = int(row["value"]) if row and row["value"] not in (None, "") else 0
            except (TypeError, ValueError):
                current = 0
            new_value = current + delta
            conn.execute(
                """INSERT INTO system_state (key, value, updated_at)
                   VALUES (?, ?, datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value,
                     updated_at = excluded.updated_at""",
                (key, str(new_value)),
            )
            conn.commit()
        return new_value

    def is_channel_spam_blocked(self, channel_id: int) -> bool:
        """Return True if the channel's uploads are blocked by a YouTube spam strike.

        Reads `shorts_spam_blocked_until_<id>` (epoch timestamp). El desbloqueo es
        automático al expirar. Se usa como gate central en upload() para BLOQUEAR
        tanto shorts como vídeos normales durante la penalización.
        """
        if not channel_id:
            return False
        try:
            from api.services.channel_policy import get_channel_strike_state
            return get_channel_strike_state(channel_id, self)["strike_active"]
        except Exception:
            return False  # fail-open ante error transitorio de DB

    # ── Quota exhaustion helpers ────────────────────────────────

    def _channel_project(self, channel_slug: str) -> str:
        """Resolve the GCP project for a channel (lazy import — evita ciclos)."""
        if not channel_slug:
            return "unknown"
        try:
            from api.services.quota_tracker import get_channel_project
            return get_channel_project(channel_slug)
        except Exception:
            return "unknown"

    def set_quota_exhausted(self, channel_slug: str = "") -> None:
        """Record quota exhaustion timestamp (does NOT pause scheduler).

        Generation continues; only uploads and YouTube API calls are blocked.
        Use is_quota_exhausted() / is_quota_exhausted_for_channel() to check,
        not scheduler_paused.

        Fase cuota (ago 2026): circuit breaker PER PROJECT. La cuota de YouTube
        es por proyecto GCP (varios canales pueden compartirlo), así que un 403
        solo debe pausar los canales de ESE proyecto. Se mantiene el flag global
        `quota_exhausted_at` como resumen para la UI y se añade
        `quota_exhausted_{project_id}` con el timestamp del trip de cada proyecto.
        """
        now_iso = datetime.now(_dt_timezone.utc).isoformat()
        self.set_system_state("quota_exhausted_at", now_iso)
        if channel_slug:
            self.set_system_state("quota_exhausted_channel", channel_slug)
            project = self._channel_project(channel_slug)
            if project and project != "unknown":
                self.set_system_state(f"quota_exhausted_{project}", now_iso)

    def is_quota_exhausted(self) -> bool:
        """Check if ANY project breaker is tripped (global summary)."""
        exhausted_at = self.get_system_state("quota_exhausted_at")
        return bool(exhausted_at)

    def is_project_quota_exhausted(self, project_id: str) -> bool:
        """True si el breaker del proyecto concreto está activo.

        Si no se conoce el proyecto, falla a la vista global (fail-safe).
        """
        if not project_id or project_id == "unknown":
            return self.is_quota_exhausted()
        return bool(self.get_system_state(f"quota_exhausted_{project_id}"))

    def is_quota_exhausted_for_channel(self, channel_slug: str) -> bool:
        """True si el proyecto al que pertenece el canal tiene el breaker activo."""
        return self.is_project_quota_exhausted(self._channel_project(channel_slug))

    def all_channels_quota_exhausted(self) -> bool:
        """True si TODOS los canales activos tienen su proyecto agotado.

        Semántica para guards globales (loops): un solo proyecto agotado NO
        debe paralizar el resto del sistema. Devuelve True solo cuando no
        queda ningún canal con proyecto sano.
        """
        if not self.is_quota_exhausted():
            return False
        try:
            channels = self.get_channels(active_only=True) or []
        except Exception:
            channels = []
        for ch in channels:
            slug = ch.get("slug") if isinstance(ch, dict) else None
            if slug and not self.is_quota_exhausted_for_channel(slug):
                return False
        return True

    def backfill_project_quota_breakers(self) -> None:
        """Migración de datos: si existe el breaker global antiguo sin claves
        por proyecto, rellena la clave del proyecto del canal afectado.

        Se llama al arrancar la API para que los trips previos al despliegue
        del breaker por proyecto sigan respetándose.
        """
        try:
            exhausted_at = self.get_system_state("quota_exhausted_at")
            if not exhausted_at:
                return
            channel = self.get_system_state("quota_exhausted_channel") or ""
            if not channel:
                return
            project = self._channel_project(channel)
            if project and project != "unknown":
                self.set_system_state(f"quota_exhausted_{project}", exhausted_at)
        except Exception:
            pass

    def get_exhausted_projects(self) -> list[str]:
        """Lista de project_ids con breaker activo (para diagnóstico/UI)."""
        projects = []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key FROM system_state "
                    "WHERE key LIKE 'quota_exhausted_%' AND value != ''"
                ).fetchall()
            for row in rows:
                key = row["key"]
                if key not in ("quota_exhausted_at", "quota_exhausted_channel"):
                    projects.append(key.removeprefix("quota_exhausted_"))
        except Exception:
            pass
        return projects

    def clear_quota_exhausted(self, project_id: str = "") -> None:
        """Clear quota exhaustion markers (does NOT touch scheduler_paused).

        Fase cuota (ago 2026): acepta un project_id opcional para recuperar
        SOLO ese proyecto GCP (p. ej. tras su reset PT) sin desbloquear los
        demás. Un proyecto recuperado recalcula el resumen global
        (`quota_exhausted_at`) a partir de los proyectos que sigan agotados.

        - project_id dado: borra la clave `quota_exhausted_{project_id}`.
        - project_id vacío: comportamiento legacy (limpia TODO).
        """
        if project_id:
            try:
                self.set_system_state(f"quota_exhausted_{project_id}", "")
            except Exception:
                pass
            self._refresh_quota_exhausted_summary()
            return
        self.set_system_state("quota_exhausted_at", "")
        self.set_system_state("quota_exhausted_channel", "")
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM system_state "
                    "WHERE key LIKE 'quota_exhausted_%' AND key NOT IN "
                    "('quota_exhausted_at', 'quota_exhausted_channel')"
                )
                conn.commit()
        except Exception:
            pass

    def _refresh_quota_exhausted_summary(self) -> None:
        """Recompute the global `quota_exhausted_at` summary from the
        per-project breaker keys (used after clearing a single project)."""
        projects = self.get_exhausted_projects()
        if not projects:
            self.set_system_state("quota_exhausted_at", "")
            self.set_system_state("quota_exhausted_channel", "")
            return
        latest = ""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT value FROM system_state "
                    "WHERE key LIKE 'quota_exhausted_%' AND value != '' "
                    "AND key NOT IN ('quota_exhausted_at', 'quota_exhausted_channel')"
                ).fetchall()
            # ISO-8601 UTC timestamps compare lexicographically == chronologically
            for row in rows:
                if row["value"] and row["value"] > latest:
                    latest = row["value"]
        except Exception:
            pass
        self.set_system_state("quota_exhausted_at", latest or "")

    def get_quota_reset_time(self, project_id: str = "") -> dict:
        """Calculate next YouTube API quota reset (midnight Pacific Time).

        YouTube Data API v3 quota resets at midnight Pacific Time:
          - Summer (PDT, ~Mar-Nov): UTC-7  → reset at 07:00 UTC
          - Winter (PST, ~Nov-Mar):  UTC-8  → reset at 08:00 UTC

        This method auto-detects via a DST heuristic. It adds a 15-minute
        safety buffer to avoid calling the API just before reset.

        Fase cuota (ago 2026): si se pasa `project_id`, calcula el reset a
        partir del timestamp de ESE proyecto (`quota_exhausted_{project_id}`)
        — permite recuperar cada cuenta de forma independiente. Sin project_id
        usa el resumen global (legacy).

        CRITICAL: The reset time is calculated relative to the EXHAUSTION
        timestamp, not relative to `now`. If exhaustion happened on Aug 10
        at 22:00 UTC, the relevant reset is Aug 11 07:00 UTC (PDT midnight).
        Using `now` as the reference would push it to Aug 12 after the reset
        has already passed, causing the recovery loop to never trigger.

        Returns:
            {
                "exhausted": bool,
                "exhausted_at": ISO str | None,
                "reset_at_utc": ISO str,
                "remaining_hours": float,
                "remaining_minutes": int,
                "safety_margin_minutes": int,
            }
            If not exhausted: {"exhausted": False, ... rest is None/0}
        """
        from datetime import datetime, timezone, timedelta

        if project_id:
            exhausted_at_str = self.get_system_state(
                f"quota_exhausted_{project_id}"
            )
        else:
            exhausted_at_str = self.get_system_state("quota_exhausted_at")

        if not exhausted_at_str:
            return {
                "exhausted": False,
                "exhausted_at": None,
                "reset_at_utc": None,
                "remaining_hours": 0,
                "remaining_minutes": 0,
                "safety_margin_minutes": 15,
            }

        now = datetime.now(timezone.utc)

        # Parse exhausted_at timestamp
        try:
            exhausted_at = datetime.fromisoformat(exhausted_at_str)
            if exhausted_at.tzinfo is None:
                exhausted_at = exhausted_at.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            exhausted_at = now

        # Detect DST: mid-Jul is PDT (UTC-7), mid-Jan is PST (UTC-8).
        # YouTube reset is always midnight Pacific Time.
        # Use the month of EXHAUSTION so that if exhaustion crosses
        # a DST boundary, we still pick the right offset.
        exhaust_month = exhausted_at.month
        pt_offset = -7 if 3 <= exhaust_month <= 11 else -8  # PDT or PST
        reset_hour_utc = abs(pt_offset)  # 7 or 8

        # Build midnight PT on the day of exhaustion
        midnight_pt = exhausted_at.replace(
            hour=reset_hour_utc, minute=0, second=0, microsecond=0,
        )
        # If exhaustion was AFTER midnight PT, the next reset is the
        # following day's midnight PT
        if exhausted_at >= midnight_pt:
            midnight_pt += timedelta(days=1)

        remaining_seconds = max(0, (midnight_pt - now).total_seconds())
        safety = 15  # minutes of buffer

        return {
            "exhausted": True,
            "exhausted_at": exhausted_at_str,
            "reset_at_utc": midnight_pt.isoformat(),
            "remaining_hours": round(remaining_seconds / 3600, 1),
            "remaining_minutes": int(remaining_seconds / 60),
            "safety_margin_minutes": safety,
        }

    # ── Social Media Accounts ──────────────────────────────────

    def get_channel_social_accounts(self, channel_id: int) -> list[dict]:
        """Get all social accounts for a channel (passwords still encrypted)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_social_accounts WHERE channel_id = ? ORDER BY platform",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_social_account(self, channel_id: int, platform: str) -> dict | None:
        """Get a single social account by channel and platform."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_social_accounts WHERE channel_id = ? AND platform = ?",
                (channel_id, platform),
            ).fetchone()
        return dict(row) if row else None

    def upsert_social_account(
        self, channel_id: int, platform: str, username: str,
        encrypted_password: str, enabled: bool = True,
        account_email: str = None, account_email_password: str = None,
        account_password: str = None, notes: str = None,
    ) -> bool:
        """Insert or update a social media account credential.

        Identity fields are optional; None values preserve the existing row,
        so callers that only set the API token (e.g. the /test endpoint) never
        clobber identity data.
        """
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM channel_social_accounts WHERE channel_id = ? AND platform = ?",
                (channel_id, platform),
            ).fetchone()
            if existing:
                conn.execute(
                    """UPDATE channel_social_accounts SET
                       username = ?, encrypted_password = ?, enabled = ?,
                       account_email = ?, account_email_password = ?,
                       account_password = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (
                        username if username is not None else existing["username"],
                        encrypted_password if encrypted_password is not None else existing["encrypted_password"],
                        int(enabled) if enabled is not None else existing["enabled"],
                        account_email if account_email is not None else existing["account_email"],
                        account_email_password if account_email_password is not None else existing["account_email_password"],
                        account_password if account_password is not None else existing["account_password"],
                        notes if notes is not None else existing["notes"],
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO channel_social_accounts
                       (channel_id, platform, username, encrypted_password, enabled,
                        account_email, account_email_password, account_password, notes, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                    (channel_id, platform, username, encrypted_password, int(enabled),
                     account_email, account_email_password, account_password, notes),
                )
            conn.commit()
        return True

    def delete_social_account(self, channel_id: int, platform: str) -> bool:
        """Delete a social media account. Returns True if deleted."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM channel_social_accounts WHERE channel_id = ? AND platform = ?",
                (channel_id, platform),
            )
            conn.commit()
            return cursor.rowcount > 0

    def update_social_cookies(self, account_id: int, cookies_json: str) -> None:
        """Update saved browser cookies for a social account."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_social_accounts SET cookies_json = ?, last_login_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (cookies_json, account_id),
            )
            conn.commit()

    def update_social_error(self, account_id: int, error_message: str) -> None:
        """Record the last error for a social account."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_social_accounts SET last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (error_message[:1000], account_id),
            )
            conn.commit()

    def get_enabled_social_accounts(self, channel_id: int) -> list[dict]:
        """Get only enabled social accounts with credentials for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_social_accounts WHERE channel_id = ? AND enabled = 1",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Social Post Log ───────────────────────────────────────

    def create_social_post_log(
        self, video_id: int, channel_id: int, platform: str,
        account_id: int = None, lifecycle_action_id: int = None,
        caption_text: str = None, clip_path: str = None, status: str = "pending",
    ) -> int:
        """Create a log entry for a social media post. Returns the log ID."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO social_post_log
                   (video_id, channel_id, platform, account_id, lifecycle_action_id,
                    caption_text, clip_path, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (video_id, channel_id, platform, account_id, lifecycle_action_id,
                 caption_text, clip_path, status),
            )
            conn.commit()
            return cursor.lastrowid

    def update_social_post_result(
        self, log_id: int, status: str, post_url: str = None,
        post_id: str = None, error_message: str = None,
    ) -> None:
        """Update a social post log with result."""
        with self._connect() as conn:
            fields = ["status = ?"]
            values = [status]
            if post_url is not None:
                fields.append("post_url = ?"); values.append(post_url)
            if post_id is not None:
                fields.append("post_id = ?"); values.append(post_id)
            if error_message is not None:
                fields.append("error_message = ?"); values.append(error_message[:2000])
            if status == "published":
                fields.append("published_at = CURRENT_TIMESTAMP")
            values.append(log_id)
            conn.execute(
                f"UPDATE social_post_log SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()

    # ── video_asset_history helpers (v9 cross-video dedup) ─────

    # ── Platform Videos (v27 cross-platform publishing) ─────

    def create_platform_video(self, video_id: int, channel_id: int, platform: str,
                              status: str = "pending", privacy: str = "public",
                              metadata_json: str = None) -> int:
        """Insert or get an existing platform_videos row. Returns the row id."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO platform_videos
                   (video_id, channel_id, platform, status, privacy, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(video_id, platform) DO UPDATE SET
                   attempts = platform_videos.attempts + 1,
                   status = excluded.status,
                   updated_at = CURRENT_TIMESTAMP""",
                (video_id, channel_id, platform, status, privacy,
                 metadata_json or "{}"),
            )
            conn.commit()
            return cursor.lastrowid

    def update_platform_video(self, record_id: int, **kwargs) -> None:
        """Update a platform_videos row. Supports: status, platform_video_id,
        platform_video_url, error_message, privacy, metadata_json, attempts,
        views, likes, comments, reposts.
        Sets uploaded_at when status='published'."""
        allowed = {"status", "platform_video_id", "platform_video_url",
                   "error_message", "privacy", "metadata_json", "attempts",
                   "views", "likes", "comments", "reposts"}
        fields = []
        values = []
        for k, v in kwargs.items():
            if k in allowed and v is not None:
                fields.append(f"{k} = ?")
                if k == "error_message":
                    values.append(str(v)[:2000])
                else:
                    values.append(v)
        if kwargs.get("status") == "published":
            fields.append("uploaded_at = CURRENT_TIMESTAMP")
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(record_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE platform_videos SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()

    def get_platform_video(self, video_id: int, platform: str) -> dict | None:
        """Get a single platform_videos row."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM platform_videos WHERE video_id = ? AND platform = ?",
                (video_id, platform),
            ).fetchone()
        return dict(row) if row else None

    def get_platform_videos(self, video_id: int) -> list[dict]:
        """Get all platform_videos rows for a video."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM platform_videos WHERE video_id = ? ORDER BY platform",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_video_cross_platform_summary(self, video_id: int) -> dict[str, str]:
        """Return {platform: status} mapping for UI badges."""
        rows = self.get_platform_videos(video_id)
        return {r["platform"]: r["status"] for r in rows}

    def get_channel_platform_stats(self, channel_id: int) -> list[dict]:
        """Get aggregate cross-platform publish stats for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT platform, status, COUNT(*) as count
                   FROM platform_videos
                   WHERE channel_id = ?
                   GROUP BY platform, status
                   ORDER BY platform, status""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_failed_platform_videos(self, channel_id: int, platform: str = None,
                                   max_attempts: int = 3) -> list[dict]:
        """Get platform_videos that failed and are eligible for retry."""
        with self._connect() as conn:
            q = ("SELECT * FROM platform_videos WHERE channel_id = ? "
                 "AND status = 'failed' AND attempts < ?")
            params = [channel_id, max_attempts]
            if platform:
                q += " AND platform = ?"
                params.append(platform)
            rows = conn.execute(q + " ORDER BY created_at DESC", params).fetchall()
        return [dict(r) for r in rows]

    def get_published_platform_videos(self, channel_id: int = None,
                                      platform: str = None) -> list[dict]:
        """Get all platform_videos rows in status 'published' (for stats collection)."""
        with self._connect() as conn:
            q = "SELECT * FROM platform_videos WHERE status = 'published'"
            params: list = []
            if channel_id:
                q += " AND channel_id = ?"
                params.append(channel_id)
            if platform:
                q += " AND platform = ?"
                params.append(platform)
            q += " ORDER BY id ASC"
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    # ── v44: Social redistribution (backlog, pacing, stats) ─────

    def enqueue_redistribution_backlog(self, channel_id: int, platforms: list[str],
                                       video_ids: list[int] = None) -> int:
        """Enqueue published videos as pending platform_videos rows for backfill.

        Only videos already published to YouTube (status='published' or with
        yt_video_id) are enqueued. Existing rows are left untouched, so this is
        idempotent. Returns the number of new pending rows created.
        """
        if not platforms:
            return 0
        created = 0
        with self._connect() as conn:
            if video_ids:
                rows = conn.execute(
                    "SELECT id, yt_video_id FROM videos WHERE channel_id = ? AND id IN ({}) "
                    "ORDER BY id".format(",".join("?" * len(video_ids))),
                    (channel_id, *video_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, yt_video_id FROM videos WHERE channel_id = ? "
                    "AND (status = 'published' OR yt_video_id IS NOT NULL) "
                    "ORDER BY id",
                    (channel_id,),
                ).fetchall()
            for v in rows:
                if not v["yt_video_id"]:
                    continue
                for platform in platforms:
                    exists = conn.execute(
                        "SELECT id FROM platform_videos WHERE video_id = ? AND platform = ?",
                        (v["id"], platform),
                    ).fetchone()
                    if exists:
                        continue
                    # queue_order = insertion order (oldest video first)
                    conn.execute(
                        """INSERT INTO platform_videos
                           (video_id, channel_id, platform, status, privacy, queue_order)
                           VALUES (?, ?, ?, 'pending', 'public', ?)""",
                        (v["id"], channel_id, platform, v["id"]),
                    )
                    created += 1
            conn.commit()
        return created

    def get_redistribution_backlog(self, channel_id: int, platform: str = None,
                                   limit: int = 100) -> list[dict]:
        """Get pending redistribution rows ordered by queue_order (oldest first)."""
        with self._connect() as conn:
            q = ("SELECT * FROM platform_videos WHERE channel_id = ? AND status = 'pending'")
            params: list = [channel_id]
            if platform:
                q += " AND platform = ?"
                params.append(platform)
            q += " ORDER BY queue_order IS NULL, queue_order ASC, id ASC"
            if limit:
                q += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_redistribution_state(self, channel_id: int, platform: str) -> dict | None:
        """Get pacing state for a channel+platform."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM redistribution_state WHERE channel_id = ? AND platform = ?",
                (channel_id, platform),
            ).fetchone()
        return dict(row) if row else None

    def count_platform_published_today(self, channel_id: int, platform: str) -> int:
        """Count platform_videos published to a platform since UTC midnight."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) as c FROM platform_videos
                   WHERE channel_id = ? AND platform = ?
                     AND status = 'published'
                     AND uploaded_at >= datetime('now', 'start of day')""",
                (channel_id, platform),
            ).fetchone()
        return int(row["c"]) if row else 0

    def upsert_redistribution_state(self, channel_id: int, platform: str,
                                    daily_cap: int = None, warmup_until: str = None,
                                    backoff_until: str = None,
                                    last_publish_at: str = None) -> bool:
        """Create or update pacing state for a channel+platform."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM redistribution_state WHERE channel_id = ? AND platform = ?",
                (channel_id, platform),
            ).fetchone()
            if existing:
                fields = ["updated_at = CURRENT_TIMESTAMP"]
                values: list = []
                if daily_cap is not None:
                    fields.append("daily_cap = ?"); values.append(daily_cap)
                if warmup_until is not None:
                    fields.append("warmup_until = ?"); values.append(warmup_until)
                if backoff_until is not None:
                    fields.append("backoff_until = ?"); values.append(backoff_until)
                if last_publish_at is not None:
                    fields.append("last_publish_at = ?"); values.append(last_publish_at)
                values += [channel_id, platform]
                conn.execute(
                    f"UPDATE redistribution_state SET {', '.join(fields)} "
                    "WHERE channel_id = ? AND platform = ?",
                    values,
                )
            else:
                conn.execute(
                    """INSERT INTO redistribution_state
                       (channel_id, platform, daily_cap, warmup_until,
                        backoff_until, last_publish_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (channel_id, platform,
                     daily_cap if daily_cap is not None else 3,
                     warmup_until, backoff_until, last_publish_at),
                )
            conn.commit()
        return True

    def record_platform_video_stats(self, platform_video_id: int, platform: str,
                                    views: int = 0, likes: int = 0,
                                    comments: int = 0, reposts: int = 0) -> None:
        """Insert a stats snapshot + update the latest snapshot on platform_videos."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO platform_video_stats
                   (platform_video_id, platform, views, likes, comments, reposts)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (platform_video_id, platform, views, likes, comments, reposts),
            )
            conn.execute(
                "UPDATE platform_videos SET views=?, likes=?, comments=?, reposts=?, "
                "last_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                (views, likes, comments, reposts, platform_video_id),
            )
            conn.commit()

    def get_platform_video_stats_history(self, platform_video_id: int,
                                         limit: int = 30) -> list[dict]:
        """Get stats time-series for a platform video (most recent first)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM platform_video_stats WHERE platform_video_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (platform_video_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_social_stats(self, channel_id: int) -> list[dict]:
        """Aggregate per-platform stats for a channel (published rows only)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT platform,
                          COUNT(*) as total_published,
                          COALESCE(SUM(views), 0)   as total_views,
                          COALESCE(SUM(likes), 0)   as total_likes,
                          COALESCE(SUM(comments), 0) as total_comments,
                          COALESCE(SUM(reposts), 0)  as total_reposts
                   FROM platform_videos
                   WHERE channel_id = ? AND status = 'published'
                   GROUP BY platform ORDER BY platform""",
                (channel_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_video_social_stats(self, video_id: int) -> list[dict]:
        """Per-platform stats for a single video (published rows with links)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT platform, platform_video_id, platform_video_url, status,
                          views, likes, comments, reposts, uploaded_at
                   FROM platform_videos
                   WHERE video_id = ? ORDER BY platform""",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_channel_videos_social_stats(self, channel_id: int) -> dict:
        """Bulk per-video per-platform stats for a channel (one query).

        Returns {video_id: [{platform, platform_video_id, platform_video_url,
        status, views, likes, comments, reposts, uploaded_at}, ...]} so the
        channel video list can render network stats without N+1 requests.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT video_id, platform, platform_video_id, platform_video_url,
                          status, views, likes, comments, reposts, uploaded_at
                   FROM platform_videos
                   WHERE channel_id = ?
                   ORDER BY video_id, platform""",
                (channel_id,),
            ).fetchall()
        result: dict = {}
        for r in rows:
            result.setdefault(r["video_id"], []).append(dict(r))
        return result

    # ── video_asset_history helpers (v9 cross-video dedup) ─────

    def insert_asset_history(self, video_id: int, file_path: str,
                             source: str, asset_url: str = "") -> None:
        """Record an asset as used for cross-video deduplication."""
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO video_asset_history
                   (video_id, file_path, source, asset_url)
                   VALUES (?, ?, ?, ?)""",
                (video_id, file_path, source, asset_url),
            )
            conn.commit()

    def get_all_used_filenames(self) -> set[str]:
        """Return all filenames ever used (for dedup at fetch time).

        Includes both long-form (video_asset_history) and short
        (short_asset_history) assets so new shorts never reuse images
        or videos already published in previous shorts or long-form videos.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT file_path FROM video_asset_history"
            ).fetchall()
            # Also include short assets (v16 cross-short dedup)
            try:
                short_rows = conn.execute(
                    "SELECT DISTINCT file_path FROM short_asset_history"
                ).fetchall()
            except Exception:
                short_rows = []
        result = {r["file_path"] for r in rows if r["file_path"]}
        result.update(r["file_path"] for r in short_rows if r["file_path"])
        return result

    def insert_short_asset_history(self, short_id: int, channel_id: int,
                                   file_path: str, source: str,
                                   asset_url: str = "") -> None:
        """Record a short asset as used for cross-short deduplication."""
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO short_asset_history
                   (short_id, channel_id, file_path, source, asset_url)
                   VALUES (?, ?, ?, ?, ?)""",
                (short_id, channel_id, file_path, source, asset_url),
            )
            conn.commit()

    def delete_video_asset_history(self, video_id: int) -> int:
        """Delete all history rows for a video. Returns count deleted."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM video_asset_history WHERE video_id = ?",
                (video_id,),
            )
            conn.commit()
            return cursor.rowcount

    # ── channel_insights (v20 — AI self-optimization) ──────────

    def create_insight(self, channel_id: int) -> int:
        """Create a new analysis row with status='processing'. Returns the ID."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO channel_insights (channel_id, status) VALUES (?, 'processing')",
                (channel_id,),
            )
            conn.commit()
            return cursor.lastrowid

    def update_insight_phase(self, insight_id: int, phase: str,
                             raw_patterns: str = None,
                             raw_hypotheses: str = None) -> None:
        """Update current phase and optionally store intermediate LLM output."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET current_phase = ? WHERE id = ?",
                (phase, insight_id),
            )
            if raw_patterns is not None:
                conn.execute(
                    "UPDATE channel_insights SET raw_patterns = ? WHERE id = ?",
                    (raw_patterns, insight_id),
                )
            if raw_hypotheses is not None:
                conn.execute(
                    "UPDATE channel_insights SET raw_hypotheses = ? WHERE id = ?",
                    (raw_hypotheses, insight_id),
                )
            conn.commit()

    def complete_insight(self, insight_id: int, insights_json: str,
                         raw_patterns: str, raw_hypotheses: str,
                         model: str, tokens_in: int, tokens_out: int,
                         duration_ms: int) -> None:
        """Mark analysis as completed and store final results."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE channel_insights SET
                   status = 'completed',
                   current_phase = 'done',
                   insights_json = ?,
                   raw_patterns = ?,
                   raw_hypotheses = ?,
                   model_used = ?,
                   tokens_input = ?,
                   tokens_output = ?,
                   generation_time_ms = ?,
                   generated_at = CURRENT_TIMESTAMP
                 WHERE id = ?""",
                (insights_json, raw_patterns, raw_hypotheses,
                 model, tokens_in, tokens_out, duration_ms,
                 insight_id),
            )
            conn.commit()

    def fail_insight(self, insight_id: int, error_msg: str) -> None:
        """Mark analysis as failed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET status = 'failed', error_msg = ? WHERE id = ?",
                (error_msg, insight_id),
            )
            conn.commit()

    def get_latest_insight(self, channel_id: int) -> dict | None:
        """Return the most recent analysis for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM channel_insights
                   WHERE channel_id = ?
                   ORDER BY id DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_completed_insight(self, channel_id: int) -> dict | None:
        """Return the most recent completed analysis for a channel."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM channel_insights
                   WHERE channel_id = ? AND status = 'completed'
                   ORDER BY id DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_insight(self, insight_id: int) -> dict | None:
        """Return a specific analysis by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_insights WHERE id = ?",
                (insight_id,),
            ).fetchone()
            return dict(row) if row else None

    def mark_insight_applied(self, insight_id: int,
                             applied_by: str = "system") -> None:
        """Mark an insight's recommendations as applied."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET applied_at = CURRENT_TIMESTAMP, applied_by = ? WHERE id = ?",
                (applied_by, insight_id),
            )
            conn.commit()

    def get_channel_insights(self, channel_id: int, limit: int = 10) -> list[dict]:
        """Return recent analyses for a channel."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM channel_insights
                   WHERE channel_id = ?
                   ORDER BY id DESC LIMIT ?""",
                (channel_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_insight_recommendation(self, insight_id: int, rec_id: str,
                                      updates: dict) -> bool:
        """Update a single recommendation inside insights_json. Returns True on success."""
        import json as _json
        with self._connect() as conn:
            row = conn.execute(
                "SELECT insights_json FROM channel_insights WHERE id = ?",
                (insight_id,),
            ).fetchone()
            if not row:
                return False
            raw = row[0]
            try:
                data = _json.loads(raw) if isinstance(raw, str) else dict(raw)
            except (_json.JSONDecodeError, TypeError):
                return False
            recs = data.get("recommendations", [])
            found = False
            for rec in recs:
                if rec.get("id") == rec_id:
                    rec.update(updates)
                    found = True
                    break
            if not found:
                return False
            conn.execute(
                "UPDATE channel_insights SET insights_json = ? WHERE id = ?",
                (_json.dumps(data, ensure_ascii=False), insight_id),
            )
            conn.commit()
            return True

    # ── v20.1: resilience methods ──────────────────────────────────

    def update_insight_heartbeat(self, insight_id: int) -> None:
        """Update heartbeat_at to CURRENT_TIMESTAMP — called every 15s by analysis thread."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
                (insight_id,),
            )
            conn.commit()

    def update_insight_phase_detail(self, insight_id: int, detail: str) -> None:
        """Store sub-phase description text for frontend feedback."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET phase_detail = ? WHERE id = ?",
                (detail, insight_id),
            )
            conn.commit()

    def update_insight_retry(self, insight_id: int, retry_count: int) -> None:
        """Update retry_count for the current analysis attempt."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_insights SET retry_count = ? WHERE id = ?",
                (retry_count, insight_id),
            )
            conn.commit()

    def fail_all_processing_insights(self, reason: str = "Server restart — all threads killed") -> int:
        """Fail ALL rows with status='processing' (called on startup).

        All in-memory threads die on server restart, so any processing row
        is guaranteed dead. Returns number of rows marked as failed.
        """
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE channel_insights SET status = 'failed', error_msg = ? "
                "WHERE status = 'processing'",
                (reason,),
            )
            count = cursor.rowcount
            conn.commit()
            return count

    def is_insight_heartbeat_stale(self, insight_id: int,
                                   stale_seconds: int = 180) -> bool:
        """Check if the insight's heartbeat is older than stale_seconds.

        Returns True if heartbeat is stale (or nonexistent) — meaning the
        analysis thread has died or hung.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT heartbeat_at FROM channel_insights
                   WHERE id = ? AND heartbeat_at IS NOT NULL
                     AND heartbeat_at > datetime('now', ?)""",
                (insight_id, f'-{stale_seconds} seconds'),
            ).fetchone()
            return row is None  # stale if no recent heartbeat found


    # ── Marathon mode (v1.0) ──────────────────────────────────────

    def count_all_awaiting_upload(self) -> int:
        """Count all videos in awaiting_upload status across all channels."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM videos WHERE status='awaiting_upload'"
            ).fetchone()
        return row["cnt"] if row else 0

    def count_all_warming(self) -> int:
        """Count all videos in uploaded_private (warming) status across all channels."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM videos WHERE status='uploaded_private'"
            ).fetchone()
        return row["cnt"] if row else 0

    def count_non_marathon_awaiting_upload(self) -> int:
        """Backlog REAL para disparar maratones: solo no-maratones pendientes de subir.

        Excluye maratones (rompe el bucle de realimentación maratón→backlog→maratón)
        y excluye ``uploaded_private`` (ya subidos, solo esperan publicarse).
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM videos "
                "WHERE status='awaiting_upload' AND COALESCE(is_marathon, 0)=0"
            ).fetchone()
        return row["cnt"] if row else 0

    def get_last_marathon(self, channel_id: int) -> dict | None:
        """Get the last marathon record for a channel.

        Returns dict with {date, status} or None if no marathon recorded.
        """
        raw = self.get_system_state(f"last_marathon_{channel_id}")
        if raw:
            try:
                import json as _mj
                return _mj.loads(raw)
            except Exception:
                return None
        return None

    def record_marathon(self, channel_id: int, status: str) -> None:
        """Record a marathon dispatch for a channel.

        Args:
            channel_id: Channel ID.
            status: One of 'running', 'completed', 'failed'.
        """
        import json as _mj
        from datetime import datetime as _dt

        record = {
            "date": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
            "status": status,
        }
        self.set_system_state(f"last_marathon_{channel_id}", _mj.dumps(record))

    def get_marathon_rotation_order(self) -> list[str]:
        """Get the saved marathon rotation order (list of channel slugs)."""
        raw = self.get_system_state("marathon_rotation_order")
        if raw:
            try:
                import json as _mj
                rotation = _mj.loads(raw)
                if isinstance(rotation, list):
                    return rotation
            except Exception:
                pass
        return []

    def set_marathon_rotation_order(self, order: list[str]) -> None:
        """Save the marathon rotation order to survive API restarts."""
        import json as _mj
        self.set_system_state("marathon_rotation_order", _mj.dumps(order))


def _migrate_v69(conn, logger):
    """Idempotent v69: atomic planned-short publishing.

    Adds the canonical public-publish target for planned shorts and the job
    phase timestamps used to estimate per-channel render+upload lead time.

    ``target_publish_at`` is backfilled from ``target_upload_at`` so existing
    pending slots keep their intended public time. The legacy column is kept
    as an alias for old readers during the transition.
    """
    try:
        sps_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info('shorts_planned_slots')").fetchall()}
        if "target_publish_at" not in sps_cols:
            conn.execute(
                "ALTER TABLE shorts_planned_slots ADD COLUMN target_publish_at TIMESTAMP"
            )
            logger.info("Migration v69: shorts_planned_slots.target_publish_at added")
        conn.execute(
            """UPDATE shorts_planned_slots
                  SET target_publish_at = target_upload_at
                WHERE target_publish_at IS NULL
                  AND target_upload_at IS NOT NULL"""
        )
    except Exception as exc:
        logger.warning("Migration v69 shorts_planned_slots: %s", exc)

    try:
        job_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info('generation_jobs')").fetchall()}
        for col in ("render_finished_at", "upload_started_at", "upload_finished_at"):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE generation_jobs ADD COLUMN {col} TIMESTAMP")
                logger.info("Migration v69: generation_jobs.%s added", col)
    except Exception as exc:
        logger.warning("Migration v69 generation_jobs: %s", exc)

    conn.commit()
    logger.info("Migration v69: atomic planned-short publishing ready")


def _migrate_v71(conn, logger):
    """Idempotent v71 (Fase 4): desglose auditable del ranking editorial.

    Añade a ``content_selection_provenance``:
      - ``signals_json``   desglose de señales (demanda, nicho, editorial...)
      - ``editorial_label`` etiqueta del tipo de tensión elegido
      - ``pilot_group``    pilot | control | disabled (asignación determinista)
    """
    try:
        cols = {row[1] for row in conn.execute(
            "PRAGMA table_info('content_selection_provenance')")}
        if not cols:
            return  # la tabla la crea v67 en el mismo arranque
        additions = (
            ("signals_json", "TEXT"),
            ("editorial_label", "TEXT"),
            ("pilot_group", "TEXT"),
        )
        for col, col_type in additions:
            if col not in cols:
                try:
                    conn.execute(
                        f"ALTER TABLE content_selection_provenance ADD COLUMN {col} {col_type}"
                    )
                    logger.info("Migration v71: provenance.%s added", col)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Migration v71 provenance.%s: %s", col, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Migration v71: %s", exc)


def _migrate_v70(conn, logger):
    """Idempotent v70: franja-first distribution.

    Adds ``franja_dup_index`` so several items may intentionally share the same
    franja (same channel/day) without violating the active-target unique index.
    """
    for table in ("planned_slots", "shorts_planned_slots"):
        try:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}
            if cols and "franja_dup_index" not in cols:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN franja_dup_index INTEGER DEFAULT 0"
                )
                logger.info("Migration v70: %s.franja_dup_index added", table)
        except Exception as exc:
            logger.warning("Migration v70 %s: %s", table, exc)

    try:
        conn.execute("DROP INDEX IF EXISTS uq_active_planned_public_target")
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS uq_active_planned_public_target
               ON planned_slots(channel_id, target_public_at, franja_dup_index)
               WHERE status IN ('pending','running')
                 AND target_public_at IS NOT NULL"""
        )
    except Exception as exc:
        logger.warning("Migration v70 unique index: %s", exc)

    conn.commit()
    logger.info("Migration v70: franja-first duplicate index ready")


def _migrate_v74(conn, logger):
    """Idempotent v74: deterministic thumbnail QC + rendered overlay lines.

    The QC score/issues are persisted so the panel and the packaging audit can
    rank thumbnails without re-opening every image. ``thumbnail_overlay_l1/l2``
    store exactly what was painted (the canonical OverlaySpec), which is what
    the CTR model should attribute against — not the raw title.
    """
    cols = (
        ("thumbnail_qc_score", "INTEGER"),
        ("thumbnail_qc_issues", "TEXT DEFAULT ''"),
        ("thumbnail_pipeline_version", "TEXT DEFAULT ''"),
        ("thumbnail_overlay_l1", "TEXT DEFAULT ''"),
        ("thumbnail_overlay_l2", "TEXT DEFAULT ''"),
    )
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info('videos')")}
        for name, typ in cols:
            if name in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE videos ADD COLUMN {name} {typ}")
                logger.info("Migration v74: videos.%s added", name)
            except sqlite3.OperationalError as exc:
                logger.debug("Migration v74 videos.%s: %s", name, exc)
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v74: videos not present yet (%s)", exc)
    conn.commit()
    logger.info("Migration v74: thumbnail QC metadata ready")


def _migrate_v73(conn, logger):
    """Idempotent v73: soft-niche score/decision stored per video."""
    cols = (
        ("niche_fit_score", "REAL"),
        ("niche_stretch", "INTEGER DEFAULT 0"),
        ("niche_decision", "TEXT DEFAULT ''"),
    )
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info('videos')")}
        for name, typ in cols:
            if name in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE videos ADD COLUMN {name} {typ}")
                logger.info("Migration v73: videos.%s added", name)
            except sqlite3.OperationalError as exc:
                logger.debug("Migration v73 videos.%s: %s", name, exc)
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v73: videos not present yet (%s)", exc)
    conn.commit()
    logger.info("Migration v73: soft-niche metadata ready")


def _migrate_v77(conn, logger):
    """Idempotent v77: semantic niche metadata + experiment cohort.

    * Adds ``niche_pilar`` + ``experiment_cohort`` to ``videos`` and
      ``niche_decision`` / ``niche_fit_score`` / ``niche_stretch`` /
      ``niche_pilar`` / ``experiment_cohort`` to ``shorts``.
    * Creates the persistent semantic-classifier cache table
      ``niche_semantic_cache``.
    * One-shot sealed backfill: every pre-existing entity of canal2-5 is
      marked ``experiment_cohort='legacy'`` (already generated content is kept
      and uploads normally; only NEW content that passes the semantic guard is
      tagged ``experiment``). Non-participants stay ``''``.
    """
    video_cols = (
        ("niche_pilar", "TEXT DEFAULT ''"),
        ("experiment_cohort", "TEXT DEFAULT ''"),
    )
    short_cols = (
        ("niche_decision", "TEXT DEFAULT ''"),
        ("niche_fit_score", "REAL"),
        ("niche_stretch", "INTEGER DEFAULT 0"),
        ("niche_pilar", "TEXT DEFAULT ''"),
        ("experiment_cohort", "TEXT DEFAULT ''"),
    )
    for table, cols in (("videos", video_cols), ("shorts", short_cols)):
        try:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}
            if not existing:
                continue
            for name, typ in cols:
                if name in existing:
                    continue
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
                    logger.info("Migration v77: %s.%s added", table, name)
                except sqlite3.OperationalError as exc:
                    logger.debug("Migration v77 %s.%s: %s", table, name, exc)
        except sqlite3.OperationalError as exc:
            logger.debug("Migration v77: %s not present yet (%s)", table, exc)

    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS niche_semantic_cache (
                   channel_slug TEXT NOT NULL,
                   text_hash TEXT NOT NULL,
                   normalized_text TEXT NOT NULL DEFAULT '',
                   decision TEXT NOT NULL,
                   fit REAL NOT NULL DEFAULT 0,
                   pilar TEXT DEFAULT '',
                   reason TEXT DEFAULT '',
                   created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   PRIMARY KEY (channel_slug, text_hash)
               )"""
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Migration v77: cache table failed: %s", exc)

    try:
        done = conn.execute(
            "SELECT value FROM system_state WHERE key='experiment_cohort_backfill_v1'"
        ).fetchone()
        if not (done and str(done[0]) == "1"):
            from config.growth_experiment import participants as _ge_participants

            slugs = list(_ge_participants())
            placeholders = ",".join("?" * len(slugs))
            rows = conn.execute(
                f"SELECT id FROM channels WHERE slug IN ({placeholders})", slugs
            ).fetchall()
            ids = [r[0] for r in rows]
            if ids:
                ids_ph = ",".join("?" * len(ids))
                v_cur = conn.execute(
                    f"UPDATE videos SET experiment_cohort='legacy' "
                    f"WHERE channel_id IN ({ids_ph}) "
                    f"AND COALESCE(experiment_cohort, '') = ''",
                    ids,
                )
                s_cur = conn.execute(
                    f"UPDATE shorts SET experiment_cohort='legacy' "
                    f"WHERE channel_id IN ({ids_ph}) "
                    f"AND COALESCE(experiment_cohort, '') = ''",
                    ids,
                )
                logger.info(
                    "Migration v77: cohort backfill legacy (videos=%d, shorts=%d)",
                    v_cur.rowcount or 0, s_cur.rowcount or 0,
                )
                # Non-participants must remain '' even if a stray value existed.
                other_ph = ",".join("?" * len(slugs))
                conn.execute(
                    f"UPDATE videos SET experiment_cohort='' "
                    f"WHERE channel_id NOT IN (SELECT id FROM channels WHERE slug IN ({other_ph})) "
                    f"AND experiment_cohort='legacy'",
                    slugs,
                )
            conn.execute(
                "INSERT INTO system_state (key, value) "
                "VALUES ('experiment_cohort_backfill_v1', '1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
            conn.commit()
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v77: cohort backfill skipped (%s)", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Migration v77 cohort backfill: %s", exc)
    conn.commit()
    logger.info("Migration v77: semantic niche metadata + experiment cohort ready")


def _migrate_v78(conn, logger):
    """Idempotent v78: experiment cluster tag (I-12 short -> largo).

    Adds ``experiment_cluster_id`` to ``videos``, ``shorts`` and
    ``topic_demand_candidates``. Additive, nullable/default '', safe to re-run.
    """
    for table in ("videos", "shorts", "topic_demand_candidates"):
        try:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}
            if not existing:
                continue
            if "experiment_cluster_id" in existing:
                continue
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN experiment_cluster_id TEXT DEFAULT ''"
            )
            logger.info("Migration v78: %s.experiment_cluster_id added", table)
        except sqlite3.OperationalError as exc:
            logger.debug("Migration v78 %s: %s", table, exc)
    conn.commit()
    logger.info("Migration v78: experiment cluster tag ready")


def _migrate_v81(conn, logger):
    """Idempotent v81 (dic 2026): ``shorts.script_text``.

    Texto narrado del short, como referencia durable para re-verificar la pista
    del MP4 (``narration_verify.verify_video_audio``) si el marcador ASR se
    pierde. No es destructiva: columna nullable.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info('shorts')")}
        if cols and "script_text" not in cols:
            conn.execute("ALTER TABLE shorts ADD COLUMN script_text TEXT")
            logger.info("Migration v81: shorts.script_text added")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v81 shorts.script_text: %s", exc)
    conn.commit()
    logger.info("Migration v81: shorts script_text ready")


def _migrate_v80(conn, logger):
    """Idempotent v80 (dic 2026): motor de ideas — canales por target y limpieza.

    - ``source_targets.channels_json``: canales a los que aplica un target
      (``[]`` = global; p. ej. los de un canal solo se evalúan para ese canal).
    - Fusiona targets ``rss_generic`` duplicados por la misma URL de feed
      (la clave usaba ``hash()`` de Python, inestable entre procesos): conserva
      el de menor id y borra el resto (config, no datos capturados).
    - Desactiva ``youtube_signal`` (proveedor) y targets obsoletos.
    - Marca ``source_providers.enabled=0`` para ``youtube_signal``.
    """
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info('source_targets')")}
        if cols and "channels_json" not in cols:
            conn.execute("ALTER TABLE source_targets ADD COLUMN channels_json TEXT DEFAULT '[]'")
            logger.info("Migration v80: source_targets.channels_json added")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v80 channels_json: %s", exc)

    # dedupe de targets rss_generic con el mismo feed_url
    try:
        import json as _json
        rows = conn.execute(
            "SELECT id, target_key, params_json, enabled, status FROM source_targets "
            "WHERE source_key='rss_generic' ORDER BY id").fetchall()
        seen: dict[str, int] = {}
        removed = 0
        for row in rows:
            try:
                params = _json.loads(row["params_json"] or "{}")
            except Exception:  # noqa: BLE001
                continue
            url = params.get("feed_url")
            if not url:
                continue
            if url in seen:
                conn.execute("DELETE FROM source_targets WHERE id=?", (row["id"],))
                removed += 1
            else:
                seen[url] = row["id"]
        if removed:
            logger.info("Migration v80: %d targets rss_generic duplicados eliminados", removed)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Migration v80 rss dedupe: %s", exc)

    try:
        conn.execute("UPDATE source_providers SET enabled=0, updated_at=CURRENT_TIMESTAMP "
                     "WHERE source_key='youtube_signal'")
        conn.execute("UPDATE source_targets SET enabled=0, status='DISABLED', "
                     "suspend_reason='disabled_by_operator', updated_at=CURRENT_TIMESTAMP "
                     "WHERE source_key IN ('youtube_signal','discourse_forums') "
                     "AND enabled=1")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v80 disable: %s", exc)
    conn.commit()
    logger.info("Migration v80: ideas targets cleanup ready")


def _migrate_v79(conn, logger):
    """Idempotent v79: motor multifuente de ideas (dic 2026).

    Tablas nuevas (aditivas, ``IF NOT EXISTS``), columna ``raw_content.idea_id``
    y estados del banco de ideas. No toca datos existentes; rollback = ignorar
    las tablas nuevas (el puente con guiones se apaga con IDEA_ENGINE_MODE=off).
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS source_providers (
            source_key TEXT PRIMARY KEY,
            name TEXT,
            source_type TEXT,
            connector_version TEXT,
            priority INTEGER DEFAULT 100,
            capabilities_json TEXT DEFAULT '{}',
            access_policy TEXT DEFAULT '',
            requires_credentials INTEGER DEFAULT 0,
            enabled INTEGER DEFAULT 1,
            config_json TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS source_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL,
            target_key TEXT NOT NULL,
            label TEXT,
            base_url TEXT,
            params_json TEXT DEFAULT '{}',
            language TEXT,
            country TEXT,
            themes_json TEXT DEFAULT '[]',
            interval_minutes INTEGER DEFAULT 180,
            max_pages INTEGER DEFAULT 2,
            max_items INTEGER DEFAULT 30,
            enabled INTEGER DEFAULT 1,
            status TEXT DEFAULT 'UNVERIFIED',
            suspend_reason TEXT,
            terms_reviewed_at TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source_key, target_key)
        );
        CREATE TABLE IF NOT EXISTS source_runs (
            run_id TEXT PRIMARY KEY,
            source_key TEXT NOT NULL,
            target_key TEXT,
            schedule_key TEXT,
            connector_version TEXT,
            mode TEXT,
            started_at TEXT,
            finished_at TEXT,
            deadline_at TEXT,
            status TEXT,
            cursor_in TEXT,
            cursor_out TEXT,
            requests INTEGER DEFAULT 0,
            bytes INTEGER DEFAULT 0,
            elapsed_ms INTEGER DEFAULT 0,
            http_codes_json TEXT DEFAULT '[]',
            raw_count INTEGER DEFAULT 0,
            valid_count INTEGER DEFAULT 0,
            rejected_count INTEGER DEFAULT 0,
            new_count INTEGER DEFAULT 0,
            updated_count INTEGER DEFAULT 0,
            duplicates_count INTEGER DEFAULT 0,
            quota_remaining INTEGER,
            retry_after_sec REAL,
            error_code TEXT,
            error_message TEXT,
            config_version TEXT,
            correlation_id TEXT,
            meta_json TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_source_runs_source_started
            ON source_runs(source_key, started_at DESC);
        CREATE TABLE IF NOT EXISTS source_health (
            source_key TEXT NOT NULL,
            target_key TEXT NOT NULL DEFAULT '',
            status TEXT DEFAULT 'UNVERIFIED',
            last_success_at TEXT,
            last_failure_at TEXT,
            last_useful_at TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            cooldown_until TEXT,
            breaker_state TEXT DEFAULT 'CLOSED',
            last_error_code TEXT,
            last_error_message TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source_key, target_key)
        );
        CREATE TABLE IF NOT EXISTS source_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL,
            source_instance TEXT NOT NULL DEFAULT '',
            external_id TEXT NOT NULL,
            canonical_url TEXT,
            external_url TEXT,
            content_type TEXT,
            title TEXT,
            description TEXT,
            language TEXT,
            published_at TEXT,
            updated_at TEXT,
            first_seen_at TEXT,
            last_seen_at TEXT,
            observed_at TEXT,
            community_key TEXT,
            source_category TEXT,
            source_tags_json TEXT DEFAULT '[]',
            metrics_json TEXT DEFAULT '{}',
            raw_metrics_json TEXT DEFAULT '{}',
            metrics_available_json TEXT DEFAULT '[]',
            rights_policy TEXT,
            access_method TEXT,
            flags_json TEXT DEFAULT '[]',
            source_run_id TEXT,
            content_fingerprint TEXT,
            provider_metadata_json TEXT DEFAULT '{}',
            cluster_id INTEGER,
            first_run_id TEXT,
            schema_version INTEGER DEFAULT 1,
            UNIQUE(source_key, source_instance, external_id)
        );
        CREATE INDEX IF NOT EXISTS idx_source_items_canonical_url ON source_items(canonical_url);
        CREATE INDEX IF NOT EXISTS idx_source_items_fingerprint ON source_items(content_fingerprint);
        CREATE INDEX IF NOT EXISTS idx_source_items_observed ON source_items(observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_source_items_cluster ON source_items(cluster_id);
        CREATE TABLE IF NOT EXISTS source_item_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            run_id TEXT NOT NULL,
            metrics_json TEXT DEFAULT '{}',
            provider_rank INTEGER,
            status TEXT,
            UNIQUE(item_id, run_id)
        );
        CREATE TABLE IF NOT EXISTS source_http_cache (
            cache_key TEXT PRIMARY KEY,
            etag TEXT,
            last_modified TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS topic_clusters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cluster_key TEXT UNIQUE,
            label TEXT,
            keywords_json TEXT DEFAULT '[]',
            source_families_json TEXT DEFAULT '[]',
            first_seen_at TEXT,
            last_seen_at TEXT,
            item_count INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS idea_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER,
            cluster_id INTEGER,
            format TEXT DEFAULT 'long',
            source_key TEXT,
            title TEXT,
            premise TEXT,
            angle TEXT,
            summary TEXT,
            theme TEXT,
            subtheme TEXT,
            language_output TEXT,
            language_source TEXT,
            kind TEXT DEFAULT 'evergreen',
            working_title TEXT,
            dossier_json TEXT DEFAULT '{}',
            features_json TEXT DEFAULT '{}',
            score REAL,
            score_version TEXT,
            score_coverage REAL,
            explanation_json TEXT DEFAULT '{}',
            status TEXT DEFAULT 'SCORED',
            reject_reason TEXT,
            fingerprint TEXT,
            reserved_job_id TEXT,
            lease_until TEXT,
            reserved_at TEXT,
            raw_content_id INTEGER,
            script_id INTEGER,
            video_id INTEGER,
            config_version TEXT,
            first_seen_at TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expiry_at TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(channel_id, fingerprint, format)
        );
        CREATE INDEX IF NOT EXISTS idx_ideas_channel_status
            ON idea_candidates(channel_id, status, score DESC);
        CREATE INDEX IF NOT EXISTS idx_ideas_expiry ON idea_candidates(expiry_at);
        CREATE TABLE IF NOT EXISTS idea_source_links (
            idea_id INTEGER NOT NULL,
            source_item_id INTEGER NOT NULL,
            contribution TEXT DEFAULT 'DISCOVERY',
            source_key TEXT,
            PRIMARY KEY (idea_id, source_item_id)
        );
        CREATE TABLE IF NOT EXISTS idea_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id INTEGER NOT NULL,
            reference_id TEXT,
            url TEXT,
            publisher TEXT,
            accessed_at TEXT,
            reference_type TEXT DEFAULT 'secondary',
            supports_claim_ids_json TEXT DEFAULT '[]',
            limitations_json TEXT DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS idea_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id INTEGER NOT NULL,
            claim_id TEXT,
            status TEXT DEFAULT 'needs_evidence',
            summary TEXT
        );
        CREATE TABLE IF NOT EXISTS idea_state_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idea_id INTEGER NOT NULL,
            from_state TEXT,
            to_state TEXT,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info('raw_content')")}
        if cols and "idea_id" not in cols:
            conn.execute("ALTER TABLE raw_content ADD COLUMN idea_id INTEGER DEFAULT NULL")
            logger.info("Migration v79: raw_content.idea_id added")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v79 raw_content.idea_id: %s", exc)
    conn.commit()
    logger.info("Migration v79: motor de ideas tables ready")


def _migrate_v72(conn, logger):
    """Idempotent v72 (P01): final-scene identity + media selection provenance.

    P00 found that ``video_scenes`` was indexed by block while media assets
    were indexed by final scene, making it impossible to answer "why did THIS
    asset appear over THIS narration fragment?".  This migration adds the
    explicit final-scene identity columns (non-destructive, nullable) and the
    ``media_selection_decisions`` audit table.

    The columns are additive and nullable: existing rows and existing readers
    keep working, and the migration is safe to re-run.
    """
    scene_columns = (
        ("block_idx", "INTEGER"),
        ("final_scene_idx", "INTEGER"),
        ("parent_scene_idx", "INTEGER"),
        ("media_request_id", "TEXT"),
        ("narration_fragment", "TEXT"),
        ("selector_version", "TEXT"),
        ("selection_status", "TEXT"),
    )
    try:
        existing = {row[1] for row in conn.execute("PRAGMA table_info('video_scenes')")}
        if existing:
            for column, col_type in scene_columns:
                if column in existing:
                    continue
                try:
                    conn.execute(
                        f"ALTER TABLE video_scenes ADD COLUMN {column} {col_type}"
                    )
                    logger.info("Migration v72: video_scenes.%s added", column)
                except sqlite3.OperationalError as exc:
                    logger.debug("Migration v72 video_scenes.%s: %s", column, exc)
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v72: video_scenes not present yet (%s)", exc)

    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS media_selection_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id INTEGER,
                channel_id INTEGER,
                scene_idx INTEGER,
                block_idx INTEGER,
                parent_scene_idx INTEGER,
                media_request_id TEXT,
                origin TEXT,
                narration_fragment TEXT,
                selector_version TEXT,
                status TEXT,
                threshold REAL DEFAULT 0.0,
                final_score REAL DEFAULT 0.0,
                rejection_reason TEXT,
                fallback_used INTEGER DEFAULT 0,
                fallback_reason TEXT,
                scene_spec_json TEXT,
                queries_json TEXT,
                providers_json TEXT,
                candidates_json TEXT,
                rejected_json TEXT,
                winner_json TEXT,
                winner_provider TEXT,
                winner_url TEXT,
                candidate_count INTEGER DEFAULT 0,
                download_attempts_json TEXT,
                timing_ms REAL DEFAULT 0.0,
                cost_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_msd_video_scene
                ON media_selection_decisions(video_id, scene_idx);
            CREATE INDEX IF NOT EXISTS idx_msd_scene_created
                ON media_selection_decisions(scene_idx, created_at DESC);
            """
        )
    except sqlite3.OperationalError as exc:
        logger.warning("Migration v72 media_selection_decisions: %s", exc)

    # Existing DBs that already ran the first v72 revision keep the table;
    # add the reconciliation column explicitly (idempotent).
    try:
        msd_cols = {
            row[1] for row in conn.execute(
                "PRAGMA table_info('media_selection_decisions')"
            ).fetchall()
        }
        if msd_cols and "media_request_id" not in msd_cols:
            conn.execute(
                "ALTER TABLE media_selection_decisions ADD COLUMN media_request_id TEXT"
            )
            logger.info("Migration v72: media_selection_decisions.media_request_id added")
    except sqlite3.OperationalError as exc:
        logger.debug("Migration v72 media_request_id: %s", exc)

    conn.commit()
    logger.info("Migration v72: P01 scene identity + selection provenance ready")

    # ── Migration v75: fuente única de cadencia (nov 2026) ──────────
    # Los caps de publicación vivían en config_json (espejo del panel), en
    # system_state["channel_delivery_policy_N"] (política explícita legacy) y
    # en channel_delivery_state.override_json (lo que leía el motor). El panel
    # escribía en el primero y el motor leía el tercero → valores descuadrados.
    # Se consolida en override_json y se fijan los objetivos del operador
    # (2 long-forms y 3 shorts por canal y día).
    try:
        _done = conn.execute(
            "SELECT value FROM system_state WHERE key='migration_v75_cadence_done'"
        ).fetchone()
        if _done and str(_done[0]) == "1":
            logger.debug("Migration v75: ya aplicada")
            raise StopIteration
        TARGET_LONGS = int(os.getenv("MIGRATE_V75_LONGS_PER_DAY", "2") or 2)
        TARGET_SHORTS = int(os.getenv("MIGRATE_V75_SHORTS_PER_DAY", "3") or 3)
        # Canales de producción a los que se les fija el objetivo del operador.
        PRODUCTION_SLUGS = {"canal2", "canal3", "canal4", "canal5"}
        channels = conn.execute(
            "SELECT id, slug, config_json FROM channels WHERE COALESCE(active,1)=1"
        ).fetchall()
        for ch in channels:
            if (ch["slug"] or "") == "test":
                continue
            try:
                cfg = json.loads(ch["config_json"] or "{}")
            except (json.JSONDecodeError, TypeError):
                cfg = {}
            row = conn.execute(
                "SELECT override_json FROM channel_delivery_state WHERE channel_id=?",
                (ch["id"],),
            ).fetchone()
            try:
                override = json.loads((row["override_json"] if row else None) or "{}")
            except (json.JSONDecodeError, TypeError):
                override = {}
            if not isinstance(override, dict):
                override = {}

            legacy_policy = {}
            raw_policy = conn.execute(
                "SELECT value FROM system_state WHERE key=?",
                (f"channel_delivery_policy_{ch['id']}",),
            ).fetchone()
            if raw_policy and raw_policy["value"]:
                try:
                    legacy_policy = json.loads(raw_policy["value"]) or {}
                except (json.JSONDecodeError, TypeError):
                    legacy_policy = {}

            def _pick(key, *fallbacks, default=None):
                for source in (override, legacy_policy, cfg):
                    if isinstance(source, dict) and source.get(key) not in (None, ""):
                        try:
                            return max(0, int(float(source[key])))
                        except (TypeError, ValueError):
                            continue
                for key_fb in fallbacks:
                    for source in (override, legacy_policy, cfg):
                        if isinstance(source, dict) and source.get(key_fb) not in (None, ""):
                            try:
                                return max(0, int(float(source[key_fb])))
                            except (TypeError, ValueError):
                                continue
                return default

            # Objetivo del operador (nov 2026): 2 longs / 3 shorts en TODOS los
            # canales de producción, aunque tuvieran un override anterior más
            # conservador (p.ej. canal2 en 1/día). Es una migración de una sola
            # pasada: el marcador evita pisar cambios posteriores del panel.
            if (ch["slug"] or "") in PRODUCTION_SLUGS:
                override["public_videos_per_day"] = TARGET_LONGS
                override["native_shorts_per_day"] = TARGET_SHORTS
            else:
                if "public_videos_per_day" not in override and "longs_per_day" not in override:
                    override["public_videos_per_day"] = TARGET_LONGS
                if "native_shorts_per_day" not in override:
                    override["native_shorts_per_day"] = TARGET_SHORTS
            override.pop("longs_per_day", None)

            gen = _pick("longform_generation_per_day")
            if gen is not None and "longform_generation_per_day" not in override:
                override["longform_generation_per_day"] = gen

            conn.execute(
                "INSERT INTO channel_delivery_state (channel_id, state, override_json) "
                "VALUES (?, 'normal', ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET override_json=excluded.override_json",
                (ch["id"], json.dumps(override, ensure_ascii=False)),
            )

            # Maratones: canal3 (slug 'canal3') se habilita para poder drenar la
            # cola con maratones durante el modo drenaje. La DB manda sobre el .py.
            if (ch["slug"] or "") in ("canal3", "canal4", "canal5"):
                cfg = dict(cfg or {})
                cfg["MARATHON_ENABLED"] = True
                conn.execute(
                    "UPDATE channels SET config_json=? WHERE id=?",
                    (json.dumps(cfg, ensure_ascii=False), ch["id"]),
                )
        conn.execute(
            "INSERT INTO system_state (key, value) VALUES ('migration_v75_cadence_done','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.commit()
        logger.info("Migration v75: cadencia unificada en override_json (2 longs / 3 shorts)")
    except StopIteration:
        pass
    except Exception as exc:  # noqa: BLE001 — no bloquear el arranque
        logger.warning("Migration v75 cadencia unificada: %s", exc)

    # ── Migration v76: egress default-deny por grupos (dic 2026) ─────
    # Todo canal que no esté en la lista cerrada de canales legacy pasa a ser
    # gestionado (aislado por su gateway). Los canales nuevos se marcan con su
    # grupo y su cuenta de salida; mientras no tengan gateway se quedan en
    # 'pending' y no pueden operar contra YouTube/Google.
    try:
        _done = conn.execute(
            "SELECT value FROM system_state WHERE key='migration_v76_egress_groups_done'"
        ).fetchone()
        if _done and str(_done[0]) == "1":
            raise StopIteration

        from api.services.egress_policy import local_channels

        # Asignación inicial de grupos por cuenta de salida (2 canales/cuenta).
        GROUP_ASSIGNMENT = {
            "canal6": ("A", "cuenta-A"),
            "canal7": ("A", "cuenta-A"),
            "canal8": ("B", "cuenta-B"),
            "canal9": ("B", "cuenta-B"),
        }
        legacy = local_channels()
        rows = conn.execute(
            "SELECT id, slug, egress_managed, egress_group, egress_account, "
            "COALESCE(active,1) AS active FROM channels"
        ).fetchall()
        changed = 0
        for r in rows:
            slug = str(r["slug"] or "")
            if not slug or slug in legacy:
                continue
            group, account = GROUP_ASSIGNMENT.get(slug, ("", ""))
            fields = ["egress_managed = 1"]
            values: list = []
            if group and not (r["egress_group"] or ""):
                fields.append("egress_group = ?")
                values.append(group)
            if account and not (r["egress_account"] or ""):
                fields.append("egress_account = ?")
                values.append(account)
            if not r["egress_managed"]:
                fields.append("egress_status = 'pending'")
            values.append(r["id"])
            conn.execute(
                f"UPDATE channels SET {', '.join(fields)}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE id = ?",
                values,
            )
            changed += 1
        conn.execute(
            "INSERT INTO system_state (key, value) VALUES ('migration_v76_egress_groups_done','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.commit()
        logger.info("Migration v76: %d canal(es) marcados como gestionados (default-deny)", changed)
    except StopIteration:
        pass
    except Exception as exc:  # noqa: BLE001 — no bloquear el arranque
        logger.warning("Migration v76 egress default-deny: %s", exc)

