"""IntelCollector facade composing lock-free recall, quality gate, extraction, enrichment & runners."""

from __future__ import annotations

import argparse
from datetime import date, datetime
import logging
import threading
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.collector.candidate_prep import prepare_candidate_for_ingest
from backend.collector.daily_runner import run_daily_pipeline
from backend.collector.enrichment import (
    audit_and_enrich_archive as _audit_and_enrich_impl,
    cross_link_and_resynthesize as _cross_link_impl,
    localize_archive_to_chinese as _localize_impl,
    needs_chinese,
)
from backend.collector.extractor import extract_structured_event, fallback_rule_extract
from backend.collector.quality_gate import (
    build_bu_semantic_anchor,
    build_watchlist_semantic_anchor,
    filter_candidates_by_semantic_cosine,
    rerank_candidates,
    resolve_authority_domains,
    resolve_vendor_domains,
)
from backend.collector.query_planner import (
    build_extra_focus_queries,
    build_scoped_subset_queries,
    estimate_scoped_refresh as _estimate_scoped_impl,
    load_daily_batch_policy,
    resolve_sub_unit,
    should_run_vendor_lane,
)
from backend.collector.recall import RecallPipeline
from backend.collector.scoped_runner import run_scoped_refresh_pipeline
from backend.config_utils import Settings, load_dimensions, load_settings, load_taxonomy
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import LLMSearchClient, SearchResult

logger = logging.getLogger(__name__)
_COLLECTOR_LOCK = threading.RLock()


