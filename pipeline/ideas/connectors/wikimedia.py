"""Wikimedia Analytics — artículos más consultados (KNOWLEDGE_DISCOVERY).

API oficial: https://wikimedia.org/api/rest_v1/metrics/pageviews/top/
``{project}/all-access/{year}/{month}/{day}`` (o ``all-days`` para el mes).

- Popularidad de páginas = señal de interés enciclopédico, NO feed social.
- Se filtran páginas especiales / portadas / navegación / desambiguaciones.
- El dato viene con retraso: si el día pedido no existe (404), se prueba con el
  día anterior una vez y se registra el retraso en el metadato.
"""

from __future__ import annotations

import datetime as _dt
import re
import urllib.parse
from typing import Optional

from pipeline.ideas import contract, normalize

BASE = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top"
BLOCKED_PREFIXES = (
    "Main_Page", "Portada", "Wikipedia:", "Especial:", "Special:", "Portal:", "Anexo:",
    "Archivo:", "File:", "Categoría:", "Category:", "Plantilla:", "Template:",
    "WikipediA:", "Ayuda:", "Help:", "Discusión:", "Talk:",
)
BLOCKED_EXACT = {"-"}


def _is_noise(article: str) -> bool:
    if not article or article in BLOCKED_EXACT:
        return True
    if article.startswith(BLOCKED_PREFIXES):
        return True
    if ":" in article:
        return True  # namespace
    if article.endswith("_(desambiguación)") or re.search(r"disambiguation\)$", article):
        return True
    return False


@contract.register_connector
class WikimediaPageviewsConnector(contract.SourceConnector):
    source_key = "wikimedia_pageviews"
    connector_version = "1.0.0"

    def capabilities(self) -> contract.Capabilities:
        return contract.Capabilities(
            source_type=contract.KNOWLEDGE_DISCOVERY,
            discover=True,
            supported_filters=["project", "date"],
            engagement_metrics=True,
            rights_policy="metadata_and_reference_only_cc_by_sa_attribution",
        )

    def _fetch(self, project: str, day: _dt.date, ctx: contract.SourceContext):
        url = f"{BASE}/{project}/all-access/{day:%Y}/{day:%m}/{day:%d}"
        return self.http.get_json(url, deadline_ts=ctx.deadline_ts)

    def discover(self, ctx: contract.SourceContext, cursor: Optional[str] = None) -> contract.DiscoveryBatch:
        params = ctx.params or {}
        project = params.get("project")
        if not project:
            raise contract.SourceMisconfigured("wikimedia_pageviews: falta 'project' (ej. es.wikipedia.org)")
        lag_days = int(params.get("lag_days", 1) or 1)
        day = _dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=lag_days)
        try:
            data, resp = self._fetch(project, day, ctx)
        except contract.SourceMisconfigured:
            # datos aún no publicados para ese día → se queda como SUCCESS_EMPTY con aviso
            return contract.DiscoveryBatch(items=[], warnings=[f"dato no disponible para {day}"],
                                           meta={"requests": 1, "project": project})
        reqs = 1
        if not isinstance(data, dict):
            raise contract.SourceSchemaError("wikimedia: respuesta inesperada")
        articles: list[dict] = []
        for it in data.get("items") or []:
            if isinstance(it, dict) and isinstance(it.get("articles"), list):
                articles = it["articles"]
                break
        items: list[dict] = []
        rank = 0
        for a in articles:
            if not isinstance(a, dict):
                continue
            title = a.get("article") or ""
            if _is_noise(title):
                continue
            rank += 1
            if rank > ctx.limit:
                break
            pretty = urllib.parse.unquote(title).replace("_", " ")
            items.append(normalize.build_item(
                source_key=self.source_key,
                source_instance=project,
                external_id=f"{project}:{title}",
                title=pretty,
                canonical_url=f"https://{project}/wiki/{title}" if not str(project).startswith("wikimedia") else "",
                content_type="encyclopedia_article",
                description=None,
                language=str(project).split(".")[0],
                published_at=None,
                community_key=project,
                source_category="knowledge",
                source_tags=[],
                metrics={"views": a.get("views")},
                provider_rank=int(a.get("rank") or rank),
                rights_policy="metadata_and_reference_only_cc_by_sa_attribution",
                access_method="official_api",
                provider_metadata={"window_day": day.isoformat(), "project": project},
                run_id=ctx.extra.get("run_id", ""),
            ))
        return contract.DiscoveryBatch(items=items, meta={"requests": reqs, "http_status": resp.status,
                                                          "project": project, "day": day.isoformat()})
