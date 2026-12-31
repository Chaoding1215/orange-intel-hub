"""LLM Budget Management Facade (backward-compatible entrypoint over backend.budget.*).

Zero-database dual-track persistence:
- Policy & pricing config : config/budget_policy.json (synced to Drive via StorageBackend)
- Monthly append ledger   : data/analytics/budget/YYYY-MM/ledger.jsonl
- Current hot summary     : data/analytics/budget/summary_current.json
"""

from __future__ import annotations

import threading
from typing import Any

from backend.budget.estimator import BudgetEstimatorMixin
from backend.budget.ledger import BudgetLedgerMixin
from backend.budget.models import (
    BUDGET_SUMMARY_REL,
    DEFAULT_BUDGET_POLICY,
    PURPOSE_LABELS,
    TASK_TYPE_LABELS,
    BudgetConfirmationRequiredError,
    BudgetHardCapExceededError,
    _deep_merge_policy,
    calculate_call_cost,
    estimate_tokens_from_text,
    extract_usage_metadata,
    resolve_model_pricing,
    sanitize_policy,
)
from backend.budget.policy_gate import BudgetPolicyGateMixin
from backend.budget.session import (
    _ACTIVE_COST_SESSION,
    CostSession,
    bind_cost_session,
    get_active_cost_session,
)
from backend.config_utils import Settings


class BudgetManager(BudgetPolicyGateMixin, BudgetEstimatorMixin, BudgetLedgerMixin):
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


__all__ = [
    "BUDGET_SUMMARY_REL",
    "DEFAULT_BUDGET_POLICY",
    "PURPOSE_LABELS",
    "TASK_TYPE_LABELS",
    "BudgetConfirmationRequiredError",
    "BudgetHardCapExceededError",
    "BudgetManager",
    "CostSession",
    "_ACTIVE_COST_SESSION",
    "_deep_merge_policy",
    "bind_cost_session",
    "calculate_call_cost",
    "estimate_tokens_from_text",
    "extract_usage_metadata",
    "get_active_cost_session",
    "resolve_model_pricing",
    "sanitize_policy",
]
