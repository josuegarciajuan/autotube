"""Regresión: candidatos de demanda descartados no se reofrecen.

Cubre el bucle reportado en canal2/canal3:
- un candidato de demanda rechazado por tema ya consumido (o seguridad/nicho)
  queda marcado en ``topic_demand_candidates`` con scope por canal;
- los fallbacks ``_demand_items_as_content`` / ``_shorts_winner_items`` y el
  seeding no reintroducen el candidato dentro del mismo intento ni en pasadas
  siguientes;
- un candidato nuevo válido sí sigue eligiéndose.
"""
from __future__ import annotations

from types import SimpleNamespace

from database.db_extended import ExtendedDatabase, migrate_v2


def _db(tmp_path):
    path = tmp_path / "demand.db"
    db = ExtendedDatabase(path)
    migrate_v2(str(path))
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO channels(id, slug, name, active) "
            "VALUES (1, 'canal2', 'Sincronías', 1)"
        )
        conn.execute(
            "INSERT INTO channels(id, slug, name, active) "
            "VALUES (2, 'canal3', 'Civilizaciones', 1)"
        )
        conn.commit()
    return db


def _orch(db, monkeypatch, fresh_candidates=None):
    import orchestrator
    from pipeline import topic_seeding

    monkeypatch.setattr(
        topic_seeding, "seed_channel",
        lambda *a, **k: [dict(c) for c in (fresh_candidates or [])],
    )
    monkeypatch.setattr(
        orchestrator.PipelineOrchestrator, "_semantic_niche_eval",
        lambda self, text: {"applied": False, "allowed": True},
    )
    orch = object.__new__(orchestrator.PipelineOrchestrator)
    orch.db = db
    orch.canal = "canal2"
    orch.config = SimpleNamespace(CANAL_NAME="canal2")
    orch._demand_candidates = []
    orch._demand_suppressed_queries = set()
    orch._last_demand_all_off_niche = False
    orch._niche_decision = ""
    return orch


