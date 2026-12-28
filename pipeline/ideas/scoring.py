"""Scoring explicable y versionado de ideas por canal.

Principios (spec §10):
- Score por idea y canal; nunca se comparan votos/visitas en bruto entre fuentes.
- Cada feature se normaliza en el cohorte del proveedor (``source_key``).
- Ausencia de métrica ⇒ feature ``None`` (no cero). Se renormaliza sobre las
  disponibles, con cobertura mínima y penalización por insuficiencia de datos.
- Estado de evidencia y riesgo son gates/penalizaciones duras, nunca
  compensables por popularidad.
- Reproducible: mismos datos + misma versión ⇒ mismo score. Empates se rompen
  de forma determinista por (score, id).
"""

from __future__ import annotations

import datetime as _dt
import math
from typing import Optional

SCORE_VERSION = "v1"

WEIGHTS = {
    "evergreen": {"R": 0.20, "N": 0.18, "V": 0.16, "E": 0.15, "P": 0.10, "F": 0.07,
                  "C": 0.06, "M": 0.04, "D": 0.04},
    "trending": {"R": 0.16, "N": 0.14, "V": 0.14, "E": 0.12, "P": 0.12, "F": 0.16,
                 "C": 0.08, "M": 0.06, "D": 0.02},
}
REQUIRED_FEATURES = ("R", "N", "V")
MIN_COVERAGE = 0.45  # cobertura mínima de pesos para ser elegible
SATURATION_PENALTY_MAX = 10.0
UNCERTAINTY_PENALTY_MAX = 10.0
RISK_PENALTY = 20.0

# Denominadores de normalización por proveedor (solo para señales de popularidad).
_POP_SCALES = {
    "stackexchange": ("score", 50.0),
    "hackernews": ("score", 300.0),
    "lemmy": ("score", 100.0),
    "youtube_signal": ("views", 100_000.0),
    "wikimedia_pageviews": ("views", 50_000.0),
    "discourse_discover": ("views", 5000.0),
    "bluesky": ("likes", 100.0),
    "mastodon": ("likes", 100.0),
    "google_trends_rss": ("trend_volume_estimate", 10_000.0),
}

_NARRATIVE_HINTS_ES = ("por qué", "por que", "cómo", "como ", "qué ", "que es", "cuál",
                       "historia", "misterio", "descubrimiento", "experimento")


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _age_days(published_at: Optional[str]) -> Optional[float]:
    if not published_at:
        return None
    try:
        dt = _dt.datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return max(0.0, (_dt.datetime.now(_dt.timezone.utc) - dt).total_seconds() / 86400.0)


def popularity(item: dict) -> Optional[float]:
    """Popularidad normalizada [0,1] en el cohorte del proveedor. ``None`` si no hay dato."""
    key = item.get("source_key")
    metrics = item.get("metrics") or {}
    if key not in _POP_SCALES:
        return None
    field, scale = _POP_SCALES[key]
    val = (item.get("metrics") or {}).get(field)
    if val is None and key == "google_trends_rss":
        val = metrics.get("trend_volume_estimate")
    if val is None or val < 0:
        return None
    return _clamp(math.log1p(val) / math.log1p(scale))


def freshness(published_at: Optional[str], kind: str) -> Optional[float]:
    age = _age_days(published_at)
    if age is None:
        return None
    halflife = 3.0 if kind == "trending" else 21.0
    return _clamp(0.5 ** (age / halflife))


def momentum(observations: list[dict]) -> Optional[float]:
    """Solo con ≥2 observaciones comparables del mismo ítem con métricas distintas."""
    vals = []
    for obs in sorted(observations, key=lambda o: o.get("observed_at") or ""):
        m = obs.get("metrics") or {}
        v = m.get("score", m.get("views", m.get("likes")))
        if isinstance(v, (int, float)):
            vals.append(float(v))
    if len(vals) < 2 or vals[0] <= 0:
        return None
    growth = (vals[-1] - vals[0]) / vals[0]
    return _clamp((growth + 1.0) / 2.0)


def narrative_value(item: dict) -> float:
    title = (item.get("title") or "").lower()
    ctype = item.get("content_type") or ""
    score = 0.35
    if "?" in title or "¿" in title:
        score += 0.25
    if ctype in ("question", "ask", "forum_topic", "encyclopedia_article"):
        score += 0.15
    if any(h in title for h in _NARRATIVE_HINTS_ES):
        score += 0.15
    if len(title) >= 20:
        score += 0.05
    return _clamp(score)


def evidence_readiness(families: int, has_reference: bool = False) -> float:
    base = {0: 0.0, 1: 0.45, 2: 0.75}.get(families, 1.0 if families >= 3 else 0.0)
    if has_reference:
        base = min(1.0, base + 0.15)
    return base


def cross_source_signal(families: int) -> float:
    if families <= 1:
        return 0.2 if families == 1 else 0.0
    if families == 2:
        return 0.65
    return 1.0


def compute_score(
    *,
    features: dict,
    kind: str = "evergreen",
    saturation: float = 0.0,
    risk: float = 0.0,
    score_version: str = SCORE_VERSION,
) -> dict:
    """Combina features [0,1] en un score 0..100 explicable."""
    weights = WEIGHTS.get(kind, WEIGHTS["evergreen"])
    used = {}
    missing = []
    w_sum = 0.0
    acc = 0.0
    for name, w in weights.items():
        val = features.get(name)
        if val is None:
            missing.append(name)
            continue
        val = _clamp(float(val))
        used[name] = round(val, 4)
        w_sum += w
        acc += w * val
    coverage = round(w_sum / max(sum(weights.values()), 1e-9), 4)
    if w_sum <= 0:
        return {"score": 0.0, "coverage": 0.0, "components": used, "missing": missing,
                "penalties": {}, "score_version": score_version, "eligible_features": False,
                "reasons": ["SIN_FEATURES"]}
    positive = 100.0 * acc / w_sum
    sat_pen = round(SATURATION_PENALTY_MAX * _clamp(saturation), 2)
    unc_pen = round(UNCERTAINTY_PENALTY_MAX * (1.0 - coverage), 2)
    risk_pen = round(RISK_PENALTY * _clamp(risk), 2)
    score = round(_clamp(positive - sat_pen - unc_pen - risk_pen, 0.0, 100.0), 2)
    reasons = []
    missing_required = [f for f in REQUIRED_FEATURES if features.get(f) is None]
    if missing_required:
        reasons.append("FALTAN_REQUERIDAS:" + ",".join(missing_required))
    if coverage < MIN_COVERAGE:
        reasons.append("COBERTURA_INSUFICIENTE")
    eligible = not missing_required and coverage >= MIN_COVERAGE
    return {
        "score": score,
        "coverage": coverage,
        "components": used,
        "missing": missing,
        "penalties": {"saturation": sat_pen, "uncertainty": unc_pen, "risk": risk_pen},
        "positive_score": round(positive, 2),
        "score_version": score_version,
        "weights": weights,
        "eligible_features": eligible,
        "reasons": reasons,
    }
