"""Lock-free daily intelligence collection pipeline orchestrator (<= 450 lines).

Composes `daily_bu_lane` and `daily_lanes` strictly OUTSIDE any `feed_archive` lock,
then commits batches via `ArchiveEngine.ingest_events_batch` (`ArchiveBatchWriter`).
"""

from __future__ import annotations

from datetime import date, timedelta
import logging
import math
import time
from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.daily_bu_lane import collect_bu_daily_candidates
from backend.collector.daily_lanes import (
    collect_dimension_daily_candidates,
    collect_followup_candidates,
)
from backend.collector.query_planner import load_daily_batch_policy, should_run_vendor_lane
from backend.collector.watchlist_fsm import (
    compute_lookback_hours,
    update_daily_refresh_batches,
    update_watchlist_after_check,
)
from backend.config_utils import (
    load_dimensions,
    load_watchlist,
    save_watchlist,
    today_utc,
    utc_now,
    utc_now_iso,
)
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger(__name__)


def run_daily_pipeline(
    collector: Any,
    *,
    bu_filter: str = "ALL",
    max_watchlist_results: int = 4,
    max_search_per_query: int = 3,
    max_candidates_per_bu: int = 8,
    enable_followup: bool = True,
    skip_rss: bool = False,
    skip_search: bool = False,
    reference_date: date | None = None,
    max_runtime_seconds: float | None = None,
    economy_mode: bool = False,
    noise_cosine_threshold: float | None = None,
    daily_search_days: int | None = None,
    allow_gemini_grounding: bool | None = None,
) -> dict[str, Any]:
    """Execute daily collection lock-free for network/LLM and commit via short-lock ArchiveBatchWriter."""
    from backend.budget_manager import get_active_cost_session

    cost_session = get_active_cost_session()
    run_started_mono = time.monotonic()
    budget_sec = float(max_runtime_seconds) if (max_runtime_seconds is not None and max_runtime_seconds > 0) else None
    budget_exhausted = False

    def _remaining_budget() -> float:
        return float("inf") if budget_sec is None else (budget_sec - (time.monotonic() - run_started_mono))

    def _cost_degraded() -> bool:
        return bool(economy_mode or (cost_session is not None and cost_session.should_downgrade_deep()))

    def _cost_hard_capped() -> bool:
        return bool(cost_session is not None and cost_session.is_hard_capped())

    settings = collector.settings
    archive = collector.archive
    llm = collector.llm
    recall = collector.recall

    batch_pol = load_daily_batch_policy(settings, archive, llm)
    cfg_search_days = max(1, min(7, int(daily_search_days if daily_search_days is not None else batch_pol.get("daily_search_days", 1))))
    eff_noise_threshold = max(
        0.0,
        min(0.95, float(noise_cosine_threshold if noise_cosine_threshold is not None else batch_pol.get("daily_noise_cosine_threshold", 0.55))),
    )
    block_stale_merge = bool(batch_pol.get("daily_block_stale_merge", True))
    high_dup_official_only = bool(batch_pol.get("daily_high_dup_official_only", True))
    high_dup_sim_thresh = float(batch_pol.get("daily_high_dup_similarity_threshold", 0.90))
    high_dup_text_thresh = float(batch_pol.get("daily_high_dup_text_overlap_threshold", 0.72))
    max_sources_per_card = int(batch_pol.get("daily_max_sources_per_card", 5))
    deep_min_importance = int(batch_pol.get("daily_resynthesis_deep_min_importance", 4))
    open_web_tavily_depth = (
        "basic"
        if (economy_mode or str(batch_pol.get("daily_tavily_open_web_depth") or "basic").lower() == "basic")
        else "advanced"
    )
    vendor_lane_schedule = str(batch_pol.get("daily_vendor_lane_schedule") or "alternate_days").strip().lower()
    pregen_tiered_enabled = bool(batch_pol.get("daily_pregen_tiered_enabled", True))
    pregen_detail_min_imp = int(batch_pol.get("daily_pregen_detail_min_importance", 4))
    eff_allow_grounding = (
        bool(allow_gemini_grounding)
        if allow_gemini_grounding is not None
        else bool(batch_pol.get("daily_allow_gemini_grounding", False))
    )

    if economy_mode:
        max_candidates_per_bu = min(max_candidates_per_bu, 6)
        enable_followup = False

    candidate_reserve = min(45.0, budget_sec * 0.25) if budget_sec is not None else 0.0
    followup_reserve = min(75.0, budget_sec * 0.35) if budget_sec is not None else 0.0
    tail_enrich_reserve = min(55.0, budget_sec * 0.30) if budget_sec is not None else 0.0

    # Lock-free snapshot reads
    ref_date = reference_date or today_utc()
    now_dt = utc_now()
    state = archive.load_state()
    if hasattr(llm, "sync_serpapi_usage"):
        llm.sync_serpapi_usage(state.get("serpapi_usage"))
    window_hours = compute_lookback_hours(state, now=now_dt, max_hours=72)
    lookback_days = max(1, math.ceil(window_hours / 24.0))
    is_missed_run_recovery = bool(state.get("last_run_at")) and window_hours > 30
    recovery_days = min(3, max(1, lookback_days)) if is_missed_run_recovery else 1
    effective_search_days = min(3, max(cfg_search_days, recovery_days)) if is_missed_run_recovery else cfg_search_days
    merge_min_pub_date = (ref_date - timedelta(days=max(0, recovery_days - 1))) if block_stale_merge else None
    run_vendor_lane = should_run_vendor_lane(vendor_lane_schedule, ref_date, missed_run_recovery=is_missed_run_recovery)
    vendor_search_days = (
        max(effective_search_days, 4)
        if vendor_lane_schedule == "weekly"
        else (max(effective_search_days, 2) if vendor_lane_schedule == "alternate_days" else effective_search_days)
    )
    cutoff_dt = now_dt - timedelta(hours=min(window_hours, effective_search_days * 24 + 6))

    try:
        existing_feed_snapshot, existing_active_mat = archive.load_active_feed(include_embeddings=True)
        existing_active_events = list(existing_feed_snapshot.get("events") or [])
    except Exception:
        existing_active_events, existing_active_mat = [], None

    dimensions = load_dimensions(settings, storage=archive.storage)
    registry = TaxonomyRegistry(collector.taxonomy, dimensions)
    dim_anchor_texts = [txt for _, txt in registry.build_dimension_semantic_anchors()]
    watchlist = load_watchlist(settings, storage=archive.storage)
    dedup_index = archive.load_url_dedup_index()
    seen_hashes: set[str] = set(dedup_index.keys())

    wl_min_pub_date = ref_date - timedelta(days=max(1, effective_search_days))
    bu_max_stale_days = max(effective_search_days, vendor_search_days if run_vendor_lane else effective_search_days)
    bu_min_pub_date = ref_date - timedelta(days=max(1, bu_max_stale_days))

    opt_stats: dict[str, Any] = {
        "search_days": effective_search_days,
        "missed_run_recovery": is_missed_run_recovery,
        "merge_min_published_date": merge_min_pub_date.isoformat() if merge_min_pub_date else None,
        "min_published_date": bu_min_pub_date.isoformat(),
        "allow_gemini_grounding": eff_allow_grounding,
        "vendor_lane_schedule": vendor_lane_schedule,
        "vendor_lane_executed": bool(run_vendor_lane and not skip_search),
        "pregen_tiered_enabled": pregen_tiered_enabled,
        "pregen_detail_min_importance": pregen_detail_min_imp,
        "noise_cosine_threshold": round(eff_noise_threshold, 3),
        "block_stale_merge": block_stale_merge,
        "high_dup_official_only": high_dup_official_only,
        "high_dup_similarity_threshold": round(high_dup_sim_thresh, 3),
        "max_sources_per_card": max_sources_per_card,
        "tavily_open_web_depth": open_web_tavily_depth,
        "dimension_daily_queries_count": 0,
        "noise_filtered_count": 0,
        "stale_pre_filtered_count": 0,
        "stale_post_filtered_count": 0,
        "pre_dup_filtered_count": 0,
        "skipped_stale_merge_count": 0,
        "skipped_redundant_non_official_count": 0,
        "skipped_source_cap_count": 0,
        "noise_filtered_samples": [],
    }

    def _record_skip_action(act: str, res_obj: dict[str, Any] | None = None) -> None:
        if act == "skipped_stale_candidate":
            stage = str((res_obj or {}).get("stage") or "")
            k = "stale_pre_filtered_count" if stage == "post_fetch" else "stale_post_filtered_count"
            opt_stats[k] = int(opt_stats.get(k, 0)) + 1
        elif act in ("skipped_stale_merge", "skipped_redundant_non_official", "skipped_source_cap"):
            k = f"{act}_count"
            opt_stats[k] = int(opt_stats.get(k, 0)) + 1

    target_bu = bu_filter.upper() if bu_filter else "ALL"
    all_bus = registry.ordered_bu_codes
    selected_bus = all_bus if target_bu == "ALL" else [b for b in all_bus if b == target_bu]

    pending_round1: list[PendingIngestItem] = []
    inserted_events: list[dict[str, Any]] = []
    merged_events: list[dict[str, Any]] = []
    bu_breakdown: dict[str, int] = {b: 0 for b in all_bus}
    errors: list[str] = []
    hits_by_watchlist: dict[str, list[str]] = {}
    checked_watchlist_ids: set[str] = set()

    # STEP 1 (Lock-Free): Watchlist search & prep
    from backend.collector.daily_lanes import collect_watchlist_daily_candidates

    wl_pending, checked_watchlist_ids, wl_budget_hit = collect_watchlist_daily_candidates(
        recall=recall,
        llm=llm,
        settings=settings,
        registry=registry,
        watchlist=watchlist,
        target_bu=target_bu,
        dimensions=dimensions,
        dim_anchor_texts=dim_anchor_texts,
        seen_hashes=seen_hashes,
        skip_search=skip_search,
        max_watchlist_results=max_watchlist_results,
        effective_search_days=effective_search_days,
        open_web_tavily_depth=open_web_tavily_depth,
        eff_allow_grounding=eff_allow_grounding,
        eff_noise_threshold=eff_noise_threshold,
        ref_date=ref_date,
        wl_min_pub_date=wl_min_pub_date,
        existing_active_mat=existing_active_mat,
        existing_active_events=existing_active_events,
        high_dup_official_only=high_dup_official_only,
        high_dup_sim_thresh=high_dup_sim_thresh,
        high_dup_text_thresh=high_dup_text_thresh,
        block_stale_merge=block_stale_merge,
        merge_min_pub_date=merge_min_pub_date,
        max_sources_per_card=max_sources_per_card,
        opt_stats=opt_stats,
        errors=errors,
        record_skip_action=_record_skip_action,
        remaining_budget=_remaining_budget,
        candidate_reserve=candidate_reserve,
    )
    pending_round1.extend(wl_pending)
    budget_exhausted = budget_exhausted or wl_budget_hit

    # STEP 2 (Lock-Free): Multi-BU Three-Lane Search + RSS Fusion
    bu_pending, bu_budget_hit = collect_bu_daily_candidates(
        recall=recall,
        llm=llm,
        settings=settings,
        registry=registry,
        selected_bus=selected_bus,
        dimensions=dimensions,
        dim_anchor_texts=dim_anchor_texts,
        seen_hashes=seen_hashes,
        skip_search=skip_search,
        skip_rss=skip_rss,
        run_vendor_lane=run_vendor_lane,
        effective_search_days=effective_search_days,
        vendor_search_days=vendor_search_days,
        bu_max_stale_days=bu_max_stale_days,
        max_search_per_query=max_search_per_query,
        max_candidates_per_bu=max_candidates_per_bu,
        open_web_tavily_depth=open_web_tavily_depth,
        eff_allow_grounding=eff_allow_grounding,
        eff_noise_threshold=eff_noise_threshold,
        ref_date=ref_date,
        cutoff_dt=cutoff_dt,
        bu_min_pub_date=bu_min_pub_date,
        existing_active_mat=existing_active_mat,
        existing_active_events=existing_active_events,
        high_dup_official_only=high_dup_official_only,
        high_dup_sim_thresh=high_dup_sim_thresh,
        high_dup_text_thresh=high_dup_text_thresh,
        block_stale_merge=block_stale_merge,
        merge_min_pub_date=merge_min_pub_date,
        max_sources_per_card=max_sources_per_card,
        opt_stats=opt_stats,
        errors=errors,
        record_skip_action=_record_skip_action,
        remaining_budget=_remaining_budget,
        candidate_reserve=candidate_reserve,
    )
    pending_round1.extend(bu_pending)
    budget_exhausted = budget_exhausted or bu_budget_hit

    # STEP 2.2 (Lock-Free): Dynamic Dimension Daily Queries (`daily_search_enabled=True`)
    if not skip_search and not budget_exhausted and _remaining_budget() > candidate_reserve:
        pending_round1.extend(
            collect_dimension_daily_candidates(
                recall=recall,
                llm=llm,
                settings=settings,
                registry=registry,
                dimensions=dimensions,
                dim_anchor_texts=dim_anchor_texts,
                seen_hashes=seen_hashes,
                effective_search_days=effective_search_days,
                max_search_per_query=max_search_per_query,
                open_web_tavily_depth=open_web_tavily_depth,
                eff_allow_grounding=eff_allow_grounding,
                eff_noise_threshold=eff_noise_threshold,
                ref_date=ref_date,
                bu_min_pub_date=bu_min_pub_date,
                existing_active_mat=existing_active_mat,
                existing_active_events=existing_active_events,
                high_dup_official_only=high_dup_official_only,
                high_dup_sim_thresh=high_dup_sim_thresh,
                high_dup_text_thresh=high_dup_text_thresh,
                block_stale_merge=block_stale_merge,
                merge_min_pub_date=merge_min_pub_date,
                max_sources_per_card=max_sources_per_card,
                opt_stats=opt_stats,
                errors=errors,
                record_skip_action=_record_skip_action,
            )
        )

    # COMMIT PHASE 1 (Short `feed_archive` lock via ArchiveBatchWriter)
    def _apply_batch_results(batch_results: list[dict[str, Any]]) -> int:
        hits = 0
        for res in batch_results:
            act = str(res.get("action") or "")
            wid = (res.get("meta") or {}).get("watchlist_id")
            if act == "inserted":
                ev = res["event"]
                inserted_events.append(ev)
                bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                if wid:
                    hits_by_watchlist.setdefault(str(wid), []).append(ev["event_id"])
                hits += 1
            elif act == "merged":
                ev = res["event"]
                merged_events.append(ev)
                if wid:
                    hits_by_watchlist.setdefault(str(wid), []).append(ev["event_id"])
                hits += 1
            elif act in ("skipped_stale_merge", "skipped_redundant_non_official", "skipped_source_cap"):
                _record_skip_action(act, res)
        return hits

    if pending_round1:
        _apply_batch_results(
            archive.ingest_events_batch(pending_round1, reference_date=ref_date, owner="collector.daily.round1")
        )

    # Watchlist state update under independent `config` lock
    updated_watchlist, watchlist_hits, expired_ids = update_watchlist_after_check(
        watchlist,
        hits_by_watchlist,
        checked_ids=checked_watchlist_ids,
        reference_date=ref_date,
        expire_days=settings.watchlist_expire_days,
    )
    save_watchlist(settings, updated_watchlist, storage=archive.storage)

    # STEP 2.5 (Lock-Free -> Short-Lock Batch): Round-2 Follow-up Fan-out
    followup_hits = 0
    if enable_followup and not skip_search:
        if _remaining_budget() <= followup_reserve or _cost_degraded() or _cost_hard_capped():
            budget_exhausted = True
        else:
            high_priority_seeds = sorted(
                [
                    e
                    for e in inserted_events
                    if (int(e.get("importance", 0)) >= 4 or e.get("watchlist_id"))
                    and not registry.is_primary_authority_channel(e.get("source_channel"))
                ],
                key=lambda e: (int(e.get("importance", 0)), bool(e.get("watchlist_id"))),
                reverse=True,
            )
            fu_pending = collect_followup_candidates(
                recall=recall,
                llm=llm,
                settings=settings,
                registry=registry,
                high_priority_seeds=high_priority_seeds,
                dimensions=dimensions,
                dim_anchor_texts=dim_anchor_texts,
                seen_hashes=seen_hashes,
                effective_search_days=effective_search_days,
                open_web_tavily_depth=open_web_tavily_depth,
                eff_allow_grounding=eff_allow_grounding,
                eff_noise_threshold=eff_noise_threshold,
                ref_date=ref_date,
                existing_active_mat=existing_active_mat,
                existing_active_events=existing_active_events,
                high_dup_official_only=high_dup_official_only,
                high_dup_sim_thresh=high_dup_sim_thresh,
                high_dup_text_thresh=high_dup_text_thresh,
                merge_min_pub_date=merge_min_pub_date,
                max_sources_per_card=max_sources_per_card,
                opt_stats=opt_stats,
                errors=errors,
                record_skip_action=_record_skip_action,
            )
            if fu_pending:
                followup_hits = _apply_batch_results(
                    archive.ingest_events_batch(fu_pending, reference_date=ref_date, owner="collector.daily.followup")
                )

    inserted_ids = list(dict.fromkeys(str(ev["event_id"]) for ev in inserted_events if ev.get("event_id")))
    inserted_id_set = set(inserted_ids)
    merged_ids = list(
        dict.fromkeys(str(ev["event_id"]) for ev in merged_events if ev.get("event_id") and str(ev["event_id"]) not in inserted_id_set)
    )
    run_touched_ids = list(dict.fromkeys([*inserted_ids, *merged_ids]))

    # STEP 3: Incremental lock-free enrichment + short-lock finalize
    if run_touched_ids:
        if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
            collector.localize_archive_to_chinese(months=1, batch_size=8)
        else:
            budget_exhausted = True
        if llm.has_gemini_key:
            if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
                collector.audit_and_enrich_archive(months=1, batch_size=6)
            else:
                budget_exhausted = True
            if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
                collector.cross_link_and_resynthesize(
                    months=1,
                    max_sources_per_card=max_sources_per_card,
                    consolidate=False,
                    max_resynthesize_per_run=4,
                    target_event_ids=set(run_touched_ids),
                    skip_cross_link_phase=True,
                    deep_min_importance=deep_min_importance,
                    economy_mode=_cost_degraded(),
                )
            else:
                budget_exhausted = True

    with archive.storage.write_lock(owner="collector.daily.finalize", domain="feed_archive", ttl_seconds=90):
        active_payload = archive.rebuild_active_feed(reference_date=ref_date)
        latest_wl = load_watchlist(settings, storage=archive.storage)
        auto_arc = archive.run_auto_archive(latest_wl, reference_date=ref_date)
        if auto_arc.get("archived_watchlists_count", 0) > 0:
            save_watchlist(settings, latest_wl, storage=archive.storage)
        if auto_arc.get("archived_events_count", 0) > 0 or auto_arc.get("archived_watchlists_count", 0) > 0:
            active_payload, _ = archive.load_active_feed(include_embeddings=False)

    now_iso = utc_now_iso()
    serpapi_usage = llm.get_serpapi_usage() if hasattr(llm, "get_serpapi_usage") else state.get("serpapi_usage")
    run_date = ref_date.isoformat() if ref_date else now_iso[:10]
    daily_refresh_batches, daily_refreshed_ids, daily_content_date = update_daily_refresh_batches(
        state,
        run_date=run_date,
        run_touched_ids=run_touched_ids,
        inserted_event_ids=inserted_ids,
        merged_event_ids=merged_ids,
    )
    latest_batch = daily_refresh_batches[0] if daily_refresh_batches else {}
    daily_inserted_ids = list(latest_batch.get("inserted_event_ids") or [])
    daily_merged_ids = list(latest_batch.get("merged_event_ids") or [])

    # STEP 3.8 (Lock-Free): Tiered dual-tab analysis pre-generation
    from backend.collector.daily_lanes import run_daily_analysis_pregen

    analysis_pregen = run_daily_analysis_pregen(
        archive=archive,
        llm=llm,
        settings=settings,
        active_events_list=list(active_payload.get("events") or []),
        run_touched_ids=run_touched_ids,
        daily_refreshed_ids=daily_refreshed_ids,
        pregen_tiered_enabled=pregen_tiered_enabled,
        pregen_detail_min_imp=pregen_detail_min_imp,
        cost_degraded=_cost_degraded(),
        cost_hard_capped=_cost_hard_capped(),
        budget_sec=budget_sec,
        remaining_budget=_remaining_budget(),
        errors=errors,
    )

    elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
    cost_capped_flag = _cost_hard_capped()
    cost_degraded_flag = _cost_degraded()
    opt_stats["inserted_count"] = len(inserted_ids)
    opt_stats["merged_count"] = len(merged_ids)
    new_state = {
        "last_run_at": now_iso,
        "last_mode": "daily",
        "last_bu_filter": target_bu,
        "last_daily_run_at": now_iso,
        "last_daily_content_date": daily_content_date,
        "last_daily_refreshed_event_ids": daily_refreshed_ids[:50],
        "last_daily_inserted_event_ids": daily_inserted_ids[:50],
        "last_daily_merged_event_ids": daily_merged_ids[:50],
        "daily_refresh_batches": daily_refresh_batches,
        "last_refreshed_event_ids": run_touched_ids[:50],
        "last_daily_optimization_stats": opt_stats,
        "last_news_pregen": analysis_pregen,
        "last_analysis_pregen": analysis_pregen,
        "last_search_provider": getattr(llm, "search_provider_name", "unknown"),
        "last_window_hours": window_hours,
        "last_new_events_count": len(inserted_events),
        "last_merged_events_count": len(merged_events),
        "last_followup_hits_count": followup_hits,
        "last_bu_breakdown": bu_breakdown,
        "last_watchlist_hits": watchlist_hits,
        "last_expired_watchlist_ids": expired_ids,
        "last_auto_archive_at": now_iso,
        "last_auto_archived_events_count": auto_arc.get("archived_events_count", 0),
        "last_auto_archived_watchlists_count": auto_arc.get("archived_watchlists_count", 0),
        "total_active_30d": active_payload["total"],
        "active_14d_count": active_payload["active_count"],
        "cooling_30d_count": active_payload["cooling_count"],
        "last_elapsed_seconds": elapsed_seconds,
        "last_budget_exhausted": budget_exhausted or cost_capped_flag,
        "last_budget_capped": cost_capped_flag,
        "last_economy_mode": cost_degraded_flag,
        "serpapi_usage": serpapi_usage,
        "last_errors": errors[:20],
    }
    with archive.storage.write_lock(owner="collector.daily.save_state", domain="feed_archive", ttl_seconds=60):
        archive.save_state(new_state)

    return {
        "status": "ok",
        "search_provider": new_state["last_search_provider"],
        "window_hours": window_hours,
        "new_events_count": len(inserted_events),
        "merged_events_count": len(merged_events),
        "followup_hits_count": followup_hits,
        "bu_breakdown": bu_breakdown,
        "watchlist_hits": watchlist_hits,
        "expired_watchlist_ids": expired_ids,
        "auto_archive": auto_arc,
        "news_pregen": analysis_pregen,
        "analysis_pregen": analysis_pregen,
        "total_active_30d": active_payload["total"],
        "elapsed_seconds": elapsed_seconds,
        "budget_exhausted": budget_exhausted or cost_capped_flag,
        "budget_capped": cost_capped_flag,
        "economy_mode": cost_degraded_flag,
        "serpapi_usage": serpapi_usage,
        "daily_content_date": daily_content_date,
        "daily_refreshed_event_ids": daily_refreshed_ids[:50],
        "daily_inserted_event_ids": daily_inserted_ids[:50],
        "daily_merged_event_ids": daily_merged_ids[:50],
        "optimization_stats": opt_stats,
        "errors": errors,
        "state": new_state,
    }
