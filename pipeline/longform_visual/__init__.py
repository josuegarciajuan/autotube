"""P01.2 — explicit, reversible opt-in for the long-form visual boundary.

This package is the integration boundary requested by P01.2. It deliberately
does **not** implement semantic segmentation, LLM queries, global provider
ranking, new fallbacks or visual generation. It only provides:

* an opt-in configuration that is OFF by default and scoped to long-form,
* an immutable per-job snapshot of the visual-relevant configuration,
* a typed/validated/serialisable scene contract for later phases.

Nothing in this package is imported by the shorts pipeline.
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
    DEFAULT_TIME_TOLERANCE_SEC,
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
    SemanticSegmentationError,
    SentenceSpan,
    segment_narration,
    segment_narration_for_snapshot,
    split_sentences,
)

__all__ = [
    "DEFAULT_TIME_TOLERANCE_SEC",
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
    "SNAPSHOT_CHECKPOINT_KEY",
    "SNAPSHOT_SCHEMA_VERSION",
    "SegmentationResult",
    "SemanticSegmentationError",
    "SentenceSpan",
    "VisualContractError",
    "VisualSceneContract",
    "VisualSnapshot",
    "VisualSnapshotError",
    "build_visual_contract",
    "build_visual_contracts",
    "build_visual_snapshot",
    "resolve_job_visual_snapshot",
    "resolve_longform_visual_config",
    "segment_narration",
    "segment_narration_for_snapshot",
    "split_sentences",
]
