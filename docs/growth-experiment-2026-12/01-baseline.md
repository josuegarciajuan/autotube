# 01 — Baseline medido

- **Fuente:** tabla `video_reach_daily` de la base de datos de producción,
  **solo lectura**.
- **Ventana reciente:** 2026-11-11 → 2026-12-08 (28 días).
- **Ventana anterior:** 2026-10-14 → 2026-11-10 (28 días).
- **Extracción:** 2026-12-11.
- **Estado:** cifras congeladas. No se recalculan retroactivamente; si una revisión
  posterior de la API cambia un valor, se anota como corrección en
  [02-registro](02-registro-intervenciones.md), no se sobrescribe en silencio.

Estas cifras son la referencia contra la que se comparan los gates de la
[00-ficha §8](00-ficha-experimento.md#8-gates-para-conceder-el-bonus-y-reglas-de-retirada).
Toda comparación futura debe usar **cohortes de edad equivalente**, no totales
brutos de ventanas distintas.

## 1. Total por canal — ventana reciente (28 días)

| Canal | Subs (snapshot) | Δ snapshot vs 28 d antes | Vistas | Impresiones | CTR pond. | Minutos vistos | ≈ Horas | Subs netos |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| canal2 Sincronías | 174 | +51 | 30.635 | 10.124 | 1,77 % | 4.856 | 81 | +54 |
| canal3 Civilizaciones | 391 | +55 | 30.689 | 116.196 | 1,66 % | 15.408 | 257 | +59 |
| canal4 Expediciones | 239 | +35 | 35.795 | 33.126 | 1,78 % | 9.335 | 156 | +36 |
| canal5 Anomalías | 234 | +18 | 12.981 | 88.652 | 1,32 % | 7.708 | 128 | +20 |

**Nota metodológica:** el Δ de snapshot y los subs netos no coinciden (p. ej. canal2:
+51 vs +54) porque miden cosas distintas: variación de la cifra absoluta de
suscriptores entre dos fechas, frente a altas menos bajas dentro del periodo. Para
los gates se usa **subs netos**.

## 2. Largos — ventana reciente (28 días)

| Canal | Publicados | Vistas | Impresiones | CTR | Minutos | ≈ Horas | Subs |
|---|---:|---:|---:|---:|---:|---:|---:|
| canal2 | 51 | 217 | 1.543 | 4,08 % | 495 | 8 | +3 |
| canal3 | 55 | 3.450 | 85.407 | 1,76 % | 10.624 | 177 | +14 |
| canal4 | 57 | 1.233 | 10.610 | 2,90 % | 4.178 | 70 | 0 |
| canal5 | 56 | 1.932 | 78.613 | 1,29 % | 6.823 | 114 | +11 |

Rendimiento unitario derivado. Son **cocientes agregados, no medianas**: sirven para
dimensionar el orden de magnitud. El informe semanal usa medianas reales por vídeo.

| Canal | Vistas / largo | Impresiones / largo | Minutos / largo |
|---|---:|---:|---:|
| canal2 | ≈ 4,3 | ≈ 30 | ≈ 9,7 |
| canal3 | ≈ 62,7 | ≈ 1.553 | ≈ 193 |
| canal4 | ≈ 21,6 | ≈ 186 | ≈ 73 |
| canal5 | ≈ 34,5 | ≈ 1.404 | ≈ 122 |

## 3. Shorts — ventana reciente (28 días)

| Canal | Publicados | Vistas | Impresiones | CTR | Minutos | Subs |
|---|---:|---:|---:|---:|---:|---:|
| canal2 | 74 | 30.408 | 8.523 | 1,34 % | 4.360 | +51 |
| canal3 | 80 | 27.226 | 30.712 | 1,37 % | 4.773 | +45 |
| canal4 | 76 | 34.560 | 22.446 | 1,25 % | 5.157 | +36 |
| canal5 | 59 | 11.049 | 10.028 | 1,57 % | 885 | +9 |

Los shorts aportan la mayor parte de los suscriptores netos en los cuatro canales.
Los largos aportan las horas.

## 4. Total por canal — ventana anterior (28 días)

| Canal | Vistas | Impresiones | CTR pond. | Subs netos |
|---|---:|---:|---:|---:|
| canal2 | 24.668 | 8.982 | 1,45 % | 47 |
| canal3 | 14.712 | 133.222 | 1,72 % | 31 |
| canal4 | 23.676 | 42.354 | 2,04 % | 38 |
| canal5 | 26.430 | 83.490 | 1,68 % | 50 |

## 5. Largos — ventana anterior (28 días)

| Canal | Vistas | Impresiones | CTR | Minutos |
|---|---:|---:|---:|---:|
| canal2 | 237 | 1.763 | 2,89 % | 623 |
| canal3 | 4.495 | 97.227 | 1,85 % | 11.420 |
| canal4 | 2.189 | 19.261 | 3,02 % | 9.523 |
| canal5 | 1.732 | 68.200 | 1,63 % | 5.167 |

## 6. Evolución largos: reciente vs anterior

Variación relativa de la ventana reciente sobre la anterior. Se incluye para situar
el punto de partida, **no** como conclusión causal.

| Canal | Vistas | Impresiones | CTR (pp) | Minutos |
|---|---:|---:|---:|---:|
| canal2 | −8,4 % | −12,5 % | +1,19 | −20,5 % |
| canal3 | −23,2 % | −12,2 % | −0,09 | −7,0 % |
| canal4 | −43,7 % | −44,9 % | −0,12 | −56,1 % |
| canal5 | +11,5 % | +15,3 % | −0,34 | +32,0 % |

Lectura operativa (observación, no conclusión):

- **canal2** mejora CTR de largos desde una base ínfima, pero pierde minutos: más
  clic, menos permanencia. Coherente con un problema de empaquetado y de tema.
- **canal3** mantiene horas pese a perder vistas: la retención sostiene el canal.
  Es el candidato natural a trabajar packaging.
- **canal4** pierde más de la mitad de minutos de largos. Es la señal más
  preocupante del baseline y justifica la línea editorial de casos reales + duración.
- **canal5** gana horas de largos (+32 %) mientras el total del canal cae: los
  largos funcionan mejor que el conjunto, lo que apunta a dispersión temática.

## 7. Horas de largos — últimos 365 días (Analytics)

| Canal | Horas de largos (365 d) |
|---|---:|
| canal2 | 27,5 |
| canal3 | 461,6 |
| canal4 | 280,8 |
| canal5 | 232,7 |

**Estas horas son una aproximación de Analytics y NO son horas YPP válidas.** No
sirven para calcular la elegibilidad de monetización. Se usan solo para dimensionar
el punto de partida.

## 8. Horas YPP confirmadas — carencia de medición

| Canal | Horas YPP confirmadas en Studio |
|---|---|
| canal2 | **sin registro** |
| canal3 | **sin registro** |
| canal4 | **sin registro** |
| canal5 | **sin registro** |

El sistema solo guarda un **valor global vacío**; no hay desglose por canal. Esto es
una **carencia de medición**, no un cero: no se puede saber hoy a qué distancia real
está cada canal de las 4.000 horas públicas.

**Acción de fase 1:** registrar horas YPP por canal (consulta manual en Studio o
campo nuevo en la base de datos) y anotar el valor y la fecha de consulta en
[03-seguimiento](03-seguimiento.md). Hasta entonces, cualquier proyección de
monetización se marca como **estimación no verificada**.

## 9. Cadencia de partida

| Concepto | Valor |
|---|---|
| Largos por canal y día (base) | 2 |
| Shorts por canal y día (base) | 3 |
| Bonus de rotación | +1 largo al canal en fase `largos+1` (uno por día) |
| Largos por día entre los 4 canales | ≈ 9 |
| Shorts por día entre los 4 canales | ≈ 12 (sujeto a topes y drenaje) |

Estado operativo relevante:

- **Dos canales ya superan el cupo de shorts del perfil.**
- Hay **backlog de shorts generados** y `short_drain_mode = true` desde
  **2026-11-30**.
- Consecuencia para el experimento: el +15 % de shorts se aplica sobre slots
  publicados, nunca generando más mientras la cola esté desbordada
  ([00-ficha §7.1](00-ficha-experimento.md#71-cadencia-base-intacta)).

## 10. Objetivos a día 60

| Canal | Subs netos / 28 d | vs baseline | Horas largos / 28 d | vs baseline |
|---|---:|---:|---:|---:|
| canal2 | ≥ 70 | +29,6 % | ≥ 30 h | +275 % |
| canal3 | ≥ 65 | +10,2 % | ≥ 250 h | −2,7 % (suelo) |
| canal4 | ≥ 55 | +52,8 % | ≥ 140 h | −10,2 % (suelo) |
| canal5 | ≥ 45 | +125 % | ≥ 200 h | +55,6 % |

- **canal3 y canal4** tienen objetivos de horas iguales o inferiores a su baseline.
  Son objetivos de **no regresión**, no de crecimiento. Se declaran así a propósito:
  fingir un salto donde no lo hay desvirtúa el experimento.
- **canal5** es el objetivo más exigente: doblar suscriptores y subir horas un 56 %
  partiendo de una caída de vistas totales.
- **canal2** necesita que la distribución de largos deje de ser residual; el
  objetivo de 30 h depende de eso, no de publicar más.

### Convergencia hacia 4.000 horas

4.000 horas en ~12 meses equivalen a **≈ 333 h/mes** de media por canal. Un ritmo
sostenible se mueve en **300–330 h/mes por canal** según el mes. Los objetivos de 60
días son un primer salto: ninguno de ellos, por sí solo, acerca a monetización.
La proyección se actualiza en el informe final con datos reales, y se etiqueta
siempre como estimación.

## 11. Control de calidad del baseline

Qué se puede y qué no se puede afirmar con estos datos:

| Afirmación | ¿Soportable? | Motivo |
|---|---|---|
| Comparar vistas, impresiones y minutos entre ventanas de 28 d | Sí | Misma fuente y misma longitud |
| Comparar CTR entre canales | Solo con cautela | CTR reportado no es reconstruible desde los agregados (ver abajo) |
| Recalcular CTR como vistas / impresiones | **No** | El CTR de la API no coincide con ese cociente (ni en largos ni en shorts) |
| Comparar CTR de shorts con CTR de largos | **No** | Son métricas de superficies distintas |
| Usar minutos de Reporting como horas YPP | **No** | Analytics no equivale a horas válidas de monetización |
| Atribuir cambios a una intervención antes de tiempo | **No** | Sin cohortes equivalentes y sin ventana completa |

**Sobre el CTR:** la columna se toma tal cual la reporta la API. No se reconstruye ni
se corrige con vistas/impresiones agregadas; hacerlo produce valores distintos y
llevaría a decisiones falsas. Los gates usan el CTR reportado, ponderado por
impresiones, y siempre en comparación relativa contra el mismo canal.
