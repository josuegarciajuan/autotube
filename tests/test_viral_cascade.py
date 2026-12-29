"""Tests de la ruta viral: nicho antes del guion y cascada a ideas (dic-2026).

Incidentes cubiertos:
  * Un candidato viral fuera de nicho (p. ej. 'The Rise of the Roman Empire' en
    Anomalías Médicas) gastaba ~25 min de LLM escribiendo guion para acabar
    diferido por `_defer_if_off_niche`. Ahora se descarta ANTES del guion.
  * El fallback viral → original ignoraba el banco de ideas y no aplicaba
    ranking/guards/dedup/safety (llamaba directo a `script_gen.generate`).
    Ahora reutiliza la ruta original completa (ideas → original → demanda).
"""
from types import SimpleNamespace

import orchestrator


def _stub_semantic(decision="on_niche", fit=0.9, allowed=True, reason="test"):
    return lambda text: {
        "applied": True, "allowed": allowed, "decision": decision,
        "fit": fit, "pilar": None, "reason": reason,
    }


def _precheck_stub(monkeypatch, *, strict=False, participant=False,
                   semantic=None, flag=True):
    stub = SimpleNamespace(
        canal="canal5",
        config=SimpleNamespace(NICHE_GUARD_STRICT=strict, VIRAL_PRECHECK_NICHE=flag),
        _semantic_niche_eval=semantic or _stub_semantic(),
    )
    monkeypatch.setattr("config.growth_experiment.is_participant",
                        lambda slug: participant)
    return stub


def test_viral_precheck_token_off_niche(monkeypatch):
    monkeypatch.setattr("pipeline.niche_guard.is_on_niche", lambda t, c: False)
    stub = _precheck_stub(monkeypatch, strict=True)
    ok, why = orchestrator.PipelineOrchestrator._viral_candidate_niche_ok(
        stub, "The Rise of the Roman Empire", "ancient history")
    assert ok is False and why == "token_off_niche"


def test_viral_precheck_semantic_participant_rejects(monkeypatch):
    monkeypatch.setattr("pipeline.niche_guard.is_on_niche", lambda t, c: True)
    stub = _precheck_stub(
        monkeypatch, strict=True, participant=True,
        semantic=_stub_semantic(allowed=False, decision="off_niche", fit=0.05))
    ok, why = orchestrator.PipelineOrchestrator._viral_candidate_niche_ok(
        stub, "historia romana bajo el mar", "")
    assert ok is False and why.startswith("semantic_off_niche")


def test_viral_precheck_classifier_failure_does_not_block(monkeypatch):
    monkeypatch.setattr("pipeline.niche_guard.is_on_niche", lambda t, c: True)
    stub = _precheck_stub(
        monkeypatch, strict=True, participant=True,
        semantic=_stub_semantic(allowed=False, decision="", reason="clasificador_fallo"))
    ok, why = orchestrator.PipelineOrchestrator._viral_candidate_niche_ok(
        stub, "algo raro", "")
    assert ok is True and why == "classifier_failed"


def test_viral_precheck_disabled_flag(monkeypatch):
    monkeypatch.setattr("pipeline.niche_guard.is_on_niche", lambda t, c: False)
    stub = _precheck_stub(monkeypatch, strict=True, flag=False)
    ok, why = orchestrator.PipelineOrchestrator._viral_candidate_niche_ok(
        stub, "cualquier cosa", "")
    assert ok is True and why == "disabled"


def test_discard_viral_candidate_marks_used():
    calls = []

    class _Db:
        def mark_content_used(self, cid):
            calls.append(cid)

    stub = SimpleNamespace(canal="canal5", db=_Db())
    orchestrator.PipelineOrchestrator._discard_viral_candidate(
        stub, {"id": 54537, "title": "x", "viral_original_title": "y"}, "token_off_niche")
    assert calls == [54537]


