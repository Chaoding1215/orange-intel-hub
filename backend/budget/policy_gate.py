"""Budget policy persistence, confirmation gates, scheduled batch evaluation, and session tracking."""

from __future__ import annotations

import contextlib
import copy
import logging
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Iterator

from backend.budget.models import (
    DEFAULT_BUDGET_POLICY,
    BudgetConfirmationRequiredError,
    _deep_merge_policy,
    sanitize_policy,
)
from backend.budget.session import _ACTIVE_COST_SESSION, CostSession
from backend.config_utils import Settings, atomic_write_json, read_json, utc_now_iso
from backend.core.security import validate_safe_outbound_url

logger = logging.getLogger(__name__)


class BudgetPolicyGateMixin:
    """Mixin for budget policy load/save, confirmation tokens, batch policy gate, and task tracking."""

    settings: Settings
    _policy_lock: threading.Lock
    _cached_policy: dict[str, Any] | None
    _cached_policy_ts: float
    _confirm_tokens: dict[str, dict[str, Any]]

    if TYPE_CHECKING:

        def _get_storage(self) -> Any: ...
        def estimate_task(
            self,
            task_type: str,
            params: dict[str, Any] | None = None,
            *,
            include_budget_context: bool = True,
        ) -> dict[str, Any]: ...
        def get_summary(self, *, include_recent: bool = True, recent_limit: int = 20) -> dict[str, Any]: ...
        def record_session(self, session: CostSession) -> dict[str, Any]: ...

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
    # Confirmation Tokens & Interactive Gate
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
        elif float(full_est["estimated_high_eur"]) > effective_hard_cap or (
            monthly_cap > 0 and (month_spent / monthly_cap) >= float(bp.get("monthly_warn_ratio", 0.8))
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
