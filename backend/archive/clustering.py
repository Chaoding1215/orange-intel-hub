"""Lock-free UMAP/HDBSCAN topic clustering with steady-state Jaccard insight cache & dimension lens.

Guarantees:
  - All vector loading, optional dimension-lens blending, UMAP/HDBSCAN math, and LLM insight generation
    execute strictly outside write locks.
  - Only the final report persistence acquires a short `SegmentedLock("analytics_budget")`.
  - Optional `dimension_lens_alpha` (0.0..0.25) blends event vectors with TaxonomyRegistry dimension
    prototypes strictly in memory; persisted `embeddings.parquet` bytes are NEVER modified.
  - Steady-state clusters matching a valid historical cluster at `Jaccard >= 0.90` reuse cached insights
    with 0 LLM calls (unless `force_refresh=True`); `degraded_fallback=True` never overwrites valid history.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import logging
from typing import Any

import numpy as np

from backend.archive.cluster_helpers import (
    MAX_DIMENSION_LENS_ALPHA,
    STABLE_CLUSTER_JACCARD_THRESHOLD,
    ClusterInsightSchema,
    compute_2d_and_labels,
    extract_valid_prev_clusters,
    find_best_prev_match,
    l2_normalize,
    render_evolution_report,
)
from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, today_utc, utc_now_iso
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger("orange.clustering")

__all__ = ["ClusterInsightSchema", "TopicClusteringEngine"]


class TopicClusteringEngine:
    """Secondary semantic clustering engine with steady-state insight reuse and dimension lens."""

    def __init__(
        self,
        archive: ArchiveEngine,
        llm_client: Any,
        settings: Settings | None = None,
    ) -> None:
        self.archive = archive
        self.llm = llm_client
        self.settings = settings or archive.settings

    def _load_registry(self) -> TaxonomyRegistry:
        cfg_storage = self.archive.storage if self.archive.storage.backend_name != "local" else None
        return TaxonomyRegistry.from_settings(self.settings, storage=cfg_storage)

    def compute_2d_and_labels(self, matrix: np.ndarray) -> tuple[np.ndarray, list[int], str]:
        return compute_2d_and_labels(matrix)

    # ------------------------------------------------------------------
    # In-Memory Dimension Lens Blending (Zero Disk Mutation)
    # ------------------------------------------------------------------

    def _build_dimension_prototypes(
        self,
        registry: TaxonomyRegistry,
        dominant_dim: int,
    ) -> dict[str, np.ndarray]:
        anchors = registry.build_dimension_semantic_anchors()
        if not anchors or dominant_dim <= 0:
            return {}
        codes = [code for code, _ in anchors]
        texts = [text for _, text in anchors]

        vecs: list[np.ndarray] = []
        if hasattr(self.llm, "embed_texts"):
            raw = np.asarray(self.llm.embed_texts(texts), dtype=np.float32)
            if raw.ndim == 2 and raw.shape[0] == len(texts):
                vecs = [l2_normalize(raw[i]) for i in range(len(texts))]
        if not vecs:
            vecs = [l2_normalize(np.asarray(self.llm.embed_text(t), dtype=np.float32)) for t in texts]

        return {code: vec for code, vec in zip(codes, vecs) if vec.shape[0] == dominant_dim}

    def _apply_dimension_lens_in_memory(
        self,
        events_list: list[dict[str, Any]],
        vec_list: list[np.ndarray],
        *,
        registry: TaxonomyRegistry,
        dominant_dim: int,
        alpha: float,
    ) -> np.ndarray:
        """Blend event vectors with their assigned dimension prototype vectors strictly in memory."""
        base_matrix = np.vstack([l2_normalize(v) for v in vec_list]).astype(np.float32)
        if alpha <= 0.0:
            return base_matrix

        prototypes = self._build_dimension_prototypes(registry, dominant_dim)
        if not prototypes:
            return base_matrix

        blended_rows: list[np.ndarray] = []
        for idx, ev in enumerate(events_list):
            orig = base_matrix[idx]
            matched_protos = [
                prototypes[str(d).strip().upper()]
                for d in (ev.get("dimensions") or [])
                if str(d).strip().upper() in prototypes
            ]
            if matched_protos:
                proto_mean = l2_normalize(np.mean(np.vstack(matched_protos), axis=0))
                blended = l2_normalize((1.0 - alpha) * orig + alpha * proto_mean)
                blended_rows.append(blended)
            else:
                blended_rows.append(orig.copy())
        return np.vstack(blended_rows).astype(np.float32)

    # ------------------------------------------------------------------
    # Cluster Insight Generation (with Degraded-Fallback History Guard)
    # ------------------------------------------------------------------

    def _describe_cluster(
        self,
        cluster_id: int,
        cluster_events: list[dict[str, Any]],
        *,
        registry: TaxonomyRegistry,
        use_llm_insights: bool = True,
        fallback_history_insight: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bu_counts = Counter(ev.get("primary_bu", registry.default_bu) for ev in cluster_events)
        dim_counts = Counter(d for ev in cluster_events for d in (ev.get("dimensions") or []))
        top_bu = bu_counts.most_common(1)[0][0] if bu_counts else registry.default_bu
        top_dim = dim_counts.most_common(1)[0][0] if dim_counts else registry.default_dimension_code
        has_llm = bool(getattr(self.llm, "has_gemini_key", False))

        if use_llm_insights and has_llm:
            try:
                sample_lines = "\n".join(
                    f"- [{ev['published_date']}][{ev['primary_bu']}][{','.join(ev.get('dimensions', []))}] "
                    f"{ev['title']} :: {ev.get('summary', '')[:160]}"
                    for ev in cluster_events[:15]
                )
                prompt = (
                    "你正在为 Orange Group 全球情报看板执行月度二次聚类专题复盘。\n"
                    "请基于以下同一专题簇内的事件，输出：\n"
                    "1. `cluster_name`: 精炼中文专题名称（8-18字）；\n"
                    "2. `evolution_insight`: 80-150字跨板块演进洞察（说明事件如何随时间与板块推进）；\n"
                    "3. `next_month_kpis`: 2-3条下月具体可跟踪观察指标。\n"
                    "严格使用 Orange España / Orange Business / OMEA 规范术语。\n\n"
                    f"{sample_lines}"
                )
                out = self.llm.generate_json(
                    prompt,
                    response_schema=ClusterInsightSchema,
                    deep=True,
                    temperature=0.2,
                    purpose="cluster_insight",
                )
                return {
                    "cluster_name": out.get("cluster_name") or f"{top_bu} · {top_dim} 专题 #{cluster_id + 1}",
                    "evolution_insight": out.get("evolution_insight") or "",
                    "next_month_kpis": out.get("next_month_kpis") or [],
                    "insight_mode": "llm",
                    "insight_reused": False,
                    "degraded_fallback": False,
                }
            except Exception as exc:
                logger.warning("LLM cluster insight generation failed for cluster %d: %s", cluster_id, exc)
                if fallback_history_insight is not None:
                    return {
                        "cluster_name": fallback_history_insight["cluster_name"],
                        "evolution_insight": fallback_history_insight["evolution_insight"],
                        "next_month_kpis": list(fallback_history_insight.get("next_month_kpis") or []),
                        "insight_mode": fallback_history_insight.get("insight_mode", "llm"),
                        "insight_reused": True,
                        "degraded_fallback": False,
                        "preserved_history_on_degrade": True,
                    }

        lead_title = cluster_events[0].get("title", "")[:24] if cluster_events else f"Topic {cluster_id + 1}"
        bu_list_str = "、".join(b for b, _ in bu_counts.most_common(3))
        dim_list_str = "、".join(d for d, _ in dim_counts.most_common(2))
        dates = sorted(ev.get("published_date", "") for ev in cluster_events if ev.get("published_date"))
        span = f"{dates[0]} 至 {dates[-1]}" if len(dates) >= 2 else (dates[0] if dates else "近期")
        return {
            "cluster_name": f"{top_bu} · {lead_title}",
            "evolution_insight": (
                f"该专题在 {span} 共汇聚 {len(cluster_events)} 条情报，横跨 {bu_list_str} 板块，"
                f"集中反映 {dim_list_str} 维度下的持续动态演进。"
            ),
            "next_month_kpis": [
                f"持续追踪 {top_bu} 板块在 {top_dim} 维度的后续官方落地节点",
                f"关注核心相关方动态及跨区域复制进度（当前覆盖 {len(bu_counts)} 个板块）",
            ],
            "insight_mode": "heuristic",
            "insight_reused": False,
            "degraded_fallback": bool(use_llm_insights and has_llm),
        }

    # ------------------------------------------------------------------
    # Lock-Free Read & Short analytics_budget Lock Persistence
    # ------------------------------------------------------------------

    def _load_months_lock_free(
        self,
        available_months: list[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, np.ndarray]]:
        events_by_id: dict[str, dict[str, Any]] = {}
        embs_by_id: dict[str, np.ndarray] = {}

        if available_months and self.archive.storage.backend_name == "gdrive":

            def _load_month_pair(ym_str: str) -> tuple[list[dict[str, Any]], dict[str, np.ndarray]]:
                with ThreadPoolExecutor(max_workers=2) as sub_pool:
                    f_ev = sub_pool.submit(self.archive.read_month_events, ym_str)
                    f_em = sub_pool.submit(self.archive.read_month_embeddings, ym_str)
                    return f_ev.result(), f_em.result()

            with ThreadPoolExecutor(max_workers=min(4, len(available_months))) as pool:
                month_results = list(pool.map(_load_month_pair, available_months))
            for m_events, m_embs in month_results:
                for ev in m_events:
                    eid = ev["event_id"]
                    if eid in m_embs and eid not in events_by_id:
                        events_by_id[eid] = ev
                        embs_by_id[eid] = m_embs[eid]
        else:
            for ym in available_months:
                m_events = self.archive.read_month_events(ym)
                m_embs = self.archive.read_month_embeddings(ym)
                for ev in m_events:
                    eid = ev["event_id"]
                    if eid in m_embs and eid not in events_by_id:
                        events_by_id[eid] = ev
                        embs_by_id[eid] = m_embs[eid]
        return events_by_id, embs_by_id

    def _persist_report_short_lock(self, report_ym: str, result: dict[str, Any], report_md: str) -> None:
        report_storage_rel = f"analytics/reports/{report_ym}_evolution_report.md"
        with self.archive.storage.write_lock(
            owner="cluster.persist",
            domain="analytics_budget",
            ttl_seconds=120,
            wait_timeout_seconds=30.0,
            invalidate_paths=["analytics/clusters_latest.json", report_storage_rel],
        ):
            self.archive.storage.write_json("analytics/clusters_latest.json", result)
            self.archive.storage.write_text(report_storage_rel, report_md)

    def run_clustering(
        self,
        *,
        months: int = 3,
        use_llm_insights: bool = True,
        force_refresh: bool = False,
        dimension_lens_alpha: float = 0.0,
        reference_date: date | None = None,
    ) -> dict[str, Any]:
        """Run lock-free UMAP+HDBSCAN clustering with steady-state insight reuse & dimension lens."""
        ref = reference_date or today_utc()
        report_ym = ref.strftime("%Y-%m")
        alpha = max(0.0, min(MAX_DIMENSION_LENS_ALPHA, float(dimension_lens_alpha or 0.0)))

        available_months = self.archive.list_archive_months()[: max(1, int(months))]
        registry = self._load_registry()
        bu_codes = list(registry.ordered_bu_codes)
        dim_codes = [str(d["code"]) for d in registry.active_dimensions]

        prev_valid_clusters = extract_valid_prev_clusters(self.load_latest_clusters())
        events_by_id, embs_by_id = self._load_months_lock_free(available_months)

        dim_counter = Counter(v.shape[0] for v in embs_by_id.values() if v.size > 0)
        dominant_dim = dim_counter.most_common(1)[0][0] if dim_counter else 0

        events_list: list[dict[str, Any]] = []
        vec_list: list[np.ndarray] = []
        for eid, ev in events_by_id.items():
            vec = embs_by_id[eid]
            if vec.shape[0] == dominant_dim and dominant_dim > 0:
                events_list.append(ev)
                vec_list.append(vec)

        exec_counter: Counter[str] = Counter()
        vendor_counter: Counter[str] = Counter()
        reg_counter: Counter[str] = Counter()
        heatmap: dict[str, dict[str, int]] = {b: {d: 0 for d in dim_codes} for b in bu_codes}

        for ev in events_list:
            b = ev.get("primary_bu", registry.default_bu)
            if b not in heatmap:
                heatmap[b] = {d: 0 for d in dim_codes}
            for d in ev.get("dimensions") or []:
                heatmap[b][d] = heatmap[b].get(d, 0) + 1
            ents = ev.get("entities") or {}
            for name in ents.get("executives") or []:
                if name:
                    exec_counter[name] += 1
            for name in ents.get("vendors_partners") or []:
                if name:
                    vendor_counter[name] += 1
            for name in ents.get("regulators") or []:
                if name:
                    reg_counter[name] += 1

        if not events_list:
            empty_result = {
                "generated_at": utc_now_iso(),
                "report_month": report_ym,
                "months_analyzed": available_months,
                "algorithm": "empty",
                "total_events": 0,
                "cluster_count": 0,
                "reused_cluster_insights_count": 0,
                "llm_generated_cluster_insights_count": 0,
                "dimension_lens_alpha": round(alpha, 4),
                "force_refresh": bool(force_refresh),
                "has_degraded_fallback": False,
                "clusters": [],
                "points": [],
                "bu_dimension_matrix": heatmap,
                "top_entities": {"executives": [], "vendors_partners": [], "regulators": []},
                "report_path": f"data/analytics/reports/{report_ym}_evolution_report.md",
            }
            empty_md = f"# Orange Group 月度二次聚类演进报告 ({report_ym})\n\n当前归档窗口内暂无可聚类向量数据。\n"
            self._persist_report_short_lock(report_ym, empty_result, empty_md)
            return empty_result

        matrix = self._apply_dimension_lens_in_memory(
            events_list,
            vec_list,
            registry=registry,
            dominant_dim=dominant_dim,
            alpha=alpha,
        )
        coords, labels, algorithm = compute_2d_and_labels(matrix)

        grouped: dict[int, list[tuple[dict[str, Any], float, float]]] = {}
        points: list[dict[str, Any]] = []
        for idx, (ev, lbl) in enumerate(zip(events_list, labels)):
            x, y = float(coords[idx, 0]), float(coords[idx, 1])
            grouped.setdefault(lbl, []).append((ev, x, y))
            points.append(
                {
                    "event_id": ev["event_id"],
                    "title": ev["title"],
                    "published_date": ev["published_date"],
                    "primary_bu": ev["primary_bu"],
                    "dimensions": ev.get("dimensions") or [],
                    "importance": int(ev.get("importance", 3)),
                    "cluster_id": int(lbl),
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "original_url": ev.get("original_url", ""),
                }
            )

        sorted_cluster_ids = sorted(grouped.keys(), key=lambda c: (c == -1, -len(grouped[c]), c))
        has_llm = bool(getattr(self.llm, "has_gemini_key", False))
        insights_by_cid: dict[int, dict[str, Any]] = {}
        llm_jobs: list[tuple[int, list[dict[str, Any]], dict[str, Any] | None]] = []

        for cid in sorted_cluster_ids:
            if cid == -1:
                continue
            c_evs = sorted([it[0] for it in grouped[cid]], key=lambda e: e.get("published_at", ""))
            eid_set = {str(e["event_id"]) for e in c_evs if e.get("event_id")}
            prev_match, jaccard = find_best_prev_match(eid_set, prev_valid_clusters)

            can_reuse = (
                (not force_refresh)
                and prev_match is not None
                and jaccard >= STABLE_CLUSTER_JACCARD_THRESHOLD
                and not (use_llm_insights and has_llm and prev_match.get("insight_mode") == "heuristic")
            )
            if can_reuse and prev_match is not None:
                insights_by_cid[cid] = {
                    "cluster_name": prev_match["cluster_name"],
                    "evolution_insight": prev_match["evolution_insight"],
                    "next_month_kpis": list(prev_match.get("next_month_kpis") or []),
                    "insight_mode": prev_match.get("insight_mode", "llm"),
                    "insight_reused": True,
                    "reused_jaccard": round(jaccard, 4),
                    "degraded_fallback": False,
                }
            else:
                history_guard = (
                    prev_match if (prev_match is not None and jaccard >= STABLE_CLUSTER_JACCARD_THRESHOLD) else None
                )
                llm_jobs.append((cid, c_evs, history_guard))

        if llm_jobs:
            from backend.budget_manager import bind_cost_session, get_active_cost_session

            parent_cost_session = get_active_cost_session()

            def _describe_with_session(
                cid_arg: int,
                evs_arg: list[dict[str, Any]],
                hist_guard: dict[str, Any] | None,
            ) -> dict[str, Any]:
                with bind_cost_session(parent_cost_session):
                    return self._describe_cluster(
                        cid_arg,
                        evs_arg,
                        registry=registry,
                        use_llm_insights=use_llm_insights,
                        fallback_history_insight=hist_guard,
                    )

            with ThreadPoolExecutor(max_workers=min(4, len(llm_jobs))) as pool:
                futs = {
                    cid: pool.submit(_describe_with_session, cid, c_evs, hist_guard)
                    for cid, c_evs, hist_guard in llm_jobs
                }
                for cid, fut in futs.items():
                    insights_by_cid[cid] = fut.result()

        clusters_out: list[dict[str, Any]] = []
        reused_count = 0
        llm_gen_count = 0
        has_degraded = False

        for cid in sorted_cluster_ids:
            items = grouped[cid]
            c_events = sorted([it[0] for it in items], key=lambda e: e.get("published_at", ""))
            cx = float(np.mean([it[1] for it in items]))
            cy = float(np.mean([it[2] for it in items]))
            avg_imp = float(np.mean([int(e.get("importance", 3)) for e in c_events]))

            if cid == -1:
                insight: dict[str, Any] = {
                    "cluster_name": "长尾离散信号（未成簇）",
                    "evolution_insight": f"共 {len(c_events)} 条离散独立事件，暂未形成高频主题聚团，建议作为弱信号观察池。",
                    "next_month_kpis": ["观察下月是否出现同类续报从而凝聚为新专题簇"],
                    "insight_mode": "noise",
                    "insight_reused": False,
                    "degraded_fallback": False,
                }
            else:
                insight = insights_by_cid[cid]
                if insight.get("insight_reused"):
                    reused_count += 1
                elif insight.get("insight_mode") == "llm":
                    llm_gen_count += 1
                if insight.get("degraded_fallback"):
                    has_degraded = True

            c_bus = sorted({e.get("primary_bu", registry.default_bu) for e in c_events})
            c_dims = [d for d, _ in Counter(d for e in c_events for d in (e.get("dimensions") or [])).most_common(4)]
            c_dates = [e.get("published_date", "") for e in c_events if e.get("published_date")]

            cluster_entry: dict[str, Any] = {
                "cluster_id": int(cid),
                "cluster_name": insight["cluster_name"],
                "size": len(c_events),
                "centroid": {"x": round(cx, 4), "y": round(cy, 4)},
                "avg_importance": round(avg_imp, 2),
                "bus": c_bus,
                "primary_bu": Counter(e.get("primary_bu", registry.default_bu) for e in c_events).most_common(1)[0][0],
                "dimensions": c_dims,
                "date_range": [min(c_dates), max(c_dates)] if c_dates else [],
                "evolution_insight": insight["evolution_insight"],
                "next_month_kpis": insight["next_month_kpis"],
                "insight_mode": insight.get("insight_mode", "heuristic"),
                "insight_reused": bool(insight.get("insight_reused", False)),
                "degraded_fallback": bool(insight.get("degraded_fallback", False)),
                "event_ids": [e["event_id"] for e in c_events],
                "timeline": [
                    {
                        "event_id": e["event_id"],
                        "published_date": e["published_date"],
                        "primary_bu": e["primary_bu"],
                        "title": e["title"],
                        "importance": int(e.get("importance", 3)),
                        "source_name": e.get("source_name", ""),
                        "original_url": e.get("original_url", ""),
                    }
                    for e in c_events
                ],
            }
            if "reused_jaccard" in insight:
                cluster_entry["reused_jaccard"] = insight["reused_jaccard"]
            clusters_out.append(cluster_entry)

        result = {
            "generated_at": utc_now_iso(),
            "report_month": report_ym,
            "months_analyzed": available_months,
            "algorithm": algorithm,
            "total_events": len(events_list),
            "cluster_count": sum(1 for c in clusters_out if c["cluster_id"] >= 0),
            "reused_cluster_insights_count": reused_count,
            "llm_generated_cluster_insights_count": llm_gen_count,
            "dimension_lens_alpha": round(alpha, 4),
            "force_refresh": bool(force_refresh),
            "has_degraded_fallback": has_degraded,
            "clusters": clusters_out,
            "points": points,
            "bu_dimension_matrix": heatmap,
            "top_entities": {
                "executives": [{"name": k, "count": v} for k, v in exec_counter.most_common(10)],
                "vendors_partners": [{"name": k, "count": v} for k, v in vendor_counter.most_common(10)],
                "regulators": [{"name": k, "count": v} for k, v in reg_counter.most_common(10)],
            },
            "report_path": f"data/analytics/reports/{report_ym}_evolution_report.md",
        }
        self._persist_report_short_lock(report_ym, result, render_evolution_report(result))
        return result

    def load_latest_clusters(self) -> dict[str, Any]:
        return self.archive.storage.read_json(
            "analytics/clusters_latest.json",
            default={
                "generated_at": None,
                "report_month": today_utc().strftime("%Y-%m"),
                "months_analyzed": [],
                "algorithm": "none",
                "total_events": 0,
                "cluster_count": 0,
                "reused_cluster_insights_count": 0,
                "llm_generated_cluster_insights_count": 0,
                "dimension_lens_alpha": 0.0,
                "clusters": [],
                "points": [],
                "bu_dimension_matrix": {},
                "top_entities": {"executives": [], "vendors_partners": [], "regulators": []},
                "report_path": None,
            },
        )
