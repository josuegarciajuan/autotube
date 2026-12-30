"""Egress monitor: descarta agentes sin canal en la DB y exige perfil completo.

Regresión: ``config/egress_agents.json`` puede conservar slugs retirados o
renombrados (p. ej. 'canal6'). El monitor creaba una alerta crítica
``egress_ip_down`` fantasma para un canal que ya no existe. Ahora se omite y se
resuelve cualquier alerta previa.

Además (nov 2026): un perfil sin ``expected_ip`` ya NO se considera sano.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.services import egress_client as ec
from api.services import egress_monitor
from api.services import egress_registry as reg
from api.services.egress_registry import ManagedProfile


class _Rows:
    def __init__(self, slugs):
        self._slugs = slugs

    def fetchall(self):
        return [{"slug": s} for s in self._slugs]


class _FakeConn:
    def __init__(self, slugs, executed):
        self._slugs = slugs
        self._executed = executed

    def execute(self, sql, params=()):
        if "SELECT slug FROM channels" in sql:
            return _Rows(self._slugs)
        self._executed.append((sql, params))
        return type("Cur", (), {"rowcount": 1})()

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeDB:
    def __init__(self, slugs):
        self._slugs = slugs
        self.state = {}
        self.executed = []

    def _connect(self):
        return _FakeConn(self._slugs, self.executed)

    def get_system_state(self, key):
        return self.state.get(key)

    def set_system_state(self, key, value):
        self.state[key] = value


def test_stale_egress_slug_is_skipped_and_alert_resolved(monkeypatch):
    db = _FakeDB(slugs=["canal2", "canal5"])
    monkeypatch.setattr(reg, "get_managed_slugs", lambda _db=None: {"canal6"})

    alerts = []
    import api.services.lifecycle_monitor as lm
    monkeypatch.setattr(lm, "create_alert", lambda *a, **k: alerts.append(k))

    results = egress_monitor.check_all_egress(db)

    assert results == {}
    assert alerts == []  # ninguna alerta nueva
    assert any("UPDATE pipeline_alerts" in sql for sql, _ in db.executed)  # alerta previa resuelta


def test_known_slug_is_monitored(monkeypatch):
    db = _FakeDB(slugs=["canal2"])
    profile = ManagedProfile(
        slug="canal2", url="http://x", token="t", expected_ip="1.2.3.4",
    )
    monkeypatch.setattr(reg, "get_managed_slugs", lambda _db=None: {"canal2"})
    monkeypatch.setattr(
        reg, "get_profile",
        lambda slug, db_row=None: profile if slug == "canal2" else None,
    )

    class _Client:
        def __init__(self, *a, **k):
            pass

        def healthz(self):
            return {
                "ok": True, "egress_ok": True,
                "egress_ip": "1.2.3.4", "expected_ip": "1.2.3.4",
            }

    monkeypatch.setattr(ec, "EgressAgent", _Client)

    results = egress_monitor.check_all_egress(db)
    assert results["canal2"]["ok"] is True
    assert db.get_system_state("egress_down_canal2") == "0"


def test_incomplete_profile_marks_down(monkeypatch):
    db = _FakeDB(slugs=["canal2"])
    monkeypatch.setattr(reg, "get_managed_slugs", lambda _db=None: {"canal2"})

    def _raise(slug, db_row=None):
        raise reg.EgressConfigurationError("falta expected_ip")

    monkeypatch.setattr(reg, "get_profile", _raise)
    alerts = []
    import api.services.lifecycle_monitor as lm
    monkeypatch.setattr(lm, "create_alert", lambda *a, **k: alerts.append(k))

    results = egress_monitor.check_all_egress(db)
    assert results["canal2"]["ok"] is False
    assert db.get_system_state("egress_down_canal2") == "1"
    assert alerts  # alerta crítica creada


class _Rows2:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn2:
    def __init__(self, fake):
        self.fake = fake

    def execute(self, sql, params=()):
        if "SELECT slug, active FROM channels" in sql:
            return _Rows2([
                {"slug": slug, "active": active}
                for slug, active in self.fake.channels.items()
            ])
        if "SELECT slug FROM channels" in sql:
            return _Rows2([{"slug": slug} for slug in self.fake.channels])
        self.fake.executed.append((sql, params))
        return type("Cur", (), {"rowcount": 1})()

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeDB2:
    def __init__(self, channels):
        self.channels = channels
        self.state = {}
        self.executed = []

    def _connect(self):
        return _Conn2(self)

    def get_system_state(self, key):
        return self.state.get(key)

    def set_system_state(self, key, value):
        self.state[key] = value


def test_inactive_channel_skips_alerts_and_stays_fail_closed(monkeypatch):
    db = _FakeDB2({"canal6": 0})
    monkeypatch.setattr(reg, "get_managed_slugs", lambda _db=None: {"canal6"})

    def _raise(slug, db_row=None):
        raise reg.EgressConfigurationError("perfil incompleto")

    monkeypatch.setattr(reg, "get_profile", _raise)
    alerts = []
    import api.services.lifecycle_monitor as lm
    monkeypatch.setattr(lm, "create_alert", lambda *a, **k: alerts.append(k))

    results = egress_monitor.check_all_egress(db)
    assert results == {}
    assert alerts == []
    # No se insinúa que pueda operar y sigue fail-closed.
    assert db.state.get("egress_down_canal6") == "1"
    assert any("UPDATE pipeline_alerts" in sql for sql, _ in db.executed)


def test_reactivated_inactive_channel_is_checked_fail_closed(monkeypatch):
    db = _FakeDB2({"canal6": 0})
    monkeypatch.setattr(reg, "get_managed_slugs", lambda _db=None: {"canal6"})

    def _raise(slug, db_row=None):
        raise reg.EgressConfigurationError("perfil incompleto")

    monkeypatch.setattr(reg, "get_profile", _raise)
    alerts = []
    import api.services.lifecycle_monitor as lm
    monkeypatch.setattr(lm, "create_alert", lambda *a, **k: alerts.append(k))

    assert egress_monitor.check_all_egress(db) == {}
    db.channels["canal6"] = 1  # se reactiva
    results = egress_monitor.check_all_egress(db)
    assert results["canal6"]["ok"] is False
    assert db.state.get("egress_down_canal6") == "1"
    assert alerts, "un canal reactivado con gateway roto debe alertar/bloquear"
