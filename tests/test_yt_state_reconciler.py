"""Unit tests for the shorts real-publication reconciler (v48).

Covers:
- classify_video_visibility: yt-dlp classification (public/private/age/removed)
- _migrate_v48: adds derived columns idempotently
- reconcile_recent_shorts: updates yt_visibility, sets published_at when public,
  and raises a 'short_publish_stuck' alert for private shorts past publish_at.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
import yt_dlp

from api.services import yt_state_reconciler as rec
from database.db_extended import _migrate_v48


# ── classify_video_visibility ───────────────────────────────────
class _FakeYDL:
    def __init__(self, result=None, error_msg=""):
        self._result = result
        self._error_msg = error_msg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, *a, **k):
        if self._error_msg:
            raise Exception(self._error_msg)
        return self._result


@pytest.mark.parametrize("err,expected", [
    ("", "public"),
    ("ERROR: Private video. Sign in if you've been granted access", "private"),
    ("ERROR: Sign in to confirm your age. This video may be inappropriate", "age_restricted"),
    ("ERROR: Video unavailable. This video isn't available anymore", "unavailable"),
    ("ERROR: This video has been removed for violating YouTube's Terms", "removed"),
    ("ERROR: some weird network thing", "error"),
])
def test_classify(monkeypatch, err, expected):
    if err:
        monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda *a, **k: _FakeYDL(error_msg=err))
    else:
        monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda *a, **k: _FakeYDL(result={"title": "x"}))
    assert rec.classify_video_visibility("ABC123") == expected


# ── migration ───────────────────────────────────────────────────
def test_migrate_v48_idempotent():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE shorts (id INTEGER PRIMARY KEY, status TEXT)")
    _migrate_v48(conn, logging.getLogger("test"))
    cols = {r[1] for r in conn.execute("PRAGMA table_info('shorts')")}
    for c in ("publish_at", "yt_visibility", "yt_checked_at", "yt_checked_source"):
        assert c in cols, f"missing column {c}"
    _migrate_v48(conn, logging.getLogger("test"))  # idempotent
    conn.close()


# ── reconciler with a fake DB ───────────────────────────────────
class FakeDB:
    def __init__(self, shorts, channels, feed_map=None):
        self.shorts = shorts
        self.channels = channels
        self.feed_map = feed_map or {}
        self.writes = []

    def _connect(self):
        return _Ctx(self)

    def _execute_write(self, sql, params):
        self.writes.append((sql, params))

    def set_system_state(self, key, value):
        pass


class _Ctx:
    def __init__(self, fake):
        self.fake = fake

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        low = sql.lower()
        if "from shorts" in low:
            return _Rows(self.fake.shorts)
        if "from channels" in low:
            if params and params[0] is not None:
                return _Rows([c for c in self.fake.channels if c.get("id") == params[0]])
            return _Rows(self.fake.channels)
        return _Rows([])


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


def _short(short_id, channel_id, yt_id, visibility="", publish_at=None, published_at=None, checked_at=None, status="published"):
    return {
        "id": short_id, "channel_id": channel_id, "youtube_id": yt_id,
        "status": status, "publish_at": publish_at, "published_at": published_at,
        "yt_visibility": visibility, "yt_checked_at": checked_at,
    }


def test_reconcile_public_sets_published_at(monkeypatch):
    now = datetime.now(timezone.utc)
    shorts = [_short(1, 5, "AAA", visibility="scheduled", publish_at=now.isoformat(), status="scheduled")]
    db = FakeDB(shorts=shorts, channels=[{"id": 5, "yt_channel_id": "UCx"}], feed_map={5: {"AAA": now.isoformat()}})
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "public")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {"AAA": now.isoformat()})
    summary = rec.reconcile_recent_shorts(db)
    assert summary["public"] == 1
    # scheduled → published + actual_published_at set
    write = [w for w in db.writes if "actual_published_at" in w[0]]
    assert write, "expected status/actual_published_at update"
    params = write[-1][1]
    assert params[0] == "published", "scheduled short confirmed public should flip to published"
    assert params[5] is not None, "actual_published_at should be set when public"


def test_reconcile_downgrades_published_to_scheduled_when_private(monkeypatch):
    """BD decía published pero YT aún lo tiene privado → degradar a scheduled."""
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    shorts = [_short(4, 5, "DDD", visibility="", publish_at=future, status="published")]
    db = FakeDB(shorts=shorts, channels=[{"id": 5, "yt_channel_id": "UCx"}], feed_map={})
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "private")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {})
    rec.reconcile_recent_shorts(db)
    write = [w for w in db.writes if "actual_published_at" in w[0]]
    assert write, "expected a status update"
    params = write[-1][1]
    assert params[0] == "scheduled", "published-but-still-private short should degrade to scheduled"
    assert params[5] is None, "actual_published_at stays NULL while not public"


def test_reconcile_keeps_scheduled_while_future_publish(monkeypatch):
    """PublishAt futuro y YT privado → se mantiene scheduled (no published, no alerta)."""
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    shorts = [_short(5, 5, "EEE", visibility="", publish_at=future, status="scheduled")]
    db = FakeDB(shorts=shorts, channels=[{"id": 5, "yt_channel_id": "UCx", "slug": "canal4"}], feed_map={})
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "private")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {})
    summary = rec.reconcile_recent_shorts(db)
    write = [w for w in db.writes if "actual_published_at" in w[0]]
    assert write, "expected a status update"
    assert write[-1][1][0] == "scheduled"
    assert summary["stuck"] == 0, "future publish_at must not trigger stuck alert"


def test_reconcile_stuck_private_alerts(monkeypatch):
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    shorts = [_short(2, 5, "BBB", visibility="scheduled", publish_at=past, status="scheduled")]
    db = FakeDB(shorts=shorts, channels=[{"id": 5, "yt_channel_id": "UCx", "slug": "canal4"}], feed_map={})
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "private")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {})

    captured = {}
    def fake_alert(db_, **kwargs):
        captured.update(kwargs)
        return 1
    monkeypatch.setattr("api.services.lifecycle_monitor.create_alert", fake_alert)

    summary = rec.reconcile_recent_shorts(db)
    assert summary["stuck"] == 1
    assert captured.get("alert_type") == rec.ALERT_TYPE_STUCK


def test_reconcile_skips_recently_checked(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    shorts = [_short(3, 5, "CCC", visibility="private", checked_at=now)]
    db = FakeDB(shorts=shorts, channels=[{"id": 5, "yt_channel_id": "UCx"}], feed_map={})
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "public")
    summary = rec.reconcile_recent_shorts(db)
    assert summary["checked"] == 0  # cooldown respected


# ── long-form visibility mismatch: ack quirúrgico por vídeo ─────
class _VideosDB:
    """sqlite in-memory con la tabla `videos` mínima para reconcile_recent_videos."""

    def __init__(self, ack):
        import sqlite3

        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE videos (
                 id INTEGER PRIMARY KEY, channel_id INTEGER, yt_video_id TEXT,
                 status TEXT, privacy_status TEXT, yt_visibility TEXT,
                 yt_checked_at TEXT, yt_checked_source TEXT, titulo_final TEXT,
                 uploaded_at TEXT, created_at TEXT)"""
        )
        self.conn.execute(
            "INSERT INTO videos (id, channel_id, yt_video_id, status, privacy_status, uploaded_at) "
            "VALUES (2424, 3, '_WGQO1utSXs', 'published', 'public', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.conn.commit()
        self._ack = ack

    def _connect(self):
        return self.conn

    def get_system_state(self, key):
        if key == rec.ACK_KEY:
            return json.dumps(self._ack)
        return None


def _run_longform_mismatch(monkeypatch, ack):
    db = _VideosDB(ack)
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "age_restricted")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {})
    calls = []
    monkeypatch.setattr(
        "api.services.lifecycle_monitor.emit_alert",
        lambda db_, **kw: calls.append(kw) or 1,
    )
    summary = rec.reconcile_recent_videos(db)
    return summary, calls


