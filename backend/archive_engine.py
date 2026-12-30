"""Dual-track file archive engine with 2-level deduplication, M:N Source Registry, and pluggable Local/Google Drive storage."""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import yaml

from backend.config_utils import (
    Settings,
    load_dimensions,
    load_settings,
    load_taxonomy,
    load_watchlist,
    normalize_event_terminology,
    normalize_url,
    parse_iso_date,
    save_watchlist,
    short_hash,
    slugify,
    today_utc,
    url_hash,
    utc_now_iso,
)
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.storage_backend import StorageBackend, get_shared_storage_backend

logger = logging.getLogger(__name__)

_GENERIC_ENTITY_NAMES = {"orange", "orange group", "orange sa"}


def _extract_valid_date_str(value: Any) -> str | None:
    """Parse an explicit YYYY-MM-DD date string without silently falling back to today."""
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()[:10]
    raw = str(value).strip()
    if not raw:
        return None
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", raw)
    if not m:
        return None
    try:
        parsed = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return parsed.isoformat()
    except ValueError:
        return None


def compute_event_source_date_span(
    event: dict[str, Any],
    *,
    merge_date: date | str | None = None,
) -> tuple[str, str]:
    """Compute (earliest_source_date, latest_source_date) across an event and its merged sources.

    If a source was merged during a daily refresh (via `merged_on_date` or `last_daily_source_merge_date`
    or `merge_date`), `latest_source_date` reflects at least that merge day so UI always highlights today's merge.
    """
    base_pub = _extract_valid_date_str(event.get("published_date") or event.get("published_at")) or today_utc().isoformat()
    dates: list[str] = [base_pub]
    for src in event.get("sources") or []:
        if not isinstance(src, dict):
            continue
        if str(src.get("role") or "").upper() == "CROSS_REFERENCE":
            continue
        sd = _extract_valid_date_str(src.get("published_date") or src.get("published_at"))
        if sd:
            dates.append(sd)
        md = _extract_valid_date_str(src.get("merged_on_date"))
        if md:
            dates.append(md)

    earliest = min(dates) if dates else base_pub
    latest = max(dates) if dates else base_pub

    for extra_latest in (
        _extract_valid_date_str(event.get("last_daily_source_merge_date")),
        _extract_valid_date_str(merge_date),
    ):
        if extra_latest and extra_latest > latest:
            latest = extra_latest

    if earliest > latest:
        earliest = latest
    return earliest, latest


def _tokenize_for_overlap(text: str) -> set[str]:
    """Extract normalized alphanumeric words and CJK bigrams for fast content duplication detection."""
    cleaned = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not cleaned:
        return set()
    latin_tokens = {w for w in re.findall(r"[a-z0-9]{3,}", cleaned) if w not in {"orange", "the", "and", "for", "with", "that", "this", "from"}}
    cjk_chars = "".join(re.findall(r"[\u4e00-\u9fff]", cleaned))
    cjk_bigrams = {cjk_chars[i : i + 2] for i in range(max(0, len(cjk_chars) - 1))}
    return latin_tokens | cjk_bigrams


def compute_content_overlap_score(incoming: dict[str, Any], existing: dict[str, Any]) -> float:
    """Measure content duplication between an incoming source/event and an existing card (0.0 - 1.0)."""
    inc_title = f"{incoming.get('title') or ''} {incoming.get('title_original') or ''}".strip()
    inc_body = f"{inc_title} {incoming.get('summary') or ''} {incoming.get('evidence_quote') or ''}".strip()
    inc_tokens = _tokenize_for_overlap(inc_body)

    ex_title = f"{existing.get('title') or ''} {existing.get('title_original') or ''}".strip()
    ex_body = f"{ex_title} {existing.get('summary') or ''} {existing.get('evidence_quote') or ''}".strip()

    best_score = 0.0
    if inc_title and ex_title:
        title_ratio = SequenceMatcher(None, inc_title.lower()[:240], ex_title.lower()[:240]).ratio()
        best_score = max(best_score, title_ratio)

    candidate_texts = [ex_body]
    for src in existing.get("sources") or []:
        if not isinstance(src, dict):
            continue
        q = str(src.get("evidence_quote") or "").strip()
        if q:
            candidate_texts.append(f"{ex_title} {q}")

    for cand_text in candidate_texts:
        cand_tokens = _tokenize_for_overlap(cand_text)
        if inc_tokens and cand_tokens:
            inter = len(inc_tokens & cand_tokens)
            union = len(inc_tokens | cand_tokens)
            if union > 0:
                best_score = max(best_score, inter / union)
            min_sz = min(len(inc_tokens), len(cand_tokens))
            if min_sz >= 6:
                # Containment ratio catches verbatim syndication inside shorter/longer articles
                containment = inter / min_sz
                best_score = max(best_score, containment * 0.92)
    return round(min(1.0, max(0.0, best_score)), 4)


