"""Lock-free daily BU three-lane search + RSS fusion + Max-Pooling multi-anchor filtering."""

from __future__ import annotations

from datetime import date, datetime
import logging
from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.candidate_prep import prepare_candidate_for_ingest
from backend.collector.quality_gate import (
    _is_low_value_page,
    build_bu_semantic_anchor,
    filter_candidates_by_semantic_cosine,
    rerank_candidates,
    resolve_authority_domains,
    resolve_vendor_domains,
)
from backend.collector.recall import RecallPipeline
from backend.config_utils import Settings, url_hash
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult

logger = logging.getLogger(__name__)


def collect_bu_daily_candidates(
    *,
    recall: RecallPipeline,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    selected_bus: list[str],
    dimensions: list[dict[str, Any]],
    dim_anchor_texts: list[str],
    seen_hashes: set[str],
    skip_search: bool,
    skip_rss: bool,
    run_vendor_lane: bool,
    effective_search_days: int,
    vendor_search_days: int,
    bu_max_stale_days: int,
    max_search_per_query: int,
    max_candidates_per_bu: int,
    open_web_tavily_depth: str,
    eff_allow_grounding: bool,
    eff_noise_threshold: float,
    ref_date: date,
    cutoff_dt: datetime,
    bu_min_pub_date: date,
    existing_active_mat: Any,
    existing_active_events: list[dict[str, Any]],
    high_dup_official_only: bool,
    high_dup_sim_thresh: float,
    high_dup_text_thresh: float,
    block_stale_merge: bool,
    merge_min_pub_date: date | None,
    max_sources_per_card: int,
    opt_stats: dict[str, Any],
    errors: list[str],
    record_skip_action: Any,
    remaining_budget: Any,
    candidate_reserve: float,
) -> tuple[list[PendingIngestItem], bool]:
    """Run lock-free Three-Lane Search + RSS fusion across selected BUs."""
    pending: list[PendingIngestItem] = []
    budget_exhausted = False
    vendor_domains = resolve_vendor_domains(registry)
    blocked = registry.quality_policy.get("blocked_domains")

    for bu_code in selected_bus:
        if budget_exhausted or remaining_budget() <= candidate_reserve:
            budget_exhausted = True
            break
        bu_cfg = registry.business_units[bu_code]
        bu_auth_domains = resolve_authority_domains(registry.quality_policy, bu_code)
        candidates: list[SearchResult] = []

        if not skip_search:
            atomic_queries = bu_cfg.get("search_queries") or []
            if not atomic_queries:
                kws = bu_cfg.get("keywords") or []
                langs = bu_cfg.get("languages") or ["en"]
                atomic_queries = [{"q": f"{kw} Orange", "lang": langs[0]} for kw in kws[:2]]

            if atomic_queries and bu_auth_domains:
                first_q = atomic_queries[0]
                fq_str = first_q["q"] if isinstance(first_q, dict) else str(first_q)
                fq_lang = first_q.get("lang", "en") if isinstance(first_q, dict) else "en"
                try:
                    candidates.extend(
                        recall.web_search(
                            fq_str,
                            max_results=max(4, max_search_per_query),
                            days=effective_search_days,
                            language=fq_lang,
                            ensemble=False,
                            include_raw_content=True,
                            include_domains=bu_auth_domains,
                            search_depth="advanced",
                            allow_gemini_grounding=eff_allow_grounding,
                        )
                    )
                except Exception as exc:
                    logger.warning("BU %s authority-lane search failed: %s", bu_code, exc)

            if run_vendor_lane and vendor_domains and bu_code in ("GROUP", "OB", "EUROPE", "FRANCE"):
                vendor_q = (
                    '"Orange Business" OR "Orange Cyberdefense" cloud OR AI OR security OR network'
                    if bu_code == "OB"
                    else (
                        '"Orange" France OR Europe 5G OR AI OR fiber OR satellite OR cloud'
                        if bu_code in ("FRANCE", "EUROPE")
                        else '"Orange" 5G OR AI-RAN OR satellite OR subsea OR quantum OR cloud'
                    )
                )
                try:
                    candidates.extend(
                        recall.web_search(
                            vendor_q,
                            max_results=3,
                            days=vendor_search_days,
                            language="en",
                            ensemble=False,
                            include_raw_content=True,
                            include_domains=vendor_domains,
                            search_depth=open_web_tavily_depth,
                            allow_gemini_grounding=eff_allow_grounding,
                        )
                    )
                except Exception as exc:
                    logger.warning("BU %s vendor-lane search failed: %s", bu_code, exc)

            serpapi_q_idx = (ref_date.day % len(atomic_queries)) if (bu_code in ("EUROPE", "OMEA") and atomic_queries) else 0
            for q_idx, q_item in enumerate(atomic_queries):
                q_str = q_item["q"] if isinstance(q_item, dict) else str(q_item)
                lang = q_item.get("lang", "en") if isinstance(q_item, dict) else "en"
                try:
                    candidates.extend(
                        recall.web_search(
                            q_str,
                            max_results=max_search_per_query,
                            days=effective_search_days,
                            language=lang,
                            ensemble=True,
                            include_raw_content=True,
                            use_serpapi=(q_idx == serpapi_q_idx),
                            search_depth=open_web_tavily_depth,
                            allow_gemini_grounding=eff_allow_grounding,
                        )
                    )
                except Exception as exc:
                    msg = f"BU {bu_code} search failed ({lang}): {exc}"
                    logger.warning(msg)
                    errors.append(msg)

        if not skip_rss:
            candidates.extend(recall.fetch_rss_candidates(bu_code, bu_cfg, cutoff_dt, max_per_feed=3))

        bu_unique: list[SearchResult] = []
        bu_local_hashes: set[str] = set()
        for sr in candidates:
            if not sr.url or _is_low_value_page(sr.url, sr.title, blocked_domains=blocked):
                continue
            uh = url_hash(sr.url)
            if uh in seen_hashes or uh in bu_local_hashes:
                continue
            bu_local_hashes.add(uh)
            bu_unique.append(sr)

        bu_unique = filter_candidates_by_semantic_cosine(
            bu_unique,
            llm_client=llm,
            registry=registry,
            dedup_similarity_threshold=settings.dedup_similarity_threshold,
            anchor_text=build_bu_semantic_anchor(bu_code, bu_cfg),
            extra_anchor_texts=dim_anchor_texts,
            cosine_threshold=eff_noise_threshold,
            ref_date=ref_date,
            existing_active_mat=existing_active_mat,
            existing_active_events=existing_active_events,
            high_dup_official_only=high_dup_official_only,
            high_dup_similarity_threshold=high_dup_sim_thresh,
            block_stale_merge=block_stale_merge,
            merge_min_published_date=merge_min_pub_date,
            max_stale_age_days=bu_max_stale_days,
            stats_bucket=opt_stats,
        )
        bu_unique = rerank_candidates(
            bu_unique,
            registry=registry,
            focus_terms=list(bu_cfg.get("keywords") or []),
            authority_domains=bu_auth_domains,
        )

        processed_bu = 0
        for sr in bu_unique:
            if processed_bu >= max_candidates_per_bu:
                break
            if remaining_budget() <= candidate_reserve:
                budget_exhausted = True
                break
            try:
                status, payload = prepare_candidate_for_ingest(
                    recall=recall,
                    llm_client=llm,
                    registry=registry,
                    title=sr.title,
                    url=sr.url,
                    snippet=sr.snippet,
                    source_name=sr.source_name,
                    published_at=sr.published_at,
                    hint_bu=bu_code,
                    dimensions=dimensions,
                    dedup_seen_hashes=seen_hashes,
                    raw_content_hint=sr.raw_content,
                    watchlist_item=None,
                    reference_date=ref_date,
                    merge_min_published_date=merge_min_pub_date,
                    min_published_date=bu_min_pub_date,
                    high_dup_official_only=high_dup_official_only,
                    high_dup_similarity_threshold=high_dup_sim_thresh,
                    high_dup_text_overlap_threshold=high_dup_text_thresh,
                    max_sources_per_card=max_sources_per_card,
                    is_daily_refresh=True,
                    search_provider=sr.provider,
                )
                processed_bu += 1
                if status == "pending":
                    pending.append(payload)
                elif status == "skipped":
                    record_skip_action(str(payload.get("action") or ""), payload)
            except Exception as exc:
                msg = f"BU {bu_code} candidate error ({sr.url}): {exc}"
                logger.warning(msg)
                errors.append(msg)
        if budget_exhausted:
            break

    return pending, budget_exhausted
