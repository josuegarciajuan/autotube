"""Regresiones del watchdog de eliminaciones: duplicados canónicos no son strike."""
from __future__ import annotations

import sqlite3

from api.services import spam_mitigation
from api.services.channel_policy import is_intentional_yt_removal


class _WatchdogDB:
    def __init__(self, rows):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE videos (
                id INTEGER PRIMARY KEY, status TEXT, error_message TEXT,
                progress_phase TEXT, source_mode TEXT)"""
        )
        self.conn.executemany(
            "INSERT INTO videos (id, status, error_message, progress_phase, source_mode) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()
        self.state = {}

    def _connect(self):
        return self.conn

    def get_system_state(self, key):
        return self.state.get(key)

    def set_system_state(self, key, value):
        self.state[key] = value


def test_intentional_removal_criterion_ignores_source_mode():
    assert is_intentional_yt_removal(
        status="deleted_on_yt",
        error_message="Deleted as duplicate of canonical video on 2026-12-01",
    )
    assert is_intentional_yt_removal(
        status="deleted_on_yt", progress_phase="cleanup_duplicate",
    )
    # Un vídeo viral (o de cualquier origen) sin marca de duplicado es una
    # eliminación externa real: no debe silenciarse.
    assert not is_intentional_yt_removal(
        status="deleted_on_yt", error_message="", source_mode="viral",
    )
    assert not is_intentional_yt_removal(status="published", error_message="duplicate of canonical video")


def test_watchdog_ignores_intentional_duplicates_but_counts_real_removals(monkeypatch):
    db = _WatchdogDB([
        (4020, "deleted_on_yt", "Deleted as duplicate of canonical video on 2026-12-01",
         "cleanup_duplicate", "original"),
        (3298, "deleted_on_yt", "Deleted as duplicate of canonical video on 2026-12-02",
         "cleanup_duplicate", "original"),
        (1, "deleted_on_yt", "", "upload", "viral"),
    ])
    # Baseline ya visto con 1 eliminación externa real.
    db.set_system_state("deleted_yt_baseline", "1")
    alerts = []
    import api.services.lifecycle_monitor as lm
    monkeypatch.setattr(lm, "create_alert", lambda *a, **k: alerts.append(k) or 1)

    res = spam_mitigation.check_deleted_yt_watchdog(db)
    assert res["deleted_on_yt"] == 1
    assert res["alerted"] is False

    # Nuevo deleted_on_yt INTENCIONAL: no dispara alerta ni incrementa.
    db.conn.execute(
        "INSERT INTO videos VALUES (4021, 'deleted_on_yt', "
        "'Deleted as duplicate of canonical video on 2026-12-03', "
        "'cleanup_duplicate', 'original')"
    )
    db.conn.commit()
    res = spam_mitigation.check_deleted_yt_watchdog(db)
    assert res["deleted_on_yt"] == 1
    assert res["alerted"] is False
    assert alerts == []

    # Nueva eliminación externa real: sí alerta.
    db.conn.execute(
        "INSERT INTO videos VALUES (2, 'deleted_on_yt', '', 'removal_sweep', 'original')"
    )
    db.conn.commit()
    res = spam_mitigation.check_deleted_yt_watchdog(db)
    assert res["deleted_on_yt"] == 2
    assert res["delta"] == 1
    assert res["alerted"] is True
    assert alerts and alerts[-1]["alert_type"] == "deleted_yt_increased"
