"""Active 30-day feed builder, watchlist link bindings, event lookup, and local similarity search mixin."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.archive.matching import (
    _cosine_similarities,
    _l2_normalize_vec,
    _recent_year_months,
    compute_event_source_date_span,
)
from backend.config_utils import Settings, parse_iso_date, today_utc, url_hash, utc_now_iso

if TYPE_CHECKING:
    from backend.storage_backend import StorageBackend


class ArchiveFeedQueryMixin:
    """Mixin for 30-day active feed rebuilding, watchlist linking, event lookup, and local similarity search."""

    settings: Settings
    storage: "StorageBackend"

    if TYPE_CHECKING:

        @staticmethod
        def make_source_id(u_hash: str) -> str: ...
        def list_archive_months(self) -> list[str]: ...
        def read_month_events(self, year_month: str) -> list[dict[str, Any]]: ...
        def write_month_events(self, year_month: str, records: list[dict[str, Any]]) -> str: ...
        def read_month_embeddings(self, year_month: str) -> dict[str, np.ndarray]: ...
        def read_snapshot_text(self, snapshot_rel: str) -> str: ...
        def render_event_markdown(self, event: dict[str, Any]) -> str: ...
        def rebuild_sources_registry(self) -> dict[str, Any]: ...
        def load_sources_registry(self) -> dict[str, Any]: ...

    # -----------------------------------------------------------------------
    # Sliding 30-Day Hot/Cold Active Feed Builder
    # -----------------------------------------------------------------------

    def rebuild_active_feed(self, reference_date: date | None = None) -> dict[str, Any]:
        """Scan last 2 months' events.jsonl, filter <=30d, tag ACTIVE (0-14d) / COOLING (15-30d), write via storage."""
        ref = reference_date or today_utc()
        window_days = self.settings.active_window_days
        cutoff = ref - timedelta(days=window_days)

        months_to_scan = _recent_year_months(ref, max(2, (window_days // 28) + 1))

        filtered_events: list[dict[str, Any]] = []
        embedding_map: dict[str, np.ndarray] = {}

        for ym in months_to_scan:
            m_events = self.read_month_events(ym)
            if not m_events:
                continue
            m_embs = self.read_month_embeddings(ym)
            embedding_map.update(m_embs)
            for ev in m_events:
                if ev.get("archived_from_feed") or ev.get("manually_archived"):
                    continue
                pub_d = parse_iso_date(ev.get("published_date") or ev.get("published_at"))
                earliest_d, latest_d = compute_event_source_date_span(ev)
                latest_ref_d = parse_iso_date(latest_d)
                effective_ref_d = max(pub_d, latest_ref_d)
                if effective_ref_d < cutoff:
                    continue
                age_days = max(0, (ref - effective_ref_d).days)
                if age_days > window_days:
                    continue
                enriched = dict(ev)
                enriched["earliest_source_date"] = earliest_d
                enriched["latest_source_date"] = latest_d
                enriched["age_days"] = age_days
                enriched["heat_status"] = "ACTIVE" if age_days <= 14 else "COOLING"
                filtered_events.append(enriched)

        by_id: dict[str, dict[str, Any]] = {}
        for ev in filtered_events:
            by_id[ev["event_id"]] = ev
        events_sorted = sorted(
            by_id.values(),
            key=lambda e: (e.get("published_at", ""), int(e.get("importance", 0))),
            reverse=True,
        )

        dim = 0
        for ev in events_sorted:
            vec = embedding_map.get(ev["event_id"])
            if vec is not None and vec.size > 0:
                dim = vec.shape[0]
                break

        if events_sorted and dim > 0:
            rows = []
            for ev in events_sorted:
                vec = embedding_map.get(ev["event_id"])
                if vec is not None and vec.shape[0] == dim:
                    rows.append(_l2_normalize_vec(vec))
                else:
                    rows.append(np.zeros((dim,), dtype=np.float32))
            emb_matrix = np.vstack(rows).astype(np.float32)
        else:
            emb_matrix = np.zeros((0, dim), dtype=np.float32)

        active_count = sum(1 for e in events_sorted if e["heat_status"] == "ACTIVE")
        cooling_count = sum(1 for e in events_sorted if e["heat_status"] == "COOLING")

        payload = {
            "generated_at": utc_now_iso(),
            "reference_date": ref.isoformat(),
            "window_days": window_days,
            "total": len(events_sorted),
            "active_count": active_count,
            "cooling_count": cooling_count,
            "event_ids": [e["event_id"] for e in events_sorted],
            "events": events_sorted,
        }

        self.storage.write_json("feed/active_30d.json", payload)
        self.storage.write_npy("feed/embeddings_30d.npy", emb_matrix)
        self.rebuild_sources_registry()
        return payload

    def load_active_feed(self, *, include_embeddings: bool = True) -> tuple[dict[str, Any], np.ndarray]:
        default_feed = {
            "generated_at": None,
            "reference_date": today_utc().isoformat(),
            "window_days": self.settings.active_window_days,
            "total": 0,
            "active_count": 0,
            "cooling_count": 0,
            "event_ids": [],
            "events": [],
        }
        if not include_embeddings:
            feed = self.storage.read_json("feed/active_30d.json", default=default_feed)
            return feed, np.zeros((0, 0), dtype=np.float32)

        if self.storage.backend_name == "gdrive":
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_feed = pool.submit(self.storage.read_json, "feed/active_30d.json", default_feed)
                fut_embs = pool.submit(self.storage.read_npy, "feed/embeddings_30d.npy")
                feed = fut_feed.result()
                embs = fut_embs.result()
        else:
            feed = self.storage.read_json("feed/active_30d.json", default=default_feed)
            embs = self.storage.read_npy("feed/embeddings_30d.npy")

        if embs is None:
            embs = np.zeros((0, 0), dtype=np.float32)
        return feed, embs

    # -----------------------------------------------------------------------
    # Watchlist <-> Event Link / Unlink Helpers
    # -----------------------------------------------------------------------

    def link_events_to_watchlist_active_feed(
        self,
        watchlist_id: str,
        event_ids: list[str],
    ) -> tuple[list[str], list[str], list[str]]:
        """Bind 1-to-N events to a watchlist_id in hot active_30d.json only.

        Returns `(linked_found, affected_months, missing_ids)`.
        """
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        if not watchlist_id or not target_ids:
            return [], [], []

        target_set = set(target_ids)
        linked_found: list[str] = []
        affected_months: set[str] = set()

        feed = self.storage.read_json("feed/active_30d.json", default=None)
        if isinstance(feed, dict) and isinstance(feed.get("events"), list):
            feed_changed = False
            for ev in feed["events"]:
                eid = ev.get("event_id")
                if eid in target_set:
                    wl_ids = list(dict.fromkeys([*(ev.get("watchlist_ids") or []), watchlist_id]))
                    if ev.get("watchlist_ids") != wl_ids or not ev.get("watchlist_id"):
                        ev["watchlist_ids"] = wl_ids
                        if not ev.get("watchlist_id"):
                            ev["watchlist_id"] = watchlist_id
                        feed_changed = True
                    linked_found.append(eid)
                    ym = ev.get("archive_month") or str(ev.get("published_date") or "")[:7]
                    if ym and len(ym) == 7:
                        affected_months.add(ym)
            if feed_changed:
                self.storage.write_json("feed/active_30d.json", feed)

        linked_unique = list(dict.fromkeys(linked_found))
        missing_ids = [eid for eid in target_ids if eid not in set(linked_unique)]
        return linked_unique, sorted(affected_months), missing_ids

    def link_events_to_watchlist_monthly_archives(
        self,
        watchlist_id: str,
        event_ids: list[str],
        months: list[str],
    ) -> list[str]:
        """Persist watchlist_id into specified archive/<YYYY>/<YYYY-MM>/events.jsonl files."""
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        if not watchlist_id or not target_ids or not months:
            return []

        target_set = set(target_ids)
        linked_found: list[str] = []

        for ym in sorted(set(m for m in months if m and len(m) == 7)):
            records = self.read_month_events(ym)
            if not records:
                continue
            month_changed = False
            for rec in records:
                eid = rec.get("event_id")
                if eid in target_set:
                    wl_ids = list(dict.fromkeys([*(rec.get("watchlist_ids") or []), watchlist_id]))
                    if rec.get("watchlist_ids") != wl_ids or not rec.get("watchlist_id"):
                        rec["watchlist_ids"] = wl_ids
                        if not rec.get("watchlist_id"):
                            rec["watchlist_id"] = watchlist_id
                        month_changed = True
                    linked_found.append(eid)
            if month_changed:
                self.write_month_events(ym, records)

        return list(dict.fromkeys(linked_found))

    def link_events_to_watchlist(self, watchlist_id: str, event_ids: list[str]) -> list[str]:
        """Bidirectionally bind 1-to-N events to a watchlist_id in active_30d.json and monthly events.jsonl."""
        linked_found, affected_months, missing_ids = self.link_events_to_watchlist_active_feed(watchlist_id, event_ids)
        target_months = list(affected_months)
        if missing_ids:
            for ym in self.list_archive_months()[:3]:
                if ym not in target_months:
                    target_months.append(ym)
        if target_months:
            month_linked = self.link_events_to_watchlist_monthly_archives(watchlist_id, event_ids, target_months)
            linked_found = list(dict.fromkeys(linked_found + month_linked))
        return linked_found

    def unlink_watchlist_from_active_feed(self, watchlist_ids: list[str]) -> tuple[int, list[str]]:
        """Remove unfollowed watchlist IDs from hot active_30d.json only; returns (touched_count, affected_months)."""
        remove_set = {str(w).strip() for w in (watchlist_ids or []) if str(w).strip()}
        if not remove_set:
            return 0, []

        touched_events = 0
        affected_months: set[str] = set()

        feed = self.storage.read_json("feed/active_30d.json", default=None)
        if isinstance(feed, dict) and isinstance(feed.get("events"), list):
            feed_changed = False
            for ev in feed["events"]:
                old_ids = list(ev.get("watchlist_ids") or [])
                old_primary = ev.get("watchlist_id")
                new_ids = [w for w in old_ids if w not in remove_set]
                new_primary = (
                    old_primary
                    if (old_primary and old_primary not in remove_set)
                    else (new_ids[0] if new_ids else None)
                )
                if new_ids != old_ids or new_primary != old_primary:
                    ev["watchlist_ids"] = new_ids
                    ev["watchlist_id"] = new_primary
                    feed_changed = True
                    touched_events += 1
                    ym = ev.get("archive_month") or str(ev.get("published_date") or "")[:7]
                    if ym and len(ym) == 7:
                        affected_months.add(ym)
            if feed_changed:
                self.storage.write_json("feed/active_30d.json", feed)

        return touched_events, sorted(affected_months)

    def unlink_watchlist_from_monthly_archives(self, watchlist_ids: list[str], months: list[str]) -> int:
        """Remove unfollowed watchlist IDs from specified archive/<YYYY>/<YYYY-MM>/events.jsonl files."""
        remove_set = {str(w).strip() for w in (watchlist_ids or []) if str(w).strip()}
        if not remove_set or not months:
            return 0

        touched_records = 0
        for ym in sorted(set(m for m in months if m and len(m) == 7)):
            records = self.read_month_events(ym)
            if not records:
                continue
            month_changed = False
            for rec in records:
                old_ids = list(rec.get("watchlist_ids") or [])
                old_primary = rec.get("watchlist_id")
                new_ids = [w for w in old_ids if w not in remove_set]
                new_primary = (
                    old_primary
                    if (old_primary and old_primary not in remove_set)
                    else (new_ids[0] if new_ids else None)
                )
                if new_ids != old_ids or new_primary != old_primary:
                    rec["watchlist_ids"] = new_ids
                    rec["watchlist_id"] = new_primary
                    month_changed = True
                    touched_records += 1
            if month_changed:
                self.write_month_events(ym, records)

        return touched_records

    def unlink_watchlist_from_events(self, watchlist_ids: list[str]) -> int:
        """Remove removed/unfollowed watchlist IDs from active events and monthly archives."""
        touched_events, affected_months = self.unlink_watchlist_from_active_feed(watchlist_ids)
        if affected_months:
            self.unlink_watchlist_from_monthly_archives(watchlist_ids, affected_months)
        return touched_events

    # -----------------------------------------------------------------------
    # Event Lookup, Markdown/Snapshot View, and Local Vector Similarity Search
    # -----------------------------------------------------------------------

    def find_event_by_id(self, event_id: str) -> dict[str, Any] | None:
        feed, _ = self.load_active_feed(include_embeddings=False)
        for ev in feed.get("events", []):
            if ev.get("event_id") == event_id:
                return ev
        for ym in self.list_archive_months():
            for ev in self.read_month_events(ym):
                if ev.get("event_id") == event_id:
                    return ev
        return None

    def get_event_markdown_and_snapshot(self, event_id: str) -> dict[str, Any] | None:
        event = self.find_event_by_id(event_id)
        if not event:
            return None

        md_rel = event.get("markdown_path") or ""
        snap_rel = event.get("snapshot_path") or ""

        if self.storage.backend_name == "gdrive":
            with ThreadPoolExecutor(max_workers=3) as pool:
                fut_md = pool.submit(self.storage.read_text, md_rel) if md_rel else None
                fut_snap = pool.submit(self.read_snapshot_text, snap_rel) if snap_rel else None
                fut_reg = pool.submit(self.load_sources_registry)
                md_content = (fut_md.result() or "") if fut_md is not None else ""
                snap_content = fut_snap.result() if fut_snap is not None else ""
                registry = (fut_reg.result() or {}).get("by_id") or {}
        else:
            md_content = (self.storage.read_text(md_rel) or "") if md_rel else ""
            snap_content = self.read_snapshot_text(snap_rel)
            registry = self.load_sources_registry().get("by_id") or {}

        if not md_content:
            md_content = self.render_event_markdown(event)

        enriched_sources = []
        for s_idx, src in enumerate(event.get("sources") or []):
            s_copy = dict(src)
            s_hash = s_copy.get("url_hash") or (
                url_hash(s_copy.get("original_url", "")) if s_copy.get("original_url") else ""
            )
            s_id = s_copy.get("source_id") or (self.make_source_id(s_hash) if s_hash else f"src_{s_idx}")
            reg_item = registry.get(s_id) or {}
            s_copy["source_id"] = s_id
            s_copy["citation_count"] = int(reg_item.get("citation_count", 1))
            s_copy["referenced_events"] = reg_item.get("referenced_events") or []
            s_snap = s_copy.get("snapshot_path") or ""
            # Avoid N+1 Drive files.list calls per source; non-empty snapshot_path indicates archived snapshot
            s_copy["has_snapshot"] = (
                bool(s_snap)
                if self.storage.backend_name == "gdrive"
                else bool(s_snap and self.storage.exists(s_snap))
            )
            enriched_sources.append(s_copy)

        return {
            "event_id": event_id,
            "event": event,
            "sources_enriched": enriched_sources,
            "markdown_path": md_rel,
            "markdown": md_content,
            "snapshot_path": snap_rel,
            "snapshot": snap_content,
        }

    def search_local_similarity(
        self,
        query_embedding: np.ndarray,
        *,
        top_k: int = 5,
        months: int = 6,
    ) -> list[dict[str, Any]]:
        """Compute cosine similarity against recent archive months for dedup / private-source inspection."""
        q = _l2_normalize_vec(query_embedding)
        if q.size == 0:
            return []

        scored: list[tuple[float, dict[str, Any]]] = []
        target_months = self.list_archive_months()[:months]
        for ym in target_months:
            events = self.read_month_events(ym)
            embs = self.read_month_embeddings(ym)
            ev_list = []
            vec_list = []
            for ev in events:
                v = embs.get(ev["event_id"])
                if v is not None and v.shape[0] == q.shape[0]:
                    ev_list.append(ev)
                    vec_list.append(v)
            if not vec_list:
                continue
            sims = _cosine_similarities(q, np.vstack(vec_list))
            for ev, sim in zip(ev_list, sims.tolist()):
                scored.append((float(sim), ev))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [
            {
                "similarity": round(sim, 4),
                "event_id": ev["event_id"],
                "title": ev["title"],
                "published_date": ev["published_date"],
                "primary_bu": ev["primary_bu"],
                "source_name": ev.get("source_name", ""),
                "original_url": ev.get("original_url", ""),
                "summary": ev.get("summary", ""),
            }
            for sim, ev in scored[:top_k]
        ]

    def _load_recent_vectors_for_dedup(
        self,
        ref_date: date | None = None,
        *,
        extra_months: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], np.ndarray]:
        """Load live events & vectors directly from monthly archives so same-batch inserts are immediately visible."""
        ref = ref_date or today_utc()
        cutoff = ref - timedelta(days=self.settings.active_window_days)
        extra_set = {m for m in (extra_months or []) if m}
        months_to_scan = list(dict.fromkeys(_recent_year_months(ref, 2) + list(extra_set)))

        events_out: list[dict[str, Any]] = []
        vecs_out: list[np.ndarray] = []
        seen_ids: set[str] = set()
        for ym in months_to_scan:
            month_events = self.read_month_events(ym)
            if not month_events:
                continue
            month_embs = self.read_month_embeddings(ym)
            for ev in month_events:
                eid = ev.get("event_id")
                if not eid or eid in seen_ids:
                    continue
                if ev.get("archived_from_feed") or ev.get("manually_archived"):
                    continue
                if eid not in month_embs:
                    continue
                if ym not in extra_set and parse_iso_date(ev.get("published_date")) < cutoff:
                    continue
                vec = month_embs[eid]
                if vec.size > 0:
                    seen_ids.add(eid)
                    events_out.append(ev)
                    vecs_out.append(_l2_normalize_vec(vec))

        if not vecs_out:
            return [], np.zeros((0, 0), dtype=np.float32)
        target_dim = vecs_out[-1].shape[0]
        aligned = [(e, v) for e, v in zip(events_out, vecs_out) if v.shape[0] == target_dim]
        if not aligned:
            return [], np.zeros((0, 0), dtype=np.float32)
        return [x[0] for x in aligned], np.vstack([x[1] for x in aligned]).astype(np.float32)
