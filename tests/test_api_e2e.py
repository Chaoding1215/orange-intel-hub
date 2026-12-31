"""End-to-end FastAPI routes, Cloud Run auth/job runner, drilldown, dashboard meta, and frontend smoke tests."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.archive_engine import ArchiveEngine
from backend.config_utils import (
    DEFAULT_BASE_DIR,
    Settings,
    load_dimensions,
    load_settings,
    load_watchlist,
    save_dimensions,
    save_watchlist,
)
from backend.llm_search_client import SearchResult
from tests.conftest import (
    DeterministicStubLLM,
    _FakeDriveServer,
    _unit_vec,
)


def test_fastapi_endpoints_end_to_end(isolated_settings: Settings) -> None:
    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)

    # Root & Dashboard
    assert client.get("/").status_code == 200
    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    body = dash.json()
    assert "active_30d" in body
    assert len(body["dimensions"]) >= 5
    assert len(body["watchlist"]) >= 4

    # Watchlist create -> extend -> archive -> reactivate
    wl_create = client.post(
        "/api/watchlist",
        json={"title": "OBS 工业 5G 专网项目", "primary_bu": "OB", "keywords": ["Orange Business 5G private"]},
    )
    assert wl_create.status_code == 200
    wid = wl_create.json()["item"]["id"]
    assert "Orange Business" in wl_create.json()["item"]["title"]

    wl_ext = client.patch(f"/api/watchlist/{wid}/extend", json={"days": 7})
    assert wl_ext.status_code == 200
    assert wl_ext.json()["item"]["extended_count"] == 1

    wl_arch = client.post(f"/api/watchlist/{wid}/archive", json={"confirmed": True})
    assert wl_arch.status_code == 200
    assert wl_arch.json()["item"]["status"] == "ARCHIVED"

    wl_react = client.post(f"/api/watchlist/{wid}/reactivate")
    assert wl_react.status_code == 200
    assert wl_react.json()["item"]["status"] == "ACTIVE"

    # Dimension overlap analysis & creation
    dim_analyze = client.post(
        "/api/dimensions/analyze",
        json={
            "code": "GREEN_ESG",
            "label": "绿色低碳与新能源站点",
            "description": "太阳能基站、绿电采购协议与碳中和路线图",
            "keywords": ["solar", "PPA", "carbon neutral", "ESG"],
        },
    )
    assert dim_analyze.status_code == 200
    assert 0.0 <= dim_analyze.json()["overlap_rate"] <= 100.0
    assert dim_analyze.json()["tier"] in ("LOW", "MEDIUM", "HIGH")

    dim_create = client.post(
        "/api/dimensions",
        json={
            "code": "GREEN_ESG",
            "label": "绿色低碳与新能源站点",
            "description": "太阳能基站与碳中和进展",
            "keywords": ["solar", "ESG"],
        },
    )
    assert dim_create.status_code == 200
    assert any(d["code"] == "GREEN_ESG" for d in dim_create.json()["dimensions"])

    # Private source inspect (JSON paste + multipart file) & commit
    insp = client.post(
        "/api/private-source/inspect",
        json={
            "text": "## OBS 主权云内部访谈纪要\n客户反馈 Orange Business Bleu 主权云将于 Q2 扩大法国政企试点。",
            "source_label": "客户拜访纪要",
            "primary_bu": "OB",
        },
    )
    assert insp.status_code == 200
    insp_data = insp.json()
    assert insp_data["step_trace"] == ["local_dedup", "web_verify", "conflict_analysis"]
    assert insp_data["total_items"] == 1

    insp_upload = client.post(
        "/api/private-source/inspect",
        files={"file": ("notes.md", b"# OMEA Field Memo\nOrange Money merchant volume grew 22% YoY.", "text/markdown")},
        data={"source_label": "区域一线周报", "primary_bu": "OMEA"},
    )
    assert insp_upload.status_code == 200
    assert insp_upload.json()["total_items"] == 1

    commit = client.post(
        "/api/private-source/commit",
        json={
            "items": [
                {
                    "decision": "approve",
                    "title": "Orange Business Bleu 主权云政企试点扩大",
                    "content": "内部纪要确认 Q2 扩大法国政企试点。",
                    "summary_points": ["法国政企试点扩容"],
                    "primary_bu": "OB",
                    "dimensions": ["STRATEGY_TECH"],
                    "importance": 4,
                    "source_name": "客户拜访纪要",
                }
            ]
        },
    )
    assert commit.status_code == 200
    committed_id = commit.json()["committed_events"][0]["event_id"]
    assert commit.json()["committed_events"][0]["source_channel"] == "PRIVATE_LOCAL"

    # Fetch Markdown & Snapshot for committed event
    md_resp = client.get(f"/api/events/{committed_id}/markdown")
    assert md_resp.status_code == 200
    assert committed_id in md_resp.json()["markdown"]
    assert "法国政企试点扩容" in md_resp.json()["markdown"]

    # Archive query + export brief + cluster API
    aq = client.post("/api/archive/query", json={"source_channel": "PRIVATE_LOCAL"})
    assert aq.status_code == 200
    assert aq.json()["total"] == 1

    brief = client.post("/api/archive/export-brief", json={"event_ids": [committed_id], "use_llm": False})
    assert brief.status_code == 200
    assert brief.json()["event_count"] == 1

    cl = client.post("/api/analytics/cluster", json={"months": 3, "use_llm_insights": False})
    assert cl.status_code == 200
    assert cl.json()["total_events"] == 1


def test_cloud_configs_cloud_run_auth_409_and_job_runner(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from contextlib import contextmanager
    from backend.cloud_job import run_job_task
    from backend.config_utils import (
        sync_configs_to_cloud,
    )
    from backend.storage_backend import (
        GDriveStorageBackend,
        StorageWriteLockError,
        _SHARED_STORAGE_CACHE,
        reset_shared_storage_cache,
    )

    # 1. Verify cloud-synced watchlist/dimensions via GDriveStorageBackend (mock Drive v3)
    server = _FakeDriveServer(root_id="root_cfg")
    cloud_backend = GDriveStorageBackend(
        root_folder_id="root_cfg",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=60.0,
    )
    monkeypatch.setenv("STORAGE_BACKEND", "gdrive")
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "root_cfg")
    monkeypatch.setenv("GDRIVE_TRANSPORT", "sdk")
    cloud_settings = load_settings(base_dir=isolated_settings.base_dir)

    reset_shared_storage_cache()
    cache_key = (
        "gdrive",
        str(cloud_settings.base_dir),
        cloud_settings.gdrive_root_folder_id,
        cloud_settings.gdrive_root_folder_name,
        cloud_settings.gdrive_transport,
        cloud_settings.gdrive_account,
    )
    _SHARED_STORAGE_CACHE[cache_key] = cloud_backend

    sync_res = sync_configs_to_cloud(cloud_settings)
    assert sync_res["synced"] is True
    assert set(sync_res["uploaded"]) == {
        "config/watchlist.json",
        "config/dimensions.json",
        "config/budget_policy.json",
    }

    wl = load_watchlist(cloud_settings)
    assert len(wl) >= 4
    wl.append({"id": "wl_cloud_only", "title": "Cloud Watchlist Test", "primary_bu": "OB", "status": "ACTIVE"})
    save_watchlist(cloud_settings, wl)
    assert any(w["id"] == "wl_cloud_only" for w in load_watchlist(cloud_settings))
    # Local bundled config/watchlist.json was NOT mutated when writing to cloud!
    local_wl_raw = json.loads((cloud_settings.config_dir / "watchlist.json").read_text(encoding="utf-8"))
    assert not any(w.get("id") == "wl_cloud_only" for w in local_wl_raw)

    dims = load_dimensions(cloud_settings)
    assert len(dims) >= 5
    save_dimensions(cloud_settings, dims)

    # 2. Cloud Run Job runner (`healthcheck` & `auto-archive`) against cloud backend
    hc = run_job_task("healthcheck", settings=cloud_settings, llm_client=DeterministicStubLLM())
    assert hc["status"] == "ok"
    assert hc["storage"]["transport"] == "sdk_v3"
    assert hc["watchlist_count"] == len(wl)

    aa = run_job_task("auto-archive", settings=cloud_settings, llm_client=DeterministicStubLLM())
    assert aa["status"] == "ok"
    assert aa["task"] == "auto-archive"

    # 3. Cloud Run Service: /healthz, HTTP Basic Auth middleware, ?fresh=1, and 409 lock contention
    reset_shared_storage_cache()
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "")
    monkeypatch.setenv("DASHBOARD_AUTH_USER", "orange_admin")
    monkeypatch.setenv("DASHBOARD_AUTH_PASS", "s3cr3t_pass")
    auth_settings = load_settings(base_dir=isolated_settings.base_dir)
    app = create_app(settings=auth_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)

    # /health and /healthz bypass Basic Auth for Cloud Run health probes
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    hz = client.get("/healthz")
    assert hz.status_code == 200
    assert hz.json()["status"] == "ok"

    # Unauthenticated request to / and /api/dashboard returns 401
    assert client.get("/").status_code == 401
    assert client.get("/api/dashboard").status_code == 401

    # Valid Basic Auth succeeds and ?fresh=1 works (mutating requests include CSRF guard header)
    token = base64.b64encode(b"orange_admin:s3cr3t_pass").decode("ascii")
    headers = {"Authorization": f"Basic {token}", "X-OIH-Client": "1"}
    dash = client.get("/api/dashboard?fresh=1", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["runtime_env"]["auth_enabled"] is True

    # Simulated distributed write lock contention returns HTTP 409 Conflict cleanly
    @contextmanager
    def _failing_lock(*args: Any, **kwargs: Any):
        raise StorageWriteLockError("Lock busy", holder={"owner": "daily-job:1:daily"})
        yield {}

    monkeypatch.setattr(app.state.archive.storage, "write_lock", _failing_lock)
    conflict = client.post(
        "/api/watchlist",
        json={"title": "Blocked During Job", "primary_bu": "OB", "keywords": ["Bleu"]},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert "Lock busy" in conflict.json()["detail"]["message"]
    assert conflict.json()["detail"]["holder"]["owner"] == "daily-job:1:daily"


def test_source_drilldown_consistency_evolution_and_persistence(isolated_settings: Settings) -> None:
    """Verify Step 1 entity extraction, Step 2 1-year timeline tracing with hard URL grounding, Step 3 consistency milestones/phrases, and zero-DB persistence."""
    archive = ArchiveEngine(isolated_settings)
    llm_stub = DeterministicStubLLM()

    # Ingest 1-year historical archive events + current active event for ARCEP / 2G-3G shutdown
    hist_mar = archive.ingest_event(
        {
            "title": "ARCEP 发布法国 2G 退网前期用户迁移评估指引",
            "title_original": "ARCEP 2G sunset migration roadmap March 2026",
            "published_at": "2026-03-15T09:00:00Z",
            "published_date": "2026-03-15",
            "primary_bu": "FRANCE",
            "dimensions": ["REGULATORY_COMPLIANCE", "TECH_NETWORK"],
            "importance": 4,
            "summary_points": ["ARCEP 要求运营商提前公布 2G 退网路线图并保护车载应急呼叫设备。"],
            "entities": {"executives": ["Jérôme Hénique"], "regulators": ["ARCEP"], "vendors_partners": [], "competitors": []},
            "evidence_quote": "ARCEP urges operators to publish clear 2G sunset migration milestones.",
            "source_channel": "REGULATOR_GOV",
            "source_name": "arcep.fr",
            "original_url": "https://www.arcep.fr/actualites/2026-03-2g-migration-roadmap",
        },
        embedding=llm_stub.embed_text("ARCEP 2G sunset migration roadmap"),
        raw_content="ARCEP March 2026 guidance on 2G/3G shutdown.",
        reference_date=date(2026, 12, 7),
    )
    assert hist_mar["action"] == "inserted"

    current = archive.ingest_event(
        {
            "title": "ARCEP 确认法国 2G 退网将于 12 月 15 日落地并强化 3G 过渡建议",
            "title_original": "ARCEP confirms December 2G shutdown and 3G transition rules",
            "published_at": "2026-12-04T10:00:00Z",
            "published_date": "2026-12-04",
            "primary_bu": "FRANCE",
            "dimensions": ["REGULATORY_COMPLIANCE", "TECH_NETWORK"],
            "importance": 5,
            "summary_points": ["ARCEP 与 Orange France 确认 2G 按期退网，同时要求运营商做好 3G 退网终端替换告知。"],
            "entities": {"executives": ["Jérôme Hénique"], "regulators": ["ARCEP"], "vendors_partners": [], "competitors": []},
            "evidence_quote": "ARCEP confirms France 2G shutdown on Dec 15 and sets 3G transition recommendations.",
            "source_channel": "REGULATOR_GOV",
            "source_name": "arcep.fr",
            "original_url": "https://www.arcep.fr/actualites/2026-12-2g-3g-shutdown-rules",
        },
        embedding=llm_stub.embed_text("ARCEP 2G 3G shutdown December rules"),
        raw_content="ARCEP December 2026 official press release on 2G/3G shutdown with MasOrange benchmark note.",
        reference_date=date(2026, 12, 7),
    )
    assert current["action"] == "inserted"
    event_id = current["event"]["event_id"]

    class ConsistentDrilldownLLM(DeterministicStubLLM):
        has_gemini_key = True

        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            assert kwargs.get("days") == 365
            return [
                SearchResult(
                    title="ARCEP mid-year 2G/3G shutdown readiness check",
                    url="https://www.arcep.fr/actualites/2026-07-2g-readiness-check",
                    snippet="In July 2026, ARCEP confirmed French operators remain on schedule for December 2G shutdown.",
                    source_name="arcep.fr",
                    published_at="2026-07-20T08:00:00Z",
                    provider="tavily",
                )
            ]

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            schema = kwargs.get("response_schema")
            schema_name = getattr(schema, "__name__", "")
            if schema_name == "EntityExtractionLLMOutput":
                return {
                    "topic_focus": "法国 2G/3G 网络退网监管推进",
                    "topic_keywords": ["ARCEP", "2G", "3G", "shutdown"],
                    "source_core_consensus": "ARCEP 坚持按期推进 2G 退网，并提前前置 3G 终端替换风险治理。",
                    "entities": [
                        {
                            "entity_name": "ARCEP",
                            "entity_aliases": ["ARCEP"],
                            "entity_type": "ORGANIZATION",
                            "role_or_title": "法国电信监管机构",
                            "core_stance": "确认 2G 按期退网并细化 3G 过渡用户保护要求。",
                            "stance_polarity": "SUPPORTIVE",
                            "evidence_quote": "ARCEP confirms France 2G shutdown on Dec 15.",
                            "search_queries": ["ARCEP 2G 3G shutdown 2026"],
                        },
                        {
                            "entity_name": "MasOrange",
                            "entity_aliases": ["MasOrange"],
                            "entity_type": "ORGANIZATION",
                            "role_or_title": "欧洲对标运营商",
                            "core_stance": "MasOrange 同步推进旧网退出。",
                            "stance_polarity": "NEUTRAL",
                            "evidence_quote": "",
                            "search_queries": ["MasOrange 2G shutdown"],
                        },
                    ],
                }
            # Deliberately include an invalid evidence_id 'E999' to test hard grounding rejection
            return {
                "timeline_overview": "过去一年 ARCEP 围绕 2G/3G 退网从早期路线图指引逐步推进至中期评估与年底落地，立场高度连贯。",
                "evolution_verdict": "CONSISTENT_EVOLUTION",
                "verdict_confidence": 0.91,
                "verdict_rationale": "全年三次公开发声均强调按期退网与用户保护并重，未出现延期或反转。",
                "timeline": [
                    {
                        "date": "2026-03-15",
                        "headline": "发布 2G 退网迁移前期指引",
                        "stance_summary": "确立透明路线图与应急设备保护基线。",
                        "stance_tag": "基线确立",
                        "quote": "ARCEP urges operators to publish clear 2G sunset migration milestones.",
                        "evidence_ids": ["E1"],
                    },
                    {
                        "date": "2026-07-20",
                        "headline": "中期进度核查确认按期推进",
                        "stance_summary": "确认运营商整体节奏符合 12 月退网目标。",
                        "stance_tag": "进度印证",
                        "quote": "French operators remain on schedule for December 2G shutdown.",
                        "evidence_ids": ["E2", "E999"],
                    },
                    {
                        "date": "2026-12-04",
                        "headline": "确认 12 月 15 日 2G 退网并延伸至 3G 监管建议",
                        "stance_summary": "完成 2G 收官确认并将监管重心前移至 3G 过渡。",
                        "stance_tag": "正式落地",
                        "quote": "ARCEP confirms France 2G shutdown on Dec 15.",
                        "evidence_ids": ["E0"],
                    },
                    {
                        "date": "2026-01-01",
                        "headline": "应被过滤的幻觉节点",
                        "stance_summary": "仅引用不存在的 E999，必须被后端硬过滤丢弃。",
                        "stance_tag": "幻觉",
                        "evidence_ids": ["E999"],
                    },
                ],
                "consistency_analysis": {
                    "core_thread": "以用户无感迁移为底线，稳步推动法国 2G/3G 遗留网络按期退网。",
                    "milestones": [
                        {
                            "date": "2026-03-15",
                            "milestone_title": "退网迁移路线图定调",
                            "evolution_significance": "明确运营商信息披露与应急设备兜底义务。",
                            "viewpoint_phrase": "路线透明、应急兜底",
                            "evidence_ids": ["E1"],
                        },
                        {
                            "date": "2026-12-04",
                            "milestone_title": "2G 按期落锤并无缝衔接 3G 治理",
                            "evolution_significance": "从单一 2G 退网升级为 2G/3G 全周期退网治理。",
                            "viewpoint_phrase": "按期退网、向3G前置治理",
                            "evidence_ids": ["E0"],
                        },
                    ],
                    "key_viewpoint_phrases": ["按期退网不动摇", "应急呼叫保护优先", "从2G收官延伸至3G前置治理"],
                },
                "conflict_analysis": {
                    "has_material_conflict": False,
                    "conflict_summary": "全年表态连贯一致，无显著冲突。",
                },
            }

    app = create_app(settings=isolated_settings, llm_client=ConsistentDrilldownLLM())
    client = TestClient(app)

    # Step 1 preview endpoint
    ent_resp = client.post(f"/api/events/{event_id}/drilldown/entities", json={"max_entities": 4})
    assert ent_resp.status_code == 200
    ent_data = ent_resp.json()
    ent_names = [e["entity_name"] for e in ent_data["entities"]]
    assert "ARCEP" in ent_names
    assert "Orange España" in ent_names  # MasOrange strictly normalized
    assert "MasOrange" not in ent_names

    # Full 4-step drill-down focused on ARCEP
    dd_resp = client.post(
        f"/api/events/{event_id}/drilldown",
        json={"focus_entities": ["ARCEP"], "lookback_days": 365, "enable_web_trace": True},
    )
    assert dd_resp.status_code == 200
    dd = dd_resp.json()
    assert dd["from_cache"] is False
    assert dd["overall_verdict"] == "CONSISTENT_EVOLUTION"
    assert len(dd["entity_reports"]) == 1

    arcep_rep = dd["entity_reports"][0]
    assert arcep_rep["evolution_verdict"] == "CONSISTENT_EVOLUTION"
    assert arcep_rep["evidence_stats"]["archive_count"] == 1
    assert arcep_rep["evidence_stats"]["web_trace_count"] == 1
    # Hallucinated E999-only node must have been stripped; remaining 3 nodes ordered oldest -> newest with E0 last
    assert len(arcep_rep["timeline"]) == 3
    assert [t["date"] for t in arcep_rep["timeline"]] == ["2026-03-15", "2026-07-20", "2026-12-04"]
    assert arcep_rep["timeline"][-1]["is_current_source"] is True
    # Verify 100% real-source URL grounding (no E999 citation survived)
    all_cite_ids = {c["evidence_id"] for t in arcep_rep["timeline"] for c in t["citations"]}
    assert "E999" not in all_cite_ids
    assert all(t["original_url"].startswith("https://www.arcep.fr/") for t in arcep_rep["timeline"])
    # Step 3 milestones & viewpoint phrases
    assert len(arcep_rep["consistency_analysis"]["milestones"]) == 2
    assert "按期退网不动摇" in arcep_rep["consistency_analysis"]["key_viewpoint_phrases"]

    # Zero-DB persistence check (JSON + Markdown + index.json)
    json_rel = dd["json_path"].removeprefix("data/")
    md_rel = dd["markdown_path"].removeprefix("data/")
    assert archive.storage.exists(json_rel)
    assert archive.storage.exists(md_rel)
    assert archive.storage.exists("analytics/drilldowns/index.json")
    assert "按期退网不动摇" in (archive.storage.read_text(md_rel) or "")

    # Cache hit check & saved history listing / retrieval
    dd_cached = client.post(
        f"/api/events/{event_id}/drilldown",
        json={"focus_entities": ["ARCEP"], "lookback_days": 365, "enable_web_trace": True},
    )
    assert dd_cached.status_code == 200
    assert dd_cached.json()["from_cache"] is True
    assert dd_cached.json()["drilldown_id"] == dd["drilldown_id"]

    hist_list = client.get(f"/api/events/{event_id}/drilldowns")
    assert hist_list.status_code == 200
    assert hist_list.json()["total"] == 1

    fetched = client.get(f"/api/drilldowns/{dd['drilldown_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["drilldown_id"] == dd["drilldown_id"]


def test_source_drilldown_conflict_attribution_and_heuristic_fallback(isolated_settings: Settings) -> None:
    """Verify Step 4 conflict attribution with grounded arguments, insufficient-history guardrail, and offline heuristic fallback."""
    archive = ArchiveEngine(isolated_settings)
    llm_stub = DeterministicStubLLM()

    # Early supportive event vs. recent delay/warning event for Orange Business sovereign cloud
    archive.ingest_event(
        {
            "title": "Orange Business 确认加速 Bleu 主权云 2026 Q2 全面商用",
            "title_original": "Orange Business confirms accelerated Bleu sovereign cloud launch Q2 2026",
            "published_at": "2026-02-10T09:00:00Z",
            "published_date": "2026-02-10",
            "primary_bu": "OB",
            "dimensions": ["TECH_NETWORK", "ECOSYSTEM_VENDOR"],
            "importance": 4,
            "summary_points": ["Orange Business 承诺加速 Bleu 主权云部署并在 2026 Q2 完成 SecNumCloud 认证与全面商用。"],
            "entities": {"executives": ["Aliette Mousnier-Lompré"], "regulators": [], "vendors_partners": ["Bleu"], "competitors": []},
            "evidence_quote": "Orange Business commits to accelerate Bleu sovereign cloud launch in Q2 2026.",
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://www.orange-business.com/en/press/bleu-q2-2026-launch",
        },
        embedding=llm_stub.embed_text("Orange Business Bleu sovereign cloud launch"),
        reference_date=date(2026, 12, 7),
    )

    cur = archive.ingest_event(
        {
            "title": "Orange Business 警示 Bleu 主权云认证延期并下调年内政企迁移预期",
            "title_original": "Orange Business warns of Bleu sovereign cloud certification delay and cuts migration target",
            "published_at": "2026-12-05T10:00:00Z",
            "published_date": "2026-12-05",
            "primary_bu": "OB",
            "dimensions": ["TECH_NETWORK", "ECOSYSTEM_VENDOR"],
            "importance": 5,
            "summary_points": ["受 SecNumCloud 审计周期拉长影响，Orange Business 警示 Bleu 全面商用推迟并下调年内迁移目标。"],
            "entities": {"executives": ["Aliette Mousnier-Lompré"], "regulators": [], "vendors_partners": ["Bleu"], "competitors": []},
            "evidence_quote": "Orange Business warns Bleu sovereign cloud certification delay forces a downward target revision.",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "lesechos.fr",
            "original_url": "https://www.lesechos.fr/tech/orange-business-bleu-delay-2026",
        },
        embedding=llm_stub.embed_text("Orange Business Bleu sovereign cloud delay"),
        reference_date=date(2026, 12, 7),
    )
    event_id = cur["event"]["event_id"]
    source_id = cur["event"]["sources"][0]["source_id"]

    # 1) LLM Conflict Attribution mode
    class ConflictDrilldownLLM(DeterministicStubLLM):
        has_gemini_key = True

        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            return []

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            schema_name = getattr(kwargs.get("response_schema"), "__name__", "")
            if schema_name == "EntityExtractionLLMOutput":
                return {
                    "topic_focus": "Bleu 主权云商用与认证节奏",
                    "topic_keywords": ["Bleu", "sovereign", "cloud", "Orange Business"],
                    "source_core_consensus": "Orange Business 对 Bleu 主权云短期商用节奏转向审慎并下调年内迁移目标。",
                    "entities": [
                        {
                            "entity_name": "OBS",
                            "entity_aliases": ["Orange Business", "OBS"],
                            "entity_type": "ORGANIZATION",
                            "role_or_title": "Orange 企业级业务板块",
                            "core_stance": "警示认证延期并下调年内政企迁移预期。",
                            "stance_polarity": "CAUTIOUS",
                            "evidence_quote": "Orange Business warns Bleu certification delay.",
                            "search_queries": ["Orange Business Bleu sovereign cloud"],
                        }
                    ],
                }
            return {
                "timeline_overview": "从 2026 年 2 月的高调加速承诺转向 12 月的延期警示与目标下调，口径出现明显反转。",
                "evolution_verdict": "CONFLICT_OR_SHIFT",
                "verdict_confidence": 0.89,
                "verdict_rationale": "2 月承诺 Q2 全面商用与 12 月披露认证延期及目标下调存在直接冲突。",
                "timeline": [
                    {
                        "date": "2026-02-10",
                        "headline": "承诺 Q2 加速商用",
                        "stance_summary": "乐观预计 2026 Q2 完成认证并全面商用。",
                        "stance_tag": "积极承诺",
                        "evidence_ids": ["E1"],
                    },
                    {
                        "date": "2026-12-05",
                        "headline": "警示认证延期并下调迁移目标",
                        "stance_summary": "承认审计周期超出预期，年内政企迁移目标下修。",
                        "stance_tag": "立场下调",
                        "evidence_ids": ["E0"],
                    },
                ],
                "consistency_analysis": {"core_thread": "", "milestones": [], "key_viewpoint_phrases": []},
                "conflict_analysis": {
                    "has_material_conflict": True,
                    "conflict_summary": "Bleu 主权云商用节奏由乐观加速转为延期下修。",
                    "prior_position": "2026-02：承诺 2026 Q2 完成 SecNumCloud 认证并全面商用。",
                    "current_position": "2026-12：警示认证延期并下调年内政企迁移目标。",
                    "conflict_points": [
                        {
                            "dimension": "认证与商用时间表",
                            "earlier_statement": "承诺 2026 Q2 完成认证并全面落地。",
                            "earlier_date": "2026-02-10",
                            "later_statement": "披露认证延期并下调年内迁移预期。",
                            "later_date": "2026-12-05",
                            "shift_type": "REVERSAL",
                            "earlier_evidence_ids": ["E1"],
                            "later_evidence_ids": ["E0"],
                        }
                    ],
                    "change_drivers": [
                        {
                            "driver_category": "监管与合规审计周期",
                            "reason": "法国 SecNumCloud 高等级主权安全审计复杂度高于初期预期，迫使管理层校准交付承诺。",
                            "supporting_arguments": [
                                "2026 年 12 月报道明确指出 SecNumCloud 审计周期拉长直接拖累商用节奏。",
                                "前期 2 月发布口径基于理想化合规假设，未充分计入政企客户迁移验收窗口。",
                            ],
                            "evidence_ids": ["E1", "E0"],
                        }
                    ],
                },
            }

    app_conflict = create_app(settings=isolated_settings, llm_client=ConflictDrilldownLLM())
    client_conflict = TestClient(app_conflict)
    resp = client_conflict.post(
        f"/api/events/{event_id}/drilldown",
        json={"source_id": source_id, "lookback_days": 365, "enable_web_trace": False},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["overall_verdict"] == "CONFLICT_OR_SHIFT"
    rep = data["entity_reports"][0]
    assert rep["entity_name"] == "Orange Business"  # OBS normalized
    assert rep["conflict_analysis"]["has_material_conflict"] is True
    assert len(rep["conflict_analysis"]["conflict_points"]) == 1
    assert rep["conflict_analysis"]["conflict_points"][0]["shift_type"] == "REVERSAL"
    assert len(rep["conflict_analysis"]["change_drivers"]) == 1
    assert len(rep["conflict_analysis"]["change_drivers"][0]["supporting_arguments"]) == 2
    assert len(rep["conflict_analysis"]["change_drivers"][0]["citations"]) == 2

    # 2) Offline heuristic fallback mode (has_gemini_key=False)
    app_heur = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    client_heur = TestClient(app_heur)
    heur_resp = client_heur.post(
        f"/api/events/{event_id}/drilldown",
        json={
            "source_id": source_id,
            "focus_entities": ["Orange Business"],
            "lookback_days": 365,
            "enable_web_trace": False,
            "force_refresh": True,
        },
    )
    assert heur_resp.status_code == 200
    heur_data = heur_resp.json()
    assert heur_data["stats"]["analysis_mode"] == "heuristic"
    assert heur_data["entity_reports"][0]["evolution_verdict"] == "CONFLICT_OR_SHIFT"
    assert heur_data["entity_reports"][0]["conflict_analysis"]["has_material_conflict"] is True
    assert len(heur_data["entity_reports"][0]["conflict_analysis"]["change_drivers"]) >= 1

    # 3) Insufficient-history guardrail: 0 historical hits forces INSUFFICIENT_HISTORY even if LLM claims otherwise
    guard_resp = client_conflict.post(
        f"/api/events/{event_id}/drilldown",
        json={
            "focus_entities": ["NonexistentBrandXYZ"],
            "lookback_days": 365,
            "enable_web_trace": False,
            "force_refresh": True,
        },
    )
    assert guard_resp.status_code == 200
    assert guard_resp.json()["entity_reports"][0]["evolution_verdict"] == "INSUFFICIENT_HISTORY"


def test_dashboard_daily_refresh_meta_and_pagination_contract(isolated_settings: Settings) -> None:
    """Dashboard API exposes daily_refresh_meta (page_size=6, daily_refreshed_event_ids, updated_event_ids) cleanly."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.config_utils import today_utc

    today_iso = today_utc().isoformat()
    archive = ArchiveEngine(isolated_settings)
    e1 = archive.ingest_event(
        {
            "title": "Orange France 光纤退铜里程碑",
            "published_at": f"{today_iso}T08:00:00Z",
            "published_date": today_iso,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 4,
            "summary_points": ["铜网退网提速"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/copper-milestone-1",
        },
        _unit_vec(1),
    )["event_id"]
    e2 = archive.ingest_event(
        {
            "title": "Orange Polska 5G SA 推进",
            "published_at": f"{today_iso}T09:00:00Z",
            "published_date": today_iso,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["波兰 5G SA 进展"],
            "source_channel": "OFFICIAL",
            "source_name": "biuroprasowe.orange.pl",
            "original_url": "https://biuroprasowe.orange.pl/5g-sa-milestone-2",
        },
        _unit_vec(7),
    )["event_id"]
    archive.rebuild_active_feed()

    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)

    # 1. Fallback before any explicit daily Job state exists: infers from latest collection date
    d_fallback = client.get("/api/dashboard").json()
    meta1 = d_fallback["daily_refresh_meta"]
    assert meta1["page_size"] == 6
    assert set(meta1["daily_refreshed_event_ids"]) == {e1, e2}

    # 2. Explicit daily Job refreshed IDs + scoped refresh updated IDs are returned distinctly
    archive.save_state(
        {
            "last_run_at": f"{today_iso}T10:00:00Z",
            "last_daily_run_at": f"{today_iso}T07:30:00Z",
            "last_daily_refreshed_event_ids": [e1],
            "last_refreshed_event_ids": [e2],
        }
    )
    d_explicit = client.get("/api/dashboard").json()
    meta2 = d_explicit["daily_refresh_meta"]
    assert meta2["daily_refreshed_event_ids"] == [e1]
    assert meta2["updated_event_ids"] == [e2, e1]
    assert meta2["has_today_daily_refresh"] is True
    assert meta2["daily_content_date"] == today_iso
    assert meta2["carryover_daily_event_ids"] == []


