"""Thin backward-compatible re-export package for `backend.collector`."""

from .pipeline import IntelCollector, main
from .quality_gate import _is_low_value_page, evaluate_source_quality
from .recall import (
    RecallPipeline,
    _extract_header_date_from_text,
    _has_orange_identity_signal,
    _is_orange_keyword_hit,
    _normalize_plausible_date,
    extract_html_publication_metadata,
    extract_url_published_date,
    fetch_article_document,
    fetch_article_text,
    infer_source_channel,
)
from .watchlist_fsm import (
    archive_watchlist_item,
    compute_lookback_hours,
    enrich_watchlist_item,
    extend_watchlist_item,
    reactivate_watchlist_item,
    unfollow_watchlist_item,
    update_daily_refresh_batches,
    update_watchlist_after_check,
)

__all__ = [
    "IntelCollector", "RecallPipeline", "main",
    "_is_low_value_page", "evaluate_source_quality",
    "_extract_header_date_from_text", "_has_orange_identity_signal",
    "_is_orange_keyword_hit", "_normalize_plausible_date",
    "extract_html_publication_metadata", "extract_url_published_date",
    "fetch_article_document", "fetch_article_text", "infer_source_channel",
    "archive_watchlist_item", "compute_lookback_hours", "enrich_watchlist_item",
    "extend_watchlist_item", "reactivate_watchlist_item", "unfollow_watchlist_item",
    "update_daily_refresh_batches", "update_watchlist_after_check",
]
