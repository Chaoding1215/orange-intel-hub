"""1-to-N active-window watchlist clustering service."""

from __future__ import annotations

import logging
import re
from typing import Any

import numpy as np

from backend.archive_engine import _cosine_similarities
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger(__name__)

_GENERIC_CLUSTER_TERMS = {
    "orange", "orange group", "orange france", "orange business", "group",
    "telecom", "telecommunications", "mobile", "network", "france", "europe", "africa",
    "2025", "2026", "2027", "2028", "2029", "2030",
    "news", "press", "release", "announces", "announced", "launches", "launch", "report",
    "集团", "发布", "宣布", "合作", "公司", "业务", "发展", "市场", "网络",
}


def _tokenize_keywords(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{2,}", text.lower()))


def _extract_event_specific_entities(ev: dict[str, Any]) -> list[str]:
    ents = ev.get("entities") or {}
    out: list[str] = []
    for k in ("executives", "vendors_partners", "regulators", "competitors"):
        for val in ents.get(k) or []:
            s = str(val or "").strip()
            if s and s.lower() not in _GENERIC_CLUSTER_TERMS and len(s) >= 2:
                out.append(s)
    return list(dict.fromkeys(out))


def discover_watchlist_cluster(
    *,
    active_events: list[dict[str, Any]],
    active_embs: np.ndarray,
    llm: Any,
    taxonomy_registry: TaxonomyRegistry | None = None,
    anchor_event_id: str | None = None,
    title: str = "",
    primary_bu: str = "GROUP",
    keywords: list[str] | None = None,
    max_matches: int = 15,
) -> dict[str, Any]:
    """Lightweight 1-to-N clustering over active 30-day events using embeddings + entity/keyword signals."""
    anchor_idx: int | None = None
    anchor_ev: dict[str, Any] | None = None
    if anchor_event_id:
        for i, ev in enumerate(active_events):
            if ev.get("event_id") == anchor_event_id:
                anchor_idx = i
                anchor_ev = ev
                break

    eff_title = (title or (anchor_ev.get("title") if anchor_ev else "") or "").strip()
    raw_bu = primary_bu or (anchor_ev.get("primary_bu") if anchor_ev else "") or "GROUP"
    eff_bu = taxonomy_registry.normalize_bu(raw_bu) if taxonomy_registry is not None else str(raw_bu).upper()

    user_kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    anchor_entities = _extract_event_specific_entities(anchor_ev) if anchor_ev else []
    specific_kws = [k for k in user_kws if k.lower() not in _GENERIC_CLUSTER_TERMS and len(k) >= 2]
    query_tokens = {
        t
        for t in _tokenize_keywords(f"{eff_title} {' '.join(specific_kws)} {' '.join(anchor_entities)}")
        if t not in _GENERIC_CLUSTER_TERMS and len(t) >= 2
    }

    query_vec: np.ndarray | None = None
    embedding_used = False
    has_aligned_embs = active_embs.size > 0 and active_embs.ndim == 2 and active_embs.shape[0] == len(active_events)

    if has_aligned_embs:
        if anchor_idx is not None:
            vec = active_embs[anchor_idx]
            if float(np.linalg.norm(vec)) > 1e-12:
                query_vec = vec
                embedding_used = True
        elif eff_title or user_kws:
            try:
                q_text = f"{eff_title}。{' '.join(user_kws[:6])}"
                vec = llm.embed_text(q_text)
                if vec.size == active_embs.shape[1] and float(np.linalg.norm(vec)) > 1e-12:
                    query_vec = vec
                    embedding_used = True
            except Exception as exc:
                logger.warning("Watchlist cluster preview embedding fallback: %s", exc)

    sims_arr: np.ndarray | None = None
    semantic_threshold = 0.76
    if embedding_used and query_vec is not None and has_aligned_embs:
        sims_arr = _cosine_similarities(query_vec, active_embs)
        other_sims = [float(sims_arr[i]) for i in range(len(active_events)) if i != anchor_idx]
        if len(other_sims) >= 5:
            bg_median = float(np.median(other_sims))
            semantic_threshold = max(0.72, min(0.84, bg_median + 0.135))
        else:
            semantic_threshold = 0.72

    matched: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for idx, ev in enumerate(active_events):
        eid = ev.get("event_id", "")
        is_anchor = anchor_idx is not None and idx == anchor_idx
        cos_sim = float(sims_arr[idx]) if sims_arr is not None else 0.0

        ev_entities = _extract_event_specific_entities(ev)
        ev_ent_lower = {e.lower(): e for e in ev_entities}
        shared_entities = [e for e in anchor_entities if e.lower() in ev_ent_lower]

        ev_hay = (
            f"{ev.get('title', '')} {ev.get('title_original', '')} {ev.get('summary', '')} "
            f"{' '.join(ev.get('summary_points') or [])} {' '.join(ev_entities)}"
        ).lower()
        kw_hits = [k for k in specific_kws if k.lower() in ev_hay]

        ev_tokens = {
            t
            for t in _tokenize_keywords(f"{ev.get('title', '')} {ev.get('title_original', '')} {' '.join(ev_entities)}")
            if t not in _GENERIC_CLUSTER_TERMS and len(t) >= 2
        }
        shared_tokens = query_tokens & ev_tokens
        token_jaccard = (len(shared_tokens) / max(1, len(query_tokens | ev_tokens))) if query_tokens else 0.0
        same_bu = ev.get("primary_bu") == eff_bu or eff_bu in (ev.get("related_bus") or [])

        reasons: list[str] = []
        if is_anchor:
            reasons.append("主锚点事件")
        if embedding_used and cos_sim >= semantic_threshold:
            reasons.append(f"语义高度相关 ({round(cos_sim * 100)}%)")
        elif embedding_used and cos_sim >= semantic_threshold - 0.06:
            reasons.append(f"语义相近 ({round(cos_sim * 100)}%)")
        if shared_entities:
            reasons.append(f"共现关键实体: {', '.join(shared_entities[:2])}")
        if kw_hits:
            reasons.append(f"命中关键词: {', '.join(kw_hits[:2])}")

        composite = (
            1.0
            if is_anchor
            else (
                (0.70 * cos_sim if embedding_used else 0.0)
                + min(0.22, len(shared_entities) * 0.11)
                + min(0.25, len(kw_hits) * 0.12)
                + min(0.18, token_jaccard * 0.45)
                + (0.03 if same_bu else 0.0)
            )
        )

        is_strong = False
        is_candidate = False
        if is_anchor:
            is_strong = True
        elif embedding_used:
            if cos_sim >= semantic_threshold:
                is_strong = True
            elif cos_sim >= semantic_threshold - 0.05 and (
                len(shared_entities) >= 1 or len(kw_hits) >= 1 or (same_bu and len(shared_tokens) >= 2)
            ):
                is_strong = True
            elif len(kw_hits) >= 2 and (same_bu or cos_sim >= semantic_threshold - 0.10):
                is_strong = True
            elif cos_sim >= semantic_threshold - 0.085 or (len(shared_entities) >= 1 and same_bu):
                is_candidate = True
        else:
            if len(kw_hits) >= 2 or (len(kw_hits) >= 1 and len(shared_entities) >= 1) or token_jaccard >= 0.30:
                is_strong = True
            elif len(kw_hits) >= 1 or (len(shared_entities) >= 1 and same_bu) or token_jaccard >= 0.18:
                is_candidate = True

        if not (is_strong or is_candidate):
            continue

        ev_sources = [
            str(s.get("source_name") or ev.get("source_name") or "").strip()
            for s in (ev.get("sources") or [{"source_name": ev.get("source_name", "")}])
            if str(s.get("source_name") or ev.get("source_name") or "").strip()
        ]
        item_payload = {
            "event_id": eid,
            "title": ev.get("title", ""),
            "published_date": ev.get("published_date", ""),
            "primary_bu": ev.get("primary_bu", "GROUP"),
            "importance": int(ev.get("importance", 3)),
            "source_name": ev.get("source_name", ""),
            "sources": list(dict.fromkeys(ev_sources)),
            "sources_count": len(ev.get("sources") or []) or 1,
            "is_anchor": is_anchor,
            "selected": is_strong,
            "similarity": round(cos_sim, 4),
            "similarity_pct": 100 if is_anchor else round(max(0.0, min(1.0, cos_sim if embedding_used else composite)) * 100),
            "score": round(composite, 4),
            "match_reasons": reasons or ["主题关联"],
        }
        if is_strong:
            matched.append(item_payload)
        else:
            candidates.append(item_payload)

    matched.sort(key=lambda x: (not x["is_anchor"], -x["score"], -x["importance"]))
    matched = matched[: max(1, max_matches)]
    candidates.sort(key=lambda x: (-x["score"], -x["importance"]))
    candidates = candidates[:5]

    matched_id_set = {m["event_id"] for m in matched}
    matched_events_full = [ev for ev in active_events if ev.get("event_id") in matched_id_set]

    kw_counts: dict[str, int] = {}
    for kw in specific_kws:
        kw_counts[kw] = kw_counts.get(kw, 0) + 3
    for ev in matched_events_full:
        for ent in _extract_event_specific_entities(ev):
            kw_counts[ent] = kw_counts.get(ent, 0) + 2

    suggested_keywords = [k for k, _ in sorted(kw_counts.items(), key=lambda x: (-x[1], len(x[0])))]
    if anchor_ev:
        orig_t = (anchor_ev.get("title_original") or "").strip()
        if orig_t and len(orig_t) <= 72 and orig_t not in suggested_keywords:
            suggested_keywords.insert(0, orig_t)
    suggested_keywords = list(dict.fromkeys(suggested_keywords))[:6]
    if not suggested_keywords and eff_title:
        suggested_keywords = [eff_title[:48]]

    all_sources: list[str] = []
    bus_seen: list[str] = []
    dates_seen: list[str] = []
    for m in matched:
        all_sources.extend(m["sources"])
        if m["primary_bu"] not in bus_seen:
            bus_seen.append(m["primary_bu"])
        if m["published_date"]:
            dates_seen.append(m["published_date"])

    unique_sources = list(dict.fromkeys(all_sources))
    dates_sorted = sorted(set(dates_seen))

    return {
        "anchor_event_id": anchor_event_id,
        "suggested_title": eff_title,
        "suggested_bu": eff_bu,
        "suggested_keywords": suggested_keywords,
        "embedding_used": embedding_used,
        "semantic_threshold": round(semantic_threshold, 3),
        "matched_events": matched,
        "candidate_events": candidates,
        "cluster_stats": {
            "matched_count": len(matched),
            "candidate_count": len(candidates),
            "unique_sources_count": len(unique_sources),
            "top_sources": unique_sources[:8],
            "bus": bus_seen or [eff_bu],
            "date_range": [dates_sorted[0], dates_sorted[-1]] if len(dates_sorted) >= 2 else dates_sorted,
        },
    }
