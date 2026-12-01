"""Invariantes de configuración de los canales nuevos 2026 (canal6-canal9).

Cubre los valores que el estudio de mercado de dic-2026 dejó fijados y que, si
se rompen en silencio, producen fallos difíciles de diagnosticar:

* títulos que el filtro anti-clickbait rechaza (``title_tokens.BANNED_TOKENS``);
* paleta de palabras y duración incoherentes (el vídeo sale de su rango);
* ventanas de publicación inexistentes o mal formadas;
* hashtags de otro canal (confunde la marca y el clasificador de playlists);
* fuentes de contenido prohibidas (canal9 no puede copiar relatos);
* modo viral heredando los defaults globales (~90 % de vídeos espejo).
"""

from __future__ import annotations

import importlib

import pytest

from config.voice_timing import duration_for_words
from pipeline.title_tokens import BANNED_TOKENS, normalize

CHANNELS = ["canal6", "canal7", "canal8", "canal9"]

# Hashtags que solo puede usar su dueño.
OWNED_HASHTAGS = {
    "#SabíasQue": "canal7",
    "#DatosCuriosos": "canal7",
    "#InternetOculto": "canal8",
    "#UnMinutoDeLocura": "canal9",
    "#ViralOFalso": "canal6",
}

# Subs de relatos personales: su texto no se puede reutilizar en guiones.
PERSONAL_STORY_SUBS = {
    "nosleep", "TrueOffMyChest", "AmITheAsshole", "tifu",
}


def _cfg(slug: str):
    return importlib.import_module(f"config.{slug}_config")


@pytest.mark.parametrize("slug", CHANNELS)
def test_title_power_words_no_choca_con_banlist(slug):
    cfg = _cfg(slug)
    banned = []
    for word in cfg.TITLE_POWER_WORDS:
        norm = normalize(word)
        for token in BANNED_TOKENS:
            if token and token in norm:
                banned.append((word, token))
    assert not banned, f"{slug}: palabras que el filtro anti-clickbait rechaza: {banned}"


@pytest.mark.parametrize("slug", CHANNELS)
def test_title_formulas_sin_tokens_baneados(slug):
    """:func:`normalize` sobre la fórmula sin placeholders no debe contener un
    token prohibido (p. ej. 'increíble', 'maldit', 'que nadie te contó')."""
    import re

    cfg = _cfg(slug)
    offenders = []
    for formula in cfg.TITLE_FORMULAS:
        stripped = normalize(re.sub(r"\{[^}]*\}", " ", formula))
        for token in BANNED_TOKENS:
            if token and token in stripped:
                offenders.append((formula, token))
    assert not offenders, f"{slug}: fórmulas de título con clickbait: {offenders}"


@pytest.mark.parametrize("slug", CHANNELS)
def test_sin_intro_hablada(slug):
    """Una cabecera fija contradice ``SCRIPT_HOOK_RULE`` (gancho en la 1ª frase)."""
    cfg = _cfg(slug)
    assert not str(cfg.INTRO_VOICE_TEXT or "").strip(), (
        f"{slug}: INTRO_VOICE_TEXT debe estar vacío; el gancho va en el guion"
    )


@pytest.mark.parametrize("slug", CHANNELS)
def test_upload_windows_bien_formadas(slug):
    cfg = _cfg(slug)
    windows = getattr(cfg, "UPLOAD_WINDOWS", None)
    assert windows, f"{slug}: falta UPLOAD_WINDOWS"
    for window in windows:
        assert set(window) == {"start", "end"}, f"{slug}: ventana mal formada {window}"
        assert 0 <= window["start"] < window["end"] <= 24, f"{slug}: ventana fuera de rango {window}"


@pytest.mark.parametrize("slug", CHANNELS)
def test_palabras_coherentes_con_duracion(slug):
    """``PROD_SCRIPT_WORDS_*`` debe caer dentro del rango de duración (±15 %).

    La coherencia se calcula con la voz REAL del canal (``voice_timing``), no con
    una constante: un ``VOICE_RATE`` distinto cambia las palabras por minuto.
    """
    cfg = _cfg(slug)
    lo_min, hi_min = cfg.PROD_VIDEO_DURATION_MIN, cfg.PROD_VIDEO_DURATION_MAX
    lo_words = duration_for_words(cfg, cfg.PROD_SCRIPT_WORDS_MIN)
    hi_words = duration_for_words(cfg, cfg.PROD_SCRIPT_WORDS_MAX)
    assert lo_words >= lo_min * 0.85, (
        f"{slug}: PROD_SCRIPT_WORDS_MIN={cfg.PROD_SCRIPT_WORDS_MIN} da {lo_words} min "
        f"< {lo_min} min objetivo"
    )
    assert hi_words <= hi_min * 1.15, (
        f"{slug}: PROD_SCRIPT_WORDS_MAX={cfg.PROD_SCRIPT_WORDS_MAX} da {hi_words} min "
        f"> {hi_max} min objetivo"
    )


@pytest.mark.parametrize("slug", CHANNELS)
def test_content_pillars_suman_100(slug):
    cfg = _cfg(slug)
    assert sum(p["ratio"] for p in cfg.CONTENT_PILLARS) == 100


@pytest.mark.parametrize("slug", CHANNELS)
def test_hashtags_no_invaden_otro_canal(slug):
    cfg = _cfg(slug)
    tags = set(cfg.SEO_HASHTAGS) | set(cfg.SHORTS_HASHTAGS)
    for tag, owner in OWNED_HASHTAGS.items():
        if owner != slug:
            assert tag not in tags, f"{slug} usa {tag}, que pertenece a {owner}"


@pytest.mark.parametrize("slug", CHANNELS)
def test_limites_de_youtube_studio(slug):
    cfg = _cfg(slug)
    assert len(", ".join(cfg.CHANNEL_KEYWORDS)) <= 500, f"{slug}: keywords > 500 chars"
    assert len(cfg.CHANNEL_ABOUT_SECTION) <= 1000, f"{slug}: about > 1000 chars"


@pytest.mark.parametrize("slug", CHANNELS)
def test_modo_viral_no_hereda_el_default_agresivo(slug):
    """Los defaults globales (1 / 0.8) hacen ~90 % de vídeos espejo."""
    cfg = _cfg(slug)
    assert getattr(cfg, "VIRAL_PER_DAY", 1) == 0
    assert getattr(cfg, "VIRAL_DAY_BOOST_WEIGHT", 0.8) <= 0.3


def test_canal9_sin_relatos_ajenos_y_sin_modo_viral():
    cfg = _cfg("canal9")
    assert not (set(cfg.REDDIT_SUBREDDITS) & PERSONAL_STORY_SUBS), (
        "canal9 no puede copiar relatos personales de Reddit"
    )
    assert getattr(cfg, "VIRAL_ENABLED", True) is False, (
        "canal9 es shorts-first: youtube_viral.py solo descubre long-forms"
    )


@pytest.mark.parametrize("slug", CHANNELS)
def test_fuentes_de_metadatos_sin_inventar(slug):
    """Los canales que publican evidencia no pueden citar fuentes ficticias."""
    cfg = _cfg(slug)
    if slug in ("canal6", "canal7"):
        assert getattr(cfg, "FICTIONAL_SOURCES_IN_METADATA", True) is False


@pytest.mark.parametrize("slug", CHANNELS)
def test_rss_feeds_son_urls_http(slug):
    cfg = _cfg(slug)
    for url in getattr(cfg, "RSS_FEEDS", []):
        assert isinstance(url, str) and url.startswith("http"), f"{slug}: feed inválido {url}"
