"""P03.1–P03.3 — offline tests for per-fragment long-form visual queries.

All tests are deterministic: the LLM is always a local fake, providers are
injected callables and no network, TTS, audio or database service is touched.
"""

from __future__ import annotations

import copy
import inspect
import json
from types import SimpleNamespace

import pytest

from pipeline.longform_visual.fragment_queries import (
    DEFAULT_MAX_QUERY_CHARS,
    FragmentQueryStats,
    SOURCE_DETERMINISTIC,
    SOURCE_INHERITED,
    SOURCE_LLM,
    build_fragment_queries,
    collect_fragment_query_candidates,
    inherited_query_for_scene,
    select_fragment_query,
    validate_fragment_query,
)
from pipeline.longform_visual.fragment_query_benchmark import (
    PROVIDER_FALLBACK,
    QUERY_SOURCE_INHERITED,
    QUERY_SOURCE_LLM,
    benchmark_fragment_queries,
    collect_benchmark_queries,
)
from pipeline.theme_extractor import ThemeContext
from pipeline.longform_visual import build_visual_snapshot
from orchestrator import PipelineOrchestrator


# ── helpers ──────────────────────────────────────────────────────


def _scene(
    fragment_id: str,
    text: str,
    *,
    parent: str = "0",
    query: str = "",
    duration: float = 5.0,
) -> dict:
    return {
        "start": 0.0,
        "end": duration,
        "duration": duration,
        "texto": text,
        "fragment_text": text,
        "search_query_en": query,
        "fragment_id": fragment_id,
        "media_request_id": fragment_id,
        "parent_block_id": parent,
        "semantic_fragment": True,
    }


def _blocks(*texts: str, queries=None) -> list[dict]:
    queries = list(queries or [""] * len(texts))
    return [
        {
            "asset_idx": index,
            "block_idx": index,
            "texto": text,
            "search_query_en": queries[index],
        }
        for index, text in enumerate(texts)
    ]


def _theme() -> ThemeContext:
    return ThemeContext(
        genre="documental histórico",
        era="siglo_XVII",
        era_decade="17th century",
        visual_style="oscuro_documental",
        key_motifs=["wooden ship", "candle"],
        forbidden_elements=["modern car", "drone"],
        theme_keywords_en=["medieval", "17th century"],
        primary_subject="merchant",
    )


class FakeLLM:
    """Local LLM double.  Records calls and returns the configured response."""

    def __init__(self, responder):
        self.calls: list[dict] = []
        self.responder = responder
        self.call_count = 0

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        self.call_count += 1
        return self.responder(kwargs, self.call_count)


def _messages_text(call: dict) -> str:
    return "\n".join(str(message.get("content", "")) for message in call["messages"])


def _valid_responder(queries_by_id: dict[str, str]):
    def responder(_kwargs, _call_number):
        return {
            "queries": [
                {"fragment_id": fragment_id, "query": query}
                for fragment_id, query in queries_by_id.items()
            ]
        }

    return responder


# ── AC-P03-01: one query per subscene, with explicit ids ─────────


def test_valid_batch_returns_one_query_per_fragment_with_correct_ids():
    scenes = [
        _scene("0:0", "El mercader pesaba el oro.", query="legacy merchant gold"),
        _scene("0:1", "El arquero disparaba flechas.", query="legacy archer arrows"),
    ]
    fake = FakeLLM(_valid_responder({
        "0:0": "merchant weighing gold precision scale ancient marketplace",
        "0:1": "archer shooting arrows from stone wall medieval",
    }))
    stats = FragmentQueryStats()

    results = build_fragment_queries(
        scenes,
        narrative_context=_blocks("El mercader pesaba el oro. El arquero disparaba flechas."),
        theme_context=None,
        llm_call=fake,
        enabled=True,
        stats=stats,
    )

    assert [result.fragment_id for result in results] == ["0:0", "0:1"]
    assert all(result.source == SOURCE_LLM for result in results)
    assert results[0].query.startswith("merchant weighing")
    assert results[1].query.startswith("archer shooting")
    assert stats.llm_queries == 2
    assert stats.llm_calls == 1
    assert stats.errors == 0


# ── AC-P03-02: distinct subjects/actions → distinct queries ──────


