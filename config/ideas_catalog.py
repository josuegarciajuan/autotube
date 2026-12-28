"""Catálogo de proveedores y targets del motor multifuente de ideas.

``ensure_catalog(store)`` es idempotente: refleja este catálogo en las tablas
``source_providers`` / ``source_targets``. Los targets nacen con
``status=UNVERIFIED`` y ``enabled=0``; solo se activan tras una prueba live
permitida (``scripts/ideas_cli.py sources enable``). La excepción son los
targets marcados ``verified=True`` en este catálogo, cuyo endpoint está
documentado en la fuente oficial (aun así se recomienda probe antes de activar).

No inventar URLs: cada feed/target debe venir de la documentación del proveedor
o de un canal real. Ver la tabla de fuentes en
``docs/motor-ideas-fuentes.md``.
"""

from __future__ import annotations

from typing import Optional

PROVIDERS: dict[str, dict] = {
    "reddit": {"enabled": False, "priority": 0, "access_policy": "blocked_no_evasion",
               "source_type": "SOCIAL_DISCOVERY"},
    "discourse_discover": {"enabled": True, "priority": 10, "access_policy": "public_api",
                           "source_type": "SOCIAL_DISCOVERY"},
    "discourse_forums": {"enabled": True, "priority": 11, "access_policy": "public_feed_allowlist",
                         "source_type": "SOCIAL_DISCOVERY"},
    "rss_generic": {"enabled": True, "priority": 12, "access_policy": "public_feed_allowlist",
                    "source_type": "DOMAIN_DISCOVERY"},
    "stackexchange": {"enabled": True, "priority": 13, "access_policy": "official_api_with_attribution",
                      "source_type": "SOCIAL_DISCOVERY"},
    "lemmy": {"enabled": True, "priority": 14, "access_policy": "verified_targets_only",
              "source_type": "SOCIAL_DISCOVERY"},
    "hackernews": {"enabled": True, "priority": 15, "access_policy": "official_api",
                   "source_type": "SOCIAL_DISCOVERY"},
    "google_trends_rss": {"enabled": True, "priority": 16, "access_policy": "public_feed_attribution",
                          "source_type": "SEARCH_TREND"},
    "bluesky": {"enabled": True, "priority": 17, "access_policy": "public_read_only",
                "source_type": "SOCIAL_DISCOVERY"},
    "mastodon": {"enabled": True, "priority": 18, "access_policy": "public_trends_verified_instances",
                 "source_type": "SOCIAL_DISCOVERY"},
    "gdelt_doc": {"enabled": True, "priority": 19, "access_policy": "public_api_bounded_query",
                  "source_type": "NEWS_DISCOVERY"},
    "wikimedia_pageviews": {"enabled": True, "priority": 20,
                            "access_policy": "official_api_cc_by_sa_attribution",
                            "source_type": "KNOWLEDGE_DISCOVERY"},
    "legacy_wikipedia": {"enabled": True, "priority": 21, "access_policy": "existing_connector",
                         "source_type": "KNOWLEDGE_DISCOVERY"},
    "youtube_signal": {"enabled": True, "priority": 22, "access_policy": "official_api_key_required",
                       "source_type": "VIDEO_SIGNAL", "requires_credentials": True},
}

