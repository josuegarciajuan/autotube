"""YouTube thumbnail generator using Pillow + Pollo AI.

Supports two modes:
1. Classic: extract frame from video + overlay text (Pillow only)
2. Viral v2: 4-phase pipeline — Style Engine → Brainstorming →
   Pollo AI generation + QC → Composition with 4K badge
"""

import hashlib
import json
import logging
import os
import random
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance

from config.settings import THUMBNAILS_DIR
from api.services.packaging_policy import validate_thumbnail_overlay
from pipeline import thumbnail_color as tcolor
from pipeline.thumbnail_art_director import (
    ArtDirection,
    ThumbnailArtDirector,
    build_recent_context,
)

# ── Default thumbnail dimensions (overridable per channel via config_bridge) ──
THUMBNAIL_WIDTH = 1280
THUMBNAIL_HEIGHT = 720
THUMBNAIL_FONT_SIZE = 56
THUMBNAIL_BORDER_WIDTH = 5
CANAL_DISPLAY_NAME = "Autotube"
COLOR_PALETTE: dict = {"primary": (180, 30, 30)}

logger = logging.getLogger(__name__)


# ── Font registry ──────────────────────────────────────────────
# Maps short font-family names to a priority-ordered list of
# absolute TTF paths.  The first file found on disk wins.
_ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")

_FONT_REGISTRY: dict[str, list[str]] = {
    # Anton (SIL OFL, assets/fonts/OFL.txt): tipografía condensada de alto
    # impacto, la más usada en miniaturas con CTR alto. Si el fichero no
    # está, cae a DejaVuSans-Bold automáticamente.
    "impact_condensed": [
        os.path.join(_ASSETS_DIR, "fonts", "Anton-Regular.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "DejaVuSans-Bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "DejaVuSerif-Bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    ],
    "LiberationSerif-Bold": [
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    ],
    "DejaVuSansCondensed-Bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
    ],
    "NimbusSansNarrow-Bold": [
        "/usr/share/fonts/opentype/urw-base35/NimbusSansNarrow-Bold.otf",
    ],
}

# Default sans-serif candidates (used when font_name is not in registry)
_FONT_FALLBACK_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-Regular.ttf",
]


