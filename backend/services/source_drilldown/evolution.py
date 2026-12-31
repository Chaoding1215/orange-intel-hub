"""Steps 2-4 of Source Drill-Down: stance evolution analysis (LLM + heuristic)."""

from __future__ import annotations

import logging
from typing import Any

from backend.config_utils import normalize_terminology
from backend.core.context_loader import EvidenceCitationRegistry
from backend.core.task_runner import evaluate_degraded_fallback
from backend.services.source_drilldown.schemas import (
    EntityEvolutionLLMOutput,
    _bind_citations,
    _detect_polarity,
    _parse_iso_date,
    _shorten_phrase,
    build_citation_registry,
)

logger = logging.getLogger(__name__)


def analyze_entity_evolution(
    llm: Any,
    entity: dict[str, Any],
    *,
    topic_focus: str,
    evidence_registry: list[dict[str, Any]],
    lookback_days: int,
) -> dict[str, Any]:
    evidence_map = {e["evidence_id"]: e for e in evidence_registry}
    citation_reg = build_citation_registry(evidence_registry)
    hist_count = sum(1 for e in evidence_registry if not e.get("is_current_source"))
    has_gemini_key = bool(getattr(llm, "has_gemini_key", False))

    if has_gemini_key:
        try:
            return analyze_evolution_with_llm(
                llm,
                entity,
                topic_focus=topic_focus,
                evidence_registry=evidence_registry,
                evidence_map=evidence_map,
                citation_registry=citation_reg,
                hist_count=hist_count,
                lookback_days=lookback_days,
            )
        except Exception as exc:
            logger.warning(
                "LLM evolution analysis failed for entity '%s', using heuristic fallback: %s",
                entity["entity_name"],
                exc,
            )

    return analyze_evolution_heuristic(
        entity,
        topic_focus=topic_focus,
        evidence_registry=evidence_registry,
        evidence_map=evidence_map,
        citation_registry=citation_reg,
        hist_count=hist_count,
        lookback_days=lookback_days,
        has_gemini_key=has_gemini_key,
    )


