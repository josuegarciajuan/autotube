# 02 — Registro de intervenciones

Bitácora única del experimento. **Toda intervención se anota antes de aplicarla**;
sin fila previa, un cambio es una modificación sin medición y no se considera parte
del experimento.

- **Última revisión:** 2026-12-15
- **Estado del registro:** fase 1 **iniciada el 2026-12-11T10:19:38 UTC**
  (fecha sellada en `system_state['growth_experiment_started_at']`). Las filas de
  S1 están **aplicadas** (salvo I-04, ahora en curso con lectura automática de
  Studio); las de S2–S3 tienen estado real declarado (ver
  [Estado de implementación S2–S3](#3-detalle-de-fases)).

## 1. Plantilla y convenciones

| Columna | Contenido | Regla |
|---|---|---|
| `ID` | `I-NN` correlativo | No se reutiliza |
| `Fecha` | `AAAA-MM-DD` de aplicación, o `S1`…`S8` si aún no hay fecha | La fecha real sustituye a la semana al ejecutar |
| `Canal` | `canal2`…`canal5`, o `conjunto` | Nunca «todos» |
| `Cambio` | Qué se modifica exactamente | Una variable por fila |
| `Motivo` | Evidencia o hipótesis que lo justifica | Con cifra o referencia |
| `Métrica de evaluación` | Una sola métrica principal | Fórmula y ventana |
| `Resultado esperado` | Dirección y magnitud pre-registrada | No se cambia después |
| `Reversible` | `sí` / `no` | Si es `no`, exige confirmación explícita |
| `Estado` | `planificada` / `en curso` / `aplicada` / `revertida` / `descartada` | — |

Estados: una fila pasa a `aplicada` cuando el cambio está en producción y a
`revertida` si se retira; en ambos casos se añade el resultado medido en la columna
de evaluación (o enlaza a [03-seguimiento](03-seguimiento.md)).

## 2. Bitácora

| ID | Fecha | Canal | Cambio | Motivo | Métrica de evaluación | Resultado esperado | Reversible | Estado |
|---|---|---|---|---|---|---|---|---|
| I-01 | 2026-12-11 | conjunto | Instrumentación: extracción semanal de baseline y tablero por canal | Sin medición no hay experimento | Cobertura del tablero (campos completos / campos definidos) | 100 % de campos del tablero con dato | sí | aplicada |
| I-02 | 2026-12-11 | conjunto | Límites editoriales activos: núcleo cerrado por canal y bloqueo de duplicados | Dispersión temática y canibalización | Afinidad temática (proporción de piezas de núcleo) | ≥ 70 % de piezas en núcleo | sí | aplicada |
| I-03 | 2026-12-11 | conjunto | Cooldown semántico 45–60 días por canal | Ráfagas del mismo tema (p. ej. Anticitera) | Reutilización de tema antes de 45 d | 0 reutilizaciones | sí | aplicada (más estricta) |
| I-04 | S1 | conjunto | Registro de horas YPP por canal (carencia corregida) | Hoy solo hay un valor global vacío | Horas YPP registradas por canal | 4/4 canales con dato y fecha | sí | en curso (lectura Studio automática) |
| I-05 | 2026-12-11 | conjunto | Sin bonus. Semana de observación con reglas ya activas | El bonus exige gates con datos | — | Base medida sin interferencia | sí | aplicada |
| I-06 | S2–S3 | canal2 | Largos nacidos del 10 % de shorts con mejor vistas+retención+subs (siembra automática en S2–S3) | Largos con ~30 impresiones y 4 vistas de mediana | Mediana de impresiones por largo a 7 d | > suelo absoluto (50 impr. / +15 %) | sí | auto (implementada) |
| I-07 | S2–S3 | canal3 | Packaging: título y miniatura como variable única | 116.196 impresiones y CTR 1,66 %: cuello de botella en clic | CTR ponderado de largos | +15 % relativo | sí | manual |
| I-08 | S2–S3 | canal4 | Casos reales específicos (persona + lugar + fecha + amenaza + consecuencia) | Minutos de largos −56 % y títulos genéricos | Minutos por largo a 7 d | Estabilizar y luego crecer | sí | manual |
| I-09 | S2–S3 | canal4 | Duración alineada al objetivo del canal (10–18 min) | Mediana real 22,6 min frente al objetivo | Retención media | +2 pp | sí | activa |
| I-10 | S2–S3 | canal5 | Afinidad médica estricta: purga de crimen, paranormal, puentes e historia general | Canal cae en vistas totales con 88.652 impresiones | Proporción de piezas médicas de núcleo | ≥ 80 % | sí | activa |
| I-11 | S2–S3 | canal5 | Packaging de largos (título/miniatura) sobre casos de núcleo | CTR de largos 1,29 % con 78.613 impresiones | CTR ponderado de largos | +15 % relativo | sí | manual |
| I-12 | S2–S3 | conjunto | Cluster short → largo obligatorio (2–3 shorts + 1 largo) | H2: los shorts son el motor de alcance | Vistas del largo atribuidas al cluster | +20 % sobre largos sin cluster | sí | auto (asociación) |
| I-13 | S4–S6 | canal2/3/4/5 | Activación del +15 % por canal, solo al superar los gates (automática: controlador) | H4: volumen después de identidad y packaging | KPI principal del canal (subs y horas) | Mejora sin degradar guardarraíles | sí | planificada (automática) |
| I-14 | S4–S6 | canal con gate superado | Escalado de pilares ganadores (2–3 clusters con mejor rendimiento) | Repetir lo que funciona con criterio | Rendimiento por cluster | Mediana del pilar ≥ mediana del canal | sí | planificada |
| I-15 | S4–S6 | canal con KPI ≥ −15 % en 2 ventanas | Retirada del bonus (solo slots extra) | Regla de retirada | KPI principal del canal | Recuperación al nivel previo | sí | planificada (automática) |
| I-16 | S7–S8 | conjunto | Consolidación y comparación formal contra baseline | Cierre del ciclo | Delta de KPI a 28 d | Documentado en el informe | sí | planificada |
| I-17 | S7–S8 | conjunto | Series con los 2–3 clusters ganadores | Convertir hallazgos en formato repetible | Vistas y horas por serie | ≥ mediana del canal | sí | planificada |
| I-18 | S7–S8 | conjunto | Proyección YPP actualizada (marcada como estimación) | Decidir siguiente fase | Horas YPP/mes proyectadas | Proyección con rango, no cifra única | sí | planificada |

`S1` = semana 1 desde el inicio; `S2–S3` = semanas 2 y 3; `S4–S6` = semanas 4 a 6;
`S7–S8` = semanas 7 y 8. Al sellar la fecha de inicio, cada `S` se sustituye por su
rango de fechas real.

### Resultados de S1 — 2026-12-11 (fase 1 aplicada)

| ID | Qué se hizo exactamente | Verificación |
|---|---|---|
| I-01 | Baseline reproducible (`scripts/growth_experiment_baseline.py`, solo lectura) y fecha de inicio sellada (`python3 scripts/growth_experiment_start.py --apply`) | `system_state['growth_experiment_started_at'] = 2026-12-11T10:19:38` |
| I-02 | `NICHE_BLOCKED_TOPICS` escrito en la config de cada canal **y** en el espejo `channels.config_json`; el veto ahora exige **token exacto** (el matching por prefijo bloqueaba `video` por `videojuego` y `fantástico` por `fantasma`) | Los 5 títulos de deriva observados dan `off_niche`; los 4 controles on-niche siguen pasando |
| I-03 | Sin cambios de código: el registro `consumed_topics` (4.198 temas) ya aplica veto por similitud **sin ventana temporal**, más estricto que el cooldown de 45–60 días del diseño | Tema repetido → descartado en `phase_generate_script` |
| I-04 | **En curso (corregida 2026-12-15).** La fase final `studio` de «Recolectar stats» (y `scripts/collect_yt_studio_stats.py --apply`) lee horas YPP públicas y suscriptores de YouTube Studio con `source='studio'`; `--set-ypp` queda como setter manual de override | Ver [06-studio-stats](06-studio-stats.md); pendiente primera captura real en producción |
| I-05 | Sin bonus de volumen; la cadencia base (2 largos + 3 shorts por canal/día, +1 largo de rotación) queda intacta | Perfil de pacing sin cambios |

Interruptor del experimento: `GROWTH_EXPERIMENT_ENABLED=1` en el drop-in
`/etc/systemd/system/autotube-panel.service.d/30-growth-experiment.conf`.

## 3. Detalle de fases

### Fase 1 — Semana 1: instrumentación y baseline

Objetivo: poder medir antes de tocar nada editorial.

- Extracción y congelación del baseline de 28 días ([01-baseline](01-baseline.md)).
- Tablero por canal operativo ([03-seguimiento](03-seguimiento.md)).
- Límites editoriales de [00-ficha §10](00-ficha-experimento.md#10-rumbo-editorial-por-canal)
  activos y bloqueo de duplicados por cooldown.
- Registro de horas YPP por canal corregido (I-04): sin este dato no hay proyección
  honesta.
- **Sin bonus en esta fase.** Cualquier mejora de la semana 1 es atribuible a las
  reglas editoriales, no al volumen.

Salida de la fase: baseline sellado, tablero completo, fecha de inicio registrada.

### Fase 2 — Semanas 2 y 3: experimentos por canal

Objetivo: una variable por canal, medida con cohortes de 7 días.

- **canal2:** largos sembrados desde el 10 % de shorts con mejor combinación de
  vistas, retención y suscriptores (I-06). Es el experimento E3 absorbido.
- **canal3:** packaging de título y miniatura como variable única (I-07). E2.
- **canal4:** casos reales específicos (I-08) y duración alineada (I-09). E4 en la
  parte de duración.
- **canal5:** afinidad médica estricta (I-10) y packaging (I-11). E1 en la parte de
  packaging.
- **Todos:** cluster short → largo (I-12). E5.

Salida de la fase: primera lectura de gates por canal. Ningún bonus antes de tener
dos semanas de cohortes comparables.

### Fase 3 — Semanas 4 a 6: activación condicionada

Objetivo: subir volumen **solo** donde el gate se ha superado.

- Activación del +15 % por canal (I-13). Si el gate no se cumple, el canal sigue en
  base y se documenta por qué.
- Escalado de los pilares que mejor rinden (I-14).
- Retirada del bonus si el KPI cae ≥ 15 % en dos ventanas consecutivas (I-15). Se
  retiran solo los slots extra; la base no se toca.
- Los invariantes de [00-ficha §9](00-ficha-experimento.md#9-invariantes-que-no-se-relajan)
  siguen mandando sobre el bonus.

### Fase 4 — Semanas 7 y 8: consolidación

Objetivo: cerrar con evidencia, no con impresiones.

- Comparación formal contra baseline con cohortes de edad equivalente (I-16).
- Series con los 2–3 clusters ganadores (I-17): qué formato, qué estructura, qué
  cadencia.
- Proyección YPP actualizada (I-18), marcada como estimación y con rango.
- Borrador de [04-informe-final](04-informe-final.md).

### Estado de implementación S2–S3 (registro declarativo)

Fuente única: `config/growth_experiment.py::S2_S3_INTERVENTIONS`. Se expone en
`GET /api/growth-experiment/status` (`interventions_s2_s3`),
`GET /api/growth-experiment/interventions` y `phase_summary["S2_S3"]`. Los
estados (`auto` / `activa` / `manual`) y sus kill-switches se declaran en esa
tupla y se reflejan en la tabla de [02-registro §2](#2-bitácora).

> **Nota 2026-12-15 — correcciones post-S1.** Tras la auditoría de S1 se aplicó:
> guardia semántica de nicho fail-closed para canal2–5 (I-10, bloque A),
> cohorte `experiment_cohort` con backfill sellado y purga de planificación fuera
> de nicho (bloque B), salvaguardas de gates/drenaje/frescura del tick (bloque F),
> tablero e informe semanal automático (bloque D) y lectura de horas YPP reales
> desde Studio (I-04, bloque C). Decisión y consecuencias:
> [ADR-20261215](../adr/ADR-20261215-nicho-fail-closed-cohorte-experimento.md).

| ID | Implementación | Kill-switch | Nota / procedimiento |
|---|---|---|---|
| I-06 | `auto` | `GROWTH_INTERVENTION_I06_ENABLED=true` | `_seed_topics_from_shorts` (idempotente, con `experiment_cluster_id`) → `topic_demand_candidates`; el orquestador lee los persistidos y prioriza `shorts_winner` como candidatos; el guard semántico sigue filtrando. |
| I-07 | `manual` | — | Una variable por lote (título/miniatura) en canal3; registrar fecha y medir CTR ponderado de la cohorte 8–14 d. |
| I-08 | `manual` | — | Revisar guiones de canal4: exigir persona + lugar + fecha + amenaza + consecuencia antes de aprobar. |
| I-09 | `activa` | revertir `config/canal4_config.py` | `VIDEO_AVERAGE_DURATION_MIN=14 ± 4` (`PROD_VIDEO_DURATION_MIN/MAX=10/18`), alineado con la DB; test de `duration_policy`. |
| I-10 | `activa` | `NICHE_SEMANTIC_GUARD_ENABLED` | Guardia semántica fail-closed + vetos exactos + `scripts/purge_off_niche_planned.py`. |
| I-11 | `manual` | — | Igual que I-07 sobre casos de núcleo médico en canal5. |
| I-12 | `auto` (asociación) | `GROWTH_INTERVENTION_I12_ENABLED=true` | `experiment_cluster_id` (migración v78) en `topic_demand_candidates`, `videos` y `shorts`; se propaga del tema sembrado al largo. El empaquetado completo 2–3 shorts + 1 largo sigue siendo operativo: elegir un tema sembrado, publicar 2–3 shorts derivados y después el largo con el mismo `experiment_cluster_id`; comparar vistas del largo contra largos sin cluster. |

## 4. Experimentos E1–E5 absorbidos

`docs/experiments/E1-E5.md` mantiene los cinco en estado **pendiente**. Este
experimento **los reutiliza y absorbe** sin duplicar su redacción: la definición
(hípótesis, cambio, guardarraíl, muestra y criterio de éxito) sigue siendo la del
archivo original; aquí solo se registra la ejecución y su métrica.

| Exp. | Canal | Métrica principal (original) | Se ejecuta en | Intervención |
|---|---|---|---|---|
| E1 | canal5 | CTR ponderado de largos | S2–S3 | I-11 |
| E2 | canal3 | CTR ponderado de largos | S2–S3 | I-07 |
| E3 | canal2 | Mediana de impresiones por largo | S2–S3 | I-06 |
| E4 | canal4 | Retención media y duración media vista | S2–S3 | I-09 |
| E5 | conjunto | Vistas del largo atribuidas a shorts/sugeridos | S2–S3 | I-12 |

Reglas de convivencia:

1. **No se duplica la redacción.** Si hay que cambiar una definición, se edita
   `E1-E5.md` y se referencia el commit; aquí no se reescribe el texto.
2. **El estado de E1–E5 cambia a «en curso»** cuando la intervención asociada pasa a
   `aplicada`, y a «concluido» con el resultado anotado en ambos sitios.
3. **E1–E5 no tenían +15 % de volumen.** El bonus es una capa nueva de este
   experimento, no forma parte de ninguno de los cinco.

## 5. Cómo se registra un resultado

1. Anotar la fecha real de aplicación (sustituye a `S`).
2. Extraer la métrica con la ventana indicada y la fecha de extracción.
3. Comparar con cohorte de edad equivalente, no con totales brutos.
4. Escribir el resultado junto a la fila (`+X % vs baseline, ventana A→B`) o enlazar
   a la sección de [03-seguimiento](03-seguimiento.md).
5. Si el resultado contradice el esperado, **no se borra la fila**: se marca
   `descartada` o `revertida` y se explica qué falló.
