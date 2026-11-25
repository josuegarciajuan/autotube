"""P03.3 — opt-in provider/benchmark layer for long-form fragment queries.

This module is intentionally offline and provider-agnostic:

* it **never** calls a real stock provider by itself;
* callers inject provider callables (real or fake);
* ``enabled=False`` is the default and performs zero provider calls;
* every provider/scorer exception is caught, counted and never propagates;
* it only compares queries already declared on a scene (P03.1 output and the
  inherited legacy baseline).  It never generates new queries or calls an LLM.

The goal is to make query-provider experiments measurable without activating
anything in production.  P03.3 does not change selection, providers or
``MediaFetcher`` tiers; it only exposes comparison metrics.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from .fragment_queries import (
    SOURCE_LLM,
    collect_fragment_query_candidates,
    inherited_query_for_scene,
    validate_fragment_query,
)

logger = logging.getLogger(__name__)

PROVIDER_FALLBACK = "fallback"
QUERY_SOURCE_LLM = "fragment_query"
QUERY_SOURCE_INHERITED = "inherited"

ProviderCall = Callable[[str, Mapping[str, Any]], Any]
ScorerCall = Callable[[Any, Mapping[str, Any]], float]


@dataclass(frozen=True)
class BenchmarkQuery:
    """One query to compare across providers."""

    query: str
    source: str
    fragment_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "source": self.source,
            "fragment_id": self.fragment_id,
        }


@dataclass(frozen=True)
class FragmentQueryProviderResult:
    """Result of one provider call for one query."""

    scene_index: int
    fragment_id: str
    query: str
    query_source: str
    provider: str
    candidates: int = 0
    score: float | None = None
    error: str = ""
    fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_index": int(self.scene_index),
            "fragment_id": self.fragment_id,
            "query": self.query,
            "query_source": self.query_source,
            "provider": self.provider,
            "candidates": int(self.candidates),
            "score": self.score,
            "error": self.error,
            "fallback": bool(self.fallback),
        }


@dataclass
class FragmentQueryBenchmark:
    """Aggregated, deterministic comparison of query/provider results."""

    enabled: bool = False
    scenes: int = 0
    queries: int = 0
    provider_calls: int = 0
    errors: int = 0
    fallbacks: int = 0
    best_query: str = ""
    best_query_source: str = ""
    best_provider: str = ""
    results: list[FragmentQueryProviderResult] = field(default_factory=list)
    query_summaries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "scenes": int(self.scenes),
            "queries": int(self.queries),
            "provider_calls": int(self.provider_calls),
            "errors": int(self.errors),
            "fallbacks": int(self.fallbacks),
            "best_query": self.best_query,
            "best_query_source": self.best_query_source,
            "best_provider": self.best_provider,
            "query_summaries": list(self.query_summaries),
            "results": [result.to_dict() for result in self.results],
        }


def collect_benchmark_queries(
    scene: Any,
    theme_context: Any = None,
    *,
    enabled: bool = False,
    max_chars: int = 100,
    max_queries: int = 5,
) -> list[BenchmarkQuery]:
    """Return valid LLM candidates plus the inherited baseline for one scene.

    Only ``fragment_query_source == "llm"`` candidates are included (missing
    source is accepted for P03.2 compatibility).  Invalid queries are skipped.
    The inherited ``search_query_en`` is appended as the comparison baseline.
    Exact duplicates are removed preserving the first appearance.
    """

    if not enabled or not isinstance(scene, Mapping):
        return []

    limit = max(1, int(max_chars or 100))
    cap = max(1, int(max_queries or 1))
    fragment_id = str(scene.get("fragment_id") or scene.get("media_request_id") or "")
    queries: list[BenchmarkQuery] = []
    seen: set[str] = set()

    def _add(query: str, source: str) -> None:
        normalised = " ".join(str(query or "").split())
        if not normalised or normalised in seen:
            return
        seen.add(normalised)
        queries.append(
            BenchmarkQuery(
                query=normalised,
                source=source,
                fragment_id=fragment_id,
            )
        )

    for candidate in collect_fragment_query_candidates(scene):
        if candidate.source and candidate.source != SOURCE_LLM:
            continue
        if validate_fragment_query(
            candidate.query, max_chars=limit, theme_context=theme_context,
        ):
            continue
        _add(candidate.query, QUERY_SOURCE_LLM)

    inherited = inherited_query_for_scene(scene)
    if inherited:
        _add(inherited, QUERY_SOURCE_INHERITED)

    return queries[:cap]


def _normalise_providers(providers: Any) -> list[tuple[str, ProviderCall]]:
    if isinstance(providers, Mapping):
        iterable: Sequence[Any] = list(providers.items())
    elif isinstance(providers, (list, tuple)):
        iterable = providers
    elif providers is None:
        return []
    else:
        iterable = [providers]

    normalised: list[tuple[str, ProviderCall]] = []
    for index, item in enumerate(iterable):
        name = f"provider_{index}"
        call: Any = item
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            name, call = str(item[0]), item[1]
        elif hasattr(item, "search"):
            name = str(getattr(item, "name", type(item).__name__))
            call = getattr(item, "search")
        elif callable(item):
            name = str(getattr(item, "__name__", name))
        if callable(call):
            normalised.append((name, call))
    return normalised


def _mean(values: Iterable[float]) -> float | None:
    items = [float(value) for value in values]
    return sum(items) / len(items) if items else None


def _interpret_provider_result(
    value: Any,
    scene: Mapping[str, Any],
    scorer: ScorerCall | None,
) -> tuple[int, float | None, str]:
    """Return ``(candidate_count, score, error)`` from a provider result."""

    direct_score: float | None = None
    candidates: list[Any]

    if value is None:
        return 0, None, ""
    if isinstance(value, bool):
        return 1, (1.0 if value else 0.0), ""
    if isinstance(value, (int, float)):
        return 0, float(value), ""
    if isinstance(value, Mapping):
        if "candidates" in value:
            raw_candidates = value.get("candidates") or []
            candidates = list(raw_candidates) if isinstance(
                raw_candidates, (list, tuple, set)
            ) else [raw_candidates]
            if "score" in value:
                try:
                    direct_score = float(value.get("score"))
                except (TypeError, ValueError):
                    return len(candidates), None, "invalid_direct_score"
        elif "score" in value:
            try:
                direct_score = float(value.get("score"))
            except (TypeError, ValueError):
                return 0, None, "invalid_direct_score"
            return 1, direct_score, ""
        elif any(
            key in value for key in ("url", "path", "title", "tags", "id")
        ):
            candidates = [value]
        else:
            return 1, None, ""
    elif isinstance(value, (list, tuple, set)):
        candidates = list(value)
    else:
        candidates = [value]

    if direct_score is not None:
        return len(candidates) or 1, direct_score, ""
    if scorer is None or not candidates:
        return len(candidates), None, ""

    scores: list[float] = []
    errors: list[str] = []
    for candidate in candidates:
        try:
            scores.append(float(scorer(candidate, scene)))
        except Exception as exc:  # noqa: BLE001 - benchmark must never crash
            errors.append(f"{type(exc).__name__}: {exc}")
    score = _mean(scores)
    error = "; ".join(errors[:3])
    return len(candidates), score, error


def benchmark_fragment_queries(
    scenes: Sequence[Any],
    providers: Any,
    *,
    scorer: ScorerCall | None = None,
    theme_context: Any = None,
    enabled: bool = False,
    max_chars: int = 100,
    max_queries_per_scene: int = 5,
) -> FragmentQueryBenchmark:
    """Compare scene-declared fragment queries across injected providers.

    Args:
        scenes: Final long-form scene mappings.  Read-only.
        providers: Mapping ``name -> callable``, a sequence of
            ``(name, callable)`` pairs, or objects exposing ``search``.
            Each callable receives ``(query, scene)``.
        scorer: Optional ``callable(candidate, scene) -> float``.  Without it,
            only candidate counts are compared.  A provider may also return a
            numeric score directly.
        theme_context: ThemeContext used for P03.1 query validation.
        enabled: Opt-in flag.  ``False`` (default) returns an empty benchmark
            and performs **zero** provider calls.
        max_chars: Provider query length limit used for validation.
        max_queries_per_scene: Cap on compared queries per scene.

    Returns:
        :class:`FragmentQueryBenchmark` with deterministic best query/provider
        and per-query summaries.  No exception escapes: provider/scorer errors
        are recorded and the affected query is marked as fallback.
    """

    scene_list = list(scenes or [])
    benchmark = FragmentQueryBenchmark(
        enabled=bool(enabled),
        scenes=len(scene_list),
    )
    if not benchmark.enabled:
        return benchmark

    normalised_providers = _normalise_providers(providers)
    first_seen: dict[tuple[str, str], int] = {}
    provider_seen: dict[str, int] = {}

    for scene_index, scene in enumerate(scene_list):
        if not isinstance(scene, Mapping):
            continue
        queries = collect_benchmark_queries(
            scene,
            theme_context,
            enabled=True,
            max_chars=max_chars,
            max_queries=max_queries_per_scene,
        )
        benchmark.queries += len(queries)

        for query in queries:
            key = (query.query, query.source)
            first_seen.setdefault(key, len(first_seen))
            successful_results = 0

            for provider_name, provider_call in normalised_providers:
                provider_seen.setdefault(provider_name, len(provider_seen))
                benchmark.provider_calls += 1
                try:
                    raw = provider_call(query.query, scene)
                    candidates, score, error = _interpret_provider_result(
                        raw, scene, scorer,
                    )
                except Exception as exc:  # noqa: BLE001 - safe fallback
                    candidates, score, error = (
                        0, None, f"{type(exc).__name__}: {exc}",
                    )
                if error:
                    benchmark.errors += 1
                else:
                    successful_results += 1
                benchmark.results.append(
                    FragmentQueryProviderResult(
                        scene_index=scene_index,
                        fragment_id=query.fragment_id,
                        query=query.query,
                        query_source=query.source,
                        provider=provider_name,
                        candidates=candidates,
                        score=score,
                        error=error,
                    )
                )

            if not normalised_providers or successful_results == 0:
                benchmark.fallbacks += 1
                benchmark.results.append(
                    FragmentQueryProviderResult(
                        scene_index=scene_index,
                        fragment_id=query.fragment_id,
                        query=query.query,
                        query_source=query.source,
                        provider=PROVIDER_FALLBACK,
                        fallback=True,
                    )
                )

    _aggregate_benchmark(benchmark, first_seen, provider_seen)
    logger.info(
        "P03.3 fragment query benchmark: scenes=%d queries=%d calls=%d "
        "errors=%d fallbacks=%d best_query=%r best_provider=%s",
        benchmark.scenes,
        benchmark.queries,
        benchmark.provider_calls,
        benchmark.errors,
        benchmark.fallbacks,
        benchmark.best_query[:80],
        benchmark.best_provider,
    )
    return benchmark


def _aggregate_benchmark(
    benchmark: FragmentQueryBenchmark,
    first_seen: Mapping[tuple[str, str], int],
    provider_seen: Mapping[str, int],
) -> None:
    query_groups: dict[tuple[str, str], dict[str, Any]] = {}
    provider_groups: dict[str, dict[str, Any]] = {}

    for result in benchmark.results:
        if result.fallback:
            continue
        key = (result.query, result.query_source)
        group = query_groups.setdefault(
            key,
            {
                "query": result.query,
                "source": result.query_source,
                "provider_calls": 0,
                "candidates": 0,
                "scores": [],
                "errors": 0,
            },
        )
        group["provider_calls"] += 1
        group["candidates"] += int(result.candidates)
        if result.error:
            group["errors"] += 1
        elif result.score is not None:
            group["scores"].append(float(result.score))

        provider = provider_groups.setdefault(
            result.provider,
            {
                "provider": result.provider,
                "calls": 0,
                "candidates": 0,
                "scores": [],
                "errors": 0,
            },
        )
        provider["calls"] += 1
        provider["candidates"] += int(result.candidates)
        if result.error:
            provider["errors"] += 1
        elif result.score is not None:
            provider["scores"].append(float(result.score))

    summaries: list[dict[str, Any]] = []
    for key, group in sorted(
        query_groups.items(), key=lambda item: first_seen.get(item[0], 0),
    ):
        summaries.append({
            "query": group["query"],
            "source": group["source"],
            "provider_calls": int(group["provider_calls"]),
            "candidates": int(group["candidates"]),
            "mean_score": _mean(group["scores"]),
            "errors": int(group["errors"]),
        })
    benchmark.query_summaries = summaries

    if summaries:
        best = max(
            summaries,
            key=lambda row: (
                row["mean_score"] if row["mean_score"] is not None else -1.0,
                row["candidates"],
                -first_seen.get((row["query"], row["source"]), 0),
            ),
        )
        if best["mean_score"] is not None or (
            best["errors"] == 0 and best["candidates"] > 0
        ):
            benchmark.best_query = str(best["query"])
            benchmark.best_query_source = str(best["source"])

    if provider_groups:
        best_provider = max(
            provider_groups.values(),
            key=lambda row: (
                _mean(row["scores"]) if row["scores"] else -1.0,
                row["candidates"],
                -provider_seen.get(row["provider"], 0),
            ),
        )
        if best_provider["scores"] or (
            best_provider["errors"] == 0 and best_provider["candidates"] > 0
        ):
            benchmark.best_provider = str(best_provider["provider"])


__all__ = [
    "BenchmarkQuery",
    "FragmentQueryBenchmark",
    "FragmentQueryProviderResult",
    "PROVIDER_FALLBACK",
    "QUERY_SOURCE_INHERITED",
    "QUERY_SOURCE_LLM",
    "benchmark_fragment_queries",
    "collect_benchmark_queries",
]