def analyze_evolution_with_llm(
    llm: Any,
    entity: dict[str, Any],
    *,
    topic_focus: str,
    evidence_registry: list[dict[str, Any]],
    evidence_map: dict[str, dict[str, Any]],
    citation_registry: EvidenceCitationRegistry,
    hist_count: int,
    lookback_days: int,
) -> dict[str, Any]:
    system_instruction = (
        "你是 Orange 集团资深战略情报与舆情演进分析师。"
        "你将收到某个实体单位或自然人在当前活跃信源（E0）中的核心表态，以及过去一年追溯到的真实历史证据（E1..En）。\n"
        "必须严格遵循以下硬性规范：\n"
        "1. 100% 真实溯源：严禁输出任何 URL，严禁虚构不存在的日期或发言！所有时间线节点、里程碑、冲突对比和归因论据必须仅引用输入中存在的 evidence_ids（如 ['E1', 'E0']）。\n"
        "2. 术语规范：MasOrange 统一写作 Orange España，OBS 统一写作 Orange Business，Orange MEA 统一写作 OMEA。\n"
        "3. 演进判定标准：\n"
        "   - 如果历史证据数为 0（仅 E0），evolution_verdict 必须为 INSUFFICIENT_HISTORY。\n"
        "   - 如果过去一年同实体在同一话题上立场连贯、节奏递进，选 CONSISTENT_EVOLUTION，并重点充实 consistency_analysis（提炼 2–5 个关键里程碑和 3–6 个凝练的观点短语）。\n"
        "   - 如果过去一年同实体在同一话题上出现明显立场反转、目标下调/延期、口径矛盾或公开冲突，选 CONFLICT_OR_SHIFT，并重点充实 conflict_analysis（列明冲突对比点、判断观点变化的深层原因并提供有证据支撑的论据）。\n"
        "   - 如果总体主线延续但局部存在明显口径软化/收紧/分歧，选 MIXED_EVOLUTION，同时充实里程碑短语与冲突归因两部分。\n"
        "4. 所有输出内容使用严谨、精炼、可直接供高管审阅的简体中文。"
    )

    ev_lines: list[str] = []
    for ev in evidence_registry:
        tag = "【当前活跃信源锚点】" if ev.get("is_current_source") else f"【历史追溯:{ev['source_origin']}】"
        ev_lines.append(
            f"[{ev['evidence_id']}] {tag} 日期={ev.get('published_date') or '日期未明'} | 来源={ev['source_name']}\n"
            f"  标题: {ev['title']}\n"
            f"  摘要: {ev['snippet'][:450]}\n"
            f"  引句: {ev['quote'][:240]}"
        )

    prompt = (
        f"目标实体: {entity['entity_name']} ({entity['entity_type']} · {entity.get('role_or_title', '')})\n"
        f"聚焦话题: {topic_focus}\n"
        f"实体当前核心观点 (E0): {entity['core_stance']}\n"
        f"追溯时间窗口: 过去 {lookback_days} 天 | 已采集历史证据数: {hist_count} 条\n\n"
        "=== 真实溯源证据库（仅可引用以下 evidence_id）===\n"
        + "\n".join(ev_lines)
        + "\n\n请基于以上证据完成：\n"
        "1) 按时间从早到晚梳理 timeline（务必将 E0 作为最新锚点节点）及 timeline_overview；\n"
        "2) 判定 evolution_verdict、verdict_confidence 与 verdict_rationale；\n"
        "3) 若以一致性演进为主基调（或混合演进），输出 consistency_analysis（core_thread、milestones、key_viewpoint_phrases）；\n"
        "4) 若存在明显矛盾冲突/立场转向（或混合演进），输出 conflict_analysis（has_material_conflict、conflict_summary、prior_position、current_position、conflict_points、change_drivers 及论据）。"
    )

    raw = llm.generate_json(
        prompt,
        system_instruction=system_instruction,
        response_schema=EntityEvolutionLLMOutput,
        deep=True,
        temperature=0.2,
        purpose="drilldown_evolution",
    )
    parsed = EntityEvolutionLLMOutput.model_validate(raw)

    verdict = parsed.evolution_verdict
    if hist_count == 0:
        verdict = "INSUFFICIENT_HISTORY"

    timeline_out: list[dict[str, Any]] = []
    has_e0 = False
    for node in parsed.timeline:
        cites = _bind_citations(node.evidence_ids, evidence_map, citation_registry=citation_registry)
        if not cites:
            continue
        primary_cite = cites[0]
        is_cur = any(c["evidence_id"] == "E0" for c in cites)
        if is_cur:
            has_e0 = True
        resolved_date = _parse_iso_date(node.date) or primary_cite["published_date"] or "日期未明"
        timeline_out.append(
            {
                "date": resolved_date,
                "headline": normalize_terminology(node.headline).strip(),
                "stance_summary": normalize_terminology(node.stance_summary).strip(),
                "stance_tag": normalize_terminology(node.stance_tag).strip() or "阶段表态",
                "quote": normalize_terminology(
                    node.quote or evidence_map[primary_cite["evidence_id"]]["quote"]
                ).strip()[:320],
                "is_current_source": is_cur,
                "source_origin": primary_cite["source_origin"],
                "source_name": primary_cite["source_name"],
                "original_url": primary_cite["original_url"],
                "event_id": primary_cite["event_id"],
                "citations": cites,
            }
        )

    if not has_e0 and "E0" in evidence_map:
        e0 = evidence_map["E0"]
        timeline_out.append(
            {
                "date": e0["published_date"] or "当前",
                "headline": e0["title"],
                "stance_summary": entity["core_stance"],
                "stance_tag": "当前锚点",
                "quote": e0["quote"][:320],
                "is_current_source": True,
                "source_origin": "CURRENT_SOURCE",
                "source_name": e0["source_name"],
                "original_url": e0["original_url"],
                "event_id": e0["event_id"],
                "citations": _bind_citations(["E0"], evidence_map, citation_registry=citation_registry),
            }
        )

    timeline_out.sort(
        key=lambda x: (1 if x["is_current_source"] else 0, x["date"] if x["date"] != "日期未明" else "9999-99-99")
    )

    milestones_out = []
    for m in parsed.consistency_analysis.milestones[:6]:
        m_cites = _bind_citations(
            m.evidence_ids,
            evidence_map,
            fallback_id="E0",
            citation_registry=citation_registry,
        )
        milestones_out.append(
            {
                "date": _parse_iso_date(m.date) or (m_cites[0]["published_date"] if m_cites else ""),
                "milestone_title": normalize_terminology(m.milestone_title).strip(),
                "evolution_significance": normalize_terminology(m.evolution_significance).strip(),
                "viewpoint_phrase": normalize_terminology(m.viewpoint_phrase).strip(),
                "citations": m_cites,
            }
        )

    phrases_out = [
        normalize_terminology(p).strip()
        for p in parsed.consistency_analysis.key_viewpoint_phrases
        if str(p).strip()
    ][:8]

    conflict_points_out = [
        {
            "dimension": normalize_terminology(cp.dimension).strip(),
            "earlier_statement": normalize_terminology(cp.earlier_statement).strip(),
            "earlier_date": _parse_iso_date(cp.earlier_date) or cp.earlier_date,
            "later_statement": normalize_terminology(cp.later_statement).strip(),
            "later_date": _parse_iso_date(cp.later_date) or cp.later_date,
            "shift_type": cp.shift_type,
            "earlier_citations": _bind_citations(
                cp.earlier_evidence_ids,
                evidence_map,
                citation_registry=citation_registry,
            ),
            "later_citations": _bind_citations(
                cp.later_evidence_ids,
                evidence_map,
                fallback_id="E0",
                citation_registry=citation_registry,
            ),
        }
        for cp in parsed.conflict_analysis.conflict_points[:5]
    ]

    drivers_out = [
        {
            "driver_category": normalize_terminology(dr.driver_category).strip(),
            "reason": normalize_terminology(dr.reason).strip(),
            "supporting_arguments": [
                normalize_terminology(a).strip() for a in dr.supporting_arguments if str(a).strip()
            ][:5],
            "citations": _bind_citations(
                dr.evidence_ids,
                evidence_map,
                fallback_id="E0",
                citation_registry=citation_registry,
            ),
        }
        for dr in parsed.conflict_analysis.change_drivers[:5]
    ]

    has_conflict = bool(
        parsed.conflict_analysis.has_material_conflict
        or verdict in ("CONFLICT_OR_SHIFT", "MIXED_EVOLUTION")
        or conflict_points_out
    )
    if verdict == "INSUFFICIENT_HISTORY":
        has_conflict = False

    return {
        "entity_name": entity["entity_name"],
        "entity_aliases": entity.get("entity_aliases") or [entity["entity_name"]],
        "entity_type": entity["entity_type"],
        "role_or_title": entity.get("role_or_title", ""),
        "core_stance": entity["core_stance"],
        "stance_polarity": entity.get("stance_polarity", "NEUTRAL"),
        "timeline_overview": normalize_terminology(parsed.timeline_overview).strip(),
        "evolution_verdict": verdict,
        "verdict_confidence": round(float(parsed.verdict_confidence), 2),
        "verdict_rationale": normalize_terminology(parsed.verdict_rationale).strip(),
        "timeline": timeline_out,
        "consistency_analysis": {
            "core_thread": normalize_terminology(parsed.consistency_analysis.core_thread).strip(),
            "milestones": milestones_out,
            "key_viewpoint_phrases": phrases_out,
        },
        "conflict_analysis": {
            "has_material_conflict": has_conflict,
            "conflict_summary": normalize_terminology(parsed.conflict_analysis.conflict_summary).strip(),
            "prior_position": normalize_terminology(parsed.conflict_analysis.prior_position).strip(),
            "current_position": normalize_terminology(parsed.conflict_analysis.current_position).strip(),
            "conflict_points": conflict_points_out,
            "change_drivers": drivers_out,
        },
        "evidence_stats": {
            "total": len(evidence_registry),
            "archive_count": sum(1 for e in evidence_registry if e["source_origin"] == "ARCHIVE"),
            "web_trace_count": sum(1 for e in evidence_registry if e["source_origin"] == "WEB_TRACE"),
        },
        "evidence_registry": evidence_registry,
        "analysis_mode": "llm",
        "degraded_fallback": False,
    }


