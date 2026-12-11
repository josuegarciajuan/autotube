# 00 — Ficha del experimento

- **Nombre:** Crecimiento por identidad temática y clusters (nov–dic 2026)
- **Identificador corto:** `growth-2026-12`
- **Estado:** diseñado, no iniciado
- **Ventana:** 60 días desde la fecha de inicio, que se sella al arrancar la fase 1
  (ver §2). Hoy no hay fecha sellada.
- **Última revisión:** 2026-12-11

## 1. Alcance exclusivo

Participantes, **lista cerrada**:

| Slug | Nombre | Cuenta Google / proyecto GCP |
|---|---|---|
| `canal2` | Sincronías | `youtube-uploads-automation` |
| `canal3` | Civilizaciones Olvidadas | `youtube-uploads-automation` |
| `canal4` | Expediciones sin retorno | `autotube-expediciones` |
| `canal5` | Anomalías Médicas | `autotube-expediciones` |

> **Advertencia de alcance.** Este experimento fue diseñado exclusivamente para
> canal2, canal3, canal4 y canal5. Sus conclusiones no deben aplicarse
> automáticamente a otros canales. Los canales creados posteriormente requieren una
> estrategia independiente basada en su etapa de lanzamiento, temática, audiencia y
> datos propios.

Se prevé la creación de **cuatro canales nuevos** en paralelo. Quedan fuera del
experimento por defecto, sin excepciones implícitas:

- **Sin +15 % de volumen.** Los slots extra nunca se conceden por «canal activo».
- **Sin reglas editoriales del experimento** (clusters obligatorios, cooldown
  semántico, reparto 70/20/10). Su estrategia de lanzamiento se define aparte.
- **Sin influir en métricas ni conclusiones.** No entran en los agregados, ni en las
  medianas de gate, ni en la comparación contra baseline.
- **Estrategia propia de lanzamiento**, basada en su etapa (canal nuevo sin
  histórico), temática, audiencia y datos propios.

### Regla técnica de exclusión

1. **Comprobación de pertenencia antes de actuar.** Todo componente del experimento
   resuelve primero si el slug está en la lista cerrada. Fuera de la lista: no-op.
2. **Prohibido «todos los canales activos».** Ningún selector del experimento puede
   ser `active`, `all` o equivalente. La lista es explícita.
3. **Sin tocar valores compartidos.** El experimento no cambia defaults del sistema,
   el perfil de pacing global, los topes por cuenta ni `config_json` que se hereden a
   canales nuevos. Los slots extra son **aditivos y por canal**.
4. **Fail-closed ante la duda.** Si no se puede demostrar la pertenencia (slug
   ausente, error de resolución), el componente no aplica bonus ni reglas.

La lista cerrada vive en un único lugar del código, la constante inmutable
`EXPERIMENT_SLUGS` de `config/growth_experiment.py`, con helpers
`is_participant()`, `assert_participant()` y `experiment_active()`. No está
repartida en condicionales por el pipeline. Cualquier ampliación de la lista es un
cambio de alcance explícito que debe revisarse en esta ficha antes de tocar el
código.

## 2. Ventana y sellado de fecha

- **Duración:** 60 días naturales desde el inicio.
- **Fecha de inicio: 2026-12-11T10:19:38 UTC (sellada).** Registrada en
  `system_state['growth_experiment_started_at']` y en la bitácora
  ([02](02-registro-intervenciones.md), I-01). Propósito: día 60 el 2027-02-08
  (ventana inclusiva de 60 días); la fecha de cierre se revisa al redactar el
  informe final.
- **Cómo se sella y se comprueba:** `python3 scripts/growth_experiment_start.py`
  (dry-run) y `--apply` para escribir. Es idempotente: si la clave ya existe no la
  pisa, y no duplica la intervención I-01. Sirve también como verificación de que
  la configuración efectiva del guardián de nicho está activa.
