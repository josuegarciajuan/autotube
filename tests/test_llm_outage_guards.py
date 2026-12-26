"""Guards del incidente 23-26 dic 2026: LLM sin saldo/cuota.

- `note_provider_error` marca al proveedor `exhausted` al instante para que
  `factory_governor.credits_ok()` pause la fábrica sin esperar al chequeo de 4 h.
- Un guion truncado (modo emergencia) se descarta antes de renderizar en vez de
  acabar como vídeo de 60 s bloqueado por `duration_outlier`.
"""

import sqlite3

from database.db import init_db
from database.db_extended import ExtendedDatabase
from api.services import llm_credit_checker as lcc


def _db(tmp_path):
    path = tmp_path / "outage.db"
    init_db(str(path))
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS llm_credit_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT, status TEXT, balance_usd REAL,
                error_count_7d INTEGER DEFAULT 0, last_error TEXT,
                metadata_json TEXT, checked_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""
        )
        conn.commit()
    return ExtendedDatabase(str(path))


def test_is_credit_error_detects_balance_and_not_timeouts():
    assert lcc.is_credit_error("Error code: 402 - Insufficient Balance")
    assert lcc.is_credit_error("429 You have no credits remaining")
    assert lcc.is_credit_error("insufficient_quota")
    assert not lcc.is_credit_error("Request timed out")
    assert not lcc.is_credit_error("429 rate_limit_exceeded")


def test_note_provider_error_marks_openai_exhausted_immediately(tmp_path):
    db = _db(tmp_path)
    prov = lcc.note_provider_error(
        db, "gpt-4o-mini",
        "Error code: 429 - You have no credits remaining",
    )
    assert prov == "openai"
    status = lcc.get_llm_credit_status(db)
    assert status["openai"]["status"] == "exhausted"
    assert status["openai"]["has_quota"] is False


def test_note_provider_error_marks_deepseek_exhausted_immediately(tmp_path):
    db = _db(tmp_path)
    prov = lcc.note_provider_error(
        db, "deepseek:deepseek-chat",
        "Error code: 402 - {'type': 'insufficient_balance_error'}",
    )
    assert prov == "deepseek"
    assert lcc.get_llm_credit_status(db)["deepseek"]["status"] == "exhausted"


def test_note_provider_error_ignores_non_credit_errors(tmp_path):
    db = _db(tmp_path)
    assert lcc.note_provider_error(db, "deepseek:deepseek-chat", "Read timed out") is None
    assert lcc.get_llm_credit_status(db)["deepseek"] is None


def test_reject_truncated_discards_short_script():
    from pipeline.script_generator import ScriptGenerator

    class _Cfg:
        CANAL_NAME = "canal2"
        TEST_MODE = False

    gen = ScriptGenerator.__new__(ScriptGenerator)
    gen.canal_config = _Cfg()
    gen._llm_quota_error_last = "Error code: 402 Insufficient Balance"
    gen.last_failure_reason = ""

    short = {"bloques": [{"texto": " ".join(["palabra"] * 100)}]}
    assert gen._reject_truncated(short, 1500, "test") is None
    assert "LLM no disponible" in gen.last_failure_reason

    long_script = {"bloques": [{"texto": " ".join(["palabra"] * 1200)}]}
    assert gen._reject_truncated(long_script, 1500, "test") is long_script
