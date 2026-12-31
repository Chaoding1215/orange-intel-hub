"""Context-isolated, thread-safe per-task LLM CostSession accumulator."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import threading
import time
import uuid
from typing import Any, Iterator

from backend.budget.models import (
    PURPOSE_LABELS,
    TASK_TYPE_LABELS,
    BudgetHardCapExceededError,
    calculate_call_cost,
)
from backend.config_utils import utc_now, utc_now_iso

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
