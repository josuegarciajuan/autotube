"""Lemmy — comunidades de debate federadas (API oficial /api/v3).

Solo instancias revisadas y configuradas. Se asume la familia v0.19 (``/api/v3``)
y se documenta la matriz de compatibilidad en ``specs/motor-ideas-multifuente.md``.
No hay fallback silencioso a scraping HTML.

Identidad: se prefiere ``ap_id`` (ActivityPub URI global) sobre ``id`` local, para
dedupe federado; si falta, se usa ``{instance}:{id}``. Los votos observados en
copias federadas NO se suman.
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

SORTS = ("Hot", "TopDay", "TopWeek", "TopMonth", "Active", "New")


@contract.register_connector
class LemmyConnector(contract.SourceConnector):
    source_key = "lemmy"
    connector_version = "1.0.0-v3"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            supported_filters=["sort", "community_name", "type_"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        instance = (params.get("instance") or "").rstrip("/")
        if not instance:
            raise contract.SourceMisconfigured("lemmy: falta 'instance'")
        if not instance.startswith("https://"):
            instance = "https://" + instance
        sort = params.get("sort", "Hot")
        if sort not in SORTS:
            raise contract.SourceMisconfigured(f"lemmy: sort no soportado '{sort}'")
        page = int(cursor or 1)
        query = {
            "type_": params.get("type_", "All"),
            "sort": sort,
            "limit": min(int(ctx.limit or 30), 50),
            "page": page,
        }
        community = params.get("community_name")
        if community:
            query["community_name"] = community
        url = f"{instance}/api/v3/post/list?{urllib.parse.urlencode(query)}"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        if not isinstance(data, dict) or "posts" not in data:
            raise contract.SourceSchemaError("lemmy: respuesta sin 'posts'")
        items: list[dict] = []
        for rank, entry in enumerate(data.get("posts") or [], start=1):
            if not isinstance(entry, dict):
                continue
            post = entry.get("post") or {}
            counts = entry.get("counts") or {}
            comm = entry.get("community") or {}
            if not post or post.get("removed") or post.get("deleted") or post.get("hidden"):
                continue
            if post.get("nsfw") and not (ctx.params or {}).get("allow_nsfw"):
                continue
            ap_id = post.get("ap_id") or post.get("url")
            ext_id = str(ap_id) if ap_id else f"{instance}:{post.get('id')}"
            community_name = comm.get("name") or params.get("community_name") or "all"
            host = urllib.parse.urlsplit(instance).hostname or instance
            title = post.get("name") or ""
            if not title:
                continue
            item = normalize.build_item(
                source_key=self.source_key,
                source_instance=host,
                external_id=ext_id,
                title=title,
                canonical_url=f"{instance}/post/{post.get('id')}",
                external_url=post.get("url") or None,
                content_type="post",
                description=None,
                published_at=post.get("published"),
                updated_at=post.get("updated"),
                community_key=f"{host}/c/{community_name}",
                source_category="forum",
                source_tags=[],
                metrics={
                    "score": counts.get("score"),
                    "comments": counts.get("comments"),
                    "likes": counts.get("upvotes"),
                },
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"instance": host, "local_id": post.get("id"),
                                   "ap_id": post.get("ap_id"), "nsfw": bool(post.get("nsfw"))},
                run_id=ctx.extra.get("run_id", ""),
            )
            items.append(item)
        has_more = bool(data.get("next_page")) and page < int(params.get("max_pages", 2) or 2)
        return contract.DiscoveryBatch(
            items=items,
            next_cursor=str(data.get("next_page")) if has_more else None,
            has_more=has_more,
            meta={"requests": 1, "http_status": resp.status, "instance": host,
                  "api_version": "v3"},
        )
