"""Tests for media_fetcher.py — video fallback chain, second pass, scene_ranges sync.

Run:  python3 -m pytest tests/test_media_fetcher.py -v
"""

import sys
from pathlib import Path
# Raíz del repo dinámica (mismo patrón que tests/conftest.py) — permite correr
# los tests desde un worktree o desde el árbol principal.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from unittest.mock import MagicMock, patch


# ── Config helpers ───────────────────────────────────────────────

def _make_media_strategy(**overrides):
    """Build a MEDIA_STRATEGY dict with sensible defaults."""
    cfg = {
        "media_per_block": 1,
        "prefer_video": True,
        "max_video_blocks_pct": 50,
        "target_video_pct": 50,
        "max_placeholder_pct": 0,
        "video_fallback_to_image": True,
        "video_min_duration": 4,
        "video_max_duration": 20,
        "video_providers": [
            {"name": "pexels", "api_key_env": "PEXELS_API_KEY"},
        ],
        "fallback_query": "test fallback cinematic",
        "fallback_query_simple": "test fallback simple",
        "ken_burns_zoom_min": 2,
        "ken_burns_zoom_max": 7,
        "ai_image_fallback": False,
        "ai_max_per_video": 0,
    }
    cfg.update(overrides)
    return cfg


def _make_config(**overrides):
    """Build a mock config object with MEDIA_STRATEGY."""
    config = MagicMock()
    config.MEDIA_STRATEGY = _make_media_strategy(**overrides)
    return config


def _make_scene_range(**kwargs):
    """Build a minimal scene range dict."""
    return {
        "start": kwargs.get("start", 0),
        "end": kwargs.get("end", kwargs.get("duration", 5)),
        "duration": kwargs.get("duration", 5),
        "tipo": kwargs.get("tipo", "desarrollo"),
        "texto": kwargs.get("texto", "test text."),
        "media_tipo": kwargs.get("media_tipo", "imagen"),
        "asset_idx": kwargs.get("asset_idx", 0),
        "search_query_en": kwargs.get("search_query_en", "test query"),
        "is_transition": kwargs.get("is_transition", False),
    }


def _make_video_result(path="/tmp/test.mp4", duration=10.0, source="pexels_video"):
    return {"path": path, "type": "video", "duration": duration, "source": source}


def _make_image_result(path="/tmp/test.jpg", source="pexels_photo"):
    return {"path": path, "type": "image", "duration": None, "source": source}


# ── Tests ────────────────────────────────────────────────────────

