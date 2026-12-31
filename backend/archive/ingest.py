"""Two-level deduplication, event normalization, source merging, and dual-track ingest mixin."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.archive.matching import (
    _cosine_similarities,
    _extract_valid_date_str,
    _l2_normalize_vec,
    compute_content_overlap_score,
    compute_event_source_date_span,
    is_same_event_match,
)
from backend.config_utils import (
    Settings,
    normalize_event_terminology,
    normalize_url,
    parse_iso_date,
    short_hash,
    today_utc,
    url_hash,
    utc_now_iso,
)
from backend.core.taxonomy_registry import TaxonomyRegistry


class ArchiveIngestMixin:
    """Mixin for ArchiveEngine event preparation, source merging, and dual-track ingest."""

    settings: Settings
    taxonomy_registry: TaxonomyRegistry
    terminology_map: dict[str, str]

    if TYPE_CHECKING:

        @staticmethod
        def make_source_id(u_hash: str) -> str: ...
        def read_month_events(self, year_month: str) -> list[dict[str, Any]]: ...
        def write_month_events(self, year_month: str, records: list[dict[str, Any]]) -> str: ...
        def append_month_embedding(self, event: dict[str, Any], embedding: np.ndarray) -> None: ...
        def load_url_dedup_index(self) -> dict[str, dict[str, Any]]: ...
        def save_url_dedup_index(self, index: dict[str, dict[str, Any]]) -> None: ...
        def _load_recent_vectors_for_dedup(
            self,
            ref_date: date | None = None,
            *,
            extra_months: list[str] | None = None,
        ) -> tuple[list[dict[str, Any]], np.ndarray]: ...
        def write_snapshot(
            self,
            raw_text: str,
            *,
            source_name: str,
            original_url: str,
            published_date: str,
            title: str = "",
        ) -> str: ...
        def write_event_markdown(self, event: dict[str, Any]) -> str: ...

    def _prepare_event_record(
        self,
        raw_event: dict[str, Any],
        raw_content: str | None = None,
    ) -> dict[str, Any]:
        event = dict(raw_event)
        normalize_event_terminology(event, self.terminology_map)

        pub_date = parse_iso_date(event.get("published_date") or event.get("published_at"))
        pub_date_str = pub_date.isoformat()
        pub_at_str = event.get("published_at") or f"{pub_date_str}T00:00:00Z"
        ym = pub_date.strftime("%Y-%m")

        orig_url = (event.get("original_url") or "").strip()
        u_hash = event.get("url_hash") or (
            url_hash(orig_url) if orig_url else short_hash(f"{event.get('title')}:{pub_date_str}", 32)
        )

        primary_bu = self.taxonomy_registry.normalize_bu(event.get("primary_bu"))
        related_bus = self.taxonomy_registry.normalize_related_bus(event.get("related_bus"), primary_bu=primary_bu)

        source_name = (event.get("source_name") or "Unknown Source").strip()
        raw_channel = str(event.get("source_channel") or "").strip().upper()
        source_channel = (
            raw_channel
            if raw_channel
            else self.taxonomy_registry.infer_source_channel(orig_url, source_name)
        )

        snapshot_path = event.get("snapshot_path") or ""
        if not snapshot_path and raw_content:
            snapshot_path = self.write_snapshot(
                raw_content,
                source_name=source_name,
                original_url=orig_url,
                published_date=pub_date_str,
                title=event.get("title") or "",
            )

        summary_points = [str(p).strip() for p in (event.get("summary_points") or []) if str(p).strip()]
        summary = (event.get("summary") or "；".join(summary_points)).strip()
        if not summary_points and summary:
            summary_points = [summary]

        title_for_id = str(event.get("title") or "")
        event_id = (
            event.get("event_id")
            or f"evt_{pub_date.strftime('%Y%m%d')}_{short_hash(f'{u_hash}:{title_for_id}', 8)}"
        )

        wl_ids = list(event.get("watchlist_ids") or [])
        wl_id = event.get("watchlist_id")
        if wl_id and wl_id not in wl_ids:
            wl_ids.append(wl_id)
        if not wl_id and wl_ids:
            wl_id = wl_ids[0]

        sources = event.get("sources")
        is_priv = self.taxonomy_registry.is_private_channel(source_channel)
        content_type = (event.get("content_type") or ("private" if is_priv else "html")).lower()
        page_count = int(event.get("page_count") or 0)
        if not sources:
            sources = [
                {
                    "source_id": self.make_source_id(u_hash),
                    "source_name": source_name,
                    "source_channel": source_channel,
                    "content_type": content_type,
                    "page_count": page_count,
                    "original_url": orig_url,
                    "url_hash": u_hash,
                    "published_at": pub_at_str,
                    "snapshot_path": snapshot_path,
                    "evidence_quote": event.get("evidence_quote") or "",
                    "role": "PRIMARY",
                }
            ]
        else:
            normalized_sources = []
            for s_idx, src in enumerate(sources):
                s_copy = dict(src)
                s_hash = s_copy.get("url_hash") or (
                    url_hash(s_copy.get("original_url", ""))
                    if s_copy.get("original_url")
                    else short_hash(f"{s_copy.get('source_name', '')}:{s_idx}", 32)
                )
                s_copy["url_hash"] = s_hash
                s_copy["source_id"] = s_copy.get("source_id") or self.make_source_id(s_hash)
                s_copy["content_type"] = (
                    s_copy.get("content_type")
                    or ("pdf" if str(s_copy.get("original_url", "")).lower().endswith(".pdf") else "html")
                )
                s_copy["page_count"] = int(s_copy.get("page_count") or 0)
                s_copy["role"] = s_copy.get("role") or ("PRIMARY" if s_idx == 0 else "CORROBORATING")
                normalized_sources.append(s_copy)
            sources = normalized_sources

        source_ids = list(dict.fromkeys(s["source_id"] for s in sources if s.get("source_id")))

        entities = event.get("entities") or {}
        normalized_entities = {
            "executives": list(entities.get("executives") or []),
            "vendors_partners": list(entities.get("vendors_partners") or []),
            "regulators": list(entities.get("regulators") or []),
            "competitors": list(entities.get("competitors") or []),
        }

        raw_dims = [str(d).strip() for d in (event.get("dimensions") or []) if str(d).strip()]
        normalized_dims = list(dict.fromkeys(raw_dims)) if raw_dims else self.taxonomy_registry.normalize_dimensions([])

        event_record = {
            "event_id": event_id,
            "title": (event.get("title") or "Untitled Event").strip(),
            "title_original": (event.get("title_original") or event.get("title") or "").strip(),
            "published_at": pub_at_str,
            "published_date": pub_date_str,
            "collected_at": event.get("collected_at") or utc_now_iso(),
            "primary_bu": primary_bu,
            "related_bus": related_bus,
            "dimensions": normalized_dims,
            "importance": max(1, min(5, int(event.get("importance", 3)))),
            "info_density_score": max(0, min(100, int(event.get("info_density_score", 60)))),
            "summary_points": summary_points[:5],
            "summary": summary,
            "strategic_significance": (event.get("strategic_significance") or "").strip(),
            "future_impact": (event.get("future_impact") or "").strip(),
            "cross_source_synthesis": (event.get("cross_source_synthesis") or "").strip(),
            "synthesis_mode": "MULTI_SOURCE" if len(sources) >= 2 else (event.get("synthesis_mode") or "SINGLE_SOURCE"),
            "content_type": content_type,
            "page_count": page_count,
            "entities": normalized_entities,
            "evidence_quote": (event.get("evidence_quote") or "").strip(),
            "evidence_quote_zh": (event.get("evidence_quote_zh") or "").strip(),
            "language": (event.get("language") or "en").lower(),
            "source_channel": source_channel,
            "source_name": source_name,
            "original_url": orig_url,
            "url_hash": u_hash,
            "source_ids": source_ids,
            "sources": sources,
            "snapshot_path": snapshot_path,
            "markdown_path": event.get("markdown_path") or "",
            "archive_month": ym,
            "watchlist_id": wl_id,
            "watchlist_ids": wl_ids,
            "verification_status": event.get("verification_status") or "VERIFIED",
        }
        earliest_d, latest_d = compute_event_source_date_span(event_record)
        event_record["earliest_source_date"] = earliest_d
        event_record["latest_source_date"] = latest_d
        return event_record

    def _merge_into_existing_event(
        self,
        existing_event_id: str,
        existing_month: str,
        incoming: dict[str, Any],
        *,
        merge_date: date | None = None,
        is_daily_refresh: bool = False,
    ) -> dict[str, Any] | None:
        records = self.read_month_events(existing_month)
        target_idx = next((i for i, r in enumerate(records) if r.get("event_id") == existing_event_id), None)
        if target_idx is None:
            return None

        target = records[target_idx]
        existing_by_hash: dict[str, dict[str, Any]] = {
            s.get("url_hash"): s for s in (target.get("sources") or []) if s.get("url_hash")
        }
        merge_date_str = (merge_date or today_utc()).isoformat()
        added_new_source = False
        for src in incoming.get("sources") or []:
            sh = src.get("url_hash")
            if sh and sh in existing_by_hash:
                # Upgrade CROSS_REFERENCE -> CORROBORATING if an incoming primary/corroborating source matches
                if existing_by_hash[sh].get("role") == "CROSS_REFERENCE" and src.get("role") != "CROSS_REFERENCE":
                    existing_by_hash[sh]["role"] = "CORROBORATING"
                    existing_by_hash[sh].pop("cited_from_event_id", None)
                    existing_by_hash[sh]["merged_on_date"] = merge_date_str
                    if is_daily_refresh:
                        existing_by_hash[sh]["merged_via_daily"] = True
                    added_new_source = True
                continue
            s_copy = dict(src)
            if s_copy.get("role") == "PRIMARY":
                s_copy["role"] = "CORROBORATING"
            s_pub_d = _extract_valid_date_str(
                s_copy.get("published_date") or s_copy.get("published_at") or incoming.get("published_date")
            )
            if s_pub_d:
                s_copy["published_date"] = s_pub_d
            s_copy["merged_on_date"] = merge_date_str
            if is_daily_refresh:
                s_copy["merged_via_daily"] = True
            target.setdefault("sources", []).append(s_copy)
            if sh:
                existing_by_hash[sh] = s_copy
            added_new_source = True

        target["source_ids"] = list(
            dict.fromkeys(
                s.get("source_id") or self.make_source_id(s.get("url_hash", ""))
                for s in (target.get("sources") or [])
                if s.get("source_id") or s.get("url_hash")
            )
        )
        if len(target.get("sources") or []) >= 2:
            target["synthesis_mode"] = "MULTI_SOURCE"
            if added_new_source:
                target["needs_multisource_resynthesis"] = True
        if added_new_source:
            target["last_updated_at"] = utc_now_iso()
            if is_daily_refresh:
                target["last_daily_source_merge_date"] = merge_date_str
                target["daily_refreshed_merge"] = True

        earliest_d, latest_d = compute_event_source_date_span(
            target,
            merge_date=merge_date_str if (added_new_source and is_daily_refresh) else None,
        )
        target["earliest_source_date"] = earliest_d
        target["latest_source_date"] = latest_d

        target["related_bus"] = list(
            dict.fromkeys((target.get("related_bus") or []) + (incoming.get("related_bus") or []))
        )
        target["dimensions"] = list(
            dict.fromkeys((target.get("dimensions") or []) + (incoming.get("dimensions") or []))
        )
        target["importance"] = max(int(target.get("importance", 3)), int(incoming.get("importance", 3)))
        target["info_density_score"] = max(
            int(target.get("info_density_score", 60)),
            int(incoming.get("info_density_score", 60)),
        )

        wl_ids = list(dict.fromkeys((target.get("watchlist_ids") or []) + (incoming.get("watchlist_ids") or [])))
        if wl_ids:
            target["watchlist_ids"] = wl_ids
            if not target.get("watchlist_id"):
                target["watchlist_id"] = wl_ids[0]

        t_ent = target.setdefault("entities", {})
        for key in ("executives", "vendors_partners", "regulators", "competitors"):
            t_ent[key] = list(dict.fromkeys((t_ent.get(key) or []) + (incoming.get("entities", {}).get(key) or [])))

        target["markdown_path"] = self.write_event_markdown(target)
        records[target_idx] = target
        self.write_month_events(existing_month, records)
        return target

    def ingest_event(
        self,
        raw_event: dict[str, Any],
        embedding: np.ndarray,
        *,
        raw_content: str | None = None,
        skip_semantic_dedup: bool = False,
        allow_multi_card_source: bool = False,
        corroborating_only: bool = False,
        reference_date: date | None = None,
        merge_min_published_date: date | None = None,
        high_dup_official_only: bool = False,
        high_dup_similarity_threshold: float = 0.90,
        high_dup_text_overlap_threshold: float = 0.72,
        max_sources_per_card: int | None = None,
        is_daily_refresh: bool = False,
    ) -> dict[str, Any]:
        """Dual-track archival ingest with 2-level deduplication, anti-bloat merge guardrails, and M:N source support."""
        event = self._prepare_event_record(raw_event, raw_content=raw_content)
        norm_vec = _l2_normalize_vec(embedding)
        u_hash = event["url_hash"]
        orig_url = event["original_url"]

        dedup_index = self.load_url_dedup_index()
        if orig_url and u_hash in dedup_index and not allow_multi_card_source:
            existing_meta = dedup_index[u_hash]
            return {
                "action": "duplicate_url",
                "event_id": existing_meta["event_id"],
                "archive_month": existing_meta.get("archive_month"),
                "event": event,
            }

        def _record_skipped_url(matched_ev: dict[str, Any], reason: str) -> None:
            if not orig_url:
                return
            prev_eids = list((dedup_index.get(u_hash) or {}).get("event_ids") or [])
            if matched_ev["event_id"] not in prev_eids:
                prev_eids.append(matched_ev["event_id"])
            dedup_index[u_hash] = {
                "event_id": matched_ev["event_id"],
                "event_ids": prev_eids,
                "source_id": self.make_source_id(u_hash),
                "original_url": orig_url,
                "normalized_url": normalize_url(orig_url),
                "archive_month": matched_ev["archive_month"],
                "added_at": utc_now_iso(),
                "skipped_reason": reason,
            }
            self.save_url_dedup_index(dedup_index)

        if not skip_semantic_dedup and norm_vec.size > 0:
            recent_events, recent_mat = self._load_recent_vectors_for_dedup(
                ref_date=reference_date,
                extra_months=[event["archive_month"]],
            )
            if len(recent_events) > 0 and recent_mat.size > 0:
                sims = _cosine_similarities(norm_vec, recent_mat)
                if sims.size > 0:
                    incoming_private = self.taxonomy_registry.is_private_channel(event.get("source_channel"))
                    top_indices = np.argsort(sims)[::-1][:3]
                    matched: dict[str, Any] | None = None
                    matched_sim = 0.0
                    for idx_np in top_indices:
                        idx = int(idx_np)
                        cand = recent_events[idx]
                        if self.taxonomy_registry.is_private_channel(cand.get("source_channel")) != incoming_private:
                            continue
                        sim_val = float(sims[idx])
                        if is_same_event_match(
                            sim_val,
                            event,
                            cand,
                            hard_threshold=self.settings.dedup_similarity_threshold,
                        ):
                            matched = cand
                            matched_sim = sim_val
                            break

                    if matched is not None:
                        incoming_channel = str(
                            event.get("source_channel") or self.taxonomy_registry.default_channel_code
                        ).upper()
                        incoming_pub_d = parse_iso_date(event.get("published_date") or event.get("published_at"))

                        # Guardrail 1-2: Do NOT merge sources whose published date is earlier than the daily run date
                        if merge_min_published_date is not None and incoming_pub_d < merge_min_published_date:
                            _record_skipped_url(matched, "skipped_stale_merge")
                            return {
                                "action": "skipped_stale_merge",
                                "event_id": matched["event_id"],
                                "similarity": round(matched_sim, 4),
                                "incoming_published_date": incoming_pub_d.isoformat(),
                                "min_published_date": merge_min_published_date.isoformat(),
                                "event": event,
                            }

                        # Guardrail 1-1: If incoming source is highly repetitive, only allow channels configured for high-dup merge
                        if high_dup_official_only:
                            overlap_score = compute_content_overlap_score(event, matched)
                            is_highly_redundant = matched_sim >= float(
                                high_dup_similarity_threshold
                            ) or overlap_score >= float(high_dup_text_overlap_threshold)
                            if is_highly_redundant and not self.taxonomy_registry.channel_allows_high_dup_merge(
                                incoming_channel
                            ):
                                _record_skipped_url(matched, "skipped_redundant_non_official")
                                return {
                                    "action": "skipped_redundant_non_official",
                                    "event_id": matched["event_id"],
                                    "similarity": round(matched_sim, 4),
                                    "content_overlap": overlap_score,
                                    "source_channel": incoming_channel,
                                    "event": event,
                                }

                        # Anti-bloat source cap: respect channel bypass_source_cap policy from SSOT
                        if (
                            max_sources_per_card is not None
                            and max_sources_per_card > 0
                            and not self.taxonomy_registry.channel_bypasses_source_cap(incoming_channel)
                        ):
                            direct_src_count = sum(
                                1
                                for s in (matched.get("sources") or [])
                                if str(s.get("role") or "").upper() != "CROSS_REFERENCE"
                            )
                            if direct_src_count >= max_sources_per_card:
                                _record_skipped_url(matched, "skipped_source_cap")
                                return {
                                    "action": "skipped_source_cap",
                                    "event_id": matched["event_id"],
                                    "similarity": round(matched_sim, 4),
                                    "existing_sources_count": direct_src_count,
                                    "event": event,
                                }

                        merged = self._merge_into_existing_event(
                            matched["event_id"],
                            matched["archive_month"],
                            event,
                            merge_date=reference_date or today_utc(),
                            is_daily_refresh=is_daily_refresh,
                        )
                        if merged is not None:
                            if orig_url:
                                prev_eids = list((dedup_index.get(u_hash) or {}).get("event_ids") or [])
                                if merged["event_id"] not in prev_eids:
                                    prev_eids.append(merged["event_id"])
                                dedup_index[u_hash] = {
                                    "event_id": merged["event_id"],
                                    "event_ids": prev_eids,
                                    "source_id": self.make_source_id(u_hash),
                                    "original_url": orig_url,
                                    "normalized_url": normalize_url(orig_url),
                                    "archive_month": merged["archive_month"],
                                    "added_at": utc_now_iso(),
                                }
                                self.save_url_dedup_index(dedup_index)
                            return {
                                "action": "merged",
                                "event_id": merged["event_id"],
                                "similarity": round(matched_sim, 4),
                                "event": merged,
                            }

        if corroborating_only:
            return {"action": "skipped_corroborating_only", "event_id": "", "event": event}

        # New Event: Dual-Track Write via StorageBackend
        event["markdown_path"] = self.write_event_markdown(event)

        ym = event["archive_month"]
        records = self.read_month_events(ym)
        records.append(event)
        self.write_month_events(ym, records)

        if norm_vec.size > 0:
            self.append_month_embedding(event, norm_vec)

        if orig_url:
            prev_eids = list((dedup_index.get(u_hash) or {}).get("event_ids") or [])
            if event["event_id"] not in prev_eids:
                prev_eids.append(event["event_id"])
            dedup_index[u_hash] = {
                "event_id": prev_eids[0],
                "event_ids": prev_eids,
                "source_id": self.make_source_id(u_hash),
                "original_url": orig_url,
                "normalized_url": normalize_url(orig_url),
                "archive_month": ym,
                "added_at": utc_now_iso(),
            }
            self.save_url_dedup_index(dedup_index)

        return {"action": "inserted", "event_id": event["event_id"], "event": event}

    def ingest_events_batch(
        self,
        items: list[Any],
        *,
        reference_date: date | None = None,
        owner: str = "archive.batch_ingest",
    ) -> list[dict[str, Any]]:
        """Commit a batch of PendingIngestItem records inside a single short feed_archive lock."""
        from backend.archive.batch_ingest import ingest_events_batch as _batch_ingest

        return _batch_ingest(self, items, reference_date=reference_date, owner=owner)
