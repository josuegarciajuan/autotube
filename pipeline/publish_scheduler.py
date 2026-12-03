"""Publish Scheduler — Calcula la hora pico óptima para publicar cada vídeo.

Algoritmo en dos fases:
1. Heurística por nicho + país: tabla base de horas recomendadas según el tema y zona.
2. Auto-ajuste con histórico: si hay datos de rendimiento (video_stats_history),
   desplaza la hora hacia la franja que históricamente ha dado mejor rendimiento
   para ese canal.
"""

import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Optional
import pytz
from api.time_utils import local_to_utc, parse_utc

logger = logging.getLogger(__name__)

# ── Heurística por nicho ──────────────────────────────────────────
# Fuente: benchmarks de YouTube (Social Blade, TubeBuddy, Metricool).
# Las horas se refieren a la hora LOCAL del público objetivo.
# Claves: match del SEO_PRIMARY_KEYWORD contra palabras clave de cada nicho.

NICHO_PEAK_HOURS = {
    "misterio_paranormal": {
        "keywords": [
            "milagro", "misterio", "inexplicable", "paranormal", "fantasma",
            "fenómeno", "casualidad", "coincidencia", "sincronía", "destino",
            "conspiración", "ovni", "extraterrestre", "profecía", "premonición",
            "secreto", "oculto", "enigma", "leyenda", "maldición",
        ],
        "peak_hour": 21,       # 9 PM — consumo nocturno de misterio
        "secondary_peaks": [14, 17, 20],  # sobremesa, media tarde, pre-prime (sin madrugada)
        "peak_day": "daily",
        "note": "El contenido de misterio tiene pico nocturno (20-23h)."
               " Las notificaciones previas al prime time (21h) maximizan CTR.",
    },
    "historia_documental": {
        "keywords": [
            "historia", "civilización", "documental", "antiguo", "arqueología",
            "expedición", "explorador", "descubrimiento", "ruinas", "imperio",
            "culturas", "perdida", "olvidada", "tumba", "pirámide",
        ],
        "peak_hour": 20,       # 8 PM — franja documental vespertina
        "secondary_peaks": [11, 14, 17],  # mañana-tarde, sobremesa, media tarde
        "peak_day": "weekend",
        "note": "Documentales funcionan mejor en fin de semana tarde (18-21h).",
    },
    "noticias_actualidad": {
        "keywords": [
            "noticia", "actualidad", "última hora", "política", "economía",
            "breaking", "urgente", "análisis",
        ],
        "peak_hour": 12,       # Mediodía
        "secondary_peaks": [7, 19, 22],  # mañana, tarde-noche, noche
        "peak_day": "weekday",
        "note": "Noticias/actualidad pico al mediodía y a las 19h.",
    },
    "educacion_ciencia": {
        "keywords": [
            "ciencia", "física", "matemáticas", "biología", "química",
            "experimento", "explicación", "teoría", "aprender", "curiosidad",
            "dato curioso", "sabías que", "educación",
        ],
        "peak_hour": 18,       # 6 PM — después del trabajo/escuela
        "secondary_peaks": [10, 14, 21],  # media mañana, sobremesa, noche
        "peak_day": "daily",
        "note": "Contenido educativo pico 17-19h y fines de semana.",
    },
    "entretenimiento_general": {
        "keywords": [],
        "peak_hour": 20,       # 8 PM — default prime time
        "secondary_peaks": [12, 15, 22],  # mediodía, media tarde, noche
        "peak_day": "daily",
        "note": "Entretenimiento general: prime time 20-22h.",
    },
}

# ── Por país/región: offset UTC para convertir hora local → UTC ──
# NOTE: This table is currently unused by active code. All timezone
# conversions use pytz.timezone(channel_config.PUBLISH_TIMEZONE) instead.
COUNTRY_UTC_OFFSETS = {
    # Latinoamérica
    "mx": -6, "ar": -3, "co": -5, "pe": -5, "cl": -4, "ve": -4,
    "ec": -5, "bo": -4, "py": -4, "uy": -3, "pa": -5, "cr": -6,
    "sv": -6, "gt": -6, "hn": -6, "ni": -6, "do": -4, "pr": -4,
    "cu": -5,
    # España
    "es": +2,  # CEST en verano, +1 en invierno
    # US
    "us": -5,  # ET; considerar -8 para PT
}

# ── Variación permitida respecto al pico detectado por histórico ──
HISTORY_SHIFT_MAX_HOURS = 2.5  # Máximo desplazamiento respecto a la heurística
HISTORY_MIN_DATA_POINTS = 3    # Mínimos puntos de datos para confiar en histórico
# v10.1: Mínimo de horas entre publicaciones del mismo canal.
# ago 2026 (antiban): 3h → 24h. El gap de 3h permitía hasta 8 publicaciones/día
# del mismo canal (la ráfaga que alimentó los strikes de spam de ago-2026).
# 24h = máx 1 publicación/día, el techo antiban (ver gradual_resume). El tope
# diario real lo refuerza el repack con MAX_LONGFORM_PUBLISH_PER_DAY.
SAME_CHANNEL_PUBLISH_GAP_HOURS = 24


def _same_channel_publish_gap_hours(db=None, channel_id=None) -> int:
    """Gap mínimo entre publicaciones del mismo canal (horas).

    Fuente: perfil central de pacing (``same_channel_publish_gap_h``), con
    fallback a la constante antiban. El perfil es el switch central "strike
    mode": relajar los strikes = cambiar el perfil y todo se reajusta.
    """
    try:
        if db is not None and channel_id is not None:
            from api.services.channel_policy import policy_value
            return int(policy_value(channel_id, "same_channel_publish_gap_h", db=db,
                                    default=SAME_CHANNEL_PUBLISH_GAP_HOURS))
    except Exception:
        pass
    try:
        from api.services.pacing_profile import get_pacing_value
        return int(get_pacing_value(
            "same_channel_publish_gap_h",
            default=SAME_CHANNEL_PUBLISH_GAP_HOURS,
            db=db,
        ))
    except Exception:
        return SAME_CHANNEL_PUBLISH_GAP_HOURS

# ── Antelación máxima de publicación (clamp "no tan lejano") ──
# (ago 2026): los vídeos subidos como private con publishAt heredan el
# target_public_at del slot planificado, que puede estar a días vista
# (horizonte de planning 7d + lead boost). Sin clamp, un vídeo subido hoy
# se queda "calentando" (uploaded_private) hasta su día de publicación.
# Con este límite, si al SUBIR el target_public_at está más allá de
# MAX_PUBLISH_AT_AHEAD_HOURS, se recalcula al siguiente pico (o ahora+warmup),
# de modo que un vídeo nunca espera más de este margen en privado.
MAX_PUBLISH_AT_AHEAD_HOURS = 24

# Seguridad anti-patología para el clamp: el resultado NUNCA supera este margen
# (5 días), aunque la resolución de colisiones haya empujado más allá. No es un
# objetivo: el espaciado real lo garantiza la resolución de colisiones / repack.
MAX_PUBLISH_AHEAD_SAFETY_HOURS = 120
# Collision resolution must remain bounded even when stale rows form a long
# chain.  The caller may replan the remaining collision separately; never
# manufacture an effectively unreachable publish date here.
MAX_COLLISION_SHIFT_HOURS = MAX_PUBLISH_AHEAD_SAFETY_HOURS


def detect_niche(keywords: list[str]) -> str:
    """Detecta el nicho del canal a partir de sus keywords SEO.

    Devuelve la clave del nicho más probable ('misterio_paranormal', etc.)
    o 'entretenimiento_general' como fallback.
    """
    if not keywords:
        return "entretenimiento_general"

    keyword_lower = " ".join(keywords).lower()
    best_niche = "entretenimiento_general"
    best_score = 0

    for niche_id, niche_data in NICHO_PEAK_HOURS.items():
        score = sum(1 for kw in niche_data["keywords"] if kw.lower() in keyword_lower)
        if score > best_score:
            best_score = score
            best_niche = niche_id

    if best_score == 0:
        logger.debug("No niche match — using entertainment general")
    else:
        logger.debug("Detected niche '%s' (score=%d)", best_niche, best_score)

    return best_niche


def get_channel_peak_info(config_or_dict) -> dict:
    """Obtener la(s) franja(s) pico efectiva(s) de un canal sin agendar nada.

    Prioridad: config.PUBLISH_TARGET_HOUR > heurística del nicho > historial > default.
    Usable desde el planning, la UI y el uploader.

    Args:
        config_or_dict: objeto de config (SimpleNamespace) o dict con keys:
            SEO_PRIMARY_KEYWORD, SEO_SECONDARY_KEYWORDS, PUBLISH_TARGET_HOUR,
            PUBLISH_TIMEZONE, PUBLISH_JITTER_MIN, PUBLISH_WARMUP_MIN

    Returns:
        {
            "peak_hour": int,           # hora principal (local)
            "secondary_peaks": [int],   # picos secundarios por orden
            "jitter_min": int,
            "timezone": str,
            "warmup_min": int,
            "source": "config"|"heuristic",
            "niche": str,
        }
    """
    # Normalize to dict
    cfg = config_or_dict
    if not isinstance(cfg, dict):
        cfg = {k: v for k, v in vars(config_or_dict).items() if not k.startswith("_")}

    primary_kw = cfg.get("SEO_PRIMARY_KEYWORD", "") or cfg.get("seo_primary_keyword", "")
    secondary_kws = cfg.get("SEO_SECONDARY_KEYWORDS", []) or cfg.get("seo_secondary_keywords", [])
    target_hour = cfg.get("PUBLISH_TARGET_HOUR")
    if target_hour is None:
        target_hour = cfg.get("publish_target_hour")
    jitter = cfg.get("PUBLISH_WINDOW_SPREAD_MIN")
    if jitter is None:
        jitter = cfg.get("publish_window_spread_min")
    if jitter is None:
        jitter = cfg.get("PUBLISH_JITTER_MIN", cfg.get("publish_jitter_min", 20))
    warmup = cfg.get("PUBLISH_WARMUP_MIN", 120) or cfg.get("publish_warmup_min", 120)
    tz_str = cfg.get("PUBLISH_TIMEZONE", "Europe/Madrid") or cfg.get("publish_timezone", "Europe/Madrid")

    all_keywords = [primary_kw] if primary_kw else []
    if secondary_kws:
        all_keywords.extend(secondary_kws)

    niche = detect_niche(all_keywords)
    niche_data = NICHO_PEAK_HOURS.get(niche, NICHO_PEAK_HOURS["entretenimiento_general"])

    if target_hour is not None:
        peak = int(target_hour)
        source = "config"
        secondary = niche_data.get("secondary_peaks", [])
    else:
        peak = niche_data["peak_hour"]
        source = "heuristic"
        secondary = niche_data.get("secondary_peaks", [])

    # Ensure peak is not duplicated in secondary
    secondary = [h for h in secondary if h != peak]

    return {
        "peak_hour": peak,
        "secondary_peaks": secondary,
        "jitter_min": jitter,
        "timezone": tz_str,
        "warmup_min": warmup,
        "source": source,
        "niche": niche,
    }