- **Interruptor del experimento:** variable de entorno
  `GROWTH_EXPERIMENT_ENABLED=1` en el servicio (`autotube-panel`). Por defecto el
  código la considera **desactivada**; desactivarla no revierte los límites
  editoriales ya escritos en la configuración de los canales.
- **Fin:** `inicio + 59 días` si se cuentan días de calendario inclusivos; el
  informe final se redacta con la ventana completa de 60 días. La ventana de cierre
  exacta se anota junto a la fecha de inicio.
- **Regla de ventana:** todas las comparaciones usan ventanas de 28 días completas
  (o 7 días para el control semanal), nunca ventanas parciales, salvo el propio día
  60, que se compara contra los 28 días inmediatamente anteriores al inicio.

## 3. Punto de partida

Resumen; cifras completas en [01-baseline](01-baseline.md).

- Los cuatro canales publican con una cadencia alta (2 largos + 3 shorts por
  canal/día, más el bonus de rotación de +1 largo) y el alcance no acompaña: hay
  canales con impresiones de largos muy por debajo de lo que su volumen de
  publicación sugiere.
- La audiencia de shorts es la que trae suscriptores; los largos aportan horas pero
  con distribuciones muy desiguales entre canales.
- El crecimiento reciente es heterogéneo: canal3 y canal4 crecen en vistas totales,
  canal5 cae con fuerza respecto a la ventana anterior y canal2 crece desde una base
  de distribución muy baja.
- La medición tiene un hueco conocido: **no hay registro por canal de horas YPP
  confirmadas** (el sistema solo guarda un valor global vacío). Se corrige en fase 1.

La hipótesis de trabajo es que el problema dominante **no es la cantidad** sino la
**coherencia temática y el empaquetado**: canales con identidad difusa o títulos
genéricos reciben impresiones que no convierten, y los shorts no se explotan como
sembrado de largos.

## 4. Hipótesis principal

> Si cada canal publica solo sobre un núcleo temático propio (identidad nítida),
> cada largo nace como un cluster con 2–3 shorts que lo alimentan, y el volumen
> sube un 15 % **solo después** de que el canal demuestre que su distribución
> responde, entonces mejoran a la vez suscriptores y horas de largos en los cuatro
> canales, sin degradar CTR, retención ni cumplimiento de políticas.

Sub-hipótesis operativas:

- **H1 (identidad):** reducir la dispersión temática sube la afinidad de audiencia y
  con ella la retención y la conversión a suscriptor.
- **H2 (clusters):** un largo con shorts de soporte recibe más señal inicial y más
  tráfico cruzado que un largo aislado.
- **H3 (empaquetado):** en canales con impresiones altas y CTR bajo, el cuello de
  botella es título/miniatura, no el tema.
- **H4 (volumen condicionado):** subir volumen antes de arreglar identidad y
  empaquetado amplifica el desperdicio; subirlo después lo aprovecha.

## 5. Objetivos a día 60

Objetivo declarado: **mejorar suscriptores y horas de largos en los cuatro canales
a la vez**, no ganar en uno a costa de otro.

| Canal | Suscriptores / 28 d (objetivo día 60) | Horas públicas de largos / 28 d |
|---|---|---|
| canal2 Sincronías | ≥ 70 | ≥ 30 h |
| canal3 Civilizaciones | ≥ 65 | ≥ 250 h |
| canal4 Expediciones | ≥ 55 | ≥ 140 h |
| canal5 Anomalías Médicas | ≥ 45 (rumbo a 65) | ≥ 200 h |

Lectura honesta de la tabla (no son objetivos homogéneos):

- **canal2:** 8 h → 30 h es un salto grande que solo es posible si se recupera la
  distribución de largos (hoy ~30 impresiones por largo). Los suscriptores ya crecen
  (+54 en 28 d); el objetivo es sostenerlos, no duplicarlos.
- **canal3:** parte de ~257 h, por encima del objetivo (≥ 250 h). Es un objetivo de
  **no regresión** con margen; el salto real debe venir de suscriptores (59 → ≥ 65).
