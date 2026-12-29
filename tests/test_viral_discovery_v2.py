"""Tests de Discovery v2 (dic-2026): velocidad, umbral por edad, conocidos.

Antes el descubrimiento viral ordenaba por vistas TOTALES y recortaba a
max_candidates*2 ANTES de deduplicar: los 20 huecos los ocupaban siempre los
mismos clásicos históricos (ya usados) y no se llegaba nunca a vídeos nuevos.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from scrapers.youtube_viral import YouTubeViralScraper


def _scraper(**over):
    s = YouTubeViralScraper(config=None)
    s.keywords_eng = ["mystery", "ancient history"]
    s._cached_candidates = []
    s._last_search_time = 0.0
    for k, v in over.items():
        setattr(s, k, v)
    return s


# ── scoring ───────────────────────────────────────────────────────
def test_viral_score_velocity_beats_old_blockbuster():
    s = _scraper(scoring_mode="velocity")
    new_small = s._viral_score(200_000, 5 * 24)        # 40k/día
    old_blockbuster = s._viral_score(11_000_000, 4 * 365 * 24)  # ~7.5k/día
    assert new_small > old_blockbuster


def test_viral_score_legacy_views_mode():
    s = _scraper(scoring_mode="views")
    assert s._viral_score(11_000_000, 48) == 11_000_000
    assert s._viral_score(200_000, 48) == 200_000


def test_min_views_by_age_table():
    s = _scraper(scoring_mode="velocity")
    s.min_views_by_age = ((30, 50_000), (180, 150_000), (730, 400_000), (None, 1_000_000))
    assert s._min_views_for_age_days(10) == 50_000
    assert s._min_views_for_age_days(60) == 150_000
    assert s._min_views_for_age_days(400) == 400_000
    assert s._min_views_for_age_days(5000) == 1_000_000


def test_min_views_by_age_legacy_uses_fixed_min():
    s = _scraper(scoring_mode="views")
    s.min_views = 500_000
    assert s._min_views_for_age_days(10) == 500_000


# ── conocidos antes de recortar ──────────────────────────────────
def test_known_ids_excluded_before_truncation(monkeypatch):
    s = _scraper(max_candidates=3, max_queries=1, date_sort=False)
    s._known_ids = {f"known{i}" for i in range(25)}

    def _fake_parse(raw):
        return {
            "video_id": raw["id"], "title": raw["id"], "url": f"https://www.youtube.com/watch?v={raw['id']}",
            "views": raw["views"], "viral_score": raw["views"] / 10.0,
            "hours_since_pub": 100.0, "date_verified": True, "upload_date": "20261201",
            "duration_sec": 1200, "channel_name": "c", "description": "",
            "thumbnail_url": "", "date_unverified": False,
        }

    monkeypatch.setattr(s, "_build_queries", lambda: ["q"])
    monkeypatch.setattr(s, "_search_youtube", lambda q, n=15, date_sort=False: [
        {"id": f"known{i}", "views": 9_000_000} for i in range(25)
    ] + [{"id": f"new{i}", "views": 500_000 - i} for i in range(5)])
    monkeypatch.setattr(s, "_parse_ytdlp_result", _fake_parse)

    out = s._discover_candidates(force_refresh=True)
    ids = [c["video_id"] for c in out]
    assert ids and all(i.startswith("new") for i in ids)
    assert len(ids) == 3  # los nuevos, ordenados por score, no los conocidos


def test_discovery_also_queries_date_sorted(monkeypatch):
    s = _scraper(max_queries=1)
    s.date_sort = True
    calls = []

    def _fake_search(q, n=15, date_sort=False):
        calls.append((q, n, date_sort))
        return []

    monkeypatch.setattr(s, "_build_queries", lambda: ["q"])
    monkeypatch.setattr(s, "_search_youtube", _fake_search)
    s._discover_candidates(force_refresh=True)
    assert any(c[2] is True for c in calls), "debe lanzar también ytsearchdate"
    assert all(c[1] == s.results_per_query for c in calls)


def test_search_youtube_uses_ytsearchdate_prefix(monkeypatch):
    s = _scraper(slug="canal2", canal="canal2")
    seen = {}

    class _P:
        stdout = ""
        stderr = ""
        returncode = 1

    def _fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return _P()

    monkeypatch.setattr("scrapers.youtube_viral.subprocess.run", _fake_run)
    monkeypatch.setattr("scrapers.youtube_viral.time.sleep", lambda *a: None)
    s._search_youtube("mystery", 7, date_sort=True)
    assert seen["cmd"][1] == "ytsearchdate7:mystery"
    s._search_youtube("mystery", 7)
    assert seen["cmd"][1] == "ytsearch7:mystery"


# ── rotación de consultas ────────────────────────────────────────
def test_query_rotation_is_deterministic_per_day():
    s = _scraper(max_queries=4)
    s.keywords_eng = ["mystery", "ancient history", "lost cities", "sea stories"]
    s.query_rotation = True
    a = s._build_queries()
    b = s._build_queries()
    assert a == b  # mismo día+canal → mismo orden
    assert len(a) == 4


def test_load_known_video_ids_parses_urls():
    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            return SimpleNamespace(fetchall=lambda: [
                {"url": "https://www.youtube.com/watch?v=abcDEF12345"},
                {"url": "https://youtu.be/zzzYYY98765"},
                {"url": "https://www.youtube.com/shorts/shortID1234"},
                {"url": ""},
            ])

    class _Db:
        def _connect(self):
            return _Conn()

    s = _scraper()
    ids = s.load_known_video_ids(_Db())
    assert ids == {"abcDEF12345", "zzzYYY98765", "shortID1234"}


# ── seed desde ideas ────────────────────────────────────────────
def test_seed_from_ideas_adds_queries(monkeypatch):
    s = _scraper(max_queries=4)
    s.seed_from_ideas = True

    import pipeline.ideas.selector as _sel
    monkeypatch.setattr(_sel, "ready_ideas",
                        lambda store, cid, limit=5: [
                            {"title": "Caso del faro", "working_title": "Caso del faro"}])

    seen_queries = []

    def _fake_discover(queries, *a, **k):
        seen_queries.extend(queries)
        return []

    monkeypatch.setattr(s, "_discover_with_queries", _fake_discover)
    monkeypatch.setattr(s, "_get_genre_queries", lambda: [])
    monkeypatch.setattr("pipeline.viral_query_builder.build_expanded_queries",
                        lambda **k: [])
    monkeypatch.setattr("pipeline.viral_query_builder.build_natural_language_queries",
                        lambda **k: [])

    class _Db:
        db_path = None

        def get_channel_by_slug(self, slug):
            return {"id": 1}

        def _connect(self):
            return SimpleNamespace(
                __enter__=lambda self_: self_, __exit__=lambda *a: False,
                execute=lambda *a, **k: SimpleNamespace(fetchall=lambda: []))

    s.discover_multi_strategy(db=_Db())
    assert "Caso del faro documentary" in seen_queries
