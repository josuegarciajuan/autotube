"""Pipeline orchestrator for Autotube.

Coordinates the entire video generation pipeline:
content scraping → script generation → TTS → media fetch → video assembly,
thumbnail generation, metadata creation and YouTube upload.
"""

import json
import logging
import os
import random
import sys
import time
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config.config_bridge import get_channel_config
from config.settings import (
    ACTIVE_CHANNELS,
    WEEK1_VIDEOS_PER_DAY,
    WEEK2_VIDEOS_PER_DAY,
    WEEK3_VIDEOS_PER_DAY,
    PIPELINE_START_DATE,
    OUTPUT_DIR,
    LOGS_DIR,
    LOG_LEVEL,
    LOG_FORMAT,
)
from database.db import init_db
from database.db_extended import ExtendedDatabase

logger = logging.getLogger(__name__)

# Channel configurations — populated via config bridge
CHANNEL_CONFIGS: dict[str, object] = {}


def _tts_local_fallback_enabled() -> bool:
    """¿Se permite caer al TTS local si la delegación al pool falla?

    Default **ON** (robustez: un fallo del pool no debe tirar el vídeo entero).
    Se desactiva explícitamente con ``AUTOTUBE_TTS_LOCAL_FALLBACK`` en
    ``0`` / ``false`` / ``no`` / ``off`` (case-insensitive).
    """
    raw = os.environ.get("AUTOTUBE_TTS_LOCAL_FALLBACK")
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _safe_log_error(db, canal: str, phase: str, error_msg: str):
    """Log a pipeline error safely — if the DB is locked, fall back to stderr+file.
    
    Prevents the crash cascade where the error handler itself crashes because
    the SQLite database is locked by another process.  Seen in the wild:
    worker 661 (canal4) failed to INSERT into raw_content because canal2 was
    writing — and then the error handler also failed to INSERT into pipeline_log
    because the lock was STILL held.  This function isolates that failure so the
    orchestrator can continue operating even when DB logging is unavailable.
    """
    try:
        db.log_pipeline(canal, phase, "error", error_msg)
    except Exception as log_exc:
        fallback = f"[safe_log_error] DB locked — writing to stderr: [{canal}] {phase}: {error_msg}"
        print(fallback, file=sys.stderr)
        logging.getLogger("autotube.safe_log").warning(
            "Failed to log pipeline error to DB (%s) — DB may be locked: %s", error_msg, log_exc
        )


