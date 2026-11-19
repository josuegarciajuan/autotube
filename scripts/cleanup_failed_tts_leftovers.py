#!/usr/bin/env python3
"""Limpia los restos en disco de vídeos que murieron en la fase TTS.

Contexto (nov 2026): el bug de WordBoundary de edge-tts dejó 71 long-forms
muertos en ``progress_phase='tts'``. Esos vídeos nunca llegaron a la fase de
medios, así que no tienen imágenes ni clips; lo único que pudieron dejar son
MP3 (parciales o de CTA) y sidecars (``.asr.json``, ``_timestamps.json``,
``_subtitles.srt``, ``.narration_ok.json``) escritos durante la síntesis.

Cómo se decide qué es basura (conservador por defecto):

1. Para cada vídeo objetivo se localiza su job y su ``logs/worker_<job>.log``.
2. Se extraen las rutas ``output/...`` mencionadas en ese log.
3. Se descartan las rutas que aparecen en la BD (``videos.audio_path``,
   ``checkpoint_data``, ``timing_data``, ``shorts.file_path``) — si algo está
   referenciado, NO se borra.
4. Se añaden los sidecars del mismo stem y se comprueba que el mtime cae dentro
   de la ventana del job (evita borrar un audio homónimo posterior).

Opcionalmente (``--include-orphans``) se limpian audios huérfanos antiguos
(sin ninguna referencia en la BD y con edad > ``--min-age-days``, default 30).

Nunca toca ``output/thumbnails/`` (invariante de preservación del proyecto) ni
los audios de vídeos que no estén en error/descartados.

Uso:
    python3 scripts/cleanup_failed_tts_leftovers.py                  # dry-run
    python3 scripts/cleanup_failed_tts_leftovers.py --ids 3129,3262
    python3 scripts/cleanup_failed_tts_leftovers.py --apply
    python3 scripts/cleanup_failed_tts_leftovers.py --apply --include-orphans
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

DB_PATH = Path(os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "autotube.db")))
# Los datos vivos (logs/, output/) viven SOLO en el árbol principal. Al ejecutar
# desde una worktree hay que apuntar DATA_ROOT al árbol de producción.
DATA_ROOT = Path(os.getenv("AUTOTUBE_DATA_ROOT", str(PROJECT_ROOT)))
LOGS_DIR = DATA_ROOT / "logs"
OUTPUT_DIR = DATA_ROOT / "output"

MEDIA_ROOTS = ("audio/", "temp/", "images/", "video_clips/", "ai_images/", "ai_scenes/", "videos/")
SIDECAR_SUFFIXES = (
    ".narration_ok.json",
    ".narration_fail.json",
    ".asr.json",
    "_timestamps.json",
    "_subtitles.srt",
)
PROTECTED_DIRS = ("output/thumbnails",)

_PATH_RE = re.compile(r"output/(?:%s)[A-Za-z0-9_./\-]+\.(?:mp3|mp4|wav|jpg|png|json|srt)" % "|".join(
    re.escape(p.rstrip("/")) for p in MEDIA_ROOTS
))


def _db() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def _collect_references(conn: sqlite3.Connection) -> set[str]:
    """Nombres de archivo referenciados en la BD (basename)."""
    refs: set[str] = set()
    queries = (
        "SELECT audio_path FROM videos WHERE audio_path IS NOT NULL",
        "SELECT checkpoint_data FROM videos WHERE checkpoint_data IS NOT NULL",
        "SELECT timing_data FROM videos WHERE timing_data IS NOT NULL",
        "SELECT file_path FROM shorts WHERE file_path IS NOT NULL",
        "SELECT thumbnail_path FROM videos WHERE thumbnail_path IS NOT NULL",
    )
    for sql in queries:
        for (value,) in conn.execute(sql):
            if not value:
                continue
            for name in re.findall(r"[A-Za-z0-9_.\-]+\.(?:mp3|mp4|wav|jpg|png|json|srt)", str(value)):
                refs.add(name)
    return refs


def _target_videos(conn: sqlite3.Connection, ids: list[int] | None) -> list[dict]:
    if ids:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, channel_id, status, progress_phase, job_hint FROM ("
            f"  SELECT v.id, v.channel_id, v.status, v.progress_phase,"
            f"         (SELECT gj.id FROM generation_jobs gj WHERE gj.video_id = v.id"
            f"          ORDER BY gj.id DESC LIMIT 1) AS job_hint"
            f"  FROM videos v WHERE v.id IN ({marks})"
            f")",
            ids,
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT v.id, v.channel_id, v.status, v.progress_phase,
                   (SELECT gj.id FROM generation_jobs gj
                     WHERE gj.video_id = v.id ORDER BY gj.id DESC LIMIT 1) AS job_hint
              FROM videos v
             WHERE v.progress_phase = 'tts'
               AND v.status IN ('error', 'discarded')
               AND v.status != 'published'
             ORDER BY v.id
            """
        ).fetchall()
    return [
        {"id": r[0], "channel_id": r[1], "status": r[2], "phase": r[3], "job": r[4]}
        for r in rows
    ]


