"""API del motor multifuente de ideas (panel: «Motor de fuentes»)."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()


def _store():
    from pipeline.ideas.store import IdeaStore
    return IdeaStore()


def _channel_id(slug: str):
    from database.db_extended import ExtendedDatabase
    ch = ExtendedDatabase().get_channel_by_slug(slug)
    if not ch:
        raise HTTPException(404, f"canal desconocido: {slug}")
    return ch["id"] if isinstance(ch, dict) else ch[0]


@router.get("/status")
def ideas_status():
    from pipeline.ideas import selector
    store = _store()
    health = store.list_health()
    return {
        "mode": selector.engine_mode(),
        "providers_healthy": sum(1 for h in health if h.get("status") == "HEALTHY"),
        "providers_degraded": sum(1 for h in health if h.get("status") == "DEGRADED"),
        "providers_blocked": sum(1 for h in health if h.get("status") in (
            "BLOCKED", "AUTH_REQUIRED", "MISCONFIGURED", "DISABLED")),
        "health": health,
        "recent_runs": store.recent_runs(limit=20),
    }


@router.get("/providers")
def ideas_providers():
    store = _store()
    with store.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM source_providers ORDER BY priority")]
    for r in rows:
        r["capabilities"] = json.loads(r.pop("capabilities_json") or "{}")
        r["config"] = json.loads(r.pop("config_json") or "{}")
    return {"providers": rows}


@router.get("/targets")
def ideas_targets(source: str | None = None):
    store = _store()
    targets = store.list_targets(source_key=source)
    for t in targets:
        t.pop("params_json", None)
    return {"targets": targets}


class TargetToggle(BaseModel):
    enabled: bool


@router.put("/targets/{source_key}/{target_key}")
def ideas_toggle_target(source_key: str, target_key: str, body: TargetToggle):
    store = _store()
    with store.connect() as conn:
        cur = conn.execute(
            "UPDATE source_targets SET enabled=?, updated_at=CURRENT_TIMESTAMP WHERE source_key=? AND target_key=?",
            (int(body.enabled), source_key, target_key))
    if cur.rowcount == 0:
        raise HTTPException(404, "target no encontrado")
    return {"ok": True}


@router.get("/runs")
def ideas_runs(limit: int = 50):
    return {"runs": _store().recent_runs(limit=min(limit, 200))}


@router.get("/ideas")
def ideas_list(channel: str | None = None, state: str | None = None, limit: int = 50):
    cid = _channel_id(channel) if channel else None
    rows = _store().list_ideas(channel_id=cid, status=state, limit=min(limit, 200))
    return {"ideas": [{k: r.get(k) for k in ("id", "channel_id", "title", "status", "score",
                                              "kind", "source_key", "expiry_at", "reject_reason")}
                      for r in rows]}


@router.get("/ideas/{idea_id}")
def ideas_explain(idea_id: int):
    store = _store()
    idea = store.get_idea(idea_id)
    if not idea:
        raise HTTPException(404, "idea no encontrada")
    links = store.idea_links(idea_id)
    return {
        "idea": idea,
        "explanation": json.loads(idea.get("explanation_json") or "{}"),
        "sources": [{"item_id": l["id"], "source_key": l["source_key"],
                     "contribution": l["contribution"], "title": l["title"],
                     "url": l["canonical_url"]} for l in links],
    }


class IdeaAction(BaseModel):
    action: str  # approve | reject | hold


@router.post("/ideas/{idea_id}/action")
def ideas_action(idea_id: int, body: IdeaAction):
    from pipeline.ideas import selector
    store = _store()
    mapping = {"approve": "READY", "reject": "REJECTED", "hold": "HELD_FOR_REVIEW"}
    target = mapping.get(body.action)
    if not target:
        raise HTTPException(400, "acción no válida")
    ok = store.transition_idea(idea_id, "SCORED", target, reason=f"manual:{body.action}") or \
        store.transition_idea(idea_id, "HELD_FOR_REVIEW", target, reason=f"manual:{body.action}")
    return {"ok": bool(ok)}


@router.get("/trace")
def ideas_trace(video: int | None = None, script: int | None = None):
    from pipeline.ideas import trace as _trace
    store = _store()
    if video is not None:
        return _trace.trace_video(store.db_path, video)
    if script is not None:
        return _trace.trace_script(store.db_path, script)
    raise HTTPException(400, "indica video o script")


@router.get("/metrics")
def ideas_metrics(days: int = 7):
    """Métricas diarias del motor (snapshots en system_state ideas_metrics_<day>)."""
    import datetime as _dt
    store = _store()
    out = []
    today = _dt.datetime.now(_dt.timezone.utc).date()
    for i in range(max(1, min(days, 30))):
        day = (today - _dt.timedelta(days=i)).isoformat()
        raw = store.get_state(f"ideas_metrics_{day}")
        if raw:
            try:
                out.append(json.loads(raw))
            except ValueError:
                pass
    return {"metrics": out, "llm_spend_today": _safe_spend(store)}


def _safe_spend(store) -> float:
    try:
        from pipeline.ideas import evaluate as _eval
        return _eval.budget_spent(store)
    except Exception:  # noqa: BLE001
        return 0.0


@router.get("/coverage")
def ideas_coverage():
    from pipeline.ideas import selector
    from database.db_extended import ExtendedDatabase
    store = _store()
    db = ExtendedDatabase(store.db_path)
    out = []
    for ch in db.get_channels(active_only=True) or []:
        slug = ch.get("slug") if isinstance(ch, dict) else ch[0]
        cid = ch.get("id") if isinstance(ch, dict) else ch[1]
        if not slug or slug == "test":
            continue
        out.append({"channel_id": cid, "slug": slug, **selector.reserve_stats(store, cid)})
    return {"coverage": out}


class RunRequest(BaseModel):
    source: str | None = None
    target: str | None = None
    force: bool = False


@router.post("/run")
def ideas_run(body: RunRequest | None = None):
    """Lanza una pasada en un hilo (no bloquea la petición)."""
    import threading
    from pipeline.ideas.worker import run_once
    body = body or RunRequest()
    t = threading.Thread(target=run_once, kwargs={
        "force": body.force, "source_key": body.source, "target_key": body.target,
    }, daemon=True, name="ideas-manual-run")
    t.start()
    return {"started": True}