def get_peak_windows(config_or_dict, n: int = 1) -> list[tuple]:
    """Devuelve las n mejores franjas (hora, peso, nombre) para distribuir n vídeos/día.

    Usa el pico principal primero, luego picos secundarios. Si necesita más,
    reutiliza el principal con offsets (±1h, ±2h).

    Returns:
        Lista de (start_hour, end_hour, weight, name) al estilo de SPAIN_UPLOAD_WINDOWS.
    """
    info = get_channel_peak_info(config_or_dict)
    peak = info["peak_hour"]
    secondary = info["secondary_peaks"]

    windows = []
    priority_hours = [peak] + [h for h in secondary if h != peak]

    for i in range(n):
        if i < len(priority_hours):
            h = priority_hours[i]
            name = "pico principal" if h == peak else f"pico secundario {i}"
            weight = 3 if h == peak else (2 if i < 3 else 1)
        else:
            # Overflow: offset from peak (±1h, ±2h...)
            offset_idx = i - len(priority_hours) + 1
            h = (peak + offset_idx) % 24
            name = f"pico+{offset_idx}h"
            weight = 1

        start_h = max(0, h - 1)
        end_h = min(23, h + 1)
        windows.append((start_h, end_h, weight, name))

    return windows


def _avoid_channel_collision(
    channel_id: int,
    proposed_utc: datetime,
    db=None,
    slug: str = "",
    cross_channel: bool = False,
    exclude_slot_id: int | None = None,
) -> datetime:
    """Check and resolve same-channel publish time collisions.

    Queries the DB for ANY video or planned slot whose target_public_at
    is within SAME_CHANNEL_PUBLISH_GAP_HOURS of the proposed time.

    v10.3 (Aug 2026): Rewritten to cover ALL gap scenarios:
      - No status filter on videos — any video with target_public_at is checked.
      - Also queries planned_slots table (pending/running slots not yet dispatched).
      - Optional cross-channel collision with MIN_CROSS_CHANNEL_GAP_MINUTES.

    If collision detected, shifts the proposed time forward to the next
    available window (minimum gap enforced).

    Returns:
        Adjusted publish datetime (UTC), or the original if no collision.
    """
    if db is None or channel_id is None:
        if db is None:
            logger.warning(
                "[%s] _avoid_channel_collision called without db — collision check SKIPPED. "
                "This may cause duplicate publish times.", slug,
            )
        return proposed_utc

    try:
        import sqlite3
        from datetime import timedelta as _timedelta
        min_gap = _timedelta(hours=_same_channel_publish_gap_hours(db, channel_id))
        # Cross-channel: minimum 30 min gap between different channels
        MIN_CROSS_CHANNEL_GAP_MINUTES = 30
        cross_gap = _timedelta(minutes=MIN_CROSS_CHANNEL_GAP_MINUTES)
        
        conflict_found = True
        adjusted = proposed_utc
        max_iterations = 8  # safety: don't loop forever

        for iteration in range(max_iterations):
            # ── Determine effective window (wider for cross-channel) ──
            if cross_channel and iteration == 0:
                # For cross-channel: check smaller window (±30 min)
                check_gap = cross_gap
            else:
                check_gap = min_gap

            # ── v10.4: ISO8601-bound comparison. Use 'T' separator so stored
            # ISO8601 timestamps (e.g. "2026-08-03T09:00:00+00:00") compare
            # correctly with the bound strings. REPLACE(...,' ','T') handles
            # legacy space-separated targets stored before this fix.
            # Without this, 'T' > ' ' in lexicographic order, making ISO8601
            # strings always > space-separated bounds — collision was blind.
            window_start_iso = (adjusted - check_gap).strftime("%Y-%m-%dT%H:%M:%S")
            window_end_iso = (adjusted + check_gap).strftime("%Y-%m-%dT%H:%M:%S")

            # ── Check 1: videos table — ALL statuses, any video with target_public_at ──
            # v10.3: Removed status filter. ANY video (published, generating, draft, etc.)
            # with a target_public_at in the window is a collision.
            video_collisions = []
            conn = None
            try:
                if hasattr(db, '_connect'):
                    conn = db._connect()
                    if cross_channel:
                        # Cross-channel: check ALL channels, not just this one
                        video_rows = conn.execute("""
                            SELECT v.id, v.target_public_at, v.titulo_final, v.channel_id
                            FROM videos v
                            WHERE v.target_public_at IS NOT NULL
                              AND REPLACE(v.target_public_at, ' ', 'T') >= ?
                              AND REPLACE(v.target_public_at, ' ', 'T') <= ?
                            ORDER BY v.target_public_at
                            LIMIT 10
                        """, (window_start_iso, window_end_iso)).fetchall()
                    else:
                        video_rows = conn.execute("""
                            SELECT v.id, v.target_public_at, v.titulo_final
                            FROM videos v
                            WHERE v.channel_id = ?
                              AND v.target_public_at IS NOT NULL
                              AND REPLACE(v.target_public_at, ' ', 'T') >= ?
                              AND REPLACE(v.target_public_at, ' ', 'T') <= ?
                            ORDER BY v.target_public_at
                            LIMIT 10
                        """, (channel_id, window_start_iso, window_end_iso)).fetchall()
                    for row in video_rows:
                        video_collisions.append({
                            "source": "video",
                            "id": row["id"],
                            "datetime_str": row["target_public_at"],
                            "label": (row["titulo_final"] or "?")[:40],
                            "channel_id": dict(row).get("channel_id"),
                        })
            except Exception:
                pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

            # ── Check 2: planned_slots table (pending/running, not yet dispatched as video) ──
            # v10.3: Catches slots that were planned but haven't been converted to videos yet.
            # A slot with video_id is already covered by the videos check above.
            planned_collisions = []
            conn_ps = None
            try:
                if hasattr(db, '_connect'):
                    conn_ps = db._connect()
                    if cross_channel:
                        planned_rows = conn_ps.execute("""
                            SELECT ps.id, ps.target_public_at, ps.channel_id,
                                   ps.video_id
                            FROM planned_slots ps
                            WHERE ps.target_public_at IS NOT NULL
                              AND ps.status IN ('pending', 'running')
                              AND REPLACE(ps.target_public_at, ' ', 'T') >= ?
                              AND REPLACE(ps.target_public_at, ' ', 'T') <= ?
                            ORDER BY ps.target_public_at
                            LIMIT 10
                        """, (window_start_iso, window_end_iso)).fetchall()
                    else:
                        planned_rows = conn_ps.execute("""
                            SELECT ps.id, ps.target_public_at, ps.video_id
                            FROM planned_slots ps
                            WHERE ps.channel_id = ?
                              AND ps.target_public_at IS NOT NULL
                              AND ps.status IN ('pending', 'running')
                              AND REPLACE(ps.target_public_at, ' ', 'T') >= ?
                              AND REPLACE(ps.target_public_at, ' ', 'T') <= ?
                            ORDER BY ps.target_public_at
                            LIMIT 10
                        """, (channel_id, window_start_iso, window_end_iso)).fetchall()
                    for row in planned_rows:
                        dict_row = dict(row)
                        # Skip if video_id is already set (covered by video check)
                        if dict_row.get("video_id") or (
                            exclude_slot_id is not None and dict_row.get("id") == exclude_slot_id
                        ):
                            continue
                        planned_collisions.append({
                            "source": "planned_slot",
                            "id": row["id"],
                            "datetime_str": row["target_public_at"],
                            "label": f"slot #{row['id']}",
                            "channel_id": dict_row.get("channel_id"),
                        })
            except Exception:
                pass
            finally:
                if conn_ps:
                    try:
                        conn_ps.close()
                    except Exception:
                        pass

            # ── Check 3: lifecycle go_public actions (scheduled_for) ──
            # Catches desyncs where lifecycle collision guards adjusted
            # scheduled_for but videos.target_public_at was not updated.
            lifecycle_collisions = []
            conn_lc = None
            try:
                if hasattr(db, '_connect'):
                    conn_lc = db._connect()
                    if cross_channel:
                        lifecycle_rows = conn_lc.execute("""
                            SELECT vla.id as action_id, vla.video_id,
                                   vla.scheduled_for, vla.channel_id
                            FROM video_lifecycle_actions vla
                            WHERE vla.action_type = 'go_public'
                              AND vla.status = 'pending'
                              AND vla.scheduled_for IS NOT NULL
                              AND REPLACE(vla.scheduled_for, ' ', 'T') >= ?
                              AND REPLACE(vla.scheduled_for, ' ', 'T') <= ?
                            ORDER BY vla.scheduled_for
                            LIMIT 10
                        """, (window_start_iso, window_end_iso)).fetchall()
                    else:
                        lifecycle_rows = conn_lc.execute("""
                            SELECT vla.id as action_id, vla.video_id,
                                   vla.scheduled_for
                            FROM video_lifecycle_actions vla
                            WHERE vla.channel_id = ?
                              AND vla.action_type = 'go_public'
                              AND vla.status = 'pending'
                              AND vla.scheduled_for IS NOT NULL
                              AND REPLACE(vla.scheduled_for, ' ', 'T') >= ?
                              AND REPLACE(vla.scheduled_for, ' ', 'T') <= ?
                            ORDER BY vla.scheduled_for
                            LIMIT 10
                        """, (channel_id, window_start_iso, window_end_iso)).fetchall()
                    for row in lifecycle_rows:
                        dr = dict(row)
                        lifecycle_collisions.append({
                            "source": "lifecycle",
                            "id": row["video_id"],
                            "datetime_str": row["scheduled_for"],
                            "label": f"go_public #{row['action_id']}",
                            "channel_id": dr.get("channel_id"),
                        })
            except Exception:
                pass
            finally:
                if conn_lc:
                    try:
                        conn_lc.close()
                    except Exception:
                        pass

            # ── Merge collisions from all sources ──
            all_collisions = video_collisions + planned_collisions + lifecycle_collisions
            
            # ── Cross-channel: filter out own channel collisions ──
            if cross_channel:
                own_collisions = [c for c in all_collisions
                                  if c.get("channel_id") is None or c["channel_id"] == channel_id]
                other_collisions = [c for c in all_collisions
                                    if c.get("channel_id") is not None and c["channel_id"] != channel_id]
                
                # Own-channel collisions => use full 3h gap
                # Other-channel collisions => use 30 min gap
                if own_collisions:
                    # Process own-channel first (full gap)
                    latest_own = None
                    latest_own_dt = None
                    for c in own_collisions:
                        try:
                            ts = c["datetime_str"]
                            if isinstance(ts, str):
                                dt = datetime.fromisoformat(ts.replace("Z", "+00:00").replace(" ", "T"))
                            else:
                                dt = ts
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            if latest_own_dt is None or dt > latest_own_dt:
                                latest_own_dt = dt
                                latest_own = c
                        except (ValueError, TypeError):
                            continue
                    if latest_own_dt is not None:
                        adjusted = latest_own_dt + min_gap
                        logger.info(
                            "[%s] Same-channel collision [%s]: proposed %s conflicts with "
                            "#%s (%s) at %s. Pushing to %s.",
                            slug, latest_own["source"],
                            proposed_utc.strftime("%H:%M"),
                            latest_own["id"], latest_own.get("label", "?")[:40],
                            latest_own_dt.strftime("%H:%M"),
                            adjusted.strftime("%H:%M"),
                        )
                        continue  # re-check with new adjusted time

                if other_collisions:
                    # Process cross-channel (smaller gap)
                    latest_other = max(other_collisions,
                                       key=lambda c: c["datetime_str"] if isinstance(c["datetime_str"], datetime)
                                       else datetime.fromisoformat(str(c["datetime_str"]).replace("Z", "+00:00").replace(" ", "T")))
                    try:
                        ts = latest_other["datetime_str"]
                        if isinstance(ts, str):
                            other_dt = datetime.fromisoformat(ts.replace("Z", "+00:00").replace(" ", "T"))
                        else:
                            other_dt = ts
                        if other_dt.tzinfo is None:
                            other_dt = other_dt.replace(tzinfo=timezone.utc)
                        adjusted = other_dt + cross_gap
                        logger.info(
                            "[%s] Cross-channel collision: proposed %s conflicts with "
                            "channel %s #%s at %s. Pushing to %s.",
                            slug, proposed_utc.strftime("%H:%M"),
                            latest_other.get("channel_id", "?"), latest_other["id"],
                            other_dt.strftime("%H:%M"),
                            adjusted.strftime("%H:%M"),
                        )
                        continue  # re-check with new adjusted time
                    except (ValueError, TypeError):
                        pass
            else:
                # ── Same-channel only: standard collision resolution ──
                if not all_collisions:
                    conflict_found = False
                    break

                # Find the latest collision time across all sources
                latest_collision = None
                latest_dt = None
                for c in all_collisions:
                    try:
                        ts = c["datetime_str"]
                        if isinstance(ts, str):
                            dt = datetime.fromisoformat(ts.replace("Z", "+00:00").replace(" ", "T"))
                        else:
                            dt = ts
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        if latest_dt is None or dt > latest_dt:
                            latest_dt = dt
                            latest_collision = c
                    except (ValueError, TypeError):
                        continue

                if latest_dt is None:
                    latest_dt = adjusted
                    latest_collision = {"id": "?", "label": "?"}

                adjusted = latest_dt + min_gap

                max_allowed = proposed_utc + _timedelta(hours=MAX_COLLISION_SHIFT_HOURS)
                if adjusted > max_allowed:
                    logger.warning(
                        "[%s] Collision chain exceeded %dh; capping target at %s",
                        slug, MAX_COLLISION_SHIFT_HOURS, max_allowed.isoformat(),
                    )
                    return max_allowed

                logger.info(
                    "[%s] Collision detected [%s]: proposed %s conflicts with "
                    "#%s (%s) at %s. Pushing to %s.",
                    slug,
                    latest_collision["source"],
                    proposed_utc.strftime("%H:%M"),
                    latest_collision["id"],
                    latest_collision.get("label", "?")[:40],
                    latest_dt.strftime("%H:%M"),
                    adjusted.strftime("%H:%M"),
                )

        if conflict_found and iteration >= max_iterations - 1:
            logger.warning(
                "[%s] Max collision iterations reached — using last adjusted time.",
                slug,
            )

        return adjusted

    except Exception as e:
        logger.debug("[%s] Collision check skipped: %s", slug, e)
        return proposed_utc