def test_daily_refresh_batches_and_carryover_contract(isolated_settings: Settings) -> None:
    """Verify multi-day daily refresh batches preserve prior pins on empty days and expose carryover IDs on refresh days."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.collector import update_daily_refresh_batches
    from backend.config_utils import today_utc

    today_d = today_utc()
    today_iso = today_d.isoformat()
    yest_iso = (today_d - timedelta(days=1)).isoformat()
    d2_iso = (today_d - timedelta(days=2)).isoformat()

    # 1. Pure batch helper behavior across days & empty runs
    b1, ids1, cdate1 = update_daily_refresh_batches({}, yest_iso, ["e1", "e2"])
    assert cdate1 == yest_iso
    assert ids1 == ["e1", "e2"]
    assert b1 == [{"date": yest_iso, "event_ids": ["e1", "e2"]}]

    # Same-day second run merges without losing earlier IDs
    state_yest = {"daily_refresh_batches": b1, "last_daily_refreshed_event_ids": ids1, "last_daily_content_date": cdate1}
    b1b, ids1b, cdate1b = update_daily_refresh_batches(state_yest, yest_iso, ["e3"])
    assert cdate1b == yest_iso
    assert ids1b == ["e3", "e1", "e2"]

    # Next-day empty run preserves previous batch untouched (no wipeout!)
    state_yest2 = {"daily_refresh_batches": b1b, "last_daily_refreshed_event_ids": ids1b, "last_daily_content_date": cdate1b}
    b_empty, ids_empty, cdate_empty = update_daily_refresh_batches(state_yest2, today_iso, [])
    assert cdate_empty == yest_iso
    assert ids_empty == ["e3", "e1", "e2"]
    assert b_empty == b1b

    # Next-day non-empty run prepends today's batch while retaining yesterday's batch for unread carryover
    b_today, ids_today, cdate_today = update_daily_refresh_batches(state_yest2, today_iso, ["e4", "e1"])
    assert cdate_today == today_iso
    assert ids_today == ["e4", "e1"]
    assert b_today == [
        {"date": today_iso, "event_ids": ["e4", "e1"]},
        {"date": yest_iso, "event_ids": ["e3", "e1", "e2"]},
    ]

    # 2. Dashboard API integration with active events
    archive = ArchiveEngine(isolated_settings)
    ev_ids = []
    for idx, (dt, title, url) in enumerate(
        [
            (d2_iso, "Orange Belgium 5G 核心网进展", "https://orange.be/5g-core-d2"),
            (yest_iso, "Orange France 退铜阶段报告", "https://newsroom.orange.com/copper-yest-1"),
            (yest_iso, "Orange España 光纤扩容", "https://orange.es/fiber-yest-2"),
            (today_iso, "Orange Business AI 专线发布", "https://orange-business.com/ai-today-1"),
        ],
        start=1,
    ):
        eid = archive.ingest_event(
            {
                "title": title,
                "published_at": f"{dt}T08:00:00Z",
                "published_date": dt,
                "primary_bu": "FRANCE",
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [title],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": url,
            },
            _unit_vec(idx * 3),
        )["event_id"]
        ev_ids.append(eid)
    archive.rebuild_active_feed()
    e_d2, e_y1, e_y2, e_t1 = ev_ids

    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)

    # Case A: Today has NO refreshed content (only yesterday + 2-days-ago batches exist)
    archive.save_state(
        {
            "last_run_at": f"{today_iso}T07:00:00Z",
            "last_daily_run_at": f"{today_iso}T07:00:00Z",
            "last_daily_content_date": yest_iso,
            "last_daily_refreshed_event_ids": [e_y1, e_y2],
            "daily_refresh_batches": [
                {"date": yest_iso, "event_ids": [e_y1, e_y2]},
                {"date": d2_iso, "event_ids": [e_d2]},
            ],
        }
    )
    meta_no_today = client.get("/api/dashboard").json()["daily_refresh_meta"]
    assert meta_no_today["has_today_daily_refresh"] is False
    assert meta_no_today["daily_content_date"] == yest_iso
    assert meta_no_today["daily_refreshed_event_ids"] == [e_y1, e_y2]
    assert meta_no_today["carryover_daily_event_ids"] == [e_d2]
    assert meta_no_today["carryover_daily_dates"] == {e_d2: d2_iso}

    # Case B: Today refreshes [e_t1, e_y1] (e_y1 merged today -> deduplicated from carryover)
    archive.save_state(
        {
            "last_run_at": f"{today_iso}T09:00:00Z",
            "last_daily_run_at": f"{today_iso}T09:00:00Z",
            "last_daily_content_date": today_iso,
            "last_daily_refreshed_event_ids": [e_t1, e_y1],
            "daily_refresh_batches": [
                {"date": today_iso, "event_ids": [e_t1, e_y1]},
                {"date": yest_iso, "event_ids": [e_y1, e_y2]},
                {"date": d2_iso, "event_ids": [e_d2]},
            ],
        }
    )
    meta_today = client.get("/api/dashboard").json()["daily_refresh_meta"]
    assert meta_today["has_today_daily_refresh"] is True
    assert meta_today["daily_content_date"] == today_iso
    assert meta_today["daily_refreshed_event_ids"] == [e_t1, e_y1]
    assert meta_today["carryover_daily_event_ids"] == [e_y2, e_d2]
    assert meta_today["carryover_daily_dates"] == {e_y2: yest_iso, e_d2: d2_iso}


def test_dashboard_skips_embeddings_download_and_unfollow_defers_monthly_cleanup(
    isolated_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify GET /api/dashboard never reads embeddings_30d.npy and unfollow cleans active sync + monthly bg."""
    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    archive: ArchiveEngine = app.state.archive
    client = TestClient(app)

    today_str = date.today().isoformat()
    ym = today_str[:7]
    ev_id = archive.ingest_event(
        {
            "title": "Orange 5G Core Cloud Migration Milestone",
            "published_at": f"{today_str}T08:00:00Z",
            "published_date": today_str,
            "primary_bu": "FRANCE",
            "dimensions": ["TECH_NETWORK"],
            "importance": 4,
            "summary_points": ["Orange France completes cloud-native 5G SA core rollout."],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/5g-core-migration-test",
        },
        _unit_vec(21),
    )["event_id"]
    archive.rebuild_active_feed()

    wl_res = client.post(
        "/api/watchlist",
        json={
            "title": "Orange 5G Core",
            "primary_bu": "FRANCE",
            "keywords": ["5G Core"],
            "linked_event_ids": [ev_id],
            "auto_cluster": False,
        },
    )
    assert wl_res.status_code == 200
    wl_data = wl_res.json()
    wl_id = wl_data["item"]["id"]
    assert wl_data["linked_count"] == 1
    assert wl_data["deferred_archive_months"] == [ym]
    # Active feed + monthly archive JSONL both have wl_id persisted (hot sync + BackgroundTasks)
    feed_linked, _ = archive.load_active_feed(include_embeddings=False)
    assert wl_id in (next(e for e in feed_linked["events"] if e["event_id"] == ev_id).get("watchlist_ids") or [])
    month_linked = archive.read_month_events(ym)
    assert wl_id in (next(e for e in month_linked if e["event_id"] == ev_id).get("watchlist_ids") or [])

    # Spy on storage.read_npy and storage.read_bytes during GET /api/dashboard
    read_paths: list[str] = []
    orig_read_bytes = archive.storage.read_bytes
    orig_read_npy = archive.storage.read_npy

    def _spy_read_bytes(rel_path: str) -> bytes | None:
        read_paths.append(rel_path)
        return orig_read_bytes(rel_path)

    def _spy_read_npy(rel_path: str) -> Any:
        read_paths.append(f"npy:{rel_path}")
        return orig_read_npy(rel_path)

    monkeypatch.setattr(archive.storage, "read_bytes", _spy_read_bytes)
    monkeypatch.setattr(archive.storage, "read_npy", _spy_read_npy)

    dash = client.get("/api/dashboard?fresh=1")
    assert dash.status_code == 200
    body = dash.json()
    assert body["active_30d"]["total"] == 1
    assert any(w["id"] == wl_id for w in body["watchlist_groups"]["front_screen"])
    assert not any("embeddings_30d.npy" in p for p in read_paths), f"Dashboard must not download embeddings: {read_paths}"

    # Restore spies before testing unfollow
    monkeypatch.setattr(archive.storage, "read_bytes", orig_read_bytes)
    monkeypatch.setattr(archive.storage, "read_npy", orig_read_npy)

    unf = client.post(f"/api/watchlist/{wl_id}/unfollow")
    assert unf.status_code == 200
    udata = unf.json()
    assert udata["item"]["status"] == "ARCHIVED"
    assert udata["item"]["archive_reason"] == "UNFOLLOWED"
    assert udata["touched_active_count"] == 1
    assert udata["deferred_archive_months"] == [ym]
    assert isinstance(udata["watchlist"], list)

    # Active feed updated synchronously
    feed_after, _ = archive.load_active_feed(include_embeddings=False)
    ev_active = next(e for e in feed_after["events"] if e["event_id"] == ev_id)
    assert wl_id not in (ev_active.get("watchlist_ids") or [])
    assert ev_active.get("watchlist_id") is None

    # BackgroundTasks also cleaned the monthly archive JSONL cleanly
    month_recs = archive.read_month_events(ym)
    ev_month = next(e for e in month_recs if e["event_id"] == ev_id)
    assert wl_id not in (ev_month.get("watchlist_ids") or [])
    assert ev_month.get("watchlist_id") is None


