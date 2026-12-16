"""Tests de la ronda de packaging clickbait (dic 2026).

Cubren: contrato único del prompt (sin contradicciones ni texto invitado),
proveedor IA para escena clave, cuota mixta de rostros (~40 %), limpieza de
sufijos basura del título, barandillas de política y tope único de overlay.
"""
from __future__ import annotations

from types import SimpleNamespace

from pipeline.thumbnail_prompt import (
    MAX_PROMPT_CHARS,
    build_thumbnail_prompt,
    sanitize_concept,
    text_zone_for_layout,
    validate_prompt,
)
from pipeline.thumbnail_art_director import (
    ThumbnailArtDirector,
    build_recent_context,
    resolve_provider_plan,
)
from pipeline.thumbnail_face_policy import (
    decide_face_role,
    face_quota_allows,
    face_stats,
)
from pipeline.title_guard import clean_title, finalize_title, title_problem
from pipeline.content_safety import packaging_policy_reasons
from api.services.packaging_policy import validate_thumbnail_overlay


# ── Contrato del prompt ────────────────────────────────────────────

def test_prompt_respects_budget_and_contract():
    style = {
        "pollo_prompt_suffix": (
            "professional medical photography, DNA helix, moody, desaturated, "
            "dramatic shadows, cinematic depth of field, no text overlay"
        )
    }
    identity = {
        "light": "clean clinical bright light, vivid colors, high key",
        "palette_phrase": "cyan and crimson palette",
        "anomaly_marker": "bold red circle",
    }
    prompt = build_thumbnail_prompt(
        "a hospital corridor at night with a half-open door and glowing light",
        style,
        layout="negative_space_top",
        identity=identity,
        face_mode="no_face",
    )
    assert len(prompt) <= MAX_PROMPT_CHARS
    assert validate_prompt(prompt) == []
    low = prompt.lower()
    # no oscuro ni contradicción
    for term in ("moody", "desaturated", "dramatic shadows", "low key", "dark atmospheric"):
        assert term not in low
    # no invita a dibujar texto ni pide zona de texto fija
    assert "viral youtube thumbnail" not in low
    assert "lower third" not in low
    # un solo bloque negativo
    assert low.count("--no") == 1
    assert "no text" not in low or "text, letters" in low  # solo en negativos


def test_prompt_layout_decides_text_zone():
    top = build_thumbnail_prompt("x door", {}, layout="negative_space_top")
    assert "top third" in top.lower()
    assert "lower third" not in top.lower()
    other = build_thumbnail_prompt("x door", {}, layout="topic_hero")
    assert "clean low-detail area" in other.lower()
    assert text_zone_for_layout("split_diagonal") != text_zone_for_layout("topic_hero")


def test_prompt_sanitizes_unsafe_lexicon_and_text_invites():
    cleaned = sanitize_concept("viral YouTube thumbnail of a child and adolescent with text overlay")
    low = cleaned.lower()
    assert "child" not in low and "adolescent" not in low
    assert "text overlay" not in low and "viral youtube thumbnail" not in low
    assert validate_prompt(build_thumbnail_prompt("a child with blood", {})) == []


def test_validate_prompt_detects_contradictions():
    bad = "bright vivid photo, moody low key lighting. lower third for text. top third clean. --no x. --no y"
    issues = validate_prompt(bad)
    assert "contradictory_lighting" in issues
    assert "contradictory_text_zone" in issues
    assert "duplicated_negative" in issues
    assert validate_prompt("") == ["empty"]


# ── Proveedor: escena clave por IA, rostro real de stock ───────────

def test_scene_key_is_ai_for_object_event_person_without_face():
    for subject in ("object_artifact", "event", "person", "place", "concept", "medical"):
        plan = resolve_provider_plan(subject, "none")
        assert plan["main"] == "ai", subject
        assert plan["face"] == "none"


def test_protagonist_face_is_always_stock_main():
    plan = resolve_provider_plan("person", "protagonist")
    assert plan["main"] == "stock"
    assert plan["face"] == "stock"