def _extract_non_generic_entities(ev: dict[str, Any]) -> set[str]:
    """Extract normalized non-generic named entities for soft-band same-event verification."""
    ents = ev.get("entities") or {}
    out: set[str] = set()
    for key in ("executives", "vendors_partners", "regulators", "competitors"):
        for val in (ents.get(key) or []):
            cleaned = re.sub(r"\s+", " ", str(val or "").strip()).lower()
            if cleaned and len(cleaned) >= 2 and cleaned not in _GENERIC_ENTITY_NAMES:
                out.add(cleaned)
    return out


def is_same_event_match(
    sim: float,
    ev_a: dict[str, Any],
    ev_b: dict[str, Any],
    *,
    hard_threshold: float = 0.84,
    soft_threshold: float | None = None,
    max_day_gap: int = 10,
    hard_max_day_gap: int = 21,
) -> bool:
    """Two-tier same-event matcher: hard cosine threshold (<=21d gap) OR soft threshold with compatible BU, <=10d gap, and shared entity."""
    try:
        da = parse_iso_date(ev_a.get("published_date") or ev_a.get("published_at"))
        db = parse_iso_date(ev_b.get("published_date") or ev_b.get("published_at"))
        day_gap = abs((da - db).days)
    except Exception:
        day_gap = 0

    if sim >= hard_threshold:
        return day_gap <= hard_max_day_gap
    eff_soft = soft_threshold if soft_threshold is not None else max(0.78, round(hard_threshold - 0.025, 4))
    if sim < eff_soft or day_gap > max_day_gap:
        return False
    bu_a = str(ev_a.get("primary_bu") or "GROUP").upper()
    bu_b = str(ev_b.get("primary_bu") or "GROUP").upper()
    rel_a = {str(x).upper() for x in (ev_a.get("related_bus") or [])}
    rel_b = {str(x).upper() for x in (ev_b.get("related_bus") or [])}
    if not (bu_a == bu_b or bu_a in rel_b or bu_b in rel_a):
        return False
    return bool(_extract_non_generic_entities(ev_a) & _extract_non_generic_entities(ev_b))


