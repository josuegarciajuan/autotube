"""Segmented TTS synthesis for YouTube Shorts.

Synthesizes each narrative block separately with per-block voice
settings, then concatenates into a single audio file.  Ensures
the total duration fits within the 60-second Shorts limit and
that no block is silently truncated.

Replaces the monolithic ``edge-tts`` CLI call that caused stories
to be cut off mid-phrase when the text was too long.
"""

import asyncio
import logging
import os
import re
import threading
import tempfile
from pathlib import Path
from typing import Optional

import edge_tts
from pydub import AudioSegment

from pipeline.audio_utils import media_duration, trim_trailing_silence

logger = logging.getLogger(__name__)


def _run_async_in_thread(coro):
    """Run an async coroutine in a dedicated thread with its own event loop.

    This is safe to call from inside a running event loop (e.g. FastAPI/uvicorn)
    because it creates a fresh event loop in a separate OS thread.
    """
    result_container = {}
    error_container = {}

    def _target():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result_container["value"] = loop.run_until_complete(coro)
        except Exception as e:
            error_container["error"] = e
        finally:
            loop.close()

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join()

    if "error" in error_container:
        raise error_container["error"]
    return result_container["value"]

# ── constants ──────────────────────────────────────────────────

TICK_TO_MS = 10000                # 100-nanosecond ticks → milliseconds
SHORTS_MAX_DURATION_SEC = 58.0    # YouTube Shorts max = 60 s; leave 2 s buffer
MIN_WORD_COUNT = 45               # minimum words for a coherent Short (raised from 35 for more visual variety)


