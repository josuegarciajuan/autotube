"""Long-form visual boundary (P01.2), semantic segmenter (P02.1) and scene
integration (P02.2).

The package is OFF by default and scoped to long-form:

* an explicit, reversible opt-in and immutable per-job snapshot (P01.2),
* a typed/validated/serialisable scene contract,
* a WordBoundary-driven semantic fragmenter (P02.1),
* conversion of fragments to the existing long-form scene-range contract and
  opt-in wiring helpers (P02.2).

Nothing in this package is imported by the shorts pipeline.  Provider ranking,
LLM queries and visual generation are out of scope.
"""

from .config import (
    JOB_IDS_ENV,
    JOB_ID_ENV,
    LONGFORM_VISUAL_CONFIG_KEY,
    OPTIN_ENV,
    LongformVisualConfig,
    resolve_longform_visual_config,
)
from .contract import (
    ALLOWED_DURATION_EXCEPTION_REASONS,
    DEFAULT_TIME_TOLERANCE_SEC,
    DURATION_EXCEPTION_BLOCK_BOUNDARY,
    DURATION_EXCEPTION_DOMINANT_SENTENCE,
    DURATION_EXCEPTION_NARRATIVE_CLOSURE,
    SEMANTIC_DURATION_FLOOR_SEC,
    VisualContractError,
    VisualSceneContract,
    build_visual_contract,
    build_visual_contracts,
)
from .snapshot import (
    SNAPSHOT_CHECKPOINT_KEY,
    SNAPSHOT_SCHEMA_VERSION,
    VisualSnapshot,
    VisualSnapshotError,
    build_visual_snapshot,
    resolve_job_visual_snapshot,
)
from .segmentation import (
    EXC_ABOVE_SOFT_MAX_LIMIT,
    EXC_BELOW_HARD_MIN_LIMIT,
    EXC_BLOCK_ALIGNMENT_FALLBACK,
    EXC_MISSING_WORD_BOUNDARIES,
    EXC_PARTIAL_WORD_BOUNDARIES,
    EXC_SENTENCE_TIMING_INTERPOLATED,
    EXC_SHORT_SENTENCES_GROUPED,
    EXC_TEMPORAL_FALLBACK_PROPORTIONAL,
    EXC_WORD_BOUNDARY_REPAIRED,
    EXC_ZERO_DURATION_SENTENCE_MERGED,
    NarrationWord,
    SegmentationResult,
    SemanticDurationFloorError,
    SemanticSegmentationError,
    SentenceSpan,
    segment_narration,
    segment_narration_for_snapshot,
    split_sentences,
)
from .integration import (
    SEMANTIC_SCENE_KEY,
    build_semantic_scene_ranges,
    is_semantic_scene,
    resolve_scene_tolerance,
    snapshot_visual_config,
    try_build_semantic_scene_ranges,
    validate_semantic_scene_ranges,
)

__all__ = [
    "ALLOWED_DURATION_EXCEPTION_REASONS",
    "DEFAULT_TIME_TOLERANCE_SEC",
    "DURATION_EXCEPTION_BLOCK_BOUNDARY",
    "DURATION_EXCEPTION_DOMINANT_SENTENCE",
    "DURATION_EXCEPTION_NARRATIVE_CLOSURE",
    "EXC_ABOVE_SOFT_MAX_LIMIT",
    "EXC_BELOW_HARD_MIN_LIMIT",
    "EXC_BLOCK_ALIGNMENT_FALLBACK",
    "EXC_MISSING_WORD_BOUNDARIES",
    "EXC_PARTIAL_WORD_BOUNDARIES",
    "EXC_SENTENCE_TIMING_INTERPOLATED",
    "EXC_SHORT_SENTENCES_GROUPED",
    "EXC_TEMPORAL_FALLBACK_PROPORTIONAL",
    "EXC_WORD_BOUNDARY_REPAIRED",
    "EXC_ZERO_DURATION_SENTENCE_MERGED",
    "JOB_IDS_ENV",
    "JOB_ID_ENV",
    "LONGFORM_VISUAL_CONFIG_KEY",
    "LongformVisualConfig",
    "NarrationWord",
    "OPTIN_ENV",
    "SEMANTIC_SCENE_KEY",
    "SNAPSHOT_CHECKPOINT_KEY",
    "SNAPSHOT_SCHEMA_VERSION",
    "SEMANTIC_DURATION_FLOOR_SEC",
    "SegmentationResult",
    "SemanticDurationFloorError",
    "SemanticSegmentationError",
    "SentenceSpan",
    "VisualContractError",
    "VisualSceneContract",
    "VisualSnapshot",
    "VisualSnapshotError",
    "build_visual_contract",
    "build_visual_contracts",
    "build_visual_snapshot",
    "build_semantic_scene_ranges",
    "is_semantic_scene",
    "resolve_job_visual_snapshot",
    "resolve_longform_visual_config",
    "resolve_scene_tolerance",
    "segment_narration",
    "segment_narration_for_snapshot",
    "snapshot_visual_config",
    "split_sentences",
    "try_build_semantic_scene_ranges",
    "validate_semantic_scene_ranges",
]
