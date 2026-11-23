"""P01.2 — long-form visual opt-in, immutable snapshot and scene contract.

Deterministic and offline: no network, no LLM, no image generation, no DB
writes. MediaFetcher tests mock the stock tier and explicitly forbid the AI
tiers.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from pipeline.longform_visual import (
    DEFAULT_TIME_TOLERANCE_SEC,
    JOB_IDS_ENV,
    OPTIN_ENV,
    SNAPSHOT_CHECKPOINT_KEY,
    LongformVisualConfig,
    VisualContractError,
    VisualSceneContract,
    VisualSnapshot,
    VisualSnapshotError,
    build_visual_contract,
    build_visual_contracts,
    build_visual_snapshot,
    resolve_job_visual_snapshot,
    resolve_longform_visual_config,
)
from pipeline.longform_visual.config import (
    ACTIVATION_DEFAULT,
    ACTIVATION_ENV_DISABLED,
    ACTIVATION_ENV_JOB,
    ACTIVATION_ENV_JOB_NOT_ALLOWED,
    ACTIVATION_ENV_MISSING_SCOPE,
    ACTIVATION_STRATEGY,
)

_ENV_KEYS = (
    OPTIN_ENV,
    JOB_IDS_ENV,
    "AUTOTUBE_JOB_ID",
    "MEDIA_SELECTOR",
    "P02_VISUAL_MODE",
    "P04_SOURCE_ROUTER",
    "P05_INTEGRATED",
)


@pytest.fixture
def clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return {}


def _media_strategy(**overrides):
    strategy = {
        "media_selector": "legacy",
        "media_selector_shadow": False,
        "stock_image_pct": 15,
        "video_scene_pct_min": 20,
        "video_scene_pct_max": 80,
        "video_scene_hard_cap": 0,
        "video_providers": [],
        "ai_image_primary": False,
        "ai_image_fallback": False,
        "ai_max_per_video": 0,
        "prefer_video": True,
        "prefer_large_download": True,
        "min_stock_image_width": 1280,
    }
    strategy.update(overrides)
    return strategy


def _config(**strategy_overrides):
    return SimpleNamespace(
        CANAL_NAME="synthetic-channel",
        MEDIA_STRATEGY=_media_strategy(**strategy_overrides),
        KEN_BURNS_ZOOM_MIN=4,
        KEN_BURNS_ZOOM_MAX=12,
        KEN_BURNS_STATIC_PROBABILITY=0.10,
        KEN_BURNS_MOTION_FACTOR=0.55,
        KEN_BURNS_ZOOM_FACTOR=0.65,
        SCENE_SYNC_TOLERANCE_SEC=0.15,
        SCENE_DURATION_MIN=8.0,
        SCENE_DURATION_MAX=16.0,
        IMAGE_SCENE_DURATION_MIN=5.0,
        IMAGE_SCENE_DURATION_MAX=7.0,
        VIDEO_SCENE_DURATION_MIN=4.0,
        VIDEO_SCENE_DURATION_MAX=6.0,
        VISUAL_VERIFY_MODE="off",
        VISUAL_VERIFY_MAX_CANDIDATES=3,
        ASSET_DECISION_LOG_ENABLED=False,
        IMAGE_PROCESSING_DISABLED=True,
    )


def _scene(index=0, start=0.0, duration=5.0, **overrides):
    scene = {
        "start": start,
        "end": start + duration,
        "duration": duration,
        "tipo": "desarrollo",
        "media_tipo": "imagen",
        "texto": f"narracion escena {index}",
        "search_query_en": f"query {index}",
        "asset_idx": index,
        "media_request_id": f"{index}:0",
    }
    scene.update(overrides)
    return scene


# ── 1. Default disabled ──────────────────────────────────────────


def test_default_disabled(clean_env):
    resolution = resolve_longform_visual_config({}, env={})
    snapshot = build_visual_snapshot(_config(), job_id="101", env={})

    assert resolution.enabled is False
    assert resolution.activation == ACTIVATION_DEFAULT
    assert snapshot.enabled is False
    assert snapshot.activation == ACTIVATION_DEFAULT


# ── 2. Explicit activation ───────────────────────────────────────


def test_strategy_activation_is_explicit(clean_env):
    config = _config(longform_visual_optin=True)
    snapshot = build_visual_snapshot(config, job_id="101", env={})

    assert snapshot.enabled is True
    assert snapshot.activation == ACTIVATION_STRATEGY


def test_existing_flags_do_not_enable_longform_optin(clean_env):
    env = {
        "MEDIA_SELECTOR": "semantic",
        "P02_VISUAL_MODE": "full_visual",
        "P04_SOURCE_ROUTER": "1",
        "P05_INTEGRATED": "1",
    }
    strategy = {
        "media_selector": "semantic",
        "visual_mode": "full_visual",
        "longform_visual_optin": False,
    }
    resolution = resolve_longform_visual_config(strategy, env=env, job_id="101")
    assert resolution.enabled is False
    assert resolution.activation == ACTIVATION_DEFAULT


def test_env_activation_requires_job_scope(clean_env):
    env = {
        OPTIN_ENV: "true",
        JOB_IDS_ENV: "101, 202",
        "AUTOTUBE_JOB_ID": "101",
    }
    enabled = resolve_longform_visual_config({}, env=env, job_id="101")
    assert enabled.enabled is True
    assert enabled.activation == ACTIVATION_ENV_JOB

    # Mere variable presence / no scope is NOT activation.
    no_scope = resolve_longform_visual_config({}, env={OPTIN_ENV: "true"}, job_id="101")
    assert no_scope.enabled is False
    assert no_scope.activation == ACTIVATION_ENV_MISSING_SCOPE

    not_allowed = resolve_longform_visual_config({}, env=env, job_id="303")
    assert not_allowed.enabled is False
    assert not_allowed.activation == ACTIVATION_ENV_JOB_NOT_ALLOWED

    kill_switch = resolve_longform_visual_config(
        {"longform_visual_optin": True},
        env={OPTIN_ENV: "false", JOB_IDS_ENV: "101"},
        job_id="101",
    )
    assert kill_switch.enabled is False
    assert kill_switch.activation == ACTIVATION_ENV_DISABLED


# ── 3. Per-job isolation ─────────────────────────────────────────


def test_snapshot_is_scoped_to_one_job(clean_env):
    env = {OPTIN_ENV: "1", JOB_IDS_ENV: "101"}
    first, first_status = resolve_job_visual_snapshot(
        config=_config(), job_id="101", env=env
    )
    second, second_status = resolve_job_visual_snapshot(
        config=_config(), job_id="202", env=env
    )

    assert first_status == "created" and first.enabled is True
    assert first.job_id == "101"
    assert second_status == "disabled" and second.enabled is False
    assert second.job_id == "202"
    assert first.snapshot_id != second.snapshot_id


# ── 4. No contamination between generations ──────────────────────


def test_snapshots_do_not_contaminate_each_other(clean_env):
    config = _config()
    first = build_visual_snapshot(config, job_id="301", env={})

    config.MEDIA_STRATEGY["stock_image_pct"] = 99
    config.KEN_BURNS_ZOOM_MAX = 30

    second = build_visual_snapshot(config, job_id="302", env={})

    assert first.media_strategy["stock_image_pct"] == 15
    assert first.visual_fields["KEN_BURNS_ZOOM_MAX"] == 12
    assert second.media_strategy["stock_image_pct"] == 99
    assert second.visual_fields["KEN_BURNS_ZOOM_MAX"] == 30
    assert first.snapshot_id != second.snapshot_id


# ── 5. Snapshot immutability / integrity ─────────────────────────


def test_snapshot_is_immutable_and_integrity_checked(clean_env):
    snapshot = build_visual_snapshot(_config(), job_id="401", env={})

    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.job_id = "402"  # type: ignore[misc]
    with pytest.raises(TypeError):
        snapshot.media_strategy["stock_image_pct"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        snapshot.visual_fields["KEN_BURNS_ZOOM_MIN"] = 1  # type: ignore[index]

    tampered = snapshot.to_dict()
    tampered["visual_fields"] = {"KEN_BURNS_ZOOM_MIN": 999}
    with pytest.raises(VisualSnapshotError):
        VisualSnapshot.from_dict(tampered)


# ── 6. Effective config precedence ───────────────────────────────


def test_snapshot_captures_merged_config_precedence(clean_env):
    from config import defaults
    from config.config_bridge import _merge_configs

    class _ChannelPython:
        MEDIA_STRATEGY = {"stock_image_pct": 10}
        KEN_BURNS_ZOOM_MAX = 9

    db_config = {
        "MEDIA_STRATEGY": {"stock_image_pct": 40, "media_selector_extra": "db-only"},
        "KEN_BURNS_ZOOM_MAX": 15,
        "NOT_DECLARED_PYTHON": "from-db",
    }
    merged = _merge_configs(_ChannelPython, db_config, defaults)
    snapshot = build_visual_snapshot(merged, job_id="501", env={})

    # Existing bridge semantics: DB wins for top-level fields, but an explicit
    # Python MEDIA_STRATEGY key remains authoritative at its nesting level.
    assert snapshot.visual_fields["KEN_BURNS_ZOOM_MAX"] == 15
    assert snapshot.media_strategy["stock_image_pct"] == 10
    assert snapshot.media_strategy["media_selector_extra"] == "db-only"


# ── 7. Valid contract ────────────────────────────────────────────


def test_valid_contract_and_legacy_timestamps_roundtrip(clean_env):
    scene = _scene(
        index=3,
        start=10.0,
        duration=8.0,
        media_tipo="video",
        media_request_id="3:1",
        fragment_text="fragmento de la subescena",
        is_subscene=True,
    )
    contract = build_visual_contract(scene, index=3)

    assert contract.parent_block_id == "3"
    assert contract.fragment_id == "3:1"
    assert contract.media_request_id == "3:1"
    assert contract.start_time == 10.0
    assert contract.end_time == 18.0
    assert contract.duration == 8.0
    assert contract.media_type == "video"
    assert contract.narrative_fragment == "fragmento de la subescena"
    assert contract.search_context == "query 3"
    assert contract.duration_matches_tolerance()

    restored = VisualSceneContract.from_dict(contract.to_dict())
    assert restored == contract
    assert json.loads(json.dumps(contract.to_dict())) == contract.to_dict()

    # Legacy millisecond timestamps are accepted and normalised to seconds.
    legacy_ms = build_visual_contract(
        {
            "asset_idx": 0,
            "start_ms": 1000,
            "end_ms": 6500,
            "duration": 5.5,
            "media_tipo": "imagen",
        }
    )
    assert legacy_ms.start_time == 1.0
    assert legacy_ms.end_time == 6.5
    assert legacy_ms.duration == 5.5


# ── 8. Invalid timestamps/durations rejected ─────────────────────


@pytest.mark.parametrize(
    "scene",
    [
        {"start": -1.0, "end": 4.0, "duration": 5.0},
        {"start": 5.0, "end": 5.0, "duration": 0.0},
        {"start": 10.0, "end": 4.0, "duration": 6.0},
        {"start": 0.0, "end": 8.0, "duration": 2.0},
        {"start": 0.0, "end": 8.0, "duration": 0.0},
        {"texto": "sin tiempos"},
    ],
)
def test_invalid_timings_are_rejected(scene):
    payload = {"asset_idx": 0, "media_request_id": "0:0", **scene}
    with pytest.raises(VisualContractError):
        build_visual_contract(payload)


def test_contract_from_dict_rejects_invalid_payload():
    base = build_visual_contract(_scene()).to_dict()
    base["duration"] = 99.0
    with pytest.raises(VisualContractError):
        VisualSceneContract.from_dict(base)
    with pytest.raises(VisualContractError):
        VisualSceneContract.from_dict({"start_time": 0, "end_time": 1, "duration": 1})


# ── 9. Identifiers and serialisation ─────────────────────────────


def test_contract_identifiers_are_stable_and_unique(clean_env):
    contracts = build_visual_contracts(
        [
            _scene(index=0, media_request_id="0:0"),
            _scene(index=0, start=5.0, media_request_id="0:1", is_subscene=True),
            _scene(index=1, start=10.0),
        ]
    )
    assert [c.parent_block_id for c in contracts] == ["0", "0", "1"]
    assert [c.media_request_id for c in contracts] == ["0:0", "0:1", "1:0"]
    assert len({c.fragment_id for c in contracts}) == 3

    with pytest.raises(VisualContractError):
        build_visual_contracts(
            [
                _scene(index=0, media_request_id="dup:0"),
                _scene(index=1, start=5.0, media_request_id="dup:0"),
            ]
        )

    # Missing identifiers fall back to a deterministic <block>:<index>.
    fallback = build_visual_contract(
        {"asset_idx": 7, "start": 0.0, "end": 5.0, "duration": 5.0}, index=2
    )
    assert fallback.media_request_id == "7:2"
    assert fallback.fragment_id == "7:2"


def test_snapshot_serialisation_roundtrip(clean_env):
    snapshot = build_visual_snapshot(_config(), job_id="601", env={})
    payload = snapshot.to_dict()
    text = json.dumps(payload, sort_keys=True)

    assert json.loads(text) == payload
    assert VisualSnapshot.from_dict(payload) == snapshot
    restored_config = LongformVisualConfig.from_dict(snapshot.to_dict()["config"])
    assert restored_config.enabled is False
    assert restored_config.activation == ACTIVATION_DEFAULT


# ── 10. Legacy OFF equivalence ───────────────────────────────────


def _make_fetcher(monkeypatch):
    from pipeline.media_fetcher import MediaFetcher

    monkeypatch.setattr(MediaFetcher, "_load_cross_video_filenames", lambda self: set())
    config = _config(stock_image_pct=100)
    fetcher = MediaFetcher(config=config)

    calls = []

    def fake_exhaustive(scene, query_pool, want_video, target_dur, ctx, force_images=False):
        calls.append({
            "query_pool": tuple(query_pool),
            "want_video": want_video,
            "target_dur": target_dur,
            "force_images": force_images,
        })
        idx = scene.get("asset_idx", 0)
        return {
            "path": f"/tmp/p01_2_scene_{idx}.jpg",
            "type": "image",
            "duration": None,
            "source": "pixabay_photo",
        }

    def forbidden_generation(*args, **kwargs):
        raise AssertionError("legacy/opt-in-off path must not generate images")

    def forbidden_llm(*args, **kwargs):
        raise AssertionError("legacy/opt-in-off path must not call an extra LLM")

    monkeypatch.setattr(fetcher, "_fetch_asset_exhaustive", fake_exhaustive)
    monkeypatch.setattr(fetcher, "_try_ai_image_chain", forbidden_generation)
    monkeypatch.setattr(fetcher, "_try_pollo_scene", forbidden_generation)
    monkeypatch.setattr(fetcher, "_llm_relevance_filter", forbidden_llm)
    return fetcher, config, calls


def test_legacy_off_path_is_equivalent(clean_env, monkeypatch):
    fetcher, config, calls = _make_fetcher(monkeypatch)
    scenes = [_scene(index=0), _scene(index=1, start=5.0)]
    bloques = [{"texto": "b0", "tipo": "desarrollo"}] * 2

    legacy_results = fetcher.fetch_for_script(
        bloques=bloques, scene_ranges=[dict(s) for s in scenes]
    )
    legacy_calls = list(calls)
    calls.clear()

    disabled_snapshot = build_visual_snapshot(config, job_id="701", env={})
    assert disabled_snapshot.enabled is False

    disabled_scenes = [dict(s) for s in scenes]
    disabled_results = fetcher.fetch_for_script(
        bloques=bloques,
        scene_ranges=disabled_scenes,
        visual_snapshot=disabled_snapshot,
    )

    assert calls == legacy_calls
    assert [r["path"] for r in disabled_results] == [r["path"] for r in legacy_results]
    assert fetcher._visual_snapshot is None
    assert fetcher._visual_contracts == []
    assert all("visual_contract" not in s for s in disabled_scenes)


# ── 6.2 Long-form ON: contract only, selection unchanged ─────────


def test_optin_attaches_contract_without_changing_selection(clean_env, monkeypatch):
    fetcher, config, calls = _make_fetcher(monkeypatch)
    scenes = [_scene(index=0), _scene(index=1, start=5.0)]
    bloques = [{"texto": "b0", "tipo": "desarrollo"}] * 2

    legacy_results = fetcher.fetch_for_script(
        bloques=bloques, scene_ranges=[dict(s) for s in scenes]
    )
    legacy_calls = list(calls)
    calls.clear()

    snapshot = build_visual_snapshot(
        config,
        job_id="801",
        env={},
        media_strategy={**config.MEDIA_STRATEGY, "longform_visual_optin": True},
    )
    assert snapshot.enabled is True

    enabled_scenes = [dict(s) for s in scenes]
    enabled_results = fetcher.fetch_for_script(
        bloques=bloques,
        scene_ranges=enabled_scenes,
        visual_snapshot=snapshot,
    )

    assert calls == legacy_calls
    assert [r["path"] for r in enabled_results] == [r["path"] for r in legacy_results]
    assert fetcher._visual_snapshot is snapshot
    assert [c.media_request_id for c in fetcher._visual_contracts] == ["0:0", "1:0"]
    assert all(isinstance(s["visual_contract"], dict) for s in enabled_scenes)
    # Future capabilities stay OFF: no P02/P04/P05 activation.
    assert dict(snapshot.contractual_flags) == {
        "MEDIA_SELECTOR": "legacy",
        "P02_VISUAL_MODE": "off",
        "P04_SOURCE_ROUTER": "0",
        "P05_INTEGRATED": "0",
    }


# ── 11. Shorts stay independent ──────────────────────────────────


def test_shorts_do_not_adopt_longform_contract(clean_env):
    from pipeline.shorts_media import render_short_hybrid
    from pipeline.shorts_renderer import ShortsRenderer

    assert "visual_snapshot" not in inspect.signature(ShortsRenderer.render).parameters
    assert (
        "visual_snapshot"
        not in inspect.signature(render_short_hybrid).parameters
    )

    for path in (
        "pipeline/shorts_media.py",
        "pipeline/shorts_renderer.py",
        "api/services/shorts_worker.py",
        "api/services/shorts_scheduler.py",
    ):
        source = Path(path).read_text(encoding="utf-8")
        assert "longform_visual" not in source
        assert "LONGFORM_VISUAL_OPTIN" not in source

    assert LongformVisualConfig().enabled is False


# ── 11b. Existing P05 job scoping is untouched ──────────────────


def test_p05_canary_scope_is_still_gated(clean_env, monkeypatch):
    from pipeline.media_semantics.scoping import canary_scope_allows

    monkeypatch.setenv("P05_CANARY_JOB_IDS", "1")
    monkeypatch.setenv("AUTOTUBE_JOB_ID", "2")
    assert canary_scope_allows() is False

    monkeypatch.setenv("AUTOTUBE_JOB_ID", "1")
    assert canary_scope_allows() is True


# ── 12. Resume keeps the same configuration ──────────────────────


def test_resume_restores_snapshot_and_never_retro_enables(clean_env):
    snapshot = build_visual_snapshot(
        _config(longform_visual_optin=True), job_id="901", env={}
    )
    checkpoint = {SNAPSHOT_CHECKPOINT_KEY: snapshot.to_dict()}

    restored, status = resolve_job_visual_snapshot(
        config=_config(),  # current config no longer opts in
        job_id="901",
        checkpoint=checkpoint,
        is_resume=True,
        env={},
    )
    assert status == "restored"
    assert restored == snapshot
    assert restored.enabled is True

    # A generation that started legacy must not be altered by a later opt-in.
    none, status = resolve_job_visual_snapshot(
        config=_config(),
        job_id="902",
        checkpoint={},
        is_resume=True,
        env={OPTIN_ENV: "1", JOB_IDS_ENV: "902"},
    )
    assert none is None
    assert status == "resume_without_snapshot"


def test_checkpoint_helpers_persist_and_restore_snapshot(clean_env):
    """The durable path is videos.checkpoint_data, exercised end to end."""
    from api.services.full_pipeline_worker import _load_checkpoint, _save_checkpoint

    class _FakeDB:
        def __init__(self):
            self.row = {"checkpoint_data": "{}", "progress_phase": "scrape"}

        def get_video(self, video_id):
            return dict(self.row)

        def update_video(self, video_id, **updates):
            self.row.update(updates)
            return True

    snapshot = build_visual_snapshot(
        _config(longform_visual_optin=True), job_id="903", env={}
    )
    db = _FakeDB()

    assert _save_checkpoint(1, SNAPSHOT_CHECKPOINT_KEY, snapshot.to_dict(), db) is True
    assert isinstance(db.row.get("checkpoint_data"), str)
    assert "visual_snapshot" in db.row["checkpoint_data"]

    checkpoint, _, _ = _load_checkpoint(1, db)
    assert checkpoint[SNAPSHOT_CHECKPOINT_KEY] == snapshot.to_dict()

    restored, status = resolve_job_visual_snapshot(
        config=_config(),
        job_id="903",
        checkpoint=checkpoint,
        is_resume=True,
        env={},
    )
    assert status == "restored"
    assert restored == snapshot


def test_snapshot_requires_a_job_id(clean_env):
    with pytest.raises(VisualSnapshotError):
        build_visual_snapshot(_config(), job_id="", env={})


def test_tolerance_matches_existing_scene_sync_default():
    assert DEFAULT_TIME_TOLERANCE_SEC == 0.15
    contract = build_visual_contract(
        {
            "asset_idx": 0,
            "start": 0.0,
            "end": 5.0,
            "duration": 5.1,
            "media_tipo": "imagen",
        }
    )
    assert contract.duration_matches_tolerance(DEFAULT_TIME_TOLERANCE_SEC)
    assert not contract.duration_matches_tolerance(0.01)
