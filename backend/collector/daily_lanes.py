"""Lock-free daily search lanes: dimension daily supplementary queries & Round-2 agentic follow-up."""

from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.candidate_prep import prepare_candidate_for_ingest
from backend.collector.extractor import FollowupQueriesSchema
from backend.collector.quality_gate import _is_low_value_page, filter_candidates_by_semantic_cosine
from backend.collector.recall import RecallPipeline
from backend.config_utils import Settings, url_hash
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult

logger = logging.getLogger(__name__)


def collect_dimension_daily_candidates(
    *,
    recall: RecallPipeline,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    dimensions: list[dict[str, Any]],
    dim_anchor_texts: list[str],
    seen_hashes: set[str],
    effective_search_days: int,
    max_search_per_query: int,
    open_web_tavily_depth: str,
    eff_allow_grounding: bool,
    eff_noise_threshold: float,
    ref_date: date,
    bu_min_pub_date: date,
    existing_active_mat: Any,
    existing_active_events: list[dict[str, Any]],
    high_dup_official_only: bool,
    high_dup_sim_thresh: float,
    high_dup_text_thresh: float,
    block_stale_merge: bool,
    merge_min_pub_date: date | None,
    max_sources_per_card: int,
    opt_stats: dict[str, Any],
    errors: list[str],
    record_skip_action: Any,
) -> list[PendingIngestItem]:
    """Run lightweight daily supplementary queries for dimensions with `daily_search_enabled=True`."""
    dim_queries = registry.build_dimension_daily_queries(max_per_dim=2)
    opt_stats["dimension_daily_queries_count"] = len(dim_queries)
    if not dim_queries:
        return []

    dim_cands: list[SearchResult] = []
    for dq in dim_queries:
        try:
            dim_cands.extend(
                recall.web_search(
                    dq["q"],
                    max_results=max(2, min(4, max_search_per_query)),
                    days=effective_search_days,
                    language=dq.get("lang", "en"),
                    ensemble=True,
                    include_raw_content=True,
                    search_depth=open_web_tavily_depth,
                    allow_gemini_grounding=eff_allow_grounding,
                )
            )
        except Exception as exc:
            errors.append(f"Dimension daily query failed ({dq['dimension_code']}): {exc}")

    dim_unique: list[SearchResult] = []
    dim_local: set[str] = set()
    blocked = registry.quality_policy.get("blocked_domains")
    for sr in dim_cands:
        if not sr.url or _is_low_value_page(sr.url, sr.title, blocked_domains=blocked):
            continue
        uh = url_hash(sr.url)
        if uh in seen_hashes or uh in dim_local:
            continue
        dim_local.add(uh)
        dim_unique.append(sr)

    if not dim_unique:
        return []

    dim_unique = filter_candidates_by_semantic_cosine(
        dim_unique,
        llm_client=llm,
        registry=registry,
        dedup_similarity_threshold=settings.dedup_similarity_threshold,
        anchor_text=dim_anchor_texts[0] if dim_anchor_texts else "Orange Group strategic intelligence",
        extra_anchor_texts=dim_anchor_texts[1:],
        cosine_threshold=eff_noise_threshold,
        ref_date=ref_date,
        existing_active_mat=existing_active_mat,
        existing_active_events=existing_active_events,
        high_dup_official_only=high_dup_official_only,
        high_dup_similarity_threshold=high_dup_sim_thresh,
        block_stale_merge=block_stale_merge,
        merge_min_published_date=merge_min_pub_date,
        max_stale_age_days=effective_search_days,
        stats_bucket=opt_stats,
    )

    pending: list[PendingIngestItem] = []
    for sr in dim_unique[:6]:
        try:
            status, payload = prepare_candidate_for_ingest(
                recall=recall,
                llm_client=llm,
                registry=registry,
                title=sr.title,
                url=sr.url,
                snippet=sr.snippet,
                source_name=sr.source_name,
                published_at=sr.published_at,
                hint_bu=registry.default_bu,
                dimensions=dimensions,
                dedup_seen_hashes=seen_hashes,
                raw_content_hint=sr.raw_content,
                reference_date=ref_date,
                merge_min_published_date=merge_min_pub_date,
                min_published_date=bu_min_pub_date,
                high_dup_official_only=high_dup_official_only,
                high_dup_similarity_threshold=high_dup_sim_thresh,
                high_dup_text_overlap_threshold=high_dup_text_thresh,
                max_sources_per_card=max_sources_per_card,
                is_daily_refresh=True,
                search_provider=sr.provider,
            )
            if status == "pending":
                pending.append(payload)
            elif status == "skipped":
                record_skip_action(str(payload.get("action") or ""), payload)
        except Exception as exc:
            errors.append(f"Dimension candidate error ({sr.url}): {exc}")
    return pending


