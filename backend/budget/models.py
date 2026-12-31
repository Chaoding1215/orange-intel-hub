"""Budget policy defaults, pricing tables, exceptions, and token/cost calculation helpers."""

from __future__ import annotations

import copy
import math
import os
from typing import Any

# ---------------------------------------------------------------------------
# Default Policy & Pricing Table (USD per 1M tokens, editable via Budget Center)
# ---------------------------------------------------------------------------

DEFAULT_BUDGET_POLICY: dict[str, Any] = {
    "schema_version": 1,
    "currency": "EUR",
    "usd_to_eur_rate": 0.92,
    "confirm_threshold_eur": 1.0,
    "confirm_basis": "upper_bound",
    "upper_bound_multiplier": 1.35,
    "batch_policy": {
        "strategy": "auto_degrade",  # auto_degrade | strict_skip | cap_runtime
        "daily_run_soft_warn_eur": 1.0,
        "daily_run_hard_cap_eur": 1.5,
        "daily_total_cap_eur": 3.0,
        "monthly_total_cap_eur": 30.0,
        "monthly_warn_ratio": 0.8,
        "degrade_trigger_ratio": 0.7,
        "daily_search_days": 1,
        "daily_block_stale_merge": True,
        "daily_high_dup_official_only": True,
        "daily_high_dup_similarity_threshold": 0.90,
        "daily_high_dup_text_overlap_threshold": 0.72,
        "daily_max_sources_per_card": 5,
        "daily_noise_cosine_threshold": 0.55,
        "daily_resynthesis_deep_min_importance": 4,
        "daily_tavily_open_web_depth": "basic",
        "daily_vendor_lane_schedule": "alternate_days",  # alternate_days | weekly | daily | off
        "daily_pregen_tiered_enabled": True,
        "daily_pregen_detail_min_importance": 4,
        "daily_allow_gemini_grounding": False,
        "interactive_allow_gemini_grounding": True,
    },
    "pricing_usd_per_1m": {
        "gemini-4-hydrogen": {
            "tier": "fast",
            "input": 0.30,
            "output": 2.50,
            "cached_input": 0.075,
            "long_context_threshold": 200000,
            "long_input": 0.60,
            "long_output": 5.00,
        },
        "gemini-4-neon": {
            "tier": "deep",
            "input": 1.25,
            "output": 10.00,
            "cached_input": 0.3125,
            "long_context_threshold": 200000,
            "long_input": 2.50,
            "long_output": 15.00,
        },
        "gemini-3.5-flash-lite": {
            "tier": "lite",
            "input": 0.10,
            "output": 0.40,
            "cached_input": 0.025,
            "long_context_threshold": 200000,
            "long_input": 0.20,
            "long_output": 0.80,
        },
        "gemini-2.5-flash": {
            "tier": "fast",
            "input": 0.30,
            "output": 2.50,
            "cached_input": 0.075,
            "long_context_threshold": 200000,
            "long_input": 0.60,
            "long_output": 5.00,
        },
        "gemini-2.5-pro": {
            "tier": "deep",
            "input": 1.25,
            "output": 10.00,
            "cached_input": 0.3125,
            "long_context_threshold": 200000,
            "long_input": 2.50,
            "long_output": 15.00,
        },
        "text-embedding-004": {
            "tier": "embedding",
            "input": 0.15,
            "output": 0.0,
            "cached_input": 0.0,
        },
        "gemini-embedding-001": {
            "tier": "embedding",
            "input": 0.15,
            "output": 0.0,
            "cached_input": 0.0,
        },
        "_default_fast": {
            "tier": "fast",
            "input": 0.30,
            "output": 2.50,
            "cached_input": 0.075,
        },
        "_default_deep": {
            "tier": "deep",
            "input": 1.25,
            "output": 10.00,
            "cached_input": 0.3125,
        },
        "_default_embedding": {
            "tier": "embedding",
            "input": 0.15,
            "output": 0.0,
            "cached_input": 0.0,
        },
    },
    "grounding_usd_per_1k_requests": 35.0,
    "alert_webhook_url": "",
}

TASK_TYPE_LABELS: dict[str, str] = {
    "refresh": "定向情报刷新",
    "daily": "每日定时批处理",
    "pregenerate_analysis": "批量研判预生成",
    "analysis": "单条事件展开研判",
    "drilldown_entities": "信源实体提取",
    "drilldown": "信源深度钻取",
    "cluster": "二次语义聚类",
    "resynthesize": "多源交叉重合成",
    "export_brief": "专题简报导出",
    "private_inspect": "私有信源审核",
    "private_commit": "私有信源入库",
    "dimension_analyze": "自定义维度重叠分析",
    "dimension_reclassify": "存量历史维度回填",
    "watchlist_preview": "热点预览聚类",
    "archive_query": "归档语义检索",
}