- **canal4:** parte de ~156 h, también por encima de las ≥ 140 h pedidas. Igual que
  canal3: no regresión en horas y salto en suscriptores (36 → ≥ 55).
- **canal5:** dobla en dificultad. Cae en vistas totales en la ventana reciente y
  necesita a la vez afinidad temática y recuperación de horas (128 → 200 h).

**Estos objetivos son un primer salto, no una promesa de monetización.** La
convergencia hacia las 4.000 horas públicas en ~12 meses exige, de media, del orden
de **300–330 h/mes por canal** de forma sostenida. Ningún objetivo de 60 días se
acerca por sí solo a esa cifra; el experimento mide si el sistema empieza a moverse
en esa dirección.

## 6. Métricas primarias y guardarraíles

| Nivel | Métrica primaria | Guardarraíles |
|---|---|---|
| Canal (conjunto) | Suscriptores netos / 28 d y horas públicas de largos / 28 d | CTR ponderado de largos; retención; strikes/eliminaciones |
| Largos | Mediana de impresiones por vídeo a 7 d; horas por vídeo a 7 d | CTR ponderado; retención; duración media vista |
| Shorts | Mediana de vistas por vídeo a 7 d | Subs por 1.000 vistas; duración media vista; afinidad temática |
| Operación | Slots extra activos y su rendimiento incremental | Cola de subida, cuota, espaciado, incidencias |

Reglas de medición:

- **Cohortes de edad equivalente:** un vídeo se compara a 7 días con otros vídeos a 7
  días, nunca con un vídeo de 40 días.
- **Mediana, no media,** para impresiones y vistas por vídeo: la distribución tiene
  colas largas y la media la dominan uno o dos vídeos.
- **CTR ponderado por impresiones**, no media de CTRs por vídeo.
- **El CTR de shorts no se calcula como vistas/impresiones.** Es una métrica distinta
  de la de largos (ver §12).
- **Una métrica primaria por intervención**, pre-registrada en la bitácora.

## 7. Reglas del experimento

### 7.1 Cadencia base intacta

La base **no se toca**:

- **2 largos + 3 shorts por canal y día.**
- **Bonus de rotación:** +1 largo al canal que ese día está en fase `largos+1`
  (un solo canal por día; ≈ **9 largos/día** entre los cuatro canales).
- La autoridad de cadencia sigue siendo la configuración de programación del panel
  (`channel_delivery_state.override_json`), no este experimento.

Estado operativo a tener en cuenta al arrancar:

- Dos canales ya superan el cupo de shorts del perfil y existe **backlog de shorts
  generados**: `short_drain_mode = true` desde 2026-11-30.
- Por tanto, **el bonus de shorts no puede concederse generando más**: mientras el
  modo drenaje esté activo, el +15 % de shorts se aplica como **slots publicados
  adicionales** solo si la cola lo permite; si no, se pospone. Generar para llenar
  una cola ya desbordada es un fallo, no una intervención.

### 7.2 Volumen extra: +15 %, condicionado y por canal

- **+15 % sobre la cadencia base del canal**, equivalente aproximado a **+2 largos y
  +3 shorts por semana**.
- Se concede **canal a canal**, nunca en bloque, y **solo si se superan los gates**
  de §8.
- Es **aditivo**: se añaden slots; no se reescribe la cadencia base ni el perfil.
- Es **reversible sin tocar la base**: retirar el bonus = dejar de añadir slots.

### 7.3 Reparto editorial 70/20/10

Cada canal publica, por ventana de 10 piezas (largos + shorts del cluster):

| Franja | Contenido | Regla |
|---|---|---|
| **70 %** | Núcleo del nicho del canal | Temas canónicos, los que definen la identidad |
| **20 %** | Adyacente justificado | Tema vecino con conexión explícita al núcleo; se anota el puente |
| **10 %** | Experimental | Temas nuevos; se miden aparte y no se promocionan sin pasar gates |

