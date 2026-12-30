"""Phase 2 Architecture Convergence contract tests.

Covers all 4 Phase 2 acceptance pillars:
1. Dynamic 3-axis taxonomy SSOT (virtual channel + custom dimension via JSON only, zero Python changes,
   Max-Pooling multi-anchor cosine gate, daily query injection, dynamic default fallback, API meta).
2. Lock-free collector & single-upload batch write (feed_archive lock never held during search/fetch/LLM,
   10 same-month events -> 1 write to events.jsonl + 1 write to embeddings.parquet, 0-result no grounding fallback).
3. TaskRunner write-through persistence (survives restart, 40-job cap), (kind, fingerprint) running idempotency
   (`reused_existing=True`), and anti-degraded-cache-poisoning for both event_analysis & source_drilldown.
4. Archive month partition pruning (`date_from`/`date_to`), EventContextLoader O(affected_months) batch lookup,
   snapshot boilerplate stripping, deterministic EvidenceCitationRegistry, and lazy `backend.app` import.
"""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import numpy as np

from backend.archive.batch_ingest import PendingIngestItem
from backend.archive.hybrid_recall import prune_archive_months
from backend.archive_engine import ArchiveEngine
from backend.collector.quality_gate import filter_candidates_by_semantic_cosine
from backend.config_utils import Settings, load_dimensions, load_taxonomy, save_dimensions
from backend.core.context_loader import (
    EventContextLoader,
    EvidenceCitationRegistry,
    strip_snapshot_boilerplate,
)
from backend.core.task_runner import TaskRunner, compute_task_fingerprint
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import LLMSearchClient, SearchResult
from backend.retrieval_cluster import RetrievalClusterEngine
from backend.services.event_analysis import build_event_analysis, clear_analysis_mem_cache
from backend.services.source_drilldown import SourceDrilldownEngine


def _make_settings(tmp_path: Path, *, gemini_api_key: str = "", tavily_api_key: str = "") -> Settings:
    repo_root = Path(__file__).resolve().parent.parent
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("orange_taxonomy.json", "dimensions.json", "watchlist.json"):
        src = repo_root / "config" / fname
        if src.exists():
            (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return Settings(
        base_dir=tmp_path,
        gemini_api_key=gemini_api_key,
        gemini_model_fast="gemini-2.5-flash",
        gemini_model_deep="gemini-2.5-pro",
        tavily_api_key=tavily_api_key,
        brave_search_api_key="",
        embedding_provider="local_stub",
        gemini_embedding_model="gemini-embedding-001",
        ollama_base_url="http://localhost:11434",
        ollama_embedding_model="bge-m3",
        app_host="127.0.0.1",
        app_port=8000,
        active_window_days=30,
        watchlist_expire_days=7,
        dedup_similarity_threshold=0.88,
        storage_backend="local",
    )


class _VectorStubLLM:
    """Deterministic unit-vector embedding & stub LLM for Phase 2 kernel tests."""

    def __init__(self, *, has_gemini_key: bool = False, fail_json: bool = False) -> None:
        self.has_gemini_key = has_gemini_key
        self.fail_json = fail_json
        self.search_provider_name = "stub"
        self.has_serpapi_key = False
        self.web_search_calls: list[str] = []
        self.json_calls: int = 0

    def _vec(self, text: str) -> np.ndarray:
        low = str(text or "").lower()
        v = np.zeros(16, dtype=np.float32)
        if any(k in low for k in ("quantum", "qkd", "post-quantum", "pqc", "量子")):
            v[0] = 1.0
        elif any(k in low for k in ("5g", "fiber", "ftth", "orange france", "arcep")):
            v[1] = 1.0
        elif any(k in low for k in ("earnings", "ebitdaal", "revenue", "guidance")):
            v[2] = 1.0
        elif any(k in low for k in ("cooking", "recipe", "football", "unrelated")):
            v[15] = 1.0
        else:
            h = abs(hash(low)) % 12
            v[3 + h] = 1.0
        norm = float(np.linalg.norm(v))
        return v / norm if norm > 0 else v

    def embed_text(self, text: str) -> np.ndarray:
        return self._vec(text)

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 16), dtype=np.float32)
        return np.vstack([self._vec(t) for t in texts]).astype(np.float32)

    def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        self.web_search_calls.append(query)
        return []

    def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.json_calls += 1
        if self.fail_json:
            raise RuntimeError("Simulated Gemini quota/timeout error")
        return {}


