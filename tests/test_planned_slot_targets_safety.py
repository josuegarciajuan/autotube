"""Regression tests: safe planned_slots target updates (no UNIQUE collisions).

Covers the two writers that failed with
``UNIQUE constraint failed: planned_slots.channel_id,
planned_slots.target_public_at, planned_slots.franja_dup_index``:

* ``publish_repack.apply_publish_repack`` (UPDATE by video_id can touch several
  rows and collide with another active slot / running slot);
* ``optimal_slots_calculator._replan_long_form`` (concurrent writer / running
  slot collision must be resolved atomically).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from database.db import init_db
from database.db_extended import ExtendedDatabase, migrate_v2


def _db(tmp_path, name="planned-targets.db"):
    path = tmp_path / name
    init_db(str(path))
    migrate_v2(str(path))
    db = ExtendedDatabase(str(path))
    with db._connect() as conn:
        conn.execute("DELETE FROM channels")
        conn.execute(
            "INSERT INTO channels (id, name, slug, config_json, active) "
            "VALUES (1, 'One', 'one', ?, 1)",
            (json.dumps({"PUBLISH_TIMEZONE": "Europe/Madrid"}),),
        )
        conn.commit()
    return db


def _insert_video(db, vid, status="awaiting_upload", target=None, yt_id=None,
                  uploaded_at=None):
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO videos
               (id, channel_id, canal, video_path, status, publish_mode,
                target_public_at, yt_video_id, uploaded_at, created_at)
               VALUES (?, 1, 'one', ?, ?, 'scheduled', ?, ?, ?, datetime('now'))""",
            (vid, f"/tmp/v{vid}.mp4", status, target, yt_id, uploaded_at),
        )
        conn.commit()


def _insert_slot(db, *, video_id=None, status="pending", target=None, dup=0,
                 date_key="2030-01-01"):
    with db._connect() as conn:
        cur = conn.execute(
            """INSERT INTO planned_slots
               (channel_id, date_key, scheduled_at, target_public_at,
                status, video_id, franja_dup_index)
               VALUES (1, ?, '2030-01-01 00:00:00', ?, ?, ?, ?)""",
            (date_key, target, status, video_id, dup),
        )
        conn.commit()
        return int(cur.lastrowid)


def _active_rows(db):
    with db._connect() as conn:
        return [
            dict(r) for r in conn.execute(
                """SELECT id, video_id, status, target_public_at,
                          franja_dup_index
                   FROM planned_slots ORDER BY id"""
            )
        ]


def _assert_unique_active(db):
    rows = [
        r for r in _active_rows(db)
        if r["status"] in ("pending", "running") and r["target_public_at"]
    ]
    keys = [
        (r["channel_id"] if "channel_id" in r else 1,
         r["target_public_at"], r["franja_dup_index"])
        for r in rows
    ]
    assert len(keys) == len(set(keys)), keys


def _patch_policy(monkeypatch, pr):
    monkeypatch.setattr(pr, "_policy", lambda db, cid: {
        "same_channel_publish_gap_h": 24,
        "longform_publish_cap": 1,
        "max_warmup_hours": 48,
    })


