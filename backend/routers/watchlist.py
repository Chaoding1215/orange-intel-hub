"""Watchlist 1-to-N clustering preview and watchlist CRUD / FSM routes."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from backend.collector import (
    archive_watchlist_item,
    enrich_watchlist_item,
    extend_watchlist_item,
    reactivate_watchlist_item,
    unfollow_watchlist_item,
)
from backend.config_utils import (
    load_watchlist,
    normalize_terminology,
    save_watchlist,
    short_hash,
    slugify,
    today_utc,
    utc_now_iso,
)
from backend.core.container import AppContainer, extract_budget_confirm
from backend.schemas.requests import (
    ArchiveWatchlistRequest,
    CreateWatchlistRequest,
    ExtendWatchlistRequest,
    WatchlistClusterPreviewRequest,
)
from backend.services.watchlist_cluster import discover_watchlist_cluster as _discover_watchlist_cluster

logger = logging.getLogger(__name__)


def build_watchlist_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    cfg = container.settings
    archive = container.archive
    llm = container.llm
    budget_manager = container.budget_manager

    @router.post("/api/watchlist/preview-cluster")
    def preview_watchlist_cluster(req: WatchlistClusterPreviewRequest, request: Request) -> dict[str, Any]:
        b_confirmed, b_token = extract_budget_confirm(request, req)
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
                taxonomy_registry=container.get_taxonomy_registry(),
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

    @router.post("/api/watchlist")
    def create_watchlist(req: CreateWatchlistRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
        title = req.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Watchlist title is required")

        registry = container.get_taxonomy_registry()
        norm_title = normalize_terminology(title, registry.terminology_map)
        bu = registry.normalize_bu(req.primary_bu)
        keywords = [k.strip() for k in req.keywords if k and k.strip()] or [norm_title]

        explicit_ids = list(
            dict.fromkeys(
                [str(eid).strip() for eid in (req.linked_event_ids or []) if str(eid).strip()]
                + ([req.linked_event_id.strip()] if req.linked_event_id and req.linked_event_id.strip() else [])
            )
        )

        cluster_info: dict[str, Any] | None = None
        if req.auto_cluster and not req.linked_event_ids:
            active_feed, active_embs = archive.load_active_feed()
            active_events = active_feed.get("events") or []
            if active_events:
                cluster_info = _discover_watchlist_cluster(
                    active_events=active_events,
                    active_embs=active_embs,
                    llm=llm,
                    taxonomy_registry=registry,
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

    @router.patch("/api/watchlist/{item_id}/extend")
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

    @router.post("/api/watchlist/{item_id}/unfollow")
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

    @router.post("/api/watchlist/{item_id}/archive")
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

    @router.post("/api/watchlist/{item_id}/reactivate")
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

    return router
