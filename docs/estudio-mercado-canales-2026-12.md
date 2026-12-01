# Estudio de mercado de los canales 2026 (canal6-canal9) — dic 2026

> Complementa `docs/estudio-canales-2026.md` (que define nicho e identidad) con
> la validación de mercado hecha en dic-2026: competencia, keywords, fuentes
> para el modo viral, algoritmo/formato, riesgos de política y los parámetros de
> config que se derivan.
>
> **Estado:** canales locales (`active=0`, `egress_managed=0`). Sin cuenta, sin
> egress, sin subidas. Todo lo de aquí aplica solo a configuración local.

## Cómo leer este documento

- **Verificado**: comprobado con fuente en la sesión (políticas de YouTube,
  cifras de suscriptores de terceros, feeds RSS probados con `feedparser`).
- **[NO VERIFICADO]**: estimación de sector. Antes de comprometer presupuesto hay
  que validarlo con YouTube Analytics propio, vidIQ/TubeBuddy o Keyword Planner.

Los volúmenes de búsqueda, las horas pico y los RPM **no** están verificados: son
puntos de partida que se ajustan con datos reales a las 4-8 semanas.

## Resumen ejecutivo

| Canal | Nicho final | Viabilidad | Prioridad | Decisión de ángulo |
|---|---|---|---|---|
| canal7 ¿Sabías Esto? | Curiosidades con ángulo mito/realidad/origen/hispano | 3,5/5 (4 con ángulo propio) | 1 | Adoptado: no competir con «datos curiosos» genérico |
| canal8 Internet Oculto | Lost media, iceberg, ARGs, webs abandonadas | 3/5 | 2 | Sin casos con víctimas ni autolesión (ver alcance) |
| canal9 Un Minuto de Locura | Relato breve con giro (no «microdrama» actuado) | 3/5 | 3 | Ficción original; «historia real» reducida al 15 % |
| canal6 Viral o Falso | «¿Es real o falso?» sobre el viral de la semana | 3/5 | 4 | Voz IA anónima con transparencia total de fuentes |

## Decisiones tomadas (dic 2026)

1. **canal7** → ángulo *mito vs realidad + cosas cotidianas + curiosidades
   hispanas*. El genérico está saturado (CuriosaMente 4,67 M, Curiosos YT
   5,45 M).
2. **canal8** → solo temas de internet **sin daño real**: lost media encontrada,
   ARGs, Backrooms/liminal, webs abandonadas, misterios resueltos, historia de
   memes y foros. Fuera: muertes reales, autolesión/retos, menores, doxxing y
   creepypasta vendida como real. El filtro global `pipeline/content_safety.py`
   **no se toca** (protege a todos los canales).
3. **canal9** → relato breve con giro; ficción original; el 25 % de «historia
   real» baja al 15 %.
4. **canal6** → voz IA anónima con fuentes en pantalla y descripción (la
   transparencia compensa la falta de rostro); categoría **27 (Educación)** en vez
   de 25.
5. **Todos** → modo viral al ~30 % (`VIRAL_PER_DAY=0`, boost 0.3), cadencia baja
   al arrancar y revisión humana de las primeras piezas.

## Hallazgos por canal

### canal7 — ¿Sabías Esto?

- **Competencia**: CuriosaMente 4,67 M / 966 vídeos; QuantumFracture 4,04 M;
  Curiosos YT 5,45 M con 350 vídeos (verificado). El nicho genérico es océano
  rojo.
- **Subnichos defendibles**: mito vs realidad; cosas cotidianas y su origen;
  curiosidades hispanas (la competencia anglosajona no las cubre); datos con
  escala visual.
- **Keywords ES**: principal `curiosidades del mundo` (antes `datos curiosos`);
  secundarias `cosas que no sabías`, `mitos que creías ciertos`, `origen de las
  cosas`, `curiosidades de España`.
