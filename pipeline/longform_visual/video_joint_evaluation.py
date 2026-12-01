"""P04.1 — joint evaluation of long-form video candidates (opt-in).

This module is the **isolated video step** of the P04 source-expansion plan.
It never runs for images, AI images, shorts or the legacy selector, and the
default is OFF.

What it does
------------
For one final long-form scene it:

1. takes the **configured** video providers from the caller (nothing is
   hardcoded here),
2. consults every *operational* provider within the existing P01 retrieval
   budget (queries, pages, per-provider/global candidate caps),
3. normalises every provider page with the canonical P01 ``Candidate``
   contract,
4. applies the existing hard filters (duration window, declared resolution,
   anachronism, duplicate/cross-video URLs) **before** a candidate can be
   eligible,
5. ranks the **whole evaluated pool** with the unchanged P01/P03 text ranker
   and the P03-calibrated relevance floor (``SemanticConfig.min_relevance_score``
   / ``RetrievalBudget``),
6. downloads only the approved top-N (metadata is enough to compare; whole
   provider catalogues are never downloaded), and
7. returns an explicit exit contract that distinguishes a selected video,
   a completed search without eligible video, a partial search, a failure that
   needs recovery and a mandatory search that is still pending.  A selected
   video from a budget-truncated pool is returned with
   ``search_complete=False`` and an explicit ``partial_reasons`` list, so it
   never claims optimality over resources that were not consulted.

Activation
----------
* ``P04_VIDEO_JOINT_EVAL=1`` (default ``0``).
* the P01.2 long-form visual snapshot must be enabled for the current job,
* optional ``P04_VIDEO_JOINT_JOB_IDS`` narrows activation to those
  ``AUTOTUBE_JOB_ID`` values (same contract as ``P05_CANARY_JOB_IDS``).

No other flag (``MEDIA_SELECTOR``, ``P02_VISUAL_MODE``, ``P04_SOURCE_ROUTER``,
``P05_INTEGRATED``) is read or changed.  When the flag is off the caller keeps
the byte-equivalent legacy path.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Sequence

from pipeline.media_semantics.config import RankingWeights, RetrievalBudget
from pipeline.media_semantics.contracts import (
    Candidate,
    SceneSpec,
)
from pipeline.media_semantics.normalization import normalize_candidate
from pipeline.media_semantics.ranking import SemanticTextRanker

VIDEO_JOINT_VERSION = "p04.1-video-joint-eval-1"
OPTIN_ENV = "P04_VIDEO_JOINT_EVAL"
JOB_IDS_ENV = "P04_VIDEO_JOINT_JOB_IDS"
JOB_ID_ENV = "AUTOTUBE_JOB_ID"

# Activation provenance, mirroring the P01.2 vocabulary.
ACTIVATION_DEFAULT = "default_off"
ACTIVATION_ENV_JOB = "env_job_optin"
ACTIVATION_ENV_DISABLED = "env_job_disabled"
ACTIVATION_ENV_INVALID = "env_invalid_value"
ACTIVATION_ENV_MISSING_JOB = "env_missing_job_id"
ACTIVATION_ENV_JOB_NOT_ALLOWED = "env_job_not_allowed"
ACTIVATION_ENV_LONGFORM_OFF = "longform_visual_disabled"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})


class VideoJointOutcome(str, Enum):
    """Explicit exit contract of the video step.

    The states are mutually exclusive.  ``authoritative``/``search_complete``
    are only true when every operational provider finished its mandatory
    consultation without a truncating budget cap.  A ``SELECTED`` outcome may
    therefore be non-authoritative (``partial_reasons`` non-empty): it means
    "best candidate of the pool actually evaluated", never "global optimum".
    """

    SELECTED = "video_eligible_selected"
    NO_ELIGIBLE = "search_completed_no_eligible_video"
    PARTIAL = "search_partial_budget_or_unavailable"
    FAILED = "search_failed_recovery_required"
    PENDING = "mandatory_search_pending"


class ProviderState(str, Enum):
    """Terminal state of one configured video provider for one scene."""

    QUERIED = "queried"
    NO_RESULTS = "no_results"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"
    BUDGET_EXHAUSTED = "budget_exhausted"
    NOT_QUERIED = "not_queried"


class ProviderUnavailableError(RuntimeError):
    """The provider is configured but cannot be used for this scene."""


class ProviderTimeoutError(RuntimeError):
    """The provider search timed out."""


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


def _is_timeout(exc: BaseException) -> bool:
    """Classify provider timeouts without importing a network library."""

    if isinstance(exc, (TimeoutError, ProviderTimeoutError)):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "timedout" in name


@dataclass(frozen=True)
class JointVideoConfig:
    """Resolved activation and budgets for one long-form generation."""

    enabled: bool = False
    activation: str = ACTIVATION_DEFAULT
    job_id: str = ""
    # Budgets are copied from the existing P01 retrieval budget.  No new
    # relevance threshold is introduced: the P03-calibrated floor is reused.
    max_queries: int = 10
    max_pages_per_provider: int = 2
    max_candidates_total: int = 80
    max_per_provider: int = 30
    max_per_query: int = 24
    max_downloads: int = 3
    min_relevance_score: float = 0.18
    strong_relevance_score: float = 0.30
    # Declared-resolution guard reused from the channel media strategy.
    # ``0`` means "no declared-size veto" (unknown dimensions are never
    # rejected, matching legacy behaviour for providers without metadata).
    min_declared_width: int = 0
    min_declared_height: int = 0
    page_size: int = 20

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "activation": str(self.activation),
            "job_id": str(self.job_id),
            "max_queries": int(self.max_queries),
            "max_pages_per_provider": int(self.max_pages_per_provider),
            "max_candidates_total": int(self.max_candidates_total),
            "max_per_provider": int(self.max_per_provider),
            "max_per_query": int(self.max_per_query),
            "max_downloads": int(self.max_downloads),
            "min_relevance_score": float(self.min_relevance_score),
            "strong_relevance_score": float(self.strong_relevance_score),
            "min_declared_width": int(self.min_declared_width),
            "min_declared_height": int(self.min_declared_height),
            "page_size": int(self.page_size),
        }


def _job_scope(env: Mapping[str, str]) -> set[str]:
    raw = str(env.get(JOB_IDS_ENV, "") or "")
    return {token.strip() for token in raw.split(",") if token.strip()}


def resolve_joint_video_config(
    *,
    longform_enabled: bool,
    budget: RetrievalBudget | None = None,
    media_strategy: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    job_id: str | int | None = None,
    min_relevance_score: float = 0.18,
) -> JointVideoConfig:
    """Resolve activation without mutating any global/cached configuration.

    Fail-closed: invalid, missing job scope, missing job id or a disabled
    long-form snapshot keep the route OFF.  ``P04_VIDEO_JOINT_EVAL`` being on
    is never enough by itself.
    """

    source = os.environ if env is None else env
    strategy = dict(media_strategy or {})
    budget = budget or RetrievalBudget()
    current_job = str(job_id or source.get(JOB_ID_ENV, "") or "").strip()

    def _base(enabled: bool, activation: str) -> JointVideoConfig:
        try:
            min_width = int(strategy.get("min_stock_image_width", 0) or 0)
        except (TypeError, ValueError):
            min_width = 0
        try:
            min_height = int(strategy.get("min_stock_image_height", 0) or 0)
        except (TypeError, ValueError):
            min_height = 0
        return JointVideoConfig(
            enabled=enabled,
            activation=activation,
            job_id=current_job,
            max_queries=max(1, int(budget.max_queries)),
            max_pages_per_provider=max(1, int(budget.max_pages_per_provider)),
            max_candidates_total=max(1, int(budget.max_total)),
            max_per_provider=max(1, int(budget.max_per_provider)),
            max_per_query=max(1, int(budget.max_per_query)),
            max_downloads=max(1, int(budget.top_n_download)),
            min_relevance_score=max(0.0, min(1.0, float(min_relevance_score))),
            strong_relevance_score=0.30,
            min_declared_width=max(0, min_width),
            min_declared_height=max(0, min_height),
        )

    if not longform_enabled:
        return _base(False, ACTIVATION_ENV_LONGFORM_OFF)

    raw = source.get(OPTIN_ENV)
    if raw is None:
        return _base(False, ACTIVATION_DEFAULT)
    master = _as_bool(raw)
    if master is None:
        return _base(False, ACTIVATION_ENV_INVALID)
    if not master:
        return _base(False, ACTIVATION_ENV_DISABLED)
    if not current_job:
        return _base(False, ACTIVATION_ENV_MISSING_JOB)
    scope = _job_scope(source)
    if scope and current_job not in scope:
        return _base(False, ACTIVATION_ENV_JOB_NOT_ALLOWED)

    # ``min_relevance_score`` comes from the caller's SemanticConfig (P03
    # calibrated floor).  No new relevance threshold is invented here.
    return _base(True, ACTIVATION_ENV_JOB)


@dataclass
class ProviderPage:
    """One normalised provider page returned by the injected adapter."""

    candidates: list[dict[str, Any]] = field(default_factory=list)
    total_available: int = 0
    per_page: int = 20


@dataclass
class ProviderReport:
    provider: str
    state: str = ProviderState.NOT_QUERIED.value
    operational: bool = True
    requests: int = 0
    pages_fetched: int = 0
    candidates: int = 0
    more_available: bool = False
    truncated: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "state": self.state,
            "operational": bool(self.operational),
            "requests": int(self.requests),
            "pages_fetched": int(self.pages_fetched),
            "candidates": int(self.candidates),
            "more_available": bool(self.more_available),
            "truncated": bool(self.truncated),
            "detail": self.detail,
        }


@dataclass
class RejectedCandidate:
    provider: str
    url: str
    reason: str
    score: float | None = None
    provider_asset_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "url": self.url,
            "reason": self.reason,
            "score": None if self.score is None else round(float(self.score), 6),
            "provider_asset_id": self.provider_asset_id,
        }


@dataclass
class DownloadAttempt:
    provider: str
    url: str
    result: str
    reason: str = ""
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "url": self.url,
            "result": self.result,
            "reason": self.reason,
            "score": None if self.score is None else round(float(self.score), 6),
        }


@dataclass
class JointVideoResult:
    """Explicit result of one video joint-evaluation step."""

    outcome: str
    search_complete: bool
    authoritative: bool
    reason: str = ""
    selected: dict[str, Any] | None = None
    selected_candidate: Candidate | None = None
    selected_score: float | None = None
    best_candidate: Candidate | None = None
    best_score: float | None = None
    queries: list[str] = field(default_factory=list)
    providers_configured: list[str] = field(default_factory=list)
    providers_operational: list[str] = field(default_factory=list)
    providers_queried: list[str] = field(default_factory=list)
    providers_unavailable: list[str] = field(default_factory=list)
    providers_not_queried: list[str] = field(default_factory=list)
    pending_providers: list[str] = field(default_factory=list)
    provider_reports: list[ProviderReport] = field(default_factory=list)
    candidates_evaluated: int = 0
    candidates_eligible: int = 0
    rejected: list[RejectedCandidate] = field(default_factory=list)
    download_attempts: list[DownloadAttempt] = field(default_factory=list)
    # Explicit reasons why the evaluated universe is smaller than the
    # configured one (runtime provider failure or a documented budget cap).
    # Non-empty means the result must NOT claim absolute optimality.
    partial_reasons: list[str] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    version: str = VIDEO_JOINT_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "outcome": self.outcome,
            "search_complete": bool(self.search_complete),
            "authoritative": bool(self.authoritative),
            "reason": self.reason,
            "partial_reasons": list(self.partial_reasons),
            "selected": dict(self.selected or {}),
            "selected_candidate": (
                self.selected_candidate.to_dict()
                if self.selected_candidate is not None else None
            ),
            "selected_score": (
                None if self.selected_score is None
                else round(float(self.selected_score), 6)
            ),
            "best_candidate": (
                self.best_candidate.to_dict()
                if self.best_candidate is not None else None
            ),
            "best_score": (
                None if self.best_score is None
                else round(float(self.best_score), 6)
            ),
            "queries": list(self.queries),
            "providers_configured": list(self.providers_configured),
            "providers_operational": list(self.providers_operational),
            "providers_queried": list(self.providers_queried),
            "providers_unavailable": list(self.providers_unavailable),
            "providers_not_queried": list(self.providers_not_queried),
            "pending_providers": list(self.pending_providers),
            "provider_reports": [report.to_dict() for report in self.provider_reports],
            "candidates_evaluated": int(self.candidates_evaluated),
            "candidates_eligible": int(self.candidates_eligible),
            "rejected": [item.to_dict() for item in self.rejected],
            "download_attempts": [item.to_dict() for item in self.download_attempts],
            "budget": dict(self.budget),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
        }


# Injected adapters ----------------------------------------------------------
# ``search_page(provider, query, page, per_page) -> ProviderPage``
ProviderSearchPage = Callable[[str, str, int, int], ProviderPage]
DownloadFn = Callable[[Candidate], dict[str, Any] | None]
ValidateFn = Callable[[dict[str, Any], Candidate], bool]
FilterFn = Callable[[Candidate], str]


def _canonical_candidate_key(candidate: Candidate) -> str:
    """Stable duplicate key from provider id / normalised media URL."""

    for url in (candidate.download_url, candidate.asset_url, candidate.page_url):
        value = str(url or "").split("?", 1)[0].split("#", 1)[0].rstrip("/").lower()
        if value:
            return value
    provider = str(candidate.provider or "").strip().lower()
    asset_id = str(candidate.provider_asset_id or "").strip()
    if provider and asset_id:
        return f"{provider}:{asset_id}"
    return ""


def _dedupe_queries(queries: Iterable[str], max_queries: int) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in queries or []:
        query = " ".join(str(raw or "").split())
        if not query:
            continue
        key = query.lower()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(query)
        if len(ordered) >= max_queries:
            break
    return ordered


def _reject(
    candidate: Candidate, reason: str, score: float | None = None
) -> RejectedCandidate:
    return RejectedCandidate(
        provider=str(candidate.provider or ""),
        url=str(candidate.download_url or candidate.asset_url or candidate.page_url or ""),
        reason=reason,
        score=score,
        provider_asset_id=str(candidate.provider_asset_id or ""),
    )


def _duration_bounds(scene_spec: SceneSpec) -> tuple[float, float]:
    """Same window as the legacy video chain (``_try_video_providers``)."""

    target = float(scene_spec.duration or 0.0)
    if target <= 0.0:
        target = 5.0
    return max(target * 0.8, 1.0), target * 4.0


def _provider_state_priority(state: str) -> int:
    order = {
        ProviderState.UNAVAILABLE.value: 0,
        ProviderState.TIMEOUT.value: 1,
        ProviderState.PROVIDER_ERROR.value: 2,
        ProviderState.BUDGET_EXHAUSTED.value: 3,
        ProviderState.NOT_QUERIED.value: 4,
        ProviderState.NO_RESULTS.value: 5,
        ProviderState.QUERIED.value: 6,
    }
    return order.get(state, 99)


def evaluate_video_candidates(
    *,
    scene_spec: SceneSpec,
    queries: Sequence[str],
    providers: Sequence[str],
    config: JointVideoConfig,
    search_page: ProviderSearchPage,
    unavailable_providers: Iterable[str] = (),
    filter_reason: FilterFn | None = None,
    download: DownloadFn | None = None,
    validate: ValidateFn | None = None,
    ranker: SemanticTextRanker | None = None,
    weights: RankingWeights | None = None,
) -> JointVideoResult:
    """Evaluate video candidates from every operational provider jointly.

    The function is pure with respect to providers: it only calls the injected
    ``search_page``/``download``/``validate`` adapters.  It never touches
    legacy provider circuit breakers, scenes, narration or the database.
    """

    started = time.monotonic()
    ranker = ranker or SemanticTextRanker(weights=weights or RankingWeights())
    min_dur, max_dur = _duration_bounds(scene_spec)

    configured: list[str] = []
    seen_providers: set[str] = set()
    for provider in providers or []:
        name = str(provider or "").strip()
        if not name or name in seen_providers:
            continue
        seen_providers.add(name)
        configured.append(name)

    unavailable = {str(item).strip() for item in (unavailable_providers or ()) if str(item).strip()}
    reports: dict[str, ProviderReport] = {}
    operational: list[str] = []
    for name in configured:
        report = ProviderReport(provider=name)
        if name in unavailable:
            report.operational = False
            report.state = ProviderState.UNAVAILABLE.value
            report.detail = "not_operational_before_search"
        else:
            operational.append(name)
        reports[name] = report

    eligible_queries = _dedupe_queries(queries, config.max_queries)
    result = JointVideoResult(
        outcome=VideoJointOutcome.PENDING.value,
        search_complete=False,
        authoritative=False,
        queries=list(eligible_queries),
        providers_configured=list(configured),
        providers_operational=list(operational),
        providers_unavailable=[name for name in configured if name in unavailable],
        budget={
            "max_queries": int(config.max_queries),
            "max_pages_per_provider": int(config.max_pages_per_provider),
            "max_candidates_total": int(config.max_candidates_total),
            "max_per_provider": int(config.max_per_provider),
            "max_per_query": int(config.max_per_query),
            "max_downloads": int(config.max_downloads),
            "min_relevance_score": float(config.min_relevance_score),
            "max_duration_sec": round(max_dur, 3),
            "min_duration_sec": round(min_dur, 3),
        },
    )

    if not configured:
        result.outcome = VideoJointOutcome.FAILED.value
        result.reason = "no_video_provider_configured"
        result.search_complete = False
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    if not operational:
        result.outcome = VideoJointOutcome.PARTIAL.value
        result.reason = "no_operational_video_provider"
        result.search_complete = False
        result.providers_not_queried = list(configured)
        result.elapsed_ms = (time.monotonic() - started) * 1000
        result.provider_reports = list(reports.values())
        return result

    if not eligible_queries:
        result.outcome = VideoJointOutcome.FAILED.value
        result.reason = "no_search_queries"
        result.providers_not_queried = list(operational)
        result.search_complete = False
        result.elapsed_ms = (time.monotonic() - started) * 1000
        result.provider_reports = list(reports.values())
        return result

    # ── Mandatory consultation: query-major round-robin ──────────────
    # Every operational provider receives the first query before any provider
    # gets a second one.  This prevents a fast provider from consuming the
    # global candidate budget before the others are even consulted.
    candidates: list[Candidate] = []
    seen_candidates: set[str] = set()
    pending: set[str] = set()
    global_exhausted = False

    def _register_rejection(candidate: Candidate, reason: str, score: float | None = None) -> None:
        result.rejected.append(_reject(candidate, reason, score))

    for query in eligible_queries:
        if global_exhausted:
            break
        for provider in operational:
            if global_exhausted:
                break
            report = reports[provider]
            if report.state in (
                ProviderState.UNAVAILABLE.value,
                ProviderState.TIMEOUT.value,
                ProviderState.PROVIDER_ERROR.value,
            ):
                continue
            if len(candidates) >= config.max_candidates_total:
                pending.add(provider)
                report.state = ProviderState.BUDGET_EXHAUSTED.value
                report.detail = "global_candidate_budget_exhausted"
                result.providers_not_queried.append(provider)
                global_exhausted = True
                break
            if report.state == ProviderState.NOT_QUERIED.value:
                report.state = ProviderState.NO_RESULTS.value
            provider_added = 0
            for page in range(1, config.max_pages_per_provider + 1):
                if len(candidates) >= config.max_candidates_total:
                    report.state = ProviderState.BUDGET_EXHAUSTED.value
                    report.truncated = True
                    report.detail = "global_candidate_budget_exhausted"
                    break
                remaining_global = config.max_candidates_total - len(candidates)
                remaining_provider = config.max_per_provider - provider_added
                remaining_query = config.max_per_query - provider_added
                if remaining_provider <= 0 or remaining_query <= 0:
                    report.state = ProviderState.BUDGET_EXHAUSTED.value
                    report.truncated = True
                    report.detail = "per_provider_or_per_query_budget_exhausted"
                    break
                per_page = max(1, min(config.page_size, remaining_provider, remaining_query))
                report.requests += 1
                try:
                    page_result = search_page(provider, query, page, per_page)
                except ProviderUnavailableError as exc:
                    report.state = ProviderState.UNAVAILABLE.value
                    report.detail = str(exc) or "provider_unavailable"
                    break
                except Exception as exc:  # noqa: BLE001 - classified below
                    if _is_timeout(exc):
                        report.state = ProviderState.TIMEOUT.value
                        report.detail = f"{type(exc).__name__}: {exc}"
                    else:
                        report.state = ProviderState.PROVIDER_ERROR.value
                        report.detail = f"{type(exc).__name__}: {exc}"
                    break
                raw_candidates = list(getattr(page_result, "candidates", []) or [])
                total_available = int(getattr(page_result, "total_available", 0) or 0)
                actual_per_page = int(getattr(page_result, "per_page", per_page) or per_page)
                report.pages_fetched += 1
                if not raw_candidates:
                    if report.pages_fetched == 1:
                        report.state = ProviderState.NO_RESULTS.value
                    break
                if report.state != ProviderState.BUDGET_EXHAUSTED.value:
                    report.state = ProviderState.QUERIED.value
                for index, raw in enumerate(raw_candidates):
                    if not isinstance(raw, dict):
                        continue
                    if len(candidates) >= config.max_candidates_total:
                        report.state = ProviderState.BUDGET_EXHAUSTED.value
                        report.truncated = True
                        report.detail = "global_candidate_budget_exhausted"
                        global_exhausted = True
                        break
                    candidate = normalize_candidate(
                        raw,
                        provider=provider,
                        query=query,
                        page=page,
                        provider_rank=index,
                        media_type="video",
                    )
                    raw_type = str(raw.get("type") or "").strip().lower()
                    if raw_type and raw_type != "video":
                        _register_rejection(candidate, "not_a_video_asset")
                        continue
                    key = _canonical_candidate_key(candidate)
                    if key and key in seen_candidates:
                        _register_rejection(candidate, "duplicate_candidate")
                        continue
                    if key:
                        seen_candidates.add(key)
                    report.candidates += 1
                    provider_added += 1
                    candidates.append(candidate)
                report.more_available = bool(
                    total_available > 0 and page * actual_per_page < total_available
                )
                if global_exhausted:
                    break
                if not report.more_available:
                    break
                if provider_added >= config.max_per_provider:
                    report.truncated = report.more_available
                    report.state = ProviderState.BUDGET_EXHAUSTED.value
                    report.detail = "per_provider_budget_exhausted"
                    break
                if provider_added >= config.max_per_query:
                    report.truncated = report.more_available
                    report.state = ProviderState.BUDGET_EXHAUSTED.value
                    report.detail = "per_query_budget_exhausted"
                    break
            if (
                report.more_available
                and report.pages_fetched >= config.max_pages_per_provider
                and report.state == ProviderState.QUERIED.value
            ):
                report.truncated = True
                report.state = ProviderState.BUDGET_EXHAUSTED.value
                report.detail = "pagination_budget_exhausted"
            if report.state == ProviderState.BUDGET_EXHAUSTED.value and not report.truncated:
                report.truncated = report.more_available
            if report.state == ProviderState.NO_RESULTS.value and report.requests > 0:
                # Consultation happened; a later query may still find results.
                pass

    # Any operational provider whose report is still NOT_QUERIED because the
    # loop never reached it means the mandatory consultation is pending.
    for provider in operational:
        report = reports[provider]
        if report.state == ProviderState.NOT_QUERIED.value:
            pending.add(provider)
            if provider not in result.providers_not_queried:
                result.providers_not_queried.append(provider)

    result.candidates_evaluated = len(candidates)
    result.providers_queried = [
        name for name in operational if reports[name].requests > 0
    ]
    result.pending_providers = sorted(pending)

    if pending:
        result.outcome = VideoJointOutcome.PENDING.value
        result.search_complete = False
        result.authoritative = False
        result.reason = "mandatory_provider_search_pending"
        result.provider_reports = [reports[name] for name in configured]
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    # A provider that was operational but failed during the search makes the
    # comparison partial: we cannot claim the whole universe was evaluated.
    runtime_failures = [
        name for name in operational
        if reports[name].state in (
            ProviderState.TIMEOUT.value,
            ProviderState.PROVIDER_ERROR.value,
            ProviderState.UNAVAILABLE.value,
        )
    ]

    # A documented cap (pagination / per-provider / global candidate budget)
    # is also a partial evaluation: the provider had more results but the
    # approved budget stopped the enumeration.  Pre-declared unavailable
    # providers are *not* partial: they were reported and never operational.
    partial_reasons: list[str] = []
    for name in configured:
        report = reports[name]
        if name in runtime_failures:
            partial_reasons.append(f"provider_{report.state}:{name}")
        elif (
            name in operational
            and (
                report.truncated
                or report.state == ProviderState.BUDGET_EXHAUSTED.value
            )
        ):
            partial_reasons.append(
                f"budget_exhausted:{name}:{report.detail or 'documented_cap'}"
            )
    result.partial_reasons = partial_reasons
    is_partial = bool(partial_reasons)

    # ── Hard filters + global ranking ────────────────────────────────
    scored: list[tuple[Candidate, float]] = []
    for candidate in candidates:
        reason = ""
        if str(candidate.media_type or "").lower() != "video":
            reason = "not_a_video_asset"
        if filter_reason is not None:
            if not reason:
                try:
                    reason = str(filter_reason(candidate) or "")
                except Exception as exc:  # noqa: BLE001 - filter failures are explicit
                    reason = f"filter_error:{type(exc).__name__}"
        if not reason:
            if candidate.duration is not None and candidate.duration > 0:
                if candidate.duration < min_dur or candidate.duration > max_dur:
                    reason = "duration_out_of_range"
            if not reason and config.min_declared_width > 0:
                if candidate.width is not None and int(candidate.width) < config.min_declared_width:
                    reason = "declared_width_too_low"
            if not reason and config.min_declared_height > 0:
                if candidate.height is not None and int(candidate.height) < config.min_declared_height:
                    reason = "declared_height_too_low"
        if reason:
            _register_rejection(candidate, reason)
            continue
        scored.append((candidate, 0.0))

    if scored:
        breakdowns = ranker.score_many(scene_spec, [item[0] for item in scored])
        ranked: list[tuple[Candidate, float]] = []
        for (candidate, _), breakdown in zip(scored, breakdowns):
            final = float(breakdown.final)
            candidate.metadata_status = breakdown.metadata_status  # type: ignore[arg-type]
            ranked.append((candidate, final))
        scored = ranked

    threshold = float(config.min_relevance_score)
    eligible = [
        (candidate, score)
        for candidate, score in scored
        if score + 1e-9 >= threshold
    ]
    for candidate, score in scored:
        if score + 1e-9 < threshold:
            _register_rejection(candidate, "below_relevance_threshold", score)

    # Deterministic ordering: relevance first, then provider name and the
    # provider's own rank/URL.  No randomness, no insertion-order dependency.
    eligible.sort(
        key=lambda item: (
            -float(item[1]),
            str(item[0].provider),
            str(item[0].provider_asset_id or ""),
            str(item[0].download_url or item[0].asset_url or ""),
        )
    )
    result.candidates_eligible = len(eligible)
    if eligible:
        result.best_candidate = eligible[0][0]
        result.best_score = eligible[0][1]

    result.provider_reports = [reports[name] for name in configured]

    # ``search_complete``/``authoritative`` describe the *consultation*, not
    # the download.  They stay true only when every operational provider was
    # queried exhaustively within no truncating cap.
    result.search_complete = not is_partial
    result.authoritative = not is_partial

    if not eligible:
        if is_partial:
            result.outcome = VideoJointOutcome.PARTIAL.value
            result.reason = "search_partial_no_eligible_video"
        else:
            result.outcome = VideoJointOutcome.NO_ELIGIBLE.value
            result.reason = "no_candidate_above_threshold_after_filters"
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    # ── Controlled download of the approved top-N ───────────────────
    if download is None:
        # Metadata-only mode (offline benchmarks): the winner is explicit but
        # no file exists.  Never claim a downloadable asset.
        result.outcome = VideoJointOutcome.SELECTED.value
        result.selected_candidate = eligible[0][0]
        result.selected_score = eligible[0][1]
        result.selected = None
        result.reason = (
            "metadata_only_selection_from_partial_pool"
            if is_partial else "metadata_only_selection"
        )
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    attempts = 0
    for candidate, score in eligible:
        if attempts >= config.max_downloads:
            result.reason = "download_budget_exhausted"
            break
        attempts += 1
        try:
            asset = download(candidate)
        except Exception as exc:  # noqa: BLE001 - download failures are safe
            result.download_attempts.append(DownloadAttempt(
                provider=candidate.provider,
                url=str(candidate.download_url or candidate.asset_url or ""),
                result="failed",
                reason=f"{type(exc).__name__}: {exc}",
                score=score,
            ))
            continue
        if not asset or not asset.get("path"):
            result.download_attempts.append(DownloadAttempt(
                provider=candidate.provider,
                url=str(candidate.download_url or candidate.asset_url or ""),
                result="failed",
                reason="download_returned_no_asset",
                score=score,
            ))
            continue
        if asset.get("type") != "video":
            result.download_attempts.append(DownloadAttempt(
                provider=candidate.provider,
                url=str(candidate.download_url or candidate.asset_url or ""),
                result="rejected_validation",
                reason="downloaded_asset_is_not_video",
                score=score,
            ))
            continue
        valid = True
        if validate is not None:
            try:
                valid = bool(validate(asset, candidate))
            except Exception as exc:  # noqa: BLE001
                valid = False
                result.download_attempts.append(DownloadAttempt(
                    provider=candidate.provider,
                    url=str(candidate.download_url or candidate.asset_url or ""),
                    result="rejected_validation",
                    reason=f"validator_error:{type(exc).__name__}",
                    score=score,
                ))
        if not valid:
            if not result.download_attempts or result.download_attempts[-1].provider != candidate.provider:
                result.download_attempts.append(DownloadAttempt(
                    provider=candidate.provider,
                    url=str(candidate.download_url or candidate.asset_url or ""),
                    result="rejected_validation",
                    reason="validation_failed",
                    score=score,
                ))
            continue
        result.download_attempts.append(DownloadAttempt(
            provider=candidate.provider,
            url=str(candidate.download_url or candidate.asset_url or ""),
            result="downloaded",
            score=score,
        ))
        result.outcome = VideoJointOutcome.SELECTED.value
        result.selected_candidate = candidate
        result.selected_score = score
        result.selected = dict(asset)
        result.reason = (
            "best_eligible_candidate_selected_from_partial_pool"
            if is_partial else "best_eligible_candidate_selected"
        )
        result.elapsed_ms = (time.monotonic() - started) * 1000
        return result

    result.outcome = VideoJointOutcome.FAILED.value
    result.search_complete = not is_partial
    result.authoritative = False
    result.reason = (
        result.reason if result.reason == "download_budget_exhausted"
        else "eligible_candidates_failed_download_or_validation"
    )
    result.elapsed_ms = (time.monotonic() - started) * 1000
    return result
