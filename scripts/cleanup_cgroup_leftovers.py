#!/usr/bin/env python3
"""Kill leftover processes in autotube-panel.service cgroup on startup.

Workers are isolated in transient ``autotube-worker-*.scope`` cgroups, so they
are NOT members of the service cgroup and survive an API restart. Any other
child left behind in the service cgroup (old unscoped workers, orphan ffmpeg or
Xvfb) is a leak that accumulates across restarts and can keep enough memory in
the cgroup to throttle the next API instance.

Run from ``ExecStartPre`` before the API starts: terminate every process still
attached to our own service cgroup except ourselves (and PID 1 / parent).
Never touches transient worker scopes outside this cgroup.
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


def cleanup() -> list[int]:
    relpath = _own_cgroup_relpath()
    if not relpath or not relpath.endswith("autotube-panel.service"):
        return []
    me = os.getpid()
    skip = {me, 1, os.getppid()}
    victims = [pid for pid in _pids_in_cgroup(relpath) if pid not in skip]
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


if __name__ == "__main__":
    dead = cleanup()
    if dead:
        print(f"cleanup_cgroup_leftovers: terminated {len(dead)} leftover process(es): {dead}")
