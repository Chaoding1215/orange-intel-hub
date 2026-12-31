"""Facade & CLI for DuckDB hybrid archive retrieval, brief export, and incremental topic clustering."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import logging
from pathlib import Path
import sys
from typing import Any

import numpy as np

# Allow running directly as `python backend/retrieval_cluster.py`
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.archive.clustering import ClusterInsightSchema, TopicClusteringEngine
from backend.archive.hybrid_recall import HybridArchiveRecall
from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, load_settings, today_utc, utc_now_iso
from backend.core.context_loader import EventContextLoader
from backend.llm_search_client import LLMSearchClient

logger = logging.getLogger(__name__)

__all__ = ["ClusterInsightSchema", "RetrievalClusterEngine", "main"]


class RetrievalClusterEngine:
    """Facade combining month-pruned HybridArchiveRecall, brief synthesis, and TopicClusteringEngine."""

    def __init__(
        self,
        settings: Settings | None = None,
        archive: ArchiveEngine | None = None,
        llm_client: Any = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.archive = archive or ArchiveEngine(self.settings)
        self.llm = llm_client or LLMSearchClient(self.settings)
        self.hybrid_recall = HybridArchiveRecall(self.archive, self.llm)
        self.context_loader = EventContextLoader(self.archive)
        self.clustering = TopicClusteringEngine(self.archive, self.llm, self.settings)

    # -----------------------------------------------------------------------
    # 1. Hybrid Archive Retrieval (delegated to month-pruned HybridArchiveRecall)
    # -----------------------------------------------------------------------

    def query_archive(
        self,
        *,
        bu: str | None = None,
        include_related_bu: bool = False,
        dimension: str | None = None,
        source_channel: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        keyword: str | None = None,
        semantic_query: str | None = None,
        min_importance: int | None = None,
        watchlist_id: str | None = None,
        sort_by: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self.hybrid_recall.query(
            bu=bu,
            include_related_bu=include_related_bu,
            dimension=dimension,
            source_channel=source_channel,
            date_from=date_from,
            date_to=date_to,
            keyword=keyword,
            semantic_query=semantic_query,
            min_importance=min_importance,
            watchlist_id=watchlist_id,
            sort_by=sort_by,
            limit=limit,
        )

    # -----------------------------------------------------------------------
    # 2. Export Selected Archive Events to Markdown Brief
    # -----------------------------------------------------------------------

    def export_brief_markdown(
        self,
        event_ids: list[str],
        *,
        brief_title: str | None = None,
        use_llm: bool = True,
    ) -> dict[str, Any]:
        """Synthesize selected events into a citable Markdown thematic brief via EventContextLoader."""
        events = self.context_loader.load_events_ordered(event_ids)
        if not events:
            return {"title": brief_title or "Orange 专题情报简报", "event_count": 0, "markdown": "# 暂无可导出事件\n"}

        events.sort(key=lambda e: e.get("published_at", ""), reverse=True)
        title = brief_title or f"Orange Group 专题情报简报（{today_utc().isoformat()}）"
        bu_counts = Counter(ev.get("primary_bu", "GROUP") for ev in events)
        dim_counts = Counter(d for ev in events for d in (ev.get("dimensions") or []))

        exec_summary = ""
        if use_llm and self.llm.has_gemini_key:
            try:
                digest = "\n".join(
                    f"- [{ev['published_date']}][{ev['primary_bu']}][★{ev.get('importance', 3)}] "
                    f"{ev['title']} | {ev.get('summary', '')}"
                    for ev in events[:30]
                )
                exec_summary = self.llm.generate_text(
                    f"基于以下 {len(events)} 条 Orange 集团历史情报，用中文撰写一段 150-220 字的「管理层执行摘要」和 3 条「后续跟踪建议」。"
                    f"严格遵守术语规范（Orange España / Orange Business / OMEA），禁止编造 URL。\n\n{digest}",
                    deep=False,
                    temperature=0.2,
                    purpose="export_brief",
                )
            except Exception as exc:
                logger.warning("LLM brief synthesis skipped: %s", exc)

        lines: list[str] = [
            f"# {title}",
            "",
            f"- **生成时间**: {utc_now_iso()}",
            f"- **入选情报数**: {len(events)} 条",
            "- **涉及板块分布**: " + ", ".join(f"{k} ({v})" for k, v in bu_counts.most_common()),
            "- **核心维度分布**: " + ", ".join(f"{k} ({v})" for k, v in dim_counts.most_common()),
            "",
        ]
        if exec_summary:
            lines.extend(["## 管理层洞察摘要", "", exec_summary, ""])

        lines.extend(["## 溯源情报明细", ""])
        for idx, ev in enumerate(events, start=1):
            stars = "★" * int(ev.get("importance", 3))
            lines.append(f"### {idx}. {ev['title']}")
            lines.append(
                f"- **日期**: {ev['published_date']} | **板块**: `{ev['primary_bu']}` | "
                f"**重要度**: {stars} | **维度**: {', '.join(ev.get('dimensions') or [])}"
            )
            orig_url = ev.get("original_url", "")
            src_name = ev.get("source_name", "Unknown")
            if orig_url.startswith(("http://", "https://")):
                lines.append(f"- **原始信源**: [{src_name}]({orig_url}) (`{ev.get('source_channel', '')}`)")
            else:
                lines.append(f"- **原始信源**: {src_name} (`{ev.get('source_channel', '')}`)")
            for pt in ev.get("summary_points") or [ev.get("summary", "")]:
                if pt:
                    lines.append(f"  - {pt}")
            if ev.get("strategic_significance"):
                lines.append(f"  - **战略意义**: {ev['strategic_significance']}")
            if ev.get("future_impact"):
                lines.append(f"  - **未来影响**: {ev['future_impact']}")
            quote_disp = ev.get("evidence_quote_zh") or ev.get("evidence_quote")
            if quote_disp:
                lines.append(f"  > 引句摘录: {quote_disp}")
            lines.append("")

        return {
            "title": title,
            "event_count": len(events),
            "markdown": "\n".join(lines),
        }

    # -----------------------------------------------------------------------
    # 3. Secondary Clustering (delegated to lock-free TopicClusteringEngine)
    # -----------------------------------------------------------------------

    def _compute_2d_and_labels(self, matrix: np.ndarray) -> tuple[np.ndarray, list[int], str]:
        return self.clustering.compute_2d_and_labels(matrix)

    def run_clustering(
        self,
        *,
        months: int = 3,
        use_llm_insights: bool = True,
        force_refresh: bool = False,
        dimension_lens_alpha: float = 0.0,
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        return self.clustering.run_clustering(
            months=months,
            use_llm_insights=use_llm_insights,
            force_refresh=force_refresh,
            dimension_lens_alpha=dimension_lens_alpha,
            reference_date=reference_date,
        )

    def load_latest_clusters(self) -> dict[str, Any]:
        return self.clustering.load_latest_clusters()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Orange Group Secondary Topic Clustering")
    parser.add_argument("--mode", choices=["monthly"], default="monthly", help="Clustering mode")
    parser.add_argument("--months", type=int, default=3, help="Number of recent months to merge and cluster")
    parser.add_argument("--no-llm", action="store_true", help="Skip LLM cluster naming/insights")
    parser.add_argument("--force-refresh", action="store_true", help="Bypass steady-state cluster insight cache")
    parser.add_argument(
        "--dimension-lens-alpha",
        type=float,
        default=0.0,
        help="Optional in-memory dimension prototype lens weight (0.0..0.25)",
    )
    args = parser.parse_args(argv)

    engine = RetrievalClusterEngine()
    res = engine.run_clustering(
        months=args.months,
        use_llm_insights=not args.no_llm,
        force_refresh=args.force_refresh,
        dimension_lens_alpha=args.dimension_lens_alpha,
    )
    print(
        f"[cluster] Done: algorithm={res['algorithm']}, events={res['total_events']}, "
        f"clusters={res['cluster_count']}, reused={res.get('reused_cluster_insights_count', 0)}, "
        f"report={res['report_path']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
