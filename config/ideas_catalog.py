"""Catálogo de proveedores y targets del motor multifuente de ideas.

``ensure_catalog(store)`` refleja este catálogo (+ los ``IDEA_TARGETS`` y
``RSS_FEEDS`` de cada canal) en las tablas ``source_providers`` /
``source_targets``. Es idempotente.

- ``SIGNAL_ONLY``: fuentes generalistas de apoyo. Refuerzan una idea que ya
  existe (señal cruzada) pero NO pueden crear una idea por sí solas.
- Los targets sin ``channels`` son globales; los creados desde un canal llevan
  ``channels=[slug]`` y solo se evalúan para ese canal.
- ``verified=True`` = endpoint documentado y comprobado en vivo (probe
  2026-12-28). El resto nace desactivado hasta probe + ``sources enable``.
- ``youtube_signal`` está deshabilitado por decisión del operador; el modo
  viral existente (``youtube_viral``) no se toca.
"""

from __future__ import annotations

import hashlib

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
    # Desactivado por decisión del operador (2026-12-28). El YouTube viral
    # existente (scrapers.youtube_viral) sigue intacto.
    "youtube_signal": {"enabled": False, "priority": 22,
                       "access_policy": "disabled_by_operator",
                       "source_type": "VIDEO_SIGNAL", "requires_credentials": True},
}

# Fuentes generalistas: solo señales de apoyo (no crean ideas por sí solas).
SIGNAL_ONLY = frozenset({
    "hackernews", "mastodon", "google_trends_rss", "discourse_discover",
    "discourse_forums", "lemmy", "wikimedia_pageviews", "wikimedia",
})


# Fuentes comprobadas en vivo el 2026-12-28 que NO se activan:
#   bluesky   -> 403 BLOCKED desde el servidor (public.api.bsky.app)
#   gdelt_doc -> ReadTimeout persistente (api.gdeltproject.org no responde)
# El conector existe y probado offline; se activa si el acceso se restablece.
INACTIVE_SOURCES: dict[str, tuple[str, str]] = {
    "bluesky": ("BLOCKED", "HTTP 403 desde el servidor (public.api.bsky.app) el 2026-12-28"),
    "gdelt_doc": ("UNVERIFIED", "timeouts desde el servidor (api.gdeltproject.org) el 2026-12-28"),
}


def is_signal_only(source_key: str) -> bool:
    return (source_key or "") in SIGNAL_ONLY


# Targets globales de apoyo (canal = todos). Ninguno crea ideas por sí solo.
BASE_TARGETS: list[dict] = [
    {"source_key": "hackernews", "target_key": "top", "label": "Hacker News (top)",
     "params": {"mode": "top", "max_item_hydrations_per_run": 15}, "language": "en",
     "country": "US", "themes": ["technology"], "interval_minutes": 180, "max_pages": 1,
     "max_items": 15, "verified": True},
    {"source_key": "hackernews", "target_key": "ask", "label": "Hacker News (ask)",
     "params": {"mode": "ask", "max_item_hydrations_per_run": 15}, "language": "en",
     "country": "US", "themes": ["technology"], "interval_minutes": 180, "max_pages": 1,
     "max_items": 15, "verified": True},
    {"source_key": "google_trends_rss", "target_key": "ES", "label": "Google Trends ES",
     "params": {"geo": "ES"}, "language": "es", "country": "ES", "themes": ["trends"],
     "interval_minutes": 90, "max_pages": 1, "max_items": 20, "verified": True},
    {"source_key": "google_trends_rss", "target_key": "MX", "label": "Google Trends MX",
     "params": {"geo": "MX"}, "language": "es", "country": "MX", "themes": ["trends"],
     "interval_minutes": 90, "max_pages": 1, "max_items": 20, "verified": True},
    {"source_key": "wikimedia_pageviews", "target_key": "es.wikipedia.org",
     "label": "Wikimedia pageviews es.wikipedia.org",
     "params": {"project": "es.wikipedia.org", "lag_days": 1}, "language": "es",
     "country": "ES", "themes": ["knowledge"], "interval_minutes": 720,
     "max_pages": 1, "max_items": 50, "verified": True},
    {"source_key": "discourse_discover", "target_key": "catalog",
     "label": "Discourse Discover hot topics (auto tags)",
     "params": {"auto_tags": True, "tags": [], "max_pages": 2}, "language": "en",
     "country": None, "themes": ["forum"], "interval_minutes": 180, "max_pages": 2,
     "max_items": 30, "verified": True},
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
]

