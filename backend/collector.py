"""Orange Group intelligence collector: missed-run recovery, Watchlist-first search, multilingual ensemble RSS+Web search, and Round-2 follow-up fan-out."""

from __future__ import annotations

import argparse
import calendar
import logging
import math
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import feedparser
import trafilatura
from pydantic import BaseModel, Field

# Allow running directly as `python backend/collector.py`
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.archive_engine import ArchiveEngine, VALID_BUS, _cosine_similarities, _extract_valid_date_str
from backend.config_utils import (
    Settings,
    load_dimensions,
    load_settings,
    load_taxonomy,
    load_watchlist,
    normalize_terminology,
    parse_iso_date,
    parse_iso_datetime,
    save_watchlist,
    today_utc,
    url_hash,
    utc_now,
    utc_now_iso,
)
from backend.core.security import (
    DEFAULT_MAX_FETCH_BYTES,
    OutboundURLBlockedError,
    PayloadTooLargeError,
    safe_http_fetch,
)
from backend.llm_search_client import LLMSearchClient, SearchResult
from backend.pdf_extractor import extract_pdf_bytes, is_pdf_response, is_pdf_url

logger = logging.getLogger(__name__)

_COLLECTOR_LOCK = threading.RLock()

OFFICIAL_DOMAINS = {
    "orange.com",
    "newsroom.orange.com",
    "techinsights.orange.com",
    "orange-business.com",
    "orangecyberdefense.com",
    "totem-towers.com",
    "sonatel.sn",
    "orange.fr",
    "orange.es",
    "orange.pl",
    "biuroprasowe.orange.pl",
    "orange.be",
    "orange.ro",
    "orange.sk",
    "orange.lu",
    "orange.md",
    "orange.ma",
    "orange.eg",
    "orange.ci",
    "orange.jo",
    "orange.cm",
    "orange.tn",
    "orange.bf",
    "orange.ml",
    "orange.mg",
    "telecom.mu",
    "masorange.es",
    "saladecomunicacion.masorange.es",
}

REGULATOR_DOMAINS = {
    "arcep.fr",
    "anfr.fr",
    "cnmc.es",
    "uke.gov.pl",
    "bipt.be",
    "anrt.ma",
    "ec.europa.eu",
    "berec.europa.eu",
    "amf-france.org",
}

VENDOR_PARTNER_DOMAINS = {
    "ericsson.com",
    "nokia.com",
    "huawei.com",
    "cisco.com",
    "aws.amazon.com",
    "aboutamazon.com",
    "news.microsoft.com",
    "cloud.google.com",
    "mistral.ai",
    "telesat.com",
    "eutelsat.com",
    "capgemini.com",
    "bleucloud.fr",
    "ekinops.com",
    "nvidia.com",
    "qualcomm.com",
    "fortinet.com",
    "paloaltonetworks.com",
}

# Domains known to block plain httpx crawlers or require JS; prefer Tavily cloud raw_content when available
SKIP_LOCAL_FETCH_DOMAINS = {
    "linkedin.com",
    "news.google.com",
    "x.com",
    "twitter.com",
    "ft.com",
}


class ExtractedEntities(BaseModel):
    executives: list[str] = Field(default_factory=list)
    vendors_partners: list[str] = Field(default_factory=list)
    regulators: list[str] = Field(default_factory=list)
    competitors: list[str] = Field(default_factory=list)


class ExtractedEventSchema(BaseModel):
    is_relevant_to_orange: bool = True
    is_relevant_to_watchlist: bool = False
    is_high_signal_intelligence: bool = True
    title: str
    primary_bu: str = "GROUP"
    related_bus: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    importance: int = 3
    summary_points: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    evidence_quote: str = ""
    evidence_quote_zh: str = ""
    language: str = "en"
    published_date: str | None = None
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)


class LocalizedEventItem(BaseModel):
    event_id: str
    title_zh: str
    summary_points_zh: list[str] = Field(default_factory=list)
    evidence_quote_zh: str = ""


class LocalizedBatchSchema(BaseModel):
    items: list[LocalizedEventItem] = Field(default_factory=list)


class StrategicEnrichItem(BaseModel):
    event_id: str
    keep: bool = True
    drop_reason: str = ""
    title_zh: str = ""
    summary_points_zh: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    importance: int = 3
    info_density_score: int = 70


class StrategicEnrichBatchSchema(BaseModel):
    items: list[StrategicEnrichItem] = Field(default_factory=list)


class MultiSourceSynthesisSchema(BaseModel):
    title_zh: str = ""
    summary_points_zh: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    cross_source_synthesis: str = ""
    importance: int = 4
    info_density_score: int = 85


class FollowupQueryItem(BaseModel):
    query: str
    language: str = "en"
    primary_bu: str = "GROUP"


