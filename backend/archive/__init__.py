"""Archive subpackage: batch ingestion, month-pruned hybrid recall, dimension backfilling & clustering."""

from .batch_ingest import PendingIngestItem, ingest_events_batch
from .clustering import ClusterInsightSchema, TopicClusteringEngine
from .dimension_retagger import DimensionRetagger, RetagBatchResponse, RetagEventDecision
from .hybrid_recall import (
    HybridArchiveRecall,
    build_archive_where_clauses,
    matches_archive_filters,
    prune_archive_months,
    run_duckdb_relation_query,
)

__all__ = [
    "ClusterInsightSchema",
    "DimensionRetagger",
    "HybridArchiveRecall",
    "PendingIngestItem",
    "RetagBatchResponse",
    "RetagEventDecision",
    "TopicClusteringEngine",
    "build_archive_where_clauses",
    "ingest_events_batch",
    "matches_archive_filters",
    "prune_archive_months",
    "run_duckdb_relation_query",
]