def test_repack_multiple_slots_same_video_and_foreign_collision(tmp_path, monkeypatch):
    """video1 has 2 pending slots + 1 running; video2's pending slot owns the
    plan target. Repack must not raise UNIQUE, must shift video1 targets,
    preserve running/foreign slots and keep video/slot coherent."""
    import api.services.publish_repack as pr
    import pipeline.publish_scheduler as ps

    db = _db(tmp_path)
    new_target = "2030-02-01T12:00:00+00:00"
    _insert_video(db, 1, target="2030-01-01T10:00:00+00:00")
    _insert_video(db, 2, target=new_target)

    slot_a = _insert_slot(
        db, video_id=1, status="pending", target="2030-01-01T10:00:00+00:00", dup=0)
    slot_b = _insert_slot(
        db, video_id=1, status="pending", target="2030-01-01T11:00:00+00:00", dup=0)
    running = _insert_slot(
        db, video_id=1, status="running", target="2030-01-01T13:00:00+00:00", dup=0)
    foreign = _insert_slot(
        db, video_id=2, status="pending", target=new_target, dup=0)

    plan = [{
        "video_id": 1,
        "status": "awaiting_upload",
        "yt_video_id": "",
        "old_target": "2030-01-01T10:00:00+00:00",
        "new_target": new_target,
        "requires_yt_update": False,
        "adjusted_upload_at": None,
        "uploaded_at": None,
        "scheduled_upload_at": None,
        "is_marathon": False,
        "preserved": False,
    }]
    monkeypatch.setattr(ps, "repack_channel_publish_times", lambda *a, **k: plan)
    monkeypatch.setattr(pr, "_validate_repack_plan", lambda *a, **k: [])
    _patch_policy(monkeypatch, pr)

    result = pr.apply_publish_repack(
        db, 1, "one", dry_run=False, quota_gate=False,
    )

    assert result["db_failed"] == 0, result
    assert result["rescheduled"] == 1, result
    assert result["target_shifted"] == 1, result
    assert result["details"][0]["new_target"] != new_target

    rows = {r["id"]: r for r in _active_rows(db)}
    assert rows[running]["status"] == "running"
    assert rows[running]["target_public_at"] == "2030-01-01T13:00:00+00:00"
    assert rows[foreign]["target_public_at"] == new_target
    # Both pending slots of video1 moved away from the occupied target.
    assert rows[slot_a]["target_public_at"] == result["details"][0]["new_target"]
    assert rows[slot_b]["target_public_at"] not in (
        new_target, rows[slot_a]["target_public_at"])
    assert rows[slot_a]["target_public_at"] != rows[slot_b]["target_public_at"]
    _assert_unique_active(db)

    with db._connect() as conn:
        video_target = conn.execute(
            "SELECT target_public_at FROM videos WHERE id=1"
        ).fetchone()[0]
    assert video_target == rows[slot_a]["target_public_at"]


def test_repack_excludes_item_without_free_target_before_youtube(tmp_path, monkeypatch):
    """When planned_slots has no free target for the item, it is excluded BEFORE
    touching YouTube or the DB."""
    import api.services.publish_repack as pr
    import pipeline.publish_scheduler as ps

    db = _db(tmp_path)
    new_target_dt = datetime(2030, 2, 1, 12, 0, tzinfo=timezone.utc)
    new_target = new_target_dt.isoformat()
    _insert_video(db, 1, status="uploaded_private", yt_id="yt-1",
                  target="2030-01-01T10:00:00+00:00",
                  uploaded_at="2026-12-01 00:00:00")
    moved = _insert_slot(
        db, video_id=1, status="pending", target="2030-01-01T10:00:00+00:00")
    # Occupy new_target and the next 200 3-min shift candidates with running rows.
    for i in range(201):
        target = (new_target_dt + timedelta(minutes=3 * i)).isoformat()
        _insert_slot(db, video_id=None, status="running", target=target, dup=0)

    plan = [{
        "video_id": 1,
        "status": "uploaded_private",
        "yt_video_id": "yt-1",
        "old_target": "2030-01-01T10:00:00+00:00",
        "new_target": new_target,
        "requires_yt_update": True,
        "adjusted_upload_at": None,
        "uploaded_at": "2026-12-01 00:00:00",
        "scheduled_upload_at": None,
        "is_marathon": False,
        "preserved": False,
    }]
    monkeypatch.setattr(ps, "repack_channel_publish_times", lambda *a, **k: plan)
    monkeypatch.setattr(pr, "_validate_repack_plan", lambda *a, **k: [])
    _patch_policy(monkeypatch, pr)

    class _NoYoutube:
        def __init__(self, *a, **k):
            raise AssertionError("YouTube no debe tocarse si no hay destino libre")

    monkeypatch.setattr("pipeline.youtube_uploader.YouTubeUploader", _NoYoutube)

    result = pr.apply_publish_repack(
        db, 1, "one", dry_run=False, quota_gate=False, force_yt=True,
    )

    assert result["target_conflict"] == 1, result
    assert result["yt_attempted"] == 0
    assert result["rescheduled"] == 0
    assert {r["id"]: r["target_public_at"] for r in _active_rows(db)}[moved] == \
        "2030-01-01T10:00:00+00:00"
    with db._connect() as conn:
        assert conn.execute(
            "SELECT target_public_at FROM videos WHERE id=1"
        ).fetchone()[0] == "2030-01-01T10:00:00+00:00"


