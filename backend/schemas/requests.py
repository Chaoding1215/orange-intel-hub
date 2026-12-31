"""Shared Pydantic request/response schemas for Orange Intel Hub REST API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class BudgetEstimateRequest(BaseModel):
    task_type: str
    params: dict[str, Any] = Field(default_factory=dict)


class BudgetPolicyUpdateRequest(BaseModel):
    usd_to_eur_rate: float | None = None
    confirm_threshold_eur: float | None = None
    confirm_basis: str | None = None
    upper_bound_multiplier: float | None = None
    grounding_usd_per_1k_requests: float | None = None
    alert_webhook_url: str | None = None
    batch_policy: dict[str, Any] | None = None
    pricing_usd_per_1m: dict[str, Any] | None = None


class RefreshRequest(BaseModel):
    scope_type: str = ""  # watchlist | bu | sub_unit | filtered_subset
    bu: str = "ALL"
    sub_unit: str | None = None
    watchlist_id: str | None = None
    keyword: str | None = None
    custom_keywords: list[str] = Field(default_factory=list)
    extra_focus: str | None = None
    lookback_days: int | None = Field(default=None, ge=1, le=365)
    include_default_queries: bool = False
    dimensions: list[str] = Field(default_factory=list)
    source_name: str | None = None
    source_channel: str | None = None
    date_filter: str | None = None
    only_multi_source: bool = False
    only_pdf: bool = False
    event_ids: list[str] = Field(default_factory=list)
    matched_count: int = 0
    fast_mode: bool = False
    confirmed_over_limit: bool = False
    budget_confirmed: bool = False
    budget_confirm_token: str | None = None
    skip_rss: bool = False
    skip_search: bool = False


class CreateWatchlistRequest(BaseModel):
    title: str
    primary_bu: str = "GROUP"
    keywords: list[str] = Field(default_factory=list)
    linked_event_id: str | None = None
    linked_event_ids: list[str] = Field(default_factory=list)
    auto_cluster: bool = True


class WatchlistClusterPreviewRequest(BaseModel):
    anchor_event_id: str | None = None
    title: str = ""
    primary_bu: str = "GROUP"
    keywords: list[str] = Field(default_factory=list)
    max_matches: int = 15


class ExtendWatchlistRequest(BaseModel):
    days: int = 7


class ArchiveWatchlistRequest(BaseModel):
    confirmed: bool = True


class ManualArchiveEventRequest(BaseModel):
    confirmed: bool = True
    remove_linked_watchlists: bool = True


class BatchArchiveEventsRequest(BaseModel):
    event_ids: list[str] = Field(default_factory=list)


class AutoArchiveSweepRequest(BaseModel):
    auto_archive_days: int | None = None


class DimensionAnalyzeRequest(BaseModel):
    code: str = ""
    label: str
    description: str = ""
    keywords: list[str] = Field(default_factory=list)


class DimensionCreateRequest(BaseModel):
    code: str
    label: str
    description: str = ""
    keywords: list[str] = Field(default_factory=list)
    is_default_fallback: bool = False
    daily_search_enabled: bool = False
    daily_query_templates: list[str] = Field(default_factory=list)
    badge_token: str = ""


class DimensionReclassifyRequest(BaseModel):
    months: int = Field(default=3, ge=1, le=12)
    dimension_codes: list[str] = Field(default_factory=list)
    similarity_threshold: float = Field(default=0.56, ge=0.0, le=1.0)
    batch_size: int = Field(default=15, ge=1, le=30)
    dry_run: bool = False
    budget_confirmed: bool = False
    budget_confirm_token: str | None = None


class DimensionRewriteSuggestionSchema(BaseModel):
    suggested_label: str
    suggested_description: str
    suggested_keywords: list[str] = Field(default_factory=list)
    rationale: str


class PrivateConflictItemSchema(BaseModel):
    aspect: str
    local_claim: str
    web_evidence: str
    web_source_index: int = 0


class PrivateInspectLLMSchema(BaseModel):
    verdict: str = "VERIFIED_OR_EXCLUSIVE"  # CONFLICT | VERIFIED_OR_EXCLUSIVE
    normalized_title: str
    primary_bu: str = "GROUP"
    dimensions: list[str] = Field(default_factory=list)
    importance: int = 3
    summary_points: list[str] = Field(default_factory=list)
    evidence_quote: str = ""
    verification_note: str = ""
    conflicts: list[PrivateConflictItemSchema] = Field(default_factory=list)


class PrivateCommitItem(BaseModel):
    decision: str = "approve"  # approve | unverified | discard
    title: str
    content: str = ""
    summary_points: list[str] = Field(default_factory=list)
    primary_bu: str = "GROUP"
    related_bus: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    importance: int = 3
    published_date: str | None = None
    source_name: str = "本地私有信源"
    evidence_quote: str = ""
    conflict_note: str = ""
    reference_urls: list[str] = Field(default_factory=list)


class PrivateCommitRequest(BaseModel):
    items: list[PrivateCommitItem] = Field(default_factory=list)


class ArchiveQueryRequest(BaseModel):
    bu: str | None = None
    include_related_bu: bool = False
    dimension: str | None = None
    source_channel: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    keyword: str | None = None
    semantic_query: str | None = None
    min_importance: int | None = None
    watchlist_id: str | None = None
    sort_by: str | None = "date_desc"
    limit: int = 100


class ExportBriefRequest(BaseModel):
    event_ids: list[str] = Field(default_factory=list)
    brief_title: str | None = None
    use_llm: bool = True


class ClusterRunRequest(BaseModel):
    months: int = Field(default=3, ge=1, le=12)
    use_llm_insights: bool = True
    force_refresh: bool = False
    dimension_lens_alpha: float = Field(default=0.0, ge=0.0, le=0.25)
    budget_confirmed: bool = False
    budget_confirm_token: str | None = None


class DrilldownEntitiesRequest(BaseModel):
    source_id: str | None = None
    topic_override: str | None = None
    max_entities: int = Field(default=4, ge=1, le=6)


class DrilldownRunRequest(BaseModel):
    source_id: str | None = None
    focus_entities: list[str] = Field(default_factory=list)
    topic_override: str | None = None
    lookback_days: int = Field(default=365, ge=30, le=730)
    max_entities: int = Field(default=3, ge=1, le=5)
    enable_web_trace: bool = True
    force_refresh: bool = False
