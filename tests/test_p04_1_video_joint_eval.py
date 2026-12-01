"""P04.1 — offline tests for joint evaluation of long-form video candidates.

All providers, downloads and validators are deterministic fakes.  No network,
no generation, no database, no shorts code path is exercised.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pipeline.longform_visual.video_joint_evaluation import (
    ACTIVATION_ENV_JOB,
    ACTIVATION_ENV_JOB_NOT_ALLOWED,
    ACTIVATION_ENV_LONGFORM_OFF,
    JointVideoConfig,
    ProviderPage,
    ProviderState,
    VIDEO_JOINT_VERSION,
    VideoJointOutcome,
    evaluate_video_candidates,
    resolve_joint_video_config,
)
from pipeline.media_semantics.config import RetrievalBudget
from pipeline.media_semantics.contracts import SceneSpec


def _scene_spec(**overrides) -> SceneSpec:
    values = dict(
        scene_idx=0,
        block_idx=0,
        narration_fragment=(
            "Roman engineers built an aqueduct carrying water across the valley."
        ),
        subject="Roman aqueduct",
        action="carrying water across a valley",
        environment="ancient Roman countryside",
        era="2nd century",
        duration=8.0,
        depiction_mode="literal",
    )
    values.update(overrides)
    return SceneSpec(**values)


def _raw(
    title: str,
    *,
    asset_id: str | None = None,
    provider: str = "pexels",
    duration: float = 8.0,
    width: int | None = 1920,
    height: int | None = 1080,
    tags: list[str] | None = None,
    url: str | None = None,
) -> dict:
    ident = asset_id or title.lower().replace(" ", "-")
    media_url = url or f"https://cdn.example/{provider}/{ident}.mp4"
    return {
        "id": ident,
        "url": media_url,
        "download_url": media_url,
        "page_url": f"https://provider.example/{provider}/{ident}",
        "title": title,
        "tags": list(tags or []),
        "type": "video",
        "width": width,
        "height": height,
        "duration": duration,
        "source": provider,
        "provider": provider,
    }


def _config(**overrides) -> JointVideoConfig:
    values = dict(
        enabled=True,
        activation=ACTIVATION_ENV_JOB,
        job_id="42",
        max_queries=5,
        max_pages_per_provider=2,
        max_candidates_total=30,
        max_per_provider=20,
        max_per_query=20,
        max_downloads=3,
        min_relevance_score=0.18,
        strong_relevance_score=0.30,
        min_declared_width=1280,
        min_declared_height=720,
        page_size=10,
    )
    values.update(overrides)
    return JointVideoConfig(**values)


def _pages(pages_by_provider: dict[str, list[list[dict]]], totals=None):
    """Build a deterministic ``search_page`` adapter."""

    calls: list[tuple[str, str, int, int]] = []

    def search_page(provider: str, query: str, page: int, per_page: int) -> ProviderPage:
        calls.append((provider, query, page, per_page))
        pages = pages_by_provider.get(provider, [])
        index = page - 1
        if index >= len(pages):
            return ProviderPage([], 0, per_page)
        candidates = list(pages[index])[:per_page]
        total = (totals or {}).get(provider, 0)
        return ProviderPage(candidates=candidates, total_available=total, per_page=per_page)

    return search_page, calls


def _downloader(record: list[str], fail: set[str] | None = None):
    fail = fail or set()

    def download(candidate):
        record.append(candidate.download_url)
        if candidate.download_url in fail:
            return None
        return {
            "path": f"/tmp/{candidate.provider}_{candidate.provider_asset_id}.mp4",
            "type": "video",
            "source": candidate.provider,
            "duration": candidate.duration,
        }

    return download


# 1. The first provider yields a valid candidate, but another provider yields a
#    better one and the better one is selected.
def test_better_candidate_from_later_provider_wins():
    search, calls = _pages({
        "pexels": [[_raw("Roman aqueduct", provider="pexels")]],
        "pixabay": [[_raw(
            "Roman aqueduct carrying water across a valley",
            provider="pixabay",
        )]],
    })
    downloaded: list[str] = []
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct water valley"],
        providers=["pexels", "pixabay"],
        config=_config(),
        search_page=search,
        download=_downloader(downloaded),
    )
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.selected_candidate is not None
    assert result.selected_candidate.provider == "pixabay"
    assert downloaded == [result.selected_candidate.download_url]
    assert result.selected_score > 0.5
    assert {call[0] for call in calls} == {"pexels", "pixabay"}


# 2. Every operational provider is consulted before selection closes.
def test_all_operational_providers_queried_before_selection():
    search, calls = _pages({
        "a": [[_raw("Roman aqueduct", provider="a")]],
        "b": [[_raw("Roman aqueduct valley", provider="b")]],
        "c": [[_raw("Roman aqueduct water", provider="c")]],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["a", "b", "c"],
        config=_config(),
        search_page=search,
        download=_downloader([]),
    )
    assert sorted(result.providers_queried) == ["a", "b", "c"]
    assert {call[0] for call in calls} == {"a", "b", "c"}
    assert result.search_complete is True
    assert result.authoritative is True


# 3. An unavailable provider is reported but does not prevent evaluating the rest.
def test_unavailable_provider_does_not_block_others():
    search, calls = _pages({
        "a": [[_raw("Roman aqueduct", provider="a")]],
        "b": [[_raw("Roman aqueduct carrying water", provider="b")]],
        "offline": [],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["a", "offline", "b"],
        config=_config(),
        search_page=search,
        unavailable_providers=["offline"],
        download=_downloader([]),
    )
    assert "offline" not in {call[0] for call in calls}
    assert result.providers_unavailable == ["offline"]
    report = {item.provider: item for item in result.provider_reports}["offline"]
    assert report.state == ProviderState.UNAVAILABLE.value
    assert result.outcome == VideoJointOutcome.SELECTED.value


# 4. Pagination, candidate and download budgets are hard-bounded.
def test_pagination_and_budgets_are_bounded():
    page_one = [_raw(f"Roman aqueduct {i}", asset_id=f"a{i}") for i in range(5)]
    search, calls = _pages({"p": [page_one, page_one, page_one]}, totals={"p": 100})
    downloaded: list[str] = []
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(max_pages_per_provider=2, page_size=2, max_downloads=1),
        search_page=search,
        download=_downloader(downloaded),
    )
    assert len(calls) == 2
    assert calls[0][2] == 1 and calls[1][2] == 2
    assert result.candidates_evaluated <= 4
    assert len(downloaded) <= 1
    report = result.provider_reports[0]
    assert report.truncated is True
    assert report.state == ProviderState.BUDGET_EXHAUSTED.value


# 5 + 10. A provider never consulted is explicit, and a pending mandatory search
#        is not confused with a completed search.
def test_pending_mandatory_search_is_explicit_and_distinct():
    search, calls = _pages({
        "a": [[_raw("Roman aqueduct", asset_id="a1"), _raw("Roman aqueduct 2", asset_id="a2")]],
        "b": [[_raw("Roman aqueduct water", provider="b")]],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["a", "b", "c"],
        config=_config(max_candidates_total=1),
        search_page=search,
        download=_downloader([]),
    )
    assert result.outcome == VideoJointOutcome.PENDING.value
    assert result.search_complete is False
    assert result.authoritative is False
    assert "b" in result.providers_not_queried
    assert "c" in result.providers_not_queried
    assert "c" in result.pending_providers
    reports = {item.provider: item for item in result.provider_reports}
    assert reports["c"].state == ProviderState.NOT_QUERIED.value


# 6. URL-identical candidates are deduplicated before selection.
def test_duplicate_candidate_is_not_selected():
    shared = "https://cdn.example/shared/aqueduct.mp4"
    search, _ = _pages({
        "a": [[_raw("Roman aqueduct", asset_id="a1", url=shared)]],
        "b": [[_raw("Roman aqueduct duplicate", provider="b", asset_id="b1", url=shared)]],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["a", "b"],
        config=_config(),
        search_page=search,
        download=_downloader([]),
    )
    assert result.candidates_evaluated == 1
    assert any(item.reason == "duplicate_candidate" for item in result.rejected)
    assert result.selected_candidate is not None
    assert (result.selected_candidate.download_url or result.selected_candidate.asset_url) == shared


# 7. Anachronism, duration, declared resolution and non-video assets are still
#    rejected before eligibility.
def test_existing_hard_filters_are_preserved():
    search, _ = _pages({
        "p": [[
            _raw("Roman aqueduct with a modern car", asset_id="ana"),
            _raw("Roman aqueduct", asset_id="short", duration=1.0),
            _raw("Roman aqueduct", asset_id="small", width=640, height=360),
            {
                **_raw(
                    "Roman aqueduct",
                    asset_id="image",
                    url="https://cdn.example/p/image.jpg",
                    tags=["image"],
                ),
                "type": "image",
            },
        ]],
    })

    def filter_reason(candidate) -> str:
        if "modern car" in candidate.title.lower():
            return "anachronism"
        return ""

    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(),
        search_page=search,
        filter_reason=filter_reason,
    )
    reasons = {item.provider_asset_id: item.reason for item in result.rejected}
    assert reasons["ana"] == "anachronism"
    assert reasons["short"] == "duration_out_of_range"
    assert reasons["small"] == "declared_width_too_low"
    # The evaluator only accepts video assets; an image payload from a video
    # provider is rejected explicitly.
    assert reasons["image"] == "not_a_video_asset"
    assert result.outcome == VideoJointOutcome.NO_ELIGIBLE.value


# 8. P03 context (fragment query + narrative/era spec) drives the evaluation.
def test_p03_context_participates_in_evaluation():
    search, calls = _pages({
        "p": [[
            _raw("Unrelated modern city skyline", asset_id="wrong"),
            _raw("Roman aqueduct carrying water across a valley", asset_id="right"),
        ]],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=[
            "roman aqueduct carrying water across a valley 2nd century",
            "ancient rome infrastructure",
        ],
        providers=["p"],
        config=_config(),
        search_page=search,
        download=_downloader([]),
    )
    assert calls[0][1] == "roman aqueduct carrying water across a valley 2nd century"
    assert result.selected_candidate is not None
    assert result.selected_candidate.provider_asset_id == "right"


# 9. No eligible candidate produces an explicit, completed result.
def test_no_eligible_candidates_is_explicit():
    search, _ = _pages({"p": [[_raw("Unrelated modern city skyline")]]})
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(),
        search_page=search,
        download=_downloader([]),
    )
    assert result.outcome == VideoJointOutcome.NO_ELIGIBLE.value
    assert result.search_complete is True
    assert result.authoritative is True
    assert result.selected is None
    assert result.reason == "no_candidate_above_threshold_after_filters"


# 11. Preferred download/validation failure is safe and the next eligible
#     candidate is considered; exhausting the budget is an explicit failure.
def test_download_failure_falls_through_to_next_eligible():
    search, _ = _pages({
        "p": [[
            _raw("Roman aqueduct carrying water across a valley", asset_id="best"),
            _raw("Roman aqueduct", asset_id="second"),
        ]],
    })
    attempts: list[str] = []
    best_url = "https://cdn.example/pexels/best.mp4"
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(),
        search_page=search,
        download=_downloader(attempts, fail={best_url}),
    )
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.selected_candidate is not None
    assert result.selected_candidate.provider_asset_id == "second"
    assert attempts[0] == best_url
    assert result.download_attempts[0].result == "failed"

    result_all_fail = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(max_downloads=1),
        search_page=search,
        download=_downloader([], fail={best_url}),
    )
    assert result_all_fail.outcome == VideoJointOutcome.FAILED.value
    assert result_all_fail.authoritative is False


def test_validation_failure_falls_through_to_next_eligible():
    search, _ = _pages({
        "p": [[
            _raw("Roman aqueduct carrying water across a valley", asset_id="best"),
            _raw("Roman aqueduct", asset_id="second"),
        ]],
    })
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(),
        search_page=search,
        download=_downloader([]),
        validate=lambda asset, candidate: candidate.provider_asset_id != "best",
    )
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.selected_candidate is not None
    assert result.selected_candidate.provider_asset_id == "second"
    assert any(item.result == "rejected_validation" for item in result.download_attempts)


# 12. Equivalent inputs produce the same deterministic selection.
def test_selection_is_deterministic_on_equivalent_inputs():
    candidates = [
        _raw("Roman aqueduct", asset_id="a"),
        _raw("Roman aqueduct carrying water across a valley", asset_id="b"),
        _raw("Roman aqueduct valley", asset_id="c"),
    ]
    outputs = []
    for ordering in (candidates, list(reversed(candidates))):
        search, _ = _pages({"p": [ordering, ordering]})
        result = evaluate_video_candidates(
            scene_spec=_scene_spec(),
            queries=["roman aqueduct"],
            providers=["p"],
            config=_config(max_downloads=1),
            search_page=search,
            download=_downloader([]),
        )
        outputs.append((result.outcome, result.selected_candidate.provider_asset_id))
    assert outputs[0] == outputs[1]


# 13. The legacy video path is untouched when the opt-in is off.
def test_legacy_video_path_equivalence_when_flag_off(monkeypatch):
    from pipeline.media_fetcher import MediaFetcher

    fetcher = object.__new__(MediaFetcher)
    fetcher._joint_video_config = None
    fetcher._visual_snapshot = None
    called = {}

    def legacy(*args, **kwargs):
        called["legacy"] = True
        return {"path": "/tmp/legacy.mp4", "type": "video"}

    def joint(*args, **kwargs):  # pragma: no cover - must not run
        called["joint"] = True
        return None

    monkeypatch.setattr(fetcher, "_fetch_asset_exhaustive", legacy)
    monkeypatch.setattr(fetcher, "_try_joint_video_route", joint)
    assert fetcher._joint_video_route_active() is False
    asset = fetcher._try_stock_video_tier({}, ["q"], 8.0, None)
    assert asset["path"] == "/tmp/legacy.mp4"
    assert called == {"legacy": True}


# 14. Shorts never adopt the P04.1 route or flag.
def test_shorts_do_not_adopt_joint_video_route():
    root = Path(__file__).resolve().parent.parent
    shorts_modules = [
        root / "pipeline" / "shorts_media.py",
        root / "pipeline" / "shorts_renderer.py",
        root / "api" / "services" / "shorts_worker.py",
        root / "api" / "services" / "shorts_scheduler.py",
    ]
    for path in shorts_modules:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        assert "video_joint_evaluation" not in text
        assert "P04_VIDEO_JOINT_EVAL" not in text


# 15. Activation is per job and requires the long-form snapshot.
def test_activation_is_job_scoped_and_longform_only():
    budget = RetrievalBudget()
    off = resolve_joint_video_config(
        longform_enabled=True,
        budget=budget,
        env={},
        job_id="7",
    )
    assert off.enabled is False

    longform_off = resolve_joint_video_config(
        longform_enabled=False,
        budget=budget,
        env={"P04_VIDEO_JOINT_EVAL": "1", "AUTOTUBE_JOB_ID": "7"},
        job_id="7",
    )
    assert longform_off.enabled is False
    assert longform_off.activation == ACTIVATION_ENV_LONGFORM_OFF

    job_not_allowed = resolve_joint_video_config(
        longform_enabled=True,
        budget=budget,
        env={
            "P04_VIDEO_JOINT_EVAL": "1",
            "P04_VIDEO_JOINT_JOB_IDS": "8,9",
            "AUTOTUBE_JOB_ID": "7",
        },
        job_id="7",
    )
    assert job_not_allowed.enabled is False
    assert job_not_allowed.activation == ACTIVATION_ENV_JOB_NOT_ALLOWED

    allowed = resolve_joint_video_config(
        longform_enabled=True,
        budget=RetrievalBudget(max_total=12, max_pages_per_provider=1),
        env={
            "P04_VIDEO_JOINT_EVAL": "1",
            "P04_VIDEO_JOINT_JOB_IDS": "7,8",
            "AUTOTUBE_JOB_ID": "7",
        },
        job_id="7",
        min_relevance_score=0.18,
    )
    assert allowed.enabled is True
    assert allowed.activation == ACTIVATION_ENV_JOB
    assert allowed.max_candidates_total == 12
    assert allowed.max_pages_per_provider == 1
    assert allowed.min_relevance_score == pytest.approx(0.18)


# Metadata-only mode never claims a downloadable asset.
def test_metadata_only_selection_does_not_fake_an_asset():
    search, _ = _pages({"p": [[_raw("Roman aqueduct", asset_id="a")]]})
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(),
        search_page=search,
        download=None,
    )
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.selected is None
    assert result.selected_candidate is not None
    assert result.reason == "metadata_only_selection"


def test_module_version_is_explicit():
    assert VIDEO_JOINT_VERSION.startswith("p04.1-")


# 16. A budget-truncated pool may still yield a winner, but it is explicitly
#     partial: it must never claim global optimality.
def test_budget_truncated_selection_is_partial_and_not_authoritative():
    search, _ = _pages(
        {"p": [[_raw("Roman aqueduct carrying water across a valley")]]},
        totals={"p": 100},
    )
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(max_pages_per_provider=1),
        search_page=search,
        download=_downloader([]),
    )
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.search_complete is False
    assert result.authoritative is False
    assert result.partial_reasons
    assert result.reason == "best_eligible_candidate_selected_from_partial_pool"
    report = result.provider_reports[0]
    assert report.truncated is True
    assert result.selected_candidate is not None


def test_budget_truncated_without_eligible_is_partial_not_no_eligible():
    search, _ = _pages(
        {"p": [[_raw("Unrelated modern city skyline")]]},
        totals={"p": 100},
    )
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(max_pages_per_provider=1),
        search_page=search,
        download=_downloader([]),
    )
    assert result.outcome == VideoJointOutcome.PARTIAL.value
    assert result.search_complete is False
    assert result.authoritative is False
    assert result.reason == "search_partial_no_eligible_video"


# 17. A runtime timeout is a documented partial evaluation, distinct from
#     "no results", and does not prevent using the remaining providers.
def test_provider_timeout_is_reported_as_partial_not_no_results():
    def search_page(provider, query, page, per_page):
        if provider == "slow":
            raise TimeoutError("provider timed out")
        return ProviderPage(
            candidates=[_raw("Roman aqueduct carrying water", provider=provider)],
            total_available=0,
            per_page=per_page,
        )

    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["slow", "ok"],
        config=_config(),
        search_page=search_page,
        download=_downloader([]),
    )
    reports = {item.provider: item for item in result.provider_reports}
    assert reports["slow"].state == ProviderState.TIMEOUT.value
    assert reports["ok"].state == ProviderState.QUERIED.value
    assert any(reason.startswith("provider_timeout:slow") for reason in result.partial_reasons)
    assert result.outcome == VideoJointOutcome.SELECTED.value
    assert result.search_complete is False
    assert result.authoritative is False


# 18. Real provider resolution metadata reaches the declared-size filter
#     without downloading the clip.
def test_video_asset_resolution_is_carried_to_candidate_metadata():
    from pipeline.media_fetcher import MediaFetcher
    from pipeline.providers.base import VideoAsset

    low = VideoAsset(
        url="https://cdn.example/low.mp4",
        file_path=Path(),
        duration=8.0,
        resolution=(640, 360),
        provider="pexels",
        title="Roman aqueduct",
    )
    raw = MediaFetcher._joint_video_candidate_dict(low, "pexels")
    assert raw["width"] == 640
    assert raw["height"] == 360

    search, _ = _pages({"p": [[raw]]})
    result = evaluate_video_candidates(
        scene_spec=_scene_spec(),
        queries=["roman aqueduct"],
        providers=["p"],
        config=_config(min_declared_width=1280, min_declared_height=720),
        search_page=search,
        download=_downloader([]),
    )
    assert result.outcome == VideoJointOutcome.NO_ELIGIBLE.value
    assert any(item.reason == "declared_width_too_low" for item in result.rejected)
