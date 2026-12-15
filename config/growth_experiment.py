"""Growing experiment: "identidad + clusters" (alcance EXCLUSIVO canal2-5).

⚠️  ADVERTENCIA DE ALCANCE
    Este experimento aplica únicamente a ``canal2``, ``canal3``, ``canal4`` y
    ``canal5``. Los canales nuevos (canal6, canal7, canal8, canal9 y cualquier
    slug futuro) quedan EXCLUIDOS por defecto y deben seguir una estrategia
    independiente. La lista de participación es una lista CERRADA: nunca se
    decide participación con "todos los canales activos".

Este módulo es puramente declarativo. No importa dependencias pesadas, no lee
la base de datos y no modifica el pipeline. Su objetivo es que un consumidor
futuro (planificador, panel, informe) pueda preguntar ``is_participant`` /
``experiment_active`` y sea imposible aplicar el experimento a un canal ajeno
por accidente.

Despliegue seguro: ``EXPERIMENT_ENABLED`` está DESACTIVADO por defecto. Solo se
activa con la variable de entorno ``GROWTH_EXPERIMENT_ENABLED`` en
``{1,true,yes,on}``.
"""
from __future__ import annotations

import os
from types import MappingProxyType
from typing import Any

EXPERIMENT_ID = "growth-identidad-clusters-2026-12"

# Lista cerrada e intencionalmente inmutable. Añadir un canal aquí es un cambio
# de alcance explícito que debe revisarse en el spec del experimento. "Todos los
# canales activos" NUNCA se usa para decidir participación: un canal nuevo nace
# fuera del experimento por construcción.
EXPERIMENT_SLUGS: frozenset[str] = frozenset({"canal2", "canal3", "canal4", "canal5"})

