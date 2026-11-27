# Runbook — cola de publicación atascada (largos)

## Síntoma

- Hay vídeos `awaiting_upload` pero no se despacha ninguna subida.
- Los días se quedan por debajo del plan (2 longs/canal/día + bonus de rotación).
- Alternancia de logs: `packaging recovery: requeued video #N` y
  `Video #N held: narration has no valid ASR integrity marker`.
- `long_drain_state` marca canales en drenaje con una cola que no baja.

## Diagnóstico rápido (0 cuota de YouTube)

```bash
# 1. ¿Qué hay realmente en la cola y qué es publicable?
python3 - <<'PY'
from database.db_extended import ExtendedDatabase
from api.services.publishable_inventory import longform_readiness
db = ExtendedDatabase()
rows = db._connect().execute(
    "SELECT id, channel_id, video_path, audio_path, status, target_public_at "
    "FROM videos WHERE status='awaiting_upload' ORDER BY channel_id, target_public_at"
).fetchall()
for r in rows:
    d = dict(r); ready = longform_readiness(d)
    print(d["id"], d["channel_id"], d["target_public_at"], ready["kind"], ready["reason"])
PY

# 2. ¿Está el loop de subidas latiendo? (debe ser reciente, <5 min)
sqlite3 autotube.db "SELECT key, value FROM system_state WHERE key='task_heartbeat_upload_dispatch'"

# 3. ¿Hay algún job de subida activo?
sqlite3 autotube.db "SELECT id, channel_id, status FROM generation_jobs WHERE action='upload_only' AND status IN ('running','queued')"
```

Interpretación:

| Resultado | Causa | Acción |
|---|---|---|
| `task_heartbeat_upload_dispatch` ausente/viejo | Loop caído o pausa global | `systemctl status autotube-panel`; revisar `scheduler_paused` / `YT_REMEDIATION_MODE` |
| Mayoría `narration_unverified` | Audio sin certificado ASR | Verificar (sección siguiente) |
| Mayoría `narration_truncated` | Render más corto que la narración | Re-render / reassembly, no subir |
| `missing_file` | Media purgada o movida | Descartar con `scripts/discard_unrecoverable_videos.py` |
| Todo `ready` pero no sube | Cuota, cap de cuenta, espaciado, egress | Revisar `logs/api.log` (`account ... cap reached`, `same-channel gap`, `quota`) |

## Verificar el inventario retenido (ASR real)

Nunca se desactiva el gate: se verifica.

```bash
# Dry-run primero (no escribe nada)
python3 scripts/verify_narration_inventory.py --longform-only --limit 10

# Aplicar: escribe <audio>.narration_ok.json y libera a awaiting_upload los
# que pasan. Los que fallan quedan validation_failed con el motivo.
python3 scripts/verify_narration_inventory.py --longform-only --apply --limit 10
```

- El ASR consume RAM (~2 GB, modelo `small`): ejecutar fuera de una ventana de
  render o de uno en uno. La admisión del worker (`RESOURCE_ADMISSION_ENABLED`)
  no cubre este script manual.
- `NARRATION_ASR_MODEL=base` acelera el cribado; el gate de producción usa
  `small`. Un fallo con `base` no es concluyente: repetir con `small`.

## Reanudar la cadencia (sin recuperar días pasados)

1. Verificar el inventario (arriba). Los válidos vuelven a `awaiting_upload`.
2. Dejar que el repack/replan asigne **franjas futuras**:
   `POST /api/planning/full-replan/authoritative` (202, asíncrono).
3. Comprobar el reparto: `GET /api/planning/publication-coverage` y
   `GET /api/planning/long-drain` (el drenaje debe soltarse al bajar de 2
   publicables por canal).
4. **No** pulsar reprogramaciones repetidas para "recuperar" días anteriores: el
   objetivo es la cadencia de hoy en adelante.

## Qué NO hacer

- No escribir marcadores `narration_ok.json` a mano.
- No poner `NARRATION_INTEGRITY_GATE=false` para forzar la cola.
- No borrar `generation_jobs` ni `planned_slots` para "limpiar".
- No reintentar subidas en bucle: `MAX_UPLOAD_RETRY_PER_VIDEO` (3) existe para
  no parecer automatización ante YouTube.

## Señales de que funciona

- Log: `📤 Upload dispatched: video=... channel=...` varias veces al día.
- `task_heartbeat_upload_dispatch` actualizado cada 5 min.
- `long_drain_state` en `false` para canales con menos de 2 publicables.
- `publish_coverage` sin `publish_coverage_deficit` recurrente para el mismo día.