def collect_followup_candidates(
    *,
    recall: RecallPipeline,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    high_priority_seeds: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    dim_anchor_texts: list[str],
    seen_hashes: set[str],
    effective_search_days: int,
    open_web_tavily_depth: str,
    eff_allow_grounding: bool,
    eff_noise_threshold: float,
    ref_date: date,
    existing_active_mat: Any,
    existing_active_events: list[dict[str, Any]],
    high_dup_official_only: bool,
    high_dup_sim_thresh: float,
    high_dup_text_thresh: float,
    merge_min_pub_date: date | None,
    max_sources_per_card: int,
    opt_stats: dict[str, Any],
    errors: list[str],
    record_skip_action: Any,
) -> list[PendingIngestItem]:
    """Run Round-2 agentic follow-up search & candidate prep completely lock-free."""
    if not high_priority_seeds or not llm.has_gemini_key:
        return []

    seeds_summary = "\n".join(
        f"- [{ev['primary_bu']}][★{ev.get('importance', 3)}] {ev['title']} ({ev.get('title_original', '')})"
        for ev in high_priority_seeds[:3]
    )
    try:
        plan = llm.generate_json(
            (
                "以下是本轮 Orange Group 情报采集中发现的高优先度或重点热点线索：\n"
                f"{seeds_summary}\n\n"
                "请生成 2 条精准的跨语种/一手官方交叉验证跟进检索词（用于补充官方新闻稿、监管方回应或第二家权威媒体印证）。"
                "每条 query 简洁聚焦（6-10个词以内）。"
            ),
            response_schema=FollowupQueriesSchema,
            deep=False,
            temperature=0.2,
            purpose="followup_plan",
        )
        followup_queries = (plan.get("queries") or [])[:2]
    except Exception as exc:
        logger.warning("Round-2 follow-up query planning skipped: %s", exc)
        return []

    fu_min_pub_date = ref_date - timedelta(days=max(1, effective_search_days))
    followup_pending: list[PendingIngestItem] = []

    for fq in followup_queries:
        q_text = (fq.get("query") or "").strip()
        lang = (fq.get("language") or "en").strip().lower()
        bu_hint = registry.normalize_bu(fq.get("primary_bu"))
        if not q_text:
            continue
        try:
            sr_list = recall.web_search(
                q_text,
                max_results=3,
                days=effective_search_days,
                language=lang,
                ensemble=True,
                include_raw_content=True,
                search_depth=open_web_tavily_depth,
                allow_gemini_grounding=eff_allow_grounding,
            )
            if sr_list:
                sr_list = filter_candidates_by_semantic_cosine(
                    sr_list,
                    llm_client=llm,
                    registry=registry,
                    dedup_similarity_threshold=settings.dedup_similarity_threshold,
                    anchor_text=f"Orange Group follow-up query: {q_text}\n{seeds_summary}",
                    extra_anchor_texts=dim_anchor_texts,
                    cosine_threshold=eff_noise_threshold,
                    ref_date=ref_date,
                    existing_active_mat=existing_active_mat,
                    existing_active_events=existing_active_events,
                    high_dup_official_only=high_dup_official_only,
                    high_dup_similarity_threshold=high_dup_sim_thresh,
                    block_stale_merge=bool(merge_min_pub_date is not None),
                    merge_min_published_date=merge_min_pub_date,
                    max_stale_age_days=max(1, effective_search_days),
                    stats_bucket=opt_stats,
                )
            for sr in sr_list:
                status, payload = prepare_candidate_for_ingest(
                    recall=recall,
                    llm_client=llm,
                    registry=registry,
                    title=sr.title,
                    url=sr.url,
                    snippet=sr.snippet,
                    source_name=sr.source_name,
                    published_at=sr.published_at,
                    hint_bu=bu_hint,
                    dimensions=dimensions,
                    dedup_seen_hashes=seen_hashes,
                    raw_content_hint=sr.raw_content,
                    reference_date=ref_date,
                    merge_min_published_date=merge_min_pub_date,
                    min_published_date=fu_min_pub_date,
                    high_dup_official_only=high_dup_official_only,
                    high_dup_similarity_threshold=high_dup_sim_thresh,
                    high_dup_text_overlap_threshold=high_dup_text_thresh,
                    max_sources_per_card=max_sources_per_card,
                    is_daily_refresh=True,
                    search_provider=sr.provider,
                )
                if status == "pending":
                    followup_pending.append(payload)
                elif status == "skipped":
                    record_skip_action(str(payload.get("action") or ""), payload)
        except Exception as exc:
            errors.append(f"Follow-up search failed ({q_text}): {exc}")

    return followup_pending


