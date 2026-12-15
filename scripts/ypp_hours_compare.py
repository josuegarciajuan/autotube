#!/usr/bin/env python3
"""Compara horas de largos públicos (aprox. Analytics) vs última lectura de Studio.

Solo lectura (SQLite en modo ``ro``). Calcula para canal2-5 las horas de largos
públicos de los últimos N días (por defecto 365) sumando ``watch_minutes`` de
``video_reach_daily`` restringido a vídeos long-form de ``videos`` (excluye
Shorts) y las compara con la última cifra de YouTube Studio si existe
(``system_state['studio_stats_<slug>']`` o el estado del experimento).

Uso:
    python3 scripts/ypp_hours_compare.py
    python3 scripts/ypp_hours_compare.py --days 365 --json

Limitaciones (se imprimen en la salida):
  * ``video_reach_daily.watch_minutes`` viene del Reporting API/Analytics y es
    una aproximación operativa (puede incluir tráfico no público o lag de
    informes); NO son las "horas públicas válidas" del YPP.
  * Studio es la única fuente válida para YPP; YouTube puede tardar horas/días
    en actualizar su pantalla de monetización.
  * El delta sirve para validar si Analytics reproduce (o no) la cifra de
    Studio cuando el operador la consiga.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SLUGS = ("canal2", "canal3", "canal4", "canal5")
STALE_DAYS = 14


def _db_path() -> str:
    if os.getenv("DATABASE_PATH"):
        return os.environ["DATABASE_PATH"]
    try:
        from config.settings import DATABASE_PATH
        return str(DATABASE_PATH)
    except Exception:  # noqa: BLE001
        return str(ROOT / "autotube.db")


def _connect_ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip().replace(" ", "T", 1)
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _analytics_hours(conn: sqlite3.Connection, days: int) -> dict:
    out: dict[str, float | None] = {slug: None for slug in SLUGS}
    try:
        rows = conn.execute(
            """SELECT c.slug AS slug,
                      COALESCE(SUM(r.watch_minutes), 0) AS minutes,
                      COUNT(*) AS rows_n
               FROM video_reach_daily r
               JOIN videos v ON v.yt_video_id = r.yt_video_id
                            AND v.channel_id = r.channel_id
               JOIN channels c ON c.id = r.channel_id
               WHERE r.date >= date('now', ?)
                 AND c.slug IN ('canal2','canal3','canal4','canal5')
               GROUP BY c.slug""",
            (f"-{int(days)} days",),
        ).fetchall()
        for r in rows:
            out[r["slug"]] = round(float(r["minutes"] or 0) / 60.0, 1)
    except sqlite3.Error as exc:
        return {"error": str(exc), "by_channel": out}
    return {"error": None, "by_channel": out}


def _studio_entry(conn: sqlite3.Connection, slug: str) -> dict | None:
    try:
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = ?",
            (f"studio_stats_{slug}",),
        ).fetchone()
        if row and row["value"]:
            data = json.loads(row["value"])
            if isinstance(data, dict) and data.get("hours") is not None:
                return {
                    "hours": float(data["hours"]),
                    "checked_at": data.get("checked_at"),
                    "source": data.get("source") or "studio",
                    "available": bool(data.get("available", True)),
                }
    except (sqlite3.Error, ValueError, TypeError):
        pass
    try:
        row = conn.execute(
            "SELECT value FROM system_state WHERE key = ?",
            ("growth_experiment_state_v1",),
        ).fetchone()
        if row and row["value"]:
            state = json.loads(row["value"])
            entry = ((state.get("ypp") or {}).get(slug)) or {}
            if entry.get("hours") is not None and entry.get("source") == "studio":
                return {
                    "hours": float(entry["hours"]),
                    "checked_at": entry.get("confirmed_at") or entry.get("checked_at"),
                    "source": "studio",
                    "available": bool(entry.get("available", True)),
                }
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return None


def compare(db_path: str | None = None, days: int = 365) -> dict:
    path = db_path or _db_path()
    now = datetime.now(timezone.utc)
    out = {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": int(days),
        "db": path,
        "analytics_source": "video_reach_daily.watch_minutes (largos en videos; aprox. Analytics/Reporting API, no YPP)",
        "channels": {},
        "limitations": [
            "watch_minutes de Analytics es aproximado y no equivale a horas públicas válidas del YPP",
            "Studio es la única fuente válida; puede tener lag de actualización",
            "sin lectura de Studio → delta no disponible",
        ],
    }
    try:
        conn = _connect_ro(path)
    except sqlite3.Error as exc:
        out["error"] = f"no se pudo abrir la BD en solo lectura: {exc}"
        return out
    try:
        analytics = _analytics_hours(conn, days)
        out["analytics_error"] = analytics.get("error")
        by_ch = analytics.get("by_channel") or {}
        for slug in SLUGS:
            a_hours = by_ch.get(slug)
            studio = _studio_entry(conn, slug)
            entry = {
                "analytics_hours": a_hours,
                "studio_hours": None,
                "studio_checked_at": None,
                "studio_available": None,
                "studio_stale": False,
                "delta_analytics_minus_studio": None,
                "delta_pct": None,
                "status": "no disponible",
            }
            if studio is not None:
                s_hours = float(studio["hours"])
                checked = studio.get("checked_at")
                dt = _parse_ts(checked)
                stale = bool(dt and (now - dt).total_seconds() > STALE_DAYS * 86400)
                entry.update({
                    "studio_hours": s_hours,
                    "studio_checked_at": checked,
                    "studio_available": studio.get("available"),
                    "studio_stale": stale,
                    "status": "comparado",
                })
                if a_hours is not None:
                    delta = round(float(a_hours) - s_hours, 1)
                    entry["delta_analytics_minus_studio"] = delta
                    entry["delta_pct"] = (
                        round(delta / s_hours * 100.0, 2) if s_hours else None
                    )
            else:
                entry["studio_note"] = "no disponible (sin lectura de Studio)"
            out["channels"][slug] = entry
    finally:
        conn.close()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--json", action="store_true", help="salida JSON")
    ap.add_argument("--db", default=None, help="ruta de la BD (por defecto DATABASE_PATH)")
    args = ap.parse_args(argv)

    data = compare(db_path=args.db, days=args.days)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0

    if data.get("error"):
        print(f"❌ {data['error']}", file=sys.stderr)
        return 2
    print(f"Ventana: últimos {data['days']} días · BD: {data['db']}")
    print(f"Fuente Analytics: {data['analytics_source']}")
    print("")
    header = f"{'canal':<8} {'Analytics(h)':>13} {'Studio(h)':>11} {'Delta(h)':>10} {'Delta%':>8}  Estado"
    print(header)
    print("-" * len(header))
    for slug, e in data["channels"].items():
        a = "-" if e["analytics_hours"] is None else f"{e['analytics_hours']:.1f}"
        s = "-" if e["studio_hours"] is None else f"{e['studio_hours']:.1f}"
        d = "-" if e["delta_analytics_minus_studio"] is None else f"{e['delta_analytics_minus_studio']:+.1f}"
        dp = "-" if e["delta_pct"] is None else f"{e['delta_pct']:+.2f}%"
        status = e["status"]
        if e["status"] == "no disponible":
            status = "no disponible (sin Studio)"
        elif e["studio_stale"]:
            status += " (Studio stale >14d)"
        print(f"{slug:<8} {a:>13} {s:>11} {d:>10} {dp:>8}  {status}")
    print("")
    print("Limitaciones:")
    for lim in data["limitations"]:
        print(f"  - {lim}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
