"""Cross-process RAM admission for heavy local phases (nov 2026).

Between 2026-11-25 and 11-27 the kernel OOM-killed five Autotube generation
workers (10-13 GB RSS each). Every one was in TTS/ASR/render and was reported
as ``Worker exited with code -9``, losing a whole video per event.

``_check_ram_gate`` alone cannot prevent that: it is a check-then-act. Two
workers (e.g. two long-forms, or a long-form plus a short render) both observe
enough free memory and both load Kokoro/Whisper. This module adds a *reservation*
in a shared directory guarded by ``flock``: a phase declares how much memory it
is about to use, and a second one waits until the budget is free.

Design rules:
- Fail-open. If the mechanism is disabled or raises, callers proceed exactly as
  before; a broken admission must never stop production.
- Reservations expire when the owning PID dies or after a TTL, so a crashed
  worker cannot block TTS forever.
- Only local RAM-heavy phases (TTS, ASR) need this: uploads are network-bound.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

logger = logging.getLogger("autotube.resource_admission")

_DEFAULT_DIR = "/tmp/autotube-admission"
_TTL_SEC = int(os.getenv("AUTOTUBE_ADMISSION_TTL_SEC", "10800") or 10800)


def enabled() -> bool:
    raw = os.getenv("RESOURCE_ADMISSION_ENABLED")
    if raw is None:
        return True
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _dir() -> Path:
    path = Path(os.getenv("AUTOTUBE_ADMISSION_DIR", _DEFAULT_DIR))
    path.mkdir(parents=True, exist_ok=True)
    return path


def mem_available_mb() -> int:
    """Available RAM in MB (``MemAvailable``), or -1 when unreadable."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return -1


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return True


def _reservations() -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        base = _dir()
    except Exception:
        return out
    now = time.time()
    for path in base.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        pid = int(data.get("pid") or 0)
        started = float(data.get("started") or 0)
        if not _pid_alive(pid) or (now - started) > _TTL_SEC:
            try:
                path.unlink()
                logger.warning(
                    "Admisión: reserva huérfana liberada (%s, pid=%s)", path.name, pid,
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        out[path.stem] = data
    return out


class MemoryBudgetExceeded(RuntimeError):
    """The current phase grew past the RAM ceiling: abort before the OOM kill."""


def _proc_mem_mb(key: str) -> int:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + ":"):
                    return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return -1


def total_mem_mb() -> int:
    return _proc_mem_mb("MemTotal")


def rss_mb(pid: int | None = None) -> int:
    """Resident set size of this process (or ``pid``) in MB, -1 if unreadable."""
    path = "/proc/self/status" if not pid else f"/proc/{pid}/status"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:  # noqa: BLE001
        pass
    return -1


def guard_memory(kind: str, *, context: str = "") -> None:
    """Stop a heavy phase BEFORE the kernel OOM-kills the whole service.

    The reservation in :func:`acquire` is a check at admission time; a phase
    can still grow while it runs (Kokoro keeps decoded audio in memory, the
    ASR loads torch next to it). On 2026-11-30 a long-form worker reached
    13.6 GB RSS and the kernel killed the service, taking every concurrent
    job with it. This is the in-flight ceiling.

    Raises :class:`MemoryBudgetExceeded` (message contains "RAM insuficiente"
    so the job is retried as a resource failure, never as a content defect).
    Fail-open when the kernel does not expose the numbers.
    """
    max_pct = float(os.getenv("RESOURCE_GUARD_MAX_RSS_PCT", "55") or 55)
    min_available = int(os.getenv("RESOURCE_GUARD_MIN_AVAILABLE_MB", "900") or 900)
    if max_pct <= 0:
        return
    total = total_mem_mb()
    rss = rss_mb()
    avail = mem_available_mb()
    if total <= 0 or rss < 0 or avail < 0:
        return
    ceiling = int(total * max_pct / 100.0)
    if rss <= ceiling and avail >= min_available:
        return
    raise MemoryBudgetExceeded(
        f"RAM insuficiente (guardia de memoria) {kind}"
        f"{f' [{context}]' if context else ''}: "
        f"RSS {rss} MB de {total} MB (tope {ceiling} MB), "
        f"disponible {avail} MB (mínimo {min_available} MB)"
    )


class Ticket:
    """A granted reservation. Always ``release()`` it in a ``finally``."""

    def __init__(self, token: str, kind: str, budget_mb: int):
        self.token = token
        self.kind = kind
        self.budget_mb = budget_mb
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            (_dir() / f"{self.token}.json").unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Admisión: no se pudo liberar %s: %s", self.token, exc)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def acquire(kind: str, budget_mb: int, *, wait_sec: int = 0,
            poll_sec: float = 10.0) -> Ticket | None:
    """Reserve ``budget_mb`` for ``kind``. Returns a Ticket or ``None``.

    ``None`` means "not admitted within ``wait_sec``". Callers must treat it as
    a resource shortage (retryable job failure), never as a content defect.
    """
    if not enabled():
        # Kill-switch: el llamador sigue como antes (fail-open explícito).
        return Ticket("disabled", kind, 0)
    budget_mb = max(0, int(budget_mb))
    deadline = time.monotonic() + max(0, int(wait_sec))
    while True:
        try:
            base = _dir()
            token = f"{kind}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            with open(base / "admission.lock", "a+", encoding="utf-8") as lock:
                try:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                except Exception:  # noqa: BLE001 — sin flock seguimos (best effort)
                    pass
                reserved = sum(int(r.get("budget_mb") or 0)
                               for r in _reservations().values())
                avail = mem_available_mb()
                if avail < 0:
                    return Ticket(token, kind, 0)  # sin medición: no bloquear
                if avail - reserved >= budget_mb:
                    (base / f"{token}.json").write_text(json.dumps({
                        "kind": kind, "pid": os.getpid(), "budget_mb": budget_mb,
                        "started": time.time(),
                    }), encoding="utf-8")
                    logger.info(
                        "Admisión %s: reservados %d MB (disponible=%d, reservado=%d)",
                        kind, budget_mb, avail, reserved,
                    )
                    return Ticket(token, kind, budget_mb)
                logger.debug(
                    "Admisión %s: esperando (disponible=%d, reservado=%d, "
                    "necesario=%d)", kind, avail, reserved, budget_mb,
                )
        except Exception as exc:  # noqa: BLE001 — fail-open
            logger.debug("Admisión %s no disponible (fail-open): %s", kind, exc)
            return Ticket(f"{kind}-bypass", kind, 0)
        if time.monotonic() >= deadline:
            logger.warning(
                "Admisión %s: sin presupuesto de %d MB tras %ss — se cede el turno",
                kind, budget_mb, wait_sec,
            )
            return None
        time.sleep(max(1.0, poll_sec))
