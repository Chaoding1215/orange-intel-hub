"""LLM Budget Management, Pre-Flight Cost Estimation, Actual Token Accounting & Batch Guardrails.

Zero-database dual-track persistence:
- Policy & pricing config : config/budget_policy.json (synced to Drive via StorageBackend)
- Monthly append ledger   : data/analytics/budget/YYYY-MM/ledger.jsonl
- Current hot summary     : data/analytics/budget/summary_current.json
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import math
import os
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Iterator

from backend.config_utils import (
    Settings,
    atomic_write_json,
    load_dimensions,
    load_taxonomy,
    load_watchlist,
    read_json,
    today_utc,
    utc_now,
    utc_now_iso,
)
from backend.core.security import (
    OutboundURLBlockedError,
    safe_http_fetch,
    validate_safe_outbound_url,
)
from backend.storage.base import StorageReadError

logger = logging.getLogger(__name__)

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
        return pricing.get("_default_embedding", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_embedding"]), "_default_embedding"
    if "lite" in lower and "gemini-3.5-flash-lite" in pricing:
        return pricing["gemini-3.5-flash-lite"], "gemini-3.5-flash-lite"
    if any(tok in lower for tok in ("neon", "pro", "ultra", "deep", "opus")):
        return pricing.get("_default_deep", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_deep"]), "_default_deep"
    return pricing.get("_default_fast", DEFAULT_BUDGET_POLICY["pricing_usd_per_1m"]["_default_fast"]), "_default_fast"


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


# ---------------------------------------------------------------------------
# Context-Isolated Thread-Safe Cost Session (Active Per-Task Accounting)
# ---------------------------------------------------------------------------

_ACTIVE_COST_SESSION: contextvars.ContextVar["CostSession | None"] = contextvars.ContextVar(
    "oih_active_cost_session", default=None
)


def get_active_cost_session() -> "CostSession | None":
    return _ACTIVE_COST_SESSION.get()


@contextlib.contextmanager
def bind_cost_session(session: "CostSession | None") -> Iterator["CostSession | None"]:
    """Bind an existing CostSession into the current thread/context (useful for ThreadPoolExecutor workers)."""
    token = _ACTIVE_COST_SESSION.set(session)
    try:
        yield session
    finally:
        _ACTIVE_COST_SESSION.reset(token)


class CostSession:
    """Thread-safe per-task LLM cost accumulator and optional runtime guardrail."""

    def __init__(
        self,
        *,
        task_type: str,
        label: str,
        policy: dict[str, Any],
        trigger_source: str = "interactive",
        estimated_eur: float = 0.0,
        estimated_high_eur: float = 0.0,
        soft_cap_eur: float | None = None,
        hard_cap_eur: float | None = None,
        initial_degraded_mode: bool = False,
        budget_actions: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        self.task_id = f"cost_{utc_now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.task_type = str(task_type or "unknown")
        self.label = str(label or TASK_TYPE_LABELS.get(self.task_type, self.task_type))
        self.trigger_source = str(trigger_source or "interactive")
        self.policy = copy.deepcopy(policy)
        self.estimated_eur = round(max(0.0, float(estimated_eur or 0.0)), 6)
        self.estimated_high_eur = round(max(self.estimated_eur, float(estimated_high_eur or 0.0)), 6)
        self.soft_cap_eur = float(soft_cap_eur) if soft_cap_eur is not None else None
        self.hard_cap_eur = float(hard_cap_eur) if hard_cap_eur is not None else None
        self.degraded_mode = bool(initial_degraded_mode)
        self.hard_capped = False
        self.budget_actions: list[str] = list(budget_actions or [])
        self.meta: dict[str, Any] = dict(meta or {})
        self.started_at = utc_now_iso()
        self._started_mono = time.monotonic()
        self.finished_at: str | None = None
        self.status: str = "running"

        self._lock = threading.Lock()
        self._calls: list[dict[str, Any]] = []
        self._actual_eur: float = 0.0
        self._actual_usd: float = 0.0

    @property
    def actual_eur(self) -> float:
        with self._lock:
            return round(self._actual_eur, 6)

    @property
    def actual_usd(self) -> float:
        with self._lock:
            return round(self._actual_usd, 6)

    @property
    def total_calls(self) -> int:
        with self._lock:
            return len(self._calls)

    def should_downgrade_deep(self) -> bool:
        with self._lock:
            if self.degraded_mode:
                return True
            if self.soft_cap_eur is not None and self._actual_eur >= self.soft_cap_eur:
                self.degraded_mode = True
                if "runtime_degrade_fast_only" not in self.budget_actions:
                    self.budget_actions.append("runtime_degrade_fast_only")
                return True
            return False

    def is_hard_capped(self) -> bool:
        with self._lock:
            if self.hard_capped:
                return True
            if self.hard_cap_eur is not None and self._actual_eur >= self.hard_cap_eur:
                self.hard_capped = True
                if "runtime_hard_cap_reached" not in self.budget_actions:
                    self.budget_actions.append("runtime_hard_cap_reached")
                return True
            return False

    def remaining_cap_eur(self) -> float | None:
        with self._lock:
            if self.hard_cap_eur is None:
                return None
            return round(max(0.0, self.hard_cap_eur - self._actual_eur), 6)

    def check_can_invoke(self, *, purpose: str = "", operation: str = "generate") -> None:
        """Raise BudgetHardCapExceededError if scheduled batch job already hit its hard cap."""
        if operation == "embedding":
            # Embeddings are very low cost and required for dedup/archival integrity; only block generate calls
            return
        if self.is_hard_capped():
            raise BudgetHardCapExceededError(
                actual_eur=self.actual_eur,
                hard_cap_eur=float(self.hard_cap_eur or 0.0),
                purpose=purpose,
            )

    def add_action(self, action: str) -> None:
        with self._lock:
            if action and action not in self.budget_actions:
                self.budget_actions.append(action)

    def record_call(
        self,
        *,
        model: str,
        operation: str,
        purpose: str = "llm_call",
        input_tokens: int = 0,
        output_tokens: int = 0,
        thoughts_tokens: int = 0,
        cached_input_tokens: int = 0,
        grounding_requests: int = 0,
        token_source: str = "usage_metadata",
        latency_ms: int = 0,
        degraded_from: str | None = None,
        is_local_free: bool = False,
    ) -> dict[str, Any]:
        cost_info = calculate_call_cost(
            model=model,
            policy=self.policy,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            thoughts_tokens=thoughts_tokens,
            cached_input_tokens=cached_input_tokens,
            grounding_requests=grounding_requests,
            is_local_free=is_local_free,
        )
        entry: dict[str, Any] = {
            "ts": utc_now_iso(),
            "model": str(model),
            "operation": str(operation),
            "purpose": str(purpose or "llm_call"),
            "purpose_label": PURPOSE_LABELS.get(str(purpose or "llm_call"), str(purpose or "LLM 调用")),
            "input_tokens": max(0, int(input_tokens or 0)),
            "cached_input_tokens": max(0, int(cached_input_tokens or 0)),
            "output_tokens": max(0, int(output_tokens or 0)),
            "thoughts_tokens": max(0, int(thoughts_tokens or 0)),
            "grounding_requests": max(0, int(grounding_requests or 0)),
            "cost_usd": cost_info["cost_usd"],
            "cost_eur": cost_info["cost_eur"],
            "pricing_key": cost_info["pricing_key"],
            "token_source": str(token_source),
            "latency_ms": max(0, int(latency_ms or 0)),
        }
        if degraded_from and degraded_from != model:
            entry["degraded_from"] = degraded_from

        with self._lock:
            self._calls.append(entry)
            self._actual_eur += cost_info["cost_eur"]
            self._actual_usd += cost_info["cost_usd"]
            if self.soft_cap_eur is not None and self._actual_eur >= self.soft_cap_eur and not self.degraded_mode:
                self.degraded_mode = True
                if "runtime_degrade_fast_only" not in self.budget_actions:
                    self.budget_actions.append("runtime_degrade_fast_only")
            if self.hard_cap_eur is not None and self._actual_eur >= self.hard_cap_eur and not self.hard_capped:
                self.hard_capped = True
                if "runtime_hard_cap_reached" not in self.budget_actions:
                    self.budget_actions.append("runtime_hard_cap_reached")
        return entry

    def summarize(self, *, include_calls: bool = True, max_calls_detail: int = 80) -> dict[str, Any]:
        with self._lock:
            calls_copy = list(self._calls)
            actual_eur = round(self._actual_eur, 6)
            actual_usd = round(self._actual_usd, 6)
            degraded = bool(self.degraded_mode)
            hard_capped = bool(self.hard_capped)
            actions = list(self.budget_actions)

        by_model_map: dict[str, dict[str, Any]] = {}
        by_purpose_map: dict[str, dict[str, Any]] = {}
        tot_in = 0
        tot_cached = 0
        tot_out = 0
        tot_thoughts = 0
        tot_embed = 0
        tot_grounding = 0
        has_fallback_estimate = False

        for c in calls_copy:
            m = c["model"]
            p = c["purpose"]
            is_emb = c["operation"] == "embedding"
            if c.get("token_source") != "usage_metadata" and not is_emb:
                has_fallback_estimate = True

            if is_emb:
                tot_embed += c["input_tokens"]
            else:
                tot_in += c["input_tokens"]
            tot_cached += c["cached_input_tokens"]
            tot_out += c["output_tokens"]
            tot_thoughts += c["thoughts_tokens"]
            tot_grounding += c["grounding_requests"]

            bm = by_model_map.setdefault(
                m,
                {
                    "model": m,
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "thoughts_tokens": 0,
                    "grounding_requests": 0,
                    "cost_usd": 0.0,
                    "cost_eur": 0.0,
                },
            )
            bm["calls"] += 1
            bm["input_tokens"] += c["input_tokens"]
            bm["cached_input_tokens"] += c["cached_input_tokens"]
            bm["output_tokens"] += c["output_tokens"]
            bm["thoughts_tokens"] += c["thoughts_tokens"]
            bm["grounding_requests"] += c["grounding_requests"]
            bm["cost_usd"] = round(bm["cost_usd"] + c["cost_usd"], 6)
            bm["cost_eur"] = round(bm["cost_eur"] + c["cost_eur"], 6)

            bp = by_purpose_map.setdefault(
                p,
                {
                    "purpose": p,
                    "label": c["purpose_label"],
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "thoughts_tokens": 0,
                    "cost_eur": 0.0,
                },
            )
            bp["calls"] += 1
            bp["input_tokens"] += c["input_tokens"]
            bp["output_tokens"] += c["output_tokens"]
            bp["thoughts_tokens"] += c["thoughts_tokens"]
            bp["cost_eur"] = round(bp["cost_eur"] + c["cost_eur"], 6)

        by_model = sorted(by_model_map.values(), key=lambda x: x["cost_eur"], reverse=True)
        by_purpose = sorted(by_purpose_map.values(), key=lambda x: x["cost_eur"], reverse=True)
        elapsed_sec = round(max(0.0, time.monotonic() - self._started_mono), 2)

        summary: dict[str, Any] = {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "task_type_label": TASK_TYPE_LABELS.get(self.task_type, self.task_type),
            "label": self.label,
            "trigger_source": self.trigger_source,
            "status": self.status,
            "currency": "EUR",
            "usd_to_eur_rate": float(self.policy.get("usd_to_eur_rate", 0.92)),
            "estimated_eur": self.estimated_eur,
            "estimated_high_eur": self.estimated_high_eur,
            "actual_eur": actual_eur,
            "actual_usd": actual_usd,
            "variance_eur": round(actual_eur - self.estimated_eur, 6),
            "total_calls": len(calls_copy),
            "tokens": {
                "input": tot_in,
                "cached_input": tot_cached,
                "output": tot_out,
                "thoughts": tot_thoughts,
                "embedding": tot_embed,
                "total": tot_in + tot_out + tot_thoughts + tot_embed,
                "grounding_requests": tot_grounding,
            },
            "has_fallback_estimate": has_fallback_estimate,
            "by_model": by_model,
            "by_purpose": by_purpose,
            "degraded_mode": degraded,
            "hard_capped": hard_capped,
            "budget_actions": actions,
            "soft_cap_eur": self.soft_cap_eur,
            "hard_cap_eur": self.hard_cap_eur,
            "started_at": self.started_at,
            "finished_at": self.finished_at or utc_now_iso(),
            "elapsed_seconds": elapsed_sec,
        }
        if include_calls:
            summary["calls"] = calls_copy[-max_calls_detail:]
            summary["calls_truncated"] = len(calls_copy) > max_calls_detail
        return summary


# ---------------------------------------------------------------------------
# Budget Manager (Policy I/O, Pre-Flight Estimation, Ledger & Alerts)
# ---------------------------------------------------------------------------


class BudgetManager:
    """Centralized budget controller shared by FastAPI web service and Cloud Run Jobs."""

    def __init__(
        self,
        settings: Settings,
        *,
        storage: Any | None = None,
        archive: Any | None = None,
        llm_client: Any | None = None,
        collector: Any | None = None,
    ) -> None:
        self.settings = settings
        self.archive = archive
        self.storage = storage or (archive.storage if archive is not None else None)
        self.llm = llm_client
        self.collector = collector
        self._policy_lock = threading.Lock()
        self._ledger_lock = threading.Lock()
        self._cached_policy: dict[str, Any] | None = None
        self._cached_policy_ts: float = 0.0
        self._confirm_tokens: dict[str, dict[str, Any]] = {}

    def _get_storage(self) -> Any:
        if self.storage is not None:
            return self.storage
        if self.archive is not None:
            self.storage = self.archive.storage
            return self.storage
        from backend.storage_backend import get_shared_storage_backend

        self.storage = get_shared_storage_backend(self.settings)
        return self.storage

    # ------------------------------------------------------------------
    # Policy Load / Save
    # ------------------------------------------------------------------

    def load_policy(self, *, force_reload: bool = False) -> dict[str, Any]:
        with self._policy_lock:
            now = time.monotonic()
            if not force_reload and self._cached_policy is not None and (now - self._cached_policy_ts) < 30.0:
                return copy.deepcopy(self._cached_policy)

        raw: dict[str, Any] | None = None
        if (self.settings.storage_backend or "local").strip().lower() == "gdrive":
            store = self._get_storage()
            # StorageReadError MUST propagate (never silently overwrite cloud policy with local defaults)
            cloud_val = store.read_json("config/budget_policy.json", default=None)
            if isinstance(cloud_val, dict):
                raw = cloud_val
            else:
                seed = read_json(self.settings.config_dir / "budget_policy.json", default=DEFAULT_BUDGET_POLICY)
                raw = seed if isinstance(seed, dict) else DEFAULT_BUDGET_POLICY
                with store.write_lock(
                    owner="budget.seed_policy",
                    domain="config",
                    ttl_seconds=60,
                    wait_timeout_seconds=15.0,
                    invalidate_paths=["config/budget_policy.json"],
                ):
                    rechecked = store.read_json("config/budget_policy.json", default=None)
                    if isinstance(rechecked, dict):
                        raw = rechecked
                    else:
                        store.write_json("config/budget_policy.json", sanitize_policy(raw))
        if raw is None:
            local_val = read_json(self.settings.config_dir / "budget_policy.json", default=None)
            raw = local_val if isinstance(local_val, dict) else DEFAULT_BUDGET_POLICY

        pol = sanitize_policy(raw)
        with self._policy_lock:
            self._cached_policy = pol
            self._cached_policy_ts = time.monotonic()
        return copy.deepcopy(pol)

    def save_policy(self, patch_or_full: dict[str, Any]) -> dict[str, Any]:
        if isinstance(patch_or_full, dict) and "alert_webhook_url" in patch_or_full:
            raw_wh = str(patch_or_full.get("alert_webhook_url") or "").strip()
            if raw_wh:
                validate_safe_outbound_url(raw_wh)

        is_gdrive = (self.settings.storage_backend or "local").strip().lower() == "gdrive"
        if is_gdrive:
            store = self._get_storage()
            with store.write_lock(
                owner="budget.save_policy",
                domain="config",
                ttl_seconds=60,
                wait_timeout_seconds=20.0,
                invalidate_paths=["config/budget_policy.json"],
            ):
                current = self.load_policy(force_reload=True)
                merged = sanitize_policy(_deep_merge_policy(current, patch_or_full))
                if merged.get("alert_webhook_url"):
                    validate_safe_outbound_url(str(merged["alert_webhook_url"]))
                store.write_json("config/budget_policy.json", merged)
        else:
            current = self.load_policy(force_reload=True)
            merged = sanitize_policy(_deep_merge_policy(current, patch_or_full))
            if merged.get("alert_webhook_url"):
                validate_safe_outbound_url(str(merged["alert_webhook_url"]))
            atomic_write_json(self.settings.config_dir / "budget_policy.json", merged)

        with self._policy_lock:
            self._cached_policy = copy.deepcopy(merged)
            self._cached_policy_ts = time.monotonic()
        return merged

    # ------------------------------------------------------------------
    # Confirmation Tokens
    # ------------------------------------------------------------------

    def issue_confirm_token(self, task_type: str, estimated_high_eur: float) -> str:
        token = f"bgt_{uuid.uuid4().hex[:14]}"
        now = time.monotonic()
        with self._policy_lock:
            # Prune expired tokens
            expired = [k for k, v in self._confirm_tokens.items() if now - float(v.get("ts", 0)) > 900.0]
            for k in expired:
                self._confirm_tokens.pop(k, None)
            self._confirm_tokens[token] = {
                "task_type": task_type,
                "estimated_high_eur": round(float(estimated_high_eur), 6),
                "ts": now,
            }
        return token

    def validate_confirm_token(self, token: str | None, *, task_type: str | None = None) -> bool:
        if not token:
            return False
        t = str(token).strip()
        if not t:
            return False
        with self._policy_lock:
            rec = self._confirm_tokens.get(t)
            if not rec:
                return False
            if time.monotonic() - float(rec.get("ts", 0)) > 900.0:
                self._confirm_tokens.pop(t, None)
                return False
            if task_type and rec.get("task_type") != task_type:
                return False
            return True

    # ------------------------------------------------------------------
    # Pre-Flight Cost Estimation (All 12 Task Types)
    # ------------------------------------------------------------------

    def _step_cost(
        self,
        *,
        step: str,
        purpose: str,
        model: str,
        calls: int,
        avg_input_tokens: int,
        avg_output_tokens: int,
        avg_thoughts_tokens: int = 0,
        policy: dict[str, Any],
        is_local_free: bool = False,
    ) -> dict[str, Any]:
        calls_n = max(0, int(calls))
        if calls_n == 0:
            return {
                "step": step,
                "purpose": purpose,
                "model": model,
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "thoughts_tokens": 0,
                "cost_usd": 0.0,
                "cost_eur": 0.0,
            }
        tot_in = calls_n * max(0, int(avg_input_tokens))
        tot_out = calls_n * max(0, int(avg_output_tokens))
        tot_th = calls_n * max(0, int(avg_thoughts_tokens))
        c = calculate_call_cost(
            model=model,
            policy=policy,
            input_tokens=tot_in,
            output_tokens=tot_out,
            thoughts_tokens=tot_th,
            is_local_free=is_local_free,
        )
        return {
            "step": step,
            "purpose": purpose,
            "model": model,
            "calls": calls_n,
            "input_tokens": tot_in,
            "output_tokens": tot_out,
            "thoughts_tokens": tot_th,
            "cost_usd": c["cost_usd"],
            "cost_eur": c["cost_eur"],
        }

    def estimate_task(
        self,
        task_type: str,
        params: dict[str, Any] | None = None,
        *,
        include_budget_context: bool = True,
    ) -> dict[str, Any]:
        """Predict LLM call counts, tokens, midpoint EUR & conservative upper-bound EUR."""
        pol = self.load_policy()
        p = dict(params or {})
        ttype = str(task_type or "unknown").strip().lower()
        fast_m = self.settings.gemini_model_fast
        deep_m = self.settings.gemini_model_deep
        emb_m = self.settings.gemini_embedding_model
        is_local_emb = (self.settings.embedding_provider or "gemini").lower() == "ollama"
        has_gemini = bool(
            getattr(self.llm, "has_gemini_key", False)
            if self.llm is not None
            else (self.settings.gemini_api_key and self.settings.gemini_api_key != "your_gemini_api_key_here")
        )

        steps: list[dict[str, Any]] = []
        notes: list[str] = []
        cache_hit = False
        extra_meta: dict[str, Any] = {}

        if not has_gemini:
            notes.append("当前未配置 GEMINI_API_KEY，系统将以零成本启发式/规则模式执行。")
        elif ttype == "refresh":
            # Leverage collector.estimate_scoped_refresh metrics if passed or computed
            scoped_est = p.get("scoped_estimate")
            if not isinstance(scoped_est, dict) and self.collector is not None:
                scoped_est = self.collector.estimate_scoped_refresh(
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
                    self._step_cost(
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
                self._step_cost(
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
                self._step_cost(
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
                    self._step_cost(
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
                    self._step_cost(
                        step=f"增量双 Tab 研判预生成（预计 {pregen_cnt} 条）",
                        purpose="analysis_news",
                        model=fast_m,
                        calls=pregen_cnt * 2,
                        avg_input_tokens=3000,
                        avg_output_tokens=950,
                        policy=pol,
                    )
                )

        elif ttype == "analysis":
            event_id = str(p.get("event_id") or "").strip()
            section = str(p.get("section") or "all").strip().lower()
            force = bool(p.get("force", False))
            char_len = int(p.get("source_chars") or 0)
            if not force and event_id and self.archive is not None:
                try:
                    from backend.services.event_analysis import (
                        _compute_fingerprint,
                        _extract_cached_payload,
                        get_detail_graph_min_sources,
                        load_analysis_bundle_30d,
                    )

                    ev = self.archive.find_event_by_id(event_id)
                    if ev:
                        gmin = get_detail_graph_min_sources()
                        fp = _compute_fingerprint(ev, has_llm=has_gemini, graph_min_sources=gmin)
                        bundle = load_analysis_bundle_30d(self.archive, self.settings, self.llm, force_reload=False)
                        item = (bundle.get("items") or {}).get(event_id)
                        parsed = _extract_cached_payload(item, fp, require_llm=has_gemini) if item else None
                        if parsed is not None:
                            an_c, _ = parsed
                            need_n = section in ("news", "all") and not (an_c.get("news_ready") and an_c.get("news"))
                            need_d = section in ("detail", "all") and not (an_c.get("detail_ready") and an_c.get("detail"))
                            if not need_n and not need_d:
                                cache_hit = True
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
                        self._step_cost(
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
                        self._step_cost(
                            step="生成「详细」多源结构对照",
                            purpose="analysis_detail",
                            model=fast_m,
                            calls=1,
                            avg_input_tokens=int(in_tok * 1.1),
                            avg_output_tokens=1150,
                            policy=pol,
                        )
                    )

        elif ttype == "drilldown_entities":
            char_len = int(p.get("source_chars") or 4500)
            in_tok = max(1500, min(8000, estimate_tokens_from_text("x" * char_len) + 700))
            steps.append(
                self._step_cost(
                    step="信源核心发声实体提取",
                    purpose="drilldown_entities",
                    model=fast_m,
                    calls=1,
                    avg_input_tokens=in_tok,
                    avg_output_tokens=650,
                    policy=pol,
                )
            )

        elif ttype == "drilldown":
            force = bool(p.get("force_refresh", False))
            focus_entities = p.get("focus_entities") or []
            max_ent = max(1, min(6, int(p.get("max_entities") or (len(focus_entities) or 3))))
            ent_cnt = len(focus_entities) if focus_entities else max_ent
            if not focus_entities:
                steps.append(
                    self._step_cost(
                        step="Step 1 · 自动识别待钻取核心实体",
                        purpose="drilldown_entities",
                        model=fast_m,
                        calls=1,
                        avg_input_tokens=2800,
                        avg_output_tokens=650,
                        policy=pol,
                    )
                )
            steps.append(
                self._step_cost(
                    step=f"Step 3 · {ent_cnt} 个实体一年立场演进深度分析",
                    purpose="drilldown_evolution",
                    model=deep_m,
                    calls=ent_cnt,
                    avg_input_tokens=5600,
                    avg_output_tokens=1500,
                    avg_thoughts_tokens=1200,
                    policy=pol,
                )
            )
            if not force:
                notes.append("若命中相同参数历史钻取报告缓存，实际费用为 €0.00。")

        elif ttype == "cluster":
            use_llm = bool(p.get("use_llm_insights", True))
            force_refresh = bool(p.get("force_refresh", False))
            lens_alpha = max(0.0, min(0.25, float(p.get("dimension_lens_alpha") or 0.0)))
            months = max(1, min(12, int(p.get("months") or 3)))
            est_events = int(p.get("event_count") or 0)
            if est_events <= 0 and self.archive is not None:
                try:
                    from backend.core.context_loader import EventContextLoader

                    est_events = EventContextLoader(self.archive).count_recent_events(months=months)
                except Exception:
                    est_events = months * 35
            if lens_alpha > 0.0:
                cfg_store = self.storage if (self.storage is not None and self.storage.backend_name != "local") else None
                dim_cnt = len(load_dimensions(self.settings, storage=cfg_store))
                steps.append(
                    self._step_cost(
                        step=f"维度引导透镜原型向量（{dim_cnt} 个维度，alpha={lens_alpha:.2f}）",
                        purpose="embedding",
                        model=emb_m,
                        calls=max(1, dim_cnt),
                        avg_input_tokens=110,
                        avg_output_tokens=0,
                        policy=pol,
                        is_local_free=is_local_emb,
                    )
                )
            if not use_llm:
                notes.append("已关闭 LLM 簇级洞察，仅执行本地 UMAP/HDBSCAN 数学聚类（€0.00）。")
            else:
                cluster_cnt = max(2, min(18, max(3, est_events // 8)))
                steps.append(
                    self._step_cost(
                        step=f"近 {months} 个月（约 {est_events} 条事件）预计 {cluster_cnt} 个语义簇深度洞察",
                        purpose="cluster_insight",
                        model=deep_m,
                        calls=cluster_cnt,
                        avg_input_tokens=2400,
                        avg_output_tokens=850,
                        avg_thoughts_tokens=700,
                        policy=pol,
                    )
                )
                if not force_refresh:
                    notes.append("稳态簇（与上次聚类 Jaccard ≥ 0.90）将 0 成本复用历史洞察，实际费用通常显著低于上限。")

        elif ttype == "resynthesize":
            months = max(1, min(6, int(p.get("months") or 3)))
            multi_cnt = int(p.get("multi_source_count") or 0)
            if multi_cnt <= 0 and self.archive is not None:
                try:
                    from backend.core.context_loader import EventContextLoader

                    multi_cnt = EventContextLoader(self.archive).count_recent_events(
                        months=months,
                        only_multi_source=True,
                    )
                except Exception:
                    multi_cnt = 12
            target_cnt = max(0, min(40, multi_cnt))
            steps.append(
                self._step_cost(
                    step=f"多源交叉深度重合成（预计 {target_cnt} 条多源事件）",
                    purpose="multi_source_resynthesis",
                    model=deep_m,
                    calls=target_cnt,
                    avg_input_tokens=4800,
                    avg_output_tokens=1100,
                    avg_thoughts_tokens=900,
                    policy=pol,
                )
            )

        elif ttype == "export_brief":
            use_llm = bool(p.get("use_llm", True))
            ev_ids = p.get("event_ids") or []
            n_ev = max(1, len(ev_ids))
            if not use_llm:
                notes.append("未启用 LLM 执行摘要，直接结构化导出（€0.00）。")
            else:
                in_tok = min(32000, 800 + n_ev * 240)
                steps.append(
                    self._step_cost(
                        step=f"生成 {n_ev} 条情报专题简报执行摘要",
                        purpose="export_brief",
                        model=fast_m,
                        calls=1,
                        avg_input_tokens=in_tok,
                        avg_output_tokens=1200,
                        policy=pol,
                    )
                )

        elif ttype == "private_inspect":
            entry_cnt = max(1, int(p.get("entry_count") or 1))
            avg_chars = max(300, int(p.get("avg_chars") or 1800))
            in_tok = min(8000, estimate_tokens_from_text("x" * avg_chars) + 1200)
            steps.append(
                self._step_cost(
                    step=f"私有信源向量查重（{entry_cnt} 条）",
                    purpose="embedding",
                    model=emb_m,
                    calls=entry_cnt,
                    avg_input_tokens=min(1000, estimate_tokens_from_text("x" * avg_chars)),
                    avg_output_tokens=0,
                    policy=pol,
                    is_local_free=is_local_emb,
                )
            )
            steps.append(
                self._step_cost(
                    step=f"私有信源联网核验与冲突裁决（{entry_cnt} 条）",
                    purpose="private_inspect",
                    model=fast_m,
                    calls=entry_cnt,
                    avg_input_tokens=in_tok,
                    avg_output_tokens=850,
                    policy=pol,
                )
            )

        elif ttype == "private_commit":
            item_cnt = max(0, int(p.get("item_count") or 1))
            steps.append(
                self._step_cost(
                    step=f"私有信源向量化入库（{item_cnt} 条）",
                    purpose="embedding",
                    model=emb_m,
                    calls=item_cnt,
                    avg_input_tokens=420,
                    avg_output_tokens=0,
                    policy=pol,
                    is_local_free=is_local_emb,
                )
            )

        elif ttype == "dimension_analyze":
            dim_cnt = max(4, int(p.get("dimension_count") or 8))
            steps.append(
                self._step_cost(
                    step=f"维度语义向量重叠计算（{dim_cnt + 1} 段文本）",
                    purpose="embedding",
                    model=emb_m,
                    calls=dim_cnt + 1,
                    avg_input_tokens=120,
                    avg_output_tokens=0,
                    policy=pol,
                    is_local_free=is_local_emb,
                )
            )
            steps.append(
                self._step_cost(
                    step="维度重叠边界改写建议（重叠 ≥30% 时触发）",
                    purpose="dimension_rewrite",
                    model=fast_m,
                    calls=1,
                    avg_input_tokens=1600,
                    avg_output_tokens=550,
                    policy=pol,
                )
            )

        elif ttype == "dimension_reclassify":
            months = max(1, min(12, int(p.get("months") or 3)))
            batch_size = max(1, min(30, int(p.get("batch_size") or 15)))
            dim_codes = [str(c).strip().upper() for c in (p.get("dimension_codes") or []) if str(c).strip()]
            cfg_store = self.storage if (self.storage is not None and self.storage.backend_name != "local") else None
            all_dims = load_dimensions(self.settings, storage=cfg_store)
            target_dim_cnt = len(dim_codes) if dim_codes else max(1, len(all_dims))

            steps.append(
                self._step_cost(
                    step=f"Stage 1 · 目标维度查询向量生成（{target_dim_cnt} 个维度，零网页重抓）",
                    purpose="embedding",
                    model=emb_m,
                    calls=target_dim_cnt,
                    avg_input_tokens=110,
                    avg_output_tokens=0,
                    policy=pol,
                    is_local_free=is_local_emb,
                )
            )

            explicit_cand = p.get("candidate_count")
            if explicit_cand is not None:
                cand_cnt = max(0, int(explicit_cand))
            else:
                total_events = int(p.get("event_count") or 0)
                if total_events <= 0 and self.archive is not None:
                    try:
                        from backend.core.context_loader import EventContextLoader

                        total_events = EventContextLoader(self.archive).count_recent_events(months=months)
                    except Exception:
                        total_events = months * 35
                # Stage 1 vector + lexical funnel filters down to a subset of historical events
                ratio = 0.35 if dim_codes else 0.65
                cand_cnt = max(1, int(round(total_events * ratio))) if total_events > 0 else 0

            batch_calls = (cand_cnt + batch_size - 1) // batch_size if cand_cnt > 0 else 0
            if batch_calls > 0:
                avg_items_per_batch = max(1, min(batch_size, cand_cnt))
                steps.append(
                    self._step_cost(
                        step=f"Stage 2 · 候选事件快模型批量复核（约 {cand_cnt} 条 / {batch_calls} 批，{batch_size} 条/批）",
                        purpose="dimension_reclassify",
                        model=fast_m,
                        calls=batch_calls,
                        avg_input_tokens=900 + avg_items_per_batch * 135,
                        avg_output_tokens=220 + avg_items_per_batch * 45,
                        policy=pol,
                    )
                )
            else:
                notes.append("当前时间窗口内无待回填候选事件，无需调用 LLM（€0.00）。")
            notes.append("全程 0 次外部网页重抓，未命中 Stage 1 向量/关键词初筛的历史事件 0 次 LLM 调用。")

        elif ttype in ("watchlist_preview", "archive_query"):
            q = str(p.get("semantic_query") or p.get("query") or "").strip()
            if q:
                steps.append(
                    self._step_cost(
                        step="语义检索向量化",
                        purpose="embedding",
                        model=emb_m,
                        calls=1,
                        avg_input_tokens=max(32, estimate_tokens_from_text(q)),
                        avg_output_tokens=0,
                        policy=pol,
                        is_local_free=is_local_emb,
                    )
                )

        elif ttype == "pregenerate_analysis":
            pending_cnt = max(0, int(p.get("pending_count") or 0))
            if pending_cnt == 0 and self.archive is not None:
                try:
                    feed, _ = self.archive.load_active_feed(include_embeddings=False)
                    pending_cnt = len(feed.get("events") or [])
                except Exception:
                    pending_cnt = 20
            steps.append(
                self._step_cost(
                    step=f"批量双 Tab 研判预生成（预计 {pending_cnt} 条事件 × 2 段）",
                    purpose="analysis_news",
                    model=fast_m,
                    calls=pending_cnt * 2,
                    avg_input_tokens=3200,
                    avg_output_tokens=1050,
                    policy=pol,
                )
            )

        elif ttype == "daily":
            economy_mode = bool(p.get("economy_mode", False))
            bu_filter = str(p.get("bu") or "ALL").upper()
            taxonomy = load_taxonomy(self.settings)
            bu_map = taxonomy.get("business_units") or {}
            bu_cnt = 1 if (bu_filter != "ALL" and bu_filter in bu_map) else max(1, len(bu_map))
            wl = load_watchlist(self.settings, storage=self.storage) if self.storage is not None else load_watchlist(self.settings)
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
                self._step_cost(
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
                self._step_cost(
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
                    self._step_cost(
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
                self._step_cost(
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
            pregen_calls = (
                int(max(pregen_cnt, round(pregen_cnt * 1.35)))
                if pregen_tiered
                else pregen_cnt * 2
            )
            steps.append(
                self._step_cost(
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
                hist_avg = self._get_historical_task_avg_eur("daily", limit=7)
                if hist_avg is not None and hist_avg > 0:
                    extra_meta["historical_daily_avg_eur"] = round(hist_avg, 4)

        expected_usd = round(sum(s["cost_usd"] for s in steps), 6)
        expected_eur = round(sum(s["cost_eur"] for s in steps), 6)
        # Blend structural daily estimate with recent EMWA if available
        if ttype == "daily" and "historical_daily_avg_eur" in extra_meta:
            hist_eur = float(extra_meta["historical_daily_avg_eur"])
            expected_eur = round(expected_eur * 0.5 + hist_eur * 0.5, 6)
            rate = float(pol.get("usd_to_eur_rate", 0.92)) or 0.92
            expected_usd = round(expected_eur / rate, 6)

        mult = float(pol.get("upper_bound_multiplier", 1.35))
        # Apply slightly higher headroom when deep reasoning models are involved (thinking token variance)
        has_deep = any(s["calls"] > 0 and s["model"] == deep_m for s in steps)
        eff_mult = max(mult, 1.45) if has_deep else mult
        low_eur = round(expected_eur * 0.72, 6)
        high_eur = round(expected_eur * eff_mult, 6)

        threshold_eur = float(pol.get("confirm_threshold_eur", 1.0))
        confirm_basis = str(pol.get("confirm_basis", "upper_bound"))
        decision_eur = high_eur if confirm_basis == "upper_bound" else expected_eur
        requires_confirmation = bool(decision_eur > threshold_eur)

        confirm_token = (
            self.issue_confirm_token(ttype, high_eur) if requires_confirmation else ""
        )

        result: dict[str, Any] = {
            "task_type": ttype,
            "task_type_label": TASK_TYPE_LABELS.get(ttype, ttype),
            "currency": "EUR",
            "usd_to_eur_rate": float(pol.get("usd_to_eur_rate", 0.92)),
            "has_gemini_key": has_gemini,
            "cache_hit": cache_hit,
            "estimated_usd": expected_usd,
            "estimated_eur": expected_eur,
            "estimated_low_eur": low_eur,
            "estimated_high_eur": high_eur,
            "confirm_basis": confirm_basis,
            "decision_eur": decision_eur,
            "confirm_threshold_eur": threshold_eur,
            "requires_confirmation": requires_confirmation,
            "confirm_token": confirm_token,
            "total_estimated_calls": sum(s["calls"] for s in steps),
            "breakdown": steps,
            "notes": notes,
            **extra_meta,
        }

        if include_budget_context:
            try:
                snap = self.get_summary(include_recent=False)
                bp = pol.get("batch_policy") or {}
                monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
                month_eur = float(snap.get("month_eur", 0.0))
                today_eur = float(snap.get("today_eur", 0.0))
                result["budget_context"] = {
                    "today_eur": round(today_eur, 4),
                    "month_eur": round(month_eur, 4),
                    "monthly_cap_eur": monthly_cap,
                    "monthly_ratio_after": round((month_eur + high_eur) / monthly_cap, 4) if monthly_cap > 0 else 0.0,
                }
            except Exception:
                pass
        return result

    def enforce_confirmation_gate(
        self,
        task_type: str,
        params: dict[str, Any] | None = None,
        *,
        confirmed: bool = False,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Compute pre-flight estimate and raise BudgetConfirmationRequiredError if > threshold & unconfirmed."""
        est = self.estimate_task(task_type, params, include_budget_context=True)
        if est.get("requires_confirmation"):
            is_ok = bool(confirmed) or self.validate_confirm_token(confirm_token, task_type=task_type)
            if not is_ok:
                raise BudgetConfirmationRequiredError(est)
        return est

    # ------------------------------------------------------------------
    # Scheduled Batch Preflight Decision (Strategy A: auto_degrade)
    # ------------------------------------------------------------------

    def evaluate_scheduled_batch(
        self,
        task_type: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate scheduled job budget guardrails before execution (Strategy A/B/C)."""
        pol = self.load_policy()
        bp = pol.get("batch_policy") or {}
        strategy = str(bp.get("strategy") or "auto_degrade")
        soft_warn = float(bp.get("daily_run_soft_warn_eur", 1.0))
        hard_cap = float(bp.get("daily_run_hard_cap_eur", 1.5))
        daily_total_cap = float(bp.get("daily_total_cap_eur", 3.0))
        monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
        degrade_ratio = float(bp.get("degrade_trigger_ratio", 0.7))

        summary = self.get_summary(include_recent=False)
        today_spent = float(summary.get("today_eur", 0.0))
        month_spent = float(summary.get("month_eur", 0.0))
        remaining_daily = max(0.0, daily_total_cap - today_spent)
        remaining_monthly = max(0.0, monthly_cap - month_spent)
        effective_hard_cap = round(min(hard_cap, remaining_daily, remaining_monthly), 4)
        effective_soft_cap = round(min(soft_warn, effective_hard_cap * degrade_ratio), 4)

        full_est = self.estimate_task(task_type, {**(params or {}), "economy_mode": False}, include_budget_context=False)
        econ_est = (
            self.estimate_task(task_type, {**(params or {}), "economy_mode": True}, include_budget_context=False)
            if task_type == "daily"
            else full_est
        )

        decision = "run_normal"
        economy_mode = False
        actions: list[str] = []
        reason = "预算充裕，按标准全量模式执行"

        if remaining_monthly <= 0.005 or remaining_daily <= 0.005:
            if strategy == "strict_skip":
                decision = "skip"
                actions.append("preflight_skip_budget_exhausted")
                reason = f"日/月预算已耗尽（本日 €{today_spent:.2f}/€{daily_total_cap:.2f}，本月 €{month_spent:.2f}/€{monthly_cap:.2f}），按 strict_skip 跳过执行"
            else:
                decision = "run_degraded"
                economy_mode = True
                actions.append("preflight_hard_cap_zero_heuristic_only")
                reason = f"日/月预算已达上限（本月 €{month_spent:.2f}/€{monthly_cap:.2f}），以经济保底模式执行并拦截高价 LLM 调用"
        elif (
            float(full_est["estimated_high_eur"]) > effective_hard_cap
            or (monthly_cap > 0 and (month_spent / monthly_cap) >= float(bp.get("monthly_warn_ratio", 0.8)))
        ):
            if strategy == "strict_skip":
                decision = "skip"
                actions.append("preflight_skip_over_cap")
                reason = (
                    f"保守上界预估 €{full_est['estimated_high_eur']:.2f} 超过单次/剩余上限 €{effective_hard_cap:.2f}，"
                    "按 strict_skip 暂停等待人工确认"
                )
            elif strategy == "auto_degrade":
                decision = "run_degraded"
                economy_mode = True
                actions.append("preflight_auto_degrade")
                saved = max(0.0, float(full_est["estimated_high_eur"]) - float(econ_est["estimated_high_eur"]))
                reason = (
                    f"保守预估 €{full_est['estimated_high_eur']:.2f} 逼近/超过上限 €{effective_hard_cap:.2f}，"
                    f"自动切换经济模式（预计降至 €{econ_est['estimated_high_eur']:.2f}，节省约 €{saved:.2f}）"
                )
            else:  # cap_runtime
                decision = "run_capped"
                actions.append("preflight_cap_runtime")
                reason = f"按 cap_runtime 启动，运行时达 €{effective_hard_cap:.2f} 自动硬截断"

        chosen_est = econ_est if economy_mode else full_est
        return {
            "strategy": strategy,
            "decision": decision,
            "economy_mode": economy_mode,
            "reason": reason,
            "actions": actions,
            "effective_soft_cap_eur": effective_soft_cap,
            "effective_hard_cap_eur": effective_hard_cap,
            "today_spent_eur": round(today_spent, 4),
            "month_spent_eur": round(month_spent, 4),
            "daily_total_cap_eur": daily_total_cap,
            "monthly_total_cap_eur": monthly_cap,
            "full_estimate": full_est,
            "economy_estimate": econ_est,
            "active_estimate": chosen_est,
        }

    # ------------------------------------------------------------------
    # Session Lifecycle Context Manager
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def track_task(
        self,
        *,
        task_type: str,
        label: str,
        trigger_source: str = "interactive",
        estimate: dict[str, Any] | None = None,
        soft_cap_eur: float | None = None,
        hard_cap_eur: float | None = None,
        initial_degraded_mode: bool = False,
        budget_actions: list[str] | None = None,
        persist_if_zero: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> Iterator[CostSession]:
        pol = self.load_policy()
        est = estimate or {}
        session = CostSession(
            task_type=task_type,
            label=label,
            policy=pol,
            trigger_source=trigger_source,
            estimated_eur=float(est.get("estimated_eur", 0.0)),
            estimated_high_eur=float(est.get("estimated_high_eur", est.get("estimated_eur", 0.0))),
            soft_cap_eur=soft_cap_eur,
            hard_cap_eur=hard_cap_eur,
            initial_degraded_mode=initial_degraded_mode,
            budget_actions=budget_actions,
            meta=meta,
        )
        token = _ACTIVE_COST_SESSION.set(session)
        try:
            yield session
            session.status = "completed"
        except Exception:
            session.status = "failed"
            raise
        finally:
            session.finished_at = utc_now_iso()
            _ACTIVE_COST_SESSION.reset(token)
            if session.total_calls > 0 or persist_if_zero:
                try:
                    self.record_session(session)
                except Exception as exc:
                    logger.warning("Failed to persist budget ledger entry for %s: %s", session.task_id, exc)

    # ------------------------------------------------------------------
    # Ledger Persistence & Aggregation
    # ------------------------------------------------------------------

    def _ledger_rel(self, ym: str) -> str:
        return f"analytics/budget/{ym}/ledger.jsonl"

    def _read_month_ledger(self, ym: str) -> list[dict[str, Any]]:
        try:
            store = self._get_storage()
            rows = store.read_jsonl(self._ledger_rel(ym))
            return [r for r in rows if isinstance(r, dict)]
        except StorageReadError:
            raise
        except Exception as exc:
            logger.warning("Failed reading month ledger %s: %s", ym, exc)
            return []

    def _get_historical_task_avg_eur(self, task_type: str, limit: int = 7) -> float | None:
        ym = today_utc().strftime("%Y-%m")
        try:
            rows = self._read_month_ledger(ym)
            # Also peek previous month if early in the month
            if len(rows) < limit:
                first_of_month = today_utc().replace(day=1)
                prev_ym = (first_of_month - timedelta(days=1)).strftime("%Y-%m")
                rows = self._read_month_ledger(prev_ym) + rows
        except StorageReadError:
            return None
        matched = [
            float(r.get("actual_eur", 0.0))
            for r in rows
            if r.get("task_type") == task_type
            and r.get("status") == "completed"
            and not r.get("degraded_mode")
            and float(r.get("actual_eur", 0.0)) > 0
        ]
        if not matched:
            return None
        tail = matched[-limit:]
        # Exponentially weighted moving average (recent runs weigh more)
        alpha = 0.35
        ewma = tail[0]
        for v in tail[1:]:
            ewma = alpha * v + (1.0 - alpha) * ewma
        return ewma

    def record_session(self, session: CostSession) -> dict[str, Any]:
        """Persist finalized CostSession to monthly ledger.jsonl and refresh summary_current.json."""
        summary_entry = session.summarize(include_calls=True, max_calls_detail=60)
        ts_str = str(summary_entry.get("finished_at") or utc_now_iso())
        ym = ts_str[:7] if len(ts_str) >= 7 else today_utc().strftime("%Y-%m")
        rel = self._ledger_rel(ym)

        with self._ledger_lock:
            store = self._get_storage()
            with store.write_lock(
                owner="budget.record_session",
                domain="analytics_budget",
                ttl_seconds=90,
                wait_timeout_seconds=25.0,
                invalidate_paths=[rel, BUDGET_SUMMARY_REL],
            ):
                # StorageReadError MUST abort write so remote ledger is never overwritten with a 1-row file
                existing = store.read_jsonl(rel)
                existing.append(summary_entry)
                hot_summary = self._rebuild_summary_unlocked(ym=ym, current_month_rows=existing)
                store.write_jsonl(rel, existing)
                store.write_json(BUDGET_SUMMARY_REL, hot_summary)

        self._maybe_send_alerts(summary_entry, hot_summary)
        return summary_entry

    def record_skipped_batch(
        self,
        *,
        task_type: str,
        label: str,
        evaluation: dict[str, Any],
    ) -> dict[str, Any]:
        """Record a skipped scheduled job due to strict_skip budget policy."""
        pol = self.load_policy()
        est = evaluation.get("full_estimate") or {}
        session = CostSession(
            task_type=task_type,
            label=label,
            policy=pol,
            trigger_source="scheduled",
            estimated_eur=float(est.get("estimated_eur", 0.0)),
            estimated_high_eur=float(est.get("estimated_high_eur", 0.0)),
            hard_cap_eur=float(evaluation.get("effective_hard_cap_eur", 0.0)),
            budget_actions=list(evaluation.get("actions") or ["preflight_skip_over_cap"]),
            meta={"skip_reason": evaluation.get("reason")},
        )
        session.status = "skipped_over_budget"
        session.finished_at = utc_now_iso()
        return self.record_session(session)

    def _rebuild_summary_unlocked(
        self,
        *,
        ym: str,
        current_month_rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        pol = self.load_policy()
        bp = pol.get("batch_policy") or {}
        today_str = today_utc().isoformat()
        now_d = today_utc()

        # Gather last 14 days (may span previous month)
        all_rows = list(current_month_rows)
        if now_d.day <= 14:
            prev_ym = (now_d.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            if prev_ym != ym:
                all_rows = self._read_month_ledger(prev_ym) + all_rows

        today_eur = 0.0
        today_calls = 0
        today_tasks = 0
        month_eur = 0.0
        month_usd = 0.0
        month_calls = 0
        month_tasks = 0

        by_task_map: dict[str, dict[str, Any]] = {}
        by_model_map: dict[str, dict[str, Any]] = {}
        by_source_map: dict[str, float] = {"interactive": 0.0, "scheduled": 0.0, "cli": 0.0}
        last_daily_job: dict[str, Any] | None = None

        for r in current_month_rows:
            eur = float(r.get("actual_eur", 0.0))
            usd = float(r.get("actual_usd", 0.0))
            calls = int(r.get("total_calls", 0))
            d_str = str(r.get("finished_at") or r.get("started_at") or "")[:10]
            src = str(r.get("trigger_source") or "interactive")

            month_eur += eur
            month_usd += usd
            month_calls += calls
            month_tasks += 1
            by_source_map[src] = round(by_source_map.get(src, 0.0) + eur, 6)

            if d_str == today_str:
                today_eur += eur
                today_calls += calls
                today_tasks += 1

            tt = str(r.get("task_type") or "unknown")
            bt = by_task_map.setdefault(
                tt,
                {
                    "task_type": tt,
                    "label": TASK_TYPE_LABELS.get(tt, tt),
                    "tasks": 0,
                    "calls": 0,
                    "cost_eur": 0.0,
                },
            )
            bt["tasks"] += 1
            bt["calls"] += calls
            bt["cost_eur"] = round(bt["cost_eur"] + eur, 6)

            for m_item in r.get("by_model") or []:
                m_name = str(m_item.get("model") or "unknown")
                bm = by_model_map.setdefault(
                    m_name,
                    {
                        "model": m_name,
                        "calls": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "thoughts_tokens": 0,
                        "cost_eur": 0.0,
                    },
                )
                bm["calls"] += int(m_item.get("calls", 0))
                bm["input_tokens"] += int(m_item.get("input_tokens", 0))
                bm["output_tokens"] += int(m_item.get("output_tokens", 0))
                bm["thoughts_tokens"] += int(m_item.get("thoughts_tokens", 0))
                bm["cost_eur"] = round(bm["cost_eur"] + float(m_item.get("cost_eur", 0.0)), 6)

            if tt == "daily":
                last_daily_job = {
                    "task_id": r.get("task_id"),
                    "finished_at": r.get("finished_at"),
                    "status": r.get("status"),
                    "estimated_eur": r.get("estimated_eur", 0.0),
                    "actual_eur": eur,
                    "degraded_mode": bool(r.get("degraded_mode", False)),
                    "hard_capped": bool(r.get("hard_capped", False)),
                    "budget_actions": r.get("budget_actions") or [],
                }

        # Build 14-day daily series
        day_buckets: dict[str, dict[str, Any]] = {}
        for offset in range(13, -1, -1):
            d_iso = (now_d - timedelta(days=offset)).isoformat()
            day_buckets[d_iso] = {
                "date": d_iso,
                "total_eur": 0.0,
                "interactive_eur": 0.0,
                "scheduled_eur": 0.0,
                "calls": 0,
                "tasks": 0,
            }
        for r in all_rows:
            d_str = str(r.get("finished_at") or r.get("started_at") or "")[:10]
            if d_str in day_buckets:
                eur = float(r.get("actual_eur", 0.0))
                src = str(r.get("trigger_source") or "interactive")
                b = day_buckets[d_str]
                b["total_eur"] = round(b["total_eur"] + eur, 6)
                if src == "scheduled":
                    b["scheduled_eur"] = round(b["scheduled_eur"] + eur, 6)
                else:
                    b["interactive_eur"] = round(b["interactive_eur"] + eur, 6)
                b["calls"] += int(r.get("total_calls", 0))
                b["tasks"] += 1

        monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
        daily_cap = float(bp.get("daily_total_cap_eur", 3.0))
        monthly_ratio = round(month_eur / monthly_cap, 4) if monthly_cap > 0 else 0.0
        daily_ratio = round(today_eur / daily_cap, 4) if daily_cap > 0 else 0.0

        alerts: list[dict[str, Any]] = []
        if monthly_ratio >= 1.0:
            alerts.append({"level": "danger", "code": "MONTHLY_CAP_REACHED", "message": f"本月 LLM 消耗已达上限（€{month_eur:.2f} / €{monthly_cap:.2f}）"})
        elif monthly_ratio >= float(bp.get("monthly_warn_ratio", 0.8)):
            alerts.append({"level": "warn", "code": "MONTHLY_WARN", "message": f"本月 LLM 消耗已达 {monthly_ratio * 100:.0f}%（€{month_eur:.2f} / €{monthly_cap:.2f}）"})
        if daily_ratio >= 1.0:
            alerts.append({"level": "danger", "code": "DAILY_CAP_REACHED", "message": f"今日 LLM 消耗已达日上限（€{today_eur:.2f} / €{daily_cap:.2f}）"})
        if last_daily_job and (last_daily_job.get("degraded_mode") or last_daily_job.get("hard_capped") or last_daily_job.get("status") == "skipped_over_budget"):
            alerts.append({
                "level": "warn",
                "code": "DAILY_JOB_GUARDRAIL",
                "message": f"最近一次每日批处理触发预算保护（实耗 €{float(last_daily_job.get('actual_eur', 0)):.3f}，状态：{last_daily_job.get('status')}）",
            })

        return {
            "month": ym,
            "today": today_str,
            "updated_at": utc_now_iso(),
            "currency": "EUR",
            "today_eur": round(today_eur, 6),
            "today_calls": today_calls,
            "today_tasks": today_tasks,
            "month_eur": round(month_eur, 6),
            "month_usd": round(month_usd, 6),
            "month_calls": month_calls,
            "month_tasks": month_tasks,
            "monthly_cap_eur": monthly_cap,
            "daily_cap_eur": daily_cap,
            "daily_run_hard_cap_eur": float(bp.get("daily_run_hard_cap_eur", 1.5)),
            "confirm_threshold_eur": float(pol.get("confirm_threshold_eur", 1.0)),
            "monthly_ratio": monthly_ratio,
            "daily_ratio": daily_ratio,
            "by_trigger_source": by_source_map,
            "by_task_type": sorted(by_task_map.values(), key=lambda x: x["cost_eur"], reverse=True),
            "by_model": sorted(by_model_map.values(), key=lambda x: x["cost_eur"], reverse=True),
            "daily_series_14d": list(day_buckets.values()),
            "last_daily_job": last_daily_job,
            "alerts": alerts,
        }

    def get_summary(self, *, include_recent: bool = True, recent_limit: int = 20) -> dict[str, Any]:
        ym = today_utc().strftime("%Y-%m")
        today_str = today_utc().isoformat()
        pol = self.load_policy()
        bp = pol.get("batch_policy") or {}

        store = self._get_storage()
        snap = store.read_json(BUDGET_SUMMARY_REL, default=None)
        if not isinstance(snap, dict) or snap.get("month") != ym or snap.get("today") != today_str:
            rows = self._read_month_ledger(ym)
            snap = self._rebuild_summary_unlocked(ym=ym, current_month_rows=rows)
        else:
            # Always keep live policy caps synchronized in view
            monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
            daily_cap = float(bp.get("daily_total_cap_eur", 3.0))
            snap["monthly_cap_eur"] = monthly_cap
            snap["daily_cap_eur"] = daily_cap
            snap["daily_run_hard_cap_eur"] = float(bp.get("daily_run_hard_cap_eur", 1.5))
            snap["confirm_threshold_eur"] = float(pol.get("confirm_threshold_eur", 1.0))
            snap["monthly_ratio"] = round(float(snap.get("month_eur", 0.0)) / monthly_cap, 4) if monthly_cap > 0 else 0.0
            snap["daily_ratio"] = round(float(snap.get("today_eur", 0.0)) / daily_cap, 4) if daily_cap > 0 else 0.0

        if include_recent:
            snap["recent_ledger"] = self.get_ledger(month=ym, limit=recent_limit)["items"]
        return snap

    def get_ledger(
        self,
        *,
        month: str | None = None,
        limit: int = 50,
        task_type: str | None = None,
        trigger_source: str | None = None,
    ) -> dict[str, Any]:
        ym = (month or "").strip() or today_utc().strftime("%Y-%m")
        rows = self._read_month_ledger(ym)
        if task_type:
            rows = [r for r in rows if r.get("task_type") == task_type]
        if trigger_source:
            rows = [r for r in rows if r.get("trigger_source") == trigger_source]
        ordered = list(reversed(rows))[: max(1, min(200, int(limit)))]
        return {
            "month": ym,
            "total": len(rows),
            "items": ordered,
        }

    def _maybe_send_alerts(self, task_entry: dict[str, Any], hot_summary: dict[str, Any]) -> None:
        pol = self.load_policy()
        webhook = str(pol.get("alert_webhook_url") or os.getenv("BUDGET_ALERT_WEBHOOK_URL") or "").strip()
        if not webhook or not webhook.startswith(("http://", "https://")):
            return
        should_notify = bool(
            task_entry.get("degraded_mode")
            or task_entry.get("hard_capped")
            or task_entry.get("status") == "skipped_over_budget"
            or any(a.get("level") in ("warn", "danger") for a in (hot_summary.get("alerts") or []))
        )
        if not should_notify:
            return
        payload = {
            "source": "orange-intel-hub-budget",
            "timestamp": utc_now_iso(),
            "task": {
                "task_id": task_entry.get("task_id"),
                "task_type": task_entry.get("task_type"),
                "label": task_entry.get("label"),
                "actual_eur": task_entry.get("actual_eur"),
                "degraded_mode": task_entry.get("degraded_mode"),
                "hard_capped": task_entry.get("hard_capped"),
                "budget_actions": task_entry.get("budget_actions"),
            },
            "month_eur": hot_summary.get("month_eur"),
            "monthly_cap_eur": hot_summary.get("monthly_cap_eur"),
            "alerts": hot_summary.get("alerts"),
        }
        try:
            validate_safe_outbound_url(webhook)
            safe_http_fetch(
                webhook,
                method="POST",
                json_body=payload,
                timeout=5.0,
                connect_timeout=4.0,
                max_bytes=256 * 1024,
            )
        except OutboundURLBlockedError as exc:
            logger.warning("Blocked unsafe budget alert webhook URL (%s): %s", webhook, exc)
        except Exception as exc:
            logger.debug("Budget alert webhook delivery skipped/failed: %s", exc)
