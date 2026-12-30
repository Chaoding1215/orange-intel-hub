"""Watchlist finite-state machine & missed-run lookback / daily refresh batch tracking.

Strict guardrail: Watchlist items are NEVER auto-archived by this module.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from typing import Any

from backend.config_utils import (
    parse_iso_date,
    parse_iso_datetime,
    today_utc,
    utc_now,
    utc_now_iso,
)


def enrich_watchlist_item(
    item: dict[str, Any],
    *,
    reference_date: date | None = None,
    expire_days: int = 7,
) -> dict[str, Any]:
    """Compute live silent_days, days_until_due, and sink flag without mutating ARCHIVED items."""
    ref = reference_date or today_utc()
    out = dict(item)
    last_upd = parse_iso_date(out.get("last_updated_date") or out.get("created_date"))
    due_raw = out.get("observation_due_date")
    due_d = parse_iso_date(due_raw) if due_raw else (last_upd + timedelta(days=expire_days))
    out["observation_due_date"] = due_d.isoformat()

    silent_days = max(0, (ref - last_upd).days)
    days_until_due = (due_d - ref).days
    out["silent_days"] = silent_days
    out["days_until_due"] = days_until_due

    status = str(out.get("status") or "WATCHING").upper()
    if status != "ARCHIVED":
        if ref > due_d:
            status = "EXPIRED_PENDING_ARCHIVE"
        elif status == "EXPIRED_PENDING_ARCHIVE" and ref <= due_d:
            status = "ACTIVE"
    out["status"] = status
    out["is_expired_sink"] = status == "EXPIRED_PENDING_ARCHIVE"
    return out


def update_watchlist_after_check(
    watchlist: list[dict[str, Any]],
    hits_by_id: dict[str, list[str]],
    *,
    checked_ids: set[str] | None = None,
    reference_date: date | None = None,
    expire_days: int = 7,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Apply post-refresh Watchlist state transitions. Never auto-archives."""
    ref = reference_date or today_utc()
    now_iso = utc_now_iso()
    updated: list[dict[str, Any]] = []
    hit_details: list[dict[str, Any]] = []
    expired_ids: list[str] = []

    for raw in watchlist:
        item = dict(raw)
        wid = item["id"]
        status = str(item.get("status") or "WATCHING").upper()

        if status == "ARCHIVED":
            updated.append(item)
            continue

        if checked_ids is None or wid in checked_ids:
            item["last_checked_at"] = now_iso

        new_event_ids = hits_by_id.get(wid) or []
        if new_event_ids:
            existing_links = list(item.get("linked_event_ids") or [])
            for eid in new_event_ids:
                if eid not in existing_links:
                    existing_links.append(eid)
            item["linked_event_ids"] = existing_links
            item["last_updated_date"] = ref.isoformat()
            item["observation_due_date"] = (ref + timedelta(days=expire_days)).isoformat()
            item["status"] = "ACTIVE"
            hit_details.append(
                {
                    "watchlist_id": wid,
                    "title": item.get("title", ""),
                    "new_event_ids": new_event_ids,
                }
            )
        else:
            last_upd = parse_iso_date(item.get("last_updated_date") or item.get("created_date"))
            due_raw = item.get("observation_due_date")
            due_d = parse_iso_date(due_raw) if due_raw else (last_upd + timedelta(days=expire_days))
            item["observation_due_date"] = due_d.isoformat()
            if ref > due_d:
                item["status"] = "EXPIRED_PENDING_ARCHIVE"
                expired_ids.append(wid)
            elif status == "ACTIVE" and (ref - last_upd).days >= 2:
                item["status"] = "WATCHING"

        updated.append(item)

    return updated, hit_details, expired_ids


def extend_watchlist_item(
    watchlist: list[dict[str, Any]],
    item_id: str,
    *,
    extend_days: int = 7,
    reference_date: date | None = None,
) -> dict[str, Any] | None:
    """Extend observation_due_date by +7d and immediately recall item to front screen as ACTIVE."""
    ref = reference_date or today_utc()
    for item in watchlist:
        if item.get("id") == item_id:
            current_due = parse_iso_date(item.get("observation_due_date")) if item.get("observation_due_date") else ref
            base_date = max(ref, current_due)
            item["observation_due_date"] = (base_date + timedelta(days=extend_days)).isoformat()
            item["extended_count"] = int(item.get("extended_count", 0)) + 1
            item["status"] = "ACTIVE"
            item["last_checked_at"] = utc_now_iso()
            return enrich_watchlist_item(item, reference_date=ref, expire_days=extend_days)
    return None


def archive_watchlist_item(
    watchlist: list[dict[str, Any]],
    item_id: str,
    *,
    reason: str = "MANUAL",
) -> dict[str, Any] | None:
    """Move a watchlist item out of active hotspot monitoring into ARCHIVED history."""
    for item in watchlist:
        if item.get("id") == item_id:
            item["status"] = "ARCHIVED"
            item["archived_at"] = utc_now_iso()
            item["archive_reason"] = reason
            return item
    return None


def unfollow_watchlist_item(watchlist: list[dict[str, Any]], item_id: str) -> dict[str, Any] | None:
    """Remove a watchlist item from the hotspot panel via user unfollow (recoverable in history)."""
    return archive_watchlist_item(watchlist, item_id, reason="UNFOLLOWED")


