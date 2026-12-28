"""Tests extras del motor de ideas: v80, catálogo, targets por canal."""

from __future__ import annotations

import json
import logging
import sqlite3

import pytest


@pytest.fixture()
def store(tmp_path):
    from database.db_extended import _migrate_v79
    from pipeline.ideas.store import IdeaStore
    db_path = str(tmp_path / "ideas.sqlite")
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE raw_content (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, subreddit TEXT,
          url TEXT, title TEXT, text TEXT, score REAL, scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          used INTEGER DEFAULT 0, canal TEXT, UNIQUE(url, canal));
        CREATE TABLE consumed_topics (id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
          topic_label TEXT, topic_norm TEXT, tokens_json TEXT, source TEXT, ref_id INTEGER,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(channel_id, topic_norm));
        CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
          updated_at TEXT DEFAULT (datetime('now')));
    """)
    lg = logging.getLogger("test")
    _migrate_v79(conn, lg)
    conn.commit()
    conn.close()
    return IdeaStore(db_path)


def test_stable_target_key_is_process_independent():
    from config.ideas_catalog import stable_target_key
    url = "https://www.archaeology.org/news?format=feed"
    assert stable_target_key("www.archaeology.org", url) == stable_target_key("www.archaeology.org", url)


def test_migration_v80_dedupes_rss_targets_and_disables_youtube(store):
    from database.db_extended import _migrate_v80
    for i, tk in enumerate(["www.x:a1", "www.x:b2", "www.x:c3"]):
        store.upsert_target({"source_key": "rss_generic", "target_key": tk, "enabled": True,
                             "status": "UNVERIFIED",
                             "params": {"feed_url": "https://www.x/feed"}})
    store.upsert_provider({"source_key": "youtube_signal", "enabled": True})
    store.upsert_target({"source_key": "youtube_signal", "target_key": "chart", "enabled": True})
    conn = store.connect()
    _migrate_v80(conn, logging.getLogger("test"))
    conn.close()
    rss = store.list_targets(source_key="rss_generic")
    assert len(rss) == 1 and rss[0]["target_key"] == "www.x:a1"
    yt = [t for t in store.list_targets(source_key="youtube_signal")][0]
    assert yt["enabled"] == 0
    with store.connect() as c:
        assert c.execute("SELECT enabled FROM source_providers WHERE source_key='youtube_signal'").fetchone()[0] == 0
    cols = {r[1] for r in store.connect().execute("PRAGMA table_info('source_targets')")}
    assert "channels_json" in cols


def test_youtube_signal_disabled_in_catalog_and_zero_targets():
    from config.ideas_catalog import PROVIDERS, BASE_TARGETS
    assert PROVIDERS["youtube_signal"]["enabled"] is False
    assert all(t["source_key"] != "youtube_signal" for t in BASE_TARGETS)
    assert all(t["source_key"] != "discourse_forums" for t in BASE_TARGETS)


def test_signal_only_sources_declared():
    from config.ideas_catalog import is_signal_only
    for k in ("hackernews", "mastodon", "google_trends_rss", "discourse_discover",
              "lemmy", "wikimedia_pageviews"):
        assert is_signal_only(k)
    for k in ("stackexchange", "gdelt_doc", "bluesky", "legacy_wikipedia", "rss_generic"):
        assert not is_signal_only(k)


def test_target_channels_filter_blocks_other_channels(store):
    from pipeline.ideas import engine
    from tests.test_ideas_engine import _channel, _seed_cluster, _ready
    store.upsert_target({"source_key": "stackexchange", "target_key": "skeptics:week",
                         "enabled": True, "status": "VERIFIED",
                         "channels": ["canal2"],
                         "params": {"site": "skeptics", "mode": "week"}})
    cid = _seed_cluster(store, "Sincronicidades reales documentadas")
    # el item pertenece a un target de canal2
    with store.connect() as c:
        items = c.execute("SELECT id FROM source_items WHERE cluster_id=?", (cid,)).fetchall()
        for it in items:
            c.execute("UPDATE source_items SET provider_metadata_json=? WHERE id=?",
                      (json.dumps({"_target_key": "skeptics:week"}), it["id"]))
    tmap = {("stackexchange", "skeptics:week"): ["canal2"]}
    ch_other = _channel(store, cid=2, slug="canal3")
    ch_other["_target_map"] = tmap
    res = engine.evaluate_cluster_for_channel(store, cid, ch_other)
    assert res.get("status") == "SKIPPED_OTHER_CHANNEL"
    ch_ok = _channel(store, cid=1, slug="canal2")
    ch_ok["_target_map"] = tmap
    res2 = engine.evaluate_cluster_for_channel(store, cid, ch_ok)
    assert res2.get("created") is True


def test_channel_targets_from_config_include_channel_scoping():
    from config.ideas_catalog import _channel_targets_from_config
    ts = _channel_targets_from_config(slugs=["canal3"])
    keys = {(t["source_key"], t["target_key"]): t["channels"] for t in ts}
    assert keys.get(("stackexchange", "history:hot")) == ["canal3"]
    assert ("legacy_wikipedia", "canal3:wikipedia-en") in keys
    assert any(k[0] == "rss_generic" for k in keys)


def test_demote_existing_offniche_ready(store):
    from pipeline.ideas import engine
    from tests.test_ideas_engine import _channel, _seed_cluster
    cid = _seed_cluster(store, "Does the topology of configuration space imply zeros?")
    ch = _channel(store)
    idea_id = store.upsert_idea({
        "channel_id": 1, "cluster_id": cid, "format": "long", "title": "Off niche title",
        "summary": "", "status": "READY", "fingerprint": "aaaa"})
    from types import SimpleNamespace
    ch["cfg"] = SimpleNamespace(NICHE_GUARD_ENABLED=True, NICHE_ANCHORS=["sincron"],
                                NICHE_ADJACENT_TOPICS=[], NICHE_BLOCKED_TOPICS=[],
                                CHANNEL_KEYWORDS=[], SEO_SECONDARY_KEYWORDS=[],
                                TITLE_GOOGD_EXAMPLES=[], SEO_PRIMARY_KEYWORD="")
    ch["_db_path"] = store.db_path
    ch["_target_map"] = {}
    demoted = engine._demote_existing_ready(store, ch)
    assert demoted == 1
    assert store.get_idea(idea_id)["status"] == "REJECTED"
    # READY sin dossier evaluado (versión anterior) → LEGACY_UNVERIFIED
    assert store.get_idea(idea_id)["reject_reason"] == "LEGACY_UNVERIFIED"


def test_demote_evaluated_offniche_ready(store):
    from pipeline.ideas import engine
    from tests.test_ideas_engine import _channel, _seed_cluster
    cid = _seed_cluster(store, "Does the topology of configuration space imply zeros?")
    ch = _channel(store)
    idea_id = store.upsert_idea({
        "channel_id": 1, "cluster_id": cid, "format": "long", "title": "Off niche title",
        "summary": "", "status": "READY", "fingerprint": "bbbb",
        "dossier": {"eval": {"confidence": "medium"}}})
    from types import SimpleNamespace
    ch["cfg"] = SimpleNamespace(NICHE_GUARD_ENABLED=True, NICHE_ANCHORS=["sincron"],
                                NICHE_ADJACENT_TOPICS=[], NICHE_BLOCKED_TOPICS=[],
                                CHANNEL_KEYWORDS=[], SEO_SECONDARY_KEYWORDS=[],
                                TITLE_GOOGD_EXAMPLES=[], SEO_PRIMARY_KEYWORD="")
    ch["_db_path"] = store.db_path
    ch["_target_map"] = {}
    assert engine._demote_existing_ready(store, ch) == 1
    assert store.get_idea(idea_id)["reject_reason"] == "OUT_OF_SCOPE_CHANNEL"
