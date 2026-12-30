"""FastAPI application serving the Orange Group Intelligence Hub dashboard and REST API."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import numpy as np
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from backend.archive_engine import ArchiveEngine, VALID_BUS, _cosine_similarities, compute_event_source_date_span
from backend.budget_manager import BudgetConfirmationRequiredError, BudgetManager
from backend.collector import (
    IntelCollector,
    archive_watchlist_item,
    enrich_watchlist_item,
    extend_watchlist_item,
    reactivate_watchlist_item,
    unfollow_watchlist_item,
)
from backend.config_utils import (
    Settings,
    load_dimensions,
    load_settings,
    load_taxonomy,
    load_watchlist,
    normalize_terminology,
    save_dimensions,
    save_watchlist,
    short_hash,
    slugify,
    today_utc,
    utc_now_iso,
)
from backend.core.security import (
    OutboundURLBlockedError,
    PayloadTooLargeError,
    parse_cors_origins,
    read_upload_with_limit,
    verify_basic_auth_csrf,
)
from backend.llm_search_client import LLMSearchClient
from backend.pdf_extractor import extract_pdf_bytes
from backend.retrieval_cluster import RetrievalClusterEngine
from backend.source_drilldown import SourceDrilldownEngine
from backend.storage.base import StorageReadError, StorageWriteLockError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request / Response Schemas
# ---------------------------------------------------------------------------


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
    months: int = 3
    use_llm_insights: bool = True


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


# ---------------------------------------------------------------------------
# Private Source Text / File Splitting Helper
# ---------------------------------------------------------------------------


def _split_private_source_entries(
    raw_text: str,
    *,
    filename: str = "",
    default_source_label: str = "本地私有信源",
    default_bu: str = "GROUP",
) -> list[dict[str, Any]]:
    """Split uploaded .json / .md / .txt or pasted text into discrete inspectable entries."""
    cleaned = raw_text.strip()
    if not cleaned:
        return []

    lower_fn = (filename or "").lower()
    if lower_fn.endswith(".json") or cleaned.startswith(("[", "{")):
        try:
            parsed = json.loads(cleaned)
            raw_list = parsed if isinstance(parsed, list) else (parsed.get("items") or parsed.get("events") or [parsed])
            entries: list[dict[str, Any]] = []
            for idx, obj in enumerate(raw_list):
                if isinstance(obj, str) and obj.strip():
                    entries.append(
                        {
                            "item_index": idx,
                            "title": obj.strip().splitlines()[0][:80],
                            "content": obj.strip(),
                            "published_date": today_utc().isoformat(),
                            "primary_bu": default_bu,
                            "source_name": default_source_label,
                        }
                    )
                elif isinstance(obj, dict):
                    content = str(obj.get("content") or obj.get("text") or obj.get("summary") or "").strip()
                    title = str(obj.get("title") or (content.splitlines()[0][:80] if content else f"条目 {idx + 1}")).strip()
                    if not content:
                        content = title
                    entries.append(
                        {
                            "item_index": idx,
                            "title": title,
                            "content": content,
                            "published_date": str(obj.get("published_date") or obj.get("date") or today_utc().isoformat()),
                            "primary_bu": str(obj.get("primary_bu") or default_bu).upper(),
                            "source_name": str(obj.get("source_name") or default_source_label),
                        }
                    )
            if entries:
                return entries
        except json.JSONDecodeError:
            pass

    # Markdown / plain text splitting: headings (## / ###), horizontal rules (---), or double newlines
    blocks: list[str] = []
    if re.search(r"(?m)^#{1,3}\s+", cleaned):
        parts = re.split(r"(?m)(?=^#{1,3}\s+)", cleaned)
        blocks = [p.strip() for p in parts if p.strip()]
    elif re.search(r"(?m)^-{3,}\s*$", cleaned):
        parts = re.split(r"(?m)^-{3,}\s*$", cleaned)
        blocks = [p.strip() for p in parts if p.strip()]
    else:
        parts = re.split(r"\n\s*\n+", cleaned)
        blocks = [p.strip() for p in parts if len(p.strip()) >= 12]

    if not blocks:
        blocks = [cleaned]

    entries = []
    for idx, blk in enumerate(blocks[:30]):
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        first_line = re.sub(r"^#{1,6}\s*|^\d+[\.\)]\s*|^[-*•]\s*", "", lines[0]).strip()
        title = first_line[:90] or f"私有情报条目 #{idx + 1}"
        entries.append(
            {
                "item_index": idx,
                "title": title,
                "content": blk,
                "published_date": today_utc().isoformat(),
                "primary_bu": default_bu,
                "source_name": default_source_label,
            }
        )
    return entries


def _tokenize_keywords(text: str) -> set[str]:
    tokens = re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{2,}", text.lower())
    return set(tokens)


_GENERIC_CLUSTER_TERMS = {
    "orange",
    "orange group",
    "orange france",
    "orange business",
    "group",
    "telecom",
    "telecommunications",
    "mobile",
    "network",
    "france",
    "europe",
    "africa",
    "2025",
    "2026",
    "2027",
    "2028",
    "2029",
    "2030",
    "news",
    "press",
    "release",
    "announces",
    "announced",
    "launches",
    "launch",
    "report",
    "集团",
    "发布",
    "宣布",
    "合作",
    "公司",
    "业务",
    "发展",
    "市场",
    "网络",
}


def _extract_event_specific_entities(ev: dict[str, Any]) -> list[str]:
    ents = ev.get("entities") or {}
    out: list[str] = []
    for k in ("executives", "vendors_partners", "regulators", "competitors"):
        for val in ents.get(k) or []:
            s = str(val or "").strip()
            if s and s.lower() not in _GENERIC_CLUSTER_TERMS and len(s) >= 2:
                out.append(s)
    return list(dict.fromkeys(out))


def _discover_watchlist_cluster(
    *,
    active_events: list[dict[str, Any]],
    active_embs: np.ndarray,
    llm: LLMSearchClient,
    anchor_event_id: str | None = None,
    title: str = "",
    primary_bu: str = "GROUP",
    keywords: list[str] | None = None,
    max_matches: int = 15,
) -> dict[str, Any]:
    """Lightweight 1-to-N clustering over active 30-day events using embeddings + entity/keyword signals."""
    anchor_idx: int | None = None
    anchor_ev: dict[str, Any] | None = None
    if anchor_event_id:
        for i, ev in enumerate(active_events):
            if ev.get("event_id") == anchor_event_id:
                anchor_idx = i
                anchor_ev = ev
                break

    eff_title = (title or (anchor_ev.get("title") if anchor_ev else "") or "").strip()
    eff_bu = (primary_bu or (anchor_ev.get("primary_bu") if anchor_ev else "GROUP") or "GROUP").upper()
    if eff_bu not in VALID_BUS:
        eff_bu = "GROUP"

    user_kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    anchor_entities = _extract_event_specific_entities(anchor_ev) if anchor_ev else []
    specific_kws = [k for k in user_kws if k.lower() not in _GENERIC_CLUSTER_TERMS and len(k) >= 2]
    query_tokens = {
        t
        for t in _tokenize_keywords(f"{eff_title} {' '.join(specific_kws)} {' '.join(anchor_entities)}")
        if t not in _GENERIC_CLUSTER_TERMS and len(t) >= 2
    }

    # 1. Obtain query vector: zero-latency lookup from active_embs for anchor event, else embed text
    query_vec: np.ndarray | None = None
    embedding_used = False
    has_aligned_embs = active_embs.size > 0 and active_embs.ndim == 2 and active_embs.shape[0] == len(active_events)

    if has_aligned_embs:
        if anchor_idx is not None:
            vec = active_embs[anchor_idx]
            if float(np.linalg.norm(vec)) > 1e-12:
                query_vec = vec
                embedding_used = True
        elif eff_title or user_kws:
            try:
                q_text = f"{eff_title}。{' '.join(user_kws[:6])}"
                vec = llm.embed_text(q_text)
                if vec.size == active_embs.shape[1] and float(np.linalg.norm(vec)) > 1e-12:
                    query_vec = vec
                    embedding_used = True
            except Exception as exc:
                logger.warning("Watchlist cluster preview embedding fallback: %s", exc)

    sims_arr: np.ndarray | None = None
    semantic_threshold = 0.76
    if embedding_used and query_vec is not None and has_aligned_embs:
        sims_arr = _cosine_similarities(query_vec, active_embs)
        other_sims = [float(sims_arr[i]) for i in range(len(active_events)) if i != anchor_idx]
        if len(other_sims) >= 5:
            bg_median = float(np.median(other_sims))
            # Self-calibrate threshold for high-baseline embeddings (e.g. gemini-embedding-001 ~0.64) vs sparse stub (~0.15)
            semantic_threshold = max(0.72, min(0.84, bg_median + 0.135))
        else:
            semantic_threshold = 0.72

    matched: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for idx, ev in enumerate(active_events):
        eid = ev.get("event_id", "")
        is_anchor = anchor_idx is not None and idx == anchor_idx
        cos_sim = float(sims_arr[idx]) if sims_arr is not None else 0.0

        ev_entities = _extract_event_specific_entities(ev)
        ev_ent_lower = {e.lower(): e for e in ev_entities}
        shared_entities = [e for e in anchor_entities if e.lower() in ev_ent_lower]

        ev_hay = (
            f"{ev.get('title', '')} {ev.get('title_original', '')} {ev.get('summary', '')} "
            f"{' '.join(ev.get('summary_points') or [])} {' '.join(ev_entities)}"
        ).lower()
        kw_hits = [k for k in specific_kws if k.lower() in ev_hay]

        ev_tokens = {
            t
            for t in _tokenize_keywords(f"{ev.get('title', '')} {ev.get('title_original', '')} {' '.join(ev_entities)}")
            if t not in _GENERIC_CLUSTER_TERMS and len(t) >= 2
        }
        shared_tokens = query_tokens & ev_tokens
        token_jaccard = (len(shared_tokens) / max(1, len(query_tokens | ev_tokens))) if query_tokens else 0.0
        same_bu = ev.get("primary_bu") == eff_bu or eff_bu in (ev.get("related_bus") or [])

        reasons: list[str] = []
        if is_anchor:
            reasons.append("主锚点事件")
        if embedding_used and cos_sim >= semantic_threshold:
            reasons.append(f"语义高度相关 ({round(cos_sim * 100)}%)")
        elif embedding_used and cos_sim >= semantic_threshold - 0.06:
            reasons.append(f"语义相近 ({round(cos_sim * 100)}%)")
        if shared_entities:
            reasons.append(f"共现关键实体: {', '.join(shared_entities[:2])}")
        if kw_hits:
            reasons.append(f"命中关键词: {', '.join(kw_hits[:2])}")

        # Composite score for ranking
        composite = (
            1.0
            if is_anchor
            else (
                (0.70 * cos_sim if embedding_used else 0.0)
                + min(0.22, len(shared_entities) * 0.11)
                + min(0.25, len(kw_hits) * 0.12)
                + min(0.18, token_jaccard * 0.45)
                + (0.03 if same_bu else 0.0)
            )
        )

        # Decision: strong 1-to-N cluster member vs optional candidate
        is_strong = False
        is_candidate = False
        if is_anchor:
            is_strong = True
        elif embedding_used:
            if cos_sim >= semantic_threshold:
                is_strong = True
            elif cos_sim >= semantic_threshold - 0.05 and (
                len(shared_entities) >= 1 or len(kw_hits) >= 1 or (same_bu and len(shared_tokens) >= 2)
            ):
                is_strong = True
            elif len(kw_hits) >= 2 and (same_bu or cos_sim >= semantic_threshold - 0.10):
                is_strong = True
            elif cos_sim >= semantic_threshold - 0.085 or (len(shared_entities) >= 1 and same_bu):
                is_candidate = True
        else:
            if len(kw_hits) >= 2 or (len(kw_hits) >= 1 and len(shared_entities) >= 1) or token_jaccard >= 0.30:
                is_strong = True
            elif len(kw_hits) >= 1 or (len(shared_entities) >= 1 and same_bu) or token_jaccard >= 0.18:
                is_candidate = True

        if not (is_strong or is_candidate):
            continue

        ev_sources = [
            str(s.get("source_name") or ev.get("source_name") or "").strip()
            for s in (ev.get("sources") or [{"source_name": ev.get("source_name", "")}])
            if str(s.get("source_name") or ev.get("source_name") or "").strip()
        ]
        item_payload = {
            "event_id": eid,
            "title": ev.get("title", ""),
            "published_date": ev.get("published_date", ""),
            "primary_bu": ev.get("primary_bu", "GROUP"),
            "importance": int(ev.get("importance", 3)),
            "source_name": ev.get("source_name", ""),
            "sources": list(dict.fromkeys(ev_sources)),
            "sources_count": len(ev.get("sources") or []) or 1,
            "is_anchor": is_anchor,
            "selected": is_strong,
            "similarity": round(cos_sim, 4),
            "similarity_pct": 100 if is_anchor else round(max(0.0, min(1.0, cos_sim if embedding_used else composite)) * 100),
            "score": round(composite, 4),
            "match_reasons": reasons or ["主题关联"],
        }
        if is_strong:
            matched.append(item_payload)
        else:
            candidates.append(item_payload)

    matched.sort(key=lambda x: (not x["is_anchor"], -x["score"], -x["importance"]))
    matched = matched[: max(1, max_matches)]
    candidates.sort(key=lambda x: (-x["score"], -x["importance"]))
    candidates = candidates[:5]

    # Aggregate 1-to-N cluster keywords & stats across matched events
    matched_id_set = {m["event_id"] for m in matched}
    matched_events_full = [ev for ev in active_events if ev.get("event_id") in matched_id_set]

    kw_counts: dict[str, int] = {}
    for kw in specific_kws:
        kw_counts[kw] = kw_counts.get(kw, 0) + 3
    for ev in matched_events_full:
        for ent in _extract_event_specific_entities(ev):
            kw_counts[ent] = kw_counts.get(ent, 0) + 2

    suggested_keywords = [k for k, _ in sorted(kw_counts.items(), key=lambda x: (-x[1], len(x[0])))]
    if anchor_ev:
        orig_t = (anchor_ev.get("title_original") or "").strip()
        if orig_t and len(orig_t) <= 72 and orig_t not in suggested_keywords:
            suggested_keywords.insert(0, orig_t)
    suggested_keywords = list(dict.fromkeys(suggested_keywords))[:6]
    if not suggested_keywords and eff_title:
        suggested_keywords = [eff_title[:48]]

    # Build topic stats
    all_sources: list[str] = []
    bus_seen: list[str] = []
    dates_seen: list[str] = []
    for m in matched:
        all_sources.extend(m["sources"])
        if m["primary_bu"] not in bus_seen:
            bus_seen.append(m["primary_bu"])
        if m["published_date"]:
            dates_seen.append(m["published_date"])

    unique_sources = list(dict.fromkeys(all_sources))
    dates_sorted = sorted(set(dates_seen))

    return {
        "anchor_event_id": anchor_event_id,
        "suggested_title": eff_title,
        "suggested_bu": eff_bu,
        "suggested_keywords": suggested_keywords,
        "embedding_used": embedding_used,
        "semantic_threshold": round(semantic_threshold, 3),
        "matched_events": matched,
        "candidate_events": candidates,
        "cluster_stats": {
            "matched_count": len(matched),
            "candidate_count": len(candidates),
            "unique_sources_count": len(unique_sources),
            "top_sources": unique_sources[:8],
            "bus": bus_seen or [eff_bu],
            "date_range": [dates_sorted[0], dates_sorted[-1]] if len(dates_sorted) >= 2 else dates_sorted,
        },
    }


# ---------------------------------------------------------------------------
# FastAPI App Factory
# ---------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None,
    llm_client: Any = None,
) -> FastAPI:
    cfg = settings or load_settings()
    llm = llm_client or LLMSearchClient(cfg)
    archive = ArchiveEngine(cfg)
    collector = IntelCollector(cfg, archive=archive, llm_client=llm)
    cluster_engine = RetrievalClusterEngine(cfg, archive=archive, llm_client=llm)
    drilldown_engine = SourceDrilldownEngine(cfg, archive=archive, llm=llm)
    budget_manager = BudgetManager(cfg, storage=archive.storage, archive=archive, llm_client=llm, collector=collector)

    app = FastAPI(
        title="Orange Group Global Intelligence Hub",
        version="1.0.0",
        description="Local zero-database intelligence hub for Orange Group (Trust the Future 2026-2028).",
    )
    app.state.budget_manager = budget_manager
    cors_origins, cors_allow_credentials = parse_cors_origins(cfg.cors_allowed_origins)
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=cors_allow_credentials,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-OIH-Client", "X-Budget-Confirmed", "X-Budget-Confirm-Token"],
        )

    # Optional HTTP Basic Auth + CSRF middleware for public Cloud Run Service deployment
    if cfg.dashboard_auth_user and cfg.dashboard_auth_pass:

        @app.middleware("http")
        async def basic_auth_middleware(request: Request, call_next: Any) -> Response:
            if request.url.path in ("/health", "/healthz", "/readyz"):
                return await call_next(request)
            auth_header = request.headers.get("Authorization") or ""
            authenticated = False
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                    user, _, pwd = decoded.partition(":")
                    if secrets.compare_digest(user, cfg.dashboard_auth_user) and secrets.compare_digest(
                        pwd, cfg.dashboard_auth_pass
                    ):
                        authenticated = True
                except Exception:
                    authenticated = False
            if not authenticated:
                return Response(
                    content="Authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Orange Intel Hub"'},
                )
            csrf_ok, csrf_reason = verify_basic_auth_csrf(
                method=request.method,
                headers=request.headers,
                request_host=request.headers.get("host") or (request.url.netloc if request.url else ""),
            )
            if not csrf_ok:
                return JSONResponse(status_code=403, content={"detail": csrf_reason})
            return await call_next(request)

    @app.exception_handler(StorageWriteLockError)
    async def handle_write_lock_error(_request: Request, exc: StorageWriteLockError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": {"message": str(exc), "holder": exc.holder, "domain": exc.domain}},
        )

    @app.exception_handler(StorageReadError)
    async def handle_storage_read_error(_request: Request, exc: StorageReadError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": {"code": "STORAGE_READ_ERROR", "message": str(exc), "path": exc.rel_path}},
        )

    @app.exception_handler(PayloadTooLargeError)
    async def handle_payload_too_large(_request: Request, exc: PayloadTooLargeError) -> JSONResponse:
        return JSONResponse(
            status_code=413,
            content={"detail": str(exc)},
        )

    @app.exception_handler(OutboundURLBlockedError)
    async def handle_outbound_url_blocked(_request: Request, exc: OutboundURLBlockedError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc)},
        )

    @app.exception_handler(BudgetConfirmationRequiredError)
    async def handle_budget_confirm_error(_request: Request, exc: BudgetConfirmationRequiredError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "code": "BUDGET_CONFIRMATION_REQUIRED",
                    "message": exc.message,
                    "estimate": exc.estimate,
                }
            },
        )

    def _extract_budget_confirm(request: Request | None, payload: Any | None = None) -> tuple[bool, str | None]:
        confirmed = False
        token: str | None = None
        if payload is not None:
            if bool(getattr(payload, "budget_confirmed", False)):
                confirmed = True
            t = getattr(payload, "budget_confirm_token", None)
            if t:
                token = str(t).strip()
        if request is not None:
            hdr_c = (request.headers.get("X-Budget-Confirmed") or "").strip().lower()
            if hdr_c in ("1", "true", "yes"):
                confirmed = True
            hdr_t = (request.headers.get("X-Budget-Confirm-Token") or "").strip()
            if hdr_t and not token:
                token = hdr_t
            q_c = (request.query_params.get("budget_confirmed") or "").strip().lower()
            if q_c in ("1", "true", "yes"):
                confirmed = True
            q_t = (request.query_params.get("budget_confirm_token") or "").strip()
            if q_t and not token:
                token = q_t
        return confirmed, token

    # -----------------------------------------------------------------------
    # 0. LLM Budget Management & Cost Telemetry API
    # -----------------------------------------------------------------------

    @app.post("/api/budget/estimate")
    def estimate_llm_budget(req: BudgetEstimateRequest) -> dict[str, Any]:
        return budget_manager.estimate_task(req.task_type, req.params, include_budget_context=True)

    @app.get("/api/budget/summary")
    def get_llm_budget_summary(recent_limit: int = 25) -> dict[str, Any]:
        return budget_manager.get_summary(include_recent=True, recent_limit=max(1, min(100, int(recent_limit))))

    @app.get("/api/budget/ledger")
    def get_llm_budget_ledger(
        month: str | None = None,
        limit: int = 60,
        task_type: str | None = None,
        trigger_source: str | None = None,
    ) -> dict[str, Any]:
        return budget_manager.get_ledger(
            month=month,
            limit=limit,
            task_type=task_type,
            trigger_source=trigger_source,
        )

    @app.get("/api/budget/policy")
    def get_llm_budget_policy() -> dict[str, Any]:
        return budget_manager.load_policy(force_reload=True)

    @app.put("/api/budget/policy")
    def update_llm_budget_policy(req: BudgetPolicyUpdateRequest) -> dict[str, Any]:
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        updated = budget_manager.save_policy(patch)
        return {"status": "ok", "policy": updated}

    @app.get("/health")
    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": os.getenv("K_SERVICE", "local"),
            "revision": os.getenv("K_REVISION", "dev"),
            "storage": archive.storage.describe(),
            "models": {
                "fast": cfg.gemini_model_fast,
                "deep": cfg.gemini_model_deep,
            },
            "search_provider": getattr(llm, "search_provider_name", "unknown"),
            "serpapi_enabled": bool(getattr(llm, "has_serpapi_key", False)),
        }

    # Expose internals for testing/inspection
    app.state.settings = cfg
    app.state.llm = llm
    app.state.archive = archive
    app.state.collector = collector
    app.state.cluster_engine = cluster_engine

    # -----------------------------------------------------------------------
    # Root Frontend Entry
    # -----------------------------------------------------------------------

    def _serve_frontend_html(filename: str, fallback_title: str = "Orange Intel Hub") -> HTMLResponse:
        target = cfg.frontend_dir / filename
        if target.exists():
            return HTMLResponse(content=target.read_text(encoding="utf-8"))
        raise HTTPException(status_code=404, detail=f"Frontend page '{filename}' not found ({fallback_title})")

    @app.get("/", response_class=HTMLResponse)
    def serve_frontend() -> HTMLResponse:
        index_file = cfg.frontend_dir / "index.html"
        if index_file.exists():
            return HTMLResponse(content=index_file.read_text(encoding="utf-8"))
        return HTMLResponse(
            content=(
                "<!doctype html><html><head><meta charset='utf-8'><title>Orange Intel Hub</title></head>"
                "<body style='font-family:system-ui;padding:40px;max-width:720px;margin:auto'>"
                "<h1>Orange Group 全球新闻情报看板后端已就绪</h1>"
                "<p>REST API 已运行于 <code>/api/dashboard</code>，文档见 <a href='/docs'>/docs</a>。</p>"
                "<p>请生成 <code>frontend/index.html</code> 后刷新页面。</p>"
                "</body></html>"
            )
        )

    @app.get("/analysis", response_class=HTMLResponse)
    @app.get("/analysis.html", response_class=HTMLResponse)
    def serve_analysis_page() -> HTMLResponse:
        return _serve_frontend_html("analysis.html", "展开研判")

    @app.get("/drilldown", response_class=HTMLResponse)
    @app.get("/drilldown.html", response_class=HTMLResponse)
    def serve_drilldown_page() -> HTMLResponse:
        return _serve_frontend_html("drilldown.html", "定向钻取")

    @app.get("/audit", response_class=HTMLResponse)
    @app.get("/audit.html", response_class=HTMLResponse)
    def serve_audit_page() -> HTMLResponse:
        return _serve_frontend_html("audit.html", "信源审计")

    @app.get("/brief", response_class=HTMLResponse)
    @app.get("/brief.html", response_class=HTMLResponse)
    def serve_brief_page() -> HTMLResponse:
        return _serve_frontend_html("brief.html", "导出已选简报")

    @app.get("/private", response_class=HTMLResponse)
    @app.get("/private.html", response_class=HTMLResponse)
    def serve_private_page() -> HTMLResponse:
        return _serve_frontend_html("private.html", "上传私有信源")

    @app.get("/assets/{filename}")
    def serve_frontend_asset(filename: str) -> Response:
        allowed_assets = {
            "common.css": "text/css; charset=utf-8",
            "common.js": "application/javascript; charset=utf-8",
        }
        media_type = allowed_assets.get(filename)
        if not media_type:
            raise HTTPException(status_code=404, detail="Asset not found")
        asset_path = cfg.frontend_dir / filename
        if not asset_path.exists():
            raise HTTPException(status_code=404, detail="Asset not found")
        return Response(
            content=asset_path.read_text(encoding="utf-8"),
            media_type=media_type,
            headers={"Cache-Control": "no-cache"},
        )

    # -----------------------------------------------------------------------
    # 1. Dashboard Snapshot
    # -----------------------------------------------------------------------

    @app.get("/api/dashboard")
    def get_dashboard(fresh: bool = False) -> dict[str, Any]:
        if fresh:
            archive.storage.invalidate_cache(clear_ids=False)
            from .event_analysis import clear_analysis_mem_cache

            clear_analysis_mem_cache()
        taxonomy = load_taxonomy(cfg)
        with ThreadPoolExecutor(max_workers=6) as pool:
            fut_feed = pool.submit(archive.load_active_feed, include_embeddings=False)
            fut_dims = pool.submit(load_dimensions, cfg)
            fut_state = pool.submit(archive.load_state)
            fut_wl = pool.submit(load_watchlist, cfg)
            fut_clusters = pool.submit(cluster_engine.load_latest_clusters)
            fut_sources = pool.submit(archive.load_sources_registry)

            active_feed, _ = fut_feed.result()
            dimensions = fut_dims.result()
            state = fut_state.result()
            raw_watchlist = fut_wl.result()
            clusters_summary = fut_clusters.result()
            sources_registry = fut_sources.result()

        active_events_list = active_feed.get("events") or []
        active_by_id = {ev.get("event_id"): ev for ev in active_events_list if ev.get("event_id")}
        enriched_watchlist = []
        for item in raw_watchlist:
            ew = enrich_watchlist_item(item, expire_days=cfg.watchlist_expire_days)
            wid = ew["id"]
            merged_ids = list(ew.get("linked_event_ids") or [])
            for ev in active_events_list:
                eid = ev.get("event_id")
                if eid and (ev.get("watchlist_id") == wid or wid in (ev.get("watchlist_ids") or [])):
                    if eid not in merged_ids:
                        merged_ids.append(eid)
            ew["linked_event_ids"] = merged_ids
            active_linked = [active_by_id[eid] for eid in merged_ids if eid in active_by_id]
            linked_src_names: set[str] = set()
            for ev in active_linked:
                for src in ev.get("sources") or [{"source_name": ev.get("source_name", "")}]:
                    sn = str(src.get("source_name") or ev.get("source_name") or "").strip()
                    if sn:
                        linked_src_names.add(sn)
            ew["active_linked_count"] = len(active_linked)
            ew["linked_sources_count"] = len(linked_src_names)
            enriched_watchlist.append(ew)
        storage_status = archive.storage.describe()

        front_watchlist = [w for w in enriched_watchlist if w["status"] in ("ACTIVE", "WATCHING")]
        expired_watchlist = [w for w in enriched_watchlist if w["status"] == "EXPIRED_PENDING_ARCHIVE"]
        archived_watchlist = [w for w in enriched_watchlist if w["status"] == "ARCHIVED"]

        auto_arc_plan = archive.compute_auto_archive_candidates(
            enriched_watchlist,
            active_events=active_events_list,
            auto_archive_days=cfg.auto_archive_days,
        )

        search_provider = getattr(llm, "search_provider_name", "gemini_grounding")

        # Ensure every active event carries earliest_source_date & latest_source_date even for pre-upgrade feeds
        for ev in active_events_list:
            earliest_d, latest_d = compute_event_source_date_span(ev)
            ev["earliest_source_date"] = earliest_d
            ev["latest_source_date"] = latest_d

        # Resolve daily-job refreshed batches (primary active batch + prior-day carryover batches)
        # & updated event IDs (for filtered-view pinning)
        server_today = today_utc().isoformat()
        daily_batches: list[dict[str, Any]] = []
        raw_batches = state.get("daily_refresh_batches")
        if isinstance(raw_batches, list):
            by_date: dict[str, dict[str, list[str]]] = {}
            for entry in raw_batches:
                if not isinstance(entry, dict):
                    continue
                d = str(entry.get("date") or "")[:10]
                ids = [
                    str(eid)
                    for eid in (entry.get("event_ids") or [])
                    if str(eid) in active_by_id
                ]
                ins_ids = [
                    str(eid)
                    for eid in (entry.get("inserted_event_ids") or [])
                    if str(eid) in active_by_id
                ]
                mrg_ids = [
                    str(eid)
                    for eid in (entry.get("merged_event_ids") or [])
                    if str(eid) in active_by_id
                ]
                if len(d) == 10 and ids:
                    cur = by_date.setdefault(d, {"event_ids": [], "inserted_event_ids": [], "merged_event_ids": []})
                    cur["event_ids"] = list(dict.fromkeys(cur["event_ids"] + ids))
                    cur["inserted_event_ids"] = list(dict.fromkeys(cur["inserted_event_ids"] + ins_ids))
                    cur["merged_event_ids"] = list(dict.fromkeys(cur["merged_event_ids"] + mrg_ids))
            for d in sorted(by_date.keys(), reverse=True):
                daily_batches.append(
                    {
                        "date": d,
                        "event_ids": by_date[d]["event_ids"],
                        "inserted_event_ids": by_date[d]["inserted_event_ids"],
                        "merged_event_ids": by_date[d]["merged_event_ids"],
                    }
                )
        elif "last_daily_refreshed_event_ids" in state:
            legacy_ids = list(
                dict.fromkeys(
                    str(eid)
                    for eid in (state.get("last_daily_refreshed_event_ids") or [])
                    if str(eid) in active_by_id
                )
            )
            legacy_ins = list(
                dict.fromkeys(
                    str(eid)
                    for eid in (state.get("last_daily_inserted_event_ids") or [])
                    if str(eid) in active_by_id
                )
            )
            legacy_mrg = list(
                dict.fromkeys(
                    str(eid)
                    for eid in (state.get("last_daily_merged_event_ids") or [])
                    if str(eid) in active_by_id
                )
            )
            legacy_date = str(
                state.get("last_daily_content_date")
                or state.get("last_daily_run_at")
                or state.get("last_run_at")
                or server_today
            )[:10]
            if legacy_ids:
                daily_batches.append(
                    {
                        "date": legacy_date or server_today,
                        "event_ids": legacy_ids,
                        "inserted_event_ids": legacy_ins,
                        "merged_event_ids": legacy_mrg,
                    }
                )
        else:
            # Graceful fallback before the next daily Job writes explicit IDs: use events from latest collection/update day
            dated_pairs: list[tuple[str, str]] = []
            for ev in active_events_list:
                eid = str(ev.get("event_id") or "")
                ts = str(ev.get("last_updated_at") or ev.get("collected_at") or "")
                if eid and len(ts) >= 10:
                    dated_pairs.append((ts, eid))
            if dated_pairs:
                latest_day = max(ts[:10] for ts, _ in dated_pairs)
                dated_pairs.sort(key=lambda x: x[0], reverse=True)
                fallback_ids = list(dict.fromkeys(eid for ts, eid in dated_pairs if ts[:10] == latest_day))
                if fallback_ids:
                    daily_batches.append(
                        {
                            "date": latest_day,
                            "event_ids": fallback_ids,
                            "inserted_event_ids": [],
                            "merged_event_ids": [],
                        }
                    )

        if daily_batches:
            daily_refreshed_ids = list(daily_batches[0]["event_ids"])
            daily_content_date = str(daily_batches[0]["date"])
            has_today_daily_refresh = daily_content_date == server_today
            daily_inserted_ids = list(daily_batches[0].get("inserted_event_ids") or [])
            daily_merged_ids = list(daily_batches[0].get("merged_event_ids") or [])
            # Backfill inserted vs merged classification for legacy batches lacking explicit split
            if not daily_inserted_ids and not daily_merged_ids and daily_refreshed_ids:
                for eid in daily_refreshed_ids:
                    ev = active_by_id.get(eid) or {}
                    pub_d = str(ev.get("published_date") or "")[:10]
                    is_merged_hint = (
                        str(ev.get("last_daily_source_merge_date") or "")[:10] == daily_content_date
                        or (len(ev.get("sources") or []) >= 2 and pub_d and pub_d < daily_content_date)
                    )
                    if is_merged_hint:
                        daily_merged_ids.append(eid)
                    else:
                        daily_inserted_ids.append(eid)
            # Ensure latest_source_date reflects today's merge date for merged events in today's batch
            if has_today_daily_refresh:
                for eid in daily_merged_ids:
                    ev = active_by_id.get(eid)
                    if ev is not None:
                        ev["daily_refreshed_merge"] = True
                        ev["last_daily_source_merge_date"] = daily_content_date
                        if str(ev.get("latest_source_date") or "") < daily_content_date:
                            ev["latest_source_date"] = daily_content_date

            primary_set = set(daily_refreshed_ids)
            carryover_daily_ids: list[str] = []
            carryover_daily_dates: dict[str, str] = {}
            for b in daily_batches[1:]:
                b_date = str(b.get("date") or "")[:10]
                for eid in (b.get("event_ids") or []):
                    if eid not in primary_set and eid not in carryover_daily_dates:
                        carryover_daily_ids.append(eid)
                        carryover_daily_dates[eid] = b_date
        else:
            daily_refreshed_ids = []
            daily_inserted_ids = []
            daily_merged_ids = []
            daily_content_date = ""
            has_today_daily_refresh = False
            carryover_daily_ids = []
            carryover_daily_dates = {}

        recent_refreshed_ids = [
            str(eid)
            for eid in (state.get("last_refreshed_event_ids") or [])
            if str(eid) in active_by_id
        ]
        # Also include events merged/added in last_added_sources if present
        for item in (state.get("last_added_sources") or []):
            eid = str((item or {}).get("event_id") or "")
            if eid and eid in active_by_id and eid not in recent_refreshed_ids:
                recent_refreshed_ids.append(eid)

        updated_event_ids = list(dict.fromkeys(recent_refreshed_ids + daily_refreshed_ids))

        return {
            "active_30d": active_feed,
            "dimensions": dimensions,
            "taxonomy": taxonomy,
            "watchlist": enriched_watchlist,
            "watchlist_groups": {
                "front_screen": front_watchlist,
                "expired_sink": expired_watchlist,
                "archived": archived_watchlist,
            },
            "state": state,
            "daily_refresh_meta": {
                "server_date": server_today,
                "last_daily_run_at": state.get("last_daily_run_at") or state.get("last_run_at"),
                "daily_content_date": daily_content_date,
                "has_today_daily_refresh": has_today_daily_refresh,
                "daily_refreshed_event_ids": daily_refreshed_ids,
                "daily_inserted_event_ids": daily_inserted_ids,
                "daily_merged_event_ids": daily_merged_ids,
                "carryover_daily_event_ids": carryover_daily_ids,
                "carryover_daily_dates": carryover_daily_dates,
                "updated_event_ids": updated_event_ids,
                "optimization_stats": state.get("last_daily_optimization_stats") or {},
                "page_size": 6,
            },
            "clusters_summary": clusters_summary,
            "sources_summary": {
                "total_sources": sources_registry.get("total_sources", 0),
                "multi_cited_sources_count": sources_registry.get("multi_cited_sources_count", 0),
                "pdf_sources_count": sources_registry.get("pdf_sources_count", 0),
                "top_sources": (sources_registry.get("sources") or [])[:15],
            },
            "auto_archive_status": {
                "threshold_days": auto_arc_plan["threshold_days"],
                "high_importance_threshold": auto_arc_plan["high_importance_threshold"],
                "high_importance_retention_days": auto_arc_plan["high_importance_retention_days"],
                "eligible_count": auto_arc_plan["eligible_count"],
                "protected_count": auto_arc_plan["protected_count"],
                "high_importance_protected_count": auto_arc_plan["high_importance_protected_count"],
                "protected_watchlist_ids": auto_arc_plan["protected_watchlist_ids"],
                "last_auto_archive_at": state.get("last_auto_archive_at"),
                "last_auto_archived_events_count": int(state.get("last_auto_archived_events_count", 0)),
                "last_auto_archived_watchlists_count": int(state.get("last_auto_archived_watchlists_count", 0)),
            },
            "storage_status": storage_status,
            "runtime_env": {
                "platform": "cloud_run" if os.getenv("K_SERVICE") else "local",
                "service": os.getenv("K_SERVICE", ""),
                "revision": os.getenv("K_REVISION", ""),
                "auth_enabled": bool(cfg.dashboard_auth_user and cfg.dashboard_auth_pass),
            },
            "config_status": {
                "has_gemini_key": llm.has_gemini_key,
                "embedding_provider": cfg.embedding_provider,
                "search_provider": search_provider,
                "active_window_days": cfg.active_window_days,
                "watchlist_expire_days": cfg.watchlist_expire_days,
                "auto_archive_days": cfg.auto_archive_days,
                "dedup_similarity_threshold": cfg.dedup_similarity_threshold,
            },
            "budget_summary": budget_manager.get_summary(include_recent=False),
        }

    # -----------------------------------------------------------------------
    # 2. Scoped Incremental Refresh + Pre-Flight Duration & Cost Estimation
    # -----------------------------------------------------------------------

    @app.post("/api/refresh/estimate")
    def estimate_refresh(payload: RefreshRequest | None = None) -> dict[str, Any]:
        req = payload or RefreshRequest()
        est = collector.estimate_scoped_refresh(
            scope_type=req.scope_type,
            bu=req.bu,
            sub_unit=req.sub_unit,
            watchlist_id=req.watchlist_id,
            keyword=req.keyword,
            custom_keywords=req.custom_keywords,
            extra_focus=req.extra_focus,
            lookback_days=req.lookback_days,
            include_default_queries=req.include_default_queries,
            dimensions=req.dimensions,
            source_name=req.source_name,
            source_channel=req.source_channel,
            date_filter=req.date_filter,
            only_multi_source=req.only_multi_source,
            only_pdf=req.only_pdf,
            event_ids=req.event_ids,
            matched_count=req.matched_count,
            fast_mode=req.fast_mode,
            skip_rss=req.skip_rss,
            skip_search=req.skip_search,
        )
        if est.get("valid_scope"):
            est["cost_estimate"] = budget_manager.estimate_task(
                "refresh",
                {**req.model_dump(), "scoped_estimate": est},
                include_budget_context=True,
            )
        return est

    @app.post("/api/refresh")
    def trigger_refresh(request: Request, payload: RefreshRequest | None = None) -> dict[str, Any]:
        req = payload or RefreshRequest()
        est = collector.estimate_scoped_refresh(
            scope_type=req.scope_type,
            bu=req.bu,
            sub_unit=req.sub_unit,
            watchlist_id=req.watchlist_id,
            keyword=req.keyword,
            custom_keywords=req.custom_keywords,
            extra_focus=req.extra_focus,
            lookback_days=req.lookback_days,
            include_default_queries=req.include_default_queries,
            dimensions=req.dimensions,
            source_name=req.source_name,
            source_channel=req.source_channel,
            date_filter=req.date_filter,
            only_multi_source=req.only_multi_source,
            only_pdf=req.only_pdf,
            event_ids=req.event_ids,
            matched_count=req.matched_count,
            fast_mode=req.fast_mode,
            skip_rss=req.skip_rss,
            skip_search=req.skip_search,
        )
        if not est.get("valid_scope"):
            raise HTTPException(status_code=400, detail=est.get("reason") or "未选定有效刷新范围，禁止全局刷新")
        if est.get("exceeds_limit") and not req.confirmed_over_limit:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"预计刷新耗时约 {est['estimated_seconds']} 秒（超过 2 分钟建议阈值），请缩小范围或确认后再执行。",
                    "estimate": est,
                },
            )
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "refresh",
            {**req.model_dump(), "scoped_estimate": est},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        scope_label = est.get("scope_label") or req.bu or "选定范围"
        try:
            with budget_manager.track_task(
                task_type="refresh",
                label=f"定向刷新 · {scope_label}",
                trigger_source="interactive",
                estimate=cost_est,
            ) as cost_session:
                result = collector.run_scoped_refresh(
                    scope_type=req.scope_type,
                    bu=req.bu,
                    sub_unit=req.sub_unit,
                    watchlist_id=req.watchlist_id,
                    keyword=req.keyword,
                    custom_keywords=req.custom_keywords,
                    extra_focus=req.extra_focus,
                    lookback_days=req.lookback_days,
                    include_default_queries=req.include_default_queries,
                    dimensions=req.dimensions,
                    source_name=req.source_name,
                    source_channel=req.source_channel,
                    date_filter=req.date_filter,
                    only_multi_source=req.only_multi_source,
                    only_pdf=req.only_pdf,
                    event_ids=req.event_ids,
                    matched_count=req.matched_count,
                    fast_mode=req.fast_mode,
                    skip_rss=req.skip_rss,
                    skip_search=req.skip_search,
                    max_runtime_seconds=210.0,
                )
            result["llm_cost"] = cost_session.summarize(include_calls=True)
            return result
        except StorageWriteLockError:
            raise
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Refresh failed")
            raise HTTPException(status_code=500, detail=f"Refresh failed: {exc}") from exc

    # -----------------------------------------------------------------------
    # 3. Event Markdown & Snapshot Audit
    # -----------------------------------------------------------------------

    @app.get("/api/events/{event_id}")
    def get_event_detail(event_id: str) -> dict[str, Any]:
        event = archive.find_event_by_id(event_id)
        if not event:
            raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        return {
            "event_id": event_id,
            "event": event,
            "dimensions": load_dimensions(cfg),
            "storage_backend": archive.storage.backend_name,
        }

    @app.get("/api/analysis/bundle")
    def get_active_analysis_bundle(fresh: bool = False) -> dict[str, Any]:
        from .event_analysis import load_analysis_bundle_30d

        if fresh:
            archive.storage.invalidate_cache(clear_ids=False)
        bundle = load_analysis_bundle_30d(archive, cfg, llm, force_reload=fresh)
        return {
            "status": "ok",
            "storage_backend": archive.storage.backend_name,
            **bundle,
        }

    @app.get("/api/events/{event_id}/analysis")
    def get_event_adaptive_analysis(
        event_id: str,
        request: Request,
        section: str = "all",
        force: bool = False,
    ) -> dict[str, Any]:
        from .event_analysis import build_event_analysis

        b_confirmed, b_token = _extract_budget_confirm(request)
        cost_est = budget_manager.enforce_confirmation_gate(
            "analysis",
            {"event_id": event_id, "section": section, "force": force},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        with budget_manager.track_task(
            task_type="analysis",
            label=f"展开研判 · {event_id[:16]}",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            payload = build_event_analysis(
                archive,
                llm,
                cfg,
                event_id,
                section=section,
                force_refresh=force,
            )
            if not payload:
                raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        payload["llm_cost"] = cost_session.summarize(include_calls=True)
        return payload

    @app.get("/api/events/{event_id}/markdown")
    def get_event_markdown(event_id: str) -> dict[str, Any]:
        doc = archive.get_event_markdown_and_snapshot(event_id)
        if not doc:
            raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        doc["storage_backend"] = archive.storage.backend_name
        return doc

    def _bg_finalize_archived_events(
        event_ids: list[str],
        months: list[str],
        missing_ids: list[str],
        removed_wl_ids: list[str],
    ) -> None:
        if not event_ids and not removed_wl_ids:
            return
        try:
            with archive.storage.write_lock(
                owner="api.archive_events_bg_finalize",
                ttl_seconds=180,
                wait_timeout_seconds=30.0,
            ):
                archive.archive_events_monthly_and_finalize(
                    event_ids,
                    months,
                    missing_ids,
                    removed_watchlist_ids=removed_wl_ids,
                    reason="MANUAL",
                )
        except Exception as exc:
            logger.warning(
                "Background archive finalize failed for events=%s months=%s: %s",
                event_ids,
                months,
                exc,
            )

    @app.post("/api/events/{event_id}/archive")
    def manual_archive_event(
        event_id: str,
        background_tasks: BackgroundTasks,
        payload: ManualArchiveEventRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or ManualArchiveEventRequest(confirmed=True, remove_linked_watchlists=True)
        affected_months: list[str] = []
        missing_ids: list[str] = []
        removed_watchlists: list[dict[str, Any]] = []
        removed_wl_ids: list[str] = []
        enriched_watchlist: list[dict[str, Any]] = []

        with archive.storage.write_lock(
            owner="api.manual_archive_event",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json", "feed/active_30d.json"],
        ):
            ev = archive.find_event_by_id(event_id)
            if not ev:
                raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")

            watchlist = load_watchlist(cfg)
            ev_wl_ids = set(ev.get("watchlist_ids") or [])
            if ev.get("watchlist_id"):
                ev_wl_ids.add(str(ev["watchlist_id"]))

            linked_active_watchlists = [
                w
                for w in watchlist
                if str(w.get("status") or "").upper() != "ARCHIVED"
                and (event_id in (w.get("linked_event_ids") or []) or w.get("id") in ev_wl_ids)
            ]

            if linked_active_watchlists and not req.confirmed:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "该活跃情报已被热点卡片关联，需要二次确认后同步移除关联热点。",
                        "linked_watchlists": [
                            {"id": w["id"], "title": w["title"], "primary_bu": w.get("primary_bu", "GROUP")}
                            for w in linked_active_watchlists
                        ],
                    },
                )

            if linked_active_watchlists and req.remove_linked_watchlists:
                for w in linked_active_watchlists:
                    archive_watchlist_item(watchlist, w["id"], reason="EVENT_MANUAL_ARCHIVE")
                    removed_wl_ids.append(w["id"])
                    removed_watchlists.append(
                        {"id": w["id"], "title": w.get("title", ""), "primary_bu": w.get("primary_bu", "GROUP")}
                    )
                save_watchlist(cfg, watchlist)
                _, wl_months = archive.unlink_watchlist_from_active_feed(removed_wl_ids)
                affected_months.extend(wl_months)

            arc_res = archive.archive_events_active_feed_fast([event_id], reason="MANUAL")
            affected_months = sorted(set(affected_months + list(arc_res.get("affected_months") or [])))
            missing_ids = list(arc_res.get("missing_ids") or [])
            enriched_watchlist = [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist]

            # If event was already absent from active_30d (historical only), ensure archive_count reflects it
            if arc_res["archived_count"] == 0 and missing_ids:
                arc_res["archived_count"] = 1
                arc_res["archived_event_ids"] = [event_id]

        background_tasks.add_task(
            _bg_finalize_archived_events,
            [event_id],
            affected_months,
            missing_ids,
            removed_wl_ids,
        )

        return {
            "status": "ok",
            "archived_event_id": event_id,
            "archived_count": arc_res["archived_count"],
            "removed_watchlists": removed_watchlists,
            "removed_watchlists_count": len(removed_watchlists),
            "active_remaining": arc_res["active_remaining"],
            "watchlist": enriched_watchlist,
            "deferred_archive_months": affected_months,
        }

    @app.post("/api/events/batch-archive")
    def batch_manual_archive_events(
        payload: BatchArchiveEventsRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (payload.event_ids or []) if str(eid).strip()))
        if not target_ids:
            raise HTTPException(status_code=400, detail="请先勾选至少一条活跃卡片再执行批量手动归档")

        affected_months: list[str] = []
        missing_ids: list[str] = []
        removed_watchlists: list[dict[str, Any]] = []
        removed_wl_ids: list[str] = []
        enriched_watchlist: list[dict[str, Any]] = []

        with archive.storage.write_lock(
            owner="api.batch_archive_events",
            ttl_seconds=180,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json", "feed/active_30d.json"],
        ):
            target_set = set(target_ids)
            feed, _ = archive.load_active_feed(include_embeddings=False)
            active_by_id = {ev.get("event_id"): ev for ev in (feed.get("events") or []) if ev.get("event_id")}

            # Collect all watchlist_ids referenced by any of the selected events
            referenced_wl_ids: set[str] = set()
            for eid in target_ids:
                ev = active_by_id.get(eid) or archive.find_event_by_id(eid)
                if not ev:
                    continue
                for wid in ev.get("watchlist_ids") or []:
                    referenced_wl_ids.add(str(wid))
                if ev.get("watchlist_id"):
                    referenced_wl_ids.add(str(ev["watchlist_id"]))

            watchlist = load_watchlist(cfg)
            for w in watchlist:
                if str(w.get("status") or "").upper() == "ARCHIVED":
                    continue
                wid = str(w.get("id") or "")
                linked_set = {str(x) for x in (w.get("linked_event_ids") or [])}
                if (linked_set & target_set) or (wid in referenced_wl_ids):
                    archive_watchlist_item(watchlist, wid, reason="EVENT_MANUAL_ARCHIVE")
                    removed_wl_ids.append(wid)
                    removed_watchlists.append(
                        {"id": wid, "title": w.get("title", ""), "primary_bu": w.get("primary_bu", "GROUP")}
                    )

            if removed_wl_ids:
                save_watchlist(cfg, watchlist)
                _, wl_months = archive.unlink_watchlist_from_active_feed(removed_wl_ids)
                affected_months.extend(wl_months)

            arc_res = archive.archive_events_active_feed_fast(target_ids, reason="MANUAL")
            affected_months = sorted(set(affected_months + list(arc_res.get("affected_months") or [])))
            missing_ids = list(arc_res.get("missing_ids") or [])
            enriched_watchlist = [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist]

        if arc_res["archived_count"] > 0 or missing_ids or removed_wl_ids:
            background_tasks.add_task(
                _bg_finalize_archived_events,
                target_ids,
                affected_months,
                missing_ids,
                removed_wl_ids,
            )

        return {
            "status": "ok",
            "archived_event_ids": arc_res["archived_event_ids"],
            "archived_count": arc_res["archived_count"],
            "removed_watchlists": removed_watchlists,
            "removed_watchlists_count": len(removed_watchlists),
            "active_remaining": arc_res["active_remaining"],
            "watchlist": enriched_watchlist,
            "deferred_archive_months": affected_months,
        }

    @app.post("/api/archive/auto-sweep")
    def trigger_auto_archive_sweep(payload: AutoArchiveSweepRequest | None = None) -> dict[str, Any]:
        req = payload or AutoArchiveSweepRequest()
        days = req.auto_archive_days if req.auto_archive_days is not None else cfg.auto_archive_days
        with archive.storage.write_lock(owner="api.auto_archive_sweep", ttl_seconds=300, wait_timeout_seconds=30.0):
            watchlist = load_watchlist(cfg)
            result = archive.run_auto_archive(watchlist, auto_archive_days=days)
            if result.get("archived_watchlists_count", 0) > 0:
                save_watchlist(cfg, watchlist)
            return {"status": "ok", **result}

    # -----------------------------------------------------------------------
    # 4. Watchlist CRUD & State Machine Endpoints
    # -----------------------------------------------------------------------

    @app.post("/api/watchlist/preview-cluster")
    def preview_watchlist_cluster(req: WatchlistClusterPreviewRequest, request: Request) -> dict[str, Any]:
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        q_str = " ".join([req.title or "", *(req.keywords or [])]).strip()
        cost_est = budget_manager.enforce_confirmation_gate(
            "watchlist_preview",
            {"query": q_str},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        active_feed, active_embs = archive.load_active_feed()
        active_events = active_feed.get("events") or []
        with budget_manager.track_task(
            task_type="watchlist_preview",
            label=f"热点预览聚类 · {(req.title or '选定热点')[:18]}",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            res = _discover_watchlist_cluster(
                active_events=active_events,
                active_embs=active_embs,
                llm=llm,
                anchor_event_id=req.anchor_event_id,
                title=req.title,
                primary_bu=req.primary_bu,
                keywords=req.keywords,
                max_matches=max(1, min(30, int(req.max_matches or 15))),
            )
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    def _bg_link_watchlist_monthly(
        wl_id: str,
        event_ids: list[str],
        months: list[str],
        missing_ids: list[str],
    ) -> None:
        if not wl_id or (not months and not missing_ids):
            return
        target_months = list(months)
        try:
            if missing_ids:
                for ym in archive.list_archive_months()[:3]:
                    if ym not in target_months:
                        target_months.append(ym)
            if not target_months:
                return
            month_paths = [archive.events_jsonl_rel(ym) for ym in target_months if ym and len(ym) == 7]
            with archive.storage.write_lock(
                owner="api.create_watchlist_bg_monthly",
                ttl_seconds=120,
                wait_timeout_seconds=25.0,
                invalidate_paths=month_paths,
            ):
                archive.link_events_to_watchlist_monthly_archives(wl_id, event_ids, target_months)
        except Exception as exc:
            logger.warning(
                "Background monthly archive link failed for watchlist=%s months=%s: %s",
                wl_id,
                target_months,
                exc,
            )

    @app.post("/api/watchlist")
    def create_watchlist(req: CreateWatchlistRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
        title = req.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Watchlist title is required")

        taxonomy = load_taxonomy(cfg)
        term_map = taxonomy.get("terminology_map") or {}
        norm_title = normalize_terminology(title, term_map)
        bu = req.primary_bu.upper() if req.primary_bu.upper() in VALID_BUS else "GROUP"
        keywords = [k.strip() for k in req.keywords if k and k.strip()] or [norm_title]

        explicit_ids = list(
            dict.fromkeys(
                [str(eid).strip() for eid in (req.linked_event_ids or []) if str(eid).strip()]
                + ([req.linked_event_id.strip()] if req.linked_event_id and req.linked_event_id.strip() else [])
            )
        )

        # Perform read-only clustering BEFORE acquiring the distributed write lock so embedding/vector I/O
        # never holds the lock or delays concurrent writers.
        cluster_info: dict[str, Any] | None = None
        if req.auto_cluster and not req.linked_event_ids:
            active_feed, active_embs = archive.load_active_feed()
            active_events = active_feed.get("events") or []
            if active_events:
                cluster_info = _discover_watchlist_cluster(
                    active_events=active_events,
                    active_embs=active_embs,
                    llm=llm,
                    anchor_event_id=req.linked_event_id,
                    title=norm_title,
                    primary_bu=bu,
                    keywords=keywords,
                )
                for m in cluster_info.get("matched_events") or []:
                    eid = m.get("event_id")
                    if eid and eid not in explicit_ids:
                        explicit_ids.append(eid)

        lock_paths = ["config/watchlist.json", "feed/active_30d.json"] if explicit_ids else ["config/watchlist.json"]
        affected_months: list[str] = []
        missing_ids: list[str] = []

        with archive.storage.write_lock(
            owner="api.create_watchlist",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=lock_paths,
        ):
            watchlist = load_watchlist(cfg)
            today = today_utc()
            wid = f"wl_{bu.lower()}_{slugify(norm_title, max_length=24)}_{short_hash(norm_title + utc_now_iso(), 4)}"

            persisted_ids: list[str] = []
            if explicit_ids:
                persisted_ids, affected_months, missing_ids = archive.link_events_to_watchlist_active_feed(
                    wid, explicit_ids
                )
            final_linked_ids = list(dict.fromkeys(explicit_ids + persisted_ids))

            new_item = {
                "id": wid,
                "title": norm_title,
                "primary_bu": bu,
                "keywords": keywords,
                "created_date": today.isoformat(),
                "last_updated_date": today.isoformat(),
                "observation_due_date": (today + timedelta(days=cfg.watchlist_expire_days)).isoformat(),
                "extended_count": 0,
                "status": "ACTIVE",
                "linked_event_ids": final_linked_ids,
                "last_checked_at": None,
            }
            watchlist.insert(0, new_item)
            save_watchlist(cfg, watchlist)
            enriched_new = enrich_watchlist_item(new_item, expire_days=cfg.watchlist_expire_days)
            enriched_all = [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist]

        if explicit_ids and (affected_months or missing_ids):
            background_tasks.add_task(_bg_link_watchlist_monthly, wid, explicit_ids, affected_months, missing_ids)

        return {
            "item": enriched_new,
            "linked_count": len(final_linked_ids),
            "cluster_preview": cluster_info,
            "watchlist": enriched_all,
            "deferred_archive_months": affected_months,
        }

    def _bg_unlink_watchlist_monthly(wl_ids: list[str], months: list[str]) -> None:
        if not wl_ids or not months:
            return
        month_paths = [archive.events_jsonl_rel(ym) for ym in months if ym and len(ym) == 7]
        try:
            with archive.storage.write_lock(
                owner="api.unfollow_watchlist_bg_monthly",
                ttl_seconds=120,
                wait_timeout_seconds=25.0,
                invalidate_paths=month_paths,
            ):
                archive.unlink_watchlist_from_monthly_archives(wl_ids, months)
        except Exception as exc:
            logger.warning(
                "Background monthly archive unlink failed for watchlists=%s months=%s: %s",
                wl_ids,
                months,
                exc,
            )

    @app.patch("/api/watchlist/{item_id}/extend")
    def extend_watchlist(item_id: str, payload: ExtendWatchlistRequest | None = None) -> dict[str, Any]:
        days = payload.days if payload else cfg.watchlist_expire_days
        with archive.storage.write_lock(
            owner="api.extend_watchlist",
            domain="config",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json"],
        ):
            watchlist = load_watchlist(cfg)
            updated_item = extend_watchlist_item(watchlist, item_id, extend_days=max(1, days))
            if not updated_item:
                raise HTTPException(status_code=404, detail=f"Watchlist item '{item_id}' not found")
            save_watchlist(cfg, watchlist)
            return {
                "item": updated_item,
                "watchlist": [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist],
            }

    @app.post("/api/watchlist/{item_id}/unfollow")
    def unfollow_watchlist(item_id: str, background_tasks: BackgroundTasks) -> dict[str, Any]:
        affected_months: list[str] = []
        touched_active = 0
        with archive.storage.write_lock(
            owner="api.unfollow_watchlist",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json", "feed/active_30d.json"],
        ):
            watchlist = load_watchlist(cfg)
            removed_item = unfollow_watchlist_item(watchlist, item_id)
            if not removed_item:
                raise HTTPException(status_code=404, detail=f"Watchlist item '{item_id}' not found")
            save_watchlist(cfg, watchlist)
            touched_active, affected_months = archive.unlink_watchlist_from_active_feed([item_id])
            enriched_removed = enrich_watchlist_item(removed_item, expire_days=cfg.watchlist_expire_days)
            enriched_all = [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist]

        if affected_months:
            background_tasks.add_task(_bg_unlink_watchlist_monthly, [item_id], affected_months)

        return {
            "item": enriched_removed,
            "watchlist": enriched_all,
            "touched_active_count": touched_active,
            "deferred_archive_months": affected_months,
        }

    @app.post("/api/watchlist/{item_id}/archive")
    def archive_watchlist(item_id: str, payload: ArchiveWatchlistRequest | None = None) -> dict[str, Any]:
        req = payload or ArchiveWatchlistRequest(confirmed=True)
        if not req.confirmed:
            raise HTTPException(status_code=400, detail="Manual confirmation is required to archive a watchlist topic")
        with archive.storage.write_lock(
            owner="api.archive_watchlist",
            domain="config",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json"],
        ):
            watchlist = load_watchlist(cfg)
            archived_item = archive_watchlist_item(watchlist, item_id)
            if not archived_item:
                raise HTTPException(status_code=404, detail=f"Watchlist item '{item_id}' not found")
            save_watchlist(cfg, watchlist)
            return {
                "item": enrich_watchlist_item(archived_item, expire_days=cfg.watchlist_expire_days),
                "watchlist": [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist],
            }

    @app.post("/api/watchlist/{item_id}/reactivate")
    def reactivate_watchlist(item_id: str) -> dict[str, Any]:
        with archive.storage.write_lock(
            owner="api.reactivate_watchlist",
            domain="config",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/watchlist.json"],
        ):
            watchlist = load_watchlist(cfg)
            restored = reactivate_watchlist_item(watchlist, item_id, expire_days=cfg.watchlist_expire_days)
            if not restored:
                raise HTTPException(status_code=404, detail=f"Watchlist item '{item_id}' not found")
            save_watchlist(cfg, watchlist)
            return {
                "item": restored,
                "watchlist": [enrich_watchlist_item(w, expire_days=cfg.watchlist_expire_days) for w in watchlist],
            }

    # -----------------------------------------------------------------------
    # 5. Custom Dimensions Overlap Analysis & Creation
    # -----------------------------------------------------------------------

    @app.post("/api/dimensions/analyze")
    def analyze_dimension_overlap(req: DimensionAnalyzeRequest, request: Request) -> dict[str, Any]:
        import contextlib

        dimensions = load_dimensions(cfg)
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "dimension_analyze",
            {"dimension_count": len(dimensions)},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        _cost_stack = contextlib.ExitStack()
        cost_session = _cost_stack.enter_context(
            budget_manager.track_task(
                task_type="dimension_analyze",
                label=f"维度重叠分析 · {(req.label or '')[:18]}",
                trigger_source="interactive",
                estimate=cost_est,
            )
        )
        try:
            return _analyze_dimension_overlap_impl(req, dimensions, cost_session)
        finally:
            _cost_stack.close()

    def _analyze_dimension_overlap_impl(
        req: DimensionAnalyzeRequest,
        dimensions: list[dict[str, Any]],
        cost_session: Any,
    ) -> dict[str, Any]:
        active_feed, active_embs = archive.load_active_feed()
        active_events = active_feed.get("events") or []

        cand_label = req.label.strip()
        cand_desc = req.description.strip()
        cand_kws = [k.strip() for k in req.keywords if k and k.strip()]
        cand_text = f"{cand_label}。{cand_desc}。关键词: {', '.join(cand_kws)}"
        cand_tokens = _tokenize_keywords(f"{cand_label} {cand_desc} {' '.join(cand_kws)}")

        # Compute embeddings for candidate + existing dimensions if available
        dim_texts = [
            f"{d['label']}。{d.get('description', '')}。关键词: {', '.join(d.get('keywords', []))}"
            for d in dimensions
        ]
        cand_vec: np.ndarray | None = None
        dim_vecs: np.ndarray | None = None
        embedding_used = False
        try:
            all_vecs = llm.embed_texts([cand_text] + dim_texts)
            if all_vecs.shape[0] == 1 + len(dimensions) and all_vecs.shape[1] > 0:
                cand_vec = all_vecs[0]
                dim_vecs = all_vecs[1:]
                embedding_used = True
        except Exception as exc:
            logger.warning("Dimension analysis embedding fallback to lexical/sample mode: %s", exc)

        # Match candidate against 30-day active events (semantic + keyword)
        matched_event_indices: set[int] = set()
        event_sims: dict[int, float] = {}
        if cand_vec is not None and active_embs.size > 0 and active_embs.shape[0] == len(active_events):
            sims = _cosine_similarities(cand_vec, active_embs)
            for idx, sim in enumerate(sims.tolist()):
                event_sims[idx] = float(sim)
                if sim >= 0.62:
                    matched_event_indices.add(idx)

        for idx, ev in enumerate(active_events):
            ev_text = f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('evidence_quote', '')}".lower()
            if any(kw.lower() in ev_text for kw in cand_kws if len(kw) >= 2):
                matched_event_indices.add(idx)

        # Compute per-existing-dimension overlap score (0-100%)
        per_dimension: list[dict[str, Any]] = []
        overlap_samples: list[dict[str, Any]] = []

        for d_idx, dim in enumerate(dimensions):
            d_code = dim["code"]
            d_tokens = _tokenize_keywords(
                f"{dim['label']} {dim.get('description', '')} {' '.join(dim.get('keywords', []))}"
            )
            union = cand_tokens | d_tokens
            lexical_overlap = (len(cand_tokens & d_tokens) / len(union)) if union else 0.0

            semantic_sim = 0.0
            if cand_vec is not None and dim_vecs is not None:
                raw_cos = float(np.dot(cand_vec, dim_vecs[d_idx]))
                # Rescale cosine similarity in typical text-embedding range [0.35, 0.92] -> [0, 1]
                semantic_sim = max(0.0, min(1.0, (raw_cos - 0.35) / 0.57))

            # Sample overlap ratio among candidate-matched 30d events
            dim_matched_events = [
                active_events[i]
                for i in matched_event_indices
                if d_code in (active_events[i].get("dimensions") or [])
            ]
            sample_overlap = (len(dim_matched_events) / len(matched_event_indices)) if matched_event_indices else 0.0

            if embedding_used and matched_event_indices:
                combined = 0.45 * semantic_sim + 0.35 * sample_overlap + 0.20 * lexical_overlap
            elif embedding_used:
                combined = 0.70 * semantic_sim + 0.30 * lexical_overlap
            elif matched_event_indices:
                combined = 0.55 * sample_overlap + 0.45 * lexical_overlap
            else:
                combined = lexical_overlap

            pct = round(max(0.0, min(100.0, combined * 100.0)), 1)
            per_dimension.append(
                {
                    "code": d_code,
                    "label": dim["label"],
                    "overlap_pct": pct,
                    "semantic_pct": round(semantic_sim * 100.0, 1),
                    "lexical_pct": round(lexical_overlap * 100.0, 1),
                    "shared_sample_count": len(dim_matched_events),
                }
            )
            for ev in dim_matched_events[:3]:
                overlap_samples.append(
                    {
                        "event_id": ev["event_id"],
                        "title": ev["title"],
                        "published_date": ev["published_date"],
                        "primary_bu": ev["primary_bu"],
                        "existing_dimension": d_code,
                        "existing_dimension_label": dim["label"],
                        "original_url": ev.get("original_url", ""),
                    }
                )

        per_dimension.sort(key=lambda x: x["overlap_pct"], reverse=True)
        overall_overlap = per_dimension[0]["overlap_pct"] if per_dimension else 0.0
        top_dim = per_dimension[0] if per_dimension else None

        # Deduplicate overlap samples by event_id
        dedup_samples: list[dict[str, Any]] = []
        seen_sids: set[str] = set()
        for smp in overlap_samples:
            if smp["event_id"] not in seen_sids:
                seen_sids.add(smp["event_id"])
                dedup_samples.append(smp)

        # Grading per SKILL.md: <30% add, 30-60% narrow boundary, >60% merge/exclude
        if overall_overlap < 30.0:
            tier = "LOW"
            recommendation_code = "RECOMMEND_ADD"
            recommendation_text = "交叉重叠率低于 30%，维度独立性良好，建议直接新增。"
        elif overall_overlap <= 60.0:
            tier = "MEDIUM"
            recommendation_code = "RECOMMEND_NARROW"
            recommendation_text = "交叉重叠率处于 30%–60% 区间，建议收窄定义边界并采纳下方改写建议后重测。"
        else:
            tier = "HIGH"
            recommendation_code = "RECOMMEND_MERGE_OR_EXCLUDE"
            recommendation_text = "交叉重叠率超过 60%，与既有维度高度重叠，建议合并至既有维度或显式排除重叠领域。"

        # LLM boundary rewrite suggestion
        rewrite_suggestion: dict[str, Any]
        if llm.has_gemini_key:
            try:
                dims_summary = "\n".join(
                    f"- {d['code']} ({d['label']}): overlap={d['overlap_pct']}% | desc={next((x.get('description','') for x in dimensions if x['code']==d['code']), '')}"
                    for d in per_dimension[:5]
                )
                prompt = (
                    f"用户拟在 Orange Group 全球情报看板新增自定义维度：\n"
                    f"- 名称: {cand_label}\n"
                    f"- 说明: {cand_desc}\n"
                    f"- 关键词: {', '.join(cand_kws)}\n\n"
                    f"系统基于 Embedding 与近 30 天样本测算的重叠度如下（最高重叠 {overall_overlap}%）：\n"
                    f"{dims_summary}\n\n"
                    "请输出一份清晰的边界改写建议（JSON）：\n"
                    "- suggested_label: 更聚焦且与既有维度正交的中文维度名称\n"
                    "- suggested_description: 明确包含范围与【不包含/排除】边界的中文说明\n"
                    "- suggested_keywords: 5-8个精准、低歧义的中英文关键词列表\n"
                    "- rationale: 简明说明如何避免与高重叠既有维度交叉\n"
                )
                rewrite_suggestion = llm.generate_json(
                    prompt,
                    response_schema=DimensionRewriteSuggestionSchema,
                    deep=False,
                    temperature=0.2,
                    purpose="dimension_rewrite",
                )
            except Exception as exc:
                logger.warning("LLM dimension rewrite suggestion failed: %s", exc)
                rewrite_suggestion = {
                    "suggested_label": f"{cand_label}（专项聚焦）",
                    "suggested_description": (
                        f"{cand_desc or cand_label}。"
                        + (f"注意：排除已归属「{top_dim['label']}」的常规动态。" if top_dim else "")
                    ),
                    "suggested_keywords": cand_kws or [cand_label],
                    "rationale": f"通过显式排除与 {top_dim['label'] if top_dim else '既有维度'} 重叠的宽泛词，降低交叉命中率。",
                }
        else:
            rewrite_suggestion = {
                "suggested_label": f"{cand_label}（边界聚焦）" if overall_overlap >= 30 else cand_label,
                "suggested_description": (
                    f"{cand_desc or cand_label}。"
                    + (
                        f"明确排除已由「{top_dim['label']}」覆盖的通用议题。"
                        if top_dim and overall_overlap >= 30
                        else ""
                    )
                ),
                "suggested_keywords": cand_kws or [cand_label],
                "rationale": (
                    f"与「{top_dim['label']}」存在 {overall_overlap}% 交叉，建议聚焦差异化细分指标与专属实体关键词。"
                    if top_dim
                    else "维度边界清晰，可直接启用。"
                ),
            }

        return {
            "candidate": {
                "code": req.code.strip().upper() or slugify(cand_label, max_length=24).upper().replace("-", "_"),
                "label": cand_label,
                "description": cand_desc,
                "keywords": cand_kws,
            },
            "overlap_rate": overall_overlap,
            "tier": tier,
            "recommendation_code": recommendation_code,
            "recommendation_text": recommendation_text,
            "embedding_used": embedding_used,
            "matched_30d_sample_count": len(matched_event_indices),
            "per_dimension_overlaps": per_dimension,
            "overlapping_samples": dedup_samples[:8],
            "rewrite_suggestion": rewrite_suggestion,
            "llm_cost": cost_session.summarize(include_calls=True),
        }

    @app.post("/api/dimensions")
    def create_dimension(req: DimensionCreateRequest) -> dict[str, Any]:
        raw_code = re.sub(r"[^A-Za-z0-9_]+", "_", req.code.strip().upper()).strip("_")
        if not raw_code:
            raw_code = slugify(req.label, max_length=24).upper().replace("-", "_")
        if not req.label.strip():
            raise HTTPException(status_code=400, detail="Dimension label is required")

        with archive.storage.write_lock(
            owner="api.create_dimension",
            domain="config",
            ttl_seconds=120,
            wait_timeout_seconds=25.0,
            invalidate_paths=["config/dimensions.json"],
        ):
            dimensions = load_dimensions(cfg)
            if any(d.get("code") == raw_code for d in dimensions):
                raise HTTPException(status_code=409, detail=f"Dimension code '{raw_code}' already exists")

            new_dim = {
                "code": raw_code,
                "label": req.label.strip(),
                "description": req.description.strip(),
                "keywords": [k.strip() for k in req.keywords if k and k.strip()],
                "is_custom": True,
            }
            dimensions.append(new_dim)
            save_dimensions(cfg, dimensions)
            return {"dimension": new_dim, "dimensions": dimensions}

    # -----------------------------------------------------------------------
    # 6. Private Source Inspection (3-Step Serial) & User-Adjudicated Commit
    # -----------------------------------------------------------------------

    @app.post("/api/private-source/inspect")
    async def inspect_private_source(request: Request) -> dict[str, Any]:
        content_type = (request.headers.get("content-type") or "").lower()
        raw_text = ""
        filename = ""
        source_label = "本地私有信源"
        default_bu = "GROUP"

        if "multipart/form-data" in content_type:
            form = await request.form()
            upload = form.get("file")
            if upload is not None and hasattr(upload, "read"):
                raw_bytes = await read_upload_with_limit(upload, max_bytes=cfg.max_upload_bytes)
                filename = getattr(upload, "filename", "") or ""
                if filename.lower().endswith(".pdf") or raw_bytes[:5] == b"%PDF-":
                    pdf_parsed = extract_pdf_bytes(raw_bytes, max_bytes=cfg.max_upload_bytes)
                    raw_text = pdf_parsed["text"]
                    if not source_label or source_label == "本地私有信源":
                        source_label = f"{filename} (PDF {pdf_parsed['page_count']}页)"
                else:
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
            if form.get("text"):
                pasted = str(form.get("text"))
                if len(pasted.encode("utf-8")) > cfg.max_upload_bytes:
                    raise PayloadTooLargeError(cfg.max_upload_bytes, len(pasted.encode("utf-8")), context="pasted text")
                raw_text = (raw_text + "\n\n" + pasted).strip()
            if form.get("source_label"):
                source_label = str(form.get("source_label")).strip() or source_label
            if form.get("primary_bu"):
                default_bu = str(form.get("primary_bu")).strip().upper() or default_bu
        else:
            body = await request.json()
            raw_text = str(body.get("text") or "").strip()
            filename = str(body.get("filename") or "").strip()
            source_label = str(body.get("source_label") or source_label).strip()
            default_bu = str(body.get("primary_bu") or default_bu).strip().upper()

        if not raw_text:
            raise HTTPException(status_code=400, detail="Please upload a .txt/.md/.json file or paste non-empty text.")

        entries = _split_private_source_entries(
            raw_text,
            filename=filename,
            default_source_label=source_label,
            default_bu=default_bu if default_bu in VALID_BUS else "GROUP",
        )
        if not entries:
            raise HTTPException(status_code=400, detail="No valid intelligence items could be parsed from input.")

        import contextlib

        b_confirmed, b_token = _extract_budget_confirm(request)
        avg_chars = int(sum(len(e.get("content") or "") for e in entries) / max(1, len(entries)))
        cost_est = budget_manager.enforce_confirmation_gate(
            "private_inspect",
            {"entry_count": len(entries), "avg_chars": avg_chars},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        _cost_stack = contextlib.ExitStack()
        cost_session = _cost_stack.enter_context(
            budget_manager.track_task(
                task_type="private_inspect",
                label=f"私有信源审核 · {len(entries)} 条",
                trigger_source="interactive",
                estimate=cost_est,
            )
        )
        try:
            return _inspect_private_entries_impl(entries, raw_text, cost_session)
        finally:
            _cost_stack.close()

    def _inspect_private_entries_impl(
        entries: list[dict[str, Any]],
        raw_text: str,
        cost_session: Any,
    ) -> dict[str, Any]:
        dimensions = load_dimensions(cfg)
        taxonomy = load_taxonomy(cfg)
        term_map = taxonomy.get("terminology_map") or {}
        allowed_dims = [d["code"] for d in dimensions]
        dim_desc = ", ".join(f"{d['code']}({d['label']})" for d in dimensions)

        inspected_items: list[dict[str, Any]] = []

        for entry in entries:
            norm_title = normalize_terminology(entry["title"], term_map)
            norm_content = normalize_terminology(entry["content"], term_map)

            # ---- STEP 1: Local archive cosine similarity dedup ----
            local_matches: list[dict[str, Any]] = []
            max_local_sim = 0.0
            try:
                vec = llm.embed_text(f"{norm_title}\n{norm_content[:1500]}")
                local_matches = archive.search_local_similarity(vec, top_k=3, months=6)
                if local_matches:
                    max_local_sim = float(local_matches[0]["similarity"])
            except Exception as exc:
                logger.warning("Private source Step 1 embedding failed, falling back to lexical match: %s", exc)
                # Lexical fallback against active 30d feed
                active_feed, _ = archive.load_active_feed(include_embeddings=False)
                e_tokens = _tokenize_keywords(f"{norm_title} {norm_content}")
                for ev in active_feed.get("events", []):
                    ev_tokens = _tokenize_keywords(f"{ev.get('title', '')} {ev.get('summary', '')}")
                    union = e_tokens | ev_tokens
                    sim = (len(e_tokens & ev_tokens) / len(union)) if union else 0.0
                    if sim >= 0.35:
                        local_matches.append(
                            {
                                "similarity": round(sim, 4),
                                "event_id": ev["event_id"],
                                "title": ev["title"],
                                "published_date": ev["published_date"],
                                "primary_bu": ev["primary_bu"],
                                "source_name": ev.get("source_name", ""),
                                "original_url": ev.get("original_url", ""),
                                "summary": ev.get("summary", ""),
                            }
                        )
                local_matches.sort(key=lambda x: x["similarity"], reverse=True)
                local_matches = local_matches[:3]
                if local_matches:
                    max_local_sim = float(local_matches[0]["similarity"])

            is_local_dup = max_local_sim >= cfg.dedup_similarity_threshold

            # ---- STEP 2: Live web verification ----
            web_sources: list[dict[str, Any]] = []
            web_error = ""
            try:
                search_query = f"Orange {norm_title[:100]}"
                bp_cur = (budget_manager.load_policy(force_reload=False).get("batch_policy") or {})
                allow_ui_grounding = bool(
                    bp_cur.get("interactive_allow_gemini_grounding", getattr(cfg, "interactive_allow_gemini_grounding", True))
                )
                try:
                    sr_list = llm.web_search(
                        search_query,
                        max_results=3,
                        days=30,
                        allow_gemini_grounding=allow_ui_grounding,
                    )
                except TypeError:
                    sr_list = llm.web_search(search_query, max_results=3, days=30)
                web_sources = [sr.to_dict() for sr in sr_list]
            except Exception as exc:
                web_error = str(exc)
                logger.warning("Private source Step 2 web search failed: %s", exc)

            # ---- STEP 3: Conflict detection & side-by-side comparison ----
            conflicts: list[dict[str, Any]] = []
            verdict = "DUPLICATE" if is_local_dup else "VERIFIED_OR_EXCLUSIVE"
            suggested_bu = entry["primary_bu"] if entry["primary_bu"] in VALID_BUS else "GROUP"
            suggested_dims = [allowed_dims[0]] if allowed_dims else []
            suggested_importance = 3
            suggested_points = [norm_content[:200]]
            evidence_quote = norm_content[:240]
            verification_note = (
                f"与本地库事件高度重复（相似度 {round(max_local_sim * 100, 1)}%），建议剔除。"
                if is_local_dup
                else ("联网检索未发现冲突，判定为验证通过或独家内部情报。" if not web_error else f"联网复核受限（{web_error}），请人工核对。")
            )

            if llm.has_gemini_key:
                try:
                    web_context = (
                        "\n".join(
                            f"[{i}] {ws['title']} | Source: {ws['source_name']} | URL: {ws['url']}\nSnippet: {ws['snippet'][:400]}"
                            for i, ws in enumerate(web_sources)
                        )
                        if web_sources
                        else "(No public web reports matched this claim.)"
                    )
                    prompt = (
                        "你正在执行 Orange Group 本地私有信源入库前第三步【事实复核与冲突研判】。\n"
                        "请严格对比【本地私有表述】与【联网检索公开信源】：\n"
                        "1. 若存在明确事实冲突（如数字、时间节点、高管姓名、合作方或结论相反），将 verdict 设为 CONFLICT，并在 conflicts 中逐条并列输出 local_claim、web_evidence 及对应 web_source_index（必须为上方有效索引）。\n"
                        "2. 若与公开信源一致或属于公开网尚未报道的独家内部信息，将 verdict 设为 VERIFIED_OR_EXCLUSIVE。\n"
                        "3. 同时完成术语归一化（Orange España / Orange Business / OMEA）、中文标题、3条中文摘要要点、板块(GROUP/FRANCE/EUROPE/OMEA/OB)与维度打标。\n"
                        f"可用维度: {dim_desc}\n\n"
                        f"【本地私有表述】\n标题: {norm_title}\n正文: {norm_content[:3000]}\n\n"
                        f"【联网检索公开信源】\n{web_context}\n"
                    )
                    judged = llm.generate_json(
                        prompt,
                        response_schema=PrivateInspectLLMSchema,
                        deep=False,
                        temperature=0.1,
                        purpose="private_inspect",
                    )
                    norm_title = normalize_terminology(judged.get("normalized_title") or norm_title, term_map)
                    if judged.get("primary_bu", "").upper() in VALID_BUS:
                        suggested_bu = judged["primary_bu"].upper()
                    valid_d = [d for d in (judged.get("dimensions") or []) if d in allowed_dims]
                    if valid_d:
                        suggested_dims = valid_d
                    suggested_importance = max(1, min(5, int(judged.get("importance") or 3)))
                    if judged.get("summary_points"):
                        suggested_points = [
                            normalize_terminology(p, term_map) for p in judged["summary_points"][:3] if p
                        ]
                    if judged.get("evidence_quote"):
                        evidence_quote = normalize_terminology(judged["evidence_quote"], term_map)
                    if judged.get("verification_note"):
                        verification_note = judged["verification_note"]

                    for cf in judged.get("conflicts") or []:
                        ws_idx = int(cf.get("web_source_index", 0))
                        ws_ref = web_sources[ws_idx] if 0 <= ws_idx < len(web_sources) else (web_sources[0] if web_sources else None)
                        conflicts.append(
                            {
                                "aspect": cf.get("aspect", "事实差异"),
                                "local_claim": cf.get("local_claim", ""),
                                "web_evidence": cf.get("web_evidence", ""),
                                "web_source_name": ws_ref["source_name"] if ws_ref else "",
                                "web_url": ws_ref["url"] if ws_ref else "",
                            }
                        )

                    if is_local_dup:
                        verdict = "DUPLICATE"
                    elif conflicts or judged.get("verdict") == "CONFLICT":
                        verdict = "CONFLICT"
                    else:
                        verdict = "VERIFIED_OR_EXCLUSIVE"
                except Exception as exc:
                    logger.warning("Private source Step 3 LLM conflict analysis failed: %s", exc)

            inspected_items.append(
                {
                    "item_index": entry["item_index"],
                    "verdict": verdict,
                    "recommended_decision": "discard" if verdict == "DUPLICATE" else ("unverified" if verdict == "CONFLICT" else "approve"),
                    "title": norm_title,
                    "content": norm_content,
                    "published_date": entry["published_date"],
                    "source_name": entry["source_name"],
                    "primary_bu": suggested_bu,
                    "dimensions": suggested_dims,
                    "importance": suggested_importance,
                    "summary_points": suggested_points,
                    "evidence_quote": evidence_quote,
                    "step1_local_dedup": {
                        "is_duplicate": is_local_dup,
                        "max_similarity": round(max_local_sim, 4),
                        "threshold": cfg.dedup_similarity_threshold,
                        "matches": local_matches,
                    },
                    "step2_web_verification": {
                        "sources": web_sources,
                        "error": web_error or None,
                    },
                    "step3_conflict_analysis": {
                        "has_conflict": len(conflicts) > 0 or verdict == "CONFLICT",
                        "conflicts": conflicts,
                        "note": verification_note,
                    },
                }
            )

        return {
            "inspection_id": f"insp_{short_hash(raw_text + utc_now_iso(), 10)}",
            "inspected_at": utc_now_iso(),
            "step_trace": ["local_dedup", "web_verify", "conflict_analysis"],
            "total_items": len(inspected_items),
            "summary_counts": {
                "duplicate": sum(1 for x in inspected_items if x["verdict"] == "DUPLICATE"),
                "conflict": sum(1 for x in inspected_items if x["verdict"] == "CONFLICT"),
                "verified_or_exclusive": sum(1 for x in inspected_items if x["verdict"] == "VERIFIED_OR_EXCLUSIVE"),
            },
            "items": inspected_items,
            "llm_cost": cost_session.summarize(include_calls=True),
        }

    @app.post("/api/private-source/commit")
    def commit_private_source(req: PrivateCommitRequest, request: Request) -> dict[str, Any]:
        from backend.budget_manager import bind_cost_session

        # Pre-compute embeddings in parallel BEFORE acquiring the Drive write lock
        prepared: list[tuple[Any, str, str, str]] = []
        discarded_count = 0
        for item in req.items:
            decision = item.decision.lower().strip()
            if decision == "discard":
                discarded_count += 1
                continue
            ver_status = "INTERNAL_UNVERIFIED" if decision == "unverified" else "PRIVATE_VERIFIED"
            pub_date = item.published_date or today_utc().isoformat()
            raw_body = item.content or "\n".join(item.summary_points) or item.title
            if item.conflict_note:
                raw_body += f"\n\n---\n### 入库复核备注\n{item.conflict_note}\n"
            prepared.append((item, ver_status, pub_date, raw_body))

        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "private_commit",
            {"item_count": len(prepared)},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        with budget_manager.track_task(
            task_type="private_commit",
            label=f"私有信源入库 · {len(prepared)} 条",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            def _embed_prepared(entry: tuple[Any, str, str, str]) -> np.ndarray:
                item, _, _, raw_body = entry
                embed_text = f"{item.title}\n{' '.join(item.summary_points)}\n{raw_body[:1000]}"
                with bind_cost_session(cost_session):
                    try:
                        return llm.embed_text(embed_text)
                    except Exception as exc:
                        logger.warning("Embedding failed during private commit, using deterministic hash vector fallback: %s", exc)
                        rng = np.random.default_rng(int(short_hash(embed_text, 8), 16))
                        return rng.standard_normal(768).astype(np.float32)

            if len(prepared) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(prepared))) as pool:
                    embeddings = list(pool.map(_embed_prepared, prepared))
            else:
                embeddings = [_embed_prepared(e) for e in prepared]

            with archive.storage.write_lock(owner="api.commit_private_source", ttl_seconds=180, wait_timeout_seconds=25.0):
                committed: list[dict[str, Any]] = []

                for (item, ver_status, pub_date, raw_body), embedding in zip(prepared, embeddings):
                    local_uri = f"private://local/{pub_date}/{short_hash(item.title + item.content + utc_now_iso(), 12)}"
                    snap_path = archive.write_snapshot(
                        raw_body,
                        source_name=item.source_name,
                        original_url=local_uri,
                        published_date=pub_date,
                        title=item.title,
                    )

                    raw_event = {
                        "title": item.title,
                        "title_original": item.title,
                        "published_at": f"{pub_date}T00:00:00Z",
                        "published_date": pub_date,
                        "primary_bu": item.primary_bu.upper() if item.primary_bu.upper() in VALID_BUS else "GROUP",
                        "related_bus": item.related_bus or [item.primary_bu.upper()],
                        "dimensions": item.dimensions,
                        "importance": item.importance,
                        "summary_points": item.summary_points or [raw_body[:200]],
                        "evidence_quote": item.evidence_quote or raw_body[:240],
                        "language": "zh",
                        "source_channel": "PRIVATE_LOCAL",
                        "source_name": item.source_name or "本地私有信源",
                        "original_url": local_uri,
                        "snapshot_path": snap_path,
                        "verification_status": ver_status,
                    }

                    res = archive.ingest_event(raw_event, embedding, raw_content=raw_body, skip_semantic_dedup=True)
                    committed.append(res["event"])

                active_feed = archive.rebuild_active_feed()
        return {
            "committed_count": len(committed),
            "discarded_count": discarded_count,
            "committed_events": committed,
            "total_active_30d": active_feed["total"],
            "llm_cost": cost_session.summarize(include_calls=True),
        }

    # -----------------------------------------------------------------------
    # 7. Historical Archive Query (DuckDB + Semantic) & Brief Export
    # -----------------------------------------------------------------------

    @app.post("/api/archive/query")
    def query_archive(req: ArchiveQueryRequest, request: Request) -> dict[str, Any]:
        if req.semantic_query and req.semantic_query.strip():
            b_confirmed, b_token = _extract_budget_confirm(request, req)
            cost_est = budget_manager.enforce_confirmation_gate(
                "archive_query",
                {"semantic_query": req.semantic_query},
                confirmed=b_confirmed,
                confirm_token=b_token,
            )
            with budget_manager.track_task(
                task_type="archive_query",
                label=f"归档语义检索 · {req.semantic_query.strip()[:18]}",
                trigger_source="interactive",
                estimate=cost_est,
            ) as cost_session:
                res = cluster_engine.query_archive(
                    bu=req.bu,
                    include_related_bu=req.include_related_bu,
                    dimension=req.dimension,
                    source_channel=req.source_channel,
                    date_from=req.date_from,
                    date_to=req.date_to,
                    keyword=req.keyword,
                    semantic_query=req.semantic_query,
                    min_importance=req.min_importance,
                    watchlist_id=req.watchlist_id,
                    sort_by=req.sort_by,
                    limit=req.limit,
                )
            res["llm_cost"] = cost_session.summarize(include_calls=True)
            return res
        return cluster_engine.query_archive(
            bu=req.bu,
            include_related_bu=req.include_related_bu,
            dimension=req.dimension,
            source_channel=req.source_channel,
            date_from=req.date_from,
            date_to=req.date_to,
            keyword=req.keyword,
            semantic_query=req.semantic_query,
            min_importance=req.min_importance,
            watchlist_id=req.watchlist_id,
            sort_by=req.sort_by,
            limit=req.limit,
        )

    @app.post("/api/archive/export-brief")
    def export_archive_brief(req: ExportBriefRequest, request: Request) -> dict[str, Any]:
        if not req.event_ids:
            raise HTTPException(status_code=400, detail="Select at least one event_id to export.")
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "export_brief",
            {"event_ids": req.event_ids, "use_llm": req.use_llm},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        with budget_manager.track_task(
            task_type="export_brief",
            label=f"专题简报导出 · {len(req.event_ids)} 条",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            res = cluster_engine.export_brief_markdown(
                req.event_ids,
                brief_title=req.brief_title,
                use_llm=req.use_llm,
            )
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    # -----------------------------------------------------------------------
    # 8. Secondary Clustering Analytics
    # -----------------------------------------------------------------------

    @app.post("/api/analytics/cluster")
    def trigger_clustering(request: Request, payload: ClusterRunRequest | None = None) -> dict[str, Any]:
        req = payload or ClusterRunRequest()
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "cluster",
            {"months": req.months, "use_llm_insights": req.use_llm_insights},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        with budget_manager.track_task(
            task_type="cluster",
            label=f"二次语义聚类 · 近 {req.months} 个月",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            res = cluster_engine.run_clustering(
                months=req.months,
                use_llm_insights=req.use_llm_insights,
            )
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    @app.get("/api/sources")
    def get_sources_registry() -> dict[str, Any]:
        return archive.load_sources_registry()

    @app.post("/api/analytics/resynthesize")
    def trigger_resynthesize(request: Request) -> dict[str, Any]:
        b_confirmed, b_token = _extract_budget_confirm(request)
        cost_est = budget_manager.enforce_confirmation_gate(
            "resynthesize",
            {"months": 3},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        with archive.storage.write_lock(owner="api.resynthesize", ttl_seconds=600, wait_timeout_seconds=30.0):
            with budget_manager.track_task(
                task_type="resynthesize",
                label="多源交叉重合成 · 近 3 个月",
                trigger_source="interactive",
                estimate=cost_est,
            ) as cost_session:
                res = collector.cross_link_and_resynthesize(months=3)
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    # -----------------------------------------------------------------------
    # 9. Targeted Active Source Drill-Down (Entity Stance & 1-Year Evolution)
    # -----------------------------------------------------------------------

    @app.post("/api/events/{event_id}/drilldown/entities")
    def extract_drilldown_entities(
        event_id: str,
        request: Request,
        payload: DrilldownEntitiesRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DrilldownEntitiesRequest()
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "drilldown_entities",
            {"event_id": event_id, "max_entities": req.max_entities},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        try:
            with budget_manager.track_task(
                task_type="drilldown_entities",
                label=f"信源实体提取 · {event_id[:16]}",
                trigger_source="interactive",
                estimate=cost_est,
            ) as cost_session:
                res = drilldown_engine.extract_source_entities(
                    event_id,
                    source_id=req.source_id or None,
                    topic_override=req.topic_override,
                    max_entities=req.max_entities,
                )
            res["llm_cost"] = cost_session.summarize(include_calls=True)
            return res
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Drilldown entity extraction failed for %s", event_id)
            raise HTTPException(status_code=500, detail=f"Entity extraction failed: {exc}") from exc

    @app.post("/api/events/{event_id}/drilldown")
    def run_source_drilldown(
        event_id: str,
        request: Request,
        payload: DrilldownRunRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DrilldownRunRequest()
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "drilldown",
            {
                "event_id": event_id,
                "focus_entities": req.focus_entities,
                "max_entities": req.max_entities,
                "force_refresh": req.force_refresh,
            },
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        try:
            with budget_manager.track_task(
                task_type="drilldown",
                label=f"信源深度钻取 · {event_id[:16]}",
                trigger_source="interactive",
                estimate=cost_est,
            ) as cost_session:
                res = drilldown_engine.run_drilldown(
                    event_id,
                    source_id=req.source_id or None,
                    focus_entities=req.focus_entities or None,
                    topic_override=req.topic_override,
                    lookback_days=req.lookback_days,
                    max_entities=req.max_entities,
                    enable_web_trace=req.enable_web_trace,
                    force_refresh=req.force_refresh,
                )
            res["llm_cost"] = cost_session.summarize(include_calls=True)
            return res
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StorageWriteLockError:
            raise
        except Exception as exc:
            logger.exception("Source drilldown failed for %s", event_id)
            raise HTTPException(status_code=500, detail=f"Source drilldown failed: {exc}") from exc

    @app.get("/api/events/{event_id}/drilldowns")
    def list_event_drilldowns(event_id: str, limit: int = 20) -> dict[str, Any]:
        items = drilldown_engine.list_drilldowns(event_id=event_id, limit=limit)
        return {"event_id": event_id, "total": len(items), "items": items}

    @app.get("/api/drilldowns")
    def list_all_drilldowns(limit: int = 30) -> dict[str, Any]:
        items = drilldown_engine.list_drilldowns(event_id=None, limit=limit)
        return {"total": len(items), "items": items}

    @app.get("/api/drilldowns/{drilldown_id}")
    def get_drilldown_report(drilldown_id: str) -> dict[str, Any]:
        report = drilldown_engine.get_drilldown(drilldown_id)
        if not report:
            raise HTTPException(status_code=404, detail=f"Drilldown '{drilldown_id}' not found")
        return report

    # -----------------------------------------------------------------------
    # 10. Non-Blocking Async Long-Running Job Framework (Refresh / Cluster / Drilldown)
    # -----------------------------------------------------------------------

    job_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="orange_async_job")
    jobs_lock = threading.Lock()
    jobs_store: dict[str, dict[str, Any]] = {}
    app.state.async_jobs = jobs_store

    def _serialize_job(rec: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
        started_mono = float(rec.get("_started_mono") or time.monotonic())
        ended_mono = rec.get("_ended_mono")
        elapsed = round(max(0.0, (float(ended_mono) if ended_mono is not None else time.monotonic()) - started_mono), 1)
        cost_session_ref = rec.get("_cost_session")
        live_cost_eur = cost_session_ref.actual_eur if cost_session_ref is not None else None
        live_calls = cost_session_ref.total_calls if cost_session_ref is not None else None
        out = {
            "job_id": rec["job_id"],
            "kind": rec["kind"],
            "label": rec["label"],
            "status": rec["status"],
            "stage": rec["stage"],
            "progress": rec["progress"],
            "created_at": rec["created_at"],
            "updated_at": rec["updated_at"],
            "elapsed_seconds": elapsed,
            "estimated_seconds": rec.get("estimated_seconds"),
            "estimated_cost_eur": rec.get("estimated_cost_eur"),
            "live_cost_eur": live_cost_eur,
            "live_calls": live_calls,
            "llm_cost": rec.get("llm_cost"),
            "meta": rec.get("meta") or {},
            "error": rec.get("error"),
            "error_status": rec.get("error_status"),
        }
        if include_result:
            out["result"] = rec.get("result")
        return out

    def _start_async_job(
        *,
        kind: str,
        label: str,
        initial_stage: str,
        estimated_seconds: int | None,
        runner: Any,
        meta: dict[str, Any] | None = None,
        cost_estimate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = f"job_{kind}_{uuid.uuid4().hex[:10]}"
        now_iso = utc_now_iso()
        est_cost = float((cost_estimate or {}).get("estimated_eur", 0.0))
        rec: dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "label": label,
            "status": "running",
            "stage": initial_stage,
            "progress": 10,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_started_mono": time.monotonic(),
            "_ended_mono": None,
            "_cost_session": None,
            "estimated_seconds": estimated_seconds,
            "estimated_cost_eur": est_cost,
            "llm_cost": None,
            "meta": meta or {},
            "result": None,
            "error": None,
            "error_status": None,
        }
        with jobs_lock:
            jobs_store[job_id] = rec
            if len(jobs_store) > 40:
                finished_keys = [
                    k for k, v in jobs_store.items() if v.get("status") != "running" and k != job_id
                ]
                for old_k in finished_keys[: max(0, len(jobs_store) - 30)]:
                    jobs_store.pop(old_k, None)

        def _set_stage(stage: str, progress: int) -> None:
            with jobs_lock:
                cur = jobs_store.get(job_id)
                if cur and cur["status"] == "running":
                    cur["stage"] = stage
                    cur["progress"] = max(0, min(99, int(progress)))
                    cur["updated_at"] = utc_now_iso()

        def _worker() -> None:
            cost_summary: dict[str, Any] | None = None
            try:
                with budget_manager.track_task(
                    task_type=kind,
                    label=label,
                    trigger_source="interactive",
                    estimate=cost_estimate,
                ) as cost_session:
                    with jobs_lock:
                        cur = jobs_store.get(job_id)
                        if cur:
                            cur["_cost_session"] = cost_session
                    res = runner(_set_stage)
                cost_summary = cost_session.summarize(include_calls=True)
                if isinstance(res, dict):
                    res["llm_cost"] = cost_summary
                with jobs_lock:
                    cur = jobs_store.get(job_id)
                    if cur:
                        cur["status"] = "completed"
                        cur["stage"] = "执行完成"
                        cur["progress"] = 100
                        cur["result"] = res
                        cur["llm_cost"] = cost_summary
                        cur["_cost_session"] = None
                        cur["updated_at"] = utc_now_iso()
                        cur["_ended_mono"] = time.monotonic()
            except StorageWriteLockError as exc:
                with jobs_lock:
                    cur = jobs_store.get(job_id)
                    if cur:
                        cur["status"] = "failed"
                        cur["stage"] = "云端写锁占用"
                        cur["error"] = str(exc)
                        cur["error_status"] = 409
                        cur["_cost_session"] = None
                        cur["updated_at"] = utc_now_iso()
                        cur["_ended_mono"] = time.monotonic()
            except LookupError as exc:
                with jobs_lock:
                    cur = jobs_store.get(job_id)
                    if cur:
                        cur["status"] = "failed"
                        cur["stage"] = "目标不存在"
                        cur["error"] = str(exc)
                        cur["error_status"] = 404
                        cur["_cost_session"] = None
                        cur["updated_at"] = utc_now_iso()
                        cur["_ended_mono"] = time.monotonic()
            except Exception as exc:
                logger.exception("Async job %s (%s) failed", job_id, kind)
                with jobs_lock:
                    cur = jobs_store.get(job_id)
                    if cur:
                        cur["status"] = "failed"
                        cur["stage"] = "执行失败"
                        cur["error"] = str(exc)
                        cur["error_status"] = 500
                        cur["_cost_session"] = None
                        cur["updated_at"] = utc_now_iso()
                        cur["_ended_mono"] = time.monotonic()

        job_pool.submit(_worker)
        return _serialize_job(rec, include_result=False)

    @app.get("/api/jobs")
    def list_async_jobs(limit: int = 15) -> dict[str, Any]:
        with jobs_lock:
            ordered = sorted(
                jobs_store.values(),
                key=lambda r: float(r.get("_started_mono") or 0.0),
                reverse=True,
            )[: max(1, min(40, int(limit)))]
            items = [_serialize_job(r, include_result=False) for r in ordered]
            running_count = sum(1 for r in jobs_store.values() if r.get("status") == "running")
        return {"running_count": running_count, "items": items}

    @app.get("/api/jobs/{job_id}")
    def get_async_job(job_id: str) -> dict[str, Any]:
        with jobs_lock:
            rec = jobs_store.get(job_id)
            if not rec:
                raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
            return _serialize_job(rec, include_result=True)

    @app.post("/api/refresh/async", status_code=202)
    def trigger_refresh_async(request: Request, payload: RefreshRequest | None = None) -> dict[str, Any]:
        req = payload or RefreshRequest()
        est = collector.estimate_scoped_refresh(
            scope_type=req.scope_type,
            bu=req.bu,
            sub_unit=req.sub_unit,
            watchlist_id=req.watchlist_id,
            keyword=req.keyword,
            custom_keywords=req.custom_keywords,
            extra_focus=req.extra_focus,
            lookback_days=req.lookback_days,
            include_default_queries=req.include_default_queries,
            dimensions=req.dimensions,
            source_name=req.source_name,
            source_channel=req.source_channel,
            date_filter=req.date_filter,
            only_multi_source=req.only_multi_source,
            only_pdf=req.only_pdf,
            event_ids=req.event_ids,
            matched_count=req.matched_count,
            fast_mode=req.fast_mode,
            skip_rss=req.skip_rss,
            skip_search=req.skip_search,
        )
        if not est.get("valid_scope"):
            raise HTTPException(status_code=400, detail=est.get("reason") or "未选定有效刷新范围，禁止全局刷新")
        if est.get("exceeds_limit") and not req.confirmed_over_limit:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"预计刷新耗时约 {est['estimated_seconds']} 秒（超过 2 分钟建议阈值），请缩小范围或确认后再执行。",
                    "estimate": est,
                },
            )
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "refresh",
            {**req.model_dump(), "scoped_estimate": est},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        scope_label = est.get("scope_label") or req.bu or "选定范围"
        est_sec = int(est.get("fast_mode_estimated_seconds") or est.get("estimated_seconds") or 45) if req.fast_mode else int(est.get("estimated_seconds") or 45)

        def _run_refresh(set_stage: Any) -> dict[str, Any]:
            set_stage(f"正在检索「{scope_label}」多引擎信源与语义去重...", 28)
            res = collector.run_scoped_refresh(
                scope_type=req.scope_type,
                bu=req.bu,
                sub_unit=req.sub_unit,
                watchlist_id=req.watchlist_id,
                keyword=req.keyword,
                custom_keywords=req.custom_keywords,
                extra_focus=req.extra_focus,
                lookback_days=req.lookback_days,
                include_default_queries=req.include_default_queries,
                dimensions=req.dimensions,
                source_name=req.source_name,
                source_channel=req.source_channel,
                date_filter=req.date_filter,
                only_multi_source=req.only_multi_source,
                only_pdf=req.only_pdf,
                event_ids=req.event_ids,
                matched_count=req.matched_count,
                fast_mode=req.fast_mode,
                skip_rss=req.skip_rss,
                skip_search=req.skip_search,
                max_runtime_seconds=210.0,
            )
            set_stage("定向刷新已完成，正在同步看板...", 96)
            return res

        return _start_async_job(
            kind="refresh",
            label=f"定向刷新 · {scope_label}",
            initial_stage=f"已启动「{scope_label}」定向采集任务...",
            estimated_seconds=est_sec,
            runner=_run_refresh,
            meta={"scope_label": scope_label, "fast_mode": bool(req.fast_mode)},
            cost_estimate=cost_est,
        )

    @app.post("/api/analytics/cluster/async", status_code=202)
    def trigger_clustering_async(request: Request, payload: ClusterRunRequest | None = None) -> dict[str, Any]:
        req = payload or ClusterRunRequest()
        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "cluster",
            {"months": req.months, "use_llm_insights": req.use_llm_insights},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        def _run_cluster(set_stage: Any) -> dict[str, Any]:
            set_stage(f"并发加载近 {req.months} 个月归档向量并执行 UMAP / HDBSCAN 聚类...", 32)
            res = cluster_engine.run_clustering(
                months=req.months,
                use_llm_insights=req.use_llm_insights,
            )
            set_stage("聚类报告与演进洞察已落盘", 96)
            return res

        return _start_async_job(
            kind="cluster",
            label=f"二次语义聚类 · 近 {req.months} 个月",
            initial_stage="准备加载历史向量矩阵...",
            estimated_seconds=25,
            runner=_run_cluster,
            meta={"months": req.months},
            cost_estimate=cost_est,
        )

    @app.post("/api/events/{event_id}/drilldown/async", status_code=202)
    def run_source_drilldown_async(
        event_id: str,
        request: Request,
        payload: DrilldownRunRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DrilldownRunRequest()
        ev = archive.find_event_by_id(event_id)
        if not ev:
            raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        ev_title = str(ev.get("title") or event_id)[:28]

        b_confirmed, b_token = _extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "drilldown",
            {
                "event_id": event_id,
                "focus_entities": req.focus_entities,
                "max_entities": req.max_entities,
                "force_refresh": req.force_refresh,
            },
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        def _run_dd(set_stage: Any) -> dict[str, Any]:
            set_stage("正在识别实体、检索一年归档与实时联网发声...", 30)
            res = drilldown_engine.run_drilldown(
                event_id,
                source_id=req.source_id or None,
                focus_entities=req.focus_entities or None,
                topic_override=req.topic_override,
                lookback_days=req.lookback_days,
                max_entities=req.max_entities,
                enable_web_trace=req.enable_web_trace,
                force_refresh=req.force_refresh,
            )
            set_stage("定向钻取报告已生成并归档", 96)
            return res

        return _start_async_job(
            kind="drilldown",
            label=f"信源深度钻取 · {ev_title}",
            initial_stage="已提交四步定向钻取任务...",
            estimated_seconds=35,
            runner=_run_dd,
            meta={"event_id": event_id, "event_title": ev.get("title") or event_id},
            cost_estimate=cost_est,
        )

    return app


app = create_app()