# Kill-switch global (despliegue seguro: desactivado por defecto).
EXPERIMENT_ENABLED = os.getenv("GROWTH_EXPERIMENT_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# ---------------------------------------------------------------------------
# Diseño del experimento (constantes documentadas, sin lógica)
# ---------------------------------------------------------------------------
BASE_LONGFORM_PER_DAY = 2
BASE_SHORTS_PER_DAY = 3

# Volumen extra "ganado": nunca supera estos topes semanales y solo se concede
# si se cumplen todos los gates del formato.
MAX_BONUS_LONGFORM_PER_WEEK = 2
MAX_BONUS_SHORTS_PER_WEEK = 3
BONUS_MAX_PCT = 15  # techo de incremento de volumen sobre la base

# Mezcla editorial de temas (porcentajes; deben sumar 100).
EDITORIAL_MIX = MappingProxyType({"proven": 70, "adjacent": 20, "exploratory": 10})

SEMANTIC_COOLDOWN_DAYS = 45
SEMANTIC_COOLDOWN_MAX_DAYS = 60

CLUSTER_MIN_SHORTS = 2
CLUSTER_MAX_SHORTS = 3

# Gates para CONCEDER volumen extra. Todos son obligatorios por formato.
LONGFORM_BONUS_GATES = MappingProxyType(
    {
        "impressions_median_7d_min_delta_pct": 15,
        "views_median_7d_min_delta_pct": 15,
        # Suelo absoluto además del +15 % relativo (evita que una mediana de
        # 9 impresiones como la de canal2 dispare el gate). Prudente: no bloquea
        # el caso normal de canal3 (≈1332 impr / 45 vistas) ni canal5 (≈578 / 11).
        "impressions_median_7d_min_abs": 50,
        "views_median_7d_min_delta_abs": 2,
        "watch_hours_per_longform": "no_empeora",
        "ctr_pct_max_drop": 10,
        "retention_pct_max_drop": 10,
    }
)

SHORTS_BONUS_GATES = MappingProxyType(
    {
        "subs_per_1000_views": "no_empeora",
        "avg_view_duration": "estable_o_creciente",
        "impressions_median_7d_min_delta_pct": 15,
        "views_median_7d_min_delta_pct": 15,
        # Suelo absoluto (medianas de shorts pequeñas; no bloquea canal3/5).
        "impressions_median_7d_min_abs": 15,
        "views_median_7d_min_delta_abs": 15,
    }
)

# Revocación automática del volumen extra.
BONUS_REVOKE_RULE = MappingProxyType(
    {
        "kpi_principal_max_drop_pct": 15,
        "consecutive_windows": 2,
    }
)

# Intervenciones declarativas de S2–S3 (I-06..I-12 del registro).
# ``implementation``:
#   - "auto": automatizada por el pipeline/controlador;
#   - "activa": ya activa por mecanismos existentes (config/guardias);
#   - "manual": requiere procedimiento humano documentado (``procedure``).
# ``kill_switch``: variable de entorno o indicación de reversión (None si no aplica).
S2_S3_INTERVENTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "I-06",
        "phase": "S2_S3",
        "channel": "canal2",
        "variable": "Largos sembrados desde shorts ganadores (shorts_winner -> tema)",
        "metric": "Mediana de impresiones por largo a 7 días",
        "expected": "> suelo absoluto (50 impr. / +15 %)",
        "reversible": True,
        "implementation": "auto",
        "kill_switch": "GROWTH_INTERVENTION_I06_ENABLED",
        "note": "Siembra en topic_demand_candidates; el orquestador la lee y prioriza "
                "los temas shorts_winner; el guard semántico sigue filtrando.",
    },
    {
        "id": "I-07",
        "phase": "S2_S3",
        "channel": "canal3",
        "variable": "Packaging: título y miniatura como variable única",
        "metric": "CTR ponderado de largos",
        "expected": "+15 % relativo",
        "reversible": True,
        "implementation": "manual",
        "kill_switch": None,
        "procedure": "Semana a semana: fijar un único cambio de título/miniatura sobre "
                     "casos de núcleo, registrar fecha en la bitácora y medir CTR "
                     "ponderado de la cohorte 8–14 días en el tablero semanal.",
    },
    {
        "id": "I-08",
        "phase": "S2_S3",
        "channel": "canal4",
        "variable": "Casos reales específicos (persona + lugar + fecha + amenaza + consecuencia)",
        "metric": "Minutos por largo a 7 días",
        "expected": "Estabilizar y luego crecer",
        "reversible": True,
        "implementation": "manual",
        "kill_switch": None,
        "procedure": "Revisar semanalmente los guiones de canal4 y rechazar títulos "
                     "genéricos; exigir los cinco elementos en la sinopsis antes de "
                     "aprobar el lote.",
    },
    {
        "id": "I-09",
        "phase": "S2_S3",
        "channel": "canal4",
        "variable": "Duración alineada al objetivo del canal (10–18 min)",
        "metric": "Retención media",
        "expected": "+2 puntos porcentuales",
        "reversible": True,
        "implementation": "activa",
        "kill_switch": None,
        "note": "config/canal4_config.py: VIDEO_AVERAGE_DURATION_MIN=14 ± 4 "
                "(PROD_VIDEO_DURATION_MIN/MAX=10/18), alineado con la DB. "
                "Reversible revirtiendo esos valores.",
    },
    {
        "id": "I-10",
        "phase": "S2_S3",
        "channel": "canal5",
        "variable": "Afinidad médica estricta: guard semántico fail-closed + vetos + purga de planificación",
        "metric": "Proporción de piezas médicas de núcleo",
        "expected": "≥ 80 %",
        "reversible": True,
        "implementation": "activa",
        "kill_switch": "NICHE_SEMANTIC_GUARD_ENABLED",
        "note": "Guardia semántica + NICHE_BLOCKED_TOPICS + scripts/purge_off_niche_planned.py.",
    },
    {
        "id": "I-11",
        "phase": "S2_S3",
        "channel": "canal5",
        "variable": "Packaging de largos (título/miniatura) sobre casos de núcleo",
        "metric": "CTR ponderado de largos",
        "expected": "+15 % relativo",
        "reversible": True,
        "implementation": "manual",
        "kill_switch": None,
        "procedure": "Igual que I-07 sobre canal5: una variable por lote, casos de "
                     "núcleo médico, medir CTR ponderado de cohorte 8–14 días.",
    },
    {
        "id": "I-12",
        "phase": "S2_S3",
        "channel": "conjunto",
        "variable": "Cluster short -> largo (experiment_cluster_id en candidatos/largos sembrados)",
        "metric": "Vistas del largo atribuidas al cluster",
        "expected": "+20 % sobre largos sin cluster",
        "reversible": True,
        "implementation": "auto",
        "kill_switch": "GROWTH_INTERVENTION_I12_ENABLED",
        "note": "Asociación automática: cada tema sembrado desde un short lleva "
                "experiment_cluster_id='<slug>:short:<id>' y se propaga al largo. "
                "El empaquetado manual de 2–3 shorts + 1 largo sigue siendo operativo "
                "(ver procedimiento en 02-registro-intervenciones.md).",
        "procedure": "Para el bloque completo: elegir un tema sembrado, publicar 2–3 "
                     "shorts derivados y después el largo etiquetado con el mismo "
                     "experiment_cluster_id; comparar vistas del largo contra largos "
                     "sin cluster.",
    },
)


