#!/usr/bin/env python3
"""Baseline reproducible del experimento de crecimiento (SOLO LECTURA, 0 cuota).

Alcance EXCLUSIVO canal2-5. Los canales nuevos NO participan y no aparecen en
este informe. Lee ``video_reach_daily``, ``channel_stats_history``,
``videos``, ``shorts`` y ``system_state`` en modo solo lectura y escribe un
Markdown + JSON en ``reports/``.

Usage:
    python3 scripts/growth_experiment_baseline.py
    python3 scripts/growth_experiment_baseline.py --end 2026-12-08 --days 28
    python3 scripts/growth_experiment_baseline.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.growth_experiment import EXPERIMENT_ID, EXPERIMENT_SLUGS, participants

_DATE_EXPR_VIDEO = (
    "date(coalesce(actual_published_at, published_at, target_public_at, uploaded_at))"
)
_DATE_EXPR_SHORT = "date(coalesce(actual_published_at, publish_at, published_at))"

_LONG_MATCH = "EXISTS(SELECT 1 FROM videos v WHERE v.yt_video_id = r.yt_video_id)"
_SHORT_MATCH = "EXISTS(SELECT 1 FROM shorts s WHERE s.youtube_id = r.yt_video_id)"


def db_path() -> str:
    return os.getenv("DATABASE_PATH", str(ROOT / "autotube.db"))


def _iso(d: date) -> str:
    return d.isoformat()


def _window_dates(end: date, days: int) -> dict:
    recent_start = end - timedelta(days=days - 1)
    prev_end = recent_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    return {
        "recent": (recent_start, end),
        "previous": (prev_start, prev_end),
        "days": days,
    }


# ---------------------------------------------------------------------------
# Lectura robusta: cualquier sección que falle devuelve "sin datos"
# ---------------------------------------------------------------------------
def _safe_one(conn, sql: str, params: tuple = ()) -> dict:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else {}


def _reach_window(conn, cid: int, start: date, end: date, fmt: str | None = None) -> dict:
    match = ""
    if fmt == "large":
        match = f" AND ({_LONG_MATCH})"
    elif fmt == "short":
        match = f" AND ({_SHORT_MATCH})"
    row = _safe_one(
        conn,
        f"""SELECT COUNT(DISTINCT date) days,
                   COUNT(DISTINCT yt_video_id) videos,
                   COALESCE(SUM(views), 0) views,
                   COALESCE(SUM(impressions), 0) impressions,
                   COALESCE(SUM(watch_minutes), 0) watch_minutes,
                   COALESCE(SUM(subs_gained), 0) subs_gained,
                   COALESCE(SUM(subs_lost), 0) subs_lost,
                   SUM(CASE WHEN impressions > 0 THEN impressions * impressions_ctr ELSE 0 END) ctr_num,
                   AVG(CASE WHEN retention_pct > 0 AND retention_pct <= 100
                            THEN retention_pct END) retention_pct
            FROM video_reach_daily r
            WHERE r.channel_id = ? AND r.date BETWEEN ? AND ?{match}""",
        (cid, _iso(start), _iso(end)),
    )
    impressions = int(row.get("impressions") or 0)
    ctr_num = float(row.get("ctr_num") or 0)
    watch_minutes = float(row.get("watch_minutes") or 0)
    subs_gained = int(row.get("subs_gained") or 0)
    subs_lost = int(row.get("subs_lost") or 0)
    retention = row.get("retention_pct")
    return {
        "days": int(row.get("days") or 0),
        "videos": int(row.get("videos") or 0),
        "views": int(row.get("views") or 0),
        "impressions": impressions,
        "weighted_ctr_pct": round(ctr_num / impressions, 3) if impressions else None,
        "watch_minutes": round(watch_minutes, 1),
        "watch_hours": round(watch_minutes / 60.0, 1),
        "subs_gained": subs_gained,
        "subs_lost": subs_lost,
        "subs_net": subs_gained - subs_lost,
        "retention_pct": round(float(retention), 2) if retention else None,
    }


def _delta_pct(before, after):
    if before in (None, 0) or after is None:
        return None
    return round(((after - before) / before) * 100, 1)


def _subs_snapshot(conn, cid: int, pre_end: date) -> dict:
    now_row = _safe_one(
        conn,
        "SELECT subscribers, fetched_at FROM channel_stats_history "
        "WHERE channel_id = ? ORDER BY datetime(fetched_at) DESC, id DESC LIMIT 1",
        (cid,),
    )
    pre_row = _safe_one(
        conn,
        "SELECT subscribers, fetched_at FROM channel_stats_history "
        "WHERE channel_id = ? AND date(fetched_at) <= ? AND subscribers > 0 "
        "ORDER BY datetime(fetched_at) DESC, id DESC LIMIT 1",
        (cid, _iso(pre_end)),
    )
    now_subs = int(now_row.get("subscribers") or 0)
    pre_subs = int(pre_row.get("subscribers") or 0)
    return {
        "subscribers_now": now_subs or None,
        "subscribers_now_at": now_row.get("fetched_at"),
        "subscribers_pre": pre_subs or None,
        "subscribers_pre_at": pre_row.get("fetched_at"),
        "subscribers_delta": (now_subs - pre_subs) if pre_subs else None,
    }


def _longform_hours_365d(conn, cid: int, end: date) -> dict:
    start = end - timedelta(days=364)
    row = _safe_one(
        conn,
        f"""SELECT COALESCE(SUM(r.watch_minutes), 0) watch_minutes
            FROM video_reach_daily r
            WHERE r.channel_id = ? AND r.date BETWEEN ? AND ?
              AND ({_LONG_MATCH})""",
        (cid, _iso(start), _iso(end)),
    )
    minutes = float(row.get("watch_minutes") or 0)
    return {
        "window": [_iso(start), _iso(end)],
        "watch_hours_approx": round(minutes / 60.0, 1),
        "valid_for_ypp": False,
        "note": "Aproximación desde watch_minutes; NO son horas YPP válidas.",
    }


def _ypp_confirmed(conn) -> dict:
    def _state(key: str):
        try:
            row = conn.execute(
                "SELECT value FROM system_state WHERE key = ?", (key,)
            ).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row is not None else None

    hours = _state("ypp_confirmed_hours")
    at = _state("ypp_confirmed_at")
    return {
        "scope": "global",
        "hours": hours,
        "confirmed_at": at,
        "per_channel": None,
        "warning": "carencia de medición: horas YPP por canal sin registro",
    }


def _thematic_affinity(conn, cid: int, start: date, end: date) -> dict:
    base_where = (
        f"channel_id = ? AND yt_video_id IS NOT NULL AND {_DATE_EXPR_VIDEO} "
        "BETWEEN ? AND ?"
    )
    params = (cid, _iso(start), _iso(end))

    counts = _safe_one(
        conn,
        f"""SELECT COUNT(*) n_total,
                   SUM(CASE WHEN niche_decision IS NOT NULL AND niche_decision <> ''
                            THEN 1 ELSE 0 END) n_with_decision,
                   AVG(CASE WHEN niche_fit_score IS NOT NULL
                            THEN niche_fit_score END) avg_fit,
                   MIN(niche_fit_score) min_fit,
                   MAX(niche_fit_score) max_fit
            FROM videos WHERE {base_where}""",
        params,
    )
    n_with_decision = int(counts.get("n_with_decision") or 0)
    n_total = int(counts.get("n_total") or 0)

    decisions: dict[str, int] = {}
    try:
        for row in conn.execute(
            f"""SELECT COALESCE(NULLIF(niche_decision, ''), '(sin decisión)') d,
                       COUNT(*) n
                FROM videos WHERE {base_where}
                GROUP BY d ORDER BY n DESC""",
            params,
        ).fetchall():
            decisions[row[0]] = int(row[1])
    except sqlite3.Error:
        decisions = {}

    lowest: list[dict] = []
    try:
        for row in conn.execute(
            f"""SELECT titulo_final title, niche_fit_score, niche_decision
                FROM videos
                WHERE {base_where} AND niche_fit_score IS NOT NULL
                ORDER BY niche_fit_score ASC LIMIT 10""",
            params,
        ).fetchall():
            lowest.append(
                {
                    "title": row[0],
                    "niche_fit_score": row[1],
                    "niche_decision": row[2],
                }
            )
    except sqlite3.Error:
        lowest = []

    out = {
        "videos_in_window": n_total,
        "videos_with_decision": n_with_decision,
        "avg_fit_score": (
            round(float(counts["avg_fit"]), 3)
            if counts.get("avg_fit") is not None
            else None
        ),
        "min_fit_score": counts.get("min_fit"),
        "max_fit_score": counts.get("max_fit"),
        "decisions": decisions,
        "lowest_fit_titles": lowest,
    }
    if n_with_decision == 0:
        out["status"] = "sin datos de fit"
    else:
        out["status"] = "ok"
    return out


def _cadence(conn, cid: int, start: date, end: date) -> dict:
    longs = _safe_one(
        conn,
        f"""SELECT COUNT(*) n FROM videos
            WHERE channel_id = ? AND yt_video_id IS NOT NULL
              AND {_DATE_EXPR_VIDEO} BETWEEN ? AND ?""",
        (cid, _iso(start), _iso(end)),
    )
    shorts = _safe_one(
        conn,
        f"""SELECT COUNT(*) n FROM shorts
            WHERE channel_id = ? AND youtube_id IS NOT NULL
              AND {_DATE_EXPR_SHORT} BETWEEN ? AND ?""",
        (cid, _iso(start), _iso(end)),
    )
    return {
        "longform_published": int(longs.get("n") or 0),
        "shorts_published": int(shorts.get("n") or 0),
    }


def _channel_block(conn, channel: dict, dates: dict, end: date) -> dict:
    cid = channel["id"]
    recent_start, recent_end = dates["recent"]
    prev_start, prev_end = dates["previous"]

    def section(fn, *args):
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001 - un bloque roto no rompe el informe
            return {"error": f"sin datos: {type(exc).__name__}: {exc}"}

    recent = section(_reach_window, conn, cid, recent_start, recent_end)
    previous = section(_reach_window, conn, cid, prev_start, prev_end)
    delta = {}
    if isinstance(recent, dict) and isinstance(previous, dict) and "error" not in recent:
        for key in ("views", "impressions", "watch_minutes", "subs_net"):
            delta[key] = _delta_pct(previous.get(key), recent.get(key))

    split = {}
    for fmt in ("large", "short"):
        rec = section(_reach_window, conn, cid, recent_start, recent_end, fmt)
        pre = section(_reach_window, conn, cid, prev_start, prev_end, fmt)
        split[fmt] = {"recent": rec, "previous": pre}

    return {
        "slug": channel["slug"],
        "name": channel.get("name"),
        "channel_id": cid,
        "subscribers": section(_subs_snapshot, conn, cid, recent_start - timedelta(days=1)),
        "recent": recent,
        "previous": previous,
        "delta_pct": delta,
        "format_split": split,
        "longform_hours_365d": section(_longform_hours_365d, conn, cid, end),
        "thematic_affinity": section(
            _thematic_affinity, conn, cid, recent_start, recent_end
        ),
        "cadence": section(_cadence, conn, cid, recent_start, recent_end),
    }


def _fmt_num(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.1f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _fmt_pct(value) -> str:
    return "—" if value is None else f"{value:+.1f}%"


def _md_cell(value) -> str:
    return str(value).replace("|", "\\|")


def _build_markdown(report: dict) -> str:
    w = report["windows"]
    lines = [
        f"# Baseline experimento `{EXPERIMENT_ID}` — {report['baseline_date']}",
        "",
        "> **Alcance EXCLUSIVO: canal2, canal3, canal4 y canal5.**",
        "> Los canales nuevos (canal6+) NO participan en este experimento y no",
        "> aparecen en este informe; tienen estrategia independiente.",
        "",
        f"- Ventana reciente: **{w['recent'][0]} → {w['recent'][1]}** ({w['days']} días)",
        f"- Ventana anterior: **{w['previous'][0]} → {w['previous'][1]}**",
        f"- Generado: {report['generated_at']} · solo lectura, 0 cuota",
        "",
        f"**YPP:** {report['ypp']['warning']} (alcance {report['ypp']['scope']}).",
        "",
        "## Comparación por canal",
        "",
        "| Canal | Subs (ahora) | Subs (pre) | Vistas (ant.) | Vistas (rec.) | Δ vistas | "
        "Impr. (rec.) | CTR pond. | Min. vistos (rec.) | Subs netos (rec.) | Largos | Shorts |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for c in report["channels"]:
        rec = c.get("recent") or {}
        prev = c.get("previous") or {}
        subs = c.get("subscribers") or {}
        cad = c.get("cadence") or {}
        if "error" in rec or "error" in prev:
            lines.append(
                f"| {_md_cell(c['name'])} | — | — | — | — | — | — | — | — | — | — | — |"
            )
            continue
        lines.append(
            "| {name} | {snow} | {spre} | {pv} | {rv} | {dv} | {ri} | {ctr} | {wm} | "
            "{sn} | {l} | {s} |".format(
                name=_md_cell(c["name"]),
                snow=_fmt_num(subs.get("subscribers_now")),
                spre=_fmt_num(subs.get("subscribers_pre")),
                pv=_fmt_num(prev.get("views")),
                rv=_fmt_num(rec.get("views")),
                dv=_fmt_pct(c.get("delta_pct", {}).get("views")),
                ri=_fmt_num(rec.get("impressions")),
                ctr=(
                    "—"
                    if rec.get("weighted_ctr_pct") is None
                    else f"{rec['weighted_ctr_pct']:.2f}%"
                ),
                wm=_fmt_num(rec.get("watch_minutes")),
                sn=_fmt_num(rec.get("subs_net")),
                l=_fmt_num(cad.get("longform_published")),
                s=_fmt_num(cad.get("shorts_published")),
            )
        )

    lines += ["", "## Detalle por canal", ""]
    for c in report["channels"]:
        lines += [f"### {c['name']} (`{c['slug']}`)", ""]

        subs = c.get("subscribers") or {}
        lines.append(
            f"- **Subs**: ahora {_fmt_num(subs.get('subscribers_now'))} "
            f"({subs.get('subscribers_now_at') or 's/f'}) · "
            f"~{report['windows']['days']}d antes {_fmt_num(subs.get('subscribers_pre'))} · "
            f"Δ {_fmt_num(subs.get('subscribers_delta'))}"
        )
        cad = c.get("cadence") or {}
        if "error" not in cad:
            lines.append(
                f"- **Cadencia (ventana)**: {cad.get('longform_published', 0)} largos · "
                f"{cad.get('shorts_published', 0)} shorts"
            )

        split = c.get("format_split") or {}
        for fmt, label in (("large", "Largos"), ("short", "Shorts")):
            data = split.get(fmt) or {}
            rec = data.get("recent") or {}
            prev = data.get("previous") or {}
            if "error" in rec or "error" in prev:
                lines.append(f"- **{label}**: sin datos")
                continue
            ctr = rec.get("weighted_ctr_pct")
            lines.append(
                f"- **{label}**: {rec.get('videos', 0)} vídeos · "
                f"{_fmt_num(rec.get('views'))} vistas (ant. {_fmt_num(prev.get('views'))}) · "
                f"{_fmt_num(rec.get('impressions'))} impr. · "
                f"CTR {'—' if ctr is None else f'{ctr:.2f}%'} · "
                f"{_fmt_num(rec.get('watch_minutes'))} min · "
                f"subs netos {_fmt_num(rec.get('subs_net'))}"
            )

        hours = c.get("longform_hours_365d") or {}
        if "error" not in hours:
            lines.append(
                f"- **Horas largos 365d (≈)**: {_fmt_num(hours.get('watch_hours_approx'))} h "
                f"— NO son horas YPP válidas"
            )

        thematic = c.get("thematic_affinity") or {}
        if "error" in thematic:
            lines.append(f"- **Afinidad temática**: {thematic['error']}")
        elif thematic.get("status") == "sin datos de fit":
            lines.append("- **Afinidad temática**: sin datos de fit en la ventana")
        else:
            decisions = thematic.get("decisions") or {}
            dec_txt = ", ".join(f"{k}: {v}" for k, v in decisions.items()) or "—"
            lines.append(
                f"- **Afinidad temática**: {thematic.get('videos_with_decision')} de "
                f"{thematic.get('videos_in_window')} vídeos con decisión · "
                f"fit medio {_fmt_num(thematic.get('avg_fit_score'))} · {dec_txt}"
            )
            lowest = thematic.get("lowest_fit_titles") or []
            if lowest:
                lines.append("")
                lines.append("| Título (menor fit) | Fit | Decisión |")
                lines.append("|---|---:|---|")
                for item in lowest:
                    lines.append(
                        f"| {_md_cell((item.get('title') or '—')[:70])} | "
                        f"{_fmt_num(item.get('niche_fit_score'))} | "
                        f"{_md_cell(item.get('niche_decision') or '—')} |"
                    )
        lines.append("")

    lines += [
        "## Límites del baseline",
        "",
        "- Solo métricas descriptivas: no se aplica ninguna intervención.",
        "- Las horas de largos se aproximan con `watch_minutes`; no equivalen a "
        "horas YPP válidas.",
        "- Las horas YPP confirmadas son hoy globales y están vacías; no hay "
        "registro por canal.",
        "- `video_reach_daily` puede no cubrir días sin impresiones; la ausencia "
        "de impresiones no equivale a CTR 0.",
        "",
        report["scope_note"],
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--end", default=None, help="Último día de la ventana (YYYY-MM-DD)")
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--json", action="store_true", help="Imprimir JSON por stdout")
    args = ap.parse_args()

    try:
        conn = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1")
    except sqlite3.Error as exc:
        print(f"ERROR de conexión a la BD: {exc}")
        return 1

    try:
        quality = {}
        try:
            row = conn.execute(
                "SELECT MIN(date) first, MAX(date) last FROM video_reach_daily"
            ).fetchone()
            quality = {"first_date": row[0] if row else None, "last_date": row[1] if row else None}
        except sqlite3.Error:
            quality = {"first_date": None, "last_date": None}

        if args.end:
            end = date.fromisoformat(args.end)
        elif quality.get("last_date"):
            end = date.fromisoformat(quality["last_date"])
        else:
            end = date.today()

        dates = _window_dates(end, max(1, args.days))

        channels_by_slug: dict[str, dict] = {}
        try:
            for row in conn.execute(
                "SELECT id, slug, name FROM channels ORDER BY id"
            ).fetchall():
                channels_by_slug[str(row["slug"]).strip().lower()] = dict(row)
        except sqlite3.Error:
            channels_by_slug = {}

        channel_reports = []
        for slug in participants():
            channel = channels_by_slug.get(slug)
            if channel is None:
                channel_reports.append(
                    {
                        "slug": slug,
                        "name": slug,
                        "channel_id": None,
                        "error": "sin datos: canal no encontrado en la BD",
                    }
                )
                continue
            channel_reports.append(_channel_block(conn, channel, dates, end))

        try:
            ypp = _ypp_confirmed(conn)
        except Exception as exc:  # noqa: BLE001
            ypp = {
                "scope": "global",
                "hours": None,
                "confirmed_at": None,
                "per_channel": None,
                "warning": f"carencia de medición: horas YPP por canal sin registro "
                f"({type(exc).__name__})",
            }
    finally:
        conn.close()

    report = {
        "experiment_id": EXPERIMENT_ID,
        "scope": "canal2-5",
        "scope_note": (
            "Experimento exclusivo de canal2-5. Los canales nuevos (canal6+) "
            "están excluidos por defecto y tienen estrategia independiente."
        ),
        "baseline_date": _iso(end),
        "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "windows": {
            "recent": [_iso(dates["recent"][0]), _iso(dates["recent"][1])],
            "previous": [_iso(dates["previous"][0]), _iso(dates["previous"][1])],
            "days": dates["days"],
        },
        "data_quality": quality,
        "participant_slugs": sorted(EXPERIMENT_SLUGS),
        "ypp": ypp,
        "channels": channel_reports,
    }

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _iso(end)
    json_path = out_dir / f"growth-experiment-baseline-{stamp}.json"
    md_path = out_dir / f"growth-experiment-baseline-{stamp}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    md_path.write_text(_build_markdown(report))

    print(f"JSON: {json_path}")
    print(f"Markdown: {md_path}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
