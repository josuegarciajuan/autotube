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


# ── guardia de memoria en vuelo (nov 2026) ───────────────────────
# El 30-nov un worker long-form llegó a 13.6 GB RSS y el kernel mató el
# servicio entero (code -9). La reserva es check-then-act: hace falta un tope
# mientras la fase corre.

def _mock_mem(monkeypatch, *, total, rss, avail):
    monkeypatch.setattr(ra, "total_mem_mb", lambda: total)
    monkeypatch.setattr(ra, "rss_mb", lambda pid=None: rss)
    monkeypatch.setattr(ra, "mem_available_mb", lambda: avail)


def test_guard_memory_allows_roomy_process(monkeypatch):
    monkeypatch.delenv("RESOURCE_GUARD_MAX_RSS_PCT", raising=False)
    monkeypatch.delenv("RESOURCE_GUARD_MIN_AVAILABLE_MB", raising=False)
    _mock_mem(monkeypatch, total=18000, rss=3000, avail=9000)
    ra.guard_memory("tts", context="bloque 1/83")


def test_guard_memory_aborts_when_rss_exceeds_ceiling(monkeypatch):
    monkeypatch.setenv("RESOURCE_GUARD_MAX_RSS_PCT", "55")
    monkeypatch.setenv("RESOURCE_GUARD_MIN_AVAILABLE_MB", "500")
    _mock_mem(monkeypatch, total=18000, rss=13600, avail=2000)
    try:
        ra.guard_memory("tts", context="bloque 67/83")
    except ra.MemoryBudgetExceeded as exc:
        msg = str(exc)
        assert "RAM insuficiente" in msg
        assert "bloque 67/83" in msg
    else:  # pragma: no cover
        raise AssertionError("debía abortar por RSS por encima del tope")


def test_guard_memory_aborts_when_no_ram_left(monkeypatch):
    monkeypatch.setenv("RESOURCE_GUARD_MAX_RSS_PCT", "90")
    monkeypatch.setenv("RESOURCE_GUARD_MIN_AVAILABLE_MB", "900")
    _mock_mem(monkeypatch, total=18000, rss=5000, avail=400)
    try:
        ra.guard_memory("tts")
    except ra.MemoryBudgetExceeded:
        return
    raise AssertionError("debía abortar por RAM disponible por debajo del mínimo")


def test_guard_memory_is_fail_open_without_metrics(monkeypatch):
    monkeypatch.setenv("RESOURCE_GUARD_MAX_RSS_PCT", "55")
    _mock_mem(monkeypatch, total=-1, rss=-1, avail=-1)
    ra.guard_memory("tts")