def intervention_enabled(entry_or_id: Any) -> bool:
    """Kill-switch por intervención (``GROWTH_INTERVENTION_Ixx_ENABLED``)."""
    entry = entry_or_id
    if not isinstance(entry_or_id, dict):
        entry = next((e for e in S2_S3_INTERVENTIONS if e.get("id") == entry_or_id), None)
    if not entry:
        return True
    env = entry.get("kill_switch")
    if not env or not str(env).startswith("GROWTH_INTERVENTION_"):
        return True
    raw = os.getenv(str(env))
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


def s2_s3_interventions() -> list[dict[str, Any]]:
    """Lista serializable del registro S2–S3 con su estado de kill-switch."""
    out = []
    for entry in S2_S3_INTERVENTIONS:
        item = _plain(dict(entry))
        item["enabled"] = intervention_enabled(entry)
        out.append(item)
    return out

# Gobernador de volumen: la cadencia base NUNCA baja; los slots extra no usados
# caducan (no se rellenan con temas débiles).
VOLUME_GOVERNOR = MappingProxyType(
    {
        "mode": "earned",
        "revocable": True,
        "base_untouched": True,
        "expire_unused_bonus": True,
        "note": (
            "La cadencia base (2 largos + 3 shorts/día) nunca se reduce. Los "
            "slots extra solo se conceden si se cumplen los gates y caducan si "
            "no se usan; nunca se rellenan con temas fuera de nicho."
        ),
    }
)

# Identidad editorial por canal participante.
EDITORIAL_IDENTITY: dict[str, dict[str, Any]] = {
    "canal2": {
        "name": "Sincronías",
        "promise": "Coincidencias y sincronicidad documentadas, contadas con rigor.",
        "pillars": [
            "coincidencias documentadas",
            "Jung y ciencia",
            "probabilidad y patrones",
            "historias conectadas",
        ],
        "off_niche": [
            "fútbol",
            "rescates",
            "medicina",
            "crimen sin coincidencia central",
        ],
        "primary_lever": "Sembrar largos desde shorts ganadores.",
    },
    "canal3": {
        "name": "Civilizaciones Olvidadas",
        "promise": "Arqueología y enigmas históricos con evidencia.",
        "pillars": [
            "ciudades recuperadas",
            "tecnología antigua",
            "textos sin descifrar",
            "civilizaciones antes del tiempo",
        ],
        "off_niche": [
            "IA y tecnología moderna",
            "historia general sin enigma",
            "ráfagas del mismo tema (p. ej. Anticitera repetida)",
        ],
        "primary_lever": "Packaging (CTR).",
    },
    "canal4": {
        "name": "Expediciones sin retorno",
        "promise": "Expediciones y desapariciones reales, con casos verificables.",
        "pillars": [
            "expediciones reales",
            "desapariciones",
            "supervivencia documentada",
            "decisiones límite",
        ],
        "off_niche": [
            'retos genéricos tipo "¿podrías sobrevivir?"',
            "crímenes sin expedición",
            "listas sin caso real",
        ],
        "primary_lever": "Historias reales específicas + duración alineada.",
    },
    "canal5": {
        "name": "Anomalías Médicas",
        "promise": "Enfermedades raras y giros diagnósticos, con rigor médico.",
        "pillars": [
            "síndromes raros",
            "errores y giros diagnósticos",
            "personas que desafiaron pronósticos",
            "descubrimientos médicos",
        ],
        "off_niche": [
            "crimen",
            "paranormal",
            "infraestructuras",
            "historia general",
        ],
        "primary_lever": "Afinidad médica estricta + packaging informativo de alto contraste.",
    },
}


