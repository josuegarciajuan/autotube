"""Persistencia SQLite del motor de ideas (tablas v79).

Acceso directo a sqlite3 con las mismas PRAGMA que el resto del proyecto.
Todas las escrituras son idempotentes (``INSERT ... ON CONFLICT``).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional


def _default_db_path() -> str:
    from config.settings import DATABASE_PATH
    return str(DATABASE_PATH)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _future_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=float(seconds))).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class IdeaStore:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or _default_db_path()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=60)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=45000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── catálogo ────────────────────────────────────────────────
    def upsert_provider(self, p: dict) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO source_providers
                   (source_key, name, source_type, connector_version, priority,
                    capabilities_json, access_policy, requires_credentials, enabled, config_json, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(source_key) DO UPDATE SET
                     name=excluded.name, source_type=excluded.source_type,
                     connector_version=excluded.connector_version, priority=excluded.priority,
                     capabilities_json=excluded.capabilities_json,
                     access_policy=excluded.access_policy,
                     requires_credentials=excluded.requires_credentials,
                     enabled=excluded.enabled, config_json=excluded.config_json,
                     updated_at=CURRENT_TIMESTAMP""",
                (p["source_key"], p.get("name", p["source_key"]), p.get("source_type"),
                 p.get("connector_version"), int(p.get("priority", 100)),
                 json.dumps(p.get("capabilities") or {}, ensure_ascii=False),
                 str(p.get("access_policy") or ""), int(bool(p.get("requires_credentials"))),
                 int(bool(p.get("enabled", True))),
                 json.dumps(p.get("config") or {}, ensure_ascii=False)),
            )

    def upsert_target(self, t: dict) -> None:
        with self.connect() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info('source_targets')")}
            ch_json = json.dumps(t.get("channels") or [], ensure_ascii=False)
            if "channels_json" in cols:
                conn.execute(
                    """INSERT INTO source_targets
                       (source_key, target_key, label, base_url, params_json, language, country,
                        themes_json, interval_minutes, max_pages, max_items, enabled, status,
                        suspend_reason, terms_reviewed_at, channels_json, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(source_key, target_key) DO UPDATE SET
                         label=excluded.label, base_url=excluded.base_url, params_json=excluded.params_json,
                         language=excluded.language, country=excluded.country, themes_json=excluded.themes_json,
                         interval_minutes=excluded.interval_minutes, max_pages=excluded.max_pages,
                         max_items=excluded.max_items, enabled=excluded.enabled, status=excluded.status,
                         suspend_reason=excluded.suspend_reason, terms_reviewed_at=excluded.terms_reviewed_at,
                         channels_json=excluded.channels_json, updated_at=CURRENT_TIMESTAMP""",
                    (t["source_key"], t["target_key"], t.get("label", t["target_key"]),
                     t.get("base_url"), json.dumps(t.get("params") or {}, ensure_ascii=False),
                     t.get("language"), t.get("country"),
                     json.dumps(t.get("themes") or [], ensure_ascii=False),
                     int(t.get("interval_minutes", 180) or 180), int(t.get("max_pages", 2) or 2),
                     int(t.get("max_items", 30) or 30), int(bool(t.get("enabled", False))),
                     t.get("status", "UNVERIFIED"), t.get("suspend_reason"),
                     t.get("terms_reviewed_at"), ch_json),
                )
            else:
                conn.execute(
                    """INSERT INTO source_targets
                       (source_key, target_key, label, base_url, params_json, language, country,
                        themes_json, interval_minutes, max_pages, max_items, enabled, status,
                        suspend_reason, terms_reviewed_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                       ON CONFLICT(source_key, target_key) DO UPDATE SET
                         label=excluded.label, base_url=excluded.base_url, params_json=excluded.params_json,
                         language=excluded.language, country=excluded.country, themes_json=excluded.themes_json,
                         interval_minutes=excluded.interval_minutes, max_pages=excluded.max_pages,
                         max_items=excluded.max_items, enabled=excluded.enabled, status=excluded.status,
                         suspend_reason=excluded.suspend_reason, terms_reviewed_at=excluded.terms_reviewed_at,
                         updated_at=CURRENT_TIMESTAMP""",
                    (t["source_key"], t["target_key"], t.get("label", t["target_key"]),
                     t.get("base_url"), json.dumps(t.get("params") or {}, ensure_ascii=False),
                     t.get("language"), t.get("country"),
                     json.dumps(t.get("themes") or [], ensure_ascii=False),
                     int(t.get("interval_minutes", 180) or 180), int(t.get("max_pages", 2) or 2),
                     int(t.get("max_items", 30) or 30), int(bool(t.get("enabled", False))),
                     t.get("status", "UNVERIFIED"), t.get("suspend_reason"),
                     t.get("terms_reviewed_at")),
                )

    def set_target_enabled(self, source_key: str, target_key: str, enabled: bool,
                           status: Optional[str] = None, reason: Optional[str] = None) -> bool:
        with self.connect() as conn:
            if status is None:
                cur = conn.execute(
                    "UPDATE source_targets SET enabled=?, updated_at=CURRENT_TIMESTAMP "
                    "WHERE source_key=? AND target_key=?", (int(enabled), source_key, target_key))
            else:
                cur = conn.execute(
                    "UPDATE source_targets SET enabled=?, status=?, suspend_reason=?, "
                    "updated_at=CURRENT_TIMESTAMP WHERE source_key=? AND target_key=?",
                    (int(enabled), status, reason, source_key, target_key))
            return cur.rowcount > 0

    def set_target_channels(self, source_key: str, target_key: str, channels: list[str]) -> None:
        with self.connect() as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info('source_targets')")}
            if "channels_json" not in cols:
                return
            conn.execute(
                "UPDATE source_targets SET channels_json=?, updated_at=CURRENT_TIMESTAMP "
                "WHERE source_key=? AND target_key=?",
                (json.dumps(list(channels), ensure_ascii=False), source_key, target_key))

    def list_targets(self, source_key: Optional[str] = None, enabled_only: bool = False) -> list[dict]:
        q = "SELECT * FROM source_targets WHERE 1=1"
        args: list = []
        if source_key:
            q += " AND source_key=?"
            args.append(source_key)
        if enabled_only:
            q += " AND enabled=1"
        q += " ORDER BY source_key, target_key"
        with self.connect() as conn:
            rows = conn.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["params"] = json.loads(d.pop("params_json") or "{}")
            d["themes"] = json.loads(d.pop("themes_json") or "[]")
            try:
                d["channels"] = json.loads(d.pop("channels_json", None) or "[]")
            except ValueError:
                d["channels"] = []
            out.append(d)
        return out

    # ── health ──────────────────────────────────────────────────
    def get_health(self, source_key: str, target_key: str = "") -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_health WHERE source_key=? AND target_key=?",
                (source_key, target_key)).fetchone()
        return dict(row) if row else None

    def set_health(self, source_key: str, target_key: str, *, status: str, ok: bool,
                   error_code: Optional[str] = None, error_message: Optional[str] = None,
                   retry_after: Optional[float] = None, useful: bool = False,
                   open_breaker_after: int = 5, cooldown_seconds: float = 900.0) -> dict:
        now = _now_iso()
        prev = self.get_health(source_key, target_key) or {}
        failures = 0 if ok else int(prev.get("consecutive_failures") or 0) + 1
        breaker = "CLOSED" if ok else str(prev.get("breaker_state") or "CLOSED")
        cooldown_until = None
        if not ok and status in ("BLOCKED", "AUTH_REQUIRED", "MISCONFIGURED", "DISABLED"):
            breaker = "OPEN"  # suspensión preventiva: requiere revisión, nunca HALF_OPEN auto
        elif not ok and retry_after:
            cooldown_until = _future_iso(retry_after)
            if status in ("RATE_LIMITED", "QUOTA_EXHAUSTED"):
                breaker = "OPEN"
        elif not ok and failures >= open_breaker_after:
            breaker = "OPEN"
            cooldown_until = _future_iso(cooldown_seconds)
        fields = {
            "status": status,
            "last_success_at": now if ok else prev.get("last_success_at"),
            "last_failure_at": prev.get("last_failure_at") if ok else now,
            "last_useful_at": now if useful else prev.get("last_useful_at"),
            "consecutive_failures": failures,
            "cooldown_until": cooldown_until,
            "breaker_state": breaker,
            "last_error_code": None if ok else error_code,
            "last_error_message": None if ok else (error_message or "")[:300],
            "updated_at": now,
        }
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO source_health
                   (source_key, target_key, status, last_success_at, last_failure_at, last_useful_at,
                    consecutive_failures, cooldown_until, breaker_state, last_error_code,
                    last_error_message, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(source_key, target_key) DO UPDATE SET
                     status=excluded.status, last_success_at=excluded.last_success_at,
                     last_failure_at=excluded.last_failure_at, last_useful_at=excluded.last_useful_at,
                     consecutive_failures=excluded.consecutive_failures,
                     cooldown_until=excluded.cooldown_until, breaker_state=excluded.breaker_state,
                     last_error_code=excluded.last_error_code,
                     last_error_message=excluded.last_error_message, updated_at=excluded.updated_at""",
                (source_key, target_key, fields["status"], fields["last_success_at"],
                 fields["last_failure_at"], fields["last_useful_at"], failures, cooldown_until,
                 breaker, fields["last_error_code"], fields["last_error_message"], now),
            )
        return fields

    def list_health(self) -> list[dict]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM source_health ORDER BY source_key, target_key").fetchall()]

    def health_allows(self, source_key: str, target_key: str) -> tuple[bool, str]:
        """¿Se puede ejecutar? (breaker CLOSED u cooldown vencido). Los estados manuales no."""
        h = self.get_health(source_key, target_key)
        if not h:
            return True, ""
        if h.get("status") in ("BLOCKED", "AUTH_REQUIRED", "MISCONFIGURED", "DISABLED"):
            return False, f"{h['status']}: {h.get('last_error_message') or ''}"
        cd = h.get("cooldown_until")
        if cd and cd > _now_iso():
            return False, f"cooldown hasta {cd}"
        return True, ""

    # ── runs ────────────────────────────────────────────────────
    def start_run(self, run_id: str, source_key: str, target_key: str, schedule_key: str,
                  connector_version: str, mode: str, cursor_in: Optional[str],
                  deadline_at: str, config_version: str, correlation_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO source_runs
                   (run_id, source_key, target_key, schedule_key, connector_version, mode,
                    started_at, deadline_at, status, cursor_in, config_version, correlation_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, source_key, target_key, schedule_key, connector_version, mode,
                 _now_iso(), deadline_at, "RUNNING", cursor_in, config_version, correlation_id),
            )

    def finish_run(self, run_id: str, **fields) -> None:
        cols = {
            "finished_at": fields.get("finished_at") or _now_iso(),
            "status": fields.get("status"),
            "cursor_out": fields.get("cursor_out"),
            "requests": fields.get("requests", 0),
            "bytes": fields.get("bytes", 0),
            "elapsed_ms": fields.get("elapsed_ms", 0),
            "http_codes_json": json.dumps(fields.get("http_codes") or []),
            "raw_count": fields.get("raw_count", 0),
            "valid_count": fields.get("valid_count", 0),
            "rejected_count": fields.get("rejected_count", 0),
            "new_count": fields.get("new_count", 0),
            "updated_count": fields.get("updated_count", 0),
            "duplicates_count": fields.get("duplicates_count", 0),
            "quota_remaining": fields.get("quota_remaining"),
            "retry_after_sec": fields.get("retry_after_sec"),
            "error_code": fields.get("error_code"),
            "error_message": fields.get("error_message"),
            "meta_json": json.dumps(fields.get("meta") or {}, ensure_ascii=False, default=str),
        }
        sets = ", ".join(f"{k}=?" for k in cols)
        with self.connect() as conn:
            conn.execute(f"UPDATE source_runs SET {sets} WHERE run_id=?",
                         [*cols.values(), run_id])

    def get_run(self, run_id: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM source_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def last_success_schedule(self, source_key: str, target_key: str) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT finished_at FROM source_runs
                   WHERE source_key=? AND target_key=? AND status IN ('SUCCESS','SUCCESS_EMPTY','PARTIAL')
                   ORDER BY started_at DESC LIMIT 1""",
                (source_key, target_key)).fetchone()
        return row[0] if row else None

    def recent_runs(self, limit: int = 50) -> list[dict]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM source_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()]

    # ── http cache ──────────────────────────────────────────────
    def cache_get(self, key: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT etag, last_modified FROM source_http_cache WHERE cache_key=?",
                (key,)).fetchone()
        return dict(row) if row else None

    def cache_set(self, key: str, meta: dict) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO source_http_cache (cache_key, etag, last_modified, updated_at)
                   VALUES (?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(cache_key) DO UPDATE SET etag=excluded.etag,
                     last_modified=excluded.last_modified, updated_at=CURRENT_TIMESTAMP""",
                (key, meta.get("etag"), meta.get("last_modified")))

    # ── items ───────────────────────────────────────────────────
    def existing_external_ids(self, source_key: str) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT external_id FROM source_items WHERE source_key=?", (source_key,)).fetchall()
        return {r[0] for r in rows}

    def upsert_item(self, item: dict, run_id: str, observed_at: str) -> tuple[int, bool, bool]:
        """Devuelve (item_id, created, changed). Idempotente por identidad."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT id, metrics_json, content_fingerprint FROM source_items
                   WHERE source_key=? AND source_instance=? AND external_id=?""",
                (item["source_key"], item.get("source_instance") or "", item["external_id"])).fetchone()
            metrics = json.dumps(item.get("metrics") or {}, ensure_ascii=False)
            raw_metrics = json.dumps(item.get("raw_metrics") or {}, ensure_ascii=False)
            if row:
                item_id = row["id"]
                changed = row["metrics_json"] != metrics or row["content_fingerprint"] != item.get("content_fingerprint")
                conn.execute(
                    """UPDATE source_items SET last_seen_at=?, observed_at=?, updated_at=?,
                       metrics_json=?, raw_metrics_json=?, metrics_available_json=?,
                       source_tags_json=?, provider_metadata_json=?, content_fingerprint=?,
                       source_run_id=? WHERE id=?""",
                    (item.get("last_seen_at") or observed_at, observed_at,
                     item.get("updated_at"), metrics, raw_metrics,
                     json.dumps(item.get("metrics_available") or []),
                     json.dumps(item.get("source_tags") or [], ensure_ascii=False),
                     json.dumps(item.get("provider_metadata") or {}, ensure_ascii=False),
                     item.get("content_fingerprint"), run_id, item_id))
                created = False
            else:
                cur = conn.execute(
                    """INSERT INTO source_items
                       (source_key, source_instance, external_id, canonical_url, external_url,
                        content_type, title, description, language, published_at, updated_at,
                        first_seen_at, last_seen_at, observed_at, community_key, source_category,
                        source_tags_json, metrics_json, raw_metrics_json, metrics_available_json,
                        rights_policy, access_method, flags_json, source_run_id,
                        content_fingerprint, provider_metadata_json, first_run_id, schema_version)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (item["source_key"], item.get("source_instance") or "", item["external_id"],
                     item.get("canonical_url"), item.get("external_url"), item.get("content_type"),
                     item.get("title"), item.get("description"), item.get("language"),
                     item.get("published_at"), item.get("updated_at"),
                     item.get("first_seen_at") or observed_at, item.get("last_seen_at") or observed_at,
                     observed_at, item.get("community_key"), item.get("source_category"),
                     json.dumps(item.get("source_tags") or [], ensure_ascii=False), metrics,
                     raw_metrics, json.dumps(item.get("metrics_available") or []),
                     item.get("rights_policy"), item.get("access_method"),
                     json.dumps(item.get("flags") or []), run_id,
                     item.get("content_fingerprint"),
                     json.dumps(item.get("provider_metadata") or {}, ensure_ascii=False),
                     run_id, int(item.get("schema_version") or 1)))
                item_id = cur.lastrowid
                created = True
                changed = True
            conn.execute(
                """INSERT OR IGNORE INTO source_item_observations
                   (item_id, observed_at, run_id, metrics_json, provider_rank, status)
                   VALUES (?,?,?,?,?,?)""",
                (item_id, observed_at, run_id, metrics,
                 (item.get("metrics") or {}).get("provider_rank"), "observed"))
        return item_id, created, changed

    def set_item_cluster(self, item_id: int, cluster_id: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE source_items SET cluster_id=? WHERE id=?", (cluster_id, item_id))

    def items_for_cluster(self, cluster_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM source_items WHERE cluster_id=?", (cluster_id,)).fetchall()
        return [dict(r) for r in rows]

    # ── clusters ────────────────────────────────────────────────
    def upsert_cluster(self, cluster_key: str, label: str, keywords: list[str],
                       source_family: str) -> int:
        now = _now_iso()
        with self.connect() as conn:
            row = conn.execute("SELECT id, source_families_json FROM topic_clusters WHERE cluster_key=?",
                               (cluster_key,)).fetchone()
            if row:
                fams = json.loads(row["source_families_json"] or "[]")
                if source_family and source_family not in fams:
                    fams.append(source_family)
                conn.execute(
                    """UPDATE topic_clusters SET label=?, keywords_json=?, source_families_json=?,
                       last_seen_at=?, item_count=item_count+1 WHERE id=?""",
                    (label, json.dumps(keywords, ensure_ascii=False), json.dumps(fams),
                     now, row["id"]))
                return row["id"]
            cur = conn.execute(
                """INSERT INTO topic_clusters (cluster_key, label, keywords_json,
                   source_families_json, first_seen_at, last_seen_at, item_count)
                   VALUES (?,?,?,?,?,?,1)""",
                (cluster_key, label, json.dumps(keywords, ensure_ascii=False),
                 json.dumps([source_family] if source_family else []), now, now))
            return cur.lastrowid

    def get_cluster(self, cluster_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM topic_clusters WHERE id=?", (cluster_id,)).fetchone()
        return dict(row) if row else None

    # ── ideas ───────────────────────────────────────────────────
    def upsert_idea(self, idea: dict) -> int:
        now = _now_iso()
        with self.connect() as conn:
            row = conn.execute(
                """SELECT id, status FROM idea_candidates
                   WHERE channel_id=? AND fingerprint=? AND format=?""",
                (idea.get("channel_id"), idea.get("fingerprint"), idea.get("format", "long"))).fetchone()
            if row and row["status"] not in ("SCORED", "REJECTED"):
                return row["id"]
            if row:
                # re-puntuación de una idea no consumida (SCORED/REJECTED)
                conn.execute(
                    """UPDATE idea_candidates SET cluster_id=?, source_key=?, title=?, premise=?,
                       angle=?, summary=?, theme=?, subtheme=?, language_output=?, language_source=?,
                       kind=?, working_title=?, dossier_json=?, features_json=?, score=?,
                       score_version=?, score_coverage=?, explanation_json=?, status=?,
                       reject_reason=?, config_version=?, expiry_at=?,
                       updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (idea.get("cluster_id"), idea.get("source_key"), idea.get("title"),
                     idea.get("premise"), idea.get("angle"), idea.get("summary"), idea.get("theme"),
                     idea.get("subtheme"), idea.get("language_output"), idea.get("language_source"),
                     idea.get("kind", "evergreen"), idea.get("working_title"),
                     json.dumps(idea.get("dossier") or {}, ensure_ascii=False),
                     json.dumps(idea.get("features") or {}, ensure_ascii=False),
                     idea.get("score"), idea.get("score_version"), idea.get("score_coverage"),
                     json.dumps(idea.get("explanation") or {}, ensure_ascii=False),
                     idea.get("status", "SCORED"), idea.get("reject_reason"),
                     idea.get("config_version"), idea.get("expiry_at"), row["id"]))
                conn.execute("DELETE FROM idea_source_links WHERE idea_id=?", (row["id"],))
                conn.execute(
                    "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                    (row["id"], row["status"], idea.get("status", "SCORED"), "rescored"))
                return row["id"]
            cur = conn.execute(
                """INSERT INTO idea_candidates
                   (channel_id, cluster_id, format, source_key, title, premise, angle, summary,
                    theme, subtheme, language_output, language_source, kind, working_title,
                    dossier_json, features_json, score, score_version, score_coverage,
                    explanation_json, status, reject_reason, fingerprint, config_version,
                    first_seen_at, expiry_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (idea.get("channel_id"), idea.get("cluster_id"), idea.get("format", "long"),
                 idea.get("source_key"), idea.get("title"), idea.get("premise"), idea.get("angle"),
                 idea.get("summary"), idea.get("theme"), idea.get("subtheme"),
                 idea.get("language_output"), idea.get("language_source"),
                 idea.get("kind", "evergreen"), idea.get("working_title"),
                 json.dumps(idea.get("dossier") or {}, ensure_ascii=False),
                 json.dumps(idea.get("features") or {}, ensure_ascii=False),
                 idea.get("score"), idea.get("score_version"), idea.get("score_coverage"),
                 json.dumps(idea.get("explanation") or {}, ensure_ascii=False),
                 idea.get("status", "SCORED"), idea.get("reject_reason"), idea.get("fingerprint"),
                 idea.get("config_version"), idea.get("first_seen_at") or now,
                 idea.get("expiry_at"), now))
            idea_id = cur.lastrowid
            conn.execute(
                "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                (idea_id, None, idea.get("status", "SCORED"), idea.get("reject_reason") or "created"))
        return idea_id

    def link_idea_source(self, idea_id: int, source_item_id: int, contribution: str, source_key: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO idea_source_links (idea_id, source_item_id, contribution, source_key)
                   VALUES (?,?,?,?)""", (idea_id, source_item_id, contribution, source_key))

    def get_idea(self, idea_id: int) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM idea_candidates WHERE id=?", (idea_id,)).fetchone()
        return dict(row) if row else None

    def transition_idea(self, idea_id: int, from_state: Optional[str], to_state: str,
                        reason: str = "") -> bool:
        with self.connect() as conn:
            if from_state is None:
                cur = conn.execute(
                    "UPDATE idea_candidates SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=?",
                    (to_state, idea_id, to_state))
                # not a transition; return True if exists
                return conn.execute("SELECT 1 FROM idea_candidates WHERE id=?", (idea_id,)).fetchone() is not None
            cur = conn.execute(
                "UPDATE idea_candidates SET status=?, reject_reason=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=?",
                (to_state, reason or None, idea_id, from_state))
            if cur.rowcount > 0:
                conn.execute(
                    "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                    (idea_id, from_state, to_state, reason))
                return True
        return False

    def list_ideas(self, channel_id: Optional[int] = None, status: Optional[str] = None,
                   limit: int = 100) -> list[dict]:
        q = "SELECT * FROM idea_candidates WHERE 1=1"
        args: list = []
        if channel_id is not None:
            q += " AND channel_id=?"
            args.append(channel_id)
        if status:
            q += " AND status=?"
            args.append(status)
        q += " ORDER BY score DESC, id DESC LIMIT ?"
        args.append(limit)
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(q, args).fetchall()]
        for r in rows:
            for k in ("dossier_json", "features_json", "explanation_json"):
                try:
                    r[k[:-5]] = json.loads(r.get(k) or "{}")
                except ValueError:
                    r[k[:-5]] = {}
        return rows

    def add_state_history(self, idea_id: int, from_state: str, to_state: str, reason: str = "") -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO idea_state_history (idea_id, from_state, to_state, reason) VALUES (?,?,?,?)",
                (idea_id, from_state, to_state, reason))

    def add_claim(self, idea_id: int, claim_id: str, status: str, summary: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO idea_claims (idea_id, claim_id, status, summary) VALUES (?,?,?,?)",
                (idea_id, claim_id, status, summary))

    def add_evidence(self, idea_id: int, ev: dict) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO idea_evidence (idea_id, reference_id, url, publisher, accessed_at,
                   reference_type, supports_claim_ids_json, limitations_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (idea_id, ev.get("reference_id"), ev.get("url"), ev.get("publisher"),
                 ev.get("accessed_at"), ev.get("reference_type", "secondary"),
                 json.dumps(ev.get("supports_claim_ids") or []),
                 json.dumps(ev.get("limitations") or [])))

    def idea_links(self, idea_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT l.contribution, l.source_key, i.* FROM idea_source_links l
                   JOIN source_items i ON i.id = l.source_item_id WHERE l.idea_id=?""",
                (idea_id,)).fetchall()
        return [dict(r) for r in rows]


    # ── estado simple (budget LLM, contadores) ──────────────────
    def get_state(self, key: str, default=None):
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM system_state WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        return row[0]

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO system_state (key, value, updated_at) VALUES (?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
                (key, str(value)))


def migrate_v79(db_path: str | None = None) -> None:
    """Ejecuta la migración v79 de forma aislada (tests/CLI)."""
    from database.db_extended import _migrate_v79
    import logging
    path = db_path or _default_db_path()
    conn = sqlite3.connect(path, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        _migrate_v79(conn, logging.getLogger(__name__))
    finally:
        conn.close()
