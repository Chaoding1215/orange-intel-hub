"""Anchor-gated duplicate consolidation and M:N Source Registry mixin for ArchiveEngine."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.archive.matching import _l2_normalize_vec, is_same_event_match
from backend.config_utils import (
    Settings,
    load_watchlist,
    parse_iso_date,
    save_watchlist,
    short_hash,
    url_hash,
    utc_now_iso,
)
from backend.core.taxonomy_registry import TaxonomyRegistry

if TYPE_CHECKING:
    from backend.storage_backend import StorageBackend


class ArchiveConsolidationMixin:
    """Mixin for duplicate card consolidation, cross-source linking, and M:N Source Registry."""

    settings: Settings
    storage: "StorageBackend"
    taxonomy_registry: TaxonomyRegistry

    if TYPE_CHECKING:

        @staticmethod
        def make_source_id(u_hash: str) -> str: ...
        def list_archive_months(self) -> list[str]: ...
        def read_month_events(self, year_month: str) -> list[dict[str, Any]]: ...
        def write_month_events(self, year_month: str, records: list[dict[str, Any]]) -> str: ...
        def read_month_embeddings(self, year_month: str) -> dict[str, np.ndarray]: ...
        def prune_month_embeddings(self, year_month: str, pruned_ids: set[str]) -> None: ...
        def delete_stored_file(self, rel_path: str) -> bool: ...
        def write_event_markdown(self, event: dict[str, Any]) -> str: ...
        def load_url_dedup_index(self) -> dict[str, dict[str, Any]]: ...
        def save_url_dedup_index(self, index: dict[str, dict[str, Any]]) -> None: ...
        def rebuild_active_feed(self, reference_date: date | None = None) -> dict[str, Any]: ...

    def consolidate_duplicate_events(
        self,
        *,
        months: int = 2,
        hard_threshold: float | None = None,
        soft_threshold: float | None = None,
        max_day_gap: int = 10,
        dry_run: bool = False,
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        """Anchor-gated consolidation of duplicate cards across recent months into canonical multi-source events."""
        eff_hard = (
            float(hard_threshold)
            if hard_threshold is not None
            else float(self.settings.dedup_similarity_threshold)
        )
        eff_soft = float(soft_threshold) if soft_threshold is not None else max(0.78, round(eff_hard - 0.025, 4))

        target_months = self.list_archive_months()[: max(1, int(months))]
        month_records: dict[str, list[dict[str, Any]]] = {}
        emb_by_id: dict[str, np.ndarray] = {}
        candidates: list[tuple[str, int, dict[str, Any], np.ndarray]] = []

        for ym in target_months:
            recs = self.read_month_events(ym)
            month_records[ym] = recs
            m_embs = self.read_month_embeddings(ym)
            emb_by_id.update(m_embs)
            for idx, ev in enumerate(recs):
                if ev.get("archived_from_feed") or ev.get("manually_archived"):
                    continue
                if self.taxonomy_registry.is_private_channel(ev.get("source_channel")):
                    continue
                eid = ev.get("event_id")
                vec = m_embs.get(eid) if eid else None
                if vec is not None and vec.size > 0:
                    candidates.append((ym, idx, ev, _l2_normalize_vec(vec)))

        if len(candidates) < 2:
            return {
                "status": "ok",
                "dry_run": dry_run,
                "merged_cards_count": 0,
                "clusters_consolidated": 0,
                "merges": [],
            }

        target_dim = candidates[0][3].shape[0]
        candidates = [c for c in candidates if c[3].shape[0] == target_dim]
        n = len(candidates)
        if n < 2:
            return {
                "status": "ok",
                "dry_run": dry_run,
                "merged_cards_count": 0,
                "clusters_consolidated": 0,
                "merges": [],
            }

        mat = np.vstack([c[3] for c in candidates]).astype(np.float32)
        sim_matrix = (mat @ mat.T).astype(np.float32)

        def _anchor_priority(ev: dict[str, Any]) -> tuple[int, int, int, int, int]:
            is_official = 1 if self.taxonomy_registry.is_primary_authority_channel(ev.get("source_channel")) else 0
            own_srcs = sum(1 for s in (ev.get("sources") or []) if s.get("role") != "CROSS_REFERENCE")
            imp = int(ev.get("importance", 3))
            density = int(ev.get("info_density_score", 60))
            try:
                pub_ord = -parse_iso_date(ev.get("published_date")).toordinal()
            except Exception:
                pub_ord = 0
            return (is_official, own_srcs, imp, density, pub_ord)

        matched_pairs: list[tuple[float, int, int]] = []
        for i in range(n):
            for j in range(i + 1, n):
                s_val = float(sim_matrix[i, j])
                if s_val < eff_soft:
                    continue
                if is_same_event_match(
                    s_val,
                    candidates[i][2],
                    candidates[j][2],
                    hard_threshold=eff_hard,
                    soft_threshold=eff_soft,
                    max_day_gap=max_day_gap,
                ):
                    matched_pairs.append((s_val, i, j))
        matched_pairs.sort(reverse=True)

        # Anchor-gated greedy clustering (prevents transitive drift across distinct sub-topics)
        root_of: dict[int, int] = {i: i for i in range(n)}
        members_of: dict[int, list[int]] = {i: [i] for i in range(n)}

        for _, i, j in matched_pairs:
            ri = root_of[i]
            rj = root_of[j]
            if ri == rj:
                continue
            if _anchor_priority(candidates[ri][2]) >= _anchor_priority(candidates[rj][2]):
                master, slave = ri, rj
            else:
                master, slave = rj, ri

            # Verify every member of slave's cluster genuinely matches the master anchor itself
            master_ev = candidates[master][2]
            all_match_anchor = True
            for m_idx in members_of[slave]:
                sim_m = float(sim_matrix[master, m_idx])
                if not is_same_event_match(
                    sim_m,
                    master_ev,
                    candidates[m_idx][2],
                    hard_threshold=eff_hard,
                    soft_threshold=eff_soft,
                    max_day_gap=max_day_gap,
                ):
                    all_match_anchor = False
                    break
            if not all_match_anchor:
                continue

            for m_idx in members_of[slave]:
                root_of[m_idx] = master
                members_of[master].append(m_idx)
            del members_of[slave]

        merge_groups = [
            (master, [m for m in mems if m != master])
            for master, mems in members_of.items()
            if len(mems) > 1
        ]

        merges_report: list[dict[str, Any]] = []
        if not merge_groups:
            return {
                "status": "ok",
                "dry_run": dry_run,
                "merged_cards_count": 0,
                "clusters_consolidated": 0,
                "merges": [],
            }

        id_remap: dict[str, tuple[str, str]] = {}  # slave_event_id -> (master_event_id, master_month)
        removed_by_month: dict[str, set[str]] = {}
        modified_months: set[str] = set()

        for master_idx, slave_idxs in merge_groups:
            m_ym, m_rec_idx, master_ev, _ = candidates[master_idx]
            master_id = master_ev["event_id"]
            slave_details: list[dict[str, Any]] = []

            if dry_run:
                for s_idx in slave_idxs:
                    _, _, s_ev, _ = candidates[s_idx]
                    slave_details.append(
                        {
                            "event_id": s_ev["event_id"],
                            "title": s_ev.get("title", ""),
                            "similarity": round(float(sim_matrix[master_idx, s_idx]), 4),
                        }
                    )
                merges_report.append(
                    {
                        "master_event_id": master_id,
                        "master_title": master_ev.get("title", ""),
                        "absorbed": slave_details,
                    }
                )
                continue

            # Build deduplicated source list preserving master's PRIMARY first
            by_hash: dict[str, dict[str, Any]] = {}
            ordered_sources: list[dict[str, Any]] = []
            for src in master_ev.get("sources") or []:
                sh = src.get("url_hash") or url_hash(src.get("original_url", ""))
                s_copy = dict(src)
                if sh:
                    s_copy["url_hash"] = sh
                    if sh not in by_hash:
                        by_hash[sh] = s_copy
                        ordered_sources.append(s_copy)
                else:
                    ordered_sources.append(s_copy)

            absorbed_ids_in_group: set[str] = set()
            for s_idx in slave_idxs:
                s_ym, _, s_ev, _ = candidates[s_idx]
                s_id = s_ev["event_id"]
                absorbed_ids_in_group.add(s_id)
                id_remap[s_id] = (master_id, m_ym)
                removed_by_month.setdefault(s_ym, set()).add(s_id)
                modified_months.add(s_ym)
                slave_details.append(
                    {
                        "event_id": s_id,
                        "title": s_ev.get("title", ""),
                        "similarity": round(float(sim_matrix[master_idx, s_idx]), 4),
                    }
                )

                for src in s_ev.get("sources") or []:
                    if src.get("role") == "CROSS_REFERENCE":
                        continue
                    sh = src.get("url_hash") or url_hash(src.get("original_url", ""))
                    if sh and sh in by_hash:
                        if by_hash[sh].get("role") == "CROSS_REFERENCE":
                            by_hash[sh]["role"] = "CORROBORATING"
                            by_hash[sh].pop("cited_from_event_id", None)
                        continue
                    s_copy = dict(src)
                    if sh:
                        s_copy["url_hash"] = sh
                        by_hash[sh] = s_copy
                    if s_copy.get("role") == "PRIMARY":
                        s_copy["role"] = "CORROBORATING"
                    s_copy.pop("cited_from_event_id", None)
                    ordered_sources.append(s_copy)

                master_ev["related_bus"] = list(
                    dict.fromkeys((master_ev.get("related_bus") or []) + (s_ev.get("related_bus") or []))
                )
                if s_ev.get("primary_bu") and s_ev["primary_bu"] != master_ev.get("primary_bu"):
                    if s_ev["primary_bu"] not in master_ev["related_bus"]:
                        master_ev["related_bus"].append(s_ev["primary_bu"])
                master_ev["dimensions"] = list(
                    dict.fromkeys((master_ev.get("dimensions") or []) + (s_ev.get("dimensions") or []))
                )
                master_ev["importance"] = max(
                    int(master_ev.get("importance", 3)),
                    int(s_ev.get("importance", 3)),
                )
                master_ev["info_density_score"] = max(
                    int(master_ev.get("info_density_score", 60)),
                    int(s_ev.get("info_density_score", 60)),
                )
                wl_ids = list(
                    dict.fromkeys((master_ev.get("watchlist_ids") or []) + (s_ev.get("watchlist_ids") or []))
                )
                if wl_ids:
                    master_ev["watchlist_ids"] = wl_ids
                    if not master_ev.get("watchlist_id"):
                        master_ev["watchlist_id"] = wl_ids[0]
                m_ent = master_ev.setdefault("entities", {})
                for key in ("executives", "vendors_partners", "regulators", "competitors"):
                    m_ent[key] = list(
                        dict.fromkeys((m_ent.get(key) or []) + ((s_ev.get("entities") or {}).get(key) or []))
                    )

                self.delete_stored_file(s_ev.get("markdown_path") or "")

            # Drop redundant CROSS_REFERENCE entries that now point to absorbed slaves or master itself
            cleaned_sources = [
                s
                for s in ordered_sources
                if not (
                    s.get("role") == "CROSS_REFERENCE"
                    and (
                        s.get("cited_from_event_id") in absorbed_ids_in_group
                        or s.get("cited_from_event_id") == master_id
                    )
                )
            ]
            master_ev["sources"] = cleaned_sources
            master_ev["source_ids"] = list(
                dict.fromkeys(
                    s.get("source_id") or self.make_source_id(s.get("url_hash", ""))
                    for s in cleaned_sources
                    if s.get("source_id") or s.get("url_hash")
                )
            )
            if len(cleaned_sources) >= 2:
                master_ev["synthesis_mode"] = "MULTI_SOURCE"
                master_ev["needs_multisource_resynthesis"] = True

            master_ev["markdown_path"] = self.write_event_markdown(master_ev)
            month_records[m_ym][m_rec_idx] = master_ev
            modified_months.add(m_ym)

            merges_report.append(
                {
                    "master_event_id": master_id,
                    "master_title": master_ev.get("title", ""),
                    "total_sources_after": len(cleaned_sources),
                    "absorbed": slave_details,
                }
            )

        if dry_run:
            return {
                "status": "ok",
                "dry_run": True,
                "merged_cards_count": sum(len(m["absorbed"]) for m in merges_report),
                "clusters_consolidated": len(merges_report),
                "merges": merges_report,
            }

        # Persist updated months & prune absorbed slave embeddings
        for ym in sorted(modified_months):
            rem_set = removed_by_month.get(ym) or set()
            kept = [r for r in month_records[ym] if r.get("event_id") not in rem_set]
            self.write_month_events(ym, kept)
            if rem_set:
                self.prune_month_embeddings(ym, rem_set)

        # Remap url_dedup_index entries pointing to absorbed slaves
        if id_remap:
            dedup_index = self.load_url_dedup_index()
            dedup_changed = False
            for _, meta in dedup_index.items():
                cur_eid = meta.get("event_id")
                if cur_eid in id_remap:
                    new_eid, new_ym = id_remap[cur_eid]
                    meta["event_id"] = new_eid
                    meta["archive_month"] = new_ym
                    dedup_changed = True
                if isinstance(meta.get("event_ids"), list):
                    remapped = list(
                        dict.fromkeys(id_remap[e][0] if e in id_remap else e for e in meta["event_ids"])
                    )
                    if remapped != meta["event_ids"]:
                        meta["event_ids"] = remapped
                        dedup_changed = True
            if dedup_changed:
                self.save_url_dedup_index(dedup_index)

            # Remap watchlist linked_event_ids pointing to absorbed slaves
            wl = load_watchlist(self.settings)
            wl_changed = False
            for item in wl:
                links = item.get("linked_event_ids") or []
                remapped = list(dict.fromkeys(id_remap[e][0] if e in id_remap else e for e in links))
                if remapped != links:
                    item["linked_event_ids"] = remapped
                    wl_changed = True
            if wl_changed:
                save_watchlist(self.settings, wl)

        self.rebuild_active_feed(reference_date=reference_date)
        return {
            "status": "ok",
            "dry_run": False,
            "merged_cards_count": len(id_remap),
            "clusters_consolidated": len(merges_report),
            "merges": merges_report,
        }

    # -----------------------------------------------------------------------
    # M:N Source Registry & Cross-Citation Linking
    # -----------------------------------------------------------------------

    def link_source_to_event(
        self,
        event_id: str,
        source_entry: dict[str, Any],
        *,
        role: str = "CROSS_REFERENCE",
    ) -> dict[str, Any] | None:
        """Attach an existing high-density source onto another event card (enabling Card <-> Source M:N)."""
        for ym in self.list_archive_months():
            records = self.read_month_events(ym)
            target_idx = next((i for i, r in enumerate(records) if r.get("event_id") == event_id), None)
            if target_idx is None:
                continue

            target = records[target_idx]
            s_copy = dict(source_entry)
            s_hash = s_copy.get("url_hash") or url_hash(s_copy.get("original_url", ""))
            s_id = s_copy.get("source_id") or self.make_source_id(s_hash)
            s_copy["url_hash"] = s_hash
            s_copy["source_id"] = s_id
            s_copy["role"] = role

            existing_ids = {
                (s.get("source_id") or self.make_source_id(s.get("url_hash", "")))
                for s in (target.get("sources") or [])
            }
            if s_id not in existing_ids:
                target.setdefault("sources", []).append(s_copy)
                target["source_ids"] = list(dict.fromkeys((target.get("source_ids") or []) + [s_id]))
                if len(target["sources"]) >= 2:
                    target["synthesis_mode"] = "MULTI_SOURCE"
                    target["needs_multisource_resynthesis"] = True
                target["markdown_path"] = self.write_event_markdown(target)
                records[target_idx] = target
                self.write_month_events(ym, records)
            return target
        return None

    def rebuild_sources_registry(self) -> dict[str, Any]:
        """Build authoritative M:N Source Registry (feed/sources_registry.json) across all archived events."""
        registry: dict[str, dict[str, Any]] = {}
        for ym in self.list_archive_months():
            for ev in self.read_month_events(ym):
                ev_ref = {
                    "event_id": ev["event_id"],
                    "title": ev.get("title", ""),
                    "primary_bu": ev.get("primary_bu", "GROUP"),
                    "published_date": ev.get("published_date", ""),
                    "importance": int(ev.get("importance", 3)),
                }
                for s_idx, src in enumerate(ev.get("sources") or []):
                    s_hash = src.get("url_hash") or (
                        url_hash(src.get("original_url", ""))
                        if src.get("original_url")
                        else short_hash(f"{ev['event_id']}:{s_idx}", 32)
                    )
                    s_id = src.get("source_id") or self.make_source_id(s_hash)
                    if s_id not in registry:
                        orig_url = src.get("original_url", "")
                        ct = src.get("content_type") or (
                            "pdf"
                            if orig_url.lower().endswith(".pdf")
                            else (
                                "private"
                                if self.taxonomy_registry.is_private_channel(src.get("source_channel"))
                                else "html"
                            )
                        )
                        registry[s_id] = {
                            "source_id": s_id,
                            "source_name": src.get("source_name") or ev.get("source_name", "Unknown"),
                            "source_channel": src.get("source_channel")
                            or ev.get("source_channel", self.taxonomy_registry.default_channel_code),
                            "content_type": ct,
                            "page_count": int(src.get("page_count") or ev.get("page_count") or 0),
                            "original_url": orig_url,
                            "url_hash": s_hash,
                            "published_at": src.get("published_at") or ev.get("published_at", ""),
                            "snapshot_path": src.get("snapshot_path") or ev.get("snapshot_path", ""),
                            "density_score": int(ev.get("info_density_score", 60)),
                            "referenced_by_event_ids": [],
                            "referenced_events": [],
                        }
                    entry = registry[s_id]
                    entry["density_score"] = max(entry["density_score"], int(ev.get("info_density_score", 60)))
                    if ev["event_id"] not in entry["referenced_by_event_ids"]:
                        entry["referenced_by_event_ids"].append(ev["event_id"])
                        entry["referenced_events"].append(ev_ref)

        sources_list = []
        for entry in registry.values():
            entry["citation_count"] = len(entry["referenced_by_event_ids"])
            sources_list.append(entry)

        sources_list.sort(key=lambda x: (x["citation_count"], x["density_score"]), reverse=True)
        payload = {
            "generated_at": utc_now_iso(),
            "total_sources": len(sources_list),
            "multi_cited_sources_count": sum(1 for x in sources_list if x["citation_count"] >= 2),
            "pdf_sources_count": sum(1 for x in sources_list if x["content_type"] == "pdf"),
            "by_id": registry,
            "sources": sources_list,
        }
        self.storage.write_json("feed/sources_registry.json", payload)
        return payload

    def load_sources_registry(self) -> dict[str, Any]:
        return self.storage.read_json(
            "feed/sources_registry.json",
            default={
                "generated_at": None,
                "total_sources": 0,
                "multi_cited_sources_count": 0,
                "pdf_sources_count": 0,
                "by_id": {},
                "sources": [],
            },
        )
