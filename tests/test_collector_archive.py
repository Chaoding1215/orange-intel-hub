"""Collector pipeline, deduplication, watchlist FSM, multi-engine routing, and archive recall regression tests."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import pytest
import yaml
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.archive.batch_ingest import PendingIngestItem
from backend.archive.hybrid_recall import prune_archive_months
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
    Settings,
    load_dimensions,
    load_settings,
    load_taxonomy,
    load_watchlist,
    read_jsonl,
    save_watchlist,
    url_hash,
)
from backend.core.context_loader import (
    EventContextLoader,
    EvidenceCitationRegistry,
    strip_snapshot_boilerplate,
)
from backend.llm_search_client import LLMSearchClient, SearchResult
from backend.retrieval_cluster import RetrievalClusterEngine
from tests.conftest import (
    DeterministicStubLLM,
    _unit_vec,
    _VectorStubLLM,
    make_isolated_settings as _make_settings,
)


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
    from backend.config_utils import today_utc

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

    import backend.collector.daily_bu_lane as daily_bu_lane
    import backend.collector.daily_lanes as daily_lanes

    orig_prepare = daily_bu_lane.prepare_candidate_for_ingest
    call_count = {"n": 0}

    def _slow_prepare(**kwargs: Any) -> tuple[str, Any]:
        call_count["n"] += 1
        _time.sleep(0.35)
        return orig_prepare(**kwargs)

    monkeypatch.setattr(daily_bu_lane, "prepare_candidate_for_ingest", _slow_prepare)
    monkeypatch.setattr(daily_lanes, "prepare_candidate_for_ingest", _slow_prepare)

    # Tight budget (0.40s, candidate_reserve=0.10s) -> 1st candidate sleeps 0.35s, remaining <= 0.05s -> breaks before 2nd candidate
    res = collector.run_daily(
        bu_filter="FRANCE",
        skip_rss=True,
        enable_followup=True,
        max_candidates_per_bu=4,
        max_runtime_seconds=0.40,
        noise_cosine_threshold=0.0,
    )
    assert res["status"] == "ok"
    assert res["budget_exhausted"] is True
    assert 1 <= call_count["n"] < 4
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

