"""Core unit & API integration tests for Orange Group Global Intelligence Hub."""

from __future__ import annotations

import json
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import pytest
import yaml
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.archive_engine import ArchiveEngine
from backend.collector import (
    archive_watchlist_item,
    compute_lookback_hours,
    enrich_watchlist_item,
    extend_watchlist_item,
    reactivate_watchlist_item,
    update_watchlist_after_check,
)
from backend.config_utils import (
    DEFAULT_BASE_DIR,
    Settings,
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_npy,
    load_settings,
    load_watchlist,
    normalize_terminology,
    read_jsonl,
    save_watchlist,
    url_hash,
)
from backend.llm_search_client import SearchResult
from backend.retrieval_cluster import RetrievalClusterEngine


class DeterministicStubLLM:
    """Deterministic test double for LLMSearchClient (no external network calls in unit tests)."""

    has_gemini_key = False

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        vecs = [self.embed_text(t) for t in texts]
        return np.vstack(vecs).astype(np.float32) if vecs else np.zeros((0, 16), dtype=np.float32)

    def embed_text(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.zeros((16,), dtype=np.float32)
        buckets = [
            ("sovereign", 0),
            ("cloud", 1),
            ("mistral", 2),
            ("satellite", 3),
            ("omea", 4),
            ("solar", 5),
            ("copper", 6),
            ("cuivre", 6),
            ("2g", 7),
            ("arcep", 8),
            ("españa", 9),
            ("masorange", 9),
            ("5g", 10),
            ("fiber", 11),
            ("orange", 12),
            ("ai", 13),
        ]
        for token, idx in buckets:
            if token in lower:
                vec[idx] += 1.0
        # Add deterministic fine hash features in slots 14-15
        h = abs(hash(lower)) % 1000
        vec[14] = (h % 31) / 31.0 + 0.1
        vec[15] = ((h // 31) % 31) / 31.0 + 0.1
        norm = float(np.linalg.norm(vec))
        return (vec / norm).astype(np.float32) if norm > 1e-12 else vec

    def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        return [
            SearchResult(
                title="Orange Business Expands Sovereign Cloud in Europe",
                url="https://newsroom.orange.com/sovereign-cloud-update-2026/",
                snippet="Orange Business confirmed expansion of Bleu sovereign cloud services across France and Europe.",
                source_name="newsroom.orange.com",
                published_at="2026-12-03T10:00:00Z",
                provider="stub",
            )
        ]

    def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("LLM generate_json should not be invoked when has_gemini_key=False")

    def generate_text(self, prompt: str, **kwargs: Any) -> str:
        return "Summary text"


@pytest.fixture()
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Create an isolated temporary project root with copied config files (always local storage for isolated tests)."""
    from backend.storage_backend import reset_shared_storage_cache

    reset_shared_storage_cache()
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "")
    monkeypatch.setenv("GDRIVE_TRANSPORT", "auto")
    monkeypatch.setenv("DASHBOARD_AUTH_USER", "")
    monkeypatch.setenv("DASHBOARD_AUTH_PASS", "")
    cfg_dst = tmp_path / "config"
    shutil.copytree(DEFAULT_BASE_DIR / "config", cfg_dst)
    (tmp_path / "frontend").mkdir(parents=True, exist_ok=True)
    return load_settings(base_dir=tmp_path)


def _unit_vec(index: int, dim: int = 16, jitter: float = 0.0) -> np.ndarray:
    v = np.zeros((dim,), dtype=np.float32)
    v[index % dim] = 1.0
    if jitter:
        v[(index + 1) % dim] = jitter
    return (v / np.linalg.norm(v)).astype(np.float32)


# ---------------------------------------------------------------------------
# 1. Atomic Write & Terminology Normalization Tests
# ---------------------------------------------------------------------------


def test_atomic_writes_and_no_leftover_tmp(tmp_path: Path) -> None:
    json_file = tmp_path / "state.json"
    atomic_write_json(json_file, {"ok": True, "count": 42})
    assert json.loads(json_file.read_text(encoding="utf-8")) == {"ok": True, "count": 42}

    # Existing file stays intact if serialization fails before replace
    with pytest.raises(TypeError):
        atomic_write_json(json_file, {"bad": object()})
    assert json.loads(json_file.read_text(encoding="utf-8")) == {"ok": True, "count": 42}

    jsonl_file = tmp_path / "events.jsonl"
    atomic_write_jsonl(jsonl_file, [{"id": 1}, {"id": 2}])
    assert len(read_jsonl(jsonl_file)) == 2

    npy_file = tmp_path / "embs.npy"
    arr = np.eye(4, dtype=np.float32)
    atomic_write_npy(npy_file, arr)
    loaded = np.load(npy_file)
    assert np.allclose(loaded, arr)

    # Verify zero lingering .tmp files
    tmp_leftovers = list(tmp_path.glob("*.tmp*"))
    assert tmp_leftovers == []


def test_terminology_normalization_strict() -> None:
    text = "MasOrange, MASORANGE, OBS and Orange MEA signed a deal; we OBSERVE strong growth."
    out = normalize_terminology(text)
    assert "Orange España" in out
    assert "MasOrange" not in out
    assert "MASORANGE" not in out
    assert "Orange Business" in out
    assert "OMEA" in out
    assert "OBSERVE" in out  # Must not corrupt substring


# ---------------------------------------------------------------------------
# 2. Dual-Track Archival, 2-Level Dedup & 30-Day Hot/Cold Sliding Window
# ---------------------------------------------------------------------------


def test_dual_track_archival_dedup_and_sliding_window(isolated_settings: Settings) -> None:
    engine = ArchiveEngine(isolated_settings)
    ref_date = date(2026, 12, 4)

    # Event 1: 2 days old -> ACTIVE
    ev1 = {
        "title": "OBS 与 MasOrange 宣布主权云合作",
        "title_original": "OBS and MasOrange announce Sovereign Cloud partnership",
        "published_at": "2026-12-02T09:00:00Z",
        "published_date": "2026-12-02",
        "primary_bu": "OB",
        "related_bus": ["OB", "EUROPE"],
        "dimensions": ["STRATEGY_TECH", "ECOSYSTEM_VENDOR"],
        "importance": 4,
        "summary_points": ["OBS 推进主权云", "覆盖 MasOrange 企业客户", "2027年全面商用"],
        "evidence_quote": "OBS and MasOrange will deploy sovereign cloud nodes.",
        "source_channel": "OFFICIAL",
        "source_name": "Orange Newsroom",
        "original_url": "https://www.newsroom.orange.com/sovereign-cloud/?utm_source=rss",
        "entities": {"executives": ["Aliette Mousnier-Lompré"], "vendors_partners": ["Mistral AI"]},
    }
    vec1 = _unit_vec(0)
    res1 = engine.ingest_event(ev1, vec1, raw_content="Full webpage text about sovereign cloud.", reference_date=ref_date)
    assert res1["action"] == "inserted"
    stored1 = res1["event"]

    # Terminology normalized in text, original_url preserved untouched
    assert "Orange Business" in stored1["title"]
    assert "Orange España" in stored1["title"]
    assert stored1["original_url"] == "https://www.newsroom.orange.com/sovereign-cloud/?utm_source=rss"

    # Verify all 4 dual-track files exist
    jsonl_path = engine.events_jsonl_path("2026-12")
    parquet_path = engine.embeddings_parquet_path("2026-12")
    md_path = isolated_settings.base_dir / stored1["markdown_path"]
    snap_path = isolated_settings.base_dir / stored1["snapshot_path"]
    assert jsonl_path.exists()
    assert parquet_path.exists()
    assert md_path.exists()
    assert snap_path.exists()

    # Verify YAML Frontmatter in Markdown card
    md_text = md_path.read_text(encoding="utf-8")
    assert md_text.startswith("---\n")
    fm_block = md_text.split("---\n")[1]
    fm = yaml.safe_load(fm_block)
    assert fm["event_id"] == stored1["event_id"]
    assert fm["primary_bu"] == "OB"

    # Level 1 Dedup: same normalized URL (without www / utm_source) -> duplicate_url
    ev1_dup = dict(ev1)
    ev1_dup["original_url"] = "https://newsroom.orange.com/sovereign-cloud/"
    res_dup = engine.ingest_event(ev1_dup, vec1, reference_date=ref_date)
    assert res_dup["action"] == "duplicate_url"
    assert res_dup["event_id"] == stored1["event_id"]

    # Level 2 Dedup: different URL, cosine similarity > 0.88 -> merged into ev1 sources
    ev1_second_source = dict(ev1)
    ev1_second_source["original_url"] = "https://www.lightreading.com/orange-sovereign-cloud-deal"
    ev1_second_source["source_name"] = "Light Reading"
    ev1_second_source["source_channel"] = "MAINSTREAM_MEDIA"
    vec1_near = _unit_vec(0, jitter=0.1)  # cosine ~ 0.995 > 0.88
    res_merge = engine.ingest_event(ev1_second_source, vec1_near, raw_content="Secondary media coverage.", reference_date=ref_date)
    assert res_merge["action"] == "merged"
    assert res_merge["event_id"] == stored1["event_id"]
    assert len(res_merge["event"]["sources"]) == 2
    assert len(read_jsonl(jsonl_path)) == 1

    # Event 2: 20 days old (previous month 2026-11-14) -> COOLING
    ev2 = {
        "title": "Orange France 铜缆退网批复节点",
        "published_at": "2026-11-14T10:00:00Z",
        "published_date": "2026-11-14",
        "primary_bu": "FRANCE",
        "dimensions": ["SERVICE_POLICY"],
        "importance": 4,
        "summary_points": ["ARCEP 批复铜缆退网批次"],
        "source_channel": "PARTNER",
        "source_name": "ARCEP",
        "original_url": "https://arcep.fr/copper-switch-off-2026",
    }
    res2 = engine.ingest_event(ev2, _unit_vec(3), raw_content="ARCEP official release.", reference_date=ref_date)
    assert res2["action"] == "inserted"

    # Event 3: 45 days old (2026-10-20) -> excluded from 30d active feed
    ev3 = {
        "title": "OMEA 太阳能基站历史公告",
        "published_at": "2026-10-20T10:00:00Z",
        "published_date": "2026-10-20",
        "primary_bu": "OMEA",
        "dimensions": ["STRATEGY_TECH"],
        "importance": 3,
        "summary_points": ["OMEA 太阳能基站部署"],
        "source_channel": "OFFICIAL",
        "source_name": "Orange OMEA",
        "original_url": "https://orange.com/omea-solar-oct",
    }
    res3 = engine.ingest_event(ev3, _unit_vec(6), raw_content="OMEA solar update.", reference_date=ref_date)
    assert res3["action"] == "inserted"

    # Rebuild 30-day active feed
    feed = engine.rebuild_active_feed(reference_date=ref_date)
    assert feed["total"] == 2
    assert feed["active_count"] == 1
    assert feed["cooling_count"] == 1

    by_id = {e["event_id"]: e for e in feed["events"]}
    assert by_id[stored1["event_id"]]["heat_status"] == "ACTIVE"
    assert by_id[res2["event_id"]]["heat_status"] == "COOLING"
    assert res3["event_id"] not in by_id

    # Verify aligned embeddings_30d.npy
    embs_30d = np.load(engine.active_embeddings_path())
    assert embs_30d.shape == (2, 16)
    assert pq.read_table(parquet_path).num_rows == 1


# ---------------------------------------------------------------------------
# 3. Watchlist State Machine (Extend / Sink / Never Auto-Archive) & Lookback
# ---------------------------------------------------------------------------


def test_watchlist_state_machine_and_missed_run_window() -> None:
    # Missed-run recovery cap at 72 hours
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert compute_lookback_hours({"last_run_at": None}, now=now) == 48
    assert compute_lookback_hours({"last_run_at": "2026-12-03T12:00:00Z"}, now=now) == 26
    assert compute_lookback_hours({"last_run_at": "2026-11-20T00:00:00Z"}, now=now) == 72

    ref = date(2026, 12, 4)
    watchlist = [
        {
            "id": "wl_hit",
            "title": "OB Sovereign Cloud",
            "primary_bu": "OB",
            "keywords": ["Bleu"],
            "created_date": "2026-11-20",
            "last_updated_date": "2026-11-25",
            "observation_due_date": "2026-12-02",
            "extended_count": 0,
            "status": "WATCHING",
            "linked_event_ids": [],
            "last_checked_at": None,
        },
        {
            "id": "wl_overdue",
            "title": "Orange España Integration",
            "primary_bu": "EUROPE",
            "keywords": ["Orange España"],
            "created_date": "2026-11-15",
            "last_updated_date": "2026-11-24",
            "observation_due_date": "2026-12-01",
            "extended_count": 0,
            "status": "WATCHING",
            "linked_event_ids": [],
            "last_checked_at": None,
        },
    ]

    updated, hits, expired = update_watchlist_after_check(
        watchlist,
        hits_by_id={"wl_hit": ["evt_1001"]},
        reference_date=ref,
        expire_days=7,
    )
    assert len(hits) == 1
    assert expired == ["wl_overdue"]

    by_id = {w["id"]: w for w in updated}
    # Hit item becomes ACTIVE with observation_due_date = today + 7d
    assert by_id["wl_hit"]["status"] == "ACTIVE"
    assert by_id["wl_hit"]["last_updated_date"] == "2026-12-04"
    assert by_id["wl_hit"]["observation_due_date"] == "2026-12-11"
    assert "evt_1001" in by_id["wl_hit"]["linked_event_ids"]

    # Overdue item moves to EXPIRED_PENDING_ARCHIVE (NEVER ARCHIVED automatically!)
    assert by_id["wl_overdue"]["status"] == "EXPIRED_PENDING_ARCHIVE"
    enriched_overdue = enrich_watchlist_item(by_id["wl_overdue"], reference_date=ref)
    assert enriched_overdue["is_expired_sink"] is True
    assert enriched_overdue["silent_days"] == 10

    # Extend (+7d) recalls overdue item back to front screen ACTIVE
    extended = extend_watchlist_item(updated, "wl_overdue", extend_days=7, reference_date=ref)
    assert extended is not None
    assert extended["status"] == "ACTIVE"
    assert extended["is_expired_sink"] is False
    assert extended["observation_due_date"] == "2026-12-11"
    assert extended["extended_count"] == 1

    # Only manual archive transitions to ARCHIVED; reactivate restores it
    archived = archive_watchlist_item(updated, "wl_overdue")
    assert archived is not None and archived["status"] == "ARCHIVED"
    restored = reactivate_watchlist_item(updated, "wl_overdue", reference_date=ref)
    assert restored is not None and restored["status"] == "ACTIVE"


# ---------------------------------------------------------------------------
# 4. DuckDB Hybrid Retrieval & Clustering (Fallback <8 & UMAP+HDBSCAN >=8)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 5. FastAPI REST API End-to-End Integration
# ---------------------------------------------------------------------------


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


def test_tavily_brave_ensemble_merge_preserves_raw_content() -> None:
    from backend.llm_search_client import LLMSearchClient

    tavily_res = [
        SearchResult(
            title="Orange Business Alternative WAN",
            url="https://www.orange.com/en/press-release/alt-wan?utm_source=tavily",
            snippet="Short snippet",
            source_name="orange.com",
            published_at="2026-12-03",
            provider="tavily",
            raw_content="Full cloud-extracted markdown press release content...",
        ),
        SearchResult(
            title="Orange España 5G SA",
            url="https://lightreading.com/orange-spain-5g",
            snippet="LR snippet",
            source_name="lightreading.com",
            provider="tavily",
            raw_content="Full LR body",
        ),
    ]
    brave_res = [
        SearchResult(
            title="Orange Business Alternative WAN (Brave)",
            url="https://orange.com/en/press-release/alt-wan/",
            snippet="Brave description",
            source_name="orange.com",
            provider="brave_news",
        ),
        SearchResult(
            title="Orange France ARCEP 2G",
            url="https://degrouptest.com/actualite/orange-2g",
            snippet="French news",
            source_name="degrouptest.com",
            provider="brave_news",
        ),
    ]
    merged = LLMSearchClient._merge_ensemble_results(tavily_res, brave_res, max_results=5)
    assert len(merged) == 3
    first = merged[0]
    assert first.provider == "tavily+brave"
    assert "Full cloud-extracted" in first.raw_content
    assert any("degrouptest.com" in r.url for r in merged)


def test_source_quality_density_gate() -> None:
    from backend.collector import evaluate_source_quality
    from backend.config_utils import load_taxonomy

    policy = load_taxonomy(load_settings()).get("quality_policy") or {}

    # Retail promo / blocked domain should be rejected
    bad_promo = evaluate_source_quality(
        url="https://www.sosh.fr/forfait-mobile-sans-engagement",
        title="Sosh forfait sans engagement : mobile et fibre",
        text="Découvrez nos forfaits sans engagement dès 9,99€ par mois.",
        source_name="sosh.fr",
        quality_policy=policy,
    )
    assert bad_promo["passed"] is False

    bad_stock = evaluate_source_quality(
        url="https://simplywall.st/stocks/pl/orange-polska-bull-call",
        title="Orange Polska Bull Call Lands Before 89% Stock Surge",
        text="Short stock tip blurb.",
        source_name="Simply Wall St",
        quality_policy=policy,
    )
    assert bad_stock["passed"] is False

    # High-density Tier-1 telecom strategic article should pass with high density score
    good_intel = evaluate_source_quality(
        url="https://www.lightreading.com/5g/orange-spain-ericsson-ai-ran-5g-sa",
        title="Orange España and Ericsson complete Europe's first commercial AI-RAN trial on 5G SA",
        text=(
            "Orange España and Ericsson have completed mainland Europe's first live commercial deployment "
            "of AI-Native Scheduler software across 5G SA sites in Madrid, achieving a 20% downlink throughput "
            "improvement without additional RAN hardware CapEx. The partnership reflects Orange Group's Trust "
            "the Future strategy to scale AI-native networks across Europe and OMEA while reducing energy OPEX. "
            * 3
        ),
        source_name="Light Reading",
        quality_policy=policy,
    )
    assert good_intel["passed"] is True
    assert good_intel["density_score"] >= 75


def test_pdf_extractor_and_mn_source_registry(isolated_settings: Settings) -> None:
    from backend.pdf_extractor import extract_pdf_bytes, is_pdf_response

    # Minimal valid 1-page PDF containing readable text
    minimal_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length 68 >> stream\nBT /F1 12 Tf 72 720 Td (Orange Group Q4 CapEx and ARCEP 2G Shutdown Report) Tj ET\nendstream endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000359 00000 n \n"
        b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n429\n%%EOF\n"
    )
    assert is_pdf_response("https://orange.com/report.pdf", "application/pdf", minimal_pdf) is True
    parsed = extract_pdf_bytes(minimal_pdf)
    assert parsed["is_pdf"] is True
    assert parsed["page_count"] == 1
    assert "Orange Group Q4 CapEx" in parsed["text"]

    # Test M:N Card <-> Source relationship: 1 high-density PDF cited by 2 cards + 1 card citing 2 sources
    engine = ArchiveEngine(isolated_settings)
    pdf_url = "https://orange.com/reports/2026-annual-strategy.pdf"
    card_a = {
        "title": "Orange 集团 2026 资本开支与全光战略更新",
        "published_date": "2026-12-03",
        "primary_bu": "GROUP",
        "dimensions": ["STRATEGY_TECH"],
        "importance": 5,
        "info_density_score": 92,
        "content_type": "pdf",
        "page_count": 28,
        "summary_points": ["集团公布 2026 CapEx 指引"],
        "source_channel": "OFFICIAL",
        "source_name": "Orange Official Report",
        "original_url": pdf_url,
    }
    card_b = {
        "title": "Orange France 铜网退网与 2G 清退进展",
        "published_date": "2026-12-03",
        "primary_bu": "FRANCE",
        "dimensions": ["SERVICE_POLICY"],
        "importance": 4,
        "info_density_score": 88,
        "content_type": "pdf",
        "page_count": 28,
        "summary_points": ["法国铜网与 2G 清退节点披露"],
        "source_channel": "OFFICIAL",
        "source_name": "Orange Official Report",
        "original_url": pdf_url,
    }
    res_a = engine.ingest_event(card_a, _unit_vec(1), raw_content=parsed["text"], allow_multi_card_source=True, skip_semantic_dedup=True)
    res_b = engine.ingest_event(card_b, _unit_vec(7), raw_content=parsed["text"], allow_multi_card_source=True, skip_semantic_dedup=True)
    assert res_a["action"] == "inserted"
    assert res_b["action"] == "inserted"

    # Link a 2nd corroborating source onto card_b (1 Card -> 2 Sources)
    second_src = {
        "source_name": "ARCEP",
        "source_channel": "PARTNER",
        "content_type": "pdf",
        "original_url": "https://arcep.fr/uploads/2g-shutdown-2026.pdf",
        "published_at": "2026-12-03T10:00:00Z",
    }
    linked = engine.link_source_to_event(res_b["event_id"], second_src, role="CROSS_REFERENCE")
    assert linked is not None
    assert len(linked["sources"]) == 2
    assert linked["synthesis_mode"] == "MULTI_SOURCE"

    # Rebuild Source Registry & verify M:N counts
    reg = engine.rebuild_sources_registry()
    assert reg["total_sources"] == 2
    assert reg["multi_cited_sources_count"] == 1
    assert reg["pdf_sources_count"] == 2
    top_src = reg["sources"][0]
    assert top_src["citation_count"] == 2
    assert set(top_src["referenced_by_event_ids"]) == {res_a["event_id"], res_b["event_id"]}


def test_remote_storage_backend_writes_zero_local_files(isolated_settings: Settings) -> None:
    """Verify cloud StorageBackend (like GDriveStorageBackend) performs archive, DuckDB query, and clustering with ZERO local data/ writes."""
    from backend.storage_backend import StorageBackend, normalize_rel_data_path, to_canonical_data_path

    class InMemoryCloudStorage(StorageBackend):
        backend_name = "gdrive"

        def __init__(self) -> None:
            self.blobs: dict[str, bytes] = {}

        def exists(self, rel_path: str) -> bool:
            norm = normalize_rel_data_path(rel_path)
            if norm in self.blobs:
                return True
            prefix = norm + "/"
            return any(k.startswith(prefix) for k in self.blobs)

        def read_bytes(self, rel_path: str) -> bytes | None:
            return self.blobs.get(normalize_rel_data_path(rel_path))

        def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str:
            norm = normalize_rel_data_path(rel_path)
            self.blobs[norm] = data
            return to_canonical_data_path(norm)

        def delete(self, rel_path: str) -> bool:
            return self.blobs.pop(normalize_rel_data_path(rel_path), None) is not None

        def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]:
            norm = normalize_rel_data_path(rel_dir)
            prefix = f"{norm}/" if norm else ""
            seen: dict[str, bool] = {}
            for key in self.blobs:
                if not key.startswith(prefix):
                    continue
                rest = key[len(prefix):]
                if not rest:
                    continue
                seg = rest.split("/", 1)[0]
                is_dir = "/" in rest
                seen[seg] = seen.get(seg, False) or is_dir
            return [{"name": k, "is_dir": v, "id": k} for k, v in sorted(seen.items())]

    cloud = InMemoryCloudStorage()
    engine = ArchiveEngine(isolated_settings, storage=cloud)
    llm = DeterministicStubLLM()
    rc = RetrievalClusterEngine(isolated_settings, archive=engine, llm_client=llm)

    ev = {
        "title": "Orange Business 云端直写测试事件",
        "published_at": "2026-12-04T09:00:00Z",
        "published_date": "2026-12-04",
        "primary_bu": "OB",
        "dimensions": ["STRATEGY_TECH"],
        "importance": 4,
        "summary_points": ["验证云端直写零本地落盘"],
        "source_channel": "OFFICIAL",
        "source_name": "Orange Newsroom",
        "original_url": "https://newsroom.orange.com/cloud-storage-test",
    }
    res = engine.ingest_event(ev, llm.embed_text(ev["title"]), raw_content="Cloud snapshot body.")
    assert res["action"] == "inserted"
    feed = engine.rebuild_active_feed(reference_date=date(2026, 12, 4))
    assert feed["total"] == 1

    # DuckDB query over remote storage works without local files
    q = rc.query_archive(bu="OB")
    assert q["total"] == 1
    assert "gdrive_events_archive" in q["executed_sql"]

    # Clustering writes directly to cloud storage
    cl = rc.run_clustering(months=3, use_llm_insights=False, reference_date=date(2026, 12, 4))
    assert cl["total_events"] == 1
    assert "analytics/clusters_latest.json" in cloud.blobs

    # CRITICAL ASSERTION: ZERO files created under local data/ directory!
    local_data_files = list(isolated_settings.data_dir.rglob("*")) if isolated_settings.data_dir.exists() else []
    assert local_data_files == []


# ---------------------------------------------------------------------------
# 11. Strict 1-to-N Watchlist Promotion Clustering & Bidirectional Binding
# ---------------------------------------------------------------------------


def test_watchlist_1_to_n_cluster_preview_and_bidirectional_linking(isolated_settings: Settings) -> None:
    llm = DeterministicStubLLM()
    app = create_app(settings=isolated_settings, llm_client=llm)
    archive: ArchiveEngine = app.state.archive
    ref_date = date(2026, 12, 5)

    # Seed 2 semantically & entity-related ARCEP copper/2G events + 1 unrelated OMEA solar event
    r1 = archive.ingest_event(
        {
            "title": "Orange France 铜缆退网与 2G 关停 ARCEP 合规进度",
            "title_original": "Orange France copper and 2G switch-off ARCEP schedule",
            "published_at": "2026-12-04T09:00:00Z",
            "published_date": "2026-12-04",
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 4,
            "summary_points": ["ARCEP 公布 2G 退网节点与铜缆关闭计划"],
            "source_channel": "PARTNER",
            "source_name": "arcep.fr",
            "original_url": "https://arcep.fr/copper-2g-schedule-1",
            "entities": {"regulators": ["ARCEP"]},
        },
        _unit_vec(6, jitter=0.05),
        skip_semantic_dedup=True,
        reference_date=ref_date,
    )
    r2 = archive.ingest_event(
        {
            "title": "法国 ARCEP 预警 2G 退网影响 200 万部终端，Orange 公布迁移方案",
            "title_original": "ARCEP warns 2G shutdown affects 2M phones as Orange sets migration",
            "published_at": "2026-12-05T08:00:00Z",
            "published_date": "2026-12-05",
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 5,
            "summary_points": ["ARCEP 督促 Orange 加快 2G 终端替换"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "echosdunet.net",
            "original_url": "https://echosdunet.net/arcep-2g-warning-2",
            "entities": {"regulators": ["ARCEP"]},
        },
        _unit_vec(6, jitter=0.22),
        skip_semantic_dedup=True,
        reference_date=ref_date,
    )
    r3 = archive.ingest_event(
        {
            "title": "OMEA 推进非洲卫星回传与太阳能基站建设",
            "title_original": "Orange MEA expands satellite backhaul and solar sites",
            "published_at": "2026-12-05T10:00:00Z",
            "published_date": "2026-12-05",
            "primary_bu": "OMEA",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["OMEA 与卫星伙伴部署农村太阳能基站"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/omea-satellite-solar-3",
            "entities": {"vendors_partners": ["Telesat"]},
        },
        _unit_vec(11),
        skip_semantic_dedup=True,
        reference_date=ref_date,
    )
    archive.rebuild_active_feed(reference_date=ref_date)

    ev1_id = r1["event"]["event_id"]
    ev2_id = r2["event"]["event_id"]
    ev3_id = r3["event"]["event_id"]

    client = TestClient(app)

    # 1. Lightweight cluster preview from ev1 must discover BOTH ev1 (anchor) and ev2, excluding unrelated ev3
    prev = client.post(
        "/api/watchlist/preview-cluster",
        json={"anchor_event_id": ev1_id, "primary_bu": "FRANCE"},
    )
    assert prev.status_code == 200
    pdata = prev.json()
    matched_ids = [m["event_id"] for m in pdata["matched_events"]]
    assert ev1_id in matched_ids
    assert ev2_id in matched_ids
    assert ev3_id not in matched_ids
    assert pdata["cluster_stats"]["matched_count"] == 2
    assert pdata["cluster_stats"]["unique_sources_count"] == 2

    # 2. Promote ev1 with auto-cluster (1-to-N) and verify bidirectional persistence in active_30d + events.jsonl
    created = client.post(
        "/api/watchlist",
        json={
            "title": "法国 2G 与铜缆退网 ARCEP 合规追踪",
            "primary_bu": "FRANCE",
            "keywords": ["ARCEP", "2G", "copper"],
            "linked_event_id": ev1_id,
            "auto_cluster": True,
        },
    )
    assert created.status_code == 200
    cdata = created.json()
    wid = cdata["item"]["id"]
    assert cdata["linked_count"] == 2
    assert set(cdata["item"]["linked_event_ids"]) == {ev1_id, ev2_id}

    # Verify active_30d & monthly archive events carry watchlist_ids bidirectionally
    feed, _ = archive.load_active_feed()
    by_id = {e["event_id"]: e for e in feed["events"]}
    assert wid in by_id[ev1_id]["watchlist_ids"]
    assert wid in by_id[ev2_id]["watchlist_ids"]
    assert wid not in (by_id[ev3_id].get("watchlist_ids") or [])

    # Verify GET /api/dashboard exposes accurate 1-to-N active_linked_count and linked_sources_count
    dash = client.get("/api/dashboard").json()
    wl_obj = next(w for w in dash["watchlist"] if w["id"] == wid)
    assert wl_obj["active_linked_count"] == 2
    assert wl_obj["linked_sources_count"] == 2


# ---------------------------------------------------------------------------
# 12. Watchlist Unfollow, Active Event Manual Archive Cascade & 7-Day Auto-Archive
# ---------------------------------------------------------------------------


def test_unfollow_manual_event_archive_cascade_and_7d_auto_archive(isolated_settings: Settings) -> None:
    llm = DeterministicStubLLM()
    app = create_app(settings=isolated_settings, llm_client=llm)
    archive: ArchiveEngine = app.state.archive
    today = date.today()
    d_recent = (today - timedelta(days=2)).isoformat()
    d_old = (today - timedelta(days=10)).isoformat()

    # 1. Seed 3 events: recent (2d), old unprotected (10d), old protected (10d)
    r_recent = archive.ingest_event(
        {
            "title": "Orange Business 主权云最新客户签约进展",
            "published_at": f"{d_recent}T09:00:00Z",
            "published_date": d_recent,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["近2天活跃事件"],
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://orange-business.com/recent-sovereign-1",
        },
        _unit_vec(1),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    r_old_unprot = archive.ingest_event(
        {
            "title": "Orange 欧洲十天前常规资费调整公告",
            "published_at": f"{d_old}T09:00:00Z",
            "published_date": d_old,
            "primary_bu": "EUROPE",
            "dimensions": ["MARKET_FINANCIAL"],
            "importance": 3,
            "summary_points": ["超过7天且未被保持关注保护"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "telecoms.com",
            "original_url": "https://telecoms.com/old-unprotected-2",
        },
        _unit_vec(4),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    r_old_prot = archive.ingest_event(
        {
            "title": "ARCEP 法国2G退网关键合规节点十天前通告",
            "published_at": f"{d_old}T10:00:00Z",
            "published_date": d_old,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 5,
            "summary_points": ["超过7天但关联热点点击了保持关注"],
            "source_channel": "PARTNER",
            "source_name": "arcep.fr",
            "original_url": "https://arcep.fr/old-protected-3",
        },
        _unit_vec(8),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    archive.rebuild_active_feed(reference_date=today)
    eid_recent = r_recent["event"]["event_id"]
    eid_old_unprot = r_old_unprot["event"]["event_id"]
    eid_old_prot = r_old_prot["event"]["event_id"]

    client = TestClient(app)

    # 2. Create Watchlist A (linked to eid_old_prot) and click '保持关注' (extend) -> MUST protect eid_old_prot!
    wl_a_res = client.post(
        "/api/watchlist",
        json={
            "title": "ARCEP 2G 退网保护测试热点",
            "primary_bu": "FRANCE",
            "keywords": ["ARCEP", "2G"],
            "linked_event_ids": [eid_old_prot],
            "auto_cluster": False,
        },
    )
    assert wl_a_res.status_code == 200
    wl_a_id = wl_a_res.json()["item"]["id"]
    ext = client.patch(f"/api/watchlist/{wl_a_id}/extend", json={"days": 7})
    assert ext.status_code == 200
    assert ext.json()["item"]["extended_count"] == 1

    # 3. Create Watchlist B (linked to eid_recent) and test '取消关注' -> removes from hotspot panel without archiving event
    wl_b_res = client.post(
        "/api/watchlist",
        json={
            "title": "临时测试取消关注热点",
            "primary_bu": "OB",
            "keywords": ["Bleu"],
            "linked_event_ids": [eid_recent],
            "auto_cluster": False,
        },
    )
    wl_b_id = wl_b_res.json()["item"]["id"]
    unf = client.post(f"/api/watchlist/{wl_b_id}/unfollow")
    assert unf.status_code == 200
    assert unf.json()["item"]["status"] == "ARCHIVED"
    assert unf.json()["item"]["archive_reason"] == "UNFOLLOWED"
    feed_after_unf, _ = archive.load_active_feed()
    assert any(e["event_id"] == eid_recent for e in feed_after_unf["events"])
    recent_ev = next(e for e in feed_after_unf["events"] if e["event_id"] == eid_recent)
    assert wl_b_id not in (recent_ev.get("watchlist_ids") or [])

    # 4. Run 7-day auto-archive sweep -> archives eid_old_unprot, KEEPS eid_recent (<=7d) and eid_old_prot ('保持关注' protected)!
    sweep = client.post("/api/archive/auto-sweep", json={"auto_archive_days": 7})
    assert sweep.status_code == 200
    sdata = sweep.json()
    assert eid_old_unprot in sdata["archived_event_ids"]
    assert eid_old_prot not in sdata["archived_event_ids"]
    assert eid_recent not in sdata["archived_event_ids"]
    assert sdata["protected_events_count"] >= 1

    feed_after_sweep, _ = archive.load_active_feed()
    active_ids = {e["event_id"] for e in feed_after_sweep["events"]}
    assert eid_old_unprot not in active_ids
    assert eid_recent in active_ids
    assert eid_old_prot in active_ids

    # 5. Manual archive on eid_old_prot (which is linked to Watchlist A):
    #    - Without confirmation -> 409 Conflict with linked_watchlists details
    conflict = client.post(f"/api/events/{eid_old_prot}/archive", json={"confirmed": False})
    assert conflict.status_code == 409
    assert any(w["id"] == wl_a_id for w in conflict.json()["detail"]["linked_watchlists"])

    #    - With confirmation -> archives eid_old_prot AND synchronously removes Watchlist A from hotspot area!
    manual = client.post(
        f"/api/events/{eid_old_prot}/archive",
        json={"confirmed": True, "remove_linked_watchlists": True},
    )
    assert manual.status_code == 200
    mdata = manual.json()
    assert mdata["archived_event_id"] == eid_old_prot
    assert any(w["id"] == wl_a_id for w in mdata["removed_watchlists"])

    dash_final = client.get("/api/dashboard").json()
    active_final_ids = {e["event_id"] for e in dash_final["active_30d"]["events"]}
    assert eid_old_prot not in active_final_ids
    front_wl_ids = {w["id"] for w in dash_final["watchlist_groups"]["front_screen"]}
    assert wl_a_id not in front_wl_ids
    # Historical DuckDB query MUST still retain the manually & auto-archived events!
    q_hist = client.post("/api/archive/query", json={"bu": "ALL", "limit": 50}).json()
    hist_ids = {e["event_id"] for e in q_hist["events"]}
    assert eid_old_prot in hist_ids
    assert eid_old_unprot in hist_ids


# ---------------------------------------------------------------------------
# 13. Scoped Refresh Enforcement, Duration Estimation & >2 Min Guard
# ---------------------------------------------------------------------------


def test_scoped_refresh_estimate_and_guards(isolated_settings: Settings) -> None:
    llm = DeterministicStubLLM()
    llm.has_gemini_key = True  # simulate realistic enrichment latency in estimator
    app = create_app(settings=isolated_settings, llm_client=llm)
    client = TestClient(app)

    # 1. Unselected global refresh MUST be rejected (estimate valid_scope=False, /api/refresh 400)
    est_none = client.post("/api/refresh/estimate", json={"bu": "ALL"})
    assert est_none.status_code == 200
    assert est_none.json()["valid_scope"] is False

    ref_none = client.post("/api/refresh", json={"bu": "ALL"})
    assert ref_none.status_code == 400

    # 2. Single Watchlist card scope -> fast (<120s) and allowed directly
    dash = client.get("/api/dashboard").json()
    wl_pool = (
        dash["watchlist_groups"]["front_screen"]
        or dash["watchlist_groups"]["expired_sink"]
        or dash["watchlist"]
    )
    wl_id = wl_pool[0]["id"]
    est_wl = client.post("/api/refresh/estimate", json={"watchlist_id": wl_id})
    assert est_wl.status_code == 200
    ew = est_wl.json()
    assert ew["valid_scope"] is True
    assert ew["scope_type"] == "watchlist"
    assert ew["exceeds_limit"] is False
    assert ew["estimated_seconds"] <= 120

    ref_wl = client.post("/api/refresh", json={"watchlist_id": wl_id, "skip_search": True})
    assert ref_wl.status_code == 200
    assert ref_wl.json()["scope_type"] == "watchlist"

    # 3. Filtered subset scope (keyword + source) -> fast (<120s) and executes strictly as filtered_subset
    est_sub = client.post(
        "/api/refresh/estimate",
        json={"bu": "ALL", "keyword": "Mistral", "source_name": "orange-business.com", "matched_count": 3},
    )
    assert est_sub.status_code == 200
    es = est_sub.json()
    assert es["valid_scope"] is True
    assert es["scope_type"] == "filtered_subset"
    assert es["exceeds_limit"] is False

    ref_sub = client.post(
        "/api/refresh",
        json={"bu": "ALL", "keyword": "Mistral", "source_name": "orange-business.com", "skip_search": True},
    )
    assert ref_sub.status_code == 200
    assert ref_sub.json()["scope_type"] == "filtered_subset"

    # 4. Broad BU scope (>120s) -> exceeds_limit=True, returns 409 without confirmed_over_limit, 200 with confirmation
    est_bu = client.post("/api/refresh/estimate", json={"bu": "EUROPE"})
    assert est_bu.status_code == 200
    eb = est_bu.json()
    assert eb["valid_scope"] is True
    assert eb["scope_type"] == "bu"
    assert eb["exceeds_limit"] is True
    assert eb["estimated_seconds"] > 120
    assert eb["fast_mode_estimated_seconds"] < eb["estimated_seconds"]
    assert len(eb["narrowing_suggestions"]) >= 2

    ref_bu_unconfirmed = client.post("/api/refresh", json={"bu": "EUROPE"})
    assert ref_bu_unconfirmed.status_code == 409
    assert "estimate" in ref_bu_unconfirmed.json()["detail"]

    ref_bu_confirmed = client.post(
        "/api/refresh",
        json={"bu": "EUROPE", "confirmed_over_limit": True, "fast_mode": True, "skip_search": True, "skip_rss": True},
    )
    assert ref_bu_confirmed.status_code == 200
    assert ref_bu_confirmed.json()["scope_type"] == "bu"


# ---------------------------------------------------------------------------
# 14. Batch Manual Archive Directly Removes Affected Watchlists
# ---------------------------------------------------------------------------


def test_batch_manual_archive_removes_linked_watchlists_directly(isolated_settings: Settings) -> None:
    llm = DeterministicStubLLM()
    app = create_app(settings=isolated_settings, llm_client=llm)
    archive: ArchiveEngine = app.state.archive
    today = date.today()
    d_today = today.isoformat()

    r1 = archive.ingest_event(
        {
            "title": "Orange Business 批量归档测试事件 A",
            "published_at": f"{d_today}T09:00:00Z",
            "published_date": d_today,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["事件A"],
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://orange-business.com/batch-arc-a",
        },
        _unit_vec(2),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    r2 = archive.ingest_event(
        {
            "title": "Orange France 批量归档测试事件 B",
            "published_at": f"{d_today}T10:00:00Z",
            "published_date": d_today,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["事件B"],
            "source_channel": "PARTNER",
            "source_name": "arcep.fr",
            "original_url": "https://arcep.fr/batch-arc-b",
        },
        _unit_vec(5),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    r3 = archive.ingest_event(
        {
            "title": "OMEA 保留活跃事件 C",
            "published_at": f"{d_today}T11:00:00Z",
            "published_date": d_today,
            "primary_bu": "OMEA",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["事件C保留"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/batch-arc-c",
        },
        _unit_vec(9),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    archive.rebuild_active_feed(reference_date=today)
    e1, e2, e3 = r1["event"]["event_id"], r2["event"]["event_id"], r3["event"]["event_id"]

    client = TestClient(app)

    # Empty list MUST be rejected with 400
    assert client.post("/api/events/batch-archive", json={"event_ids": []}).status_code == 400

    # Link Watchlist W1 to e1 (will be archived) and W2 to e3 (must survive)
    w1_id = client.post(
        "/api/watchlist",
        json={"title": "将随批量归档移除的热点 W1", "primary_bu": "OB", "keywords": ["Bleu"], "linked_event_ids": [e1], "auto_cluster": False},
    ).json()["item"]["id"]
    w2_id = client.post(
        "/api/watchlist",
        json={"title": "不受影响的保留热点 W2", "primary_bu": "OMEA", "keywords": ["Solar"], "linked_event_ids": [e3], "auto_cluster": False},
    ).json()["item"]["id"]

    # Execute batch manual archive on [e1, e2] directly (no confirmation prompt required)
    res = client.post("/api/events/batch-archive", json={"event_ids": [e1, e2]})
    assert res.status_code == 200
    body = res.json()
    assert body["archived_count"] == 2
    assert set(body["archived_event_ids"]) == {e1, e2}
    assert body["removed_watchlists_count"] == 1
    assert body["removed_watchlists"][0]["id"] == w1_id

    dash = client.get("/api/dashboard").json()
    active_ids = {e["event_id"] for e in dash["active_30d"]["events"]}
    assert active_ids == {e3}
    front_wl_ids = {w["id"] for w in dash["watchlist_groups"]["front_screen"]}
    assert w1_id not in front_wl_ids
    assert w2_id in front_wl_ids


# ---------------------------------------------------------------------------
# 15. Google Drive API v3 SDK, OAuth2 Token Parsing & Distributed Write Lock
# ---------------------------------------------------------------------------


def test_parse_oauth_token_payload_formats() -> None:
    from backend.storage_backend import parse_oauth_token_payload

    # 1. Standard Google authorized_user flat JSON
    flat_payload = json.dumps(
        {
            "type": "authorized_user",
            "client_id": "flat-client-id.apps.googleusercontent.com",
            "client_secret": "flat-secret",
            "refresh_token": "1//flat-refresh",
            "token": "ya29.flat-access",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )
    parsed_flat = parse_oauth_token_payload(flat_payload)
    assert parsed_flat is not None
    assert parsed_flat["client_id"] == "flat-client-id.apps.googleusercontent.com"
    assert parsed_flat["client_secret"] == "flat-secret"
    assert parsed_flat["refresh_token"] == "1//flat-refresh"
    assert parsed_flat["token"] == "ya29.flat-access"

    # 2. Antigravity plugin nested token.json format
    nested_payload = json.dumps(
        {
            "client_id": "agy-client-id.apps.googleusercontent.com",
            "client_secret": "agy-secret",
            "email": "user@example.com",
            "scopes": ["https://www.googleapis.com/auth/drive"],
            "token": {
                "access_token": "ya29.nested-access",
                "refresh_token": "1//nested-refresh",
                "token_type": "Bearer",
            },
        }
    )
    parsed_nested = parse_oauth_token_payload(nested_payload)
    assert parsed_nested is not None
    assert parsed_nested["client_id"] == "agy-client-id.apps.googleusercontent.com"
    assert parsed_nested["client_secret"] == "agy-secret"
    assert parsed_nested["refresh_token"] == "1//nested-refresh"
    assert parsed_nested["token"] == "ya29.nested-access"
    assert parsed_nested["scopes"] == ["https://www.googleapis.com/auth/drive"]

    # 3. Missing refresh_token returns None
    assert parse_oauth_token_payload(json.dumps({"client_id": "x", "client_secret": "y"})) is None


class _FakeDriveServer:
    """In-memory Drive API v3 mock supporting folders, pagination, MediaIoBaseUpload/Download, and trash."""

    def __init__(self, root_id: str = "root_drive_folder") -> None:
        self.root_id = root_id
        self.seq = 0
        self.items: dict[str, dict[str, Any]] = {
            root_id: {
                "id": root_id,
                "name": "orange-intel-hub-data",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [],
                "trashed": False,
                "data": b"",
            }
        }

    def _next_id(self) -> str:
        self.seq += 1
        return f"gd_{self.seq:05d}"

    def make_service(self) -> Any:
        server = self

        class _Exec:
            def __init__(self, result: Any) -> None:
                self._result = result

            def execute(self) -> Any:
                return self._result

        class _FakeHttpResp:
            def __init__(self, status: int, content_len: int) -> None:
                self.status = status
                self._headers = {"content-length": str(content_len)}

            def get(self, key: str, default: Any = None) -> Any:
                return self._headers.get(key.lower(), default)

            def __contains__(self, key: str) -> bool:
                return key.lower() in self._headers

            def __getitem__(self, key: str) -> str:
                return self._headers[key.lower()]

        class _FakeMediaHttp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def request(self, uri: str, method: str = "GET", *args: Any, **kwargs: Any) -> tuple[Any, bytes]:
                return _FakeHttpResp(200, len(self._data)), self._data

        class _FakeMediaRequest:
            def __init__(self, data: bytes) -> None:
                self.uri = "https://www.googleapis.com/drive/v3/files/mock?alt=media"
                self.headers: dict[str, str] = {}
                self.http = _FakeMediaHttp(data)

        class _FilesResource:
            def list(self, q: str = "", pageSize: int = 100, pageToken: str | None = None, **kwargs: Any) -> _Exec:
                import re

                parent_match = re.search(r"'([^']+)' in parents", q)
                name_match = re.search(r"name = '([^']+)'", q)
                mime_match = re.search(r"mimeType = '([^']+)'", q)
                require_untrashed = "trashed = false" in q

                matched: list[dict[str, Any]] = []
                for it in server.items.values():
                    if require_untrashed and it["trashed"]:
                        continue
                    if parent_match and parent_match.group(1) not in it["parents"]:
                        continue
                    if name_match and it["name"] != name_match.group(1):
                        continue
                    if mime_match and it["mimeType"] != mime_match.group(1):
                        continue
                    matched.append(
                        {
                            "id": it["id"],
                            "name": it["name"],
                            "mimeType": it["mimeType"],
                            "modifiedTime": "2026-12-05T12:00:00Z",
                        }
                    )

                start = int(pageToken) if pageToken else 0
                limit = min(pageSize, 2)  # Force multi-page pagination coverage even with small datasets
                page = matched[start : start + limit]
                next_tok = str(start + limit) if (start + limit) < len(matched) else None
                res: dict[str, Any] = {"files": page}
                if next_tok:
                    res["nextPageToken"] = next_tok
                return _Exec(res)

            def create(self, body: dict[str, Any], media_body: Any = None, **kwargs: Any) -> _Exec:
                fid = server._next_id()
                raw = b""
                if media_body is not None:
                    stream = getattr(media_body, "_fd", None)
                    if stream is not None:
                        stream.seek(0)
                        raw = stream.read()
                server.items[fid] = {
                    "id": fid,
                    "name": body["name"],
                    "mimeType": body.get("mimeType") or (media_body.mimetype() if media_body else "application/octet-stream"),
                    "parents": list(body.get("parents") or []),
                    "trashed": False,
                    "data": raw,
                }
                return _Exec({"id": fid})

            def update(self, fileId: str, body: dict[str, Any] | None = None, media_body: Any = None, **kwargs: Any) -> _Exec:
                it = server.items[fileId]
                if body and "trashed" in body:
                    it["trashed"] = bool(body["trashed"])
                if media_body is not None:
                    stream = getattr(media_body, "_fd", None)
                    if stream is not None:
                        stream.seek(0)
                        it["data"] = stream.read()
                return _Exec({"id": fileId})

            def get_media(self, fileId: str, **kwargs: Any) -> _FakeMediaRequest:
                return _FakeMediaRequest(server.items[fileId]["data"])

        class _Service:
            def files(self) -> _FilesResource:
                return _FilesResource()

        return _Service()


def test_gdrive_sdk_v3_crud_and_distributed_write_lock() -> None:
    import time
    from backend.storage_backend import GDriveStorageBackend, StorageWriteLockError

    server = _FakeDriveServer(root_id="root_orange")
    client_a = GDriveStorageBackend(
        root_folder_id="root_orange",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=300.0,
    )
    client_b = GDriveStorageBackend(
        root_folder_id="root_orange",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=300.0,
    )
    assert client_a.active_transport == "sdk_v3"

    # 1. Basic CRUD + multi-page pagination (FakeDriveServer paginates at 2 items/page)
    client_a.write_json("feed/state.json", {"version": 1})
    client_a.write_text("feed/a.txt", "alpha")
    client_a.write_text("feed/b.txt", "beta")
    client_a.write_text("feed/c.txt", "gamma")
    listed_names = {e["name"] for e in client_b.list_dir("feed")}
    assert {"state.json", "a.txt", "b.txt", "c.txt"}.issubset(listed_names)
    assert client_a.delete("feed/c.txt") is True
    assert client_b.read_text("feed/c.txt") is None or client_b.invalidate_cache(clear_ids=True) is None
    assert client_b.read_text("feed/c.txt") is None

    # 2. Pre-write cache invalidation: Client A caches v1, Client B updates Drive to v2,
    #    Client A enters write_lock() -> cache purged -> reads fresh v2!
    assert client_a.read_json("feed/state.json") == {"version": 1}
    client_b.write_json("feed/state.json", {"version": 2})
    # Without lock, Client A still serves stale RAM cache
    assert client_a.read_json("feed/state.json") == {"version": 1}

    with client_a.write_lock(owner="client_a_writer", ttl_seconds=60, wait_timeout_seconds=2.0) as lk:
        assert lk["distributed"] is True
        # Inside write_lock, Client A MUST see v2 from Drive (stale RAM cache was invalidated!)
        assert client_a.read_json("feed/state.json") == {"version": 2}

        # 3. Same-thread re-entrancy works without deadlock
        with client_a.write_lock(owner="nested_call", ttl_seconds=60, wait_timeout_seconds=1.0):
            client_a.write_json("feed/state.json", {"version": 3})

        # 4. Concurrent Client B is blocked and raises StorageWriteLockError after timeout
        with pytest.raises(StorageWriteLockError) as exc_info:
            with client_b.write_lock(owner="client_b_blocked", ttl_seconds=60, wait_timeout_seconds=0.25):
                pass
        assert exc_info.value.holder is not None
        assert "client_a_writer" in str(exc_info.value.holder.get("owner", ""))

    # After Client A releases, lock file MUST be trashed and Client B acquires immediately
    active_locks = [
        it
        for it in server.items.values()
        if it["name"] in (".orange_write_lock.json", ".lock_feed_archive.json") and not it["trashed"]
    ]
    assert active_locks == []
    with client_b.write_lock(owner="client_b_after_release", ttl_seconds=60, wait_timeout_seconds=1.0):
        assert client_b.read_json("feed/state.json") == {"version": 3}

    # 5. Stale/crashed lock reaping: plant an already-expired lock file on Drive and verify auto-reap
    feed_folder_id = client_a._resolve_folder_id("feed", create=False)
    assert feed_folder_id is not None
    expired_payload = {
        "lock_id": "dead_lock_999",
        "owner": "crashed_job:123:daily",
        "acquired_epoch": time.time() - 3600,
        "expires_epoch": time.time() - 60,
        "ttl_seconds": 60,
    }
    client_a._create_lock_file_raw(feed_folder_id, expired_payload)
    with client_b.write_lock(owner="client_b_reaper", ttl_seconds=60, wait_timeout_seconds=2.0):
        assert client_b.read_json("feed/state.json") == {"version": 3}


# ---------------------------------------------------------------------------
# 16. Cloud-Synced Configs, Cloud Run Health/Auth/409 Lock & Cloud Job Runner
# ---------------------------------------------------------------------------


def test_cloud_configs_cloud_run_auth_409_and_job_runner(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    from contextlib import contextmanager
    from backend.cloud_job import run_job_task
    from backend.config_utils import (
        load_dimensions,
        load_watchlist,
        save_dimensions,
        save_watchlist,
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


def test_bu_sub_unit_taxonomy_and_refresh_review_with_extra_focus(isolated_settings: Settings) -> None:
    """Verify official 38 BU sub_units taxonomy and scoped refresh review/execution with sub_unit, custom_keywords, and extra_focus."""
    recorded_queries: list[str] = []

    class RecordingStubLLM(DeterministicStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            recorded_queries.append(query)
            return [
                SearchResult(
                    title="Orange Cyberdefense expands AI threat detection across EMEA",
                    url="https://www.orangecyberdefense.com/en/news/ai-threat-detection-2026",
                    snippet="Orange Cyberdefense unveiled AI-augmented SOC capabilities for enterprise clients in EMEA.",
                    source_name="orangecyberdefense.com",
                    published_at="2026-12-06T09:00:00Z",
                    provider="stub",
                )
            ]

    app = create_app(settings=isolated_settings, llm_client=RecordingStubLLM())
    client = TestClient(app)

    # 1. Verify /api/dashboard exposes all 38 official sub_units across 5 BUs
    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    bus = dash.json()["taxonomy"]["business_units"]
    sub_counts = {k: len(v.get("sub_units") or []) for k, v in bus.items()}
    assert sub_counts == {"GROUP": 4, "FRANCE": 3, "EUROPE": 7, "OMEA": 19, "OB": 5}

    group_codes = {s["code"] for s in bus["GROUP"]["sub_units"]}
    assert {"ORANGE_INNOVATION", "ORANGE_WHOLESALE", "TOTEM", "ORANGE_VENTURES"} == group_codes
    france_codes = {s["code"] for s in bus["FRANCE"]["sub_units"]}
    assert {"FRANCE_RETAIL", "FRANCE_PRO_PME", "ORANGE_CONCESSIONS"} == france_codes
    omea_codes = {s["code"] for s in bus["OMEA"]["sub_units"]}
    assert {"OMEA_MONEY_MAXIT", "MAURITIUS_TELECOM", "ORANGE_SENEGAL", "ORANGE_EGYPT"}.issubset(omea_codes)
    ob_codes = {s["code"] for s in bus["OB"]["sub_units"]}
    assert {"OB_FRANCE", "OB_EMEA", "OB_AMERICAS", "OB_APAC", "ORANGE_CYBERDEFENSE"} == ob_codes

    # 2. Verify /api/refresh/estimate returns reviewable keywords, semantic_intent & queries_preview for sub_unit
    est_resp = client.post(
        "/api/refresh/estimate",
        json={
            "scope_type": "sub_unit",
            "bu": "OB",
            "sub_unit": "ORANGE_CYBERDEFENSE",
        },
    )
    assert est_resp.status_code == 200
    est = est_resp.json()
    assert est["valid_scope"] is True
    assert est["scope_type"] == "sub_unit"
    assert est["sub_unit"] == "ORANGE_CYBERDEFENSE"
    assert len(est["default_keywords"]) >= 2
    assert "Orange Cyberdefense" in est["semantic_intent"]
    assert len(est["queries_preview"]) >= 1

    # 3. Verify re-preview and execution with user-edited custom_keywords + extra_focus
    est2_resp = client.post(
        "/api/refresh/estimate",
        json={
            "scope_type": "sub_unit",
            "bu": "OB",
            "sub_unit": "ORANGE_CYBERDEFENSE",
            "custom_keywords": ["Orange Cyberdefense Mistral AI"],
            "extra_focus": "NIS2 sovereign SOC expansion",
        },
    )
    assert est2_resp.status_code == 200
    est2 = est2_resp.json()
    assert est2["applied_keywords"] == ["Orange Cyberdefense Mistral AI"]
    assert "NIS2 sovereign SOC expansion" in est2["semantic_intent"]
    preview_qs = " || ".join(q["q"] for q in est2["queries_preview"])
    assert "Mistral AI" in preview_qs
    assert "NIS2 sovereign SOC expansion" in preview_qs

    run_resp = client.post(
        "/api/refresh",
        json={
            "scope_type": "sub_unit",
            "bu": "OB",
            "sub_unit": "ORANGE_CYBERDEFENSE",
            "custom_keywords": ["Orange Cyberdefense Mistral AI"],
            "extra_focus": "NIS2 sovereign SOC expansion",
            "confirmed_over_limit": True,
            "fast_mode": True,
        },
    )
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["scope_type"] == "sub_unit"
    assert run_data["sub_unit"] == "ORANGE_CYBERDEFENSE"
    assert run_data["extra_focus"] == "NIS2 sovereign SOC expansion"
    assert any("Mistral AI" in q for q in recorded_queries)
    assert any("NIS2 sovereign SOC expansion" in q for q in recorded_queries)


def test_focus_first_lookback_window_and_refresh_audit_persistence(isolated_settings: Settings) -> None:
    """Verify focus-first suppression of broad default queries, configurable lookback_days, and state.json audit persistence."""
    search_calls: list[dict[str, Any]] = []
    today = date.today()
    recent_iso = (today - timedelta(days=2)).isoformat()
    historical_iso = (today - timedelta(days=65)).isoformat()

    class FocusAuditStubLLM(DeterministicStubLLM):
        @property
        def has_gemini_key(self) -> bool:
            return False

        def embed_text(self, text: str) -> np.ndarray:
            return _unit_vec(2) if ("频谱" in text or "spectrum" in text.lower() or "UKE" in text) else _unit_vec(9)

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            if "historical-milestone" in prompt or "spectrum roadmap" in prompt.lower():
                return {
                    "is_relevant_to_orange": True,
                    "is_relevant_to_watchlist": False,
                    "is_high_signal_intelligence": True,
                    "title": "Orange Polska 公布 5G SA 3.6 GHz 频谱与 15 亿兹罗提投资路线图",
                    "primary_bu": "EUROPE",
                    "related_bus": ["GROUP"],
                    "dimensions": ["STRATEGY_TECH", "SERVICE_POLICY"],
                    "importance": 4,
                    "summary_points": [
                        "Orange Polska 向波兰监管机构 UKE 披露 5G SA 独立组网频谱部署时间表。",
                        "计划投入超过 15 亿兹罗提资本开支用于独立 5G 与 FTTH 基础设施升级。",
                        "聚焦 3.6 GHz C-band 核心城区覆盖与企业级低时延切片场景。",
                    ],
                    "strategic_significance": "明确波兰市场向 5G SA 演进的资本开支节奏与频谱路径。",
                    "future_impact": "未来 6-18 个月将推动波兰 B2B 专网与网络切片商业化。",
                    "evidence_quote": "Orange Polska detailed its 5G SA deployment schedule with UKE.",
                    "evidence_quote_zh": "Orange Polska 向 UKE 详细说明了其 5G SA 部署计划。",
                    "language": "en",
                    "published_date": historical_iso,
                    "entities": {"regulators": ["UKE"], "vendors_partners": ["Ericsson"]},
                }
            return {
                "is_relevant_to_orange": True,
                "is_relevant_to_watchlist": False,
                "is_high_signal_intelligence": True,
                "title": "Orange Polska 在华沙与克拉科夫启动 5G SA 商用首发测试",
                "primary_bu": "EUROPE",
                "related_bus": ["GROUP"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 5,
                "summary_points": [
                    "Orange Polska 联合爱立信在波兰启动 5G SA 独立组网商用首发测试。",
                    "支持云原生 5G 核心网、网络切片及 1.2 Gbps 峰值速率，首期投资 5 亿兹罗提。",
                    "率先覆盖华沙与克拉科夫核心企业与工业园区客户。",
                ],
                "strategic_significance": "标志着 Orange 欧洲子网继法国/西班牙后加速推进 5G SA 独立组网商业落地。",
                "future_impact": "预计将加速波兰企业级切片服务变现，带动竞品 Play 与 Plus 跟进。",
                "evidence_quote": "Orange Polska announced the commercial debut of 5G SA services in Poland.",
                "evidence_quote_zh": "Orange Polska 宣布在波兰正式开启 5G SA 服务商业首发。",
                "language": "en",
                "published_date": recent_iso,
                "entities": {"vendors_partners": ["Ericsson"]},
            }

        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            search_calls.append({"query": query, "days": kwargs.get("days"), "language": kwargs.get("language")})
            return [
                SearchResult(
                    title="Orange Polska launches 5G SA commercial trials across Poland",
                    url="https://newsroom.orange.pl/orange-polska-5g-sa-launch-recent",
                    snippet=(
                        "Orange Polska officially launched 5G SA standalone network trials with Ericsson core "
                        "supporting network slicing and 1.2 Gbps peak speeds across Warsaw and Krakow."
                    ),
                    source_name="newsroom.orange.pl",
                    published_at=f"{recent_iso}T08:30:00Z",
                    provider="stub",
                    raw_content=(
                        "Orange Polska announced the commercial debut of 5G SA (Standalone) services in Poland, "
                        "deploying a cloud-native 5G Core with Ericsson and targeting enterprise slicing and low-latency "
                        "industrial use cases with 500M PLN network investment across Warsaw and Krakow. "
                        "Executives highlighted that the 5G SA architecture unlocks differentiated SLA enterprise connectivity, "
                        "energy-efficient RAN automation, and sovereign network capabilities aligned with Orange Group's "
                        "Trust the Future 2026-2028 strategy and European telecom modernization benchmarks."
                    ),
                ),
                SearchResult(
                    title="Orange Polska 5G SA spectrum roadmap milestone in Q3",
                    url="https://www.lightreading.com/5g/orange-polska-5g-sa-historical-milestone",
                    snippet=(
                        "Orange Polska outlined its 5G SA standalone spectrum strategy and 3.6 GHz C-band deployment "
                        "roadmap with Polish regulator UKE."
                    ),
                    source_name="lightreading.com",
                    published_at=f"{historical_iso}T10:00:00Z",
                    provider="stub",
                    raw_content=(
                        "Two months earlier, Orange Polska detailed its 5G SA deployment schedule with Polish telecom "
                        "regulator UKE and infrastructure partners, committing over 1.5 billion PLN CapEx to standalone 5G "
                        "3.6 GHz C-band sites and nationwide FTTH expansion. The announcement emphasized spectrum efficiency, "
                        "core network virtualization, and multi-year investment discipline to sustain EBITDAaL growth across "
                        "the Polish mobile and fixed broadband market while preparing for industrial 5G slicing adoption."
                    ),
                ),
            ]

    app = create_app(settings=isolated_settings, llm_client=FocusAuditStubLLM())
    client = TestClient(app)

    # 1. Focus-first default: extra_focus WITHOUT custom_keywords suppresses broad Orange Polska defaults
    est_focus = client.post(
        "/api/refresh/estimate",
        json={
            "scope_type": "sub_unit",
            "bu": "EUROPE",
            "sub_unit": "ORANGE_POLSKA",
            "extra_focus": "5G SA launch",
            "lookback_days": 90,
        },
    )
    assert est_focus.status_code == 200
    ef = est_focus.json()
    assert ef["focus_only_mode"] is True
    assert ef["lookback_days"] == 90
    assert ef["include_default_queries"] is False
    preview_qs_focus = [q["q"] for q in ef["queries_preview"]]
    assert len(preview_qs_focus) == 1
    assert "5G SA launch" in preview_qs_focus[0]
    assert not any("Liudmila Climoc" in q or "Play" in q for q in preview_qs_focus)

    # 2. Opt-in stacking: include_default_queries=True includes broad Orange Polska defaults alongside focus
    est_stacked = client.post(
        "/api/refresh/estimate",
        json={
            "scope_type": "sub_unit",
            "bu": "EUROPE",
            "sub_unit": "ORANGE_POLSKA",
            "extra_focus": "5G SA launch",
            "lookback_days": 90,
            "include_default_queries": True,
        },
    )
    assert est_stacked.status_code == 200
    es = est_stacked.json()
    assert es["focus_only_mode"] is False
    assert es["include_default_queries"] is True
    preview_qs_stacked = [q["q"] for q in es["queries_preview"]]
    assert len(preview_qs_stacked) >= 2
    assert any("5G SA launch" in q for q in preview_qs_stacked)
    assert any("Liudmila Climoc" in q or "Play" in q for q in preview_qs_stacked)

    # 3. Execute focus-first refresh with lookback_days=90 and verify search days, added_sources & state.json audit
    run_resp = client.post(
        "/api/refresh",
        json={
            "scope_type": "sub_unit",
            "bu": "EUROPE",
            "sub_unit": "ORANGE_POLSKA",
            "extra_focus": "5G SA launch",
            "lookback_days": 90,
            "include_default_queries": False,
            "confirmed_over_limit": True,
            "fast_mode": True,
        },
    )
    assert run_resp.status_code == 200
    rdata = run_resp.json()
    assert rdata["focus_only_mode"] is True
    assert rdata["lookback_days"] == 90
    assert rdata["include_default_queries"] is False
    assert len(search_calls) == 2  # Lane A (Authority Whitelist) + Lane C (Open Web)
    assert all(c["days"] == 90 for c in search_calls)
    assert all("5G SA launch" in c["query"] for c in search_calls)
    assert not any("Liudmila Climoc" in c["query"] for c in search_calls)

    # Verify added_sources includes both the recent active hit and the >30d historical archive hit
    added = rdata["added_sources"]
    assert len(added) == 2
    by_url = {item["original_url"]: item for item in added}
    assert by_url["https://newsroom.orange.pl/orange-polska-5g-sa-launch-recent"]["in_active_30d"] is True
    assert by_url["https://www.lightreading.com/5g/orange-polska-5g-sa-historical-milestone"]["in_active_30d"] is False

    # Verify state.json persisted full audit trail
    persisted_state = app.state.archive.load_state()
    assert persisted_state["last_sub_unit"] == "ORANGE_POLSKA"
    assert persisted_state["last_extra_focus"] == "5G SA launch"
    assert persisted_state["last_lookback_days"] == 90
    assert persisted_state["last_include_default_queries"] is False
    assert any(q.startswith("[权威白名单]") and "5G SA launch" in q for q in persisted_state["last_executed_queries"])
    assert any(q == search_calls[-1]["query"] for q in persisted_state["last_executed_queries"])
    assert len(persisted_state["last_added_sources"]) == 2


def test_same_batch_dedup_and_duplicate_card_consolidation(isolated_settings: Settings) -> None:
    """Verify real-time intra-batch dedup (without rebuilding active_30d) and anchor-gated consolidation of legacy duplicates."""
    archive = ArchiveEngine(isolated_settings)
    today = date.today()
    d0 = today.isoformat()
    d2 = (today - timedelta(days=2)).isoformat()

    # Pre-seed an empty/stale active_30d.json to prove ingest_event no longer reads stale feed snapshots
    archive.rebuild_active_feed(reference_date=today)

    def _vec_with_cos(base: np.ndarray, ortho: np.ndarray, target_cos: float) -> np.ndarray:
        sin_val = float(np.sqrt(max(0.0, 1.0 - target_cos * target_cos)))
        v = target_cos * base + sin_val * ortho
        return (v / float(np.linalg.norm(v))).astype(np.float32)

    e0 = np.zeros((16,), dtype=np.float32)
    e0[0] = 1.0
    e1 = np.zeros((16,), dtype=np.float32)
    e1[1] = 1.0
    e2 = np.zeros((16,), dtype=np.float32)
    e2[2] = 1.0
    e3 = np.zeros((16,), dtype=np.float32)
    e3[3] = 1.0

    # 1. Same-batch Article 1 -> inserted
    r1 = archive.ingest_event(
        {
            "title": "Orange Polska 与 Play 签署长期双边漫游协议",
            "published_at": f"{d0}T07:40:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["双方签署长期双边国内漫游协议强化网络韧性"],
            "source_channel": "OFFICIAL",
            "source_name": "biuroprasowe.orange.pl",
            "original_url": "https://biuroprasowe.orange.pl/play-roaming-official",
            "entities": {"competitors": ["Play"]},
        },
        e0,
        reference_date=today,
    )
    assert r1["action"] == "inserted"
    eid1 = r1["event_id"]

    # 2. Same-batch Article 2 (WITHOUT calling rebuild_active_feed!) cosine=0.95 >= 0.84 -> MUST merge immediately!
    r2 = archive.ingest_event(
        {
            "title": "Play 与 Orange Polska 达成 2G/4G 国内漫游互备协议",
            "published_at": f"{d0}T07:44:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["波兰媒体报道双方互开基站提升农村与应急覆盖"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "telix.pl",
            "original_url": "https://telix.pl/play-orange-roaming-same-batch",
            "entities": {"competitors": ["Play"]},
        },
        _vec_with_cos(e0, e1, 0.95),
        reference_date=today,
    )
    assert r2["action"] == "merged"
    assert r2["event_id"] == eid1

    # 3. Same-batch Article 3: soft band cosine=0.825 + same BU + 2d gap + shared entity 'Play' -> MUST merge!
    r3 = archive.ingest_event(
        {
            "title": "波兰两大运营商 Orange 与 Play 启动应急双网漫游灾备",
            "published_at": f"{d2}T09:00:00Z",
            "published_date": d2,
            "primary_bu": "EUROPE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["紧急情况下用户可自动切入对方网络"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "rmf.fm",
            "original_url": "https://rmf.fm/play-orange-emergency-roaming",
            "entities": {"competitors": ["Play"]},
        },
        _vec_with_cos(e0, e2, 0.825),
        reference_date=today,
    )
    assert r3["action"] == "merged"
    assert r3["event_id"] == eid1
    assert len(r3["event"]["sources"]) == 3

    # 4. Distinct article below soft band (cosine=0.79 < 0.815) -> stays separate
    r4 = archive.ingest_event(
        {
            "title": "Orange Polska 公布 2027 年光纤入户资本开支指引",
            "published_at": f"{d0}T10:00:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["MARKET_FINANCIAL"],
            "importance": 3,
            "summary_points": ["聚焦 FTTH 投资与 ARPU 提升"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "parkiet.com",
            "original_url": "https://parkiet.com/orange-polska-ftth-capex",
            "entities": {"competitors": ["Play"]},
        },
        _vec_with_cos(e0, e3, 0.79),
        reference_date=today,
    )
    assert r4["action"] == "inserted"
    assert r4["event_id"] != eid1

    # 5. Legacy duplicate consolidation test: seed 2 duplicate 5G SA cards + 1 PRIVATE_LOCAL card with skip_semantic_dedup=True
    b5g = np.zeros((16,), dtype=np.float32)
    b5g[8] = 1.0
    o5g = np.zeros((16,), dtype=np.float32)
    o5g[9] = 1.0

    d_a = archive.ingest_event(
        {
            "title": "Orange Polska 技术上已准备好随时推出 5G SA 商用网络",
            "published_at": f"{d0}T12:00:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["技术团队已完成 5G SA 核心网就绪测试"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.pl",
            "original_url": "https://newsroom.orange.pl/5g-sa-ready-official",
            "entities": {"vendors_partners": ["Ericsson"]},
        },
        b5g,
        skip_semantic_dedup=True,
        reference_date=today,
    )
    d_b = archive.ingest_event(
        {
            "title": "Orange Polska：5G SA 已就绪，正等待商业场景落地",
            "published_at": f"{d0}T12:01:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["波兰媒体援引管理层表态称 5G SA 随时可启用"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "stockwatch.pl",
            "original_url": "https://stockwatch.pl/orange-polska-5g-sa-dup",
            "entities": {"vendors_partners": ["Ericsson"]},
        },
        _vec_with_cos(b5g, o5g, 0.94),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    d_priv = archive.ingest_event(
        {
            "title": "【内部独家】Orange Polska 5G SA 商用启动时间表与定价策略",
            "published_at": f"{d0}T12:02:00Z",
            "published_date": d0,
            "primary_bu": "EUROPE",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 5,
            "summary_points": ["内部独家信源，必须保留独立卡片不被公网新闻吸收"],
            "source_channel": "PRIVATE_LOCAL",
            "source_name": "本地私有信源",
            "original_url": "private://local/orange-polska-5g-sa-memo",
        },
        _vec_with_cos(b5g, o5g, 0.96),
        skip_semantic_dedup=True,
        reference_date=today,
    )
    master_id = d_a["event_id"]
    slave_id = d_b["event_id"]
    priv_id = d_priv["event_id"]

    # Attach watchlist to slave_id so we verify watchlist remapping on consolidation
    save_watchlist(
        isolated_settings,
        [
            {
                "id": "wl_5gsa_test",
                "title": "Orange Polska 5G SA 追踪",
                "primary_bu": "EUROPE",
                "status": "ACTIVE",
                "created_date": d0,
                "last_updated_date": d0,
                "observation_due_date": (today + timedelta(days=7)).isoformat(),
                "keywords": ["Orange Polska", "5G SA"],
                "linked_event_ids": [slave_id],
            }
        ],
    )

    dry = archive.consolidate_duplicate_events(months=2, dry_run=True, reference_date=today)
    assert dry["merged_cards_count"] == 1
    assert dry["merges"][0]["master_event_id"] == master_id

    real = archive.consolidate_duplicate_events(months=2, dry_run=False, reference_date=today)
    assert real["merged_cards_count"] == 1
    assert real["clusters_consolidated"] == 1

    feed_after, _ = archive.load_active_feed()
    active_ids = {e["event_id"] for e in feed_after["events"]}
    assert master_id in active_ids
    assert slave_id not in active_ids
    assert priv_id in active_ids  # PRIVATE_LOCAL strictly preserved

    master_ev = next(e for e in feed_after["events"] if e["event_id"] == master_id)
    assert len(master_ev["sources"]) == 2
    assert master_ev["synthesis_mode"] == "MULTI_SOURCE"

    # Verify url_dedup_index & watchlist were remapped from slave_id -> master_id
    dedup = archive.load_url_dedup_index()
    assert dedup[url_hash("https://stockwatch.pl/orange-polska-5g-sa-dup")]["event_id"] == master_id
    wl_after = load_watchlist(isolated_settings)
    assert wl_after[0]["linked_event_ids"] == [master_id]


def test_phase1_three_lane_authority_rerank_and_corroborating_only_gate(isolated_settings: Settings) -> None:
    """Verify Phase 1: three-lane include_domains routing, pre-fetch rerank, corroborating-only gate, and Brave locales."""
    from backend.collector import IntelCollector, evaluate_source_quality
    from backend.llm_search_client import BRAVE_LANG_MAP

    # 1. Expanded Brave locales & upgraded taxonomy policy/RSS
    for lang in ("en", "fr", "es", "pl", "ar", "ro", "nl", "sk", "de", "pt"):
        assert lang in BRAVE_LANG_MAP

    collector = IntelCollector(settings=isolated_settings, llm_client=DeterministicStubLLM())
    qp = collector.quality_policy
    assert "tier1_domains_by_bu" in qp
    assert "vendor_partner_domains" in qp
    assert "corroborating_only_domains" in qp
    fr_rss = collector.taxonomy["business_units"]["FRANCE"]["rss_seeds"]
    assert not any("alloforfait.fr" in r for r in fr_rss)
    assert any("arcep.fr" in r for r in fr_rss)

    # 2. Pre-fetch reranker places OFFICIAL/PARTNER/VENDOR/TIER1 strictly ahead of TIER3_CORROBORATING_ONLY
    today_iso = date.today().isoformat()
    raw_cands = [
        SearchResult(
            title="Orange Polska 5G SA news snippet",
            url="https://www.frandroid.com/telecom/orange-polska-5g-sa-blog",
            snippet="Consumer tech blog recap of Orange Polska 5G SA.",
            source_name="frandroid.com",
            published_at=f"{today_iso}T09:00:00Z",
            provider="tavily",
            raw_content="x" * 700,
        ),
        SearchResult(
            title="Orange Polska 5G SA network post",
            url="https://www.linkedin.com/posts/orange-polska-5g-sa",
            snippet="Short LinkedIn post.",
            source_name="linkedin.com",
            published_at=f"{today_iso}T09:00:00Z",
            provider="brave_news",
        ),
        SearchResult(
            title="Ericsson and Orange Polska validate 5G SA cloud-native core",
            url="https://www.ericsson.com/en/news/2026/12/orange-polska-5g-sa",
            snippet="Ericsson joint press release with Orange Polska on 5G SA.",
            source_name="ericsson.com",
            published_at=f"{today_iso}T08:00:00Z",
            provider="tavily_authority",
            raw_content="x" * 900,
        ),
        SearchResult(
            title="Orange Polska oficjalnie gotowe do wdrozenia 5G SA",
            url="https://biuroprasowe.orange.pl/informacje-prasowe/orange-polska-5g-sa-gotowe",
            snippet="Official Orange Polska press room announcement on 5G SA.",
            source_name="biuroprasowe.orange.pl",
            published_at=f"{today_iso}T08:30:00Z",
            provider="tavily_authority",
            raw_content="x" * 1000,
        ),
    ]
    ranked = collector._rerank_candidates(
        raw_cands,
        focus_terms=["5G SA", "Orange Polska"],
        authority_domains=collector._resolve_authority_domains("EUROPE", {"code": "ORANGE_POLSKA"}),
    )
    ranked_hosts = [sr.source_name for sr in ranked]
    assert ranked_hosts[0] == "biuroprasowe.orange.pl"
    assert ranked_hosts[1] == "ericsson.com"
    assert ranked_hosts[-1] in ("frandroid.com", "linkedin.com")

    # 3. Three-lane routing on non-fast scoped refresh (Authority + Vendor + Open Web)
    lane_calls: list[dict[str, Any]] = []

    class LaneRecordingLLM(DeterministicStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            lane_calls.append(
                {
                    "query": query,
                    "include_domains": kwargs.get("include_domains"),
                    "ensemble": kwargs.get("ensemble"),
                    "days": kwargs.get("days"),
                }
            )
            return []

    app = create_app(settings=isolated_settings, llm_client=LaneRecordingLLM())
    client = TestClient(app)
    resp = client.post(
        "/api/refresh",
        json={
            "scope_type": "sub_unit",
            "bu": "EUROPE",
            "sub_unit": "ORANGE_POLSKA",
            "extra_focus": "5G SA Ericsson core",
            "lookback_days": 30,
            "fast_mode": False,
            "confirmed_over_limit": True,
        },
    )
    assert resp.status_code == 200
    assert len(lane_calls) == 3
    # Lane A: Authority Whitelist includes Orange Polska official + local trade + UKE
    assert lane_calls[0]["include_domains"] is not None
    assert "biuroprasowe.orange.pl" in lane_calls[0]["include_domains"]
    assert "uke.gov.pl" in lane_calls[0]["include_domains"]
    assert lane_calls[0]["ensemble"] is False
    # Lane B: Vendor/Partner includes Ericsson & Nokia
    assert lane_calls[1]["include_domains"] is not None
    assert "ericsson.com" in lane_calls[1]["include_domains"]
    assert "nokia.com" in lane_calls[1]["include_domains"]
    assert lane_calls[1]["ensemble"] is False
    # Lane C: Open-Web Ensemble
    assert lane_calls[2]["include_domains"] is None
    assert lane_calls[2]["ensemble"] is True

    # 4. Corroborating-only gate: frandroid.com blocked from standalone insert, allowed to merge into existing official card
    q_corrob = evaluate_source_quality(
        url="https://www.frandroid.com/telecom/orange-france-2g-shutdown-recap",
        title="Orange France 2G shutdown recap",
        text="Orange France is completing its 2G shutdown schedule with ARCEP guidance affecting legacy handsets." * 6,
        source_name="frandroid.com",
        quality_policy=qp,
        is_watchlist_hit=False,
    )
    assert q_corrob["authority_tier"] == "TIER3_CORROBORATING_ONLY"
    assert q_corrob["corroborating_only"] is True

    archive = ArchiveEngine(isolated_settings)
    v0 = _unit_vec(5)
    # Without existing card -> skipped_corroborating_only (no standalone primary card!)
    skip_res = archive.ingest_event(
        {
            "title": "消费博客转述 Orange 法国 2G 退网进展",
            "published_at": f"{today_iso}T10:00:00Z",
            "published_date": today_iso,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["消费科技站转述 2G 退网新闻"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "frandroid.com",
            "original_url": "https://www.frandroid.com/telecom/orange-france-2g-standalone-skip",
        },
        v0,
        corroborating_only=True,
    )
    assert skip_res["action"] == "skipped_corroborating_only"

    # Insert an official card first, then ingest corroborating_only frandroid article -> MUST merge as CORROBORATING!
    off_res = archive.ingest_event(
        {
            "title": "Orange 法国官方确认本土 2G 网络全面退网完成",
            "published_at": f"{today_iso}T09:00:00Z",
            "published_date": today_iso,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 4,
            "summary_points": ["Orange 法国官方通告 2G 清频完成"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/france-2g-shutdown-official",
        },
        v0,
        corroborating_only=False,
    )
    assert off_res["action"] == "inserted"

    merge_res = archive.ingest_event(
        {
            "title": "消费博客佐证 Orange 法国 2G 退网完成",
            "published_at": f"{today_iso}T11:00:00Z",
            "published_date": today_iso,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["消费科技站补充终端用户影响细节"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "frandroid.com",
            "original_url": "https://www.frandroid.com/telecom/orange-france-2g-merge-corrob",
        },
        _unit_vec(5, jitter=0.05),
        corroborating_only=True,
    )
    assert merge_res["action"] == "merged"
    assert merge_res["event_id"] == off_res["event_id"]
    assert len(merge_res["event"]["sources"]) == 2


def test_phase15_index_page_rejection_and_orange_primary_subject_gate(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 1.5: block directory/author/press-review index URLs and competitor-only vendor/media articles."""
    from backend.collector import IntelCollector, _is_low_value_page
    from backend.config_utils import load_dimensions, today_utc

    # 1. Directory, author, paginated, tag, and press-review roundup URLs must be rejected
    blocked_cases = [
        ("https://www.nokia.com/newsroom?h=1&t=telecommunications+providers", "Nokia Newsroom"),
        ("https://www.jeuneafrique.com/auteurs/m-hajbi/page/6", "Articles par M. Hajbi"),
        (
            "https://www.arcep.fr/actualites/la-revue-de-presse/detail/n/les-titres-de-la-presse-du-7-decembre-2026.html",
            "Les titres de la presse du 7 décembre 2026",
        ),
        ("https://www.telecoms.com/tag/5g-sa/", "5G SA Tag Archive"),
        ("https://www.lightreading.com/news?page=3", "Light Reading News Page 3"),
    ]
    for bad_url, bad_title in blocked_cases:
        assert _is_low_value_page(bad_url, bad_title) is True, f"Expected index page blocked: {bad_url}"

    # Real single-article pages on those exact domains must pass
    allowed_cases = [
        (
            "https://www.nokia.com/newsroom/nokia-and-orange-france-complete-live-network-tomography-trial",
            "Nokia and Orange France complete live network tomography trial",
        ),
        (
            "https://www.arcep.fr/actualites/les-communiques-de-presse/detail/n/cuivre-orange-2026.html",
            "Arcep publie le calendrier de fermeture du cuivre d'Orange",
        ),
        (
            "https://www.jeuneafrique.com/1789012/economie-entreprises/orange-omea-henique-interview/",
            "Orange OMEA : Jérôme Hénique face aux défis de la fiscalité et de Starlink",
        ),
    ]
    for good_url, good_title in allowed_cases:
        assert _is_low_value_page(good_url, good_title) is False, f"Expected real article allowed: {good_url}"

    # 2. Competitor-only vendor/media article (Bell Canada x Nokia x Nvidia) must be rejected both pre-LLM and post-LLM
    class StubbornCompetitorLLM(DeterministicStubLLM):
        def generate_json(self, prompt: str, **kwargs: Any) -> Any:
            if "Bell Canada" in prompt:
                # Even if an LLM erroneously marks a competitor article as relevant, post-LLM gate must catch it
                return {
                    "is_relevant_to_orange": True,
                    "is_high_signal_intelligence": True,
                    "is_relevant_to_watchlist": False,
                    "title": "贝尔加拿大联手诺基亚与英伟达完成AI-RAN 5G通话测试",
                    "published_date": today_utc().isoformat(),
                    "primary_bu": "GROUP",
                    "related_bus": ["GROUP"],
                    "dimensions": ["STRATEGY_TECH"],
                    "importance": 4,
                    "summary_points": [
                        "贝尔加拿大与诺基亚及英伟达完成AI-RAN 5G外场通话",
                        "部署于加拿大商用实验网",
                        "不涉及其他欧洲运营商",
                    ],
                    "strategic_significance": "展示北美运营商AI-RAN商用进展。",
                    "future_impact": "推动北美与全球AI-RAN生态演进。",
                    "entities": {"partners": ["Nokia", "Nvidia"]},
                    "evidence_quote": "Bell Canada, Nokia and Nvidia completed an AI-RAN 5G call in Canada.",
                    "evidence_quote_zh": "贝尔加拿大、诺基亚与英伟达在加拿大完成AI-RAN 5G通话。",
                }
            return {
                "is_relevant_to_orange": True,
                "is_high_signal_intelligence": True,
                "is_relevant_to_watchlist": False,
                "title": "诺基亚与Orange France完成全球首个服务提供商网络层析成像现网测试",
                "published_date": today_utc().isoformat(),
                "primary_bu": "FRANCE",
                "related_bus": ["FRANCE"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [
                    "Orange France联手诺基亚在现网完成服务提供商网络层析成像测试",
                    "面向5G与光纤传输网实现毫秒级端到端质量感知",
                    "将于2027年逐步推广至欧洲干线网络",
                ],
                "strategic_significance": "强化Orange自智网络与低时延运维能力。",
                "future_impact": "降低核心网故障定位成本并提升企业SLA。",
                "entities": {"partners": ["Nokia"]},
                "evidence_quote": "Nokia and Orange France have completed the first live network tomography trial.",
                "evidence_quote_zh": "诺基亚与Orange France已完成全球首个现网网络层析成像测试。",
            }

    archive = ArchiveEngine(isolated_settings)
    collector = IntelCollector(isolated_settings, archive=archive, llm_client=StubbornCompetitorLLM())
    dims = load_dimensions(isolated_settings)
    today_iso = today_utc().isoformat()

    monkeypatch.setattr(
        "backend.collector.fetch_article_document",
        lambda url, fallback_text="", raw_content_hint="": {
            "text": raw_content_hint or fallback_text,
            "content_type": "html",
            "page_count": None,
        },
    )

    seen: set[str] = set()
    # Case A: Pre-LLM rejection (Bell Canada x Nokia, zero Orange mention in lead)
    res_pre = collector._process_candidate(
        title="Bell Canada, Nokia and Nvidia complete AI-RAN 5G call",
        url="https://www.nokia.com/newsroom/bell-canada-nokia-nvidia-ai-ran-5g-call",
        snippet="Bell Canada partners with Nokia and Nvidia for AI-RAN testing in North America.",
        source_name="nokia.com",
        published_at=f"{today_iso}T08:00:00Z",
        hint_bu="GROUP",
        dimensions=dims,
        dedup_seen_hashes=seen,
        raw_content_hint=(
            "Bell Canada, Nokia and Nvidia completed a live AI-RAN 5G call in Canada using GPU-accelerated RAN nodes. "
            "The multi-vendor deployment targets enterprise workloads across Toronto and Montreal in 2026-2027. "
            * 10
        ),
    )
    assert res_pre is None

    # Case B: Post-LLM rejection (Orange only mentioned in sidebar footer of Bell Canada article, LLM mistakenly returns True)
    res_post = collector._process_candidate(
        title="Bell Canada and Nokia test AI-RAN 5G with Nvidia",
        url="https://www.telecoms.com/5g-6g/bell-canada-nokia-nvidia-ai-ran-test-2026",
        snippet="Bell Canada and Nokia validate AI-RAN 5G in Canada. Related links: Orange.",
        source_name="telecoms.com",
        published_at=f"{today_iso}T09:00:00Z",
        hint_bu="GROUP",
        dimensions=dims,
        dedup_seen_hashes=seen,
        raw_content_hint=(
            "Bell Canada, Nokia and Nvidia completed an AI-RAN 5G call in Canada. "
            "Related sidebar tag: Orange. " * 12
        ),
    )
    assert res_post is None

    # Case C: Genuine Orange France x Nokia live trial MUST be accepted!
    res_ok = collector._process_candidate(
        title="Nokia and Orange France complete first live network tomography trial",
        url="https://www.nokia.com/newsroom/nokia-and-orange-france-live-network-tomography-trial",
        snippet="Nokia and Orange France announced the industry's first live service provider network tomography trial.",
        source_name="nokia.com",
        published_at=f"{today_iso}T10:00:00Z",
        hint_bu="FRANCE",
        dimensions=dims,
        dedup_seen_hashes=seen,
        raw_content_hint=(
            "Nokia and Orange France have completed the industry's first live service provider network tomography trial "
            "across Orange France's commercial IP transport backbone, achieving sub-millisecond telemetry visibility "
            "under Trust the Future 2026-2028 CapEx optimization targets. " * 10
        ),
    )
    assert res_ok is not None
    assert res_ok["action"] == "inserted"
    assert "Orange" in res_ok["event"]["title"]


def test_phase15_runtime_budget_guardrail_graceful_finalization(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 1.5: HTTP runtime budget guardrail stops before timeout, persists ingested items, and releases write lock."""
    import time as _time
    from backend.collector import IntelCollector
    from backend.config_utils import today_utc
    from backend.llm_search_client import SearchResult

    today_iso = today_utc().isoformat()

    class BudgetTestLLM(DeterministicStubLLM):
        def generate_json(self, prompt: str, **kwargs: Any) -> Any:
            return {
                "is_relevant_to_orange": True,
                "is_high_signal_intelligence": True,
                "is_relevant_to_watchlist": True,
                "title": "Orange France 主权云 Bleu 里程碑更新",
                "published_date": today_iso,
                "primary_bu": "FRANCE",
                "related_bus": ["FRANCE"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [
                    "Orange France 与 Bleu 推进法国主权云节点建设",
                    "面向法国公共部门提供 SecNumCloud 合规云能力",
                    "匹配 Trust the Future 2026-2028 CapEx 指引",
                ],
                "strategic_significance": "强化 Orange 法国主权云护城河。",
                "future_impact": "推动政企高毛利云收入增长。",
                "entities": {"partners": ["Bleu"]},
                "evidence_quote": "Orange France announced sovereign cloud milestone with Bleu.",
                "evidence_quote_zh": "Orange France 宣布与 Bleu 达成主权云里程碑。",
            }

        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            return [
                SearchResult(
                    title=f"Orange France sovereign cloud milestone #{idx}",
                    url=f"https://newsroom.orange.com/france-sovereign-cloud-milestone-{idx}",
                    snippet="Orange France and Bleu expand sovereign cloud infrastructure for regulated sectors.",
                    source_name="newsroom.orange.com",
                    published_at=f"{today_iso}T08:0{idx}:00Z",
                    provider="tavily_authority",
                    raw_content=(
                        f"Orange France announced sovereign cloud milestone #{idx} with Bleu and CapEx guidance "
                        f"for French public sector workloads under Trust the Future 2026-2028. " * 12
                    ),
                )
                for idx in range(1, 5)
            ]

    archive = ArchiveEngine(isolated_settings)
    collector = IntelCollector(isolated_settings, archive=archive, llm_client=BudgetTestLLM())

    monkeypatch.setattr(
        "backend.collector.fetch_article_document",
        lambda url, fallback_text="", raw_content_hint="": {
            "text": raw_content_hint or fallback_text,
            "content_type": "html",
            "page_count": None,
        },
    )

    orig_process = collector._process_candidate
    call_count = {"n": 0}

    def _slow_process(**kwargs: Any) -> dict[str, Any] | None:
        call_count["n"] += 1
        _time.sleep(0.08)
        return orig_process(**kwargs)

    monkeypatch.setattr(collector, "_process_candidate", _slow_process)

    # Tight budget (0.09s) -> processes at most 1 candidate, skips tail heavy resynthesis, persists feed & releases lock
    res = collector.run_daily(
        bu_filter="FRANCE",
        skip_rss=True,
        enable_followup=True,
        max_candidates_per_bu=4,
        max_runtime_seconds=0.09,
        noise_cosine_threshold=0.0,
    )
    assert res["status"] == "ok"
    assert res["budget_exhausted"] is True
    assert call_count["n"] < 4
    assert res["new_events_count"] >= 1
    assert res["total_active_30d"] >= 1

    # Write lock MUST be cleanly released (immediately acquirable again without contention)
    with archive.storage.write_lock(owner="test.verify_released", ttl_seconds=30, wait_timeout_seconds=1.0):
        pass


def test_serpapi_surgical_routing_and_monthly_budget_protection(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SerpApi: surgical routing (1/BU/day), Google News/Web params, monthly 240 cap, and 429 fallback."""
    from dataclasses import replace as dc_replace
    from backend.collector import IntelCollector
    from backend.llm_search_client import LLMSearchClient, SearchResult

    serp_settings = dc_replace(
        isolated_settings,
        tavily_api_key="tvly-stub",
        brave_search_api_key="",
        serpapi_api_key="serp-test-key",
        serpapi_monthly_budget=2,
    )
    client = LLMSearchClient(serp_settings)
    assert client.search_provider_name == "tavily+serpapi"
    assert client.can_use_serpapi() is True

    captured_calls: list[dict[str, Any]] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict[str, Any]:
            return self._payload

    def fake_get(url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> FakeResp:
        captured_calls.append({"url": url, "params": dict(params or {})})
        if (params or {}).get("tbm") == "nws":
            return FakeResp(
                200,
                {
                    "search_metadata": {"cached": False},
                    "news_results": [
                        {
                            "title": "Orange Polska uruchamia 5G SA w Polsce",
                            "link": "https://www.telepolis.pl/wiadomosci/taryfy-promocje-uslugi/orange-polska-5g-sa",
                            "snippet": "Orange Polska jako pierwszy operator wdraża 5G Standalone.",
                            "source": "Telepolis.pl",
                            "iso_date": "2026-12-07T08:00:00Z",
                        }
                    ],
                },
            )
        return FakeResp(
            200,
            {
                "search_metadata": {"cached": False},
                "organic_results": [
                    {
                        "title": "Orange Polska 5G SA 2026 Press Release",
                        "link": "https://biuroprasowe.orange.pl/informacje-prasowe/orange-polska-5g-sa-2026/",
                        "snippet": "Official Orange Polska 5G SA commercial launch.",
                    }
                ],
            },
        )

    monkeypatch.setattr(client._http, "get", fake_get)
    monkeypatch.setattr(
        client,
        "_safe_tavily",
        lambda q, **kw: [
            SearchResult(
                title="Tavily Orange Polska 5G",
                url="https://www.lightreading.com/5g/orange-polska-5g-sa-launch",
                snippet="Light Reading coverage of Orange Polska 5G SA.",
                source_name="lightreading.com",
                provider="tavily",
                raw_content="Full article content from Tavily.",
            )
        ],
    )

    # 1. use_serpapi=False MUST consume 0 SerpApi credits
    res_no_serp = client.web_search("Orange Polska 5G", days=7, language="pl", use_serpapi=False)
    assert len(captured_calls) == 0
    assert len(res_no_serp) == 1 and res_no_serp[0].provider == "tavily"

    # 2. use_serpapi=True with days=7 & language='pl' -> Google News (tbm=nws, hl=pl, gl=pl, tbs=qdr:w) merged with Tavily
    res_news = client.web_search("Orange Polska 5G SA", days=7, language="pl", use_serpapi=True)
    assert len(captured_calls) == 1
    p0 = captured_calls[0]["params"]
    assert p0["engine"] == "google"
    assert p0["tbm"] == "nws"
    assert p0["hl"] == "pl" and p0["gl"] == "pl"
    assert p0["tbs"] == "qdr:w"
    assert any("telepolis.pl" in r.url for r in res_news)
    assert any("lightreading.com" in r.url for r in res_news)
    assert client.get_serpapi_usage()["count"] == 1

    # 3. use_serpapi=True with days=180 -> Google Organic (no tbm, tbs=qdr:y), hits monthly budget=2
    res_hist = client.web_search("Orange Polska 5G SA", days=180, language="pl", use_serpapi=True)
    assert len(captured_calls) == 2
    p1 = captured_calls[1]["params"]
    assert "tbm" not in p1
    assert p1["tbs"] == "qdr:y"
    assert any("biuroprasowe.orange.pl" in r.url for r in res_hist)
    assert client.get_serpapi_usage()["count"] == 2
    assert client.can_use_serpapi() is False

    # 4. Subsequent call MUST skip SerpApi and seamlessly fall back to Tavily
    res_capped = client.web_search("Orange France 5G", days=7, language="fr", use_serpapi=True)
    assert len(captured_calls) == 2  # unchanged!
    assert len(res_capped) == 1 and res_capped[0].provider == "tavily"

    # 5. Surgical routing in run_daily(bu_filter="EUROPE"): strictly 1 query gets use_serpapi=True
    serp_flags: list[bool] = []

    class SpySearchLLM(DeterministicStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            if kwargs.get("ensemble") and not kwargs.get("include_domains"):
                serp_flags.append(bool(kwargs.get("use_serpapi", False)))
            return []

    archive = ArchiveEngine(isolated_settings)
    collector = IntelCollector(isolated_settings, archive=archive, llm_client=SpySearchLLM())
    collector.run_daily(bu_filter="EUROPE", skip_rss=True, enable_followup=False)
    # Watchlist queries use use_serpapi=False; EUROPE Lane C has 3 atomic queries and exactly 1 has use_serpapi=True
    assert serp_flags.count(True) == 1


def test_scoped_resynthesize_targets_only_touched_events_within_cap(isolated_settings: Settings) -> None:
    """Manual scoped refresh deep re-synthesis must only process touched events (max 2), leaving backlog for daily Job."""
    from backend.collector import IntelCollector
    from backend.config_utils import today_utc

    today_iso = today_utc().isoformat()
    archive = ArchiveEngine(isolated_settings)

    def _insert_multi_source(seed_idx: int, title: str, slug: str) -> str:
        vec = _unit_vec(seed_idx)
        r1 = archive.ingest_event(
            {
                "title": title,
                "published_at": f"{today_iso}T08:00:00Z",
                "published_date": today_iso,
                "primary_bu": "EUROPE",
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [f"{title} 要点 1"],
                "source_channel": "OFFICIAL",
                "source_name": "newsroom.orange.pl",
                "original_url": f"https://biuroprasowe.orange.pl/{slug}-official",
            },
            vec,
        )
        r2 = archive.ingest_event(
            {
                "title": f"{title} 媒体印证",
                "published_at": f"{today_iso}T09:00:00Z",
                "published_date": today_iso,
                "primary_bu": "EUROPE",
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [f"{title} 媒体补充"],
                "source_channel": "MAINSTREAM_MEDIA",
                "source_name": "tabletowo.pl",
                "original_url": f"https://www.tabletowo.pl/{slug}-press",
            },
            _unit_vec(seed_idx, jitter=0.04),
        )
        assert r2["action"] == "merged"
        return r1["event_id"]

    eid_touched = _insert_multi_source(2, "Orange Polska 5G SA 商用", "orange-polska-5g-sa")
    eid_backlog_1 = _insert_multi_source(8, "Orange Romania 光纤合资", "orange-romania-fiber")
    eid_backlog_2 = _insert_multi_source(14, "Orange Belgium 频谱续约", "orange-belgium-spectrum")

    deep_calls: list[str] = []

    class DeepSpyLLM(DeterministicStubLLM):
        @property
        def has_gemini_key(self) -> bool:
            return True

        def generate_json(self, prompt: str, **kwargs: Any) -> Any:
            deep_calls.append(prompt)
            return {
                "title_zh": "Orange Polska 5G SA 商用深度综合",
                "summary_points_zh": ["要点1", "要点2", "要点3"],
                "strategic_significance": "强化波兰 5G SA 领先优势与低频覆盖协同。",
                "future_impact": "加速 B2B 专网与企业切片收入兑现。",
                "cross_source_synthesis": "官方通告与波兰本地媒体相互印证。",
                "importance": 4,
                "info_density_score": 88,
            }

    collector = IntelCollector(isolated_settings, archive=archive, llm_client=DeepSpyLLM())
    res = collector.cross_link_and_resynthesize(
        months=1,
        consolidate=False,
        max_resynthesize_per_run=2,
        target_event_ids={eid_touched},
    )
    assert res["resynthesized_events"] == 1
    assert len(deep_calls) == 1
    assert "Orange Polska 5G SA" in deep_calls[0]

    # Untouched backlog cards remain queued for the next daily Cloud Run Job
    feed, _ = archive.load_active_feed()
    by_id = {e["event_id"]: e for e in feed["events"]}
    assert not by_id[eid_touched].get("needs_multisource_resynthesis")
    assert by_id[eid_touched].get("cross_source_synthesis")
    assert not by_id[eid_backlog_1].get("cross_source_synthesis")
    assert not by_id[eid_backlog_2].get("cross_source_synthesis")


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


def test_tiered_auto_archive_retention_high_importance_30d_vs_standard_7d(isolated_settings: Settings) -> None:
    """Option B tiered retention: ★1-3 auto-archive >7d, ★4-5 retain full 30d (0-14d ACTIVE, 15-30d COOLING)."""
    from backend.config_utils import today_utc

    ref = today_utc()
    d_10 = (ref - timedelta(days=10)).isoformat()
    d_20 = (ref - timedelta(days=20)).isoformat()
    d_35 = (ref - timedelta(days=35)).isoformat()

    archive = ArchiveEngine(isolated_settings)
    e_std_10 = archive.ingest_event(
        {
            "title": "常规三星期动向（10天前）",
            "published_at": f"{d_10}T08:00:00Z",
            "published_date": d_10,
            "primary_bu": "FRANCE",
            "dimensions": ["MARKET_FINANCIAL"],
            "importance": 3,
            "summary_points": ["常规动态，满7天应自动归档"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "telecoms.com",
            "original_url": "https://telecoms.com/std-10d-event",
        },
        _unit_vec(1),
    )["event_id"]

    e_hi_10 = archive.ingest_event(
        {
            "title": "Orange 集团四星战略动态（10天前）",
            "published_at": f"{d_10}T09:00:00Z",
            "published_date": d_10,
            "primary_bu": "GROUP",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["高优四星战略卡，10天仍保留活跃区"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/hi-10d-event",
        },
        _unit_vec(6),
    )["event_id"]

    e_hi_20 = archive.ingest_event(
        {
            "title": "Orange 集团五星重大并购（20天前）",
            "published_at": f"{d_20}T10:00:00Z",
            "published_date": d_20,
            "primary_bu": "GROUP",
            "dimensions": ["MA_PARTNERSHIP"],
            "importance": 5,
            "summary_points": ["高优五星卡，20天保留于冷却区(15-30d)"],
            "source_channel": "OFFICIAL",
            "source_name": "newsroom.orange.com",
            "original_url": "https://newsroom.orange.com/hi-20d-event",
        },
        _unit_vec(12),
    )["event_id"]

    e_hi_35 = archive.ingest_event(
        {
            "title": "Orange 35天前高优历史事件",
            "published_at": f"{d_35}T10:00:00Z",
            "published_date": d_35,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["超过30天，应被移出活跃区"],
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://orange-business.com/hi-35d-event",
        },
        _unit_vec(18),
    )["event_id"]

    archive.rebuild_active_feed(reference_date=ref)
    res = archive.run_auto_archive([], reference_date=ref, auto_archive_days=7)

    # 10d ★3 standard card MUST be auto-archived; 10d ★4 & 20d ★5 MUST remain active!
    assert e_std_10 in res["archived_event_ids"]
    assert e_hi_10 not in res["archived_event_ids"]
    assert e_hi_20 not in res["archived_event_ids"]
    assert res["high_importance_protected_count"] == 2

    feed_after, _ = archive.load_active_feed()
    by_id = {e["event_id"]: e for e in feed_after["events"]}
    assert e_std_10 not in by_id
    assert e_hi_35 not in by_id
    assert by_id[e_hi_10]["heat_status"] == "ACTIVE"
    assert by_id[e_hi_20]["heat_status"] == "COOLING"


def test_gdrive_write_lock_surgical_invalidation_and_404_self_heal() -> None:
    """Verify write_lock preserves Drive ID caches & unrelated hot files, and self-heals on stale 404 IDs."""
    from backend.storage_backend import GDriveStorageBackend

    class _Counting404DriveServer(_FakeDriveServer):
        def __init__(self, root_id: str = "root_opt") -> None:
            super().__init__(root_id=root_id)
            self.list_calls = 0
            self.download_calls = 0

        def make_service(self) -> Any:
            base_svc = super().make_service()
            server = self

            class _Http404(RuntimeError):
                def __init__(self, fid: str) -> None:
                    super().__init__(f"HttpError 404: File not found: {fid}")
                    self.resp = type("_R", (), {"status": 404})()

            class _WrappedFiles:
                def list(self, *args: Any, **kwargs: Any) -> Any:
                    server.list_calls += 1
                    return base_svc.files().list(*args, **kwargs)

                def create(self, *args: Any, **kwargs: Any) -> Any:
                    return base_svc.files().create(*args, **kwargs)

                def update(self, fileId: str, *args: Any, **kwargs: Any) -> Any:
                    it = server.items.get(fileId)
                    if it is None or (it["trashed"] and not (kwargs.get("body") or {}).get("trashed")):
                        raise _Http404(fileId)
                    return base_svc.files().update(*args, fileId=fileId, **kwargs)

                def get_media(self, fileId: str, *args: Any, **kwargs: Any) -> Any:
                    server.download_calls += 1
                    it = server.items.get(fileId)
                    if it is None or it["trashed"]:
                        raise _Http404(fileId)
                    return base_svc.files().get_media(*args, fileId=fileId, **kwargs)

            class _WrappedService:
                def files(self) -> _WrappedFiles:
                    return _WrappedFiles()

            return _WrappedService()

    server = _Counting404DriveServer()
    client_a = GDriveStorageBackend(
        root_folder_id="root_opt",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=300.0,
    )
    client_b = GDriveStorageBackend(
        root_folder_id="root_opt",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=300.0,
    )

    client_a.write_json("config/watchlist.json", [{"id": "wl_1", "v": 1}])
    client_a.write_json("config/dimensions.json", [{"id": "dim_1"}])
    client_a.write_json("feed/state.json", {"ok": True})
    # Warm caches on client_a
    assert client_a.read_json("config/watchlist.json") == [{"id": "wl_1", "v": 1}]
    assert client_a.read_json("config/dimensions.json") == [{"id": "dim_1"}]

    # Client B updates watchlist.json in-place
    client_b.write_json("config/watchlist.json", [{"id": "wl_1", "v": 2}])

    # Client A acquires write_lock with surgical invalidate_paths=["config/watchlist.json"]:
    #  - MUST see v2 for watchlist.json
    #  - MUST NOT re-download unrelated config/dimensions.json
    #  - MUST keep folder/file IDs warm (zero non-lock folder re-walk lists!)
    lists_before = server.list_calls
    dls_before = server.download_calls
    with client_a.write_lock(
        owner="api.extend_watchlist",
        ttl_seconds=60,
        wait_timeout_seconds=2.0,
        invalidate_paths=["config/watchlist.json"],
    ):
        assert client_a.read_json("config/watchlist.json") == [{"id": "wl_1", "v": 2}]
        assert client_a.read_json("config/dimensions.json") == [{"id": "dim_1"}]
        client_a.write_json("config/watchlist.json", [{"id": "wl_1", "v": 3}])

    # Only 2 uncached lock-file lists + 1 download (watchlist.json); dimensions.json stayed warm!
    assert server.list_calls - lists_before == 2
    assert server.download_calls - dls_before == 1

    # 404 stale-ID self-heal: Client B deletes and recreates config/watchlist.json with a brand-new file_id
    old_fid = client_a._file_ids["config/watchlist.json"]
    assert client_b.delete("config/watchlist.json") is True
    client_b.write_json("config/watchlist.json", [{"id": "wl_1", "v": 99}])
    new_fid = client_b._file_ids["config/watchlist.json"]
    assert new_fid != old_fid

    # Client A still holds old_fid in _file_ids; force content miss -> read_bytes hits 404, self-heals, reads v99!
    client_a.invalidate_cache(clear_ids=False, paths=["config/watchlist.json"])
    assert client_a.read_json("config/watchlist.json") == [{"id": "wl_1", "v": 99}]
    assert client_a._file_ids["config/watchlist.json"] == new_fid

    # Same 404 self-heal on write_bytes when cached ID was trashed by another client
    assert client_b.delete("config/watchlist.json") is True
    client_b.write_json("config/watchlist.json", [{"id": "wl_1", "v": 100}])
    client_a.write_json("config/watchlist.json", [{"id": "wl_1", "v": 101}])
    client_b.invalidate_cache(clear_ids=False, paths=["config/watchlist.json"])
    assert client_b.read_json("config/watchlist.json") == [{"id": "wl_1", "v": 101}]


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

    # 1. All 5 standalone HTML pages and .html aliases return 200
    page_checks = [
        ("/analysis", "/analysis.html", "展开研判"),
        ("/drilldown", "/drilldown.html", "定向钻取"),
        ("/audit", "/audit.html", "信源审计"),
        ("/brief", "/brief.html", "简报"),
        ("/private", "/private.html", "私有"),
    ]
    for clean_path, html_path, marker in page_checks:
        r1 = client.get(clean_path)
        assert r1.status_code == 200, f"{clean_path} failed: {r1.status_code}"
        assert marker in r1.text
        assert "/assets/common.css" in r1.text
        assert "/assets/common.js" in r1.text
        r2 = client.get(html_path)
        assert r2.status_code == 200
        assert r2.text == r1.text

    # 2. Index page is decoupled from those 5 workbenches/modals
    idx_resp = client.get("/")
    assert idx_resp.status_code == 200
    for forbidden_id in ('id="audit-drawer"', 'id="modal-private"', 'id="modal-brief"', 'id="modal-drilldown"'):
        assert forbidden_id not in idx_resp.text

    # 3. Shared assets work and block arbitrary filenames
    css_resp = client.get("/assets/common.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]
    js_resp = client.get("/assets/common.js")
    assert js_resp.status_code == 200
    assert "javascript" in js_resp.headers["content-type"]
    assert client.get("/assets/index.html").status_code == 404

    # 4. Fast single-event detail endpoint works and 404s on missing ID
    ev_resp = client.get(f"/api/events/{eid}")
    assert ev_resp.status_code == 200
    ev_json = ev_resp.json()
    assert ev_json["event_id"] == eid
    assert ev_json["event"]["title"] == "Orange Group 独立页测试事件"
    assert isinstance(ev_json["dimensions"], list) and len(ev_json["dimensions"]) >= 1
    assert ev_json["storage_backend"] in ("local", "gdrive")
    assert client.get("/api/events/nonexistent_evt_999").status_code == 404


def test_event_adaptive_analysis_news_and_detail_modes(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify v3 analysis: keyword-phrase outlook, threshold-gated graph/list/single detail modes (no superset translation), and daily pre-generation."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.cloud_job import run_job_task
    from backend.config_utils import today_utc
    from backend.event_analysis import clear_analysis_mem_cache, pregenerate_event_analyses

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
    import backend.event_analysis as ea_mod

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


def test_same_tab_navigation_and_instant_return_wiring() -> None:
    """Verify all 5 standalone pages use same-tab navigation, BFCache/sessionStorage instant return, and v5 analysis UI rules."""
    frontend_dir = DEFAULT_BASE_DIR / "frontend"
    common_js = (frontend_dir / "common.js").read_text(encoding="utf-8")
    index_html = (frontend_dir / "index.html").read_text(encoding="utf-8")
    analysis_html = (frontend_dir / "analysis.html").read_text(encoding="utf-8")

    # common.js defaults to same-tab navigation (newTab = false) and exposes cache/back/bundle helpers
    for fn in ("openAnalysisPage", "openAuditPage", "openDrilldownPage", "openBriefPage", "openPrivatePage"):
        assert f"{fn}(" in common_js
        assert "newTab = true" not in common_js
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
    ):
        assert helper in common_js

    # index.html never passes newTab=true for standalone pages, wires boot cache + pageshow sync + bundle prefetch
    assert "openAnalysisPage(eventId, ev, false)" in index_html
    assert "openAuditPage(eventId, ev, false)" in index_html
    assert 'openDrilldownPage(eventId || "", presetSourceId || "", presetDrilldownId || "", ev, false)' in index_html
    assert "openPrivatePage(false)" in index_html
    assert "openBriefPage(" in index_html
    assert ", true)" not in "\n".join(
        ln for ln in index_html.splitlines() if "window.OIH.open" in ln
    )
    assert "bootDashboard()" in index_html
    assert 'addEventListener("pageshow"' in index_html
    assert "prefetchAnalysisBundle" in index_html
    assert "/api/analysis/bundle" in index_html
    # Main dashboard cards follow compact scanning: omit strategic significance/impact boxes and quote boxes
    assert 'class="insight-grid"' not in index_html
    assert 'class="evidence-box"' not in index_html

    # All 5 standalone pages wire OIH.goBackToDashboard for instant return
    for fname in ("analysis.html", "audit.html", "drilldown.html", "brief.html", "private.html"):
        html = (frontend_dir / fname).read_text(encoding="utf-8")
        assert "OIH.goBackToDashboard(event)" in html, f"{fname} missing OIH.goBackToDashboard(event)"

    # analysis.html v5 UI guarantees: 0ms bundle hydrate, single-call fallback, no superset translation, 对照 tab, share card
    assert "SUPERSET_TRANSLATION" not in analysis_html
    assert "一屏要点" not in analysis_html
    assert "MULTI_SOURCE_GRAPH" in analysis_html
    assert "MULTI_SOURCE_LIST" in analysis_html
    assert "SINGLE_SOURCE_DETAIL" in analysis_html
    assert "outlook-kw-pill" in analysis_html
    assert 'if (STATE.activeTab !== "news") return "";' in analysis_html
    assert "switchModeTab('detail')\">对照" in analysis_html
    assert "getCachedBundleAnalysis" in analysis_html
    assert "loadAllAnalysis" in analysis_html
    assert "每日批处理预生成" in analysis_html
    assert "📤 卡片分享" in analysis_html
    assert 'id="share-card-modal"' in analysis_html
    assert 'id="share-card-pure"' in analysis_html
    assert 'id="btn-share-screenshot"' in analysis_html
    assert "shareCardScreenshot()" in analysis_html
    assert "renderPureShareCardToPngBlob" in analysis_html
    assert "ClipboardItem" in analysis_html
    assert "resolveHeadlineQuote" in analysis_html
    assert "主源链接" in analysis_html
    # Consensus items must stack vertically so numerous confirming sources never squeeze statement text
    assert ".compare-hub-confirm-tags" not in analysis_html
    assert "flex-direction: column;" in analysis_html[analysis_html.index(".compare-hub-item {"):analysis_html.index(".compare-hub-body {")]
    assert "renderConsensusItemsHtml" in analysis_html
    assert "toggleConsensusSources" in analysis_html
    assert "compare-hub-confirm-bar" in analysis_html
    assert "confirm-src-toggle" in analysis_html
    assert "confirm-src-tag.is-extra" in analysis_html


def test_degraded_heuristic_never_persisted_and_auto_heals_with_llm(
    isolated_settings: Settings,
) -> None:
    """Verify: (1) boilerplate/nav & English snapshot lines never leak into Chinese heuristic news;
    (2) transient LLM failures never persist degraded heuristic caches or pollute the 30d bundle;
    (3) pre-existing degraded heuristic cache files auto-heal via LLM;
    (4) bounded sliding-window pregen enforces budget_seconds and still writes the bundle."""
    import time as _time
    from backend.config_utils import today_utc
    from backend.event_analysis import (
        ANALYSIS_BUNDLE_REL,
        ANALYSIS_CACHE_DIR_REL,
        ANALYSIS_SCHEMA_VERSION,
        _compute_fingerprint,
        _strip_snapshot_boilerplate,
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
                assert s is session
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
    from backend.llm_search_client import LLMSearchClient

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


def test_daily_merge_guardrails_stale_date_and_high_dup_official_only(isolated_settings: Settings) -> None:
    """Verify 1-1 (high duplication allows OFFICIAL only), 1-2 (pre-today source never merges),
    anti-bloat source cap, and earliest/latest source date span tracking on daily merge."""
    archive = ArchiveEngine(isolated_settings)
    today = date.today()
    d0 = today.isoformat()
    d1 = (today - timedelta(days=1)).isoformat()
    d3 = (today - timedelta(days=3)).isoformat()

    def _vec_with_cos(base: np.ndarray, ortho: np.ndarray, target_cos: float) -> np.ndarray:
        sin_val = float(np.sqrt(max(0.0, 1.0 - target_cos * target_cos)))
        v = target_cos * base + sin_val * ortho
        return (v / float(np.linalg.norm(v))).astype(np.float32)

    e0 = np.zeros((16,), dtype=np.float32)
    e0[0] = 1.0
    e1 = np.zeros((16,), dtype=np.float32)
    e1[1] = 1.0
    e2 = np.zeros((16,), dtype=np.float32)
    e2[2] = 1.0
    e3 = np.zeros((16,), dtype=np.float32)
    e3[3] = 1.0

    # Seed existing card from 3 days ago
    seed = archive.ingest_event(
        {
            "title": "Orange Business 发布 Sovereign AI 云安全平台",
            "title_original": "Orange Business launches Sovereign AI Cloud Security platform",
            "published_at": f"{d3}T08:00:00Z",
            "published_date": d3,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["Orange Business 面向欧洲企业推出主权 AI 云安全平台并披露托管合规路线图"],
            "evidence_quote": "Orange Business launches Sovereign AI Cloud Security platform across European enterprises.",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "lightreading.com",
            "original_url": "https://www.lightreading.com/cloud/orange-business-sovereign-ai-initial",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        e0,
        reference_date=today,
    )
    assert seed["action"] == "inserted"
    card_id = seed["event_id"]
    assert seed["event"]["earliest_source_date"] == d3
    assert seed["event"]["latest_source_date"] == d3

    # 1-2 Guardrail: Incoming source published BEFORE today (d1 < d0) MUST NOT merge during daily run
    stale_res = archive.ingest_event(
        {
            "title": "Orange Business 主权 AI 云安全平台媒体报道",
            "title_original": "Orange Business Sovereign AI Cloud Security coverage",
            "published_at": f"{d1}T15:00:00Z",
            "published_date": d1,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["补充披露客户迁移时间表与定价结构"],
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://www.orange-business.com/en/press/sovereign-ai-yesterday",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        _vec_with_cos(e0, e1, 0.93),
        reference_date=today,
        merge_min_published_date=today,
        high_dup_official_only=True,
        is_daily_refresh=True,
    )
    assert stale_res["action"] == "skipped_stale_merge"
    assert stale_res["event_id"] == card_id
    ev_after_stale = archive.find_event_by_id(card_id)
    assert ev_after_stale is not None
    assert len(ev_after_stale["sources"]) == 1

    # 1-1 Guardrail: Today's incoming NON-OFFICIAL source with high duplication (cos=0.95 >= 0.90) MUST be skipped
    dup_media_res = archive.ingest_event(
        {
            "title": "Orange Business 发布 Sovereign AI 云安全平台",
            "title_original": "Orange Business launches Sovereign AI Cloud Security platform",
            "published_at": f"{d0}T07:00:00Z",
            "published_date": d0,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 3,
            "summary_points": ["Orange Business 面向欧洲企业推出主权 AI 云安全平台并披露托管合规路线图"],
            "evidence_quote": "Orange Business launches Sovereign AI Cloud Security platform across European enterprises.",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "telecoms.com",
            "original_url": "https://www.telecoms.com/cloud/orange-business-sovereign-ai-reprint",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        _vec_with_cos(e0, e2, 0.95),
        reference_date=today,
        merge_min_published_date=today,
        high_dup_official_only=True,
        high_dup_similarity_threshold=0.90,
        is_daily_refresh=True,
    )
    assert dup_media_res["action"] == "skipped_redundant_non_official"
    assert dup_media_res["event_id"] == card_id
    ev_after_dup = archive.find_event_by_id(card_id)
    assert ev_after_dup is not None
    assert len(ev_after_dup["sources"]) == 1

    # 1-1 Official Exception + Req 3 Date Span: Today's OFFICIAL source with high duplication MUST merge & set latest_source_date=today
    dup_official_res = archive.ingest_event(
        {
            "title": "Orange Business 官方发布 Sovereign AI 云安全平台",
            "title_original": "Orange Business official release: Sovereign AI Cloud Security platform",
            "published_at": f"{d0}T08:30:00Z",
            "published_date": d0,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["Orange Business 官方正式发布主权 AI 云安全平台"],
            "evidence_quote": "Orange Business launches Sovereign AI Cloud Security platform across European enterprises.",
            "source_channel": "OFFICIAL",
            "source_name": "orange-business.com",
            "original_url": "https://www.orange-business.com/en/press/sovereign-ai-official-today",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        _vec_with_cos(e0, e3, 0.96),
        reference_date=today,
        merge_min_published_date=today,
        high_dup_official_only=True,
        high_dup_similarity_threshold=0.90,
        is_daily_refresh=True,
    )
    assert dup_official_res["action"] == "merged"
    assert dup_official_res["event_id"] == card_id
    merged_ev = dup_official_res["event"]
    assert len(merged_ev["sources"]) == 2
    assert merged_ev["earliest_source_date"] == d3
    assert merged_ev["latest_source_date"] == d0
    assert merged_ev["last_daily_source_merge_date"] == d0
    assert merged_ev["daily_refreshed_merge"] is True

    # Anti-bloat source cap: non-official blocked when cap reached (cap=2), official still permitted
    cap_res = archive.ingest_event(
        {
            "title": "市场分析师点评 Orange Business 主权 AI 商业化定价策略",
            "title_original": "Analyst note on Orange Business Sovereign AI pricing model",
            "published_at": f"{d0}T11:00:00Z",
            "published_date": d0,
            "primary_bu": "OB",
            "dimensions": ["MARKET_FINANCIAL"],
            "importance": 3,
            "summary_points": ["分析师测算未来三年 B2B 云安全 ARPU 增量"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "lesechos.fr",
            "original_url": "https://www.lesechos.fr/tech/orange-business-sovereign-ai-pricing",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        _vec_with_cos(e0, e1, 0.86),
        reference_date=today,
        merge_min_published_date=today,
        high_dup_official_only=True,
        high_dup_similarity_threshold=0.90,
        max_sources_per_card=2,
        is_daily_refresh=True,
    )
    assert cap_res["action"] == "skipped_source_cap"


def test_daily_active_cosine_noise_filter_and_tight_search_days(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Req 1 (tight 1-day search window + stale pre-filter) and Req 2 (active cosine similarity noise filter & policy API)."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.collector import IntelCollector
    import backend.collector as collector_mod

    today = date.today()
    d0 = today.isoformat()
    d5 = (today - timedelta(days=5)).isoformat()

    search_calls: list[dict[str, Any]] = []

    class _CosineFilterStubLLM(DeterministicStubLLM):
        def web_search(
            self,
            query: str,
            *,
            max_results: int = 6,
            days: int | None = 7,
            language: str | None = None,
            ensemble: bool = True,
            include_raw_content: bool = True,
            include_domains: list[str] | None = None,
            use_serpapi: bool = False,
            search_depth: str = "advanced",
        ) -> list[SearchResult]:
            search_calls.append({"query": query, "days": days, "search_depth": search_depth, "include_domains": include_domains})
            if include_domains:
                return [
                    SearchResult(
                        title="Orange France deploys 5G SA network slicing with ARCEP spectrum milestone",
                        url="https://newsroom.orange.com/orange-france-5g-sa-today-signal",
                        snippet="Orange France announced nationwide 5G SA network slicing expansion with €200M CapEx and ARCEP compliance.",
                        source_name="newsroom.orange.com",
                        published_at=f"{d0}T07:30:00Z",
                        provider="tavily_authority",
                        raw_content=(
                            "Orange France announced nationwide 5G SA network slicing deployment across 15 metro regions "
                            "with €200M CapEx investment and ARCEP regulatory clearance under Trust the Future 2026-2028."
                        ),
                    ),
                    SearchResult(
                        title="Unrelated Mediterranean citrus fruit harvest recipe festival",
                        url="https://www.random-food-blog.example/orange-citrus-recipe",
                        snippet="Sweet Valencia orange marmalade cooking tips for summer kitchen desserts.",
                        source_name="random-food-blog.example",
                        published_at=f"{d0}T06:00:00Z",
                        provider="tavily",
                        raw_content="Sweet Valencia orange marmalade recipe and citrus baking guide.",
                    ),
                    SearchResult(
                        title="Orange France old archive briefing from five days ago",
                        url="https://newsroom.orange.com/orange-france-5g-old-5-days",
                        snippet="Orange France 5G SA deployment briefing published five days ago.",
                        source_name="newsroom.orange.com",
                        published_at=f"{d5}T08:00:00Z",
                        provider="tavily_authority",
                        raw_content="Orange France 5G SA deployment briefing published five days ago.",
                    ),
                ]
            return []

        def embed_texts(self, texts: list[str]) -> np.ndarray:
            # Deterministic orthogonal-controlled embeddings:
            # Anchor (index 0) and relevant telecom signal share dim 0; noise shares dim 1 (cos = 0.10 < 0.60)
            rows = []
            for idx, txt in enumerate(texts):
                low = txt.lower()
                v = np.zeros((16,), dtype=np.float32)
                if idx == 0 or "5g sa" in low or "arcep" in low or "telecom" in low:
                    v[0] = 0.98
                    v[2] = 0.20
                else:
                    v[0] = 0.10
                    v[1] = 0.995
                v = v / float(np.linalg.norm(v))
                rows.append(v)
            return np.vstack(rows).astype(np.float32)

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "is_relevant_to_orange": True,
                "is_relevant_to_watchlist": False,
                "is_high_signal_intelligence": True,
                "title": "Orange France 加速全国 5G SA 网络切片部署并获 ARCEP 合规批复",
                "primary_bu": "FRANCE",
                "related_bus": ["FRANCE"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [
                    "Orange France 宣布在 15 个都市区推进 5G SA 网络切片部署，资本开支达 2 亿欧元。",
                    "项目获 ARCEP 频谱与合规批复，支撑 Trust the Future 2026-2028 战略。",
                ],
                "strategic_significance": "强化法国本土 5G SA 网络领先优势并加速政企差异化切片变现。",
                "future_impact": "未来 6-18 个月有望提升高价值 B2B 专网收入，关键指标为切片商用签约数。",
                "evidence_quote": "Orange France announced nationwide 5G SA network slicing deployment across 15 metro regions.",
                "evidence_quote_zh": "Orange France 宣布在 15 个都市区启动全国 5G SA 网络切片部署。",
                "language": "en",
                "published_date": d0,
                "entities": {"regulators": ["ARCEP"]},
            }

    monkeypatch.setattr(
        collector_mod,
        "fetch_article_document",
        lambda url, fallback_text="", raw_content_hint="", timeout=15.0: {
            "text": raw_content_hint or fallback_text,
            "content_type": "html",
            "page_count": 0,
        },
    )

    # Set clean state showing last run 24h ago so daily uses tightened daily_search_days=1
    archive = ArchiveEngine(isolated_settings)
    archive.save_state({"last_run_at": (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")})

    llm = _CosineFilterStubLLM()
    collector = IntelCollector(settings=isolated_settings, archive=archive, llm_client=llm)

    # Also verify PUT /api/budget/policy persists new daily cosine threshold & search days
    app = create_app(isolated_settings, llm_client=llm)
    client = TestClient(app)
    put_r = client.put(
        "/api/budget/policy",
        json={
            "batch_policy": {
                "daily_search_days": 1,
                "daily_noise_cosine_threshold": 0.60,
                "daily_block_stale_merge": True,
                "daily_high_dup_official_only": True,
                "daily_max_sources_per_card": 5,
                "daily_tavily_open_web_depth": "basic",
                "daily_vendor_lane_schedule": "off",
            }
        },
    )
    assert put_r.status_code == 200
    saved_bp = put_r.json()["policy"]["batch_policy"]
    assert saved_bp["daily_search_days"] == 1
    assert saved_bp["daily_noise_cosine_threshold"] == 0.60
    assert saved_bp["daily_block_stale_merge"] is True
    assert saved_bp["daily_high_dup_official_only"] is True

    # Run daily for FRANCE BU
    res = collector.run_daily(
        bu_filter="FRANCE",
        skip_rss=True,
        enable_followup=False,
        reference_date=today,
    )
    assert res["status"] == "ok"
    # Verify search window tightened to 1 day (NOT 7 or 14 days)
    assert search_calls, "Expected search calls for FRANCE"
    assert all(c["days"] == 1 for c in search_calls)

    stats = res["optimization_stats"]
    assert stats["search_days"] == 1
    assert stats["noise_cosine_threshold"] == 0.60
    assert stats["noise_filtered_count"] >= 1
    assert stats["stale_pre_filtered_count"] >= 1
    # Relevant signal passed, noise & stale dropped
    assert res["new_events_count"] == 1
    assert len(res["daily_inserted_event_ids"]) == 1
    assert res["daily_merged_event_ids"] == []


def test_focus_priority_inserted_merged_split_and_date_span_api(isolated_settings: Settings) -> None:
    """Verify Req 3: daily inserted/merged batch split in /api/dashboard, earliest/latest source dates,
    and frontend selectDefaultDailyFeedOrder & computeCardDateDisplay behavior via Node.js."""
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

    # Verify frontend contract assertions in Python, and execute the live Node.js probe when node is available
    html_path = Path(__file__).resolve().parent.parent / "frontend" / "index.html"
    html_text = html_path.read_text(encoding="utf-8")
    m_date = re.search(r"(function computeCardDateDisplay\([\s\S]*?)\n\n    function renderSingleEventCardHtml", html_text)
    m_order = re.search(r"(function selectDefaultDailyFeedOrder\([\s\S]*?)\n\n    function renderLiveFeed", html_text)
    assert m_date and m_order
    assert "isTodayDailyMerged" in m_date.group(1)
    assert "dailyInsertedSet" in m_order.group(1) and "dailyMergedSet" in m_order.group(1)
    assert "card-date-range" in html_text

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


def test_missed_run_merge_relaxation_vendor_lane_schedule_and_tiered_pregen(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify:
    1. 1-2 stale-merge floor smoothly relaxes up to 3 calendar days ([T-2, T]) ONLY on >30h missed runs;
    2. Vendor Lane B follows alternate_days / weekly polling schedules with missed-run recovery override;
    3. Tiered dual-tab analysis pre-generation generates News+Detail for today/★4+ cards and News-only
       for regular ★1–3 cards while still hydrating News in analysis_bundle_30d.json.
    """
    from backend.budget_manager import BudgetManager
    from backend.collector import IntelCollector
    import backend.collector as collector_mod
    from backend.event_analysis import load_analysis_bundle_30d

    # 1. Pure schedule checks for Lane B
    mon = date(2026, 12, 21)  # Monday
    tue = date(2026, 12, 22)  # Tuesday
    thu = date(2026, 12, 24)  # Thursday
    even_day = mon if (mon.toordinal() % 2 == 0) else tue
    odd_day = tue if even_day == mon else mon

    assert IntelCollector._should_run_vendor_lane("alternate_days", even_day) is True
    assert IntelCollector._should_run_vendor_lane("alternate_days", odd_day) is False
    assert IntelCollector._should_run_vendor_lane("alternate_days", odd_day, missed_run_recovery=True) is True
    assert IntelCollector._should_run_vendor_lane("weekly", mon) is True
    assert IntelCollector._should_run_vendor_lane("weekly", thu) is True
    assert IntelCollector._should_run_vendor_lane("weekly", tue) is False
    assert IntelCollector._should_run_vendor_lane("weekly", tue, missed_run_recovery=True) is True
    assert IntelCollector._should_run_vendor_lane("off", mon, missed_run_recovery=True) is False
    assert IntelCollector._should_run_vendor_lane("daily", odd_day) is True

    # 2. Missed-run (>30h) smooth relaxation of 1-2 merge window + Lane B recovery + Tiered pregen
    archive = ArchiveEngine(isolated_settings)
    today = date.today()
    d0 = today.isoformat()
    d1 = (today - timedelta(days=1)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    d4 = (today - timedelta(days=4)).isoformat()
    d5 = (today - timedelta(days=5)).isoformat()

    e0 = np.zeros((16,), dtype=np.float32)
    e0[0] = 1.0
    e1 = np.zeros((16,), dtype=np.float32)
    e1[1] = 1.0

    # Seed existing ★4 high-imp card (5 days ago) and ★2 low-imp card (5 days ago)
    high_seed = archive.ingest_event(
        {
            "title": "Orange Business 发布欧洲主权云 AI 安全框架",
            "title_original": "Orange Business European Sovereign Cloud AI Security Framework",
            "published_at": f"{d5}T08:00:00Z",
            "published_date": d5,
            "primary_bu": "OB",
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["推出面向欧洲政企的主权云安全架构"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "lightreading.com",
            "original_url": "https://www.lightreading.com/orange-business-sovereign-ai-d5",
            "entities": {"vendors_partners": ["Mistral AI"]},
        },
        e0,
        reference_date=today,
    )
    high_id = high_seed["event_id"]

    low_seed = archive.ingest_event(
        {
            "title": "Orange France 例行地区基站节能维护公告",
            "title_original": "Orange France routine regional tower energy maintenance",
            "published_at": f"{d5}T09:00:00Z",
            "published_date": d5,
            "primary_bu": "FRANCE",
            "dimensions": ["SERVICE_POLICY"],
            "importance": 2,
            "summary_points": ["例行站点节能优化维护"],
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "telecomtv.com",
            "original_url": "https://www.telecomtv.com/orange-france-tower-maint-d5",
        },
        e1,
        reference_date=today,
    )
    low_id = low_seed["event_id"]
    archive.rebuild_active_feed(reference_date=today)

    # Configure policy: alternate_days Lane B + tiered pregen enabled (★4+ dual, ★1-3 news-only)
    bm = BudgetManager(isolated_settings, storage=archive.storage, archive=archive)
    bm.save_policy(
        {
            "batch_policy": {
                "daily_search_days": 1,
                "daily_block_stale_merge": True,
                "daily_high_dup_official_only": True,
                "daily_noise_cosine_threshold": 0.50,
                "daily_vendor_lane_schedule": "alternate_days",
                "daily_pregen_tiered_enabled": True,
                "daily_pregen_detail_min_importance": 4,
            }
        }
    )

    # Simulate 52-hour missed run -> recovery_days = 3 -> merge_min_pub_date = T-2
    archive.save_state({"last_run_at": (datetime.now(timezone.utc) - timedelta(hours=52)).strftime("%Y-%m-%dT%H:%M:%SZ")})

    vendor_calls: list[dict[str, Any]] = []

    class _MissedRunStubLLM(DeterministicStubLLM):
        has_gemini_key = False

        def web_search(
            self,
            query: str,
            *,
            max_results: int = 6,
            days: int | None = 7,
            language: str | None = None,
            ensemble: bool = True,
            include_raw_content: bool = True,
            include_domains: list[str] | None = None,
            use_serpapi: bool = False,
            search_depth: str = "advanced",
        ) -> list[SearchResult]:
            inc = set(include_domains or [])
            if "ericsson.com" in inc:
                vendor_calls.append({"query": query, "days": days})
                return []
            if include_domains:
                return [
                    # Published yesterday (d1 >= d2): MUST be allowed to merge during 52h missed-run recovery!
                    SearchResult(
                        title="Orange Business official follow-up on European Sovereign Cloud AI Security",
                        url="https://www.orange-business.com/en/press/sovereign-cloud-ai-followup-d1",
                        snippet="Orange Business confirmed new enterprise sovereign cloud AI security deployments with Mistral AI.",
                        source_name="orange-business.com",
                        published_at=f"{d1}T10:00:00Z",
                        provider="tavily_authority",
                        raw_content=(
                            "Orange Business official press release confirming European Sovereign Cloud AI Security "
                            "deployments with Mistral AI and €150M enterprise contracts across France and Germany."
                        ),
                    ),
                    # Published 4 days ago (d4 < d2): MUST still be blocked even in 3-day missed-run recovery!
                    SearchResult(
                        title="Orange Business earlier recap on European Sovereign Cloud AI Security",
                        url="https://www.orange-business.com/en/press/sovereign-cloud-ai-too-old-d4",
                        snippet="Earlier recap on Orange Business sovereign cloud AI security framework.",
                        source_name="orange-business.com",
                        published_at=f"{d4}T10:00:00Z",
                        provider="tavily_authority",
                        raw_content="Earlier recap on Orange Business sovereign cloud AI security framework.",
                    ),
                ]
            return []

        def embed_texts(self, texts: list[str]) -> np.ndarray:
            return np.vstack([e0 for _ in texts]).astype(np.float32)

        def embed_text(self, text: str) -> np.ndarray:
            return e0.copy()

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "is_relevant_to_orange": True,
                "is_relevant_to_watchlist": False,
                "is_high_signal_intelligence": True,
                "title": "Orange Business 官方披露欧洲主权云 AI 安全框架签约进展",
                "primary_bu": "OB",
                "related_bus": ["OB"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": ["官方披露与 Mistral AI 合作落地 1.5 亿欧元政企合同"],
                "strategic_significance": "强化主权 AI 云安全市场领导地位。",
                "future_impact": "未来 12 个月拉动高毛利政企云合同增长。",
                "evidence_quote": "Orange Business confirmed new enterprise sovereign cloud AI security deployments.",
                "evidence_quote_zh": "Orange Business 确认新增欧洲企业主权云 AI 安全部署。",
                "language": "en",
                "published_date": d1,
                "entities": {"vendors_partners": ["Mistral AI"]},
            }

    monkeypatch.setattr(
        collector_mod,
        "fetch_article_document",
        lambda url, fallback_text="", raw_content_hint="", timeout=15.0: {
            "text": raw_content_hint or fallback_text,
            "content_type": "html",
            "page_count": 0,
        },
    )

    llm = _MissedRunStubLLM()
    collector = IntelCollector(settings=isolated_settings, archive=archive, llm_client=llm)
    res = collector.run_daily(
        bu_filter="OB",
        skip_rss=True,
        enable_followup=False,
        reference_date=today,
    )
    assert res["status"] == "ok"

    stats = res["optimization_stats"]
    assert stats["missed_run_recovery"] is True
    assert stats["merge_min_published_date"] == d2  # Smoothed to 3 calendar days [T-2, T]
    assert stats["vendor_lane_executed"] is True
    assert len(vendor_calls) >= 1  # Missed-run recovery forced Lane B execution

    # d1 official follow-up merged into high_id; d4 older article blocked
    assert res["merged_events_count"] == 1
    assert high_id in res["daily_merged_event_ids"]
    merged_high = archive.find_event_by_id(high_id)
    assert merged_high is not None
    assert len(merged_high["sources"]) == 2
    assert merged_high["earliest_source_date"] == d5
    assert merged_high["latest_source_date"] == d0  # Today's merge date highlighted

    # Verify tiered dual-tab pregen: high_id (★4 & merged today) got BOTH tabs; low_id (★2) got News ONLY!
    pregen = res["analysis_pregen"]
    assert pregen["tiered_mode"] is True
    assert pregen["full_dual_targets_count"] >= 1
    assert pregen["news_only_targets_count"] >= 1

    bundle = load_analysis_bundle_30d(archive, isolated_settings, llm, force_reload=True)
    items = bundle.get("items") or {}
    assert high_id in items
    assert low_id in items
    assert items[high_id]["analysis"]["news_ready"] is True
    assert items[high_id]["analysis"]["detail_ready"] is True
    assert items[low_id]["analysis"]["news_ready"] is True
    assert not items[low_id]["analysis"].get("detail_ready")
    assert not items[low_id]["analysis"].get("detail")


def test_archive_hybrid_recall_strict_filtering_and_edge_cases(isolated_settings: Settings) -> None:
    """Verify strict BU filtering (no GROUP/EUROPE leakage into OMEA), opt-in related_bus,
    LIKE wildcard escaping, full-text fields, date range guard, missing-column safety,
    event_id dedup, and semantic rerank fallback limit enforcement.
    """
    llm = DeterministicStubLLM()
    app = create_app(settings=isolated_settings, llm_client=llm)
    client = TestClient(app)
    archive: ArchiveEngine = app.state.archive
    rc: RetrievalClusterEngine = app.state.cluster_engine

    # 1. Seed mixed BU records where GROUP & EUROPE explicitly list OMEA in related_bus
    samples = [
        {
            "title": "OMEA 非洲低轨卫星回传与 4.5% 能效提升试点",
            "published_at": "2026-12-15T09:00:00Z",
            "published_date": "2026-12-15",
            "primary_bu": "OMEA",
            "related_bus": ["OMEA", "GROUP"],
            "dimensions": ["STRATEGY_TECH", "ECOSYSTEM_VENDOR"],
            "importance": 5,
            "summary_points": ["西非多国部署低轨卫星基站回传"],
            "strategic_significance": "强化非洲偏远地区骨干覆盖",
            "evidence_quote": "LEO satellite backhaul rollout across West Africa.",
            "evidence_quote_zh": "西非低轨卫星回传全面启动，覆盖增长 4.5%",
            "source_channel": "OFFICIAL",
            "source_name": "Orange Newsroom",
            "original_url": "https://newsroom.orange.com/omea-sat-1",
        },
        {
            "title": "OMEA 摩洛哥 Orange Money 资费与 SLA 更新",
            "published_at": "2026-12-10T09:00:00Z",
            "published_date": "2026-12-10",
            "primary_bu": "OMEA",
            "related_bus": ["OMEA"],
            "dimensions": ["SERVICE_POLICY"],
            "importance": 3,
            "summary_points": ["调整商户结算费率"],
            "evidence_quote": "Updated merchant tariff schedule.",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "Jeune Afrique",
            "original_url": "https://jeuneafrique.com/omea-om-2",
        },
        {
            "title": "Orange 集团 2026 Q3 财报上调 EBITDAaL 指引至 4.5%",
            "published_at": "2026-12-16T09:00:00Z",
            "published_date": "2026-12-16",
            "primary_bu": "GROUP",
            "related_bus": ["GROUP", "FRANCE", "EUROPE", "OMEA", "OB"],
            "dimensions": ["STRATEGY_TECH", "LEADERSHIP"],
            "importance": 5,
            "summary_points": ["集团营收增长 3.6%，中东非洲贡献核心增量"],
            "evidence_quote": "Group EBITDAaL guidance raised above 4.5%.",
            "source_channel": "OFFICIAL",
            "source_name": "Orange Newsroom",
            "original_url": "https://newsroom.orange.com/group-q3-3",
        },
        {
            "title": "Orange Netco 获 8.7 亿美元欧洲光纤融资",
            "published_at": "2026-12-14T09:00:00Z",
            "published_date": "2026-12-14",
            "primary_bu": "EUROPE",
            "related_bus": ["EUROPE", "GROUP", "OMEA"],
            "dimensions": ["STRATEGY_TECH"],
            "importance": 4,
            "summary_points": ["欧洲光纤基建与 5G_SA 加速推进"],
            "evidence_quote": "European fiber financing closed.",
            "source_channel": "MAINSTREAM_MEDIA",
            "source_name": "Reuters",
            "original_url": "https://reuters.com/europe-fiber-4",
        },
    ]
    for ev in samples:
        archive.ingest_event(ev, llm.embed_text(ev["title"]), raw_content=ev["title"], skip_semantic_dedup=True)

    # 2. Default BU=OMEA (both SQL-only & Hybrid with semantic_query) MUST return ONLY primary_bu == OMEA
    strict_res = client.post(
        "/api/archive/query",
        json={"bu": "OMEA", "semantic_query": "非洲卫星回传与集团财报"},
    )
    assert strict_res.status_code == 200
    s_data = strict_res.json()
    assert s_data["total"] == 2
    assert s_data["total_matched"] == 2
    assert s_data["truncated"] is False
    assert s_data["semantic_reranked"] is True
    assert {e["primary_bu"] for e in s_data["events"]} == {"OMEA"}
    assert "list_contains(related_bus" not in s_data["executed_sql"]
    assert "primary_bu = 'OMEA'" in s_data["executed_sql"]

    # 3. Opt-in include_related_bu=True returns primary OMEA + cross-BU GROUP & EUROPE records
    rel_res = client.post(
        "/api/archive/query",
        json={"bu": "OMEA", "include_related_bu": True},
    )
    assert rel_res.status_code == 200
    r_data = rel_res.json()
    assert r_data["total"] == 4
    assert {e["primary_bu"] for e in r_data["events"]} == {"OMEA", "GROUP", "EUROPE"}
    assert "list_contains(related_bus, 'OMEA')" in r_data["executed_sql"]

    # 4. Combined strict filters (BU + dimension + channel + date range + min_importance)
    combo = rc.query_archive(
        bu="omea",  # case-insensitive normalization check
        dimension="strategy_tech",
        source_channel="official",
        date_from="2026-12-12",
        date_to="2026-12-20",
        min_importance=4,
    )
    assert combo["total"] == 1
    assert combo["events"][0]["primary_bu"] == "OMEA"
    assert combo["events"][0]["source_channel"] == "OFFICIAL"
    assert combo["events"][0]["importance"] >= 4

    # 5. LIKE wildcard escaping ('%' and '_') + Chinese quote & strategic_significance keyword search
    pct_res = rc.query_archive(bu="OMEA", keyword="4.5%")
    assert pct_res["total"] == 1
    assert "4.5%" in pct_res["events"][0]["title"]

    # Literal '_' should NOT match arbitrary single char (e.g. '5G SA' vs '5G_SA')
    us_res = rc.query_archive(keyword="5G_SA")
    assert us_res["total"] == 1
    assert us_res["events"][0]["primary_bu"] == "EUROPE"

    # Match in strategic_significance / evidence_quote_zh
    zh_res = rc.query_archive(bu="OMEA", keyword="偏远地区骨干覆盖")
    assert zh_res["total"] == 1
    assert zh_res["events"][0]["primary_bu"] == "OMEA"

    # 6. Invalid date range (date_from > date_to) returns 0 cleanly
    bad_dates = rc.query_archive(date_from="2026-12-20", date_to="2026-12-01")
    assert bad_dates["total"] == 0
    assert bad_dates["events"] == []

    # 7. Semantic fallback when embeddings dimension mismatches: respects limit & does NOT pollute semantic_score
    orig_embed = llm.embed_text
    try:
        llm.embed_text = lambda text: np.ones(8, dtype=np.float32)  # mismatched dim vs 64-dim stored vectors
        fb_res = rc.query_archive(bu="ALL", semantic_query="非洲", limit=2)
        assert fb_res["semantic_reranked"] is False
        assert fb_res["total"] == 2
        assert fb_res["total_matched"] == 4
        assert fb_res["truncated"] is True
        assert all("semantic_score" not in ev for ev in fb_res["events"])
    finally:
        llm.embed_text = orig_embed

    # 8. Missing optional columns & duplicate event_id in a minimal JSONL file do NOT crash DuckDB
    min_dir = isolated_settings.archive_dir / "2025" / "2025-01"
    min_dir.mkdir(parents=True, exist_ok=True)
    min_rec = {
        "event_id": "evt_minimal_dup_1",
        "title": "Minimal OMEA record",
        "published_at": "2025-01-10T00:00:00Z",
        "published_date": "2025-01-10",
        "primary_bu": "OMEA",
        "importance": 4,
        "source_channel": "OFFICIAL",
        "summary": "Only minimal fields present",
    }
    # Write duplicate rows + query with watchlist_id/keyword on minimal schema
    (min_dir / "events.jsonl").write_text(
        json.dumps(min_rec) + "\n" + json.dumps(min_rec) + "\n",
        encoding="utf-8",
    )
    dedup_res = rc.query_archive(bu="OMEA", date_from="2025-01-01", date_to="2025-01-31")
    assert dedup_res["total"] == 1
    assert dedup_res["events"][0]["event_id"] == "evt_minimal_dup_1"
    wl_miss = rc.query_archive(watchlist_id="wl_nonexistent", date_from="2025-01-01", date_to="2025-01-31")
    assert wl_miss["total"] == 0

    # 9. Verify sort_by modes consistent with Live Board (date_desc / imp_desc / density_desc)
    sort_samples = [
        ("2026-11-01", "FRANCE", 3, 95, "高密度低星旧闻"),
        ("2026-11-03", "FRANCE", 5, 55, "高星中密新闻"),
        ("2026-11-05", "FRANCE", 2, 40, "最新低星低密新闻"),
    ]
    for idx, (dt_s, bu_s, imp_s, den_s, title_s) in enumerate(sort_samples):
        archive.ingest_event(
            {
                "title": title_s,
                "published_at": f"{dt_s}T08:00:00Z",
                "published_date": dt_s,
                "primary_bu": bu_s,
                "related_bus": [bu_s],
                "dimensions": ["STRATEGY_TECH"],
                "importance": imp_s,
                "info_density_score": den_s,
                "summary_points": [title_s],
                "source_channel": "OFFICIAL",
                "source_name": "Orange Newsroom",
                "original_url": f"https://newsroom.orange.com/sort-test-{idx}",
            },
            llm.embed_text(title_s),
            raw_content=title_s,
            skip_semantic_dedup=True,
        )

    r_date = client.post("/api/archive/query", json={"bu": "FRANCE", "sort_by": "date_desc"}).json()
    assert [e["published_date"] for e in r_date["events"]] == ["2026-11-05", "2026-11-03", "2026-11-01"]
    assert "ORDER BY published_at DESC" in r_date["executed_sql"]

    r_imp = client.post("/api/archive/query", json={"bu": "FRANCE", "sort_by": "imp_desc"}).json()
    assert [e["importance"] for e in r_imp["events"]] == [5, 3, 2]
    assert "ORDER BY importance DESC" in r_imp["executed_sql"]

    r_den = client.post("/api/archive/query", json={"bu": "FRANCE", "sort_by": "density_desc"}).json()
    assert [e["info_density_score"] for e in r_den["events"]] == [95, 55, 40]
    assert "ORDER BY info_density_score DESC" in r_den["executed_sql"]


def test_web_search_zero_results_no_grounding_fallback_or_duplicate_calls(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When primary search engines succeed with 0 results inside a tight window, web_search MUST NOT
    re-call the same engines or fall back to unbounded Gemini Grounding; only fall back when ALL fail."""
    from dataclasses import replace as dc_replace
    from backend.llm_search_client import LLMSearchClient, SearchResult

    cfg = dc_replace(
        isolated_settings,
        tavily_api_key="tvly-test",
        brave_search_api_key="brave-test",
        serpapi_api_key="serp-test",
        serpapi_monthly_budget=10,
    )
    client = LLMSearchClient(cfg)

    counts = {"tavily": 0, "brave": 0, "serpapi": 0, "grounding": 0}

    def empty_tavily(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["tavily"] += 1
        return []

    def empty_brave(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["brave"] += 1
        return []

    def empty_serpapi(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["serpapi"] += 1
        return []

    def fake_grounding(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["grounding"] += 1
        return [
            SearchResult(
                title="fallback.example",
                url="https://fallback.example/article",
                snippet="Fallback result",
                source_name="fallback.example",
                published_at=None,
                provider="gemini_grounding",
            )
        ]

    monkeypatch.setattr(client, "_search_tavily", empty_tavily)
    monkeypatch.setattr(client, "_search_brave", empty_brave)
    monkeypatch.setattr(client, "_search_serpapi", empty_serpapi)
    monkeypatch.setattr(client, "_search_gemini_grounding", fake_grounding)

    # 1. Parallel ensemble returns 0 results legitimately -> each called ONCE, 0 grounding fallback
    res = client.web_search("Orange France 5G", days=1, language="fr", ensemble=True, use_serpapi=True)
    assert res == []
    assert counts == {"tavily": 1, "brave": 1, "serpapi": 1, "grounding": 0}

    # 2. Single-engine (ensemble=False, use_serpapi=False) returns 0 results legitimately -> 0 grounding fallback
    counts = {"tavily": 0, "brave": 0, "serpapi": 0, "grounding": 0}
    res2 = client.web_search("Orange France 5G", days=1, language="fr", ensemble=False, use_serpapi=False)
    assert res2 == []
    assert counts["tavily"] == 1
    assert counts["brave"] == 1
    assert counts["grounding"] == 0

    # 3. Genuine outage: ALL configured primary engines raise errors -> fall back to Gemini Grounding once
    counts = {"tavily": 0, "brave": 0, "serpapi": 0, "grounding": 0}

    def fail_tavily(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["tavily"] += 1
        raise RuntimeError("tavily 503")

    def fail_brave(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["brave"] += 1
        raise RuntimeError("brave timeout")

    def fail_serpapi(*args: Any, **kwargs: Any) -> list[SearchResult]:
        counts["serpapi"] += 1
        raise RuntimeError("serpapi 429")

    monkeypatch.setattr(client, "_search_tavily", fail_tavily)
    monkeypatch.setattr(client, "_search_brave", fail_brave)
    monkeypatch.setattr(client, "_search_serpapi", fail_serpapi)

    res3 = client.web_search("Orange France 5G", days=1, language="fr", ensemble=True, use_serpapi=True)
    assert len(res3) == 1
    assert res3[0].provider == "gemini_grounding"
    assert counts == {"tavily": 1, "brave": 1, "serpapi": 1, "grounding": 1}


def test_metadata_date_extraction_and_post_fetch_post_llm_freshness_gates(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify HTML/URL/header date extraction, nested index blocking, and post-fetch + post-LLM
    freshness gates blocking stale articles on insert paths and undated grounding candidates."""
    from backend.collector import (
        IntelCollector,
        _extract_header_date_from_text,
        _is_low_value_page,
        extract_html_publication_metadata,
        extract_url_published_date,
    )
    import backend.collector as collector_mod

    # 1. Metadata date extraction (JSON-LD, meta tag, header text, URL path, nested index rejection)
    html_ld = (
        '<html><head><title>Inside Orange and Morrison JV</title>'
        '<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-07-29T09:15:00Z"}</script>'
        "</head><body><p>Body text expected to close Q1 2027.</p></body></html>"
    )
    meta_ld = extract_html_publication_metadata(html_ld, url="https://datacentremagazine.com/news/orange-morrison")
    assert meta_ld["published_date"] == "2026-07-29"

    html_meta = (
        '<html><head><meta property="article:published_time" content="2024-11-19T08:00:00+01:00" />'
        "<title>Orange Belgium 5G slicing</title></head><body><p>Article</p></body></html>"
    )
    assert extract_html_publication_metadata(html_meta)["published_date"] == "2024-11-19"
    assert extract_url_published_date("https://www.merca2.es/2026/12/23/telefonica-vodafone-2586312/") == "2026-12-23"
    assert _extract_header_date_from_text("Inside Orange and Morrison JV\nJuly 29, 2026\n3 Minutes\nBody...") == "2026-07-29"
    assert _extract_header_date_from_text("Transaction expected by Q1 2027 after regulatory review.") is None
    assert _is_low_value_page("https://www.orangecyberdefense.com/fr/insights/actualites", "Actualites") is True

    # 2. End-to-end daily freshness gates (post-fetch pre-LLM + post-LLM insert block + undated grounding block)
    today = date.today()
    d0 = today.isoformat()
    d_old_meta = (today - timedelta(days=120)).isoformat()
    d_old_llm = (today - timedelta(days=200)).isoformat()

    llm_extracted_urls: list[str] = []

    class _FreshnessStubLLM(DeterministicStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            if kwargs.get("include_domains"):
                return [
                    # A: No published_at from search API, but HTML metadata reveals 120d-old date -> dropped BEFORE LLM!
                    SearchResult(
                        title="datacentremagazine.com",
                        url="https://datacentremagazine.com/news/inside-orange-morrison-old-jv",
                        snippet="Orange and Morrison announce EUR 3bn French sovereign data centre JV targeting 400MW.",
                        source_name="datacentremagazine.com",
                        published_at=None,
                        provider="tavily",
                    ),
                    # B: No search date & no HTML meta date, but LLM extracts 200d-old date from PDF body -> dropped POST-LLM!
                    SearchResult(
                        title="orange.com",
                        url="https://www.orange.com/en/assets/document/old-mwc-pdf",
                        snippet="Orange MWC strategic blueprint covering AI and Trust the Future networks.",
                        source_name="orange.com",
                        published_at=None,
                        provider="tavily",
                    ),
                    # C: Undated gemini_grounding result (no search date, no meta date, LLM returns null) -> dropped!
                    SearchResult(
                        title="oldblog.example",
                        url="https://oldblog.example/orange-undated-grounding-article",
                        snippet="Orange France sovereign cloud and 5G SA strategic overview with €500M CapEx.",
                        source_name="oldblog.example",
                        published_at=None,
                        provider="gemini_grounding",
                    ),
                    # D: Genuine fresh article today with bare-domain title upgraded via page_title -> INSERTED!
                    SearchResult(
                        title="newsroom.orange.com",
                        url="https://newsroom.orange.com/orange-france-fresh-fiber-launch-today",
                        snippet="Orange France launches nationwide 5G SA and sovereign cloud expansion with €300M CapEx.",
                        source_name="newsroom.orange.com",
                        published_at=None,
                        provider="tavily_authority",
                    ),
                ]
            return []

        def embed_texts(self, texts: list[str]) -> np.ndarray:
            v = np.zeros((len(texts), 16), dtype=np.float32)
            v[:, 0] = 1.0
            return v

        def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            if "old-mwc-pdf" in prompt or "MWC strategic blueprint" in prompt:
                llm_extracted_urls.append("old-mwc-pdf")
                pub_out = d_old_llm
                title_zh = "Orange 公布 MWC 战略蓝图"
            elif "undated-grounding" in prompt or "undated grounding body" in prompt:
                llm_extracted_urls.append("undated-grounding")
                pub_out = None
                title_zh = "Orange 法国主权云概览"
            elif "inside-orange-morrison-old-jv" in prompt or "Morrison" in prompt:
                llm_extracted_urls.append("old-morrison")
                pub_out = None
                title_zh = "Orange 与 Morrison 数据中心合资"
            else:
                llm_extracted_urls.append("fresh-today")
                pub_out = d0
                title_zh = "Orange France 今日启动全国 5G SA 与主权云扩容计划"
            return {
                "is_relevant_to_orange": True,
                "is_relevant_to_watchlist": False,
                "is_high_signal_intelligence": True,
                "title": title_zh,
                "primary_bu": "FRANCE",
                "related_bus": ["FRANCE"],
                "dimensions": ["STRATEGY_TECH"],
                "importance": 4,
                "summary_points": [
                    "Orange France 宣布投入 3 亿欧元推进 5G SA 与主权云建设。",
                    "聚焦 Trust the Future 战略周期的核心基础设施升级。",
                ],
                "strategic_significance": "强化法国本土主权算力与 5G SA 领先优势。",
                "future_impact": "未来 6-18 个月提升政企云网收入，关注签约增速。",
                "evidence_quote": "Orange France launches nationwide 5G SA and sovereign cloud expansion with €300M CapEx.",
                "evidence_quote_zh": "Orange France 启动投资 3 亿欧元的全国 5G SA 与主权云扩容计划。",
                "language": "en",
                "published_date": pub_out,
                "entities": {"vendors_partners": ["Ericsson"]},
            }

    def fake_fetch(url: str, fallback_text: str = "", raw_content_hint: str = "", timeout: float = 15.0) -> dict[str, Any]:
        if "old-jv" in url:
            return {
                "text": "Orange and Morrison announce €3bn French data centre JV to expand capacity to 400MW under Trust the Future strategy. " * 6,
                "content_type": "html",
                "page_count": 0,
                "published_date": d_old_meta,
                "page_title": "Inside Orange and Morrison's US$3.4bn French Data Centre JV",
            }
        if "old-mwc-pdf" in url:
            return {
                "text": "Orange MWC strategic blueprint covering AI-RAN and satellite networks with €1.2bn CapEx commitment. " * 6,
                "content_type": "pdf",
                "page_count": 5,
                "published_date": None,
                "page_title": "Orange MWC Strategic Blueprint",
            }
        if "undated-grounding" in url:
            return {
                "text": "Orange France sovereign cloud undated grounding body covering 5G SA and €500M CapEx strategy. " * 6,
                "content_type": "html",
                "page_count": 0,
                "published_date": None,
                "page_title": None,
            }
        return {
            "text": "Orange France launches nationwide 5G SA and sovereign cloud expansion with €300M CapEx under Trust the Future. " * 6,
            "content_type": "html",
            "page_count": 0,
            "published_date": d0,
            "page_title": "Orange France Launches Nationwide 5G SA and Sovereign Cloud Expansion",
        }

    monkeypatch.setattr(collector_mod, "fetch_article_document", fake_fetch)

    archive = ArchiveEngine(isolated_settings)
    archive.save_state({"last_run_at": (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    collector = IntelCollector(settings=isolated_settings, archive=archive, llm_client=_FreshnessStubLLM())

    res = collector.run_daily(
        bu_filter="FRANCE",
        skip_rss=True,
        enable_followup=False,
        reference_date=today,
        daily_search_days=1,
        noise_cosine_threshold=0.0,
    )
    assert res["status"] == "ok"
    # Candidate A (old metadata date) MUST be rejected before LLM -> never passed to generate_json!
    assert "old-morrison" not in llm_extracted_urls
    # Candidate B (old LLM date) and C (undated grounding) MUST be rejected before archival!
    assert res["new_events_count"] == 1
    stats = res["optimization_stats"]
    assert stats["stale_pre_filtered_count"] >= 1
    assert stats["stale_post_filtered_count"] >= 2

    feed, _ = archive.load_active_feed(include_embeddings=False)
    assert feed["total"] == 1
    ev = feed["events"][0]
    assert ev["published_date"] == d0
    assert ev["title_original"] == "Orange France Launches Nationwide 5G SA and Sovereign Cloud Expansion"


def test_gemini_grounding_config_gate_daily_vs_interactive(
    isolated_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Gemini Grounding is configurable, disabled by default for scheduled daily runs,
    and allowed only for frontend interactive triggers unless explicitly reconfigured."""
    from dataclasses import replace as dc_replace
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from backend.collector import IntelCollector
    from backend.llm_search_client import LLMSearchClient, SearchResult

    # 1. Defaults on Settings and Budget Policy API
    assert isolated_settings.daily_allow_gemini_grounding is False
    assert isolated_settings.interactive_allow_gemini_grounding is True

    # 2. LLMSearchClient.web_search hard-blocks Gemini Grounding when allow_gemini_grounding=False
    #    even if NO primary engines are configured or ALL configured primary engines fail.
    no_primary_cfg = dc_replace(
        isolated_settings,
        tavily_api_key="",
        brave_search_api_key="",
        serpapi_api_key="",
    )
    client = LLMSearchClient(no_primary_cfg)
    grounding_calls = 0

    def fake_grounding(*args: Any, **kwargs: Any) -> list[SearchResult]:
        nonlocal grounding_calls
        grounding_calls += 1
        return [
            SearchResult(
                title="grounding.example",
                url="https://grounding.example/item",
                snippet="Grounding item",
                source_name="grounding.example",
                published_at=None,
                provider="gemini_grounding",
            )
        ]

    monkeypatch.setattr(client, "_search_gemini_grounding", fake_grounding)

    assert client.web_search("Orange 5G", days=1, allow_gemini_grounding=False) == []
    assert grounding_calls == 0

    res_ui = client.web_search("Orange 5G", days=1, allow_gemini_grounding=True)
    assert len(res_ui) == 1
    assert grounding_calls == 1

    # Also verify hard-block when all configured primary engines raise exceptions
    all_fail_cfg = dc_replace(
        isolated_settings,
        tavily_api_key="tvly-test",
        brave_search_api_key="brave-test",
    )
    client2 = LLMSearchClient(all_fail_cfg)
    grounding_calls_2 = 0

    def fail_primary(*args: Any, **kwargs: Any) -> list[SearchResult]:
        raise RuntimeError("upstream 503")

    def fake_grounding_2(*args: Any, **kwargs: Any) -> list[SearchResult]:
        nonlocal grounding_calls_2
        grounding_calls_2 += 1
        return []

    monkeypatch.setattr(client2, "_search_tavily", fail_primary)
    monkeypatch.setattr(client2, "_search_brave", fail_primary)
    monkeypatch.setattr(client2, "_search_gemini_grounding", fake_grounding_2)

    assert client2.web_search("Orange 5G", days=1, allow_gemini_grounding=False) == []
    assert grounding_calls_2 == 0
    client2.web_search("Orange 5G", days=1, allow_gemini_grounding=True)
    assert grounding_calls_2 == 1

    # 3. Collector: run_daily passes allow_gemini_grounding=False by default;
    #    run_scoped_refresh (UI trigger) passes allow_gemini_grounding=True by default;
    #    PUT /api/budget/policy toggles both dynamically.
    captured_flags: list[bool | None] = []

    class _SpyLLM(DeterministicStubLLM):
        def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
            captured_flags.append(kwargs.get("allow_gemini_grounding"))
            return []

    spy_llm = _SpyLLM()
    archive = ArchiveEngine(isolated_settings)
    collector = IntelCollector(settings=isolated_settings, archive=archive, llm_client=spy_llm)
    app = create_app(isolated_settings, llm_client=spy_llm)
    api = TestClient(app)

    pol_resp = api.get("/api/budget/policy").json()
    pol_get = (pol_resp.get("policy") or pol_resp)["batch_policy"]
    assert pol_get["daily_allow_gemini_grounding"] is False
    assert pol_get["interactive_allow_gemini_grounding"] is True

    # Scheduled daily run -> strictly False
    captured_flags.clear()
    daily_res = collector.run_daily(bu_filter="FRANCE", skip_rss=True, enable_followup=False)
    assert daily_res["optimization_stats"]["allow_gemini_grounding"] is False
    assert captured_flags and all(flag is False for flag in captured_flags)

    # Frontend interactive single-BU scoped refresh -> True
    captured_flags.clear()
    ui_bu_res = collector.run_scoped_refresh(scope_type="bu", bu="FRANCE", skip_rss=True, fast_mode=True)
    assert ui_bu_res["optimization_stats"]["allow_gemini_grounding"] is True
    assert captured_flags and all(flag is True for flag in captured_flags)

    # Frontend interactive keyword/subset scoped refresh -> True
    captured_flags.clear()
    collector.run_scoped_refresh(
        scope_type="bu",
        bu="FRANCE",
        extra_focus="5G SA network slicing",
        skip_rss=True,
        fast_mode=True,
    )
    assert captured_flags and all(flag is True for flag in captured_flags)

    # Dynamically toggle via PUT /api/budget/policy: daily=True, interactive=False
    put_r = api.put(
        "/api/budget/policy",
        json={
            "batch_policy": {
                "daily_allow_gemini_grounding": True,
                "interactive_allow_gemini_grounding": False,
            }
        },
    )
    assert put_r.status_code == 200
    saved_bp = put_r.json()["policy"]["batch_policy"]
    assert saved_bp["daily_allow_gemini_grounding"] is True
    assert saved_bp["interactive_allow_gemini_grounding"] is False

    captured_flags.clear()
    daily_res_on = collector.run_daily(bu_filter="FRANCE", skip_rss=True, enable_followup=False)
    assert daily_res_on["optimization_stats"]["allow_gemini_grounding"] is True
    assert captured_flags and all(flag is True for flag in captured_flags)

    captured_flags.clear()
    collector.run_scoped_refresh(
        scope_type="bu",
        bu="FRANCE",
        extra_focus="5G SA network slicing",
        skip_rss=True,
        fast_mode=True,
    )
    assert captured_flags and all(flag is False for flag in captured_flags)

