"""Step 1 of Source Drill-Down: target context loading & entity extraction."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from backend.config_utils import normalize_terminology
from backend.core.context_loader import EventContextLoader, strip_snapshot_boilerplate
from backend.core.task_runner import evaluate_degraded_fallback
from backend.services.source_drilldown.schemas import (
    EntityExtractionLLMOutput,
    _detect_polarity,
    _expand_entity_aliases,
    _extract_topic_keywords,
    _parse_iso_date,
)

logger = logging.getLogger(__name__)


def load_target_context(
    archive: Any,
    context_loader: EventContextLoader,
    event_id: str,
    source_id: str | None = None,
) -> dict[str, Any]:
    """Load target event & cleaned source snapshots via shared EventContextLoader."""
    loaded_map = context_loader.load_events_by_ids([event_id], include_archived=True)
    event = loaded_map.get(event_id)
    if not event:
        event = archive.find_event_by_id(event_id)
    if not event:
        raise LookupError(f"Event '{event_id}' not found in active feed or archive.")

    default_channel = archive.taxonomy_registry.default_channel_code
    sources = list(event.get("sources") or [])
    if not sources:
        sources = [
            {
                "source_id": (event.get("source_ids") or ["src_primary"])[0],
                "source_name": event.get("source_name") or "Source",
                "source_channel": event.get("source_channel") or default_channel,
                "original_url": event.get("original_url") or "",
                "published_at": event.get("published_at") or event.get("published_date") or "",
                "snapshot_path": event.get("snapshot_path") or "",
                "evidence_quote": event.get("evidence_quote") or "",
                "role": "PRIMARY",
            }
        ]

    selected_source: dict[str, Any] | None = None
    if source_id:
        for src in sources:
            if str(src.get("source_id") or "") == source_id:
                selected_source = src
                break
        if selected_source is None:
            raise LookupError(f"Source '{source_id}' not found in event '{event_id}'.")

    snapshot_chunks: list[str] = []
    target_sources = [selected_source] if selected_source else sources[:2]
    for src in target_sources:
        snap_rel = str(src.get("snapshot_path") or "").strip()
        if snap_rel:
            raw_snap = archive.read_snapshot_text(snap_rel)
            cleaned = strip_snapshot_boilerplate(raw_snap or "")
            if cleaned:
                snapshot_chunks.append(
                    f"### Source Snapshot ({src.get('source_name', 'Source')})\n{cleaned[:4500]}"
                )
    if not snapshot_chunks and event.get("snapshot_path"):
        raw_snap = archive.read_snapshot_text(str(event["snapshot_path"]))
        cleaned = strip_snapshot_boilerplate(raw_snap or "")
        if cleaned:
            snapshot_chunks.append(cleaned[:4500])

    primary_src = selected_source or sources[0]
    anchor_date = (
        _parse_iso_date(primary_src.get("published_at"))
        or _parse_iso_date(event.get("published_date"))
        or _parse_iso_date(event.get("published_at"))
        or datetime.now(timezone.utc).date().isoformat()
    )
    anchor_evidence = {
        "evidence_id": "E0",
        "source_origin": "CURRENT_SOURCE",
        "is_current_source": True,
        "event_id": event["event_id"],
        "source_id": primary_src.get("source_id"),
        "published_date": anchor_date,
        "title": normalize_terminology(str(event.get("title") or "")),
        "title_original": str(event.get("title_original") or ""),
        "source_name": str(primary_src.get("source_name") or event.get("source_name") or "Source"),
        "source_channel": str(primary_src.get("source_channel") or event.get("source_channel") or default_channel),
        "original_url": str(primary_src.get("original_url") or event.get("original_url") or ""),
        "snippet": normalize_terminology(
            " ".join(event.get("summary_points") or []) or str(event.get("summary") or "")
        )[:1200],
        "quote": str(
            primary_src.get("evidence_quote")
            or event.get("evidence_quote_zh")
            or event.get("evidence_quote")
            or ""
        )[:500],
    }

    return {
        "event": event,
        "sources": sources,
        "selected_source": selected_source,
        "primary_source": primary_src,
        "snapshot_text": "\n\n".join(snapshot_chunks)[:8000],
        "anchor_evidence": anchor_evidence,
        "anchor_date": anchor_date,
    }


def extract_entities_with_llm(
    ctx: dict[str, Any],
    llm: Any,
    *,
    topic_override: str | None,
    max_entities: int,
) -> dict[str, Any]:
    event = ctx["event"]
    primary_src = ctx["primary_source"]
    cleaned_topic = (topic_override or "").strip()
    topic_hint = f"\n用户指定的聚焦话题：{cleaned_topic}" if cleaned_topic else ""

    system_instruction = (
        "你是 Orange 集团战略情报分析首席专家。"
        "请严格基于提供的活跃信源正文与元数据，识别其中最关键的实体单位（公司、监管机构、运营商、合作伙伴、研究机构）"
        "或自然人（高管、监管官员、分析师等），并提炼其在该信源中的核心共识或明确观点。\n"
        "硬性规则：\n"
        "1. 术语规范：MasOrange 统一写作 Orange España，OBS 统一写作 Orange Business，Orange MEA 统一写作 OMEA。\n"
        "2. entity_aliases 可保留历史曾用名或外文全称（如 MasOrange / Orange Spain），便于后续追溯过去一年历史发声。\n"
        "3. 严禁虚构信源中不存在的人物、观点或数据。\n"
        "4. search_queries 请输出 1–2 条适合检索过去一年同实体+同话题公开发声的高精准多语种（英语/法语/西班牙语/波兰语）搜索词。\n"
        "5. 所有中文分析字段必须使用专业、克制、信息密度高的简体中文。"
    )
    prompt = (
        f"目标活跃事件 ID: {event['event_id']}\n"
        f"发布日期: {ctx['anchor_date']}\n"
        f"核心板块: {event.get('primary_bu', 'GROUP')} | 维度: {', '.join(event.get('dimensions') or [])}\n"
        f"标题(中文): {event.get('title', '')}\n"
        f"原标题: {event.get('title_original', '')}\n"
        f"目标信源: {primary_src.get('source_name', '')} ({primary_src.get('source_channel', '')})\n"
        f"已有提取实体提示: {event.get('entities', {})}\n"
        "事件摘要要点:\n"
        + "\n".join(f"- {p}" for p in (event.get("summary_points") or [event.get("summary") or ""]))
        + f"\n战略意义: {event.get('strategic_significance', '')}\n"
        f"原文引句: {primary_src.get('evidence_quote') or event.get('evidence_quote', '')}\n"
        + (f"\n信源清洗正文节选:\n{ctx['snapshot_text'][:5000]}\n" if ctx["snapshot_text"] else "")
        + f"{topic_hint}\n\n"
        f"请输出最多 {max_entities} 个最核心的实体单位（ORGANIZATION）或自然人（PERSON），"
        "提炼本信源的核心共识（source_core_consensus）、核心议题（topic_focus）与多语种检索关键词（topic_keywords）。"
    )

    raw = llm.generate_json(
        prompt,
        system_instruction=system_instruction,
        response_schema=EntityExtractionLLMOutput,
        deep=False,
        temperature=0.15,
        purpose="drilldown_entities",
    )
    parsed = EntityExtractionLLMOutput.model_validate(raw)

    entities_out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in parsed.entities[:max_entities]:
        norm_name = normalize_terminology(item.entity_name).strip()
        if not norm_name or norm_name.lower() in seen_names:
            continue
        seen_names.add(norm_name.lower())
        aliases = _expand_entity_aliases(item.entity_name, item.entity_aliases)
        queries = [q.strip() for q in item.search_queries if str(q).strip()][:2]
        if not queries:
            kw_str = " ".join((parsed.topic_keywords or [])[:3])
            queries = [f'"{aliases[0]}" {kw_str}'.strip()]
        entities_out.append(
            {
                "entity_name": norm_name,
                "entity_aliases": aliases,
                "entity_type": item.entity_type,
                "role_or_title": normalize_terminology(item.role_or_title).strip(),
                "core_stance": normalize_terminology(item.core_stance).strip(),
                "stance_polarity": item.stance_polarity,
                "evidence_quote": normalize_terminology(
                    item.evidence_quote or ctx["anchor_evidence"]["quote"]
                ).strip()[:400],
                "search_queries": queries,
            }
        )

    topic_focus = normalize_terminology(
        (topic_override or "").strip() or parsed.topic_focus or event.get("title") or ""
    ).strip()
    topic_keywords = [k.strip() for k in parsed.topic_keywords if str(k).strip()][:8]
    if not topic_keywords:
        topic_keywords = _extract_topic_keywords(
            f"{topic_focus} {event.get('title_original', '')} {event.get('title', '')}"
        )

    return {
        "event_id": event["event_id"],
        "source_id": ctx["selected_source"]["source_id"] if ctx["selected_source"] else None,
        "source_name": primary_src.get("source_name") or event.get("source_name") or "Source",
        "original_url": primary_src.get("original_url") or event.get("original_url") or "",
        "published_date": ctx["anchor_date"],
        "event_title": normalize_terminology(str(event.get("title") or "")),
        "primary_bu": event.get("primary_bu", "GROUP"),
        "available_sources": [
            {
                "source_id": s.get("source_id"),
                "source_name": s.get("source_name"),
                "role": s.get("role", "PRIMARY"),
                "source_channel": s.get("source_channel"),
                "original_url": s.get("original_url"),
                "published_at": s.get("published_at"),
            }
            for s in ctx["sources"]
        ],
        "topic_focus": topic_focus,
        "topic_keywords": topic_keywords,
        "source_core_consensus": normalize_terminology(parsed.source_core_consensus).strip(),
        "entities": entities_out,
        "analysis_mode": "llm",
        "degraded_fallback": False,
    }


def _resolve_bu_anchor_entity(
    taxonomy_registry: Any,
    primary_bu: str,
    title_zh: str,
    title_orig: str,
) -> tuple[str, str]:
    bu_code = taxonomy_registry.normalize_bu(primary_bu)
    spec = taxonomy_registry.business_units.get(bu_code)
    if bu_code == "EUROPE" and ("espa" in title_zh.lower() or "masorange" in title_orig.lower()):
        return "Orange España", str((spec or {}).get("label_zh") or "欧洲核心业务板块")
    if isinstance(spec, dict):
        return str(spec.get("label_en") or f"Orange {bu_code}"), str(spec.get("label_zh") or bu_code)
    return "Orange Group", "集团主体"


def extract_entities_heuristic(
    ctx: dict[str, Any],
    taxonomy_registry: Any,
    *,
    topic_override: str | None,
    max_entities: int,
    has_gemini_key: bool = False,
) -> dict[str, Any]:
    event = ctx["event"]
    primary_src = ctx["primary_source"]
    raw_ents = event.get("entities") or {}

    title_zh = normalize_terminology(str(event.get("title") or "")).strip()
    title_orig = str(event.get("title_original") or "").strip()
    summary_points = [normalize_terminology(str(p)) for p in (event.get("summary_points") or []) if str(p).strip()]
    summary_text = summary_points[0] if summary_points else normalize_terminology(str(event.get("summary") or ""))
    sig_text = normalize_terminology(str(event.get("strategic_significance") or "")).strip()
    quote_text = normalize_terminology(
        str(primary_src.get("evidence_quote") or event.get("evidence_quote_zh") or event.get("evidence_quote") or "")
    ).strip()

    topic_focus = normalize_terminology((topic_override or "").strip() or title_zh).strip()
    topic_keywords = _extract_topic_keywords(f"{topic_override or ''} {title_orig} {title_zh}", limit=6)
    polarity = _detect_polarity(f"{title_zh} {summary_text} {quote_text}")

    candidates: list[tuple[str, str, str]] = []
    for person in raw_ents.get("executives") or []:
        candidates.append((str(person).strip(), "PERSON", "关键高管 / 自然人"))
    for reg in raw_ents.get("regulators") or []:
        candidates.append((str(reg).strip(), "ORGANIZATION", "监管机构 / 行业主管单位"))
    for partner in raw_ents.get("vendors_partners") or []:
        candidates.append((str(partner).strip(), "ORGANIZATION", "合作伙伴 / 生态厂商"))
    for comp in raw_ents.get("competitors") or []:
        candidates.append((str(comp).strip(), "ORGANIZATION", "同业竞争方 / 市场参与方"))

    bu_name, bu_role = _resolve_bu_anchor_entity(
        taxonomy_registry,
        str(event.get("primary_bu") or taxonomy_registry.default_bu),
        title_zh,
        title_orig,
    )
    candidates.append((bu_name, "ORGANIZATION", bu_role))

    entities_out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_name, ent_type, role in candidates:
        if not raw_name:
            continue
        norm_name = normalize_terminology(raw_name).strip()
        if not norm_name or norm_name.lower() in seen:
            continue
        seen.add(norm_name.lower())
        aliases = _expand_entity_aliases(raw_name)
        kw_part = " ".join(topic_keywords[:3])
        q1 = f'"{aliases[0]}" {kw_part}'.strip()
        queries = [q1]
        if len(aliases) > 1 and aliases[1].lower() != aliases[0].lower():
            queries.append(f'"{aliases[1]}" {kw_part}'.strip())
        core_stance = (
            f"围绕「{topic_focus}」，{norm_name}在当前信源中体现的核心观点/立场：{summary_text[:180]}"
            if summary_text
            else f"{norm_name}在当前信源中就「{topic_focus}」发声。"
        )
        entities_out.append(
            {
                "entity_name": norm_name,
                "entity_aliases": aliases,
                "entity_type": ent_type,
                "role_or_title": role,
                "core_stance": core_stance,
                "stance_polarity": polarity,
                "evidence_quote": quote_text[:350],
                "search_queries": queries,
            }
        )
        if len(entities_out) >= max_entities:
            break

    consensus = sig_text or summary_text or title_zh

    return {
        "event_id": event["event_id"],
        "source_id": ctx["selected_source"]["source_id"] if ctx["selected_source"] else None,
        "source_name": primary_src.get("source_name") or event.get("source_name") or "Source",
        "original_url": primary_src.get("original_url") or event.get("original_url") or "",
        "published_date": ctx["anchor_date"],
        "event_title": title_zh,
        "primary_bu": event.get("primary_bu", taxonomy_registry.default_bu),
        "available_sources": [
            {
                "source_id": s.get("source_id"),
                "source_name": s.get("source_name"),
                "role": s.get("role", "PRIMARY"),
                "source_channel": s.get("source_channel"),
                "original_url": s.get("original_url"),
                "published_at": s.get("published_at"),
            }
            for s in ctx["sources"]
        ],
        "topic_focus": topic_focus,
        "topic_keywords": topic_keywords,
        "source_core_consensus": consensus[:450],
        "entities": entities_out,
        "analysis_mode": "heuristic",
        "degraded_fallback": evaluate_degraded_fallback(has_gemini_key=has_gemini_key, used_llm=False),
    }
