"""Parseo compartido de RSS 2.0 / Atom (feedparser sobre texto ya descargado).

Nunca hace red: el texto llega del transporte seguro, que ya aplicó límites,
validación de content-type y XML sin DTD/ENTIDADES.
"""

from __future__ import annotations

import logging
from typing import Iterator

from pipeline.ideas import contract, normalize

logger = logging.getLogger(__name__)


def iter_feed_entries(text: str) -> Iterator[dict]:
    """Itera entradas de un feed ya descargado. Lanza SourceSchemaError si no es un feed."""
    try:
        import feedparser
    except ImportError:  # pragma: no cover
        raise contract.SourceSchemaError("feedparser no instalado")
    if "<!doctype" in text[:4096].lower() or "<!entity" in text[:4096].lower():
        raise contract.SourceSchemaError("feed con DTD/ENTITY no permitido")
    parsed = feedparser.parse(text)
    if getattr(parsed, "bozo", False) and not parsed.entries:
        raise contract.SourceSchemaError(f"feed inválido: {getattr(parsed, 'bozo_exception', '')!s:.120}")
    for entry in parsed.entries or []:
        yield entry


def entry_to_item(entry, *, source_key: str, source_instance: str, community_key: str = "",
                  language: str | None = None, content_type: str = "article",
                  rights_policy: str = "metadata_and_reference_only",
                  access_method: str = "public_feed", run_id: str = "",
                  category: str | None = None, rank: int | None = None) -> dict:
    link = entry.get("link") or ""
    guid = entry.get("id") or link
    if not guid:
        return None
    external_id = f"{source_instance}:{guid}" if source_instance else str(guid)
    summary = entry.get("summary") or (entry.get("description") or "")
    tags = [t.get("term") for t in entry.get("tags", []) if isinstance(t, dict) and t.get("term")]
    published = entry.get("published") or entry.get("updated") or entry.get("created")
    return normalize.build_item(
        source_key=source_key,
        source_instance=source_instance,
        external_id=external_id,
        title=entry.get("title") or "",
        canonical_url=link,
        content_type=content_type,
        description=summary[:800] if summary else None,
        language=language,
        published_at=published,
        updated_at=entry.get("updated"),
        community_key=community_key or source_instance,
        source_category=category,
        source_tags=tags,
        provider_rank=rank,
        rights_policy=rights_policy,
        access_method=access_method,
        provider_metadata={"guid": entry.get("id"), "feed_title": None},
        run_id=run_id,
    )
