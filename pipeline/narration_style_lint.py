"""Lint editorial del guion: muletillas de plantilla y repeticiones.

Problema medido (30 guiones reales): el generador repetía las mismas fórmulas
en todos los vídeos porque el playbook de retención se inyectaba entero en
cada lote:

- "En los próximos minutos vas a descubrir" → 116 apariciones en 30 guiones
  (~10 por guion).
- "Recapitulemos" → 47.  "Los registros indican" → 69.  "Se especula" → 46.
- Anclas de `SCRIPT_STRUCTURE` copiadas literal dentro del mismo guion.

Este módulo detecta esas fórmulas y los n-gramas repetidos, y ofrece una
reparación acotada: solo se reescriben los bloques señalados, conservando
hechos, cifras y nombres (nunca cambia el contenido factual). Es fail-open:
si la reescritura no mejora o no está disponible, se deja el texto original.
"""
from __future__ import annotations

import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

# ── Muletillas de plantilla ──────────────────────────────────────────
# (patrón, máximo permitido por guion)
CLICHE_LIMITS: list[tuple[str, int]] = [
    (r"en los pr[oó]ximos minutos (?:vas|vamos) a (?:descubrir|ver|conocer)", 1),
    (r"en el pr[oó]ximo cap[ií]tulo", 1),
    (r"recapitulemos", 1),
    (r"qu[eé]date hasta el final", 1),
    (r"ahora prep[aá]rate para lo m[aá]s", 1),
    (r"pero eso no es todo", 1),
    (r"lo m[aá]s inquietante", 1),
    (r"hasta el d[ií]a de hoy", 1),
    (r"lo que los (?:arque[oó]logos|investigadores|cient[ií]ficos) no esperaban encontrar", 1),
    (r"se especula(?: que)?", 0),
    (r"narrativa dominante", 2),
    (r"una historia que", 2),
    (r"sin embargo,? lo m[aá]s", 1),
]

# Marcadores de duda que deben rotarse (no prohibidos, pero no abusar)
HEDGE_MARKERS = (
    "segun el informe", "según el informe", "nadie lo ha confirmado",
    "la version oficial", "la versión oficial", "los registros indican",
    "se especula",
)


def _normalize(text: str) -> str:
    low = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(ch for ch in low if not unicodedata.combining(ch))


def _tokens(text: str) -> list[str]:
    low = _normalize(text)
    low = re.sub(r"[^a-z0-9ñ ]+", " ", low)
    return [w for w in low.split() if w]


def find_cliches(bloques: list[dict]) -> list[dict]:
    """Return findings for over-used template phrases.

    Each finding: ``{"block": idx, "pattern": regex, "count": n, "limit": n}``.
    """
    findings: list[dict] = []
    texts = [_normalize(b.get("texto", "")) for b in bloques]
    for pattern, limit in CLICHE_LIMITS:
        rx = re.compile(pattern, re.IGNORECASE)
        hits = [i for i, t in enumerate(texts) if rx.search(t)]
        if len(hits) > limit:
            # Flag the surplus occurrences (keep the first ``limit``).
            for idx in hits[limit:]:
                findings.append({
                    "block": idx, "pattern": pattern,
                    "count": len(hits), "limit": limit, "kind": "cliche",
                })
    return findings


def find_repeated_ngrams(
    bloques: list[dict], n: int = 4, min_count: int = 3,
    max_findings: int = 12,
) -> list[dict]:
    """Return shared n-grams that repeat across the script (≥ ``min_count``)."""
    counts: dict[tuple[str, ...], list[int]] = {}
    for idx, b in enumerate(bloques):
        toks = _tokens(b.get("texto", ""))
        seen_here: set[tuple[str, ...]] = set()
        for i in range(len(toks) - n + 1):
            gram = tuple(toks[i:i + n])
            if gram in seen_here:
                continue
            seen_here.add(gram)
            counts.setdefault(gram, []).append(idx)
    findings: list[dict] = []
    for gram, blocks in counts.items():
        if len(blocks) >= min_count:
            findings.append({
                "block": blocks[-1],
                "pattern": " ".join(gram),
                "count": len(blocks),
                "limit": min_count - 1,
                "kind": "ngram",
                "blocks": blocks,
            })
    findings.sort(key=lambda f: -f["count"])
    return findings[:max_findings]


def hedge_ratio(bloques: list[dict]) -> float:
    """Fraction of blocks starting with a doubt marker (signal of flat style)."""
    if not bloques:
        return 0.0
    hits = 0
    for b in bloques:
        norm = _normalize(b.get("texto", ""))[:80].lstrip("¡!¿? ")
        if any(norm.startswith(_normalize(m)) for m in HEDGE_MARKERS):
            hits += 1
    return hits / len(bloques)