def analyze_evolution_heuristic(
    entity: dict[str, Any],
    *,
    topic_focus: str,
    evidence_registry: list[dict[str, Any]],
    evidence_map: dict[str, dict[str, Any]],
    citation_registry: EvidenceCitationRegistry,
    hist_count: int,
    lookback_days: int,
    has_gemini_key: bool = False,
) -> dict[str, Any]:
    """Deterministic offline/fallback stance evolution analyzer grounded 100% in real evidence."""
    ordered = sorted(
        evidence_registry,
        key=lambda e: (1 if e.get("is_current_source") else 0, e.get("published_date") or "9999-99-99"),
    )

    timeline_out: list[dict[str, Any]] = []
    polarities: list[tuple[dict[str, Any], str]] = []
    for ev in ordered:
        pol = _detect_polarity(f"{ev.get('title', '')} {ev.get('snippet', '')} {ev.get('quote', '')}")
        polarities.append((ev, pol))
        tag_map = {
            "SUPPORTIVE": "积极推进",
            "CAUTIOUS": "审慎提示",
            "CRITICAL": "质疑 / 警示",
            "MIXED": "平衡表态",
            "NEUTRAL": "事实通报",
        }
        tag = "当前锚点" if ev.get("is_current_source") else tag_map.get(pol, "阶段表态")
        summary = (
            entity["core_stance"]
            if ev.get("is_current_source")
            else (ev.get("snippet") or ev.get("title") or "")[:220]
        )
        timeline_out.append(
            {
                "date": ev.get("published_date") or "日期未明",
                "headline": ev.get("title") or "",
                "stance_summary": summary,
                "stance_tag": tag,
                "quote": (ev.get("quote") or "")[:300],
                "is_current_source": bool(ev.get("is_current_source")),
                "source_origin": ev["source_origin"],
                "source_name": ev["source_name"],
                "original_url": ev["original_url"],
                "event_id": ev.get("event_id"),
                "citations": _bind_citations(
                    [ev["evidence_id"]],
                    evidence_map,
                    citation_registry=citation_registry,
                ),
            }
        )

    cur_pol = polarities[-1][1] if polarities else "NEUTRAL"
    hist_pols = [p for ev, p in polarities if not ev.get("is_current_source")]

    has_pos_hist = any(p == "SUPPORTIVE" for p in hist_pols)
    has_neg_hist = any(p in ("CRITICAL", "CAUTIOUS") for p in hist_pols)
    cur_is_neg = cur_pol in ("CRITICAL", "CAUTIOUS")
    cur_is_pos = cur_pol == "SUPPORTIVE"

    if hist_count == 0:
        verdict = "INSUFFICIENT_HISTORY"
        confidence = 0.55
        rationale = (
            f"过去 {lookback_days} 天内未在本地归档或已启用检索源中发现 {entity['entity_name']} "
            f"针对「{topic_focus}」的其它历史独立记录，当前仅保留本活跃信源作为基线锚点。"
        )
    elif (has_pos_hist and cur_is_neg) or (has_neg_hist and cur_is_pos):
        verdict = "CONFLICT_OR_SHIFT"
        confidence = 0.72
        rationale = (
            f"对比过去 {lookback_days} 天的 {hist_count} 条历史溯源记录与当前锚点，"
            f"{entity['entity_name']}在「{topic_focus}」上的表态倾向出现明显分化（历史倾向与当前口径存在张力）。"
        )
    elif has_pos_hist and has_neg_hist:
        verdict = "MIXED_EVOLUTION"
        confidence = 0.68
        rationale = (
            f"过去 {lookback_days} 天内 {entity['entity_name']} 在「{topic_focus}」上总体保持持续发声，"
            "但不同时间节点兼有推进承诺与风险警示，呈总体延续、局部口径分化态势。"
        )
    else:
        verdict = "CONSISTENT_EVOLUTION"
        confidence = 0.78
        rationale = (
            f"过去 {lookback_days} 天共追溯到 {hist_count} 条同实体同话题历史记录，"
            f"{entity['entity_name']}的表态方向与当前活跃信源保持高度连贯，未见显著立场反转。"
        )

    date_span = ""
    valid_dates = [t["date"] for t in timeline_out if t["date"] and t["date"] != "日期未明"]
    if len(valid_dates) >= 2:
        date_span = f"从 {valid_dates[0]} 至 {valid_dates[-1]}，"
    elif len(valid_dates) == 1:
        date_span = f"截至 {valid_dates[0]}，"

    overview = (
        f"{date_span}{entity['entity_name']}围绕「{topic_focus}」共形成 {len(timeline_out)} 个可溯源观察节点"
        f"（含当前信源 1 条、历史归档 {sum(1 for e in evidence_registry if e['source_origin'] == 'ARCHIVE')} 条、"
        f"联网溯源 {sum(1 for e in evidence_registry if e['source_origin'] == 'WEB_TRACE')} 条）。"
        f"总体研判：{rationale}"
    )

    milestones_out: list[dict[str, Any]] = []
    phrases_out: list[str] = []
    if verdict in ("CONSISTENT_EVOLUTION", "MIXED_EVOLUTION", "INSUFFICIENT_HISTORY"):
        pick_nodes = timeline_out[:2] + ([timeline_out[-1]] if len(timeline_out) > 2 else [])
        seen_m: set[str] = set()
        for idx_m, node in enumerate(pick_nodes):
            key = f"{node['date']}::{node['headline']}"
            if key in seen_m:
                continue
            seen_m.add(key)
            phrase = _shorten_phrase(node["headline"] or node["stance_summary"], max_len=28)
            milestones_out.append(
                {
                    "date": node["date"],
                    "milestone_title": node["headline"][:64],
                    "evolution_significance": (
                        "当前最新落地/表态锚点，进一步固化核心方向。"
                        if node["is_current_source"]
                        else ("早期基线表态，确立议题关注框架。" if idx_m == 0 else "中期推进节点，延续既定路线。")
                    ),
                    "viewpoint_phrase": phrase,
                    "citations": node["citations"],
                }
            )
            if phrase and phrase not in phrases_out:
                phrases_out.append(phrase)

        extra_phrase = _shorten_phrase(entity["core_stance"], max_len=30)
        if extra_phrase and extra_phrase not in phrases_out:
            phrases_out.append(extra_phrase)

    has_conflict = verdict in ("CONFLICT_OR_SHIFT", "MIXED_EVOLUTION")
    conflict_points_out: list[dict[str, Any]] = []
    drivers_out: list[dict[str, Any]] = []
    prior_pos = ""
    current_pos = ""
    conflict_summary = "过去一年未检出显著矛盾冲突或立场反转。"

    if has_conflict and len(timeline_out) >= 2:
        earlier_node = timeline_out[0]
        for ev_item, pol in polarities[:-1]:
            if (cur_is_neg and pol == "SUPPORTIVE") or (cur_is_pos and pol in ("CRITICAL", "CAUTIOUS")):
                earlier_node = next((t for t in timeline_out if t["original_url"] == ev_item["original_url"]), earlier_node)
                break
        later_node = timeline_out[-1]
        prior_pos = f"{earlier_node['date']}：{earlier_node['headline']}（{earlier_node['stance_tag']}）"
        current_pos = f"{later_node['date']}：{later_node['headline']}（{later_node['stance_tag']}）"
        conflict_summary = (
            f"{entity['entity_name']}在「{topic_focus}」上的表态由早期「{earlier_node['stance_tag']}」"
            f"演变为当前「{later_node['stance_tag']}」，反映执行边界或风险口径发生阶段性调整。"
        )
        shift_type = "REVERSAL" if verdict == "CONFLICT_OR_SHIFT" else "SOFTENING"
        conflict_points_out.append(
            {
                "dimension": "表态口径与执行节奏",
                "earlier_statement": earlier_node["stance_summary"][:200],
                "earlier_date": earlier_node["date"],
                "later_statement": later_node["stance_summary"][:200],
                "later_date": later_node["date"],
                "shift_type": shift_type,
                "earlier_citations": earlier_node["citations"],
                "later_citations": later_node["citations"],
            }
        )
        drivers_out.append(
            {
                "driver_category": "落地约束与外部环境校准",
                "reason": (
                    f"从 {earlier_node['date']} 到 {later_node['date']}，随着监管要求、用户迁移成本或商业交付边界逐步显性化，"
                    f"{entity['entity_name']}对「{topic_focus}」的表述相应调整以平衡推进目标与执行风险。"
                ),
                "supporting_arguments": [
                    f"早期依据（{earlier_node['date']} · {earlier_node['source_name']}）：{_shorten_phrase(earlier_node['stance_summary'], 70)}",
                    f"近期依据（{later_node['date']} · {later_node['source_name']}）：{_shorten_phrase(later_node['stance_summary'], 70)}",
                ],
                "citations": (earlier_node["citations"][:1] + later_node["citations"][:1]),
            }
        )

    return {
        "entity_name": entity["entity_name"],
        "entity_aliases": entity.get("entity_aliases") or [entity["entity_name"]],
        "entity_type": entity["entity_type"],
        "role_or_title": entity.get("role_or_title", ""),
        "core_stance": entity["core_stance"],
        "stance_polarity": entity.get("stance_polarity", "NEUTRAL"),
        "timeline_overview": overview,
        "evolution_verdict": verdict,
        "verdict_confidence": confidence,
        "verdict_rationale": rationale,
        "timeline": timeline_out,
        "consistency_analysis": {
            "core_thread": f"{entity['entity_name']}围绕「{topic_focus}」保持持续关注与表态演进。" if milestones_out else "",
            "milestones": milestones_out,
            "key_viewpoint_phrases": phrases_out[:6],
        },
        "conflict_analysis": {
            "has_material_conflict": has_conflict,
            "conflict_summary": conflict_summary,
            "prior_position": prior_pos,
            "current_position": current_pos,
            "conflict_points": conflict_points_out,
            "change_drivers": drivers_out,
        },
        "evidence_stats": {
            "total": len(evidence_registry),
            "archive_count": sum(1 for e in evidence_registry if e["source_origin"] == "ARCHIVE"),
            "web_trace_count": sum(1 for e in evidence_registry if e["source_origin"] == "WEB_TRACE"),
        },
        "evidence_registry": evidence_registry,
        "analysis_mode": "heuristic",
        "degraded_fallback": evaluate_degraded_fallback(has_gemini_key=has_gemini_key, used_llm=False),
    }
