"""Tests de la lectura de YouTube Studio (horas YPP reales + suscriptores).

Sin acceso a YouTube: todo Playwright/egress está mockeado. Cubre:
  - parsing tolerante es/en (``1.234,5 h``, ``1,234.5 hours``, ``1,2 mil h``...);
  - lectura correcta y persistencia (system_state + growth_controller + snapshot subs);
  - fallo/timeout → NO sobrescribe el último valor válido y marca available=false;
  - frescura stale > 14 días;
  - aislamiento de canal ajeno no participante (no toca el experimento);
  - invariantes de cierre Playwright (page.close + close_browser + cleanup hook);
  - canal gestionado delega al gateway (fail-closed, nunca navegador local).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config.growth_experiment as ge
from api.services import growth_controller as gc
from pipeline import yt_studio_stats as yss


SCHEMA = """
CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
    slug TEXT NOT NULL UNIQUE, config_json TEXT NOT NULL DEFAULT '{}',
    active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    google_account TEXT, yt_channel_id TEXT
);
CREATE TABLE channel_delivery_state (
    channel_id INTEGER PRIMARY KEY, state TEXT NOT NULL DEFAULT 'normal',
    override_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT
);
CREATE TABLE channel_stats_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
    subscribers INTEGER, total_views INTEGER, video_count INTEGER,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    estimated_minutes_watched REAL DEFAULT 0,
    estimated_revenue_min REAL DEFAULT 0, estimated_revenue_max REAL DEFAULT 0
);
CREATE TABLE scheduling_replan_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
    date_key TEXT NOT NULL, reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(channel_id, date_key, reason)
);
CREATE TABLE videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
    yt_video_id TEXT, actual_published_at TEXT, published_at TEXT,
    target_public_at TEXT, uploaded_at TEXT, created_at TEXT,
    experiment_cohort TEXT DEFAULT ''
);
CREATE TABLE shorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
    youtube_id TEXT, actual_published_at TEXT, published_at TEXT,
    publish_at TEXT, created_at TEXT, title TEXT,
    status TEXT DEFAULT 'published', experiment_cohort TEXT DEFAULT ''
);
CREATE TABLE short_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, short_id INTEGER, yt_video_id TEXT,
    views INTEGER DEFAULT 0, subscribers_gained INTEGER DEFAULT 0
);
CREATE TABLE video_reach_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, yt_video_id TEXT,
    date TEXT, impressions INTEGER DEFAULT 0, impressions_ctr REAL DEFAULT 0,
    retention_pct REAL DEFAULT 0, views INTEGER DEFAULT 0, subs_gained INTEGER DEFAULT 0
);
CREATE TABLE topic_demand_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, query TEXT,
    source TEXT DEFAULT 'autocomplete', demand_score REAL DEFAULT 0,
    status TEXT DEFAULT 'new', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

MONETIZATION_BODY_ES = """\
Elegibilidad para monetizar
Requisitos del Programa de Partners
Horas de visualización públicas
Tienes 1.234,5 h de 4.000 h en los últimos 365 días
Suscriptores
1.234
Suscriptores ganados
+12
"""

ANALYTICS_BODY_ES = """\
Resumen del canal
Suscriptores
1.234
Suscriptores ganados
+12
Suscriptores perdidos
-2
"""

MONETIZATION_TARGET_FIRST = """\
Elegibilidad YPP
Necesitas 4.000 horas de visualización públicas en los últimos 12 meses
Has conseguido 850,3 h
Suscriptores
950
"""