def test_distinct_fragments_do_not_collapse_into_one_query():
    scenes = [
        _scene("0:0", "El mercader pesaba el oro con una balanza."),
        _scene("0:1", "El arquero disparaba flechas desde la muralla."),
    ]
    fake = FakeLLM(_valid_responder({
        "0:0": "merchant weighing gold balance ancient market",
        "0:1": "archer shooting arrows stone wall medieval",
    }))
    results = build_fragment_queries(
        scenes, narrative_context=_blocks(" ".join(s["texto"] for s in scenes)),
        llm_call=fake, enabled=True,
    )
    assert results[0].query != results[1].query

    # Deterministic fallback also derives distinct queries from local text.
    def broken(_kwargs, _n):
        raise RuntimeError("LLM down")

    fallback = build_fragment_queries(
        scenes, narrative_context=None, llm_call=FakeLLM(broken),
        enabled=True, stats=FragmentQueryStats(),
    )
    assert fallback[0].source == SOURCE_DETERMINISTIC
    assert fallback[0].query != fallback[1].query
    assert fallback[0].query and fallback[1].query


# ── AC-P03-03: narrative window reaches the LLM ──────────────────


def test_prompt_contains_block_and_previous_next_window():
    scenes = [
        _scene("0:0", "Él cruzó el río."),
        _scene("0:1", "El mercader vendió la tela."),
        _scene("0:2", "La ciudad celebraba el pacto."),
    ]
    blocks = _blocks(
        "El mercader preparó su puesto. Él cruzó el río. "
        "El mercader vendió la tela. La ciudad celebraba el pacto."
    )
    fake = FakeLLM(_valid_responder({
        "0:0": "merchant crossing river wooden boat 17th century",
        "0:1": "merchant selling cloth market stall 17th century",
        "0:2": "town celebration public square 17th century",
    }))
    build_fragment_queries(
        scenes, narrative_context=blocks, llm_call=fake, enabled=True,
    )

    prompt = _messages_text(fake.calls[0])
    assert "El mercader preparó su puesto." in prompt
    assert "Él cruzó el río." in prompt
    assert "El mercader vendió la tela." in prompt
    assert "La ciudad celebraba el pacto." in prompt
    payload = json.loads(fake.calls[0]["messages"][1]["content"])
    fragment_one = next(
        item for item in payload["fragments"] if item["fragment_id"] == "0:1"
    )
    assert fragment_one["previous_narration"] == "Él cruzó el río."
    assert fragment_one["next_narration"] == "La ciudad celebraba el pacto."


# ── AC-P03-04: ThemeContext + explicit anachronism ban ───────────


def test_theme_context_and_restrictions_are_in_the_request():
    scenes = [_scene("0:0", "El mercader pesaba el oro.")]
    fake = FakeLLM(_valid_responder({
        "0:0": "merchant weighing gold scale 17th century wooden market",
    }))
    build_fragment_queries(
        scenes,
        narrative_context=_blocks("El mercader pesaba el oro."),
        theme_context=_theme(),
        llm_call=fake,
        enabled=True,
    )

    prompt = _messages_text(fake.calls[0])
    assert "17th century" in prompt
    assert "modern car" in prompt
    assert "drone" in prompt
    assert "anachronism" in prompt.lower()
    assert "forbidden_elements" in prompt


# ── AC-P03-05: pure query production (no scene/audio/script mutation) ──


def test_function_does_not_mutate_scenes_or_narrative_context():
    scenes = [
        _scene("0:0", "Primera frase.", query="legacy one"),
        _scene("0:1", "Segunda frase.", query="legacy two"),
    ]
    blocks = _blocks("Primera frase. Segunda frase.", queries=["legacy one"])
    scenes_before = copy.deepcopy(scenes)
    blocks_before = copy.deepcopy(blocks)

    fake = FakeLLM(_valid_responder({
        "0:0": "first concrete visual scene",
        "0:1": "second concrete visual scene",
    }))
    build_fragment_queries(
        scenes, narrative_context=blocks, llm_call=fake, enabled=True,
    )

    assert scenes == scenes_before
    assert blocks == blocks_before
    assert all("fragment_query" not in scene for scene in scenes)
    assert all("audio" not in key for result in build_fragment_queries(
        scenes, narrative_context=blocks, llm_call=fake, enabled=True,
    ).__iter__() for key in result.to_dict())