# Targets que existieron en la BD y ya no están en el catálogo: se desactivan.
DEPRECATED_TARGETS = [
    ("discourse_forums", "example_meta"),
    ("stackexchange", "physics:hot"), ("stackexchange", "physics:month"),
    ("stackexchange", "astronomy:hot"), ("stackexchange", "astronomy:month"),
    ("stackexchange", "history:month"), ("stackexchange", "biology:month"),
    ("stackexchange", "scifi:hot"),
    ("youtube_signal", "chart"),
]


_PY_IDEA_KEYS_CACHE: dict[str, dict] = {}


def python_idea_keys(slug: str) -> dict:
    """Claves ``IDEA_*`` declaradas en el módulo Python del canal.

    Son configuración curada por el operador en ``config/{slug}_config.py`` y el
    panel no las edita; se leen del módulo para que un cambio en el código no
    quede oculto por una copia antigua en ``channels.config_json`` (el bridge da
    prioridad a la DB).
    """
    if slug in _PY_IDEA_KEYS_CACHE:
        return _PY_IDEA_KEYS_CACHE[slug]
    out: dict = {}
    try:
        from config.config_bridge import _load_python_module
        mod = _load_python_module(slug)
        if mod is not None:
            for name in dir(mod):
                if not name.startswith("IDEA_") or name.startswith("__"):
                    continue
                val = getattr(mod, name)
                if isinstance(val, (dict, list, tuple, str, int, float, bool)) or val is None:
                    out[name] = list(val) if isinstance(val, tuple) else val
    except Exception:  # noqa: BLE001
        out = {}
    _PY_IDEA_KEYS_CACHE[slug] = out
    return out


def idea_attr(slug: str, cfg, name: str, default=None):
    """``IDEA_*`` del módulo Python si existe; si no, del config bridge."""
    keys = python_idea_keys(slug)
    if name in keys:
        return keys[name]
    val = getattr(cfg, name, None)
    return val if val is not None else default


def stable_target_key(prefix: str, url: str) -> str:
    """Clave estable entre procesos (``hash()`` de Python cambia por proceso)."""
    return f"{prefix}:{hashlib.sha1(url.encode('utf-8')).hexdigest()[:10]}"


def _categories_by_lang(categories: list[str]) -> tuple[list[str], list[str]]:
    es_markers = ("á", "é", "í", "ó", "ú", "ñ", "ü", " de la ", " del ", " y ")
    en: list[str] = []
    es: list[str] = []
    for c in categories or []:
        low = c.lower()
        if any(m in low for m in es_markers):
            es.append(c)
        else:
            en.append(c)
    return en, es


