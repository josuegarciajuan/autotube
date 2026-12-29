"""Standalone shorts pipeline — high-effort shorts from trending niche topics.

Unlike native shorts (random LLM topics) or clip shorts (long-form excerpts),
standalone shorts discover trending topics via YouTube search and generate
premium vertical scripts designed specifically for the 50-55s format.

Uses: _phase_scrape_short → _phase_script_short → TTS → media → render → upload
from the existing NativeShortsPipeline for TTS/media/render phases.
"""

import logging
import random
from typing import Optional

logger = logging.getLogger("autotube.standalone_shorts")


def _fallback_topics_from_niche(ch_config, count: int = 3) -> list[dict]:
    """Generate valid topic dicts from the channel's niche when the LLM fails.

    Ensures standalone dispatch never silently no-ops on LLM/parsing errors:
    the short still gets generated (slightly less "trending", but functional).
    """
    niche_keywords = getattr(ch_config, "NICHE_KEYWORDS_ENG", []) or []
    tagline = getattr(ch_config, "CANAL_TAGLINE", "") or "datos y misterios"
    sample = [k for k in niche_keywords[: count + 2] if k] or [tagline]

    topics = []
    for i in range(min(count, len(sample))):
        kw = sample[i]
        topics.append({
            "title": f"Dato que no conocías sobre {kw}"[:40],
            "tema": f"Un dato impactante y poco conocido sobre {kw}, contado en 50 segundos.",
            "hook": f"Esto que vas a oír sobre {kw} lo cambia todo.",
        })
    return topics


def discover_standalone_topics(channel_slug: str, count: int = 3) -> list[dict]:
    """Discover trending topics in the channel's niche via YouTube search.

    Returns a list of topic dicts: {"title": "...", "tema": "..."}
    suitable for feeding into a standalone short pipeline.

    Falls back to niche-based topics if the LLM call fails or returns
    an invalid shape (previously the object-only JSON parser made every
    array response look like "no topics found").
    """
    from config.config_bridge import get_channel_config
    from config.llm_client import create_llm_client
    from config.llm_helpers import llm_json_array_call
    from config.settings import LLM_MODEL_CREATIVE

    ch_config = get_channel_config(channel_slug)
    niche_keywords = getattr(ch_config, "NICHE_KEYWORDS_ENG", [])
    channel_name = getattr(ch_config, "CANAL_DISPLAY_NAME", channel_slug)
    tagline = getattr(ch_config, "CANAL_TAGLINE", "")
    style = getattr(ch_config, "CANAL_NARRATIVE_STYLE", "documental")

    # Pick 5-10 keywords to describe the niche
    niche_sample = ", ".join(niche_keywords[:10]) if niche_keywords else tagline[:100]

    # ── Fase 2 (search-first): consultas reales que la gente busca ──
    # Autocompletado público (0 cuota). Fail-open: sin red se mantiene la
    # ideación puramente LLM de antes.
    demand_queries: list[str] = []
    try:
        from pipeline.topic_seeding import collect_candidates
        demand_queries = [c["query"] for c in collect_candidates(ch_config)[:8]]
    except Exception as _seed_exc:  # noqa: BLE001
        logger.debug("[standalone] demand seeding unavailable: %s", _seed_exc)
    demand_block = ""
    if demand_queries:
        demand_block = (
            "\nCONSULTAS REALES que la gente busca en YouTube (Fase 2): ordénalas "
            "por prioridad y basa al menos la mitad de las ideas en ellas:\n- "
            + "\n- ".join(demand_queries)
        )

    client = create_llm_client(enable_thinking=False, timeout=60.0, max_retries=1)

    prompt = f"""Eres un experto en YouTube Shorts y SEO para el canal "{channel_name}".

Nicho: {niche_sample}
Estilo: {style}
{demand_block}

Genera {count} ideas para YouTube Shorts (50-55 segundos) que sean VIRALES, con alta probabilidad de ser compartidos y comentados. Las ideas deben ser:

1. ESPECÍFICAS y CONCRETAS (no abstractas ni genéricas)
2. Basadas en HECHOS reales, datos impactantes o curiosidades del nicho
3. Con un gancho que funcione en los primeros 3 segundos
4. Adaptadas al formato vertical (9:16) — ritmo rápido, payoff inmediato

Cada idea debe tener:
- "title": título del short (máx 40 chars, en español, con gancho)
- "tema": descripción de 1-2 frases del contenido específico (qué hecho/dato/historia se va a contar)
- "hook": la PRIMERA frase que dirá el narrador (máx 15 palabras, debe enganchar en <3 segundos)

Responde SOLO con un JSON array de {count} objetos."""

    try:
        result = llm_json_array_call(
            client,
            max_retries=2,
            retry_delay=1.0,
            model=LLM_MODEL_CREATIVE,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"Genera {count} ideas virales para shorts de {channel_name}."},
            ],
            temperature=0.95,
            max_tokens=2000,
        )

        if isinstance(result, list) and len(result) > 0:
            logger.info("[standalone] Discovered %d topics for %s", len(result), channel_slug)
            return result[:count]

    except Exception as e:
        logger.warning("[standalone] Topic discovery failed for %s: %s", channel_slug, e)

    logger.warning("[standalone] Using fallback niche topics for %s", channel_slug)
    return _fallback_topics_from_niche(ch_config, count=count)