# ── AC-P03-06: fallbacks ────────────────────────────────────────


def test_llm_exception_falls_back_to_inherited_then_deterministic():
    def broken(_kwargs, _n):
        raise RuntimeError("synthetic LLM failure")

    scenes = [
        _scene("0:0", "El mercader pesaba el oro.", query="inherited merchant query"),
        _scene("0:1", "El arquero disparaba flechas."),
    ]
    stats = FragmentQueryStats()
    results = build_fragment_queries(
        scenes,
        narrative_context=_blocks("El mercader pesaba el oro. El arquero disparaba flechas."),
        llm_call=FakeLLM(broken),
        enabled=True,
        stats=stats,
    )

    assert results[0].source == SOURCE_INHERITED
    assert results[0].query == "inherited merchant query"
    assert results[1].source == SOURCE_DETERMINISTIC
    assert results[1].query.strip()
    assert stats.errors == 1
    assert stats.fallbacks == 2
    assert stats.inherited_fallbacks == 1
    assert stats.deterministic_fallbacks == 1


def test_disabled_flag_returns_exactly_the_inherited_block_query():
    scenes = [
        _scene("0:0", "Primera frase.", query="legacy query one"),
        _scene("0:1", "Segunda frase.", query="legacy query two"),
    ]

    def forbidden(**_kwargs):
        raise AssertionError("LLM must not be called when the flag is off")

    results = build_fragment_queries(
        scenes, narrative_context=None, llm_call=forbidden,  # enabled defaults to False
    )
    assert [result.query for result in results] == [
        "legacy query one", "legacy query two",
    ]
    assert all(result.source == SOURCE_INHERITED for result in results)

    # Block-level inheritance is used only when the scene has none.
    block_only = [_scene("0:0", "Primera frase.")]
    inherited_from_block = build_fragment_queries(
        block_only,
        narrative_context=_blocks("Primera frase.", queries=["block legacy query"]),
        llm_call=forbidden,
    )
    assert inherited_from_block[0].query == "block legacy query"


# ── AC-P03-06 + AC-P03-08: bad payloads / cardinality / ids ──────


@pytest.mark.parametrize(
    "bad_response",
    [
        "this is not json",
        {"queries": [{"fragment_id": "0:0", "query": "only first fragment"}]},
        {"queries": [
            {"fragment_id": "0:0", "query": "first valid query"},
            {"fragment_id": "wrong-id", "query": "second valid query"},
        ]},
        {"nope": []},
    ],
)
def test_invalid_batch_payload_degrades_whole_batch_and_logs_error(bad_response):
    scenes = [
        _scene("0:0", "Primera frase.", query="legacy one"),
        _scene("0:1", "Segunda frase."),
    ]
    stats = FragmentQueryStats()
    results = build_fragment_queries(
        scenes,
        narrative_context=_blocks("Primera frase. Segunda frase."),
        llm_call=FakeLLM(lambda _kwargs, _n: bad_response),
        enabled=True,
        stats=stats,
    )

    assert results[0].query == "legacy one"
    assert results[1].source == SOURCE_DETERMINISTIC
    assert results[1].query
    assert stats.errors >= 1
    assert stats.fallbacks == 2
    assert stats.errors_detail


# ── AC-P03-07: format / length / language validation ────────────


def test_invalid_llm_queries_are_discarded_and_fall_back():
    long_query = (
        "ancient historical merchant weighing gold with a precision balance "
        "inside a busy stone marketplace at golden hour cinematic wide shot"
    )
    assert len(long_query) > DEFAULT_MAX_QUERY_CHARS
    scenes = [
        _scene("0:0", "Primera frase."),
        _scene("0:1", "Segunda frase."),
        _scene("0:2", "Tercera frase."),
    ]
    fake = FakeLLM(_valid_responder({
        "0:0": long_query,
        "0:1": "merchant weighing\n gold scale",
        "0:2": "arqueólogo excavando tumba antigua",
    }))
    stats = FragmentQueryStats()
    results = build_fragment_queries(
        scenes,
        narrative_context=_blocks("Primera frase. Segunda frase. Tercera frase."),
        llm_call=fake,
        enabled=True,
        stats=stats,
    )

    assert all(result.source == SOURCE_DETERMINISTIC for result in results)
    assert all(result.query.strip() for result in results)
    assert stats.invalid_queries == 3
    assert stats.llm_queries == 0
    assert stats.errors == 3


