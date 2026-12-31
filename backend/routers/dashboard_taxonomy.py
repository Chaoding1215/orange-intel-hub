"""Dashboard snapshot, 3-axis taxonomy SSOT metadata, and custom dimension endpoints."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import os
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.archive_engine import compute_event_source_date_span
from backend.collector import enrich_watchlist_item
from backend.config_utils import (
    load_dimensions,
    load_taxonomy,
    load_watchlist,
    save_dimensions,
    slugify,
    today_utc,
)
from backend.core.container import AppContainer, extract_budget_confirm
from backend.core.task_runner import compute_task_fingerprint
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.schemas.requests import (
    DimensionAnalyzeRequest,
    DimensionCreateRequest,
    DimensionReclassifyRequest,
)
from backend.services.dimension_analyzer import analyze_dimension_overlap_service


def _resolve_daily_refresh_meta(
    state: dict[str, Any],
    active_events_list: list[dict[str, Any]],
    active_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    server_today = today_utc().isoformat()
    daily_batches: list[dict[str, Any]] = []
    raw_batches = state.get("daily_refresh_batches")
    if isinstance(raw_batches, list):
        by_date: dict[str, dict[str, list[str]]] = {}
        for entry in raw_batches:
            if not isinstance(entry, dict):
                continue
            d = str(entry.get("date") or "")[:10]
            ids = [str(eid) for eid in (entry.get("event_ids") or []) if str(eid) in active_by_id]
            ins_ids = [str(eid) for eid in (entry.get("inserted_event_ids") or []) if str(eid) in active_by_id]
            mrg_ids = [str(eid) for eid in (entry.get("merged_event_ids") or []) if str(eid) in active_by_id]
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
            dict.fromkeys(str(eid) for eid in (state.get("last_daily_refreshed_event_ids") or []) if str(eid) in active_by_id)
        )
        legacy_ins = list(
            dict.fromkeys(str(eid) for eid in (state.get("last_daily_inserted_event_ids") or []) if str(eid) in active_by_id)
        )
        legacy_mrg = list(
            dict.fromkeys(str(eid) for eid in (state.get("last_daily_merged_event_ids") or []) if str(eid) in active_by_id)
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
        str(eid) for eid in (state.get("last_refreshed_event_ids") or []) if str(eid) in active_by_id
    ]
    for item in (state.get("last_added_sources") or []):
        eid = str((item or {}).get("event_id") or "")
        if eid and eid in active_by_id and eid not in recent_refreshed_ids:
            recent_refreshed_ids.append(eid)

    updated_event_ids = list(dict.fromkeys(recent_refreshed_ids + daily_refreshed_ids))
    return {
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
    }


def build_dashboard_taxonomy_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    cfg = container.settings
    archive = container.archive
    llm = container.llm
    cluster_engine = container.cluster_engine
    budget_manager = container.budget_manager

    @router.get("/api/taxonomy/meta")
    def get_taxonomy_meta(fresh: bool = False) -> dict[str, Any]:
        if fresh:
            archive.storage.invalidate_cache(clear_ids=False)
        registry = container.get_taxonomy_registry(refresh=True)
        return registry.to_meta_payload()

    @router.get("/api/dashboard")
    def get_dashboard(fresh: bool = False) -> dict[str, Any]:
        if fresh:
            archive.storage.invalidate_cache(clear_ids=False)
            from backend.services.event_analysis import clear_analysis_mem_cache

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

        registry = TaxonomyRegistry(taxonomy=taxonomy, dimensions=dimensions)
        archive.taxonomy_registry = registry
        container.collector.registry = registry
        container.collector.recall.registry = registry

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

        for ev in active_events_list:
            earliest_d, latest_d = compute_event_source_date_span(ev)
            ev["earliest_source_date"] = earliest_d
            ev["latest_source_date"] = latest_d

        daily_refresh_meta = _resolve_daily_refresh_meta(state, active_events_list, active_by_id)

        return {
            "active_30d": active_feed,
            "dimensions": dimensions,
            "taxonomy": taxonomy,
            "taxonomy_meta": registry.to_meta_payload(),
            "watchlist": enriched_watchlist,
            "watchlist_groups": {
                "front_screen": front_watchlist,
                "expired_sink": expired_watchlist,
                "archived": archived_watchlist,
            },
            "state": state,
            "daily_refresh_meta": daily_refresh_meta,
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

    @router.post("/api/dimensions/analyze")
    def analyze_dimension_overlap(req: DimensionAnalyzeRequest, request: Request) -> dict[str, Any]:
        dimensions = load_dimensions(cfg)
        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "dimension_analyze",
            {"dimension_count": len(dimensions)},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        cost_stack = contextlib.ExitStack()
        cost_session = cost_stack.enter_context(
            budget_manager.track_task(
                task_type="dimension_analyze",
                label=f"维度重叠分析 · {(req.label or '')[:18]}",
                trigger_source="interactive",
                estimate=cost_est,
            )
        )
        try:
            return analyze_dimension_overlap_service(
                req,
                dimensions=dimensions,
                archive=archive,
                llm=llm,
                cost_session=cost_session,
            )
        finally:
            cost_stack.close()

    @router.post("/api/dimensions")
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

            new_dim: dict[str, Any] = {
                "code": raw_code,
                "label": req.label.strip(),
                "description": req.description.strip(),
                "keywords": [k.strip() for k in req.keywords if k and k.strip()],
                "is_custom": True,
                "is_default_fallback": bool(req.is_default_fallback),
                "daily_search_enabled": bool(req.daily_search_enabled),
                "daily_query_templates": [q.strip() for q in req.daily_query_templates if q and q.strip()],
                "badge_token": req.badge_token.strip() or f"dim-{raw_code.lower().replace('_', '-')}",
            }
            dimensions.append(new_dim)
            save_dimensions(cfg, dimensions)
            container.get_taxonomy_registry(refresh=True)
            return {"dimension": new_dim, "dimensions": dimensions}

    @router.post("/api/dimensions/reclassify")
    def reclassify_dimensions(
        request: Request,
        payload: DimensionReclassifyRequest | None = None,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        req = payload or DimensionReclassifyRequest()
        norm_codes = sorted({str(c).strip().upper() for c in (req.dimension_codes or []) if str(c).strip()})
        registry = container.get_taxonomy_registry(refresh=True)
        unknown = [c for c in norm_codes if c not in registry.dimension_codes]
        if unknown:
            raise HTTPException(status_code=400, detail=f"Unknown dimension codes: {', '.join(unknown)}")

        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "dimension_reclassify",
            {
                "months": req.months,
                "dimension_codes": norm_codes,
                "batch_size": req.batch_size,
                "dry_run": req.dry_run,
            },
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        scope_tag = ",".join(norm_codes[:3]) if norm_codes else "全维度"

        if async_mode:
            fp = compute_task_fingerprint(
                "dimension_reclassify",
                {
                    "months": req.months,
                    "dimension_codes": norm_codes,
                    "similarity_threshold": round(float(req.similarity_threshold), 4),
                    "batch_size": req.batch_size,
                    "dry_run": bool(req.dry_run),
                },
            )

            def _run_reclassify(set_stage: Any) -> dict[str, Any]:
                return container.dimension_retagger.reclassify(
                    months=req.months,
                    dimension_codes=norm_codes or None,
                    similarity_threshold=req.similarity_threshold,
                    batch_size=req.batch_size,
                    dry_run=req.dry_run,
                    progress_cb=set_stage,
                )

            return container.task_runner.submit_async(
                kind="dimension_reclassify",
                label=f"存量维度回填 · {scope_tag}（近 {req.months} 月）",
                initial_stage="已启动零重抓两阶段存量维度回填任务...",
                estimated_seconds=20,
                runner=_run_reclassify,
                meta={"months": req.months, "dimension_codes": norm_codes, "dry_run": bool(req.dry_run)},
                cost_estimate=cost_est,
                fingerprint=fp,
            )

        with budget_manager.track_task(
            task_type="dimension_reclassify",
            label=f"存量维度回填 · {scope_tag}（近 {req.months} 月）",
            trigger_source="interactive",
            estimate=cost_est,
        ) as cost_session:
            res = container.dimension_retagger.reclassify(
                months=req.months,
                dimension_codes=norm_codes or None,
                similarity_threshold=req.similarity_threshold,
                batch_size=req.batch_size,
                dry_run=req.dry_run,
            )
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    return router