def test_consumed_candidate_not_reoffered_and_new_one_selected(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.save_topic_demand_candidates(1, [
        {"query": "tema ya consumido", "source": "autocomplete", "demand_score": 0.95},
        {"query": "tema nuevo valido", "source": "autocomplete", "demand_score": 0.80},
    ])
    assert db.mark_topic_demand_used(1, "tema ya consumido") == 1

    # El autocompletado vuelve a sugerir el consumido: no debe resucitar.
    orch = _orch(db, monkeypatch, fresh_candidates=[
        {"query": "tema ya consumido", "source": "autocomplete", "demand_score": 0.95},
        {"query": "tema nuevo valido", "source": "autocomplete", "demand_score": 0.80},
    ])
    merged = orch._seed_topics_from_demand()
    assert [c["query"] for c in merged] == ["tema nuevo valido"]

    items = orch._demand_items_as_content(limit=10)
    assert [i["demand_query"] for i in items] == ["tema nuevo valido"]
    assert items[0]["source"] == "topic_demand"

    # Idempotencia del save: reinsertar no crea una fila 'new' para el consumido.
    assert db.save_topic_demand_candidates(1, [
        {"query": "tema ya consumido", "source": "autocomplete", "demand_score": 0.99},
    ]) == 0
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT query, status FROM topic_demand_candidates "
            "WHERE channel_id=1 AND query='tema ya consumido'"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "used"


def test_fallback_does_not_reintroduce_rejected_same_attempt(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.save_topic_demand_candidates(1, [
        {"query": "tema repetido", "source": "autocomplete", "demand_score": 0.95},
        {"query": "tema valido dos", "source": "autocomplete", "demand_score": 0.70},
    ])
    orch = _orch(db, monkeypatch, fresh_candidates=[
        {"query": "tema repetido", "source": "autocomplete", "demand_score": 0.95},
    ])
    orch._seed_topics_from_demand()
    first = orch._demand_items_as_content(limit=10)
    assert [i["demand_query"] for i in first] == ["tema repetido", "tema valido dos"]

    # Simula el rechazo por dedup en el bucle de selección: no tiene id de
    # raw_content pero sí demand_query.
    orch._discard_candidate(first[0], demand_status="used")
    with db._connect() as conn:
        row = conn.execute(
            "SELECT status FROM topic_demand_candidates "
            "WHERE channel_id=1 AND query='tema repetido'"
        ).fetchone()
    assert row["status"] == "used"

    # Fallback en la misma pasada: no duplica el rechazado.
    fallback = orch._demand_items_as_content(limit=10)
    assert [i["demand_query"] for i in fallback] == ["tema valido dos"]

    # Siguiente pasada (nuevo orquestador, seeding fresco): tampoco vuelve.
    orch2 = _orch(db, monkeypatch, fresh_candidates=[
        {"query": "tema repetido", "source": "autocomplete", "demand_score": 0.95},
        {"query": "tema valido dos", "source": "autocomplete", "demand_score": 0.70},
    ])
    merged2 = orch2._seed_topics_from_demand()
    assert [c["query"] for c in merged2] == ["tema valido dos"]


def test_rejected_by_semantic_niche_is_persisted_and_scoped_per_channel(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.save_topic_demand_candidates(1, [
        {"query": "tema fuera de nicho", "source": "autocomplete", "demand_score": 0.9},
    ])
    db.save_topic_demand_candidates(2, [
        {"query": "tema fuera de nicho", "source": "autocomplete", "demand_score": 0.9},
    ])
    orch = _orch(db, monkeypatch)
    import orchestrator

    def _eval(self, text):
        if "fuera de nicho" in str(text):
            return {"applied": True, "allowed": False, "reason": "off_niche", "fit": 0.0}
        return {"applied": False, "allowed": True}

    monkeypatch.setattr(orchestrator.PipelineOrchestrator, "_semantic_niche_eval", _eval)
    orch._seed_topics_from_demand()
    assert orch._demand_items_as_content(limit=10) == []
    with db._connect() as conn:
        s1 = conn.execute(
            "SELECT status FROM topic_demand_candidates "
            "WHERE channel_id=1 AND query='tema fuera de nicho'"
        ).fetchone()["status"]
        s2 = conn.execute(
            "SELECT status FROM topic_demand_candidates "
            "WHERE channel_id=2 AND query='tema fuera de nicho'"
        ).fetchone()["status"]
    assert s1 == "rejected"
    assert s2 == "new"  # scope por canal: no contamina otro canal

    # Un candidato nuevo válido sí se sigue ofreciendo.
    db.save_topic_demand_candidates(1, [
        {"query": "tema si valido", "source": "autocomplete", "demand_score": 0.6},
    ])
    monkeypatch.setattr(
        orchestrator.PipelineOrchestrator, "_semantic_niche_eval",
        lambda self, text: {"applied": False, "allowed": True},
    )
    orch2 = _orch(db, monkeypatch, fresh_candidates=[
        {"query": "tema fuera de nicho", "source": "autocomplete", "demand_score": 0.9},
        {"query": "tema si valido", "source": "autocomplete", "demand_score": 0.6},
    ])
    merged = orch2._seed_topics_from_demand()
    assert [c["query"] for c in merged] == ["tema si valido"]


def test_shorts_winner_fallback_skips_rejected(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.save_topic_demand_candidates(1, [
        {"query": "short tema repetido", "source": "shorts_winner", "demand_score": 0.9},
        {"query": "short tema valido", "source": "shorts_winner", "demand_score": 0.5},
    ])
    db.mark_topic_demand_rejected(1, "short tema repetido")
    orch = _orch(db, monkeypatch)
    orch._seed_topics_from_demand()
    items = orch._shorts_winner_items(limit=5)
    assert [i["demand_query"] for i in items] == ["short tema valido"]
