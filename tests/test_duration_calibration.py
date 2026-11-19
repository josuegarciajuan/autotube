"""Tests de calibración de duración (deriva del nov 2026).

1. ``edge-tts`` con ``EXPRESSIVE_NARRATION`` debe aplicar también el
   ``rate_base`` del canal (canal5 ``-12%``). Antes se ignoraba y se predecían
   161 wpm cuando el medido real era ~148 → guiones ~10% más largos.
2. Kokoro (rate numérico) NO debe aplicar el ajuste dos veces.
"""
from __future__ import annotations

from types import SimpleNamespace

from config.voice_timing import (
    _edge_rate_base,
    words_per_minute_real,
    words_for_duration,
)


def _cfg(**over):
    base = dict(
        EXPRESSIVE_NARRATION=True,
        # Perfiles reales de canal5 (config/canal5_config.py).
        PROSODY_PROFILES={
            "neutro": {"rate": "+0%"},
            "suspense": {"rate": "-18%"},
            "misterio": {"rate": "-14%"},
            "tension": {"rate": "-10%"},
            "revelacion": {"rate": "+8%"},
            "asombro": {"rate": "+4%"},
            "tristeza": {"rate": "-16%"},
            "esperanza": {"rate": "-4%"},
            "reflexion": {"rate": "-12%"},
            "enfasis": {"rate": "-6%"},
            "cierre": {"rate": "-8%"},
        },
        TTS_ENGINE="edgetts",
        VOICE_RATE="-12%",
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_edge_rate_base_reads_percent_for_edge_engine():
    assert _edge_rate_base(_cfg()) == -12.0
    assert _edge_rate_base(_cfg(TTS_ENGINE="kokoro", VOICE_RATE=0.8)) is None
    assert _edge_rate_base(_cfg(VOICE_RATE="+0%")) is None


def test_expressive_edge_channel_applies_rate_base():
    with_base = words_per_minute_real(_cfg())
    without_base = words_per_minute_real(_cfg(VOICE_RATE="+0%"))
    assert with_base < without_base
    # -12 % sobre el ritmo de los perfiles: ~148 wpm medidos en producción.
    assert 138 <= with_base <= 150
    assert 155 <= without_base <= 170


def test_kokoro_not_double_scaled():
    kokoro = _cfg(TTS_ENGINE="kokoro", VOICE_RATE=0.8)
    edge_neutral = _cfg(VOICE_RATE="+0%")
    assert words_per_minute_real(kokoro) == words_per_minute_real(edge_neutral)


def test_words_for_duration_uses_calibrated_wpm():
    # canal5: 17 min objetivo → ~2530 palabras (no las ~2870 anteriores).
    n = words_for_duration(_cfg(), 17)
    assert 2400 <= n <= 2600
