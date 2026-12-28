"""Motor multifuente de descubrimiento, validación y selección de ideas.

Ver ``specs/motor-ideas-multifuente.md``. Punto de entrada: ``engine.run_due_jobs``
y ``selector.available_ideas_for_channel`` (puente con el pipeline de guiones).
"""

__all__ = ["contract", "transport", "normalize", "store", "engine", "scoring", "selector"]
