"""Tablero semanal e informe del experimento ``growth-identidad-clusters-2026-12``.

Solo canal2-5 (lista cerrada ``config.growth_experiment``). Datos cerrados a
72 h (corte = hoy - 3 días) y separando las cohortes ``experiment`` y
``legacy`` creadas por la migración v77.

Reglas de lectura (docs/growth-experiment-2026-12/03-seguimiento.md):

* Cohortes de edad equivalente a 7 días: piezas publicadas hace 8–14 días.
* Medianas por pieza, CTR ponderado por impresiones, retención media.
* Horas de largos = ``watch_minutes / 60`` etiquetadas como
  "aprox. Analytics, no YPP".
* Si falta un dato se devuelve ``{"available": False, "status": "no disponible",
  "reason": ...}``; nunca se rellena con una estimación no declarada.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any

from config import growth_experiment as ge

logger = logging.getLogger("autotube.growth_weekly")

CUTOFF_DAYS = 3
COHORT_PUB_MIN_DAYS = 8
COHORT_PUB_MAX_DAYS = 14
DUPLICATE_COOLDOWN_DAYS = 45
HOURS_LABEL = "aprox. Analytics, no YPP"
YPP_TARGET_HOURS = 4000.0
YPP_STALE_DAYS_DEFAULT = 14
DATE_EXPR_VIDEO = (
    "date(coalesce(actual_published_at, published_at, target_public_at, uploaded_at))"
)
DATE_EXPR_SHORT = "date(coalesce(actual_published_at, publish_at, published_at, created_at))"
DATE_EXPR_VIDEO_ALIASED = {
    "p": "date(coalesce(p.actual_published_at, p.published_at, p.target_public_at, p.uploaded_at))",
    "v": "date(coalesce(v.actual_published_at, v.published_at, v.target_public_at, v.uploaded_at))",
}
DATE_EXPR_SHORT_ALIASED = {
    "p": "date(coalesce(p.actual_published_at, p.publish_at, p.published_at, p.created_at))",
}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def _iso(d: date | datetime) -> str:
    if isinstance(d, datetime):
        return d.date().isoformat()
    return d.isoformat()


def unavailable(reason: str) -> dict:
    return {
        "available": False,
        "status": "no disponible",
        "reason": str(reason or "sin datos")[:300],
    }


@contextmanager
def _connect(db):
    """Acepta ExtendedDatabase (``_connect``) o una conexión sqlite abierta."""
    if hasattr(db, "_connect"):
        with db._connect() as conn:
            yield conn
    else:
        yield db


def _rows(conn, sql: str, params: tuple = ()) -> list[dict]:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in (cur.description or [])]
    out: list[dict] = []
    for row in cur.fetchall():
        try:
            out.append({c: row[c] for c in cols})
        except Exception:  # noqa: BLE001 — tuple rows
            out.append(dict(zip(cols, row)))
    return out


def _one(conn, sql: str, params: tuple = ()) -> dict:
    rows = _rows(conn, sql, params)
    return rows[0] if rows else {}


def _section(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("growth_weekly: sección falló (%s): %s", fn.__name__, exc)
        return unavailable(f"{type(exc).__name__}: {exc}")


def resolve_cutoff_date(end=None, today=None) -> date:
    """Fecha de corte: ``end`` explícito o ``hoy - 72h``."""
    if end is not None:
        if isinstance(end, datetime):
            return end.date()
        if isinstance(end, date):
            return end
        return date.fromisoformat(str(end)[:10])
    if today is None:
        today_d = datetime.now(timezone.utc).date()
    elif isinstance(today, datetime):
        today_d = today.date()
    elif isinstance(today, date):
        today_d = today
    else:
        today_d = date.fromisoformat(str(today)[:10])
    return today_d - timedelta(days=CUTOFF_DAYS)


def _windows(end: date) -> dict:
    return {
        "recent_7d": (end - timedelta(days=6), end),
        "previous_7d": (end - timedelta(days=13), end - timedelta(days=7)),
        "recent_28d": (end - timedelta(days=27), end),
        "cohort_7d_published": (
            end - timedelta(days=COHORT_PUB_MAX_DAYS),
            end - timedelta(days=COHORT_PUB_MIN_DAYS),
        ),
    }


def week_key(end: date) -> str:
    iso = end.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


# ---------------------------------------------------------------------------
# Secciones del tablero
# ---------------------------------------------------------------------------
def _participant_channels(conn) -> dict[str, dict]:
    out: dict[str, dict] = {}
    rows = _rows(conn, "SELECT id, slug, name FROM channels ORDER BY id")
    for r in rows:
        slug = str(r.get("slug") or "").strip().lower()
        if ge.is_participant(slug):
            out[slug] = r
    return out


def _subs_metrics(conn, cid: int, end: date, windows: dict) -> dict:
    def _net(start: date, stop: date) -> dict:
        row = _one(
            conn,
            """SELECT COUNT(*) n,
                      COALESCE(SUM(subs_gained), 0) gained,
                      COALESCE(SUM(subs_lost), 0) lost
               FROM video_reach_daily
               WHERE channel_id = ? AND date BETWEEN ? AND ?""",
            (cid, _iso(start), _iso(stop)),
        )
        if int(row.get("n") or 0) == 0:
            return unavailable(
                f"sin datos de video_reach_daily ({_iso(start)} → {_iso(stop)})"
            )
        gained = int(row.get("gained") or 0)
        lost = int(row.get("lost") or 0)
        return {
            "available": True,
            "status": "ok",
            "gained": gained,
            "lost": lost,
            "net": gained - lost,
            "window": [_iso(start), _iso(stop)],
        }

    snap = _one(
        conn,
        """SELECT subscribers, fetched_at FROM channel_stats_history
           WHERE channel_id = ? AND subscribers IS NOT NULL AND subscribers > 0
             AND date(fetched_at) <= ?
           ORDER BY datetime(fetched_at) DESC, id DESC LIMIT 1""",
        (cid, _iso(end)),
    )
    if snap:
        subscribers_now = {
            "available": True,
            "status": "ok",
            "subscribers": int(snap.get("subscribers") or 0),
            "at": snap.get("fetched_at"),
        }
    else:
        subscribers_now = unavailable("sin snapshot de suscriptores hasta la fecha de corte")
    return {
        "net_7d": _net(*windows["recent_7d"]),
        "net_28d": _net(*windows["recent_28d"]),
        "subscribers_now": subscribers_now,
    }


def _long_hours_window(
    conn, channel_ids: list[int], start: date, stop: date, cohort: str | None = None
) -> dict:
    if not channel_ids:
        return unavailable("sin canales")
    cph = ",".join("?" * len(channel_ids))
    params: list[Any] = [*channel_ids, _iso(start), _iso(stop)]
    cohort_sql = ""
    if cohort is not None:
        cohort_sql = " AND EXISTS (SELECT 1 FROM videos v WHERE v.channel_id = r.channel_id AND v.yt_video_id = r.yt_video_id AND COALESCE(v.experiment_cohort, '') = ?)"
        params.append(cohort)
    row = _one(
        conn,
        f"""SELECT COUNT(*) n, COALESCE(SUM(r.watch_minutes), 0) watch_minutes
            FROM video_reach_daily r
            WHERE r.channel_id IN ({cph})
              AND r.date BETWEEN ? AND ?
              AND EXISTS (SELECT 1 FROM videos v
                          WHERE v.channel_id = r.channel_id
                            AND v.yt_video_id = r.yt_video_id){cohort_sql}""",
        tuple(params),
    )
    if int(row.get("n") or 0) == 0:
        return unavailable(
            f"sin datos de alcance de largos ({_iso(start)} → {_iso(stop)})"
            + (f", cohorte={cohort}" if cohort else "")
        )
    minutes = float(row.get("watch_minutes") or 0)
    return {
        "available": True,
        "status": "ok",
        "watch_hours_approx": round(minutes / 60.0, 1),
        "watch_minutes": round(minutes, 1),
        "window": [_iso(start), _iso(stop)],
        "label": HOURS_LABEL,
        "valid_for_ypp": False,
        "note": "watch_minutes/60; aproximación de Analytics, NO son horas YPP",
    }


def _long_hours(conn, channel_ids: list[int], windows: dict) -> dict:
    out: dict[str, Any] = {
        "label": HOURS_LABEL,
        "valid_for_ypp": False,
        "note": "watch_minutes/60; aproximación de Analytics, NO son horas YPP",
        "windows": {},
    }
    for label in ("recent_7d", "recent_28d"):
        start, stop = windows[label]
        out["windows"][label] = {
            "all": _long_hours_window(conn, channel_ids, start, stop, None),
            "experiment": _long_hours_window(conn, channel_ids, start, stop, "experiment"),
            "legacy": _long_hours_window(conn, channel_ids, start, stop, "legacy"),
        }
    return out


def _metrics_from_entity_rows(rows: list[dict]) -> dict:
    n = len(rows)
    imps = [float(r.get("imp") or 0) for r in rows]
    views = [float(r.get("views") or 0) for r in rows]
    total_imp = sum(imps)
    total_views = sum(views)
    ctr_num = sum(float(r.get("clk") or 0) for r in rows)
    subs = sum(float(r.get("subs") or 0) for r in rows)
    rets = [float(r["ret"]) for r in rows if r.get("ret") is not None]
    return {
        "n": n,
        "entities": n,
        "median_impressions": round(float(median(imps)), 1) if imps else None,
        "median_views": round(float(median(views)), 1) if views else None,
        "impressions_total": round(total_imp, 1),
        "views_total": round(total_views, 1),
        "weighted_ctr_pct": round(ctr_num / total_imp, 2) if total_imp else None,
        "retention_pct": round(sum(rets) / len(rets), 1) if rets else None,
        "subs_total": round(subs, 1),
        "subs_per_1000_views": (
            round(1000.0 * subs / total_views, 2) if total_views else None
        ),
    }


def _cohort_metrics(conn, channel_ids: list[int], slug_for_error: str,
                    fmt: str, cohort: str, pub_start: date,
                    pub_end: date, end: date) -> dict:
    if not channel_ids:
        return unavailable("sin canal")
    cph = ",".join("?" * len(channel_ids))
    if fmt == "long":
        table = "videos"
        date_expr = DATE_EXPR_VIDEO
        date_expr_p = DATE_EXPR_VIDEO_ALIASED["p"]
        id_col = "yt_video_id"
    else:
        table = "shorts"
        date_expr = DATE_EXPR_SHORT
        date_expr_p = DATE_EXPR_SHORT_ALIASED["p"]
        id_col = "youtube_id"
    reach_col = "yt_video_id"
    ent = _one(
        conn,
        f"""SELECT COUNT(*) n FROM {table}
            WHERE channel_id IN ({cph})
              AND COALESCE(experiment_cohort, '') = ?
              AND {id_col} IS NOT NULL
              AND {date_expr} BETWEEN ? AND ?""",
        (*channel_ids, cohort, _iso(pub_start), _iso(pub_end)),
    )
    if int(ent.get("n") or 0) == 0:
        return unavailable(
            f"sin {'largos' if fmt == 'long' else 'shorts'} en la cohorte 7d "
            f"(publicados {_iso(pub_start)} → {_iso(pub_end)}, cohorte={cohort})"
        )
    rows = _rows(
        conn,
        f"""SELECT p.channel_id AS cid, p.{id_col} AS entity_id,
                   COALESCE(SUM(r.impressions), 0) imp,
                   COALESCE(SUM(r.views), 0) views,
                   COALESCE(SUM(r.watch_minutes), 0) watch,
                   COALESCE(SUM(r.subs_gained), 0) subs,
                   COALESCE(SUM(CASE WHEN r.impressions > 0
                                     THEN r.impressions * r.impressions_ctr ELSE 0 END), 0) clk,
                   AVG(CASE WHEN r.retention_pct > 0 AND r.retention_pct <= 100
                            THEN r.retention_pct END) ret
            FROM {table} p
            JOIN video_reach_daily r
              ON r.channel_id = p.channel_id AND r.{reach_col} = p.{id_col}
            WHERE p.channel_id IN ({cph})
              AND COALESCE(p.experiment_cohort, '') = ?
              AND p.{id_col} IS NOT NULL
              AND {date_expr_p} BETWEEN ? AND ?
              AND r.date <= ?
            GROUP BY p.channel_id, p.{id_col}""",
        (*channel_ids, cohort, _iso(pub_start), _iso(pub_end), _iso(end)),
    )
    if not rows:
        return unavailable(
            f"sin datos de video_reach_daily para la cohorte 7d ({cohort}, {fmt})"
        )
    out = {
        "available": True,
        "status": "ok",
        "cohort": cohort,
        "format": fmt,
        "published_window": [_iso(pub_start), _iso(pub_end)],
        "reach_end": _iso(end),
        "cohort_entities": int(ent.get("n") or 0),
    }
    out.update(_metrics_from_entity_rows(rows))
    return out


def _thematic_affinity(conn, channel_ids: list[int], cohort: str,
                       start: date, stop: date) -> dict:
    if not channel_ids:
        return unavailable("sin canal")
    cph = ",".join("?" * len(channel_ids))
    total_n = 0
    on_n = 0
    queries = [
        f"""SELECT COUNT(*) n,
                   COALESCE(SUM(CASE WHEN niche_decision = 'on_niche' THEN 1 ELSE 0 END), 0) on_n
            FROM videos
            WHERE channel_id IN ({cph})
              AND COALESCE(experiment_cohort, '') = ?
              AND niche_decision IS NOT NULL AND niche_decision <> ''
              AND {DATE_EXPR_VIDEO} BETWEEN ? AND ?""",
        f"""SELECT COUNT(*) n,
                   COALESCE(SUM(CASE WHEN niche_decision = 'on_niche' THEN 1 ELSE 0 END), 0) on_n
            FROM shorts
            WHERE channel_id IN ({cph})
              AND COALESCE(experiment_cohort, '') = ?
              AND niche_decision IS NOT NULL AND niche_decision <> ''
              AND {DATE_EXPR_SHORT} BETWEEN ? AND ?""",
    ]
    for sql in queries:
        row = _one(conn, sql, (*channel_ids, cohort, _iso(start), _iso(stop)))
        total_n += int(row.get("n") or 0)
        on_n += int(row.get("on_n") or 0)
    if total_n == 0:
        return unavailable(
            f"sin piezas con decision de nicho en la ventana ({cohort})"
        )
    return {
        "available": True,
        "status": "ok",
        "cohort": cohort,
        "pieces_with_decision": total_n,
        "pieces_on_niche": on_n,
        "affinity_pct": round(100.0 * on_n / total_n, 1),
        "window": [_iso(start), _iso(stop)],
    }


def _cohort_map(conn, channel_ids: list[int], start: date, stop: date) -> dict[str, str]:
    """Mapa topic_norm/title -> cohort para atribuir duplicados recientes."""
    from pipeline.topic_dedup import normalize_topic

    out: dict[str, set[str]] = {}
    cph = ",".join("?" * len(channel_ids))
    rows: list[dict] = []
    try:
        rows += _rows(
            conn,
            f"""SELECT titulo_final AS title, experiment_cohort AS cohort
                FROM videos WHERE channel_id IN ({cph})
                  AND COALESCE(titulo_final, '') <> ''
                  AND {DATE_EXPR_VIDEO} BETWEEN ? AND ?""",
            (*channel_ids, _iso(start), _iso(stop)),
        )
    except sqlite3.Error:
        pass
    try:
        rows += _rows(
            conn,
            f"""SELECT title, experiment_cohort AS cohort
                FROM shorts WHERE channel_id IN ({cph})
                  AND COALESCE(title, '') <> ''
                  AND {DATE_EXPR_SHORT} BETWEEN ? AND ?""",
            (*channel_ids, _iso(start), _iso(stop)),
        )
    except sqlite3.Error:
        pass
    for r in rows:
        norm = normalize_topic(str(r.get("title") or ""))
        if not norm:
            continue
        out.setdefault(norm, set()).add(str(r.get("cohort") or ""))
    result: dict[str, str] = {}
    for norm, cohorts in out.items():
        if len(cohorts) == 1:
            result[norm] = next(iter(cohorts)) or "unknown"
        else:
            result[norm] = "mixed"
    return result


def _duplicate_topics(conn, channel_ids: list[int], windows: dict) -> dict:
    from pipeline.topic_dedup import (
        normalize_topic,
        shared_token_count,
        topic_similarity,
        topic_tokens,
        tokens_from_json,
    )

    if not channel_ids:
        return unavailable("sin canal")
    start, stop = windows["recent_7d"]
    lookback_start = start - timedelta(days=DUPLICATE_COOLDOWN_DAYS)
    cph = ",".join("?" * len(channel_ids))
    all_rows = _rows(
        conn,
        f"""SELECT id, channel_id, topic_label, topic_norm, tokens_json, created_at
            FROM consumed_topics
            WHERE channel_id IN ({cph})
              AND date(created_at) BETWEEN ? AND ?
            ORDER BY datetime(created_at), id""",
        (*channel_ids, _iso(lookback_start), _iso(stop)),
    )
    if not all_rows:
        return unavailable("sin temas registrados en consumed_topics en la ventana/cooldown")
    cohort_map = _cohort_map(conn, channel_ids, start, stop)
    parsed = []
    for r in all_rows:
        try:
            created = datetime.fromisoformat(str(r.get("created_at"))[:19])
        except ValueError:
            created = stop and datetime.combine(stop, datetime.min.time())
        toks = tokens_from_json(r.get("tokens_json")) or topic_tokens(
            str(r.get("topic_label") or "")
        )
        parsed.append({
            "id": r.get("id"),
            "channel_id": r.get("channel_id"),
            "label": str(r.get("topic_label") or ""),
            "norm": str(r.get("topic_norm") or normalize_topic(str(r.get("topic_label") or ""))),
            "tokens": toks,
            "created": created,
        })
    checked = 0
    duplicates = 0
    by_cohort: dict[str, dict] = {
        "experiment": {"checked": 0, "duplicates": 0},
        "legacy": {"checked": 0, "duplicates": 0},
        "unknown": {"checked": 0, "duplicates": 0},
        "mixed": {"checked": 0, "duplicates": 0},
    }
    samples: list[dict] = []
    for i, cur in enumerate(parsed):
        if not (start <= cur["created"].date() <= stop):
            continue
        checked += 1
        cohort = cohort_map.get(norm := cur["norm"], "unknown")
        by_cohort.setdefault(cohort, {"checked": 0, "duplicates": 0})
        by_cohort[cohort]["checked"] += 1
        matched = None
        for prev in parsed[:i]:
            if prev["channel_id"] != cur["channel_id"]:
                continue
            delta_days = (cur["created"] - prev["created"]).total_seconds() / 86400.0
            if delta_days < 0 or delta_days > DUPLICATE_COOLDOWN_DAYS:
                continue
            if shared_token_count(cur["tokens"], prev["tokens"]) < 2:
                continue
            if topic_similarity(cur["tokens"], prev["tokens"]) >= 0.5:
                matched = prev
                break
        if matched is not None:
            duplicates += 1
            by_cohort[cohort]["duplicates"] += 1
            if len(samples) < 10:
                samples.append({
                    "topic": cur["label"][:120],
                    "previous": matched["label"][:120],
                    "cohort": cohort,
                })
    return {
        "available": True,
        "status": "ok",
        "cooldown_days": DUPLICATE_COOLDOWN_DAYS,
        "window": [_iso(start), _iso(stop)],
        "checked": checked,
        "duplicates": duplicates,
        "rate_pct": round(100.0 * duplicates / checked, 1) if checked else None,
        "by_cohort": by_cohort,
        "samples": samples,
    }


def _pillar_metrics(conn, channel_ids: list[int], windows: dict) -> dict:
    if not channel_ids:
        return unavailable("sin canal")
    start, stop = windows["cohort_7d_published"]
    cph = ",".join("?" * len(channel_ids))
    ent = _one(
        conn,
        f"""SELECT COUNT(*) n FROM videos
            WHERE channel_id IN ({cph})
              AND yt_video_id IS NOT NULL
              AND COALESCE(niche_pilar, '') <> ''
              AND {DATE_EXPR_VIDEO} BETWEEN ? AND ?""",
        (*channel_ids, _iso(start), _iso(stop)),
    )
    if int(ent.get("n") or 0) == 0:
        return unavailable("sin datos de niche_pilar en la cohorte 7d")
    rows = _rows(
        conn,
        f"""SELECT v.experiment_cohort AS cohort, v.niche_pilar AS pilar,
                   v.channel_id AS cid, v.yt_video_id AS entity_id,
                   COALESCE(SUM(r.impressions), 0) imp,
                   COALESCE(SUM(r.views), 0) views,
                   COALESCE(SUM(r.watch_minutes), 0) watch,
                   COALESCE(SUM(r.subs_gained), 0) subs,
                   COALESCE(SUM(CASE WHEN r.impressions > 0
                                     THEN r.impressions * r.impressions_ctr ELSE 0 END), 0) clk,
                   AVG(CASE WHEN r.retention_pct > 0 AND r.retention_pct <= 100
                            THEN r.retention_pct END) ret
            FROM videos v
            JOIN video_reach_daily r
              ON r.channel_id = v.channel_id AND r.yt_video_id = v.yt_video_id
            WHERE v.channel_id IN ({cph})
              AND v.yt_video_id IS NOT NULL
              AND COALESCE(v.niche_pilar, '') <> ''
              AND {DATE_EXPR_VIDEO_ALIASED['v']} BETWEEN ? AND ?
              AND r.date <= ?
            GROUP BY v.experiment_cohort, v.niche_pilar, v.channel_id, v.yt_video_id""",
        (*channel_ids, _iso(start), _iso(stop), _iso(stop)),
    )
    if not rows:
        return unavailable("sin datos de alcance para piezas con niche_pilar")
    grouped: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        cohort = str(r.get("cohort") or "")
        pilar = str(r.get("pilar") or "") or "(sin pilar)"
        grouped.setdefault(cohort, {}).setdefault(pilar, []).append(r)
    out: dict[str, Any] = {"available": True, "status": "ok", "by_cohort": {}}
    for cohort in ("experiment", "legacy"):
        pdata = grouped.get(cohort)
        if not pdata:
            out["by_cohort"][cohort] = unavailable(
                f"sin piezas con niche_pilar en la cohorte {cohort}"
            )
            continue
        pillars = {}
        for pilar, prows in sorted(pdata.items()):
            metrics = _metrics_from_entity_rows(prows)
            pillars[pilar] = metrics
        best = max(pillars.items(), key=lambda kv: (kv[1]["median_impressions"] or 0))
        worst = min(pillars.items(), key=lambda kv: (kv[1]["median_impressions"] or 0))
        out["by_cohort"][cohort] = {
            "available": True,
            "status": "ok",
            "pillars": pillars,
            "best": best[0],
            "worst": worst[0],
        }
    return out


def _controller_gates(conn, db, slug: str, now: datetime) -> dict:
    row = _one(
        conn,
        "SELECT value FROM system_state WHERE key = ?",
        ("growth_experiment_state_v1",),
    )
    if not row or not row.get("value"):
        return unavailable("sin estado del controlador (growth_experiment_state_v1)")
    try:
        state = json.loads(row["value"])
    except (ValueError, TypeError):
        return unavailable("estado del controlador inválido (JSON)")
    ch = (state.get("channels") or {}).get(slug) or {}
    out = {
        "available": True,
        "status": "ok",
        "source": "controller_state",
        "phase": state.get("phase"),
        "bonus": dict(ch.get("bonus") or {}),
        "gate": ch.get("gate") or {"long": {}, "short": {}},
        "last_eval": ch.get("last_eval"),
        "granted_at": ch.get("granted_at"),
        "revoked_at": ch.get("revoked_at"),
    }
    # Evaluación en vivo si tenemos ExtendedDatabase (no con sqlite3 crudo).
    if hasattr(db, "get_channels"):
        try:
            from api.services import growth_controller as gc
            st = gc.load_state(db)
            out["live"] = gc.evaluate_gates(db, st, slug, now=now)
            out["source"] = "controller_state+live"
        except Exception:  # noqa: BLE001
            pass
    return out


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip().replace(" ", "T", 1)
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _studio_stale_days() -> float:
    import os
    try:
        raw = os.getenv("STUDIO_STATS_STALE_DAYS")
        return max(1.0, float(raw) if raw not in (None, "") else float(YPP_STALE_DAYS_DEFAULT))
    except (TypeError, ValueError):
        return float(YPP_STALE_DAYS_DEFAULT)


def _ypp_studio(conn, slug: str, now: datetime) -> dict:
    """Proyección de monetización YPP: SOLO horas con origen ``studio``.

    Nunca mezcla la aproximación de Analytics (``watch_minutes/60``). Si no hay
    lectura de Studio con origen ``studio`` devuelve ``status='sin dato'``.
    """
    candidates: list[dict] = []
    try:
        row = _one(
            conn, "SELECT value FROM system_state WHERE key = ?",
            (f"studio_stats_{slug}",),
        )
        if row.get("value"):
            data = json.loads(row["value"])
            if (
                isinstance(data, dict)
                and data.get("hours") is not None
                and (data.get("source") or "studio") == "studio"
            ):
                candidates.append({
                    "hours": float(data["hours"]),
                    "source": "studio",
                    "checked_at": data.get("checked_at"),
                    "available": bool(data.get("available", True)),
                    "stale": False,
                    "subscribers": data.get("subscribers"),
                    "reason": data.get("reason"),
                })
    except (ValueError, TypeError, KeyError):
        pass
    try:
        row = _one(
            conn, "SELECT value FROM system_state WHERE key = ?",
            ("growth_experiment_state_v1",),
        )
        if row.get("value"):
            state = json.loads(row["value"])
            entry = ((state.get("ypp") or {}).get(slug)) or {}
            if entry.get("hours") is not None and entry.get("source") == "studio":
                candidates.append({
                    "hours": float(entry["hours"]),
                    "source": "studio",
                    "checked_at": entry.get("confirmed_at") or entry.get("checked_at"),
                    "available": bool(entry.get("available", True)),
                    "stale": False,
                    "subscribers": entry.get("subscribers"),
                    "reason": entry.get("reason"),
                })
    except (ValueError, TypeError, KeyError):
        pass

    if not candidates:
        return {
            "available": False,
            "status": "sin dato",
            "source": "none",
            "reason": "sin lectura de YouTube Studio con origen studio (no se usa Analytics)",
        }
    # Preferir la lectura más reciente (y entre iguales, la disponible).
    def _sort_key(c):
        dt = _parse_ts(c.get("checked_at"))
        return (dt or datetime.min.replace(tzinfo=timezone.utc), bool(c.get("available")))
    best = sorted(candidates, key=_sort_key)[-1]
    dt = _parse_ts(best.get("checked_at"))
    stale = bool(
        dt is not None
        and (now - dt).total_seconds() > _studio_stale_days() * 86400.0
    )
    hours = float(best["hours"])
    out = {
        "available": True,
        "status": "ok",
        "value": hours,
        "hours": hours,
        "source": "studio",
        "checked_at": best.get("checked_at"),
        "stale": stale,
        "reading_available": bool(best.get("available")),
        "target_hours": YPP_TARGET_HOURS,
        "progress_pct": round(hours / YPP_TARGET_HOURS * 100.0, 2) if YPP_TARGET_HOURS else None,
        "note": "solo horas con origen YouTube Studio (YPP); no mezcla Analytics",
    }
    if best.get("subscribers") is not None:
        out["subscribers"] = best["subscribers"]
    if best.get("reason"):
        out["reason"] = best["reason"]
    return out


def _risk(conn, cid: int) -> dict:
    out: dict[str, Any] = {
        "strikes": unavailable("strikes no consultados en tablero offline (0 cuota)"),
        "eliminations": unavailable("eliminaciones no consultadas en tablero offline (0 cuota)"),
    }
    try:
        row = _one(
            conn,
            "SELECT COUNT(*) n FROM pipeline_alerts WHERE channel_id = ? AND COALESCE(resolved, 0) = 0",
            (cid,),
        )
        out["open_alerts"] = {
            "available": True,
            "status": "ok",
            "count": int(row.get("n") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        out["open_alerts"] = unavailable(f"pipeline_alerts no disponible: {exc}")
    return out


# ---------------------------------------------------------------------------
# API principal
# ---------------------------------------------------------------------------
def build_dashboard(db, end=None, today=None, now: datetime | None = None) -> dict:
    """Construye el tablero semanal (solo lectura) para canal2-5."""
    end_d = resolve_cutoff_date(end=end, today=today)
    windows = _windows(end_d)
    now_dt = now or datetime.now(timezone.utc)
    generated_at = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pub_start, pub_end = windows["cohort_7d_published"]
    recent_start, recent_stop = windows["recent_7d"]

    with _connect(db) as conn:
        channels = _participant_channels(conn)
        channel_ids = [int(c["id"]) for c in channels.values()]
        channel_reports: dict[str, dict] = {}
        for slug in ge.participants():
            ch = channels.get(slug)
            if ch is None:
                channel_reports[slug] = {
                    "slug": slug,
                    "name": slug,
                    "channel_id": None,
                    "error": unavailable("canal no encontrado en la BD"),
                }
                continue
            cid = int(ch["id"])
            cohorts = {
                "experiment": {
                    "long_7d": _section(
                        _cohort_metrics, conn, [cid], slug, "long", "experiment",
                        pub_start, pub_end, end_d,
                    ),
                    "short_7d": _section(
                        _cohort_metrics, conn, [cid], slug, "short", "experiment",
                        pub_start, pub_end, end_d,
                    ),
                },
                "legacy": {
                    "long_7d": _section(
                        _cohort_metrics, conn, [cid], slug, "long", "legacy",
                        pub_start, pub_end, end_d,
                    ),
                    "short_7d": _section(
                        _cohort_metrics, conn, [cid], slug, "short", "legacy",
                        pub_start, pub_end, end_d,
                    ),
                },
            }
            affinity = {
                "experiment": _section(
                    _thematic_affinity, conn, [cid], "experiment", recent_start, recent_stop
                ),
                "legacy": _section(
                    _thematic_affinity, conn, [cid], "legacy", recent_start, recent_stop
                ),
            }
            channel_reports[slug] = {
                "slug": slug,
                "name": ch.get("name") or slug,
                "channel_id": cid,
                "subs": _section(_subs_metrics, conn, cid, end_d, windows),
                "long_hours_approx": _section(_long_hours, conn, [cid], windows),
                "ypp_studio": _section(_ypp_studio, conn, slug, now_dt),
                "cohorts": cohorts,
                "thematic_affinity": affinity,
                "duplicate_topics": _section(_duplicate_topics, conn, [cid], windows),
                "by_pillar": _section(_pillar_metrics, conn, [cid], windows),
                "gates": _section(_controller_gates, conn, db, slug, now_dt),
                "risk": _section(_risk, conn, cid),
            }

        # Conjunto (todos los participantes)
        all_ids = list(channel_ids)
        summary = {
            "channels": list(ge.participants()),
            "cohorts": {
                "experiment": {
                    "long_7d": _section(
                        _cohort_metrics, conn, all_ids, "conjunto", "long", "experiment",
                        pub_start, pub_end, end_d,
                    ),
                    "short_7d": _section(
                        _cohort_metrics, conn, all_ids, "conjunto", "short", "experiment",
                        pub_start, pub_end, end_d,
                    ),
                },
                "legacy": {
                    "long_7d": _section(
                        _cohort_metrics, conn, all_ids, "conjunto", "long", "legacy",
                        pub_start, pub_end, end_d,
                    ),
                    "short_7d": _section(
                        _cohort_metrics, conn, all_ids, "conjunto", "short", "legacy",
                        pub_start, pub_end, end_d,
                    ),
                },
            },
            "thematic_affinity": {
                "experiment": _section(
                    _thematic_affinity, conn, all_ids, "experiment",
                    recent_start, recent_stop,
                ),
                "legacy": _section(
                    _thematic_affinity, conn, all_ids, "legacy",
                    recent_start, recent_stop,
                ),
            },
            "duplicate_topics": _section(_duplicate_topics, conn, all_ids, windows),
            "by_pillar": _section(_pillar_metrics, conn, all_ids, windows),
            "subs_net_7d": _section(_pooled_subs, conn, all_ids, windows["recent_7d"]),
            "subs_net_28d": _section(_pooled_subs, conn, all_ids, windows["recent_28d"]),
            "long_hours_approx": _section(_long_hours, conn, all_ids, windows),
            "ypp_studio": {
                slug: (channel_reports.get(slug) or {}).get("ypp_studio")
                for slug in ge.participants()
            },
        }

    return {
        "experiment_id": ge.EXPERIMENT_ID,
        "scope": "canal2-5",
        "participant_slugs": list(ge.participants()),
        "generated_at": generated_at,
        "cutoff": {
            "cutoff_date": _iso(end_d),
            "cutoff_days": CUTOFF_DAYS,
            "note": "datos cerrados a 72 h (corte = hoy - 3 días)",
        },
        "windows": {
            k: [_iso(v[0]), _iso(v[1])] for k, v in windows.items()
        },
        "channels": channel_reports,
        "summary": summary,
        "scope_note": (
            "Experimento exclusivo de canal2-5. Los canales nuevos (canal6+) "
            "quedan excluidos y no aparecen en este tablero."
        ),
    }


def _pooled_subs(conn, channel_ids: list[int], window: tuple[date, date]) -> dict:
    if not channel_ids:
        return unavailable("sin canales")
    start, stop = window
    cph = ",".join("?" * len(channel_ids))
    row = _one(
        conn,
        f"""SELECT COUNT(*) n, COALESCE(SUM(subs_gained), 0) g,
                   COALESCE(SUM(subs_lost), 0) l
            FROM video_reach_daily
            WHERE channel_id IN ({cph}) AND date BETWEEN ? AND ?""",
        (*channel_ids, _iso(start), _iso(stop)),
    )
    if int(row.get("n") or 0) == 0:
        return unavailable(f"sin datos de video_reach_daily ({_iso(start)} → {_iso(stop)})")
    g = int(row.get("g") or 0)
    l = int(row.get("l") or 0)
    return {
        "available": True,
        "status": "ok",
        "gained": g,
        "lost": l,
        "net": g - l,
        "window": [_iso(start), _iso(stop)],
    }


# ---------------------------------------------------------------------------
# Render del informe semanal
# ---------------------------------------------------------------------------
def _fmt_num(v, suffix: str = "") -> str:
    if v is None:
        return "no disponible"
    if isinstance(v, float):
        return f"{v:,.1f}{suffix}"
    if isinstance(v, int):
        return f"{v:,}{suffix}"
    return f"{v}{suffix}"


def _fmt_section(d: dict | None, val_fn) -> str:
    if not isinstance(d, dict):
        return "no disponible (sin datos)"
    if not d.get("available"):
        return f"no disponible ({d.get('reason', 'sin datos')})"
    return val_fn(d)


def _md_cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _render_weekly_markdown(dashboard: dict) -> str:
    cutoff = dashboard.get("cutoff", {})
    windows = dashboard.get("windows", {})
    channels = dashboard.get("channels", {})
    summary = dashboard.get("summary", {})
    slugs = dashboard.get("participant_slugs") or list(ge.participants())

    lines = [
        f"# Informe semanal — experimento `{dashboard.get('experiment_id')}`",
        "",
        f"- **Semana:** {week_key(date.fromisoformat(cutoff.get('cutoff_date')))}",
        f"- **Corte de datos:** {cutoff.get('cutoff_date')} "
        f"({cutoff.get('note')})",
        f"- **Extraído:** {dashboard.get('generated_at')}",
        f"- **Canales:** {', '.join(slugs)} (lista cerrada; 0 cuota)",
        "",
        "## Nota semanal",
        "",
        "```text",
        f"Semana:            {week_key(date.fromisoformat(cutoff.get('cutoff_date')))} "
        f"({windows.get('recent_7d', ['?', '?'])[0]} → {windows.get('recent_7d', ['?', '?'])[1]})",
        f"Corte de datos:    {cutoff.get('cutoff_date')} (extraído {dashboard.get('generated_at')})",
        f"Canales:           {', '.join(slugs)}",
        "",
        "Por canal:",
    ]

    def _gate_line(ch: dict) -> str:
        g = ch.get("gates") or {}
        if not g.get("available"):
            return f"pendiente ({g.get('reason', 'sin datos')})"
        gl = (g.get("gate") or {}).get("long") or {}
        gs = (g.get("gate") or {}).get("short") or {}
        bonus = g.get("bonus") or {}
        parts = []
        for label, gd in (("largos", gl), ("shorts", gs)):
            if not gd:
                parts.append(f"{label}: pendiente")
            elif gd.get("passed"):
                parts.append(f"{label}: cumple")
            else:
                parts.append(f"{label}: no cumple ({gd.get('reason') or 'sin dato'})")
        return f"{'; '.join(parts)}; bonus={int(bool(bonus.get('longs')))}/{int(bool(bonus.get('shorts')))}"

    for slug in slugs:
        ch = channels.get(slug) or {}
        if ch.get("error"):
            reason = (ch.get("error") or {}).get("reason", "canal no encontrado")
            lines.append(f"- {slug}: no disponible ({reason})")
            continue
        subs = ch.get("subs") or {}
        s7 = _fmt_section(subs.get("net_7d"), lambda d: _fmt_num(d.get("net")))
        s28 = _fmt_section(subs.get("net_28d"), lambda d: _fmt_num(d.get("net")))
        hours = ((ch.get("long_hours_approx") or {}).get("windows") or {}).get("recent_7d") or {}
        h7 = _fmt_section(hours.get("all"), lambda d: _fmt_num(d.get("watch_hours_approx"), " h"))
        h28win = ((ch.get("long_hours_approx") or {}).get("windows") or {}).get("recent_28d") or {}
        h28 = _fmt_section(h28win.get("all"), lambda d: _fmt_num(d.get("watch_hours_approx"), " h"))
        exp_long = ((ch.get("cohorts") or {}).get("experiment") or {}).get("long_7d") or {}
        leg_long = ((ch.get("cohorts") or {}).get("legacy") or {}).get("long_7d") or {}
        exp_short = ((ch.get("cohorts") or {}).get("experiment") or {}).get("short_7d") or {}
        leg_short = ((ch.get("cohorts") or {}).get("legacy") or {}).get("short_7d") or {}
        aff_e = ((ch.get("thematic_affinity") or {}).get("experiment")) or {}
        aff_l = ((ch.get("thematic_affinity") or {}).get("legacy")) or {}
        dups = ch.get("duplicate_topics") or {}

        def _cohort_long_txt(d):
            if not d.get("available"):
                return "no disponible (" + str(d.get("reason", "sin datos")) + ")"
            return (
                f"impr med {_fmt_num(d.get('median_impressions'))}, "
                f"CTR pond {_fmt_num(d.get('weighted_ctr_pct'), '%')}, "
                f"ret {_fmt_num(d.get('retention_pct'), '%')}"
            )

        def _cohort_short_txt(d):
            if not d.get("available"):
                return "no disponible (" + str(d.get("reason", "sin datos")) + ")"
            return (
                f"vistas med {_fmt_num(d.get('median_views'))}, "
                f"subs/1k {_fmt_num(d.get('subs_per_1000_views'))}"
            )

        def _aff_txt(d):
            if not d.get("available"):
                return "no disponible"
            return f"{_fmt_num(d.get('affinity_pct'), '%')} ({d.get('pieces_on_niche')}/{d.get('pieces_with_decision')})"

        dup_txt = (
            f"{dups.get('duplicates')} ({dups.get('rate_pct')}% de {dups.get('checked')})"
            if dups.get("available") else f"no disponible ({dups.get('reason')})"
        )
        lines += [
            f"- {slug}: Subs netos 7 d / 28 d: {s7} / {s28}",
            f"  - Horas largos 7 d / 28 d ({HOURS_LABEL}): {h7} / {h28}",
            f"  - Largos 7 d edad: exp [{_cohort_long_txt(exp_long)}] · legacy [{_cohort_long_txt(leg_long)}]",
            f"  - Shorts 7 d edad: exp [{_cohort_short_txt(exp_short)}] · legacy [{_cohort_short_txt(leg_short)}]",
            f"  - Afinidad temática exp/legacy: {_aff_txt(aff_e)} / {_aff_txt(aff_l)} · duplicados: {dup_txt}",
            f"  - Strikes / eliminaciones / alertas: no disponible (ver §Riesgo)",
            f"  - Gate: {_gate_line(ch)}",
        ]

    lines += [
        "",
        "Conjunto:",
        f"- ¿Mejoran subs y horas a la vez? mixto — subs netos 7 d: "
        f"{_fmt_section(summary.get('subs_net_7d'), lambda d: _fmt_num(d.get('net')))}, "
        f"horas largos 7 d: "
        f"{_fmt_section((((summary.get('long_hours_approx') or {}).get('windows') or {}).get('recent_7d') or {}).get('all'), lambda d: _fmt_num(d.get('watch_hours_approx'), ' h'))}",
        "- Incidencias operativas (cola, cuota, drenaje): revisar panel/estado del controlador",
        "- Decisión de la semana (mantener / suspender bonus / revertir): pendiente de revisión",
        "```",
        "",
        "## Instantánea por canal (§2.2)",
        "",
        "| Campo | " + " | ".join(slugs) + " |",
        "|---|" + "---|" * len(slugs),
    ]

    def _cell_subs_net(slug, key):
        ch = channels.get(slug) or {}
        return _fmt_section(
            ((ch.get("subs") or {}).get(key)), lambda d: _fmt_num(d.get("net"))
        )

    def _cell_subs_now(slug):
        ch = channels.get(slug) or {}
        return _fmt_section(
            ((ch.get("subs") or {}).get("subscribers_now")),
            lambda d: f"{_fmt_num(d.get('subscribers'))} ({d.get('at') or 's/f'})",
        )

    def _cell_hours(slug, win):
        ch = channels.get(slug) or {}
        d = (((ch.get("long_hours_approx") or {}).get("windows") or {}).get(win) or {}).get("all") or {}
        return _fmt_section(d, lambda x: _fmt_num(x.get("watch_hours_approx"), " h"))

    def _cell_ypp_studio(slug):
        ch = channels.get(slug) or {}
        d = ch.get("ypp_studio") or {}
        if not d.get("available"):
            return d.get("status") or "sin dato"
        txt = f"{_fmt_num(d.get('hours'), ' h')} ({d.get('source')}"
        if d.get("checked_at"):
            txt += f", {d.get('checked_at')}"
        if d.get("stale"):
            txt += ", stale"
        return txt + ")"

    def _cell_cohort(slug, cohort, fmt, field):
        ch = channels.get(slug) or {}
        d = (((ch.get("cohorts") or {}).get(cohort) or {}).get(f"{fmt}_7d")) or {}
        if not d.get("available"):
            return "no disponible (" + str(d.get("reason", "sin datos"))[:60] + ")"
        val = d.get(field)
        if val is None:
            return "no disponible"
        if field in ("weighted_ctr_pct", "retention_pct"):
            return _fmt_num(val, "%")
        return _fmt_num(val)

    def _cell_both(slug, cohort, fmt, field):
        val = _cell_cohort(slug, cohort, fmt, field)
        return val

    rows_spec = [
        ("Subs actuales", lambda s: _cell_subs_now(s)),
        ("Subs netos 7 d", lambda s: _cell_subs_net(s, "net_7d")),
        ("Subs netos 28 d", lambda s: _cell_subs_net(s, "net_28d")),
        ("Horas públicas largos 7 d (aprox. Analytics, no YPP)", lambda s: _cell_hours(s, "recent_7d")),
        ("Horas públicas largos 28 d (aprox. Analytics, no YPP)", lambda s: _cell_hours(s, "recent_28d")),
        ("Horas YPP Studio (solo origen studio; si falta: sin dato)", lambda s: _cell_ypp_studio(s)),
        ("Largos: impresiones/vídeo 7 d (exp / legacy)", lambda s: f"{_cell_cohort(s,'experiment','long','median_impressions')} / {_cell_cohort(s,'legacy','long','median_impressions')}"),
        ("Largos: CTR ponderado 7 d (exp / legacy)", lambda s: f"{_cell_cohort(s,'experiment','long','weighted_ctr_pct')} / {_cell_cohort(s,'legacy','long','weighted_ctr_pct')}"),
        ("Largos: retención 7 d (exp / legacy)", lambda s: f"{_cell_cohort(s,'experiment','long','retention_pct')} / {_cell_cohort(s,'legacy','long','retention_pct')}"),
        ("Shorts: vistas/vídeo 7 d (exp / legacy)", lambda s: f"{_cell_cohort(s,'experiment','short','median_views')} / {_cell_cohort(s,'legacy','short','median_views')}"),
        ("Shorts: subs/1.000 vistas 7 d (exp / legacy)", lambda s: f"{_cell_cohort(s,'experiment','short','subs_per_1000_views')} / {_cell_cohort(s,'legacy','short','subs_per_1000_views')}"),
        ("Afinidad temática (exp / legacy)", lambda s: f"{_fmt_section(((channels.get(s) or {}).get('thematic_affinity') or {}).get('experiment'), lambda d: _fmt_num(d.get('affinity_pct'), '%'))} / {_fmt_section(((channels.get(s) or {}).get('thematic_affinity') or {}).get('legacy'), lambda d: _fmt_num(d.get('affinity_pct'), '%'))}"),
        ("Duplicados (cooldown 45 d)", lambda s: (lambda d: f"{d.get('duplicates')} ({d.get('rate_pct')}%)" if d.get("available") else f"no disponible ({d.get('reason')})")((channels.get(s) or {}).get("duplicate_topics") or {})),
        ("Cluster: mejor / peor", lambda s: (lambda d: "no disponible" if not d.get("available") else ", ".join(f"{c}: {v.get('best')} / {v.get('worst')}" if v.get('available') else f"{c}: no disponible" for c, v in (d.get("by_cohort") or {}).items()))((channels.get(s) or {}).get("by_pillar") or {})),
        ("Riesgo: alertas abiertas", lambda s: _fmt_section(((channels.get(s) or {}).get("risk") or {}).get("open_alerts"), lambda d: _fmt_num(d.get("count")))),
    ]
    for label, fn in rows_spec:
        lines.append("| " + _md_cell(label) + " | " + " | ".join(_md_cell(fn(s)) for s in slugs) + " |")

    lines += [
        "",
        "## Estado de gates por canal (§2.3)",
        "",
        "| Canal | Gate largos | Gate shorts | Bonus activo |",
        "|---|---|---|---|",
    ]
    for slug in slugs:
        ch = channels.get(slug) or {}
        g = ch.get("gates") or {}
        if not g.get("available"):
            lines.append(f"| {slug} | pendiente | pendiente | no ({g.get('reason', 'sin datos')}) |")
            continue
        gl = (g.get("gate") or {}).get("long") or {}
        gs = (g.get("gate") or {}).get("short") or {}
        def _gtxt(gd):
            if not gd:
                return "pendiente"
            if gd.get("passed"):
                return "cumple"
            return f"no cumple ({gd.get('reason') or 'sin dato'})"
        bonus = g.get("bonus") or {}
        lines.append(
            f"| {slug} | {_md_cell(_gtxt(gl))} | {_md_cell(_gtxt(gs))} | "
            f"largos={'sí' if bonus.get('longs') else 'no'}, "
            f"shorts={'sí' if bonus.get('shorts') else 'no'} |"
        )

    lines += [
        "",
        "## Notas de lectura",
        "",
        "- Datos cerrados a 72 h (corte = hoy - 3 días).",
        "- Cohorte de edad equivalente: piezas publicadas hace 8–14 días.",
        "- Horas de largos aproximadas (`watch_minutes/60`): **aprox. Analytics, no YPP**.",
        "- Proyección de monetización YPP: solo horas con origen `studio`; si no hay lectura de Studio se muestra «sin dato» (nunca se mezcla con Analytics).",
        "- «no disponible» indica ausencia de dato con motivo; no se estima.",
        "",
        dashboard.get("scope_note", ""),
        "",
    ]
    return "\n".join(lines)


def update_snapshot_doc(dashboard: dict, doc_path: Path | str) -> bool:
    """Actualiza la tabla de instantánea del doc si existen los marcadores.

    Solo reemplaza el bloque entre ``<!-- WEEKLY_SNAPSHOT_START -->`` y
    ``<!-- WEEKLY_SNAPSHOT_END -->``. Si no hay marcadores no toca el fichero.
    """
    path = Path(doc_path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    start_marker = "<!-- WEEKLY_SNAPSHOT_START -->"
    end_marker = "<!-- WEEKLY_SNAPSHOT_END -->"
    if start_marker not in text or end_marker not in text:
        return False
    md = _render_weekly_markdown(dashboard)
    snapshot = md.split("## Instantánea por canal (§2.2)", 1)[-1]
    snapshot = snapshot.split("## Estado de gates por canal", 1)[0].strip()
    block = f"{start_marker}\n{snapshot}\n{end_marker}"
    start_idx = text.index(start_marker)
    end_idx = text.index(end_marker) + len(end_marker)
    new_text = text[:start_idx] + block + text[end_idx:]
    if new_text == text:
        return False
    path.write_text(new_text, encoding="utf-8")
    return True


def write_weekly_report(
    db,
    end=None,
    out_dir: Path | str | None = None,
    update_doc: bool = False,
    today=None,
    now: datetime | None = None,
) -> dict:
    """Genera ``reports/growth-experiment-weekly-<YYYY-WW>.md`` (+ JSON)."""
    dashboard = build_dashboard(db, end=end, today=today, now=now)
    cut = date.fromisoformat(dashboard["cutoff"]["cutoff_date"])
    wk = week_key(cut)
    if out_dir is None:
        root = Path(__file__).resolve().parent.parent.parent
        out_path = root / "reports"
    else:
        out_path = Path(out_dir)
        if not out_path.is_absolute():
            out_path = Path(__file__).resolve().parent.parent.parent / out_path
    out_path.mkdir(parents=True, exist_ok=True)
    md_path = out_path / f"growth-experiment-weekly-{wk}.md"
    json_path = out_path / f"growth-experiment-weekly-{wk}.json"
    md_path.write_text(_render_weekly_markdown(dashboard), encoding="utf-8")
    json_path.write_text(
        json.dumps(dashboard, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    doc_updated = False
    if update_doc:
        doc_path = (
            Path(__file__).resolve().parent.parent.parent
            / "docs" / "growth-experiment-2026-12" / "03-seguimiento.md"
        )
        try:
            doc_updated = update_snapshot_doc(dashboard, doc_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("weekly report: doc update failed: %s", exc)
    return {
        "week": wk,
        "cutoff_date": dashboard["cutoff"]["cutoff_date"],
        "markdown_path": str(md_path),
        "json_path": str(json_path),
        "doc_updated": doc_updated,
        "dashboard": dashboard,
    }