def _pick_optimal_slot(db, channel_id: int, slug: str = None) -> Optional[dict]:
    """Pick the best optimal publish slot using epsilon-greedy strategy.

    Returns:
        dict with {slot_rank, target_hour, target_minute, confidence, audience_focus}
        or None if no fresh optimal slots exist.

    Uses get_optimal_slot_assignment from ExtendedDatabase which implements:
    - 70% exploration (round-robin across 3 slots)
    - 30% exploitation (best-performing slot by avg views)
    """
    try:
        slot = db.get_optimal_slot_assignment(channel_id, "long")
        if slot:
            return {
                "slot_rank": slot["slot_rank"],
                "target_hour": slot["target_hour"],
                "target_minute": slot.get("target_minute", 0),
                "confidence": slot.get("confidence", 0.0),
                "audience_focus": slot.get("audience_focus", "blend"),
            }
    except Exception:
        pass
    return None


def _snap_to_next_target_hour(
    target_hour: int,
    timezone_str: str,
    warmup_min: int,
    slug: str,
    spread_min: int = 0,
) -> tuple[datetime, datetime]:
    """Snap to HH:00 in the given timezone, respecting warmup.

    If now + warmup_min is past target_hour today, schedules for tomorrow.

    Args:
        spread_min: If >0, add random ±spread_min minutes to avoid all videos
                    landing exactly on the same minute (v23).

    Returns:
        (target_utc: datetime (UTC), target_local: datetime (local tz))
    """
    import random

    try:
        tz = pytz.timezone(timezone_str)
    except pytz.UnknownTimeZoneError:
        logger.warning("[%s] Unknown timezone '%s', falling back to UTC", slug, timezone_str)
        tz = pytz.UTC

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)

    # Build target at HH:00:00 today (local time)
    target_local = now_local.replace(
        hour=target_hour, minute=0, second=0, microsecond=0,
    )

    # If now + warmup is already past the target, push to tomorrow
    warmup_deadline = now_local + timedelta(minutes=warmup_min)
    if target_local <= warmup_deadline:
        target_local += timedelta(days=1)
        logger.info(
            "[%s] Warmup deadline (%s) >= target %02d:00 today → scheduling for tomorrow %s",
            slug,
            warmup_deadline.strftime("%H:%M"),
            target_hour,
            target_local.strftime("%Y-%m-%d %H:%M"),
        )
    else:
        logger.info(
            "[%s] Warmup OK: now=%s + %dmin=%s < target=%02d:00 → scheduling for today",
            slug,
            now_local.strftime("%H:%M"),
            warmup_min,
            warmup_deadline.strftime("%H:%M"),
            target_hour,
        )

    # ── v23: Apply random spread to avoid exact-snapping collisions ──
    jitter_applied = 0
    if spread_min > 0:
        jitter_applied = random.randint(-spread_min, spread_min)
        target_local += timedelta(minutes=jitter_applied)
        logger.info(
            "[%s] Applying spread jitter: %+d min → %s",
            slug, jitter_applied, target_local.strftime("%H:%M"),
        )

    target_utc = target_local.astimezone(pytz.UTC)
    return target_utc, target_local


