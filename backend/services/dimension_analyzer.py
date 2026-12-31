"""Custom dimension overlap analysis service."""

from __future__ import annotations

import logging
import re
from typing import Any

import numpy as np

from backend.archive_engine import _cosine_similarities
from backend.config_utils import slugify
from backend.schemas.requests import DimensionAnalyzeRequest, DimensionRewriteSuggestionSchema

logger = logging.getLogger(__name__)


def _tokenize_keywords(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{2,}", text.lower()))


def analyze_dimension_overlap_service(
    req: DimensionAnalyzeRequest,
    *,
    dimensions: list[dict[str, Any]],
    archive: Any,
    llm: Any,
    cost_session: Any,
) -> dict[str, Any]:
    """Compute semantic/sample/lexical overlap of a proposed dimension against existing ones."""
    active_feed, active_embs = archive.load_active_feed()
    active_events = active_feed.get("events") or []

    cand_label = req.label.strip()
    cand_desc = req.description.strip()
    cand_kws = [k.strip() for k in req.keywords if k and k.strip()]
    cand_text = f"{cand_label}。{cand_desc}。关键词: {', '.join(cand_kws)}"
    cand_tokens = _tokenize_keywords(f"{cand_label} {cand_desc} {' '.join(cand_kws)}")

    dim_texts = [
        f"{d['label']}。{d.get('description', '')}。关键词: {', '.join(d.get('keywords', []))}"
        for d in dimensions
    ]
    cand_vec: np.ndarray | None = None
    dim_vecs: np.ndarray | None = None
    embedding_used = False
    try:
        all_vecs = llm.embed_texts([cand_text] + dim_texts)
        if all_vecs.shape[0] == 1 + len(dimensions) and all_vecs.shape[1] > 0:
            cand_vec = all_vecs[0]
            dim_vecs = all_vecs[1:]
            embedding_used = True
    except Exception as exc:
        logger.warning("Dimension analysis embedding fallback to lexical/sample mode: %s", exc)

    matched_event_indices: set[int] = set()
    if cand_vec is not None and active_embs.size > 0 and active_embs.shape[0] == len(active_events):
        sims = _cosine_similarities(cand_vec, active_embs)
        for idx, sim in enumerate(sims.tolist()):
            if float(sim) >= 0.62:
                matched_event_indices.add(idx)

    for idx, ev in enumerate(active_events):
        ev_text = f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('evidence_quote', '')}".lower()
        if any(kw.lower() in ev_text for kw in cand_kws if len(kw) >= 2):
            matched_event_indices.add(idx)

    per_dimension: list[dict[str, Any]] = []
    overlap_samples: list[dict[str, Any]] = []
    for d_idx, dim in enumerate(dimensions):
        d_code = dim["code"]
        d_tokens = _tokenize_keywords(
            f"{dim['label']} {dim.get('description', '')} {' '.join(dim.get('keywords', []))}"
        )
        union = cand_tokens | d_tokens
        lexical_overlap = (len(cand_tokens & d_tokens) / len(union)) if union else 0.0

        semantic_sim = 0.0
        if cand_vec is not None and dim_vecs is not None:
            raw_cos = float(np.dot(cand_vec, dim_vecs[d_idx]))
            semantic_sim = max(0.0, min(1.0, (raw_cos - 0.35) / 0.57))

        dim_matched_events = [
            active_events[i]
            for i in matched_event_indices
            if d_code in (active_events[i].get("dimensions") or [])
        ]
        sample_overlap = (len(dim_matched_events) / len(matched_event_indices)) if matched_event_indices else 0.0

        if embedding_used and matched_event_indices:
            combined = 0.45 * semantic_sim + 0.35 * sample_overlap + 0.20 * lexical_overlap
        elif embedding_used:
            combined = 0.70 * semantic_sim + 0.30 * lexical_overlap
        elif matched_event_indices:
            combined = 0.55 * sample_overlap + 0.45 * lexical_overlap
        else:
            combined = lexical_overlap

        pct = round(max(0.0, min(100.0, combined * 100.0)), 1)
        per_dimension.append(
            {
                "code": d_code,
                "label": dim["label"],
                "overlap_pct": pct,
                "semantic_pct": round(semantic_sim * 100.0, 1),
                "lexical_pct": round(lexical_overlap * 100.0, 1),
                "shared_sample_count": len(dim_matched_events),
            }
        )
        for ev in dim_matched_events[:3]:
            overlap_samples.append(
                {
                    "event_id": ev["event_id"],
                    "title": ev["title"],
                    "published_date": ev["published_date"],
                    "primary_bu": ev["primary_bu"],
                    "existing_dimension": d_code,
                    "existing_dimension_label": dim["label"],
                    "original_url": ev.get("original_url", ""),
                }
            )

    per_dimension.sort(key=lambda x: x["overlap_pct"], reverse=True)
    overall_overlap = per_dimension[0]["overlap_pct"] if per_dimension else 0.0
    top_dim = per_dimension[0] if per_dimension else None

    dedup_samples: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    for smp in overlap_samples:
        if smp["event_id"] not in seen_sids:
            seen_sids.add(smp["event_id"])
            dedup_samples.append(smp)

    if overall_overlap < 30.0:
        tier = "LOW"
        recommendation_code = "RECOMMEND_ADD"
        recommendation_text = "交叉重叠率低于 30%，维度独立性良好，建议直接新增。"
    elif overall_overlap <= 60.0:
        tier = "MEDIUM"
        recommendation_code = "RECOMMEND_NARROW"
        recommendation_text = "交叉重叠率处于 30%–60% 区间，建议收窄定义边界并采纳下方改写建议后重测。"
    else:
        tier = "HIGH"
        recommendation_code = "RECOMMEND_MERGE_OR_EXCLUDE"
        recommendation_text = "交叉重叠率超过 60%，与既有维度高度重叠，建议合并至既有维度或显式排除重叠领域。"

    rewrite_suggestion: dict[str, Any]
    if llm.has_gemini_key:
        try:
            dims_summary = "\n".join(
                f"- {d['code']} ({d['label']}): overlap={d['overlap_pct']}% | desc={next((x.get('description','') for x in dimensions if x['code']==d['code']), '')}"
                for d in per_dimension[:5]
            )
            prompt = (
                f"用户拟在 Orange Group 全球情报看板新增自定义维度：\n"
                f"- 名称: {cand_label}\n"
                f"- 说明: {cand_desc}\n"
                f"- 关键词: {', '.join(cand_kws)}\n\n"
                f"系统基于 Embedding 与近 30 天样本测算的重叠度如下（最高重叠 {overall_overlap}%）：\n"
                f"{dims_summary}\n\n"
                "请输出一份清晰的边界改写建议（JSON）：\n"
                "- suggested_label: 更聚焦且与既有维度正交的中文维度名称\n"
                "- suggested_description: 明确包含范围与【不包含/排除】边界的中文说明\n"
                "- suggested_keywords: 5-8个精准、低歧义的中英文关键词列表\n"
                "- rationale: 简明说明如何避免与高重叠既有维度交叉\n"
            )
            rewrite_suggestion = llm.generate_json(
                prompt,
                response_schema=DimensionRewriteSuggestionSchema,
                deep=False,
                temperature=0.2,
                purpose="dimension_rewrite",
            )
        except Exception as exc:
            logger.warning("LLM dimension rewrite suggestion failed: %s", exc)
            rewrite_suggestion = {
                "suggested_label": f"{cand_label}（专项聚焦）",
                "suggested_description": (
                    f"{cand_desc or cand_label}。"
                    + (f"注意：排除已归属「{top_dim['label']}」的常规动态。" if top_dim else "")
                ),
                "suggested_keywords": cand_kws or [cand_label],
                "rationale": f"通过显式排除与 {top_dim['label'] if top_dim else '既有维度'} 重叠的宽泛词，降低交叉命中率。",
            }
    else:
        rewrite_suggestion = {
            "suggested_label": f"{cand_label}（边界聚焦）" if overall_overlap >= 30 else cand_label,
            "suggested_description": (
                f"{cand_desc or cand_label}。"
                + (
                    f"明确排除已由「{top_dim['label']}」覆盖的通用议题。"
                    if top_dim and overall_overlap >= 30
                    else ""
                )
            ),
            "suggested_keywords": cand_kws or [cand_label],
            "rationale": (
                f"与「{top_dim['label']}」存在 {overall_overlap}% 交叉，建议聚焦差异化细分指标与专属实体关键词。"
                if top_dim
                else "维度边界清晰，可直接启用。"
            ),
        }

    return {
        "candidate": {
            "code": req.code.strip().upper() or slugify(cand_label, max_length=24).upper().replace("-", "_"),
            "label": cand_label,
            "description": cand_desc,
            "keywords": cand_kws,
        },
        "overlap_rate": overall_overlap,
        "tier": tier,
        "recommendation_code": recommendation_code,
        "recommendation_text": recommendation_text,
        "embedding_used": embedding_used,
        "matched_30d_sample_count": len(matched_event_indices),
        "per_dimension_overlaps": per_dimension,
        "overlapping_samples": dedup_samples[:8],
        "rewrite_suggestion": rewrite_suggestion,
        "llm_cost": cost_session.summarize(include_calls=True),
    }
