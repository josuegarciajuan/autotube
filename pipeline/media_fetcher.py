"""Hybrid media fetcher: multi-provider video with fallback chain to images.

Replaces the old Pexels-only video fetching with a provider chain
(Pexels → Pixabay → Mixkit → YouTube CC). Fetches ONE media asset per
block, preferring video where configured, falling back through a chain
of image providers (Unsplash, Pexels Photos).

v2 (Jun 2026): fetches per enforceable scene (not raw LLM block), with a
ratio governor that targets a configurable video/image mix, image-URL
deduplication, and Pollo AI as an absolute last resort.
"""

import hashlib
import logging
import os
import random
import re
import time
from pathlib import Path

import requests

from config import settings
from pipeline.image_fetcher import UnsplashProvider, PexelsProvider, PixabayImageProvider
from pipeline.providers.pexels import PexelsVideoProvider
from pipeline.providers.pixabay import PixabayVideoProvider
from pipeline.providers.mixkit import MixkitVideoProvider
from pipeline.providers.coverr import CoverrVideoProvider
from pipeline.providers.youtube_cc import YouTubeCCProvider
from pipeline.providers.base import VideoAsset
from pipeline.providers.pollinations_provider import PollinationsProvider
from pipeline.providers.local_sd_provider import LocalSDProvider
from pipeline.providers.stable_horde_provider import StableHordeProvider
from pipeline.visual_coherence import VisualCoherenceEngine

logger = logging.getLogger(__name__)

# P03.2 — sentinel to distinguish "no P01.2 snapshot attribute" (unit/legacy
# callers built with ``object.__new__``) from an explicit ``None`` (flag OFF).
_VISUAL_SNAPSHOT_UNSET = object()


def _ram_cap_should_abort(video_ok: int, max_absolute_videos: int,
                          was_video_priority: bool) -> bool:
    """Whether to abort the job (retryable) at the RAM safety cap.

    Opt-in via ``MEDIA_RAM_CAP_ABORT=true``. Default behavior (False) keeps the
    historical graceful degradation to image-only for remaining scenes. When
    enabled, abort as soon as a video-priority scene would exceed the cap so
    the job requeues instead of silently degrading (and potentially continuing
    under memory pressure).
    """
    if not was_video_priority or video_ok < max_absolute_videos:
        return False
    return os.environ.get("MEDIA_RAM_CAP_ABORT", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )

# ── Pollinations circuit breaker (oct 2026) ───────────────────────────────
# The free Pollinations endpoint is frequently walled with HTTP 402 (Payment
# Required). Retrying it for every AI scene floods logs/alerts and wastes the
# attempt budget. After the first 402 in a process, skip Pollinations for a
# cooldown, then probe once more so the fast path returns automatically when the
# service recovers.
_POLLINATIONS_BREAK_UNTIL = 0.0


def _pollinations_circuit_open() -> bool:
    if time.monotonic() < _POLLINATIONS_BREAK_UNTIL:
        return True
    # El provider mantiene su propio disyuntor compartido (se abre al detectar
    # el 402 dentro de ``generate()``, donde se traga la excepción). Respetarlo
    # aquí evita construir peticiones condenadas escena tras escena.
    try:
        from pipeline.providers.pollinations_provider import wall_active
        return wall_active()
    except Exception:  # noqa: BLE001
        return False


def _trip_pollinations_breaker(cooldown_sec: float) -> None:
    global _POLLINATIONS_BREAK_UNTIL
    _POLLINATIONS_BREAK_UNTIL = time.monotonic() + max(float(cooldown_sec or 0), 1.0)


def _is_payment_required(exc: BaseException) -> bool:
    msg = str(exc)
    return "402" in msg or "Payment Required" in msg

# New output dir for video clips
VIDEO_CLIPS_DIR = settings.OUTPUT_DIR / "video_clips"
VIDEO_CLIPS_DIR.mkdir(parents=True, exist_ok=True)

# ── Provider class registry ───────────────────────────────────────
_PROVIDER_CLASSES: dict[str, type] = {
    "pexels": PexelsVideoProvider,
    "pixabay": PixabayVideoProvider,
    "mixkit": MixkitVideoProvider,
    "coverr": CoverrVideoProvider,
    "youtube_cc": YouTubeCCProvider,
}

# Providers that work without an API key
_NO_KEY_PROVIDERS: set[str] = {"mixkit", "coverr", "youtube_cc"}


def _prioritize_stock_before_ai(tiers: list[str]) -> list[str]:
    """Move ``stock_image`` before ``ai_image`` (P04.2 long-form order)."""
    tiers = list(tiers)
    if "ai_image" not in tiers or "stock_image" not in tiers:
        return tiers
    if tiers.index("stock_image") < tiers.index("ai_image"):
        return tiers
    rest = [t for t in tiers if t != "stock_image"]
    rest.insert(rest.index("ai_image"), "stock_image")
    return rest