class FollowupQueriesSchema(BaseModel):
    queries: list[FollowupQueryItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Watchlist State Machine (Strict: NEVER auto-archive)
# ---------------------------------------------------------------------------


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


def archive_watchlist_item(watchlist: list[dict[str, Any]], item_id: str, *, reason: str = "MANUAL") -> dict[str, Any] | None:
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


# ---------------------------------------------------------------------------
# Missed-Run Window Self-Healing
# ---------------------------------------------------------------------------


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
    """Maintain chronological non-empty daily refresh batches (newest date first).

    - Preserves separate `inserted_event_ids` (new cards) and `merged_event_ids` (existing cards
      that gained new sources on `run_date`) alongside combined `event_ids` for backward compatibility.
    - When `run_touched_ids` is empty, preserves prior batches untouched so previous daily-refreshed
      pins remain intact when today has no new refreshed content.
    """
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
        prev_ids = list(
            dict.fromkeys(
                str(eid) for eid in (prev_state.get("last_daily_refreshed_event_ids") or []) if eid
            )
        )
        prev_ins = list(
            dict.fromkeys(
                str(eid) for eid in (prev_state.get("last_daily_inserted_event_ids") or []) if eid
            )
        )
        prev_mrg = list(
            dict.fromkeys(
                str(eid) for eid in (prev_state.get("last_daily_merged_event_ids") or []) if eid
            )
        )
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


# ---------------------------------------------------------------------------
# Source Classification & Webpage Content Extraction (Cloud Raw + trafilatura)
# ---------------------------------------------------------------------------


def infer_source_channel(url: str, source_name: str = "") -> str:
    host = urlparse(url).netloc.lower() if url else ""
    if host.startswith("www."):
        host = host[4:]
    if any(host == d or host.endswith("." + d) for d in OFFICIAL_DOMAINS):
        return "OFFICIAL"
    if any(host == d or host.endswith("." + d) for d in VENDOR_PARTNER_DOMAINS):
        return "VENDOR"
    lower_name = source_name.lower()
    if "orange" in lower_name and ("newsroom" in lower_name or "official" in lower_name or "press" in lower_name or "business" in lower_name):
        return "OFFICIAL"
    if any(host == d or host.endswith("." + d) for d in REGULATOR_DOMAINS) or "arcep" in lower_name or "anfr" in lower_name or "cnmc" in lower_name or "uke" in lower_name:
        return "PARTNER"
    return "MAINSTREAM_MEDIA"


_MONTH_NAME_MAP = {
    "jan": 1, "january": 1, "janvier": 1, "enero": 1, "styczeń": 1, "stycznia": 1,
    "feb": 2, "february": 2, "février": 2, "fevrier": 2, "febrero": 2,
    "mar": 3, "march": 3, "mars": 3, "marzo": 3,
    "apr": 4, "april": 4, "avril": 4, "abril": 4,
    "may": 5, "mai": 5, "mayo": 5,
    "jun": 6, "june": 6, "juin": 6, "junio": 6,
    "jul": 7, "july": 7, "juillet": 7, "julio": 7,
    "aug": 8, "august": 8, "août": 8, "aout": 8, "agosto": 8,
    "sep": 9, "sept": 9, "september": 9, "septembre": 9, "septiembre": 9,
    "oct": 10, "october": 10, "octobre": 10, "octubre": 10,
    "nov": 11, "november": 11, "novembre": 11, "noviembre": 11,
    "dec": 12, "december": 12, "décembre": 12, "decembre": 12, "diciembre": 12,
}

_DOMAIN_LIKE_TITLE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$", flags=re.IGNORECASE)


def _normalize_plausible_date(raw: str | None) -> str | None:
    """Validate and normalize a date string to YYYY-MM-DD within plausible news range [2015-01-01, today+1d]."""
    if not raw:
        return None
    d_str = _extract_valid_date_str(raw)
    if not d_str:
        s = str(raw).strip()
        # Support "July 29, 2026" / "Jul 29 2026"
        m_mdy = re.search(
            r"\b([A-Za-zÀ-ÿ]{3,12})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
            s,
            flags=re.IGNORECASE,
        )
        if m_mdy:
            mo = _MONTH_NAME_MAP.get(m_mdy.group(1).lower())
            if mo:
                try:
                    d_str = date(int(m_mdy.group(3)), mo, int(m_mdy.group(2))).isoformat()
                except ValueError:
                    d_str = None
        if not d_str:
            # Support "29 July 2026" / "15 décembre 2026"
            m_dmy = re.search(
                r"\b(\d{1,2})(?:er|st|nd|rd|th)?\s+([A-Za-zÀ-ÿ]{3,12})\.?,?\s+(20\d{2})\b",
                s,
                flags=re.IGNORECASE,
            )
            if m_dmy:
                mo = _MONTH_NAME_MAP.get(m_dmy.group(2).lower())
                if mo:
                    try:
                        d_str = date(int(m_dmy.group(3)), mo, int(m_dmy.group(1))).isoformat()
                    except ValueError:
                        d_str = None
    if not d_str:
        return None
    try:
        parsed = date.fromisoformat(d_str)
        max_allowed = today_utc() + timedelta(days=1)
        if date(2015, 1, 1) <= parsed <= max_allowed:
            return parsed.isoformat()
    except ValueError:
        return None
    return None


def extract_url_published_date(url: str) -> str | None:
    """Extract YYYY-MM-DD publication date embedded in a URL path (e.g. /2026/07/29/ or /2026-07-29)."""
    if not url:
        return None
    path = urlparse(url).path or ""
    m = re.search(r"/(20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])(?:/|-|_|\.| |$)", path)
    if m:
        return _normalize_plausible_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
    return None


def _extract_header_date_from_text(text: str) -> str | None:
    """Scan only the leading header lines of extracted cloud markdown for an explicit publication date."""
    if not text:
        return None
    head = text[:650]
    for ln in head.splitlines()[:12]:
        clean = ln.strip()
        if not clean or len(clean) > 120:
            continue
        # Match standalone date line or explicit published/date prefix (avoid narrative sentences mentioning future dates)
        if re.match(
            r"^(?:published(?:\s+on)?|posted(?:\s+on)?|date|publi[ée]\s+le|publicado(?:\s+el)?)?\s*[:\-|]?\s*"
            r"(?:[A-Za-zÀ-ÿ]{3,12}\.?\s+\d{1,2},?\s+20\d{2}|\d{1,2}\s+[A-Za-zÀ-ÿ]{3,12}\.?\s+20\d{2}|20\d{2}-\d{2}-\d{2})"
            r"(?:\s*[|·\-–•].{0,45})?$",
            clean,
            flags=re.IGNORECASE,
        ):
            d = _normalize_plausible_date(clean)
            if d:
                return d
    return None


def extract_html_publication_metadata(html: str, url: str = "") -> dict[str, str | None]:
    """Extract canonical publication date (YYYY-MM-DD) and page title from HTML metadata & trafilatura."""
    pub_date: str | None = None
    page_title: str | None = None
    if not html:
        return {"published_date": extract_url_published_date(url), "page_title": None}

    head_slice = html[:120000]

    # 1. JSON-LD "datePublished" (preferred: strictly publication date, not last-modified)
    m_ld = re.search(r'"datePublished"\s*:\s*"([^"]{8,45})"', head_slice, flags=re.IGNORECASE)
    if m_ld:
        pub_date = _normalize_plausible_date(m_ld.group(1))

    # 2. Standard HTML <meta> publication date tags
    if not pub_date:
        meta_patterns = [
            r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|og:article:published_time|'
            r'pubdate|publishdate|publish-date|datePublished|DC\.date\.issued|sailthru\.date|parsely-pub-date|'
            r'cXenseParse:recs:publishtime)["\'][^>]+content=["\']([^"\']{8,45})["\']',
            r'<meta[^>]+content=["\']([^"\']{8,45})["\'][^>]+(?:property|name|itemprop)=["\']'
            r'(?:article:published_time|og:article:published_time|pubdate|publishdate|publish-date|'
            r'datePublished|DC\.date\.issued|sailthru\.date|parsely-pub-date|cXenseParse:recs:publishtime)["\']',
        ]
        for pat in meta_patterns:
            m_meta = re.search(pat, head_slice, flags=re.IGNORECASE)
            if m_meta:
                pub_date = _normalize_plausible_date(m_meta.group(1))
                if pub_date:
                    break

    # 3. trafilatura.extract_metadata (covers OpenGraph, JSON-LD, byline dates, <time>, and title)
    try:
        meta = trafilatura.extract_metadata(html, default_url=url or None)
        if meta is not None:
            if not pub_date and getattr(meta, "date", None):
                pub_date = _normalize_plausible_date(str(meta.date))
            raw_t = getattr(meta, "title", None)
            if raw_t and str(raw_t).strip() and not _DOMAIN_LIKE_TITLE_RE.match(str(raw_t).strip()):
                page_title = str(raw_t).strip()[:240]
    except Exception as exc:
        logger.debug("trafilatura.extract_metadata failed for %s: %s", url, exc)

    # 4. Fallback <time datetime="...">
    if not pub_date:
        m_time = re.search(r'<time[^>]+datetime=["\']([^"\']{8,45})["\']', head_slice, flags=re.IGNORECASE)
        if m_time:
            pub_date = _normalize_plausible_date(m_time.group(1))

    # 5. URL path date fallback
    if not pub_date and url:
        pub_date = extract_url_published_date(url)

    return {"published_date": pub_date, "page_title": page_title}


def fetch_article_document(
    url: str,
    fallback_text: str = "",
    *,
    raw_content_hint: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fetch HTML or PDF document text + publication date metadata (pypdf + Tavily/trafilatura)."""
    cloud_text = (raw_content_hint or "").strip()
    url_date = extract_url_published_date(url)
    header_date = _extract_header_date_from_text(cloud_text) or _extract_header_date_from_text(fallback_text)
    inferred_date = url_date or header_date

    if not url or not url.startswith(("http://", "https://")):
        return {
            "text": cloud_text or fallback_text.strip(),
            "content_type": "html",
            "page_count": 0,
            "published_date": inferred_date,
            "page_title": None,
        }

    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    url_looks_pdf = is_pdf_url(url)
    if not url_looks_pdf:
        if len(cloud_text) >= 450:
            return {
                "text": cloud_text,
                "content_type": "html",
                "page_count": 0,
                "published_date": inferred_date,
                "page_title": None,
            }
        if any(host == d or host.endswith("." + d) for d in SKIP_LOCAL_FETCH_DOMAINS):
            return {
                "text": cloud_text or fallback_text.strip(),
                "content_type": "html",
                "page_count": 0,
                "published_date": inferred_date,
                "page_title": None,
            }

    html_meta: dict[str, str | None] = {"published_date": inferred_date, "page_title": None}
    try:
        resp = safe_http_fetch(
            url,
            method="GET",
            timeout=timeout,
            connect_timeout=8.0,
            max_bytes=DEFAULT_MAX_FETCH_BYTES,
            truncate_on_limit=False,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )
        if resp.status_code == 200 and resp.content:
            ct = resp.headers.get("content-type", "")
            if is_pdf_response(url, ct, resp.content):
                pdf_info = extract_pdf_bytes(resp.content, max_bytes=DEFAULT_MAX_FETCH_BYTES)
                if pdf_info["text"]:
                    return {
                        "text": pdf_info["text"],
                        "content_type": "pdf",
                        "page_count": pdf_info["page_count"],
                        "published_date": _normalize_plausible_date(pdf_info.get("published_date")) or inferred_date,
                        "page_title": (pdf_info.get("title") or "").strip() or None,
                    }
            elif resp.text:
                html_meta = extract_html_publication_metadata(resp.text, url=resp.url or url)
                extracted = trafilatura.extract(
                    resp.text,
                    url=url,
                    output_format="markdown",
                    include_comments=False,
                    include_tables=True,
                )
                if extracted and len(extracted.strip()) >= max(80, len(cloud_text)):
                    return {
                        "text": extracted.strip(),
                        "content_type": "html",
                        "page_count": 0,
                        "published_date": html_meta.get("published_date") or inferred_date,
                        "page_title": html_meta.get("page_title"),
                    }
    except (OutboundURLBlockedError, PayloadTooLargeError) as exc:
        logger.warning("Blocked or oversized outbound fetch for %s: %s", url, exc)
    except Exception as exc:
        logger.debug("fetch_article_document failed for %s: %s", url, exc)

    return {
        "text": cloud_text or fallback_text.strip(),
        "content_type": "pdf" if url_looks_pdf else "html",
        "page_count": 0,
        "published_date": html_meta.get("published_date") or inferred_date,
        "page_title": html_meta.get("page_title"),
    }


def fetch_article_text(
    url: str,
    fallback_text: str = "",
    *,
    raw_content_hint: str = "",
    timeout: float = 12.0,
) -> str:
    """Backward-compatible wrapper returning extracted text for HTML or PDF URLs."""
    return fetch_article_document(
        url,
        fallback_text=fallback_text,
        raw_content_hint=raw_content_hint,
        timeout=timeout,
    )["text"]


ORANGE_IDENTITY_REGEX = re.compile(
    r"(?:(?<![a-z])orange|masorange|\bsonatel\b|\bsosh\b|\btotem\b|\bmax\s+it\b|"
    r"\bbleu\s+cloud\b|\bcloud\s+souverain\s+bleu\b|\bmauritius\s+telecom\b|"
    r"\bheydemann\b|\bmousnier[- ]lompr[eé]\b|\bh[eé]nique\b|\bspenger\b|\byasser\s+shaker\b|"
    r"أورنج|橙色集团|奥兰治|玛斯奥兰治|毛里求斯电信|索纳特尔)",
    flags=re.IGNORECASE,
)


def _has_orange_identity_signal(text: str) -> bool:
    """Return True if text explicitly references Orange Group, its subsidiaries, or executives."""
    return bool(ORANGE_IDENTITY_REGEX.search(text or ""))


def _is_orange_keyword_hit(text: str, bu_keywords: list[str], executives: list[str]) -> bool:
    lowered = text.lower()
    if _has_orange_identity_signal(text):
        return True
    for kw in bu_keywords + executives:
        if kw and kw.lower() in lowered:
            return True
    return False


NOISE_TITLE_OR_URL_PATTERNS = [
    r"forfait\s+sans\s+engagement",
    r"\bbon(?:s)?\s+plan(?:s)?\b",
    r"\bblack\s+friday\b",
    r"\bcode\s+promo\b",
    r"\bpromo(?:tion)?\s+mobile\b",
    r"\bbull\s+call\b",
    r"\bstock\s+(?:surge|rally|soars|jumps)\b",
    r"\bprice\s+target\b",
    r"\bbuy\s+or\s+sell\b",
    r"\bhow\s+to\s+(?:cancel|activate|reset)\b",
    r"无合约套餐",
    r"终端优惠活动",
    r"手机套餐.*优惠",
    r"股票看涨",
    r"看涨呼吁",
    r"优惠促销",
    r"套餐推荐",
    r"/cartes-de-couverture",
    r"/boutique/",
    r"/shop/",
    r"/assistance/",
    r"/aide/",
    r"/tarifs/",
    r"/forfait",
    r"/knowledge/company/",
    r"/login",
    r"/signup",
    # Directory / author / pagination / press-review digest / taxonomy index pages
    r"/auteurs?/",
    r"/authors?/",
    r"/page/\d+(?:/|\?|\s|$)",
    r"/la-revue-de-presse/",
    r"les-titres-de-la-presse",
    r"/(?:tag|tags|category|categories|topic|topics|dossier|dossiers)/[^/\s]+/?(?:\?|\s|$)",
    r"/search(?:/|\?|\s|$)",
]

# Bare section/directory landing paths (with or without query parameters, no article slug)
_INDEX_LANDING_PATH_RE = re.compile(
    r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?(?:/(?:insights|news|press|media|corporate|group|about|resources|ressources))?"
    r"/(?:newsroom|news|press|press-releases|media|actualites|actualités|"
    r"communiques-de-presse|blog|articles|insights|investors|publications|releases)$",
    flags=re.IGNORECASE,
)

STRATEGIC_SIGNAL_TERMS = [
    "strategy", "stratégie", "estrategia", "trust the future", "capex", "ebitda",
    "revenue", "chiffre d'affaires", "m&a", "acquisition", "buyout", "consolidation",
    "synerg", "sovereign cloud", "cloud souverain", "bleu", "live intelligence",
    "alternative wan", "evolution platform", "cyberdefense", "5g sa", "ai-ran",
    "open ran", "ai-native", "cuivre", "copper", "extinction 2g", "2g shutdown",
    "arcep", "anfr", "cnmc", "anrt", "uke", "digital networks act", "european commission",
    "regulator", "spectrum", "fréquences", "satellite", "leo", "telesat", "eutelsat",
    "starlink", "subsea", "câble sous-marin", "totem", "fiberco", "ftth",
    "orange money", "max it", "sonatel", "contract", "partnership", "consortium",
    "joint venture", "investment", "investissement", "inversión", "ceo", "heydemann",
    "mousnier-lompré", "hénique", "spenger", "shaker", "ericsson", "nokia", "huawei",
    "mistral", "aws", "microsoft", "google cloud", "quantum", "data center",
]


def _is_low_value_page(url: str, title: str, blocked_domains: list[str] | None = None) -> bool:
    """Reject consumer retail promo pages, directory/author/digest index pages, stock-tip clickbait, and blocked domains."""
    lower_u = (url or "").lower()
    lower_t = (title or "").lower()
    parsed = urlparse(lower_u)
    host = parsed.netloc
    if host.startswith("www."):
        host = host[4:]

    for bd in (blocked_domains or []):
        bd_l = bd.lower()
        if host == bd_l or host.endswith("." + bd_l):
            return True

    combined = f"{lower_u} {lower_t}"
    for pat in NOISE_TITLE_OR_URL_PATTERNS:
        if re.search(pat, combined, flags=re.IGNORECASE):
            return True

    clean_path = (parsed.path or "").rstrip("/")
    if _INDEX_LANDING_PATH_RE.match(clean_path):
        return True
    # Reject query-paginated shallow index pages (e.g. ?page=2, ?paged=3) lacking an article slug
    if re.search(r"(?:^|&)(?:page|paged)=\d+", parsed.query or "") and clean_path.count("/") <= 2:
        return True
    if parsed.path in ("", "/") and len(title or "") < 35:
        return True
    return False


def evaluate_source_quality(
    *,
    url: str,
    title: str,
    text: str,
    source_name: str = "",
    quality_policy: dict[str, Any] | None = None,
    is_watchlist_hit: bool = False,
) -> dict[str, Any]:
    """Score source information density (0-100) and reject thin/retail/clickbait noise."""
    policy = quality_policy or {}
    min_score = int(policy.get("min_density_score", 45))
    blocked = policy.get("blocked_domains") or []
    tier1_domains = [d.lower() for d in (policy.get("tier1_authority_domains") or [])]
    corroborating_only_domains = [d.lower() for d in (policy.get("corroborating_only_domains") or [])]

    if _is_low_value_page(url, title, blocked_domains=blocked):
        return {
            "passed": False,
            "density_score": 10,
            "authority_tier": "BLOCKED",
            "corroborating_only": False,
            "reason": "blocked_domain_or_retail_promo_pattern",
        }

    host = urlparse((url or "").lower()).netloc
    if host.startswith("www."):
        host = host[4:]
    lower_src = (source_name or "").lower()

    is_corroborating_domain = any(
        host == d or host.endswith("." + d) for d in corroborating_only_domains
    )

    score = 22
    is_tier1 = any(host == d or host.endswith("." + d) for d in tier1_domains) or any(
        brand in lower_src
        for brand in (
            "orange newsroom", "orange business", "reuters", "bloomberg", "financial times",
            "les echos", "les échos", "light reading", "mobile world live", "telecomtv",
            "capacity", "total telecom", "euractiv", "agence ecofin", "cinco días",
            "developing telecoms", "arcep", "anfr", "isg",
        )
    )
    channel = infer_source_channel(url, source_name)
    if is_tier1 or channel == "OFFICIAL":
        score += 30
        authority_tier = "TIER1"
    elif channel in ("VENDOR", "PARTNER"):
        score += 22
        authority_tier = "TIER1_5"
    elif is_corroborating_domain:
        score -= 4
        authority_tier = "TIER3_CORROBORATING_ONLY"
    else:
        score += 10
        authority_tier = "TIER2"

    # Body depth check
    body_len = len((text or "").strip())
    if body_len >= 1500:
        score += 22
    elif body_len >= 700:
        score += 16
    elif body_len >= 320:
        score += 10
    elif body_len >= 160:
        score += 3
    else:
        score -= 15

    # Quantitative evidence density (EUR/USD/millions/billions/percentages/years)
    combined = f"{title} {text[:4000]}"
    quant_hits = len(
        re.findall(
            r"(?:\d+(?:[\.,]\d+)?\s*(?:%|€|\$|million|billion|milliard|M€|B€|GHz|Gbps|sites|abonnés|clients|万|亿))",
            combined,
            flags=re.IGNORECASE,
        )
    )
    score += min(12, quant_hits * 3)

    # Strategic telecom signal richness
    lower_comb = combined.lower()
    strat_hits = sum(1 for term in STRATEGIC_SIGNAL_TERMS if term in lower_comb)
    score += min(16, strat_hits * 3)

    if is_watchlist_hit:
        score += 8

    density_score = max(0, min(100, int(score)))
    corroborating_only = bool(is_corroborating_domain and not is_watchlist_hit and density_score < 76)
    # Reject very thin non-Tier1 blurbs even if keywords match
    if body_len < 140 and authority_tier in ("TIER2", "TIER3_CORROBORATING_ONLY") and not is_watchlist_hit:
        return {
            "passed": False,
            "density_score": min(density_score, 35),
            "authority_tier": authority_tier,
            "corroborating_only": corroborating_only,
            "reason": "too_thin_non_authoritative_blurb",
        }

    passed = density_score >= min_score
    return {
        "passed": passed,
        "density_score": density_score,
        "authority_tier": authority_tier,
        "corroborating_only": corroborating_only,
        "reason": "ok" if passed else f"density_below_threshold({density_score}<{min_score})",
    }


# ---------------------------------------------------------------------------
# Collector Engine
# ---------------------------------------------------------------------------


class IntelCollector:
    """Runs Watchlist-first search, 5-BU RSS + Tavily/Brave multilingual ensemble search, Round-2 fan-out, and archival."""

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
        self.terminology_map: dict[str, str] = self.taxonomy.get("terminology_map") or {}
        self.quality_policy: dict[str, Any] = self.taxonomy.get("quality_policy") or {}

    def _extract_structured_event(
        self,
        *,
        raw_title: str,
        raw_text: str,
        source_name: str,
        original_url: str,
        published_at_hint: str | None,
        hint_bu: str,
        dimensions: list[dict[str, Any]],
        watchlist_item: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Call Gemini structured JSON output to normalize, summarize (3 CN bullets), tag, and extract quote."""
        dim_desc = "\n".join(
            f"- {d['code']} ({d['label']}): {d.get('description', '')} | keywords: {', '.join(d.get('keywords', []))}"
            for d in dimensions
        )
        bu_desc = "\n".join(
            f"- {code}: {cfg.get('label')} (executives: {', '.join(cfg.get('executives', []))})"
            for code, cfg in (self.taxonomy.get("business_units") or {}).items()
        )
        wl_context = ""
        if watchlist_item:
            wl_context = (
                f"\nTARGET WATCHLIST TOPIC:\n"
                f"- ID: {watchlist_item['id']}\n"
                f"- Title: {watchlist_item['title']}\n"
                f"- Keywords: {', '.join(watchlist_item.get('keywords', []))}\n"
                "Set is_relevant_to_watchlist=true ONLY if this article genuinely reports on or advances this topic.\n"
            )

        system_instruction = (
            "You are a Chief Telecom Strategy Analyst advising Orange Group leadership (strategy cycle: Trust the Future 2026-2028).\n"
            "STRICT RULES:\n"
            "1. Set is_relevant_to_orange=false if Orange Group (including Orange France, Orange España/MasOrange, Orange Business, Orange Cyberdefense, OMEA/Sonatel/Jordan/Egypt/Morocco, Orange Polska/Belgium/Romania/Slovakia, TOTEM, Bleu, Orange Money/Max it, Orange Concessions, Mauritius Telecom) is NOT a primary subject, direct partner, or directly impacted regulated operator. Competitor-only announcements (e.g., Bell Canada, Vodafone, Telefónica, Deutsche Telekom, AT&T, Verizon, BT, SFR, Bouygues) where Orange is absent or only mentioned in passing/sidebar links MUST set is_relevant_to_orange=false.\n"
            "2. Set is_high_signal_intelligence=false for consumer mobile/broadband retail promos, handset discounts, generic product/tariff landing pages, stock-tip clickbait blogs, newsroom/author directory listing pages, daily multi-headline press roundups, or bare one-line fluff with no strategic/business/regulatory/technical significance.\n"
            "3. Terminology normalization MUST replace: MasOrange/MASORANGE -> Orange España; OBS/Orange Business Services -> Orange Business; Orange MEA -> OMEA.\n"
            "4. `title` MUST be in fluent Simplified Chinese (简体中文).\n"
            "5. `summary_points` MUST contain 3 high-density Simplified Chinese bullet points: [1] 核心事实与量化数据; [2] 背后动因与关键参与方; [3] 执行节奏或边界条件.\n"
            "6. `strategic_significance` (简体中文, 60-110字): 深度剖析该事件本身的战略意义——为何重要？反映了 Orange 在商业模式、区域布局、技术路线或竞争格局中的什么深层动向？（严禁简单复述标题或事实！）\n"
            "7. `future_impact` (简体中文, 60-110字): 前瞻研判未来 6-18 个月对 Orange 营收/CapEx、竞品策略、监管走势、供应商生态或跨板块复制的具体影响，并点明 1 个关键观察指标。\n"
            "8. `evidence_quote` MUST be a verbatim excerpt (1-2 sentences) copied directly from the original-language article text, AND `evidence_quote_zh` MUST be its accurate Simplified Chinese translation.\n"
            "9. Tag `dimensions` strictly from the allowed dimension codes below and score `importance` 1-5.\n"
            "10. NEVER output or modify URLs.\n"
            "11. Set `published_date` (YYYY-MM-DD) ONLY to the article's actual original publication date if explicitly present in the metadata or text; if not stated, return null (NEVER fabricate or guess today's date).\n"
        )

        clipped_text = raw_text[:7000]
        prompt = (
            f"BUSINESS UNITS:\n{bu_desc}\n\n"
            f"ALLOWED DIMENSIONS:\n{dim_desc}\n"
            f"{wl_context}\n"
            f"ARTICLE METADATA:\n"
            f"- Source: {source_name}\n"
            f"- Hint BU: {hint_bu}\n"
            f"- Published hint: {published_at_hint or 'unknown'}\n"
            f"- Original Title: {raw_title}\n\n"
            f"ARTICLE CONTENT:\n{clipped_text}\n"
        )

        try:
            parsed = self.llm.generate_json(
                prompt,
                system_instruction=system_instruction,
                response_schema=ExtractedEventSchema,
                deep=False,
                temperature=0.1,
                purpose="article_extract",
            )
        except Exception as exc:
            err_s = str(exc)
            if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s or "daily quota" in err_s.lower():
                logger.info("Gemini quota exhausted, using deterministic rule extractor for %s", original_url)
                return self._fallback_rule_extract(
                    raw_title=raw_title,
                    raw_text=raw_text,
                    source_name=source_name,
                    original_url=original_url,
                    published_at_hint=published_at_hint,
                    hint_bu=hint_bu,
                    dimensions=dimensions,
                    watchlist_item=watchlist_item,
                )
            raise
        if not parsed.get("is_relevant_to_orange", True):
            return None
        if not parsed.get("is_high_signal_intelligence", True):
            logger.info("LLM filtered out low-signal noise: %s", original_url)
            return None
        if watchlist_item and not parsed.get("is_relevant_to_watchlist", False):
            return None

        allowed_dim_codes = {d["code"] for d in dimensions}
        valid_dims = [c for c in (parsed.get("dimensions") or []) if c in allowed_dim_codes]
        if not valid_dims and dimensions:
            valid_dims = ["STRATEGY_TECH" if "STRATEGY_TECH" in allowed_dim_codes else dimensions[0]["code"]]

        primary_bu = str(parsed.get("primary_bu") or hint_bu or "GROUP").upper()
        if primary_bu not in VALID_BUS:
            primary_bu = hint_bu if hint_bu in VALID_BUS else "GROUP"

        related_bus = [b.upper() for b in (parsed.get("related_bus") or []) if b.upper() in VALID_BUS]
        if primary_bu not in related_bus:
            related_bus.insert(0, primary_bu)

        hint_date_str = _normalize_plausible_date(published_at_hint)
        llm_date_str = _normalize_plausible_date(parsed.get("published_date"))
        verified_date_str = hint_date_str or llm_date_str
        date_verified = bool(verified_date_str)
        pub_date_str = verified_date_str or today_utc().isoformat()
        pub_at_final = published_at_hint if hint_date_str else f"{pub_date_str}T00:00:00Z"

        summary_points = [
            normalize_terminology(str(p).strip(), self.terminology_map)
            for p in (parsed.get("summary_points") or [])
            if str(p).strip()
        ][:3]

        return {
            "title": normalize_terminology(parsed.get("title") or raw_title, self.terminology_map),
            "title_original": raw_title,
            "published_at": pub_at_final,
            "published_date": pub_date_str,
            "date_verified": date_verified,
            "primary_bu": primary_bu,
            "related_bus": related_bus,
            "dimensions": valid_dims,
            "importance": max(1, min(5, int(parsed.get("importance") or 3))),
            "summary_points": summary_points,
            "summary": "；".join(summary_points),
            "strategic_significance": normalize_terminology(parsed.get("strategic_significance") or "", self.terminology_map),
            "future_impact": normalize_terminology(parsed.get("future_impact") or "", self.terminology_map),
            "entities": parsed.get("entities") or {},
            "evidence_quote": normalize_terminology(parsed.get("evidence_quote") or "", self.terminology_map),
            "evidence_quote_zh": normalize_terminology(parsed.get("evidence_quote_zh") or "", self.terminology_map),
            "language": (parsed.get("language") or "en").lower(),
            # Strictly hardcode provenance from fetcher/search API (NEVER from LLM!)
            "source_channel": infer_source_channel(original_url, source_name),
            "source_name": source_name,
            "original_url": original_url,
            "watchlist_id": watchlist_item["id"] if watchlist_item else None,
            "watchlist_ids": [watchlist_item["id"]] if watchlist_item else [],
            "verification_status": "VERIFIED",
        }

    def _fallback_rule_extract(
        self,
        *,
        raw_title: str,
        raw_text: str,
        source_name: str,
        original_url: str,
        published_at_hint: str | None,
        hint_bu: str,
        dimensions: list[dict[str, Any]],
        watchlist_item: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Quota-resilient deterministic extractor when Gemini daily free-tier RPD is exhausted."""
        combined_lower = f"{raw_title} {raw_text[:2500]}".lower()
        if not any(t in combined_lower for t in ("orange", "masorange", "sonatel", "sosh", "totem", "أورنج")):
            return None

        if watchlist_item:
            wl_kws = [k.lower() for k in (watchlist_item.get("keywords") or []) if k]
            if wl_kws and not any(
                all(tok in combined_lower for tok in kw.split()[:2]) for kw in wl_kws
            ):
                return None

        # Match dimensions from config/dimensions.json keywords
        matched_dims: list[str] = []
        for dim in dimensions:
            d_kws = [k.lower() for k in (dim.get("keywords") or []) if k]
            if any(kw in combined_lower for kw in d_kws):
                matched_dims.append(dim["code"])
        if not matched_dims and dimensions:
            matched_dims = ["STRATEGY_TECH"]

        # Extract known executives / vendors / regulators
        all_execs = [
            ex
            for cfg in (self.taxonomy.get("business_units") or {}).values()
            for ex in (cfg.get("executives") or [])
        ]
        known_vendors = [
            "Ericsson", "Nokia", "Huawei", "Cisco", "AWS", "Microsoft",
            "Google Cloud", "Mistral AI", "Telesat", "Eutelsat", "Capgemini", "Equitix",
        ]
        known_regs = ["ARCEP", "ANFR", "European Commission", "CNMC", "ANRT", "UKE"]

        found_execs = [e for e in all_execs if e.lower() in combined_lower]
        found_vendors = [v for v in known_vendors if v.lower() in combined_lower]
        found_regs = [r for r in known_regs if r.lower() in combined_lower]

        # Extract 3 clean sentences as summary points + verbatim evidence quote
        cleaned_lines = [
            re.sub(r"\s+", " ", ln).strip()
            for ln in re.split(r"(?<=[\.\!\?。！？])\s+|\n+", raw_text[:2500])
            if 35 <= len(ln.strip()) <= 320 and not ln.strip().startswith(("#", "http", "![", "[", "|"))
        ]
        points = [normalize_terminology(s, self.terminology_map) for s in cleaned_lines[:3]]
        if not points:
            points = [normalize_terminology(raw_title, self.terminology_map)]
        quote = next((s for s in cleaned_lines if "orange" in s.lower() or "masorange" in s.lower()), points[0])

        hint_date_str = _normalize_plausible_date(published_at_hint)
        date_verified = bool(hint_date_str)
        pub_date_str = hint_date_str or today_utc().isoformat()
        pub_at_final = published_at_hint if hint_date_str else f"{pub_date_str}T00:00:00Z"
        primary_bu = hint_bu if hint_bu in VALID_BUS else "GROUP"
        source_channel = infer_source_channel(original_url, source_name)
        importance = 4 if (source_channel == "OFFICIAL" or found_execs or watchlist_item) else 3

        return {
            "title": normalize_terminology(raw_title, self.terminology_map),
            "title_original": raw_title,
            "published_at": pub_at_final,
            "published_date": pub_date_str,
            "date_verified": date_verified,
            "primary_bu": primary_bu,
            "related_bus": [primary_bu],
            "dimensions": matched_dims[:3],
            "importance": importance,
            "summary_points": points,
            "summary": "；".join(points),
            "entities": {
                "executives": list(dict.fromkeys(found_execs)),
                "vendors_partners": list(dict.fromkeys(found_vendors)),
                "regulators": list(dict.fromkeys(found_regs)),
                "competitors": [],
            },
            "evidence_quote": normalize_terminology(quote, self.terminology_map),
            "evidence_quote_zh": "",
            "language": "fr" if primary_bu == "FRANCE" else ("es" if "españa" in combined_lower else "en"),
            "source_channel": source_channel,
            "source_name": source_name,
            "original_url": original_url,
            "watchlist_id": watchlist_item["id"] if watchlist_item else None,
            "watchlist_ids": [watchlist_item["id"]] if watchlist_item else [],
            "verification_status": "VERIFIED_QUOTA_FALLBACK",
        }

    @staticmethod
    def _needs_chinese(text: str | None) -> bool:
        if not text or not text.strip():
            return False
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
        return cjk_count < 2

    def localize_archive_to_chinese(self, *, months: int = 2, batch_size: int = 8) -> dict[str, Any]:
        """Batch-translate all non-Chinese titles/summaries/evidence quotes into Simplified Chinese while preserving original-language raw content & snapshots."""
        if not self.llm.has_gemini_key:
            return {"translated_count": 0, "skipped_reason": "no_gemini_key"}

        translated_total = 0
        target_months = self.archive.list_archive_months()[: max(1, int(months))]

        for ym in target_months:
            records = self.archive.read_month_events(ym)
            if not records:
                continue

            pending_indices: list[int] = []
            for idx, ev in enumerate(records):
                needs_title = self._needs_chinese(ev.get("title"))
                needs_summary = self._needs_chinese(ev.get("summary"))
                ev_quote = (ev.get("evidence_quote") or "").strip()
                ev_quote_zh = (ev.get("evidence_quote_zh") or "").strip()
                needs_quote = bool(ev_quote) and (not ev_quote_zh or self._needs_chinese(ev_quote_zh))
                if needs_title or needs_summary or needs_quote:
                    pending_indices.append(idx)

            if not pending_indices:
                continue

            modified = False
            for start in range(0, len(pending_indices), batch_size):
                batch_idxs = pending_indices[start : start + batch_size]
                batch_payload = []
                for idx in batch_idxs:
                    ev = records[idx]
                    batch_payload.append(
                        {
                            "event_id": ev["event_id"],
                            "primary_bu": ev.get("primary_bu", "GROUP"),
                            "title_original": ev.get("title_original") or ev.get("title", ""),
                            "summary_points": ev.get("summary_points") or [ev.get("summary", "")],
                            "evidence_quote": (ev.get("evidence_quote") or "")[:500],
                        }
                    )

                prompt = (
                    "你是一位资深通信行业双语情报编辑。请将下方每条 Orange Group 情报的标题、要点和原文引句全部翻译/改写为流畅、专业、简洁的【简体中文】。\n"
                    "严格要求：\n"
                    "1. 每条返回对应的 `event_id`；\n"
                    "2. `title_zh`：精准新闻风格简体中文标题（保留品牌名如 Orange España / Orange Business / OMEA / 5G SA / AI-RAN，禁止留存整句外文）；\n"
                    "3. `summary_points_zh`：2-3 条高信息密度简体中文核心要点（客观还原事实，不编造数据）；\n"
                    "4. `evidence_quote_zh`：将 `evidence_quote` 忠实直译为自然流畅的简体中文；\n"
                    "5. 术语强制规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。\n\n"
                    f"待翻译条目 JSON：\n{batch_payload}"
                )
                try:
                    res = self.llm.generate_json(
                        prompt,
                        response_schema=LocalizedBatchSchema,
                        deep=False,
                        temperature=0.1,
                        purpose="archive_localize",
                    )
                    by_id = {it["event_id"]: it for it in (res.get("items") or []) if it.get("event_id")}
                    for idx in batch_idxs:
                        ev = records[idx]
                        loc = by_id.get(ev["event_id"])
                        if not loc:
                            continue
                        if loc.get("title_zh"):
                            ev["title"] = normalize_terminology(loc["title_zh"].strip(), self.terminology_map)
                        pts = [
                            normalize_terminology(str(p).strip(), self.terminology_map)
                            for p in (loc.get("summary_points_zh") or [])
                            if str(p).strip()
                        ][:3]
                        if pts:
                            ev["summary_points"] = pts
                            ev["summary"] = "；".join(pts)
                        if loc.get("evidence_quote_zh"):
                            ev["evidence_quote_zh"] = normalize_terminology(
                                loc["evidence_quote_zh"].strip(), self.terminology_map
                            )
                        ev["markdown_path"] = self.archive.write_event_markdown(ev)
                        records[idx] = ev
                        translated_total += 1
                        modified = True
                except Exception as exc:
                    logger.warning("Batch Chinese localization failed for month %s batch %d: %s", ym, start, exc)
                    break

            if modified:
                self.archive.write_month_events(ym, records)

        if translated_total > 0:
            self.archive.rebuild_active_feed()

        return {"translated_count": translated_total}

    def audit_and_enrich_archive(self, *, months: int = 3, batch_size: int = 6, force: bool = False) -> dict[str, Any]:
        """Filter out low-density/promo/clickbait entries and enrich surviving events with strategic significance & future impact."""
        pruned_ids: list[str] = []
        pruned_reasons: list[dict[str, str]] = []
        enriched_count = 0
        min_density = int((self.quality_policy or {}).get("min_density_score", 45))
        target_months = self.archive.list_archive_months()[: max(1, int(months))]

        for ym in target_months:
            records = self.archive.read_month_events(ym)
            if not records:
                continue

            # Phase A: Deterministic source-quality & noise gate (skip already verified+enriched events to avoid redundant Drive snapshot reads)
            kept: list[dict[str, Any]] = []
            month_pruned_ids: set[str] = set()
            for ev in records:
                if ev.get("source_channel") == "PRIVATE_LOCAL":
                    ev.setdefault("info_density_score", 80)
                    kept.append(ev)
                    continue

                if (
                    not force
                    and ev.get("verification_status") == "VERIFIED"
                    and (ev.get("strategic_significance") or "").strip()
                    and (ev.get("future_impact") or "").strip()
                    and int(ev.get("info_density_score") or 0) >= min_density
                ):
                    kept.append(ev)
                    continue

                snap_text = self.archive.read_snapshot_text(ev.get("snapshot_path") or "")
                combined_body = snap_text or f"{ev.get('summary', '')}\n{ev.get('evidence_quote', '')}"

                q = evaluate_source_quality(
                    url=ev.get("original_url", ""),
                    title=f"{ev.get('title_original', '')} {ev.get('title', '')}",
                    text=combined_body,
                    source_name=ev.get("source_name", ""),
                    quality_policy=self.quality_policy,
                    is_watchlist_hit=bool(ev.get("watchlist_id")),
                )
                ev["info_density_score"] = q["density_score"]
                if not q["passed"]:
                    month_pruned_ids.add(ev["event_id"])
                    pruned_ids.append(ev["event_id"])
                    pruned_reasons.append(
                        {"event_id": ev["event_id"], "title": ev.get("title", ""), "reason": q["reason"]}
                    )
                    self.archive.delete_stored_file(ev.get("markdown_path") or "")
                else:
                    kept.append(ev)

            # Phase B: Batched LLM strategic audit (prune shallow fluff + generate strategic_significance & future_impact)
            if self.llm.has_gemini_key and kept:
                needs_enrich = [
                    i
                    for i, ev in enumerate(kept)
                    if not (ev.get("strategic_significance") or "").strip()
                    or not (ev.get("future_impact") or "").strip()
                ]
                llm_drop_indices: set[int] = set()
                for start in range(0, len(needs_enrich), batch_size):
                    batch_idxs = needs_enrich[start : start + batch_size]
                    batch_items = []
                    for idx in batch_idxs:
                        ev = kept[idx]
                        snap_excerpt = self.archive.read_snapshot_text(ev.get("snapshot_path") or "")[:1600]
                        batch_items.append(
                            {
                                "event_id": ev["event_id"],
                                "bu": ev.get("primary_bu", "GROUP"),
                                "source_name": ev.get("source_name", ""),
                                "published_date": ev.get("published_date", ""),
                                "title": ev.get("title", ""),
                                "title_original": ev.get("title_original", ""),
                                "summary": ev.get("summary", ""),
                                "rule_density_score": ev.get("info_density_score", 60),
                                "raw_excerpt": snap_excerpt[:1000],
                            }
                        )

                    prompt = (
                        "你是 Orange Group 集团战略与产业竞争首席分析师（战略周期：Trust the Future 2026-2028）。\n"
                        "请逐条审查以下待入库情报，完成两项核心任务：\n"
                        "1. **高信息密度筛选（`keep`）**：若条目属于消费级套餐广告、手机促销、静态产品/资费介绍页、纯股市行情噱头贴、或毫无战略/商业/技术/监管分析价值的单薄水文，将 `keep=false` 并写明 `drop_reason`；\n"
                        "2. **深度战略意义与未来影响研判（`keep=true` 时必填，全部简体中文）**：\n"
                        "   - `title_zh`：精准新闻风格简体中文标题（如原中文标题已佳可优化润色）；\n"
                        "   - `summary_points_zh`：3 条高信息密度简体中文要点（① 核心事实与量化数据；② 动因与关键合作/监管方；③ 落地节奏或竞争要点）；\n"
                        "   - `strategic_significance`（70-120字）：深刻剖析事件本身的战略意义——为何重要？反映了 Orange 在商业模式、CapEx、区域格局、技术选型或监管博弈中的什么深层信号？（严禁复述标题！）\n"
                        "   - `future_impact`（70-120字）：前瞻研判未来 6-18 个月对 Orange 营收/成本、竞品动向、监管走势、供应商生态或跨板块复制的具体影响，并点出 1 个关键观察指标；\n"
                        "   - `importance`（1-5 整数）与 `info_density_score`（0-100 整数，结合信息量与战略价值重新校准）。\n"
                        "术语强制规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。\n\n"
                        f"待审查条目：\n{batch_items}"
                    )
                    try:
                        res = self.llm.generate_json(
                            prompt,
                            response_schema=StrategicEnrichBatchSchema,
                            deep=False,
                            temperature=0.2,
                            purpose="archive_enrich",
                        )
                        by_id = {it["event_id"]: it for it in (res.get("items") or []) if it.get("event_id")}
                        for idx in batch_idxs:
                            ev = kept[idx]
                            item = by_id.get(ev["event_id"])
                            if not item:
                                continue
                            if not item.get("keep", True) and ev.get("source_channel") != "PRIVATE_LOCAL":
                                llm_drop_indices.add(idx)
                                month_pruned_ids.add(ev["event_id"])
                                pruned_ids.append(ev["event_id"])
                                pruned_reasons.append(
                                    {
                                        "event_id": ev["event_id"],
                                        "title": ev.get("title", ""),
                                        "reason": f"llm_low_signal: {item.get('drop_reason', 'thin_content')}",
                                    }
                                )
                                self.archive.delete_stored_file(ev.get("markdown_path") or "")
                                continue

                            if item.get("title_zh"):
                                ev["title"] = normalize_terminology(item["title_zh"].strip(), self.terminology_map)
                            pts = [
                                normalize_terminology(str(p).strip(), self.terminology_map)
                                for p in (item.get("summary_points_zh") or [])
                                if str(p).strip()
                            ][:3]
                            if pts:
                                ev["summary_points"] = pts
                                ev["summary"] = "；".join(pts)
                            if item.get("strategic_significance"):
                                ev["strategic_significance"] = normalize_terminology(
                                    item["strategic_significance"].strip(), self.terminology_map
                                )
                            if item.get("future_impact"):
                                ev["future_impact"] = normalize_terminology(
                                    item["future_impact"].strip(), self.terminology_map
                                )
                            if item.get("importance"):
                                ev["importance"] = max(1, min(5, int(item["importance"])))
                            if item.get("info_density_score"):
                                ev["info_density_score"] = max(0, min(100, int(item["info_density_score"])))
                            ev["verification_status"] = "VERIFIED"
                            ev["markdown_path"] = self.archive.write_event_markdown(ev)
                            kept[idx] = ev
                            enriched_count += 1
                    except Exception as exc:
                        logger.warning("Strategic enrichment batch failed (%s batch %d): %s", ym, start, exc)
                        break

                if llm_drop_indices:
                    kept = [ev for i, ev in enumerate(kept) if i not in llm_drop_indices]

            # Persist cleaned events.jsonl + embeddings.parquet via StorageBackend
            self.archive.write_month_events(ym, kept)
            if month_pruned_ids:
                self.archive.prune_month_embeddings(ym, month_pruned_ids)

        # Clean pruned IDs from watchlist linked_event_ids
        if pruned_ids:
            pruned_set = set(pruned_ids)
            wl = load_watchlist(self.settings)
            wl_changed = False
            for item in wl:
                links = item.get("linked_event_ids") or []
                new_links = [eid for eid in links if eid not in pruned_set]
                if len(new_links) != len(links):
                    item["linked_event_ids"] = new_links
                    wl_changed = True
            if wl_changed:
                save_watchlist(self.settings, wl)

        active_payload = self.archive.rebuild_active_feed()
        return {
            "pruned_count": len(pruned_ids),
            "pruned_samples": pruned_reasons[:20],
            "enriched_count": enriched_count,
            "remaining_active_30d": active_payload["total"],
        }

    def cross_link_and_resynthesize(
        self,
        *,
        months: int = 2,
        sim_threshold: float = 0.76,
        max_sources_per_card: int = 4,
        force: bool = False,
        consolidate: bool = True,
        max_resynthesize_per_run: int = 6,
        target_event_ids: set[str] | None = None,
        skip_cross_link_phase: bool = False,
        deep_min_importance: int = 4,
        economy_mode: bool = False,
    ) -> dict[str, Any]:
        """Consolidate same-event duplicate cards, build M:N Card<->Source cross-citations, and run multi-source synthesis."""
        import numpy as np

        # Phase 0: Consolidate duplicate cards covering the exact same event before cross-citing related cards
        consolidation = (
            self.archive.consolidate_duplicate_events(months=months)
            if consolidate
            else {"merged_cards_count": 0, "clusters_consolidated": 0, "merges": []}
        )

        target_months = self.archive.list_archive_months()[: max(1, int(months))]
        month_records: dict[str, list[dict[str, Any]]] = {}
        emb_by_id: dict[str, np.ndarray] = {}
        all_refs: list[tuple[str, int, dict[str, Any]]] = []

        for ym in target_months:
            recs = self.archive.read_month_events(ym)
            month_records[ym] = recs
            emb_by_id.update(self.archive.read_month_embeddings(ym))
            for idx, ev in enumerate(recs):
                all_refs.append((ym, idx, ev))

        # Phase 1: Semantic M:N cross-linking of high-density sources across related cards
        links_added = 0
        modified_months: set[str] = set()
        allowed_ids = {str(eid) for eid in target_event_ids if eid} if target_event_ids is not None else None

        embedded_refs = [
            (ym, idx, ev, emb_by_id[ev["event_id"]])
            for ym, idx, ev in all_refs
            if ev["event_id"] in emb_by_id and emb_by_id[ev["event_id"]].size > 0
        ]
        if not skip_cross_link_phase and len(embedded_refs) >= 2:
            mat = np.vstack([x[3] for x in embedded_refs]).astype(np.float32)
            for i, (ym_i, _idx_i, ev_i, vec_i) in enumerate(embedded_refs):
                if allowed_ids is not None and str(ev_i.get("event_id") or "") not in allowed_ids:
                    continue
                if len(ev_i.get("sources") or []) >= max_sources_per_card:
                    continue
                sims = _cosine_similarities(vec_i, mat)
                # Rank semantically related neighbor cards (excluding self)
                neighbor_order = sorted(
                    [
                        (float(sims[j]), j)
                        for j in range(len(embedded_refs))
                        if j != i and float(sims[j]) >= sim_threshold
                    ],
                    reverse=True,
                )
                existing_sids = {
                    s.get("source_id") or self.archive.make_source_id(s.get("url_hash", ""))
                    for s in (ev_i.get("sources") or [])
                }
                for sim_val, j in neighbor_order:
                    if len(ev_i.get("sources") or []) >= max_sources_per_card:
                        break
                    _, _, ev_j, _ = embedded_refs[j]
                    # Only cross-cite high-density / authoritative / PDF sources
                    j_density = int(ev_j.get("info_density_score", 60))
                    j_is_high = (
                        j_density >= 74
                        or ev_j.get("content_type") == "pdf"
                        or ev_j.get("source_channel") in ("OFFICIAL", "PARTNER", "VENDOR")
                    )
                    if not j_is_high:
                        continue
                    j_primary = (ev_j.get("sources") or [None])[0]
                    if not j_primary:
                        continue
                    s_hash = j_primary.get("url_hash") or url_hash(j_primary.get("original_url", ""))
                    s_id = j_primary.get("source_id") or self.archive.make_source_id(s_hash)
                    if s_id in existing_sids:
                        continue

                    cross_src = dict(j_primary)
                    cross_src["source_id"] = s_id
                    cross_src["url_hash"] = s_hash
                    cross_src["role"] = "CROSS_REFERENCE"
                    cross_src["cross_similarity"] = round(sim_val, 3)
                    cross_src["cited_from_event_id"] = ev_j["event_id"]

                    ev_i.setdefault("sources", []).append(cross_src)
                    ev_i["source_ids"] = list(dict.fromkeys((ev_i.get("source_ids") or []) + [s_id]))
                    ev_i["synthesis_mode"] = "MULTI_SOURCE"
                    ev_i["needs_multisource_resynthesis"] = True
                    existing_sids.add(s_id)
                    links_added += 1
                    modified_months.add(ym_i)

        # Phase 2: Event-level Multi-Source Re-Synthesis (bounded per run to avoid Drive API quota spikes)
        from concurrent.futures import ThreadPoolExecutor, as_completed

        resynthesized_count = 0
        syn_cap = max(0, int(max_resynthesize_per_run))
        pending_tasks: list[tuple[str, int, dict[str, Any], str, bool]] = []
        for ym, recs in month_records.items():
            if len(pending_tasks) >= syn_cap:
                break
            for idx, ev in enumerate(recs):
                if len(pending_tasks) >= syn_cap:
                    break
                if allowed_ids is not None and str(ev.get("event_id") or "") not in allowed_ids:
                    continue
                sources = ev.get("sources") or []
                if len(sources) < 2:
                    continue
                already_deep = ev.get("synthesized_by_model") == self.settings.gemini_model_deep
                needs_syn = (
                    (force and not already_deep)
                    or ev.get("needs_multisource_resynthesis")
                    or not (ev.get("cross_source_synthesis") or "").strip()
                )
                if not needs_syn or not self.llm.has_gemini_key:
                    continue

                source_blocks = []
                for s_i, src in enumerate(sources[:4], start=1):
                    s_text = self.archive.read_snapshot_text(src.get("snapshot_path") or "")[:1600]
                    if not s_text:
                        s_text = src.get("evidence_quote") or ""
                    source_blocks.append(
                        f"【信源 {s_i}】名称: {src.get('source_name')} | 渠道: {src.get('source_channel')} | "
                        f"类型: {src.get('content_type', 'html')} | 角色: {src.get('role', 'PRIMARY')}\n"
                        f"URL: {src.get('original_url')}\n内容节选:\n{s_text}"
                    )

                prompt = (
                    "你是 Orange Group 集团战略首席情报官。以下同一事件/议题已汇聚多个独立信源（包含一手通稿/监管文件/权威媒体交叉印证）。\n"
                    "请融合全部信源全文，输出更深、更定量的【事件级多源交叉综合研判】（全部简体中文）：\n"
                    "1. `title_zh`：精准新闻标题；\n"
                    "2. `summary_points_zh`：3 条融合多方事实与量化数据的核心要点；\n"
                    "3. `strategic_significance`（80-130字）：深度战略意义剖析；\n"
                    "4. `future_impact`（80-130字）：未来 6-18 个月影响与关键观察指标；\n"
                    "5. `cross_source_synthesis`（60-110字）：明确指出多个信源之间的【相互印证点、数据互补或视角张力】（例如监管口径 vs 市场媒体评论、官方愿景 vs 执行痛点）；\n"
                    "6. `importance`（1-5）与 `info_density_score`（0-100，多源交叉印证应给予更高密度校准）。\n"
                    "术语规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。严禁编造 URL。\n\n"
                    f"当前卡片标题: {ev.get('title')}\n所属板块: {ev.get('primary_bu')}\n\n"
                    + "\n\n---\n\n".join(source_blocks)
                )
                use_deep = (not economy_mode) and (int(ev.get("importance", 3)) >= int(deep_min_importance))
                pending_tasks.append((ym, idx, ev, prompt, use_deep))

        from backend.budget_manager import bind_cost_session, get_active_cost_session

        parent_cost_session = get_active_cost_session()

        def _call_syn(task: tuple[str, int, dict[str, Any], str, bool]) -> tuple[str, int, dict[str, Any] | None, bool]:
            ym_t, idx_t, ev_t, pr_t, use_deep_t = task
            with bind_cost_session(parent_cost_session):
                try:
                    syn = self.llm.generate_json(
                        pr_t,
                        response_schema=MultiSourceSynthesisSchema,
                        deep=use_deep_t,
                        temperature=0.2,
                        purpose="multi_source_resynthesis",
                    )
                    return ym_t, idx_t, syn, use_deep_t
                except Exception as exc:
                    logger.warning("Multi-source synthesis failed for %s: %s", ev_t["event_id"], exc)
                    return ym_t, idx_t, None, use_deep_t

        if pending_tasks:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_call_syn, t) for t in pending_tasks]
                for fut in as_completed(futs):
                    ym, idx, syn, used_deep = fut.result()
                    if not syn:
                        continue
                    ev = month_records[ym][idx]
                    if syn.get("title_zh"):
                        ev["title"] = normalize_terminology(syn["title_zh"].strip(), self.terminology_map)
                    pts = [
                        normalize_terminology(str(p).strip(), self.terminology_map)
                        for p in (syn.get("summary_points_zh") or [])
                        if str(p).strip()
                    ][:3]
                    if pts:
                        ev["summary_points"] = pts
                        ev["summary"] = "；".join(pts)
                    if syn.get("strategic_significance"):
                        ev["strategic_significance"] = normalize_terminology(
                            syn["strategic_significance"].strip(), self.terminology_map
                        )
                    if syn.get("future_impact"):
                        ev["future_impact"] = normalize_terminology(
                            syn["future_impact"].strip(), self.terminology_map
                        )
                    if syn.get("cross_source_synthesis"):
                        ev["cross_source_synthesis"] = normalize_terminology(
                            syn["cross_source_synthesis"].strip(), self.terminology_map
                        )
                    if syn.get("importance"):
                        ev["importance"] = max(int(ev.get("importance", 3)), min(5, int(syn["importance"])))
                    if syn.get("info_density_score"):
                        ev["info_density_score"] = max(
                            int(ev.get("info_density_score", 75)), min(100, int(syn["info_density_score"]))
                        )
                    ev["synthesis_mode"] = "MULTI_SOURCE"
                    ev["synthesized_by_model"] = (
                        self.settings.gemini_model_deep if used_deep else self.settings.gemini_model_fast
                    )
                    ev.pop("needs_multisource_resynthesis", None)
                    ev["markdown_path"] = self.archive.write_event_markdown(ev)
                    month_records[ym][idx] = ev
                    resynthesized_count += 1
                    modified_months.add(ym)

        for ym in modified_months:
            self.archive.write_month_events(ym, month_records[ym])

        active_payload = self.archive.rebuild_active_feed()
        registry = self.archive.load_sources_registry()
        return {
            "consolidated_cards_count": consolidation.get("merged_cards_count", 0),
            "consolidated_clusters_count": consolidation.get("clusters_consolidated", 0),
            "cross_links_added": links_added,
            "resynthesized_events": resynthesized_count,
            "total_active_30d": active_payload["total"],
            "total_sources": registry.get("total_sources", 0),
            "multi_cited_sources_count": registry.get("multi_cited_sources_count", 0),
            "pdf_sources_count": registry.get("pdf_sources_count", 0),
        }

    def _resolve_authority_domains(
        self,
        bu_code: str,
        sub_unit_cfg: dict[str, Any] | None = None,
    ) -> list[str]:
        """Return targeted Tier-1 official/regulatory/trade domains for Tavily's Authority Whitelist lane."""
        by_bu = self.quality_policy.get("tier1_domains_by_bu") or {}
        base = list(by_bu.get((bu_code or "").upper()) or self.quality_policy.get("tier1_authority_domains") or [])
        extra: list[str] = []
        if sub_unit_cfg:
            su_code = str(sub_unit_cfg.get("code") or "").upper()
            su_domain_hints: dict[str, list[str]] = {
                "ORANGE_POLSKA": ["biuroprasowe.orange.pl", "telko.in", "telepolis.pl", "uke.gov.pl"],
                "ORANGE_ESPANA": ["saladecomunicacion.masorange.es", "masorange.es", "cincodias.elpais.com", "expansion.com", "eleconomista.es", "cnmc.es"],
                "ORANGE_BELGIUM": ["orange.be", "bipt.be"],
                "ORANGE_ROMANIA": ["orange.ro"],
                "ORANGE_SLOVAKIA": ["orange.sk"],
                "ORANGE_LUXEMBOURG": ["orange.lu"],
                "ORANGE_MOLDOVA": ["orange.md"],
                "ORANGE_SENEGAL": ["sonatel.sn", "agenceecofin.com"],
                "ORANGE_MOROCCO": ["orange.ma", "anrt.ma", "agenceecofin.com"],
                "ORANGE_EGYPT": ["orange.eg", "zawya.com"],
                "ORANGE_JORDAN": ["orange.jo", "zawya.com"],
                "MAURITIUS_TELECOM": ["telecom.mu"],
                "ORANGE_CYBERDEFENSE": ["orangecyberdefense.com", "orange-business.com"],
                "ORANGE_INNOVATION": ["techinsights.orange.com", "newsroom.orange.com"],
                "ORANGE_WHOLESALE": ["newsroom.orange.com", "subtelforum.com", "capacitymedia.com"],
                "TOTEM": ["totem-towers.com", "newsroom.orange.com"],
                "ORANGE_CONCESSIONS": ["newsroom.orange.com", "arcep.fr", "lesechos.fr"],
            }
            extra.extend(su_domain_hints.get(su_code, []))
        merged = list(dict.fromkeys(str(d).strip().lower() for d in (extra + base) if str(d).strip()))
        return merged[:25]

    def _resolve_vendor_domains(self) -> list[str]:
        """Return strategic vendor/partner newsroom domains for Tavily's Vendor/Partner lane."""
        cfg = self.quality_policy.get("vendor_partner_domains") or list(VENDOR_PARTNER_DOMAINS)
        return list(dict.fromkeys(str(d).strip().lower() for d in cfg if str(d).strip()))[:20]

    def _rerank_candidates(
        self,
        candidates: list[SearchResult],
        *,
        focus_terms: list[str] | None = None,
        authority_domains: list[str] | None = None,
    ) -> list[SearchResult]:
        """Zero-LLM pre-fetch reranker prioritizing authority tier, focus relevance, freshness, and content depth."""
        if len(candidates) <= 1:
            return list(candidates)

        tier1_set = {
            str(d).strip().lower()
            for d in ((self.quality_policy.get("tier1_authority_domains") or []) + (authority_domains or []))
            if str(d).strip()
        }
        corrob_only_set = {
            str(d).strip().lower()
            for d in (self.quality_policy.get("corroborating_only_domains") or [])
            if str(d).strip()
        }
        cleaned_focus = [
            tok.lower()
            for raw in (focus_terms or [])
            for tok in re.split(r"[\s,，;；/|+]+", str(raw or "").strip())
            if len(tok) >= 2 and tok.lower() not in {"orange", "the", "and", "for", "with", "from"}
        ]
        cleaned_focus = list(dict.fromkeys(cleaned_focus))[:12]
        today_d = today_utc()

        def _score(sr: SearchResult) -> tuple[float, int]:
            url_l = (sr.url or "").lower()
            host = urlparse(url_l).netloc
            if host.startswith("www."):
                host = host[4:]

            channel = infer_source_channel(sr.url, sr.source_name)
            is_tier1 = any(host == d or host.endswith("." + d) for d in tier1_set)
            is_corrob = any(host == d or host.endswith("." + d) for d in corrob_only_set)

            pts = 0.0
            if channel == "OFFICIAL":
                pts += 40.0
            elif channel == "PARTNER":
                pts += 34.0
            elif channel == "VENDOR":
                pts += 30.0
            elif is_tier1:
                pts += 26.0
            elif is_corrob:
                pts -= 18.0
            else:
                pts += 8.0

            if sr.provider == "tavily_authority":
                pts += 6.0
            if is_pdf_url(url_l):
                pts += 10.0
            if "news.google.com" in host:
                pts -= 4.0

            title_l = (sr.title or "").lower()
            snip_l = (sr.snippet or "").lower()
            if cleaned_focus:
                t_hits = sum(1 for t in cleaned_focus if t in title_l)
                s_hits = sum(1 for t in cleaned_focus if t in snip_l and t not in title_l)
                pts += min(24.0, t_hits * 8.0) + min(9.0, s_hits * 3.0)

            if sr.published_at:
                try:
                    age_days = max(0, (today_d - parse_iso_date(sr.published_at)).days)
                    if age_days <= 3:
                        pts += 10.0
                    elif age_days <= 7:
                        pts += 7.0
                    elif age_days <= 30:
                        pts += 4.0
                except Exception:
                    pass

            if len(sr.raw_content or "") >= 600:
                pts += 6.0
            elif len(sr.snippet or "") >= 160:
                pts += 3.0

            if sr.semantic_similarity is not None:
                pts += max(0.0, float(sr.semantic_similarity)) * 22.0

            return (pts, len(sr.raw_content or ""))

        return sorted(candidates, key=_score, reverse=True)

    def _load_daily_batch_policy(self) -> dict[str, Any]:
        """Load active daily batch optimization & cosine noise filter policy (Drive/Local synced with safe fallback)."""
        defaults: dict[str, Any] = {
            "daily_search_days": int(getattr(self.settings, "daily_search_days", 1)),
            "daily_block_stale_merge": True,
            "daily_high_dup_official_only": True,
            "daily_high_dup_similarity_threshold": float(
                getattr(self.settings, "daily_high_dup_similarity_threshold", 0.90)
            ),
            "daily_high_dup_text_overlap_threshold": float(
                getattr(self.settings, "daily_high_dup_text_overlap_threshold", 0.72)
            ),
            "daily_max_sources_per_card": int(getattr(self.settings, "daily_max_sources_per_card", 5)),
            "daily_noise_cosine_threshold": float(getattr(self.settings, "daily_noise_cosine_threshold", 0.55)),
            "daily_resynthesis_deep_min_importance": 4,
            "daily_tavily_open_web_depth": "basic",
            "daily_vendor_lane_schedule": "alternate_days",
            "daily_pregen_tiered_enabled": True,
            "daily_pregen_detail_min_importance": 4,
            "daily_allow_gemini_grounding": bool(getattr(self.settings, "daily_allow_gemini_grounding", False)),
            "interactive_allow_gemini_grounding": bool(getattr(self.settings, "interactive_allow_gemini_grounding", True)),
        }
        try:
            from backend.budget_manager import BudgetManager

            bm = BudgetManager(self.settings, storage=self.archive.storage, archive=self.archive, llm_client=self.llm)
            pol = bm.load_policy(force_reload=False)
            bp = pol.get("batch_policy") or {}
            merged = dict(defaults)
            for k in defaults:
                if k in bp and bp[k] is not None:
                    merged[k] = bp[k]
            return merged
        except Exception as exc:
            logger.debug("Fallback to Settings defaults for daily batch policy: %s", exc)
            return defaults

    @staticmethod
    def _should_run_vendor_lane(
        schedule: str,
        ref_date: date,
        *,
        missed_run_recovery: bool = False,
    ) -> bool:
        """Determine whether Lane B (Vendor/Partner joint releases) should run on `ref_date`.

        Schedules:
        - `daily`: run every day
        - `alternate_days`: run on even ordinal days (every 2 days), or immediately when recovering from missed runs
        - `weekly`: run twice weekly (Mon & Thu), or immediately when recovering from missed runs
        - `off`: disabled
        """
        mode = str(schedule or "alternate_days").strip().lower()
        if mode == "off":
            return False
        if mode == "daily":
            return True
        if missed_run_recovery:
            return True
        if mode == "weekly":
            return ref_date.weekday() in (0, 3)  # Monday & Thursday
        # Default: alternate_days
        return (ref_date.toordinal() % 2) == 0

    @staticmethod
    def _build_bu_semantic_anchor(bu_code: str, bu_cfg: dict[str, Any]) -> str:
        """Build a concise semantic anchor text representing a BU's strategic keywords and queries."""
        label = str(bu_cfg.get("label") or bu_code).strip()
        kws = [str(k).strip() for k in (bu_cfg.get("keywords") or []) if str(k).strip()][:14]
        execs = [str(e).strip() for e in (bu_cfg.get("executives") or []) if str(e).strip()][:6]
        queries = [
            (q.get("q") if isinstance(q, dict) else str(q)).strip()
            for q in (bu_cfg.get("search_queries") or [])
            if (q.get("q") if isinstance(q, dict) else str(q)).strip()
        ][:4]
        parts = [f"Orange Group {bu_code} ({label}) telecom strategic intelligence"]
        if kws:
            parts.append("Keywords: " + ", ".join(kws))
        if queries:
            parts.append("Focus queries: " + " | ".join(queries))
        if execs:
            parts.append("Executives: " + ", ".join(execs))
        return "\n".join(parts)

    @staticmethod
    def _build_watchlist_semantic_anchor(wl: dict[str, Any]) -> str:
        """Build a focused semantic anchor text for a Watchlist item."""
        title = str(wl.get("title") or "").strip()
        bu = str(wl.get("primary_bu") or "GROUP").strip()
        kws = [str(k).strip() for k in (wl.get("keywords") or []) if str(k).strip()][:10]
        parts = [f"Orange Group {bu} watchlist topic: {title}"]
        if kws:
            parts.append("Keywords: " + ", ".join(kws))
        return "\n".join(parts)

    def _filter_candidates_by_semantic_cosine(
        self,
        candidates: list[SearchResult],
        *,
        anchor_text: str,
        cosine_threshold: float,
        ref_date: date,
        existing_active_mat: Any = None,
        existing_active_events: list[dict[str, Any]] | None = None,
        high_dup_official_only: bool = True,
        high_dup_similarity_threshold: float = 0.90,
        block_stale_merge: bool = True,
        merge_min_published_date: date | None = None,
        max_stale_age_days: int = 1,
        stats_bucket: dict[str, Any] | None = None,
    ) -> list[SearchResult]:
        """Pre-LLM active noise filter using embedding cosine similarity + stale-date & high-dup pre-checks.

        1. Rejects explicitly stale search candidates older than `ref_date - max_stale_age_days` before fetch/LLM.
        2. Batch-embeds `[anchor_text, *candidate_texts]` in one call, computes cosine similarity against
           `anchor_text`, attaches `sr.semantic_similarity`, and drops candidates below `cosine_threshold`.
        3. Reuses the already-computed candidate embeddings against `active_30d` vectors (zero extra API cost)
           to pre-block obvious stale-date merges (< merge_min_published_date) and non-official highly redundant
           reprints before fetching/LLM.
        """
        if not candidates:
            return []

        import numpy as np

        stats = stats_bucket if stats_bucket is not None else {}
        stale_cutoff = ref_date - timedelta(days=max(0, int(max_stale_age_days)))
        eff_merge_min_date = merge_min_published_date if merge_min_published_date is not None else ref_date

        # Step A: Fast zero-cost stale published_at pre-filter
        fresh_candidates: list[SearchResult] = []
        for sr in candidates:
            pub_str = _extract_valid_date_str(sr.published_at)
            if pub_str:
                try:
                    pub_d = parse_iso_date(pub_str)
                    if pub_d < stale_cutoff:
                        stats["stale_pre_filtered_count"] = int(stats.get("stale_pre_filtered_count", 0)) + 1
                        logger.info(
                            "Pre-LLM stale-date filter dropped (%s < %s): %s",
                            pub_str,
                            stale_cutoff.isoformat(),
                            sr.url,
                        )
                        continue
                except Exception:
                    pass
            fresh_candidates.append(sr)

        if not fresh_candidates:
            return []

        eff_threshold = max(0.0, min(0.95, float(cosine_threshold or 0.0)))
        has_active_mat = (
            existing_active_mat is not None
            and hasattr(existing_active_mat, "size")
            and existing_active_mat.size > 0
            and existing_active_events
        )
        if eff_threshold <= 0.0 and not has_active_mat:
            return fresh_candidates

        # Step B: Single batched embedding for anchor + all surviving candidates
        cand_texts = [
            f"{(sr.title or '').strip()}\n{(sr.snippet or '')[:600]}".strip() or sr.url
            for sr in fresh_candidates
        ]
        try:
            vecs = self.llm.embed_texts([anchor_text, *cand_texts])
        except Exception as exc:
            logger.warning("Pre-LLM semantic cosine filter skipped due to embedding error: %s", exc)
            return fresh_candidates

        if vecs is None or getattr(vecs, "ndim", 0) != 2 or vecs.shape[0] != len(fresh_candidates) + 1:
            return fresh_candidates

        anchor_vec = vecs[0]
        cand_vecs = vecs[1:]
        anchor_sims = _cosine_similarities(anchor_vec, cand_vecs)

        # Optional zero-extra-cost pre-dedup similarity against active_30d embeddings
        active_max_sims: np.ndarray | None = None
        if has_active_mat and existing_active_mat.shape[1] == cand_vecs.shape[1]:
            try:
                # Both matrices are L2-normalized float32
                sim_mat = np.asarray(cand_vecs, dtype=np.float32) @ np.asarray(existing_active_mat, dtype=np.float32).T
                if sim_mat.size > 0:
                    active_max_sims = np.max(sim_mat, axis=1)
            except Exception as exc:
                logger.debug("Pre-LLM active matrix dot-product skipped: %s", exc)

        kept: list[SearchResult] = []
        samples = stats.setdefault("noise_filtered_samples", [])
        dedup_thresh = float(getattr(self.settings, "dedup_similarity_threshold", 0.84))

        for idx, sr in enumerate(fresh_candidates):
            sim_val = float(anchor_sims[idx]) if idx < len(anchor_sims) else 1.0
            sr.semantic_similarity = round(sim_val, 4)

            if eff_threshold > 0.0 and sim_val < eff_threshold:
                stats["noise_filtered_count"] = int(stats.get("noise_filtered_count", 0)) + 1
                if len(samples) < 12:
                    samples.append(
                        {
                            "title": (sr.title or "")[:100],
                            "url": sr.url,
                            "similarity": round(sim_val, 4),
                            "threshold": round(eff_threshold, 3),
                        }
                    )
                logger.info(
                    "Active cosine noise filter dropped (sim=%.3f < %.3f): %s",
                    sim_val,
                    eff_threshold,
                    sr.url,
                )
                continue

            if active_max_sims is not None and idx < len(active_max_sims):
                max_ex_sim = float(active_max_sims[idx])
                channel = infer_source_channel(sr.url, sr.source_name)
                pub_str = _extract_valid_date_str(sr.published_at)
                is_stale_for_merge = bool(pub_str and parse_iso_date(pub_str) < eff_merge_min_date)

                # Pre-LLM guardrail 1-2: candidate older than effective merge_min_published_date matching existing card will never merge
                if block_stale_merge and is_stale_for_merge and max_ex_sim >= dedup_thresh:
                    stats["stale_pre_filtered_count"] = int(stats.get("stale_pre_filtered_count", 0)) + 1
                    logger.info(
                        "Pre-LLM stale-merge guard dropped (%s < %s, active_sim=%.3f): %s",
                        pub_str,
                        eff_merge_min_date.isoformat(),
                        max_ex_sim,
                        sr.url,
                    )
                    continue

                # Pre-LLM guardrail 1-1: non-official candidate highly duplicated against existing card
                if high_dup_official_only and channel != "OFFICIAL" and max_ex_sim >= float(high_dup_similarity_threshold):
                    stats["pre_dup_filtered_count"] = int(stats.get("pre_dup_filtered_count", 0)) + 1
                    logger.info(
                        "Pre-LLM high-dup non-official guard dropped (channel=%s, active_sim=%.3f >= %.3f): %s",
                        channel,
                        max_ex_sim,
                        high_dup_similarity_threshold,
                        sr.url,
                    )
                    continue

            kept.append(sr)

        return kept

    def _process_candidate(
        self,
        *,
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
    ) -> dict[str, Any] | None:
        if not url or not url.startswith(("http://", "https://")):
            return None
        blocked = self.quality_policy.get("blocked_domains") or []
        if _is_low_value_page(url, title, blocked_domains=blocked):
            return None
        u_hash = url_hash(url)
        if u_hash in dedup_seen_hashes:
            return None

        doc = fetch_article_document(url, fallback_text=snippet, raw_content_hint=raw_content_hint)
        full_text = doc["text"]
        # Replace bare domain titles (e.g. from grounding fallback) with real extracted page headline
        page_title = str(doc.get("page_title") or "").strip()
        if page_title and (not title or _DOMAIN_LIKE_TITLE_RE.match(title.strip())):
            title = page_title
        if len(full_text) < 40:
            full_text = f"{title}\n\n{snippet}".strip()

        # Backfill missing search-API published_at from fetched HTML/PDF/URL metadata before LLM
        effective_published_at = published_at if _normalize_plausible_date(published_at) else doc.get("published_date")
        eff_pub_str = _normalize_plausible_date(effective_published_at)
        if min_published_date is not None and eff_pub_str:
            if parse_iso_date(eff_pub_str) < min_published_date:
                logger.info(
                    "Post-fetch stale-date filter dropped before LLM (%s < %s): %s",
                    eff_pub_str,
                    min_published_date.isoformat(),
                    url,
                )
                dedup_seen_hashes.add(u_hash)
                return {
                    "action": "skipped_stale_candidate",
                    "stage": "post_fetch",
                    "published_date": eff_pub_str,
                    "min_published_date": min_published_date.isoformat(),
                    "url": url,
                }

        # Pre-LLM information density & source authority gate
        quality = evaluate_source_quality(
            url=url,
            title=title,
            text=full_text,
            source_name=source_name,
            quality_policy=self.quality_policy,
            is_watchlist_hit=bool(watchlist_item),
        )
        if doc["content_type"] == "pdf" and quality["authority_tier"] in ("TIER1", "TIER1_5"):
            quality["density_score"] = min(100, quality["density_score"] + 12)
            quality["passed"] = True
        if not quality["passed"]:
            logger.info("Filtered low-density source (%s, score=%d): %s", quality["reason"], quality["density_score"], url)
            dedup_seen_hashes.add(u_hash)
            return None

        # Pre-LLM Orange primary-subject gate: prevent vendor/media competitor-only news
        # (e.g., Bell Canada x Nokia AI-RAN) from slipping through via sidebar links or broad vendor queries.
        channel = infer_source_channel(url, source_name)
        if not watchlist_item and channel not in ("OFFICIAL", "PARTNER"):
            lead_window = 1500 if channel == "VENDOR" else 2500
            if not _has_orange_identity_signal(f"{title}\n{snippet}\n{full_text[:lead_window]}"):
                logger.info("Filtered non-Orange %s candidate pre-LLM: %s (%s)", channel, title[:80], url)
                dedup_seen_hashes.add(u_hash)
                return None

        structured = self._extract_structured_event(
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
            dedup_seen_hashes.add(u_hash)
            return None

        date_verified = bool(structured.pop("date_verified", True))

        # Post-LLM freshness gate: blocks stale candidates on BOTH insert AND merge paths before archival
        if min_published_date is not None:
            extracted_pub_str = _normalize_plausible_date(structured.get("published_date"))
            if extracted_pub_str and parse_iso_date(extracted_pub_str) < min_published_date:
                logger.info(
                    "Post-LLM stale-date filter dropped before archival (%s < %s): %s",
                    extracted_pub_str,
                    min_published_date.isoformat(),
                    url,
                )
                dedup_seen_hashes.add(u_hash)
                return {
                    "action": "skipped_stale_candidate",
                    "stage": "post_llm",
                    "published_date": extracted_pub_str,
                    "min_published_date": min_published_date.isoformat(),
                    "url": url,
                }
            if is_daily_refresh and not date_verified and "grounding" in (search_provider or "").lower():
                logger.info("Post-LLM undated grounding candidate dropped in daily mode: %s", url)
                dedup_seen_hashes.add(u_hash)
                return {
                    "action": "skipped_stale_candidate",
                    "stage": "undated_grounding",
                    "url": url,
                }

        # Post-LLM primary-subject verification: ensure extracted title/summary/quote actually involves Orange
        if not watchlist_item and channel not in ("OFFICIAL", "PARTNER"):
            extracted_core = (
                f"{structured.get('title', '')}\n"
                f"{structured.get('title_original', '')}\n"
                f"{structured.get('summary', '')}\n"
                f"{structured.get('evidence_quote', '')}"
            )
            if not _has_orange_identity_signal(extracted_core):
                logger.info("Filtered non-Orange primary subject post-LLM (%s): %s", channel, structured.get("title", "")[:80])
                dedup_seen_hashes.add(u_hash)
                return None

        structured["info_density_score"] = quality["density_score"]
        structured["content_type"] = doc["content_type"]
        structured["page_count"] = doc["page_count"]
        snap_path = self.archive.write_snapshot(
            full_text,
            source_name=source_name,
            original_url=url,
            published_date=structured["published_date"],
            title=structured["title"],
        )
        structured["snapshot_path"] = snap_path

        embed_input = f"{structured['title']}\n{structured['summary']}\n{structured.get('strategic_significance', '')}\n{structured['evidence_quote']}"
        embedding = self.llm.embed_text(embed_input)

        res = self.archive.ingest_event(
            structured,
            embedding,
            raw_content=full_text,
            corroborating_only=bool(quality.get("corroborating_only")),
            reference_date=reference_date,
            merge_min_published_date=merge_min_published_date,
            high_dup_official_only=high_dup_official_only,
            high_dup_similarity_threshold=high_dup_similarity_threshold,
            high_dup_text_overlap_threshold=high_dup_text_overlap_threshold,
            max_sources_per_card=max_sources_per_card,
            is_daily_refresh=is_daily_refresh,
        )
        dedup_seen_hashes.add(u_hash)
        action = res.get("action")
        if action in (
            "skipped_corroborating_only",
            "skipped_stale_merge",
            "skipped_redundant_non_official",
            "skipped_source_cap",
        ):
            self.archive.delete_stored_file(snap_path)
            logger.info("Skipped candidate (%s, channel=%s): %s", action, channel, url)
            if action == "skipped_corroborating_only":
                return None
            return res
        return res

    def _fetch_rss_candidates(
        self,
        bu_code: str,
        bu_cfg: dict[str, Any],
        cutoff_dt: datetime,
        *,
        max_per_feed: int = 5,
    ) -> list[SearchResult]:
        candidates: list[SearchResult] = []
        keywords = bu_cfg.get("keywords") or []
        executives = bu_cfg.get("executives") or []

        for feed_url in bu_cfg.get("rss_seeds") or []:
            is_gnews = "news.google.com/rss" in feed_url
            try:
                resp = safe_http_fetch(
                    feed_url,
                    method="GET",
                    timeout=15.0,
                    connect_timeout=8.0,
                    max_bytes=DEFAULT_MAX_FETCH_BYTES,
                    truncate_on_limit=False,
                    headers={"User-Agent": "OrangeIntelHub/1.0 (+local-collector)"},
                )
                if resp.status_code != 200:
                    logger.warning("RSS %s returned status %d", feed_url, resp.status_code)
                    continue
                parsed = feedparser.parse(resp.content)
                feed_title = (parsed.feed.get("title") or urlparse(feed_url).netloc).strip()
                taken = 0
                for entry in parsed.entries[:20]:
                    link = (entry.get("link") or "").strip()
                    title = (entry.get("title") or "").strip()
                    summary_html = (entry.get("summary") or entry.get("description") or "").strip()
                    summary_clean = re.sub(r"<[^>]+>", " ", summary_html)
                    summary_clean = re.sub(r"\s+", " ", summary_clean).strip()

                    if not link or not title:
                        continue

                    # Extract real publisher name from Google News <source> tag
                    source_name = feed_title
                    if is_gnews:
                        src_obj = entry.get("source")
                        if isinstance(src_obj, dict) and src_obj.get("title"):
                            source_name = str(src_obj["title"]).strip()
                        elif " - " in title:
                            parts = title.rsplit(" - ", 1)
                            title, source_name = parts[0].strip(), parts[1].strip()

                    pub_iso: str | None = None
                    tm = entry.get("published_parsed") or entry.get("updated_parsed")
                    if tm:
                        pub_dt = datetime.fromtimestamp(calendar.timegm(tm), tz=timezone.utc)
                        if pub_dt < cutoff_dt:
                            continue
                        pub_iso = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

                    if not _is_orange_keyword_hit(f"{title} {summary_clean}", keywords, executives):
                        continue

                    candidates.append(
                        SearchResult(
                            title=title,
                            url=link,
                            snippet=summary_clean[:1000],
                            source_name=source_name,
                            published_at=pub_iso,
                            provider="google_news_rss" if is_gnews else "rss",
                        )
                    )
                    taken += 1
                    if taken >= max_per_feed:
                        break
            except (OutboundURLBlockedError, PayloadTooLargeError) as exc:
                logger.warning("Blocked or oversized RSS feed %s for BU %s: %s", feed_url, bu_code, exc)
            except Exception as exc:
                logger.warning("Failed fetching RSS %s for BU %s: %s", feed_url, bu_code, exc)
        return candidates

    def _call_web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        """Call llm.web_search while staying backward-compatible with test stubs that omit newer kwargs."""
        try:
            return self.llm.web_search(query, **kwargs)
        except TypeError:
            # Strip optional newer kwargs one layer at a time for legacy/test stub compatibility
            optional_keys = ("allow_gemini_grounding", "search_depth")
            trimmed = dict(kwargs)
            for opt_k in optional_keys:
                if opt_k in trimmed:
                    trimmed.pop(opt_k, None)
                    try:
                        return self.llm.web_search(query, **trimmed)
                    except TypeError:
                        continue
            raise

    def _run_followup_fanout(
        self,
        seed_events: list[dict[str, Any]],
        *,
        lookback_days: int,
        dimensions: list[dict[str, Any]],
        dedup_seen_hashes: set[str],
        inserted_events: list[dict[str, Any]],
        merged_events: list[dict[str, Any]],
        bu_breakdown: dict[str, int],
        errors: list[str],
        reference_date: date | None = None,
        merge_min_published_date: date | None = None,
        high_dup_official_only: bool = False,
        high_dup_similarity_threshold: float = 0.90,
        high_dup_text_overlap_threshold: float = 0.72,
        max_sources_per_card: int | None = None,
        is_daily_refresh: bool = False,
        noise_cosine_threshold: float = 0.0,
        existing_active_mat: Any = None,
        existing_active_events: list[dict[str, Any]] | None = None,
        opt_stats: dict[str, Any] | None = None,
        tavily_depth: str = "basic",
        allow_gemini_grounding: bool = False,
    ) -> int:
        """Round-2 Agentic Follow-up Fan-out: cross-verify & enrich high-priority Round-1 discoveries."""
        if not seed_events or not self.llm.has_gemini_key:
            return 0
        seeds_summary = "\n".join(
            f"- [{ev['primary_bu']}][★{ev.get('importance', 3)}] {ev['title']} ({ev.get('title_original', '')})"
            for ev in seed_events[:3]
        )
        try:
            plan = self.llm.generate_json(
                (
                    "以下是本轮 Orange Group 情报采集中发现的高优先度或重点热点线索：\n"
                    f"{seeds_summary}\n\n"
                    "请生成 2 条精准的跨语种/一手官方交叉验证跟进检索词（用于补充官方新闻稿、爱立信/爱沙尼亚/监管方回应或第二家权威媒体印证）。"
                    "每条 query 简洁聚焦（6-10个词以内），避免复杂布尔堆砌。"
                ),
                response_schema=FollowupQueriesSchema,
                deep=False,
                temperature=0.2,
                purpose="followup_plan",
            )
            followup_queries = (plan.get("queries") or [])[:2]
        except Exception as exc:
            logger.warning("Round-2 follow-up query planning skipped: %s", exc)
            return 0

        ref_d = reference_date or today_utc()
        stats = opt_stats if opt_stats is not None else {}
        followup_hits = 0
        for fq in followup_queries:
            q_text = (fq.get("query") or "").strip()
            lang = (fq.get("language") or "en").strip().lower()
            bu_hint = (fq.get("primary_bu") or "GROUP").strip().upper()
            if not q_text:
                continue
            try:
                sr_list = self._call_web_search(
                    q_text,
                    max_results=3,
                    days=lookback_days,
                    language=lang,
                    ensemble=True,
                    include_raw_content=True,
                    search_depth=tavily_depth,
                    allow_gemini_grounding=allow_gemini_grounding,
                )
                if sr_list and (noise_cosine_threshold > 0.0 or is_daily_refresh):
                    sr_list = self._filter_candidates_by_semantic_cosine(
                        sr_list,
                        anchor_text=f"Orange Group follow-up query: {q_text}\n{seeds_summary}",
                        cosine_threshold=noise_cosine_threshold,
                        ref_date=ref_d,
                        existing_active_mat=existing_active_mat,
                        existing_active_events=existing_active_events,
                        high_dup_official_only=high_dup_official_only,
                        high_dup_similarity_threshold=high_dup_similarity_threshold,
                        block_stale_merge=bool(merge_min_published_date is not None),
                        merge_min_published_date=merge_min_published_date,
                        max_stale_age_days=max(1, lookback_days),
                        stats_bucket=stats,
                    )
                fu_min_pub_date = (ref_d - timedelta(days=max(1, lookback_days))) if is_daily_refresh else None
                for sr in sr_list:
                    try:
                        res = self._process_candidate(
                            title=sr.title,
                            url=sr.url,
                            snippet=sr.snippet,
                            source_name=sr.source_name,
                            published_at=sr.published_at,
                            hint_bu=bu_hint if bu_hint in VALID_BUS else "GROUP",
                            dimensions=dimensions,
                            dedup_seen_hashes=dedup_seen_hashes,
                            raw_content_hint=sr.raw_content,
                            watchlist_item=None,
                            reference_date=ref_d,
                            merge_min_published_date=merge_min_published_date,
                            min_published_date=fu_min_pub_date,
                            high_dup_official_only=high_dup_official_only,
                            high_dup_similarity_threshold=high_dup_similarity_threshold,
                            high_dup_text_overlap_threshold=high_dup_text_overlap_threshold,
                            max_sources_per_card=max_sources_per_card,
                            is_daily_refresh=is_daily_refresh,
                            search_provider=sr.provider,
                        )
                        if not res:
                            continue
                        act = res.get("action")
                        if act == "inserted":
                            ev = res["event"]
                            inserted_events.append(ev)
                            bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                            followup_hits += 1
                        elif act == "merged":
                            merged_events.append(res["event"])
                            followup_hits += 1
                        elif act == "skipped_stale_candidate":
                            stat_k = "stale_pre_filtered_count" if res.get("stage") == "post_fetch" else "stale_post_filtered_count"
                            stats[stat_k] = int(stats.get(stat_k, 0)) + 1
                        elif act in ("skipped_stale_merge", "skipped_redundant_non_official", "skipped_source_cap"):
                            key = f"{act}_count"
                            stats[key] = int(stats.get(key, 0)) + 1
                    except Exception as exc:
                        errors.append(f"Follow-up candidate error ({sr.url}): {exc}")
            except Exception as exc:
                errors.append(f"Follow-up search failed ({q_text}): {exc}")
        return followup_hits

    def run_daily(
        self,
        *,
        bu_filter: str = "ALL",
        max_watchlist_results: int = 4,
        max_search_per_query: int = 3,
        max_candidates_per_bu: int = 8,
        enable_followup: bool = True,
        skip_rss: bool = False,
        skip_search: bool = False,
        reference_date: date | None = None,
        max_runtime_seconds: float | None = None,
        economy_mode: bool = False,
        noise_cosine_threshold: float | None = None,
        daily_search_days: int | None = None,
        allow_gemini_grounding: bool | None = None,
    ) -> dict[str, Any]:
        """Execute full daily / incremental intelligence collection under single-thread + cross-client write lock."""
        with _COLLECTOR_LOCK:
            with self.archive.storage.write_lock(
                owner="collector.run_daily",
                ttl_seconds=1800,
                wait_timeout_seconds=60.0,
            ):
                return self._run_daily_locked(
                    bu_filter=bu_filter,
                    max_watchlist_results=max_watchlist_results,
                    max_search_per_query=max_search_per_query,
                    max_candidates_per_bu=max_candidates_per_bu,
                    enable_followup=enable_followup,
                    skip_rss=skip_rss,
                    skip_search=skip_search,
                    reference_date=reference_date,
                    max_runtime_seconds=max_runtime_seconds,
                    economy_mode=economy_mode,
                    noise_cosine_threshold=noise_cosine_threshold,
                    daily_search_days=daily_search_days,
                    allow_gemini_grounding=allow_gemini_grounding,
                )

    def _run_daily_locked(
        self,
        *,
        bu_filter: str = "ALL",
        max_watchlist_results: int = 4,
        max_search_per_query: int = 3,
        max_candidates_per_bu: int = 8,
        enable_followup: bool = True,
        skip_rss: bool = False,
        skip_search: bool = False,
        reference_date: date | None = None,
        max_runtime_seconds: float | None = None,
        economy_mode: bool = False,
        noise_cosine_threshold: float | None = None,
        daily_search_days: int | None = None,
        allow_gemini_grounding: bool | None = None,
    ) -> dict[str, Any]:
        with _COLLECTOR_LOCK:
            from backend.budget_manager import get_active_cost_session

            cost_session = get_active_cost_session()
            run_started_mono = time.monotonic()
            budget_sec = float(max_runtime_seconds) if (max_runtime_seconds is not None and max_runtime_seconds > 0) else None
            budget_exhausted = False

            def _remaining_budget() -> float:
                if budget_sec is None:
                    return float("inf")
                return budget_sec - (time.monotonic() - run_started_mono)

            def _cost_degraded() -> bool:
                return bool(economy_mode or (cost_session is not None and cost_session.should_downgrade_deep()))

            def _cost_hard_capped() -> bool:
                return bool(cost_session is not None and cost_session.is_hard_capped())

            batch_pol = self._load_daily_batch_policy()
            cfg_search_days = max(
                1,
                min(7, int(daily_search_days if daily_search_days is not None else batch_pol.get("daily_search_days", 1))),
            )
            eff_noise_threshold = max(
                0.0,
                min(
                    0.95,
                    float(
                        noise_cosine_threshold
                        if noise_cosine_threshold is not None
                        else batch_pol.get("daily_noise_cosine_threshold", 0.55)
                    ),
                ),
            )
            block_stale_merge = bool(batch_pol.get("daily_block_stale_merge", True))
            high_dup_official_only = bool(batch_pol.get("daily_high_dup_official_only", True))
            high_dup_sim_thresh = float(batch_pol.get("daily_high_dup_similarity_threshold", 0.90))
            high_dup_text_thresh = float(batch_pol.get("daily_high_dup_text_overlap_threshold", 0.72))
            max_sources_per_card = int(batch_pol.get("daily_max_sources_per_card", 5))
            deep_min_importance = int(batch_pol.get("daily_resynthesis_deep_min_importance", 4))
            open_web_tavily_depth = (
                "basic"
                if (economy_mode or str(batch_pol.get("daily_tavily_open_web_depth") or "basic").lower() == "basic")
                else "advanced"
            )
            vendor_lane_schedule = str(batch_pol.get("daily_vendor_lane_schedule") or "alternate_days").strip().lower()
            pregen_tiered_enabled = bool(batch_pol.get("daily_pregen_tiered_enabled", True))
            pregen_detail_min_imp = int(batch_pol.get("daily_pregen_detail_min_importance", 4))
            eff_allow_grounding = (
                bool(allow_gemini_grounding)
                if allow_gemini_grounding is not None
                else bool(batch_pol.get("daily_allow_gemini_grounding", False))
            )

            if economy_mode:
                max_candidates_per_bu = min(max_candidates_per_bu, 6)
                enable_followup = False

            candidate_reserve = min(45.0, budget_sec * 0.25) if budget_sec is not None else 0.0
            followup_reserve = min(75.0, budget_sec * 0.35) if budget_sec is not None else 0.0
            tail_enrich_reserve = min(55.0, budget_sec * 0.30) if budget_sec is not None else 0.0

            ref_date = reference_date or today_utc()
            now_dt = utc_now()
            state = self.archive.load_state()
            if hasattr(self.llm, "sync_serpapi_usage"):
                self.llm.sync_serpapi_usage(state.get("serpapi_usage"))
            window_hours = compute_lookback_hours(state, now=now_dt, max_hours=72)
            lookback_days = max(1, math.ceil(window_hours / 24.0))
            # Missed-run recovery only triggers when an existing schedule has elapsed >30h
            is_missed_run_recovery = bool(state.get("last_run_at")) and window_hours > 30
            recovery_days = min(3, max(1, lookback_days)) if is_missed_run_recovery else 1
            # Tighten search window to today (default 1d); widen gently up to 3d when recovering from missed runs (>30h)
            effective_search_days = (
                min(3, max(cfg_search_days, recovery_days)) if is_missed_run_recovery else cfg_search_days
            )
            # Align 1-2 stale-merge floor with missed-run recovery (strict ref_date on normal runs, up to [T-2, T] on >30h recovery)
            merge_min_pub_date = (
                (ref_date - timedelta(days=max(0, recovery_days - 1))) if block_stale_merge else None
            )
            run_vendor_lane = self._should_run_vendor_lane(
                vendor_lane_schedule,
                ref_date,
                missed_run_recovery=is_missed_run_recovery,
            )
            if vendor_lane_schedule == "weekly":
                vendor_search_days = max(effective_search_days, 4)
            elif vendor_lane_schedule == "alternate_days":
                vendor_search_days = max(effective_search_days, 2)
            else:
                vendor_search_days = effective_search_days
            cutoff_dt = now_dt - timedelta(hours=min(window_hours, effective_search_days * 24 + 6))

            # Load active_30d embeddings once for zero-extra-cost pre-LLM stale/high-dup interception
            try:
                existing_feed_snapshot, existing_active_mat = self.archive.load_active_feed(include_embeddings=True)
                existing_active_events = list(existing_feed_snapshot.get("events") or [])
            except Exception:
                existing_active_events, existing_active_mat = [], None

            wl_min_pub_date = ref_date - timedelta(days=max(1, effective_search_days))
            bu_max_stale_days = max(effective_search_days, vendor_search_days if run_vendor_lane else effective_search_days)
            bu_min_pub_date = ref_date - timedelta(days=max(1, bu_max_stale_days))

            opt_stats: dict[str, Any] = {
                "search_days": effective_search_days,
                "missed_run_recovery": is_missed_run_recovery,
                "merge_min_published_date": merge_min_pub_date.isoformat() if merge_min_pub_date else None,
                "min_published_date": bu_min_pub_date.isoformat(),
                "allow_gemini_grounding": eff_allow_grounding,
                "vendor_lane_schedule": vendor_lane_schedule,
                "vendor_lane_executed": bool(run_vendor_lane and not skip_search),
                "pregen_tiered_enabled": pregen_tiered_enabled,
                "pregen_detail_min_importance": pregen_detail_min_imp,
                "noise_cosine_threshold": round(eff_noise_threshold, 3),
                "block_stale_merge": block_stale_merge,
                "high_dup_official_only": high_dup_official_only,
                "high_dup_similarity_threshold": round(high_dup_sim_thresh, 3),
                "max_sources_per_card": max_sources_per_card,
                "tavily_open_web_depth": open_web_tavily_depth,
                "noise_filtered_count": 0,
                "stale_pre_filtered_count": 0,
                "stale_post_filtered_count": 0,
                "pre_dup_filtered_count": 0,
                "skipped_stale_merge_count": 0,
                "skipped_redundant_non_official_count": 0,
                "skipped_source_cap_count": 0,
                "noise_filtered_samples": [],
            }

            def _record_skip_action(act: str, res_obj: dict[str, Any] | None = None) -> None:
                if act == "skipped_stale_candidate":
                    stage = str((res_obj or {}).get("stage") or "")
                    k = "stale_pre_filtered_count" if stage == "post_fetch" else "stale_post_filtered_count"
                    opt_stats[k] = int(opt_stats.get(k, 0)) + 1
                elif act in ("skipped_stale_merge", "skipped_redundant_non_official", "skipped_source_cap"):
                    k = f"{act}_count"
                    opt_stats[k] = int(opt_stats.get(k, 0)) + 1

            dimensions = load_dimensions(self.settings)
            watchlist = load_watchlist(self.settings)
            dedup_index = self.archive.load_url_dedup_index()
            seen_hashes: set[str] = set(dedup_index.keys())

            target_bu = bu_filter.upper() if bu_filter else "ALL"
            all_bus = list((self.taxonomy.get("business_units") or {}).keys())
            selected_bus = all_bus if target_bu == "ALL" else [b for b in all_bus if b == target_bu]

            inserted_events: list[dict[str, Any]] = []
            merged_events: list[dict[str, Any]] = []
            bu_breakdown: dict[str, int] = {b: 0 for b in all_bus}
            errors: list[str] = []

            # ---------------------------------------------------------------
            # STEP 1: Watchlist-first targeted ensemble search (status != ARCHIVED)
            # ---------------------------------------------------------------
            hits_by_watchlist: dict[str, list[str]] = {}
            checked_watchlist_ids: set[str] = set()

            for wl in watchlist:
                if _remaining_budget() <= candidate_reserve:
                    budget_exhausted = True
                    break
                if str(wl.get("status", "")).upper() == "ARCHIVED":
                    continue
                if target_bu != "ALL" and wl.get("primary_bu") != target_bu:
                    continue
                wid = wl["id"]
                checked_watchlist_ids.add(wid)
                kws = wl.get("keywords") or [wl.get("title", "")]
                # Focused atomic query (avoid bloated OR chains)
                primary_query = " ".join(kws[:2]) if len(kws) >= 2 else kws[0]
                if "orange" not in primary_query.lower():
                    primary_query = f"Orange {primary_query}"
                wl_lang = "fr" if wl.get("primary_bu") == "FRANCE" else ("es" if "españa" in wl.get("title", "").lower() else "en")

                if skip_search:
                    continue
                try:
                    results = self._call_web_search(
                        primary_query,
                        max_results=max_watchlist_results,
                        days=effective_search_days,
                        language=wl_lang,
                        ensemble=True,
                        include_raw_content=True,
                        search_depth=open_web_tavily_depth,
                        allow_gemini_grounding=eff_allow_grounding,
                    )
                    # Pre-deduplicate URL & apply active cosine noise + stale-date pre-filter
                    wl_candidates: list[SearchResult] = []
                    wl_local_hashes: set[str] = set()
                    for sr in results:
                        if not sr.url or _is_low_value_page(sr.url, sr.title):
                            continue
                        uh = url_hash(sr.url)
                        if uh in seen_hashes or uh in wl_local_hashes:
                            continue
                        wl_local_hashes.add(uh)
                        wl_candidates.append(sr)

                    wl_candidates = self._filter_candidates_by_semantic_cosine(
                        wl_candidates,
                        anchor_text=self._build_watchlist_semantic_anchor(wl),
                        cosine_threshold=eff_noise_threshold,
                        ref_date=ref_date,
                        existing_active_mat=existing_active_mat,
                        existing_active_events=existing_active_events,
                        high_dup_official_only=high_dup_official_only,
                        high_dup_similarity_threshold=high_dup_sim_thresh,
                        block_stale_merge=block_stale_merge,
                        merge_min_published_date=merge_min_pub_date,
                        max_stale_age_days=effective_search_days,
                        stats_bucket=opt_stats,
                    )

                    for sr in wl_candidates:
                        if _remaining_budget() <= candidate_reserve:
                            budget_exhausted = True
                            break
                        try:
                            res = self._process_candidate(
                                title=sr.title,
                                url=sr.url,
                                snippet=sr.snippet,
                                source_name=sr.source_name,
                                published_at=sr.published_at,
                                hint_bu=wl.get("primary_bu", "GROUP"),
                                dimensions=dimensions,
                                dedup_seen_hashes=seen_hashes,
                                raw_content_hint=sr.raw_content,
                                watchlist_item=wl,
                                reference_date=ref_date,
                                merge_min_published_date=merge_min_pub_date,
                                min_published_date=wl_min_pub_date,
                                high_dup_official_only=high_dup_official_only,
                                high_dup_similarity_threshold=high_dup_sim_thresh,
                                high_dup_text_overlap_threshold=high_dup_text_thresh,
                                max_sources_per_card=max_sources_per_card,
                                is_daily_refresh=True,
                                search_provider=sr.provider,
                            )
                            if not res:
                                continue
                            act = res.get("action")
                            if act == "inserted":
                                ev = res["event"]
                                inserted_events.append(ev)
                                bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                                hits_by_watchlist.setdefault(wid, []).append(ev["event_id"])
                            elif act == "merged":
                                ev = res["event"]
                                merged_events.append(ev)
                                hits_by_watchlist.setdefault(wid, []).append(ev["event_id"])
                            else:
                                _record_skip_action(str(act or ""), res)
                        except Exception as exc:
                            msg = f"Watchlist {wid} candidate error ({sr.url}): {exc}"
                            logger.warning(msg)
                            errors.append(msg)
                except Exception as exc:
                    msg = f"Watchlist {wid} search failed: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                if budget_exhausted:
                    break

            # Update Watchlist state machine atomically (NEVER auto-archive)
            updated_watchlist, watchlist_hits, expired_ids = update_watchlist_after_check(
                watchlist,
                hits_by_watchlist,
                checked_ids=checked_watchlist_ids,
                reference_date=ref_date,
                expire_days=self.settings.watchlist_expire_days,
            )
            save_watchlist(self.settings, updated_watchlist)

            # ---------------------------------------------------------------
            # STEP 2: 5-BU Three-Lane Search (Authority Whitelist + Vendor + Open-Web) & RSS Fusion
            # ---------------------------------------------------------------
            vendor_domains = self._resolve_vendor_domains()
            for bu_code in selected_bus:
                if budget_exhausted or _remaining_budget() <= candidate_reserve:
                    budget_exhausted = True
                    break
                bu_cfg = self.taxonomy["business_units"][bu_code]
                bu_auth_domains = self._resolve_authority_domains(bu_code)
                candidates: list[SearchResult] = []

                # 2a. Three-Lane Search: Lane A (Authority Whitelist), Lane B (Vendor/Partner), Lane C (Open-Web Ensemble)
                if not skip_search:
                    atomic_queries = bu_cfg.get("search_queries") or []
                    if not atomic_queries:
                        kws = bu_cfg.get("keywords") or []
                        langs = bu_cfg.get("languages") or ["en"]
                        atomic_queries = [{"q": f"{kw} Orange", "lang": langs[0]} for kw in kws[:2]]

                    # Lane A: Authority Whitelist (Official Newsrooms + Regulators + Tier-1 Telecom/Finance Trade)
                    if atomic_queries and bu_auth_domains:
                        first_q = atomic_queries[0]
                        fq_str = first_q["q"] if isinstance(first_q, dict) else str(first_q)
                        fq_lang = first_q.get("lang", "en") if isinstance(first_q, dict) else "en"
                        try:
                            candidates.extend(
                                self._call_web_search(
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

                    # Lane B: Vendor / Partner Joint Releases (scheduled alternate-day / weekly polling to cut search credits)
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
                                self._call_web_search(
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

                    # Lane C: Open-Web Multilingual Ensemble (Tavily + Brave + surgical 1/BU/day SerpApi Google News)
                    serpapi_q_idx = (
                        (ref_date.day % len(atomic_queries))
                        if (bu_code in ("EUROPE", "OMEA") and atomic_queries)
                        else 0
                    )
                    for q_idx, q_item in enumerate(atomic_queries):
                        q_str = q_item["q"] if isinstance(q_item, dict) else str(q_item)
                        lang = q_item.get("lang", "en") if isinstance(q_item, dict) else "en"
                        try:
                            sr_list = self._call_web_search(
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
                            candidates.extend(sr_list)
                        except Exception as exc:
                            msg = f"BU {bu_code} search failed ({lang}): {exc}"
                            logger.warning(msg)
                            errors.append(msg)

                # 2b. Industry RSS + Multilingual Google News RSS seeds
                if not skip_rss:
                    candidates.extend(self._fetch_rss_candidates(bu_code, bu_cfg, cutoff_dt, max_per_feed=3))

                # Pre-deduplicate candidates for this BU
                bu_unique: list[SearchResult] = []
                bu_local_hashes: set[str] = set()
                for sr in candidates:
                    if not sr.url or _is_low_value_page(sr.url, sr.title):
                        continue
                    uh = url_hash(sr.url)
                    if uh in seen_hashes or uh in bu_local_hashes:
                        continue
                    bu_local_hashes.add(uh)
                    bu_unique.append(sr)

                # Active Pre-LLM semantic cosine noise filter + stale-date/high-dup interception
                bu_unique = self._filter_candidates_by_semantic_cosine(
                    bu_unique,
                    anchor_text=self._build_bu_semantic_anchor(bu_code, bu_cfg),
                    cosine_threshold=eff_noise_threshold,
                    ref_date=ref_date,
                    existing_active_mat=existing_active_mat,
                    existing_active_events=existing_active_events,
                    high_dup_official_only=high_dup_official_only,
                    high_dup_similarity_threshold=high_dup_sim_thresh,
                    block_stale_merge=block_stale_merge,
                    merge_min_published_date=merge_min_pub_date,
                    max_stale_age_days=max(effective_search_days, vendor_search_days if run_vendor_lane else effective_search_days),
                    stats_bucket=opt_stats,
                )

                bu_unique = self._rerank_candidates(
                    bu_unique,
                    focus_terms=list(bu_cfg.get("keywords") or []),
                    authority_domains=bu_auth_domains,
                )

                processed_bu = 0
                for sr in bu_unique:
                    if processed_bu >= max_candidates_per_bu:
                        break
                    if _remaining_budget() <= candidate_reserve:
                        budget_exhausted = True
                        logger.info(
                            "Runtime budget guardrail reached during BU %s candidate loop (%.1fs remaining); finalizing cleanly.",
                            bu_code,
                            _remaining_budget(),
                        )
                        break
                    try:
                        res = self._process_candidate(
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
                        if not res:
                            continue
                        act = res.get("action")
                        if act == "inserted":
                            ev = res["event"]
                            inserted_events.append(ev)
                            bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                        elif act == "merged":
                            merged_events.append(res["event"])
                        else:
                            _record_skip_action(str(act or ""), res)
                    except Exception as exc:
                        msg = f"BU {bu_code} candidate error ({sr.url}): {exc}"
                        logger.warning(msg)
                        errors.append(msg)
                if budget_exhausted:
                    break

            # ---------------------------------------------------------------
            # STEP 2.5: Round-2 Agentic Follow-up Fan-out for High-Priority Leads (skip already-OFFICIAL seeds)
            # ---------------------------------------------------------------
            followup_hits = 0
            if enable_followup and not skip_search:
                if _remaining_budget() <= followup_reserve or _cost_degraded() or _cost_hard_capped():
                    budget_exhausted = True
                    logger.info(
                        "Skipping Round-2 follow-up fan-out due to runtime/cost budget guardrail (%.1fs remaining, cost_degraded=%s).",
                        _remaining_budget(),
                        _cost_degraded(),
                    )
                else:
                    high_priority_seeds = sorted(
                        [
                            e
                            for e in inserted_events
                            if (int(e.get("importance", 0)) >= 4 or e.get("watchlist_id"))
                            and str(e.get("source_channel") or "").upper() != "OFFICIAL"
                        ],
                        key=lambda e: (int(e.get("importance", 0)), bool(e.get("watchlist_id"))),
                        reverse=True,
                    )
                    if high_priority_seeds:
                        followup_hits = self._run_followup_fanout(
                            high_priority_seeds,
                            lookback_days=effective_search_days,
                            dimensions=dimensions,
                            dedup_seen_hashes=seen_hashes,
                            inserted_events=inserted_events,
                            merged_events=merged_events,
                            bu_breakdown=bu_breakdown,
                            errors=errors,
                            reference_date=ref_date,
                            merge_min_published_date=merge_min_pub_date,
                            high_dup_official_only=high_dup_official_only,
                            high_dup_similarity_threshold=high_dup_sim_thresh,
                            high_dup_text_overlap_threshold=high_dup_text_thresh,
                            max_sources_per_card=max_sources_per_card,
                            is_daily_refresh=True,
                            noise_cosine_threshold=eff_noise_threshold,
                            existing_active_mat=existing_active_mat,
                            existing_active_events=existing_active_events,
                            opt_stats=opt_stats,
                            tavily_depth=open_web_tavily_depth,
                            allow_gemini_grounding=eff_allow_grounding,
                        )

            # Separate inserted (new cards) vs merged (existing cards that gained new sources today)
            inserted_ids = list(
                dict.fromkeys(str(ev["event_id"]) for ev in inserted_events if ev.get("event_id"))
            )
            inserted_id_set = set(inserted_ids)
            merged_ids = list(
                dict.fromkeys(
                    str(ev["event_id"])
                    for ev in merged_events
                    if ev.get("event_id") and str(ev["event_id"]) not in inserted_id_set
                )
            )
            run_touched_ids = list(dict.fromkeys([*inserted_ids, *merged_ids]))

            # ---------------------------------------------------------------
            # STEP 3: Incremental localization + enrichment + scoped multi-source resynthesis
            # ---------------------------------------------------------------
            if run_touched_ids:
                if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
                    self.localize_archive_to_chinese(months=1, batch_size=8)
                else:
                    budget_exhausted = True
                if self.llm.has_gemini_key:
                    if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
                        self.audit_and_enrich_archive(months=1, batch_size=6)
                    else:
                        budget_exhausted = True
                    if _remaining_budget() > tail_enrich_reserve and not _cost_hard_capped():
                        self.cross_link_and_resynthesize(
                            months=1,
                            max_sources_per_card=max_sources_per_card,
                            consolidate=False,
                            max_resynthesize_per_run=4,
                            target_event_ids=set(run_touched_ids),
                            skip_cross_link_phase=True,
                            deep_min_importance=deep_min_importance,
                            economy_mode=_cost_degraded(),
                        )
                    else:
                        budget_exhausted = True
                        logger.info(
                            "Skipping heavy tail resynthesis due to runtime/cost budget guardrail (%.1fs remaining, cost_capped=%s).",
                            _remaining_budget(),
                            _cost_hard_capped(),
                        )
            active_payload = self.archive.rebuild_active_feed(reference_date=ref_date)

            # STEP 3.5: Time-based 7-day auto-archive sweep (protects Watchlist items with '保持关注')
            latest_wl = load_watchlist(self.settings)
            auto_arc = self.archive.run_auto_archive(latest_wl, reference_date=ref_date)
            if auto_arc.get("archived_watchlists_count", 0) > 0:
                save_watchlist(self.settings, latest_wl)
            if auto_arc.get("archived_events_count", 0) > 0 or auto_arc.get("archived_watchlists_count", 0) > 0:
                active_payload, _ = self.archive.load_active_feed(include_embeddings=False)

            elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
            now_iso = utc_now_iso()
            serpapi_usage = (
                self.llm.get_serpapi_usage()
                if hasattr(self.llm, "get_serpapi_usage")
                else state.get("serpapi_usage")
            )
            run_date = ref_date.isoformat() if ref_date else now_iso[:10]
            daily_refresh_batches, daily_refreshed_ids, daily_content_date = update_daily_refresh_batches(
                state,
                run_date=run_date,
                run_touched_ids=run_touched_ids,
                inserted_event_ids=inserted_ids,
                merged_event_ids=merged_ids,
            )
            latest_batch = daily_refresh_batches[0] if daily_refresh_batches else {}
            daily_inserted_ids = list(latest_batch.get("inserted_event_ids") or [])
            daily_merged_ids = list(latest_batch.get("merged_event_ids") or [])

            # STEP 3.8: Tiered dual-tab pre-generation (today's touched & ★4+ -> News+Detail; regular ★1–3 -> News only)
            analysis_pregen: dict[str, Any] = {
                "section": "tiered" if pregen_tiered_enabled else "all",
                "tiered_mode": pregen_tiered_enabled,
                "full_dual_targets_count": 0,
                "news_only_targets_count": 0,
                "attempted": 0,
                "generated": 0,
                "cache_hits": 0,
                "failed": 0,
                "skipped_budget": 0,
                "bundle_ready_count": 0,
                "elapsed_seconds": 0.0,
            }
            active_events_list = list(active_payload.get("events") or [])
            active_by_id = {str(ev.get("event_id") or ""): ev for ev in active_events_list if ev.get("event_id")}
            if _cost_degraded():
                # In economy / soft-cap degraded mode, focus strictly on today's touched + top high-importance events
                high_imp_ids = [
                    str(ev.get("event_id") or "")
                    for ev in active_events_list
                    if ev.get("event_id") and int(ev.get("importance") or 0) >= pregen_detail_min_imp
                ]
                pregen_targets = list(dict.fromkeys([*run_touched_ids, *daily_refreshed_ids, *high_imp_ids]))[:12]
            else:
                all_active_ids = [
                    str(ev.get("event_id") or "")
                    for ev in active_events_list
                    if ev.get("event_id")
                ]
                pregen_targets = list(dict.fromkeys([*run_touched_ids, *daily_refreshed_ids, *all_active_ids]))

            section_by_eid: dict[str, str] | None = None
            if pregen_tiered_enabled and pregen_targets:
                priority_dual_ids = set(run_touched_ids) | set(daily_refreshed_ids)
                section_by_eid = {}
                for eid in pregen_targets:
                    ev_obj = active_by_id.get(eid) or {}
                    imp_val = int(ev_obj.get("importance") or 0)
                    if eid in priority_dual_ids or imp_val >= pregen_detail_min_imp:
                        section_by_eid[eid] = "all"
                    else:
                        section_by_eid[eid] = "news"

            if (
                pregen_targets
                and not _cost_hard_capped()
                and (_remaining_budget() > 15.0 or not getattr(self.llm, "has_gemini_key", False))
            ):
                try:
                    from .event_analysis import pregenerate_event_analyses

                    pregen_budget = (
                        420.0
                        if budget_sec is None
                        else min(180.0, max(15.0, _remaining_budget() - 10.0))
                    )
                    analysis_pregen = pregenerate_event_analyses(
                        self.archive,
                        self.llm,
                        self.settings,
                        pregen_targets,
                        section="all",
                        section_by_event_id=section_by_eid,
                        max_events=None,
                        max_workers=2,
                        budget_seconds=pregen_budget,
                        rebuild_bundle=True,
                    )
                except Exception as exc:
                    logger.warning("Daily dual-tab analysis pre-generation failed: %s", exc)
                    errors.append(f"analysis_pregen:{exc}")

            elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
            cost_capped_flag = _cost_hard_capped()
            cost_degraded_flag = _cost_degraded()
            opt_stats["inserted_count"] = len(inserted_ids)
            opt_stats["merged_count"] = len(merged_ids)
            new_state = {
                "last_run_at": now_iso,
                "last_mode": "daily",
                "last_bu_filter": target_bu,
                "last_daily_run_at": now_iso,
                "last_daily_content_date": daily_content_date,
                "last_daily_refreshed_event_ids": daily_refreshed_ids[:50],
                "last_daily_inserted_event_ids": daily_inserted_ids[:50],
                "last_daily_merged_event_ids": daily_merged_ids[:50],
                "daily_refresh_batches": daily_refresh_batches,
                "last_refreshed_event_ids": run_touched_ids[:50],
                "last_daily_optimization_stats": opt_stats,
                "last_news_pregen": analysis_pregen,
                "last_analysis_pregen": analysis_pregen,
                "last_search_provider": getattr(self.llm, "search_provider_name", "unknown"),
                "last_window_hours": window_hours,
                "last_new_events_count": len(inserted_events),
                "last_merged_events_count": len(merged_events),
                "last_followup_hits_count": followup_hits,
                "last_bu_breakdown": bu_breakdown,
                "last_watchlist_hits": watchlist_hits,
                "last_expired_watchlist_ids": expired_ids,
                "last_auto_archive_at": now_iso,
                "last_auto_archived_events_count": auto_arc.get("archived_events_count", 0),
                "last_auto_archived_watchlists_count": auto_arc.get("archived_watchlists_count", 0),
                "total_active_30d": active_payload["total"],
                "active_14d_count": active_payload["active_count"],
                "cooling_30d_count": active_payload["cooling_count"],
                "last_elapsed_seconds": elapsed_seconds,
                "last_budget_exhausted": budget_exhausted or cost_capped_flag,
                "last_budget_capped": cost_capped_flag,
                "last_economy_mode": cost_degraded_flag,
                "serpapi_usage": serpapi_usage,
                "last_errors": errors[:20],
            }
            self.archive.save_state(new_state)

            return {
                "status": "ok",
                "search_provider": new_state["last_search_provider"],
                "window_hours": window_hours,
                "new_events_count": len(inserted_events),
                "merged_events_count": len(merged_events),
                "followup_hits_count": followup_hits,
                "bu_breakdown": bu_breakdown,
                "watchlist_hits": watchlist_hits,
                "expired_watchlist_ids": expired_ids,
                "auto_archive": auto_arc,
                "news_pregen": analysis_pregen,
                "analysis_pregen": analysis_pregen,
                "total_active_30d": active_payload["total"],
                "elapsed_seconds": elapsed_seconds,
                "budget_exhausted": budget_exhausted or cost_capped_flag,
                "budget_capped": cost_capped_flag,
                "economy_mode": cost_degraded_flag,
                "serpapi_usage": serpapi_usage,
                "daily_content_date": daily_content_date,
                "daily_refreshed_event_ids": daily_refreshed_ids[:50],
                "daily_inserted_event_ids": daily_inserted_ids[:50],
                "daily_merged_event_ids": daily_merged_ids[:50],
                "optimization_stats": opt_stats,
                "errors": errors,
                "state": new_state,
            }

    # -----------------------------------------------------------------------
    # Scoped Refresh Pre-Flight Estimator & Targeted Fast Execution
    # -----------------------------------------------------------------------

    def _resolve_sub_unit(self, bu_code: str, sub_unit_code: str | None) -> tuple[str, dict[str, Any] | None]:
        """Resolve a sub_unit code against orange_taxonomy.json, inferring parent BU if needed."""
        code = str(sub_unit_code or "").strip().upper()
        if not code:
            return bu_code, None
        bus = self.taxonomy.get("business_units") or {}
        if bu_code in bus:
            for su in bus[bu_code].get("sub_units") or []:
                if str(su.get("code") or "").strip().upper() == code:
                    return bu_code, su
        for b_key, b_cfg in bus.items():
            for su in b_cfg.get("sub_units") or []:
                if str(su.get("code") or "").strip().upper() == code:
                    return b_key, su
        return bu_code, None

    def _build_extra_focus_queries(
        self,
        extra_focus: str,
        *,
        anchor: str,
        lang: str,
        site_prefix: str = "",
        expand_with_llm: bool = False,
    ) -> list[dict[str, str]]:
        """Build 1-2 targeted search queries incorporating the user's supplementary focus input."""
        focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
        if not focus:
            return []
        out: list[dict[str, str]] = []
        if expand_with_llm and self.llm.has_gemini_key:
            lang_hint = (
                f"Generate 2 concise web news search queries: 1 in English ('en') and 1 in the local market language ('{lang}')."
                if lang and lang != "en"
                else "Generate 1 to 2 concise English ('en') web news search queries."
            )
            try:
                raw = self.llm.generate_json(
                    (
                        f"Target Orange entity/scope: {anchor}\n"
                        f"User supplementary focus: {focus}\n"
                        f"{lang_hint} Faithfully translate any Chinese or non-local terms in the user's focus into precise telecom/industry keywords "
                        "(e.g. '5G SA首发' -> '5G SA standalone launch'), strictly stay on the user's focus topic without adding unrelated generic topics, "
                        'and include the exact target Orange entity name. Return JSON: {"queries": [{"q": "...", "lang": "en"}]}'
                    ),
                    temperature=0.1,
                    purpose="focus_expand",
                )
                for item in (raw.get("queries") or [])[:2]:
                    q_txt = re.sub(r"\s+", " ", str(item.get("q") or "").strip())
                    if q_txt:
                        out.append({"q": f"{site_prefix}{q_txt}".strip(), "lang": str(item.get("lang") or lang)})
            except Exception as exc:
                logger.debug("LLM focus expansion skipped, using deterministic query fusion: %s", exc)

        if not out:
            base_q = focus if "orange" in focus.lower() or anchor.lower() in focus.lower() else f'"{anchor}" {focus}'
            out.append({"q": f"{site_prefix}{base_q}".strip(), "lang": lang})
        return out

    def _build_scoped_subset_queries(
        self,
        *,
        bu: str = "ALL",
        sub_unit: str | None = None,
        keyword: str | None = None,
        custom_keywords: list[str] | None = None,
        extra_focus: str | None = None,
        include_default_queries: bool = False,
        dimensions: list[str] | None = None,
        source_name: str | None = None,
        event_ids: list[str] | None = None,
        active_events: list[dict[str, Any]] | None = None,
        expand_focus_with_llm: bool = False,
    ) -> list[dict[str, str]]:
        """Derive concise atomic queries for a BU sub-unit or filtered/selected subset of sources & events."""
        queries: list[dict[str, str]] = []
        seen_q: set[str] = set()
        bu_code, su_cfg = self._resolve_sub_unit((bu or "ALL").upper(), sub_unit)
        bu_lang = "fr" if bu_code == "FRANCE" else ("es" if bu_code == "EUROPE" else "en")
        if su_cfg and (su_cfg.get("search_queries") or []):
            first_sq = su_cfg["search_queries"][0]
            if isinstance(first_sq, dict) and first_sq.get("lang"):
                bu_lang = str(first_sq["lang"])

        anchor = (
            str(su_cfg.get("short_label") or su_cfg.get("code") or "Orange")
            if su_cfg
            else (
                "Orange Group"
                if bu_code in ("ALL", "GROUP")
                else ("Orange Business" if bu_code == "OB" else f"Orange {bu_code}")
            )
        )

        def _add_q(q_str: str, lang: str = "en") -> None:
            cleaned = re.sub(r"\s+", " ", str(q_str or "").strip())
            if not cleaned:
                return
            key = cleaned.lower()
            if key not in seen_q:
                seen_q.add(key)
                queries.append({"q": cleaned, "lang": lang})

        site_prefix = ""
        if source_name:
            sn = str(source_name).strip()
            if "." in sn and " " not in sn:
                site_prefix = f"site:{sn} "
            elif sn:
                site_prefix = f'"{sn}" '

        cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
        cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
        has_extra_focus = bool(cleaned_extra_focus)
        focus_only_mode = bool(has_extra_focus and not include_default_queries and not cleaned_custom_kws)

        # 1. Supplementary natural-language / topic focus takes highest priority (Focus-First)
        if has_extra_focus:
            for fq in self._build_extra_focus_queries(
                cleaned_extra_focus,
                anchor=anchor,
                lang=bu_lang,
                site_prefix=site_prefix,
                expand_with_llm=expand_focus_with_llm,
            ):
                _add_q(fq["q"], fq["lang"])

        # 2. User-reviewed custom keywords (when explicitly modified in review modal)
        if cleaned_custom_kws:
            for ck in cleaned_custom_kws[:4]:
                low_ck = ck.lower()
                if "orange" in low_ck or "totem" in low_ck or "sonatel" in low_ck or "masorange" in low_ck or "mauritius telecom" in low_ck:
                    q_body = ck
                else:
                    q_body = f'"{anchor}" {ck}'
                _add_q(f"{site_prefix}{q_body}", bu_lang)

        # 3. Sub-unit / BU default broad queries: suppressed in focus-only mode unless user opts in
        if su_cfg and not cleaned_custom_kws and (not has_extra_focus or include_default_queries):
            for item in (su_cfg.get("search_queries") or [])[:2]:
                q_s = item["q"] if isinstance(item, dict) else str(item)
                q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
                _add_q(f"{site_prefix}{q_s}", q_l)
        elif (
            not su_cfg
            and bu_code != "ALL"
            and bu_code in (self.taxonomy.get("business_units") or {})
            and has_extra_focus
            and include_default_queries
            and not cleaned_custom_kws
        ):
            for item in (self.taxonomy["business_units"][bu_code].get("search_queries") or [])[:2]:
                q_s = item["q"] if isinstance(item, dict) else str(item)
                q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
                _add_q(f"{site_prefix}{q_s}", q_l)

        if keyword and str(keyword).strip():
            kw_clean = str(keyword).strip()
            base = kw_clean if "orange" in kw_clean.lower() else f'"{anchor}" {kw_clean}'
            _add_q(f"{site_prefix}{base}", bu_lang)

        # Selected dimensions -> use top dimension keywords (skip when focus-only mode to keep laser focus)
        dim_list = [str(d).strip() for d in (dimensions or []) if str(d).strip()]
        if dim_list and not focus_only_mode:
            all_dims = {d["code"]: d for d in load_dimensions(self.settings)}
            bu_hint = f"{anchor} " if su_cfg else ("" if bu_code in ("ALL", "GROUP") else f"{bu_code} ")
            for dc in dim_list[:3]:
                dm = all_dims.get(dc)
                if not dm:
                    continue
                dkws = [str(k).strip() for k in (dm.get("keywords") or []) if str(k).strip()]
                q_body = " ".join(dkws[:2]) if dkws else dm.get("label", dc)
                base = f"{bu_hint}{q_body}" if "orange" in bu_hint.lower() else f"Orange {bu_hint}{q_body}"
                _add_q(f"{site_prefix}{base}", bu_lang)

        # Source-only filter (e.g. clicked a top source chip like arcep.fr)
        if source_name and not queries:
            bu_hint = "" if bu_code in ("ALL", "GROUP") else f"{bu_code} "
            _add_q(f"{site_prefix}Orange {bu_hint}telecom", bu_lang)

        # Specific event_ids (checked subset or filtered result subset) -> derive targeted topic queries
        if event_ids and not cleaned_custom_kws and not focus_only_mode:
            ev_list = active_events
            if ev_list is None:
                feed, _ = self.archive.load_active_feed(include_embeddings=False)
                ev_list = feed.get("events") or []
            ev_by_id = {e.get("event_id"): e for e in ev_list if e.get("event_id")}
            for eid in event_ids[:4]:
                ev = ev_by_id.get(eid)
                if not ev or len(queries) >= 5:
                    break
                ents = ev.get("entities") or {}
                key_ents = [
                    str(x).strip()
                    for k in ("vendors_partners", "regulators", "executives")
                    for x in (ents.get(k) or [])
                    if str(x).strip() and str(x).strip().lower() != "orange"
                ]
                orig_t = (ev.get("title_original") or ev.get("title") or "").strip()
                ev_bu = ev.get("primary_bu", "GROUP")
                ev_lang = "fr" if ev_bu == "FRANCE" else "en"
                if key_ents:
                    _add_q(f"{site_prefix}Orange {' '.join(key_ents[:2])}", ev_lang)
                elif orig_t:
                    _add_q(f"{site_prefix}{orig_t[:68]}", ev_lang)

        # Fallback if a filter like only_pdf / channel / date was set without keyword/source/event_ids
        if not queries:
            if bu_code != "ALL" and bu_code in (self.taxonomy.get("business_units") or {}):
                bu_qs = (self.taxonomy["business_units"][bu_code].get("search_queries") or [])[:2]
                for item in bu_qs:
                    q_s = item["q"] if isinstance(item, dict) else str(item)
                    q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
                    _add_q(f"{site_prefix}{q_s}", q_l)
            else:
                _add_q(f"{site_prefix}Orange Group telecom strategy 2026", "en")

        return queries[:6]

    def estimate_scoped_refresh(
        self,
        *,
        scope_type: str = "",
        bu: str = "ALL",
        sub_unit: str | None = None,
        watchlist_id: str | None = None,
        keyword: str | None = None,
        custom_keywords: list[str] | None = None,
        extra_focus: str | None = None,
        lookback_days: int | None = None,
        include_default_queries: bool = False,
        dimensions: list[str] | None = None,
        source_name: str | None = None,
        source_channel: str | None = None,
        date_filter: str | None = None,
        only_multi_source: bool = False,
        only_pdf: bool = False,
        event_ids: list[str] | None = None,
        matched_count: int = 0,
        fast_mode: bool = False,
        skip_rss: bool = False,
        skip_search: bool = False,
    ) -> dict[str, Any]:
        """Estimate scoped refresh duration & build reviewable keywords/semantic preview before execution."""
        bu_code, su_cfg = self._resolve_sub_unit((bu or "ALL").upper(), sub_unit)
        su_code = str(su_cfg.get("code") or "") if su_cfg else None
        su_label = str(su_cfg.get("label") or su_cfg.get("short_label") or "") if su_cfg else ""
        su_short = str(su_cfg.get("short_label") or su_label) if su_cfg else ""
        effective_lookback_days = max(1, min(365, int(lookback_days))) if lookback_days else 7
        lookback_lbl = (
            f"近 1 年（{effective_lookback_days} 天）"
            if effective_lookback_days >= 365
            else f"最近 {effective_lookback_days} 天"
        )
        dims = [d for d in (dimensions or []) if str(d).strip()]
        ev_ids = [e for e in (event_ids or []) if str(e).strip()]
        cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
        cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
        focus_only_mode = bool(cleaned_extra_focus and not include_default_queries and not cleaned_custom_kws)

        has_subset_filter = bool(
            (keyword and keyword.strip())
            or dims
            or (source_name and source_name.strip())
            or (source_channel and source_channel.upper() != "ALL")
            or (date_filter and date_filter.strip())
            or only_multi_source
            or only_pdf
            or ev_ids
        )

        resolved_type = (scope_type or "").strip().lower()
        if not resolved_type:
            if watchlist_id:
                resolved_type = "watchlist"
            elif has_subset_filter:
                resolved_type = "filtered_subset"
            elif su_cfg is not None:
                resolved_type = "sub_unit"
            elif bu_code != "ALL" and bu_code in (self.taxonomy.get("business_units") or {}):
                resolved_type = "bu"
            else:
                resolved_type = "none"
        elif resolved_type == "bu" and su_cfg is not None:
            resolved_type = "sub_unit"

        if resolved_type == "none":
            return {
                "valid_scope": False,
                "scope_type": "none",
                "scope_label": "未选定范围",
                "reason": "禁止全局刷新：请先选定业务板块、子网/条线、热点卡片、筛选条件或勾选情报子集。",
                "estimated_seconds": 0,
                "limit_seconds": 120,
                "exceeds_limit": False,
                "default_keywords": [],
                "applied_keywords": [],
                "semantic_intent": "",
                "extra_focus": "",
                "lookback_days": effective_lookback_days,
                "include_default_queries": bool(include_default_queries),
                "focus_only_mode": False,
                "queries_preview": [],
            }

        is_gdrive = (self.settings.storage_backend or "local").lower() == "gdrive"
        storage_sec = 14 if is_gdrive else 3
        watchlist = load_watchlist(self.settings)

        query_count = 0
        rss_count = 0
        wl_count = 0
        expected_candidates = 0
        scope_label = ""
        breakdown: list[dict[str, Any]] = []
        suggestions: list[str] = []
        default_keywords: list[str] = []
        semantic_intent = ""
        queries_preview: list[dict[str, str]] = []

        if resolved_type == "watchlist":
            wl_obj = next((w for w in watchlist if w.get("id") == watchlist_id), None)
            if not wl_obj:
                return {
                    "valid_scope": False,
                    "scope_type": "watchlist",
                    "scope_label": "热点不存在",
                    "reason": f"未找到热点卡片 ({watchlist_id})",
                    "estimated_seconds": 0,
                    "limit_seconds": 120,
                    "exceeds_limit": False,
                    "default_keywords": [],
                    "applied_keywords": [],
                    "semantic_intent": "",
                    "extra_focus": cleaned_extra_focus,
                    "lookback_days": effective_lookback_days,
                    "include_default_queries": bool(include_default_queries),
                    "focus_only_mode": focus_only_mode,
                    "queries_preview": [],
                }
            scope_label = f"热点卡片：{wl_obj.get('title', watchlist_id)}"
            wl_count = 1
            default_keywords = [str(k).strip() for k in (wl_obj.get("keywords") or [wl_obj.get("title", "")]) if str(k).strip()]
            eff_kws = cleaned_custom_kws or default_keywords
            wl_lang = "fr" if wl_obj.get("primary_bu") == "FRANCE" else ("es" if "españa" in str(wl_obj.get("title", "")).lower() else "en")
            primary_q = " ".join(eff_kws[:2]) if len(eff_kws) >= 2 else (eff_kws[0] if eff_kws else str(wl_obj.get("title", "")))
            if primary_q and "orange" not in primary_q.lower():
                primary_q = f"Orange {primary_q}"
            if cleaned_extra_focus:
                queries_preview.extend(
                    self._build_extra_focus_queries(
                        cleaned_extra_focus,
                        anchor=str(wl_obj.get("title") or "Orange"),
                        lang=wl_lang,
                    )
                )
            if primary_q and (not focus_only_mode):
                queries_preview.append({"q": primary_q, "lang": wl_lang})
            semantic_intent = (
                f"聚焦追踪热点「{wl_obj.get('title', '')}」下的专项焦点「{cleaned_extra_focus}」（已屏蔽泛化默认词 · 回溯 {lookback_lbl}）"
                if focus_only_mode
                else (
                    f"持续追踪热点「{wl_obj.get('title', '')}」最新续报与权威印证（回溯 {lookback_lbl}）"
                    + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "")
                )
            )
            query_count = 0 if skip_search else max(1, len(queries_preview))
            expected_candidates = min(8, query_count * 4) if not skip_search else 0
            search_sec = query_count * 10
            proc_sec = expected_candidates * 4
            enrich_sec = 10 if self.llm.has_gemini_key else 3
            total_sec = search_sec + proc_sec + enrich_sec + storage_sec
            fast_sec = max(20, total_sec - 8)
            breakdown = [
                {"step": f"热点定向双引擎检索（{query_count} 组查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
                {"step": f"正文抓取、向量去重与结构化入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
                {"step": "增量研判与热点状态刷新", "seconds": enrich_sec},
                {"step": "Google Drive 云端归档同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
            ]

        elif resolved_type in ("sub_unit", "filtered_subset"):
            queries_preview = self._build_scoped_subset_queries(
                bu=bu_code,
                sub_unit=su_code,
                keyword=keyword,
                custom_keywords=cleaned_custom_kws,
                extra_focus=cleaned_extra_focus,
                include_default_queries=include_default_queries,
                dimensions=dims,
                source_name=source_name,
                event_ids=ev_ids,
            )
            if su_cfg:
                default_keywords.extend(str(k).strip() for k in (su_cfg.get("keywords") or []) if str(k).strip())
            if keyword and keyword.strip():
                default_keywords.insert(0, keyword.strip())
            if dims:
                all_dims = {d["code"]: d for d in load_dimensions(self.settings)}
                for dc in dims[:3]:
                    dm = all_dims.get(dc)
                    if dm:
                        default_keywords.extend(str(k).strip() for k in (dm.get("keywords") or [])[:2] if str(k).strip())
            if not default_keywords and bu_code in (self.taxonomy.get("business_units") or {}):
                default_keywords = [
                    str(k).strip()
                    for k in (self.taxonomy["business_units"][bu_code].get("keywords") or [])
                    if str(k).strip()
                ]
            # Deduplicate default keywords preserving order
            seen_dk: set[str] = set()
            default_keywords = [k for k in default_keywords if not (k.lower() in seen_dk or seen_dk.add(k.lower()))][:8]

            query_count = 0 if skip_search else len(queries_preview)
            eff_subset_size = max(len(ev_ids), int(matched_count or 0))
            parts = []
            if bu_code != "ALL":
                parts.append(f"{bu_code} · {su_short}" if su_short else f"板块 {bu_code}")
            elif su_short:
                parts.append(su_short)
            if keyword and keyword.strip():
                parts.append(f"关键词「{keyword.strip()[:16]}」")
            if source_name and source_name.strip():
                parts.append(f"信源「{source_name.strip()}」")
            if dims:
                parts.append(f"{len(dims)} 个维度")
            if only_multi_source:
                parts.append("仅多源")
            if only_pdf:
                parts.append("仅PDF")
            if ev_ids and not parts:
                parts.append(f"已选 {len(ev_ids)} 条情报子集")

            if resolved_type == "sub_unit" and su_cfg:
                scope_label = f"细分板块：{bu_code} · {su_label}"
                base_sem = str(su_cfg.get("semantic_focus") or f"聚焦 {bu_code} 板块下 {su_label} 的最新业务、监管与战略动态")
            else:
                scope_label = f"筛选子集：{' · '.join(parts) if parts else f'{eff_subset_size} 条信源'}"
                base_sem = (
                    str(su_cfg.get("semantic_focus"))
                    if su_cfg and su_cfg.get("semantic_focus")
                    else f"定向采集「{' · '.join(parts) if parts else '当前筛选子集'}」关联的高密度权威动态"
                )
            if focus_only_mode:
                semantic_intent = (
                    f"聚焦优先模式：严格围绕「{su_label or scope_label}」下的补充焦点「{cleaned_extra_focus}」检索"
                    f"（已屏蔽泛化默认词，执行时自动多语种扩展 · 回溯 {lookback_lbl}）"
                )
            else:
                semantic_intent = (
                    base_sem
                    + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "")
                    + f"（回溯 {lookback_lbl}）"
                )

            expected_candidates = min(14, max(3, query_count * 3 + (2 if eff_subset_size > 12 else 0))) if not skip_search else 0
            search_sec = query_count * 11
            proc_sec = expected_candidates * 4
            followup_sec = 0 if (fast_mode or skip_search or query_count <= 2) else 22
            enrich_sec = (14 + min(24, query_count * 4)) if self.llm.has_gemini_key else 4
            total_sec = search_sec + proc_sec + followup_sec + enrich_sec + storage_sec
            fast_sec = max(25, search_sec + min(proc_sec, 20) + min(enrich_sec, 16) + storage_sec)
            breakdown = [
                {"step": f"定向多语种检索（{query_count} 组精准查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
                {"step": f"候选信源清洗与入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
                {"step": "高优线索二轮深挖" + ("（快速模式已跳过）" if followup_sec == 0 else ""), "seconds": followup_sec},
                {"step": "中文化研判与多源综合", "seconds": enrich_sec},
                {"step": "Google Drive 云端同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
            ]
            suggestions = [
                "在上方填写补充焦点即可自动进入聚焦优先模式，屏蔽泛化默认词（预计 40–65 秒）",
                "如需补采 7 天前的里程碑事件，请在上方将回溯窗口切换为 30 天 / 90 天 / 近 1 年",
                "或直接使用「⚡ 快速定向刷新」跳过二轮深挖以显著缩短耗时",
            ]

        else:  # resolved_type == "bu"
            bu_cfg = (self.taxonomy.get("business_units") or {}).get(bu_code) or {}
            default_keywords = [str(k).strip() for k in (bu_cfg.get("keywords") or []) if str(k).strip()]
            has_bu_overrides = bool(cleaned_custom_kws or cleaned_extra_focus or (lookback_days and int(lookback_days) != 7))
            if cleaned_custom_kws or cleaned_extra_focus:
                queries_preview = self._build_scoped_subset_queries(
                    bu=bu_code,
                    custom_keywords=cleaned_custom_kws,
                    extra_focus=cleaned_extra_focus,
                    include_default_queries=include_default_queries,
                )
            else:
                for item in (bu_cfg.get("search_queries") or []):
                    q_s = item["q"] if isinstance(item, dict) else str(item)
                    q_l = item.get("lang", "en") if isinstance(item, dict) else "en"
                    queries_preview.append({"q": q_s, "lang": q_l})
            atomic_q_cnt = len(queries_preview) or min(2, len(default_keywords))
            wl_in_bu = [
                w
                for w in watchlist
                if str(w.get("status", "")).upper() != "ARCHIVED" and w.get("primary_bu") == bu_code
            ]
            wl_count = 0 if has_bu_overrides else len(wl_in_bu)
            query_count = 0 if skip_search else (atomic_q_cnt + wl_count)
            rss_count = 0 if (skip_rss or fast_mode or has_bu_overrides) else 4
            bu_lbl = bu_cfg.get("label") or bu_code
            scope_label = (
                f"业务板块：{bu_code}（{bu_lbl} · 自定义焦点 {atomic_q_cnt} 组检索）"
                if (cleaned_custom_kws or cleaned_extra_focus)
                else f"业务板块：{bu_code}（含 {wl_count} 个板块热点 + {atomic_q_cnt} 组多语种检索）"
            )
            if focus_only_mode:
                semantic_intent = (
                    f"聚焦优先模式：严格围绕 Orange {bu_lbl}（{bu_code}）下的补充焦点「{cleaned_extra_focus}」检索"
                    f"（已屏蔽板块默认泛化词 · 回溯 {lookback_lbl}）"
                )
            else:
                semantic_intent = (
                    f"全面追踪 Orange {bu_lbl}（{bu_code}）核心战略、监管政策、网络演进与商业动态（回溯 {lookback_lbl}）"
                    + (f"；叠加聚焦：{cleaned_extra_focus}" if cleaned_extra_focus else "")
                )

            search_sec = query_count * 10
            rss_sec = rss_count * 4
            expected_candidates = min(14, max(4, query_count * 3)) if not skip_search else 0
            proc_sec = expected_candidates * 4
            followup_sec = 0 if (fast_mode or skip_search) else 24
            enrich_sec = 26 if self.llm.has_gemini_key else 5
            total_sec = search_sec + rss_sec + proc_sec + followup_sec + enrich_sec + storage_sec
            fast_sec = max(
                35,
                search_sec + min(proc_sec, 32) + (18 if self.llm.has_gemini_key else 4) + storage_sec,
            )
            breakdown = [
                {"step": f"板块热点与多语种检索（{wl_count} 热点 + {atomic_q_cnt} 原子查询 · 回溯 {lookback_lbl}）", "seconds": search_sec},
                {"step": "板块行业 RSS / Google News 抓取" + ("（已跳过）" if rss_sec == 0 else ""), "seconds": rss_sec},
                {"step": f"候选正文提取与去重入库（预计 {expected_candidates} 条）", "seconds": proc_sec},
                {"step": "高优线索二轮深挖" + ("（已跳过）" if followup_sec == 0 else ""), "seconds": followup_sec},
                {"step": "中文研判与多源重合成", "seconds": enrich_sec},
                {"step": "Google Drive 云端同步" if is_gdrive else "本地归档写入", "seconds": storage_sec},
            ]
            suggestions = [
                f"在板块栏下拉选择 {bu_code} 下的具体子网/业务线（如具体国家或条线）进一步收敛范围",
                "在上方填入具体补充焦点即可进入聚焦优先模式，屏蔽泛化默认词",
                f"或选择下方「⚡ 快速定向刷新（约 {fast_sec} 秒）」跳过 RSS 与二轮深挖",
            ]

        limit_sec = 120
        return {
            "valid_scope": True,
            "scope_type": resolved_type,
            "scope_label": scope_label,
            "bu": bu_code,
            "sub_unit": su_code,
            "sub_unit_label": su_label,
            "watchlist_id": watchlist_id,
            "default_keywords": default_keywords,
            "applied_keywords": cleaned_custom_kws or default_keywords,
            "semantic_intent": semantic_intent,
            "extra_focus": cleaned_extra_focus,
            "lookback_days": effective_lookback_days,
            "include_default_queries": bool(include_default_queries),
            "focus_only_mode": focus_only_mode,
            "queries_preview": queries_preview,
            "query_count": query_count,
            "rss_count": rss_count,
            "watchlist_count": wl_count,
            "expected_candidates": expected_candidates,
            "estimated_seconds": int(total_sec),
            "fast_mode_estimated_seconds": int(fast_sec),
            "limit_seconds": limit_sec,
            "exceeds_limit": int(total_sec) > limit_sec,
            "breakdown": breakdown,
            "narrowing_suggestions": suggestions,
        }

    def run_scoped_refresh(
        self,
        *,
        scope_type: str = "",
        bu: str = "ALL",
        sub_unit: str | None = None,
        watchlist_id: str | None = None,
        keyword: str | None = None,
        custom_keywords: list[str] | None = None,
        extra_focus: str | None = None,
        lookback_days: int | None = None,
        include_default_queries: bool = False,
        dimensions: list[str] | None = None,
        source_name: str | None = None,
        source_channel: str | None = None,
        date_filter: str | None = None,
        only_multi_source: bool = False,
        only_pdf: bool = False,
        event_ids: list[str] | None = None,
        matched_count: int = 0,
        fast_mode: bool = False,
        skip_rss: bool = False,
        skip_search: bool = False,
        max_runtime_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Execute fast targeted refresh strictly limited to the user's selected scope & reviewed keywords/focus."""
        est = self.estimate_scoped_refresh(
            scope_type=scope_type,
            bu=bu,
            sub_unit=sub_unit,
            watchlist_id=watchlist_id,
            keyword=keyword,
            custom_keywords=custom_keywords,
            extra_focus=extra_focus,
            lookback_days=lookback_days,
            include_default_queries=include_default_queries,
            dimensions=dimensions,
            source_name=source_name,
            source_channel=source_channel,
            date_filter=date_filter,
            only_multi_source=only_multi_source,
            only_pdf=only_pdf,
            event_ids=event_ids,
            matched_count=matched_count,
            fast_mode=fast_mode,
            skip_rss=skip_rss,
            skip_search=skip_search,
        )
        if not est.get("valid_scope"):
            raise RuntimeError(est.get("reason") or "未选定有效刷新范围")

        resolved_type = est["scope_type"]
        batch_pol = self._load_daily_batch_policy()
        interactive_allow_grounding = bool(
            batch_pol.get(
                "interactive_allow_gemini_grounding",
                getattr(self.settings, "interactive_allow_gemini_grounding", True),
            )
        )
        has_user_overrides = bool(
            [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
            or str(extra_focus or "").strip()
            or (lookback_days is not None and int(lookback_days) != 7)
            or bool(include_default_queries)
        )

        # Single Business Unit scope without user keyword/focus/window overrides -> delegate to single-BU run_daily
        if resolved_type == "bu" and not has_user_overrides:
            res = self.run_daily(
                bu_filter=est["bu"],
                skip_rss=bool(skip_rss or fast_mode),
                skip_search=bool(skip_search),
                enable_followup=not fast_mode,
                max_candidates_per_bu=6 if fast_mode else 10,
                max_runtime_seconds=max_runtime_seconds,
                allow_gemini_grounding=interactive_allow_grounding,
            )
            res["scope_type"] = "bu"
            res["scope_label"] = est["scope_label"]
            res["sub_unit"] = est.get("sub_unit")
            res["sub_unit_label"] = est.get("sub_unit_label", "")
            res["applied_keywords"] = est.get("applied_keywords", [])
            res["extra_focus"] = est.get("extra_focus", "")
            res["lookback_days"] = est.get("lookback_days", 7)
            res["include_default_queries"] = bool(include_default_queries)
            res["focus_only_mode"] = False
            res["executed_queries"] = [q["q"] for q in (est.get("queries_preview") or [])]
            res["added_sources"] = []
            res["estimated_seconds"] = est["estimated_seconds"]
            return res

        # Watchlist, Sub-Unit, Filtered-Subset, or BU with custom keywords/extra focus/lookback -> targeted fast pipeline
        with _COLLECTOR_LOCK:
            with self.archive.storage.write_lock(
                owner=f"collector.scoped.{resolved_type}",
                ttl_seconds=600,
                wait_timeout_seconds=25.0,
            ):
                return self._run_scoped_locked(
                    resolved_type=resolved_type,
                    est=est,
                    sub_unit=est.get("sub_unit"),
                    watchlist_id=watchlist_id,
                    keyword=keyword,
                    custom_keywords=custom_keywords,
                    extra_focus=extra_focus,
                    lookback_days=lookback_days,
                    include_default_queries=include_default_queries,
                    dimensions=dimensions,
                    source_name=source_name,
                    event_ids=event_ids,
                    fast_mode=fast_mode,
                    skip_search=skip_search,
                    max_runtime_seconds=max_runtime_seconds,
                    allow_gemini_grounding=interactive_allow_grounding,
                )

    def _run_scoped_locked(
        self,
        *,
        resolved_type: str,
        est: dict[str, Any],
        sub_unit: str | None = None,
        watchlist_id: str | None = None,
        keyword: str | None = None,
        custom_keywords: list[str] | None = None,
        extra_focus: str | None = None,
        lookback_days: int | None = None,
        include_default_queries: bool = False,
        dimensions: list[str] | None = None,
        source_name: str | None = None,
        event_ids: list[str] | None = None,
        fast_mode: bool = False,
        skip_search: bool = False,
        max_runtime_seconds: float | None = None,
        allow_gemini_grounding: bool = True,
    ) -> dict[str, Any]:
        with _COLLECTOR_LOCK:
            run_started_mono = time.monotonic()
            budget_sec = float(max_runtime_seconds) if (max_runtime_seconds is not None and max_runtime_seconds > 0) else None
            budget_exhausted = False

            def _remaining_budget() -> float:
                if budget_sec is None:
                    return float("inf")
                return budget_sec - (time.monotonic() - run_started_mono)

            candidate_reserve = min(45.0, budget_sec * 0.25) if budget_sec is not None else 0.0
            tail_enrich_reserve = min(55.0, budget_sec * 0.30) if budget_sec is not None else 0.0

            now_dt = datetime.now(timezone.utc)
            ref_date = now_dt.date()
            state = self.archive.load_state()
            if hasattr(self.llm, "sync_serpapi_usage"):
                self.llm.sync_serpapi_usage(state.get("serpapi_usage"))
            window_hours = compute_lookback_hours(state, now=now_dt, max_hours=72)
            default_lookback_days = max(7, math.ceil(window_hours / 24.0))
            effective_lookback_days = (
                max(1, min(365, int(lookback_days))) if lookback_days else default_lookback_days
            )

            cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
            cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
            focus_only_mode = bool(cleaned_extra_focus and not include_default_queries and not cleaned_custom_kws)

            all_dims = load_dimensions(self.settings)
            watchlist = load_watchlist(self.settings)
            dedup_index = self.archive.load_url_dedup_index()
            seen_hashes: set[str] = set(dedup_index.keys())

            all_bus = list((self.taxonomy.get("business_units") or {}).keys())
            inserted_events: list[dict[str, Any]] = []
            merged_events: list[dict[str, Any]] = []
            added_sources: list[dict[str, Any]] = []
            bu_breakdown: dict[str, int] = {b: 0 for b in all_bus}
            errors: list[str] = []
            watchlist_hits: list[dict[str, Any]] = []
            expired_ids: list[str] = []
            executed_queries: list[str] = []

            def _record_added_source(action: str, ev: dict[str, Any], sr: SearchResult) -> None:
                u_hash = url_hash(sr.url)
                matched_src: dict[str, Any] | None = None
                for s in (ev.get("sources") or []):
                    if s.get("url_hash") == u_hash or (s.get("original_url") and s.get("original_url") == sr.url):
                        matched_src = s
                        break
                src_id = (
                    (matched_src or {}).get("source_id")
                    or self.archive.make_source_id(u_hash)
                )
                src_name = (
                    (matched_src or {}).get("source_name")
                    or sr.source_name
                    or ev.get("source_name")
                    or "Web Source"
                )
                src_channel = (
                    (matched_src or {}).get("source_channel")
                    or ev.get("source_channel")
                    or infer_source_channel(sr.url, src_name)
                )
                pub_date_str = str(ev.get("published_date") or "")
                try:
                    pub_d = parse_iso_date(pub_date_str or sr.published_at)
                    in_active = (ref_date - pub_d).days <= self.settings.active_window_days
                except Exception:
                    in_active = True
                added_sources.append(
                    {
                        "action": action,
                        "event_id": ev.get("event_id", ""),
                        "event_title": ev.get("title") or sr.title,
                        "primary_bu": ev.get("primary_bu", "GROUP"),
                        "source_id": src_id,
                        "source_name": src_name,
                        "source_channel": src_channel,
                        "original_url": sr.url,
                        "published_date": pub_date_str,
                        "published_at": sr.published_at or ev.get("published_at") or "",
                        "in_active_30d": in_active,
                    }
                )

            if resolved_type == "watchlist":
                wl = next((w for w in watchlist if w.get("id") == watchlist_id), None)
                if not wl:
                    raise RuntimeError(f"Watchlist item '{watchlist_id}' not found")
                wid = wl["id"]
                eff_kws = cleaned_custom_kws or (wl.get("keywords") or [wl.get("title", "")])
                primary_query = " ".join(eff_kws[:2]) if len(eff_kws) >= 2 else eff_kws[0]
                if "orange" not in primary_query.lower():
                    primary_query = f"Orange {primary_query}"
                wl_lang = "fr" if wl.get("primary_bu") == "FRANCE" else ("es" if "españa" in wl.get("title", "").lower() else "en")

                wl_queries: list[dict[str, str]] = []
                if cleaned_extra_focus:
                    wl_queries.extend(
                        self._build_extra_focus_queries(
                            cleaned_extra_focus,
                            anchor=str(wl.get("title") or "Orange"),
                            lang=wl_lang,
                            expand_with_llm=True,
                        )
                    )
                if not focus_only_mode:
                    wl_queries.append({"q": primary_query, "lang": wl_lang})

                hits_by_wl: dict[str, list[str]] = {}
                if not skip_search:
                    for q_obj in wl_queries:
                        executed_queries.append(q_obj["q"])
                        try:
                            results = self._call_web_search(
                                q_obj["q"],
                                max_results=6 if len(wl_queries) <= 2 else 5,
                                days=effective_lookback_days,
                                language=q_obj.get("lang", wl_lang),
                                ensemble=True,
                                include_raw_content=True,
                                allow_gemini_grounding=allow_gemini_grounding,
                            )
                            for sr in results:
                                try:
                                    res = self._process_candidate(
                                        title=sr.title,
                                        url=sr.url,
                                        snippet=sr.snippet,
                                        source_name=sr.source_name,
                                        published_at=sr.published_at,
                                        hint_bu=wl.get("primary_bu", "GROUP"),
                                        dimensions=all_dims,
                                        dedup_seen_hashes=seen_hashes,
                                        raw_content_hint=sr.raw_content,
                                        watchlist_item=wl,
                                    )
                                    if not res:
                                        continue
                                    ev = res["event"]
                                    if res["action"] == "inserted":
                                        inserted_events.append(ev)
                                        bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                                        hits_by_wl.setdefault(wid, []).append(ev["event_id"])
                                        _record_added_source("inserted", ev, sr)
                                    elif res["action"] == "merged":
                                        merged_events.append(ev)
                                        hits_by_wl.setdefault(wid, []).append(ev["event_id"])
                                        _record_added_source("merged", ev, sr)
                                except Exception as exc:
                                    errors.append(f"Watchlist {wid} candidate error ({sr.url}): {exc}")
                        except Exception as exc:
                            errors.append(f"Watchlist {wid} search failed ({q_obj['q']}): {exc}")

                updated_wl, watchlist_hits, expired_ids = update_watchlist_after_check(
                    watchlist,
                    hits_by_wl,
                    checked_ids={wid},
                    reference_date=ref_date,
                    expire_days=self.settings.watchlist_expire_days,
                )
                save_watchlist(self.settings, updated_wl)

            else:  # sub_unit | filtered_subset | bu with user overrides
                queries_plan = self._build_scoped_subset_queries(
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
                hint_bu = est["bu"] if est["bu"] in VALID_BUS else "GROUP"
                _, su_cfg_live = self._resolve_sub_unit(est["bu"], sub_unit)
                scope_auth_domains = self._resolve_authority_domains(hint_bu, su_cfg_live)
                vendor_domains = self._resolve_vendor_domains()
                candidates: list[SearchResult] = []
                per_query_max = 6 if len(queries_plan) <= 2 else 4
                if not skip_search:
                    # Lane A: Authority Whitelist (Official Newsrooms + Regulators + Tier-1 Telecom/Finance Trade)
                    if queries_plan and not source_name and scope_auth_domains:
                        q0 = queries_plan[0]
                        executed_queries.append(f"[权威白名单] {q0['q']}")
                        try:
                            candidates.extend(
                                self._call_web_search(
                                    q0["q"],
                                    max_results=max(4, per_query_max),
                                    days=effective_lookback_days,
                                    language=q0.get("lang", "en"),
                                    ensemble=False,
                                    include_raw_content=True,
                                    include_domains=scope_auth_domains,
                                    allow_gemini_grounding=allow_gemini_grounding,
                                )
                            )
                        except Exception as exc:
                            errors.append(f"Authority lane failed ({q0['q']}): {exc}")

                    # Lane B: Vendor / Partner Joint Releases (when not fast_mode and topic touches tech/partners)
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
                                    self._call_web_search(
                                        q0["q"],
                                        max_results=3,
                                        days=max(14, effective_lookback_days),
                                        language="en",
                                        ensemble=False,
                                        include_raw_content=True,
                                        include_domains=vendor_domains,
                                        allow_gemini_grounding=allow_gemini_grounding,
                                    )
                                )
                            except Exception as exc:
                                errors.append(f"Vendor lane failed ({q0['q']}): {exc}")

                    # Lane C: Open-Web Multilingual Ensemble (Tavily + Brave + surgical 1/run SerpApi on #1 focus query)
                    for q_idx, q_item in enumerate(queries_plan):
                        executed_queries.append(q_item["q"])
                        try:
                            sr_list = self._call_web_search(
                                q_item["q"],
                                max_results=per_query_max,
                                days=effective_lookback_days,
                                language=q_item.get("lang", "en"),
                                ensemble=True,
                                include_raw_content=True,
                                use_serpapi=(q_idx == 0),
                                allow_gemini_grounding=allow_gemini_grounding,
                            )
                            candidates.extend(sr_list)
                        except Exception as exc:
                            errors.append(f"Subset query failed ({q_item['q']}): {exc}")

                # Filter, dedup & pre-fetch rerank candidates (Authority > Focus Relevance > Freshness > Depth)
                unique_cands: list[SearchResult] = []
                local_hashes: set[str] = set()
                for sr in candidates:
                    if not sr.url or _is_low_value_page(sr.url, sr.title):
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
                unique_cands = self._rerank_candidates(
                    unique_cands,
                    focus_terms=focus_terms,
                    authority_domains=scope_auth_domains,
                )

                max_proc = 6 if fast_mode else 10
                for sr in unique_cands[:max_proc]:
                    if _remaining_budget() <= candidate_reserve:
                        budget_exhausted = True
                        logger.info(
                            "Runtime budget guardrail reached during scoped candidate loop (%.1fs remaining); finalizing cleanly.",
                            _remaining_budget(),
                        )
                        break
                    try:
                        res = self._process_candidate(
                            title=sr.title,
                            url=sr.url,
                            snippet=sr.snippet,
                            source_name=sr.source_name,
                            published_at=sr.published_at,
                            hint_bu=hint_bu,
                            dimensions=all_dims,
                            dedup_seen_hashes=seen_hashes,
                            raw_content_hint=sr.raw_content,
                            watchlist_item=None,
                        )
                        if not res:
                            continue
                        ev = res["event"]
                        if res["action"] == "inserted":
                            inserted_events.append(ev)
                            bu_breakdown[ev["primary_bu"]] = bu_breakdown.get(ev["primary_bu"], 0) + 1
                            _record_added_source("inserted", ev, sr)
                        elif res["action"] == "merged":
                            merged_events.append(ev)
                            _record_added_source("merged", ev, sr)
                    except Exception as exc:
                        errors.append(f"Subset candidate error ({sr.url}): {exc}")

            # Only run post-enrichment when this scoped refresh actually added/merged events (huge speedup!)
            if inserted_events or merged_events:
                enrich_months = 1
                for ev in inserted_events + merged_events:
                    try:
                        pd = parse_iso_date(ev.get("published_date") or ev.get("published_at"))
                        month_diff = (ref_date.year - pd.year) * 12 + (ref_date.month - pd.month) + 1
                        if month_diff > enrich_months:
                            enrich_months = min(12, month_diff)
                    except Exception:
                        pass
                if _remaining_budget() > tail_enrich_reserve:
                    self.localize_archive_to_chinese(months=enrich_months, batch_size=8)
                else:
                    budget_exhausted = True
                if self.llm.has_gemini_key and not fast_mode:
                    if _remaining_budget() > tail_enrich_reserve:
                        self.audit_and_enrich_archive(months=enrich_months, batch_size=6)
                    else:
                        budget_exhausted = True
                    if _remaining_budget() > tail_enrich_reserve:
                        touched_ids = {
                            str(e.get("event_id"))
                            for e in (inserted_events + merged_events)
                            if e.get("event_id")
                        }
                        self.cross_link_and_resynthesize(
                            months=enrich_months,
                            max_resynthesize_per_run=2,
                            target_event_ids=touched_ids,
                        )
                    else:
                        budget_exhausted = True
                active_payload = self.archive.rebuild_active_feed(reference_date=ref_date)

                # Refresh finalized Chinese titles & active-30d visibility on added_sources
                active_by_id = {
                    e.get("event_id"): e
                    for e in (active_payload.get("events") or [])
                    if e.get("event_id")
                }
                month_cache: dict[str, dict[str, dict[str, Any]]] = {}
                for item in added_sources:
                    eid = item.get("event_id") or ""
                    latest_ev = active_by_id.get(eid)
                    if latest_ev is not None:
                        item["event_title"] = latest_ev.get("title") or item["event_title"]
                        item["in_active_30d"] = True
                    else:
                        item["in_active_30d"] = False
                        ym = str(item.get("published_date") or "")[:7]
                        if len(ym) == 7:
                            if ym not in month_cache:
                                month_cache[ym] = {
                                    str(e["event_id"]): e
                                    for e in self.archive.read_month_events(ym)
                                    if e.get("event_id")
                                }
                            hist_ev = month_cache[ym].get(eid)
                            if hist_ev:
                                item["event_title"] = hist_ev.get("title") or item["event_title"]
            else:
                active_payload, _ = self.archive.load_active_feed(include_embeddings=False)

            elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
            serpapi_usage = (
                self.llm.get_serpapi_usage()
                if hasattr(self.llm, "get_serpapi_usage")
                else state.get("serpapi_usage")
            )
            scoped_touched_ids = list(
                dict.fromkeys(
                    str(ev["event_id"])
                    for ev in (inserted_events + merged_events)
                    if ev.get("event_id")
                )
            )
            scoped_pregen: dict[str, Any] = {
                "section": "all",
                "attempted": 0,
                "generated": 0,
                "cache_hits": 0,
                "failed": 0,
                "skipped_budget": 0,
                "bundle_ready_count": 0,
                "elapsed_seconds": 0.0,
            }
            if scoped_touched_ids and (_remaining_budget() > 12.0 or not getattr(self.llm, "has_gemini_key", False)):
                try:
                    from .event_analysis import pregenerate_event_analyses

                    scoped_budget = (
                        60.0
                        if budget_sec is None
                        else min(60.0, max(10.0, _remaining_budget() - 5.0))
                    )
                    scoped_pregen = pregenerate_event_analyses(
                        self.archive,
                        self.llm,
                        self.settings,
                        scoped_touched_ids,
                        section="all",
                        max_events=len(scoped_touched_ids),
                        max_workers=2,
                        budget_seconds=scoped_budget,
                        rebuild_bundle=True,
                    )
                except Exception as exc:
                    logger.warning("Scoped refresh analysis pre-generation failed: %s", exc)
                    errors.append(f"analysis_pregen:{exc}")

            elapsed_seconds = round(time.monotonic() - run_started_mono, 2)
            new_state = dict(state)
            new_state.update(
                {
                    "last_run_at": utc_now_iso(),
                    "last_mode": f"scoped:{resolved_type}",
                    "last_bu_filter": est["bu"],
                    "last_sub_unit": est.get("sub_unit"),
                    "last_scope_label": est["scope_label"],
                    "last_extra_focus": cleaned_extra_focus,
                    "last_lookback_days": effective_lookback_days,
                    "last_include_default_queries": bool(include_default_queries),
                    "last_executed_queries": executed_queries,
                    "last_added_sources": added_sources[:30],
                    "last_refreshed_event_ids": (
                        scoped_touched_ids[:50]
                        if scoped_touched_ids
                        else (state.get("last_refreshed_event_ids") or [])
                    ),
                    "last_analysis_pregen": (
                        scoped_pregen if scoped_touched_ids else state.get("last_analysis_pregen")
                    ),
                    "last_search_provider": getattr(self.llm, "search_provider_name", "unknown"),
                    "last_window_hours": window_hours,
                    "last_new_events_count": len(inserted_events),
                    "last_merged_events_count": len(merged_events),
                    "last_bu_breakdown": bu_breakdown,
                    "last_watchlist_hits": watchlist_hits,
                    "total_active_30d": active_payload.get("total", len(active_payload.get("events") or [])),
                    "last_elapsed_seconds": elapsed_seconds,
                    "last_budget_exhausted": budget_exhausted,
                    "serpapi_usage": serpapi_usage,
                    "last_errors": errors[:20],
                }
            )
            self.archive.save_state(new_state)

            return {
                "status": "ok",
                "scope_type": resolved_type,
                "scope_label": est["scope_label"],
                "sub_unit": est.get("sub_unit"),
                "sub_unit_label": est.get("sub_unit_label", ""),
                "applied_keywords": est.get("applied_keywords", []),
                "extra_focus": cleaned_extra_focus,
                "lookback_days": effective_lookback_days,
                "include_default_queries": bool(include_default_queries),
                "focus_only_mode": focus_only_mode,
                "executed_queries": executed_queries,
                "added_sources": added_sources,
                "analysis_pregen": scoped_pregen,
                "estimated_seconds": est["estimated_seconds"],
                "elapsed_seconds": elapsed_seconds,
                "budget_exhausted": budget_exhausted,
                "serpapi_usage": serpapi_usage,
                "search_provider": new_state["last_search_provider"],
                "window_hours": window_hours,
                "new_events_count": len(inserted_events),
                "merged_events_count": len(merged_events),
                "followup_hits_count": 0,
                "bu_breakdown": bu_breakdown,
                "watchlist_hits": watchlist_hits,
                "expired_watchlist_ids": expired_ids,
                "total_active_30d": new_state["total_active_30d"],
                "errors": errors,
                "state": new_state,
            }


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
