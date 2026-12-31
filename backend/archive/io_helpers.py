"""Storage-routed path, JSONL, Markdown card, snapshot, and Parquet embedding I/O mixin."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pyarrow as pa
import yaml

from backend.archive.matching import _clean_snapshot_markdown, _l2_normalize_vec
from backend.config_utils import Settings, parse_iso_date, short_hash, slugify, url_hash, utc_now_iso
from backend.core.taxonomy_registry import TaxonomyRegistry

if TYPE_CHECKING:
    from backend.storage_backend import StorageBackend


class ArchiveIOMixin:
    """Mixin for ArchiveEngine paths, JSONL/JSON state, Markdown cards, snapshots, and Parquet embeddings."""

    settings: Settings
    storage: "StorageBackend"
    taxonomy_registry: TaxonomyRegistry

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

    def list_archive_months(self) -> list[str]:
        return self.storage.list_archive_months()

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
        points_md = (
            "\n".join(f"- {pt}" for pt in summary_points)
            if summary_points
            else f"- {event.get('summary', '')}"
        )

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
