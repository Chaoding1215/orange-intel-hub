"""Lightweight FastAPI application factory for Orange Group Global Intelligence Hub.

Zero import-time side effects: `backend.app` does NOT instantiate storage/LLM/thread pools
at module import time. ASGI servers referencing `backend.app:app` lazily construct the
default FastAPI instance via PEP 562 `__getattr__`.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import secrets
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from backend.archive.dimension_retagger import DimensionRetagger
from backend.archive_engine import ArchiveEngine
from backend.budget_manager import BudgetConfirmationRequiredError, BudgetManager
from backend.collector import IntelCollector
from backend.config_utils import Settings, load_settings
from backend.core.container import AppContainer
from backend.core.context_loader import EventContextLoader
from backend.core.security import (
    OutboundURLBlockedError,
    PayloadTooLargeError,
    parse_cors_origins,
    verify_basic_auth_csrf,
)
from backend.core.task_runner import TaskRunner
from backend.llm_search_client import LLMSearchClient
from backend.retrieval_cluster import RetrievalClusterEngine
from backend.routers import (
    build_archive_analytics_router,
    build_budget_jobs_router,
    build_dashboard_taxonomy_router,
    build_events_refresh_router,
    build_pages_router,
    build_private_source_router,
    build_watchlist_router,
)
from backend.routers.private_source import _split_private_source_entries  # noqa: F401
from backend.routers.watchlist import _discover_watchlist_cluster  # noqa: F401
from backend.services.source_drilldown import SourceDrilldownEngine
from backend.storage.base import StorageReadError, StorageWriteLockError

_DEFAULT_APP: FastAPI | None = None


def create_app(
    settings: Settings | None = None,
    llm_client: Any = None,
) -> FastAPI:
    """Assemble the FastAPI app with explicit runtime dependencies and modular routers."""
    cfg = settings or load_settings()
    llm = llm_client or LLMSearchClient(cfg)
    archive = ArchiveEngine(cfg)
    context_loader = EventContextLoader(archive)
    collector = IntelCollector(cfg, archive=archive, llm_client=llm)
    cluster_engine = RetrievalClusterEngine(cfg, archive=archive, llm_client=llm)
    drilldown_engine = SourceDrilldownEngine(cfg, archive=archive, llm=llm, context_loader=context_loader)
    dimension_retagger = DimensionRetagger(archive=archive, llm_client=llm, settings=cfg)
    budget_manager = BudgetManager(cfg, storage=archive.storage, archive=archive, llm_client=llm, collector=collector)
    task_runner = TaskRunner(storage=archive.storage, budget_manager=budget_manager, max_workers=3)

    container = AppContainer(
        settings=cfg,
        llm=llm,
        archive=archive,
        collector=collector,
        cluster_engine=cluster_engine,
        drilldown_engine=drilldown_engine,
        budget_manager=budget_manager,
        context_loader=context_loader,
        task_runner=task_runner,
        dimension_retagger=dimension_retagger,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            task_runner.shutdown(wait=False)

    app = FastAPI(
        title="Orange Group Global Intelligence Hub",
        version="2.0.0",
        description="Zero-database intelligence hub for Orange Group (Trust the Future 2026-2028).",
        lifespan=lifespan,
    )

    # Expose runtime components for testing/inspection (100% backward compatible)
    app.state.container = container
    app.state.settings = cfg
    app.state.llm = llm
    app.state.archive = archive
    app.state.collector = collector
    app.state.cluster_engine = cluster_engine
    app.state.drilldown_engine = drilldown_engine
    app.state.dimension_retagger = dimension_retagger
    app.state.budget_manager = budget_manager
    app.state.context_loader = context_loader
    app.state.task_runner = task_runner
    app.state.async_jobs = task_runner._jobs

    cors_origins, cors_allow_credentials = parse_cors_origins(cfg.cors_allowed_origins)
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=cors_allow_credentials,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-OIH-Client",
                "X-Budget-Confirmed",
                "X-Budget-Confirm-Token",
            ],
        )

    if cfg.dashboard_auth_user and cfg.dashboard_auth_pass:

        @app.middleware("http")
        async def basic_auth_middleware(request: Request, call_next: Any) -> Response:
            if request.url.path in ("/health", "/healthz", "/readyz"):
                return await call_next(request)
            auth_header = request.headers.get("Authorization") or ""
            authenticated = False
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                    user, _, pwd = decoded.partition(":")
                    if secrets.compare_digest(user, cfg.dashboard_auth_user) and secrets.compare_digest(
                        pwd, cfg.dashboard_auth_pass
                    ):
                        authenticated = True
                except Exception:
                    authenticated = False
            if not authenticated:
                return Response(
                    content="Authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Orange Intel Hub"'},
                )
            csrf_ok, csrf_reason = verify_basic_auth_csrf(
                method=request.method,
                headers=request.headers,
                request_host=request.headers.get("host") or (request.url.netloc if request.url else ""),
            )
            if not csrf_ok:
                return JSONResponse(status_code=403, content={"detail": csrf_reason})
            return await call_next(request)

    @app.exception_handler(StorageWriteLockError)
    async def handle_write_lock_error(_request: Request, exc: StorageWriteLockError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": {"message": str(exc), "holder": exc.holder, "domain": exc.domain}},
        )

    @app.exception_handler(StorageReadError)
    async def handle_storage_read_error(_request: Request, exc: StorageReadError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": {"code": "STORAGE_READ_ERROR", "message": str(exc), "path": exc.rel_path}},
        )

    @app.exception_handler(PayloadTooLargeError)
    async def handle_payload_too_large(_request: Request, exc: PayloadTooLargeError) -> JSONResponse:
        return JSONResponse(status_code=413, content={"detail": str(exc)})

    @app.exception_handler(OutboundURLBlockedError)
    async def handle_outbound_url_blocked(_request: Request, exc: OutboundURLBlockedError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(BudgetConfirmationRequiredError)
    async def handle_budget_confirm_error(_request: Request, exc: BudgetConfirmationRequiredError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "code": "BUDGET_CONFIRMATION_REQUIRED",
                    "message": exc.message,
                    "estimate": exc.estimate,
                }
            },
        )

    # Mount domain routers
    app.include_router(build_pages_router(container))
    app.include_router(build_dashboard_taxonomy_router(container))
    app.include_router(build_budget_jobs_router(container))
    app.include_router(build_events_refresh_router(container))
    app.include_router(build_watchlist_router(container))
    app.include_router(build_private_source_router(container))
    app.include_router(build_archive_analytics_router(container))

    return app


def __getattr__(name: str) -> Any:
    """Lazy ASGI `backend.app:app` entrypoint without import-time initialization side effects."""
    global _DEFAULT_APP
    if name == "app":
        if _DEFAULT_APP is None:
            _DEFAULT_APP = create_app()
        return _DEFAULT_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
