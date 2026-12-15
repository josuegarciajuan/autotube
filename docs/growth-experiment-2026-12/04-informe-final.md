# 04 — Informe final (plantilla)

Plantilla de cierre del experimento. Se completa **al día 60**, con datos extraídos
y fechados, y sustituye al estado «en curso» de esta carpeta. Mientras no exista
fecha de inicio sellada, este documento es solo estructura.

Las celdas vacías de las tablas son **campos a rellenar por el responsable del
informe** en el cierre, con la extracción del día 60. No son datos ausentes ni
ceros.

> **Recordatorio (revisión 2026-12-15).** La proyección YPP y la columna «Horas
> YPP registradas» usan **solo** lecturas de YouTube Studio (`source='studio'`;
> ver [06-studio-stats](06-studio-stats.md)) y nunca la aproximación de Analytics
> de horas de largos. El informe debe comparar **cohorte `experiment` frente a
> baseline**, indicando aparte lo que sea `legacy` (material previo a la
> migración v77, que no puntúa en gates). Ver
> [ADR-20261215](../adr/ADR-20261215-nicho-fail-closed-cohorte-experimento.md).

## Metadatos

| Campo | Valor |
|---|---|
| Fecha de inicio | _(se sella en fase 1; ver [00-ficha §2](00-ficha-experimento.md#2-ventana-y-sellado-de-fecha))_ |
| Fecha de cierre | inicio + 60 días |
| Ventana de comparación | 28 d previos al inicio vs 28 d previos al cierre |
| Extracción de datos | fecha y hora, con margen de 72 h sobre el cierre |
| Canales | canal2, canal3, canal4, canal5 (lista cerrada) |
| Responsable del informe | operador del experimento |
| Versión | 1.0 (borrador → final) |

## 1. Resumen ejecutivo

_(Máximo 10 líneas. Debe responder: ¿mejoraron subs y horas en los cuatro canales a
la vez?, ¿qué medidas se mantienen?, ¿qué se retira?, ¿qué no se puede afirmar con
los datos? Lo completa el responsable con las cifras de §3 y §4.)_

## 2. Resultado por canal

Una sección por canal, con la misma estructura. Los valores de baseline salen de
[01-baseline](01-baseline.md); los de cierre, de la última instantánea de
[03-seguimiento](03-seguimiento.md).

### 2.1 canal2 — Sincronías

| Métrica | Baseline (28 d) | Cierre (28 d) | Δ |
|---|---:|---:|---:|
| Subs netos | 54 | | |
| Horas públicas de largos | 8 | | |
| Largos: mediana impresiones 7 d | ≈ 30 | | |
| Largos: CTR ponderado | 4,08 % | | |
| Shorts: mediana vistas 7 d | _(por cohorte)_ | | |
| Shorts: subs / 1.000 vistas | _(por cohorte)_ | | |

- **Objetivo:** ≥ 70 subs y ≥ 30 h. **Cumplimiento:** sí / no / parcial.
- **Intervenciones aplicadas:** I-06, I-12, I-13 si procede.
- **Qué se observó:** _(hechos medidos, no interpretación)_.
- **Lectura:** _(qué se puede y qué no se puede atribuir)_.

### 2.2 canal3 — Civilizaciones Olvidadas

| Métrica | Baseline (28 d) | Cierre (28 d) | Δ |
|---|---:|---:|---:|
| Subs netos | 59 | | |
| Horas públicas de largos | 257 | | |
| Largos: mediana impresiones 7 d | ≈ 1.553 | | |
| Largos: CTR ponderado | 1,76 % | | |
| Shorts: mediana vistas 7 d | _(por cohorte)_ | | |
| Shorts: subs / 1.000 vistas | _(por cohorte)_ | | |

- **Objetivo:** ≥ 65 subs y ≥ 250 h (suelo de no regresión). **Cumplimiento:** …
- **Intervenciones aplicadas:** I-07, I-12, I-13 si procede.
- **Qué se observó / lectura:** …

### 2.3 canal4 — Expediciones sin retorno

| Métrica | Baseline (28 d) | Cierre (28 d) | Δ |
|---|---:|---:|---:|
| Subs netos | 36 | | |
| Horas públicas de largos | 156 | | |
| Largos: mediana impresiones 7 d | ≈ 186 | | |
| Largos: CTR ponderado | 2,90 % | | |
| Shorts: mediana vistas 7 d | _(por cohorte)_ | | |
| Shorts: subs / 1.000 vistas | _(por cohorte)_ | | |

- **Objetivo:** ≥ 55 subs y ≥ 140 h (horas como suelo). **Cumplimiento:** …
- **Intervenciones aplicadas:** I-08, I-09, I-12, I-13 si procede.
- **Qué se observó / lectura:** …

### 2.4 canal5 — Anomalías Médicas

| Métrica | Baseline (28 d) | Cierre (28 d) | Δ |
|---|---:|---:|---:|
| Subs netos | 20 | | |
| Horas públicas de largos | 128 | | |
| Largos: mediana impresiones 7 d | ≈ 1.404 | | |
| Largos: CTR ponderado | 1,29 % | | |
| Shorts: mediana vistas 7 d | _(por cohorte)_ | | |
| Shorts: subs / 1.000 vistas | _(por cohorte)_ | | |

- **Objetivo:** ≥ 45 subs (rumbo a 65) y ≥ 200 h. **Cumplimiento:** …
- **Intervenciones aplicadas:** I-10, I-11, I-12, I-13 si procede.
- **Qué se observó / lectura:** …

## 3. Resultado conjunto

| Canal | Subs netos baseline → cierre | Horas largos baseline → cierre | ¿Mejora simultánea? |
|---|---|---|---|
| canal2 | 54 → | 8 → | |
| canal3 | 59 → | 257 → | |
| canal4 | 36 → | 156 → | |
| canal5 | 20 → | 128 → | |

**Veredicto de la hipótesis principal:** los cuatro canales mejoran subs y horas a
la vez — sí / no / mixto. Si es mixto, indicar qué canales y por qué no se considera
fallo de la hipótesis (p. ej. intervención no aplicada por gate).

**Comparación con la suma de canales:** _(evitar sumar canales con tamaños muy
distintos sin declararlo; usar medianas o porcentajes cuando corresponda)_.

## 4. Qué funcionó

Lista de medidas con evidencia:

| Medida | Evidencia | Fuerza de la evidencia |
|---|---|---|
| _(p. ej. sembrado de largos desde shorts)_ | _(Δ mediana, n de vídeos, ventana)_ | fuerte / moderada / débil |
| | | |

Criterio de fuerza:

- **Fuerte:** cohorte comparable, n suficiente, dirección consistente en dos ventanas.
- **Moderada:** una ventana, n limitado o mejora parcial.
- **Débil:** coincide con estacionalidad, n pequeño o mejora dentro del ruido.

## 5. Qué falló

| Medida | Qué se esperaba | Qué pasó | Causa probable | ¿Se descarta? |
|---|---|---|---|---|
| | | | | |

Incluir también las medidas **no aplicadas** por no superar el gate: un gate que no
se supera es un resultado, no un vacío.

## 6. Efecto real del +15 %

Solo para canales con bonus activo. El objetivo es separar el efecto del volumen del
efecto de las reglas editoriales.

| Canal | Semanas con bonus | Slots extra ejecutados | Incremento KPI vs base | Confusores declarados |
|---|---:|---:|---|---|
| canal2 | | | | |
| canal3 | | | | |
| canal4 | | | | |
| canal5 | | | | |

Preguntas que debe responder esta sección:

1. ¿El canal que recibió bonus mejoró **más** que el que no lo recibió, en cohortes
   equivalentes?
2. ¿El incremento se explica por más piezas o por mejor rendimiento por pieza?
3. ¿Hubo señales de saturación (CTR o retención a la baja al subir volumen)?
4. ¿Se retiró el bonus en algún canal por la regla de −15 % en dos ventanas?

Si no hay forma de aislar el efecto (p. ej. todos los canales recibieron bonus a la
vez), decirlo explícitamente y no presentar el incremento como causal.

## 7. Impacto en suscriptores y horas

| Canal | Subs netos 28 d | Horas largos 28 d | Horas YPP registradas | Fecha de consulta YPP |
|---|---:|---:|---:|---|
| canal2 | | | | |
| canal3 | | | | |
| canal4 | | | | |
| canal5 | | | | |

**Proyección YPP:** _(estimación con rango, no cifra única)_. Debe indicar:

- horas YPP reales por canal en la fecha de cierre (si se corrigió la carencia de
  fase 1);
- ritmo mensual observado durante el experimento;
- meses estimados para 4.000 h con ese ritmo, con un rango;
- supuestos (estacionalidad, cadencia mantenida, sin strikes).

**No se declara monetización conseguida en 60 días.** Si algún canal se acerca, se
dice; si no, también. La proyección es una herramienta de planificación, no una
promesa.

## 8. Riesgos observados

| Riesgo | ¿Se materializó? | Evidencia | Medida tomada |
|---|---|---|---|
| Strike o eliminación | | | |
| Saturación por volumen | | | |
| Canibalización entre canales | | | |
| Cola de subida / drenaje | | | |
| Cuota agotada | | | |
| Deriva temática (fuera de núcleo) | | | |
| Medición insuficiente (YPP, CTR, latencia) | | | |

## 9. Decisión por medida

| ID | Medida | Decisión | Motivo | Fecha |
|---|---|---|---|---|
| I-02 | Límites editoriales + duplicados | mantener / modificar / retirar | | |
| I-03 | Cooldown semántico | mantener / modificar / retirar | | |
| I-06 | Largos desde shorts (canal2) | | | |
| I-07 | Packaging (canal3) | | | |
| I-08 | Casos reales (canal4) | | | |
| I-09 | Duración (canal4) | | | |
| I-10 | Afinidad médica (canal5) | | | |
| I-11 | Packaging (canal5) | | | |
| I-12 | Cluster short → largo | | | |
| I-13 | +15 % por canal | | | |
| I-15 | Regla de retirada | | | |

Regla de decisión: **mantener** exige evidencia moderada o fuerte y ningún
guardarraíl degradado; **modificar** cuando hay señal pero el diseño era demasiado
amplio; **retirar** cuando no hay señal o hay coste operativo sin retorno.

## 10. No aplicable a canales nuevos

> Este experimento fue diseñado exclusivamente para canal2, canal3, canal4 y canal5.
> Sus conclusiones no deben aplicarse automáticamente a otros canales. Los canales
> creados posteriormente requieren una estrategia independiente basada en su etapa
> de lanzamiento, temática, audiencia y datos propios.

En concreto, **no** se traslada a un canal nuevo:

- el +15 % de volumen (un canal nuevo no tiene baseline ni gates que superar);
- el reparto 70/20/10 ni el cooldown, tal como están definidos aquí;
- los umbrales absolutos (suelo de canal2, objetivos de horas): dependen del tamaño
  y la edad del canal;
- las conclusiones de packaging: un título que funciona con 391 suscriptores no
  tiene por qué funcionar en un canal sin histórico.

Lo que **sí** puede servir como punto de partida para un canal nuevo, previa
validación con sus propios datos: el principio de identidad temática cerrada, el
cluster short → largo como formato, y la disciplina de medir por cohortes. Nada de
esto se aplica sin una ficha propia.

## 11. Anexos

- Baseline: [01-baseline](01-baseline.md).
- Bitácora: [02-registro-intervenciones](02-registro-intervenciones.md).
- Tablero y comandos: [03-seguimiento](03-seguimiento.md).
- Experimentos absorbidos: `docs/experiments/E1-E5.md`.
- Desviaciones del plan: _(lista de cambios respecto a la ficha, con motivo y fecha)_.
- Extracciones de datos: _(fecha, ventana y consulta usada en cada cifra del
  informe)_.
