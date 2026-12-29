"""Tests de la unificación de shorts (dic-2026).

Incidentes cubiertos:
  * ``shorts_standalone_per_day=0`` se trataba como 2 y el cupo diario era
    global (no por canal) → solo el canal más reciente (primero en
    ``get_channels``, ORDER BY created_at DESC) generaba standalone.
  * El marcador ASR se enlazaba al render temporal y se perdía al mover el
    vídeo a la cola → todos los standalone quedaban retenidos por el gate ASR.
  * La válvula reintentaba los shorts sin ASR en cada tick (head-of-line) y no
    los sacaba de la cola.
  * El contador del drenaje contaba shorts no subibles.
"""

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from database.db import init_db
from database.db_extended import ExtendedDatabase
from api.services import shorts_scheduler as ss


_SYSTEM_STATE_DDL = """
CREATE TABLE IF NOT EXISTS system_state (
    key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now'))
)
"""

_SHORTS_DDL = """
CREATE TABLE IF NOT EXISTS shorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'native',
    title TEXT, hook_title TEXT, hook_text TEXT, topic TEXT,
    duration REAL, status TEXT NOT NULL DEFAULT 'generated',
    file_path TEXT, error_message TEXT,
    published_at TEXT, youtube_id TEXT, youtube_url TEXT,
    source_video_id INTEGER,
    script_text TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS generation_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER,
    video_id INTEGER,
    action TEXT,
    status TEXT DEFAULT 'queued',
    progress INTEGER DEFAULT 0,
    phase TEXT,
    error_msg TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_PLANNING_DDL = """
CREATE TABLE IF NOT EXISTS shorts_planning_config (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER,
    shorts_standalone_per_day INTEGER
)
"""


def _mk_env_db(tmp_path):
    path = tmp_path / "env.db"
    init_db(str(path))
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(_SYSTEM_STATE_DDL)
        conn.executescript(_SHORTS_DDL)
        conn.executescript(_JOBS_DDL)
        conn.executescript(_PLANNING_DDL)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT, slug TEXT UNIQUE, config_json TEXT DEFAULT '{}',
                active BOOLEAN DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS shorts_planned_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER, date_key TEXT, scheduled_at TEXT,
                target_publish_at TEXT, target_upload_at TEXT,
                status TEXT DEFAULT 'pending', short_type TEXT DEFAULT 'native',
                short_id INTEGER
            );
        """)
    return path


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    path = _mk_env_db(tmp_path)
    import config.settings as _settings
    monkeypatch.setattr(_settings, "DATABASE_PATH", str(path))
    return path


class _FakeDB:
    """Duck-typed DB para dispatch_standalone_shorts_daily."""

    def __init__(self, path, channels):
        self.path = str(path)
        self._channels = channels
        self._state = {}
        self._job_seq = 0

    def get_channels(self, active_only=False):
        return list(self._channels)

    def get_system_state(self, key):
        return self._state.get(key)

    def set_system_state(self, key, value):
        self._state[key] = value

    def create_job(self, channel_id, action):
        with sqlite3.connect(self.path) as conn:
            cur = conn.execute(
                "INSERT INTO generation_jobs (channel_id, action) VALUES (?,?)",
                (channel_id, action),
            )
            conn.commit()
            return cur.lastrowid

    def update_job(self, job_id, **kw):
        return True

    def _connect(self):
        import contextlib
        return contextlib.closing(sqlite3.connect(self.path))

    def get_active_shorts_job(self):
        return None


def _patch_dispatch_deps(monkeypatch, dispatched):
    monkeypatch.setattr(ss, "_shorts_paused", lambda db=None: False)
    monkeypatch.setattr(ss, "_memory_ok", lambda **kw: True)
    monkeypatch.setattr(ss, "_channel_shorts_spam_blocked", lambda cid, db: False)
    monkeypatch.setattr(ss, "_shorts_subprocess_enabled", lambda: True)

    def _spawn(**kw):
        dispatched.append((kw.get("channel_id"), kw.get("short_type")))
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr(ss, "_spawn_short_worker", _spawn)


