"""Fase 1 — cierres tónicos con tilde en el title guard.

Regresión: «Cada ruido pronuncia su nombre y nadie sabe por qué» se rechazaba
con ``dangling_connector`` porque ``normalize()`` quita la tilde y confunde el
interrogativo tónico ``qué`` con el conector átono ``que``. Lo mismo ocurría
con «cómo/cuándo/dónde/qué…» y con pretéritos como «cambió» (colisión con el
verbo apertura normalizado ``cambio``).

El arreglo debe (1) aceptar los cierres tónicos cuando forman una frase
completa y (2) mantener el rechazo de la forma átona y del resto de conectores
colgantes, de forma consistente entre ``title_tokens`` y ``title_guard``.
"""

from __future__ import annotations

import pytest

from pipeline.packaging_brief import (
    line_is_dangling,
    title_is_complete,
)
from pipeline.title_guard import finalize_title, title_problem
from pipeline.title_tokens import (
    has_dangling_tail,
    is_complete_title,
)


VALID_TONIC_TITLES = [
    # Caso real (short #2746, 40 ocurrencias recientes).
    "Cada ruido pronuncia su nombre y nadie sabe por qué",
    "Nadie entiende por qué",
    "Una historia que nadie sabe cómo",
    "El misterio de la puerta que nadie sabe cuándo",
    "El lugar exacto del que nadie sabe dónde",
    "¿Y ahora qué?",
    "El día que todo cambió",
    "La noche en que la ciudad despertó y todo cambió",
    "El hombre que soñó la misma vida que él",
    "Tú guardas el secreto y lo sabes tú",
    "Aquella voz que solo escuchaba ella y nadie más",
    "Lo que nadie recuerda y no lo sé",
    # Forma átona con tilde diacrítica legítima al cierre.
    # Otras palabras con tilde que colisionan con conectores átonos.
    "El deseo que nadie se atrevió a pedir y me dé",
    "El gran porqué",
]


@pytest.mark.parametrize("title", VALID_TONIC_TITLES)
def test_acento_tonico_se_acepta_en_ambos_modulos(title):
    assert has_dangling_tail(title) is False
    assert is_complete_title(title)[0] is True
    assert title_problem(title) is None
    assert title_is_complete(title) is True


INVALID_ATONIC_TITLES = [
    "Cada ruido pronuncia su nombre y nadie sabe que",
    "Cada ruido pronuncia su nombre y nadie sabe por que",
    "Caos en la ciudad por que",
    "El misterio que se quedó en",
    "El misterio que se quedó en el",
    "El misterio que se quedó con",
    "El secreto que nadie contó sin",
    "El pueblo donde nadie volvió desde",
    "La historia que el",
    "La historia que solo",
    "El día que todo cambia",
    "El plan que la NASA aún no logra",
    "La ciudad que se quedó tan",
    "No se sabe mas",
    "Eso no lo sabe el",
    "El fármaco que la OMS aún no",
    # «aún» final sigue tratándose como adverbio colgante (protección previa).
    "Lo que las civilizaciones antiguas esconden: enigmas que aún",
]


@pytest.mark.parametrize("title", INVALID_ATONIC_TITLES)
def test_forma_atona_sigue_rechazada_en_ambos_modulos(title):
    assert has_dangling_tail(title) is True or is_complete_title(title)[0] is False
    assert title_problem(title) is not None
    assert is_complete_title(title)[0] is False


def test_veredicto_coincide_entre_title_guard_y_title_tokens():
    """Para cada caso, title_guard (None) y is_complete_title deben coincidir."""
    for title in VALID_TONIC_TITLES + INVALID_ATONIC_TITLES:
        guard_ok = title_problem(title) is None
        tokens_ok = is_complete_title(title)[0]
        assert guard_ok == tokens_ok, (title, title_problem(title), is_complete_title(title))


def test_dangling_punctuation_y_apertura_siguen_rechazados():
    assert title_problem("La historia que terminó,", max_chars=200) == "dangling_punctuation"
    assert title_problem("La historia que terminó —", max_chars=200) == "dangling_punctuation"
    # Verbo apertura sin tilde sigue colgante.
    assert is_complete_title("El misterio que nadie logra") == (False, "aperture_verb")
    assert title_problem("El misterio que nadie logra", max_chars=200) == \
        "incomplete_title:aperture_verb"


def test_finalize_title_conserva_por_que():
    title = "Cada ruido pronuncia su nombre y nadie sabe por qué"
    assert finalize_title(title) == title


def test_packaging_brief_no_marca_por_que_como_colgante():
    assert title_is_complete("Cada ruido pronuncia su nombre y nadie sabe por qué") is True
    assert line_is_dangling("NO SABE POR QUÉ") is False
    assert title_is_complete("Cada ruido pronuncia su nombre y nadie sabe que") is False