def _job_window(conn: sqlite3.Connection, job_id: int | None) -> tuple[float, float] | None:
    if not job_id:
        return None
    row = conn.execute(
        "SELECT started_at, finished_at, created_at FROM generation_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    if not row:
        return None
    started, finished, created = row
    try:
        start = datetime.fromisoformat((started or created or "").replace("Z", ""))
    except Exception:
        return None
    try:
        end = datetime.fromisoformat((finished or "").replace("Z", ""))
    except Exception:
        end = datetime.utcnow()
    # Margen amplio: el log y la BD no siempre coinciden en zona horaria.
    start_ts = (start - timedelta(hours=14)).timestamp()
    end_ts = (end + timedelta(hours=14)).timestamp()
    return start_ts, end_ts


def _paths_from_log(job_id: int | None) -> list[Path]:
    if not job_id:
        return []
    log = LOGS_DIR / f"worker_{job_id}.log"
    if not log.exists():
        return []
    seen: list[Path] = []
    for match in _PATH_RE.finditer(log.read_text(errors="ignore")):
        p = DATA_ROOT / match.group(0)
        if p not in seen:
            seen.append(p)
    return seen


def _with_sidecars(path: Path) -> list[Path]:
    out = [path]
    for suffix in SIDECAR_SUFFIXES:
        out.append(path.with_name(path.name + suffix))
    if path.suffix == ".mp3":
        stem = path.name[: -len(".mp3")]
        for extra in (f"{stem}_timestamps.json", f"{stem}_subtitles.srt"):
            out.append(path.with_name(extra))
    return out


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(DATA_ROOT))
    except ValueError:
        return str(path)


def _is_protected(path: Path) -> bool:
    rel = str(path.relative_to(DATA_ROOT)) if path.is_relative_to(DATA_ROOT) else str(path)
    return any(rel.startswith(d) for d in PROTECTED_DIRS)


def _collect_failed_leftovers(videos: list[dict], conn: sqlite3.Connection) -> list[Path]:
    refs = _collect_references(conn)
    candidates: dict[str, Path] = {}
    for v in videos:
        window = _job_window(conn, v["job"])
        for path in _paths_from_log(v["job"]):
            for cand in _with_sidecars(path):
                if not cand.exists() or not cand.is_file():
                    continue
                if cand.name in refs:
                    continue
                if _is_protected(cand):
                    continue
                if window:
                    mtime = cand.stat().st_mtime
                    if not (window[0] <= mtime <= window[1]):
                        continue
                candidates[str(cand)] = cand
    return sorted(candidates.values())