def test_standalone_frontend_pages_and_event_detail_api(isolated_settings: Settings) -> None:
    """Standalone HTML routes (/analysis, /drilldown, /audit, /brief, /private), shared assets, and GET /api/events/{id}."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.config_utils import today_utc

    today_iso = today_utc().isoformat()
    shutil.copytree(DEFAULT_BASE_DIR / "frontend", isolated_settings.frontend_dir, dirs_exist_ok=True)
    archive = ArchiveEngine(isolated_settings)
    eid = archive.ingest_event(
        {
            "title": "Orange Group 独立页测试事件",
            "published_at": f"{today_iso}T09:00:00Z",
            "published_date": today_iso,
            "primary_bu": "GROUP",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["用于校验独立研判与审计页 API"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/standalone-page-test",
        },
        _unit_vec(9),
    )["event_id"]
    archive.rebuild_active_feed()

    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)

    # 1. All 6 HTML pages (main + 5 standalone subpages + .html aliases) return 200 and link semantic tokens + ES modules
    idx_resp = client.get("/")
    assert idx_resp.status_code == 200
    assert "/assets/css/tokens.css" in idx_resp.text
    assert "/assets/css/common.css" in idx_resp.text
    assert "/assets/js/dashboard/app.js" in idx_resp.text
    assert 'id="async-job-dock"' in idx_resp.text
    assert 'id="cluster-lens-alpha"' in idx_resp.text
    assert 'id="btn-dim-reclassify"' in idx_resp.text
    for forbidden_id in ('id="audit-drawer"', 'id="modal-private"', 'id="modal-brief"', 'id="modal-drilldown"'):
        assert forbidden_id not in idx_resp.text

    page_checks = [
        ("/analysis", "/analysis.html", "展开研判", "/assets/js/subpages/analysis-app.js"),
        ("/drilldown", "/drilldown.html", "定向钻取", "/assets/js/subpages/drilldown-app.js"),
        ("/audit", "/audit.html", "信源审计", "/assets/js/subpages/audit-app.js"),
        ("/brief", "/brief.html", "简报", "/assets/js/subpages/brief-app.js"),
        ("/private", "/private.html", "私有", "/assets/js/subpages/private-app.js"),
    ]
    for clean_path, html_path, marker, module_src in page_checks:
        r1 = client.get(clean_path)
        assert r1.status_code == 200, f"{clean_path} failed: {r1.status_code}"
        assert marker in r1.text
        assert "/assets/css/tokens.css" in r1.text
        assert "/assets/css/common.css" in r1.text
        assert module_src in r1.text
        assert 'id="async-job-dock"' in r1.text
        r2 = client.get(html_path)
        assert r2.status_code == 200
        assert r2.text == r1.text

    # 2. Health probes remain intact
    assert client.get("/health").status_code == 200
    assert client.get("/healthz").status_code == 200

    # 3. Nested static CSS / ES Module assets return 200 with standard MIME types; path traversal & forbidden extensions blocked
    for css_url in ("/assets/css/tokens.css", "/assets/css/common.css", "/assets/css/dashboard.css", "/assets/css/subpages.css"):
        css_resp = client.get(css_url)
        assert css_resp.status_code == 200, f"{css_url} failed"
        assert "text/css" in css_resp.headers["content-type"]

    for js_url in (
        "/assets/js/core/api.js",
        "/assets/js/core/taxonomy-store.js",
        "/assets/js/core/job-dock.js",
        "/assets/js/core/workbench-shell.js",
        "/assets/js/dashboard/app.js",
        "/assets/js/subpages/analysis-app.js",
    ):
        js_resp = client.get(js_url)
        assert js_resp.status_code == 200, f"{js_url} failed"
        assert "javascript" in js_resp.headers["content-type"]

    for blocked_url in (
        "/assets/index.html",
        "/assets/common.js",
        "/assets/../pyproject.toml",
        "/assets/js/../../pyproject.toml",
        "/assets/js/%2e%2e/%2e%2e/pyproject.toml",
        "/assets/css/..%2findex.html",
        "/assets/js\\core\\api.js",
        "/assets/js/core/api.py",
    ):
        blocked_resp = client.get(blocked_url)
        assert blocked_resp.status_code in (400, 404), f"Expected 404/400 for {blocked_url}, got {blocked_resp.status_code}"

    # 4. Fast single-event detail endpoint works and 404s on missing ID
    ev_resp = client.get(f"/api/events/{eid}")
    assert ev_resp.status_code == 200
    ev_json = ev_resp.json()
    assert ev_json["event_id"] == eid
    assert ev_json["event"]["title"] == "Orange Group 独立页测试事件"
    assert isinstance(ev_json["dimensions"], list) and len(ev_json["dimensions"]) >= 1
    assert ev_json["storage_backend"] in ("local", "gdrive")
    assert client.get("/api/events/nonexistent_evt_999").status_code == 404


def test_same_tab_navigation_and_instant_return_wiring() -> None:
    """Verify modular WorkbenchShell, cross-page GlobalJobDock, same-tab navigation, and v5 analysis UI rules."""
    frontend_dir = DEFAULT_BASE_DIR / "frontend"
    shell_js = (frontend_dir / "js" / "core" / "workbench-shell.js").read_text(encoding="utf-8")
    api_js = (frontend_dir / "js" / "core" / "api.js").read_text(encoding="utf-8")
    job_dock_js = (frontend_dir / "js" / "core" / "job-dock.js").read_text(encoding="utf-8")
    dash_app_js = (frontend_dir / "js" / "dashboard" / "app.js").read_text(encoding="utf-8")
    card_tpl_js = (frontend_dir / "js" / "dashboard" / "feed-card-template.js").read_text(encoding="utf-8")
    analysis_html = (frontend_dir / "analysis.html").read_text(encoding="utf-8")
    analysis_app_js = (frontend_dir / "js" / "subpages" / "analysis-app.js").read_text(encoding="utf-8")
    analysis_render_js = (frontend_dir / "js" / "subpages" / "analysis-render.js").read_text(encoding="utf-8")
    analysis_share_js = (frontend_dir / "js" / "subpages" / "analysis-share.js").read_text(encoding="utf-8")
    analysis_canvas_js = (frontend_dir / "js" / "subpages" / "analysis-share-canvas.js").read_text(encoding="utf-8")
    analysis_css = (frontend_dir / "css" / "subpage-analysis.css").read_text(encoding="utf-8")
    drilldown_app_js = (frontend_dir / "js" / "subpages" / "drilldown-app.js").read_text(encoding="utf-8")

    # Core CSRF header & WorkbenchShell defaults to same-tab navigation (newTab = false)
    assert "X-OIH-Client" in api_js
    assert "mountGlobalJobDock" in job_dock_js and "registerAsyncJob" in job_dock_js
    for fn in ("openAnalysisPage", "openAuditPage", "openDrilldownPage", "openBriefPage", "openPrivatePage"):
        assert f"export function {fn}(" in shell_js
        assert "newTab = true" not in shell_js
    for helper in (
        "goBackToDashboard",
        "saveDashboardCache",
        "loadDashboardCache",
        "saveNavState",
        "loadNavState",
        "cacheAnalysisResult",
        "getCachedAnalysisResult",
        "saveAnalysisBundleCache",
        "loadAnalysisBundleCache",
        "getCachedBundleAnalysis",
        "patchCachedBundleAnalysis",
        "cacheAuditDoc",
        "getCachedAuditDoc",
        "initWorkbenchShell",
    ):
        assert helper in shell_js

    # Dashboard app.js wires same-tab navigation, boot cache, pageshow sync & bundle prefetch
    assert "navAnalysisPage(eventId, ev, false)" in dash_app_js
    assert "navAuditPage(eventId, ev, false)" in dash_app_js
    assert 'navDrilldownPage(eventId || "", presetSourceId || "", presetDrilldownId || "", ev, false)' in dash_app_js
    assert "navPrivatePage(false)" in dash_app_js
    assert "bootDashboard()" in dash_app_js
    assert 'addEventListener("pageshow"' in dash_app_js
    assert "prefetchAnalysisBundle" in dash_app_js
    assert "/api/analysis/bundle" in dash_app_js
    # Main dashboard cards follow compact scanning
    assert 'class="insight-grid"' not in card_tpl_js
    assert 'class="evidence-box"' not in card_tpl_js

    # Drilldown subpage removed standalone pollDrilldownJob and delegates to GlobalJobDock
    assert "pollDrilldownJob" not in drilldown_app_js
    assert "registerAsyncJob" in drilldown_app_js
    assert "subscribeJobEvents" in drilldown_app_js

    # All 5 standalone subpages wire WorkbenchShell back navigation hook
    for fname in ("analysis.html", "audit.html", "drilldown.html", "brief.html", "private.html"):
        html = (frontend_dir / fname).read_text(encoding="utf-8")
        assert 'data-oih-back="1"' in html, f"{fname} missing data-oih-back='1'"

    # Analysis subpage v5 UI guarantees across modular HTML + JS + CSS
    analysis_all = "\n".join([analysis_html, analysis_app_js, analysis_render_js, analysis_share_js, analysis_canvas_js, analysis_css])
    assert "SUPERSET_TRANSLATION" not in analysis_all
    assert "一屏要点" not in analysis_all
    assert "MULTI_SOURCE_GRAPH" in analysis_render_js
    assert "MULTI_SOURCE_LIST" in analysis_app_js
    assert "SINGLE_SOURCE_DETAIL" in analysis_render_js
    assert "outlook-kw-pill" in analysis_render_js
    assert 'if (activeTab !== "news") return "";' in analysis_render_js
    assert "switchModeTab('detail')\">对照" in analysis_app_js
    assert "getCachedBundleAnalysis" in analysis_app_js
    assert "loadAllAnalysis" in analysis_app_js
    assert "每日批处理预生成" in analysis_app_js
    assert "📤 卡片分享" in analysis_html
    assert 'id="share-card-modal"' in analysis_html
    assert 'id="share-card-pure"' in analysis_html
    assert 'id="btn-share-screenshot"' in analysis_html
    assert "shareCardScreenshot()" in analysis_html
    assert "renderPureShareCardToPngBlob" in analysis_canvas_js
    assert "ClipboardItem" in analysis_canvas_js
    assert "resolveHeadlineQuote" in analysis_render_js
    assert "主源链接" in analysis_share_js
    assert ".compare-hub-confirm-tags" not in analysis_all
    assert "flex-direction: column;" in analysis_css[analysis_css.index(".compare-hub-item {") : analysis_css.index(".compare-hub-body {")]
    assert "renderConsensusItemsHtml" in analysis_render_js
    assert "toggleConsensusSources" in analysis_render_js
    assert "compare-hub-confirm-bar" in analysis_render_js
    assert "confirm-src-toggle" in analysis_render_js
    assert "confirm-src-tag.is-extra" in analysis_css


def test_focus_priority_inserted_merged_split_and_date_span_api(isolated_settings: Settings) -> None:
    """Verify Req 3: daily inserted/merged batch split in /api/dashboard, earliest/latest source dates,
    and modular frontend selectDefaultDailyFeedOrder & computeCardDateDisplay behavior via Node.js."""
    import re
    import subprocess
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.collector import update_daily_refresh_batches

    archive = ArchiveEngine(isolated_settings)
    today = date.today()
    d0 = today.isoformat()
    d4 = (today - timedelta(days=4)).isoformat()

    e0 = np.zeros((16,), dtype=np.float32)
    e0[0] = 1.0
    e1 = np.zeros((16,), dtype=np.float32)
    e1[1] = 1.0
    e2 = np.zeros((16,), dtype=np.float32)
    e2[2] = 1.0

    # 1. Existing card from 4 days ago, then merged with a new OFFICIAL source today
    old_card = archive.ingest_event(
        {
            "title": "Orange España 光纤批发合作框架协议",
            "published_at": f"{d4}T09:00:00Z",
            "published_date": d4,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["西班牙光纤批发协议初步签署"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "expansion.com",
            "original_url": "https://www.expansion.com/orange-espana-fiber-d4",
        },
        e0,
        reference_date=today,
    )
    merged_id = old_card["event_id"]

    m_res = archive.ingest_event(
        {
            "title": "Orange España 官方确认光纤批发协议落地",
            "published_at": f"{d0}T07:00:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["官方新闻稿确认最终商业条款"],
            "source_channel": "OFFICIAL",
            "source_name": "masorange.es",
            "original_url": "https://saladecomunicacion.masorange.es/fiber-wholesale-today",
        },
        e0,
        reference_date=today,
        merge_min_published_date=today,
        high_dup_official_only=True,
        is_daily_refresh=True,
    )
    assert m_res["action"] == "merged"

    # 2. Brand new card inserted today
    new_card = archive.ingest_event(
        {
            "title": "Orange Group 公布 2026 Q4 全球卫星直连进展",
            "published_at": f"{d0}T08:00:00Z",
            "published_date": d0,
            "primary_bu": "GROUP",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 5,
            "summary_points": ["推进 LEO 卫星直连手机试点"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/satellite-d2d-today",
        },
        e1,
        reference_date=today,
    )
    inserted_id = new_card["event_id"]

    # 3. Regular older card untouched today
    reg_card = archive.ingest_event(
        {
            "title": "OMEA 公布西非数据中心扩容计划",
            "published_at": f"{d4}T10:00:00Z",
            "published_date": d4,
            "primary_bu": "OMEA",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["新增两座 Tier III 数据中心"],
            "source_channel": "OFFICIAL",
            "source_name": "orange.com",
            "original_url": "https://www.orange.com/omea-dc-expansion",
        },
        e2,
        reference_date=today,
    )
    regular_id = reg_card["event_id"]

    archive.rebuild_active_feed(reference_date=today)

    # Persist daily batch separating inserted vs merged
    batches, daily_ids, content_date = update_daily_refresh_batches(
        {},
        run_date=d0,
        run_touched_ids=[inserted_id, merged_id],
        inserted_event_ids=[inserted_id],
        merged_event_ids=[merged_id],
    )
    assert content_date == d0
    assert batches[0]["inserted_event_ids"] == [inserted_id]
    assert batches[0]["merged_event_ids"] == [merged_id]

    archive.save_state(
        {
            "last_run_at": f"{d0}T08:30:00Z",
            "last_daily_run_at": f"{d0}T08:30:00Z",
            "last_daily_content_date": d0,
            "last_daily_refreshed_event_ids": daily_ids,
            "last_daily_inserted_event_ids": [inserted_id],
            "last_daily_merged_event_ids": [merged_id],
            "daily_refresh_batches": batches,
        }
    )

    app = create_app(isolated_settings, llm_client=DeterministicStubLLM())
    client = TestClient(app)
    dash = client.get("/api/dashboard").json()
    meta = dash["daily_refresh_meta"]
    assert meta["has_today_daily_refresh"] is True
    assert meta["daily_inserted_event_ids"] == [inserted_id]
    assert meta["daily_merged_event_ids"] == [merged_id]

    by_id = {ev["event_id"]: ev for ev in dash["active_30d"]["events"]}
    assert by_id[merged_id]["earliest_source_date"] == d4
    assert by_id[merged_id]["latest_source_date"] == d0
    assert by_id[inserted_id]["earliest_source_date"] == d0
    assert by_id[inserted_id]["latest_source_date"] == d0

    # Verify modular frontend contract in Python, and execute the live Node.js probe when node is available
    feed_cards_path = Path(__file__).resolve().parent.parent / "frontend" / "js" / "dashboard" / "feed-cards.js"
    card_tpl_path = Path(__file__).resolve().parent.parent / "frontend" / "js" / "dashboard" / "feed-card-template.js"
    feed_js = feed_cards_path.read_text(encoding="utf-8")
    tpl_js = card_tpl_path.read_text(encoding="utf-8")
    m_date = re.search(r"export (function computeCardDateDisplay\([\s\S]*?)\n\nexport function selectDefaultDailyFeedOrder", feed_js)
    m_order = re.search(r"export (function selectDefaultDailyFeedOrder\([\s\S]*?)\n\n/\*", feed_js)
    assert m_date and m_order
    assert "isTodayDailyMerged" in m_date.group(1)
    assert "dailyInsertedSet" in m_order.group(1) and "dailyMergedSet" in m_order.group(1)
    assert "card-date-range" in tpl_js

    node_bin = shutil.which("node")
    if node_bin:
        js_probe = (
            m_date.group(1)
            + "\n"
            + m_order.group(1)
            + "\n"
            + f"""