El 10 % experimental **no** es licencia para romper el rumbo editorial de §10.

### 7.4 Un tema pertenece a un solo canal

- Un tema (entidad + ángulo) se asigna a **un** canal. No se publica el mismo tema
  en dos canales del experimento.
- Si dos canales podrían cubrirlo, decide el encaje con el núcleo temático de §10 y
  se anota la decisión en la bitácora. El conflicto se resuelve **antes** de generar,
  no después.
- La regla existe para no canibalizar impresiones ni confundir a la audiencia.

### 7.5 Cooldown semántico de 45–60 días

- Un mismo tema (misma entidad y mismo ángulo) **no vuelve a publicarse en el mismo
  canal antes de 45 días**; el objetivo operativo es 60.
- Un tema ya tratado en largo puede reaparecer como short **del mismo cluster** solo
  dentro de su ventana de lanzamiento; fuera de ella, cuenta como reutilización y
  entra en el cooldown.
- El cooldown se comprueba contra el historial de títulos/temas del canal, no contra
  la memoria del operador.
- Objetivo: evitar ráfagas del mismo tema (p. ej. varias piezas de Anticitera en
  días) que ya han producido caídas de rendimiento en canal3.

### 7.6 Cada largo nace como cluster

Todo largo nuevo se planifica con **2–3 shorts de soporte**:

| Pieza | Función |
|---|---|
| Short de incidente / gancho | Presenta el caso y genera curiosidad |
| Short de decisión crítica / detalle | Profundiza en el punto que decide la historia |
| Largo | Desarrollo completo, con el tema ya «calentado» |

- Los shorts se publican **antes o alrededor** del largo, no semanas después.
- El cluster se registra como unidad: sus métricas se leen juntas.
- Si el largo no tiene shorts de soporte previstos, no se considera pieza del
  experimento (sigue siendo publicación normal de la cadencia base).

## 8. Gates para conceder el bonus y reglas de retirada

### 8.1 Gate común (obligatorio para cualquier bonus)

Se cumple **todo**:

- 0 strikes y 0 eliminaciones recientes en el canal.
- El tema pertenece al nicho del canal (§10).
- Sin duplicado cercano (cooldown y unicidad de tema respetados).
- Narración y assets válidos (gate de integridad superado).
- Capacidad operativa: cuota, cola de subida y espaciado dentro de límites.

Si falla un solo punto, no hay bonus esa semana. No hay excepciones «porque el canal
va bien».

### 8.2 Bonus de largos

Sobre cohortes de 7 días, frente al baseline del canal:

| Condición | Umbral |
|---|---|
| Mediana de impresiones por largo a 7 d | ≥ +15 % sobre baseline |
| Horas por largo | No empeoran |
| CTR ponderado de largos | No cae más de 10 % relativo |
| Retención | No cae más de 10 % relativo |
| canal2, además | Superar un **suelo absoluto de distribución** (ver nota) |

Nota sobre el suelo de canal2: su mediana actual de impresiones por largo es tan
baja (~30) que un +15 % relativo seguiría siendo distribución irrelevante. El suelo
absoluto se fija en fase 1 con los datos de las dos primeras semanas y se anota en
la bitácora **antes** de conceder el primer bonus. Mientras no exista ese valor
registrado, canal2 **no** recibe largos extra (sí puede recibir shorts).

### 8.3 Bonus de shorts

| Condición | Umbral |
|---|---|
| Mediana de vistas por short a 7 d | ≥ +15 % sobre baseline |
| Subs por 1.000 vistas | No empeora |
| Duración media vista | Estable o creciente |

Además: no se concede si `short_drain_mode` está activo y la cola no se está
vaciando, ni si el canal está en el tope duro diario.

### 8.4 Retirada (solo se retiran los slots extra)

- **Disparador:** el KPI principal del canal cae **≥ 15 % en dos ventanas
  consecutivas** (dos semanas seguidas, cohortes equivalentes).