def coerce_short_text(value) -> str:
    """Normalise one LLM field to plain text.

    The model occasionally returns an array for a field declared as a string
    (``texto``, ``search_query_en``…).  Calling ``.strip()`` on that list used
    to abort the whole Short with ``'list' object has no attribute 'strip'``.
    Joining is lossless and keeps the content usable.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(coerce_short_text(item) for item in value if item is not None).strip()
    if isinstance(value, dict):
        return " ".join(coerce_short_text(item) for item in value.values() if item is not None).strip()
    return str(value)


def normalize_short_script(script):
    """Coerce the string fields of a Short script in place (defensive).

    Applied at the generation boundary (native + standalone) so downstream
    TTS/media code never receives list/dict values where strings are expected.
    """
    if not isinstance(script, dict):
        return script
    for key in ("tema", "titulo", "title", "hook_text"):
        if key in script and not isinstance(script.get(key), str):
            script[key] = coerce_short_text(script.get(key))
    bloques = script.get("bloques")
    if isinstance(bloques, list):
        for block in bloques:
            if not isinstance(block, dict):
                continue
            for key in ("texto", "search_query_en", "tono", "tipo", "emocion"):
                if key in block and not isinstance(block.get(key), str):
                    block[key] = coerce_short_text(block.get(key))
    return script
# Hard cap for audio safety.  Measured expressive edge-tts runs ~0.57 s/word
# (slow prosody −18..−22% + inter-block pauses), so the old 105-word cap went
# OVER 58 s (59-61 s seen in production) and the short failed AFTER synthesis.
MAX_WORD_COUNT = 92
BLOCK_PAUSE_MS = 350              # silence between narrative blocks (human rhythm)
TTS_SAFETY_MARGIN_SEC = 5.0
BASE_WORDS_PER_SECOND = 2.15      # edge-tts base speaking rate at +0%


def parse_rate_pct(rate) -> float:
    """Parse a rate in either edge-tts (``"-18%"``) or multiplier (``0.80``) form.

    Channel configs use both: ``VOICE_RATE="-10%"`` (edge-tts) and
    ``rate_base=0.80`` (Kokoro / float multiplier).  The old code only matched
    the ``%`` form, so a float like ``0.80`` was silently treated as ``0%`` and
    the word budget was overestimated (→ "Short audio too long").
    """
    import re

    text = str(rate if rate is not None else "0%").strip()
    match = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", text)
    if match:
        return float(match.group(1))
    try:
        value = float(text)
    except (TypeError, ValueError):
        return 0.0
    if 0.0 < value <= 3.0:
        return (value - 1.0) * 100.0
    return value


def voice_aware_word_budget(
    max_duration_sec: float,
    rate: str | None = None,
    block_count: int = 1,
    safety_margin_sec: float = TTS_SAFETY_MARGIN_SEC,
    prosody_floor_pct: float | None = None,
    avg_pause_ms: float | None = None,
) -> int:
    """Estimate a conservative word budget for the selected speaking rate.

    The budget reserves both end padding and inter-block pauses.  When the
    channel uses expressive prosody, pass ``prosody_floor_pct`` (the slowest
    per-tono rate, e.g. −22%) and ``avg_pause_ms`` so the estimate reflects the
    audio that will actually be produced instead of the optimistic base rate.
    This is only a pre-TTS gate; the hard duration check after synthesis remains
    authoritative.
    """
    usable = max(float(max_duration_sec) - float(safety_margin_sec), 1.0)
    rate_pct = parse_rate_pct(rate)
    if prosody_floor_pct is not None:
        try:
            rate_pct = min(rate_pct, float(prosody_floor_pct))
        except (TypeError, ValueError):
            pass
    words_per_second = max(
        0.5, BASE_WORDS_PER_SECOND * (1.0 + rate_pct / 100.0),
    )
    pause_ms = BLOCK_PAUSE_MS if avg_pause_ms is None else float(avg_pause_ms)
    pauses = max(int(block_count) - 1, 0) * (pause_ms / 1000.0)
    budget = int(max(1, (usable - pauses) * words_per_second))
    return min(MAX_WORD_COUNT, budget)


def prosody_budget_params(ch_config) -> tuple[float | None, float | None]:
    """Return ``(slowest_rate_pct, avg_pause_ms)`` for the pre-TTS budget.

    Reads the channel's ``PROSODY_PROFILES`` (per-tono) and any ``rate_*``
    entries in ``TTS_STRATEGY``.  Returns ``(None, None)`` when no prosody is
    configured, so callers fall back to the plain rate-based estimate.
    """
    rates: list[float] = []
    pauses: list[float] = []
    profiles = getattr(ch_config, "PROSODY_PROFILES", {}) or {}
    if isinstance(profiles, dict):
        for prof in profiles.values():
            if not isinstance(prof, dict):
                continue
            if prof.get("rate") is not None:
                rates.append(parse_rate_pct(prof.get("rate")))
            try:
                pauses.append(float(prof.get("pause_after_ms") or 0.0))
            except (TypeError, ValueError):
                pass
    strategy = getattr(ch_config, "TTS_STRATEGY", {}) or {}
    if isinstance(strategy, dict):
        for key, value in strategy.items():
            if str(key).startswith("rate_") and value is not None:
                rates.append(parse_rate_pct(value))
    floor = min(rates) if rates else None
    avg_pause = (sum(pauses) / len(pauses)) if pauses else None
    return floor, avg_pause


TRIM_ORDER = ["desarrollo3", "desarrollo2", "desarrollo1", "climax", "cierre", "hook"]
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+")


def _split_sentences(text: str) -> list[str]:
    """Split narration text into complete sentences (punctuation kept)."""
    return [part.strip() for part in _SENTENCE_RE.split((text or "").strip()) if part.strip()]


def _total_words(bloques: list[dict]) -> int:
    return sum(len(coerce_short_text(b.get("texto", "")).split()) for b in bloques)


def trim_blocks_sentences(
    bloques: list[dict],
    max_words: int = 90,
    min_sentences_per_block: int = 1,
    allow_word_fallback: bool = False,
    min_words_per_block: int = 5,
) -> tuple[list[dict], dict]:
    """Trim narration to ``max_words`` **without cutting sentences in half**.

    Strategy (in order):
      1. Drop the optional ``desarrollo3`` block entirely when safe.
      2. Remove complete trailing sentences from blocks in ``TRIM_ORDER``.
      3. If still over budget: mark ``needs_regeneration`` (production) or use
         the legacy word chop (tests/back-compat only).

    Returns ``(bloques, report)``; mutates ``bloques`` in place like the old
    helper did.
    """
    total_before = _total_words(bloques)
    report = {
        "initial_words": total_before,
        "final_words": total_before,
        "max_words": max_words,
        "removed_sentences": [],
        "dropped_blocks": [],
        "needs_regeneration": False,
        "word_fallback": False,
    }
    if total_before <= max_words:
        return bloques, report

    total = total_before

    # ── Phase 1: drop the optional desarrollo3 block whole ──
    # (never leave a 5-word stub of it behind).
    if total > max_words:
        for b in list(bloques):
            if b.get("tipo") != "desarrollo3":
                continue
            if len(bloques) <= 5:
                break
            words = len(coerce_short_text(b.get("texto", "")).split())
            if total - words >= MIN_WORD_COUNT:
                total -= words
                report["dropped_blocks"].append(
                    {"tipo": "desarrollo3", "words": words,
                     "texto": coerce_short_text(b.get("texto", ""))[:80]}
                )
                bloques.remove(b)
            break

    # ── Phase 2: remove complete trailing sentences ──
    for block_type in TRIM_ORDER:
        if total <= max_words:
            break
        for b in bloques:
            if total <= max_words:
                break
            if b.get("tipo") != block_type:
                continue
            sentences = _split_sentences(coerce_short_text(b.get("texto", "")))
            while total > max_words and len(sentences) > min_sentences_per_block:
                removed = sentences.pop()
                removed_words = len(removed.split())
                total -= removed_words
                report["removed_sentences"].append(
                    {"tipo": block_type, "texto": removed[:120],
                     "words": removed_words}
                )
            if sentences:
                b["texto"] = " ".join(sentences).strip()

    # ── Phase 3: legacy word fallback (only when explicitly allowed) ──
    if total > max_words and allow_word_fallback:
        report["word_fallback"] = True
        words_to_remove = total - max_words
        for block_type in TRIM_ORDER:
            if words_to_remove <= 0:
                break
            for b in bloques:
                if words_to_remove <= 0:
                    break
                if b.get("tipo") != block_type:
                    continue
                words = coerce_short_text(b.get("texto", "")).split()
                if len(words) > min_words_per_block:
                    remove = min(words_to_remove, len(words) - min_words_per_block)
                    b["texto"] = " ".join(words[: len(words) - remove])
                    words_to_remove -= remove
        total = _total_words(bloques)

    report["final_words"] = total
    report["needs_regeneration"] = total > max_words
    if report["needs_regeneration"]:
        logger.warning(
            "Sentence-aware trim could not reach %d words (%d left) — "
            "the script must be regenerated (never cut mid-sentence)",
            max_words, total,
        )
    else:
        logger.info(
            "Trimmed short script (sentences): %d → %d words (budget %d, "
            "%d sentence(s) removed, %d block(s) dropped)",
            total_before, total, max_words,
            len(report["removed_sentences"]), len(report["dropped_blocks"]),
        )
    return bloques, report


def trim_blocks_to_word_budget(
    bloques: list[dict],
    max_words: int = 90,
    min_words_per_block: int = 5,
) -> list[dict]:
    """Backwards-compatible wrapper used by tests/legacy callers.

    Production short paths use :func:`prepare_short_script`, which keeps
    sentence integrity and requests regeneration instead of word-chopping.
    """
    result, _report = trim_blocks_sentences(
        bloques,
        max_words=max_words,
        allow_word_fallback=True,
        min_words_per_block=min_words_per_block,
    )
    return result


# Fallback per-block voice settings when channel config has none
_DEFAULT_RATES: dict[str, str] = {
    "hook":        "-5%",
    "desarrollo1": "-10%",
    "desarrollo2": "-10%",
    "desarrollo3": "-10%",
    "climax":      "-15%",
    "cierre":      "-5%",
    "subscribe_cta": "-5%",
}
_DEFAULT_PITCHES: dict[str, str] = {
    "climax": "+2Hz",
    "subscribe_cta": "+0Hz",
}


# ── helpers ────────────────────────────────────────────────────


def _ms_to_srt_time(ms: float) -> str:
    hours   = int(ms // 3_600_000)
    minutes = int((ms % 3_600_000) // 60_000)
    seconds = int((ms % 60_000) // 1000)
    millis  = int(ms % 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _timestamps_to_srt(timestamps: list[dict]) -> str:
    """Convert word-level timestamps into SRT subtitle format."""
    if not timestamps:
        return ""

    blocks: list[dict] = []
    current_words   = [timestamps[0]["word"]]
    current_start   = timestamps[0]["start_ms"]
    current_end     = timestamps[0]["end_ms"]

    for ts in timestamps[1:]:
        gap = ts["start_ms"] - current_end
        if gap < 200 and len(" ".join(current_words)) < 42:
            current_words.append(ts["word"])
            current_end = ts["end_ms"]
        else:
            blocks.append({
                "start_ms": current_start,
                "end_ms":   current_end,
                "text":     " ".join(current_words).strip(),
            })
            current_words = [ts["word"]]
            current_start = ts["start_ms"]
            current_end   = ts["end_ms"]

    if current_words:
        blocks.append({
            "start_ms": current_start,
            "end_ms":   current_end,
            "text":     " ".join(current_words).strip(),
        })

    lines: list[str] = []
    for i, b in enumerate(blocks, 1):
        lines.append(str(i))
        lines.append(f"{_ms_to_srt_time(b['start_ms'])} --> "
                      f"{_ms_to_srt_time(b['end_ms'])}")
        lines.append(b["text"])
        lines.append("")

    return "\n".join(lines)


def _block_voice_params(
    block_type: str,
    ch_config,
) -> tuple[str, str]:
    """Return (rate, pitch) for a block type from TTS_STRATEGY config.

    Priority:
    1. ``TTS_STRATEGY.rate_{tipo}`` / ``pitch_{tipo}``
    2. ``TTS_STRATEGY.rate_base`` / ``pitch_base``
    3. ``_DEFAULT_RATES`` / ``_DEFAULT_PITCHES``
    """
    import re
    strategy = getattr(ch_config, "TTS_STRATEGY", None) or {}

    # Rate
    rate = strategy.get(f"rate_{block_type}")
    if rate is None:
        # Try stem (strip trailing digits, e.g. desarrollo1 → desarrollo)
        stem = re.sub(r'\d+$', '', block_type)
        if stem != block_type:
            rate = strategy.get(f"rate_{stem}")
    if rate is None:
        rate = strategy.get("rate_base")
    if rate is None:
        rate = _DEFAULT_RATES.get(block_type, "-10%")

    # Pitch
    pitch = strategy.get(f"pitch_{block_type}")
    if pitch is None:
        stem = re.sub(r'\d+$', '', block_type)
        if stem != block_type:
            pitch = strategy.get(f"pitch_{stem}")
    if pitch is None:
        pitch = strategy.get("pitch_base")
    if pitch is None:
        pitch = _DEFAULT_PITCHES.get(block_type, "+0Hz")

    return rate, pitch


async def _synthesize_block(
    text: str,
    voice: str,
    rate: str,
    pitch: str,
    volume: Optional[str] = None,
) -> tuple[list[bytes], list[dict]]:
    """Synthesise a single block via edge-tts WebSocket.

    Returns:
        (audio_chunks, word_timestamps) where timestamps are
        relative to the start of *this* block.
    """
    communicate = edge_tts.Communicate(
        text=text,
        voice=voice,
        rate=rate,
        pitch=pitch,
        volume=volume if volume is not None else "+0%",
        boundary="WordBoundary",
    )

    audio_chunks: list[bytes] = []
    timestamps: list[dict]   = []

    async for chunk in communicate.stream():
        chunk_type = chunk.get("type", "")

        if chunk_type == "audio":
            audio_chunks.append(chunk["data"])

        elif chunk_type == "WordBoundary":
            offset_tick   = chunk.get("offset", 0)
            duration_tick = chunk.get("duration", 0)
            word_text     = str(chunk.get("text", ""))

            start_ms = offset_tick / TICK_TO_MS
            end_ms   = (offset_tick + duration_tick) / TICK_TO_MS
            dur_ms   = duration_tick / TICK_TO_MS

            timestamps.append({
                "word":        word_text,
                "start_ms":    round(start_ms, 1),
                "end_ms":      round(end_ms, 1),
                "duration_ms": round(dur_ms, 1),
            })

    return audio_chunks, timestamps


# ── public API ─────────────────────────────────────────────────


def validate_short_script(script: dict) -> list[str]:
    """Verify that a Short script JSON is structurally sound.

    Accepts 5-8 blocks: hook, desarrollo1, desarrollo2, [desarrollo3],
    climax, cierre, [subscribe_cta]. The LLM decides how many desarrollo blocks
    to use. subscribe_cta is appended programmatically ~40% of the time.

    Returns a list of error messages (empty = valid).
    """
    errors: list[str] = []
    bloques = script.get("bloques", [])

    if not bloques:
        errors.append("No blocks in script")
        return errors

    found_types = [b.get("tipo") for b in bloques]
    n = len(found_types)

    # Must have at least 5 blocks, at most 8 (with optional subscribe_cta)
    if n < 5:
        errors.append(f"Expected 5-8 blocks, got {n} (too few)")
    if n > 8:
        errors.append(f"Expected 5-8 blocks, got {n} (too many)")

    # First block must be hook
    if found_types and found_types[0] != "hook":
        errors.append(f"First block must be 'hook', got '{found_types[0]}'")

    # Last block must be cierre or subscribe_cta
    if found_types and found_types[-1] not in ("cierre", "subscribe_cta"):
        errors.append(f"Last block must be 'cierre' or 'subscribe_cta', got '{found_types[-1]}'")

    # All blocks must have valid types
    valid_types = {"hook", "desarrollo1", "desarrollo2", "desarrollo3", "climax", "cierre", "subscribe_cta"}
    for b in bloques:
        tipo = b.get("tipo", "?")
        texto = coerce_short_text(b.get("texto", ""))
        if tipo not in valid_types:
            errors.append(f"Invalid block type: '{tipo}'")
        if not texto.strip():
            errors.append(f"Block '{tipo}' has empty text")

    # Check development blocks are sequential (desarrollo1 before desarrollo2 before desarrollo3)
    dev_types = [t for t in found_types if t.startswith("desarrollo")]
    if dev_types:
        for i, t in enumerate(dev_types):
            expected = f"desarrollo{i+1}"
            if t != expected:
                errors.append(f"Development blocks must be sequential: expected '{expected}', got '{t}'")

    total_words = len(
        " ".join(coerce_short_text(b.get("texto", "")) for b in bloques).split()
    )
    if total_words < MIN_WORD_COUNT:
        errors.append(f"Script too short: {total_words} words (min {MIN_WORD_COUNT})")
    if total_words > MAX_WORD_COUNT:
        errors.append(f"Script too long: {total_words} words (max {MAX_WORD_COUNT})")

    return errors


def _fail_on_block_error() -> bool:
    """True = a failed TTS block aborts the Short (never publish missing audio)."""
    try:
        from config.settings import TTS_FAIL_ON_BLOCK_ERROR
        return bool(TTS_FAIL_ON_BLOCK_ERROR)
    except Exception:  # noqa: BLE001
        return True


def prepare_short_script(
    script: dict,
    ch_config,
    max_words: Optional[int] = None,
) -> tuple[dict, list[str], dict]:
    """Normalise + sentence-aware trim + validate a Short script.

    Single entry point for every Short producer (scheduler, standalone, native,
    API/manual, planning) so they all share the same prosody-aware budget and
    never chop words mid-sentence.
    """
    script = normalize_short_script(script)
    bloques = script.get("bloques")
    if not isinstance(bloques, list):
        bloques = []
        script["bloques"] = bloques

    if max_words is None:
        rate = (getattr(ch_config, "TTS_STRATEGY", {}) or {}).get("rate_base", "0%")
        floor, avg_pause = prosody_budget_params(ch_config)
        max_words = voice_aware_word_budget(
            getattr(ch_config, "SHORTS_MAX_DURATION_SEC", SHORTS_MAX_DURATION_SEC),
            rate=rate,
            block_count=max(len(bloques), 1),
            prosody_floor_pct=floor,
            avg_pause_ms=avg_pause,
        )

    bloques, report = trim_blocks_sentences(
        bloques, max_words=max_words, allow_word_fallback=False,
    )
    script["bloques"] = bloques
    errors = validate_short_script(script)
    report["errors"] = errors
    return script, errors, report


def _force_kokoro_config(ch_config):
    """Devuelve una copia de ``ch_config`` con ``TTS_ENGINE='kokoro'``.

    Se usa para forzar la rama Kokoro como fallback cuando edge-tts falla.
    Copia los atributos a un SimpleNamespace (los configs son módulos/namespaces
    de solo lectura). Fail-open: si no se puede copiar, devuelve el original.
    """
    import types
    try:
        src = vars(ch_config) if hasattr(ch_config, "__dict__") else {}
        ns = types.SimpleNamespace()
        for k, v in src.items():
            setattr(ns, k, v)
        ns.TTS_ENGINE = "kokoro"
        return ns
    except Exception:
        return ch_config


def synthesize_shorts_blocks(
    bloques: list[dict],
    ch_config,
    output_audio_path: Path,
    output_srt_path: Path,
    voice: Optional[str] = None,
    max_duration_sec: Optional[float] = None,
    progress_cb: callable = None,
) -> dict:
    """Sintetiza un Short con el motor del canal y **fallback a Kokoro**.

    Envuelve ``_synthesize_shorts_blocks_impl``: si el motor externo (edge-tts)
    falla (p.ej. 403 de Microsoft), reintenta con Kokoro local en vez de perder
    el Short. El fallback SOLO aplica a fallos del proveedor: el error de audio
    demasiado largo se propaga sin reintentar (Kokoro daría el mismo problema).
    """
    from config.voice_resolver import resolve_channel_voice
    try:
        resolved = resolve_channel_voice(ch_config)
    except Exception:
        resolved = {"engine": "kokoro"}

    if resolved.get("engine") == "kokoro":
        result = _synthesize_shorts_blocks_impl(
            bloques, ch_config, output_audio_path, output_srt_path,
            voice=voice, max_duration_sec=max_duration_sec, progress_cb=progress_cb,
        )
    else:
        try:
            result = _synthesize_shorts_blocks_impl(
                bloques, ch_config, output_audio_path, output_srt_path,
                voice=voice, max_duration_sec=max_duration_sec, progress_cb=progress_cb,
            )
        except Exception as exc:
            if "too long" in str(exc).lower():
                raise
            logger.warning(
                "🎙️ Short TTS con edge-tts falló (%s) — fallback a Kokoro local", exc)
            result = _synthesize_shorts_blocks_impl(
                bloques, _force_kokoro_config(ch_config), output_audio_path, output_srt_path,
                voice=None, max_duration_sec=max_duration_sec, progress_cb=progress_cb,
            )

    # ── Acoustic-textual gate: duración correcta no garantiza que se haya
    # narrado cada frase. Transcribir y comparar contra los bloques reales.
    from pipeline import narration_verify as _nv
    if _nv.enabled():
        _nv.verify_audio_or_raise(
            result["audio_path"], bloques, context="short TTS",
        )
    return result


def _synthesize_shorts_blocks_impl(
    bloques: list[dict],
    ch_config,
    output_audio_path: Path,
    output_srt_path: Path,
    voice: Optional[str] = None,
    max_duration_sec: Optional[float] = None,
    progress_cb: callable = None,
) -> dict:
    """Synthesise TTS for a Short block-by-block.

    Each block gets its own ``rate`` and ``pitch`` from the
    channel's ``TTS_STRATEGY`` so the hook sounds energetic,
    the climax is dramatic, and the cierre brings closure.

    Args:
        bloques:             [{"tipo": "hook", "texto": "..."}, ...]
        ch_config:           Channel config module / namespace.
        output_audio_path:   Where to write the concatenated MP3.
        output_srt_path:     Where to write the merged SRT.
        voice:               edge-tts voice ID. If None, read from channel TTS config.
        max_duration_sec:    Hard limit on total audio length.

    Returns:
        ``{"audio_path", "srt_path", "duration_sec", "timestamps",
           "word_count"}``

    Raises:
        RuntimeError: If no blocks produced audio OR total duration
                       exceeds ``max_duration_sec``.
    """
    output_audio_path = Path(output_audio_path)
    output_srt_path   = Path(output_srt_path)
    output_audio_path.parent.mkdir(parents=True, exist_ok=True)

    # Resolve max duration from channel config (default: global constant)
    if max_duration_sec is None:
        max_duration_sec = getattr(ch_config, "SHORTS_MAX_DURATION_SEC", SHORTS_MAX_DURATION_SEC)

    # ── Dispatch: Kokoro vs edge-tts based on channel config ──
    from config.voice_resolver import resolve_channel_voice, build_tts_engine
    resolved = resolve_channel_voice(ch_config)

    if resolved["engine"] == "kokoro":
        # Use Kokoro segmented synthesis (same API as body narration)
        from pipeline.kokoro_tts import KokoroTTSEngine
        engine = build_tts_engine(ch_config)
        logger.info("🎙️ Kokoro Short TTS: %d blocks, voice=%s", len(bloques), resolved["voice"])
        audio_path_str, all_timestamps = engine.generate_segmented(
            bloques, output_path=str(output_audio_path),
            progress_cb=progress_cb,
        )
        import shutil
        shutil.move(audio_path_str, str(output_audio_path))
        srt_content = _timestamps_to_srt(all_timestamps)
        output_srt_path.write_text(srt_content, encoding="utf-8")
        # Get duration from audio file
        dur = len(AudioSegment.from_mp3(str(output_audio_path))) / 1000.0
        ts_end = (all_timestamps[-1]["end_ms"] / 1000.0) if all_timestamps else 0.0
        if ts_end and dur - ts_end > 2.0:
            logger.warning(
                "Short TTS timestamp drift (Kokoro): ts_end=%.2fs audio=%.2fs "
                "(audio will NOT be truncated; check scene ranges)",
                ts_end, dur,
            )
        total_words = len(all_timestamps)
        if dur > max_duration_sec:
            # Unload model before raising to prevent memory leak on error path
            engine.unload()
            raise RuntimeError(
                f"Short audio too long: {dur:.1f}s exceeds maximum {max_duration_sec}s."
            )
        logger.info("✅ Kokoro Short TTS done: %d words, %.1fs, %d blocks", total_words, dur, len(bloques))
        # CRITICAL: Unload the Kokoro pipeline to prevent ~1-2 GB RAM leak per Short.
        # Without this, repeated Short generations accumulate model weights in memory.
        engine.unload()
        return {
            "audio_path": str(output_audio_path),
            "srt_path": str(output_srt_path),
            "duration_sec": dur,
            "timestamps": all_timestamps,
            "word_count": total_words,
        }

    # ── Edge-tts path (existing) ──────────────────────────────

    # Use resolved voice (honours panel selection)
    if voice is None:
        voice = resolved["voice"]

    # Filter out empty blocks (coerce list/dict values defensively)
    valid = [b for b in bloques if coerce_short_text(b.get("texto", "")).strip()]
    if not valid:
        raise RuntimeError("No blocks with text to synthesise")

    temp_files: list[str]       = []
    pause_after_list: list[int] = []   # expressive pause after each block (ms)
    all_timestamps: list[dict]  = []
    cumulative_offset_ms: float = 0.0

    # Expressive narration: tono-based prosody takes precedence over TTS_STRATEGY.
    from config.voice_resolver import resolve_prosody
    _expressive = bool(getattr(ch_config, "EXPRESSIVE_NARRATION", True))
    _profiles = getattr(ch_config, "PROSODY_PROFILES", {}) or {}

    logger.info("🎙️ Segmented Short TTS: %d blocks → %s (expressive=%s)",
                len(valid), output_audio_path, _expressive and bool(_profiles))

    for i, block in enumerate(valid):
        block_type = block.get("tipo", "desarrollo")
        block_text = coerce_short_text(block.get("texto", "")).strip()
        # Normalize numbers for natural TTS pronunciation
        from pipeline.text_normalizer import normalize_numbers
        block_text = normalize_numbers(block_text)

        volume = "+0%"
        if _expressive and _profiles:
            pros = resolve_prosody(
                ch_config,
                tono=block.get("tono"),
                emocion=block.get("emocion", ""),
                tipo=block_type,
                texto=block_text,
            )
            rate, pitch = pros["rate"], pros["pitch"]
            volume = pros["volume"]
            block_pause = int(pros.get("pause_after_ms", 0) or 0) or BLOCK_PAUSE_MS
        else:
            rate, pitch = _block_voice_params(block_type, ch_config)
            block_pause = BLOCK_PAUSE_MS

        logger.info("  [%d/%d] %s | tono=%s rate=%s pitch=%s pause=%dms | %d chars",
                     i + 1, len(valid), block_type, block.get("tono"),
                     rate, pitch, block_pause, len(block_text))

        # --- attempt synthesis with per-block params ---
        audio_chunks: list[bytes] = []
        word_ts:     list[dict]   = []

        try:
            audio_chunks, word_ts = _run_async_in_thread(
                _synthesize_block(block_text, voice, rate, pitch, volume)
            )
        except Exception as exc:
            logger.warning(
                "Block [%s] failed with custom params: %s — "
                "retrying with defaults", block_type, exc
            )
            try:
                audio_chunks, word_ts = _run_async_in_thread(
                    _synthesize_block(block_text, voice, "-10%", "+0Hz")
                )
            except Exception as exc2:
                logger.error("Block [%s] retry also failed: %s", block_type, exc2)
                if _fail_on_block_error():
                    raise RuntimeError(
                        f"Block [{block_type}] TTS failed: {exc2}"
                    ) from exc2
                logger.warning("Block [%s] skipped (TTS_FAIL_ON_BLOCK_ERROR=false)", block_type)
                continue

        if not audio_chunks:
            if _fail_on_block_error():
                raise RuntimeError(f"Block [{block_type}] produced no audio")
            logger.warning("Block [%s] produced no audio — skipping (kill-switch)", block_type)
            continue

        # ── Timestamp coverage: a partial Edge stream can return audio with
        # fewer WordBoundary events, silently omitting a phrase.  Retry once
        # with default prosody and abort if the text is still not covered.
        def _coverage(_ts: list[dict]) -> float:
            from pipeline.narration_verify import wordboundary_report
            return float(wordboundary_report(block_text, _ts).get("coverage") or 0.0)

        def _covers_block(_ts: list[dict]) -> bool:
            from pipeline.narration_verify import wordboundary_report
            return bool(wordboundary_report(block_text, _ts).get("ok"))

        if not _covers_block(word_ts):
            logger.warning(
                "Block [%s] word timestamps cover only %.1f%% of the text — "
                "retrying with default prosody", block_type, _coverage(word_ts) * 100,
            )
            try:
                audio_chunks, word_ts = _run_async_in_thread(
                    _synthesize_block(block_text, voice, "-10%", "+0Hz")
                )
            except Exception as exc2:
                raise RuntimeError(
                    f"Block [{block_type}] partial TTS stream: {exc2}"
                ) from exc2
            if not _covers_block(word_ts):
                raise RuntimeError(
                    f"Block [{block_type}] word timestamps cover only "
                    f"{_coverage(word_ts):.1%} of the text — refusing partial narration"
                )
        if not audio_chunks:
            raise RuntimeError(f"Block [{block_type}] produced no audio after retry")

        # Save block audio, trim edge-tts trailing padding and measure the REAL
        # duration.  The old code advanced the cumulative offset with the last
        # WordBoundary, which excludes ~1s/block of encoder padding -> the SRT
        # and scene timeline drifted ~6s behind the audio and -shortest cut the
        # closing narration.  Never do that again.
        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        tmp.write(b"".join(audio_chunks))
        tmp.close()
        actual_dur_ms = 0
        try:
            original_seg = AudioSegment.from_mp3(tmp.name)
            block_seg = trim_trailing_silence(original_seg)
            if len(block_seg) < len(original_seg) - 100:
                block_seg.export(tmp.name, format="mp3", bitrate="192k")
                measured = media_duration(tmp.name)
                actual_dur_ms = int(measured * 1000) if measured else len(block_seg)
            else:
                actual_dur_ms = len(block_seg)
        except Exception as exc:  # noqa: BLE001 — never lose the block over a trim
            logger.warning(
                "Block [%s]: could not trim/measure audio (%s) — using word timestamps",
                block_type, exc,
            )
            actual_dur_ms = int(media_duration(tmp.name) * 1000) if media_duration(tmp.name) else 0
        if actual_dur_ms <= 0:
            actual_dur_ms = int(word_ts[-1]["end_ms"]) if word_ts else 0

        temp_files.append(tmp.name)
        pause_after_list.append(block_pause)

        # Offset timestamps and accumulate using the real audio duration.
        for ts in word_ts:
            ts["start_ms"] = round(ts["start_ms"] + cumulative_offset_ms, 1)
            ts["end_ms"]   = round(ts["end_ms"]   + cumulative_offset_ms, 1)
        all_timestamps.extend(word_ts)

        cumulative_offset_ms = round(cumulative_offset_ms + actual_dur_ms, 1)
        if i < len(valid) - 1:
            cumulative_offset_ms += block_pause

        # ── v3: progress callback per block ──
        if progress_cb is not None:
            try:
                progress_cb(i + 1, len(valid))
            except Exception:
                pass

    if not temp_files:
        raise RuntimeError("No blocks produced audio — cannot create Short")

    # ── Concatenate all MP3 segments ──────────────────────────
    logger.info("Concatenating %d audio segments with expressive pauses…",
                len(temp_files))
    combined = AudioSegment.empty()
    for i, tmp_path in enumerate(temp_files):
        combined += AudioSegment.from_mp3(tmp_path)
        # Insert silence between blocks (not after the last one)
        if i < len(temp_files) - 1:
            pause = pause_after_list[i] if i < len(pause_after_list) else BLOCK_PAUSE_MS
            combined += AudioSegment.silent(duration=pause)

    duration_sec = len(combined) / 1000.0
    combined.export(str(output_audio_path), format="mp3", bitrate="192k")
    ts_end = (all_timestamps[-1]["end_ms"] / 1000.0) if all_timestamps else 0.0
    if ts_end and duration_sec - ts_end > 2.0:
        logger.error(
            "Short TTS timestamp drift (edge): ts_end=%.2fs audio=%.2fs — "
            "scene ranges would truncate the render",
            ts_end, duration_sec,
        )
    logger.info("Exported: %s (%.1f s)", output_audio_path, duration_sec)

    # Clean temp files
    for tmp_path in temp_files:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    # ── Guard: max duration ───────────────────────────────────
    if duration_sec > max_duration_sec:
        raise RuntimeError(
            f"Short audio too long: {duration_sec:.1f}s exceeds "
            f"maximum {max_duration_sec}s. Regenerate with shorter script."
        )

    # ── Write SRT ─────────────────────────────────────────────
    srt_content = _timestamps_to_srt(all_timestamps)
    output_srt_path.write_text(srt_content, encoding="utf-8")

    total_words = len(all_timestamps)
    logger.info("✅ Short TTS done: %d words, %.1f s, %d blocks",
                total_words, duration_sec, len(temp_files))

    return {
        "audio_path":   str(output_audio_path),
        "srt_path":     str(output_srt_path),
        "duration_sec": duration_sec,
        "timestamps":   all_timestamps,
        "word_count":   total_words,
    }
