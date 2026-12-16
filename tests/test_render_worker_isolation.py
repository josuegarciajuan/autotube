"""Tests for isolated standalone render worker (CLI + payload/result files)."""

import json
from pathlib import Path

from api.services import pipeline_worker as pw


def test_cli_writes_result_and_removes_payload(monkeypatch, tmp_path):
    payload = tmp_path / "payload.json"
    result = tmp_path / "result.json"
    payload.write_text(json.dumps({
        "canal": "canal2",
        "video_id": 9,
        "job_id": 42,
        "bloques_json": "[]",
        "media_assets_json": "[]",
    }), encoding="utf-8")

    captured = {}

    def fake_render(**kwargs):
        captured.update(kwargs)
        result.write_text(json.dumps({
            "success": True,
            "video_path": "/tmp/out.mp4",
            "error": None,
        }), encoding="utf-8")
        return json.dumps({"success": True})

    monkeypatch.setattr(pw, "run_video_render", fake_render)

    rc = pw._cli_main(["--payload", str(payload), "--result", str(result)])

    assert rc == 0
    assert captured["job_id"] == 42
    assert captured["result_path"] == str(result)
    assert captured["result_queue"] is None
    assert not payload.exists()
    assert json.loads(result.read_text())["video_path"] == "/tmp/out.mp4"


def test_cli_propagates_worker_failure_exit_code(monkeypatch, tmp_path):
    payload = tmp_path / "payload.json"
    result = tmp_path / "result.json"
    payload.write_text(json.dumps({"canal": "canal2", "video_id": 1, "job_id": 2}))

    def fail_render(**kwargs):
        raise SystemExit(1)

    monkeypatch.setattr(pw, "run_video_render", fail_render)

    assert pw._cli_main(["--payload", str(payload), "--result", str(result)]) == 1
    assert not payload.exists()
