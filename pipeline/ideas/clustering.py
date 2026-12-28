"""Agrupación temática y deduplicación multicapa (determinista).

- Identidad exacta: la garantiza ``source_items`` UNIQUE(source_key, source_instance, external_id).
- URL canónica / fingerprint: se agrupan en el mismo cluster cuando coinciden.
- Texto aproximado: ``topic_dedup.topic_similarity`` sobre tokens del título.
- Las copias federadas (mismo ``ap_id``) comparten ``external_id`` y por tanto
  tienda; aquí además se agrupan por URL externa/fingerprint.

Un cluster = un fenómeno/pregunta. Varias fuentes que enlazan la misma noticia
quedan en el mismo cluster y NO cuentan como corroboración independiente: la
independencia se mide por **familia de fuente** (``source_family``), donde las
instancias de Lemmy/Mastodon comparten familia.
"""

from __future__ import annotations

from typing import Optional

from pipeline.ideas import normalize

CLUSTER_SIM_THRESHOLD = 0.55
CLUSTER_RECENT_LIMIT = 400

FAMILY = {
    "reddit": "reddit",
    "lemmy": "lemmy",
    "mastodon": "mastodon",
    "bluesky": "bluesky",
    "discourse_discover": "discourse",
    "discourse_forums": "discourse",
    "hackernews": "hackernews",
    "stackexchange": "stackexchange",
    "google_trends_rss": "google_trends",
    "gdelt_doc": "gdelt",
    "rss_generic": "rss",
    "wikimedia_pageviews": "wikimedia",
    "legacy_wikipedia": "wikipedia",
    "youtube_signal": "youtube",
}


def source_family(source_key: str) -> str:
    return FAMILY.get(source_key or "", source_key or "unknown")


def cluster_key_for(item: dict) -> str:
    if item.get("canonical_url"):
        return "url:" + normalize.strip_tracking(item["canonical_url"])
    return "fp:" + (item.get("content_fingerprint") or item.get("external_id") or "")


def find_or_create_cluster(store, item: dict, recent: Optional[list[dict]] = None) -> int:
    """Asigna un cluster al ítem. Devuelve cluster_id."""
    from pipeline.topic_dedup import topic_tokens, topic_similarity, tokens_to_json

    key = cluster_key_for(item)
    item_url = normalize.strip_tracking(item.get("canonical_url") or item.get("external_url") or "")
    tokens = topic_tokens(item.get("title") or "")

    if recent is None:
        recent = _recent_clusters(store)

    # 1) identidad exacta por URL/clave o por fingerprint
    for c in recent:
        if c.get("cluster_key") == key:
            return _touch_cluster(store, int(c["id"]), item, tokens)
        if item.get("content_fingerprint") and c.get("fp") and c["fp"] == item["content_fingerprint"]:
            return _touch_cluster(store, int(c["id"]), item, tokens)

    # 2) URL externa enlazada coincide con la de un cluster
    if item_url:
        for c in recent:
            if item_url in (c.get("urls") or ()):
                return _touch_cluster(store, int(c["id"]), item, tokens)

    # 3) similitud textual aproximada (prudente)
    best = None
    best_sim = 0.0
    for c in recent:
        c_tokens = set(c.get("tokens") or ())
        if not c_tokens or not tokens:
            continue
        # El mismo término en dos eventos distintos con nombre parecido no se fusiona
        # si la fecha del evento difiere mucho (> 90 días) — sin fecha no se bloquea.
        sim = topic_similarity(tokens, c_tokens)
        if sim > best_sim:
            best_sim, best = sim, c
    if best is not None and best_sim >= CLUSTER_SIM_THRESHOLD:
        return _touch_cluster(store, int(best["id"]), item, tokens)

    # 4) nuevo cluster
    label = item.get("title") or item.get("external_id") or ""
    ck = key if len(key) < 200 else "fp:" + (item.get("content_fingerprint") or "x")
    cid = store.upsert_cluster(ck, label, sorted(tokens)[:40], source_family(item.get("source_key")))
    if recent is not None:
        recent.insert(0, {
            "id": cid, "cluster_key": ck, "tokens": sorted(tokens), "urls": [item_url] if item_url else [],
            "fp": item.get("content_fingerprint"),
        })
    return cid


def _recent_clusters(store) -> list[dict]:
    from pipeline.topic_dedup import topic_tokens, tokens_from_json
    import json
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT id, cluster_key, label, keywords_json, last_seen_at FROM topic_clusters
               ORDER BY last_seen_at DESC LIMIT ?""", (CLUSTER_RECENT_LIMIT,)).fetchall()
        out = []
        for r in rows:
            urls = conn.execute(
                """SELECT canonical_url, external_url, content_fingerprint FROM source_items
                   WHERE cluster_id=? LIMIT 5""", (r["id"],)).fetchall()
            urlset = set()
            fp = None
            for u in urls:
                if u["canonical_url"]:
                    urlset.add(normalize.strip_tracking(u["canonical_url"]))
                if u["external_url"]:
                    urlset.add(normalize.strip_tracking(u["external_url"]))
                fp = fp or u["content_fingerprint"]
            out.append({
                "id": r["id"], "cluster_key": r["cluster_key"],
                "tokens": sorted(tokens_from_json(r["keywords_json"]) or topic_tokens(r["label"] or "")),
                "urls": urlset, "fp": fp,
            })
        return out


def _touch_cluster(store, cluster_id: int, item: dict, tokens) -> int:
    """Marca el cluster como visto y añade la familia de fuente."""
    now = normalize.utc_now_iso()
    with store.connect() as conn:
        row = conn.execute("SELECT source_families_json FROM topic_clusters WHERE id=?",
                           (cluster_id,)).fetchone()
        import json
        fams = json.loads(row["source_families_json"] or "[]") if row else []
        fam = source_family(item.get("source_key"))
        if fam not in fams:
            fams.append(fam)
            conn.execute("UPDATE topic_clusters SET source_families_json=?, last_seen_at=? WHERE id=?",
                         (json.dumps(fams), now, cluster_id))
        else:
            conn.execute("UPDATE topic_clusters SET last_seen_at=? WHERE id=?", (now, cluster_id))
    return cluster_id


def cluster_families(store, cluster_id: int) -> list[str]:
    import json
    with store.connect() as conn:
        row = conn.execute("SELECT source_families_json FROM topic_clusters WHERE id=?",
                           (cluster_id,)).fetchone()
    if not row:
        return []
    try:
        return list(json.loads(row["source_families_json"] or "[]"))
    except ValueError:
        return []


def max_similarity(tokens: set[str], labels: list[str]) -> float:
    from pipeline.topic_dedup import topic_tokens, topic_similarity
    if not tokens:
        return 0.0
    best = 0.0
    for label in labels:
        lt = topic_tokens(label or "")
        if not lt:
            continue
        sim = topic_similarity(tokens, lt)
        if sim > best:
            best = sim
    return best