def calculate_target_public_time(
    slug: str,
    primary_keyword: str = "",
    secondary_keywords: list[str] = None,
    timezone_str: str = "Europe/Madrid",
    target_hour: Optional[int] = None,
    jitter_min: int = 0,
    jitter_after: int = 0,
    warmup_min: int = 60,
    publish_window_spread_min: int = 0,
    db=None,
    channel_id: Optional[int] = None,
) -> dict:
    """Calcula la hora objetivo de publicación para un vídeo.

    Lógica determinista con spread opcional (v23): se ajusta a HH:00 en la zona
    horaria del canal, más un spread aleatorio de ±publish_window_spread_min
    minutos para evitar colisiones. Si no queda suficiente warmup (warmup_min)
    hasta esa hora hoy, se programa para la misma hora del día siguiente.

    Args:
        slug: Canal slug
        primary_keyword: Keyword SEO primaria
        secondary_keywords: Keywords SEO secundarias
        timezone_str: Zona horaria del canal (ej: 'Europe/Madrid')
        target_hour: Hora semilla (de config). Si es None, se usa la heurística.
        jitter_min: Ignorado (mantenido por compatibilidad de firma).
        jitter_after: Ignorado (mantenido por compatibilidad de firma).
        warmup_min: Minutos mínimos entre la subida y la publicación (default 60).
        publish_window_spread_min: ±minutos de spread aleatorio alrededor de HH:00 (default 0).
        db: Database para consultar histórico y optimal slots.
        channel_id: ID del canal en BD.

    Returns: {target_public_at, target_public_at_local, peak_hour_local, peak_source, niche,
              jitter_applied, warmup_min, ...}
    """
    all_keywords = [primary_keyword] if primary_keyword else []
    if secondary_keywords:
        all_keywords.extend(secondary_keywords)

    # ── 0. Intentar usar franjas óptimas calculadas (v10) ──
    # Una hora fijada por el canal es una decisión editorial explícita y no
    # puede ser sustituida silenciosamente por el histórico.
    optimal_slot_rank = None
    if target_hour is None and db is not None and channel_id is not None:
        try:
            optimal_slot = _pick_optimal_slot(db, channel_id, slug)
            if optimal_slot is not None:
                seed_hour = optimal_slot["target_hour"]
                peak_source = "optimal_slots"
                niche = "data_driven"
                optimal_slot_rank = optimal_slot["slot_rank"]
                logger.info(
                    "[%s] Using optimal slot #%d: %02d:%02d (confidence=%.2f, focus=%s)",
                    slug, optimal_slot_rank, optimal_slot["target_hour"],
                    optimal_slot.get("target_minute", 0),
                    optimal_slot.get("confidence", 0),
                    optimal_slot.get("audience_focus", "blend"),
                )
                # Record usage for epsilon-greedy strategy
                try:
                    db.record_slot_usage(
                        channel_id, "long", optimal_slot_rank,
                    )
                except Exception:
                    pass

                # ── Snap to HH:00 ± spread_min, respecting warmup ──
                effective_spread = publish_window_spread_min or jitter_min
                target_utc, target_local = _snap_to_next_target_hour(
                    seed_hour, timezone_str, warmup_min, slug,
                    spread_min=effective_spread,
                )

                # ── Avoid same-channel publish time collisions ──
                target_utc = _avoid_channel_collision(
                    channel_id, target_utc, db=db, slug=slug,
                )
                # ── v10.3: Cross-channel collision (30 min gap) ──
                target_utc = _avoid_channel_collision(
                    channel_id, target_utc, db=db, slug=slug, cross_channel=True,
                )

                logger.info(
                    "[%s] Scheduled publish via optimal slots: slot_rank=%d, "
                    "peak=%02d:00 (local), target=%s UTC",
                    slug, optimal_slot_rank, seed_hour,
                    target_utc.isoformat(),
                )
                return {
                    "target_public_at": target_utc.isoformat(),
                    "target_public_at_local": target_local.isoformat(),
                    "peak_hour_local": seed_hour,
                    "peak_source": peak_source,
                    "niche": niche,
                    "jitter_applied": target_local.minute if effective_spread else 0,
                    "warmup_min": warmup_min,
                    "optimal_slot_rank": optimal_slot_rank,
                }
        except Exception as e:
            logger.debug("[%s] Optimal slots lookup skipped: %s", slug, e)

    # ── 1. Detectar nicho y obtener hora semilla ──
    niche = detect_niche(all_keywords)
    niche_data = NICHO_PEAK_HOURS.get(niche, NICHO_PEAK_HOURS["entretenimiento_general"])

    if target_hour is None:
        seed_hour = niche_data["peak_hour"]
    else:
        seed_hour = target_hour

    peak_source = "config" if target_hour is not None else "heuristic"

    # ── 2. Auto-ajuste con histórico si hay datos ──
    if db is not None and channel_id is not None:
        try:
            adjusted_hour = _adjust_from_history(
                db, channel_id, seed_hour, timezone_str,
            )
            if adjusted_hour is not None and adjusted_hour != seed_hour:
                logger.info(
                    "[%s] Peak hour adjusted from %02d:00 → %02d:00 (history)",
                    slug, seed_hour, adjusted_hour,
                )
                seed_hour = adjusted_hour
                peak_source = "history"
        except Exception as e:
            logger.debug("[%s] History adjustment skipped: %s", slug, e)

    # ── 3. Snap to HH:00 ± spread_min, respecting warmup ──
    effective_spread = publish_window_spread_min or jitter_min
    target_utc, target_local = _snap_to_next_target_hour(
        seed_hour, timezone_str, warmup_min, slug,
        spread_min=effective_spread,
    )

    # ── 4. Avoid same-channel publish time collisions ──
    target_utc = _avoid_channel_collision(
        channel_id, target_utc, db=db, slug=slug,
    )
    # ── v10.3: Cross-channel collision (30 min gap) ──
    target_utc = _avoid_channel_collision(
        channel_id, target_utc, db=db, slug=slug, cross_channel=True,
    )

    logger.info(
        "[%s] Scheduled publish: niche=%s, peak=%02d:00 (local), "
        "source=%s, target=%s UTC",
        slug, niche, seed_hour, peak_source,
        target_utc.isoformat(),
    )

    return {
        "target_public_at": target_utc.isoformat(),
        "target_public_at_local": target_local.isoformat(),
        "peak_hour_local": seed_hour,
        "peak_source": peak_source,
        "niche": niche,
        "jitter_applied": target_local.minute if effective_spread else 0,
        "warmup_min": warmup_min,
    }


