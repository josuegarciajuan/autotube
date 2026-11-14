# ADR-20261114 — Gate acústico-textual de narración (ASR) y no truncado

- **Estado:** aceptado
- **Fecha:** 2026-11-14
- **Contexto:** entre el 31-oct y el 9-nov-2026 se publicaron largos con 5-26 s
  de narración perdidos al final (body más corto que el TTS + `-shortest`).
  Los checks de duración posteriores evitan ese caso, pero **no** detectan una
  frase omitida en medio de un MP3 con duración correcta. `segmentos` aceptaba
  99% de cobertura y el audio del body se recortaba hasta 2 s "por si era
  silencio".

## Decisión

1. **Cobertura de `segmentos` = 100% exacta** (secuencia ordenada de palabras).
   Cualquier diferencia → se narra el bloque completo.
2. **Nunca recortar narración.** Si el vídeo queda corto, se congela el último
   frame (`tpad`) hasta cubrir el audio. El body audio solo se rellena con
   silencio si es más corto que el vídeo.
3. **Gate ASR** (`pipeline/narration_verify.py`): tras el TTS se transcribe el
   MP3 con `faster-whisper` y se alinea contra el guion. Falla si la cobertura
   cae por debajo de    `NARRATION_ASR_MIN_COVERAGE` (0.93), si desaparece un tramo de
   `NARRATION_ASR_MAX_MISSING_RUN` (6) palabras consecutivas, o si una
   frase/bloque baja de `NARRATION_ASR_MIN_UNIT_RATIO` (0.75) de cobertura
   de caracteres. La comprobación por unidades tolera splits/merges de ASR.
4. **Marcador de integridad** `<audio>.narration_ok.json` (y copia sidecar en el
   vídeo). El gate de subida es fail-closed: sin marcador válido no se sube.
5. **Verificación post-mux**: el contenedor final debe contener todo el audio y
   un stream de audio con la narración completa.

## Consecuencias

- Coste: una pasada ASR por vídeo/short (modelo `small` en CPU; varios minutos
  en largos). Se ejecuta una vez y se cachea (`<audio>.asr.json`).
- Un fallo de ASR o del modelo **bloquea** la generación (`NARRATION_ASR_REQUIRED=true`)
  en lugar de publicar material no verificado.
- El inventario anterior al gate no tiene marcador: los largos se verifican con
  `scripts/verify_narration_inventory.py`; los shorts sin guion guardado se
  ponen en cuarentena (`cancelled`).

## Kill-switches

`NARRATION_ASR_VERIFY`, `NARRATION_ASR_REQUIRED`, `NARRATION_INTEGRITY_GATE`,
`NARRATION_ASR_MODEL`, `NARRATION_ASR_MIN_COVERAGE`,
`NARRATION_ASR_MAX_MISSING_RUN`. Desactivarlos reabre el riesgo de publicar
narración incompleta.
