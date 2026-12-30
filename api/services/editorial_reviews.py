"""Quota-free, non-mutating editorial reviews for published long-form videos.

Reviews are deliberately small: durable checkpoints, visible alerts, and a
read-only integrity/performance report.  They never delete, hide, retitle, or
otherwise change a historical video.
"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.config_bridge import get_channel_config
from api.services.lifecycle_monitor import emit_alert

logger = logging.getLogger("autotube.editorial_reviews")

REVIEW_KINDS = {"48h": timedelta(hours=48), "7d": timedelta(days=7), "14d": timedelta(days=14)}
DEFAULT_RULES = {
    "enabled": False,
    "max_attempts": 3,
    "retry_minutes": 60,
    "min_impressions": 100,
    "min_ctr_percent": 4.0,
    "min_retention_percent": 35.0,
    "stats_max_age_days": 7,
}


def ensure_review_schema(db) -> None:
    with db._connect() as conn:
        conn.executescript((Path(__file__).resolve().parents[2] / "database" / "schema_v56.sql").read_text())
        conn.commit()


def review_config(slug: str) -> dict:
    """Resolve review rules for *slug*.

    Fail-open: a channel whose Python/DB config cannot be loaded must not abort
    the whole editorial-reviews loop (nov 2026: an inactive ``canal7`` without a
    loadable config produced a critical ``error_autotube_editorial_reviews`` on
    every tick). Returning the defaults also disables reviews for that channel
    because ``enabled`` defaults to False.
    """
    try:
        cfg = get_channel_config(slug)
    except Exception as exc:  # noqa: BLE001 — one bad channel must not stop the loop
        logger.warning("review_config(%s): config unavailable (%s) — using defaults", slug, exc)
        return dict(DEFAULT_RULES)
    raw = getattr(cfg, "EDITORIAL_RECOVERY_REVIEW", {}) or {}
    return {**DEFAULT_RULES, **raw}


def validate_new_video(slug: str, topic: str, title: str, thumbnail_path: str) -> dict:
    """Validate new packaging without changing any existing record."""
    rules = review_config(slug)
    failures = []
    for term in rules.get("blocked_terms", []):
        if term.lower() in f"{topic} {title}".lower():
            failures.append(f"término bloqueado: {term}")
    required = rules.get("required_title_keywords", [])
    if required and not any(word.lower() in title.lower() for word in required):
        failures.append("el título no contiene una keyword editorial requerida")
    if rules.get("require_thumbnail", False) and (not thumbnail_path or not Path(thumbnail_path).is_file()):
        failures.append("miniatura ausente o no accesible")
    return {"allowed": not failures, "reasons": failures}


def _parse_time(value, fallback=None):
    if not value:
        return fallback or datetime.now(timezone.utc)
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return fallback or datetime.now(timezone.utc)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def schedule_video_reviews(db, video_id: int, now=None) -> int:
    """Create the three checkpoints for one newly uploaded video, idempotently."""
    ensure_review_schema(db)
    now = now or datetime.now(timezone.utc)
    with db._connect() as conn:
        video = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
        if not video:
            return 0
        channel = conn.execute("SELECT slug FROM channels WHERE id = ?", (video["channel_id"],)).fetchone()
        if not channel or not review_config(channel["slug"]).get("enabled"):
            return 0
        base = _parse_time(video["published_at"] or video["uploaded_at"] or video["created_at"], now)
        created = 0
        rules = review_config(channel["slug"])
        for kind, delay in REVIEW_KINDS.items():
            cur = conn.execute(
                """INSERT OR IGNORE INTO editorial_reviews
                   (video_id, channel_id, review_kind, status, due_at)
                   VALUES (?, ?, ?, 'scheduled', ?)""",
                (video_id, video["channel_id"], kind, (base + delay).astimezone(timezone.utc).isoformat()),
            )
            if cur.rowcount:
                conn.execute("UPDATE editorial_reviews SET max_attempts=? WHERE id=?",
                             (int(rules["max_attempts"]), cur.lastrowid))
            created += cur.rowcount
        conn.commit()
        return created


def schedule_daily_audits(db, now=None) -> int:
    """Schedule one channel audit per enabled channel for the current UTC day."""
    ensure_review_schema(db)
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    created = 0
    with db._connect() as conn:
        for channel in conn.execute(
            "SELECT id, slug FROM channels WHERE active = 1"
        ).fetchall():
            if not review_config(channel["slug"]).get("enabled"):
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO editorial_reviews
                   (channel_id, review_kind, review_date, status, due_at)
                   VALUES (?, 'daily', ?, 'scheduled', ?)""",
                (channel["id"], day, now.isoformat()),
            )
            created += cur.rowcount
        conn.commit()
    return created


