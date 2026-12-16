"""Regresión: reparto del backlog de shorts y publicación vs generación (dic 2026)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest


def _db(tmp_path):
    from database.db import init_db
    from database.db_extended import migrate_v2, ExtendedDatabase

    path = tmp_path / "fix.db"
    init_db(str(path))
    migrate_v2(str(path))
    db = ExtendedDatabase(str(path))
    with db._connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO channels (id, name, slug, config_json, active) "
            "VALUES (1, 'canal2', 'canal2', '{}', 1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO channel_delivery_state "
            "(channel_id, state, override_json) VALUES "
            "(1, 'normal', '{\"native_shorts_per_day\": 3,"
            " \"public_videos_per_day\": 2, \"longform_generation_per_day\": 1}')"
        )
        conn.commit()
    return db


def _franjas(db, count=5):
    with db._connect() as conn:
        for i, h in enumerate((3, 13, 19, 10, 22)[:count], start=1):
            conn.execute(
                """INSERT INTO optimal_publish_slots
                   (channel_id, content_type, target_hour, target_minute,
                    slot_rank, timezone)
                   VALUES (1, 'short', ?, 7, ?, 'Europe/Madrid')""",
                (h, i),
            )
        conn.commit()


def _short(db, status="generated", ident=0):
    with db._connect() as conn:
        cur = conn.execute(
            """INSERT INTO shorts
               (channel_id, type, status, title, file_path)
               VALUES (1, 'native', ?, ?, ?)""",
            (status, f"short-{ident}", f"output/{ident}.mp4"),
        )
        conn.commit()
        return int(cur.lastrowid)


def _generated_slot(db, short_id, when, status="generated"):
    with db._connect() as conn:
        cur = conn.execute(
            """INSERT INTO shorts_planned_slots
               (channel_id, date_key, scheduled_at, target_upload_at,
                target_publish_at, short_type, status, short_id, slot_rank)
               VALUES (1, ?, ?, ?, ?, 'native', ?, ?, 1)""",
            (when[:10], when, when, when, status, short_id),
        )
        conn.commit()
        return int(cur.lastrowid)


def test_redistribute_backlog_spreads_across_days(tmp_path):
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    _franjas(db)
    now = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    stale = (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    ids = []
    for i in range(7):
        sid = _short(db, "generated", i)
        ids.append(_generated_slot(db, sid, stale))

    # Slot fantasma: su short ya está cancelado.
    cancelled_sid = _short(db, "cancelled", 99)
    phantom = _generated_slot(db, cancelled_sid, stale)

    res = ss.redistribute_backlog_shorts_slots(db, now=now, stale_after_min=10)

    assert res["cancelled_orphans"] == 1
    assert res["retimed"] == 7

    with db._connect() as conn:
        rows = conn.execute(
            """SELECT status, target_publish_at, date_key
               FROM shorts_planned_slots
               WHERE id IN ({})""".format(",".join("?" * len(ids))),
            ids,
        ).fetchall()
        phantom_row = conn.execute(
            "SELECT status FROM shorts_planned_slots WHERE id=?", (phantom,)
        ).fetchone()
    assert phantom_row["status"] == "cancelled"

    per_day = {}
    for row in rows:
        assert datetime.strptime(
            str(row["target_publish_at"])[:19], "%Y-%m-%d %H:%M:%S"
        ) > now.replace(tzinfo=None)
        per_day.setdefault(row["date_key"], 0)
        per_day[row["date_key"]] += 1
    # Nunca más de `cap` (3) por día.
    assert all(n <= 3 for n in per_day.values()), per_day
    # El reparto usa días distintos (no todo apilado en uno).
    assert len(per_day) >= 3, per_day


def test_redistribute_keeps_fresh_due_slot(tmp_path):
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    _franjas(db)
    now = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
    sid = _short(db, "generated", 1)
    _generated_slot(db, sid, fresh)

    res = ss.redistribute_backlog_shorts_slots(db, now=now, stale_after_min=10)
    assert res["retimed"] == 0
    with db._connect() as conn:
        row = conn.execute(
            "SELECT target_publish_at FROM shorts_planned_slots WHERE short_id=?",
            (sid,),
        ).fetchone()
    assert str(row["target_publish_at"]).startswith(fresh)


def test_get_queued_shorts_includes_orphan_without_slot(tmp_path):
    db = _db(tmp_path)
    sid = _short(db, "generated", 7)
    queued = db.get_queued_shorts(1, limit=1, due_only=True)
    assert [q["id"] for q in queued] == [sid]


def test_publication_cap_is_not_generation_cap(tmp_path):
    from api.services.planning_service import _resolve_publication_per_day

    db = _db(tmp_path)
    # canal2: generación 1/día, publicación 2/día → manda publicación.
    value = _resolve_publication_per_day(
        {"channel_id": 1}, "2026-10-20", db=db,
    )
    assert value == 2


def test_choose_franjas_keeps_best_and_rotates(tmp_path):
    from datetime import date
    from api.services.publish_allocator import Franja, _choose_franjas

    franjas = [Franja(19, 7, 1), Franja(13, 7, 2), Franja(3, 7, 3),
               Franja(10, 7, 4), Franja(22, 7, 5)]
    tz = timezone.utc
    day0 = date(2026, 10, 20)
    day1 = date(2026, 10, 21)
    pick0 = _choose_franjas(franjas, 3, tz, day0, [], soft_busy=False)
    pick1 = _choose_franjas(franjas, 3, tz, day1, [], soft_busy=False)
    assert pick0[0].rank == 1  # la mejor franja siempre
    assert pick1[0].rank == 1
    # El resto rota por días para usar las 5 a lo largo de la semana.
    assert {f.rank for f in pick0} != {f.rank for f in pick1}


def test_realign_backlog_uses_current_franjas_and_keeps_days(tmp_path):
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    _franjas(db)
    now = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    ids = []
    for i in range(3):
        sid = _short(db, "generated", 100 + i)
        ids.append(_generated_slot(db, sid, "2026-10-20 09:00:00"))
    for i in range(3):
        sid = _short(db, "generated", 200 + i)
        ids.append(_generated_slot(db, sid, "2026-10-21 09:03:00"))

    res = ss.realign_backlog_shorts_slots(db, now=now)
    assert res["realigned"] == 6

    franja_minutes = {(1, 7), (11, 7), (17, 7), (8, 7), (20, 7)}
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT id, date_key, target_publish_at FROM shorts_planned_slots "
            "WHERE id IN ({}) ORDER BY id".format(",".join("?" * len(ids))),
            ids,
        ).fetchall()
    per_day = {}
    for row in rows:
        when = datetime.strptime(str(row["target_publish_at"])[:19],
                                 "%Y-%m-%d %H:%M:%S")
        assert (when.hour, when.minute) in franja_minutes, (when.hour, when.minute)
        per_day[row["date_key"]] = per_day.get(row["date_key"], 0) + 1
    assert per_day.get("2026-10-20") == 3
    assert per_day.get("2026-10-21") == 3


def test_realign_cancels_completed_future_published(tmp_path):
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    _franjas(db)
    with db._connect() as conn:
        cur = conn.execute(
            """INSERT INTO shorts
               (channel_id, type, status, title, file_path, youtube_id, published_at)
               VALUES (1, 'native', 'published', 'x', 'output/x.mp4', 'yt1',
                       '2026-10-19 10:00:00')"""
        )
        sid = cur.lastrowid
        conn.execute(
            """INSERT INTO shorts_planned_slots
               (channel_id, date_key, scheduled_at, target_upload_at,
                target_publish_at, short_type, status, short_id, slot_rank)
               VALUES (1, '2099-01-01', '2099-01-01 09:00:00',
                       '2099-01-01 09:00:00', '2099-01-01 23:00:00',
                       'native', 'completed', ?, 1)""",
            (sid,),
        )
        conn.commit()

    res = ss.realign_backlog_shorts_slots(
        db, now=datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc),
    )
    assert res["cancelled_completed"] == 1
    with db._connect() as conn:
        row = conn.execute(
            "SELECT status FROM shorts_planned_slots WHERE short_id=?", (sid,)
        ).fetchone()
    assert row["status"] == "cancelled"


def test_stable_minute_is_deterministic():
    from api.services.optimal_slots_calculator import _stable_minute

    assert _stable_minute(3, 12) == _stable_minute(3, 12)
    assert 0 <= _stable_minute(3, 12) <= 59


def test_due_queue_does_not_head_of_line_block_on_orphan(tmp_path):
    """Un huérfano (sin franja) no debe ir antes que un due con franja real.

    Incidente canal5 (dic 2026): 11 shorts sin slot, ordenados por created_at,
    iban primero en `due_only`; la válvula cogía 1, lo retenía (sin franja) y
    el resto de la cola no se intentaba nunca.
    """
    db = _db(tmp_path)
    now = datetime.now(timezone.utc)
    orphan = _short(db, "generated", 1)
    due_sid = _short(db, "generated", 2)
    _generated_slot(db, due_sid, (now - timedelta(minutes=1)).strftime(
        "%Y-%m-%d %H:%M:%S"))
    # El huérfano es más antiguo que la franja due.
    with db._connect() as conn:
        conn.execute(
            "UPDATE shorts SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S"), orphan),
        )
        conn.commit()

    queued = db.get_queued_shorts(1, limit=1, due_only=True)
    assert [q["id"] for q in queued] == [due_sid]
    assert queued[0]["slot_id"] is not None


def test_redistribute_assigns_slot_to_orphan_generated_short(tmp_path):
    """Un short generado sin slot recibe franja y se reparte (no queda atrapado)."""
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    _franjas(db)
    now = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
    sid = _short(db, "generated", 1)

    res = ss.redistribute_backlog_shorts_slots(db, now=now, stale_after_min=10)

    assert res["orphan_slots_created"] == 1
    assert res["retimed"] == 1
    with db._connect() as conn:
        row = conn.execute(
            """SELECT status, target_publish_at FROM shorts_planned_slots
               WHERE short_id = ?""",
            (sid,),
        ).fetchone()
    assert row["status"] == "generated"
    assert datetime.strptime(
        str(row["target_publish_at"])[:19], "%Y-%m-%d %H:%M:%S"
    ) > now.replace(tzinfo=None)


def test_promote_backlog_into_due_slot_fills_todays_gap(tmp_path):
    """Con drenaje activo, un short de la cola (franja futura) cubre el hueco de hoy."""
    from api.services import shorts_scheduler as ss

    db = _db(tmp_path)
    now = datetime.now(timezone.utc)
    future = (now + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    past = (now - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

    sid = _short(db, "generated", 1)
    future_slot = _generated_slot(db, sid, future)
    with db._connect() as conn:
        cur = conn.execute(
            """INSERT INTO shorts_planned_slots
               (channel_id, date_key, scheduled_at, target_upload_at,
                target_publish_at, short_type, status, slot_rank)
               VALUES (1, ?, ?, ?, ?, 'native', 'pending', 1)""",
            (past[:10], past, past, past),
        )
        pending_slot = int(cur.lastrowid)
        conn.commit()

    assert ss._promote_backlog_into_due_slot(1, db) is True

    with db._connect() as conn:
        moved = conn.execute(
            "SELECT target_publish_at, status FROM shorts_planned_slots WHERE id=?",
            (future_slot,),
        ).fetchone()
        pend = conn.execute(
            "SELECT status FROM shorts_planned_slots WHERE id=?",
            (pending_slot,),
        ).fetchone()
    assert moved["status"] == "generated"
    assert datetime.strptime(
        str(moved["target_publish_at"])[:19], "%Y-%m-%d %H:%M:%S"
    ) <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=1)
    assert pend["status"] == "cancelled"
    # Sin otro hueco due, no hace nada.
    assert ss._promote_backlog_into_due_slot(1, db) is False
