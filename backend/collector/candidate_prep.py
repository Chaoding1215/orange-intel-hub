"""Lock-free candidate preparation: fetch, freshness/density/identity gates, LLM extract & embedding.

Performs ZERO archive writes and acquires ZERO cloud locks. Returns either:
- `("pending", PendingIngestItem)` ready for batched commit via `ArchiveEngine.ingest_events_batch`
- `("skipped", dict)` when a structured skip stat (e.g. `skipped_stale_candidate`) should be recorded
- `("dropped", None)` when filtered out cleanly.
"""

from __future__ import annotations

from datetime import date
import logging
from typing import Any

from backend.archive.batch_ingest import PendingIngestItem
from backend.collector.extractor import extract_structured_event
from backend.collector.quality_gate import _is_low_value_page, evaluate_source_quality
from backend.collector.recall import (
    _DOMAIN_LIKE_TITLE_RE,
    RecallPipeline,
    _has_orange_identity_signal,
    _normalize_plausible_date,
)
from backend.config_utils import parse_iso_date, url_hash
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger(__name__)


def prepare_candidate_for_ingest(
    *,
    recall: RecallPipeline,
    llm_client: Any,
    registry: TaxonomyRegistry,
    title: str,
    url: str,
    snippet: str,
    source_name: str,
    published_at: str | None,
    hint_bu: str,
    dimensions: list[dict[str, Any]],
    dedup_seen_hashes: set[str],
    raw_content_hint: str = "",
    watchlist_item: dict[str, Any] | None = None,
    reference_date: date | None = None,
    merge_min_published_date: date | None = None,
    min_published_date: date | None = None,
    high_dup_official_only: bool = False,
    high_dup_similarity_threshold: float = 0.90,
    high_dup_text_overlap_threshold: float = 0.72,
    max_sources_per_card: int | None = None,
    is_daily_refresh: bool = False,
    search_provider: str = "",
    meta: dict[str, Any] | None = None,
) -> tuple[str, Any]:
    """Fetch, validate, extract, and embed a single candidate completely OUTSIDE any write lock."""
    if not url or not url.startswith(("http://", "https://")):
        return ("dropped", None)
    blocked = registry.quality_policy.get("blocked_domains") or []
    if _is_low_value_page(url, title, blocked_domains=blocked):
        return ("dropped", None)
    u_hash = url_hash(url)
    if u_hash in dedup_seen_hashes:
        return ("dropped", None)

    doc = recall.fetch_document(url, fallback_text=snippet, raw_content_hint=raw_content_hint)
    full_text = doc["text"]
    page_title = str(doc.get("page_title") or "").strip()
    if page_title and (not title or _DOMAIN_LIKE_TITLE_RE.match(title.strip())):
        title = page_title
    if len(full_text) < 40:
        full_text = f"{title}\n\n{snippet}".strip()

    effective_published_at = published_at if _normalize_plausible_date(published_at) else doc.get("published_date")
    eff_pub_str = _normalize_plausible_date(effective_published_at)
    if min_published_date is not None and eff_pub_str:
        if parse_iso_date(eff_pub_str) < min_published_date:
            logger.info("Post-fetch stale-date filter dropped before LLM (%s < %s): %s", eff_pub_str, min_published_date.isoformat(), url)
            dedup_seen_hashes.add(u_hash)
            return (
                "skipped",
                {
                    "action": "skipped_stale_candidate",
                    "stage": "post_fetch",
                    "published_date": eff_pub_str,
                    "min_published_date": min_published_date.isoformat(),
                    "url": url,
                },
            )

    quality = evaluate_source_quality(
        url=url,
        title=title,
        text=full_text,
        source_name=source_name,
        quality_policy=registry.quality_policy,
        is_watchlist_hit=bool(watchlist_item),
        registry=registry,
    )
    if doc["content_type"] == "pdf" and quality["authority_tier"] in ("TIER1", "TIER1_5"):
        quality["density_score"] = min(100, quality["density_score"] + 12)
        quality["passed"] = True
    if not quality["passed"]:
        logger.info("Filtered low-density source (%s, score=%d): %s", quality["reason"], quality["density_score"], url)
        dedup_seen_hashes.add(u_hash)
        return ("dropped", None)

    channel = registry.infer_source_channel(url, source_name)
    ch_spec = registry.get_channel(channel)
    is_official_or_partner = bool(ch_spec and not ch_spec.is_private and ch_spec.code in ("OFFICIAL", "PARTNER"))
    if not watchlist_item and not is_official_or_partner:
        lead_window = 1500 if channel == "VENDOR" else 2500
        if not _has_orange_identity_signal(f"{title}\n{snippet}\n{full_text[:lead_window]}"):
            logger.info("Filtered non-Orange %s candidate pre-LLM: %s (%s)", channel, title[:80], url)
            dedup_seen_hashes.add(u_hash)
            return ("dropped", None)

    structured = extract_structured_event(
        llm_client=llm_client,
        registry=registry,
        raw_title=title,
        raw_text=full_text,
        source_name=source_name,
        original_url=url,
        published_at_hint=effective_published_at,
        hint_bu=hint_bu,
        dimensions=dimensions,
        watchlist_item=watchlist_item,
    )
    if not structured:
        if watchlist_item is None:
            dedup_seen_hashes.add(u_hash)
        return ("dropped", None)

    date_verified = bool(structured.pop("date_verified", True))

    if min_published_date is not None:
        extracted_pub_str = _normalize_plausible_date(structured.get("published_date"))
        if extracted_pub_str and parse_iso_date(extracted_pub_str) < min_published_date:
            logger.info("Post-LLM stale-date filter dropped before archival (%s < %s): %s", extracted_pub_str, min_published_date.isoformat(), url)
            dedup_seen_hashes.add(u_hash)
            return (
                "skipped",
                {
                    "action": "skipped_stale_candidate",
                    "stage": "post_llm",
                    "published_date": extracted_pub_str,
                    "min_published_date": min_published_date.isoformat(),
                    "url": url,
                },
            )
        if is_daily_refresh and not date_verified and "grounding" in (search_provider or "").lower():
            logger.info("Post-LLM undated grounding candidate dropped in daily mode: %s", url)
            dedup_seen_hashes.add(u_hash)
            return (
                "skipped",
                {
                    "action": "skipped_stale_candidate",
                    "stage": "undated_grounding",
                    "url": url,
                },
            )

    if not watchlist_item and not is_official_or_partner:
        extracted_core = (
            f"{structured.get('title', '')}\n"
            f"{structured.get('title_original', '')}\n"
            f"{structured.get('summary', '')}\n"
            f"{structured.get('evidence_quote', '')}"
        )
        if not _has_orange_identity_signal(extracted_core):
            logger.info("Filtered non-Orange primary subject post-LLM (%s): %s", channel, structured.get("title", "")[:80])
            dedup_seen_hashes.add(u_hash)
            return ("dropped", None)

    structured["info_density_score"] = quality["density_score"]
    structured["content_type"] = doc["content_type"]
    structured["page_count"] = doc["page_count"]

    embed_input = (
        f"{structured['title']}\n{structured['summary']}\n"
        f"{structured.get('strategic_significance', '')}\n{structured['evidence_quote']}"
    )
    embedding = llm_client.embed_text(embed_input)
    dedup_seen_hashes.add(u_hash)

    pending = PendingIngestItem(
        raw_event=structured,
        embedding=embedding,
        raw_content=full_text,
        corroborating_only=bool(quality.get("corroborating_only")),
        reference_date=reference_date,
        merge_min_published_date=merge_min_published_date,
        high_dup_official_only=high_dup_official_only,
        high_dup_similarity_threshold=high_dup_similarity_threshold,
        high_dup_text_overlap_threshold=high_dup_text_overlap_threshold,
        max_sources_per_card=max_sources_per_card,
        is_daily_refresh=is_daily_refresh,
        meta=dict(meta or {}),
    )
    return ("pending", pending)
