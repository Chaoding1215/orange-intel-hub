"""Pre-flight task cost estimator mixin dispatching across interactive and batch estimators."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from backend.budget.estimator_batch import BATCH_TASK_ESTIMATORS
from backend.budget.estimator_tasks import INTERACTIVE_TASK_ESTIMATORS
from backend.budget.models import TASK_TYPE_LABELS, calculate_call_cost

if TYPE_CHECKING:
    from backend.config_utils import Settings

TASK_ESTIMATORS = {
    **INTERACTIVE_TASK_ESTIMATORS,
    **BATCH_TASK_ESTIMATORS,
}


class BudgetEstimatorMixin:
    """Mixin implementing step-level pricing and pre-flight task cost estimation."""

    settings: "Settings"
    storage: Any
    archive: Any
    llm: Any
    collector: Any

    if TYPE_CHECKING:

        def load_policy(self, *, force_reload: bool = False) -> dict[str, Any]: ...
        def issue_confirm_token(self, task_type: str, estimated_high_eur: float) -> str: ...
        def get_summary(self, *, include_recent: bool = True, recent_limit: int = 20) -> dict[str, Any]: ...
        def _get_historical_task_avg_eur(self, task_type: str, limit: int = 7) -> float | None: ...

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

        ctx: dict[str, Any] = {
            "pol": pol,
            "fast_m": fast_m,
            "deep_m": deep_m,
            "emb_m": emb_m,
            "is_local_emb": is_local_emb,
            "has_gemini": has_gemini,
            "steps": [],
            "notes": [],
            "cache_hit": False,
            "extra_meta": {},
        }

        if not has_gemini:
            ctx["notes"].append("当前未配置 GEMINI_API_KEY，系统将以零成本启发式/规则模式执行。")
        else:
            handler = TASK_ESTIMATORS.get(ttype)
            if handler is not None:
                handler(self, p, ctx)

        steps: list[dict[str, Any]] = ctx["steps"]
        notes: list[str] = ctx["notes"]
        cache_hit = bool(ctx["cache_hit"])
        extra_meta: dict[str, Any] = ctx["extra_meta"]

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

        confirm_token = self.issue_confirm_token(ttype, high_eur) if requires_confirmation else ""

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