def test_repack_rolls_back_youtube_on_concurrent_slot_collision(tmp_path, monkeypatch):
    """A conflicting slot inserted after preflight must abort the DB transaction
    and roll YouTube back to the DB's old target (no partial state)."""
    import api.services.publish_repack as pr
    import pipeline.publish_scheduler as ps

    db = _db(tmp_path)
    old_target = "2030-01-15T12:00:00+00:00"
    new_target = "2030-02-01T12:00:00+00:00"
    _insert_video(db, 1, status="uploaded_private", yt_id="yt-1",
                  target=old_target, uploaded_at="2026-12-01 00:00:00")
    slot = _insert_slot(
        db, video_id=1, status="pending", target=old_target)

    plan = [{
        "video_id": 1,
        "status": "uploaded_private",
        "yt_video_id": "yt-1",
        "old_target": old_target,
        "new_target": new_target,
        "requires_yt_update": True,
        "adjusted_upload_at": None,
        "uploaded_at": "2026-12-01 00:00:00",
        "scheduled_upload_at": None,
        "is_marathon": False,
        "preserved": False,
    }]
    monkeypatch.setattr(ps, "repack_channel_publish_times", lambda *a, **k: plan)
    _patch_policy(monkeypatch, pr)

    calls = []

    class _Uploader:
        def __init__(self, *a, **k):
            pass

        def authenticate(self):
            return True

        def set_publish_at(self, yt_id, target):
            calls.append((yt_id, target))
            return {"updated": True}

    monkeypatch.setattr("pipeline.youtube_uploader.YouTubeUploader", _Uploader)

    def _validate_then_insert_collision(*a, **k):
        # Simulates a concurrent writer inserting an active slot at the exact
        # target after preflight and before the DB transaction.
        _insert_slot(db, video_id=None, status="running", target=new_target, dup=0)
        return []

    monkeypatch.setattr(pr, "_validate_repack_plan", _validate_then_insert_collision)

    result = pr.apply_publish_repack(
        db, 1, "one", dry_run=False, quota_gate=False, force_yt=True,
    )

    assert result["db_failed"] == 1, result
    assert result["yt_attempted"] == 1
    assert result["yt_rollback"] == 1, result
    assert result["rescheduled"] == 0
    assert [c[1] for c in calls] == [new_target, old_target]
    # No partial DB state: video and its original slot remain on old_target.
    with db._connect() as conn:
        assert conn.execute(
            "SELECT target_public_at FROM videos WHERE id=1"
        ).fetchone()[0] == old_target
    rows = {r["id"]: r for r in _active_rows(db)}
    assert rows[slot]["target_public_at"] == old_target
    _assert_unique_active(db)


