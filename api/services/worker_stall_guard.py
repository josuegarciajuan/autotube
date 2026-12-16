"""Stalled-worker guard for long-form generation jobs.

The worker emits a heartbeat every 30s from a daemon thread, so a job can look
"alive" while its main thread is blocked indefinitely (e.g. inside a hung
transcription / C extension / external wait).  ``cleanup_orphaned_jobs`` only
reaps jobs whose heartbeat is stale, and ``lifecycle_monitor`` only *alerts* on
frozen progress.  This module closes the gap: when a running job's progress
signature has not changed for ``WORKER_STALL_TIMEOUT_MIN`` minutes and its
worker process is verifiably alive, kill the worker and make the job retryable.

Design constraints:
  - Never kill an unrelated PID: the process command line must contain
    ``full_pipeline_worker.py`` / ``shorts_worker.py`` and ``--job-id <id>``.
  - Reuse the existing requeue mechanics (bounded by ``MAX_RETRY_ATTEMPTS``):
    job status -> ``queued`` and video ``error/queued_retry``.
  - If the worker already self-requeued while handling SIGTERM, do not
    double-requeue.
  - If the worker PID is missing/unverifiable, leave the row to the existing
    heartbeat-based orphan detector and only log.
"""

from __future__ import annotations

import logging
import os
import signal
import time

logger = logging.getLogger("autotube.worker_stall_guard")

# Default 60 min (>= 45 min, same ballpark as HEARTBEAT_ORPHAN_TIMEOUT_MIN).
WORKER_STALL_TIMEOUT_MIN = int(
    os.environ.get("WORKER_STALL_TIMEOUT_MIN", "60") or 60
)
WORKER_STALL_KILL_ENABLED = os.environ.get(
    "WORKER_STALL_KILL_ENABLED", "true"
).strip().lower() not in ("0", "false", "no", "off")
# Grace period between SIGTERM and SIGKILL for the stalled worker.
WORKER_STALL_KILL_GRACE_SEC = float(
    os.environ.get("WORKER_STALL_KILL_GRACE_SEC", "1.5") or 1.5
)

_WORKER_MARKERS = ("full_pipeline_worker.py", "shorts_worker.py")


def kill_enabled() -> bool:
    return bool(WORKER_STALL_KILL_ENABLED)


def effective_timeout_min(stall_threshold_min: float = 0.0) -> float:
    """Kill threshold: never below the per-phase alert threshold."""
    try:
        threshold = float(WORKER_STALL_TIMEOUT_MIN or 0)
    except (TypeError, ValueError):
        threshold = 60.0
    return max(threshold, float(stall_threshold_min or 0.0))


def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = open(f"/proc/{int(pid)}/cmdline", "rb").read()
    except (OSError, ValueError, TypeError):
        return []
    if not raw:
        return []
    return [p.decode("utf-8", "ignore") for p in raw.split(b"\x00") if p]


