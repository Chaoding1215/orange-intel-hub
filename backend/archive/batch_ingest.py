"""Lock-short batched event ingestion over ArchiveBatchWriter.

Performs 2-level deduplication, anti-bloat channel rules (via TaxonomyRegistry),
in-memory merging, and stages snapshots/markdowns/events/embeddings/dedup-index into
a single `ArchiveBatchWriter.commit()` so N items in the same month trigger ONLY 1
write to `events.jsonl`, 1 write to `embeddings.parquet`, and 1 write to `url_dedup_index.json`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import numpy as np

from backend.config_utils import (
    normalize_url,
    parse_iso_date,
    slugify,
    today_utc,
    utc_now_iso,
)
from backend.storage import ArchiveBatchWriter


@dataclass
class PendingIngestItem:
    raw_event: dict[str, Any]
    embedding: np.ndarray
    raw_content: str | None = None
    skip_semantic_dedup: bool = False
    allow_multi_card_source: bool = False
    corroborating_only: bool = False
    reference_date: date | None = None
    merge_min_published_date: date | None = None
    high_dup_official_only: bool = False
    high_dup_similarity_threshold: float = 0.90
    high_dup_text_overlap_threshold: float = 0.72
    max_sources_per_card: int | None = None
    is_daily_refresh: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


def _format_snapshot_doc(
    archive: Any,
    raw_text: str,
    *,
    source_name: str,
    original_url: str,
    published_date: str,
    title: str,
) -> tuple[str, str, str]:
    """Build (rel_path, canonical_path, markdown_text) matching ArchiveEngine.write_snapshot."""
    from backend.archive_engine import _clean_snapshot_markdown
    from backend.config_utils import short_hash, url_hash
    from backend.storage import to_canonical_data_path

    pub_d = parse_iso_date(published_date)
    ym = pub_d.strftime("%Y-%m")
    u_hash = url_hash(original_url) if original_url else short_hash(f"{title}:{raw_text[:200]}", 16)
    source_slug = slugify(source_name or "source", max_length=24)
    rel_path = f"snapshots/{ym}/{u_hash[:12]}_{source_slug}.md"
    cleaned_body = _clean_snapshot_markdown(raw_text)
    header = (
        f"# {title or 'Source Snapshot'}\n\n"
        f"- **Source**: {source_name}\n"
        f"- **URL**: {original_url}\n"
        f"- **Published Date**: {pub_d.isoformat()}\n"
        f"- **Captured At**: {utc_now_iso()}\n\n"
        "---\n\n"
    )
    return rel_path, to_canonical_data_path(rel_path), header + cleaned_body + "\n"


def _build_event_markdown_rel(archive: Any, event: dict[str, Any]) -> tuple[str, str]:
    from backend.storage import normalize_rel_data_path, to_canonical_data_path

    if event.get("markdown_path"):
        rel_path = normalize_rel_data_path(str(event["markdown_path"]))
    else:
        ym = event["archive_month"]
        year = ym.split("-")[0]
        bu = archive.taxonomy_registry.normalize_bu(event.get("primary_bu"))
        pub_date = event["published_date"]
        slug = slugify(event.get("title_original") or event["title"], max_length=52)
        id_suffix = event["event_id"].split("_")[-1][:6]
        rel_path = f"archive/{year}/{ym}/{bu}/{pub_date}_{slug}-{id_suffix}.md"
    return rel_path, to_canonical_data_path(rel_path)


def _merge_event_in_memory(
    archive: Any,
    target: dict[str, Any],
    incoming: dict[str, Any],
    *,
    merge_date: date | None = None,
    is_daily_refresh: bool = False,
) -> dict[str, Any]:
    """Pure in-memory merge of incoming sources & metadata into an existing event dict."""
    from backend.archive_engine import _extract_valid_date_str, compute_event_source_date_span

    existing_by_hash: dict[str, dict[str, Any]] = {
        s.get("url_hash"): s for s in (target.get("sources") or []) if s.get("url_hash")
    }
    merge_date_str = (merge_date or today_utc()).isoformat()
    added_new_source = False

    for src in incoming.get("sources") or []:
        sh = src.get("url_hash")
        if sh and sh in existing_by_hash:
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
            s.get("source_id") or archive.make_source_id(s.get("url_hash", ""))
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

    target["related_bus"] = list(dict.fromkeys((target.get("related_bus") or []) + (incoming.get("related_bus") or [])))
    target["dimensions"] = list(dict.fromkeys((target.get("dimensions") or []) + (incoming.get("dimensions") or [])))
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
    return target


def ingest_events_batch(
    archive: Any,
    items: list[PendingIngestItem],
    *,
    reference_date: date | None = None,
    owner: str = "archive.batch_ingest",
) -> list[dict[str, Any]]:
    """Commit a batch of pre-extracted events inside a single short `feed_archive` lock."""
    if not items:
        return []

    from backend.archive_engine import (
        _cosine_similarities,
        _l2_normalize_vec,
        _recent_year_months,
        compute_content_overlap_score,
        is_same_event_match,
    )

    ref = reference_date or today_utc()
    registry = archive.taxonomy_registry
    writer = ArchiveBatchWriter(archive.storage, owner=owner)
    results: list[dict[str, Any]] = []

    with archive.storage.write_lock(
        owner=owner,
        domain="feed_archive",
        ttl_seconds=180,
        wait_timeout_seconds=30.0,
    ):
        dedup_index = archive.load_url_dedup_index()

        # Pre-prepare event records (pure CPU, no snapshot I/O yet)
        prepared_list: list[tuple[PendingIngestItem, dict[str, Any], np.ndarray, tuple[str, str] | None]] = []
        extra_months: set[str] = set()
        for item in items:
            raw_copy = dict(item.raw_event)
            snap_payload: tuple[str, str] | None = None
            if not raw_copy.get("snapshot_path") and item.raw_content:
                pub_str = parse_iso_date(raw_copy.get("published_date") or raw_copy.get("published_at")).isoformat()
                snap_rel, snap_canon, snap_txt = _format_snapshot_doc(
                    archive,
                    item.raw_content,
                    source_name=str(raw_copy.get("source_name") or "Unknown Source"),
                    original_url=str(raw_copy.get("original_url") or ""),
                    published_date=pub_str,
                    title=str(raw_copy.get("title") or ""),
                )
                raw_copy["snapshot_path"] = snap_canon
                snap_payload = (snap_rel, snap_txt)

            ev = archive._prepare_event_record(raw_copy, raw_content=None)
            vec = _l2_normalize_vec(item.embedding)
            extra_months.add(ev["archive_month"])
            prepared_list.append((item, ev, vec, snap_payload))

        # Load recent + affected months ONCE into memory
        months_to_load = list(dict.fromkeys(_recent_year_months(ref, 2) + sorted(extra_months)))
        cutoff = ref - timedelta(days=archive.settings.active_window_days)
        events_by_id: dict[str, dict[str, Any]] = {}
        live_events: list[dict[str, Any]] = []
        live_vecs: list[np.ndarray] = []
        seen_live_ids: set[str] = set()

        for ym in months_to_load:
            m_events = archive.read_month_events(ym)
            m_embs = archive.read_month_embeddings(ym) if m_events else {}
            for ev in m_events:
                eid = str(ev.get("event_id") or "")
                if not eid:
                    continue
                events_by_id[eid] = ev
                if eid in seen_live_ids or ev.get("archived_from_feed") or ev.get("manually_archived"):
                    continue
                if eid not in m_embs:
                    continue
                if ym not in extra_months and parse_iso_date(ev.get("published_date")) < cutoff:
                    continue
                v = m_embs[eid]
                if v.size > 0:
                    seen_live_ids.add(eid)
                    live_events.append(ev)
                    live_vecs.append(_l2_normalize_vec(v))

        def _stage_dedup_entry(u_hash: str, orig_url: str, ev_id: str, ym: str, *, skipped_reason: str | None = None) -> None:
            if not orig_url:
                return
            prev_eids = list((dedup_index.get(u_hash) or {}).get("event_ids") or [])
            if ev_id not in prev_eids:
                prev_eids.append(ev_id)
            entry: dict[str, Any] = {
                "event_id": ev_id,
                "event_ids": prev_eids,
                "source_id": archive.make_source_id(u_hash),
                "original_url": orig_url,
                "normalized_url": normalize_url(orig_url),
                "archive_month": ym,
                "added_at": utc_now_iso(),
            }
            if skipped_reason:
                entry["skipped_reason"] = skipped_reason
            dedup_index[u_hash] = entry
            writer.stage_url_dedup(u_hash, entry)

        for item, ev, norm_vec, snap_payload in prepared_list:
            u_hash = ev["url_hash"]
            orig_url = ev["original_url"]

            if orig_url and u_hash in dedup_index and not item.allow_multi_card_source:
                existing_meta = dedup_index[u_hash]
                results.append(
                    {
                        "action": "duplicate_url",
                        "event_id": existing_meta["event_id"],
                        "archive_month": existing_meta.get("archive_month"),
                        "event": ev,
                        "meta": item.meta,
                    }
                )
                continue

            matched: dict[str, Any] | None = None
            matched_sim = 0.0
            if not item.skip_semantic_dedup and norm_vec.size > 0 and live_vecs:
                target_dim = norm_vec.shape[0]
                aligned = [(e, v) for e, v in zip(live_events, live_vecs) if v.shape[0] == target_dim]
                if aligned:
                    mat = np.vstack([x[1] for x in aligned]).astype(np.float32)
                    sims = _cosine_similarities(norm_vec, mat)
                    incoming_private = registry.is_private_channel(ev.get("source_channel"))
                    for idx_np in np.argsort(sims)[::-1][:3]:
                        idx = int(idx_np)
                        cand = aligned[idx][0]
                        if registry.is_private_channel(cand.get("source_channel")) != incoming_private:
                            continue
                        sim_val = float(sims[idx])
                        if is_same_event_match(
                            sim_val,
                            ev,
                            cand,
                            hard_threshold=archive.settings.dedup_similarity_threshold,
                        ):
                            matched = cand
                            matched_sim = sim_val
                            break

            if matched is not None:
                incoming_channel = str(ev.get("source_channel") or registry.default_channel_code).upper()
                incoming_pub_d = parse_iso_date(ev.get("published_date") or ev.get("published_at"))

                if item.merge_min_published_date is not None and incoming_pub_d < item.merge_min_published_date:
                    _stage_dedup_entry(u_hash, orig_url, matched["event_id"], matched["archive_month"], skipped_reason="skipped_stale_merge")
                    results.append(
                        {
                            "action": "skipped_stale_merge",
                            "event_id": matched["event_id"],
                            "similarity": round(matched_sim, 4),
                            "incoming_published_date": incoming_pub_d.isoformat(),
                            "min_published_date": item.merge_min_published_date.isoformat(),
                            "event": ev,
                            "meta": item.meta,
                        }
                    )
                    continue

                if item.high_dup_official_only:
                    overlap_score = compute_content_overlap_score(ev, matched)
                    is_redundant = (
                        matched_sim >= float(item.high_dup_similarity_threshold)
                        or overlap_score >= float(item.high_dup_text_overlap_threshold)
                    )
                    if is_redundant and not registry.channel_allows_high_dup_merge(incoming_channel):
                        _stage_dedup_entry(
                            u_hash, orig_url, matched["event_id"], matched["archive_month"], skipped_reason="skipped_redundant_non_official"
                        )
                        results.append(
                            {
                                "action": "skipped_redundant_non_official",
                                "event_id": matched["event_id"],
                                "similarity": round(matched_sim, 4),
                                "content_overlap": overlap_score,
                                "source_channel": incoming_channel,
                                "event": ev,
                                "meta": item.meta,
                            }
                        )
                        continue

                if (
                    item.max_sources_per_card is not None
                    and item.max_sources_per_card > 0
                    and not registry.channel_bypasses_source_cap(incoming_channel)
                ):
                    direct_src_count = sum(
                        1
                        for s in (matched.get("sources") or [])
                        if str(s.get("role") or "").upper() != "CROSS_REFERENCE"
                    )
                    if direct_src_count >= item.max_sources_per_card:
                        _stage_dedup_entry(u_hash, orig_url, matched["event_id"], matched["archive_month"], skipped_reason="skipped_source_cap")
                        results.append(
                            {
                                "action": "skipped_source_cap",
                                "event_id": matched["event_id"],
                                "similarity": round(matched_sim, 4),
                                "existing_sources_count": direct_src_count,
                                "max_sources_per_card": item.max_sources_per_card,
                                "event": ev,
                                "meta": item.meta,
                            }
                        )
                        continue

                merged_ev = _merge_event_in_memory(
                    archive,
                    matched,
                    ev,
                    merge_date=item.reference_date or ref,
                    is_daily_refresh=item.is_daily_refresh,
                )
                md_rel, md_canon = _build_event_markdown_rel(archive, merged_ev)
                merged_ev["markdown_path"] = md_canon
                if snap_payload is not None:
                    writer.stage_text_file(snap_payload[0], snap_payload[1], mime_type="text/markdown; charset=utf-8")
                writer.stage_text_file(md_rel, archive.render_event_markdown(merged_ev), mime_type="text/markdown; charset=utf-8")
                writer.stage_event(merged_ev)
                _stage_dedup_entry(u_hash, orig_url, merged_ev["event_id"], merged_ev["archive_month"])
                results.append(
                    {
                        "action": "merged",
                        "event_id": merged_ev["event_id"],
                        "archive_month": merged_ev["archive_month"],
                        "similarity": round(matched_sim, 4),
                        "event": merged_ev,
                        "meta": item.meta,
                    }
                )
                continue

            if item.corroborating_only:
                results.append(
                    {
                        "action": "skipped_corroborating_only",
                        "event_id": ev["event_id"],
                        "archive_month": ev["archive_month"],
                        "event": ev,
                        "meta": item.meta,
                    }
                )
                continue

            # Insert new event (staged into single ArchiveBatchWriter transaction)
            md_rel, md_canon = _build_event_markdown_rel(archive, ev)
            ev["markdown_path"] = md_canon
            if snap_payload is not None:
                writer.stage_text_file(snap_payload[0], snap_payload[1], mime_type="text/markdown; charset=utf-8")
            writer.stage_text_file(md_rel, archive.render_event_markdown(ev), mime_type="text/markdown; charset=utf-8")
            writer.stage_event(ev, embedding=norm_vec if norm_vec.size > 0 else None)
            _stage_dedup_entry(u_hash, orig_url, ev["event_id"], ev["archive_month"])

            # Make immediately visible for subsequent items in the same batch
            events_by_id[ev["event_id"]] = ev
            if norm_vec.size > 0:
                live_events.append(ev)
                live_vecs.append(norm_vec)

            results.append(
                {
                    "action": "inserted",
                    "event_id": ev["event_id"],
                    "archive_month": ev["archive_month"],
                    "event": ev,
                    "meta": item.meta,
                }
            )

        if writer.has_pending():
            writer.commit()

    return results