def test_validate_fragment_query_rejects_expected_shapes():
    assert validate_fragment_query("merchant weighing gold scale") is None
    assert validate_fragment_query("") == "empty"
    assert validate_fragment_query("two\nlines") == "multiline"
    assert validate_fragment_query("one; two") == "invalid_separator"
    assert validate_fragment_query("a" * (DEFAULT_MAX_QUERY_CHARS + 1)) == "too_long"
    assert validate_fragment_query("arqueólogo excavando tumba") == "not_english"
    assert validate_fragment_query(
        "modern car driving through city", theme_context=_theme(),
    ).startswith("forbidden_element")
    assert validate_fragment_query(
        "city skyline modern building", theme_context=_theme(),
    ) == "anachronism"


# ── AC-P03-08: structured counters and reported usage ───────────


def test_counters_and_reported_usage_are_recorded():
    scenes = [
        _scene("0:0", "Primera frase."),
        _scene("0:1", "Segunda frase."),
    ]

    def responder(_kwargs, call_number):
        if call_number == 1:
            return {
                "queries": [{
                    "fragment_id": "0:0",
                    "query": "merchant weighing gold scale",
                }],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            }
        raise RuntimeError("second batch failed")

    stats = FragmentQueryStats()
    results = build_fragment_queries(
        scenes,
        narrative_context=_blocks("Primera frase. Segunda frase."),
        llm_call=FakeLLM(responder),
        enabled=True,
        batch_size=1,
        stats=stats,
    )

    assert results[0].source == SOURCE_LLM
    assert results[1].source == SOURCE_DETERMINISTIC
    assert stats.batches == 2
    assert stats.llm_calls == 2
    assert stats.errors == 1
    assert stats.fallbacks == 1
    assert stats.llm_queries == 1
    assert stats.usage == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    assert stats.to_dict()["usage"] == stats.usage


def test_usage_is_unknown_when_client_does_not_report_it():
    scenes = [_scene("0:0", "Primera frase.")]
    fake = FakeLLM(_valid_responder({"0:0": "first concrete visual scene"}))
    stats = FragmentQueryStats()
    build_fragment_queries(
        scenes, narrative_context=None, llm_call=fake, enabled=True, stats=stats,
    )
    assert stats.usage == "unknown"


# ── AC-P03-09: shorts remain isolated ──────────────────────────


def test_shorts_query_builder_is_not_wired_to_the_new_module(monkeypatch):
    import pipeline.shorts_media as shorts_media

    source = inspect.getsource(shorts_media)
    assert "fragment_queries" not in source
    assert "fragment_query_benchmark" not in source
    assert "longform_visual" not in source

    def forbidden(*_args, **_kwargs):
        raise AssertionError("shorts must not call the long-form fragment module")

    monkeypatch.setattr(
        "pipeline.longform_visual.fragment_queries.build_fragment_queries",
        forbidden,
    )
    query = shorts_media._build_portrait_query(
        "archaeologist excavating ancient tomb",
        theme_keywords=["ancient"],
        max_len=100,
        scene_text="archaeologist excavating",
    )
    assert query
    assert "\n" not in query
    assert len(query) <= 100


# ── Integration note: module is opt-in by default ──────────────


def test_default_call_is_disabled_and_never_uses_llm():
    scenes = [_scene("0:0", "Primera frase.", query="legacy")]
    fake = FakeLLM(lambda _kwargs, _n: pytest.fail("LLM must not be called"))
    results = build_fragment_queries(scenes, llm_call=fake)
    assert results[0].query == "legacy"
    assert fake.call_count == 0


# ── Long-form orchestrator wiring (P02 snapshot is the opt-in) ──


class _FakeEditor:
    def _get_voice_duration(self, _path):
        return None

    def _compute_block_ranges(self, *_args, **_kwargs):
        return [{"legacy": True}]