def test_recent_context_includes_face_roles():
    ctx = build_recent_context([
        {"thumbnail_layout": "topic_hero", "thumbnail_face_role": "protagonist"},
        {"thumbnail_layout": "split_diagonal", "thumbnail_face_role": "none"},
    ])
    assert ctx["faces"] == ["protagonist", "none"]


# ── Cuota de rostros (~40 %) ───────────────────────────────────────

def test_face_quota_empty_starts_with_face():
    assert face_quota_allows([]) is True


def test_face_quota_reaches_target():
    roles: list[str] = []
    for _ in range(40):
        allow = face_quota_allows(roles, target_ratio=0.4, window=20, max_streak=2)
        roles.insert(0, "protagonist" if allow else "none")
    stats = face_stats(roles, window=40)
    assert 0.3 <= stats["ratio"] <= 0.5


def test_face_quota_respects_streak():
    assert face_quota_allows(["none", "none", "protagonist"]) is True
    assert face_quota_allows(["protagonist", "protagonist", "none"]) is False


def test_decide_face_role_by_subject_and_policy():
    assert decide_face_role("place", []) == "none"
    assert decide_face_role("person", []) == "protagonist"
    assert decide_face_role("medical", []) == "secondary"
    assert decide_face_role("person", [], allow_faces=False) == "none"


def test_art_director_person_only_keeps_non_person_without_face():
    art = ThumbnailArtDirector().plan(
        title="El síndrome de la mano ajena",
        raw_subject_type="medical",
        recent_face_roles=[],
        face_role_policy="person_only",
        layout_pool=["topic_hero"],
    )
    assert art.face_role == "none"


def test_art_director_quota_applies_for_person():
    art = ThumbnailArtDirector().plan(
        title="El caso de Phineas Gage y su cerebro",
        raw_subject_type="person",
        recent_face_roles=[],
        face_role_policy="quota",
        layout_pool=["topic_hero"],
    )
    assert art.face_role == "protagonist"
    assert art.provider_main == "stock"


# ── Títulos: limpieza de sufijos basura ────────────────────────────

def test_clean_title_removes_garbage_suffixes():
    assert clean_title("La famila que desapareció en el bosque | La Historia Perturbador") \
        == "La famila que desapareció en el bosque"
    assert clean_title("Suzane von Richthofen: la hija que CENSURÓ | Real para Siempre") \
        == "Suzane von Richthofen: la hija que CENSURÓ"
    assert clean_title("El caso del hombre sin rostro — El Misterio Pronóstico") \
        == "El caso del hombre sin rostro"
    assert clean_title("El experimento soviético (CASO REAL) (CASO REAL)") \
        == "El experimento soviético (CASO REAL)"


def test_finalize_title_repairs_instead_of_dropping():
    repaired = finalize_title("El experimento soviético más aterrador | La Historia Perturbador")
    assert repaired == "El experimento soviético más aterrador"
    assert title_problem(repaired) is None


def test_clean_title_keeps_legit_suffix():
    title = "El misterio de las 8 piernas cortadas en Estambul: un caso forense sin resolver"
    assert clean_title(title) == title


# ── Política y overlay ─────────────────────────────────────────────

def test_packaging_policy_blocks_claims_and_gore_not_niche():
    assert packaging_policy_reasons(title="Cura milagrosa para el cáncer") 
    assert "policy:violencia_grafica" in packaging_policy_reasons(
        title="El cuerpo desmembrado", overlay=""
    )
    assert packaging_policy_reasons(
        title="El síndrome raro que afecta a un niño y la medicina no explica",
        overlay="9 AÑOS | SU ESCONDITE",
    ) == []


def test_overlay_budget_uses_single_source():
    cfg = SimpleNamespace(THUMBNAIL_OVERLAY_BUDGETS={"l1": 14, "l2": 24, "badge": 10})
    assert validate_thumbnail_overlay("9 AÑOS | SU ESCONDITE", config=cfg).valid
    too_long = validate_thumbnail_overlay("ESTA LINEA ES DEMASIADO LARGA | OK", config=cfg)
    assert not too_long.valid and "length" in too_long.reasons
    # sin config mantiene el comportamiento legacy
    assert validate_thumbnail_overlay("9 AÑOS | SU ESCONDITE", 26).valid
