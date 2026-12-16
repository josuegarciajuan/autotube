#!/usr/bin/env python3
"""CLI wrapper for startup cgroup cleanup (see api/services/cgroup_cleanup.py)."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from api.services.cgroup_cleanup import cleanup_leftover_processes  # noqa: E402

if __name__ == "__main__":
    dead = cleanup_leftover_processes()
    if dead:
        print(f"cleanup_cgroup_leftovers: terminated {len(dead)} leftover process(es): {dead}")
