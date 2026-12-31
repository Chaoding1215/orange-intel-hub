"""TaskRunner persistence/idempotency, anti-poisoning analysis/drilldown cache, and budget estimation tests."""

from __future__ import annotations

import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.archive_engine import ArchiveEngine
from backend.config_utils import (
    Settings,
)
from backend.core.context_loader import (
    EventContextLoader,
)
from backend.core.task_runner import TaskRunner, compute_task_fingerprint
from backend.llm_search_client import LLMSearchClient
from backend.services.event_analysis import build_event_analysis, clear_analysis_mem_cache
from backend.services.source_drilldown import SourceDrilldownEngine
from tests.conftest import (
    DeterministicStubLLM,
    _unit_vec,
    _VectorStubLLM,
    make_isolated_settings as _make_settings,
)


def test_fast_manual_archive_and_async_long_running_jobs(isolated_settings: Settings) -> None:
    """Verify fast single/batch archive returns watchlist + deferred months, and /async jobs complete via polling."""
    import time as _time

    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    archive: ArchiveEngine = app.state.archive
    client = TestClient(app)

    today_str = date.today().isoformat()
    ym = today_str[:7]
    eids: list[str] = []
    for i in range(4):
        eid = archive.ingest_event(
            {
                "title": f"Orange France Fiber & 5G Update #{i}",
                "published_at": f"{today_str}T0{i + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "FRANCE",
                "dimensions": ["TECH_NETWORK"],
                "importance": 4,
                "summary_points": [f"Orange France update milestone #{i}."],
                "entities": {"executives": ["Jérôme Hénique"], "regulators": ["ARCEP"], "vendors_partners": [], "competitors": []},
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/async-test-{i}",
            },
            _unit_vec(i + 1),
        )["event_id"]
        eids.append(eid)
    archive.rebuild_active_feed()

    # 1. Fast single manual archive returns enriched watchlist + deferred_archive_months & marks monthly JSONL
    arc_one = client.post(f"/api/events/{eids[0]}/archive", json={"confirmed": True, "remove_linked_watchlists": True})
    assert arc_one.status_code == 200
    adata = arc_one.json()
    assert adata["archived_count"] == 1
    assert adata["deferred_archive_months"] == [ym]
    assert isinstance(adata["watchlist"], list)
    feed_now, _ = archive.load_active_feed(include_embeddings=False)
    assert all(e["event_id"] != eids[0] for e in feed_now["events"])
    m_recs = {r["event_id"]: r for r in archive.read_month_events(ym)}
    assert m_recs[eids[0]]["archived_from_feed"] is True

    # 2. Fast batch manual archive
    arc_batch = client.post("/api/events/batch-archive", json={"event_ids": [eids[1]]})
    assert arc_batch.status_code == 200
    bdata = arc_batch.json()
    assert bdata["archived_count"] == 1
    assert isinstance(bdata["watchlist"], list)
    assert bdata["deferred_archive_months"] == [ym]
    m_recs2 = {r["event_id"]: r for r in archive.read_month_events(ym)}
    assert m_recs2[eids[1]]["archived_from_feed"] is True

    # 3. Async secondary clustering job -> 202 + poll until completed
    c_job_res = client.post("/api/analytics/cluster/async", json={"months": 3, "use_llm_insights": False})
    assert c_job_res.status_code == 202
    c_job_id = c_job_res.json()["job_id"]
    c_final = None
    for _ in range(60):
        poll = client.get(f"/api/jobs/{c_job_id}")
        assert poll.status_code == 200
        if poll.json()["status"] in ("completed", "failed"):
            c_final = poll.json()
            break
        _time.sleep(0.05)
    assert c_final is not None and c_final["status"] == "completed", f"Cluster job did not complete: {c_final}"
    assert c_final["result"]["total_events"] >= 2

    # 4. Async source drilldown job -> 202 + poll until completed
    dd_job_res = client.post(
        f"/api/events/{eids[2]}/drilldown/async",
        json={"enable_web_trace": False, "lookback_days": 90, "max_entities": 2},
    )
    assert dd_job_res.status_code == 202
    dd_job_id = dd_job_res.json()["job_id"]
    dd_final = None
    for _ in range(60):
        poll = client.get(f"/api/jobs/{dd_job_id}")
        assert poll.status_code == 200
        if poll.json()["status"] in ("completed", "failed"):
            dd_final = poll.json()
            break
        _time.sleep(0.05)
    assert dd_final is not None and dd_final["status"] == "completed", f"Drilldown job did not complete: {dd_final}"
    assert dd_final["result"]["event_id"] == eids[2]

    # 5. Async refresh validates scope immediately (400 on empty global scope) and runs scoped refresh asynchronously
    bad_ref = client.post("/api/refresh/async", json={"scope_type": "", "bu": "ALL"})
    assert bad_ref.status_code == 400
    good_ref = client.post(
        "/api/refresh/async",
        json={"scope_type": "bu", "bu": "FRANCE", "skip_rss": True, "skip_search": True, "fast_mode": True},
    )
    assert good_ref.status_code == 202
    r_job_id = good_ref.json()["job_id"]
    r_final = None
    for _ in range(60):
        poll = client.get(f"/api/jobs/{r_job_id}")
        assert poll.status_code == 200
        if poll.json()["status"] in ("completed", "failed"):
            r_final = poll.json()
            break
        _time.sleep(0.05)
    assert r_final is not None and r_final["status"] == "completed", f"Refresh job did not complete: {r_final}"

    # 6. GET /api/jobs lists recent jobs
    jobs_list = client.get("/api/jobs?limit=10")
    assert jobs_list.status_code == 200
    listed_ids = {j["job_id"] for j in jobs_list.json()["items"]}
    assert {c_job_id, dd_job_id, r_job_id}.issubset(listed_ids)


