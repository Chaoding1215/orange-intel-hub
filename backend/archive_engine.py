"""Dual-track file archive engine Facade (backward-compatible entrypoint over backend.archive.*)."""

from __future__ import annotations

from backend.archive.dedup_consolidation import ArchiveConsolidationMixin
from backend.archive.feed_query import ArchiveFeedQueryMixin
from backend.archive.ingest import ArchiveIngestMixin
from backend.archive.io_helpers import ArchiveIOMixin
from backend.archive.lifecycle import ArchiveLifecycleMixin
from backend.archive.matching import (
    _GENERIC_ENTITY_NAMES,
    _clean_snapshot_markdown,
    _cosine_similarities,
    _extract_non_generic_entities,
    _extract_valid_date_str,
    _l2_normalize_vec,
    _recent_year_months,
    _tokenize_for_overlap,
    compute_content_overlap_score,
    compute_event_source_date_span,
    is_same_event_match,
)
from backend.config_utils import Settings, load_dimensions, load_settings, load_taxonomy
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.storage_backend import StorageBackend, get_shared_storage_backend


class ArchiveEngine(
    ArchiveLifecycleMixin,
    ArchiveFeedQueryMixin,
    ArchiveConsolidationMixin,
    ArchiveIngestMixin,
    ArchiveIOMixin,
):
    """Zero-database dual-track storage: JSONL + Parquet + YAML-Frontmatter Markdown + Snapshots (Local or Google Drive)."""

    def __init__(
        self,
        settings: Settings | None = None,
        storage: StorageBackend | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.storage = storage or get_shared_storage_backend(self.settings)
        self.taxonomy = load_taxonomy(self.settings)
        self.taxonomy_registry = TaxonomyRegistry(
            self.taxonomy,
            load_dimensions(self.settings, storage=self.storage),
        )
        self.terminology_map: dict[str, str] = self.taxonomy.get("terminology_map") or {}

        # Only create local directories when using local storage backend (zero local files in gdrive mode!)
        if self.storage.backend_name == "local":
            for d in (
                self.settings.archive_dir,
                self.settings.feed_dir,
                self.settings.snapshots_dir,
                self.settings.analytics_dir,
                self.settings.reports_dir,
            ):
                d.mkdir(parents=True, exist_ok=True)


__all__ = [
    "ArchiveEngine",
    "_GENERIC_ENTITY_NAMES",
    "_clean_snapshot_markdown",
    "_cosine_similarities",
    "_extract_non_generic_entities",
    "_extract_valid_date_str",
    "_l2_normalize_vec",
    "_recent_year_months",
    "_tokenize_for_overlap",
    "compute_content_overlap_score",
    "compute_event_source_date_span",
    "is_same_event_match",
]