# targets base (globales). key = (source_key, target_key)
BASE_TARGETS: list[dict] = [
    # Stack Exchange (documentado: https://api.stackexchange.com/docs; sitios reales)
    *[{"source_key": "stackexchange", "target_key": f"{site}:hot", "label": f"Stack Exchange {site} (hot)",
       "params": {"site": site, "api_site_parameter": site, "mode": "hot"}, "language": "en",
       "country": "US", "themes": [site], "interval_minutes": 180, "max_pages": 2, "max_items": 30,
       "verified": True}
      for site in ("physics", "astronomy", "history", "biology", "medicalsciences", "scifi")],
    *[{"source_key": "stackexchange", "target_key": f"{site}:month", "label": f"Stack Exchange {site} (month)",
       "params": {"site": site, "api_site_parameter": site, "mode": "month"}, "language": "en",
       "country": "US", "themes": [site], "interval_minutes": 360, "max_pages": 1, "max_items": 20,
       "verified": True}
      for site in ("physics", "astronomy", "history", "biology")],

    # Hacker News (https://github.com/HackerNews/API)
    *[{"source_key": "hackernews", "target_key": mode, "label": f"Hacker News ({mode})",
       "params": {"mode": mode, "max_item_hydrations_per_run": 15}, "language": "en",
       "country": "US", "themes": ["technology"], "interval_minutes": 180, "max_pages": 1,
       "max_items": 15, "verified": True}
      for mode in ("top", "ask")],

    # Google Trends RSS (geo según audiencia ES/LATAM de los canales)
    *[{"source_key": "google_trends_rss", "target_key": geo, "label": f"Google Trends {geo}",
       "params": {"geo": geo}, "language": "es", "country": geo, "themes": ["trends"],
       "interval_minutes": 90, "max_pages": 1, "max_items": 20, "verified": True}
      for geo in ("ES", "MX")],

    # Wikimedia Analytics pageviews (proyecto es.wikipedia)
    {"source_key": "wikimedia_pageviews", "target_key": "es.wikipedia.org",
     "label": "Wikimedia pageviews es.wikipedia.org",
     "params": {"project": "es.wikipedia.org", "lag_days": 1}, "language": "es",
     "country": "ES", "themes": ["knowledge"], "interval_minutes": 720,
     "max_pages": 1, "max_items": 50, "verified": True},

    # Discourse Discover: etiqueta obligatoria; auto_tags rota el catálogo.
    {"source_key": "discourse_discover", "target_key": "catalog",
     "label": "Discourse Discover hot topics (auto tags)",
     "params": {"auto_tags": True, "tags": [], "max_pages": 2}, "language": "en",
     "country": None, "themes": ["forum"], "interval_minutes": 180, "max_pages": 2,
     "max_items": 30, "verified": True},

    # Targets de instancias concretas (verificados en vivo el 2026-12-28)
    {"source_key": "lemmy", "target_key": "lemmy.world:Hot",
     "label": "Lemmy lemmy.world Hot", "base_url": "https://lemmy.world",
     "params": {"instance": "https://lemmy.world", "sort": "Hot", "max_pages": 1},
     "language": "en", "country": None, "themes": ["forum"], "interval_minutes": 180,
     "max_pages": 1, "max_items": 30, "verified": True},
    {"source_key": "mastodon", "target_key": "mastodon.social:tags",
     "label": "Mastodon mastodon.social trends/tags",
     "base_url": "https://mastodon.social",
     "params": {"instance": "https://mastodon.social", "mode": "tags"}, "language": None,
     "country": None, "themes": ["trends"], "interval_minutes": 180, "max_pages": 1,
     "max_items": 20, "verified": True},
    {"source_key": "discourse_forums", "target_key": "example_meta",
     "label": "Discourse forum meta.discourse.org latest.rss",
     "base_url": "https://meta.discourse.org",
     "params": {"feed_url": "https://meta.discourse.org/latest.rss",
                "community": "meta.discourse.org"}, "language": "en", "country": None,
     "themes": ["forum"], "interval_minutes": 360, "max_pages": 1, "max_items": 20,
     "verified": True},
]


def _channel_rss_targets() -> list[dict]:
    """Targets rss_generic a partir de los RSS_FEEDS reales de cada canal."""
    out: list[dict] = []
    seen: set[str] = set()
    try:
        from database.db_extended import ExtendedDatabase
        from config.config_bridge import get_channel_config
        db = ExtendedDatabase()
        rows = db.get_channels(active_only=True) or []
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows or []:
        slug = row.get("slug") if isinstance(row, dict) else row["slug"]
        if not slug:
            continue
        try:
            cfg = get_channel_config(slug)
        except Exception:  # noqa: BLE001
            continue
        feeds = getattr(cfg, "RSS_FEEDS", None) or []
        lang = getattr(cfg, "CANAL_LANGUAGE", None) or "es"
        for url in feeds:
            if not url or url in seen:
                continue
            seen.add(url)
            host = url.split("/")[2] if "//" in url else url
            out.append({
                "source_key": "rss_generic",
                "target_key": f"{host}:{abs(hash(url)) % 10**8:08d}",
                "label": f"RSS {host}", "base_url": url,
                "params": {"feed_url": url, "publisher": host, "language": lang,
                           "rights_policy": "metadata_and_reference_only"},
                "language": lang, "country": None, "themes": [], "interval_minutes": 360,
                "max_pages": 1, "max_items": 20, "verified": False,
            })
    return out


