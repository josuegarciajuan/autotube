"""Hacker News — preguntas, ciencia, tecnología y descubrimientos.

API oficial https://github.com/HackerNews/API. Las listas devuelven IDs: solo se
hidrata un subconjunto acotado (``max_item_hydrations_per_run``) y rotatorio; los
IDs ya vistos se cachean vía ``ctx.extra["known_ids"]`` (set global) para no
repetir hidrataciones. Se descartan jobs, dead, deleted y tipos no deseados.
"""

from __future__ import annotations

from typing import Optional

from pipeline.ideas import contract, normalize

BASE = "https://hacker-news.firebaseio.com/v0"
LISTS = {
    "top": "topstories.json",
    "best": "beststories.json",
    "ask": "askstories.json",
    "show": "showstories.json",
    "new": "newstories.json",
}


@contract.register_connector
class HackerNewsConnector(contract.SourceConnector):
    source_key = "hackernews"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            supported_filters=["mode"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only",
        )

    def _item_url(self, hid: int) -> str:
        return f"{BASE}/item/{hid}.json"

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        mode = params.get("mode") or "top"
        if mode not in LISTS:
            raise contract.SourceMisconfigured(f"hackernews: modo desconocido '{mode}'")
        list_url = f"{BASE}/{LISTS[mode]}"
        ids, resp = self.http.get_json(list_url, deadline_ts=ctx.deadline_ts)
        if not isinstance(ids, list):
            raise contract.SourceSchemaError("hackernews: lista de IDs inesperada")
        max_hydrations = int(params.get("max_item_hydrations_per_run", 15) or 15)
        max_hydrations = max(1, min(max_hydrations, int(ctx.max_requests or max_hydrations)))
        known: set = set(ctx.extra.get("known_ids") or ())
        start = int(cursor or 0)
        items: list[dict] = []
        requests = 1
        seen_more = False
        warnings: list[str] = []
        consumed_upto = start
        for offset in range(start, len(ids)):
            hid = ids[offset]
            if str(hid) in known:
                consumed_upto = offset + 1
                continue
            if len(items) >= max_hydrations:
                seen_more = True
                break
            consumed_upto = offset + 1
            try:
                data, _ = self.http.get_json(self._item_url(hid), deadline_ts=ctx.deadline_ts)
                requests += 1
            except contract.SourceError as exc:
                warnings.append(f"item {hid}: {exc.code}")
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") not in ("story", "poll"):
                continue
            if data.get("dead") or data.get("deleted"):
                continue
            title = data.get("title") or ""
            if not title:
                continue
            item = normalize.build_item(
                source_key=self.source_key,
                source_instance="hacker-news.firebaseio.com",
                external_id=f"hn:{hid}",
                title=title,
                canonical_url=f"https://news.ycombinator.com/item?id={hid}",
                external_url=data.get("url") or None,
                content_type="ask" if mode == "ask" else ("show" if mode == "show" else "story"),
                description=None,
                language="en",
                published_at=data.get("time"),
                community_key=f"hn/{mode}",
                source_category="tech",
                source_tags=[mode],
                metrics={"score": data.get("score"), "comments": data.get("descendants")},
                provider_rank=len(items) + 1,
                rights_policy="metadata_and_reference_only",
                access_method="official_api",
                provider_metadata={"hn_id": hid, "mode": mode, "type": data.get("type")},
                run_id=ctx.extra.get("run_id", ""),
            )
            items.append(item)
        next_cursor = str(consumed_upto) if seen_more and consumed_upto < len(ids) else None
        has_more = bool(next_cursor)
        batch = contract.DiscoveryBatch(
            items=items,
            next_cursor=next_cursor,
            has_more=has_more,
            warnings=warnings,
            meta={"requests": requests, "http_status": resp.status, "mode": mode,
                  "list_size": len(ids), "hydrated": len(items)},
        )
        return batch