def _standalone_script_text(script: dict | None) -> str:
    """Texto narrado (referencia para una re-verificación ASR futura).

    El SRT temporal se borra al encolar; sin esta referencia no se podría
    re-verificar la pista del MP4 si el marcador se perdiera (caso dic-2026).
    """
    try:
        bloques = (script or {}).get("bloques") or []
        partes = [
            str(b.get("texto") or "").strip()
            for b in bloques if isinstance(b, dict)
        ]
        return " ".join(p for p in partes if p)[:20000]
    except Exception:  # noqa: BLE001
        return ""


def _render_shorts_dist_aware(assets, audio_path, output_path, audio_duration,
                              srt_path, scene_ranges, max_duration_sec=None):
    """Renderiza el short en la flota si `AUTOTUBE_DIST_SHORTS` está activo; si no
    (o si la ejecución distribuida falla), usa el render local. Fail-open: nunca
    deja el short sin renderizar por culpa de la flota.

    ``max_duration_sec`` is the channel's short budget; the finished file is
    validated in both paths (local renderer + distributed client copy).
    """
    try:
        from pipeline_dist import short_render_client as _src
        if _src.enabled():
            return _src.render_short_dist(
                asset_items=assets, audio_path=audio_path, output_path=output_path,
                audio_duration=audio_duration, srt_path=srt_path, scene_ranges=scene_ranges,
                max_duration_sec=max_duration_sec,
            )
    except Exception as exc:  # noqa: BLE001 — fallback local explícito
        logger.warning("[standalone] render distribuido falló (%s) — fallback local", exc)
    from pipeline.shorts_media import render_short_hybrid
    render_short_hybrid(
        asset_items=assets, audio_path=audio_path, output_path=output_path,
        audio_duration=audio_duration, srt_path=srt_path, scene_ranges=scene_ranges,
        max_duration_sec=max_duration_sec,
    )
    return output_path