def test_standalone_per_day_zero_disables(env_db, monkeypatch):
    """shorts_standalone_per_day=0 es una pausa explícita (antes se volvía 2)."""
    with sqlite3.connect(str(env_db)) as conn:
        conn.executemany(
            "INSERT INTO shorts_planning_config (channel_id, shorts_standalone_per_day) "
            "VALUES (?, ?)", [(3, 0), (7, 0)],
        )
    channels = [
        {"id": 7, "slug": "canal5"}, {"id": 3, "slug": "canal2"},
    ]
    db = _FakeDB(env_db, channels)
    import database.db_extended as _dbx
    monkeypatch.setattr(_dbx, "ExtendedDatabase", lambda *a, **k: db)
    dispatched = []
    _patch_dispatch_deps(monkeypatch, dispatched)

    res = ss.dispatch_standalone_shorts_daily()
    assert res["dispatched"] == 0
    assert dispatched == []


def test_standalone_daily_cap_per_channel(env_db, monkeypatch):
    """El cupo consumido de un canal no bloquea a otro canal."""
    from api.time_utils import madrid_day_range
    day_start, _ = madrid_day_range()
    with sqlite3.connect(str(env_db)) as conn:
        conn.executemany(
            "INSERT INTO shorts_planning_config (channel_id, shorts_standalone_per_day) "
            "VALUES (?, ?)", [(3, 1), (7, 1)],
        )
        # canal7 (id 7) ya tiene su 1/1 de hoy
        conn.execute(
            "INSERT INTO generation_jobs (channel_id, action, status, created_at) "
            "VALUES (7, 'generate_standalone_short', 'completed', ?)", (day_start,),
        )
    channels = [{"id": 7, "slug": "canal5"}, {"id": 3, "slug": "canal2"}]
    db = _FakeDB(env_db, channels)
    import database.db_extended as _dbx
    monkeypatch.setattr(_dbx, "ExtendedDatabase", lambda *a, **k: db)
    dispatched = []
    _patch_dispatch_deps(monkeypatch, dispatched)

    res = ss.dispatch_standalone_shorts_daily()
    assert res["dispatched"] == 1
    assert dispatched and dispatched[0][0] == 3  # canal2 (sin cupo consumido)


def test_round_robin_orders_by_last_turn():
    """El canal que lleva más tiempo sin turno va primero (no por created_at)."""

    class _Db:
        def __init__(self):
            self.state = {}

        def get_system_state(self, key):
            return self.state.get(key)

        def set_system_state(self, key, value):
            self.state[key] = value

    db = _Db()
    chans = [{"id": 7, "slug": "canal5"}, {"id": 3, "slug": "canal2"}]
    db.state["shorts_rr_standalone_7"] = str(time.time())
    ordered = ss._round_robin_channels(chans, db, "standalone")
    assert [c["id"] for c in ordered] == [3, 7]
    ss._mark_round_robin_turn(db, "standalone", 3)
    ordered = ss._round_robin_channels(chans, db, "standalone")
    assert [c["id"] for c in ordered] == [7, 3]


def test_valve_holds_unverified_once(env_db, monkeypatch):
    """Un short sin ASR sale de la cola (status='held'), no se reintenta."""
    monkeypatch.setenv("NARRATION_INTEGRITY_GATE", "true")
    fp = env_db.parent / "novoice.mp4"
    fp.write_bytes(b"fake-mp4")
    with sqlite3.connect(str(env_db)) as conn:
        conn.execute("INSERT INTO channels (id, name, slug) VALUES (3,'c2','canal2')")
        conn.execute(
            "INSERT INTO shorts (channel_id, type, status, file_path) "
            "VALUES (3, 'native', 'generated', ?)", (str(fp),),
        )
        sid = conn.execute("SELECT MAX(id) FROM shorts").fetchone()[0]

    class _Db(ExtendedDatabase):
        pass

    db = _Db(str(env_db))
    monkeypatch.setattr(ss, "short_type_allowed", lambda t: True)
    import config.config_bridge as _cb
    monkeypatch.setattr(
        _cb, "get_channel_config",
        lambda slug: SimpleNamespace(SHORTS_HASHTAGS=["#Shorts"]),
    )
    rec = {"id": sid, "channel_id": 3, "type": "native", "file_path": str(fp),
           "title": "t", "hook_text": "h"}
    ok = ss._upload_queued_short(rec, db=db, force_immediate=True)
    assert ok is False
    with sqlite3.connect(str(env_db)) as conn:
        st, err = conn.execute(
            "SELECT status, error_message FROM shorts WHERE id=?", (sid,)
        ).fetchone()
    assert st == "held"
    assert "ASR" in (err or "")
    # Ya no vuelve a la cola de la válvula
    assert db.get_queued_shorts(3, limit=10, due_only=False) == []