def _channel_targets_from_config(db_path: str | None = None,
                                 slugs: list[str] | None = None,
                                 active_slugs: list[str] | None = None) -> list[dict]:
    """Targets declarados en cada canal: IDEA_TARGETS, RSS_FEEDS y Wikipedia.

    Un canal inactivo (``active_slugs`` sin él) conserva sus targets pero
    desactivados (``verified=False``): no se capta para canales apagados.
    """
    out: list[dict] = []
    channel_slugs: list[str] = []
    if slugs:
        channel_slugs = [s for s in slugs if s and s != "test"]
    else:
        try:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase(db_path) if db_path else ExtendedDatabase()
            channels = db.get_channels(active_only=False) or []
            channel_slugs = [ch.get("slug") if isinstance(ch, dict) else ch["slug"]
                             for ch in channels]
        except Exception:  # noqa: BLE001
            channel_slugs = []
    from config.config_bridge import get_channel_config
    for slug in channel_slugs:
        if not slug or slug == "test":
            continue
        channel_active = True if active_slugs is None else slug in active_slugs
        try:
            cfg = get_channel_config(slug)
        except Exception:  # noqa: BLE001
            continue
        lang = getattr(cfg, "CANAL_LANGUAGE", None) or "es"
        # 1) targets declarados por el canal
        for t in (idea_attr(slug, cfg, "IDEA_TARGETS", []) or []):
            if not isinstance(t, dict) or not t.get("source_key") or not t.get("target_key"):
                continue
            out.append({
                "source_key": t["source_key"],
                "target_key": t["target_key"],
                "label": t.get("label") or f"{t['source_key']} ({slug})",
                "base_url": t.get("base_url"),
                "params": t.get("params") or {},
                "language": t.get("language", lang),
                "country": t.get("country"),
                "themes": t.get("themes") or [],
                "interval_minutes": t.get("interval_minutes", 360),
                "max_pages": t.get("max_pages", 1),
                "max_items": t.get("max_items", 20),
                "verified": bool(t.get("verified", True)),
                "channels": [slug],
            })
        # 2) RSS reales del canal
        for url in (getattr(cfg, "RSS_FEEDS", None) or []):
            if not url:
                continue
            host = url.split("/")[2] if "//" in url else url
            out.append({
                "source_key": "rss_generic",
                "target_key": stable_target_key(host, url),
                "label": f"RSS {host}", "base_url": url,
                "params": {"feed_url": url, "publisher": host, "language": lang,
                           "rights_policy": "metadata_and_reference_only"},
                "language": lang, "country": None, "themes": [], "interval_minutes": 360,
                "max_pages": 1, "max_items": 20,
                "verified": (url in (idea_attr(slug, cfg, "IDEA_RSS_VERIFIED_URLS", []) or [])) and channel_active,
                "channels": [slug],
            })
        # 3) Wikipedia legacy con las categorías reales del canal
        cats = list(getattr(cfg, "WIKIPEDIA_CATEGORIES", None) or [])
        if cats:
            en_cats, es_cats = _categories_by_lang(cats)
            for lang_code, subset in (("en", en_cats), ("es", es_cats)):
                if not subset:
                    continue
                out.append({
                    "source_key": "legacy_wikipedia",
                    "target_key": f"{slug}:wikipedia-{lang_code}",
                    "label": f"Wikipedia {lang_code} ({slug})",
                    "params": {"categories": subset[:8], "language": lang_code,
                               "per_category": 2, "max_categories": 6},
                    "language": lang_code, "country": None,
                    "themes": [], "interval_minutes": 720, "max_pages": 1,
                    "max_items": 12, "verified": True and channel_active, "channels": [slug],
                })
    return out


def ensure_catalog(store, *, include_channel_targets: bool = True) -> dict:
    """Refleja el catálogo en la DB (idempotente)."""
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
    if include_channel_targets:
        try:
            from database.db_extended import ExtendedDatabase
            _all = ExtendedDatabase(store.db_path).get_channels(active_only=False) or []
            slugs = [c.get("slug") if isinstance(c, dict) else c["slug"] for c in _all]
            active = [(c.get("slug") if isinstance(c, dict) else c["slug"])
                      for c in _all
                      if bool((c.get("active") if isinstance(c, dict) else c["active"]))]
        except Exception:  # noqa: BLE001
            slugs, active = None, None
        targets += _channel_targets_from_config(store.db_path, slugs, active)

    # fusiona entradas con la misma (source_key, target_key) y une canales
    merged: dict[tuple, dict] = {}
    for t in targets:
        key = (t["source_key"], t["target_key"])
        if key in merged:
            chans = merged[key].setdefault("channels", [])
            for c in t.get("channels") or []:
                if c not in chans:
                    chans.append(c)
            merged[key]["verified"] = merged[key].get("verified") or t.get("verified")
        else:
            merged[key] = dict(t, channels=list(t.get("channels") or []))

    existing_list = store.list_targets()
    existing = {(t["source_key"], t["target_key"]): t for t in existing_list}
    # rss_generic: targets antiguos con otra clave pero mismo feed_url
    rss_by_url = {}
    for t in existing_list:
        if t["source_key"] == "rss_generic":
            url = (t.get("params") or {}).get("feed_url")
            if url:
                rss_by_url.setdefault(url, t)
    added = 0
    for key, t in merged.items():
        if key not in existing and t["source_key"] == "rss_generic":
            _url = (t.get("params") or {}).get("feed_url")
            _old = rss_by_url.get(_url) if _url else None
            if _old is not None:
                verified = bool(t.get("verified"))
                inactive = INACTIVE_SOURCES.get(t["source_key"])
                cur_ch = _old.get("channels") or []
                new_ch = [c for c in (t.get("channels") or []) if c not in cur_ch]
                if new_ch:
                    store.set_target_channels(t["source_key"], _old["target_key"], cur_ch + new_ch)
                if verified and inactive is None and not _old.get("enabled"):
                    store.set_target_enabled(t["source_key"], _old["target_key"], True,
                                             status="VERIFIED", reason=None)
                continue
        if key in existing:
            # une canales nuevos sin pisar configuración existente
            cur = existing[key]
            cur_ch = cur.get("channels") or []
            new_ch = [c for c in (t.get("channels") or []) if c not in cur_ch]
            if new_ch:
                store.set_target_channels(t["source_key"], t["target_key"], cur_ch + new_ch)
            # target de canal (p.ej. canal inactivo o feed no verificado) que ya
            # no debe estar activo: se desactiva (no se pisa enabled si es manual)
            if t.get("channels") and not t.get("verified") and int(cur.get("enabled") or 0) == 1:
                store.set_target_enabled(t["source_key"], t["target_key"], False,
                                         status="UNVERIFIED", reason="channel_inactive_or_unverified")
            continue
        verified = bool(t.get("verified"))
        inactive = INACTIVE_SOURCES.get(t["source_key"])
        store.upsert_target({
            "source_key": t["source_key"], "target_key": t["target_key"],
            "label": t.get("label", t["target_key"]), "base_url": t.get("base_url"),
            "params": t.get("params") or {}, "language": t.get("language"),
            "country": t.get("country"), "themes": t.get("themes") or [],
            "interval_minutes": t.get("interval_minutes", 180),
            "max_pages": t.get("max_pages", 2), "max_items": t.get("max_items", 30),
            "enabled": bool(verified) and inactive is None,
            "status": inactive[0] if inactive else ("VERIFIED" if verified else "UNVERIFIED"),
            "suspend_reason": inactive[1] if inactive else None,
            "channels": t.get("channels") or [],
        })
        added += 1

    # desactiva targets que ya no están en el catálogo
    disabled = 0
    for key in DEPRECATED_TARGETS:
        if key in existing and int(existing[key].get("enabled") or 0) == 1:
            store.set_target_enabled(key[0], key[1], False, status="DISABLED",
                                     reason="deprecated_by_catalog")
            disabled += 1
    return {"providers": providers, "targets_added": added,
            "targets_total": len(merged), "targets_disabled": disabled}


