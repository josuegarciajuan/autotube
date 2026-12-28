"""Autotube v2 FastAPI Application.

Serves the React SPA and REST API for the multi-channel video management panel.
"""
import sys
import os
import json
import time
import asyncio
import logging
from pathlib import Path
from contextlib import asynccontextmanager

sys.path.insert(0, str(Path(__file__).parent.parent))

import mimetypes
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, RedirectResponse, Response

from api.deps import get_db
from api.progress import get_progress_manager
from api.routers import channels, videos, scenes, jobs, schedules, sources, voices, dashboard, system, ws as ws_router
from api.routers import auth, planning, shorts
from api.routers import monetization, milestones, analytics
from api.routers import promotion, gamification, social_accounts
from api.routers import cross_platform as cross_platform_router
from api.routers import monitor as monitor_router
from api.routers import insights
from api.routers import view_gap as view_gap_router
from api.routers import quota as quota_router
from api.routers import redistribution as redistribution_router
from api.routers import ideas as ideas_router
from api.routers import pacing as pacing_router
from api.routers import growth_experiment as growth_experiment_router
from database.db_extended import migrate_v2, ExtendedDatabase
from database.db import init_db
from config.settings import (TOKENS_DIR, DATABASE_PATH, STATS_ENABLED, STATS_AUTO_COLLECT,
                             YT_REMEDIATION_MODE, THUMBNAIL_VERIFY_ENABLED,
                             UPLOAD_HEALTH_CHECKER_ENABLED,
                             effective_max_concurrent_longform_jobs)

logger = logging.getLogger("autotube.main")

# ── Playwright sync API must not run on the asyncio event loop ──
# One dedicated worker thread keeps the browser/Playwright greenlet affinity
# stable across lifecycle cycles (the sync API is bound to its owner thread).
_lifecycle_executor = None


def _get_lifecycle_executor():
    global _lifecycle_executor
    if _lifecycle_executor is None:
        from concurrent.futures import ThreadPoolExecutor
        _lifecycle_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="lifecycle-actions",
        )
    return _lifecycle_executor


def _run_lifecycle_subprocess(slug: str, timeout_sec: int) -> dict:
    """Run one channel's lifecycle pass in a killable subprocess.

    The sync Playwright API is thread-bound and a hung driver cannot be
    cancelled from another thread. A subprocess gives us a hard kill switch:
    the scheduler never waits on a dead browser again.
    """
    import json
    import os
    import signal
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "run_lifecycle_actions.py"
    cmd = [sys.executable, str(script), "--slug", slug]
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=max(30, int(timeout_sec)))
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = "", ""
        raise TimeoutError(
            f"lifecycle action for {slug} exceeded {timeout_sec}s — killed"
        )
    if err.strip() and proc.returncode != 0:
        logging.getLogger("autotube.lifecycle").warning(
            "Lifecycle [%s] stderr: %s", slug, err.strip()[-1200:]
        )
    if proc.returncode != 0:
        raise RuntimeError(
            f"lifecycle subprocess for {slug} exited {proc.returncode}: "
            f"{err.strip()[-800:]}"
        )
    lines = [ln for ln in (out or "").strip().splitlines() if ln.strip()]
    if not lines:
        return {"processed": 0, "succeeded": 0, "failed": 0}
    try:
        return json.loads(lines[-1])
    except Exception as exc:
        raise RuntimeError(f"invalid lifecycle subprocess output: {exc}") from exc

# ── Lifespan ─────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ⛔ Invariante: STATS_AUTO_COLLECT NUNCA debe activarse.
    # Si alguien lo cambia en settings.py o .env, el servidor se niega a arrancar.
    if STATS_AUTO_COLLECT:
        raise SystemExit(
            "FATAL: STATS_AUTO_COLLECT=True. Esto consume quota de YouTube API "
            "innecesariamente. Debe ser False siempre. La recoleccion de stats "
            "solo se activa manualmente desde el dashboard."
        )
    # ── File-based logging (adds RotatingFileHandler to root logger) ──
    # Rotación por tamaño: evita que logs/api.log crezca sin límite (se
    # observó un único archivo de 193 MB). 50 MB × 10 backups ≈ 550 MB techo.
    LOG_DIR = Path(__file__).parent.parent / "logs"
    LOG_DIR.mkdir(exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)  # Ensure INFO+ messages reach handlers
    if not any(isinstance(h, logging.FileHandler) and 
               str(LOG_DIR / "api.log") in getattr(h, 'baseFilename', '')
               for h in root_logger.handlers):
        from pipeline.observability import build_api_log_handler
        fh = build_api_log_handler(
            LOG_DIR / "api.log", max_bytes=50 * 1024 * 1024, backup_count=10,
        )
        root_logger.addHandler(fh)
    logging.getLogger("autotube").info("File logging enabled → logs/api.log")

    # ── Limpieza de huérfanos en el cgroup del servicio ──
    # KillMode=process permite que hijos sin scope sobrevivan a reinicios.
    # Los workers reales viven en autotube-worker-*.scope fuera de este cgroup;
    # cualquier otro proceso aquí (Xvfb/ffmpeg/workers legacy) es un resto que
    # hay que retirar antes de arrancar la nueva instancia.
    try:
        from api.services.cgroup_cleanup import cleanup_leftover_processes
        _cleaned = cleanup_leftover_processes()
        if _cleaned:
            logging.getLogger("autotube.startup").warning(
                "Cgroup leftovers terminated at startup: %s", _cleaned
            )
    except Exception as _cg_exc:
        logging.getLogger("autotube.startup").warning(
            "Cgroup leftover cleanup skipped: %s", _cg_exc
        )

    # ── Observabilidad estructurada (JSONL correlacionado) ──
    try:
        from pipeline.observability import setup_obs_logging
        setup_obs_logging()
    except Exception as _obs_exc:  # never block startup on logging
        logging.getLogger("autotube").debug(
            "obs logging setup skipped: %s", _obs_exc
        )

    # ── Alertas de error agregadas + hooks de excepciones (fail-open) ──
    # Independientes de OBS_LOG_*: los ERROR del sistema y las excepciones no
    # capturadas deben alertar aunque el detalle fino esté apagado.
    try:
        from pipeline.observability import setup_error_alerts, install_exception_hooks
        setup_error_alerts()
        install_exception_hooks("api")
    except Exception as _alert_exc:  # never block startup on alerting
        logging.getLogger("autotube").debug(
            "error-alert setup skipped: %s", _alert_exc
        )
    
    # ── Systemd watchdog ping ─────────────────────────────────
    # If running under systemd with WatchdogSec set, send periodic
    # pings so systemd knows the process is alive. Without this,
    # WatchdogSec would kill the service after 90s even if healthy.
    #
    # ago 2026: los pings se mandan desde un HILO daemon dedicado, no desde el
    # event loop. Bajo saturación de CPU (load alto, servicio con Nice=10) el
    # event loop puede congelarse durante minutos; una task asyncio dejaría de
    # pingear y systemd mataría el proceso con SIGABRT → ventanas de 503 en el
    # panel (Apache → proxy → backend). Un hilo con time.sleep/Event.wait(30)
    # necesita microsegundos por wake y sobrevive a la inanición de CPU.
    _watchdog_thread = None
    _watchdog_stop = None
    _sd = None  # exposed at lifespan scope for inline pings during sync startup
    try:
        from systemd import daemon as _sd
        import threading as _threading_wd
        if _sd.booted():
            _sd.notify("READY=1")
            _wlogger = logging.getLogger("autotube.watchdog")
            _wlogger.info("systemd watchdog initialized (thread interval=30s, WatchdogSec=600s)")

            def _watchdog_ping_loop(stop_event):
                while not stop_event.is_set():
                    try:
                        # Do not report the service healthy if the critical
                        # scheduler has stopped heartbeating.
                        from api.services.lifecycle_monitor import (
                            get_task_heartbeat_age, TASK_TIMEOUTS,
                        )
                        _age = get_task_heartbeat_age("schedule_checker")
                        if _age is not None and _age > TASK_TIMEOUTS["schedule_checker"]:
                            _wlogger.critical(
                                "systemd watchdog withheld: schedule_checker heartbeat stale"
                            )
                            return
                        _sd.notify("WATCHDOG=1")
                    except Exception:
                        pass
                    stop_event.wait(30)

            _watchdog_stop = _threading_wd.Event()
            _watchdog_thread = _threading_wd.Thread(
                target=_watchdog_ping_loop,
                args=(_watchdog_stop,),
                name="systemd-watchdog-ping",
                daemon=True,
            )
            _watchdog_thread.start()
    except ImportError:
        pass  # not running under systemd or python3-systemd not installed
    
    # ── Inline watchdog helper ─────────────────────────────────
    # Allows sending WATCHDOG pings from synchronous startup blocks
    # (init_db, migrate_v2, config sync, orphan cleanup) so systemd
    # doesn't kill the process if these blocks exceed the ping interval.
    def _ping_watchdog_now():
        if _sd is not None:
            try:
                _sd.notify("WATCHDOG=1")
            except Exception:
                pass
    
    # ── Port pre-flight guard ─────────────────────────────────
    # If port 8000 is already bound (a previous instance still holds it),
    # uvicorn will crash with [Errno 98] AFTER the lifespan startup runs —
    # which would create orphan videos/jobs on every failed restart.
    # Abort BEFORE touching the DB so a doomed restart leaves no garbage.
    #
    # DETOUR: Skip the guard when running under uvicorn's StatReload.
    # During hot-reload, uvicorn spawns a new child process while the parent
    # still holds the port. The parent is guaranteed to release it before the
    # child's uvicorn server starts accepting connections. Running the port
    # probe in the child causes a false-positive crash loop.
    #
    # Detection: StatReload sets WERKZEUG_RUN_MAIN=true OR starts the child
    # via multiprocessing, which sets _UVICORN_RELOADING=1 in some versions.
    # We probe the general case: if the parent process is a uvicorn instance
    # AND the current process is a direct child (reload child), skip the guard.
    import os as _os
    import time as _time
    import socket as _socket
    import psutil as _psutil

    _skip_guard = False
    try:
        _parent = _psutil.Process(_os.getppid())
        _parent_cmd = " ".join(_parent.cmdline())
        # Check if parent is uvicorn with reload AND we are a direct child
        if "uvicorn" in _parent_cmd and "--reload" in _parent_cmd:
            _skip_guard = True
            logging.getLogger("autotube.startup").info(
                "Port guard SKIPPED — running under uvicorn StatReload (parent=%s %s)",
                _parent.pid, _parent_cmd[:80],
            )
    except Exception:
        pass

    if not _skip_guard:
        _bind_host = _os.getenv("API_HOST", "0.0.0.0")
        _bind_port = int(_os.getenv("API_PORT", "8000"))
        _probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _probe.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        _bound = False
        for _attempt in range(10):
            try:
                _probe.bind((_bind_host, _bind_port))
                _bound = True
                break
            except OSError:
                if _attempt < 9:
                    _wait = 0.5 * (2 ** _attempt)  # 0.5, 1, 2, 4, 8, 16, 32, 64, 128
                    logging.getLogger("autotube.startup").warning(
                        "Port %s:%d still in use (attempt %d/10) — retrying in %.1fs...",
                        _bind_host, _bind_port, _attempt + 1, _wait,
                    )
                    _time.sleep(_wait)
        if not _bound:
            logging.getLogger("autotube.startup").critical(
                "Port %s:%d still in use after 10 retries — another instance is running. "
                "Aborting startup BEFORE DB/slot init to avoid orphan jobs.",
                _bind_host, _bind_port,
            )
        _probe.close()
        if not _bound:
            raise SystemExit(1)

    # Startup
    init_db()
    migrate_v2()
    _ping_watchdog_now()  # keep systemd watchdog alive during sync startup

    # ── Integrity check: PRAGMA quick_check (Fase cuota ago 2026) ──
    # La noche del 15-ago la DB dio "database disk image is malformed" durante
    # ~2h y dejó los loops de recuperación caídos. Detectar corrupción al
    # arranque permite alertar en vez de fallar en silencio.
    try:
        import sqlite3 as _sq3
        from config.settings import DATABASE_PATH
        _qc = _sq3.connect(str(DATABASE_PATH), timeout=10)
        _qc_result = _qc.execute("PRAGMA quick_check(1)").fetchone()
        _qc.close()
        if _qc_result and _qc_result[0] != "ok":
            logging.getLogger("autotube.startup").critical(
                "⚠️ DB integrity check FAILED: %s — repair with "
                "'sqlite3 autotube.db .recover' if errors persist", _qc_result[0],
            )
        else:
            logging.getLogger("autotube.startup").info("DB integrity check: ok")
    except Exception as _qc_exc:
        logging.getLogger("autotube.startup").warning(
            "DB integrity check skipped: %s", _qc_exc,
        )

    # Restore stats collection state from DB (survives server restarts).
    # Un 'running' persistido pasa a error "Interrupted by server restart":
    # el hilo recolector muere con el proceso, nunca puede seguir vivo.
    get_stats_coordinator().recover_on_startup()

    # The authoritative replan also runs in-process (sharing _REPLAN_LOCK).
    # A persisted queued/running state cannot outlive the API process, so mark
    # it interrupted instead of leaving the panel blocked by a ghost run.
    try:
        from api.services.authoritative_replan_service import (
            get_authoritative_replan_coordinator,
        )
        get_authoritative_replan_coordinator().recover_on_startup()
    except Exception as _replan_recover_exc:
        logging.getLogger("autotube.startup").warning(
            "Authoritative replan state recovery skipped: %s",
            _replan_recover_exc,
        )

    # Auto-sync channel configs from Python modules → DB
    try:
        from config.config_bridge import sync_all_configs_to_db
        synced = sync_all_configs_to_db()
        logger = logging.getLogger("autotube.startup")
        logger.info("Config sync: %d channel(s) synced → %s", len(synced), synced)
        # Validate visual configs (catches out-of-range values from DB or config files)
        try:
            from config.config_validator import validate_all_channels
            val_warnings = validate_all_channels()
            if val_warnings:
                logger.warning("Config validation: %d warning(s):", len(val_warnings))
                for w in val_warnings:
                    logger.warning("  %s", w)
            else:
                logger.info("Config validation: all channels within safe ranges")
        except Exception as val_exc:
            logger.warning("Config validation skipped: %s", val_exc)
    except Exception as exc:
        logging.getLogger("autotube.startup").warning("Config sync skipped: %s", exc)
    _ping_watchdog_now()  # config sync can be slow on first run

    # ── Egress aislado: autochequeo fail-closed al arrancar ──────────
    # Si un canal marcado como gestionado no tiene perfil completo o aún
    # conserva credenciales locales, se marca egress_status=error y se alerta.
    # Las operaciones ya quedan bloqueadas por egress_registry; NUNCA cae a local.
    try:
        from database.db_extended import ExtendedDatabase as _EDBEgress
        from api.services.egress_registry import reconcile_on_startup
        _egress_report = reconcile_on_startup(_EDBEgress())
        logging.getLogger("autotube.startup").info(
            "Egress registry: managed=%d errors=%d warnings=%d",
            len(_egress_report.get("managed", [])),
            len(_egress_report.get("errors", {})),
            len(_egress_report.get("warnings", [])),
        )
        # Defensa en profundidad: el API instala el hook DNS. Solo bloquea
        # cuando hay un canal gestionado en contexto (hilo/worker), así que no
        # afecta a las lecturas genéricas del propio API.
        try:
            from api.services.egress_guard import install as _install_egress_guard
            _install_egress_guard()
        except Exception as _guard_exc:  # noqa: BLE001
            logging.getLogger("autotube.startup").warning(
                "Egress guard no instalado: %s", _guard_exc)
    except Exception as _egress_exc:
        logging.getLogger("autotube.startup").warning(
            "Egress registry reconcile skipped: %s", _egress_exc,
        )
    _ping_watchdog_now()

    # ── Backfill: sembrar el registro de temáticas consumidas (v58) ──
    # Marca los long-forms y shorts nativos ya publicados para que la fábrica
    # no repita temas históricos desde el primer momento. Idempotente: cada
    # canal se barre una sola vez (flag en system_state).
    try:
        from database.db_extended import ExtendedDatabase as _EDBStartup
        _backfilled = _EDBStartup().backfill_consumed_topics()
        logging.getLogger("autotube.startup").info(
            "consumed_topics backfill: %d topic(s) seeded", _backfilled,
        )
    except Exception as _bf_exc:
        logging.getLogger("autotube.startup").warning(
            "consumed_topics backfill skipped: %s", _bf_exc,
        )
    _ping_watchdog_now()
    
    # ── Clean up orphaned ffmpeg/edge-tts/yt-dlp processes from prior runs ──
    try:
        from api.services.generation_service import _kill_orphaned_ffmpeg
        _kill_orphaned_ffmpeg()
        logging.getLogger("autotube.startup").info("Orphan process cleanup completed")
    except Exception as exc:
        logging.getLogger("autotube.startup").warning("Orphan cleanup skipped: %s", exc)
    
    # ── Clean up stuck channel_insights from prior runs ──
    # If the server was restarted, all in-memory threads are killed.
    # Any processing row is guaranteed dead — fail them immediately.
    try:
        from database.db_extended import ExtendedDatabase
        _insight_db = ExtendedDatabase()
        count = _insight_db.fail_all_processing_insights(
            "Server restart — all analysis threads killed"
        )
        if count > 0:
            logging.getLogger("autotube.startup").warning(
                "Insight orphan cleanup: %d processing rows force-failed "
                "(server restart killed all threads)", count
            )
        else:
            logging.getLogger("autotube.startup").info("Insight orphan check: no stale processing rows")
    except Exception as exc:
        logging.getLogger("autotube.startup").warning("Insight orphan cleanup skipped: %s", exc)

    # ── PAUSE GATE: skip all auto-planning/dispatch when operator paused scheduling ──
    _scheduler_paused = False
    _startup_tasks = None  # fix ago 2026: debe cancelarse en shutdown para no colgar el apagado
    try:
        from database.db_extended import ExtendedDatabase
        _paused_db = ExtendedDatabase()
        _scheduler_paused = _paused_db.get_system_state("scheduler_paused") == "true"
    except Exception:
        pass

    if not _scheduler_paused:
        # ── Defer all heavy startup work to background ──
        # auto_recover_on_startup, reconnect_active_workers, planning, and
        # shorts generation all do synchronous I/O or async operations that
        # block the lifespan. Running them in the background allows uvicorn
        # to start accepting connections within seconds instead of minutes.
        import asyncio as _asyncio
        
        async def _startup_heavy_tasks():
            await _asyncio.sleep(3)  # Brief pause to let API stabilize first
            _loop = _asyncio.get_running_loop()
            _logger = logging.getLogger("autotube.startup")
            
            # ── Auto-recover failed/interrupted videos from previous run ──
            try:
                from api.services.generation_service import auto_recover_on_startup
                await auto_recover_on_startup()
                _logger.info("Auto-recovery completed")
            except Exception as exc:
                _logger.warning("Auto-recovery skipped: %s", exc)

            # ── Reconnect to running worker subprocesses ──
            try:
                from api.services.generation_service import reconnect_active_workers
                await reconnect_active_workers()
                _logger.info("Worker reconnection completed")
            except Exception as exc:
                _logger.warning("Worker reconnection skipped: %s", exc)

            # ── Spam-block holds: retener publicaciones programadas ──
            # Asegura que los canales bloqueados por spam no publiquen nada hasta
            # expirar el bloqueo (reprograma publishAt ya agendados).
            try:
                from api.services.spam_mitigation import ensure_spam_holds
                from database.db_extended import ExtendedDatabase as _SpamDB
                _holds = await _loop.run_in_executor(
                    None, lambda: ensure_spam_holds(_SpamDB())
                )
                if _holds.get("held"):
                    _logger.warning(
                        "Spam holds: %d publicaciones retenidas (%s)",
                        _holds.get("held", 0),
                        ", ".join(_holds.get("channels", [])),
                    )
            except Exception as exc:
                _logger.warning("Spam holds skipped: %s", exc)
            
            # Rotación: materializar la fase de hoy antes de planificar (el
            # horizonte y los shorts la leen por fecha).
            try:
                from api.services.rotation_strategy import ensure_daily_rotation
                from database.db_extended import ExtendedDatabase as _RotDB
                _rot = await _loop.run_in_executor(
                    None, lambda: ensure_daily_rotation(_RotDB(), apply=False)
                )
                if _rot.get("assignment"):
                    _logger.info(
                        "Rotation: day %s phases %s", _rot.get("day"),
                        {cid: info.get("phase") for cid, info in _rot["assignment"].items()},
                    )
            except Exception as exc:
                _logger.warning("Rotation init skipped: %s", exc)

            # Planning engine
            try:
                from api.services.planning_service import compute_and_store_horizon
                from database.db_extended import ExtendedDatabase
                _db = ExtendedDatabase()
                result = await _loop.run_in_executor(
                    None, lambda: compute_and_store_horizon(horizon_days=7, db=_db)
                )
                _logger.info("Planning engine: 7-day horizon planned (%d slots, %d days)",
                             result.get("total_slots", 0), result.get("days_planned", 0))
            except Exception as exc:
                _logger.warning("Planning engine init skipped: %s", exc)

            # Shorts scheduler
            try:
                from api.services.shorts_scheduler import generate_upcoming_shorts
                result = await _loop.run_in_executor(
                    None, lambda: generate_upcoming_shorts(days=7)
                )
                total = sum(int(v.split()[0]) for v in result.values() if v and v[0].isdigit())
                _logger.info("Shorts scheduler: 7-day plan generated (%d slots)", total)
                
                # v14: Cleanup excessive pending slots for today to prevent spam
                from api.services.shorts_scheduler import cleanup_excessive_shorts_slots
                cleanup_result = await _loop.run_in_executor(
                    None, cleanup_excessive_shorts_slots,
                )
                if cleanup_result.get("cancelled_native", 0) > 0 or cleanup_result.get("cancelled_clip", 0) > 0:
                    _logger.warning(
                        "Shorts cleanup: cancelled %d native + %d clip excess slots",
                        cleanup_result.get("cancelled_native", 0),
                        cleanup_result.get("cancelled_clip", 0),
                    )
            except Exception as exc:
                _logger.warning("Shorts scheduler init skipped: %s", exc)
        
        _startup_tasks = _asyncio.create_task(_startup_heavy_tasks())
        logging.getLogger("autotube.startup").info(
            "Deferred startup tasks: auto-recover + worker reconnect + planning + shorts will run in background"
        )
    else:
        # Check if paused due to quota exhaustion and quota has already reset.
        # When the API restarts after a deployment/SIGKILL, the recovery loop
        # may not have had a chance to auto-resume. We catch that here.
        _is_quota_pause = False
        _quota_reset_passed = False
        try:
            # Fase cuota: migrar el breaker global antiguo a su clave por proyecto
            _paused_db.backfill_project_quota_breakers()
            _is_quota_pause = _paused_db.get_system_state("quota_exhausted_at") not in (None, "")
            if _is_quota_pause:
                _reset_info = _paused_db.get_quota_reset_time()
                if _reset_info.get("exhausted") and _reset_info.get("reset_at_utc"):
                    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                    _reset_at = _dt.fromisoformat(_reset_info["reset_at_utc"])
                    if _reset_at.tzinfo is None:
                        _reset_at = _reset_at.replace(tzinfo=_tz.utc)
                    _now = _dt.now(_tz.utc)
                    _quota_reset_passed = _now >= _reset_at + _td(minutes=15)
        except Exception:
            pass

        if _quota_reset_passed:
            _paused_db.clear_quota_exhausted()
            logging.getLogger("autotube.startup").warning(
                "Quota reset already passed — scheduler auto-resumed at startup"
            )
        else:
            logging.getLogger("autotube.startup").warning(
                "SCHEDULER PAUSED — auto-recovery, planning, and shorts scheduling skipped"
            )
    
    # Launch schedule checker in background
    import asyncio
    def _supervised_loop(_name, _factory):
        from api.services.task_watchdog import supervise_loop
        _on_stale = None
        if _name == "schedule_checker":
            # A stale scheduler may still have a synchronous to_thread
            # operation running. Restarting only that asyncio task could
            # duplicate uploads/dispatches, so recover at process level.
            def _restart_api_after_stale(task_name):
                logging.getLogger("autotube.task_watchdog").critical(
                    "Critical loop '%s' stale; requesting controlled API restart",
                    task_name,
                )
                import os as _os
                import signal as _signal
                _os.kill(_os.getpid(), _signal.SIGTERM)
            _on_stale = _restart_api_after_stale
        return asyncio.create_task(
            supervise_loop(_name, _factory, on_stale=_on_stale)
        )

    schedule_task = _supervised_loop("schedule_checker", _schedule_checker_loop)

    # Consumidor de la cola de generación: loop supervisado propio para que un
    # cuelgue del scheduler no deje los jobs 'queued' sin despachar.
    queue_consumer_task = _supervised_loop("queue_consumer", _queue_consumer_loop)

    # ── Despacho de subidas: loop supervisado propio (nov 2026) ──
    # El despacho vivía al final del ciclo de planificación/generación: una fase
    # lenta (scrape, TTS, maratón) retrasaba material ya terminado y el día se
    # quedaba corto. Con heartbeat propio, una generación atascada no paraliza
    # la salida de los vídeos que ya están en cola.
    upload_dispatch_task = _supervised_loop("upload_dispatch", _upload_dispatch_loop)

    # Launch health monitor checker in background
    health_monitor_task = _supervised_loop("health_monitor", _health_monitor_loop)
    
    # Launch publish verification checker in background
    publish_verify_task = _supervised_loop("publish_verify", _publish_verify_loop)
    
    # Launch upload health checker in background (processing status monitoring)
    # This loop intentionally exits when the feature flag is disabled; do not
    # turn that expected no-op into a bounded restart sequence.
    health_checker_task = (
        _supervised_loop("upload_health_checker", _upload_health_checker_loop)
        if UPLOAD_HEALTH_CHECKER_ENABLED
        else asyncio.create_task(_upload_health_checker_loop())
    )
    
    # ── Shorts backfill PERMANENTLY DISABLED (see AGENTS.md invariant) ──
    # New shorts already include long-form links via build_short_description() at upload time.
    # The backfill loop consumed ~36k YT API quota units/day on already-linked shorts.
    # shorts_backfill_task = asyncio.create_task(_shorts_backfill_loop())
    shorts_backfill_task = None
    
    # Launch quota recovery loop (auto-resume scheduler after 6h)
    quota_recovery_task = _supervised_loop("quota_recovery", _quota_recovery_loop)

    # Launch gradual resume phase loop (avance autónomo de fases post-strike)
    resume_phase_task = _supervised_loop("resume_phase", _resume_phase_loop)

    # Launch social redistribution loop (backfill espejo progresivo)
    redistribution_task = _supervised_loop("redistribution", _redistribution_loop)

    # ── Cobertura de publicación (ago 2026): enforcer de la programación ──
    # Audita cada canal libre y dispara el repack si algún día próximo queda sin
    # cubrir (garantiza que "lo planeado se cumpla"). Loop independiente de 10 min.
    publish_coverage_task = _supervised_loop("publish_coverage", _publish_coverage_loop)

    # ── Estado real de publicación de shorts (ago 2026) ──
    # Reconcilia la verdad externa (yt-dlp + RSS, 0 cuota) de los shorts recientes
    # en las columnas derivadas (yt_visibility / yt_checked_at). La barra y los
    # endpoints leen esa verdad, no el status optimista que se marcaba al subir.
    yt_state_task = _supervised_loop("yt_state_reconcile", _yt_state_reconcile_loop)

    # ── Recuperación de packaging (ago 2026) ──
    # Reencola los vídeos que la compuerta final de packaging dejó en
    # 'validation_failed' y que ahora sí pasan el validador (p. ej. tras
    # relajar la política de títulos de canal2). 0 cuota.
    packaging_recovery_task = _supervised_loop("packaging_recovery", _packaging_recovery_loop)

    # ── Recuperación de renders retenidos por el gate de timeline (nov 2026) ──
    # Un fix desplegado con un render en vuelo no llega a ese worker (sobrevive
    # al restart). Cuando falla, el vídeo queda en 'error' para siempre. Este
    # loop lo reencola con el código nuevo, solo si el checkpoint tiene TODOS
    # los medios (los purgados no se pueden reconstruir fielmente).
    render_recovery_task = _supervised_loop("render_recovery", _render_recovery_loop)

    # ── Recordatorios operativos (v50): solo alertan, nunca ejecutan ──
    # Al vencer un scheduled_reminder se emite una alerta de sistema
    # (scheduled_reminder_due) para revisión humana. Sin acciones en silencio.
    reminders_task = _supervised_loop("reminders", _reminder_loop)

    # ── Liveness de la IP residencial de los agentes egress ──
    # Comprueba cada 5 min que cada canal gestionado sale por su IP residencial
    # esperada. Si cae → alerta egress_ip_down + flag egress_down_<slug>
    # (fail-closed: la delegación no intenta nada con la IP muerta).
    egress_monitor_task = _supervised_loop("egress_monitor", _egress_monitor_loop)

    # ── Replan diferido en segundo plano (ago 2026) ──
    # Consume las recomputaciones encoladas en scheduling_replan_requests
    # (cambios del panel "Configuración de Programación") SIN bloquear la
    # request HTTP. Procesa coalescido en ≤15-20 s.
    replan_bg_task = _supervised_loop("planning_replan", _planning_replan_loop)

    # ── Estrategia de publicación circular (4 canales × 4 fases) ──
    # Materializa la fase del día (Madrid) al arrancar y en cada cambio de día,
    # y reprográmica long-form + shorts para que el bonus surta efecto.
    rotation_task = _supervised_loop("rotation_daily", _rotation_daily_loop)

    # ── Experimento de crecimiento autónomo (growth-identidad-clusters) ──
    # Calcula la fase desde growth_experiment_started_at, aplica acciones y
    # concede/retira el +15 % por gates. Solo canal2-5. Kill-switch:
    # GROWTH_EXPERIMENT_LOOP_ENABLED=false. La lógica es fail-open.
    _growth_loop_enabled = os.getenv(
        "GROWTH_EXPERIMENT_LOOP_ENABLED", "true"
    ).strip().lower() not in {"0", "false", "no", "off", ""}
    growth_experiment_task = (
        _supervised_loop("growth_experiment_tick", _growth_experiment_tick_loop)
        if _growth_loop_enabled
        else None
    )
    _growth_weekly_enabled = os.getenv(
        "GROWTH_EXPERIMENT_WEEKLY_ENABLED", "true"
    ).strip().lower() not in {"0", "false", "no", "off", ""}
    growth_experiment_weekly_task = (
        _supervised_loop("growth_experiment_weekly", _growth_experiment_weekly_loop)
        if _growth_weekly_enabled
        else None
    )

    # Quota-free editorial reviews are opt-in per channel and only inspect new
    # uploads plus a daily channel audit. They never mutate historical videos.
    editorial_reviews_task = _supervised_loop("editorial_reviews", _editorial_reviews_loop)

    # ── Fase 3: señal de retención por fase (diario, 0 cuota) ──
    # Recalcula system_state["retention_feedback_{slug}"] desde las curvas ya
    # recolectadas; alimenta la directiva de los prompts de guion.
    retention_feedback_task = _supervised_loop("retention_feedback", _retention_feedback_loop)

    # ── Monitores de calidad (0 cuota): deriva de duración + regresión video ──
    quality_monitors_task = _supervised_loop("quality_monitors", _quality_monitors_loop)

    # ── Higiene de memoria (dic 2026): malloc_trim + telemetría RSS/swap ──
    # Sin esto el RSS del proceso uvicorn solo crece (fragmentación glibc).
    memory_hygiene_task = _supervised_loop("memory_hygiene", _memory_hygiene_loop)

    # ── Red de seguridad del marcado IA (sep 2026) ──
    # Reintenta marcar subidas recientes sin marcar cada 30 min (0 cuota). Cubre
    # el caso en que el hilo daemon post-subida falló; si la sesión de YT Studio
    # caducó, emite la alerta crítica browser_session_expired.
    ia_mark_reconcile_task = _supervised_loop("ia_mark_reconcile", _ia_mark_reconcile_loop)

    # ── Reaper de drivers Playwright huérfanos (sep 2026) ──
    # Mata SOLO drivers Node `run-driver` hijos de este proceso con antigüedad
    # > TTL (1h). Nunca toca drivers recientes ni de otros PIDs (ver
    # specs/playwright-driver-leak.md). Kill-switch: PLAYWRIGHT_REAPER_ENABLED.
    # Si está deshabilitado, se lanza sin supervisión (salir es intencional y no
    # debe contar como fallo/reinicio acotado, como upload_health_checker).
    from pipeline.playwright_reaper import is_enabled as _pw_reaper_enabled
    playwright_reaper_task = (
        _supervised_loop("playwright_reaper", _playwright_reaper_loop)
        if _pw_reaper_enabled()
        else asyncio.create_task(_playwright_reaper_loop())
    )

    # ── Retención de material (v64): barrido periódico de huérfanos ──
    # Complementa la purga post-subida. 0 cuota, no toca jobs activos ni
    # material pendiente. Kill-switch: MEDIA_RETENTION_SWEEP_ENABLED=false.
    from config import settings as _settings_mr
    media_retention_task = (
        _supervised_loop("media_retention", _media_retention_loop)
        if getattr(_settings_mr, "MEDIA_RETENTION_SWEEP_ENABLED", True)
        else asyncio.create_task(_media_retention_loop())
    )

    # ── Refresco del hold de generación (panel "Pausar generación") ──
    # Mantiene vivo el hold mientras el operador lo deje activo (0 cuota).
    # Ver api/routers/system.py: /api/system/generation-pause.
    generation_hold_refresh_task = _supervised_loop(
        "generation_hold_refresh", _generation_hold_refresh_loop
    )

    # ── Motor multifuente de ideas (dic 2026) ──
    # Captación + scoring en shadow/on según IDEA_ENGINE_MODE.
    # Kill-switch: IDEA_INGEST_ENABLED=false.
    try:
        from config.defaults import IDEA_INGEST_ENABLED as _ideas_ingest_enabled
    except Exception:  # noqa: BLE001
        _ideas_ingest_enabled = True
    ideas_ingest_task = (
        _supervised_loop("ideas_ingest", _ideas_ingest_loop)
        if _ideas_ingest_enabled
        else asyncio.create_task(_ideas_ingest_loop())
    )

    yield
    
    # Shutdown
    # fix ago 2026: apagado NO bloqueante. Los loops corren operaciones
    # síncronas vía run_in_executor (threads que no se pueden cancelar), por lo
    # que `await task` podía colgarse >60s y systemd mataba el servicio con
    # SIGKILL ("Failed with result 'timeout'"). Se cancela todo y se espera con
    # timeout acotado — el proceso sale en <10s.
    if _watchdog_stop is not None:
        _watchdog_stop.set()  # detiene el hilo daemon del watchdog
    _shutdown_tasks = [
        schedule_task, queue_consumer_task, upload_dispatch_task,
        health_monitor_task, publish_verify_task,
        health_checker_task, quota_recovery_task, resume_phase_task,
        redistribution_task,
        publish_coverage_task,
        yt_state_task,
        packaging_recovery_task,
        render_recovery_task,
        replan_bg_task,
        rotation_task,
        editorial_reviews_task,
        ia_mark_reconcile_task,
        playwright_reaper_task,
        media_retention_task,
        generation_hold_refresh_task,
        ideas_ingest_task,
    ]
    if _startup_tasks is not None:
        _shutdown_tasks.append(_startup_tasks)
    if growth_experiment_task is not None:
        _shutdown_tasks.append(growth_experiment_task)
    if growth_experiment_weekly_task is not None:
        _shutdown_tasks.append(growth_experiment_weekly_task)
    for _t in _shutdown_tasks:
        try:
            _t.cancel()
        except Exception:
            pass
    try:
        await asyncio.wait_for(
            asyncio.gather(*_shutdown_tasks, return_exceptions=True),
            timeout=8,
        )
    except asyncio.TimeoutError:
        logging.getLogger("autotube.startup").warning(
            "Shutdown: %d task(s) did not cancel within 8s — proceeding (threads del run_in_executor no son cancelables)",
            len(_shutdown_tasks),
        )
    shorts_backfill_task = None  # permanently disabled

    # ── WAL checkpoint at shutdown (Fase cuota ago 2026) ──
    # Evita WALs gigantes/corrupción al matar el proceso con cambios sin
    # checkpoint. Best-effort — nunca debe bloquear el apagado.
    try:
        import sqlite3 as _sq3
        from config.settings import DATABASE_PATH
        _wconn = _sq3.connect(str(DATABASE_PATH), timeout=5)
        _wconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _wconn.close()
        logging.getLogger("autotube.startup").info("WAL checkpoint done at shutdown")
    except Exception as _wal_exc:
        logging.getLogger("autotube.startup").warning(
            "WAL checkpoint failed at shutdown: %s", _wal_exc,
        )

    # ── FIX (stabilize-scheduler): salida forzada acotada para evitar SIGKILL.
    # Si quedan threads no-daemon colgados (p. ej. un upload con time.sleep de
    # spacing o una llamada de red bloqueante), el proceso no termina solo y
    # systemd acaba mandando SIGKILL tras TimeoutStopSec — matando también la
    # generación en curso. Lanzamos un thread daemon que fuerza os._exit(0)
    # tras un margen corto, garantizando una salida limpia sin SIGKILL.
    try:
        import os as _os_exit
        import threading as _threading_exit
        import time as _time_exit
        _exit_grace_sec = int(os.environ.get("SHUTDOWN_FORCE_EXIT_SEC", "20"))

        def _force_exit():
            _time_exit.sleep(_exit_grace_sec)
            logging.getLogger("autotube.startup").warning(
                "Shutdown: forcing os._exit(0) tras %ds (threads colgados) — "
                "evita SIGKILL de systemd",
                _exit_grace_sec,
            )
            _os_exit._exit(0)

        _exit_thread = _threading_exit.Thread(
            target=_force_exit,
            name="shutdown-force-exit",
            daemon=True,
        )
        _exit_thread.start()
    except Exception as _exit_setup_exc:
        logging.getLogger("autotube.startup").debug(
            "Shutdown force-exit setup skipped: %s", _exit_setup_exc,
        )


