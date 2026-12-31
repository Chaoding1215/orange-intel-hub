"""Budget telemetry/policy routes and TaskRunner-backed persistent async job routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.core.container import AppContainer, extract_budget_confirm
from backend.core.task_runner import compute_task_fingerprint
from backend.schemas.requests import (
    BudgetEstimateRequest,
    BudgetPolicyUpdateRequest,
    ClusterRunRequest,
    DimensionReclassifyRequest,
    DrilldownRunRequest,
    RefreshRequest,
)


def build_budget_jobs_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    archive = container.archive
    collector = container.collector
    cluster_engine = container.cluster_engine
    drilldown_engine = container.drilldown_engine
    dimension_retagger = container.dimension_retagger
    budget_manager = container.budget_manager
    task_runner = container.task_runner

    # -----------------------------------------------------------------------
    # Budget Management & Cost Telemetry
    # -----------------------------------------------------------------------

    @router.post("/api/budget/estimate")
    def estimate_llm_budget(req: BudgetEstimateRequest) -> dict[str, Any]:
        return budget_manager.estimate_task(req.task_type, req.params, include_budget_context=True)

    @router.get("/api/budget/summary")
    def get_llm_budget_summary(recent_limit: int = 25) -> dict[str, Any]:
        return budget_manager.get_summary(include_recent=True, recent_limit=max(1, min(100, int(recent_limit))))

    @router.get("/api/budget/ledger")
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

    @router.get("/api/budget/policy")
    def get_llm_budget_policy() -> dict[str, Any]:
        return budget_manager.load_policy(force_reload=True)

    @router.put("/api/budget/policy")
    def update_llm_budget_policy(req: BudgetPolicyUpdateRequest) -> dict[str, Any]:
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        updated = budget_manager.save_policy(patch)
        return {"status": "ok", "policy": updated}

    # -----------------------------------------------------------------------
    # Unified Persistent Async Job Endpoints (TaskRunner)
    # -----------------------------------------------------------------------

    @router.get("/api/jobs")
    def list_async_jobs(limit: int = 15) -> dict[str, Any]:
        return task_runner.list_jobs(limit=limit)

    @router.get("/api/jobs/{job_id}")
    def get_async_job(job_id: str) -> dict[str, Any]:
        job = task_runner.get_job(job_id, include_result=True)
        if not job:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        return job

    @router.post("/api/refresh/async", status_code=202)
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
        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = task_runner.enforce_budget(
            task_type="refresh",
            params={**req.model_dump(), "scoped_estimate": est},
            mode="interactive",
            confirmed=b_confirmed,
            confirm_token=b_token,
        )

        scope_label = est.get("scope_label") or req.bu or "选定范围"
        est_sec = (
            int(est.get("fast_mode_estimated_seconds") or est.get("estimated_seconds") or 45)
            if req.fast_mode
            else int(est.get("estimated_seconds") or 45)
        )
        fp = compute_task_fingerprint(
            "refresh",
            {
                "scope_type": req.scope_type,
                "bu": req.bu,
                "sub_unit": req.sub_unit,
                "watchlist_id": req.watchlist_id,
                "keyword": req.keyword,
                "custom_keywords": req.custom_keywords,
                "extra_focus": req.extra_focus,
                "lookback_days": req.lookback_days,
                "dimensions": req.dimensions,
                "source_channel": req.source_channel,
                "fast_mode": req.fast_mode,
            },
        )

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

        return task_runner.submit_async(
            kind="refresh",
            label=f"定向刷新 · {scope_label}",
            initial_stage=f"已启动「{scope_label}」定向采集任务...",
            estimated_seconds=est_sec,
            runner=_run_refresh,
            meta={"scope_label": scope_label, "fast_mode": bool(req.fast_mode)},
            cost_estimate=cost_est,
            fingerprint=fp,
        )

    @router.post("/api/analytics/cluster/async", status_code=202)
    def trigger_clustering_async(request: Request, payload: ClusterRunRequest | None = None) -> dict[str, Any]:
        req = payload or ClusterRunRequest()
        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = task_runner.enforce_budget(
            task_type="cluster",
            params={
                "months": req.months,
                "use_llm_insights": req.use_llm_insights,
                "force_refresh": req.force_refresh,
                "dimension_lens_alpha": req.dimension_lens_alpha,
            },
            mode="interactive",
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        fp = compute_task_fingerprint(
            "cluster",
            {
                "months": req.months,
                "use_llm_insights": req.use_llm_insights,
                "force_refresh": req.force_refresh,
                "dimension_lens_alpha": round(float(req.dimension_lens_alpha), 4),
            },
        )

        def _run_cluster(set_stage: Any) -> dict[str, Any]:
            set_stage(f"锁外加载近 {req.months} 个月归档向量并执行增量语义聚类...", 32)
            res = cluster_engine.run_clustering(
                months=req.months,
                use_llm_insights=req.use_llm_insights,
                force_refresh=req.force_refresh,
                dimension_lens_alpha=req.dimension_lens_alpha,
            )
            set_stage("聚类报告与演进洞察已落盘", 96)
            return res

        return task_runner.submit_async(
            kind="cluster",
            label=f"二次语义聚类 · 近 {req.months} 个月",
            initial_stage="准备加载历史向量矩阵...",
            estimated_seconds=25,
            runner=_run_cluster,
            meta={
                "months": req.months,
                "force_refresh": bool(req.force_refresh),
                "dimension_lens_alpha": float(req.dimension_lens_alpha),
            },
            cost_estimate=cost_est,
            fingerprint=fp,
        )

    @router.post("/api/dimensions/reclassify/async", status_code=202)
    def trigger_dimension_reclassify_async(
        request: Request,
        payload: DimensionReclassifyRequest | None = None,
    ) -> dict[str, Any]:
        req = payload or DimensionReclassifyRequest()
        norm_codes = sorted({str(c).strip().upper() for c in (req.dimension_codes or []) if str(c).strip()})
        registry = container.get_taxonomy_registry(refresh=True)
        unknown = [c for c in norm_codes if c not in registry.dimension_codes]
        if unknown:
            raise HTTPException(status_code=400, detail=f"Unknown dimension codes: {', '.join(unknown)}")

        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = task_runner.enforce_budget(
            task_type="dimension_reclassify",
            params={
                "months": req.months,
                "dimension_codes": norm_codes,
                "batch_size": req.batch_size,
                "dry_run": req.dry_run,
            },
            mode="interactive",
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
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
        scope_tag = ",".join(norm_codes[:3]) if norm_codes else "全维度"

        def _run_reclassify(set_stage: Any) -> dict[str, Any]:
            return dimension_retagger.reclassify(
                months=req.months,
                dimension_codes=norm_codes or None,
                similarity_threshold=req.similarity_threshold,
                batch_size=req.batch_size,
                dry_run=req.dry_run,
                progress_cb=set_stage,
            )

        return task_runner.submit_async(
            kind="dimension_reclassify",
            label=f"存量维度回填 · {scope_tag}（近 {req.months} 月）",
            initial_stage="已启动零重抓两阶段存量维度回填任务...",
            estimated_seconds=20,
            runner=_run_reclassify,
            meta={
                "months": req.months,
                "dimension_codes": norm_codes,
                "dry_run": bool(req.dry_run),
            },
            cost_estimate=cost_est,
            fingerprint=fp,
        )

    @router.post("/api/events/{event_id}/drilldown/async", status_code=202)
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

        b_confirmed, b_token = extract_budget_confirm(request, req)
        cost_est = task_runner.enforce_budget(
            task_type="drilldown",
            params={
                "event_id": event_id,
                "focus_entities": req.focus_entities,
                "max_entities": req.max_entities,
                "force_refresh": req.force_refresh,
            },
            mode="interactive",
            confirmed=b_confirmed,
            confirm_token=b_token,
        )
        fp = compute_task_fingerprint(
            "drilldown",
            {
                "event_id": event_id,
                "source_id": req.source_id,
                "focus_entities": sorted(req.focus_entities or []),
                "topic_override": req.topic_override,
                "lookback_days": req.lookback_days,
                "enable_web_trace": req.enable_web_trace,
            },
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

        return task_runner.submit_async(
            kind="drilldown",
            label=f"信源深度钻取 · {ev_title}",
            initial_stage="已提交四步定向钻取任务...",
            estimated_seconds=35,
            runner=_run_dd,
            meta={"event_id": event_id, "event_title": ev.get("title") or event_id},
            cost_estimate=cost_est,
            fingerprint=fp,
        )

    return router
