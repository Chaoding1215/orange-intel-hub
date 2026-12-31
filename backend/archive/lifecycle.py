"""Event archiving (hot/cold), tiered auto-archive planning, and batch expiry lifecycle mixin."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import numpy as np

from backend.config_utils import Settings, parse_iso_date, today_utc, utc_now_iso

if TYPE_CHECKING:
    from backend.storage_backend import StorageBackend


class ArchiveLifecycleMixin:
    """Mixin for manual/batch event archiving and tiered auto-archive expiration."""

    settings: Settings
    storage: "StorageBackend"

    if TYPE_CHECKING:

        def list_archive_months(self) -> list[str]: ...
        def read_month_events(self, year_month: str) -> list[dict[str, Any]]: ...
        def write_month_events(self, year_month: str, records: list[dict[str, Any]]) -> str: ...
        def load_state(self) -> dict[str, Any]: ...
        def save_state(self, state: dict[str, Any]) -> None: ...
        def rebuild_active_feed(self, reference_date: date | None = None) -> dict[str, Any]: ...
        def load_active_feed(self, *, include_embeddings: bool = True) -> tuple[dict[str, Any], np.ndarray]: ...
        def unlink_watchlist_from_events(self, watchlist_ids: list[str]) -> int: ...

    def archive_events_active_feed_fast(
        self,
        event_ids: list[str],
        *,
        reason: str = "MANUAL",
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        """Remove target events from hot feed/active_30d.json in a single write without rebuilding parquet/npy."""
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        if not target_ids:
            return {
                "archived_event_ids": [],
                "archived_count": 0,
                "active_remaining": None,
                "affected_months": [],
                "missing_ids": [],
            }

        target_set = set(target_ids)
        now_iso = utc_now_iso()
        affected_months: set[str] = set()
        archived_done: list[str] = []
        active_remaining: int | None = None

        feed = self.storage.read_json("feed/active_30d.json", default=None)
        if isinstance(feed, dict) and isinstance(feed.get("events"), list):
            kept_events: list[dict[str, Any]] = []
            for ev in feed["events"]:
                eid = str(ev.get("event_id") or "")
                if eid in target_set:
                    archived_done.append(eid)
                    ym = ev.get("archive_month") or str(ev.get("published_date") or "")[:7]
                    if ym and len(ym) == 7:
                        affected_months.add(ym)
                else:
                    kept_events.append(ev)

            if archived_done:
                active_cnt = sum(1 for e in kept_events if e.get("heat_status") == "ACTIVE")
                cooling_cnt = sum(1 for e in kept_events if e.get("heat_status") == "COOLING")
                feed["events"] = kept_events
                feed["event_ids"] = [e.get("event_id") for e in kept_events if e.get("event_id")]
                feed["total"] = len(kept_events)
                feed["active_count"] = active_cnt
                feed["cooling_count"] = cooling_cnt
                feed["generated_at"] = now_iso
                self.storage.write_json("feed/active_30d.json", feed)
            active_remaining = len(kept_events)

        archived_unique = list(dict.fromkeys(archived_done))
        missing_ids = [eid for eid in target_ids if eid not in set(archived_unique)]
        return {
            "archived_event_ids": archived_unique,
            "archived_count": len(archived_unique),
            "active_remaining": active_remaining,
            "affected_months": sorted(affected_months),
            "missing_ids": missing_ids,
        }

    def archive_events_monthly_and_finalize(
        self,
        event_ids: list[str],
        months: list[str],
        missing_ids: list[str] | None = None,
        *,
        removed_watchlist_ids: list[str] | None = None,
        reason: str = "MANUAL",
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        """Persist archived flags & optional watchlist unlinks to monthly JSONL archives, then sync embeddings/registry."""
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        target_set = set(target_ids)
        remove_wl_set = {str(w).strip() for w in (removed_watchlist_ids or []) if str(w).strip()}
        now_iso = utc_now_iso()
        ref = reference_date or today_utc()

        target_months: set[str] = {m for m in (months or []) if m and len(m) == 7}
        if missing_ids or not target_months:
            target_months.update(self.list_archive_months()[:3])

        archived_done: list[str] = []
        for ym in sorted(target_months):
            records = self.read_month_events(ym)
            if not records:
                continue
            month_changed = False
            for rec in records:
                eid = rec.get("event_id")
                if remove_wl_set:
                    old_ids = list(rec.get("watchlist_ids") or [])
                    old_primary = rec.get("watchlist_id")
                    new_ids = [w for w in old_ids if w not in remove_wl_set]
                    new_primary = (
                        old_primary
                        if (old_primary and old_primary not in remove_wl_set)
                        else (new_ids[0] if new_ids else None)
                    )
                    if new_ids != old_ids or new_primary != old_primary:
                        rec["watchlist_ids"] = new_ids
                        rec["watchlist_id"] = new_primary
                        month_changed = True
                if eid in target_set:
                    rec["archived_from_feed"] = True
                    rec["manually_archived"] = reason == "MANUAL"
                    rec["archive_reason"] = reason
                    rec["archived_at"] = now_iso
                    month_changed = True
                    if eid not in archived_done:
                        archived_done.append(eid)
            if month_changed:
                self.write_month_events(ym, records)

        feed_payload = self.rebuild_active_feed(reference_date=ref) if archived_done else None
        return {
            "archived_event_ids": archived_done,
            "archived_count": len(archived_done),
            "active_remaining": feed_payload.get("total") if isinstance(feed_payload, dict) else None,
        }

    def archive_events(
        self,
        event_ids: list[str],
        *,
        reason: str = "MANUAL",
        reference_date: date | None = None,
        rebuild_feed: bool = True,
    ) -> dict[str, Any]:
        """Archive events out of the active feed while preserving 100% of historical archive records."""
        target_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
        if not target_ids:
            return {"archived_event_ids": [], "archived_count": 0}

        target_set = set(target_ids)
        now_iso = utc_now_iso()
        ref = reference_date or today_utc()
        affected_months: set[str] = set()

        # Locate affected months from active_30d first to minimize storage reads
        feed = self.storage.read_json("feed/active_30d.json", default=None)
        if isinstance(feed, dict) and isinstance(feed.get("events"), list):
            for ev in feed["events"]:
                if ev.get("event_id") in target_set:
                    ym = ev.get("archive_month") or str(ev.get("published_date") or "")[:7]
                    if ym and len(ym) == 7:
                        affected_months.add(ym)

        if not affected_months:
            affected_months.update(self.list_archive_months()[:3])

        archived_done: list[str] = []
        for ym in sorted(affected_months):
            records = self.read_month_events(ym)
            if not records:
                continue
            month_changed = False
            for rec in records:
                eid = rec.get("event_id")
                if eid in target_set:
                    rec["archived_from_feed"] = True
                    rec["manually_archived"] = reason == "MANUAL"
                    rec["archive_reason"] = reason
                    rec["archived_at"] = now_iso
                    month_changed = True
                    if eid not in archived_done:
                        archived_done.append(eid)
            if month_changed:
                self.write_month_events(ym, records)

        feed_payload = self.rebuild_active_feed(reference_date=ref) if (rebuild_feed and archived_done) else None
        return {
            "archived_event_ids": archived_done,
            "archived_count": len(archived_done),
            "active_remaining": feed_payload.get("total") if isinstance(feed_payload, dict) else None,
        }

    def compute_auto_archive_candidates(
        self,
        watchlist: list[dict[str, Any]],
        *,
        active_events: list[dict[str, Any]] | None = None,
        reference_date: date | None = None,
        auto_archive_days: int | None = None,
        high_importance_threshold: int = 4,
        high_importance_retention_days: int | None = None,
    ) -> dict[str, Any]:
        """Tiered auto-archive policy:
        - Watchlist-protected ('保持关注' extended & within due date): protected from auto-archive.
        - High-priority strategic cards (importance >= 4): retained for full active window (default 30d: 0-14d ACTIVE / 15-30d COOLING), archived only when age_days > 30.
        - Standard cards (importance <= 3): auto-archived when age_days > auto_archive_days (default 7d).
        """
        ref = reference_date or today_utc()
        threshold = max(
            1, int(auto_archive_days if auto_archive_days is not None else self.settings.auto_archive_days)
        )
        high_imp_min = max(1, min(5, int(high_importance_threshold)))
        high_retention = max(
            threshold,
            int(
                high_importance_retention_days
                if high_importance_retention_days is not None
                else self.settings.active_window_days
            ),
        )

        if active_events is None:
            feed, _ = self.load_active_feed(include_embeddings=False)
            events = feed.get("events") or []
        else:
            events = active_events

        protected_wl_ids: set[str] = set()
        protected_event_ids: set[str] = set()
        expired_unextended_wl_ids: list[str] = []

        for w in watchlist or []:
            status = str(w.get("status") or "WATCHING").upper()
            if status == "ARCHIVED":
                continue
            wid = str(w.get("id") or "")
            last_upd = parse_iso_date(w.get("last_updated_date") or w.get("created_date"))
            due_raw = w.get("observation_due_date")
            due_d = parse_iso_date(due_raw) if due_raw else (last_upd + timedelta(days=threshold))
            ext_cnt = int(w.get("extended_count", 0))

            if ext_cnt > 0 and ref <= due_d:
                protected_wl_ids.add(wid)
                for eid in w.get("linked_event_ids") or []:
                    protected_event_ids.add(str(eid))
            elif ref > due_d and ext_cnt == 0:
                expired_unextended_wl_ids.append(wid)

        eligible_event_ids: list[str] = []
        actual_protected_events: set[str] = set()
        high_importance_protected_events: set[str] = set()

        for ev in events:
            if ev.get("archived_from_feed") or ev.get("manually_archived"):
                continue
            eid = str(ev.get("event_id") or "")
            if not eid:
                continue
            ev_wl_ids = set(ev.get("watchlist_ids") or [])
            if ev.get("watchlist_id"):
                ev_wl_ids.add(str(ev["watchlist_id"]))
            is_protected = (eid in protected_event_ids) or bool(ev_wl_ids & protected_wl_ids)
            if is_protected:
                actual_protected_events.add(eid)
                continue

            pub_d = parse_iso_date(ev.get("published_date") or ev.get("published_at"))
            age_days = max(0, (ref - pub_d).days)
            imp = int(ev.get("importance") or 3)
            if imp >= high_imp_min:
                if age_days > high_retention:
                    eligible_event_ids.append(eid)
                elif age_days > threshold:
                    high_importance_protected_events.add(eid)
            else:
                if age_days > threshold:
                    eligible_event_ids.append(eid)

        return {
            "reference_date": ref.isoformat(),
            "threshold_days": threshold,
            "high_importance_threshold": high_imp_min,
            "high_importance_retention_days": high_retention,
            "eligible_event_ids": eligible_event_ids,
            "eligible_count": len(eligible_event_ids),
            "protected_event_ids": sorted(actual_protected_events),
            "protected_count": len(actual_protected_events),
            "high_importance_protected_event_ids": sorted(high_importance_protected_events),
            "high_importance_protected_count": len(high_importance_protected_events),
            "protected_watchlist_ids": sorted(protected_wl_ids),
            "expired_unextended_watchlist_ids": expired_unextended_wl_ids,
        }

    def run_auto_archive(
        self,
        watchlist: list[dict[str, Any]],
        *,
        reference_date: date | None = None,
        auto_archive_days: int | None = None,
        high_importance_threshold: int = 4,
        high_importance_retention_days: int | None = None,
    ) -> dict[str, Any]:
        """Tiered batch auto-archive: standard ★1-3 (>7d) and expired ★4-5 (>30d) without '保持关注' protection."""
        ref = reference_date or today_utc()
        plan = self.compute_auto_archive_candidates(
            watchlist,
            reference_date=ref,
            auto_archive_days=auto_archive_days,
            high_importance_threshold=high_importance_threshold,
            high_importance_retention_days=high_importance_retention_days,
        )
        eligible_ids = plan["eligible_event_ids"]
        expired_wl_ids = list(plan["expired_unextended_watchlist_ids"])

        archived_event_ids: list[str] = []
        if eligible_ids:
            res = self.archive_events(
                eligible_ids,
                reason="AUTO_TIERED_EXPIRED",
                reference_date=ref,
                rebuild_feed=True,
            )
            archived_event_ids = res["archived_event_ids"]

        # Sync watchlist items: archive watchlists expired >7d without '保持关注' protection
        now_iso = utc_now_iso()
        archived_wl_ids: list[str] = []
        expired_set = set(expired_wl_ids)
        for item in watchlist or []:
            wid = item.get("id")
            if wid in expired_set and str(item.get("status") or "").upper() != "ARCHIVED":
                item["status"] = "ARCHIVED"
                item["archived_at"] = now_iso
                item["archive_reason"] = "AUTO_7D_EXPIRED"
                archived_wl_ids.append(str(wid))

        if archived_wl_ids:
            self.unlink_watchlist_from_events(archived_wl_ids)

        if archived_wl_ids and not archived_event_ids:
            self.rebuild_active_feed(reference_date=ref)

        feed_after, _ = self.load_active_feed(include_embeddings=False)
        state = self.load_state()
        state["last_auto_archive_at"] = now_iso
        state["last_auto_archived_events_count"] = len(archived_event_ids)
        state["last_auto_archived_watchlists_count"] = len(archived_wl_ids)
        state["total_active_30d"] = int(feed_after.get("total", len(feed_after.get("events") or [])))
        self.save_state(state)

        return {
            "reference_date": ref.isoformat(),
            "threshold_days": plan["threshold_days"],
            "high_importance_threshold": plan["high_importance_threshold"],
            "high_importance_retention_days": plan["high_importance_retention_days"],
            "archived_event_ids": archived_event_ids,
            "archived_events_count": len(archived_event_ids),
            "archived_watchlist_ids": archived_wl_ids,
            "archived_watchlists_count": len(archived_wl_ids),
            "protected_events_count": plan["protected_count"],
            "high_importance_protected_count": plan["high_importance_protected_count"],
            "active_remaining": int(feed_after.get("total", len(feed_after.get("events") or []))),
        }
