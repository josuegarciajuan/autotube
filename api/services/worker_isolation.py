"""Optional cgroup isolation for worker subprocesses.

Workers spawned with ``subprocess.Popen(..., start_new_session=True)`` remain
members of the API service cgroup (``autotube-panel.service``: MemoryHigh=5G,
MemoryMax=6G). A memory-heavy worker can therefore throttle the cgroup and
starve the API.

``systemd-run --scope`` creates a transient scope unit (its own cgroup) outside
the service's MemoryHigh/MemoryMax, which isolates the worker. It is verified
to work on hosts with systemd as PID 1 and root privileges, but it is **opt-in**
(``WORKER_SYSTEMD_SCOPE=true``) because:

  1. The ``Popen`` handle then points at the ``systemd-run`` wrapper instead of
     the Python worker; existing code/probes expect ``--job-id`` on the Popen
     pid. The worker still records its real ``worker_pid`` in the DB, so the
     orphan/stall guards keep working, but ``proc.poll()``/termination semantics
     of the wrapper must be validated per environment.
  2. Environments without a reachable systemd bus (containers, CI) must fall
     back cleanly.

Default safety net is the per-worker RSS guard in ``worker_memory_guard.py``
(enabled by default). When scope isolation is enabled and ``systemd-run`` is
missing, the spawn falls back to the direct command.

Env:
  - ``WORKER_SYSTEMD_SCOPE`` (default false): wrap with ``systemd-run --scope``.
  - ``WORKER_SYSTEMD_SCOPE_PROPERTIES`` (default ``MemoryHigh=4G``): comma
    separated properties applied to the transient scope.
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid

logger = logging.getLogger("autotube.worker_isolation")


def systemd_scope_enabled() -> bool:
    return os.environ.get("WORKER_SYSTEMD_SCOPE", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


def wrap_worker_command(cmd: list[str], job_id) -> list[str]:
    """Return ``cmd`` possibly wrapped in a transient systemd scope."""
    original = list(cmd)
    if not systemd_scope_enabled():
        return original
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        logger.warning(
            "WORKER_SYSTEMD_SCOPE=true but systemd-run not found — spawning "
            "worker directly (RSS guard still active)",
        )
        return original
    unit = f"autotube-worker-{job_id}-{uuid.uuid4().hex[:8]}"
    props_raw = os.environ.get(
        "WORKER_SYSTEMD_SCOPE_PROPERTIES", "MemoryHigh=4G"
    )
    wrapped = [systemd_run, "--scope", "--quiet", f"--unit={unit}"]
    for prop in props_raw.split(","):
        prop = prop.strip()
        if prop:
            wrapped.append(f"--property={prop}")
    wrapped.append("--")
    wrapped.extend(original)
    return wrapped
