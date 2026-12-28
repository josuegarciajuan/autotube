# Motor de ideas — tabla de fuentes

Revisión: 2026-12-28 (segunda pasada: probes en vivo de todos los targets del
catálogo con `ideas_cli sources probe`). Estados separados: *impl* (conector),
*access* (probe), *act* (activación).

**Tipo de fuente:** las marcadas **apoyo** solo refuerzan ideas (señal cruzada);
no crean ideas por sí solas. Las **canal** son targets declarados en
`config/canalX_config.py` (`IDEA_TARGETS`), ligados a ese canal.

| Proveedor | Tipo | Acceso / doc | Targets | Offline | Live probe 28-dic | Estado |
|---|---|---|---|---|---|---|
| reddit | SOCIAL | Bloqueado (429/403); sin mirrors ni proxy | — | ✅ cero peticiones | no se prueba | BLOCKED |
| stackexchange | canal | `api.stackexchange.com/2.3` | `skeptics:week` (canal2), `history:hot` (canal3+4), `outdoors:hot` (canal4), `medicalsciences:hot` y `biology:hot` (canal5) | ✅ | ✅ | ACTIVE |
| rss_generic | canal | feeds de `RSS_FEEDS` | `ancient-origins.net` (canal3); `archaeology.org` queda UNVERIFIED (devuelve HTML) | ✅ | ✅ / ✗ | 1 activo, 1 desactivado |
| legacy_wikipedia | canal | `scrapers.wikipedia` por idioma; categorías reales `WIKIPEDIA_CATEGORIES` | `canalX:wikipedia-en` y `:es` | ✅ | ✅ (algunas vacías por categoría inexistente) | ACTIVE |
| bluesky | canal | `public.api.bsky.app` | 4 queries (synchronicity, archaeology, shipwreck, rare disease) | ✅ | ✗ HTTP 403 (BLOCKED) | DISABLED (BLOCKED) |
| gdelt_doc | canal | `api.gdeltproject.org/api/v2/doc/doc` | 4 queries | ✅ | ✗ ReadTimeout persistente | DISABLED (UNVERIFIED) |
| hackernews | apoyo | `hacker-news.firebaseio.com/v0` | top, ask | ✅ | ✅ | ACTIVE |
| mastodon | apoyo | `mastodon.social/api/v1/trends/tags` | — | ✅ | ✅ | ACTIVE |
| google_trends_rss | apoyo | `trends.google.com/trending/rss` | ES, MX | ✅ | ✅ | ACTIVE |
| discourse_discover | apoyo | `discover.discourse.com/hot-topics.json` | catálogo de tags | ✅ | ✅ | ACTIVE |
| discourse_forums | apoyo | RSS de foro | `example_meta` desactivado (meta.discourse.org = soporte del software, ruido) | ✅ | — | DISABLED |
| lemmy | apoyo | `lemmy.world/api/v3/post/list` | lemmy.world:Hot | ✅ | ✅ | ACTIVE |
| wikimedia_pageviews | apoyo | `wikimedia.org/api/rest_v1/metrics/pageviews/top` | es.wikipedia.org | ✅ | ✅ | ACTIVE |
| youtube_signal | — | desactivado por decisión del operador. El YouTube viral existente (`scrapers.youtube_viral`) no se toca | — | ✅ | — | DISABLED |

Notas:
- Targets de apoyo tienen `channels=[]` (globales); los de canal llevan
  `channels=[slug]` y **solo se evalúan para ese canal**.
- Un target de canal está "curado" por el operador: su relevancia base es 0.7 y
  el filtro final lo hacen la evaluación con IA (`audience_fit`) y la evidencia.
- Un ítem que viene de un target de otro canal se descarta (`SKIPPED_OTHER_CHANNEL`).
- Los 6 RSS duplicados de canal3 que había en producción (clave `hash()`
  inestable) se fusionaron a 2 en la migración v80; la clave ahora es `sha1`.
- `bluesky` y `gdelt_doc` tienen conector implementado y probado offline; se
  activarán (`sources enable`) cuando el acceso se restablezca.
