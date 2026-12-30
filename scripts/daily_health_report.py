#!/usr/bin/env python3
"""Informe diario de salud + alertas — Autotube.

Chequea métricas clave de la recuperación y crea alertas (pipeline_alerts)
visibles en el dashboard para problemas críticos.

Se ejecuta vía systemd timer: autotube-health-report.timer (diario ~08:00).

Escribe: logs/health_report_YYYYMMDD.log
Alertas (dashboard) para:
  - quota_warning:   algún proyecto GCP > 90% de la cuota diaria
  - upload_stalled:  0 subidas hoy y backlog >= 5 en awaiting_upload SIN ningún
                     vídeo programado para subirse más tarde hoy (si hay pending_due
                     hoy, no es un estancamiento real → alerta informativa upload_pending)
  - upload_failures: >= 5 upload_only fallidos en 24h, EXCLUYENDO los diferimientos
                     soft por cap diario de cuenta (job fallido cuya vídeo quedó
                     'awaiting_upload' para reintento; no es un fallo real)
  - shorts_deleted:  >= 10 shorts eliminados por YT en las últimas 24h
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, date

# ── Añadir raíz del proyecto al path (scripts/ se ejecutan desde la raíz) ──
from pathlib import Path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _line(msg: str = "") -> None:
    print(msg)


def main() -> int:
    # ── Setup ──────────────────────────────────────────────────
    from database.db import init_db
    from database.db_extended import migrate_v2, ExtendedDatabase

    init_db()
    migrate_v2()
    db = ExtendedDatabase()

    import os
    os.makedirs("logs", exist_ok=True)
    log_path = f"logs/health_report_{date.today().isoformat()}.log"
    fh = open(log_path, "w")
    _orig_stdout = sys.stdout
    sys.stdout = _Tee(_orig_stdout, fh)  # consola + fichero

    _line("=" * 70)
    _line(f"INFORME DE SALUD AUTOTUBE — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    _line("=" * 70)

    alerts_created = 0

    # ── 1. Subidas de hoy ──────────────────────────────────────
    try:
        today_uploads = db.count_today_uploads()
        _line(f"\n[1] Subidas hoy (long-form + shorts): {today_uploads}")
    except Exception as e:
        today_uploads = -1
        _line(f"\n[1] ERROR contando subidas: {e}")

    # ── 2. Backlog awaiting_upload ─────────────────────────────
    try:
        with db._connect() as conn:
            backlog = conn.execute(
                "SELECT COUNT(*) FROM videos WHERE status='awaiting_upload'"
            ).fetchone()[0]
            generating = conn.execute(
                "SELECT COUNT(*) FROM videos WHERE status IN ('generating','uploading','reassembling')"
            ).fetchone()[0]
            ready = conn.execute(
                "SELECT COUNT(*) FROM videos WHERE status='ready'"
            ).fetchone()[0]
            # Vídeos awaiting_upload que van a subirse hoy por sí solos (aún sin
            # fecha o con scheduled_upload_at en el futuro/pendiente). Si existen,
            # las subidas NO están estancadas: están programadas más tarde.
            pending_due = conn.execute(
                """SELECT COUNT(*) FROM videos
                   WHERE status='awaiting_upload'
                     AND (scheduled_upload_at IS NULL
                          OR scheduled_upload_at >= datetime('now'))"""
            ).fetchone()[0]
            # Backlog ACCIONABLE: solo lo que vence en las próximas 48 h. El
            # total incluye vídeos programados a días vista (buffer normal de
            # la fábrica) y disparaba un warning permanente aunque no hubiera
            # nada atascado (nov 2026: 30 awaiting, solo 2 en ventana).
            actionable_backlog = conn.execute(
                """SELECT COUNT(*) FROM videos
                   WHERE status='awaiting_upload'
                     AND (target_public_at IS NULL
                          OR datetime(target_public_at) <= datetime('now','+48 hours'))"""
            ).fetchone()[0]
        _line(f"[2] Backlog: awaiting_upload={backlog} (de ellas {pending_due} pendientes de subir hoy), "
              f"generating/uploading={generating}, ready={ready}")
    except Exception as e:
        backlog = 0
        pending_due = 0
        actionable_backlog = 0
        _line(f"[2] ERROR: {e}")

    # ── 3. Uploads fallidos en 24h ─────────────────────────────
    # Se excluyen los jobs de subida cuya vídeo quedó 'awaiting_upload' (diferido
    # para reintento, ej. por el cap diario de cuenta). Esos NO son fallos reales:
    # son admisiones denegadas localmente que se reprograman solas al día siguiente.
    # Solo cuentan los fallos que dejaron la vídeo sin plan de reintento (error).
    try:
        with db._connect() as conn:
            failed_uploads = conn.execute(
                """SELECT COUNT(*) FROM generation_jobs gj
                   WHERE gj.action='upload_only' AND gj.status='failed'
                     AND gj.created_at >= datetime('now','-24 hours')
                     AND NOT EXISTS (
                         SELECT 1 FROM videos v
                         WHERE v.id = gj.video_id AND v.status = 'awaiting_upload')"""
            ).fetchone()[0]
            failed_shorts = conn.execute(
                """SELECT COUNT(*) FROM generation_jobs
                   WHERE action IN ('generate_native_short','generate_clip_short')
                     AND status='failed'
                     AND created_at >= datetime('now','-24 hours')"""
            ).fetchone()[0]
        _line(f"[3] Fallos 24h (excl. diferimientos): uploads={failed_uploads}, shorts={failed_shorts}")
    except Exception as e:
        failed_uploads = 0
        _line(f"[3] ERROR: {e}")

    # ── 4. Cuota por proyecto GCP ──────────────────────────────
    quota_warn_projects = []
    try:
        import os
        # Límite real configurable (los canales consumen 30-55k/día → no es 10k)
        _limit = int(os.getenv("YT_DAILY_QUOTA_LIMIT", "100000"))
        from api.services.quota_tracker import get_daily_usage, get_channel_project
        usage = get_daily_usage(db=db)
        by_channel = usage.get("by_channel", {})
        project_units: dict[str, int] = {}
        for slug, units in by_channel.items():
            proj = get_channel_project(slug)
            project_units[proj] = project_units.get(proj, 0) + units
        _line(f"\n[4] Cuota de hoy (límite por proyecto = {_limit} ud):")
        for proj, units in sorted(project_units.items()):
            pct = units / max(_limit, 1) * 100
            _line(f"    {proj}: {units} ud ({pct:.0f}%)")
            if pct >= 90:
                quota_warn_projects.append(f"{proj} ({pct:.0f}%)")
    except Exception as e:
        _line(f"\n[4] ERROR cuota: {e}")

    # ── 5. Shorts eliminados por YT (24h) ──────────────────────
    try:
        with db._connect() as conn:
            shorts_deleted = conn.execute(
                """SELECT COUNT(*) FROM generation_jobs
                   WHERE action='generate_native_short'
                     AND error_msg LIKE '%no aparece en YouTube%'
                     AND created_at >= datetime('now','-24 hours')"""
            ).fetchone()[0]
        _line(f"\n[5] Shorts eliminados por YT (24h): {shorts_deleted}")
    except Exception as e:
        shorts_deleted = 0
        _line(f"\n[5] ERROR: {e}")

    # ── 5b. Espacio en disco ───────────────────────────────────
    disk_free_gb = -1.0
    output_gb = 0.0
    try:
        import shutil as _shutil
        _du = _shutil.disk_usage(str(PROJECT_ROOT))
        disk_free_gb = _du.free / (1024 ** 3)
        _total_gb = _du.total / (1024 ** 3)
        _line(f"\n[5b] Disco /: {disk_free_gb:.1f} GB libres de {_total_gb:.1f} GB "
              f"({disk_free_gb / _total_gb * 100:.0f}% libre)")
        try:
            _out = PROJECT_ROOT / "output"
            output_gb = sum(
                f.stat().st_size for f in _out.rglob("*") if f.is_file()
            ) / (1024 ** 3)
            _line(f"     output/: {output_gb:.1f} GB")
        except Exception:
            pass
    except Exception as e:
        _line(f"\n[5b] ERROR disco: {e}")

    # ── 6. Crear alertas críticas ──────────────────────────────
    _line("\n" + "-" * 70)
    _line("ALERTAS")
    _line("-" * 70)
    try:
        from api.services.lifecycle_monitor import create_alert

        def _alert(alert_type, severity, title, message):
            nonlocal alerts_created
            aid = create_alert(
                db, entity_type="system", entity_id=0,
                alert_type=alert_type, severity=severity,
                title=title, message=message,
            )
            if aid:
                alerts_created += 1
                _line(f"  ⚠️  [{severity}] {title}: {message}")
            else:
                _line(f"  ✓ ok (sin alerta): {title}")

        def _resolve(alert_type, note="condición recuperada"):
            """Cierra la alerta que este informe genera cuando ya no aplica."""
            try:
                with db._connect() as conn:
                    cur = conn.execute(
                        """UPDATE pipeline_alerts
                           SET resolved = 1, resolved_at = datetime('now'),
                               acknowledged = 1,
                               message = COALESCE(message, '') || ?
                           WHERE alert_type = ? AND resolved = 0""",
                        (f" [Auto-resuelto: {note}]", alert_type),
                    )
                    conn.commit()
                    if cur.rowcount:
                        _line(f"  ✓ {cur.rowcount} alerta(s) '{alert_type}' resueltas")
            except Exception as e:
                _line(f"  ERROR resolviendo {alert_type}: {e}")

        # Quota warning por proyecto
        if quota_warn_projects:
            _alert("quota_warning", "critical",
                   "Cuota de YouTube al 90%+",
                   "Proyecto(s): " + ", ".join(quota_warn_projects))
        else:
            _line("  ✓ cuota por proyecto bajo control")

        # Disco bajo (v64)
        try:
            from config.settings import DISK_FREE_WARN_GB as _disk_warn
        except Exception:
            _disk_warn = 30
        if 0 <= disk_free_gb < _disk_warn:
            _alert("disk_space_low", "critical",
                   f"Disco bajo: {disk_free_gb:.1f} GB libres",
                   f"/ con {disk_free_gb:.1f} GB libres (< {_disk_warn} GB). "
                   f"output/ = {output_gb:.1f} GB. Revisar "
                   f"scripts/cleanup_residuals_batch.py (dry-run) y purgar huérfanos.")
        elif disk_free_gb >= 0:
            _resolve("disk_space_low", "espacio recuperado")
            _line(f"  ✓ disco ok ({disk_free_gb:.1f} GB libres)")

        # Upload stalled
        # No es un estancamiento real si aún quedan vídeos awaiting_upload
        # programados para subir más tarde hoy (pendiente que se auto-resuelve).
        if today_uploads == 0 and backlog >= 5 and pending_due == 0:
            _alert("upload_stalled", "critical",
                   "Subidas estancadas",
                   f"0 subidas hoy con {backlog} vídeos en awaiting_upload "
                   f"(ninguno programado para hoy)")
            _resolve("upload_pending", "ya no hay subidas pendientes para hoy")
        elif today_uploads == 0 and backlog >= 5 and pending_due > 0:
            _line(f"  ✓ {backlog} vídeos en awaiting_upload están programados para "
                  f"subirse más tarde hoy ({pending_due} pendientes) — no estancado")
            _alert("upload_pending", "info",
                   "Subidas pendientes para hoy",
                   f"0 subidas aún hoy, pero {pending_due} vídeos de {backlog} en "
                   f"awaiting_upload están programados para más tarde hoy")
        elif actionable_backlog >= 15:
            _alert("upload_backlog", "warning",
                   "Backlog de subidas alto",
                   f"{backlog} vídeos en awaiting_upload, "
                   f"{actionable_backlog} vencen en ≤48 h")
            # Si ya hubo subidas hoy o la condición de "pendientes para hoy"
            # cambió, la alerta informativa upload_pending deja de aplicar.
            _resolve("upload_pending", "subidas reanudadas o condición cambiada")
        else:
            _line("  ✓ subidas/backlog OK")
            _resolve("upload_stalled", "subidas reanudadas")
            _resolve("upload_backlog", "backlog normalizado")
            _resolve("upload_pending", "subidas reanudadas o condición cambiada")

        # Fallos de upload
        if failed_uploads >= 5:
            _alert("upload_failures", "critical",
                   "Muchos fallos de subida",
                   f"{failed_uploads} upload_only fallidos en 24h")
        else:
            _line("  ✓ fallos de subida OK")
            _resolve("upload_failures", "sin fallos de subida en 24h")

        # Shorts eliminados
        if shorts_deleted >= 10:
            _alert("shorts_deleted", "warning",
                   "Shorts eliminados por YouTube",
                   f"{shorts_deleted} shorts 'no aparece en YouTube' en 24h")
        else:
            _line("  ✓ shorts eliminados OK")
            _resolve("shorts_deleted", "sin eliminaciones en 24h")

        # ── Experimento de recuperación: watcher de KPIs leading ──
        # Si tras >=10 días NINGÚN canal mejora CTR/impresiones-por-vídeo, alerta
        # CRÍTICA (visible y pulsante en el panel). Se auto-resuelve al mejorar.
        try:
            from api.services.experiment_report import (
                build_report, evaluate_experiment_progress,
            )
            rep = build_report(db)
            ev = evaluate_experiment_progress(rep, min_days=10)
            estado = "ESTANCADO" if ev["stagnant"] else "progresando"
            _line(f"\n[6] Experimento: {ev['days']}d — {estado} ({ev['reason']})")
            for c in ev.get("channels", []):
                _line(f"    {c['slug']}: CTR {c['ctr_now']}% (pre {c['ctr_pre']}%) · "
                      f"impr/vídeo {c['impr_per_video_now']} (pre {c['impr_per_video_pre']})"
                      f"{' ✅' if c['improving'] else ''}")
            if ev["stagnant"]:
                resumen = " · ".join(
                    f"{c['slug']} CTR {c['ctr_now']}% (pre {c['ctr_pre']}%)"
                    for c in ev.get("channels", [])
                )
                _alert(
                    "experiment_no_progress", "critical",
                    "Experimento de recuperación sin progreso",
                    (f"{ev['days']} días sin mejora de KPIs leading (CTR / "
                     f"impresiones-por-vídeo long-form). {resumen}. "
                     f"Revisar: python3 scripts/experiment_report.py"),
                )
            else:
                _line("  ✓ experimento: KPIs leading mejorando o aún sin ventana fiable")
                _resolve("experiment_no_progress", "KPIs leading mejorando")
        except Exception as e:
            _line(f"\n[6] ERROR experimento: {e}")

    except Exception as e:
        _line(f"  ERROR creando alertas: {e}")

    _line("\n" + "=" * 70)
    _line(f"Informe completado. Alertas nuevas: {alerts_created}")
    _line("=" * 70)

    sys.stdout = _orig_stdout
    fh.close()
    return 0


class _Tee:
    """Escribe a stdout y a un fichero a la vez."""
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()


if __name__ == "__main__":
    sys.exit(main())
