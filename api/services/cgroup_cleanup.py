"""Remove orphaned processes left in the autotube-panel.service cgroup.

Active workers run in transient ``autotube-worker-*.scope`` cgroups and are not
members of the service cgroup. Anything else still attached to our own service
cgroup when the API starts (legacy in-cgroup workers, orphan ffmpeg, Xvfb) is
safe to terminate: it otherwise survives API restarts because the unit uses
``KillMode=process`` and accumulates memory inside the service MemoryHigh/Max.
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _own_cgroup_relpath() -> str | None:
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3:
                return parts[2]
    except OSError:
        pass
    return None


def _pids_in_cgroup(relpath: str) -> list[int]:
    procs = _CGROUP_ROOT / relpath.lstrip("/") / "cgroup.procs"
    try:
        return [int(x) for x in procs.read_text().split()]
    except (OSError, ValueError):
        return []


def cleanup_leftover_processes(
    *, root: Path | None = None, relpath: str | None = None,
    self_pid: int | None = None, parent_pid: int | None = None,
) -> list[int]:
    """Terminate leftovers in our service cgroup, never transient worker scopes."""
    global _CGROUP_ROOT
    old_root = _CGROUP_ROOT
    if root is not None:
        _CGROUP_ROOT = root
    try:
        rel = relpath if relpath is not None else _own_cgroup_relpath()
        if not rel or not rel.endswith("autotube-panel.service"):
            return []
        me = os.getpid() if self_pid is None else self_pid
        ppid = os.getppid() if parent_pid is None else parent_pid
        skip = {me, ppid, 1}
        victims = [pid for pid in _pids_in_cgroup(rel) if pid not in skip]
        if not victims:
            return []

        killed: list[int] = []
        for pid in victims:
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        if not killed:
            return []

        deadline = time.time() + 3.0
        remaining = set(killed)
        while remaining and time.time() < deadline:
            for pid in list(remaining):
                if not Path(f"/proc/{pid}").exists():
                    remaining.discard(pid)
            if remaining:
                time.sleep(0.1)

        for pid in list(remaining):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return killed
    finally:
        _CGROUP_ROOT = old_root