def test_event_adaptive_analysis_news_and_detail_modes(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify v3 analysis: keyword-phrase outlook, threshold-gated graph/list/single detail modes (no superset translation), and daily pre-generation."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.cloud_job import run_job_task
    from backend.config_utils import today_utc
    from backend.services.event_analysis import clear_analysis_mem_cache, pregenerate_event_analyses

    clear_analysis_mem_cache()
    today_iso = today_utc().isoformat()
    archive = ArchiveEngine(isolated_settings)

    # Event 1: 2-source event (< 4 default graph threshold) -> MULTI_SOURCE_LIST (no superset translation)
    snap_a = "snapshots/2026-12/src_a_ranco.md"
    snap_b = "snapshots/2026-12/src_b_ranco.md"
    archive.storage.write_text(
        snap_a,
        "# Expansion RANco\n\n"
        "Orange Spain and Vodafone Spain resumed talks to merge mobile access networks into a RANco controlled by Orange.\n\n"
        "On 3.5 GHz spectrum sites, Telefonica operates 11050 towers while Orange runs 5980 and Vodafone 2870 sites across urban Spain.",
    )
    archive.storage.write_text(
        snap_b,
        "# Reuters RANco Financing\n\n"
        "Orange Spain and Vodafone Spain are negotiating a joint mobile RANco vehicle expected to launch in 2027.\n\n"
        "Spanish antitrust regulator CNMC is expected to scrutinize wholesale spectrum remedies and minority governance safeguards.",
    )

    e_two = archive.ingest_event(
        {
            "title": "Orange 西班牙与 Vodafone 西班牙拟合建控股 RANco",
            "published_at": f"{today_iso}T08:00:00Z",
            "published_date": today_iso,
            "primary_bu": "EUROPE",
            "dimensions": ["M_A_INVESTMENT"],
            "importance": 5,
            "summary": "Orange 西班牙与 Vodafone 西班牙重启谈判，拟组建由 Orange 控股的无线接入网合资公司 RANco，预计 2027 年落地。",
            "summary_points": [
                "交易结构：新合资公司拟由 Orange 西班牙持多数股权，Vodafone 保留少数股权。",
                "市场格局：合并网络将服务逾 3720 万移动用户，3.5 GHz 基站合计 8850 个。",
                "时间线：目前重启谈判，预计 2027 年落地。",
            ],
            "strategic_significance": "显著降低西班牙双网运维与铁塔租赁成本，强化对低价竞争对手 Digi 的防线。",
            "future_impact": "2027 年若获 CNMC 监管放行，将重塑欧洲多国移动网络共享范式。",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "Expansion",
            "original_url": "https://expansion.com/orange-vodafone-ranco",
            "snapshot_path": snap_a,
            "sources": [
                {
                    "source_id": "src_exp",
                    "source_name": "Expansion",
                    "source_channel": "MAINSTREAM_MEDIA",
                    "published_at": f"{today_iso}T08:00:00Z",
                    "original_url": "https://expansion.com/orange-vodafone-ranco",
                    "snapshot_path": snap_a,
                    "role": "PRIMARY",
                },
                {
                    "source_id": "src_reu",
                    "source_name": "Reuters",
                    "source_channel": "MAINSTREAM_MEDIA",
                    "published_at": f"{today_iso}T09:00:00Z",
                    "original_url": "https://reuters.com/orange-vodafone-ranco",
                    "snapshot_path": snap_b,
                    "role": "CORROBORATING",
                },
            ],
        },
        _unit_vec(2),
    )["event_id"]

    # Event 2: 4-source event (>= 4 default graph threshold) -> MULTI_SOURCE_GRAPH
    snap_4 = []
    for i in range(4):
        sp = f"snapshots/2026-12/src_graph_{i}.md"
        archive.storage.write_text(
            sp,
            f"# Source {i + 1}\n\n"
            f"Orange Group Q4 2026 strategic update reported unique metric {100 + i * 25} million euros in segment {i + 1}.\n\n"
            f"Analysts highlighted regional expansion milestone {2027 + i} across Europe and OMEA markets.",
        )
        snap_4.append(sp)

    e_graph = archive.ingest_event(
        {
            "title": "Orange 集团发布 2026 年度战略更新与资本开支指引",
            "published_at": f"{today_iso}T09:30:00Z",
            "published_date": today_iso,
            "primary_bu": "GROUP",
            "dimensions": ["FINANCIAL_EARNINGS"],
            "importance": 5,
            "summary": "Orange 集团公布年度战略更新，上调自由现金流指引并明确欧洲光纤与 OMEA 移动增长目标。",
            "summary_points": [
                "现金流目标：有机现金流指引上调至 40 亿欧元以上。",
                "区域引擎：OMEA 保持双位数营收增长，法国光纤渗透率持续提升。",
            ],
            "strategic_significance": "强化集团自由现金流护城河，支撑高股息与资本开支平衡。",
            "future_impact": "2027 年估值修复窗口打开，提升欧洲电信板块配置吸引力。",
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/2026-strategy-update",
            "snapshot_path": snap_4[0],
            "sources": [
                {
                    "source_id": f"src_g_{i}",
                    "source_name": name,
                    "source_channel": "OFFICIAL" if i == 0 else "MAINSTREAM_MEDIA",
                    "published_at": f"{today_iso}T09:{30 + i:02d}:00Z",
                    "original_url": f"https://example.com/orange-strategy-{i}",
                    "snapshot_path": snap_4[i],
                    "role": "PRIMARY" if i == 0 else "CORROBORATING",
                }
                for i, name in enumerate(["Orange Newsroom", "Reuters", "Bloomberg", "Mobile World Live"])
            ],
        },
        _unit_vec(7),
    )["event_id"]

    # Event 3: Rich single-source security report -> expands naturally beyond 5 bullets + official quote, zero English/nav leakage
    snap_single = "snapshots/2026-12/src_single.md"
    archive.storage.write_text(
        snap_single,
        "# Orange Cyberdefense 2027 Security Navigator\n"
        "- **Source**: newsroom.orange.com\n"
        "- **URL**: https://newsroom.orange.com/cyberdefense-2027-security-report\n\n"
        "[About us](/en/about-us) [Our impact](/en/our-impact)\n"
        "ORA 16,58€ +0,91%\n\n"
        "Ransomware extortion incidents targeting mid-sized industrial manufacturers increased by 34% across Germany, Belgium, and Nordic corridors.\n\n"
        "托管检测与响应（MDR）遥测平台覆盖全球 18 个安全运营中心，日均处理 1420 亿条企业网络威胁遥测信号。\n\n"
        "面向欧洲银行与国防机构的后量子密码合规审计订单翻倍，重点支撑欧盟 NIS2 指令落地窗口期。\n\n"
        "面向中大型制造企业的勒索软件敲诈事件同比激增 34%，德国、比利时与北欧工业走廊受冲击最为显著。",
    )
    rich_points = [
        f"核心指标{i}：Orange Cyberdefense 在 2027 安全报告中披露第 {i} 项深度安全与营收指标，包含欧洲政企客户防护响应时长、自动化检测比例及前9个月营收增长12.2%至10亿欧元等完整细节。"
        for i in range(1, 6)
    ]
    e_single = archive.ingest_event(
        {
            "title": "Orange Cyberdefense 2027安全报告：AI加速网络攻击，前9个月营收增长12.2%至10亿欧元",
            "title_original": "Orange Cyberdefense Security Navigator 2027",
            "published_at": f"{today_iso}T10:00:00Z",
            "published_date": today_iso,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary": "Orange Cyberdefense 发布 2027 安全报告，指出 AI 加速网络攻击但未改变安全基本面，前 9 个月营收同比增长 12.2% 至 10 亿欧元。",
            "summary_points": rich_points,
            "strategic_significance": "巩固 Orange Cyberdefense 在欧洲托管安全服务的领先地位。",
            "future_impact": "带动高毛利政企安全托管与 AI 防御订单持续扩张。",
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/cyberdefense-2027-security-report",
            "snapshot_path": snap_single,
            "evidence_quote": "AI speeds up attacks but doesn't change cybersecurity basics.",
        },
        _unit_vec(11),
    )["event_id"]
    archive.rebuild_active_feed()

    llm_stub = DeterministicStubLLM()
    app = create_app(settings=isolated_settings, llm_client=llm_stub)
    client = TestClient(app)

    # 1. Pre-generate BOTH News & Detail analyses via scheduled job helper -> first API call & bundle hit cache immediately!
    pregen = pregenerate_event_analyses(archive, llm_stub, isolated_settings, [e_two, e_graph, e_single], max_events=10)
    assert pregen["section"] == "all"
    assert pregen["generated"] == 3
    assert pregen["failed"] == 0
    assert pregen["bundle_ready_count"] == 3

    # Bundle API returns all 3 active events with BOTH News and Detail ready for 0ms frontend hydration
    r_bundle = client.get("/api/analysis/bundle")
    assert r_bundle.status_code == 200
    bundle_data = r_bundle.json()
    assert bundle_data["status"] == "ok"
    assert bundle_data["ready_count"] == 3
    assert set(bundle_data["items"].keys()) == {e_two, e_graph, e_single}
    for eid in (e_two, e_graph, e_single):
        b_an = bundle_data["items"][eid]["analysis"]
        assert b_an["news_ready"] is True
        assert b_an["detail_ready"] is True
        assert b_an["pregenerated"] is True

    # Zero-snapshot-I/O cache hit verification: serving pre-generated dual-tab analysis must NOT touch snapshot files
    import backend.services.event_analysis.service as ea_mod

    orig_load_docs = ea_mod._load_source_documents
    load_doc_calls: list[str] = []

    def _spy_load_docs(arc, ev):
        load_doc_calls.append(str(ev.get("event_id") or ""))
        return orig_load_docs(arc, ev)

    monkeypatch.setattr(ea_mod, "_load_source_documents", _spy_load_docs)
    r_pregen_hit = client.get(f"/api/events/{e_two}/analysis?section=all")
    assert r_pregen_hit.status_code == 200
    assert load_doc_calls == []
    a_all = r_pregen_hit.json()["analysis"]
    assert a_all["from_cache"] is True
    assert a_all["news_ready"] is True
    assert a_all["detail_ready"] is True
    assert a_all["pregenerated"] is True
    assert a_all["news"]["lead_summary"]
    assert len(a_all["news"]["bullets"]) >= 2
    # Keyword-phrase strategic outlook items are populated and concise
    sig_phrases = a_all["strategic_outlook"]["significance_phrases"]
    imp_phrases = a_all["strategic_outlook"]["impact_phrases"]
    assert len(sig_phrases) >= 1 and len(imp_phrases) >= 1
    assert all(len(p["keyword"]) <= 8 and len(p["note"]) <= 26 for p in sig_phrases + imp_phrases)

    # Rich report naturally expands beyond 5 bullets without one-screen truncation + zero English/nav leakage
    r_rich_news = client.get(f"/api/events/{e_single}/analysis?section=news")
    assert r_rich_news.status_code == 200
    assert load_doc_calls == []
    rich_news = r_rich_news.json()["analysis"]["news"]
    assert len(rich_news["bullets"]) >= 7
    assert rich_news["char_count"] > 560
    assert all("Ransomware extortion" not in b["detail"] for b in rich_news["bullets"])
    assert all("/en/about-us" not in b["detail"] and "Source**:" not in b["detail"] for b in rich_news["bullets"])
    assert rich_news["source_quote"] == "AI speeds up attacks but doesn't change cybersecurity basics – Orange"

    # 2. Detail mode for 2-source event (< 4 threshold) -> MULTI_SOURCE_LIST (no superset translation)
    r_two_detail = client.get(f"/api/events/{e_two}/analysis?section=detail")
    assert r_two_detail.status_code == 200
    assert r_two_detail.json()["analysis"]["from_cache"] is True
    d_two = r_two_detail.json()["analysis"]["detail"]
    assert d_two["detail_mode"] == "MULTI_SOURCE_LIST"
    assert d_two["graph_min_sources"] == 4
    assert "translation_paragraphs" not in d_two
    assert len(d_two["consensus_points"]) >= 1
    assert len(d_two["source_differences"]) == 2

    # 3. Detail mode for 4-source event (>= 4 threshold) -> MULTI_SOURCE_GRAPH
    r_graph = client.get(f"/api/events/{e_graph}/analysis?section=detail")
    assert r_graph.status_code == 200
    assert r_graph.json()["analysis"]["from_cache"] is True
    d_graph = r_graph.json()["analysis"]["detail"]
    assert d_graph["detail_mode"] == "MULTI_SOURCE_GRAPH"
    assert d_graph["source_count"] == 4
    assert len(d_graph["source_differences"]) == 4

    # Env override DETAIL_GRAPH_MIN_SOURCES=6 switches 4-source event back to MULTI_SOURCE_LIST (re-reads snapshots once)
    monkeypatch.setenv("DETAIL_GRAPH_MIN_SOURCES", "6")
    r_graph_thresh6 = client.get(f"/api/events/{e_graph}/analysis?section=detail")
    assert r_graph_thresh6.status_code == 200
    assert r_graph_thresh6.json()["analysis"]["detail"]["detail_mode"] == "MULTI_SOURCE_LIST"
    assert r_graph_thresh6.json()["analysis"]["detail"]["graph_min_sources"] == 6
    assert e_graph in load_doc_calls
    monkeypatch.delenv("DETAIL_GRAPH_MIN_SOURCES", raising=False)
    monkeypatch.setattr(ea_mod, "_load_source_documents", orig_load_docs)

    # 4. Detail mode for 1-source event -> SINGLE_SOURCE_DETAIL (no superset translation)
    r_single = client.get(f"/api/events/{e_single}/analysis?section=detail")
    assert r_single.status_code == 200
    d_single = r_single.json()["analysis"]["detail"]
    assert d_single["detail_mode"] == "SINGLE_SOURCE_DETAIL"
    assert "translation_paragraphs" not in d_single
    assert len(d_single["source_differences"]) == 1
    assert len(d_single["source_differences"][0]["unique_points"]) >= 1

    # 5. Cloud Run Job tasks `pregenerate-analysis` & `pregenerate-news` are idempotent (hit bundle cache immediately)
    for task_name in ("pregenerate-analysis", "pregenerate-news"):
        job_res = run_job_task(task_name, settings=isolated_settings, llm_client=llm_stub)
        assert job_res["status"] == "ok"
        assert job_res["analysis_pregen"]["cache_hits"] == 3
        assert job_res["analysis_pregen"]["generated"] == 0
        assert job_res["analysis_pregen"]["bundle_ready_count"] == 3
        assert job_res["news_pregen"]["cache_hits"] == 3


def test_degraded_heuristic_never_persisted_and_auto_heals_with_llm(
    isolated_settings: Settings,
) -> None:
    """Verify: (1) boilerplate/nav & English snapshot lines never leak into Chinese heuristic news;
    (2) transient LLM failures never persist degraded heuristic caches or pollute the 30d bundle;
    (3) pre-existing degraded heuristic cache files auto-heal via LLM;
    (4) bounded sliding-window pregen enforces budget_seconds and still writes the bundle."""
    import time as _time
    from backend.config_utils import today_utc
    from backend.core.context_loader import strip_snapshot_boilerplate as _strip_snapshot_boilerplate
    from backend.services.event_analysis import (
        ANALYSIS_BUNDLE_REL,
        ANALYSIS_CACHE_DIR_REL,
        ANALYSIS_SCHEMA_VERSION,
        _compute_fingerprint,
        build_event_analysis,
        clear_analysis_mem_cache,
        pregenerate_event_analyses,
    )

    clear_analysis_mem_cache()
    today_iso = today_utc().isoformat()
    archive = ArchiveEngine(isolated_settings)

    # 1. Verify _strip_snapshot_boilerplate strips archive_engine headers & Orange website nav chrome
    raw_snap = (
        "# Orange increases Djoliba capacity\n"
        "- **Source**: orange.com\n"
        "- **URL**: https://www.orange.com/en/press-release/djoliba\n"
        "---\n\n"
        "[About us](/en/about-us) [Our impact](/en/our-impact)\n"
        "ORA 16,58€ +0,91%\n\n"
        "From December 2026, Djoliba capacity increases sixfold from 400 Gbit/s to 2.4 Tbit/s across eight West African countries."
    )
    cleaned = _strip_snapshot_boilerplate(raw_snap)
    assert "Source**:" not in cleaned
    assert "URL**:" not in cleaned
    assert "/en/about-us" not in cleaned
    assert "ORA 16,58€" not in cleaned
    assert "Djoliba capacity increases sixfold" in cleaned

    snap_rel = "snapshots/2026-12/djoliba_en.md"
    archive.storage.write_text(snap_rel, raw_snap)

    created_ids: list[str] = []
    for idx in range(4):
        pts = [
            f"核心事实：Orange 将西非 Djoliba 陆地光纤网络容量提升六倍至 2.4 Tbit/s（样本 {idx + 1}）。",
            "背后动因：应对西非海缆中断风险，依托 ASON 光网络技术强化陆海互补韧性。",
            "执行节奏：2026 年 12 月生效，2027 年扩建至几内亚比绍、塞拉利昂及刚果（金）。",
        ]
        eid = archive.ingest_event(
            {
                "title": f"Orange 将西非 Djoliba 光纤网络容量提升六倍（样本 {idx + 1}）",
                "published_at": f"{today_iso}T08:0{idx}:00Z",
                "published_date": today_iso,
                "primary_bu": "OMEA",
                "dimensions": ["NETWORK_INFRA"],
                "importance": 5,
                "summary": "；".join(pts),
                "summary_points": pts,
                "strategic_significance": "强化西非陆海互补骨干网韧性，巩固 OMEA 区域批发连接优势。",
                "future_impact": "2027 年扩建三国后将带动西非政企与运营商专线收入增长。",
                "source_channel": "OFFICIAL",
                "source_name": "orange.com",
                "original_url": f"https://www.orange.com/en/press-release/djoliba-{idx}",
                "snapshot_path": snap_rel,
                "evidence_quote": "From December 2026, Djoliba's capacity will increase from 400 Gbit/s to 2.4 Tbit/s.",
            },
            _unit_vec(idx + 3),
        )["event_id"]
        created_ids.append(eid)
    archive.rebuild_active_feed()

    class _FlakyAnalysisLLM:
        has_gemini_key = True

        def __init__(self, *, fail: bool = False, delay: float = 0.0) -> None:
            self.fail = fail
            self.delay = delay
            self.calls = 0

        def generate_json(self, prompt: str, **kwargs):
            self.calls += 1
            if self.delay > 0:
                _time.sleep(self.delay)
            if self.fail:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limit")
            schema = kwargs.get("response_schema")
            schema_name = getattr(schema, "__name__", "")
            if schema_name == "NewsOnlyLLMOutput":
                return {
                    "news": {
                        "source_quote": "Djoliba capacity increases sixfold to 2.4 Tbit/s – Orange",
                        "lead_summary": "Orange 宣布将西非 Djoliba 跨境陆地光纤网络容量由 400 Gbit/s 提升六倍至 2.4 Tbit/s。",
                        "bullets": [
                            {"phrase": "容量跃升六倍", "detail": "覆盖西非 8 国超 1.2 万公里陆地光缆，2026 年 12 月起升至 2.4 Tbit/s。"},
                            {"phrase": "扩建西非三国", "detail": "2027 年将延伸至几内亚比绍、塞拉利昂及刚果（金），提升陆海路由冗余。"},
                        ],
                    },
                    "strategic_outlook": {
                        "strategic_significance": "强化西非陆海互补骨干网韧性。",
                        "future_impact": "带动西非运营商批发带宽与政企专线增长。",
                        "significance_phrases": [{"keyword": "陆海韧性", "note": "海缆中断时快速重路由"}],
                        "impact_phrases": [{"keyword": "三国扩建", "note": "2027年新增商用增长点"}],
                    },
                }
            return {
                "detail": {
                    "mode_reason": "单信源官方发布，提炼核心量化事实与时间节点。",
                    "consensus_points": [],
                    "source_differences": [
                        {
                            "source_id": "src_1",
                            "source_name": "orange.com",
                            "unique_points": [
                                {"tag": "数据要点", "phrase": "六倍扩容", "detail": "2026年12月起容量由400 Gbit/s增至2.4 Tbit/s。"}
                            ],
                        }
                    ],
                    "discrepancies": [],
                }
            }

    e0 = created_ids[0]
    failing_llm = _FlakyAnalysisLLM(fail=True)

    # 2. Transient LLM failure -> returns clean Chinese fallback (zero English/nav leakage) and DOES NOT write disk cache
    degraded_res = build_event_analysis(archive, failing_llm, isolated_settings, e0, section="all")
    assert degraded_res is not None
    an_deg = degraded_res["analysis"]
    assert an_deg["degraded_fallback"] is True
    assert an_deg["analysis_mode"] == "heuristic"
    assert an_deg["pregenerated"] is False
    bullets_deg = an_deg["news"]["bullets"]
    assert len(bullets_deg) == 3
    assert all("Djoliba capacity increases" not in b["detail"] for b in bullets_deg)
    assert all("/en/about-us" not in b["detail"] and "Source**:" not in b["detail"] for b in bullets_deg)
    assert archive.storage.read_json(f"{ANALYSIS_CACHE_DIR_REL}/{e0}.json") is None

    # 3. Plant a legacy poisoned heuristic cache file on disk (like prod Djoliba) -> auto-heals via LLM!
    ev0 = archive.find_event_by_id(e0)
    assert ev0 is not None
    fp0 = _compute_fingerprint(ev0, has_llm=True, graph_min_sources=4)
    archive.storage.write_json(
        f"{ANALYSIS_CACHE_DIR_REL}/{e0}.json",
        {
            "event_id": e0,
            "fingerprint": fp0,
            "last_updated_at": ev0.get("last_updated_at", ""),
            "schema_version": ANALYSIS_SCHEMA_VERSION,
            "analysis": {
                "analysis_mode": "heuristic",
                "news_ready": True,
                "detail_ready": True,
                "news": {"lead_summary": "poisoned", "bullets": [{"phrase": "bad", "detail": "[About us](/en/about-us)"}]},
                "detail": {"detail_mode": "SINGLE_SOURCE_DETAIL", "source_differences": []},
            },
        },
    )
    clear_analysis_mem_cache()
    healthy_llm = _FlakyAnalysisLLM(fail=False)
    healed_pregen = pregenerate_event_analyses(
        archive, healthy_llm, isolated_settings, [e0], section="all", max_workers=2, rebuild_bundle=True
    )
    assert healed_pregen["generated"] == 1
    assert healed_pregen["failed"] == 0
    assert healed_pregen["bundle_ready_count"] == 1

    healed_disk = archive.storage.read_json(f"{ANALYSIS_CACHE_DIR_REL}/{e0}.json")
    assert healed_disk is not None
    assert healed_disk["analysis"]["analysis_mode"] == "llm"
    assert healed_disk["analysis"]["degraded_fallback"] is False
    assert healed_disk["analysis"]["pregenerated"] is True

    # 4. Bounded sliding-window budget: tight budget stops queuing remaining events & STILL persists bundle
    clear_analysis_mem_cache()
    slow_llm = _FlakyAnalysisLLM(fail=False, delay=0.12)
    bounded = pregenerate_event_analyses(
        archive,
        slow_llm,
        isolated_settings,
        created_ids,
        section="all",
        max_workers=2,
        budget_seconds=0.15,
        rebuild_bundle=True,
    )
    assert bounded["cache_hits"] == 1
    assert bounded["generated"] >= 1
    assert bounded["skipped_budget"] >= 1
    bundle_disk = archive.storage.read_json(ANALYSIS_BUNDLE_REL)
    assert bundle_disk is not None
    assert bundle_disk["ready_count"] == bounded["bundle_ready_count"] >= 2
    assert all(
        item["analysis"]["analysis_mode"] == "llm"
        for item in bundle_disk["items"].values()
    )


def test_budget_pricing_thoughts_cache_and_threadpool_session(isolated_settings: Settings) -> None:
    """Verify exact USD->EUR token pricing (including thinking tokens & cached input),
    thread-pool CostSession aggregation, and atomic JSONL ledger + summary persistence."""
    from concurrent.futures import ThreadPoolExecutor
    from backend.archive_engine import ArchiveEngine
    from backend.budget_manager import (
        BudgetManager,
        DEFAULT_BUDGET_POLICY,
        bind_cost_session,
        calculate_call_cost,
        get_active_cost_session,
    )

    # 1. Exact pricing verification: gemini-4-neon (input $1.25/1M, cached $0.3125/1M, output/thoughts $10.00/1M, rate 0.92)
    cost = calculate_call_cost(
        model="gemini-4-neon",
        policy=DEFAULT_BUDGET_POLICY,
        input_tokens=100_000,
        cached_input_tokens=40_000,
        output_tokens=10_000,
        thoughts_tokens=5_000,
    )
    # non-cached in = 60k * 1.25 / 1M = 0.075; cached = 40k * 0.3125 / 1M = 0.0125; out+thoughts = 15k * 10 / 1M = 0.15
    # total USD = 0.2375; EUR = 0.2375 * 0.92 = 0.2185
    assert abs(cost["cost_usd"] - 0.2375) < 1e-6
    assert abs(cost["cost_eur"] - 0.2185) < 1e-6

    # Local Ollama embedding must be €0.00
    free_cost = calculate_call_cost(
        model="ollama:bge-m3",
        policy=DEFAULT_BUDGET_POLICY,
        input_tokens=50_000,
        is_local_free=True,
    )
    assert free_cost["cost_eur"] == 0.0

    # 2. Multi-threaded CostSession aggregation & zero-DB JSONL ledger persistence
    archive = ArchiveEngine(isolated_settings)
    bm = BudgetManager(isolated_settings, storage=archive.storage, archive=archive)

    with bm.track_task(
        task_type="drilldown",
        label="并发钻取测试",
        trigger_source="interactive",
        estimate={"estimated_eur": 0.25, "estimated_high_eur": 0.36},
    ) as session:
        parent = get_active_cost_session()
        assert parent is session

        def _worker(idx: int) -> None:
            with bind_cost_session(parent):
                s = get_active_cost_session()
                assert s is not None and s is session
                s.record_call(
                    model="gemini-4-hydrogen" if idx == 0 else "gemini-4-neon",
                    operation="generate_json",
                    purpose="drilldown_entities" if idx == 0 else "drilldown_evolution",
                    input_tokens=10_000,
                    output_tokens=2_000,
                    thoughts_tokens=1_000 if idx > 0 else 0,
                )

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(_worker, [0, 1, 2]))

    summary = session.summarize(include_calls=True)
    assert summary["total_calls"] == 3
    assert summary["actual_eur"] > 0
    assert len(summary["by_model"]) == 2
    assert len(summary["by_purpose"]) == 2

    # Ledger & hot summary persisted on disk
    hot = bm.get_summary(include_recent=True)
    assert hot["today_calls"] == 3
    assert hot["month_tasks"] == 1
    assert abs(hot["month_eur"] - summary["actual_eur"]) < 1e-5
    ledger = bm.get_ledger(limit=10)
    assert ledger["total"] == 1
    assert ledger["items"][0]["task_id"] == session.task_id