def lint_script(bloques: list[dict]) -> dict:
    """Full lint pass: clichés + repeated n-grams + hedge ratio."""
    cliches = find_cliches(bloques)
    ngrams = find_repeated_ngrams(bloques)
    return {
        "cliches": cliches,
        "ngrams": ngrams,
        "hedge_ratio": hedge_ratio(bloques),
        "blocks_flagged": sorted({f["block"] for f in cliches + ngrams}),
    }


REPAIR_SYSTEM_PROMPT = (
    "Eres un editor de guiones documentales en español latinoamericano neutro.\n"
    "Reescribe el bloque eliminando las fórmulas indicadas sin cambiar NINGÚN "
    "hecho: conserva cifras, fechas, nombres propios y lugares exactamente.\n"
    "Mantén la longitud similar (±15%). No añadas datos nuevos. No resumas.\n"
    "Devuelve JSON: {\"texto\": \"...\"}."
)


def _repair_prompt(texto: str, findings: list[dict], recent_context: str) -> str:
    patterns = sorted({f["pattern"] for f in findings})
    banned = "\n".join(f"- «{p}»" for p in patterns)
    ctx = f"\nContexto inmediato (NO lo repitas): {recent_context}\n" if recent_context else ""
    return (
        f"BLOQUE A REESCRIBIR:\n{texto}\n\n"
        f"FÓRMULAS PROHIBIDAS (elimínalas o sustitúyelas por una variante concreta):\n{banned}\n"
        f"{ctx}\n"
        "Reglas: varía la longitud de las frases (alguna de 4-8 palabras y alguna larga), "
        "no uses 'se especula', no anuncies lo que viene en el vídeo."
    )


def repair_blocks(
    bloques: list[dict], llm_call, max_calls: int = 6,
    recent_window: int = 2,
) -> tuple[list[dict], dict]:
    """Rewrite the flagged blocks (bounded, fail-open).

    ``llm_call(messages, temperature) -> dict`` must return ``{"texto": ...}``.
    A rewrite that loses numbers/names is rejected in favour of the original.
    """
    report: dict = {"attempted": 0, "rewritten": 0, "kept_original": 0}
    if not bloques or max_calls <= 0:
        return bloques, report

    lint = lint_script(bloques)
    flagged = lint["blocks_flagged"][:max_calls]
    if not flagged:
        return bloques, report

    by_block: dict[int, list[dict]] = {}
    for f in lint["cliches"] + lint["ngrams"]:
        by_block.setdefault(f["block"], []).append(f)

    out = [dict(b) for b in bloques]
    for idx in flagged:
        findings = by_block.get(idx, [])
        if not findings:
            continue
        original = str(out[idx].get("texto", ""))
        if len(original.split()) < 15:  # too short to rewrite safely
            continue
        recent = " ".join(
            str(out[j].get("texto", ""))[-160:]
            for j in range(max(0, idx - recent_window), idx)
        )
        report["attempted"] += 1
        try:
            data = llm_call(
                [
                    {"role": "system", "content": REPAIR_SYSTEM_PROMPT},
                    {"role": "user", "content": _repair_prompt(original, findings, recent)},
                ],
                0.4,
            )
        except Exception as exc:  # pragma: no cover - defensivo
            logger.warning("style_lint: reescritura del bloque %d falló: %s", idx, exc)
            report["kept_original"] += 1
            continue

        new_text = str((data or {}).get("texto", "") or "").strip()
        if not _rewrite_is_safe(original, new_text):
            report["kept_original"] += 1
            continue
        out[idx]["texto"] = new_text
        report["rewritten"] += 1

    return out, report


_NUM_RE = re.compile(r"\d")


def _rewrite_is_safe(original: str, candidate: str) -> bool:
    """Reject rewrites that lose facts (numbers/names) or shrink the block."""
    if not candidate:
        return False
    o_words, c_words = len(original.split()), len(candidate.split())
    if o_words == 0 or c_words < o_words * 0.75 or c_words > o_words * 1.35:
        return False
    if sorted(_NUM_RE.findall(original)) != sorted(_NUM_RE.findall(candidate)):
        return False
    def _caps(text: str) -> set[str]:
        out = set()
        for word in text.split():
            clean = word.strip(".,;:!?¿¡()[]«»\"'")
            if len(clean) > 2 and clean[:1].isupper():
                out.add(clean)
        return out

    # Ningún nombre propio puede desaparecer en la reescritura.
    if not _caps(original).issubset(_caps(candidate)):
        return False
    return True