def _collect_orphans(min_age_days: int, conn: sqlite3.Connection) -> list[Path]:
    refs = _collect_references(conn)
    cutoff = time.time() - min_age_days * 86400
    audio_dir = OUTPUT_DIR / "audio"
    if not audio_dir.exists():
        return []
    out: list[Path] = []
    for path in sorted(audio_dir.iterdir()):
        if not path.is_file():
            continue
        if path.name in refs:
            continue
        if path.name.endswith(SIDECAR_SUFFIXES):
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        out.append(path)
    return out


def _collect_tmp_leftovers(min_age_hours: int = 24) -> list[Path]:
    cutoff = time.time() - min_age_hours * 3600
    out: list[Path] = []
    for pattern in ("kokoro_*.wav",):
        for path in Path("/tmp").glob(pattern):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    out.append(path)
            except OSError:
                continue
    return out


def _size_mb(paths: list[Path]) -> float:
    total = 0
    for p in paths:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return round(total / 1e6, 1)


def run(*, ids: list[int] | None, apply: bool, include_orphans: bool,
        min_age_days: int, include_tmp: bool) -> int:
    print(f"\n=== CLEANUP FAILED-TTS LEFTOVERS ===\n  DB: {DB_PATH}\n  RAÍZ: {DATA_ROOT}")
    conn = _db()
    videos = _target_videos(conn, ids)
    print(f"  Vídeos objetivo: {len(videos)}")

    leftovers = _collect_failed_leftovers(videos, conn)
    print(f"\n[1] Restos atribuibles a vídeos fallidos en TTS: {len(leftovers)} archivo(s), "
          f"{_size_mb(leftovers)} MB")
    for p in leftovers:
        print(f"    - {_rel(p)} ({round(p.stat().st_size/1e6, 2)} MB)")

    orphans: list[Path] = []
    if include_orphans:
        orphans = _collect_orphans(min_age_days, conn)
        print(f"\n[2] Audios huérfanos (> {min_age_days} d, sin referencia en BD): "
              f"{len(orphans)} archivo(s), {_size_mb(orphans)} MB")
        for p in orphans[:40]:
            print(f"    - {_rel(p)} ({round(p.stat().st_size/1e6, 2)} MB)")
        if len(orphans) > 40:
            print(f"    … y {len(orphans) - 40} más")

    tmp_files: list[Path] = []
    if include_tmp:
        tmp_files = _collect_tmp_leftovers()
        print(f"\n[3] WAV temporales de Kokoro en /tmp (>24 h): {len(tmp_files)} archivo(s), "
              f"{_size_mb(tmp_files)} MB")

    targets = leftovers + orphans + tmp_files
    if not targets:
        print("\nNada que limpiar. ✔")
        return 0

    if not apply:
        print(f"\nDRY-RUN: se borrarían {len(targets)} archivo(s) "
              f"({_size_mb(targets)} MB). Usa --apply para aplicarlo.")
        return 0

    deleted = 0
    for path in targets:
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            print(f"    ! no se pudo borrar {path}: {exc}")
    print(f"\nBorrados {deleted}/{len(targets)} archivo(s) "
          f"({_size_mb([p for p in targets if not p.exists()])} MB liberados).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ids", default="", help="IDs de vídeo concretos (coma-separados)")
    parser.add_argument("--apply", action="store_true", help="Borrar de verdad (default: dry-run)")
    parser.add_argument("--include-orphans", action="store_true",
                        help="Incluir audios huérfanos antiguos sin referencia en la BD")
    parser.add_argument("--min-age-days", type=int, default=30,
                        help="Edad mínima de un huérfano para borrarlo (default 30)")
    parser.add_argument("--include-tmp", action="store_true",
                        help="Incluir WAV temporales de Kokoro en /tmp (>24 h)")
    args = parser.parse_args()

    ids = [int(x) for x in args.ids.split(",") if x.strip()] if args.ids else None
    return run(ids=ids, apply=args.apply, include_orphans=args.include_orphans,
               min_age_days=args.min_age_days, include_tmp=args.include_tmp)


if __name__ == "__main__":
    raise SystemExit(main())
