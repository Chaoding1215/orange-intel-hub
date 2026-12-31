"""Batch, dimension, private-source, and semantic-query pre-flight cost estimators."""

from __future__ import annotations

from typing import Any, Callable

from backend.budget.models import estimate_tokens_from_text
from backend.config_utils import load_dimensions, load_taxonomy, load_watchlist


def _est_private_inspect(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    steps: list[dict[str, Any]] = ctx["steps"]
    entry_cnt = max(1, int(p.get("entry_count") or 1))
    avg_chars = max(300, int(p.get("avg_chars") or 1800))
    in_tok = min(8000, estimate_tokens_from_text("x" * avg_chars) + 1200)
    steps.append(
        mgr._step_cost(
            step=f"私有信源向量查重（{entry_cnt} 条）",
            purpose="embedding",
            model=ctx["emb_m"],
            calls=entry_cnt,
            avg_input_tokens=min(1000, estimate_tokens_from_text("x" * avg_chars)),
            avg_output_tokens=0,
            policy=pol,
            is_local_free=ctx["is_local_emb"],
        )
    )
    steps.append(
        mgr._step_cost(
            step=f"私有信源联网核验与冲突裁决（{entry_cnt} 条）",
            purpose="private_inspect",
            model=ctx["fast_m"],
            calls=entry_cnt,
            avg_input_tokens=in_tok,
            avg_output_tokens=850,
            policy=pol,
        )
    )


def _est_private_commit(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    item_cnt = max(0, int(p.get("item_count") or 1))
    ctx["steps"].append(
        mgr._step_cost(
            step=f"私有信源向量化入库（{item_cnt} 条）",
            purpose="embedding",
            model=ctx["emb_m"],
            calls=item_cnt,
            avg_input_tokens=420,
            avg_output_tokens=0,
            policy=ctx["pol"],
            is_local_free=ctx["is_local_emb"],
        )
    )


def _est_dimension_analyze(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    steps: list[dict[str, Any]] = ctx["steps"]
    dim_cnt = max(4, int(p.get("dimension_count") or 8))
    steps.append(
        mgr._step_cost(
            step=f"维度语义向量重叠计算（{dim_cnt + 1} 段文本）",
            purpose="embedding",
            model=ctx["emb_m"],
            calls=dim_cnt + 1,
            avg_input_tokens=120,
            avg_output_tokens=0,
            policy=pol,
            is_local_free=ctx["is_local_emb"],
        )
    )
    steps.append(
        mgr._step_cost(
            step="维度重叠边界改写建议（重叠 ≥30% 时触发）",
            purpose="dimension_rewrite",
            model=ctx["fast_m"],
            calls=1,
            avg_input_tokens=1600,
            avg_output_tokens=550,
            policy=pol,
        )
    )


def _est_dimension_reclassify(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    steps: list[dict[str, Any]] = ctx["steps"]
    notes: list[str] = ctx["notes"]

    months = max(1, min(12, int(p.get("months") or 3)))
    batch_size = max(1, min(30, int(p.get("batch_size") or 15)))
    dim_codes = [str(c).strip().upper() for c in (p.get("dimension_codes") or []) if str(c).strip()]
    cfg_store = mgr.storage if (mgr.storage is not None and mgr.storage.backend_name != "local") else None
    all_dims = load_dimensions(mgr.settings, storage=cfg_store)
    target_dim_cnt = len(dim_codes) if dim_codes else max(1, len(all_dims))

    steps.append(
        mgr._step_cost(
            step=f"Stage 1 · 目标维度查询向量生成（{target_dim_cnt} 个维度，零网页重抓）",
            purpose="embedding",
            model=ctx["emb_m"],
            calls=target_dim_cnt,
            avg_input_tokens=110,
            avg_output_tokens=0,
            policy=pol,
            is_local_free=ctx["is_local_emb"],
        )
    )

    explicit_cand = p.get("candidate_count")
    if explicit_cand is not None:
        cand_cnt = max(0, int(explicit_cand))
    else:
        total_events = int(p.get("event_count") or 0)
        if total_events <= 0 and mgr.archive is not None:
            try:
                from backend.core.context_loader import EventContextLoader

                total_events = EventContextLoader(mgr.archive).count_recent_events(months=months)
            except Exception:
                total_events = months * 35
        # Stage 1 vector + lexical funnel filters down to a subset of historical events
        ratio = 0.35 if dim_codes else 0.65
        cand_cnt = max(1, int(round(total_events * ratio))) if total_events > 0 else 0

    batch_calls = (cand_cnt + batch_size - 1) // batch_size if cand_cnt > 0 else 0
    if batch_calls > 0:
        avg_items_per_batch = max(1, min(batch_size, cand_cnt))
        steps.append(
            mgr._step_cost(
                step=f"Stage 2 · 候选事件快模型批量复核（约 {cand_cnt} 条 / {batch_calls} 批，{batch_size} 条/批）",
                purpose="dimension_reclassify",
                model=ctx["fast_m"],
                calls=batch_calls,
                avg_input_tokens=900 + avg_items_per_batch * 135,
                avg_output_tokens=220 + avg_items_per_batch * 45,
                policy=pol,
            )
        )
    else:
        notes.append("当前时间窗口内无待回填候选事件，无需调用 LLM（€0.00）。")
    notes.append("全程 0 次外部网页重抓，未命中 Stage 1 向量/关键词初筛的历史事件 0 次 LLM 调用。")


def _est_semantic_query(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    q = str(p.get("semantic_query") or p.get("query") or "").strip()
    if q:
        ctx["steps"].append(
            mgr._step_cost(
                step="语义检索向量化",
                purpose="embedding",
                model=ctx["emb_m"],
                calls=1,
                avg_input_tokens=max(32, estimate_tokens_from_text(q)),
                avg_output_tokens=0,
                policy=ctx["pol"],
                is_local_free=ctx["is_local_emb"],
            )
        )


def _est_pregenerate_analysis(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pending_cnt = max(0, int(p.get("pending_count") or 0))
    if pending_cnt == 0 and mgr.archive is not None:
        try:
            feed, _ = mgr.archive.load_active_feed(include_embeddings=False)
            pending_cnt = len(feed.get("events") or [])
        except Exception:
            pending_cnt = 20
    ctx["steps"].append(
        mgr._step_cost(
            step=f"批量双 Tab 研判预生成（预计 {pending_cnt} 条事件 × 2 段）",
            purpose="analysis_news",
            model=ctx["fast_m"],
            calls=pending_cnt * 2,
            avg_input_tokens=3200,
            avg_output_tokens=1050,
            policy=ctx["pol"],
        )
    )


def _est_daily(mgr: Any, p: dict[str, Any], ctx: dict[str, Any]) -> None:
    pol = ctx["pol"]
    fast_m = ctx["fast_m"]
    deep_m = ctx["deep_m"]
    emb_m = ctx["emb_m"]
    is_local_emb = ctx["is_local_emb"]
    steps: list[dict[str, Any]] = ctx["steps"]
    extra_meta: dict[str, Any] = ctx["extra_meta"]

    economy_mode = bool(p.get("economy_mode", False))
    bu_filter = str(p.get("bu") or "ALL").upper()
    taxonomy = load_taxonomy(mgr.settings)
    bu_map = taxonomy.get("business_units") or {}
    bu_cnt = 1 if (bu_filter != "ALL" and bu_filter in bu_map) else max(1, len(bu_map))
    wl = load_watchlist(mgr.settings, storage=mgr.storage) if mgr.storage is not None else load_watchlist(mgr.settings)
    active_wl = [w for w in wl if str(w.get("status", "")).upper() != "ARCHIVED"]
    wl_cnt = len(active_wl) if bu_filter == "ALL" else sum(1 for w in active_wl if w.get("primary_bu") == bu_filter)

    bp = pol.get("batch_policy") or {}
    search_days = max(1, int(bp.get("daily_search_days", 1)))
    noise_thresh = float(bp.get("daily_noise_cosine_threshold", 0.55))
    deep_min_imp = int(bp.get("daily_resynthesis_deep_min_importance", 4))

    # Tighter same-day window + cosine noise filter cuts low-relevance/stale candidate extractions
    base_per_bu = 4 if search_days <= 1 else 6
    cand_est = int(min(45, max(6, bu_cnt * base_per_bu + wl_cnt * 2)))
    if noise_thresh >= 0.45:
        cand_est = int(max(5, round(cand_est * 0.80)))
    if economy_mode:
        cand_est = int(max(4, round(cand_est * 0.75)))
    followup_calls = 0 if (economy_mode or p.get("no_followup")) else min(2, max(1, bu_cnt // 3))
    resyn_cnt = min(5, max(1, cand_est // 6))
    pregen_cnt = min(10, max(3, cand_est // 2)) if economy_mode else min(18, max(5, cand_est))
    use_deep_resyn = (not economy_mode) and (deep_min_imp <= 5)

    steps.append(
        mgr._step_cost(
            step=f"每日候选正文结构化提取（预计 {cand_est} 条，{search_days}d 窗口）",
            purpose="article_extract",
            model=fast_m,
            calls=cand_est,
            avg_input_tokens=2800,
            avg_output_tokens=720,
            policy=pol,
        )
    )
    steps.append(
        mgr._step_cost(
            step=f"每日语义噪音初筛与去重向量化（预计 {cand_est + bu_cnt * 6} 条）",
            purpose="embedding",
            model=emb_m,
            calls=cand_est + bu_cnt * 6,
            avg_input_tokens=260,
            avg_output_tokens=0,
            policy=pol,
            is_local_free=is_local_emb,
        )
    )
    if followup_calls > 0:
        steps.append(
            mgr._step_cost(
                step=f"高优线索二轮追踪规划（{followup_calls} 次）",
                purpose="followup_plan",
                model=fast_m,
                calls=followup_calls,
                avg_input_tokens=1800,
                avg_output_tokens=500,
                policy=pol,
            )
        )
    steps.append(
        mgr._step_cost(
            step=f"增量多源交叉重合成（{resyn_cnt} 条，{'fast' if not use_deep_resyn else f'★{deep_min_imp}+ deep'}）",
            purpose="multi_source_resynthesis",
            model=deep_m if use_deep_resyn else fast_m,
            calls=resyn_cnt,
            avg_input_tokens=4200,
            avg_output_tokens=950,
            avg_thoughts_tokens=700 if use_deep_resyn else 0,
            policy=pol,
        )
    )
    pregen_tiered = bool(bp.get("daily_pregen_tiered_enabled", True))
    pregen_detail_min_imp = int(bp.get("daily_pregen_detail_min_importance", 4))
    pregen_calls = int(max(pregen_cnt, round(pregen_cnt * 1.35))) if pregen_tiered else pregen_cnt * 2
    steps.append(
        mgr._step_cost(
            step=(
                f"分级研判预生成（预计 {pregen_cnt} 条，当日/★{pregen_detail_min_imp}+ 双 Tab，其余仅新闻）"
                if pregen_tiered
                else f"当日增量双 Tab 研判预生成（预计 {pregen_cnt} 条 × 2 段）"
            ),
            purpose="analysis_news",
            model=fast_m,
            calls=pregen_calls,
            avg_input_tokens=3000,
            avg_output_tokens=950,
            policy=pol,
        )
    )
    # Blend with EMWA historical daily actuals if available (full mode only)
    if not economy_mode:
        hist_avg = mgr._get_historical_task_avg_eur("daily", limit=7)
        if hist_avg is not None and hist_avg > 0:
            extra_meta["historical_daily_avg_eur"] = round(hist_avg, 4)


BATCH_TASK_ESTIMATORS: dict[str, Callable[[Any, dict[str, Any], dict[str, Any]], None]] = {
    "private_inspect": _est_private_inspect,
    "private_commit": _est_private_commit,
    "dimension_analyze": _est_dimension_analyze,
    "dimension_reclassify": _est_dimension_reclassify,
    "watchlist_preview": _est_semantic_query,
    "archive_query": _est_semantic_query,
    "pregenerate_analysis": _est_pregenerate_analysis,
    "daily": _est_daily,
}