def classify_performance(stats: dict, cfg) -> dict:
    rules = {**DEFAULT_RULES, **(getattr(cfg, "EDITORIAL_RECOVERY_REVIEW", {}) or {})}
    if not stats:
        return {"classification": "insufficient_data_manual_collection", "reason": "No hay stats recientes; solicitar recolección manual."}
    impressions = int(stats.get("impressions", 0) or 0)
    if impressions <= 0:
        return {"classification": "no_impressions", "reason": "Sin impresiones; no concluir sobre CTR."}
    if impressions < int(rules["min_impressions"]):
        return {"classification": "insufficient_data_manual_collection", "reason": "Muestra de impresiones insuficiente."}
    if float(stats.get("ctr", 0) or 0) < float(rules["min_ctr_percent"]):
        return {"classification": "low_ctr", "reason": "Impresiones suficientes, CTR bajo."}
    retention = stats.get("average_view_percentage")
    if retention is None:
        duration = float(stats.get("average_view_duration", 0) or 0)
        retention = (duration / float(stats.get("duration_seconds", 1) or 1)) * 100
    if float(retention or 0) < float(rules["min_retention_percent"]):
        return {"classification": "low_retention", "reason": "CTR correcto, retención baja."}
    return {"classification": "healthy", "reason": "CTR y retención dentro de los umbrales."}


# Marcas explícitas de que el vídeo ya no está disponible porque se retiró,
# se hizo privado o no existe en YouTube. NO son errores operativos.
_YT_REMOVAL_MARKERS = (
    "video unavailable",
    "this video isn't available anymore",
    "this video is not available",
    "video is unavailable",
    "has been removed",
    "removed for violating",
    "removed by the uploader",
    "private video",
    "this video is private",
    "does not exist",
    "account associated with this video has been terminated",
)
# Errores de formato/petición/red/bot-check: NO demuestran que el vídeo falte.
_YT_OPERATIONAL_MARKERS = (
    "requested format is not available",
    "format is not available",
    "no video formats found",
    "sign in to confirm",
    "not a bot",
    "http error",
    "unable to download",
    "unable to extract",
    "timed out",
    "timeout",
    "connection",
    "network",
    "unsupported url",
)


def _classify_ytdlp_error(error_text: str) -> str:
    """Clasifica un error de yt-dlp como 'removed' o estado desconocido.

    Solo una señal explícita de vídeo no disponible/eliminado/privado/inexistente
    se considera retirada. Un error de formato (p. ej. "Requested format is not
    available"), petición, red o bot-check es un fallo operativo: el estado es
    desconocido y nunca debe marcarse como removed.
    """
    text = str(error_text or "").lower()
    if any(marker in text for marker in _YT_OPERATIONAL_MARKERS):
        return "unknown"
    if any(marker in text for marker in _YT_REMOVAL_MARKERS):
        return "removed"
    return "unknown"


def fetch_external_video_state(video: dict) -> dict:
    """Read a video's public state with yt-dlp; no YouTube Data API calls.

    Si el vídeo pertenece a un canal gestionado, la consulta sale por su gateway
    (fail-closed: nunca por la IP del servidor principal).
    """
    slug = str(video.get("canal") or "")
    try:
        from api.services.egress_delegation import egress_client_for

        client = egress_client_for(slug) if slug else None
        if client is not None:
            res = client.ytdlp("classify", {"yt_id": video.get("yt_video_id")})
            if not res.get("ok"):
                raise RuntimeError(res.get("error", "classify vía gateway falló"))
            vis = (res.get("result") or {}).get("visibility") or "unknown"
            return {
                "available": vis in ("public", "scheduled", "private"),
                "visibility": vis,
                "title": "",
                "via_gateway": True,
            }
    except Exception as exc:  # noqa: BLE001
        if slug:
            from api.services.egress_policy import requires_gateway

            if requires_gateway(slug):
                raise
        logger.debug("editorial_reviews: gateway classify no disponible: %s", exc)

    try:
        from yt_dlp import YoutubeDL
        with YoutubeDL({"quiet": True, "skip_download": True, "no_warnings": True}) as ydl:
            info = ydl.extract_info(video.get("yt_url") or video.get("yt_video_id"), download=False)
        return {"available": True, "visibility": "public", "title": info.get("title", "")}
    except Exception as exc:
        state = _classify_ytdlp_error(str(exc))
        if state == "removed":
            return {"available": False, "visibility": "removed", "error": str(exc)}
        # Fallo operativo (formato/petición/red/bot-check): estado desconocido,
        # no evidencia de retirada. El review no debe inventar "removed".
        return {"available": False, "visibility": "unknown", "error": str(exc)}


