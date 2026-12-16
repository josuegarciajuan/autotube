"""Cuota de rostros por canal para miniaturas (dic 2026).

Decisión del usuario: los rostros se reparten de forma mixta. Se lleva un
contador interno por canal y aproximadamente el 40 % de las miniaturas llevan
rostro. El rostro es SIEMPRE un rostro real de stock (nunca generado por IA) y
solo cuando la historia es sobre una persona (`person` → protagonista) o un
caso clínico (`medical` → secundario).

Reglas:
* ventana móvil de los últimos ``window`` vídeos con miniatura del canal
  (default 20) leída de ``videos.thumbnail_face_role``;
* si la proporción con rostro está por debajo del objetivo (40 %), toca rostro;
  si está por encima, no;
* racha máxima de ``max_streak`` miniaturas seguidas iguales (con o sin cara)
  para que la parrilla no se vuelva monótona;
* sin historial (canal nuevo) empieza CON rostro (los datos muestran mejor CTR).
"""
from __future__ import annotations

FACE_ROLES_WITH_FACE = ("protagonist", "secondary")
DEFAULT_TARGET_RATIO = 0.4
DEFAULT_WINDOW = 20
DEFAULT_MAX_STREAK = 2

# Tipo de sujeto → rol de cara cuando la cuota deja usar rostro.
_SUBJECT_FACE_ROLE = {
    "person": "protagonist",
    "medical": "secondary",
}


def _has_face(role: str) -> bool:
    return str(role or "").strip().lower() in FACE_ROLES_WITH_FACE


def face_quota_allows(
    recent_roles: list[str] | None,
    *,
    target_ratio: float = DEFAULT_TARGET_RATIO,
    window: int = DEFAULT_WINDOW,
    max_streak: int = DEFAULT_MAX_STREAK,
) -> bool:
    """True cuando el siguiente vídeo del canal debe llevar rostro."""
    roles = [str(r or "").strip().lower() for r in (recent_roles or [])][: max(1, int(window))]
    if not roles:
        return True  # canal nuevo: empezar con rostro

    if len(roles) >= max_streak:
        last = roles[:max_streak]
        if all(_has_face(r) for r in last):
            return False
        if all(not _has_face(r) for r in last):
            return True

    with_face = sum(1 for r in roles if _has_face(r))
    return (with_face / len(roles)) < float(target_ratio)


def decide_face_role(
    subject_type: str,
    recent_roles: list[str] | None,
    *,
    allow_faces: bool = True,
    target_ratio: float = DEFAULT_TARGET_RATIO,
    window: int = DEFAULT_WINDOW,
    max_streak: int = DEFAULT_MAX_STREAK,
) -> str:
    """Rol de cara para el siguiente vídeo: ``protagonist`` | ``secondary`` | ``none``."""
    if not allow_faces:
        return "none"
    role = _SUBJECT_FACE_ROLE.get(str(subject_type or "").strip().lower(), "none")
    if role == "none":
        return "none"
    if not face_quota_allows(
        recent_roles,
        target_ratio=target_ratio,
        window=window,
        max_streak=max_streak,
    ):
        return "none"
    return role


def face_stats(recent_roles: list[str] | None, *, window: int = DEFAULT_WINDOW) -> dict:
    """Contador interno (para logs/panel): cuántos con rostro y proporción."""
    roles = [str(r or "").strip().lower() for r in (recent_roles or [])][: max(1, int(window))]
    with_face = sum(1 for r in roles if _has_face(r))
    return {
        "window": len(roles),
        "with_face": with_face,
        "ratio": round(with_face / len(roles), 3) if roles else 0.0,
    }
