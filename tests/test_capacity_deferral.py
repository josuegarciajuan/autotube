"""Tests: diferimiento por capacidad vs fallo terminal (dic 2026).

Cubre:
  * guardia de RAM de generation_service: no deja job failed / vídeo error,
    re-encola el job (queued) sin consumir retry_count;
  * local_fallback_deferred en worker y en generation_service se trata como
    diferimiento recuperable con presupuesto propio, no como fallo terminal
    que agota MAX_RETRY_ATTEMPTS;
  * nunca se lanza un render local si hay otro long-form activo;
  * _dist_with_repair diferencia espera de capacidad (otro long-form / sin nodo)
    del timeout real y corta temprano si relanzar no aporta progreso.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pipeline_dist.orchestrator_dist import (
    DistributedOrchestrator,
    ScenePlanError,
)


# ── generation_service: guardia de RAM ─────────────────────────

class _SpawnFakeDB:
    def __init__(self):
        self.jobs = {}
        self.job_updates = []
        self.requeues = []
        self.video_updates = []
        self.slot_failures = []
        self.state = {}
        self.job = {"id": 1, "status": "queued", "error_msg": None}

    def get_channel(self, channel_id):
        return {"id": channel_id, "slug": "canal2", "name": "Canal 2"}

    def is_channel_spam_blocked(self, channel_id):
        return False

    def get_job(self, job_id):
        return dict(self.job, id=job_id)

    def update_job(self, job_id, **kwargs):
        self.job_updates.append((job_id, kwargs))
        if "status" in kwargs:
            self.job["status"] = kwargs["status"]
        return True

    def update_job_requeue(self, job_id, error_msg=None):
        self.requeues.append((job_id, error_msg))
        self.job["status"] = "queued"
        return None

    def count_running_longform_jobs(self):
        return 1  # hay otro long-form activo → entra la guardia de RAM

    def get_active_job_for_channel(self, channel_id):
        return None

    def get_video(self, video_id):
        return {"id": video_id, "status": "generating"}

    def update_video(self, video_id, **kwargs):
        self.video_updates.append((video_id, kwargs))

    def record_slot_dispatch_failure(self, job_id):
        self.slot_failures.append(job_id)
        return "cancelled"

    def get_system_state(self, key):
        return self.state.get(key)

    def set_system_state(self, key, value):
        self.state[key] = value


def test_ram_guard_defers_job_instead_of_terminal_error(monkeypatch):
    from api.services import generation_service as gs

    fake = _SpawnFakeDB()
    broadcast = AsyncMock()
    monkeypatch.setattr(gs, "_get_db", lambda: fake)
    monkeypatch.setattr(gs, "_broadcast_progress", broadcast)
    monkeypatch.setattr(gs, "_get_available_memory_mb", lambda: 1024)  # 1.0 GB
    monkeypatch.setattr(
        gs.settings, "effective_max_concurrent_longform_jobs",
        lambda: 2, raising=False,
    )
    monkeypatch.setattr(
        gs, "subprocess", type("SP", (), {
            "Popen": staticmethod(
                lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("no debe lanzarse worker con RAM baja")
                )
            )
        }),
    )

    out = asyncio.run(gs.start_generation_job_subprocess(
        job_id=1, channel_id=1, video_id=11, action="generate_only",
    ))

    assert out is None
    # Job re-encolado (queued), no failed.
    assert fake.requeues, "el job debe re-encolarse para el queue consumer"
    job_id, note = fake.requeues[0]
    assert job_id == 1
    assert "capacity_deferred" in note
    assert "ram too low" in note.lower()
    assert "deferred 1/" in note
    assert not any(
        kw.get("status") == "failed" for _jid, kw in fake.job_updates
    ), "RAM baja no debe marcar el job como failed"
    # El vídeo no queda en error terminal y no se gasta backoff de slot.
    assert fake.video_updates, "debe actualizar el vídeo a estado recuperable"
    vkwargs = fake.video_updates[-1][1]
    assert vkwargs.get("status") != "error"
    assert vkwargs.get("progress_phase") == "queued_retry"
    assert fake.slot_failures == [], "un diferimiento no consume intentos del slot"
    assert fake.state.get("capacity_deferral_count_1") == "1"


# ── local_fallback_deferred: diferimiento, no fallo terminal ──

class _RequeueFakeDB:
    def __init__(self, error_msg, state=None):
        self.error_msg = error_msg
        self.state = dict(state or {})
        self.requeues = []
        self.video_updates = []
        self.retries = 0

    def get_job(self, job_id):
        return {"id": job_id, "status": "failed",
                "error_msg": self.error_msg, "retry_count": 99}

    def increment_retry(self, job_id):
        self.retries += 1
        return self.retries

    def update_job_requeue(self, job_id, error_msg=None):
        self.requeues.append((job_id, error_msg))

    def update_video(self, video_id, **kwargs):
        self.video_updates.append((video_id, kwargs))

    def get_video(self, video_id):
        return {"id": video_id, "status": "error"}

    def get_system_state(self, key):
        return self.state.get(key)

    def set_system_state(self, key, value):
        self.state[key] = value


def test_worker_local_fallback_deferred_requeues_without_retry_budget(monkeypatch):
    from api.services.full_pipeline_worker import _maybe_requeue_transient

    monkeypatch.setenv("MAX_CAPACITY_DEFERRALS", "50")
    fake = _RequeueFakeDB(
        "ScenePlanError: local_fallback_deferred: render: "
        "1 long-form(s) en curso; no se lanza otro render local"
    )

    assert _maybe_requeue_transient(fake, 7, 11, "") is True
    assert fake.requeues and fake.requeues[0][0] == 7
    assert "capacity_deferred" in fake.requeues[0][1]
    assert "deferred 1/50" in fake.requeues[0][1]
    assert fake.retries == 0, "el diferimiento no consume retry_count"
    vkw = fake.video_updates[-1][1]
    assert vkw["progress_phase"] == "queued_retry"
    assert vkw["status"] != "error"


def test_worker_local_fallback_deferred_respects_deferral_budget(monkeypatch):
    from api.services.full_pipeline_worker import _maybe_requeue_transient

    monkeypatch.setenv("MAX_CAPACITY_DEFERRALS", "1")
    fake = _RequeueFakeDB(
        "ScenePlanError: local_fallback_deferred: render: otro long-form",
        state={"capacity_deferral_count_7": "1"},
    )
    assert _maybe_requeue_transient(fake, 7, 11, "") is False
    assert fake.requeues == []
    assert fake.retries == 0


def test_inprocess_local_fallback_deferred_requeues_without_retry(monkeypatch):
    from api.services import generation_service as gs

    monkeypatch.setenv("MAX_CAPACITY_DEFERRALS", "50")
    fake = _RequeueFakeDB(
        "ScenePlanError: local_fallback_deferred: render timeout"
    )
    monkeypatch.setattr(gs, "_get_db", lambda: fake)
    monkeypatch.setattr(gs.settings, "MAX_RETRY_ATTEMPTS", 3, raising=False)

    gs._auto_retry_if_transient(7, 11)

    assert fake.requeues and fake.requeues[0][0] == 7
    assert "capacity_deferred" in fake.requeues[0][1]
    assert fake.retries == 0, "el diferimiento no consume reintentos"
    vkw = fake.video_updates[-1][1]
    assert vkw["progress_phase"] == "queued_retry"
    assert vkw["status"] != "error"


# ── Nunca render local con otro long-form activo ──────────────

def test_phase_video_never_runs_local_render_with_other_active(monkeypatch):
    from orchestrator import PipelineOrchestrator

    monkeypatch.setenv("AUTOTUBE_DIST_RENDER_V2", "1")
    monkeypatch.setattr("pipeline.ram_governor.available_mb", lambda: 8192)

    class _DB:
        def count_running_longform_jobs(self):
            return 2  # yo + otro long-form activo

    orch = object.__new__(DistributedOrchestrator)
    orch.canal = "canal2"
    orch.db = _DB()

    def _boom(*_a, **_k):
        raise ScenePlanError("dist_repair_exhausted: render timeout")

    orch._pre_render_scenes_v2 = _boom

    called = {"local": False}

    def _local_render(self, *a, **k):
        called["local"] = True
        return {"video_path": "/tmp/never.mp4"}

    monkeypatch.setattr(PipelineOrchestrator, "phase_video", _local_render)

    with pytest.raises(ScenePlanError) as exc:
        orch.phase_video({}, {}, [], job_id=1)

    assert "local_fallback_deferred" in str(exc.value)
    assert "long-form" in str(exc.value)
    assert called["local"] is False, "nunca se lanza render local con otro activo"


# ── _dist_with_repair: capacidad (espera) vs timeout real ─────

def test_dist_with_repair_capacity_wait_does_not_consume_rounds():
    attempts = []
    waits = []
    calls = {"n": 0}

    def submit_fn(attempt):
        attempts.append(attempt)
        return f"e{len(attempts)}"

    def wait_fn(eid):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ScenePlanError("otro long-form en curso; no se lanza render local")
        return {"status": "done", "items": [1]}

    summary = DistributedOrchestrator._dist_with_repair(
        submit_fn=submit_fn,
        wait_fn=wait_fn,
        is_complete=lambda s: s.get("status") == "done",
        phase="render v2", canal="canalX", repair_rounds=0,
        obs_name="dist_render_repair",
        capacity_wait_sec=5, max_capacity_waits=4,
        sleep_fn=waits.append,
    )
    assert summary["status"] == "done"
    assert len(attempts) == 3
    # La ronda de reparación no avanza durante esperas de capacidad.
    assert set(attempts) == {0}
    assert waits == [5, 10]


def test_dist_with_repair_real_timeout_consumes_rounds_and_marker():
    submits = []
    sleeps = []

    def wait_fn(eid):
        raise ScenePlanError("render v2 timeout 1800s; cancelado")

    with pytest.raises(ScenePlanError) as exc:
        DistributedOrchestrator._dist_with_repair(
            submit_fn=lambda a: (submits.append(a) or f"e{a}"),
            wait_fn=wait_fn,
            is_complete=lambda s: False,
            phase="render v2", canal="canalX", repair_rounds=2,
            obs_name="dist_render_repair",
            capacity_wait_sec=5, max_capacity_waits=4,
            sleep_fn=sleeps.append,
        )
    assert "dist_repair_exhausted" in str(exc.value)
    assert len(submits) == 3  # intento inicial + 2 rondas
    assert sleeps == []


def test_dist_with_repair_stops_early_when_relaunch_makes_no_progress():
    submits = []
    sleeps = []

    def wait_fn(eid):
        return {"status": "done", "error": "unit failed",
                "progress": {"accepted": 1, "generated": 1}}

    with pytest.raises(ScenePlanError) as exc:
        DistributedOrchestrator._dist_with_repair(
            submit_fn=lambda a: (submits.append(a) or f"e{a}"),
            wait_fn=wait_fn,
            is_complete=lambda s: False,
            phase="render v2", canal="canalX", repair_rounds=3,
            obs_name="dist_render_repair",
            capacity_wait_sec=5, max_capacity_waits=4,
            sleep_fn=sleeps.append,
        )
    assert "dist_repair_exhausted" in str(exc.value)
    assert "sin progreso" in str(exc.value)
    assert len(submits) == 2, "no debe quemar todas las rondas sin progreso"
