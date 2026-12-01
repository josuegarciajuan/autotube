"""Tests del gobierno de recursos del agente egress (nodo compartido).

Un nodo pequeño no puede sostener dos Chromium a la vez ni arrancar uno cuando
el host está sin RAM. En ambos casos el agente devuelve error (reintentable) y
NUNCA cae a la IP del servidor principal.
"""
from __future__ import annotations

import fcntl
import threading
import time

import pytest

from egress_agent import browser as bmod
from egress_agent.config import AgentConfig


def test_chromium_slot_is_exclusive(tmp_path):
    lock = tmp_path / "chromium.lock"
    order: list[str] = []

    def worker(name: str, hold: float):
        with bmod.ChromiumSlot(str(lock), timeout_s=10):
            order.append(f"{name}:in")
            time.sleep(hold)
            order.append(f"{name}:out")

    t1 = threading.Thread(target=worker, args=("a", 0.4))
    t1.start()
    time.sleep(0.05)
    t2 = threading.Thread(target=worker, args=("b", 0.05))
    t2.start()
    t1.join()
    t2.join()

    # Nunca se solapan: a entra y sale antes de que b entre.
    assert order == ["a:in", "a:out", "b:in", "b:out"]


def test_chromium_slot_times_out(tmp_path):
    lock = tmp_path / "chromium.lock"
    fh = open(lock, "a+")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(RuntimeError):
            with bmod.ChromiumSlot(str(lock), timeout_s=1):
                pass
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def test_memory_guard_rejects_without_opening_browser(monkeypatch):
    cfg = AgentConfig(slug="canal6", min_available_mb=10**9)
    called = {"browser": False}

    def _fail(*a, **k):
        called["browser"] = True
        raise AssertionError("no debe abrirse el navegador")

    monkeypatch.setattr(bmod, "_run_browser_action_locked", _fail)
    res = bmod.run_browser_action(cfg, "mark_altered", {"video_id": "abc"})
    assert res["ok"] is False
    assert "RAM insuficiente" in res["error"]
    assert called["browser"] is False


def test_unknown_action_still_rejected(monkeypatch):
    cfg = AgentConfig(slug="canal6")
    res = bmod.run_browser_action(cfg, "accion_inventada", {})
    assert res["ok"] is False
    assert "desconocida" in res["error"]