def test_longform_mismatch_acked_does_not_alert(monkeypatch):
    summary, calls = _run_longform_mismatch(monkeypatch, [2424])
    assert summary["alerts"] == 0
    assert calls == [], "un mismatch aceptado por el operador no debe alertar"


def test_longform_mismatch_without_ack_alerts(monkeypatch):
    summary, calls = _run_longform_mismatch(monkeypatch, [])
    assert summary["alerts"] == 1
    assert calls and calls[0]["alert_type"] == rec.ALERT_TYPE_LONGFORM_MISMATCH


class _IntentionalVideosDB:
    def __init__(self):
        import sqlite3

        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE videos (
                 id INTEGER PRIMARY KEY, channel_id INTEGER, yt_video_id TEXT,
                 status TEXT, privacy_status TEXT, yt_visibility TEXT,
                 yt_checked_at TEXT, yt_checked_source TEXT, titulo_final TEXT,
                 uploaded_at TEXT, created_at TEXT, error_message TEXT,
                 progress_phase TEXT, source_mode TEXT)"""
        )
        self.conn.execute(
            """INSERT INTO videos (id, channel_id, yt_video_id, status, privacy_status,
                   uploaded_at, error_message, progress_phase, source_mode)
               VALUES (4020, 3, 'DUP4020', 'deleted_on_yt', 'public', ?,
                       'Deleted as duplicate of canonical video on 2026-12-01',
                       'cleanup_duplicate', 'original')""",
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.conn.commit()

    def _connect(self):
        return self.conn

    def get_system_state(self, key):
        return None


def test_reconcile_does_not_recreate_mismatch_for_intentional_duplicate(monkeypatch):
    db = _IntentionalVideosDB()
    monkeypatch.setattr(rec, "classify_video_visibility", lambda yt: "removed")
    monkeypatch.setattr(rec, "_feed_public_ids", lambda db_, cid: {})
    calls = []
    monkeypatch.setattr(
        "api.services.lifecycle_monitor.emit_alert",
        lambda db_, **kw: calls.append(kw) or 1,
    )
    summary = rec.reconcile_recent_videos(db)
    assert summary["checked"] == 1
    assert summary["alerts"] == 0
    assert calls == []
