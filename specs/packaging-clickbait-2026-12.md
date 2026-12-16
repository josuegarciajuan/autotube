# Ronda de packaging clickbait (dic 2026)

Estado: implementado. Complementa `specs/thumbnails-tema-primero.md` y
`specs/thumbnails-ctr-ronda-2026-11.md`.

## Diagnóstico medido (canal5, `video_reach_daily`)

- Impresiones/semana: 83k (sem. 44) → 37k (sem. 49). El CTR se mantuvo en
  1,4-1,8 % (bajo en todas las épocas).
- CTR por generación: layouts ago-nov **1,55 %**; pipeline v3 (`thumb-ctr-2026-11`,
  desde 11-nov) **1,24 %**.
- Causa: `PROVIDER_TABLE` mandaba `person`, `object_artifact` y `event` a STOCK
  (playa para «236.000 ¿POR QUÉ NADIE GRITA?», cámara para «OSCURO»). Los
  ganadores (oct-nov: «9 AÑOS / SU ESCONDITE», «EXPERIMENTO», «80 AÑOS / LA CAJA
  INTACTA») eran escenas clave generadas por IA.
- Títulos con sufijos basura inventados («| La Historia Perturbador»,
  «— El Misterio Pronóstico», «(CASO REAL) (CASO REAL)») y finales cortados.
- Pollo.ai: cuotas/cookie rotas se confundían; la cuenta `tracatrack` agotó
  créditos el 29-nov; `burrianacasa2026` sigue generando (sidecars `ok` el
  15-16 dic, prompts de 1263-1664 chars).

## Cambios

1. **Contrato único del prompt** — `pipeline/thumbnail_prompt.py`.
   - Orden fijo y presupuesto ≤1200 chars (límite duro Pollo 2000).
   - Un solo eje de luz (brillante): se descartan `moody`, `desaturated`,
     `low key`, `dramatic shadows`, etc.
   - Zona libre para el texto según el LAYOUT (no "lower third" fijo).
   - Léxico seguro (edad → adulto, gore → negativos) y `--no` único.
   - Sin «viral YouTube thumbnail» ni invitaciones a dibujar texto.
   - `validate_prompt()` detecta contradicciones; runtime rehace el prompt sin
     sufijo de estilo si las hay.
2. **Escena clave por IA** — `PROVIDER_TABLE`: `main="ai"` en todos los tipos.
   Única excepción: cara protagonista → rostro real de stock (nunca IA).
3. **Identidad visual por canal** — `THUMBNAIL_IDENTITY` (luz, paleta,
   marcador de anomalía) en defaults + canal2..canal9.
4. **Cuota mixta de rostros (~40 %)** — `pipeline/thumbnail_face_policy.py`,
   ventana 20 vídeos (`videos.thumbnail_face_role`), racha máx 2, solo
   `person`/`medical`. `THUMBNAIL_FACE_ROLE_POLICY = "quota"`. Los shorts no
   tienen miniatura.
5. **Texto clickbait con barandillas** — fórmulas de alto CTR en los prompts de
   brainstorm y de títulos; tope único por línea (`THUMBNAIL_OVERLAY_BUDGETS`)
   en `validate_thumbnail_overlay`.
6. **Títulos** — `title_guard.clean_title()` elimina sufijos basura Title Case
   y paréntesis repetidos antes de validar (repara en vez de tirar el título).
   `title_engine` añade fórmulas de curiosidad con pago garantizado y la regla
   título↔miniatura complementarios.
7. **Política** — `content_safety.packaging_policy_reasons()` (claims médicos,
   violencia gráfica, autolesión, clickbait acumulado ≥2, tokens prohibidos)
   aplicado en `validate_title`.
8. **Créditos Pollo** — `_generate_with_quality_control`: 1 generación + 1
   reintento seguro (se eliminó el tercer intento «genérico», que además
   contradecía el eje luminoso). Fallback gradiente intacto.
9. **Sin hold-out** (decisión del usuario): todo aplicado de golpe.

## Invariantes

1. Ningún prompt pide luz clara y oscura a la vez; `validate_prompt` lo comprueba.
2. La imagen principal nunca es stock salvo rostro protagonista real.
3. La IA nunca dibuja un rostro identificable (`face_mode="no_face"`).
4. ~40 % de miniaturas con rostro por canal, racha máx 2.
5. El título se limpia de sufijos basura antes de rechazarlo.

## Tests

`tests/test_packaging_clickbait_ronda.py` (18) + batería de thumbnails, títulos,
content safety y packaging (162 passed).