class _FakeScriptGen:
    def __init__(self):
        self.calls = 0

    def _call_with_failover(self, phase, thinking, **kwargs):
        assert phase == "fragment_queries"
        assert thinking is False
        assert kwargs["messages"]
        self.calls += 1
        return {
            "queries": [{
                "fragment_id": "0:0",
                "query": "merchant weighing gold scale 17th century",
            }]
        }


def _visual_config() -> dict:
    return {
        "SCENE_DURATION_MIN": 2.0,
        "SCENE_DURATION_MAX": 20.0,
        "IMAGE_SCENE_DURATION_MIN": 2.0,
        "IMAGE_SCENE_DURATION_MAX": 20.0,
        "VIDEO_SCENE_DURATION_MIN": 2.0,
        "VIDEO_SCENE_DURATION_MAX": 20.0,
        "SCENE_SYNC_TOLERANCE_SEC": 0.15,
    }


def _words(text: str):
    records = []
    cursor = 0.0
    for token in text.split():
        records.append({"word": token, "start": cursor, "end": cursor + 1.0})
        cursor += 1.0
    return records


def test_orchestrator_attaches_fragment_query_without_touching_legacy_query():
    config = _visual_config()
    snapshot = build_visual_snapshot(
        config,
        job_id="p03-1-test",
        env={},
        media_strategy={"longform_visual_optin": True},
    )
    blocks = [{
        "asset_idx": 0,
        "block_idx": 0,
        "tipo": "desarrollo",
        "media_tipo": "imagen",
        "texto": "El mercader pesaba el oro con una balanza.",
        "search_query_en": "legacy merchant query",
    }]
    words = _words(blocks[0]["texto"])
    script_gen = _FakeScriptGen()

    orch = object.__new__(PipelineOrchestrator)
    orch.canal = "p03-1-test"
    orch.config = config
    orch._visual_snapshot = snapshot
    orch._video_editor = _FakeEditor()
    orch._script_gen = script_gen
    orch._theme_context = _theme()

    ranges = orch._compute_scene_ranges_for_media(
        blocks, words, {"timestamps": words},
    )

    assert ranges and ranges[0]["semantic_fragment"] is True
    assert ranges[0]["search_query_en"] == "legacy merchant query"
    assert ranges[0]["fragment_query"] == (
        "merchant weighing gold scale 17th century"
    )
    assert ranges[0]["fragment_query_source"] == SOURCE_LLM
    assert script_gen.calls == 1
    assert orch._last_fragment_query_stats["llm_queries"] == 1


def test_orchestrator_skips_fragment_queries_when_snapshot_is_disabled():
    config = _visual_config()
    blocks = [{
        "asset_idx": 0,
        "block_idx": 0,
        "tipo": "desarrollo",
        "media_tipo": "imagen",
        "texto": "El mercader pesaba el oro con una balanza.",
        "search_query_en": "legacy merchant query",
    }]
    words = _words(blocks[0]["texto"])
    script_gen = _FakeScriptGen()

    orch = object.__new__(PipelineOrchestrator)
    orch.canal = "p03-1-test"
    orch.config = config
    orch._visual_snapshot = None
    orch._video_editor = _FakeEditor()
    orch._script_gen = script_gen
    orch._theme_context = _theme()

    ranges = orch._compute_scene_ranges_for_media(
        blocks, words, {"timestamps": words},
    )

    assert ranges == [{"legacy": True}]
    assert script_gen.calls == 0


# ── P03.2: fragment_query → long-form visual query pool ─────────


def _longform_fetcher(snapshot_enabled: bool = True):
    from pipeline.media_fetcher import MediaFetcher

    fetcher = object.__new__(MediaFetcher)
    fetcher._media_strategy = {"era_anchor_enabled": True}
    fetcher._visual_snapshot = (
        SimpleNamespace(enabled=True) if snapshot_enabled else None
    )
    fetcher._config = {}
    fetcher._current_scenes = []
    fetcher._theme_context = None
    return fetcher


def _pool_scene(**overrides) -> dict:
    scene = {
        "search_query_en": "legacy merchant gold",
        "texto": "The merchant weighs gold with a scale.",
        "tipo": "desarrollo",
    }
    scene.update(overrides)
    return scene


