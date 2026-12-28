"""Source health monitoring endpoints."""
from fastapi import APIRouter
from scrapers.base import get_source_health

router = APIRouter()


@router.get("/health")
def sources_health():
    """Return health status of all scrape sources.

    ``sources``: contadores en memoria del proceso (scrapers legacy).
    ``ideas``: salud persistida del motor multifuente (sobrevive reinicios).
    """
    health = get_source_health()
    ideas_health: list = []
    try:
        from pipeline.ideas.store import IdeaStore
        ideas_health = IdeaStore().list_health()
    except Exception:  # noqa: BLE001
        ideas_health = []
    return {
        "sources": health,
        "degraded": [k for k, v in health.items() if v.get("degraded")],
        "total_tracked": len(health),
        "ideas": ideas_health,
    }