class TestVideoFallbackChain:
    """_try_video_providers should try exact → simplified → generic queries."""

    def test_tries_exact_query_first(self):
        """Exact query succeeds on first attempt → no fallback needed."""
        import importlib
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        # Need at least one provider to prevent early return
        mock_provider = MagicMock()
        mock_provider.name = "mock"
        fetcher.video_providers = [mock_provider]

        # Also suppress fallback queries so we don't trigger attempt 3
        fetcher._media_strategy["video_fallback_queries"] = []

        # Patch _try_all_video_providers to succeed on exact query
        mock_result = _make_video_result()
        fetcher._try_all_video_providers = MagicMock(return_value=mock_result)

        result = fetcher._try_video_providers("test query exact", target_dur=7.0)

        assert result is not None
        assert result["type"] == "video"
        # Should have been called with the exact query (first attempt)
        # min_dur = max(7.0*0.8, 1.0) = ~5.6, max_dur = 7.0*4.0 = 28.0
        fetcher._try_all_video_providers.assert_called_once()
        call_args = fetcher._try_all_video_providers.call_args[0]
        assert call_args[0] == "test query exact"
        assert abs(call_args[1] - 5.6) < 0.01, f"min_dur ~5.6, got {call_args[1]}"
        assert call_args[2] == 28.0  # updated: 7.0 * 4.0 = 28.0

    def test_falls_back_to_simplified_query(self):
        """Exact query fails, simplified query succeeds."""
        import importlib
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        fetcher.video_providers = [MagicMock()]  # non-empty list to skip early return

        # Wire up video_fallback_queries to empty so we test simplified path
        fetcher._media_strategy["video_fallback_queries"] = []

        # Patch youtube_cc liberal attempt to fail immediately
        call_count = [0]

        def mock_try_all(query, min_dur, max_dur, skip_urls=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return None  # exact query fails
            elif call_count[0] == 2:
                # simplified query succeeds
                return _make_video_result(source="simplified")

        fetcher._try_all_video_providers = MagicMock(side_effect=mock_try_all)

        # No youtube_cc provider to trigger attempt 4
        result = fetcher._try_video_providers("very long specific query test here", target_dur=7.0)

        assert result is not None
        assert result["source"] == "simplified"
        # First call: exact query
        # Second call: simplified query (first 3-4 keywords)
        assert fetcher._try_all_video_providers.call_count >= 2


class TestSecondPass:
    """Second pass should rescue video scenes when quota is below minimum."""

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_second_pass_triggers_below_min(self, mock_sleep):
        """Below min_video_pct → second pass tries generic queries."""
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(
            target_video_pct=50,
            min_video_pct=30,
            video_fallback_queries=["generic aerial drone"],
        )
        fetcher = MediaFetcher(config=cfg)
        # C7: keep hook/climax as video-priority by providing a visual bible.
        fetcher._visual_bible = {"visual_universe": "test", "scene_visual_map": []}

        # 5 scenes: scenes 0,1 are hook/climax → video-priority by type, but
        # the v2 fetch returns images for ALL scenes (videos "failed").
        scenes = [
            _make_scene_range(start=0, duration=5, media_tipo="video", asset_idx=0, tipo="hook"),
            _make_scene_range(start=5, duration=5, media_tipo="video", asset_idx=1, tipo="climax"),
            _make_scene_range(start=10, duration=5, media_tipo="imagen", asset_idx=2),
            _make_scene_range(start=15, duration=5, media_tipo="imagen", asset_idx=3),
            _make_scene_range(start=20, duration=5, media_tipo="imagen", asset_idx=4),
        ]

        # v2 path: per-scene fetch (unique image per scene to satisfy dedup)
        def mock_fetch_tiers(scene, scene_idx, total_scenes, is_video_priority,
                             target_dur, ctx, ai_used, ai_max, ai_enabled,
                             force_images=False, is_stock_image_priority=False,
                             scene_tier=None):
            return (_make_image_result(path=f"/tmp/img_{scene_idx}.jpg"), 0, {})

        fetcher._fetch_with_ai_tiers = MagicMock(side_effect=mock_fetch_tiers)

        # Second pass rescue: first 2 generic-video attempts succeed
        video_count = [0]

        def mock_try_video(query, target_dur):
            video_count[0] += 1
            if video_count[0] <= 2:
                return _make_video_result(path=f"/tmp/vid_{video_count[0]}.mp4")
            return None

        fetcher._try_video_providers = MagicMock(side_effect=mock_try_video)

        # Image-fallback scene expansion is out of scope for this test
        fetcher._reconcile_actual_image_fallbacks = (
            lambda scenes, results, fn: (scenes, results)
        )

        results = fetcher.fetch_for_script(
            bloques=[{"texto": "test", "tipo": "desarrollo"} for _ in range(5)],
            scene_ranges=scenes,
        )

        assert len(results) == 5
        # At least 2 video results (1 from first pass + 1 from rescue)
        video_results = [r for r in results if r.get("type") == "video"]
        assert len(video_results) >= 2, f"Expected >=2 video, got {len(video_results)}"


class TestSceneRangesSync:
    """After fetch, scene_ranges media_tipo should reflect actual asset type."""

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_media_tipo_synced_after_fetch(self, mock_sleep):
        """scene_ranges[i]["media_tipo"] = results[i]["type"] after fetch."""
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(
            target_video_pct=0,  # no video slots → all image
            min_video_pct=0,
            video_fallback_queries=[],
            # Isolation: this unit test must never reach local_sd/stable_horde
            # or Pollo. AI tiers are disabled AND guarded below.
            ai_image_primary=False,
            ai_image_fallback=False,
            ai_max_per_video=0,
        )
        fetcher = MediaFetcher(config=cfg)
        # Real value (6s max image scene) — un MagicMock flotaría a ~1-2.5
        # y partiría cada escena de 5s en subescenas placeholder sin media.
        cfg.IMAGE_SCENE_DURATION_MAX = 6.0

        scenes = [
            _make_scene_range(start=0, duration=5, media_tipo="video", asset_idx=0),
            _make_scene_range(start=5, duration=5, media_tipo="video", asset_idx=1),
        ]

        # Mock _fetch_asset_exhaustive (v2 path) to return image results
        # The v2 path uses _interleaved_providers → _search_provider_page, not
        # the legacy _try_* methods.  Distinct path per scene, matching the
        # production "never repeat an image" invariant.
        def mock_fetch_exhaustive(scene, query_pool, want_video, target_dur, ctx, force_images=False):
            idx = scene.get("asset_idx", 0)
            return _make_image_result(path=f"/tmp/img_{idx}.jpg")

        fetcher._fetch_asset_exhaustive = MagicMock(side_effect=mock_fetch_exhaustive)

        def _forbidden_generation(*args, **kwargs):
            raise AssertionError(
                "test_media_tipo_synced_after_fetch must not invoke AI image "
                "generation (local_sd/stable_horde/Pollo); mock the stock tier"
            )

        with patch.object(
            fetcher, "_try_ai_image_chain", side_effect=_forbidden_generation
        ), patch.object(
            fetcher, "_try_pollo_scene", side_effect=_forbidden_generation
        ):
            results = fetcher.fetch_for_script(
                bloques=[{"texto": "test", "tipo": "desarrollo"}] * 2,
                scene_ranges=scenes,
            )

        # After fetch, scene_ranges should be synced
        assert scenes[0]["media_tipo"] == "image", (
            f"Expected 'image', got {scenes[0]['media_tipo']}"
        )
        assert scenes[1]["media_tipo"] == "image", (
            f"Expected 'image', got {scenes[1]['media_tipo']}"
        )


class TestVideoValidation:
    """Tests for _is_valid_video with ffprobe integration."""

    def test_valid_video_uses_ffprobe(self):
        """ffprobe is called and returns duration on valid video."""
        from pipeline.media_fetcher import MediaFetcher
        import tempfile

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "12.5"

            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
                f.write(b'\x00\x00\x00\x18ftypisom' + b'\x00' * 50000)
                path = Path(f.name)

            try:
                result = MediaFetcher._is_valid_video(path)
                assert result is True
                assert mock_run.called, "ffprobe must be called"
            finally:
                path.unlink(missing_ok=True)

    def test_corrupt_video_rejected_by_ffprobe(self):
        """Video with valid header but ffprobe failure → rejected."""
        from pipeline.media_fetcher import MediaFetcher
        import tempfile

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 1
            mock_run.return_value.stderr = "Invalid data found when processing input"

            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
                f.write(b'\x00\x00\x00\x18ftypisom' + b'\x00' * 50000)
                path = Path(f.name)

            try:
                result = MediaFetcher._is_valid_video(path)
                assert result is False, "Corrupt video must be rejected"
            finally:
                path.unlink(missing_ok=True)

    def test_html_file_rejected_quickly(self):
        """HTML files are caught before ffprobe (saves time)."""
        from pipeline.media_fetcher import MediaFetcher
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(b'<!DOCTYPE html><html>Not a video</html>')
            path = Path(f.name)

        try:
            with patch("subprocess.run") as mock_run:
                result = MediaFetcher._is_valid_video(path)
                assert result is False
                # ffprobe should NOT be called for HTML
                assert not mock_run.called
        finally:
            path.unlink(missing_ok=True)


class TestVideoForcing:
    """Test that hook and climax scenes are forced to video."""

    def test_hook_and_climax_always_get_video(self):
        """Hook and climax scenes are always classified as video-priority."""
        from pipeline.media_fetcher import MediaFetcher

        config = _make_config(target_video_pct=40)
        mf = MediaFetcher(config)
        mf.video_providers = []
        mf._pexels = None
        mf._unsplash = None
        mf._used_image_urls = set()
        # C7: hook/climax keep stock video only when the visual bible exists.
        mf._visual_bible = {"visual_universe": "test", "scene_visual_map": []}

        scenes = [
            _make_scene_range(tipo="hook", duration=6, media_tipo="imagen", asset_idx=0),
            _make_scene_range(tipo="desarrollo", duration=8, media_tipo="imagen", asset_idx=1),
            _make_scene_range(tipo="climax", duration=10, media_tipo="imagen", asset_idx=2),
            _make_scene_range(tipo="reflexion", duration=5, media_tipo="imagen", asset_idx=3),
            _make_scene_range(tipo="desarrollo", duration=7, media_tipo="imagen", asset_idx=4),
        ]

        video_scenes, _stock, _types = mf._classify_scenes(scenes)
        assert 0 in video_scenes, "hook must be video-priority"
        assert 2 in video_scenes, "climax must be video-priority"

        # v2 fetch path with a distinct image per scene (dedup-safe)
        def mock_fetch_tiers(scene, scene_idx, total_scenes, is_video_priority,
                             target_dur, ctx, ai_used, ai_max, ai_enabled,
                             force_images=False, is_stock_image_priority=False,
                             scene_tier=None):
            return (_make_image_result(path=f"/tmp/img_{scene_idx}.jpg"), 0, {})

        mf._fetch_with_ai_tiers = MagicMock(side_effect=mock_fetch_tiers)
        mf._reconcile_actual_image_fallbacks = (
            lambda scenes, results, fn: (scenes, results)
        )

        result = mf.fetch_for_script(
            bloques=[{"texto": "h"}, {"texto": "d1"}, {"texto": "c"},
                     {"texto": "r"}, {"texto": "d2"}],
            scene_ranges=scenes,
        )

        # All scenes should have a result (image fallback)
        assert len(result) == 5
        assert all(r.get("path") for r in result)


class TestVideoValidation:
    """Test _is_valid_video rejects corrupt files that pass header check
    but have damaged frame data (the root cause of frozen-video renders)."""

    @staticmethod
    def _make_fake_mp4(path: Path, size: int = 100000):
        """Create a file that looks like MP4 (ftyp box) but is bogus data."""
        data = b'\x00\x00\x00\x18ftypmp42' + b'\x00' * (size - 12)
        path.write_bytes(data)

    def test_rejects_html_as_video(self, tmp_path):
        """HTML content disguised as video should be rejected."""
        from pipeline.media_fetcher import MediaFetcher
        html_file = tmp_path / "fake.mp4"
        html_file.write_text("<!DOCTYPE html><html>...</html>")
        assert not MediaFetcher._is_valid_video(html_file), "HTML should be rejected"

    def test_rejects_zero_duration(self, tmp_path):
        """A valid-looking MP4 with ffprobe reporting 0 duration should fail."""
        from pipeline.media_fetcher import MediaFetcher
        mp4_file = tmp_path / "zero.mp4"
        self._make_fake_mp4(mp4_file)
        # ffprobe will fail because this is not a real video → should return False
        assert not MediaFetcher._is_valid_video(mp4_file), "Fake MP4 without real streams should fail"

    def test_rejects_corrupt_frames_via_ffmpeg(self, tmp_path):
        """A file that passes ffprobe but has frame decode errors
        in ffmpeg null-decode check should be rejected."""
        from pipeline.media_fetcher import MediaFetcher

        # Create a valid-looking MP4 with magic bytes but no real stream
        mp4_file = tmp_path / "corrupt_frames.mp4"
        self._make_fake_mp4(mp4_file)

        # Without mocking ffmpeg, the null-decode check will find errors
        # since there are no real frames to decode
        assert not MediaFetcher._is_valid_video(mp4_file), (
            "Files with frame decode errors should be rejected"
        )

    @patch("subprocess.run")
    def test_valid_video_passes_all_checks(self, mock_run, tmp_path):
        """A properly valid video should pass header, ffprobe, and frame checks."""
        from pipeline.media_fetcher import MediaFetcher

        mp4_file = tmp_path / "valid.mp4"
        self._make_fake_mp4(mp4_file)

        # Mock all 3 phases (ffprobe + 3 x ffmpeg decode checks)
        def fake_run(args, **kwargs):
            cmd_str = " ".join(args)
            result = MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""
            if "ffprobe" in cmd_str:
                result.stdout = "15.0"
            return result

        mock_run.side_effect = fake_run
        assert MediaFetcher._is_valid_video(mp4_file), "Valid video should pass all checks"

    @patch("subprocess.run")
    def test_rejects_on_frame_decode_error(self, mock_run, tmp_path):
        """When ffprobe passes but ffmpeg null-decode returns stderr
        (indicating corrupt frames), the file should be rejected."""
        from pipeline.media_fetcher import MediaFetcher

        mp4_file = tmp_path / "bad_frames.mp4"
        self._make_fake_mp4(mp4_file)

        call_count = 0
        def fake_run(args, **kwargs):
            nonlocal call_count
            call_count += 1
            cmd_str = " ".join(args)
            result = MagicMock()
            if "ffprobe" in cmd_str:
                result.returncode = 0
                result.stdout = "23.42"
                result.stderr = ""
            elif "ffmpeg" in cmd_str and call_count == 3:
                # Middle check fails with decode errors
                result.returncode = 1
                result.stderr = "Error while decoding stream"
            else:
                result.returncode = 0
                result.stderr = ""
            return result

        mock_run.side_effect = fake_run
        assert not MediaFetcher._is_valid_video(mp4_file), (
            "Frame decode error at any check should reject the file"
        )


class TestOnDemandUrgentFetch:
    """Regression: scenes that fell to black placeholders during assembly
    (Pollo AI returned identical images → dedup rejected every duplicate)
    must be recoverable via ``fetch_single_image_urgent`` — the fetcher
    returns a fresh, unused image for a scene's query even after the
    pre-fetched pool was exhausted (videos #2174/#2175/#2176/#2178)."""

    def _make_fetcher(self, candidates):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        provider = MagicMock()
        provider.available = True
        provider.name = "test_provider"
        provider.search.return_value = candidates
        fetcher._image_providers = [provider]
        return fetcher

    def test_returns_fresh_image_when_available(self):
        from pipeline.media_fetcher import MediaFetcher

        cand = MagicMock()
        cand.url = "https://cdn.test/img1.jpg"
        cand.id = "img1"
        fetcher = self._make_fetcher([cand])

        with patch.object(
            MediaFetcher, "_download_image",
            return_value=Path("/tmp/fill_test.jpg"),
        ), patch.object(
            MediaFetcher, "_is_valid_image", return_value=True,
        ):
            asset = fetcher.fetch_single_image_urgent("ancient ruins")
        assert asset is not None
        assert asset.get("type") == "image"
        assert asset.get("path") is not None

    def test_skips_urls_already_used_in_this_video(self):
        from pipeline.media_fetcher import MediaFetcher

        cand1 = MagicMock()
        cand1.url = "https://cdn.test/dup.jpg"
        cand1.id = "dup1"
        cand2 = MagicMock()
        cand2.url = "https://cdn.test/fresh.jpg"
        cand2.id = "fresh1"
        fetcher = self._make_fetcher([cand1, cand2])
        fetcher._used_image_urls.add("https://cdn.test/dup.jpg")  # already in this video

        with patch.object(
            MediaFetcher, "_download_image",
            return_value=Path("/tmp/fill_test.jpg"),
        ), patch.object(
            MediaFetcher, "_is_valid_image", return_value=True,
        ):
            asset = fetcher.fetch_single_image_urgent("ancient ruins")
        assert asset is not None
        # Must NOT return the duplicate URL
        assert "dup.jpg" not in asset.get("path", "")

    def test_returns_none_when_all_providers_exhausted(self):
        from pipeline.media_fetcher import MediaFetcher

        cand = MagicMock()
        cand.url = "https://cdn.test/img1.jpg"
        cand.id = "img1"
        fetcher = self._make_fetcher([cand])
        fetcher._used_image_urls.add("https://cdn.test/img1.jpg")
        fetcher._used_asset_urls.add("https://cdn.test/img1.jpg")
        # _urgent_used_urls is lazily created by fetch_single_image_urgent —
        # pre-seed it the same way the method does.
        if not hasattr(fetcher, "_urgent_used_urls"):
            fetcher._urgent_used_urls = set()
        fetcher._urgent_used_urls.add("https://cdn.test/img1.jpg")

        asset = fetcher.fetch_single_image_urgent("ancient ruins")
        assert asset is None, "All dedup sets hold the URL → must return None (caller falls to placeholder)"


class TestAIImageDedup:
    """AI image cache hits must never be assigned twice within a video."""

    @staticmethod
    def _fake_jpeg(path):
        path.write_bytes(b"\xff\xd8\xff" + b"\x00" * 6100)
        return path

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_ai_image_chain_rejects_cache_duplicate(self, mock_sleep):
        """Same cached file returned for 2 scenes → second is rejected."""
        import tempfile
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(ai_image_primary=True)
        cfg.MEDIA_STRATEGY["ai_image_providers"] = ["pollinations", "local_sd"]
        fetcher = MediaFetcher(config=cfg)

        fake_path = Path(tempfile.gettempdir()) / "ai_cache_dedup_test.jpg"
        self._fake_jpeg(fake_path)

        mock_polli = MagicMock()
        mock_polli.generate.return_value = fake_path
        mock_sd = MagicMock()
        mock_sd.generate.return_value = None

        fetcher._pollinations = mock_polli
        fetcher._local_sd = mock_sd

        scene = {"tipo": "desarrollo", "texto": "narration", "duration": 5,
                 "search_query_en": "test query"}

        # First scene: cached file is fresh → accepted
        asset1 = fetcher._try_ai_image_chain(scene, scene_idx=0, total_scenes=3)
        assert asset1 is not None and str(asset1["path"]) == str(fake_path)

        # Second scene: SAME cached file → must be rejected and try local_sd
        asset2 = fetcher._try_ai_image_chain(scene, scene_idx=1, total_scenes=3)
        assert asset2 is None, "cache duplicate must be rejected"
        assert mock_sd.generate.called, "local_sd should be tried after dup rejection"

        fake_path.unlink(missing_ok=True)


class TestFetchUniquenessGate:
    """Post-fetch gate must abort fast when distinct media is insufficient."""

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_gate_raises_on_duplicate_images(self, mock_sleep):
        """Every scene assigned the SAME image → RuntimeError before render."""
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(target_video_pct=0, min_video_pct=0,
                           video_fallback_queries=[])
        fetcher = MediaFetcher(config=cfg)

        scenes = [
            _make_scene_range(start=i * 5, duration=5, media_tipo="imagen", asset_idx=i)
            for i in range(5)
        ]

        # Bypass the real fetch chain: ALL scenes get the same image path.
        dup_asset = {"path": "/tmp/dup.jpg", "type": "image",
                     "duration": None, "source": "pexels_photo"}
        fetcher._fetch_with_ai_tiers = MagicMock(return_value=(dup_asset, 0, {}))
        # Avoid real reconciliation/network: keep results as-is.
        fetcher._reconcile_actual_image_fallbacks = MagicMock(
            side_effect=lambda scenes, results, fn: (scenes, results)
        )

        with pytest.raises(RuntimeError, match="DISTINCT media"):
            fetcher.fetch_for_script(
                bloques=[{"tipo": "desarrollo", "texto": "t"} for _ in range(5)],
                scene_ranges=scenes,
            )

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_gate_passes_with_distinct_images(self, mock_sleep):
        """Distinct image per scene → no error."""
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(target_video_pct=0, min_video_pct=0,
                           video_fallback_queries=[])
        fetcher = MediaFetcher(config=cfg)

        scenes = [
            _make_scene_range(start=i * 5, duration=5, media_tipo="imagen", asset_idx=i)
            for i in range(5)
        ]

        def fake_fetch(scene, scene_idx, **kwargs):
            asset = {"path": f"/tmp/unique_{scene_idx}.jpg", "type": "image",
                     "duration": None, "source": "pexels_photo"}
            return asset, 0, {}

        fetcher._fetch_with_ai_tiers = MagicMock(side_effect=fake_fetch)
        fetcher._reconcile_actual_image_fallbacks = MagicMock(
            side_effect=lambda scenes, results, fn: (scenes, results)
        )

        results = fetcher.fetch_for_script(
            bloques=[{"tipo": "desarrollo", "texto": "t"} for _ in range(5)],
            scene_ranges=scenes,
        )
        assert len(results) == 5
        assert all(r.get("type") == "image" for r in results)


class TestStockImagePriority:
    """stock_image_pct reclassifies ~X% of non-video scenes to try real
    stock images (Pixabay/Unsplash) before AI generation."""

    def _fetcher(self, **overrides):
        from pipeline.media_fetcher import MediaFetcher
        cfg = _make_config(
            video_scene_pct_max=30,
            video_scene_hard_cap=12,
            video_min_scene_duration=6,
            video_first_half_pct=40,
            ai_image_primary=True,
            **overrides,
        )
        return MediaFetcher(cfg)

    def test_classify_assigns_roughly_15_percent(self):
        """~15% of non-video scenes become stock_image_priority, disjoint
        from video scenes, and never hook/climax."""
        mf = self._fetcher(stock_image_pct=15)
        scenes = [
            _make_scene_range(tipo=t, duration=d, asset_idx=i)
            for i, (t, d) in enumerate([
                ("hook", 8), ("desarrollo", 8), ("desarrollo", 8),
                ("desarrollo", 8), ("desarrollo", 8), ("desarrollo", 8),
                ("reflexion", 5), ("cierre", 5), ("desarrollo", 8),
                ("desarrollo", 8),
            ])
        ]
        n = len(scenes)
        video_scenes, stock_image_scenes, scene_types = mf._classify_scenes(scenes)

        assert len(stock_image_scenes) == round(0.15 * n)
        assert stock_image_scenes.isdisjoint(video_scenes)
        for idx in stock_image_scenes:
            assert scene_types[idx] == "stock_image_priority"
            assert scenes[idx]["tipo"] not in ("hook", "climax")
        # All scenes typed into one of the three buckets
        assert set(scene_types.values()) <= {
            "video_priority", "stock_image_priority", "ai_image",
        }

    def test_zero_pct_keeps_previous_behavior(self):
        """stock_image_pct=0 → only video_priority and ai_image buckets."""
        mf = self._fetcher(stock_image_pct=0)
        scenes = [
            _make_scene_range(tipo="desarrollo", duration=8, asset_idx=i)
            for i in range(6)
        ]
        video_scenes, stock_image_scenes, scene_types = mf._classify_scenes(scenes)

        assert len(stock_image_scenes) == 0
        assert all(v in ("video_priority", "ai_image")
                   for v in scene_types.values())

    def test_stock_image_chain_tries_stock_image_before_ai(self):
        """stock_image_priority scenes fetch stock image first (want_video=False,
        force_images=True) and never call the AI chain while it succeeds."""
        mf = self._fetcher(stock_image_pct=15)
        scene = _make_scene_range(tipo="desarrollo", duration=8, asset_idx=0)
        img_asset = _make_image_result()

        with patch.object(mf, "_build_query_pool", return_value=["test query"]), \
             patch.object(mf, "_try_ai_image_chain") as ai_mock, \
             patch.object(mf, "_fetch_asset_exhaustive") as fetch_mock:
            fetch_mock.return_value = img_asset
            asset, _, _ = mf._fetch_with_ai_tiers(
                scene=scene, scene_idx=0, total_scenes=10,
                is_video_priority=False, target_dur=8.0, ctx=None,
                ai_used=0, ai_max=5, ai_enabled=True,
                is_stock_image_priority=True,
            )

        assert asset == img_asset
        ai_mock.assert_not_called()
        kwargs = fetch_mock.call_args.kwargs
        assert kwargs.get("want_video") is False
        assert kwargs.get("force_images") is True

    def test_ai_chain_tries_ai_before_stock_image(self):
        """Plain ai_image scenes still try AI generation first — the stock
        image change must not alter the default chain."""
        mf = self._fetcher(stock_image_pct=15)
        scene = _make_scene_range(tipo="desarrollo", duration=8, asset_idx=0)
        ai_asset = _make_image_result(path="/tmp/ai.jpg", source="pollinations")

        with patch.object(mf, "_build_query_pool", return_value=["test query"]), \
             patch.object(mf, "_try_ai_image_chain", return_value=ai_asset) as ai_mock, \
             patch.object(mf, "_fetch_asset_exhaustive") as fetch_mock:
            asset, _, _ = mf._fetch_with_ai_tiers(
                scene=scene, scene_idx=0, total_scenes=10,
                is_video_priority=False, target_dur=8.0, ctx=None,
                ai_used=0, ai_max=5, ai_enabled=True,
                is_stock_image_priority=False,
            )

        assert asset == ai_asset
        ai_mock.assert_called_once()
        fetch_mock.assert_not_called()


# ── Stock relevance & era anchoring (v9) ───────────────────────────

class TestEraAnchoredSearchQuery:
    """_build_search_query must keep a HIGH-priority era anchor for
    historical scenes and skip it for timeless ones."""

    @staticmethod
    def _make_ctx(era_decade="17th century", era="siglo_XVII"):
        from pipeline.theme_extractor import ThemeContext
        return ThemeContext(
            genre="historico_siglo_XVII",
            era=era,
            era_decade=era_decade,
            key_motifs=["barcos", "hielo"],
            forbidden_elements=["tecnología moderna"],
            theme_keywords_en=["sailing", "ship", "arctic", "historical"],
            primary_subject="wooden sailing ship",
        )

    def test_historical_query_keeps_era_anchor_and_is_not_truncated(self):
        from pipeline.media_fetcher import MediaFetcher

        ctx = self._make_ctx()
        result = MediaFetcher._build_search_query(
            "crew mutiny ship arctic ice",
            theme_keywords=ctx.theme_keywords_en,
            theme_ctx=ctx,
        )
        assert "17th century" in result, f"era anchor missing: {result!r}"
        assert len(result) <= 100, f"query over budget: {result!r}"
        assert result.strip()[-1] not in (" ",), "query ends with stray space"

    def test_timeless_scene_has_no_era_anchor(self):
        from pipeline.media_fetcher import MediaFetcher
        from pipeline.theme_extractor import ThemeContext

        ctx = ThemeContext(genre="documental", era="presente", era_decade="")
        result = MediaFetcher._build_search_query(
            "city skyline modern",
            theme_keywords=[],
            theme_ctx=ctx,
        )
        assert "17th century" not in result

    def test_era_disabled_via_config_flag(self):
        from pipeline.media_fetcher import MediaFetcher

        ctx = self._make_ctx()
        result = MediaFetcher._build_search_query(
            "crew mutiny ship arctic ice",
            theme_keywords=ctx.theme_keywords_en,
            theme_ctx=ctx,
            era_enabled=False,
        )
        assert "17th century" not in result


class TestRelevanceAndAnachronism:
    """_relevance_score / _is_anachronistic reject modern footage in
    historical scenes and prefer era-appropriate candidates."""

    def _make_fetcher(self):
        from pipeline.media_fetcher import MediaFetcher
        fetcher = MediaFetcher(config=_make_config())
        return fetcher

    @staticmethod
    def _make_historical_ctx():
        from pipeline.theme_extractor import ThemeContext
        return ThemeContext(
            genre="historico_siglo_XVII",
            era="17th century",
            era_decade="17th century",
            key_motifs=["barcos"],
            theme_keywords_en=["sailing", "ship", "historical"],
            primary_subject="wooden sailing ship",
        )

    def test_modern_city_candidate_is_anachronistic(self):
        fetcher = self._make_fetcher()
        ctx = self._make_historical_ctx()
        candidate = {"tags": ["modern", "city", "canal"], "title": "",
                     "page_url": "", "url": "http://x/1.mp4"}
        assert fetcher._is_anachronistic(candidate, ctx) is True

    def test_sailing_ship_candidate_not_anachronistic_and_scores(self):
        fetcher = self._make_fetcher()
        ctx = self._make_historical_ctx()
        scene = _make_scene_range(search_query_en="crew mutiny arctic ice")
        candidate = {"tags": ["sailing", "ship", "arctic", "ice"], "title": "",
                     "page_url": "", "url": "http://x/2.mp4"}
        assert fetcher._is_anachronistic(candidate, ctx) is False
        assert fetcher._relevance_score(candidate, scene, ctx) > 0

    def test_anachronistic_candidate_gets_zero_or_penalized_score(self):
        fetcher = self._make_fetcher()
        ctx = self._make_historical_ctx()
        scene = _make_scene_range(search_query_en="sailing ship arctic ice")
        # Overlaps on "ship"/"arctic" but contains modern city terms
        candidate = {"tags": ["ship", "arctic", "modern", "city"], "title": "",
                     "page_url": "", "url": "http://x/3.mp4"}
        score = fetcher._relevance_score(candidate, scene, ctx)
        assert score >= 0
        # Penalty must cancel the positive overlap
        assert score < 1.0

    def test_no_metadata_is_defensive_score_zero_not_anachronistic(self):
        fetcher = self._make_fetcher()
        ctx = self._make_historical_ctx()
        candidate = {"tags": [], "title": "", "page_url": "", "url": "http://x/4.mp4"}
        assert fetcher._is_anachronistic(candidate, ctx) is False
        assert fetcher._relevance_score(candidate, {}, ctx) == 0


class TestQueryPoolEraVariant:
    """_build_query_pool must include an era-anchored variant for
    historical scenes (exhaustive path uses pool queries directly)."""

    def test_era_variant_present_in_pool(self):
        from pipeline.media_fetcher import MediaFetcher
        from pipeline.theme_extractor import ThemeContext

        fetcher = MediaFetcher(config=_make_config())
        ctx = ThemeContext(
            genre="historico_siglo_XVII", era="17th century", era_decade="17th century",
            key_motifs=["barcos"], theme_keywords_en=["sailing", "ship", "historical"],
            primary_subject="wooden sailing ship",
        )
        scene = _make_scene_range(search_query_en="crew mutiny arctic ice")
        pool = fetcher._build_query_pool(scene, ctx)
        assert any("17th century" in q for q in pool), f"no era variant in pool: {pool}"

    def test_no_era_variant_for_timeless_scene(self):
        from pipeline.media_fetcher import MediaFetcher
        from pipeline.theme_extractor import ThemeContext

        fetcher = MediaFetcher(config=_make_config())
        ctx = ThemeContext(genre="documental", era="presente", era_decade="")
        scene = _make_scene_range(search_query_en="city skyline modern")
        pool = fetcher._build_query_pool(scene, ctx)
        assert not any("17th century" in q for q in pool)


class TestHookClimaxVideoGate:
    """C7: hook/climax only get stock video when the visual bible exists."""

    def _fetcher(self, has_bible, flag=True):
        from pipeline.media_fetcher import MediaFetcher
        f = object.__new__(MediaFetcher)
        f._media_strategy = {
            "hook_climax_video_requires_bible": flag,
            "video_min_scene_duration": 6,
            "video_first_half_pct": 40,
            "video_scene_pct_max": 80,
            "video_scene_hard_cap": 50,
            "stock_image_pct": 0,
        }
        f._visual_bible = {"visual_universe": "x"} if has_bible else None
        return f

    def test_hook_climax_blocked_without_bible(self):
        scenes = [
            _make_scene_range(tipo="hook", duration=8, start=0, end=8),
            _make_scene_range(tipo="desarrollo", duration=8, start=8, end=16),
            _make_scene_range(tipo="climax", duration=8, start=16, end=24),
        ]
        f = self._fetcher(has_bible=False)
        video_scenes, _, _ = f._classify_scenes(scenes)
        # hook (0) and climax (2) must NOT be video-priority without a bible
        assert 0 not in video_scenes
        assert 2 not in video_scenes

    def test_hook_climax_allowed_with_bible(self):
        scenes = [
            _make_scene_range(tipo="hook", duration=8, start=0, end=8),
            _make_scene_range(tipo="desarrollo", duration=8, start=8, end=16),
            _make_scene_range(tipo="climax", duration=8, start=16, end=24),
        ]
        f = self._fetcher(has_bible=True)
        video_scenes, _, _ = f._classify_scenes(scenes)
        assert 0 in video_scenes  # hook allowed when bible present
        assert 2 in video_scenes  # climax allowed when bible present

    def test_policy_flag_can_be_disabled(self):
        scenes = [
            _make_scene_range(tipo="hook", duration=8, start=0, end=8),
        ]
        f = self._fetcher(has_bible=False, flag=False)
        video_scenes, _, _ = f._classify_scenes(scenes)
        assert 0 in video_scenes  # gate disabled → hook gets video anyway


# ── Fase 1 (calidad-coherencia): metadata & large-download preference ──

class TestImageCandidateMetadata:
    """_search_image_provider_page must NOT discard width/height/description."""

    def test_search_image_provider_page_preserves_dimensions(self):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        provider = MagicMock()
        provider.search_paginated.return_value = ([{
            "id": "123",
            "download_url": "https://cdn.test/x.jpg",
            "fallback_download_url": None,
            "width": 1920,
            "height": 1080,
            "description": "a church at dawn",
        }], 42)

        candidates = fetcher._search_image_provider_page(provider, "church dawn", page=1)

        assert len(candidates) == 1
        cand = candidates[0]
        assert cand["width"] == 1920, f"width lost: {cand}"
        assert cand["height"] == 1080, f"height lost: {cand}"
        assert cand["description"] == "a church at dawn", f"description lost: {cand}"
        assert cand["type"] == "image"
        assert cand["_total_available"] == 42


class TestPreferLargeDownload:
    """Low-res image candidates are deferred; accepted with a flag only when
    no larger candidate could be downloaded (never blocks the pipeline)."""

    def _fetcher(self, **overrides):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config(**overrides))
        fetcher._scene_context = MagicMock(return_value=None)
        fetcher._is_asset_duplicate = MagicMock(return_value=False)
        fetcher._is_anachronistic = MagicMock(return_value=False)
        fetcher._relevance_score = MagicMock(return_value=0.0)
        return fetcher

    @staticmethod
    def _img(img_id, width):
        return {
            "id": img_id,
            "url": f"https://cdn.test/{img_id}.jpg",
            "download_url": f"https://cdn.test/{img_id}.jpg",
            "type": "image",
            "source": "pixabay_photo",
            "width": width,
            "height": 480,
        }

    def test_low_res_deferred_for_larger_candidate(self):
        from unittest.mock import patch as _patch

        fetcher = self._fetcher(min_stock_image_width=1280)
        low = self._img("low", 640)
        high = self._img("high", 1920)

        calls = []

        def fake_download(provider, candidate):
            calls.append(candidate["id"])
            return {
                "path": f"/tmp/{candidate['id']}.jpg",
                "type": "image",
                "source": candidate["source"],
                "width": candidate.get("width"),
                "height": candidate.get("height"),
            }

        fetcher._download_candidate = MagicMock(side_effect=fake_download)

        with _patch("pipeline.cinematic_staging.rank_candidates", return_value=None):
            result = fetcher._try_download_best_candidate(
                [low, high], MagicMock(), _make_scene_range(), None,
            )

        assert result is not None
        assert result["path"].endswith("high.jpg"), f"chose {result['path']}"
        assert calls[0] == "high", f"low-res tried first: {calls}"

    def test_all_low_res_accepted_with_flag(self):
        from unittest.mock import patch as _patch

        fetcher = self._fetcher(min_stock_image_width=1280)
        low1 = self._img("low1", 640)
        low2 = self._img("low2", 800)

        def fake_download(provider, candidate):
            return {
                "path": f"/tmp/{candidate['id']}.jpg",
                "type": "image",
                "source": candidate["source"],
            }

        fetcher._download_candidate = MagicMock(side_effect=fake_download)

        with _patch("pipeline.cinematic_staging.rank_candidates", return_value=None):
            result = fetcher._try_download_best_candidate(
                [low1, low2], MagicMock(), _make_scene_range(), None,
            )

        assert result is not None, "low-res candidate must still be accepted"
        assert result.get("quality_flag") == "low_res"

    def test_video_candidate_not_deferred(self):
        """Video candidates (type=video) must never be treated as low-res."""
        from unittest.mock import patch as _patch

        fetcher = self._fetcher(min_stock_image_width=1280)
        video = {
            "id": "",
            "url": "https://cdn.test/clip.mp4",
            "type": "video",
            "source": "pexels",
            "duration": 8,
        }
        fetcher._download_candidate = MagicMock(return_value={
            "path": "/tmp/clip.mp4", "type": "video",
            "duration": 8, "source": "pexels",
        })

        with _patch("pipeline.cinematic_staging.rank_candidates", return_value=None):
            result = fetcher._try_download_best_candidate(
                [video], MagicMock(), _make_scene_range(), None,
            )

        assert result is not None
        assert result["type"] == "video"
        assert "quality_flag" not in result


