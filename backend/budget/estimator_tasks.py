"""Interactive task-type pre-flight cost estimators (refresh, analysis, drilldown, cluster, resynthesize, brief)."""

from __future__ import annotations

from typing import Any, Callable

from backend.budget.models import estimate_tokens_from_text
from backend.config_utils import load_dimensions


def _est_refresh(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    fast_m = ctx["fast_m"]
    deep_m = ctx["deep_m"]
    emb_m = ctx["emb_m"]
    is_local_emb = ctx["is_local_emb"]
    steps: list[dict[str, Any]] = ctx["steps"]

    scoped_est = p.get("scoped_estimate")
    if not isinstance(scoped_est, dict) and mgr.collector is not None:
        scoped_est = mgr.collector.estimate_scoped_refresh(
            scope_type=p.get("scope_type", "auto"),
            bu=p.get("bu"),
            sub_unit=p.get("sub_unit"),
            watchlist_id=p.get("watchlist_id"),
            keyword=p.get("keyword"),
            custom_keywords=p.get("custom_keywords"),
            extra_focus=p.get("extra_focus"),
            lookback_days=p.get("lookback_days"),
            include_default_queries=p.get("include_default_queries", True),
            dimensions=p.get("dimensions"),
            source_name=p.get("source_name"),
            source_channel=p.get("source_channel"),
            date_filter=p.get("date_filter"),
            only_multi_source=bool(p.get("only_multi_source", False)),
            only_pdf=bool(p.get("only_pdf", False)),
            event_ids=p.get("event_ids"),
            matched_count=int(p.get("matched_count") or 0),
            fast_mode=bool(p.get("fast_mode", False)),
            skip_rss=bool(p.get("skip_rss", False)),
            skip_search=bool(p.get("skip_search", False)),
        )
    scoped_est = scoped_est or {}
    fast_mode = bool(p.get("fast_mode", False))
    skip_search = bool(p.get("skip_search", False))
    q_cnt = int(scoped_est.get("query_count") or (0 if skip_search else 3))
    cand_cnt = int(scoped_est.get("expected_candidates") or (0 if skip_search else min(14, max(3, q_cnt * 3))))
    if p.get("extra_focus"):
        steps.append(
            mgr._step_cost(
                step="焦点词多语种扩展",
                purpose="focus_expand",
                model=fast_m,
                calls=1,
                avg_input_tokens=650,
                avg_output_tokens=260,
                policy=pol,
            )
        )
    steps.append(
        mgr._step_cost(
            step=f"候选正文结构化提取（预计 {cand_cnt} 条）",
            purpose="article_extract",
            model=fast_m,
            calls=cand_cnt,
            avg_input_tokens=2600,
            avg_output_tokens=680,
            policy=pol,
        )
    )
    steps.append(
        mgr._step_cost(
            step=f"语义向量化去重（预计 {cand_cnt} 条）",
            purpose="embedding",
            model=emb_m,
            calls=cand_cnt,
            avg_input_tokens=320,
            avg_output_tokens=0,
            policy=pol,
            is_local_free=is_local_emb,
        )
    )
    if not fast_mode and not skip_search and cand_cnt > 0:
        resyn_cnt = max(1, min(4, cand_cnt // 3))
        steps.append(
            mgr._step_cost(
                step=f"多源交叉深度重合成（预计 {resyn_cnt} 条）",
                purpose="multi_source_resynthesis",
                model=deep_m,
                calls=resyn_cnt,
                avg_input_tokens=4200,
                avg_output_tokens=950,
                avg_thoughts_tokens=800,
                policy=pol,
            )
        )
    pregen_cnt = max(0, min(6, cand_cnt // 2))
    if pregen_cnt > 0:
        steps.append(
            mgr._step_cost(
                step=f"增量双 Tab 研判预生成（预计 {pregen_cnt} 条）",
                purpose="analysis_news",
                model=fast_m,
                calls=pregen_cnt * 2,
                avg_input_tokens=3000,
                avg_output_tokens=950,
                policy=pol,
            )
        )


def _est_analysis(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    fast_m = ctx["fast_m"]
    has_gemini = ctx["has_gemini"]
    steps: list[dict[str, Any]] = ctx["steps"]
    notes: list[str] = ctx["notes"]

    event_id = str(p.get("event_id") or "").strip()
    section = str(p.get("section") or "all").strip().lower()
    force = bool(p.get("force", False))
    char_len = int(p.get("source_chars") or 0)
    cache_hit = False

    if not force and event_id and mgr.archive is not None:
        try:
            from backend.services.event_analysis import (
                _compute_fingerprint,
                _extract_cached_payload,
                get_detail_graph_min_sources,
                load_analysis_bundle_30d,
            )

            ev = mgr.archive.find_event_by_id(event_id)
            if ev:
                gmin = get_detail_graph_min_sources()
                fp = _compute_fingerprint(ev, has_llm=has_gemini, graph_min_sources=gmin)
                bundle = load_analysis_bundle_30d(mgr.archive, mgr.settings, mgr.llm, force_reload=False)
                item = (bundle.get("items") or {}).get(event_id)
                parsed = _extract_cached_payload(item, fp, require_llm=has_gemini) if item else None
                if parsed is not None:
                    an_c, _ = parsed
                    need_n = section in ("news", "all") and not (an_c.get("news_ready") and an_c.get("news"))
                    need_d = section in ("detail", "all") and not (an_c.get("detail_ready") and an_c.get("detail"))
                    if not need_n and not need_d:
                        cache_hit = True
                        ctx["cache_hit"] = True
                        notes.append("已命中预生成研判缓存，本次展开 0 次 LLM 调用（€0.00）。")
                if not cache_hit and char_len <= 0:
                    src_cnt = max(1, len(ev.get("sources") or []))
                    char_len = src_cnt * 3200
        except Exception:
            pass

    if not cache_hit:
        in_tok = max(1800, min(14000, estimate_tokens_from_text("x" * (char_len or 5000)) + 900))
        if section in ("news", "all"):
            steps.append(
                mgr._step_cost(
                    step="生成「新闻」深度研判摘要",
                    purpose="analysis_news",
                    model=fast_m,
                    calls=1,
                    avg_input_tokens=in_tok,
                    avg_output_tokens=1100,
                    policy=pol,
                )
            )
        if section in ("detail", "all"):
            steps.append(
                mgr._step_cost(
                    step="生成「详细」多源结构对照",
                    purpose="analysis_detail",
                    model=fast_m,
                    calls=1,
                    avg_input_tokens=int(in_tok * 1.1),
                    avg_output_tokens=1150,
                    policy=pol,
                )
            )


def _est_drilldown_entities(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    char_len = int(p.get("source_chars") or 4500)
    in_tok = max(1500, min(8000, estimate_tokens_from_text("x" * char_len) + 700))
    ctx["steps"].append(
        mgr._step_cost(
            step="信源核心发声实体提取",
            purpose="drilldown_entities",
            model=ctx["fast_m"],
            calls=1,
            avg_input_tokens=in_tok,
            avg_output_tokens=650,
            policy=ctx["pol"],
        )
    )


def _est_drilldown(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    steps: list[dict[str, Any]] = ctx["steps"]
    force = bool(p.get("force_refresh", False))
    focus_entities = p.get("focus_entities") or []
    max_ent = max(1, min(6, int(p.get("max_entities") or (len(focus_entities) or 3))))
    ent_cnt = len(focus_entities) if focus_entities else max_ent
    if not focus_entities:
        steps.append(
            mgr._step_cost(
                step="Step 1 · 自动识别待钻取核心实体",
                purpose="drilldown_entities",
                model=ctx["fast_m"],
                calls=1,
                avg_input_tokens=2800,
                avg_output_tokens=650,
                policy=pol,
            )
        )
    steps.append(
        mgr._step_cost(
            step=f"Step 3 · {ent_cnt} 个实体一年立场演进深度分析",
            purpose="drilldown_evolution",
            model=ctx["deep_m"],
            calls=ent_cnt,
            avg_input_tokens=5600,
            avg_output_tokens=1500,
            avg_thoughts_tokens=1200,
            policy=pol,
        )
    )
    if not force:
        ctx["notes"].append("若命中相同参数历史钻取报告缓存，实际费用为 €0.00。")


def _est_cluster(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    steps: list[dict[str, Any]] = ctx["steps"]
    notes: list[str] = ctx["notes"]

    use_llm = bool(p.get("use_llm_insights", True))
    force_refresh = bool(p.get("force_refresh", False))
    lens_alpha = max(0.0, min(0.25, float(p.get("dimension_lens_alpha") or 0.0)))
    months = max(1, min(12, int(p.get("months") or 3)))
    est_events = int(p.get("event_count") or 0)
    if est_events <= 0 and mgr.archive is not None:
        try:
            from backend.core.context_loader import EventContextLoader

            est_events = EventContextLoader(mgr.archive).count_recent_events(months=months)
        except Exception:
            est_events = months * 35
    if lens_alpha > 0.0:
        cfg_store = mgr.storage if (mgr.storage is not None and mgr.storage.backend_name != "local") else None
        dim_cnt = len(load_dimensions(mgr.settings, storage=cfg_store))
        steps.append(
            mgr._step_cost(
                step=f"维度引导透镜原型向量（{dim_cnt} 个维度，alpha={lens_alpha:.2f}）",
                purpose="embedding",
                model=ctx["emb_m"],
                calls=max(1, dim_cnt),
                avg_input_tokens=110,
                avg_output_tokens=0,
                policy=pol,
                is_local_free=ctx["is_local_emb"],
            )
        )
    if not use_llm:
        notes.append("已关闭 LLM 簇级洞察，仅执行本地 UMAP/HDBSCAN 数学聚类（€0.00）。")
    else:
        cluster_cnt = max(2, min(18, max(3, est_events // 8)))
        steps.append(
            mgr._step_cost(
                step=f"近 {months} 个月（约 {est_events} 条事件）预计 {cluster_cnt} 个语义簇深度洞察",
                purpose="cluster_insight",
                model=ctx["deep_m"],
                calls=cluster_cnt,
                avg_input_tokens=2400,
                avg_output_tokens=850,
                avg_thoughts_tokens=700,
                policy=pol,
            )
        )
        if not force_refresh:
            notes.append("稳态簇（与上次聚类 Jaccard ≥ 0.90）将 0 成本复用历史洞察，实际费用通常显著低于上限。")


def _est_resynthesize(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    months = max(1, min(6, int(p.get("months") or 3)))
    multi_cnt = int(p.get("multi_source_count") or 0)
    if multi_cnt <= 0 and mgr.archive is not None:
        try:
            from backend.core.context_loader import EventContextLoader

            multi_cnt = EventContextLoader(mgr.archive).count_recent_events(
                months=months,
                only_multi_source=True,
            )
        except Exception:
            multi_cnt = 12
    target_cnt = max(0, min(40, multi_cnt))
    ctx["steps"].append(
        mgr._step_cost(
            step=f"多源交叉深度重合成（预计 {target_cnt} 条多源事件）",
            purpose="multi_source_resynthesis",
            model=ctx["deep_m"],
            calls=target_cnt,
            avg_input_tokens=4800,
            avg_output_tokens=1100,
            avg_thoughts_tokens=900,
            policy=ctx["pol"],
        )
    )


def _est_export_brief(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    use_llm = bool(p.get("use_llm", True))
    ev_ids = p.get("event_ids") or []
    n_ev = max(1, len(ev_ids))
    if not use_llm:
        ctx["notes"].append("未启用 LLM 执行摘要，直接结构化导出（€0.00）。")
    else:
        in_tok = min(32000, 800 + n_ev * 240)
        ctx["steps"].append(
            mgr._step_cost(
                step=f"生成 {n_ev} 条情报专题简报执行摘要",
                purpose="export_brief",
                model=ctx["fast_m"],
                calls=1,
                avg_input_tokens=in_tok,
                avg_output_tokens=1200,
                policy=ctx["pol"],
            )
        )


INTERACTIVE_TASK_ESTIMATORS: dict[str, Callable[[Any, dict[str, Any], dict[str, Any]], None]] = {
    "refresh": _est_refresh,
    "analysis": _est_analysis,
    "drilldown_entities": _est_drilldown_entities,
    "drilldown": _est_drilldown,
    "cluster": _est_cluster,
    "resynthesize": _est_resynthesize,
    "export_brief": _est_export_brief,
}