def _adjust_from_history(db, channel_id: int, seed_hour: int,
                          timezone_str: str) -> Optional[int]:
    """Ajusta la hora semilla usando el rendimiento histórico del canal.

    Analiza los stats del canal para encontrar la franja horaria con mejor
    rendimiento relativo (CTR, views en primeras 24h) respecto a la media.

    Returns:
        Hora ajustada (int) o None si no hay suficientes datos.
    """
    try:
        tz = pytz.timezone(timezone_str)
    except pytz.UnknownTimeZoneError:
        tz = pytz.UTC

    # Obtener videos publicados en los últimos 90 días con stats
    import sqlite3
    conn = None
    try:
        # Get videos for this channel with their upload times and stats
        if hasattr(db, '_connect'):
            conn = db._connect()
        elif hasattr(db, 'get_videos'):
            # Use the public API
            videos = db.get_videos(channel_id=channel_id, limit=200)
        else:
            return None

        if conn:
            rows = conn.execute("""
                SELECT v.id, v.uploaded_at, v.published_at, v.status,
                       vs.views, vs.likes, vs.comments
                FROM videos v
                LEFT JOIN video_stats_history vs ON vs.video_id = v.id
                    AND vs.fetched_at = (
                        SELECT MIN(fetched_at)
                        FROM video_stats_history vs2
                        WHERE vs2.video_id = v.id
                        AND vs2.fetched_at > datetime(v.uploaded_at, '+18 hours')
                    )
                WHERE v.channel_id = ?
                  AND (v.status IN ('uploaded', 'published'))
                  AND v.uploaded_at IS NOT NULL
                  AND v.uploaded_at > datetime('now', '-90 days')
                ORDER BY v.uploaded_at DESC
                LIMIT 100
            """, (channel_id,)).fetchall()
        else:
            return None

        if not rows or len(rows) < HISTORY_MIN_DATA_POINTS:
            return None

        # Agrupar por franja de 3 horas y calcular CTR medio
        hour_buckets = {}  # {hour_bucket: [ctr_values]}
        for row in rows:
            if not row["uploaded_at"]:
                continue

            # Parse upload time
            try:
                # uploaded_at could be a string or datetime
                if isinstance(row["uploaded_at"], str):
                    upload_dt = datetime.fromisoformat(row["uploaded_at"].replace("Z", "+00:00"))
                else:
                    upload_dt = row["uploaded_at"]

                if upload_dt.tzinfo is None:
                    upload_dt = upload_dt.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                continue

            local_dt = upload_dt.astimezone(tz)
            hour = local_dt.hour

            # Bucket: 3-hour windows
            bucket = (hour // 3) * 3

            views = row["views"] or 0
            likes = row["likes"] or 0
            if views > 0:
                # Engagement proxy: likes per 1000 views
                ctr_proxy = (likes / views) * 1000
                if bucket not in hour_buckets:
                    hour_buckets[bucket] = []
                hour_buckets[bucket].append(ctr_proxy)

        if not hour_buckets:
            return None

        # Encontrar la franja con mejor engagement medio
        best_bucket = None
        best_engagement = 0
        bucket_avgs = {}
        for bucket, values in hour_buckets.items():
            avg = sum(values) / len(values)
            bucket_avgs[bucket] = avg
            if avg > best_engagement:
                best_engagement = avg
                best_bucket = bucket

        if best_bucket is None:
            return None

        # El mejor bucket representa 3 horas. Tomamos el punto medio.
        adjusted_hour = best_bucket + 1  # +1 = punto medio de la franja de 3h

        # Limitar el desplazamiento respecto a la heurística
        if abs(adjusted_hour - seed_hour) > HISTORY_SHIFT_MAX_HOURS:
            logger.debug(
                "History adjustment %d→%d exceeds max shift %.1fh — clamping",
                seed_hour, adjusted_hour, HISTORY_SHIFT_MAX_HOURS,
            )
            if adjusted_hour > seed_hour:
                adjusted_hour = seed_hour + int(HISTORY_SHIFT_MAX_HOURS)
            else:
                adjusted_hour = seed_hour - int(HISTORY_SHIFT_MAX_HOURS)

        logger.debug(
            "History adjustment: best bucket %dh-%.1f engagement, → adjusted_hour=%d",
            best_bucket, best_engagement, adjusted_hour,
        )

        return int(adjusted_hour)

    except Exception as e:
        logger.debug("History adjustment failed: %s", e)
        return None
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _parse_target_public_at(target_public_at: str, timezone_str: str = "Europe/Madrid") -> Optional[datetime]:
    """Parse a target_public_at string into a timezone-aware UTC datetime.

    Handles multiple formats:
      - ISO8601 with TZ: '2026-07-24T19:07:00+00:00'
      - ISO8601 with Z:   '2026-07-24T19:07:00Z'
      - Naive local:      '2026-07-24 21:07:00' (interpreted as the channel's timezone)
      - Naive T-separated: '2026-07-24T21:07:00' (interpreted as the channel's timezone)

    Returns None if parsing fails.
    """
    if not target_public_at:
        return None

    raw = str(target_public_at).strip()
    # Runtime contract: persisted naive values are UTC. Legacy local values
    # are converted by the explicit data migration, not guessed here.
    parsed = parse_utc(raw)
    if parsed is not None:
        return parsed
    return None

    # Try ISO8601 with timezone info (contains +, Z, or explicit offset)
    for fmt, is_utc in [
        ("%Y-%m-%dT%H:%M:%S%z", False),
        ("%Y-%m-%dT%H:%M:%S+00:00", False),
    ]:
        try:
            from datetime import datetime as _dt, timezone as _tz
            if raw.endswith("Z") or raw.endswith("z"):
                dt = _dt.fromisoformat(raw.replace("z", "Z").replace("Z", "+00:00"))
            elif "+" in raw[10:] or raw.count("-") > 2:
                # Contains timezone offset — parse directly
                dt = _dt.fromisoformat(raw.replace(" ", "T"))
            else:
                # Naive: interpret as channel's timezone
                dt = _dt.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
                try:
                    tz = pytz.timezone(timezone_str)
                except pytz.UnknownTimeZoneError:
                    tz = pytz.UTC
                dt = tz.localize(dt)

            if dt.tzinfo is None:
                try:
                    tz = pytz.timezone(timezone_str)
                except pytz.UnknownTimeZoneError:
                    tz = pytz.UTC
                dt = tz.localize(dt)

            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue

    # Last resort: try fromisoformat
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is None:
            try:
                tz = pytz.timezone(timezone_str)
            except pytz.UnknownTimeZoneError:
                tz = pytz.UTC
            dt = tz.localize(dt)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        pass

    return None


def _target_is_stale(target_public_at: Optional[str],
                     timezone_str: str = "Europe/Madrid",
                     warmup_min: int = 120) -> bool:
    """Check if a target_public_at is already in the past (stale).

    Returns True if the target is before now_utc (+ warmup buffer).
    Returns False if the target is sufficiently in the future, or None.

    v (Aug 2026): warmup_min is now honored. Previously it was accepted but
    ignored, so a target only minutes away was treated as "not stale" and the
    video uploaded with a publishAt with no YouTube processing margin. Now a
    target within warmup_min of now triggers recalculation.
    """
    if not target_public_at:
        return True  # No target at all → needs recalculation

    parsed = _parse_target_public_at(target_public_at, timezone_str)
    if parsed is None:
        return True  # Can't parse → treat as stale

    now_utc = datetime.now(timezone.utc)
    if warmup_min and warmup_min > 0:
        return parsed < now_utc + timedelta(minutes=warmup_min)
    return parsed < now_utc


def ensure_future_target_public_at(
    target_public_at: Optional[str],
    slug: str,
    timezone_str: str = "Europe/Madrid",
    primary_keyword: str = "",
    secondary_keywords: list[str] = None,
    target_hour: Optional[int] = None,
    jitter_min: int = 0,
    warmup_min: int = 60,
    publish_window_spread_min: int = 0,
    db=None,
    channel_id: Optional[int] = None,
) -> str:
    """Validate that target_public_at is in the future and collision-free.

    This is the single guard function that should be called before any upload
    or scheduling operation to ensure the target_public_at is never in the past
    and never collides with another video on the same channel (v23).

    Args:
        target_public_at: Current target (can be None, ISO8601 UTC, or naive local).
        slug: Channel slug for logging + recalculation.
        timezone_str: Channel timezone (for parsing naive strings).
        primary_keyword, secondary_keywords, target_hour, jitter_min, warmup_min,
            publish_window_spread_min:
            Parameters forwarded to calculate_target_public_time() if recalc needed.
        db: Database instance for history-based recalculation.
        channel_id: Channel DB ID for history lookup.

    Returns:
        ISO8601 UTC string guaranteed to be in the future and collision-free.
    """
    needs_recalc = _target_is_stale(target_public_at, timezone_str, warmup_min)

    if not needs_recalc:
        # Already valid — parse and return as ISO8601 UTC
        parsed = _parse_target_public_at(target_public_at, timezone_str)
        if parsed is not None:
            result_iso = parsed.isoformat()

            # ── v23: Check for collisions even when target is in the future ──
            if db is not None and channel_id is not None:
                try:
                    adjusted_utc = _avoid_channel_collision(
                        channel_id, parsed, db=db, slug=slug,
                    )
                    adjusted_iso = adjusted_utc.isoformat()
                    if adjusted_iso != result_iso:
                        logger.info(
                            "[%s] Collision detected even though target is in the future. "
                            "Adjusted: %s → %s",
                            slug, str(target_public_at)[:19] if target_public_at else "None",
                            str(adjusted_iso)[:19],
                        )
                        return adjusted_iso
                except Exception as e:
                    logger.debug("[%s] Collision check skipped: %s", slug, e)

            return result_iso

    # ── Stale or None → recalculate ──
    logger.info(
        "[%s] Target_public_at is stale or missing (%s). Recalculating...",
        slug, (str(target_public_at)[:19] if target_public_at else "None"),
    )

    result = calculate_target_public_time(
        slug=slug,
        primary_keyword=primary_keyword,
        secondary_keywords=secondary_keywords or [],
        timezone_str=timezone_str,
        target_hour=target_hour,
        jitter_min=jitter_min,
        warmup_min=warmup_min,
        publish_window_spread_min=publish_window_spread_min,
        db=db,
        channel_id=channel_id,
    )

    new_target = result["target_public_at"]
    logger.info(
        "[%s] Recalculated target_public_at: %s → %s",
        slug,
        (str(target_public_at)[:19] if target_public_at else "None"),
        new_target,
    )
    return new_target


def planned_target_is_off_peak(
    target_public_at: str,
    channel_id: int,
    db,
    timezone_str: str = "Europe/Madrid",
    tolerance_hours: int = 1,
) -> bool:
    """Return True if target_public_at's local hour is far from all optimal slots.

    Belt-and-suspenders for the uploader: a planning-provided target seeded by
    the niche heuristic (before data-driven optimal slots existed, or when they
    were stale) can land on off-peak hours (e.g. midnight). If optimal slots
    exist and the target hour is more than ``tolerance_hours`` from every
    optimal hour, the caller should recalculate via calculate_target_public_time
    (which prefers optimal slots). Returns False when there is nothing to
    compare against (no db / no optimal slots / parse ok), so behaviour is
    unchanged in those cases.
    """
    if db is None or channel_id is None:
        return False
    try:
        slots = db.get_optimal_slots(channel_id, "long")
    except Exception:
        return False
    if not slots:
        return False

    parsed = _parse_target_public_at(target_public_at, timezone_str)
    if parsed is None:
        return True  # unparseable → let caller recalculate

    try:
        tz = pytz.timezone(timezone_str)
    except pytz.UnknownTimeZoneError:
        tz = pytz.UTC
    local_h = parsed.astimezone(tz).hour

    for s in slots:
        opt_h = int(s.get("target_hour", 0) or 0)
        if abs(local_h - opt_h) <= tolerance_hours:
            return False
    return True


def clamp_max_ahead_target_public_at(
    target_public_at: Optional[str],
    slug: str,
    timezone_str: str = "Europe/Madrid",
    warmup_min: int = 60,
    max_ahead_hours: int = MAX_PUBLISH_AT_AHEAD_HOURS,
    db=None,
    channel_id: Optional[int] = None,
    primary_keyword: str = "",
    secondary_keywords: list[str] = None,
    target_hour: Optional[int] = None,
    publish_window_spread_min: int = 0,
) -> str:
    """Clamp a far-future target_public_at to at most max_ahead_hours ahead.

    Espejo del guard de "staleness" (`ensure_future_target_public_at`) pero para
    el otro extremo: si el target está demasiado lejano (p. ej. un slot del
    horizonte de planning a días vista), se recalcula al siguiente pico de
    publicación vía `calculate_target_public_time`, de modo que el vídeo nunca
    espera más de `max_ahead_hours` en "calentando" (uploaded_private).

    Reglas:
    - None o inparseable → recalc (seguro).
    - target <= now + max_ahead_hours → se devuelve tal cual.
    - target > now + max_ahead_hours → recalc al siguiente pico (respeta warmup
      y evita colisiones 3h mismo canal / 30min cross-channel).

    Returns:
        ISO8601 UTC string del target_public_at efectivo (clampado o no).
    """
    if not target_public_at:
        logger.info("[%s] target_public_at is empty — nothing to clamp", slug)
        return target_public_at

    parsed = _parse_target_public_at(target_public_at, timezone_str)
    if parsed is None:
        logger.info("[%s] target_public_at unparseable (%s) — recalculating",
                    slug, str(target_public_at)[:19])
        return _recalc_clamped_target(
            slug=slug, timezone_str=timezone_str, warmup_min=warmup_min,
            max_ahead_hours=max_ahead_hours, db=db, channel_id=channel_id,
            primary_keyword=primary_keyword,
            secondary_keywords=secondary_keywords or [],
            target_hour=target_hour,
            publish_window_spread_min=publish_window_spread_min,
            old_target=str(target_public_at),
        )

    now_utc = datetime.now(timezone.utc)
    horizon = now_utc + timedelta(hours=max_ahead_hours)

    if parsed <= horizon:
        logger.debug(
            "[%s] target_public_at %s within %dh — no clamp needed",
            slug, parsed.isoformat(), max_ahead_hours,
        )
        return target_public_at

    logger.info(
        "[%s] target_public_at %s is >%dh ahead — clamping to next peak",
        slug, parsed.isoformat(), max_ahead_hours,
    )
    return _recalc_clamped_target(
        slug=slug, timezone_str=timezone_str, warmup_min=warmup_min,
        max_ahead_hours=max_ahead_hours, db=db, channel_id=channel_id,
        primary_keyword=primary_keyword,
        secondary_keywords=secondary_keywords or [],
        target_hour=target_hour,
        publish_window_spread_min=publish_window_spread_min,
        old_target=str(target_public_at),
    )


def _recalc_clamped_target(
    slug: str,
    timezone_str: str,
    warmup_min: int,
    max_ahead_hours: int,
    db,
    channel_id: Optional[int],
    primary_keyword: str,
    secondary_keywords: list[str],
    target_hour: Optional[int],
    publish_window_spread_min: int,
    old_target: str,
) -> str:
    """Recalcula el target al siguiente pico (usado por clamp_max_ahead_...).

    Con CAP duro: si la resolución de colisiones empuja el resultado más allá
    de now + max_ahead_hours (backlog denso), se recorta a now + max_ahead_hours.
    Así el clamp CONVERGE siempre: el resultado nunca supera el margen y un
    vídeo ya clampado no vuelve a entrar en el scan. El posible solapamiento
    residual en momentos de backlog extremo es el precio de no esperar días;
    los guards de overlap del sistema lo suavizan cuando el backlog se drena.
    """
    result = calculate_target_public_time(
        slug=slug,
        primary_keyword=primary_keyword,
        secondary_keywords=secondary_keywords,
        timezone_str=timezone_str,
        target_hour=target_hour,
        warmup_min=warmup_min,
        publish_window_spread_min=publish_window_spread_min,
        db=db,
        channel_id=channel_id,
    )
    new_target = result["target_public_at"]
    parsed = _parse_target_public_at(new_target, timezone_str)
    if parsed is not None:
        now_utc = datetime.now(timezone.utc)
        # ── Seguridad: cap amplio (5 días) SOLO para evitar resultados patológicos.
        # (ago 2026) Se eliminó el cap duro de 24h: apilaba muchos vídeos del
        # mismo canal en el mismo instante cuando el backlog era denso. Ahora la
        # resolución de colisiones estira la publicación con gaps de 3h, aunque
        # supere el umbral de 24h (trigger). El repack dedicado
        # (repack_channel_publish_times) garantiza el espaciado >= gap_hours.
        safety_cap = now_utc + timedelta(hours=MAX_PUBLISH_AHEAD_SAFETY_HOURS)
        if parsed > safety_cap:
            capped = safety_cap.isoformat()
            logger.warning(
                "[%s] Clamp safety cap: collision resolution pushed beyond %dh (%s) — "
                "recortando a %s",
                slug, MAX_PUBLISH_AHEAD_SAFETY_HOURS, new_target[:19], capped[:19],
            )
            new_target = capped
    logger.info(
        "[%s] Clamp far-future target_public_at: %s → %s (peak=%02d:%02d, src=%s)",
        slug, old_target[:19], new_target[:19],
        result["peak_hour_local"], 0, result["peak_source"],
    )
    return new_target


def _counts_toward_normal_daily_cap(row: dict) -> bool:
    """Marathons are separate from the daily cap for normal long-forms."""
    try:
        return not bool(row["is_marathon"])
    except (KeyError, TypeError):
        return True


def _published_normal_counts_by_local_day(db, channel_id: int,
                                          timezone_str: str) -> dict:
    """Return already-published normal long-forms grouped by local date.

    Repack operates on pending rows, so published rows must seed its daily
    budget before new targets are assigned. ``published_at`` is the actual
    publication timestamp; uploaded/private rows are intentionally excluded.
    """
    counts: dict = {}
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT published_at, is_marathon FROM videos
                   WHERE channel_id=? AND status='published'
                     AND published_at IS NOT NULL""",
                (channel_id,),
            ).fetchall()
    except Exception:
        try:
            with db._connect() as conn:
                rows = conn.execute(
                    """SELECT published_at FROM videos
                       WHERE channel_id=? AND status='published'
                         AND published_at IS NOT NULL""",
                    (channel_id,),
                ).fetchall()
        except Exception:
            return counts
    try:
        tz = pytz.timezone(timezone_str)
    except pytz.UnknownTimeZoneError:
        tz = pytz.UTC
    for row in rows:
        row_dict = dict(row)
        if not _counts_toward_normal_daily_cap(row_dict):
            continue
        published = parse_utc(row_dict.get("published_at"))
        if published is None:
            continue
        day = published.astimezone(tz).date()
        counts[day] = counts.get(day, 0) + 1
    return counts


def _channel_peak_hours(db, channel_id: int, cfg: dict, peak_hour: int) -> list[int]:
    """Horas-franja del canal en orden de rank (para repartir N/día).

    Prioridad:
      1. data-driven ``optimal_publish_slots`` (content_type='long'), por rank.
      2. Fallback: heurística ``get_channel_peak_info``.
    """
    hours: list[int] = []
    from_optimal = False
    try:
        slots = db.get_optimal_slots(channel_id, "long")
        if slots:
            ranked = sorted(slots, key=lambda s: int(s.get("slot_rank") or 99))
            hours = [
                int(s["target_hour"]) if s.get("target_hour") is not None else -1
                for s in ranked
            ]
            hours = [h for h in hours if 0 <= h <= 23]
            from_optimal = bool(hours)
    except Exception:
        hours = []
    if not hours:
        # Fallback heurística
        try:
            info = get_channel_peak_info(cfg or {"SEO_PRIMARY_KEYWORD": ""})
            hours = [int(info["peak_hour"])]
            for sh in (info.get("secondary_peaks") or []):
                if int(sh) not in hours:
                    hours.append(int(sh))
        except Exception:
            hours = [peak_hour]
    # Solo en fallback el pico de nicho va primero. Si hay franjas óptimas, el
    # rank manda (rank1 = mejor hora real de publicación).
    if not from_optimal and peak_hour in hours:
        hours = [peak_hour] + [h for h in hours if h != peak_hour]
    if not hours:
        hours = [peak_hour]
    return hours[:4]


def _channel_peak_minutes(db, channel_id: int) -> dict[int, int]:
    """Minuto de cada franja long (``{hour: minute}``) desde optimal slots."""
    out: dict[int, int] = {}
    try:
        slots = db.get_optimal_slots(channel_id, "long") or []
    except Exception:
        return out
    for s in slots:
        try:
            h = int(s.get("target_hour") or 0)
            m = int(s.get("target_minute") or 0)
        except (TypeError, ValueError):
            continue
        if 0 <= h <= 23 and 0 <= m <= 59:
            out.setdefault(h, m)
    return out


def _exclude_truncated_awaiting(db, rows, slug: str):
    """Drop awaiting/ready rows that the final upload gate would reject.

    Two cases, both discovered in nov 2026: a render shorter than its narration
    and a render without a valid ASR narration marker. Neither can be uploaded,
    yet the repack assigned them publish slots that stayed empty while real
    deficits went uncovered. Uses the same ``publishable_inventory`` contract as
    the upload choke point so planning and dispatch cannot disagree. Fail-open
    when the schema or a probe is unavailable.
    """
    awaiting = [r for r in rows if r["status"] in ("awaiting_upload", "ready")]
    if not awaiting:
        return rows
    try:
        from api.services.publishable_inventory import longform_readiness

        ids = tuple(int(r["id"]) for r in awaiting)
        placeholders = ",".join("?" * len(ids))
        with db._connect() as conn:
            meta = conn.execute(
                f"SELECT id, video_path, audio_path FROM videos "
                f"WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        by_id = {int(m["id"]): m for m in meta}
        dropped: set[int] = set()
        for r in awaiting:
            row = by_id.get(int(r["id"]))
            if row is None:
                continue
            readiness = longform_readiness(dict(row))
            if not readiness.get("prepared"):
                dropped.add(int(r["id"]))
        if dropped:
            logger.info(
                "[%s] repack: %d vídeo(s) excluidos por no ser publicables "
                "(narración truncada o sin verificar)",
                slug, len(dropped),
            )
        return [r for r in rows if int(r["id"]) not in dropped]
    except Exception as exc:  # noqa: BLE001 — never block repack on a probe
        logger.debug("[%s] repack: filtro de narración omitido: %s",
                     slug, exc)
        return rows


def repack_channel_publish_times(
    db,
    channel_id: int,
    slug: str,
    timezone_str: str = "Europe/Madrid",
    warmup_min: int = 60,
    gap_hours: int | None = None,
    safety_ahead_hours: int = MAX_PUBLISH_AHEAD_SAFETY_HOURS,
    prioritize_awaiting: bool = False,
) -> list[dict]:
    """Repack ALL pending publish times of a channel with >= gap_hours spacing.

    (ago 2026) Sustituye al enfoque incremental (clamp por vídeo): el clamp con
    cap duro apilaba muchos vídeos del mismo canal en el mismo instante cuando el
    backlog era denso (p. ej. 8 vídeos a las 10:48). Este repack recalcula TODAS
    las publicaciones pendientes del canal en una sola pasada:

    - Candidatos: vídeos con compromiso de publicación:
      * uploaded_private / warming / scheduled → ya subidos a YouTube (private).
      * awaiting_upload / ready → generados, listos para subir.
    - Orden: cronológico por (uploaded_at, scheduled_upload_at, created_at) —
      los ya subidos/listos primero, "después de los que hay subidos y listos".
    - Walk: cursor arranca en el siguiente pico (>= now + warmup) y avanza en
      pasos de gap_hours. Cada vídeo recibe el cursor; para awaiting_upload se
      garantiza publish >= scheduled_upload_at + warmup + buffer 60min.
    - ``prioritize_awaiting`` (inventario primero): reordena los candidatos y
      evita conservar targets posteriores al hueco más temprano para los
      vídeos que aún hay que subir.
    - NUNCA escribe en DB: devuelve la lista de cambios propuestos.

    Returns:
        list[dict] con {video_id, status, yt_video_id, old_target, new_target,
        requires_yt_update, adjusted_upload_at}
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    # Gap desde el perfil central de pacing si no se pasó explícito.
    if gap_hours is None:
        gap_hours = _same_channel_publish_gap_hours(db, channel_id)

    # ── 1. Candidatos ──
    # ``prioritize_awaiting=True`` (reprogramación autoritativa / inventario
    # primero): los ya subidos/listos van primero (0) y, entre los que hay que
    # subir, el más antiguo por ``created_at``. Así el inventario acumulado
    # (240 shorts / backlog de long-forms) recibe los huecos más tempranos en
    # lugar de que los vídeos recién generados se les adelanten.
    if prioritize_awaiting:
        _order_sql = """
                   ORDER BY
                     CASE WHEN v.status IN ('uploaded_private','warming','scheduled') THEN 0 ELSE 1 END,
                     CASE WHEN v.status IN ('awaiting_upload','ready')
                          THEN COALESCE(datetime(v.target_public_at),
                                        datetime(v.scheduled_upload_at),
                                        v.created_at)
                          ELSE COALESCE(v.uploaded_at, v.scheduled_upload_at, v.created_at) END
        """
    else:
        _order_sql = """
                   ORDER BY COALESCE(v.uploaded_at, v.scheduled_upload_at, v.created_at)
        """
    try:
        with db._connect() as conn:
            rows = conn.execute(
                """SELECT v.id, v.status, v.yt_video_id, v.target_public_at,
                          v.scheduled_upload_at, v.uploaded_at, v.created_at
                   FROM videos v
                   WHERE v.channel_id = ?
                     AND v.status IN ('uploaded_private','warming','scheduled',
                                      'awaiting_upload','ready')
                     AND v.publish_mode = 'scheduled'
                     AND COALESCE(v.yt_visibility, '') != 'public'
                """ + _order_sql,
                (channel_id,),
            ).fetchall()
    except Exception as exc:
        logger.debug("[%s] repack scan skipped: %s", slug, exc)
        return []

    if not rows:
        logger.info("[%s] repack: no hay publicaciones pendientes", slug)
        return []

    rows = _exclude_truncated_awaiting(db, rows, slug)

    # ── Horizonte de seguridad ESCALABLE (antiban, ago 2026) ──────────
    # El cap fijo de 5 días (MAX_PUBLISH_AHEAD_SAFETY_HOURS) recortaba y APILABA
    # vídeos de colas largas en el mismo instante: al exceder el cap, varios
    # vídeos caían al MISMO safe_limit (ráfaga de mismo día/hora).
    #
    # El horizonte debe dimensionarse por la TASA DIARIA real del canal
    # (longform_publish_cap), no por gap_hours: con gap=6h el cálculo antiguo
    # (gap * len) daba 66h para 9 vídeos y dejaba el cap por defecto (120h) en
    # vigor, pero 9 vídeos a 2/día necesitan ~5 días → los sobrantes se
    # recortaban al bound y volvían a apilarse (bug canal5, sep 2026).
    # ── Cap por día (rotación: el objetivo cambia cada fecha) ──
    # Se cachea por fecha para no resolver la política en cada vídeo del walk.
    _cap_by_day: dict = {}

    def _cap_for_day(_day) -> int:
        key = _day.isoformat() if hasattr(_day, "isoformat") else str(_day)[:10]
        if key not in _cap_by_day:
            try:
                from api.services.channel_policy import policy_value as _pv_day
                _cap_by_day[key] = max(0, int(_pv_day(
                    channel_id, "longform_publish_cap", db=db,
                    default=1, day=key,
                ) or 0))
            except Exception:
                _cap_by_day[key] = 1
        return int(_cap_by_day[key])

    try:
        from datetime import date as _date_cls
        _cap_probe = [
            _cap_for_day(_date_cls.today() + _td(days=offset))
            for offset in range(8)
        ]
    except Exception:
        # Defensivo: si el probe falla, mantener el comportamiento conservador
        # histórico (1/día) en lugar de abortar el repack.
        _date_cls = None
        _cap_probe = [1]

    # Días REALES necesarios para colocar toda la cola, recorriendo el cap de
    # cada fecha (la rotación hace que el cap varíe día a día). Antes se usaba
    # ``max(cap_probe)`` como tasa: sobrestimaba la capacidad de los días
    # futuros, el horizonte quedaba corto y los sobrantes se recortaban al
    # mismo `safety_limit` (gap 0 + cap excedido; canal2/canal3, nov 2026).
    _days_needed = 0
    _capacity = 0
    if _date_cls is not None:
        _probe_day = _date_cls.today()
        while _capacity < len(rows) and _days_needed < 400:
            _capacity += max(0, _cap_for_day(_probe_day))
            _days_needed += 1
            _probe_day += _td(days=1)
    if _days_needed <= 0:
        _rate_per_day = max(1, max(_cap_probe or [1]))
        _days_needed = (len(rows) + _rate_per_day - 1) // _rate_per_day
    safety_ahead_hours = max(safety_ahead_hours, (_days_needed + 2) * 24)

    # ── 2. Config de pico para el primer slot ──
    try:
        ch = db.get_channel(channel_id)
        cfg = {}
        if ch and ch.get("config_json"):
            import json as _json
            cfg = _json.loads(ch["config_json"] or "{}")
    except Exception:
        cfg = {}
    tz_str = cfg.get("PUBLISH_TIMEZONE", timezone_str)
    warmup = int(cfg.get("PUBLISH_WARMUP_MIN", warmup_min) or warmup_min)
    try:
        from api.services.channel_policy import resolve_channel_policy_values
        _policy = resolve_channel_policy_values(channel_id, db=db)
        target_hour = _policy.get("publish_target_hour")
    except Exception:
        target_hour = cfg.get("PUBLISH_TARGET_HOUR")

    peak_info = get_channel_peak_info(
        {k: v for k, v in cfg.items()} if cfg else {"SEO_PRIMARY_KEYWORD": ""}
    )
    peak_hour = int(target_hour) if target_hour is not None else peak_info["peak_hour"]

    # ── v-fix 2longs: franjas rank del canal para repartir N/día en N franjas ──
    peak_hours = _channel_peak_hours(db, channel_id, cfg, peak_hour)
    # Minutos exactos de cada franja (optimal slots). Antes se usaba HH:00 y los
    # targets quedaban a 7-40 min de la franja óptima.
    peak_minutes = _channel_peak_minutes(db, channel_id)
    peak_times: list[tuple[int, int]] = [
        (int(h), int(peak_minutes.get(int(h), 0))) for h in peak_hours
    ]

    # ── Tope diario real (longform_publish_cap) ──
    # Se resuelve ANTES de ordenar franjas y de calcular el horizonte: la tasa
    # diaria determina tanto el nº de franjas usables como los días que
    # necesita la cola.
    try:
        max_per_day = max(_cap_probe or [1])
    except Exception:
        max_per_day = max(0, int(cfg.get("MAX_LONGFORM_PUBLISH_PER_DAY", 1) or 0))
    # Un cap 0 solo desactiva si TODOS los días del horizonte son 0 (pausa
    # intencional); la rotación puede dar 0 hoy pero >0 mañana.
    if max_per_day == 0 and not any(_cap_probe or []):
        logger.info("[%s] repack: publicación long-form desactivada (cap=0)", slug)
        return []

    # Ventana máxima de calentamiento (regla dura, sep 2026): un vídeo no debe
    # esperar más de `max_warmup_hours` entre subida y publicación.
    try:
        from api.services.channel_policy import policy_value as _pvmw
        max_warmup_h = int(_pvmw(
            channel_id, "max_warmup_hours", db=db, default=48,
        ) or 48)
    except Exception:
        max_warmup_h = 48
    max_warmup_h = max(1, max_warmup_h)
    # Con 2+/día, recorrer las franjas en orden CRONOLÓGICO: el cursor debe
    # empezar en la franja más temprana del día para poder colocar la segunda
    # (p. ej. canal5 [19,5,10] → [5,10,19] → 5:00 y 19:00, 14h ≥ gap 6h). Con el
    # orden por rank (pico principal primero) el cursor arrancaba en 19:00 y el
    # repack solo lograba 1/día, apilando el resto en el safety bound.
    if max_per_day >= 2:
        peak_times = sorted(peak_times)

    # ── 3. Walk ──
    now_utc = _dt.now(_tz.utc)
    # Primer slot: siguiente pico HH:00 (>= floor). El warmup NO debe retrasar el
    # slot de hoy cuando el primer candidato YA está subido (uploaded_private /
    # warming / scheduled): esos vídeos no necesitan margen de subida, y aplicar
    # `now + warmup` hacía que un repack ejecutado dentro de la ventana de warmup
    # (now+warmup cruzando el pico por segundos) empujara TODA la cola a mañana,
    # perdiendo el hueco de publicación de hoy. Para candidatos que aún hay que
    # subir (awaiting_upload / ready), el margen lo garantiza el check per-vídeo
    # min_public (más abajo) y el ajuste de scheduled_upload_at.
    first_is_uploaded = bool(rows) and rows[0]["status"] in (
        "uploaded_private", "warming", "scheduled",
    )
    floor = now_utc if first_is_uploaded else now_utc + _td(minutes=warmup)
    try:
        tz = pytz.timezone(tz_str)
    except pytz.UnknownTimeZoneError:
        tz = pytz.UTC
    # Primer slot: primera franja pico HH:00 que todavía quede HOY (>= floor).
    # Antes se tomaba siempre la franja más temprana del día y, si ya había
    # pasado, se saltaba a mañana ignorando las franjas posteriores de hoy: con
    # 2+/día a media mañana el repack no colocaba NADA hoy y empujaba todo el
    # inventario a días posteriores (oct 2026). Si no queda ninguna franja hoy,
    # se arranca en la primera del día siguiente.
    local_floor = floor.astimezone(tz)
    _today_candidates = sorted(
        local_floor.replace(hour=h, minute=m, second=0, microsecond=0)
        for h, m in peak_times
    )
    _next_today = next((c for c in _today_candidates if c >= local_floor), None)
    if _next_today is not None:
        cursor_local = _next_today
    else:
        cursor_local = _today_candidates[0] + _td(days=1)
    cursor_utc = cursor_local.astimezone(_tz.utc)

    # ── Política explícita por canal (ago 2026) ──────────────────────────
    # El techo del perfil es global (max_longform_publish_day). Si el canal
    # tiene una política explícita de entrega (longs_per_day) más restrictiva,
    # se respeta: el repack de publicaciones pendientes NO debe reprogramar un
    # canal de 1 long/día a 2/día solo porque el perfil lo permita. Es el mismo
    # criterio que `_hard_daily_cap` de shorts_scheduler (política explícita
    # gana sobre el perfil). Se capa al mínimo (el perfil manda, la política
    # puede bajar el número pero nunca subirlo por encima del perfil).
    safety_limit = now_utc + _td(hours=safety_ahead_hours)
    plan = []
    # day_used: local date -> nº de vídeos NORMALES asignados ese día (presupuesto
    # max_per_day). Las maratones NO consumen este presupuesto.
    day_used: dict = _published_normal_counts_by_local_day(db, channel_id, tz_str)
    # day_slots_used: local date -> horas de rank ya ocupadas ese día (TODOS los
    # vídeos, maratones incluidas). Gobierna la selección de rank intra-día para
    # que una maratón ocupe una franja distinta y nunca dos vídeos elijan la misma
    # hora el mismo día. (fix ago 2026: colisión maratón+2normales en ESR/canal4)
    day_slots_used: dict = {}
    # assigned_slots: UTC datetimes ya asignados en este walk (para la unicidad).
    assigned_slots: list = []
    last_slot_utc = None

    def _snap_next_free_rank(base_local: datetime) -> datetime:
        """Devuelve (UTC) el siguiente rank libre y futuro (>= base_local),
        saltando horas ya ocupadas ese día local y rodando a días posteriores.
        base_local debe ser tz-aware."""
        cand_local = base_local
        for _ in range(8):
            occ = set(day_slots_used.get(cand_local.date(), []))
            found = None
            for h, m in peak_times:
                if (h, m) in occ:
                    continue
                c = cand_local.replace(hour=h, minute=m, second=0, microsecond=0)
                if c >= base_local and c >= now_utc.astimezone(tz):
                    found = c
                    break
            if found is not None:
                return found.astimezone(_tz.utc)
            cand_local = cand_local.replace(
                hour=peak_times[0][0], minute=peak_times[0][1],
                second=0, microsecond=0,
            ) + _td(days=1)
        return cand_local.astimezone(_tz.utc)

    for row in rows:
        video_id = row["id"]
        status = row["status"]
        yt_id = row["yt_video_id"] or ""
        old_target = str(row["target_public_at"]) if row["target_public_at"] else ""
        old_dt = _parse_target_public_at(old_target, tz_str) if old_target else None
        # Lightweight legacy adapters in migration tests contain wall-clock
        # targets. Production rows are normalized UTC and keep the canonical
        # parser semantics; only adapters without v51 DB capabilities use the
        # compatibility conversion here.
        if (old_dt is not None and old_target and "T" not in old_target
                and "+" not in old_target and not old_target.endswith("Z")
                and not hasattr(db, "get_delivery_profile")):
            from api.time_utils import local_to_utc
            old_dt = local_to_utc(old_target, tz_str)

        # ── Tope diario de normales: si el día local del cursor ya está lleno,
        # avanzar al siguiente día con hueco (a la hora pico). ──
        try:
            is_marathon = bool(row["is_marathon"])
        except (IndexError, KeyError):
            # Keep compatibility with lightweight/test schemas created before
            # the marathon flag existed; real schema has the column.
            try:
                marathon_row = db._connect().execute(
                    "SELECT is_marathon FROM videos WHERE id = ?", (video_id,)
                ).fetchone()
                is_marathon = bool(marathon_row["is_marathon"]) if marathon_row else False
            except Exception:
                is_marathon = False
        counts_toward_cap = _counts_toward_normal_daily_cap({"is_marathon": is_marathon})
        guard = 0
        cursor_local_now = cursor_utc.astimezone(tz)
        while (
            counts_toward_cap
            and day_used.get(cursor_local_now.date(), 0) >= _cap_for_day(cursor_local_now.date())
            and guard < 14
        ):
            cursor_local_now = cursor_local_now.replace(
                hour=peak_times[0][0], minute=peak_times[0][1],
                second=0, microsecond=0,
            ) + _td(days=1)
            guard += 1

        # ── v-fix 2longs + fix maratón: repartir N/día en N franjas del MISMO
        # día local. La franja se elige como el primer rank de peak_hours NO
        # ocupado ese día (day_slots_used incluye maratones). Si todos los ranks
        # del día están ocupados o en el pasado, se rueda al siguiente día.
        slot = _snap_next_free_rank(cursor_local_now)

        # awaiting_upload/ready: la subida debe caber ANTES de la publicación
        # (upload + warmup + buffer) y dentro de la ventana máxima de calentando.
        # Antes solo se adelantaba la subida si la existente era más tardía, lo
        # que dejaba vídeos subidos con días de antelación (>48 h de warmup).
        # awaiting_upload/ready: el `adjusted_upload_at` se calcula AL FINAL
        # (justo antes de construir el plan), con el `slot` definitivo. Si se
        # calculaba antes de la preservación/gap/hard-cap, un target preservado
        # anterior dejaba `target < upload + warmup` y `_validate_repack_plan`
        # abortaba TODO el canal (#2724). Ver más abajo.
        up_raw = row["scheduled_upload_at"]

        # ── Espaciado mínimo (fix ago 2026): TODO vídeo (maratón incluida) debe
        # quedar >= gap_hours después del último slot asignado en este walk. Sin
        # esto una maratón, al no contar en day_used, podía apilarse en la MISMA
        # hora que una normal (la ráfaga de ESR/canal4 de 1/9).
        if last_slot_utc is not None and slot < last_slot_utc + _td(hours=gap_hours):
            min_slot = last_slot_utc + _td(hours=gap_hours)
            snapped = _snap_next_free_rank(min_slot.astimezone(tz))
            slot = snapped if snapped > min_slot else min_slot

        # ── Idempotencia (ago 2026): preservar targets ya correctos ──
        # Se preserva si el target existente es futuro, respeta el gap respecto
        # al último slot asignado, NO colisiona con ningún slot ya asignado en
        # este walk y NO excede el presupuesto diario de su día local. Si no,
        # se usa el slot único calculado (`requires_yt_update=True`), para que el
        # repack NUNCA congele una colisión de misma hora (fix ESR/canal4).
        #
        # Fix oct 2026 (oscilación publicar/posponer): antes se exigía que el
        # target existente cayera en el MISMO día local que el slot calculado.
        # Cuando `publish_coverage.remediate_today_public_deficit` adelantaba un
        # vídeo a HOY (a una hora fuera de franja pico), el siguiente repack
        # calculaba un slot para MAÑANA → días distintos → descartaba la
        # preservación y devolvía el vídeo a mañana. Diez minutos después el
        # catch-up lo volvía a adelantar: ~113 y 113 ciclos/día sin publicar
        # jamás (el target huía siempre hacia delante). Ahora un target futuro
        # válido se conserva con independencia del día que calcule el walk.
        preserved = False
        if old_dt is not None and old_dt > now_utc and old_dt <= safety_limit:
            _old_local_date = old_dt.astimezone(tz).date()
            day_cap_ok = (
                not counts_toward_cap
                or day_used.get(_old_local_date, 0) < _cap_for_day(_old_local_date)
            )
            min_public_ok = True
            if status in ("awaiting_upload", "ready") and up_raw:
                up_dt2 = _parse_target_public_at(str(up_raw), tz_str)
                if up_dt2 is not None and old_dt < up_dt2 + _td(minutes=warmup + 60):
                    min_public_ok = False
            gap_ok = (
                last_slot_utc is None
                or old_dt >= last_slot_utc + _td(hours=gap_hours)
            )
            unique_ok = all(
                abs((old_dt - a).total_seconds()) >= gap_hours * 3600
                for a in assigned_slots
            )
            # Inventario primero: en modo ``prioritize_awaiting`` un vídeo que
            # aún hay que subir solo conserva su target si NO es POSTERIOR al
            # hueco más temprano calculado (tolerancia 1 min). Si se conservara
            # un target más tardío, el vídeo más antiguo no se adelantaría y el
            # backlog seguiría sin drenar. Al exigir ``old_dt <= slot + 1min``
            # el inventario se adelanta sin romper la idempotencia (un target ya
            # correcto, igual o más temprano, se mantiene).
            prioritize_ok = True
            if prioritize_awaiting and status in ("awaiting_upload", "ready"):
                prioritize_ok = old_dt <= slot + _td(minutes=1)
            # La publicación debe caer EN una franja óptima (hora+minuto). Un
            # target heredado a HH:00 (heurística antigua) NO se preserva: se
            # reprograma a la franja vigente.
            _old_local = old_dt.astimezone(tz)
            on_franja = (_old_local.hour, _old_local.minute) in set(peak_times)
            if (min_public_ok and gap_ok and unique_ok and day_cap_ok
                    and prioritize_ok and on_franja):
                slot = old_dt
                preserved = True

        # ── Regla dura: ventana máxima de calentando (sep 2026) ──────────
        # Un vídeo YA subido como privado no puede quedar a más de
        # `max_warmup_hours` de su subida. Si el repack lo empujaba más allá
        # (backlog denso), se recorta a uploaded_at + max_warmup, o a "ahora"
        # si la ventana ya venció. Se respeta el hueco mínimo respecto al slot
        # anterior para no crear colisión de publicación.
        if status in ("uploaded_private", "warming") and row["uploaded_at"]:
            _up = parse_utc(row["uploaded_at"])
            if _up is not None:
                try:
                    from api.services.channel_policy import policy_value as _pvw
                    _mw = int(_pvw(channel_id, "max_warmup_hours", db=db, default=48) or 48)
                except Exception:
                    _mw = 48
                _hard_cap = _up + _td(hours=_mw)
                if slot > _hard_cap:
                    _clamped = max(_hard_cap, now_utc + _td(minutes=5))
                    if last_slot_utc is None or _clamped >= last_slot_utc + _td(hours=gap_hours):
                        logger.info(
                            "[%s] repack: #%d warming >%dh — recortado %s → %s",
                            slug, video_id, _mw,
                            slot.isoformat()[:16], _clamped.isoformat()[:16],
                        )
                        slot = _clamped
                        preserved = False

        if slot > safety_limit:
            logger.warning(
                "[%s] repack: safety bound %dh superado para #%d — se conserva "
                "%s (sin recortar: recortar apilaba varios vídeos en el mismo "
                "instante → gap 0 y cap excedido)",
                slug, safety_ahead_hours, video_id, slot.isoformat()[:16],
            )
            # NO recortar a `safety_limit`: el recorte asignaba el mismo
            # timestamp a todos los vídeos desbordados y `_validate_repack_plan`
            # abortaba el canal entero. Se conserva el slot (ya respeta gap y
            # cap) y se amplía el horizonte para las siguientes filas.
            preserved = False
            safety_limit = slot

        # ── Subida consistente con el target FINAL (#2724) ──────────────
        # Se recalcula con el `slot` definitivo (ya pasados preservación, gap,
        # hard-cap y safety bound) para que SIEMPRE se cumpla
        # `target >= adjusted_upload_at + warmup`. Antes se calculaba con el
        # slot previo a la preservación y un target preservado anterior rompía
        # la validación y abortaba el repack de TODO el canal por un ítem.
        adjusted_upload_at = None
        if status in ("awaiting_upload", "ready"):
            earliest_public = now_utc + _td(minutes=warmup + 60)
            if slot < earliest_public:
                # No dejar el target en un instante arbitrario: engancharlo a
                # la siguiente franja libre >= earliest_public.
                try:
                    _snapped = _snap_next_free_rank(earliest_public.astimezone(tz))
                    slot = _snapped if _snapped >= earliest_public else earliest_public
                except Exception:
                    slot = earliest_public
                preserved = False
            desired_up = slot - _td(minutes=warmup + 60)
            # Nunca antes de la ventana máxima de calentamiento ni en el pasado.
            earliest_up = slot - _td(hours=max_warmup_h)
            if desired_up < earliest_up:
                desired_up = earliest_up
            if desired_up < now_utc + _td(minutes=5):
                desired_up = now_utc + _td(minutes=5)
            latest_up = slot - _td(minutes=warmup)
            if desired_up > latest_up:
                desired_up = latest_up
            up_dt = _parse_target_public_at(str(up_raw), tz_str) if up_raw else None
            if up_dt is None or abs((desired_up - up_dt).total_seconds()) >= 60:
                adjusted_upload_at = desired_up.strftime("%Y-%m-%d %H:%M:%S")

        requires_yt = status in ("uploaded_private", "warming", "scheduled") and bool(yt_id)

        plan.append({
            "video_id": video_id,
            "status": status,
            "yt_video_id": yt_id,
            "old_target": old_target,
            "new_target": slot.isoformat(),
            "requires_yt_update": requires_yt and not preserved,
            "adjusted_upload_at": adjusted_upload_at,
            "uploaded_at": row["uploaded_at"],
            "scheduled_upload_at": row["scheduled_upload_at"],
            "is_marathon": bool(is_marathon),
            "preserved": preserved,
        })
        assigned_slots.append(slot)
        last_slot_utc = slot
        slot_local = slot.astimezone(tz)
        if counts_toward_cap:
            day_used[slot_local.date()] = day_used.get(slot_local.date(), 0) + 1
        day_slots_used.setdefault(slot_local.date(), []).append(
            (slot_local.hour, slot_local.minute)
        )
        # ── v-fix 2longs: avanzar cursor sin cruzar la medianoche ──
        # Si el día local aún tiene hueco de normales (< max_per_day), el
        # siguiente slot usa la siguiente franja rank del MISMO día (day_slots_used
        # ya conoce las horas ocupadas). Si el día está lleno, saltamos al rank1
        # del día siguiente.
        if counts_toward_cap and day_used.get(slot_local.date(), 0) >= _cap_for_day(slot_local.date()):
            cursor_utc = (
                slot_local.replace(
                    hour=peak_times[0][0], minute=peak_times[0][1],
                    second=0, microsecond=0,
                ) + _td(days=1)
            ).astimezone(_tz.utc)
        else:
            # aún queda hueco hoy: mantener cursor en el mismo día (el walk
            # incrementará day_slots_used y elegirá la siguiente franja libre)
            cursor_utc = slot_local.astimezone(_tz.utc)

    logger.info(
        "[%s] repack: %d vídeo(s) planificados (gap=%dh, pico=%02d:%02d %s, máx %d/día, "
        "%d preservados)",
        slug, len(plan), gap_hours, peak_times[0][0], peak_times[0][1], tz_str,
        max_per_day,
        sum(1 for p in plan if p.get("preserved")),
    )
    return plan
