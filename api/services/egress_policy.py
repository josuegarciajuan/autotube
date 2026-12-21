"""Política única de egress por canal — DEFAULT-DENY por grupos.

Regla dura
----------
Solo los canales de ``LEGACY_LOCAL_CHANNELS`` pueden hablar con YouTube/Google
desde la IP del servidor principal. **Cualquier otro slug es gestionado por
construcción**: si no tiene gateway, IP esperada y credenciales en el nodo, no
puede operar (fail-closed). Un canal nuevo nace aislado aunque nadie se acuerde
de marcarlo en la DB o en ``config/egress_agents.json``.

Grupos
------
Cada canal gestionado pertenece a un grupo (una IP de salida / una cuenta de
salida). Los canales de grupos distintos **nunca** se interrelacionan (cross
promotion, colaboraciones, playlists cruzadas, comentarios, enlaces). El grupo
``legacy`` agrupa a los canales que siguen saliendo por la IP del servidor.

Este módulo no abre la DB ni la red a nivel de módulo: se importa desde el
servidor principal, desde los workers y desde tests sin efectos secundarios.
Las lecturas de DB/registro son perezosas y con fallback explícito.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# Canales que siguen usando la IP del servidor principal. Lista CERRADA en
# código e inmutable: ni la DB, ni el registro, ni el entorno pueden ampliarla.
LEGACY_LOCAL_CHANNELS = frozenset({"canal2", "canal3", "canal4", "canal5", "test"})

LEGACY_GROUP = "legacy"
DEFAULT_GROUP = "A"

# IPs públicas del servidor principal. Un canal gestionado NUNCA puede tener
# una de estas como ``expected_ip`` (sería un aislamiento falso).
DEFAULT_SERVER_IPS = frozenset({"92.113.151.136"})

ENV_LOCAL_CHANNELS = "AUTOTUBE_EGRESS_LOCAL_CHANNELS"
ENV_SERVER_IPS = "AUTOTUBE_SERVER_IPS"


class EgressIsolationError(RuntimeError):
    """Intento de interrelacionar canales de grupos de egress distintos."""


def _norm(slug: Optional[str]) -> str:
    return (slug or "").strip()


def local_channels() -> frozenset[str]:
    """Slugs con egress local permitido (lista cerrada).

    ``AUTOTUBE_EGRESS_LOCAL_CHANNELS`` se ignora deliberadamente: permitir
    ampliar la allowlist desde el entorno era un bypass del default-deny.
    Si alguien la define, queda traza en el log pero no cambia la política.
    """
    extra = os.getenv(ENV_LOCAL_CHANNELS, "").strip()
    if extra:
        logger.critical(
            "egress_policy: %s ignorada (%r); la allowlist legacy es inmutable",
            ENV_LOCAL_CHANNELS, extra,
        )
    return LEGACY_LOCAL_CHANNELS


def is_legacy_account(identifier: Optional[str]) -> bool:
    """True solo si *identifier* es la cuenta de un canal legacy conocido.

    Mantiene compatibilidad con callers históricos que pasan la etiqueta de
    cuenta (``tracatrack``) en lugar del slug. Un fallo de DB/registro NO se
    interpreta como legacy: ante la duda, se exige gateway.
    """
    ident = _norm(identifier)
    if not ident:
        return False
    legacy = LEGACY_LOCAL_CHANNELS
    try:
        for row in _db_channels():
            if not isinstance(row, dict):
                continue
            if _norm(row.get("slug")) not in legacy:
                continue
            if ident in (_norm(row.get("google_account")),
                         _norm(row.get("egress_account"))):
                return True
        for slug, entry in (_safe_agents() or {}).items():
            if not isinstance(entry, dict) or _norm(slug) not in legacy:
                continue
            if ident == _norm(entry.get("google_account")):
                return True
    except Exception as exc:  # noqa: BLE001 — ante duda, NO legacy
        logger.critical("egress_policy: identidad legacy no verificable (%s): %s",
                        ident, exc)
        return False
    return False


def is_legacy_local(slug: Optional[str]) -> bool:
    """True si el canal puede salir por la IP del servidor principal."""
    return _norm(slug) in local_channels()


def must_use_gateway(slug: Optional[str]) -> bool:
    """True si TODA interacción con YouTube/Google debe pasar por su gateway.

    Sin slug no hay contexto de canal: se devuelve ``False`` para no romper
    lecturas genéricas (RSS público, investigación SEO), y los choke points que
    sí conocen el canal (uploader, navegador) lo exigen explícitamente.
    """
    s = _norm(slug)
    return bool(s) and not is_legacy_local(s)


def requires_gateway(slug: Optional[str]) -> bool:
    """True para todo identificador no legacy, sin depender de DB/registro.

    Default-deny duro: si DB y registro fallan a la vez, un canal nuevo NO
    puede degradar a local. La única excepción es la etiqueta de cuenta de un
    canal legacy (compatibilidad histórica); si esa identidad no se puede
    verificar, también se exige gateway (fail-closed).
    """
    if not must_use_gateway(slug):
        return False
    return not is_legacy_account(slug)


def server_ips() -> frozenset[str]:
    """IPs públicas del servidor principal (nunca válidas como expected_ip)."""
    extra = os.getenv(ENV_SERVER_IPS, "")
    if not extra.strip():
        return DEFAULT_SERVER_IPS
    return frozenset(DEFAULT_SERVER_IPS | {s.strip() for s in extra.split(",") if s.strip()})


def is_server_ip(ip: Optional[str]) -> bool:
    return _norm(ip) in server_ips()


def _registry_entry(slug: str) -> dict:
    try:
        from api.services.egress_registry import _load_agents

        entry = (_load_agents() or {}).get(slug) or {}
        return entry if isinstance(entry, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.critical("egress_policy: registro no disponible para %s: %s",
                        slug, exc)
        return {}


def _db_row(slug: str) -> Optional[dict]:
    try:
        from database.db_extended import ExtendedDatabase

        return ExtendedDatabase().get_channel_by_slug(slug)
    except Exception:  # noqa: BLE001
        return None


def group_of(slug: Optional[str], db_row: Optional[dict] = None) -> str:
    """Grupo de egress del canal. ``legacy`` para los canales del servidor."""
    s = _norm(slug)
    if not s:
        return LEGACY_GROUP
    if is_legacy_local(s):
        return LEGACY_GROUP
    entry = _registry_entry(s)
    row = db_row if db_row is not None else _db_row(s)
    group = (
        (entry.get("group") or "")
        or ((row or {}).get("egress_group") or "")
        or DEFAULT_GROUP
    )
    return _norm(group) or DEFAULT_GROUP


def account_of(slug: Optional[str], db_row: Optional[dict] = None) -> str:
    """Cuenta Google del canal (etiqueta de la cuenta de salida)."""
    s = _norm(slug)
    if not s:
        return ""
    entry = _registry_entry(s)
    row = db_row if db_row is not None else _db_row(s)
    return _norm(
        (entry.get("google_account") or "")
        or ((row or {}).get("egress_account") or "")
        or ((row or {}).get("google_account") or "")
    )


def known_channel(slug: Optional[str]) -> bool:
    """True si el slug corresponde a un canal nuestro (DB, registro o legacy)."""
    s = _norm(slug)
    if not s:
        return False
    if s in local_channels():
        return True
    if _registry_entry(s):
        return True
    return _db_row(s) is not None


def _db_channels() -> list[dict]:
    """Todas las filas de canales (aislado para poder testear)."""
    try:
        from database.db_extended import ExtendedDatabase

        db = ExtendedDatabase()
        with db._connect() as conn:
            rows = conn.execute(
                "SELECT slug, google_account, egress_account, egress_group, "
                "egress_managed FROM channels"
            ).fetchall()
        out = []
        for r in rows:
            try:
                out.append({k: r[k] for k in r.keys()})
            except AttributeError:
                out.append(dict(r) if isinstance(r, dict) else {})
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("egress_policy: no se pudo listar canales: %s", exc)
        return []


def account_slugs(account: Optional[str]) -> set[str]:
    """Slugs cuyo ``google_account``/``egress_account`` coincide con *account*.

    Se usa para los choke points que reciben una cuenta (no un slug), como el
    navegador de YouTube Studio.
    """
    acc = _norm(account)
    if not acc:
        return set()
    found: set[str] = set()
    for row in _db_channels():
        if not isinstance(row, dict):
            continue
        slug = _norm(row.get("slug"))
        if not slug:
            continue
        if acc in (_norm(row.get("google_account")), _norm(row.get("egress_account"))):
            found.add(slug)
    for slug, entry in (_safe_agents() or {}).items():
        if isinstance(entry, dict) and _norm(entry.get("google_account")) == acc:
            found.add(str(slug))
    return found


def managed_account_slug(account: Optional[str]) -> str:
    """Slug gestionado asociado a una cuenta Google, o "" si no hay ninguno."""
    for slug in sorted(account_slugs(account)):
        if requires_gateway(slug):
            return slug
    return ""


def _safe_agents() -> dict:
    try:
        from api.services.egress_registry import _load_agents

        return _load_agents() or {}
    except Exception:  # noqa: BLE001
        return {}


def assert_isolated_pair(a: Optional[str], b: Optional[str], action: str = "") -> None:
    """Impide interrelacionar dos canales de grupos de egress distintos.

    Solo se aplica cuando **ambos** slugs son canales nuestros: un colaborador
    externo o un vídeo de terceros no tiene grupo y no se bloquea.
    """
    sa, sb = _norm(a), _norm(b)
    if not sa or not sb:
        return
    if sa == sb:
        return
    if not (known_channel(sa) and known_channel(sb)):
        return
    ga, gb = group_of(sa), group_of(sb)
    if ga != gb:
        raise EgressIsolationError(
            f"'{sa}' (grupo {ga}) y '{sb}' (grupo {gb}) pertenecen a grupos de "
            f"egress distintos y no pueden interrelacionarse"
            + (f" en '{action}'" if action else "")
            + ". Aislamiento por IP/cuenta roto (fail-closed)."
        )


def channel_of_db_video(video_id: Optional[int]) -> str:
    """Slug del canal dueño de un vídeo largo de la DB ("" si no se sabe)."""
    try:
        vid = int(video_id) if video_id is not None else 0
    except (TypeError, ValueError):
        return ""
    if not vid:
        return ""
    try:
        from database.db_extended import ExtendedDatabase

        db = ExtendedDatabase()
        with db._connect() as conn:
            row = conn.execute(
                "SELECT c.slug FROM videos v JOIN channels c ON c.id = v.channel_id "
                "WHERE v.id = ?",
                (vid,),
            ).fetchone()
        return _norm(row["slug"]) if row and row["slug"] else ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("egress_policy: channel_of_db_video(%s): %s", video_id, exc)
        return ""


def channel_of_yt_video(yt_id: Optional[str]) -> str:
    """Slug dueño de un vídeo largo o short nuestro (vacío si es externo/desconocido)."""
    yt = _norm(yt_id)
    if not yt:
        return ""
    try:
        from database.db_extended import ExtendedDatabase

        with ExtendedDatabase()._connect() as conn:
            row = conn.execute(
                "SELECT c.slug FROM videos v JOIN channels c ON c.id = v.channel_id "
                "WHERE v.yt_video_id = ? LIMIT 1", (yt,),
            ).fetchone()
            if row and row["slug"]:
                return _norm(row["slug"])
            row = conn.execute(
                "SELECT c.slug FROM shorts s JOIN channels c ON c.id = s.channel_id "
                "WHERE s.youtube_id = ? LIMIT 1", (yt,),
            ).fetchone()
            return _norm(row["slug"]) if row and row["slug"] else ""
    except Exception as exc:  # noqa: BLE001
        logger.critical("egress_policy: no se pudo resolver dueño de yt_id=%s: %s",
                        yt, exc)
        return ""


def channel_of_yt_playlist(yt_playlist_id: Optional[str]) -> str:
    """Slug dueño de una playlist cacheada nuestra (vacío si externa/desconocida)."""
    pid = _norm(yt_playlist_id)
    if not pid:
        return ""
    try:
        from database.db_extended import ExtendedDatabase

        with ExtendedDatabase()._connect() as conn:
            row = conn.execute(
                "SELECT c.slug FROM youtube_playlists yp "
                "JOIN channels c ON c.id = yp.channel_id "
                "WHERE yp.yt_playlist_id = ? LIMIT 1", (pid,),
            ).fetchone()
            return _norm(row["slug"]) if row and row["slug"] else ""
    except Exception as exc:  # noqa: BLE001
        logger.critical("egress_policy: no se pudo resolver dueño de playlist %s: %s",
                        pid, exc)
        return ""


def assert_relationship_allowed(actor: Optional[str], target: Optional[str],
                                action: str = "") -> None:
    """Guardia global de relaciones entre canales propios de grupos distintos."""
    assert_isolated_pair(actor, target, action)


def describe(slug: Optional[str]) -> dict:
    """Resumen de la política para un canal (para el panel y la verificación)."""
    s = _norm(slug)
    return {
        "slug": s,
        "legacy_local": is_legacy_local(s),
        "must_use_gateway": must_use_gateway(s),
        "group": group_of(s),
        "account": account_of(s),
    }
