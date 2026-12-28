"""Google Trends RSS — demanda de búsqueda por región (SEARCH_TREND).

FEEDS públicos de Trending Now: ``https://trends.google.com/trending/rss?geo={geo}``.
No es la API alfa oficial de Google Trends ni un endpoint interno.

- ``approx_traffic`` tipo "2,000+" se trata como COTA INFERIOR estimada, nunca
  como cantidad exacta; se conserva el string original.
- El ranking de la lista es ordinal (``provider_rank``).
- Tendencia ≠ demanda histórica ≠ verdad.
"""

from __future__ import annotations

from typing import Optional

from pipeline.ideas import contract, normalize
from pipeline.ideas.transport import parse_xml_safe

BASE = "https://trends.google.com/trending/rss"
NS = "{https://trends.google.com/trending/rss}"
GEO_RE = __import__("re").compile(r"^[A-Z]{2}(-[A-Z]{2})?$")


@contract.register_connector
class GoogleTrendsRssConnector(contract.SourceConnector):
    source_key = "google_trends_rss"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SEARCH_TREND,
            discover=True,
            supported_filters=["geo"],
            engagement_metrics=False,  # solo bucket estimado de tráfico
            rights_policy="attribution_required_google_trends",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        geo = params.get("geo") or (ctx.countries[0] if ctx.countries else None)
        if not geo or not GEO_RE.match(str(geo)):
            raise contract.SourceMisconfigured(f"google_trends_rss: geo inválido {geo!r}")
        url = f"{BASE}?geo={geo}"
        resp = self.http.get(url, deadline_ts=ctx.deadline_ts)
        if resp.status == 304:
            return contract.DiscoveryBatch(items=[], meta={"requests": 1, "http_status": 304})
        if self.http.looks_like_html(resp):
            raise contract.SourceUnexpectedResponse("HTML en vez de RSS")
        root = parse_xml_safe(resp.text)
        items: list[dict] = []
        rank = 0
        for it in root.iter("item"):
            rank += 1
            if rank > ctx.limit:
                break
            title = (it.findtext("title") or "").strip()
            if not title:
                continue
            traffic_node = it.find(f"{NS}approx_traffic")
            traffic_raw = traffic_node.text.strip() if traffic_node is not None and traffic_node.text else None
            approx = normalize.parse_approx_traffic(traffic_raw)
            news = [n.text.strip() for n in it.findall(f"{NS}news_item/{NS}news_item_title") if n.text]
            published = it.findtext("pubDate")
            item = normalize.build_item(
                source_key=self.source_key,
                source_instance=f"trends.google.com/{geo}",
                external_id=f"{geo}:{normalize.clean_title(title, 200).lower()}",
                title=title,
                canonical_url=it.findtext("link") or "",
                content_type="trend",
                description=None,
                language=None,
                published_at=published,
                community_key=f"geo:{geo}",
                source_category="trend",
                source_tags=[geo],
                metrics={"trend_volume_estimate": approx["lower_bound"] if approx else None},
                provider_rank=rank,
                rights_policy="attribution_required_google_trends",
                access_method="public_feed",
                provider_metadata={"geo": geo, "traffic_raw": traffic_raw,
                                   "traffic_estimated": True, "news_titles": news[:5]},
                run_id=ctx.extra.get("run_id", ""),
            )
            item["raw_metrics"] = dict(item.get("raw_metrics") or {})
            if approx:
                item["raw_metrics"]["trend_volume_estimate_raw"] = approx["raw"]
            items.append(item)
        return contract.DiscoveryBatch(items=items, meta={"requests": 1, "http_status": resp.status,
                                                          "geo": geo, "ranked_count": rank})