# ── Orphan detection config ─────────────────────────────────
ORPHAN_TIMEOUT_MINUTES = 60  # Jobs stuck for >1h without heartbeat are declared orphaned


async def _queue_consumer():
    """Process queued generation jobs sequentially, one at a time.
    
    Only dispatches when:
    - No job is currently running
    - Enough RAM is available (4 GB minimum)
    
    Jobs bypassing the queue (manual dashboard generation) are started
    directly via the API endpoint and skip this consumer.
    """
    import logging
    logger = logging.getLogger("autotube.queue")
    
    try:
        from api.services.lifecycle_monitor import touch_task_heartbeat
        touch_task_heartbeat("queue_consumer")
    except Exception:
        pass
    
    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
        
        # Find next queued job
        next_job = db.get_next_queued_job()
        if not next_job:
            return
        
        # Guard: don't dispatch if this channel already has a RUNNING job
        # Uses get_running_job_for_channel (not get_active_job_for_channel) so
        # a queued marathon job does not block itself from being dispatched.
        active_for_channel = db.get_running_job_for_channel(next_job["channel_id"])
        if active_for_channel:
            logger.debug("Queue consumer: channel %d already has running job #%d — skipping",
                        next_job["channel_id"], active_for_channel["id"])
            return
        
        # Global guard: defer dispatch while the long-form concurrency limit is
        # reached. Uses count_running_longform_jobs (not count_active_longform_jobs)
        # so queued marathon jobs do not block the consumer.
        _lf_limit = effective_max_concurrent_longform_jobs()
        if db.count_running_longform_jobs() >= _lf_limit:
            logger.debug("Queue consumer deferred: %d running long-form job(s) (limit %d) — retrying next tick",
                        db.count_running_longform_jobs(), _lf_limit)
            return
        
        # RAM gate: need at least 4 GB free
        try:
            from pipeline.ram_governor import is_ram_ok_for_dispatch
            if not is_ram_ok_for_dispatch():
                logger.info(
                    "Queue consumer: insufficient RAM — skipping dispatch for job #%d",
                    next_job["id"],
                )
                return
        except ImportError:
            pass  # ram_governor not available — proceed
        
        action = next_job.get("action", "generate_and_upload")

        logger.info(
            "Queue consumer: dispatching job #%d (channel_id=%d, action=%s)",
            next_job["id"], next_job["channel_id"], action,
        )

        if action == "reassemble":
            from api.services.generation_service import _run_reassembly_job
            asyncio.create_task(_run_reassembly_job(
                job_id=next_job["id"],
                video_id=next_job["video_id"],
            ))
        else:
            from api.services.generation_service import start_generation_job, start_generation_job_subprocess, USE_SUBPROCESS_WORKER

            if USE_SUBPROCESS_WORKER:
                asyncio.create_task(start_generation_job_subprocess(
                    job_id=next_job["id"],
                    channel_id=next_job["channel_id"],
                    video_id=next_job["video_id"],
                    action=action,
                ))
            else:
                asyncio.create_task(start_generation_job(
                    job_id=next_job["id"],
                    channel_id=next_job["channel_id"],
                    video_id=next_job["video_id"],
                    action=action,
                ))
        
    except Exception as e:
        logger.error("Queue consumer error: %s", e)


async def _queue_consumer_loop(startup_delay: float = 10.0, interval: float = 60.0):
    """Loop supervisado propio para drenar `generation_jobs.status='queued'`.

    Antes el consumidor se invocaba desde dentro de `_schedule_checker_loop`.
    Si el cuerpo del scheduler se colgaba en un `await` que nunca resolvía
    (incidente 2026-10-26: heartbeat de `queue_consumer` congelado ~20 h
    mientras el keepalive mantenía vivo el de `schedule_checker`), la cola de
    generación quedaba muda aunque el resto del sistema siguiera planificando.
    Al ser un loop supervisado independiente, su heartbeat y su watchdog no
    dependen de que el scheduler complete una iteración.
    """
    import logging
    logger = logging.getLogger("autotube.queue")

    await asyncio.sleep(startup_delay)  # deja estabilizar el event loop
    logger.info("Queue consumer loop started (interval: %.0fs)", interval)

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat
            touch_task_heartbeat("queue_consumer")
            await _queue_consumer()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — un fallo no debe matar el loop
            logger.error("Queue consumer loop error: %s", exc)
        await asyncio.sleep(interval)


def _scheduler_iteration_stalled(stalled_for_sec: float, ceiling_sec: float) -> bool:
    """True si el cuerpo del scheduler lleva demasiado sin completar iteración.

    El keepalive del scheduler solo debe enmascarar operaciones largas, no un
    loop realmente colgado. Se usa desde `_heartbeat_keepalive`: superado el
    techo, deja de latir para que el task_watchdog reinicie la API.
    """
    return ceiling_sec > 0 and stalled_for_sec > ceiling_sec


async def _publish_verify_loop():
    """Background loop: check if warming videos have been auto-published by YouTube.

    Runs every 5 minutes independently of frontend polling. For every warming
    (uploaded_private) video whose target_public_at has passed, and for orphaned
    'uploaded' videos, it triggers a quota-FREE wall-scrape verification thread
    (public RSS feed) that transitions them to 'published' when detected, or
    raises a system alert after a grace window if still not public.

    This ensures videos transition from 'warming' → 'published' even when nobody
    has the PipelineView open in the frontend — and does NOT consume YouTube
    API quota (so it keeps working while the API quota is exhausted).
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.publish_verify")
    
    await asyncio.sleep(60)  # Let API stabilize first
    
    logger.info("Publish verify loop started (interval: 5 min, quota-free scraping)")
    
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("publish_verify")
            # Pause gate: skip only when the operator explicitly paused the
            # scheduler. Scraping consumes NO quota, so we intentionally ignore
            # quota-exhaustion and remediation mode here (unlike the old
            # API-based verification, which was gated off by quota and left
            # warming videos stuck in 'uploaded_private' forever).
            try:
                from database.db_extended import ExtendedDatabase
                _db = ExtendedDatabase()
                if _db.get_system_state("scheduler_paused") == "true":
                    await asyncio.sleep(60)
                    continue
            except Exception:
                pass
            
            db = get_db()
            # Offload to thread pool — get_pipeline_status() makes sync sqlite3
            # calls that can block the event loop during lock contention.
            data = await asyncio.to_thread(db.get_pipeline_status)
            warming = data.get("warming", [])
            orphaned = data.get("orphaned", [])
            
            # ── Trigger publish verification ─────────────────────────────
            # v24 regression fix: the perf commit 912a6c6 removed these triggers
            # from get_pipeline_status() (to avoid spawning threads on every 60s
            # frontend poll), claiming this loop already handled them — but the
            # loop never actually called them. This left uploaded_private videos
            # stuck in 'warming' forever. Restore the triggers here, in the
            # 5-minute background loop, so verification still runs without
            # hammering the API from frontend polling.
            try:
                from database.db_extended import (
                    _maybe_trigger_publish_verification,
                    _maybe_trigger_orphaned_verification,
                )
                for row in warming:
                    _maybe_trigger_publish_verification(dict(row))
                for row in orphaned:
                    d = dict(row)
                    vid = d.get("video_id")
                    ch_slug = d.get("channel_slug", "")
                    yt_id = d.get("yt_video_id", "")
                    if vid and yt_id and ch_slug:
                        _maybe_trigger_orphaned_verification(vid, ch_slug, yt_id)
            except Exception as trig_exc:
                logger.warning("Publish verify trigger error: %s", trig_exc)
            
            if warming:
                logger.debug("Publish verify ping: %d warming video(s)", len(warming))
        except Exception as exc:
            logger.warning("Publish verify error: %s", exc)
        
        await asyncio.sleep(300)  # Every 5 minutes


async def _egress_monitor_loop():
    """Background loop: verifica la salud de la IP residencial de los agentes egress.

    Corre cada ~5 min (en thread vía asyncio.to_thread). Marca egress_down_<slug>
    y alerta egress_ip_down si el agente no sale por su IP residencial esperada.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.egress_monitor_loop")
    await asyncio.sleep(120)
    while True:
        try:
            from api.services.egress_monitor import check_all_egress
            from database.db_extended import ExtendedDatabase
            results = await asyncio.to_thread(check_all_egress, ExtendedDatabase())
            for slug, st in results.items():
                logger.debug("[egress_monitor] %s ok=%s ip=%s", slug, st["ok"], st.get("ip", ""))
        except Exception as exc:
            logger.warning("egress monitor loop error: %s", exc)
        await asyncio.sleep(60)


async def _editorial_reviews_loop():
    """Run opt-in quota-free editorial checkpoints once per hour."""
    import asyncio, logging
    logger = logging.getLogger("autotube.editorial_reviews")
    await asyncio.sleep(120)
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat
            from api.services.editorial_reviews import schedule_daily_audits, process_due_reviews
            from database.db_extended import ExtendedDatabase
            touch_task_heartbeat("editorial_reviews")
            db = ExtendedDatabase()
            scheduled = await asyncio.to_thread(schedule_daily_audits, db)
            result = await asyncio.to_thread(process_due_reviews, db)
            if scheduled or result.get("processed"):
                logger.info("Editorial reviews: scheduled=%d processed=%d succeeded=%d failed=%d",
                            scheduled, result.get("processed", 0), result.get("succeeded", 0),
                            result.get("failed", 0))
        except Exception as exc:
            logger.exception("Editorial reviews loop failed: %s", exc)
        await asyncio.sleep(3600)


async def _retention_feedback_loop():
    """Recompute the per-channel retention signal once a day (Fase 3, 0 cuota).

    Reads the retention curves already collected by the deep stats run and
    refreshes ``system_state["retention_feedback_{slug}"]``, which feeds the
    directive injected into script prompts. Never calls YouTube.
    Kill-switch: RETENTION_FEEDBACK_ENABLED / system_state[retention_feedback_disabled].
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.retention_feedback")
    await asyncio.sleep(360)  # dejar estabilizar API y recolección de stats
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat
            from api.services.retention_feedback import (
                compute_and_cache_all, mark_started,
            )
            from database.db_extended import ExtendedDatabase
            touch_task_heartbeat("retention_feedback")
            db = ExtendedDatabase()
            await asyncio.to_thread(mark_started, db)
            signals = await asyncio.to_thread(compute_and_cache_all, db)
            if signals:
                logger.info(
                    "Retention feedback: %d canales con senal (%s)",
                    len(signals),
                    ", ".join(
                        f"{s['slug']}={s['retention_pct']}%" for s in signals
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Retention feedback loop failed: %s", exc)
        await asyncio.sleep(86400)


async def _memory_hygiene_loop():
    """Devuelve al SO la memoria libre del heap y registra telemetría de RSS.

    glibc mantiene arenas por hilo (hasta 64 MiB cada una) y nunca devuelve al
    kernel las páginas liberadas: el RSS del proceso uvicorn sube hasta el mayor
    pico transitorio (planning/shorts/stats) y se queda ahí. Con MALLOC_ARENA_MAX=2
    (systemd) el número de arenas está acotado; este loop completa el ciclo con
    malloc_trim(0) cada 10 min para devolver las páginas libres del tope de cada
    arena. También deja huella (RSS/swap/cgroup) para detectar una regresión.

    Solo telemetría + memoria: no toca la DB, los jobs ni el scheduler.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.memory_hygiene")
    await asyncio.sleep(180)  # dejar estabilizar el arranque antes de medir
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("memory_hygiene")

            def _trim_and_measure() -> dict:
                import ctypes, gc
                gc.collect()
                try:
                    ctypes.CDLL("libc.so.6").malloc_trim(0)
                except Exception:
                    pass
                out = {"rss_mb": 0, "swap_mb": 0, "threads": 0, "cgroup_mb": 0}
                try:
                    with open("/proc/self/status") as fh:
                        for line in fh:
                            if line.startswith("VmRSS:"):
                                out["rss_mb"] = int(line.split()[1]) // 1024
                            elif line.startswith("VmSwap:"):
                                out["swap_mb"] = int(line.split()[1]) // 1024
                            elif line.startswith("Threads:"):
                                out["threads"] = int(line.split()[1])
                except Exception:
                    pass
                try:
                    with open("/sys/fs/cgroup/system.slice/autotube-panel.service/memory.current") as fh:
                        out["cgroup_mb"] = int(fh.read().strip()) // (1024 * 1024)
                except Exception:
                    pass
                return out

            m = await asyncio.to_thread(_trim_and_measure)
            logger.info(
                "Memory hygiene: rss=%d MiB swap=%d MiB threads=%d cgroup=%d MiB",
                m["rss_mb"], m["swap_mb"], m["threads"], m["cgroup_mb"],
            )
        except Exception:  # noqa: BLE001
            logger.debug("Memory hygiene loop failed", exc_info=True)
        await asyncio.sleep(600)