class TestAssetDecisionRecord:
    """Fase 0: structured per-scene decision log must never raise."""

    def test_no_raise_with_empty_or_missing_asset(self, caplog):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        caplog.set_level("INFO", logger="pipeline.media_fetcher")
        # None of these must raise.
        fetcher._asset_decision_record(0, {}, {}, "", None, "")
        fetcher._asset_decision_record(1, None, None)
        fetcher._asset_decision_record(2, {"texto": "x"}, {"type": "image", "path": None})

    def test_logs_single_structured_line(self, caplog):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        caplog.set_level("INFO", logger="pipeline.media_fetcher")

        fetcher._asset_decision_record(
            scene_idx=3,
            scene={"tipo": "desarrollo", "search_query_en": "ancient ruins"},
            asset={"type": "image", "source": "pixabay_photo",
                   "path": "/tmp/x.jpg", "width": 1920, "height": 1080},
            query_used="ancient ruins",
            score=0.42,
            reason="tier_selected",
        )

        messages = [r.getMessage() for r in caplog.records
                    if "asset_decision" in r.getMessage()]
        assert len(messages) == 1
        line = messages[0]
        assert "scene=3" in line
        assert "width=1920" in line
        assert "height=1080" in line
        assert "reason=tier_selected" in line

    def test_disabled_flag_suppresses_log(self, caplog):
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        fetcher._asset_decision_log_enabled = False
        caplog.set_level("INFO", logger="pipeline.media_fetcher")

        fetcher._asset_decision_record(
            0, {"texto": "x"}, {"type": "image", "path": "/tmp/x.jpg"},
        )
        assert not [r for r in caplog.records if "asset_decision" in r.getMessage()]