def _integrity_findings(conn, video, external):
    findings = []
    duplicate = conn.execute(
        "SELECT COUNT(*) AS count FROM videos WHERE yt_video_id = ? AND yt_video_id IS NOT NULL",
        (video["yt_video_id"],),
    ).fetchone()["count"]
    if duplicate > 1:
        findings.append({"type": "duplicate_youtube_id", "count": duplicate})
    if video["status"] in ("uploaded", "uploaded_private", "published") and not video["yt_video_id"]:
        findings.append({"type": "orphan_local_record"})
    if not video["thumbnail_path"] or not Path(video["thumbnail_path"]).is_file():
        findings.append({"type": "thumbnail_missing"})
    visibility = (external or {}).get("visibility", "unknown") or "unknown"
    if visibility in ("unknown", "error"):
        # Estado desconocido/error operativo: no emitir external_state (y menos
        # aún "removed"). Se reintentará en el próximo review.
        return findings
    if visibility != "public" or not (external or {}).get("available", True):
        findings.append({"type": "external_state", "visibility": visibility})
    return findings


def _run_video_review(db, row, now):
    with db._connect() as conn:
        video = conn.execute("SELECT * FROM videos WHERE id = ?", (row["video_id"],)).fetchone()
    video_dict = dict(video)
    external = fetch_external_video_state(video_dict)
    with db._connect() as conn:
        channel = conn.execute("SELECT slug FROM channels WHERE id = ?", (video["channel_id"],)).fetchone()
        stats = conn.execute(
            """SELECT * FROM video_stats_history
               WHERE video_id = ? AND fetched_at >= datetime('now', ?)
               ORDER BY fetched_at DESC LIMIT 1""",
            (video["id"], f"-{int(review_config(channel['slug'])['stats_max_age_days'])} days"),
        ).fetchone()
    cfg = get_channel_config(channel["slug"])
    stats_dict = dict(stats) if stats else {}
    if stats_dict:
        stats_dict["duration_seconds"] = video_dict.get("duracion_seg") or stats_dict.get("duration_seconds", 1)
    result = {
        "review_kind": row["review_kind"],
        "integrity_findings": _integrity_findings(conn, video, external),
        "external_state": external,
        "performance": classify_performance(stats_dict, cfg),
    }
    return result


def _run_daily_review(db, row):
    with db._connect() as conn:
        videos = conn.execute(
            "SELECT * FROM videos WHERE channel_id=? AND yt_video_id IS NOT NULL",
            (row["channel_id"],),
        ).fetchall()
        duplicate_ids = conn.execute(
            """SELECT yt_video_id, COUNT(*) AS count FROM videos
               WHERE channel_id=? AND yt_video_id IS NOT NULL
               GROUP BY yt_video_id HAVING COUNT(*) > 1""", (row["channel_id"],)
        ).fetchall()
    findings = [{"type": "duplicate_youtube_id", "youtube_id": r[0], "count": r[1]} for r in duplicate_ids]
    findings.extend({"type": "thumbnail_missing", "video_id": v["id"]}
                    for v in videos if not v["thumbnail_path"] or not Path(v["thumbnail_path"]).is_file())
    return {"videos_checked": len(videos), "integrity_findings": findings,
            "stats_policy": "manual_collection_only"}


