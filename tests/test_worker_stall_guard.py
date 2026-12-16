"""Tests for stalled-worker detection, kill and bounded requeue."""

from api.services import worker_stall_guard as guard


class _FakeDB:
    def __init__(self):
        self.jobs = {
            10: {
                "id": 10, "status": "running", "worker_pid": 4242,
                "retry_count": 0, "video_id": 100,
            },
        }
        self.videos = {
            100: {"id": 100, "status": "generating", "progress_phase": "prep"},
        }
        self.requeues = 0

    def get_job(self, job_id):
        job = self.jobs.get(job_id)
        return dict(job) if job else None

    def update_job(self, job_id, **kwargs):
        self.jobs[job_id].update({k: v for k, v in kwargs.items() if v is not None})
        return True

    def increment_retry(self, job_id):
        self.jobs[job_id]["retry_count"] = int(
            self.jobs[job_id].get("retry_count") or 0
        ) + 1
        return self.jobs[job_id]["retry_count"]

    def update_job_requeue(self, job_id, error_msg=None):
        self.requeues += 1
        self.jobs[job_id]["status"] = "queued"
        self.jobs[job_id]["error_msg"] = error_msg

    def update_video(self, video_id, **kwargs):
        self.videos[video_id].update({k: v for k, v in kwargs.items() if v is not None})
        return True


def test_pid_matches_worker_checks_cmdline(monkeypatch):
    monkeypatch.setattr(
        guard, "_read_cmdline",
        lambda pid: ["python3", "api/services/full_pipeline_worker.py",
                     "--job-id", "18448", "--video-id", "1"],
    )
    assert guard.pid_matches_worker(123, 18448) is True
    assert guard.pid_matches_worker(123, 999) is False
    monkeypatch.setattr(
        guard, "_read_cmdline",
        lambda pid: ["python3", "some_other_process.py", "--job-id", "18448"],
    )
    assert guard.pid_matches_worker(123, 18448) is False


def test_unverified_worker_is_not_killed(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(guard, "pid_matches_worker", lambda pid, jid: False)
    called = {"kill": False}
    monkeypatch.setattr(
        guard, "terminate_worker_process",
        lambda *a, **k: called.__setitem__("kill", True) or True,
    )
    res = guard.handle_stalled_job(db, {"job_id": 10, "video_id": 100}, 90)
    assert res["killed"] is False
    assert res["reason"] == "worker_not_verified"
    assert called["kill"] is False
    assert db.jobs[10]["status"] == "running"


def test_killed_job_is_marked_failed_and_requeued(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(guard, "pid_matches_worker", lambda pid, jid: True)
    monkeypatch.setattr(guard, "terminate_worker_process", lambda *a, **k: True)
    res = guard.handle_stalled_job(db, {"job_id": 10, "video_id": 100}, 90)
    assert res == {"killed": True, "requeued": True, "reason": "killed"}
    assert db.jobs[10]["status"] == "queued"
    assert db.jobs[10]["retry_count"] == 1
    assert db.requeues == 1
    assert "Worker stalled" in db.jobs[10]["error_msg"]
    assert db.videos[100]["progress_phase"] == "queued_retry"


def test_worker_self_requeue_on_sigterm_is_not_double_requeued(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(guard, "pid_matches_worker", lambda pid, jid: True)

    def _terminate(pid, jid):
        # Simulate worker's finally block requeueing before returning
        db.jobs[10]["status"] = "queued"
        db.jobs[10]["retry_count"] = 1
        return True

    monkeypatch.setattr(guard, "terminate_worker_process", _terminate)
    res = guard.handle_stalled_job(db, {"job_id": 10, "video_id": 100}, 90)
    assert res["killed"] is True
    assert res["requeued"] is True
    assert res["reason"] == "requeued_by_worker"
    assert db.jobs[10]["retry_count"] == 1
    assert db.requeues == 0


def test_retries_exhausted_leaves_terminal_error(monkeypatch):
    db = _FakeDB()
    db.jobs[10]["retry_count"] = 3  # already at MAX_RETRY_ATTEMPTS
    monkeypatch.setattr(guard, "pid_matches_worker", lambda pid, jid: True)
    monkeypatch.setattr(guard, "terminate_worker_process", lambda *a, **k: True)
    res = guard.handle_stalled_job(db, {"job_id": 10, "video_id": 100}, 90)
    assert res["killed"] is True
    assert res["requeued"] is False
    assert db.jobs[10]["status"] == "failed"
    assert db.videos[100]["progress_phase"] == "stalled"
