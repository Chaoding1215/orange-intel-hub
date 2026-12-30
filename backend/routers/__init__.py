"""Modular FastAPI router builders."""

from __future__ import annotations

from backend.routers.archive_analytics import build_archive_analytics_router
from backend.routers.budget_jobs import build_budget_jobs_router
from backend.routers.dashboard_taxonomy import build_dashboard_taxonomy_router
from backend.routers.events_refresh import build_events_refresh_router
from backend.routers.pages import build_pages_router
from backend.routers.private_source import build_private_source_router
from backend.routers.watchlist import build_watchlist_router

__all__ = [
    "build_archive_analytics_router",
    "build_budget_jobs_router",
    "build_dashboard_taxonomy_router",
    "build_events_refresh_router",
    "build_pages_router",
    "build_private_source_router",
    "build_watchlist_router",
]
