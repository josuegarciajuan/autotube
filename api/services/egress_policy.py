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

# Canales que siguen usando la IP del servidor principal. Es una lista CERRADA
# en código: no se puede reducir desde configuración, solo ampliar.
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
    """Slugs con egress local permitido.

    La lista de código manda: el entorno solo puede AMPLIARLA (canales legacy
    añadidos a mano en un despliegue concreto), nunca reducirla.
    """
    extra = os.getenv(ENV_LOCAL_CHANNELS, "")
    if not extra.strip():
        return LEGACY_LOCAL_CHANNELS
    added = {s.strip() for s in extra.split(",") if s.strip()}
    return frozenset(LEGACY_LOCAL_CHANNELS | added)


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
    """``must_use_gateway`` limitado a identificadores que SON canales nuestros.

    Evita falsos positivos cuando un caller pasa una etiqueta de cuenta Google
    (p. ej. ``YouTubeUploader("tracatrack")``) en lugar del slug del canal.
    Un canal nuevo existe en la DB desde que se crea, así que el default-deny
    se mantiene: en cuanto es un canal, exige gateway.
    """
    return must_use_gateway(slug) and known_channel(slug)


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
    except Exception:  # noqa: BLE001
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