# ── Fixtures ────────────────────────────────────────────────────────
def _make_db(tmp_path):
    from database.db_extended import ExtendedDatabase

    path = tmp_path / "studio.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for cid, slug, account, uc in (
        (1, "canal2", "tracatrack", "UCcanal2"),
        (2, "canal3", "tracatrack", "UCcanal3"),
        (3, "canal4", "burrianacasa2026", "UCcanal4"),
        (4, "canal5", "burrianacasa2026", "UCcanal5"),
        (9, "canal6", "otracuenta", "UCcanal6"),
    ):
        conn.execute(
            "INSERT INTO channels(id, name, slug, config_json, active, google_account, yt_channel_id) "
            "VALUES (?,?,?,?,1,?,?)",
            (cid, slug, slug, json.dumps({"public_videos_per_day": 2, "native_shorts_per_day": 3}),
             account, uc),
        )
        conn.execute(
            "INSERT INTO channel_delivery_state(channel_id, state, override_json) VALUES (?, 'normal', ?)",
            (cid, json.dumps({"public_videos_per_day": 2, "native_shorts_per_day": 3})),
        )
    conn.commit()
    conn.close()
    db = ExtendedDatabase(str(path))
    return db, path


def _system_state(path, key):
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT value FROM system_state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return json.loads(row[0]) if row else None


def _set_system_state(path, key, value):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO system_state(key, value) VALUES (?, ?)",
        (key, json.dumps(value) if not isinstance(value, str) else value),
    )
    conn.commit()
    conn.close()


class FakePage:
    def __init__(self, bodies: dict, fail: Exception | None = None):
        self.bodies = bodies
        self.fail = fail
        self.url = None
        self.closed = False

    def goto(self, url, **kwargs):
        if self.fail is not None:
            raise self.fail
        self.url = url

    def evaluate(self, script):
        for needle, body in self.bodies.items():
            if needle in (self.url or ""):
                return body
        return ""

    def wait_for_timeout(self, ms):
        return None

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, bodies, fail=None):
        self.page = FakePage(bodies, fail=fail)

    def new_page(self):
        return self.page


class FakeBrowser:
    def __init__(self, bodies, fail=None):
        self._context = FakeContext(bodies, fail=fail)
        self.ensured = False

    def _ensure_browser(self):
        self.ensured = True


@pytest.fixture
def fake_yb(tmp_path, monkeypatch):
    """Mockea pipeline.youtube_browser (perfil + get_browser + cierre)."""
    import pipeline.youtube_browser as yb

    state = {
        "browser": None,
        "bodies": {"/monetization": MONETIZATION_BODY_ES, "analytics": ANALYTICS_BODY_ES},
        "fail": None,
        "closed": [],
        "cleanup": 0,
        "get_browser_calls": 0,
    }

    def _get_browser(account):
        state["get_browser_calls"] += 1
        if state["browser"] is None:
            state["browser"] = FakeBrowser(state["bodies"], fail=state["fail"])
        return state["browser"]

    def _close_browser(account):
        state["closed"].append(account)

    def _cleanup():
        state["cleanup"] += 1

    monkeypatch.setattr(yb, "TOKENS_DIR", tmp_path)
    monkeypatch.setattr(yb, "get_browser", _get_browser)
    monkeypatch.setattr(yb, "close_browser", _close_browser)
    monkeypatch.setattr(yb, "cleanup_browser_thread", _cleanup)
    for acct in ("tracatrack", "burrianacasa2026", "otracuenta"):
        (tmp_path / f"{acct}_browser_profile").mkdir()
    return state


# ── Parsing ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,expected",
    [
        ("1.234,5 h", 1234.5),
        ("1,234.5 hours", 1234.5),
        ("123 h", 123.0),
        ("1,2 mil h", 1200.0),
        ("1.2K hours", 1200.0),
        ("0 h", 0.0),
        ("850,3 horas", 850.3),
        ("2 millones de horas", 2_000_000.0),
        ("sin datos", None),
    ],
)
def test_parse_hours_text_formats(text, expected):
    assert yss.parse_hours_text(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1.234 suscriptores", 1234),
        ("1,234 subscribers", 1234),
        ("1,2 mil suscriptores", 1200),
        ("12,5 mil suscriptores", 12500),
        ("950 suscriptores", 950),
        ("1.2K subscribers", 1200),
        ("n/a", None),
    ],
)
def test_parse_subscribers_text_formats(text, expected):
    assert yss.parse_subscribers_text(text) == expected


def test_extract_studio_metrics_es():
    m = yss.extract_studio_metrics(MONETIZATION_BODY_ES)
    assert m == {"hours": 1234.5, "subscribers": 1234}