- **Acción:** se suspenden los slots extra de ese canal. La cadencia base continúa
  sin cambios.
- **Reevaluación:** no se reintenta el bonus hasta que el KPI vuelva al menos al
  nivel previo a la caída durante una ventana completa.
- **Regla de oro:** nunca se retira base para «compensar»; se retira solo lo añadido.

## 9. Invariantes que no se relajan

El experimento **no** toca, ni siquiera cuando el volumen sube:

1. **Perfil de pacing** (`strike`/`recovery`/`normal`) y sus topes.
2. **Separación global entre subidas** de canales distintos.
3. **Caps por cuenta Google** (shorts y largos por separado).
4. **Filtros anti-strike** y **content safety** (temas sensibles, menores,
   autolesión, claims médicos, etc.).
5. **Warmup y ventana de subida** de 48 h.
6. **Gate de integridad de narración** y validación de assets.

Si el bonus entra en conflicto con un invariante, **gana el invariante** y el bonus
se pospone. Esto incluye el caso de cuota agotada o de canal con restricciones.

## 10. Rumbo editorial por canal

Cada canal tiene un núcleo cerrado. Lo que no encaja no se publica en ese canal
(aunque tenga potencial): se descarta o se reserva para otro canal, si encaja.

### 10.1 canal2 — Sincronías

- **Núcleo:** coincidencias documentadas, sincronicidad y Jung, probabilidad y
  patrones, historias conectadas.
- **Fuera:** fútbol, rescates, medicina o crimen **sin una coincidencia central**
  que sostenga la pieza.
- **Palanca:** sembrar largos desde el **10 % de shorts** con mejor combinación de
  vistas, retención y suscriptores.
- **Volumen:** no gana largos extra hasta superar el suelo absoluto de distribución
  (§8.2). Sí puede ganar shorts.

### 10.2 canal3 — Civilizaciones Olvidadas

- **Núcleo:** arqueología, ciudades perdidas, tecnologías antiguas, textos sin
  descifrar, civilizaciones anteriores al marco temporal habitual.
- **Fuera:** ráfagas del mismo tema (p. ej. varias piezas de Anticitera en pocos
  días). El cooldown de §7.5 es especialmente estricto aquí.
- **Palanca principal:** **packaging** (título y miniatura). Es el canal con más
  impresiones y CTR bajo: el cuello de botella es la conversión de impresión a clic.

### 10.3 canal4 — Expediciones sin retorno

- **Núcleo:** expediciones reales, desapariciones, supervivencia documentada,
  decisiones límite.
- **Empaquetado obligatorio:** sustituir títulos genéricos del tipo «¿podrías
  sobrevivir?» por la estructura **persona + lugar + fecha + amenaza + consecuencia**.
- **Cluster tipo:** short de incidente, short de decisión crítica y largo completo.
- **Palanca:** casos reales específicos y duración alineada al objetivo del canal.

### 10.4 canal5 — Anomalías Médicas

- **Núcleo:** enfermedades raras, diagnósticos imposibles, historia médica, casos
  clínicos con rigor.
- **Purga:** crimen, paranormal, «puentes» y historia general. Todo lo que no sea
  médicamente verificable sale del canal.
- **Volumen:** no recibe volumen extra hasta pasar el **gate de afinidad temática**
  (definido en fase 1 a partir de la proporción de piezas de núcleo y su
  rendimiento). Después, mismo derecho al +15 % que el resto.
- **Palanca:** afinidad estricta + packaging.

## 11. Kill-switch y reversión completa

**Kill-switch:** un único interruptor por experimento y, además, suspensión por
canal.

- **Global:** `GROWTH_EXPERIMENT_ENABLED` (variable de entorno leída por
  `config/growth_experiment.py`, **desactivada por defecto**). Al apagarla cesan las
  reglas de clusters, el cooldown forzado y todos los bonus. La cadencia base y los
  invariantes quedan exactamente como estaban.
