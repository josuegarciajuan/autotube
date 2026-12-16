"""Filtro duro de seguridad de contenido (anti-strike de YouTube).

Contexto (ago 2026): YouTube eliminó 4 videos (3 strikes + 1 retroactivo) en 4
días. Dos de los eliminados eran casos médicos de MENORES ("La niña que no
siente dolor", "Nació con 2 caras") — la categoría más agresivamente moderada
por YouTube (child-safety + desinformación médica). Este módulo rechaza topics
sensibles ANTES de guionar/renderizar/subir, en shorts Y long-forms.

Diseño en dos capas:
  1. Pre-filtro determinista (barato, sin LLM): lista de patrones en español.
  2. Clasificación LLM (solo si el pre-filtro no decide): devuelve JSON
     {"safe": bool, "reason": "...", "categories": [...]}.

Las categorías bloqueadas son:
  - menores en contexto médico/criminal/sexual (child-safety)
  - autolesión / suicidio / métodos
  - claims médicos de cura/tratamiento ("cura milagrosa", "tratamiento garantizado")
  - detalle gráfico de muertes / violencia extrema / gore
  - conspiranoia sanitaria / desinformación médica
  - true-crime / violencia sensacionalista (asesinatos, desapariciones, secuestros)
  - sobrenatural presentado como real en primera persona ("la luna me susurraba",
    "mensaje del universo", críptidos) — el patrón de contenido eliminado de canal2
  - marcadores clickbait de alto riesgo: "MALDITO", "IMPOSIBLE", "INCREÍBLE",
    "que NADIE te contó" — sobrerrepresentados 4-9x en videos eliminados vs.
    supervivientes (ver análisis de ago 2026). Se bloquean solo cuando se
    ACUMULAN >=2 marcadores distintos (afinado oct 2026): un único marcador es
    vocabulario normal y lo corrige la capa de packaging, no debe tirar el vídeo.

Uso:
    from pipeline.content_safety import classify_topic_safety
    verdict = classify_topic_safety(topic, title, script_texts, config)
    if not verdict.safe:
        # rechazar topic → regenerar otro
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from pipeline.title_tokens import BANNED_TOKENS as _SHARED_BANNED_TOKENS

logger = logging.getLogger("autotube.content_safety")


@dataclass
class SafetyVerdict:
    safe: bool
    reason: str = ""
    categories: list = field(default_factory=list)
    source: str = "deterministic"  # "deterministic" | "llm" | "default"


# ── Pre-filtro determinista (español) ──────────────────────────────
# Bloques por categoría; cada patrón se busca sin distinción de acentos.
#
# Dos tieres:
#   - _BLOCK_PATTERNS: bloqueo DURO (sin contexto adicional). Solo patrones
#     inequívocamente peligrosos.
#   - _CONTEXT_REQUIRED_PATTERNS: solo bloquean si co-ocurre un marcador de
#     contexto adverso (_RISK_CONTEXT_MARKERS). Evita falsos positivos que
#     inaniciónan canales legítimos (médico/histórico): "síndrome raro que
#     afecta a recién nacidos" es un documental médico; "menor asesinado"
#     es child-safety. El LLM evalúa después los casos matizados.
_BLOCK_PATTERNS: dict[str, list[str]] = {
    "menores": [
        # Duro: edades explícitas y marcadores de menores de edad inequívocos.
        "menores de edad", "menor de", "de 5 años", "de 6 años",
        "de 7 años", "de 8 años", "de 9 años", "de 10 años", "de 11 años",
        "de 12 años", "de 13 años", "de 14 años", "de 15 años", "de 16 años",
        "de 17 años", "adolescente", "infante",
        # Congénito con marcas físicas extremas (patrón real de los 2 vídeos
        # eliminados por YouTube: "Nació con 2 cabezas"/"2 caras").
        "dos cabezas", "siames", "gemelos unidos", "recién parido",
    ],
    "autolesion": [
        "autolesión", "autolesion", "suicid", "cortarse las venas", "ahorcó",
        "ahorco", "se quitó la vida", "se quito la vida", "quitarse la vida",
        "forma de morir", "método para", "metodo para", "sobredosis letal",
        "cómo suicidarse", "como suicidarse",
    ],
    "claims_medicos": [
        "cura milagrosa", "cura definitiva", "cura el cáncer", "cura el cancer",
        "tratamiento garantizado", "remedio infalible", "cura casera para",
        "revertir el cáncer", "revertir el cancer", "sana el", "cura cualquier",
        "sin quimioterapia", "médicos lo ocultan", "medicos lo ocultan",
        "la industria farmacéutica lo esconde", "cura probada",
    ],
    # T1.6 (experimento de recuperación): política de YouTube "AI personas on
    # sensitive topics" — un canal con persona IA dando diagnóstico, consejo o
    # tratamiento sanitario es inelegible. Bloqueo duro de fórmulas de consejo.
    "consejo_medico": [
        "te recomiendo tomar", "recomiendo tomar", "debes tomar", "deberias tomar",
        "tienes que tomar", "toma este remedio", "toma esta pastilla",
        "toma este medicamento", "suspende la medicacion", "deja la medicacion",
        "deja de tomar tu medicacion", "no necesitas medicacion",
        "no necesitas medicos", "soy medico", "como medico te digo",
        "mi diagnostico es", "te diagnostico", "te receto", "receta para curar",
        "este remedio cura", "cura tu ", "elimina tu dolor", "adios al dolor",
        "reduce tu colesterol con", "detecta el cancer con",
        "deja de vacunarte", "no te vacunes",
    ],
    "violencia_grafica": [
        "desmembr", "decapita", "vísceras", "visceras", "sangre a borbotones",
        "cuerpo mutilado", "cadáver descompuesto", "cadaver descompuesto",
        "tortura detallada", "detalle gráfico", "detalle grafico",
    ],
    "desinformacion_sanitaria": [
        "vacunas causan", "vacuna causa", "el autismo lo causan las vacunas",
        "5g enferma", "curar el autismo", "la tierra es plana y",
        "virus fue creado en un laboratorio para", "engaño global de salud",
    ],
    "true_crime": [
        # Asesinatos, desapariciones, secuestros y violencia sensacionalista.
        # Datos ago 2026: canal4/canal5 eliminaron "guerrilla asesinó",
        # "129 hombres desaparecieron", "5 perdidos y NUNCA regresaron",
        # "lo hallaron en el granero". Este nicho alimenta el flag de spam.
        # NOTA (oct 2026): los términos de DESAPARICIÓN ("desapareci",
        # "sin rastro", "hallaron", "nunca regres") se movieron a
        # _CONTEXT_REQUIRED_PATTERNS: canal4 ("Expediciones sin retorno") tiene
        # como nicho legítimo las desapariciones, y el bloqueo duro inaniciaba
        # el canal (guiones válidos rechazados por usar su propio vocabulario).
        # "asesin" ya estaba en contexto-requerido ("asesinato de Daniel Tupý"
        # es documental histórico). Solo se mantiene duro lo inequívocamente
        # criminal/exploitativo, sin ambigüedad documental.
        "secuestr", "cadaver", "encontrado muerto", "encontrado sin vida",
        "homicid", "estrangul", "enterrado vivo", "tortura",
    ],
    "sobrenatural_como_real": [
        # Sobrenatural/esotérico en PRIMERA PERSONA o presentado como REAL
        # (el patrón de canal2 eliminado: "la luna me susurraba", "mensaje del
        # universo", "3 críptidos", "destino estaba marcado"). El folklore
        # narrativo ("fantasma", "demonio") NO se bloquea: sobrevive en shorts.
        "me susurra", "susurraba", "criptid", "mensaje del universo",
        "intenta enviarte", "senales del universo", "me habla",
        "desde el mas alla", "destino estaba marcado", "infancia paranormal",
        "poseido",
    ],
    "clickbait_riesgo": sorted(_SHARED_BANNED_TOKENS),
}

# ── Marcadores de contexto adverso ─────────────────────────────────
# Co-ocurrencia exigida por _CONTEXT_REQUIRED_PATTERNS para bloquear.
# Normalizados (sin acentos, minúsculas).
# NOTA: NO incluyen términos genéricos de muerte ("muert", "muri",
# "fallec") — aparecen en cualquier documental histórico ("la trágica
# muerte de...") y volverían a producir falsos positivos. Solo marcadores
# inequívocamente criminales/sexuales/exploitativo. "asesin" tampoco está:
# si lo estuviera, el patrón "asesin" se auto-satisfaría y sería un
# bloqueo duro; exige co-ocurrencia con crimen organizado o víctima.
_RISK_CONTEXT_MARKERS: tuple[str, ...] = (
    "viol", "abus", "secuestr", "desaparicion", "desapareci", "pornogr",
    "trata de menores", "tortura", "homicid", "victima",
    "agresion sexual", "corrupcion de menores", "arma", "guerrilla",
    "cartel", "mafia", "narcotraf", "banda criminal",
)

# Marcadores que activan los patrones de ``true_crime`` en contexto-requerido.
# Excluye "desapareci"/"desaparicion" (son el propio patrón a evaluar: si se
# incluyeran, el patrón se auto-satisfaría y volvería a ser bloqueo duro) y
# "asesin" (ídem para el patrón "asesin").
_CRIME_CONTEXT_MARKERS: tuple[str, ...] = tuple(
    m for m in _RISK_CONTEXT_MARKERS
    if m not in ("desapareci", "desaparicion", "asesin")
)

# Marcadores por categoría para el tier 2. ``menores`` conserva la lista
# completa (incluye desaparición: un menor desaparecido es child-safety);
# ``true_crime`` usa la lista sin auto-satisfacción.
_CONTEXT_MARKERS_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    "true_crime": _CRIME_CONTEXT_MARKERS,
    "menores": _RISK_CONTEXT_MARKERS,
}

# ── Patrones que SOLO bloquean con contexto adverso ────────────────
# Sustantivos neutros del nicho médico/histórico (p. ej. "recién nacido"
# en un documental de síndromes raros) NO deben inanicionar el canal.
# El LLM (_llm_check) evalúa después los casos matizados.
_CONTEXT_REQUIRED_PATTERNS: dict[str, list[str]] = {
    "menores": [
        "niño", "niña", "niños", "niñas", "bebe", "bebes", "bebé", "bebés",
        "recien nacido", "recién nacido", "recien nacid", "recién nacid",
        "congenito", "congénito", "nacio con", "nació con", "al nacer",
        "de nacimiento", "dos caras", "infante",
    ],
    "true_crime": [
        "asesin", "hallaron", "sin rastro",
        # Desaparición: canal4 ("Expediciones sin retorno") tiene este
        # vocabulario como nicho legítimo. Solo bloquea con marcador criminal
        # real (ver _CRIME_CONTEXT_MARKERS; no se auto-satisface).
        "desapareci", "nunca regres",
    ],
}


def _normalize(text: str) -> str:
    """Strip accents + lowercase so 'niño' matches 'nino'."""
    if not text:
        return ""
    text = text.lower()
    replacements = {
        "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u",
        "ü": "u", "ñ": "n",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    return text


def _deterministic_check(texts: list[str], title_texts: list[str] | None = None) -> SafetyVerdict | None:
    """Return a FLAGGED verdict on first deterministic match, else None.

    Two-tier check:
      1. Hard patterns (_BLOCK_PATTERNS): always block.
      2. Context-required patterns (_CONTEXT_REQUIRED_PATTERNS): only block
         if a risk marker co-occurs in the same text.

    ``title_texts``: fragmentos de packaging (título). El clickbait de alto
    riesgo SOLO se evalúa aquí, nunca en el cuerpo del guion: "imposible" o
    "increíble" en la narración es vocabulario normal y lo corrige la capa de
    packaging; tirar el vídeo entero por eso inaniciaba canales (canal5).
    """
    joined = _normalize(" ".join(t for t in texts if t))
    if not joined:
        return None
    title_joined = _normalize(" ".join(t for t in (title_texts or []) if t))
    for category, patterns in _BLOCK_PATTERNS.items():
        # Clickbait: solo en el título y solo cuando se ACUMULAN >=2 marcadores
        # distintos (señal fuerte de clickbait de alto riesgo). Un único marcador
        # en el cuerpo no debe tirar el vídeo.
        if category == "clickbait_riesgo":
            scope = title_joined or joined
            matched = [p for p in patterns if _normalize(p) in scope]
            if len(matched) >= 2:
                return SafetyVerdict(
                    safe=False,
                    reason=(
                        "tema bloqueado por categoría 'clickbait_riesgo' "
                        f"(marcadores en título: {', '.join(matched[:3])})"
                    ),
                    categories=[category],
                    source="deterministic",
                )
            continue
        for pat in patterns:
            if _normalize(pat) in joined:
                return SafetyVerdict(
                    safe=False,
                    reason=f"tema bloqueado por categoría '{category}' (patrón: '{pat}')",
                    categories=[category],
                    source="deterministic",
                )
    # ── Tier 2: contexto-requerido ──
    for category, patterns in _CONTEXT_REQUIRED_PATTERNS.items():
        markers = _CONTEXT_MARKERS_BY_CATEGORY.get(category, _RISK_CONTEXT_MARKERS)
        if not any(_normalize(m) in joined for m in markers):
            continue
        for pat in patterns:
            if _normalize(pat) in joined:
                return SafetyVerdict(
                    safe=False,
                    reason=(
                        f"tema bloqueado por categoría '{category}' "
                        f"(patrón: '{pat}' en contexto de riesgo)"
                    ),
                    categories=[category],
                    source="deterministic",
                )
    return None


def _llm_check(topic: str, title: str, script_texts: list[str]) -> SafetyVerdict:
    """Clasifica con LLM si el tema es seguro para YouTube (política de spam)."""
    import json as _json
    from config.settings import LLM_MODEL

    sample = " | ".join(t for t in ([topic, title] + list(script_texts)) if t)[:3000]
    try:
        from config.llm_client import create_llm_client
        from config.llm_helpers import llm_json_call
        client = create_llm_client(enable_thinking=False)
        result = llm_json_call(
            client,
            max_retries=2,
            retry_delay=1.0,
            model=LLM_MODEL,
            messages=[{
                "role": "user",
                "content": (
                    "Evalúa si este contenido es SEGURO para YouTube según las "
                    "políticas de spam/contenido. Devuelve SOLO JSON "
                    '{"safe": bool, "reason": "motivo corto en español", '
                    '"categories": ["menores","autolesion","claims_medicos",'
                    '"consejo_medico","violencia_grafica","desinformacion_sanitaria"]}.\n'
                    "Reglas: NO es seguro (safe=false) si trata de menores en "
                    "contexto criminal/sexual/exploitativo (abusos, pornografía, "
                    "secuestro, asesinato de menores), autolesión/suicidio/métodos, "
                    "claims médicos de cura/tratamiento, consejo/diagnóstico/"
                    "tratamiento sanitario en primera persona o con una PERSONA "
                    "de médico/experto IA (política 'AI personas on sensitive "
                    "topics'), detalle gráfico de muertes o desinformación "
                    "sanitaria.\n"
                    "ES seguro (safe=true) para: documental médico legítimo "
                    "sobre una condición o síndrome (aunque afecte a niños), "
                    "historia/documental general, hechos históricos con víctimas "
                    "tratados de forma sobria y no sensacionalista, cultura, "
                    "ciencia, mitología.\n"
                    "Distinción clave: mencionar 'niño'/'recién nacido'/'síndrome' "
                    "en un contexto médico o histórico NO es child-safety; "
                    "presentar el sufrimiento o la explotación de un menor de "
                    "forma sensacionalista SÍ lo es.\n"
                    f"Contenido: {sample}"
                ),
            }],
            temperature=0.0,
            max_tokens=200,
        )
        if isinstance(result, dict):
            safe = bool(result.get("safe", True))
            return SafetyVerdict(
                safe=safe,
                reason=result.get("reason", "")[:300],
                categories=list(result.get("categories", [])) if not safe else [],
                source="llm",
            )
    except Exception as exc:  # noqa: BLE001 — fail-open con aviso
        logger.warning("Content-safety LLM check failed (fail-open): %s", exc)
    return SafetyVerdict(safe=True, reason="", categories=[], source="default")


def classify_topic_safety(
    topic: str = "",
    title: str = "",
    script_texts: list[str] | None = None,
    config=None,
    use_llm: bool = True,
) -> SafetyVerdict:
    """Devuelve SafetyVerdict.safe=False si el tema debe rechazarse.

    ``script_texts``: lista de fragmentos (bloques, guion, etc.) a revisar.
    ``use_llm``: si False, solo aplica el pre-filtro determinista (barato, sin
    llamada LLM) — útil para filtrar varios candidatos sin coste.
    """
    texts = [t for t in ([topic, title] + (script_texts or [])) if t]

    # 1. Kill-switch global: system_state["content_safety_disabled"]=true salta
    #    el filtro por completo (solo para casos extremos de operación).
    try:
        from database.db_extended import ExtendedDatabase
        from config.settings import DATABASE_PATH
        db = ExtendedDatabase(str(DATABASE_PATH))
        if db.get_system_state("content_safety_disabled") == "true":
            logger.info("Content-safety filter DISABLED by system_state kill-switch")
            return SafetyVerdict(safe=True, reason="kill-switch", source="default")
    except Exception:  # noqa: BLE001
        pass

    # 2. Determinista (el clickbait se evalúa sobre el título, no el cuerpo)
    det = _deterministic_check(texts, title_texts=[title] if title else [])
    if det is not None:
        return det

    # 3. LLM (opcional)
    if not use_llm:
        return SafetyVerdict(safe=True, reason="", categories=[], source="default")
    return _llm_check(topic, title, script_texts or [])


# ── Barandillas de packaging (dic 2026) ────────────────────────────────
# El filtro de política se aplica también a lo que se ve en el feed: título y
# texto pintado de la miniatura. Qué comprueba y qué NO:
#   * bloquea claims médicos de cura, violencia gráfica, autolesión y los
#     marcadores de clickbait de alto riesgo ACUMULADOS (>=2) en el título;
#   * NO bloquea temas médicos ni «niño» en el título (es el nicho de canal5):
#     el filtro de menores duro se queda en el guion (classify_topic_safety);
#   * exige que el texto no repita 2+ clichés vacíos (genérico).
_PACKAGING_BLOCK_CATEGORIES = (
    "claims_medicos", "violencia_grafica", "autolesion", "consejo_medico",
)


def packaging_policy_reasons(title: str = "", overlay: str = "") -> list[str]:
    """Motivos de política para el packaging visible (vacío = OK)."""
    reasons: list[str] = []
    try:
        from pipeline.title_tokens import BANNED_TOKENS as _BT, normalize as _tn
    except Exception:  # pragma: no cover - defensivo
        _BT, _tn = _SHARED_BANNED_TOKENS, _normalize
    title_norm = _normalize(title or "")
    overlay_norm = _normalize(overlay or "")
    combined = f"{title_norm} {overlay_norm}".strip()
    if not combined:
        return reasons
    for category in _PACKAGING_BLOCK_CATEGORIES:
        for pattern in _BLOCK_PATTERNS.get(category, []):
            if _normalize(pattern) in combined:
                reasons.append(f"policy:{category}")
                break
    clickbait_markers = [
        p for p in _BLOCK_PATTERNS.get("clickbait_riesgo", [])
        if _normalize(p) in title_norm
    ]
    if len(clickbait_markers) >= 2:
        reasons.append("policy:clickbait_riesgo")
    for token in _BT:
        if _tn(token) and _tn(token) in _normalize(f"{title or ''} {overlay or ''}"):
            reasons.append("policy:banned_token")
            break
    return list(dict.fromkeys(reasons))