def _alert(db, row, success, result=None, error=None):
    payload = result or {"error": error}
    entity_type = "video" if row["video_id"] is not None else "channel"
    emit_alert(db, entity_type=entity_type, entity_id=row["video_id"] or row["channel_id"], channel_id=row["channel_id"],
               alert_type="editorial_review_success" if success else "editorial_review_failed",
               severity="info" if success else "critical",
               title=f"Revisión editorial {row['review_kind']} {'completada' if success else 'fallida'}",
               message=json.dumps(payload, ensure_ascii=False, default=str), metadata=payload)


def _resolve_recovered_failure(db, row) -> int:
    """Cierra la alerta crítica de review fallida cuando ya no queda pendiente.

    Un review que falló por un error transitorio (p. ej. bot-check de yt-dlp)
    programa un reintento; si el reintento tiene éxito, la alerta crítica previa
    quedaría abierta para siempre. Solo se resuelve si NINGUNA fila del mismo
    vídeo (o del canal en la auditoría diaria) sigue en estado 'failed'.
    """
    try:
        with db._connect() as conn:
            if row["video_id"] is not None:
                pending = conn.execute(
                    "SELECT 1 FROM editorial_reviews WHERE video_id=? AND status='failed' LIMIT 1",
                    (row["video_id"],),
                ).fetchone()
                if pending:
                    return 0
                cur = conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                           message=COALESCE(message, '') ||
                           ' [Auto-resuelto: revisión recuperada]'
                       WHERE entity_type='video' AND entity_id=?
                         AND alert_type='editorial_review_failed' AND resolved=0""",
                    (row["video_id"],),
                )
            else:
                pending = conn.execute(
                    "SELECT 1 FROM editorial_reviews WHERE channel_id=? AND status='failed' LIMIT 1",
                    (row["channel_id"],),
                ).fetchone()
                if pending:
                    return 0
                cur = conn.execute(
                    """UPDATE pipeline_alerts
                       SET resolved=1, resolved_at=datetime('now'), acknowledged=1,
                           message=COALESCE(message, '') ||
                           ' [Auto-resuelto: auditoría recuperada]'
                       WHERE entity_type='channel' AND entity_id=?
                         AND alert_type='editorial_review_failed' AND resolved=0""",
                    (row["channel_id"],),
                )
            conn.commit()
            return cur.rowcount
    except Exception as exc:  # noqa: BLE001
        logger.debug("resolve recovered review failure failed: %s", exc)
        return 0


def process_due_reviews(db, now=None) -> dict:
    ensure_review_schema(db)
    now = now or datetime.now(timezone.utc)
    result = {"processed": 0, "succeeded": 0, "failed": 0}
    with db._connect() as conn:
        rows = conn.execute(
            """SELECT * FROM editorial_reviews
               WHERE status IN ('scheduled', 'failed') AND due_at <= ?
                 AND attempts < max_attempts ORDER BY due_at""",
            (now.isoformat(),),
        ).fetchall()
    for row in rows:
        try:
            with db._connect() as conn:
                conn.execute("UPDATE editorial_reviews SET status='running', attempts=attempts+1 WHERE id=?", (row["id"],))
                conn.commit()
            value = _run_daily_review(db, row) if row["video_id"] is None else _run_video_review(db, row, now)
            with db._connect() as conn:
                conn.execute("UPDATE editorial_reviews SET status='succeeded', result_json=?, completed_at=? WHERE id=?",
                             (json.dumps(value, ensure_ascii=False, default=str), now.isoformat(), row["id"]))
                conn.commit()
            _alert(db, row, True, value)
            _resolve_recovered_failure(db, row)
            result["succeeded"] += 1
        except Exception as exc:
            retry_at = now + timedelta(minutes=60)
            with db._connect() as conn:
                retry_delay = 60
                if row["video_id"] is not None:
                    channel = conn.execute("SELECT slug FROM channels WHERE id=?", (row["channel_id"],)).fetchone()
                    if channel:
                        retry_delay = int(review_config(channel["slug"])["retry_minutes"])
                retry_at = now + timedelta(minutes=retry_delay)
                conn.execute("UPDATE editorial_reviews SET status='failed', last_error=?, due_at=? WHERE id=?",
                             (str(exc), retry_at.isoformat(), row["id"]))
                conn.commit()
            _alert(db, row, False, error=str(exc))
            logger.exception("Editorial review failed for row %s", row["id"])
            result["failed"] += 1
        result["processed"] += 1
    return result