- **Participación doble:** `experiment_active(slug)` exige kill-switch encendido
  **y** pertenencia a la lista cerrada. Un canal nuevo nunca queda activo por
  accidente, aunque el flag global esté encendido.
- **Por canal:** suspensión del canal sin afectar a los otros tres (se retiran sus
  slots extra; la base sigue).

**Criterio de reversión completa** (se apaga todo el experimento):

1. Dos ventanas consecutivas con caída de KPI ≥ 15 % en **la mayoría** de los
   canales, o
2. un strike o eliminación atribuible a una intervención del experimento, o
3. incapacidad operativa sostenida (cola, cuota o espaciado) que obligue a elegir
   entre el bonus y los invariantes.

En cualquiera de los tres casos se apaga el flag, se retiran **solo los slots
extra**, se deja la base intacta y se documenta el cierre en
[04-informe-final](04-informe-final.md).

## 12. Riesgos y límites de medición

| Límite | Consecuencia | Mitigación |
|---|---|---|
| El CTR de shorts **no** se deriva como vistas/impresiones | No se puede recalcular ni comparar con el de largos | Usar la métrica tal como la da la API; no mezclar formatos |
| Reporting API con latencia de hasta 48 h | Las cifras de 7 d pueden cambiar en la revisión siguiente | Cerrar ventanas con 72 h de margen; anotar la fecha de extracción |
| Las horas de Analytics **no** son horas YPP válidas | No sirven para proyectar monetización con precisión | Medir ambas; marcar la proyección como estimación |
| Sin registro por canal de horas YPP | Imposible saber la distancia real a monetización | Corregir en fase 1 (registro por canal) |
| Backlog de shorts y `short_drain_mode` | El +15 % de shorts puede no ser ejecutable | Aplicar bonus de shorts solo sobre cola drenada |
| Estacionalidad de noviembre–diciembre | Cambios de consumo por fechas | Comparar cohortes de edad equivalente y anotar el contexto |
| Temas compartidos entre canales | Canibalización | Un tema = un canal (§7.4) |

Riesgo editorial específico: subir volumen sobre un canal con identidad difusa
**empeora** la señal de audiencia. Por eso el bonus va después de los gates y no
antes.

## 13. Decisiones de implementación pendientes

Ninguna de estas decisiones está tomada; se resuelven en fase 1 y se registran en la
bitácora con fecha y responsable. No bloquean la redacción de la ficha.

| Decisión | Opciones | Quién decide |
|---|---|---|
| Dónde se sella la fecha de inicio | `system_state['growth_experiment_started_at']` o bitácora | Operador + implementación |
| Suelo absoluto de distribución de canal2 | Se fija con 2 semanas de datos | Operador |
| Gate de afinidad temática de canal5 | Proporción de piezas de núcleo + rendimiento | Operador |
| Cómo se aplican los slots extra | Aditivo por canal en la planificación | Implementación |
| Dónde se registra la suspensión por canal | `system_state` o configuración del experimento | Implementación |
| Registro de horas YPP por canal | Campo nuevo o tabla de seguimiento | Implementación |

Ya resueltas (no bloquean): la lista cerrada vive en `EXPERIMENT_SLUGS`
(`config/growth_experiment.py`) y el kill-switch es `GROWTH_EXPERIMENT_ENABLED`,
desactivado por defecto. La fecha de inicio sigue **sin sellar**.

## 14. Gobierno del experimento

- Toda intervención se anota **antes** de aplicarla en
  [02-registro-intervenciones](02-registro-intervenciones.md).
- Toda cifra que se use para un gate se extrae con fecha y ventana, y se anota.
- Cada semana se actualiza [03-seguimiento](03-seguimiento.md) y se revisa si algún
  gate cambia de estado.
- Al día 60 se redacta [04-informe-final](04-informe-final.md), se archive o no el
  experimento.
- Las páginas llevan marca de frescura y cadencia de revisión; una página sin
  revisar más de 30 días durante el experimento se considera obsoleta.