# ── Fase 4a (calidad-coherencia): query pool + fallback ladder ──────

class TestActionAwareQueryPool:
    """The pool starts with the action-exact query and never drops the action
    while action variants remain (explicit fallback ladder)."""

    def _fetcher(self, **strategy):
        from pipeline.media_fetcher import MediaFetcher

        f = MediaFetcher.__new__(MediaFetcher)
        base = {
            "era_anchor_enabled": True,
            "fallback_queries": [],
            "action_scene_boost": True,
            "require_action_match": False,
            "max_generic_fallback_pct": 20,
        }
        base.update(strategy)
        f._media_strategy = base
        f._config = {}
        return f

    def test_action_query_precedes_generic_fallbacks(self):
        from pipeline.theme_extractor import ThemeContext

        f = self._fetcher()
        scene = {
            "search_query_en": "archaeologist excavating tomb",
            "texto": "The archaeologist excavates the ancient tomb.",
            "tipo": "desarrollo",
        }
        ctx = ThemeContext(era="presente", era_decade="")
        pool = f._build_query_pool(scene, ctx, scene_idx=0)

        assert pool
        # First variant is action-exact (contains the narrated action).
        assert "excavat" in pool[0].lower()

    def test_no_generic_before_action_variants(self):
        from pipeline.cinematic_staging import classify_query_tier
        from pipeline.theme_extractor import ThemeContext

        f = self._fetcher()
        scene = {
            "search_query_en": "sailors sailing storm",
            "texto": "The sailors sail through the storm.",
            "tipo": "desarrollo",
        }
        ctx = ThemeContext(era="presente", era_decade="")
        pool = f._build_query_pool(scene, ctx, scene_idx=0)

        # Once a generic tier appears, no action-tier query may follow it.
        seen_generic = False
        for query in pool:
            tier = classify_query_tier(query, None)
            if tier in ("context", "symbolic"):
                seen_generic = True
            elif seen_generic and tier in ("action_exact", "action_compatible"):
                pytest.fail(f"action query after generic tier: {query!r}")

    def test_ladder_helper_orders_tiers(self):
        from pipeline.cinematic_staging import build_fallback_ladder

        ladder = build_fallback_ladder({
            "symbolic": ["symbolic motif"],
            "context": ["context establishing"],
            "action_compatible": ["compatible action"],
            "action_exact": ["exact action"],
        })
        assert ladder == [
            "exact action", "compatible action", "context establishing", "symbolic motif",
        ]

    def test_bool_and_pct_config_tolerant(self):
        """Config coercion must never break a channel (validator)."""
        from config.config_validator import validate_channel_config

        config = {
            "MEDIA_STRATEGY": {
                "action_scene_boost": "yes",       # not bool → True
                "require_action_match": 1,          # not bool → False
                "max_generic_fallback_pct": 250,    # out of range → 20
            },
        }
        validate_channel_config("test_slug", config)
        media = config["MEDIA_STRATEGY"]
        assert media["action_scene_boost"] is True
        assert media["require_action_match"] is False
        assert media["max_generic_fallback_pct"] == 20.0


