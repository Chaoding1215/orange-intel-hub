"""Pure math, steady-state Jaccard matching, and Markdown report helpers for topic clustering."""

from __future__ import annotations

from typing import Any

import numpy as np
from pydantic import BaseModel, Field
from sklearn.cluster import KMeans
from sklearn.decomposition import PCA

STABLE_CLUSTER_JACCARD_THRESHOLD = 0.90
MAX_DIMENSION_LENS_ALPHA = 0.25


class ClusterInsightSchema(BaseModel):
    cluster_name: str
    evolution_insight: str
    next_month_kpis: list[str] = Field(default_factory=list)


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm > 1e-12:
        return (arr / norm).astype(np.float32)
    return arr


def jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    union = set_a | set_b
    if not union:
        return 0.0
    return len(set_a & set_b) / len(union)


def compute_2d_and_labels(matrix: np.ndarray) -> tuple[np.ndarray, list[int], str]:
    """Run UMAP(2D)+HDBSCAN when N >= 8; fall back to PCA+KMeans for small samples."""
    n_samples = matrix.shape[0]
    if n_samples == 0:
        return np.zeros((0, 2), dtype=np.float32), [], "empty"
    if n_samples == 1:
        return np.zeros((1, 2), dtype=np.float32), [0], "single_sample_fallback"
    if n_samples == 2:
        sim = float(np.dot(matrix[0], matrix[1]))
        coords = np.array([[-0.5, 0.0], [0.5, 0.0]], dtype=np.float32)
        labels = [0, 0] if sim >= 0.75 else [0, 1]
        return coords, labels, "cosine_pair_fallback"

    if n_samples >= 8:
        import hdbscan
        import umap

        n_neighbors = min(15, max(2, n_samples - 1))
        umap_mod: Any = umap
        reducer = umap_mod.UMAP(
            n_components=2,
            n_neighbors=n_neighbors,
            min_dist=0.1,
            metric="cosine",
            random_state=42,
        )
        coords = np.asarray(reducer.fit_transform(matrix), dtype=np.float32)

        min_cluster_size = max(2, min(5, n_samples // 3))
        clusterer = hdbscan.HDBSCAN(
            min_cluster_size=min_cluster_size,
            min_samples=1,
            metric="euclidean",
        )
        raw_labels = [int(x) for x in clusterer.fit_predict(coords)]
        non_noise = {lbl for lbl in raw_labels if lbl >= 0}
        if non_noise:
            return coords, raw_labels, "umap_hdbscan"

        k = max(2, min(5, n_samples // 3))
        km = KMeans(n_clusters=k, random_state=42, n_init="auto")
        return coords, [int(x) for x in km.fit_predict(coords)], "umap_kmeans_fallback"

    n_comp = min(2, n_samples, matrix.shape[1])
    pca = PCA(n_components=n_comp, random_state=42)
    projected = np.asarray(pca.fit_transform(matrix), dtype=np.float32)
    if projected.shape[1] == 1:
        projected = np.hstack([projected, np.zeros((n_samples, 1), dtype=np.float32)])
    k = max(2, min(3, n_samples // 2))
    km = KMeans(n_clusters=k, random_state=42, n_init="auto")
    labels = [int(x) for x in km.fit_predict(projected)]
    return projected, labels, "pca_kmeans_fallback"


def extract_valid_prev_clusters(prev_doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extract non-noise, non-degraded historical cluster insights eligible for Jaccard reuse."""
    if not isinstance(prev_doc, dict):
        return []
    valid: list[dict[str, Any]] = []
    for c in prev_doc.get("clusters") or []:
        if not isinstance(c, dict):
            continue
        if int(c.get("cluster_id", -1)) < 0:
            continue
        if bool(c.get("degraded_fallback", False)):
            continue
        eids = {str(e).strip() for e in (c.get("event_ids") or []) if str(e).strip()}
        name = str(c.get("cluster_name") or "").strip()
        insight = str(c.get("evolution_insight") or "").strip()
        if eids and name and insight:
            valid.append(
                {
                    "event_id_set": eids,
                    "cluster_name": name,
                    "evolution_insight": insight,
                    "next_month_kpis": list(c.get("next_month_kpis") or []),
                    "insight_mode": str(c.get("insight_mode") or "llm"),
                }
            )
    return valid


def find_best_prev_match(
    event_id_set: set[str],
    prev_clusters: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, float]:
    best: dict[str, Any] | None = None
    best_score = 0.0
    for prev in prev_clusters:
        score = jaccard_similarity(event_id_set, prev["event_id_set"])
        if score > best_score:
            best_score = score
            best = prev
    return best, best_score


def render_evolution_report(result: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# Orange Group 月度二次聚类与专题演进报告 ({result['report_month']})",
        "",
        f"- **生成时间**: {result['generated_at']}",
        f"- **覆盖月份**: {', '.join(result['months_analyzed'])}",
        f"- **样本事件总数**: {result['total_events']}",
        (
            f"- **聚类算法**: `{result['algorithm']}` | **有效专题簇数**: {result['cluster_count']} | "
            f"**稳态复用洞察**: {result.get('reused_cluster_insights_count', 0)} | "
            f"**维度透镜权重**: {result.get('dimension_lens_alpha', 0.0)}"
        ),
        "",
        "## 高频关键实体排行",
        "",
        "- **核心高管**: "
        + (", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["executives"][:5]) or "暂无"),
        "- **供应商与生态伙伴**: "
        + (
            ", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["vendors_partners"][:5])
            or "暂无"
        ),
        "- **监管机构**: "
        + (", ".join(f"{e['name']} ({e['count']})" for e in result["top_entities"]["regulators"][:5]) or "暂无"),
        "",
        "## 专题簇演进洞察",
        "",
    ]

    for idx, c in enumerate(result["clusters"], start=1):
        span = " ~ ".join(c["date_range"]) if c["date_range"] else "-"
        lines.append(f"### {idx}. {c['cluster_name']}（{c['size']} 条 | 跨板块: {', '.join(c['bus'])}）")
        lines.append(
            f"- **时间跨度**: {span} | **平均重要度**: {c['avg_importance']} ★ | **主导维度**: {', '.join(c['dimensions'])}"
        )
        lines.append(f"- **跨板块演进洞察**: {c['evolution_insight']}")
        lines.append("- **下月重点跟踪指标**:")
        for kpi in c.get("next_month_kpis") or []:
            lines.append(f"  - {kpi}")
        lines.append("- **代表性事件**:")
        for ev in c.get("timeline", [])[-5:]:
            url = ev.get("original_url", "")
            link = f"[{ev['title']}]({url})" if url.startswith(("http://", "https://")) else ev["title"]
            lines.append(f"  - `{ev['published_date']}` [{ev['primary_bu']}] {link}")
        lines.append("")

    return "\n".join(lines)
