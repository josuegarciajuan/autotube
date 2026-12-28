"""GDELT DOC 2.0 API — actualidad y señales editoriales internacionales.

Solo búsquedas acotadas (query + timespan + maxrecords). No barreduras masivas.
La frecuencia de cobertura NO son vistas, búsquedas ni hechos demostrados: se
guarda como ``provider_rank``/metadato y nunca como popularidad directa.
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

API = "https://api.gdeltproject.org/api/v2/doc/doc"


@contract.register_connector
class GdeltDocConnector(contract.SourceConnector):
    source_key = "gdelt_doc"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.NEWS_DISCOVERY,
            discover=True,
            supported_filters=["query", "timespan", "lang", "country"],
            engagement_metrics=False,
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        query = params.get("query") or (ctx.seeds[0] if ctx.seeds else None)
        if not query or len(str(query)) > 200:
            raise contract.SourceMisconfigured("gdelt_doc: 'query' obligatoria y acotada")
        q = str(query)
        if params.get("sourcelang"):
            q += f" sourcelang:{params['sourcelang']}"
        timespan = params.get("timespan", "24h")
        maxrecords = min(int(params.get("maxrecords", ctx.limit or 30) or 30), 100)
        url = f"{API}?{urllib.parse.urlencode({'query': q, 'mode': 'artlist', 'format': 'json', 'timespan': timespan, 'maxrecords': maxrecords})}"
        resp = self.http.get(url, deadline_ts=ctx.deadline_ts)
        if resp.status == 304:
            return contract.DiscoveryBatch(items=[], meta={"requests": 1})
        if self.http.looks_like_html(resp):
            raise contract.SourceUnexpectedResponse("HTML en vez de JSON")
        if not resp.text.strip().startswith(("{", "[")):
            # GDELT devuelve texto plano de error con HTTP 200
            raise contract.SourceMisconfigured(f"gdelt_doc: respuesta no JSON: {resp.text[:120]!r}")
        data = resp.json()
        if isinstance(data, dict):
            articles = data.get("articles") or []
        elif isinstance(data, list):
            articles = data
        else:
            raise contract.SourceSchemaError("gdelt_doc: forma inesperada")
        items: list[dict] = []
        domains: dict[str, int] = {}
        for rank, a in enumerate(articles, start=1):
            if not isinstance(a, dict):
                continue
            target = a.get("url") or a.get("url_mobile")
            title = a.get("title")
            if not target or not title:
                continue
            domain = (a.get("domain") or urllib.parse.urlsplit(target).hostname or "").lower()
            domains[domain] = domains.get(domain, 0) + 1
            items.append(normalize.build_item(
                source_key=self.source_key,
                source_instance="api.gdeltproject.org",
                external_id=f"gdelt:{normalize.fingerprint(target, title)}",
                title=title,
                canonical_url=target,
                content_type="news",
                description=None,
                language=(a.get("language") or "").split(",")[0] or None,
                published_at=a.get("seendate"),
                community_key=domain or None,
                source_category="news",
                source_tags=[a.get("sourcecountry")] if a.get("sourcecountry") else [],
                metrics={},
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"domain": domain, "seendate": a.get("seendate"),
                                   "sourcecountry": a.get("sourcecountry")},
                run_id=ctx.extra.get("run_id", ""),
            ))
        return contract.DiscoveryBatch(items=items, meta={
            "requests": 1, "http_status": resp.status, "domains": domains,
            "query": q, "timespan": timespan,
        })