def test_viral_cascade_reuses_original_route(monkeypatch):
    """`_viral_fallback_to_original` llama a phase_generate_script (ideas→orig)."""
    calls = {"pgs": 0}

    class _Db:
        def log_pipeline(self, *a, **k):
            pass

    def _pgs(self):
        calls["pgs"] += 1
        return {"id": 7, "titulo": "guion de idea"}

    stub = SimpleNamespace(
        canal="canal5", db=_Db(), config=SimpleNamespace(),
        source_mode="viral",
        _emit_progress=lambda *a, **k: None,
        phase_generate_script=lambda: _pgs(stub),
    )
    res = orchestrator.PipelineOrchestrator._viral_fallback_to_original(stub, 0.0)
    assert res == {"id": 7, "titulo": "guion de idea"}
    assert calls["pgs"] == 1
    assert stub.source_mode == "original"
    assert stub._viral_cascade_result is True
    assert stub._viral_cascade_used is False  # liberado en finally


def test_viral_cascade_no_recursion():
    stub = SimpleNamespace(
        canal="canal5", db=None, config=SimpleNamespace(),
        source_mode="viral", _viral_cascade_used=True,
    )
    assert orchestrator.PipelineOrchestrator._viral_fallback_to_original(stub, 0.0) is None


def test_viral_branch_post_defer_triggers_cascade(monkeypatch):
    """Guion viral fuera de nicho → cascada; devuelve el resultado de la cascada."""
    cascade = {"id": 9, "titulo": "de la cascada"}

    stub = SimpleNamespace(
        canal="canal5",
        source_mode="viral",
        _script_deferred=False,
        _seed_topics_from_demand=lambda: None,
        _apply_retention_directive=lambda: None,
        _phase_generate_script_viral=lambda start: {"id": 1, "titulo": "viral off-niche"},
        _defer_if_off_niche=lambda r: True,
        _viral_fallback_to_original=lambda start: cascade,
        _record_selection_provenance=lambda r, route: None,
        _viral_cascade_used=False,
    )
    out = orchestrator.PipelineOrchestrator.phase_generate_script(stub)
    assert out == cascade


def test_viral_branch_post_defer_cascade_fails_defers(monkeypatch):
    stub = SimpleNamespace(
        canal="canal5",
        source_mode="viral",
        _script_deferred=False,
        _seed_topics_from_demand=lambda: None,
        _apply_retention_directive=lambda: None,
        _phase_generate_script_viral=lambda start: {"id": 1, "titulo": "viral off-niche"},
        _defer_if_off_niche=lambda r: True,
        _viral_fallback_to_original=lambda start: None,
        _record_selection_provenance=lambda r, route: None,
        _viral_cascade_used=False,
    )
    assert orchestrator.PipelineOrchestrator.phase_generate_script(stub) is None
    assert stub._script_deferred is True


def test_viral_branch_cascade_result_returned_as_is(monkeypatch):
    """Si la cascada ya pasó por la ruta original no se re-aplica el guard."""
    res = {"id": 2, "titulo": "idea"}
    stub = SimpleNamespace(
        canal="canal5",
        source_mode="viral",
        _script_deferred=False,
        _seed_topics_from_demand=lambda: None,
        _apply_retention_directive=lambda: None,
        _phase_generate_script_viral=lambda start: res,
        _viral_cascade_result=True,
        _defer_if_off_niche=lambda r: (_ for _ in ()).throw(AssertionError("no debe re-evaluar")),
        _record_selection_provenance=lambda r, route: None,
    )
    assert orchestrator.PipelineOrchestrator.phase_generate_script(stub) is res


def test_record_script_route_counts_per_day():
    """F6: contador por día de la ruta/fuente del guion."""
    import json

    class _Db:
        def __init__(self):
            self.state = {}

        def get_system_state(self, k):
            return self.state.get(k)

        def set_system_state(self, k, v):
            self.state[k] = v

    stub = SimpleNamespace(canal="canal2", db=_Db(),
                           _ranking_day_key=lambda: "2026-12-29")
    orchestrator.PipelineOrchestrator._record_script_route(stub, "viral")
    orchestrator.PipelineOrchestrator._record_script_route(stub, "viral")
    orchestrator.PipelineOrchestrator._record_script_route(stub, "deferred:niche")
    data = json.loads(stub.db.state["script_route_2026-12-29"])
    assert data == {"viral": 2, "deferred:niche": 1}
