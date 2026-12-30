"""Three-axis taxonomy SSOT, zero-refetch dimension backfilling, and smooth incremental re-clustering tests."""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.archive_engine import ArchiveEngine
from backend.collector.quality_gate import filter_candidates_by_semantic_cosine
from backend.config_utils import (
    Settings,
    load_dimensions,
    load_taxonomy,
    normalize_terminology,
    save_dimensions,
)
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult
from backend.retrieval_cluster import RetrievalClusterEngine
from backend.services.event_analysis import build_event_analysis, clear_analysis_mem_cache
from tests.conftest import (
    DeterministicStubLLM,
    VectorStubLLM,
    _unit_vec,
    _VectorStubLLM,
    make_isolated_settings as _make_settings,
)


def test_terminology_normalization_strict() -> None:
    text = "MasOrange, MASORANGE, OBS and Orange MEA signed a deal; we OBSERVE strong growth."
    out = normalize_terminology(text)
    assert "Orange España" in out
    assert "MasOrange" not in out
    assert "MASORANGE" not in out
    assert "Orange Business" in out
    assert "OMEA" in out
    assert "OBSERVE" in out  # Must not corrupt substring


def test_duckdb_hybrid_query_and_clustering_paths(isolated_settings: Settings) -> None:
    llm = DeterministicStubLLM()
    archive = ArchiveEngine(isolated_settings)
    engine = RetrievalClusterEngine(isolated_settings, archive=archive, llm_client=llm)

    # Seed 4 events across 2 months (<8 -> triggers small-sample PCA+KMeans fallback)
    samples = [
        ("2026-12-03", "OB", ["STRATEGY_TECH"], "OFFICIAL", "Orange Business 主权云 Bleu 落地", "Aliette Mousnier-Lompré", "Mistral AI"),
        ("2026-12-02", "OB", ["ECOSYSTEM_VENDOR"], "VENDOR", "Orange Business 与 Mistral AI 推出 Live Intelligence", "Aliette Mousnier-Lompré", "Mistral AI"),
        ("2026-11-28", "OMEA", ["STRATEGY_TECH"], "OFFICIAL", "OMEA 低轨卫星回传扩展至西非", "Yasser Shaker", "Telesat"),
        ("2026-11-25", "FRANCE", ["SERVICE_POLICY"], "PARTNER", "Orange France 铜缆退网与 2G 关停 ARCEP 时间表", "Jérôme Hénique", "ARCEP"),
    ]
    for idx, (dt_str, bu, dims, chan, title, exec_name, vendor) in enumerate(samples):
        ev = {
            "title": title,
            "published_at": f"{dt_str}T08:00:00Z",
            "published_date": dt_str,
            "primary_bu": bu,
            "dimensions": dims,
            "importance": 4,
            "summary_points": [title],
            "source_channel": chan,
            "source_name": "Orange Newsroom",
            "original_url": f"https://newsroom.orange.com/article-{idx}",
            "entities": {"executives": [exec_name], "vendors_partners": [vendor]},
        }
        archive.ingest_event(ev, llm.embed_text(title), raw_content=title, skip_semantic_dedup=True)

    # Test DuckDB SQL filtering + semantic re-ranking
    q_res = engine.query_archive(bu="OB", dimension="STRATEGY_TECH", semantic_query="sovereign cloud Bleu")
    assert q_res["total"] == 1
    assert "read_json_auto" in q_res["executed_sql"]
    assert q_res["semantic_reranked"] is True
    assert q_res["events"][0]["primary_bu"] == "OB"
    assert "semantic_score" in q_res["events"][0]

    # Test small-sample clustering fallback (N = 4 < 8)
    small_cluster = engine.run_clustering(months=3, use_llm_insights=False, reference_date=date(2026, 12, 4))
    assert small_cluster["total_events"] == 4
    assert small_cluster["algorithm"] == "pca_kmeans_fallback"
    assert small_cluster["cluster_count"] >= 2
    assert (isolated_settings.analytics_dir / "clusters_latest.json").exists()
    assert (isolated_settings.reports_dir / "2026-12_evolution_report.md").exists()

    # Add 6 more distinct events (total N = 10 >= 8 -> triggers UMAP + HDBSCAN path)
    extra_topics = [
        ("2026-12-01", "EUROPE", ["INDUSTRY_POLICY"], "Orange España 全资整合协同目标更新"),
        ("2026-11-30", "EUROPE", ["STRATEGY_TECH"], "Orange Polska 5G SA 核心网招标"),
        ("2026-11-29", "GROUP", ["LEADERSHIP"], "Christel Heydemann 阐述 Trust the Future CapEx 指引"),
        ("2026-11-27", "OMEA", ["SERVICE_POLICY"], "Orange Money 与 Max it 超级应用在摩洛哥扩容"),
        ("2026-11-26", "GROUP", ["ECOSYSTEM_VENDOR"], "TOTEM 铁塔公司欧洲站址共享协议"),
        ("2026-11-24", "FRANCE", ["INDUSTRY_POLICY"], "ARCEP 发布法国 FTTH 与 Sosh 市场份额报告"),
    ]
    for idx, (dt_str, bu, dims, title) in enumerate(extra_topics, start=10):
        ev = {
            "title": title,
            "published_at": f"{dt_str}T09:00:00Z",
            "published_date": dt_str,
            "primary_bu": bu,
            "dimensions": dims,
            "importance": 4,
            "summary_points": [title],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "TelecomTV",
            "original_url": f"https://telecomtv.com/orange-{idx}",
        }
        archive.ingest_event(ev, llm.embed_text(title), raw_content=title, skip_semantic_dedup=True)

    full_cluster = engine.run_clustering(months=3, use_llm_insights=False, reference_date=date(2026, 12, 4))
    assert full_cluster["total_events"] == 10
    assert full_cluster["algorithm"] in ("umap_hdbscan", "umap_kmeans_fallback")
    assert len(full_cluster["points"]) == 10
    assert full_cluster["cluster_count"] >= 1


