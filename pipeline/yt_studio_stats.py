"""Lectura de horas YPP reales y suscriptores desde YouTube Studio (Playwright).

El panel de autotube muestra stats de YouTube Data/Analytics (aproximados),
pero las **horas YPP reales** (horas públicas de largos válidas en los últimos
12 meses, sin Shorts) y los **suscriptores exactos** solo aparecen en YouTube
Studio. Este módulo abre Studio con el perfil de navegador de la cuenta Google
del canal (``tokens/{account}_browser_profile``), lee ambos datos y los deja
etiquetados con su origen (``source='studio'``).

Invariantes (ver ``specs/playwright-driver-leak.md`` y AGENTS.md):

* Reutiliza ``pipeline.youtube_browser.get_browser(account)`` (choke point de
  egress: un canal gestionado delega al agente; nunca abre navegador local).
* Nunca llama ``pw.stop()`` directamente; al terminar cierra SOLO la cuenta
  usada (``close_browser(account)``) y limpia el driver del hilo actual
  (``cleanup_browser_thread()``), que es owner-aware y deja al reaper lo ajeno.
* Timeout corto y acotado; si Studio falla o el texto no se reconoce se guarda
  ``available=false`` + ``reason`` y **NO** se sobrescribe el último valor
  válido (ni en ``system_state`` ni en el estado del experimento).
* Fail-open: nunca lanza hacia la recolección de stats.

Persistencia:

* ``system_state['studio_stats_<slug>']`` = última foto (valor válido previo
  preservado ante fallos + metadatos de la última tentativa).
* ``system_state['channel_subscribers_origin_<slug>']`` = origen etiquetado de
  los suscriptores (``studio``) cuando se actualizó el snapshot.
* Estado del experimento (solo canales participantes): ``set_ypp_hours(...)``
  con ``source='studio'``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("autotube.yt_studio_stats")

STUDIO_STATS_KEY = "studio_stats_{slug}"
SUBSCRIBERS_ORIGIN_KEY = "channel_subscribers_origin_{slug}"

SOURCE = "studio"

# Frescura configurable: una lectura de Studio con más de 14 días se marca stale.
DEFAULT_STALE_DAYS = 14
DEFAULT_TIMEOUT_S = 30

# Pantallas de Studio (configurables por si YouTube cambia rutas).
MONETIZATION_URL = "https://studio.youtube.com/channel/{uc}/monetization"
ANALYTICS_URL = (
    "https://studio.youtube.com/channel/{uc}/analytics/tab-overview/period-default"
)

TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def stale_days() -> float:
    try:
        raw = os.getenv("STUDIO_STATS_STALE_DAYS")
        val = float(raw) if raw not in (None, "") else float(DEFAULT_STALE_DAYS)
    except (TypeError, ValueError):
        val = float(DEFAULT_STALE_DAYS)
    return max(1.0, val)


def default_timeout_s() -> float:
    try:
        raw = os.getenv("STUDIO_STATS_TIMEOUT_S")
        val = float(raw) if raw not in (None, "") else float(DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        val = float(DEFAULT_TIMEOUT_S)
    return max(5.0, min(val, 120.0))


def _stamp(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(TS_FORMAT)


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip().replace(" ", "T", 1)
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_stale(checked_at, now: datetime | None = None) -> bool:
    """True si ``checked_at`` tiene más de ``stale_days()`` días."""
    dt = _parse_dt(checked_at)
    if dt is None:
        return False
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - dt).total_seconds() > stale_days() * 86400.0


# ---------------------------------------------------------------------------
# Parsing tolerante de formatos es/en
# ---------------------------------------------------------------------------
_SUFFIXES = (
    ("millones", 1_000_000.0),
    ("millón", 1_000_000.0),
    ("millon", 1_000_000.0),
    ("millions", 1_000_000.0),
    ("million", 1_000_000.0),
    ("mil", 1_000.0),
    ("mn", 1_000_000.0),
    ("k", 1_000.0),
    ("m", 1_000_000.0),
)

_NUM_CORE = r"\d[\d.,]*"
_SUFFIX_OPT = r"(?:millones|millón|millon|millions|million|mil|mn|k|m)"
_HOURS_RE = re.compile(
    rf"(?P<num>{_NUM_CORE})\s*(?P<suffix>{_SUFFIX_OPT})?\s*(?:de\s+)?"
    r"(?:horas?|hours?|hrs?|h)\b",
    re.IGNORECASE,
)
_SUBS_RE = re.compile(
    rf"(?P<num>{_NUM_CORE})\s*(?P<suffix>{_SUFFIX_OPT})?\s*(?:de\s+)?"
    r"(?:suscriptores?|subscribers?|subs?)\b",
    re.IGNORECASE,
)
_PLAIN_NUM_RE = re.compile(
    rf"^[~\s]*\+?\s*(?P<num>{_NUM_CORE})\s*(?P<suffix>{_SUFFIX_OPT})?\s*$",
    re.IGNORECASE,
)


def _apply_suffix(value: float, suffix: str | None) -> float:
    if not suffix:
        return value
    s = suffix.strip().lower().rstrip(".")
    for name, factor in _SUFFIXES:
        if s == name:
            return value * factor
    return value


def parse_localized_number(text: str | None) -> float | None:
    """Convierte un número localizado es/en (``1.234,5`` / ``1,234.5``)."""
    if text is None:
        return None
    raw = str(text).strip().replace("\u00a0", " ").replace("\u202f", " ")
    m = re.search(rf"(?P<num>{_NUM_CORE})", raw)
    if not m:
        return None
    num = m.group("num").strip(".,")
    if not num:
        return None
    has_dot = "." in num
    has_comma = "," in num
    if has_dot and has_comma:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif has_comma:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", num):
            num = num.replace(",", "")
        else:
            num = num.replace(",", ".")
    elif has_dot:
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", num):
            num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


def _number_with_suffix(match: re.Match) -> float | None:
    base = parse_localized_number(match.group("num"))
    if base is None:
        return None
    return _apply_suffix(base, match.groupdict().get("suffix"))


def parse_hours_text(text: str | None) -> float | None:
    """Parsea horas desde textos tipo ``1.234,5 h`` / ``1,234.5 hours`` / ``1,2 mil h``."""
    if not text:
        return None
    cleaned = str(text).replace("\u00a0", " ").replace("\u202f", " ")
    m = _HOURS_RE.search(cleaned)
    if m:
        val = _number_with_suffix(m)
        if val is not None:
            return round(val, 2)
    # Texto que es solo un número (p.ej. valor en línea siguiente a la etiqueta).
    plain = _PLAIN_NUM_RE.match(cleaned.strip())
    if plain:
        val = _number_with_suffix(plain)
        if val is not None:
            return round(val, 2)
    return None


def parse_subscribers_text(text: str | None) -> int | None:
    """Parsea suscriptores (``1.234 suscriptores`` / ``1,2 mil`` / ``1.2K subscribers``)."""
    if not text:
        return None
    cleaned = str(text).replace("\u00a0", " ").replace("\u202f", " ")
    m = _SUBS_RE.search(cleaned)
    if m:
        val = _number_with_suffix(m)
        if val is not None:
            return int(round(val))
    plain = _PLAIN_NUM_RE.match(cleaned.strip())
    if plain:
        val = _number_with_suffix(plain)
        if val is not None:
            return int(round(val))
    return None


_PERIOD_RE = re.compile(
    r"\b(?:en\s+)?(?:los\s+)?(?:últimos?|ultimos?|last|past)\s+\d+\s*"
    r"(?:meses?|d[ií]as?|años?|months?|days?|years?)\b"
    r"|\b\d+\s*(?:meses|d[ií]as|años|months?|days?|years?)\b"
    r"|\b(?:1\s*año|1\s*year)\b",
    re.IGNORECASE,
)
_TARGET_CUES = (
    "necesitas", "necesitarás", "necesitaras", "necesarias", "requisito",
    "requiere", "objetivo", "meta de", "te faltan", "te queda", "you need",
    "need ", "requires", "goal", "eligibility requirement", "target",
)
_HOURS_LABELS = (
    "horas de visualización públicas",
    "horas publicas de visualizacion",
    "horas públicas",
    "public watch hours",
    "valid public watch hours",
    "watch hours",
    "horas de visualización",
    "horas de visualizacion",
)
_SUBS_LABELS = (
    "suscriptores actuales",
    "suscriptores",
    "subscribers",
    "current subscribers",
)
_SUBS_NOISE = (
    "ganados", "ganadas", "perdidos", "perdidas", "nuevos", "nuevas",
    "netos", "netas", "bajas", "gained", "lost", "new", "net", "unsubscribed",
    "comparado", "compared",
)


def _norm(s: str) -> str:
    return " ".join(str(s or "").lower().split())


def _has_any(text: str, needles) -> bool:
    return any(n in text for n in needles)


def _strip_periods(line: str) -> str:
    return _PERIOD_RE.sub(" ", line)


def _extract_hours_from_lines(lines: list[str]) -> float | None:
    # 1) Línea con posesión explícita ("Tienes 1.234 h", "Has conseguido ...").
    possession = ("tienes", "has conseguido", "has acumulado", "you have",
                  "currently have", "has get", "dispones de", "cuentas con")
    for line in lines:
        low = _norm(line)
        if not _has_any(low, possession):
            continue
        cleaned = _strip_periods(line)
        m = _HOURS_RE.search(cleaned)
        if m:
            val = _number_with_suffix(m)
            if val is not None:
                return round(val, 2)

    def _from_line(line: str) -> float | None:
        cleaned = _strip_periods(line)
        m = _HOURS_RE.search(cleaned)
        if m:
            val = _number_with_suffix(m)
            if val is not None:
                return round(val, 2)
        return None

    # 2) Línea de etiqueta ("Horas de visualización públicas" / "Public watch hours").
    for idx, line in enumerate(lines):
        low = _norm(line)
        if not _has_any(low, _HOURS_LABELS):
            continue
        if _has_any(low, _TARGET_CUES):
            continue  # p.ej. "Necesitas 4.000 horas..." (objetivo, no valor)
        val = _from_line(line)
        if val is not None:
            return val
        # Valor en las líneas siguientes (máx. 3), evitando líneas de objetivo.
        for nxt in lines[idx + 1: idx + 4]:
            nlow = _norm(nxt)
            if _has_any(nlow, _TARGET_CUES):
                continue
            if nlow.startswith("de ") or nlow.startswith("of "):
                continue
            if _has_any(nlow, _SUBS_NOISE):
                continue
            val = _from_line(nxt)
            if val is not None:
                return val
            if _PLAIN_NUM_RE.match(nxt.strip()):
                plain_val = parse_localized_number(nxt)
                if plain_val is not None:
                    return round(plain_val, 2)

    # 3) Fallback: cualquier línea con unidad de horas que no sea objetivo.
    for line in lines:
        low = _norm(line)
        if _has_any(low, _TARGET_CUES):
            continue
        val = _from_line(line)
        if val is not None:
            return val
    return None


def _extract_subscribers_from_lines(lines: list[str]) -> int | None:
    def _from_line(line: str) -> int | None:
        cleaned = _strip_periods(line).replace("+", " ")
        m = _SUBS_RE.search(cleaned)
        if m:
            val = _number_with_suffix(m)
            if val is not None:
                return int(round(val))
        plain = _PLAIN_NUM_RE.match(cleaned.strip())
        if plain:
            val = _number_with_suffix(plain)
            if val is not None:
                return int(round(val))
        return None

    for idx, line in enumerate(lines):
        low = _norm(line)
        if not _has_any(low, _SUBS_LABELS):
            continue
        if _has_any(low, _SUBS_NOISE):
            continue
        val = _from_line(line)
        if val is not None:
            return val
        for nxt in lines[idx + 1: idx + 4]:
            nlow = _norm(nxt)
            if _has_any(nlow, _SUBS_NOISE) or "%" in nxt:
                continue
            val = _from_line(nxt)
            if val is not None:
                return val
    return None


def extract_studio_metrics(text: str | None) -> dict:
    """Extrae ``{"hours": float|None, "subscribers": int|None}`` del texto de Studio.

    No adivina: si un dato no aparece con formato reconocible devuelve ``None``
    (el llamador lo trata como fallo y preserva el último valor válido).
    """
    if not text:
        return {"hours": None, "subscribers": None}
    lines = [ln.strip() for ln in str(text).splitlines() if ln and ln.strip()]
    return {
        "hours": _extract_hours_from_lines(lines),
        "subscribers": _extract_subscribers_from_lines(lines),
    }


# ---------------------------------------------------------------------------
# Lectura Playwright (mocked en tests; sin ejecución en vivo en esta tarea)
# ---------------------------------------------------------------------------
def _read_page_texts(page, url: str, timeout_s: float) -> str:
    """Navega a ``url`` y devuelve el innerText (tolera fallos de red/timeout)."""
    timeout_ms = max(1000, int(min(timeout_s, 20.0) * 1000))
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    return page.evaluate("() => document.body ? document.body.innerText : ''") or ""


def _scrape_studio_metrics(context, uc: str, timeout_s: float) -> dict:
    """Lee horas YPP y suscriptores de Studio usando un contexto Playwright.

    Abre una página (se cierra siempre en ``finally``), prueba primero la
    pantalla de monetización/elegibilidad YPP y, si falta el dato de
    suscriptores (o las horas), la analítica del canal.
    """
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    hours: float | None = None
    subscribers: int | None = None
    primary_url = MONETIZATION_URL.format(uc=uc)
    used_url = primary_url
    last_error = None
    page = None
    try:
        page = context.new_page()
        urls = [primary_url, ANALYTICS_URL.format(uc=uc)]
        for idx, url in enumerate(urls):
            if time.monotonic() >= deadline:
                last_error = last_error or "timeout leyendo Studio"
                break
            if hours is not None and subscribers is not None:
                break
            try:
                text = _read_page_texts(page, url, max(1.0, deadline - time.monotonic()))
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                if "timeout" in msg.lower() or "timed out" in msg.lower() or isinstance(exc, TimeoutError):
                    last_error = f"timeout leyendo Studio: {msg[:160]}"
                else:
                    last_error = f"error leyendo Studio: {msg[:160]}"
                logger.debug("Studio page load failed (%s): %s", url, exc)
                continue
            if idx == 0:
                used_url = url
            # La app es SPA: espera activa acotada a que aparezca el dato.
            # Las horas YPP SOLO se aceptan de la pantalla de monetización: la
            # analítica general ("watch time") incluye Shorts y no es YPP.
            want_hours = (idx == 0)
            for _attempt in range(8):
                metrics = extract_studio_metrics(text)
                if want_hours and hours is None and metrics.get("hours") is not None:
                    hours = metrics["hours"]
                if subscribers is None and metrics.get("subscribers") is not None:
                    subscribers = metrics["subscribers"]
                if (hours is not None and subscribers is not None) or time.monotonic() >= deadline:
                    break
                try:
                    page.wait_for_timeout(800)
                    text = page.evaluate(
                        "() => document.body ? document.body.innerText : ''"
                    ) or text
                except Exception:  # noqa: BLE001
                    break
            if hours is not None and subscribers is not None:
                break
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
    return {
        "hours": hours,
        "subscribers": subscribers,
        "url": used_url,
        "error": last_error,
    }


def _channel_row(db, channel_id: int | None = None, slug: str | None = None,
                 channel: dict | None = None) -> dict | None:
    if channel:
        return dict(channel)
    try:
        if hasattr(db, "_connect"):
            with db._connect() as conn:
                if channel_id is not None:
                    row = conn.execute(
                        "SELECT * FROM channels WHERE id = ?", (channel_id,)
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM channels WHERE slug = ?", (slug,)
                    ).fetchone()
            return dict(row) if row else None
    except Exception:  # noqa: BLE001
        logger.debug("No se pudo leer canal (%s/%s)", channel_id, slug)
    return None


def _load_stored_entry(db, slug: str) -> dict | None:
    try:
        raw = db.get_system_state(STUDIO_STATS_KEY.format(slug=slug))
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def get_stored_studio_stats(db, slug: str, now: datetime | None = None) -> dict:
    """Lee ``system_state['studio_stats_<slug>']`` (solo lectura) con ``stale``."""
    entry = _load_stored_entry(db, slug)
    if not entry:
        return {
            "available": False,
            "source": None,
            "hours": None,
            "subscribers": None,
            "checked_at": None,
            "stale": False,
            "reason": "sin lectura de YouTube Studio",
            "url": None,
        }
    out = dict(entry)
    out.setdefault("source", SOURCE if out.get("hours") is not None else None)
    out["stale"] = is_stale(out.get("checked_at"), now=now)
    if "available" not in out:
        out["available"] = out.get("hours") is not None
    return out


def _save_stored_entry(db, slug: str, entry: dict, dry_run: bool = False) -> None:
    if dry_run:
        return
    try:
        db.set_system_state(
            STUDIO_STATS_KEY.format(slug=slug),
            json.dumps(entry, ensure_ascii=False),
        )
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo guardar %s", STUDIO_STATS_KEY.format(slug=slug))


def _apply_subscribers_snapshot(db, channel_id: int | None, slug: str,
                               subscribers: int | None, now_dt: datetime,
                               dry_run: bool = False) -> bool:
    """Actualiza el snapshot ``channel_stats_history`` con los subs de Studio.

    Solo si el dato es fiable (entero >= 0). Conserva total_views/video_count
    del snapshot más reciente y etiqueta el origen en ``system_state``.
    """
    if subscribers is None or int(subscribers) < 0:
        return False
    if dry_run:
        return True
    if channel_id is None:
        return False
    try:
        with db._connect() as conn:
            latest = conn.execute(
                """SELECT total_views, video_count, estimated_minutes_watched,
                          subscribers, fetched_at
                   FROM channel_stats_history
                   WHERE channel_id = ?
                   ORDER BY id DESC LIMIT 1""",
                (channel_id,),
            ).fetchone()
            if latest is not None:
                try:
                    same = int(latest["subscribers"] or -1) == int(subscribers)
                except (TypeError, ValueError):
                    same = False
                last_dt = _parse_dt(latest["fetched_at"])
                if same and last_dt and (now_dt - last_dt).total_seconds() < 600:
                    return False  # ya reflejado hace <10 min
            total_views = int((latest["total_views"] if latest else 0) or 0)
            video_count = int((latest["video_count"] if latest else 0) or 0)
            emw = float((latest["estimated_minutes_watched"] if latest else 0) or 0)
            conn.execute(
                """INSERT INTO channel_stats_history
                   (channel_id, subscribers, total_views, video_count,
                    estimated_minutes_watched, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    int(channel_id), int(subscribers), total_views, video_count,
                    emw, now_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
        db.set_system_state(
            SUBSCRIBERS_ORIGIN_KEY.format(slug=slug),
            json.dumps({
                "source": SOURCE,
                "subscribers": int(subscribers),
                "updated_at": _stamp(now_dt),
            }, ensure_ascii=False),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] no se pudo actualizar snapshot de subs: %s", slug, exc)
        return False


def _delegate_studio_stats(slug: str, account: str, uc: str, timeout_s: float) -> dict:
    """Camino agente egress para canales gestionados (fail-closed)."""
    try:
        from api.services.egress_delegation import egress_client_for
        client = egress_client_for(slug)
    except Exception:  # noqa: BLE001
        client = None
    if client is None:
        return {"delegated": False}
    try:
        data = client.browser_action(
            "studio_stats", account=account,
            params={"yt_channel_id": uc, "timeout_s": timeout_s},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] studio_stats vía gateway falló: %s", slug, exc)
        return {"delegated": True, "ok": False,
                "reason": "studio_stats vía gateway no disponible (fail-closed)"}
    if not isinstance(data, dict) or not data.get("ok"):
        err = (data or {}).get("error") if isinstance(data, dict) else None
        return {"delegated": True, "ok": False,
                "reason": f"studio_stats vía gateway no disponible (fail-closed): {err or 'sin detalle'}"}
    result = data.get("result") or {}
    return {"delegated": True, "ok": True, "result": result}


def collect_channel_studio_stats(
    db,
    channel_id: int | None = None,
    slug: str | None = None,
    *,
    channel: dict | None = None,
    timeout_s: float | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """Lee Studio para un canal y persiste el resultado (fail-open, nunca lanza).

    Devuelve un dict con ``available``, ``hours``, ``subscribers``,
    ``checked_at``, ``source='studio'``, ``url``, ``stale``, ``reason``.
    """
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    checked_at = _stamp(now_dt)
    timeout = float(timeout_s) if timeout_s is not None else default_timeout_s()

    result = {
        "available": False,
        "hours": None,
        "subscribers": None,
        "checked_at": checked_at,
        "source": SOURCE,
        "url": None,
        "stale": False,
        "reason": None,
        "delegated": False,
    }

    row = _channel_row(db, channel_id=channel_id, slug=slug, channel=channel)
    if not row:
        result["reason"] = "canal no encontrado"
        return result
    slug = str(row.get("slug") or slug or "").strip()
    channel_id = row.get("id", channel_id)
    account = str(row.get("google_account") or "").strip()
    uc = str(row.get("yt_channel_id") or "").strip()
    result["slug"] = slug
    result["channel_id"] = channel_id

    previous = _load_stored_entry(db, slug) or {}

    def _persist_failure(reason: str, url: str | None = None) -> dict:
        entry = dict(previous)
        entry.update({
            "hours": previous.get("hours"),
            "subscribers": previous.get("subscribers"),
            "checked_at": previous.get("checked_at"),
            "source": SOURCE,
            "available": False,
            "reason": str(reason)[:300],
            "last_attempt_at": checked_at,
            "url": url or previous.get("url"),
            "stale": is_stale(previous.get("checked_at"), now=now_dt),
        })
        entry.setdefault("hours", None)
        entry.setdefault("subscribers", None)
        _save_stored_entry(db, slug, entry, dry_run=dry_run)
        result.update({
            "available": False,
            "reason": reason,
            "hours": entry.get("hours"),
            "subscribers": entry.get("subscribers"),
            "checked_at": entry.get("checked_at"),
            "stale": entry.get("stale", False),
            "url": entry.get("url"),
        })
        logger.warning("[%s] Studio stats no disponible: %s", slug, str(reason)[:200])
        return result

    if not account:
        return _persist_failure("sin google_account")
    if not uc:
        return _persist_failure("sin yt_channel_id")

    # ── Delegación a agente egress (canal gestionado) ──
    delegation = _delegate_studio_stats(slug, account, uc, timeout)
    if delegation.get("delegated"):
        result["delegated"] = True
        if not delegation.get("ok"):
            return _persist_failure(delegation.get("reason") or "gateway no disponible")
        payload = delegation.get("result") or {}
        metrics = {
            "hours": payload.get("hours"),
            "subscribers": payload.get("subscribers"),
            "url": payload.get("url") or MONETIZATION_URL.format(uc=uc),
        }
        try:
            metrics["hours"] = float(metrics["hours"]) if metrics.get("hours") is not None else None
            metrics["subscribers"] = int(metrics["subscribers"]) if metrics.get("subscribers") is not None else None
        except (TypeError, ValueError):
            return _persist_failure("respuesta de gateway inválida")
    else:
        # ── Camino local: perfil de navegador por cuenta Google ──
        import pipeline.youtube_browser as yb

        profile_dir = Path(yb.TOKENS_DIR) / f"{account}_browser_profile"
        if not profile_dir.exists():
            return _persist_failure(f"perfil de navegador no encontrado ({account})")
        lock_file = profile_dir / "SingletonLock"
        if lock_file.exists():
            return _persist_failure(f"perfil {account} en uso por otro proceso")

        os.environ.setdefault("DISPLAY", ":99")
        browser = None
        opened = False
        metrics = {"hours": None, "subscribers": None, "url": None}
        try:
            browser = yb.get_browser(account)
            browser._ensure_browser()
            opened = True
            metrics = _scrape_studio_metrics(browser._context, uc, timeout)
        except TimeoutError as exc:
            return _persist_failure(f"timeout leyendo Studio: {exc}", url=None)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            low = msg.lower()
            if "timeout" in low or "timed out" in low:
                return _persist_failure(f"timeout leyendo Studio: {msg[:160]}")
            return _persist_failure(f"error leyendo Studio: {msg[:160]}")
        finally:
            if opened:
                try:
                    yb.close_browser(account)
                except Exception:  # noqa: BLE001
                    pass
            try:
                yb.cleanup_browser_thread()
            except Exception:  # noqa: BLE001
                pass

    hours = metrics.get("hours")
    subscribers = metrics.get("subscribers")
    url = metrics.get("url") or MONETIZATION_URL.format(uc=uc)

    if hours is None:
        reason = metrics.get("error") or "horas YPP no reconocidas en Studio"
        if subscribers is None and not metrics.get("error"):
            reason = "sin datos reconocibles en Studio (horas YPP y suscriptores)"
        return _persist_failure(reason, url=url)

    if subscribers is None:
        # Suscriptores es opcional: se conserva el último válido si lo había.
        subscribers = previous.get("subscribers")

    entry = dict(previous)
    entry.update({
        "hours": float(hours),
        "subscribers": int(subscribers) if subscribers is not None else None,
        "checked_at": checked_at,
        "source": SOURCE,
        "available": True,
        "reason": None,
        "last_attempt_at": checked_at,
        "url": url,
        "stale": False,
        "subscribers_source": SOURCE if metrics.get("subscribers") is not None else previous.get("subscribers_source"),
    })
    _save_stored_entry(db, slug, entry, dry_run=dry_run)

    # Estado del experimento (solo participantes; un canal ajeno NO se toca).
    try:
        from config import growth_experiment as ge
        if ge.is_participant(slug):
            from api.services import growth_controller as gc
            gc.set_ypp_hours(
                db, slug, float(hours), source=SOURCE,
                note="lectura automática YouTube Studio",
                available=True, reason=None,
                subscribers=int(subscribers) if subscribers is not None else None,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] no se pudo registrar YPP en el experimento: %s", slug, exc)

    # Snapshot de suscriptores (solo si el dato viene de Studio en esta lectura).
    if metrics.get("subscribers") is not None:
        updated = _apply_subscribers_snapshot(
            db, channel_id, slug, int(metrics["subscribers"]), now_dt, dry_run=dry_run
        )
        entry["subscribers_snapshot_updated"] = bool(updated)

    result.update({
        "available": True,
        "hours": float(hours),
        "subscribers": int(subscribers) if subscribers is not None else None,
        "checked_at": checked_at,
        "stale": False,
        "reason": None,
        "url": url,
    })
    return result
