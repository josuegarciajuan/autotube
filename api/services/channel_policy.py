"""Single read-only resolver for channel safety state.

This module deliberately separates historical evidence from the currently
enforced block.  Old strikes remain visible for audit and pacing decisions,
but an expired block is not an active strike.
"""

from __future__ import annotations

import time
import json
from collections import Counter
from threading import Lock

_telemetry = Counter()
_telemetry_lock = Lock()


def _count(event: str) -> None:
    with _telemetry_lock:
        _telemetry[event] += 1


def get_policy_telemetry() -> dict[str, int]:
    """Process-local legacy diagnostics, avoiding frequent DB writes."""
    with _telemetry_lock:
        return dict(_telemetry)

REMOVAL_VISIBILITY = "removed"
NON_REMOVAL_VISIBILITIES = frozenset({
    "private", "scheduled", "login_required", "unknown", "error",
    "unavailable", "age_restricted", "public", "available",
})


def _pacing(db) -> dict:
    """Read the global safety profile without creating a live DB in callers."""
    try:
        from api.services.pacing_profile import get_pacing
        return get_pacing(db=db)
    except Exception:
        return {
            "max_longform_publish_day": 1,
            "same_channel_publish_gap_h": 24,
            "same_channel_upload_gap_h": 6,
            "generation_start_gap_min": 90,
            "global_generation_gap_min": 30,
        }


def _channel_config(channel_id: int, db) -> dict:
    try:
        row = db.get_channel(channel_id) or {}
        raw = row.get("config_json")
        config = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
    except Exception:
        config = {}
    try:
        # Planning config is the authoritative DB representation when present.
        config.update(db.get_channel_planning_config(channel_id) or {})
    except Exception:
        pass
    return config


def get_channel_delivery_policy(channel_id: int, db) -> dict | None:
    """Read the explicit delivery policy once, preserving an explicit zero."""
    try:
        raw = db.get_system_state(f"channel_delivery_policy_{channel_id}")
        if not raw:
            return None
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict) or data.get("mode") != "explicit":
            return None
        def nonnegative_int(key: str, default: int) -> int:
            value = data.get(key, default)
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                _count("invalid_values")
                return default
        def boolean(key: str, default: bool) -> bool:
            value = data.get(key, default)
            if isinstance(value, bool):
                return value
            normalized = str(value).strip().lower()
            if normalized in ("1", "true", "yes", "on"):
                return True
            if normalized in ("0", "false", "no", "off"):
                return False
            _count("invalid_values")
            return default
        return {
            "mode": "explicit",
            "longs_per_day": nonnegative_int("longs_per_day", 1),
            "native_shorts_per_day": nonnegative_int("native_shorts_per_day", 1),
            "shorts_enabled": boolean("shorts_enabled", True),
            "clips_enabled": boolean("clips_enabled", False),
        }
    except (TypeError, ValueError, json.JSONDecodeError):
        _count("invalid_values")
        return None


DELIVERY_STATES = ("strike", "recovery", "normal")


def get_channel_delivery_state(channel_id: int, db) -> str:
    """Return the persisted per-channel delivery state."""
    try:
        with db._connect() as conn:
            row = conn.execute("SELECT state FROM channel_delivery_state WHERE channel_id=?", (channel_id,)).fetchone()
        raw = row[0] if row else None
    except Exception:
        raw = db.get_system_state(f"channel_delivery_state_{channel_id}")
    if raw in DELIVERY_STATES:
        return raw
    try:
        from api.services.pacing_profile import get_active_profile_name
        return get_active_profile_name(db)
    except Exception:
        return "strike"


def set_channel_delivery_override(channel_id: int, override: dict, db) -> dict:
    """Persist a bounded manual override for one channel."""
    if not isinstance(override, dict):
        raise ValueError("override must be an object")
    allowed = {"public_videos_per_day", "longs_per_day", "native_shorts_per_day"}
    value = {key: override[key] for key in allowed if key in override}
    if hasattr(db, "set_channel_delivery_override_atomic"):
        changed = db.set_channel_delivery_override_atomic(channel_id, value)
        if changed:
            _trigger_replan(db, channel_id)
    else:
        db.set_system_state(f"channel_delivery_override_{channel_id}", json.dumps(value))
    return value