PURPOSE_LABELS: dict[str, str] = {
    "article_extract": "新闻正文结构化提取",
    "archive_localize": "历史档案中文化补齐",
    "archive_enrich": "战略意义与要点深度补齐",
    "multi_source_resynthesis": "多源交叉综合研判",
    "followup_plan": "高优线索二轮追踪规划",
    "focus_expand": "多语种焦点检索词扩展",
    "analysis_news": "展开研判 · 新闻摘要",
    "analysis_detail": "展开研判 · 信源对照",
    "drilldown_entities": "钻取 · 核心实体识别",
    "drilldown_evolution": "钻取 · 实体立场演进分析",
    "cluster_insight": "二次聚类 · 簇级战略洞察",
    "export_brief": "专题简报执行摘要",
    "private_inspect": "私有信源联网核验裁决",
    "dimension_rewrite": "自定义维度边界改写建议",
    "dimension_reclassify": "存量维度批量复核",
    "gemini_grounding": "Gemini 联网搜索兜底",
    "embedding": "语义向量化 (Embedding)",
    "llm_call": "通用 LLM 调用",
}

BUDGET_SUMMARY_REL = "analytics/budget/summary_current.json"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BudgetConfirmationRequiredError(Exception):
    """Raised when an interactive LLM task's conservative upper-bound cost exceeds threshold."""

    def __init__(self, estimate: dict[str, Any], message: str | None = None) -> None:
        self.estimate = estimate
        threshold = float(estimate.get("confirm_threshold_eur", 1.0))
        high_eur = float(estimate.get("estimated_high_eur", estimate.get("estimated_eur", 0.0)))
        self.message = (
            message
            or f"预计本次任务 LLM 成本保守上界约 €{high_eur:.2f}（超过 €{threshold:.2f} 确认阈值），请确认后再执行。"
        )
        super().__init__(self.message)


class BudgetHardCapExceededError(RuntimeError):
    """Raised when a scheduled batch job hits its hard cost cap and cannot make further paid LLM calls."""

    def __init__(self, actual_eur: float, hard_cap_eur: float, purpose: str = "") -> None:
        self.actual_eur = actual_eur
        self.hard_cap_eur = hard_cap_eur
        self.purpose = purpose
        super().__init__(
            f"Batch LLM cost hard cap reached: €{actual_eur:.4f} >= €{hard_cap_eur:.2f} (purpose={purpose or 'unknown'})"
        )


# ---------------------------------------------------------------------------
# Token & Pricing Helpers
# ---------------------------------------------------------------------------


def estimate_tokens_from_text(text: str | None) -> int:
    """Estimate token count for mixed Chinese / English / European text conservatively."""
    if not text:
        return 0
    s = str(text)
    if not s:
        return 0
    cjk = 0
    for ch in s:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0x3000 <= code <= 0x303F:
            cjk += 1
    non_cjk = len(s) - cjk
    # CJK roughly 0.7-0.8 token/char; Latin roughly 0.26 token/char
    return max(1, int(math.ceil(cjk * 0.78 + non_cjk / 3.7)))