def test_p03_2_pool_prioritizes_valid_fragment_query():
    fetcher = _longform_fetcher(True)
    scene = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
    )

    pool = fetcher._build_query_pool(scene, None)

    assert pool
    assert pool[0] == "merchant weighing gold scale"
    # The legacy inherited query remains available as a fallback variant.
    assert any("legacy" in query for query in pool)
    # Existing traceability is preserved and nothing is mutated.
    assert scene["fragment_query"] == "merchant weighing gold scale"
    assert scene["fragment_query_source"] == SOURCE_LLM
    assert scene["search_query_en"] == "legacy merchant gold"


def test_p03_2_exact_dedupe_keeps_first_occurrence_and_case():
    from pipeline.media_fetcher import MediaFetcher

    deduped = MediaFetcher._dedupe_exact_queries([
        "  sailors   navigating storm ",
        "sailors navigating storm",
        "Sailors navigating storm",
        "sailors navigating storm",
        "",
    ])

    assert deduped == [
        "sailors navigating storm",
        "Sailors navigating storm",
    ]


def test_p03_2_pool_dedupes_fragment_query_against_legacy_variants():
    fetcher = _longform_fetcher(True)
    legacy_scene = _pool_scene()
    legacy_pool = fetcher._build_query_pool(legacy_scene, None)
    assert len(legacy_pool) >= 2
    candidate = legacy_pool[1]

    scene = _pool_scene(
        fragment_query=candidate,
        fragment_query_source=SOURCE_LLM,
    )
    pool = fetcher._build_query_pool(scene, None)

    assert pool[0] == candidate
    assert pool.count(candidate) == 1


@pytest.mark.parametrize("source", [SOURCE_INHERITED, SOURCE_DETERMINISTIC])
def test_p03_2_fallback_sources_keep_legacy_pool(source):
    fetcher = _longform_fetcher(True)
    base = _pool_scene()
    legacy_pool = fetcher._build_query_pool(base, None)
    scene = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=source,
    )

    assert fetcher._build_query_pool(scene, None) == legacy_pool


def test_p03_2_missing_or_invalid_fragment_query_keeps_legacy_pool():
    fetcher = _longform_fetcher(True)
    base = _pool_scene()
    legacy_pool = fetcher._build_query_pool(base, None)

    assert fetcher._build_query_pool(base, None) == legacy_pool
    invalid = _pool_scene(
        fragment_query="consulta de escena en español",
        fragment_query_source=SOURCE_LLM,
    )
    assert fetcher._build_query_pool(invalid, None) == legacy_pool


def test_p03_2_flag_off_keeps_legacy_pool_byte_equivalent():
    fetcher = _longform_fetcher(False)
    base = _pool_scene()
    legacy_pool = fetcher._build_query_pool(base, None)
    scene = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
    )

    # Explicit P01.2 flag OFF (real MediaFetcher default).
    assert fetcher._build_query_pool(scene, None) == legacy_pool


def test_p03_2_pool_does_not_mutate_scene_or_traceability():
    fetcher = _longform_fetcher(True)
    scene = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
        fragment_id="0:1",
    )
    before = copy.deepcopy(scene)

    fetcher._build_query_pool(scene, None)

    assert scene == before
    assert scene["fragment_id"] == "0:1"


def test_p03_2_fetch_for_block_uses_fragment_query():
    from pipeline.media_fetcher import MediaFetcher

    fetcher = object.__new__(MediaFetcher)
    fetcher._media_strategy = {"era_anchor_enabled": False, "prefer_video": False}
    fetcher._visual_snapshot = SimpleNamespace(enabled=True)
    fetcher._theme_context = None
    fetcher.video_providers = []
    fetcher._ai_fallback_enabled = False

    captured: dict = {}

    def fake_build_search_query(query, **_kwargs):
        captured["query"] = query
        return query

    fetcher._build_search_query = fake_build_search_query
    fetcher._try_image_pixabay = lambda _query: {
        "path": "/tmp/fake.jpg",
        "type": "image",
        "duration": 1.0,
        "source": "fake",
    }
    block = {
        "search_query_en": "legacy query",
        "fragment_query": "merchant weighing gold scale",
        "fragment_query_source": SOURCE_LLM,
        "texto": "The merchant weighs gold with a scale.",
        "media_tipo": "imagen",
    }

    asset = fetcher.fetch_for_block(block)

    assert asset["source"] == "fake"
    assert captured["query"] == "merchant weighing gold scale"


