"""SSRF outbound URL guard, redirect protection, streaming byte limits, CORS, and Basic Auth CSRF tests."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.budget_manager import BudgetManager
from backend.collector import fetch_article_document
from backend.config_utils import Settings
from backend.core.security import (
    OutboundURLBlockedError,
    PayloadTooLargeError,
    parse_cors_origins,
    safe_http_fetch,
    validate_safe_outbound_url,
    verify_basic_auth_csrf,
)


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8765/api/dashboard",
        "http://[::1]/secret",
        "http://169.254.169.254/computeMetadata/v1/",
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/",
        "http://10.0.0.1/internal",
        "http://172.16.0.10/admin",
        "http://192.168.1.1/router",
        "http://[::ffff:169.254.169.254]/computeMetadata/v1/",
        "http://[::ffff:127.0.0.1]/",
        "http://localhost/private",
        "http://service.internal/api",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "ftp://example.com/data.txt",
        "https://user:pass@newsroom.orange.com/press",
        "https://newsroom.orange.com/\r\nX-Injected: 1",
    ],
)
def test_validate_safe_outbound_url_blocks_ssrf_targets(blocked_url: str) -> None:
    with pytest.raises(OutboundURLBlockedError):
        validate_safe_outbound_url(blocked_url, resolver=lambda _host: ["93.184.216.34"])


def test_validate_safe_outbound_url_blocks_dns_rebinding_to_private_ip() -> None:
    # Public hostname resolves to mixed public + private IP -> MUST reject
    with pytest.raises(OutboundURLBlockedError) as exc_info:
        validate_safe_outbound_url(
            "https://rebind.example.com/hook",
            resolver=lambda _host: ["93.184.216.34", "10.24.0.5"],
        )
    assert exc_info.value.resolved_ip == "10.24.0.5"

    # Pure public IP resolution succeeds
    ok = validate_safe_outbound_url(
        "https://newsroom.orange.com/press-release",
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert ok == "https://newsroom.orange.com/press-release"


def test_safe_http_fetch_blocks_redirect_to_metadata_ip() -> None:
    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/computeMetadata/v1/"})
        return httpx.Response(200, text="SHOULD NEVER BE REACHED")

    with httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=False) as client:
        with pytest.raises(OutboundURLBlockedError):
            safe_http_fetch(
                "https://public.example.com/start",
                client=client,
                resolver=lambda _host: ["93.184.216.34"],
            )

    assert requested_urls == ["https://public.example.com/start"]


def test_safe_http_fetch_enforces_streaming_byte_limits() -> None:
    big_payload = b"A" * (128 * 1024)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big_payload, headers={"Content-Type": "text/plain"})

    with httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=False) as client:
        with pytest.raises(PayloadTooLargeError) as exc_info:
            safe_http_fetch(
                "https://public.example.com/large.txt",
                max_bytes=32 * 1024,
                truncate_on_limit=False,
                client=client,
                resolver=lambda _host: ["93.184.216.34"],
            )
        assert exc_info.value.limit_bytes == 32 * 1024

        truncated = safe_http_fetch(
            "https://public.example.com/large.txt",
            max_bytes=32 * 1024,
            truncate_on_limit=True,
            client=client,
            resolver=lambda _host: ["93.184.216.34"],
        )
        assert truncated.truncated is True
        assert len(truncated.content) == 32 * 1024


def _build_isolated_settings(tmp_path: Path, **overrides: Any) -> Settings:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "orange_taxonomy.json").write_text(json.dumps({"business_units": []}), encoding="utf-8")
    (cfg_dir / "dimensions.json").write_text(json.dumps([{"code": "STRATEGY_TECH", "label": "战略与技术"}]), encoding="utf-8")
    (cfg_dir / "watchlist.json").write_text(json.dumps([]), encoding="utf-8")
    defaults: dict[str, Any] = {
        "base_dir": tmp_path,
        "gemini_api_key": "",
        "gemini_model_fast": "gemini-4-hydrogen",
        "gemini_model_deep": "gemini-4-neon",
        "tavily_api_key": "",
        "brave_search_api_key": "",
        "embedding_provider": "gemini",
        "gemini_embedding_model": "text-embedding-004",
        "ollama_base_url": "http://127.0.0.1:11434",
        "ollama_embedding_model": "bge-m3",
        "app_host": "127.0.0.1",
        "app_port": 8765,
        "active_window_days": 30,
        "watchlist_expire_days": 7,
        "dedup_similarity_threshold": 0.84,
        "storage_backend": "local",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_budget_webhook_and_collector_block_ssrf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _build_isolated_settings(tmp_path)
    bm = BudgetManager(settings)

    # 1. Saving a private/metadata webhook URL is rejected immediately
    with pytest.raises(OutboundURLBlockedError):
        bm.save_policy({"alert_webhook_url": "http://169.254.169.254/computeMetadata/v1/"})

    # 2. Even if injected via env var, _maybe_send_alerts blocks delivery before any network I/O
    sent_calls: list[str] = []

    def _boom_send(*args: Any, **kwargs: Any) -> Any:
        sent_calls.append(str(args))
        raise AssertionError("Network transport should never be called for blocked SSRF URL")

    monkeypatch.setattr("backend.core.security.httpx.Client.stream", _boom_send)
    monkeypatch.setenv("BUDGET_ALERT_WEBHOOK_URL", "http://10.0.0.5/webhook")
    bm._maybe_send_alerts(
        {"task_id": "t1", "degraded_mode": True, "actual_eur": 1.2},
        {"month_eur": 10.0, "monthly_cap_eur": 5.0, "alerts": [{"level": "danger"}]},
    )
    assert sent_calls == []

    # 3. Collector fetch_article_document blocks private/loopback/metadata URLs without making HTTP calls
    for bad_url in (
        "http://127.0.0.1:8080/internal",
        "http://169.254.169.254/computeMetadata/v1/",
        "http://10.1.2.3/secret",
    ):
        res = fetch_article_document(bad_url, fallback_text="safe fallback text")
        assert res["text"] == "safe fallback text"
    assert sent_calls == []


def test_private_upload_enforces_max_upload_bytes_returns_413(tmp_path: Path) -> None:
    settings = _build_isolated_settings(tmp_path, max_upload_bytes=1024)
    app = create_app(settings=settings)
    client = TestClient(app)

    oversized = b"X" * 2048
    resp = client.post(
        "/api/private-source/inspect",
        files={"file": ("huge.txt", oversized, "text/plain")},
    )
    assert resp.status_code == 413
    assert "1024" in str(resp.json().get("detail", ""))


def test_cors_parsing_and_basic_auth_csrf_guard(tmp_path: Path) -> None:
    # Wildcard CORS MUST disable allow_credentials
    origins, creds = parse_cors_origins("*")
    assert origins == ["*"]
    assert creds is False

    origins2, creds2 = parse_cors_origins("https://intel.orange.com/, https://staging.orange.com")
    assert origins2 == ["https://intel.orange.com", "https://staging.orange.com"]
    assert creds2 is True

    # Unit checks for verify_basic_auth_csrf
    ok_get, _ = verify_basic_auth_csrf(method="GET", headers={}, request_host="testserver")
    assert ok_get is True
    ok_hdr, _ = verify_basic_auth_csrf(method="POST", headers={"X-OIH-Client": "1"}, request_host="testserver")
    assert ok_hdr is True
    ok_same, _ = verify_basic_auth_csrf(
        method="POST", headers={"Origin": "https://testserver"}, request_host="testserver"
    )
    assert ok_same is True
    bad_cross, _ = verify_basic_auth_csrf(
        method="POST", headers={"Origin": "https://attacker.evil"}, request_host="testserver"
    )
    assert bad_cross is False
    bad_missing, _ = verify_basic_auth_csrf(method="POST", headers={}, request_host="testserver")
    assert bad_missing is False

    # End-to-end FastAPI Basic Auth + CSRF enforcement
    settings = _build_isolated_settings(
        tmp_path,
        dashboard_auth_user="orange_admin",
        dashboard_auth_pass="topsecret",
        cors_allowed_origins="https://intel.orange.com",
    )
    app = create_app(settings=settings)
    client = TestClient(app)
    token = base64.b64encode(b"orange_admin:topsecret").decode("ascii")
    auth = {"Authorization": f"Basic {token}"}

    # Cross-origin POST with valid Basic Auth MUST be rejected with 403 CSRF
    r_cross = client.post(
        "/api/watchlist",
        json={"title": "CSRF Attempt", "primary_bu": "GROUP", "keywords": ["Orange"]},
        headers={**auth, "Origin": "https://evil.example"},
    )
    assert r_cross.status_code == 403

    # Bare POST without Origin or X-OIH-Client MUST be rejected with 403 CSRF
    r_bare = client.post(
        "/api/watchlist",
        json={"title": "Bare POST", "primary_bu": "GROUP", "keywords": ["Orange"]},
        headers=auth,
    )
    assert r_bare.status_code == 403

    # Same-origin POST succeeds
    r_same = client.post(
        "/api/watchlist",
        json={"title": "Legit Same Origin", "primary_bu": "GROUP", "keywords": ["Orange"], "auto_cluster": False},
        headers={**auth, "Origin": "http://testserver"},
    )
    assert r_same.status_code == 200

    # Custom X-OIH-Client header POST succeeds
    r_hdr = client.post(
        "/api/watchlist",
        json={"title": "Legit Client Header", "primary_bu": "GROUP", "keywords": ["Orange"], "auto_cluster": False},
        headers={**auth, "X-OIH-Client": "1"},
    )
    assert r_hdr.status_code == 200
