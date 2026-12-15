"""Tests de la guardia semántica de nicho (canal2-5, fail-closed).

No hay red ni LLM real: se monkeypatchea ``_call_classifier`` con un oráculo
determinista que reproduce los casos de deriva observados en producción.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest

import pipeline.niche_semantic as ns


class _TempDB:
    def __init__(self, path):
        self.path = str(path)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "semantic.db"
    conn = sqlite3.connect(path)
    conn.execute(ns._CREATE_CACHE_SQL)
    conn.commit()
    conn.close()
    return _TempDB(path)


def _oracle(slug: str, text: str, identity: dict) -> dict:
    low = (text or "").lower()
    # Deriva real observada en producción.
    if any(w in low for w in ("auschwitz", "vaticano", "judy smith", "hallazgos")):
        return {"decision": "off_niche", "fit": 0.05, "pilar": None, "reason": "fuera de nicho"}
    if "civilizaciones antiguas" in low:
        return {"decision": "off_niche", "fit": 0.1, "pilar": None, "reason": "no es expedición"}
    if "göbekli tepe" in low or "gobekli tepe" in low:
        return {"decision": "off_niche", "fit": 0.15, "pilar": None, "reason": "sin coincidencia central"}
    if "psicolog" in low:
        if slug == "canal5":
            return {"decision": "off_niche", "fit": 0.1, "pilar": None, "reason": "psicología genérica"}
        return {"decision": "stretch", "fit": 0.55, "pilar": "ciencia", "reason": "adyacente"}
    # Controles on-niche.
    if slug == "canal5" and any(w in low for w in ("síndrome", "sindrome", "enfermedad", "diagnóstico", "diagnostico")):
        return {"decision": "on_niche", "fit": 0.92, "pilar": "síndromes raros", "reason": "pilar médico"}
    if slug == "canal4" and any(w in low for w in ("expedición", "expedicion", "desaparición", "desaparicion", "franklin")):
        return {"decision": "on_niche", "fit": 0.9, "pilar": "expediciones reales", "reason": "caso real"}
    if slug == "canal3" and any(w in low for w in ("anticitera", "arqueolog", "civilización perdida")):
        return {"decision": "on_niche", "fit": 0.88, "pilar": "tecnología antigua", "reason": "pilar"}
    if slug == "canal2" and any(w in low for w in ("sincronicidad", "jung", "coincidencia")):
        return {"decision": "on_niche", "fit": 0.9, "pilar": "coincidencias documentadas", "reason": "pilar"}
    return {"decision": "stretch", "fit": 0.4, "pilar": None, "reason": "dudoso"}


@pytest.mark.parametrize(
    "slug,title",
    [
        ("canal5", "Auschwitz: lo que nadie te contó"),
        ("canal5", "¿Qué secretos guarda tu mente? psicología al límite"),
        ("canal5", "El Vaticano y sus archivos ocultos"),
        ("canal4", "Las civilizaciones antiguas que desaparecieron sin rastro"),
        ("canal2", "Göbekli Tepe: 11.600 años y un orden que nadie esperaba"),
    ],
)
def test_real_drift_titles_are_rejected(db, monkeypatch, slug, title):
    monkeypatch.setattr(ns, "_call_classifier", _oracle)
    ev = ns.evaluate_topic(db, slug, title)
    assert ev["applied"] is True
    assert ev["allowed"] is False
    assert ev["decision"] == "off_niche"


@pytest.mark.parametrize(
    "slug,title",
    [
        ("canal5", "El síndrome de Alicia: cuando el cerebro distorsiona"),
        ("canal5", "Insomnio familiar fatal: la enfermedad priónica"),
        ("canal4", "La expedición Franklin: 129 hombres sin rastro en el Ártico"),
        ("canal3", "Mecanismo de Anticitera: la máquina de la antigua Grecia"),
        ("canal2", "Sincronicidad: Carl Jung y las coincidencias significativas"),
    ],
)
def test_on_niche_controls_pass(db, monkeypatch, slug, title):
    monkeypatch.setattr(ns, "_call_classifier", _oracle)
    ev = ns.evaluate_topic(db, slug, title)
    assert ev["applied"] is True
    assert ev["allowed"] is True
    assert ev["decision"] in ("on_niche", "stretch")
    assert ev["pilar"]


def test_classifier_failure_is_fail_closed_for_participants(db, monkeypatch):
    monkeypatch.setattr(ns, "_call_classifier", lambda slug, text, ident: None)
    for slug in ("canal2", "canal3", "canal4", "canal5"):
        ev = ns.evaluate_topic(db, slug, "cualquier tema")
        assert ev["applied"] is True
        assert ev["allowed"] is False
        assert ev["decision"] == "off_niche"
        assert "clasificador" in ev["reason"]


def test_classifier_garbage_is_fail_closed(db, monkeypatch):
    monkeypatch.setattr(
        ns, "_call_classifier",
        lambda slug, text, ident: {"decision": "banana", "fit": "x"},
    )
    ev = ns.evaluate_topic(db, "canal5", "tema raro")
    assert ev["allowed"] is False


def test_non_participant_channel_is_unaffected(db, monkeypatch):
    calls = []

    def _boom(slug, text, ident):
        calls.append(slug)
        raise AssertionError("no debe llamar al clasificador para canal6")

    monkeypatch.setattr(ns, "_call_classifier", _boom)
    ev = ns.evaluate_topic(db, "canal6", "Auschwitz: lo que nadie te contó")
    assert ev["applied"] is False
    assert ev["allowed"] is True
    assert calls == []


def test_stretch_below_min_fit_rejected_and_above_allowed(db, monkeypatch):
    monkeypatch.setattr(
        ns, "_call_classifier",
        lambda slug, text, ident: {"decision": "stretch", "fit": 0.4, "pilar": "x", "reason": "r"},
    )
    ev = ns.evaluate_topic(db, "canal5", "tema adyacente flojo")
    assert ev["allowed"] is False
    assert ev["decision"] == "off_niche"

    monkeypatch.setattr(
        ns, "_call_classifier",
        lambda slug, text, ident: {"decision": "stretch", "fit": 0.6, "pilar": "x", "reason": "r"},
    )
    ev2 = ns.evaluate_topic(db, "canal5", "tema adyacente fuerte")
    assert ev2["allowed"] is True
    assert ev2["decision"] == "stretch"


def test_cache_is_idempotent(db, monkeypatch):
    calls = {"n": 0}

    def _classifier(slug, text, ident):
        calls["n"] += 1
        return {"decision": "on_niche", "fit": 0.9, "pilar": "síndromes raros", "reason": "ok"}

    monkeypatch.setattr(ns, "_call_classifier", _classifier)
    first = ns.evaluate_topic(db, "canal5", "  El Síndrome   de Alicia  ")
    second = ns.evaluate_topic(db, "canal5", "el síndrome de alicia")
    assert first["cached"] is False
    assert second["cached"] is True
    assert calls["n"] == 1
    assert first["decision"] == second["decision"] == "on_niche"


def test_kill_switch_disables_guard(db, monkeypatch):
    monkeypatch.setenv("NICHE_SEMANTIC_GUARD_ENABLED", "false")
    ev = ns.evaluate_topic(db, "canal5", "Auschwitz")
    assert ev["applied"] is False
    assert ev["allowed"] is True
