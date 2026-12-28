"""Mastodon — tendencias y enlaces en instancias públicas aprobadas.

Endpoints documentados (públicos según la instancia):
  GET https://{instance}/api/v1/trends/tags?limit=10
  GET https://{instance}/api/v1/trends/statuses?limit=20
  GET https://{instance}/api/v1/trends/links?limit=10

- ``status.content`` es HTML: se extrae texto plano (nunca se renderiza HTML remoto).
- Los reblogs se asocian a su publicación original (``reblog.uri``) para dedupe.
- Las interacciones de copias federadas NO se suman: identidad = URI global.
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

MODES = {"tags": "tags", "statuses": "statuses", "links": "links"}


@contract.register_connector
class MastodonConnector(contract.SourceConnector):
    source_key = "mastodon"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            supported_filters=["mode", "limit"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        instance = (params.get("instance") or "").rstrip("/")
        if not instance:
            raise contract.SourceMisconfigured("mastodon: falta 'instance'")
        if not instance.startswith("https://"):
            instance = "https://" + instance
        mode = params.get("mode", "tags")
        if mode not in MODES:
            raise contract.SourceMisconfigured(f"mastodon: modo desconocido {mode!r}")
        limit = min(int(ctx.limit or 20), 40)
        url = f"{instance}/api/v1/trends/{MODES[mode]}?limit={limit}"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        if not isinstance(data, list):
            raise contract.SourceSchemaError("mastodon: se esperaba una lista")
        host = urllib.parse.urlsplit(instance).hostname or instance
        items: list[dict] = []
        for rank, entry in enumerate(data, start=1):
            if not isinstance(entry, dict):
                continue
            it = self._to_item(entry, mode, host, instance, ctx, rank)
            if it:
                items.append(it)
        return contract.DiscoveryBatch(items=items, meta={"requests": 1, "http_status": resp.status,
                                                          "mode": mode, "instance": host})

    def _to_item(self, e: dict, mode: str, host: str, instance: str, ctx, rank: int) -> Optional[dict]:
        if mode == "tags":
            name = e.get("name")
            if not name:
                return None
            history = e.get("history") or []
            uses = sum(int(h.get("uses") or 0) for h in history if isinstance(h, dict)) or None
            accounts = sum(int(h.get("accounts") or 0) for h in history if isinstance(h, dict)) or None
            return normalize.build_item(
                source_key=self.source_key,
                source_instance=host,
                external_id=f"{host}:tag:{name}",
                title=f"#{name}",
                canonical_url=e.get("url") or f"{instance}/tags/{urllib.parse.quote(str(name))}",
                content_type="trend_tag",
                description=None,
                published_at=None,
                community_key=f"{host}/trends/tags",
                source_category="social",
                source_tags=[str(name)],
                metrics={"score": uses, "comments": accounts},
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"history_days": len(history)},
                run_id=ctx.extra.get("run_id", ""),
            )
        if mode == "links":
            target = e.get("url")
            if not target:
                return None
            return normalize.build_item(
                source_key=self.source_key,
                source_instance=host,
                external_id=f"{host}:link:{normalize.strip_url_key(target)}",
                title=e.get("title") or e.get("provider_name") or target,
                canonical_url=target,
                content_type="trend_link",
                description=e.get("description") or None,
                language=None,
                published_at=e.get("published_at"),
                community_key=f"{host}/trends/links",
                source_category="news",
                source_tags=[],
                metrics={"reposts": e.get("reblogs_count"), "likes": e.get("favourites_count")},
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"provider_name": e.get("provider_name"), "author_name": e.get("author_name")},
                run_id=ctx.extra.get("run_id", ""),
            )
        # statuses
        original = e.get("reblog") if isinstance(e.get("reblog"), dict) else e
        uri = original.get("uri")
        if not uri:
            return None
        text = normalize.clean_text(original.get("content") or "", 500)
        flags = []
        if original.get("sensitive"):
            flags.append("SENSITIVE")
        if original.get("visibility") and original.get("visibility") != "public":
            flags.append(f"VISIBILITY:{original.get('visibility')}")
        return normalize.build_item(
            source_key=self.source_key,
            source_instance=host,
            external_id=str(uri),
            title=text[:200] or str(uri),
            canonical_url=original.get("url") or str(uri),
            content_type="post",
            description=text,
            language=original.get("language"),
            published_at=original.get("created_at"),
            community_key=f"{host}/trends/statuses",
            source_category="social",
            source_tags=[t.get("name") for t in (original.get("tags") or []) if isinstance(t, dict) and t.get("name")],
            metrics={"likes": original.get("favourites_count"), "reposts": original.get("reblogs_count"),
                     "replies": original.get("replies_count")},
            provider_rank=rank,
            rights_policy="metadata_and_reference_only",
            access_method="official_api",
            flags=flags,
            provider_metadata={"uri": uri, "local_id": e.get("id"), "is_reblog": original is not e},
            run_id=ctx.extra.get("run_id", ""),
        )
