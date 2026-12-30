"""Scoped refresh pre-flight duration estimator and query preview builder."""

from __future__ import annotations

import re
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.collector.query_planner import (
    build_extra_focus_queries,
    build_scoped_subset_queries,
    resolve_sub_unit,
)
from backend.config_utils import Settings, load_dimensions, load_watchlist
from backend.core.taxonomy_registry import TaxonomyRegistry


def estimate_scoped_refresh(
    *,
    settings: Settings,
    archive: ArchiveEngine,
    llm: Any,
    registry: TaxonomyRegistry,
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
) -> dict[str, Any]:
    """Estimate scoped refresh duration & build reviewable keywords/semantic preview."""
    bu_code, su_cfg = resolve_sub_unit(registry, (bu or "ALL").upper(), sub_unit)
    su_code = str(su_cfg.get("code") or "") if su_cfg else None
    su_label = str(su_cfg.get("label") or su_cfg.get("short_label") or "") if su_cfg else ""
    su_short = str(su_cfg.get("short_label") or su_label) if su_cfg else ""
    effective_lookback_days = max(1, min(365, int(lookback_days))) if lookback_days else 7
    lookback_lbl = (
        f"近 1 年（{effective_lookback_days} 天）"
        if effective_lookback_days >= 365
        else f"最近 {effective_lookback_days} 天"
    )
    dims = [d for d in (dimensions or []) if str(d).strip()]
    ev_ids = [e for e in (event_ids or []) if str(e).strip()]
    cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
    cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
    focus_only_mode = bool(cleaned_extra_focus and not include_default_queries and not cleaned_custom_kws)

    has_subset_filter = bool(
        (keyword and keyword.strip())
        or dims
        or (source_name and source_name.strip())
        or (source_channel and source_channel.upper() != "ALL")
        or (date_filter and date_filter.strip())
        or only_multi_source
        or only_pdf
        or ev_ids
    )

    bus = registry.business_units
    resolved_type = (scope_type or "").strip().lower()
    if not resolved_type:
        if watchlist_id:
            resolved_type = "watchlist"
        elif has_subset_filter:
            resolved_type = "filtered_subset"
        elif su_cfg is not None:
            resolved_type = "sub_unit"
        elif bu_code != "ALL" and bu_code in bus:
            resolved_type = "bu"
        else:
            resolved_type = "none"
    elif resolved_type == "bu" and su_cfg is not None:
        resolved_type = "sub_unit"

    if resolved_type == "none":
        return {
            "valid_scope": False,
            "scope_type": "none",
            "scope_label": "未选定范围",
            "reason": "禁止全局刷新：请先选定业务板块、子网/条线、热点卡片、筛选条件或勾选情报子集。",
            "estimated_seconds": 0,
            "limit_seconds": 120,
            "exceeds_limit": False,
            "default_keywords": [],
            "applied_keywords": [],
            "semantic_intent": "",
            "extra_focus": "",
            "lookback_days": effective_lookback_days,
            "include_default_queries": bool(include_default_queries),
            "focus_only_mode": False,
            "queries_preview": [],
        }

    is_gdrive = (settings.storage_backend or "local").lower() == "gdrive"
    storage_sec = 14 if is_gdrive else 3
    watchlist = load_watchlist(settings, storage=archive.storage)

    query_count = rss_count = wl_count = expected_candidates = 0
    scope_label = semantic_intent = ""
    breakdown: list[dict[str, Any]] = []
    suggestions: list[str] = []
    default_keywords: list[str] = []
    queries_preview: list[dict[str, str]] = []

    if resolved_type == "watchlist":
        wl_obj = next((w for w in watchlist if w.get("id") == watchlist_id), None)
        if not wl_obj:
            return {
                "valid_scope": False,
                "scope_type": "watchlist",
                "scope_label": "热点不存在",
                "reason": f"未找到热点卡片 ({watchlist_id})",
                "estimated_seconds": 0,
                "limit_seconds": 120,
                "exceeds_limit": False,
                "default_keywords": [],
                "applied_keywords": [],
                "semantic_intent": "",
                "extra_focus": cleaned_extra_focus,
                "lookback_days": effective_lookback_days,
                "include_default_queries": bool(include_default_queries),
                "focus_only_mode": focus_only_mode,
                "queries_preview": [],
            }
        scope_label = f"热点卡片：{wl_obj.get('title', watchlist_id)}"
        wl_count = 1
        default_keywords = [str(k).strip() for k in (wl_obj.get("keywords") or [wl_obj.get("title", "")]) if str(k).strip()]
        eff_kws = cleaned_custom_kws or default_keywords
        wl_lang = "fr" if wl_obj.get("primary_bu") == "FRANCE" else ("es" if "españa" in str(wl_obj.get("title", "")).lower() else "en")
        primary_q = " ".join(eff_kws[:2]) if len(eff_kws) >= 2 else (eff_kws[0] if eff_kws else str(wl_obj.get("title", "")))
        if primary_q and "orange" not in primary_q.lower():
            primary_q = f"Orange {primary_q}"
        if cleaned_extra_focus:
            queries_preview.extend(
                build_extra_focus_queries(llm, cleaned_extra_focus, anchor=str(wl_obj.get("title") or "Orange"), lang=wl_lang)
            )
        if primary_q and not focus_only_mode:
            queries_preview.append({"q": primary_q, "lang": wl_lang})
        semantic_intent = (
            f"聚焦追踪热点「{wl_obj.get('title', '')}」下的专项焦点「{cleaned_extra_focus}」（已屏蔽泛化默认词 · 回溯 {lookback_lbl}）"
            if focus_only_mode
            else (
                f"持续追踪热点「{wl_obj.get('title', '')}」最新续报与权威印证（回溯 {lookback_lbl}）"
                + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "")
            )
        )
        query_count = 0 if skip_search else max(1, len(queries_preview))
        expected_candidates = min(8, query_count * 4) if not skip_search else 0
        search_sec = query_count * 10
        proc_sec = expected_candidates * 4
        enrich_sec = 10 if llm.has_gemini_key else 3
        total_sec = search_sec + proc_sec + enrich_sec + storage_sec
        fast_sec = max(20, total_sec - 8)
        breakdown = [
            {"step": f"热点定向双引擎检索（{query_count} 组查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
            {"step": f"正文抓取、向量去重与结构化入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
            {"step": "增量研判与热点状态刷新", "seconds": enrich_sec},
            {"step": "Google Drive 云端归档同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
        ]

    elif resolved_type in ("sub_unit", "filtered_subset"):
        queries_preview = build_scoped_subset_queries(
            settings=settings,
            archive=archive,
            llm=llm,
            registry=registry,
            bu=bu_code,
            sub_unit=su_code,
            keyword=keyword,
            custom_keywords=cleaned_custom_kws,
            extra_focus=cleaned_extra_focus,
            include_default_queries=include_default_queries,
            dimensions=dims,
            source_name=source_name,
            event_ids=ev_ids,
        )
        if su_cfg:
            default_keywords.extend(str(k).strip() for k in (su_cfg.get("keywords") or []) if str(k).strip())
        if keyword and keyword.strip():
            default_keywords.insert(0, keyword.strip())
        if dims:
            all_dims = {d["code"]: d for d in load_dimensions(settings, storage=archive.storage)}
            for dc in dims[:3]:
                dm = all_dims.get(dc)
                if dm:
                    default_keywords.extend(str(k).strip() for k in (dm.get("keywords") or [])[:2] if str(k).strip())
        if not default_keywords and bu_code in bus:
            default_keywords = [str(k).strip() for k in (bus[bu_code].get("keywords") or []) if str(k).strip()]
        seen_dk: set[str] = set()
        default_keywords = [k for k in default_keywords if not (k.lower() in seen_dk or seen_dk.add(k.lower()))][:8]

        query_count = 0 if skip_search else len(queries_preview)
        eff_subset_size = max(len(ev_ids), int(matched_count or 0))
        parts: list[str] = []
        if bu_code != "ALL":
            parts.append(f"{bu_code} · {su_short}" if su_short else f"板块 {bu_code}")
        elif su_short:
            parts.append(su_short)
        if keyword and keyword.strip():
            parts.append(f"关键词「{keyword.strip()[:16]}」")
        if source_name and source_name.strip():
            parts.append(f"信源「{source_name.strip()}」")
        if dims:
            parts.append(f"{len(dims)} 个维度")
        if only_multi_source:
            parts.append("仅多源")
        if only_pdf:
            parts.append("仅PDF")
        if ev_ids and not parts:
            parts.append(f"已选 {len(ev_ids)} 条情报子集")

        if resolved_type == "sub_unit" and su_cfg:
            scope_label = f"细分板块：{bu_code} · {su_label}"
            base_sem = str(su_cfg.get("semantic_focus") or f"聚焦 {bu_code} 板块下 {su_label} 的最新业务、监管与战略动态")
        else:
            scope_label = f"筛选子集：{' · '.join(parts) if parts else f'{eff_subset_size} 条信源'}"
            base_sem = (
                str(su_cfg.get("semantic_focus"))
                if su_cfg and su_cfg.get("semantic_focus")
                else f"定向采集「{' · '.join(parts) if parts else '当前筛选子集'}」关联的高密度权威动态"
            )
        semantic_intent = (
            f"聚焦优先模式：严格围绕「{su_label or scope_label}」下的补充焦点「{cleaned_extra_focus}」检索（已屏蔽泛化默认词 · 回溯 {lookback_lbl}）"
            if focus_only_mode
            else base_sem + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "") + f"（回溯 {lookback_lbl}）"
        )
        expected_candidates = min(14, max(3, query_count * 3 + (2 if eff_subset_size > 12 else 0))) if not skip_search else 0
        search_sec = query_count * 11
        proc_sec = expected_candidates * 4
        followup_sec = 0 if (fast_mode or skip_search or query_count <= 2) else 22
        enrich_sec = (14 + min(24, query_count * 4)) if llm.has_gemini_key else 4
        total_sec = search_sec + proc_sec + followup_sec + enrich_sec + storage_sec
        fast_sec = max(25, search_sec + min(proc_sec, 20) + min(enrich_sec, 16) + storage_sec)
        breakdown = [
            {"step": f"定向多语种检索（{query_count} 组精准查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
            {"step": f"候选信源清洗与入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
            {"step": "高优线索二轮深挖" + ("（快速模式已跳过）" if followup_sec == 0 else ""), "seconds": followup_sec},
            {"step": "中文化研判与多源综合", "seconds": enrich_sec},
            {"step": "Google Drive 云端同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
        ]
        suggestions = [
            "在上方填写补充焦点即可自动进入聚焦优先模式，屏蔽泛化默认词（预计 40–65 秒）",
            "如需补采 7 天前的里程碑事件，请在上方将回溯窗口切换为 30 天 / 90 天 / 近 1 年",
            "或直接使用「⚡ 快速定向刷新」跳过二轮深挖以显著缩短耗时",
        ]

    else:
        bu_cfg = bus.get(bu_code) or {}
        default_keywords = [str(k).strip() for k in (bu_cfg.get("keywords") or []) if str(k).strip()]
        has_bu_overrides = bool(cleaned_custom_kws or cleaned_extra_focus or (lookback_days and int(lookback_days) != 7))
        if cleaned_custom_kws or cleaned_extra_focus:
            queries_preview = build_scoped_subset_queries(
                settings=settings,
                archive=archive,
                llm=llm,
                registry=registry,
                bu=bu_code,
                custom_keywords=cleaned_custom_kws,
                extra_focus=cleaned_extra_focus,
                include_default_queries=include_default_queries,
            )
        else:
            for item in bu_cfg.get("search_queries") or []:
                q_s = item["q"] if isinstance(item, dict) else str(item)
                q_l = item.get("lang", "en") if isinstance(item, dict) else "en"
                queries_preview.append({"q": q_s, "lang": q_l})
        atomic_q_cnt = len(queries_preview) or min(2, len(default_keywords))
        wl_in_bu = [w for w in watchlist if str(w.get("status", "")).upper() != "ARCHIVED" and w.get("primary_bu") == bu_code]
        wl_count = 0 if has_bu_overrides else len(wl_in_bu)
        query_count = 0 if skip_search else (atomic_q_cnt + wl_count)
        rss_count = 0 if (skip_rss or fast_mode or has_bu_overrides) else 4
        bu_lbl = bu_cfg.get("label") or bu_code
        scope_label = (
            f"业务板块：{bu_code}（{bu_lbl} · 自定义焦点 {atomic_q_cnt} 组检索）"
            if (cleaned_custom_kws or cleaned_extra_focus)
            else f"业务板块：{bu_code}（含 {wl_count} 个板块热点 + {atomic_q_cnt} 组多语种检索）"
        )
        semantic_intent = (
            f"聚焦优先模式：严格围绕 Orange {bu_lbl}（{bu_code}）下的补充焦点「{cleaned_extra_focus}」检索（已屏蔽板块默认泛化词 · 回溯 {lookback_lbl}）"
            if focus_only_mode
            else (
                f"全面追踪 Orange {bu_lbl}（{bu_code}）核心战略、监管政策、网络演进与商业动态（回溯 {lookback_lbl}）"
                + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "")
            )
        )
        search_sec = query_count * 10
        rss_sec = rss_count * 4
        expected_candidates = min(14, max(4, query_count * 3)) if not skip_search else 0
        proc_sec = expected_candidates * 4
        followup_sec = 0 if (fast_mode or skip_search) else 24
        enrich_sec = 26 if llm.has_gemini_key else 5
        total_sec = search_sec + rss_sec + proc_sec + followup_sec + enrich_sec + storage_sec
        fast_sec = max(35, search_sec + min(proc_sec, 32) + (18 if llm.has_gemini_key else 4) + storage_sec)
        breakdown = [
            {"step": f"板块热点与多语种检索（{wl_count} 热点 + {atomic_q_cnt} 原子查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
            {"step": "板块行业 RSS / Google News 抓取" + ("（已跳过）" if rss_sec == 0 else ""), "seconds": rss_sec},
            {"step": f"候选正文提取与去重入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
            {"step": "高优线索二轮深挖" + ("（已跳过）" if followup_sec == 0 else ""), "seconds": followup_sec},
            {"step": "中文研判与多源重合成", "seconds": enrich_sec},
            {"step": "Google Drive 云端同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
        ]
        suggestions = [
            f"在板块栏下拉选择 {bu_code} 下的具体子网/业务线（如具体国家或条线）进一步收敛范围",
            "在上方填入具体补充焦点即可进入聚焦优先模式，屏蔽泛化默认词",
            f"或选择下方「⚡ 快速定向刷新（约 {fast_sec} 秒）」跳过 RSS 与二轮深挖",
        ]

    limit_sec = 120
    return {
        "valid_scope": True,
        "scope_type": resolved_type,
        "scope_label": scope_label,
        "bu": bu_code,
        "sub_unit": su_code,
        "sub_unit_label": su_label,
        "watchlist_id": watchlist_id,
        "default_keywords": default_keywords,
        "applied_keywords": cleaned_custom_kws or default_keywords,
        "semantic_intent": semantic_intent,
        "extra_focus": cleaned_extra_focus,
        "lookback_days": effective_lookback_days,
        "include_default_queries": bool(include_default_queries),
        "focus_only_mode": focus_only_mode,
        "queries_preview": queries_preview,
        "query_count": query_count,
        "rss_count": rss_count,
        "watchlist_count": wl_count,
        "expected_candidates": expected_candidates,
        "estimated_seconds": int(total_sec),
        "fast_mode_estimated_seconds": int(fast_sec),
        "limit_seconds": limit_sec,
        "exceeds_limit": int(total_sec) > limit_sec,
        "breakdown": breakdown,
        "narrowing_suggestions": suggestions,
    }
