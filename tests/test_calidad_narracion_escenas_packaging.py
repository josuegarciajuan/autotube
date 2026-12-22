"""Tests de calidad dic 2026: narración, escenas y packaging.

Cubre los arreglos medidos en el diagnóstico:
  * etiquetado compacto del guion (nunca el título como query),
  * lint de muletillas/n-gramas,
  * prosodia combinada (rate canal + tono),
  * título completo (title_guard),
  * orden stock-antes-que-IA en long-form.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import narration_style_lint as lint  # noqa: E402
from pipeline import title_guard  # noqa: E402
from config.voice_resolver import resolve_prosody  # noqa: E402


# ── Etiquetado compacto ────────────────────────────────────────────

class _FakeGenerator:
    """Doble mínimo de ``ScriptGenerator`` para el etiquetado compacto."""

    from pipeline.script_generator import ScriptGenerator as _SG

    _normalized_words = _SG._normalized_words
    _sanitize_segmentos = staticmethod(_SG._sanitize_segmentos)
    _deterministic_block_fields = _SG._deterministic_block_fields
    _is_title_like_query = staticmethod(_SG._is_title_like_query)
    _merge_block_fields = _SG._merge_block_fields
    _norm_phase_id = _SG._norm_phase_id
    _parse_compact_enrichment = _SG._parse_compact_enrichment
    _phase_taxonomy = _SG._phase_taxonomy
    _TIPO_PHASE_FALLBACK = _SG._TIPO_PHASE_FALLBACK
    _ES_STOPWORDS = _SG._ES_STOPWORDS
    _enrich_single_retry = _SG._enrich_single_retry
    _spanish_content_words = classmethod(_SG._spanish_content_words.__func__)

    def __init__(self, theme=None, retries=0):
        self._theme_context = theme
        self.canal_config = SimpleNamespace(ENRICH_BLOCK_RETRIES=retries)

    def _retry_single_block_fields(self, block, index, total, content_item):
        pos = index / max(1, total)
        return self._deterministic_block_fields(
            block.get("texto", ""), pos, total, content_item,
        )


def _theme():
    from pipeline.theme_extractor import ThemeContext
    return ThemeContext(
        genre="arqueologia",
        era="siglo XIX",
        era_decade="1890s",
        primary_subject="ancient ruins",
        theme_keywords_en=["excavation", "stone"],
        mood="mysterious",
    )


def test_deterministic_fields_never_use_the_title_as_query():
    gen = _FakeGenerator(theme=_theme())
    content_item = {"title": "El misterio del kayak vacío de Santa Cruz"}
    fields = gen._deterministic_block_fields(
        "El kayak apareció vacío frente a la costa.", 0.5, 10, content_item,
    )
    assert fields["query_source"] == "deterministic"
    q = fields["search_query_en"].lower()
    assert "kayak" not in q  # el título no se usa como query
    assert q.isascii()
    assert fields["tono"]


def test_merge_block_fields_replaces_title_like_query():
    gen = _FakeGenerator(theme=_theme())
    content_item = {"title": "El misterio del kayak vacío de Santa Cruz"}
    block = {"texto": "El kayak rojo apareció vacío."}
    merged = gen._merge_block_fields(
        block,
        {"search_query_en": "El misterio del kayak vacío de Santa Cruz",
         "tipo": "hook", "tono": "suspense"},
        content_item,
    )
    assert merged["query_source"] == "deterministic"
    assert "misterio" not in merged["search_query_en"].lower()
    assert merged["tono"] == "suspense"


def test_compact_parse_pairs_by_idx_and_accepts_partials():
    gen = _FakeGenerator(theme=_theme())
    batch = [
        {"texto": "Primer bloque con datos de 1890."},
        {"texto": "Segundo bloque distinto."},
        {"texto": "Tercer bloque sobre excavaciones."},
    ]
    data = {"bloques": [
        {"idx": 0, "tipo": "hook", "tono": "suspense",
         "search_query_en": "abandoned kayak shoreline", "media_tipo": "video"},
        {"idx": 2, "tipo": "cierre", "tono": "cierre",
         "search_query_en": "archaeological excavation stone", "media_tipo": "imagen"},
    ]}
    out = gen._parse_compact_enrichment(
        data, batch, "hook", 1, 1, {"title": "Kayak vacío"}, allow_retry=False,
    )
    assert len(out) == 3
    assert out[0]["tono"] == "suspense"
    assert out[1]["query_source"] == "deterministic"  # faltaba el idx 1
    assert out[2]["tipo"] == "cierre"
    assert out[2]["search_query_en"] == "archaeological excavation stone"


def test_compact_parse_returns_empty_when_no_blocks():
    gen = _FakeGenerator(theme=_theme())
    out = gen._parse_compact_enrichment(
        {"bloques": []}, [{"texto": "x"}], "hook", 1, 1, {}, allow_retry=False,
    )
    assert out == []


# ── Lint de estilo ─────────────────────────────────────────────────

def test_lint_flags_repeated_cliche_beyond_limit():
    bloques = [{"texto": "En los próximos minutos vas a descubrir la verdad."} for _ in range(4)]
    report = lint.lint_script(bloques)
    assert report["cliches"]
    assert set(report["blocks_flagged"]) >= {1, 2, 3}


def test_lint_detects_repeated_ngrams():
    frase = "la guardia costera suspendio la busqueda oficialmente"
    bloques = [{"texto": f"{frase} y algo mas {i}."} for i in range(4)]
    report = lint.lint_script(bloques)
    assert report["ngrams"]


def test_repair_rejects_rewrite_that_loses_numbers():
    original = "El 25 de julio de 2021 apareció el kayak rojo de Michael Chen."
    assert lint._rewrite_is_safe(
        original, "El kayak apareció sin nadie a bordo."
    ) is False
    assert lint._rewrite_is_safe(
        original, "El 25 de julio de 2021 emergió el kayak rojo de Michael Chen, vacío.",
    ) is True


def test_repair_blocks_keeps_original_when_llm_fails():
    bloques = [{"texto": "Recapitulemos: " + "palabra " * 20} for _ in range(3)]

    def boom(*_a, **_k):
        raise RuntimeError("LLM caído")

    out, report = lint.repair_blocks(bloques, boom, max_calls=2)
    assert report["kept_original"] >= 1
    assert out[0]["texto"] == bloques[0]["texto"]


# ── Prosodia ───────────────────────────────────────────────────────

def test_prosody_adds_tone_delta_to_channel_rate():
    cfg = SimpleNamespace(
        EXPRESSIVE_NARRATION=True,
        PROSODY_PROFILES={
            "neutro": {"rate": "+0%", "pitch": "+0Hz", "volume": "+0%",
                       "pause_after_ms": 200},
            "revelacion": {"rate": "+8%", "pitch": "+6Hz", "volume": "+3%",
                           "pause_after_ms": 300, "pause_before_ms": 800},
        },
        VOICE_RATE="-12%",
        VOICE_PITCH="+0Hz",
        PROSODY_RATE_MODE="add",
        PROSODY_RATE_MIN_PCT=-20,
        PROSODY_RATE_MAX_PCT=15,
        PROSODY_PITCH_MIN_HZ=-15,
        PROSODY_PITCH_MAX_HZ=15,
    )
    neutro = resolve_prosody(cfg, tono="neutro")
    assert neutro["rate"] == "-12%"
    revel = resolve_prosody(cfg, tono="revelacion")
    # -12 % (canal) + 8 % (tono) = -4 %, no un +8 % que ignora la base
    assert revel["rate"] == "-4%"
    assert revel["pitch"] == "+6Hz"
    assert revel["pause_before_ms"] == 800


def test_prosody_rate_is_clamped():
    cfg = SimpleNamespace(
        EXPRESSIVE_NARRATION=True,
        PROSODY_PROFILES={"revelacion": {"rate": "+40%", "pitch": "+40Hz"}},
        VOICE_RATE="+10%",
        VOICE_PITCH="+0Hz",
        PROSODY_RATE_MODE="add",
        PROSODY_RATE_MIN_PCT=-20,
        PROSODY_RATE_MAX_PCT=15,
        PROSODY_PITCH_MIN_HZ=-15,
        PROSODY_PITCH_MAX_HZ=15,
    )
    pros = resolve_prosody(cfg, tono="revelacion")
    assert pros["rate"] == "+15%"
    assert pros["pitch"] == "+15Hz"


# ── Título completo ────────────────────────────────────────────────

@pytest.mark.parametrize("malo", [
    # Nota: los antiguos casos «…las civilizaciones que borraron» y
    # «…Incidentes que te dejarán» se retiraron (dic 2026). La heurística
    # `dangling_relative_clause` no distingue una oración de relativo completa
    # de un corte y bloqueó contenido válido (ver test de aceptados). El corte
    # por caracteres lo evitan `too_long`, el truncado en frontera de palabra y
    # las reglas de conector/apertura que siguen cubiertas aquí.
    "Descubre las patologías insólitas que sorprendieron a la",
    "¿Quién maneja realmente tu cerebro? La verdad oculta tras tus",
    "El Cadáver Sin Nombre de Cornualles: 40 Años de un Misterio Sin",
])
def test_title_guard_rejects_truncated_titles(malo):
    assert title_guard.title_problem(malo) is not None
    assert title_guard.finalize_title(malo) is None


@pytest.mark.parametrize("bueno", [
    "Sacsayhuamán: 125 toneladas encajadas sin una sola grieta",
    "El accidente aéreo en los Andes que conmocionó al mundo",
    "Morris Goodman: del respirador a caminar sin explicación médica",
    # Regresión dic-2026: oraciones de relativo COMPLETAS que bloqueaban
    # long-forms y shorts en producción.
    "Premoniciones reales: 61 pasajeros que no volaron",
    "La voz de 1937 que nadie pudo haber grabado",
    "El barco que el hielo partió en dos y los seis que no volvieron",
    "El hielo los atrapó y uno tomó una decisión que los demás pagaron",
    "El diario del soldado que soñó la misma vida que él",
])
def test_title_guard_accepts_complete_titles(bueno):
    assert title_guard.title_problem(bueno) is None
    assert title_guard.finalize_title(bueno) == bueno


def test_finalize_title_prefers_previous_valid_title():
    malo = "La verdad oculta tras tus"
    previo = "Sacsayhuamán: 125 toneladas encajadas sin una sola grieta"
    assert title_guard.finalize_title(malo, previous=previo) == previo
    assert title_guard.guard_title_or_keep(malo, previo) == previo


# ── Orden de recursos (P04.2) ──────────────────────────────────────

def test_stock_image_goes_before_ai_image():
    from pipeline.media_fetcher import _prioritize_stock_before_ai
    tiers = ["stock_video", "ai_image", "stock_image", "pollo_ai", "placeholder"]
    assert _prioritize_stock_before_ai(tiers) == [
        "stock_video", "stock_image", "ai_image", "pollo_ai", "placeholder",
    ]
    assert _prioritize_stock_before_ai(["stock_image", "ai_image"]) == [
        "stock_image", "ai_image",
    ]


def test_longform_visual_optin_is_off_by_default():
    """Los defaults siguen apagados: el opt-in se activa por canal."""
    from config import defaults
    assert "longform_visual_optin" not in getattr(defaults, "MEDIA_STRATEGY", {})


def test_longform_channels_enable_the_new_visual_pipeline():
    from config.config_bridge import get_channel_config
    for slug in ("canal2", "canal3", "canal4", "canal5"):
        cfg = get_channel_config(slug)
        ms = getattr(cfg, "MEDIA_STRATEGY", {}) or {}
        assert ms.get("longform_visual_optin") is True, slug
        assert ms.get("longform_visual_stock_before_ai") is True, slug
        # P04.1 (joint video) requiere env + job id: no se activa por config.
        assert "P04_VIDEO_JOINT_EVAL" not in ms, slug
        # Escenas cortas de long-form: 2 s de suelo, 7 s de máximo flexible.
        assert cfg.LONGFORM_IMAGE_SCENE_DURATION_MIN == 2.0
        assert cfg.LONGFORM_IMAGE_SCENE_DURATION_MAX == 7.0


# ── Prosodia versionada (DB vieja) ─────────────────────────────────

def test_stale_prosody_profiles_in_db_are_replaced_by_defaults():
    """Una copia antigua en config_json no puede anular los perfiles nuevos."""
    from config import config_bridge as cb
    from config import defaults

    py_mod = cb._load_python_module("canal4")
    assert py_mod is not None
    stale = {
        "PROSODY_PROFILES": {
            "revelacion": {"rate": "+8%", "pitch": "+2Hz", "volume": "+3%",
                           "pause_after_ms": 250},
        },
    }
    merged = cb._merge_configs(py_mod, stale, cb._load_defaults_module())
    assert merged.PROSODY_PROFILES["revelacion"]["rate"] == "-4%"
    assert merged.PROSODY_PROFILES["revelacion"]["pause_before_ms"] == 800
    assert merged.PROSODY_PROFILES_VERSION == defaults.PROSODY_PROFILES_VERSION


def test_db_prosody_with_current_version_is_kept():
    from config import config_bridge as cb
    from config import defaults

    py_mod = cb._load_python_module("canal4")
    custom = {"rate": "+3%", "pitch": "+1Hz", "volume": "+0%",
              "pause_after_ms": 100, "pause_before_ms": 0}
    db = {
        "PROSODY_PROFILES": {"revelacion": custom},
        "PROSODY_PROFILES_VERSION": defaults.PROSODY_PROFILES_VERSION,
    }
    merged = cb._merge_configs(py_mod, db, cb._load_defaults_module())
    assert merged.PROSODY_PROFILES["revelacion"]["rate"] == "+3%"
