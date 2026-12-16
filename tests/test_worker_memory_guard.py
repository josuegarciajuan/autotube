"""Tests for the per-worker RSS guard and optional systemd scope wrapper."""

import threading
import time

import pytest

from api.services import worker_isolation as iso
from api.services import worker_memory_guard as guard


def test_guard_disabled_returns_none(monkeypatch):
    monkeypatch.setenv("WORKER_RSS_GUARD_ENABLED", "false")
    assert guard.start_memory_guard(job_id=1) is None


def test_guard_triggers_callback_and_exit_on_high_rss(monkeypatch):
    monkeypatch.setenv("WORKER_RSS_GUARD_ENABLED", "true")
    done = threading.Event()
    seen = {}

    def _on_exceed(rss, limit):
        seen["rss"] = rss
        seen["limit"] = limit
        done.set()

    exited = threading.Event()

    def _exit(code):
        seen["exit"] = code
        exited.set()

    stop = guard.start_memory_guard(
        job_id=1, video_id=2, limit_mb=100, interval_sec=0.01,
        sampler=lambda: 150.0, on_exceed=_on_exceed, exit_func=_exit,
    )
    assert stop is not None
    assert done.wait(timeout=2)
    assert exited.wait(timeout=2)
    assert seen["rss"] == 150.0 and seen["limit"] == 100.0
    assert seen["exit"] == 137


def test_guard_does_not_trigger_under_limit(monkeypatch):
    monkeypatch.setenv("WORKER_RSS_GUARD_ENABLED", "true")
    seen = {"exit": False}
    stop = guard.start_memory_guard(
        job_id=1, limit_mb=100, interval_sec=0.01,
        sampler=lambda: 50.0,
        on_exceed=lambda r, l: seen.__setitem__("exit", True),
        exit_func=lambda code: seen.__setitem__("exit", True),
    )
    time.sleep(0.05)
    stop.set()
    assert seen["exit"] is False


def test_default_on_exceed_updates_db(monkeypatch):
    calls = {"job": [], "video": []}

    class _DB:
        def update_video(self, video_id, **kw):
            calls["video"].append((video_id, kw))

        def update_job(self, job_id, **kw):
            calls["job"].append((job_id, kw))

    db = _DB()
    stop = guard.start_memory_guard(
        job_id=9, video_id=8, db=db, limit_mb=10, interval_sec=0.01,
        sampler=lambda: 20.0, exit_func=lambda code: None,
    )
    time.sleep(0.05)
    stop.set()
    assert calls["job"] and calls["job"][0][1]["status"] == "failed"
    assert "memory guard" in calls["job"][0][1]["error_msg"]
    assert calls["video"] and calls["video"][0][1]["progress_phase"] == "memory_guard"


def test_wrap_worker_command_disabled_by_default(monkeypatch):
    monkeypatch.setenv("WORKER_SYSTEMD_SCOPE", "false")
    cmd = ["python3", "worker.py", "--job-id", "1"]
    assert iso.wrap_worker_command(cmd, 1) == cmd


def test_wrap_worker_command_with_systemd_scope(monkeypatch):
    monkeypatch.setenv("WORKER_SYSTEMD_SCOPE", "true")
    monkeypatch.setenv("WORKER_SYSTEMD_SCOPE_PROPERTIES", "MemoryHigh=3G,MemoryMax=4G")
    monkeypatch.setattr(iso.shutil, "which", lambda name: "/usr/bin/systemd-run")
    cmd = ["python3", "worker.py", "--job-id", "7"]
    wrapped = iso.wrap_worker_command(cmd, 7)
    assert wrapped[0] == "/usr/bin/systemd-run"
    assert "--scope" in wrapped
    assert any(p.startswith("--unit=autotube-worker-7-") for p in wrapped)
    assert "--property=MemoryHigh=3G" in wrapped
    assert "--property=MemoryMax=4G" in wrapped
    assert wrapped[-len(cmd):] == cmd


def test_wrap_worker_command_falls_back_without_systemd_run(monkeypatch):
    monkeypatch.setenv("WORKER_SYSTEMD_SCOPE", "true")
    monkeypatch.setattr(iso.shutil, "which", lambda name: None)
    cmd = ["python3", "worker.py", "--job-id", "7"]
    assert iso.wrap_worker_command(cmd, 7) == cmd
