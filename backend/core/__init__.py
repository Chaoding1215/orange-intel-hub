"""Core cross-cutting backend kernels."""

from .context_loader import (
    EventContextLoader,
    EvidenceCitationRegistry,
    EvidenceRecord,
    infer_month_from_event_id,
    strip_snapshot_boilerplate,
)
from .task_runner import (
    TaskRunner,
    compute_task_fingerprint,
    evaluate_degraded_fallback,
    should_persist_cache,
)
from .taxonomy_registry import SourceChannelSpec, TaxonomyRegistry

__all__ = [
    "EventContextLoader",
    "EvidenceCitationRegistry",
    "EvidenceRecord",
    "SourceChannelSpec",
    "TaskRunner",
    "TaxonomyRegistry",
    "compute_task_fingerprint",
    "evaluate_degraded_fallback",
    "infer_month_from_event_id",
    "should_persist_cache",
    "strip_snapshot_boilerplate",
]