def apply_publish_override(channel_id: int, db, *, longs_per_day=None,
                           native_shorts_per_day=None,
                           generation_per_day=None) -> dict:
    """Guardado autoritativo desde el panel "Configuración de Programación".

    Persiste un override por canal (override_json) que es la MÁXIMA autoridad:
    puede superar el techo del perfil para longs y shorts. El scheduler lo lee
    vía resolve_channel_policy_values (longs) y policy_value/_hard_daily_cap
    (shorts). set_channel_delivery_override ya encola el replan del horizonte.

    Es la ÚNICA fuente editable de cadencia (nov 2026): el panel escribe aquí y
    el motor lee de aquí. ``config_json.public_videos_per_day`` queda como
    espejo informativo, nunca como autoridad.
    """
    override = {}
    if longs_per_day is not None:
        override["public_videos_per_day"] = max(0, min(10, int(longs_per_day)))
    if native_shorts_per_day is not None:
        override["native_shorts_per_day"] = max(0, min(10, int(native_shorts_per_day)))
    if generation_per_day is not None:
        override["longform_generation_per_day"] = max(0, min(20, int(generation_per_day)))
    if override:
        set_channel_delivery_override(channel_id, override, db)
    return resolve_channel_policy_values(channel_id, db=db)


def clear_publish_override(channel_id: int, db) -> dict:
    """Vuelve a perfil-managed: borra el override manual conservando el estado."""
    try:
        with db._connect() as conn:
            conn.execute(
                "UPDATE channel_delivery_state SET override_json='{}', "
                "updated_at=CURRENT_TIMESTAMP WHERE channel_id=?",
                (channel_id,),
            )
            conn.commit()
    except Exception:
        db.set_system_state(f"channel_delivery_override_{channel_id}", "")
    _trigger_replan(db, channel_id)
    return resolve_channel_policy_values(channel_id, db=db)


def set_channel_delivery_state(state: str, channel_id: int, db) -> str:
    """Change state and clear manual controls so old exceptions cannot leak."""
    if state not in DELIVERY_STATES:
        raise ValueError(f"Unknown delivery state: {state}")
    if hasattr(db, "set_channel_delivery_state_atomic"):
        changed = db.set_channel_delivery_state_atomic(channel_id, state)
        if changed:
            _trigger_replan(db, channel_id)
    else:
        previous = get_channel_delivery_state(channel_id, db)
        db.set_system_state(f"channel_delivery_state_{channel_id}", state)
        if previous != state:
            db.set_system_state(f"channel_delivery_override_{channel_id}", "")
    return state


def _channel_override(channel_id: int, db) -> dict:
    try:
        if hasattr(db, "_connect"):
            with db._connect() as conn:
                row = conn.execute("SELECT override_json FROM channel_delivery_state WHERE channel_id=?", (channel_id,)).fetchone()
            if row:
                value = json.loads(row[0] or "{}")
                return value if isinstance(value, dict) else {}
        raw = db.get_system_state(f"channel_delivery_override_{channel_id}")
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        _count("invalid_values")
        return {}


def _trigger_replan(db, channel_id: int) -> None:
    """Encola una recomputación de slots de forma durable y NO bloqueante.

    El replan pesado (horizonte completo) lo ejecuta el consumidor en segundo
    plano (_planning_replan_loop), no el hilo de la petición HTTP. Esto hace que
    los cambios del panel sean casi instantáneos (el número se actualiza ya) y
    los slots se recalculen en ≤15-20 s.
    """
    try:
        from api.services.planning_service import request_planning_replan
        request_planning_replan(db, channel_id, reason="delivery_policy_changed")
    except Exception:
        # La tabla scheduling_replan_requests (persistente) recoge la petición
        # de todos modos en el arranque/siguiente pasada.
        _count("replan_deferred")