def run_standalone_short(
    channel_slug: str,
    topic: dict,
    channel_id: int = 0,
    job_id: int = None,
    target_upload_at: str = None,
    generate_only: bool = False,
    niche_meta: Optional[dict] = None,
) -> Optional[int]:
    """Run a complete standalone short pipeline for a given topic.

    Reuses NativeShortsPipeline for TTS/media/render/upload phases,
    injecting the pre-discovered topic instead of random LLM generation.

    Args:
        channel_slug: channel slug (e.g., 'canal2')
        topic: topic dict with 'title', 'tema', 'hook' keys
        channel_id: DB channel ID
        job_id: generation_jobs ID for progress tracking
        target_upload_at: scheduled publish time (ISO 8601)
        generate_only: True → deja el short en cola (status='generated', sin
            subir); la válvula de goteo lo despachará. False → subida inmediata
            (legacy).

    Returns:
        short_id (int) on success, None on failure
    """
    from pipeline.shorts_native import NativeShortsPipeline

    try:
        pipeline = NativeShortsPipeline(channel_slug)

        # ── Use the pre-discovered topic ──────────────────
        # Override the random topic generation by pre-setting the content
        short_content = {
            "title": topic.get("title", "Untitled"),
            "tema": topic.get("tema", ""),
            "hook": topic.get("hook", ""),
            "source": "standalone_discovery",
        }

        # ── Script generation ─────────────────────────────
        # Validate the schema BEFORE TTS/media. The model sometimes returns
        # list-valued fields (e.g. search_query_en), which used to crash with
        # "'list' object has no attribute 'strip'" after paying for TTS.
        #
        # If the script is too long, TRIM it to fit within MAX_WORD_COUNT
        # instead of rejecting (fix oct 2026: the LLM regularly produces
        # 107-130 word scripts; rejecting meant 2 attempts both failed and
        # the whole standalone short was abandoned).
        from pipeline.shorts_tts import (
            prepare_short_script, synthesize_shorts_blocks, trim_blocks_sentences,
            voice_aware_word_budget, prosody_budget_params,
        )
        script = None
        for _attempt in range(2):
            candidate = pipeline._phase_script_short(short_content)
            if not candidate or not candidate.get("bloques"):
                continue
            candidate, errors, report = prepare_short_script(
                candidate, pipeline.config,
            )
            if not errors and not report.get("needs_regeneration"):
                script = candidate
                break
            logger.warning(
                "[standalone] Invalid/too-long script for %s (attempt %d/2): %s "
                "(needs_regeneration=%s)",
                channel_slug, _attempt + 1, (errors or [])[:3],
                report.get("needs_regeneration"),
            )
        if not script:
            logger.error("[standalone] Script generation failed for %s", channel_slug)
            return None

        # ── TTS ───────────────────────────────────────────
        from pathlib import Path
        import tempfile, uuid

        # Cada short usa un directorio ÚNICO. Antes se nombraba con os.getpid()
        # y, al correr varios standalone en proceso (mismo PID), colisionaban
        # el audio/srt/render: varios ffmpeg escribían a la vez el mismo
        # standalone_render_<pid>.mp4.
        run_id = f"{job_id or 0}_{uuid.uuid4().hex[:8]}"
        output_dir = Path(tempfile.gettempdir()) / "autotube_standalone" / run_id
        output_dir.mkdir(parents=True, exist_ok=True)
        audio_path = output_dir / "standalone.mp3"
        srt_path = output_dir / "standalone.srt"

        # ── Enforce the audio duration budget BEFORE TTS ──
        # Prosody-aware budget: the old hardcoded 90/72 words ignored the
        # channel voice speed. If the real TTS still overflows, drop whole
        # sentences (never cut mid-sentence) and retry once.
        _rate = (getattr(pipeline.config, "TTS_STRATEGY", {}) or {}).get("rate_base", "0%")
        _floor, _avg_pause = prosody_budget_params(pipeline.config)
        _tts_budget = voice_aware_word_budget(
            getattr(pipeline.config, "SHORTS_MAX_DURATION_SEC", 58.0),
            rate=_rate, block_count=max(len(script["bloques"]), 1),
            prosody_floor_pct=_floor, avg_pause_ms=_avg_pause,
        )
        tts_result = None
        for _attempt in range(2):
            try:
                tts_result = synthesize_shorts_blocks(
                    bloques=script["bloques"],
                    ch_config=pipeline.config,
                    output_audio_path=audio_path,
                    output_srt_path=srt_path,
                )
                break
            except RuntimeError as _tts_err:
                if "too long" not in str(_tts_err) or _attempt == 1:
                    raise
                _retry_budget = max(45, int(_tts_budget * 0.8))
                bloques, _rep = trim_blocks_sentences(
                    script["bloques"], max_words=_retry_budget,
                    allow_word_fallback=False,
                )
                script["bloques"] = bloques
                if _rep.get("needs_regeneration"):
                    raise
                logger.warning(
                    "[standalone] Audio still too long after sentence trim (%s) — "
                    "retrying with %d words",
                    str(_tts_err)[:80], _retry_budget,
                )
        if tts_result is None:
            logger.error("[standalone] TTS failed for %s", channel_slug)
            return None
        audio_duration = tts_result.get("duration_sec", 50) + 1.5

        # ── Media ─────────────────────────────────────────
        from pipeline.shorts_media import fetch_short_assets_exhaustive, render_short_hybrid

        theme_kw = script.get("theme_keywords_en") or []
        assets = fetch_short_assets_exhaustive(
            blocks=script["bloques"],
            ch_config=pipeline.config,
            theme_keywords=theme_kw,
            theme_ctx=getattr(pipeline, "_theme_context", None),
            channel_id=channel_id,
            channel_slug=channel_slug,
        )

        # Build scene ranges — canonical pattern (normalises ms→sec via
        # _compute_block_ranges, same as NativeShortsPipeline + shorts_scheduler)
        scene_ranges = None
        try:
            from pipeline.video_editor import VideoEditor
            # NOTE: VideoEditor.__init__ takes `canal_config`, not `ch_config`
            # (passing ch_config raised TypeError → scene_ranges fell back to
            # uniform durations, degrading scene timing on every standalone short)
            editor = VideoEditor(canal_config=pipeline.config)
            bloques = script["bloques"]
            ts = tts_result.get("timestamps", [])
            if bloques and ts:
                scene_ranges = editor._compute_block_ranges(
                    bloques, ts, audio_duration=tts_result.get("duration_sec"),
                )
                for sr in scene_ranges:
                    sr["duracion_sec"] = sr.get("duration", 5.0)
                from pipeline.shorts_media import sanitize_short_scene_ranges
                scene_ranges = sanitize_short_scene_ranges(
                    scene_ranges, tts_result.get("duration_sec", 0),
                    max_duration_sec=getattr(
                        pipeline.config, "SHORTS_MAX_DURATION_SEC", 58.0,
                    ),
                )
        except Exception as e:
            logger.warning("[standalone] scene_ranges compute failed (will use uniform): %s", e)
            scene_ranges = None

        # ── Render ─────────────────────────────────────────
        from pipeline.shorts_media import has_sufficient_visual_assets
        if not has_sufficient_visual_assets(assets, 0.5):
            raise RuntimeError("degraded render rejected: insufficient visual assets")
        render_path = output_dir / "render.mp4"
        _max_duration = getattr(
            pipeline.config, "SHORTS_MAX_DURATION_SEC", 58.0,
        )
        _render_shorts_dist_aware(
            assets, audio_path, render_path, audio_duration, srt_path, scene_ranges,
            max_duration_sec=_max_duration,
        )
        # Defensive re-check + measured duration for the DB (a distributed
        # worker running an older image could still return a bad artifact).
        from pipeline.shorts_media import validate_short_render
        render_meta = validate_short_render(
            render_path, max_duration_sec=_max_duration,
            expected_duration_sec=tts_result.get("duration_sec"),
        )
        # El marcador ASR (certificado de narración) se enlaza al FICHERO FINAL,
        # no al render temporal: en la cola unificada el render se MUEVE a
        # output/videos/shorts/standalone_*.mp4 y el sidecar se quedaba atrás y
        # se borraba con el temp dir → el 100 % de los standalone quedaba
        # retenido por el gate ASR al subir (dic-2026).
        from pipeline import narration_verify as _nv_so

        if generate_only:
            if not _nv_so.has_valid_audio_marker(audio_path):
                logger.error(
                    "[standalone] %s: audio sin certificado ASR válido — short no encolado",
                    channel_slug,
                )
                return None
            import shutil as _shutil_so
            import sqlite3 as _sql_so
            import time as _time_so
            from config.settings import OUTPUT_DIR as _OUT_SO, DATABASE_PATH as _DBP_SO

            _out_dir = _OUT_SO / "videos" / "shorts"
            _out_dir.mkdir(parents=True, exist_ok=True)
            _final = _out_dir / f"standalone_{channel_slug}_{int(_time_so.time())}.mp4"
            _shutil_so.move(str(render_path), str(_final))
            # Certificado al fichero final (fingerprint del mp4 movido) + copia
            # de subtítulos junto al vídeo para poder re-verificar por pista.
            try:
                _nv_so.link_marker_to_video(audio_path, _final)
            except Exception as _mk_exc:  # noqa: BLE001
                logger.warning("[standalone] link_marker_to_video falló: %s", _mk_exc)
            _srt_src = Path(str(srt_path))
            if _srt_src.exists():
                try:
                    _shutil_so.copy2(
                        str(_srt_src), str(_out_dir / f"{_final.stem}_subtitles.srt")
                    )
                except Exception as _srt_exc:  # noqa: BLE001
                    logger.warning("[standalone] no se pudo copiar el SRT: %s", _srt_exc)
            if not _nv_so.has_valid_video_marker(_final):
                logger.error(
                    "[standalone] %s: sin certificado ASR válido en %s — short no encolado",
                    channel_slug, _final.name,
                )
                try:
                    with _sql_so.connect(str(_DBP_SO), timeout=30) as _conn_f:
                        _conn_f.execute(
                            """INSERT INTO shorts
                               (channel_id, type, title, hook_title, hook_text, topic,
                                duration, status, file_path, error_message)
                               VALUES (?, 'native', ?, ?, ?, ?, ?, 'failed', ?, ?)""",
                            (
                                channel_id,
                                (script.get("titulo") or script.get("title") or "Short")[:100],
                                (script.get("titulo") or script.get("title") or "Short")[:60],
                                (script.get("hook_text") or script.get("hook") or "")[:100],
                                (topic.get("tema") or topic.get("title") or "")[:200],
                                render_meta["duration_sec"], str(_final),
                                "narración sin verificación ASR al generar",
                            ),
                        )
                        _conn_f.commit()
                except Exception:  # noqa: BLE001
                    pass
                return None

            _title = (script.get("titulo") or script.get("title") or "Short")[:100]
            _hook = (script.get("hook_text") or script.get("hook") or "")[:100]
            _topic = (topic.get("tema") or topic.get("title") or "")[:200]
            _script_text = _standalone_script_text(script)
            with _sql_so.connect(str(_DBP_SO), timeout=30) as _conn_so:
                cur = _conn_so.execute(
                    """INSERT INTO shorts
                       (channel_id, type, title, hook_title, hook_text, topic,
                        duration, status, file_path, script_text)
                       VALUES (?, 'native', ?, ?, ?, ?, ?, 'generated', ?, ?)""",
                    (channel_id, _title, _title[:60], _hook, _topic,
                     render_meta["duration_sec"], str(_final), _script_text),
                )
                _short_id_so = cur.lastrowid
                if niche_meta:
                    try:
                        _conn_so.execute(
                            "UPDATE shorts SET niche_decision=?, niche_fit_score=?, "
                            "niche_stretch=?, niche_pilar=?, experiment_cohort=? "
                            "WHERE id=?",
                            (
                                str(niche_meta.get("decision") or "")[:32],
                                float(niche_meta.get("fit") or 0.0),
                                int(niche_meta.get("stretch") or 0),
                                str(niche_meta.get("pilar") or "")[:120],
                                str(niche_meta.get("cohort") or "")[:16],
                                _short_id_so,
                            ),
                        )
                    except Exception as _nm_exc:  # noqa: BLE001
                        logger.debug("[standalone] niche metadata persist failed: %s", _nm_exc)
                _conn_so.commit()

            # ── Anti-repetición (v58): marcar tema consumido ──
            try:
                from database.db_extended import ExtendedDatabase as _EDB_so
                _EDB_so(str(_DBP_SO)).mark_topic_consumed(
                    channel_id, (_topic or _title), "standalone_short", _short_id_so
                )
            except Exception as _mtc_so:
                logger.warning("[standalone] mark_topic_consumed failed: %s", _mtc_so)

            # ── Cleanup temp files (el render ya se movió a la cola) ──
            try:
                shutil.rmtree(output_dir, ignore_errors=True)
            except Exception:
                for f in [audio_path, srt_path]:
                    try:
                        Path(f).unlink(missing_ok=True)
                    except Exception:
                        pass

            logger.info(
                "[standalone] %s: Short GENERADO y en cola (status=generated): %s",
                channel_slug, _title[:40],
            )
            return _short_id_so

        # ── Upload (legacy inmediato, solo si generate_only=False) ──
        # El certificado ASR va al render antes de subir (fail-closed).
        try:
            _nv_so.link_marker_to_video(audio_path, render_path)
        except Exception as _mk_up:  # noqa: BLE001
            logger.warning("[standalone] link_marker_to_video (upload) falló: %s", _mk_up)
        if not _nv_so.has_valid_video_marker(render_path):
            logger.error(
                "[standalone] %s: sin certificado ASR válido — no se sube",
                channel_slug,
            )
            return None
        # _phase_upload_short(script, video_path) — el título sale del script,
        # no se pasan kwargs extra (bug previo: 'short_content'/'render_path'/
        # 'target_upload_at' no existían en la firma → TypeError).
        result = pipeline._phase_upload_short(
            script=script,
            video_path=render_path,
        )

        # ── Cleanup temp files ─────────────────────────────
        import shutil
        try:
            shutil.rmtree(output_dir, ignore_errors=True)
        except Exception:
            for f in [audio_path, srt_path, render_path]:
                try:
                    Path(f).unlink(missing_ok=True)
                except Exception:
                    pass

        if result and result.get("short_id"):
            logger.info("[standalone] ✅ Short published: %s → %s",
                        title[:40], result.get("url", ""))
            # ── v64: Retención 0 días — purgar el material del short subido ──
            try:
                from database.db_extended import ExtendedDatabase as _EDB_pg
                from config.settings import DATABASE_PATH as _DBP_pg
                from pipeline.media_retention import purge_entity_media as _purge_pg
                _purge_pg(_EDB_pg(str(_DBP_pg)), "short", result["short_id"],
                          reason="standalone_upload_success", log=logger)
            except Exception as _purge_so:
                logger.warning("[standalone] purga del short falló: %s", _purge_so)
            # ── Anti-repetición (v58): marcar tema consumido ──
            try:
                from database.db_extended import ExtendedDatabase as _EDB_up
                from config.settings import DATABASE_PATH as _DBP_up
                _EDB_up(str(_DBP_up)).mark_topic_consumed(
                    channel_id, (topic.get("tema") or title),
                    "standalone_short", result["short_id"],
                )
            except Exception as _mtc_up:
                logger.warning("[standalone] mark_topic_consumed failed: %s", _mtc_up)
            return result["short_id"]

        return None

    except Exception as e:
        # ── HARD SPAM FILTER ──
        # YouTube removed the standalone short. El strike ya se registró en
        # _verify_upload_exists (punto único). Aquí solo se marca el fallo;
        # no se reintenta (la daily dispatch cuenta este intento como consumido).
        try:
            from pipeline.youtube_uploader import SpamRemovalError
            if isinstance(e, SpamRemovalError):
                logger.error(
                    "[standalone] YouTube REMOVED the short for %s — spam strike (channel blocked)",
                    channel_slug,
                )
                return None
        except Exception:
            pass
        logger.error("[standalone] Pipeline failed for %s: %s", channel_slug, e)
        return None
