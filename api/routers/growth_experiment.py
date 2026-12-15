"""Router del experimento ``growth-identidad-clusters-2026-12``.

Expone el controlador autónomo (``api.services.growth_controller``):

  - ``GET  /api/growth-experiment/status``  → estado (solo lectura)
  - ``POST /api/growth-experiment/tick``    → ejecuta un ciclo (``dry_run``)
  - ``POST /api/growth-experiment/ypp``     → horas YPP por canal
  - ``POST /api/growth-experiment/phase``   → override manual de fase

Todos devuelven 200 con el estado resultante; 400 si el slug no participa.
Ninguna ruta propaga excepciones al cliente (``run_tick`` es fail-open).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.deps import get_db
from api.services import growth_controller, growth_weekly
from config import growth_experiment as ge

logger = logging.getLogger("autotube.growth_experiment.api")

router = APIRouter(prefix="/api/growth-experiment", tags=["Growth Experiment"])


class TickBody(BaseModel):
    dry_run: bool = False


class YppBody(BaseModel):
    slug: str
    hours: float | None = None
    source: str | None = None
    note: str | None = None


class PhaseBody(BaseModel):
    phase: str | None = None


@router.get("/status")
def get_status():
    db = get_db()
    return growth_controller.status(db)


@router.get("/dashboard")
def get_dashboard(end: str | None = None):
    """Tablero semanal (canal2-5, datos cerrados a 72 h, exp vs legacy)."""
    db = get_db()
    try:
        return growth_weekly.build_dashboard(db, end=end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Fecha inválida: {exc}")


@router.get("/studio-stats")
def get_studio_stats():
    """Última lectura de YouTube Studio por canal participante (0 cuota).

    Incluye ``source``, ``checked_at``, ``stale`` (>14 días), ``available`` y
    ``reason``. No sobrescribe valores previos cuando la lectura falló.
    """
    from pipeline.yt_studio_stats import get_stored_studio_stats
    db = get_db()
    return {
        "ok": True,
        "channels": {
            slug: get_stored_studio_stats(db, slug) for slug in ge.participants()
        },
    }


@router.get("/interventions")
def get_interventions():
    """Registro declarativo S2–S3 (I-06..I-12) con estado de implementación."""
    db = get_db()
    st = growth_controller.status(db)
    return {
        "experiment_id": st.get("experiment_id"),
        "phase": st.get("phase"),
        "interventions": st.get("interventions_s2_s3") or ge.s2_s3_interventions(),
    }


@router.post("/tick")
def post_tick(body: TickBody | None = None):
    db = get_db()
    dry_run = bool(body.dry_run) if body else False
    growth_controller.run_tick(db, dry_run=dry_run)
    return growth_controller.status(db)


@router.post("/ypp")
def post_ypp(body: YppBody):
    db = get_db()
    try:
        growth_controller.set_ypp_hours(
            db, body.slug, body.hours, source=body.source, note=body.note
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return growth_controller.status(db)


@router.post("/phase")
def post_phase(body: PhaseBody):
    db = get_db()
    state = growth_controller.load_state(db)
    phase = body.phase
    if phase is None or (isinstance(phase, str) and phase.strip().lower() in {"", "auto"}):
        state["phase_override"] = None
    elif phase in growth_controller.PHASES:
        state["phase_override"] = phase
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Fase inválida: {phase!r}. Válidas: {list(growth_controller.PHASES)} o null.",
        )
    growth_controller.save_state(db, state)
    return growth_controller.status(db)
