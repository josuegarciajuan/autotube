"""ASR unit locator must find a block even when its opening repeats.

Incident nov 2026 (video #3361): a correctly narrated 74-block script was
rejected because ``_locate_unit_ratio`` only scored the first three occurrences
of each seed. Documentary narration repeats short phrases ("la medicina
forense de..."), so the true block could sit behind three earlier look-alikes
and score 47% instead of 99%. Those false rejections stopped TTS, left the
upload queue without publishable material and broke the daily publication plan.
"""

from pipeline.narration_verify import compare_units, normalize_words


UNIT = (
    "la medicina forense de mil novecientos noventa y cuatro no podia hacer "
    "lo que hace hoy la secuenciacion masiva de adn disponible desde mediados "
    "de la decada de los dos mil"
)

# Four look-alike fragments *before* the real block: the old 3-occurrence cap
# never reached the real one.
NOISE = ("la medicina forense de mil novecientos noventa y cuatro " * 4)


def _words(text: str) -> list[str]:
    return normalize_words(text)


def test_repeated_phrase_before_real_block_is_located():
    heard = _words(NOISE + UNIT + " y cierro el caso con una reflexion final")
    report = compare_units([UNIT], heard)
    assert report["ok"] is True, report
    assert report["min_unit_ratio"] >= 0.9


def test_repeated_phrase_multiple_times_does_not_hide_omission():
    # The block is the noise itself: nothing else is spoken.
    heard = _words(NOISE)
    report = compare_units([UNIT], heard)
    assert report["ok"] is False, report
    assert report["bad_units"], report


def test_units_are_located_in_transcript_order():
    first = (
        "el expedicionario salio del campamento con dos trineos y seis perros "
        "hacia el norte para buscar el paso helado"
    )
    second = (
        "el expedicionario salio del campamento con dos trineos y seis perros "
        "hacia el norte sin provisiones suficientes para el regreso"
    )
    heard = _words(first + " " + second)
    report = compare_units([first, second], heard)
    assert report["ok"] is True, report


def test_missing_second_unit_is_detected():
    first = (
        "el expedicionario salio del campamento con dos trineos y seis perros "
        "hacia el norte para buscar el paso helado"
    )
    second = (
        "la tripulacion registro temperaturas de cuarenta grados bajo cero "
        "durante tres noches consecutivas sin poder encender el hornillo"
    )
    heard = _words(first)
    report = compare_units([first, second], heard)
    assert report["ok"] is False, report
    assert report["bad_units"], report


def test_short_units_are_still_ignored():
    report = compare_units(["si"], _words("no"))
    # Units with fewer than 5 words carry no reliable ratio; they are skipped
    # rather than failing the whole narration.
    assert report["ok"] is True, report