def test_valve_skips_held_and_uploads_next(env_db, monkeypatch):
    """Un short `held` no bloquea a otro short válido del mismo canal."""
    import config.settings as _settings  # noqa: F401
    from pipeline.narration_verify import mark_video_validated
    monkeypatch.setenv("NARRATION_INTEGRITY_GATE", "true")
    bad = env_db.parent / "bad.mp4"
    bad.write_bytes(b"bad")
    good = env_db.parent / "good.mp4"
    good.write_bytes(b"good")
    mark_video_validated(good)
    with sqlite3.connect(str(env_db)) as conn:
        conn.execute("INSERT INTO channels (id, name, slug) VALUES (3,'c2','canal2')")
        conn.execute(
            "INSERT INTO shorts (channel_id, type, status, file_path) "
            "VALUES (3, 'native', 'held', ?)", (str(bad),),
        )
        conn.execute(
            "INSERT INTO shorts (channel_id, type, status, file_path) "
            "VALUES (3, 'native', 'generated', ?)", (str(good),),
        )
    db = ExtendedDatabase(str(env_db))
    rows = db.get_queued_shorts(3, limit=10, due_only=False)
    assert [r["file_path"] for r in rows] == [str(good)]


def test_standalone_marker_survives_move(tmp_path, monkeypatch):
    """El standalone encolado tiene certificado ASR válido y SRT junto al mp4."""
    import contextlib
    import pipeline.shorts_native as sn
    import pipeline.shorts_tts as stt
    import pipeline.shorts_media as sm
    import pipeline.shorts_standalone as sa
    from pipeline import narration_verify as nv
    from database.db import init_db

    out_dir = tmp_path / "output"
    (out_dir / "videos" / "shorts").mkdir(parents=True)
    db_path = tmp_path / "s.db"
    init_db(str(db_path))
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(_SHORTS_DDL)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS topic_consumed (
                id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER,
                label TEXT, kind TEXT, ref_id INTEGER
            )
        """)
    import config.settings as _settings
    monkeypatch.setattr(_settings, "DATABASE_PATH", str(db_path), raising=False)
    monkeypatch.setattr(_settings, "OUTPUT_DIR", out_dir, raising=False)

    class _FakePipeline:
        def __init__(self, slug):
            self.config = SimpleNamespace(
                SHORTS_MAX_DURATION_SEC=58.0, TTS_STRATEGY={},
                CANAL_NAME=slug,
            )
            self._theme_context = None

        def _phase_script_short(self, content):
            return {"titulo": "T", "hook_text": "h",
                    "bloques": [{"tipo": "hook", "texto": "hola mundo"}]}

    monkeypatch.setattr(sn, "NativeShortsPipeline", _FakePipeline)

    def _fake_prepare(cand, cfg):
        return cand, [], {"needs_regeneration": False}

    monkeypatch.setattr(stt, "prepare_short_script", _fake_prepare)
    monkeypatch.setattr(stt, "voice_aware_word_budget", lambda *a, **k: 90)
    monkeypatch.setattr(stt, "prosody_budget_params", lambda cfg: (0, 0))
    monkeypatch.setattr(stt, "trim_blocks_sentences", lambda b, **k: (b, {}))

    def _fake_synth(bloques, ch_config, output_audio_path, output_srt_path):
        Path(output_audio_path).write_bytes(b"mp3")
        Path(output_srt_path).write_text("1\n00:00:00,000 --> 00:00:01,000\nhola\n", encoding="utf-8")
        nv.write_marker(output_audio_path, {"ok": True, "coverage": 0.99})
        return {"duration_sec": 30.0, "timestamps": []}

    monkeypatch.setattr(stt, "synthesize_shorts_blocks", _fake_synth)
    monkeypatch.setattr(sm, "fetch_short_assets_exhaustive", lambda **k: [{"x": 1}])
    monkeypatch.setattr(sm, "has_sufficient_visual_assets", lambda a, r: True)
    monkeypatch.setattr(sm, "sanitize_short_scene_ranges", lambda r, *a, **k: r)

    def _fake_render(assets, audio_path, output_path, audio_duration, srt_path,
                     scene_ranges, max_duration_sec=None):
        Path(output_path).write_bytes(b"rendered-mp4")

    monkeypatch.setattr(sa, "_render_shorts_dist_aware", _fake_render)
    monkeypatch.setattr(sm, "validate_short_render", lambda *a, **k: {"duration_sec": 30.0})

    sid = sa.run_standalone_short(
        "canal2", {"title": "Tema", "tema": "Tema", "hook": "h"},
        channel_id=3, generate_only=True,
    )
    assert sid, "el short debería encolarse"
    with sqlite3.connect(str(db_path)) as conn:
        status, fp = conn.execute(
            "SELECT status, file_path FROM shorts WHERE id=?", (sid,)
        ).fetchone()
    assert status == "generated"
    mp4 = Path(fp)
    assert mp4.exists()
    assert nv.has_valid_video_marker(mp4), "el marcador ASR debe sobrevivir al move"
    assert (mp4.parent / f"{mp4.stem}_subtitles.srt").exists()
    with sqlite3.connect(str(db_path)) as conn:
        script_text = conn.execute(
            "SELECT script_text FROM shorts WHERE id=?", (sid,)
        ).fetchone()[0]
    assert "hola mundo" in (script_text or "")


def test_standalone_without_audio_marker_not_enqueued(tmp_path, monkeypatch):
    """Sin certificado ASR en el audio no se encola (fail-closed)."""
    import pipeline.shorts_native as sn
    import pipeline.shorts_tts as stt
    import pipeline.shorts_media as sm
    import pipeline.shorts_standalone as sa
    from database.db import init_db

    out_dir = tmp_path / "output"
    (out_dir / "videos" / "shorts").mkdir(parents=True)
    db_path = tmp_path / "s.db"
    init_db(str(db_path))
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(_SHORTS_DDL)
    import config.settings as _settings
    monkeypatch.setattr(_settings, "DATABASE_PATH", str(db_path), raising=False)
    monkeypatch.setattr(_settings, "OUTPUT_DIR", out_dir, raising=False)

    class _FakePipeline:
        def __init__(self, slug):
            self.config = SimpleNamespace(
                SHORTS_MAX_DURATION_SEC=58.0, TTS_STRATEGY={}, CANAL_NAME=slug)
            self._theme_context = None

        def _phase_script_short(self, content):
            return {"titulo": "T", "hook_text": "h",
                    "bloques": [{"tipo": "hook", "texto": "hola mundo"}]}

    monkeypatch.setattr(sn, "NativeShortsPipeline", _FakePipeline)
    monkeypatch.setattr(stt, "prepare_short_script",
                        lambda cand, cfg: (cand, [], {"needs_regeneration": False}))
    monkeypatch.setattr(stt, "voice_aware_word_budget", lambda *a, **k: 90)
    monkeypatch.setattr(stt, "prosody_budget_params", lambda cfg: (0, 0))
    monkeypatch.setattr(stt, "trim_blocks_sentences", lambda b, **k: (b, {}))

    def _fake_synth(bloques, ch_config, output_audio_path, output_srt_path):
        Path(output_audio_path).write_bytes(b"mp3")
        Path(output_srt_path).write_text("hola", encoding="utf-8")
        # SIN marcador ASR
        return {"duration_sec": 30.0, "timestamps": []}

    monkeypatch.setattr(stt, "synthesize_shorts_blocks", _fake_synth)
    monkeypatch.setattr(sm, "fetch_short_assets_exhaustive", lambda **k: [{"x": 1}])
    monkeypatch.setattr(sm, "has_sufficient_visual_assets", lambda a, r: True)
    monkeypatch.setattr(sm, "sanitize_short_scene_ranges", lambda r, *a, **k: r)
    monkeypatch.setattr(sa, "_render_shorts_dist_aware",
                        lambda assets, audio_path, output_path, *a, **k: Path(output_path).write_bytes(b"x"))
    monkeypatch.setattr(sm, "validate_short_render", lambda *a, **k: {"duration_sec": 30.0})

    sid = sa.run_standalone_short(
        "canal2", {"title": "Tema", "tema": "Tema", "hook": "h"},
        channel_id=3, generate_only=True,
    )
    assert sid is None
