"""Tests for startup cleanup of leftovers in autotube-panel.service cgroup."""

import os
from pathlib import Path

from api.services import cgroup_cleanup as cc


def test_cleanup_skips_self_parent_and_pid1(monkeypatch, tmp_path):
    procs = tmp_path / "system.slice" / "autotube-panel.service" / "cgroup.procs"
    procs.parent.mkdir(parents=True)
    me = os.getpid()
    procs.write_text(f"1 {me} {os.getppid()} 4242 4343\n")

    killed = []
    monkeypatch.setattr(cc.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(cc, "time", cc.time)
    monkeypatch.setattr(cc.Path, "exists", lambda self: False)

    result = cc.cleanup_leftover_processes(
        root=tmp_path, relpath="/system.slice/autotube-panel.service"
    )

    assert result == [4242, 4343]
    assert killed == [(4242, 15), (4343, 15)]


def test_cleanup_ignores_other_cgroups(tmp_path):
    procs = tmp_path / "system.slice" / "opencode.service" / "cgroup.procs"
    procs.parent.mkdir(parents=True)
    procs.write_text("999\n")
    assert cc.cleanup_leftover_processes(
        root=tmp_path, relpath="/system.slice/opencode.service"
    ) == []