- **Formato**: long-form 8-12 min (media 10); shorts 20-40 s [NO VERIFICADO].
  Objetivo CTR 4-8 %, AVD ≥ 45-50 %.
- **Riesgo principal**: datos falsos y «inauthentic content». Mitigación: 2
  fuentes independientes por dato, sin absolutos sin verificar, revisión humana.

### canal8 — Internet Oculto

- **Competencia**: en inglés Nexpo (~4 M, mediana 48 min), Barely Sociable
  (~35 min), Wendigoon. En español no se localizó un líder de documental de
  internet con >1 M (impresión, no dato): Demie2 177 K, MundoCreepy.
- **Keywords ES**: principal `misterios de internet`; añadidas `lost media
  explicado`, `iceberg de internet`, `arg explicado`, `casos sin resolver de
  internet`, `analog horror explicado`. Fuera `deep web`.
- **Formato**: long-form **12-20 min (media 16)**. El config anterior era
  incoherente: 2.000-3.400 palabras son 14-23 min de audio, no 9-15.
- **Modo viral**: los canales grandes publican muy poco (Nexpo ~0,3
  vídeos/semana) y la lost media es evergreen → umbrales 150 k vistas / 180 días
  / 480 s.
- **Riesgo principal**: contenido perturbador sin desenlace informativo y casos
  con víctimas. Mitigación: siempre desenlace informativo, 3 fuentes por vídeo,
  alternancia de formatos, recreaciones IA rotuladas.
- **Pendiente operativo**: `@InternetOculto` parece ocupado (verificar antes de
  branding).

### canal9 — Un Minuto de Locura

- **Mercado**: los microdramas superaron 6.500 M de vistas en el 1.er semestre de
  2026 (+50 % interanual); YouTube lanzó *Shorts Series* (sep-2026, solo YPP).
  Lo que premia YouTube es el microdrama **serializado**.
- **Desajuste producto/keyword**: quien busca «microdramas» espera drama vertical
  actuado (ReelShort: romance/venganza, 70-80 % mujeres 18-45). Nuestro producto
  es relato narrado con giro → keyword principal `historias con giro`.
- **Monetización**: desde el 1-feb-2027, YPP exige 1.000 subs + 8.000 h o
  20 M de vistas de Shorts en 90 días; reparto de Shorts con suelo de 10 M. Con
  1 short/día no se llega sin un hit → la vía real son las **horas de las
  compilaciones**.
- **RPM**: shorts ≈0,01-0,07 USD /1.000 vistas (≈0,03 en España); long-form en
  España 1,5-9 USD. `MONETIZATION_TARGET_CPM` solo aplica al long-form.
- **Riesgo principal**: plantilla repetida. Mitigación: premisa y giro distintos
  por vídeo, sin texto de terceros, variedad de estructura.

### canal6 — Viral o Falso

- **Hueco**: los verificadores institucionales no pesan en YouTube (Newtral
  36 K, Chequeado 6,9 K). Los grandes en español son personalidades con rostro.
  Hueco real: «vídeo viral → rastreo de fuente → veredicto» rápido y recurrente.
- **Riesgo de reputación**: Maldita documentó 35 canales de IA que desinforman
  sobre política española y 1.046 «falsos médicos» con IA. Un canal de
  verificación faceless con voz sintética se parece a ese patrón → hay que
  compensar con transparencia total (fuentes en pantalla, correcciones públicas,
  sin estética de «ÚLTIMA HORA»).
- **Keywords ES**: patrón de búsqueda `es real o falso` (sí aparece en
  autocompletado, a diferencia de `verificar noticias virales`); `deepfake
  estafa`, `cómo detectar un deepfake`, `mito o realidad`.
- **Infraestructura de temas**: 10 feeds de verificación probados con
  `feedparser` el 1-dic-2026 (ver `RSS_FEEDS` en el config). AFP, AP, Reuters,
  Político Animal y Politifact responden 403/401/404/504 → descartados.
