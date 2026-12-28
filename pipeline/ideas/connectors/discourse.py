"""Discourse Discover (hot topics) y foros Discourse concretos (RSS/JSON).

Documentación de referencia (revisar vigencia antes de activar targets):
- https://meta.discourse.org/t/introducing-discover-hot-topics/401974
- https://meta.discourse.org/t/finding-discourse-rss-feeds/264134
- https://docs.discourse.org/

Discover:
  GET https://discover.discourse.com/hot-topics-tags.json
  GET https://discover.discourse.com/hot-topics.json?tag={tag}&page=0
La etiqueta es obligatoria y la paginación es base 0, acotada a 5 páginas.

Foros: ``GET https://{forum-host}/latest.rss``, ``hot.rss``, ``top.rss?period=...``,
``tag/{tag}.rss``. Solo feeds públicos y autorizados; nunca se sigue una URL
arbitraria sugerida por usuarios.
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize
from pipeline.ideas.connectors import feeds as _feeds

logger = logging.getLogger(__name__)

DISCOVER_BASE = "https://discover.discourse.com"
DISCOVER_HOST = "discover.discourse.com"


def _topics_from_json(data) -> list[dict]:
    if isinstance(data, dict):
        tl = data.get("topic_list")
        if isinstance(tl, dict) and isinstance(tl.get("topics"), list):
            return tl["topics"]
        if isinstance(data.get("topics"), list):
            return data["topics"]
        if isinstance(data.get("hot_topics"), list):
            return data["hot_topics"]
        if isinstance(data.get("items"), list):
            return data["items"]
    if isinstance(data, list):
        return data
    return []


@contract.register_connector
class DiscourseDiscoverConnector(contract.SourceConnector):
    source_key = "discourse_discover"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            supported_filters=["tag", "page"],
            engagement_metrics=False,
            rights_policy="metadata_and_reference_only",
        )

    def fetch_tags(self) -> list[str]:
        url = f"{DISCOVER_BASE}/hot-topics-tags.json"
        data, _ = self.http.get_json(url)
        if isinstance(data, dict):
            for key in ("tags", "hot_topics_tags", "tag_list"):
                val = data.get(key)
                if isinstance(val, list):
                    out = []
                    for t in val:
                        if isinstance(t, str):
                            out.append(t)
                        elif isinstance(t, dict):
                            name = t.get("name") or t.get("slug") or t.get("tag")
                            if name:
                                out.append(str(name))
                    return out
        if isinstance(data, list):
            return [t if isinstance(t, str) else str(t.get("name") or t.get("slug") or t)
                    for t in data if t]
        return []

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        tag = (ctx.params or {}).get("tag")
        if not tag and (ctx.params or {}).get("auto_tags"):
            tags = self.fetch_tags()
            intersect = [t for t in tags if t in set(ctx.params.get("tags") or [])]
            pool = intersect or tags
            if not pool:
                return contract.DiscoveryBatch(status=contract.SUCCESS_EMPTY,
                                               warnings=["sin tags en el catálogo"])
            tag = pool[int(ctx.extra.get("rotation", 0)) % len(pool)]
        if not tag:
            raise contract.SourceMisconfigured("discourse_discover: 'tag' es obligatorio")
        page = 0
        if cursor:
            try:
                page = int(cursor)
            except ValueError:
                page = 0
        max_pages = int((ctx.params or {}).get("max_pages", 2) or 2)
        max_pages = max(1, min(5, max_pages))
        if page >= max_pages:
            return contract.DiscoveryBatch(items=[], next_cursor=None, has_more=False)
        url = f"{DISCOVER_BASE}/hot-topics.json?{urllib.parse.urlencode({'tag': tag, 'page': page})}"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        topics = _topics_from_json(data)
        forum_host = (ctx.params or {}).get("forum_host") or ""
        items: list[dict] = []
        warnings: list[str] = []
        for rank, topic in enumerate(topics[: ctx.limit], start=1):
            if not isinstance(topic, dict):
                continue
            title = topic.get("title") or topic.get("fancy_title") or ""
            tid = topic.get("id")
            if not title or tid is None:
                continue
            slug = topic.get("slug") or ""
            host = topic.get("forum_host") or topic.get("domain") or forum_host
            if host and slug:
                canonical = f"https://{host}/t/{slug}/{tid}"
            elif topic.get("url"):
                canonical = str(topic["url"])
            else:
                canonical = ""
                warnings.append("item sin URL canónica del foro")
            metrics = {
                "views": topic.get("views"),
                "likes": topic.get("like_count"),
                "replies": topic.get("posts_count") if topic.get("posts_count") is not None else None,
            }
            item = normalize.build_item(
                source_key=self.source_key,
                source_instance="discover.discourse.com",
                external_id=f"{host or 'discover'}:{tid}",
                title=title,
                canonical_url=canonical,
                content_type="forum_topic",
                description=topic.get("excerpt"),
                published_at=topic.get("created_at"),
                updated_at=topic.get("last_posted_at") or topic.get("bumped_at"),
                community_key=host or tag,
                source_category="forum",
                source_tags=[tag],
                metrics=metrics,
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"tag": tag, "page": page, "topic_id": tid,
                                   "discourse": topic.get("discourse")},
                run_id=ctx.extra.get("run_id", ""),
            )
            items.append(item)
        has_more = len(topics) > 0 and page + 1 < max_pages  # noqa: F841
        return contract.DiscoveryBatch(
            items=items,
            next_cursor=str(page + 1) if has_more else None,
            has_more=has_more,
            warnings=warnings,
            meta={"requests": 1, "tag": tag, "page": page,
                  "http_status": resp.status, "topics_seen": len(topics)},
        )


@contract.register_connector
class DiscourseForumsConnector(contract.SourceConnector):
    source_key = "discourse_forums"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            engagement_metrics=True,  # solo si el foro ofrece JSON autorizado
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        feed_url = params.get("feed_url")
        json_url = params.get("json_url")
        community = params.get("community") or params.get("target_key") or ""
        if not feed_url and not json_url:
            raise contract.SourceMisconfigured("discourse_forums: falta feed_url o json_url")
        items: list[dict] = []
        meta: dict = {}
        if json_url:
            data, resp = self.http.get_json(json_url, deadline_ts=ctx.deadline_ts)
            meta = {"requests": 1, "http_status": resp.status, "mode": "json"}
            for rank, t in enumerate(_topics_from_json(data)[: ctx.limit], start=1):
                if not isinstance(t, dict) or t.get("id") is None:
                    continue
                slug = t.get("slug") or ""
                host = urllib.parse.urlsplit(json_url).hostname or ""
                items.append(normalize.build_item(
                    source_key=self.source_key,
                    source_instance=host,
                    external_id=f"{host}:{t['id']}",
                    title=t.get("title") or "",
                    canonical_url=f"https://{host}/t/{slug}/{t['id']}" if slug else "",
                    content_type="forum_topic",
                    description=t.get("excerpt"),
                    published_at=t.get("created_at"),
                    updated_at=t.get("last_posted_at"),
                    community_key=community or host,
                    source_category="forum",
                    source_tags=params.get("tags") or [],
                    metrics={"views": t.get("views"), "likes": t.get("like_count"),
                             "replies": t.get("posts_count")},
                    provider_rank=rank,
                    access_method="official_api",
                    provider_metadata={"topic_id": t["id"], "feed": "json"},
                    run_id=ctx.extra.get("run_id", ""),
                ))
            return contract.DiscoveryBatch(items=items, meta=meta)

        resp = self.http.get(feed_url, deadline_ts=ctx.deadline_ts)
        if resp.status == 304:
            return contract.DiscoveryBatch(items=[], warnings=["304 not modified"], meta={"requests": 1})
        if self.http.looks_like_html(resp):
            raise contract.SourceUnexpectedResponse("HTML en vez de feed")
        host = urllib.parse.urlsplit(feed_url).hostname or ""
        rank = 0
        for entry in _feeds.iter_feed_entries(resp.text):
            rank += 1
            if rank > ctx.limit:
                break
            item = _feeds.entry_to_item(
                entry,
                source_key=self.source_key,
                source_instance=host,
                community_key=community or host,
                language=params.get("language"),
                content_type="forum_topic",
                access_method="public_feed",
                run_id=ctx.extra.get("run_id", ""),
                rank=rank,
            )
            if item:
                item["source_tags"] = list(params.get("feed_tags") or item.get("source_tags") or [])
                items.append(item)
        return contract.DiscoveryBatch(items=items, meta={"requests": 1, "http_status": resp.status,
                                                          "mode": "rss", "feed_url_host": host})
