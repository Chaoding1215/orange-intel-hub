"""Shared application dependency container and request helpers for modular FastAPI routers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from backend.archive.dimension_retagger import DimensionRetagger
from backend.archive_engine import ArchiveEngine
from backend.budget_manager import BudgetManager
from backend.collector import IntelCollector
from backend.config_utils import Settings
from backend.core.context_loader import EventContextLoader
from backend.core.task_runner import TaskRunner
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.retrieval_cluster import RetrievalClusterEngine
from backend.services.source_drilldown import SourceDrilldownEngine


@dataclass
class AppContainer:
    """Explicit runtime service container attached to FastAPI `app.state.container`."""

    settings: Settings
    llm: Any
    archive: ArchiveEngine
    collector: IntelCollector
    cluster_engine: RetrievalClusterEngine
    drilldown_engine: SourceDrilldownEngine
    budget_manager: BudgetManager
    context_loader: EventContextLoader
    task_runner: TaskRunner
    dimension_retagger: DimensionRetagger

    def get_taxonomy_registry(self, *, refresh: bool = False) -> TaxonomyRegistry:
        if refresh:
            fresh = TaxonomyRegistry.from_settings(self.settings)
            self.archive.taxonomy_registry = fresh
            self.collector.registry = fresh
            self.collector.recall.registry = fresh
            return fresh
        return self.archive.taxonomy_registry


def extract_budget_confirm(request: Request | None, payload: Any | None = None) -> tuple[bool, str | None]:
    """Extract explicit budget confirmation boolean and token from payload, headers, or query params."""
    confirmed = False
    token: str | None = None
    if payload is not None:
        if bool(getattr(payload, "budget_confirmed", False)):
            confirmed = True
        t = getattr(payload, "budget_confirm_token", None)
        if t:
            token = str(t).strip()
    if request is not None:
        hdr_c = (request.headers.get("X-Budget-Confirmed") or "").strip().lower()
        if hdr_c in ("1", "true", "yes"):
            confirmed = True
        hdr_t = (request.headers.get("X-Budget-Confirm-Token") or "").strip()
        if hdr_t and not token:
            token = hdr_t
        q_c = (request.query_params.get("budget_confirmed") or "").strip().lower()
        if q_c in ("1", "true", "yes"):
            confirmed = True
        q_t = (request.query_params.get("budget_confirm_token") or "").strip()
        if q_t and not token:
            token = q_t
    return confirmed, token
