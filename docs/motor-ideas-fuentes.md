# Motor de ideas — tabla de fuentes

Revisión: 2026-12-28. Prueba live = `scripts/ideas_cli.py sources probe <provider> [target]`
desde este servidor, 1 target, lote de 5, sin credenciales salvo donde se indica.
Estados separados: *impl* (conector), *access* (probe), *data* (calidad), *act* (activado).

| Proveedor | Tipo | Acceso / doc | Targets (catálogo) | Versión conector | Offline | Live probe | Revisión términos | Estado |
|---|---|---|---|---|---|---|---|---|
| reddit | SOCIAL_DISCOVERY | Bloqueado (429/403); sin mirrors ni proxy | — | 1.0.0-blocked | ✅ cero peticiones | N/A (no se prueba) | pendiente de acceso legítimo | BLOCKED |
| discourse_discover | SOCIAL_DISCOVERY | `https://discover.discourse.com/hot-topics.json?tag=&page=` (meta.discourse.org/t/401974) | catalog (auto tags) | 1.0.0 | ✅ | ✅ 5 items | API pública | ACTIVE |
| discourse_forums | SOCIAL_DISCOVERY | RSS `https://{host}/latest.rss` (meta.discourse.org/t/264134) | example_meta | 1.0.0 | ✅ | ✅ 5 items | feed público | ACTIVE |
| rss_generic | DOMAIN_DISCOVERY | feeds RSS/Atom del canal (`RSS_FEEDS`) | por canal (sin verificar) | 1.0.0 | ✅ | no probado | por feed | DISABLED (hasta probe) |
| stackexchange | SOCIAL_DISCOVERY | `https://api.stackexchange.com/2.3` (quota anon 300/día; key opcional `STACKEXCHANGE_API_KEY`) | physics/astronomy/history/biology/medicalsciences/scifi hot+month | 1.0.0 | ✅ | ✅ (6 sitios, quota 291) | API pública + atribución | ACTIVE |
| lemmy | SOCIAL_DISCOVERY | `/api/v3/post/list` v0.19 (join-lemmy.org/docs/contributors/04-api.html) | lemmy.world:Hot | 1.0.0-v3 | ✅ | ✅ 5 items | instancia pública | ACTIVE |
| hackernews | SOCIAL_DISCOVERY | `https://hacker-news.firebaseio.com/v0` (github.com/HackerNews/API) | top, ask | 1.0.0 | ✅ | ✅ | API pública | ACTIVE |
| google_trends_rss | SEARCH_TREND | `https://trends.google.com/trending/rss?geo=` | ES, MX | 1.0.0 | ✅ | ✅ | uso con atribución | ACTIVE |
| bluesky | SOCIAL_DISCOVERY | `https://public.api.bsky.app/xrpc/...` | sin query aún | 1.0.0 | ✅ | no probado (sin target) | pendiente config | DISABLED |
| mastodon | SOCIAL_DISCOVERY | `https://{inst}/api/v1/trends/tags` | mastodon.social:tags | 1.0.0 | ✅ | ✅ 5 items | instancia pública | ACTIVE |
| gdelt_doc | NEWS_DISCOVERY | `https://api.gdeltproject.org/api/v2/doc/doc` | sin query aún | 1.0.0 | ✅ | no probado (sin target) | pendiente config | DISABLED |
| wikimedia_pageviews | KNOWLEDGE_DISCOVERY | `https://wikimedia.org/api/rest_v1/metrics/pageviews/top/` | es.wikipedia.org | 1.0.0 | ✅ | ✅ 5 items | CC BY-SA atribución | ACTIVE |
| legacy_wikipedia | KNOWLEDGE_DISCOVERY | `scrapers.wikipedia.WikipediaScraper` adaptado por idioma | sin target | 1.0.0 | ✅ (tests legacy) | no probado | mismo que el actual | DISABLED |
| youtube_signal | VIDEO_SIGNAL | YouTube Data API v3 (`YOUTUBE_API_KEY`) | sin target | 1.0.0 | ✅ | no probado (sin key) | pendiente key | DISABLED (AUTH_REQUIRED) |

Notas:
- Los feeds RSS reales de `canal3/6/7/8` se registran como targets
  `rss_generic` desactivados (`sources catalog`); se activan uno a uno tras probe.
- `discourse_discover` elige la etiqueta rotando el catálogo real de la API; no
  hay modo global sin etiqueta.
- `wikimedia_pageviews` filtra portadas/namespaces/desambiguaciones.
- Reddit: no se recorre ningún camino de evasión; los posts históricos en
  `raw_content` no se borran ni se reinyectan.
