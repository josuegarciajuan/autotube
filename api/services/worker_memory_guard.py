"""Per-worker RSS self-guard.

Workers spawned by the API (``start_new_session=True``) still live inside the
``autotube-panel.service`` cgroup (MemoryHigh=5G, MemoryMax=6G, KillMode=process).
A worker that balloons to ~5 GB (e.g. faster-whisper on a 2h audio) pushes the
cgroup into reclaim/throttle; the API event loop then stalls in D state and the
systemd watchdog kills it in a loop.

This module starts a lightweight daemon thread inside each worker. It samples
the worker's RSS (plus descendant processes such as ffmpeg/multiprocessing
children) every ``WORKER_RSS_CHECK_INTERVAL_SEC`` seconds and, before crossing
``WORKER_MAX_RSS_MB``, invokes an ``on_exceed`` callback (to mark the job failed
and requeue it), kills its own children and hard-exits the worker. The API and
the rest of the cgroup stay responsive.

Kill-switches:
  - ``WORKER_RSS_GUARD_ENABLED=false`` disables the guard completely.
  - ``WORKER_MAX_RSS_MB`` (default 3584) sets the limit.
  - ``WORKER_RSS_CHECK_INTERVAL_SEC`` (default 10) sets the poll interval.

Limitations: a daemon thread needs the GIL periodically; a C extension that
holds the GIL forever could delay the guard (rare in practice; faster-whisper,
ffmpeg and most numpy/torch paths release it).
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger("autotube.worker_memory_guard")

DEFAULT_MAX_RSS_MB = 3584
DEFAULT_CHECK_INTERVAL_SEC = 10.0


def _env_truthy(name: str, default: str = "true") -> bool:
    return os.environ.get(name, default).strip().lower() not in (
        "0", "false", "no", "off", "",
    )


def guard_enabled() -> bool:
    return _env_truthy("WORKER_RSS_GUARD_ENABLED", "true")


def max_rss_mb() -> float:
    try:
        value = float(os.environ.get("WORKER_MAX_RSS_MB", DEFAULT_MAX_RSS_MB))
        return value if value > 0 else float(DEFAULT_MAX_RSS_MB)
    except (TypeError, ValueError):
        return float(DEFAULT_MAX_RSS_MB)


def check_interval_sec() -> float:
    try:
        value = float(
            os.environ.get("WORKER_RSS_CHECK_INTERVAL_SEC", DEFAULT_CHECK_INTERVAL_SEC)
        )
        return value if value > 0 else DEFAULT_CHECK_INTERVAL_SEC
    except (TypeError, ValueError):
        return DEFAULT_CHECK_INTERVAL_SEC


def current_rss_mb(include_children: bool = True) -> float:
    """Current RSS of this process (+ descendants) in MiB."""
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        total = proc.memory_info().rss
        if include_children:
            try:
                for child in proc.children(recursive=True):
                    try:
                        total += child.memory_info().rss
                    except Exception:
                        pass
            except Exception:
                pass
        return total / (1024.0 * 1024.0)
    except Exception:
        pass
    try:
        with open("/proc/self/statm", "r") as fh:
            resident_pages = int(fh.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024.0 * 1024.0)
    except Exception:
        return 0.0


def _kill_child_processes() -> None:
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        children = proc.children(recursive=True)
    except Exception:
        return
    for child in reversed(children):
        try:
            child.kill()
        except Exception:
            pass


def _default_on_exceed(job_id, video_id, db, rss_mb: float, limit_mb: float) -> None:
    msg = (
        f"memory guard: worker RSS {rss_mb:.0f}MB exceeded limit "
        f"{limit_mb:.0f}MB — self-terminated"
    )
    if db is None:
        try:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
        except Exception:
            db = None
    if db is None:
        return
    if video_id:
        try:
            db.update_video(
                video_id, status="error", progress_phase="memory_guard",
                error_message=msg[:500],
            )
        except Exception as exc:
            logger.warning("memory guard: could not update video #%s: %s", video_id, exc)
    try:
        db.update_job(int(job_id), status="failed", error_msg=msg[:500])
    except Exception as exc:
        logger.warning("memory guard: could not update job #%s: %s", job_id, exc)


def start_memory_guard(
    *,
    job_id: int,
    video_id=None,
    db=None,
    logger_override=None,
    on_exceed=None,
    limit_mb: float | None = None,
    interval_sec: float | None = None,
    sampler=None,
    include_children: bool = True,
    exit_func=None,
):
    """Start the per-worker RSS guard thread. Returns its stop Event or None."""
    if not guard_enabled():
        return None
    log = logger_override or logger
    limit = float(limit_mb) if limit_mb is not None else max_rss_mb()
    interval = float(interval_sec) if interval_sec is not None else check_interval_sec()
    sample = sampler or (lambda: current_rss_mb(include_children=include_children))
    do_exit = exit_func or os._exit
    stop = threading.Event()

    def _run() -> None:
        while not stop.wait(interval):
            try:
                rss = float(sample())
            except Exception:
                continue
            if rss >= limit:
                msg = (
                    f"memory guard: worker RSS {rss:.0f}MB exceeded limit "
                    f"{limit:.0f}MB — self-terminated"
                )
                log.critical(
                    "MEMORY GUARD: job=%s video=%s %s (pid=%s)",
                    job_id, video_id, msg, os.getpid(),
                )
                try:
                    if on_exceed is not None:
                        on_exceed(rss, limit)
                    else:
                        _default_on_exceed(job_id, video_id, db, rss, limit)
                except Exception as exc:
                    log.error("memory guard callback failed: %s", exc)
                try:
                    _kill_child_processes()
                except Exception:
                    pass
                try:
                    do_exit(137)
                except Exception:
                    pass
                return

    thread = threading.Thread(
        target=_run, daemon=True, name=f"rss-guard-{job_id}",
    )
    thread.start()
    log.info(
        "Memory guard active: job=%s limit=%.0f MB interval=%.0fs (pid=%s)",
        job_id, limit, interval, os.getpid(),
    )
    return stop