def test_p03_2_shorts_query_pool_ignores_fragment_query():
    from pipeline.shorts_media import _build_query_pool as build_shorts_pool

    block = {
        "search_query_en": "archaeologist excavating ancient tomb",
        "texto": "Un arqueólogo excava una tumba antigua.",
        "tipo": "desarrollo1",
    }
    with_fragment = dict(
        block,
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
    )

    assert build_shorts_pool(with_fragment, theme_ctx=None) == build_shorts_pool(
        block, theme_ctx=None,
    )


# ── P03.3: deterministic selection among fragment-query candidates ──


def test_p03_3_collect_candidates_keeps_declared_order_and_sources():
    scene = _pool_scene(
        fragment_query_source=SOURCE_LLM,
        fragment_queries=[
            "consulta de escena en español",
            {"query": "merchant weighing gold scale", "fragment_query_source": SOURCE_INHERITED},
            {"query": "merchant weighing gold scale", "fragment_query_source": SOURCE_LLM},
            {"query": "archer shooting arrows medieval", "fragment_query_source": SOURCE_LLM},
        ],
    )

    candidates = collect_fragment_query_candidates(scene)

    assert [candidate.query for candidate in candidates] == [
        "consulta de escena en español",
        "merchant weighing gold scale",
        "merchant weighing gold scale",
        "archer shooting arrows medieval",
    ]
    assert [candidate.source for candidate in candidates] == [
        SOURCE_LLM, SOURCE_INHERITED, SOURCE_LLM, SOURCE_LLM,
    ]


def test_p03_3_selects_first_valid_llm_candidate_deterministically():
    scene = _pool_scene(
        fragment_query_source=SOURCE_LLM,
        fragment_queries=[
            "consulta de escena en español",
            {"query": "merchant weighing gold scale", "fragment_query_source": SOURCE_INHERITED},
            {"query": "merchant weighing gold scale", "fragment_query_source": SOURCE_LLM},
            {"query": "archer shooting arrows medieval", "fragment_query_source": SOURCE_LLM},
        ],
    )

    selected = select_fragment_query(scene, enabled=True)

    assert selected is not None
    assert selected.query == "merchant weighing gold scale"
    assert selected.source == SOURCE_LLM


def test_p03_3_single_fragment_query_keeps_p03_2_priority():
    scene = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
        fragment_queries=["archer shooting arrows medieval"],
    )

    selected = select_fragment_query(scene, enabled=True)

    assert selected is not None
    assert selected.query == "merchant weighing gold scale"


def test_p03_3_selection_gate_and_invalid_candidates_return_none():
    valid = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
    )
    assert select_fragment_query(valid, enabled=False) is None

    inherited_only = _pool_scene(
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_INHERITED,
    )
    assert select_fragment_query(inherited_only, enabled=True) is None

    invalid = _pool_scene(
        fragment_query="consulta de escena en español",
        fragment_query_source=SOURCE_LLM,
    )
    assert select_fragment_query(invalid, enabled=True) is None


def test_p03_3_media_fetcher_pool_uses_selected_candidate_list():
    fetcher = _longform_fetcher(True)
    scene = _pool_scene(
        search_query_en="legacy query",
        fragment_query_source=SOURCE_LLM,
        fragment_queries=[
            "consulta de escena en español",
            "merchant weighing gold scale",
            "archer shooting arrows medieval",
        ],
    )

    pool = fetcher._build_query_pool(scene, None)

    assert pool[0] == "merchant weighing gold scale"
    assert any("legacy" in query for query in pool)


# ── P03.3: opt-in provider/benchmark layer ──────────────────────


def _benchmark_scene() -> dict:
    return _pool_scene(
        search_query_en="legacy query",
        fragment_query="merchant weighing gold scale",
        fragment_query_source=SOURCE_LLM,
        fragment_id="0:1",
    )


