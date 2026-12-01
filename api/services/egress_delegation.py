"""Delegación central del egress a YouTube hacia los agentes por cuenta.

Cualquier punto del server que vaya a contactar con YouTube/Google para un
canal DEBE pasar por aquí: si el canal es gestionado (política default-deny,
``config/egress_agents.json`` o la marca durable en DB), se delega al agente; si
no, se devuelve el comportamiento local (el canal actual, sin cambios).

Fail-closed: nunca se cae al camino local para un canal gestionado.
"""
from __future__ import annotations

import logging
import os
from typing import Callable, Optional

from api.services.egress_client import (
    EgressAgent,
    EgressAgentUnavailableError,
    get_egress_client,
    is_egress_managed,
)
from api.services.egress_registry import require_profile

logger = logging.getLogger(__name__)


def is_agent_mode() -> bool:
    """True dentro de un agente/gateway egress (único sitio con credenciales)."""
    return os.getenv("AUTOTUBE_AGENT_MODE", "").lower() in ("1", "true", "yes", "on")


def assert_local_yt_allowed(slug: Optional[str], feature: str) -> None:
    """Choke point de origen: un canal gestionado NO toca YouTube/Google en local.

    Se llama desde los puntos que de verdad abren red contra Google/YouTube
    (YouTubeUploader, get_browser, builders de la Data API). Dentro del agente
    (``AUTOTUBE_AGENT_MODE=1``) sí se permite: ahí es donde vive la credencial.

    Lanza ``EgressAgentUnavailableError`` (fail-closed): el llamador no debe
    reintentar por el camino local.
    """
    if not slug or is_agent_mode():
        return
    from api.services.egress_policy import requires_gateway

    if not requires_gateway(slug):
        return
    # Si el perfil está incompleto, el error debe ser explícito (fail-closed).
    require_profile(slug)
    raise EgressAgentUnavailableError(
        f"El canal '{slug}' es gestionado por un agente egress: '{feature}' no "
        f"puede ejecutarse en el servidor principal (filtraría su IP real). "
        f"Usa el gateway del canal."
    )


def egress_client_for(slug: str) -> Optional[EgressAgent]:
    """Devuelve el cliente del agente si el canal es gestionado, o None.

    Los callers:
        client = egress_client_for(slug)
        if client is not None:
            # delegar al agente
        else:
            # comportamiento local actual
    """
    return get_egress_client(slug)


def fail_closed_if_managed(slug: str, feature: str) -> None:
    """Fail-closed: lanza si un canal gestionado intenta egress local no delegado.

    Mientras un camino de egress (stats, playlists, comentarios, metadata...) no
    esté aún delegado al agente, para un canal GESTIONADO se BLOQUEA con un
    error claro en lugar de filtrar la IP del server. Cuando ese camino se delegue
    en un incremento posterior, esta guardia se retira de esa llamada.

    Dentro del agente (``AUTOTUBE_AGENT_MODE=1``) no bloquea: es el único sitio
    con credenciales y el que debe ejecutar la operación real.
    """
    if not slug or is_agent_mode():
        return
    if is_egress_managed(slug):
        # Si el perfil está incompleto, el error debe ser explícito (fail-closed).
        require_profile(slug)
        raise EgressAgentUnavailableError(
            f"El canal '{slug}' es gestionado por un agente egress y '{feature}' "
            f"aún no está delegado — egress local bloqueado (fail-closed). "
            f"Migrar '{feature}' a delegación vía agente o pausar el canal."
        )


def browser_action(slug: str, action: str, account: str = "",
                   params: Optional[dict] = None,
                   local_fn: Optional[Callable[[], dict]] = None) -> dict:
    """Ejecuta una acción de navegador delegando al agente si es gestionado.

    - Canal gestionado: delega ``action`` al agente (local_fn NO se ejecuta).
    - Canal no gestionado: ejecuta ``local_fn`` (comportamiento actual).

    Si el canal es gestionado y el agente no responde, lanza
    ``EgressAgentUnavailableError`` (fail-closed) — nunca cae a local.
    """
    client = get_egress_client(slug)
    if client is not None:
        return client.browser_action(action, account=account, params=params or {})
    if local_fn is None:
        return {"ok": False, "error": "no hay camino local definido"}
    return local_fn()
