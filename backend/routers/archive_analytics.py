"""Historical archive query, brief export, clustering, resynthesis, and source drilldown routes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.core.container import AppContainer, extract_budget_confirm
from backend.schemas.requests import (
    ArchiveQueryRequest,
    ClusterRunRequest,
    DrilldownEntitiesRequest,
    DrilldownRunRequest,
    ExportBriefRequest,
)
from backend.storage.base import StorageWriteLockError

logger = logging.getLogger(__name__)


def build_archive_analytics_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    archive = container.archive
    collector = container.collector
    cluster_engine = container.cluster_engine
    drilldown_engine = container.drilldown_engine
    budget_manager = container.budget_manager

    # -----------------------------------------------------------------------
    # Historical Archive Query (Month-Pruned Hybrid Recall) & Brief Export
    # -----------------------------------------------------------------------

    @router.post("/api/archive/query")
    def query_archive(req: ArchiveQueryRequest, request: Request) -> dict[str, Any]:
        if req.semantic_query and req.semantic_query.strip():
            b_confirmed, b_token = extract_budget_confirm(request, req)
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

    @router.post("/api/archive/export-brief")
    def export_archive_brief(req: ExportBriefRequest, request: Request) -> dict[str, Any]:
        if not req.event_ids:
            raise HTTPException(status_code=400, detail="Select at least one event_id to export.")
        b_confirmed, b_token = extract_budget_confirm(request, req)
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
    # Secondary Clustering Analytics & Lock-Free Resynthesis
    # -----------------------------------------------------------------------

    @router.post("/api/analytics/cluster")
    def trigger_clustering(request: Request, payload: ClusterRunRequest | None = None) -> dict[str, Any]:
        req = payload or ClusterRunRequest()
        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = budget_manager.enforce_confirmation_gate(
            "cluster",
            {
                "months": req.months,
                "use_llm_insights": req.use_llm_insights,
                "force_refresh": req.force_refresh,
                "dimension_lens_alpha": req.dimension_lens_alpha,
            },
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
                force_refresh=req.force_refresh,
                dimension_lens_alpha=req.dimension_lens_alpha,
            )
        res["llm_cost"] = cost_session.summarize(include_calls=True)
        return res

    @router.get("/api/sources")
    def get_sources_registry() -> dict[str, Any]:
        return archive.load_sources_registry()

    @router.post("/api/analytics/resynthesize")
    def trigger_resynthesize(request: Request) -> dict[str, Any]:
        b_confirmed, b_token = extract_budget_confirm(request)
        cost_est = budget_manager.enforce_confirmation_gate(
            "resynthesize",
            {"months": 3},
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        # LLM resynthesis runs lock-free; short locks are acquired internally only for batch persistence.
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
    # Targeted Active Source Drill-Down
    # -----------------------------------------------------------------------

    @router.post("/api/events/{event_id}/drilldown/entities")
    def extract_drilldown_entities(
        event_id: str,
        request: Request,
        payload: DrilldownEntitiesRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DrilldownEntitiesRequest()
        b_confirmed, b_token = extract_budget_confirm(request, req)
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

    @router.post("/api/events/{event_id}/drilldown")
    def run_source_drilldown(
        event_id: str,
        request: Request,
        payload: DrilldownRunRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DrilldownRunRequest()
        b_confirmed, b_token = extract_budget_confirm(request, req)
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

    @router.get("/api/events/{event_id}/drilldowns")
    def list_event_drilldowns(event_id: str, limit: int = 20) -> dict[str, Any]:
        items = drilldown_engine.list_drilldowns(event_id=event_id, limit=limit)
        return {"event_id": event_id, "total": len(items), "items": items}

    @router.get("/api/drilldowns")
    def list_all_drilldowns(limit: int = 30) -> dict[str, Any]:
        items = drilldown_engine.list_drilldowns(event_id=None, limit=limit)
        return {"total": len(items), "items": items}

    @router.get("/api/drilldowns/{drilldown_id}")
    def get_drilldown_report(drilldown_id: str) -> dict[str, Any]:
        report = drilldown_engine.get_drilldown(drilldown_id)
        if not report:
            raise HTTPException(status_code=404, detail=f"Drilldown '{drilldown_id}' not found")
        return report

    return router
