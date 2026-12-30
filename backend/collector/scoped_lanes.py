"""Lock-free three-lane search & candidate prep for scoped refresh (sub-unit / subset / focus override)."""

from __future__ import annotations

from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.candidate_prep import prepare_candidate_for_ingest
from backend.collector.quality_gate import (
    _is_low_value_page,
    rerank_candidates,
    resolve_authority_domains,
    resolve_vendor_domains,
)
from backend.collector.query_planner import build_scoped_subset_queries, resolve_sub_unit
from backend.collector.recall import RecallPipeline
from backend.config_utils import Settings, url_hash
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult


def collect_scoped_subset_candidates(
    *,
    settings: Settings,
    archive: Any,
    llm: Any,
    recall: RecallPipeline,
    registry: TaxonomyRegistry,
    est: dict[str, Any],
    sub_unit: str | None,
    keyword: str | None,
    custom_keywords: list[str] | None,
    extra_focus: str | None,
    include_default_queries: bool,
    dimensions: list[str] | None,
    all_dims: list[dict[str, Any]],
    source_name: str | None,
    event_ids: list[str] | None,
    cleaned_custom_kws: list[str],
    cleaned_extra_focus: str,
    effective_lookback_days: int,
    fast_mode: bool,
    skip_search: bool,
    interactive_allow_grounding: bool,
    seen_hashes: set[str],
    executed_queries: list[str],
    errors: list[str],
    remaining_budget: Any,
    candidate_reserve: float,
) -> tuple[list[PendingIngestItem], bool]:
    """Run lock-free 3-lane search & candidate prep for non-watchlist scoped refresh."""
    queries_plan = build_scoped_subset_queries(
        settings=settings,
        archive=archive,
        llm=llm,
        registry=registry,
        bu=est["bu"],
        sub_unit=sub_unit,
        keyword=keyword,
        custom_keywords=custom_keywords,
        extra_focus=extra_focus,
        include_default_queries=include_default_queries,
        dimensions=dimensions,
        source_name=source_name,
        event_ids=event_ids,
        expand_focus_with_llm=True,
    )
    hint_bu = registry.normalize_bu(est["bu"])
    _, su_cfg_live = resolve_sub_unit(registry, est["bu"], sub_unit)
    scope_auth_domains = resolve_authority_domains(registry.quality_policy, hint_bu, su_cfg_live)
    vendor_domains = resolve_vendor_domains(registry)
    candidates: list[SearchResult] = []
    per_query_max = 6 if len(queries_plan) <= 2 else 4

    if not skip_search:
        if queries_plan and not source_name and scope_auth_domains:
            q0 = queries_plan[0]
            executed_queries.append(f"[权威白名单] {q0['q']}")
            try:
                candidates.extend(
                    recall.web_search(
                        q0["q"],
                        max_results=max(4, per_query_max),
                        days=effective_lookback_days,
                        language=q0.get("lang", "en"),
                        ensemble=False,
                        include_raw_content=True,
                        include_domains=scope_auth_domains,
                        allow_gemini_grounding=interactive_allow_grounding,
                    )
                )
            except Exception as exc:
                errors.append(f"Authority lane failed ({q0['q']}): {exc}")

        if queries_plan and not fast_mode and not source_name and vendor_domains:
            q0 = queries_plan[0]
            q0_low = f"{q0['q']} {cleaned_extra_focus}".lower()
            vendor_trigger_terms = (
                "5g", "sa", "ran", "ai", "cloud", "satellite", "leo", "fiber", "ftth",
                "cyber", "quantum", "ericsson", "nokia", "mistral", "aws", "cisco", "telesat", "eutelsat",
            )
            if any(t in q0_low for t in vendor_trigger_terms):
                executed_queries.append(f"[供应商/伙伴] {q0['q']}")
                try:
                    candidates.extend(
                        recall.web_search(
                            q0["q"],
                            max_results=3,
                            days=max(14, effective_lookback_days),
                            language="en",
                            ensemble=False,
                            include_raw_content=True,
                            include_domains=vendor_domains,
                            allow_gemini_grounding=interactive_allow_grounding,
                        )
                    )
                except Exception as exc:
                    errors.append(f"Vendor lane failed ({q0['q']}): {exc}")

        for q_idx, q_item in enumerate(queries_plan):
            executed_queries.append(q_item["q"])
            try:
                candidates.extend(
                    recall.web_search(
                        q_item["q"],
                        max_results=per_query_max,
                        days=effective_lookback_days,
                        language=q_item.get("lang", "en"),
                        ensemble=True,
                        include_raw_content=True,
                        use_serpapi=(q_idx == 0),
                        allow_gemini_grounding=interactive_allow_grounding,
                    )
                )
            except Exception as exc:
                errors.append(f"Subset query failed ({q_item['q']}): {exc}")

    unique_cands: list[SearchResult] = []
    local_hashes: set[str] = set()
    blocked = registry.quality_policy.get("blocked_domains")
    for sr in candidates:
        if not sr.url or _is_low_value_page(sr.url, sr.title, blocked_domains=blocked):
            continue
        uh = url_hash(sr.url)
        if uh in seen_hashes or uh in local_hashes:
            continue
        local_hashes.add(uh)
        unique_cands.append(sr)

    focus_terms: list[str] = []
    if cleaned_extra_focus:
        focus_terms.append(cleaned_extra_focus)
    if cleaned_custom_kws:
        focus_terms.extend(cleaned_custom_kws)
    if keyword and str(keyword).strip():
        focus_terms.append(str(keyword).strip())
    if su_cfg_live:
        focus_terms.append(str(su_cfg_live.get("short_label") or ""))
    unique_cands = rerank_candidates(
        unique_cands,
        registry=registry,
        focus_terms=focus_terms,
        authority_domains=scope_auth_domains,
    )

    pending: list[PendingIngestItem] = []
    budget_exhausted = False
    max_proc = 6 if fast_mode else 10
    for sr in unique_cands[:max_proc]:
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
                hint_bu=hint_bu,
                dimensions=all_dims,
                dedup_seen_hashes=seen_hashes,
                raw_content_hint=sr.raw_content,
                meta={"sr": sr},
            )
            if status == "pending":
                pending.append(payload)
        except Exception as exc:
            errors.append(f"Subset candidate error ({sr.url}): {exc}")

    return pending, budget_exhausted