class IntelCollector:
    """High-level intelligence collector facade backed by modular lock-free sub-engines."""

    def __init__(
        self,
        settings: Settings | None = None,
        archive: ArchiveEngine | None = None,
        llm_client: Any = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.archive = archive or ArchiveEngine(self.settings)
        self.llm = llm_client or LLMSearchClient(self.settings)
        self.taxonomy = load_taxonomy(self.settings)
        self.registry = TaxonomyRegistry(
            self.taxonomy,
            load_dimensions(self.settings, storage=self.archive.storage),
        )
        self.terminology_map: dict[str, str] = self.registry.terminology_map
        self.quality_policy: dict[str, Any] = self.registry.quality_policy
        self.recall = RecallPipeline(self.llm, self.registry)

    def _live_registry(self, dimensions: list[dict[str, Any]] | None = None) -> TaxonomyRegistry:
        dims = dimensions if dimensions is not None else load_dimensions(self.settings, storage=self.archive.storage)
        return TaxonomyRegistry(self.taxonomy, dims)

    # ------------------------------------------------------------------
    # Extraction & Enrichment Facade Methods (backward-compatible API)
    # ------------------------------------------------------------------

    def _extract_structured_event(self, **kwargs: Any) -> dict[str, Any] | None:
        return extract_structured_event(
            llm_client=self.llm,
            registry=self._live_registry(kwargs.get("dimensions")),
            **kwargs,
        )

    def _fallback_rule_extract(self, **kwargs: Any) -> dict[str, Any] | None:
        return fallback_rule_extract(
            registry=self._live_registry(kwargs.get("dimensions")),
            **kwargs,
        )

    @staticmethod
    def _needs_chinese(text: str | None) -> bool:
        return needs_chinese(text)

    def localize_archive_to_chinese(self, *, months: int = 2, batch_size: int = 8) -> dict[str, Any]:
        return _localize_impl(self.archive, self.llm, self.registry, months=months, batch_size=batch_size)

    def audit_and_enrich_archive(self, *, months: int = 3, batch_size: int = 6, force: bool = False) -> dict[str, Any]:
        return _audit_and_enrich_impl(
            self.archive,
            self.llm,
            self.settings,
            self.registry,
            months=months,
            batch_size=batch_size,
            force=force,
        )

    def cross_link_and_resynthesize(self, **kwargs: Any) -> dict[str, Any]:
        return _cross_link_impl(self.archive, self.llm, self.settings, self.registry, **kwargs)

    # ------------------------------------------------------------------
    # Recall, Quality Gate & Query Planner Facade Methods
    # ------------------------------------------------------------------

    def _resolve_authority_domains(self, bu_code: str, sub_unit_cfg: dict[str, Any] | None = None) -> list[str]:
        return resolve_authority_domains(self.quality_policy, bu_code, sub_unit_cfg)

    def _resolve_vendor_domains(self) -> list[str]:
        return resolve_vendor_domains(self.registry)

    def _rerank_candidates(
        self,
        candidates: list[SearchResult],
        *,
        focus_terms: list[str] | None = None,
        authority_domains: list[str] | None = None,
    ) -> list[SearchResult]:
        return rerank_candidates(
            candidates,
            registry=self.registry,
            focus_terms=focus_terms,
            authority_domains=authority_domains,
        )

    def _load_daily_batch_policy(self) -> dict[str, Any]:
        return load_daily_batch_policy(self.settings, self.archive, self.llm)

    @staticmethod
    def _should_run_vendor_lane(schedule: str, ref_date: date, *, missed_run_recovery: bool = False) -> bool:
        return should_run_vendor_lane(schedule, ref_date, missed_run_recovery=missed_run_recovery)

    @staticmethod
    def _build_bu_semantic_anchor(bu_code: str, bu_cfg: dict[str, Any]) -> str:
        return build_bu_semantic_anchor(bu_code, bu_cfg)

    @staticmethod
    def _build_watchlist_semantic_anchor(wl: dict[str, Any]) -> str:
        return build_watchlist_semantic_anchor(wl)

    def _filter_candidates_by_semantic_cosine(self, candidates: list[SearchResult], **kwargs: Any) -> list[SearchResult]:
        extra_anchors = kwargs.pop("extra_anchor_texts", None)
        if extra_anchors is None:
            reg = self._live_registry()
            extra_anchors = [txt for _, txt in reg.build_dimension_semantic_anchors()]
        else:
            reg = self.registry
        return filter_candidates_by_semantic_cosine(
            candidates,
            llm_client=self.llm,
            registry=reg,
            dedup_similarity_threshold=float(getattr(self.settings, "dedup_similarity_threshold", 0.84)),
            extra_anchor_texts=extra_anchors,
            **kwargs,
        )

    def _fetch_rss_candidates(
        self,
        bu_code: str,
        bu_cfg: dict[str, Any],
        cutoff_dt: datetime,
        *,
        max_per_feed: int = 5,
    ) -> list[SearchResult]:
        return self.recall.fetch_rss_candidates(bu_code, bu_cfg, cutoff_dt, max_per_feed=max_per_feed)

    def _call_web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        return self.recall.web_search(query, **kwargs)

    def _process_candidate(self, **kwargs: Any) -> dict[str, Any] | None:
        """Single-candidate compatibility wrapper (uses lock-free prep + single-item batch commit)."""
        reg = self._live_registry(kwargs.get("dimensions"))
        status, payload = prepare_candidate_for_ingest(
            recall=self.recall,
            llm_client=self.llm,
            registry=reg,
            **kwargs,
        )
        if status == "dropped":
            return None
        if status == "skipped":
            return payload
        results = self.archive.ingest_events_batch(
            [payload],
            reference_date=kwargs.get("reference_date"),
            owner="collector.single_candidate",
        )
        if not results:
            return None
        res = results[0]
        if res.get("action") == "skipped_corroborating_only":
            return None
        return res

    def _resolve_sub_unit(self, bu_code: str, sub_unit_code: str | None) -> tuple[str, dict[str, Any] | None]:
        return resolve_sub_unit(self.registry, bu_code, sub_unit_code)

    def _build_extra_focus_queries(self, extra_focus: str, **kwargs: Any) -> list[dict[str, str]]:
        return build_extra_focus_queries(self.llm, extra_focus, **kwargs)

    def _build_scoped_subset_queries(self, **kwargs: Any) -> list[dict[str, str]]:
        return build_scoped_subset_queries(
            settings=self.settings,
            archive=self.archive,
            llm=self.llm,
            registry=self.registry,
            **kwargs,
        )

    def estimate_scoped_refresh(self, **kwargs: Any) -> dict[str, Any]:
        return _estimate_scoped_impl(
            settings=self.settings,
            archive=self.archive,
            llm=self.llm,
            registry=self.registry,
            **kwargs,
        )

    # ------------------------------------------------------------------
    # Top-Level Lock-Free Pipeline Entrypoints
    # ------------------------------------------------------------------

    def run_daily(self, **kwargs: Any) -> dict[str, Any]:
        """Run daily collection lock-free for all network/LLM work, committing via short-lock ArchiveBatchWriter."""
        with _COLLECTOR_LOCK:
            return run_daily_pipeline(self, **kwargs)

    def run_scoped_refresh(self, **kwargs: Any) -> dict[str, Any]:
        """Run targeted scoped refresh lock-free for all network/LLM work, committing via ArchiveBatchWriter."""
        with _COLLECTOR_LOCK:
            return run_scoped_refresh_pipeline(self, **kwargs)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Orange Group Global Intelligence Collector")
    parser.add_argument("--mode", choices=["daily"], default="daily", help="Collection mode")
    parser.add_argument("--bu", default="ALL", help="Business unit filter: ALL, GROUP, FRANCE, EUROPE, OMEA, OB")
    parser.add_argument("--skip-rss", action="store_true", help="Skip RSS feed fetching")
    parser.add_argument("--skip-search", action="store_true", help="Skip live web search")
    parser.add_argument("--no-followup", action="store_true", help="Skip Round-2 follow-up fan-out")
    parser.add_argument("--localize-only", action="store_true", help="Only batch-translate non-Chinese archive events to Chinese")
    parser.add_argument("--audit-enrich", action="store_true", help="Prune low-density archive noise and enrich strategic significance & future impact")
    parser.add_argument("--resynthesize", action="store_true", help="Cross-link M:N high-density sources and run multi-source synthesis")
    parser.add_argument("--force-resynthesize", action="store_true", help="Force re-synthesis of all multi-source cards using deep model")
    args = parser.parse_args(argv)

    collector = IntelCollector()
    if args.localize_only:
        loc = collector.localize_archive_to_chinese(months=3, batch_size=8)
        print(f"[collector] Localization done: translated={loc.get('translated_count', 0)}")
        return 0
    if args.audit_enrich:
        ae = collector.audit_and_enrich_archive(months=3, batch_size=6)
        print(
            f"[collector] Audit & Enrich done: pruned={ae['pruned_count']}, "
            f"enriched={ae['enriched_count']}, remaining_active_30d={ae['remaining_active_30d']}"
        )
        return 0
    if args.resynthesize:
        rs = collector.cross_link_and_resynthesize(months=3, force=args.force_resynthesize)
        print(
            f"[collector] Resynthesize done: cross_links={rs['cross_links_added']}, "
            f"resynthesized={rs['resynthesized_events']}, multi_cited_sources={rs['multi_cited_sources_count']}"
        )
        return 0
    result = collector.run_daily(
        bu_filter=args.bu,
        skip_rss=args.skip_rss,
        skip_search=args.skip_search,
        enable_followup=not args.no_followup,
    )
    print(
        f"[collector] Done ({result['search_provider']}): +{result['new_events_count']} new, "
        f"{result['merged_events_count']} merged, followup={result['followup_hits_count']}, "
        f"watchlist_hits={len(result['watchlist_hits'])}, "
        f"expired_pending={len(result['expired_watchlist_ids'])}, "
        f"active_30d={result['total_active_30d']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