# ===========================================================================
# Pillar 1: Dynamic 3-Axis Taxonomy SSOT (Config-Only Extension)
# ===========================================================================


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
# Pillar 2: Lock-Free Collector, Single-Upload Batch Write, No-Grounding-Fallback
# ===========================================================================


def test_lock_free_collector_and_single_upload_batch_ingest(tmp_path: Path, monkeypatch: Any) -> None:
    """10 same-month events produce 1 write to events.jsonl & embeddings.parquet; collector holds no lock during search/LLM."""
    cfg = _make_settings(tmp_path)
    archive = ArchiveEngine(cfg)

    # Track storage write calls per relative path (LocalStorageBackend overrides write_jsonl & write_parquet)
    write_counts: dict[str, int] = {}
    orig_write_bytes = archive.storage.write_bytes
    orig_write_json = archive.storage.write_json
    orig_write_jsonl = archive.storage.write_jsonl
    orig_write_parquet = archive.storage.write_parquet

    def _spy_write_bytes(rel_path: str, data: bytes, *, mime_type: str = "application/octet-stream") -> str:
        write_counts[rel_path] = write_counts.get(rel_path, 0) + 1
        return orig_write_bytes(rel_path, data, mime_type=mime_type)

    def _spy_write_json(rel_path: str, data: Any, indent: int | None = 2) -> str:
        write_counts[rel_path] = write_counts.get(rel_path, 0) + 1
        return orig_write_json(rel_path, data, indent=indent)

    def _spy_write_jsonl(rel_path: str, records: list[dict[str, Any]]) -> str:
        write_counts[rel_path] = write_counts.get(rel_path, 0) + 1
        return orig_write_jsonl(rel_path, records)

    def _spy_write_parquet(rel_path: str, table: Any) -> str:
        write_counts[rel_path] = write_counts.get(rel_path, 0) + 1
        return orig_write_parquet(rel_path, table)

    monkeypatch.setattr(archive.storage, "write_bytes", _spy_write_bytes)
    monkeypatch.setattr(archive.storage, "write_json", _spy_write_json)
    monkeypatch.setattr(archive.storage, "write_jsonl", _spy_write_jsonl)
    monkeypatch.setattr(archive.storage, "write_parquet", _spy_write_parquet)

    # Batch-ingest 10 distinct same-month events
    ym = "2026-05"
    batch_items: list[PendingIngestItem] = []
    for i in range(10):
        vec = np.zeros(16, dtype=np.float32)
        vec[i % 16] = 1.0
        vec[(i + 5) % 16] = float(i + 1) * 0.1
        vec = vec / float(np.linalg.norm(vec))
        batch_items.append(
            PendingIngestItem(
                raw_event={
                    "title": f"Orange 欧洲 5G 独立事件 #{i}",
                    "title_original": f"Orange Europe 5G distinct event #{i}",
                    "published_at": f"{ym}-{10 + i:02d}T08:00:00Z",
                    "published_date": f"{ym}-{10 + i:02d}",
                    "primary_bu": "EUROPE",
                    "related_bus": ["EUROPE"],
                    "dimensions": ["NETWORK_TECH"],
                    "importance": 3,
                    "summary_points": [f"独立事件 #{i} 摘要内容。"],
                    "evidence_quote": f"Distinct quote #{i}",
                    "language": "en",
                    "source_name": f"Telecom News {i}",
                    "original_url": f"https://telecom-news.example/article-{i}",
                },
                embedding=vec,
                raw_content=f"Full article body for event #{i} about Orange Europe 5G.",
                skip_semantic_dedup=True,
            )
        )

    outcomes = archive.ingest_events_batch(batch_items, owner="test.batch10")
    assert len(outcomes) == 10
    assert all(o["action"] == "inserted" for o in outcomes)

    # Single write to monthly events.jsonl, embeddings.parquet, and url_dedup_index.json!
    assert write_counts.get(f"archive/2026/{ym}/events.jsonl", 0) == 1
    assert write_counts.get(f"archive/2026/{ym}/embeddings.parquet", 0) == 1
    assert write_counts.get("feed/url_dedup_index.json", 0) == 1

    # Verify lock-free guarantee during collector recall/extraction
    active_lock_domains: set[str] = set()
    orig_write_lock = archive.storage.write_lock

    from contextlib import contextmanager

    @contextmanager
    def _tracking_write_lock(*args: Any, **kwargs: Any):
        dom = str(kwargs.get("domain", "feed_archive"))
        active_lock_domains.add(dom)
        try:
            with orig_write_lock(*args, **kwargs) as info:
                yield info
        finally:
            active_lock_domains.discard(dom)

    monkeypatch.setattr(archive.storage, "write_lock", _tracking_write_lock)

    observed_lock_during_search: list[bool] = []
    from backend.collector import IntelCollector

    class _LockProbeLLM(_VectorStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            observed_lock_during_search.append("feed_archive" in active_lock_domains)
            # Concurrent config lock must succeed while search is running
            with archive.storage.write_lock(owner="probe.config", domain="config", ttl_seconds=10):
                pass
            return [
                SearchResult(
                    title="Orange France launches new 5G SA slice for enterprise",
                    url="https://newsroom.orange.com/5g-sa-slice-2026",
                    snippet="Orange France announces nationwide 5G standalone network slicing.",
                    source_name="Orange Newsroom",
                    published_at=f"{date.today().isoformat()}T08:00:00Z",
                    provider="stub",
                )
            ]

    probe_llm = _LockProbeLLM()
    import backend.collector as collector_pkg

    monkeypatch.setattr(
        collector_pkg,
        "fetch_article_document",
        lambda url, **kw: {
            "text": (
                "Orange France officially launched its nationwide 5G standalone (5G SA) network slicing service "
                "for industrial and enterprise customers across Paris, Lyon, Marseille, and Lille. "
                "The new 5G SA offering delivers dedicated ultra-low latency SLAs, cloud-native core automation, "
                "and guaranteed uplink bandwidth backed by Orange France's 3.5 GHz spectrum investment in 2026."
            ),
            "content_type": "html",
            "page_count": 1,
            "published_at": f"{date.today().isoformat()}T08:00:00Z",
            "final_url": url,
            "title": "Orange France launches new 5G SA slice for enterprise",
        },
    )

    collector = IntelCollector(cfg, archive=archive, llm_client=probe_llm)
    res = collector.run_scoped_refresh(
        scope_type="bu",
        bu="FRANCE",
        keyword="5G SA",
        skip_rss=True,
        fast_mode=True,
    )
    assert observed_lock_during_search, "Expected collector web_search to be called"
    assert not any(observed_lock_during_search), "feed_archive lock MUST NOT be held during web_search!"
    assert res["new_events_count"] >= 1


def test_zero_result_primary_search_does_not_fallback_to_gemini_grounding(tmp_path: Path, monkeypatch: Any) -> None:
    """When primary search engine returns [] normally, LLMSearchClient MUST return [] without Gemini Grounding."""
    cfg = _make_settings(tmp_path, gemini_api_key="fake-gemini-key", tavily_api_key="fake-tavily-key")
    client = LLMSearchClient(cfg)

    grounding_called = False

    def _fake_tavily(*args: Any, **kwargs: Any) -> list[SearchResult]:
        return []  # Normal 0-result response (not an exception)

    def _fail_if_grounding(*args: Any, **kwargs: Any) -> list[SearchResult]:
        nonlocal grounding_called
        grounding_called = True
        return [
            SearchResult(
                title="Should never be called",
                url="https://example.com/grounding",
                snippet="grounding",
                source_name="Gemini",
                provider="gemini_grounding",
            )
        ]

    monkeypatch.setattr(client, "_search_tavily", _fake_tavily)
    monkeypatch.setattr(client, "_search_gemini_grounding", _fail_if_grounding)

    results = client.web_search("Orange obscure nonexistent query 2026", max_results=5, days=7, ensemble=False)
    assert results == []
    assert grounding_called is False


# ===========================================================================
# Pillar 3: TaskRunner Persistence, Idempotency & Anti-Degraded-Cache-Poisoning
# ===========================================================================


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
# Pillar 4: Month Partition Pruning, EventContextLoader & EvidenceCitationRegistry
# ===========================================================================


def test_archive_month_pruning_context_loader_and_citation_registry(tmp_path: Path, monkeypatch: Any) -> None:
    """date_from/date_to reads ONLY matching archive months; EventContextLoader batches by month; citations stay authentic."""
    cfg = _make_settings(tmp_path)
    archive = ArchiveEngine(cfg)
    llm = _VectorStubLLM()

    # Seed 6 archive months: 2025-07 .. 2025-12
    months = ["2025-07", "2025-08", "2025-09", "2025-10", "2025-11", "2025-12"]
    event_ids_by_month: dict[str, list[str]] = {}
    for m_idx, ym in enumerate(months):
        event_ids_by_month[ym] = []
        for k in range(2):
            pub = f"{ym}-{10 + k:02d}"
            out = archive.ingest_event(
                {
                    "title": f"Orange {ym} 动态 #{k}",
                    "title_original": f"Orange {ym} update #{k}",
                    "published_at": f"{pub}T08:00:00Z",
                    "published_date": pub,
                    "primary_bu": "FRANCE",
                    "related_bus": ["FRANCE"],
                    "dimensions": ["NETWORK_TECH"],
                    "importance": 3,
                    "summary_points": [f"月度归档测试 {ym} #{k}"],
                    "evidence_quote": f"Quote {ym} #{k}",
                    "language": "en",
                    "source_name": "Les Echos",
                    "original_url": f"https://lesechos.example/orange-{ym}-{k}",
                },
                llm.embed_text(f"Orange {ym} {m_idx} {k}"),
                skip_semantic_dedup=True,
            )
            event_ids_by_month[ym].append(out["event"]["event_id"])
    archive.rebuild_active_feed()

    # Pure unit test of prune_archive_months
    assert prune_archive_months(months, date_from="2025-10-01", date_to="2025-10-31") == ["2025-10"]
    assert prune_archive_months(months, date_from="2025-09-15", date_to="2025-11-05") == [
        "2025-09",
        "2025-10",
        "2025-11",
    ]

    # Spy on archive.read_month_events and storage.read_bytes during HybridArchiveRecall query
    read_months_log: list[str] = []
    orig_read_month = archive.read_month_events

    def _spy_read_month(ym: str) -> list[dict[str, Any]]:
        read_months_log.append(ym)
        return orig_read_month(ym)

    monkeypatch.setattr(archive, "read_month_events", _spy_read_month)

    # Also spy on local storage path access via HybridArchiveRecall in non-local/memory-like fallback
    # AND in local DuckDB mode verify DuckDB only touches 2025-10 files!
    engine = RetrievalClusterEngine(cfg, archive=archive, llm_client=llm)
    q_res = engine.query_archive(date_from="2025-10-01", date_to="2025-10-31", limit=50)
    assert q_res["total"] == 2
    assert q_res["pruned_months"] == ["2025-10"]
    assert all(ev["published_date"].startswith("2025-10") for ev in q_res["events"])

    # Verify gdrive-style read path only reads 2025-10 (0 reads on other 5 months)
    read_months_log.clear()
    monkeypatch.setattr(archive.storage, "backend_name", "gdrive")
    q_res_remote = engine.query_archive(date_from="2025-10-01", date_to="2025-10-31", limit=50)
    assert q_res_remote["total"] == 2
    assert read_months_log == ["2025-10"]
    monkeypatch.setattr(archive.storage, "backend_name", "local")

    # EventContextLoader: 3 events across 2 archived months (2 in 2025-08 + 1 in 2025-10) -> only 2 monthly reads!
    read_months_log.clear()
    loader = EventContextLoader(archive)
    target_ids = [
        event_ids_by_month["2025-08"][0],
        event_ids_by_month["2025-08"][1],
        event_ids_by_month["2025-10"][0],
    ]
    loaded = loader.load_events_by_ids(target_ids)
    assert set(loaded.keys()) == set(target_ids)
    assert sorted(read_months_log) == ["2025-08", "2025-10"]
    assert len(read_months_log) == 2

    # strip_snapshot_boilerplate removes header + nav chrome while retaining prose
    noisy_snap = (
        "# Headline\n"
        "- **Source**: Orange Newsroom\n"
        "- **URL**: https://newsroom.orange.com/x\n"
        "---\n"
        "[Menu](/menu) [Contact](/contact) [About](/about)\n"
        "All our sites\n"
        "ORA 11.42 €\n"
        "Orange confirmed EUR 2.1B fiber investment across France.\n"
    )
    cleaned = strip_snapshot_boilerplate(noisy_snap)
    assert "All our sites" not in cleaned
    assert "ORA 11.42 €" not in cleaned
    assert "EUR 2.1B fiber investment" in cleaned

    # EvidenceCitationRegistry deterministically binds authentic URLs and drops hallucinated IDs
    cit_reg = EvidenceCitationRegistry()
    r1 = cit_reg.register(
        original_url="https://newsroom.orange.com/real-1",
        source_name="Orange Newsroom",
        title="Real Release 1",
    )
    r2 = cit_reg.register(
        original_url="https://reuters.com/real-2",
        source_name="Reuters",
        title="Real Release 2",
    )
    assert r1.evidence_id == "E1"
    assert r2.evidence_id == "E2"
    bound = cit_reg.resolve_citations(["E2", "E99", "E1", "E2"])
    assert [b["evidence_id"] for b in bound] == ["E2", "E1"]
    assert bound[0]["original_url"] == "https://reuters.com/real-2"
    assert bound[1]["original_url"] == "https://newsroom.orange.com/real-1"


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