def _clean_snapshot_markdown(raw_text: str) -> str:
    """Clean raw webpage / document text into readable Markdown."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _l2_normalize_vec(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    return (arr / norm).astype(np.float32) if norm > 1e-12 else arr


def _cosine_similarities(query_vec: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    if matrix.size == 0 or matrix.shape[0] == 0:
        return np.zeros((0,), dtype=np.float32)
    q = _l2_normalize_vec(query_vec)
    if matrix.shape[1] != q.shape[0]:
        logger.warning(
            "Embedding dimension mismatch (%d vs %d); skipping similarity comparison",
            matrix.shape[1],
            q.shape[0],
        )
        return np.zeros((matrix.shape[0],), dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    normed = matrix / norms
    return (normed @ q).astype(np.float32)


def _recent_year_months(ref_date: date, num_months: int = 2) -> list[str]:
    """Return list of YYYY-MM strings for the most recent `num_months` calendar months."""
    months: list[str] = []
    y, m = ref_date.year, ref_date.month
    for _ in range(max(1, num_months)):
        months.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return months


class ArchiveEngine:
    """Zero-database dual-track storage: JSONL + Parquet + YAML-Frontmatter Markdown + Snapshots (Local or Google Drive)."""

    def __init__(
        self,
        settings: Settings | None = None,
        storage: StorageBackend | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.storage = storage or get_shared_storage_backend(self.settings)
        self.taxonomy = load_taxonomy(self.settings)
        self.taxonomy_registry = TaxonomyRegistry(
            self.taxonomy,
            load_dimensions(self.settings, storage=self.storage),
        )
        self.terminology_map: dict[str, str] = self.taxonomy.get("terminology_map") or {}

        # Only create local directories when using local storage backend (zero local files in gdrive mode!)
        if self.storage.backend_name == "local":
            for d in (
                self.settings.archive_dir,
                self.settings.feed_dir,
                self.settings.snapshots_dir,
                self.settings.analytics_dir,
                self.settings.reports_dir,
            ):
                d.mkdir(parents=True, exist_ok=True)

    # -----------------------------------------------------------------------
    # Logical relative path helpers (relative to data/) + Local Path compat
    # -----------------------------------------------------------------------

    @staticmethod
    def events_jsonl_rel(year_month: str) -> str:
        year = year_month.split("-")[0]
        return f"archive/{year}/{year_month}/events.jsonl"

    @staticmethod
    def embeddings_parquet_rel(year_month: str) -> str:
        year = year_month.split("-")[0]
        return f"archive/{year}/{year_month}/embeddings.parquet"

    def month_dir(self, year_month: str) -> Path:
        year = year_month.split("-")[0]
        return self.settings.archive_dir / year / year_month

    def events_jsonl_path(self, year_month: str) -> Path:
        return self.month_dir(year_month) / "events.jsonl"

    def embeddings_parquet_path(self, year_month: str) -> Path:
        return self.month_dir(year_month) / "embeddings.parquet"

    def url_dedup_index_path(self) -> Path:
        return self.settings.feed_dir / "url_dedup_index.json"

    def sources_registry_path(self) -> Path:
        return self.settings.feed_dir / "sources_registry.json"

    def active_feed_path(self) -> Path:
        return self.settings.feed_dir / "active_30d.json"

    def active_embeddings_path(self) -> Path:
        return self.settings.feed_dir / "embeddings_30d.npy"

    @staticmethod
    def make_source_id(u_hash: str) -> str:
        return f"src_{u_hash[:12]}"

    # -----------------------------------------------------------------------
    # Storage-Routed Helpers (State, Events, Snapshots, Dedup Index)
    # -----------------------------------------------------------------------

    def read_month_events(self, year_month: str) -> list[dict[str, Any]]:
        return self.storage.read_jsonl(self.events_jsonl_rel(year_month))

    def write_month_events(self, year_month: str, records: list[dict[str, Any]]) -> str:
        return self.storage.write_jsonl(self.events_jsonl_rel(year_month), records)

    def read_snapshot_text(self, snapshot_rel: str) -> str:
        if not snapshot_rel:
            return ""
        return self.storage.read_text(snapshot_rel) or ""

    def delete_stored_file(self, rel_path: str) -> bool:
        if not rel_path:
            return False
        return self.storage.delete(rel_path)

    def load_state(self) -> dict[str, Any]:
        return self.storage.read_json(
            "feed/state.json",
            default={
                "last_run_at": None,
                "last_mode": None,
                "last_window_hours": 0,
                "last_new_events_count": 0,
                "last_merged_events_count": 0,
                "last_bu_breakdown": {},
                "last_watchlist_hits": [],
                "last_expired_watchlist_ids": [],
                "total_active_30d": 0,
            },
        )

    def save_state(self, state: dict[str, Any]) -> None:
        self.storage.write_json("feed/state.json", state)

    def load_url_dedup_index(self) -> dict[str, dict[str, Any]]:
        data = self.storage.read_json("feed/url_dedup_index.json", default={})
        return data if isinstance(data, dict) else {}

    def save_url_dedup_index(self, index: dict[str, dict[str, Any]]) -> None:
        self.storage.write_json("feed/url_dedup_index.json", index)

    # -----------------------------------------------------------------------
    # Snapshot & Markdown Card Writers
    # -----------------------------------------------------------------------

    def write_snapshot(
        self,
        raw_text: str,
        *,
        source_name: str,
        original_url: str,
        published_date: str,
        title: str = "",
    ) -> str:
        """Clean webpage/raw text and save to snapshots/YYYY-MM/<hash>_<source>.md."""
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
        return self.storage.write_text(rel_path, header + cleaned_body + "\n")

    def render_event_markdown(self, event: dict[str, Any]) -> str:
        """Render an event dict as a Markdown card with complete YAML Frontmatter."""
        frontmatter = {
            "event_id": event["event_id"],
            "title": event["title"],
            "title_original": event.get("title_original", event["title"]),
            "published_at": event["published_at"],
            "published_date": event["published_date"],
            "collected_at": event["collected_at"],
            "primary_bu": event["primary_bu"],
            "related_bus": event.get("related_bus", [event["primary_bu"]]),
            "dimensions": event.get("dimensions", []),
            "importance": int(event.get("importance", 3)),
            "info_density_score": int(event.get("info_density_score", 60)),
            "source_channel": event.get("source_channel", "MAINSTREAM_MEDIA"),
            "source_name": event.get("source_name", ""),
            "original_url": event.get("original_url", ""),
            "url_hash": event.get("url_hash", ""),
            "language": event.get("language", "en"),
            "snapshot_path": event.get("snapshot_path", ""),
            "watchlist_id": event.get("watchlist_id"),
            "watchlist_ids": event.get("watchlist_ids", []),
            "verification_status": event.get("verification_status", "VERIFIED"),
            "entities": event.get("entities", {}),
            "sources_count": len(event.get("sources", [])),
        }
        yaml_block = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).strip()

        summary_points = event.get("summary_points") or []
        points_md = "\n".join(f"- {pt}" for pt in summary_points) if summary_points else f"- {event.get('summary', '')}"

        quote = (event.get("evidence_quote") or "").strip()
        quote_zh = (event.get("evidence_quote_zh") or "").strip()
        if quote_zh and quote and quote_zh != quote:
            quote_md = f"> **中文译文**：{quote_zh}\n>\n> **原文引句**：{quote}"
        elif quote_zh:
            quote_md = f"> {quote_zh}"
        elif quote:
            quote_md = f"> {quote}"
        else:
            quote_md = "> *(No direct quote captured)*"

        sources = event.get("sources") or []
        sources_lines = [
            "| 信源名称 | 渠道 | 发布时间 | 原始链接 | 快照路径 |",
            "|---|---|---|---|---|",
        ]
        for src in sources:
            s_name = str(src.get("source_name", "")).replace("|", "/")
            s_chan = str(src.get("source_channel", "")).replace("|", "/")
            s_pub = str(src.get("published_at", "")).replace("|", "/")
            s_url = str(src.get("original_url", ""))
            s_snap = str(src.get("snapshot_path", ""))
            url_cell = f"[原文]({s_url})" if s_url.startswith(("http://", "https://")) else s_url
            sources_lines.append(f"| {s_name} | {s_chan} | {s_pub} | {url_cell} | `{s_snap}` |")

        sig = (event.get("strategic_significance") or "").strip()
        impact = (event.get("future_impact") or "").strip()
        cross = (event.get("cross_source_synthesis") or "").strip()
        analysis_section = ""
        if sig or impact or cross:
            analysis_section = (
                f"## 核心战略意义\n\n{sig or '暂无'}\n\n"
                f"## 未来影响与研判\n\n{impact or '暂无'}\n\n"
            )
            if cross:
                analysis_section += f"## 多源交叉综合视角\n\n{cross}\n\n"

        return (
            f"---\n{yaml_block}\n---\n\n"
            f"# {event['title']}\n\n"
            f"## 核心要点\n\n{points_md}\n\n"
            f"{analysis_section}"
            f"## 原文引句 (Evidence Quote)\n\n{quote_md}\n\n"
            f"## 溯源信源清单 ({len(sources)})\n\n" + "\n".join(sources_lines) + "\n"
        )

    def write_event_markdown(self, event: dict[str, Any]) -> str:
        """Write YAML-Frontmatter Markdown card to archive/YYYY/YYYY-MM/<BU>/<YYYY-MM-DD>_<slug>.md."""
        ym = event["archive_month"]
        year = ym.split("-")[0]
        bu = self.taxonomy_registry.normalize_bu(event.get("primary_bu"))
        if event.get("markdown_path"):
            rel_path = event["markdown_path"]
        else:
            pub_date = event["published_date"]
            slug = slugify(event.get("title_original") or event["title"], max_length=52)
            id_suffix = event["event_id"].split("_")[-1][:6]
            rel_path = f"archive/{year}/{ym}/{bu}/{pub_date}_{slug}-{id_suffix}.md"
        return self.storage.write_text(rel_path, self.render_event_markdown(event))

    # -----------------------------------------------------------------------
    # Parquet Embeddings Storage
    # -----------------------------------------------------------------------

    def _parquet_schema(self) -> pa.Schema:
        return pa.schema(
            [
                ("event_id", pa.string()),
                ("archive_month", pa.string()),
                ("published_date", pa.string()),
                ("primary_bu", pa.string()),
                ("embedding", pa.list_(pa.float32())),
            ]
        )

    def read_month_embeddings(self, year_month: str) -> dict[str, np.ndarray]:
        table = self.storage.read_parquet(self.embeddings_parquet_rel(year_month))
        if table is None:
            return {}
        ids = table["event_id"].to_pylist()
        vecs = table["embedding"].to_pylist()
        return {eid: np.asarray(vec, dtype=np.float32) for eid, vec in zip(ids, vecs)}

    def append_month_embedding(self, event: dict[str, Any], embedding: np.ndarray) -> None:
        ym = event["archive_month"]
        rel = self.embeddings_parquet_rel(ym)
        vec = _l2_normalize_vec(embedding).tolist()

        new_row = pa.table(
            {
                "event_id": [event["event_id"]],
                "archive_month": [ym],
                "published_date": [event["published_date"]],
                "primary_bu": [event["primary_bu"]],
                "embedding": [vec],
            },
            schema=self._parquet_schema(),
        )
        existing = self.storage.read_parquet(rel)
        if existing is not None:
            existing_ids = existing["event_id"].to_pylist()
            if event["event_id"] in existing_ids:
                mask = pa.array([eid != event["event_id"] for eid in existing_ids])
                existing = existing.filter(mask)
            combined = pa.concat_tables([existing, new_row])
        else:
            combined = new_row

        self.storage.write_parquet(rel, combined)

    def prune_month_embeddings(self, year_month: str, pruned_ids: set[str]) -> None:
        if not pruned_ids:
            return
        rel = self.embeddings_parquet_rel(year_month)
        tbl = self.storage.read_parquet(rel)
        if tbl is None:
            return
        eids = tbl["event_id"].to_pylist()
        mask = pa.array([eid not in pruned_ids for eid in eids])
        self.storage.write_parquet(rel, tbl.filter(mask))

    # -----------------------------------------------------------------------
    # Two-Level Deduplication & Dual-Track Ingest
    # -----------------------------------------------------------------------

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
        u_hash = event.get("url_hash") or (url_hash(orig_url) if orig_url else short_hash(f"{event.get('title')}:{pub_date_str}", 32))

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
        event_id = event.get("event_id") or f"evt_{pub_date.strftime('%Y%m%d')}_{short_hash(f'{u_hash}:{title_for_id}', 8)}"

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
            s_pub_d = _extract_valid_date_str(s_copy.get("published_date") or s_copy.get("published_at") or incoming.get("published_date"))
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
                        incoming_channel = str(event.get("source_channel") or self.taxonomy_registry.default_channel_code).upper()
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
                            is_highly_redundant = (
                                matched_sim >= float(high_dup_similarity_threshold)
                                or overlap_score >= float(high_dup_text_overlap_threshold)
                            )
                            if is_highly_redundant and not self.taxonomy_registry.channel_allows_high_dup_merge(incoming_channel):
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
            return {
                "action": "skipped_corroborating_only",
                "event_id": "",
                "event": event,
            }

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

        return {
            "action": "inserted",
            "event_id": event["event_id"],
            "event": event,
        }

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
        eff_hard = float(hard_threshold) if hard_threshold is not None else float(self.settings.dedup_similarity_threshold)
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
            for src in (master_ev.get("sources") or []):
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

                for src in (s_ev.get("sources") or []):
                    # Skip CROSS_REFERENCE copies pointing to master/peers during absorption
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
                    and (s.get("cited_from_event_id") in absorbed_ids_in_group or s.get("cited_from_event_id") == master_id)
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
                        url_hash(src.get("original_url", "")) if src.get("original_url") else short_hash(f"{ev['event_id']}:{s_idx}", 32)
                    )
                    s_id = src.get("source_id") or self.make_source_id(s_hash)
                    if s_id not in registry:
                        orig_url = src.get("original_url", "")
                        ct = src.get("content_type") or (
                            "pdf"
                            if orig_url.lower().endswith(".pdf")
                            else ("private" if self.taxonomy_registry.is_private_channel(src.get("source_channel")) else "html")
                        )
                        registry[s_id] = {
                            "source_id": s_id,
                            "source_name": src.get("source_name") or ev.get("source_name", "Unknown"),
                            "source_channel": src.get("source_channel") or ev.get("source_channel", self.taxonomy_registry.default_channel_code),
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

    # -----------------------------------------------------------------------
    # Query / Lookup Helpers
    # -----------------------------------------------------------------------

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
                new_primary = old_primary if (old_primary and old_primary not in remove_set) else (new_ids[0] if new_ids else None)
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
                new_primary = old_primary if (old_primary and old_primary not in remove_set) else (new_ids[0] if new_ids else None)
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
        threshold = max(1, int(auto_archive_days if auto_archive_days is not None else self.settings.auto_archive_days))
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

        # Events protected because they belong to a non-archived Watchlist where user clicked '保持关注' (extended_count > 0)
        # AND whose extended observation window has not yet expired (ref <= observation_due_date).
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

        # Ensure active feed & sources registry are refreshed if watchlist changed even when no new events archived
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

    def list_archive_months(self) -> list[str]:
        return self.storage.list_archive_months()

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
            s_copy["has_snapshot"] = bool(s_snap) if self.storage.backend_name == "gdrive" else bool(s_snap and self.storage.exists(s_snap))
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