const d0 = {json.dumps(d0)};
const d4 = {json.dumps(d4)};
const evMerged = {json.dumps(by_id[merged_id], ensure_ascii=False)};
const evInserted = {json.dumps(by_id[inserted_id], ensure_ascii=False)};
const evRegular = {json.dumps(by_id[regular_id], ensure_ascii=False)};

const ddMerged = computeCardDateDisplay(evMerged, {{ isDailyMerged: true, hasTodayDailyRefresh: true, dailyContentDate: d0, serverDate: d0 }});
if (!ddMerged.isRange || ddMerged.earliestDate !== d4 || ddMerged.latestDate !== d0 || !ddMerged.isTodayDailyMerged) {{
  throw new Error("Bad merged date display: " + JSON.stringify(ddMerged));
}}
const ddInserted = computeCardDateDisplay(evInserted, {{ isDailyMerged: false, hasTodayDailyRefresh: true, dailyContentDate: d0, serverDate: d0 }});
if (ddInserted.isRange || ddInserted.earliestDate !== d0) {{
  throw new Error("Bad inserted date display: " + JSON.stringify(ddInserted));
}}

const orderRes = selectDefaultDailyFeedOrder({{
  filtered: [evRegular, evMerged, evInserted],
  dailySet: new Set([evInserted.event_id, evMerged.event_id]),
  dailyInsertedSet: new Set([evInserted.event_id]),
  dailyMergedSet: new Set([evMerged.event_id]),
  hasTodayDailyRefresh: true,
  carryoverIds: [],
  carryoverDates: {{}},
  readIds: new Set(),
  randomOrder: [evRegular.event_id],
  pageSize: 6,
  compareEvents: (a, b) => String(b.latest_source_date || b.published_date).localeCompare(String(a.latest_source_date || a.published_date)),
}});
const ids = orderRes.ordered.map(e => e.event_id);
if (ids[0] !== evInserted.event_id || ids[1] !== evMerged.event_id || ids[2] !== evRegular.event_id) {{
  throw new Error("Unexpected priority order: " + JSON.stringify(ids));
}}
console.log("FRONTEND_LOGIC_OK");
"""
        )
        proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
        assert "FRONTEND_LOGIC_OK" in proc.stdout


def test_backend_app_import_has_no_side_effects() -> None:
    """Importing `backend.app` must NOT eagerly run `create_app()` or create `_DEFAULT_APP`."""
    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import backend.app as m; "
        "assert m._DEFAULT_APP is None, 'create_app() was called eagerly on import!'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "OK" in proc.stdout