def _find_font(size: int, bold: bool = False,
               font_name: str | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Find an available TrueType font, falling back to default.

    Args:
        size: Font size in points.
        bold: When True AND font_name is None, prefer a Bold weight.
        font_name: Optional registry key (e.g. ``\"DejaVuSerif-Bold\"``).
            If the key exists in ``_FONT_REGISTRY`` those exact paths
            are tried first.  Otherwise the standard sans-serif
            candidates are used.
    """
    # ── 1. Try named registry entry ─────────────────────────────
    if font_name and font_name in _FONT_REGISTRY:
        for path in _FONT_REGISTRY[font_name]:
            if Path(path).exists():
                return ImageFont.truetype(path, size)
        logger.warning("Registered font %r not found on disk; falling back.", font_name)

    # ── 2. Standard sans-serif fallback ─────────────────────────
    candidates = list(_FONT_FALLBACK_CANDIDATES)
    if not bold and "Bold" in candidates[0]:
        # Push the first (bold) candidate to the end so regular is tried first
        candidates = candidates[1:] + [candidates[0]]

    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)

    logger.warning("No TrueType font found; using default bitmap font.")
    return ImageFont.load_default()


def _fit_font_size(draw, text: str, start_size: int, max_width: int,
                   min_size: int, bold: bool = True,
                   font_name: str | None = None):
    """Reduce el tamaño hasta que *text* quepa en *max_width* píxeles.

    Devuelve ``(size, font)``. Garantiza que el overlay nunca desborda el
    lienzo sea cual sea el ancho real de los glifos (Fase 2 curiosidad
    oscura: antes el tamaño era fijo por altura y un L1 dentro de
    presupuesto podía pintar 1403px sobre un lienzo de 1280px).
    """
    size = max(int(min_size), int(start_size))
    while size > min_size:
        font = _find_font(size, bold=bold, font_name=font_name)
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            return size, font
        size -= max(2, int(size * 0.06))
    return min_size, _find_font(min_size, bold=bold, font_name=font_name)


def resolve_allow_faces(cfg) -> bool:
    """Resuelve si la miniatura puede usar caras, unificando la config del canal.

    ``THUMBNAIL_FACE_ROLE`` es la fuente canónica:
      - "auto" (default): la política decide por tipo de sujeto (cara solo cuando
        el sujeto es una persona) — conserva variedad y evita la repetición.
      - "allow"/"protagonist"/"supporting"/"on": permite caras.
      - "none"/"deny"/"off": prohíbe caras.
    Si el canal no define FACE_ROLE, se respeta el legacy ``THUMBNAIL_ALLOW_FACES``
    (default True). Antes el código solo leía ``THUMBNAIL_ALLOW_FACES`` y el
    ``THUMBNAIL_FACE_ROLE`` documentado en defaults quedaba muerto.
    """
    role = str(getattr(cfg, "THUMBNAIL_FACE_ROLE", "auto") or "auto").strip().lower()
    if role in ("none", "deny", "off", "false", "no"):
        return False
    if role in ("allow", "on", "true", "yes", "protagonist", "supporting"):
        return True
    # "auto" (o valor desconocido) → legacy allow_faces (default True).
    return bool(getattr(cfg, "THUMBNAIL_ALLOW_FACES", True))


class ThumbnailMaker:
    """Generates YouTube thumbnails with image, gradient overlay, and title text."""

    def __init__(self, config=None):
        if config is None:
            from config.config_bridge import get_channel_config
            from config import settings
            if not settings.ACTIVE_CHANNELS:
                raise ValueError("No active channel is available for ThumbnailMaker")
            config = get_channel_config(settings.ACTIVE_CHANNELS[0])
        self.width = getattr(config, "THUMBNAIL_WIDTH", THUMBNAIL_WIDTH)
        self.height = getattr(config, "THUMBNAIL_HEIGHT", THUMBNAIL_HEIGHT)
        self.font_size = getattr(config, "THUMBNAIL_FONT_SIZE", THUMBNAIL_FONT_SIZE)
        self.border_width = getattr(config, "THUMBNAIL_BORDER_WIDTH", THUMBNAIL_BORDER_WIDTH)
        self.palette = getattr(config, "COLOR_PALETTE", COLOR_PALETTE)
        self.channel_name = getattr(config, "CANAL_DISPLAY_NAME", CANAL_DISPLAY_NAME)
        self.output_dir = Path(getattr(config, "THUMBNAILS_DIR", THUMBNAILS_DIR))
        self._channel_cfg = config
        self._last_raw_base: Path | None = None  # raw Pollo image before F4 composition

        # ── Per-channel thumbnail customisation (v2.1) ──────────
        self.font_family = getattr(config, "THUMBNAIL_FONT_FAMILY", "DejaVuSans-Bold")
        # Tipografía de impacto (dic 2026): las miniaturas de referencia usan
        # una condensada gruesa (Anton). Si el canal no ha elegido otra, la
        # serif/sans por defecto se sustituye cuando la fuente está instalada.
        if getattr(config, "THUMBNAIL_FONT_IMPACT_OVERRIDE", True) and \
                str(self.font_family) in ("DejaVuSans-Bold", "", "None"):
            self.font_family = "impact_condensed"
        # Style-driven typography: ancient_mystery → serif, distress_signal →
        # condensed. Config-driven (not slug-hardcoded) so a new channel of the
        # same visual profile inherits the right voice automatically.
        _by_style = getattr(config, "THUMBNAIL_FONT_FAMILY_BY_STYLE", None) or {}
        _visual_style = str(getattr(config, "THUMBNAIL_VISUAL_STYLE", "") or "")
        if (_visual_style in _by_style
                and self.font_family in ("", "DejaVuSans-Bold", None)):
            self.font_family = _by_style[_visual_style]
        self.border_color = self._parse_color(
            getattr(config, "THUMBNAIL_BORDER_COLOR", "#CC0000")
        )
        self.show_4k_badge = getattr(config, "THUMBNAIL_SHOW_4K_BADGE", True)
        self.text_stroke_width = getattr(config, "THUMBNAIL_TEXT_STROKE_WIDTH", 0)
        self.text_stroke_color = self._parse_color(
            getattr(config, "THUMBNAIL_TEXT_STROKE_COLOR", "#000000")
        )

        # ── Rescue-themed overlays (distress signal style) ────────
        self.rescue_mayday = getattr(config, "THUMBNAIL_RESCUE_MAYDAY", False)
        self.rescue_coordinates = getattr(config, "THUMBNAIL_RESCUE_COORDINATES", False)
        self.rescue_sin_senal = getattr(config, "THUMBNAIL_RESCUE_SIN_SENAL", False)

        # ── Medical-themed overlays (clinical_mystery style) ───────
        self.medical_ecg = getattr(config, "THUMBNAIL_MEDICAL_ECG", False)
        self.medical_cross = getattr(config, "THUMBNAIL_MEDICAL_CROSS", False)
        self.medical_diagnosis = getattr(config, "THUMBNAIL_MEDICAL_DIAGNOSIS", False)

        # ── v3 (tema-primero): diversidad, color por contenido, énfasis ──
        self.color_mode = str(getattr(config, "THUMBNAIL_COLOR_MODE", "image_content"))
        self.layout_pool = list(getattr(config, "THUMBNAIL_LAYOUT_POOL", None) or [])
        self.layout_history_depth = int(getattr(config, "THUMBNAIL_LAYOUT_HISTORY_DEPTH", 3))
        self.accent_hue_distance_min = int(
            getattr(config, "THUMBNAIL_ACCENT_HUE_DISTANCE_MIN", 40)
        )
        self.emphasis_enabled = bool(getattr(config, "THUMBNAIL_EMPHASIS_ENABLED", True))
        self.typography_pool = list(
            getattr(config, "THUMBNAIL_TYPOGRAPHY_POOL", None) or [self.font_family]
        ) or [self.font_family]
        self.frame_style = str(getattr(config, "THUMBNAIL_FRAME_STYLE", "corner_marks"))
        self.thematic_overlays_enabled = bool(
            getattr(config, "THUMBNAIL_THEMATIC_OVERLAYS_ENABLED", False)
        )
        self.art_director = ThumbnailArtDirector()
        # Filled by make_viral_thumbnail so phase_metadata can recompose stably.
        self._last_art_direction: ArtDirection | None = None
        self._last_color_plan: dict | None = None
        self._last_face_chip_path = "__unset__"  # marker: None = resolved "no face"
        # W3: the OverlaySpec actually painted in the last composition.
        self.last_overlay_spec = None
        # W6: strategy labels of the last A/B variant batch (for attribution).
        self.last_variant_strategies: list[str] = []
        # Nov 2026 (CTR round): deterministic QC of the last composed image.
        self.last_qc_result = None
        self.last_text_meta: dict = {}
        # Composition safety caps: the old ×1.3 double-boost crushed shadows.
        self.max_dark_ratio = float(getattr(config, "THUMBNAIL_MAX_DARK_RATIO", 0.35))
        self.max_gradient_opacity = int(
            getattr(config, "THUMBNAIL_MAX_GRADIENT_OPACITY", 130)
        )
        self.max_vignette = float(getattr(config, "THUMBNAIL_MAX_VIGNETTE", 0.15))
        self.contrast_boost_max = float(
            getattr(config, "THUMBNAIL_CONTRAST_BOOST_MAX", 1.25)
        )
        self.saturation_max = float(getattr(config, "THUMBNAIL_SATURATION_MAX", 1.15))
        self.salient_crop_enabled = bool(
            getattr(config, "THUMBNAIL_SALIENT_CROP", True)
        )
        self.text_panel_mode = str(
            getattr(config, "THUMBNAIL_TEXT_PANEL_MODE", "auto")
        ).lower()
        self.text_panel_opacity = int(
            getattr(config, "THUMBNAIL_TEXT_PANEL_OPACITY", 120)
        )
        self.badge_font_px = int(
            getattr(config, "THUMBNAIL_BADGE_FONT_PX", 40)
        )
        self.face_role_policy = str(
            getattr(config, "THUMBNAIL_FACE_ROLE_POLICY", "person_only")
        ).lower()
        # Dic 2026: cuota mixta de rostros por canal (~40 %) e identidad visual.
        self.face_target_ratio = float(getattr(config, "THUMBNAIL_FACE_TARGET_RATIO", 0.4))
        try:
            self.face_window = max(1, int(getattr(config, "THUMBNAIL_FACE_WINDOW", 20)))
        except (TypeError, ValueError):
            self.face_window = 20
        try:
            self.face_max_streak = max(1, int(getattr(config, "THUMBNAIL_FACE_MAX_STREAK", 2)))
        except (TypeError, ValueError):
            self.face_max_streak = 2
        self.identity = dict(getattr(config, "THUMBNAIL_IDENTITY", None) or {})

        self.font = _find_font(self.font_size, bold=True,
                               font_name=self.font_family)
        self.font_small = _find_font(int(self.font_size * 0.65), bold=True,
                                      font_name=self.font_family)

    # ── Layout-driven composition profiles ──────────────────────
    # Each layout maps to a set of visual complexity flags.
    # The F4 composition engine reads this dict to decide which
    # elements (insets, badge, border weight, gradient opacity,
    # vignette strength, number of text lines) are applied.
    LAYOUT_COMPOSITION: dict = {
        # ── legacy layouts (kept for backwards compatibility) ──
        "shock_closeup": {
            "show_insets": False,
            "show_badge": False,
            "show_border": True,
            "border_width_factor": 0.5,
            "gradient_opacity": 120,
            "gradient_start_pct": 0.35,
            "text_lines": 1,
            "vignette_strength": 0.4,
            "text_position": "bottom",
        },
        "dark_reveal": {
            "show_insets": True,
            "inset_count": 1,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 0.7,
            "gradient_opacity": 120,
            "gradient_start_pct": 0.45,
            "text_lines": 2,
            "vignette_strength": 0.4,
            "text_position": "bottom",
        },
        "split_face": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 1.0,
            "gradient_opacity": 140,
            "gradient_start_pct": 0.40,
            "text_lines": 2,
            "vignette_strength": 0.5,
            "text_position": "bottom",
        },
        "classified_document": {
            "show_insets": True,
            "inset_count": 2,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 1.0,
            "gradient_opacity": 200,
            "gradient_start_pct": 0.50,
            "text_lines": 2,
            "vignette_strength": 0.7,
            "text_position": "bottom",
        },
        "incomplete_puzzle": {
            "show_insets": True,
            "inset_count": 1,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 0.8,
            "gradient_opacity": 150,
            "gradient_start_pct": 0.45,
            "text_lines": 2,
            "vignette_strength": 0.55,
            "text_position": "bottom",
        },
        # ── v3 topic-first layouts ──
        "topic_hero": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 1.0,
            "gradient_opacity": 150,
            "gradient_start_pct": 0.50,
            "text_lines": 2,
            "vignette_strength": 0.35,
            "text_position": "bottom",
        },
        "subject_closeup": {
            "show_insets": False,
            "show_badge": False,
            "show_border": True,
            "border_width_factor": 0.6,
            "gradient_opacity": 130,
            "gradient_start_pct": 0.42,
            "text_lines": 1,
            "vignette_strength": 0.40,
            "text_position": "bottom",
        },
        "artifact_document": {
            "show_insets": True,
            "inset_count": 2,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 0.9,
            "gradient_opacity": 190,
            "gradient_start_pct": 0.50,
            "text_lines": 2,
            "vignette_strength": 0.60,
            "text_position": "bottom",
        },
        "split_diagonal": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 0.9,
            "gradient_opacity": 145,
            "gradient_start_pct": 0.45,
            "text_lines": 2,
            "vignette_strength": 0.40,
            "text_position": "bottom",
        },
        "negative_space_top": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 0.8,
            "gradient_opacity": 135,
            "gradient_start_pct": 0.00,
            "gradient_inverted": True,
            "text_lines": 2,
            "vignette_strength": 0.35,
            "text_position": "top",
        },
        "center_burst": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 1.0,
            "gradient_opacity": 120,
            "gradient_start_pct": 0.35,
            "text_lines": 1,
            "vignette_strength": 0.55,
            "text_position": "center",
        },
        "portrait_hero": {
            "show_insets": False,
            "show_badge": True,
            "show_border": True,
            "border_width_factor": 1.0,
            "gradient_opacity": 130,
            "gradient_start_pct": 0.45,
            "text_lines": 1,
            "vignette_strength": 0.45,
            "text_position": "bottom",
        },
    }

    def make(
        self, image_path: Path, title: str, channel_name: str | None = None,
        overlay_text: str | None = None,
    ) -> Path:
        """Create thumbnail from base image + title text.

        Steps:
        1. Load image → resize to 1280x720 center crop
        2. Dark gradient overlay on bottom 40%
        3. Text overlay (52pt, bold white with dark shadow) centered bottom third
           - If overlay_text is provided, it's used for the visual text (short, punchy, 3-5 words)
           - Otherwise, the full title is used (word-wrapped to max 2 lines)
        4. 4px border in accent color
        5. Save as JPEG to THUMBNAILS_DIR

        Returns Path to generated thumbnail.
        """
        image_path = Path(image_path)
        channel = channel_name or self.channel_name

        img = Image.open(image_path).convert("RGB")
        img = self._resize_center_crop(img)

        overlay = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        draw_overlay = ImageDraw.Draw(overlay)

        overlay = self._draw_gradient_overlay(overlay, draw_overlay)
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

        draw = ImageDraw.Draw(img)
        
        # Use overlay_text for the visual if provided (short, punchy marketing text)
        text_for_visual = overlay_text.strip() if overlay_text else title
        lines = self._wrap_text(draw, text_for_visual, max_width=int(self.width * 0.85), max_lines=2)

        self._draw_text_with_shadow(draw, lines)

        if self.border_width > 0:
            accent = self.palette.get("accent", (200, 160, 40))
            for i in range(self.border_width):
                draw.rectangle(
                    [i, i, self.width - 1 - i, self.height - 1 - i],
                    outline=accent,
                )

        slug = self._slugify(title)[:50]
        out_path = self.output_dir / f"thumb_{slug}.jpg"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "JPEG", quality=90)
        logger.info("Thumbnail saved: %s", out_path)
        return out_path

    def make_from_video_frame(
        self, video_path: Path, title: str, overlay_text: str | None = None,
    ) -> Path:
        """Extract first frame via moviepy, then apply make().
        
        Args:
            video_path: Path to the MP4 video file
            title: YouTube title (used for filename slug)
            overlay_text: Optional short punchy text for thumbnail visual (3-5 words).
                          If not provided, the title text is used.
        """
        try:
            from moviepy import VideoFileClip
        except ImportError:
            logger.error("moviepy not installed; cannot extract frame.")
            raise

        video_path = Path(video_path)
        clip = VideoFileClip(str(video_path))
        frame_path = self.output_dir / f"_frame_{video_path.stem}.png"
        duration = clip.duration() if callable(clip.duration) else clip.duration
        clip.save_frame(frame_path, t=duration * 0.15)
        clip.close()

        thumb = self.make(frame_path, title, overlay_text=overlay_text)
        try:
            frame_path.unlink()
        except OSError:
            pass
        return thumb

    # ── Viral Thumbnail v2 (4-phase pipeline) ───────────────────

    def make_viral_thumbnail(
        self,
        title: str,
        overlay_text: str = "",
        keywords: list | None = None,
        scene_images: list | None = None,
        script_text: str = "",
        canal_slug: str = "",
        channel_display_name: str = "",
        channel_description: str = "",
        channel_theme: str = "",
        base_image_path: Path | None = None,
        video_id: int = 0,
        art_direction: ArtDirection | None = None,
        overlay_spec=None,
    ) -> Path:
        """Create a CTR-optimized viral thumbnail using the 4-phase pipeline.

        Pipeline:
        F1. Style Engine → decide/load channel visual style (cached).
        F2. Brainstorming → psychology + marketing agents design the brief.
        F3. Image Gen + QC → Pollo AI generates 2 images, LLM reviews quality.
        F4. Composition → color grade + gradient + text + 4K badge + border.

        Args:
            title: Full YouTube title.
            overlay_text: Pre-computed marketing text (from metadata phase).
                If empty, the brainstorming agent will generate one.
            keywords: SEO keywords for context.
            scene_images: Existing video scene images (paths); one is reused
                as the inset recuadro image when available. No extra AI
                image generation is performed for the inset.
            script_text: First ~1500 chars of script for context.
            canal_slug: Channel slug for cache key (e.g. "canal2").
            channel_display_name: Display name for style engine.
            channel_description: About section for style engine.
            channel_theme: Theme summary for style engine.
            base_image_path: If provided, SKIP Pollo AI generation and
                only recompose the text overlay on this existing image.
                Used by phase_metadata() to avoid regenerating the image.
            video_id: Database video ID for per-video unique naming
                and per-channel subdirectory placement.
            art_direction: Pre-resolved direction (from a previous call). When
                provided, the brainstorm/layout/color selection is NOT re-run,
                so a recompose keeps the same layout and palette.

        Returns:
            Path to the generated thumbnail JPEG.
        """
        slug = canal_slug or ""

        # ── F1: Style Engine (cached per channel) ──────────────
        logger.info("[Thumbnail v2] F1: Loading channel style for %s", slug)
        style = self._get_or_create_style(
            slug=slug,
            channel_name=channel_display_name or self.channel_name,
            description=channel_description,
            theme=channel_theme,
            keywords=keywords or [],
        )

        # ── Diversity memory: recent thumbnails of this channel ──
        recent_context = self._load_recent_context(slug, video_id)

        # ── F2: Brainstorming ──────────────────────────────────
        logger.info("[Thumbnail v2] F2: Brainstorming thumbnail concept")
        brief = self._run_brainstorm(
            script_text=script_text,
            title=title,
            keywords=keywords or [],
            style=style,
            channel_name=channel_display_name or self.channel_name,
            channel_theme=channel_theme,
            recent_context=recent_context,
        )

        # ── Raw text proposals (reconciled into an OverlaySpec after art
        # direction, so we never validate/paint two different strings). ──
        text_gancho = getattr(brief, "text_gancho", "") or ""
        text_complemento = getattr(brief, "text_complemento", "") or ""
        badge_text = getattr(brief, "badge_text", "") or ""
        if overlay_text and not (text_gancho or text_complemento):
            from pipeline.packaging_brief import split_overlay_text
            text_gancho, text_complemento = split_overlay_text(overlay_text)

        # ── F2b: Art direction (subject-first + diversity) ─────
        # Recompose (phase_metadata) reuses the direction chosen in phase_video
        # so the layout/colour do not change between the two passes.
        if art_direction is None and base_image_path and self._last_art_direction is not None:
            art_direction = self._last_art_direction
        if art_direction is None:
            allow_faces = resolve_allow_faces(self._channel_cfg)
            art_direction = self.art_director.plan(
                title=title,
                script_text=script_text,
                style=style,
                raw_subject_type=brief.subject_type,
                primary_subject=brief.primary_subject or title,
                raw_main=brief.provider_main,
                raw_face=brief.provider_face,
                color_intent=brief.color_intent,
                emphasis_word=brief.emphasis_word,
                layout_pool=self.layout_pool,
                recent_context=recent_context,
                allow_faces=allow_faces,
                preferred_layout=getattr(brief, "layout", "") or "",
                video_id=video_id,
                face_role_policy=self.face_role_policy,
                **self._face_policy_kwargs(recent_context),
            )
        from pipeline.thumbnail_face_policy import face_stats
        logger.info(
            "[Thumbnail v3] face quota: %s",
            face_stats(recent_context.get("faces") or [], window=self.face_window),
        )
        # Make the chosen layout authoritative for the recompose.
        brief.layout = art_direction.layout
        self._last_art_direction = art_direction
        logger.info(
            "[Thumbnail v3] art direction: subject=%s face=%s providers=%s/%s layout=%s",
            art_direction.subject_type, art_direction.face_role,
            art_direction.provider_main, art_direction.provider_face,
            art_direction.layout,
        )

        # ── W3: OverlaySpec — single authority for the painted text ──
        from pipeline.packaging_brief import (
            OverlaySpec,
            build_overlay_spec,
            render_overlay,
            split_overlay_text,
            validate_overlay_spec,
        )
        incoming = (
            overlay_spec if isinstance(overlay_spec, OverlaySpec)
            else (OverlaySpec.from_dict(overlay_spec) if overlay_spec else OverlaySpec())
        )
        raw_l1 = incoming.l1 or text_gancho
        raw_l2 = incoming.l2 or text_complemento
        if not (raw_l1 or raw_l2) and title:
            from config.llm_helpers import _derive_hook_from_title
            raw_l1, raw_l2 = split_overlay_text(_derive_hook_from_title(title))
        spec = build_overlay_spec(
            title=title,
            cfg=self._channel_cfg,
            script_text=script_text,
            raw_l1=raw_l1,
            raw_l2=raw_l2,
            raw_badge=incoming.badge or badge_text,
            emphasis=incoming.emphasis or art_direction.emphasis_word,
            subject_noun=incoming.subject_noun or art_direction.primary_subject,
            variant_strategy=incoming.variant_strategy,
            source=incoming.source if overlay_spec is not None else "brainstorm",
        )
        spec_reasons, _spec_warnings = validate_overlay_spec(spec, title, self._channel_cfg)
        if spec_reasons:
            logger.warning("[Thumbnail v3] overlay spec rejected: %s", ", ".join(spec_reasons))
            spec = OverlaySpec()
        self.last_overlay_spec = spec
        final_overlay = render_overlay(spec)
        text_gancho, text_complemento, badge_text = spec.l1, spec.l2, spec.badge
        emphasis_word = spec.emphasis
        logger.info(
            "[Thumbnail v3] overlay spec: l1=%r l2=%r badge=%r source=%s",
            spec.l1, spec.l2, spec.badge, spec.source,
        )

        # ── F3: Image Generation + QC ──────────────────────────
        if base_image_path and Path(base_image_path).exists():
            logger.info("[Thumbnail v2] F3: Using existing base image (skip generation)")
            base_image = Path(base_image_path)
        else:
            logger.info(
                "[Thumbnail v3] F3: Generating subject image (provider=%s)",
                art_direction.provider_main,
            )
            base_image = self._generate_subject_image(
                brief=brief, style=style, slug=slug, art=art_direction,
            )

        # Store raw Pollo image BEFORE composition (for metadata phase recompose)
        self._last_raw_base = base_image if not (base_image_path and Path(base_image_path).exists()) else None

        # ── Color plan derived from the content image ──────────
        if base_image_path and self._last_color_plan:
            color_plan = self._last_color_plan
        else:
            color_plan = self._resolve_color_plan(base_image, style, recent_context)
        self._last_color_plan = color_plan
        logger.info(
            "[Thumbnail v3] color: accent=%s text=%s key=%s",
            color_plan.get("accent"), color_plan.get("text"), color_plan.get("color_key"),
        )

        # ── Face chip (secondary only; real stock face) ────────
        if base_image_path and self._last_face_chip_path != "__unset__":
            cached = self._last_face_chip_path
            face_chip_path = Path(cached) if cached else None
        else:
            face_chip_path = self._fetch_face_chip(art_direction, brief, slug)
            self._last_face_chip_path = str(face_chip_path) if face_chip_path else None

        # ── F4: Composition ────────────────────────────────────
        logger.info("[Thumbnail v2] F4: Composing final thumbnail")
        # Reuse an existing video scene image for the inset recuadro —
        # avoids painting the secondary_scene prompt as literal text.
        inset_path = self._pick_inset_image(scene_images, base_image=base_image)
        if inset_path:
            logger.info("[Thumbnail v2] F4: inset recuadro image: %s", inset_path)
        thumb_path = self._compose_final(
            base_image=base_image,
            brief=brief,
            style=style,
            overlay_text=final_overlay,
            title=title,
            canal_slug=slug,
            video_id=video_id,
            text_gancho=text_gancho,
            text_complemento=text_complemento,
            badge_text=badge_text,
            layout=art_direction.layout,
            inset_image_path=inset_path,
            color_plan=color_plan,
            face_chip_path=face_chip_path,
            emphasis_word=emphasis_word,
        )

        logger.info("[Thumbnail v2] ✅ Complete: %s", thumb_path)

        # ── P1 (ago 2026) + v3: registrar estilo, layout y diversidad ──
        if video_id:
            try:
                from database.db_extended import ExtendedDatabase
                db = ExtendedDatabase()
                db.update_video_thumbnail_style(
                    video_id,
                    str(style.get("visual_style", "") or ""),
                    str(getattr(brief, 'layout', '') or ''),
                    color_key=str(color_plan.get("color_key", "") or ""),
                    face_role=art_direction.face_role,
                    subject=art_direction.primary_subject[:120],
                    overlay=render_overlay(spec),
                    badge=spec.badge,
                    emphasis=spec.emphasis,
                    variant_strategy=spec.variant_strategy,
                    overlay_source=spec.source,
                )
            except Exception as exc:
                logger.warning("[Thumbnail v2] thumbnail_style persist failed: %s", exc)

        return thumb_path

    def make_variant_thumbnails(
        self,
        title: str,
        script_text: str = "",
        keywords: list | None = None,
        canal_slug: str = "",
        channel_display_name: str = "",
        channel_description: str = "",
        channel_theme: str = "",
        video_id: int = 0,
        variant_briefs: list | None = None,
        num_variants: int = 3,
        scene_images: list | None = None,
        primary_overlay_spec: dict | None = None,
    ) -> list[Path]:
        """Generate multiple thumbnail variants for A/B testing.
        
        Strategy: generate ONE base image via Pollo AI (expensive),
        then recompose N variants with different text overlays (cheap).
        
        Each variant gets a different ThumbnailBrief from brainstorm_variants()
        or from the provided variant_briefs list. Only F4 (composition) runs
        for each variant — the base image is reused.

        Args:
            title: Full YouTube title.
            script_text: First ~1500 chars of script for context.
            keywords: SEO keywords for context.
            canal_slug: Channel slug for cache key.
            channel_display_name: Display name for style engine.
            channel_description: About section for style engine.
            channel_theme: Theme summary for style engine.
            video_id: Database video ID for unique naming.
            variant_briefs: Optional pre-generated list of ThumbnailBrief.
                If None, brainstorm_variants() is called to generate them.
            num_variants: Number of variants to generate (default 3).
            scene_images: Existing video scene images (paths); one is reused
                as the inset recuadro image when available.

        Returns:
            List of Path objects, one per generated thumbnail variant.
        """
        slug = canal_slug or ""
        # W6: reset per-call so strategy labels never accumulate across batches
        # (a reused maker would otherwise mis-attribute CTR to old strategies).
        self.last_variant_strategies = []
        recent_context = self._load_recent_context(slug, video_id)

        # ── F1: Style Engine (shared, cached) ──────────────────
        style = self._get_or_create_style(
            slug=slug,
            channel_name=channel_display_name or self.channel_name,
            description=channel_description,
            theme=channel_theme,
            keywords=keywords or [],
        )
        
        # ── F2: Generate variant briefs if not provided ───────
        if variant_briefs is None or len(variant_briefs) == 0:
            try:
                from pipeline.thumbnail_brainstorm import ThumbnailBrainstorm
                brainstormer = ThumbnailBrainstorm()
                variant_briefs = brainstormer.brainstorm_variants(
                    script_text=script_text,
                    title=title,
                    keywords=keywords or [],
                    style_profile=style,
                    channel_name=channel_display_name or self.channel_name,
                    channel_theme=channel_theme,
                    num_variants=num_variants,
                    recent_context=recent_context,
                )
            except Exception as exc:
                logger.warning("Brainstorm variants failed: %s — using single brief fallback", exc)
                brief = self._run_brainstorm(
                    script_text=script_text,
                    title=title,
                    keywords=keywords or [],
                    style=style,
                    channel_name=channel_display_name or self.channel_name,
                    channel_theme=channel_theme,
                    recent_context=recent_context,
                )
                variant_briefs = [brief]  # Fallback: single variant
        if not variant_briefs:
            return []

        allow_faces = resolve_allow_faces(self._channel_cfg)

        # ── F3: Generate ONE base image (shared across variants) ──
        logger.info("[Thumbnail v2] F3: Generating shared base image for %d variants", len(variant_briefs))
        art = self.art_director.plan(
            title=title,
            script_text=script_text,
            style=style,
            raw_subject_type=variant_briefs[0].subject_type,
            primary_subject=variant_briefs[0].primary_subject or title,
            raw_main=variant_briefs[0].provider_main,
            raw_face=variant_briefs[0].provider_face,
            color_intent=variant_briefs[0].color_intent,
            emphasis_word=variant_briefs[0].emphasis_word,
            layout_pool=self.layout_pool,
            recent_context=recent_context,
            allow_faces=allow_faces,
            preferred_layout=getattr(variant_briefs[0], "layout", "") or "",
            video_id=video_id,
            face_role_policy=self.face_role_policy,
            **self._face_policy_kwargs(recent_context),
        )
        self._last_art_direction = art
        base_image = self._generate_subject_image(
            brief=variant_briefs[0], style=style, slug=slug, art=art, title=title,
        )
        # Store for metadata recompose
        self._last_raw_base = base_image

        color_plan = self._resolve_color_plan(base_image, style, recent_context)
        self._last_color_plan = color_plan
        face_chip_path = self._fetch_face_chip(art, variant_briefs[0], slug)

        # Reuse an existing video scene image for the inset recuadro
        inset_path = self._pick_inset_image(scene_images, base_image=base_image)

        # ── F4: Compose each variant on the same base image ────
        # Each variant gets a different layout (never repeat within the call)
        # and its own OverlaySpec + strategy (W3/W6).
        try:
            from pipeline.thumbnail_brainstorm import VARIANT_STRATEGIES
        except Exception:  # pragma: no cover - defensive
            VARIANT_STRATEGIES = {}

        variant_paths: list[Path] = []
        self.last_variant_strategies = []
        self.last_variant_qc = None
        variant_specs: list = []
        variant_qc: list[dict] = []
        used_layouts: list[str] = list(recent_context.get("layouts", []) or [])
        for i, brief in enumerate(variant_briefs):
            strategy_key = getattr(brief, "variant_strategy", "") or f"variant_{i+1}"
            l1 = getattr(brief, 'text_gancho', '') or ''
            l2 = getattr(brief, 'text_complemento', '') or ''
            if not (l1 or l2):
                from pipeline.packaging_brief import split_overlay_text
                l1, l2 = split_overlay_text(getattr(brief, 'text_overlay', '') or '')
            badge = getattr(brief, 'badge_text', '') or ''
            from pipeline.packaging_brief import (
                OverlaySpec, build_overlay_spec, render_overlay,
            )
            if i == 0 and primary_overlay_spec:
                # The curated packaging spec (metadata phase) is the primary
                # arm. Before nov 2026 the worker uploaded variant 1 from a
                # second brainstorm, so the persisted overlay was never the
                # one painted — and the painted copy could be truncated.
                spec = OverlaySpec.from_dict(primary_overlay_spec)
                spec = build_overlay_spec(
                    title=title,
                    cfg=self._channel_cfg,
                    script_text=script_text,
                    raw_l1=spec.l1,
                    raw_l2=spec.l2,
                    raw_badge=spec.badge,
                    emphasis=spec.emphasis,
                    subject_noun=spec.subject_noun or art.primary_subject,
                    variant_strategy=strategy_key,
                    source=spec.source or "metadata",
                )
            else:
                spec = build_overlay_spec(
                    title=title,
                    cfg=self._channel_cfg,
                    script_text=script_text,
                    raw_l1=l1,
                    raw_l2=l2,
                    raw_badge=badge,
                    emphasis=getattr(brief, 'emphasis_word', '') or art.emphasis_word,
                    subject_noun=art.primary_subject,
                    variant_strategy=strategy_key,
                    source="brainstorm",
                )
            # Keep the brief in sync with the reconciled spec so the painter
            # and the persisted overlay can never diverge.
            brief.text_gancho = spec.l1
            brief.text_complemento = spec.l2
            brief.badge_text = spec.badge
            brief.emphasis_word = spec.emphasis
            # Rotation: variant i never reuses a layout already used here.
            # Prefer the strategy's own layout pool when it has one.
            strategy_pool = VARIANT_STRATEGIES.get(strategy_key, {}).get("layouts")
            layout = self.art_director.plan(
                title=f"{title}#{i}",
                script_text=script_text,
                style=style,
                raw_subject_type=art.subject_type,
                primary_subject=art.primary_subject,
                layout_pool=strategy_pool or self.layout_pool,
                recent_context={"layouts": used_layouts, "colors": [], "subjects": []},
                allow_faces=allow_faces,
                preferred_layout=getattr(brief, 'layout', '') or "",
                video_id=video_id,
                face_role_policy=self.face_role_policy,
            ).layout
            used_layouts.insert(0, layout)
            brief.layout = layout
            self.last_variant_strategies.append(strategy_key)
            variant_specs.append(spec)

            thumb_path = self._compose_final(
                base_image=base_image,
                brief=brief,
                style=style,
                overlay_text=render_overlay(spec),
                title=title,
                canal_slug=slug,
                video_id=video_id,
                text_gancho=spec.l1,
                text_complemento=spec.l2,
                badge_text=spec.badge,
                layout=layout,
                inset_image_path=inset_path,
                color_plan=color_plan,
                # Diversidad de la variante: la última renuncia al "face chip"
                # (recorte de cara) para que el A/B compare con/sin énfasis de
                # cara en vez de testear tres copias equivalentes.
                face_chip_path=(
                    None if (len(variant_briefs) > 1 and i == len(variant_briefs) - 1)
                    else face_chip_path
                ),
                emphasis_word=spec.emphasis,
                # One distinct file per variant — otherwise all variants
                # collapse onto thumb_{id}.jpg and the A/B test is a no-op.
                output_suffix=f"_v{i + 1}",
            )
            variant_paths.append(thumb_path)
            qc = getattr(self, "last_qc_result", None)
            variant_qc.append({
                "path": str(thumb_path),
                "strategy": strategy_key,
                "score": int(getattr(qc, "score", 0) or 0),
                "issues": list(getattr(qc, "issues", []) or []),
                "spec": spec,
                "layout": layout,
            })
            logger.info(
                "[Thumbnail v2] ✅ Variant %d/%d complete (%s): %s (QC=%s)",
                i + 1, len(variant_briefs), strategy_key, thumb_path,
                getattr(qc, "score", "?"),
            )

        # ── Deterministic winner: best QC score, never blindly variant 1 ──
        # A/B rotation is intentionally disabled (nov 2026). The first element
        # returned is the one the worker uploads, so it must be the best-scored
        # candidate. Ties keep the generation order (primary spec first).
        if len(variant_qc) > 1:
            ordered = sorted(
                enumerate(variant_qc),
                key=lambda pair: (-pair[1]["score"], pair[0]),
            )
            variant_paths = [Path(item["path"]) for _, item in ordered]
            variant_specs = [item["spec"] for _, item in ordered]
            self.last_variant_strategies = [item["strategy"] for _, item in ordered]
            self.last_variant_qc = ordered[0][1]
        elif variant_qc:
            self.last_variant_qc = variant_qc[0]
        winner_spec = variant_specs[0] if variant_specs else None

        # ── P1 + W3/W6: registrar estilo, overlay y estrategia de la ganadora ──
        if video_id:
            try:
                from database.db_extended import ExtendedDatabase
                db = ExtendedDatabase()
                first_spec = winner_spec
                db.update_video_thumbnail_style(
                    video_id,
                    str(style.get("visual_style", "") or ""),
                    str((self.last_variant_qc or {}).get("layout", "")
                        or getattr(variant_briefs[0], 'layout', '') or ''),
                    color_key=str(color_plan.get("color_key", "") or ""),
                    face_role=art.face_role,
                    subject=art.primary_subject[:120],
                    overlay=render_overlay(first_spec) if first_spec else "",
                    badge=first_spec.badge if first_spec else "",
                    emphasis=first_spec.emphasis if first_spec else "",
                    variant_strategy=(self.last_variant_strategies[0]
                                      if self.last_variant_strategies else ""),
                    overlay_source=(first_spec.source if first_spec else "brainstorm"),
                )
            except Exception as exc:
                logger.warning("[Thumbnail v2] thumbnail_style persist failed (variants): %s", exc)

        return variant_paths

    # ── F1: Style Engine helpers ──────────────────────────────

    def _dedupe_overlay(self, title: str, overlay: str) -> str:
        """Recorta del overlay las palabras que repiten el INICIO del título.

        Regla de psicología CTR: el texto de la miniatura NUNCA debe repetir
        las primeras 3 palabras del título (redundancia = menos curiosidad).
        Si el overlay empieza por 2+ palabras consecutivas iguales al inicio
        del título, se eliminan esas palabras del overlay.

        Ejemplo: título "La Atlántida: ¿pruebas reales?" + overlay
        "La Atlántida NO existió" → overlay queda "NO existió".
        """
        if not overlay or not title:
            return overlay
        try:
            title_words = [w for w in title.strip().lower().split() if w]
            overlay_words = overlay.strip().split()
            if not overlay_words or len(title_words) < 2:
                return overlay
            # Cuántas palabras del overlay coinciden en orden con el inicio del título
            overlap = 0
            for tw, ow in zip(title_words, [w.lower().strip('¿?¡!.,:;') for w in overlay_words]):
                if tw.strip('¿?¡!.,:;') == ow:
                    overlap += 1
                    if overlap >= 2:
                        break
                else:
                    break
            if overlap >= 2:
                trimmed = " ".join(overlay_words[overlap:]).strip()
                return trimmed or overlay  # nunca devolver vacío
            return overlay
        except Exception:
            return overlay

    def _get_or_create_style(
        self,
        slug: str,
        channel_name: str,
        description: str,
        theme: str,
        keywords: list[str],
    ) -> dict:
        """Get cached style profile or create via LLM."""
        from pipeline.thumbnail_style_engine import (
            get_channel_style, STYLE_DEFAULTS, brighten_style_profile,
        )

        # Check for per-channel style override
        visual_style = getattr(self._channel_cfg, "THUMBNAIL_VISUAL_STYLE", "auto")

        if visual_style and visual_style != "auto":
            manual = getattr(self._channel_cfg, "THUMBNAIL_MANUAL_STYLE", None)
            if manual and manual.get("visual_style") == visual_style:
                logger.info("Using per-channel manual style: %s (%s)", slug, visual_style)
                from pipeline.thumbnail_style_engine import brighten_style_profile
                return brighten_style_profile(dict(manual))
            # Fallback to STYLE_DEFAULTS for this category
            defaults = STYLE_DEFAULTS.get(visual_style, STYLE_DEFAULTS.get("dark_cinematic", {}))
            if defaults:
                logger.info("Using STYLE_DEFAULTS for %s (channel %s)", visual_style, slug)
                style = dict(defaults)
                style["visual_style"] = visual_style
                return brighten_style_profile(style)

        return brighten_style_profile(get_channel_style(
            channel_name=channel_name,
            description=description,
            theme=theme,
            keywords=keywords,
            channel_slug=slug,
        ))

    # ── F2: Brainstorming helpers ─────────────────────────────

    def _run_brainstorm(
        self,
        script_text: str,
        title: str,
        keywords: list[str],
        style: dict,
        channel_name: str,
        channel_theme: str,
        recent_context: dict | None = None,
    ) -> "ThumbnailBrief":
        """Run psychology + marketing agents."""
        from pipeline.thumbnail_brainstorm import ThumbnailBrainstorm

        # Per-channel concept directive (appended to the topic-first rule)
        cfg = self._channel_cfg
        allow_faces = resolve_allow_faces(cfg)
        concept_directive = getattr(cfg, "THUMBNAIL_CONCEPT_DIRECTIVE", "")

        brainstorm = ThumbnailBrainstorm()
        return brainstorm.brainstorm(
            script_text=script_text[:1500] if script_text else "",
            title=title,
            keywords=keywords[:10] if keywords else [],
            style_profile=style,
            channel_name=channel_name,
            channel_theme=channel_theme,
            allow_faces=allow_faces,
            concept_directive=concept_directive,
            recent_context=recent_context,
        )

    # ── v3: recent-thumbnail context (diversity memory) ──────────

    def _face_policy_kwargs(self, recent_context: dict | None) -> dict:
        """Argumentos de cuota de rostros para ``art_director.plan``."""
        ctx = recent_context or {}
        return {
            "recent_face_roles": ctx.get("faces") or [],
            "face_target_ratio": self.face_target_ratio,
            "face_window": self.face_window,
            "face_max_streak": self.face_max_streak,
        }

    def _prompt_identity(self) -> dict:
        """Identidad visual del canal (THUMBNAIL_IDENTITY) o vacío."""
        return dict(self.identity or {})

    @staticmethod
    def _face_mode_for(art) -> str:
        """Modo de cara para el prompt: la IA nunca dibuja un rostro identificable."""
        if str(getattr(art, "provider_main", "")) != "ai":
            return "none"
        if str(getattr(art, "subject_type", "")) in ("person", "medical"):
            return "no_face"
        return "none"

    def _load_recent_context(self, slug: str, video_id: int = 0) -> dict:
        """Fetch the last N thumbnails of this channel for the diversity guard."""
        if not slug or not video_id:
            return {}
        try:
            from database.db_extended import ExtendedDatabase
            db = ExtendedDatabase()
            channel_id = None
            if hasattr(db, "get_channel_by_slug"):
                ch = db.get_channel_by_slug(slug)
                channel_id = ch.get("id") if ch else None
            if not channel_id:
                with db._connect() as conn:
                    row = conn.execute(
                        "SELECT id FROM channels WHERE slug = ?", (slug,)
                    ).fetchone()
                channel_id = row["id"] if row else None
            if not channel_id:
                return {}
            rows = db.get_recent_thumbnail_context(
                channel_id, limit=max(3, self.layout_history_depth, self.face_window)
            )
            return build_recent_context(rows)
        except Exception as exc:
            logger.debug("[Thumbnail v3] recent context unavailable: %s", exc)
            return {}

    # ── F3: Image Generation + Quality Control ────────────────

    # Content-filter trigger words that may cause Pollo AI to reject
    _CONTENT_FILTER_TRIGGERS: list[tuple[str, str]] = [
        # Spanish age-specific terms → adult qualifiers
        ("adolescente", "persona adulta joven"),
        ("niño", "persona adulta"),
        ("niña", "persona adulta"),
        ("niños", "personas adultas"),
        ("niñas", "personas adultas"),
        ("menor de edad", "persona adulta"),
        ("menores", "adultos"),
        ("infantil", "adulto"),
        ("infancia", "edad adulta"),
        # English equivalents
        ("teenager", "young adult person"),
        ("teen", "young adult"),
        ("child", "adult person"),
        ("children", "adults"),
        ("minor", "adult"),
        ("underage", "adult"),
        # Body-part focus terms that may raise flags
        ("solo ojos", "mirada intensa"),
        ("solo boca", "expresión facial"),
        ("solo rostro", "rostro en penumbra"),
        ("parcialmente cubierta", "con expresión intensa"),
    ]

    @staticmethod
    def _prompt_safe_rewrite(prompt: str) -> str:
        """Rewrite a prompt to avoid Pollo AI content-filter rejections.

        Applies cascading transformations:
        1. Replace age-specific terms with adult qualifiers.
        2. Replace body-part-focus phrasing with broader descriptions.
        3. Inject explicit 'adult subject, age 25+' qualifier near the start.
        4. Shift focus toward atmosphere/mood rather than physical description.

        Returns a modified prompt that preserves the visual intent while
        being less likely to trigger safety filters.
        """
        import re

        safe = prompt

        # ── 1. Replace known trigger words ─────────────────────
        for trigger, replacement in ThumbnailMaker._CONTENT_FILTER_TRIGGERS:
            # Case-insensitive replacement
            safe = re.sub(trigger, replacement, safe, flags=re.IGNORECASE)

        # ── 2. Inject adult qualifier early ────────────────────
        # Find the first sentence boundary (., !, ?) and inject after it
        first_boundary = re.search(r'[.!?]\s', safe)
        if first_boundary:
            pos = first_boundary.end()
            safe = safe[:pos] + "Adult subject, age 25 or older. " + safe[pos:]
        else:
            # No sentence boundary found — prepend
            safe = "Adult subject, age 25 or older. " + safe

        # ── 3. Shift toward atmosphere ─────────────────────────
        # If prompt focuses heavily on a person, add atmospheric context
        person_focus_words = ["primer plano", "close-up", "closeup", "rostro", "cara",
                              "face", "expresión", "expression", "retrato", "portrait"]
        has_person_focus = any(w in prompt.lower() for w in person_focus_words)
        if has_person_focus:
            safe += (
                ". Cinematic wide establishing shot, atmospheric lighting, "
                "professional photography, documentary style"
            )

        # ── 4. Remove trailing negative prompts that might confuse ──
        # Keep --no sections but ensure they don't contain filterable terms
        safe = re.sub(r'--no\s+.*', '--no text, watermark, logo, signature, low quality', safe)

        # ── 5. Trim to max prompt length ───────────────────────
        MAX_CHARS = 2000
        if len(safe) > MAX_CHARS:
            safe = safe[:MAX_CHARS - 3].rsplit('.', 1)[0] + '.'

        return safe

    def _generate_with_quality_control(
        self,
        brief: "ThumbnailBrief",
        style: dict,
        slug: str,
        *,
        layout: str = "",
        face_mode: str = "none",
    ) -> Path:
        """Generate a thumbnail base image with 2-stage retry logic.

        Pipeline (dic 2026, ahorro de créditos Pollo):
        1. Attempt 1: prompt del contrato único (escena clave + layout + luz).
        2. Attempt 2 (retry 1): reescritura segura para el filtro de contenido.
        3. Final fallback: gradiente del canal (nunca negro).

        Se eliminó el tercer intento «genérico»: gastaba un crédito más y su
        prompt contradecía el eje luminoso («mysterious mood, cinematic
        lighting» contra ``BRIGHT_SUFFIX``). Ahora 1 generación + 1 reintento.
        """
        from pipeline.thumbnail_style_engine import build_pollo_prompt
        from pipeline.ai_image_generator import AIImageGenerator, PolloAIError
        from pipeline.thumbnail_prompt import validate_prompt

        # ── Build base prompt and alternative prompt ───────────
        original_prompt = build_pollo_prompt(
            brief.image_concept,
            style,
            layout=layout or getattr(brief, "layout", "") or "",
            identity=self._prompt_identity(),
            face_mode=face_mode,
        )
        problems = validate_prompt(original_prompt)
        if problems:
            logger.warning(
                "[Thumbnail v3] prompt contract violations: %s — rebuilt without style suffix",
                ", ".join(problems),
            )
            original_prompt = build_pollo_prompt(
                brief.image_concept,
                {"pollo_prompt_suffix": ""},
                layout=layout or getattr(brief, "layout", "") or "",
                identity=self._prompt_identity(),
                face_mode=face_mode,
            )
            problems = validate_prompt(original_prompt)
            if problems:
                logger.error("[Thumbnail v3] prompt still invalid: %s", ", ".join(problems))
        safe_prompt = self._prompt_safe_rewrite(original_prompt)

        ai_gen = None  # lazy init — reuse across attempts

        def _try_generate(label: str, prompt: str, suffix: str) -> Path | None:
            """Run one Pollo AI generation attempt. Returns Path or None."""
            nonlocal ai_gen
            logger.info("[Thumbnail v2] F3 attempt '%s': %r...", label, prompt[:120])

            try:
                if ai_gen is None:
                    ai_gen = AIImageGenerator()
                out_path = self.output_dir / f"qc_{slug}_{suffix}.jpg"
                path = ai_gen.generate(prompt, out_path)
                if path and Path(path).exists():
                    logger.info("[Thumbnail v2] F3 '%s' SUCCESS: %s", label, path)
                    return Path(path)
            except PolloAIError as exc:
                logger.warning("[Thumbnail v2] F3 '%s' PolloAIError: %s", label, exc)
            except Exception as exc:
                logger.error("[Thumbnail v2] F3 '%s' unexpected error: %s", label, exc)

            logger.warning("[Thumbnail v2] F3 '%s' FAILED", label)
            return None

        # ── Attempt 1: Original prompt ─────────────────────────
        result = _try_generate("original", original_prompt, "a1_01")
        if result:
            return result

        # ── Attempt 2: Content-filter-safe rewrite ─────────────
        if safe_prompt != original_prompt:
            logger.info("[Thumbnail v2] F3: Retrying with content-filter-safe prompt")
            result = _try_generate("safe_rewrite", safe_prompt, "a2_safe")
            if result:
                return result
        else:
            logger.info("[Thumbnail v2] F3: Safe rewrite identical to original — skipping retry 1")

        # ── Final fallback: gradient canvas (NEVER black) ──────
        logger.warning("[Thumbnail v2] F3: All Pollo AI attempts failed — using gradient fallback")
        return self._gradient_fallback(style)

    def _gradient_fallback(self, style: dict) -> Path:
        """Create a rich gradient background canvas from the channel's color palette.

        Generates a visually appealing radial/diagonal gradient using the primary
        and accent colors from the style profile. This ensures the final composed
        thumbnail always has a presentable background even when Pollo AI fails.

        Much better than a solid black rectangle — the text, border, and 4K badge
        all compose over a professional-looking dark gradient.
        """
        fallback = self.output_dir / "_thumb_fallback.jpg"
        w, h = self.width, self.height

        palette = style.get("color_palette", {})
        primary_hex = palette.get("primary", "#8B0000")
        accent_hex = palette.get("accent", "#DAA520")
        shadow_hex = palette.get("shadow", "#0A0A0A")
        secondary_hex = palette.get("secondary", "#111111")

        primary = self._parse_color(primary_hex)
        accent = self._parse_color(accent_hex)
        shadow = self._parse_color(shadow_hex)
        secondary = self._parse_color(secondary_hex)

        # Create a rich composite gradient:
        # 1. Radial gradient: bright accent in top-left → dark primary in center → near-black corners
        # 2. Soft noise overlay for film-grain texture
        img = Image.new("RGB", (w, h))
        pixels = img.load()

        center_x, center_y = w * 0.35, h * 0.35  # offset upper-left for visual interest
        max_dist = np.sqrt(w**2 + h**2)

        for y in range(h):
            for x in range(w):
                # Radial distance from focal point (normalized 0..1)
                dx = (x - center_x) / w
                dy = (y - center_y) / h
                dist = np.sqrt(dx**2 + dy**2)
                # Diagonal bias (darker toward bottom-right)
                diagonal = (x / w + y / h) * 0.5

                # Blend: accent at center → primary mid-distance → shadow at edges
                t_accent = max(0, 1 - dist * 2.5)        # fades quickly
                t_primary = max(0, 1 - abs(dist - 0.35) * 3)  # peak at mid-distance
                t_shadow = min(1, dist * 1.3 + diagonal * 0.3)  # stronger at edges/diag
                t_secondary = max(0, 1 - abs(dist - 0.6) * 4)

                r = int(
                    accent[0] * t_accent +
                    primary[0] * t_primary +
                    shadow[0] * t_shadow +
                    secondary[0] * t_secondary
                )
                g = int(
                    accent[1] * t_accent +
                    primary[1] * t_primary +
                    shadow[1] * t_shadow +
                    secondary[1] * t_secondary
                )
                b = int(
                    accent[2] * t_accent +
                    primary[2] * t_primary +
                    shadow[2] * t_shadow +
                    secondary[2] * t_secondary
                )

                # Clamp
                pixels[x, y] = (
                    max(0, min(255, r)),
                    max(0, min(255, g)),
                    max(0, min(255, b)),
                )

        # Apply Gaussian blur to make the gradient smooth (hides banding)
        img = img.filter(ImageFilter.GaussianBlur(radius=20))

        # ── Subtle film grain ──────────────────────────────────
        grain = np.random.randint(-8, 9, (h, w, 3), dtype=np.int16)
        base_arr = np.array(img, dtype=np.int16)
        grain_arr = np.clip(base_arr + grain, 0, 255).astype(np.uint8)
        img = Image.fromarray(grain_arr, "RGB")

        # ── Slight vignette (darkens edges further) ────────────
        vignette = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vignette)
        for yy in range(h):
            edge_factor = max(0, (yy / h - 0.3)) * max(0, (1 - yy / h - 0.15))
            edge_factor += max(0, (yy / h - 0.6)) * 0.5
            alpha = int(min(100, edge_factor * 250))
            if alpha > 0:
                vdraw.line([(0, yy), (w, yy)], fill=(0, 0, 0, alpha))
        img = Image.alpha_composite(img.convert("RGBA"), vignette).convert("RGB")

        img.save(fallback, "JPEG", quality=92)
        logger.info("[Thumbnail v2] Gradient fallback saved: %s", fallback)
        return fallback

    # ── v3: image sourcing (AI vs stock) + color + face chip ────

    def _generate_subject_image(
        self,
        brief: "ThumbnailBrief",
        style: dict,
        slug: str,
        art: ArtDirection,
        title: str = "",
    ) -> Path:
        """Generate/fetch the main subject image honouring the provider plan."""
        from pipeline.thumbnail_relevance import (
            check_relevance, enforce_subject_relevance,
        )
        # Never paint the wrong country: harden the concept with the title
        # entity before any model sees it.
        brief.image_concept = enforce_subject_relevance(
            brief.image_concept, title,
            art.primary_subject or brief.primary_subject,
        )
        rel = check_relevance(title, art.primary_subject or brief.primary_subject,
                              brief.image_concept)
        if rel.mismatched_places:
            logger.warning(
                "[Thumbnail v3] relevance repair: title=%s subject=%s wrong=%s",
                rel.title_places, rel.subject_places, rel.mismatched_places,
            )
        elif rel.missing_place:
            logger.info(
                "[Thumbnail v3] subject does not name the title place %s — "
                "prompt now requires it", rel.title_places,
            )

        if art.provider_main == "stock":
            query = (art.primary_subject or brief.primary_subject
                     or brief.image_concept or "")
            if query and rel.title_places:
                if not any(p in rel.subject_places for p in rel.title_places):
                    query = f"{query} {rel.title_places[0]}"
            if query:
                stock = self._fetch_stock_image(query, slug, tag="subject", n=3)
                if stock:
                    logger.info("[Thumbnail v3] subject from stock: %s", stock)
                    return stock
            logger.info("[Thumbnail v3] stock subject unavailable — falling back to AI")
        return self._generate_with_quality_control(
            brief=brief,
            style=style,
            slug=slug,
            layout=getattr(art, "layout", "") or "",
            face_mode=self._face_mode_for(art),
        )

    def _fetch_stock_image(
        self, query: str, slug: str, tag: str = "img", n: int = 3,
    ) -> Path | None:
        """Fetch one real stock image (Unsplash/Pixabay) for *query*.

        Never raises: a provider/rate-limit failure simply returns ``None`` so
        the caller can fall back to AI generation or skip the element.
        """
        query = (query or "").strip()
        if not query:
            return None
        try:
            from pipeline.image_fetcher import ImageFetcher
            fetcher = ImageFetcher(self._channel_cfg)
            paths = fetcher.fetch_for_scene(query, n=n)
            if paths:
                return Path(paths[0])
        except Exception as exc:
            logger.warning("[Thumbnail v3] stock fetch failed (%s): %s", tag, exc)
        return None

    def _fetch_face_chip(
        self, art: ArtDirection, brief: "ThumbnailBrief", slug: str,
    ) -> Path | None:
        """Fetch a real stock face for a secondary chip (never AI, never minors)."""
        if art.face_role == "none" or art.provider_face != "stock":
            return None
        # When the face is the protagonist, the base image already is the face.
        if art.face_role == "protagonist":
            return None
        query = (
            f"{art.primary_subject or brief.primary_subject} "
            "person face dramatic portrait adult"
        ).strip()
        face = self._fetch_stock_image(query, slug, tag="face", n=2)
        if face:
            logger.info("[Thumbnail v3] face chip from stock: %s", face)
        return face

    def _resolve_color_plan(
        self, base_image: Path, style: dict, recent_context: dict | None = None,
    ) -> dict:
        """Derive the accent/text colours from the content image.

        In ``image_content`` mode (default) the channel palette is ignored for
        tinting; the accent is chosen to contrast and to avoid the dominant hue
        of the last few videos. ``channel_palette`` keeps the legacy behaviour.
        """
        recent_context = recent_context or {}
        recent_hues: list[int] = []
        for key in recent_context.get("colors", []) or []:
            hue = tcolor.hue_of_key(str(key))
            if hue is not None:
                recent_hues.append(hue)

        if self.color_mode == "channel_palette":
            palette = style.get("color_palette", {}) or {}
            accent = palette.get("accent", "#CC3333")
            text = palette.get("text", "#F5F0E8")
            shadow = palette.get("shadow", "#0A0A0A")
            return {
                "accent": accent, "text": text, "shadow": shadow,
                "color_key": "", "dominant": [], "mode": "channel_palette",
            }

        try:
            dominant = tcolor.dominant_palette(base_image, k=5)
        except Exception as exc:
            logger.warning("[Thumbnail v3] dominant palette failed: %s", exc)
            dominant = [(40, 40, 60)]
        accent = tcolor.choose_accent(
            dominant,
            recent_hues=recent_hues,
            min_distance=self.accent_hue_distance_min,
            seed=0,  # deterministic tie-break
        )
        text = tcolor.contrast_text_color(dominant[0])
        accent_rgb = tuple(int(accent.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        return {
            "accent": accent,
            "text": text,
            "shadow": "#0A0A0A" if text == "#FFFFFF" else "#F5F5F5",
            # The stored key is the ACCENT hue: the diversity guard then makes
            # consecutive thumbnails use a different dominant accent colour.
            "color_key": tcolor.color_key(accent_rgb),
            "dominant": dominant,
            "mode": "image_content",
        }

    # ── F4: Final Composition ─────────────────────────────────

    @staticmethod
    def _parse_color(value) -> tuple[int, int, int]:
        """Accept hex string '#RRGGBB' or a 3-tuple of ints."""
        if isinstance(value, tuple) and len(value) == 3:
            return value
        hex_str = str(value).lstrip("#")
        if len(hex_str) == 3:
            hex_str = "".join(c * 2 for c in hex_str)
        return tuple(int(hex_str[i:i + 2], 16) for i in (0, 2, 4))

    def _compose_final(
        self,
        base_image: Path,
        brief: "ThumbnailBrief",
        style: dict,
        overlay_text: str,
        title: str,
        canal_slug: str = "",
        video_id: int = 0,
        text_gancho: str = "",
        text_complemento: str = "",
        badge_text: str = "",
        layout: str = "",
        inset_image_path: Path | None = None,
        color_plan: dict | None = None,
        face_chip_path: Path | None = None,
        emphasis_word: str = "",
        output_suffix: str = "",
    ) -> Path:
        """Apply channel-style mosaic composition to the base image.

        Layers applied *depend on the layout profile*:
        1. Color grading (contrast + saturation per style, 1.5x boost)
        2. Focus vignette (strength varies by layout)
        3. Dark gradient overlay (opacity and range vary by layout)
        4. Inset recuadros — ONLY when layout profile allows them.
           IMPORTANTE: los recuadros NUNCA pintan texto libre (prompts de
           escena secundaria). Usan una escena real del video o una etiqueta
           fija corta. No reintroducir secondary_scene aquí.
        5. Marketing text overlay (1 or 2 lines depending on layout)
        6. Badge stamp / 4K — ONLY when layout profile allows it
        7. Accent border (weight varies by layout)
        """
        # ── Resolve layout profile ─────────────────────────────
        resolved_layout = layout or brief.layout or style.get("base_composition", "dark_reveal")
        comp = self.LAYOUT_COMPOSITION.get(
            resolved_layout, self.LAYOUT_COMPOSITION["dark_reveal"]
        )
        logger.info(
            "[Thumbnail v2] F4: layout=%s complexity=%s insets=%s badge=%s lines=%d",
            resolved_layout, resolved_layout,
            "yes" if comp["show_insets"] else "no",
            "yes" if comp["show_badge"] else "no",
            comp["text_lines"],
        )

        # ── Palette helpers (content image wins over channel palette) ──
        color_palette = style.get("color_palette", {})
        text_style = style.get("text_style", {})
        use_uppercase = text_style.get("uppercase", True)
        if color_plan:
            accent_rgb = self._hex_to_rgb(color_plan.get("accent", "#CC3333"))
            text_color = self._hex_to_rgb(color_plan.get("text", "#F5F0E8"))
            shadow_color = self._hex_to_rgb(color_plan.get("shadow", "#0A0A0A"))
        else:
            accent_rgb = self._hex_to_rgb(color_palette.get("accent", "#CC3333"))
            text_color = self._hex_to_rgb(color_palette.get("text", "#F5F0E8"))
            shadow_color = self._hex_to_rgb(color_palette.get("shadow", "#0A0A0A"))

        # ── Load and resize (saliency-aware crop keeps the subject) ──
        img = Image.open(base_image).convert("RGB")
        if self.salient_crop_enabled:
            img = self._resize_salient_crop(img)
        else:
            img = self._resize_center_crop(img)

        # ── Color grading (no hidden ×1.3 boost: it crushed shadows) ──
        effects = style.get("effects", {})
        contrast_boost = min(
            float(effects.get("contrast_boost", 1.15)), self.contrast_boost_max
        )
        saturation = min(
            float(effects.get("saturation", 0.9)), self.saturation_max
        )
        # ── Niveles: estirar el histograma antes de contrastar ────────
        # El post-proceso sólo restaba luz (viñeta + degradado) y el único
        # aporte era ×1.08 de brillo: las miniaturas salían a luma 63/255.
        img = self._auto_levels(img)

        enhancer = ImageEnhance.Contrast(img)
        img = enhancer.enhance(contrast_boost)
        # Curva en S suave: separa luces y sombras sin quemar el sujeto.
        img = self._soft_s_curve(img)

        # Saturación con SUELO: los estilos pedían 0.75-0.85 y la imagen
        # salía gris. El suelo de 1.10 garantiza color de miniatura.
        saturation = max(saturation, 1.10)
        enhancer = ImageEnhance.Color(img)
        img = enhancer.enhance(min(saturation, 1.35))
        enhancer = ImageEnhance.Sharpness(img)
        img = enhancer.enhance(min(float(effects.get("sharpness", 1.4)), 1.6))

        # ── Levantar sombras (gamma sobre la luma baja) ───────────────
        img = self._lift_shadows(img)

        # ── Brightness boost (per-style overrideable, gentle global default) ──
        brightness_boost = max(float(effects.get("brightness_boost", 1.08)), 1.08)
        enhancer = ImageEnhance.Brightness(img)
        img = enhancer.enhance(brightness_boost)

        # ── Focus vignette (capped so the subject keeps mid-tones) ───────
        img = self._apply_focus_vignette(
            img, strength=min(comp["vignette_strength"], self.max_vignette, 0.15)
        )

        # ── Dark gradient overlay ───────────────────────────────
        overlay = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        draw_overlay = ImageDraw.Draw(overlay)
        # Tope duro 110 (dic 2026): la config puede arrastrar 130 y el
        # gradiente aplastaba la mitad inferior de la miniatura.
        gradient_opacity = min(comp["gradient_opacity"], self.max_gradient_opacity, 110)
        gradient_start = comp["gradient_start_pct"]
        if comp.get("gradient_inverted"):
            # Dark band at the TOP (text sits at the top).
            start_y = int(self.height * gradient_start)
            span = max(1, int(self.height * 0.55) - start_y)
            for y in range(start_y, min(self.height, start_y + span)):
                alpha = int(gradient_opacity * (1 - (y - start_y) / span))
                draw_overlay.line([(0, y), (self.width, y)], fill=(0, 0, 0, alpha))
        else:
            start_y = int(self.height * gradient_start)
            # Oscurecer SOLO la franja del texto (+15 % de margen) en lugar del
            # 50-65 % inferior: antes la mitad de la miniatura se iba a negro.
            band_start = max(start_y, int(self.height * 0.55))
            span = max(1, self.height - band_start)
            for y in range(band_start, self.height):
                alpha = int(gradient_opacity * (0.45 + 0.55 * (y - band_start) / span))
                draw_overlay.line([(0, y), (self.width, y)], fill=(0, 0, 0, alpha))
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
        draw = ImageDraw.Draw(img)

        # ── Inset recuadros (conditional on layout) ──────────
        if comp["show_insets"]:
            self._draw_insets(
                img=img,
                draw=draw,
                accent_rgb=accent_rgb,
                title=title,
                badge_text=badge_text,
                inset_count=comp.get("inset_count", 2),
                inset_image_path=inset_image_path,
            )

        # ── Text overlay (L2 is never discarded just because the layout
        # profile was authored for one line) ──────────────────
        text_gancho_v = text_gancho.strip() if text_gancho else ""
        text_complemento_v = text_complemento.strip() if text_complemento else ""

        # Fallback: parse from legacy overlay_text (format: "L1 | L2")
        if not text_gancho_v and overlay_text.strip():
            parts = overlay_text.strip().split("|")
            if len(parts) >= 2:
                text_gancho_v = parts[0].strip()
                text_complemento_v = parts[1].strip()
            else:
                text_gancho_v = overlay_text.strip()

        # If still nothing, derive from brief.text_overlay
        if not text_gancho_v and brief.text_overlay:
            parts = brief.text_overlay.split("|")
            if len(parts) >= 2:
                text_gancho_v = parts[0].strip()
                text_complemento_v = parts[1].strip()
            else:
                text_gancho_v = brief.text_overlay[:14]

        if use_uppercase:
            text_gancho_v = text_gancho_v.upper()
            text_complemento_v = text_complemento_v.upper()

        # Fit to the shared OverlaySpec budgets without cutting a sentence.
        from pipeline.packaging_brief import (
            overlay_budgets, _truncate_words, line_is_dangling,
        )
        _budgets = overlay_budgets(self._channel_cfg)
        text_gancho_v = _truncate_words(text_gancho_v, _budgets["l1"])
        text_complemento_v = _truncate_words(text_complemento_v, _budgets["l2"])
        if not text_gancho_v:
            text_gancho_v = _truncate_words(
                (brief.text_overlay or title or "").upper(), _budgets["l1"]
            )
        # A dangling L2 is worse than no L2.
        if line_is_dangling(text_complemento_v):
            text_complemento_v = ""

        stroke_w = max(3, self.text_stroke_width + 2)
        _max_text_w = self.width - 2 * max(40, int(self.width * 0.04))
        has_l2 = bool(text_complemento_v)

        # ── Pick the text zone: never park text over the subject ──
        text_position = comp.get("text_position", "bottom")
        subject_bbox = self._salient_bbox(img)
        face_bbox = self._face_bbox(img)
        if subject_bbox:
            subject_cy = (subject_bbox[1] + subject_bbox[3]) / 2.0 / self.height
            # If the subject already occupies the intended text band, flip.
            if text_position == "bottom" and subject_bbox[3] > self.height * 0.55:
                text_position = "top"
            elif text_position == "top" and subject_bbox[1] < self.height * 0.45:
                text_position = "bottom"
            elif text_position == "bottom" and subject_cy > 0.56:
                text_position = "top"
            elif text_position == "top" and subject_cy < 0.44:
                text_position = "bottom"

        if text_position == "top":
            l1_y_pct = 0.055
        elif text_position == "center":
            l1_y_pct = 0.30 if has_l2 else 0.36
        else:  # bottom: lower third, never the centre
            l1_y_pct = 0.50 if has_l2 else 0.68

        l1_font = l2_font = None
        l1_size = l2_size = 0
        l1_x = l1_y = l1_w = l1_h = 0
        l2_x = l2_y = l2_w = l2_h = 0

        if text_gancho_v:
            # At 720p the canvas font must be ≥16% tall to stay ≥16 px at the
            # 100 px feed size. Long copy shrinks, so the overlay stays short.
            l1_size = max(80, int(self.height * (0.19 if not has_l2 else 0.16)))
            min_l1 = max(96, int(self.height * 0.155))
            l1_size, l1_font = _fit_font_size(
                draw, text_gancho_v, l1_size, _max_text_w,
                min_size=min_l1, bold=True, font_name=self.font_family,
            )
            if l1_font:
                bbox_l1 = draw.textbbox((0, 0), text_gancho_v, font=l1_font)
                l1_w = bbox_l1[2] - bbox_l1[0]
                l1_h = bbox_l1[3] - bbox_l1[1]
                l1_x = (self.width - l1_w) // 2
                l1_y = int(self.height * l1_y_pct)

        if has_l2 and l1_font:
            l2_size = max(64, int(self.height * 0.115))
            min_l2 = max(64, int(self.height * 0.10))
            l2_size, l2_font = _fit_font_size(
                draw, text_complemento_v, l2_size, _max_text_w,
                min_size=min_l2, bold=True, font_name=self.font_family,
            )
            if l2_font:
                bbox_l2 = draw.textbbox((0, 0), text_complemento_v, font=l2_font)
                l2_w = bbox_l2[2] - bbox_l2[0]
                l2_h = bbox_l2[3] - bbox_l2[1]
                l2_x = (self.width - l2_w) // 2
                l2_y = l1_y + l1_h + max(8, int(self.height * 0.014))
                overflow = (l2_y + l2_h) - int(self.height * 0.965)
                if overflow > 0:
                    l1_y -= overflow
                    l2_y -= overflow
                l1_y = max(int(self.height * 0.02), l1_y)

        text_boxes = []
        if l1_font:
            text_boxes.append([l1_x, l1_y, l1_x + l1_w, l1_y + l1_h])
        if l2_font:
            text_boxes.append([l2_x, l2_y, l2_x + l2_w, l2_y + l2_h])

        # Final safety: if the block still overlaps the salient subject, shift
        # it to the opposite half of the canvas before painting.
        if subject_bbox and text_boxes:
            union = (min(b[0] for b in text_boxes), min(b[1] for b in text_boxes),
                     max(b[2] for b in text_boxes), max(b[3] for b in text_boxes))
            if self._box_overlap_ratio(union, subject_bbox) > 0.10:
                union_h = union[3] - union[1]
                top_box = (union[0], int(self.height * 0.055),
                           union[2], int(self.height * 0.055) + union_h)
                bottom_box = (union[0], int(self.height * 0.965) - union_h,
                              union[2], int(self.height * 0.965))
                top_overlap = self._box_overlap_ratio(top_box, subject_bbox)
                bottom_overlap = self._box_overlap_ratio(bottom_box, subject_bbox)
                new_y0 = (top_box[1] if top_overlap <= bottom_overlap
                          else bottom_box[1])
                shift = new_y0 - union[1]
                l1_y += shift
                if l2_font:
                    l2_y += shift
                text_boxes = []
                if l1_font:
                    text_boxes.append([l1_x, l1_y, l1_x + l1_w, l1_y + l1_h])
                if l2_font:
                    text_boxes.append([l2_x, l2_y, l2_x + l2_w, l2_y + l2_h])

        # ── Optional text panel behind the block (auto: low contrast) ──
        if text_boxes and self._should_draw_text_panel(img, text_boxes):
            draw = self._draw_text_panel(img, text_boxes, accent_rgb)

        if l1_font:
            self._draw_text_line(
                draw, text_gancho_v, l1_x, l1_y, l1_font,
                text_color=text_color, shadow_color=shadow_color,
                stroke_w=stroke_w, accent_rgb=accent_rgb,
                emphasis_word=emphasis_word if self.emphasis_enabled else "",
            )

        if l2_font:
            for sx, sy in [(-stroke_w, 0), (stroke_w, 0), (0, -stroke_w), (0, stroke_w),
                           (-stroke_w, -stroke_w), (stroke_w, stroke_w)]:
                draw.text((l2_x + sx, l2_y + sy), text_complemento_v,
                          fill=shadow_color, font=l2_font)
            draw.text((l2_x, l2_y), text_complemento_v, fill=text_color, font=l2_font,
                      stroke_width=self.text_stroke_width,
                      stroke_fill=self.text_stroke_color)

        self.last_text_meta = {
            "boxes": text_boxes,
            "font_px": {"l1": l1_size or None, "l2": l2_size or None},
            "subject_bbox": subject_bbox,
            "face_bbox": face_bbox,
        }

        # ── Badge stamp (top-right, conditional on layout) ───────
        badge_text_v = (badge_text or "").strip()
        if comp["show_badge"] and badge_text_v:
            self._draw_badge_stamp(
                draw, badge_text_v, accent_rgb, font_px=self.badge_font_px,
            )
            self.last_text_meta.setdefault("font_px", {})["badge"] = self.badge_font_px
        elif comp["show_badge"] and self.show_4k_badge:
            self._draw_4k_badge(draw)

        # ── Border (width varies by layout) ─────────────────
        if comp["show_border"]:
            border_w = max(2, int((self.border_width + 2) * comp["border_width_factor"]))
            for i in range(border_w):
                draw.rectangle(
                    [i, i, self.width - 1 - i, self.height - 1 - i],
                    outline=self.border_color,
                )

        # ── Channel signature frame (corporate identity, constant) ──
        self._draw_channel_frame(draw, accent_rgb)

        # ── Face chip (secondary face only, real stock) ────────
        if face_chip_path and Path(face_chip_path).exists():
            self._draw_face_chip(img, draw, Path(face_chip_path), accent_rgb)

        # ── Classified stamp ────────────────────────────────
        if resolved_layout == "classified_document":
            self._add_classified_overlay(draw, {
                "accent": accent_rgb,
                "text_primary": text_color,
                "text_shadow": shadow_color,
            })

        # ── Optional thematic overlays (off by default: not a signature) ──
        if self.thematic_overlays_enabled:
            if self.rescue_mayday:
                self._draw_mayday_banner(draw)
            if self.rescue_sin_senal:
                self._draw_sin_senal_stamp(draw)
            if self.rescue_coordinates:
                self._draw_coordinates_overlay(draw)
            if self.medical_ecg:
                self._draw_ecg_waveform(draw)
            if self.medical_cross:
                self._draw_medical_cross_stamp(draw)
            if self.medical_diagnosis:
                self._draw_diagnosis_badge(draw)

        # ── Deterministic QC (feed legibility → DB score) ─────
        try:
            from pipeline.thumbnail_qc import run_qc
            self.last_qc_result = run_qc(
                img,
                l1=text_gancho_v,
                l2=text_complemento_v,
                badge=badge_text_v,
                title=title,
                text_boxes=self.last_text_meta.get("boxes"),
                text_font_px=self.last_text_meta.get("font_px"),
                subject_bbox=face_bbox or self.last_text_meta.get("face_bbox"),
                accent_colors=[self.border_color, accent_rgb],
                require_text=bool(
                    getattr(self._channel_cfg, "THUMBNAIL_REQUIRE_TEXT", True)
                ),
            )
            logger.info(
                "[Thumbnail QC] score=%d issues=%s metrics=%s",
                self.last_qc_result.score,
                self.last_qc_result.issues or "none",
                self.last_qc_result.metrics,
            )
        except Exception as qc_exc:  # noqa: BLE001
            logger.warning("[Thumbnail QC] failed (non-fatal): %s", qc_exc)
            self.last_qc_result = None

        # ── Save ─────────────────────────────────────────────
        if video_id and canal_slug:
            out_dir = self.output_dir / canal_slug
            # A/B variants must NOT overwrite each other: each gets its own
            # suffix (e.g. _v1/_v2/_v3). The single-thumbnail path uses "".
            out_path = out_dir / f"thumb_{video_id}{output_suffix}.jpg"
        else:
            # Fallback: legacy naming for callers that don't pass video_id
            out_dir = self.output_dir
            slug = self._slugify(title)[:50]
            out_path = out_dir / f"thumb_v2_{slug}.jpg"
        out_dir.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "JPEG", quality=95)
        logger.info("Viral v2 thumbnail saved: %s", out_path)
        return out_path

    def _draw_text_line(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        x: int,
        y: int,
        font,
        text_color: tuple,
        shadow_color: tuple,
        stroke_w: int,
        accent_rgb: tuple,
        emphasis_word: str = "",
    ) -> None:
        """Draw one line with 8-direction shadow and an optional highlight.

        The highlighted word (``emphasis_word``) gets an accent-coloured box
        with contrast text — attention without clickbait arrows/circles.
        """
        for sx, sy in [(-stroke_w, 0), (stroke_w, 0), (0, -stroke_w), (0, stroke_w),
                       (-stroke_w, -stroke_w), (stroke_w, stroke_w),
                       (-stroke_w, stroke_w), (stroke_w, -stroke_w)]:
            draw.text((x + sx, y + sy), text, fill=shadow_color, font=font)
        draw.text((x, y), text, fill=text_color, font=font,
                  stroke_width=self.text_stroke_width,
                  stroke_fill=self.text_stroke_color)

        needle = (emphasis_word or "").strip().upper()
        if not needle:
            return
        tokens = text.split()
        match_idx = next((i for i, tok in enumerate(tokens)
                          if tok.strip(".,:;!?¿¡") == needle), None)
        if match_idx is None:
            return
        prefix = " ".join(tokens[:match_idx])
        if prefix:
            prefix += " "
        try:
            w_prefix = draw.textlength(prefix, font=font)
        except Exception:
            w_prefix = 0
        bb = draw.textbbox((x + int(w_prefix), y), tokens[match_idx], font=font)
        pad = max(5, int(font.size * 0.10))
        draw.rounded_rectangle(
            [bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad],
            radius=max(6, pad),
            fill=accent_rgb,
        )
        luminance = 0.299 * accent_rgb[0] + 0.587 * accent_rgb[1] + 0.114 * accent_rgb[2]
        hl_color = (17, 17, 17) if luminance > 140 else (255, 255, 255)
        draw.text((x + int(w_prefix), y), tokens[match_idx], font=font, fill=hl_color)

    def _draw_channel_frame(self, draw: ImageDraw.ImageDraw, accent_rgb: tuple) -> None:
        """Draw the channel's corporate frame (constant across videos).

        This is what keeps the channel recognisable now that colour comes from
        the content: a frame style defined per channel in ``THUMBNAIL_FRAME_STYLE``.
        """
        style = (self.frame_style or "none").lower()
        if style in ("none", ""):
            return
        frame_color = self.border_color
        w, h = self.width, self.height
        if style == "double_border":
            inset = max(6, self.border_width + 3)
            for i in range(2):
                off = inset + i * 4
                draw.rectangle([off, off, w - 1 - off, h - 1 - off],
                               outline=frame_color, width=2)
        elif style == "film_strip":
            mark = 46
            for side_x in (0, w - 12):
                for y in range(18, h - 18, 34):
                    draw.rectangle([side_x, y, side_x + 12, y + 20],
                                   fill=frame_color)
        else:  # corner_marks (default)
            length = max(48, int(min(w, h) * 0.10))
            thick = max(5, self.border_width)
            # horizontal marks
            draw.rectangle([0, 0, length, thick], fill=frame_color)
            draw.rectangle([w - length, 0, w, thick], fill=frame_color)
            draw.rectangle([0, h - thick, length, h], fill=frame_color)
            draw.rectangle([w - length, h - thick, w, h], fill=frame_color)
            # vertical marks
            draw.rectangle([0, 0, thick, length], fill=frame_color)
            draw.rectangle([w - thick, 0, w, length], fill=frame_color)
            draw.rectangle([0, h - length, thick, h], fill=frame_color)
            draw.rectangle([w - thick, h - length, w, h], fill=frame_color)

    def _draw_face_chip(
        self, img: Image.Image, draw: ImageDraw.ImageDraw,
        face_path: Path, accent_rgb: tuple,
    ) -> None:
        """Paste a small circular real-stock face as a secondary anchor."""
        size = max(120, int(self.width * 0.17))
        margin = 22
        cx, cy = margin, margin
        try:
            face = Image.open(face_path).convert("RGB")
            face = self._resize_center_crop(face)
            face = face.resize((size, size), Image.LANCZOS)
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, size, size], fill=255)
            img.paste(face, (cx, cy), mask)
            draw.ellipse(
                [cx - 4, cy - 4, cx + size + 4, cy + size + 4],
                outline=accent_rgb, width=4,
            )
        except Exception as exc:
            logger.warning("Face chip failed: %s", exc)

    # ── Inset recuadros helper ──────────────────────────────

    @staticmethod
    def _pick_inset_image(
        scene_images: list | None,
        base_image: Path | None = None,
    ) -> Path | None:
        """Pick one existing video scene image for the inset recuadro.

        Accepts the two shapes produced by callers:
        - nested: ``[[path_a], [path_b], ...]`` (orchestrator / generation_service)
        - flat:   ``[path_a, path_b, ...]``

        The base (main) image is excluded so the inset never repeats the
        primary visual. Returns ``None`` when no usable image is found —
        the caller then falls back to a short text label.

        Args:
            scene_images: Scene image paths from the video media assets.
            base_image: Path of the main thumbnail image to exclude.

        Returns:
            A Path to a usable scene image, or None.
        """
        import random

        candidates: list[Path] = []
        if scene_images:
            for item in scene_images:
                if isinstance(item, (list, tuple)):
                    candidates.extend(Path(p) for p in item if p)
                else:
                    candidates.append(Path(item))

        base_resolved = Path(base_image).resolve() if base_image else None
        usable = [
            p for p in candidates
            if p.exists()
            and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
            and (base_resolved is None or p.resolve() != base_resolved)
        ]
        return random.choice(usable) if usable else None

    def _draw_insets(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        accent_rgb: tuple,
        title: str,
        badge_text: str = "",
        inset_count: int = 2,
        inset_image_path: Path | None = None,
    ) -> None:
        """Draw 1–2 inset boxes at the bottom of the thumbnail.

        Each box uses ``_fit_text_to_box`` to ensure its label
        never overflows.  If a label cannot fit at the minimum
        font size, that inset is silently skipped.

        When *inset_image_path* is provided, inset A will embed
        a thumbnail crop of that image instead of a text-only box.
        """
        # ── Shared dimensions ─────────────────────────────────
        inset_w = int(self.width * 0.22)
        inset_h = int(self.height * 0.20)
        inset_x = 15
        inset_y = self.height - inset_h - 15

        # ── Inset A : bottom-left ─────────────────────────────
        # Short label only — never paint a raw image prompt here.
        # The real visual content comes from inset_image_path when available.
        label_a = "DOCUMENTO REAL" if "documento" in title.lower() else "EVIDENCIA"

        # Determine whether to embed an image or draw text
        use_image_inset = bool(inset_image_path and inset_image_path.exists())

        if use_image_inset:
            # Embed a cropped thumbnail version of the secondary image
            try:
                secondary_img = Image.open(inset_image_path).convert("RGB")
                secondary_img = self._resize_center_crop(secondary_img)
                # Crop to inset dimensions
                inset_crop = secondary_img.resize(
                    (inset_w, inset_h), Image.LANCZOS
                )
                # Build a rounded-rectangle mask
                mask = Image.new("L", (inset_w, inset_h), 0)
                mask_draw = ImageDraw.Draw(mask)
                mask_draw.rounded_rectangle(
                    [0, 0, inset_w, inset_h], radius=10, fill=255
                )
                # Paste the cropped image onto the main RGB canvas
                # using the mask for smooth rounded corners
                img.paste(inset_crop, (inset_x, inset_y), mask)
                # Draw accent border *after* paste so it sits on top
                draw.rounded_rectangle(
                    [
                        inset_x - 1,
                        inset_y - 1,
                        inset_x + inset_w + 1,
                        inset_y + inset_h + 1,
                    ],
                    radius=10,
                    outline=accent_rgb,
                    width=3,
                )
            except Exception as exc:
                logger.warning("Inset image embedding failed: %s — falling back to text", exc)
                use_image_inset = False

        if not use_image_inset:
            # Text-only box with fitted label
            fitted = self._fit_text_to_box(
                draw, label_a, inset_w - 8, inset_h - 8, bold=True, min_font_size=11
            )
            if fitted:
                inset_overlay_a = Image.new(
                    "RGBA", (inset_w, inset_h), (15, 15, 20, 180)
                )
                inset_draw_a = ImageDraw.Draw(inset_overlay_a)
                inset_draw_a.rounded_rectangle(
                    [2, 2, inset_w - 2, inset_h - 2],
                    radius=8,
                    outline=accent_rgb + (200,),
                    width=2,
                )
                # Centre all lines vertically using actual line bounding boxes
                lines = fitted["lines"]
                line_bboxes = [inset_draw_a.textbbox((0, 0), l, font=fitted["font"]) for l in lines]
                line_heights = [b[3] - b[1] for b in line_bboxes]   # actual pixel height
                line_tops = [b[1] for b in line_bboxes]             # anchor → top of text
                line_bottoms = [b[3] for b in line_bboxes]          # anchor → bottom of text
                gap = max(2, int(fitted["font_size"] * 0.18))
                total_block_h = sum(line_heights) + gap * (len(lines) - 1)
                current_y = (inset_h - total_block_h) // 2 - line_tops[0]
                for i, line in enumerate(lines):
                    w_line = line_bboxes[i][2] - line_bboxes[i][0]
                    tx_a = (inset_w - w_line) // 2
                    inset_draw_a.text(
                        (tx_a, current_y),
                        line,
                        fill=(220, 220, 220, 255),
                        font=fitted["font"],
                    )
                    if i < len(lines) - 1:
                        current_y += line_bottoms[i] + gap - line_tops[i + 1]

                img.paste(inset_overlay_a, (inset_x, inset_y), inset_overlay_a)
                draw = ImageDraw.Draw(img)

        # ── Inset B : bottom-right (only when inset_count >= 2) ─
        if inset_count < 2:
            return

        inset_w2 = int(self.width * 0.16)
        inset_h2 = int(self.height * 0.18)
        inset_x2 = self.width - inset_w2 - 15
        inset_y2 = self.height - inset_h2 - 15

        label_b = badge_text if badge_text else "DOCUMENTAL"
        fitted_b = self._fit_text_to_box(
            draw, label_b, inset_w2 - 8, inset_h2 - 8, bold=True, min_font_size=10
        )
        if fitted_b:
            inset_overlay_b = Image.new(
                "RGBA", (inset_w2, inset_h2), (15, 15, 25, 150)
            )
            inset_draw_b = ImageDraw.Draw(inset_overlay_b)
            inset_draw_b.rounded_rectangle(
                [2, 2, inset_w2 - 2, inset_h2 - 2],
                radius=8,
                outline=accent_rgb + (170,),
                width=2,
            )
            lines_b = fitted_b["lines"]
            line_bboxes_b = [inset_draw_b.textbbox((0, 0), l, font=fitted_b["font"]) for l in lines_b]
            line_heights_b = [b[3] - b[1] for b in line_bboxes_b]
            line_tops_b = [b[1] for b in line_bboxes_b]
            line_bottoms_b = [b[3] for b in line_bboxes_b]
            gap_b = max(2, int(fitted_b["font_size"] * 0.18))
            total_block_h_b = sum(line_heights_b) + gap_b * (len(lines_b) - 1)
            current_b = (inset_h2 - total_block_h_b) // 2 - line_tops_b[0]
            for i, line in enumerate(lines_b):
                w_line_b = line_bboxes_b[i][2] - line_bboxes_b[i][0]
                tx_b = (inset_w2 - w_line_b) // 2
                inset_draw_b.text(
                    (tx_b, current_b),
                    line,
                    fill=(200, 200, 200, 255),
                    font=fitted_b["font"],
                )
                if i < len(lines_b) - 1:
                    current_b += line_bottoms_b[i] + gap_b - line_tops_b[i + 1]

            img.paste(inset_overlay_b, (inset_x2, inset_y2), inset_overlay_b)
            draw = ImageDraw.Draw(img)

    def _draw_4k_badge(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw a small '4K' badge in the top-right corner."""
        badge_w, badge_h = 128, 60
        padding = 15
        x = self.width - badge_w - padding
        y = padding

        # Semi-transparent dark background
        bg_color = (10, 10, 10)
        draw.rounded_rectangle(
            [x, y, x + badge_w, y + badge_h],
            radius=12,
            fill=bg_color,
            outline=(255, 215, 0),   # yellow border
            width=3,
        )

        # "4K" text
        badge_font = _find_font(32, bold=True)
        text = "4K"
        bbox = draw.textbbox((0, 0), text, font=badge_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = x + (badge_w - tw) // 2
        ty = y + (badge_h - th) // 2 - 2
        draw.text((tx, ty), text, font=badge_font, fill=(255, 255, 255))

    def _draw_badge_stamp(self, draw: ImageDraw.ImageDraw, text: str,
                          accent_rgb: tuple, font_px: int | None = None) -> None:
        """Draw a confidence badge/stamp in the top-right corner (replaces/extends 4K).

        Nov 2026: the old 26 px badge was ~2 px at feed size (illegible). It now
        uses a configurable canvas font (default 40 px → ~5.5 px at 100 px).
        """
        badge_font = _find_font(font_px or 40, bold=True, font_name=self.font_family)
        if not badge_font:
            return
        
        # Measure text
        bbox = draw.textbbox((0, 0), text.upper(), font=badge_font)
        tw = bbox[2] - bbox[0] + 30
        th = bbox[3] - bbox[1] + 16
        x = self.width - tw - 15
        y = 15
        
        # Semi-transparent dark background
        draw.rounded_rectangle(
            [x, y, x + tw, y + th],
            radius=10,
            fill=(10, 10, 12),
            outline=accent_rgb,
            width=3,
        )
        # Text
        tx = x + (tw - (bbox[2] - bbox[0])) // 2
        ty = y + (th - (bbox[3] - bbox[1])) // 2
        draw.text((tx, ty), text.upper(), font=badge_font, fill=(255, 255, 240))

    # ── Focus vignette (radial darkening → eye drawn to centre) ──

    @staticmethod
    def _auto_levels(img, low_pct: float = 0.5, high_pct: float = 99.5):
        """Estira el histograma a los percentiles 0.5/99.5 (P3)."""
        try:
            from PIL import ImageOps
            return ImageOps.autocontrast(img, cutoff=(low_pct, high_pct))
        except Exception:  # pragma: no cover - defensivo
            return img

    @staticmethod
    def _soft_s_curve(img, strength: int = 12):
        """Curva en S suave sobre el canal de luma (+strength % de contraste medio)."""
        s_val = max(0, min(40, int(strength))) / 100.0
        if s_val <= 0:
            return img
        lut = []
        for i in range(256):
            x = i / 255.0
            if x < 0.5:
                y = x * (1.0 - s_val)
            else:
                y = 1.0 - (1.0 - x) * (1.0 - s_val)
            lut.append(max(0, min(255, int(round(y * 255)))))
        return img.point(lut * len(img.getbands()))

    @staticmethod
    def _lift_shadows(img, gamma: float = 0.85, threshold: int = 60):
        """Levanta las sombras bajas sin tocar las luces (P3)."""
        lut = []
        for i in range(256):
            if i >= threshold:
                lut.append(i)
                continue
            val = int(round(255.0 * ((i / 255.0) ** gamma)))
            lut.append(max(i, min(threshold, val)))
        try:
            return img.point(lut * len(img.getbands()))
        except Exception:  # pragma: no cover - defensivo
            return img

    def _apply_focus_vignette(self, img: Image.Image, strength: float = 1.0) -> Image.Image:
        """Apply a soft radial vignette that darkens edges, brightening the centre.

        Creates a circular gradient mask: centre is transparent, corners are dark.
        This naturally guides the viewer's eye to the focal point.

        Args:
            strength: Multiplier for vignette intensity (1.0 = normal, 0.5 = half).
        """
        w, h = self.width, self.height
        cx, cy = w / 2, h / 2
        max_r = max(cx, cy)

        # Radial gradient: 0 (centre) → 1 (corner)
        yv, xv = np.ogrid[:h, :w]
        dist = np.sqrt((xv - cx) ** 2 + (yv - cy) ** 2) / max_r
        # Soft curve: start darkening at ~40 % radius, fully dark at edges
        alpha = np.clip((dist - 0.35) / 0.65, 0, 1) * 140 * strength
        alpha = alpha.astype(np.uint8)

        vignette_overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        vignette_arr = np.array(vignette_overlay)
        vignette_arr[:, :, 3] = alpha  # set alpha channel
        vignette_overlay = Image.fromarray(vignette_arr, "RGBA")

        return Image.alpha_composite(img.convert("RGBA"), vignette_overlay).convert("RGB")

    # ── Viral text rendering ────────────────────────────────

    def _draw_viral_text_with_palette(
        self,
        draw: ImageDraw.ImageDraw,
        lines: list[str],
        font: ImageFont.FreeTypeFont,
        text_color: tuple[int, int, int],
        shadow_color: tuple[int, int, int],
        stroke_width: int = 0,
        stroke_color: tuple[int, int, int] = (0, 0, 0),
    ) -> None:
        """Draw text with aggressive shadow for maximum contrast.

        When *stroke_width* > 0 a coloured outline is drawn around
        each glyph BEFORE the fill, so the text stays readable on
        bright backgrounds without relying solely on drop-shadows.
        """
        line_height = int(font.size * 1.3)
        total_height = line_height * len(lines)
        start_y = int(self.height * 0.62) + (
            self.height - int(self.height * 0.62) - total_height
        ) // 2

        shadow_offset = max(5, font.size // 12)

        for i, line in enumerate(lines):
            bbox = draw.textbbox((0, 0), line, font=font)
            text_width = bbox[2] - bbox[0]
            x = (self.width - text_width) // 2
            y = start_y + i * line_height

            # Multiple shadow layers for depth
            for sx, sy in [
                (x + shadow_offset, y + shadow_offset),
                (x + shadow_offset + 1, y + shadow_offset + 1),
                (x - 2, y - 2),
                (x + 2, y + 2),
                (x - 1, y + 1),
                (x + 1, y - 1),
            ]:
                draw.text((sx, sy), line, font=font, fill=shadow_color,
                          stroke_width=0)

            # Optional outline (stroke) - rendered before fill for clean edge
            if stroke_width > 0:
                draw.text((x, y), line, font=font,
                          fill=text_color,
                          stroke_width=stroke_width,
                          stroke_fill=stroke_color)
            else:
                # Main text (no stroke)
                draw.text((x, y), line, font=font, fill=text_color)

    # ── Helpers ──────────────────────────────────────────────

    @staticmethod
    def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
        """Convert '#RRGGBB' or 'RRGGBB' hex string to (R, G, B) tuple."""
        hex_color = hex_color.lstrip("#")
        if len(hex_color) == 3:
            hex_color = "".join(c * 2 for c in hex_color)
        return tuple(int(hex_color[i:i + 2], 16) for i in (0, 2, 4))

    def _wrap_text_viral(
        self, draw: ImageDraw.ImageDraw, text: str, max_width: int, font: ImageFont.FreeTypeFont,
    ) -> list[str]:
        """Word-wrap for viral thumbnail (max 2 lines, aggressive truncation)."""
        words = text.upper().split()  # UPPERCASE for viral impact
        lines = []
        current = ""

        for word in words:
            test = f"{current} {word}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] <= max_width:
                current = test
            else:
                if current:
                    lines.append(current)
                current = word
                if len(lines) >= 1:  # Only 2 lines max
                    break

        if current and len(lines) < 2:
            lines.append(current)

        if not lines:
            lines = [text.upper()[:40]]

        return lines[:2]

    def _draw_viral_text(
        self, draw: ImageDraw.ImageDraw, lines: list[str],
        font: ImageFont.FreeTypeFont, palette: dict,
    ) -> None:
        """Draw text with aggressive shadow for maximum contrast."""
        text_color = palette.get("text_primary", (240, 240, 245))
        shadow_color = palette.get("text_shadow", (5, 5, 10))
        line_height = int(font.size * 1.3)
        total_height = line_height * len(lines)
        start_y = int(self.height * 0.62) + (self.height - int(self.height * 0.62) - total_height) // 2

        # Thicker shadow offset for viral thumbnails
        shadow_offset = max(5, font.size // 12)

        for i, line in enumerate(lines):
            bbox = draw.textbbox((0, 0), line, font=font)
            text_width = bbox[2] - bbox[0]
            x = (self.width - text_width) // 2
            y = start_y + i * line_height

            # Multiple shadow layers for depth
            for sx, sy in [
                (x + shadow_offset, y + shadow_offset),
                (x + shadow_offset + 1, y + shadow_offset + 1),
                (x - 2, y - 2),
                (x + 2, y + 2),
                (x - 1, y + 1),
                (x + 1, y - 1),
            ]:
                draw.text((sx, sy), line, font=font, fill=shadow_color)

            # Main text
            draw.text((x, y), line, font=font, fill=text_color)

    def _add_classified_overlay(self, draw: ImageDraw.ImageDraw, palette: dict) -> None:
        """Add 'CLASSIFIED' / 'CONFIDENTIAL' aesthetic stamps."""
        accent = palette.get("accent", (220, 40, 40))
        small_font = _find_font(18, bold=True)

        # Top-right "CLASSIFIED" stamp
        stamp_text = "CLASIFICADO"
        bbox = draw.textbbox((0, 0), stamp_text, font=small_font)
        tw = bbox[2] - bbox[0]
        x = self.width - tw - 25
        y = 15

        # Red semi-transparent background for stamp
        draw.rectangle([x - 8, y - 4, x + tw + 8, y + bbox[3] - bbox[1] + 6],
                        fill=(*accent, 180), outline=accent)
        draw.text((x, y), stamp_text, font=small_font, fill=(255, 255, 255))

    # ── Rescue-themed overlays (distress signal style) ───────────

    def _draw_mayday_banner(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw emergency MAYDAY hazard banner across the top of the thumbnail.

        A black strip with alternating orange diagonal hazard stripes and
        a bold white '⚠ MAYDAY' centred label, mimicking emergency rescue tape.
        """
        banner_h = 45
        rescue_orange = (255, 92, 0)
        black = (13, 13, 13)

        # ── Black background strip ──────────────────────────────
        draw.rectangle([0, 0, self.width, banner_h], fill=black)

        # ── Diagonal hazard stripes ─────────────────────────────
        stripe_spacing = 22
        stripe_width = 8
        for start_x in range(-banner_h, self.width + banner_h, stripe_spacing):
            # Each stripe is a parallelogram (slanted rectangle)
            draw.polygon([
                (start_x, 0),
                (start_x + stripe_width, 0),
                (start_x + banner_h + stripe_width, banner_h),
                (start_x + banner_h, banner_h),
            ], fill=rescue_orange)

        # ── MAYDAY text centred on top of stripes ──────────────
        banner_font = _find_font(26, bold=True)
        label = "⚠  MAYDAY"
        bbox = draw.textbbox((0, 0), label, font=banner_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = (self.width - tw) // 2
        ty = (banner_h - th) // 2 - 1

        # Black outline behind text for readability over stripes
        for ox, oy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            draw.text((tx + ox, ty + oy), label, font=banner_font, fill=black)
        draw.text((tx, ty), label, font=banner_font, fill=(255, 255, 255))

    def _draw_coordinates_overlay(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw fake GPS coordinates in bottom-left corner.

        Mimics an expedition log / distress beacon transmission.
        Coordinates are randomly chosen from a pool of real expedition
        locations to maintain authenticity.
        """
        import random as _random

        coords_pool = [
            "LAT: 64°08'N  ·  LONG: 21°56'W  ·  SIN CONTACTO",       # Iceland / Franklin area
            "LAT: 78°13'N  ·  LONG: 15°38'E  ·  ÚLTIMA POSICIÓN",    # Svalbard
            "LAT: 27°59'S  ·  LONG: 86°56'E  ·  SEÑAL PERDIDA",       # Everest region
            "LAT: 41°44'N  ·  LONG: 49°57'W  ·  SIN RESPUESTA",       # Titanic area
            "LAT: 68°50'S  ·  LONG: 90°35'W  ·  EXPEDICIÓN PERDIDA",   # Antarctic
        ]
        coord_text = _random.choice(coords_pool)

        # Use monospace font for authentic GPS/radio look
        mono_path = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
        if Path(mono_path).exists():
            mono_font = ImageFont.truetype(mono_path, 14)
        else:
            mono_font = _find_font(14, bold=False)
        padding = 12
        y = self.height - 32

        # Semi-transparent dark background pill behind text
        bbox = draw.textbbox((0, 0), coord_text, font=mono_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.rounded_rectangle(
            [padding - 6, y - 4, padding + tw + 12 + 8, y + th + 4],
            radius=6,
            fill=(6, 12, 24),  # deep navy
            outline=(255, 92, 0),
            width=1,
        )
        # Orange accent dot before text
        draw.ellipse(
            [padding + 2, y + th // 2 - 3, padding + 8, y + th // 2 + 3],
            fill=(255, 92, 0),
        )
        draw.text((padding + 14, y), coord_text, font=mono_font,
                  fill=(235, 240, 245))

    def _draw_sin_senal_stamp(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw a 'SIN SEÑAL' red stamp in the top-right corner.

        Positioned below the 4K badge (if present) or at default top-right offset.
        Uses a bold red pill with orange border for a 'stamped on' look.
        """
        # Position: below 4K badge if present, else default top-right
        badge_offset = 80 if self.show_4k_badge else 0
        stamp_x = self.width - 145
        stamp_y = 15 + badge_offset
        stamp_w = 130
        stamp_h = 36

        # Red pill background
        draw.rounded_rectangle(
            [stamp_x, stamp_y, stamp_x + stamp_w, stamp_y + stamp_h],
            radius=8,
            fill=(180, 35, 35),          # rescue red
            outline=(255, 92, 0),         # orange border
            width=2,
        )

        # "SIN SEÑAL" text centred
        stamp_font = _find_font(17, bold=True)
        label = "SIN SEÑAL"
        bbox = draw.textbbox((0, 0), label, font=stamp_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = stamp_x + (stamp_w - tw) // 2
        ty = stamp_y + (stamp_h - th) // 2 - 1
        draw.text((tx, ty), label, font=stamp_font, fill=(255, 255, 255))

    # ── Medical-themed overlays (clinical_mystery style) ────────

    def _draw_ecg_waveform(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw an ECG heartbeat waveform across the bottom of the thumbnail.

        A glowing cyan medical monitor line with a characteristic
        PQRST complex (normal sinus rhythm) that pulses across
        the bottom edge, giving a clinical monitoring aesthetic.
        """
        medical_cyan = (0, 180, 216)      # bright medical cyan
        dark_cyan = (0, 60, 80)
        glow_cyan = (0, 220, 255)          # glow highlight

        # ── ECG baseline strip at bottom ──────────────────────
        ecg_y_center = self.height - 55
        strip_h = 40
        draw.rectangle(
            [0, ecg_y_center - strip_h // 2, self.width, ecg_y_center + strip_h // 2],
            fill=(6, 12, 24),               # deep navy background
        )
        # Subtle top edge glow
        draw.line(
            [(0, ecg_y_center - strip_h // 2), (self.width, ecg_y_center - strip_h // 2)],
            fill=(*medical_cyan, 80), width=1,
        )

        # ── ECG waveform (simplified PQRST complex x3) ────────
        # Each complex spans ~140px, with flat line between
        complex_width = 140
        gap_width = 180
        start_x = 60
        amp = 18  # amplitude (pixels from baseline)

        for rep in range(3):
            cx = start_x + rep * (complex_width + gap_width)
            if cx > self.width - 40:
                break

            # P wave (small bump)
            draw.arc(
                [cx, ecg_y_center - amp // 2, cx + 20, ecg_y_center + amp // 2],
                180, 360, fill=medical_cyan, width=2,
            )
            # Flat return to baseline
            draw.line(
                [(cx + 20, ecg_y_center), (cx + 35, ecg_y_center)],
                fill=medical_cyan, width=2,
            )
            # Q dip (small downward spike)
            draw.line(
                [(cx + 35, ecg_y_center), (cx + 42, ecg_y_center + 8),
                 (cx + 48, ecg_y_center)],
                fill=medical_cyan, width=2,
            )
            # R spike (tall upward spike — main beat)
            draw.line(
                [(cx + 48, ecg_y_center), (cx + 54, ecg_y_center - amp),
                 (cx + 60, ecg_y_center)],
                fill=glow_cyan, width=3,
            )
            # S dip (downward)
            draw.line(
                [(cx + 60, ecg_y_center), (cx + 66, ecg_y_center + 10),
                 (cx + 72, ecg_y_center)],
                fill=medical_cyan, width=2,
            )
            # T wave (broad bump)
            draw.arc(
                [cx + 72, ecg_y_center - 10, cx + 100, ecg_y_center + 10],
                180, 360, fill=medical_cyan, width=2,
            )
            # Return to baseline
            draw.line(
                [(cx + 100, ecg_y_center), (cx + complex_width, ecg_y_center)],
                fill=medical_cyan, width=2,
            )

        # ── Glowing dot (heartbeat indicator) at top-left of strip
        dot_x, dot_y = 18, ecg_y_center - strip_h // 2 + 12
        for r in range(3, 0, -1):
            alpha = 100 - r * 25
            draw.ellipse(
                [dot_x - r * 2, dot_y - r * 2, dot_x + r * 2, dot_y + r * 2],
                fill=(*glow_cyan, alpha),
            )
        draw.ellipse([dot_x - 3, dot_y - 3, dot_x + 3, dot_y + 3], fill=glow_cyan)

        # ── Small "HR" label
        hr_font = _find_font(11, bold=True)
        draw.text((32, ecg_y_center - strip_h // 2 + 3), "HR: 72 BPM",
                  font=hr_font, fill=(0, 180, 216))

    def _draw_medical_cross_stamp(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw a glowing medical cross (+) stamp in the top-left corner.

        A semi-transparent red pill with a bold white '+' symbol,
        surrounded by a subtle cyan glow to create a medical
        urgency aesthetic. Positioned opposite the 4K badge.
        """
        medical_red = (230, 57, 70)       # emergency red
        glow_cyan = (0, 220, 255)
        padding = 15

        # ── Cross stamp pill ──────────────────────────────────
        cross_size = 54
        cross_x = padding
        cross_y = padding

        # Glow halo behind
        for r in range(4, 0, -1):
            draw.rounded_rectangle(
                [cross_x - r, cross_y - r, cross_x + cross_size + r, cross_y + cross_size + r],
                radius=14,
                fill=(*glow_cyan, 25 - r * 5),
            )

        # Red pill background
        draw.rounded_rectangle(
            [cross_x, cross_y, cross_x + cross_size, cross_y + cross_size],
            radius=12,
            fill=medical_red,
            outline=(*glow_cyan, 180),
            width=2,
        )

        # White '+' cross
        cross_font = _find_font(36, bold=True)
        cross_label = "+"
        bbox = draw.textbbox((0, 0), cross_label, font=cross_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = cross_x + (cross_size - tw) // 2
        ty = cross_y + (cross_size - th) // 2 - 2
        # Shadow
        draw.text((tx + 1, ty + 1), cross_label, font=cross_font,
                  fill=(0, 0, 0, 80))
        # Main text
        draw.text((tx, ty), cross_label, font=cross_font,
                  fill=(255, 255, 255))

    def _draw_diagnosis_badge(self, draw: ImageDraw.ImageDraw) -> None:
        """Draw a 'DIAGNÓSTICO' badge pill in the top-right corner.

        Positioned below the 4K badge (if present) in the same column.
        Uses an emergency red pill with cyan border for a
        'medical alert / case file' aesthetic.
        """
        medical_red = (200, 40, 45)
        medical_cyan = (0, 200, 230)

        # Position: below 4K badge if present
        badge_offset = 80 if self.show_4k_badge else 0
        badge_x = self.width - 155
        badge_y = 15 + badge_offset
        badge_w = 140
        badge_h = 36

        # Glow halo
        for r in range(3, 0, -1):
            draw.rounded_rectangle(
                [badge_x - r, badge_y - r, badge_x + badge_w + r, badge_y + badge_h + r],
                radius=10,
                fill=(*medical_cyan, 20 - r * 6),
            )

        # Red pill background
        draw.rounded_rectangle(
            [badge_x, badge_y, badge_x + badge_w, badge_y + badge_h],
            radius=8,
            fill=medical_red,
            outline=medical_cyan,
            width=2,
        )

        # "DIAGNÓSTICO" text
        badge_font = _find_font(16, bold=True)
        label = "DIAGNÓSTICO"
        bbox = draw.textbbox((0, 0), label, font=badge_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = badge_x + (badge_w - tw) // 2
        ty = badge_y + (badge_h - th) // 2 - 1
        draw.text((tx, ty), label, font=badge_font, fill=(255, 255, 255))

    # ── helpers ──────────────────────────────────────────────────

    def _resize_salient_crop(self, img: Image.Image) -> Image.Image:
        """Crop to 16:9 around the highest edge-energy region (subject-first).

        ``THUMBNAIL_SALIENT_CROP=False`` restores the old centred crop. The
        saliency map is a cheap Canny+Gaussian energy field at 96x54, so no
        model download and no GPU are required.
        """
        w, h = img.size
        target_ratio = self.width / self.height
        current_ratio = w / h
        if current_ratio > target_ratio:
            crop_w, crop_h = int(h * target_ratio), h
        else:
            crop_w, crop_h = w, int(w / target_ratio)
        crop_w = min(w, max(1, crop_w))
        crop_h = min(h, max(1, crop_h))
        if crop_w == w and crop_h == h:
            return img.resize((self.width, self.height), Image.LANCZOS)

        cx_pct, cy_pct = 0.5, 0.5
        try:
            import cv2
            arr = np.asarray(img.convert("L").resize((96, 54)))
            edges = cv2.Canny(arr, 50, 150).astype(np.float32)
            energy = cv2.GaussianBlur(edges, (0, 0), 3)
            total = float(energy.sum())
            if total > 1e-6:
                ys, xs = np.indices(energy.shape)
                cx_pct = float((energy * xs).sum() / total) / 95.0
                cy_pct = float((energy * ys).sum() / total) / 53.0
        except Exception:  # noqa: BLE001
            cx_pct, cy_pct = 0.5, 0.5

        left = int(cx_pct * w - crop_w / 2)
        top = int(cy_pct * h - crop_h / 2)
        left = max(0, min(left, w - crop_w))
        top = max(0, min(top, h - crop_h))
        img = img.crop((left, top, left + crop_w, top + crop_h))
        return img.resize((self.width, self.height), Image.LANCZOS)

    @staticmethod
    def _box_overlap_ratio(a, b) -> float:
        ax0, ay0, ax1, ay1 = (int(v) for v in a[:4])
        bx0, by0, bx1, by1 = (int(v) for v in b[:4])
        ix0, iy0 = max(ax0, bx0), max(ay0, by0)
        ix1, iy1 = min(ax1, bx1), min(ay1, by1)
        if ix1 <= ix0 or iy1 <= iy0:
            return 0.0
        inter = (ix1 - ix0) * (iy1 - iy0)
        area = max(1, (ax1 - ax0) * (ay1 - ay0))
        return inter / area

    def _face_bbox(self, img: Image.Image) -> tuple[int, int, int, int] | None:
        """Bounding box of the largest frontal face (canvas coordinates).

        Text-over-subject QC uses faces, not generic edge blobs: covering a
        face is the failure that costs clicks, while text over a large object
        is often intentional and readable with a panel.
        """
        try:
            import cv2
            gray = np.asarray(img.convert("L"))
            cascade = cv2.CascadeClassifier(
                cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
            )
            faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5,
                                             minSize=(60, 60))
            if len(faces) == 0:
                return None
            x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
            return (int(x), int(y), int(x + w), int(y + h))
        except Exception:  # noqa: BLE001
            return None

    def _salient_bbox(self, img: Image.Image) -> tuple[int, int, int, int] | None:
        """Bounding box of the strongest edges in canvas coordinates.

        Used to keep the text out of the subject. Returns ``None`` when the
        image has no clear energy concentration (then the layout decides).
        """
        try:
            import cv2
            arr = np.asarray(img.convert("L").resize((96, 54)))
            edges = cv2.Canny(arr, 50, 150).astype(np.float32)
            energy = cv2.GaussianBlur(edges, (0, 0), 3)
            threshold = float(np.percentile(energy, 80))
            ys, xs = np.where(energy >= threshold)
            if len(xs) < 12:
                return None
            sx = self.width / 95.0
            sy = self.height / 53.0
            box = (int(xs.min() * sx), int(ys.min() * sy),
                   int((xs.max() + 1) * sx), int((ys.max() + 1) * sy))
            # Reject a box that covers almost the whole frame: it carries no
            # location information and would flip the text zone randomly.
            if (box[2] - box[0]) * (box[3] - box[1]) > 0.55 * self.width * self.height:
                return None
            return box
        except Exception:  # noqa: BLE001
            return None

    def _should_draw_text_panel(self, img: Image.Image,
                                boxes: list[list[int]]) -> bool:
        """Panel only when the text region is not readable on its own."""
        mode = self.text_panel_mode
        if mode in ("false", "off", "never"):
            return False
        if mode in ("true", "on", "always"):
            return True
        try:
            luma = np.asarray(img.convert("L"), dtype=np.float32)
            means = []
            for box in boxes:
                x0, y0, x1, y1 = (int(v) for v in box)
                x0, y0 = max(0, x0), max(0, y0)
                x1, y1 = min(self.width, x1), min(self.height, y1)
                if x1 <= x0 or y1 <= y0:
                    continue
                means.append(float(luma[y0:y1, x0:x1].mean()))
            if not means:
                return False
            # White text on a bright background needs a panel; on a dark
            # background it is already readable (and a panel would flatten it).
            return (sum(means) / len(means)) > 110
        except Exception:  # noqa: BLE001
            return False

    def _draw_text_panel(self, img: Image.Image, boxes: list[list[int]],
                         accent_rgb: tuple) -> ImageDraw.ImageDraw:
        """Composite a subtle dark panel + accent bar behind the text block."""
        x0 = min(int(b[0]) for b in boxes)
        y0 = min(int(b[1]) for b in boxes)
        x1 = max(int(b[2]) for b in boxes)
        y1 = max(int(b[3]) for b in boxes)
        pad_x = max(18, int(self.width * 0.015))
        pad_y = max(12, int(self.height * 0.015))
        x0 = max(0, x0 - pad_x)
        y0 = max(0, y0 - pad_y)
        x1 = min(self.width, x1 + pad_x)
        y1 = min(self.height, y1 + pad_y)
        overlay = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        odraw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=max(10, int(self.height * 0.02)),
            fill=(0, 0, 0, max(0, min(220, self.text_panel_opacity))),
        )
        bar_w = max(4, int(self.width * 0.006))
        odraw.rectangle([x0, y0, x0 + bar_w, y1], fill=(*accent_rgb, 230))
        img.paste(Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB"),
                  (0, 0))
        return ImageDraw.Draw(img)

    def _resize_center_crop(self, img: Image.Image) -> Image.Image:
        w, h = img.size
        target_ratio = self.width / self.height
        current_ratio = w / h

        if current_ratio > target_ratio:
            new_w = int(h * target_ratio)
            left = (w - new_w) // 2
            img = img.crop((left, 0, left + new_w, h))
        else:
            new_h = int(w / target_ratio)
            top = (h - new_h) // 2
            img = img.crop((0, top, w, top + new_h))

        return img.resize((self.width, self.height), Image.LANCZOS)

    def _measure_text_size(self, draw, text: str, font) -> tuple:
        """Return (width, height) of text with given font."""
        bbox = draw.textbbox((0, 0), text, font=font)
        return bbox[2] - bbox[0], bbox[3] - bbox[1]

    def _fit_text_to_box(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        box_width: int,
        box_height: int,
        bold: bool = True,
        min_font_size: int = 10,
    ) -> dict | None:
        """Fit text inside a fixed-size box by wrapping and scaling font.

        Strategy:
        1. Start with font at 40 % of box height.
        2. Measure text width → if it overflows box, try word-wrapping
           into 2 lines and re-measure.
        3. If 2-line wrap still overflows, iteratively shrink font by
           2 px down to *min_font_size*.
        4. If even the minimum font overflows, truncate with "…".
        5. Returns None when text is empty or cannot be rendered at
           min_font_size + 1-char.

        Returns:
            dict with keys ``lines``, ``font``, ``font_size``,
            ``total_h``, ``line_spacing`` — or None.
        """
        if not text or not text.strip():
            return None

        text = text.strip()

        def _wrap_two(text_str: str, max_w: int, font) -> list[str]:
            """Pure word-wrap into at most 2 lines."""
            words = text_str.split()
            if not words:
                return [text_str]
            line1, line2 = "", ""
            best = [text_str]  # fallback: single line
            # Try split point
            for i in range(1, len(words) + 1):
                l1 = " ".join(words[:i]).strip()
                l2 = " ".join(words[i:]).strip()
                w1, _ = self._measure_text_size(draw, l1, font)
                w2, _ = self._measure_text_size(draw, l2, font) if l2 else (0, 0)
                if w1 <= max_w and w2 <= max_w:
                    best = [l1, l2] if l2 else [l1]
                    break
            return best

        # Start with a generous font size
        font_size = max(min_font_size + 2, int(box_height * 0.38))
        font = _find_font(font_size, bold=bold, font_name=self.font_family)
        if not font:
            return None

        max_w = box_width - 12  # internal padding

        for _ in range(20):  # safety cap
            w, _ = self._measure_text_size(draw, text, font)
            if w <= max_w:
                # Single line fits
                h, _ = self._measure_text_size(draw, text, font)
                if getattr(font, 'size', font_size) is not None:
                    _, asc, _, _ = draw.textbbox((0, 0), "Ag", font=font)
                    line_h = asc
                else:
                    line_h = font_size
                return {
                    "lines": [text],
                    "font": font,
                    "font_size": font_size,
                    "total_h": line_h,
                    "line_spacing": 2,
                }

            # Try 2-line wrap
            wrapped = _wrap_two(text, max_w, font)
            if len(wrapped) == 2:
                w1, _ = self._measure_text_size(draw, wrapped[0], font)
                w2, _ = self._measure_text_size(draw, wrapped[1], font)
            else:
                w1, w2 = w, 0

            if w1 <= max_w and w2 <= max_w:
                # Both lines fit
                _, asc, _, _ = draw.textbbox((0, 0), "Ag", font=font)
                line_h = int(asc * 1.15)
                total_h = line_h * len(wrapped)
                if total_h <= box_height - 6:
                    return {
                        "lines": wrapped,
                        "font": font,
                        "font_size": font_size,
                        "total_h": total_h,
                        "line_spacing": int(asc * 0.15),
                    }

            # Shrink and retry
            if font_size <= min_font_size:
                break
            font_size -= 2
            font = _find_font(font_size, bold=bold, font_name=self.font_family)
            if not font:
                return None

        # Last resort: truncate with ellipsis
        font = _find_font(min_font_size, bold=bold, font_name=self.font_family)
        if not font:
            return None
        truncated = text[:8] + "…" if len(text) > 8 else text
        w_trunc, _ = self._measure_text_size(draw, truncated, font)
        if w_trunc <= max_w:
            _, asc, _, _ = draw.textbbox((0, 0), "Ag", font=font)
            return {
                "lines": [truncated],
                "font": font,
                "font_size": min_font_size,
                "total_h": asc,
                "line_spacing": 0,
            }

        return None

    def _draw_gradient_overlay(
        self, overlay: Image.Image, draw: ImageDraw.ImageDraw
    ) -> Image.Image:
        start_y = int(self.height * 0.55)
        end_y = self.height
        for y in range(start_y, end_y):
            alpha = int(180 * (y - start_y) / (end_y - start_y))
            draw.line([(0, y), (self.width, y)], fill=(0, 0, 0, alpha))
        return overlay

    def _wrap_text(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        max_width: int,
        max_lines: int = 2,
    ) -> list[str]:
        words = text.split()
        lines: list[str] = []
        current = ""

        for word in words:
            test = f"{current} {word}".strip()
            bbox = draw.textbbox((0, 0), test, font=self.font)
            if bbox[2] - bbox[0] <= max_width:
                current = test
            else:
                if current:
                    lines.append(current)
                current = word
                if len(lines) >= max_lines - 1:
                    break

        if current:
            remaining = " ".join(words[len(" ".join(lines).split()) :])
            if remaining:
                bbox_full = draw.textbbox((0, 0), f"{current} {remaining}", font=self.font)
                if bbox_full[2] - bbox_full[0] > max_width:
                    truncated = ""
                    for ch in remaining:
                        test_line = f"{current} {truncated}{ch}"
                        bbox_test = draw.textbbox((0, 0), test_line, font=self.font)
                        if bbox_test[2] - bbox_test[0] <= max_width:
                            truncated += ch
                        else:
                            current = f"{current} {truncated.strip()}..."
                            break
                    else:
                        current = f"{current} {remaining}"
                else:
                    current = f"{current} {remaining}"
            lines.append(current)

        # If we couldn't fit anything (edge case), force single line
        if not lines:
            lines = [text[:50] + "..."]

        return lines[:max_lines]

    def _draw_text_with_shadow(
        self, draw: ImageDraw.ImageDraw, lines: list[str]
    ) -> None:
        shadow_color = self.palette.get("text_shadow", (10, 10, 10))
        text_color = self.palette.get("text", (230, 230, 230))
        line_height = int(self.font_size * 1.25)
        total_height = line_height * len(lines)
        start_y = int(self.height * 0.62) + (self.height // 2 - int(self.height * 0.62) - total_height) // 2

        shadow_offset = max(3, self.font_size // 18)

        for i, line in enumerate(lines):
            bbox = draw.textbbox((0, 0), line, font=self.font)
            text_width = bbox[2] - bbox[0]
            x = (self.width - text_width) // 2
            y = start_y + i * line_height

            for sx, sy in [
                (x + shadow_offset, y + shadow_offset),
                (x - 1, y - 1),
                (x + 1, y + 1),
            ]:
                draw.text((sx, sy), line, font=self.font, fill=shadow_color)

            draw.text((x, y), line, font=self.font, fill=text_color)

    @staticmethod
    def _slugify(text: str) -> str:
        out = ""
        for ch in text.lower():
            if ch.isalnum():
                out += ch
            elif ch in (" ", "-", "_"):
                out += "_"
        while "__" in out:
            out = out.replace("__", "_")
        return out.strip("_")
