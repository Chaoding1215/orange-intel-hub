"""Lock-free scoped refresh runner (watchlist, sub-unit, filtered subset, or BU with focus overrides).

All external search, article fetching, LLM extraction, and embedding computation run OUTSIDE any
cloud write lock; final persistence uses `ArchiveEngine.ingest_events_batch` (`ArchiveBatchWriter`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import re
import time
from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.candidate_prep import prepare_candidate_for_ingest
from backend.collector.query_planner import (
    build_extra_focus_queries,
    estimate_scoped_refresh,
    load_daily_batch_policy,
)
from backend.collector.watchlist_fsm import compute_lookback_hours, update_watchlist_after_check
from backend.config_utils import (
    load_dimensions,
    load_watchlist,
    parse_iso_date,
    save_watchlist,
    url_hash,
    utc_now_iso,
)
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult

logger = logging.getLogger(__name__)


def run_scoped_refresh_pipeline(
    collector: Any,
    *,
    scope_type: str = "",
    bu: str = "ALL",
    sub_unit: str | None = None,
    watchlist_id: str | None = None,
    keyword: str | None = None,
    custom_keywords: list[str] | None = None,
    extra_focus: str | None = None,
    lookback_days: int | None = None,
    include_default_queries: bool = False,
    dimensions: list[str] | None = None,
    source_name: str | None = None,
    source_channel: str | None = None,
    date_filter: str | None = None,
    only_multi_source: bool = False,
    only_pdf: bool = False,
    event_ids: list[str] | None = None,
    matched_count: int = 0,
    fast_mode: bool = False,
    skip_rss: bool = False,
    skip_search: bool = False,
    max_runtime_seconds: float | None = None,
) -> dict[str, Any]:
    """Execute targeted scoped refresh strictly lock-free for network/LLM, committing via ArchiveBatchWriter."""
    settings = collector.settings
    archive = collector.archive
    llm = collector.llm
    recall = collector.recall
    all_dims = load_dimensions(settings, storage=archive.storage)
    registry = TaxonomyRegistry(collector.taxonomy, all_dims)

    est = estimate_scoped_refresh(
        settings=settings,
        archive=archive,
        llm=llm,
        registry=registry,
        scope_type=scope_type,
        bu=bu,
        sub_unit=sub_unit,
        watchlist_id=watchlist_id,
        keyword=keyword,
        custom_keywords=custom_keywords,
        extra_focus=extra_focus,
        lookback_days=lookback_days,
        include_default_queries=include_default_queries,
        dimensions=dimensions,
        source_name=source_name,
        source_channel=source_channel,
        date_filter=date_filter,
        only_multi_source=only_multi_source,
        only_pdf=only_pdf,
        event_ids=event_ids,
        matched_count=matched_count,
        fast_mode=fast_mode,
        skip_rss=skip_rss,
        skip_search=skip_search,
    )
    if not est.get("valid_scope"):
        raise RuntimeError(est.get("reason") or "未选定有效刷新范围")

    resolved_type = est["scope_type"]
    batch_pol = load_daily_batch_policy(settings, archive, llm)
    interactive_allow_grounding = bool(
        batch_pol.get(
            "interactive_allow_gemini_grounding",
            getattr(settings, "interactive_allow_gemini_grounding", True),
        )
    )
    has_user_overrides = bool(
        [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
        or str(extra_focus or "").strip()
        or (lookback_days is not None and int(lookback_days) != 7)
        or bool(include_default_queries)
    )

    if resolved_type == "bu" and not has_user_overrides:
        res = collector.run_daily(
            bu_filter=est["bu"],
            skip_rss=bool(skip_rss or fast_mode),
            skip_search=bool(skip_search),
            enable_followup=not fast_mode,
            max_candidates_per_bu=6 if fast_mode else 10,
            max_runtime_seconds=max_runtime_seconds,
            allow_gemini_grounding=interactive_allow_grounding,
        )
        res.update(
            {
                "scope_type": "bu",
                "scope_label": est["scope_label"],
                "sub_unit": est.get("sub_unit"),
                "sub_unit_label": est.get("sub_unit_label", ""),
                "applied_keywords": est.get("applied_keywords", []),
                "extra_focus": est.get("extra_focus", ""),
                "lookback_days": est.get("lookback_days", 7),
                "include_default_queries": bool(include_default_queries),
                "focus_only_mode": False,
                "executed_queries": [q["q"] for q in (est.get("queries_preview") or [])],
                "added_sources": [],
                "estimated_seconds": est["estimated_seconds"],
            }
        )
        return res

    run_started_mono = time.monotonic()
    budget_sec = float(max_runtime_seconds) if (max_runtime_seconds is not None and max_runtime_seconds > 0) else None
    budget_exhausted = False

    def _remaining_budget() -> float:
        return float("inf") if budget_sec is None else (budget_sec - (time.monotonic() - run_started_mono))

    candidate_reserve = min(45.0, budget_sec * 0.25) if budget_sec is not None else 0.0
    tail_enrich_reserve = min(55.0, budget_sec * 0.30) if budget_sec is not None else 0.0

    now_dt = datetime.now(timezone.utc)
    ref_date = now_dt.date()
    state = archive.load_state()
    if hasattr(llm, "sync_serpapi_usage"):
        llm.sync_serpapi_usage(state.get("serpapi_usage"))
    window_hours = compute_lookback_hours(state, now=now_dt, max_hours=72)
    default_lookback_days = max(7, math.ceil(window_hours / 24.0))
    effective_lookback_days = max(1, min(365, int(lookback_days))) if lookback_days else default_lookback_days

    cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
    cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
    focus_only_mode = bool(cleaned_extra_focus and not include_default_queries and not cleaned_custom_kws)

    watchlist = load_watchlist(settings, storage=archive.storage)
    dedup_index = archive.load_url_dedup_index()
    seen_hashes: set[str] = set(dedup_index.keys())

    all_bus = registry.ordered_bu_codes
    pending_items: list[PendingIngestItem] = []
    inserted_events: list[dict[str, Any]] = []
    merged_events: list[dict[str, Any]] = []
    added_sources: list[dict[str, Any]] = []
    bu_breakdown: dict[str, int] = {b: 0 for b in all_bus}
    errors: list[str] = []
    watchlist_hits: list[dict[str, Any]] = []
    expired_ids: list[str] = []
    executed_queries: list[str] = []
    wl_target_id: str | None = None

    def _record_added_source(action: str, ev: dict[str, Any], sr: SearchResult) -> None:
        u_hash = url_hash(sr.url)
        matched_src = next(
            (s for s in (ev.get("sources") or []) if s.get("url_hash") == u_hash or (s.get("original_url") and s.get("original_url") == sr.url)),
            None,
        )
        src_id = (matched_src or {}).get("source_id") or archive.make_source_id(u_hash)
        src_name = (matched_src or {}).get("source_name") or sr.source_name or ev.get("source_name") or "Web Source"
        src_channel = (
            (matched_src or {}).get("source_channel")
            or ev.get("source_channel")
            or registry.infer_source_channel(sr.url, src_name)
        )
        pub_date_str = str(ev.get("published_date") or "")
        try:
            pub_d = parse_iso_date(pub_date_str or sr.published_at)
            in_active = (ref_date - pub_d).days <= settings.active_window_days
        except Exception:
            in_active = True
        added_sources.append(
            {
                "action": action,
                "event_id": ev.get("event_id", ""),
                "event_title": ev.get("title") or sr.title,
                "primary_bu": ev.get("primary_bu", registry.default_bu),
                "source_id": src_id,
                "source_name": src_name,
                "source_channel": src_channel,
                "original_url": sr.url,
                "published_date": pub_date_str,
                "published_at": sr.published_at or ev.get("published_at") or "",
                "in_active_30d": in_active,
            }
        )

    # Phase 1 (Lock-Free): Search, fetch, quality gate, extract & embed
    if resolved_type == "watchlist":
        wl = next((w for w in watchlist if w.get("id") == watchlist_id), None)
        if not wl:
            raise RuntimeError(f"Watchlist item '{watchlist_id}' not found")
        wid = wl["id"]
        wl_target_id = wid
        eff_kws = cleaned_custom_kws or (wl.get("keywords") or [wl.get("title", "")])
        primary_query = " ".join(eff_kws[:2]) if len(eff_kws) >= 2 else eff_kws[0]
        if "orange" not in primary_query.lower():
            primary_query = f"Orange {primary_query}"
        wl_lang = "fr" if wl.get("primary_bu") == "FRANCE" else ("es" if "españa" in wl.get("title", "").lower() else "en")

        wl_queries: list[dict[str, str]] = []
        if cleaned_extra_focus:
            wl_queries.extend(
                build_extra_focus_queries(llm, cleaned_extra_focus, anchor=str(wl.get("title") or "Orange"), lang=wl_lang, expand_with_llm=True)
            )
        if not focus_only_mode:
            wl_queries.append({"q": primary_query, "lang": wl_lang})

        if not skip_search:
            for q_obj in wl_queries:
                executed_queries.append(q_obj["q"])
                try:
                    results = recall.web_search(
                        q_obj["q"],
                        max_results=6 if len(wl_queries) <= 2 else 5,
                        days=effective_lookback_days,
                        language=q_obj.get("lang", wl_lang),
                        ensemble=True,
                        include_raw_content=True,
                        allow_gemini_grounding=interactive_allow_grounding,
                    )
                    for sr in results:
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
                                dimensions=all_dims,
                                dedup_seen_hashes=seen_hashes,
                                raw_content_hint=sr.raw_content,
                                watchlist_item=wl,
                                meta={"sr": sr, "watchlist_id": wid},
                            )
                            if status == "pending":
                                pending_items.append(payload)
                        except Exception as exc:
                            errors.append(f"Watchlist {wid} candidate error ({sr.url}): {exc}")
                except Exception as exc:
                    errors.append(f"Watchlist {wid} search failed ({q_obj['q']}): {exc}")
    else:
        from backend.collector.scoped_lanes import collect_scoped_subset_candidates

        sub_pending, sub_budget_hit = collect_scoped_subset_candidates(
            settings=settings,
            archive=archive,
            llm=llm,
            recall=recall,
            registry=registry,
            est=est,
            sub_unit=est.get("sub_unit"),
            keyword=keyword,
            custom_keywords=custom_keywords,
            extra_focus=extra_focus,
            include_default_queries=include_default_queries,
            dimensions=dimensions,
            all_dims=all_dims,
            source_name=source_name,
            event_ids=event_ids,
            cleaned_custom_kws=cleaned_custom_kws,
            cleaned_extra_focus=cleaned_extra_focus,
            effective_lookback_days=effective_lookback_days,
            fast_mode=fast_mode,
            skip_search=skip_search,
            interactive_allow_grounding=interactive_allow_grounding,
            seen_hashes=seen_hashes,
            executed_queries=executed_queries,
            errors=errors,
            remaining_budget=_remaining_budget,
            candidate_reserve=candidate_reserve,
        )
        pending_items.extend(sub_pending)
        budget_exhausted = budget_exhausted or sub_budget_hit

    # Phase 2 (Short `feed_archive` lock via ArchiveBatchWriter)
    hits_by_wl: dict[str, list[str]] = {}
    if pending_items:
        batch_results = archive.ingest_events_batch(
            pending_items,
            reference_date=ref_date,
            owner=f"collector.scoped.{resolved_type}",
        )
        for res in batch_results:
            act = res.get("action")
            ev = res.get("event")
            meta = res.get("meta") or {}
            sr_obj = meta.get("sr")
            wid = meta.get("watchlist_id")
            if act == "inserted" and ev:
                inserted_events.append(ev)
                bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                if wid:
                    hits_by_wl.setdefault(str(wid), []).append(ev["event_id"])
                if sr_obj is not None:
                    _record_added_source("inserted", ev, sr_obj)
            elif act == "merged" and ev:
                merged_events.append(ev)
                if wid:
                    hits_by_wl.setdefault(str(wid), []).append(ev["event_id"])
                if sr_obj is not None:
                    _record_added_source("merged", ev, sr_obj)

    if wl_target_id is not None:
        updated_wl, watchlist_hits, expired_ids = update_watchlist_after_check(
            watchlist,
            hits_by_wl,
            checked_ids={wl_target_id},
            reference_date=ref_date,
            expire_days=settings.watchlist_expire_days,
        )
        save_watchlist(settings, updated_wl, storage=archive.storage)

    # Phase 3 (Lock-free enrichment + short-lock active feed rebuild)
    if inserted_events or merged_events:
        enrich_months = 1
        for ev in inserted_events + merged_events:
            try:
                pd = parse_iso_date(ev.get("published_date") or ev.get("published_at"))
                month_diff = (ref_date.year - pd.year) * 12 + (ref_date.month - pd.month) + 1
                if month_diff > enrich_months:
                    enrich_months = min(12, month_diff)
            except Exception:
                pass
        if _remaining_budget() > tail_enrich_reserve:
            collector.localize_archive_to_chinese(months=enrich_months, batch_size=8)
        else:
            budget_exhausted = True
        if llm.has_gemini_key and not fast_mode:
            if _remaining_budget() > tail_enrich_reserve:
                collector.audit_and_enrich_archive(months=enrich_months, batch_size=6)
            else:
                budget_exhausted = True
            if _remaining_budget() > tail_enrich_reserve:
                touched_ids = {str(e.get("event_id")) for e in (inserted_events + merged_events) if e.get("event_id")}
                collector.cross_link_and_resynthesize(
                    months=enrich_months,
                    max_resynthesize_per_run=2,
                    target_event_ids=touched_ids,
                )
            else:
                budget_exhausted = True
        with archive.storage.write_lock(owner="collector.scoped.rebuild", domain="feed_archive", ttl_seconds=60):
            active_payload = archive.rebuild_active_feed(reference_date=ref_date)

        active_by_id = {e.get("event_id"): e for e in (active_payload.get("events") or []) if e.get("event_id")}
        month_cache: dict[str, dict[str, dict[str, Any]]] = {}
        for item in added_sources:
            eid = item.get("event_id") or ""
            latest_ev = active_by_id.get(eid)
            if latest_ev is not None:
                item["event_title"] = latest_ev.get("title") or item["event_title"]
                item["in_active_30d"] = True
            else:
                item["in_active_30d"] = False
                ym = str(item.get("published_date") or "")[:7]
                if len(ym) == 7:
                    if ym not in month_cache:
                        month_cache[ym] = {str(e["event_id"]): e for e in archive.read_month_events(ym) if e.get("event_id")}
                    hist_ev = month_cache[ym].get(eid)
                    if hist_ev:
                        item["event_title"] = hist_ev.get("title") or item["event_title"]
    else:
        active_payload, _ = archive.load_active_feed(include_embeddings=False)

    serpapi_usage = llm.get_serpapi_usage() if hasattr(llm, "get_serpapi_usage") else state.get("serpapi_usage")
    scoped_touched_ids = list(dict.fromkeys(str(ev["event_id"]) for ev in (inserted_events + merged_events) if ev.get("event_id")))
    scoped_pregen: dict[str, Any] = {
        "section": "all",
        "attempted": 0,
        "generated": 0,
        "cache_hits": 0,
        "failed": 0,
        "skipped_budget": 0,
        "bundle_ready_count": 0,
        "elapsed_seconds": 0.0,
    }
    if scoped_touched_ids and (_remaining_budget() > 12.0 or not getattr(llm, "has_gemini_key", False)):
        try:
            from backend.event_analysis import pregenerate_event_analyses

            scoped_budget = 60.0 if budget_sec is None else min(60.0, max(10.0, _remaining_budget() - 5.0))
            scoped_pregen = pregenerate_event_analyses(
                archive,
                llm,
                settings,
                scoped_touched_ids,
                section="all",
                max_events=len(scoped_touched_ids),
                max_workers=2,
                budget_seconds=scoped_budget,
                rebuild_bundle=True,
            )
        except Exception as exc:
            logger.warning("Scoped refresh analysis pre-generation failed: %s", exc)
            errors.append(f"analysis_pregen:{exc}")

    elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
    new_state = dict(state)
    new_state.update(
        {
            "last_run_at": utc_now_iso(),
            "last_mode": f"scoped:{resolved_type}",
            "last_bu_filter": est["bu"],
            "last_sub_unit": est.get("sub_unit"),
            "last_scope_label": est["scope_label"],
            "last_extra_focus": cleaned_extra_focus,
            "last_lookback_days": effective_lookback_days,
            "last_include_default_queries": bool(include_default_queries),
            "last_executed_queries": executed_queries,
            "last_added_sources": added_sources[:30],
            "last_refreshed_event_ids": scoped_touched_ids[:50] if scoped_touched_ids else (state.get("last_refreshed_event_ids") or []),
            "last_analysis_pregen": scoped_pregen if scoped_touched_ids else state.get("last_analysis_pregen"),
            "last_search_provider": getattr(llm, "search_provider_name", "unknown"),
            "last_window_hours": window_hours,
            "last_new_events_count": len(inserted_events),
            "last_merged_events_count": len(merged_events),
            "last_bu_breakdown": bu_breakdown,
            "last_watchlist_hits": watchlist_hits,
            "total_active_30d": active_payload.get("total", len(active_payload.get("events") or [])),
            "last_elapsed_seconds": elapsed_seconds,
            "last_budget_exhausted": budget_exhausted,
            "serpapi_usage": serpapi_usage,
            "last_errors": errors[:20],
        }
    )
    with archive.storage.write_lock(owner="collector.scoped.save_state", domain="feed_archive", ttl_seconds=60):
        archive.save_state(new_state)

    return {
        "status": "ok",
        "scope_type": resolved_type,
        "scope_label": est["scope_label"],
        "sub_unit": est.get("sub_unit"),
        "sub_unit_label": est.get("sub_unit_label", ""),
        "applied_keywords": est.get("applied_keywords", []),
        "extra_focus": cleaned_extra_focus,
        "lookback_days": effective_lookback_days,
        "include_default_queries": bool(include_default_queries),
        "focus_only_mode": focus_only_mode,
        "executed_queries": executed_queries,
        "added_sources": added_sources,
        "analysis_pregen": scoped_pregen,
        "estimated_seconds": est["estimated_seconds"],
        "elapsed_seconds": elapsed_seconds,
        "budget_exhausted": budget_exhausted,
        "serpapi_usage": serpapi_usage,
        "search_provider": new_state["last_search_provider"],
        "window_hours": window_hours,
        "new_events_count": len(inserted_events),
        "merged_events_count": len(merged_events),
        "followup_hits_count": 0,
        "bu_breakdown": bu_breakdown,
        "watchlist_hits": watchlist_hits,
        "expired_watchlist_ids": expired_ids,
        "total_active_30d": new_state["total_active_30d"],
        "errors": errors,
        "state": new_state,
    }
