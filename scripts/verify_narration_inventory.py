#!/usr/bin/env python3
"""Verify narration integrity of the pending inventory (nov 2026).

The duration-only gate cannot prove that every sentence reached the audio.
This script transcribes each pending long-form with faster-whisper, compares it
with the stored script, and writes the integrity marker used by the upload
gate.  Shorts rendered before the ASR gate have no stored script, so they are
quarantined (cancelled) instead of published unverified.

Usage:
    python3 scripts/verify_narration_inventory.py                # dry-run
    python3 scripts/verify_narration_inventory.py --apply         # write markers / quarantine
    python3 scripts/verify_narration_inventory.py --apply --limit 5
    python3 scripts/verify_narration_inventory.py --longform-only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import DATABASE_PATH, OUTPUT_DIR, PROJECT_ROOT  # noqa: E402
from pipeline import narration_verify as nv  # noqa: E402
from pipeline.audio_utils import media_duration  # noqa: E402

LONGFORM_STATUSES = ("awaiting_upload", "uploaded_private", "validation_failed")
SHORT_STATUSES = ("generated", "ready", "held")


def resolve_db_path(value) -> Path:
    """Resolve a DB path the same way the pipeline does.

    ``output/...`` values are rebased onto ``OUTPUT_DIR`` so the script can run
    from a worktree (or with ``OUTPUT_DIR`` overridden) against real data.
    """
    if not value:
        return Path("")
    p = Path(str(value))
    if p.is_absolute():
        return p
    posix = p.as_posix()
    if posix.startswith("output/"):
        return OUTPUT_DIR.parent / posix
    return PROJECT_ROOT / posix


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _expected_text(script_row) -> str:
    if script_row is None:
        return ""
    raw = script_row["bloques_json"]
    if raw:
        try:
            blocks = json.loads(raw)
            if isinstance(blocks, list):
                text = " ".join(
                    str(b.get("texto", "")) for b in blocks if isinstance(b, dict)
                ).strip()
                if text:
                    return text
        except Exception:  # noqa: BLE001
            pass
    return str(script_row["guion"] or "")


def _release_held(conn: sqlite3.Connection, row) -> None:
    """Move a narration/render-held video back to the upload queue.

    The stored ``error_message`` may describe the ORIGINAL reason (the ASR gate
    never overwrote older text, e.g. "Requeued by packaging recovery"), so the
    decision also accepts an open narration alert for the video. Clear the
    message on release: leaving the stale text made the next hold look like the
    same failure and hid that verification had been done (incident nov 2026).
    """
    if row["status"] != "validation_failed":
        return
    err = str(row["error_message"] or "").lower()
    narration_related = (
        not err
        or any(k in err for k in ("narraci", "narration", "timeline", "render", "audio"))
    )
    if not narration_related:
        try:
            alert = conn.execute(
                """SELECT 1 FROM pipeline_alerts
                   WHERE entity_type = 'video' AND entity_id = ?
                     AND alert_type IN ('narration_unverified', 'narration_truncated')
                   LIMIT 1""",
                (row["id"],),
            ).fetchone()
            narration_related = alert is not None
        except Exception:  # noqa: BLE001 — sin tabla no se puede afirmar
            narration_related = False
    if not narration_related:
        return
    conn.execute(
        "UPDATE videos SET status='awaiting_upload', progress_phase='upload', "
        "error_message='' WHERE id=?",
        (row["id"],),
    )
    # La causa ya está resuelta: cerrar la alerta para no dejar ruido eterno
    # (antes quedaban 39 alertas de narración con el vídeo ya publicable).
    try:
        conn.execute(
            """UPDATE pipeline_alerts
                  SET resolved=1, resolved_at=datetime('now')
                WHERE entity_type='video' AND entity_id=?
                  AND alert_type IN ('narration_unverified', 'narration_truncated')
                  AND resolved=0""",
            (row["id"],),
        )
    except sqlite3.Error:
        pass
    conn.commit()
    print("    ↺ liberado a awaiting_upload (alerta cerrada)")


def verify_longforms(conn: sqlite3.Connection, apply: bool, limit: int | None,
                     since: str | None = None, shard: int = 0,
                     shards: int = 1) -> dict:
    placeholders = ",".join("?" for _ in LONGFORM_STATUSES)
    rows = conn.execute(
        f"""SELECT v.id, v.canal, v.status, v.video_path, v.audio_path,
                   v.error_message, s.guion, s.bloques_json
              FROM videos v
              LEFT JOIN scripts s ON s.id = v.script_id
             WHERE v.status IN ({placeholders})
               AND v.audio_path IS NOT NULL AND v.audio_path <> ''
               AND (? IS NULL OR v.created_at >= ?)
             ORDER BY v.created_at DESC""",
        (*LONGFORM_STATUSES, since, since),
    ).fetchall()
    if shards > 1:
        rows = [r for i, r in enumerate(rows) if i % shards == shard]
    stats = {"checked": 0, "ok": 0, "failed": 0, "skipped": 0, "already": 0}
    for row in rows:
        if limit is not None and stats["checked"] >= limit:
            break
        audio = resolve_db_path(row["audio_path"])
        video = resolve_db_path(row["video_path"]) if row["video_path"] else None
        if not audio.exists():
            print(f"  [skip] video #{row['id']} {row['canal']}: audio no existe")
            stats["skipped"] += 1
            continue
        if nv.has_valid_audio_marker(audio):
            print(f"  [ok/prev] video #{row['id']} {row['canal']}: marcador válido")
            stats["already"] += 1
            if apply:
                _release_held(conn, row)
            continue
        expected = _expected_text(row)
        if not expected.strip():
            print(f"  [skip] video #{row['id']} {row['canal']}: sin guion guardado")
            stats["skipped"] += 1
            continue
        print(f"  [asr] video #{row['id']} {row['canal']} "
              f"{(video.name if video else audio.name)} …", flush=True)
        try:
            report = nv.verify_audio(
                audio, expected,
                context=f"inventario video #{row['id']}",
                video_path=video,
                write=False,
            )
            # Fast screen with the base model; borderline failures are
            # re-checked with the accurate model used by the live gate.
            if not report.get("ok") and nv._model_name() != "small":
                print("    … base dudó; re-verificando con small", flush=True)
                os.environ["NARRATION_ASR_MODEL"] = "small"
                nv.reset_model()
                try:
                    report = nv.verify_audio(
                        audio, expected,
                        context=f"inventario video #{row['id']} (small)",
                        video_path=video,
                        write=False,
                    )
                finally:
                    os.environ["NARRATION_ASR_MODEL"] = "base"
                    nv.reset_model()
            if report.get("ok") and apply:
                nv.write_marker(audio, report, video_path=video)
        except nv.NarrationVerificationUnavailable as exc:
            print(f"  [error] ASR no disponible: {exc}")
            stats["failed"] += 1
            continue
        stats["checked"] += 1
        if report.get("ok"):
            stats["ok"] += 1
            print(f"    ✓ cobertura={report['coverage']:.3f} "
                  f"units={report.get('unit_check', {}).get('min_unit_ratio')}")
            if apply:
                _release_held(conn, row)
        else:
            stats["failed"] += 1
            print(f"    ✗ {report.get('reason')} | "
                  f"faltan: {'; '.join(report.get('missing_spans', [])[:2])[:180]}")
            if apply:
                conn.execute(
                    "UPDATE videos SET status='validation_failed', "
                    "progress_phase='upload', error_message=? WHERE id=?",
                    (f"narración incompleta (ASR): {report.get('reason')}",
                     row["id"]),
                )
                conn.commit()
    return stats


def _short_audio_candidates(video: Path) -> list[Path]:
    name = video.name
    out: list[Path] = []
    if name.startswith("sched_short_"):
        out.append(video.with_name("sched_audio_" + name[len("sched_short_"):]
                                   .rsplit(".", 1)[0] + ".mp3"))
    elif name.startswith("native_short_"):
        tail = name[len("native_short_"):].rsplit(".", 1)[0]
        out.append(video.with_name("pipeline_audio_" + tail + ".mp3"))
        out.append(video.with_name("native_audio_" + tail + ".mp3"))
    return out


_SRT_TS = re.compile(
    r"^\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}")


def _srt_text(path: Path) -> str:
    """Text lines of an SRT file (the narration that was actually spoken)."""
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.isdigit() or _SRT_TS.match(stripped):
            continue
        if stripped.upper().startswith(("WEBVTT", "NOTE")):
            continue
        lines.append(stripped)
    return " ".join(lines)


def _short_expected_text(video: Path) -> tuple[str, str]:
    """Best textual reference available for a rendered short.

    The TTS MP3 and its marker can be gone (retention sweep), but the subtitle
    files are preserved. They hold the narration that was synthesised, so they
    are the reference used to verify the track already muxed into the MP4.
    """
    stem = video.with_suffix("")
    candidates: list[tuple[Path, str]] = [
        (Path(str(stem) + "_subtitles.srt"), "subtítulos del vídeo"),
        (Path(str(stem) + ".srt"), "subtítulos del vídeo"),
    ]
    for audio in _short_audio_candidates(video):
        candidates.append((Path(str(audio.with_suffix("")) + "_subtitles.srt"),
                           "subtítulos del audio"))
        candidates.append((audio.with_suffix(".srt"), "subtítulos del audio"))
    for path, label in candidates:
        text = _srt_text(path)
        if text.strip():
            return text, f"{label} ({path.name})"
    return "", ""


def _release_short(conn: sqlite3.Connection, short_id: int, reason: str) -> None:
    """Clear the narration hold of a short and close its open alert."""
    conn.execute(
        "UPDATE shorts SET error_message=NULL, updated_at=datetime('now') "
        "WHERE id=? AND (error_message IS NULL OR error_message LIKE '%narra%' "
        "OR error_message LIKE '%ASR%')",
        (short_id,),
    )
    # Los cortados por el gate ASR quedan en 'held' (fuera de la válvula). Con
    # certificado válido vuelven a la cola.
    try:
        conn.execute(
            "UPDATE shorts SET status='generated' "
            "WHERE id=? AND status='held' AND (youtube_id IS NULL OR youtube_id='')",
            (short_id,),
        )
    except sqlite3.Error:
        pass
    try:
        conn.execute(
            """UPDATE pipeline_alerts
                  SET resolved=1, resolved_at=datetime('now')
                WHERE entity_type='short' AND entity_id=?
                  AND alert_type IN ('narration_unverified', 'short_dispatch_failed')
                  AND resolved=0""",
            (short_id,),
        )
    except sqlite3.Error:
        pass
    conn.commit()
    print(f"    ↺ short #{short_id} liberado ({reason})")


def verify_shorts(conn: sqlite3.Connection, apply: bool, limit: int | None,
                  after_id: int = 0) -> dict:
    """Verify/repair queued shorts.

    ``after_id`` makes the pass resumable: recovered shorts keep their marker,
    so a later pass would spend its ``--limit`` re-reading them.
    """
    placeholders = ",".join("?" for _ in SHORT_STATUSES)
    rows = conn.execute(
        f"""SELECT s.id, s.type, s.title, s.file_path, s.source_video_id,
                   c.slug
              FROM shorts s LEFT JOIN channels c ON c.id = s.channel_id
             WHERE s.status IN ({placeholders})
               AND s.file_path IS NOT NULL AND s.file_path <> ''
               AND s.id > ?
             ORDER BY s.id ASC""",
        (*SHORT_STATUSES, max(0, int(after_id or 0))),
    ).fetchall()
    stats = {"checked": 0, "marked": 0, "recovered": 0,
             "quarantined": 0, "skipped": 0}
    for row in rows:
        if limit is not None and stats["checked"] >= limit:
            break
        video = resolve_db_path(row["file_path"])
        if not video.exists():
            stats["skipped"] += 1
            continue
        stats["checked"] += 1
        if nv.has_valid_video_marker(video):
            stats["marked"] += 1
            continue

        if row["type"] == "clip" and row["source_video_id"]:
            src = conn.execute(
                "SELECT audio_path FROM videos WHERE id=?", (row["source_video_id"],)
            ).fetchone()
            src_audio = resolve_db_path(src["audio_path"]) if src and src["audio_path"] else None
            if src_audio and nv.has_valid_audio_marker(src_audio):
                if apply:
                    nv.mark_video_validated(video, context="clip heredado verificado")
                stats["marked"] += 1
                continue

        # ── Recuperación por la pista del propio MP4 (nov 2026) ──
        # El marcador del MP3 se perdió con el audio, pero la narración ya está
        # dentro del vídeo: es lo que se publicaría, así que se verifica eso.
        expected, ref = _short_expected_text(video)
        if expected.strip():
            print(f"  [asr] short #{row['id']} {row['slug']} ({row['type']}): "
                  f"pista del MP4 vs {ref} …", flush=True)
            try:
                report = nv.verify_video_audio(
                    video, expected,
                    context=f"recuperación short #{row['id']}",
                    write=apply,
                )
            except nv.NarrationVerificationUnavailable as exc:
                print(f"  [error] ASR no disponible: {exc}")
                stats["skipped"] += 1
                continue
            if report.get("ok"):
                stats["recovered"] += 1
                print(f"    ✓ cobertura={report['coverage']:.3f} "
                      f"units={report.get('unit_check', {}).get('min_unit_ratio')}")
                if apply:
                    _release_short(conn, row["id"], "narración verificada")
                continue
            print(f"    ✗ {report.get('reason')} | "
                  f"faltan: {'; '.join(report.get('missing_spans', [])[:2])[:180]}")

        # Sin referencia textual verificable o narración incompleta: se
        # mantiene en cuarentena en lugar de publicar un short sin verificar.
        audio = next((p for p in _short_audio_candidates(video) if p.exists()), None)
        print(f"  [quarantine] short #{row['id']} {row['slug']} ({row['type']}): "
              f"sin guion verificable (audio={'sí' if audio else 'no'})")
        if apply:
            conn.execute(
                "UPDATE shorts SET status='cancelled', "
                "error_message='narración no verificable (render pre-ASR)' "
                "WHERE id=?",
                (row["id"],),
            )
            # La entidad queda cancelada: su alerta de retención ya no es
            # accionable (si no se cierra, el panel acumula ruido eterno).
            try:
                conn.execute(
                    """UPDATE pipeline_alerts
                          SET resolved=1, resolved_at=datetime('now')
                        WHERE entity_type='short' AND entity_id=?
                          AND alert_type='narration_unverified' AND resolved=0""",
                    (row["id"],),
                )
            except sqlite3.Error:
                pass
            conn.commit()
        stats["quarantined"] += 1
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="escribir marcadores y cuarentena (por defecto dry-run)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--since", default=None, help="YYYY-MM-DD (solo creados después)")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--after-id", type=int, default=0,
                    help="reanudar el pase de shorts con id > N")
    ap.add_argument("--longform-only", action="store_true")
    ap.add_argument("--shorts-only", action="store_true")
    args = ap.parse_args()

    print(f"DB: {DATABASE_PATH}")
    print(f"Modo: {'APPLY' if args.apply else 'DRY-RUN'} | ASR={nv._model_name()}")
    conn = _connect()
    started = time.time()
    try:
        lf = None
        sh = None
        if not args.shorts_only:
            print("\n── Long-form pendientes ──")
            lf = verify_longforms(conn, args.apply, args.limit, args.since,
                                  args.shard, max(1, args.shards))
        if not args.longform_only:
            print("\n── Shorts en cola ──")
            sh = verify_shorts(conn, args.apply, args.limit, args.after_id)
    finally:
        conn.close()

    print(f"\nHecho en {time.time() - started:.1f}s")
    if lf is not None:
        print(f"  long-form: {lf}")
    if sh is not None:
        print(f"  shorts:    {sh}")
    failed = (lf or {}).get("failed", 0)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
