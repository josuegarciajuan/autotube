"""Motor de captación, normalización, agrupación, scoring y banco de ideas.

Flujo:
    targets habilitados → (breaker/health + intervalo) → SourceConnector.discover
    → validación/normalización → upsert idempotente + observación → cluster
    → (opcional) evaluación por canal → idea_candidates READY/SCORED/REJECTED

El motor no publica, no genera guiones y no reserva: eso lo hace ``selector``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from pipeline.ideas import clustering, contract, normalize, scoring
from pipeline.ideas.store import IdeaStore

logger = logging.getLogger(__name__)

# Intervalo mínimo aceptado: los valores menores se elevan a este suelo
MIN_INTERVAL_MINUTES = 30
# TTL de una idea según su clase
EXPIRY_DAYS = {"trending": 3, "hybrid": 10, "evergreen": 45}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _enabled_providers(store) -> dict[str, dict]:
    with store.connect() as conn:
        rows = conn.execute("SELECT * FROM source_providers").fetchall()
    return {r["source_key"]: dict(r) for r in rows}


def _aggregate_context(store) -> dict:
    """Contexto global de captación (temas/idiomas/seeds de canales activos)."""
    from config.ideas_catalog import channel_profile
    langs: list[str] = []
    seeds: list[str] = []
    themes: list[str] = []
    try:
        from database.db_extended import ExtendedDatabase
        from config.config_bridge import get_channel_config
        db = ExtendedDatabase(store.db_path)
        for ch in db.get_channels(active_only=True) or []:
            slug = ch.get("slug") if isinstance(ch, dict) else ch["slug"]
            if not slug or slug == "test":
                continue
            try:
                cfg = get_channel_config(slug)
            except Exception:  # noqa: BLE001
                continue
            prof = channel_profile(cfg, slug)
            for l in prof["languages_source"]:
                if l not in langs:
                    langs.append(l)
            for s in prof["seeds"]:
                if s and s not in seeds:
                    seeds.append(s)
            for t in prof["themes"]:
                if t and t not in themes:
                    themes.append(t)
    except Exception as exc:  # noqa: BLE001
        logger.debug("ideas context: %s", exc)
    return {"languages": langs or ["es", "en"], "seeds": seeds[:40], "themes": themes,
            "countries": ["ES", "MX"]}


def _schedule_key(source_key: str, target_key: str, interval_minutes: int, now: datetime) -> str:
    bucket = int(now.timestamp() // max(1, interval_minutes) // 60)
    raw = f"{source_key}|{target_key}|{interval_minutes}|{bucket}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _already_done(store, schedule_key: str, ignore: bool = False) -> bool:
    if ignore:
        return False
    with store.connect() as conn:
        row = conn.execute(
            """SELECT 1 FROM source_runs WHERE schedule_key=? AND status IN
               ('SUCCESS','SUCCESS_EMPTY','PARTIAL') LIMIT 1""", (schedule_key,)).fetchone()
    return row is not None


def _due(store, target: dict, now: datetime, force: bool) -> bool:
    if force:
        return True
    last = store.last_success_schedule(target["source_key"], target["target_key"])
    last_dt = _parse_iso(last)
    if not last_dt:
        return True
    interval = max(MIN_INTERVAL_MINUTES, int(target.get("interval_minutes") or 180))
    return now >= last_dt + timedelta(minutes=interval)


def ingest_due(
    store: IdeaStore,
    *,
    force: bool = False,
    source_key: Optional[str] = None,
    target_key: Optional[str] = None,
    dry_run: bool = False,
    max_targets: int = 0,
    now: Optional[datetime] = None,
) -> dict:
    """Ejecuta los targets habilitados que tocan. Devuelve un resumen."""
    now = now or _now()
    providers = _enabled_providers(store)
    targets = store.list_targets(source_key=source_key, enabled_only=True)
    if target_key:
        targets = [t for t in targets if t["target_key"] == target_key]
    ctx_global = _aggregate_context(store)
    summary = {"ran": [], "skipped": [], "failed": []}
    executed = 0
    for t in targets:
        sk, tk = t["source_key"], t["target_key"]
        prov = providers.get(sk)
        if prov is None or not int(prov.get("enabled") or 0):
            summary["skipped"].append({"source_key": sk, "target_key": tk, "reason": "provider_disabled"})
            continue
        ok, reason = store.health_allows(sk, tk)
        if not ok:
            summary["skipped"].append({"source_key": sk, "target_key": tk, "reason": reason})
            continue
        if not _due(store, t, now, force):
            summary["skipped"].append({"source_key": sk, "target_key": tk, "reason": "not_due"})
            continue
        skey = _schedule_key(sk, tk, max(MIN_INTERVAL_MINUTES, int(t.get("interval_minutes") or 180)), now)
        if _already_done(store, skey, ignore=force):
            summary["skipped"].append({"source_key": sk, "target_key": tk, "reason": "already_done"})
            continue
        if dry_run:
            summary["ran"].append({"source_key": sk, "target_key": tk, "status": "DRY_RUN"})
            continue
        result = execute_target(store, t, ctx_global, schedule_key=skey, now=now)
        summary["ran"].append(result)
        if result.get("status") == "FAILED":
            summary["failed"].append(result)
        executed += 1
        if max_targets and executed >= max_targets:
            break
    return summary


def execute_target(store: IdeaStore, target: dict, ctx_global: dict, *,
                   schedule_key: str, now: Optional[datetime] = None) -> dict:
    sk, tk = target["source_key"], target["target_key"]
    now = now or _now()
    run_id = f"{sk}-{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    deadline_ts = time.time() + float(os.getenv("IDEAS_TARGET_DEADLINE_SEC", "120"))
    deadline_at = _iso(datetime.fromtimestamp(deadline_ts, tz=timezone.utc))
    params = dict(target.get("params") or {})
    params["target_key"] = tk
    ctx = contract.SourceContext(
        source_key=sk, target_key=tk, params=params,
        languages=ctx_global["languages"], countries=ctx_global["countries"],
        themes=ctx_global["themes"], seeds=ctx_global["seeds"],
        limit=int(target.get("max_items") or 30),
        max_requests=max(4, int(target.get("max_pages") or 2) * 2,
                         int(params.get("max_item_hydrations_per_run", 0) or 0) + 1),
        deadline_ts=deadline_ts,
        correlation_id=run_id, config_version="v1",
        extra={"run_id": run_id, "rotation": int(time.time() // 3600),
               "known_ids": _known_ids(store, sk)},
    )
    # cursor: solo se reanuda el de la última ejecución si quedó con has_more
    cursor_in = _resume_cursor(store, sk, tk)
    store.start_run(run_id, sk, tk, schedule_key,
                    _connector_version(sk), "discovery", cursor_in, deadline_at, "v1", run_id)
    t0 = time.time()
    items: list[dict] = []
    warnings: list[str] = []
    status = contract.SUCCESS
    err_code: Optional[str] = None
    err_msg: Optional[str] = None
    meta: dict = {}
    requests = 0
    http_codes: list[int] = []
    bytes_read = 0
    quota_remaining = None
    retry_after = None
    cursor_out = None

    http = _make_http(store, target)
    try:
        connector = contract.get_connector(sk, http=http, context=ctx)
        cursor = cursor_in
        max_pages = max(1, int(target.get("max_pages") or 1))
        for page in range(max_pages):
            batch = connector.discover(ctx, cursor)
            requests += int((batch.meta or {}).get("requests") or 1)
            q = (batch.meta or {}).get("quota_remaining")
            if q is not None:
                quota_remaining = q
            items.extend(batch.items)
            warnings.extend(batch.warnings)
            meta.update({k: v for k, v in (batch.meta or {}).items() if k != "requests"})
            if batch.status == contract.PARTIAL:
                status = contract.PARTIAL
            if not batch.has_more or not batch.next_cursor:
                cursor_out = None
                break
            cursor = batch.next_cursor
            cursor_out = batch.next_cursor
            if ctx.deadline_ts and time.time() > ctx.deadline_ts:
                warnings.append("deadline alcanzado antes de agotar páginas")
                if page + 1 < max_pages:
                    status = contract.PARTIAL
                break
    except contract.SourceError as exc:
        err_code, err_msg = exc.code, exc.message
        status = contract.PARTIAL if items else "FAILED"
        retry_after = exc.retry_after
        meta["error_code"] = exc.code
    except Exception as exc:  # noqa: BLE001
        err_code, err_msg = "UNEXPECTED", str(exc)[:200]
        status = contract.PARTIAL if items else "FAILED"
    bytes_read = int(http.stats.get("bytes") or 0)
    http_codes = list(http.stats.get("http_codes") or [])

    # ── persistencia (idempotente) ─────────────────────────────
    observed_at = _iso(now)
    batch_seen: set[tuple] = set()
    counts = {"raw": len(items), "valid": 0, "rejected": 0, "new": 0, "updated": 0, "duplicates": 0}
    new_cluster_ids: list[int] = []
    # La persistencia nunca debe dejar un run en RUNNING (si falla el clustering
    # o una escritura, el run se cierra igualmente con el error saneado).
    try:
        _persist_batch(store, items, sk, run_id, observed_at, counts, batch_seen,
                       new_cluster_ids, target.get("target_key") or "")
    except Exception as exc:  # noqa: BLE001
        err_code = err_code or "PERSIST_ERROR"
        err_msg = err_msg or str(exc)[:200]
        if status in (contract.SUCCESS, contract.SUCCESS_EMPTY):
            status = contract.PARTIAL if counts["valid"] else "FAILED"

    if status not in ("FAILED",) and counts["valid"] == 0:
        status = contract.SUCCESS_EMPTY

    elapsed_ms = int((time.time() - t0) * 1000)
    store.finish_run(
        run_id, status=status, cursor_out=cursor_out, requests=requests, bytes=bytes_read,
        elapsed_ms=elapsed_ms, http_codes=http_codes, raw_count=counts["raw"],
        valid_count=counts["valid"], rejected_count=counts["rejected"],
        new_count=counts["new"], updated_count=counts["updated"],
        duplicates_count=counts["duplicates"], quota_remaining=quota_remaining,
        retry_after_sec=retry_after, error_code=err_code, error_message=err_msg, meta=meta,
    )
    _update_health(store, sk, tk, status, err_code, err_msg, retry_after, counts["new"] > 0)
    return {
        "run_id": run_id, "source_key": sk, "target_key": tk, "status": status,
        "requests": requests, "elapsed_ms": elapsed_ms, **counts,
        "error_code": err_code, "error_message": err_msg,
        "warnings": warnings[:5], "cluster_ids": new_cluster_ids,
    }


def _persist_batch(store, items, sk, run_id, observed_at, counts, batch_seen,
                   new_cluster_ids, target_key: str = "") -> None:
    """Upsert de ítems + observación + cluster (idempotente)."""
    seen_external = store.existing_external_ids(sk)
    recent_clusters = clustering._recent_clusters(store) if items else []
    for item in items:
        if not isinstance(item, dict):
            counts["rejected"] += 1
            continue
        if target_key:
            meta = dict(item.get("provider_metadata") or {})
            meta["_target_key"] = target_key
            item["provider_metadata"] = meta
        ident = (item.get("source_key"), item.get("source_instance") or "", item.get("external_id"))
        if ident in batch_seen:
            counts["duplicates"] += 1
            continue
        if not item.get("external_id") or not item.get("title"):
            counts["rejected"] += 1
            continue
        batch_seen.add(ident)
        counts["valid"] += 1
        try:
            item_id, created, changed = store.upsert_item(item, run_id, observed_at)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ideas: upsert_item falló (%s): %s", item.get("external_id"), exc)
            counts["rejected"] += 1
            continue
        if item.get("external_id") in seen_external:
            counts["duplicates"] += 1
        if created:
            counts["new"] += 1
        elif changed:
            counts["updated"] += 1
        # cluster
        try:
            cid = clustering.find_or_create_cluster(store, item, recent_clusters)
            store.set_item_cluster(item_id, cid)
            if cid not in new_cluster_ids:
                new_cluster_ids.append(cid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ideas: cluster falló: %s", exc)


def _connector_version(source_key: str) -> str:
    cls = contract.registered_connectors().get(source_key)
    return getattr(cls, "connector_version", "") if cls else ""


def _make_http(store: IdeaStore, target: dict) -> "transport.SafeHttp":
    from pipeline.ideas.transport import SafeHttp
    allowed = None
    base_host = None
    base = target.get("base_url") or ""
    if "//" in base:
        base_host = base.split("/")[2].lower()
    if base_host:
        # permite el mismo host con y sin www (una redirección www→apice no es SSRF)
        bare = base_host[4:] if base_host.startswith("www.") else base_host
        allowed = {base_host, bare, f"www.{bare}"}
    timeout = float((target.get("params") or {}).get("timeout_seconds")
                    or os.getenv("IDEAS_HTTP_TIMEOUT_SEC", "20"))
    return SafeHttp(
        timeout=timeout,
        max_bytes=int(os.getenv("IDEAS_HTTP_MAX_BYTES", "3000000")),
        allowed_hosts=allowed,
        cache_get=store.cache_get,
        cache_set=store.cache_set,
    )


def _known_ids(store: IdeaStore, source_key: str) -> set[str]:
    """IDs ya capturados (solo para conectores que dedupean hidratación, p.ej. HN)."""
    if source_key != "hackernews":
        return set()
    try:
        return {e.split(":", 1)[1] for e in store.existing_external_ids(source_key) if e.startswith("hn:")}
    except Exception:  # noqa: BLE001
        return set()


def _resume_cursor(store: IdeaStore, source_key: str, target_key: str) -> Optional[str]:
    with store.connect() as conn:
        row = conn.execute(
            """SELECT status, cursor_out FROM source_runs
               WHERE source_key=? AND target_key=? AND cursor_out IS NOT NULL
               ORDER BY started_at DESC LIMIT 1""",
            (source_key, target_key)).fetchone()
    if row and row["status"] == contract.PARTIAL:
        return row["cursor_out"]
    return None


def _update_health(store, source_key, target_key, status, err_code, err_msg, retry_after, useful):
    if status in (contract.SUCCESS, contract.SUCCESS_EMPTY):
        store.set_health(source_key, target_key, status=contract.HEALTHY, ok=True, useful=useful)
    elif status == contract.PARTIAL:
        store.set_health(source_key, target_key, status=contract.DEGRADED, ok=True, useful=useful)
    else:
        code = err_code or "UNEXPECTED"
        health_status = {
            "AUTH_REQUIRED": contract.AUTH_REQUIRED,
            "BLOCKED": contract.BLOCKED,
            "QUOTA_EXHAUSTED": contract.QUOTA_EXHAUSTED,
            "MISCONFIGURED": contract.MISCONFIGURED,
            "POLICY_BLOCKED": contract.DISABLED,
            "RATE_LIMITED": contract.RATE_LIMITED,
            "TIMEOUT": contract.DEGRADED,
            "SCHEMA_ERROR": contract.DEGRADED,
        }.get(code, contract.DEGRADED)
        store.set_health(source_key, target_key, status=health_status, ok=False,
                         error_code=code, error_message=err_msg, retry_after=retry_after,
                         cooldown_seconds=float(os.getenv("IDEAS_BREAKER_COOLDOWN_SEC", "1800")))


# ── Evaluación por canal → banco de ideas ─────────────────────────
def channel_contexts(store: IdeaStore, channel_slugs: Optional[list[str]] = None) -> list[dict]:
    from config.ideas_catalog import channel_profile
    from database.db_extended import ExtendedDatabase
    from config.config_bridge import get_channel_config
    db = ExtendedDatabase(store.db_path)
    out = []
    for ch in db.get_channels(active_only=True) or []:
        slug = ch.get("slug") or (ch["slug"] if isinstance(ch, dict) else None)
        cid = ch.get("id") if isinstance(ch, dict) else ch["id"]
        if not slug or slug == "test":
            continue
        if channel_slugs and slug not in channel_slugs:
            continue
        try:
            cfg = get_channel_config(slug)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ideas: config de %s no disponible: %s", slug, exc)
            continue
        prof = channel_profile(cfg, slug)
        out.append({"channel_id": cid, "slug": slug, "cfg": cfg, "profile": prof})
    return out


def generate_ideas(
    store: IdeaStore,
    *,
    channel_slugs: Optional[list[str]] = None,
    cluster_ids: Optional[list[int]] = None,
    dry_run: bool = False,
    limit_clusters: int = 200,
    limit_per_channel: int = 25,
    evaluate: bool = True,
    llm=None,
    http=None,
) -> dict:
    """Evalúa clusters recientes y alimenta el banco de ideas por canal."""
    contexts = channel_contexts(store, channel_slugs)
    stats = {"channels": len(contexts), "clusters": 0, "ideas_created": 0, "ready": 0,
             "needs_research": 0, "rejected": {}, "scored": 0, "duplicates": 0,
             "demoted": 0, "evaluated": {}}
    if not contexts:
        return stats
    # mapa target → canales (para restringir ideas de fuentes de canal)
    target_map: dict[tuple, list[str]] = {}
    for t in store.list_targets():
        target_map[(t["source_key"], t["target_key"])] = list(t.get("channels") or [])
    for c in contexts:
        c["_target_map"] = target_map
        c["_db_path"] = store.db_path
        try:
            stats["demoted"] += _demote_existing_ready(store, c)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ideas: demote falló: %s", exc)
    if cluster_ids is None:
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT id FROM topic_clusters ORDER BY last_seen_at DESC, id DESC LIMIT ?",
                (limit_clusters,)).fetchall()
        cluster_ids = [r["id"] for r in rows]
    for c in contexts:
        created_here = 0
        for cluster_id in cluster_ids:
            if created_here >= limit_per_channel:
                break
            res = evaluate_cluster_for_channel(store, cluster_id, c, dry_run=dry_run)
            stats["clusters"] += 1
            if res.get("created"):
                created_here += 1
                stats["ideas_created"] += 1
            st = res.get("status")
            if st == "NEEDS_RESEARCH":
                stats["needs_research"] += 1
            elif st == "READY":
                stats["ready"] += 1
            elif st == "SCORED":
                stats["scored"] += 1
            elif st in ("REJECTED", "DUPLICATE"):
                r = res.get("reason") or "?"
                stats["rejected"][r] = stats["rejected"].get(r, 0) + 1
                if st == "DUPLICATE":
                    stats["duplicates"] += 1
    if evaluate and not dry_run:
        from pipeline.ideas import evaluate as _eval
        stats["evaluated"] = _eval.evaluate_pending(
            store, contexts, limit_per_channel=12, llm=llm, http=http)
    return stats


def _niche_gate(text: str, cfg, slug: str, db_path: str) -> tuple[bool, float, str]:
    """Filtro estricto: el 0.5 neutro NO basta.

    Pasa si el canal tiene un ancla en el texto (fit >= 0.6) o si el clasificador
    semántico de nicho (fail-closed, ya existente) lo admite. Canales sin
    niche-guard configurado (sin anclas) no se filtran.
    """
    from pipeline.niche_guard import is_guard_enabled, niche_fit_score
    if not is_guard_enabled(cfg):
        return True, 0.5, "no_guard"
    fit = niche_fit_score(text, cfg)
    if fit >= 0.6:
        return True, fit, "anchor"
    try:
        from database.db_extended import ExtendedDatabase
        from pipeline import niche_semantic
        ev = niche_semantic.evaluate_topic(ExtendedDatabase(db_path), slug, text)
        if ev.get("applied") and ev.get("allowed"):
            sem_fit = float(ev.get("fit") or 0.5)
            if sem_fit >= 0.5:
                return True, max(fit, sem_fit), f"semantic:{ev.get('decision')}"
    except Exception as exc:  # noqa: BLE001
        logger.debug("ideas: niche_semantic falló (fail-closed): %s", exc)
    return False, fit, "off_niche"


def _idea_allowed_for_channel(items: list[dict], channel: dict) -> bool:
    """¿Algún item del cluster está destinado a este canal (target con canales)?"""
    slug = (channel.get("profile") or {}).get("slug") or channel.get("slug") or ""
    tmap = channel.get("_target_map") or {}
    if not tmap:
        return True
    applied = False
    allowed: set[str] = set()
    for it in items:
        try:
            meta = json.loads(it.get("provider_metadata_json") or "{}")
        except ValueError:
            meta = {}
        tk = meta.get("_target_key")
        if not tk:
            continue
        chans = tmap.get((it.get("source_key"), tk))
        if chans is None:
            continue
        if chans:
            applied = True
            allowed.update(chans)
    if not applied:
        return True
    return slug in allowed


def _cluster_is_scoped(items: list[dict], channel: dict) -> bool:
    """¿Todos los items con target de canal pertenecen a targets de ESTE canal?"""
    slug = (channel.get("profile") or {}).get("slug") or channel.get("slug") or ""
    tmap = channel.get("_target_map") or {}
    tks = []
    for it in items:
        try:
            tk = json.loads(it.get("provider_metadata_json") or "{}").get("_target_key")
        except ValueError:
            tk = None
        if tk:
            tks.append((it.get("source_key"), tk))
    if not tks:
        return False
    any_scoped = False
    for key in tks:
        chans = tmap.get(key)
        if chans is None:
            continue
        if not chans:
            return False  # target global
        any_scoped = True
        if slug not in chans:
            return False
    return any_scoped


def _demote_existing_ready(store: IdeaStore, channel: dict) -> int:
    """Reevalúa ideas READY con el filtro estricto (las fuera de nicho/solo señal se rechazan)."""
    from config.ideas_catalog import is_signal_only
    cfg = channel["cfg"]
    prof = channel["profile"]
    slug = prof.get("slug") or channel.get("slug") or ""
    db_path = channel.get("_db_path") or store.db_path
    demoted = 0
    for idea in store.list_ideas(channel_id=channel["channel_id"], status="READY", limit=200):
        text = " ".join([idea.get("title") or "", idea.get("summary") or ""])
        # READY de la versión anterior (sin evaluación IA + evidencia): no pasó el
        # filtro estricto → se reevalúa (se rechaza si no tiene dossier evaluado).
        try:
            _dossier = json.loads(idea.get("dossier_json") or "{}")
        except ValueError:
            _dossier = {}
        if not _dossier.get("eval"):
            store.transition_idea(idea["id"], "READY", "REJECTED",
                                  "LEGACY_UNVERIFIED")
            demoted += 1
            continue
        # Tema ya consumido por el pipeline (dedup semántico + veto cruzado):
        # una READY así se rechaza en el pipeline en cada pasada. Se retira ya.
        try:
            from pipeline.ideas.evaluate import (
                _dedup_on_evaluate_enabled,
                _topic_consumed_semantic,
            )
            if _dedup_on_evaluate_enabled():
                _dup, _match = _topic_consumed_semantic(
                    channel.get("channel_id"), slug,
                    idea.get("working_title") or idea.get("title") or "",
                    db_path, cfg)
                if _dup:
                    store.transition_idea(idea["id"], "READY", "REJECTED",
                                          "TOPIC_CONSUMED")
                    demoted += 1
                    continue
        except Exception as exc:  # noqa: BLE001
            logger.debug("ideas: dedup de READY falló: %s", exc)
        try:
            cl_items = store.items_for_cluster(int(idea.get("cluster_id") or 0))
        except Exception:  # noqa: BLE001
            cl_items = []
        # guardián semántico de nicho (el que aplicará el pipeline de guiones)
        try:
            from pipeline.ideas.evaluate import _semantic_niche_ok
            _sem_ok, _sem_why = _semantic_niche_ok(slug, text, db_path)
        except Exception:  # noqa: BLE001
            _sem_ok, _sem_why = True, "error"
        if not _sem_ok:
            store.transition_idea(idea["id"], "READY", "REJECTED", "OUT_OF_SCOPE_SEMANTIC")
            demoted += 1
            continue
        if cl_items and _cluster_is_scoped(cl_items, channel) and \
                not is_signal_only(idea.get("source_key") or ""):
            continue
        ok, fit, why = _niche_gate(text, cfg, slug, db_path)
        if ok and is_signal_only(idea.get("source_key") or ""):
            # READY creada por una fuente de apoyo (versión anterior) → reevaluar
            ok = False
            why = "SIGNAL_ONLY_SOURCE"
        if not ok:
            store.transition_idea(idea["id"], "READY", "REJECTED",
                                  "SIGNAL_ONLY_SOURCE" if why == "SIGNAL_ONLY_SOURCE" else "OUT_OF_SCOPE_CHANNEL")
            demoted += 1
    return demoted


def evaluate_cluster_for_channel(store: IdeaStore, cluster_id: int, channel: dict,
                                 dry_run: bool = False) -> dict:
    from pipeline.niche_guard import is_guard_enabled, niche_fit_score
    from pipeline.topic_dedup import (
        get_dedup_settings, normalize_topic, topic_tokens, is_topic_duplicate,
        shared_token_count, topic_similarity,
    )

    cfg = channel["cfg"]
    prof = channel["profile"]
    channel_id = channel["channel_id"]
    cluster = store.get_cluster(cluster_id)
    if not cluster:
        return {"created": False}
    items = store.items_for_cluster(cluster_id)
    if not items:
        return {"created": False}
    label = cluster.get("label") or items[0].get("title") or ""
    if not label:
        return {"created": False}
    items = store.items_for_cluster(cluster_id)
    if not items:
        return {"created": False}
    families = clustering.cluster_families(store, cluster_id) or sorted(
        {clustering.source_family(i["source_key"]) for i in items})

    # ── filtros deterministas ──
    # 1) target destinado a otros canales
    if not _idea_allowed_for_channel(items, channel):
        return {"created": False, "status": "SKIPPED_OTHER_CHANNEL"}
    # 2) fuentes de apoyo (HN, Mastodon, Trends, Discourse, Lemmy, Wikimedia):
    #    refuerzan ideas existentes pero NO crean ideas por sí solas
    from config.ideas_catalog import is_signal_only
    # Una fuente de apoyo no crea ideas... salvo que sea un target curado PARA
    # este canal (p.ej. la comunidad Lemmy de arqueología de canal3).
    if all(is_signal_only(i.get("source_key") or "") for i in items) and \
            not _cluster_is_scoped(items, channel):
        return _record_reject(store, channel, cluster_id, label, "SIGNAL_ONLY_SOURCE", 0.0, dry_run)
    # 3) nicho estricto para fuentes globales; un target configurado PARA este
    #    canal ya está curado por el operador → se evalúa y lo filtra la IA.
    from pipeline.niche_guard import is_guard_enabled, niche_fit_score
    text_for_fit = " ".join([label] + [i.get("title") or "" for i in items[:3]])
    slug = (prof.get("slug") or channel.get("slug") or "")
    scoped = _cluster_is_scoped(items, channel)
    if scoped:
        # target curado para este canal: relevancia base alta (el filtro final lo
        # hace la evaluación con IA: audience_fit y ángulo).
        raw_fit = niche_fit_score(text_for_fit, cfg) if is_guard_enabled(cfg) else 0.5
        relevance = max(raw_fit, 0.7)
    else:
        ok_niche, relevance, niche_why = _niche_gate(
            text_for_fit, cfg, slug, channel.get("_db_path") or store.db_path)
        if not ok_niche:
            return _record_reject(store, channel, cluster_id, label, "OUT_OF_SCOPE_CHANNEL", relevance, dry_run)
    excluded = [t.lower() for t in (prof.get("excluded_themes") or []) if t]
    low = (label + " " + " ".join(i.get("title") or "" for i in items[:3])).lower()
    if any(t in low for t in excluded):
        return _record_reject(store, channel, cluster_id, label, "EXCLUDED_THEME", relevance, dry_run)

    tokens = topic_tokens(label)
    fingerprint = hashlib.sha1(normalize_topic(label).encode()).hexdigest()[:24]
    if dry_run:
        return {"created": False, "status": "DRY_RUN"}

    # ¿ya existe esta idea para el canal?
    with store.connect() as conn:
        row = conn.execute(
            "SELECT id, status FROM idea_candidates WHERE channel_id=? AND fingerprint=? AND format='long'",
            (channel_id, fingerprint)).fetchone()
    if row and row["status"] not in ("SCORED", "REJECTED"):
        return {"created": False, "status": row["status"], "idea_id": row["id"]}

    # ── dedupe contra producción/histórico (consumed_topics) ──
    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase(store.db_path)
        consumed = db.get_consumed_topics(channel_id, limit=400)
        enabled, thresh, min_shared = get_dedup_settings(cfg)
        if enabled and consumed:
            dup, match = is_topic_duplicate(tokens, consumed, threshold=thresh, min_shared=min_shared)
            if dup:
                return _store_rejected(store, channel, cluster_id, label, fingerprint,
                                       relevance, "ALREADY_PUBLISHED", families, items,
                                       extra={"match": match}, dry_run=dry_run)
        recent_ideas = store.list_ideas(channel_id=channel_id, limit=200)
    except Exception as exc:  # noqa: BLE001
        logger.debug("ideas: dedupe falló: %s", exc)
        recent_ideas = []
        consumed = []
    for idea in recent_ideas:
        if idea.get("cluster_id") == cluster_id:
            continue
        it = topic_tokens(idea.get("title") or "")
        if it and shared_token_count(tokens, it) >= 2 and topic_similarity(tokens, it) >= 0.75:
            return _store_rejected(store, channel, cluster_id, label, fingerprint, relevance,
                                   "DUPLICATE_IDEA", families, items,
                                   extra={"match_idea_id": idea.get("id")}, dry_run=dry_run)

    # ── features ──
    best_item = max(items, key=lambda i: (scoring.popularity(i) or 0.0, i.get("id") or 0))
    pops = [p for p in (scoring.popularity(i) for i in items) if p is not None]
    pop = max(pops) if pops else None
    freshes = [f for f in (scoring.freshness(i.get("published_at"), _kind_of(items, i)) for i in items)
               if f is not None]
    fresh = max(freshes) if freshes else None
    kind = _kind_of(items, best_item)
    recent_titles = [i.get("topic_label") or "" for i in consumed[:80]]
    sat = clustering.max_similarity(tokens, recent_titles)
    recent_cluster_labels = _recent_cluster_labels(store, exclude=cluster_id)
    nov = 1.0 - clustering.max_similarity(tokens, recent_cluster_labels)
    has_ref = any(i.get("content_type") in ("encyclopedia_article", "news", "article") for i in items)
    risks = [f for i in items for f in _json_list(i.get("flags_json")) if "MODERATION" in f or "SENSITIVE" in f]
    features = {
        "R": round(float(relevance), 4),
        "N": round(max(0.0, nov), 4),
        "V": round(max(scoring.narrative_value(i) for i in items), 4),
        "E": round(scoring.evidence_readiness(len(families), has_ref), 4),
        "P": round(pop, 4) if pop is not None else None,
        "F": round(fresh, 4) if fresh is not None else None,
        "M": None,
        "C": round(scoring.cross_source_signal(len(families)), 4),
        "D": 0.5,
        "S": round(sat, 4),
        "K": 1.0 if risks else 0.0,
    }
    scored = scoring.compute_score(features=features, kind=kind, saturation=sat,
                                   risk=features["K"])
    score = scored["score"]
    min_score = float(prof.get("min_score") or 65.0)
    if not scored["eligible_features"]:
        status, reason = "REJECTED", (scored["reasons"] or ["INSUFFICIENT_DATA"])[0]
    elif score >= min_score and relevance >= 0.5:
        # Pasa el scoring determinista, pero aún no es utilizable: necesita
        # evaluación editorial (IA, en español) + evidencia antes de READY.
        status, reason = "NEEDS_RESEARCH", None
    else:
        status, reason = "SCORED", "BELOW_MIN_SCORE"

    language_source = best_item.get("language") or (prof.get("languages_source") or ["es"])[0]
    summary = _build_summary(items, families)
    title = normalize.clean_title(label, 160)
    now = _now()
    expiry = _iso(now + timedelta(days=EXPIRY_DAYS.get(kind, 14)))
    idea = {
        "channel_id": channel_id, "cluster_id": cluster_id, "format": "long",
        "source_key": best_item.get("source_key"), "title": title,
        "premise": title, "angle": f"Explicación original para {prof.get('slug', '')}: {title}",
        "summary": summary, "theme": (prof.get("themes") or [best_item.get("source_category") or ""])[0] or None,
        "subtheme": best_item.get("community_key"),
        "language_output": prof.get("language_output") or "es", "language_source": language_source,
        "kind": kind, "working_title": title,
        "dossier": {"idea_title": title, "central_question": title, "summary": summary,
                    "source_signals": [{"source_key": i.get("source_key"), "item_id": i.get("id"),
                                        "role": "DISCOVERY"} for i in items[:5]],
                    "evidence": [], "claims": [], "claims_not_verified": [],
                    "evidence_status": "needs_research",
                    "score_version": scoring.SCORE_VERSION},
        "features": features, "score": score, "score_version": scoring.SCORE_VERSION,
        "score_coverage": scored["coverage"], "explanation": scored,
        "status": status, "reject_reason": reason, "fingerprint": fingerprint,
        "config_version": "v1", "expiry_at": expiry, "first_seen_at": cluster.get("first_seen_at"),
    }
    idea_id = store.upsert_idea(idea)
    contribution = "TREND_SIGNAL" if kind == "trending" else "DISCOVERY"
    for i in items[:10]:
        store.link_idea_source(idea_id, i["id"], contribution if i is best_item else "CORROBORATION",
                               i.get("source_key") or "")
    return {"created": True, "idea_id": idea_id, "status": status, "score": score,
            "reason": reason}


def _kind_of(items: list[dict], item: dict) -> str:
    st = item.get("source_key")
    if st in ("google_trends_rss", "gdelt_doc"):
        return "trending"
    pub = _parse_iso(item.get("published_at"))
    if pub and (_now() - pub).total_seconds() < 3 * 86400:
        return "trending"
    return "evergreen"


def _recent_cluster_labels(store: IdeaStore, exclude: Optional[int] = None, limit: int = 200) -> list[str]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT label FROM topic_clusters WHERE id != ? ORDER BY last_seen_at DESC LIMIT ?",
            (exclude or -1, limit)).fetchall()
    return [r["label"] or "" for r in rows]


def _json_list(raw) -> list:
    import json
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def _build_summary(items: list[dict], families: list[str]) -> str:
    """Resumen propio mínimo (nunca copia de contenido ajeno): solo títulos y señales."""
    parts = []
    for i in items[:4]:
        t = normalize.clean_title(i.get("title") or "", 150)
        if t and t not in parts:
            parts.append(t)
    fam_txt = ", ".join(families)
    return f"Señales sobre el mismo tema ({fam_txt}): " + " | ".join(parts)


def _record_reject(store, channel, cluster_id, label, reason, relevance, dry_run):
    if dry_run:
        return {"created": False, "status": "REJECTED", "reason": reason}
    return {"created": False, "status": "REJECTED", "reason": reason}


def _store_rejected(store, channel, cluster_id, label, fingerprint, relevance, reason,
                    families, items, extra=None, dry_run=False):
    """Registra una idea rechazada (solo si es un rechazo relevante, trazable)."""
    idea = {
        "channel_id": channel["channel_id"], "cluster_id": cluster_id, "format": "long",
        "source_key": items[0].get("source_key") if items else None,
        "title": normalize.clean_title(label, 160), "premise": label, "summary": "",
        "kind": "evergreen", "features": {"R": round(float(relevance), 4)},
        "score": 0.0, "score_version": scoring.SCORE_VERSION, "score_coverage": 0.0,
        "explanation": {"reasons": [reason], **(extra or {})},
        "status": "REJECTED", "reject_reason": reason, "fingerprint": fingerprint,
    }
    idea_id = store.upsert_idea(idea)
    return {"created": True, "idea_id": idea_id, "status": "REJECTED", "reason": reason}


def run_all(store: IdeaStore, *, force: bool = False, dry_run: bool = False,
            source_key: Optional[str] = None, target_key: Optional[str] = None) -> dict:
    """Captación + evaluación de ideas. Punto de entrada del loop/worker."""
    ing = ingest_due(store, force=force, source_key=source_key, target_key=target_key,
                     dry_run=dry_run)
    cluster_ids: list[int] = []
    for r in ing.get("ran", []):
        cluster_ids.extend(r.get("cluster_ids") or [])
    gen = {"skipped": True}
    if not dry_run:
        gen = generate_ideas(store, cluster_ids=cluster_ids if cluster_ids else None,
                             dry_run=False)
    return {"ingest": ing, "ideas": gen}
