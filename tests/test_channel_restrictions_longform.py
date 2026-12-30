"""Regresiones: channel-restrictions incluye restricciones de long-form."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import api.routers.system as system_router
import api.services.channel_policy as channel_policy
import api.services.gradual_resume as gradual_resume
import api.services.spam_mitigation as spam_mitigation
from database import db_extended


class _RestrictionsDB:
    def __init__(self, videos):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE shorts (
                id INTEGER PRIMARY KEY, channel_id INTEGER, youtube_id TEXT,
                title TEXT, status TEXT, published_at TEXT, publish_at TEXT,
                yt_visibility TEXT, yt_checked_at TEXT
            );
            CREATE TABLE videos (
                id INTEGER PRIMARY KEY, channel_id INTEGER, canal TEXT,
                yt_video_id TEXT, titulo_final TEXT, status TEXT,
                uploaded_at TEXT, published_at TEXT, target_public_at TEXT,
                yt_visibility TEXT, yt_checked_at TEXT, error_message TEXT,
                progress_phase TEXT, source_mode TEXT
            );
            """
        )
        self.conn.executemany(
            """INSERT INTO videos (id, channel_id, canal, yt_video_id, titulo_final,
                   status, uploaded_at, published_at, target_public_at,
                   yt_visibility, yt_checked_at, error_message, progress_phase, source_mode)
               VALUES (?, 6, 'canal6', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            videos,
        )
        self.conn.commit()
        self.state = {}

    def _connect(self):
        return self.conn

    def get_channels(self, active_only=False):
        return [{"id": 6, "slug": "canal6", "name": "Canal 6"}]

    def get_system_state(self, key):
        return self.state.get(key)


def _run(monkeypatch, videos):
    now = datetime.now(timezone.utc).isoformat()
    db = _RestrictionsDB(videos)
    monkeypatch.setattr(db_extended, "ExtendedDatabase", lambda *a, **k: db)
    monkeypatch.setattr(spam_mitigation, "build_spam_situation", lambda cid, db: {})
    monkeypatch.setattr(gradual_resume, "resume_status_detailed", lambda: [])
    monkeypatch.setattr(channel_policy, "get_channel_delivery_state", lambda cid, db: "normal")
    monkeypatch.setattr(
        channel_policy, "resolve_channel_policy_values",
        lambda cid, db=None: {"public_longform_per_day": 2, "public_shorts_per_day": 3},
    )
    return system_router.channel_restrictions(), now


def test_longform_age_restricted_and_removed_enter_arrays_and_verdict(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    videos = [
        (100, "yt-age", "Vídeo con edad", "published", now, None, None,
         "age_restricted", now, "", "", "original"),
        (101, "yt-rm", "Vídeo borrado", "published", now, None, None,
         "removed", now, "", "", "original"),
    ]
    resp, _ = _run(monkeypatch, videos)
    ch = resp["channels"][0]
    yt = ch["youtube"]
    assert [v["youtube_id"] for v in yt["age_restricted"]] == ["yt-age"]
    assert [v["youtube_id"] for v in yt["removed"]] == ["yt-rm"]
    types = {d["type"] for d in yt["discrepancies"]}
    assert "bd_published_yt_age_restricted" in types
    assert "bd_published_yt_removed" in types
    assert ch["verdict"]["severity"] == "critical"
    assert ch["verdict"]["label"] == "Posible eliminación en YouTube"
    # Contrato: arrays y campos esperados por el frontend siguen presentes.
    for key in ("shorts", "videos", "age_restricted", "removed", "discrepancies"):
        assert isinstance(yt[key], list)
    assert yt["checked_at"] == now


def test_intentional_duplicate_does_not_create_longform_alert(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    videos = [
        (4020, "yt-dup", "Duplicado canónico", "deleted_on_yt", now, now, None,
         "removed", now,
         "Deleted as duplicate of canonical video on 2026-12-01",
         "cleanup_duplicate", "original"),
    ]
    resp, _ = _run(monkeypatch, videos)
    ch = resp["channels"][0]
    yt = ch["youtube"]
    assert yt["removed"] == []
    assert yt["discrepancies"] == []
    assert ch["verdict"]["severity"] == "ok"


def test_longform_only_age_restriction_without_discrepancy_still_critical(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    videos = [
        (100, "yt-age", "Vídeo con edad", "uploaded_private", now, None, now,
         "age_restricted", now, "", "", "original"),
    ]
    resp, _ = _run(monkeypatch, videos)
    ch = resp["channels"][0]
    assert [v["youtube_id"] for v in ch["youtube"]["age_restricted"]] == ["yt-age"]
    assert ch["verdict"]["severity"] == "critical"