class MediaFetcher:
    """Orchestrates hybrid media fetching with multi-provider fallback chain.

    Video chain (when MEDIA_STRATEGY["prefer_video"] is True):
      1. Pexels Videos API → download .mp4
      2. Pixabay Videos API → download .mp4
      3. Mixkit (web scrape) → download .mp4
      4. YouTube Creative Commons (yt-dlp) → download .mp4

    Image fallback chain (when video fails or media_tipo is "imagen"):
      1. Pixabay Photos API → download .jpg
      2. Unsplash Photos API → download .jpg
      3. Retry with simplified query (first 3 keywords only)
      4. Pollo AI image generation (rescue only when stock exhausted)
      5. Type-specific pre-baked fallback query
      6. Generic fallback query
      7. Return placeholder info

    Only ONE asset is downloaded per block — no waste.
    """

    # Pre-baked fallback queries by block type (guaranteed to find results)
    _FALLBACK_BY_TYPE: dict[str, str] = {
        "hook": "dark dramatic mystery atmosphere cinematic",
        "desarrollo": "empty institutional building documentary style",
        "climax": "dark shadow tension dramatic lighting",
        "reflexion": "contemplative silence empty space window light",
        "cierre": "light hope dawn breaking darkness",
    }

    def __init__(self, config=None) -> None:
        if config is None:
            from config.config_bridge import get_channel_config
            if not settings.ACTIVE_CHANNELS:
                raise ValueError("No active channel is available for MediaFetcher")
            config = get_channel_config(settings.ACTIVE_CHANNELS[0])
        self._config = config

        # ── MEDIA_STRATEGY: deep-merge channel overrides onto defaults ──
        # Channel configs may define their own MEDIA_STRATEGY dict, which
        # replaces the entire defaults dict (shallow overwrite).  We deep-merge
        # so that new keys added to defaults auto-propagate to all channels
        # without requiring per-channel config updates.
        _channel_strategy = getattr(self._config, "MEDIA_STRATEGY", {}) or {}
        try:
            from config import defaults as _def
            _default_strategy = getattr(_def, "MEDIA_STRATEGY", {}) or {}
        except Exception:
            _default_strategy = {}
        if _default_strategy:
            self._media_strategy = dict(_default_strategy)
            self._media_strategy.update(_channel_strategy)  # channel wins per-key
        else:
            self._media_strategy = dict(_channel_strategy)

        # ── P01: semantic retrieval selector (opt-in, legacy by default) ──
        # MEDIA_SELECTOR=legacy|semantic and MEDIA_SELECTOR_SHADOW=true|false.
        # The default stays legacy until external review + benchmark evidence.
        try:
            from pipeline.media_semantics.config import SemanticConfig

            self._semantic_config = SemanticConfig.from_media_strategy(
                self._media_strategy
            )
        except Exception as exc:  # fail-open: legacy must always start
            logger.warning("P01 semantic config unavailable (%s) — using legacy", exc)
            from pipeline.media_semantics.config import SemanticConfig

            self._semantic_config = SemanticConfig(mode="legacy", shadow=False)
        self._semantic_selector = None
        self._pending_selection_decisions: list[dict] = []
        self._attribution_decisions: list = []
        self._last_selection_decision = None
        self._shadow_pools: dict[int, object] = {}

        # ── P04: source expansion / fallback intelligence (opt-in) ──
        # Disabled by default. When enabled, P04 wraps retrieval for each
        # scene with the SourceRouter + archive providers, but never changes
        # legacy/semantic/visual behavior when the flag is off.
        from pipeline.media_semantics.sourcing_pipeline import p04_enabled_from_env

        self._p04_enabled = p04_enabled_from_env()
        self._p04_selector = None
        self._p04_archive_providers: dict = {}
        self._p04_current_scene: dict = {}
        self._p04_current_target_dur: float = 5.0
        if self._p04_enabled:
            logger.info("P04 source router ENABLED (opt-in; MEDIA_SELECTOR unchanged)")

        # ── P04.1: joint video evaluation (opt-in, long-form only) ──
        # Resolved per generation in fetch_for_script, once the P01.2
        # snapshot is known.  ``None``/disabled keeps the legacy video path.
        self._joint_video_config = None
        self._last_joint_video_result = None

        # ── P01.2: long-form visual boundary (explicit opt-in, OFF default) ──
        # The snapshot is supplied by the long-form orchestrator/worker. When
        # absent or disabled, fetch_for_script keeps the exact legacy path.
        self._visual_snapshot = None
        self._visual_contracts: list = []
        self._visual_contract_errors: list[str] = []
        logger.info(
            "Media selector mode=%s shadow=%s threshold=%.2f",
            self._semantic_config.mode,
            self._semantic_config.shadow,
            self._semantic_config.min_relevance_score,
        )

        # P3: Theme context for enriched search queries
        self._theme_context = None

        # Fase 3: the scene list currently being fetched, used to resolve the
        # previous/next narration snippets for each scene context.  Reset per
        # ``fetch_for_script`` call; empty means "no neighbour information".
        self._current_scenes: list[dict] = []
        self._current_scene_idx: int = -1

        # Fase 0 (calidad-coherencia): structured per-scene asset decision log.
        # Observability only; never alters the fetch chain. Default True.
        self._asset_decision_log_enabled = bool(
            getattr(self._config, "ASSET_DECISION_LOG_ENABLED", True)
        )

        # Fase 4b (calidad-coherencia): visual verifier. "off" (default) is an
        # absolute no-op; "observe" records without discarding; "enforce" also
        # discards confirmed-logo / clearly-low-res candidates within budget.
        _verify_mode = getattr(self._config, "VISUAL_VERIFY_MODE", "off")
        try:
            _verify_mode = str(_verify_mode).strip().lower()
        except Exception:
            _verify_mode = "off"
        self._visual_verify_mode = (
            _verify_mode if _verify_mode in ("off", "observe", "enforce") else "off"
        )
        try:
            self._visual_verify_max_candidates = max(
                1, int(getattr(self._config, "VISUAL_VERIFY_MAX_CANDIDATES", 3))
            )
        except (TypeError, ValueError):
            self._visual_verify_max_candidates = 3
        # Per-scene CandidateGate (budget shared across pages/providers) and
        # observation sinks. Reset at each fetch_for_script() boundary.
        self._visual_gates: dict[int, object] = {}
        self._visual_observations: list[dict] = []
        self._visual_observed_paths: set[str] = set()
        # Fase 4b alerting: per-video accumulator for enforce over-rejection.
        # Kept separate from the observation log so alerting never mutates the
        # verifier's accept/reject semantics (reset at fetch_for_script).
        self._vv_stats: dict = self._new_visual_verify_stats()
        self._vv_rejected_scenes: set[int] = set()

        # ── Video provider chain ───────────────────────────────
        self.video_providers: list = []
        self._build_video_provider_chain()

        # ── Image providers (reuse from image_fetcher) ─────────
        self._unsplash: UnsplashProvider | None = None
        self._pixabay_img: PixabayImageProvider | None = None
        self._pexels: PexelsProvider | None = None  # legacy — Pexels API is dead, kept for graceful fallback
        self._unsplash_consecutive_empty = 0
        self._unsplash_disabled_until: float | None = None
        self._pixabay_img_consecutive_empty = 0
        self._pixabay_img_disabled_until: float | None = None

        # ── Video provider circuit breaker (2-tier) ─────────────
        # Tier 1 — Hard failures: network errors, 404, DNS failures
        #   → provider disabled IMMEDIATELY for entire phase (no retries).
        # Tier 2 — Soft failures: search() returns None (no results)
        #   → per-scene: don't retry provider within same scene
        #   → global: after 5 distinct-scene failures, disable for phase.
        self._vp_hard_fail: set[str] = set()          # network/404 → instant disable
        self._vp_soft_fail_scenes: dict[str, int] = {}  # distinct scenes failed
        self._vp_disabled: set[str] = set()            # union of hard_fail + soft threshold
        self._scene_tried_providers: set[str] = set()   # reset per scene

        if settings.UNSPLASH_ACCESS_KEY:
            self._unsplash = UnsplashProvider(settings.UNSPLASH_ACCESS_KEY)
        else:
            logger.warning("UNSPLASH_ACCESS_KEY not set — Unsplash disabled")

        if settings.PIXABAY_API_KEY:
            self._pixabay_img = PixabayImageProvider(settings.PIXABAY_API_KEY)
        else:
            logger.warning("PIXABAY_API_KEY not set — Pixabay images disabled")

        if self._unsplash is None and self._pixabay_img is None and not self.video_providers:
            logger.error("No media providers configured! Set UNSPLASH_ACCESS_KEY or PIXABAY_API_KEY")

        # ── Deduplication tracking ─────────────────────────────
        # Reset at the start of each fetch_for_script() call so the
        # same asset is never reused across multiple blocks within a
        # single video build.
        self._used_asset_urls: set[str] = set()
        # Image-specific dedup tracking (URLs + content hashes)
        self._used_image_urls: set[str] = set()
        # Enhanced dedup (v10): track by filename (e.g. pixabay_photo_6841384.jpg)
        # and by img_id (the provider's native ID). This catches duplicates
        # that have different CDN URLs but refer to the same image.
        self._used_filenames: set[str] = set()
        self._used_img_ids: set[str] = set()
        # Content hashes for true image dedup (bit-exact duplicate detection)
        self._used_content_hashes: set[str] = set()

        # ── Cross-video dedup (v9): filenames used in ANY previous video ─
        # Loaded at the start of each fetch_for_script() call from
        # the video_asset_history DB table. Empty at init time.
        self._cross_video_used_filenames: set[str] = set()

        # ── Image provider list (for urgent single-image fetches) ───
        self._image_providers = self._get_all_image_providers()

        # ── Pending asset records for flush_asset_history() ────────
        # Accumulated during fetch_for_script(); flushed by the
        # orchestrator/service after video_id is assigned.
        self._pending_asset_records: list[dict] = []

        # ── Bad URL cache (prevent retry storms on broken Pixabay CDN URLs) ──
        # URLs that returned error/HTML/non-JPEG are remembered for this
        # session to avoid retrying them hundreds of times. Reset on
        # fetch_for_script() boundary or after TTL expiry.
        self._bad_image_urls: set[str] = set()
        self._bad_image_urls_ts: float = 0.0

        # ── Video quality scoring (Phase 2) ────────────────────────
        self._video_quality_scores: list[float] = []

        # ── Pollo AI scene generator (lazy, avoids ~7 min per image unless absolutely needed) ─
        self._pollo_scene_gen = None
        self._ai_fallback_enabled = self._media_strategy.get("ai_image_fallback", False)

        # ── AI image providers (Phase 1: Pollinations + Local SD) ──────
        self._ai_image_primary = self._media_strategy.get("ai_image_primary", False)
        self._pollinations: PollinationsProvider | None = None
        self._local_sd: LocalSDProvider | None = None
        self._stable_horde: StableHordeProvider | None = None
        self._coherence_engine: VisualCoherenceEngine | None = None
        self._visual_bible: dict | None = None
        # Per-scene AI prompt log (scene_idx → full prompt) for the
        # verification report (scripts/test_visual_coherence.py).
        self._ai_prompt_log: dict[int, str] = {}

        # Build AI provider chain from config (always available — no auth needed)
        ai_cache_dir = str(settings.OUTPUT_DIR / "ai_cache" / "pollinations")
        try:
            # ── Upscale local post-generación (ESPCN_x2 + unsharp mask) ──
            # Pollinations devuelve 1024×576 aunque se pida 1920×1080; al
            # escalar en el render se ve borroso. Subimos a la resolución
            # mínima objetivo del canal (config AI_UPSCALE_*) y aplicamos
            # unsharp mask para nitidez percibida.
            if getattr(self._config, "AI_UPSCALE_ENABLED", True):
                upscale_min = (
                    getattr(self._config, "AI_UPSCALE_MIN_WIDTH", 1920),
                    getattr(self._config, "AI_UPSCALE_MIN_HEIGHT", 1080),
                )
            else:
                upscale_min = None
            _upscale_model_raw = getattr(self._config, "AI_UPSCALE_MODEL", None)
            upscale_model = (
                _upscale_model_raw if isinstance(_upscale_model_raw, str) else "espcn"
            )
            upscale_sharpen = bool(getattr(self._config, "AI_UPSCALE_SHARPEN_ENABLED", True))
            upscale_sharpen_amount = float(getattr(self._config, "AI_UPSCALE_SHARPEN_AMOUNT", 0.4))
            upscale_sharpen_sigma = float(getattr(self._config, "AI_UPSCALE_SHARPEN_SIGMA", 2.0))
            # Pollinations está descatalogado (muro x402, oct 2026): solo se
            # instancia si aparece explícitamente en la cadena configurada.
            if "pollinations" in (self._media_strategy.get("ai_image_providers") or []):
                self._pollinations = PollinationsProvider(
                    model=self._media_strategy.get("ai_pollinations_model") or "flux",
                    width=1920,
                    height=1080,
                    cache_dir=ai_cache_dir,
                    upscale_min=upscale_min,
                    upscale_model=upscale_model,
                    upscale_sharpen=upscale_sharpen,
                    upscale_sharpen_amount=upscale_sharpen_amount,
                    upscale_sharpen_sigma=upscale_sharpen_sigma,
                )
                logger.info("AI image provider registered: pollinations (free, no-auth)")
        except Exception as exc:
            logger.warning("Pollinations provider init failed: %s", exc)

        try:
            sd_steps = self._media_strategy.get("ai_local_sd_steps", 20)
            self._local_sd = LocalSDProvider(
                num_inference_steps=sd_steps,
                width=768,
                height=432,
                upscale_min=upscale_min if upscale_min else None,
                upscale_model=upscale_model if upscale_min else None,
                upscale_sharpen=upscale_sharpen if upscale_min else False,
                upscale_sharpen_amount=upscale_sharpen_amount,
                upscale_sharpen_sigma=upscale_sharpen_sigma,
            )
            logger.info("AI image provider registered: local_sd (free, CPU, ~3 min)")
        except Exception as exc:
            logger.warning("Local SD provider init failed: %s", exc)

        try:
            # Stable Horde: free crowdsourced cloud cluster. Async API; the
            # account key comes from STABLE_HORDE_API_KEY (anonymous shared key
            # 0000000000 if unset). 0-kudos accounts are capped at <=692px, so
            # the default request is 640x384 and is upscaled locally.
            self._stable_horde = StableHordeProvider(
                access_key=self._media_strategy.get("ai_stable_horde_api_key"),
                model=self._media_strategy.get("ai_stable_horde_model") or "stable_diffusion",
                width=int(self._media_strategy.get("ai_stable_horde_width", 640) or 640),
                height=int(self._media_strategy.get("ai_stable_horde_height", 384) or 384),
                num_inference_steps=int(self._media_strategy.get("ai_stable_horde_steps", 14) or 14),
                cfg_scale=float(self._media_strategy.get("ai_stable_horde_cfg_scale", 7.0) or 7.0),
                timeout_sec=float(self._media_strategy.get("ai_stable_horde_timeout_sec", 300) or 300),
                poll_sec=float(self._media_strategy.get("ai_stable_horde_poll_sec", 6) or 6),
                upscale_min=upscale_min if upscale_min else None,
                upscale_model=upscale_model if upscale_min else None,
                upscale_sharpen=upscale_sharpen if upscale_min else False,
                upscale_sharpen_amount=upscale_sharpen_amount,
                upscale_sharpen_sigma=upscale_sharpen_sigma,
            )
            logger.info("AI image provider registered: stable_horde (free, crowdsourced)")
        except Exception as exc:
            logger.warning("Stable Horde provider init failed: %s", exc)

    def set_visual_context(
        self,
        visual_bible: dict | None = None,
        coherence_engine: VisualCoherenceEngine | None = None,
    ) -> None:
        """Inject visual context into the media fetcher.

        Called by the orchestrator **before** ``fetch_for_script()`` so
        that all AI image generations within a single video share the
        same style prefix, colour arc, and visual bible.

        Parameters
        ----------
        visual_bible:
            Optional ``VisualBible`` dict (Phase 3). Not used in Phase 1.
        coherence_engine:
            ``VisualCoherenceEngine`` instance that provides the style
            prefix and colour-temperature arc. If not provided, one is
            auto-created from the channel config.
        """
        self._visual_bible = visual_bible

        if coherence_engine is not None:
            self._coherence_engine = coherence_engine
        elif self._coherence_engine is None:
            self._coherence_engine = VisualCoherenceEngine(self._config, visual_bible)

    def _load_cross_video_filenames(self) -> None:
        """Refresh the cross-video dedup set from the DB history table.

        Called at the start of each fetch_for_script() to ensure the set
        includes all assets from recently completed videos.
        Non-blocking: degrades gracefully to intra-video-only dedup.
        """
        try:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
            self._cross_video_used_filenames = db.get_all_used_filenames()
            if self._cross_video_used_filenames:
                logger.debug(
                    "Loaded %d cross-video used filenames for dedup",
                    len(self._cross_video_used_filenames),
                )
        except Exception:
            self._cross_video_used_filenames = set()

    @staticmethod
    def _query_variation(query: str, attempt: int = 0) -> str:
        """Modify a search query slightly to find different assets.

        Used when all assets returned by a provider are already used
        (cross-video dedup) — avoids placeholder fallbacks by trying
        different angles on the same topic.
        """
        variations = [
            "cinematic dramatic",
            "atmospheric detailed",
            "historic ancient",
            "wide establishing shot",
            "mysterious dark mood",
            "epic grand scale",
            "documentary archival",
        ]
        suffix = variations[attempt % len(variations)]
        return f"{query} {suffix}"

    def _record_asset_for_history(self, asset: dict) -> None:
        """Accumulate asset info for later flush to video_asset_history.

        Called automatically after every successful media download in
        fetch_for_script(). The caller (orchestrator) must invoke
        flush_asset_history() after video_id is assigned.
        """
        if asset and asset.get("path"):
            self._pending_asset_records.append({
                "path": asset.get("path", ""),
                "source": asset.get("source", ""),
                "url": asset.get("url", "") or asset.get("download_url", ""),
            })

    def _asset_decision_record(
        self,
        scene_idx: int,
        scene: dict | None,
        asset: dict | None,
        query_used: str = "",
        score=None,
        reason: str = "",
    ) -> None:
        """Emit ONE structured (key=value) log line per chosen scene asset.

        Fase 0 (calidad-coherencia): pure observability. Includes real asset
        dimensions when the candidate/downloader exposed them. Gated by
        ``ASSET_DECISION_LOG_ENABLED`` (default True) and defensive by design:
        it never mutates state and never raises, even with an empty/missing
        asset (baseline auditing must never break a render).
        """
        try:
            if not getattr(self, "_asset_decision_log_enabled", True):
                return
            scene = scene or {}
            asset = asset if isinstance(asset, dict) else {}
            query = (query_used or scene.get("search_query_en", "") or "")
            logger.info(
                "asset_decision scene=%s tipo=%s type=%s source=%s "
                "provider=%s width=%s height=%s resolution=%s score=%s "
                "reason=%s query=%r path=%s",
                scene_idx,
                scene.get("tipo", "?"),
                asset.get("type", "unknown"),
                asset.get("source", ""),
                asset.get("provider", asset.get("source", "")),
                asset.get("width", "?"),
                asset.get("height", "?"),
                asset.get("resolution", "?"),
                score,
                reason or "selected",
                query,
                asset.get("path", "") or "",
            )
            # Structured JSONL event (fail-open, no huge objects).
            try:
                from pipeline.observability import obs_event
                try:
                    _target_pct = float(self._media_strategy.get("target_video_time_pct", 80))
                except (TypeError, ValueError, AttributeError):
                    _target_pct = None
                obs_event(
                    "scene_asset_selected",
                    scene_idx=scene_idx,
                    tipo=scene.get("tipo", "?"),
                    asset_type=asset.get("type", "unknown"),
                    provider=asset.get("provider", asset.get("source", "")),
                    width=asset.get("width"),
                    height=asset.get("height"),
                    resolution=asset.get("resolution"),
                    quality_flag=asset.get("quality_flag"),
                    score=score,
                    reason=reason or "selected",
                    query=query,
                    fallback=bool(asset.get("type") in ("placeholder", "duplicate")),
                    target_video_time_pct=_target_pct,
                )
            except Exception:
                pass
        except Exception as exc:  # never let logging break the pipeline
            logger.debug("asset_decision log failed: %s", exc)

    # ── Fase 4b: visual verifier helpers (fail-open, observe by default) ───

    def _record_visual_observation(self, obs) -> None:
        """Store + log ONE structured visual observation (never raises)."""
        try:
            data = obs.to_dict() if hasattr(obs, "to_dict") else dict(obs)
            bucket = getattr(self, "_visual_observations", None)
            if not isinstance(bucket, list):
                bucket = []
                self._visual_observations = bucket
            bucket.append(data)
            # Fase 4b alerting: aggregate per-video counters (fail-open).
            try:
                self._accumulate_visual_observation(data)
            except Exception:
                pass
            logger.info(
                "visual_observation scene=%s type=%s path=%s frames=%s "
                "logo=%s corners=%s sharpness=%s text_edges=%s width=%s "
                "res_ok=%s rejected=%s reason=%s error=%s",
                data.get("scene_idx"),
                data.get("asset_type"),
                Path(str(data.get("path") or "")).name,
                data.get("frames_checked"),
                data.get("logo_suspected"),
                ",".join(data.get("logo_corners") or []),
                data.get("sharpness"),
                data.get("has_text_edges"),
                data.get("width"),
                data.get("resolution_ok"),
                data.get("rejected"),
                data.get("reason") or "",
                data.get("error") or "",
            )
        except Exception as exc:
            logger.debug("visual observation log failed: %s", exc)

    def get_visual_observations(self) -> list[dict]:
        """Structured observations gathered during the last fetch (observability)."""
        return list(self._visual_observations)

    # ── Fase 4b alerting: per-video enforce-over-rejection aggregation ────

    @staticmethod
    def _new_visual_verify_stats() -> dict:
        """Fresh per-video accumulator. Purely observational (never gates)."""
        return {
            "verified": 0,
            "rejected": 0,
            "reasons": {},
            "accepted": 0,
            "scenes_with_no_asset": [],
            "scenes_fallback_image_after_reject": [],
        }

    @staticmethod
    def _coerce_scene_idx(value) -> int | None:
        try:
            if value is None:
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _safe_int(value, default: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_float(value, default: float) -> float:
        if isinstance(value, bool):
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _visual_reject_category(data: dict) -> str:
        """Normalise a rejected observation into ``logo``/``low_res``/``error``."""
        try:
            value = str(data.get("reject_reason") or "").strip().lower()
            if value:
                return value
            reason = str(data.get("reason") or "").strip().lower()
            if reason.startswith("logo"):
                return "logo"
            if reason.startswith("low_res"):
                return "low_res"
            if data.get("error"):
                return "error"
            return reason or "unknown"
        except Exception:  # pragma: no cover - defensive
            return "unknown"

    def _accumulate_visual_observation(self, data: dict) -> None:
        """Update the per-video visual-verify counters from one observation.

        Every ``verify_asset`` call records an observation through
        ``_record_visual_observation`` (the single choke point), so this keeps
        ``verified == accepted + rejected`` without touching accept/reject
        semantics.  Fail-open by design.
        """
        # Only ENFORCE observations can reject, so only they belong in the
        # over-rejection counters.  Mixing in `observe` observations (which are
        # always accepted) diluted/shifted the ratio and distorted the alert.
        if str(data.get("mode") or "").strip().lower() != "enforce":
            return
        stats = getattr(self, "_vv_stats", None)
        if not isinstance(stats, dict):
            stats = self._new_visual_verify_stats()
            self._vv_stats = stats
        stats["verified"] = self._safe_int(stats.get("verified"), 0) + 1
        if data.get("rejected"):
            stats["rejected"] = self._safe_int(stats.get("rejected"), 0) + 1
            reasons = stats.get("reasons")
            if not isinstance(reasons, dict):
                reasons = {}
                stats["reasons"] = reasons
            category = self._visual_reject_category(data)
            reasons[category] = self._safe_int(reasons.get(category), 0) + 1
            scene_idx = self._coerce_scene_idx(data.get("scene_idx"))
            if scene_idx is None:
                scene_idx = self._coerce_scene_idx(
                    getattr(self, "_current_scene_idx", None)
                )
            if scene_idx is not None:
                bad = getattr(self, "_vv_rejected_scenes", None)
                if not isinstance(bad, set):
                    bad = set()
                    self._vv_rejected_scenes = bad
                bad.add(scene_idx)
        else:
            stats["accepted"] = self._safe_int(stats.get("accepted"), 0) + 1

    def _track_visual_scene_outcome(self, scene_idx, asset) -> None:
        """Record scenes left asset-less / image-fallback after an enforce reject.

        Only scenes with at least one enforce discard are considered (that is
        the failure mode this alerting targets); a plain media miss with no
        visual rejection is out of scope.
        """
        try:
            stats = getattr(self, "_vv_stats", None)
            bad = getattr(self, "_vv_rejected_scenes", None)
            if not isinstance(stats, dict) or not isinstance(bad, set):
                return
            idx = self._coerce_scene_idx(scene_idx)
            if idx is None or idx not in bad:
                return
            atype = str(asset.get("type") or "") if isinstance(asset, dict) else ""
            has_path = bool(isinstance(asset, dict) and asset.get("path"))
            if not has_path or atype in ("placeholder", "duplicate"):
                key = "scenes_with_no_asset"
            elif atype == "image":
                key = "scenes_fallback_image_after_reject"
            else:
                return
            bucket = stats.get(key)
            if not isinstance(bucket, list):
                bucket = []
                stats[key] = bucket
            if idx not in bucket:
                bucket.append(idx)
        except Exception:
            pass

    @staticmethod
    def _alert_slug(value) -> str:
        try:
            slug = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
            return slug or "unknown"
        except Exception:  # pragma: no cover - defensive
            return "unknown"

    def _emit_visual_verify_alerts(self) -> None:
        """Emit aggregated critical alerts for enforce over-rejection.

        Absolute fail-open: any failure (including a failing ``obs_alert``)
        is swallowed so alerting can never break generation.  Dedup is handled
        by ``emit_alert`` on ``(entity_type, entity_id, alert_type)``.
        """
        try:
            stats = getattr(self, "_vv_stats", None)
            if not isinstance(stats, dict):
                return
            if not bool(getattr(self._config, "VISUAL_VERIFY_ALERT_ENABLED", True)):
                return
            verified = self._safe_int(stats.get("verified"), 0)
            if verified <= 0:
                return
            rejected = self._safe_int(stats.get("rejected"), 0)
            accepted = self._safe_int(stats.get("accepted"), 0)
            reasons: dict[str, int] = {}
            for key, value in (stats.get("reasons") or {}).items():
                reasons[str(key)] = self._safe_int(value, 0)
            no_asset: list[int] = []
            for value in stats.get("scenes_with_no_asset") or []:
                idx = self._safe_int(value, -1)
                if idx >= 0 and idx not in no_asset:
                    no_asset.append(idx)
            fallback: list[int] = []
            for value in stats.get("scenes_fallback_image_after_reject") or []:
                idx = self._safe_int(value, -1)
                if idx >= 0 and idx not in fallback:
                    fallback.append(idx)

            ratio = rejected / verified
            min_candidates = max(
                0,
                self._safe_int(
                    getattr(self._config, "VISUAL_VERIFY_ALERT_MIN_CANDIDATES", 5), 5
                ),
            )
            threshold = self._safe_float(
                getattr(self._config, "VISUAL_VERIFY_ALERT_REJECT_RATIO", 0.5), 0.5
            )
            threshold = min(1.0, max(0.0, threshold))
            scene_all_failed = bool(
                getattr(self._config, "VISUAL_VERIFY_ALERT_SCENE_ALL_FAILED", True)
            )

            from pipeline.observability import get_context, obs_alert, obs_event

            ctx = get_context() or {}
            video_id = self._safe_int(ctx.get("video_id"), -1)
            channel_id = self._safe_int(ctx.get("channel"), -1)
            if video_id < 0:
                # Defensive fallback for callers that set the id on the fetcher
                # instead of the observability context.
                video_id = self._safe_int(getattr(self, "_video_id", None), -1)
            if channel_id < 0:
                channel_id = self._safe_int(getattr(self, "_channel_id", None), -1)
            if video_id < 0:
                video_id = None
            if channel_id < 0:
                channel_id = None
            channel_slug = str(getattr(self._config, "CANAL_NAME", "") or "").strip()
            scenes = len(getattr(self, "_current_scenes", []) or [])

            base_meta = {
                "video_id": video_id,
                "channel": channel_id if channel_id is not None else channel_slug,
                "scenes": scenes,
                "verified": verified,
                "rejected": rejected,
                "accepted": accepted,
                "ratio": round(ratio, 4),
                "reasons": reasons,
                "scenes_with_no_asset": no_asset,
                "scenes_fallback_image_after_reject": fallback,
            }

            # Detail event for study, independent of whether an alert fires.
            try:
                obs_event("visual_verify_summary", **base_meta)
            except Exception:
                pass

            def _resolve_entity(base_alert_type: str):
                if video_id is not None:
                    return base_alert_type, "video", video_id
                if channel_id is not None:
                    return base_alert_type, "system", channel_id
                if channel_slug:
                    return (
                        f"{base_alert_type}_{self._alert_slug(channel_slug)}",
                        "system",
                        None,
                    )
                return base_alert_type, "system", None

            if rejected > 0 and verified >= min_candidates and ratio >= threshold:
                atype, etype, eid = _resolve_entity("visual_verify_over_rejection")
                obs_alert(
                    atype,
                    severity="critical",
                    title=(
                        f"Rechazos visuales excesivos "
                        f"({rejected}/{verified} = {ratio:.0%})"
                    ),
                    message=(
                        f"El verificador visual descartó {rejected} de {verified} "
                        f"candidatos ({ratio:.0%}); aceptados={accepted}, "
                        f"motivos={reasons}, escenas_sin_asset={no_asset}, "
                        f"escenas_imagen_tras_rechazo={fallback}."
                    ),
                    metadata=base_meta,
                    entity_type=etype,
                    entity_id=eid,
                    channel_id=channel_id,
                )

            if scene_all_failed and no_asset:
                atype, etype, eid = _resolve_entity("visual_verify_scene_no_asset")
                obs_alert(
                    atype,
                    severity="critical",
                    title=(
                        f"Escena(s) sin asset tras descartes visuales "
                        f"({len(no_asset)})"
                    ),
                    message=(
                        f"{len(no_asset)} escena(s) {no_asset} se quedaron sin "
                        f"asset tras descartar candidatos por enforce "
                        f"(verified={verified}, rejected={rejected})."
                    ),
                    metadata=base_meta,
                    entity_type=etype,
                    entity_id=eid,
                    channel_id=channel_id,
                )
        except Exception as exc:  # never let alerting break generation
            logger.debug("visual verify alert emission failed (fail-open): %s", exc)

    def _get_visual_gate(self, scene_idx: int, target_dur: float):
        gate = self._visual_gates.get(scene_idx)
        if gate is None:
            from pipeline.visual_verifier import CandidateGate

            gate = CandidateGate(
                scene_idx=scene_idx,
                mode=getattr(self, "_visual_verify_mode", "off"),
                budget=getattr(self, "_visual_verify_max_candidates", 3),
                target_dur=target_dur,
                on_observation=self._record_visual_observation,
            )
            self._visual_gates[scene_idx] = gate
        return gate

    def _visual_candidate_ok(self, asset: dict, scene: dict, target_dur: float) -> bool:
        """Return True to accept *asset*, False to discard (enforce only).

        Fase 4b: the per-scene budget is shared across provider pages via
        ``self._visual_gates``.  In ``off`` mode it is an absolute no-op and in
        ``observe`` it only records the chosen candidate.  Fail-open: any error
        (including a missing ``pipeline.visual_verifier``) accepts the asset.
        Uses ``getattr`` defaults so unit tests constructing the fetcher via
        ``object.__new__`` (without ``__init__``) keep working.
        """
        if getattr(self, "_visual_verify_mode", "off") == "off":
            return True
        if not isinstance(asset, dict) or not asset.get("path"):
            return True
        try:
            if not isinstance(getattr(self, "_visual_gates", None), dict):
                self._visual_gates = {}
            scene_idx = int(scene.get("scene_idx", 0) or 0)
            gate = self._get_visual_gate(scene_idx, target_dur)
            accepted = bool(gate.consider(asset))
            if accepted and gate.accepted_path:
                observed = getattr(self, "_visual_observed_paths", None)
                if isinstance(observed, set):
                    observed.add(str(gate.accepted_path))
            return accepted
        except Exception as exc:  # never block the pipeline
            logger.debug("visual candidate gate failed (fail-open): %s", exc)
            return True

    def _visual_observe_chosen(self, asset: dict, scene: dict, scene_idx: int):
        """Observe the final chosen asset for paths the candidate gate missed.

        Deliberately observe-only: it never rejects.  Enforce rejection happens
        in ``_visual_candidate_ok`` where alternative candidates exist.
        """
        if getattr(self, "_visual_verify_mode", "off") == "off":
            return asset
        try:
            if not isinstance(asset, dict) or not asset.get("path"):
                return asset
            if asset.get("type") == "placeholder":
                return asset
            observed = getattr(self, "_visual_observed_paths", None)
            if not isinstance(observed, set):
                observed = set()
                self._visual_observed_paths = observed
            path = str(asset["path"])
            if path in observed:
                return asset
            from pipeline.visual_verifier import verify_asset

            target_dur = float(scene.get("duration", 5) or 5)
            obs = verify_asset(
                asset, scene_idx=int(scene_idx or 0), mode="observe",
                target_dur=target_dur,
                # Frames are always 1-3 regardless of the candidate budget.
                max_frames=max(
                    1, min(3, int(getattr(self, "_visual_verify_max_candidates", 3))),
                ),
            )
            if obs is not None:
                observed.add(path)
                self._record_visual_observation(obs)
        except Exception as exc:  # fail-open
            logger.debug("visual observe chosen failed (fail-open): %s", exc)
        return asset

    def flush_asset_history(self, db, video_id: int) -> int:
        """Record all pending assets for this video in the history table.

        Must be called after video_id is assigned (post phase_video).

        Returns number of records inserted.
        """
        count = 0
        try:
            from pipeline.cleanup_utils import record_asset_in_history
            for rec in self._pending_asset_records:
                record_asset_in_history(db, video_id, rec)
                count += 1
        except Exception as exc:
            logger.warning("flush_asset_history: error for video %d: %s", video_id, exc)
        finally:
            self._pending_asset_records.clear()
        if count:
            logger.info("Recorded %d assets for cross-video dedup (video %d)", count, video_id)
        return count

    def _get_pollo_scene_gen(self):
        """Return a SceneImageGenerator, creating it only on first access."""
        if self._pollo_scene_gen is None:
            try:
                from pipeline.ai_image_generator import SceneImageGenerator
                self._pollo_scene_gen = SceneImageGenerator()
                logger.info("Pollo AI scene generator initialized (last-resort fallback)")
            except Exception as exc:
                logger.warning("Pollo AI scene generator not available: %s", exc)
                self._pollo_scene_gen = False  # sentinel — don't retry
        return self._pollo_scene_gen if self._pollo_scene_gen is not False else None

    # ── Provider chain builder ────────────────────────────────────

    def _build_video_provider_chain(self) -> None:
        """Populate self.video_providers from MEDIA_STRATEGY["video_providers"].

        Supports the new multi-provider config key. Falls back to a
        single Pexels provider for backward compatibility when the
        ``video_providers`` key is absent.
        """
        provider_configs = self._media_strategy.get("video_providers")
        if provider_configs:
            # New multi-provider format (Oleada 3)
            for pcfg in provider_configs:
                name = pcfg.get("name", "")
                provider_cls = _PROVIDER_CLASSES.get(name)
                if provider_cls is None:
                    logger.warning("Unknown video provider %r — skipping", name)
                    continue

                api_key = None
                api_key_env = pcfg.get("api_key_env", "")
                if api_key_env:
                    api_key = os.getenv(api_key_env, "")

                # Skip API-key providers when the key is missing
                if not api_key and name not in _NO_KEY_PROVIDERS:
                    logger.warning(
                        "%s API key not set (%s) — skipping provider",
                        name, api_key_env,
                    )
                    continue

                try:
                    provider = provider_cls(api_key=api_key) if api_key else provider_cls()
                    self.video_providers.append(provider)
                    logger.info("Video provider registered: %s", name)
                except Exception as exc:
                    logger.warning("Failed to initialise provider %s: %s", name, exc)
            return

        # ── Backward-compatible fallback: single Pexels provider ─
        if settings.PEXELS_API_KEY:
            try:
                self.video_providers.append(PexelsVideoProvider(settings.PEXELS_API_KEY))
                logger.info("Video provider registered: pexels (legacy fallback)")
            except Exception as exc:
                logger.warning("Failed to initialise Pexels provider: %s", exc)
        else:
            logger.warning("PEXELS_API_KEY not set — video fetching disabled")

    def set_theme_context(self, ctx):
        """Set visual theme context for enriched search queries."""
        self._theme_context = ctx

    # ── Public API ────────────────────────────────────────────────

    def fetch_for_block(
        self,
        block: dict,
        theme_context=None,
        target_duration: float | None = None,
    ) -> dict:
        """Fetch ONE media asset for a block. Returns asset info dict.

        Args:
            block: Block dict from LLM output (tipo, texto, media_tipo, …).
            theme_context: Optional ThemeContext for enriched queries.
            target_duration: Desired scene duration in seconds. When provided
                the video search uses ``target_duration * 0.8`` as minimum
                and ``target_duration * 2.5`` as maximum so the clip is
                guaranteed to be long enough to fill the scene.

        Returns:
            Asset info dict: {path, type, duration, source}.
        """
        media_tipo = block.get("media_tipo", "imagen")
        target_dur = target_duration or block.get("media_duracion", 5)
        block_tipo = block.get("tipo", "desarrollo")

        # Build query: scene topic + video-level full theme context (v8), fitting Pixabay's 100-char limit
        ctx = theme_context or self._theme_context
        # P03.2: long-form subscenes may carry a per-fragment LLM query.  It is
        # preferred only under the opt-in flag and when valid; otherwise the
        # legacy block query is used unchanged.
        block_query = (
            self._preferred_fragment_query(block, ctx)
            or block.get("search_query_en", "")
        )
        query = self._build_search_query(
            query=block_query,
            theme_keywords=ctx.theme_keywords_en if ctx else None,
            theme_ctx=ctx,  # v8: pass full ThemeContext for richer anchoring
            era_enabled=self._media_strategy.get("era_anchor_enabled", True),
            scene_text=block.get("texto", ""),  # P7: ground via narration
        )
        logger.info("Built search query: %r (%d chars)", query, len(query))

        prefer_video = self._media_strategy.get("prefer_video", True) and media_tipo == "video"

        logger.info("Fetching media for block: tipo=%s query=%r dur=%.1fs",
                     media_tipo, query[:80], target_dur)

        # ── Step 1: Try video providers (in priority order) ──
        if prefer_video and self.video_providers:
            result = self._try_video_providers(query, target_dur)
            if result:
                return result

        # ── Step 2: Try Pixabay image (100 req/min — primary) ──
        result = self._try_image_pixabay(query)
        if result:
            return result

        # ── Step 3: Try Unsplash image (50 req/h — fallback) ──
        result = self._try_image_unsplash(query)
        if result:
            return result

        # ── Step 4: Retry with simplified query (Pixabay + Unsplash) ──
        simple_query = self._simplify_query(query)
        if simple_query != query:
            logger.info("Retrying with simplified query: %r", simple_query)
            result = self._try_image_pixabay(simple_query) or \
                     self._try_image_unsplash(simple_query)
            if result:
                return result

        # ── Step 6.5: Pollo AI image generation (when enabled) ──
        if self._ai_fallback_enabled:
            logger.info("All stock providers exhausted — trying Pollo AI generation for [%s]", block_tipo)
            result = self._try_pollo_ai(query)
            if result:
                return result

        # ── Step 7: Placeholder ──────────────────────────────
        logger.warning("All providers exhausted for block [%s] — using placeholder", block_tipo)
        return {
            "path": None,
            "type": "placeholder",
            "duration": None,
            "source": "placeholder",
        }

    def fetch_for_script(
        self,
        bloques: list[dict] = None,
        theme_context=None,
        scene_ranges: list[dict] | None = None,
        progress_cb: callable = None,
        visual_snapshot=None,
    ) -> list[dict]:
        """Fetch media for every scene in a script.

        **v2 (Jun 2026)**: when *scene_ranges* is provided (enforceable scene
        boundaries computed by ``video_editor._compute_block_ranges``), fetches
        ONE distinct asset per enforceable scene and applies the ratio governor.
        Falls back to the old per-block fetch for backward compatibility.

        Args:
            bloques: List of raw block dicts from LLM output (used when
                     *scene_ranges* is None — legacy path).
            theme_context: Optional ThemeContext for enriched queries.
            scene_ranges: List of enforceable scene range dicts (post merge/split)
                          from ``video_editor._compute_block_ranges``.
            visual_snapshot: Optional P01.2 ``VisualSnapshot``. Only an enabled
                             snapshot attaches the typed scene contract; media
                             selection and tier order are never changed.

        Returns:
            List of asset info dicts (same order as scene_ranges).
        """
        ctx = theme_context or self._theme_context

        # Reset dedup tracking for this script
        self._used_asset_urls = set()
        self._used_image_urls = set()

        # Fase 4a: fresh generic-fallback accounting window for this script.
        self._reset_fallback_tracker()

        # Refresh cross-video dedup set from DB (includes assets from
        # recently completed/uploaded videos)
        self._load_cross_video_filenames()

        # Reset provider cooldowns for a fresh script
        self._unsplash_consecutive_empty = 0
        self._unsplash_disabled_until = None
        self._pixabay_img_consecutive_empty = 0
        self._pixabay_img_disabled_until = None

        # Reset bad URL cache for fresh script
        self._bad_image_urls.clear()
        self._bad_image_urls_ts = 0.0

        if not bloques:
            return []

        # Build scene_ranges from bloques if not provided (fallback for legacy callers)
        if not scene_ranges:
            scene_ranges = []
            for i, b in enumerate(bloques):
                scene_ranges.append({
                    "start": 0,
                    "end": b.get("media_duracion", 5),
                    "duration": b.get("media_duracion", 5),
                    "tipo": b.get("tipo", "desarrollo"),
                    "texto": b.get("texto", ""),
                    "media_tipo": b.get("media_tipo", "imagen"),
                    "media_duracion": b.get("media_duracion", 5),
                    "search_query_en": b.get("search_query_en", ""),
                    "asset_idx": i,
                })

        # ── v2: per-enforceable-scene fetch with ratio governor ──
        scenes = scene_ranges
        n_scenes = len(scenes)

        # Fase 3: expose the current scene list so ``_scene_context`` can
        # resolve prev/next narration snippets for every scene.
        self._current_scenes = scenes
        self._current_scene_idx = -1

        # ── P01-B: one SceneSpec per FINAL scene (post merge/split) ──
        # Attached in place so every downstream tier (stock video, stock image,
        # AI prompt, provenance) sees the exact narration slice of the scene,
        # not the parent block's inherited query.
        self._pending_selection_decisions = []
        self._attribution_decisions = []
        self._shadow_pools = {}
        self._last_selection_decision = None
        if getattr(self, "_p04_selector", None) is not None:
            try:
                self._p04_selector.reset()
            except Exception:
                self._p04_selector = None
        try:
            from pipeline.media_semantics.scene_spec import attach_scene_specs

            self._scene_specs = attach_scene_specs(scenes, self._scene_context)
        except Exception as exc:  # fail-open: legacy behaviour must survive
            logger.warning("P01 SceneSpec attachment failed (fail-open): %s", exc)
            self._scene_specs = []

        # ── P01.2: long-form visual contract (opt-in, selection untouched) ──
        # This block only builds/validates metadata. It never chooses a
        # provider, changes a tier, calls an LLM or generates an image.
        self._visual_snapshot = (
            visual_snapshot
            if getattr(visual_snapshot, "enabled", False)
            else None
        )
        # ── P04.1: resolve the isolated joint-video route for THIS generation ──
        # Activation requires BOTH the P01.2 long-form snapshot and the
        # explicit P04_VIDEO_JOINT_EVAL opt-in (plus optional job scope).
        # Everything else keeps the legacy first-success-wins video chain.
        self._joint_video_config = None
        self._last_joint_video_result = None
        try:
            from pipeline.longform_visual.video_joint_evaluation import (
                resolve_joint_video_config,
            )

            joint_config = resolve_joint_video_config(
                longform_enabled=self._visual_snapshot is not None,
                budget=self._semantic_config.budget,
                media_strategy=self._media_strategy,
                min_relevance_score=self._semantic_config.min_relevance_score,
            )
            self._joint_video_config = joint_config
            if joint_config.enabled:
                logger.info(
                    "P04.1 joint video evaluation ENABLED (long-form, job=%s; "
                    "legacy/shorts unchanged)",
                    joint_config.job_id or "-",
                )
        except Exception as exc:  # fail-open to the unchanged legacy path
            self._joint_video_config = None
            logger.warning(
                "P04.1 joint video config unavailable (legacy path kept): %s", exc,
            )
        self._visual_contracts = []
        self._visual_contract_errors = []
        if self._visual_snapshot is not None:
            try:
                from pipeline.longform_visual import (
                    VisualContractError,
                    VisualSceneContract,
                    build_visual_contract,
                )

                raw_tolerance = dict(self._visual_snapshot.visual_fields).get(
                    "SCENE_SYNC_TOLERANCE_SEC", 0.15
                )
                tolerance = float(raw_tolerance if raw_tolerance is not None else 0.15)
                # P02.2 semantic scenes already carry the richer P02.1 contract
                # (sentence count, exception reasons, WordBoundary indexes).
                # Rebuilding it from the flat P01.2 fields would silently drop
                # that metadata, so preserve the semantic payload verbatim and
                # only build contracts for legacy ranges.
                contracts = []
                seen_request_ids: set[str] = set()
                for index, scene in enumerate(scenes):
                    payload = scene.get("visual_contract")
                    if scene.get("semantic_fragment") and isinstance(payload, dict):
                        contract = VisualSceneContract.from_dict(
                            payload, tolerance=tolerance,
                        )
                    else:
                        contract = build_visual_contract(
                            scene, index=index, tolerance=tolerance,
                        )
                    if contract.media_request_id in seen_request_ids:
                        raise VisualContractError(
                            f"duplicate media_request_id {contract.media_request_id!r}"
                        )
                    seen_request_ids.add(contract.media_request_id)
                    contracts.append(contract)
                for scene, contract in zip(scenes, contracts):
                    scene["visual_contract"] = contract.to_dict()
                self._visual_contracts = contracts
                logger.info(
                    "P01.2 visual contract attached to %d scenes (snapshot=%s, "
                    "selection unchanged)",
                    len(contracts), self._visual_snapshot.snapshot_id,
                )
            except Exception as exc:  # fail-open: legacy selection continues
                self._visual_contracts = []
                self._visual_contract_errors.append(str(exc))
                logger.warning(
                    "P01.2 visual contract build failed (fail-open, selection "
                    "unchanged): %s", exc,
                )

        # ── Phase 2: Classify scenes (video_priority vs stock_image vs ai_image) ──
        video_scenes, stock_image_scenes, scene_types = self._classify_scenes(scenes)

        # ── RAM governor: hard-cap video assets to prevent OOM ──
        MAX_ABSOLUTE_VIDEOS = 50
        try:
            from pipeline.ram_governor import available_mb
            free_ram_mb = available_mb()
            if free_ram_mb > 0 and free_ram_mb < 3000:
                MAX_ABSOLUTE_VIDEOS = min(MAX_ABSOLUTE_VIDEOS, 15)
                logger.warning(
                    "RAM governor: only %.1f GB free → capping videos at %d",
                    free_ram_mb / 1024, MAX_ABSOLUTE_VIDEOS,
                )
            elif free_ram_mb > 0 and free_ram_mb < 5000:
                MAX_ABSOLUTE_VIDEOS = min(MAX_ABSOLUTE_VIDEOS, 25)
                logger.warning(
                    "RAM governor: only %.1f GB free → capping videos at %d",
                    free_ram_mb / 1024, MAX_ABSOLUTE_VIDEOS,
                )
            elif free_ram_mb > 12000:
                MAX_ABSOLUTE_VIDEOS = 70
                logger.info(
                    "RAM governor: %.1f GB free → high-RAM mode: video cap raised to %d",
                    free_ram_mb / 1024, MAX_ABSOLUTE_VIDEOS,
                )
        except Exception:
            pass

        # ── Fase 4b: fixed hard cap is opt-in (0 = delegate to RAM governor) ──
        # `video_scene_hard_cap` default is 0: the RAM governor above is the
        # ONLY hard ceiling. `MAX_ABSOLUTE_VIDEOS` is never removed — on long
        # videos it may stay below `target_video_time_pct` for RAM safety.
        try:
            hard_cap = int(self._media_strategy.get("video_scene_hard_cap", 0) or 0)
        except (TypeError, ValueError):
            hard_cap = 0
        if hard_cap > 0:
            MAX_ABSOLUTE_VIDEOS = min(MAX_ABSOLUTE_VIDEOS, hard_cap)
        logger.info(
            "Fase 2/4b classification: %d video-priority / %d stock-image-priority / "
            "%d ai-image (%d scenes), MAX_ABSOLUTE_VIDEOS=%d (hard_cap=%s), "
            "dynamic range %.0f-%.0f%%, target video time %.0f%%",
            len(video_scenes), len(stock_image_scenes),
            n_scenes - len(video_scenes) - len(stock_image_scenes), n_scenes,
            MAX_ABSOLUTE_VIDEOS, (hard_cap if hard_cap > 0 else "none"),
            self._media_strategy.get("video_scene_pct_min", 20),
            self._media_strategy.get("video_scene_pct_max", 80),
            self._media_strategy.get("target_video_time_pct", 80),
        )
        try:
            from pipeline.observability import obs_event
            obs_event(
                "media_classification",
                scenes=n_scenes,
                video_priority=len(video_scenes),
                stock_image_priority=len(stock_image_scenes),
                ai_image=n_scenes - len(video_scenes) - len(stock_image_scenes),
                max_absolute_videos=MAX_ABSOLUTE_VIDEOS,
                hard_cap=hard_cap if hard_cap > 0 else None,
                target_video_time_pct=self._media_strategy.get("target_video_time_pct", 80),
                require_action_match=bool(
                    self._media_strategy.get("require_action_match", False)
                ),
            )
        except Exception:
            pass

        # ── Phase 2: fetch per scene (tier-based) ──────────────
        results: list[dict] = [{} for _ in range(n_scenes)]
        video_ok = 0
        image_ok = 0
        placeholder = 0

        # Video quality scoring for 20-30% dynamic control
        self._video_quality_scores: list[float] = []
        _video_queries_tried: dict[int, int] = {}  # scene_idx → queries exhausted

        # Pollo AI counter
        ai_max = self._media_strategy.get("ai_max_per_video", 2)
        ai_used = 0
        ai_enabled = self._media_strategy.get("ai_image_fallback", False)

        # ── Phase timeout guard ───────────────────────────────────
        _cb_phase_start = time.time()
        # Scale timeout: 30s per stock scene + per-AI-scene seconds + 600s base
        # overhead. The per-AI-scene budget scales with the Local SD step count
        # (the slowest provider in the chain): ~25s/step + 45s overhead.
        # ago 2026: the fixed 180s/image assumed Local SD ~3 min, but at 20
        # steps it really takes ~15 min → false timeouts on long videos.
        #
        # oct 2026 (fix false media timeouts): budget the images that will
        # ACTUALLY be fetched. The RAM governor above hard-caps video assets at
        # MAX_ABSOLUTE_VIDEOS, forcing every remaining video-priority scene to
        # image-only at runtime. Using the raw classification count understated
        # the image workload (e.g. 148 scenes / 111 video-priority / cap 50 →
        # 37 images budgeted but ~98 fetched) and aborted otherwise-valid videos
        # with a premature "Media phase timeout".
        n_ai = n_scenes - min(len(video_scenes), MAX_ABSOLUTE_VIDEOS)
        _sd_steps = int(self._media_strategy.get("ai_local_sd_steps", 8) or 8)
        # 35 s/step (antes 25): cuando la generación cae a Local SD en la casa
        # (fleet no elegible), cada imagen tarda ~285-310 s a 8 steps, no ~180.
        # El presupuesto anterior abortaba vídeos que ya habían completado casi
        # todo (p. ej. #2651: 112/112 escenas hechas y timeout por 192 s).
        _ai_scene_secs = max(180, 45 + _sd_steps * 35)  # 8 steps → 325s; 20 → 745s
        _cb_phase_timeout = max(3600, 600 + n_scenes * 30 + n_ai * _ai_scene_secs)

        # ── Fase 7: modo degradado de presupuesto (por job) ──
        # Si el presupuesto de media se agota, NO se aborta tirando el trabajo:
        # se terminan las escenas restantes sin tiers de IA (rápidos: stock),
        # para no perder vídeos casi completos (p. ej. 97/98 escenas).
        self._budget_degraded = False

        # ── Reset video provider circuit breaker for this job ──
        self._vp_hard_fail.clear()
        self._vp_soft_fail_scenes.clear()
        self._vp_disabled.clear()
        self._scene_tried_providers.clear()

        # ── Reset enhanced dedup tracking ─────────────────────
        self._used_filenames.clear()
        self._used_img_ids.clear()
        self._used_content_hashes.clear()

        # ── Reset Fase 4b visual verification state (per video) ──
        self._visual_gates = {}
        self._visual_observations = []
        self._visual_observed_paths = set()
        # Alerting accumulator for this video (enforce over-rejection).
        self._vv_stats = self._new_visual_verify_stats()
        self._vv_rejected_scenes = set()

        # ── Hard abort counter: consecutive placeholder scenes ──
        _consecutive_black = 0
        _MAX_CONSECUTIVE_BLACK = 3

        for i, scene in enumerate(scenes):
            self._current_scene_idx = i
            scene_tipo = scene.get("tipo", "desarrollo")
            target_dur = scene.get("duration", 5)
            is_video_priority = i in video_scenes
            is_stock_image_priority = i in stock_image_scenes
            # Clasificación ORIGINAL (antes de que el gobernador de RAM o el
            # "dynamic video stop" la muten): gobierna el orden de tiers de
            # imagen cuando se prohíbe vídeo.
            _scene_tier = ("video" if is_video_priority
                           else "stock" if is_stock_image_priority else "ai")

            # ── RAM safety: hard-cap video assets ────────────────
            _force_images = False
            if video_ok >= MAX_ABSOLUTE_VIDEOS:
                if _ram_cap_should_abort(video_ok, MAX_ABSOLUTE_VIDEOS, is_video_priority):
                    raise RuntimeError(
                        f"RAM safety cap reached ({MAX_ABSOLUTE_VIDEOS} videos) — "
                        f"aborting job (MEDIA_RAM_CAP_ABORT=true)"
                    )
                is_video_priority = False
                _force_images = True
                if video_ok == MAX_ABSOLUTE_VIDEOS:
                    logger.warning(
                        "RAM safety cap reached (%d videos) — "
                        "forcing remaining %d scenes to image-only",
                        MAX_ABSOLUTE_VIDEOS, n_scenes - i,
                    )

            # ── Dynamic video stop: quality threshold not met ─────
            if is_video_priority and not self._should_continue_video_search(
                video_ok, n_scenes
            ):
                logger.info(
                    "Dynamic video stop at scene %d: %d videos found, "
                    "avg quality %.2f — reclassifying remaining as ai_image",
                    i + 1, video_ok,
                    sum(self._video_quality_scores) / max(len(self._video_quality_scores), 1),
                )
                is_video_priority = False

            logger.info(
                "Scene %d/%d [%s]: %s dur=%.1fs",
                i + 1, n_scenes, scene_tipo,
                ("video_priority" if is_video_priority else
                 "stock_image_priority" if is_stock_image_priority else "ai_image"),
                target_dur,
            )

            # ── Fetch via tier chain ──────────────────────────────
            asset, ai_used, quality_info = self._fetch_with_ai_tiers(
                scene=scene,
                scene_idx=i,
                total_scenes=n_scenes,
                is_video_priority=is_video_priority,
                target_dur=target_dur,
                ctx=ctx,
                ai_used=ai_used,
                ai_max=ai_max,
                ai_enabled=ai_enabled,
                force_images=_force_images,
                is_stock_image_priority=is_stock_image_priority,
                scene_tier=_scene_tier,
            )

            # ── Score video quality for dynamic control ───────────
            _asset_score = (quality_info or {}).get("score")
            if asset and asset.get("type") == "video":
                provider = asset.get("source", "unknown")
                resolution = asset.get("resolution", "unknown")
                actual_dur = asset.get("duration")
                score = self._score_video_quality(
                    provider_name=provider,
                    resolution=resolution,
                    target_dur=target_dur,
                    actual_dur=actual_dur,
                    queries_tried=_video_queries_tried.get(i, 1),
                )
                self._video_quality_scores.append(score)
                _asset_score = score
                logger.info(
                    "Video quality score: %.2f (provider=%s, res=%s)",
                    score, provider, resolution,
                )

            # ── Placeholder (absolutely nothing found) ────────
            if asset is None:
                _consecutive_black += 1
                logger.warning(
                    "Scene %d [%s]: ALL tiers exhausted — "
                    "placeholder (%d/%d consecutive)",
                    i + 1, scene_tipo, _consecutive_black, _MAX_CONSECUTIVE_BLACK,
                )

                # ── HARD ABORT: 3+ consecutive black scenes ──
                if _consecutive_black >= _MAX_CONSECUTIVE_BLACK:
                    error_msg = (
                        f"CRITICAL: {_consecutive_black} consecutive scenes with NO media. "
                        f"All tiers, all providers, and all queries exhausted "
                        f"at scene {i+1}/{n_scenes}. Aborting to prevent black/blank video."
                    )
                    logger.error(error_msg)
                    raise RuntimeError(error_msg)

                asset = {
                    "path": None,
                    "type": "placeholder",
                    "duration": None,
                    "source": "placeholder",
                }
            else:
                _consecutive_black = 0
                self._record_asset_for_history(asset)

            # ── Fase 4b: observe the chosen asset (never discards here) ──
            # Covers non-stock paths (AI image, Pollo, direct providers) that do
            # not go through _try_download_best_candidate. The stock candidate
            # gate already recorded its path, so it is skipped (no duplicate).
            asset = self._visual_observe_chosen(asset, scene, i)
            # Fase 4b alerting: flag a scene left asset-less / on an image
            # fallback after enforce discarded candidates (observability only).
            self._track_visual_scene_outcome(i, asset)

            # ── Fase 0: structured decision log (observability only) ──
            self._asset_decision_record(
                scene_idx=i,
                scene=scene,
                asset=asset,
                query_used=scene.get("search_query_en", ""),
                score=_asset_score,
                reason=("placeholder" if asset.get("type") == "placeholder"
                        else "tier_selected"),
            )

            # ── Count for stats ───────────────────────────────
            atype = asset.get("type", "?")
            if atype == "video":
                video_ok += 1
            elif atype == "image":
                image_ok += 1
            else:
                placeholder += 1

            results[i] = asset

            # ── v14: progress callback (every ~10% of scenes) ──
            if progress_cb is not None and (i == 0 or i == n_scenes - 1
                    or (i + 1) % max(1, n_scenes // 10) == 0):
                try:
                    progress_cb(i + 1, n_scenes)
                except Exception:
                    pass

            # ── Global timeout: abort if media phase takes too long ──
            # Solo aborta si AÚN QUEDAN escenas por procesar. Si ya completamos
            # la última escena (i == n_scenes-1), el trabajo está hecho: abortar
            # por un timeout que se pasó durante la última imagen es un falso
            # negativo que tira horas de render (vídeo #2651: 112/112 escenas y
            # timeout a los 19342s sobre un límite de 19150s).
            elapsed = time.time() - _cb_phase_start
            if elapsed > _cb_phase_timeout:
                if not getattr(self, "_budget_degraded", False):
                    self._budget_degraded = True
                    logger.warning(
                        "Presupuesto de media excedido (%.0fs > %ss) en escena %d/%d — "
                        "modo degradado: se omiten tiers de IA para TERMINAR el vídeo "
                        "(en vez de abortar y perder el trabajo hecho).",
                        elapsed, _cb_phase_timeout, i + 1, n_scenes,
                    )
                # Techo DURO: solo se aborta si ni el modo degradado avanza
                # (evita un bucle infinito real).
                if elapsed > _cb_phase_timeout * 2 and i < n_scenes - 1:
                    error_msg = (
                        f"CRITICAL: Media phase timeout after {elapsed:.0f}s "
                        f"(hard limit={_cb_phase_timeout * 2}s). Processed {i+1}/{n_scenes} scenes. "
                        f"Aborting to prevent infinite retry loop."
                    )
                    logger.error(error_msg)
                    raise RuntimeError(error_msg)

            # Rate limiting
            if i < n_scenes - 1:
                time.sleep(0.3)

        video_pct = (video_ok / max(n_scenes, 1)) * 100
        logger.info(
            "Scene fetch complete: %d video, %d image, %d placeholder, %d pollo_ai "
            "(%.0f%% video)",
            video_ok, image_ok, placeholder, ai_used, video_pct,
        )

        # ── Phase 3: sync scene_ranges media_tipo with actual results ──
        for i in range(min(len(scenes), len(results))):
            actual_type = results[i].get("type", scenes[i].get("media_tipo", "imagen"))
            scenes[i]["media_tipo"] = actual_type
        logger.info("Scene ranges media_tipo synced with fetched assets")

        # ── Phase 4: second pass if video quota below minimum ─────
        min_video_pct = self._media_strategy.get("min_video_pct", 0)
        if min_video_pct > 0 and video_pct < min_video_pct:
            needed = max(0, round(min_video_pct / 100.0 * n_scenes) - video_ok)
            logger.info(
                "Video quota below minimum (%.0f%% < %.0f%%) — "
                "second pass targeting %d more video scenes",
                video_pct, min_video_pct, needed,
            )

            # Re-try image-assigned scenes that had video slots originally
            # (but failed), using generic fallback queries. Skip placeholder
            # and transition scenes.
            rescued = 0
            generic_queries = self._media_strategy.get("video_fallback_queries", [])
            for i, scene in enumerate(scenes):
                if rescued >= needed:
                    break
                if scene.get("is_transition"):
                    continue
                if results[i].get("type") != "image":
                    continue
                # Original intent was video (from video_scenes classification)
                if i not in video_scenes:
                    continue

                target_dur = scene.get("duration", 5)
                # ── Respect hard cap even during rescue pass ──
                if video_ok >= MAX_ABSOLUTE_VIDEOS:
                    logger.warning(
                        "Video rescue stopped: hard cap reached (%d videos)",
                        MAX_ABSOLUTE_VIDEOS,
                    )
                    break
                # Try each generic query in order
                for fbq in generic_queries:
                    if rescued >= needed:
                        break
                    retry = self._try_video_providers(fbq, target_dur)
                    if retry:
                        results[i] = retry
                        scenes[i]["media_tipo"] = "video"
                        video_ok += 1
                        image_ok -= 1
                        rescued += 1
                        self._record_asset_for_history(retry)
                        logger.info(
                            "Video rescue scene %d: %r → %s",
                            i + 1, fbq[:50], retry.get("source", "?"),
                        )
                        time.sleep(0.15)
                        break

            logger.info(
                "Second pass rescued %d video scenes (total video now: %d, %.0f%%)",
                rescued, video_ok, (video_ok / max(n_scenes, 1)) * 100,
            )

        # A video-priority scene can ultimately receive an image.  Reconcile
        # after every rescue attempt so actual image ranges never exceed the
        # image cap.  New subscenes get separate, deduplicated fetch requests;
        # a failed/duplicate request becomes a placeholder rather than reusing
        # the first image or shifting any following timestamp.
        scenes, results = self._reconcile_actual_image_fallbacks(
            scenes, results, self._fetch_distinct_image_for_expanded_scene,
        )
        # The reconcile can expand image scenes into N subscenes, replacing
        # ``scenes`` in place.  Recompute the denominator so the uniqueness /
        # placeholder gate below measures the REAL timeline length instead of
        # the pre-expansion count (a stale ``n_scenes`` under-counted missing
        # media and let a >30% placeholder cascade slip through to the render).
        n_scenes = len(scenes)
        results = results[:n_scenes]

        # ── Uniqueness gate: enough DISTINCT media for the timeline? ──
        # Mirrors the render-time "placeholder ratio" gate in video_editor:
        # if duplicate cache hits exhausted the unique image pool, the render
        # would reject the repeats, fall back to placeholders and abort after
        # ~1h of work (>30% black segments).  Fail fast HERE instead, while a
        # re-plan / re-fetch is still cheap and the operator gets a clear error.
        _unique_image_paths: set[str] = set()
        _dupe_images = 0
        _missing_files = 0
        for _a in results:
            if not isinstance(_a, dict) or not _a.get("path"):
                _missing_files += 1
                continue
            _sp = str(_a["path"])
            if _a.get("type") == "image":
                if _sp in _unique_image_paths:
                    _dupe_images += 1
                    logger.warning(
                        "Uniqueness gate: image %s already assigned to "
                        "another scene — render would reject it",
                        Path(_sp).name,
                    )
                _unique_image_paths.add(_sp)

        # NOTE: video files are legitimately reused across scenes via
        # offset-tracking (each scene takes a different segment), so only
        # IMAGE duplicates count as hard violations.  A scene with no file
        # at all (placeholder) is tolerated up to the same 30% limit the
        # render-time gate enforces.
        _placeholder_pct = _missing_files / max(n_scenes, 1) * 100
        if _dupe_images > 0 or _placeholder_pct > 30.0:
            if _dupe_images:
                _note = f" ({_dupe_images} duplicate image assignments)"
            else:
                _note = (
                    f" ({_missing_files}/{n_scenes} scenes without media "
                    f"— would exceed the 30%% placeholder limit at render)"
                )
            error_msg = (
                f"CRITICAL: media fetch produced insufficient DISTINCT media "
                f"for {n_scenes} scenes{_note}. Duplicate cache hits exhausted "
                f"the unique pool — aborting before render to prevent a "
                f"black-screen placeholder cascade."
            )
            logger.error(error_msg)
            raise RuntimeError(error_msg)
        # Fase 4a: advisory warning (never aborts) when the generic fallback
        # tier was used more than the configured cap allows.
        self._warn_generic_fallback()
        # Fase 4b: measure video coverage by SCREEN TIME (not just scene count)
        # and warn — never abort — when it stays below the configured target.
        self._report_video_time_target(scenes, results)
        # Fase 4b alerting: aggregated critical alerts when enforce rejected too
        # many candidates or left scenes without an asset. Fail-open.
        self._emit_visual_verify_alerts()
        return results

    def _report_video_time_target(
        self, scenes: list[dict], results: list[dict]
    ) -> float | None:
        """Log (and return) the % of total screen time covered by video assets.

        Fase 4b: `target_video_time_pct` is an *objective*, not a gate. The RAM
        governor (`MAX_ABSOLUTE_VIDEOS`) can legitimately cap long videos below
        the target; in that case this emits an informative warning only.
        """
        try:
            target = float(self._media_strategy.get("target_video_time_pct", 80))
        except (TypeError, ValueError):
            target = 80.0
        if target <= 0:
            self._last_video_time_pct = None
            return None
        total_dur = 0.0
        video_dur = 0.0
        for scene, asset in zip(scenes, results):
            try:
                dur = float(scene.get("duration", 0) or 0)
            except (TypeError, ValueError):
                dur = 0.0
            total_dur += dur
            if isinstance(asset, dict) and asset.get("type") == "video":
                video_dur += dur
        pct = (video_dur / total_dur * 100.0) if total_dur > 0 else 0.0
        self._last_video_time_pct = pct
        if pct + 1e-6 < target:
            logger.warning(
                "Video time target not met: %.0f%% < %.0f%% (target_video_time_pct) — "
                "images used as fallback; in long videos the RAM governor may cap "
                "video assets below the target for safety",
                pct, target,
            )
        else:
            logger.info(
                "Video time target met: %.0f%% (target %.0f%%)",
                pct, target,
            )
        return pct

    @staticmethod
    def _sync_asset_motion_duration(asset: dict | None, duration: float) -> None:
        """Make a still's motion plan match the FINAL rendered scene duration.

        Image-timing splits happen *after* P04 selection (and after the plan is
        created from the pre-split SceneSpec).  The plan's zoom/pan profile is
        still deterministic; only its duration field becomes stale.  Updating
        it here keeps the plan metadata truthful without changing the motion.
        """
        if not isinstance(asset, dict):
            return
        plan = asset.get("motion_plan")
        if not isinstance(plan, dict) or not plan:
            return
        try:
            final_duration = max(0.0, float(duration))
        except (TypeError, ValueError):
            return
        plan["duration"] = round(final_duration, 3)
        plan["duration_source"] = "final_scene_split"

    def _reconcile_actual_image_fallbacks(
        self,
        scenes: list[dict],
        assets: list[dict],
        fetch_distinct_image: callable,
    ) -> tuple[list[dict], list[dict]]:
        """Split overlong *actual* image scenes and obtain unique assets.

        The function mutates ``scenes`` in place because callers retain that
        list as the renderer's timing contract.  It only partitions a scene's
        own [start, end] range, therefore subsequent timestamps are unchanged.
        """
        from pipeline.scene_planner import ScenePlanner
        from pipeline.longform_visual.integration import is_semantic_scene

        planner = ScenePlanner(self._config)
        semantic_image_max = planner.limits("image")[1]

        expanded_scenes: list[dict] = []
        expanded_assets: list[dict] = []
        # Identity set shared by ALL parents in this video.  The render-time
        # dedup (video_editor._used_asset_paths) is global, so a per-parent
        # check was too weak: two different parents could each fetch the same
        # image and the render would reject the second one, degrading it to a
        # placeholder.  Track identities video-wide to fail fast at fetch time.
        video_identity_tokens: set[str] = set()
        for scene, asset in zip(scenes, assets):
            actual_type = asset.get("type") if asset else None
            duration = float(scene.get("duration", 0))
            if actual_type != "image":
                expanded_scenes.append(scene)
                expanded_assets.append(asset)
                continue

            # P02.2: a semantic fragment is an indivisible narrative/visual
            # identity.  A video→image fallback may change the resource type,
            # but it must NOT create extra scenes/requests for sub-intervals:
            # the fragment keeps its timeline, id, text and context.  The
            # existing soft-exception flag records an overlong image instead
            # of silently resplitting the narration.
            if is_semantic_scene(scene):
                scene = dict(scene)
                # The integration already set soft_exception from the
                # snapshot-authoritative limits.  Only provide a fallback when
                # a caller built the semantic scene manually without it.
                if "soft_exception" not in scene and duration > semantic_image_max + 1e-9:
                    scene["soft_exception"] = True
                self._sync_asset_motion_duration(asset, duration)
                expanded_scenes.append(scene)
                expanded_assets.append(asset)
                video_identity_tokens.update(self._asset_identity_tokens(asset))
                continue

            # Decide how many image scenes this narration region should become,
            # respecting the HARD minimum (never a flash below it) and preferring
            # the phase target. A soft exception keeps ONE scene when no valid
            # split exists — the original 6.01s→two×3.005s bug is gone.
            count, parts, soft_exception = planner.partition(
                duration, "image", scene.get("phase_id")
            )
            if count == 1:
                scene = dict(scene)
                scene["soft_exception"] = soft_exception
                if soft_exception:
                    logger.info(
                        "Image scene %.1fs kept as ONE scene (soft exception — "
                        "no split respects the hard minimum)",
                        duration,
                    )
                self._sync_asset_motion_duration(asset, duration)
                expanded_scenes.append(scene)
                expanded_assets.append(asset)
                video_identity_tokens.update(self._asset_identity_tokens(asset))
                continue

            parent_request = str(scene.get("media_request_id", "scene"))
            seen_identity_tokens = set(video_identity_tokens)
            seen_identity_tokens.update(self._asset_identity_tokens(asset))
            video_identity_tokens.update(seen_identity_tokens)
            sub_start = float(scene["start"])
            for index, part in enumerate(parts):
                subscene = dict(scene)
                subscene["start"] = sub_start
                subscene["end"] = sub_start + part
                subscene["duration"] = subscene["end"] - subscene["start"]
                subscene["media_tipo"] = "image"
                subscene["is_subscene"] = True
                subscene["soft_exception"] = False
                subscene["media_request_id"] = f"{parent_request}:image:{index}"
                sub_start = subscene["end"]
                if index == 0:
                    subasset = asset
                else:
                    subasset = fetch_distinct_image(subscene)
                    identity_tokens = self._asset_identity_tokens(subasset)
                    if not subasset or subasset.get("type") != "image" or (
                        identity_tokens & seen_identity_tokens
                    ):
                        subasset = {
                            "path": None,
                            "type": "placeholder",
                            "duration": None,
                            "source": "placeholder",
                        }
                    else:
                        seen_identity_tokens.update(identity_tokens)
                        video_identity_tokens.update(identity_tokens)
                # The renderer trims to the subscene duration; the plan must
                # say the same duration it will actually be rendered with.
                self._sync_asset_motion_duration(subasset, subscene["duration"])
                expanded_scenes.append(subscene)
                expanded_assets.append(subasset)

        # Always write back: a count==1 soft-exception also rebuilds the scene
        # (e.g. adds ``soft_exception``), even though the length is unchanged.
        # Unchanged scenes are appended as the same object, so references hold.
        scenes[:] = expanded_scenes
        if len(expanded_scenes) != len(assets) or any(
            s.get("soft_exception") for s in expanded_scenes
        ):
            logger.info(
                "Reconciled %d actual-media ranges to enforce image timing "
                "(%d scenes, %d assets)",
                len(expanded_scenes), len(scenes), len(expanded_assets),
            )
        return scenes, expanded_assets

    @staticmethod
    def _asset_identity_tokens(asset: dict | None) -> set[str]:
        """Return all stable identity tokens used to reject repeated images."""
        asset = asset or {}
        tokens: set[str] = set()
        for prefix, value in (
            ("path", asset.get("path")),
            ("url", asset.get("url") or asset.get("download_url")),
            ("content", asset.get("content_hash") or asset.get("id")),
        ):
            if value:
                tokens.add(f"{prefix}:{value}")
        return tokens

    def _fetch_distinct_image_for_expanded_scene(self, scene: dict) -> dict | None:
        """Fetch one additional image through normal per-video dedup tracking."""
        query_pool = self._build_query_pool(scene, self._theme_context)
        asset = self._fetch_asset_exhaustive(
            scene, query_pool, want_video=False,
            target_dur=scene["duration"], ctx=self._theme_context, force_images=True,
        )
        if asset and asset.get("type") == "image":
            self._record_asset_for_history(asset)
            return asset
        return None

    def fetch_single_image_urgent(self, query: str) -> dict | None:
        """Fetch ONE image urgently from any available provider.

        Used by the dynamic gap-fill system during video rendering when
        a scene runs out of pre-fetched assets. Checks against all
        dedup tracking sets (URLs, filenames, cross-video history)
        to prevent reusing assets already present in this or any
        previous video.

        Returns {type, path, source} dict or None if all providers fail.
        """
        import time
        # Defensive guard: _image_providers may be absent if __init__
        # was interrupted (e.g. race condition, hot-reload cascade).
        # Gracefully return None instead of crashing.
        _providers = getattr(self, '_image_providers', None)
        if not _providers:
            return None

        _urgent_set = getattr(self, '_urgent_used_urls', None)
        if _urgent_set is None:
            _urgent_set = set()
            self._urgent_used_urls = _urgent_set

        for provider in _providers:
            if not provider.available:
                continue
            try:
                candidates = provider.search(query, per_page=10)
                if not candidates:
                    continue
                for candidate in candidates:
                    url = getattr(candidate, 'url', '')
                    if not url:
                        continue
                    # --- Dedup: check all tracking sets ---
                    if url in _urgent_set:
                        continue
                    if url in self._used_image_urls:
                        continue
                    if url in self._used_asset_urls:
                        continue
                    img_id = str(getattr(candidate, 'id', ''))
                    source = getattr(provider, 'name', 'unknown')
                    if img_id:
                        predicted = f"output/images/{source}_{img_id}.jpg"
                        if predicted in self._used_filenames:
                            continue
                        # Also check cross-video dedup for this filename
                        if hasattr(self, '_cross_video_used_filenames') and predicted in self._cross_video_used_filenames:
                            continue

                    path = self._download_image(url, f"fill_{int(time.time())}.jpg")
                    if path and self._is_valid_image(path):
                        _urgent_set.add(url)
                        self._used_image_urls.add(url)
                        self._used_asset_urls.add(url)
                        # Record for cross-video dedup
                        self._record_asset_for_history({
                            "path": str(path),
                            "source": source,
                            "url": url,
                        })
                        return {
                            "type": "image",
                            "path": str(path),
                            "source": source,
                        }
            except Exception:
                continue
            time.sleep(0.1)  # rate-limit between providers
        return None

    # ── Pollo AI last resort ────────────────────────────────────

    def _try_pollo_scene(
        self,
        scene: dict | str,
        scene_idx: int = 0,
        total_scenes: int = 1,
        ctx=None,
    ) -> dict | None:
        """Invoke Pollo AI image generation as absolute last resort."""
        pollo = self._get_pollo_scene_gen()
        if pollo is None:
            return None

        # Accept the legacy query string for direct callers, but normalize it
        # into a scene so Pollo always uses the same concept/bible/style/seed
        # prompt assembly as Pollinations and Local SD.
        if isinstance(scene, str):
            scene = {"search_query_en": scene, "tipo": "desarrollo"}
        scene_tipo = scene.get("tipo", "desarrollo")
        if not scene.get("search_query_en") and not scene.get("texto"):
            # Build a minimal prompt from scene type if query is empty
            type_hints = {
                "hook": "dramatic cinematic opening scene dark atmosphere",
                "desarrollo": "atmospheric documentary b-roll storytelling",
                "climax": "intense dramatic peak moment tension climax",
                "reflexion": "contemplative peaceful atmospheric reflection",
                "cierre": "hopeful closing scene dawn light resolution",
            }
            scene = dict(scene)
            scene["search_query_en"] = type_hints.get(
                scene_tipo, "cinematic atmospheric scene 16:9"
            )

        prompt, _seed = self._build_ai_prompt(scene, scene_idx, total_scenes)
        self._ai_prompt_log[scene_idx] = prompt

        try:
            logger.info("Scene [%s]: invoking Pollo AI for %r", scene_tipo, prompt[:80])
            path = pollo.generate_scene_image(prompt, theme=ctx)
            if path and path.exists():
                # Same cache-duplicate guard as the AI image chain: the
                # scene generator caches by prompt hash and can return the
                # same file for repeated prompts.
                if self._is_asset_duplicate({"url": str(path)}):
                    logger.warning(
                        "Scene %d/%d: Pollo AI image %s already used in this "
                        "video (cache duplicate) — skipping",
                        scene_idx + 1, total_scenes, Path(path).name,
                    )
                    return None
                self._record_asset_used({"url": str(path)})
                return {
                    "path": path,
                    "type": "image",
                    "duration": None,
                    "source": "pollo_ai",
                }
        except Exception as exc:
            logger.warning("Pollo AI generation failed: %s", exc)

        return None

    # ── AI Image Chain (Phase 1) ─────────────────────────────────

    def _try_ai_image_chain(
        self,
        scene: dict,
        scene_idx: int,
        total_scenes: int,
    ) -> dict | None:
        """Try to generate an AI image for *scene* using the free providers.

        Provider order (from config ``ai_image_providers``):
          1. Pollinations.ai (fast, ~8 s, quality 7/10)
          2. Local SD 1.5   (slow, ~180 s, quality 6.5/10 — only if #1 fails)

        Each generation uses a coherent 4-layer prompt assembled by
        ``build_ai_prompt()``.  In Phase 1 only 3 layers are active
        (visual bible is ``None``).

        Returns an asset dict on success, or ``None`` if all providers
        (including Local SD) failed.
        """
        ai_providers_cfg = self._media_strategy.get("ai_image_providers", ["pollinations", "local_sd"])

        # Petición congelada una vez por escena (misma para todos los proveedores).
        prompt, negative, seed = self._build_ai_request(scene, scene_idx, total_scenes)
        # Record the full prompt for the verification report.
        self._ai_prompt_log[scene_idx] = prompt
        output_dir = Path(settings.OUTPUT_DIR) / "ai_images" / scene.get("tipo", "escena")
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"scene_{scene_idx:03d}_{hashlib.md5(prompt.encode()).hexdigest()[:10]}.jpg"

        for provider_key in ai_providers_cfg:
            provider = None
            provider_label = ""

            if provider_key == "pollinations" and self._pollinations is not None:
                if _pollinations_circuit_open():
                    logger.debug(
                        "Scene %d/%d: skipping pollinations (circuit open after 402)",
                        scene_idx + 1, total_scenes,
                    )
                    continue
                provider = self._pollinations
                provider_label = "pollinations"

            elif provider_key == "local_sd" and self._local_sd is not None:
                provider = self._local_sd
                provider_label = "local_sd"

            elif provider_key == "stable_horde" and self._stable_horde is not None:
                provider = self._stable_horde
                provider_label = "stable_horde"

            if provider is None:
                continue

            try:
                logger.info(
                    "Scene %d/%d [%s]: AI image via %s — prompt: %s",
                    scene_idx + 1, total_scenes,
                    scene.get("tipo", "?"),
                    provider_label,
                    prompt,
                )
                result_path = provider.generate(
                    prompt=prompt,
                    output_path=output_path,
                    seed=seed,
                    negative_prompt=negative,
                )
                if result_path and result_path.exists():
                    # ── Strict intra-video dedup (cache hits!) ──────────
                    # The provider caches by prompt hash; identical or
                    # truncated prompts return the SAME cached file. If we
                    # assign it to a second scene, the render-time "never
                    # repeat an image" invariant rejects it later → fallback
                    # chain → placeholder. Reject it HERE so the next
                    # provider/tier is tried while we still have options.
                    if self._is_asset_duplicate({"url": str(result_path)}):
                        logger.warning(
                            "Scene %d/%d: AI image %s already used in this "
                            "video (cache duplicate) — trying next provider",
                            scene_idx + 1, total_scenes,
                            Path(result_path).name,
                        )
                        continue
                    # Validate minimum quality (lenient for AI — they may be smaller
                    # than stock photos due to efficient encoding).
                    if not self._is_valid_ai_image(result_path):
                        logger.warning(
                            "AI image from %s failed validation, trying next provider",
                            provider_label,
                        )
                        continue

                    self._record_asset_used({"url": str(result_path)})
                    self._record_asset_for_history({
                        "path": str(result_path),
                        "source": f"ai_{provider_label}",
                    })
                    return {
                        "path": result_path,
                        "type": "image",
                        "duration": None,
                        "source": f"ai_{provider_label}",
                    }

            except Exception as exc:
                logger.warning(
                    "AI provider %s failed for scene %d: %s",
                    provider_label, scene_idx + 1, exc,
                )
                if provider_label == "pollinations" and _is_payment_required(exc):
                    cooldown = float(
                        self._media_strategy.get(
                            "ai_pollinations_break_cooldown_sec", 1800
                        ) or 1800
                    )
                    _trip_pollinations_breaker(cooldown)
                    logger.warning(
                        "Pollinations returned 402 (payment required) — circuit open "
                        "for %.0fs; using local_sd/stable_horde meanwhile", cooldown,
                    )
                continue  # next provider

        logger.warning(
            "Scene %d/%d: all AI providers exhausted — no image generated",
            scene_idx + 1, total_scenes,
        )
        return None

    def _build_ai_request(
        self,
        scene: dict,
        scene_idx: int,
        total_scenes: int,
    ) -> tuple[str, str, int | None]:
        """Petición IA congelada de una escena: ``(prompt, negative, seed)``.

        Centraliza lo que antes se calculaba inline en ``_try_ai_image_chain``
        para que la ruta local y la pre-generación distribuida (SuperServer)
        produzcan exactamente la misma petición.
        """
        prompt, seed = self._build_ai_prompt(scene, scene_idx, total_scenes)
        # Negative prompt: términos globales + forbidden_elements (anacronismos)
        # del theme extractor. La IA necesita verlos para no salirse de época.
        if self._coherence_engine is None:
            self._coherence_engine = VisualCoherenceEngine(self._config, self._visual_bible)
        negative = self._coherence_engine.build_negative_prompt_for_config(self._config)
        tc = self._theme_context
        if tc is not None and getattr(tc, "forbidden_elements", None):
            forbidden = [f for f in tc.forbidden_elements if f]
            if forbidden:
                negative = f"{negative}, {', '.join(forbidden)}"
        return prompt, negative, seed

    def _build_ai_prompt(
        self,
        scene: dict,
        scene_idx: int,
        total_scenes: int,
    ) -> tuple[str, int | None]:
        """Assemble the AI image prompt for a scene.

        Returns (prompt, seed).

        Layers (Phase 1 — visual bible is ``None``):
          1. **Style prefix** — from ``VisualCoherenceEngine``, modulated
             by the scene's position in the colour-temperature arc.
          2. **Visual context** — (Phase 3 only; empty in Phase 1).
          3. **Scene concept** — query or description from the scene dict.
          4. **Technical suffix** — aspect ratio, quality, density hints.

        The prompt is truncated to ~1000 characters to avoid overwhelming
        the model with verbosity while preserving style consistency.
        """
        # ── Ensure coherence engine ──────────────────────────
        if self._coherence_engine is None:
            self._coherence_engine = VisualCoherenceEngine(self._config, self._visual_bible)

        # ── Layer 1: Style (channel + colour arc) ────────────
        style = self._coherence_engine.get_scene_style(scene_idx, total_scenes)

        # ── Layer 2: Visual context (Phase 3; placeholder) ───
        context_parts: list[str] = []
        if self._visual_bible:
            vu = self._visual_bible.get("visual_universe", "")
            if vu:
                context_parts.append(vu)
            entity = self._visual_bible.get("central_entity", {})
            if entity.get("type") != "none" and scene_idx in entity.get("appears_in_scenes", []):
                context_parts.append(entity.get("master_description", ""))
                variation = entity.get("variation_by_scene", {}).get(str(scene_idx), "")
                if variation:
                    context_parts.append(variation)
            for elem in self._visual_bible.get("recurring_elements", [])[:3]:
                if elem:
                    context_parts.append(elem)
        # Temporal anchor from the theme extractor (era coherence across scenes)
        tc = self._theme_context
        if tc is not None:
            era = getattr(tc, "era_decade", "") or getattr(tc, "era", "")
            if era and era not in ("atemporal", "presente"):
                context_parts.append(era)
        context = ", ".join(p for p in context_parts if p)

        # ── Layer 3: Scene concept ────────────────────────────
        # When visual bible is available, use the per-scene visual_concept
        # (a metaphoric visual description, NOT a literal illustration).
        # Fall back to search_query_en or generic type hints otherwise.
        concept = ""
        if self._visual_bible:
            scene_map = self._visual_bible.get("scene_visual_map", [])
            if scene_idx < len(scene_map):
                vb_scene = scene_map[scene_idx]
                concept = vb_scene.get("visual_concept", "")
                # Add visual bridge from the previous scene
                if scene_idx > 0:
                    bridge = vb_scene.get("bridge_from_prev", "")
                    if bridge:
                        concept = f"{concept}, visual bridge: {bridge}"

                # Override density from visual bible if available
                vb_density = vb_scene.get("visual_density", "")
                if vb_density in ("simple", "balanced", "rich"):
                    density = vb_density

        if not concept:
            concept = scene.get("search_query_en", "") or scene.get("texto", "") or ""
        if not concept:
            type_hints = {
                "hook": "dramatic cinematic opening scene",
                "desarrollo": "atmospheric documentary b-roll",
                "climax": "intense dramatic peak moment",
                "reflexion": "contemplative peaceful scene",
                "cierre": "hopeful closing scene resolution",
            }
            concept = type_hints.get(scene.get("tipo", ""), "cinematic atmospheric scene")

        # Ground literal labels and abstract metaphors in observable staging
        # before handing the concept to an image model.  The scene marker and
        # existing coherence/dedup layers remain unchanged.
        from pipeline.cinematic_staging import build_scene_brief, sanitize_person_query
        grounded = build_scene_brief(scene.get("texto", ""), concept, self._theme_context)
        if grounded and grounded != concept.lower():
            concept = f"{concept}, {grounded}"
        concept = sanitize_person_query(concept)

        # Ensure uniqueness: EVERY scene prompt carries a stable scene marker.
        # Even when a visual bible concept exists, two scenes can receive the
        # same concept (LLM repetition / padded entries / empty search_query),
        # and identical prompts → identical Pollinations cache key → the SAME
        # cached image for both scenes. The marker is PREPENDED so it survives
        # the truncation below (which cuts `concept` from the END).
        concept = f"scene {scene_idx + 1}/{total_scenes}: {concept}"

        # ── Layer 4: Technical suffix ────────────────────────
        # Density may have been overridden by the visual bible above
        if "density" not in dir() or density is None:
            palabras = len(scene.get("texto", "").split())
            duracion = scene.get("duration", 5) or 1
            pps = palabras / duracion
            density = VisualCoherenceEngine.get_visual_density(pps)
        tech = VisualCoherenceEngine.build_tech_suffix(density)
        positive_exceptions = self._coherence_engine.build_positive_exceptions()

        # ── Assemble ─────────────────────────────────────────
        # Concept-first: the scene's subject leads the prompt so the
        # generated image tracks the narration. Style and visual context
        # are supporting layers appended AFTER the subject.
        parts = [concept]
        if positive_exceptions:
            parts.append(positive_exceptions)
        if context:
            parts.append(context)
        parts.append(style)
        parts.append(tech)
        prompt = ", ".join(p for p in parts if p)

        # Truncate to ~1000 chars while retaining the global impact treatment
        # and channel grade. They are the shared visual contract for every AI
        # provider; concept/context remain present but yield length first.
        # ⚠️ FIX: con el presupuesto de 500 chars, las configs de producción
        # (impact style largo + colour grade ≈ 460 + tech ≈ 190) dejaban
        # remaining=0 y DESCARTABAN el concepto de escena entero (prompt =
        # solo estilo+técnica) — las imágenes IA ignoraban la narración.
        # Subimos el tope a ~1000 (Pollo AI admite 2000; Pollinations acepta
        # prompts largos; Local SD corta por tokens CLIP igualmente) y
        # GARANTIZAMOS un suelo mínimo para el marcador + concepto, cortando
        # en límite de palabra limpio (nada de ", ," por cortes a mitad).
        if len(prompt) > 1000:
            protected_style = self._coherence_engine.impact_style_prefix
            overhead = 6 if context else 4  # ", " separators
            remaining = max(120, 997 - len(protected_style) - len(tech) - overhead)
            concept_budget = max(40, int(remaining * 0.65))
            context_budget = max(0, remaining - concept_budget)
            concept_lead = concept[:concept_budget]
            context_lead = context[:context_budget] if context else ""
            # Cut at clean word boundaries so "a, b, " never leaves "a, , c".
            if context_lead and context_budget < len(context) \
                    and context[context_budget] not in (" ", ","):
                context_lead = context_lead.rstrip().rsplit(" ", 1)[0]
            if concept_lead and concept_budget < len(concept) \
                    and concept[concept_budget] not in (" ", ","):
                concept_lead = concept_lead.rstrip().rsplit(" ", 1)[0]
            trim_parts = [concept_lead]
            if context_lead:
                trim_parts.append(context_lead)
            trim_parts.append(protected_style)
            trim_parts.append(tech)
            prompt = ", ".join(p for p in trim_parts if p)
            if len(prompt) > 1000:
                prompt = prompt[:997] + "..."

        # ── Seed (protagonist consistency — Phase 3) ─────────
        seed = None
        if self._visual_bible:
            entity = self._visual_bible.get("central_entity", {})
            if entity.get("type") != "none" and scene_idx in entity.get("appears_in_scenes", []):
                master = entity.get("master_description", "")
                video_id = getattr(self, "_video_id", 0)
                # Deterministic seed (hashlib, not Python's process-random
                # ``hash()``) so the same protagonist renders identically
                # across every scene where they appear.
                digest = hashlib.md5(
                    f"{master}|{video_id}".encode("utf-8")
                ).hexdigest()[:8]
                seed = int(digest, 16) % (2**31)

        return prompt, seed

    # ── Phase 2: Scene Classification & Tier System ───────────────

    def _classify_scenes(self, scenes: list[dict]) -> tuple[set[int], set[int], dict[int, str]]:
        """Classify every scene as ``video_priority``, ``stock_image_priority`` or ``ai_image``.

        **Video-priority criteria** (any one is sufficient):
          1. Scene type is ``hook`` or ``climax`` (always forced).
          2. Scene duration ≥ ``video_min_scene_duration``.  Fase 4b: scenes
             from the WHOLE runtime are eligible — position only decays their
             priority (with a floor), it never excludes them.

        Capped at ``video_scene_pct_max``% of total scenes (default 80) and, if
        ``video_scene_hard_cap`` > 0, by that absolute number.  Fase 4b sets
        ``video_scene_hard_cap=0`` (no fixed cap) so the RAM governor in
        ``fetch_for_script`` remains the only hard ceiling.  Scenes beyond the
        cap are reclassified as ``ai_image`` even if they meet the criteria.

        **Stock-image priority** (only if ``stock_image_pct`` > 0):
          Up to ``stock_image_pct``% of the remaining (non-video,
          non-transition) scenes try real stock images (Pixabay/Unsplash)
          before AI generation.  ``hook``/``climax`` are excluded — visual
          coherence matters most there, so they stay AI-first.

        Returns
        -------
        video_scenes : set[int]
            Indices of scenes that should try stock video first.
        stock_image_scenes : set[int]
            Indices of scenes that should try stock images first.
        scene_types : dict[int, str]
            ``"video_priority"``, ``"stock_image_priority"`` or ``"ai_image"``
            for every scene index.
        """
        n_scenes = len(scenes)
        if n_scenes == 0:
            return set(), set(), {}

        total_duration = sum(s.get("duration", 5) for s in scenes) or 1.0
        min_dur = self._media_strategy.get("video_min_scene_duration", 10)
        # Fase 4b: `video_first_half_pct` is a *preference* window, not a hard
        # filter — position decays the priority across the whole runtime.
        preferred_pct = self._media_strategy.get("video_first_half_pct", 40) / 100.0
        try:
            preferred_pct = min(max(float(preferred_pct), 0.0), 1.0)
        except (TypeError, ValueError):
            preferred_pct = 0.4
        max_pct = self._media_strategy.get("video_scene_pct_max", 80) / 100.0
        try:
            max_pct = min(max(float(max_pct), 0.0), 1.0)
        except (TypeError, ValueError):
            max_pct = 0.8
        try:
            hard_cap = int(self._media_strategy.get("video_scene_hard_cap", 0) or 0)
        except (TypeError, ValueError):
            hard_cap = 0
        max_video = round(max_pct * n_scenes)
        if hard_cap > 0:
            max_video = min(max_video, hard_cap)
        max_video = max(0, min(max_video, n_scenes))

        # C7 (Fase 8): hook/climax are the retention-critical beats. They only
        # receive STOCK VIDEO when the visual bible is available, so the clip
        # is grounded in the video's global visual direction. Without a bible
        # they fall back to AI images (coherent by construction).
        bible_gate = self._media_strategy.get("hook_climax_video_requires_bible", True)
        has_bible = bool(getattr(self, "_visual_bible", None))
        hook_video_blocked = bible_gate and not has_bible

        # Fase 4b: action/verb boost (reuses the Fase 4a vocabulary). Imported
        # lazily and fail-open so classification never breaks if it is missing.
        action_boost_enabled = bool(
            self._media_strategy.get("action_scene_boost", True)
        )
        _scene_has_action = None
        _derive_depiction_mode = None
        if action_boost_enabled:
            try:
                from pipeline.cinematic_staging import scene_has_action

                _scene_has_action = scene_has_action
            except Exception:
                _scene_has_action = None
            try:
                from pipeline.scene_context import derive_depiction_mode

                _derive_depiction_mode = derive_depiction_mode
            except Exception:
                _derive_depiction_mode = None

        # Build candidate list sorted by priority
        candidates: list[tuple[int, int]] = []  # (priority, idx) — higher = better
        cumulative = 0.0
        for idx, s in enumerate(scenes):
            dur = s.get("duration", 5)
            cumulative += dur
            pos_in_runtime = cumulative / total_duration
            tipo = s.get("tipo", "desarrollo")
            is_transition = s.get("is_transition", False)

            if is_transition:
                continue  # transitions never get video

            priority = 0

            # Hook / climax always candidates with top priority, UNLESS the
            # bible gate blocks stock video for them (C7).
            if tipo in ("hook", "climax"):
                priority = 0 if hook_video_blocked else 100
            # Fase 4b: ANY sufficiently long scene across the FULL runtime is a
            # candidate. Position only decays its priority (never excludes it).
            elif dur >= min_dur:
                if preferred_pct > 0 and pos_in_runtime <= preferred_pct:
                    # Gentle decay inside the preferred (first) window.
                    pos_factor = 1.0 - 0.5 * (pos_in_runtime / preferred_pct)
                else:
                    # Late scenes stay eligible: decay faster but with a floor
                    # so a strong action scene can still outrank weak early ones.
                    tail = (pos_in_runtime - preferred_pct) / max(
                        1e-6, 1.0 - preferred_pct
                    )
                    pos_factor = max(0.35, 0.5 * (1.0 - tail))
                dur_factor = min(1.0, dur / max(min_dur * 2, 20))
                priority = int(50 * (pos_factor * 0.6 + dur_factor * 0.4))
                if tipo == "desarrollo":
                    priority += 5  # slight boost for desarrollo over otros
                # Action/verb scenes are much more likely to have a good clip.
                if _scene_has_action is not None:
                    try:
                        if _scene_has_action(s):
                            priority += 25
                    except Exception:
                        pass
                if _derive_depiction_mode is not None:
                    try:
                        if _derive_depiction_mode(s) == "literal":
                            priority += 10
                    except Exception:
                        pass

            if priority > 0:
                candidates.append((priority, idx))

        # Sort by priority descending, take top up to max_video
        candidates.sort(key=lambda x: x[0], reverse=True)
        video_scenes: set[int] = {idx for _, idx in candidates[:max_video]}

        # ── Stock-image priority: X% of non-video scenes try real stock first ──
        stock_image_pct = self._media_strategy.get("stock_image_pct", 0) / 100.0
        stock_image_scenes: set[int] = set()
        if stock_image_pct > 0:
            max_stock_image = round(stock_image_pct * n_scenes)
            si_candidates: list[tuple[int, int]] = []  # (priority, idx)
            for idx, s in enumerate(scenes):
                if idx in video_scenes:
                    continue  # already video-priority
                if s.get("is_transition", False):
                    continue
                # Hook/climax stay AI-first (coherence matters most there).
                if s.get("tipo", "desarrollo") in ("hook", "climax"):
                    continue
                dur = s.get("duration", 5)
                # Prefer longer scenes (real photos look better with more
                # screen time) and desarrollo/reflexion scenes.
                tipo = s.get("tipo", "desarrollo")
                tipo_bonus = 20 if tipo in ("desarrollo", "reflexion") else 0
                si_candidates.append((int(min(dur, 15) * 5) + tipo_bonus, idx))
            si_candidates.sort(key=lambda x: x[0], reverse=True)
            stock_image_scenes = {idx for _, idx in si_candidates[:max_stock_image]}

        # Build type map
        scene_types: dict[int, str] = {}
        for idx in range(n_scenes):
            if idx in video_scenes:
                scene_types[idx] = "video_priority"
            elif idx in stock_image_scenes:
                scene_types[idx] = "stock_image_priority"
            else:
                scene_types[idx] = "ai_image"

        logger.info(
            "Scene classification: %d video-priority / %d stock-image-priority / "
            "%d ai-image (%d scenes total, hook/climax: %d, max cap: %d)",
            len(video_scenes), len(stock_image_scenes),
            n_scenes - len(video_scenes) - len(stock_image_scenes), n_scenes,
            sum(1 for i in video_scenes if scenes[i].get("tipo") in ("hook", "climax")),
            max_video,
        )
        return video_scenes, stock_image_scenes, scene_types

    def _fetch_with_ai_tiers(
        self,
        scene: dict,
        scene_idx: int,
        total_scenes: int,
        is_video_priority: bool,
        target_dur: float,
        ctx,
        ai_used: int,
        ai_max: int,
        ai_enabled: bool,
        force_images: bool = False,
        is_stock_image_priority: bool = False,
        scene_tier: str | None = None,
    ) -> tuple[dict | None, int, dict]:
        """Fetch a media asset for *scene* using the 5-tier chain.

        **Video-priority chain:**
          TIER 1 → Stock Video (exhaustive)
          TIER 2 → AI Image (Pollinations → Local SD)
          TIER 3 → Stock Image (Pixabay → Unsplash)
          TIER 4 → Pollo AI (credits, last resort)
          TIER 5 → Placeholder

        **Stock-image chain** (``is_stock_image_priority``):
          TIER 1 → Stock Image (Pixabay → Unsplash)
          TIER 2 → AI Image (Pollinations → Local SD)
          TIER 3 → Stock Video (exhaustive)
          TIER 4 → Pollo AI (credits, last resort)
          TIER 5 → Placeholder

        **AI-image chain:**
          TIER 1 → AI Image (Pollinations → Local SD)  ← coherence first
          TIER 2 → Stock Image (Pixabay → Unsplash)
          TIER 3 → Stock Video (exhaustive)
          TIER 4 → Pollo AI (credits, last resort)
          TIER 5 → Placeholder

        **``force_images``** (el gobernador de RAM alcanzó el cap de vídeo): NO
        se usa ningún tier de vídeo, pero tampoco se pone IA primero por
        defecto. ``scene_tier`` decide: las escenas que no eran AI-tier resuelven
        con stock de imagen (segundos) y solo las AI-tier conservan IA primero.
        Sin esto, ~110 escenas de stock se convertían en Stable Diffusion local
        (minutos cada una) al agotarse el cap de vídeo.

        Returns (asset, ai_used_updated, quality_info).

        *quality_info* is a dict with ``score``, ``provider``, ``resolution``,
        and ``query_attempt`` for ``_score_video_quality()``.  Empty dict
        if the asset is not a stock video.
        """
        quality_info: dict = {}
        scene["scene_idx"] = scene_idx
        query_pool = self._build_query_pool(scene, ctx, scene_idx=scene_idx)
        query_attempt = 0

        # ── P04 (opt-in): router-driven sourcing before the legacy tiers ──
        if getattr(self, "_p04_enabled", False):
            p04_asset = self._fetch_p04_asset(
                scene=scene,
                scene_idx=scene_idx,
                target_dur=target_dur,
                ctx=ctx,
                force_images=force_images,
            )
            if p04_asset is not None:
                return p04_asset, ai_used, quality_info

        # ── Choose tiers based on scene type ─────────────────
        if force_images:
            # El gobernador de RAM prohíbe más VÍDEO; NO implica "IA primero".
            # Antes, toda escena con `force_images` caía al `else` → IA primero, y
            # en el incidente oct 2026 eso convirtió ~110 escenas de stock en
            # generaciones locales de Stable Diffusion (minutos por imagen),
            # alargando el vídeo ~10 h. Las escenas que no eran AI-tier resuelven
            # con stock de imagen en segundos.
            if scene_tier == "ai":
                tiers = ["ai_image", "stock_image", "pollo_ai", "placeholder"]
            else:
                tiers = ["stock_image", "ai_image", "pollo_ai", "placeholder"]
        elif is_video_priority:
            tiers = ["stock_video", "ai_image", "stock_image", "pollo_ai", "placeholder"]
        elif is_stock_image_priority:
            tiers = ["stock_image", "ai_image", "stock_video", "pollo_ai", "placeholder"]
        else:
            tiers = ["ai_image", "stock_image", "stock_video", "pollo_ai", "placeholder"]

        # ── P04.2 (long-form): imagen de stock con paneo ANTES que la IA ──
        # Orden aprobado: mejor vídeo → imagen de stock (con paneo/Ken Burns)
        # → generación gratuita (local_sd en la flota) → Pollo → placeholder.
        # El orden legacy ponía la IA antes que el stock, lo que convertía
        # cientos de escenas en imágenes de Stable Diffusion (minutos cada una).
        if self._stock_before_ai_active():
            tiers = _prioritize_stock_before_ai(tiers)

        for tier in tiers:
            if tier == "stock_video":
                # Exhaustive search across all video providers
                asset = self._try_stock_video_tier(scene, query_pool, target_dur, ctx)
                if asset:
                    # Capture quality metadata for scoring
                    quality_info = {
                        "score": None,  # computed later by caller
                        "provider": asset.get("source", "unknown"),
                        "resolution": asset.get("resolution", "unknown"),
                        "query_attempt": 1,  # _try_stock_video_tier tracks internally
                    }
                    return asset, ai_used, quality_info

            elif (tier == "ai_image" and self._ai_image_primary
                  and not getattr(self, "_budget_degraded", False)):
                # Fase 7: en modo degradado se OMITE la IA (Local SD ~300s/imagen)
                # para que las escenas restantes resuelvan con stock y el vídeo
                # termine en tiempo acotado.
                asset = self._try_ai_image_chain(scene, scene_idx, total_scenes)
                if asset:
                    return asset, ai_used, quality_info

            elif tier == "stock_image":
                # Fall back to image-only providers (no video fallback)
                query_pool = self._build_query_pool(scene, ctx)
                asset = self._fetch_asset_exhaustive(
                    scene, query_pool, want_video=False,
                    target_dur=target_dur, ctx=ctx, force_images=True,
                )
                if asset:
                    return asset, ai_used, quality_info

            elif tier == "pollo_ai":
                if ai_enabled and ai_used < ai_max:
                    logger.info(
                        "Scene %d/%d: tier 4 — Pollo AI rescue (%d/%d)",
                        scene_idx + 1, total_scenes, ai_used + 1, ai_max,
                    )
                    pollo_asset = self._try_pollo_scene(
                        scene, scene_idx, total_scenes, ctx
                    )
                    if pollo_asset:
                        ai_used += 1
                        return pollo_asset, ai_used, quality_info

            elif tier == "placeholder":
                return None, ai_used, quality_info

        return None, ai_used, quality_info

    def _try_stock_video_tier(
        self,
        scene: dict,
        query_pool: list[str],
        target_dur: float,
        ctx,
    ) -> dict | None:
        """Exhaustive stock video search across all providers and queries.

        Uses the same `_fetch_asset_exhaustive` with video priority,
        but also captures resolution metadata for quality scoring.

        P04.1: when the isolated joint-video route is explicitly enabled for
        THIS long-form job, it replaces only this stock-video tier.  Images,
        AI, Pollo and shorts keep their untouched paths, and with the flag off
        this method is byte-equivalent to the legacy call below.
        """
        if self._joint_video_route_active():
            return self._try_joint_video_route(scene, query_pool, target_dur, ctx)
        return self._fetch_asset_exhaustive(
            scene, query_pool, want_video=True,
            target_dur=target_dur, ctx=ctx, force_images=False,
        )

    # ── P04.1: isolated joint video evaluation (long-form opt-in) ──

    def _stock_before_ai_active(self) -> bool:
        """P04.2: imagen de stock (con paneo) antes que la IA, solo long-form.

        Se activa con el snapshot visual de long-form (``longform_visual_optin``)
        y se puede desactivar con ``longform_visual_stock_before_ai=false``.
        """
        snapshot = getattr(self, "_visual_snapshot", None)
        if not getattr(snapshot, "enabled", False):
            return False
        strategy = getattr(self, "_media_strategy", None) or {}
        if isinstance(strategy, dict):
            val = strategy.get("longform_visual_stock_before_ai", True)
            if isinstance(val, str):
                return val.strip().lower() not in ("0", "false", "no", "off", "")
            return bool(val)
        return True

    def _joint_video_route_active(self) -> bool:
        """True only for an explicitly enabled long-form job."""

        config = getattr(self, "_joint_video_config", None)
        if config is None or not getattr(config, "enabled", False):
            return False
        snapshot = getattr(self, "_visual_snapshot", None)
        return bool(getattr(snapshot, "enabled", False))

    def _joint_video_provider_map(self) -> dict:
        """Return the configured video providers, dynamically resolved."""

        mapping: dict = {}
        for provider in self.video_providers or []:
            name = getattr(provider, "name", "")
            if name:
                mapping[str(name)] = provider
        return mapping

    @staticmethod
    def _joint_video_candidate_dict(asset, provider_name: str) -> dict:
        """Convert a provider ``VideoAsset`` into the legacy candidate shape.

        Mirrors ``_search_video_provider_page`` so normalisation receives the
        same metadata fields the legacy/semantic paths use.  No extra request
        is made and no complete video is downloaded here.

        Declared ``resolution`` is carried as ``width``/``height`` so the
        existing declared-size filter can veto low-resolution candidates
        *before* they become eligible, without downloading the clip.
        """

        resolution = getattr(asset, "resolution", None) or ()
        width = resolution[0] if len(resolution) >= 2 else None
        height = resolution[1] if len(resolution) >= 2 else None
        return {
            "id": "",
            "_asset_obj": asset,
            "url": getattr(asset, "url", ""),
            "type": "video",
            "duration": getattr(asset, "duration", None),
            "width": width,
            "height": height,
            "source": provider_name,
            "provider": provider_name,
            "title": getattr(asset, "title", ""),
            "tags": getattr(asset, "tags", []) or [],
            "page_url": getattr(asset, "page_url", ""),
            "thumbnail_url": getattr(asset, "thumbnail_url", "") or "",
            "preview_url": getattr(asset, "preview_url", "") or "",
            "preview_type": getattr(asset, "preview_type", "") or "",
            "preview_width": getattr(asset, "preview_width", None),
            "preview_height": getattr(asset, "preview_height", None),
            "preview_duration": getattr(asset, "preview_duration", None),
            "visual_source": getattr(asset, "visual_source", "") or "",
            "preview_status": getattr(asset, "preview_status", "") or "",
        }

    def _try_joint_video_route(
        self,
        scene: dict,
        query_pool: list[str],
        target_dur: float,
        ctx,
    ) -> dict | None:
        """Run the isolated P04.1 video step for one long-form scene.

        The route returns ``None`` for every non-selected outcome (no eligible
        candidate, partial search, pending mandatory search, download failure).
        It deliberately does NOT call the legacy first-success-wins video
        search afterwards: that would bypass the joint comparison the flag
        exists to enforce.  The caller continues with the next approved tier
        (image/AI) only when no authoritative video was selected.
        """

        from pipeline.longform_visual.video_joint_evaluation import (
            ProviderPage,
            ProviderUnavailableError,
            evaluate_video_candidates,
        )

        config = self._joint_video_config
        mapping = self._joint_video_provider_map()
        provider_names = list(mapping.keys())
        unavailable = {
            name for name in provider_names
            if (
                name in getattr(self, "_vp_disabled", set())
                or getattr(mapping[name], "available", True) is False
            )
        }

        min_dur = max(float(target_dur or 5.0) * 0.8, 1.0)
        max_dur = float(target_dur or 5.0) * 4.0

        def _search_page(provider: str, query: str, page: int, per_page: int):
            provider_obj = mapping.get(provider)
            if provider_obj is None:
                raise ProviderUnavailableError("provider_not_configured")
            if provider in unavailable:
                raise ProviderUnavailableError("provider_disabled_or_unavailable")
            try:
                page_result = provider_obj.search_page(
                    query, min_dur, max_dur, page=page, per_page=per_page,
                )
            except Exception:
                raise
            if page_result is None:
                return ProviderPage([], 0, per_page)
            assets = list(getattr(page_result, "assets", []) or [])
            return ProviderPage(
                candidates=[
                    self._joint_video_candidate_dict(asset, provider)
                    for asset in assets
                ],
                total_available=int(getattr(page_result, "total_available", 0) or 0),
                per_page=int(getattr(page_result, "per_page", per_page) or per_page),
            )

        scene_context = self._enrich_with_intent(
            self._scene_context(scene, scene.get("scene_idx", 0)), scene
        )
        self._last_scene_context = scene_context

        def _filter_reason(candidate):
            raw = dict(getattr(candidate, "raw_candidate", None) or {})
            if not raw:
                raw = {
                    "id": candidate.provider_asset_id,
                    "url": candidate.asset_url,
                    "download_url": candidate.download_url,
                    "page_url": candidate.page_url,
                    "source": candidate.provider,
                    "provider": candidate.provider,
                    "type": "video",
                }
            try:
                if self._is_asset_duplicate(raw):
                    return "duplicate_asset_in_generation_or_history"
            except Exception:
                pass
            try:
                if self._is_anachronistic_for_scene(raw, ctx, scene_context):
                    return "anachronism"
            except Exception:
                pass
            return ""

        def _download(candidate):
            provider_obj = mapping.get(candidate.provider)
            if provider_obj is None:
                return None
            raw = dict(getattr(candidate, "raw_candidate", None) or {})
            if not raw:
                raw = {
                    "id": candidate.provider_asset_id,
                    "url": candidate.asset_url,
                    "download_url": candidate.download_url,
                    "page_url": candidate.page_url,
                    "source": candidate.provider,
                    "provider": candidate.provider,
                    "type": "video",
                }
            asset = self._download_candidate(provider_obj, raw)
            if not asset or not asset.get("path"):
                return None
            if not self._visual_candidate_ok(
                asset, scene, float(target_dur or 5.0),
            ):
                return None
            try:
                if self._is_asset_duplicate(raw):
                    return None
            except Exception:
                pass
            self._record_asset_used(raw)
            self._record_asset_for_history(asset)
            asset.update({
                "provider": candidate.provider,
                "provider_asset_id": candidate.provider_asset_id,
                "page_url": candidate.page_url,
                "thumbnail_url": candidate.thumbnail_url,
                "preview_url": candidate.preview_url,
                "query": candidate.query,
            })
            return asset

        def _validate(asset, candidate) -> bool:
            if asset.get("type") != "video":
                return False
            duration = asset.get("duration")
            if duration is None:
                duration = candidate.duration
            if duration is not None:
                try:
                    value = float(duration)
                except (TypeError, ValueError):
                    value = 0.0
                if value > 0 and (value < min_dur or value > max_dur):
                    return False
            return True

        spec = self._scene_spec_for(scene, scene_idx=scene.get("scene_idx", 0))
        scene["joint_video_route"] = "p04.1"
        try:
            result = evaluate_video_candidates(
                scene_spec=spec,
                queries=query_pool,
                providers=provider_names,
                config=config,
                search_page=_search_page,
                unavailable_providers=unavailable,
                filter_reason=_filter_reason,
                download=_download,
                validate=_validate,
            )
        except Exception as exc:  # fail-closed to the next approved tier
            logger.warning("P04.1 joint video evaluation failed: %s", exc)
            scene["joint_video_status"] = "search_failed_recovery_required"
            self._last_joint_video_result = None
            return None

        self._last_joint_video_result = result
        scene["joint_video_status"] = result.outcome
        scene["joint_video_search_complete"] = bool(result.search_complete)
        scene["joint_video_providers_queried"] = list(result.providers_queried)
        scene["joint_video_pending_providers"] = list(result.pending_providers)
        scene["joint_video_partial_reasons"] = list(result.partial_reasons)
        scene["joint_video_candidates"] = int(result.candidates_evaluated)
        scene["joint_video_eligible"] = int(result.candidates_eligible)
        if result.selected_score is not None:
            scene["joint_video_selected_score"] = round(
                float(result.selected_score), 6,
            )
        if result.best_candidate is not None:
            scene["joint_video_best_provider"] = result.best_candidate.provider
        logger.info(
            "P04.1 scene %s video step: outcome=%s complete=%s "
            "queried=%s candidates=%d eligible=%d",
            scene.get("scene_idx", "-"), result.outcome,
            result.search_complete, ",".join(result.providers_queried) or "-",
            result.candidates_evaluated, result.candidates_eligible,
        )
        if result.outcome != "video_eligible_selected" or not result.selected:
            return None
        asset = dict(result.selected)
        asset["selector"] = "p04.1_joint_video"
        asset["joint_video_outcome"] = result.outcome
        asset["joint_video_score"] = result.selected_score
        asset["joint_video_candidate"] = (
            result.selected_candidate.to_dict()
            if result.selected_candidate is not None else None
        )
        return asset


    def _score_video_quality(
        self,
        provider_name: str,
        resolution: str,
        target_dur: float,
        actual_dur: float | None,
        queries_tried: int,
    ) -> float:
        """Score a video asset's quality from 0.0 to 1.0 using proxy signals.

        Components (weight):
          - **Provider tier** (0.30): pexels=0.30, pixabay=0.25, mixkit=0.20,
            coverr=0.15, youtube_cc=0.10.
          - **Resolution** (0.20): 2160p=0.20, 1080p=0.18, 720p=0.12, <720p=0.06.
          - **Duration match** (0.25): ratio in [0.8, 1.5]=0.25, [0.5, 2.0]=0.15, else=0.05.
          - **Query efficiency** (0.25): found in 1st query=0.25, 2nd-3rd=0.18, 4th+=0.10,
            fallback=0.05.

        Parameters
        ----------
        provider_name:
            Source string, e.g. ``"pexels"``, ``"pixabay"``, ``"youtube_cc"``.
        resolution:
            Resolution string like ``"1080p"``, ``"720p"``, ``"2160p"``.
        target_dur:
            Ideal duration in seconds (the scene's target).
        actual_dur:
            Actual duration of the downloaded clip, or ``None`` if unknown.
        queries_tried:
            How many query variations were exhausted before finding this asset
            (1 = first query worked, 2 = second query, etc.).
        """
        score = 0.0

        # ── Provider tier ─────────────────────────────────────
        provider_scores = {
            "pexels": 0.30, "pixabay": 0.25, "mixkit": 0.20,
            "coverr": 0.15, "youtube_cc": 0.10,
        }
        score += provider_scores.get(provider_name, 0.10)

        # ── Resolution ────────────────────────────────────────
        res = resolution.lower()
        if "2160" in res or "4k" in res:
            score += 0.20
        elif "1080" in res:
            score += 0.18
        elif "720" in res:
            score += 0.12
        elif "480" in res:
            score += 0.06
        else:
            score += 0.10  # unknown — be neutral

        # ── Duration match ────────────────────────────────────
        if actual_dur and target_dur > 0:
            ratio = actual_dur / target_dur
            if 0.8 <= ratio <= 1.5:
                score += 0.25
            elif 0.5 <= ratio <= 2.0:
                score += 0.15
            else:
                score += 0.05
        else:
            score += 0.10  # unknown duration

        # ── Query efficiency ──────────────────────────────────
        if queries_tried <= 1:
            score += 0.25
        elif queries_tried <= 3:
            score += 0.18
        elif queries_tried <= 6:
            score += 0.10
        else:
            score += 0.05

        return min(score, 1.0)

    def _should_continue_video_search(
        self, videos_found: int, n_scenes: int
    ) -> bool:
        """Decide whether to keep searching for stock videos.

        Rules:
          - videos_found < min% minimum → always continue.
          - videos_found ≥ max% maximum (or the optional hard cap) → stop.
          - Between min% and max% → continue only if average quality ≥ threshold.

        Fase 4b: ``video_scene_pct_max`` defaults to 80 and
        ``video_scene_hard_cap=0`` means "no fixed cap", so the search keeps
        going up to the target share (image fallback handles unsuitable clips).
        """
        min_pct = self._media_strategy.get("video_scene_pct_min", 20) / 100.0
        max_pct = self._media_strategy.get("video_scene_pct_max", 80) / 100.0
        try:
            hard_cap = int(self._media_strategy.get("video_scene_hard_cap", 0) or 0)
        except (TypeError, ValueError):
            hard_cap = 0
        threshold = self._media_strategy.get("video_quality_threshold", 0.5)

        min_videos = max(1, round(min_pct * n_scenes))
        max_videos = round(max_pct * n_scenes)
        if hard_cap > 0:
            max_videos = min(max_videos, hard_cap)
        max_videos = max(min_videos, min(max_videos, n_scenes))

        if videos_found < min_videos:
            return True   # haven't reached the minimum yet

        if videos_found >= max_videos:
            return False  # already at the max / hard cap

        # Between min and max — check average quality
        if self._video_quality_scores:
            avg = sum(self._video_quality_scores) / len(self._video_quality_scores)
            return avg >= threshold

        return True  # no quality data yet → continue

    # ── Internal: multi-provider video chain ──────────────────────

    def _try_video_providers(
        self,
        query: str,
        target_dur: float,
        skip_urls: set[str] | None = None,
    ) -> dict | None:
        """Try each video provider in priority order with a fallback chain.

        Chain:
        1. Exact query → all providers
        2. Simplified query (first 3-4 keywords) → retry all providers  
        3. Generic fallback queries (from MEDIA_STRATEGY or type-based) → retry
        4. YouTube CC with liberal license (no CC filter) as absolute last resort

        Args:
            skip_urls: Set of asset URLs to skip for deduplication.
                       Pass ``None`` to disable dedup (sub-scene fallback).
                       Default is ``self._used_asset_urls`` (full dedup).

        Returns:
            Asset info dict on success, or None if every attempt fails.
        """
        if not self.video_providers:
            return None

        # Use global dedup set if no explicit skip_urls provided
        if skip_urls is None:
            skip_urls = self._used_asset_urls

        # Scene-appropriate duration window
        min_dur = max(target_dur * 0.8, 1.0)   # at least 1s (safety floor)
        max_dur = target_dur * 4.0              # wider window for Mixkit compatibility

        # ── Attempt 1: exact query ───────────────────────────
        result = self._try_all_video_providers(query, min_dur, max_dur, skip_urls=skip_urls)
        if result:
            return result

        # ── v9: retry with query variation if all videos were deduped ─
        for var_attempt in range(2):
            var_query = self._query_variation(query, var_attempt)
            if var_query == query:
                continue
            logger.info("Video fallback: dedup exhausted — varied query %r", var_query[:80])
            result = self._try_all_video_providers(var_query, min_dur, max_dur, skip_urls=skip_urls)
            if result:
                return result

        # ── Attempt 2: simplified query ──────────────────────
        simple_query = self._simplify_query(query)
        if simple_query and simple_query != query:
            logger.info("Video fallback: trying simplified query %r", simple_query)
            result = self._try_all_video_providers(simple_query, min_dur, max_dur, skip_urls=skip_urls)
            if result:
                return result

        # ── Attempt 3: generic fallback queries ──────────────
        fallback_queries = self._media_strategy.get("video_fallback_queries", [])
        for fb_query in fallback_queries:
            logger.info("Video fallback: trying generic query %r", fb_query[:60])
            result = self._try_all_video_providers(fb_query, min_dur, max_dur, skip_urls=skip_urls)
            if result:
                return result

        # ── Attempt 4: YouTube CC with liberal license ───────
        # As absolute last resort, relax the CC requirement and
        # search YouTube broadly (no "creative commons" filter).
        for provider in self.video_providers:
            pname = getattr(provider, "name", "")
            if pname != "youtube_cc":
                continue
            if pname in self._vp_disabled or pname in self._scene_tried_providers:
                continue
            try:
                asset = provider.search(query, min_dur, max_dur, liberal_license=True)
                if asset is None:
                    continue
                if skip_urls is not None and asset.url in skip_urls:
                    continue
                if skip_urls is not None:
                    skip_urls.add(asset.url)
                self._used_asset_urls.add(asset.url)
                logger.info("Video found via youtube_cc (liberal): dur=%.1fs", asset.duration)
                path = self._download_video_asset(asset, provider)
                if path:
                    return {
                        "path": path,
                        "type": "video",
                        "duration": asset.duration,
                        "source": "youtube_cc_liberal",
                    }
            except Exception as exc:
                self._vp_hard_fail.add(pname)
                self._vp_disabled.add(pname)
                logger.warning(
                    "Circuit breaker [hard]: youtube_cc disabled — %s", exc)

        return None

    def _try_all_video_providers(
        self,
        query: str,
        min_dur: float,
        max_dur: float,
        skip_urls: set[str] | None = None,
    ) -> dict | None:
        """Try every video provider in priority order with the given query.

        Args:
            skip_urls: Set of asset URLs to skip for deduplication.
                       Pass ``None`` to disable dedup entirely (sub-scene fallback).

        Circuit breaker (2-tier):
            Tier 1 — Hard failures (network errors, 404, DNS failures): provider
                     disabled IMMEDIATELY for entire phase with no retries.
            Tier 2 — Soft failures (search returns None / no results): provider
                     skipped for THIS scene only (won't retry on subsequent
                     query levels). After 5 distinct-scene soft failures,
                     provider gets globally disabled for the phase.
        """
        if not query or not self.video_providers:
            return None

        for provider in self.video_providers:
            pname = getattr(provider, "name", str(provider))

            # ── Skip if disabled or already tried for this scene ──
            if pname in self._vp_disabled:
                continue
            if pname in self._scene_tried_providers:
                continue

            try:
                asset = provider.search(query, min_dur, max_dur)
                if asset is None:
                    # ── Soft failure: no results ──────────────
                    logger.debug("Provider %s: no results for query %r", pname, query[:60])
                    self._scene_tried_providers.add(pname)
                    continue

                # ── Deduplication check ─────────────────────
                if skip_urls is not None and asset.url in skip_urls:
                    logger.debug("Asset URL already used, skipping: %s", asset.url[:80])
                    self._scene_tried_providers.add(pname)
                    continue

                # ── Cross-video dedup check (v9) ────────────
                # Compute the filename this asset would produce and
                # skip if it was used by ANY previous video.
                url_hash = hashlib.md5(asset.url.encode()).hexdigest()[:12]
                predicted_filename = f"output/video_clips/{pname}_{url_hash}.mp4"
                if predicted_filename in self._cross_video_used_filenames:
                    logger.info(
                        "Video %s_%s: already used in previous video — skipping",
                        pname, url_hash,
                    )
                    self._scene_tried_providers.add(pname)
                    continue

                if skip_urls is not None:
                    skip_urls.add(asset.url)
                self._used_asset_urls.add(asset.url)

                logger.info("Video found via %s: dur=%.1fs url=%s",
                             provider.name, asset.duration, asset.url[:80])

                # ── Download the video clip ──────────────────
                path = self._download_video_asset(asset, provider)
                if path:
                    return {
                        "path": path,
                        "type": "video",
                        "duration": asset.duration,
                        "source": f"{provider.name}",
                    }

                # Download failed: treat as soft failure for this scene
                logger.warning("Provider %s: found video but download failed", provider.name)
                self._scene_tried_providers.add(pname)

            except Exception as exc:
                # ── Hard failure: network/404/DNS → instant global disable ──
                self._vp_hard_fail.add(pname)
                self._vp_disabled.add(pname)
                logger.warning(
                    "Circuit breaker [hard]: %s disabled for phase — %s: %s",
                    pname, type(exc).__name__, exc)

        # ── After loop: escalate soft failures to global if threshold hit ──
        # Track distinct-scene soft failures for each provider that was tried
        # and failed this round (added to _scene_tried_providers).
        # This runs once per _try_all_video_providers call, not per provider,
        # to avoid over-counting from the same scene.
        newly_failed = self._scene_tried_providers - self._vp_disabled
        for pname in newly_failed:
            count = self._vp_soft_fail_scenes.get(pname, 0) + 1
            self._vp_soft_fail_scenes[pname] = count
            if count >= 5:
                self._vp_disabled.add(pname)
                logger.warning(
                    "Circuit breaker [soft]: %s failed 5 distinct scenes — "
                    "disabled for remaining phase", pname)

        return None

        all_used = True  # Track if every provider returned an already-used asset
        
        for provider in self.video_providers:
            pname = getattr(provider, "name", str(provider))
            
            # ── Circuit breaker: skip disabled providers ──
            if pname in self._vp_disabled:
                continue
                
            try:
                # Use strict CC for normal searches (not liberal)
                asset = provider.search(query, min_dur, max_dur)
                if asset is None:
                    self._vp_fail_streak[pname] = self._vp_fail_streak.get(pname, 0) + 1
                    if self._vp_fail_streak[pname] >= 3:
                        self._vp_disabled.add(pname)
                        logger.warning(
                            "Circuit breaker: %s failed 3 times — disabled for this phase", pname)
                    continue
                
                # Reset streak on any successful find
                self._vp_fail_streak[pname] = 0

                # ── Deduplication check ─────────────────────────
                if skip_urls is not None and asset.url in skip_urls:
                    logger.info("Asset URL already used this script, skipping: %s", asset.url[:80])
                    all_used = True  # At least one provider found a result (even if duplicate)
                    continue
                if skip_urls is not None:
                    skip_urls.add(asset.url)
                self._used_asset_urls.add(asset.url)

                logger.info("Video found via %s: dur=%.1fs url=%s",
                             provider.name, asset.duration, asset.url[:80])

                # ── Download the video clip ──────────────────────
                path = self._download_video_asset(asset, provider)
                if path:
                    return {
                        "path": path,
                        "type": "video",
                        "duration": asset.duration,
                        "source": f"{provider.name}",
                    }

                logger.warning("Provider %s: found video but download failed", provider.name)

            except Exception as exc:
                self._vp_fail_streak[pname] = self._vp_fail_streak.get(pname, 0) + 1
                logger.warning("Provider %s failed: %s", provider.name, exc)
                if self._vp_fail_streak[pname] >= 3:
                    self._vp_disabled.add(pname)
                    logger.warning(
                        "Circuit breaker: %s failed 3 times — disabled for this phase", pname)
                continue

        return None

        for provider in self.video_providers:
            try:
                # Use strict CC for normal searches (not liberal)
                asset = provider.search(query, min_dur, max_dur)
                if asset is None:
                    continue

                # ── Deduplication check ─────────────────────────
                if skip_urls is not None and asset.url in skip_urls:
                    logger.info("Asset URL already used this script, skipping: %s", asset.url[:80])
                    continue
                if skip_urls is not None:
                    skip_urls.add(asset.url)
                self._used_asset_urls.add(asset.url)

                logger.info("Video found via %s: dur=%.1fs url=%s",
                             provider.name, asset.duration, asset.url[:80])

                # ── Download the video clip ──────────────────────
                path = self._download_video_asset(asset, provider)
                if path:
                    return {
                        "path": path,
                        "type": "video",
                        "duration": asset.duration,
                        "source": f"{provider.name}",
                    }

                logger.warning("Provider %s: found video but download failed", provider.name)

            except Exception as exc:
                logger.warning("Provider %s failed: %s", provider.name, exc)
                continue

        return None

    def _download_video_asset(self, asset: VideoAsset, provider) -> Path | None:
        """Download a VideoAsset using the provider's download method.

        Falls back to direct HTTP download if the provider download raises
        an exception.  Validates the downloaded file to avoid caching HTML
        pages as video files (e.g. when a provider sets ``url`` to a page
        URL instead of a CDN link).
        """
        url_hash = hashlib.md5(asset.url.encode()).hexdigest()[:12]

        # ── Phase 1: direct HTTP download (fast, handles most CDNs) ──
        filename = f"{provider.name}_{url_hash}.mp4"
        path = self._download_video(asset.url, filename)
        if path and self._is_valid_video(path):
            # ── Duration validation: compare real vs claimed ────────────
            # Stock APIs (Pixabay, Pexels) often report inflated durations
            # (15s claimed → 6s real). Flag short-real videos so the renderer
            # knows to fill the gap instead of rejecting the scene entirely.
            try:
                import subprocess as _sp3
                result = _sp3.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "csv=p=0", str(path)],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0 and result.stdout.strip():
                    real_dur = float(result.stdout.strip())
                    claimed_dur = getattr(asset, 'duration', 0) or 0
                    if claimed_dur > 0 and real_dur > 0 and real_dur < claimed_dur * 0.65:
                        logger.warning(
                            "Video duration mismatch: real %.1fs << claimed %.1fs "
                            "(%s). Accepting but renderer will fill gap.",
                            real_dur, claimed_dur, path.name,
                        )
            except Exception:
                pass  # non-critical
            # ── Pre-transcode: downscale >1080p videos at download time ──
            # This prevents MoviePy from ever decoding 4K (4096x2160) or
            # 2.7K (2732x1440) raw RGB frames (~25 MB each), which would
            # cause ffmpeg decoder RSS to spike to 1.2 GB+. By transcoding
            # at download time, all source clips are ≤1080p → ~300 MB max
            # per decoder, safe for 2-3 simultaneous renders.
            path = self._pre_transcode_if_needed(path)
            return path
        if path:
            # Looks bogus — delete and don't cache HTML as video
            logger.warning("Downloaded file does not look like video, discarding: %s", path)
            path.unlink(missing_ok=True)

        # ── Phase 2: provider-specific download (handles yt-dlp, etc.) ──
        try:
            return provider.download(asset, VIDEO_CLIPS_DIR)
        except Exception as exc:
            logger.warning("%s provider download failed: %s", provider.name, exc)
            return None

    @staticmethod
    def _is_valid_video(path: Path) -> bool:
        """Quick check: does the file look like a video, not an HTML page?
        
        Also runs ffprobe to verify the file is not corrupted internally
        (header may look fine but the stream could be damaged).
        
        Additionally decodes sample frames from start, middle, and end
        of the video to detect partially corrupt downloads (valid header
        but damaged frame data — common with Pexels CDN).
        """
        try:
            import subprocess as _sp
            
            header = path.read_bytes()[:200]
            # Common video container signatures
            if header[:4] == b'\x00\x00\x00\x18':  # MP4 (ftyp box)
                pass
            elif header[:3] == b'\x1a\x45\xdf':      # WebM / Matroska
                pass
            elif header[:4] == b'RIFF':                # AVI
                pass
            else:
                # Looks like HTML or JSON — definitely not a video
                if header.startswith(b'<!') or header.startswith(b'<html') or header.startswith(b'{'):
                    return False
                # Unknown header — be conservative and accept if it's large enough
                if path.stat().st_size <= 50000:
                    return False
            
            # ── Deep validation with ffprobe ────────────────────
            # Header may be valid MP4 but the file could be truncated/corrupt.
            # ffprobe actually decodes the stream to verify integrity.
            result = _sp.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(path)],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode != 0 or not result.stdout.strip():
                logger.warning(
                    "ffprobe validation failed for %s (code=%d): %s",
                    path.name, result.returncode, result.stderr[:200],
                )
                return False
            
            duration = float(result.stdout.strip())
            if duration <= 0:
                logger.warning("Video %s has zero duration — corrupt", path.name)
                return False
            
            # ── Frame-level decode validation ─────────────────────
            # ffprobe check above only validates the container header.
            # Corrupt frames (partially downloaded streams, CDN glitches)
            # cause MoviePy to silently freeze on the last valid frame
            # or crash the render entirely with BrokenPipeError.
            # We decode 3 short segments (start / middle / end) to
            # catch both early-onset and tail corruption.
            if duration > 6.0:
                mid_point = duration / 2.0
                check_points = [
                    ("start", 0.0),
                    ("middle", mid_point),
                    ("end", max(0, duration - 3.0)),
                ]
            elif duration > 3.0:
                check_points = [("start", 0.0), ("end", max(0, duration - 2.0))]
            else:
                check_points = [("start", 0.0)]
            
            for label, ss in check_points:
                result = _sp.run(
                    ["ffmpeg", "-v", "error", "-ss", str(ss), "-i", str(path),
                     "-t", "2", "-f", "null", "-"],
                    capture_output=True, text=True, timeout=30,
                )
                if result.returncode != 0 or result.stderr.strip():
                    logger.warning(
                        "Frame decode error at %s (%.1fs) for %s: %s",
                        label, ss, path.name,
                        result.stderr[:200].strip() if result.stderr else f"exit code {result.returncode}",
                    )
                    return False
            
            return True
        except Exception as e:
            logger.warning("Video validation exception for %s: %s", path.name, e)
            return False

    @staticmethod
    def _pre_transcode_if_needed(path: Path) -> Path:
        """Downscale videos exceeding 1080p at download time.

        Returns the original path if already ≤1080p or if transcoding fails.
        On success, replaces the file in-place with a 1080p version using
        ultrafast preset and CRF 23 to preserve quality while reducing
        decoding memory from ~1.2 GB (4K) to ~300 MB (1080p) per source.
        """
        try:
            import subprocess as _sp
            result = _sp.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", str(path)],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return path
            parts = result.stdout.strip().split(",")
            w, h = int(parts[0]), int(parts[1])
            if w <= 1920 and h <= 1080:
                return path  # already 1080p or lower

            # Transcode to 1080p
            tmp = path.with_suffix(".transcode_tmp.mp4")
            rc = _sp.run(
                ["ffmpeg", "-y", "-i", str(path),
                 "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2",
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                 "-threads", str(getattr(settings, "FFMPEG_THREADS", 4)),  # pineado: identidad local↔nodo
                 "-c:a", "aac", "-b:a", "128k",
                 "-movflags", "+faststart",
                 str(tmp)],
                capture_output=True, text=True, timeout=120,
            )
            if rc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1000:
                orig_size_mb = path.stat().st_size / 1024 / 1024
                new_size_mb = tmp.stat().st_size / 1024 / 1024
                tmp.replace(path)  # atomic on same filesystem
                logger.info(
                    "Pre-transcoded %s: %dx%d → 1920x1080 (%.1f MB → %.1f MB)",
                    path.name, w, h, orig_size_mb, new_size_mb,
                )
                return path
            else:
                tmp.unlink(missing_ok=True)
                logger.warning("Pre-transcode failed for %s, using original", path.name)
                return path
        except Exception:
            logger.exception("Pre-transcode check failed for %s", path.name)
            return path

    def _download_video(self, url: str, filename: str) -> Path | None:
        """Download a video clip to VIDEO_CLIPS_DIR. Cached."""
        filepath = VIDEO_CLIPS_DIR / filename
        if filepath.exists():
            logger.info("Video already cached: %s", filepath)
            return filepath

        try:
            resp = requests.get(url, timeout=60, stream=True)
            resp.raise_for_status()
            filepath.write_bytes(resp.content)
            logger.info("Downloaded video: %s (%.1f MB)",
                         filepath, len(resp.content) / 1024 / 1024)
            return filepath
        except Exception as exc:
            logger.error("Video download failed %s: %s", url, exc)
            return None

    # ── Enhanced dedup & exhaustive search (v10) ─────────────────

    def _is_asset_duplicate(self, asset_info: dict) -> bool:
        """Check if an asset (image or video) is a duplicate.

        Checks by: download URL, predicted filename, img_id, and content hash.
        Returns True if this asset has already been used in the current video.
        """
        url = asset_info.get("url", "") or asset_info.get("download_url", "")
        if url and url in self._used_asset_urls:
            return True
        if url and url in self._used_image_urls:
            return True

        img_id = str(asset_info.get("id", ""))
        source = asset_info.get("source", "") or asset_info.get("provider", "")
        if img_id and f"{source}_{img_id}" in self._used_img_ids:
            return True

        # Predict filename as it would be saved on disk
        predicted_fn = self._predict_filename(asset_info)
        if predicted_fn and predicted_fn in self._used_filenames:
            return True
        if predicted_fn and predicted_fn in self._cross_video_used_filenames:
            return True
        # Also check Pixabay fallback (_fb) suffix — the same image
        # may have been saved with the fallback URL in a previous video.
        if predicted_fn and predicted_fn.endswith(".jpg"):
            fb_fn = predicted_fn[:-4] + "_fb.jpg"
            if fb_fn in self._cross_video_used_filenames:
                return True
            if fb_fn in self._used_filenames:
                return True

        content_hash = asset_info.get("content_hash", "")
        if content_hash and content_hash in self._used_content_hashes:
            return True

        return False

    def _record_asset_used(self, asset_info: dict) -> None:
        """Record an asset in all dedup tracking sets."""
        url = asset_info.get("url", "") or asset_info.get("download_url", "")
        if url:
            self._used_asset_urls.add(url)
            self._used_image_urls.add(url)

        img_id = str(asset_info.get("id", ""))
        source = asset_info.get("source", "") or asset_info.get("provider", "")
        if img_id:
            self._used_img_ids.add(f"{source}_{img_id}")

        predicted_fn = self._predict_filename(asset_info)
        if predicted_fn:
            self._used_filenames.add(predicted_fn)

        content_hash = asset_info.get("content_hash", "")
        if content_hash:
            self._used_content_hashes.add(content_hash)

    def _predict_filename(self, asset_info: dict) -> str:
        """Predict the filename this asset would have on disk after download."""
        url = asset_info.get("url", "") or asset_info.get("download_url", "")
        source = asset_info.get("source", "") or asset_info.get("provider", "")
        img_id = str(asset_info.get("id", ""))
        atype = asset_info.get("type", "image")

        if atype == "video":
            url_hash = hashlib.md5(url.encode()).hexdigest()[:12] if url else ""
            return f"output/video_clips/{source}_{url_hash}.mp4" if url_hash else ""
        else:
            # image
            if img_id:
                return f"output/images/{source}_{img_id}.jpg"
            elif url:
                url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
                return f"output/images/{source}_{url_hash}.jpg"
        return ""

    # ── Query pool builder ──────────────────────────────────────

    @staticmethod
    def _theme_word_set(ctx) -> set[str]:
        """All theme-related words of a ThemeContext (keywords, motifs,
        primary subject, genre, era). Used to separate narrative keywords
        from theme anchoring in queries and relevance scoring."""
        theme_words: set[str] = set()
        if not ctx:
            return theme_words
        if getattr(ctx, "theme_keywords_en", None):
            for kw in ctx.theme_keywords_en:
                for w in str(kw).lower().split():
                    theme_words.add(w)
        if getattr(ctx, "key_motifs", None):
            for motif in ctx.key_motifs:
                for w in str(motif).lower().split():
                    theme_words.add(w)
        if getattr(ctx, "primary_subject", None):
            for w in ctx.primary_subject.lower().split():
                theme_words.add(w)
        if getattr(ctx, "genre", None) and ctx.genre != "documental":
            for w in ctx.genre.lower().replace("_", " ").split():
                theme_words.add(w)
        era_decade = getattr(ctx, "era_decade", "") or ""
        era = getattr(ctx, "era", "") or ""
        if era_decade.lower() not in ("atemporal", "presente", ""):
            theme_words.add(era_decade.lower())
        elif era.lower() not in ("atemporal", "presente", ""):
            for w in era.lower().replace("_", " ").split():
                theme_words.add(w)
        return theme_words

    @staticmethod
    def _extract_narrative_keywords(query: str, ctx) -> str:
        """Extract only the narrative keywords from a search query.

        Strips theme keywords (from ThemeContext.theme_keywords_en, key_motifs,
        and derived words) while preserving the narrative subject keywords
        that describe what is actually being narrated in this specific block.

        Then appends exactly ONE theme anchoring keyword to maintain visual
        context without letting the theme dominate the query.

        Returns a narrative-heavy query string, or empty string if no narrative
        keywords remain after stripping.
        """
        if not query:
            return ""

        # Gather all theme-related words to strip (shared helper so the
        # relevance scorer sees the exact same theme vocabulary)
        theme_words = MediaFetcher._theme_word_set(ctx)

        # Separate narrative words from theme/style words
        style_words = {
            "cinematic", "photography", "dramatic", "lighting", "atmospheric",
            "16:9", "moody", "high", "contrast", "professional", "dark",
            "atmosphere", "slow", "motion", "tracking", "shot", "aerial",
            "overhead", "style", "film", "video", "stock", "vertical",
            "establishing", "angle", "footage", "composition", "documentary",
            "depth", "field", "color", "grading", "grade",
            "wide", "close", "up", "detail", "low", "distant", "view",
            "alternative",
        }

        words = query.split()
        narrative_words = []
        theme_words_found = []

        for w in words:
            wl = w.lower().strip(",.!?;:")
            if wl in style_words:
                continue
            if wl in theme_words:
                theme_words_found.append(w)
            else:
                narrative_words.append(w)

        if not narrative_words:
            return ""  # query was entirely thematic — no narrative core to extract

        # Build: narrative keywords + at most 1 theme anchoring word
        result = " ".join(narrative_words[:6])

        # Pick the best single theme anchor from what was found
        if theme_words_found:
            anchor = theme_words_found[0]
            if len(result) + len(anchor) + 1 <= 100:
                result = f"{result} {anchor}"

        return result[:100]

    def _scene_structure(self) -> list[dict]:
        cfg = getattr(self, "_config", None)
        if isinstance(cfg, dict):
            return cfg.get("SCRIPT_STRUCTURE", []) or []
        return getattr(cfg, "SCRIPT_STRUCTURE", []) or []

    @staticmethod
    def _scene_snippet(scene: object) -> str:
        """Narration text of a scene range (fragment first, then full text)."""
        if not isinstance(scene, dict):
            return ""
        return (
            scene.get("fragment_text")
            or scene.get("texto")
            or scene.get("search_query_en")
            or ""
        )

    def _scene_context(self, scene: dict, scene_idx: int = 0) -> "SceneVisualContext":
        from pipeline.scene_context import build_scene_context

        # Fase 3: resolve neighbouring narration snippets from the scene list
        # currently being fetched.  Missing list → empty snippets (fail-open).
        prev_snippet = ""
        next_snippet = ""
        scenes = getattr(self, "_current_scenes", []) or []
        if scenes and 0 <= scene_idx < len(scenes):
            if scene_idx - 1 >= 0:
                prev_snippet = self._scene_snippet(scenes[scene_idx - 1])
            if scene_idx + 1 < len(scenes):
                next_snippet = self._scene_snippet(scenes[scene_idx + 1])

        return build_scene_context(
            scene,
            scene_idx=scene_idx,
            theme_ctx=getattr(self, "_theme_context", None),
            visual_bible=getattr(self, "_visual_bible", None),
            structure=self._scene_structure(),
            script_title=scene.get("video_title", ""),
            prev_snippet=prev_snippet,
            next_snippet=next_snippet,
            temporal_overrides_enabled=self._temporal_overrides_enabled(),
        )

    def _temporal_overrides_enabled(self) -> bool:
        """Channel kill-switch for Fase 3 temporal segments (default True)."""
        cfg = getattr(self, "_config", None)
        if isinstance(cfg, dict):
            return bool(cfg.get("THEME_TEMPORAL_OVERRIDES_ENABLED", True))
        return bool(getattr(cfg, "THEME_TEMPORAL_OVERRIDES_ENABLED", True))

    def _enrich_with_intent(self, sctx, scene: dict):
        """Fill missing filmable-intent fields with deterministic heuristics.

        Fase 4a: the visual bible may omit ``subject``/``action``/… (or be
        absent).  ``derive_scene_intent`` never raises and is used ONLY to fill
        empty fields, so an explicit bible intent always wins.
        """
        try:
            if getattr(sctx, "action", "") and getattr(sctx, "subject", ""):
                return sctx
            from pipeline.scene_context import derive_scene_intent

            intent = derive_scene_intent(
                scene, setting=getattr(sctx, "setting", "") or ""
            )
            if not getattr(sctx, "subject", ""):
                sctx.subject = intent.get("subject", "") or ""
            if not getattr(sctx, "action", ""):
                sctx.action = intent.get("action", "") or ""
            if not getattr(sctx, "object", ""):
                sctx.object = intent.get("object", "") or ""
            if not getattr(sctx, "setting", ""):
                sctx.setting = intent.get("setting", "") or ""
            if not getattr(sctx, "must_show", None):
                sctx.must_show = list(intent.get("must_show", []) or [])
        except Exception:
            pass
        return sctx

    def _build_query_pool(self, scene: dict, ctx, scene_idx: int = 0) -> list[str]:
        """Build an ordered list of query variations for a scene.

        Fase 4a — explicit fallback ladder (``build_fallback_ladder``):
        ``action_exact → action_compatible → context → symbolic``.  The stock
        search consumes the list in order, so a concrete, action-grounded query
        is never degraded to a generic one while action variants remain.

        Additional guarantees:
          - the first variant is the action-exact query (subject+action+object+
            setting) when the scene carries filmable intent;
          - the era anchor is appended to EVERY non-timeless variant;
          - deduplicated, every variant fits the provider ``max_len``.

        P03.2/P03.3: a valid P03.1 ``fragment_query`` (source ``llm``) is
        prepended when the long-form visual flag is enabled.  P03.3 selects
        deterministically among several declared candidates.  The rest of the
        legacy ladder is kept as fallback and the final list is
        exact-deduplicated.  Without an override the returned list is
        byte-equivalent to legacy.

        Returns deduplicated list of non-empty queries.
        """
        from pipeline.cinematic_staging import (
            FALLBACK_LADDER,
            build_contextual_fallback,
            build_fallback_ladder,
            enrich_scene_query,
            has_person_reference,
            sanitize_person_query,
            sanitize_shot_direction,
        )

        raw_base = enrich_scene_query(
            scene.get("search_query_en", ""),
            ctx,
            scene.get("texto", ""),
        )
        base = sanitize_person_query(raw_base)

        # ── Era anchor: required on every non-timeless variant ──
        era_phrase = None
        if ctx and self._media_strategy.get("era_anchor_enabled", True):
            from pipeline.era_terms import era_anchor
            try:
                era_phrase = era_anchor(
                    getattr(ctx, "era_decade", ""), getattr(ctx, "era", "")
                )
            except Exception:
                era_phrase = None

        from pipeline.cinematic_staging import fit_query

        def with_era(query: str) -> str:
            query = (query or "").strip()
            if not query:
                return ""
            if not era_phrase:
                return fit_query(query, 100)
            if era_phrase.lower() in query.lower():
                return fit_query(query, 100)
            # Drop a trailing partial era fragment (e.g. left behind after
            # stripping theme keywords) so we never emit
            # "… 17th  17th century wooden sailing ship".
            phrase_words = era_phrase.lower().split()
            qwords = query.split()
            for k in range(min(len(qwords), len(phrase_words) - 1), 0, -1):
                tail = [w.lower().strip(" ,.") for w in qwords[-k:]]
                if tail == phrase_words[:k]:
                    query = " ".join(qwords[:-k]).rstrip(" ,.")
                    break
            # Reserve budget so the era anchor is NEVER the part trimmed away:
            # guarantee it is present in every non-timeless variant.
            budget = max(10, 100 - len(era_phrase) - 1)
            return f"{fit_query(query, budget)} {era_phrase}".strip()

        # ── Filmable intent (bible first, deterministic fallback) ──
        concept_sctx = self._scene_context(scene, scene_idx=scene_idx)
        sctx = self._enrich_with_intent(
            self._scene_context(scene, scene_idx=scene_idx), scene
        )
        action_phrase = (getattr(sctx, "action", "") or "").strip()
        search_query_en = (scene.get("search_query_en") or "").strip()

        # Action-exact query: prefer the LLM query when it already encodes the
        # action; otherwise compose subject+action+object+setting.
        if action_phrase and search_query_en and any(
            w and w in search_query_en.lower() for w in action_phrase.split()
        ):
            action_exact = base
        else:
            intent_phrase = ""
            try:
                intent_phrase = sctx._intent_phrase()
            except Exception:
                intent_phrase = ""
            action_exact = (
                sanitize_person_query(intent_phrase) if intent_phrase else base
            )

        tiers: dict[str, list[str]] = {tier: [] for tier in FALLBACK_LADDER}

        def add(tier: str, query: str) -> None:
            q = with_era(query)
            if q:
                tiers[tier].append(q)

        # 1. Action-exact (subject + action + object + setting + era).
        add("action_exact", action_exact)

        # 2. Action-compatible: the narrative/theme-grounded query, its
        #    narrative-heavy variant, directional variants and simplified
        #    variants (which now keep the verb — see ``_simplify_query``).
        add("action_compatible", base)
        narrative_heavy = self._extract_narrative_keywords(base, ctx) if base else ""
        add("action_compatible", narrative_heavy)
        if base:
            has_person = has_person_reference(base)
            for suffix in [
                "wide shot establishing",
                sanitize_shot_direction("close-up detail", has_person=has_person),
                "distant view atmospheric",
            ]:
                add("action_compatible", f"{base} {suffix}")
        add("action_compatible", self._simplify_query(base) if base else "")
        add("action_compatible", self._simplify_query(base, max_keywords=2) if base else "")

        # 3. Context / establishment: bible-derived variant, anti-theme clean
        #    query and dynamic theme fallbacks anchored to the video world.
        if getattr(self, "_visual_bible", None):
            bible_variant = concept_sctx.to_query_variant()
            add("context", bible_variant)
        if ctx and getattr(ctx, "theme_keywords_en", None) and base:
            add("context", _strip_theme_keywords(base, ctx.theme_keywords_en))
        scene_tipo = scene.get("tipo", "desarrollo")
        if ctx and getattr(ctx, "primary_subject", ""):
            add("context", build_contextual_fallback(scene_tipo, ctx))
            add("context", self._build_themed_fallback(scene_tipo, ctx))

        # 4. Symbolic / absolute last resort: type-specific then channel
        #    configured generic fallbacks.
        add("symbolic", self._FALLBACK_BY_TYPE.get(scene_tipo, ""))
        fallbacks = self._media_strategy.get("fallback_queries", [
            "historical documentary archival photography cinematic 16:9",
            "ancient history artifacts museum exhibition documentary",
            "nature landscape exploration discovery documentary cinematic",
            "dramatic wilderness storm ocean survival documentary",
            "old architecture cathedral historical building documentary",
            "dark mystery abandoned exploration atmosphere cinematic",
        ])
        for fb in fallbacks:
            add("symbolic", fb)

        legacy_pool = build_fallback_ladder(tiers, max_len=100)

        # ── P03.2: per-fragment query priority (long-form opt-in only) ──
        # The fragment query is produced by P03.1 only while the P01.2
        # long-form visual snapshot is enabled.  When it is absent, invalid,
        # from a P03.1 fallback, or the flag is OFF, the legacy pool is
        # returned byte-for-byte unchanged.
        fragment_query = self._preferred_fragment_query(scene, ctx)
        if not fragment_query:
            return legacy_pool

        combined = self._dedupe_exact_queries(
            [fragment_query, *legacy_pool], max_len=100,
        )
        if not combined:
            return legacy_pool
        logger.debug(
            "P03.2 fragment query prioritized for scene %s: %r",
            scene.get("fragment_id", "-"), fragment_query,
        )
        return combined

    def _fragment_query_opt_in_active(self) -> bool:
        """True only when the P01.2 long-form visual snapshot is enabled.

        Real ``MediaFetcher`` instances always carry ``_visual_snapshot``
        (``None`` by default).  Unit/legacy callers built with
        ``object.__new__`` may not have the attribute; in that case a scene
        carrying P03.1 output is treated as explicitly scoped.
        """

        snapshot = getattr(self, "_visual_snapshot", _VISUAL_SNAPSHOT_UNSET)
        if snapshot is _VISUAL_SNAPSHOT_UNSET:
            return True
        return bool(getattr(snapshot, "enabled", False))

    @staticmethod
    def _normalise_query_text(query: object) -> str:
        """P03.2 minimal normalisation: strip + collapse internal whitespace.

        Deliberately no case folding, punctuation removal, fuzzy matching or
        semantic comparison.  Used only for stable exact deduplication.
        """

        return re.sub(r"\s+", " ", str(query or "")).strip()

    @classmethod
    def _dedupe_exact_queries(
        cls,
        queries,
        max_len: int = 100,
    ) -> list[str]:
        """Deduplicate variants exactly, preserving the first appearance.

        Normalisation is limited to ``strip`` + internal-space collapse.  The
        provider length cap is applied with the existing ``_sanitize_for_pixabay``
        helper (complete-word truncation).
        """

        ordered: list[str] = []
        seen: set[str] = set()
        for raw in queries or []:
            normalised = cls._normalise_query_text(raw)
            if not normalised:
                continue
            normalised = cls._sanitize_for_pixabay(normalised, max_len=max_len)
            if not normalised or normalised in seen:
                continue
            seen.add(normalised)
            ordered.append(normalised)
        return ordered

    def _preferred_fragment_query(self, scene: dict, ctx) -> str:
        """Return a valid P03.1/P03.3 fragment query or ``""``.

        P03.3 adds deterministic selection among several candidates while
        preserving P03.2 exactly for a single ``fragment_query``:

        * the P01.2 long-form flag must be enabled;
        * only ``fragment_query_source == "llm"`` candidates are eligible
          (missing source remains accepted for P03.2 compatibility);
        * every candidate passes the P03.1 validator;
        * the first valid candidate in discovery order wins.

        P03.1 fallbacks (``inherited`` / ``deterministic``) and invalid queries
        return ``""`` so ``_build_query_pool`` keeps the exact legacy output.
        """

        if not isinstance(scene, dict):
            return ""
        if not self._fragment_query_opt_in_active():
            return ""

        try:
            from pipeline.longform_visual.fragment_queries import (
                select_fragment_query,
            )

            selected = select_fragment_query(
                scene, ctx, enabled=True, max_chars=100,
            )
        except Exception:  # noqa: BLE001 - fail-open to legacy pool
            return ""
        if selected is None:
            if self._normalise_query_text(scene.get("fragment_query")):
                logger.debug(
                    "P03.2/P03.3 ignoring fragment query for scene %s — "
                    "legacy pool kept",
                    scene.get("fragment_id", "-"),
                )
            return ""
        return self._normalise_query_text(selected.query)

    # ── Relevance & anachronism filtering (v9) ─────────────────

    def _candidate_text(self, candidate: dict) -> str:
        """Join candidate metadata (tags + title + page-url slug words) into
        lowercase text for relevance/anachronism matching. Empty when the
        provider exposed no metadata."""
        parts: list[str] = []
        tags = candidate.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",")]
        for t in tags:
            if t and str(t).strip():
                parts.append(str(t).strip())
        title = candidate.get("title") or ""
        if title and str(title).strip():
            parts.append(str(title).strip())
        page_url = candidate.get("page_url") or ""
        if page_url:
            # Pexels-style URLs embed a descriptive slug:
            # /video/aerial-view-of-city-123456/ → "aerial view city"
            m = re.search(r"/video/([^/?#]+)", str(page_url))
            if m:
                slug = re.sub(r"-\d+$", "", m.group(1))
                parts.extend(w for w in re.split(r"[-\s]+", slug.lower()) if w)
        return " ".join(parts).lower()

    def _scene_narrative_keywords(self, scene: dict, ctx) -> list[str]:
        """Narrative keywords of a scene: search_query_en minus style words
        and theme keywords (same vocabulary as _extract_narrative_keywords)."""
        query = " ".join(
            part for part in (
                scene.get("search_query_en", "") or "",
                scene.get("texto", "") or "",
            ) if part
        )
        if not query:
            return []
        theme_words = MediaFetcher._theme_word_set(ctx)
        kws: list[str] = []
        for w in query.split():
            wl = w.lower().strip(",.!?;:")
            if not wl:
                continue
            if wl in MediaFetcher._STYLE_WORDS:
                continue
            if wl in theme_words:
                continue
            kws.append(wl)
        return kws

    def _is_anachronistic(self, candidate: dict, ctx) -> bool:
        """True when the scene is historical (era anchor resolved) and the
        candidate metadata contains modern/anachronistic terms."""
        if not ctx:
            return False
        from pipeline.era_terms import anachronism_hits, era_anchor
        try:
            if era_anchor(ctx.era_decade, ctx.era) is None:
                return False  # not a historical scene → no anachronism check
        except Exception:
            return False
        text = self._candidate_text(candidate)
        if not text:
            return False
        return bool(anachronism_hits(text))

    def _is_anachronistic_for_scene(self, candidate: dict, ctx, scene_context) -> bool:
        """Anachronism veto honouring the per-scene era (Fase 3).

        When ``scene_context.era`` resolves to a timeless/present era (a
        deliberate temporal jump), the global historical veto does NOT apply —
        real modern footage is allowed for that scene.
        """
        era = getattr(scene_context, "era", "") or ""
        if era:
            try:
                from pipeline.era_terms import era_anchor

                if era_anchor("", era) is None:
                    return False
            except Exception:
                return False
        return self._is_anachronistic(candidate, ctx)

    def _relevance_score(self, candidate: dict, scene: dict, ctx) -> float:
        """Score how well a candidate matches the scene's narrative keywords.

        Base: +1 per narrative keyword found in candidate metadata (tags /
        title / page-url slug). Strong penalty: -3 per anachronistic term
        found in a historical scene. Returns a float >= 0; candidates with
        no metadata score 0 (caller treats that as "unknown", not "bad").
        """
        kws = self._scene_narrative_keywords(scene, ctx)
        if not kws:
            return 0.0
        text = self._candidate_text(candidate)
        if not text:
            return 0.0

        text_tokens = set(text.split())
        found = 0
        for kw in kws:
            if " " in kw:
                if kw in text:
                    found += 1
            elif kw in text_tokens:
                found += 1

        score = float(found)

        if found > 0 and self._is_anachronistic(candidate, ctx):
            from pipeline.era_terms import anachronism_hits
            try:
                penalty = 3.0 * len(anachronism_hits(text))
            except Exception:
                penalty = 3.0
            score -= penalty

        return max(0.0, score)

    def _legacy_relevance_order(
        self, asset_candidates: list[dict], scene: dict, ctx,
    ) -> list[dict]:
        """Pre-Fase-4a ordering kept as a fail-open fallback.

        Scores by ``_relevance_score``, prefers candidates clearing
        ``relevance_min_overlap`` and otherwise keeps the whole page.
        """
        try:
            scored: list[tuple[float, dict]] = []
            for candidate in asset_candidates:
                if self._is_asset_duplicate(candidate):
                    continue
                if self._is_anachronistic(candidate, ctx):
                    continue
                scored.append((self._relevance_score(candidate, scene, ctx), candidate))
            if not scored:
                return []
            scored.sort(key=lambda pair: pair[0], reverse=True)
            try:
                min_overlap = float(self._media_strategy.get("relevance_min_overlap", 1))
            except (TypeError, ValueError):
                min_overlap = 1.0
            if scored[0][0] >= min_overlap:
                return [c for s, c in scored if s >= min_overlap]
            return [c for _, c in scored]
        except Exception:
            return list(asset_candidates)

    # ── Fase 4a: generic-fallback accounting (advisory only) ──────────

    def _reset_fallback_tracker(self) -> None:
        """Start a fresh per-script generic-fallback accounting window."""
        try:
            from pipeline.cinematic_staging import GenericFallbackTracker

            max_pct = self._media_strategy.get("max_generic_fallback_pct", 20)
            self._fallback_tracker = GenericFallbackTracker(max_pct=max_pct)
        except Exception:
            self._fallback_tracker = None

    def _record_fallback_tier(self, query: str) -> None:
        """Classify the query that produced an asset and count its tier."""
        tracker = getattr(self, "_fallback_tracker", None)
        if tracker is None:
            return
        try:
            from pipeline.cinematic_staging import classify_query_tier

            tier = classify_query_tier(
                query, getattr(self, "_last_scene_context", None)
            )
            tracker.record(tier)
        except Exception:
            pass

    def _warn_generic_fallback(self) -> None:
        """Log a warning when too many scenes ended on a generic tier."""
        tracker = getattr(self, "_fallback_tracker", None)
        if tracker is None:
            return
        try:
            if tracker.exceeds():
                logger.warning(
                    "Generic fallback tier used by %.0f%% of scenes "
                    "(%.0f%% > max_generic_fallback_pct=%.0f%%, %d/%d) — "
                    "consider enriching scene intent/queries",
                    tracker.generic_pct, tracker.generic_pct,
                    tracker.max_pct, tracker.generic, tracker.total,
                )
        except Exception:
            pass

    def _llm_relevance_filter(
        self, candidates: list[dict], scene: dict, scene_context=None
    ) -> list[dict] | None:
        """Reorder up to 8 candidates with ONE LLM call so the best match
        comes first. Returns the reordered list, or None on any failure
        (caller keeps the original order — never blocks the pipeline).

        C3: when ``scene_context`` is provided, the prompt includes the full
        narrative+visual brief (fase, era, visual concept, forbidden elements)
        so the LLM choice cannot contradict the deterministic era filter or
        the visual bible direction.
        """
        try:
            from config.llm_client import create_llm_client
            from config.llm_helpers import llm_json_call_or_fallback
            from config.settings import LLM_MODEL_CREATIVE
        except Exception:
            return None

        numbered = []
        for i, c in enumerate(candidates[:8]):
            tags = c.get("tags") or []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",")]
            tags_txt = ", ".join(str(t) for t in tags[:8]) if tags else "(sin tags)"
            title = str(c.get("title") or "")
            page_url = str(c.get("page_url") or "")[:90]
            numbered.append(
                f"{i}. tags: {tags_txt} | título: {title} | url: {page_url}"
            )

        scene_text = (str(scene.get("texto", "")) or "")[:400]
        context_block = ""
        if scene_context is not None:
            brief = scene_context.to_rerank_brief()
            if brief:
                context_block = f"\nCONTEXTO DEL VIDEO:\n{brief}\n"
        user_prompt = (
            "Escena de un documental (texto narrado):\n"
            f'"{scene_text}"\n'
            f"{context_block}\n"
            "Candidatos de stock (índice y metadatos):\n"
            + "\n".join(numbered)
            + "\n\nElige el índice del clip que MEJOR encaja visualmente con la "
              "escena, respetando el contexto y evitando anacronismos (material "
              "moderno en escenas históricas) y elementos prohibidos. "
              'Responde SOLO con JSON: {"best_index": N}'
        )

        try:
            client = create_llm_client(timeout=45.0, max_retries=1)
            data = llm_json_call_or_fallback(
                client,
                fallback={},
                max_retries=1,
                retry_delay=1.0,
                model=LLM_MODEL_CREATIVE,
                messages=[
                    {"role": "system", "content": (
                        "Eres un director de arte de stock footage. Eliges el clip "
                        "más coherente con la narración de la escena."
                    )},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.2,
                max_tokens=20,
                response_format={"type": "json_object"},
            )
        except Exception:
            return None

        best_index = None
        try:
            best_index = int(data.get("best_index"))
        except (AttributeError, TypeError, ValueError):
            return None

        if not (0 <= best_index < len(candidates)):
            return None

        ordered = [candidates[best_index]]
        ordered.extend(
            c for i, c in enumerate(candidates) if i != best_index
        )
        logger.info(
            "LLM relevance filter: best candidate %d/%d for scene %r",
            best_index, len(candidates), (scene.get("search_query_en", "") or "")[:60],
        )
        return ordered

    def _try_download_best_candidate(
        self, asset_candidates: list[dict], provider, scene: dict, ctx,
    ) -> dict | None:
        """Rank one page of candidates with ONE unified score and download the
        best non-duplicate that succeeds.

        Fase 4a: ordering is decided ONCE by ``rank_candidates`` (action +
        context + era + narrative relevance + ``must_avoid`` penalty).  The
        result is respected as-is — it is never re-sorted by a second score.
        Deduplication and a defensive anachronism skip are still applied.

        Fail-open: if the new scorer fails, we fall back to the previous
        ``_relevance_score`` ordering; candidates without metadata still score
        0 and remain downloadable.
        """
        scene_context = self._enrich_with_intent(
            self._scene_context(scene, scene.get("scene_idx", 0)), scene
        )
        # Stashed so the exhaustive loop can attribute the used query to a
        # fallback tier (generic-fallback accounting).
        self._last_scene_context = scene_context

        action_boost = bool(self._media_strategy.get("action_scene_boost", True))
        require_action = bool(self._media_strategy.get("require_action_match", False))

        ordered: list[dict] | None = None
        try:
            from pipeline.cinematic_staging import rank_candidates

            ranked_candidates = rank_candidates(
                asset_candidates,
                scene.get("texto", "") or scene.get("search_query_en", ""),
                ctx,
                scene_context=scene_context,
                action_scene_boost=action_boost,
            )
            if ranked_candidates:
                ordered = ranked_candidates
        except Exception:
            ordered = None

        if ordered is None:
            # Fail-open: previous behavior (relevance score only, era-aware).
            ordered = self._legacy_relevance_order(asset_candidates, scene, ctx)

        # ── Dedup + defensive anachronism skip (keeps rank order) ──
        filtered: list[dict] = []
        _dup_skipped = 0
        _ana_skipped = 0
        for candidate in ordered:
            if self._is_asset_duplicate(candidate):
                _dup_skipped += 1
                continue
            if self._is_anachronistic_for_scene(candidate, ctx, scene_context):
                _ana_skipped += 1
                text = self._candidate_text(candidate)
                logger.info(
                    "Skipping anachronistic candidate for historical scene: %s",
                    text[:100] or candidate.get("url", "")[:60],
                )
                continue
            filtered.append(candidate)

        if not filtered:
            return None

        # ── require_action_match (Fase 4a, default OFF) ──
        # A scene with a concrete action refuses candidates without any action
        # overlap — unless NO candidate matches, in which case the full list is
        # kept (last resort; never blocks the pipeline).
        if require_action and (getattr(scene_context, "action", "") or "").strip():
            from pipeline.cinematic_staging import candidate_matches_action

            matched = [
                c for c in filtered if candidate_matches_action(c, scene_context)
            ]
            if matched:
                filtered = matched
            else:
                logger.info(
                    "require_action_match: no candidate matches action %r — "
                    "keeping full list (last resort)",
                    scene_context.action[:60],
                )

        ordered = filtered

        # Structured observability (fail-open): top-N candidates, dedup and
        # anachronism decisions for this scene. Cheap: no object serialisation.
        try:
            from pipeline.observability import obs_event
            _top = []
            for _cand in ordered[:5]:
                if not isinstance(_cand, dict):
                    continue
                _top.append({
                    "title": (self._candidate_text(_cand)[:80]
                              or str(_cand.get("url", ""))[:60]),
                    "provider": _cand.get("provider", _cand.get("source", "")),
                    "type": _cand.get("type", ""),
                })
            obs_event(
                "scene_candidates",
                scene_idx=scene.get("scene_idx", getattr(self, "_current_scene_idx", None)),
                query=(scene.get("search_query_en", "") or "")[:120],
                raw_candidates=len(asset_candidates),
                dedup_skipped=_dup_skipped,
                anachronism_skipped=_ana_skipped,
                kept=len(ordered),
                require_action=bool(require_action),
                top_candidates=_top,
            )
        except Exception:
            pass

        # Optional LLM refinement (opt-in per channel via media strategy).
        # It may reorder, but only AFTER the deterministic unified score — and
        # only when explicitly enabled by the channel.
        if (
            self._media_strategy.get("llm_relevance_filter", False)
            and len(ordered) >= 2
        ):
            reordered = self._llm_relevance_filter(ordered, scene, scene_context)
            if reordered:
                ordered = reordered

        # ── Fase 1: prefer large image downloads (non-blocking) ──
        # Defer image candidates whose DECLARED width is known and below the
        # configured minimum. Large candidates are tried first; if none of
        # them succeed we still accept a deferred low-res candidate, flagged
        # with quality_flag="low_res" (never blocks the pipeline).
        prefer_large = bool(self._media_strategy.get("prefer_large_download", True))
        try:
            min_w = int(self._media_strategy.get("min_stock_image_width", 1280) or 0)
        except (TypeError, ValueError):
            min_w = 0

        def _is_low_res_image(cand: dict) -> bool:
            if cand.get("type") != "image":
                return False
            try:
                w = int(cand.get("width") or 0)
            except (TypeError, ValueError):
                return False
            return w > 0 and min_w > 0 and w < min_w

        if prefer_large and min_w > 0:
            preferred = [c for c in ordered if not _is_low_res_image(c)]
            deferred = [c for c in ordered if _is_low_res_image(c)]
        else:
            preferred = list(ordered)
            deferred = []

        _target_dur = float(scene.get("duration", 5) or 5)

        for candidate in preferred:
            downloaded = self._download_candidate(provider, candidate)
            if downloaded and downloaded.get("path"):
                # Fase 4b: enforce may discard a confirmed-logo/low-res candidate
                # and continue with the next one on this page (budget applies).
                if not self._visual_candidate_ok(downloaded, scene, _target_dur):
                    logger.info(
                        "visual_verify(enforce): discarded candidate for scene %s (%s)",
                        scene.get("scene_idx"), downloaded.get("path"),
                    )
                    continue
                self._record_asset_used(candidate)
                self._record_asset_for_history(downloaded)
                return downloaded

        for candidate in deferred:
            downloaded = self._download_candidate(provider, candidate)
            if downloaded and downloaded.get("path"):
                if not self._visual_candidate_ok(downloaded, scene, _target_dur):
                    logger.info(
                        "visual_verify(enforce): discarded low-res candidate for scene %s (%s)",
                        scene.get("scene_idx"), downloaded.get("path"),
                    )
                    continue
                downloaded.setdefault("quality_flag", "low_res")
                logger.info(
                    "Accepted low-res image (quality_flag=%s, declared width=%s < %d): %s",
                    downloaded.get("quality_flag"),
                    candidate.get("width"), min_w,
                    downloaded.get("path", ""),
                )
                self._record_asset_used(candidate)
                self._record_asset_for_history(downloaded)
                return downloaded

        return None

    # ── Exhaustive asset search with cross-rotation + pagination ─

    def _fetch_asset_exhaustive(
        self, scene: dict, query_pool: list[str],
        want_video: bool, target_dur: float, ctx,
        force_images: bool = False,
    ) -> dict | None:
        """Search exhaustively for a non-duplicate asset.

        P01: the dispatch point for the selector feature flag.

        * ``MEDIA_SELECTOR=legacy`` (default) → original first-success-wins
          loop.  When ``MEDIA_SELECTOR_SHADOW=true`` the pages already fetched
          by the legacy loop are also scored by the semantic selector, with no
          extra downloads and no change to the legacy asset.
        * ``MEDIA_SELECTOR=semantic`` → retrieve metadata across all
          queries/providers/pages, build one global pool, rank it, apply the
          threshold and only then download the approved top-N.
        """
        if self._semantic_config.mode == "semantic":
            return self._fetch_asset_semantic(
                scene, query_pool, want_video, target_dur, ctx,
                force_images=force_images,
            )

        providers, sparing_providers = self._interleaved_providers(want_video, scene, force_images=force_images)
        shadow = bool(self._semantic_config.shadow)

        # ── First pass: exhaustive search across all primary providers ──
        for query in query_pool:
            if not query or not query.strip():
                continue

            for provider in providers:
                page = 1
                while True:
                    asset_candidates = self._search_provider_page(
                        provider, query, target_dur, page, want_video,
                    )

                    if not asset_candidates:
                        break  # no more results from this provider

                    if shadow:
                        self._shadow_accumulate(
                            scene, query, page, asset_candidates, want_video,
                        )

                    # Relevance-aware download: skips anachronistic candidates,
                    # prefers high-scoring ones, falls back conservatively when
                    # providers expose no metadata (v9).
                    downloaded = self._try_download_best_candidate(
                        asset_candidates, provider, scene, ctx,
                    )
                    if downloaded:
                        self._record_fallback_tier(query)
                        if shadow:
                            self._shadow_finalize(scene)
                        return downloaded

                    # Check if there are more pages
                    total = asset_candidates[0].get("_total_available", 0)
                    per_page = asset_candidates[0].get("_per_page", 20)
                    if total <= 0 or page * per_page >= total:
                        break
                    page += 1
                    time.sleep(0.15)

        # ── Second pass (last resort): sparing providers (Unsplash) across all queries ──
        # This only runs when primary providers (Pixabay + video) found nothing.
        # Preserves the Unsplash 45 req/hour budget for scenes that truly need it.
        if sparing_providers:
            logger.debug("Primary providers exhausted — falling back to sparing providers (Unsplash)")
            for query in query_pool:
                if not query or not query.strip():
                    continue
                for provider in sparing_providers:
                    page = 1
                    while True:
                        asset_candidates = self._search_provider_page(
                            provider, query, target_dur, page, want_video,
                        )
                        if not asset_candidates:
                            break
                        if shadow:
                            self._shadow_accumulate(
                                scene, query, page, asset_candidates, want_video,
                            )
                        downloaded = self._try_download_best_candidate(
                            asset_candidates, provider, scene, ctx,
                        )
                        if downloaded:
                            self._record_fallback_tier(query)
                            if shadow:
                                self._shadow_finalize(scene)
                            return downloaded
                        total = asset_candidates[0].get("_total_available", 0)
                        per_page = asset_candidates[0].get("_per_page", 20)
                        if total <= 0 or page * per_page >= total:
                            break
                        page += 1
                        time.sleep(0.15)

        if shadow:
            self._shadow_finalize(scene)
        return None

    # ── P04: router-driven sourcing (opt-in) ──────────────────

    def _p04_get_archive_providers(self) -> dict:
        if self._p04_archive_providers:
            return self._p04_archive_providers
        try:
            from pipeline.media_semantics.archive_providers import provider_registry

            self._p04_archive_providers = provider_registry(enabled=True)
        except Exception as exc:
            logger.warning("P04 archive providers unavailable: %s", exc)
            self._p04_archive_providers = {}
        return self._p04_archive_providers

    def _p04_stock_providers(self) -> dict:
        """Map canonical provider names to the live provider objects."""
        by_name = {
            "pixabay_photo": self._pixabay_img,
            "unsplash": self._unsplash,
            "pexels_photo": self._pexels,
        }
        for provider in self.video_providers or []:
            name = getattr(provider, "name", "")
            if name:
                by_name[name] = provider
        return {k: v for k, v in by_name.items() if v is not None}

    def _p04_available_providers(self) -> set[str]:
        names = set(self._p04_stock_providers())
        names.update(self._p04_get_archive_providers().keys())
        return names

    def _p04_provider_search(self, provider, query, asset_type, limit):
        """Retrieval adapter: canonical provider name → normalised candidates."""
        from pipeline.media_semantics.normalization import normalize_candidates
        from pipeline.media_semantics.source_router import AssetType

        media_type = (
            "video" if asset_type in (
                AssetType.STOCK_VIDEO.value, AssetType.ARCHIVAL_VIDEO.value,
            ) else "image"
        )
        archives = self._p04_get_archive_providers()
        if provider in archives:
            raw = archives[provider].search(query, media_type=media_type, limit=limit)
            return normalize_candidates(
                raw, provider=provider, query=query, media_type=media_type,
            )
        provider_obj = self._p04_stock_providers().get(provider)
        if provider_obj is None:
            return []
        want_video = media_type == "video"
        raw = self._search_provider_page(
            provider_obj, query, self._p04_current_target_dur, page=1,
            want_video=want_video,
        )
        return normalize_candidates(
            raw, provider=provider, query=query, media_type=media_type,
        )

    def _p04_download_candidate(self, candidate) -> dict | None:
        """Download a P04 candidate and preserve the asset metadata."""
        from pipeline.media_semantics.source_router import AssetType

        raw = dict(candidate.raw_candidate or candidate.to_dict())
        provider_name = candidate.provider
        archives = self._p04_get_archive_providers()
        asset = None
        if provider_name in archives:
            asset_type = candidate.asset_type
            if asset_type == AssetType.ARCHIVAL_VIDEO.value:
                out_dir = VIDEO_CLIPS_DIR
            else:
                out_dir = settings.IMAGES_DIR
            path = archives[provider_name].download(raw, out_dir)
            if path:
                asset = {
                    "path": str(path),
                    "type": "video" if asset_type == AssetType.ARCHIVAL_VIDEO.value else "image",
                    "duration": candidate.duration,
                    "source": provider_name,
                    "width": candidate.width or 0,
                    "height": candidate.height or 0,
                }
        else:
            provider_obj = self._p04_stock_providers().get(provider_name)
            if provider_obj is None:
                return None
            asset = self._download_candidate(provider_obj, raw)

        if not asset or not asset.get("path"):
            return None
        if not self._visual_candidate_ok(
            asset, self._p04_current_scene, self._p04_current_target_dur,
        ):
            return None
        try:
            if self._is_asset_duplicate(raw):
                return None
        except Exception:
            pass
        self._record_asset_used(raw)
        self._record_asset_for_history(asset)
        asset.update({
            "provider_asset_id": candidate.provider_asset_id,
            "asset_type": candidate.asset_type,
            "creator": candidate.creator,
            "license": candidate.license,
            "license_url": candidate.license_url,
            "attribution_required": candidate.attribution_required,
            "public_domain": candidate.public_domain,
            "provenance": candidate.provenance,
            "page_url": candidate.page_url,
            "thumbnail_url": candidate.thumbnail_url,
        })
        return asset

    def _p04_ai_generate(self, request, spec) -> dict | None:
        """Generate one controlled AI fallback (only after real sources)."""
        output_dir = Path(settings.OUTPUT_DIR) / "ai_images" / "p04_fallback"
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"scene_{spec.scene_idx:03d}_{request.prompt_hash[:10]}.jpg"
        providers = [
            ("pollinations", self._pollinations),
            ("local_sd", self._local_sd),
            ("stable_horde", self._stable_horde),
        ]
        for label, provider in providers:
            if provider is None or label not in request.backend_preference:
                continue
            try:
                path = provider.generate(
                    prompt=request.prompt,
                    output_path=output_path,
                    seed=request.seed,
                    negative_prompt=request.negative_prompt,
                )
            except Exception as exc:
                logger.warning("P04 AI fallback %s failed: %s", label, exc)
                continue
            if not path or not Path(path).exists():
                continue
            if self._is_asset_duplicate({"url": str(path)}):
                continue
            if not self._is_valid_ai_image(Path(path)):
                continue
            self._record_asset_used({"url": str(path)})
            self._record_asset_for_history({"path": str(path), "source": f"ai_{label}"})
            return {"path": str(path), "type": "image", "source": f"ai_{label}"}
        return None

    def _p04_get_selector(self):
        if self._p04_selector is not None:
            return self._p04_selector
        from pipeline.media_semantics.sourcing_pipeline import (
            SourcedMediaSelector,
            SourcingConfig,
        )

        config = SourcingConfig.from_env()
        try:
            config.ai_max_per_video = int(
                os.getenv("P04_AI_MAX_PER_VIDEO", str(config.ai_max_per_video))
            )
        except (TypeError, ValueError):
            pass
        visual_evaluator = None
        if config.integrated:
            visual_evaluator = self._p05_get_visual_evaluator()
        self._p04_selector = SourcedMediaSelector(
            config=config,
            semantic_config=self._semantic_config,
            provider_search=self._p04_provider_search,
            download_fn=self._p04_download_candidate,
            ai_generator=self._p04_ai_generate,
            available_providers=self._p04_available_providers(),
            available_ai_backends=[
                label for label, provider in (
                    ("pollinations", self._pollinations),
                    ("local_sd", self._local_sd),
                    ("stable_horde", self._stable_horde),
                ) if provider is not None
            ],
            visual_evaluator=visual_evaluator,
        )
        return self._p04_selector

    def _p05_get_visual_evaluator(self):
        """P05: P02 preview evidence adapter (opt-in, fail-open)."""
        if getattr(self, "_p05_visual_evaluator", None) is not None:
            return self._p05_visual_evaluator
        try:
            from pipeline.media_semantics.config import VisualConfig
            from pipeline.media_semantics.visual_evidence import (
                P02PreviewEvidenceEvaluator,
            )

            base = getattr(self._semantic_config, "visual", None)
            backend = str(os.getenv("P05_VISUAL_BACKEND", "") or "").strip().lower()
            if not backend:
                backend = str(getattr(base, "backend", "none") or "none")
            if backend in ("", "none"):
                backend = "clip"
            mode = str(os.getenv("P05_VISUAL_PROFILE", "PREVIEW_VISUAL")).upper()
            cache_path = str(
                os.getenv("P02_VISUAL_CACHE", "")
                or getattr(base, "cache_path", "")
                or ""
            )
            cache_enabled = str(
                os.getenv(
                    "P02_VISUAL_CACHE_ENABLED",
                    str(bool(getattr(base, "cache_enabled", True))),
                )
            ).strip().lower() in ("1", "true", "yes", "on")
            config = VisualConfig(
                mode="embedding_only" if mode != "FULL_VISUAL" else "full_visual",
                backend=backend,
                model=str(getattr(base, "model", "") or "openai/clip-vit-base-patch32"),
                allow_model_download=bool(getattr(base, "allow_model_download", False)),
                cache_enabled=cache_enabled,
                cache_path=cache_path,
            )
            if base is not None:
                config.budget = base.budget
            self._p05_visual_evaluator = P02PreviewEvidenceEvaluator(config=config)
        except Exception as exc:
            logger.warning("P05 visual evaluator unavailable (fail-open): %s", exc)
            self._p05_visual_evaluator = None
        return self._p05_visual_evaluator

    def _fetch_p04_asset(self, scene, scene_idx, target_dur, ctx, force_images=False):
        """Run one P04 sourcing decision; return an asset or ``None``."""
        from pipeline.media_semantics.provenance import emit_decision_event

        self._p04_current_scene = scene
        self._p04_current_target_dur = float(target_dur or 5.0)
        try:
            selector = self._p04_get_selector()
            spec = self._scene_spec_for(scene, scene_idx=scene_idx)
            result = selector.select(
                spec, scene_idx=scene_idx, allow_video=not force_images,
            )
            decision = result.decision
            self._last_selection_decision = decision
            scene["selector_version"] = decision.selector_version
            scene["selection_status"] = decision.status.value
            scene["scene_category"] = decision.scene_category
            scene["asset_type"] = decision.asset_type
            scene["fallback_type"] = decision.fallback_type
            self._record_selection_decision(decision, scene)
            emit_decision_event(
                decision, p04=True, routing_budget=result.routing_budget,
            )
            if not decision.selected or not result.asset:
                logger.info(
                    "P04 scene %d: no asset after ladder (%s)",
                    scene_idx, decision.rejection_reason,
                )
                return None
            asset = dict(result.asset)
            asset["selector"] = "p04_source_router"
            asset["selector_version"] = decision.selector_version
            asset["selection_score"] = decision.winner_score
            asset["scene_idx"] = scene_idx
            asset["scene_spec"] = spec.to_dict()
            asset["route"] = result.route.to_dict()
            asset["strategy"] = result.strategy.to_dict()
            asset["asset_type"] = decision.asset_type
            asset["scene_category"] = decision.scene_category
            asset["fallback_type"] = decision.fallback_type
            asset["provenance"] = dict(decision.provenance)
            asset["routing_budget"] = dict(result.routing_budget)
            if decision.winner is not None:
                asset["candidate"] = decision.winner.to_dict()
            logger.info(
                "P04 scene %d: %s via %s (score=%.3f, fallback=%s)",
                scene_idx, decision.asset_type,
                decision.winner.provider if decision.winner else "-",
                decision.winner_score, decision.fallback_type or "literal",
            )
            return asset
        except Exception as exc:
            logger.warning("P04 sourcing failed (fail-open to legacy): %s", exc)
            return None

    # ── P01: semantic retrieval / shadow helpers ─────────────────

    def _get_semantic_selector(self):
        if self._semantic_selector is None:
            from pipeline.media_semantics.selector import SemanticMediaSelector

            self._semantic_selector = SemanticMediaSelector(
                config=self._semantic_config,
            )
        return self._semantic_selector

    def _scene_spec_for(self, scene: dict, scene_idx: int = 0):
        """Return the scene's spec, building it lazily if absent."""
        from pipeline.media_semantics.contracts import SceneSpec
        from pipeline.media_semantics.scene_spec import build_scene_spec

        existing = scene.get("scene_spec")
        if isinstance(existing, SceneSpec):
            return existing
        if isinstance(existing, dict):
            spec = SceneSpec.from_dict(existing)
        else:
            spec = build_scene_spec(
                scene, self._scene_context(scene, scene_idx=scene_idx),
                scene_idx=scene_idx,
            )
        scene["scene_spec"] = spec
        return spec

    @staticmethod
    def _provider_key(provider, raw_candidates: list[dict] | None = None) -> str:
        if raw_candidates:
            source = raw_candidates[0].get("source") if isinstance(raw_candidates[0], dict) else ""
            if source:
                return str(source)
        name = getattr(provider, "name", None)
        if name:
            return str(name)
        return provider.__class__.__name__.lower()

    def _semantic_query_variants(self, spec, base_queries: list[str]) -> list[str]:
        """Generate scene-specific variants and append the legacy ladder."""
        from pipeline.media_semantics.query_generation import (
            generate_scene_query_variants,
        )

        budget = self._semantic_config.budget
        base = [q for q in (base_queries or []) if q and q.strip()]
        # Reserve space so the existing ladder is never entirely displaced.
        reserve = min(3, len(base))
        generated = generate_scene_query_variants(
            spec, [], max_variants=max(1, budget.max_queries - reserve),
        )
        merged: list[str] = []
        seen: set[str] = set()
        for item in generated:
            query = item["query"]
            key = query.lower()
            if key not in seen:
                seen.add(key)
                merged.append(query)
        for query in base:
            key = query.lower()
            if key not in seen:
                seen.add(key)
                merged.append(query)
        return merged[: budget.max_queries]

    def _fetch_asset_semantic(
        self, scene: dict, query_pool: list[str],
        want_video: bool, target_dur: float, ctx,
        force_images: bool = False,
    ) -> dict | None:
        """P01-E/F/G/H/I: global metadata pool → rank → threshold → download."""
        from pipeline.media_semantics.contracts import SelectionStatus
        from pipeline.media_semantics.normalization import normalize_candidates
        from pipeline.media_semantics.pool import CandidatePool
        from pipeline.media_semantics.provenance import emit_decision_event

        scene_idx = int(scene.get("scene_idx", getattr(self, "_current_scene_idx", 0)) or 0)
        spec = self._scene_spec_for(scene, scene_idx=scene_idx)
        scene_ctx = self._scene_context(scene, scene_idx=scene_idx)
        budget = self._semantic_config.budget
        queries = self._semantic_query_variants(spec, query_pool)
        providers, sparing_providers = self._interleaved_providers(
            want_video, scene, force_images=force_images,
        )

        pool = CandidatePool(budget=budget)
        provider_objects: dict[str, object] = {}
        started = time.time()

        def gather(stage_providers: list) -> None:
            if not stage_providers:
                return
            for query_index, query in enumerate(queries):
                if not query:
                    continue
                try:
                    from pipeline.cinematic_staging import classify_query_tier

                    tier = classify_query_tier(query, None)
                except Exception:
                    tier = ""
                for provider in stage_providers:
                    page = 1
                    while page <= budget.max_pages_per_provider:
                        if len(pool) >= budget.max_total:
                            return
                        raw = self._search_provider_page(
                            provider, query, target_dur, page, want_video,
                        )
                        if not raw:
                            break
                        provider_key = self._provider_key(provider, raw)
                        provider_objects.setdefault(provider_key, provider)
                        candidates = normalize_candidates(
                            raw,
                            provider=provider_key,
                            query=query,
                            query_tier=tier,
                            query_index=query_index,
                            page=page,
                            media_type=("video" if want_video and not force_images else None),
                        )
                        # `stage_providers` may mix video/image providers; use
                        # the raw type per candidate where present.
                        for candidate, raw_item in zip(candidates, raw):
                            ctype = str(raw_item.get("type") or "").strip()
                            if ctype:
                                candidate.media_type = ctype
                        pool.extend(candidates)
                        total = raw[0].get("_total_available", 0)
                        per_page = raw[0].get("_per_page", 20)
                        if total <= 0 or page * per_page >= total:
                            break
                        page += 1
                        time.sleep(0.15)

        gather(providers)
        # Sparing providers (Unsplash) only when primary retrieval produced
        # nothing at all — preserves the hourly budget.
        if len(pool) == 0:
            gather(sparing_providers)

        try:
            from pipeline.observability import obs_event

            obs_event(
                "semantic_retrieval",
                scene_idx=scene_idx,
                block_idx=spec.block_idx,
                origin=spec.origin,
                queries=len(queries),
                providers=pool.providers,
                pool=pool.stats.to_dict(),
                elapsed_ms=round((time.time() - started) * 1000, 2),
            )
        except Exception:
            pass

        selector = self._get_semantic_selector()
        downloaded_holder: dict[str, dict] = {}

        def download_fn(candidate):
            provider = provider_objects.get(candidate.provider)
            if provider is None:
                return None
            raw = candidate.raw_candidate or candidate.to_dict()
            try:
                asset = self._download_candidate(provider, raw)
            except Exception as exc:
                logger.warning(
                    "Semantic download failed for %s (%s): %s",
                    candidate.provider, candidate.canonical_key, exc,
                )
                return None
            if not asset or not asset.get("path"):
                return None
            if not self._visual_candidate_ok(asset, scene, target_dur):
                return None
            self._record_asset_used(raw)
            self._record_asset_for_history(asset)
            downloaded_holder["asset"] = asset
            return asset

        def pre_download_filter(candidate) -> bool:
            raw = candidate.raw_candidate or candidate.to_dict()
            try:
                return not self._is_asset_duplicate(raw)
            except Exception:
                return True

        def pre_rank_filter(candidate) -> str | None:
            raw = candidate.raw_candidate or candidate.to_dict()
            try:
                if self._is_anachronistic_for_scene(raw, ctx, scene_ctx):
                    return "anachronism"
            except Exception:
                return None
            return None

        decision = selector.select_and_download(
            spec,
            pool.candidates(),
            download_fn,
            threshold=self._semantic_config.min_relevance_score,
            pre_filter=pre_rank_filter,
            pre_download_filter=pre_download_filter,
        )
        self._last_selection_decision = decision
        scene["selector_version"] = decision.selector_version
        scene["selection_status"] = decision.status.value
        self._record_selection_decision(decision, scene)
        emit_decision_event(
            decision,
            video_id=None,
            query_count=len(queries),
            pool=pool.stats.to_dict(),
        )

        if not decision.selected:
            logger.info(
                "P01 semantic selector: scene %d → %s (%s, %d candidates)",
                scene_idx, decision.status.value,
                decision.rejection_reason or "-", decision.candidates_considered,
            )
            return None

        asset = downloaded_holder.get("asset")
        if not asset:
            return None
        asset["selector"] = "semantic"
        asset["selector_version"] = decision.selector_version
        asset["selection_status"] = decision.status.value
        asset["selection_score"] = decision.winner_score
        asset["scene_idx"] = scene_idx
        asset["scene_spec"] = spec.to_dict()
        if decision.visual_mode:
            asset["visual_selector"] = decision.visual_mode
            asset["degradation_level"] = decision.degradation_level
            asset["visual"] = decision.visual_summary()
        if decision.winner is not None:
            asset["candidate"] = decision.winner.to_dict()
        return asset

    def _record_selection_decision(self, decision, scene: dict) -> None:
        """Queue a bounded provenance record for later DB flush."""
        try:
            from pipeline.media_semantics.provenance import decision_record

            record = decision_record(
                decision,
                video_id=None,
                scene_idx=decision.scene_spec.scene_idx,
                block_idx=decision.scene_spec.block_idx,
            )
            self._pending_selection_decisions.append(record)
            # P05-M: keep the decision object so the attribution manifest can
            # be written when the video id is known (gated by env; fail-open).
            try:
                if str(os.getenv("P04_ATTRIBUTION_MANIFEST", "0")).strip().lower() in (
                    "1", "true", "yes", "on",
                ):
                    self._attribution_decisions.append(decision)
                    if len(self._attribution_decisions) > 4000:
                        del self._attribution_decisions[:1000]
            except Exception:
                pass
            # Bound memory for very long videos.
            if len(self._pending_selection_decisions) > 4000:
                del self._pending_selection_decisions[:1000]
        except Exception as exc:
            logger.debug("P01 provenance record failed (fail-open): %s", exc)

    def _shadow_accumulate(
        self, scene: dict, query: str, page: int,
        raw_candidates: list[dict], want_video: bool,
    ) -> None:
        """Feed candidates already fetched by the legacy path into a shadow pool."""
        if not self._semantic_config.shadow:
            return
        try:
            from pipeline.media_semantics.normalization import normalize_candidates
            from pipeline.media_semantics.pool import CandidatePool

            scene_idx = int(scene.get("scene_idx", getattr(self, "_current_scene_idx", 0)) or 0)
            pool = self._shadow_pools.get(scene_idx)
            if pool is None:
                pool = CandidatePool(budget=self._semantic_config.budget)
                self._shadow_pools[scene_idx] = pool
            provider_key = self._provider_key(None, raw_candidates)
            try:
                from pipeline.cinematic_staging import classify_query_tier

                tier = classify_query_tier(query, None)
            except Exception:
                tier = ""
            candidates = normalize_candidates(
                raw_candidates,
                provider=provider_key,
                query=query,
                query_tier=tier,
                query_index=0,
                page=page,
                media_type=("video" if want_video else None),
            )
            for candidate, raw_item in zip(candidates, raw_candidates):
                ctype = str(raw_item.get("type") or "").strip()
                if ctype:
                    candidate.media_type = ctype
            pool.extend(candidates)
        except Exception as exc:
            logger.debug("P01 shadow accumulate failed (fail-open): %s", exc)

    def _shadow_finalize(self, scene: dict) -> None:
        """Score the shadow pool without changing the legacy winner/downloads."""
        if not self._semantic_config.shadow:
            return
        try:
            scene_idx = int(scene.get("scene_idx", getattr(self, "_current_scene_idx", 0)) or 0)
            pool = self._shadow_pools.pop(scene_idx, None)
            if pool is None or len(pool) == 0:
                return
            spec = self._scene_spec_for(scene, scene_idx=scene_idx)
            selector = self._get_semantic_selector()
            decision = selector.rank(
                spec, pool.candidates(),
                threshold=self._semantic_config.min_relevance_score,
            )
            self._record_selection_decision(decision, scene)
            from pipeline.media_semantics.provenance import emit_decision_event

            emit_decision_event(
                decision, shadow=True, pool=pool.stats.to_dict(),
            )
        except Exception as exc:
            logger.debug("P01 shadow finalize failed (fail-open): %s", exc)

    def flush_selection_decisions(self, db, video_id: int) -> int:
        """Persist queued P01 decisions once ``video_id`` is known."""
        records = list(self._pending_selection_decisions)
        self._pending_selection_decisions.clear()
        decisions = list(self._attribution_decisions)
        self._attribution_decisions.clear()
        if decisions and str(os.getenv("P04_ATTRIBUTION_MANIFEST", "0")).strip().lower() in (
            "1", "true", "yes", "on",
        ):
            try:
                self.write_attribution_manifest(video_id, decisions)
            except Exception as exc:
                logger.warning("P04 attribution manifest failed (non-critical): %s", exc)
        if not records:
            return 0
        try:
            if hasattr(db, "insert_media_selection_decisions"):
                return int(db.insert_media_selection_decisions(video_id, records))
        except Exception as exc:
            logger.warning("flush_selection_decisions failed (non-critical): %s", exc)
        return 0

    def write_attribution_manifest(self, video_id: int, decisions=None) -> dict:
        """P05-M: write the per-video attribution manifest beside outputs."""
        from pipeline.media_semantics.attribution import (
            build_attribution_manifest,
            write_attribution_manifest,
        )
        from config import settings

        decisions = list(decisions if decisions is not None else self._attribution_decisions)
        manifest = build_attribution_manifest(
            decisions,
            video_id=int(video_id),
            channel=str(getattr(settings, "CHANNEL_NAME", "") or ""),
        )
        out_dir = Path(settings.OUTPUT_DIR) / "attribution" / f"video_{int(video_id)}"
        paths = write_attribution_manifest(
            manifest, out_dir, stem=f"video_{int(video_id)}_attribution",
        )
        self._last_attribution_manifest = manifest
        return paths

    def _interleaved_providers(self, want_video: bool, scene: dict, force_images: bool = False) -> tuple[list, list]:
        """Return (primary_providers, sparing_providers) ordered by preference.

        Primary providers are searched exhaustively across all queries first.
        Sparing providers (rate-limited services like Unsplash) are only tried
        as a last resort after primary providers are exhausted across all queries.
        This preserves the Unsplash 45-req/hour budget for scenes that truly need it.

        When force_images is True (RAM safety cap), video providers are excluded
        entirely to prevent OOM from too many downloaded video assets.
        """
        is_transition = scene.get("is_transition", False)
        if is_transition:
            # Transitions always use images (Ken Burns)
            return (self._get_all_image_providers(), [])

        # Separate Pixabay (primary, high capacity) from Unsplash (sparing, 45 req/hr)
        pixabay_only = [self._pixabay_img] if self._pixabay_img else []
        unsplash_only = [self._unsplash] if self._unsplash else []

        if force_images:
            # RAM safety cap: only image providers, no video fallback
            return (pixabay_only, unsplash_only)

        video_providers_list = list(self.video_providers) if self.video_providers else []

        if want_video:
            # Video-first: exhaust all video providers, then Pixabay, Unsplash as last resort
            return (video_providers_list + pixabay_only, unsplash_only)
        else:
            # Image-first: exhaust Pixabay + video providers, Unsplash as last resort
            return (pixabay_only + video_providers_list, unsplash_only)

    def _get_all_image_providers(self) -> list:
        """Return all active image providers (Pixabay + Unsplash) as a list."""
        providers = []
        if self._pixabay_img:
            providers.append(self._pixabay_img)
        if self._unsplash:
            providers.append(self._unsplash)
        return providers

    def _search_provider_page(
        self, provider, query: str, target_dur: float,
        page: int, want_video: bool,
    ) -> list[dict]:
        """Search a single provider on a single page.

        Returns a list of candidate asset dicts with dedup metadata.
        Each dict includes: _total_available, _per_page for pagination control.
        """
        candidates: list[dict] = []

        # Detect provider type
        from pipeline.providers.base import BaseVideoProvider
        from pipeline.image_fetcher import ImageProvider

        if isinstance(provider, BaseVideoProvider):
            candidates = self._search_video_provider_page(
                provider, query, target_dur, page,
            )
        elif isinstance(provider, ImageProvider):
            candidates = self._search_image_provider_page(
                provider, query, page,
            )

        return candidates

    def _search_video_provider_page(
        self, provider, query: str, target_dur: float, page: int,
    ) -> list[dict]:
        """Search a video provider on one page using search_page()."""
        pname = getattr(provider, "name", str(provider))

        # Skip disabled providers
        if pname in self._vp_disabled:
            return []

        min_dur = max(target_dur * 0.8, 1.0)
        max_dur = target_dur * 4.0

        try:
            sp = provider.search_page(query, min_dur, max_dur, page=page, per_page=50)
            if not sp or not sp.assets:
                return []

            candidates = []
            for asset in sp.assets:
                candidates.append({
                    "id": "",  # video providers use URL as key
                    # Keep the provider object so lazy-download providers
                    # (Mixkit/Coverr) preserve their page URL attribute.
                    "_asset_obj": asset,
                    "url": asset.url,
                    "type": "video",
                    "duration": asset.duration,
                    "source": pname,
                    "provider": pname,
                    # Metadata for relevance/anachronism filtering (v9).
                    # Providers that don't expose it leave empty defaults.
                    "title": getattr(asset, "title", ""),
                    "tags": getattr(asset, "tags", []) or [],
                    "page_url": getattr(asset, "page_url", ""),
                    "thumbnail_url": getattr(asset, "thumbnail_url", "") or "",
                    "preview_url": getattr(asset, "preview_url", "") or "",
                    "preview_type": getattr(asset, "preview_type", "") or "",
                    "preview_width": getattr(asset, "preview_width", None),
                    "preview_height": getattr(asset, "preview_height", None),
                    "preview_duration": getattr(asset, "preview_duration", None),
                    "visual_source": getattr(asset, "visual_source", "") or "",
                    "preview_status": getattr(asset, "preview_status", "") or "",
                    "_total_available": sp.total_available,
                    "_per_page": sp.per_page,
                })
            return candidates
        except Exception as exc:
            logger.debug("Video provider %s page %d failed: %s", pname, page, exc)
            return []

    def _search_image_provider_page(
        self, provider, query: str, page: int,
    ) -> list[dict]:
        """Search an image provider on one page using search_paginated()."""
        pname = provider.__class__.__name__.lower()

        try:
            results, total_available = provider.search_paginated(
                query, n=50, page=page,
            )
            if not results:
                return []

            candidates = []
            for img in results:
                candidates.append({
                    "id": str(img.get("id", "")),
                    "url": img.get("download_url", ""),
                    "type": "image",
                    "source": "pixabay_photo" if "pixabay" in pname else
                             "unsplash" if "unsplash" in pname else
                             "pexels_photo",
                    "provider": pname,
                    "download_url": img.get("download_url", ""),
                    "fallback_download_url": img.get("fallback_download_url"),
                    # Fase 1: keep declared dimensions/description so the
                    # downloader can prefer large assets and quality_flag
                    # low-res ones without re-querying the provider.
                    "width": img.get("width", 0) or 0,
                    "height": img.get("height", 0) or 0,
                    "description": img.get("description", "") or "",
                    "thumbnail_url": img.get("thumbnail_url", "") or "",
                    "preview_url": img.get("preview_url", "") or "",
                    "preview_type": img.get("preview_type", "") or "",
                    "preview_width": img.get("preview_width"),
                    "preview_height": img.get("preview_height"),
                    "visual_source": img.get("visual_source", "") or "",
                    "_total_available": total_available,
                    "_per_page": 50,
                })
            return candidates
        except Exception as exc:
            logger.debug("Image provider %s page %d failed: %s", pname, page, exc)
            return []

    def _download_candidate(self, provider, candidate: dict) -> dict | None:
        """Download a candidate asset and return the asset dict with path."""
        atype = candidate.get("type", "image")
        source = candidate.get("source", "")

        if atype == "video":
            url = candidate.get("url", "")
            if not url:
                return None
            url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
            filename = f"{source}_{url_hash}.mp4"
            from pipeline.providers.base import VideoAsset
            # Mixkit/Coverr resolve the real download URL from a lazily-stored
            # page attribute; preserve the original provider object when the
            # candidate came from search_page().
            asset = candidate.get("_asset_obj")
            if not isinstance(asset, VideoAsset):
                asset = VideoAsset(
                    url=url, file_path=Path(), duration=candidate.get("duration", 5),
                    resolution=(1920, 1080), provider=source,
                )
            path = self._download_video_asset(asset, provider)
            if path:
                return {
                    "path": str(path), "type": "video",
                    "duration": candidate.get("duration"),
                    "source": source,
                }

        elif atype == "image":
            download_url = candidate.get("download_url", "") or candidate.get("url", "")
            if not download_url:
                return None
            img_id = candidate.get("id", "")
            if img_id:
                filename = f"{source}_{img_id}.jpg"
            else:
                url_hash = hashlib.md5(download_url.encode()).hexdigest()[:12]
                filename = f"{source}_{url_hash}.jpg"

            path = self._download_image(download_url, filename)
            if path:
                w, h = self._probe_image_dimensions(path)
                asset = {
                    "path": str(path), "type": "image",
                    "duration": None, "source": source,
                    "width": w, "height": h,
                }
                # Fase 1: declared provider dimensions are authoritative when
                # the file probe fails (e.g. non-JPEG edge cases).
                if not w and candidate.get("width"):
                    asset["width"] = int(candidate.get("width") or 0)
                if not h and candidate.get("height"):
                    asset["height"] = int(candidate.get("height") or 0)
                return asset
            # Pixabay fallback: retry with webformatURL (~640px). Mark the
            # resulting asset low-res so the audit can trace blurry scenes.
            fb_url = candidate.get("fallback_download_url")
            if fb_url and fb_url != download_url:
                fb_filename = f"{source}_{img_id}_fb.jpg" if img_id else filename
                path = self._download_image(fb_url, fb_filename)
                if path:
                    w, h = self._probe_image_dimensions(path)
                    logger.info(
                        "Downloaded image via fallback URL (quality_flag=low_res_fallback) "
                        "for %s: %dx%d", fb_filename, w, h,
                    )
                    return {
                        "path": str(path), "type": "image",
                        "duration": None, "source": source,
                        "width": w, "height": h,
                        "quality_flag": "low_res_fallback",
                    }

        return None

    # ── Internal: images ──────────────────────────────────────────

    def _try_image_unsplash(self, query: str, skip_urls: set[str] | None = None) -> dict | None:
        """Try Unsplash for an image, optionally skipping previously used URLs."""
        if not self._unsplash:
            return None
        if not query or not query.strip():
            return None  # empty query → no point searching
        if self._unsplash_disabled_until and time.time() < self._unsplash_disabled_until:
            return None  # provider is under cooldown
        result = self._fetch_image(self._unsplash, query, "unsplash", skip_urls=skip_urls)
        if result is None:
            self._unsplash_consecutive_empty += 1
            if self._unsplash_consecutive_empty >= 3:
                # After 3 consecutive empty results (likely 403/429), disable
                # Unsplash for 30 minutes to stop wasting HTTP calls
                self._unsplash_disabled_until = time.time() + 1800
                logger.error(
                    "Unsplash: %d consecutive empty results — provider DISABLED "
                    "for 30 min (likely API key revoked or rate limited)",
                    self._unsplash_consecutive_empty,
                )
        else:
            self._unsplash_consecutive_empty = 0
            self._unsplash_disabled_until = None
        return result

    def _try_image_pixabay(self, query: str, skip_urls: set[str] | None = None) -> dict | None:
        """Try Pixabay Photos for an image, optionally skipping previously used URLs."""
        if not self._pixabay_img:
            return None
        if not query or not query.strip():
            return None
        if self._pixabay_img_disabled_until and time.time() < self._pixabay_img_disabled_until:
            return None  # provider is under cooldown
        result = self._fetch_image(self._pixabay_img, query, "pixabay_photo", skip_urls=skip_urls)
        if result is None:
            self._pixabay_img_consecutive_empty += 1
            if self._pixabay_img_consecutive_empty >= 10:
                # Pixabay has 100 req/min — 10 consecutive empties = likely API issue
                self._pixabay_img_disabled_until = time.time() + 600
                logger.error(
                    "Pixabay images: %d consecutive empty results — provider DISABLED "
                    "for 10 min",
                    self._pixabay_img_consecutive_empty,
                )
        else:
            self._pixabay_img_consecutive_empty = 0
            self._pixabay_img_disabled_until = None
        return result

    def _try_image_pexels(self, query: str, skip_urls: set[str] | None = None) -> dict | None:
        """Try Pexels for an image, optionally skipping previously used URLs."""
        if not self._pexels:
            return None
        if not query or not query.strip():
            return None  # empty query → Pexels returns 400, skip early
        if self._pexels_disabled_until and time.time() < self._pexels_disabled_until:
            return None  # provider is under cooldown
        result = self._fetch_image(self._pexels, query, "pexels_photo", skip_urls=skip_urls)
        if result is None:
            self._pexels_consecutive_empty += 1
            if self._pexels_consecutive_empty >= 5:
                # After 5 consecutive empty results (likely 429 rate limit),
                # disable Pexels for 10 min
                self._pexels_disabled_until = time.time() + 600
                logger.error(
                    "Pexels: %d consecutive empty results — provider DISABLED "
                    "for 10 min (likely rate limited 429)",
                    self._pexels_consecutive_empty,
                )
        else:
            self._pexels_consecutive_empty = 0
            self._pexels_disabled_until = None
        return result

    def _fetch_image(self, provider, query: str, source: str,
                     skip_urls: set[str] | None = None) -> dict | None:
        """Fetch one image from a provider, requesting extra results to
        skip duplicates when *skip_urls* is provided.

        For Pixabay images, if the primary download_url (largeImageURL) fails,
        retries automatically with fallback_download_url (webformatURL).
        """
        if not query or not query.strip():
            return None
        try:
            n_request = 15 if skip_urls else 1
            results = provider.search(query, n=n_request)
            if not results:
                return None

            # When dedup is active, skip already-used URLs until we find a fresh one
            for img in results:
                download_url = img.get("download_url", "")
                if not download_url:
                    continue
                if skip_urls and download_url in skip_urls:
                    img_id = img.get("id", "?")
                    logger.info("Skipping duplicate %s image id=%s", source, img_id)
                    continue

                img_id = str(img.get("id", hashlib.md5(download_url.encode()).hexdigest()[:12]))

                # ── Cross-video dedup check (v9) ────────────
                predicted_filename = f"output/images/{source}_{img_id}.jpg"
                if predicted_filename in self._cross_video_used_filenames:
                    logger.info(
                        "Image %s: already used in previous video — skipping %s",
                        source, img_id,
                    )
                    continue

                path = self._download_image(download_url, f"{source}_{img_id}.jpg")
                if path:
                    if skip_urls is not None:
                        skip_urls.add(download_url)
                        self._used_image_urls.add(download_url)
                    w, h = self._probe_image_dimensions(path)
                    return {
                        "path": path,
                        "type": "image",
                        "duration": None,
                        "source": source,
                        "width": w,
                        "height": h,
                    }

                # ── Pixabay fallback: retry with webformatURL if largeImageURL failed ──
                fallback_url = img.get("fallback_download_url")
                if fallback_url and fallback_url != download_url:
                    logger.info(
                        "Pixabay largeImageURL failed — retrying with webformatURL "
                        "(id=%s)", img_id,
                    )
                    fb_path = self._download_image(fallback_url, f"{source}_{img_id}_fb.jpg")
                    if fb_path:
                        if skip_urls is not None:
                            skip_urls.add(fallback_url)
                            self._used_image_urls.add(fallback_url)
                        w, h = self._probe_image_dimensions(fb_path)
                        return {
                            "path": fb_path,
                            "type": "image",
                            "duration": None,
                            "source": source,
                            "width": w,
                            "height": h,
                            "quality_flag": "low_res_fallback",
                        }

            if skip_urls:
                logger.warning("All %d %s results were duplicates — none fresh", n_request, source)
            return None
        except Exception as exc:
            logger.warning("%s image fetch failed: %s", source, exc)

        return None

    @staticmethod
    def _image_magic_format(content: bytes) -> str:
        """Return JPEG/PNG/WEBP for a raster payload, else an empty string."""
        data = bytes(content or b"")
        if data[:3] == b"\xff\xd8\xff":
            return "JPEG"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "PNG"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "WEBP"
        return ""

    def _download_image(self, url: str, filename: str) -> Path | None:
        """Download image to IMAGES_DIR. Cached. Validates raster integrity.

        The provider's URL extension is not trusted; the decoded payload is.
        Supported formats: JPEG, PNG and WebP (non-JPEG is normalised to JPEG).
        Rejected: HTML/error pages, too-small payloads and undecodable bytes.

        For Pixabay domains, adds a Referer header (largeImageURL CDN
        may reject requests without it). Downloads are validated:
        - Must be 50+ KB (reject HTML/error pages)
        - Must have JPEG magic bytes (ff d8 ff)
        - Must have at least 800px on the shorter axis (Ken Burns minimum)
        """
        # ── Bad URL cache: skip URLs that already failed this session ──
        import time as _time
        if url in self._bad_image_urls:
            # TTL check: expire cache after 10 min to allow recovery
            if _time.time() - self._bad_image_urls_ts < 600:
                # Skip silently — caller treats None as "no valid asset" and moves on
                return None
            else:
                # TTL expired — clear cache and retry
                self._bad_image_urls.clear()
                self._bad_image_urls_ts = _time.time()

        filepath = settings.IMAGES_DIR / filename
        if filepath.exists():
            # Re-validate cached images on each hit (catches corrupt cache)
            if self._is_valid_image(filepath):
                logger.info("Image already cached: %s", filepath)
                return filepath
            else:
                logger.warning("Cached image %s is invalid — re-downloading", filepath)
                filepath.unlink(missing_ok=True)

        max_retries = 3
        last_content_len = 0

        for attempt in range(max_retries):
            try:
                headers = {}
                # Pixabay CDN often requires a Referer for largeImageURL downloads
                if "pixabay" in url.lower():
                    headers["Referer"] = "https://pixabay.com/"

                resp = requests.get(url, timeout=30, stream=True, headers=headers)
                resp.raise_for_status()

                # Quick size check before writing
                content = resp.content
                content_len = len(content)
                if content_len < 50000:
                    logger.warning(
                        "Image download too small (%d bytes) — likely HTML/error page "
                        "(attempt %d/%d): %s",
                        content_len, attempt + 1, max_retries, url[:100],
                    )
                    last_content_len = content_len
                    if attempt < max_retries - 1:
                        time.sleep(2 ** attempt)
                        continue
                    self._bad_image_urls.add(url)
                    self._bad_image_urls_ts = _time.time()
                    return None

                # ── Content-type contract ────────────────────────
                # Pixabay sometimes serves PNG bytes for a ``.jpg`` URL.
                # The contract is "a decodable raster image", not "the URL
                # extension must equal the magic bytes".  Accept JPEG/PNG/
                # WebP only after PIL actually decodes the payload, and
                # normalise non-JPEG content to JPEG so downstream code keeps
                # a consistent file type.  Arbitrary bytes (HTML, text, a
                # truncated image) are still rejected.
                from io import BytesIO
                from PIL import Image

                detected = self._image_magic_format(content)
                if detected not in ("JPEG", "PNG", "WEBP"):
                    logger.warning(
                        "Downloaded content is not a supported raster image "
                        "(magic=%r, detected=%s) — retry or discard "
                        "(attempt %d/%d): %s",
                        content[:8], detected or "unknown",
                        attempt + 1, max_retries, url[:100],
                    )
                    if attempt < max_retries - 1:
                        time.sleep(2 ** attempt)
                        continue
                    self._bad_image_urls.add(url)
                    self._bad_image_urls_ts = _time.time()
                    return None

                try:
                    with Image.open(BytesIO(content)) as pil_img:
                        pil_img.load()
                        w, h = pil_img.size
                        source_format = str(pil_img.format or detected or "").upper()
                        if source_format not in ("JPEG", "PNG", "WEBP"):
                            raise ValueError(f"unexpected decoded format {source_format!r}")
                except Exception as exc:
                    logger.warning(
                        "Downloaded image could not be decoded (%s) — discard: %s",
                        exc, url[:100],
                    )
                    if attempt < max_retries - 1:
                        time.sleep(2 ** attempt)
                        continue
                    self._bad_image_urls.add(url)
                    self._bad_image_urls_ts = _time.time()
                    return None

                # ── Success path ─────────────────────────────────
                settings.IMAGES_DIR.mkdir(parents=True, exist_ok=True)
                if source_format == "JPEG":
                    filepath.write_bytes(content)
                else:
                    # Normalise PNG/WebP behind a .jpg URL.  Quality 95 keeps
                    # the stock image visually identical for Ken Burns.
                    with Image.open(BytesIO(content)) as pil_img:
                        rgb = pil_img.convert("RGB")
                        rgb.save(filepath, "JPEG", quality=95)
                    logger.info(
                        "Normalised %s content to JPEG for %s (URL extension was .jpg)",
                        source_format, filename,
                    )

                # Dimension check for Ken Burns viability (Fase 1: always log
                # the REAL dimensions so audits can correlate asset size).
                min_dim = min(w, h)
                logger.info(
                    "Image dimensions: %s is %dx%d (source=%s)",
                    filename, w, h, source_format,
                )
                if min_dim < 800:
                    logger.warning(
                        "Image %s is %dx%d — below 800px minimum for Ken Burns zoom",
                        filename, w, h,
                    )
                    # Don't reject — still usable if closest match — but warn

                logger.info("Downloaded image: %s (%d bytes)", filepath, content_len)
                return filepath

            except requests.exceptions.Timeout:
                logger.warning(
                    "Image download timeout (attempt %d/%d): %s",
                    attempt + 1, max_retries, url[:80],
                )
            except requests.exceptions.ConnectionError as exc:
                logger.warning(
                    "Image download connection error (attempt %d/%d): %s",
                    attempt + 1, max_retries, exc,
                )
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status >= 500:
                    logger.warning(
                        "Image download server error %d (attempt %d/%d): %s",
                        status, attempt + 1, max_retries, url[:80],
                    )
                else:
                    # 4xx — don't retry, blacklist immediately
                    logger.error("Image download HTTP error %d: %s", status, url[:100])
                    self._bad_image_urls.add(url)
                    self._bad_image_urls_ts = _time.time()
                    return None
            except Exception as exc:
                logger.warning(
                    "Image download error (attempt %d/%d): %s",
                    attempt + 1, max_retries, exc,
                )

            if attempt < max_retries - 1:
                sleep_time = 2 ** attempt  # 1, 2, 4
                time.sleep(sleep_time)

        # Exhausted all retries — blacklist and return None
        logger.error("Image download failed after %d attempts: %s", max_retries, url[:100])
        self._bad_image_urls.add(url)
        self._bad_image_urls_ts = _time.time()
        return None

    @staticmethod
    def _probe_image_dimensions(filepath) -> tuple[int, int]:
        """Return ``(width, height)`` of an image file, or ``(0, 0)``.

        Fase 1 (calidad-coherencia): best-effort and never raises — callers use
        the result only to annotate the asset for logging/quality flags.
        """
        try:
            path = Path(filepath)
            if not path.exists():
                return (0, 0)
            from PIL import Image
            with Image.open(path) as pil_img:
                w, h = pil_img.size
            return int(w), int(h)
        except Exception:
            return (0, 0)

    @staticmethod
    def _is_valid_image(filepath: Path) -> bool:
        """Is the cached file a decodable raster image with adequate size?

        Legacy caches may contain PNG/WebP bytes behind a ``.jpg`` name; they
        are valid as long as a real image decoder can read them.
        """
        try:
            path = Path(filepath)
            if not path.exists() or path.stat().st_size < 50000:
                return False
            from PIL import Image

            with Image.open(path) as pil_img:
                pil_img.load()
                return str(pil_img.format or "").upper() in ("JPEG", "PNG", "WEBP")
        except Exception:
            return False

    @staticmethod
    def _is_valid_ai_image(filepath: Path) -> bool:
        """Lenient validation for AI-generated images.

        AI images (especially from free providers) may be smaller than
        stock photos due to simpler scenes or efficient encoding.  We
        only require a valid JPEG header and a minimum of 5 KB to
        filter out completely broken/garbage responses.
        """
        try:
            if not filepath.exists():
                return False
            size = filepath.stat().st_size
            if size < 5000:   # 5 KB minimum — anything smaller is likely broken
                return False
            header = filepath.read_bytes()[:4]
            return header[:3] == b'\xff\xd8\xff'
        except Exception:
            return False

    # ── Internal: Pollo AI image generation ────────────────────────

    def _try_pollo_ai(self, query: str) -> dict | None:
        """Generate an image via Pollo AI as a last-resort fallback.

        Only invoked when *all* stock providers have been exhausted and
        ``ai_image_fallback`` is enabled in MEDIA_STRATEGY.

        Uses the existing ``_get_pollo_scene_gen()`` lazy singleton for
        cookie resolution, caching, and worker subprocess management.
        """
        gen = self._get_pollo_scene_gen()
        if gen is None:
            self._ai_fallback_enabled = False  # don't retry
            return None

        try:
            logger.info("Generating AI image via Pollo for: %r", query[:120])
            path = gen.generate_scene_image(query, theme=self._theme_context)
            if path and path.exists():
                logger.info("Pollo AI generated: %s (%.1f KB)", path,
                            path.stat().st_size / 1024)
                return {
                    "path": str(path),
                    "type": "image",
                    "duration": None,
                    "source": "pollo_ai",
                }
            logger.warning("Pollo AI returned no image for: %r", query[:80])
        except Exception as exc:
            logger.error("Pollo AI generation failed: %s", exc)

        return None

    # ── Internal: themed fallback query builder (v8) ────────────────

    @staticmethod
    def _build_themed_fallback(scene_tipo: str, ctx) -> str:
        """Build a fallback search query dynamically from the ThemeContext.

        When all specific queries fail, this provides a last-resort query
        that is at least anchored to the video's visual world (primary_subject,
        key_motifs, mood) rather than a completely generic fallback.

        Args:
            scene_tipo: The block type (hook, desarrollo, climax, reflexion, cierre)
            ctx: ThemeContext with primary_subject, key_motifs, mood, genre, etc.

        Returns:
            A themed fallback query string (in English), or empty string if no
            theme data is available.
        """
        if not ctx:
            return ""

        # Gather available thematic anchors
        anchors: list[str] = []

        # Primary subject (best anchor when available — English)
        if ctx.primary_subject:
            ps_words = ctx.primary_subject.split()[:4]
            anchors.extend(ps_words)

        # English theme keywords (built for stock search) — prefer these
        # over the Spanish key_motifs below.
        if ctx.theme_keywords_en:
            for kw in ctx.theme_keywords_en[:4]:
                anchors.extend(kw.split()[:2])

        # Key motifs (Spanish visual icons) — only used if no English
        # anchors were found above, since stock providers need English.
        if not anchors and ctx.key_motifs:
            for motif in ctx.key_motifs[:3]:
                motif_words = motif.split()[:2]
                anchors.extend(motif_words)

        # Mood → English mapping for stock query compatibility
        mood_map = {
            "misterioso": "mysterious", "épico": "epic", "ominoso": "ominous",
            "melancólico": "melancholic", "esperanzador": "hopeful",
            "sereno": "serene", "perturbador": "disturbing",
        }
        mood_word = mood_map.get(ctx.mood, "") if ctx.mood else ""

        if not anchors:
            return ""  # No thematic data to build from

        # Deduplicate while preserving order
        seen = set()
        unique_anchors = []
        for a in anchors:
            al = a.lower()
            if al not in seen:
                seen.add(al)
                unique_anchors.append(a)

        base = " ".join(unique_anchors[:5])
        if not base:
            return ""

        # Compose per-type fallback with mood suffix
        if mood_word:
            mood_suffix = f" {mood_word}" if len(base) + len(mood_word) + 2 < 100 else ""
        else:
            mood_suffix = ""

        by_type = {
            "hook": f"{base}{mood_suffix} dramatic atmosphere",
            "desarrollo": f"{base} documentary establishing shot",
            "climax": f"{base}{mood_suffix} dark tension shadow",
            "reflexion": f"{base}{mood_suffix} contemplative silence",
            "cierre": f"{base}{mood_suffix} resolution hope ending",
        }

        result = by_type.get(scene_tipo, f"{base}{mood_suffix} cinematic")
        # Truncate to 100 chars (Pixabay limit) at last complete word
        if len(result) > 100:
            result = result[:100].rsplit(" ", 1)[0]
        return result

    # ── Internal: query simplification ────────────────────────────

    @staticmethod
    def _simplify_query(query: str, max_keywords: int = 4) -> str:
        """Take first N keywords from a query (skip style modifiers).

        Fase 4a: when the query contains a known English action verb, the verb
        is ALWAYS kept (plus its nearest keywords) so simplification never
        drops the narrated action.  Fully deterministic, no LLM.

        ``max_keywords=4`` returns a 3-4 word query; ``max_keywords=2``
        returns an ultra-simplified query that drops overly-specific proper
        nouns (e.g. site names) so stock providers have a chance of matching
        the general subject.
        """
        words = query.split()
        # Skip known style words
        style_words = {
            "cinematic", "photography", "dramatic", "lighting", "atmospheric",
            "16:9", "moody", "high", "contrast", "professional", "dark",
            "atmosphere", "slow", "motion", "tracking", "shot", "aerial",
            "overhead", "style", "film", "video", "stock",
        }

        def _clean(word: str) -> str:
            return word.lower().strip(",.!?;:\"'()")

        keywords = [w for w in words if _clean(w) not in style_words]
        if not keywords:
            return ""

        try:
            from pipeline.cinematic_staging import ACTION_VERBS_EN
        except Exception:  # fail-open: behave like the previous implementation
            ACTION_VERBS_EN = frozenset()

        max_kw = max(1, int(max_keywords))
        verb_idx = next(
            (i for i, w in enumerate(keywords) if _clean(w) in ACTION_VERBS_EN),
            None,
        )
        if verb_idx is None:
            return " ".join(keywords[:max_kw])

        # Keep the verb and fill the remaining slots with the closest keywords
        # on either side, then emit them in the original order.
        chosen = {verb_idx}
        left, right = verb_idx - 1, verb_idx + 1
        while len(chosen) < max_kw and (left >= 0 or right < len(keywords)):
            if right < len(keywords):
                chosen.add(right)
                right += 1
            if len(chosen) >= max_kw:
                break
            if left >= 0:
                chosen.add(left)
                left -= 1
        return " ".join(keywords[i] for i in sorted(chosen))

    # ── Internal: smart query builder ────────────────────────────
    _STYLE_WORDS: set[str] = {
        "cinematic", "photography", "dramatic", "lighting", "atmospheric",
        "16:9", "moody", "high", "contrast", "professional", "dark",
        "atmosphere", "slow", "motion", "tracking", "shot", "aerial",
        "overhead", "style", "film", "video", "stock", "vertical",
        "establishing", "angle", "footage", "composition", "documentary",
        # NOTE: "historical" is intentionally NOT a style word anymore —
        # it is a real content signal (era anchor) that must survive
        # query building so historical scenes stay period-anchored.
        "depth", "field", "color", "grading", "grade",
    }

    @staticmethod
    def _build_search_query(
        query: str,
        variation: str | None = None,
        theme_keywords: list[str] | None = None,
        theme_ctx = None,  # ThemeContext object (v8 — full context)
        max_len: int = 100,
        era_enabled: bool = True,
        scene_text: str = "",
    ) -> str:
        """Build a search query that fuses scene-specific narrative content with
        video-level theme context.

        ``scene_text`` (the scene's narration) grounds recurring labels (money,
        expedition, archive) in observable staging via ``enrich_scene_query``.
        ``fetch_for_block`` passes the block's ``texto`` so direct callers get
        the same grounding as the main ``fetch_for_script`` path (P7).

        Strategy (v9 — full ThemeContext fusion + era anchoring):
        1. Extract scene narrative keywords from the LLM query (primary subject)
        2. Resolve a HIGH-priority era anchor (e.g. "17th century wooden sailing
           ship") from ThemeContext.era_decade/era when the scene is historical.
           Its budget is reserved BEFORE the rest is split, so it is never the
           first thing trimmed.
        3. Add primary_subject / genre from ThemeContext as contextual anchors
        4. Add 1-2 theme keywords as additional anchors (dedup with anchors above)
        5. Filter out forbidden elements from the final query
        6. Fit all within ``max_len`` chars, trimming from lowest priority.

        The scene narrative content always leads the query so stock APIs weight it
        higher. Theme context fields serve as contextual anchors.
        """
        # Ground recurring labels (money, expedition, archive investigation)
        # in actions/period objects before allocating the strict stock budget.
        from pipeline.cinematic_staging import enrich_scene_query, sanitize_person_query
        query = enrich_scene_query(query, theme_ctx, scene_text=scene_text)
        query = sanitize_person_query(query)

        # 1. Extract scene topic keywords (strip style words, keep content nouns)
        words = query.split()
        scene_keywords = [w for w in words if w.lower() not in MediaFetcher._STYLE_WORDS]
        if not scene_keywords:
            scene_keywords = [w for w in words]  # fallback: all words

        # If both query and theme are empty, return the original query as-is
        has_theme_data = bool(theme_keywords or (theme_ctx and (
            theme_ctx.primary_subject or theme_ctx.era_decade or theme_ctx.genre
        )))
        if not scene_keywords and not has_theme_data:
            return query.strip()[:max_len]

        # 2. Era anchor — HIGH priority for historical scenes (v9).
        #    Resolved deterministically from the ThemeContext era fields
        #    (era_terms.era_anchor). Returns None for timeless/present/future
        #    eras, in which case behavior stays era-agnostic.
        era_phrase: str | None = None
        if era_enabled and theme_ctx:
            from pipeline.era_terms import era_anchor
            try:
                era_phrase = era_anchor(theme_ctx.era_decade, theme_ctx.era)
            except Exception:
                era_phrase = None

        # 2b. Gather contextual anchors from ThemeContext (primary_subject / genre).
        #     Era is NOT added here when era_phrase resolved (it is appended
        #     separately with reserved budget).
        ctx_anchors: list[str] = []
        if theme_ctx:
            # Primary subject keywords (e.g. "ancient Egyptian civilization")
            if theme_ctx.primary_subject:
                ps_words = [w for w in theme_ctx.primary_subject.split()
                           if w.lower() not in MediaFetcher._STYLE_WORDS]
                ctx_anchors.extend(ps_words[:3])
            # Era/decade as low-priority anchor ONLY when no era_phrase resolved
            if not era_phrase:
                if theme_ctx.era_decade and theme_ctx.era_decade.lower() not in ("atemporal", "presente", ""):
                    ctx_anchors.append(theme_ctx.era_decade)
                elif theme_ctx.era and theme_ctx.era.lower() not in ("atemporal", "presente", ""):
                    # era field might be like "siglo_XIII" — extract meaningful part
                    era_clean = theme_ctx.era.replace("_", " ").strip()
                    if era_clean and len(era_clean) <= 15:
                        ctx_anchors.extend(era_clean.split()[:2])
            # Genre as anchor (only if not generic "documental")
            if theme_ctx.genre and theme_ctx.genre.lower() not in ("documental", "documentary", ""):
                genre_clean = theme_ctx.genre.replace("_", " ").strip()
                ctx_anchors.extend(genre_clean.split()[:2])

        # Dedup ctx_anchors against scene part (to be done after scene_part is built)
        ctx_anchors = list(dict.fromkeys(ctx_anchors))  # preserve order, remove dups

        # 3. Allocate character budget — the era anchor gets a RESERVED slice
        #    first (enough for phrases like "17th century wooden sailing ship"
        #    up to min(35, max(20, 35% of max_len)) chars) so it always fits
        #    and is never trimmed before the scene content.
        era_budget = 0
        if era_phrase:
            era_budget = min(max_len, len(era_phrase) + 1)
            era_budget = min(era_budget, max(20, int(max_len * 0.35)))
        remaining = max_len - era_budget

        #    scene: ~60% of remaining (narrative subject — primary visual content)
        #    ctx_anchors: ~15% (primary_subject / genre — defines visual world)
        #    theme: ~15% (theme_keywords_en — complementary anchors)
        #    variation: ~10% (visual diversity — lowest priority, dropped first)
        variation_budget = min(12 if variation else 0, max(0, remaining))
        theme_budget = min(15, max(0, remaining - variation_budget))
        ctx_budget = min(15, max(0, remaining - variation_budget - theme_budget))
        scene_budget = max(0, remaining - variation_budget - ctx_budget - theme_budget)

        # 4. Build scene narrative part (fit within scene_budget chars)
        scene_part = ""
        for w in scene_keywords:
            candidate = f"{scene_part} {w}".strip()
            if len(candidate) <= scene_budget:
                scene_part = candidate
            else:
                break  # budget exhausted
        if not scene_part:
            if scene_keywords:
                scene_part = scene_keywords[0][:scene_budget]  # first word, truncated
            elif has_theme_data:
                # No scene keywords — build from context anchors + theme keywords instead
                remaining = max_len - era_budget - (len(variation) + 1 if variation else 0)
                all_anchors = ctx_anchors[:2] + (theme_keywords or [])
                for kw in all_anchors[:3]:
                    candidate = f"{scene_part} {kw}".strip()
                    if len(candidate) <= max(remaining, 10):
                        scene_part = candidate
                    else:
                        break
                ctx_anchors = []  # already consumed
                theme_keywords = None  # already consumed

        # 5. Build ctx_anchor part (primary_subject/genre — max 2 keywords, dedup)
        ctx_part = ""
        if ctx_anchors:
            scene_lower = scene_part.lower()
            fresh_anchors = [a for a in ctx_anchors[:2] if a.lower() not in scene_lower]
            remaining = max_len - len(scene_part) - era_budget - len(variation if variation else "") - 1
            for kw in fresh_anchors:
                candidate = f"{ctx_part} {kw}".strip()
                if len(candidate) <= max(remaining, 8):
                    ctx_part = candidate
                else:
                    break

        # 6. Build theme context part (theme_keywords — max 2 keywords, dedup with scene AND ctx)
        theme_part = ""
        if theme_keywords:
            scene_and_ctx = (scene_part + " " + ctx_part).lower()
            fresh_keywords = [
                kw for kw in theme_keywords[:2]
                if kw.lower() not in scene_and_ctx
            ]
            remaining = max_len - len(scene_part) - era_budget - len(ctx_part)
            if variation:
                remaining -= (len(variation) + 1)  # space + variation
            for kw in fresh_keywords:
                candidate = f"{theme_part} {kw}".strip()
                if len(candidate) <= max(remaining, 10):
                    theme_part = candidate
                else:
                    break

        # 7. Assemble: scene (primary) + era anchor (HIGH priority, after subject)
        #    + ctx_anchor (visual world) + variation (diversity) + theme (anchor)
        parts = [scene_part]
        era_used = False
        if era_phrase:
            # Avoid duplicating an era anchor the LLM query already carries
            # (e.g. "17th century wooden sailing ship arctic ice crew")
            anchor_prefix = " ".join(era_phrase.split()[:2])
            if anchor_prefix and anchor_prefix not in scene_part.lower():
                parts.append(era_phrase)
                era_used = True
        if ctx_part:
            parts.append(ctx_part)
        if variation:
            parts.append(variation)
        if theme_part:
            parts.append(theme_part)

        result = " ".join(parts)

        # 7b. Historical guard: append "historical" at the end for historical
        #     eras whose anchor does not already carry it, if the query has room.
        if era_used and "historical" not in era_phrase.lower():
            guard_candidate = f"{result} historical"
            if len(guard_candidate) <= max_len:
                result = guard_candidate

        # 8. Final safety: if still over budget, trim from right at last complete word
        #    (trims variation/theme first — the era anchor is protected by its
        #    reserved budget and sits before them).
        if len(result) > max_len:
            result = result[:max_len].rsplit(" ", 1)[0]

        # 9. Forbidden elements safety net (v8): strip any word from the
        #    forbidden_elements list that may have slipped into the query
        if theme_ctx and theme_ctx.forbidden_elements:
            result_lower = result.lower()
            for forbidden in theme_ctx.forbidden_elements:
                fb_lower = forbidden.lower().strip()
                if fb_lower and fb_lower in result_lower:
                    # Remove the forbidden word/phrase from the query
                    import re as _re
                    result = _re.sub(r'\b' + _re.escape(forbidden) + r'\b', '', result, flags=_re.IGNORECASE)
                    result = _re.sub(r'\s{2,}', ' ', result).strip()
                    logger.warning(
                        "Forbidden element '%s' removed from search query (query was: %r)",
                        forbidden, result or "(empty after removal)",
                    )
                    if not result or len(result) < 5:
                        # Query destroyed by forbidden removal — rebuild without the forbidden word's context
                        result = " ".join([p for p in parts if forbidden.lower() not in p.lower()])
                        if not result:
                            result = query.strip()[:max_len]  # fallback to original

        return result
    @staticmethod
    def _sanitize_for_pixabay(query: str, max_len: int = 100) -> str:
        """Truncate a query to Pixabay's 100-char limit at the last complete word.
        
        This is a safety net — ``_build_search_query`` should normally produce
        queries that fit, but this catches any edge cases.
        """
        if len(query) <= max_len:
            return query
        return query[:max_len].rsplit(" ", 1)[0]


def _strip_theme_keywords(query: str, theme_keywords: list[str]) -> str:
    """Remove theme keywords from a search query.

    Used as a retry fallback when theme-injected queries return no results.
    The original LLM-generated query keywords are preserved; only the theme
    keywords that were injected by ``_build_search_query`` are stripped.

    Args:
        query: The full query (potentially including theme keywords).
        theme_keywords: The theme keywords to remove.

    Returns:
        A cleaned query with theme keywords removed.
    """
    if not theme_keywords or not query:
        return query

    theme_lower = set(kw.lower().strip() for kw in theme_keywords if kw.strip())
    words = query.split()
    cleaned = [w for w in words if w.lower().strip() not in theme_lower]
    return " ".join(cleaned) if cleaned else query