def ensure_catalog(store, *, include_channel_rss: bool = True) -> dict:
    """Refleja el catálogo en la DB (idempotente). Devuelve contadores."""
    from pipeline.ideas import contract
    registered = contract.registered_connectors()
    providers = 0
    for key, meta in PROVIDERS.items():
        cls = registered.get(key)
        caps = cls(http=_NullHttp()).capabilities().to_dict() if cls else {}
        store.upsert_provider({
            "source_key": key,
            "name": key,
            "source_type": meta.get("source_type"),
            "connector_version": getattr(cls, "connector_version", None) if cls else None,
            "priority": meta.get("priority", 100),
            "capabilities": caps,
            "access_policy": meta.get("access_policy", ""),
            "requires_credentials": caps.get("requires_credentials", False),
            "enabled": meta.get("enabled", True),
        })
        providers += 1
    targets = list(BASE_TARGETS)
    if include_channel_rss:
        targets += _channel_rss_targets()
    existing = {(t["source_key"], t["target_key"]): t for t in store.list_targets()}
    added = 0
    for t in targets:
        key = (t["source_key"], t["target_key"])
        if key in existing:
            continue
        verified = bool(t.get("verified"))
        store.upsert_target({
            "source_key": t["source_key"], "target_key": t["target_key"],
            "label": t.get("label", t["target_key"]), "base_url": t.get("base_url"),
            "params": t.get("params") or {}, "language": t.get("language"),
            "country": t.get("country"), "themes": t.get("themes") or [],
            "interval_minutes": t.get("interval_minutes", 180),
            "max_pages": t.get("max_pages", 2), "max_items": t.get("max_items", 30),
            # Verificado en vivo (probe 2026-12-28) → activo; el resto queda
            # desactivado hasta probe + `sources enable`.
            "enabled": bool(verified),
            "status": "VERIFIED" if verified else "UNVERIFIED",
            "suspend_reason": None,
        })
        added += 1
    return {"providers": providers, "targets_added": added, "targets_total": len(targets)}


class _NullHttp:
    def get(self, *a, **k):  # pragma: no cover
        raise RuntimeError("no network in catalog")


def channel_profile(cfg, slug: str = "") -> dict:
    """Perfil de captación de un canal a partir de su config (config_bridge)."""
    def _get(name, default=None):
        val = getattr(cfg, name, default)
        return val if val is not None else default
    seeds = list(_get("IDEA_SEARCH_SEEDS", []) or [])
    if not seeds:
        prim = _get("SEO_PRIMARY_KEYWORD")
        if prim:
            seeds.append(prim)
        seeds += list(_get("SEO_SECONDARY_KEYWORDS", []) or [])
    themes = list(_get("IDEA_THEMES", []) or [])
    return {
        "slug": slug,
        "themes": themes,
        "excluded_themes": list(_get("IDEA_EXCLUDED_THEMES", []) or []),
        "seeds": seeds[:20],
        "languages_source": list(_get("IDEA_LANGUAGES_SOURCE", ["es", "en"]) or ["es", "en"]),
        "language_output": _get("CANAL_LANGUAGE", "es") or "es",
        "targets": list(_get("IDEA_TARGETS", []) or []),
        "min_score": float(_get("IDEA_MIN_SCORE", 65.0) or 65.0),
        "target_reserve_days": int(_get("IDEA_TARGET_RESERVE_DAYS", 14) or 14),
        "evergreen_share": float(_get("IDEA_EVERGREEN_SHARE", 0.65) or 0.65),
        "max_source_share": float(_get("IDEA_MAX_SOURCE_SHARE", 0.40) or 0.40),
        "canary": bool(_get("IDEA_CANARY", False)),
    }
