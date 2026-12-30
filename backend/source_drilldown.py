"""Backward-compatible thin re-export shim for Source Drill-Down service.

Implementation migrated to `backend/services/source_drilldown/` in Phase 2.
"""

from __future__ import annotations

from backend.services.source_drilldown import (  # noqa: F401
    CONFLICT_NEGATIVE_MARKERS,
    DRILLDOWN_INDEX_REL,
    ENTITY_HISTORICAL_ALIASES,
    STOPWORDS,
    SUPPORTIVE_POSITIVE_MARKERS,
    ChangeDriverLLM,
    ConflictAnalysisLLM,
    ConflictPointLLM,
    ConsistencyAnalysisLLM,
    EntityEvolutionLLMOutput,
    EntityExtractionLLMOutput,
    ExtractedEntitySchema,
    MilestoneLLM,
    SourceDrilldownEngine,
    TimelineEntryLLM,
    _bind_citations,
    _detect_polarity,
    _expand_entity_aliases,
    _extract_topic_keywords,
    _parse_iso_date,
    _shorten_phrase,
    render_drilldown_markdown,
)
