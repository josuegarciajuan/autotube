"""Acoustic-textual narration integrity verification (nov 2026).

Duration checks alone cannot detect a TTS block that was silently omitted or
half-rendered: the MP3 can have the expected length and still be missing a
sentence in the middle.  This module closes that gap:

1. ``ordered_coverage`` verifies that a word-timestamp stream covers every
   word of the text that was sent to the TTS engine (Edge ``WordBoundary``).
2. ``verify_audio`` transcribes the rendered MP3 with faster-whisper and aligns
   it against the expected script.  Long contiguous gaps or low coverage abort
   the job before rendering/uploading.
3. A sidecar marker (``<audio>.narration_ok.json``) records the successful
   verification so the upload gate can fail closed without re-running ASR.

Design rules:
- Never guess: a missing package/model is an explicit
  ``NarrationVerificationUnavailable`` (callers decide fail-closed).
- ASR is lenient with recognition noise (substitutions) but strict with
  *omissions*: a missing run of ``max_missing_run`` consecutive expected words
  is a failure.
- Numbers are normalized to spoken Spanish before comparing so "1935" and
  "mil novecientos treinta y cinco" are equivalent.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)


class NarrationVerificationUnavailable(RuntimeError):
    """faster-whisper (or its model) is not available."""


# ── Settings ────────────────────────────────────────────────────

def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        try:
            from config import settings as _settings
            return bool(getattr(_settings, name, default))
        except Exception:  # noqa: BLE001
            return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def enabled() -> bool:
    """Run ASR verification after TTS/render."""
    return _env_bool("NARRATION_ASR_VERIFY", True)


def required() -> bool:
    """If ASR is unavailable, abort instead of continuing unverified."""
    return _env_bool("NARRATION_ASR_REQUIRED", True)


def upload_gate_enabled() -> bool:
    """Require a valid integrity marker before dispatching an upload."""
    return _env_bool("NARRATION_INTEGRITY_GATE", True)


def _model_name() -> str:
    return os.getenv("NARRATION_ASR_MODEL", "small") or "small"


def _min_coverage() -> float:
    return float(os.getenv("NARRATION_ASR_MIN_COVERAGE", "0.93") or 0.93)


# Edge ``WordBoundary`` validation (no ASR involved, so stricter than ASR):
# a resplled token costs a fraction of coverage, an omitted phrase leaves a
# contiguous deletion run.
WB_MIN_COVERAGE = float(os.getenv("TTS_WB_MIN_COVERAGE", "0.95") or 0.95)
WB_MAX_MISSING_RUN = int(os.getenv("TTS_WB_MAX_MISSING_RUN", "3") or 3)


def _max_missing_run() -> int:
    # Word-level deletes are noisy (ASR splits "por que" ↔ "porque").
    # Primary omission detection is per-unit character coverage; this is a
    # secondary global sanity bound.
    return int(os.getenv("NARRATION_ASR_MAX_MISSING_RUN", "6") or 6)


def _escalation_model() -> str:
    """Stronger model used to re-check borderline failures (nov 2026).

    A coverage like 0.928 vs the 0.930 threshold with ZERO missing spans is
    recognition noise, not an omitted sentence. Re-transcribing with a bigger
    model before rejecting avoids retrying an audio that was complete.
    Empty value disables the escalation.
    """
    return os.getenv("NARRATION_ASR_ESCALATION_MODEL", "medium") or ""


def _escalation_margin() -> float:
    return float(os.getenv("NARRATION_ASR_ESCALATION_MARGIN", "0.05") or 0.05)


def _needs_escalation(report: dict) -> bool:
    """True only for borderline failures that look like ASR noise.

    Hard failures (a real contiguous omission run or a deep coverage drop) are
    never re-checked: that would just burn CPU and delay the abort.
    """
    if report.get("ok"):
        return False
    model = _escalation_model()
    if not model or model == _model_name():
        return False
    coverage = float(report.get("coverage") or 0.0)
    if coverage < _min_coverage() - _escalation_margin():
        return False
    if int(report.get("max_missing_run") or 0) > _max_missing_run():
        return False
    return True


def _with_escalation(audio_path, expected: Any, report: dict, *,
                     context: str) -> dict:
    """Re-transcribe with the stronger model when the failure is borderline."""
    if not _needs_escalation(report):
        return report
    previous = os.environ.get("NARRATION_ASR_MODEL")
    logger.info(
        "ASR dudoso%s (cobertura %.3f, sin huecos) — re-verificando con %s",
        f" [{context}]" if context else "", float(report.get("coverage") or 0),
        _escalation_model(),
    )
    os.environ["NARRATION_ASR_MODEL"] = _escalation_model()
    reset_model()
    try:
        return _build_report(audio_path, expected, context=f"{context} (escalado)")
    finally:
        if previous is None:
            os.environ.pop("NARRATION_ASR_MODEL", None)
        else:
            os.environ["NARRATION_ASR_MODEL"] = previous
        reset_model()


def _build_report(audio_path, expected: Any, *, context: str = "") -> dict:
    exp = expected_words(expected)
    heard = transcribe_words(audio_path)
    word_report = compare_words(exp, heard)
    unit_report = compare_units(expected, heard)
    ok = bool(word_report.get("ok") and unit_report.get("ok"))
    reasons = [
        r for r in (word_report.get("reason"), unit_report.get("reason")) if r
    ]
    report = dict(word_report)
    report.update({
        "ok": ok,
        "reason": "; ".join(reasons),
        "unit_check": unit_report,
        "context": context,
        "audio_path": str(audio_path),
        "expected_words": len(exp),
        "heard_words": len(heard),
    })
    return report


def _min_unit_ratio() -> float:
    return float(os.getenv("NARRATION_ASR_MIN_UNIT_RATIO", "0.65") or 0.65)


# ── Text normalization ──────────────────────────────────────────

_NUM_RE = re.compile(r"\d")


def normalize_words(text: str) -> list[str]:
    """Lowercase, accent-folded word list (punctuation removed)."""
    low = unicodedata.normalize("NFKD", str(text or "").lower())
    low = "".join(ch for ch in low if not unicodedata.combining(ch))
    low = re.sub(r"[^a-z0-9ñ ]+", " ", low)
    return [w for w in low.split() if w]


NORM_VERSION = 2


def _digits_to_words(text: str) -> str:
    """Convert standalone integers to Spanish words (ASR often outputs digits)."""
    if not _NUM_RE.search(text or ""):
        return text
    try:
        from num2words import num2words
    except Exception:  # noqa: BLE001
        return text

    def _repl(match: re.Match) -> str:
        raw = match.group(0)
        try:
            n = int(raw)
            if abs(n) > 10 ** 12:
                return raw
            return num2words(n, lang="es")
        except Exception:  # noqa: BLE001
            return raw

    return re.sub(r"(?<!\d)\d+(?!\d)", _repl, text)


def _spoken_numbers(text: str) -> str:
    """Convert digits to spoken Spanish so ASR output and script match."""
    raw = str(text or "")
    if not _NUM_RE.search(raw):
        return raw
    try:
        from pipeline.text_normalizer import normalize_numbers
        raw = normalize_numbers(raw)
    except Exception:  # noqa: BLE001 — comparison still works with digits
        pass
    return _digits_to_words(raw)


def _strip_tts_markers(text: str) -> str:
    """Mirror the TTS cleaning so expected text excludes stage directions.

    Blocks may carry ``[ESCENA: ...]`` / ``[PAUSA: ...]`` markers or a
    ``Narrador:`` prefix.  The TTS never speaks those, so the ASR comparison
    must not expect them either.
    """
    cleaned = re.sub(
        r"\[(?:ESCENA|PAUSA)\s*:.*?\]", " ", text or "",
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(r"\bNarrador\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("[", " ").replace("]", " ")
    cleaned = re.sub(r"\b(?:ESCENA|PAUSA)\b", " ", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def comparable_words(text: str) -> list[str]:
    """Canonical words for comparing a text with a WordBoundary/ASR stream.

    Numbers are spelled out on BOTH sides.  The TTS cleaning only expands some
    numeric forms ("1845" → "mil ochocientos..."), so a stream that echoes
    "19" must still match an expected "diecinueve".  Applying the same
    normalizer to expected and heard text is the only way the comparison is
    symmetric (nov 2026: asymmetric normalization dropped ordered coverage to
    ~0.8% on every edge-tts block and took TTS down for days).
    """
    return normalize_words(_spoken_numbers(str(text or "")))


def expected_words(text_or_blocks: Any) -> list[str]:
    """Normalize a raw text or a ``bloques`` list into comparable words."""
    if isinstance(text_or_blocks, (list, tuple)):
        text = " ".join(
            str(b.get("texto", "") if isinstance(b, dict) else b)
            for b in text_or_blocks
        )
    else:
        text = str(text_or_blocks or "")
    return comparable_words(_strip_tts_markers(text))


def wordboundary_report(text_or_blocks: Any, word_ts: Any) -> dict:
    """Compare a WordBoundary stream against the text that produced it.

    Returns the ``compare_words`` report (coverage / max_missing_run / reason)
    plus ``ok``.  A partial stream (Edge dropping boundaries while still
    emitting audio) shows up as a long deletion run; a single mispronounced or
    respelled token only lowers coverage slightly.
    """
    expected = expected_words(text_or_blocks)
    heard = comparable_words(" ".join(str(t.get("word", "")) for t in (word_ts or [])))
    report = compare_words(expected, heard)
    report["ok"] = bool(
        report["coverage"] >= WB_MIN_COVERAGE
        and report["max_missing_run"] < WB_MAX_MISSING_RUN
    )
    return report


def ordered_coverage(expected: Iterable[str], heard: Iterable[str]) -> float:
    """Fraction of ``expected`` words found in order inside ``heard``.

    Used for Edge ``WordBoundary`` validation: extra boundaries are tolerated,
    a missing expected word is not.
    """
    exp = list(expected)
    if not exp:
        return 1.0
    i = 0
    for word in heard:
        if i < len(exp) and word == exp[i]:
            i += 1
    return i / len(exp)


def compare_words(expected: list[str], heard: list[str]) -> dict:
    """Align expected vs heard words and report missing spans."""
    if not expected:
        return {
            "ok": False, "coverage": 0.0, "max_missing_run": 0,
            "missing_total": 0, "missing_spans": [], "reason": "no expected text",
        }
    matcher = difflib.SequenceMatcher(a=expected, b=heard, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    coverage = matched / len(expected)
    missing_spans: list[str] = []
    max_run = 0
    total = 0
    for tag, i1, i2, _j1, _j2 in matcher.get_opcodes():
        # Only *deletions* mean the audio never spoke the expected words.
        # ``replace`` is how word-level ASR alignment represents a
        # misrecognised word/name/number ("julio c tello" → "julio setello");
        # treating those as omissions produced false positives on every
        # proper noun.  A genuinely skipped sentence becomes a delete.
        if tag == "delete":
            span = expected[i1:i2]
            if not span:
                continue
            total += len(span)
            max_run = max(max_run, len(span))
            missing_spans.append(" ".join(span))
    ok = (
        coverage >= _min_coverage()
        and max_run <= _max_missing_run()
    )
    reason = ""
    if not ok:
        if coverage < _min_coverage():
            reason = f"coverage {coverage:.3f} < {_min_coverage():.3f}"
        else:
            reason = (
                f"missing run of {max_run} consecutive words "
                f"(max {_max_missing_run()})"
            )
    return {
        "ok": ok,
        "coverage": round(coverage, 4),
        "max_missing_run": max_run,
        "missing_total": total,
        "missing_spans": missing_spans[:12],
        "reason": reason,
    }


def _expected_units(expected: Any) -> list[str]:
    """Split the expected input into comparable sentence/block units."""
    if isinstance(expected, (list, tuple)):
        units = [
            str(b.get("texto", "") if isinstance(b, dict) else b)
            for b in expected
        ]
    else:
        raw = _strip_tts_markers(str(expected or ""))
        units = re.split(r"(?<=[.!?…])\s+", raw)
    return [u for u in units if normalize_words(_spoken_numbers(u))]


# Maximum number of occurrences of a unit seed that are evaluated. A cap is
# needed so a repeated 12-char phrase cannot make one long unit quadratic, but
# it must be high enough to reach the real position: the previous cap of 3
# missed the correct occurrence on a 74-block script and rejected a correctly
# narrated block with 47% "coverage" (incident nov 2026, video #3361).
_MAX_SEED_OCCURRENCES = 40


def _window_ratio(letters: str, heard_letters: str, pos: int, n: int) -> float:
    pad = max(200, n // 2)
    win_start = max(0, pos - pad)
    win_end = min(len(heard_letters), pos + n + pad)
    matcher = difflib.SequenceMatcher(
        a=letters, b=heard_letters[win_start:win_end], autojunk=False,
    )
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / n


def _scan_seed_windows(letters: str, heard_letters: str, seeds: list[str],
                       n: int, start: int) -> tuple[float, int | None]:
    best = 0.0
    best_pos: int | None = None
    seen: set[int] = set()
    for seed in seeds:
        if not seed:
            continue
        pos = heard_letters.find(seed, start)
        count = 0
        while pos >= 0 and count < _MAX_SEED_OCCURRENCES:
            count += 1
            if pos not in seen:
                seen.add(pos)
                ratio = _window_ratio(letters, heard_letters, pos, n)
                if ratio > best:
                    best, best_pos = ratio, pos
                if best >= 0.95:
                    return best, best_pos
            pos = heard_letters.find(seed, pos + 1)
    return best, best_pos


def _locate_unit(letters: str, heard_letters: str, *,
                 cursor: int = 0) -> tuple[float, int | None]:
    """Locate a unit in the transcript and return (coverage_ratio, position).

    Seeds from three offsets of the unit are searched **in transcript order**
    starting at ``cursor`` (previous unit's end), and *every* occurrence up to
    ``_MAX_SEED_OCCURRENCES`` is scored — not just the first three. Repeating a
    short phrase is normal in documentary narration, so the first occurrences
    are frequently the wrong block; scoring all of them keeps the best window.

    ``cursor`` is only a preference: if the ordered scan cannot reach the
    threshold the whole transcript is scanned as well, so a unit located later
    than expected (duplicated phrase, reordered intro) is never rejected for
    that reason alone. A genuinely omitted unit still scores low because no
    window contains its characters.
    """
    n = len(letters)
    if n == 0:
        return 1.0, None
    seeds: list[str] = []
    for offset in (n // 2 - 6, 0, n - 12):
        start = max(0, min(offset, n - 12))
        if start + 12 <= n:
            seed = letters[start:start + 12]
            if seed not in seeds:
                seeds.append(seed)
    if cursor > 0:
        ratio, pos = _scan_seed_windows(letters, heard_letters, seeds, n, cursor)
        if ratio >= _min_unit_ratio():
            return ratio, pos
    else:
        ratio, pos = 0.0, None
    full_ratio, full_pos = _scan_seed_windows(letters, heard_letters, seeds, n, 0)
    if full_ratio >= ratio:
        return full_ratio, full_pos
    return ratio, pos


def _locate_unit_ratio(letters: str, heard_letters: str) -> float:
    """Best local character coverage of ``letters`` inside the transcript."""
    return _locate_unit(letters, heard_letters)[0]


def compare_units(expected: Any, heard_words: list[str]) -> dict:
    """Character-coverage per sentence/block, tolerant to ASR word splits.

    Whisper often splits or merges words ("por que" ↔ "porque", "c tello" ↔
    "setello").  Comparing letters without spaces makes those differences
    irrelevant, while a whole omitted sentence still shows a large uncovered
    character span.  This is the primary omission detector.
    """
    units = _expected_units(expected)
    if not units:
        return {"ok": False, "unit_ratios": [], "bad_units": [],
                "reason": "no expected units"}
    heard_letters = "".join(heard_words)
    if not heard_letters:
        return {"ok": False, "unit_ratios": [], "bad_units": [],
                "reason": "empty transcript"}
    ratios: list[float] = []
    bad: list[dict] = []
    cursor = 0
    for unit in units:
        uw = normalize_words(_spoken_numbers(unit))
        if len(uw) < 5:  # too short for a reliable ratio
            continue
        letters = "".join(uw)
        ratio, pos = _locate_unit(letters, heard_letters, cursor=cursor)
        ratios.append(ratio)
        if pos is not None and ratio >= _min_unit_ratio():
            # Keep the next unit searching after this one (transcript order).
            cursor = min(len(heard_letters), pos + len(letters))
        if ratio < _min_unit_ratio():
            bad.append({
                "ratio": round(ratio, 3),
                "text": " ".join(uw)[:160],
                "located_at": pos,
            })
    ok = not bad
    reason = ""
    if not ok:
        reason = (
            f"{len(bad)} sentence/block unit(s) below "
            f"{_min_unit_ratio():.2f} character coverage"
        )
    return {
        "ok": ok,
        "min_unit_ratio": round(min(ratios), 4) if ratios else None,
        "bad_units": bad[:6],
        "reason": reason,
    }


# ── ASR ─────────────────────────────────────────────────────────

_WHISPER = None


def reset_model() -> None:
    """Drop the loaded model (used to escalate base → small per video)."""
    global _WHISPER
    _WHISPER = None


def _get_whisper():
    global _WHISPER
    if _WHISPER is not None:
        return _WHISPER
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        raise NarrationVerificationUnavailable(
            f"faster-whisper no disponible: {exc}"
        ) from exc
    try:
        _threads = int(os.getenv("NARRATION_ASR_CPU_THREADS", "0") or 0)
        _WHISPER = WhisperModel(
            _model_name(), device="cpu", compute_type="int8",
            cpu_threads=_threads,
        )
    except Exception as exc:  # noqa: BLE001
        raise NarrationVerificationUnavailable(
            f"no se pudo cargar el modelo ASR '{_model_name()}': {exc}"
        ) from exc
    return _WHISPER


def _transcript_cache_path(audio_path: Path) -> Path:
    return audio_path.with_suffix(audio_path.suffix + ".asr.json")


def transcribe_words(audio_path, *, use_cache: bool = True) -> list[str]:
    """Transcribe an audio file to normalized words (cached next to it)."""
    p = Path(str(audio_path))
    if not p.exists():
        raise NarrationVerificationUnavailable(f"audio no encontrado: {p}")
    cache = _transcript_cache_path(p)
    try:
        stat = p.stat()
        if use_cache and cache.exists():
            data = json.loads(cache.read_text(encoding="utf-8"))
            if (
                int(data.get("size", -1)) == stat.st_size
                and int(data.get("mtime", -1)) == int(stat.st_mtime)
                and data.get("model") == _model_name()
                and data.get("norm") == NORM_VERSION
                and isinstance(data.get("words"), list)
            ):
                return list(data["words"])
    except Exception:  # noqa: BLE001 — cache is best effort
        pass

    model = _get_whisper()
    try:
        segments, _info = model.transcribe(
            str(p), language="es", vad_filter=True, beam_size=1,
        )
        text = " ".join(seg.text for seg in segments)
    except Exception as exc:  # noqa: BLE001
        raise NarrationVerificationUnavailable(
            f"transcripción ASR falló para {p.name}: {exc}"
        ) from exc
    words = normalize_words(_spoken_numbers(text))
    try:
        cache.write_text(json.dumps({
            "model": _model_name(),
            "norm": NORM_VERSION,
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
            "words": words,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return words


# ── Markers ─────────────────────────────────────────────────────

def audio_marker_path(audio_path) -> Path:
    p = Path(str(audio_path))
    return p.with_suffix(p.suffix + ".narration_ok.json")


def video_marker_path(video_path) -> Path:
    p = Path(str(video_path))
    return p.with_suffix(p.suffix + ".narration_ok.json")


def _fingerprint(path: Path) -> dict:
    try:
        stat = path.stat()
        return {"size": stat.st_size, "mtime": int(stat.st_mtime)}
    except OSError:
        return {"size": -1, "mtime": -1}


def _write_json(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("No se pudo escribir el marcador %s: %s", path, exc)


def write_marker(audio_path, report: dict, *, video_path=None) -> None:
    base = dict(report)
    base["model"] = _model_name()
    _write_json(audio_marker_path(audio_path), {
        **base,
        "source": "audio",
        "audio_fingerprint": _fingerprint(Path(str(audio_path))),
    })
    if video_path:
        _write_json(video_marker_path(video_path), {
            **base,
            "source": "video",
            "video_fingerprint": _fingerprint(Path(str(video_path))),
        })


def marker_is_valid(marker: Path, source_path) -> bool:
    try:
        data = json.loads(Path(marker).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    if not data.get("ok"):
        return False
    fp = _fingerprint(Path(str(source_path)))
    key = "video_fingerprint" if data.get("source") == "video" else "audio_fingerprint"
    recorded = data.get(key) or {}
    return (
        recorded.get("size", -1) == fp["size"]
        and recorded.get("mtime", -1) == fp["mtime"]
    )


def mark_video_validated(video_path, *, context: str = "") -> None:
    """Write a valid video sidecar after a non-TTS render (clip shorts)."""
    _write_json(video_marker_path(video_path), {
        "ok": True,
        "source": "video",
        "context": context,
        "reason": "",
        "video_fingerprint": _fingerprint(Path(str(video_path))),
    })


def link_marker_to_video(audio_path, video_path) -> bool:
    """Copy a valid audio marker to the rendered video sidecar."""
    am = audio_marker_path(audio_path)
    if not (am.exists() and marker_is_valid(am, audio_path)):
        return False
    try:
        payload = json.loads(am.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    payload["source"] = "video"
    payload["video_fingerprint"] = _fingerprint(Path(str(video_path)))
    _write_json(video_marker_path(video_path), payload)
    return True


def has_valid_audio_marker(audio_path) -> bool:
    marker = audio_marker_path(audio_path)
    return marker.exists() and marker_is_valid(marker, audio_path)


# Sidecars written next to a rendered artifact / its TTS audio.
MARKER_SIDECAR_SUFFIXES = (".narration_ok.json", ".narration_fail.json")


def audio_basenames_for_video(video_basename) -> list[str]:
    """Audio basenames the pipeline produces for a rendered short.

    Single source of the naming conventions so the upload gate and the media
    retention sweep cannot drift apart.
    """
    name = os.path.basename(str(video_basename or ""))
    if not name:
        return []
    stem = name.rsplit(".", 1)[0]
    out: list[str] = []
    if stem.startswith("sched_short_"):
        out.append("sched_audio_" + stem[len("sched_short_"):] + ".mp3")
    elif stem.startswith("native_short_"):
        tail = stem[len("native_short_"):]
        out.append("native_audio_" + tail + ".mp3")
        # shorts_native.py uses pipeline_audio_<slug>_<ts>.mp3
        out.append("pipeline_audio_" + tail + ".mp3")
    return out


def related_media_basenames(video_basename) -> set[str]:
    """Narration artifacts that must outlive a pending (not uploaded) video.

    Covers the rendered file, its ``.narration_ok.json`` sidecar and — for
    shorts — the TTS MP3 plus its own marker. The media retention sweep
    protects exactly this set while the entity has no ``youtube_id``; once
    uploaded, the sidecars are disposable again.
    """
    name = os.path.basename(str(video_basename or ""))
    if not name:
        return set()
    out = {name, *(name + suffix for suffix in MARKER_SIDECAR_SUFFIXES)}
    for audio in audio_basenames_for_video(name):
        out.add(audio)
        out.update(audio + suffix for suffix in MARKER_SIDECAR_SUFFIXES)
    return out


def find_marker_for_video(video_path) -> Path | None:
    """Locate a valid integrity marker for a rendered short/long-form."""
    if not video_path:
        return None
    vp = Path(str(video_path))
    candidates: list[tuple[Path, Path]] = []

    # Explicit sidecar written after render.
    candidates.append((video_marker_path(vp), vp))

    for audio_name in audio_basenames_for_video(vp.name):
        audio = vp.with_name(audio_name)
        candidates.append((audio_marker_path(audio), audio))

    for marker, source in candidates:
        if marker.exists() and marker_is_valid(marker, source):
            return marker
    return None


def has_valid_video_marker(video_path) -> bool:
    return find_marker_for_video(video_path) is not None


# ── Verification API ────────────────────────────────────────────

def verify_audio(
    audio_path,
    expected: Any,
    *,
    context: str = "",
    video_path=None,
    write: bool = True,
) -> dict:
    """Transcribe ``audio_path`` and verify it against ``expected``.

    ``expected`` may be a raw text or a ``bloques`` list.  On success the
    sidecar marker is written (and copied to ``video_path`` when provided).
    Raises ``NarrationVerificationUnavailable`` only if ASR cannot run; a
    textual mismatch is returned as ``ok=False`` so callers can abort.
    """
    report = _build_report(audio_path, expected, context=context)
    if not report["ok"]:
        report = _with_escalation(audio_path, expected, report, context=context)
    if report["ok"] and write:
        write_marker(audio_path, report, video_path=video_path)
    elif not report["ok"]:
        logger.error(
            "Narración incompleta%s: %s | faltan: %s",
            f" [{context}]" if context else "",
            report.get("reason"),
            report.get("missing_spans", [])[:3],
        )
        if write:
            try:
                Path(str(audio_path)).with_suffix(
                    Path(str(audio_path)).suffix + ".narration_fail.json"
                ).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                             encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    return report


def verify_video_audio(
    video_path,
    expected: Any,
    *,
    context: str = "",
    write: bool = True,
) -> dict:
    """Verify a rendered video by transcribing ITS OWN audio track.

    Used to recover artifacts whose TTS MP3 (and its marker) were lost, e.g.
    after the retention sweep emptied ``output/videos/shorts`` (nov 2026
    incident).  What reaches YouTube is the narration already muxed into the
    MP4, so that track — not the original MP3 — is the thing that must be
    proven complete.

    On success writes the ``<video>.narration_ok.json`` sidecar with
    ``recovered_via="video_track"`` so the upload gate accepts the artifact
    again (and the provenance stays auditable).

    Raises ``NarrationVerificationUnavailable`` if ffmpeg/ASR cannot run.
    """
    import shutil
    import subprocess
    import tempfile

    if not video_path:
        raise ValueError("verify_video_audio: video_path required")
    vp = Path(str(video_path))
    if not vp.exists():
        raise FileNotFoundError(str(vp))
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise NarrationVerificationUnavailable("ffmpeg no disponible")

    tmpdir = Path(tempfile.mkdtemp(prefix="nv_track_"))
    track = tmpdir / (vp.stem + ".track.wav")
    try:
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", str(vp),
             "-vn", "-ac", "1", "-ar", "16000", str(track)],
            capture_output=True, text=True, timeout=600,
        )
        if proc.returncode != 0 or not track.exists():
            raise NarrationVerificationUnavailable(
                f"no se pudo extraer la pista de audio: {proc.stderr[-300:]}"
            )

        report = _build_report(track, expected, context=context)
        report.update({
            "video_path": str(vp),
            "recovered_via": "video_track",
        })
        if not report["ok"]:
            report = _with_escalation(track, expected, report, context=context)
            report.update({
                "video_path": str(vp),
                "recovered_via": "video_track",
            })
        if report["ok"] and write:
            _write_json(video_marker_path(vp), {
                **report,
                "source": "video",
                "video_fingerprint": _fingerprint(vp),
            })
        elif not report["ok"]:
            logger.error(
                "Narración incompleta (pista del vídeo)%s: %s | faltan: %s",
                f" [{context}]" if context else "",
                report.get("reason"),
                report.get("missing_spans", [])[:3],
            )
        return report
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def verify_audio_or_raise(audio_path, expected: Any, *, context: str = "",
                          video_path=None) -> dict:
    """Verify and raise ``RuntimeError`` when the narration is incomplete."""
    try:
        report = verify_audio(
            audio_path, expected, context=context, video_path=video_path,
        )
    except NarrationVerificationUnavailable as exc:
        if required():
            raise RuntimeError(
                f"Verificación de narración no disponible: {exc}"
            ) from exc
        logger.warning("Verificación ASR omitida (no disponible): %s", exc)
        return {"ok": True, "skipped": True, "reason": str(exc)}
    if not report.get("ok"):
        raise RuntimeError(
            "Narración incompleta detectada por ASR "
            f"({report.get('reason')}): "
            + "; ".join(report.get("missing_spans", [])[:3])
        )
    return report