# ── Fase 4b: cobertura de clips (objetivo 80 %) ─────────────────────

class TestVideoCoverageFase4b:
    """Clips en todo el runtime, boost a acción, tope 0 = sin tope fijo,
    métrica por tiempo y fallback a imagen."""

    def _classifier(self, **strategy):
        from pipeline.media_fetcher import MediaFetcher

        f = MediaFetcher.__new__(MediaFetcher)
        base = {
            "video_min_scene_duration": 6,
            "video_first_half_pct": 40,
            "video_scene_pct_min": 20,
            "video_scene_pct_max": 80,
            "video_scene_hard_cap": 0,
            "stock_image_pct": 0,
            "hook_climax_video_requires_bible": True,
            "action_scene_boost": True,
            "target_video_time_pct": 80,
        }
        base.update(strategy)
        f._media_strategy = base
        # A bible avoids the C7 hook/climax video gate in these fixtures.
        f._visual_bible = {"visual_universe": "x"}
        return f

    def test_classify_covers_full_runtime(self):
        """Clips are eligible beyond the first 40 % of runtime."""
        f = self._classifier()
        scenes = [
            _make_scene_range(tipo="desarrollo", duration=12, asset_idx=i)
            for i in range(10)
        ]
        video_scenes, _, _ = f._classify_scenes(scenes)
        assert len(video_scenes) >= round(0.80 * 10), video_scenes
        # At least one clip lands past the old 40 % window.
        assert any(i >= 4 for i in video_scenes), video_scenes

    def test_action_scene_gets_boost(self):
        """With a single slot, a late ACTION scene outranks early static ones."""
        f = self._classifier(video_scene_pct_max=20)
        scenes = [
            _make_scene_range(
                tipo="desarrollo", duration=8, asset_idx=i,
                search_query_en="desert panorama",
            )
            for i in range(5)
        ]
        scenes[-1]["search_query_en"] = "archaeologist excavating an ancient tomb"
        scenes[-1]["texto"] = "The archaeologist excavates the tomb."

        video_scenes, _, _ = f._classify_scenes(scenes)
        assert 4 in video_scenes, "late action scene must receive the action boost"
        assert 0 not in video_scenes, "early static scene must lose the slot"

    def test_hard_cap_zero_means_no_fixed_cap(self):
        """hard_cap=0 delegates to the RAM governor, not to 0 videos."""
        f = self._classifier()
        scenes = [
            _make_scene_range(tipo="desarrollo", duration=12, asset_idx=i)
            for i in range(10)
        ]
        video_scenes, _, _ = f._classify_scenes(scenes)
        assert len(video_scenes) == 8  # 80 % of 10, not min(8, 0)

    def test_should_continue_video_search_uses_new_caps(self):
        f = self._classifier()
        f._video_quality_scores = [0.9]
        # 10 scenes, max 80 % → continue below 8, stop at 8.
        assert f._should_continue_video_search(7, 10) is True
        assert f._should_continue_video_search(8, 10) is False

        g = self._classifier(video_scene_hard_cap=3)
        g._video_quality_scores = [0.9]
        # An explicit hard cap still stops earlier than the percentage.
        assert g._should_continue_video_search(3, 10) is False
        assert g._should_continue_video_search(2, 10) is True

    @patch("pipeline.media_fetcher.time.sleep", return_value=None)
    def test_hard_cap_zero_does_not_force_images(self, mock_sleep):
        """A run with hard_cap=0 still fetches videos (cap is not zeroed)."""
        from pipeline.media_fetcher import MediaFetcher

        cfg = _make_config(
            video_scene_pct_max=80,
            video_scene_hard_cap=0,
            video_min_scene_duration=6,
            min_video_pct=0,
            video_fallback_queries=[],
        )
        fetcher = MediaFetcher(config=cfg)
        fetcher._visual_bible = {"visual_universe": "x", "scene_visual_map": []}
        scenes = [
            _make_scene_range(tipo="desarrollo", duration=8, asset_idx=i)
            for i in range(4)
        ]

        def mock_fetch_tiers(scene, scene_idx, total_scenes, is_video_priority,
                             target_dur, ctx, ai_used, ai_max, ai_enabled,
                             force_images=False, is_stock_image_priority=False,
                             scene_tier=None):
            return (_make_video_result(path=f"/tmp/vid_{scene_idx}.mp4"), 0, {})

        fetcher._fetch_with_ai_tiers = MagicMock(side_effect=mock_fetch_tiers)
        fetcher._reconcile_actual_image_fallbacks = (
            lambda s, r, fn: (s, r)
        )

        results = fetcher.fetch_for_script(
            bloques=[{"texto": "t"} for _ in range(4)], scene_ranges=scenes,
        )
        assert len(results) == 4
        assert all(r.get("type") == "video" for r in results)

    def test_video_priority_falls_back_to_image(self):
        """No suitable clip → the tier chain continues to the AI image."""
        from pipeline.media_fetcher import MediaFetcher

        fetcher = MediaFetcher(config=_make_config())
        fetcher._build_query_pool = MagicMock(return_value=["action query"])
        fetcher._try_stock_video_tier = MagicMock(return_value=None)
        fetcher._try_ai_image_chain = MagicMock(
            return_value=_make_image_result(path="/tmp/ai_unique.jpg")
        )

        asset, _ai_used, _q = fetcher._fetch_with_ai_tiers(
            scene=_make_scene_range(tipo="desarrollo", duration=8),
            scene_idx=0, total_scenes=3, is_video_priority=True,
            target_dur=8.0, ctx=None, ai_used=0, ai_max=5, ai_enabled=True,
        )
        assert asset is not None and asset["type"] == "image"
        fetcher._try_stock_video_tier.assert_called_once()
        fetcher._try_ai_image_chain.assert_called_once()

    def test_target_video_time_pct_warns_by_screen_time(self, caplog):
        """The target is measured by TIME and only logs a warning."""
        import logging

        from pipeline.media_fetcher import MediaFetcher

        f = MediaFetcher.__new__(MediaFetcher)
        f._media_strategy = {"target_video_time_pct": 80}
        scenes = [_make_scene_range(duration=10, asset_idx=i) for i in range(4)]
        results = [_make_image_result(path=f"/tmp/i{i}.jpg") for i in range(4)]

        with caplog.at_level(logging.WARNING):
            pct = f._report_video_time_target(scenes, results)
        assert pct == 0.0
        assert any("Video time target not met" in r.message for r in caplog.records)

    def test_target_video_time_pct_met_without_warning(self, caplog):
        import logging

        from pipeline.media_fetcher import MediaFetcher

        f = MediaFetcher.__new__(MediaFetcher)
        f._media_strategy = {"target_video_time_pct": 80}
        scenes = [_make_scene_range(duration=10, asset_idx=i) for i in range(4)]
        results = [_make_video_result(path=f"/tmp/v{i}.mp4") for i in range(4)]

        with caplog.at_level(logging.WARNING):
            pct = f._report_video_time_target(scenes, results)
        assert pct == 100.0
        assert not any("not met" in r.message for r in caplog.records)