class PipelineOrchestrator:
    """Master orchestrator for the Autotube content pipeline."""

    def __init__(self, canal: str, db_path: str = None, db_video_id: Optional[int] = None,
                 progress_callback: Optional[callable] = None,
                 source_mode: str = "original", viral_candidate_id: Optional[int] = None,
                 is_marathon: bool = False, marathon_config: dict = None,
                 visual_snapshot: object = None):
        self.canal = canal
        self.db_video_id = db_video_id  # Si != None, modo API: update en vez de insert
        self._progress_cb = progress_callback  # (percent, phase, message) → None
        self.source_mode = source_mode  # "original" | "viral" | "marathon"
        self.viral_candidate_id = viral_candidate_id  # raw_content.id for viral mode
        self.is_marathon = is_marathon  # flag for marathon ~1h video mode
        self.marathon_config = marathon_config or {}  # {duration_target, num_sections, narrative_format, ...}

        # P01.2: immutable visual configuration snapshot for this generation.
        # None (default) keeps the exact legacy media path. It is resolved by
        # the job runner, never mutated here, and never used by shorts.
        self._visual_snapshot = visual_snapshot

        # Phase timing tracking
        self._timing: dict = {"phases": {}}
        self._pipeline_start: float = time.time()
        # Fase 2 (search-first): candidatos de tema por demanda de búsqueda,
        # recolectados al inicio de la generación del guion.
        self._demand_candidates: list = []
        # Queries normalizadas de candidatos de demanda ya consumidos/rechazados
        # en esta instancia (cinturón en memoria; la verdad durable está en
        # topic_demand_candidates.status). Evita que los fallbacks reintroduzcan
        # un candidato descartado dentro del mismo intento.
        self._demand_suppressed_queries: set = set()
        self._last_ranking: list = []  # Fase 4: desglose del último ranking
        # Soft niche guard state (persisted by the worker).
        self._niche_score: float = 0.0
        self._niche_fit: float = 0.0
        self._niche_stretch: bool = False
        self._niche_decision: str = ""
        self._niche_pilar: str = ""
        self._niche_reason: str = ""
        self._experiment_cluster_id: str = ""

        # Load config via bridge (DB-aware) or fall back to Python module
        if canal not in CHANNEL_CONFIGS:
            try:
                CHANNEL_CONFIGS[canal] = get_channel_config(canal)
            except ImportError:
                raise ValueError(f"Unknown channel: {canal}. No config module found.")
        self.config = CHANNEL_CONFIGS[canal]

        # Initialize database
        self.db = ExtendedDatabase(db_path)
        init_db(db_path)

        # Lazy-loaded components
        self._scraper = None
        self._script_gen = None
        self._tts = None
        self._media_fetcher = None
        self._image_fetcher = None
        self._image_processor = None
        self._video_editor = None
        self._thumbnail_maker = None
        self._metadata_gen = None
        self._uploader = None

        # Upload failure classification (read by the worker to decide retry
        # vs ready). True when the local quota dispatcher denied admission
        # (UploadAdmissionDeniedError) — retryable, but NOT quota exhaustion:
        # must NOT trip the per-project quota breaker.
        self._upload_admission_denied = False
        # Last generic (non-quota, non-admission) upload failure message. The
        # standalone worker reads this to mark the video 'error' (non-retryable)
        # instead of looping it back to 'ready'/'awaiting_upload' forever.
        self._upload_error: str = ""

        # Inter-phase state (computed once, used in subsequent phases)
        self._last_scene_ranges: list[dict] | None = None
        # Final media assets (1:1 with scene_ranges) — kept for the
        # verification report (scripts/test_visual_coherence.py).
        self._last_media_assets: list[dict] | None = None

        # Theme extraction (lazy-loaded, shared across phases)
        self._theme_extractor = None
        self._theme_context = None

    @property
    def scraper(self):
        if self._scraper is None:
            from scrapers.reddit import RedditScraper
            from scrapers.wikipedia import WikipediaScraper
            self._scraper = {
                "wikipedia": WikipediaScraper(config=self.config),
            }
            # Reddit: acceso bloqueado (429/403) y SIN evasión (ni mirrors de
            # terceros ni proxy residencial). Solo se instancia si el operador
            # lo habilita explícitamente tras restablecer un acceso legítimo.
            if str(getattr(self.config, "REDDIT_SOURCE_STATE", "blocked")).lower() != "blocked":
                self._scraper["reddit"] = RedditScraper(config=self.config)
            # ── Secondary scrapers (fallback when primaries yield too little) ──
            self._secondary_scrapers = {}
            # Atlas/Quora lack a working residential proxy (direct 403) and are
            # deliberately disabled by default. Enable per channel only after
            # the egress proxy is healthy.
            if bool(getattr(self.config, "ATLAS_OBSCURA_ENABLED", False)):
                try:
                    from scrapers.atlas_obscura import AtlasObscuraScraper
                    self._secondary_scrapers["atlas_obscura"] = AtlasObscuraScraper(
                        config=self.config,
                    )
                    logger.debug("[%s] Atlas Obscura scraper available as fallback", self.canal)
                except Exception as e:
                    logger.debug("[%s] Atlas Obscura scraper unavailable: %s", self.canal, e)
            if bool(getattr(self.config, "QUORA_ENABLED", False)):
                try:
                    from scrapers.quora import QuoraScraper
                    self._secondary_scrapers["quora"] = QuoraScraper(config=self.config)
                    logger.debug("[%s] Quora scraper available as fallback", self.canal)
                except Exception as e:
                    logger.debug("[%s] Quora scraper unavailable: %s", self.canal, e)
            # Add viral scraper if enabled for this channel
            if getattr(self.config, "VIRAL_ENABLED", False):
                try:
                    from scrapers.youtube_viral import YouTubeViralScraper
                    self._scraper["youtube_viral"] = YouTubeViralScraper(config=self.config)
                except Exception as e:
                    logger.warning("[%s] Could not load viral scraper: %s", self.canal, e)
        return self._scraper

    @property
    def script_gen(self):
        if self._script_gen is None:
            from pipeline.script_generator import ScriptGenerator
            self._script_gen = ScriptGenerator(self.db, self.config)
        return self._script_gen

    @property
    def tts(self):
        if self._tts is None:
            from config.voice_resolver import build_tts_engine
            self._tts = build_tts_engine(self.config)
        return self._tts

    @property
    def media_fetcher(self):
        if self._media_fetcher is None:
            from pipeline.media_fetcher import MediaFetcher
            self._media_fetcher = MediaFetcher(config=self.config)
        return self._media_fetcher

    @property
    def _media_strategy(self) -> dict:
        """Channel MEDIA_STRATEGY with defaults deep-merged (cached)."""
        if not hasattr(self, "_cached_media_strategy"):
            from config import defaults as _def
            channel_strategy = getattr(self.config, "MEDIA_STRATEGY", {}) or {}
            default_strategy = getattr(_def, "MEDIA_STRATEGY", {}) or {}
            merged = dict(default_strategy)
            merged.update(channel_strategy)
            self._cached_media_strategy = merged
        return self._cached_media_strategy

    def _generate_and_inject_visual_bible(
        self, bloques: list[dict], scene_ranges: list[dict] | None
    ) -> None:
        """Generate a visual bible via LLM and inject into the media fetcher.

        Called during ``phase_images`` before media fetching begins.
        On failure the method degrades gracefully — the media fetcher
        falls back to its 3-layer prompt (style + concept + tech).
        """
        from pipeline.visual_bible import VisualBibleGenerator
        from pipeline.visual_coherence import VisualCoherenceEngine

        try:
            n_scenes = len(scene_ranges) if scene_ranges else len(bloques)
            # The final timestamp-derived ranges are the bible's scene units.
            if scene_ranges:
                script_text = "\n\n".join(
                    f"ESCENA_FINAL {i} [{r.get('start', 0):.3f}-{r.get('end', 0):.3f}s]: "
                    f"{r.get('fragment_text') or r.get('texto', '')}"
                    for i, r in enumerate(scene_ranges)
                )
            else:
                script_text = "\n\n".join(
                    b.get("texto", "") for b in bloques if b.get("texto")
                )
            if not script_text or n_scenes == 0:
                logger.warning("[%s] Visual bible: empty script — skipping", self.canal)
                return

            self._emit_progress(43, "images",
                "Generando biblia visual con IA...")

            bible_gen = VisualBibleGenerator(
                script_generator=self.script_gen,
                channel_cfg=self.config,
            )
            bible_model = self._media_strategy.get("visual_bible_model")
            visual_bible = bible_gen.generate(
                script_text=script_text,
                num_scenes=n_scenes,
                model_name=bible_model or None,
                # Fase 3 strict alignment: one text item per scene so padded
                # entries derive their filmable intent from the real fragment.
                scene_texts=scene_ranges if scene_ranges else None,
            )

            # Build coherence engine enriched with the bible
            coherence = VisualCoherenceEngine(self.config, visual_bible.to_dict())

            # Inject into media fetcher
            self.media_fetcher.set_visual_context(
                visual_bible=visual_bible.to_dict(),
                coherence_engine=coherence,
            )
            logger.info(
                "[%s] Visual bible injected: universe=%s..., %d scenes, "
                "entity=%s",
                self.canal,
                visual_bible.visual_universe[:50],
                len(visual_bible.scene_visual_map),
                visual_bible.central_entity.get("type", "none"),
            )
            self._emit_progress(44, "images",
                "Biblia visual generada. Buscando media...")
        except Exception as exc:
            logger.warning(
                "[%s] Visual bible generation failed: %s — proceeding without bible",
                self.canal, exc,
            )

    @property
    def image_fetcher(self):
        """Legacy image fetcher — kept for backward compatibility."""
        if self._image_fetcher is None:
            from pipeline.image_fetcher import ImageFetcher
            self._image_fetcher = ImageFetcher(config=self.config)
        return self._image_fetcher

    @property
    def image_processor(self):
        if self._image_processor is None:
            from pipeline.image_processor import ImageProcessor
            self._image_processor = ImageProcessor(self.config)
        return self._image_processor

    @property
    def video_editor(self):
        if self._video_editor is None:
            from pipeline.video_editor import VideoEditor
            self._video_editor = VideoEditor(self.config)
        return self._video_editor

    @property
    def thumbnail_maker(self):
        if self._thumbnail_maker is None:
            from pipeline.thumbnail_maker import ThumbnailMaker
            self._thumbnail_maker = ThumbnailMaker(self.config)
        return self._thumbnail_maker

    @property
    def metadata_gen(self):
        if self._metadata_gen is None:
            from pipeline.metadata_generator import MetadataGenerator
            self._metadata_gen = MetadataGenerator(self.config)
        return self._metadata_gen

    @property
    def uploader(self):
        if self._uploader is None:
            from pipeline.youtube_uploader import YouTubeUploader
            self._uploader = YouTubeUploader(
                account_name=self.canal,
                db=self.db,
                channel_slug=self.canal,
            )
        return self._uploader

    @property
    def theme_extractor(self):
        """Lazy-loaded ThemeExtractor — extracts visual keywords for content coherence."""
        if self._theme_extractor is None:
            from pipeline.theme_extractor import ThemeExtractor, NicheGuardrailError
            self._theme_extractor = ThemeExtractor(config=self.config)
        return self._theme_extractor

    def _reanchor_theme_from_script(self, script: dict) -> None:
        """Re-anchor the ThemeContext against the FINAL script (P4 fix).

        The theme extracted from the source can drift from the actual narration.
        Re-anchoring era/subject/motifs to the final script keeps stock queries
        and the visual bible coherent with what is actually narrated.
        Fail-open: on any error the previous context is kept.
        """
        if self._theme_context is None or not script:
            return
        bloques = script.get("bloques") or script.get("bloques_json")
        if isinstance(bloques, str):
            import json as _json
            try:
                bloques = _json.loads(bloques)
            except Exception:
                bloques = None
        if not isinstance(bloques, list) or not bloques:
            return
        script_text = "\n\n".join(b.get("texto", "") for b in bloques if isinstance(b, dict))
        if len(script_text.strip()) < 40:
            return
        from pipeline.theme_extractor import reanchor_from_script
        new_ctx = reanchor_from_script(self._theme_context, script_text, config=self.config)
        if new_ctx is not None and new_ctx is not self._theme_context:
            self._theme_context = new_ctx
            self.script_gen.set_theme_context(new_ctx)
            self.media_fetcher.set_theme_context(new_ctx)
            logger.info("[%s] Theme re-anchored from final script", self.canal)

    def _apply_retention_directive(self) -> None:
        """Fase 3: apply the retention directive to the script generator.

        Reads the cached per-channel retention signal (or recomputes it from
        local stats — no network) and stores the directive on the generator so
        every prompt for this video is shaped by measured retention. Fail-open:
        any failure leaves the generator with only the static channel config.
        """
        try:
            from api.services.retention_feedback import get_directive_for_generation
            directive = get_directive_for_generation(
                self.db, self.canal,
                channel_id=self._get_channel_id(),
                cfg=self.config,
            )
            self.script_gen.retention_directive = directive
            if directive:
                logger.info(
                    "[%s] Directiva de retencion aplicada (%d chars)",
                    self.canal, len(directive),
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] retention directive skipped: %s", self.canal, exc)
            try:
                self.script_gen.retention_directive = None
            except Exception:  # noqa: BLE001
                pass

    def _extract_and_set_theme(self, content_text: str, content_title: str = "") -> None:
        """Extract visual theme from content and inject into script gen + media fetcher.

        This ensures the LLM generates search queries with thematic coherence,
        and the media fetcher enriches stock searches with theme keywords.

        Safe to call multiple times — only re-extracts if theme_context is None.
        """
        if self._theme_context is not None:
            return  # already extracted for this pipeline run

        if not content_text or len(content_text.strip()) < 100:
            logger.warning(
                "[%s] Content too short for theme extraction (%d chars) — skipping",
                self.canal, len(content_text.strip()),
            )
            return

        from pipeline.theme_extractor import NicheGuardrailError as _NicheGuardrailError

        try:
            channel_name = getattr(self.config, "CANAL_DISPLAY_NAME", self.canal)
            channel_theme = getattr(self.config, "CANAL_TAGLINE", "")
            niche_keywords = getattr(self.config, "NICHE_KEYWORDS_ENG", None)

            self._theme_context = self.theme_extractor.extract(
                content_text=content_text[:4000],
                channel_name=channel_name,
                channel_theme=channel_theme,
                niche_keywords=niche_keywords,
            )

            if self._theme_context and self._theme_context.theme_keywords_en:
                logger.info(
                    "[%s] Theme extracted: genre=%s era=%s keywords=%s",
                    self.canal,
                    self._theme_context.genre,
                    self._theme_context.era,
                    self._theme_context.theme_keywords_en,
                )

                # Inject into downstream components
                self.script_gen.set_theme_context(self._theme_context)
                self.media_fetcher.set_theme_context(self._theme_context)
            else:
                logger.warning("[%s] Theme extraction returned empty keywords", self.canal)
                self._theme_context = None
        except _NicheGuardrailError:
            raise  # Fatal — propagate to abort the pipeline
        except Exception as exc:
            logger.warning("[%s] Theme extraction failed (non-fatal): %s", self.canal, exc)
            self._theme_context = None

    def cleanup(self):
        """Release heavy resources (Kokoro pipeline) to free RAM between phases.

        Called by generation_service after the video subprocess is spawned
        and at job completion.  Releasing the TTS engine (~500 MB PyTorch model)
        prevents uvicorn from accumulating RAM during the hour-long render.
        """
        import gc
        if self._tts is not None:
            if hasattr(self._tts, 'unload'):
                try:
                    self._tts.unload()
                    logger.info("[%s] Kokoro pipeline unloaded via cleanup()", self.canal)
                except Exception as _exc:
                    logger.debug("[%s] Kokoro unload in cleanup: %s", self.canal, _exc)
            self._tts = None
        gc.collect()
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass
        logger.info("[%s] Orchestrator cleanup complete", self.canal)

    def _emit_progress(self, percent: int, phase: str, message: str, **kwargs) -> None:
        """Fire the progress callback (if set). No-op when running CLI standalone.

        Extra kwargs (current/total/sub_phase/detail...) are forwarded so the
        frontend can show richer data (bytes, scene x/y, sub-phase).
        """
        if self._progress_cb:
            try:
                self._progress_cb(percent, phase, message, **kwargs)
            except Exception:
                pass  # never let progress emission crash the pipeline

    def collect_timing(self) -> dict:
        """Return accumulated phase timings + wall-clock duration.

        Returns:
            dict with keys ``phases`` (phase_name → duration_ms) and
            ``total_duration_ms`` (wall-clock since orchestrator was created).
        """
        if self._pipeline_start is not None:
            total = int((time.time() - self._pipeline_start) * 1000)
        else:
            total = sum(self._timing.get("phases", {}).values())
        return {
            "phases": dict(self._timing.get("phases", {})),
            "total_duration_ms": total,
        }

    def collect_timing_json(self) -> str:
        """collect_timing() as a JSON string — for DB persistence."""
        import json
        return json.dumps(self.collect_timing())

    # ── Phase runners ──────────────────────────────────────────

    def phase_scrape(self) -> int:
        """Scrape new content from all sources. Returns items added."""
        import concurrent.futures
        start = time.time()
        added = 0
        self._emit_progress(5, "scrape", "Buscando historias en Reddit y Wikipedia...")

        # Reddit scraping with per-source timeout (5 min per scraper)
        # Viral scraper: skip in non-viral mode (runs on-demand in _phase_generate_script_viral)
        scraper_names = list(self.scraper.keys())
        active_scrapers = [n for n in scraper_names
                          if not (n == "youtube_viral" and self.source_mode != "viral")]
        n_active = len(active_scrapers) if active_scrapers else 1
        scraper_idx = 0
        for scraper_name, s in self.scraper.items():
            if scraper_name == "youtube_viral" and self.source_mode != "viral":
                logger.debug("[%s] Skipping viral scraper in %s mode", self.canal, self.source_mode)
                continue
            # Stagger progress per scraper: 6→9% range
            scraper_pct = 6 + int((scraper_idx / n_active) * 3)
            scraper_idx += 1
            try:
                timeout = 600 if scraper_name == "youtube_viral" else 300
                progress_msg = (
                    f"Buscando videos virales en YouTube ({scraper_name})..."
                    if scraper_name == "youtube_viral"
                    else f"Scraping {scraper_name}..."
                )
                self._emit_progress(scraper_pct, "scrape", progress_msg)
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(s.save_to_db, self.db)
                    count = future.result(timeout=timeout)
                added += count
                logger.info(f"[{self.canal}] {scraper_name}: {count} items scraped")
            except concurrent.futures.TimeoutError:
                logger.error(f"[{self.canal}] {scraper_name} scrape timed out after {timeout}s")
                _safe_log_error(self.db, self.canal, "scrape", f"timeout after {timeout}s")
            except Exception as e:
                logger.error(f"[{self.canal}] {scraper_name} scrape failed: {e}")
                _safe_log_error(self.db, self.canal, "scrape", str(e))

        # ── Fallback: if primaries yielded too little, try secondaries ──
        MIN_CONTENT_THRESHOLD = 3
        if added < MIN_CONTENT_THRESHOLD and self._secondary_scrapers:
            logger.warning(
                "[%s] Primary scrapers only added %d items (< %d) — "
                "activating secondary scrapers: %s",
                self.canal, added, MIN_CONTENT_THRESHOLD,
                list(self._secondary_scrapers.keys()),
            )
            for scraper_name, s in self._secondary_scrapers.items():
                try:
                    self._emit_progress(8, "scrape",
                                        f"Scraping {scraper_name} (fallback)...")
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(s.save_to_db, self.db)
                        count = future.result(timeout=300)
                    added += count
                    logger.info(
                        "[%s] %s (fallback): %d items scraped",
                        self.canal, scraper_name, count,
                    )
                except Exception as e:
                    logger.error(
                        "[%s] %s fallback scrape failed: %s",
                        self.canal, scraper_name, e,
                    )

        self._emit_progress(10, "scrape", f"Contenido obtenido: {added} fuentes")
        duration_ms = int((time.time() - start) * 1000)
        self._timing["phases"]["scrape"] = duration_ms
        self.db.log_pipeline(self.canal, "scrape", "success",
                             f"Added {added} items", duration_ms=duration_ms)
        return added

    def phase_generate_script(self) -> Optional[dict]:
        """Generate ONE script from unused content. Returns script dict or None.

        When source_mode='viral', uses the pre-translated/adapted viral script
        from raw_content instead of calling the LLM script generator.
        When is_marathon=True, generates a long-form ~1h marathon script.
        """
        start = time.time()
        # Flag de DIFERIMIENTO (no fallo): lo activan los guards de nicho. El
        # worker lo usa para dejar el vídeo en 'draft' (re-planificable) en vez
        # de 'error' (que dispara alerta crítica 'failed'). Se resetea por intento.
        self._script_deferred = False
        # Motivo detallado del último fallo de generación de guion (diagnóstico).
        self._script_failure_reason = ""
        self._experiment_cluster_id = ""

        # ── Fase 2/3: seeding de demanda en TODAS las rutas (0 cuota) ──
        # Antes solo se ejecutaba en la ruta normal; viral y maratón salían por
        # retorno temprano y quedaban sin señal de demanda ni trazabilidad.
        self._seed_topics_from_demand()

        # ── Fase 3/7: directiva de retención en TODAS las rutas (fail-open) ──
        # Antes solo se aplicaba en la ruta normal; viral y maratón no recibían
        # la corrección de retención.
        self._apply_retention_directive()

        if self.source_mode == "viral":
            _res = self._phase_generate_script_viral(start)
            if _res is not None and getattr(self, "_viral_cascade_result", False):
                # La cascada (ideas → original → demanda) ya pasó por la ruta
                # original completa: ranking, guards, dedup, safety y provenance.
                self._viral_cascade_result = False
                return _res
            if self._defer_if_off_niche(_res):
                # Guion viral escrito pero fuera de nicho. Antes se difería y se
                # perdía el trabajo; ahora se intenta UNA cascada a ideas/original
                # (si quedan fuentes) antes de diferir.
                if not getattr(self, "_viral_cascade_used", False):
                    self._script_deferred = False
                    logger.warning(
                        "[%s] guion viral fuera de nicho — cascada a ideas/original",
                        self.canal)
                    _cascade = self._viral_fallback_to_original(start)
                    if _cascade is not None:
                        return _cascade
                    self._script_deferred = True
                return None
            self._record_selection_provenance(_res, route="viral")
            return _res

        # ── Marathon mode: long-form deep script generation ──
        if self.is_marathon:
            _res = self._phase_generate_script_marathon(start)
            if self._defer_if_off_niche(_res):
                return None
            self._record_selection_provenance(_res, route="marathon")
            return _res

        # ── Fase 4: pool más amplio para que el ranking tenga con qué elegir ──
        try:
            _pool = max(5, min(30, int(getattr(
                self.config, "TOPIC_RANKING_POOL_SIZE", 12) or 12)))
        except (TypeError, ValueError):
            _pool = 12
        content_items = self.db.get_unused_content(canal=self.canal, limit=_pool)
        _had_scraped_content = bool(content_items)
        if not content_items:
            # Fallback por demanda de búsqueda (Fase 2, 0 cuota): cubre el caso de
            # scrapers externos bloqueados (Reddit 403/429, Atlas Obscura 403,
            # Quora 0) sin dejar el canal seco. Los candidatos están sesgados al
            # nicho por construcción (seeds + autocomplete), así que pasan el
            # niche-guard. (Fix oct 2026: canales "secos" → publish_coverage_dry.)
            content_items = self._demand_items_as_content(limit=_pool)
            if content_items:
                logger.warning(
                    "[%s] Sin fuentes scrapeadas — usando %d candidato(s) de "
                    "demanda de búsqueda como respaldo", self.canal, len(content_items))
        # ── I-06: largos sembrados desde shorts ganadores ──────────────
        # Si había fuentes scrapeadas, se añaden ADEMÁS los temas sembrados
        # desde shorts (topic_demand_candidates source='shorts_winner') para que
        # no queden inertes en la tabla. El ranking y el guard semántico siguen
        # aplicando después.
        if _had_scraped_content:
            try:
                from config.growth_experiment import intervention_enabled as _iv_en
                _i06_on = bool(_iv_en("I-06"))
            except Exception:  # noqa: BLE001
                _i06_on = True
            if _i06_on:
                _shorts_items = self._shorts_winner_items(limit=3)
                if _shorts_items:
                    _existing = {
                        " ".join(str((ci.get("title") or ci.get("text") or "")).lower().split())
                        for ci in content_items
                    }
                    _extra = [
                        it for it in _shorts_items
                        if " ".join(str(it.get("title") or "").lower().split()) not in _existing
                    ]
                    if _extra:
                        content_items = _extra + content_items
                        logger.info(
                            "[%s] I-06: añadidos %d tema(s) sembrado(s) desde shorts ganadores",
                            self.canal, len(_extra),
                        )
        # ── Motor multifuente de ideas: banco READY → pool ────────────
        # Las ideas del banco se añaden ADEMÁS de las fuentes existentes (no
        # las sustituyen) y pasan por el mismo ranking, niche-guard, dedup,
        # content_safety y provenance. IDEA_ENGINE_MODE=off/shadow → no toca.
        if self._ideas_enabled():
            try:
                _idea_items = self._idea_content_items(limit=min(5, _pool))
                if _idea_items:
                    content_items = _idea_items + list(content_items or [])
                    logger.info("[%s] motor de ideas: %d idea(s) READY añadidas al pool",
                                self.canal, len(_idea_items))
            except Exception as _ex:  # noqa: BLE001
                logger.debug("[%s] ideas pool no disponible (fail-open): %s", self.canal, _ex)
        if not content_items:
            if getattr(self, "_last_demand_all_off_niche", False):
                logger.warning(
                    "[%s] Sin fuentes y todos los candidatos de demanda son "
                    "off-niche (semántico) — difiriendo", self.canal,
                )
                self._emit_niche_defer_alert("candidatos de demanda off-niche")
                if not self._niche_decision:
                    self._niche_decision = "off_niche"
                self._script_deferred = True
                return None
            logger.warning(f"[{self.canal}] No unused content available for script generation")
            self.db.log_pipeline(self.canal, "script", "skipped",
                                 "No unused content")
            return None

        # ── Fase 4: ranking multi-señal (orden, nunca bloqueo) ──
        # Combina demanda real (autocomplete), afinidad de nicho, señal
        # editorial (tensión narrativa), potencial visual, novedad frente a
        # temas recientes y calidad de fuente. Si algo falla se conserva el
        # orden original (fail-open). Los gates (nicho, safety, factual) se
        # aplican aparte: esto solo decide el orden.
        self._last_ranking = []
        try:
            from pipeline.topic_demand import rank_labels
            from pipeline.topic_ranking import is_disabled, rank_candidates

            if not is_disabled(self.db, self.config):
                _labels = [
                    (ci.get("title") or ci.get("text") or "")[:120]
                    for ci in content_items
                ]
                _demand = {lbl: sc for lbl, sc in rank_labels(_labels)}
                _pillars, _usage = self._pillar_context()
                _ranked = rank_candidates(
                    content_items,
                    cfg=self.config,
                    demand_scores=_demand,
                    recent_texts=self._recent_topic_texts(),
                    day_key=self._ranking_day_key(),
                    channel_slug=self.canal,
                    route="original",
                    pillars=_pillars,
                    pillar_usage=_usage,
                )
                self._last_ranking = _ranked
                content_items = [r.source_item for r in _ranked]
                logger.info(
                    "[%s] ranking: %s",
                    self.canal,
                    " | ".join(
                        f"{r.label[:42]}={r.score:.2f}" for r in _ranked[:3]
                    ),
                )
        except Exception as _dm_exc:  # noqa: BLE001
            logger.warning(
                f"[{self.canal}] topic ranking error (fail-open): {_dm_exc}"
            )

        # ── W4: guardia de nicho — prioriza fuentes del nicho del canal ──
        # No bloquea por sí sola: solo descarta fuera-de-nicho cuando queda al
        # menos una fuente on-niche (evita la inanición del canal).
        try:
            _strict_niche = bool(getattr(self, "config", None)
                                 and getattr(self.config, "NICHE_GUARD_STRICT", False))
            content_items, _niche_dropped = self._filter_on_niche_marking_demand(
                content_items,
                getattr(self, "config", None),
                strict=_strict_niche,
            )
            if _strict_niche and not content_items:
                # Reintento con candidatos de demanda de búsqueda antes de diferir:
                # si las fuentes scrapeadas eran todas fuera de nicho pero hay
                # demanda on-niche persistida, es preferible guionar por ella que
                # dejar el canal seco.
                _demand_items = self._demand_items_as_content(limit=_pool)
                if _demand_items:
                    content_items, _ = self._filter_on_niche_marking_demand(
                        _demand_items,
                        getattr(self, "config", None),
                        strict=True,
                    )
                    if content_items:
                        logger.info(
                            "[%s] niche-guard: recuperado con %d candidato(s) de demanda on-niche",
                            self.canal, len(content_items))
            if _strict_niche and not content_items:
                logger.warning(
                    "[%s] niche-guard estricto: sin fuentes on-niche — difiriendo "
                    "la selección en vez de publicar fuera de nicho", self.canal)
                self._emit_niche_defer_alert("sin fuentes on-niche")
                # Señal explícita al worker: esto es un DIFERIMIENTO, no un fallo
                # terminal. El worker lo convierte en vídeo 'draft' + slot
                # cancelado (re-planificable) en vez de 'error' (que dispara la
                # alerta crítica 'failed'). Fix oct 2026.
                self._script_deferred = True
                return None
            if _niche_dropped:
                logger.info(
                    "[%s] niche-guard: %d fuente(s) fuera de nicho descartadas",
                    self.canal, _niche_dropped,
                )
        except Exception as _ng_exc:  # noqa: BLE001
            logger.warning(f"[{self.canal}] niche-guard error (fail-open): {_ng_exc}")

        # ── W4bis: guardia SEMÁNTICA de nicho (canal2-5, fail-closed) ──
        # El guard de tokens no detecta deriva de nicho (p.ej. "psicología"
        # genérica en canal5). Para participantes del experimento se clasifica
        # cada candidato con EDITORIAL_IDENTITY; un rechazo o un fallo del
        # clasificador descarta el candidato. Si no queda ninguno se DIFIERE.
        try:
            from config.growth_experiment import is_participant as _is_growth_participant
            _sem_participant = bool(_is_growth_participant(self.canal))
        except Exception:
            _sem_participant = False
        if _sem_participant and content_items:
            _sem_kept = []
            _sem_rejected = 0
            _sem_clf_failed = 0
            _sem_last_reject = None
            for _ci in content_items:
                _ctext = f"{_ci.get('title') or ''} {_ci.get('text') or ''}"[:400]
                _ev = self._semantic_niche_eval(_ctext)
                if _ev.get("applied") and not _ev.get("allowed"):
                    if _ev.get("reason") == "clasificador_fallo":
                        # El clasificador LLM no respondió (p.ej. proveedor sin
                        # saldo). NO es un rechazo de nicho: no se marca el
                        # candidato como consumido y no se cuenta como
                        # off-niche. Si todos fallan, se difiere con causa LLM.
                        _sem_clf_failed += 1
                        continue
                    _sem_rejected += 1
                    _sem_last_reject = _ev
                    self._discard_candidate(_ci, demand_status="rejected")
                    continue
                _sem_kept.append(_ci)
            content_items = _sem_kept
            if _sem_last_reject is not None:
                self._set_niche_state_from_eval(_sem_last_reject)
            if not content_items:
                _demand_fallback = self._demand_items_as_content(limit=_pool)
                for _ci in _demand_fallback:
                    _ctext = f"{_ci.get('title') or ''} {_ci.get('text') or ''}"[:400]
                    _ev = self._semantic_niche_eval(_ctext)
                    if _ev.get("applied") and not _ev.get("allowed"):
                        self._set_niche_state_from_eval(_ev)
                        # Clasificador caído: no se marca el candidato como
                        # rechazado de forma permanente, sólo se evita
                        # reintroducirlo en este intento.
                        if _ev.get("reason") == "clasificador_fallo":
                            self._suppress_demand_query(_ci.get("demand_query"))
                        else:
                            self._discard_candidate(_ci, demand_status="rejected")
                        continue
                    content_items.append(_ci)
            if not content_items:
                if _sem_clf_failed and not _sem_rejected:
                    logger.warning(
                        "[%s] niche-guard semántico: clasificador LLM no disponible "
                        "(%d candidato(s) sin evaluar) — difiriendo sin consumir "
                        "candidatos", self.canal, _sem_clf_failed,
                    )
                    self._script_deferred = True
                    return None
                logger.warning(
                    "[%s] niche-guard semántico: sin fuentes on-niche — difiriendo",
                    self.canal,
                )
                self._emit_niche_defer_alert("sin fuentes on-niche (semántico)")
                if not self._niche_decision:
                    self._niche_decision = "off_niche"
                self._script_deferred = True
                return None
            if _sem_rejected:
                logger.info(
                    "[%s] niche-guard semántico: %d fuente(s) fuera de nicho descartadas",
                    self.canal, _sem_rejected,
                )

        # ── Anti-strike: filtro de seguridad de contenido ─────────────
        # Rechaza temas sensibles (menores, autolesión, claims médicos, violencia
        # gráfica, desinformación sanitaria) antes de guionar. Itera sobre los
        # candidatos: si un topic se marca, se descarta (mark_content_used) y se
        # prueba con el siguiente, evitando long-forms sobre temas que YouTube
        # elimina.
        #
        # Anti-repetición (v58): además, se descarta cualquier fuente cuya
        # temática ya haya sido consumida (long-form o short previo del canal).
        _dedup_channel_id = self._get_channel_id()
        self._script_failure_reason = ""
        # ── Diagnóstico de rechazos (nov 2026) ──
        # El error genérico "sin contenido disponible; fuentes vacías o
        # candidatos rechazados por seguridad" obligaba a bucear en logs ya
        # rotados para saber POR QUÉ no hubo guion (ej. video #3372). Se cuentan
        # los rechazos y el motivo viaja en el mensaje del job.
        self._script_reject = {"candidates": len(content_items),
                               "dedup": 0, "safety": 0, "empty_text": 0}
        for content_item in content_items:
            _ct = content_item.get("text", "")
            _ct_title = content_item.get("title", "")

            # ── Tema ya consumido → descartar fuente y seguir ──
            # T1.1/T1.2 del experimento: dedup por tokens + embeddings del
            # proveedor IA, y veto cruzado entre canales (un tema ya tratado por
            # otro canal tampoco se repite).
            try:
                if _dedup_channel_id is not None:
                    _dup, _dup_label = self.db.is_topic_consumed_semantic(
                        _dedup_channel_id, _ct_title,
                        config=getattr(self, "config", None),
                        cross_channel=True,
                    )
                    if _dup:
                        logger.info(
                            "[%s] Fuente descartada por tema ya consumido: '%s' ~ '%s'",
                            self.canal, (_ct_title or _ct)[:70], (_dup_label or "")[:70],
                        )
                        self._script_reject["dedup"] += 1
                        self._discard_candidate(content_item, demand_status="used")
                        # La idea del banco que produjo este candidato se rechaza
                        # también: si sigue READY se vuelve a ofrecer en cada
                        # pasada (bucle READY → dedup → READY, canal2 dic-2026).
                        if content_item.get("idea_id"):
                            try:
                                from pipeline.ideas import selector as _ideas_sel
                                from pipeline.ideas.store import IdeaStore as _IdeaStore
                                _ideas_sel.reject_idea(
                                    _IdeaStore(), int(content_item["idea_id"]),
                                    reason="TOPIC_CONSUMED",
                                    detail=str(_dup_label or ""),
                                )
                            except Exception as _irj:  # noqa: BLE001
                                logger.debug("[%s] reject_idea (dedup) falló: %s",
                                             self.canal, _irj)
                        try:
                            self.db.bump_system_counter("topic_dedup_rejected")
                        except Exception:  # noqa: BLE001
                            pass
                        continue
            except Exception as _td_exc:
                logger.warning(f"[{self.canal}] topic-dedup check error (fail-open): {_td_exc}")

            try:
                from pipeline.content_safety import classify_topic_safety
                _verdict = classify_topic_safety(
                    topic=_ct_title, title=_ct_title,
                    script_texts=[_ct],
                    config=getattr(self, "config", None),
                    use_llm=False,  # determinista: barato para filtrar candidatos
                )
            except Exception as _cs_exc:
                logger.warning(f"[{self.canal}] Content-safety check error (fail-open): {_cs_exc}")
                _verdict = None
            if _verdict is not None and not _verdict.safe:
                logger.warning(
                    "[%s] Contenido rechazado por seguridad: '%s' — %s (probando siguiente)",
                    self.canal, (_ct_title or _ct)[:80], _verdict.reason,
                )
                self._script_reject["safety"] += 1
                self._discard_candidate(content_item, demand_status="rejected")
                if content_item.get("idea_id"):
                    try:
                        from pipeline.ideas import selector as _ideas_sel2
                        from pipeline.ideas.store import IdeaStore as _IdeaStore2
                        _ideas_sel2.reject_idea(
                            _IdeaStore2(), int(content_item["idea_id"]),
                            reason="RISK_FLAG", detail=content_item.get("source") or "")
                    except Exception as _irj2:  # noqa: BLE001
                        logger.debug("[%s] reject_idea (safety) falló: %s",
                                     self.canal, _irj2)
                continue
            # Tema seguro → generar guion con este item.
            break
        else:
            _rej = getattr(self, "_script_reject", {}) or {}
            logger.warning(
                "[%s] Sin guion: %d candidato(s) rechazados (dedup=%d, "
                "seguridad=%d)", self.canal, _rej.get("candidates", 0),
                _rej.get("dedup", 0), _rej.get("safety", 0),
            )
            self._script_failure_reason = (
                f"sin contenido disponible ({_rej.get('candidates', 0)} candidato(s); "
                f"descartados por tema ya consumido={_rej.get('dedup', 0)}, "
                f"por filtro de seguridad={_rej.get('safety', 0)})"
            )
            return None

        # ── Reserva atómica de la idea del banco (un solo worker la consume) ──
        self._last_selected_source = content_item.get("source")
        _idea_id = content_item.get("idea_id")
        _idea_store = None
        if _idea_id:
            try:
                from pipeline.ideas import selector as _ideas_selector
                from pipeline.ideas.store import IdeaStore as _IdeaStore
                _idea_store = _IdeaStore()
                _idea_job = f"{self.canal}:{int(time.time())}"
                if not _ideas_selector.try_reserve(_idea_store, int(_idea_id), job_id=_idea_job):
                    logger.info(
                        "[%s] idea %s ya reservada/consumida por otro worker — descartando candidato",
                        self.canal, _idea_id)
                    self.db.mark_content_used(content_item.get("id"))
                    return self.phase_generate_script()
            except Exception as _ir:  # noqa: BLE001
                logger.warning("[%s] reserva de idea falló (fail-open): %s", self.canal, _ir)
                _idea_store = None

        # ── Marca de consumo del candidato de demanda (evita repetición) ──
        if content_item.get("source") == "topic_demand" and content_item.get("demand_query"):
            try:
                self._experiment_cluster_id = str(
                    content_item.get("experiment_cluster_id") or ""
                )
                _cid = self._get_channel_id()
                if _cid is not None:
                    self.db.mark_topic_demand_used(_cid, content_item["demand_query"])
            except Exception as _mdq:  # noqa: BLE001
                logger.debug("[%s] mark_topic_demand_used failed: %s", self.canal, _mdq)

        # ── Extract visual theme BEFORE script generation (Bug fix: ThemeExtractor was dead code) ──
        content_text = content_item.get("text", "")
        content_title = content_item.get("title", "")
        self._extract_and_set_theme(content_text, content_title)

        self._emit_progress(15, "script", "Eligiendo mejor contenido y generando guion con IA...")
        result = self.script_gen.generate(content_item)

        # ── Motivo estructurado del fallo (dic 2026) ──
        # Si el generador descartó el guion (p.ej. "LLM no disponible: sin
        # saldo/cuota" o "guion truncado"), ese motivo viaja al job/vídeo para
        # que el error sea informativo y los fallos transitorios se reintenten.
        if not result:
            _llm_reason = getattr(self.script_gen, "last_failure_reason", "") or ""
            if _llm_reason:
                self._script_failure_reason = _llm_reason

        # ── Banco de ideas: consumir si hubo guion, liberar si falló ──
        if _idea_id and _idea_store is not None:
            try:
                from pipeline.ideas import selector as _ideas_selector
                if result:
                    _ideas_selector.consume(_idea_store, int(_idea_id),
                                            script_id=result.get("id"))
                else:
                    _ideas_selector.release(_idea_store, int(_idea_id), reason="script_failed")
            except Exception as _ic:  # noqa: BLE001
                logger.debug("[%s] transición de idea falló: %s", self.canal, _ic)

        # ── P4 fix: re-anchor the theme to the FINAL script (source may drift) ──
        if result:
            self._reanchor_theme_from_script(result)

        # ── Anti-strike: verificación post-guion (el LLM puede enmarcar un
        # tema neutro de forma sensible) ──
        if result:
            try:
                from pipeline.content_safety import classify_topic_safety
                _tit = (result.get("titulo")
                        or (result.get("titulo_options") or [None])[0]
                        or "")
                _guion = result.get("guion", "") or ""
                _post = classify_topic_safety(
                    topic=_tit, title=_tit, script_texts=[_guion],
                    config=getattr(self, "config", None),
                )
                if not _post.safe:
                    logger.warning(
                        "[%s] Guion rechazado por seguridad (post-guion): '%s' — %s",
                        self.canal, _tit[:80], _post.reason,
                    )
                    self._discard_candidate(content_item, demand_status="rejected")
                    # A safe source may still become unsafe after the LLM
                    # reframes it. Consume that candidate and continue with
                    # the next source instead of turning one rejection into
                    # channel-wide starvation.
                    return self.phase_generate_script()
            except Exception as _pc_exc:
                logger.warning(f"[{self.canal}] Post-guion safety check error (fail-open): {_pc_exc}")

        # ── Anti-repetición (v58): marcar la temática como consumida ──
        if result and _dedup_channel_id is not None:
            try:
                _consumed_label = (
                    result.get("titulo")
                    or (result.get("titulo_options") or [None])[0]
                    or content_title
                )
                if self.db.mark_topic_consumed(
                    _dedup_channel_id, _consumed_label, "longform", result.get("id")
                ):
                    logger.info(
                        "[%s] Temática marcada como consumida: '%s'",
                        self.canal, str(_consumed_label)[:70],
                    )
            except Exception as _mtc:
                logger.warning(f"[{self.canal}] mark_topic_consumed failed: {_mtc}")

        duration_ms = int((time.time() - start) * 1000)

        self._timing["phases"]["script"] = duration_ms
        if result:
            words = len(result.get("guion", "").split()) if result.get("guion") else 0
            self._emit_progress(23, "script", f"Guion generado: {words} palabras, {result.get('id')}")
            self.db.log_pipeline(self.canal, "script", "success",
                                 f"Script {result.get('id')} generated",
                                 content_id=result.get("id"),
                                 duration_ms=duration_ms)
        else:
            _safe_log_error(self.db, self.canal, "script", "Script generation failed")
            # Note: duration_ms logging lost in error path, but safety-first
        if result and self._defer_if_off_niche(result):
            return None
        if result:
            self._record_selection_provenance(result, route="original")
        return result

    def _ranking_day_key(self) -> str:
        """Día natural de Madrid (YYYY-MM-DD) para la asignación piloto/control."""
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo("Europe/Madrid")).date().isoformat()
        except Exception:  # noqa: BLE001
            from datetime import date
            return date.today().isoformat()

    def _ideas_enabled(self) -> bool:
        """¿El motor multifuente de ideas puede alimentar el pool de este canal?"""
        try:
            from pipeline.ideas.selector import mode_allows_channel
            return bool(mode_allows_channel(self.canal, self.config))
        except Exception:  # noqa: BLE001
            return False

    def _idea_content_items(self, limit: int = 5) -> list[dict]:
        """Ideas READY del banco, materializadas como filas de raw_content."""
        try:
            from pipeline.ideas import selector as _ideas_selector
            from pipeline.ideas.store import IdeaStore as _IdeaStore
            cid = self._get_channel_id()
            if cid is None:
                return []
            return _ideas_selector.idea_content_items(_IdeaStore(), cid, self.canal, limit=limit)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] ideas content items no disponibles: %s", self.canal, exc)
            return []

    def _recent_topic_texts(self) -> list[str]:
        """Títulos recientes del canal para novedad/diversidad (Fase 4)."""
        try:
            cid = self._get_channel_id()
            if cid is None:
                return []
            limit = int(getattr(self.config, "TOPIC_RANKING_RECENT_WINDOW", 20) or 20)
            return self.db.get_recent_topic_titles(cid, limit=max(1, min(50, limit)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] recent topics unavailable: %s", self.canal, exc)
            return []

    def _pillar_context(self) -> tuple[list[dict], dict[str, float]]:
        """Resolve pillars and their recent usage (fail-open)."""
        try:
            from config.content_pillars import pillar_usage, resolve_pillars
            pillars = resolve_pillars(self.config)
            if not pillars:
                return [], {}
            cid = self._get_channel_id()
            records = (
                self.db.get_recent_selection_signals(cid, limit=20)
                if cid is not None and hasattr(self.db, "get_recent_selection_signals")
                else []
            )
            return pillars, pillar_usage(records)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] pillar context unavailable: %s", self.canal, exc)
            return [], {}

    def _record_script_route(self, route: str) -> None:
        """Cuenta por día la ruta/fuente que produjo (o difirió) el guion (F6)."""
        try:
            import json as _json_route
            day = self._ranking_day_key()
            key = f"script_route_{day}"
            cur = self.db.get_system_state(key) or "{}"
            try:
                data = _json_route.loads(cur) if cur else {}
            except Exception:  # noqa: BLE001
                data = {}
            if not isinstance(data, dict):
                data = {}
            data[route] = int(data.get(route, 0)) + 1
            self.db.set_system_state(key, _json_route.dumps(data, ensure_ascii=False))
        except Exception as _rr:  # noqa: BLE001
            logger.debug("[%s] script route counter falló: %s", getattr(self, "canal", "?"), _rr)

    def _record_selection_provenance(self, result, route: str) -> None:
        """F3/F4: registra por qué se eligió el tema (auditable, fail-open)."""
        if not result or self.db is None:
            return
        route = getattr(self, "_provenance_route_override", None) or route
        self._record_script_route(route)
        try:
            cid = self._get_channel_id()
            topic = ""
            for key in ("viral_original_title", "titulo_selected", "titulo"):
                if result.get(key):
                    topic = str(result[key])
                    break

            best_q, best_score = "", 0.0
            try:
                from pipeline.topic_dedup import topic_tokens
                t_tokens = topic_tokens(topic) if topic else set()
                for c in (getattr(self, "_demand_candidates", []) or []):
                    q = c.get("query", "")
                    sc = float(c.get("demand_score") or 0)
                    if t_tokens and (t_tokens & topic_tokens(q)):
                        if sc > best_score:
                            best_q, best_score = q, sc
                    elif not best_q and sc > best_score:
                        best_q, best_score = q, sc
            except Exception:  # noqa: BLE001
                pass

            niche = 0.0
            try:
                from pipeline.niche_guard import niche_fit_score
                niche = float(niche_fit_score(topic, self.config))
            except Exception:  # noqa: BLE001
                pass

            # Fase 4: desglose del ranking que eligió este tema (si existe).
            ranked = None
            try:
                from pipeline.topic_dedup import topic_tokens as _tt
                t_tokens = _tt(topic) if topic else set()
                for cand in (getattr(self, "_last_ranking", None) or []):
                    c_tokens = _tt(cand.label or "")
                    if t_tokens and len(t_tokens & c_tokens) >= 2:
                        ranked = cand
                        break
                if ranked is None and (getattr(self, "_last_ranking", None) or []):
                    ranked = self._last_ranking[0]
            except Exception:  # noqa: BLE001
                ranked = None

            signals_json = ""
            editorial_label = ""
            pilot_group = ""
            rank_reason = ""
            novelty_ok = True
            if ranked is not None:
                import json as _json
                signals_json = _json.dumps(ranked.signals, ensure_ascii=False)
                editorial_label = ranked.editorial_label or ""
                pilot_group = ranked.pilot_group or ""
                rank_reason = ranked.reason or ""
                novelty_ok = float(ranked.signals.get("novelty", 1.0)) >= 0.5
            elif topic:
                # Rutas sin pool ordenado (maratón, viral explícito): se
                # etiqueta igual el tema para que la Fase 6 pueda medirlo.
                import json as _json
                from pipeline.editorial_policy import (
                    editorial_label as _ed_label,
                    editorial_score as _ed_score,
                    pilot_decision as _pilot,
                )
                _score = _ed_score(topic, self.config)
                _pillar_name, _pillar_score = "", 0.0
                try:
                    from config.content_pillars import match_pillar, resolve_pillars
                    _pillar_name, _pillar_score = match_pillar(
                        topic, resolve_pillars(self.config)
                    )
                except Exception:  # noqa: BLE001
                    pass
                signals_json = _json.dumps({
                    "editorial": _score,
                    "pillar": _pillar_name,
                    "pillar_score": _pillar_score,
                }, ensure_ascii=False)
                editorial_label = _ed_label(topic, self.config)
                pilot_group = _pilot(self.canal, self._ranking_day_key(), self.config)
                rank_reason = f"rank=n/a; editorial={_score:.2f}"

            self.db.record_selection_provenance(
                channel_id=cid, entity_type="script", entity_id=result.get("id"),
                route=route, topic=topic, demand_query=best_q,
                source=(getattr(self, "_last_selected_source", None) or "autocomplete"),
                demand_score=best_score, niche_fit=niche,
                novelty_ok=novelty_ok,
                reason=(f"ruta={route}; demanda={'sí' if best_q else 'no'}; "
                        f"nicho={niche:.2f}"
                        + (f"; {rank_reason}" if rank_reason else ""))[:500],
                signals_json=signals_json,
                editorial_label=editorial_label,
                pilot_group=pilot_group,
            )
            if best_q and cid:
                self.db.mark_topic_demand_used(cid, best_q)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] selection provenance error (fail-open): %s",
                         self.canal, exc)

    def _emit_niche_defer_alert(self, reason: str) -> None:
        """Alerta de sistema cuando se difiere por coherencia de nicho (F4)."""
        try:
            from api.services.lifecycle_monitor import emit_alert
            # entity_id = channel_id: el dedup de pipeline_alerts por
            # (entity_type, entity_id, alert_type) debe ser POR CANAL. Con
            # entity_id=0 todas las alertas colisionaban y las de un canal
            # sobrescribían el mensaje/metadata de otro.
            channel_id = self._get_channel_id()
            emit_alert(
                db=self.db, entity_type="system", entity_id=channel_id,
                channel_id=channel_id,
                alert_type="topic_off_niche_deferred", severity="warning",
                title=f"[{self.canal}] Selección diferida por nicho",
                message=(f"No hay tema que encaje con el nicho del canal ({reason}). "
                         "Se difiere en vez de publicar contenido fuera de nicho."),
                metadata={"reason": reason, "channel": self.canal},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] niche-defer alert failed: %s", self.canal, exc)

    def _niche_exploration_allowed(self) -> bool:
        """True if this channel still has soft-niche exploration quota this week."""
        try:
            pct = float(getattr(self.config, "NICHE_STRETCH_ALLOWANCE_PCT", 0.15) or 0.0)
            if pct <= 0:
                return False
            channel_id = self._get_channel_id()
            if not channel_id:
                return False
            with self.db._connect() as conn:
                row = conn.execute(
                    """SELECT COUNT(*) AS total,
                              SUM(COALESCE(niche_stretch, 0)) AS stretch
                       FROM videos
                       WHERE channel_id = ?
                         AND created_at >= datetime('now', '-7 days')
                         AND status IN ('generating','ready','awaiting_upload',
                                        'uploaded_private','warming','scheduled',
                                        'published','validation_failed')""",
                    (channel_id,),
                ).fetchone()
            total = int((row["total"] if row else 0) or 0)
            used = int((row["stretch"] if row else 0) or 0)
            allowed = max(1, int(total * pct))
            if used < allowed:
                return True
            logger.info(
                "[%s] niche stretch quota exhausted (%d/%d in 7d) — deferring adjacent theme",
                self.canal, used, allowed,
            )
            return False
        except Exception as exc:  # noqa: BLE001 — fail-open to avoid starvation
            logger.debug("[%s] niche quota check failed (fail-open): %s", self.canal, exc)
            return True

    def _semantic_niche_eval(self, text: str) -> dict:
        """Evalúa el nicho semánticamente (fail-closed para canal2-5)."""
        try:
            from pipeline.niche_semantic import evaluate_topic
            return evaluate_topic(self.db, getattr(self, "canal", ""), text)
        except Exception as _exc:  # noqa: BLE001
            logger.warning("[%s] semantic niche guard error: %s", self.canal, _exc)
            try:
                from config.growth_experiment import is_participant, EXPERIMENT_SLUGS
                if is_participant(getattr(self, "canal", "")):
                    return {
                        "applied": True, "allowed": False, "decision": "off_niche",
                        "fit": 0.0, "pilar": None,
                        "reason": "semantic_guard_error", "cached": False,
                    }
            except Exception:
                pass
            return {
                "applied": False, "allowed": True, "decision": "",
                "fit": None, "pilar": None, "reason": "no_participante",
                "cached": False,
            }

    def _set_niche_state_from_eval(self, ev: dict) -> None:
        if not ev:
            return
        try:
            fit = float(ev.get("fit") or 0.0)
        except (TypeError, ValueError):
            fit = 0.0
        self._niche_score = fit
        self._niche_fit = fit
        self._niche_pilar = str(ev.get("pilar") or "")
        self._niche_reason = str(ev.get("reason") or "")
        if ev.get("allowed"):
            decision = str(ev.get("decision") or "on_niche")
        else:
            decision = "off_niche"
        self._niche_decision = decision
        self._niche_stretch = bool(
            ev.get("allowed") and decision == "stretch"
        )

    def _defer_if_off_niche(self, result) -> bool:
        """Difiere un guion fuera de nicho; en modo soft permite adyacentes.

        - ``on_niche``: se publica.
        - ``stretch`` y queda cupo semanal: se publica marcado como exploración.
        - ``off_niche`` o sin cupo: se difiere (no se publica random).

        Para participantes del experimento (canal2-5) se aplica además la
        guardia semántica fail-closed: ``off_niche``, ``stretch`` con
        ``fit < NICHE_SEMANTIC_STRETCH_MIN_FIT`` o fallo del clasificador se
        difieren.
        """
        if not result or self.db is None:
            return False
        title = (result.get("viral_original_title")
                 or result.get("titulo")
                 or (result.get("titulo_options") or [None])[0] or "")
        if not title:
            return False
        try:
            from config.growth_experiment import is_participant
            participant = bool(is_participant(getattr(self, "canal", "")))
        except Exception:
            participant = False
        strict = bool(getattr(self.config, "NICHE_GUARD_STRICT", False))
        if not strict and not participant:
            return False
        decision, score = "on_niche", 0.0
        if strict:
            try:
                from pipeline.niche_guard import is_on_niche, niche_decision
                # Keep the legacy hook for callers/tests that monkeypatch
                # is_on_niche; soft mode only refines an already-allowed theme.
                if not is_on_niche(str(title), self.config):
                    decision, score = "off_niche", 0.0
                else:
                    decision, score = niche_decision(str(title), self.config)
            except Exception:  # noqa: BLE001
                if not participant:
                    return False  # legacy fail-open for non-participants
                decision, score = "", 0.0
        sem = self._semantic_niche_eval(str(title)) if participant else None
        if sem and sem.get("applied"):
            self._set_niche_state_from_eval(sem)
            if not sem.get("allowed"):
                logger.warning(
                    "[%s] Tema fuera de nicho (semántico, fit=%.2f, pilar=%s) — "
                    "guion diferido: '%s' (%s)",
                    self.canal, float(sem.get("fit") or 0.0),
                    sem.get("pilar") or "-", str(title)[:90],
                    sem.get("reason") or "",
                )
                self._emit_niche_defer_alert("tema fuera de nicho (semántico)")
                self._script_deferred = True
                self._record_script_route("deferred:niche")
                return True
            if decision == "off_niche":
                self._niche_decision = "off_niche"
                self._niche_stretch = False
                logger.warning(
                    "[%s] Tema fuera de nicho (veto de nicho) — guion diferido: '%s'",
                    self.canal, str(title)[:90],
                )
                self._emit_niche_defer_alert("tema fuera de nicho")
                self._script_deferred = True
                self._record_script_route("deferred:niche")
                return True
            sem_decision = str(sem.get("decision") or "on_niche")
            decision = "stretch" if (
                sem_decision == "stretch" or decision == "stretch"
            ) else "on_niche"
        else:
            self._niche_score = float(score or 0.0)
            self._niche_fit = float(score or 0.0)
        self._niche_decision = decision
        if decision == "on_niche":
            self._niche_stretch = False
            return False
        if decision == "stretch" and self._niche_exploration_allowed():
            self._niche_stretch = True
            logger.info(
                "[%s] niche stretch allowed (score=%.2f): '%s'",
                self.canal, self._niche_score, str(title)[:90],
            )
            return False
        self._niche_stretch = False
        logger.warning(
            "[%s] Tema fuera de nicho (%s, score=%.2f) — guion diferido: '%s'",
            self.canal, decision, self._niche_score, str(title)[:90])
        self._emit_niche_defer_alert("tema fuera de nicho")
        self._script_deferred = True
        self._record_script_route("deferred:niche")
        return True

    def _get_viral_scraper(self):
        """Get or create the YouTubeViralScraper instance for on-demand use.

        Returns None if viral is not enabled or scraper cannot be loaded.
        """
        if getattr(self, "_viral_scraper_instance", None) is not None:
            return self._viral_scraper_instance

        if not getattr(self.config, "VIRAL_ENABLED", False):
            return None

        try:
            from scrapers.youtube_viral import YouTubeViralScraper
            self._viral_scraper_instance = YouTubeViralScraper(config=self.config)
            self._viral_scraper_instance._db = self.db  # for URL dedup checks
            return self._viral_scraper_instance
        except Exception as e:
            logger.warning("[%s] Could not load viral scraper: %s", self.canal, e)
            return None

    @staticmethod
    def _build_viral_fallback_dict(processed: dict, db_id: Optional[int]) -> dict:
        """Build a viral_content pseudo-dict from processed candidate data.

        When the DB insert/update fails (e.g., race condition, transient error),
        this builds a dict with all the fields needed for script generation.
        It does NOT set a fake raw_content id (id is None/null → FK-safe).
        """
        result = {
            "source_mode": "viral",
            "viral_script_es": processed.get("viral_script_es", ""),
            "viral_original_title": processed.get("viral_original_title", ""),
            "viral_original_video_url": processed.get("viral_original_video_url", ""),
            "viral_original_thumbnail_url": processed.get("viral_original_thumbnail_url"),
            "viral_meta_json": processed.get("viral_meta_json", "{}"),
            "viral_score": processed.get("viral_score", 0),
            "viral_views": processed.get("viral_views", 0),
        }
        # Only set id if we have a valid one from DB
        if db_id:
            result["id"] = db_id
        return result

    def _pick_viral_candidate(self, candidates: list[dict]) -> dict | None:
        """Elige candidato viral con bonus editorial ACOTADO (Fase 4).

        Solo puede reordenar candidatos cuyo ``viral_score`` está dentro del
        50 % del mejor: la señal viral sigue mandando. Además deja el
        desglose en ``self._last_ranking`` para la trazabilidad.
        Fail-open: ante cualquier error devuelve el primero.
        """
        if not candidates:
            return None
        try:
            from pipeline.editorial_policy import editorial_score
            w = min(0.25, max(0.0, float(getattr(
                self.config, "EDITORIAL_CURIOSITY_WEIGHT", 0.25))))
            top = max(float(c.get("viral_score") or 0) for c in candidates) or 1.0

            def _effective(c: dict) -> float:
                base = float(c.get("viral_score") or 0)
                if base < 0.5 * top:
                    return base
                text = f"{c.get('viral_original_title') or ''} {c.get('title') or ''}"
                return base * (1.0 + w * editorial_score(text, self.config))

            chosen = max(candidates, key=_effective)
            try:
                from pipeline.topic_ranking import rank_candidates
                _pillars, _usage = self._pillar_context()
                self._last_ranking = rank_candidates(
                    [chosen],
                    cfg=self.config,
                    recent_texts=self._recent_topic_texts(),
                    day_key=self._ranking_day_key(),
                    channel_slug=self.canal,
                    route="viral",
                    pillars=_pillars,
                    pillar_usage=_usage,
                )
            except Exception:  # noqa: BLE001
                self._last_ranking = []
            return chosen
        except Exception:  # noqa: BLE001
            return candidates[0]

    def _viral_candidate_niche_ok(self, title: str, description: str = "") -> tuple[bool, str]:
        """¿El candidato viral encaja con el nicho ANTES de gastar guion?

        Mismo guardián que ``_defer_if_off_niche`` (token + semántico
        fail-closed para participantes) pero sobre el título/descripción del
        candidato, no sobre el guion ya escrito. Un candidato off-niche se
        descarta sin descargar, transcribir ni escribir guion (dic-2026:
        'The Rise of the Roman Empire' en Anomalías Médicas costó ~25 min de LLM
        para acabar diferido). Fail-open si el guard no está activo.
        """
        try:
            if not bool(getattr(self.config, "VIRAL_PRECHECK_NICHE", True)):
                return True, "disabled"
        except Exception:  # noqa: BLE001
            pass
        text = f"{title or ''} {description or ''}".strip()
        if not text:
            return True, "empty"
        try:
            from config.growth_experiment import is_participant as _is_gp
            participant = bool(_is_gp(self.canal))
        except Exception:  # noqa: BLE001
            participant = False
        strict = bool(getattr(self.config, "NICHE_GUARD_STRICT", False))
        if not strict and not participant:
            return True, "guard_off"
        if strict:
            try:
                from pipeline.niche_guard import is_on_niche
                if not is_on_niche(text, self.config):
                    return False, "token_off_niche"
            except Exception:  # noqa: BLE001
                pass
        if participant:
            try:
                ev = self._semantic_niche_eval(text[:400])
                if ev.get("applied") and not ev.get("allowed"):
                    if ev.get("reason") == "clasificador_fallo":
                        # Sin clasificador no se descarta: se decide al final.
                        return True, "classifier_failed"
                    return False, f"semantic_off_niche:{ev.get('reason') or ''}"
            except Exception as _ev_exc:  # noqa: BLE001
                logger.debug("[%s] viral pre-check nicho error (fail-open): %s",
                             self.canal, _ev_exc)
        return True, "ok"

    def _discard_viral_candidate(self, viral_content: dict, reason: str) -> None:
        """Marca un candidato viral off-niche como consumido (no se reofrece)."""
        try:
            if viral_content and int(viral_content.get("id") or 0) > 0:
                self.db.mark_content_used(viral_content["id"])
        except Exception as _du:  # noqa: BLE001
            logger.debug("[%s] no se pudo marcar candidato viral usado: %s",
                         self.canal, _du)
        logger.warning(
            "[%s] candidato viral descartado antes del guion (fuera de nicho, %s): '%s'",
            self.canal, reason,
            str((viral_content or {}).get("viral_original_title")
                or (viral_content or {}).get("title") or "")[:70])

    def _phase_generate_script_viral(self, start: float) -> Optional[dict]:
        """Generate script from a viral mirror candidate — two-phase approach.

        FASE A (Discovery): Fast path checks DB; if no candidates, runs
        multi-strategy YouTube search to find viral videos.
        FASE B (Processing): Downloads, transcribes, translates, adapts and
        builds script blocks from the best candidate. Tries up to 5 candidates
        if earlier ones fail.
        """
        logger.info("[%s] VIRAL SCRIPT: Two-phase approach starting", self.canal)
        self._emit_progress(12, "script", "Descubriendo videos virales...")

        # ── Phase A: Discovery ──────────────────────────────────
        viral_content = None
        saved_to_db = False  # whether we already inserted into raw_content

        # A1 — Fast path: use explicitly provided candidate
        if self.viral_candidate_id:
            viral_content = self.db.get_content_by_id(self.viral_candidate_id)
            if viral_content and viral_content.get("source_mode") == "viral":
                logger.info("[%s] Using explicit viral candidate #%d: '%s'",
                            self.canal, viral_content["id"],
                            viral_content.get("viral_original_title", "")[:60])
                # Guardián de nicho ANTES de escribir guion (OEM/participantes).
                _nik_ok, _nik_why = self._viral_candidate_niche_ok(
                    viral_content.get("title") or viral_content.get("viral_original_title") or "",
                    viral_content.get("text") or viral_content.get("viral_original_description") or "")
                if not _nik_ok:
                    self._discard_viral_candidate(viral_content, _nik_why)
                    viral_content = None
                    self.viral_candidate_id = None
            else:
                logger.warning("[%s] Explicit candidate #%d not found or not viral",
                               self.canal, self.viral_candidate_id)
                viral_content = None

        # A2 — Fast path: check DB for unused candidates
        if not viral_content:
            candidates = self.db.get_viral_candidates(self.canal, limit=6)
            if candidates:
                _kept: list[dict] = []
                for _c in candidates:
                    _ok, _why = self._viral_candidate_niche_ok(
                        _c.get("title") or _c.get("viral_original_title") or "",
                        _c.get("text") or _c.get("viral_original_description") or "")
                    if _ok:
                        _kept.append(_c)
                    else:
                        self._discard_viral_candidate(_c, _why)
                if _kept:
                    viral_content = self._pick_viral_candidate(_kept)
                    self.viral_candidate_id = viral_content["id"]
                    logger.info("[%s] Fast path: DB candidate #%d '%s' (score=%.1f, views=%d)",
                                self.canal, viral_content["id"],
                                viral_content.get("viral_original_title", "")[:60],
                                viral_content.get("viral_score", 0),
                                viral_content.get("viral_views", 0))

        # A3 — Broad discovery: run multi-strategy search on-demand
        if not viral_content:
            logger.info("[%s] No unused candidates in DB — running on-demand discovery", self.canal)
            self._emit_progress(13, "script", "Buscando videos virales en YouTube (6 estrategias)...")

            scraper = self._get_viral_scraper()
            if not scraper:
                logger.error("[%s] VIRAL SCRIPT: Viral scraper could not be loaded", self.canal)
                return self._viral_fallback_to_original(start)

            try:
                discovered = scraper.discover_multi_strategy(db=self.db)
            except Exception as exc:
                logger.warning("[%s] Discovery failed: %s", self.canal, exc)
                import traceback
                logger.debug(traceback.format_exc())
                return self._viral_fallback_to_original(start)

            if not discovered:
                logger.warning("[%s] Discovery returned 0 candidates — nothing found on YouTube", self.canal)
                return self._viral_fallback_to_original(start)

            # ── Phase B: Process candidates ─────────────────────
            self._emit_progress(14, "script",
                                f"Procesando {min(5, len(discovered))} candidatos virales...")

            # Nº de candidatos a intentar antes de caer a original. Configurable
            # por canal: más intentos ⇒ el fallback a original es la excepción.
            try:
                _max_cfg = int(getattr(self.config, "VIRAL_MAX_ATTEMPTS", 10) or 10)
            except (TypeError, ValueError):
                _max_cfg = 10
            max_attempts = min(max(_max_cfg, 1), len(discovered))
            self._emit_progress(14, "script",
                                f"Procesando {max_attempts} candidatos virales...")
            for attempt, candidate in enumerate(discovered[:max_attempts], 1):
                logger.info("[%s] Attempt %d/%d: '%s' (score=%.0f, views=%s)",
                            self.canal, attempt, max_attempts,
                            candidate.get("title", "")[:70],
                            candidate.get("viral_score", 0),
                            candidate.get("views", 0))

                # Nicho ANTES de descargar/transcribir/escribir guion (0 coste LLM
                # si el tema es off-niche; caso 'Roman Empire' en canal5).
                _c_ok, _c_why = self._viral_candidate_niche_ok(
                    candidate.get("title") or "",
                    candidate.get("description") or "")
                if not _c_ok:
                    logger.warning(
                        "[%s] candidato viral #%d '%s' descartado antes de procesar (%s)",
                        self.canal, attempt, str(candidate.get("title") or "")[:70], _c_why)
                    continue

                try:
                    processed = scraper.process_candidate(candidate)
                except Exception as exc:
                    logger.warning("[%s] Candidate %d processing crashed: %s", self.canal, attempt, exc)
                    continue

                if processed:
                    # Save to raw_content for future fast-path use
                    try:
                        canal = getattr(scraper, "canal", self.canal)
                        content_id = self.db.insert_raw_content_viral(
                            source=processed["source"],
                            url=processed["url"],
                            title=processed["title"],
                            text=processed["text"],
                            subreddit=processed.get("subreddit"),
                            score=processed.get("score", 0),
                            canal=canal,
                            source_mode="viral",
                            viral_original_title=processed.get("viral_original_title"),
                            viral_original_description=processed.get("viral_original_description"),
                            viral_original_thumbnail_url=processed.get("viral_original_thumbnail_url"),
                            viral_original_video_url=processed.get("viral_original_video_url"),
                            viral_views=processed.get("viral_views", 0),
                            viral_upload_date=processed.get("viral_upload_date"),
                            viral_duration_sec=processed.get("viral_duration_sec", 0),
                            viral_channel_name=processed.get("viral_channel_name"),
                            viral_score=processed.get("viral_score", 0.0),
                            viral_script_es=processed.get("viral_script_es"),
                            viral_meta_json=processed.get("viral_meta_json"),
                        )
                        saved_to_db = True

                        if content_id:
                            # Use the returned ID to fetch the full row
                            db_content = self.db.get_content_by_id(content_id)
                            if db_content:
                                viral_content = db_content
                                self.viral_candidate_id = content_id
                            else:
                                # Row was inserted/updated but can't be read back — rare race condition
                                logger.warning("[%s] Insert/update returned id=%s but get_content_by_id failed — building fallback",
                                               self.canal, content_id)
                                viral_content = self._build_viral_fallback_dict(processed, content_id)
                        else:
                            # insert_raw_content_viral returned None — unexpected error
                            # Try fetching by URL as last resort
                            db_content = self.db.get_content_by_url(processed["url"], self.canal)
                            if db_content:
                                viral_content = db_content
                                self.viral_candidate_id = viral_content["id"]
                                logger.warning("[%s] insert_raw_content_viral returned None but row found via get_content_by_url (id=%s)",
                                               self.canal, viral_content["id"])
                            else:
                                logger.warning("[%s] insert_raw_content_viral returned None and get_content_by_url also failed — building fallback",
                                               self.canal)
                                viral_content = self._build_viral_fallback_dict(processed, None)
                    except Exception as exc:
                        logger.warning("[%s] Failed to save candidate to DB: %s", self.canal, exc)
                        # Still usable — build pseudo-dict (no DB id)
                        viral_content = self._build_viral_fallback_dict(processed, None)
                    break  # success!
                else:
                    logger.warning("[%s] Candidate %d returned None — trying next", self.canal, attempt)

            if not viral_content:
                logger.warning("[%s] All %d candidates failed during processing", self.canal, max_attempts)
                return self._viral_fallback_to_original(start)

        # ── Build script from viral_content vía ScriptGenerator ────
        # v22.2: Viral content now passes through the SAME script generation
        # pipeline as original content. The viral_script_es is treated as
        # source research material (not final narration), fed into
        # ScriptGenerator.generate_v2() which creates an original script
        # with outline, batch generation, enrichment, and validation.
        #
        # This replaces the old approach of using viral_script_es directly
        # as blocks, which caused literal translations of comedy/meme content
        # to be published as documentary narration (e.g., Bill Wurtz incident).
        #
        # Controlled by VIRAL_CONTENT_MODE per channel ("rewrite" = default).
        viral_mode = getattr(self.config, "VIRAL_CONTENT_MODE", "rewrite")
        logger.info("[%s] VIRAL: content mode=%s", self.canal, viral_mode)

        if not viral_content:
            return self._viral_fallback_to_original(start)

        script_es = viral_content.get("viral_script_es", "")
        original_title = viral_content.get("viral_original_title", "")
        viral_meta_json = viral_content.get("viral_meta_json", "{}")

        if not script_es:
            logger.error("[%s] Viral candidate has no script (viral_script_es empty)", self.canal)
            return self._viral_fallback_to_original(start)

        # ── Extract visual theme from viral script ──
        self._extract_and_set_theme(script_es, original_title)

        # Parse viral metadata
        try:
            viral_meta = json.loads(viral_meta_json) if isinstance(viral_meta_json, str) else viral_meta_json
        except (json.JSONDecodeError, TypeError):
            viral_meta = {}

        # ── Inject metadata for later phases ──
        if viral_content.get("viral_original_description"):
            viral_meta.setdefault("original_description", viral_content["viral_original_description"])
        if viral_content.get("viral_original_video_url"):
            viral_meta.setdefault("original_url", viral_content["viral_original_video_url"])

        translated_title = viral_meta.get("translated_title") or original_title or "Video"

        # ── Feed viral content through ScriptGenerator (same as original pipeline) ──
        self._emit_progress(15, "script",
                            f"Generando guion documental original desde fuente viral...")
        logger.info(
            "[%s] VIRAL: Feeding %d words of source material through ScriptGenerator",
            self.canal, len(script_es.split()),
        )

        content_item = {
            "id": viral_content.get("id") or None,
            "title": translated_title,
            "text": script_es,  # original Spanish content, not a translation
            "source": "youtube_viral",
            "subreddit": viral_content.get("subreddit", ""),
            "score": viral_content.get("viral_score", 0),
            "category": getattr(self.config, "CANAL_CATEGORY", "documental"),
            "_palabras_objetivo": None,  # let ScriptGenerator compute from channel config
        }

        # Call the same pipeline used for original content
        result = self.script_gen.generate(content_item)
        duration_ms = int((time.time() - start) * 1000)
        self._timing["phases"]["script"] = duration_ms

        if not result:
            logger.warning("[%s] VIRAL: ScriptGenerator returned None — falling back to original", self.canal)
            return self._viral_fallback_to_original(start)

        # ── Attach viral metadata to result for later phases (title gen, thumbnail, etc.) ──
        result["_viral_meta"] = viral_meta
        result["_viral_meta_json"] = json.dumps(viral_meta, ensure_ascii=False)
        result["_viral_original_thumbnail"] = viral_content.get("viral_original_thumbnail_url", "")
        result["_viral_original_title"] = original_title
        result["_viral_original_video_url"] = viral_content.get("viral_original_video_url", "")
        result["_viral_content_id"] = viral_content.get("id", 0)

        word_count = len(result.get("guion", "").split()) if result.get("guion") else 0
        self._emit_progress(23, "script",
                            f"Guion viral generado: {word_count} palabras, script #{result.get('id')}")
        self.db.log_pipeline(self.canal, "script", "success",
                              f"Viral script {result.get('id')} via ScriptGenerator",
                              content_id=result.get("id"), duration_ms=duration_ms)

        # Mark viral content as used
        if viral_content.get("id", 0) > 0:
            self.db.mark_content_used(viral_content["id"])

        # ── Anti-repetición (v58): marcar la temática como consumida ──
        try:
            _vch = self._get_channel_id()
            _vlabel = (
                result.get("titulo")
                or (result.get("titulo_options") or [None])[0]
                or translated_title
            )
            if _vch is not None:
                self.db.mark_topic_consumed(_vch, _vlabel, "longform", result.get("id"))
        except Exception as _vmt:
            logger.warning("[%s] mark_topic_consumed (viral) failed: %s", self.canal, _vmt)

        return result

    def _viral_fallback_to_original(self, start: float) -> Optional[dict]:
        """Cascada viral → ideas READY → original → demanda.

        Antes este fallback cogía sólo ``get_unused_content`` y llamaba al
        generador directamente (sin ideas del banco, ni ranking, ni guards,
        ni dedup, ni safety). Ahora reutiliza la ruta original COMPLETA:
        ``phase_generate_script()`` con ``source_mode='original'`` inyecta el
        banco de ideas READY (si el motor está en ``on``), y aplica ranking,
        niche-guard, dedup, content_safety y provenance. Si no hay ideas,
        la misma ruta cae a contenido original y a demanda.
        """
        if getattr(self, "_viral_cascade_used", False):
            logger.warning("[%s] viral cascada recursiva bloqueada", self.canal)
            return None
        logger.warning(
            "[%s] ⚠ VIRAL FALLBACK: No viral candidates found after exhaustive search. "
            "Switching to original mode (ideas → original → demand) as last resort.", self.canal
        )
        # Traza durable para poder medir cuántos slots virales caen a la cascada.
        try:
            self.db.log_pipeline(
                self.canal, "script", "warning",
                "viral_fallback: sin candidatos virales viables; cascada a ideas/original",
            )
        except Exception:
            pass
        self.source_mode = "original"
        self._emit_progress(15, "script",
                            "⚠ Sin candidatos virales — generando con ideas/original...")
        self._viral_cascade_used = True
        self._viral_cascade_result = False
        prev_override = getattr(self, "_provenance_route_override", None)
        self._provenance_route_override = "viral_cascade"
        try:
            _res = self.phase_generate_script()
            if _res is not None:
                self._viral_cascade_result = True
            return _res
        except Exception as _cascade_exc:  # noqa: BLE001
            logger.warning("[%s] viral cascada error: %s", self.canal, _cascade_exc)
            return None
        finally:
            self._viral_cascade_used = False
            self._provenance_route_override = prev_override

    def _phase_generate_script_marathon(self, start: float) -> Optional[dict]:
        """Generate a long-form ~1h marathon script with deep content.

        Uses extended Wikipedia scraping (deep mode), a multi-chapter outline,
        and the ScriptGenerator's marathon-specific path for high word-count scripts.
        """
        cfg = self.config
        mc = self.marathon_config

        duration_target = mc.get("duration_target", 60)
        num_sections = mc.get("num_sections", 12)
        narrative_format = mc.get("narrative_format", "top_cases")

        logger.info(
            "[MARATHON][%s] Starting marathon script: %dmin, %d sections, format=%s",
            self.canal, duration_target, num_sections, narrative_format,
        )
        self._emit_progress(12, "marathon_script",
                            f"Generando guion maratón de {duration_target}min con IA...")

        # ── Deep scrape: fetch rich content for marathon ──
        content_items = []
        try:
            wiki_scraper = self.scraper.get("wikipedia")
            if wiki_scraper:
                self._emit_progress(14, "marathon_scrape",
                                    f"Raspando artículos profundos de Wikipedia...")
                # Use deep mode with a hard wall-clock budget and sane limits.
                # Antes: 15 categorías × 20 artículos a 8 s/petición ≈ horas;
                # el maratón se quedaba al 14% y lo mataba el watchdog.
                _deep_budget = getattr(
                    self.config, "MARATHON_DEEP_SCRAPE_MAX_SEC", 600,
                )
                try:
                    _deep_budget = max(60, int(_deep_budget))
                except (TypeError, ValueError):
                    _deep_budget = 600
                deep_items = wiki_scraper.scrape(
                    config=self.config,
                    mode="deep",
                    limit=8,
                    deep_category_limit=6,
                    max_seconds=_deep_budget,
                )
                if deep_items:
                    # ── Save to raw_content so they get valid DB IDs ──
                    # Deep-scraped Wikipedia articles were previously passed
                    # directly to generate_marathon() without DB IDs, causing
                    # FK violations on scripts.raw_content_id and triggering
                    # the emergency fallback (2-min videos instead of 60-min).
                    saved_items = []
                    for article in deep_items:
                        article_id = self.db.insert_raw_content(
                            source="wikipedia_deep",
                            url=article.get("url", ""),
                            title=article.get("title", "")[:200],
                            text=article.get("text", "")[:8000],
                            score=article.get("score", 1),
                            canal=self.canal,
                        )
                        if article_id:
                            article["id"] = article_id
                            saved_items.append(article)
                    content_items.extend(saved_items)
                    logger.info(
                        "[MARATHON][%s] Deep scrape: %d articles (%d total chars)",
                        self.canal, len(deep_items),
                        sum(len(item.get("text", "")) for item in deep_items),
                    )
        except Exception as exc:
            logger.warning("[MARATHON][%s] Deep scrape failed: %s — falling back to normal scrape",
                           self.canal, exc)
            # Fallback to normal content
            fallback = self.db.get_unused_content(canal=self.canal, limit=10)
            if fallback:
                content_items = fallback

        # ── Fase 3 bis: el maratón ABSORBE la cola de temas pendientes ──
        # Con la fábrica continua la cola acumula contenido sin publicar; se
        # fusionan los temas unused (raw_content sin consumir) con el scrape
        # profundo para que el maratón digiera la cola del canal en vez de
        # repetir los mismos temas en vídeos sueltos. Dedup por título/url.
        if content_items:
            try:
                extra = self.db.get_unused_content(canal=self.canal, limit=10)
                if extra:
                    seen_titles = {
                        (str(i.get("title") or "")[:120], str(i.get("url") or ""))
                        for i in content_items if i.get("id")
                    }
                    merged = 0
                    for item in extra:
                        key = (str(item.get("title") or "")[:120], str(item.get("url") or ""))
                        if key in seen_titles or not item.get("id"):
                            continue
                        seen_titles.add(key)
                        content_items.append(item)
                        merged += 1
                    if merged:
                        logger.info(
                            "[MARATHON][%s] Cola absorbida: +%d temas pendientes fusionados al maratón",
                            self.canal, merged,
                        )
            except Exception as exc:
                logger.debug("[MARATHON][%s] Merge de cola no disponible: %s", self.canal, exc)

        if not content_items:
            # Last resort: use any available content
            content_items = self.db.get_unused_content(canal=self.canal, limit=10)

        if not content_items:
            logger.error("[MARATHON][%s] No content available for marathon script", self.canal)
            return None

        # ── Generate marathon script ──
        self._emit_progress(16, "marathon_script",
                            f"Generando outline con {mc.get('outline_chapters', 15)} capítulos...")

        result = self.script_gen.generate_marathon(
            content_items=content_items,
            canal_config=cfg,
            duration_target=duration_target,
            num_sections=num_sections,
            narrative_format=narrative_format,
            outline_chapters=mc.get("outline_chapters", 15),
            words_min=mc.get("script_words_min", 8000),
            words_max=mc.get("script_words_max", 12000),
            blocks_min=mc.get("script_blocks_min", 50),
            blocks_max=mc.get("script_blocks_max", 90),
            llm_max_batches=mc.get("llm_max_batches", 150),
            llm_max_empty_strikes=mc.get("llm_max_empty_strikes", 20),
        )

        duration_ms = int((time.time() - start) * 1000)
        self._timing["phases"]["marathon_script"] = duration_ms

        if result:
            words = len(result.get("guion", "").split()) if result.get("guion") else 0
            self._emit_progress(23, "marathon_script",
                                f"[MARATHON] Guion generado: {words} palabras ({num_sections} secciones)")
            self.db.log_pipeline(self.canal, "marathon_script", "success",
                                 f"Marathon script {result.get('id')}: {words} words, "
                                 f"{num_sections} sections, {duration_target}min target",
                                 content_id=result.get("id"),
                                 duration_ms=duration_ms)
            # ── Anti-repetición (v58): marcar la temática del maratón ──
            try:
                _mch = self._get_channel_id()
                _mlabel = (
                    result.get("titulo")
                    or (result.get("titulo_options") or [None])[0]
                    or "marathon"
                )
                if _mch is not None:
                    self.db.mark_topic_consumed(_mch, _mlabel, "longform", result.get("id"))
            except Exception as _mmt:
                logger.warning("[MARATHON][%s] mark_topic_consumed failed: %s",
                               self.canal, _mmt)
        else:
            _safe_log_error(self.db, self.canal, "marathon_script",
                            "Marathon script generation failed")

        return result

    def phase_tts(self, script: dict, job_id: int = None) -> Optional[dict]:
        """Generate TTS audio for a script using the channel's configured engine.

        Each narrative block gets its own voice settings (rate/pitch/block_speed)
        based on block type (hook, desarrollo, climax, reflexion, cierre).

        Emits heartbeats during synthesis to prevent orphan detection timeout.
        """
        start = time.time()
        self._last_tts_error = None
        self._emit_progress(30, "tts", "Generando narracion con IA (TTS)...")

        try:
            import json

            # Get bloques from script JSON
            bloques_raw = script.get("bloques") or script.get("bloques_json")
            if isinstance(bloques_raw, str):
                bloques = json.loads(bloques_raw)
            else:
                bloques = bloques_raw or []

            if bloques:
                # Test mode: limit number of blocks for faster iteration
                max_blocks = getattr(self.config, "MAX_SCRIPT_BLOCKS", 0)
                if max_blocks > 0 and len(bloques) > max_blocks:
                    logger.info("[%s] Test mode: truncating %d blocks → %d (MAX_SCRIPT_BLOCKS=%d)",
                                self.canal, len(bloques), max_blocks, max_blocks)
                    bloques = bloques[:max_blocks]

                # v2: segmented synthesis with per-block voice
                logger.info("[%s] Using segmented TTS with %d blocks", self.canal, len(bloques))

                # ── SuperServer (M3): delegar la síntesis al pool si el proyecto
                # está encendido. Si no aplica, devuelve None y sigue la ruta local
                # intacta. En caso de fallo del pool, aborta la fase (no duplica).
                _res_del = self._tts_delegado(script, bloques, start)
                if _res_del is not None:
                    return _res_del

                # ── Heartbeat emitter (prevents orphan timeout during long synthesis) ──
                _hb_stop = threading.Event()
                _hb_thread = None
                if job_id is not None:
                    def _hb_loop_tts():
                        while not _hb_stop.is_set():
                            try:
                                self.db.update_heartbeat(job_id)
                            except Exception:
                                pass
                            _hb_stop.wait(30)
                    _hb_thread = threading.Thread(target=_hb_loop_tts, daemon=True, name=f"tts-heartbeat-{job_id}")
                    _hb_thread.start()
                    logger.info("[%s] TTS heartbeat emitter started for job #%d (every 30s)", self.canal, job_id)

                # ── Acquire cross-process TTS lock (prevents concurrent Kokoro for same channel) ──
                channel_id = self._get_channel_id()
                tts_lock_acquired = False
                if channel_id is not None:
                    tts_lock_acquired = self.db.acquire_tts_lock(channel_id, job_id or 0)
                    if not tts_lock_acquired:
                        logger.warning("[%s] TTS lock BUSY for channel_id=%d — another Kokoro worker is active. Waiting up to 60s...",
                                    self.canal, channel_id)
                        # Poll for up to 60 seconds
                        for _ in range(12):
                            time.sleep(5)
                            tts_lock_acquired = self.db.acquire_tts_lock(channel_id, job_id or 0)
                            if tts_lock_acquired:
                                logger.info("[%s] TTS lock acquired after wait", self.canal)
                                break
                        if not tts_lock_acquired:
                            logger.error("[%s] TTS lock STILL busy after 60s — proceeding anyway (potential RTF degradation)", self.canal)
                    else:
                        logger.info("[%s] TTS lock acquired for channel_id=%d", self.canal, channel_id)

                try:
                    tts_total = len(bloques)
                    def _tts_progress(i_block: int, total: int):
                        if total > 0:
                            pct = 31 + int((i_block / total) * 6)
                            self._emit_progress(pct, "tts",
                                f"Generando voz: bloque {i_block}/{total}...")
                    try:
                        audio_path, timestamps = self.tts.generate_segmented(
                            bloques, progress_cb=_tts_progress,
                        )
                    except Exception as _tts_exc:
                        # Fallback: si el motor EXTERNO (edge-tts) falla (p.ej. 403
                        # de Microsoft al cambiar el handshake/token), reintentar
                        # con Kokoro local. Un fallo del proveedor externo no debe
                        # tumbar el vídeo. Nunca reintenta si ya estamos en Kokoro.
                        if type(self.tts).__name__ == "KokoroTTSEngine":
                            raise
                        logger.warning(
                            "[%s] TTS con %s falló (%s) — fallback a Kokoro local",
                            self.canal, type(self.tts).__name__, _tts_exc)
                        from config.voice_resolver import build_kokoro_fallback_engine
                        # ``tts`` is a read-only property: assigning it raised
                        # "can't set attribute 'tts'" and made the local
                        # fallback fail, turning an edge-tts hiccup into a
                        # dead job (nov 2026).
                        self._tts = build_kokoro_fallback_engine(self.config)
                        audio_path, timestamps = self.tts.generate_segmented(
                            bloques, progress_cb=_tts_progress,
                        )
                finally:
                    if tts_lock_acquired and channel_id is not None:
                        self.db.release_tts_lock(channel_id, job_id or 0)
                        logger.info("[%s] TTS lock released for channel_id=%d", self.canal, channel_id)

                # Stop heartbeat
                if _hb_stop is not None:
                    _hb_stop.set()
                if _hb_thread is not None and _hb_thread.is_alive():
                    _hb_thread.join(timeout=2)

                # ── Release Kokoro pipeline memory after TTS ──
                if hasattr(self.tts, 'unload'):
                    try:
                        self.tts.unload()
                        logger.info("[%s] Kokoro pipeline unloaded after TTS", self.canal)
                    except Exception as _ue:
                        logger.debug("[%s] Kokoro unload: %s", self.canal, _ue)
            else:
                # Legacy fallback: single-segment synthesis from guion text
                logger.info("[%s] No bloques found — using legacy single-segment TTS", self.canal)
                guion = script.get("guion", "")
                audio_path, timestamps = self.tts.generate(guion)

            self._last_tts_audio = {
                "audio_path": audio_path,
                "timestamps": timestamps,
            }
            return self._finalize_tts_audio(
                script, bloques, audio_path, timestamps, start,
            )

        except Exception as e:
            logger.error(f"[{self.canal}] TTS failed: {e}")
            if not getattr(self, "_last_tts_error", None):
                # Clasificación explícita: un fallo de verificación ASR no es un
                # fallo de síntesis. Sin esto el operador solo veía "Fallo la
                # generacion de voz (TTS)" y no podía saber que el audio existía.
                self._last_tts_error = {
                    "reason": "tts_failed",
                    "detail": str(e)[:500],
                }
            _safe_log_error(self.db, self.canal, "tts", str(e))
            return None

    @staticmethod
    def _script_blocks(script: dict) -> list:
        raw = script.get("bloques") or script.get("bloques_json")
        if isinstance(raw, str):
            try:
                return json.loads(raw) or []
            except (json.JSONDecodeError, TypeError):
                return []
        return raw or []

    def _finalize_tts_audio(self, script: dict, bloques: list, audio_path: str,
                            timestamps: list, start: float) -> dict:
        """Verify the synthesized narration and finish the TTS phase.

        Extracted from ``phase_tts`` so a retry can re-verify audio that was
        already synthesized instead of paying for a full regeneration
        (nov 2026: ASR rejections burned 20-30 min of TTS per retry).
        """
        from pipeline import narration_verify as _nv

        if _nv.enabled():
            try:
                _nv.verify_audio_or_raise(
                    audio_path,
                    bloques if bloques else script.get("guion", ""),
                    context=f"{self.canal} TTS",
                )
            except RuntimeError as _nv_err:
                self._last_tts_error = {
                    "reason": "narration_incomplete",
                    "detail": str(_nv_err)[:500],
                    "audio_path": str(audio_path),
                    "timestamps_path": str(
                        Path(str(audio_path)).with_name(
                            f"{Path(str(audio_path)).stem}_timestamps.json")
                    ),
                }
                raise
            except Exception as _nv_exc:  # noqa: BLE001
                logger.warning("[%s] Narration ASR gate skipped: %s",
                               self.canal, _nv_exc)

        audio_dur = int(timestamps[-1]["end_ms"]/1000) if timestamps and "end_ms" in timestamps[-1] else len(timestamps) if timestamps else 0
        self._emit_progress(38, "tts", f"Audio generado: {audio_dur}s de narracion")

        # ── Generate CTA audio (separate from body narration) ──
        cta_audio_path = None
        try:
            # Priority 1: LLM-generated cta field from script metadata
            cta_obj = script.get("cta", {})
            if isinstance(cta_obj, dict) and cta_obj.get("texto", "").strip():
                cta_text = cta_obj["texto"].strip()
            else:
                cta_text = None

            if cta_text:
                self._emit_progress(39, "tts", "Generando audio de cierre (CTA)...")
                cta_path, _ = self.tts.generate(cta_text)
                cta_audio_path = cta_path
                logger.info("[%s] CTA audio generated: %s", self.canal, cta_path)
            else:
                logger.info("[%s] No CTA text found — CTA segment will be silent", self.canal)
        except Exception as exc:
            logger.warning("[%s] CTA audio generation failed (non-fatal): %s", self.canal, exc)

        # ── Release Kokoro pipeline after CTA ──────────────
        # The TTS engine stays loaded after CTA generation but is no longer
        # needed during the render (video subprocess).  Release it now to
        # prevent PyTorch model (~500 MB) from consuming RAM for the entire
        # render duration (1h+).
        if hasattr(self.tts, 'unload'):
            try:
                self.tts.unload()
                logger.info("[%s] Kokoro pipeline unloaded after CTA", self.canal)
            except Exception as _ue:
                logger.debug("[%s] Kokoro unload after CTA: %s", self.canal, _ue)

        result = {
            "audio_path": audio_path,
            "timestamps_path": str(Path(audio_path).with_name(f"{Path(audio_path).stem}_timestamps.json")),
            "timestamps": timestamps,
            "cta_audio_path": cta_audio_path,
        }

        duration_ms = int((time.time() - start) * 1000)
        self._timing["phases"]["tts"] = duration_ms
        self.db.log_pipeline(self.canal, "tts", "success",
                              f"Audio: {audio_path}",
                              content_id=script.get("id"),
                              duration_ms=duration_ms)
        return result

    def phase_tts_resume(self, script: dict, audio_path: str,
                         timestamps: list | None = None) -> Optional[dict]:
        """Re-verify already synthesized audio and finish the TTS phase.

        Used when the previous run failed on the narration ASR gate: the MP3 is
        on disk, so only verification and CTA generation are repeated. Never
        synthesizes the body again (keeps the audio the operator was told was
        rejected, so a fixed verifier can accept it without a new render).
        """
        start = time.time()
        self._last_tts_error = None
        bloques = self._script_blocks(script)
        if not timestamps:
            ts_path = Path(str(audio_path)).with_name(
                f"{Path(str(audio_path)).stem}_timestamps.json")
            try:
                timestamps = json.loads(ts_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] No se pudo cargar timestamps de %s: %s",
                               self.canal, ts_path, exc)
                return None
        logger.info("[%s] Resumiendo TTS desde audio existente: %s",
                    self.canal, audio_path)
        try:
            return self._finalize_tts_audio(
                script, bloques, str(audio_path), timestamps, start,
            )
        except Exception as exc:  # noqa: BLE001 — el llamador decide el estado
            logger.error("[%s] TTS resume failed: %s", self.canal, exc)
            if not getattr(self, "_last_tts_error", None):
                self._last_tts_error = {
                    "reason": "tts_failed", "detail": str(exc)[:500],
                }
            return None

    def _tts_delegado(self, script: dict, bloques: list, start: float) -> Optional[dict]:
        """Ruta SuperServer de TTS (opción A, sin DB en el worker).

        Devuelve el mismo ``result`` que la ruta local, o ``None`` si la
        delegación no aplica (modo local o motor no Kokoro).

        Fallback local: si el proyecto está encendido y ``tts_bridge.delegar``
        lanza, por defecto se avisa y se devuelve ``None`` para que ``phase_tts``
        continúe por la ruta local Kokoro existente (``AUTOTUBE_TTS_LOCAL_FALLBACK``
        =ON). Solo si ese flag se desactiva explícitamente se re-lanza, abortando
        la fase como antes.

        Invariante anti-duplicado: ``tts_bridge.delegar`` solo aplica artefactos
        cuando recibió ``estado.json`` con ``ok`` y ``rid`` coincidente; si lanza
        (timeout, sin resultado ok, etc.) **no escribió audio**. Por tanto generar
        en local tras el fallo no duplica nada.
        """
        try:
            from api.services import tts_bridge
        except Exception:
            return None
        if tts_bridge.modo() != "superserver":
            return None
        if type(self.tts).__name__ != "KokoroTTSEngine":
            logger.info("[%s] TTS engine no es Kokoro — no se delega", self.canal)
            return None

        from config.settings import AUDIO_DIR

        voice_config = {
            "kokoro_voice": getattr(self.tts, "kokoro_voice", None),
            "block_speeds": getattr(self.tts, "block_speeds", None),
            "pause_between_blocks": getattr(self.tts, "pause_between", None),
            "unload_every_n_blocks": getattr(self.tts, "unload_every_n_blocks", 0),
            "expressive": getattr(self.tts, "expressive", False),
            "prosody_profiles": getattr(self.tts, "prosody_profiles", {}),
            "tono_default": getattr(self.tts, "tono_default", "neutro"),
            "max_segments": getattr(self.tts, "max_segments", 3),
            "rate_base": getattr(self.tts, "rate_base", 0.9),
        }
        cta_obj = script.get("cta", {})
        cta_text = ""
        if isinstance(cta_obj, dict):
            cta_text = (cta_obj.get("texto") or "").strip()

        self._emit_progress(31, "tts", "Generando voz en la flota (Kokoro)...")
        logger.info("[%s] TTS delegado al pool (%d bloques, cta=%s)",
                    self.canal, len(bloques), bool(cta_text))
        try:
            res = tts_bridge.delegar(
                bloques, voice_config,
                video_id=script.get("video_id"),
                out_dir=str(AUDIO_DIR),
                cta_text=cta_text or None,
            )
        except Exception as e:  # noqa: BLE001
            # Fase 1: diagnóstico estructurado (código de error + nodo ejecutor)
            # para que un fallo del pool no se confunda con un fallo local.
            code = getattr(e, "code", "delegation_failed")
            diag = getattr(e, "diagnostic", {}) or {}
            self._last_tts_delegado_error = {
                "error_code": code,
                "node": diag.get("node"),
                "image": diag.get("image"),
                "rid": diag.get("rid"),
                "detail": str(e)[:300],
            }
            logger.warning(
                "[%s] TTS delegado al pool falló (%s: %s) [code=%s, node=%s]",
                self.canal, type(e).__name__, e, code, diag.get("node") or "?",
            )
            if _tts_local_fallback_enabled():
                # El puente no aplicó artefactos (solo lo hace con estado.json
                # ok) → generar en local no duplica audio. Devolver None deja que
                # phase_tts siga por la ruta local Kokoro. El camino de fallback
                # NO toca la DB: si el TTS local también falla, el worker registra
                # el error (ya enriquecido con este diagnóstico) al marcar el job.
                logger.warning(
                    "[%s] TTS delegado no disponible; generando en local",
                    self.canal,
                )
                self._emit_progress(
                    31, "tts", "TTS delegado no disponible; generando en local"
                )
                return None
            _safe_log_error(
                self.db, self.canal, "tts",
                f"pool: code={code} node={diag.get('node') or '?'} rid={diag.get('rid') or '?'} :: {e}",
            )
            raise

        timestamps = res.get("timestamps") or []
        # ── Acoustic-textual gate for the delegated path too ──
        from pipeline import narration_verify as _nv
        if _nv.enabled():
            try:
                _nv.verify_audio_or_raise(
                    res["audio_path"], bloques,
                    context=f"{self.canal} TTS (pool)",
                )
            except RuntimeError:
                raise
            except Exception as _nv_exc:  # noqa: BLE001
                logger.warning("[%s] Narration ASR gate (pool) skipped: %s",
                               self.canal, _nv_exc)
        audio_dur = int(timestamps[-1]["end_ms"] / 1000) if timestamps and "end_ms" in timestamps[-1] else len(timestamps)
        self._emit_progress(38, "tts", f"Audio generado (flota): {audio_dur}s")
        duration_ms = int((time.time() - start) * 1000)
        self._timing["phases"]["tts"] = duration_ms
        self.db.log_pipeline(self.canal, "tts", "success",
                             f"Audio (pool): {res['audio_path']}",
                             content_id=script.get("id"), duration_ms=duration_ms)
        return {
            "audio_path": res["audio_path"],
            "timestamps_path": res["timestamps_path"],
            "timestamps": timestamps,
            "cta_audio_path": res.get("cta_audio_path"),
        }

    def _prefetch_ai_images(self, bloques: list, scene_ranges: Optional[list],
                            script: Optional[dict] = None) -> Optional[object]:
        """Gancho de pre-generación de imágenes IA en la flota (no-op por defecto).

        El orquestador distribuido (`pipeline_dist.DistributedOrchestrator`) lo
        sobreescribe para generar las imágenes con la definición
        `autotube-ai-image` de SuperServer y servir a `local_sd` desde esa
        caché. Sin override, el pipeline local no cambia en absoluto.

        Devuelve un valor opaco para el llamador; lo relevante es el efecto
        (instalar la caché en `media_fetcher`). Nunca debe romper el pipeline.
        """
        return None

    def _compute_scene_ranges_for_media(
        self,
        bloques: list[dict],
        timestamps: list[dict],
        audio_data: Optional[dict] = None,
    ) -> list[dict]:
        """Return the enforceable visual timeline for the media phase.

        P02.2: when the persisted P01.2 visual snapshot is enabled, the
        semantic fragmenter is the authority.  Its fragments are converted to
        the existing scene-range contract without splitting/merging them.
        Any semantic failure falls back to the legacy
        ``VideoEditor._compute_block_ranges`` timeline; a disabled/absent
        snapshot never invokes the new path.
        """
        _voice_dur = None
        try:
            _ap = (audio_data or {}).get("audio_path")
            if _ap:
                _voice_dur = self.video_editor._get_voice_duration(Path(_ap))
        except Exception:  # noqa: BLE001
            _voice_dur = None

        if self._visual_snapshot is not None and timestamps and bloques:
            from pipeline.longform_visual.segmentation import SemanticDurationFloorError

            try:
                from pipeline.longform_visual.integration import (
                    resolve_scene_tolerance,
                    try_build_semantic_scene_ranges,
                )

                tolerance = resolve_scene_tolerance(self.config, self._visual_snapshot)
                semantic_ranges = try_build_semantic_scene_ranges(
                    bloques,
                    timestamps,
                    audio_duration=_voice_dur,
                    config=self.config,
                    snapshot=self._visual_snapshot,
                    tolerance=tolerance,
                )
                if semantic_ranges:
                    # P03.1: attach one visual query per semantic subscene.
                    # The P01.2 snapshot is the opt-in flag for the whole
                    # long-form visual path; with it disabled this helper is
                    # never reached and the legacy block query is untouched.
                    self._maybe_enrich_fragment_queries(semantic_ranges, bloques)
                    logger.info(
                        "[%s] P02.2 semantic scene ranges: %d fragments "
                        "(snapshot=%s)",
                        self.canal,
                        len(semantic_ranges),
                        getattr(self._visual_snapshot, "snapshot_id", "-"),
                    )
                    return semantic_ranges
            except SemanticDurationFloorError:
                # AGR-015: a semantic scene below 2 s cannot be produced without
                # fusing blocks or inventing time.  Never fall back to legacy
                # here: that would silently use the legacy merge path.
                logger.error(
                    "[%s] P02.3 semantic duration floor violation — aborting "
                    "semantic planning instead of delegating to legacy",
                    self.canal,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - fail-open to legacy
                logger.warning(
                    "[%s] P02.2 semantic scene planning failed "
                    "(fail-open to legacy timeline): %s",
                    self.canal,
                    exc,
                )

        return self.video_editor._compute_block_ranges(
            bloques, timestamps, audio_duration=_voice_dur,
        )

    def _maybe_enrich_fragment_queries(
        self,
        scene_ranges: list[dict],
        bloques: list[dict],
    ) -> None:
        """P03.1 — attach ``fragment_query`` to each semantic subscene.

        This is deliberately fail-open and side-effect free for media
        selection: it only writes ``fragment_query`` /
        ``fragment_query_source`` on the already-built scenes and reuses the
        existing script-generator LLM failover client.  ``search_query_en`` is
        left untouched; P03.2 consumes only the valid ``llm`` query in
        ``MediaFetcher._build_query_pool`` and keeps the legacy pool
        byte-equivalent for fallbacks or when the flag is OFF.
        """
        if not scene_ranges or not bloques:
            return

        # Do not instantiate the script generator from a partially-built
        # orchestrator (unit tests / legacy callers).  By the media phase the
        # real pipeline has already generated the script, so it is present.
        script_gen = getattr(self, "_script_gen", None)
        if script_gen is None:
            return

        try:
            from pipeline.longform_visual.fragment_queries import (
                FragmentQueryStats,
                build_fragment_queries,
            )

            stats = FragmentQueryStats(enabled=True)

            def _llm_call(**kwargs):
                return script_gen._call_with_failover(
                    phase="fragment_queries",
                    thinking=False,
                    **kwargs,
                )

            queries = build_fragment_queries(
                scene_ranges,
                narrative_context=bloques,
                theme_context=getattr(self, "_theme_context", None),
                llm_call=_llm_call,
                enabled=True,
                stats=stats,
            )
        except Exception as exc:  # noqa: BLE001 - never break media planning
            logger.warning(
                "[%s] P03.1 fragment query enrichment failed (fail-open, "
                "legacy queries remain authoritative): %s",
                self.canal, exc,
            )
            return

        by_fragment = {query.fragment_id: query for query in queries}
        for scene in scene_ranges:
            fragment_id = str(scene.get("fragment_id") or "")
            query = by_fragment.get(fragment_id)
            if query is None:
                continue
            scene["fragment_query"] = query.query
            scene["fragment_query_source"] = query.source

        self._last_fragment_query_stats = stats.to_dict()
        logger.info(
            "[%s] P03.1 fragment queries attached to %d/%d scenes (%s)",
            self.canal,
            len(by_fragment),
            len(scene_ranges),
            stats.to_dict(),
        )

    def phase_media(self, script: dict, audio_data: Optional[dict] = None, job_id: int = None) -> Optional[list[dict]]:
        """Fetch media (video/image) for each enforceable scene range.

        When ``audio_data`` is provided (with TTS timestamps), scene ranges are
        computed BEFORE fetching so each sub-scene gets its own distinct asset.
        Without audio_data, falls back to per-block fetch.
        """
        start = time.time()
        self._emit_progress(42, "images", "Buscando imagenes y videos para el video...")

        try:
            import json
            from pipeline.longform_visual.segmentation import SemanticDurationFloorError

            # Get bloques from script
            bloques_raw = script.get("bloques") or script.get("bloques_json")
            if isinstance(bloques_raw, str):
                bloques = json.loads(bloques_raw)
            else:
                bloques = bloques_raw or []

            if not bloques:
                logger.warning("[%s] No bloques in script — falling back to legacy image fetcher", self.canal)
                return self._phase_images_legacy(script)

            # Compute scene_ranges from TTS timestamps if available (so subscenes
            # each get their own media instead of sharing the parent block's image)
            scene_ranges = None
            timestamps = audio_data.get("timestamps") if audio_data else None
            if timestamps and bloques:
                try:
                    scene_ranges = self._compute_scene_ranges_for_media(
                        bloques, timestamps, audio_data,
                    )
                    logger.info("[%s] Computed %d scene ranges from TTS timestamps "
                                "(each subscene gets its own media)", self.canal, len(scene_ranges))
                except SemanticDurationFloorError:
                    raise
                except Exception as e:
                    logger.warning("[%s] Could not compute scene ranges: %s", self.canal, e)

            # ── Save scene_ranges for phase_video (ensures 1:1 alignment) ──
            self._last_scene_ranges = scene_ranges
            self._last_media_assets = None

            # ── P4 fix: re-anchor theme to the final timed script before the
            # bible and stock search, so era/subject match the narration ──
            self._reanchor_theme_from_script(script)

            # ── Phase 3: Visual Bible (LLM-generated visual direction) ──
            if self._media_strategy.get("visual_bible_enabled", False):
                self._generate_and_inject_visual_bible(bloques, scene_ranges)

            # ── SuperServer (opt-in): pre-genera las imágenes IA en la flota y
            # las sirve desde caché. No-op por defecto; si falla, cae a local.
            self._prefetch_ai_images(bloques, scene_ranges, script)

            logger.info("[%s] Fetching media for %d scenes", self.canal,
                        len(scene_ranges) if scene_ranges else len(bloques))

            # Fetch one asset per scene (scene_ranges or bloques as fallback)
            n_total = len(scene_ranges) if scene_ranges else len(bloques)
            def _media_progress(i_scene: int, total: int):
                if total > 0:
                    pct = 46 + int((i_scene / total) * 6)
                    self._emit_progress(pct, "images",
                        f"Descargando media: {i_scene}/{total}...")
            media_assets = self.media_fetcher.fetch_for_script(
                bloques=bloques,
                scene_ranges=scene_ranges,
                progress_cb=_media_progress,
                visual_snapshot=self._visual_snapshot,
            )
            self._last_media_assets = media_assets

            # Post-process images only (videos are used as-is)
            skip_processing = getattr(self.config, "IMAGE_PROCESSING_DISABLED", False)
            if skip_processing:
                logger.info("[%s] Image processing disabled (test mode) — using raw images", self.canal)
            for asset in media_assets:
                if asset["type"] == "image" and asset["path"] and not skip_processing:
                    try:
                        asset["path"] = self.image_processor.process(Path(asset["path"]))
                    except Exception as exc:
                        logger.warning("[%s] Image processing failed for %s: %s",
                                       self.canal, asset["path"], exc)

            # Count stats
            n_video = sum(1 for a in media_assets if a["type"] == "video")
            n_image = sum(1 for a in media_assets if a["type"] == "image")
            n_placeholder = sum(1 for a in media_assets if a["type"] == "placeholder")
            self._emit_progress(53, "images", f"Imagenes listas: {n_video} videos + {n_image} imagenes")

            duration_ms = int((time.time() - start) * 1000)
            self._timing["phases"]["media"] = duration_ms
            self.db.log_pipeline(
                self.canal, "media", "success",
                f"Fetched {len(media_assets)} assets ({n_video} video, {n_image} image, {n_placeholder} placeholder)",
                content_id=script.get("id"),
                duration_ms=duration_ms,
            )
            # ── Lock media files for this job ──
            if job_id is not None:
                _media_paths = [str(a["path"]) for a in media_assets if a.get("path")]
                if _media_paths:
                    _locked = self.db.lock_media_files(job_id, _media_paths)
                    logger.info("[%s] Locked %d media files for job #%d", self.canal, _locked, job_id)
            return media_assets

        except Exception as e:
            logger.error(f"[{self.canal}] Media fetch failed: {e}")
            _safe_log_error(self.db, self.canal, "media", str(e))
            return None

    def _media_fetch_on_demand(self, query: str, duration: float):
        """Fetch a single image urgently for dynamic gap filling.

        Called by the VideoEditor during rendering when a scene has no
        available asset. Searches all image providers for one image
        matching the query. Returns a Path or None.
        """
        from pathlib import Path as _Path2
        try:
            asset = self.media_fetcher.fetch_single_image_urgent(query)
            if asset and asset.get("path") and _Path2(asset["path"]).exists():
                return _Path2(asset["path"])
        except Exception as e:
            logger.warning("[%s] On-demand image fetch failed for query=%r: %s",
                           self.canal, query[:60], e)
        return None

    def _phase_images_legacy(self, script: dict) -> Optional[list]:
        """Legacy image fetching — kept for scripts without bloques field."""
        return self.phase_images(script)

    def phase_images(self, script: dict) -> Optional[list]:
        """Legacy image fetching using old ImageFetcher (kept for backward compat)."""
        start = time.time()

        try:
            import json
            escenas_raw = script.get("escenas") or script.get("escenas_json")
            if isinstance(escenas_raw, str):
                escenas = json.loads(escenas_raw)
            else:
                escenas = escenas_raw or []

            # P8: pass the global theme so the legacy path stays coherent with
            # the video (era/subject) instead of a bare 7-word snippet.
            image_paths = self.image_fetcher.fetch_for_script(
                escenas, theme_ctx=getattr(self, "_theme_context", None),
            )

            # Process each image
            processed = []
            for scene_images in image_paths:
                scene_processed = []
                for img_path in scene_images:
                    processed_path = self.image_processor.process(img_path)
                    scene_processed.append(processed_path)
                processed.append(scene_processed)

            duration_ms = int((time.time() - start) * 1000)
            self._timing["phases"]["images"] = duration_ms
            total_imgs = sum(len(s) for s in processed)
            self.db.log_pipeline(self.canal, "images", "success",
                                  f"Fetched & processed {total_imgs} images (legacy)",
                                  content_id=script.get("id"),
                                  duration_ms=duration_ms)
            return processed

        except Exception as e:
            logger.error(f"[{self.canal}] Image pipeline (legacy) failed: {e}")
            _safe_log_error(self.db, self.canal, "images", str(e))
            return None

    def phase_video(self, script: dict, audio_data: dict,
                     media_assets: list, job_id: int = None) -> Optional[dict]:
        """Assemble the final video from blocks + media assets.

        Uses v2 block-based API when bloques are available in the script,
        falling back to legacy scene-based assembly.
        """
        start = time.time()

        try:
            import json
            import shutil

            try:
                _disk = shutil.disk_usage(Path("output"))
                _free_gb = _disk.free / (1024**3)
                logger.info("[%s] Disk free before render: %.1f GB", self.canal, _free_gb)
                if _free_gb < 1.0:
                    logger.warning(
                        "[%s] ⚠️  Only %.1f GB free — render may fail due to disk space!",
                        self.canal, _free_gb,
                    )
            except Exception:
                pass

            # Get bloques from script
            bloques_raw = script.get("bloques") or script.get("bloques_json")
            if isinstance(bloques_raw, str):
                bloques = json.loads(bloques_raw)
            else:
                bloques = bloques_raw or []

            # Select a title
            titulo_raw = script.get("titulo_options", "[]")
            if isinstance(titulo_raw, str):
                titulo_options = json.loads(titulo_raw)
            else:
                titulo_options = titulo_raw or ["Historia Impactante"]
            titulo_selected = titulo_options[0] if titulo_options else "Historia Impactante"

            # ── Fase 6: prohibir el render sin sus dependencias ──
            # Un guion por bloques NO debe caer nunca al ensamblador legacy
            # (espera marcadores [ESCENA:] inexistentes). Si falta audio/media,
            # se falla con causa explícita en vez de un error tardío y opaco.
            if bloques and (not isinstance(audio_data, dict)
                            or not audio_data.get("timestamps")
                            or not audio_data.get("audio_path")):
                logger.error(
                    "[%s] Render abortado: guion por bloques sin audio/timestamps",
                    self.canal,
                )
                _safe_log_error(self.db, self.canal, "video",
                                "render_blocked_missing_audio")
                return None
            if bloques and not media_assets:
                logger.error(
                    "[%s] Render abortado: guion por bloques sin assets de media",
                    self.canal,
                )
                _safe_log_error(self.db, self.canal, "video",
                                "render_blocked_missing_media")
                return None

            if bloques and media_assets:
                # ── v2: block-based assembly ─────────────────
                self._emit_progress(60, "video", f"Renderizando video con {len(bloques)} bloques (MoviePy)...")
                logger.info("[%s] Building video with v2 block API: %d blocks, %d assets",
                            self.canal, len(bloques), len(media_assets))
                # Set on-demand image fetcher for dynamic gap filling
                self.video_editor._on_demand_fetcher = self._media_fetch_on_demand
                video_path = self.video_editor.build_video(
                    bloques=bloques,
                    media_assets=media_assets,
                    audio_path=audio_data["audio_path"],
                    timestamps=audio_data["timestamps"],
                    scene_ranges=getattr(self, "_last_scene_ranges", None),
                    job_id=job_id,
                    cta_audio_path=audio_data.get("cta_audio_path"),
                    video_id=self.db_video_id,
                    progress_cb=self._emit_progress,
                )
            else:
                # ── Legacy fallback: scene-based assembly ────
                logger.info("[%s] No bloques — using legacy scene-based video assembly", self.canal)
                scenes = self.tts.parse_scenes(script.get("guion", ""))
                if not scenes:
                    logger.error(f"[{self.canal}] No scenes parsed from script")
                    return None

                if not isinstance(media_assets, list) or not media_assets:
                    logger.error(f"[{self.canal}] No media assets for legacy assembly")
                    return None

                # Convert flat media_assets to per-scene format for legacy
                # (approximate: one asset per scene)
                legacy_image_paths = []
                for asset in media_assets:
                    if asset["type"] in ("image", "video") and asset["path"]:
                        legacy_image_paths.append([asset["path"]])
                    else:
                        legacy_image_paths.append([])

                video_path = self.video_editor.build_video(
                    scenes=scenes,
                    image_paths=legacy_image_paths,
                    audio_path=audio_data["audio_path"],
                    timestamps=audio_data["timestamps"],
                    job_id=job_id,
                )

            # Generate thumbnail (non-fatal: video is still valid without it)
            thumbnail_path = None
            try:
                # Check if viral mode with original thumbnail URL
                viral_thumb_url = script.get("_viral_original_thumbnail", "")
                if self.source_mode == "viral" and viral_thumb_url:
                    self._emit_progress(65, "video", "Clonando miniatura viral (Vision AI + Pollo AI)...")
                    logger.info("[%s] VIRAL THUMB: Cloning from '%s'", self.canal, viral_thumb_url[:100])
                    from pipeline.viral_cloner import clone_thumbnail
                    video_id_for_thumb = self.db_video_id or 0
                    thumbnail_path = clone_thumbnail(
                        original_thumbnail_url=viral_thumb_url,
                        channel_slug=self.canal,
                        channel_display_name=getattr(self.config, "CANAL_DISPLAY_NAME", ""),
                        channel_description=getattr(self.config, "CHANNEL_ABOUT_SECTION", ""),
                        channel_theme=getattr(self.config, "CANAL_TAGLINE", ""),
                        script_text=script.get("guion", "")[:1500],
                        keywords=keywords if 'keywords' in dir() else [],
                        video_id=video_id_for_thumb,
                    )
                    logger.info("[%s] Viral thumbnail cloned: %s", self.canal, thumbnail_path)
                    # Save raw base path for phase_metadata recompose (pre-F4 Pollo image)
                    if video_id_for_thumb:
                        _viral_raw_base = Path("output/thumbnails") / self.canal / f"viral_raw_{video_id_for_thumb}.jpg"
                        if _viral_raw_base.exists():
                            self._viral_raw_base_path = str(_viral_raw_base)
                            logger.info("[%s] Saved viral raw base for metadata phase: %s", self.canal, self._viral_raw_base_path)
                else:
                    self._emit_progress(65, "video", "Generando miniatura viral (Pollo AI)...")
                    # Collect scene images for thumbnail from media_assets (images only, not videos)
                    scene_images_for_thumb = []
                    if isinstance(media_assets, list):
                        for asset in media_assets:
                            if asset["type"] == "image" and asset["path"]:
                                scene_images_for_thumb.append([asset["path"]])

                    keywords_raw = script.get("keywords_json") if isinstance(script.get("keywords_json"), str) else (script.get("keywords") or script.get("keywords_json", []))
                    if isinstance(keywords_raw, str):
                        keywords = json.loads(keywords_raw)
                    else:
                        keywords = keywords_raw or []

                    thumbnail_path = self.thumbnail_maker.make_viral_thumbnail(
                        title=titulo_selected,
                        overlay_text="",
                        keywords=keywords,
                        scene_images=scene_images_for_thumb or [],
                        script_text=script.get("guion", "")[:1500],
                        canal_slug=self.canal,
                        channel_display_name=getattr(self.config, "CANAL_DISPLAY_NAME", ""),
                        channel_description=getattr(self.config, "CHANNEL_ABOUT_SECTION", ""),
                        channel_theme=getattr(self.config, "CANAL_TAGLINE", ""),
                    )
            except Exception as thumb_exc:
                logger.warning("[%s] Thumbnail generation failed (non-fatal): %s", self.canal, thumb_exc)
                import traceback
                logger.debug(traceback.format_exc())
                thumbnail_path = ""

            duration_ms = int((time.time() - start) * 1000)
            self._timing["phases"]["video_assembly"] = duration_ms
            self.db.log_pipeline(self.canal, "video", "success",
                                  f"Video: {video_path}",
                                  content_id=script.get("id"),
                                  duration_ms=duration_ms)

            # ── Save video to database ──
            channel_id = self._get_channel_id()
            timestamps = audio_data.get("timestamps", [])
            duracion_seg = int(timestamps[-1]["end_ms"] / 1000) if timestamps and "end_ms" in timestamps[-1] else (
                int(timestamps[-1]["end"]) if timestamps else 0)
            source_url = script.get("_viral_original_video_url", "") if self.source_mode == "viral" else ""

            if self.db_video_id is not None:
                # API mode: update the pre-created record (single-source-of-truth)
                self.db.update_video(
                    self.db_video_id,
                    script_id=script.get("id"),
                    video_path=str(video_path),
                    thumbnail_path=str(thumbnail_path),
                    audio_path=audio_data["audio_path"],
                    titulo_final=titulo_selected,
                    duracion_seg=duracion_seg,
                    channel_id=channel_id,
                    source_url=source_url,
                    source_mode=self.source_mode,
                )
                video_id = self.db_video_id
            else:
                # CLI standalone mode: insert a new record
                video_id = self.db.insert_video(
                    script_id=script.get("id"),
                    canal=self.canal,
                    video_path=str(video_path),
                    thumbnail_path=str(thumbnail_path),
                    audio_path=audio_data["audio_path"],
                    titulo_final=titulo_selected,
                    duracion_seg=duracion_seg,
                    channel_id=channel_id,
                    source_url=source_url,
                    source_mode=self.source_mode,
                )

            # ── Flush cross-video dedup history (v9) ──────────
            try:
                self.media_fetcher.flush_asset_history(self.db, video_id)
            except Exception as exc:
                logger.debug("[%s] flush_asset_history failed (non-critical): %s",
                             self.canal, exc)

            # ── P01-K: flush semantic selection provenance (video_id now known) ──
            try:
                self.media_fetcher.flush_selection_decisions(self.db, video_id)
            except Exception as exc:
                logger.debug("[%s] flush_selection_decisions failed (non-critical): %s",
                             self.canal, exc)

            return {
                "video_path": str(video_path),
                "thumbnail_path": str(thumbnail_path),
                "thumbnail_base_path": str(
                    # Viral mode: use saved raw base from clone_thumbnail
                    # Non-viral mode: use raw Pollo image from thumbnail_maker
                    getattr(self, '_viral_raw_base_path', None) or
                    getattr(self.thumbnail_maker, '_last_raw_base', None) or 
                    str(thumbnail_path)
                ),
                "titulo": titulo_selected,
                "video_id": video_id,
            }

        except Exception as e:
            self._last_video_error = str(e)
            logger.error(f"[{self.canal}] Video assembly failed: {e}")
            _safe_log_error(self.db, self.canal, "video", str(e))
            return None

    def _get_channel_id(self) -> int:
        """Resolve the database channel_id from the canal slug.
        
        Returns the channels.id for self.canal, or None if not found.
        """
        try:
            with self.db._connect() as conn:
                row = conn.execute(
                    "SELECT id FROM channels WHERE slug = ?", (self.canal,)
                ).fetchone()
            return row["id"] if row else None
        except Exception:
            return None

    @staticmethod
    def _norm_demand_query(query) -> str:
        return " ".join(str(query or "").split()).lower()

    def _demand_suppressed_set(self) -> set:
        s = getattr(self, "_demand_suppressed_queries", None)
        if not isinstance(s, set):
            s = set()
            self._demand_suppressed_queries = s
        return s

    def _suppress_demand_query(self, query) -> None:
        """Filtra una query en memoria (mismo intento y siguientes del worker)."""
        key = self._norm_demand_query(query)
        if key:
            self._demand_suppressed_set().add(key)

    def _load_demand_suppressed_from_db(self) -> set:
        suppressed: set = set()
        try:
            cid = self._get_channel_id()
            getter = getattr(self.db, "get_suppressed_topic_demand_queries", None)
            if cid is not None and callable(getter):
                for q in (getter(cid) or []):
                    key = self._norm_demand_query(q)
                    if key:
                        suppressed.add(key)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] load suppressed demand queries failed: %s",
                         getattr(self, "canal", "?"), exc)
        return suppressed

    def _mark_demand_query_rejected(self, query, status: str = "rejected") -> None:
        """Marca la query como usada/rechazada (memoria + DB, scope por canal)."""
        norm = self._norm_demand_query(query)
        if not norm:
            return
        self._demand_suppressed_set().add(norm)
        try:
            cid = self._get_channel_id()
            if cid is None:
                return
            if status == "used":
                method = getattr(self.db, "mark_topic_demand_used", None)
            else:
                method = getattr(self.db, "mark_topic_demand_rejected", None)
            if not callable(method) and status != "used":
                method = getattr(self.db, "mark_topic_demand_used", None)
            if callable(method):
                method(cid, " ".join(str(query or "").split()))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] mark demand candidate %s failed: %s",
                         getattr(self, "canal", "?"), status, exc)

    def _discard_candidate(self, content_item: dict, demand_status: str = "rejected") -> None:
        """Descarta un candidato: raw_content (si tiene id) y demanda persistida."""
        if not isinstance(content_item, dict):
            return
        cid = content_item.get("id")
        if cid is not None:
            try:
                self.db.mark_content_used(cid)
            except Exception as _mcu:
                logger.warning(f"[{self.canal}] mark_content_used failed: {_mcu}")
        if str(content_item.get("source") or "") == "topic_demand":
            q = content_item.get("demand_query") or content_item.get("text") or ""
            self._mark_demand_query_rejected(q, status=demand_status)

    def _filter_on_niche_marking_demand(self, items, cfg, strict: bool = False):
        """filter_on_niche que además marca los candidatos de demanda descartados."""
        from pipeline.niche_guard import filter_on_niche
        items = list(items or [])
        demand_items = [
            ci for ci in items
            if isinstance(ci, dict) and str(ci.get("source") or "") == "topic_demand"
            and ci.get("demand_query")
        ]
        kept, dropped = filter_on_niche(
            items,
            lambda ci: f"{ci.get('title') or ''} {ci.get('text') or ''}"[:400],
            cfg,
            strict=strict,
        )
        if dropped and demand_items:
            kept_ids = {id(ci) for ci in kept}
            for ci in demand_items:
                if id(ci) not in kept_ids:
                    self._mark_demand_query_rejected(ci.get("demand_query"), status="rejected")
        return kept, dropped

    def _demand_items_as_content(self, limit: int = 5) -> list[dict]:
        """Convierte candidatos de demanda (Fase 2) en content_items de respaldo.

        Permite guionar por demanda real cuando los scrapers externos están
        bloqueados y ``get_unused_content`` queda vacío, evitando dejar el canal
        seco. ``id`` es None (no son filas de raw_content); el consumo se marca
        vía ``mark_topic_demand_used`` / ``mark_topic_demand_rejected``.
        """
        items: list[dict] = []
        _rejected = 0
        _seen: set[str] = set()
        suppressed = self._demand_suppressed_set()
        for c in (getattr(self, "_demand_candidates", []) or []):
            q = " ".join(str(c.get("query") or "").split())
            if not q:
                continue
            norm = self._norm_demand_query(q)
            if norm in suppressed or norm in _seen:
                continue
            _seen.add(norm)
            _ev = self._semantic_niche_eval(q)
            if _ev.get("applied") and not _ev.get("allowed"):
                _rejected += 1
                self._set_niche_state_from_eval(_ev)
                if _ev.get("reason") == "clasificador_fallo":
                    # Fallo del clasificador: no es rechazo definitivo; solo
                    # no reofrecerlo en esta pasada.
                    self._suppress_demand_query(q)
                else:
                    self._mark_demand_query_rejected(q, status="rejected")
                continue
            items.append({
                "id": None,
                "source": "topic_demand",
                "url": "",
                "title": q[:200],
                "text": q,
                "subreddit": None,
                "score": float(c.get("demand_score") or 0.0),
                "demand_query": q,
                "experiment_cluster_id": str(c.get("experiment_cluster_id") or ""),
            })
            if len(items) >= limit:
                break
        if _rejected and not items:
            self._last_demand_all_off_niche = True
        else:
            self._last_demand_all_off_niche = False
        return items

    def _shorts_winner_items(self, limit: int = 3) -> list[dict]:
        """I-06: content_items a partir de candidatos sembrados desde shorts."""
        items: list[dict] = []
        _seen: set[str] = set()
        suppressed = self._demand_suppressed_set()
        for c in (getattr(self, "_demand_candidates", []) or []):
            if str(c.get("source") or "") != "shorts_winner":
                continue
            q = " ".join(str(c.get("query") or "").split())
            if not q:
                continue
            norm = self._norm_demand_query(q)
            if norm in suppressed or norm in _seen:
                continue
            _seen.add(norm)
            _ev = self._semantic_niche_eval(q)
            if _ev.get("applied") and not _ev.get("allowed"):
                self._set_niche_state_from_eval(_ev)
                if _ev.get("reason") == "clasificador_fallo":
                    self._suppress_demand_query(q)
                else:
                    self._mark_demand_query_rejected(q, status="rejected")
                continue
            items.append({
                "id": None,
                "source": "topic_demand",
                "url": "",
                "title": q[:200],
                "text": q,
                "subreddit": None,
                "score": float(c.get("demand_score") or 0.0),
                "demand_query": q,
                "experiment_cluster_id": str(c.get("experiment_cluster_id") or ""),
            })
            if len(items) >= limit:
                break
        return items

    def _load_persisted_demand_candidates(self) -> list[dict]:
        """Lee candidatos activos ya persistidos en ``topic_demand_candidates``.

        Excluye ``used``/``rejected`` en SQL para que los consumidos no ocupen
        el ``LIMIT`` y los temas sembrados sigan llegando al guion.
        """
        try:
            cid = self._get_channel_id()
            if cid is None or not hasattr(self.db, "get_recent_topic_demand_candidates"):
                return []
            try:
                rows = self.db.get_recent_topic_demand_candidates(
                    cid, limit=50, min_score=0.0,
                    exclude_statuses=("used", "rejected"),
                ) or []
            except TypeError:
                rows = self.db.get_recent_topic_demand_candidates(
                    cid, limit=50, min_score=0.0
                ) or []
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] persisted demand candidates error: %s", self.canal, exc)
            return []
        out: list[dict] = []
        suppressed = self._demand_suppressed_set()
        for r in rows:
            if not isinstance(r, dict):
                try:
                    r = dict(r)
                except Exception:  # noqa: BLE001
                    continue
            status = str(r.get("status") or "new").strip().lower()
            if status in ("used", "rejected"):
                continue
            q = " ".join(str(r.get("query") or "").split())
            if not q:
                continue
            if self._norm_demand_query(q) in suppressed:
                continue
            out.append({
                "query": q,
                "source": str(r.get("source") or "autocomplete"),
                "demand_score": float(r.get("demand_score") or 0.0),
                "experiment_cluster_id": str(r.get("experiment_cluster_id") or ""),
            })
        return out

    def _seed_topics_from_demand(self) -> list[dict]:
        """Fase 2: recolecta y persiste candidatos de tema por demanda de búsqueda.

        0 cuota (autocompletado público). Fail-open: sin red no cambia nada.
        Incluye los candidatos ya persistidos (p. ej. ``shorts_winner``) para
        que lleguen a la selección de guion.
        """
        try:
            from pipeline.topic_seeding import seed_channel
            cid = self._get_channel_id()
            cfg = getattr(self, "config", None)
            if cid is None or cfg is None:
                self._demand_candidates = []
                return []
            # Refrescar queries suprimidas del canal (usadas/rechazadas) para
            # no reofrecerlas aunque el autocompletado las vuelva a sugerir.
            self._demand_suppressed_set().update(self._load_demand_suppressed_from_db())
            suppressed = self._demand_suppressed_set()
            try:
                candidates = seed_channel(self.db, cid, cfg, persist=True) or []
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{self.canal}] seed_channel error (fail-open): {exc}")
                candidates = []
            persisted = self._load_persisted_demand_candidates()
            merged: dict[str, dict] = {}
            for c in list(persisted) + list(candidates):
                if not isinstance(c, dict):
                    continue
                q = " ".join(str(c.get("query") or "").split())
                if not q:
                    continue
                key = self._norm_demand_query(q)
                if key in suppressed:
                    continue
                cur = merged.get(key)
                if cur is None:
                    merged[key] = dict(c)
                    continue
                if not cur.get("experiment_cluster_id") and c.get("experiment_cluster_id"):
                    cur["experiment_cluster_id"] = c.get("experiment_cluster_id")
                if float(c.get("demand_score") or 0.0) > float(cur.get("demand_score") or 0.0):
                    cur["demand_score"] = c.get("demand_score")
                # Preferir etiqueta shorts_winner si existe (I-06).
                if c.get("source") == "shorts_winner":
                    cur["source"] = "shorts_winner"
            merged_list = sorted(
                merged.values(),
                key=lambda c: float(c.get("demand_score") or 0.0),
                reverse=True,
            )
            self._demand_candidates = merged_list
            if candidates:
                try:
                    self.db.bump_system_counter(
                        "topics_seeded_from_demand", len(candidates)
                    )
                except Exception:  # noqa: BLE001
                    pass
            if merged_list:
                logger.info(
                    "[%s] Fase 2: %d candidatos de demanda de búsqueda (top: %s)",
                    self.canal, len(merged_list),
                    ", ".join(c.get("query", "") for c in merged_list[:3]),
                )
            return merged_list
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{self.canal}] topic seeding error (fail-open): {exc}")
            try:
                self._demand_candidates = self._load_persisted_demand_candidates()
            except Exception:  # noqa: BLE001
                self._demand_candidates = []
            return self._demand_candidates

    def _rebuild_video_data_from_db(self, fallback: dict | None = None) -> dict | None:
        """Reconstruct video_data from the DB when the checkpoint lacks 'video'.

        upload_only workers skip the render phase, so video_data normally comes
        from checkpoint_data['video']. If that entry is missing (legacy videos
        rendered before the checkpoint was introduced), rebuild it from the
        videos table columns so the upload does not crash with a NoneType.

        Returns a dict with video_path/thumbnail_path/titulo, or None if the
        video record cannot be found.
        """
        if self.db is None or self.db_video_id is None:
            return None
        try:
            row = self.db.get_video(self.db_video_id)
            if not row:
                return None
            vp = row.get("video_path") or ""
            if not vp or not __import__("pathlib").Path(vp).exists():
                return None
            rebuilt = {
                "video_path": str(vp),
                "thumbnail_path": str(row.get("thumbnail_path") or ""),
                "titulo": str(row.get("titulo_final") or ""),
            }
            if fallback and isinstance(fallback, dict):
                for k in ("thumbnail_path", "titulo"):
                    if not rebuilt.get(k) and fallback.get(k):
                        rebuilt[k] = fallback[k]
            logger.info(
                "[%s] Reconstruido video_data desde DB para video #%s (path=%s)",
                self.canal, self.db_video_id, rebuilt["video_path"],
            )
            return rebuilt
        except Exception as exc:
            logger.warning("[%s] _rebuild_video_data_from_db failed: %s", self.canal, exc)
            return None

    # ═══════════════════════════════════════════════════════════════════
    # Phase 1.5: Pre-validation (after script, before TTS)
    # ═══════════════════════════════════════════════════════════════════

    def phase_pre_validate(self, script: dict) -> 'PreValidationResult':
        """Early gate: sanity-checks before investing compute in TTS/media/render.

        BLOCKING: empty title, empty script body → raises RuntimeError.
        WARNING: duration estimate outside config range → logs warning.

        Raises:
            RuntimeError: If a blocking check fails. The caller should
                abort the pipeline without wasting further resources.
        """
        from pipeline.video_validator import VideoValidator

        # Editorial guard is opt-in and evaluated only for newly activated
        # channel content, before TTS/render. Ambiguous topics alert for human
        # review; clearly out-of-niche topics fail closed.
        from pipeline.editorial_guard import validate_new_content
        editorial = validate_new_content(script, self.config, self.db, self.canal)
        if not editorial.allowed:
            raise RuntimeError(editorial.reason)

        # ── T1.4: gate de novedad de guion (anti-plantilla / anti-repetición) ──
        # Bloquea guiones casi-idénticos a uno previo del canal ANTES de gastar
        # TTS/media/render. Fail-open ante errores técnicos.
        try:
            from pipeline.script_history_gate import (
                check_script_novelty, get_novelty_settings,
            )
            _nv_enabled, _nv_thr = get_novelty_settings(self.config)
            if _nv_enabled:
                _novelty = check_script_novelty(
                    script.get("guion") or "", self.canal, self.db,
                    threshold=_nv_thr,
                    # El guion ya está en `scripts` (insert previo a la
                    # pre-validación): excluirlo para no compararlo consigo mismo.
                    exclude_id=script.get("id"),
                )
                if not _novelty.novel:
                    try:
                        self.db.bump_system_counter("script_novelty_blocked")
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        from api.services.lifecycle_monitor import emit_alert
                        _ch = self.db.get_channel_by_slug(self.canal)
                        emit_alert(
                            self.db, entity_type="system",
                            entity_id=(_ch or {}).get("id") or 0,
                            channel_id=(_ch or {}).get("id"),
                            alert_type="script_repetition_blocked",
                            severity="warning",
                            title=f"Guion bloqueado por repetición ({self.canal})",
                            message=(f"Similitud {_novelty.similarity:.2f} con el "
                                     f"guion #{_novelty.similar_to_id}; se aborta "
                                     f"antes de TTS/render."),
                            metadata={
                                "similar_to": _novelty.similar_to_id,
                                "similarity": _novelty.similarity,
                            },
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    raise RuntimeError(
                        f"Guion repetido (sim={_novelty.similarity:.2f} "
                        f"vs script #{_novelty.similar_to_id})"
                    )
        except RuntimeError:
            raise
        except Exception as _nv_exc:  # noqa: BLE001
            logger.warning(
                "[%s] script-novelty gate error (fail-open): %s",
                self.canal, _nv_exc,
            )

        validator = VideoValidator(self.config)
        result = validator.pre_validate(script)

        # Log each check
        for check in result.checks:
            level = logging.WARNING if not check.passed else logging.INFO
            logger.log(
                level,
                "[%s] Pre-validate [%s]: %s %s",
                self.canal,
                check.name,
                "✓" if check.passed else "✗",
                check.message,
            )

        # Log summary
        if result.warnings:
            logger.warning(
                "[%s] Pre-validate WARNINGS (%d): %s",
                self.canal,
                len(result.warnings),
                "; ".join(result.warnings),
            )

        if not result.passed:
            error_report = "\n".join(f"  - {e}" for e in result.blocking_errors)
            logger.error(
                "[%s] PRE-VALIDATION FAILED — aborting before TTS/render:\n%s",
                self.canal,
                error_report,
            )
            raise RuntimeError(
                f"Pre-validation failed for {self.canal}: {result.blocking_errors[0]}"
            )

        logger.info(
            "[%s] Pre-validation PASSED (%d checks)",
            self.canal,
            len(result.checks),
        )
        return result

    # ═══════════════════════════════════════════════════════════════════
    # Phase 5.5: Post-validation (after metadata, before upload)
    # ═══════════════════════════════════════════════════════════════════

    def phase_post_validate(
        self,
        video_data: dict,
        metadata: dict,
        script: dict = None,
    ) -> 'PostValidationResult':
        """Late gate: quality check before upload. Never discards.

        BLOCKING: file missing, file corrupt → raises RuntimeError.
        WARNING: duration out of range → logs warning (never blocks).
        AUTO-FIX: missing description/tags → LLM regenerate.
        BELT+SUSPENDERS: verify title power word guarantee.

        Args:
            video_data: Dict from phase_video (video_path, etc.)
            metadata: Dict from phase_metadata (selected_title, description, tags)
            script: Original script dict for LLM re-generation context

        Returns:
            PostValidationResult with checks and possibly updated metadata.

        Raises:
            RuntimeError: If a blocking check fails (file missing/corrupt).
                The video record is preserved for diagnosis — never deleted.
        """
        from pipeline.video_validator import VideoValidator, PostValidationResult

        video_path = video_data.get("video_path", "")
        title = metadata.get("selected_title", video_data.get("titulo", ""))
        description = metadata.get("description", "")
        tags = metadata.get("tags", [])

        validator = VideoValidator(self.config)
        result = validator.post_validate(
            video_path=video_path,
            title=title,
            description=description,
            tags=tags,
            metadata_gen=self.metadata_gen,
            script=script,
        )

        # Log each check
        for check in result.checks:
            if not check.passed and check.severity == "blocking":
                logger.error(
                    "[%s] Post-validate [%s] ✗ %s",
                    self.canal, check.name, check.message,
                )
            elif not check.passed:
                logger.warning(
                    "[%s] Post-validate [%s] ⚠ %s",
                    self.canal, check.name, check.message,
                )
            elif check.auto_fixed:
                logger.info(
                    "[%s] Post-validate [%s] ↻ %s",
                    self.canal, check.name, check.message,
                )
            else:
                logger.info(
                    "[%s] Post-validate [%s] ✓ %s",
                    self.canal, check.name, check.message,
                )

        # ── Apply auto-fix updates to metadata dict ────────────────
        if result.auto_fixes_applied:
            if result.updated_title and result.updated_title != title:
                metadata["selected_title"] = result.updated_title
            if result.updated_description and result.updated_description != description:
                metadata["description"] = result.updated_description
            if result.updated_tags and result.updated_tags != tags:
                metadata["tags"] = result.updated_tags
            logger.info(
                "[%s] Post-validate auto-fixes applied: %s",
                self.canal, ", ".join(result.auto_fixes_applied),
            )

        # ── Handle blocking errors ─────────────────────────────────
        if not result.passed:
            error_report = "\n".join(f"  - {e}" for e in result.blocking_errors)
            logger.error(
                "[%s] POST-VALIDATION FAILED — blocking upload:\n%s\n"
                "Video record preserved for diagnosis.",
                self.canal,
                error_report,
            )
            raise RuntimeError(
                f"Post-validation blocked upload for {self.canal}: "
                f"{result.blocking_errors[0]}"
            )

        # ── Log warnings ───────────────────────────────────────────
        if result.warnings:
            logger.warning(
                "[%s] Post-validate WARNINGS (%d) — uploading anyway, "
                "monitor should investigate:\n  • %s",
                self.canal,
                len(result.warnings),
                "\n  • ".join(result.warnings),
            )

        logger.info(
            "[%s] Post-validation PASSED (%d checks, %d auto-fixes, %d warnings)",
            self.canal,
            len(result.checks),
            len(result.auto_fixes_applied),
            len(result.warnings),
        )
        return result

    def phase_metadata(self, script: dict, video_data: dict,
                        source_content: dict = None) -> Optional[dict]:
        """Generate SEO metadata via AI and regenerate thumbnail with overlay text.

        When source_mode='viral', uses cloned metadata from the viral source
        instead of generating new metadata with AI.
        
        Args:
            script: Script dict from phase_generate_script
            video_data: Video data dict from phase_video (with video_path, thumbnail_path)
            source_content: Optional raw_content dict for additional context
            
        Returns:
            metadata dict: {titles, selected_title, description, tags, thumbnail_text, ...}
            Also updates video_data['thumbnail_path'] in-place with the enhanced thumbnail.
        """
        start = time.time()
        self._emit_progress(57, "video", "Ensamblando video...")

        try:
            if self.source_mode == "viral" and script.get("_viral_meta_json"):
                # Viral mode: use cloned metadata instead of AI generation
                logger.info(f"[{self.canal}] Phase 5a: Building viral metadata from clone...")
                from pipeline.viral_cloner import build_viral_metadata
                metadata = build_viral_metadata(
                    viral_meta_json=script["_viral_meta_json"],
                    channel_slug=self.canal,
                )
                if metadata:
                    logger.info(
                        f"[{self.canal}] Viral metadata: title='{metadata['selected_title'][:60]}', "
                        f"{len(metadata['tags'])} tags"
                    )
                else:
                    logger.warning("[%s] Viral metadata build returned empty — using fallback", self.canal)
                    metadata = self.metadata_gen._fallback_metadata(script)
            else:
                # 1. Generate AI-powered metadata (original mode)
                logger.info(f"[{self.canal}] Phase 5a: Generating SEO metadata via AI...")
                metadata = self.metadata_gen.generate(script, source_content)
                
                if not metadata:
                    logger.warning(f"[{self.canal}] Metadata generation returned empty — using fallback")
                    metadata = self.metadata_gen._fallback_metadata(script)
                
                logger.info(
                    f"[{self.canal}] Metadata: title='{metadata['selected_title'][:60]}', "
                    f"{len(metadata['tags'])} tags, thumbnail_text='{metadata['thumbnail_text']}'"
                )
            
            # 2. Regenerate thumbnail with viral composition + marketing overlay text
            if metadata.get("thumbnail_text"):
                logger.info(
                    f"[{self.canal}] Phase 5b: Regenerating viral thumbnail with overlay text "
                    f"'{metadata['thumbnail_text']}'"
                )
                try:
                    import json as _json_meta
                    keywords = []
                    kw_raw = (script.get("keywords") or script.get("keywords_json", "[]")) if script else "[]"
                    if isinstance(kw_raw, str):
                        try: keywords = _json_meta.loads(kw_raw)
                        except: pass
                    else:
                        keywords = kw_raw or []
                    
                    # Reuse the base image from phase_video to avoid re-generating with Pollo AI
                    base_img = video_data.get("thumbnail_base_path", "")
                    
                    new_thumb = self.thumbnail_maker.make_viral_thumbnail(
                        title=metadata["selected_title"],
                        overlay_text=metadata["thumbnail_text"],
                        keywords=keywords,
                        scene_images=None,
                        script_text=script.get("guion", "")[:1500],
                        canal_slug=self.canal,
                        channel_display_name=getattr(self.config, "CANAL_DISPLAY_NAME", ""),
                        channel_description=getattr(self.config, "CHANNEL_ABOUT_SECTION", ""),
                        channel_theme=getattr(self.config, "CANAL_TAGLINE", ""),
                        base_image_path=Path(base_img) if base_img else None,
                        video_id=video_data.get("video_id", 0),
                        overlay_spec=metadata.get("thumbnail_spec"),
                    )
                    video_data["thumbnail_path"] = str(new_thumb)
                    video_data["titulo"] = metadata["selected_title"]
                    _qc = getattr(self.thumbnail_maker, "last_qc_result", None)
                    _vid = video_data.get("video_id")
                    if _vid and _qc is not None:
                        _fields = _qc.as_db_fields()
                        _fields["thumbnail_pipeline_version"] = "thumb-ctr-2026-11"
                        _spec = metadata.get("thumbnail_spec") or {}
                        if _spec.get("l1"):
                            _fields["thumbnail_overlay_l1"] = _spec.get("l1", "")
                        if _spec.get("l2"):
                            _fields["thumbnail_overlay_l2"] = _spec.get("l2", "")
                        self.db.update_video(_vid, **_fields)
                    logger.info(f"[{self.canal}] Enhanced viral thumbnail: {new_thumb}")
                except Exception as e:
                    logger.warning(f"[{self.canal}] Thumbnail regeneration failed: {e} — keeping original")
            
            duration_ms = int((time.time() - start) * 1000)
            self._timing["phases"]["metadata"] = duration_ms
            self.db.log_pipeline(self.canal, "metadata", "success",
                                 f"Titles: {len(metadata.get('titles',[]))}, Tags: {len(metadata.get('tags',[]))}",
                                 content_id=script.get("id"),
                                 duration_ms=duration_ms)

            # ── Update video record in DB with SEO metadata ──
            video_id = video_data.get("video_id")
            if video_id:
                try:
                    import json as _json_upd
                    from pipeline.packaging_brief import OverlaySpec, spec_to_db_fields
                    _spec = metadata.get("thumbnail_spec") or {}
                    _spec_fields = spec_to_db_fields(OverlaySpec.from_dict(_spec)) if _spec else {}
                    self.db.update_video(
                        video_id,
                        titulo_final=metadata.get("selected_title", video_data.get("titulo", "")),
                        description=metadata.get("description", ""),
                        tags_json=_json_upd.dumps(metadata.get("tags", []), ensure_ascii=False),
                        title_options=_json_upd.dumps(metadata.get("titles", []), ensure_ascii=False),
                        thumbnail_path=video_data.get("thumbnail_path", ""),
                        status="ready",
                        progress=100,
                        **_spec_fields,
                    )
                    logger.info(f"[{self.canal}] Video #{video_id} metadata saved to DB")
                except Exception as e:
                    logger.warning(f"[{self.canal}] Failed to update video #{video_id} metadata: {e}")

            return metadata
            
        except Exception as e:
            logger.error(f"[{self.canal}] Metadata generation failed: {e}")
            _safe_log_error(self.db, self.canal, "metadata", str(e))
            
            # Fallback: return basic metadata so pipeline can continue
            return self.metadata_gen._fallback_metadata(script)

    def phase_upload(self, script: dict, video_data: dict,
                      metadata: dict = None, job_id: int = None,
                      planned_public_at: str = None,
                      skip_lifecycle_scheduling: bool = False,
                      force_immediate: bool = False) -> Optional[str]:
        """Upload video to YouTube. Returns video_id or None.
        
        Args:
            script: Script dict with content info
            video_data: Video data dict with paths
            metadata: Optional SEO metadata dict from phase_metadata().
                      If provided, uses AI-optimized title/description/tags.
                      If None, falls back to config templates (backward compat).
            job_id: Optional generation_jobs.id. If provided, heartbeats are
                    emitted during upload to prevent false orphan detection.
            planned_public_at: Optional ISO8601 string from planning system.
                      If provided and publish_mode=scheduled, overrides the
                      calculated target_public_at to align with the planning.
            skip_lifecycle_scheduling: If True, skip scheduling lifecycle
                      actions (caller handles it separately, e.g. worker).
            force_immediate: If True, operator-forced immediate PUBLIC upload:
                      ignores the channel's scheduled PUBLISH_MODE and uploads
                      public with no publishAt (bypasses pacing/visibility
                      policy at the uploader via manual_override).
        """
        start = time.time()
        self._emit_progress(80, "upload", "Preparando subida a YouTube...")
        # Reset per-run upload state so a previous failed run's error/admission
        # flags never leak into this upload.
        self._upload_admission_denied = False
        self._upload_error = ""

        _saved_uploader_db = None  # for finally restore

        from pipeline.youtube_uploader import (
            QuotaExhaustedError,
            UploadAdmissionDeniedError,
        )

        try:
            # ── Robustez upload_only: reconstruir video_data si el checkpoint
            # no persistió la entrada 'video' (vídeos renderizados por una
            # versión anterior del pipeline). Sin esto, video_data=None crashea
            # con 'NoneType' object has no attribute 'get' en la subida.
            if not video_data or not isinstance(video_data, dict):
                video_data = self._rebuild_video_data_from_db()
            elif not video_data.get("video_path"):
                video_data = self._rebuild_video_data_from_db(video_data)
            if not video_data or not video_data.get("video_path"):
                logger.error(
                    "[%s] No se pudo reconstruir video_data para upload (db_video_id=%s) — abortando",
                    self.canal, self.db_video_id,
                )
                return None

            # Authenticate with YouTube
            self._emit_progress(83, "upload", "Autenticando con YouTube...")
            if not self.uploader.authenticate():
                logger.error(f"[{self.canal}] YouTube authentication failed")
                _safe_log_error(self.db, self.canal, "upload", "Auth failed")
                return None

            # ── Scheduled publishing: check if channel uses scheduled mode ──
            # force_immediate (manual operator action) overrides scheduled mode
            # so the video is uploaded PUBLIC now, with no publishAt.
            publish_mode = "immediate" if force_immediate else getattr(self.config, "PUBLISH_MODE", "immediate")
            publish_schedule_info = None
            
            if publish_mode == "scheduled":
                from pipeline.publish_scheduler import calculate_target_public_time, planned_target_is_off_peak
                primary_kw = getattr(self.config, "SEO_PRIMARY_KEYWORD", "")
                secondary_kws = getattr(self.config, "SEO_SECONDARY_KEYWORDS", [])
                tz = getattr(self.config, "PUBLISH_TIMEZONE", "Europe/Madrid")
                target_h = getattr(self.config, "PUBLISH_TARGET_HOUR", None)
                warmup = getattr(self.config, "PUBLISH_WARMUP_MIN", 60)
                spread_min = getattr(self.config, "PUBLISH_WINDOW_SPREAD_MIN", 90)
                channel_id = self._get_channel_id()

                # ── If the planning system provided a target, use it ──
                if planned_public_at:
                    from datetime import datetime as _dt, timezone as _tz
                    target_dt = _dt.fromisoformat(planned_public_at.replace("Z", "+00:00"))
                    if target_dt.tzinfo is None:
                        import pytz
                        local_tz = pytz.timezone(tz)
                        target_dt = local_tz.localize(target_dt).astimezone(_tz.utc)

                    now_utc_dt = _dt.now(_tz.utc)

                    # Recalculate if planned time has already passed OR lands on an
                    # off-peak hour (heuristic seed vs data-driven optimal slots).
                    off_peak = planned_target_is_off_peak(
                        planned_public_at, channel_id, self.db, tz,
                    )
                    if (target_dt < now_utc_dt + timedelta(minutes=warmup)) or off_peak:
                        if off_peak and target_dt >= now_utc_dt + timedelta(minutes=warmup):
                            logger.info(
                                "[%s] Planned public time %s is off-peak — recalculating to optimal slot.",
                                self.canal, target_dt.isoformat(),
                            )
                        else:
                            logger.info(
                                "[%s] Planned public time within warmup or past (%s). Recalculating.",
                                self.canal, target_dt.isoformat(),
                            )
                        try:
                            fallback_info = calculate_target_public_time(
                                slug=self.canal,
                                primary_keyword=primary_kw,
                                secondary_keywords=secondary_kws,
                                timezone_str=tz,
                                target_hour=target_h,
                                jitter_min=0,
                                warmup_min=warmup,
                                publish_window_spread_min=spread_min,
                                db=self.db,
                                channel_id=channel_id,
                            )
                            target_dt = _dt.fromisoformat(
                                fallback_info["target_public_at"].replace("Z", "+00:00")
                            )
                            if target_dt.tzinfo is None:
                                target_dt = target_dt.replace(tzinfo=_tz.utc)
                            # Persist recalculated target
                            try:
                                if self.db and self.db_video_id:
                                    self.db.update_video(
                                        self.db_video_id,
                                        target_public_at=target_dt.isoformat(),
                                    )
                            except Exception:
                                pass
                        except Exception:
                            target_dt = now_utc_dt + timedelta(minutes=warmup)

                    # ── Guard anti-colisión (fix ago 2026): aunque el target
                    # planificado no sea stale, empujarlo si colisiona (<gap) con
                    # otra publicación pendiente del MISMO canal. Sin este guard,
                    # la subida enviaba a YouTube un publishAt duplicado (p. ej.
                    # la ráfaga de ESR/canal4: 3 vídeos a 1/9 20:00Z).
                    try:
                        from pipeline.publish_scheduler import _avoid_channel_collision
                        adjusted_dt = _avoid_channel_collision(
                            channel_id, target_dt, db=self.db, slug=self.canal,
                        )
                        if adjusted_dt != target_dt:
                            logger.info(
                                "[%s] Target planificado %s colisiona — empujado a %s",
                                self.canal, target_dt.isoformat(), adjusted_dt.isoformat(),
                            )
                            target_dt = adjusted_dt
                            try:
                                if self.db and self.db_video_id:
                                    self.db.update_video(
                                        self.db_video_id,
                                        target_public_at=target_dt.isoformat(),
                                    )
                            except Exception:
                                pass
                    except Exception:
                        pass

                    publish_schedule_info = {
                        "target_public_at": target_dt.isoformat(),
                        "peak_hour_local": target_h or 0,
                        "peak_source": "planning",
                        "niche": "planning",
                        "jitter_applied": 0,
                        "warmup_min": warmup,
                    }
                    logger.info("[%s] Using planned public time: %s",
                                self.canal, target_dt.isoformat())
                else:
                    publish_schedule_info = calculate_target_public_time(
                        slug=self.canal,
                        primary_keyword=primary_kw,
                        secondary_keywords=secondary_kws,
                        timezone_str=tz,
                        target_hour=target_h,
                        jitter_min=0,
                        jitter_after=0,
                        warmup_min=warmup,
                        publish_window_spread_min=spread_min,
                        db=self.db,
                        channel_id=channel_id,
                    )

                target_utc = publish_schedule_info["target_public_at"]

                # ── Upload as private with scheduledPublishTime ──
                # YouTube will auto-publish at the target time. No go_public needed.
                upload_privacy = "private"

                # ── Format local time for logging ──
                local_info = ""
                try:
                    import pytz
                    from datetime import datetime as _dt2, timezone as _tz2
                    local_tz = pytz.timezone(tz)
                    target_local = _dt2.fromisoformat(target_utc.replace("Z", "+00:00")).astimezone(local_tz)
                    local_info = f" ({target_local.strftime('%d/%m %H:%M')} {tz})"
                except Exception:
                    pass

                logger.info(
                    "[%s] 📤 SUBIDA PROGRAMADA | público: %s%s | "
                    "peak=%d (src=%s) | warmup=%dmin",
                    self.canal,
                    target_utc[:19], local_info,
                    publish_schedule_info["peak_hour_local"],
                    publish_schedule_info["peak_source"],
                    warmup,
                )
                # ── Audit log ──
                try:
                    from api.services.scheduled_publish_logger import log_publish_event
                    from datetime import datetime as _dt3, timezone as _tz3
                    uploaded_at = _dt3.now(_tz3.utc).strftime("%Y-%m-%d %H:%M:%S")
                    scheduled_for_local = ""
                    try:
                        import pytz as _pytz
                        local_tz2 = _pytz.timezone(tz)
                        target_dt = _dt3.fromisoformat(target_utc.replace("Z", "+00:00"))
                        if target_dt.tzinfo is None:
                            target_dt = target_dt.replace(tzinfo=_tz3.utc)
                        local_dt = target_dt.astimezone(local_tz2)
                        scheduled_for_local = local_dt.strftime("%d/%m %H:%M") + f" {tz}"
                    except Exception:
                        pass
                    video_title = video_data.get("titulo", "?") if video_data else "?"
                    log_publish_event(
                        event="uploaded_scheduled",
                        slug=self.canal,
                        video_title=video_title[:80],
                        yt_video_id="(pending)",
                        db_video_id=self.db_video_id,
                        uploaded_at=uploaded_at,
                        scheduled_for_utc=target_utc,
                        scheduled_for_local=scheduled_for_local,
                        peak_hour=publish_schedule_info["peak_hour_local"],
                        peak_source=publish_schedule_info["peak_source"],
                        warmup_min=warmup,
                    )
                except Exception:
                    pass
            else:
                upload_privacy = self.config.YT_PRIVACY_STATUS

            # Determine title, description, tags — prefer AI metadata over templates
            if metadata:
                title = metadata.get("selected_title", video_data.get("titulo", "Video sin título"))
                description = metadata.get("description", "")
                tags = metadata.get("tags", [])
                logger.info(f"[{self.canal}] Using AI-optimized metadata for upload: "
                           f"title='{title[:60]}', {len(tags)} tags")
            else:
                # Fallback: build from config templates (original behavior)
                import json as _json
                # ── Never upload with an empty title (ago 2026) ──
                # An empty title made slugify_filename("") → "video", so every
                # empty-titled video collided on the same quota reference_id
                # and one of them got a false "quota agotada" breaker trip.
                # Fall back to the script title / first title option.
                title = (
                    video_data.get("titulo")
                    or (script.get("titulo_selected") if script else None)
                    or (script.get("titulo") if script else None)
                    or ((script.get("titulo_options") or [None])[0] if script else None)
                    or "Video sin título"
                )
                
                kw_raw = script.get("keywords") or script.get("keywords_json", "[]")
                if isinstance(kw_raw, str):
                    tags = _json.loads(kw_raw)
                else:
                    tags = kw_raw or []
                
                seo_desc = script.get("descripcion_seo", "") if script else ""
                chapters_raw = script.get("chapters", []) if script else []
                if isinstance(chapters_raw, str):
                    chapters_raw = _json.loads(chapters_raw)
                
                if chapters_raw:
                    chapters_text = "\n".join(
                        f"{ch.get('time', '0:00')} — {ch.get('title', '')}"
                        for ch in chapters_raw
                    )
                else:
                    chapters_text = "0:00 — Introducción\n0:45 — Desarrollo\n3:20 — Conclusión"
                
                from pipeline.utils import safe_format_template
                description = safe_format_template(
                    self.config.DESCRIPTION_TEMPLATE,
                    titulo=title,
                    descripcion_seo=seo_desc,
                    chapters=chapters_text,
                    # canal4's DESCRIPTION_TEMPLATE references {related_videos};
                    # supply it (and tolerate any template placeholder) so an
                    # upload without AI metadata never raises KeyError.
                    related_videos=(
                        "👉 Mira también nuestros documentales más recientes en el canal\n"
                        "👉 Suscríbete para más historias reales cada semana"
                    ),
                )
                logger.info(f"[{self.canal}] Using template metadata for upload (no AI metadata)")

            # ── Saneo final del título (choke point real de subida) ──
            # El worker sube directamente desde el checkpoint, sin pasar por el
            # packaging gate de upload_scheduler: un título con '|'/'[]' o fuera
            # de rango llegaría a YouTube. Se sanea aquí, sólo si es inválido.
            try:
                from api.services.packaging_policy import validate_title
                if not validate_title(title, self.config).valid:
                    from api.services.title_recovery import sanitize_title_for_upload
                    _clean = sanitize_title_for_upload(title, self.config)
                    if not _clean:
                        # Al menos elimina separadores inyectados y trunca.
                        from pipeline.title_engine import apply_caps_policy
                        _clean = apply_caps_policy(title, self.config)
                    if _clean and _clean != title:
                        logger.warning(
                            "[%s] Título saneado antes de subir: '%s' → '%s'",
                            self.canal, title[:60], _clean[:60],
                        )
                        title = _clean
                        if metadata is not None:
                            metadata["selected_title"] = _clean
            except Exception as _title_exc:
                logger.debug("[%s] title sanitize skipped: %s", self.canal, _title_exc)

            # ── F5: garantizar título COMPLETO (sin frases cortadas a medias) ──
            # No basta con sanear separadores: títulos como "...dejar sin cura a
            # toda" llegan truncados. Se finaliza en frontera de palabra y sin
            # conectores colgantes antes de subir.
            try:
                from pipeline.packaging_brief import finalize_title
                _final = finalize_title(
                    title, int(getattr(self.config, "TITLE_MAX_CHARS", 100) or 100)
                )
                if _final and _final != title:
                    logger.warning(
                        "[%s] Título finalizado (completitud): '%s' → '%s'",
                        self.canal, title[:60], _final[:60],
                    )
                    title = _final
                    if metadata is not None:
                        metadata["selected_title"] = _final
            except Exception as _ft_exc:
                logger.debug("[%s] finalize_title skipped: %s", self.canal, _ft_exc)

            # ── Thumbnail: resolver desde la DB si el checkpoint no lo trae ──
            # Un upload_only reencolado puede tener un checkpoint sin
            # `thumbnail_path`; el fichero sí existe en la DB. Sin esto, el
            # preflight editorial de canal4 (require_thumbnail) bloquea la subida
            # y crea una alerta crítica espuria.
            review_thumb = video_data.get("thumbnail_path") or ""
            try:
                from pathlib import Path as _Path
                if not review_thumb or not _Path(review_thumb).is_file():
                    _row = self.db.get_video(self.db_video_id) if self.db_video_id else None
                    _db_thumb = (_row or {}).get("thumbnail_path") or ""
                    if _db_thumb and _Path(_db_thumb).is_file():
                        review_thumb = _db_thumb
                        video_data["thumbnail_path"] = _db_thumb
                        logger.info(
                            "[%s] thumbnail_path resuelto desde DB para el preflight: %s",
                            self.canal, _db_thumb,
                        )
            except Exception as _thumb_exc:
                logger.debug("[%s] thumbnail resolve skipped: %s", self.canal, _thumb_exc)

            # Last safe admission point: validate only this new upload. The
            # channel profile owns the rules and failures are visible to the
            # operator; no existing video is changed.
            try:
                from api.services.editorial_reviews import validate_new_video
                verdict = validate_new_video(
                    self.canal, (script or {}).get("tema", ""), title,
                    review_thumb,
                )
                if not verdict["allowed"]:
                    from api.services.lifecycle_monitor import emit_alert
                    emit_alert(
                        self.db, entity_type="video", entity_id=self.db_video_id,
                        channel_id=self._get_channel_id(), alert_type="editorial_preflight_blocked",
                        severity="critical", title="Subida bloqueada por revisión editorial",
                        message="; ".join(verdict["reasons"]), metadata=verdict,
                    )
                    logger.error("[%s] Editorial preflight blocked upload: %s", self.canal, verdict["reasons"])
                    return None
            except Exception as validation_exc:
                logger.warning("Editorial preflight unavailable; upload continues: %s", validation_exc)

            # ── SEO filename slug from final title ─────────────────
            # YouTube uses the uploaded file name as a ranking signal.
            # We construct a keyword-rich slug so the temp copy sent to
            # YouTube carries the video title in its filename.
            from pipeline.utils import slugify_filename
            filename_slug = slugify_filename(title)
            logger.info("[%s] SEO filename slug: '%s' (from '%s')", self.canal, filename_slug, title[:60])

            # Upload — API mode: suppress uploader's own _log_to_db (single video record)
            _saved_uploader_db = self._uploader.db

            if self.db_video_id is not None:
                self._uploader.db = None

            self._emit_progress(88, "upload", "Subiendo video a YouTube...")
            
            # ── Granular upload progress (per chunk) ───────────────
            # The uploader reports pct (0-100) + bytes per chunk. Map into the
            # 88→100 slot of the phase and attach bytes so the frontend can
            # render real MB, speed and ETA.
            def _upload_pct_cb(pct: int):
                self._emit_progress(
                    min(99, 88 + int(pct * 0.12)), "upload",
                    f"Subiendo... {pct}%",
                )

            def _upload_detail_cb(info: dict):
                pct = info.get("pct") or 0
                self._emit_progress(
                    min(99, 88 + int(pct * 0.12)), "upload",
                    f"Subiendo... {pct}%",
                    current=info.get("bytes_done"),
                    total=info.get("bytes_total"),
                    sub_phase="chunk",
                )

            # ── Heartbeat callback for upload phase ──────────────
            # Prevents false orphan detection during slow uploads by
            # pulsing the job's last_heartbeat_at between chunks.
            upload_heartbeat = None
            if job_id is not None:
                def _pulse():
                    try:
                        self.db.update_heartbeat(job_id)
                    except Exception:
                        pass
                upload_heartbeat = _pulse
            
            # ── Build publish_at for scheduled publishing ──
            upload_publish_at = None
            if publish_mode == "scheduled" and publish_schedule_info:
                upload_publish_at = publish_schedule_info["target_public_at"]

            result = self.uploader.upload(
                video_path=Path(video_data["video_path"]),
                title=title,
                description=description,
                tags=tags,
                thumbnail_path=Path(video_data["thumbnail_path"]),
                category_id=metadata.get("category_id", self.config.YT_CATEGORY_ID) if metadata else self.config.YT_CATEGORY_ID,
                privacy=upload_privacy,
                heartbeat_callback=upload_heartbeat,
                progress_callback=_upload_pct_cb,
                progress_callback_detail=_upload_detail_cb,
                suggested_video_filename=filename_slug,
                suggested_thumb_filename=filename_slug,
                publish_at=upload_publish_at,
                # ── Stable quota reference (ago 2026) ──
                # Prefer the DB video id so two videos never share the same
                # reservation reference even if they map to the same renamed
                # temp file (empty-title "video.mp4" collision → false quota).
                quota_reference_id=(
                    f"upload:{self.canal}:db:{self.db_video_id}"
                    if self.db_video_id is not None else None
                ),
                manual_override=force_immediate,
            )

            video_id = result.get("video_id")
            url = result.get("url", "")
            # Custom-thumbnail truth (oct 2026): True/False/None. Expose it so
            # the worker/generation layer can persist the real value instead of
            # the old optimistic thumbnail_verified=1.
            thumb_applied = result.get("thumbnail_applied")
            self.last_thumbnail_applied = thumb_applied

            # ── Determine upload status based on publish mode ──
            if publish_mode == "scheduled":
                upload_status = "uploaded_private"
            else:
                upload_status = "uploaded"

            if video_id:
                channel_id = self._get_channel_id()
                
                import json as _json2
                tags_json_str = _json2.dumps(tags, ensure_ascii=False) if tags else None
                titles_json_str = None
                if metadata and metadata.get("titles"):
                    titles_json_str = _json2.dumps(metadata["titles"], ensure_ascii=False)
                
                db_video_id = None  # always defined, used below for stats + lifecycle
                if self.db_video_id is not None:
                    # API mode: update the pre-created record (don't insert a new one)
                    update_kwargs = dict(
                        titulo_final=title,
                        description=description,
                        tags_json=tags_json_str,
                        title_options=titles_json_str,
                        privacy_status=upload_privacy,
                        channel_id=channel_id,
                        publish_mode=publish_mode,
                    )
                    if publish_schedule_info:
                        update_kwargs["target_public_at"] = publish_schedule_info["target_public_at"]
                        update_kwargs["peak_source"] = publish_schedule_info["peak_source"]
                    elif force_immediate:
                        # Manual public upload: clear any stale scheduled target.
                        update_kwargs["target_public_at"] = None
                        update_kwargs["peak_source"] = None
                    # Persist the real thumbnail outcome only when known
                    # (None = undetermined → leave column for the verifier).
                    if thumb_applied is not None:
                        update_kwargs["thumbnail_verified"] = int(bool(thumb_applied))
                    self.db.update_video(self.db_video_id, **update_kwargs)
                    # Note: mark_video_uploaded is called by the API layer (generation_service)
                    # to ensure the tracked record gets yt_video_id/yt_url
                    db_video_id = self.db_video_id  # for stats + lifecycle below
                else:
                    # CLI standalone mode: insert + mark
                    db_video_id = self.db.insert_video(
                        script_id=script.get("id") if script else None,
                        canal=self.canal,
                        video_path=video_data["video_path"],
                        thumbnail_path=video_data["thumbnail_path"],
                        audio_path=video_data.get("audio_path", ""),
                        titulo_final=title,
                        privacy_status=upload_privacy,
                        channel_id=channel_id,
                        description=description,
                        tags_json=tags_json_str,
                        title_options=titles_json_str,
                    )
                    if db_video_id:
                        self.db.mark_video_uploaded(
                            db_video_id, video_id, url, status=upload_status,
                            thumbnail_verified=(0 if thumb_applied is None else int(bool(thumb_applied))),
                        )
                        # ── Store scheduled publishing info ──
                        if publish_schedule_info:
                            self.db.update_video(
                                db_video_id,
                                publish_mode=publish_mode,
                                target_public_at=publish_schedule_info["target_public_at"],
                                peak_source=publish_schedule_info["peak_source"],
                            )

                        # Opt-in channel review checkpoints. Scheduling is
                        # attached to this new upload only; no historical video
                        # is backfilled or modified.
                        try:
                            from api.services.editorial_reviews import schedule_video_reviews
                            schedule_video_reviews(self.db, db_video_id)
                        except Exception as review_exc:
                            logger.warning("Editorial review scheduling skipped: %s", review_exc)

            duration_ms = int((time.time() - start) * 1000)
            self._timing["phases"]["upload"] = duration_ms
            self.db.log_pipeline(self.canal, "upload", "success",
                                  f"YouTube ID: {video_id}",
                                  content_id=script.get("id") if script else None,
                                  duration_ms=duration_ms)

            # ── Post-upload: schedule processing health checks ──
            # Monitors YouTube's processingStatus at 5min, 30min, 2h to detect
            # encoding failures that happen after the upload verification succeeds.
            try:
                db_vid = db_video_id or self.db_video_id
                if db_vid:
                    from api.services.upload_health_checker import schedule_checks
                    schedule_checks(db_vid, video_id, self.canal, self.db)
                    logger.info(f"[{self.canal}] Health checks scheduled for video #{db_vid}")
            except Exception as hc_exc:
                logger.warning(f"[{self.canal}] Failed to schedule health checks: {hc_exc}")

            # ── Post-upload: real YouTube stats snapshot ──
            try:
                from pipeline.youtube_stats import YouTubeStatsFetcher
                fetcher = YouTubeStatsFetcher(self.canal)
                if fetcher.authenticate():
                    real_stats = fetcher.get_video_stats(video_id)
                    if real_stats and not real_stats.get("is_mock"):
                        self.db.insert_video_stats(
                            video_id=db_video_id or self.db_video_id,
                            yt_video_id=video_id,
                            stats=real_stats,
                        )
                        logger.info(f"[{self.canal}] Real stats collected for video {video_id}: {real_stats.get('viewCount', '?')} views, {real_stats.get('likeCount', '?')} likes")
                    else:
                        # Fallback: baseline si la API no devuelve datos reales
                        self.db.insert_video_stats(
                            video_id=db_video_id or self.db_video_id,
                            yt_video_id=video_id,
                            stats={"viewCount": 0, "likeCount": 0, "commentCount": 0},
                        )
                        logger.info(f"[{self.canal}] Baseline stats saved for video {video_id} (API returned mock/no data)")
                else:
                    # Auth failed: store baseline
                    self.db.insert_video_stats(
                        video_id=db_video_id or self.db_video_id,
                        yt_video_id=video_id,
                        stats={"viewCount": 0, "likeCount": 0, "commentCount": 0},
                    )
                    logger.warning(f"[{self.canal}] Auth failed for stats fetch, saved baseline for video {video_id}")
            except Exception as stats_exc:
                logger.warning(f"[{self.canal}] Failed to collect post-upload stats: {stats_exc}")
                # Fallback: baseline
                try:
                    self.db.insert_video_stats(
                        video_id=db_video_id or self.db_video_id,
                        yt_video_id=video_id,
                        stats={"viewCount": 0, "likeCount": 0, "commentCount": 0},
                    )
                except Exception:
                    pass

            # ── Post-upload: schedule lifecycle promotion actions ──
            # NOTE: In scheduled mode with publishAt, YouTube auto-publishes; 
            # no go_public lifecycle action is needed.
            channel_id_for_lifecycle = None  # init outside try — also used by playlist code below
            if not skip_lifecycle_scheduling:
                try:
                    from pipeline.video_lifecycle import VideoLifecycleManager
                    lifecycle = VideoLifecycleManager(self.canal)
                    script_text = script.get("guion", "") if script else ""
                    db_vid_for_lifecycle = db_video_id or self.db_video_id
                    channel_id_for_lifecycle = self._get_channel_id()
                    
                    if publish_mode == "scheduled" and publish_schedule_info:
                        # Scheduled mode via publishAt: schedule comments/social/CTR
                        # relative to target_public_at. No go_public needed.
                        lifecycle.on_video_uploaded_scheduled(
                            db_video_id=db_vid_for_lifecycle,
                            yt_video_id=video_id,
                            channel_id=channel_id_for_lifecycle,
                            script_text=script_text,
                            target_public_at=publish_schedule_info["target_public_at"],
                        )
                        logger.info(f"[{self.canal}] Scheduled lifecycle actions for video {video_id} "
                                   f"(YouTube auto-publish at: {publish_schedule_info['target_public_at']})")
                    else:
                        # Immediate mode: standard lifecycle from upload time
                        lifecycle.on_video_published(
                            db_video_id=db_vid_for_lifecycle,
                            yt_video_id=video_id,
                            channel_id=channel_id_for_lifecycle,
                            script_text=script_text,
                        )
                        logger.info(f"[{self.canal}] Lifecycle actions scheduled for video {video_id}")
                except Exception as lifecycle_exc:
                    logger.warning(f"[{self.canal}] Lifecycle scheduling failed (non-critical): {lifecycle_exc}")
            else:
                logger.debug("[%s] Lifecycle scheduling skipped (caller handles it)", self.canal)

            # ── Fallback: get channel id if lifecycle block didn't set it ──
            if channel_id_for_lifecycle is None:
                try:
                    channel_id_for_lifecycle = self._get_channel_id()
                except Exception:
                    pass

            # ── Post-upload: add video to the selected playlist ──
            if channel_id_for_lifecycle is None:
                logger.warning("[%s] Skipping playlist assignment — channel_id not available", self.canal)
            else:
                    try:
                        db_vid = db_video_id or self.db_video_id
                        if db_vid:
                            vid_record = self.db.get_video(db_vid)
                            tgt_slug = vid_record.get("target_playlist_slug") if vid_record else None
                            tgt_playlist_db_id = vid_record.get("target_playlist_id") if vid_record else None
                            if tgt_slug and video_id:
                                from pipeline.youtube_playlists import YouTubePlaylistManager
                                pl_mgr = YouTubePlaylistManager(self.canal)
                                pl_mgr.authenticate()
                                result = pl_mgr.add_video_to_playlist_by_slug(
                                    video_id, tgt_slug,
                                    channel_id=channel_id_for_lifecycle
                                )
                                if result.get("was_already_present"):
                                    logger.info("[%s] Video %s already in playlist '%s'",
                                               self.canal, video_id, tgt_slug)
                                elif result.get("yt_playlist_item_id"):
                                    logger.info("[%s] Added video %s to playlist '%s' (item: %s)",
                                               self.canal, video_id, tgt_slug,
                                               result["yt_playlist_item_id"])
                                    # ── Record assignment in DB immediately ──
                                    if tgt_playlist_db_id:
                                        self.db.add_video_to_playlist_db(
                                            db_vid, tgt_playlist_db_id,
                                            yt_playlist_item_id=result["yt_playlist_item_id"],
                                        )
                                        logger.info("[%s] ✅ DB recorded: video %d → playlist %d (slug='%s')",
                                                   self.canal, db_vid, tgt_playlist_db_id, tgt_slug)
                                    else:
                                        # Lookup playlist DB id from slug
                                        from database.db_extended import ExtendedDatabase
                                        ext_db2 = ExtendedDatabase()
                                        pl_cached = ext_db2.get_playlist_by_slug(channel_id_for_lifecycle, tgt_slug)
                                        if pl_cached:
                                            self.db.add_video_to_playlist_db(
                                                db_vid, pl_cached["id"],
                                                yt_playlist_item_id=result["yt_playlist_item_id"],
                                            )
                                            logger.info("[%s] ✅ DB recorded (slug lookup): video %d → playlist '%s'",
                                                       self.canal, db_vid, tgt_slug)
                                else:
                                    logger.warning("[%s] Could not add video %s to playlist '%s': %s",
                                                 self.canal, video_id, tgt_slug, result.get("error", "unknown"))
                    except Exception as pl_exc:
                        logger.warning("[%s] Playlist assignment failed (non-critical): %s",
                                     self.canal, pl_exc)

            return video_id

        except QuotaExhaustedError:
            # ── Quota exhaustion: record exhaustion timestamp; generation continues ──
            logger.error(f"[{self.canal}] Quota agotada — subidas pausadas (generación sigue activa)")
            try:
                from database.db_extended import ExtendedDatabase
                _qdb = ExtendedDatabase()
                _qdb.set_quota_exhausted(channel_slug=self.canal)
            except Exception:
                pass
            try:
                from api.services.lifecycle_monitor import create_alert
                from database.db_extended import ExtendedDatabase as _E
                _adb = _E()
                create_alert(_adb,
                             entity_type='system', entity_id=None, channel_id=None,
                             alert_type='quota_exhausted', severity='critical',
                             title='YouTube API quota agotada',
                             message=f'Cuota agotada durante subida del canal {self.canal}. '
                                     'Subidas pausadas. Generación sigue activa. '
                                     'Recuperación automática al reset de medianoche (PT).',
                             metadata={'channel': self.canal})
            except Exception:
                pass
            return None

        except UploadAdmissionDeniedError as exc:
            # ── Local admission denial (reference collision, budget, unknown
            # project...). NOT YouTube quota: retryable, but must NOT trip the
            # per-project quota breaker nor create a "quota agotada" alert. ──
            self._upload_admission_denied = True
            logger.warning(
                "[%s] Upload admission denied locally (retryable, no quota impact): %s",
                self.canal, exc,
            )
            _safe_log_error(self.db, self.canal, "upload", f"admission_denied: {exc}")
            return None

        except Exception as e:
            logger.error(f"[{self.canal}] Upload failed: {e}")
            self._upload_error = str(e)
            _safe_log_error(self.db, self.canal, "upload", str(e))
            return None
        finally:
            # Restore uploader.db (was set to None in API mode to suppress duplicate DB records)
            if hasattr(self, '_uploader') and self._uploader is not None:
                self._uploader.db = _saved_uploader_db

    # ── Full pipeline ──────────────────────────────────────────

    def run_full_pipeline(self, skip_upload: bool = False, job_id: int = None) -> bool:
        """Execute the complete pipeline for one video. Returns True on success.
        
        job_id: Optional generation_jobs.id for heartbeat emission during long phases.
        """
        logger.info(f"{'='*60}")
        logger.info(f"[{self.canal}] STARTING FULL PIPELINE (mode: {self.source_mode})")
        if self.source_mode == "viral" and self.viral_candidate_id:
            logger.info(f"[{self.canal}] Viral candidate ID: {self.viral_candidate_id}")
        logger.info(f"{'='*60}")

        # Reset per-run state
        self._theme_context = None

        # ── Disk cleanup before pipeline (lock-aware: never delete files owned by active jobs) ──
        import time as _time
        try:
            locked_paths = self.db.get_locked_file_paths()
        except Exception:
            locked_paths = set()
        try:
            error_paths = self.db.get_error_video_media_paths(max_age_hours=48)
        except Exception:
            error_paths = set()
        preserved_paths = locked_paths | error_paths
        _cleanup_dirs = [
            Path("output/video_clips"),
            Path("output/temp"),
        ]
        for _d in _cleanup_dirs:
            if _d.exists():
                _deleted = 0
                for _f in _d.iterdir():
                    if not _f.is_file():
                        continue
                    _rel = str(_f)
                    # Never delete files locked by another running/queued job,
                    # nor clips referenced by a recent error-state video awaiting reassembly.
                    if _rel in preserved_paths:
                        continue
                    try:
                        _f.unlink()
                        _deleted += 1
                    except OSError:
                        pass
                logger.info("[%s] Cleaned %d stale files from %s (%d locked+error files preserved)",
                            self.canal, _deleted, _d, len(preserved_paths))

        # ── Playlist selection: pick a random playlist BEFORE scraping ──
        target_playlist = getattr(self, '_target_playlist', None)
        target_playlist_kw = getattr(self, '_target_playlist_kw', [])
        if target_playlist is None:
            try:
                from database.db_extended import ExtendedDatabase
                ext_db = ExtendedDatabase()
                channel_id = self._get_channel_id()
                playlists = ext_db.get_channel_youtube_playlists(channel_id) if channel_id else []
                if playlists:
                    target_playlist = random.choice(playlists)
                    # Load full playlist config for keywords
                    config_json = {}
                    ch = ext_db.get_channel(channel_id)
                    if ch:
                        cj = ch.get("config_json", "{}")
                        if isinstance(cj, str):
                            import json; config_json = json.loads(cj) if cj else {}
                        else:
                            config_json = cj or {}
                    generated = config_json.get("PLAYLISTS_GENERATED", [])
                    for pl_cfg in generated:
                        if pl_cfg.get("slug") == target_playlist.get("slug"):
                            target_playlist_kw = pl_cfg.get("keywords_en", [])
                            break
                    # Store on video record
                    if self.db_video_id is not None:
                        self.db.update_video(self.db_video_id,
                                             target_playlist_id=target_playlist["id"],
                                             target_playlist_slug=target_playlist["slug"])
                    logger.info("[%s] 🎯 Target playlist: '%s' (slug=%s, %d keywords)",
                               self.canal, target_playlist.get("name"),
                               target_playlist.get("slug"), len(target_playlist_kw))
                else:
                    logger.warning("[%s] No playlists in DB — playlist selection skipped", self.canal)
            except Exception as e:
                logger.warning("[%s] Playlist selection failed (non-critical): %s", self.canal, e)
        else:
            logger.info("[%s] 🎯 Using pre-selected playlist: '%s' (slug=%s, %d keywords)",
                       self.canal, target_playlist.get("name"),
                       target_playlist.get("slug"), len(target_playlist_kw))

        # Phase 0: Scrape fresh content for this video
        logger.info(f"[{self.canal}] Phase 0/6: Scraping fresh content...")

        # ── Viral mode: use selected playlist keywords for queries ──
        if self.source_mode == "viral" and getattr(self.config, "VIRAL_ENABLED", False):
            try:
                from pipeline.viral_query_builder import build_viral_queries

                if target_playlist:
                    pl_name = target_playlist.get("name", "")
                    pl_keywords = target_playlist_kw
                    logger.info("[%s] Viral query builder — playlist='%s' (pre-selected)",
                               self.canal, pl_name)

                    queries = build_viral_queries(
                        channel_slug=self.canal,
                        channel_name=getattr(self.config, "CANAL_DISPLAY_NAME", self.canal),
                        channel_theme=getattr(self.config, "CANAL_TAGLINE", ""),
                        playlist_name=pl_name,
                        playlist_description="",
                        canal_keywords_eng=getattr(self.config, "NICHE_KEYWORDS_ENG", []),
                        playlist_keywords=pl_keywords,
                        db=self.db,
                        config=self.config,
                    )

                    # Inject queries into the youtube_viral scraper
                    if queries and "youtube_viral" in self.scraper:
                        self.scraper["youtube_viral"]._suggested_queries = queries
                        logger.info("[%s] Injected %d playlist-driven queries into viral scraper",
                                    self.canal, len(queries))
                    else:
                        logger.warning("[%s] Query builder returned no queries — scraper will use defaults", self.canal)
                else:
                    logger.info("[%s] No playlist found — viral scraper will use default keywords", self.canal)
            except Exception as e:
                logger.warning("[%s] Viral query builder failed (non-fatal): %s — using default keywords", self.canal, e)

        self.phase_scrape()

        # Phase 1: Generate script from best scraped item
        logger.info(f"[{self.canal}] Phase 1/6: Generating script...")
        script = self.phase_generate_script()
        if not script:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: No script generated from scraped content")
            return False
        logger.info(f"[{self.canal}] Script ready (ID: {script.get('id')})")

        # Phase 1.5: Pre-validation (early gate — saves compute if script is broken)
        logger.info(f"[{self.canal}] Phase 1.5/6: Pre-validating script quality...")
        try:
            self.phase_pre_validate(script)
        except RuntimeError as ve:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: Pre-validation failed: {ve}")
            return False

        # Phase 2: TTS
        logger.info(f"[{self.canal}] Phase 2/6: Generating TTS audio...")
        audio_data = self.phase_tts(script, job_id=job_id)
        if not audio_data:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: TTS failed")
            return False
        logger.info(f"[{self.canal}] TTS audio: {audio_data['audio_path']}")

        # Phase 3: Media (video + image hybrid)
        logger.info(f"[{self.canal}] Phase 3/6: Fetching media assets (video + image)...")
        media_assets = self.phase_media(script, audio_data, job_id=job_id)
        if not media_assets:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: Media fetch failed")
            return False
        n_video = sum(1 for a in media_assets if a.get("type") == "video")
        n_image = sum(1 for a in media_assets if a.get("type") == "image")
        logger.info(f"[{self.canal}] Media ready ({len(media_assets)} assets: {n_video} video, {n_image} image)")

        # Phase 4: Video assembly
        logger.info(f"[{self.canal}] Phase 4/6: Assembling video...")
        video_data = self.phase_video(script, audio_data, media_assets, job_id=job_id)
        if not video_data:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: Video assembly failed")
            return False
        logger.info(f"[{self.canal}] Video: {video_data['video_path']}")

        # Phase 5: SEO metadata + enhanced thumbnail
        logger.info(f"[{self.canal}] Phase 5/6: Generating SEO metadata & optimized thumbnail...")
        metadata = self.phase_metadata(script, video_data)
        if metadata:
            logger.info(
                f"[{self.canal}] Metadata ready: '{metadata['selected_title'][:60]}' "
                f"({len(metadata['titles'])} titles, {len(metadata['tags'])} tags)"
            )

        # Phase 5.5: Post-validation (quality gate — never discards)
        logger.info(f"[{self.canal}] Phase 5.5/6: Post-validating video & metadata quality...")
        try:
            val_result = self.phase_post_validate(video_data, metadata, script)
            # Auto-fixes may have updated metadata in-place — log them
            if val_result.auto_fixes_applied:
                logger.info(
                    f"[{self.canal}] Auto-fixes applied: {', '.join(val_result.auto_fixes_applied)}"
                )
            if val_result.warnings:
                logger.warning(
                    f"[{self.canal}] Post-validate warnings (%d): see log above",
                    len(val_result.warnings),
                )
        except RuntimeError as ve:
            logger.error(f"[{self.canal}] PIPELINE ABORTED: Post-validation failed: {ve}")
            # Save video record with validation_failed status before returning
            vid_db = video_data.get("video_id")
            if vid_db:
                try:
                    self.db.update_video(
                        vid_db,
                        status="validation_failed",
                        progress_phase="post_validate",
                    )
                except Exception:
                    pass
            return False

        # Phase 6: Upload (optional)
        if not skip_upload:
            logger.info(f"[{self.canal}] Phase 6/6: Uploading to YouTube with optimized metadata...")
            video_id = self.phase_upload(script, video_data, metadata)
            if video_id:
                logger.info(f"[{self.canal}] PIPELINE COMPLETE: https://youtube.com/watch?v={video_id}")
            else:
                logger.warning(f"[{self.canal}] Pipeline complete but upload failed — video saved locally")
        else:
            logger.info(f"[{self.canal}] Upload skipped (--skip-upload)")
            # Save video record to DB so dashboard / web copy can find it
            import json as _json3
            
            title = metadata["selected_title"] if metadata else video_data.get("titulo", "Sin título")
            description = metadata.get("description", "") if metadata else ""
            tags_json_str = _json3.dumps(metadata.get("tags", []), ensure_ascii=False) if metadata else None
            titles_json_str = _json3.dumps(metadata.get("titles", []), ensure_ascii=False) if metadata else None
            channel_id = self._get_channel_id()

            # Reuse the video record created by phase_video (avoid duplicate insert)
            db_vid = video_data.get("video_id")
            if db_vid is not None:
                self.db.update_video(
                    db_vid,
                    titulo_final=title,
                    description=description,
                    tags_json=tags_json_str,
                    title_options=titles_json_str,
                    privacy_status="public",
                    channel_id=channel_id,
                )
            else:
                self.db.insert_video(
                    script_id=script.get("id"),
                    canal=self.canal,
                    video_path=video_data["video_path"],
                    thumbnail_path=video_data.get("thumbnail_path", ""),
                    audio_path=audio_data.get("audio_path", ""),
                    titulo_final=title,
                    privacy_status="public",
                    channel_id=channel_id,
                    description=description,
                    tags_json=tags_json_str,
                    title_options=titles_json_str,
                )
            logger.info(f"[{self.canal}] PIPELINE COMPLETE: Video saved to {video_data['video_path']}")

        # Mark script as used
        self.db.mark_script_used(script.get("id"))

        return True

    # ── Scheduling ─────────────────────────────────────────────

    def get_videos_per_day(self) -> int:
        """Determine how many videos to produce today based on pipeline age."""
        if PIPELINE_START_DATE:
            start_date = datetime.fromisoformat(PIPELINE_START_DATE).replace(tzinfo=timezone.utc)
        else:
            # Assume started today
            start_date = datetime.now(timezone.utc)

        days_running = (datetime.now(timezone.utc) - start_date).days

        if days_running < 7:
            return WEEK1_VIDEOS_PER_DAY
        elif days_running < 14:
            return WEEK2_VIDEOS_PER_DAY
        else:
            return WEEK3_VIDEOS_PER_DAY

    def scheduled_run(self):
        """Entry point for APScheduler — run one video pipeline iteration."""
        try:
            count_today = self.db.get_videos_today(self.canal)
            max_today = self.get_videos_per_day()

            if count_today >= max_today:
                logger.info(f"[{self.canal}] Daily quota reached ({count_today}/{max_today}). Skipping.")
                return

            self.run_full_pipeline(skip_upload=False)
        except Exception as e:
            logger.exception(f"[{self.canal}] Scheduled run crashed: {e}")
            _safe_log_error(self.db, self.canal, "orchestrator", str(e))

    def start_scheduler(self):
        """Start APScheduler for continuous operation."""
        videos_per_day = self.get_videos_per_day()

        if videos_per_day <= 0:
            logger.info(f"[{self.canal}] videos_per_day=0 — nothing scheduled")
            return

        # Space out videos evenly across the day
        interval_hours = 24 / videos_per_day
        interval_seconds = int(interval_hours * 3600)

        scheduler = BackgroundScheduler()
        scheduler.add_job(
            self.scheduled_run,
            IntervalTrigger(seconds=interval_seconds),
            id=f"{self.canal}_pipeline",
            name=f"{self.canal} video pipeline",
            replace_existing=True,
        )

        # Also schedule scraping every 6 hours
        scheduler.add_job(
            self.phase_scrape,
            IntervalTrigger(hours=6),
            id=f"{self.canal}_scrape",
            name=f"{self.canal} scrape",
            replace_existing=True,
        )

        scheduler.start()
        logger.info(f"[{self.canal}] Scheduler started: {videos_per_day} video(s)/day "
                     f"(every {interval_hours:.1f}h) + scrape every 6h")

        return scheduler


def setup_logging():
    """Configure logging for the orchestrator."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
        format=LOG_FORMAT,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOGS_DIR / "autotube.log", encoding="utf-8"),
        ],
    )
    # Reduce noise from third-party libraries
    for lib in ["urllib3", "googleapiclient", "google.auth", "apscheduler", "PIL"]:
        logging.getLogger(lib).setLevel(logging.WARNING)
    # Structured, correlated observability (JSONL). Fail-open: never blocks.
    try:
        from pipeline.observability import setup_obs_logging
        setup_obs_logging()
    except Exception:
        pass


def run_single(canal: str, skip_upload: bool = False):
    """Run a single pipeline execution for one channel."""
    setup_logging()
    orch = PipelineOrchestrator(canal=canal)
    success = orch.run_full_pipeline(skip_upload=skip_upload)
    return 0 if success else 1


def run_scheduled(canal: str):
    """Run the pipeline in scheduled mode (continuous)."""
    setup_logging()
    orch = PipelineOrchestrator(canal=canal)

    logger.info(f"[{canal}] Starting scheduled mode. Press Ctrl+C to stop.")
    logger.info(f"[{canal}] Videos per day: {orch.get_videos_per_day()}")
    logger.info(f"[{canal}] Unused content: {orch.db.get_unused_count(canal)}")

    scheduler = orch.start_scheduler()

    try:
        # Keep the main thread alive
        import signal
        stop_event = signal.Event()
        signal.signal(signal.SIGINT, lambda s, f: stop_event.set())
        signal.signal(signal.SIGTERM, lambda s, f: stop_event.set())
        stop_event.wait()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        if scheduler:
            scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped.")

    return 0


def make_orchestrator(*args, **kwargs):
    """Crea el orquestador adecuado según los flags de distribución.

    Devuelve ``DistributedOrchestrator`` (render v2 + concat repartidos en la
    flota) cuando ``AUTOTUBE_DIST_RENDER_V2`` o ``AUTOTUBE_DIST_CONCAT`` están
    activos; si no —o ante cualquier problema de import— devuelve el clásico
    (local). Fail-open: nunca rompe la creación por el hecho de distribuir.
    """
    import os as _os

    def _on(name: str) -> bool:
        return str(_os.environ.get(name, "")).strip().lower() in ("1", "true", "yes", "on")

    if _on("AUTOTUBE_DIST_RENDER_V2") or _on("AUTOTUBE_DIST_CONCAT") or _on("AUTOTUBE_DIST_IMAGES"):
        try:
            from pipeline_dist.orchestrator_dist import DistributedOrchestrator
            return DistributedOrchestrator(*args, **kwargs)
        except Exception:
            logger.exception("No se pudo instanciar DistributedOrchestrator — uso local")
    return PipelineOrchestrator(*args, **kwargs)