def collect_watchlist_daily_candidates(
    *,
    recall: RecallPipeline,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    watchlist: list[dict[str, Any]],
    target_bu: str,
    dimensions: list[dict[str, Any]],
    dim_anchor_texts: list[str],
    seen_hashes: set[str],
    skip_search: bool,
    max_watchlist_results: int,
    effective_search_days: int,
    open_web_tavily_depth: str,
    eff_allow_grounding: bool,
    eff_noise_threshold: float,
    ref_date: date,
    wl_min_pub_date: date,
    existing_active_mat: Any,
    existing_active_events: list[dict[str, Any]],
    high_dup_official_only: bool,
    high_dup_sim_thresh: float,
    high_dup_text_thresh: float,
    block_stale_merge: bool,
    merge_min_pub_date: date | None,
    max_sources_per_card: int,
    opt_stats: dict[str, Any],
    errors: list[str],
    record_skip_action: Any,
    remaining_budget: Any,
    candidate_reserve: float,
) -> tuple[list[PendingIngestItem], set[str], bool]:
    """Run lock-free Watchlist search & candidate prep for daily refresh."""
    from backend.collector.quality_gate import build_watchlist_semantic_anchor

    pending: list[PendingIngestItem] = []
    checked_ids: set[str] = set()
    budget_exhausted = False
    blocked_domains = registry.quality_policy.get("blocked_domains")

    for wl in watchlist:
        if remaining_budget() <= candidate_reserve:
            budget_exhausted = True
            break
        if str(wl.get("status", "")).upper() == "ARCHIVED":
            continue
        if target_bu != "ALL" and wl.get("primary_bu") != target_bu:
            continue
        wid = wl["id"]
        checked_ids.add(wid)
        if skip_search:
            continue
        kws = wl.get("keywords") or [wl.get("title", "")]
        primary_query = " ".join(kws[:2]) if len(kws) >= 2 else kws[0]
        if "orange" not in primary_query.lower():
            primary_query = f"Orange {primary_query}"
        wl_lang = "fr" if wl.get("primary_bu") == "FRANCE" else ("es" if "españa" in wl.get("title", "").lower() else "en")
        try:
            results = recall.web_search(
                primary_query,
                max_results=max_watchlist_results,
                days=effective_search_days,
                language=wl_lang,
                ensemble=True,
                include_raw_content=True,
                search_depth=open_web_tavily_depth,
                allow_gemini_grounding=eff_allow_grounding,
            )
            wl_candidates: list[SearchResult] = []
            wl_local: set[str] = set()
            for sr in results:
                if not sr.url or _is_low_value_page(sr.url, sr.title, blocked_domains=blocked_domains):
                    continue
                uh = url_hash(sr.url)
                if uh in seen_hashes or uh in wl_local:
                    continue
                wl_local.add(uh)
                wl_candidates.append(sr)

            wl_candidates = filter_candidates_by_semantic_cosine(
                wl_candidates,
                llm_client=llm,
                registry=registry,
                dedup_similarity_threshold=settings.dedup_similarity_threshold,
                anchor_text=build_watchlist_semantic_anchor(wl),
                extra_anchor_texts=dim_anchor_texts,
                cosine_threshold=eff_noise_threshold,
                ref_date=ref_date,
                existing_active_mat=existing_active_mat,
                existing_active_events=existing_active_events,
                high_dup_official_only=high_dup_official_only,
                high_dup_similarity_threshold=high_dup_sim_thresh,
                block_stale_merge=block_stale_merge,
                merge_min_published_date=merge_min_pub_date,
                max_stale_age_days=effective_search_days,
                stats_bucket=opt_stats,
            )
            for sr in wl_candidates:
                if remaining_budget() <= candidate_reserve:
                    budget_exhausted = True
                    break
                try:
                    status, payload = prepare_candidate_for_ingest(
                        recall=recall,
                        llm_client=llm,
                        registry=registry,
                        title=sr.title,
                        url=sr.url,
                        snippet=sr.snippet,
                        source_name=sr.source_name,
                        published_at=sr.published_at,
                        hint_bu=wl.get("primary_bu", registry.default_bu),
                        dimensions=dimensions,
                        dedup_seen_hashes=seen_hashes,
                        raw_content_hint=sr.raw_content,
                        watchlist_item=wl,
                        reference_date=ref_date,
                        merge_min_published_date=merge_min_pub_date,
                        min_published_date=wl_min_pub_date,
                        high_dup_official_only=high_dup_official_only,
                        high_dup_similarity_threshold=high_dup_sim_thresh,
                        high_dup_text_overlap_threshold=high_dup_text_thresh,
                        max_sources_per_card=max_sources_per_card,
                        is_daily_refresh=True,
                        search_provider=sr.provider,
                        meta={"watchlist_id": wid},
                    )
                    if status == "pending":
                        pending.append(payload)
                    elif status == "skipped":
                        record_skip_action(str(payload.get("action") or ""), payload)
                except Exception as exc:
                    errors.append(f"Watchlist {wid} candidate error ({sr.url}): {exc}")
        except Exception as exc:
            errors.append(f"Watchlist {wid} search failed: {exc}")
        if budget_exhausted:
            break

    return pending, checked_ids, budget_exhausted