def reactivate_watchlist_item(
    watchlist: list[dict[str, Any]],
    item_id: str,
    *,
    expire_days: int = 7,
    reference_date: date | None = None,
) -> dict[str, Any] | None:
    """Restore an ARCHIVED watchlist item back to ACTIVE monitoring."""
    ref = reference_date or today_utc()
    for item in watchlist:
        if item.get("id") == item_id:
            item["status"] = "ACTIVE"
            item["last_updated_date"] = ref.isoformat()
            item["observation_due_date"] = (ref + timedelta(days=expire_days)).isoformat()
            item["last_checked_at"] = utc_now_iso()
            item.pop("archived_at", None)
            return enrich_watchlist_item(item, reference_date=ref, expire_days=expire_days)
    return None


def compute_lookback_hours(state: dict[str, Any], now: datetime | None = None, max_hours: int = 72) -> int:
    """Calculate recovery lookback window in hours from state.last_run_at (capped at 72h)."""
    current = now or utc_now()
    last_run_raw = state.get("last_run_at")
    if not last_run_raw:
        return min(48, max_hours)
    try:
        last_dt = parse_iso_datetime(last_run_raw)
        elapsed_hours = (current - last_dt).total_seconds() / 3600.0
        if elapsed_hours <= 0:
            return 24
        return int(min(max_hours, max(24, math.ceil(elapsed_hours + 2.0))))
    except Exception:
        return min(48, max_hours)


def update_daily_refresh_batches(
    prev_state: dict[str, Any],
    run_date: str,
    run_touched_ids: list[str],
    max_batches: int = 14,
    max_ids_per_batch: int = 50,
    *,
    inserted_event_ids: list[str] | None = None,
    merged_event_ids: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Maintain chronological non-empty daily refresh batches (newest date first)."""
    batches_by_date: dict[str, dict[str, list[str]]] = {}
    raw_batches = prev_state.get("daily_refresh_batches")
    if isinstance(raw_batches, list) and raw_batches:
        for entry in raw_batches:
            if not isinstance(entry, dict):
                continue
            d = str(entry.get("date") or "")[:10]
            ids = list(dict.fromkeys(str(eid) for eid in (entry.get("event_ids") or []) if eid))
            ins_ids = list(dict.fromkeys(str(eid) for eid in (entry.get("inserted_event_ids") or []) if eid))
            mrg_ids = list(dict.fromkeys(str(eid) for eid in (entry.get("merged_event_ids") or []) if eid))
            if len(d) == 10 and ids:
                cur = batches_by_date.setdefault(d, {"event_ids": [], "inserted_event_ids": [], "merged_event_ids": []})
                cur["event_ids"] = list(dict.fromkeys(cur["event_ids"] + ids))[:max_ids_per_batch]
                cur["inserted_event_ids"] = list(dict.fromkeys(cur["inserted_event_ids"] + ins_ids))[:max_ids_per_batch]
                cur["merged_event_ids"] = list(dict.fromkeys(cur["merged_event_ids"] + mrg_ids))[:max_ids_per_batch]
    else:
        prev_ids = list(dict.fromkeys(str(eid) for eid in (prev_state.get("last_daily_refreshed_event_ids") or []) if eid))
        prev_ins = list(dict.fromkeys(str(eid) for eid in (prev_state.get("last_daily_inserted_event_ids") or []) if eid))
        prev_mrg = list(dict.fromkeys(str(eid) for eid in (prev_state.get("last_daily_merged_event_ids") or []) if eid))
        prev_date = str(
            prev_state.get("last_daily_content_date")
            or prev_state.get("last_daily_run_at")
            or prev_state.get("last_run_at")
            or ""
        )[:10]
        if len(prev_date) == 10 and prev_ids:
            batches_by_date[prev_date] = {
                "event_ids": prev_ids[:max_ids_per_batch],
                "inserted_event_ids": prev_ins[:max_ids_per_batch],
                "merged_event_ids": prev_mrg[:max_ids_per_batch],
            }

    cleaned_ins = list(dict.fromkeys(str(eid) for eid in (inserted_event_ids or []) if eid))
    cleaned_mrg = list(dict.fromkeys(str(eid) for eid in (merged_event_ids or []) if eid))
    cleaned_touched = list(dict.fromkeys([*(str(eid) for eid in (run_touched_ids or []) if eid), *cleaned_ins, *cleaned_mrg]))
    if len(run_date) == 10 and cleaned_touched:
        cur = batches_by_date.setdefault(run_date, {"event_ids": [], "inserted_event_ids": [], "merged_event_ids": []})
        cur["event_ids"] = list(dict.fromkeys(cleaned_touched + cur["event_ids"]))[:max_ids_per_batch]
        if cleaned_ins:
            cur["inserted_event_ids"] = list(dict.fromkeys(cleaned_ins + cur["inserted_event_ids"]))[:max_ids_per_batch]
        if cleaned_mrg:
            cur["merged_event_ids"] = list(dict.fromkeys(cleaned_mrg + cur["merged_event_ids"]))[:max_ids_per_batch]

    sorted_dates = sorted(batches_by_date.keys(), reverse=True)[:max_batches]
    batches: list[dict[str, Any]] = []
    for d in sorted_dates:
        rec = batches_by_date[d]
        if not rec["event_ids"]:
            continue
        batch_obj: dict[str, Any] = {
            "date": d,
            "event_ids": rec["event_ids"][:max_ids_per_batch],
        }
        if rec["inserted_event_ids"]:
            batch_obj["inserted_event_ids"] = rec["inserted_event_ids"][:max_ids_per_batch]
        if rec["merged_event_ids"]:
            batch_obj["merged_event_ids"] = rec["merged_event_ids"][:max_ids_per_batch]
        batches.append(batch_obj)
    if batches:
        return batches, list(batches[0]["event_ids"]), str(batches[0]["date"])
    return [], [], ""
