# Experimento de crecimiento por identidad temática y clusters (nov–dic 2026)

Documentación operativa de un experimento de crecimiento de 60 días sobre cuatro
canales concretos. Este directorio es la fuente de verdad del experimento: ficha,
baseline, bitácora de intervenciones, seguimiento e informe final.

- **Estado:** **en curso desde 2026-12-11** (fase S1; correcciones post-S1
  aplicadas el 2026-12-15). Alcance exclusivo canal2–canal5; canales nuevos
  excluidos. Ver
  [00-ficha §2](00-ficha-experimento.md#2-ventana-y-sellado-de-fecha).
- **Última revisión:** 2026-12-15.
- **Cadencia de revisión:** semanal mientras el experimento esté activo; mensual
  después, hasta que se archive.
- **Responsable:** operador del sistema (decisiones de activación/retirada) con
  apoyo del agente de documentación para mantener estas páginas al día.

## Alcance exclusivo (leer antes que nada)

Participantes, **lista cerrada**:

| # | Slug | Nombre |
|---|---|---|
| 1 | `canal2` | Sincronías |
| 2 | `canal3` | Civilizaciones Olvidadas |
| 3 | `canal4` | Expediciones sin retorno |
| 4 | `canal5` | Anomalías Médicas |

> **Advertencia de alcance.** Este experimento fue diseñado exclusivamente para
> canal2, canal3, canal4 y canal5. Sus conclusiones no deben aplicarse
> automáticamente a otros canales. Los canales creados posteriormente requieren una
> estrategia independiente basada en su etapa de lanzamiento, temática, audiencia y
> datos propios.

Está prevista la creación de **cuatro canales nuevos**. Quedan **excluidos por
defecto**:

- no reciben el +15 % de volumen;
- no se les aplican estas reglas editoriales (clusters, cooldown, reparto 70/20/10);
- no entran en las métricas agregadas ni en las conclusiones del experimento;
- su estrategia de lanzamiento es propia y se documenta aparte.

**Regla técnica de exclusión.** Todo componente que implemente el experimento debe
comprobar pertenencia a la lista cerrada (`canal2`, `canal3`, `canal4`, `canal5`)
**antes de actuar**. Nada se configura como «todos los canales activos». El
experimento no modifica valores compartidos de configuración (perfil de pacing,
defaults, topes globales) que puedan alcanzar a un canal nuevo: los slots extra son
aditivos y por canal.

## Índice

| Documento | Para qué sirve | Tipo (Diátaxis) |
|---|---|---|
| [00-ficha-experimento.md](00-ficha-experimento.md) | Hipótesis, objetivos, reglas, gates, rumbo editorial, riesgos | Explicación |
| [01-baseline.md](01-baseline.md) | Cifras medidas de partida (28 días) y objetivos a día 60 | Referencia |
| [02-registro-intervenciones.md](02-registro-intervenciones.md) | Bitácora: qué se cambió, por qué, con qué métrica y si es reversible | Referencia operativa |
| [03-seguimiento.md](03-seguimiento.md) | Tablero mínimo, cadencia de informes y comandos | Guía (how-to) |
| [04-informe-final.md](04-informe-final.md) | Plantilla del informe de cierre a día 60 | Plantilla |
| [05-automatizacion.md](05-automatizacion.md) | Controlador autónomo: fases, días de bonus, gates, kill-switches y operación | Referencia operativa |
| [06-studio-stats.md](06-studio-stats.md) | Lectura de horas YPP reales y suscriptores desde YouTube Studio | Referencia operativa |
| [ADR-20261215](../adr/ADR-20261215-nicho-fail-closed-cohorte-experimento.md) | Decisión: nicho fail-closed, cohorte experiment/legacy y YPP desde Studio | Explicación (ADR) |

## Orden de lectura recomendado

1. [00-ficha](00-ficha-experimento.md) — qué se pretende y con qué límites.
2. [01-baseline](01-baseline.md) — de dónde se parte, con cifras.
3. [02-registro](02-registro-intervenciones.md) — qué se va a tocar y en qué orden.
4. [03-seguimiento](03-seguimiento.md) — cómo se mide cada semana.
5. [04-informe-final](04-informe-final.md) — cómo se cierra, se apruebe o no.

## Correcciones post-S1 (2026-12-15)

Tras auditar el estado del experimento en S1 se aplicaron seis bloques de
corrección más su documentación. Decisión de referencia:
[ADR-20261215](../adr/ADR-20261215-nicho-fail-closed-cohorte-experimento.md).

| Bloque | Qué corrige | Implementación principal |
|---|---|---|
| **A. Nicho fail-closed** | Fuga de temas fuera de núcleo en canal2–5; el veto por tokens no veía frases compuestas | `pipeline/niche_semantic.py` (caché `niche_semantic_cache`, `niche_pilar`), integrado en orquestador/shorts/sembrado; decisión persistida en drafts/errores/diferidos |
| **B. Cohorte experiment/legacy** | Material previo contaminaba la medición de gates | `experiment_cohort` en `videos` y `shorts` (migración v77), backfill sellado; gates e informes filtran `experiment`; `scripts/purge_off_niche_planned.py` (dry-run por defecto) para cancelar no generados fuera de nicho; lo ya generado se mantiene y sube como `legacy` |
| **F. Salvaguardas de gates** | Gate relativo disparado por medianas mínimas; bonus con drenaje; tick atrasado invisible | Suelos absolutos en gates, bonus de shorts bloqueado con `short_drain_mode`, frescura (`last_tick`, `tick_age_min`, `tick_stale`, alerta `growth_experiment_tick_stale`), CLI `--status` con fuente real (`env\|api\|dropin\|local`) |
| **D. Tablero y informe semanal** | Seguimiento manual y sin comparativa de cohortes | `api/services/growth_weekly.py`, `GET /api/growth-experiment/dashboard`, `scripts/growth_experiment_weekly.py`, loop lunes `growth_experiment_weekly`, `reports/growth-experiment-weekly-<YYYY-WW>.md` |
| **E. Intervenciones S2–S3** | Estado real de cada intervención no estaba declarado ni enlazado | `S2_S3_INTERVENTIONS` en `config/growth_experiment.py`, `GET /api/growth-experiment/interventions`; I-06 (`shorts_winner` al orquestador) e I-12 (`experiment_cluster_id`, migración v78) `auto`; I-09 activa; I-07/I-08/I-11 `manual` |
| **C. Studio stats (horas YPP reales)** | Horas YPP vacías y proyección mezclable con Analytics | `pipeline/yt_studio_stats.py`, `system_state['studio_stats_<slug>']`, fase final de «Recolectar stats» (`source='studio'`, frescura 14 d, no sobrescribe si falla), `GET /api/growth-experiment/studio-stats`, `scripts/collect_yt_studio_stats.py`, `scripts/ypp_hours_compare.py`; el tablero solo usa Studio para YPP |
| **G. Documentación** | Páginas desactualizadas tras las correcciones | Esta README, `03-seguimiento`, `02-registro-intervenciones`, `05-automatizacion`, `04-informe-final`, `docs/experiments/README.md` y ADR 2026-12-15 |

Detalle operativo de Studio en [06-studio-stats](06-studio-stats.md) y del
controlador/gates en [05-automatizacion](05-automatizacion.md).

## Relación con los experimentos E1–E5

`docs/experiments/E1-E5.md` sigue con sus cinco experimentos en estado
**pendiente**. Este experimento **los reutiliza y los absorbe**: cada uno se
registra aquí con su métrica y su ventana, sin duplicar la redacción original. El
mapeo está en [02-registro-intervenciones.md](02-registro-intervenciones.md#4-experimentos-e1e5-absorbidos).

## Implementación asociada

- `config/growth_experiment.py` — alcance declarativo: lista cerrada
  `EXPERIMENT_SLUGS`, identidad editorial por canal, gates y kill-switch
  (`GROWTH_EXPERIMENT_ENABLED`, desactivado por defecto). No importa el pipeline ni
  lee la base de datos.
- `scripts/growth_experiment_baseline.py` — baseline reproducible, solo lectura y
  solo lista cerrada.
- `scripts/growth_experiment_weekly.py` y `api/services/growth_weekly.py` —
  tablero e informe semanal automáticos (cohortes `experiment`/`legacy`, YPP
  solo de origen Studio).
- `scripts/purge_off_niche_planned.py` — purga de drafts/planificados fuera de
  nicho (dry-run por defecto).
- `pipeline/yt_studio_stats.py` — lectura de horas YPP y suscriptores desde
  YouTube Studio.
- `tests/test_growth_experiment_scope.py` — verifica que un canal ajeno nunca se
  considera participante.

La documentación describe la intención y las reglas; si el código y esta ficha
discrepan, se corrige el código o se actualiza la ficha, pero no se deja la
diferencia sin registrar.

## Qué no es este directorio

- No es una promesa de monetización. Los objetivos a día 60 son un primer salto
  medible; la convergencia hacia 4.000 horas exige un ritmo muy superior y se
  proyecta, no se garantiza (ver [01-baseline](01-baseline.md#10-objetivos-a-día-60)).
- No es un cambio de la cadencia base ni una relajación de los invariantes
  anti-strike. Ver [invariantes](00-ficha-experimento.md#9-invariantes-que-no-se-relajan).
- No contiene datos de producción en vivo: las cifras de baseline están
  congeladas a la ventana 2026-11-11 → 2026-12-08.
