"""Modo drenaje de long-forms (nov 2026).

Cuando la cola de un canal supera el techo, su generación normal de long-forms
se pausa (el hueco queda para los maratones) y solo vuelve cuando la cola baja
del suelo. Las subidas y los shorts no se tocan.
"""

import json
import sqlite3

import pytest

from database.db import init_db
from database.db_extended import ExtendedDatabase, migrate_v2
from api.services import longform_drain as ld


def _db(tmp_path, *, longs=0, marathons=0):
    path = tmp_path / "drain.db"
    init_db(str(path))
    migrate_v2(str(path))
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            "INSERT INTO channels (id, name, slug, config_json, active) "
            "VALUES (1, 'Uno', 'canal2', ?, 1)",
            (json.dumps({"planning_enabled": True}),),
        )
        for idx in range(longs):
            conn.execute(
                "INSERT INTO videos (channel_id, canal, video_path, status, is_marathon) "
                "VALUES (1, 'canal2', '', 'awaiting_upload', 0)"
            )
        for idx in range(marathons):
            conn.execute(
                "INSERT INTO videos (channel_id, canal, video_path, status, is_marathon) "
                "VALUES (1, 'canal2', '', 'awaiting_upload', 1)"
            )
        conn.commit()
    db = ExtendedDatabase(str(path))
    # La migración deja override; el modo es independiente.
    db.set_system_state("long_drain_mode", "auto")
    db.set_system_state("long_drain_state", "{}")
    return db


def _add(db, n, marathon=False):
    with db._connect() as conn:
        for idx in range(n):
            conn.execute(
                "INSERT INTO videos (channel_id, canal, video_path, status, is_marathon) "
                "VALUES (1, 'canal2', '', 'awaiting_upload', ?)",
                (1 if marathon else 0,),
            )
        conn.commit()


def _remove(db, n):
    with db._connect() as conn:
        ids = [
            r[0] for r in conn.execute(
                "SELECT id FROM videos WHERE channel_id=1 AND COALESCE(is_marathon,0)=0 "
                "ORDER BY id DESC LIMIT ?", (n,),
            )
        ]
        for vid in ids:
            conn.execute("DELETE FROM videos WHERE id=?", (vid,))
        conn.commit()


def test_backlog_counts_only_non_marathon_awaiting_upload(tmp_path):
    db = _db(tmp_path, longs=3, marathons=2)
    assert ld.queued_longs(1, db=db) == 3


def test_hysteresis_enters_above_ceiling_and_exits_below_floor(tmp_path):
    db = _db(tmp_path, longs=ld.CEILING_PER_CHANNEL)
    state = ld.sync(db)
    assert state[1] is False  # justo en el techo: no entra

    _add(db, 1)
    assert ld.sync(db)[1] is True
    assert ld.is_channel_in_drain(1, db) is True

    # Por debajo del techo pero por encima del suelo: sigue drenando.
    _remove(db, 3)
    assert ld.sync(db)[1] is True

    while ld.queued_longs(1, db=db) > ld.FLOOR_PER_CHANNEL:
        _remove(db, 1)
    assert ld.sync(db)[1] is False


def test_mode_off_never_suppresses_and_mode_on_suppresses_any_queue(tmp_path):
    db = _db(tmp_path, longs=1)
    ld.set_mode(db, "off")
    assert ld.suppressed_channel_ids(db) == set()

    ld.set_mode(db, "on")
    assert ld.suppressed_channel_ids(db) == {1}

    _remove(db, 1)
    assert ld.suppressed_channel_ids(db) == set()


def test_set_mode_rejects_invalid_values(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError):
        ld.set_mode(db, "sometimes")


def test_status_reports_queue_and_eta(tmp_path):
    db = _db(tmp_path, longs=4)
    payload = ld.status(db)
    assert payload["mode"] == "auto"
    assert payload["total_queued"] >= 4
    row = next(c for c in payload["channels"] if c["channel_id"] == 1)
    assert row["queued_longs"] == 4
    assert row["eta_days"] == 2.0
