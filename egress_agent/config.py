"""Configuración del agente egress (cargada por cuenta en cada VPS).

El agente se ejecuta con una sola cuenta Google a la vez (una VPS por cuenta),
así que la config es un único objeto con los paths y credenciales de ESA cuenta.

Fuentes de config (por orden de prioridad):
    1. Fichero JSON (--config <path>) — recomendado para despliegue.
    2. Variables de entorno (AGENT_*).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class AgentConfig:
    """Configuración de un agente egress para una cuenta Google."""

    # ── Identidad ───────────────────────────────────────────────
    slug: str = ""                     # slug del canal (canal6, canal7, ...)
    google_account: str = ""           # cuenta Google (traza perfiles/tokens)
    egress_label: str = ""             # etiqueta UI (p. ej. "IP1-ES")
    auth_token: str = ""               # token secreto que valida el server principal
    expected_ip: str = ""              # IP residencial esperada (58.68.169.25)
    egress_verify: bool = True         # verificación de egress por operación (fail-closed)

    # ── Paths (relativos a la raíz del repo o absolutos) ────────
    project_root: str = ""             # raíz del repo autotube en la VPS
    client_secret_path: str = ""       # client_secret_{slug}.json
    token_pickle_path: str = ""        # {slug}.pickle (OAuth Data API)
    browser_profile_dir: str = ""      # perfil persistente del navegador
    browser_session_path: str = ""     # snapshot storage_state (opcional)

    # ── Huella de navegador por cuenta (opcional) ───────────────
    fingerprint: dict = field(default_factory=dict)

    # ── Servidor ────────────────────────────────────────────────
    host: str = "0.0.0.0"
    port: int = 9101
    max_body_mb: int = 4096            # límite subida multipart (MB)

    # ── Staging (recibir vídeo → subir → borrar) ────────────────
    # El gateway recibe el mp4, lo sube y el server pide /cleanup. Además se
    # purga por TTL y se rechaza si el disco libre baja del mínimo.
    staging_dir: str = ""              # default: <project_root>/output/vps_staging
    staging_max_gb: float = 5.0        # cuota por canal
    staging_ttl_hours: int = 6         # purga de ficheros huérfanos
    min_free_gb: float = 2.0           # no aceptar staging por debajo de esto
    state_dir: str = ""                # ledger idempotente (default: <staging>/../state)

    # ── Gobierno de recursos del nodo (compartido entre contenedores) ──
    # Un nodo con 2 cores no puede sostener dos Chromium a la vez: la acción
    # de navegador toma un flock compartido y, si la RAM disponible del host
    # cae por debajo del umbral, se rechaza (reintentable, nunca fallback local).
    chromium_lock_path: str = ""       # p. ej. /shared/chromium.lock (volumen común)
    chromium_lock_timeout_s: int = 900
    min_available_mb: int = 0          # 0 = sin guardia de memoria

    # ── Proxy Playwright opcional (si NO se usa túnel a nivel de SO) ──
    # Si la VPS enruta su salida a nivel de sistema, esto debe dejarse vacío.
    playwright_proxy: dict = field(default_factory=dict)

    # ── Proxy upstream SOCKS5 para TODO el tráfico del agente ──
    # p. ej. "socks5h://100.76.30.118:1080" (proxy residencial del hotel).
    # Si está definido, API/requests/yt-dlp/Playwright salen por él (fail-closed).
    upstream_proxy: str = ""

    # ── Resolver ────────────────────────────────────────────────

    def resolve_paths(self) -> "AgentConfig":
        """Resuelve rutas relativas contra project_root (raíz del repo)."""
        root = Path(self.project_root) if self.project_root else Path(__file__).resolve().parent.parent
        base = root if root.is_absolute() else Path.cwd() / root

        def _abs(p: str, default: str) -> Path:
            if p:
                q = Path(p)
                return q if q.is_absolute() else base / q
            return base / default

        self.client_secret_path = str(_abs(self.client_secret_path, f"config/client_secret_{self.slug}.json"))
        self.token_pickle_path = str(_abs(self.token_pickle_path, f"tokens/{self.slug}.pickle"))
        self.browser_profile_dir = str(_abs(self.browser_profile_dir, f"tokens/{self.google_account or self.slug}_browser_profile"))
        self.browser_session_path = str(_abs(self.browser_session_path, f"tokens/{self.google_account or self.slug}_browser_session.json"))
        self.staging_dir = str(_abs(self.staging_dir, "output/vps_staging"))
        if self.state_dir:
            self.state_dir = str(_abs(self.state_dir, "state"))
        else:
            self.state_dir = str(Path(self.staging_dir).parent / "state")
        self.project_root = str(base)
        return self

    @classmethod
    def from_json(cls, path: str) -> "AgentConfig":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cfg = cls(**{k: v for k, v in data.items()
                     if k in cls.__dataclass_fields__})
        return cfg.resolve_paths()

    @classmethod
    def from_env(cls) -> "AgentConfig":
        def _g(name: str, default: str = "") -> str:
            return os.getenv(name, default)

        fingerprint = {}
        raw_fp = _g("AGENT_FINGERPRINT")
        if raw_fp:
            try:
                fingerprint = json.loads(raw_fp)
            except json.JSONDecodeError:
                fingerprint = {}

        proxy = {}
        raw_proxy = _g("AGENT_PLAYWRIGHT_PROXY")
        if raw_proxy:
            try:
                proxy = json.loads(raw_proxy)
            except json.JSONDecodeError:
                proxy = {}

        cfg = cls(
            slug=_g("AGENT_SLUG"),
            google_account=_g("AGENT_GOOGLE_ACCOUNT"),
            egress_label=_g("AGENT_EGRESS_LABEL"),
            auth_token=_g("AGENT_AUTH_TOKEN"),
            # Bug fix: expected_ip se omitía en from_env() y todo quedaba
            # bloqueado por fail-closed (o peor, sin verificar). Es obligatorio.
            expected_ip=_g("AGENT_EXPECTED_IP"),
            egress_verify=_g("AGENT_EGRESS_VERIFY", "true").lower() in ("1", "true", "yes"),
            project_root=_g("AGENT_PROJECT_ROOT"),
            client_secret_path=_g("AGENT_CLIENT_SECRET_PATH"),
            token_pickle_path=_g("AGENT_TOKEN_PICKLE_PATH"),
            browser_profile_dir=_g("AGENT_BROWSER_PROFILE_DIR"),
            browser_session_path=_g("AGENT_BROWSER_SESSION_PATH"),
            fingerprint=fingerprint,
            host=_g("AGENT_HOST", "0.0.0.0"),
            port=int(_g("AGENT_PORT", "9101")),
            max_body_mb=int(_g("AGENT_MAX_BODY_MB", "4096")),
            staging_dir=_g("AGENT_STAGING_DIR"),
            staging_max_gb=float(_g("AGENT_STAGING_MAX_GB", "5")),
            staging_ttl_hours=int(_g("AGENT_STAGING_TTL_HOURS", "6")),
            min_free_gb=float(_g("AGENT_MIN_FREE_GB", "2")),
            state_dir=_g("AGENT_STATE_DIR"),
            chromium_lock_path=_g("AGENT_CHROMIUM_LOCK"),
            chromium_lock_timeout_s=int(_g("AGENT_CHROMIUM_LOCK_TIMEOUT_S", "900")),
            min_available_mb=int(_g("AGENT_MIN_AVAILABLE_MB", "0")),
            playwright_proxy=proxy,
            upstream_proxy=_g("AGENT_UPSTREAM_PROXY").strip(),
        )
        return cfg.resolve_paths()
