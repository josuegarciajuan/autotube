"""Controlador autónomo del experimento ``growth-identidad-clusters-2026-12``.

Calcula la fase del experimento a partir de ``growth_experiment_started_at``,
aplica las acciones de cada fase de forma idempotente, concede/retira el +15 %
de volumen según los *gates* y deja TODO auditado en ``system_state``.

Alcance cerrado: solo ``canal2``..``canal5`` (``config/growth_experiment.py``).
Nunca toca canales fuera de ``EXPERIMENT_SLUGS`` ni el perfil de pacing, safety,
upload-spacing, content-safety ni ``planning_service``.

Contrato:
  - Estado persistido en ``system_state["growth_experiment_state_v1"]`` (JSON).
  - Todas las funciones son **fail-open** (capturan, loguean y devuelven estado
    sin lanzar). ``set_ypp_hours`` es la única que lanza ``ValueError`` para un
    slug ajeno (contrato explícito de la API/CLI).
  - ``status`` es estrictamente de lectura (nunca escribe).
  - Kill-switch: ``config.growth_experiment.EXPERIMENT_ENABLED``. Cuando está
    apagado, ``run_tick`` solo restaura la cadencia base si había bonus activo
    (para no dejar overrides colgados) y no aplica ninguna otra acción.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from statistics import median

from config import growth_experiment as ge
from api.time_utils import MADRID, UTC

logger = logging.getLogger("autotube.growth_controller")

STATE_KEY = "growth_experiment_state_v1"
STARTED_KEY = "growth_experiment_started_at"
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"

PHASES = ("S1", "S2_S3", "S4_S6", "S7_S8", "DONE")
BONUS_PHASES = ("S4_S6", "S7_S8")
EXPERIMENT_DAYS = 60

# Bonus semanal determinista (sin azar). Largos: martes/viernes; shorts:
# lunes/miércoles/sábado. ``date.weekday()``: Lun=0 … Dom=6.
LONGS_BONUS_WEEKDAYS = frozenset({1, 4})   # mar, vie
SHORTS_BONUS_WEEKDAYS = frozenset({0, 2, 5})  # lun, mié, sáb

_REVOKE_DROP_PCT = int(dict(ge.BONUS_REVOKE_RULE).get("kpi_principal_max_drop_pct", 15))
_REVOKE_WINDOWS = int(dict(ge.BONUS_REVOKE_RULE).get("consecutive_windows", 2))
TICK_STALE_MIN_DEFAULT = 120
YPP_STALE_DAYS_DEFAULT = 14


def ypp_stale_days() -> float:
    raw = os.getenv("STUDIO_STATS_STALE_DAYS")
    try:
        val = float(raw) if raw not in (None, "") else float(YPP_STALE_DAYS_DEFAULT)
    except (TypeError, ValueError):
        val = float(YPP_STALE_DAYS_DEFAULT)
    return max(1.0, val)


def _tick_stale_threshold_min() -> float:
    raw = os.getenv("GROWTH_EXPERIMENT_TICK_STALE_MIN")
    try:
        val = float(raw) if raw is not None and str(raw).strip() != "" else float(TICK_STALE_MIN_DEFAULT)
    except (TypeError, ValueError):
        val = float(TICK_STALE_MIN_DEFAULT)
    return max(1.0, val)


def _tick_age_info(last_tick, now) -> dict:
    """Edad del último tick en minutos + flag de frescura (stale > umbral)."""
    threshold = _tick_stale_threshold_min()
    dt = _parse_dt(last_tick)
    if dt is None:
        return {
            "last_tick": last_tick,
            "tick_age_min": None,
            "tick_stale": False,
            "tick_stale_threshold_min": threshold,
        }
    age_min = max(0.0, (_now(now) - dt).total_seconds() / 60.0)
    return {
        "last_tick": last_tick,
        "tick_age_min": round(age_min, 1),
        "tick_stale": bool(age_min > threshold),
        "tick_stale_threshold_min": threshold,
    }


def _short_drain_active(db) -> bool:
    """True si ``system_state['short_drain_mode'] == 'true'`` (bloquea bonus shorts)."""
    try:
        raw = db.get_system_state("short_drain_mode")
    except Exception:  # noqa: BLE001
        return False
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# Utilidades de tiempo / estado
# ---------------------------------------------------------------------------
def _now(now=None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=UTC)
    dt = _parse_dt(now)
    return dt or datetime.now(UTC)


def _parse_dt(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    raw = str(value).strip().replace(" ", "T", 1)
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _stamp(dt: datetime | None = None) -> str:
    return _now(dt).astimezone(UTC).strftime(TS_FORMAT)


def _madrid_day(dt: datetime):
    return _now(dt).astimezone(MADRID).date()


def _enabled() -> bool:
    """Kill-switch leído dinámicamente (permite monkeypatch en tests)."""
    return bool(getattr(ge, "EXPERIMENT_ENABLED", False))


def _new_state() -> dict:
    return {
        "version": 1,
        "started_at": None,
        "phase": "S1",
        "phase_since": None,
        "last_tick": None,
        "completed": False,
        "phase_override": None,
        "baseline": {},
        "channels": {},
        "ypp": {},
        "actions": [],
        "interventions": [],
        "phase_summary": {},
    }


def _ensure_state(state: dict) -> dict:
    if not isinstance(state, dict):
        state = _new_state()
    for key, value in _new_state().items():
        state.setdefault(key, value)
    for slug in ge.participants():
        ch = state["channels"].setdefault(slug, {})
        ch.setdefault("bonus", {"longs": False, "shorts": False})
        ch.setdefault("last_eval", None)
        ch.setdefault("gate", {"long": {}, "short": {}})
        ch.setdefault("revoked_windows", 0)
        ch.setdefault("last_revoke_window", None)
        ch.setdefault("override_baseline", None)
        ch.setdefault("granted_at", None)
        ch.setdefault("revoked_at", None)
        state["ypp"].setdefault(
            slug,
            {
                "hours": None,
                "confirmed_at": None,
                "source": None,
                "available": None,
                "reason": None,
            },
        )
    # Elimina cualquier canal ajeno que se hubiera colado en el estado.
    for slug in list(state["channels"]):
        if not ge.is_participant(slug):
            state["channels"].pop(slug, None)
    for slug in list(state["ypp"]):
        if not ge.is_participant(slug):
            state["ypp"].pop(slug, None)
    if not isinstance(state.get("actions"), list):
        state["actions"] = []
    if not isinstance(state.get("interventions"), list):
        state["interventions"] = []
    if not isinstance(state.get("phase_summary"), dict):
        state["phase_summary"] = {}
    return state


def load_state(db) -> dict:
    try:
        raw = db.get_system_state(STATE_KEY)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo leer %s", STATE_KEY)
        raw = None
    state = _new_state()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                state = data
        except (ValueError, TypeError):
            logger.warning("Estado %s inválido; se reinicia el esqueleto", STATE_KEY)
    return _ensure_state(state)


def save_state(db, state: dict) -> None:
    try:
        db.set_system_state(STATE_KEY, json.dumps(state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo guardar %s", STATE_KEY)


def _record_action(state: dict, phase: str, slug: str, action: str, at: str) -> bool:
    """Registra una acción una sola vez por (fase, slug, acción)."""
    for entry in state.get("actions", []):
        if (
            entry.get("phase") == phase
            and entry.get("slug") == slug
            and entry.get("action") == action
        ):
            return False
    state["actions"].append(
        {"at": at, "phase": phase, "slug": slug, "action": action}
    )
    return True


def _add_intervention(state: dict, text: str, at: str) -> None:
    state["interventions"].append({"at": at, "text": text})


# ---------------------------------------------------------------------------
# Fase
# ---------------------------------------------------------------------------
def compute_phase(state: dict, now=None) -> str:
    override = state.get("phase_override")
    if override in PHASES:
        return override
    started = _parse_dt(state.get("started_at"))
    if started is None:
        return "S1"
    days = (_madrid_day(now) - _madrid_day(started)).days
    if days < 0:
        days = 0
    if days <= 6:
        return "S1"
    if days <= 20:
        return "S2_S3"
    if days <= 48:
        return "S4_S6"
    if days <= 59:
        return "S7_S8"
    return "DONE"


def _days_elapsed(state: dict, now=None) -> int | None:
    started = _parse_dt(state.get("started_at"))
    if started is None:
        return None
    return max(0, (_madrid_day(now) - _madrid_day(started)).days)


def todays_bonus(state: dict, slug: str, day) -> dict:
    """Bonus determinista del día para un canal (0 si no aplica)."""
    try:
        slug = ge.assert_participant(slug)
    except ValueError:
        return {"longs": 0, "shorts": 0}
    entry = (state.get("channels", {}).get(slug) or {}).get("bonus") or {}
    weekday = _madrid_day(day).weekday()
    longs = 1 if (entry.get("longs") and weekday in LONGS_BONUS_WEEKDAYS) else 0
    shorts = 1 if (entry.get("shorts") and weekday in SHORTS_BONUS_WEEKDAYS) else 0
    return {"longs": longs, "shorts": shorts}


# ---------------------------------------------------------------------------
# Acceso a canales / cadencia (lee policy sin tocar el perfil)
# ---------------------------------------------------------------------------
def _channel_map(db) -> dict:
    try:
        rows = db.get_channels(active_only=False) or []
    except Exception:  # noqa: BLE001
        logger.exception("No se pudieron listar canales")
        return {}
    return {r.get("slug"): r for r in rows if r.get("slug")}


def _channel_id(cmap: dict, slug: str) -> int | None:
    row = cmap.get(slug) or {}
    try:
        return int(row.get("id")) if row.get("id") is not None else None
    except (TypeError, ValueError):
        return None


def _current_base(db, channel_id: int) -> tuple[int, int]:
    """Cadencia base actual (sin bonus de rotación) leída del resolver."""
    try:
        from api.services.channel_policy import resolve_channel_policy_values

        values = resolve_channel_policy_values(
            channel_id, db=db, include_rotation=False
        )
        return (
            int(values.get("public_longform_per_day") or 0),
            int(values.get("native_shorts_per_day") or 0),
        )
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo resolver la política del canal %s", channel_id)
        return 0, 0


# ---------------------------------------------------------------------------
# Recolección de métricas (video_reach_daily)
# ---------------------------------------------------------------------------
def _aggregate_reach(db, channel_id: int, yt_ids: list[str]) -> list[dict]:
    ids = [i for i in yt_ids if i]
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    sql = f"""SELECT yt_video_id,
                     COALESCE(SUM(impressions),0) AS imp,
                     COALESCE(SUM(views),0) AS views,
                     COALESCE(SUM(CASE WHEN impressions>0
                                  THEN impressions*impressions_ctr/100.0 ELSE 0 END),0) AS clk,
                     COALESCE(SUM(subs_gained),0) AS subs,
                     AVG(CASE WHEN retention_pct>0 AND retention_pct<=100
                              THEN retention_pct END) AS ret
              FROM video_reach_daily
              WHERE channel_id = ? AND yt_video_id IN ({placeholders})
              GROUP BY yt_video_id"""
    try:
        with db._connect() as conn:
            rows = conn.execute(sql, (channel_id, *ids)).fetchall()
        return [dict(r) for r in rows]
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo agregar reach para canal %s", channel_id)
        return []


def _cohort_filter(cohort: str | None, alias: str = "") -> tuple[str, tuple]:
    """Devuelve (cláusula SQL, params) para filtrar por ``experiment_cohort``.

    ``cohort=None`` no filtra (baseline histórico / baseline congelado).
    ``cohort="experiment"`` excluye legacy y filas vacías.
    """
    if cohort is None:
        return "", ()
    col = f"{alias}.experiment_cohort" if alias else "experiment_cohort"
    return f" AND COALESCE({col}, '') = ?", (str(cohort),)


def _long_ids_between(db, channel_id: int, start: str, end: str,
                      cohort: str | None = None) -> list[str]:
    clause, cparams = _cohort_filter(cohort)
    sql = f"""SELECT yt_video_id FROM videos
             WHERE channel_id = ? AND yt_video_id IS NOT NULL
               AND date(coalesce(actual_published_at, published_at,
                                 target_public_at, uploaded_at))
                   BETWEEN date(?) AND date(?){clause}"""
    try:
        with db._connect() as conn:
            rows = conn.execute(sql, (channel_id, start, end, *cparams)).fetchall()
        return [r["yt_video_id"] for r in rows]
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo leer cohorte long canal %s", channel_id)
        return []


def _short_ids_between(db, channel_id: int, start: str, end: str,
                       cohort: str | None = None) -> list[str]:
    clause, cparams = _cohort_filter(cohort)
    sql = f"""SELECT youtube_id FROM shorts
             WHERE channel_id = ? AND youtube_id IS NOT NULL
               AND date(coalesce(actual_published_at, published_at,
                                 publish_at, created_at))
                   BETWEEN date(?) AND date(?){clause}"""
    try:
        with db._connect() as conn:
            rows = conn.execute(sql, (channel_id, start, end, *cparams)).fetchall()
        return [r["youtube_id"] for r in rows]
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo leer cohorte short canal %s", channel_id)
        return []


def _cohort_counts(db, channel_id: int) -> dict:
    """Recuento por cohorte (separando ``experiment`` de ``legacy``)."""
    out = {
        "long": {"experiment": 0, "legacy": 0, "other": 0},
        "short": {"experiment": 0, "legacy": 0, "other": 0},
    }
    try:
        with db._connect() as conn:
            for fmt, table in (("long", "videos"), ("short", "shorts")):
                rows = conn.execute(
                    f"""SELECT COALESCE(NULLIF(experiment_cohort, ''), '') AS c,
                               COUNT(*) AS n
                        FROM {table} WHERE channel_id = ?
                        GROUP BY COALESCE(NULLIF(experiment_cohort, ''), '')""",
                    (channel_id,),
                ).fetchall()
                for r in rows:
                    key = str(r["c"] or "")
                    if key in ("experiment", "legacy"):
                        out[fmt][key] += int(r["n"] or 0)
                    else:
                        out[fmt]["other"] += int(r["n"] or 0)
    except Exception:  # noqa: BLE001
        logger.debug("No se pudieron contar cohortes del canal %s", channel_id)
    return out


def _metrics_from_rows(rows: list[dict]) -> dict:
    n = len(rows)
    imps = [float(r.get("imp") or 0) for r in rows]
    views = [float(r.get("views") or 0) for r in rows]
    rets = [float(r["ret"]) for r in rows if r.get("ret") is not None]
    total_imp = sum(imps)
    total_clk = sum(float(r.get("clk") or 0) for r in rows)
    total_views = sum(views)
    total_subs = sum(float(r.get("subs") or 0) for r in rows)
    return {
        "n": n,
        "impressions_median": round(median(imps), 1) if imps else 0.0,
        "views_median": round(median(views), 1) if views else 0.0,
        "impressions_total": round(total_imp, 1),
        "views_total": round(total_views, 1),
        "ctr_pct": round(100.0 * total_clk / total_imp, 2) if total_imp else None,
        "retention_pct": round(median(rets), 1) if rets else None,
        "subs_total": round(total_subs, 1),
        "subs_per_1k": round(1000.0 * total_subs / total_views, 2) if total_views else None,
    }


def _pct_delta(new, base) -> float | None:
    try:
        base = float(base)
        new = float(new)
    except (TypeError, ValueError):
        return None
    if base == 0:
        return None
    return round((new - base) / base * 100.0, 2)


def _default_metric_baseline() -> dict:
    return {
        "long_impr_median": 0,
        "long_ctr_pct": 0,
        "long_views_median": 0,
        "long_retention_pct": 0,
        "short_views_median": 0,
        "short_subs_per_1k": 0,
        "short_impr_median": 0,
        "short_retention_pct": 0,
        "longs_per_day": ge.BASE_LONGFORM_PER_DAY,
        "shorts_per_day": ge.BASE_SHORTS_PER_DAY,
    }


def _has_metric_baseline(state: dict, slug: str) -> bool:
    b = state.get("baseline", {}).get(slug) or {}
    return "long_impr_median" in b and "short_views_median" in b


def _baselines(db, state: dict) -> dict:
    """Asegura el baseline de métricas (28 d previos) y la cadencia base.

    El baseline de métricas se congela la primera vez. El ``override_baseline``
    se captura una única vez (nunca se re-captura ya con el bonus aplicado).
    """
    started = _parse_dt(state.get("started_at"))
    cmap = _channel_map(db)
    if started is not None:
        start_day = _madrid_day(started)
        b_start = (start_day - timedelta(days=28)).isoformat()
        b_end = (start_day - timedelta(days=1)).isoformat()
    for slug in ge.participants():
        cid = _channel_id(cmap, slug)
        ch = state["channels"].setdefault(slug, {})
        # Cadencia base (una sola vez).
        if ch.get("override_baseline") is None and cid is not None:
            longs, shorts = _current_base(db, cid)
            ch["override_baseline"] = {
                "public_videos_per_day": int(longs or ge.BASE_LONGFORM_PER_DAY),
                "native_shorts_per_day": int(shorts or ge.BASE_SHORTS_PER_DAY),
            }
        # Baseline de métricas (una sola vez).
        if _has_metric_baseline(state, slug) or started is None or cid is None:
            continue
        base = _default_metric_baseline()
        try:
            long_rows = _aggregate_reach(db, cid, _long_ids_between(db, cid, b_start, b_end))
            lm = _metrics_from_rows(long_rows)
            base["long_impr_median"] = lm["impressions_median"]
            base["long_ctr_pct"] = lm["ctr_pct"] or 0
            base["long_views_median"] = lm["views_median"]
            base["long_retention_pct"] = lm["retention_pct"] or 0
            short_rows = _aggregate_reach(db, cid, _short_ids_between(db, cid, b_start, b_end))
            sm = _metrics_from_rows(short_rows)
            base["short_views_median"] = sm["views_median"]
            base["short_subs_per_1k"] = sm["subs_per_1k"] or 0
            base["short_impr_median"] = sm["impressions_median"]
            base["short_retention_pct"] = sm["retention_pct"] or 0
            base["longs_per_day"] = ch["override_baseline"]["public_videos_per_day"]
            base["shorts_per_day"] = ch["override_baseline"]["native_shorts_per_day"]
        except Exception:  # noqa: BLE001
            logger.exception("No se pudo calcular baseline de %s", slug)
        state["baseline"][slug] = base
    return state.get("baseline", {})


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------
def _gate_window_key(now) -> str:
    return (_madrid_day(now) - timedelta(days=8)).isoformat()


def evaluate_gates(db, state: dict, slug: str, now=None) -> dict:
    """Evalúa los gates de bonus comparando cohortes 7 d vs baseline.

    Cohorte = entidades publicadas hace 8–14 días. Sin muestra (n<3) NUNCA
    concede (``passed=False``). Devuelve ``{"long":{...}, "short":{...}}``.
    """
    result = {
        "long": {"passed": False, "reason": "no_evaluado", "metrics": {}, "delta": {}},
        "short": {"passed": False, "reason": "no_evaluado", "metrics": {}, "delta": {}},
    }
    try:
        slug = ge.assert_participant(slug)
    except ValueError:
        return result
    cmap = _channel_map(db)
    cid = _channel_id(cmap, slug)
    if cid is None:
        return result
    baseline = state.get("baseline", {}).get(slug) or _default_metric_baseline()
    now = _now(now)
    end = (_madrid_day(now) - timedelta(days=8)).isoformat()
    start = (_madrid_day(now) - timedelta(days=14)).isoformat()

    long_gates = dict(ge.LONGFORM_BONUS_GATES)
    short_gates = dict(ge.SHORTS_BONUS_GATES)

    try:
        lm = _metrics_from_rows(
            _aggregate_reach(
                db, cid,
                _long_ids_between(db, cid, start, end, cohort="experiment"),
            )
        )
        gate_long = {"passed": False, "reason": None, "metrics": lm, "delta": {}}
        if lm["n"] < 3:
            gate_long["reason"] = "sin_muestra"
        elif float(baseline.get("long_impr_median") or 0) <= 0:
            gate_long["reason"] = "sin_baseline"
        else:
            d_impr = _pct_delta(lm["impressions_median"], baseline["long_impr_median"])
            d_views = _pct_delta(lm["views_median"], baseline.get("long_views_median") or 0)
            ctr_drop = None
            base_ctr = float(baseline.get("long_ctr_pct") or 0)
            if base_ctr > 0 and lm["ctr_pct"] is not None:
                ctr_drop = round((base_ctr - lm["ctr_pct"]) / base_ctr * 100.0, 2)
            ret_drop = None
            base_ret = float(baseline.get("long_retention_pct") or 0)
            if base_ret > 0 and lm["retention_pct"] is not None:
                ret_drop = round((base_ret - lm["retention_pct"]) / base_ret * 100.0, 2)
            gate_long["delta"] = {
                "impressions_pct": d_impr,
                "views_pct": d_views,
                "ctr_drop_pct": ctr_drop,
                "retention_drop_pct": ret_drop,
            }
            pct_ok = d_impr is not None and d_impr >= float(
                long_gates.get("impressions_median_7d_min_delta_pct", 15)
            )
            # Suelo absoluto (además del +15 % relativo): evita gates falsos
            # con medianas minúsculas (p.ej. 9 impresiones en canal2).
            abs_ok = True
            abs_impr_min = float(long_gates.get("impressions_median_7d_min_abs", 0) or 0)
            abs_views_min = float(long_gates.get("views_median_7d_min_delta_abs", 0) or 0)
            impr_abs = round(
                float(lm["impressions_median"]) - float(baseline["long_impr_median"]), 1
            )
            gate_long["delta"]["impressions_abs"] = impr_abs
            if abs_impr_min > 0 and impr_abs < abs_impr_min:
                abs_ok = False
            base_views = float(baseline.get("long_views_median") or 0)
            if base_views > 0:
                views_abs = round(float(lm["views_median"]) - base_views, 1)
                gate_long["delta"]["views_abs"] = views_abs
                if abs_views_min > 0 and views_abs < abs_views_min:
                    abs_ok = False
            ok = pct_ok and abs_ok
            if base_ctr > 0 and ctr_drop is not None:
                ok = ok and ctr_drop <= float(long_gates.get("ctr_pct_max_drop", 10))
            if base_views > 0:
                ok = ok and d_views is not None and d_views >= float(
                    long_gates.get("views_median_7d_min_delta_pct", 15)
                )
            if base_ret > 0 and ret_drop is not None:
                ok = ok and ret_drop <= float(long_gates.get("retention_pct_max_drop", 10))
            gate_long["passed"] = bool(ok)
            if not ok:
                gate_long["reason"] = (
                    "delta_abs_insuficiente" if (pct_ok and not abs_ok)
                    else "gate_no_cumplido"
                )
        result["long"] = gate_long
    except Exception:  # noqa: BLE001
        logger.exception("Fallo evaluando gate long de %s", slug)

    try:
        sm = _metrics_from_rows(
            _aggregate_reach(
                db, cid,
                _short_ids_between(db, cid, start, end, cohort="experiment"),
            )
        )
        gate_short = {"passed": False, "reason": None, "metrics": sm, "delta": {}}
        if sm["n"] < 3:
            gate_short["reason"] = "sin_muestra"
        elif float(baseline.get("short_views_median") or 0) <= 0:
            gate_short["reason"] = "sin_baseline"
        else:
            d_views = _pct_delta(sm["views_median"], baseline["short_views_median"])
            d_impr = _pct_delta(sm["impressions_median"], baseline.get("short_impr_median") or 0)
            subs_delta = _pct_delta(sm.get("subs_per_1k"), baseline.get("short_subs_per_1k") or 0)
            gate_short["delta"] = {
                "views_pct": d_views,
                "impressions_pct": d_impr,
                "subs_per_1k_pct": subs_delta,
            }
            pct_ok = d_views is not None and d_views >= float(
                short_gates.get("views_median_7d_min_delta_pct", 15)
            )
            abs_ok = True
            abs_impr_min = float(short_gates.get("impressions_median_7d_min_abs", 0) or 0)
            abs_views_min = float(short_gates.get("views_median_7d_min_delta_abs", 0) or 0)
            base_short_views = float(baseline["short_views_median"])
            views_abs = round(float(sm["views_median"]) - base_short_views, 1)
            gate_short["delta"]["views_abs"] = views_abs
            if abs_views_min > 0 and views_abs < abs_views_min:
                abs_ok = False
            base_short_impr = float(baseline.get("short_impr_median") or 0)
            if base_short_impr > 0:
                impr_abs = round(float(sm["impressions_median"]) - base_short_impr, 1)
                gate_short["delta"]["impressions_abs"] = impr_abs
                if abs_impr_min > 0 and impr_abs < abs_impr_min:
                    abs_ok = False
            ok = pct_ok and abs_ok
            if base_short_impr > 0:
                ok = ok and d_impr is not None and d_impr >= float(
                    short_gates.get("impressions_median_7d_min_delta_pct", 15)
                )
            base_subs = float(baseline.get("short_subs_per_1k") or 0)
            if base_subs > 0 and sm.get("subs_per_1k") is not None:
                # "no empeora"
                ok = ok and float(sm["subs_per_1k"]) >= base_subs
            gate_short["passed"] = bool(ok)
            if not ok:
                gate_short["reason"] = (
                    "delta_abs_insuficiente" if (pct_ok and not abs_ok)
                    else "gate_no_cumplido"
                )
        result["short"] = gate_short
    except Exception:  # noqa: BLE001
        logger.exception("Fallo evaluando gate short de %s", slug)

    return result


def _maybe_revoke(state: dict, slug: str, gate: dict, now, at: str) -> bool:
    """Avance de la regla de retirada (2 ventanas consecutivas de caída ≥15 %)."""
    ch = state["channels"][slug]
    window_key = _gate_window_key(now)
    drops = []
    if ch["bonus"].get("longs"):
        delta = (gate.get("long", {}).get("delta") or {}).get("impressions_pct")
        if delta is not None and delta <= -_REVOKE_DROP_PCT:
            drops.append("longs")
    if ch["bonus"].get("shorts"):
        delta = (gate.get("short", {}).get("delta") or {}).get("views_pct")
        if delta is not None and delta <= -_REVOKE_DROP_PCT:
            drops.append("shorts")
    if not drops:
        if ch.get("last_revoke_window") != window_key:
            ch["revoked_windows"] = 0
            ch["last_revoke_window"] = window_key
        return False
    if ch.get("last_revoke_window") == window_key:
        return False  # ya contada esta ventana
    ch["last_revoke_window"] = window_key
    ch["revoked_windows"] = int(ch.get("revoked_windows") or 0) + 1
    if ch["revoked_windows"] < _REVOKE_WINDOWS:
        return False
    # Retirada: solo los slots extra; la base queda intacta.
    for fmt in ("longs", "shorts"):
        ch["bonus"][fmt] = False
    ch["revoked_at"] = at
    ch["revoked_windows"] = 0
    _add_intervention(
        state,
        f"Retirada de bonus de {slug} por caída ≥{_REVOKE_DROP_PCT}% en "
        f"{_REVOKE_WINDOWS} ventanas consecutivas ({', '.join(drops)}).",
        at,
    )
    _record_action(state, state.get("phase"), slug, "revoke_bonus", at)
    return True


# ---------------------------------------------------------------------------
# Acciones de fase (idempotentes)
# ---------------------------------------------------------------------------
def _seed_topics_from_shorts(db, channel_id: int, limit: int = 10,
                             slug: str | None = None) -> int:
    """INSERT mínimo equivalente a ``scripts/seed_longform_topics_from_shorts``.

    Para participantes (canal2-5) los títulos de shorts pasan por la guardia
    semántica de nicho: un tema off-niche no entra en ``topic_demand_candidates``.
    """
    inserted = 0
    if slug is None:
        try:
            with db._connect() as conn:
                row = conn.execute(
                    "SELECT slug FROM channels WHERE id = ?", (channel_id,)
                ).fetchone()
            slug = str(row["slug"] or "") if row else ""
        except Exception:  # noqa: BLE001
            slug = ""
    with db._connect() as conn:
        rows = conn.execute(
            """SELECT s.id AS short_id, s.title, COALESCE(MAX(ss.views), 0) AS views
               FROM shorts s
               LEFT JOIN short_stats ss ON ss.short_id = s.id
               WHERE s.channel_id = ? AND s.youtube_id IS NOT NULL
                 AND s.title IS NOT NULL AND TRIM(s.title) != ''
               GROUP BY s.id
               ORDER BY views DESC, s.id DESC
               LIMIT ?""",
            (channel_id, max(1, int(limit))),
        ).fetchall()
    cluster_enabled = True
    try:
        from config.growth_experiment import intervention_enabled as _iv_enabled
        cluster_enabled = bool(_iv_enabled("I-12"))
    except Exception:  # noqa: BLE001
        cluster_enabled = True
    for row in rows:
        query = " ".join(str(row["title"]).split())[:200]
        if slug:
            try:
                from config.growth_experiment import is_participant
                from pipeline.niche_semantic import evaluate_topic, is_rejected
                if is_participant(slug):
                    ev = evaluate_topic(db, slug, query)
                    if is_rejected(ev):
                        logger.info(
                            "seed_topics_from_shorts: descartado off-niche (%s): %s",
                            slug, query[:70],
                        )
                        continue
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "seed_topics_from_shorts: semantic guard error (%s) — se omite '%s': %s",
                    slug, query[:60], exc,
                )
                continue
        try:
            short_id = int(row["short_id"])
        except Exception:  # noqa: BLE001
            short_id = None
        with db._connect() as conn:
            existing_cols = {
                r[1] for r in conn.execute(
                    "PRAGMA table_info('topic_demand_candidates')"
                )
            }
            has_cluster = "experiment_cluster_id" in existing_cols
            cluster_sel = (
                "experiment_cluster_id" if has_cluster
                else "'' AS experiment_cluster_id"
            )
            exists = conn.execute(
                f"""SELECT 1, {cluster_sel} FROM topic_demand_candidates
                    WHERE channel_id = ? AND lower(query) = lower(?)""",
                (channel_id, query),
            ).fetchone()
            if exists:
                # Idempotente; si existía sin cluster y ahora aplica, lo asocia.
                cluster_id = (
                    f"{slug}:short:{short_id}"
                    if cluster_enabled and slug and short_id is not None else ""
                )
                if has_cluster and cluster_id:
                    try:
                        existing_cluster = exists[1] if not isinstance(exists, dict) else exists.get("experiment_cluster_id")
                    except Exception:  # noqa: BLE001
                        existing_cluster = ""
                    if not existing_cluster:
                        conn.execute(
                            """UPDATE topic_demand_candidates
                               SET experiment_cluster_id = ?
                               WHERE channel_id = ? AND lower(query) = lower(?)""",
                            (cluster_id, channel_id, query),
                        )
                        conn.commit()
                continue
            score = min(1.0, float(row["views"] or 0) / 1000.0)
            cluster_id = (
                f"{slug}:short:{short_id}"
                if cluster_enabled and slug and short_id is not None else ""
            )
            if has_cluster:
                conn.execute(
                    """INSERT INTO topic_demand_candidates
                       (channel_id, query, source, demand_score, status,
                        experiment_cluster_id)
                       VALUES (?, ?, 'shorts_winner', ?, 'new', ?)""",
                    (channel_id, query, score, cluster_id),
                )
            else:
                conn.execute(
                    """INSERT INTO topic_demand_candidates
                       (channel_id, query, source, demand_score, status)
                       VALUES (?, ?, 'shorts_winner', ?, 'new')""",
                    (channel_id, query, score),
                )
            conn.commit()
            inserted += 1
    return inserted


def _phase_actions(db, state: dict, phase: str, now, at: str, dry_run: bool) -> list:
    """Acciones idempotentes por fase (fuera de gates/cadencia)."""
    done = []
    cmap = _channel_map(db)
    if phase == "S2_S3":
        # Registro declarativo de intervenciones S2–S3 visible en phase_summary.
        state.setdefault("phase_summary", {})[ "S2_S3" ] = {
            "updated_at": at,
            "interventions": ge.s2_s3_interventions(),
        }
        cid2 = _channel_id(cmap, "canal2")
        i06_enabled = ge.intervention_enabled("I-06")
        if not i06_enabled:
            done.append({"slug": "canal2", "action": "seed_topics_from_shorts",
                         "applied": False, "skipped": "kill_switch"})
        elif _record_action(state, phase, "canal2", "seed_topics_from_shorts", at):
            if dry_run:
                done.append({"slug": "canal2", "action": "seed_topics_from_shorts", "applied": False})
            else:
                try:
                    n = _seed_topics_from_shorts(db, cid2, 10, slug="canal2") if cid2 else 0
                    done.append({"slug": "canal2", "action": "seed_topics_from_shorts", "inserted": n})
                    _add_intervention(
                        state, f"S2_S3 canal2: sembrados {n} temas desde shorts ganadores.", at
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("No se pudieron sembrar temas de canal2")
        for slug in ("canal3", "canal4", "canal5"):
            if _record_action(state, phase, slug, "packaging_duration_already_active", at):
                done.append({"slug": slug, "action": "packaging_duration_already_active"})
    elif phase == "S7_S8":
        if "S7_S8" not in state.get("phase_summary", {}):
            state["phase_summary"]["S7_S8"] = {
                "generated_at": at,
                "channels": {
                    slug: {
                        "bonus": dict(state["channels"][slug].get("bonus") or {}),
                        "gate": state["channels"][slug].get("gate"),
                    }
                    for slug in ge.participants()
                },
            }
            done.append({"action": "phase_summary_S7_S8"})
    return done


# ---------------------------------------------------------------------------
# Cadencia diaria
# ---------------------------------------------------------------------------
def apply_daily_cadence(
    db, state: dict, day, *, dry_run: bool = False, force_baseline: bool = False
) -> list:
    """Aplica ``override_baseline + bonus_del_día`` solo si difiere (idempotente)."""
    changes = []
    phase = state.get("phase")
    bonus_allowed = _enabled() and not force_baseline and phase in BONUS_PHASES
    cmap = _channel_map(db)
    for slug in ge.participants():
        ch = state["channels"].get(slug) or {}
        base = ch.get("override_baseline")
        if not base:
            continue
        cid = _channel_id(cmap, slug)
        if cid is None:
            continue
        base_l = int(base.get("public_videos_per_day", ge.BASE_LONGFORM_PER_DAY))
        base_s = int(base.get("native_shorts_per_day", ge.BASE_SHORTS_PER_DAY))
        bonus = {"longs": 0, "shorts": 0}
        if bonus_allowed:
            bonus = todays_bonus(state, slug, day)
        target_l = base_l + int(bonus["longs"])
        target_s = base_s + int(bonus["shorts"])
        cur_l, cur_s = _current_base(db, cid)
        if cur_l == target_l and cur_s == target_s:
            continue
        changes.append(
            {
                "slug": slug,
                "from": {"longs": cur_l, "shorts": cur_s},
                "to": {"longs": target_l, "shorts": target_s},
                "applied": not dry_run,
            }
        )
        if dry_run:
            continue
        try:
            from api.services.channel_policy import apply_publish_override

            apply_publish_override(
                cid, db, longs_per_day=target_l, native_shorts_per_day=target_s
            )
            _add_intervention(
                state,
                f"Cadencia {slug}: longs {cur_l}→{target_l}, shorts {cur_s}→{target_s}.",
                _stamp(day),
            )
        except Exception:  # noqa: BLE001
            logger.exception("No se pudo aplicar cadencia de %s", slug)
    return changes


# ---------------------------------------------------------------------------
# Tick principal
# ---------------------------------------------------------------------------
def run_tick(db, now=None, dry_run: bool = False) -> dict:
    """Orquesta un ciclo completo. Idempotente. Nunca lanza excepción."""
    try:
        return _run_tick(db, now=now, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        logger.exception("growth run_tick falló")
        return {
            "enabled": _enabled(),
            "error": str(exc),
            "dry_run": bool(dry_run),
        }


def _run_tick(db, now=None, dry_run: bool = False) -> dict:
    now_dt = _now(now)
    at = _stamp(now_dt)
    day = _madrid_day(now_dt)
    state = load_state(db)
    enabled = _enabled()

    # Fecha de inicio (sellada). Sin fecha no hay fase posible.
    started_raw = None
    try:
        started_raw = db.get_system_state(STARTED_KEY)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo leer %s", STARTED_KEY)
    state["started_at"] = started_raw or state.get("started_at")

    summary = {
        "enabled": enabled,
        "dry_run": bool(dry_run),
        "phase": state.get("phase"),
        "started_at": state.get("started_at"),
        "changes": [],
        "gates": {},
        "granted": [],
        "revoked": [],
        "actions": [],
        "phase_changed": None,
    }

    # ── Kill-switch apagado: solo restaurar si había bonus colgado ──────
    if not enabled:
        had_bonus = any(
            (ch.get("bonus") or {}).get("longs") or (ch.get("bonus") or {}).get("shorts")
            for ch in state["channels"].values()
        )
        if had_bonus:
            summary["changes"] = apply_daily_cadence(
                db, state, day, dry_run=dry_run, force_baseline=True
            )
            if not dry_run:
                for ch in state["channels"].values():
                    ch["bonus"] = {"longs": False, "shorts": False}
                state["last_tick"] = at
                save_state(db, state)
        summary["skipped"] = "disabled"
        return summary

    if not state.get("started_at"):
        summary["skipped"] = "no_start"
        return summary

    # ── Frescura del tick (alerta si el loop estuvo >umbral sin correr) ──
    _prev_tick = state.get("last_tick")
    _age_info = _tick_age_info(_prev_tick, now_dt)
    summary["tick_age_min"] = _age_info["tick_age_min"]
    summary["tick_stale"] = _age_info["tick_stale"]
    if _age_info["tick_stale"] and not dry_run:
        logger.warning(
            "growth experiment tick atrasado: último tick hace %.1f min (umbral %.1f min)",
            _age_info["tick_age_min"], _age_info["tick_stale_threshold_min"],
        )
        try:
            from api.services.lifecycle_monitor import emit_alert
            emit_alert(
                db=db, entity_type="system", entity_id=0,
                channel_id=None,
                alert_type="growth_experiment_tick_stale",
                severity="warning",
                title="Experimento growth: tick atrasado",
                message=(
                    f"El controlador del experimento lleva "
                    f"{_age_info['tick_age_min']:.0f} min sin ejecutar tick "
                    f"(último: {_prev_tick}; umbral "
                    f"{_age_info['tick_stale_threshold_min']:.0f} min)."
                ),
                metadata={
                    "last_tick": _prev_tick,
                    "age_min": _age_info["tick_age_min"],
                    "threshold_min": _age_info["tick_stale_threshold_min"],
                },
            )
            _add_intervention(
                state,
                f"Tick atrasado detectado: {_age_info['tick_age_min']:.0f} min "
                f"desde {_prev_tick}.",
                at,
            )
        except Exception as _alert_exc:  # noqa: BLE001
            logger.debug("No se pudo emitir alerta de tick atrasado: %s", _alert_exc)

    # ── Baseline ────────────────────────────────────────────────────────
    _baselines(db, state)
    summary["baseline"] = state.get("baseline")
    summary["override_baseline"] = {
        slug: (state["channels"].get(slug) or {}).get("override_baseline")
        for slug in ge.participants()
    }

    # ── Fase ────────────────────────────────────────────────────────────
    new_phase = compute_phase(state, now_dt)
    if new_phase != state.get("phase"):
        prev = state.get("phase")
        state["phase"] = new_phase
        state["phase_since"] = at
        summary["phase_changed"] = {"from": prev, "to": new_phase}
        _record_action(state, new_phase, "conjunto", "phase_enter", at)
        _add_intervention(state, f"Fase del experimento: {prev} → {new_phase}.", at)
    phase = state.get("phase")
    summary["phase"] = phase

    # ── Acciones de fase (idempotentes) ─────────────────────────────────
    summary["actions"] = _phase_actions(db, state, phase, now_dt, at, dry_run)

    # ── Gates (solo fases de bonus) ─────────────────────────────────────
    if phase in BONUS_PHASES:
        cmap = _channel_map(db)
        _short_drain = _short_drain_active(db)
        for slug in ge.participants():
            gate = evaluate_gates(db, state, slug, now_dt)
            if _short_drain and gate["short"].get("passed"):
                # Salvaguarda S4: no se concede bonus de shorts mientras el
                # modo drenaje esté activo; se conserva el motivo en el gate.
                gate["short"]["raw_passed"] = True
                gate["short"]["drain_blocked"] = True
                gate["short"]["passed"] = False
                gate["short"]["reason"] = "short_drain_mode_activo"
            ch = state["channels"][slug]
            ch["gate"] = {"long": gate.get("long"), "short": gate.get("short")}
            ch["last_eval"] = at
            summary["gates"][slug] = {
                "long": gate["long"].get("passed"),
                "short": gate["short"].get("passed"),
                "long_reason": gate["long"].get("reason"),
                "short_reason": gate["short"].get("reason"),
            }
            # Concesión SOLO en S4_S6 (S7_S8 congela, no concede).
            if phase == "S4_S6":
                if gate["long"].get("passed") and not ch["bonus"].get("longs"):
                    ch["bonus"]["longs"] = True
                    ch["granted_at"] = at
                    summary["granted"].append({"slug": slug, "format": "longs"})
                    _add_intervention(state, f"Bonus +largos concedido a {slug}.", at)
                    _record_action(state, phase, slug, "grant_bonus_longs", at)
                if gate["short"].get("passed") and not ch["bonus"].get("shorts"):
                    ch["bonus"]["shorts"] = True
                    ch["granted_at"] = at
                    summary["granted"].append({"slug": slug, "format": "shorts"})
                    _add_intervention(state, f"Bonus +shorts concedido a {slug}.", at)
                    _record_action(state, phase, slug, "grant_bonus_shorts", at)
                if _maybe_revoke(state, slug, gate, now_dt, at):
                    summary["revoked"].append(slug)

    # ── DONE: retirar todo bonus y marcar completado ────────────────────
    if phase == "DONE":
        for slug in ge.participants():
            ch = state["channels"][slug]
            if ch["bonus"].get("longs") or ch["bonus"].get("shorts"):
                ch["bonus"] = {"longs": False, "shorts": False}
                ch["revoked_at"] = at
                summary["revoked"].append(slug)
                _add_intervention(state, f"DONE: bonus retirado a {slug}.", at)
        state["completed"] = True

    # ── Cadencia del día (idempotente) ──────────────────────────────────
    summary["changes"] = apply_daily_cadence(
        db, state, day, dry_run=dry_run, force_baseline=(phase == "DONE")
    )

    if not dry_run:
        state["last_tick"] = at
        save_state(db, state)
        # Un tick normal acaba de ejecutarse: la condición "tick atrasado" cesa
        # (last_tick reciente). Cierra la alerta previa si estaba abierta.
        _resolve_stale_tick_alert(db)
    return summary


def _resolve_stale_tick_alert(db) -> int:
    """Resuelve ``growth_experiment_tick_stale`` al ejecutarse un tick normal.

    Best-effort: bases de datos mínimas (tests) pueden no tener
    ``pipeline_alerts``; en ese caso no debe romper el tick.
    """
    try:
        with db._connect() as conn:
            cur = conn.execute(
                """UPDATE pipeline_alerts
                   SET resolved = 1, resolved_at = datetime('now'), acknowledged = 1,
                       message = COALESCE(message, '') || ?
                   WHERE resolved = 0
                     AND alert_type = 'growth_experiment_tick_stale'""",
                (" [Auto-resuelto: tick ejecutado]",),
            )
            if cur.rowcount:
                conn.commit()
            return cur.rowcount
    except Exception as exc:  # noqa: BLE001
        logger.debug("No se pudo resolver alerta de tick atrasado: %s", exc)
        return 0


# ---------------------------------------------------------------------------
# YPP manual
# ---------------------------------------------------------------------------
def set_ypp_hours(db, slug, hours, source=None, note=None,
                  available=True, reason=None, subscribers=None) -> dict:
    """Registra horas YPP confirmadas de un canal participante (lanza si ajeno).

    ``available``/``reason`` permiten distinguir una lectura válida de una
    tentativa fallida sin romper el contrato previo (``hours``, ``confirmed_at``,
    ``source``, ``note``). ``subscribers`` es opcional (dato de Studio).
    """
    slug = ge.assert_participant(slug)  # ValueError si no participa
    state = load_state(db)
    at = _stamp()
    entry = {
        "hours": float(hours) if hours is not None else None,
        "confirmed_at": at,
        "source": source,
        "note": note,
        "available": bool(available),
        "reason": reason,
    }
    if subscribers is not None:
        try:
            entry["subscribers"] = int(subscribers)
        except (TypeError, ValueError):
            pass
    state["ypp"][slug] = entry
    _add_intervention(state, f"YPP {slug}: {entry['hours']} h (fuente={source}).", at)
    save_state(db, state)
    return entry


def _ypp_status_entry(entry, now: datetime) -> dict:
    """Entrada ypp del estado con frescura (``stale``) y disponibilidad."""
    e = dict(entry or {})
    e.setdefault("hours", None)
    e.setdefault("confirmed_at", None)
    e.setdefault("source", None)
    e.setdefault("note", None)
    e["checked_at"] = e.get("confirmed_at")
    if "available" not in e:
        e["available"] = e.get("hours") is not None
    dt = _parse_dt(e.get("confirmed_at"))
    e["stale"] = bool(
        e.get("hours") is not None
        and dt is not None
        and (now - dt).total_seconds() > ypp_stale_days() * 86400.0
    )
    return e


# ---------------------------------------------------------------------------
# Estado (solo lectura)
# ---------------------------------------------------------------------------
def status(db) -> dict:
    """Resumen del experimento. Nunca escribe."""
    state = load_state(db)
    enabled = _enabled()
    now = datetime.now(UTC)
    # Fallback de solo lectura: la fecha sellada vive en su propia clave.
    if not state.get("started_at"):
        try:
            state["started_at"] = db.get_system_state(STARTED_KEY) or state.get("started_at")
        except Exception:  # noqa: BLE001
            pass
    days = _days_elapsed(state, now)
    phase = compute_phase(state, now)
    cmap = _channel_map(db)
    channels = {}
    for slug in ge.participants():
        ch = state["channels"].get(slug) or {}
        cid = _channel_id(cmap, slug)
        cur_l, cur_s = _current_base(db, cid) if cid is not None else (None, None)
        channels[slug] = {
            "bonus": dict(ch.get("bonus") or {}),
            "gate": ch.get("gate"),
            "override_baseline": ch.get("override_baseline"),
            "current": {
                "public_videos_per_day": cur_l,
                "native_shorts_per_day": cur_s,
            },
            "revoked_windows": ch.get("revoked_windows"),
            "granted_at": ch.get("granted_at"),
            "revoked_at": ch.get("revoked_at"),
            "last_eval": ch.get("last_eval"),
            "cohorts": _cohort_counts(db, cid) if cid is not None else None,
        }
    interventions = list(state.get("interventions", []))
    tick_info = _tick_age_info(state.get("last_tick"), now)
    return {
        "experiment_id": ge.EXPERIMENT_ID,
        "enabled": enabled,
        "started_at": state.get("started_at"),
        "phase": phase,
        "phase_since": state.get("phase_since"),
        "phase_override": state.get("phase_override"),
        "days_elapsed": days,
        "days_remaining": (max(0, EXPERIMENT_DAYS - days) if days is not None else None),
        "completed": bool(state.get("completed")),
        "last_tick": tick_info["last_tick"],
        "tick_age_min": tick_info["tick_age_min"],
        "tick_stale": tick_info["tick_stale"],
        "tick_stale_threshold_min": tick_info["tick_stale_threshold_min"],
        "baseline": state.get("baseline"),
        "channels": channels,
        "ypp": {
            slug: _ypp_status_entry(state["ypp"].get(slug), now)
            for slug in ge.participants()
        },
        "phase_summary": state.get("phase_summary"),
        "interventions_s2_s3": ge.s2_s3_interventions(),
        "interventions_recent": list(reversed(interventions))[:10],
        "actions_count": len(state.get("actions", [])),
    }