def test_budget_api_409_confirmation_gate_and_actual_cost_summary(isolated_settings: Settings) -> None:
    """Verify > €1.00 conservative upper-bound triggers HTTP 409 BUDGET_CONFIRMATION_REQUIRED,
    retried request with X-Budget-Confirmed + token succeeds, and returns itemized llm_cost."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.archive_engine import ArchiveEngine
    from backend.budget_manager import get_active_cost_session
    from backend.config_utils import today_utc

    class _TrackedStubLLM(DeterministicStubLLM):
        has_gemini_key = True

        def generate_text(self, prompt: str, **kwargs: Any) -> str:
            session = get_active_cost_session()
            if session is not None:
                session.record_call(
                    model=isolated_settings.gemini_model_fast,
                    operation="generate_text",
                    purpose=str(kwargs.get("purpose") or "export_brief"),
                    input_tokens=4500,
                    output_tokens=900,
                )
            return "管理层执行摘要：Orange Group 加速推进 5G SA 与光纤协同。"

    archive = ArchiveEngine(isolated_settings)
    ev = archive.ingest_event(
        {
            "title": "Orange 法国推进 5G SA 商用网络升级",
            "published_at": f"{today_utc().isoformat()}T08:00:00Z",
            "published_date": today_utc().isoformat(),
            "primary_bu": "FRANCE",
            "related_bus": ["FRANCE"],
            "dimensions": ["NETWORK_TECH"],
            "importance": 4,
            "summary_points": ["Orange 法国升级 5G SA 核心网"],
            "evidence_quote": "Orange France advances 5G SA core rollout.",
            "source_channel": "OFFICIAL",
            "source_name": "Orange Newsroom",
            "original_url": "https://newsroom.orange.com/budget-gate-test-1",
        },
        np.ones(8, dtype=np.float32),
        raw_content="Orange France advances 5G SA core network rollout across Paris and Lyon.",
    )["event"]
    archive.rebuild_active_feed()

    app = create_app(settings=isolated_settings, llm_client=_TrackedStubLLM())
    client = TestClient(app)

    # 1. Verify policy GET/PUT & raise fast model price temporarily so conservative upper bound > €1.00
    pol_r = client.get("/api/budget/policy")
    assert pol_r.status_code == 200
    assert pol_r.json()["confirm_threshold_eur"] == 1.0
    assert pol_r.json()["confirm_basis"] == "upper_bound"

    # Raise output price to simulate a > €1.00 task cleanly
    upd_r = client.put(
        "/api/budget/policy",
        json={
            "confirm_threshold_eur": 1.0,
            "pricing_usd_per_1m": {
                isolated_settings.gemini_model_fast: {"input": 200.0, "output": 1000.0, "cached_input": 50.0}
            },
        },
    )
    assert upd_r.status_code == 200

    # 2. Pre-flight estimate endpoint confirms requires_confirmation=True (conservative upper bound > €1.00)
    est_r = client.post(
        "/api/budget/estimate",
        json={"task_type": "export_brief", "params": {"event_ids": [ev["event_id"]], "use_llm": True}},
    )
    assert est_r.status_code == 200
    est_data = est_r.json()
    assert est_data["requires_confirmation"] is True
    assert est_data["estimated_high_eur"] > 1.0
    assert est_data["confirm_token"]

    # 3. Unconfirmed trigger must be blocked with HTTP 409 BUDGET_CONFIRMATION_REQUIRED
    blocked = client.post(
        "/api/archive/export-brief",
        json={"event_ids": [ev["event_id"]], "use_llm": True},
    )
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["code"] == "BUDGET_CONFIRMATION_REQUIRED"
    assert detail["estimate"]["estimated_high_eur"] > 1.0
    token = detail["estimate"]["confirm_token"]

    # 4. Confirmed retry succeeds and returns itemized actual llm_cost
    ok_r = client.post(
        "/api/archive/export-brief",
        json={"event_ids": [ev["event_id"]], "use_llm": True},
        headers={"X-Budget-Confirmed": "true", "X-Budget-Confirm-Token": token},
    )
    assert ok_r.status_code == 200
    payload = ok_r.json()
    assert "llm_cost" in payload
    cost = payload["llm_cost"]
    assert cost["total_calls"] == 1
    assert cost["actual_eur"] > 0
    assert cost["by_model"][0]["model"] == isolated_settings.gemini_model_fast
    assert cost["by_purpose"][0]["purpose"] == "export_brief"

    # 5. Summary, ledger & dashboard budget_summary reflect the spend
    sum_r = client.get("/api/budget/summary")
    assert sum_r.status_code == 200
    assert sum_r.json()["month_calls"] == 1
    assert sum_r.json()["month_eur"] > 0

    dash_r = client.get("/api/dashboard")
    assert dash_r.status_code == 200
    assert dash_r.json()["budget_summary"]["month_calls"] == 1


def test_scheduled_batch_strategy_a_auto_degrade_and_hard_cap(isolated_settings: Settings) -> None:
    """Verify Strategy A (auto_degrade) switches scheduled daily jobs to economy mode when over cap,
    downgrades deep->fast on runtime soft cap, and enforces hard cap cleanly without crashing."""
    from types import SimpleNamespace
    from backend.archive_engine import ArchiveEngine
    from backend.budget_manager import BudgetHardCapExceededError, BudgetManager
    from backend.cloud_job import run_job_task

    archive = ArchiveEngine(isolated_settings)
    bm = BudgetManager(isolated_settings, storage=archive.storage, archive=archive)

    # 1. Force tight daily_run_hard_cap_eur to trigger Strategy A auto_degrade preflight
    bm.save_policy(
        {
            "batch_policy": {
                "strategy": "auto_degrade",
                "daily_run_soft_warn_eur": 0.01,
                "daily_run_hard_cap_eur": 0.02,
                "daily_total_cap_eur": 3.0,
                "monthly_total_cap_eur": 30.0,
            }
        }
    )

    class _KeyedFakeLLM(DeterministicStubLLM):
        has_gemini_key = True

    bm_keyed = BudgetManager(isolated_settings, storage=archive.storage, archive=archive, llm_client=_KeyedFakeLLM())
    eval_res = bm_keyed.evaluate_scheduled_batch("daily", {"bu": "ALL"})
    assert eval_res["strategy"] == "auto_degrade"
    assert eval_res["decision"] == "run_degraded"
    assert eval_res["economy_mode"] is True
    assert "preflight_auto_degrade" in eval_res["actions"]

    # 2. Verify LLMSearchClient runtime deep->fast downgrade on soft cap & BudgetHardCapExceededError on hard cap
    cfg_with_key = Settings(
        **{
            **isolated_settings.__dict__,
            "gemini_api_key": "test_dummy_key_for_unit_test",
        }
    )
    real_client = LLMSearchClient(cfg_with_key)
    called_models: list[str] = []

    class _FakeGenAIModels:
        def generate_content(self, *, model: str, contents: str, config: Any) -> Any:
            called_models.append(model)
            return SimpleNamespace(
                text='{"ok": true}',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=200_000,
                    candidates_token_count=50_000,
                    thoughts_token_count=0,
                    cached_content_token_count=0,
                    total_token_count=250_000,
                ),
            )

    real_client._genai_local.client = SimpleNamespace(models=_FakeGenAIModels())

    with bm.track_task(
        task_type="daily",
        label="测试运行时降级与硬熔断",
        trigger_source="scheduled",
        soft_cap_eur=0.05,
        hard_cap_eur=0.10,
        initial_degraded_mode=True,
    ) as session:
        # First call requests deep=True, but initial_degraded_mode=True -> must downgrade to fast model!
        out = real_client.generate_json("test prompt", deep=True, purpose="multi_source_resynthesis")
        assert out == {"ok": True}
        assert called_models[-1] == cfg_with_key.gemini_model_fast
        # Call cost (~200k*0.30 + 50k*2.50)/1M * 0.92 = €0.1702 > €0.10 hard cap!
        assert session.is_hard_capped() is True
        # Second call must raise BudgetHardCapExceededError cleanly
        with pytest.raises(BudgetHardCapExceededError):
            real_client.generate_json("should block", deep=False, purpose="analysis_news")

    assert session.summarize()["calls"][0].get("degraded_from") == cfg_with_key.gemini_model_deep

    # 3. Verify cloud_job daily task runs cleanly and persists scheduled ledger record with budget_evaluation
    job_res = run_job_task(
        "daily",
        bu="FRANCE",
        skip_rss=True,
        skip_search=True,
        settings=isolated_settings,
        llm_client=DeterministicStubLLM(),
    )
    assert job_res["status"] == "ok"
    assert "budget_evaluation" in job_res
    assert job_res["budget_evaluation"]["strategy"] == "auto_degrade"
    assert "llm_cost" in job_res
    assert job_res["llm_cost"]["trigger_source"] == "scheduled"


def test_task_runner_persistence_restart_pruning_and_idempotency(tmp_path: Path) -> None:
    """Jobs persist to feed/jobs/<id>.json, survive restart, prune cleanly, and deduplicate running fingerprints."""
    cfg = _make_settings(tmp_path)
    archive = ArchiveEngine(cfg)
    runner = TaskRunner(storage=archive.storage, max_workers=2, max_persisted_jobs=5)

    gate = threading.Event()
    started = threading.Event()
    executions = 0

    def _slow_worker(set_stage: Any) -> dict[str, Any]:
        nonlocal executions
        executions += 1
        set_stage("工作中", 45)
        started.set()
        gate.wait(timeout=5.0)
        return {"ok": True, "runs": executions}

    fp = compute_task_fingerprint("cluster", {"months": 3})
    env1 = runner.submit_async(
        kind="cluster",
        label="测试聚类任务",
        initial_stage="启动中",
        estimated_seconds=10,
        runner=_slow_worker,
        meta={"months": 3},
        fingerprint=fp,
    )
    assert env1["reused_existing"] is False
    assert started.wait(timeout=3.0)

    # Duplicate submission with identical (kind, fingerprint) while running -> reused_existing=True
    env2 = runner.submit_async(
        kind="cluster",
        label="测试聚类任务",
        initial_stage="启动中",
        estimated_seconds=10,
        runner=_slow_worker,
        meta={"months": 3},
        fingerprint=fp,
    )
    assert env2["job_id"] == env1["job_id"]
    assert env2["reused_existing"] is True

    gate.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        cur = runner.get_job(env1["job_id"])
        if cur and cur["status"] == "completed":
            break
        time.sleep(0.05)

    assert executions == 1
    assert archive.storage.exists(f"feed/jobs/{env1['job_id']}.json")

    # Brand-new TaskRunner instance (simulating process restart) recovers the job with zero 404
    restarted_runner = TaskRunner(storage=archive.storage, max_workers=2, max_persisted_jobs=5)
    recovered = restarted_runner.get_job(env1["job_id"])
    assert recovered is not None
    assert recovered["status"] == "completed"
    assert recovered["result"]["ok"] is True

    listed = restarted_runner.list_jobs(limit=10)
    assert any(item["job_id"] == env1["job_id"] for item in listed["items"])

    # Pruning cap (max_persisted_jobs=5): create 7 more sync envelopes -> at most 5 remain
    for i in range(7):
        restarted_runner.record_sync_envelope(
            kind="daily",
            label=f"sync-{i}",
            fingerprint=f"fp-{i}",
            status="completed",
            result={"i": i},
        )
    persisted_files = [e["name"] for e in archive.storage.list_dir("feed/jobs") if str(e.get("name", "")).endswith(".json")]
    assert len(persisted_files) <= 5

    runner.shutdown(wait=True)
    restarted_runner.shutdown(wait=True)


def test_anti_degraded_cache_poisoning_for_analysis_and_drilldown(tmp_path: Path) -> None:
    """When has_gemini_key=True and LLM fails -> degraded_fallback=True and permanent cache is NOT written."""
    clear_analysis_mem_cache()
    cfg = _make_settings(tmp_path)
    archive = ArchiveEngine(cfg)
    failing_llm = _VectorStubLLM(has_gemini_key=True, fail_json=True)

    today_str = date.today().isoformat()
    ing = archive.ingest_event(
        {
            "title": "Orange Business 发布新一代主权云平台",
            "title_original": "Orange Business unveils sovereign cloud platform",
            "published_at": f"{today_str}T10:00:00Z",
            "published_date": today_str,
            "primary_bu": "OB",
            "related_bus": ["OB", "GROUP"],
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["Orange Business 面向欧洲企业推出全新主权云架构。"],
            "evidence_quote": "Orange Business unveils sovereign cloud platform.",
            "entities": {"vendors_partners": ["AWS"], "executives": ["Aliette Mousnier-Lompré"]},
            "language": "en",
            "source_name": "Orange Newsroom",
            "original_url": "https://newsroom.orange.com/sovereign-cloud-2026",
        },
        failing_llm.embed_text("Orange Business sovereign cloud"),
        raw_content="Orange Business announced a sovereign cloud platform for European enterprise clients.",
    )
    archive.rebuild_active_feed()
    event_id = ing["event"]["event_id"]

    # 1) event_analysis anti-poisoning
    analysis = build_event_analysis(archive, failing_llm, cfg, event_id, section="all", force_refresh=True)
    assert analysis is not None
    assert analysis.get("degraded_fallback") is True
    assert not archive.storage.exists(f"analytics/event_analysis/{event_id}.json")

    # 2) source_drilldown anti-poisoning
    dd_engine = SourceDrilldownEngine(cfg, archive=archive, llm=failing_llm)
    report = dd_engine.run_drilldown(event_id, enable_web_trace=False, force_refresh=True)
    assert report["degraded_fallback"] is True
    assert report["cache_persisted"] is False
    assert report["json_path"] is None
    assert dd_engine.list_drilldowns(event_id=event_id) == []
    assert not archive.storage.exists("analytics/drilldowns/index.json")



# ===========================================================================
# Phase 3: EventContextLoader Budget Alignment & Dimension Reclassify Gate
# ===========================================================================


def test_budget_estimator_uses_event_context_loader_for_cluster_resynthesize_and_reclassify(
    isolated_settings: Settings,
) -> None:
    """Verify BudgetManager uses EventContextLoader for cluster/resynthesize and accurately estimates/gates dimension_reclassify."""
    from backend.services.budget_manager import BudgetManager

    class _BudgetTestLLM(DeterministicStubLLM):
        has_gemini_key = True

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return {"decisions": []}

    app = create_app(settings=isolated_settings, llm_client=_BudgetTestLLM())
    archive: ArchiveEngine = app.state.archive
    bm: BudgetManager = app.state.budget_manager
    client = TestClient(app)

    today_str = date.today().isoformat()
    # Seed 4 single-source events + 2 multi-source events (total = 6 events, 2 multi-source)
    for i in range(4):
        archive.ingest_event(
            {
                "title": f"Orange Single Source Update #{i}",
                "published_at": f"{today_str}T0{i + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "FRANCE",
                "dimensions": ["SERVICE_POLICY"],
                "importance": 3,
                "summary_points": [f"Single source update {i}"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/budget-single-{i}",
            },
            _unit_vec(i + 1),
        )
    for i in range(2):
        archive.ingest_event(
            {
                "title": f"Orange Multi Source Announcement #{i}",
                "published_at": f"{today_str}T1{i + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "OB",
                "dimensions": ["ECOSYSTEM_VENDOR"],
                "importance": 5,
                "summary_points": [f"Multi source update {i}"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/budget-multi-{i}-a",
                "sources": [
                    {
                        "source_id": f"s{i}_1",
                        "source_name": "newsroom.orange.com",
                        "source_channel": "OFFICIAL",
                        "original_url": f"https://newsroom.orange.com/budget-multi-{i}-a",
                        "published_at": f"{today_str}T1{i + 1}:00:00Z",
                        "role": "PRIMARY",
                    },
                    {
                        "source_id": f"s{i}_2",
                        "source_name": "reuters.com",
                        "source_channel": "MAINSTREAM_MEDIA",
                        "original_url": f"https://www.reuters.com/budget-multi-{i}-b",
                        "published_at": f"{today_str}T1{i + 1}:30:00Z",
                        "role": "CORROBORATING",
                    },
                ],
            },
            _unit_vec(10 + i),
        )
    archive.rebuild_active_feed()

    # 1. Verify EventContextLoader real counts flow into cluster & resynthesize estimators
    loader = EventContextLoader(archive)
    assert loader.count_recent_events(months=3) == 6
    assert loader.count_recent_events(months=3, only_multi_source=True) == 2

    est_cluster = bm.estimate_task("cluster", {"months": 3, "use_llm_insights": True, "dimension_lens_alpha": 0.15})
    assert any("约 6 条事件" in s["step"] for s in est_cluster["breakdown"])
    assert any("维度引导透镜" in s["step"] for s in est_cluster["breakdown"])

    est_resynth = bm.estimate_task("resynthesize", {"months": 3})
    assert any("预计 2 条多源事件" in s["step"] for s in est_resynth["breakdown"])
    assert est_resynth["breakdown"][0]["calls"] == 2

    # 2. Verify dimension_reclassify cost estimate (Stage 1 embedding + Stage 2 fast-model batches)
    est_retag = bm.estimate_task(
        "dimension_reclassify",
        {"months": 3, "dimension_codes": ["ECOSYSTEM_VENDOR"], "candidate_count": 30, "batch_size": 15},
    )
    assert est_retag["task_type"] == "dimension_reclassify"
    assert est_retag["breakdown"][0]["purpose"] == "embedding"
    assert est_retag["breakdown"][0]["calls"] == 1
    assert est_retag["breakdown"][1]["purpose"] == "dimension_reclassify"
    assert est_retag["breakdown"][1]["calls"] == 2
    assert est_retag["estimated_eur"] > 0

    # 3. Verify 409 budget confirmation gate triggers on POST /api/dimensions/reclassify when upper bound > threshold
    bm.save_policy(
        {
            "confirm_threshold_eur": 0.01,
            "pricing_usd_per_1m": {
                isolated_settings.gemini_model_fast: {"input": 200.0, "output": 1000.0, "cached_input": 50.0}
            },
        }
    )
    gate_resp = client.post(
        "/api/dimensions/reclassify",
        json={"months": 3, "dimension_codes": ["ECOSYSTEM_VENDOR"], "dry_run": True},
    )
    assert gate_resp.status_code == 409
    detail = gate_resp.json()["detail"]
    assert detail["code"] == "BUDGET_CONFIRMATION_REQUIRED"
    token = detail["estimate"]["confirm_token"]

    confirmed_resp = client.post(
        "/api/dimensions/reclassify",
        json={
            "months": 3,
            "dimension_codes": ["ECOSYSTEM_VENDOR"],
            "dry_run": True,
            "budget_confirmed": True,
            "budget_confirm_token": token,
        },
    )
    assert confirmed_resp.status_code == 200
    assert confirmed_resp.json()["status"] == "ok"


def test_cloud_job_daily_and_monthly_cluster_no_outer_lock_and_records_sync_envelope(
    isolated_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify cloud_job daily/monthly-cluster do not hold outer long locks during execution and persist TaskRunner envelopes."""
    from contextlib import contextmanager
    from backend.cloud_job import run_job_task
    from backend.collector import IntelCollector
    from backend.retrieval_cluster import RetrievalClusterEngine
    from backend.storage.local import LocalStorageBackend

    active_locks: list[tuple[str, str, int]] = []
    recorded_locks: list[tuple[str, str, int]] = []
    locks_held_during_pipeline: list[tuple[str, list[tuple[str, str, int]]]] = []
    orig_write_lock = LocalStorageBackend.write_lock

    @contextmanager
    def _spy_write_lock(self: Any, owner: str = "default", **kwargs: Any):
        domain = str(kwargs.get("domain", "feed_archive"))
        ttl = int(kwargs.get("ttl_seconds", 60))
        entry = (owner, domain, ttl)
        recorded_locks.append(entry)
        active_locks.append(entry)
        try:
            with orig_write_lock(self, owner=owner, **kwargs) as tok:
                yield tok
        finally:
            active_locks.remove(entry)

    monkeypatch.setattr(LocalStorageBackend, "write_lock", _spy_write_lock)

    orig_run_daily = IntelCollector.run_daily

    def _spy_run_daily(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        locks_held_during_pipeline.append(("daily", list(active_locks)))
        return orig_run_daily(self, *args, **kwargs)

    orig_run_clustering = RetrievalClusterEngine.run_clustering

    def _spy_run_clustering(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        locks_held_during_pipeline.append(("monthly-cluster", list(active_locks)))
        return orig_run_clustering(self, *args, **kwargs)

    monkeypatch.setattr(IntelCollector, "run_daily", _spy_run_daily)
    monkeypatch.setattr(RetrievalClusterEngine, "run_clustering", _spy_run_clustering)

    daily_res = run_job_task(
        "daily",
        bu="FRANCE",
        skip_rss=True,
        skip_search=True,
        settings=isolated_settings,
        llm_client=DeterministicStubLLM(),
    )
    assert daily_res["status"] == "ok"
    assert daily_res.get("job_id")

    cluster_res = run_job_task(
        "monthly-cluster",
        months=3,
        settings=isolated_settings,
        llm_client=DeterministicStubLLM(),
    )
    assert cluster_res["status"] == "ok"
    assert cluster_res.get("job_id")

    # Neither daily nor monthly-cluster may hold any outer write_lock when entering the pipeline
    assert locks_held_during_pipeline == [("daily", []), ("monthly-cluster", [])]
    assert all(ttl < 900 for _, _, ttl in recorded_locks), f"Unexpected long lock: {recorded_locks}"
    assert all(not owner.startswith(("cloud_job.daily", "cloud_job.monthly_cluster")) for owner, _, _ in recorded_locks)

    # Both completed jobs persisted envelopes via TaskRunner
    archive = ArchiveEngine(isolated_settings)
    runner = TaskRunner(archive.storage)
    daily_env = runner.get_job(str(daily_res["job_id"]))
    cluster_env = runner.get_job(str(cluster_res["job_id"]))
    assert daily_env is not None and daily_env["status"] == "completed" and daily_env["kind"] == "daily"
    assert cluster_env is not None and cluster_env["status"] == "completed" and cluster_env["kind"] == "monthly_cluster"

    # Exception path also persists a failed sync envelope without swallowing the exception
    def _boom(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated daily failure")

    monkeypatch.setattr(IntelCollector, "run_daily", _boom)
    with pytest.raises(RuntimeError, match="simulated daily failure"):
        run_job_task(
            "daily",
            bu="FRANCE",
            skip_rss=True,
            skip_search=True,
            settings=isolated_settings,
            llm_client=DeterministicStubLLM(),
        )
    recent_jobs = runner.list_jobs(limit=10)["items"]
    assert any(j["kind"] == "daily" and j["status"] == "failed" and "simulated daily failure" in str(j.get("error") or "") for j in recent_jobs)


def test_local_config_single_path_and_hybrid_recall_default_recent_months(isolated_settings: Settings) -> None:
    """Verify local mode never duplicates config under data/config/ and HybridArchiveRecall defaults to recent 12 months."""
    from backend.archive.hybrid_recall import HybridArchiveRecall
    from backend.config_utils import load_dimensions, load_watchlist, save_dimensions, save_watchlist

    archive = ArchiveEngine(isolated_settings)
    assert not (isolated_settings.data_dir / "config" / "dimensions.json").exists()
    assert not (isolated_settings.data_dir / "config" / "watchlist.json").exists()

    dims = load_dimensions(isolated_settings, storage=archive.storage)
    dims.append({"code": "LOCAL_ONLY_CHECK", "label": "本地单轨校验", "keywords": ["local"], "is_custom": True})
    save_dimensions(isolated_settings, dims, storage=archive.storage)
    save_watchlist(isolated_settings, [{"id": "wl_local_check", "title": "本地热点"}], storage=archive.storage)

    assert not (isolated_settings.data_dir / "config" / "dimensions.json").exists()
    assert not (isolated_settings.data_dir / "config" / "watchlist.json").exists()
    assert any(d["code"] == "LOCAL_ONLY_CHECK" for d in load_dimensions(isolated_settings))
    assert any(w["id"] == "wl_local_check" for w in load_watchlist(isolated_settings))

    # HybridArchiveRecall: 15 archive months -> unbounded query prunes to newest 12; explicit earlier date_from includes older months
    months_15 = [f"2025-{m:02d}" for m in range(1, 13)] + ["2026-01", "2026-02", "2026-03"]
    for idx, ym in enumerate(months_15):
        archive.storage.write_jsonl(
            f"archive/{ym[:4]}/{ym}/events.jsonl",
            [
                {
                    "event_id": f"evt_{ym}",
                    "title": f"Orange Update {ym}",
                    "published_at": f"{ym}-15T08:00:00Z",
                    "published_date": f"{ym}-15",
                    "archive_month": ym,
                    "primary_bu": "GROUP",
                    "dimensions": ["TECH_NETWORK"],
                    "importance": 3,
                    "source_channel": "OFFICIAL",
                    "source_name": "newsroom.orange.com",
                    "original_url": f"https://newsroom.orange.com/m-{idx}",
                }
            ],
        )

    recall = HybridArchiveRecall(archive, DeterministicStubLLM())
    unbounded = recall.query(limit=50)
    assert len(unbounded["pruned_months"]) == 12
    assert "2025-01" not in unbounded["pruned_months"]
    assert "2026-03" in unbounded["pruned_months"]

    explicit_old = recall.query(date_from="2025-01-01", date_to="2025-02-28", limit=50)
    assert explicit_old["pruned_months"] == ["2025-02", "2025-01"]
    assert explicit_old["total"] == 2