def test_replan_shifts_around_concurrent_running_slot(tmp_path, monkeypatch):
    """Concurrent writer inserts a running slot at the allocated target between
    replan read and write. The centralized helper must shift the pending slot,
    preserve the running target and never raise UNIQUE."""
    import api.services.channel_policy as cp
    import api.services.optimal_slots_calculator as osc

    db = _db(tmp_path)
    today = datetime.now(timezone.utc).date()
    date_key = (today + timedelta(days=1)).isoformat()
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO optimal_publish_slots
               (channel_id, content_type, target_hour, target_minute,
                slot_rank, timezone)
               VALUES (1, 'long', 9, 0, 1, 'Europe/Madrid')"""
        )
        conn.commit()
    old_target = "2030-01-01T08:00:00+00:00"
    slot = _insert_slot(
        db, video_id=None, status="pending", target=old_target, date_key=date_key)

    monkeypatch.setattr(
        cp, "resolve_channel_policy_values",
        lambda cid, db=None, config=None: {
            "longform_publish_cap": 1, "same_channel_publish_gap_h": 24,
        },
    )
    monkeypatch.setattr(
        cp, "policy_value",
        lambda cid, key, db=None, default=None, day=None, **kw: {
            "longform_publish_cap": 1, "same_channel_publish_gap_h": 24,
        }.get(key, default),
    )

    real_assign = osc.assign_franja_slots
    inserted = {}

    def _assign_then_concurrent_running(franjas, day_counts, **kw):
        res = real_assign(franjas, day_counts, **kw)
        iso = res[0].when.astimezone(timezone.utc).isoformat()
        inserted["running_id"] = _insert_slot(
            db, video_id=None, status="running", target=iso, dup=0,
            date_key="2099-01-01",
        )
        inserted["running_target"] = iso
        return res

    monkeypatch.setattr(osc, "assign_franja_slots", _assign_then_concurrent_running)

    updated = osc.OptimalSlotsCalculator(db)._replan_long_form(1)

    assert updated == 1
    rows = {r["id"]: r for r in _active_rows(db)}
    assert rows[slot]["status"] == "pending"
    assert rows[slot]["target_public_at"] != inserted["running_target"]
    assert rows[inserted["running_id"]]["status"] == "running"
    assert rows[inserted["running_id"]]["target_public_at"] == inserted["running_target"]
    _assert_unique_active(db)


def test_replan_resolves_running_target_collision_without_unique_error(tmp_path, monkeypatch):
    """Existing running slot at the allocated target: pending is shifted +3min
    and running stays untouched."""
    import api.services.channel_policy as cp
    import api.services.optimal_slots_calculator as osc

    db = _db(tmp_path)
    today = datetime.now(timezone.utc).date()
    date_key = (today + timedelta(days=1)).isoformat()
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO optimal_publish_slots
               (channel_id, content_type, target_hour, target_minute,
                slot_rank, timezone)
               VALUES (1, 'long', 9, 0, 1, 'Europe/Madrid')"""
        )
        conn.commit()
    pending = _insert_slot(
        db, video_id=None, status="pending", target="2030-01-01T08:00:00+00:00",
        date_key=date_key)
    running = _insert_slot(
        db, video_id=None, status="running", target="2030-01-01T08:00:00+00:00",
        date_key=date_key, dup=1)

    monkeypatch.setattr(
        cp, "resolve_channel_policy_values",
        lambda cid, db=None, config=None: {
            "longform_publish_cap": 1, "same_channel_publish_gap_h": 24,
        },
    )
    monkeypatch.setattr(
        cp, "policy_value",
        lambda cid, key, db=None, default=None, day=None, **kw: {
            "longform_publish_cap": 1, "same_channel_publish_gap_h": 24,
        }.get(key, default),
    )

    # Force the allocator to propose the running target.
    class _Slot:
        def __init__(self, when):
            self.when = when
            self.duplicate_index = 0

    def _forced_assign(franjas, day_counts, **kw):
        when = datetime.now(ZoneInfo("Europe/Madrid")).replace(
            hour=9, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return [_Slot(when)]

    from zoneinfo import ZoneInfo
    monkeypatch.setattr(osc, "assign_franja_slots", _forced_assign)

    # Make the running slot sit on the exact allocated target.
    target_local = (
        datetime.now(ZoneInfo("Europe/Madrid")).replace(
            hour=9, minute=0, second=0, microsecond=0) + timedelta(days=1)
    ).astimezone(timezone.utc).isoformat()
    with db._connect() as conn:
        conn.execute(
            "UPDATE planned_slots SET target_public_at = ? WHERE id = ?",
            (target_local, running),
        )
        conn.commit()

    updated = osc.OptimalSlotsCalculator(db)._replan_long_form(1)

    assert updated == 1
    rows = {r["id"]: r for r in _active_rows(db)}
    assert rows[running]["status"] == "running"
    assert rows[running]["target_public_at"] == target_local
    assert rows[pending]["target_public_at"] != target_local
    _assert_unique_active(db)
