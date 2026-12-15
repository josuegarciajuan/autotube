# Registro de experimentos de crecimiento

Cada experimento se registra **antes** de empezar. Sin ficha previa no se
considera experimento: es un cambio sin medición.

## Experimentos en curso y en diseño

| Experimento | Ámbito | Estado | Documentación |
|---|---|---|---|
| Crecimiento por identidad temática y clusters (nov–dic 2026) | `canal2`, `canal3`, `canal4`, `canal5` (lista cerrada) | en curso desde 2026-12-11 (fase S1; correcciones post-S1 2026-12-15) | [docs/growth-experiment-2026-12/](../growth-experiment-2026-12/README.md) · [ADR](../adr/ADR-20261215-nicho-fail-closed-cohorte-experimento.md) |
| E1–E5 (CTR, rescate de largos, duración, puente shorts→largo) | por canal y conjunto | pendiente (absorbidos por el experimento de crecimiento) | [E1-E5.md](E1-E5.md) |

> El experimento de crecimiento usa la lista cerrada `canal2`…`canal5`. Sus
> conclusiones no se aplican a canales creados después: esos requieren su propia
> ficha y su propia estrategia de lanzamiento.

## Plantilla

| Campo | Contenido |
|---|---|
| ID | E1…E5 |
| Hipótesis | Qué creemos y por qué |
| Evidencia | Cifras y ventana que la sustentan |
| Cambio | Qué se modifica exactamente |
| Métrica principal | Una sola, con fórmula |
| Guardarraíl | Qué no puede empeorar |
| Muestra mínima | Vídeos y periodo |
| Criterio de éxito | Umbral pre-registrado |
| Criterio de reversión | Cuándo se revierte |
| Inicio / fin | Fechas |
| Estado | pendiente / en curso / concluido |

## Reglas

1. Una métrica principal por experimento.
2. No cambiar dos variables a la vez (título **o** miniatura; tema **o** CTA).
3. Comparar cohortes de edades equivalentes o ventanas completas.
4. El CTR de shorts y largos no se compara entre sí.
5. Si el A/B no alcanza la muestra, se usa cohorte pre/post y se declara.
6. Todo resultado se anota aquí y en `docs/auditoria-mejoras-2026-11-09.md`.

## Herramientas

```bash
# Cohorte pre/post de un canal y formato
python3 scripts/growth_experiment_report.py --slug canal5 --format long \
  --a 2026-10-10:2026-11-06 --b 2026-11-07:2026-12-04

# Sembrar temas de largos desde shorts ganadores (E3)
python3 scripts/seed_longform_topics_from_shorts.py --slug canal2 --limit 10 --dry-run
```
