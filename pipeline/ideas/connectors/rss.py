"""RSS_GENERIC — catálogo de feeds editoriales, científicos y especializados.

Un solo conector sirve para cualquier feed RSS 2.0 / Atom configurado como
target (params: ``feed_url``, ``publisher``, ``category``, ``language``,
``rights_policy``, ``content_type``). No hay código por host.

No inventa URLs de feeds: un target con ``feed_url`` inexistente o no revisado
queda deshabilitado en el catálogo (``config/ideas_catalog.py``).
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize
from pipeline.ideas.connectors import feeds as _feeds


@contract.register_connector
class RssGenericConnector(contract.SourceConnector):
    source_key = "rss_generic"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.DOMAIN_DISCOVERY,
            discover=True,
            engagement_metrics=False,  # RSS no da engagement; P = null
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        feed_url = params.get("feed_url")
        if not feed_url:
            raise contract.SourceMisconfigured("rss_generic: falta feed_url")
        resp = self.http.get(feed_url, deadline_ts=ctx.deadline_ts)
        if resp.status == 304:
            return contract.DiscoveryBatch(items=[], warnings=["304 not modified"],
                                           meta={"requests": 1, "http_status": 304})
        ctype = (resp.headers.get("Content-Type") or resp.headers.get("content-type") or "").lower()
        head = (resp.text or "")[:512].lstrip().lower()
        if "text/html" in ctype or head.startswith("<!doctype html") or head.startswith("<html"):
            raise contract.SourceUnexpectedResponse("HTML en vez de feed")
        host = urllib.parse.urlsplit(feed_url).hostname or ""
        publisher = params.get("publisher") or host
        items: list[dict] = []
        rank = 0
        for entry in _feeds.iter_feed_entries(resp.text):
            rank += 1
            if rank > ctx.limit:
                break
            item = _feeds.entry_to_item(
                entry,
                source_key=self.source_key,
                source_instance=publisher,
                community_key=publisher,
                language=params.get("language"),
                content_type=params.get("content_type", "article"),
                rights_policy=params.get("rights_policy", "metadata_and_reference_only"),
                access_method="public_feed",
                run_id=ctx.extra.get("run_id", ""),
                category=params.get("category"),
                rank=rank,
            )
            if item:
                items.append(item)
        return contract.DiscoveryBatch(
            items=items,
            meta={"requests": 1, "http_status": resp.status, "publisher": publisher,
                  "feed_url_host": host},
            warnings=["feed sin engagement: popularidad desconocida"] if items else [],
        )