def pid_matches_worker(pid, job_id) -> bool:
    """True only when ``pid`` is a live autotube worker for ``job_id``.

    Guards against PID reuse: we never signal a process unless its cmdline
    names a worker script and carries the matching ``--job-id``.
    """
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    args = _read_cmdline(pid_i)
    if not args:
        return False
    joined = " ".join(args)
    if not any(marker in joined for marker in _WORKER_MARKERS):
        return False
    try:
        idx = args.index("--job-id")
        if idx + 1 < len(args) and str(args[idx + 1]) == str(job_id):
            return True
    except ValueError:
        pass
    # Tolerate "--job-id=<id>" form.
    return f"--job-id={job_id}" in args


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_worker_process(pid: int, job_id, grace_sec: float | None = None) -> bool:
    """SIGTERM then SIGKILL a verified worker process. Returns True if signalled."""
    if not pid_matches_worker(pid, job_id):
        return False
    grace = WORKER_STALL_KILL_GRACE_SEC if grace_sec is None else grace_sec
    try:
        os.kill(int(pid), signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError as exc:
        logger.debug("Could not SIGTERM worker pid=%s job=%s: %s", pid, job_id, exc)
        return False
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        if not _pid_alive(int(pid)):
            return True
        time.sleep(0.1)
    if _pid_alive(int(pid)):
        try:
            os.kill(int(pid), signal.SIGKILL)
            logger.warning(
                "Stalled worker job #%s pid=%s ignored SIGTERM — sent SIGKILL",
                job_id, pid,
            )
        except ProcessLookupError:
            pass
        except OSError as exc:
            logger.warning(
                "Could not SIGKILL stalled worker pid=%s job=%s: %s",
                pid, job_id, exc,
            )
    return True


def _requeue_or_fail(db, job_id: int, video_id, error_msg: str) -> bool:
    """Mark job retryable (bounded) or permanently failed. Returns requeued."""
    retries = 0
    try:
        from config.settings import MAX_RETRY_ATTEMPTS
        max_retries = max(1, int(MAX_RETRY_ATTEMPTS))
    except Exception:
        max_retries = 3
    try:
        retries = int(db.increment_retry(job_id) or 0)
    except Exception as exc:
        logger.debug("Stall guard: increment_retry failed for job #%s: %s", job_id, exc)

    if retries < max_retries:
        note = f" [retry {retries}/{max_retries} queued]"
        try:
            db.update_job_requeue(job_id, error_msg=(error_msg[:470] + note))
            if video_id:
                db.update_video(
                    video_id, status="error", progress_phase="queued_retry",
                    error_message=(error_msg[:420] + note),
                )
            return True
        except Exception as exc:
            logger.warning(
                "Stall guard: could not requeue job #%s after kill: %s", job_id, exc,
            )
            return False

    # Retries exhausted: leave a terminal, retryable-in-UI error state.
    try:
        if video_id:
            db.update_video(
                video_id, status="error", progress_phase="stalled",
                error_message=(error_msg[:450] + " (retries exhausted)"),
            )
    except Exception:
        pass
    logger.warning(
        "Stall guard: job #%s retries exhausted (%d/%d) — leaving failed",
        job_id, retries, max_retries,
    )
    return False


def handle_stalled_job(db, job_row: dict, stalled_min: float) -> dict:
    """Kill a verified stalled worker and make the job retryable.

    ``job_row`` needs at least ``job_id``; ``video_id`` is optional.
    Returns a small result dict for logging/tests.
    """
    job_id = job_row.get("job_id")
    video_id = job_row.get("video_id")
    if not job_id:
        return {"killed": False, "reason": "no_job_id"}
    try:
        job = db.get_job(int(job_id))
    except Exception as exc:
        logger.warning("Stall guard: get_job(%s) failed: %s", job_id, exc)
        return {"killed": False, "reason": "db_error"}
    if not job or str(job.get("status") or "") != "running":
        return {"killed": False, "reason": "not_running"}

    worker_pid = job.get("worker_pid")
    if not worker_pid or not pid_matches_worker(worker_pid, job_id):
        logger.warning(
            "Stall guard: job #%s frozen %.0f min but worker_pid=%s is not a "
            "verified live worker for this job — leaving to orphan detector",
            job_id, stalled_min, worker_pid,
        )
        return {"killed": False, "reason": "worker_not_verified"}

    logger.warning(
        "Stall guard: job #%s frozen %.0f min — terminating worker pid=%s",
        job_id, stalled_min, worker_pid,
    )
    signalled = terminate_worker_process(int(worker_pid), job_id)
    if not signalled:
        return {"killed": False, "reason": "signal_failed"}

    # The worker may have handled SIGTERM and requeued itself (its finally
    # block calls _maybe_requeue_transient). Re-read before touching the DB.
    try:
        job_after = db.get_job(int(job_id))
    except Exception:
        job_after = None
    status_after = str((job_after or {}).get("status") or "")
    if status_after == "queued":
        logger.info(
            "Stall guard: job #%s already requeued by worker on SIGTERM", job_id,
        )
        return {"killed": True, "requeued": True, "reason": "requeued_by_worker"}

    error_msg = (
        f"Worker stalled: no progress for {int(stalled_min)} min "
        f"(timeout {int(effective_timeout_min())} min) — worker killed"
    )
    if status_after == "running" or not status_after:
        try:
            db.update_job(int(job_id), status="failed", error_msg=error_msg[:500])
        except Exception as exc:
            logger.warning("Stall guard: could not mark job #%s failed: %s", job_id, exc)
    requeued = _requeue_or_fail(db, int(job_id), video_id, error_msg)
    logger.warning(
        "Stall guard: job #%s killed (requeued=%s, stalled=%.0f min)",
        job_id, requeued, stalled_min,
    )
    return {"killed": True, "requeued": requeued, "reason": "killed"}