def _score_candidate(candidate, _scene):
    ident = candidate.get("id")
    if ident == 3:
        return 0.5
    return 1.0


def test_p03_3_benchmark_is_off_by_default_and_makes_no_calls():
    calls: list[str] = []
    bench = benchmark_fragment_queries(
        [_benchmark_scene()],
        {"fake": lambda query, _scene: calls.append(query) or [{"id": 1}]},
        enabled=False,
    )

    assert calls == []
    assert bench.enabled is False
    assert bench.queries == 0
    assert bench.provider_calls == 0
    assert bench.results == []


def test_p03_3_benchmark_compares_queries_and_providers_deterministically():
    def alpha(query, _scene):
        if "merchant" in query:
            return [{"id": 1}, {"id": 2}]
        return [{"id": 3}]

    def beta(_query, _scene):
        return [{"id": 4}]

    bench = benchmark_fragment_queries(
        [_benchmark_scene()],
        {"alpha": alpha, "beta": beta},
        scorer=_score_candidate,
        enabled=True,
    )

    assert bench.enabled is True
    assert bench.queries == 2
    assert bench.provider_calls == 4
    assert bench.errors == 0
    assert bench.fallbacks == 0
    assert bench.best_query == "merchant weighing gold scale"
    assert bench.best_query_source == QUERY_SOURCE_LLM
    assert bench.best_provider == "beta"
    assert [row["source"] for row in bench.query_summaries] == [
        QUERY_SOURCE_LLM, QUERY_SOURCE_INHERITED,
    ]
    assert bench.query_summaries[0]["mean_score"] == pytest.approx(1.0)
    assert bench.query_summaries[1]["mean_score"] == pytest.approx(0.75)


def test_p03_3_benchmark_fallback_is_safe_on_provider_exception():
    def broken(_query, _scene):
        raise RuntimeError("provider down")

    bench = benchmark_fragment_queries(
        [_benchmark_scene()],
        {"broken": broken},
        enabled=True,
    )

    assert bench.provider_calls == 2
    assert bench.errors == 2
    assert bench.fallbacks == 2
    assert all(
        result.error for result in bench.results
        if result.provider == "broken"
    )
    assert any(
        result.fallback and result.provider == PROVIDER_FALLBACK
        for result in bench.results
    )


def test_p03_3_benchmark_fallback_is_safe_on_scorer_exception():
    def bad_scorer(_candidate, _scene):
        raise ValueError("bad scorer")

    bench = benchmark_fragment_queries(
        [_benchmark_scene()],
        {"fake": lambda _query, _scene: [{"id": 1}]},
        scorer=bad_scorer,
        enabled=True,
    )

    assert bench.errors == 2
    assert bench.fallbacks == 2
    assert bench.best_query == ""
    assert bench.best_provider == ""


def test_p03_3_benchmark_only_sends_valid_llm_queries_to_providers():
    scene = _pool_scene(
        search_query_en="legacy query",
        fragment_query="consulta de escena en español",
        fragment_query_source=SOURCE_LLM,
    )
    calls: list[str] = []
    bench = benchmark_fragment_queries(
        [scene],
        {"fake": lambda query, _scene: calls.append(query) or [{"id": 1}]},
        enabled=True,
    )

    assert calls == ["legacy query"]
    assert bench.queries == 1
    assert bench.best_query == "legacy query"
    assert bench.best_query_source == QUERY_SOURCE_INHERITED


def test_p03_3_benchmark_does_not_mutate_scene():
    scene = _benchmark_scene()
    before = copy.deepcopy(scene)

    benchmark_fragment_queries(
        [scene],
        {"fake": lambda _query, _scene: [{"id": 1}]},
        enabled=True,
    )

    assert scene == before


def test_p03_3_collect_benchmark_queries_returns_llm_then_inherited():
    queries = collect_benchmark_queries(
        _benchmark_scene(), enabled=True,
    )

    assert [query.source for query in queries] == [
        QUERY_SOURCE_LLM, QUERY_SOURCE_INHERITED,
    ]
    assert queries[0].query == "merchant weighing gold scale"
    assert queries[1].query == "legacy query"
    assert inherited_query_for_scene(_benchmark_scene()) == "legacy query"
