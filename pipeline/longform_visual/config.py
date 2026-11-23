"""Opt-in configuration for the P01.2 long-form visual boundary.

Activation rules (all explicit):
* Default: disabled.
* Channel strategy key ``MEDIA_STRATEGY["longform_visual_optin"]`` may enable it
  for that channel (explicit configuration, not environment).
* Environment route requires BOTH an explicit truthy ``LONGFORM_VISUAL_OPTIN``
  AND the current job id listed in ``LONGFORM_VISUAL_JOB_IDS``. Setting the
  variable is not enough, and an explicit falsy value acts as a kill-switch.

No other existing flag (MEDIA_SELECTOR / P02 / P04 / P05) is reused or changed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

OPTIN_ENV = "LONGFORM_VISUAL_OPTIN"
JOB_IDS_ENV = "LONGFORM_VISUAL_JOB_IDS"
JOB_ID_ENV = "AUTOTUBE_JOB_ID"
LONGFORM_VISUAL_CONFIG_KEY = "longform_visual_optin"

# Activation provenance, useful for logs/audit. Never a channel slug.
ACTIVATION_DEFAULT = "default_off"
ACTIVATION_STRATEGY = "strategy_optin"
ACTIVATION_ENV_JOB = "env_job_optin"
ACTIVATION_ENV_DISABLED = "env_job_disabled"
ACTIVATION_ENV_INVALID = "env_invalid_value"
ACTIVATION_ENV_MISSING_JOB = "env_missing_job_id"
ACTIVATION_ENV_MISSING_SCOPE = "env_missing_job_scope"
ACTIVATION_ENV_JOB_NOT_ALLOWED = "env_job_not_allowed"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})


def _as_bool(value: Any) -> bool | None:
    """Strict boolean parse; ``None`` means "not explicitly set/invalid"."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


def job_ids_from_env(env: Mapping[str, str] | None = None) -> set[str]:
    """Return the configured job allowlist (empty means "no scope")."""
    source = os.environ if env is None else env
    raw = str(source.get(JOB_IDS_ENV, "") or "")
    return {token.strip() for token in raw.split(",") if token.strip()}


@dataclass(frozen=True)
class LongformVisualConfig:
    """Resolved opt-in state for one generation."""

    enabled: bool = False
    activation: str = ACTIVATION_DEFAULT
    job_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "activation": str(self.activation),
            "job_id": str(self.job_id),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "LongformVisualConfig":
        data = dict(payload or {})
        return cls(
            enabled=bool(data.get("enabled", False)),
            activation=str(data.get("activation") or ACTIVATION_DEFAULT),
            job_id=str(data.get("job_id") or ""),
        )


def resolve_longform_visual_config(
    media_strategy: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    job_id: str | int | None = None,
) -> LongformVisualConfig:
    """Resolve the opt-in state without touching any global/cached config.

    Precedence: explicit environment (job-scoped) > channel strategy key >
    default OFF. The environment is fail-closed: an unrecognised value never
    enables the flow.
    """
    source = os.environ if env is None else env
    strategy = dict(media_strategy or {})
    current_job = str(job_id or source.get(JOB_ID_ENV, "") or "").strip()

    raw_master = source.get(OPTIN_ENV)
    if raw_master is not None:
        master = _as_bool(raw_master)
        if master is None:
            return LongformVisualConfig(False, ACTIVATION_ENV_INVALID, current_job)
        if not master:
            return LongformVisualConfig(False, ACTIVATION_ENV_DISABLED, current_job)
        if not current_job:
            return LongformVisualConfig(False, ACTIVATION_ENV_MISSING_JOB, current_job)
        scope = job_ids_from_env(source)
        if not scope:
            return LongformVisualConfig(False, ACTIVATION_ENV_MISSING_SCOPE, current_job)
        if current_job not in scope:
            return LongformVisualConfig(False, ACTIVATION_ENV_JOB_NOT_ALLOWED, current_job)
        return LongformVisualConfig(True, ACTIVATION_ENV_JOB, current_job)

    if _as_bool(strategy.get(LONGFORM_VISUAL_CONFIG_KEY)) is True:
        return LongformVisualConfig(True, ACTIVATION_STRATEGY, current_job)

    return LongformVisualConfig(False, ACTIVATION_DEFAULT, current_job)
