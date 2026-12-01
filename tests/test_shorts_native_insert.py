"""Native short registration must map every column to the right value.

Incident nov 2026: the INSERT had an extra standalone placeholder before the
``actual_published_at`` CASE. SQLite accepted it (20 values for 20 columns) but
shifted everything after it: ``actual_published_at`` stored the raw schedule
string (NULL for immediate uploads) and ``has_subscribe_cta`` stored a
timestamp. Daily publication confirmation therefore looked lower than the real
number of uploads.

The test rebuilds the table from the INSERT's own column list and asserts the
stored values, so any future shift fails immediately.
"""

import re
import sqlite3

from api.services.shorts_scheduler import (
    _NATIVE_SHORT_INSERT_SQL,
    _native_short_insert_params,
)


def _columns() -> list[str]:
    match = re.search(r"INSERT INTO shorts\s*\((.*?)\)\s*VALUES", _NATIVE_SHORT_INSERT_SQL, re.S)
    assert match, "no se pudo leer la lista de columnas"
    return [c.strip() for c in match.group(1).split(",") if c.strip()]


def _table():
    cols = _columns()
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE shorts (%s)" % ", ".join(f'"{c}" TEXT' for c in cols)
    )
    return conn


def _insert(conn, *, sched_iso):
    params = _native_short_insert_params(
        channel_id=7, title="Titulo de prueba", hook_text="hook", topic="tema",
        duration_sec=42.0, status="scheduled" if sched_iso else "published",
        video_path="/tmp/x.mp4", yt_id="abc123", url="https://y/abc123",
        sched_iso=sched_iso, has_subscribe_cta=True,
    )
    conn.execute(_NATIVE_SHORT_INSERT_SQL, params)
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM shorts").fetchone()


def test_placeholder_count_matches_params():
    assert _NATIVE_SHORT_INSERT_SQL.count("?") == len(
        _native_short_insert_params(
            channel_id=1, title="t", hook_text="h", topic="x",
            duration_sec=1, status="published", video_path="/tmp/v.mp4",
            yt_id="y", url="u", sched_iso=None, has_subscribe_cta=False,
        )
    )


def test_immediate_upload_records_publication_time():
    row = _insert(_table(), sched_iso=None)
    assert row["published_at"]                      # hora de subida, nunca NULL
    assert row["actual_published_at"]               # público al subir
    assert row["publish_at"] is None
    assert row["yt_visibility"] == "public"
    assert str(row["has_subscribe_cta"]) == "1"
    assert str(row["longform_linked"]) == "1"
    assert row["longform_linked_at"]


def test_scheduled_upload_waits_for_reconciler():
    row = _insert(_table(), sched_iso="2026-11-27T18:00:00+00:00")
    assert row["published_at"]
    assert row["actual_published_at"] is None       # aún no público
    assert row["publish_at"] == "2026-11-27T18:00:00+00:00"
    assert row["yt_visibility"] == "scheduled"
    assert str(row["has_subscribe_cta"]) == "1"