- **Formato**: long-form 8-12 min; shorts <60 s (un Short con claim activo de
  más de 1 min puede bloquearse globalmente).
- **Categoría**: 27 (Educación) para evitar el filtro de anunciantes de
  noticias/política.

## Cambios de configuración derivados

Compartidos (`config/_nuevos_2026.py`):

| Parámetro | Antes | Ahora | Motivo |
|---|---|---|---|
| `INTRO_VOICE_TEXT` | «Bienvenidos al canal.» | `""` | Contradice `SCRIPT_HOOK_RULE` y suena a plantilla |
| `TITLE_POWER_WORDS` | incluía `increíble`, `nadie`, «lo que no te contaron» | limpio | `title_tokens.BANNED_TOKENS` los rechaza |
| `VIRAL_PER_DAY` | 1 | 0 | ~90 % de vídeos espejo |
| `VIRAL_DAY_BOOST_WEIGHT` | 0.8 | 0.3 | ~30 % de slots virales |
| `CTA_TEXT_VARIANTS` | 3 | 6 | Rotación real de CTA |

Por canal: ver las tablas de `docs/estudio-canales-2026.md` (§ actualización
dic 2026) y los propios `config/canal{6,7,8,9}_config.py`.

Código:

| Cambio | Archivo | Motivo |
|---|---|---|
| `FICTIONAL_SOURCES_IN_METADATA` (default `True`, `False` en canal6/7) | `pipeline/script_generator.py` | El prompt de metadatos pedía «3-5 fuentes ficticias»: en un canal de verificación/documental una fuente inventada en la descripción es desinformación |
| Test de invariantes | `tests/test_canales_2026_config.py` | Evita que estas decisiones se rompan en silencio |

## Verificaciones ejecutadas (1-dic-2026)

- **Feeds RSS** con `feedparser`: canal6 los 10 OK; canal7 Muy Interesante, Quo,
  Naukas, ABC Ciencia, El Mundo Ciencia, 20minutos Ciencia OK (Xataka,
  XatakaCiencia y BBC Mundo Ciencia dan 404); canal8 Know Your Meme + Internet
  Archive OK (Lost Media Wiki 403; Reddit bloquea RSS con 429 desde el servidor).
- **Voces edge-tts**: disponibles `es-ES-Alvaro/Elvira/Ximena`, `es-MX-Dalia/
  Jorge`, `es-AR-Elena/Tomas`.
- **Subreddits**: no verificables desde el servidor (Reddit responde 429/403 a
  todas las consultas, también a subs conocidos). Los nombres añadidos son de la
  lista del estudio; si uno no existe, el plugin simplemente no aporta temas.
- **Palabras/minuto**: calculadas con `config/voice_timing.py` y el `VOICE_RATE`
  real de cada canal, no estimadas.

## Lo que NO se hizo (y por qué)

- No se tocó `pipeline/content_safety.py`: abrir el filtro para un canal pone en
  riesgo a todos (3 strikes en ago-2026).
- No se añadió tope de duración máxima al modo viral: canal9 lo tiene desactivado
  (`VIRAL_ENABLED=False`) y el resto usa long-form.
- No se activaron canales, ni cuentas, ni egress, ni OAuth: eso es de
  `specs/onboarding-canal-egress.md` y se gestiona aparte.
- No se hizo descubrimiento de canales fuente con yt-dlp: es una pasada de red
  sobre YouTube que se hará al activar el modo viral, para fijar los umbrales
  `VIRAL_*` con datos reales.
- No se rotaron voces por vídeo: el pipeline usa un `VOICE_ID` por canal; la
  variedad se busca por estructura de guion, no por voz.

## Siguiente paso

1. Revisión humana de las primeras 10-20 piezas por canal.
2. Con datos propios (CTR/AVD/retención) ajustar `UPLOAD_WINDOWS` y cadencia.
3. Activación de canal (cuenta, egress, OAuth) por separado.
