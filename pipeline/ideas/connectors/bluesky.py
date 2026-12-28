"""Bluesky — conversación social y feeds temáticos (lectura pública).

AppView público (sin login): ``https://public.api.bsky.app/xrpc/...``.
Dos modos:

- ``search``: ``app.bsky.feed.searchPosts?q={query}&sort=top|latest&limit=N``
- ``feed``: ``app.bsky.feed.getFeed?feed={at_uri}&limit=N``

No se implementa login, ni firehose/Jetstream. Identidad = AT URI. Campos
opcionales se conservan como None; etiquetas de moderación se guardan como flags
(las publicaciones con labels sensibles se marcan, no se usan como hecho).
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

PUBLIC_BASE = "https://public.api.bsky.app/xrpc"
SORTS = ("top", "latest")


@contract.register_connector
class BlueskyConnector(contract.SourceConnector):
    source_key = "bluesky"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            search=True,
            supported_filters=["q", "lang", "since", "until", "sort"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only",
        )

    def _item(self, post: dict, ctx, mode: str, rank: int) -> Optional[dict]:
        uri = post.get("uri")
        record = post.get("record") or {}
        if not uri or not isinstance(record, dict):
            return None
        text = normalize.clean_text(record.get("text") or "", 500)
        if not text:
            return None
        labels = [l.get("val") for l in (post.get("labels") or []) if isinstance(l, dict) and l.get("val")]
        flags = []
        if labels:
            flags.append("MODERATION_LABEL:" + ",".join(str(x) for x in labels[:5]))
        langs = record.get("langs") or []
        return normalize.build_item(
            source_key=self.source_key,
            source_instance="public.api.bsky.app",
            external_id=uri,
            title=text[:200],
            canonical_url="",
            content_type="post",
            description=text,
            language=langs[0] if langs else None,
            published_at=record.get("createdAt"),
            updated_at=post.get("indexedAt"),
            community_key=f"bluesky/{mode}",
            source_category="social",
            source_tags=[],
            metrics={
                "likes": post.get("likeCount"),
                "reposts": post.get("repostCount"),
                "replies": post.get("replyCount"),
                "score": post.get("quoteCount"),
            },
            provider_rank=rank,
            rights_policy="metadata_and_reference_only",
            access_method="official_api",
            flags=flags,
            provider_metadata={"cid": post.get("cid"), "mode": mode,
                               "public_url": "https://bsky.app/profile/" + uri.split("/")[2] + "/post/" + uri.split("/")[-1]
                               if uri.startswith("at://") and len(uri.split("/")) >= 5 else None},
            run_id=ctx.extra.get("run_id", ""),
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        mode = params.get("mode") or ("feed" if params.get("feed_uri") else "search")
        limit = min(int(ctx.limit or 30), 100)
        if mode == "feed":
            feed_uri = params.get("feed_uri")
            if not feed_uri or not str(feed_uri).startswith("at://"):
                raise contract.SourceMisconfigured("bluesky: feed_uri AT válido obligatorio")
            query = {"feed": feed_uri, "limit": limit}
            if cursor:
                query["cursor"] = cursor
            url = f"{PUBLIC_BASE}/app.bsky.feed.getFeed?{urllib.parse.urlencode(query)}"
        else:
            q = params.get("query") or (ctx.seeds[0] if ctx.seeds else None)
            if not q:
                raise contract.SourceMisconfigured("bluesky: 'query' obligatorio en modo search")
            sort = params.get("sort", "top")
            if sort not in SORTS:
                raise contract.SourceMisconfigured(f"bluesky: sort no soportado {sort!r}")
            query = {"q": q, "sort": sort, "limit": limit}
            if params.get("lang"):
                query["lang"] = params["lang"]
            if params.get("since"):
                query["since"] = params["since"]
            if params.get("until"):
                query["until"] = params["until"]
            if cursor:
                query["cursor"] = cursor
            url = f"{PUBLIC_BASE}/app.bsky.feed.searchPosts?{urllib.parse.urlencode(query)}"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        if not isinstance(data, dict):
            raise contract.SourceSchemaError("bluesky: respuesta inesperada")
        raw_posts = data.get("posts") if mode != "feed" else [f.get("post") for f in (data.get("feed") or [])
                                                              if isinstance(f, dict)]
        items = []
        for rank, post in enumerate(raw_posts or [], start=1):
            if isinstance(post, dict):
                it = self._item(post, ctx, mode, rank)
                if it:
                    items.append(it)
        nxt = data.get("cursor")
        return contract.DiscoveryBatch(items=items, next_cursor=nxt, has_more=bool(nxt),
                                       meta={"requests": 1, "http_status": resp.status, "mode": mode})
