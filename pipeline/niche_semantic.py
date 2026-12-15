"""Semantic niche guard for growth-experiment participants (canal2-5).

The legacy token guard (``pipeline.niche_guard``) flattens phrases such as
"psicologia medica" into isolated tokens, so any title containing "psicologia"
can pass as on-niche. This module adds an LLM-based semantic verdict driven by
the channel's ``EDITORIAL_IDENTITY`` (pillars / off_niche) declared in
``config/growth_experiment.py``.

Policy (participants only, closed list ``config.growth_experiment.EXPERIMENT_SLUGS``):

* ``off_niche`` -> rejected.
* ``stretch`` with ``fit < NICHE_SEMANTIC_STRETCH_MIN_FIT`` (default 0.5) ->
  rejected.
* Classifier failure / timeout / invalid JSON -> rejected (**fail-closed**).
* Non-participant channels -> no-op, fail-open (legacy behaviour untouched).

Kill-switch: ``NICHE_SEMANTIC_GUARD_ENABLED`` (default active; ``0/false/no/off``
disables it). Results are cached persistently by ``(slug, sha1(normalized_text))``
in ``niche_semantic_cache`` to avoid repeated paid calls.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3

from config import growth_experiment as ge

logger = logging.getLogger("autotube.niche_semantic")

ENV_ENABLED = "NICHE_SEMANTIC_GUARD_ENABLED"
ENV_STRETCH_MIN_FIT = "NICHE_SEMANTIC_STRETCH_MIN_FIT"
ENV_TIMEOUT_SEC = "NICHE_SEMANTIC_TIMEOUT_SEC"
DEFAULT_STRETCH_MIN_FIT = 0.5
DEFAULT_TIMEOUT_SEC = 20.0
CACHE_TABLE = "niche_semantic_cache"

_VALID_DECISIONS = frozenset({"on_niche", "stretch", "off_niche"})
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def guard_enabled() -> bool:
    raw = os.getenv(ENV_ENABLED)
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


def stretch_min_fit() -> float:
    raw = os.getenv(ENV_STRETCH_MIN_FIT)
    try:
        val = float(raw) if raw is not None and str(raw).strip() != "" else DEFAULT_STRETCH_MIN_FIT
    except (TypeError, ValueError):
        val = DEFAULT_STRETCH_MIN_FIT
    return max(0.0, min(1.0, val))


def normalize_text(text) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _text_hash(normalized: str) -> str:
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Persistent cache (SQLite, best-effort)
# ---------------------------------------------------------------------------
_CREATE_CACHE_SQL = f"""
CREATE TABLE IF NOT EXISTS {CACHE_TABLE} (
    channel_slug TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    normalized_text TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL,
    fit REAL NOT NULL DEFAULT 0,
    pilar TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_slug, text_hash)
)
"""


def ensure_cache_table(db) -> None:
    try:
        with db._connect() as conn:
            conn.execute(_CREATE_CACHE_SQL)
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("niche_semantic: cache table ensure failed: %s", exc)


def _cache_get(db, slug: str, text_hash: str) -> dict | None:
    if db is None or not hasattr(db, "_connect"):
        return None
    try:
        with db._connect() as conn:
            row = conn.execute(
                f"SELECT decision, fit, pilar, reason FROM {CACHE_TABLE} "
                "WHERE channel_slug = ? AND text_hash = ?",
                (slug, text_hash),
            ).fetchone()
        if not row:
            return None
        try:
            data = dict(row)
        except Exception:
            data = {
                "decision": row[0], "fit": row[1],
                "pilar": row[2], "reason": row[3],
            }
        return {
            "decision": str(data.get("decision") or ""),
            "fit": float(data.get("fit") or 0.0),
            "pilar": data.get("pilar") or None,
            "reason": str(data.get("reason") or ""),
        }
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            ensure_cache_table(db)
        else:
            logger.debug("niche_semantic: cache get failed: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.debug("niche_semantic: cache get failed: %s", exc)
        return None


def _cache_put(db, slug: str, text_hash: str, normalized: str, raw: dict) -> None:
    if db is None or not hasattr(db, "_connect"):
        return
    sql = (
        f"INSERT OR REPLACE INTO {CACHE_TABLE} "
        "(channel_slug, text_hash, normalized_text, decision, fit, pilar, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    params = (
        slug, text_hash, normalized[:500], raw["decision"], float(raw["fit"]),
        str(raw.get("pilar") or "")[:120], str(raw.get("reason") or "")[:400],
    )
    try:
        with db._connect() as conn:
            conn.execute(sql, params)
            conn.commit()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            ensure_cache_table(db)
            try:
                with db._connect() as conn:
                    conn.execute(sql, params)
                    conn.commit()
            except Exception as exc2:  # noqa: BLE001
                logger.debug("niche_semantic: cache put failed: %s", exc2)
        else:
            logger.debug("niche_semantic: cache put failed: %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.debug("niche_semantic: cache put failed: %s", exc)


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------
def _build_prompt(slug: str, text: str, identity: dict) -> list[dict]:
    name = identity.get("name") or slug
    promise = identity.get("promise") or ""
    pillars = identity.get("pillars") or []
    off_niche = identity.get("off_niche") or []
    system = (
        "Eres editor jefe de un canal de YouTube en español. Clasifica si el "
        "tema/título candidato pertenece al nicho editorial del canal. "
        "Responde SOLO con un objeto JSON válido, sin texto adicional, con el "
        'schema: {"decision": "on_niche|stretch|off_niche", "fit": 0.0-1.0, '
        '"pilar": "nombre del pilar o null", "reason": "motivo breve"}.\n'
        "Reglas:\n"
        "- on_niche: el tema encaja claramente con uno de los pilares editoriales.\n"
        "- stretch: tema adyacente relacionado pero que no es un pilar central (fit medio).\n"
        "- off_niche: tema fuera de nicho o perteneciente a la lista off_niche; "
        "aunque comparta una palabra suelta con un pilar, si el tema de fondo es otro, "
        "debe ser off_niche.\n"
        "- fit es la confianza/afinidad de 0 a 1 con el nicho (1 = pilar central).\n"
    )
    user = (
        f"Canal: {name} — {promise}\n"
        f"Pilares: {json.dumps(pillars, ensure_ascii=False)}\n"
        f"Fuera de nicho (off_niche): {json.dumps(off_niche, ensure_ascii=False)}\n\n"
        f"Tema/título candidato:\n{text[:1200]}\n"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _validate_classification(data) -> dict | None:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    decision = str(data.get("decision") or "").strip().lower()
    if decision not in _VALID_DECISIONS:
        return None
    fit_raw = data.get("fit")
    if isinstance(fit_raw, bool) or not isinstance(fit_raw, (int, float)):
        return None
    fit = float(fit_raw)
    if fit != fit:  # NaN
        return None
    fit = max(0.0, min(1.0, fit))
    pilar = data.get("pilar")
    if pilar is not None and not isinstance(pilar, str):
        pilar = str(pilar)
    pilar = (pilar or "").strip() or None
    reason = str(data.get("reason") or "").strip()[:400]
    return {"decision": decision, "fit": fit, "pilar": pilar, "reason": reason}


def _call_classifier(slug: str, text: str, identity: dict) -> dict | None:
    """Call the configured LLM (cheap tier, no thinking). Returns raw dict or None.

    Never raises: missing API key / network / parse errors return ``None`` so
    the caller can fail closed for participants.
    """
    try:
        from config.llm_client import create_llm_client
    except Exception as exc:  # noqa: BLE001
        logger.debug("niche_semantic: llm client import failed: %s", exc)
        return None
    try:
        timeout = float(os.getenv(ENV_TIMEOUT_SEC, str(DEFAULT_TIMEOUT_SEC)) or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SEC
    model = os.getenv("LLM_MODEL", "deepseek-v4-flash")
    try:
        client = create_llm_client(enable_thinking=False, timeout=timeout, max_retries=0)
        response = client.chat.completions.create(
            model=model,
            messages=_build_prompt(slug, text, identity),
            temperature=0.0,
            max_tokens=350,
            timeout=timeout,
        )
        content = None
        try:
            msg = response.choices[0].message
            content = msg.content
            if not content:
                content = getattr(msg, "reasoning_content", None)
        except Exception:
            content = None
        if not content:
            return None
        text_out = str(content).strip()
        m = re.search(r"```(?:json)?\s*\n(.*?)\n```", text_out, re.DOTALL)
        if m:
            text_out = m.group(1).strip()
        else:
            m = _JSON_RE.search(text_out)
            if m:
                text_out = m.group(0)
        data = json.loads(text_out)
        return _validate_classification(data)
    except Exception as exc:  # noqa: BLE001
        logger.debug("niche_semantic: classifier call failed (%s): %s",
                     type(exc).__name__, str(exc)[:160])
        return None


# ---------------------------------------------------------------------------
# Public evaluation API
# ---------------------------------------------------------------------------
def evaluate_topic(db, slug: str | None, text: str, *, identity: dict | None = None) -> dict:
    """Evaluate a topic/title for ``slug``.

    Returns a dict:
      ``applied`` (bool — semantic policy was applied),
      ``allowed`` (bool),
      ``decision`` (on_niche|stretch|off_niche or "" when not applied),
      ``fit`` (float 0..1 or None),
      ``pilar`` (str|None),
      ``reason`` (str),
      ``cached`` (bool).
    """
    result = {
        "applied": False,
        "allowed": True,
        "decision": "",
        "fit": None,
        "pilar": None,
        "reason": "",
        "cached": False,
    }
    if not ge.is_participant(slug):
        result["reason"] = "no_participante"
        return result
    if not guard_enabled():
        result["reason"] = "guard_disabled"
        return result
    slug_n = str(slug).strip().lower()
    result["applied"] = True
    norm = normalize_text(text)
    if not norm:
        result.update(
            allowed=False, decision="off_niche", fit=0.0,
            reason="texto_vacio",
        )
        return result
    ident = identity or ge.editorial_identity(slug_n) or {}
    h = _text_hash(norm)
    raw = _cache_get(db, slug_n, h)
    cached = raw is not None
    if raw is None:
        raw = _call_classifier(slug_n, str(text), ident)
        raw = _validate_classification(raw) if raw is not None else None
        if raw is None:
            result.update(
                allowed=False, decision="off_niche", fit=0.0,
                pilar=None, reason="clasificador_fallo", cached=False,
            )
            return result
        _cache_put(db, slug_n, h, norm, raw)

    decision = raw["decision"]
    fit = float(raw["fit"])
    pilar = raw.get("pilar")
    reason = raw.get("reason") or ""
    raw_decision = decision
    min_fit = stretch_min_fit()
    if decision == "off_niche":
        allowed = False
    elif decision == "stretch" and fit < min_fit:
        allowed = False
        decision = "off_niche"
        reason = (
            f"stretch_rechazado (fit {fit:.2f} < {min_fit:.2f}): {reason}"
        )[:400]
    else:
        allowed = True
    result.update(
        allowed=allowed, decision=decision, fit=fit, pilar=pilar,
        reason=reason, cached=cached, raw_decision=raw_decision,
    )
    return result


def is_rejected(ev: dict | None) -> bool:
    return bool(ev and ev.get("applied") and not ev.get("allowed"))


def filter_candidates(db, slug, items, text_getter, *, limit: int | None = None):
    """Filter candidate items with the semantic guard (participants only).

    Returns ``(kept, rejected_count)``. Non-participants / disabled guard keep
    everything untouched (fail-open).
    """
    items = list(items or [])
    if not items or not ge.is_participant(slug) or not guard_enabled():
        return items, 0
    kept = []
    rejected = 0
    for item in items:
        if limit is not None and len(kept) >= limit:
            break
        ev = evaluate_topic(db, slug, text_getter(item))
        if is_rejected(ev):
            rejected += 1
            continue
        kept.append(item)
    return kept, rejected