def run_daily_analysis_pregen(
    *,
    archive: Any,
    llm: Any,
    settings: Settings,
    active_events_list: list[dict[str, Any]],
    run_touched_ids: list[str],
    daily_refreshed_ids: list[str],
    pregen_tiered_enabled: bool,
    pregen_detail_min_imp: int,
    cost_degraded: bool,
    cost_hard_capped: bool,
    budget_sec: float | None,
    remaining_budget: float,
    errors: list[str],
) -> dict[str, Any]:
    """Run lock-free tiered dual-tab analysis pre-generation for daily active events."""
    analysis_pregen: dict[str, Any] = {
        "section": "tiered" if pregen_tiered_enabled else "all",
        "tiered_mode": pregen_tiered_enabled,
        "full_dual_targets_count": 0,
        "news_only_targets_count": 0,
        "attempted": 0,
        "generated": 0,
        "cache_hits": 0,
        "failed": 0,
        "skipped_budget": 0,
        "bundle_ready_count": 0,
        "elapsed_seconds": 0.0,
    }
    active_by_id = {str(ev.get("event_id") or ""): ev for ev in active_events_list if ev.get("event_id")}
    if cost_degraded:
        high_imp_ids = [
            str(ev.get("event_id") or "")
            for ev in active_events_list
            if ev.get("event_id") and int(ev.get("importance") or 0) >= pregen_detail_min_imp
        ]
        pregen_targets = list(dict.fromkeys([*run_touched_ids, *daily_refreshed_ids, *high_imp_ids]))[:12]
    else:
        all_active_ids = [str(ev.get("event_id") or "") for ev in active_events_list if ev.get("event_id")]
        pregen_targets = list(dict.fromkeys([*run_touched_ids, *daily_refreshed_ids, *all_active_ids]))

    section_by_eid: dict[str, str] | None = None
    if pregen_tiered_enabled and pregen_targets:
        priority_dual_ids = set(run_touched_ids) | set(daily_refreshed_ids)
        section_by_eid = {
            eid: (
                "all"
                if (eid in priority_dual_ids or int((active_by_id.get(eid) or {}).get("importance") or 0) >= pregen_detail_min_imp)
                else "news"
            )
            for eid in pregen_targets
        }

    if pregen_targets and not cost_hard_capped and (remaining_budget > 15.0 or not getattr(llm, "has_gemini_key", False)):
        try:
            from backend.event_analysis import pregenerate_event_analyses

            pregen_budget = 420.0 if budget_sec is None else min(180.0, max(15.0, remaining_budget - 10.0))
            analysis_pregen = pregenerate_event_analyses(
                archive,
                llm,
                settings,
                pregen_targets,
                section="all",
                section_by_event_id=section_by_eid,
                max_events=None,
                max_workers=2,
                budget_seconds=pregen_budget,
                rebuild_bundle=True,
            )
        except Exception as exc:
            logger.warning("Daily dual-tab analysis pre-generation failed: %s", exc)
            errors.append(f"analysis_pregen:{exc}")

    return analysis_pregen