# ---------------------------------------------------------------------------
# API de alcance
# ---------------------------------------------------------------------------
def _normalize(slug: str | None) -> str:
    return str(slug or "").strip().lower()


def is_participant(slug: str | None) -> bool:
    """``True`` solo para los 4 slugs del experimento (normalizados)."""
    return _normalize(slug) in EXPERIMENT_SLUGS


def participants() -> tuple[str, ...]:
    """Slugs participantes en orden determinista."""
    return tuple(sorted(EXPERIMENT_SLUGS))


def assert_participant(slug: str | None) -> str:
    """Devuelve el slug normalizado o lanza ``ValueError`` si no participa.

    Pensado para choke points futuros: falla en voz alta en vez de aplicar el
    experimento a un canal ajeno en silencio.
    """
    normalized = _normalize(slug)
    if normalized not in EXPERIMENT_SLUGS:
        raise ValueError(
            f"El experimento {EXPERIMENT_ID} es exclusivo de "
            f"{', '.join(participants())}; '{slug}' no participa. Los canales "
            "nuevos tienen estrategia independiente."
        )
    return normalized


def experiment_active(slug: str | None) -> bool:
    """El experimento solo está activo si el kill-switch está encendido Y el
    canal es participante. Por defecto el kill-switch está desactivado."""
    return EXPERIMENT_ENABLED and is_participant(slug)


def editorial_identity(slug: str | None) -> dict[str, Any] | None:
    """Identidad editorial del canal, o ``None`` si no participa.

    Nunca lanza excepción por un canal ajeno (canal6, test, etc.).
    """
    if not is_participant(slug):
        return None
    return EDITORIAL_IDENTITY[_normalize(slug)]


def _plain(value: Any) -> Any:
    """Convierte estructuras inmutables a tipos serializables con ``json``."""
    if isinstance(value, MappingProxyType) or isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, frozenset):
        return sorted(value)
    return value


def snapshot() -> dict[str, Any]:
    """Estado declarativo serializable (panel e informes futuros)."""
    return _plain(
        {
            "id": EXPERIMENT_ID,
            "enabled": EXPERIMENT_ENABLED,
            "slugs": EXPERIMENT_SLUGS,
            "base": {
                "longform_per_day": BASE_LONGFORM_PER_DAY,
                "shorts_per_day": BASE_SHORTS_PER_DAY,
            },
            "bonus": {
                "max_longform_per_week": MAX_BONUS_LONGFORM_PER_WEEK,
                "max_shorts_per_week": MAX_BONUS_SHORTS_PER_WEEK,
                "max_pct": BONUS_MAX_PCT,
            },
            "editorial_mix": EDITORIAL_MIX,
            "semantic_cooldown_days": SEMANTIC_COOLDOWN_DAYS,
            "semantic_cooldown_max_days": SEMANTIC_COOLDOWN_MAX_DAYS,
            "cluster": {
                "min_shorts": CLUSTER_MIN_SHORTS,
                "max_shorts": CLUSTER_MAX_SHORTS,
            },
            "gates": {
                "longform": LONGFORM_BONUS_GATES,
                "shorts": SHORTS_BONUS_GATES,
                "revoke": BONUS_REVOKE_RULE,
            },
            "governor": VOLUME_GOVERNOR,
            "editorial_identity": {
                slug: EDITORIAL_IDENTITY[slug] for slug in participants()
            },
            "s2_s3_interventions": s2_s3_interventions(),
        }
    )