class _NullHttp:
    def get(self, *a, **k):  # pragma: no cover
        raise RuntimeError("no network in catalog")


def channel_profile(cfg, slug: str = "") -> dict:
    """Perfil de captación de un canal a partir de su config (config_bridge)."""
    def _get(name, default=None):
        val = getattr(cfg, name, default)
        return val if val is not None else default
    seeds = list((idea_attr(slug, cfg, "IDEA_SEARCH_SEEDS", []) if slug else _get("IDEA_SEARCH_SEEDS", [])) or [])
    if not seeds:
        seeds = list(_get("NICHE_KEYWORDS_ENG", []) or [])
    if not seeds:
        prim = _get("SEO_PRIMARY_KEYWORD")
        if prim:
            seeds.append(prim)
        seeds += list(_get("SEO_SECONDARY_KEYWORDS", []) or [])
    themes = list((idea_attr(slug, cfg, "IDEA_THEMES", []) if slug else _get("IDEA_THEMES", [])) or [])
    return {
        "slug": slug,
        "themes": themes,
        "excluded_themes": list((idea_attr(slug, cfg, "IDEA_EXCLUDED_THEMES", []) if slug else _get("IDEA_EXCLUDED_THEMES", [])) or []),
        "seeds": seeds[:30],
        "languages_source": list(_get("IDEA_LANGUAGES_SOURCE", ["es", "en"]) or ["es", "en"]),
        "language_output": _get("CANAL_LANGUAGE", "es") or "es",
        "targets": list((idea_attr(slug, cfg, "IDEA_TARGETS", []) if slug else _get("IDEA_TARGETS", [])) or []),
        "min_score": float(_get("IDEA_MIN_SCORE", 60.0) or 60.0),
        "target_reserve_days": int(_get("IDEA_TARGET_RESERVE_DAYS", 14) or 14),
        "evergreen_share": float(_get("IDEA_EVERGREEN_SHARE", 0.65) or 0.65),
        "max_source_share": float(_get("IDEA_MAX_SOURCE_SHARE", 0.40) or 0.40),
        "canary": bool(_get("IDEA_CANARY", False)),
    }
