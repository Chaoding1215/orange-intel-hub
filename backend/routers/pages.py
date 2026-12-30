"""Health checks, frontend HTML entrypoints, and static asset routes."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from backend.core.container import AppContainer


def build_pages_router(container: AppContainer) -> APIRouter:
    router = APIRouter()
    cfg = container.settings
    archive = container.archive
    llm = container.llm

    @router.get("/health")
    @router.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": os.getenv("K_SERVICE", "local"),
            "revision": os.getenv("K_REVISION", "dev"),
            "storage": archive.storage.describe(),
            "models": {
                "fast": cfg.gemini_model_fast,
                "deep": cfg.gemini_model_deep,
            },
            "search_provider": getattr(llm, "search_provider_name", "unknown"),
            "serpapi_enabled": bool(getattr(llm, "has_serpapi_key", False)),
        }

    def _serve_frontend_html(filename: str, fallback_title: str = "Orange Intel Hub") -> HTMLResponse:
        target = cfg.frontend_dir / filename
        if target.exists():
            return HTMLResponse(content=target.read_text(encoding="utf-8"))
        raise HTTPException(status_code=404, detail=f"Frontend page '{filename}' not found ({fallback_title})")

    @router.get("/", response_class=HTMLResponse)
    def serve_frontend() -> HTMLResponse:
        index_file = cfg.frontend_dir / "index.html"
        if index_file.exists():
            return HTMLResponse(content=index_file.read_text(encoding="utf-8"))
        return HTMLResponse(
            content=(
                "<!doctype html><html><head><meta charset='utf-8'><title>Orange Intel Hub</title></head>"
                "<body style='font-family:system-ui;padding:40px;max-width:720px;margin:auto'>"
                "<h1>Orange Group 全球新闻情报看板后端已就绪</h1>"
                "<p>REST API 已运行于 <code>/api/dashboard</code>，文档见 <a href='/docs'>/docs</a>。</p>"
                "<p>请生成 <code>frontend/index.html</code> 后刷新页面。</p>"
                "</body></html>"
            )
        )

    @router.get("/analysis", response_class=HTMLResponse)
    @router.get("/analysis.html", response_class=HTMLResponse)
    def serve_analysis_page() -> HTMLResponse:
        return _serve_frontend_html("analysis.html", "展开研判")

    @router.get("/drilldown", response_class=HTMLResponse)
    @router.get("/drilldown.html", response_class=HTMLResponse)
    def serve_drilldown_page() -> HTMLResponse:
        return _serve_frontend_html("drilldown.html", "定向钻取")

    @router.get("/audit", response_class=HTMLResponse)
    @router.get("/audit.html", response_class=HTMLResponse)
    def serve_audit_page() -> HTMLResponse:
        return _serve_frontend_html("audit.html", "信源审计")

    @router.get("/brief", response_class=HTMLResponse)
    @router.get("/brief.html", response_class=HTMLResponse)
    def serve_brief_page() -> HTMLResponse:
        return _serve_frontend_html("brief.html", "导出已选简报")

    @router.get("/private", response_class=HTMLResponse)
    @router.get("/private.html", response_class=HTMLResponse)
    def serve_private_page() -> HTMLResponse:
        return _serve_frontend_html("private.html", "上传私有信源")

    @router.get("/assets/{filename}")
    def serve_frontend_asset(filename: str) -> Response:
        allowed_assets = {
            "common.css": "text/css; charset=utf-8",
            "common.js": "application/javascript; charset=utf-8",
        }
        media_type = allowed_assets.get(filename)
        if not media_type:
            raise HTTPException(status_code=404, detail="Asset not found")
        asset_path = cfg.frontend_dir / filename
        if not asset_path.exists():
            raise HTTPException(status_code=404, detail="Asset not found")
        return Response(
            content=asset_path.read_text(encoding="utf-8"),
            media_type=media_type,
            headers={"Cache-Control": "no-cache"},
        )

    return router
