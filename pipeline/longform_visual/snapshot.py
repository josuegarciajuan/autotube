"""Immutable per-generation snapshot of the long-form visual configuration.

The snapshot is built once at the start of a generation, deep-copied and
frozen, and persisted in the existing ``videos.checkpoint_data`` JSON (no DB
migration). Resumed generations restore the stored snapshot and never
re-resolve the opt-in, so flipping flags later cannot alter a running or
resumed generation.

Only an allowlist of visual/media fields is stored, and any key that looks
like a credential is dropped. The snapshot is therefore safe to serialise.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from .config import resolve_longform_visual_config

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_CHECKPOINT_KEY = "visual_snapshot"

# Only visual/media-relevant, non-secret fields. Anything else stays out.
SNAPSHOT_VISUAL_FIELDS = (
    "VISUAL_VERIFY_MODE",
    "VISUAL_VERIFY_MAX_CANDIDATES",
    "ASSET_DECISION_LOG_ENABLED",
    "KEN_BURNS_ZOOM_MIN",
    "KEN_BURNS_ZOOM_MAX",
    "KEN_BURNS_STATIC_PROBABILITY",
    "KEN_BURNS_MOTION_FACTOR",
    "KEN_BURNS_ZOOM_FACTOR",
    "SCENE_SYNC_TOLERANCE_SEC",
    "SCENE_DURATION_MIN",
    "SCENE_DURATION_MAX",
    "IMAGE_SCENE_DURATION_MIN",
    "IMAGE_SCENE_DURATION_MAX",
    "VIDEO_SCENE_DURATION_MIN",
    "VIDEO_SCENE_DURATION_MAX",
    "LONGFORM_IMAGE_SCENE_DURATION_MIN",
    "LONGFORM_IMAGE_SCENE_DURATION_MAX",
    "LONGFORM_VIDEO_SCENE_DURATION_MIN",
    "LONGFORM_VIDEO_SCENE_DURATION_MAX",
    "IMAGE_PROCESSING_DISABLED",
)

_SENSITIVE_HINTS = (
    "PASSWORD",
    "SECRET",
    "TOKEN",
    "COOKIE",
    "CREDENTIAL",
    "PRIVATE",
    "APIKEY",
    "API_KEY",
)
_SENSITIVE_ALLOWLIST = frozenset({"API_KEY_ENV"})


class VisualSnapshotError(ValueError):
    """Raised when a snapshot cannot be built or restored safely."""


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _is_sensitive_key(key: Any) -> bool:
    upper = str(key).upper()
    if upper in _SENSITIVE_ALLOWLIST:
        return False
    return any(hint in upper for hint in _SENSITIVE_HINTS)


def _sanitise(value: Any) -> Any:
    """Deep-copy mappings/lists, dropping credential-looking keys."""
    if isinstance(value, Mapping):
        return {
            str(key): _sanitise(item)
            for key, item in value.items()
            if not _is_sensitive_key(key)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitise(item) for item in value]
    return copy.deepcopy(value)


def _raw_get(config: Any, name: str, default: Any = None) -> Any:
    """Read a config field from a SimpleNamespace, mapping or module."""
    if config is None:
        return default
    if isinstance(config, Mapping):
        if name in config:
            return config[name]
        lowered = name.lower()
        for key, value in config.items():
            if str(key).lower() == lowered:
                return value
        return default
    for attribute in (name, name.lower()):
        if hasattr(config, attribute):
            return getattr(config, attribute)
    return default


def _resolve_contractual_flags(
    media_strategy: Mapping[str, Any],
    env: Mapping[str, str],
) -> dict[str, str]:
    """Resolve the four contractual flags without enabling or changing them."""
    selector = env.get("MEDIA_SELECTOR", media_strategy.get("media_selector", "legacy"))
    visual_mode = env.get(
        "P02_VISUAL_MODE",
        media_strategy.get("visual_mode", media_strategy.get("media_visual_mode", "off")),
    )
    return {
        "MEDIA_SELECTOR": str(selector or "legacy").strip().lower(),
        "P02_VISUAL_MODE": str(visual_mode or "off").strip().lower(),
        "P04_SOURCE_ROUTER": str(env.get("P04_SOURCE_ROUTER", "0") or "0").strip().lower(),
        "P05_INTEGRATED": str(env.get("P05_INTEGRATED", "0") or "0").strip().lower(),
    }


def _canonical_payload(
    *,
    schema_version: int,
    job_id: str,
    channel_slug: str,
    created_at: str,
    enabled: bool,
    activation: str,
    media_strategy: Mapping[str, Any],
    visual_fields: Mapping[str, Any],
    contractual_flags: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": int(schema_version),
        "job_id": str(job_id),
        "channel_slug": str(channel_slug),
        "created_at": str(created_at),
        "config": {"enabled": bool(enabled), "activation": str(activation)},
        "media_strategy": _thaw(media_strategy),
        "visual_fields": _thaw(visual_fields),
        "contractual_flags": _thaw(contractual_flags),
    }


def _snapshot_id(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class VisualSnapshot:
    """Frozen visual configuration for exactly one generation."""

    job_id: str
    channel_slug: str
    enabled: bool
    activation: str
    media_strategy: Mapping[str, Any]
    visual_fields: Mapping[str, Any]
    contractual_flags: Mapping[str, Any]
    created_at: str
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    snapshot_id: str = ""

    def __post_init__(self) -> None:
        if not str(self.job_id).strip():
            raise VisualSnapshotError("job_id is required")
        if int(self.schema_version) != SNAPSHOT_SCHEMA_VERSION:
            raise VisualSnapshotError(
                f"unsupported snapshot schema {self.schema_version!r}"
            )
        object.__setattr__(self, "job_id", str(self.job_id))
        object.__setattr__(self, "channel_slug", str(self.channel_slug))
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(self, "activation", str(self.activation))
        object.__setattr__(self, "created_at", str(self.created_at))
        object.__setattr__(self, "media_strategy", _freeze(_sanitise(self.media_strategy)))
        object.__setattr__(self, "visual_fields", _freeze(_sanitise(self.visual_fields)))
        object.__setattr__(
            self, "contractual_flags", _freeze(_sanitise(self.contractual_flags))
        )
        payload = _canonical_payload(
            schema_version=self.schema_version,
            job_id=self.job_id,
            channel_slug=self.channel_slug,
            created_at=self.created_at,
            enabled=self.enabled,
            activation=self.activation,
            media_strategy=self.media_strategy,
            visual_fields=self.visual_fields,
            contractual_flags=self.contractual_flags,
        )
        computed = _snapshot_id(payload)
        if self.snapshot_id and self.snapshot_id != computed:
            raise VisualSnapshotError(
                "snapshot_id does not match the snapshot payload (integrity check)"
            )
        object.__setattr__(self, "snapshot_id", computed)

    def to_dict(self) -> dict[str, Any]:
        payload = _canonical_payload(
            schema_version=self.schema_version,
            job_id=self.job_id,
            channel_slug=self.channel_slug,
            created_at=self.created_at,
            enabled=self.enabled,
            activation=self.activation,
            media_strategy=self.media_strategy,
            visual_fields=self.visual_fields,
            contractual_flags=self.contractual_flags,
        )
        payload["snapshot_id"] = self.snapshot_id
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "VisualSnapshot":
        if not isinstance(payload, Mapping):
            raise VisualSnapshotError("visual snapshot payload must be a mapping")
        config = payload.get("config")
        if not isinstance(config, Mapping):
            raise VisualSnapshotError("visual snapshot is missing its config block")
        try:
            return cls(
                job_id=payload["job_id"],
                channel_slug=payload.get("channel_slug", ""),
                enabled=bool(config.get("enabled", False)),
                activation=str(config.get("activation", "")),
                media_strategy=payload.get("media_strategy") or {},
                visual_fields=payload.get("visual_fields") or {},
                contractual_flags=payload.get("contractual_flags") or {},
                created_at=payload["created_at"],
                schema_version=int(payload.get("schema_version", 0)),
                snapshot_id=str(payload.get("snapshot_id", "")),
            )
        except KeyError as exc:
            raise VisualSnapshotError(f"missing snapshot field: {exc}") from exc


def build_visual_snapshot(
    config: Any,
    *,
    job_id: str | int,
    channel_slug: str = "",
    env: Mapping[str, str] | None = None,
    media_strategy: Mapping[str, Any] | None = None,
) -> VisualSnapshot:
    """Build an independent, frozen snapshot from the already-merged config."""
    source_env = os.environ if env is None else env
    resolved_job = str(job_id or source_env.get("AUTOTUBE_JOB_ID", "") or "").strip()
    if not resolved_job:
        raise VisualSnapshotError(
            "cannot associate a visual snapshot without a generation/job id"
        )

    if media_strategy is None:
        raw_strategy = _raw_get(config, "MEDIA_STRATEGY", {}) or {}
    else:
        raw_strategy = media_strategy
    if not isinstance(raw_strategy, Mapping):
        raise VisualSnapshotError("MEDIA_STRATEGY must be a mapping")

    strategy_copy = _sanitise(dict(raw_strategy))
    resolution = resolve_longform_visual_config(
        strategy_copy, env=source_env, job_id=resolved_job
    )

    visual_fields: dict[str, Any] = {}
    for name in SNAPSHOT_VISUAL_FIELDS:
        value = _raw_get(config, name, None)
        if value is not None:
            visual_fields[name] = copy.deepcopy(value)

    slug = str(channel_slug or _raw_get(config, "CANAL_NAME", "") or "")
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")

    return VisualSnapshot(
        job_id=resolved_job,
        channel_slug=slug,
        enabled=resolution.enabled,
        activation=resolution.activation,
        media_strategy=strategy_copy,
        visual_fields=visual_fields,
        contractual_flags=_resolve_contractual_flags(strategy_copy, source_env),
        created_at=created_at,
    )


def resolve_job_visual_snapshot(
    *,
    config: Any,
    job_id: str | int,
    checkpoint: Mapping[str, Any] | None = None,
    is_resume: bool = False,
    channel_slug: str = "",
    env: Mapping[str, str] | None = None,
) -> tuple[VisualSnapshot | None, str]:
    """Restore or create the generation snapshot.

    Returns ``(snapshot, status)`` where status is one of ``restored``,
    ``created``, ``disabled`` or ``resume_without_snapshot``.

    * Existing checkpoint snapshot wins (constant across phases/resumes).
    * A resume without a snapshot never creates one: that generation started
      on the legacy path and must not be altered retroactively.
    * A fresh generation always gets a snapshot object; only enabled snapshots
      are meant to be persisted by the caller.
    """
    existing = None
    if isinstance(checkpoint, Mapping):
        existing = checkpoint.get(SNAPSHOT_CHECKPOINT_KEY)
    if existing is not None:
        return VisualSnapshot.from_dict(existing), "restored"

    if is_resume:
        return None, "resume_without_snapshot"

    snapshot = build_visual_snapshot(
        config,
        job_id=job_id,
        channel_slug=channel_slug,
        env=env,
    )
    return snapshot, "created" if snapshot.enabled else "disabled"
