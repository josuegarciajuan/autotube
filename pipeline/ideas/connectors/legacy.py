"""Adaptadores de los mecanismos existentes (Wikipedia y YouTube).

Conservan el comportamiento actual sin romper consumidores: el scraper de
Wikipedia (``scrapers.wikipedia``) y la señal de vídeo de YouTube.

- ``legacy_wikipedia``: envuelve ``WikipediaScraper`` (modo summary) pero
  usando el proyecto del idioma del target (``es.wikipedia.org`` etc.), que el
  scraper original tenía fijado a ``en.wikipedia.org``.
- ``youtube_signal``: YouTube Data API v3 con ``YOUTUBE_API_KEY`` (env). Solo
  ``chart=mostPopular`` por defecto; ``search.list`` (100 unidades de cuota) es
  opt-in explícito. Sin key → AUTH_REQUIRED (no se activa nada por defecto).
  Nunca se copian transcripciones ni guiones ajenos.
"""

from __future__ import annotations

import os
import urllib.parse
from types import SimpleNamespace
from typing import Optional

from pipeline.ideas import contract, normalize


@contract.register_connector
class LegacyWikipediaConnector(contract.SourceConnector):
    source_key = "legacy_wikipedia"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.KNOWLEDGE_DISCOVERY,
            discover=True,
            engagement_metrics=False,
            rights_policy="metadata_and_reference_only_cc_by_sa_attribution",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        categories = params.get("categories") or []
        if not categories:
            return contract.DiscoveryBatch(status=contract.SUCCESS_EMPTY,
                                           warnings=["sin categorías configuradas"])
        lang = (params.get("language") or "en").lower()
        from scrapers.wikipedia import WikipediaScraper

        class _LangWikipedia(WikipediaScraper):
            REST_BASE = f"https://{lang}.wikipedia.org/api/rest_v1"
            ACTION_BASE = f"https://{lang}.wikipedia.org/w/api.php"

        max_cats = int(params.get("max_categories", 6) or 6)
        scraper = _LangWikipedia(categories=list(categories)[:max_cats], random_count=0,
                                 category_limit=int(params.get("per_category", 2) or 2),
                                 rate_limit=1.0)
        raw = scraper.scrape(mode="summary") or []
        items: list[dict] = []
        for rank, row in enumerate(raw[: ctx.limit], start=1):
            url = row.get("url") or ""
            title = row.get("title") or ""
            if not url or not title:
                continue
            items.append(normalize.build_item(
                source_key=self.source_key,
                source_instance=f"{lang}.wikipedia.org",
                external_id=f"{lang}.wikipedia.org:{normalize.strip_url_key(url)}",
                title=title,
                canonical_url=url,
                content_type="encyclopedia_article",
                description=(row.get("text") or "")[:800] or None,
                language=lang,
                published_at=None,
                community_key=f"{lang}.wikipedia.org",
                source_category="knowledge",
                source_tags=[],
                metrics={},
                provider_rank=rank,
                rights_policy="metadata_and_reference_only_cc_by_sa_attribution",
                access_method="official_api",
                provider_metadata={"categories": list(categories)},
                run_id=ctx.extra.get("run_id", ""),
            ))
        return contract.DiscoveryBatch(items=items, meta={"requests": 1, "language": lang,
                                                          "categories": len(categories)})


@contract.register_connector
class YouTubeSignalConnector(contract.SourceConnector):
    source_key = "youtube_signal"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.VIDEO_SIGNAL,
            discover=True,
            search=True,
            engagement_metrics=True,
            requires_credentials=True,
            rights_policy="metadata_and_reference_only",
        )

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        key = (os.getenv("YOUTUBE_API_KEY") or "").strip()
        if not key:
            raise contract.SourceAuthRequired("youtube_signal: falta YOUTUBE_API_KEY")
        params = ctx.params or {}
        region = params.get("region") or (ctx.countries[0] if ctx.countries else "ES")
        max_results = min(int(ctx.limit or 25), 50)
        if params.get("query"):
            url = ("https://www.googleapis.com/youtube/v3/search?"
                   + urllib.parse.urlencode({
                       "part": "snippet", "type": "video", "q": params["query"],
                       "maxResults": max_results, "regionCode": region, "key": key,
                   }))
            kind = "search"
        else:
            vid = params.get("video_category_id")
            q = {"part": "snippet,statistics", "chart": "mostPopular",
                 "regionCode": region, "maxResults": max_results, "key": key}
            if vid:
                q["videoCategoryId"] = vid
            url = "https://www.googleapis.com/youtube/v3/videos?" + urllib.parse.urlencode(q)
            kind = "chart"
        data, resp = self.http.get_json(url, deadline_ts=ctx.deadline_ts)
        items: list[dict] = []
        for rank, v in enumerate(data.get("items") or [], start=1):
            if not isinstance(v, dict):
                continue
            vid = v.get("id") if isinstance(v.get("id"), str) else (v.get("id") or {}).get("videoId")
            sn = v.get("snippet") or {}
            st = v.get("statistics") or {}
            if not vid or not sn.get("title"):
                continue
            items.append(normalize.build_item(
                source_key=self.source_key,
                source_instance="www.googleapis.com/youtube/v3",
                external_id=f"yt:{vid}",
                title=sn.get("title"),
                canonical_url=f"https://www.youtube.com/watch?v={vid}",
                content_type="video",
                description=None,
                language=sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"),
                published_at=sn.get("publishedAt"),
                community_key=f"yt/{kind}/{region}",
                source_category=(sn.get("categoryId") or "youtube"),
                source_tags=[],
                metrics={"views": _int(st.get("viewCount")), "likes": _int(st.get("likeCount")),
                         "comments": _int(st.get("commentCount"))},
                provider_rank=rank,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"video_id": vid, "kind": kind, "region": region,
                                   "channel_title": sn.get("channelTitle")},
                run_id=ctx.extra.get("run_id", ""),
            ))
        return contract.DiscoveryBatch(items=items, meta={"requests": 1, "http_status": resp.status,
                                                          "kind": kind, "region": region})


def _int(value):
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None