async def _quality_monitors_loop():
    """Duration-drift and video-phase regression monitors (0 cuota, 6h)."""
    import asyncio, logging
    logger = logging.getLogger("autotube.quality_monitors")
    await asyncio.sleep(300)
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat
            from api.services.quality_monitors import run_quality_monitors
            from database.db_extended import ExtendedDatabase
            touch_task_heartbeat("quality_monitors")
            db = ExtendedDatabase()
            result = await asyncio.to_thread(run_quality_monitors, db)
            logger.debug("Quality monitors: %s", result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Quality monitors loop failed: %s", exc)
        await asyncio.sleep(21600)


async def _yt_state_reconcile_loop():
    """Background loop: reconcile the REAL publication state of recent shorts.

    Runs every 5 minutes (0 YouTube Data API quota — uses yt-dlp + public RSS).
    Updates derived columns (yt_visibility / yt_checked_at / published_at) so the
    UI/endpoints can distinguish "programado" from "publicado" and surface
    silently-removed or stuck-private shorts instead of trusting the optimistic
    status written at upload time.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.yt_state_reconcile")

    await asyncio.sleep(90)  # Let API + other loops stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("yt_state_reconcile")
            from api.services.yt_state_reconciler import reconcile_recent_shorts
            from database.db_extended import ExtendedDatabase
            # Hard cap so a hung yt-dlp/network call can never starve the
            # heartbeat past the watchdog timeout (900s) and get the loop
            # cancelled. 300s < 900s leaves margin; the leaked thread finishes
            # on its own and reconciliation is idempotent.
            summary = await asyncio.wait_for(
                asyncio.to_thread(reconcile_recent_shorts, ExtendedDatabase()),
                timeout=300,
            )
            if summary.get("checked", 0) > 0:
                logger.info(
                    "YT state reconcile: checked=%d updated=%d (pub=%d priv=%d age=%d removed=%d stuck=%d err=%d)",
                    summary.get("checked", 0), summary.get("updated", 0),
                    summary.get("public", 0), summary.get("private", 0),
                    summary.get("age_restricted", 0), summary.get("removed", 0),
                    summary.get("stuck", 0), summary.get("errors", 0),
                )
        except Exception as exc:
            logger.warning("YT state reconcile error: %s", exc)

        await asyncio.sleep(300)  # Every 5 minutes


async def _media_retention_loop():
    """Background loop (v64): barrido periódico de material huérfano.

    Complementa la purga post-subida (retención 0 días). Borra solo archivos
    que ninguna entidad referencia (ni subida ni pendiente), no bloqueados y
    con antigüedad > MEDIA_RETENTION_MIN_AGE_HOURS. Kill-switch:
    MEDIA_RETENTION_SWEEP_ENABLED=false.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.media_retention")
    from config import settings as _settings

    await asyncio.sleep(300)  # Let API + other loops stabilize first

    # Kill-switch resuelto en arranque (requiere reinicio para cambiar).
    if not getattr(_settings, "MEDIA_RETENTION_SWEEP_ENABLED", True):
        logger.info("Media retention sweep disabled (MEDIA_RETENTION_SWEEP_ENABLED=false)")
        return

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("media_retention")
            from database.db_extended import ExtendedDatabase
            from pipeline.media_retention import purge_orphans
            min_age = getattr(_settings, "MEDIA_RETENTION_MIN_AGE_HOURS", 6)
            # Hard cap 600s < 900s del watchdog; el sweep es idempotente.
            report = await asyncio.wait_for(
                asyncio.to_thread(
                    purge_orphans, ExtendedDatabase(), None, min_age, False,
                ),
                timeout=600,
            )
            if report.get("freed_bytes", 0) > 0:
                logger.info(
                    "Media retention sweep freed %.2f GB (%s)",
                    report["freed_bytes"] / (1024 ** 3),
                    report.get("categories"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Media retention sweep error: %s", exc)

        await asyncio.sleep(getattr(_settings, "MEDIA_RETENTION_SWEEP_INTERVAL_S", 21600))


async def _generation_hold_refresh_loop():
    """Background loop: mantiene vivo el hold de generación activado por el panel.

    Mientras el operador mantenga la pausa de generación
    (``system_state["generation_hold"] == true``), re-asegura periódicamente los
    centinelas ``phase='hold'`` (heartbeat +2 días) para que el hold no caduque
    aunque la API lleve semanas sin reiniciarse. Si no hay intención de pausa, no
    hace nada. Sustituye al timer systemd externo ``autotube-hold-refresh``.
    0 cuota; pausa SOLO creación (long-form + shorts), nunca subidas.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.generation_hold")
    from database.db_extended import ExtendedDatabase

    await asyncio.sleep(120)  # Let API + other loops stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("generation_hold_refresh")
            from api.services import generation_hold as gh
            db = ExtendedDatabase()
            if gh.hold_intent(db):
                result = await asyncio.to_thread(
                    gh.ensure_hold, db, "self-heal periódico",
                )
                logger.info("Hold de generación refrescado (%s)", result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Generation hold refresh error: %s", exc)

        await asyncio.sleep(21600)  # Every 6 hours


async def _ideas_ingest_loop():
    """Loop supervisado del motor multifuente de ideas (captación + scoring).

    Al arrancar (antes de dormir) hace las tareas de puesta en marcha: sincroniza
    el catálogo y cierra runs huérfanos en RUNNING. Después duerme
    IDEA_INGEST_INTERVAL_MINUTES (def. 60) y ejecuta ``run_once`` en un hilo
    (HTTP + DB). El worker toma un flock por DB: nunca corre dos veces a la vez.
    Cada pasada deja una línea de resumen en el log (``uvicorn.error`` para que
    llegue al journal). Fail-open: un error nunca detiene la API.
    """
    import asyncio
    import logging
    logger = logging.getLogger("autotube.ideas_ingest")
    jlog = logging.getLogger("uvicorn.error")
    try:
        from config.defaults import IDEA_INGEST_ENABLED as _enabled, \
            IDEA_INGEST_INTERVAL_MINUTES as _interval
    except Exception:  # noqa: BLE001
        _enabled, _interval = True, 60
    if not _enabled:
        jlog.info("ideas_ingest: desactivado (IDEA_INGEST_ENABLED=false)")
        return
    # tareas de puesta en marcha inmediatas (sin esperar la primera pasada)
    try:
        from pipeline.ideas.worker import startup_tasks
        st = await asyncio.to_thread(startup_tasks)
        jlog.info("ideas_ingest: arranque %s", st)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ideas_ingest startup error: %s", exc)
        jlog.warning("ideas_ingest: arranque falló: %s", exc)
    await asyncio.sleep(120)
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("ideas_ingest")
            from pipeline.ideas.worker import run_once, summary_line
            res = await asyncio.wait_for(asyncio.to_thread(run_once), timeout=900)
            line = summary_line(res)
            logger.info("ideas_ingest: %s", line)
            jlog.info("ideas_ingest: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("ideas_ingest error: %s", exc)
            jlog.warning("ideas_ingest: error %s", exc)
        await asyncio.sleep(max(300, int(_interval) * 60))


async def _ia_mark_reconcile_loop():
    """Background loop: red de seguridad del marcado 'contenido alterado/IA'.

    Cada ~30 min reintenta marcar las subidas recientes (long + short) que
    quedaron sin marcar porque el hilo daemon post-subida falló. 3 intentos con
    backoff por ítem (vía ``mark_altered_content_robust``). No consume cuota
    (navegador). Si detecta la sesión de YT Studio caducada, el propio marcado
    emite la alerta crítica ``browser_session_expired``. Fail-open.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.ia_mark_reconcile")

    await asyncio.sleep(180)  # Let API + other loops stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("ia_mark_reconcile")
            from database.db_extended import ExtendedDatabase
            from api.services.ia_marking_health import reconcile_recent_ia_marks
            # Hard cap: el marcado con Playwright puede tardar; 600s < 900s del
            # watchdog para no ser cancelado por heartbeat vencido.
            summary = await asyncio.wait_for(
                asyncio.to_thread(reconcile_recent_ia_marks, ExtendedDatabase()),
                timeout=600,
            )
            if summary.get("attempted", 0) > 0:
                logger.info(
                    "IA mark reconcile: attempted=%d marked=%d failed=%d session_expired=%s",
                    summary.get("attempted", 0), summary.get("marked", 0),
                    summary.get("failed", 0), summary.get("session_expired", False),
                )
        except Exception as exc:
            logger.warning("IA mark reconcile error: %s", exc)

        await asyncio.sleep(1800)  # Every 30 minutes


async def _playwright_reaper_loop():
    """Background loop: mata drivers Node de Playwright huérfanos.

    Red de seguridad del ciclo de vida de Playwright (ver
    ``specs/playwright-driver-leak.md``). Un hilo daemon por job crea un driver
    Node que puede sobrevivir si su hilo propietario muere o si ``pw.stop()`` se
    intenta desde otro hilo. Este loop (cada ~10 min) mata SOLO hijos
    ``run-driver`` de ESTE proceso con antigüedad > TTL (1h por defecto) más las
    entradas del registry cuyo hilo propietario ya no existe. Nunca toca drivers
    recientes ni de otros PIDs (no rompe la invariante de una generación a la
    vez). Kill-switch: PLAYWRIGHT_REAPER_ENABLED=false.
    """
    import asyncio, logging, os
    logger = logging.getLogger("autotube.playwright_reaper")

    try:
        from pipeline.playwright_reaper import interval_seconds, is_enabled, reap_if_enabled
    except Exception as exc:  # noqa: BLE001
        logger.warning("Playwright reaper unavailable: %s", exc)
        return

    if not is_enabled():
        logger.info("Playwright reaper DISABLED (PLAYWRIGHT_REAPER_ENABLED=false)")
        return

    period = interval_seconds()
    logger.info("Playwright reaper started (interval=%.0fs)", period)
    await asyncio.sleep(120)  # deja estabilizar el resto de loops tras el arranque

    while True:
        try:
            stats = await asyncio.to_thread(reap_if_enabled)
            if stats.get("killed"):
                logger.warning(
                    "Playwright reaper killed %d orphaned driver(s): %s",
                    stats.get("killed"), stats.get("killed_pids"),
                )
            elif stats.get("orphaned_registry"):
                logger.debug(
                    "Playwright reaper: %d registry orphan(s), none past grace yet",
                    stats.get("orphaned_registry"),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Playwright reaper loop error: %s", exc)

        try:
            await asyncio.sleep(period)
        except asyncio.CancelledError:
            raise


async def _packaging_recovery_loop():
    """Background loop: requeue videos held at the final packaging gate.

    A ``validation_failed`` video that now passes the validator is returned to
    ``awaiting_upload``. Idempotent, 0 YouTube API quota.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.packaging_recovery")

    from api.services.packaging_recovery import (
        PACKAGING_RECOVERY_INTERVAL_MIN,
        recover_packaging_held_videos,
    )

    await asyncio.sleep(150)  # Let API + other loops stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("packaging_recovery")
            from database.db_extended import ExtendedDatabase
            summary = await asyncio.wait_for(
                asyncio.to_thread(recover_packaging_held_videos, ExtendedDatabase()),
                timeout=300,
            )
            if summary.get("recovered"):
                logger.info(
                    "Packaging recovery: %d requeued, %d skipped, %d errors",
                    summary["recovered"], summary.get("skipped", 0),
                    summary.get("errors", 0),
                )
        except Exception as exc:
            logger.warning("Packaging recovery tick failed: %s", exc)

        await asyncio.sleep(PACKAGING_RECOVERY_INTERVAL_MIN * 60)


async def _render_recovery_loop():
    """Background loop: requeue long-form renders held by timeline/narration gates.

    A code fix deployed while a worker is in flight does not reach that worker
    (workers survive API restarts by design). When it finally fails, the video
    stays in ``error``. This loop gives those videos a bounded reassembly with
    the current code. It only touches videos whose media checkpoint is intact;
    purged-media rows are left for a manual decision. Idempotent, 0 quota.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.render_recovery")

    from api.services.render_recovery import (
        INTERVAL_MIN,
        recover_render_held_videos,
    )

    await asyncio.sleep(180)  # Let API + queue consumer stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("render_recovery")
            from database.db_extended import ExtendedDatabase
            summary = await asyncio.wait_for(
                asyncio.to_thread(recover_render_held_videos, ExtendedDatabase()),
                timeout=300,
            )
            if summary.get("queued"):
                logger.info(
                    "Render recovery: %d queued, %d skipped, %d errors",
                    summary["queued"], summary.get("skipped", 0),
                    summary.get("errors", 0),
                )
        except Exception as exc:
            logger.warning("Render recovery tick failed: %s", exc)

        await asyncio.sleep(INTERVAL_MIN * 60)


async def _upload_health_checker_loop():
    """Background loop: process due upload health checks (YouTube processing monitoring).

    Runs every 5 minutes. Each check verifies a video's processingStatus via
    YouTube API and auto-retries uploads if encoding failed.
    Also performs periodic cleanup of old checks every 6 hours.
    """
    import asyncio, logging, time
    logger = logging.getLogger("autotube.health_checker")

    # ── Quota pruning (ago 2026): desactivado por defecto desde .env ──
    # UPLOAD_HEALTH_CHECKER_ENABLED=false → el task existe pero retorna de
    # inmediato (el shutdown del lifespan no necesita cambios).
    if not UPLOAD_HEALTH_CHECKER_ENABLED:
        return

    await asyncio.sleep(120)  # Let API stabilize first
    logger.info("Upload health checker loop started (interval: 5 min)")

    last_cleanup = time.time()

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("upload_health_checker")
            # ── Quota guard: skip health checks when YouTube API is exhausted ──
            from database.db_extended import ExtendedDatabase
            _hdb = ExtendedDatabase()
            if YT_REMEDIATION_MODE or _hdb.all_channels_quota_exhausted():
                await asyncio.sleep(300)
                continue

            from api.services.upload_health_checker import process_due_checks, cleanup_old_checks

            result = await asyncio.to_thread(process_due_checks)
            if result and (result.get("processed", 0) > 0 or result.get("failed_detected", 0) > 0):
                logger.info(
                    "Health checks: %d processed, %d failed detected, %d retried, %d errors",
                    result.get("processed", 0), result.get("failed_detected", 0),
                    result.get("retried", 0), result.get("errors", 0),
                )

            # Periodic cleanup every 6 hours
            if time.time() - last_cleanup > 21600:
                await asyncio.to_thread(cleanup_old_checks, max_age_days=7)
                last_cleanup = time.time()

        except Exception as exc:
            logger.warning("Upload health checker error: %s", exc)

        await asyncio.sleep(300)  # Every 5 minutes


async def _health_monitor_loop():
    """Periodic health check: scans for stuck/failed entities and generates alerts.
    Also broadcasts system snapshots to monitor WebSocket clients."""
    await asyncio.sleep(30)  # Give API time to fully start before first scan
    logger.info("Health monitor loop started (interval: 90s)")
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("health_monitor")
            from api.services.lifecycle_monitor import check_all_health
            db = get_db()
            # Offload to thread pool — check_all_health() makes sync sqlite3
            # calls that can block the event loop during lock contention.
            result = await asyncio.to_thread(check_all_health, db)
            # Watchdog: procesos node atascados en estado D (io_uring) → alerta.
            try:
                from api.services.system_watchdog import check_node_io_uring
                await asyncio.to_thread(check_node_io_uring, db)
            except Exception as _wd_exc:
                logger.debug("node watchdog: %s", _wd_exc)
            if result.get("alerts_created", 0) > 0:
                logger.info("Health check: %d new alerts created", result["alerts_created"])
            # Always broadcast system snapshot to monitor WS clients
            try:
                from api.routers.monitor import broadcast_status_snapshot, broadcast_monitor_update
                # Health alert broadcast
                if result.get("alerts_created", 0) > 0:
                    await broadcast_monitor_update({
                        "type": "health_update",
                        "alerts_created": result["alerts_created"],
                        "alerts_resolved": result.get("alerts_resolved", 0),
                    })
                # Periodic system snapshot
                await broadcast_status_snapshot()
            except Exception:
                pass
        except Exception as exc:
            logger.warning("Health monitor error: %s", exc)
        await asyncio.sleep(90)  # Check every 90 seconds


async def _reminder_loop():
    """Fire due scheduled reminders as SYSTEM ALERTS (never silent actions).

    v50: los recordatorios operativos (scheduled_reminders) son seguimientos
    que SOLO alertan: al vencer emiten una alerta de sistema
    `scheduled_reminder_due` visible en Monitor/Alert Center y se marcan como
    'alerted'. NO ejecutan generación, subida, stats ni cambios de
    configuración — el operador decide tras revisar la alerta.
    """
    await asyncio.sleep(45)  # startup grace
    logger.info("Reminders loop started (interval: 60s)")
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            from api.services.lifecycle_monitor import emit_alert, reminder_severity
            _tth("reminders")
            db = get_db()
            due = await asyncio.to_thread(db.get_due_scheduled_reminders)
            for r in due:
                alert_id = emit_alert(
                    db, entity_type="system",
                    entity_id=r["id"],          # estable, nunca NULL → dedup OK
                    alert_type=r.get("alert_type") or "scheduled_reminder_due",
                    # Severidad desde el metadata del recordatorio (default warning);
                    # permite recordatorios críticos (p.ej. checkpoints del experimento).
                    severity=reminder_severity(r.get("metadata_json")),
                    title=r["title"],
                    message=r["message"],
                    metadata={"reminder_id": r["id"], "due_at": r["due_at"]},
                )
                # Transición transaccional tras emitir: evita re-emitir el
                # mismo recordatorio en cada pasada del loop.
                await asyncio.to_thread(db.mark_scheduled_reminder_alerted, r["id"], alert_id)
                logger.info("Reminder #%s fired → alert #%s (%s)", r["id"], alert_id, r["title"])
                # Notificar a los clientes del Monitor para que el panel de
                # alertas se refresque sin recargar la página.
                try:
                    from api.routers.monitor import broadcast_monitor_update
                    await broadcast_monitor_update({
                        "type": "health_update",
                        "alerts_created": 1,
                        "alerts_resolved": 0,
                    })
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("Reminders loop error: %s", exc)
        await asyncio.sleep(60)


def _recover_quota_once(db, *, now_utc=None, dispatch_uploads=None) -> list:
    """Recover exhausted QUOTA PROJECTS after their own PT reset.

    Fase cuota (ago 2026): recovery POR PROYECTO. Cada proyecto GCP (cuenta)
    se recupera de forma independiente cuando supera su propio reset PT + 15min
    de margen. Un proyecto recuperado deja de bloquear SOLO sus canales; los
    demás siguen pausados hasta su propio reset.

    Reservation expiry runs on every pass, including when no breaker is active.
    In remediation mode the backlog is deliberately left untouched: the
    uploader dispatcher remains the sole admission path once an operator
    disables remediation.

    Returns: list of recovered project ids (empty list = nothing recovered).
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    expired = db.expire_youtube_quota_reservations()
    if expired:
        logger.info("Quota recovery: released %d stale quota reservation(s)", expired)

    now_utc = now_utc or _dt.now(_tz.utc)
    recovered: list = []
    try:
        exhausted_projects = db.get_exhausted_projects()
    except Exception:
        exhausted_projects = []
    if not exhausted_projects:
        return recovered

    for proj in exhausted_projects:
        try:
            reset_info = db.get_quota_reset_time(project_id=proj)
        except Exception:
            continue
        if not reset_info.get("exhausted") or not reset_info.get("reset_at_utc"):
            continue
        try:
            reset_at = _dt.fromisoformat(reset_info["reset_at_utc"])
            if reset_at.tzinfo is None:
                reset_at = reset_at.replace(tzinfo=_tz.utc)
        except (ValueError, TypeError):
            continue
        if now_utc < reset_at + _td(minutes=15):
            continue  # this project still within its safety buffer
        db.clear_quota_exhausted(project_id=proj)
        recovered.append(proj)
        logger.info("Quota recovery: project '%s' cleared (reset reached)", proj)

    if recovered:
        if YT_REMEDIATION_MODE:
            logger.warning(
                "Quota recovery cleared %d project breaker(s); remediation mode "
                "remains active, so no upload was dispatched.",
                len(recovered),
            )
        elif dispatch_uploads is not None:
            dispatch_uploads()
    return recovered


async def _resume_phase_loop():
    """Background loop: avance autónomo de las fases de reanudación post-strike.

    Las fases (0=bloqueado → 1=1 long cada 2 días → 2=1 long/día) se aplicaban
    solo en el arranque de la API (ensure_spam_holds). Este loop las re-evalúa
    cada 6 h para que un canal avance de fase (ej. día 6 → Fase 2) SIN necesidad
    de reiniciar ni ejecutar comandos. replan=False: el planning engine ya
    regenera el horizonte por su cuenta.
    """
    import asyncio as _asyncio

    _logger = logging.getLogger("autotube.resume_phase")

    await _asyncio.sleep(300)  # Let API stabilize first

    _logger.info("Resume-phase loop started (check every 6h, avance autónomo de fases)")

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("resume_phase")
            from database.db_extended import ExtendedDatabase
            from api.services.gradual_resume import apply_resume_phases
            _db = ExtendedDatabase()

            def _apply_once():
                return apply_resume_phases(_db, replan=False)

            result = await _asyncio.wait_for(
                _asyncio.to_thread(_apply_once),
                timeout=90,
            )
            changed = [a for a in (result or {}).get("applied", []) if _resume_phase_is_active(a)]
            if changed:
                _logger.warning(
                    "Resume-phase tick: %d canal(es) con fase activa (%s)",
                    len(changed),
                    ", ".join(f"{a['slug']}=fase{a['phase']}" for a in changed),
                )
        except Exception as exc:
            _logger.warning("Resume-phase tick failed (no crítico): %s", exc)
        await _asyncio.sleep(6 * 3600)


def _resume_phase_is_active(entry: dict) -> bool:
    """Return whether a resume result represents an active numeric phase.

    Explicit delivery policies intentionally report ``phase=None``.  Treating
    that value as an integer caused the supervised loop to crash on ``None > 0``.
    """
    if not isinstance(entry, dict):
        return False
    phase = entry.get("phase")
    return isinstance(phase, (int, float)) and not isinstance(phase, bool) and phase > 0


async def _quota_recovery_loop():
    """Background loop: recover after the PT reset and safety buffer.
    
    When YouTube API quota is exhausted, the uploader auto-pauses the scheduler
    and records the timestamp. After 6 hours (quota resets at midnight PST),
    this loop automatically resumes scheduling so videos can be uploaded again.
    
    Can also be resumed manually via POST /api/system/scheduler-resume
    which will preempt this loop (it checks scheduler_paused on each iteration).
    """
    import asyncio as _asyncio, logging
    from datetime import datetime as _dt, timezone as _tz
    
    _logger = logging.getLogger("autotube.quota_recovery")
    
    await _asyncio.sleep(120)  # Let API stabilize first
    
    _logger.info("Quota recovery loop started (check every 30 min, auto-resume at midnight PT + safety buffer)")

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("quota_recovery")
            from database.db_extended import ExtendedDatabase
            _db = ExtendedDatabase()

            def _dispatch_backlog():
                from api.services.upload_scheduler import dispatch_due_uploads
                return dispatch_due_uploads(db=_db)

            # ── Log de cada iteración (antes el loop quedaba mudo y era
            #     imposible diagnosticar por qué no recuperaba) ──
            try:
                _ex = _db.is_quota_exhausted()
                _ex_projects = _db.get_exhausted_projects()
                _logger.debug(
                    "Quota recovery tick: exhausted=%s projects=%s",
                    _ex, _ex_projects,
                )
            except Exception:
                pass

            # Timeout: si una llamada DB se bloquea, el loop no debe quedarse
            # colgado silenciosamente (incidente 15-ago).
            recovered = await _asyncio.wait_for(
                _asyncio.to_thread(
                    _recover_quota_once,
                    _db,
                    now_utc=_dt.now(_tz.utc),
                    dispatch_uploads=_dispatch_backlog,
                ),
                timeout=120,
            )
            # `recovered` es ahora la lista de proyectos GCP recuperados.
            if recovered or not _db.is_quota_exhausted():
                try:
                    if not YT_REMEDIATION_MODE:
                        if recovered:
                            _logger.info(
                                "Quota recovery complete — %d project(s) re-enabled: %s",
                                len(recovered), ", ".join(recovered),
                            )

                        # Resolve quota alerts of the RECOVERED projects only
                        # (cada cuenta mantiene su propia alerta quota_exhausted;
                        # un proyecto que sigue agotado conserva la suya).
                        try:
                            from api.services.quota_tracker import project_entity_id
                            with _db._connect() as _conn:
                                for _proj in recovered:
                                    _eid = project_entity_id(_proj)
                                    if _eid:
                                        _conn.execute(
                                            """UPDATE pipeline_alerts
                                               SET resolved = 1, resolved_at = datetime('now')
                                               WHERE alert_type = 'quota_exhausted'
                                                 AND entity_type = 'system'
                                                 AND entity_id = ? AND resolved = 0""",
                                            (_eid,),
                                        )
                                # Si ya no queda ningún proyecto agotado, limpiar
                                # también alertas stale (episodios previos /
                                # entidades legacy con entity_id desconocido).
                                if not _db.is_quota_exhausted():
                                    _conn.execute(
                                        """UPDATE pipeline_alerts
                                           SET resolved = 1, resolved_at = datetime('now')
                                           WHERE alert_type IN ('quota_exhausted', 'quota_warning')
                                             AND resolved = 0"""
                                    )
                                _conn.commit()
                        except Exception:
                            pass

                        # Log lifecycle event
                        try:
                            from api.services.lifecycle_monitor import log_event as _le
                            _le(_db, entity_type='system', entity_id=0, channel_id=None,
                                event='quota_recovered', status='info',
                                message='Quota auto-recovered (midnight PT reached)')
                        except Exception:
                            pass

                        # Broadcast update to WebSocket clients
                        try:
                            from api.routers.monitor import broadcast_monitor_update
                            await broadcast_monitor_update({
                                "type": "quota_recovered",
                                "message": "Quota auto-recovered after midnight PT reset — uploads re-enabled",
                            })
                        except Exception:
                            pass

                except Exception as _resume_exc:
                    _logger.warning("Quota recovery post-reset handling failed: %s", _resume_exc, exc_info=True)
        except Exception as _exc:
            _logger.warning("Quota recovery loop error: %s", _exc, exc_info=True)
        
        await _asyncio.sleep(1800)  # Check every 30 minutes


async def _redistribution_loop():
    """Background loop: drena la cola espejo (Máquina A) a ritmo seguro.

    Una subida por tick (10 min), respetando warm-up, cap diario y backoff
    por plataforma. Las subidas se hacen vía API (Rumble/Dailymotion/Facebook)
    — no compiten por RAM con la generación long-form.
    """
    import asyncio as _asyncio

    _logger = logging.getLogger("autotube.redistribution")

    await _asyncio.sleep(180)  # Let API stabilize first

    _logger.info("Redistribution loop started (1 upload/tick, cada 10 min)")

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("redistribution")
            from database.db_extended import ExtendedDatabase
            from api.services.redistribution_worker import redistribution_tick
            _db = ExtendedDatabase()

            def _tick_once():
                return redistribution_tick(_db)

            result = await _asyncio.wait_for(
                _asyncio.to_thread(_tick_once),
                timeout=600,
            )
            if result.get("uploaded"):
                _logger.info(
                    "Redistribution tick: %s",
                    ", ".join(result["uploaded"]),
                )
            elif result.get("channels_checked"):
                # Log solo cada cierto ruido: skip si nada que subir
                if len(result.get("skipped", [])) <= 3:
                    _logger.debug("Redistribution tick: %s", result)
        except Exception as _exc:
            _logger.warning("Redistribution tick failed (no crítico): %s", _exc)
        await _asyncio.sleep(600)  # cada 10 minutos


async def _publish_coverage_loop():
    """Background loop: garantiza la cobertura diaria de publicación.

    Cada 10 min audita que cada canal libre tenga su cuota de publicaciones
    programadas en los próximos días y dispara el repack del canal si hay huecos
    (ver api.services.publish_coverage.ensure_daily_publish_coverage). No consume
    cuota salvo los videos.update del repack (acotados por quota_gate).
    """
    import asyncio as _asyncio

    _logger = logging.getLogger("autotube.publish_coverage_loop")

    await _asyncio.sleep(120)  # Let API stabilize first

    _logger.info("Publish coverage loop started (cada 10 min)")

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("publish_coverage")
            from database.db_extended import ExtendedDatabase
            from api.services.publish_coverage import ensure_daily_publish_coverage
            _db = ExtendedDatabase()

            def _coverage_once():
                return ensure_daily_publish_coverage(_db)

            result = await _asyncio.wait_for(
                _asyncio.to_thread(_coverage_once),
                timeout=600,
            )
            if result.get("repacked"):
                _logger.info(
                    "Publish coverage: %d canal(es) repackeados — %s",
                    result["repacked"],
                    ", ".join(
                        f"{slug}={r['reason']}"
                        for slug, r in (result.get("channels") or {}).items()
                        if r.get("triggered")
                    ),
                )
        except Exception as _exc:
            _logger.warning("Publish coverage tick failed (no crítico): %s", _exc)
        await _asyncio.sleep(600)  # cada 10 minutos


async def _shorts_backfill_loop():
    """Background loop: gradually add long-form links to short descriptions.

    Processes shorts in small batches (15 every 30 min) to stay well under
    YouTube API quota. Survives restarts via system_state persistence.
    Runs until all published shorts have been linked, then idles.
    """
    import asyncio, logging, time
    logger = logging.getLogger("autotube.backfill")

    await asyncio.sleep(120)  # Let API stabilize first

    logger.info("Shorts backfill loop started (batch=15, interval=30 min)")

    while True:
        try:
            from api.services.shorts_backfill_service import (
                run_backfill_batch, is_backfill_complete, get_backfill_status,
            )

            if is_backfill_complete():
                # Still log occasionally so we know the loop is alive
                if not hasattr(_shorts_backfill_loop, "_idle_count"):
                    _shorts_backfill_loop._idle_count = 0
                _shorts_backfill_loop._idle_count += 1
                if _shorts_backfill_loop._idle_count % 12 == 1:  # ~every 6h
                    logger.debug("Backfill loop idle — all shorts already linked")
                await asyncio.sleep(1800)  # 30 min
                continue

            result = await asyncio.to_thread(run_backfill_batch)

            if result["updated"] > 0 or result["errors"] > 0:
                logger.info(
                    "Backfill batch: %d updated, %d errors | status=%s",
                    result["updated"], result["errors"],
                    get_backfill_status(),
                )

            if result["done"]:
                logger.info("Backfill complete! All shorts now have long-form links.")
                # Continue the loop in case new shorts are published later
                await asyncio.sleep(1800)
                continue

            await asyncio.sleep(1800)  # 30 min between batches

        except Exception as exc:
            logger.warning("Shorts backfill error: %s", exc)
            await asyncio.sleep(600)  # 10 min on error, then retry


def _quota_exhausted_safe() -> bool:
    """Check if YouTube quota is exhausted, catching all errors safely.
    
    Returns True if quota IS exhausted (skip API calls).
    Returns False if quota is OK or if the check itself failed (fail open).
    """
    try:
        from database.db_extended import ExtendedDatabase
        _qdb = ExtendedDatabase()
        return _qdb.is_quota_exhausted()
    except Exception:
        return False  # fail open — allow calls if DB is unreachable


async def _planning_replan_loop():
    """Consume recomputaciones encoladas (scheduling_replan_requests) cada ~15 s.

    Cambios del panel "Configuración de Programación" ya no bloquean la request:
    se encolan y aquí se ejecuta UNA pasada coalescida (horizonte long-form +
    shorts) bajo _REPLAN_LOCK. Sin peticiones pendientes → no hace nada.
    """
    import asyncio as _asyncio_rp, time as _time_rp
    logger = logging.getLogger("autotube.replan_bg")
    await _asyncio_rp.sleep(20)  # dejar arrancar e init horizon del scheduler

    _last_run = 0.0
    while True:
        try:
            # Heartbeat: sin esto el watchdog marca el loop como "stale" cada
            # ~10 min y lo cancela/reinicia, dejando recomputaciones durables
            # (p. ej. tras "Reprogramar Ahora") sin procesar a tiempo.
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth_rp
            _tth_rp("planning_replan")
            now = _time_rp.time()
            # Dejar al menos 8 s entre pasadas para coalescer ráfagas de clics.
            if now - _last_run < 8:
                await _asyncio_rp.sleep(8 - (now - _last_run))
                continue
            from database.db_extended import ExtendedDatabase
            _db = ExtendedDatabase()
            paused = _db.get_system_state("scheduler_paused") == "true"
            if paused:
                await _asyncio_rp.sleep(15)
                continue
            from api.services.planning_service import has_pending_replan_requests, run_pending_replan
            if has_pending_replan_requests(_db):
                _last_run = _time_rp.time()
                result = await _asyncio_rp.to_thread(run_pending_replan, _db)
                total = result.get("total_slots") if isinstance(result, dict) else None
                logger.info("Replan diferido procesado (slots=%s)", total)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("planning_replan loop: %s", exc, exc_info=True)
            await _asyncio_rp.sleep(15)
        await _asyncio_rp.sleep(15)


async def _rotation_daily_loop():
    """Circular publication strategy: materialize and apply the day's phases.

    Runs every 5 min and is idempotent. The first tick of each Madrid day
    materializes the four-phase assignment and rebuilds the long-form/shorts
    horizon so the new phase takes effect at the start of the day.
    """
    import asyncio as _asyncio_rot
    logger = logging.getLogger("autotube.rotation_loop")
    await _asyncio_rot.sleep(10)
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth_rot
            _tth_rot("rotation_daily")
            from database.db_extended import ExtendedDatabase
            _db = ExtendedDatabase()
            if _db.get_system_state("scheduler_paused") == "true":
                await _asyncio_rot.sleep(300)
                continue
            from api.services.rotation_strategy import ensure_daily_rotation
            result = await _asyncio_rot.to_thread(
                ensure_daily_rotation, _db, apply=True,
            )
            if result.get("newly_materialized"):
                logger.info(
                    "Rotation day %s applied: %s (horizon=%s)",
                    result.get("day"),
                    {cid: info.get("phase") for cid, info in (result.get("assignment") or {}).items()},
                    (result.get("horizon") or {}).get("total_slots"),
                )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("rotation_daily loop: %s", exc, exc_info=True)
        await _asyncio_rot.sleep(300)


async def _growth_experiment_tick_loop():
    """Background loop: controlador autónomo del experimento de crecimiento.

    Cada ``GROWTH_EXPERIMENT_TICK_SEC`` (default 1800 s = 30 min), primera
    ejecución a los 120 s del arranque. Calcula la fase desde la fecha sellada,
    aplica acciones de fase, concede/retira el +15 % por gates y escribe la
    cadencia diaria de forma idempotente. Solo canal2-5. Fail-open: un fallo
    nunca se propaga (``run_tick`` captura y loguea). 0 cuota.
    """
    import asyncio, logging, os
    logger = logging.getLogger("autotube.growth_experiment.loop")
    try:
        interval = int(os.getenv("GROWTH_EXPERIMENT_TICK_SEC", "1800") or 1800)
    except (TypeError, ValueError):
        interval = 1800
    interval = max(60, interval)

    await asyncio.sleep(120)  # Let API + other loops stabilize first

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("growth_experiment_tick")
            from api.services.growth_controller import run_tick
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
            summary = await asyncio.to_thread(run_tick, db)
            if (
                summary.get("phase_changed")
                or summary.get("granted")
                or summary.get("revoked")
                or summary.get("changes")
            ):
                logger.info(
                    "growth experiment tick: phase=%s changed=%s granted=%s revoked=%s changes=%s",
                    summary.get("phase"),
                    summary.get("phase_changed"),
                    summary.get("granted"),
                    summary.get("revoked"),
                    summary.get("changes"),
                )
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning("growth experiment tick error: %s", exc, exc_info=True)

        await asyncio.sleep(interval)


async def _growth_experiment_weekly_loop():
    """Loop semanal: cada lunes (Madrid) genera el informe semanal del experimento.

    0 cuota, fail-open. Solo escribe una vez por semana ISO (idempotente vía
    ``system_state['growth_experiment_weekly_last_week']``). Heartbeat:
    ``growth_experiment_weekly``. Kill-switch:
    ``GROWTH_EXPERIMENT_WEEKLY_ENABLED=false``.
    """
    import asyncio, logging, os
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    logger = logging.getLogger("autotube.growth_weekly.loop")
    try:
        interval = int(os.getenv("GROWTH_EXPERIMENT_WEEKLY_CHECK_SEC", "3600") or 3600)
    except (TypeError, ValueError):
        interval = 3600
    interval = max(300, interval)
    await asyncio.sleep(300)

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("growth_experiment_weekly")
            now_m = datetime.now(ZoneInfo("Europe/Madrid"))
            if now_m.weekday() == 0:  # lunes
                iso = now_m.isocalendar()
                week = f"{iso[0]}-W{iso[1]:02d}"
                from database.db_extended import ExtendedDatabase
                db = ExtendedDatabase()
                last_week = db.get_system_state("growth_experiment_weekly_last_week")
                if last_week != week:
                    from api.services.growth_weekly import write_weekly_report
                    root = Path(__file__).resolve().parent.parent
                    result = await asyncio.to_thread(
                        write_weekly_report,
                        db,
                        None,
                        root / "reports",
                        False,
                    )
                    db.set_system_state("growth_experiment_weekly_last_week", week)
                    logger.info(
                        "growth weekly report generated: week=%s cutoff=%s md=%s",
                        result.get("week"), result.get("cutoff_date"),
                        result.get("markdown_path"),
                    )
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001 — fail-open
            logger.warning("growth_experiment_weekly loop error: %s", exc, exc_info=True)
        await asyncio.sleep(interval)


async def _schedule_checker_loop():
    """Background loop that checks schedules, planned slots, orphans, and collects YouTube stats."""
    import asyncio, logging, time
    logger = logging.getLogger("autotube.scheduler")
    
    logger.info("Schedule checker loop started (checks every 5 min)")
    
    # Restore last_stats_collection from DB to avoid immediate re-collection after restart
    last_stats_collection = 0
    try:
        from database.db_extended import ExtendedDatabase
        _sched_db = ExtendedDatabase()
        raw = _sched_db.get_system_state("last_stats_collection")
        if raw:
            last_stats_collection = float(raw)
            logger.info("Restored last_stats_collection from DB: %.0f (age: %.0fh)",
                        last_stats_collection, (time.time() - last_stats_collection) / 3600)
    except Exception:
        pass
    
    last_lifecycle_check = time.time()
    last_recovery_check = 0
    last_shorts_recovery_check = 0
    last_smart_replan = 0
    last_slot_calculation = 0
    last_overlap_verify = 0  # v23: periodic overlap verification
    last_power_word_analysis = 0
    last_marathon_check = 0
    try:
        stored = _sched_db.get_system_state("last_marathon_check")
        if stored:
            last_marathon_check = float(stored)
    except Exception:
        pass
    last_view_gap_check = 0
    last_standalone_dispatch = 0  # standalone shorts auto-dispatch
    last_collab_run = 0  # daily collaboration engine
    last_ab_test_check = 0  # v31: A/B test sequential optimization
    last_recovery_checkpoint_check = 0
    try:
        stored = _sched_db.get_system_state("last_recovery_checkpoint_check")
        if stored:
            last_recovery_checkpoint_check = float(stored)
    except Exception:
        pass
    first_run = True

    # Restore last_view_gap_check from DB
    try:
        stored = _sched_db.get_system_state("last_view_gap_check")
        if stored:
            last_view_gap_check = float(stored)
    except Exception:
        pass

    # ── Keepalive del heartbeat durante operaciones largas ──────────────
    # El loop pasa mucho tiempo AWAITING trabajo en to_thread (dispatch,
    # upload, replan, cálculo de slots). Eso NO es un loop muerto: el event
    # loop sigue vivo. Antes, cualquier operación >30 min dejaba
    # `task_heartbeat_schedule_checker` sin refrescar y el watchdog reiniciaba
    # la API a mitad de faena (incidente 2026-10-24 08:43). Este task corre en
    # el MISMO event loop: si el loop se bloquea de verdad (llamada síncrona),
    # tampoco late y el watchdog sigue detectándolo.
    #
    # FIX (2026-10-27): el keepalive enmascaraba también un `await` colgado
    # (no bloqueo síncrono). Ahora solo late mientras el cuerpo haya iniciado
    # una iteración dentro de SCHEDULER_STALL_CEILING_SEC; superado ese techo
    # deja de latir y el task_watchdog reinicia la API.
    import os as _os_stall
    try:
        _stall_ceiling = float(
            _os_stall.getenv("SCHEDULER_STALL_CEILING_SEC", "7200")
        )
    except ValueError:
        _stall_ceiling = 7200.0
    _loop_progress = {"last_iteration": time.monotonic()}

    async def _heartbeat_keepalive(task_name: str, interval: float = 60.0):
        from api.services.lifecycle_monitor import touch_task_heartbeat
        try:
            while True:
                await asyncio.sleep(interval)
                _stalled_for = time.monotonic() - _loop_progress["last_iteration"]
                if _scheduler_iteration_stalled(_stalled_for, _stall_ceiling):
                    logger.error(
                        "Schedule checker body stalled for %.0fs (> %.0fs) — "
                        "withholding heartbeat so the watchdog restarts the API",
                        _stalled_for, _stall_ceiling,
                    )
                    continue
                touch_task_heartbeat(task_name)
        except asyncio.CancelledError:
            pass

    _keepalive = asyncio.create_task(
        _heartbeat_keepalive("schedule_checker"), name="heartbeat:schedule_checker",
    )
    _self_task = asyncio.current_task()
    if _self_task is not None:
        _self_task.add_done_callback(lambda _t: _keepalive.cancel())

    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("schedule_checker")
            # Marca de progreso: si una iteración no llega ni a empezar de
            # nuevo dentro del techo, el keepalive deja de enmascararlo.
            _loop_progress["last_iteration"] = time.monotonic()
            if first_run:
                first_run = False
                sleep_sec = 0  # immediate first run
            else:
                # ── Adaptive sleep: faster tick when behind schedule ──
                import time as _t_sleep
                try:
                    past_due = int(_sched_db.get_system_state("past_due_slots") or "0")
                except Exception:
                    past_due = 0
                if past_due >= 3:
                    sleep_sec = 60   # urgent catch-up: 1 min
                elif past_due >= 1:
                    sleep_sec = 120  # catch-up: 2 min
                else:
                    sleep_sec = 300  # normal: 5 min
                await asyncio.sleep(sleep_sec)

            # ── Pause gates ──
            # scheduler_paused: manual operator pause → blocks EVERYTHING
            # quota_exhausted_at: YouTube API quota exhausted (per PROJECT).
            #   _quota_exhausted     = algún proyecto agotado (solo informativo)
            #   _all_quota_exhausted = TODOS los proyectos agotados → gates globales
            # Generation (planned_slots, marathons, queue_consumer) continues in both modes
            # to build up backlog while waiting for quota reset.
            _paused_manual = False
            _quota_exhausted = False
            _all_quota_exhausted = False
            try:
                _paused_manual = _sched_db.get_system_state("scheduler_paused") == "true"
                _quota_exhausted = _sched_db.is_quota_exhausted()
                _all_quota_exhausted = _sched_db.all_channels_quota_exhausted()
            except Exception:
                pass

            now = time.time()

            # Recovery experiment reviews are local-DB only: never collect
            # stats or call YouTube here. The checkpoint ledger makes this
            # restart-safe and idempotent; quota exhaustion must not suppress
            # diagnostic alerts.
            from api.services.recovery_checkpoints import should_run_checkpoint_review
            if should_run_checkpoint_review(_paused_manual) and now - last_recovery_checkpoint_check >= 900:
                try:
                    from api.services.recovery_checkpoints import run_due_checkpoints
                    checkpoint_count = await asyncio.to_thread(
                        run_due_checkpoints, _sched_db
                    )
                    if checkpoint_count:
                        logger.info("Recovery checkpoints: %d alert(s) emitted", checkpoint_count)
                    _sched_db.set_system_state("last_recovery_checkpoint_check", str(now))
                except Exception as exc:
                    logger.warning("Recovery checkpoint review failed: %s", exc)
                last_recovery_checkpoint_check = now

            if not _paused_manual:
                local_hour = time.localtime().tm_hour

                # ════════════════════════════════════════════════════════════
                # Phase A: generation + planning (always active, no YT API)
                # ════════════════════════════════════════════════════════════
                # v40: _process_due_schedules() retirado del loop — la tabla
                # content_schedules está vacía en producción y la planificación
                # la gobiernan planned_slots (planning_service). Las funciones
                # se conservan (deprecadas) por si algún script legacy las usa.
                #
                # ── FIX (stabilize-scheduler): tocar el heartbeat antes de cada
                # operación larga (dispatch / upload / repack) para que una
                # operación que tarde minutos no deje el loop "stale" y dispare
                # un reinicio controlado de la API (que mataría la generación).
                _tth("schedule_checker")
                long_dispatched = await _process_planned_slots()

                # ── Shorts interleaving: when long-form is blocked (pipelining
                #     guard or no slots), try an extra shorts dispatch to fill
                #     the gap. Per-channel project guards inside decide.
                if not long_dispatched:
                    if not _all_quota_exhausted:
                        _tth("schedule_checker")
                        await _process_shorts_slots()
                    # ── Never-dry guard: if still no dispatch and pipeline
                    #     is running empty, force horizon replan.
                    try:
                        from api.services.planning_service import _ensure_never_dry
                        if _ensure_never_dry(_sched_db):
                            logger.info("Never-dry: emergency replan triggered")
                    except Exception as exc:
                        logger.debug("Never-dry check: %s", exc)

                # ── La cola `generation_jobs` la drena su propio loop
                #    supervisado (`_queue_consumer_loop`). Antes se llamaba
                #    aquí: un cuelgue del scheduler dejaba la cola muda aunque
                #    siguiera planificando (incidente 2026-10-26).
                #
                # ── FIX (stabilize-scheduler): refresca el heartbeat tras el
                # dispatch (puede tardar) antes de la siguiente fase.
                _tth("schedule_checker")

                # ════════════════════════════════════════════════════════════
                # Marathon check ("rueda"): sin cooldown por canal. Mientras el
                # backlog supere el umbral se encola el siguiente canal de la
                # rotación, un maratón a la vez. Intervalo corto (10 min) para
                # encadenar el siguiente en cuanto termina el anterior.
                # ════════════════════════════════════════════════════════════
                if now - last_marathon_check > 600:  # cada 10 min
                    try:
                        from api.services.marathon_service import check_and_dispatch_marathon
                        _tth("schedule_checker")
                        marathon_result = await asyncio.to_thread(
                            check_and_dispatch_marathon, _sched_db
                        )
                        if marathon_result:
                            logger.info(
                                "[MARATHON] Dispatched: channel=%s duration=%dmin sections=%d backlog=%d",
                                marathon_result.get("channel", "?"),
                                marathon_result.get("marathon_config", {}).get("duration_target", 60),
                                marathon_result.get("marathon_config", {}).get("num_sections", 12),
                                marathon_result.get("backlog", 0),
                            )
                    except Exception as exc:
                        logger.debug("Marathon check: %s", exc)
                    last_marathon_check = now
                    try:
                        _sched_db.set_system_state("last_marathon_check", str(now))
                    except Exception:
                        pass

                # ── Update catch-up state for adaptive sleep ──
                # Combined count of long-form AND shorts past-due slots.
                # Previously only counted planned_slots (long-form), which
                # meant a shorts-only backlog never triggered catch-up mode.
                # Now both queues contribute to the adaptive tick speed.
                try:
                    past_due_long = _sched_db.count_past_due_slots()
                    past_due_shorts = _sched_db.count_past_due_shorts_slots()
                    past_due = past_due_long + past_due_shorts
                    _sched_db.set_system_state("past_due_slots", str(past_due))
                except Exception:
                    pass

                # Process video lifecycle promotion actions every 15 minutes
                if now - last_lifecycle_check > 900:
                    await _process_lifecycle_actions()
                    last_lifecycle_check = now

                # ── v23: Overlap safety net — verify no publish-time collisions every 15 min ──
                if now - last_overlap_verify > 900:
                    try:
                        from api.services.upload_scheduler import verify_no_overlaps
                        result = await asyncio.to_thread(
                            verify_no_overlaps, db=_sched_db, auto_fix=True
                        )
                        if result and (result.get("fixed", 0) > 0 or result.get("remaining", 0) > 0):
                            logger.info(
                                "Overlap verify: %d fixed, %d remaining, %d errors",
                                result.get("fixed", 0), result.get("remaining", 0),
                                result.get("errors", 0),
                            )
                    except Exception as exc:
                        logger.debug("Overlap verify: %s", exc)
                    last_overlap_verify = now

                # ── Quota excess pruning: once per Pacific day, after PT reset + 15min buffer ──
                # v40: el exceso de cuota ya NO se poda en smart_replan (30 min);
                # se poda una vez por día tras el reset de medianoche PT. El guard
                # por día PT hace el paso idempotente.
                try:
                    from datetime import datetime as _dt_prune, timezone as _tz_prune, timedelta as _td_prune
                    from zoneinfo import ZoneInfo as _ZI
                    from api.services.planning_service import _cancel_excess_pending_by_quota
                    _now_utc = _dt_prune.now(_tz_prune.utc)
                    _pt_now = _now_utc.astimezone(_ZI("America/Los_Angeles"))
                    _pt_day = _pt_now.date().isoformat()
                    _last_pruned = _sched_db.get_system_state("last_quota_prune_pt_day")
                    if _last_pruned != _pt_day:
                        _pt_midnight = _dt_prune.combine(
                            _pt_now.date(), _dt_prune.min.time(), tzinfo=_ZI("America/Los_Angeles")
                        )
                        if _now_utc >= _pt_midnight.astimezone(_tz_prune.utc) + _td_prune(minutes=15):
                            _pruned = await asyncio.to_thread(_cancel_excess_pending_by_quota, _sched_db)
                            _sched_db.set_system_state("last_quota_prune_pt_day", _pt_day)
                            if _pruned:
                                logger.info(
                                    "Quota excess prune (PT midnight): cancelled %d pending slot(s)",
                                    _pruned,
                                )
                except Exception as exc:
                    logger.debug("Quota excess prune: %s", exc)

                # Auto-recovery: replan missing publications every 60 minutes
                if now - last_recovery_check > 3600:
                    await _process_recovery_planner()
                    last_recovery_check = now

                # Smart replan: every 30 min during active hours (10:00-23:00)
                if 10 <= local_hour <= 23 and now - last_smart_replan > 1800:
                    try:
                        from api.services.planning_service import smart_replan
                        result = await asyncio.to_thread(smart_replan, db=_sched_db)
                        if result and (result.get("cancelled_count", 0) > 0 or result.get("overcapacity_warn")):
                            logger.info(
                                "Smart replan: cancelled=%d, channels=%s, overcapacity=%s, pending=%d",
                                result.get("cancelled_count", 0),
                                result.get("channels_adjusted", []),
                                result.get("overcapacity_warn", False),
                                result.get("pending_total", 0),
                            )
                    except Exception as exc:
                        logger.debug("Smart replan: %s", exc)
                    last_smart_replan = now

                # ── A/B Testing: sequential title/thumbnail optimization (v31) ──
                # Runs every 60 minutes. Quota-aware: reads local DB, only hits
                # YT API if data is stale. Skip only if ALL projects are exhausted.
                if not _all_quota_exhausted and now - last_ab_test_check > 3600:
                    try:
                        from config.settings import ENABLE_AB_TESTING as _AB_GLOBAL
                        _ab_on = bool(_AB_GLOBAL)
                        if not _ab_on:
                            # Fase 1 packaging: el A/B se activa POR CANAL.
                            # El ciclo debe correr si CUALQUIER canal lo tiene on.
                            try:
                                from config.config_bridge import get_channel_config
                                for _ch in (_sched_db.get_channels(active_only=True) or []):
                                    if getattr(
                                        get_channel_config(_ch.get("slug", "")),
                                        "ENABLE_AB_TESTING", False,
                                    ):
                                        _ab_on = True
                                        break
                            except Exception:
                                pass
                        if _ab_on:
                            from api.services.ab_test_worker import ABTestWorker
                            _ab = ABTestWorker(_sched_db)
                            await asyncio.to_thread(_ab.run_cycle)
                    except Exception as exc:
                        logger.warning("AB test cycle error: %s", exc)
                    last_ab_test_check = now

                # Shorts auto-recovery: rebalance shorts every 120 minutes (v14: reduced from 60min)
                if now - last_shorts_recovery_check > 7200:
                    await _process_shorts_recovery_planner()
                    last_shorts_recovery_check = now

                # ── Horizon replan / top-up (v40 + Fase 1 continua) ──
                # Modo fábrica continua: top-up incremental cada 15 min (no borra
                # slots, extiende hacia delante). Modo clásico: replan completo
                # con gate de 24h desde el último replan (manual o automático).
                try:
                    from api.services.planning_service import (
                        compute_and_store_horizon, get_last_replan_ts,
                        HORIZON_REPLAN_INTERVAL_HOURS, continuous_generation_enabled,
                        top_up_horizon,
                    )
                    if continuous_generation_enabled(_sched_db):
                        _last_topup_ts = 0.0
                        try:
                            _raw_tu = _sched_db.get_system_state("last_horizon_topup_ts")
                            if _raw_tu:
                                _last_topup_ts = float(_raw_tu)
                        except (TypeError, ValueError):
                            _last_topup_ts = 0.0
                        if now - _last_topup_ts >= 15 * 60:
                            result = await asyncio.to_thread(top_up_horizon, db=_sched_db)
                            try:
                                _sched_db.set_system_state("last_horizon_topup_ts", str(time.time()))
                            except Exception:
                                pass
                            logger.info(
                                "Horizon top-up: +%d slots, %d día(s) planificados",
                                result.get("added", 0), result.get("days_planned", 0),
                            )
                    else:
                        if now - get_last_replan_ts(_sched_db) >= HORIZON_REPLAN_INTERVAL_HOURS * 3600:
                            result = await asyncio.to_thread(
                                compute_and_store_horizon, horizon_days=7, db=_sched_db
                            )
                            logger.info(
                                "Horizon replan (24h gate): %d slots, %d days",
                                result.get("total_slots", 0), result.get("days_planned", 0),
                            )
                except Exception as exc:
                    logger.debug("Horizon replan: %s", exc)

                # ── Daily shorts ensure (v40): independent daily check — once per
                # local day, persisted in system_state("last_shorts_daily_ensure").
                try:
                    _today_local = time.strftime("%Y-%m-%d")
                    _last_shorts_ensure = _sched_db.get_system_state("last_shorts_daily_ensure")
                    if _last_shorts_ensure != _today_local:
                        from api.services.shorts_scheduler import ensure_today_shorts_scheduled
                        await asyncio.to_thread(ensure_today_shorts_scheduled)
                        _sched_db.set_system_state("last_shorts_daily_ensure", _today_local)
                except Exception as exc:
                    logger.debug("Daily shorts ensure: %s", exc)

                # ── Backlog TTL diario (Fase 4): señalar vídeos con >14 días en cola ──
                try:
                    _last_ttl = _sched_db.get_system_state("last_backlog_ttl_sweep")
                    if _last_ttl != _today_local:
                        from api.services.planning_service import sweep_stale_backlog
                        result = await asyncio.to_thread(sweep_stale_backlog, db=_sched_db)
                        _sched_db.set_system_state("last_backlog_ttl_sweep", _today_local)
                        if result.get("flagged", 0):
                            logger.info("Backlog TTL sweep: %d vídeo(s) señalados", result["flagged"])
                except Exception as exc:
                    logger.debug("Backlog TTL sweep: %s", exc)

                # ── Transición automática de perfil (Fase 4 bis): strike → recovery
                # → normal tras N días sin strikes (kill-switch: auto_pacing_transition) ──
                try:
                    _last_apt = _sched_db.get_system_state("last_auto_pacing_check")
                    if _last_apt != _today_local:
                        from api.services.pacing_profile import auto_transition_profile
                        apt = await asyncio.to_thread(auto_transition_profile, db=_sched_db)
                        _sched_db.set_system_state("last_auto_pacing_check", _today_local)
                        if apt.get("transitioned"):
                            logger.info(
                                "Auto-pacing: %s → %s (%.0f días limpios)",
                                apt.get("from"), apt.get("to"), apt.get("clean_days") or 0,
                            )
                except Exception as exc:
                    logger.debug("Auto-pacing transition: %s", exc)

                # ── Salud del marcado IA (A4): reconciliación + heartbeat ──
                # Crítico si hay publicaciones recientes sin marcar; si no, info.
                try:
                    _last_ia = _sched_db.get_system_state("last_ia_mark_health_check")
                    if _last_ia != _today_local:
                        from api.services.ia_marking_health import check_ia_marking_health
                        _ia = await asyncio.to_thread(check_ia_marking_health, _sched_db)
                        _sched_db.set_system_state("last_ia_mark_health_check", _today_local)
                        logger.info(
                            "IA marking health: %s/%s marcados (backfill pendiente=%s)",
                            _ia.get("recent_total", 0) - _ia.get("recent_unmarked", 0),
                            _ia.get("recent_total", 0),
                            _ia.get("backfill_pending", 0),
                        )
                except Exception as exc:
                    logger.debug("IA marking health: %s", exc)

                # ════════════════════════════════════════════════════════════
                # Phase B: YT API-dependent operations (gated by quota)
                # Fase cuota (ago 2026): gate solo cuando TODOS los proyectos
                # están agotados — los guards internos son per-channel/proyecto.
                # ════════════════════════════════════════════════════════════
                if not _all_quota_exhausted and not YT_REMEDIATION_MODE:
                    # Primary shorts dispatch. La subida de long-form tiene su
                    # propio loop supervisado (`upload_dispatch`): así una fase
                    # lenta de generación (scrape/TTS/maratón) no retrasa la
                    # salida de material ya terminado (nov 2026).
                    await _process_shorts_slots()

                    # ── Thumbnail verification (v24) ──
                    # Fase cuota: el gate per-channel/proyecto vive DENTRO del
                    # servicio (should_skip_thumbnail_verify resuelve el proyecto
                    # del video). El gate global al 50% se eliminó porque
                    # bloqueaba la verificación de TODOS los canales cuando un
                    # solo proyecto estaba al 50% (medición global incorrecta).
                    # Quota pruning (ago 2026): desactivado por defecto (flag env).
                    if THUMBNAIL_VERIFY_ENABLED:
                        try:
                            from api.services.thumbnail_verification_service import run_thumbnail_verification_cycle
                            await run_thumbnail_verification_cycle(db=_sched_db)
                        except Exception as _tv_exc:
                            logger.debug("Thumbnail verification cycle: %s", _tv_exc)

                    # Standalone shorts: auto-dispatch trending topics every 120 min (10:00-23:00)
                    if 10 <= local_hour <= 23 and now - last_standalone_dispatch > 7200:
                        try:
                            from api.services.shorts_scheduler import dispatch_standalone_shorts_daily
                            await asyncio.to_thread(dispatch_standalone_shorts_daily)
                        except Exception as exc:
                            logger.debug("Standalone shorts dispatch: %s", exc)
                        last_standalone_dispatch = now

                    # Collaboration engine: daily at 3:00-4:00 UTC (off-peak)
                    if 3 <= local_hour <= 4 and now - last_collab_run > 82800:  # ~23h
                        try:
                            from pipeline.collaboration_engine import run_all_channels_collab
                            await asyncio.to_thread(run_all_channels_collab)
                            logger.debug("Collaboration round completed")
                        except Exception as exc:
                            logger.debug("Collaboration run: %s", exc)
                        last_collab_run = now

                    # ── Optimal publish slots: calculate once per day ──
                    if now - last_slot_calculation > 86400:
                        await _calculate_optimal_slots()
                        last_slot_calculation = now

                    # ── Daily view gap monitor ──
                    if STATS_ENABLED and now - last_view_gap_check > 86400:
                        try:
                            from api.services.view_gap_monitor import ViewGapMonitor
                            logger.info("Starting daily view gap check...")
                            monitor = ViewGapMonitor()
                            db = get_db()
                            results = await asyncio.to_thread(monitor.check_all_channels, db)
                            last_view_gap_check = now
                            try:
                                _sched_db.set_system_state("last_view_gap_check", str(int(now)))
                            except Exception:
                                pass
                            if results:
                                checked = results.get("channels_checked", 0)
                                gaps = results.get("gaps_detected", 0)
                                registered = results.get("videos_registered", 0)
                                logger.info(
                                    "View gap check: %d channels, %d gaps detected, %d videos auto-registered",
                                    checked, gaps, registered,
                                )
                                if gaps > 0:
                                    try:
                                        from api.routers.monitor import broadcast_monitor_update
                                        await broadcast_monitor_update({
                                            "type": "view_gap_alert",
                                            "gaps_detected": gaps,
                                            "channels_checked": checked,
                                            "videos_registered": registered,
                                        })
                                    except Exception:
                                        pass
                        except Exception as e:
                            logger.warning("Daily view gap check failed: %s", e)
                else:
                    # ── Quota exhausted: log periodically (once per hour) ──
                    if not hasattr(_schedule_checker_loop, '_last_qex_log') or \
                       now - _schedule_checker_loop._last_qex_log > 3600:
                        try:
                            _ex_projects = _sched_db.get_exhausted_projects()
                        except Exception:
                            _ex_projects = []
                        logger.info(
                            "⏸️ Quota API YouTube agotada (proyectos: %s) — "
                            "generación activa, subidas pausadas solo en esos proyectos. "
                            "Recuperación automática al reset de medianoche (PT).",
                            ", ".join(_ex_projects) or "?",
                        )
                        _schedule_checker_loop._last_qex_log = now

            # ── FIX (stabilize-scheduler): tocar el heartbeat antes del costoso
            # barrido de huérfanos (cleanup_orphaned_jobs + ghost workers) para
            # que no deje el loop stale si tarda.
            _tth("schedule_checker")
            await _detect_and_clean_orphans()
            
            # Collect YouTube stats every 6 hours
            # (INVARIANTE: STATS_AUTO_COLLECT nunca se activa — recolección
            # solo manual desde el dashboard. Ruta mantenida por si cambia la
            # política; pasa por el coordinador single-flight.)
            now = time.time()
            if STATS_AUTO_COLLECT and now - last_stats_collection > 21600:  # 6 hours
                _acquired, _st = _stats_coordinator.try_acquire(deep=False)
                if _acquired:
                    await asyncio.to_thread(
                        _collect_youtube_stats, deep=False, force=False,
                        run_id=_st.get("run_id"),
                    )
                last_stats_collection = now
                # Persist so a restart doesn't trigger immediate re-collection
                try:
                    _sched_db.set_system_state("last_stats_collection", str(int(now)))
                except Exception:
                    pass

            # ── Weekly power word analysis ──────────────────────────
            # Runs once per week (every 7 days = 604800 seconds).
            # Analyzes historical title performance and regenerates
            # each channel's TITLE_POWER_WORDS list.
            if STATS_ENABLED and now - last_power_word_analysis > 604800:  # 7 days
                try:
                    from pipeline.power_word_analyzer import analyze_all_channels
                    logger.info("Starting weekly power word analysis...")
                    results = await asyncio.to_thread(analyze_all_channels)
                    last_power_word_analysis = now
                    try:
                        _sched_db.set_system_state("last_power_word_analysis", str(int(now)))
                    except Exception:
                        pass
                    if results:
                        for r in results:
                            if r.get("error"):
                                logger.warning("Power word analysis failed for %s: %s",
                                             r.get("channel_slug"), r["error"])
                            else:
                                logger.info(
                                    "Power words updated for %s: %d words (was %d)",
                                    r.get("channel_slug"), r.get("new_count"), r.get("previous_count"),
                                )
                        logger.info("Weekly power word analysis: %d/%d channels updated",
                                   sum(1 for r in results if not r.get("error")), len(results))
                    else:
                        logger.info("Weekly power word analysis: no channels processed")
                except Exception as e:
                    logger.warning("Weekly power word analysis failed: %s", e)
                
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Schedule checker error: {e}")
            await asyncio.sleep(60)


def _get_available_ram_gb() -> float:
    """Return available RAM in GB, preferring SC_AVPHYS_PAGES, falling back to psutil."""
    try:
        import os
        avail_bytes = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        return avail_bytes / (1024 ** 3)
    except Exception:
        try:
            import psutil
            return psutil.virtual_memory().available / (1024 ** 3)
        except ImportError:
            return 99.0  # assume OK


async def _process_planned_slots():
    """Process due planned_slots using the dynamic planning engine.
    
    Returns True if a slot was dispatched, False otherwise (blocked/idle).
    """
    import logging
    logger = logging.getLogger("autotube.planner")
    try:
        from database.db_extended import ExtendedDatabase
        _db = ExtendedDatabase()
        if _db.get_system_state("scheduler_paused") == "true" or YT_REMEDIATION_MODE:
            return False  # Operator paused scheduling — skip dispatch
        
        # ── Early RAM gate: skip dispatch if a render is active and RAM is low ──
        # Prevents flooding the DB with error/blocked video/job records when
        # the render worker consumes most available RAM. The gate in
        # start_generation_job_subprocess() still acts as safety net, but this
        # avoids creating records that would be immediately rejected.
        try:
            active_count = _db.count_active_longform_jobs()
            if active_count >= effective_max_concurrent_longform_jobs():
                avail_gb = _get_available_ram_gb()
                if avail_gb < 3.0:
                    logger.debug(
                        "Planner skip: %d active long-form job(s) + %.1f GB free RAM (need >= 3 GB)",
                        active_count, avail_gb,
                    )
                    return False
        except Exception:
            pass  # Non-critical — let the subprocess guard handle it
    except Exception:
        pass
    try:
        from api.services.planning_service import process_planned_slots as dispatch
        # Capture the event loop BEFORE entering the thread pool.
        # process_planned_slots runs via asyncio.to_thread (thread pool
        # has no event loop), but internally schedules async tasks via
        # asyncio.create_task. Passing the main loop lets it use
        # run_coroutine_threadsafe instead.
        loop = asyncio.get_running_loop()
        result = await asyncio.to_thread(dispatch, loop=loop)
        if result:
            logger.info(
                "Planning dispatched: slot=%d job=%d video=%d channel=%s",
                result["slot_id"], result["job_id"], result["video_id"], result["channel_slug"],
            )
            return True
        return False
    except Exception as e:
        logger.error("Planning dispatch error: %s", e)
        return False


async def _process_upload_slots():
    """F2: Dispatch upload jobs for videos awaiting upload (generate_only completed).
    
    Called every 5 min by the checker loop.
    Uploads can run in parallel with generation (network vs CPU).
    """
    import logging
    logger = logging.getLogger("autotube.upload")
    try:
        from api.services.upload_scheduler import dispatch_due_uploads
        loop = asyncio.get_running_loop()
        result = await asyncio.to_thread(dispatch_due_uploads, loop)
        if result:
            logger.info(
                "Upload dispatched: video=%d job=%d channel=%s pub=%s",
                result["video_id"], result["job_id"], result["channel_slug"],
                (result.get("target_public_at") or "?")[:16] if result.get("target_public_at") else "?",
            )
    except Exception as e:
        logger.error("Upload dispatch error: %s", e)


async def _upload_dispatch_loop():
    """Dedicated, supervised upload dispatch loop (nov 2026).

    Kept separate from the planning/generation cycle on purpose: uploads are
    network work and must not wait behind a slow scrape, TTS or marathon. The
    loop respects the global pause and remediation mode; every safety gate
    (quota, account caps, spacing, egress, claims) stays inside
    ``dispatch_due_uploads``.
    """
    import logging
    logger = logging.getLogger("autotube.upload_dispatch")
    interval = max(60, int(os.getenv("UPLOAD_DISPATCH_INTERVAL_SEC", "300") or 300))
    await asyncio.sleep(45)  # Let the API stabilize and recovery scans run
    logger.info("Upload dispatch loop started (interval: %ss)", interval)
    while True:
        try:
            from api.services.lifecycle_monitor import touch_task_heartbeat as _tth
            _tth("upload_dispatch")
            from database.db_extended import ExtendedDatabase
            _db = ExtendedDatabase()
            if _db.get_system_state("scheduler_paused") == "true" or YT_REMEDIATION_MODE:
                await asyncio.sleep(interval)
                continue
            await _process_upload_slots()
        except Exception as exc:  # noqa: BLE001 — el loop nunca muere
            logger.warning("Upload dispatch loop error: %s", exc)
        await asyncio.sleep(interval)


async def _process_recovery_planner():
    """Check for channels behind daily target and replan missing slots.

    Runs every 60 min. Only active between 10:00-23:00 local time.
    Delegates to api.services.recovery_planner.auto_recover_missing_publications.
    """
    import asyncio
    import logging
    logger = logging.getLogger("autotube.recovery")
    try:
        from api.services.recovery_planner import auto_recover_missing_publications
        result = await asyncio.to_thread(auto_recover_missing_publications)
        if result and result.get("recovered_count", 0) > 0:
            logger.info(
                "Recovery: %d slot(s) created across %d channel(s): %s",
                result["recovered_count"],
                len(result.get("channels_affected", [])),
                ", ".join(result.get("channels_affected", [])),
            )
    except Exception as e:
        logger.error("Recovery planner error: %s", e)


async def _process_shorts_recovery_planner():
    """Check for channels behind/ahead daily shorts target and rebalance.

    Runs every 60 min. Only active between 10:00-23:00 local time.
    Delegates to api.services.shorts_recovery_planner.auto_recover_shorts.
    """
    import asyncio
    import logging
    logger = logging.getLogger("autotube.shorts_recovery")
    try:
        from api.services.shorts_recovery_planner import auto_recover_shorts
        result = await asyncio.to_thread(auto_recover_shorts)
        total = (result.get("recovered_count", 0) +
                 result.get("cancelled_count", 0))
        if total > 0:
            logger.info(
                "Shorts recovery: +%d added, -%d cancelled "
                "across %d channel(s): %s",
                result.get("recovered_count", 0),
                result.get("cancelled_count", 0),
                len(result.get("channels_affected", [])),
                ", ".join(result.get("channels_affected", [])),
            )
    except Exception as e:
        logger.error("Shorts recovery planner error: %s", e)


async def _process_smart_slots():
    """[DEPRECATED] Dispatch due planned_slots using the per-channel adaptive schedule engine.

    ⚠️  DEPRECATED (v26): this wrapper calls `schedule_engine.dispatch_next_due_slot`,
    which is legacy and no longer invoked by the checker loop. The active
    dispatcher is `_process_planned_slots` → `planning_service.process_planned_slots`.
    Kept for backward compatibility; do NOT wire this back into the checker loop.

    Uses per-channel average creation times, 6-day fair rotation,
    jitter (±15 min), and 15% buffer. Dispatches ONE slot at a time
    (only when no job is running).
    """
    import logging
    logger = logging.getLogger("autotube.smart_slots")
    try:
        from api.services.schedule_engine import dispatch_next_due_slot
        result = await asyncio.to_thread(dispatch_next_due_slot)
        if result:
            logger.info(
                "Smart slot dispatched: slot=%d job=%d video=%d channel=%s",
                result["slot_id"], result["job_id"], result["video_id"], result["channel_slug"],
            )
    except Exception as e:
        logger.error("Smart slot dispatch error: %s", e)


async def _process_shorts_slots():
    """Dispatch due shorts slots using shorts_scheduler.

    Dispatches ONE short at a time (only when no job is running).
    For clip shorts, waits for source long video to be completed.
    """
    import logging
    logger = logging.getLogger("autotube.shorts_scheduler")
    try:
        from database.db_extended import ExtendedDatabase
        _db = ExtendedDatabase()
        if _db.get_system_state("scheduler_paused") == "true":
            return  # Operator paused scheduling — skip dispatch
    except Exception:
        pass
    try:
        from api.services.shorts_scheduler import dispatch_next_due_shorts_slot
        # Capture the event loop BEFORE entering the thread pool.
        # dispatch_next_due_shorts_slot runs via asyncio.to_thread (thread pool
        # has no event loop), but internally calls asyncio.create_task which
        # requires one. Passing the main loop lets it use
        # run_coroutine_threadsafe instead.
        loop = asyncio.get_running_loop()
        result = await asyncio.to_thread(dispatch_next_due_shorts_slot, loop=loop)
        if result:
            logger.info(
                "Shorts slot dispatched: slot=%d channel=%s type=%s",
                result["slot_id"], result["channel_slug"], result["short_type"],
            )
        # ── Cobertura diaria de shorts (auditoría 1/día, alerta si canal seco) ──
        try:
            from api.services.shorts_scheduler import check_shorts_daily_coverage
            await asyncio.to_thread(check_shorts_daily_coverage, _db)
        except Exception as _cov_exc:
            logger.debug("Shorts coverage check skip: %s", _cov_exc)
    except Exception as e:
        logger.error("Shorts dispatch error: %s", e)


async def _calculate_optimal_slots():
    """Calculate optimal publish slots for all channels using YouTube Analytics data.
    
    Runs once per day. Fetches viewer activity by hour from YT Analytics API,
    crosses with historical DB performance, and computes 3 optimal time slots
    (per channel, per content type: long-form and shorts).
    
    If slots change significantly (>1h), triggers replanning:
    - Long-form: updates target_public_at for pending planned_slots
    - Shorts: regenerates shorts_planned_slots for the 7-day horizon
    """
    import logging
    logger = logging.getLogger("autotube.optimal_slots")
    try:
        from api.services.optimal_slots_calculator import calculate_and_replan_all
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
        
        # Cálculo + replan: I/O de YouTube Analytics y escrituras de slots.
        # Estaba llamándose SÍNCRONAMENTE dentro del event loop: bloqueaba
        # TODOS los loops y el ping del watchdog de systemd (incidente
        # 2026-10-24 08:43, heartbeat stale >30 min).
        import asyncio as _asyncio_opt
        result = await _asyncio_opt.to_thread(calculate_and_replan_all, db)
        
        channels = result.get("channels_processed", 0)
        slots = result.get("slots_calculated", 0)
        replanned = result.get("channels_replanned", 0)
        long_r = result.get("long_replanned", 0)
        shorts_r = result.get("shorts_replanned", 0)
        
        logger.info(
            "Optimal slots daily calc: %d channels, %d slots stored. "
            "Replanned: %d channels (%d long, %d shorts)",
            channels, slots, replanned, long_r, shorts_r,
        )
        
        # Log per-channel details
        for slug, detail in result.get("details", {}).items():
            if detail.get("error"):
                logger.warning("  %s: ERROR — %s", slug, detail["error"])
            else:
                long_s = detail.get("long_slots", [])
                short_s = detail.get("short_slots", [])
                niche = detail.get("niche", {})
                logger.info(
                    "  %s: long=%s short=%s niche=%s changed=(long:%s short:%s)",
                    slug,
                    [f"{s['hour']:02d}:00 (c={s.get('confidence',0):.2f})" for s in long_s],
                    [f"{s['hour']:02d}:00 (c={s.get('confidence',0):.2f})" for s in short_s],
                    niche.get("description", "unknown") if niche else "unknown",
                    detail.get("long_changed", False),
                    detail.get("shorts_changed", False),
                )
                
    except Exception as e:
        logger.error("Optimal slots calculation failed: %s", e)


def _process_due_schedules_sync() -> list[dict]:
    """Synchronous DB work for schedule dispatch. Returns list of dispatch payloads.

    ⚠️  DEPRECATED (v26): the `content_schedules` cron table is empty in
    production and this legacy scheduler is not used — planning is driven by
    `planned_slots` (planning_service) + `shorts_planned_slots`. Kept for
    backward compatibility; do NOT rely on it for scheduling.

    Offloaded to thread pool by _process_due_schedules() so that sqlite3.connect()
    (with busy_timeout=30000) and ExtendedDatabase calls do not block the asyncio
    event loop.
    """
    import sqlite3, logging
    from datetime import datetime
    from config.settings import DATABASE_PATH
    logger = logging.getLogger("autotube.scheduler")
    
    from database.db_extended import ExtendedDatabase
    db = ExtendedDatabase()
    
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        "SELECT cs.*, c.slug as channel_slug FROM content_schedules cs "
        "JOIN channels c ON cs.channel_id = c.id "
        "WHERE cs.active = 1 AND datetime(cs.next_run_at) <= datetime(?)",
        (now,),
    ).fetchall()
    
    if not rows:
        conn.close()
        return []
    
    dispatch_payloads = []
    
    for row in rows:
        s = dict(row)
        logger.info(f"Running schedule #{s['id']}: {s['channel_slug']} action={s['action']}")
        
        # ── Per-channel guard: skip if this channel already has a running job ──
        active_for_channel = db.get_active_job_for_channel(s["channel_id"])
        if active_for_channel:
            logger.debug("Schedule #%d skipped: channel %d already has active job #%d",
                        s["id"], s["channel_id"], active_for_channel["id"])
            try:
                conn.execute(
                    "UPDATE content_schedules SET next_run_at = datetime('now', 'localtime', '+5 minutes') "
                    "WHERE id = ?", (s["id"],)
                )
                conn.commit()
            except Exception:
                pass
            continue
        
        # ── Global guard: skip if long-form concurrency limit reached ──
        _lf_limit = effective_max_concurrent_longform_jobs()
        if db.count_active_longform_jobs() >= _lf_limit:
            logger.debug("Schedule #%d deferred: %d active long-form job(s) running globally (limit %d)",
                        s["id"], db.count_active_longform_jobs(), _lf_limit)
            try:
                conn.execute(
                    "UPDATE content_schedules SET next_run_at = datetime('now', 'localtime', '+5 minutes') "
                    "WHERE id = ?", (s["id"],)
                )
                conn.commit()
            except Exception:
                pass
            continue
        
        try:
            # ── Enter dispatch critical section ──────────────────
            from api.services.generation_service import _DISPATCH_LOCK
            
            with _DISPATCH_LOCK:
                # Re-check global guard under lock (belts-and-suspenders)
                from database.db_extended import ExtendedDatabase
                _db2 = ExtendedDatabase()
                if _db2.count_active_longform_jobs() >= effective_max_concurrent_longform_jobs():
                    logger.debug("Schedule #%d deferred (under lock): long-form limit reached", s["id"])
                    try:
                        conn.execute(
                            "UPDATE content_schedules SET next_run_at = datetime('now', 'localtime', '+5 minutes') "
                            "WHERE id = ?", (s["id"],)
                        )
                        conn.commit()
                    except Exception:
                        pass
                    continue
                
                # Launch the generation job
                db2 = ExtendedDatabase()
                
                # Create a video record
                cursor = conn.execute(
                    "INSERT INTO videos (canal, channel_id, video_path, status, progress, created_at) VALUES (?, ?, '', 'generating', 0, CURRENT_TIMESTAMP)",
                    (s["channel_slug"], s["channel_id"]),
                )
                conn.commit()
                video_id = cursor.lastrowid
                
                # Create job record — mark running IMMEDIATELY (close TOCTOU race)
                job_id = db2.create_job(s["channel_id"], s["action"], video_id)
                db2.update_job(job_id, status="running")
                
                # Update schedule: calculate next run
                if s["schedule_type"] == "recurring":
                    try:
                        interval_h = int(s["interval_h"])
                        if interval_h <= 0:
                            interval_h = 1
                    except (ValueError, TypeError):
                        interval_h = 1
                    conn.execute(
                        "UPDATE content_schedules SET last_run_at = ?, "
                        "next_run_at = datetime('now', 'localtime', '+' || ? || ' hours'), video_id = ? WHERE id = ?",
                        (now, str(interval_h), video_id, s["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE content_schedules SET last_run_at = ?, active = 0, video_id = ? WHERE id = ?",
                        (now, video_id, s["id"]),
                    )
                conn.commit()
            # ── End dispatch critical section ────────────────────
            
            dispatch_payloads.append({
                "job_id": job_id,
                "channel_id": s["channel_id"],
                "video_id": video_id,
                "action": s["action"],
                "content_id": s.get("content_id"),
            })
            
        except Exception as e:
            logger.error(f"Schedule #{s['id']} failed: {e}")
            conn.execute(
                "UPDATE content_schedules SET next_run_at = datetime('now', 'localtime', '+1 hour') WHERE id = ?",
                (s["id"],),
            )
            conn.commit()
    
    conn.close()
    return dispatch_payloads


async def _process_due_schedules():
    """Find and execute due schedules (async wrapper).

    ⚠️  DEPRECATED (v26, v40): backed by the empty `content_schedules` cron table;
    planning is driven by planned_slots. Kept for backward compatibility —
    possible legacy scripts may still call it, but the checker loop NO LONGER
    invokes it (removed in v40).

    All synchronous DB operations (sqlite3.connect, ExtendedDatabase methods,
    threading.Lock acquisition) are offloaded to a thread pool so that none of
    them block the asyncio event loop — preventing watchdog timeouts during
    SQLite lock contention with the worker process.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.scheduler")
    
    dispatch_payloads = await asyncio.to_thread(_process_due_schedules_sync)
    
    if not dispatch_payloads:
        return
    
    # Fire and forget the generation (don't await) — must stay in event loop
    from api.services.generation_service import start_generation_job, start_generation_job_subprocess, USE_SUBPROCESS_WORKER
    
    for payload in dispatch_payloads:
        if USE_SUBPROCESS_WORKER:
            asyncio.create_task(
                start_generation_job_subprocess(
                    job_id=payload["job_id"],
                    channel_id=payload["channel_id"],
                    video_id=payload["video_id"],
                    action=payload["action"],
                )
            )
        else:
            asyncio.create_task(
                start_generation_job(
                    job_id=payload["job_id"],
                    channel_id=payload["channel_id"],
                    video_id=payload["video_id"],
                    action=payload["action"],
                    content_id=payload.get("content_id"),
                )
            )


async def _detect_and_clean_orphans():
    """Detect orphaned generation jobs/videos and mark them as failed.
    
    Runs every 5 minutes as part of the schedule checker loop.
    Declares a job/video orphaned if stuck for > ORPHAN_TIMEOUT_MINUTES (60 min).
    
    Offloaded to thread pool to avoid blocking the async event loop.
    """
    import asyncio, logging
    logger = logging.getLogger("autotube.orphans")
    
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _detect_and_clean_orphans_sync)
    except Exception as exc:
        logger.error("Orphan detection failed: %s", exc, exc_info=True)


# ── Stuck insight detection config ────────────────────────
# v20.1: use heartbeat-based detection (3 min stale = dead)
INSIGHT_ORPHAN_HEARTBEAT_SECONDS = 180  # 3 min without heartbeat → orphan
INSIGHT_ORPHAN_LEGACY_MINUTES = 15      # fallback for rows without heartbeat column

def _cleanup_orphaned_insights(db, logger,
                                heartbeat_seconds=INSIGHT_ORPHAN_HEARTBEAT_SECONDS,
                                legacy_minutes=INSIGHT_ORPHAN_LEGACY_MINUTES):
    """Mark stuck channel_insights rows as failed.

    Uses heartbeat-based detection (v20.1): if heartbeat_at is older than
    heartbeat_seconds, the analysis thread is dead/hung.
    Falls back to generated_at for legacy rows without heartbeat column.
    """
    import logging as _log_mod
    if logger is None:
        logger = _log_mod.getLogger("autotube.insights")

    try:
        with db._connect() as conn:
            # Primary: heartbeat-based detection
            cursor = conn.execute(
                """UPDATE channel_insights
                   SET status = 'failed',
                       error_msg = 'Analysis timed out — no heartbeat for ' || ? || 's'
                   WHERE status = 'processing'
                     AND heartbeat_at IS NOT NULL
                     AND heartbeat_at < datetime('now', ?)""",
                (str(heartbeat_seconds), f'-{heartbeat_seconds} seconds'),
            )
            count_hb = cursor.rowcount

            # Fallback: legacy rows without heartbeat_at (use generated_at)
            cursor = conn.execute(
                """UPDATE channel_insights
                   SET status = 'failed',
                       error_msg = 'Analysis timed out — auto-cleaned (legacy, ' || ? || ' min)'
                   WHERE status = 'processing'
                     AND heartbeat_at IS NULL
                     AND generated_at < datetime('now', ?)""",
                (str(legacy_minutes), f'-{legacy_minutes} minutes'),
            )
            count_legacy = cursor.rowcount
            conn.commit()

            total = count_hb + count_legacy
            if total > 0:
                logger.warning(
                    "Orphaned insights cleaned: %d (heartbeat) + %d (legacy) → failed",
                    count_hb, count_legacy,
                )
            else:
                logger.debug("Orphan check: no stale insights found")
    except Exception as exc:
        logger.error("Insight orphan cleanup failed: %s", exc, exc_info=True)


# ── Filesystem retry helper with exponential backoff ────────
# Used by ghost worker detection and temp file cleanup to
# survive transient filesystem errors (NFS stalls, /proc races,
# disk I/O contention).
#
# Expected error cases:
#   OSError        — stale file handle, /proc entry disappeared mid-read,
#                    disk full, filesystem remounted readonly.
#   IOError        — Python 2 compat alias; treated same as OSError.
#   PermissionError — file exists but process lacks read/write access;
#                     typically from container capability restrictions.
#   FileNotFoundError — /proc/<pid>/cmdline vanished between pgrep and open;
#                       normal race condition on fast-dying processes.
#
# Non-blocking: failures are logged at DEBUG with full traceback and
# the caller continues with the next item.  No exception propagates up
# to the orphan detection loop — the checker must keep running every 5 min.

def _retry_fs_op(op_fn, max_retries=3, base_delay=0.5, label=""):
    """Retry a filesystem operation with exponential backoff.
    
    Args:
        op_fn: Callable that performs the filesystem operation.
        max_retries: Maximum attempts (default 3 → 0.5s, 1s, 2s delays).
        base_delay: Starting delay in seconds; doubles each attempt.
        label: Human-readable label for debug logs.
    
    Returns:
        The result of op_fn() on success.
    
    Raises:
        OrphanCleanupError (non-blocking): After all retries exhausted.
    """
    import time as _time
    last_exc = None
    for attempt in range(max_retries):
        try:
            return op_fn()
        except (OSError, IOError, PermissionError, FileNotFoundError) as exc:
            last_exc = exc
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                _orphan_logger.debug(
                    "fs retry %d/%d for %s after %.1fs: %s",
                    attempt + 1, max_retries, label, delay, exc,
                    exc_info=True,
                )
                _time.sleep(delay)
    # All retries exhausted — raise non-blocking exception
    raise OrphanCleanupError(
        f"Filesystem operation '{label}' failed after {max_retries} attempts: {last_exc}"
    ) from last_exc


# ── Non-blocking exception class ────────────────────────────
# Raised by retry helpers and cleanup functions when a filesystem
# operation fails after all retries.  This is NOT a fatal error —
# the orphan detection loop catches it per-item and continues.
# The 'blocking' attribute is explicitly False to signal the
# caller that execution should proceed.

class OrphanCleanupError(Exception):
    """Non-blocking exception for orphan cleanup failures.
    
    Raised when a single file/process operation fails after all
    retries.  The orphan detection loop continues with the next
    item — this exception does NOT abort the entire phase.
    """
    def __init__(self, message: str, blocking: bool = False):
        super().__init__(message)
        self.blocking = blocking


# ── Module-level orphan logger (shared by helpers) ──────────
_orphan_logger = logging.getLogger("autotube.orphans")


def _read_cmdline_with_retry(pid: int) -> str:
    """Read /proc/<pid>/cmdline with pre-validation and retry.
    
    Expected error cases:
      - FileNotFoundError: Process died between pgrep and open
        (normal race condition — skip silently).
      - PermissionError: Container/capability restrictions
        (process belongs to a different namespace).
    
    Returns cmdline string on success, empty string on permanent failure.
    """
    import os as _os
    _proc_path = f'/proc/{pid}/cmdline'
    
    # Pre-validate: check existence and readability before attempting open.
    # Avoids a noisy FileNotFoundError traceback for processes that died
    # between the pgrep scan and this read.
    if not _os.path.exists(_proc_path):
        _orphan_logger.debug(
            "Ghost worker PID %d: /proc/cmdline vanished before read "
            "(process died — normal race condition)", pid,
        )
        return ""
    if not _os.access(_proc_path, _os.R_OK):
        _orphan_logger.debug(
            "Ghost worker PID %d: /proc/cmdline not readable "
            "(permission denied — possible namespace isolation)", pid,
        )
        return ""
    
    def _read():
        with open(_proc_path, 'r') as f:
            return f.read().replace('\x00', ' ')
    
    try:
        return _retry_fs_op(_read, max_retries=3, base_delay=0.3,
                            label=f"read /proc/{pid}/cmdline")
    except OrphanCleanupError as exc:
        _orphan_logger.debug(
            "Ghost worker PID %d: cmdline read failed after retries: %s",
            pid, exc,
            exc_info=True,
        )
        return ""


def _detect_ghost_workers(db, logger):
    """Kill worker processes whose --job-id does not exist in generation_jobs.
    
    These are truly orphaned: the worker subprocess is alive but its job row
    was deleted from the DB (channel deletion cascade, manual cleanup, etc).
    Without this detector, they would run forever doing work that disappears.
    
    Expected error cases (per PID, non-blocking — each is skipped):
      - FileNotFoundError / OSError: /proc/<pid>/cmdline vanished (process died
        between pgrep scan and file open — normal race).
      - PermissionError: process belongs to a different container namespace.
      - ProcessLookupError: process already dead when sending signal.
      - ValueError: garbage PID from pgrep output (should never happen).
      - subprocess.TimeoutExpired: pgrep hung (process table contention).
    """
    import os as _os
    import re as _re
    import signal as _signal
    import subprocess as _subprocess
    import time as _time
    
    # ── External connection: pgrep with retry ────────────────
    for attempt in range(3):
        try:
            result = _subprocess.run(
                ["pgrep", "-f", "full_pipeline_worker.py"],
                capture_output=True, text=True, timeout=5,
            )
            break
        except _subprocess.TimeoutExpired as exc:
            logger.debug(
                "Ghost worker: pgrep timed out (attempt %d/3): %s",
                attempt + 1, exc,
                exc_info=True,
            )
            if attempt < 2:
                _time.sleep(0.5 * (2 ** attempt))
        except Exception as exc:
            logger.debug(
                "Ghost worker: pgrep failed (attempt %d/3): %s",
                attempt + 1, exc,
                exc_info=True,
            )
            if attempt < 2:
                _time.sleep(0.5 * (2 ** attempt))
    else:
        logger.debug("Ghost worker detection scan skipped: pgrep failed 3 times")
        return
    
    if result.returncode != 0 or not result.stdout.strip():
        return
    
    for pid_str in result.stdout.strip().split('\n'):
        pid_str = pid_str.strip()
        if not pid_str:
            continue
        try:
            pid = int(pid_str)
            # ── File operation: read /proc/cmdline with retry+validation ──
            cmdline = _read_cmdline_with_retry(pid)
            if not cmdline:
                continue
            
            match = _re.search(r'--job-id (\d+)', cmdline)
            if not match:
                continue
            job_id = int(match.group(1))
            
            # ── External connection: DB query (handled by db.get_job) ──
            try:
                job = db.get_job(job_id)
            except Exception as exc:
                logger.debug(
                    "Ghost worker PID %d: DB query for job %d failed: %s",
                    pid, job_id, exc,
                    exc_info=True,
                )
                continue
            
            if job is None:
                # Also check if it exists in the running set (reconnect_active_workers
                # may have already marked it failed but row still exists)
                logger.warning(
                    "GHOST WORKER DETECTED: PID %d (job %d) — "
                    "job row deleted from DB. Killing...", pid, job_id
                )
                # ── External operation: kill with SIGTERM → SIGKILL ──
                try:
                    _os.kill(pid, _signal.SIGTERM)
                    _time.sleep(2)
                    # Force kill if still alive
                    try:
                        _os.kill(pid, _signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # expected: process already exited
                except ProcessLookupError:
                    pass  # expected: process died between detection and kill
                except OSError as exc:
                    logger.debug(
                        "Ghost worker PID %d: kill failed: %s",
                        pid, exc,
                        exc_info=True,
                    )
        except (ValueError, ProcessLookupError, FileNotFoundError) as exc:
            logger.debug(
                "Ghost worker: per-PID error for PID %s: %s",
                pid_str, exc,
                exc_info=True,
            )
            # Non-blocking: skip this PID, continue with next
            continue
        except Exception as exc:
            logger.debug(
                "Ghost worker: unexpected error for PID %s: %s",
                pid_str, exc,
                exc_info=True,
            )
            continue


def _cleanup_orphaned_temp_files(db, orphaned_jobs: list, orphaned_videos: list, logger):
    """Delete temporary files belonging to orphaned jobs and videos from disk.
    
    For each orphaned job/video, deletes:
      - Scene assets (video clips, images, AI-generated scenes)
      - MP3 narration and CTA audio files
      - Timestamps JSON and subtitles SRT files
      - Local MP4 video file
    
    Preserves:
      - Thumbnails (panel display)
      - channel configuration files
    
    Each file deletion is validated (existence + write permission) before
    attempting, retried with exponential backoff (max 3 attempts), and
    logged at DEBUG with full stack trace on failure.
    
    Expected error cases (per file, non-blocking):
      - FileNotFoundError: file already deleted by another cleanup job.
      - PermissionError: directory ownership changed, readonly filesystem.
      - OSError: stale NFS handle, disk error, filesystem remounted.
    
    Non-blocking: a single file deletion failure logs the error and moves
    to the next file.  No exception propagates to the orphan detection loop.
    
    Args:
        db: Database connection.
        orphaned_jobs: List of dicts with job_id, video_id, channel_slug.
        orphaned_videos: List of dicts with video_id, channel_slug.
        logger: Logger instance.
    
    Returns:
        dict: {"files_deleted": int, "bytes_freed": int, "errors": list}
    """
    import os as _os
    import json as _json
    from pathlib import Path
    
    result = {"files_deleted": 0, "bytes_freed": 0, "errors": []}
    
    # Collect all orphaned video IDs (from both jobs and standalone videos)
    video_ids_to_clean = set()
    for job in orphaned_jobs:
        vid = job.get("video_id")
        if vid:
            video_ids_to_clean.add(vid)
    for vid_info in orphaned_videos:
        vid = vid_info.get("video_id")
        if vid:
            video_ids_to_clean.add(vid)
    
    if not video_ids_to_clean:
        logger.debug("Orphan temp file cleanup: no video IDs to clean")
        return result
    
    logger.info(
        "Orphan temp file cleanup: scanning %d orphaned video(s) for stale files",
        len(video_ids_to_clean),
    )
    
    for video_id in video_ids_to_clean:
        try:
            video = db.get_video(video_id)
            if not video:
                logger.debug("Orphan temp cleanup: video %d not found in DB (already pruned)", video_id)
                continue
            
            # ── 1. Delete local MP4 video file ──────────────
            vp = video.get("video_path", "")
            if vp:
                result = _safe_delete_file(vp, logger, result, "MP4")
            
            # ── 2. Delete main narration MP3 ────────────────
            audio_path = video.get("audio_path", "")
            if audio_path:
                result = _safe_delete_file(audio_path, logger, result, "narration MP3")
            
            # ── 3. Delete CTA audio + derived files ─────────
            cp_raw = video.get("checkpoint_data", "{}")
            try:
                cp = _json.loads(cp_raw) if isinstance(cp_raw, str) else cp_raw
                cta_path = cp.get("tts", {}).get("cta_audio_path", "")
                if cta_path:
                    result = _delete_audio_group(cta_path, logger, result, "CTA")
            except (_json.JSONDecodeError, TypeError) as exc:
                logger.debug("Orphan temp cleanup: bad checkpoint_data for video %d: %s", video_id, exc)
            
            # ── 4. Delete scene asset files ─────────────────
            try:
                scenes = db.get_scenes(video_id)
                for scene in scenes:
                    image_path = scene.get("image_path", "")
                    if not image_path:
                        continue
                    # Extract actual file path(s) from image_path column
                    paths = _extract_paths_from_image_path(image_path)
                    for fp in paths:
                        result = _safe_delete_file(fp, logger, result, "scene asset")
                        # Also delete AI metadata sidecar
                        p = Path(fp)
                        if p.suffix.lower() in (".jpg", ".jpeg", ".png"):
                            json_sidecar = p.with_suffix(".pollo.json")
                            result = _safe_delete_file(str(json_sidecar), logger, result, "AI metadata")
            except Exception as exc:
                logger.debug(
                    "Orphan temp cleanup: could not query scenes for video %d: %s",
                    video_id, exc,
                    exc_info=True,
                )
            
        except Exception as exc:
            logger.debug(
                "Orphan temp cleanup: error for video %d: %s",
                video_id, exc,
                exc_info=True,
            )
            result["errors"].append({
                "video_id": video_id,
                "error": str(exc),
            })
            # Non-blocking: continue with next video
    
    if result["files_deleted"] > 0:
        logger.info(
            "Orphan temp file cleanup: deleted %d file(s), freed %.1f MB",
            result["files_deleted"],
            result["bytes_freed"] / (1024 * 1024),
        )
    if result["errors"]:
        logger.warning(
            "Orphan temp file cleanup: %d error(s) during deletion",
            len(result["errors"]),
        )
    
    return result


def _safe_delete_file(file_path: str, logger, result: dict, label: str) -> dict:
    """Delete a single file with pre-validation, retry, and non-blocking error.
    
    Expected error cases:
      - FileNotFoundError: already deleted (normal — no action).
      - PermissionError: no write permission on file or parent directory.
      - OSError: disk error, stale NFS handle.
    
    Returns updated result dict.
    """
    import os as _os
    
    if not file_path or not isinstance(file_path, str):
        return result
    
    # ── Pre-validation: existence ──
    if not _os.path.exists(file_path):
        logger.debug("Orphan cleanup: %s not found (already deleted): %s", label, file_path)
        return result
    
    # ── Pre-validation: write permission ──
    # For deletion we need write permission on the parent directory, not the file.
    # Check both as a safety net.
    parent_dir = _os.path.dirname(file_path)
    if parent_dir and _os.path.exists(parent_dir) and not _os.access(parent_dir, _os.W_OK):
        logger.warning(
            "Orphan cleanup: cannot delete %s — parent dir %s is not writable: %s",
            label, parent_dir, file_path,
        )
        result["errors"].append({
            "file": file_path,
            "error": f"Parent directory not writable: {parent_dir}",
        })
        return result
    
    def _do_delete():
        size = _os.path.getsize(file_path) if _os.path.isfile(file_path) else 0
        _os.remove(file_path)
        return size
    
    try:
        size = _retry_fs_op(_do_delete, max_retries=3, base_delay=0.5,
                            label=f"delete {label}: {file_path}")
        logger.debug("Orphan cleanup: deleted %s: %s (%.1f KB)", label, file_path, size / 1024)
        result["files_deleted"] += 1
        result["bytes_freed"] += size
    except OrphanCleanupError as exc:
        logger.debug(
            "Orphan cleanup: could not delete %s %s after retries: %s",
            label, file_path, exc,
            exc_info=True,
        )
        result["errors"].append({
            "file": file_path,
            "error": str(exc),
        })
    except Exception as exc:
        logger.debug(
            "Orphan cleanup: unexpected error deleting %s %s: %s",
            label, file_path, exc,
            exc_info=True,
        )
        result["errors"].append({
            "file": file_path,
            "error": str(exc),
        })
    
    return result


def _delete_audio_group(audio_path: str, logger, result: dict, label: str) -> dict:
    """Delete an audio file and its derived timestamps JSON + subtitles SRT.
    
    Returns updated result dict.
    """
    from pathlib import Path
    ap = Path(audio_path)
    result = _safe_delete_file(str(ap), logger, result, f"{label} MP3")
    
    stem_dir = ap.parent
    stem = ap.stem
    for suffix in ["_timestamps.json", "_subtitles.srt"]:
        derived = stem_dir / f"{stem}{suffix}"
        result = _safe_delete_file(str(derived), logger, result, f"{label} {suffix.lstrip('_')}")
    return result


def _extract_paths_from_image_path(image_path_value) -> list:
    """Extract actual file paths from image_path, handling both formats.
    
    Format A (newer): plain string like 'output/video_clips/pexels_abc123.mp4'
    Format B (legacy): dict repr like
        {'path': PosixPath('output/video_clips/pexels_video_27239437.mp4'), ...}
    """
    import re as _re
    if not image_path_value:
        return []
    
    s = str(image_path_value).strip()
    
    # Plain path string — already normalized
    if not s.startswith("{"):
        return [s]
    
    # Legacy dict repr — try to extract path
    match = _re.search(r"PosixPath\('([^']+)'\)", s)
    if match:
        return [match.group(1)]
    
    match = _re.search(r"'path'\s*:\s*'([^']+)'", s)
    if match:
        return [match.group(1)]
    
    return []


def _detect_and_clean_orphans_sync():
    """Synchronous orphan detection logic (runs in thread pool).
    
    Detects orphaned jobs, ghost workers, stuck insights, and stale temp files.
    Also prunes old cancelled/skipped planned slots.
    
    If accumulated failures exceed a threshold, generates a pipeline alert
    via the lifecycle monitor for operator visibility.
    """
    import logging
    logger = logging.getLogger("autotube.orphans")
    accumulated_errors = []
    
    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()
        result = db.cleanup_orphaned_jobs(timeout_minutes=ORPHAN_TIMEOUT_MINUTES)
        
        # Collect any per-item errors from the DB-level cleanup
        if result.get("errors"):
            accumulated_errors.extend(result["errors"])
        
        if result["jobs_failed"] == 0 and result["videos_reset"] == 0:
            logger.debug("Orphan check: all clear")
        
        # ── Ghost worker detection ──
        # Detect worker processes whose --job-id no longer exists in the DB.
        # These are truly orphaned: the process is alive but its DB row was
        # deleted (e.g., channel deletion cascade, manual cleanup).
        _detect_ghost_workers(db, logger)
        
        # ── Stuck insight cleanup ──
        # channel_insights rows stuck in 'processing' (thread hang, server restart)
        # cause the frontend InsightsTab to show an infinite loading screen.
        _cleanup_orphaned_insights(db, logger)
        
        # ── Orphaned temp file cleanup ──
        # After marking jobs/videos as orphaned in the DB, delete their
        # temporary files from disk to free storage space.  This is
        # non-blocking — file deletion failures are logged and skipped.
        orphaned_jobs = result.get("details", [])
        orphaned_videos = [
            d for d in orphaned_jobs
            if d.get("type") in ("orphan_video",)
        ]
        temp_cleanup_result = _cleanup_orphaned_temp_files(
            db, orphaned_jobs, orphaned_videos, logger,
        )
        if temp_cleanup_result.get("errors"):
            accumulated_errors.extend(temp_cleanup_result["errors"])
        
        # Prune old cancelled/skipped slots (older than yesterday)
        prune_result = db.prune_old_slots()
        if prune_result.get("planned_slots_deleted") or prune_result.get("shorts_planned_slots_deleted"):
            logger.info(
                "Slot prune: %d planned + %d shorts deleted",
                prune_result["planned_slots_deleted"],
                prune_result["shorts_planned_slots_deleted"],
            )
        
        # ── Draft cleanup ─────────────────────────────────
        # Drafts accumulate when planned slots are created but
        # generation never completes. Prune old drafts and cap
        # per-channel maximum to prevent scheduler pollution.
        try:
            draft_deleted = db.cleanup_drafts(max_age_hours=72, max_per_channel=10)
            if draft_deleted:
                logger.info("Draft cleanup: %d stale drafts deleted", draft_deleted)
        except Exception as e:
            logger.warning("Draft cleanup skipped: %s", e)

        # ── Awaiting-script zombie cleanup (v24) ──────────
        # Videos stuck in 'awaiting_script' have been abandoned by the
        # planning system — no script was ever generated for them.
        # These accumulate when replans create slots that never dispatch.
        # Clean up any older than 48h to prevent DB bloat.
        try:
            with db._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM videos WHERE status = 'awaiting_script' "
                    "AND created_at < datetime('now', '-48 hours')"
                )
                deleted_zombies = cursor.rowcount
                conn.commit()
            if deleted_zombies:
                logger.info(
                    "Awaiting-script cleanup: %d zombie videos deleted (stuck >48h)",
                    deleted_zombies,
                )
        except Exception as e:
            logger.debug("Awaiting-script cleanup skipped: %s", e)

        # ── Glass Box: recover orphaned videos with complete .mp4 ──
        # Final safety net — rescues videos that were fully generated but
        # abandoned due to retry exhaustion, server restarts, or transient failures.
        # Runs as part of the orphan cleanup cycle to avoid adding more overhead.
        try:
            from api.services.glass_box import glass_box_recover_orphaned_videos
            result = glass_box_recover_orphaned_videos(db=db)
            if result.get("recovered", 0) > 0:
                logger.info(
                    "Glass Box: %d videos rescued from error → awaiting_upload "
                    "(skipped=%d, errors=%d)",
                    result["recovered"], result.get("skipped", 0), result.get("errors", 0),
                )
        except Exception as gb_exc:
            logger.debug("Glass Box recovery skipped: %s", gb_exc)

        # ── Alert generation on accumulated failures ─────────
        # If multiple errors accumulated across phases, raise a
        # pipeline alert so operators can investigate.
        ALERT_THRESHOLD = 3  # generate alert if ≥3 errors accumulated
        if len(accumulated_errors) >= ALERT_THRESHOLD:
            try:
                from api.services.lifecycle_monitor import create_alert
                error_summary = "\n".join(
                    f"- {e.get('file', e.get('error', str(e)))}"
                    for e in accumulated_errors[:10]  # cap at 10 entries
                )
                create_alert(
                    db,
                    entity_type="system",
                    alert_type="orphan",
                    severity="warning",
                    title=f"Orphan cleanup: {len(accumulated_errors)} errors accumulated",
                    message=f"Errors during orphan detection cycle:\n{error_summary}",
                    metadata={
                        "error_count": len(accumulated_errors),
                        "errors": accumulated_errors[:20],
                        "jobs_failed": result.get("jobs_failed", 0),
                        "videos_reset": result.get("videos_reset", 0),
                        "temp_files_deleted": temp_cleanup_result.get("files_deleted", 0),
                        "temp_bytes_freed": temp_cleanup_result.get("bytes_freed", 0),
                    },
                )
                logger.warning(
                    "Orphan cleanup alert generated: %d errors accumulated",
                    len(accumulated_errors),
                )
            except Exception as alert_exc:
                logger.debug(
                    "Orphan cleanup: failed to create alert: %s",
                    alert_exc,
                    exc_info=True,
                )
    except Exception as exc:
        logger.error("Orphan detection failed: %s", exc)
        logger.debug("Orphan detection traceback:", exc_info=True)


async def _process_lifecycle_actions():
    """Process due video lifecycle promotion actions for all active channels."""
    import logging
    logger = logging.getLogger("autotube.lifecycle")
    
    try:
        from config.settings import LIFECYCLE_ENABLED
        if not LIFECYCLE_ENABLED:
            return
        
        from database.db_extended import ExtendedDatabase
        from pipeline.video_lifecycle import VideoLifecycleManager
        
        db = ExtendedDatabase()
        channels = db.get_channels(active_only=True)
        
        # ── Pre-count: how many pending actions exist across all channels? ──
        due_counts: dict = {}
        try:
            all_due = db.get_due_lifecycle_actions()
            total_pending = len(all_due)
            # Count go_public actions specifically
            go_public_pending = sum(1 for a in all_due if a.get("action_type") == "go_public")
            for action in all_due:
                cid = action.get("channel_id")
                if cid is not None:
                    due_counts[cid] = due_counts.get(cid, 0) + 1
        except Exception:
            total_pending, go_public_pending = 0, 0
        
        grand_total = {"processed": 0, "succeeded": 0, "failed": 0}
        
        from config.settings import (
            LIFECYCLE_SUBPROCESS_ENABLED, LIFECYCLE_ACTION_TIMEOUT_SEC,
        )

        for ch in channels:
            slug = ch.get("slug")
            if not slug:
                continue
            # Avoid launching a subprocess when this channel has no due
            # actions. If the pre-count failed, process all (fail-open).
            if due_counts and ch.get("id") not in due_counts:
                continue
            try:
                if LIFECYCLE_SUBPROCESS_ENABLED:
                    # Aislamiento duro: si Playwright/Chromium se cuelga, se
                    # mata el grupo de procesos y el scheduler sigue vivo.
                    result = await asyncio.to_thread(
                        _run_lifecycle_subprocess, slug,
                        LIFECYCLE_ACTION_TIMEOUT_SEC,
                    )
                else:
                    mgr = VideoLifecycleManager(slug)
                    # sync Playwright inside an async function raises
                    # "Playwright Sync API inside the asyncio loop" (action #307).
                    # Run it in the dedicated thread; never on the event loop.
                    loop = asyncio.get_running_loop()
                    result = await loop.run_in_executor(
                        _get_lifecycle_executor(), mgr.process_due_actions,
                    )
                grand_total["processed"] += result.get("processed", 0)
                grand_total["succeeded"] += result.get("succeeded", 0)
                grand_total["failed"] += result.get("failed", 0)
            except Exception as exc:
                logger.warning("Lifecycle [%s] error: %s", slug, exc)
        
        # ── Heartbeat summary every cycle ──
        if grand_total["processed"] > 0:
            logger.info(
                "🔄 Lifecycle checker: %d acciones procesadas (%d ok, %d fallos) "
                "| %d pendientes totales (go_public=%d)",
                grand_total["processed"], grand_total["succeeded"], grand_total["failed"],
                total_pending, go_public_pending,
            )
        elif total_pending > 0:
            logger.debug(
                "🔄 Lifecycle checker: 0 vencidas ahora | %d pendientes futuras (go_public=%d)",
                total_pending, go_public_pending,
            )
        else:
            # Only log once every ~30 min to avoid noise
            import time as _t
            if not hasattr(_process_lifecycle_actions, "_last_empty_log") or \
               _t.time() - _process_lifecycle_actions._last_empty_log > 1800:
                logger.debug("🔄 Lifecycle checker: sin acciones pendientes")
                _process_lifecycle_actions._last_empty_log = _t.time()
    except Exception as exc:
        logger.error("Lifecycle processor error: %s", exc)


import time as _time_module

# ── Coordinador de recolección de stats (single-flight) ──────────
# Sustituye al watchdog por duración total (_STATS_COLLECTION_TIMEOUT=900,
# origen del falso "Timed out after 901s" de oct 2026): una recolección deep
# legítima tarda 30-40 min. El coordinador garantiza single-flight, publica
# progreso persistido (heartbeat/fase/canal) y expone deadlines que el
# recolector comprueba SOLO entre operaciones seguras. Nunca marca error un
# run cuyo hilo sigue vivo: `stalled` es diagnóstico, no terminal.
from api.services.stats_collection_service import (
    STATS_CHANNEL_MAX_DURATION_S,
    STATS_RUN_MAX_DURATION_S,
    STATS_STALL_THRESHOLD_S,
    get_stats_coordinator,
)

_stats_coordinator = get_stats_coordinator()


def _emit_stats_coverage_alert(db, channel: dict, status: str, reason: str = ""):
    """Emit a deduplicated system alert when a channel lacks Analytics coverage.

    v50: canales sin token/scope o con fallo técnico NO se reportan como ceros;
    generan una alerta accionable (stats_requires_authorization /
    stats_collection_failed) visible en Monitor/Alert Center.

    entity_id = channel id (estable, no NULL) — el dedup de pipeline_alerts por
    (entity_type, entity_id, alert_type) evita duplicados entre recolecciones.
    """
    try:
        from api.services.lifecycle_monitor import emit_alert
        if status == "failed":
            emit_alert(
                db, entity_type="system", entity_id=channel["id"],
                channel_id=channel["id"], alert_type="stats_collection_failed",
                severity="warning",
                title=f"Recolección de stats falló: {channel.get('name', channel.get('slug', '?'))}",
                message=reason or "Error técnico durante la recolección manual de stats.",
                metadata={"channel_slug": channel.get("slug"), "status": status},
            )
        else:
            emit_alert(
                db, entity_type="system", entity_id=channel["id"],
                channel_id=channel["id"], alert_type="stats_requires_authorization",
                severity="warning",
                title=f"Stats sin Analytics: {channel.get('name', channel.get('slug', '?'))}",
                message=(
                    "Impresiones, CTR y retención requieren YouTube Analytics con "
                    "OAuth (scope yt-analytics.readonly). "
                    + (reason or "Autoriza el canal y re-recolecta desde el dashboard.")
                ),
                metadata={"channel_slug": channel.get("slug"), "status": status},
            )
    except Exception as exc:
        logger.warning("Could not emit stats coverage alert: %s", exc)


def _emit_reach_api_alert(db, channel: dict, hint: str = ""):
    """Alerta accionable cuando el YouTube Reporting API está deshabilitado.

    El embudo de alcance (impresiones/CTR) depende del Reporting API del
    proyecto GCP. Si está deshabilitado, los campos nuevos quedan a cero y NO
    debe parecer un cero real: se emite una alerta deduplicada por canal con el
    enlace de activación.
    """
    try:
        from api.services.lifecycle_monitor import emit_alert
        emit_alert(
            db, entity_type="system", entity_id=channel["id"],
            channel_id=channel["id"], alert_type="reach_reporting_api_disabled",
            severity="warning",
            title=f"Reporting API deshabilitada: {channel.get('name', channel.get('slug', '?'))}",
            message=(
                "Impresiones de miniatura y CTR (embudo de alcance) requieren el "
                "YouTube Reporting API habilitado en el proyecto GCP del canal. "
                + (hint or "Actívala y vuelve a recolectar stats.")
            ),
            metadata={"channel_slug": channel.get("slug"), "hint": hint},
        )
    except Exception as exc:
        logger.warning("Could not emit reach API alert: %s", exc)


def _collect_studio_stats_phase(db, channels, coord, run_id=None):
    """Fase YouTube Studio (horas YPP reales + suscriptores) — fail-open, 0 cuota.

    No consume cuota de Data/Analytics API: usa el perfil de navegador de la
    cuenta Google del canal (Playwright) o delega al agente egress si el canal
    es gestionado. Cualquier fallo (timeout, sin perfil, texto no reconocido)
    se registra como ``available=false`` y NO aborta la recolección de stats.
    """
    import logging
    logger = logging.getLogger("autotube.stats")
    summary = {"channels": {}, "ok": 0, "failed": 0, "skipped": 0}
    try:
        from pipeline import yt_studio_stats as yss
    except Exception as exc:  # noqa: BLE001
        logger.warning("Studio stats phase skipped (import): %s", exc)
        return {"error": f"import: {exc}"}

    try:
        timeout_s = yss.default_timeout_s()
    except Exception:  # noqa: BLE001
        timeout_s = 30.0

    for ch in channels:
        slug = ch.get("slug")
        try:
            if coord.run_deadline_exceeded():
                summary["skipped"] += 1
                summary["deadline_hit"] = True
                break
            coord.heartbeat(phase="studio", channel_slug=slug)
            res = yss.collect_channel_studio_stats(
                db, channel_id=ch.get("id"), slug=slug, channel=ch,
                timeout_s=timeout_s,
            )
            summary["channels"][slug] = {
                k: res.get(k)
                for k in ("available", "hours", "subscribers", "checked_at",
                          "reason", "source", "stale")
            }
            if res.get("available"):
                summary["ok"] += 1
            else:
                summary["failed"] += 1
        except Exception as exc:  # noqa: BLE001 — fail-open
            summary["failed"] += 1
            summary["channels"][slug] = {
                "available": False, "source": "studio",
                "reason": f"error: {str(exc)[:160]}",
            }
            logger.warning("Studio stats failed for %s: %s", slug, exc)
    return summary


def _collect_youtube_stats(deep: bool = False, force: bool = False, use_data_api: bool = True,
                           run_id: str = None, only_channel_id: int = None):
    """Collect YouTube stats for all active channels (o uno solo).

    SYNC function on purpose: it performs blocking I/O (YouTube Data API,
    Analytics API, yt-dlp scraping). Se ejecuta en un hilo daemon lanzado por
    el endpoint, fuera del event loop, así la API sigue respondiendo mientras
    se recolecta. Si fuera `async def`, las llamadas bloqueantes congelarían
    toda la API durante el run.

    Args:
        deep: If True, also collects CTR, traffic sources, demographics,
              and retention % per video (extra API quota cost).
        force: If True, force Data API usage even if the channel's project
               quota is exhausted (instead of auto-switching to scrape mode).
        use_data_api: Global override. True (default): each channel decides by
              its OWN project breaker (Fase cuota ago 2026). False: everything
              runs in scrape-only mode (legacy callers).
        run_id: run reservado previamente vía `_stats_coordinator.try_acquire()`.
              Obligatorio: sin run propio la función no arranca (single-flight).
        only_channel_id: si se indica, recolecta SOLO ese canal (endpoint por canal).

    Ciclo de vida (oct 2026): el single-flight y el progreso los gestiona
    `_stats_coordinator`. NO hay watchdog por duración total — un run deep
    legítimo tarda 30-40 min. Los deadlines (run/canal) solo se comprueban
    ENTRE operaciones seguras: abortan ordenadamente conservando lo
    recolectado, jamás matan el hilo.

    Fase cuota (ago 2026): la decisión de usar Data API es POR CANAL. Cada
    canal consulta el breaker de su proyecto GCP (is_quota_exhausted_for_channel),
    así un proyecto agotado (ej. tracatrack) no arrastra a los canales de la
    otra cuenta (burrianacasa2026) a modo scraping.
    """
    import logging
    logger = logging.getLogger("autotube.stats")
    coord = _stats_coordinator

    # Single-flight: sin run reservado no se arranca nunca (un legado sin
    # acquire sería un duplicado en potencia).
    if not run_id or coord.current_run_id() != run_id:
        logger.warning("stats run skipped: run_id ausente o sustituido (%s)", run_id)
        return

    deadline_hit = False
    try:
        from database.db_extended import ExtendedDatabase
        from pipeline.youtube_stats import YouTubeStatsFetcher
        from pipeline.monetization import calc_video_revenue, calc_channel_revenue_total

        db = ExtendedDatabase()
        channels = db.get_channels(active_only=True)
        if only_channel_id is not None:
            channels = [ch for ch in channels if ch["id"] == only_channel_id]
        coord.heartbeat(phase="starting", completed=0, total=len(channels))
        any_scrape_mode = False

        for ch in channels:
            # ── Deadline de run: se comprueba ENTRE canales (operación segura).
            # Aborta ordenadamente: los canales ya recolectados quedan intactos.
            if coord.run_deadline_exceeded():
                logger.warning(
                    "stats run %s: superado STATS_RUN_MAX_DURATION_S (%ss) — "
                    "abort ordenado tras %s canal(es)",
                    run_id, STATS_RUN_MAX_DURATION_S,
                    coord.snapshot().get("completed_channels"),
                )
                deadline_hit = True
                break

            slug = ch["slug"]
            channel_started = _time_module.time()
            from datetime import datetime as _dt_utc
            channel_started_str = _dt_utc.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            coord.heartbeat(
                phase="channel", channel_slug=slug,
                channel_deadline_at=channel_started + STATS_CHANNEL_MAX_DURATION_S,
            )
            # ── Per-channel Data API decision ──
            # Cada canal decide según el breaker de SU proyecto GCP. force=True
            # salta el breaker (uso manual del Data API a pesar de la alerta).
            channel_use_data_api = use_data_api and (
                force or not db.is_quota_exhausted_for_channel(slug)
            )
            # Un canal gestionado NO tiene token local: su autorización vive en
            # el gateway. Comprobar solo el pickle local lo dejaba bloqueado en
            # "requires_authorization" antes de llegar a la delegación.
            managed = False
            try:
                from api.services.egress_client import is_egress_managed
                managed = bool(is_egress_managed(slug))
            except Exception:
                # Fail-closed: si no se puede evaluar la política, se trata como
                # gestionado y se intenta el camino del gateway (nunca local).
                managed = True
            if managed:
                remote_auth = False
                remote_error = ""
                try:
                    from api.services.egress_client import get_egress_client
                    _client = get_egress_client(slug)
                    if _client is None:
                        remote_error = "gateway no configurado"
                    else:
                        remote_auth = bool((_client.auth_status() or {}).get("authenticated"))
                except Exception as exc:  # noqa: BLE001
                    remote_error = str(exc)[:200]
                if not remote_auth:
                    reason = remote_error or "gateway sin token OAuth"
                    ch_status = "requires_authorization"
                    coord.record_channel({
                        "slug": slug, "ok": False, "skipped": True,
                        "status": ch_status, "reason": reason,
                        "managed": True,
                    })
                    try:
                        db.record_stats_collection_run(
                            ch["id"], ch_status, deep=deep,
                            use_data_api=channel_use_data_api,
                            result={"reason": reason, "managed": True},
                            started_at=channel_started_str,
                        )
                    except Exception:
                        pass
                    _emit_stats_coverage_alert(db, ch, ch_status,
                                               reason=f"Gateway sin OAuth: {reason}")
                    continue
            else:
                token_path = TOKENS_DIR / f"{slug}.pickle"
                if channel_use_data_api and not token_path.exists():
                    # v50: sin token no hay Analytics API → el canal queda marcado
                    # como "requiere autorización" (nunca ceros falsos) y se crea
                    # una alerta accionable. Se registra también en el ledger.
                    ch_status = "requires_authorization"
                    coord.record_channel({
                        "slug": slug, "ok": False, "skipped": True,
                        "status": ch_status,
                        "reason": "no token",
                    })
                    try:
                        db.record_stats_collection_run(
                            ch["id"], ch_status, deep=deep,
                            use_data_api=channel_use_data_api,
                            result={"reason": "no token"},
                            started_at=channel_started_str,
                        )
                    except Exception:
                        pass
                    _emit_stats_coverage_alert(db, ch, ch_status, reason="No hay token OAuth en tokens/%s.pickle" % slug)
                    continue

            try:
                fetcher = YouTubeStatsFetcher(slug)
                # Deadline de canal (fase 2 anti-cuelgues): acota el canal de
                # forma cooperativa (entre etapas/lotes) + transporte HTTP con
                # timeout por petición. `progress` publica el heartbeat por etapa.
                channel_deadline = channel_started + STATS_CHANNEL_MAX_DURATION_S

                def _progress(stage: str, _slug: str = slug):
                    coord.heartbeat(phase=f"channel:{_slug}:{stage}")

                result = fetcher.collect_and_store(
                    db, deep=deep, use_data_api=channel_use_data_api,
                    deadline=channel_deadline, progress=_progress,
                )
                if result.get("scrape_mode"):
                    any_scrape_mode = True
                logger.info(
                    "Stats collected for %s: %s videos, %s shorts, %s analytics, channel=%s",
                    slug,
                    result.get("videos_updated", 0),
                    result.get("shorts_updated", 0),
                    result.get("analytics_updated", 0),
                    result.get("channel_updated", False),
                )
                # ── v50: clasificar cobertura real del canal (nunca ceros) ──
                # collected    → Analytics completo almacenado
                # public_only  → sin Analytics (scrape/modo cuota), solo públicos
                # requires_authorization → falta token o scope yt-analytics.readonly
                # quota_limited → Analytics no disponible por cuota agotada
                # failed       → error técnico
                has_err = bool(result.get("error"))
                analytics_ok = result.get("analytics_available", False)
                any_analytics_stored = (
                    result.get("analytics_updated", 0) > 0
                    or result.get("retention_stored", 0) > 0
                    or result.get("impressions_stored", 0) > 0
                )
                if has_err:
                    ch_status = "failed"
                elif not analytics_ok and not result.get("authenticated", False):
                    ch_status = "requires_authorization"
                elif not analytics_ok:
                    ch_status = "public_only"
                elif any_analytics_stored:
                    ch_status = "collected"
                else:
                    ch_status = "public_only"
                try:
                    db.record_stats_collection_run(
                        ch["id"], ch_status, deep=deep,
                        use_data_api=channel_use_data_api, result=result,
                        started_at=channel_started_str,
                    )
                except Exception:
                    pass
                if ch_status in ("requires_authorization", "failed"):
                    _emit_stats_coverage_alert(db, ch, ch_status, reason=result.get("error"))
                _reach = result.get("reach") or {}
                if isinstance(_reach, dict) and _reach.get("api_disabled"):
                    _emit_reach_api_alert(
                        db, ch, _reach.get("disabled_hint") or ""
                    )
                coord.record_channel({
                    "slug": slug,
                    "ok": "error" not in result,
                    "status": ch_status,
                    "videos_updated": result.get("videos_updated", 0),
                    "shorts_updated": result.get("shorts_updated", 0),
                    "analytics_updated": result.get("analytics_updated", 0),
                    "channel_updated": result.get("channel_updated", False),
                    "quota_exhausted": result.get("quota_exhausted", False),
                    "analytics_fallback_videos": result.get("analytics_fallback_videos", 0),
                    "scrape_mode": result.get("scrape_mode", False),
                    "scrape_fallback_videos": result.get("scrape_fallback_videos", 0),
                    "scrape_fallback_shorts": result.get("scrape_fallback_shorts", 0),
                    "channel_scraped": result.get("channel_scraped", False),
                    "deep": deep,
                    "impressions_stored": result.get("impressions_stored", 0),
                    "ctr_stored": result.get("ctr_stored", 0),
                    "retention_curves_stored": result.get("retention_curves_stored", 0),
                    "traffic_stored": result.get("traffic_stored", 0),
                    "retention_stored": result.get("retention_stored", 0),
                    "demographics_stored": result.get("demographics_stored", 0),
                    # Embudo de alcance (Reporting API): estado explícito por canal.
                    "reach": result.get("reach"),
                    "error": result.get("error"),
                    # Diagnóstico de ritmo (fase 2: deadline acota el canal de verdad)
                    "duration_s": round(_time_module.time() - channel_started, 1),
                    "over_channel_deadline": bool(
                        result.get("deadline_exceeded")
                        or (_time_module.time() - channel_started > STATS_CHANNEL_MAX_DURATION_S)
                    ),
                    # Un canal puede terminar con datos reales pero truncados
                    # por deadline: NO es un fallo, pero tampoco cobertura
                    # completa. El resultado global debe ser `partial`.
                    "partial": bool(result.get("deadline_exceeded")),
                    "deadline_stage": result.get("deadline_stage"),
                    "daily_watchtime_latest_date": result.get("daily_watchtime_latest_date"),
                })

                # Calculate and store estimated revenue for this channel
                if ch.get("cpm_min") and ch.get("cpm_max"):
                    coord.heartbeat(phase="revenue", channel_slug=slug)
                    cpm_min = ch["cpm_min"]
                    cpm_max = ch["cpm_max"]

                    # Per-video revenue
                    videos = db.get_videos(channel_id=ch["id"], limit=200)
                    for v in videos:
                        if v.get("yt_video_id"):
                            latest_stats = db.get_video_stats_history(v["id"], days=7)
                            if latest_stats:
                                views = latest_stats[-1].get("views", 0) or 0
                                rev_min, rev_max = calc_video_revenue(views, cpm_min, cpm_max)
                                # Update the latest stats entry with revenue
                                import sqlite3
                                with db._connect() as conn:
                                    conn.execute(
                                        """UPDATE video_stats_history
                                           SET estimated_revenue_min = ?, estimated_revenue_max = ?
                                           WHERE id = ?""",
                                        (rev_min, rev_max, latest_stats[-1]["id"]),
                                    )
                                    conn.commit()

                    # Channel-level revenue snapshot
                    revenue = calc_channel_revenue_total(db, ch["id"])
                    import sqlite3
                    with db._connect() as conn:
                        conn.execute(
                            """UPDATE channel_stats_history
                               SET estimated_revenue_min = ?, estimated_revenue_max = ?
                               WHERE id = (
                                   SELECT MAX(id) FROM channel_stats_history WHERE channel_id = ?
                               )""",
                            (round(revenue.get("total_min", 0), 2),
                             round(revenue.get("total_max", 0), 2),
                             ch["id"]),
                        )
                        conn.commit()
                    logger.info(
                        "Revenue calculated for %s: $%.2f — $%.2f",
                        slug,
                        revenue.get("total_min", 0),
                        revenue.get("total_max", 0),
                    )

                # Check for newly achieved milestones
                try:
                    coord.heartbeat(phase="milestones", channel_slug=slug)
                    from pipeline.milestones import check_and_record_milestones
                    new_milestones = check_and_record_milestones(db, ch["id"])
                    if new_milestones > 0:
                        logger.info(
                            "Milestones: %d new achieved for %s",
                            new_milestones, slug,
                        )
                except Exception as me:
                    logger.warning("Milestone check failed for %s: %s", slug, me)

            except Exception as exc:
                logger.error("Stats collection failed for %s: %s", slug, exc)
                try:
                    db.record_stats_collection_run(
                        ch["id"], "failed", deep=deep,
                        use_data_api=channel_use_data_api,
                        result={"error": str(exc)},
                        started_at=channel_started_str,
                    )
                except Exception:
                    pass
                _emit_stats_coverage_alert(db, ch, "failed", reason=str(exc))
                coord.record_channel({
                    "slug": slug, "ok": False, "status": "failed", "error": str(exc),
                })

        # ── Fase YouTube Studio (horas YPP + suscriptores, fail-open, 0 cuota) ──
        studio_summary = None
        try:
            coord.heartbeat(phase="studio", channel_slug=None)
            studio_summary = _collect_studio_stats_phase(db, channels, coord, run_id)
        except Exception as exc:  # noqa: BLE001 — nunca bloquea la recolección
            logger.warning("Studio stats phase failed (fail-open): %s", exc)
            studio_summary = {"error": str(exc)[:200]}

        # ── v50: resultado global con semántica real ──
        # success = todos los canales con Analytics completo.
        # partial  = algunos canales requieren autorización / solo públicos.
        # error    = al menos un fallo técnico (el estado top-level se mantiene
        #            'success' solo cuando no hubo fallos, para no romper la UI;
        #            el campo `result` expresa la cobertura real).
        chans = coord.snapshot().get("channels", [])
        any_failed = any(c.get("status") == "failed" for c in chans)
        any_missing = any(
            c.get("status") in ("requires_authorization", "public_only", "quota_limited")
            for c in chans
        )
        # Deadline POR CANAL: el hilo termina sin excepción, pero el canal se
        # truncó. Debe reflejarse como cobertura parcial, nunca como éxito.
        any_over_deadline = any(
            bool(c.get("over_channel_deadline") or c.get("partial")) for c in chans
        )
        if any_failed:
            global_result = "error"
        elif any_missing or deadline_hit or any_over_deadline:
            global_result = "partial"
        else:
            global_result = "success"
        failed_slugs = [c.get("slug") for c in chans if c.get("status") == "failed"]
        final_error = (
            ("%d canal(es) fallaron: %s" % (len(failed_slugs), ", ".join(failed_slugs)))
            if failed_slugs else None
        )

        # ── Embudo de alcance (Reporting API): estado agregado ──
        # Distingue "API deshabilitada" de "informes aún no publicados (~48 h)" y
        # de "recolectado", para que la UI y las alertas no lean ceros sin contexto.
        reach_chans = [
            c.get("reach")
            for c in coord.snapshot().get("channels", [])
            if isinstance(c.get("reach"), dict)
        ]
        _any_reach_disabled = any(bool(r.get("api_disabled")) for r in reach_chans)
        _any_reach_collected = any(r.get("status") == "collected" for r in reach_chans)
        _any_reach_awaiting = any(r.get("status") == "awaiting_reports" for r in reach_chans)
        if _any_reach_disabled:
            _reach_status = "disabled"
        elif _any_reach_collected:
            _reach_status = "collected"
        elif _any_reach_awaiting:
            _reach_status = "awaiting_reports"
        else:
            _reach_status = "unavailable"
        reach_summary = {
            "status": _reach_status,
            "api_disabled": _any_reach_disabled,
            "channels": len(reach_chans),
            "jobs": sum(int(r.get("jobs") or 0) for r in reach_chans),
            "reports_available": sum(int(r.get("reports_available") or 0) for r in reach_chans),
            "reports_pending": sum(int(r.get("reports_pending") or 0) for r in reach_chans),
            "reports_downloaded": sum(int(r.get("reports_downloaded") or 0) for r in reach_chans),
            "rows": sum(
                int(r.get("reach_rows") or 0) + int(r.get("basic_rows") or 0)
                for r in reach_chans
            ),
        }

        # Force dashboard cache invalidation so the frontend sees fresh data
        try:
            from api.routers.dashboard import invalidate_dashboard_cache
            invalidate_dashboard_cache()
        except Exception:
            pass

        try:
            coord.heartbeat(phase="finalizing", studio=studio_summary)
        except Exception:  # noqa: BLE001
            pass
        coord.finish(
            status="error" if any_failed else "success",
            result=global_result,
            reach=reach_summary,
            scrape_mode=any_scrape_mode,
            error=final_error,
            deadline_hit=deadline_hit or any_over_deadline,
        )
    except Exception as exc:
        logger.error("Stats collector error: %s", exc)
        coord.finish(status="error", error=str(exc))
    finally:
        # Red de seguridad: si finish() ya liberó, esto es no-op.
        coord.release_if_owner(run_id)


# ── App ──────────────────────────────────────────────────────

app = FastAPI(
    title="Autotube Panel API",
    version="2.0.0",
    description="Multi-channel YouTube automation panel",
    lifespan=lifespan,
)

# CORS - allow embedding in CRM iframe
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Contenido no cacheable por defecto ──────────────────────────
# Garantiza que TODA respuesta sin Cache-Control explícito (API JSON,
# HTML, etc.) se sirva como no-store: un recargo de la página siempre
# muestra los últimos cambios aplicados. Las respuestas que YA definen
# su política se respetan tal cual (assets hasheados con cache inmutable,
# media con NO_CACHE_*, SSE con no-cache, thumbnails con ETag).
class NoCacheMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-store, no-cache, must-revalidate"))
                    headers.append((b"pragma", b"no-cache"))
                    headers.append((b"expires", b"0"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)

app.add_middleware(NoCacheMiddleware)

# ── API Routers ──────────────────────────────────────────────

app.include_router(auth.router, prefix="/api", tags=["Auth"])
app.include_router(channels.router, prefix="/api/channels", tags=["Channels"])
app.include_router(videos.router, prefix="/api/videos", tags=["Videos"])
app.include_router(scenes.router, prefix="/api/scenes", tags=["Scenes"])
app.include_router(jobs.router, prefix="/api/jobs", tags=["Jobs"])
app.include_router(schedules.router, prefix="/api/schedules", tags=["Schedules"])
app.include_router(planning.router, prefix="/api/planning", tags=["Planning"])
app.include_router(sources.router, prefix="/api/sources", tags=["Sources"])
app.include_router(ideas_router.router, prefix="/api/ideas", tags=["Ideas"])
app.include_router(voices.router, prefix="/api", tags=["Voices"])
app.include_router(dashboard.router, prefix="/api", tags=["Dashboard"])
app.include_router(system.router, prefix="/api", tags=["System"])
app.include_router(shorts.router, tags=["Shorts"])
app.include_router(monetization.router, prefix="/api", tags=["Monetization"])
app.include_router(milestones.router, prefix="/api", tags=["Milestones"])
app.include_router(analytics.router, prefix="/api", tags=["Analytics"])
app.include_router(promotion.router, tags=["Promotion"])
app.include_router(gamification.router, prefix="/api", tags=["Gamification"])
app.include_router(social_accounts.router, prefix="/api/channels", tags=["Social Media"])
app.include_router(cross_platform_router.router, prefix="", tags=["Cross-Platform"])
app.include_router(monitor_router.router, prefix="/api", tags=["Monitor"])
app.include_router(insights.router, prefix="/api/channels", tags=["Insights AI"])
app.include_router(view_gap_router.router, prefix="/api", tags=["View Gap"])
app.include_router(quota_router.router, prefix="", tags=["Quota"])
app.include_router(redistribution_router.router, prefix="", tags=["Redistribution"])
app.include_router(pacing_router.router, tags=["Pacing"])
app.include_router(growth_experiment_router.router, tags=["Growth Experiment"])

# WebSocket
@app.websocket("/ws/progress/{job_id}")
async def ws_progress(ws: WebSocket, job_id: int):
    await ws.accept()
    mgr = get_progress_manager()
    mgr.subscribe(job_id, ws)

    # ── Send initial state on connect ───────────────────────
    # Clients connecting mid-generation need the current progress
    # immediately, since broadcast() only fires on changes.
    try:
        db = get_db()
        job = db.get_job(job_id)
        if job:
            video_id = job.get("video_id")
            video = db.get_video(video_id) if video_id else None
            phase = (
                video.get("progress_phase", job.get("phase", ""))
                if video else job.get("phase", "")
            )
            progress = (
                video.get("progress", job.get("progress", 0))
                if video else (job.get("progress", 0) or 0)
            )
            phase_messages = {
                "scrape": "Buscando nuevo contenido...",
                "script": "Generando guion con IA...",
                "tts": "Generando voz con IA (TTS)...",
                "media": "Buscando imagenes y videos...",
                "video": "Ensamblando video (MoviePy)...",
                "metadata": "Generando metadatos SEO...",
                "upload": "Subiendo a YouTube...",
                "inicio": "Iniciando pipeline...",
            }
            message = phase_messages.get(
                phase,
                f"Fase: {phase}" if phase else "Generando...",
            )
            status = "failed" if job.get("status") == "failed" else \
                     "completed" if job.get("status") in ("completed",) else \
                     "running"
            data = {
                "job_id": job_id,
                "status": status,
                "progress": progress,
                "phase": phase,
                "message": message,
            }
            if video_id:
                data["video_id"] = video_id
            await ws.send_json(data)
    except Exception:
        pass  # If DB fails, client will get updates via broadcast later

    try:
        while True:
            # Keep connection alive, client sends pings
            data = await ws.receive_text()
            if data == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass
    finally:
        mgr.unsubscribe(job_id, ws)


# ── Dashboard stats ──────────────────────────────────────────

@app.get("/api/stats")
def get_stats():
    db = get_db()
    stats = db.get_dashboard_stats()
    return stats


@app.post("/api/stats/collect")
async def trigger_stats_collection(deep: bool = False, force: bool = False):
    """Trigger on-demand YouTube stats collection for all active channels.

    Query params:
        deep: If true, also collects CTR, traffic sources, demographics, and
              retention % (consumes ~7 extra YouTube Analytics API quota units
              per channel). Default false = basic stats only.
        force: If True, force Data API usage even if quota is exhausted
               (instead of auto-switching to scrape mode).

    Single-flight (oct 2026): el run se reserva ANTES de programar la tarea
    (try_acquire bajo mutex) — dos peticiones cercanas ya no pueden arrancar
    dos recolecciones. Si hay un run activo se devuelve su estado con
    `active: true` para que el panel se adjunte a él (no es un fallo).
    Poll GET /api/stats/collect/status para progreso y resultado.

    Fase cuota (ago 2026): la decisión de usar Data API es POR CANAL — cada
    canal consulta el breaker de SU proyecto GCP. Un proyecto agotado ya NO
    arrastra a los canales de la otra cuenta a modo scraping.

    Hilo daemon (oct 2026): antes se usaba `BackgroundTasks`, que uvicorn
    ESPERA al apagar ("Waiting for background tasks to complete"). Un run
    largo bloqueaba el reinicio/upgrade del API —y el restart pedido por el
    watchdog— durante decenas de minutos, dejando el panel en limbo. Un hilo
    daemon conserva el mismo aislamiento (bloquea fuera del event loop) pero
    muere con el proceso: un reinicio no se cuelga y `recover_on_startup`
    marca el run interrumpido.
    """
    acquired, state = _stats_coordinator.try_acquire(deep=deep, force=force)
    if not acquired:
        return {
            "ok": False,
            "active": True,
            "message": "Ya hay una recoleccion en curso",
            "run_id": state.get("run_id"),
            "state": state,
        }
    run_id = state.get("run_id")
    import threading as _threading
    _threading.Thread(
        target=_collect_youtube_stats,
        kwargs={"deep": deep, "force": force, "run_id": run_id},
        name=f"stats-collector-{run_id}",
        daemon=True,
    ).start()
    return {
        "ok": True,
        "message": (
            "Recoleccion de stats iniciada (cada canal decide según la cuota de su cuenta)"
        ),
        "run_id": run_id,
        "state": state,
        "deep": deep,
        "force": force,
    }


@app.get("/api/stats/collect/status")
async def stats_collection_status():
    """Return current/last state of the on-demand stats collection.

    SOLO LECTURA (oct 2026): antes este GET mutaba el estado vía el watchdog
    `_reset_stale_collection_state` (falso "Timed out after 901s" a los 15 min
    de un run deep de 30-40 min). Ahora `stalled` es un flag de diagnóstico
    calculado al leer (sin progreso > STATS_STALL_THRESHOLD_S): NO libera el
    run ni cambia el ciclo de vida. Solo `finish()` cierra el run.
    """
    return _stats_coordinator.snapshot()


# ═══════════════════════════════════════════════════════════════════
# A/B Testing Endpoints (v31 — Sequential title/thumbnail optimization)
# ═══════════════════════════════════════════════════════════════════

@app.post("/api/videos/{video_id}/ab-test/trigger")
async def trigger_ab_test(video_id: int, phase: str = None, channel_id: int = None):
    """Manually trigger an A/B test cycle for a specific video.

    Args:
        video_id: Database video ID.
        phase: Optional phase override. One of:
            None (auto) — let the worker decide the phase
            'first_check' — force first CTR evaluation
            'second_check' — force post-change comparison
            'rotate_title' — force title rotation
            'rotate_thumbnail' — force thumbnail rotation to next variant
        channel_id: Optional — if provided, used for channel slug resolution.

    Returns:
        dict with status, message, and video details.
    """
    import logging as _logging
    _log = _logging.getLogger("autotube.ab_test")

    if not video_id:
        return {"status": "error", "message": "video_id is required"}

    from datetime import datetime as _dt, timezone as _tz

    try:
        import sqlite3
        from database.db_extended import ExtendedDatabase
        from api.services.ab_test_worker import ABTestWorker

        db = ExtendedDatabase()
        worker = ABTestWorker(db)

        # Fetch the A/B test record via db connection
        row_dict = None
        with db._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT vab.*, v.*, ch.slug as channel_slug "
                "FROM video_ab_tests vab "
                "JOIN videos v ON vab.video_id = v.id "
                "JOIN channels ch ON vab.channel_id = ch.id "
                "WHERE vab.video_id = ?",
                (video_id,),
            ).fetchone()
            if row:
                row_dict = dict(row)

        if not row_dict:
            return {"status": "error", "message": f"No A/B test record found for video {video_id}"}

        current_phase = row_dict.get("phase", "unknown")
        yt_video_id = row_dict.get("yt_video_id", "")

        now = _dt.now(_tz.utc)

        if phase == "first_check" or (phase is None and current_phase == "pending"):
            _log.info("[AB API] Triggering first_check for video %s", video_id)
            worker._process_first_check(row_dict, now)
            # Re-fetch updated state
            new_phase = "unknown"
            with db._connect() as conn:
                conn.row_factory = sqlite3.Row
                updated = conn.execute(
                    "SELECT * FROM video_ab_tests WHERE video_id = ?", (video_id,)
                ).fetchone()
                if updated:
                    new_phase = dict(updated).get("phase", "unknown")
            return {
                "status": "ok",
                "message": f"First check processed. Phase: {current_phase} → {new_phase}",
                "video_id": video_id,
                "yt_video_id": yt_video_id,
                "phase": new_phase,
            }

        elif phase == "second_check" or (phase is None and current_phase in ("title_rotated", "thumbnail_rotated")):
            _log.info("[AB API] Triggering second_check for video %s", video_id)
            worker._process_second_check(row_dict, now)
            new_phase = "unknown"
            winner = ""
            with db._connect() as conn:
                conn.row_factory = sqlite3.Row
                updated = conn.execute(
                    "SELECT * FROM video_ab_tests WHERE video_id = ?", (video_id,)
                ).fetchone()
                if updated:
                    updated_dict = dict(updated)
                    new_phase = updated_dict.get("phase", "unknown")
                    winner = updated_dict.get("winner_title", "")
            return {
                "status": "ok",
                "message": f"Second check processed. Phase: {current_phase} → {new_phase}",
                "video_id": video_id,
                "yt_video_id": yt_video_id,
                "phase": new_phase,
                "winner_title": winner,
            }

        elif phase == "rotate_title":
            title_v1 = row_dict.get("title_v1", "")
            ctr_v1 = row_dict.get("ctr_v1", 0) or 0
            _log.info("[AB API] Triggering title rotation for video %s", video_id)
            worker._rotate_title(row_dict, title_v1, ctr_v1)
            return {
                "status": "ok",
                "message": "Title rotation triggered",
                "video_id": video_id,
                "yt_video_id": yt_video_id,
            }

        elif phase:
            return {"status": "error", "message": f"Unknown phase: {phase}. Use: first_check, second_check, rotate_title, rotate_thumbnail"}

        else:
            return {
                "status": "info",
                "message": f"No action needed. Current phase: {current_phase}",
                "video_id": video_id,
                "yt_video_id": yt_video_id,
                "phase": current_phase,
            }

    except Exception as exc:
        _log.error("[AB API] Trigger failed: %s", exc)
        return {"status": "error", "message": str(exc)}


@app.get("/api/videos/{video_id}/ab-test/status")
async def get_ab_test_status(video_id: int):
    """Get current A/B test status and history for a video.

    Returns:
        dict with current phase, title variants, CTR data, thumbnail paths,
        and accumulated formula learnings for the channel.
    """
    if not video_id:
        return {"status": "error", "message": "video_id is required"}

    try:
        from database.db_extended import ExtendedDatabase
        db = ExtendedDatabase()

        # Get A/B test record
        conn = db._connect()
        row = conn.execute(
            "SELECT vab.*, v.yt_video_id as v_yt, v.titulo_final, v.created_at as v_created, "
            "ch.slug as channel_slug, ch.name as channel_name "
            "FROM video_ab_tests vab "
            "JOIN videos v ON vab.video_id = v.id "
            "JOIN channels ch ON vab.channel_id = ch.id "
            "WHERE vab.video_id = ?",
            (video_id,),
        ).fetchone()

        if not row:
            return {"status": "not_found", "message": f"No A/B test record for video {video_id}"}

        row_dict = dict(row)

        # Build response
        result = {
            "status": "ok",
            "video_id": video_id,
            "yt_video_id": row_dict.get("v_yt") or row_dict.get("yt_video_id"),
            "channel": row_dict.get("channel_slug"),
            "phase": row_dict.get("phase"),
            "title_v1": row_dict.get("title_v1"),
            "title_v2": row_dict.get("title_v2"),
            "ctr_v1": row_dict.get("ctr_v1"),
            "ctr_v2": row_dict.get("ctr_v2"),
            "impressions_v1": row_dict.get("impressions_v1"),
            "impressions_v2": row_dict.get("impressions_v2"),
            "retention_v1": row_dict.get("retention_v1"),
            "retention_v2": row_dict.get("retention_v2"),
            "winner_title": row_dict.get("winner_title"),
            "thumbnail_variant_active": row_dict.get("thumbnail_variant_active"),
            "timestamps": {
                "first_checked": row_dict.get("first_checked_at"),
                "title_rotated": row_dict.get("title_rotated_at"),
                "thumbnail_rotated": row_dict.get("thumbnail_rotated_at"),
                "second_checked": row_dict.get("second_checked_at"),
                "completed": row_dict.get("completed_at"),
                "created": row_dict.get("created_at"),
            },
        }

        # Parse thumbnail paths
        try:
            import json
            paths_json = row_dict.get("thumbnail_variant_paths", "[]") or "[]"
            result["thumbnail_variant_paths"] = json.loads(paths_json)
        except Exception:
            result["thumbnail_variant_paths"] = []

        # Get channel learnings
        channel_id = row_dict.get("channel_id")
        if channel_id:
            learnings = conn.execute(
                "SELECT formula_type, total_tests, total_wins, avg_ctr_improvement "
                "FROM title_formula_performance WHERE channel_id = ? "
                "ORDER BY total_wins DESC",
                (channel_id,),
            ).fetchall()
            result["formula_learnings"] = [dict(l) for l in learnings] if learnings else []

        return result

    except Exception as exc:
        import logging as _logging
        _logging.getLogger("autotube.ab_test").error("Status fetch failed: %s", exc)
        return {"status": "error", "message": str(exc)}


@app.get("/api/logs")
def get_logs(channel_id: int = None, limit: int = 30):
    db = get_db()
    logs = db.get_pipeline_logs(channel_id=channel_id, limit=limit)
    return logs


# ── Static file serving (output videos, images, thumbnails) ──

PROJECT_ROOT = Path(__file__).parent.parent
OUTPUT_ROOT = PROJECT_ROOT / "output"

# No-cache headers for media files to prevent stale thumbnails/videos
NO_CACHE_MEDIA = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


def resolve_media_path(stored: str) -> Path | None:
    """Resolve a stored path (absolute, relative, or hybrid) to a filesystem Path.

    Handles three formats found in the DB:
      1. Absolute:  <project-root>/output/videos/foo.mp4
      2. Relative:  output/videos/foo.mp4
      3. Other abs: /tmp/foo.mp4 (not under project — try as-is)

    Returns a Path if the file exists on disk, None otherwise.
    """
    if not stored or not isinstance(stored, str):
        return None

    raw = Path(stored)
    if raw.exists():
        return raw

    # Try project-root-relative
    rel = PROJECT_ROOT / stored
    if rel.exists():
        return rel

    # Try output-root-relative (for paths stored as 'videos/foo.mp4' without 'output/')
    out_rel = OUTPUT_ROOT / stored
    if out_rel.exists():
        return out_rel

    return None


@app.get("/api/static/{file_path:path}")
async def serve_static(file_path: str):
    """Serve files from output dir. Handles paths like 'output/...' or absolute."""
    full_path = resolve_media_path(file_path)
    if full_path is None:
        # Fallback: try candidates like the legacy logic
        candidates = [
            OUTPUT_ROOT / file_path,
            PROJECT_ROOT / file_path,
        ]
        if file_path.startswith("/"):
            candidates.append(Path(file_path))
        for p in candidates:
            if p.exists() and p.is_file():
                full_path = p
                break

    if full_path is None:
        raise HTTPException(404, f"File not found: {file_path}")

    return FileResponse(full_path, headers=NO_CACHE_MEDIA)


@app.get("/api/video-file/{video_id}")
async def serve_video_file(video_id: int, request: Request):
    """Stream a video file with range request support for seekable playback.
    
    If the local mp4 was deleted after upload (Fase F), redirect to YouTube.
    """
    db = get_db()
    v = db.get_video(video_id)
    if not v:
        raise HTTPException(404, "Video not found")
    
    stored_path = v.get("video_path", "")
    video_path = resolve_media_path(stored_path) if stored_path else None
    
    # Local file was deleted after upload — redirect to YouTube
    if video_path is None or not video_path.exists():
        if v.get("yt_video_id"):
            yt_url = v.get("yt_url") or f"https://youtube.com/watch?v={v['yt_video_id']}"
            return RedirectResponse(url=yt_url, status_code=302)
        raise HTTPException(404, "Video file not found on disk")
    
    return FileResponse(video_path, media_type="video/mp4", headers=NO_CACHE_MEDIA)


@app.get("/api/thumbnail/{video_id}")
async def serve_thumbnail(video_id: int, request: Request):
    """Serve the thumbnail for a video with aggressive anti-cache headers + ETag.

    The ETag is built from the file's mtime + size so any regeneration
    (which creates a new file or overwrites with different content) will
    produce a new ETag, forcing the browser to re-fetch.
    """
    db = get_db()
    v = db.get_video(video_id)
    if not v or not v.get("thumbnail_path"):
        raise HTTPException(404, "Thumbnail not found")

    thumb_path = resolve_media_path(v["thumbnail_path"])
    if thumb_path is None:
        raise HTTPException(404, "Thumbnail file not found on disk")

    # ── Build ETag from file mtime + size ──────────────────
    stat = os.stat(thumb_path)
    etag = f'"{stat.st_mtime:.0f}-{stat.st_size}"'

    # ── Check If-None-Match for conditional 304 ─────────────
    if_none = request.headers.get("if-none-match", "")
    if if_none and if_none.strip('"') == etag.strip('"'):
        return Response(status_code=304)

    # ── Aggressive anti-cache: ETag + zero-age + no-store ──
    headers = {
        **NO_CACHE_MEDIA,
        "ETag": etag,
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    }

    return FileResponse(thumb_path, media_type="image/jpeg", headers=headers)


@app.get("/api/channels/{channel_id}/templates/{segment_type}/file")
async def serve_template_file(channel_id: int, segment_type: str, request: Request):
    """Stream a channel template mini-video (intro/cta/outro) with range support."""
    if segment_type not in ("intro", "cta", "outro"):
        raise HTTPException(400, "segment_type must be intro, cta, or outro")

    db = get_db()
    tpl = db.get_channel_template(channel_id, segment_type)
    if not tpl or not tpl.get("video_path"):
        raise HTTPException(404, "Template not found")

    video_path = resolve_media_path(tpl["video_path"])
    if video_path is None or not video_path.exists():
        raise HTTPException(404, "Template file not found on disk")

    return FileResponse(video_path, media_type="video/mp4", headers=NO_CACHE_MEDIA)


# ── Static files (React SPA) ─────────────────────────────────

STATIC_DIR = Path(__file__).parent.parent / "frontend" / "dist"
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}

if STATIC_DIR.exists():
    import mimetypes as _mimetypes
    
    # Content-hashed file extensions — safe to cache indefinitely
    _IMMUTABLE_EXTS = frozenset({".js", ".css", ".mjs", ".woff", ".woff2", ".ttf", ".otf", ".png", ".svg", ".webp", ".ico", ".avif"})
    _IMMUTABLE_CACHE = {
        "Cache-Control": "public, max-age=31536000, immutable",
    }
    
    class SmartCacheStaticFiles(StaticFiles):
        """Serve static files with appropriate cache headers.

        Content-hashed assets (JS, CSS, fonts, images) get immutable
        1-year cache.  Everything else (HTML fragments, robots.txt, etc.)
        gets no-cache to ensure freshness.
        """
        async def __call__(self, scope, receive, send):
            # Determine cache policy from the requested path
            raw_path = scope.get("path", "")
            _, ext = os.path.splitext(raw_path)
            if ext.lower() in _IMMUTABLE_EXTS:
                cache_headers = _IMMUTABLE_CACHE
            else:
                cache_headers = NO_CACHE
            
            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = dict(message.get("headers", []))
                    for k, v in cache_headers.items():
                        headers[k.encode()] = v.encode()
                    message["headers"] = [(k, v) for k, v in headers.items()]
                await send(message)
            await super().__call__(scope, receive, send_wrapper)
    
    # ── Mount static assets at /assets and /autotube/assets (vite base path) ──
    static_assets = SmartCacheStaticFiles(directory=STATIC_DIR / "assets")
    app.mount("/assets", static_assets, name="assets")
    app.mount("/autotube/assets", static_assets, name="autotube_assets")
    
    # ── Also serve root-level files under /autotube/ path ──
    # HEAD explícito: validadores/proxies de caché usan HEAD para comprobar
    # frescura; sin él devolvían 405.
    @app.api_route("/autotube/{path:path}", methods=["GET", "HEAD"])
    async def autotube_spa_fallback(path: str):
        """Serve SPA under /autotube/ base path — matches vite's base config."""
        if path.startswith("api/"):
            raise HTTPException(404, "API endpoint not found")
        if path.startswith("assets/"):
            raise HTTPException(404, "Not found")
        full_path = STATIC_DIR / path
        if full_path.exists() and full_path.is_file():
            return FileResponse(full_path, headers=NO_CACHE)
        return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)
    
    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    async def spa_fallback(path: str):
        """Serve React SPA — all non-API routes go to index.html."""
        if path.startswith("api/"):
            raise HTTPException(404, "API endpoint not found")
        full_path = STATIC_DIR / path
        if full_path.exists() and full_path.is_file():
            return FileResponse(full_path, headers=NO_CACHE)
        return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)
    
    @app.api_route("/", methods=["GET", "HEAD"])
    async def root():
        return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)