def _deep_merge_policy(base: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if k in ("batch_policy", "pricing_usd_per_1m") and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_sub = copy.deepcopy(out[k])
            for sk, sv in v.items():
                if isinstance(sv, dict) and isinstance(merged_sub.get(sk), dict):
                    merged_sub[sk] = {**merged_sub[sk], **sv}
                else:
                    merged_sub[sk] = copy.deepcopy(sv)
            out[k] = merged_sub
        else:
            out[k] = copy.deepcopy(v)
    return out


def sanitize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize a budget policy payload against defaults."""
    pol = _deep_merge_policy(DEFAULT_BUDGET_POLICY, raw)
    pol["currency"] = "EUR"
    pol["usd_to_eur_rate"] = round(max(0.1, min(5.0, float(pol.get("usd_to_eur_rate", 0.92)))), 4)
    pol["confirm_threshold_eur"] = round(max(0.01, min(1000.0, float(pol.get("confirm_threshold_eur", 1.0)))), 4)
    pol["confirm_basis"] = "upper_bound" if str(pol.get("confirm_basis", "upper_bound")) != "expected" else "expected"
    pol["upper_bound_multiplier"] = round(max(1.0, min(3.0, float(pol.get("upper_bound_multiplier", 1.35)))), 3)
    pol["grounding_usd_per_1k_requests"] = round(max(0.0, float(pol.get("grounding_usd_per_1k_requests", 35.0))), 4)
    pol["alert_webhook_url"] = str(pol.get("alert_webhook_url") or os.getenv("BUDGET_ALERT_WEBHOOK_URL") or "").strip()

    bp = pol.get("batch_policy") or {}
    strat = str(bp.get("strategy") or "auto_degrade").strip().lower()
    if strat not in ("auto_degrade", "strict_skip", "cap_runtime"):
        strat = "auto_degrade"
    bp["strategy"] = strat
    bp["daily_run_soft_warn_eur"] = round(max(0.05, float(bp.get("daily_run_soft_warn_eur", 1.0))), 4)
    bp["daily_run_hard_cap_eur"] = round(
        max(bp["daily_run_soft_warn_eur"], float(bp.get("daily_run_hard_cap_eur", 1.5))), 4
    )
    bp["daily_total_cap_eur"] = round(max(0.1, float(bp.get("daily_total_cap_eur", 3.0))), 4)
    bp["monthly_total_cap_eur"] = round(max(1.0, float(bp.get("monthly_total_cap_eur", 30.0))), 4)
    bp["monthly_warn_ratio"] = round(max(0.1, min(0.99, float(bp.get("monthly_warn_ratio", 0.8)))), 3)
    bp["degrade_trigger_ratio"] = round(max(0.1, min(0.99, float(bp.get("degrade_trigger_ratio", 0.7)))), 3)
    bp["daily_search_days"] = int(max(1, min(7, int(bp.get("daily_search_days", 1)))))
    bp["daily_block_stale_merge"] = bool(bp.get("daily_block_stale_merge", True))
    bp["daily_high_dup_official_only"] = bool(bp.get("daily_high_dup_official_only", True))
    bp["daily_high_dup_similarity_threshold"] = round(
        max(0.75, min(0.99, float(bp.get("daily_high_dup_similarity_threshold", 0.90)))), 3
    )
    bp["daily_high_dup_text_overlap_threshold"] = round(
        max(0.40, min(0.98, float(bp.get("daily_high_dup_text_overlap_threshold", 0.72)))), 3
    )
    bp["daily_max_sources_per_card"] = int(max(2, min(15, int(bp.get("daily_max_sources_per_card", 5)))))
    bp["daily_noise_cosine_threshold"] = round(
        max(0.0, min(0.95, float(bp.get("daily_noise_cosine_threshold", 0.55)))), 3
    )
    bp["daily_resynthesis_deep_min_importance"] = int(
        max(1, min(6, int(bp.get("daily_resynthesis_deep_min_importance", 4))))
    )
    t_depth = str(bp.get("daily_tavily_open_web_depth") or "basic").strip().lower()
    bp["daily_tavily_open_web_depth"] = t_depth if t_depth in ("basic", "advanced") else "basic"
    v_sched = str(bp.get("daily_vendor_lane_schedule") or "alternate_days").strip().lower()
    bp["daily_vendor_lane_schedule"] = (
        v_sched if v_sched in ("alternate_days", "weekly", "daily", "off") else "alternate_days"
    )
    bp["daily_pregen_tiered_enabled"] = bool(bp.get("daily_pregen_tiered_enabled", True))
    bp["daily_pregen_detail_min_importance"] = int(
        max(1, min(6, int(bp.get("daily_pregen_detail_min_importance", 4))))
    )
    bp["daily_allow_gemini_grounding"] = bool(bp.get("daily_allow_gemini_grounding", False))
    bp["interactive_allow_gemini_grounding"] = bool(bp.get("interactive_allow_gemini_grounding", True))
    pol["batch_policy"] = bp

    pricing = pol.get("pricing_usd_per_1m") or {}
    clean_pricing: dict[str, dict[str, Any]] = {}
    for model_name, spec in pricing.items():
        if not isinstance(spec, dict) or not str(model_name).strip():
            continue
        mkey = str(model_name).strip()
        entry: dict[str, Any] = {
            "tier": str(spec.get("tier") or "fast").strip().lower(),
            "input": round(max(0.0, float(spec.get("input", 0.0))), 6),
            "output": round(max(0.0, float(spec.get("output", 0.0))), 6),
            "cached_input": round(max(0.0, float(spec.get("cached_input", 0.0))), 6),
        }
        if spec.get("long_context_threshold"):
            entry["long_context_threshold"] = int(max(1000, int(spec["long_context_threshold"])))
            entry["long_input"] = round(max(0.0, float(spec.get("long_input", entry["input"]))), 6)
            entry["long_output"] = round(max(0.0, float(spec.get("long_output", entry["output"]))), 6)
        clean_pricing[mkey] = entry
    for req_default in ("_default_fast", "_default_deep", "_default_embedding"):
        if req_default not in clean_pricing:
            clean_pricing[req_default] = copy.deepcopy(DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"][req_default])
    pol["pricing_usd_per_1m"] = clean_pricing
    return pol


def resolve_model_pricing(model: str, policy: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Resolve pricing spec for a model name with exact, prefix, and tier-fallback matching."""
    pricing = policy.get("pricing_usd_per_1m") or DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]
    raw = str(model or "").strip()
    lower = raw.lower()

    if raw in pricing:
        return pricing[raw], raw
    for k, v in pricing.items():
        if k.lower() == lower:
            return v, k
    # Prefix match (e.g., gemini-2.5-flash-preview-05-20 -> gemini-2.5-flash)
    for k, v in sorted(pricing.items(), key=lambda kv: len(kv[0]), reverse=True):
        if k.startswith("_"):
            continue
        if lower.startswith(k.lower()):
            return v, k

    if "embed" in lower:
        return (
            pricing.get("_default_embedding", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_embedding"]),
            "_default_embedding",
        )
    if "lite" in lower and "gemini-3.5-flash-lite" in pricing:
        return pricing["gemini-3.5-flash-lite"], "gemini-3.5-flash-lite"
    if any(tok in lower for tok in ("neon", "pro", "ultra", "deep", "opus")):
        return (
            pricing.get("_default_deep", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_deep"]),
            "_default_deep",
        )
    return (
        pricing.get("_default_fast", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_fast"]),
        "_default_fast",
    )


def calculate_call_cost(
    *,
    model: str,
    policy: dict[str, Any],
    input_tokens: int = 0,
    output_tokens: int = 0,
    thoughts_tokens: int = 0,
    cached_input_tokens: int = 0,
    grounding_requests: int = 0,
    is_local_free: bool = False,
) -> dict[str, Any]:
    """Compute exact USD and EUR cost for a single LLM/embedding/grounding call."""
    rate = float(policy.get("usd_to_eur_rate", 0.92))
    if is_local_free:
        return {
            "cost_usd": 0.0,
            "cost_eur": 0.0,
            "pricing_key": "local_free",
            "input_rate_per_1m": 0.0,
            "output_rate_per_1m": 0.0,
        }

    spec, matched_key = resolve_model_pricing(model, policy)
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = max(0, min(in_tok, int(cached_input_tokens or 0)))
    billable_in_tok = max(0, in_tok - cached_tok)
    out_tok = max(0, int(output_tokens or 0))
    thought_tok = max(0, int(thoughts_tokens or 0))
    billable_out_tok = out_tok + thought_tok

    threshold = int(spec.get("long_context_threshold") or 0)
    use_long = bool(threshold > 0 and in_tok > threshold)
    in_rate = float(spec.get("long_input", spec.get("input", 0.0)) if use_long else spec.get("input", 0.0))
    out_rate = float(spec.get("long_output", spec.get("output", 0.0)) if use_long else spec.get("output", 0.0))
    cached_rate = float(spec.get("cached_input", in_rate * 0.25))

    grounding_rate = float(policy.get("grounding_usd_per_1k_requests", 35.0))
    grounding_usd = (max(0, int(grounding_requests or 0)) / 1000.0) * grounding_rate

    cost_usd = (
        (billable_in_tok * in_rate + cached_tok * cached_rate + billable_out_tok * out_rate) / 1_000_000.0
        + grounding_usd
    )
    cost_eur = cost_usd * rate
    return {
        "cost_usd": round(cost_usd, 6),
        "cost_eur": round(cost_eur, 6),
        "pricing_key": matched_key,
        "input_rate_per_1m": in_rate,
        "output_rate_per_1m": out_rate,
    }


def extract_usage_metadata(response: Any) -> dict[str, Any]:
    """Extract token counts from a google-genai response's usage_metadata safely."""
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return {}
    out: dict[str, Any] = {}
    for field in (
        "prompt_token_count",
        "candidates_token_count",
        "thoughts_token_count",
        "cached_content_token_count",
        "tool_use_prompt_token_count",
        "total_token_count",
    ):
        val = getattr(meta, field, None)
        if val is not None:
            try:
                out[field] = int(val)
            except (TypeError, ValueError):
                pass
    return out