def get_channel_strike_state(channel_id: int, db, now: float | None = None) -> dict:
    """Return strike history separately from whether the block is active."""
    now = time.time() if now is None else float(now)
    blocked_until = _float_state(db, f"shorts_spam_blocked_until_{channel_id}")
    return {
        "historical_strikes": _int_state(db, f"shorts_spam_strikes_{channel_id}"),
        "blocked_until": blocked_until,
        "strike_active": blocked_until is not None and blocked_until > now,
    }


def get_historical_strikes(channel_id: int, db) -> int:
    """Central accessor for the durable strike counter."""
    return _int_state(db, f"shorts_spam_strikes_{channel_id}")


def resolve_channel_policy_values(channel_id: int, db=None, config: dict | None = None,
                                  day=None, include_rotation: bool = True) -> dict:
    """Resolve channel pacing while making the global profile a safety ceiling.

    A channel can be *more* conservative than the active profile.  It cannot
    raise caps or lower safety gaps, which keeps all scheduling entry points in
    agreement when the profile changes.

    ``day`` (date or ISO string, Madrid calendar day) selects the rotating
    publication phase.  It defaults to today; planning callers must pass the
    target day so a 7-day horizon does not apply today's bonus to every day.
    Rotation adds at most +1 long or +1 native short and never touches safety
    gaps or the per-channel hard blocks.
    """
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    cfg = _channel_config(channel_id, db)
    if config:
        cfg.update(config)
    state = get_channel_delivery_state(channel_id, db)
    try:
        from api.services.pacing_profile import PACING_PROFILES
        pacing = dict(PACING_PROFILES[state])
    except Exception:
        pacing = _pacing(db)
    def number(canonical, *legacy, default=None):
        if cfg.get(canonical) not in (None, ""):
            try:
                return int(float(cfg[canonical]))
            except (TypeError, ValueError):
                _count("invalid_values")
                return default
        for key in legacy:
            if cfg.get(key) not in (None, ""):
                _count("legacy_fallbacks")
                try:
                    return int(float(cfg[key]))
                except (TypeError, ValueError):
                    _count("invalid_values")
                    return default
        return default

    profile_row = db.get_delivery_profile(state) if hasattr(db, "get_delivery_profile") else None
    # v51 owns public caps in the database. Missing profile data is fail-closed
    # rather than silently recreating a state-specific Python default.
    global_cap = max(0, int((profile_row or {}).get(
        "public_videos_per_day",
        # Legacy test/dry-run adapters have no v51 table; production always
        # resolves this value from delivery_profiles.
        pacing.get("max_longform_publish_day", 1) if not hasattr(db, "get_delivery_profile") else 0,
    )))
    native_short_cap = int((profile_row or {}).get("native_shorts_per_day", 0))
    # ── FUENTE ÚNICA de caps de publicación (nov 2026) ──────────────
    # `channel_delivery_state.override_json` es la ÚNICA autoridad manual para
    # "públicos/día" y "shorts nativos/día". Ni config_json (espejo del panel),
    # ni la política legacy en system_state, ni las claves MAX_* deciden el
    # resultado: solo se usan como migración/fallback y se reportan en
    # ``sources`` para que el panel muestre de dónde sale cada número.
    override = _channel_override(channel_id, db)
    legacy_policy = get_channel_delivery_policy(channel_id, db)
    sources: dict = {}

    def _from_override(*keys):
        for key in keys:
            if key in override and override.get(key) not in (None, ""):
                try:
                    return max(0, int(float(override[key]))), f"override.{key}"
                except (TypeError, ValueError):
                    _count("invalid_values")
        return None, None

    channel_cap, cap_source = _from_override("public_videos_per_day", "longs_per_day")
    if channel_cap is None and legacy_policy is not None:
        raw = legacy_policy.get("public_videos_per_day", legacy_policy.get("longs_per_day"))
        if raw not in (None, ""):
            try:
                channel_cap, cap_source = max(0, int(float(raw))), "legacy_policy"
            except (TypeError, ValueError):
                _count("invalid_values")
    if channel_cap is None:
        # Compatibilidad: canales sin override (nunca editados desde el panel)
        # siguen resolviendo desde config_json; la migración v75 escribe el
        # override, así que en producción esta rama no debería usarse.
        if cfg.get("public_videos_per_day") not in (None, ""):
            channel_cap = number("public_videos_per_day", default=global_cap)
            cap_source = "config"
        elif cfg.get("longs_per_day") not in (None, ""):
            channel_cap = number("longs_per_day", default=global_cap)
            cap_source = "config"
        else:
            channel_cap = number("max_longform_publish_day", "MAX_LONGFORM_PUBLISH_PER_DAY",
                                 default=global_cap)
            cap_source = "config"
    if channel_cap is None:
        channel_cap, cap_source = global_cap, "profile"

    shorts_cap, shorts_source = _from_override("native_shorts_per_day")
    if shorts_cap is None and legacy_policy is not None:
        raw = legacy_policy.get("native_shorts_per_day")
        if raw not in (None, ""):
            try:
                shorts_cap, shorts_source = max(0, int(float(raw))), "legacy_policy"
            except (TypeError, ValueError):
                _count("invalid_values")
    if shorts_cap is None and cfg.get("native_shorts_per_day") not in (None, ""):
        shorts_cap = number("native_shorts_per_day", default=native_short_cap)
        shorts_source = "config"
    if shorts_cap is None:
        shorts_cap, shorts_source = native_short_cap, "profile"
    native_short_cap = shorts_cap

    sources["public_videos_per_day"] = cap_source
    sources["native_shorts_per_day"] = shorts_source

    publish_gap = number("same_channel_publish_gap_h",
                         "MIN_SAME_CHANNEL_PUBLISH_GAP_HOURS",
                         default=int(pacing.get("same_channel_publish_gap_h", 24)))
    upload_gap = number("same_channel_upload_gap_h",
                        "MIN_SAME_CHANNEL_UPLOAD_GAP_HOURS",
                        default=int(pacing.get("same_channel_upload_gap_h", 6)))
    spread = number("publish_window_spread_min", "PUBLISH_WINDOW_SPREAD_MIN",
                    "PUBLISH_JITTER_MIN", "publish_jitter_min", default=0)
    target = number("publish_target_hour", "PUBLISH_TARGET_HOUR", default=None)
    # ── Override explícito (panel "Configuración de Programación") ──
    # Un override manual es la MÁXIMA autoridad: puede superar el techo del
    # perfil (strike/recovery/normal) para longs y shorts. Sin override, el
    # perfil sigue siendo el techo de seguridad (comportamiento histórico:
    # un canal puede ser más conservador, nunca más agresivo).
    explicit_mode = bool(override) or legacy_policy is not None
    if explicit_mode and channel_cap is not None:
        longform_cap = max(0, int(channel_cap))
    else:
        longform_cap = (max(0, min(int(channel_cap), global_cap))
                        if channel_cap is not None else global_cap)
    native_short_cap = max(0, int(native_short_cap))

    # ── Rotating publication strategy (primordial planning authority) ──
    # The bonus is added AFTER the base policy (panel/profile/state) so the
    # program remains the baseline and the rotation contributes exactly +1.
    rotation = {"enabled": False, "phase": None, "bonus_type": None,
                "longs": 0, "shorts": 0}
    if include_rotation:
        try:
            from api.services.rotation_strategy import bonus_for
            rotation = bonus_for(int(channel_id), db, day)
            # Un 0 explícito es una PAUSA intencional (breaker/strike/operador):
            # la rotación suma sobre la programación, nunca la resucita.
            if int(longform_cap) > 0:
                longform_cap = int(longform_cap) + int(rotation.get("longs", 0))
            if int(native_short_cap) > 0:
                native_short_cap = int(native_short_cap) + int(rotation.get("shorts", 0))
        except Exception:
            _count("rotation_unavailable")

    # ── Gap de publicación factible con el cap resuelto (nov 2026) ──
    # El perfil (strike 24h, recovery 12h) era un suelo ABSOLUTO: con 2-3
    # públicos/día el plan era matemáticamente imposible y el repack apilaba
    # vídeos (o los mandaba a días vista). El suelo se mantiene para cap<=1;
    # con más de un público/día el gap se deriva del cap (24h/cap, mínimo 4h).
    profile_gap = int(pacing.get("same_channel_publish_gap_h", 24))
    if int(longform_cap) > 1:
        feasible_gap = max(4, 24 // int(longform_cap))
        effective_gap = min(max(publish_gap, profile_gap), feasible_gap)
        sources["same_channel_publish_gap_h"] = "derived_from_cap"
    else:
        effective_gap = max(publish_gap, profile_gap)

    # ── Rotating publication strategy (primordial planning authority) ──
    # El bonus se añade DESPUÉS de la política base (override/perfil) para que
    # la programación sea la base y la rotación aporte exactamente +1.
    gen_raw = override.get("longform_generation_per_day")
    if gen_raw not in (None, ""):
        try:
            generation_per_day = max(0, int(float(gen_raw)))
            sources["longform_generation_per_day"] = "override"
        except (TypeError, ValueError):
            generation_per_day = max(0, number(
                "longform_generation_per_day", "LONGFORM_GENERATION_PER_DAY", default=1))
            sources["longform_generation_per_day"] = "config"
    else:
        generation_per_day = max(0, number(
            "longform_generation_per_day", "LONGFORM_GENERATION_PER_DAY", default=1))
        sources["longform_generation_per_day"] = "config"

    return {
        "channel_id": int(channel_id),
        "longform_publish_cap": longform_cap,
        "native_shorts_per_day": native_short_cap,
        "public_longform_per_day": longform_cap,
        "public_shorts_per_day": native_short_cap,
        "base_longform_publish_cap": max(0, int(channel_cap or 0)),
        "same_channel_publish_gap_h": effective_gap,
        "sources": sources,
        "same_channel_upload_gap_h": max(upload_gap, int(pacing.get("same_channel_upload_gap_h", 6))),
        "publish_target_hour": target,
        "publish_window_spread_min": max(0, spread),
        "generation_start_gap_min": max(0, number("MIN_GAP_MINUTES", default=90)),
        "global_generation_gap_min": max(0, number("GLOBAL_GAP_MINUTES", default=30)),
        "delivery_state": state,
        "manual_override": bool(override),
        "generation_per_day": generation_per_day,
        "longform_generation_per_day": generation_per_day,
        # ── Cupo de subidas privadas/día DERIVADO (regla dura, sep 2026) ──
        # Es el MÍNIMO necesario para cubrir el plan de públicos con una ventana
        # de calentando de MAX_WARMUP_HOURS: en régimen estable = públicos/día.
        # No es editable desde el panel (evita descuadres manuales). Los topes
        # agregados (cuenta Google, espaciado global, ventanas) siguen mandando.
        "upload_capacity_per_day": max(0, longform_cap),
        "max_warmup_hours": max(1, int(number(
            "max_warmup_hours", "MAX_WARMUP_HOURS", "PUBLISH_MAX_WARMUP_HOURS",
            default=48,
        ) or 48)),
        # ── Rotación (informativo para panel/telemetría) ──
        "rotation_enabled": bool(rotation.get("enabled")),
        "rotation_phase": rotation.get("phase"),
        "rotation_bonus_type": rotation.get("bonus_type"),
        "rotation_extra_longs": int(rotation.get("longs", 0)),
        "rotation_extra_shorts": int(rotation.get("shorts", 0)),
    }


def _int_state(db, key: str) -> int:
    try:
        return max(0, int(db.get_system_state(key) or 0))
    except (TypeError, ValueError):
        _count("invalid_values")
        return 0


def _float_state(db, key: str):
    try:
        value = db.get_system_state(key)
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        _count("invalid_values")
        return None


def resolve_channel_policy(channel_id: int, db=None, now: float | None = None) -> dict:
    """Return the effective, non-mutating policy state for one channel."""
    if db is None:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
    now = time.time() if now is None else float(now)
    strike = get_channel_strike_state(channel_id, db, now=now)
    active = strike["strike_active"]
    policy = {
        "channel_id": int(channel_id),
        "historical_strikes": strike["historical_strikes"],
        "blocked_until": strike["blocked_until"],
        "blocked": active,
        "strike_active": active,
        "scope": "all" if active else "none",
    }
    policy.update(resolve_channel_policy_values(channel_id, db=db))
    try:
        from api.services.channel_enforcement import get_channel_enforcement
        policy["enforcement"] = get_channel_enforcement(db, channel_id)
    except Exception:
        policy["enforcement"] = {
            "state": policy.get("delivery_state"), "cause": None,
            "source": None, "occurred_at": None, "updated_at": None,
            "scope": f"channel_id:{int(channel_id)}",
        }
    return policy


def policy_value(channel_id: int, key: str, db=None, default=None, day=None,
                 include_rotation: bool = True):
    """Small common accessor used by schedulers (never reads config directly).

    ``day`` selects the rotating phase (defaults to today, Madrid).
    """
    try:
        return resolve_channel_policy_values(
            channel_id, db=db, day=day, include_rotation=include_rotation,
        ).get(key, default)
    except Exception:
        return default


def resolve_policy_for_config(channel_id: int, config: dict, db=None, day=None,
                              include_rotation: bool = True) -> dict:
    """Resolve an in-memory planning row using the same global safety rules."""
    return resolve_channel_policy_values(
        channel_id, db=db, config=config, day=day,
        include_rotation=include_rotation,
    )


def collect_channel_policy_snapshot(db, now: float | None = None) -> list[dict]:
    """Read current policies for all channels without changing the database."""
    snapshot = []
    for channel in db.get_channels(active_only=False) or []:
        channel_id = channel.get("id")
        if not channel_id:
            continue
        state = resolve_channel_policy(channel_id, db=db, now=now)
        state.update({
            "slug": channel.get("slug", ""),
            "name": channel.get("name", ""),
        })
        snapshot.append(state)
    return snapshot


def removal_is_confirmed(visibility: str, confirmations: int = 0) -> bool:
    """Only explicit removal evidence from at least two checks is actionable."""
    return visibility == REMOVAL_VISIBILITY and int(confirmations or 0) >= 2


def should_create_removal_alert(visibility: str, confirmations: int = 0) -> bool:
    """Guard alert/strike consumers against ambiguous visibility failures."""
    return removal_is_confirmed(visibility, confirmations)


# Marcas de una retirada INTENCIONAL hecha por nuestro propio mantenimiento
# (scripts/cleanup_yt_duplicates.py borra duplicados en YouTube y deja la fila
# local en ``deleted_on_yt`` con ``progress_phase='cleanup_duplicate'`` y
# ``error_message='Deleted as duplicate of canonical video on ...'``).
# Una eliminación externa de YouTube no lleva estas marcas.
_INTENTIONAL_REMOVAL_MARKERS = (
    "deleted as duplicate of canonical video",
    "duplicate of canonical video",
)
_INTENTIONAL_REMOVAL_PHASES = frozenset({"cleanup_duplicate"})


def is_intentional_yt_removal(status=None, error_message="", progress_phase="",
                              source_mode=None) -> bool:
    """True si la fila describe una retirada intencional/canónica, no un strike.

    Criterio (conservador, solo marca ``deleted_on_yt``):

    - ``status == 'deleted_on_yt'`` **y**
    - ``error_message`` contiene "deleted as duplicate of canonical video"
      (o "duplicate of canonical video") **o** ``progress_phase`` es
      ``cleanup_duplicate``.

    ``source_mode`` describe el origen del contenido (``original`` / ``viral`` /
    ``yt_scan``), no la intención del borrado; por tanto **no** se usa como
    criterio (un vídeo viral borrado por YouTube sigue siendo una eliminación
    externa real). Cualquier eliminación sin estas marcas —incluidas las hechas
    por YouTube— devuelve ``False`` para que no se silencie.
    """
    if str(status or "").strip().lower() != "deleted_on_yt":
        return False
    message = str(error_message or "").lower()
    phase = str(progress_phase or "").strip().lower()
    if any(marker in message for marker in _INTENTIONAL_REMOVAL_MARKERS):
        return True
    if phase in _INTENTIONAL_REMOVAL_PHASES:
        return True
    return False