def test_extract_studio_metrics_en():
    body = (
        "Channel monetization\n"
        "Public watch hours\n"
        "1,234.5 hours of 4,000 hours in the last 12 months\n"
        "Subscribers\n"
        "2.5K\n"
    )
    m = yss.extract_studio_metrics(body)
    assert m["hours"] == 1234.5
    assert m["subscribers"] == 2500


def test_extract_does_not_pick_target_4000():
    m = yss.extract_studio_metrics(MONETIZATION_TARGET_FIRST)
    assert m["hours"] == 850.3
    assert m["subscribers"] == 950


# ── Lectura correcta + persistencia ────────────────────────────────
def test_collect_success_persists_ypp_and_subscribers(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    res = yss.collect_channel_studio_stats(db, slug="canal2")

    assert res["available"] is True
    assert res["hours"] == 1234.5
    assert res["subscribers"] == 1234
    assert res["source"] == "studio"
    assert res["stale"] is False
    assert fake_yb["browser"].ensured is True
    assert fake_yb["browser"]._context.page.closed is True
    assert fake_yb["closed"] == ["tracatrack"]
    assert fake_yb["cleanup"] == 1

    stored = _system_state(path, "studio_stats_canal2")
    assert stored["available"] is True
    assert stored["hours"] == 1234.5
    assert stored["subscribers"] == 1234
    assert stored["source"] == "studio"
    assert stored["reason"] is None
    assert stored["checked_at"]
    assert stored["stale"] is False

    state = gc.load_state(db)
    ypp = state["ypp"]["canal2"]
    assert ypp["hours"] == 1234.5
    assert ypp["source"] == "studio"
    assert ypp["available"] is True
    assert ypp["subscribers"] == 1234
    st = gc.status(db)
    assert st["ypp"]["canal2"]["hours"] == 1234.5
    assert st["ypp"]["canal2"]["stale"] is False

    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT subscribers FROM channel_stats_history WHERE channel_id = 1 ORDER BY id"
    ).fetchall()
    conn.close()
    assert rows and rows[-1][0] == 1234
    origin = _system_state(path, "channel_subscribers_origin_canal2")
    assert origin["source"] == "studio"