def test_dynamic_three_axis_taxonomy_ssot_without_python_edits(tmp_path: Path) -> None:
    """Adding a virtual channel & custom dimension solely in JSON drives gate, daily queries, tagging, filter & API."""
    from backend.app import create_app

    cfg = _make_settings(tmp_path)

    # 1) Inject virtual channel ANALYST_REPORT purely in config/orange_taxonomy.json
    tax = load_taxonomy(cfg)
    tax.setdefault("source_channels", {})["ANALYST_REPORT"] = {
        "label": "权威研报",
        "tier": 1.0,
        "badge_token": "chan-analyst",
        "match_priority": 0.8,
        "match_domains": ["gartner-test.example"],
        "url_patterns": ["/analyst-brief/"],
        "match_name_keywords": ["gartner"],
        "allow_high_dup_merge": True,
        "bypass_source_cap": True,
        "is_private": False,
        "is_default": False,
    }
    (cfg.config_dir / "orange_taxonomy.json").write_text(
        json.dumps(tax, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2) Inject custom dimension QUANTUM_SECURITY purely in config/dimensions.json (and test dynamic default fallback)
    dims = load_dimensions(cfg)
    for d in dims:
        d["is_default_fallback"] = False
    dims.append(
        {
            "code": "QUANTUM_SECURITY",
            "label": "后量子安全",
            "description": "电信级后量子加密 (PQC) 与 QKD 量子密钥分发",
            "keywords": ["post-quantum", "QKD", "quantum-safe", "后量子"],
            "is_custom": True,
            "is_default_fallback": True,
            "daily_search_enabled": True,
            "daily_query_templates": ["Orange post-quantum cryptography telecom QKD"],
            "badge_token": "dim-quantum",
        }
    )
    save_dimensions(cfg, dims)

    reg = TaxonomyRegistry.from_settings(cfg)

    # Channel rule inference & policies driven purely by JSON
    assert reg.infer_source_channel("https://gartner-test.example/report/2026-pqc", "Gartner Research") == "ANALYST_REPORT"
    assert reg.channel_allows_high_dup_merge("ANALYST_REPORT") is True
    assert reg.channel_bypasses_source_cap("ANALYST_REPORT") is True
    assert reg.is_corroborating_priority_channel("ANALYST_REPORT") is True

    # Dynamic default fallback dimension (zero hardcoded "STRATEGY_TECH")
    assert reg.default_dimension_code == "QUANTUM_SECURITY"
    assert reg.normalize_dimensions([]) == ["QUANTUM_SECURITY"]

    # Daily search query auto-injection for daily_search_enabled dimensions
    dim_queries = reg.build_dimension_daily_queries()
    assert any(q["dimension_code"] == "QUANTUM_SECURITY" and "post-quantum" in q["q"] for q in dim_queries)

    # Max-Pooling cosine gate: candidate matches QUANTUM_SECURITY dimension anchor even if orthogonal to BU anchor
    llm = _VectorStubLLM()
    bu_anchor = "Orange France FTTH 5G fiber deployment"
    dim_anchors = [anchor_text for _, anchor_text in reg.build_dimension_semantic_anchors()]
    candidates = [
        SearchResult(
            title="Orange tests post-quantum QKD backbone encryption",
            url="https://gartner-test.example/report/qkd-1",
            snippet="Post-quantum cryptography and QKD trials across Orange optical links.",
            source_name="Gartner Research",
            provider="stub",
        ),
        SearchResult(
            title="Best summer cooking recipe for pasta",
            url="https://random-blog.example/recipe",
            snippet="Completely unrelated cooking recipe.",
            source_name="Cooking Blog",
            provider="stub",
        ),
    ]
    stats: dict[str, Any] = {}
    kept = filter_candidates_by_semantic_cosine(
        candidates,
        anchor_text=bu_anchor,
        extra_anchor_texts=dim_anchors,
        existing_active_mat=None,
        llm_client=llm,
        registry=reg,
        dedup_similarity_threshold=0.88,
        cosine_threshold=0.52,
        ref_date=date.today(),
        stats_bucket=stats,
    )
    kept_urls = [c.url for c in kept]
    assert "https://gartner-test.example/report/qkd-1" in kept_urls
    assert "https://random-blog.example/recipe" not in kept_urls

    # Ingest, tag, filter by virtual channel + custom dimension, and verify API /api/taxonomy/meta & /api/dashboard
    app = create_app(settings=cfg, llm_client=llm)
    archive: ArchiveEngine = app.state.archive
    pub_day = date.today().isoformat()
    archive.ingest_event(
        {
            "title": "Orange 启动后量子加密 QKD 试点",
            "title_original": "Orange launches post-quantum QKD pilot",
            "published_at": f"{pub_day}T09:00:00Z",
            "published_date": pub_day,
            "primary_bu": "GROUP",
            "related_bus": ["GROUP"],
            "dimensions": [],  # must fall back dynamically to QUANTUM_SECURITY
            "importance": 4,
            "summary_points": ["Orange 联合研究机构部署后量子 QKD 加密试点。"],
            "evidence_quote": "Orange launches post-quantum QKD pilot.",
            "language": "en",
            "source_name": "Gartner Research",
            "original_url": "https://gartner-test.example/report/qkd-1",
        },
        llm.embed_text("Orange post-quantum QKD"),
    )
    archive.rebuild_active_feed()

    client = TestClient(app)
    meta_resp = client.get("/api/taxonomy/meta")
    assert meta_resp.status_code == 200
    meta = meta_resp.json()
    assert any(c["code"] == "ANALYST_REPORT" and c["badge_token"] == "chan-analyst" for c in meta["source_channels"])
    assert any(d["code"] == "QUANTUM_SECURITY" and d["is_default_fallback"] is True for d in meta["dimensions"])

    dash_resp = client.get("/api/dashboard")
    assert dash_resp.status_code == 200
    dash = dash_resp.json()
    assert "taxonomy_meta" in dash
    assert any(c["code"] == "ANALYST_REPORT" for c in dash["taxonomy_meta"]["source_channels"])

    q_resp = client.post(
        "/api/archive/query",
        json={"dimension": "QUANTUM_SECURITY", "source_channel": "ANALYST_REPORT"},
    )
    assert q_resp.status_code == 200
    q_data = q_resp.json()
    assert q_data["total"] == 1
    assert q_data["events"][0]["source_channel"] == "ANALYST_REPORT"
    assert q_data["events"][0]["dimensions"] == ["QUANTUM_SECURITY"]



# ===========================================================================
# Phase 3: Zero-Refetch Dimension Backfilling & Smooth Incremental Clustering
# ===========================================================================


def test_dimension_reclassify_zero_refetch_two_stage_and_lossless_writeback(
    isolated_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 2-stage zero-refetch reclassify: 0 HTTP fetches, 0 LLM calls on non-candidates, lossless batch write & analysis fingerprint refresh."""
    import hashlib
    import httpx
    from backend.archive.dimension_retagger import DimensionRetagger

    class _RetagSpyLLM:
        has_gemini_key = True
        search_provider_name = "stub"

        def __init__(self) -> None:
            self.retag_calls: list[dict[str, Any]] = []
            self.analysis_calls: list[str] = []

        def embed_text(self, text: str) -> np.ndarray:
            low = text.lower()
            v = np.zeros(16, dtype=np.float32)
            if any(k in low for k in ("quantum", "qkd", "post-quantum", "量子")):
                v[0] = 1.0
            elif any(k in low for k in ("fiber", "ftth", "copper", "5g")):
                v[5] = 1.0
            else:
                v[10] = 1.0
            return (v / np.linalg.norm(v)).astype(np.float32)

        def embed_texts(self, texts: list[str]) -> np.ndarray:
            return np.vstack([self.embed_text(t) for t in texts]).astype(np.float32)

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            purpose = str(kwargs.get("purpose") or "")
            if purpose == "dimension_reclassify":
                assert kwargs.get("deep") is False, "Stage 2 review must use fast model (deep=False)"
                self.retag_calls.append({"prompt": prompt, "kwargs": kwargs})
                marker = "candidate_events:\n"
                raw_json = prompt.split(marker, 1)[1]
                items = json.loads(raw_json)
                decisions = []
                for it in items:
                    dims = list(it.get("existing_dimensions") or [])
                    if "QUANTUM_SECURITY" not in dims:
                        dims.append("QUANTUM_SECURITY")
                    decisions.append({"event_id": it["event_id"], "dimensions": dims, "reason": "Stage 2 confirmed"})
                return {"decisions": decisions}
            if purpose == "analysis_news":
                self.analysis_calls.append(purpose)
                return {
                    "news": {
                        "source_quote": "Orange Business deploys QKD encryption links.",
                        "lead_summary": "基于真实证据链生成的摘要。",
                        "bullets": [
                            {"phrase": "量子骨干部署", "detail": "Orange Business 正在欧洲数据中心部署 QKD 量子加密链路。"}
                        ],
                    },
                    "strategic_outlook": {
                        "strategic_significance": "强化主权云与后量子通信安全能力。",
                        "future_impact": "推动欧洲企业客户加速迁移至后量子安全架构。",
                        "significance_phrases": [],
                        "impact_phrases": [],
                    },
                }
            if purpose == "analysis_detail":
                self.analysis_calls.append(purpose)
                return {
                    "detail": {
                        "mode_reason": "单信源结构化要点对照。",
                        "consensus_points": [],
                        "source_differences": [],
                        "discrepancies": [],
                    }
                }
            return {}

        def generate_text(self, prompt: str, **kwargs: Any) -> str:
            return "stub"

    # Hard block any outbound HTTP request to prove 0 external web refetches
    def _forbid_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Dimension reclassify must perform ZERO external HTTP fetches")

    monkeypatch.setattr(httpx.Client, "get", _forbid_http)
    monkeypatch.setattr(httpx.Client, "stream", _forbid_http)

    llm = _RetagSpyLLM()
    archive = ArchiveEngine(isolated_settings)
    today_str = date.today().isoformat()
    ym = today_str[:7]

    # Seed 2 quantum-relevant events (1 vector-matched, 1 lexical-matched) and 1 unrelated fiber event
    q_vec = llm.embed_text("quantum qkd post-quantum")
    f_vec = llm.embed_text("fiber ftth copper")

    ev_q_vec = archive.ingest_event(
        {
            "title": "Orange Business Rolls Out Post-Quantum QKD Backbone",
            "published_at": f"{today_str}T09:00:00Z",
            "published_date": today_str,
            "primary_bu": "OB",
            "dimensions": ["ECOSYSTEM_VENDOR"],
            "importance": 5,
            "summary_points": ["Orange Business deploys QKD encryption links across European data centers."],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/qkd-backbone-2026/",
            "snapshot_text": "Full authentic snapshot text for QKD backbone.",
        },
        q_vec,
    )["event_id"]

    ev_q_lex = archive.ingest_event(
        {
            "title": "Orange Labs Publishes Post-Quantum Migration Roadmap",
            "published_at": f"{today_str}T10:00:00Z",
            "published_date": today_str,
            "primary_bu": "GROUP",
            "dimensions": ["INDUSTRY_POLICY"],
            "importance": 4,
            "summary_points": ["Covers post-quantum cryptography standardization milestones."],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/pqc-roadmap-2026/",
            "snapshot_text": "Full authentic snapshot text for PQC roadmap.",
        },
        _unit_vec(12),  # orthogonal vector, caught purely by Stage 1 lexical keyword match
    )["event_id"]

    ev_unrelated = archive.ingest_event(
        {
            "title": "Orange France Expands FTTH Fiber Footprint in Brittany",
            "published_at": f"{today_str}T11:00:00Z",
            "published_date": today_str,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["Fiber deployment reached new municipalities in Brittany."],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/ftth-brittany-2026/",
            "snapshot_text": "Full authentic snapshot text for FTTH Brittany.",
        },
        f_vec,
    )["event_id"]
    archive.rebuild_active_feed()

    # Pre-warm event_analysis cache for both ev_q_vec and ev_unrelated BEFORE reclassify
    clear_analysis_mem_cache()
    pre_q = build_event_analysis(archive, llm, isolated_settings, ev_q_vec, section="news")
    pre_u = build_event_analysis(archive, llm, isolated_settings, ev_unrelated, section="news")
    assert pre_q is not None and pre_q["analysis"]["from_cache"] is False
    assert pre_u is not None and pre_u["analysis"]["from_cache"] is False
    pre_analysis_calls = len(llm.analysis_calls)

    # Register new custom dimension QUANTUM_SECURITY in config/dimensions.json
    dims = load_dimensions(isolated_settings)
    dims.append(
        {
            "code": "QUANTUM_SECURITY",
            "label": "量子安全与后量子加密",
            "description": "Quantum Key Distribution (QKD) and Post-Quantum Cryptography (PQC).",
            "keywords": ["quantum", "qkd", "post-quantum"],
            "is_custom": True,
        }
    )
    save_dimensions(isolated_settings, dims)

    # Record parquet SHA256 and spy on storage writes
    parquet_path = isolated_settings.base_dir / "data" / "archive" / ym[:4] / ym / "embeddings.parquet"
    parquet_sha_before = hashlib.sha256(parquet_path.read_bytes()).hexdigest()

    orig_write_jsonl = archive.storage.write_jsonl
    orig_write_parquet = archive.storage.write_parquet
    jsonl_writes: list[str] = []
    parquet_writes: list[str] = []

    def _spy_jsonl(rel: str, rows: list[dict[str, Any]]) -> None:
        jsonl_writes.append(rel)
        orig_write_jsonl(rel, rows)

    def _spy_parquet(rel: str, table: Any) -> None:
        parquet_writes.append(rel)
        orig_write_parquet(rel, table)

    monkeypatch.setattr(archive.storage, "write_jsonl", _spy_jsonl)
    monkeypatch.setattr(archive.storage, "write_parquet", _spy_parquet)

    retagger = DimensionRetagger(archive=archive, llm_client=llm, settings=isolated_settings)
    res = retagger.reclassify(months=3, dimension_codes=["QUANTUM_SECURITY"], similarity_threshold=0.56, batch_size=15)

    assert res["status"] == "ok"
    assert res["total_events_scanned"] == 3
    assert res["stage1_candidate_count"] == 2
    assert res["skipped_non_candidate_count"] == 1
    assert res["llm_batches"] == 1
    assert res["updated_count"] == 2
    assert set(res["updated_event_ids"]) == {ev_q_vec, ev_q_lex}

    # Non-candidate event was NEVER sent to LLM
    assert len(llm.retag_calls) == 1
    assert ev_unrelated not in llm.retag_calls[0]["prompt"]
    assert ev_q_vec in llm.retag_calls[0]["prompt"]
    assert ev_q_lex in llm.retag_calls[0]["prompt"]
    # Snapshot body must NOT be passed into Stage 2 prompt
    assert "Full authentic snapshot text" not in llm.retag_calls[0]["prompt"]

    # Single atomic write per affected monthly JSONL, ZERO writes to embeddings.parquet
    assert len(jsonl_writes) == 1
    assert len(parquet_writes) == 0
    assert hashlib.sha256(parquet_path.read_bytes()).hexdigest() == parquet_sha_before

    # Verify lossless preservation in monthly events.jsonl AND active_30d.json
    month_by_id = {e["event_id"]: e for e in archive.read_month_events(ym)}
    assert "QUANTUM_SECURITY" in month_by_id[ev_q_vec]["dimensions"]
    assert "ECOSYSTEM_VENDOR" in month_by_id[ev_q_vec]["dimensions"]
    assert month_by_id[ev_q_vec]["original_url"] == "https://newsroom.orange.com/qkd-backbone-2026/"
    assert len(month_by_id[ev_q_vec]["sources"]) == 1
    assert month_by_id[ev_q_vec]["sources"][0]["original_url"] == "https://newsroom.orange.com/qkd-backbone-2026/"
    assert "QUANTUM_SECURITY" not in month_by_id[ev_unrelated]["dimensions"]

    active_feed, _ = archive.load_active_feed(include_embeddings=False)
    active_by_id = {e["event_id"]: e for e in active_feed["events"]}
    assert "QUANTUM_SECURITY" in active_by_id[ev_q_vec]["dimensions"]
    assert "QUANTUM_SECURITY" in active_by_id[ev_q_lex]["dimensions"]
    assert "QUANTUM_SECURITY" not in active_by_id[ev_unrelated]["dimensions"]

    # Verify event_analysis cache fingerprint linkage: untouched event hits cache (0 LLM calls), re-tagged event refreshes
    post_u = build_event_analysis(archive, llm, isolated_settings, ev_unrelated, section="news")
    assert post_u is not None and post_u["analysis"]["from_cache"] is True
    assert len(llm.analysis_calls) == pre_analysis_calls

    post_q = build_event_analysis(archive, llm, isolated_settings, ev_q_vec, section="news")
    assert post_q is not None and post_q["analysis"]["from_cache"] is False
    assert len(llm.analysis_calls) == pre_analysis_calls + 1


def test_dimension_reclassify_sync_and_async_task_runner_idempotency(isolated_settings: Settings) -> None:
    """Verify POST /api/dimensions/reclassify (sync + 400 validation) and /async (202 + persistent TaskRunner envelope)."""
    app = create_app(settings=isolated_settings, llm_client=DeterministicStubLLM())
    archive: ArchiveEngine = app.state.archive
    client = TestClient(app)

    today_str = date.today().isoformat()
    archive.ingest_event(
        {
            "title": "Orange Business Sovereign Cloud Bleu Expansion",
            "published_at": f"{today_str}T09:00:00Z",
            "published_date": today_str,
            "primary_bu": "OB",
            "dimensions": ["LEADERSHIP"],
            "importance": 4,
            "summary_points": ["Bleu sovereign cloud rollout across France."],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/bleu-retag-sync/",
        },
        app.state.llm.embed_text("sovereign cloud bleu"),
    )
    archive.rebuild_active_feed()

    # Unknown dimension code rejected with HTTP 400
    bad = client.post("/api/dimensions/reclassify", json={"months": 3, "dimension_codes": ["NON_EXISTENT_DIM"]})
    assert bad.status_code == 400

    # Sync dry_run succeeds with zero mutations
    sync_res = client.post(
        "/api/dimensions/reclassify",
        json={"months": 3, "dimension_codes": ["ECOSYSTEM_VENDOR"], "dry_run": True},
    )
    assert sync_res.status_code == 200
    sdata = sync_res.json()
    assert sdata["status"] == "ok"
    assert sdata["dry_run"] is True
    assert sdata["files_written"] == 0

    # Async TaskRunner endpoint returns 202 and persists envelope in feed/jobs/<job_id>.json
    async_res = client.post(
        "/api/dimensions/reclassify/async",
        json={"months": 3, "dimension_codes": ["ECOSYSTEM_VENDOR"], "dry_run": False},
    )
    assert async_res.status_code == 202
    job_id = async_res.json()["job_id"]
    final_job = None
    for _ in range(60):
        poll = client.get(f"/api/jobs/{job_id}")
        assert poll.status_code == 200
        if poll.json()["status"] in ("completed", "failed"):
            final_job = poll.json()
            break
        time.sleep(0.04)
    assert final_job is not None and final_job["status"] == "completed"
    persisted = archive.storage.read_json(f"feed/jobs/{job_id}.json")
    assert isinstance(persisted, dict) and persisted["status"] == "completed"


def test_incremental_clustering_steady_state_jaccard_cache_and_force_refresh(
    isolated_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify lock-free clustering, analytics_budget short lock, Jaccard >= 0.90 0-LLM reuse, force_refresh, and anti-degrade overwrite."""

    class _ClusterSpyLLM:
        has_gemini_key = True
        search_provider_name = "stub"

        def __init__(self) -> None:
            self.cluster_calls = 0
            self.fail_next = False
            self.lock_held_during_llm: list[bool] = []

        def embed_text(self, text: str) -> np.ndarray:
            return _unit_vec(0)

        def embed_texts(self, texts: list[str]) -> np.ndarray:
            return np.vstack([self.embed_text(t) for t in texts]).astype(np.float32)

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            self.cluster_calls += 1
            if self.fail_next:
                raise RuntimeError("Simulated Gemini 429 quota exceeded")
            return {
                "cluster_name": f"LLM 专题簇 #{self.cluster_calls}",
                "evolution_insight": f"跨板块演进深度洞察 v{self.cluster_calls}。",
                "next_month_kpis": [f"跟踪指标 #{self.cluster_calls}"],
            }

    llm = _ClusterSpyLLM()
    archive = ArchiveEngine(isolated_settings)
    engine = RetrievalClusterEngine(settings=isolated_settings, archive=archive, llm_client=llm)

    today_str = date.today().isoformat()
    # Seed 6 events in 2 tightly separated clusters (3 around axis 0, 3 around axis 5)
    for idx in range(3):
        archive.ingest_event(
            {
                "title": f"Orange Sovereign Cloud Milestone #{idx}",
                "published_at": f"{today_str}T0{idx + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "OB",
                "dimensions": ["ECOSYSTEM_VENDOR"],
                "importance": 4,
                "summary_points": [f"Sovereign cloud milestone {idx}"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/cluster-a-{idx}",
            },
            _unit_vec(idx),
        )
    for idx in range(3):
        archive.ingest_event(
            {
                "title": f"Orange OMEA Solar Tower Rollout #{idx}",
                "published_at": f"{today_str}T1{idx + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "OMEA",
                "dimensions": ["SERVICE_POLICY"],
                "importance": 4,
                "summary_points": [f"OMEA solar energy milestone {idx}"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/cluster-b-{idx}",
            },
            _unit_vec(5 + idx),
        )

    # Spy on storage.write_lock to verify lock domain is strictly analytics_budget & NOT held during LLM calls
    orig_write_lock = archive.storage.write_lock
    lock_events: list[tuple[str, str]] = []
    lock_active = {"held": False}

    import contextlib

    @contextlib.contextmanager
    def _spy_lock(*args: Any, **kwargs: Any):
        domain = str(kwargs.get("domain") or "feed_archive")
        owner = str(kwargs.get("owner") or "")
        lock_events.append((owner, domain))
        lock_active["held"] = True
        try:
            with orig_write_lock(*args, **kwargs):
                yield
        finally:
            lock_active["held"] = False

    orig_gen_json = llm.generate_json

    def _wrapped_gen_json(prompt: str, **kwargs: Any) -> dict[str, Any]:
        llm.lock_held_during_llm.append(lock_active["held"])
        return orig_gen_json(prompt, **kwargs)

    monkeypatch.setattr(archive.storage, "write_lock", _spy_lock)
    monkeypatch.setattr(llm, "generate_json", _wrapped_gen_json)

    # Run 1: generates insights for all clusters, strictly lock-free during LLM, short analytics_budget lock on persist
    res1 = engine.run_clustering(months=3, use_llm_insights=True, force_refresh=False)
    assert res1["cluster_count"] >= 2
    assert res1["reused_cluster_insights_count"] == 0
    assert res1["llm_generated_cluster_insights_count"] == res1["cluster_count"]
    assert llm.cluster_calls == res1["cluster_count"]
    assert all(held is False for held in llm.lock_held_during_llm), "Write lock must NEVER be held during LLM insight generation"
    assert lock_events and all(dom == "analytics_budget" for _, dom in lock_events)
    run1_names = {tuple(sorted(c["event_ids"])): c["cluster_name"] for c in res1["clusters"] if c["cluster_id"] >= 0}

    # Run 2: steady-state clusters (Jaccard == 1.0 >= 0.90) -> 0 LLM calls, 100% reused
    calls_before_run2 = llm.cluster_calls
    res2 = engine.run_clustering(months=3, use_llm_insights=True, force_refresh=False)
    assert llm.cluster_calls == calls_before_run2, "Steady-state clusters must incur ZERO LLM calls"
    assert res2["reused_cluster_insights_count"] == res2["cluster_count"]
    assert res2["llm_generated_cluster_insights_count"] == 0
    run2_names = {tuple(sorted(c["event_ids"])): c["cluster_name"] for c in res2["clusters"] if c["cluster_id"] >= 0}
    assert run2_names == run1_names

    # Run 3: force_refresh=True when LLM fails -> degraded_fallback must NEVER overwrite valid historical insights
    llm.fail_next = True
    res3 = engine.run_clustering(months=3, use_llm_insights=True, force_refresh=True)
    run3_names = {tuple(sorted(c["event_ids"])): c["cluster_name"] for c in res3["clusters"] if c["cluster_id"] >= 0}
    assert run3_names == run1_names
    assert res3["has_degraded_fallback"] is False

    # Run 4: force_refresh=True with healthy LLM -> regenerates fresh insights
    llm.fail_next = False
    calls_before_run4 = llm.cluster_calls
    res4 = engine.run_clustering(months=3, use_llm_insights=True, force_refresh=True)
    assert llm.cluster_calls == calls_before_run4 + res4["cluster_count"]
    assert res4["reused_cluster_insights_count"] == 0
    assert res4["llm_generated_cluster_insights_count"] == res4["cluster_count"]


def test_clustering_dimension_lens_alpha_in_memory_preserves_parquet_sha256(isolated_settings: Settings) -> None:
    """Verify dimension_lens_alpha blends prototypes strictly in memory, updates BU x dim matrix, and leaves embeddings.parquet SHA256 intact."""
    import hashlib

    app = create_app(settings=isolated_settings, llm_client=VectorStubLLM(has_gemini_key=False))
    archive: ArchiveEngine = app.state.archive
    client = TestClient(app)

    # Dynamically add a new custom dimension via API
    dim_res = client.post(
        "/api/dimensions",
        json={
            "code": "QUANTUM_LENS",
            "label": "量子通信透镜测试",
            "description": "Quantum Key Distribution and post-quantum telecom security.",
            "keywords": ["quantum", "qkd", "pqc"],
        },
    )
    assert dim_res.status_code == 200

    today_str = date.today().isoformat()
    ym = today_str[:7]
    for i in range(4):
        is_q = i < 2
        archive.ingest_event(
            {
                "title": f"Orange {'Quantum QKD' if is_q else '5G Fiber'} Program #{i}",
                "published_at": f"{today_str}T0{i + 1}:00:00Z",
                "published_date": today_str,
                "primary_bu": "OB" if is_q else "FRANCE",
                "dimensions": ["QUANTUM_LENS"] if is_q else ["SERVICE_POLICY"],
                "importance": 4,
                "summary_points": [f"Update #{i}"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.com",
                "original_url": f"https://newsroom.orange.com/lens-test-{i}",
            },
            _unit_vec(i),
        )

    parquet_path = isolated_settings.base_dir / "data" / "archive" / ym[:4] / ym / "embeddings.parquet"
    sha_before = hashlib.sha256(parquet_path.read_bytes()).hexdigest()

    resp = client.post(
        "/api/analytics/cluster",
        json={
            "months": 3,
            "use_llm_insights": False,
            "force_refresh": True,
            "dimension_lens_alpha": 0.18,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["dimension_lens_alpha"] == pytest.approx(0.18, abs=1e-4)
    assert data["total_events"] == 4
    # Dynamic TaxonomyRegistry BU x Dimension heatmap includes the newly created custom dimension
    heatmap = data["bu_dimension_matrix"]
    assert "QUANTUM_LENS" in heatmap["OB"]
    assert heatmap["OB"]["QUANTUM_LENS"] == 2
    assert heatmap["FRANCE"]["SERVICE_POLICY"] == 2

    # Persisted embeddings.parquet bytes MUST remain 100% bit-for-bit unchanged
    sha_after = hashlib.sha256(parquet_path.read_bytes()).hexdigest()
    assert sha_after == sha_before
