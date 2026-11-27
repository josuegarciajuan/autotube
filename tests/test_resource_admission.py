"""RAM admission must serialize heavy local phases across processes.

Incident nov 2026: five generation workers were OOM-killed (code -9) in three
days. ``_check_ram_gate`` is check-then-act; the shared reservation is what
prevents two workers from both loading Kokoro/Whisper.
"""

import json
import os

import pipeline.resource_admission as ra


def _setup(monkeypatch, tmp_path, avail_mb=8000):
    monkeypatch.setenv("AUTOTUBE_ADMISSION_DIR", str(tmp_path))
    monkeypatch.delenv("RESOURCE_ADMISSION_ENABLED", raising=False)
    monkeypatch.setattr(ra, "mem_available_mb", lambda: avail_mb)


def test_second_phase_waits_for_the_budget(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    first = ra.acquire("tts", 6000, wait_sec=0)
    assert first is not None
    assert first.kind == "tts"
    second = ra.acquire("tts", 6000, wait_sec=0, poll_sec=0.05)
    assert second is None, "no debe admitirse un segundo TTS con la RAM ocupada"
    first.release()
    third = ra.acquire("tts", 6000, wait_sec=0)
    assert third is not None
    third.release()


def test_release_is_idempotent(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    ticket = ra.acquire("asr", 2000, wait_sec=0)
    ticket.release()
    ticket.release()
    assert not list(tmp_path.glob("asr-*.json"))


def test_stale_reservation_is_reclaimed(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    # PID inexistente + presupuesto que agotaría la RAM si se contase.
    (tmp_path / "tts-dead.json").write_text(json.dumps({
        "kind": "tts", "pid": 999999, "budget_mb": 7000, "started": 0,
    }), encoding="utf-8")
    ticket = ra.acquire("tts", 6000, wait_sec=0)
    assert ticket is not None, "una reserva de un PID muerto no debe bloquear"
    ticket.release()


def test_disabled_is_fail_open(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("RESOURCE_ADMISSION_ENABLED", "false")
    ticket = ra.acquire("tts", 999999, wait_sec=0)
    assert ticket is not None and ticket.token == "disabled"
    ticket.release()


def test_unreadable_memory_does_not_block(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(ra, "mem_available_mb", lambda: -1)
    ticket = ra.acquire("tts", 999999, wait_sec=0)
    assert ticket is not None
    ticket.release()
