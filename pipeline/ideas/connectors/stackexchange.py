"""Stack Exchange — preguntas temáticas y curiosidad humana.

API pública v2.3 (https://api.stackexchange.com/docs). Wrapper:

    {"items": [...], "has_more": bool, "quota_max": int, "quota_remaining": int, "backoff": int}

La respuesta viene comprimida (gzip); el transporte la decodifica. Si el wrapper
trae ``backoff`` se propaga como ``retry_after`` (el scheduler lo respeta). La
key es opcional: ``STACKEXCHANGE_API_KEY`` (solo se lee de entorno, nunca se
guarda en la DB ni se expone).

``external_id = <api_site_parameter>:<question_id>``. No se descarga el cuerpo
por defecto (filtro mínimo); título con entidades HTML decodificadas.
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

API_BASE = "https://api.stackexchange.com/2.3"
ALLOWED_SORTS = ("hot", "week", "month", "votes", "activity", "creation")


@contract.register_connector
class StackExchangeConnector(contract.SourceConnector):
    source_key = "stackexchange"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            search=True,
            supported_filters=["site", "sort", "tagged"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only_attribution_required",
        )

    def _key(self) -> str:
        return (os.getenv("STACKEXCHANGE_API_KEY") or "").strip()

    def _get(self, path: str, query: dict, ctx: contract.SourceContext):
        params = dict(query)
        if self._key():
            params["key"] = self._key()
        params.setdefault("filter", "default")
        url = f"{API_BASE}/{path}?{urllib.parse.urlencode(params)}"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        if not isinstance(data, dict):
            raise contract.SourceSchemaError("stackexchange: wrapper inesperado")
        meta = {
            "requests": 1,
            "http_status": resp.status,
            "quota_remaining": data.get("quota_remaining"),
            "quota_max": data.get("quota_max"),
            "has_more": bool(data.get("has_more")),
        }
        backoff = data.get("backoff")
        if isinstance(backoff, (int, float)) and backoff > 0:
            raise contract.SourceRateLimited("stackexchange backoff", retry_after=float(backoff))
        if data.get("error_id") or data.get("error_message"):
            raise contract.SourceMisconfigured(
                f"stackexchange error {data.get('error_id')}: {str(data.get('error_message'))[:120]}")
        return data, meta

    def _items(self, data, ctx, *, site: str, mode: str, tags: list, api_site: str) -> list[dict]:
        host = f"https://{site.replace('_', '.')}.stackexchange.com" if "." not in site else f"https://{site}"
        out: list[dict] = []
        for rank, q in enumerate(data.get("items") or [], start=1):
            if not isinstance(q, dict) or q.get("question_id") is None:
                continue
            if q.get("closed_date") is not None and not (ctx.params or {}).get("include_closed"):
                continue
            link = q.get("link") or ""
            if not link:
                continue
            title = q.get("title") or ""
            qid = q.get("question_id")
            item = normalize.build_item(
                source_key=self.source_key,
                source_instance="api.stackexchange.com",
                external_id=f"{api_site or site}:{qid}",
                title=title,
                canonical_url=link,
                content_type="question",
                description=None,
                language="en",
                published_at=q.get("creation_date"),
                updated_at=q.get("last_activity_date"),
                community_key=api_site or site,
                source_category="qa",
                source_tags=q.get("tags") or tags,
                metrics={
                    "score": q.get("score"),
                    "views": q.get("view_count"),
                    "answers": q.get("answer_count"),
                },
                provider_rank=rank,
                rights_policy="metadata_and_reference_only_attribution_required",
                access_method="official_api",
                provider_metadata={
                    "site": site, "api_site": api_site, "question_id": qid,
                    "is_answered": q.get("is_answered"),
                    "accepted_answer_id": q.get("accepted_answer_id"),
                    "mode": mode,
                },
                run_id=ctx.extra.get("run_id", ""),
            )
            out.append(item)
        return out

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        site = params.get("site") or params.get("api_site_parameter")
        api_site = params.get("api_site_parameter") or site
        if not site:
            raise contract.SourceMisconfigured("stackexchange: falta 'site'")
        mode = params.get("mode", "hot")
        if mode not in ALLOWED_SORTS:
            raise contract.SourceMisconfigured(f"stackexchange: modo no soportado '{mode}'")
        page = int(cursor or 1)
        query = {
            "site": site,
            "sort": mode,
            "order": "desc",
            "pagesize": min(int(ctx.limit or 30), 100),
            "page": page,
        }
        if mode == "hot":
            query.pop("sort")
            query["sort"] = "hot"
        tagged = params.get("tagged") or (ctx.params or {}).get("tag")
        if tagged:
            query["tagged"] = tagged
        if mode == "votes":
            query["fromdate"] = int(params.get("fromdate") or 0) or None
            query = {k: v for k, v in query.items() if v is not None}
        data, meta = self._get("questions", query, ctx)
        items = self._items(data, ctx, site=site, mode=mode, tags=[tagged] if tagged else [],
                            api_site=api_site)
        more = meta.get("has_more") and page < int(params.get("max_pages", 2) or 2)
        return contract.DiscoveryBatch(items=items, next_cursor=str(page + 1) if more else None,
                                       has_more=bool(more), meta=meta)

    def search(self, query: str, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        site = params.get("site")
        if not site or not query:
            raise contract.SourceMisconfigured("stackexchange.search: falta site o query")
        data, meta = self._get("search", {
            "site": site, "intitle": query, "sort": "relevance", "order": "desc",
            "pagesize": min(int(ctx.limit or 30), 100),
        }, ctx)
        items = self._items(data, ctx, site=site, mode="search", tags=[], api_site=site)
        return contract.DiscoveryBatch(items=items, meta=meta)

    def probe(self, ctx: contract.SourceContext) -> contract.ProbeResult:
        try:
            data, meta = self._get("sites", {"pagesize": 5, "page": 1}, ctx)
            sites = [s.get("api_site_parameter") for s in (data.get("items") or [])
                     if isinstance(s, dict)]
            return contract.ProbeResult(ok=True, message=f"{len(sites)} sites",
                                        details={"sites": sites, **meta})
        except contract.SourceError as exc:
            return contract.ProbeResult(ok=False, status="BLOCKED" if exc.code == "BLOCKED" else "DEGRADED",
                                        message=exc.message, details={"code": exc.code})
