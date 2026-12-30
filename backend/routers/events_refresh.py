"""Synchronous refresh, event inspection/analysis/markdown, and manual/auto archive routes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from backend.collector import archive_watchlist_item, enrich_watchlist_item
from backend.config_utils import load_dimensions, load_watchlist, save_watchlist
from backend.core.container import AppContainer, extract_budget_confirm
from backend.schemas.requests import (
    AutoArchiveSweepRequest,
    BatchArchiveEventsRequest,
    ManualArchiveEventRequest,
    RefreshRequest,
)
from backend.storage.base import StorageWriteLockError

logger = logging.getLogger(__name__)


def build_events_refresh_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    cfg = container.settings
    archive = container.archive
    llm = container.llm
    collector = container.collector
    budget_manager = container.budget_manager
    context_loader = container.context_loader

    @router.post("/api/refresh/estimate")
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

    @router.post("/api/refresh")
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
        b_confirmed, b_token = extract_budget_confirm(request, req)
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

    @router.get("/api/events/{event_id}")
    def get_event_detail(event_id: str) -> dict[str, Any]:
        loaded = context_loader.load_events_by_ids([event_id], include_archived=True)
        event = loaded.get(event_id) or archive.find_event_by_id(event_id)
        if not event:
            raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
        return {
            "event_id": event_id,
            "event": event,
            "dimensions": load_dimensions(cfg),
            "storage_backend": archive.storage.backend_name,
        }

    @router.get("/api/analysis/bundle")
    def get_active_analysis_bundle(fresh: bool = False) -> dict[str, Any]:
        from backend.event_analysis import load_analysis_bundle_30d

        if fresh:
            archive.storage.invalidate_cache(clear_ids=False)
        bundle = load_analysis_bundle_30d(archive, cfg, llm, force_reload=fresh)
        return {
            "status": "ok",
            "storage_backend": archive.storage.backend_name,
            **bundle,
        }

    @router.get("/api/events/{event_id}/analysis")
    def get_event_adaptive_analysis(
        event_id: str,
        request: Request,
        section: str = "all",
        force: bool = False,
    ) -> dict[str, Any]:
        from backend.event_analysis import build_event_analysis

        b_confirmed, b_token = extract_budget_confirm(request)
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

    @router.get("/api/events/{event_id}/markdown")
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

    @router.post("/api/events/{event_id}/archive")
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

    @router.post("/api/events/batch-archive")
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
            loaded_events = context_loader.load_events_by_ids(target_ids, include_archived=True)

            referenced_wl_ids: set[str] = set()
            for eid in target_ids:
                ev = loaded_events.get(eid)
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

    @router.post("/api/archive/auto-sweep")
    def trigger_auto_archive_sweep(payload: AutoArchiveSweepRequest | None = None) -> dict[str, Any]:
        req = payload or AutoArchiveSweepRequest()
        days = req.auto_archive_days if req.auto_archive_days is not None else cfg.auto_archive_days
        with archive.storage.write_lock(owner="api.auto_archive_sweep", ttl_seconds=300, wait_timeout_seconds=30.0):
            watchlist = load_watchlist(cfg)
            result = archive.run_auto_archive(watchlist, auto_archive_days=days)
            if result.get("archived_watchlists_count", 0) > 0:
                save_watchlist(cfg, watchlist)
            return {"status": "ok", **result}

    return router
