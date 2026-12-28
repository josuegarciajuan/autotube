"""Reddit — compatibilidad sin evasión.

El acceso a Reddit está bloqueado desde el servidor (429/403) y el motor NO usa
mirrors de terceros, proxies residenciales ni cuentas alternativas para
eludirlo. Este conector existe solo para declarar el estado BLOCKED de forma
explícita: cualquier llamada falla sin realizar ninguna petición de red.
"""

from __future__ import annotations

from pipeline.ideas import contract


@contract.register_connector
class RedditConnector(contract.SourceConnector):
    source_key = "reddit"
    connector_version = "1.0.0-blocked"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.SOCIAL_DISCOVERY,
            discover=True,
            requires_credentials=True,
            rights_policy="disabled_until_authorized_access",
        )

    def discover(self, ctx: contract.SourceContext, cursor=None) -> contract.DiscoveryBatch:
        raise contract.SourceBlocked("Reddit: acceso no disponible; conector suspendido (cero peticiones)")

    def probe(self, ctx: contract.SourceContext) -> contract.ProbeResult:
        return contract.ProbeResult(ok=False, status=contract.BLOCKED,
                                    message="Reddit bloqueado; conector suspendido", details={"requests": 0})
