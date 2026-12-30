"""Thin backward-compatible re-export shim for `backend.event_analysis`."""

from backend.core.context_loader import strip_snapshot_boilerplate as _strip_snapshot_boilerplate
from backend.services.event_analysis import (
    ANALYSIS_BUNDLE_REL,
    ANALYSIS_CACHE_DIR_REL,
    ANALYSIS_SCHEMA_VERSION,
    DEFAULT_DETAIL_GRAPH_MIN_SOURCES,
    _compute_fingerprint,
    _extract_cached_payload,
    _load_source_documents,
    build_event_analysis,
    clear_analysis_mem_cache,
    get_detail_graph_min_sources,
    load_analysis_bundle_30d,
    pregenerate_event_analyses,
    rebuild_analysis_bundle_30d,
)

__all__ = [
    "ANALYSIS_BUNDLE_REL",
    "ANALYSIS_CACHE_DIR_REL",
    "ANALYSIS_SCHEMA_VERSION",
    "DEFAULT_DETAIL_GRAPH_MIN_SOURCES",
    "_compute_fingerprint",
    "_extract_cached_payload",
    "_load_source_documents",
    "_strip_snapshot_boilerplate",
    "build_event_analysis",
    "clear_analysis_mem_cache",
    "get_detail_graph_min_sources",
    "load_analysis_bundle_30d",
    "pregenerate_event_analyses",
    "rebuild_analysis_bundle_30d",
]
