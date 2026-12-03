"""Regresión: el repack long-form debe publicar EN la franja óptima (hora+minuto)."""

from __future__ import annotations

import datetime as dt
import json

import pytz

from database.db import init_db
from database.db_extended import ExtendedDatabase, migrate_v2


def _db(tmp_path):
    path = tmp_path / "repack-franja.db"
    init_db(str(path))
    migrate_v2(str(path))
    with ExtendedDatabase(str(path))._connect() as conn:
        conn.execute("DELETE FROM channels")
        conn.execute(
            "INSERT INTO channels (id, name, slug, config_json, active) "
            "VALUES (1, 'One', 'one', ?, 1)",
            (json.dumps({"PUBLISH_TIMEZONE": "Europe/Madrid"}),),
        )
        conn.commit()
    return ExtendedDatabase(str(path))


def test_repack_moves_off_franja_target_into_optimal_franja(tmp_path, monkeypatch):
    db = _db(tmp_path)
    franjas = [(5, 13), (11, 22), (17, 37), (22, 52)]
    tz = pytz.timezone("Europe/Madrid")
    now = dt.datetime.now(dt.timezone.utc)
    tomorrow_local = (now.astimezone(tz) + dt.timedelta(days=1)).replace(
        hour=9, minute=0, second=0, microsecond=0,
    )
    target_utc = tomorrow_local.astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S")
    uploaded = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

    with db._connect() as conn:
        for rank, (h, m) in enumerate(franjas, start=1):
            conn.execute(
                """INSERT INTO optimal_publish_slots
                   (channel_id, content_type, target_hour, target_minute,
                    slot_rank, timezone)
                   VALUES (1, 'long', ?, ?, ?, 'Europe/Madrid')""",
                (h, m, rank),
            )
        conn.execute(
            """INSERT INTO videos
               (channel_id, canal, video_path, status, publish_mode,
                uploaded_at, target_public_at, yt_video_id, is_marathon)
               VALUES (1, 'one', '/tmp/x.mp4', 'uploaded_private', 'scheduled',
                       ?, ?, 'yt1', 0)""",
            (uploaded, target_utc),
        )
        conn.commit()

    import api.services.channel_policy as cp

    def _fake_policy(cid, key, db=None, default=None, **kw):
        return {
            "longform_publish_cap": 2,
            "same_channel_publish_gap_h": 6,
            "max_warmup_hours": 48,
        }.get(key, default)

    monkeypatch.setattr(cp, "policy_value", _fake_policy)

    from pipeline.publish_scheduler import repack_channel_publish_times

    plan = repack_channel_publish_times(
        db, 1, "one", gap_hours=6, prioritize_awaiting=True,
    )
    assert plan, "el repack debió planificar el vídeo"
    allowed = set(franjas)
    for item in plan:
        when = dt.datetime.fromisoformat(item["new_target"]).astimezone(tz)
        assert (when.hour, when.minute) in allowed, (when.hour, when.minute)
        # No debe conservar el 09:00 heredado fuera de franja.
        assert (when.hour, when.minute) != (9, 0)


def test_channel_peak_minutes_reads_optimal_slots(tmp_path):
    db = _db(tmp_path)
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO optimal_publish_slots
               (channel_id, content_type, target_hour, target_minute,
                slot_rank, timezone)
               VALUES (1, 'long', 11, 37, 1, 'Europe/Madrid')"""
        )
        conn.commit()
    from pipeline.publish_scheduler import _channel_peak_minutes

    assert _channel_peak_minutes(db, 1) == {11: 37}