# ── Fallo/timeout: no sobrescribe último valor válido ──────────────
def test_collect_failure_does_not_overwrite_last_valid(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    # Valor válido previo (hace 2 días).
    prev_ts = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
    previous = {
        "hours": 900.0,
        "subscribers": 800,
        "checked_at": prev_ts,
        "source": "studio",
        "available": True,
        "reason": None,
        "stale": False,
        "url": "https://studio.youtube.com/old",
    }
    _set_system_state(path, "studio_stats_canal2", previous)
    gc.set_ypp_hours(db, "canal2", 900.0, source="studio")
    before_state = gc.load_state(db)["ypp"]["canal2"]

    fake_yb["fail"] = RuntimeError("boom navegación")
    res = yss.collect_channel_studio_stats(db, slug="canal2")

    assert res["available"] is False
    assert "boom" in (res["reason"] or "")
    assert res["hours"] == 900.0  # valor previo conservado
    assert res["subscribers"] == 800
    assert fake_yb["closed"] == ["tracatrack"]
    assert fake_yb["cleanup"] == 1
    assert fake_yb["browser"]._context.page.closed is True

    stored = _system_state(path, "studio_stats_canal2")
    assert stored["hours"] == 900.0
    assert stored["subscribers"] == 800
    assert stored["checked_at"] == prev_ts  # checked_at válido NO se pisa
    assert stored["available"] is False
    assert "boom" in stored["reason"]
    assert stored["last_attempt_at"]

    # El estado del experimento conserva las horas YPP previas.
    after = gc.load_state(db)["ypp"]["canal2"]
    assert after["hours"] == 900.0
    assert after["confirmed_at"] == before_state["confirmed_at"]


def test_collect_unrecognized_text_marks_failure(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    fake_yb["bodies"] = {"/monetization": "Página cambiada sin datos", "analytics": "Nada"}
    fake_yb["browser"] = FakeBrowser(fake_yb["bodies"])
    res = yss.collect_channel_studio_stats(db, slug="canal2")
    assert res["available"] is False
    assert "no reconocidas" in (res["reason"] or "") or "sin datos" in (res["reason"] or "")
    stored = _system_state(path, "studio_stats_canal2")
    assert stored["available"] is False
    assert stored["hours"] is None
    assert fake_yb["closed"] == ["tracatrack"]


def test_collect_timeout_reason_and_cleanup(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    fake_yb["fail"] = TimeoutError("Timeout 30000ms exceeded")
    fake_yb["browser"] = FakeBrowser(fake_yb["bodies"], fail=fake_yb["fail"])
    res = yss.collect_channel_studio_stats(db, slug="canal2", timeout_s=5)
    assert res["available"] is False
    assert "timeout" in (res["reason"] or "").lower()
    assert fake_yb["closed"] == ["tracatrack"]
    assert fake_yb["cleanup"] == 1


# ── Frescura stale >14 días ────────────────────────────────────────
def test_stale_after_14_days(tmp_path):
    db, path = _make_db(tmp_path)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S")
    fresh_ts = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S")
    _set_system_state(path, "studio_stats_canal2", {
        "hours": 500.0, "subscribers": 100, "checked_at": old_ts,
        "source": "studio", "available": True,
    })
    _set_system_state(path, "studio_stats_canal3", {
        "hours": 400.0, "subscribers": 80, "checked_at": fresh_ts,
        "source": "studio", "available": True,
    })
    old = yss.get_stored_studio_stats(db, "canal2")
    fresh = yss.get_stored_studio_stats(db, "canal3")
    assert old["stale"] is True
    assert fresh["stale"] is False
    assert old["hours"] == 500.0


def test_growth_status_ypp_stale(tmp_path):
    db, path = _make_db(tmp_path)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S")
    state = gc.load_state(db)
    state["ypp"]["canal2"] = {
        "hours": 321.0, "confirmed_at": old_ts, "source": "studio",
        "note": "manual",
    }
    gc.save_state(db, state)
    st = gc.status(db)
    entry = st["ypp"]["canal2"]
    assert entry["hours"] == 321.0
    assert entry["confirmed_at"] == old_ts
    assert entry["source"] == "studio"
    assert entry["stale"] is True
    assert entry["available"] is True
    assert entry["checked_at"] == old_ts


# ── Canal ajeno no participante ────────────────────────────────────
def test_outsider_channel_does_not_touch_experiment(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    res = yss.collect_channel_studio_stats(db, slug="canal6")
    assert res["available"] is True
    stored = _system_state(path, "studio_stats_canal6")
    assert stored["hours"] == 1234.5
    # No se tocó el estado del experimento (ni se creó ypp para canal6).
    exp = _system_state(path, "growth_experiment_state_v1")
    if exp is not None:
        assert "canal6" not in (exp.get("ypp") or {})
    st = gc.status(db)
    assert "canal6" not in st["ypp"]
    assert yss.get_stored_studio_stats(db, "canal6")["hours"] == 1234.5


# ── Egress gestionado (delegación fail-closed) ─────────────────────
def test_managed_channel_delegates_and_never_opens_local_browser(tmp_path, monkeypatch, fake_yb):
    db, path = _make_db(tmp_path)
    calls = {}

    class FakeClient:
        def browser_action(self, action, account="", params=None):
            calls["action"] = action
            calls["account"] = account
            calls["params"] = params
            return {"ok": True, "result": {"hours": 777.5, "subscribers": 555,
                                           "url": "https://studio.youtube.com/x"}}

    import api.services.egress_delegation as ed
    monkeypatch.setattr(ed, "egress_client_for", lambda slug: FakeClient())
    res = yss.collect_channel_studio_stats(db, slug="canal6")
    assert calls["action"] == "studio_stats"
    assert res["delegated"] is True
    assert res["available"] is True
    assert res["hours"] == 777.5
    assert res["subscribers"] == 555
    assert fake_yb["get_browser_calls"] == 0  # jamás navegador local


def test_managed_channel_gateway_down_fails_closed(tmp_path, monkeypatch, fake_yb):
    db, path = _make_db(tmp_path)

    class DownClient:
        def browser_action(self, action, account="", params=None):
            raise RuntimeError("gateway unreachable")

    import api.services.egress_delegation as ed
    monkeypatch.setattr(ed, "egress_client_for", lambda slug: DownClient())
    res = yss.collect_channel_studio_stats(db, slug="canal6")
    assert res["available"] is False
    assert "gateway" in (res["reason"] or "")
    assert fake_yb["get_browser_calls"] == 0


# ── Sin perfil de navegador → fallo limpio sin abrir navegador ─────
def test_missing_profile_skips_browser(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    import pipeline.youtube_browser as yb
    (tmp_path / "tracatrack_browser_profile").rmdir()
    res = yss.collect_channel_studio_stats(db, slug="canal2")
    assert res["available"] is False
    assert "perfil" in (res["reason"] or "")
    assert fake_yb["get_browser_calls"] == 0


def test_profile_lock_skips_browser(tmp_path, fake_yb):
    db, path = _make_db(tmp_path)
    (tmp_path / "tracatrack_browser_profile" / "SingletonLock").write_text("x")
    res = yss.collect_channel_studio_stats(db, slug="canal2")
    assert res["available"] is False
    assert "en uso" in (res["reason"] or "")
    assert fake_yb["get_browser_calls"] == 0


# ── Integración fail-open con la fase del recolector de stats ──────
def test_collector_studio_phase_fail_open(monkeypatch):
    import api.main as m

    class FakeCoord:
        def __init__(self):
            self.phases = []

        def run_deadline_exceeded(self):
            return False

        def heartbeat(self, **kwargs):
            self.phases.append(kwargs.get("phase"))

    monkeypatch.setattr(
        yss, "collect_channel_studio_stats",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("studio down")),
    )
    coord = FakeCoord()
    summary = m._collect_studio_stats_phase(
        None, [{"id": 1, "slug": "canal2"}], coord, run_id="r1"
    )
    assert summary["channels"]["canal2"]["available"] is False
    assert "studio down" in summary["channels"]["canal2"]["reason"]
    assert summary["failed"] == 1
    assert "studio" in coord.phases


def test_compare_script_read_only(tmp_path):
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "ypp_hours_compare", root / "scripts" / "ypp_hours_compare.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db_path = tmp_path / "cmp.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE channels (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE videos (id INTEGER PRIMARY KEY, channel_id INTEGER, yt_video_id TEXT);
        CREATE TABLE video_reach_daily (id INTEGER PRIMARY KEY, channel_id INTEGER,
            yt_video_id TEXT, date TEXT, watch_minutes REAL);
        CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    conn.execute("INSERT INTO channels(id, slug) VALUES (1,'canal2'),(2,'canal3')")
    conn.execute("INSERT INTO videos(id, channel_id, yt_video_id) VALUES (1,1,'v1')")
    conn.execute(
        "INSERT INTO video_reach_daily(channel_id, yt_video_id, date, watch_minutes) "
        "VALUES (1,'v1', date('now','-10 days'), 6000)"
    )
    conn.execute(
        "INSERT INTO system_state(key, value) VALUES (?, ?)",
        ("studio_stats_canal2", json.dumps({
            "hours": 80.0, "checked_at": "2026-12-10T10:00:00",
            "source": "studio", "available": True,
        })),
    )
    conn.commit()
    conn.close()

    res = mod.compare(db_path=str(db_path), days=365)
    c2 = res["channels"]["canal2"]
    assert c2["analytics_hours"] == 100.0
    assert c2["studio_hours"] == 80.0
    assert c2["delta_analytics_minus_studio"] == 20.0
    assert c2["status"] == "comparado"
    c3 = res["channels"]["canal3"]
    assert c3["status"] == "no disponible"
    assert c3["delta_analytics_minus_studio"] is None
