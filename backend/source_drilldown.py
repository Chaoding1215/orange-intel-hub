"""Targeted Active Source Drill-Down Engine.

4-Step Intelligence Workflow (Zero-DB, 100% Real-Source Grounded):
  1. Extract key organizations & natural persons from a specified active event / source
     and distill their core consensus / viewpoints.
  2. Trace the same entities' statements on the same topic over the past year (default 365d)
     across both archived local/cloud records and live web search, building a chronological
     timeline overview and judging consistency vs. conflict/shift.
  3. When consistent evolution is the main theme, distill key milestones & reusable viewpoint phrases.
  4. When material contradiction / stance shift exists, diagnose the drivers of change with
     grounded supporting arguments and 100% verified citations.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from backend.archive_engine import ArchiveEngine
from backend.config_utils import (
    Settings,
    load_settings,
    normalize_terminology,
    normalize_url,
    slugify,
)
from backend.llm_search_client import LLMSearchClient, SearchResult

logger = logging.getLogger(__name__)

DRILLDOWN_INDEX_REL = "analytics/drilldowns/index.json"

# Search aliases used to widen 1-year historical recall across terminology renames
ENTITY_HISTORICAL_ALIASES: dict[str, list[str]] = {
    "orange españa": ["MasOrange", "Orange Spain", "Orange España"],
    "masorange": ["MasOrange", "Orange España", "Orange Spain"],
    "orange business": ["Orange Business", "OBS", "Orange Business Services"],
    "omea": ["OMEA", "Orange MEA", "Orange Middle East and Africa"],
    "orange": ["Orange", "Orange Group"],
    "arcep": ["ARCEP", "Arcep"],
}

# Heuristic markers for offline/fallback stance shift & conflict detection
CONFLICT_NEGATIVE_MARKERS = (
    "delay", "delayed", "postpone", "suspend", "cancel", "halt", "withdraw",
    "warn", "warning", "alert", "critic", "dispute", "oppose", "reject", "fine",
    "concern", "risk", "abandon", "cut", "layoff", "downward", "slowdown",
    "推迟", "延期", "暂停", "取消", "警告", "质疑", "反对", "冲突", "分歧",
    "收缩", "下调", "裁员", "承压", "受阻", "放缓", "警报", "退出",
    "alerte", "retard", "critique", "risque", "suspension", "retraso", "alerta",
)

SUPPORTIVE_POSITIVE_MARKERS = (
    "accelerate", "expand", "launch", "confirm", "commit", "partner", "agree",
    "growth", "upgrade", "milestone", "deploy", "invest", "record", "strengthen",
    "加速", "扩张", "推出", "确认", "承诺", "合作", "签约", "增长", "升级",
    "部署", "投资", "强化", "推进", "领先", "完成",
    "accélère", "déploiement", "partenariat", "accord", "croissance", "mejora",
)

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "about", "have", "will", "more", "than", "their", "been", "were", "also",
    "orange", "group", "news", "press", "release", "report", "update", "2025",
    "2026", "2027", "com", "www", "http", "https", "html",
    "的", "了", "在", "与", "和", "对", "为", "将", "已", "并", "及", "其", "中",
    "关于", "通过", "推动", "宣布", "表示", "发布", "最新", "进展", "相关",
}


# ---------------------------------------------------------------------------
# Pydantic Schemas for Strict Structured LLM Output
# ---------------------------------------------------------------------------


class ExtractedEntitySchema(BaseModel):
    entity_name: str
    entity_aliases: list[str] = Field(default_factory=list)
    entity_type: Literal["ORGANIZATION", "PERSON"] = "ORGANIZATION"
    role_or_title: str = ""
    core_stance: str
    stance_polarity: Literal["SUPPORTIVE", "CAUTIOUS", "CRITICAL", "NEUTRAL", "MIXED"] = "NEUTRAL"
    evidence_quote: str = ""
    search_queries: list[str] = Field(default_factory=list)


class EntityExtractionLLMOutput(BaseModel):
    topic_focus: str
    topic_keywords: list[str] = Field(default_factory=list)
    source_core_consensus: str
    entities: list[ExtractedEntitySchema] = Field(default_factory=list)


class TimelineEntryLLM(BaseModel):
    date: str
    headline: str
    stance_summary: str
    stance_tag: str = "阶段表态"
    quote: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


class MilestoneLLM(BaseModel):
    date: str
    milestone_title: str
    evolution_significance: str
    viewpoint_phrase: str
    evidence_ids: list[str] = Field(default_factory=list)


class ConsistencyAnalysisLLM(BaseModel):
    core_thread: str = ""
    milestones: list[MilestoneLLM] = Field(default_factory=list)
    key_viewpoint_phrases: list[str] = Field(default_factory=list)


class ConflictPointLLM(BaseModel):
    dimension: str
    earlier_statement: str
    earlier_date: str = ""
    later_statement: str
    later_date: str = ""
    shift_type: Literal["REVERSAL", "SOFTENING", "ESCALATION", "SCOPE_CHANGE"] = "SCOPE_CHANGE"
    earlier_evidence_ids: list[str] = Field(default_factory=list)
    later_evidence_ids: list[str] = Field(default_factory=list)


class ChangeDriverLLM(BaseModel):
    driver_category: str
    reason: str
    supporting_arguments: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class ConflictAnalysisLLM(BaseModel):
    has_material_conflict: bool = False
    conflict_summary: str = ""
    prior_position: str = ""
    current_position: str = ""
    conflict_points: list[ConflictPointLLM] = Field(default_factory=list)
    change_drivers: list[ChangeDriverLLM] = Field(default_factory=list)


class EntityEvolutionLLMOutput(BaseModel):
    timeline_overview: str
    evolution_verdict: Literal[
        "CONSISTENT_EVOLUTION",
        "CONFLICT_OR_SHIFT",
        "MIXED_EVOLUTION",
        "INSUFFICIENT_HISTORY",
    ]
    verdict_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    verdict_rationale: str
    timeline: list[TimelineEntryLLM] = Field(default_factory=list)
    consistency_analysis: ConsistencyAnalysisLLM = Field(default_factory=ConsistencyAnalysisLLM)
    conflict_analysis: ConflictAnalysisLLM = Field(default_factory=ConflictAnalysisLLM)


# ---------------------------------------------------------------------------
# Date, Text, and Evidence Grounding Helpers
# ---------------------------------------------------------------------------


def _parse_iso_date(raw: str | None) -> str:
    """Parse ISO / RFC2822 / partial date string into YYYY-MM-DD (or '' if unparseable)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m_ym = re.search(r"(\d{4})-(\d{2})", text)
    if m_ym:
        return f"{m_ym.group(1)}-{m_ym.group(2)}-01"
    m_zh = re.search(r"(\d{4})年(\d{1,2})月(?:(\d{1,2})日)?", text)
    if m_zh:
        y, mo, d = int(m_zh.group(1)), int(m_zh.group(2)), int(m_zh.group(3) or 1)
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    try:
        dt = parsedate_to_datetime(text)
        return dt.date().isoformat()
    except Exception:
        pass
    m_month_en = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
        r"\s+(?:(\d{1,2}),?\s+)?(20\d{2})\b",
        text,
        re.IGNORECASE,
    )
    if m_month_en:
        month_names = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        mo = month_names.get(m_month_en.group(1)[:3].lower(), 1)
        d = int(m_month_en.group(2) or 1)
        y = int(m_month_en.group(3))
        if 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return ""


def _extract_topic_keywords(text: str, limit: int = 8) -> list[str]:
    raw = str(text or "")
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-/+]{1,28}|[\u4e00-\u9fff]{2,8}", raw)
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower().strip("-/")
        if len(low) < 2 or low in STOPWORDS or low.isdigit():
            continue
        if low not in seen:
            seen.add(low)
            out.append(tok.strip("-/"))
        if len(out) >= limit:
            break
    return out


def _expand_entity_aliases(entity_name: str, extra_aliases: list[str] | None = None) -> list[str]:
    norm_name = normalize_terminology(entity_name).strip()
    candidates: list[str] = [norm_name, entity_name.strip()]
    for alias in extra_aliases or []:
        if str(alias or "").strip():
            candidates.append(str(alias).strip())
    for key, vals in ENTITY_HISTORICAL_ALIASES.items():
        if key in norm_name.lower() or key in entity_name.lower():
            candidates.extend(vals)
    dedup: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        low = c.lower()
        if c and low not in seen:
            seen.add(low)
            dedup.append(c)
    return dedup


def _detect_polarity(text: str) -> str:
    low = str(text or "").lower()
    neg = sum(1 for m in CONFLICT_NEGATIVE_MARKERS if m in low)
    pos = sum(1 for m in SUPPORTIVE_POSITIVE_MARKERS if m in low)
    if neg >= 2 and pos >= 2:
        return "MIXED"
    if neg > pos and neg >= 1:
        return "CAUTIOUS" if neg == 1 else "CRITICAL"
    if pos > neg and pos >= 1:
        return "SUPPORTIVE"
    return "NEUTRAL"


def _shorten_phrase(text: str, max_len: int = 34) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip(" ：:；;。，,、\"“”'")
    cleaned = re.sub(r"^(?:核心事实与量化数据|背后动因与关键参与方|执行节奏或边界条件)[：:]\s*", "", cleaned)
    if len(cleaned) <= max_len:
        return cleaned
    for sep in ("。", "；", "，", ",", ";"):
        idx = cleaned.find(sep)
        if 8 <= idx <= max_len:
            return cleaned[:idx].strip()
    return cleaned[: max_len - 1].rstrip() + "…"


def _bind_citations(
    evidence_ids: list[str],
    evidence_map: dict[str, dict[str, Any]],
    fallback_id: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministically resolve LLM evidence_ids to 100% verified source citations (zero fabricated URLs)."""
    citations: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    ids_to_use = [str(x).strip().upper() for x in (evidence_ids or []) if str(x).strip()]
    if not ids_to_use and fallback_id and fallback_id in evidence_map:
        ids_to_use = [fallback_id]
    for eid in ids_to_use:
        if eid in seen_ids or eid not in evidence_map:
            continue
        seen_ids.add(eid)
        ev = evidence_map[eid]
        citations.append(
            {
                "evidence_id": eid,
                "source_origin": ev["source_origin"],
                "published_date": ev.get("published_date") or "",
                "source_name": ev.get("source_name") or "Source",
                "title": ev.get("title") or "",
                "original_url": ev.get("original_url") or "",
                "event_id": ev.get("event_id"),
            }
        )
    return citations


# ---------------------------------------------------------------------------
# Main Source Drill-Down Engine
# ---------------------------------------------------------------------------


class SourceDrilldownEngine:
    """Targeted active-source entity extraction & 1-year stance evolution engine."""

    def __init__(
        self,
        settings: Settings | None = None,
        archive: ArchiveEngine | None = None,
        llm: LLMSearchClient | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.archive = archive or ArchiveEngine(self.settings)
        self.llm = llm or LLMSearchClient(self.settings)

    # -----------------------------------------------------------------------
    # Context Assembly from Active Event / Specific Source
    # -----------------------------------------------------------------------

    def _load_target_context(
        self,
        event_id: str,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        event = self.archive.find_event_by_id(event_id)
        if not event:
            raise LookupError(f"Event '{event_id}' not found in active feed or archive.")

        sources = list(event.get("sources") or [])
        if not sources:
            sources = [
                {
                    "source_id": (event.get("source_ids") or ["src_primary"])[0],
                    "source_name": event.get("source_name") or "Source",
                    "source_channel": event.get("source_channel") or "MAINSTREAM_MEDIA",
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
                snap_text = self.archive.read_snapshot_text(snap_rel)
                if snap_text:
                    snapshot_chunks.append(
                        f"### Source Snapshot ({src.get('source_name', 'Source')})\n{snap_text[:4500]}"
                    )
        if not snapshot_chunks and event.get("snapshot_path"):
            snap_text = self.archive.read_snapshot_text(str(event["snapshot_path"]))
            if snap_text:
                snapshot_chunks.append(snap_text[:4500])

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

    # -----------------------------------------------------------------------
    # Step 1: Extract Key Organizations / Persons & Core Consensus
    # -----------------------------------------------------------------------

    def extract_source_entities(
        self,
        event_id: str,
        *,
        source_id: str | None = None,
        topic_override: str | None = None,
        max_entities: int = 4,
    ) -> dict[str, Any]:
        """Step 1: Identify key entities (organizations/persons) and distill core consensus."""
        ctx = self._load_target_context(event_id, source_id=source_id)
        event = ctx["event"]
        primary_src = ctx["primary_source"]
        max_entities = max(1, min(6, int(max_entities)))

        if self.llm.has_gemini_key:
            try:
                extracted = self._extract_entities_with_llm(ctx, topic_override=topic_override, max_entities=max_entities)
                if extracted.get("entities"):
                    return extracted
            except Exception as exc:
                logger.warning("LLM entity extraction failed for %s, falling back to deterministic extractor: %s", event_id, exc)

        return self._extract_entities_heuristic(ctx, topic_override=topic_override, max_entities=max_entities)

    def _extract_entities_with_llm(
        self,
        ctx: dict[str, Any],
        *,
        topic_override: str | None,
        max_entities: int,
    ) -> dict[str, Any]:
        event = ctx["event"]
        primary_src = ctx["primary_source"]
        topic_hint = f"\n用户指定的聚焦话题：{topic_override.strip()}" if (topic_override or "").strip() else ""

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
            f"事件摘要要点:\n"
            + "\n".join(f"- {p}" for p in (event.get("summary_points") or [event.get("summary") or ""]))
            + f"\n战略意义: {event.get('strategic_significance', '')}\n"
            f"原文引句: {primary_src.get('evidence_quote') or event.get('evidence_quote', '')}\n"
            + (f"\n信源清洗正文节选:\n{ctx['snapshot_text'][:5000]}\n" if ctx["snapshot_text"] else "")
            + f"{topic_hint}\n\n"
            f"请输出最多 {max_entities} 个最核心的实体单位（ORGANIZATION）或自然人（PERSON），"
            f"提炼本信源的核心共识（source_core_consensus）、核心议题（topic_focus）与多语种检索关键词（topic_keywords）。"
        )

        raw = self.llm.generate_json(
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
        }

    def _extract_entities_heuristic(
        self,
        ctx: dict[str, Any],
        *,
        topic_override: str | None,
        max_entities: int,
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

        # Add Orange BU anchor entity when explicit entity slots are sparse
        bu_entity_map = {
            "GROUP": ("Orange Group", "集团主体"),
            "FRANCE": ("Orange France", "法国核心业务板块"),
            "EUROPE": ("Orange España" if "espa" in title_zh.lower() or "masorange" in title_orig.lower() else "Orange Europe", "欧洲核心业务板块"),
            "OMEA": ("OMEA", "中东与非洲业务板块"),
            "OB": ("Orange Business", "企业级 ICT 业务板块"),
        }
        bu_name, bu_role = bu_entity_map.get(str(event.get("primary_bu") or "GROUP"), ("Orange Group", "集团主体"))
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
            "source_core_consensus": consensus[:450],
            "entities": entities_out,
            "analysis_mode": "heuristic",
        }

    # -----------------------------------------------------------------------
    # Step 2 (Evidence Gathering): 1-Year Archive + Live Web Tracing
    # -----------------------------------------------------------------------

    def _trace_entity_history(
        self,
        entity: dict[str, Any],
        *,
        topic_keywords: list[str],
        ctx: dict[str, Any],
        lookback_days: int = 365,
        enable_web_trace: bool = True,
    ) -> list[dict[str, Any]]:
        """Gather verified 1-year historical statements for one entity (Archive + Live Web)."""
        anchor_ev = dict(ctx["anchor_evidence"])
        current_event_id = ctx["event"]["event_id"]
        anchor_dt = date.fromisoformat(ctx["anchor_date"])
        cutoff_dt = anchor_dt - timedelta(days=max(30, int(lookback_days)))

        aliases = [a.lower() for a in (entity.get("entity_aliases") or [entity["entity_name"]]) if str(a).strip()]
        kw_lowers = [k.lower() for k in (topic_keywords or []) if len(str(k).strip()) >= 2]

        seen_urls: set[str] = set()
        anchor_url_norm = normalize_url(anchor_ev.get("original_url") or "")
        if anchor_url_norm:
            seen_urls.add(anchor_url_norm)

        historical: list[dict[str, Any]] = []

        # 2A. Scan local / cloud archive months within [cutoff_dt, anchor_dt]
        cutoff_ym = cutoff_dt.strftime("%Y-%m")
        anchor_ym = anchor_dt.strftime("%Y-%m")
        for ym in self.archive.list_archive_months():
            if ym < cutoff_ym or ym > anchor_ym:
                continue
            for rec in self.archive.read_month_events(ym):
                if rec.get("event_id") == current_event_id:
                    continue
                pub_date = _parse_iso_date(rec.get("published_date") or rec.get("published_at"))
                if pub_date:
                    try:
                        d_val = date.fromisoformat(pub_date)
                        if d_val < cutoff_dt or d_val > anchor_dt:
                            continue
                    except ValueError:
                        pass

                ents = rec.get("entities") or {}
                ent_blob = " ".join(
                    [
                        *(ents.get("executives") or []),
                        *(ents.get("vendors_partners") or []),
                        *(ents.get("regulators") or []),
                        *(ents.get("competitors") or []),
                    ]
                )
                hay = " ".join(
                    [
                        str(rec.get("title") or ""),
                        str(rec.get("title_original") or ""),
                        str(rec.get("summary") or ""),
                        " ".join(rec.get("summary_points") or []),
                        str(rec.get("evidence_quote") or ""),
                        str(rec.get("evidence_quote_zh") or ""),
                        ent_blob,
                    ]
                ).lower()

                entity_hit = any(alias in hay for alias in aliases)
                if not entity_hit:
                    continue

                kw_hits = sum(1 for kw in kw_lowers if kw in hay)
                same_bu = rec.get("primary_bu") == ctx["event"].get("primary_bu")
                same_dim = bool(set(rec.get("dimensions") or []) & set(ctx["event"].get("dimensions") or []))
                # Require topic overlap OR same BU + same dimension for high precision
                if kw_lowers and kw_hits == 0 and not (same_bu and same_dim):
                    continue

                rec_url = str(rec.get("original_url") or "")
                rec_url_norm = normalize_url(rec_url)
                if rec_url_norm and rec_url_norm in seen_urls:
                    continue
                if rec_url_norm:
                    seen_urls.add(rec_url_norm)

                historical.append(
                    {
                        "source_origin": "ARCHIVE",
                        "is_current_source": False,
                        "event_id": rec.get("event_id"),
                        "published_date": pub_date or f"{ym}-01",
                        "title": normalize_terminology(str(rec.get("title") or "")),
                        "title_original": str(rec.get("title_original") or ""),
                        "source_name": str(rec.get("source_name") or "Archive"),
                        "original_url": rec_url,
                        "snippet": normalize_terminology(
                            " ".join(rec.get("summary_points") or []) or str(rec.get("summary") or "")
                        )[:900],
                        "quote": normalize_terminology(
                            str(rec.get("evidence_quote_zh") or rec.get("evidence_quote") or "")
                        )[:350],
                        "relevance_score": kw_hits * 2 + (1 if same_bu else 0) + (1 if same_dim else 0),
                    }
                )

        # 2B. Live web historical trace (past lookback_days)
        allow_ui_grounding = bool(getattr(self.settings, "interactive_allow_gemini_grounding", True))
        try:
            from backend.budget_manager import BudgetManager

            _bm = BudgetManager(self.settings, storage=self.archive.storage, archive=self.archive, llm_client=self.llm)
            _bp = (_bm.load_policy(force_reload=False).get("batch_policy") or {})
            if "interactive_allow_gemini_grounding" in _bp:
                allow_ui_grounding = bool(_bp["interactive_allow_gemini_grounding"])
        except Exception:
            pass
        can_web_search = bool(
            enable_web_trace
            and (
                (self.llm.has_gemini_key and allow_ui_grounding)
                or bool(self.settings.tavily_api_key)
                or bool(self.settings.brave_search_api_key)
                or bool(getattr(self.settings, "serpapi_api_key", ""))
                or type(self.llm).__name__ != "LLMSearchClient"
            )
        )
        if can_web_search:
            queries = [q for q in (entity.get("search_queries") or []) if str(q).strip()][:2]
            if not queries:
                kw_str = " ".join((topic_keywords or [])[:3])
                queries = [f'"{entity["entity_name"]}" {kw_str}'.strip()]

            for q in queries:
                try:
                    try:
                        results: list[SearchResult] = self.llm.web_search(
                            q,
                            max_results=6,
                            days=lookback_days,
                            language=ctx["event"].get("language") or None,
                            ensemble=True,
                            include_raw_content=False,
                            allow_gemini_grounding=allow_ui_grounding,
                        )
                    except TypeError:
                        results = self.llm.web_search(
                            q,
                            max_results=6,
                            days=lookback_days,
                            language=ctx["event"].get("language") or None,
                            ensemble=True,
                            include_raw_content=False,
                        )
                except Exception as exc:
                    logger.warning("Web historical trace failed for query '%s': %s", q, exc)
                    continue

                for sr in results:
                    raw_url = str(sr.url or "").strip()
                    if not raw_url.startswith(("http://", "https://")):
                        continue
                    url_norm = normalize_url(raw_url)
                    if url_norm in seen_urls:
                        continue
                    seen_urls.add(url_norm)

                    combined_text = f"{sr.title} {sr.snippet} {sr.raw_content[:1200]}"
                    parsed_date = _parse_iso_date(sr.published_at) or _parse_iso_date(combined_text)
                    if parsed_date:
                        try:
                            d_val = date.fromisoformat(parsed_date)
                            if d_val < cutoff_dt:
                                continue
                        except ValueError:
                            pass

                    low_comb = combined_text.lower()
                    kw_hits = sum(1 for kw in kw_lowers if kw in low_comb)
                    ent_hit = any(alias in low_comb for alias in aliases)
                    if not ent_hit and kw_hits == 0:
                        continue

                    historical.append(
                        {
                            "source_origin": "WEB_TRACE",
                            "is_current_source": False,
                            "event_id": None,
                            "published_date": parsed_date or "",
                            "title": normalize_terminology(str(sr.title or raw_url)),
                            "title_original": str(sr.title or ""),
                            "source_name": str(sr.source_name or "Web Source"),
                            "original_url": raw_url,
                            "snippet": normalize_terminology(str(sr.snippet or sr.raw_content[:600] or ""))[:900],
                            "quote": str(sr.snippet or "")[:320],
                            "provider": sr.provider,
                            "relevance_score": (2 if ent_hit else 0) + kw_hits,
                        }
                    )

        # Rank by relevance, keep up to 12 richest historical traces, then sort chronologically
        historical.sort(
            key=lambda x: (-int(x.get("relevance_score", 0)), x.get("published_date") or "9999-99-99")
        )
        selected_hist = historical[:12]
        selected_hist.sort(key=lambda x: (x.get("published_date") or "9999-99-99", x.get("title") or ""))

        registry: list[dict[str, Any]] = [anchor_ev]
        for idx, item in enumerate(selected_hist, start=1):
            rec = dict(item)
            rec["evidence_id"] = f"E{idx}"
            rec.pop("relevance_score", None)
            registry.append(rec)

        return registry

    # -----------------------------------------------------------------------
    # Steps 2, 3, & 4: Timeline Overview, Consistency Milestones, Conflict Drivers
    # -----------------------------------------------------------------------

    def _analyze_entity_evolution(
        self,
        entity: dict[str, Any],
        *,
        topic_focus: str,
        evidence_registry: list[dict[str, Any]],
        lookback_days: int,
    ) -> dict[str, Any]:
        evidence_map = {e["evidence_id"]: e for e in evidence_registry}
        hist_count = sum(1 for e in evidence_registry if not e.get("is_current_source"))

        if self.llm.has_gemini_key:
            try:
                return self._analyze_evolution_with_llm(
                    entity,
                    topic_focus=topic_focus,
                    evidence_registry=evidence_registry,
                    evidence_map=evidence_map,
                    hist_count=hist_count,
                    lookback_days=lookback_days,
                )
            except Exception as exc:
                logger.warning(
                    "LLM evolution analysis failed for entity '%s', using heuristic fallback: %s",
                    entity["entity_name"],
                    exc,
                )

        return self._analyze_evolution_heuristic(
            entity,
            topic_focus=topic_focus,
            evidence_registry=evidence_registry,
            evidence_map=evidence_map,
            hist_count=hist_count,
            lookback_days=lookback_days,
        )

    def _analyze_evolution_with_llm(
        self,
        entity: dict[str, Any],
        *,
        topic_focus: str,
        evidence_registry: list[dict[str, Any]],
        evidence_map: dict[str, dict[str, Any]],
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
            f"=== 真实溯源证据库（仅可引用以下 evidence_id）===\n"
            + "\n".join(ev_lines)
            + "\n\n请基于以上证据完成：\n"
            "1) 按时间从早到晚梳理 timeline（务必将 E0 作为最新锚点节点）及 timeline_overview；\n"
            "2) 判定 evolution_verdict、verdict_confidence 与 verdict_rationale；\n"
            "3) 若以一致性演进为主基调（或混合演进），输出 consistency_analysis（core_thread、milestones、key_viewpoint_phrases）；\n"
            "4) 若存在明显矛盾冲突/立场转向（或混合演进），输出 conflict_analysis（has_material_conflict、conflict_summary、prior_position、current_position、conflict_points、change_drivers 及论据）。"
        )

        raw = self.llm.generate_json(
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

        # Bind every timeline entry strictly to verified evidence records
        timeline_out: list[dict[str, Any]] = []
        has_e0 = False
        for node in parsed.timeline:
            cites = _bind_citations(node.evidence_ids, evidence_map)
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
                    "quote": normalize_terminology(node.quote or evidence_map[primary_cite["evidence_id"]]["quote"]).strip()[:320],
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
                    "citations": _bind_citations(["E0"], evidence_map),
                }
            )

        timeline_out.sort(key=lambda x: (1 if x["is_current_source"] else 0, x["date"] if x["date"] != "日期未明" else "9999-99-99"))

        milestones_out = [
            {
                "date": _parse_iso_date(m.date) or (
                    _bind_citations(m.evidence_ids, evidence_map, fallback_id="E0")[0]["published_date"]
                    if _bind_citations(m.evidence_ids, evidence_map, fallback_id="E0")
                    else ""
                ),
                "milestone_title": normalize_terminology(m.milestone_title).strip(),
                "evolution_significance": normalize_terminology(m.evolution_significance).strip(),
                "viewpoint_phrase": normalize_terminology(m.viewpoint_phrase).strip(),
                "citations": _bind_citations(m.evidence_ids, evidence_map, fallback_id="E0"),
            }
            for m in parsed.consistency_analysis.milestones[:6]
        ]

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
                "earlier_citations": _bind_citations(cp.earlier_evidence_ids, evidence_map),
                "later_citations": _bind_citations(cp.later_evidence_ids, evidence_map, fallback_id="E0"),
            }
            for cp in parsed.conflict_analysis.conflict_points[:5]
        ]

        drivers_out = [
            {
                "driver_category": normalize_terminology(dr.driver_category).strip(),
                "reason": normalize_terminology(dr.reason).strip(),
                "supporting_arguments": [normalize_terminology(a).strip() for a in dr.supporting_arguments if str(a).strip()][:5],
                "citations": _bind_citations(dr.evidence_ids, evidence_map, fallback_id="E0"),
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
        }

    def _analyze_evolution_heuristic(
        self,
        entity: dict[str, Any],
        *,
        topic_focus: str,
        evidence_registry: list[dict[str, Any]],
        evidence_map: dict[str, dict[str, Any]],
        hist_count: int,
        lookback_days: int,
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
            summary = entity["core_stance"] if ev.get("is_current_source") else (ev.get("snippet") or ev.get("title") or "")[:220]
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
                    "citations": _bind_citations([ev["evidence_id"]], evidence_map),
                }
            )

        e0 = evidence_map["E0"]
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
                f"但不同时间节点兼有推进承诺与风险警示，呈总体延续、局部口径分化态势。"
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

        # Step 3: Milestones & Viewpoint Phrases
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

        # Step 4: Conflict / Shift Attribution & Arguments
        has_conflict = verdict in ("CONFLICT_OR_SHIFT", "MIXED_EVOLUTION")
        conflict_points_out: list[dict[str, Any]] = []
        drivers_out: list[dict[str, Any]] = []
        prior_pos = ""
        current_pos = ""
        conflict_summary = "过去一年未检出显著矛盾冲突或立场反转。"

        if has_conflict and len(timeline_out) >= 2:
            # Find earliest contrasting historical node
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
        }

    # -----------------------------------------------------------------------
    # End-to-End Orchestration, Markdown Rendering & Zero-DB Persistence
    # -----------------------------------------------------------------------

    def _compute_signature(
        self,
        *,
        event_id: str,
        source_id: str | None,
        focus_entities: list[str] | None,
        topic_override: str | None,
        lookback_days: int,
        enable_web_trace: bool,
    ) -> str:
        norm_ents = sorted(normalize_terminology(str(e)).strip().lower() for e in (focus_entities or []) if str(e).strip())
        raw = "|".join(
            [
                event_id,
                str(source_id or ""),
                ",".join(norm_ents),
                normalize_terminology(str(topic_override or "")).strip().lower(),
                str(int(lookback_days)),
                "web1" if enable_web_trace else "web0",
            ]
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def run_drilldown(
        self,
        event_id: str,
        *,
        source_id: str | None = None,
        focus_entities: list[str] | None = None,
        topic_override: str | None = None,
        lookback_days: int = 365,
        max_entities: int = 3,
        enable_web_trace: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Execute full 4-step targeted active source drill-down and persist to analytics/drilldowns/."""
        lookback_days = max(30, min(730, int(lookback_days)))
        max_entities = max(1, min(5, int(max_entities)))
        signature = self._compute_signature(
            event_id=event_id,
            source_id=source_id,
            focus_entities=focus_entities,
            topic_override=topic_override,
            lookback_days=lookback_days,
            enable_web_trace=enable_web_trace,
        )

        # Reuse cached identical drilldown unless force_refresh=True
        if not force_refresh:
            existing = self.find_cached_drilldown(event_id, signature)
            if existing is not None:
                existing["from_cache"] = True
                return existing

        ctx = self._load_target_context(event_id, source_id=source_id)

        # Step 1: Extract key entities & core consensus
        step1 = self.extract_source_entities(
            event_id,
            source_id=source_id,
            topic_override=topic_override,
            max_entities=max(max_entities, 4),
        )
        extracted_entities = list(step1.get("entities") or [])

        # Filter or inject user-focused entities
        selected_entities: list[dict[str, Any]] = []
        if focus_entities:
            wanted = [normalize_terminology(str(x)).strip() for x in focus_entities if str(x).strip()]
            extracted_by_low = {e["entity_name"].lower(): e for e in extracted_entities}
            for w in wanted:
                if w.lower() in extracted_by_low:
                    selected_entities.append(extracted_by_low[w.lower()])
                else:
                    aliases = _expand_entity_aliases(w)
                    kw_str = " ".join((step1.get("topic_keywords") or [])[:3])
                    selected_entities.append(
                        {
                            "entity_name": w,
                            "entity_aliases": aliases,
                            "entity_type": "ORGANIZATION",
                            "role_or_title": "用户指定钻取实体",
                            "core_stance": step1.get("source_core_consensus") or step1["event_title"],
                            "stance_polarity": "NEUTRAL",
                            "evidence_quote": ctx["anchor_evidence"]["quote"],
                            "search_queries": [f'"{aliases[0]}" {kw_str}'.strip()],
                        }
                    )
        else:
            selected_entities = extracted_entities[:max_entities]

        # Steps 2, 3, 4: Trace 1-year history & analyze stance evolution per entity
        entity_reports: list[dict[str, Any]] = []
        for ent in selected_entities[:max_entities]:
            ev_registry = self._trace_entity_history(
                ent,
                topic_keywords=step1.get("topic_keywords") or [],
                ctx=ctx,
                lookback_days=lookback_days,
                enable_web_trace=enable_web_trace,
            )
            rep = self._analyze_entity_evolution(
                ent,
                topic_focus=step1["topic_focus"],
                evidence_registry=ev_registry,
                lookback_days=lookback_days,
            )
            entity_reports.append(rep)

        # Compute overall executive verdict across analyzed entities
        verdicts = [r["evolution_verdict"] for r in entity_reports]
        if "CONFLICT_OR_SHIFT" in verdicts:
            overall_verdict = "CONFLICT_OR_SHIFT"
        elif "MIXED_EVOLUTION" in verdicts:
            overall_verdict = "MIXED_EVOLUTION"
        elif "CONSISTENT_EVOLUTION" in verdicts:
            overall_verdict = "CONSISTENT_EVOLUTION"
        else:
            overall_verdict = "INSUFFICIENT_HISTORY"

        verdict_zh = {
            "CONSISTENT_EVOLUTION": "一致性演进为主基调",
            "CONFLICT_OR_SHIFT": "存在明显矛盾冲突 / 立场转向",
            "MIXED_EVOLUTION": "总体延续但局部口径分化",
            "INSUFFICIENT_HISTORY": "过去一年历史样本偏少（已建立当前基线）",
        }

        total_archive_hits = sum(r["evidence_stats"]["archive_count"] for r in entity_reports)
        total_web_hits = sum(r["evidence_stats"]["web_trace_count"] for r in entity_reports)

        overall_summary = (
            f"针对活跃信源「{step1['source_name']}」（{step1['event_title']}），"
            f"共对 {len(entity_reports)} 个核心实体执行了过去 {lookback_days} 天定向钻取"
            f"（命中本地归档 {total_archive_hits} 条、联网历史溯源 {total_web_hits} 条）。"
            f"综合演进基调：{verdict_zh.get(overall_verdict, overall_verdict)}。"
        )

        generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        drilldown_id = f"dd_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{signature[:6]}"
        json_rel = f"analytics/drilldowns/{event_id}/{drilldown_id}.json"
        md_rel = f"analytics/drilldowns/{event_id}/{drilldown_id}.md"

        report: dict[str, Any] = {
            "drilldown_id": drilldown_id,
            "signature": signature,
            "generated_at": generated_at,
            "from_cache": False,
            "event_id": event_id,
            "source_id": step1["source_id"],
            "source_name": step1["source_name"],
            "original_url": step1["original_url"],
            "published_date": step1["published_date"],
            "event_title": step1["event_title"],
            "primary_bu": step1["primary_bu"],
            "available_sources": step1["available_sources"],
            "lookback_days": lookback_days,
            "enable_web_trace": enable_web_trace,
            "topic_focus": step1["topic_focus"],
            "topic_keywords": step1["topic_keywords"],
            "source_core_consensus": step1["source_core_consensus"],
            "extracted_entities": extracted_entities,
            "entity_reports": entity_reports,
            "overall_verdict": overall_verdict,
            "overall_verdict_label": verdict_zh.get(overall_verdict, overall_verdict),
            "overall_summary": overall_summary,
            "stats": {
                "entities_extracted": len(extracted_entities),
                "entities_analyzed": len(entity_reports),
                "archive_evidence_count": total_archive_hits,
                "web_evidence_count": total_web_hits,
                "analysis_mode": "llm" if any(r.get("analysis_mode") == "llm" for r in entity_reports) else "heuristic",
            },
            "json_path": f"data/{json_rel}",
            "markdown_path": f"data/{md_rel}",
        }
        report["markdown"] = self.render_drilldown_markdown(report)

        # Persist atomically under write lock (short lock window only for persistence)
        with self.archive.storage.write_lock(owner="source_drilldown.save", ttl_seconds=60, wait_timeout_seconds=15.0):
            self.archive.storage.write_json(json_rel, report, indent=2)
            self.archive.storage.write_text(md_rel, report["markdown"])
            self._update_index(report, json_rel=json_rel, md_rel=md_rel)

        return report

    def _update_index(self, report: dict[str, Any], *, json_rel: str, md_rel: str) -> None:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        items = [x for x in items if x.get("drilldown_id") != report["drilldown_id"]]
        items.insert(
            0,
            {
                "drilldown_id": report["drilldown_id"],
                "signature": report["signature"],
                "event_id": report["event_id"],
                "source_id": report.get("source_id"),
                "source_name": report["source_name"],
                "event_title": report["event_title"],
                "primary_bu": report["primary_bu"],
                "topic_focus": report["topic_focus"],
                "lookback_days": report["lookback_days"],
                "overall_verdict": report["overall_verdict"],
                "overall_verdict_label": report["overall_verdict_label"],
                "entities": [r["entity_name"] for r in report.get("entity_reports") or []],
                "generated_at": report["generated_at"],
                "json_rel": json_rel,
                "md_rel": md_rel,
            },
        )
        # Keep most recent 200 drill-down index entries
        self.archive.storage.write_json(
            DRILLDOWN_INDEX_REL,
            {"updated_at": report["generated_at"], "total": len(items[:200]), "items": items[:200]},
            indent=2,
        )

    def list_drilldowns(self, event_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        if event_id:
            items = [x for x in items if x.get("event_id") == event_id]
        return items[: max(1, min(100, int(limit)))]

    def get_drilldown(self, drilldown_id: str) -> dict[str, Any] | None:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        for entry in items:
            if entry.get("drilldown_id") == drilldown_id:
                json_rel = entry.get("json_rel") or f"analytics/drilldowns/{entry['event_id']}/{drilldown_id}.json"
                data = self.archive.storage.read_json(json_rel)
                if isinstance(data, dict):
                    return data
        return None

    def find_cached_drilldown(self, event_id: str, signature: str) -> dict[str, Any] | None:
        for entry in self.list_drilldowns(event_id=event_id, limit=20):
            if entry.get("signature") == signature:
                loaded = self.get_drilldown(entry["drilldown_id"])
                if loaded is not None:
                    return loaded
        return None

    def render_drilldown_markdown(self, report: dict[str, Any]) -> str:
        """Render publication-grade Markdown report with YAML frontmatter and 100% real citations."""
        fm = {
            "drilldown_id": report["drilldown_id"],
            "generated_at": report["generated_at"],
            "event_id": report["event_id"],
            "source_id": report.get("source_id"),
            "source_name": report["source_name"],
            "primary_bu": report["primary_bu"],
            "topic_focus": report["topic_focus"],
            "lookback_days": report["lookback_days"],
            "overall_verdict": report["overall_verdict"],
            "entities": [r["entity_name"] for r in report.get("entity_reports") or []],
        }
        fm_yaml = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip()

        lines: list[str] = [
            "---",
            fm_yaml,
            "---",
            "",
            f"# 活跃信源定向钻取报告：{report['event_title']}",
            "",
            f"- **目标信源**：{report['source_name']}（{report['published_date']}）",
            f"- **原始链接**：{report.get('original_url') or '本地私有留档'}",
            f"- **聚焦话题**：{report['topic_focus']}",
            f"- **追溯窗口**：过去 {report['lookback_days']} 天",
            f"- **综合演进判定**：**{report['overall_verdict_label']}** (`{report['overall_verdict']}`)",
            "",
            "## 一、指定信源核心共识与关键实体识别",
            "",
            f"> {report['source_core_consensus']}",
            "",
            "| 实体名称 | 类型 | 角色/定位 | 当前立场倾向 | 核心观点提炼 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for ent in report.get("extracted_entities") or []:
            etype = "自然人" if ent.get("entity_type") == "PERSON" else "实体单位"
            stance_clean = str(ent.get("core_stance") or "").replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| **{ent['entity_name']}** | {etype} | {ent.get('role_or_title', '-')} "
                f"| `{ent.get('stance_polarity', 'NEUTRAL')}` | {stance_clean} |"
            )

        lines.extend(["", "## 二、过去一年同实体同话题时间线演进与深度归因", ""])

        for idx, rep in enumerate(report.get("entity_reports") or [], start=1):
            lines.extend(
                [
                    f"### 2.{idx} {rep['entity_name']}（{rep.get('role_or_title') or rep['entity_type']}）",
                    "",
                    f"- **演进判定**：**{rep['evolution_verdict']}**（置信度 {int(rep.get('verdict_confidence', 0) * 100)}%）",
                    f"- **判定依据**：{rep['verdict_rationale']}",
                    f"- **时间线综述**：{rep['timeline_overview']}",
                    "",
                    "#### 时间线节点",
                    "",
                ]
            )
            for node in rep.get("timeline") or []:
                link_part = (
                    f"[{node['source_name']}]({node['original_url']})"
                    if str(node.get("original_url") or "").startswith("http")
                    else node["source_name"]
                )
                anchor_mark = " ★当前信源" if node.get("is_current_source") else ""
                lines.append(
                    f"- **{node['date']}** `[{node['stance_tag']}]`{anchor_mark} — **{node['headline']}**："
                    f"{node['stance_summary']}（来源：{link_part}）"
                )

            cons = rep.get("consistency_analysis") or {}
            if cons.get("milestones") or cons.get("key_viewpoint_phrases"):
                lines.extend(["", "#### 一致性演进：关键里程碑与观点短语", ""])
                if cons.get("core_thread"):
                    lines.append(f"- **核心主线**：{cons['core_thread']}")
                if cons.get("key_viewpoint_phrases"):
                    phrases_md = " / ".join(f"`{p}`" for p in cons["key_viewpoint_phrases"])
                    lines.append(f"- **核心观点短语**：{phrases_md}")
                for ms in cons.get("milestones") or []:
                    lines.append(
                        f"- **{ms.get('date') or '阶段'} · {ms['milestone_title']}** — "
                        f"短语：「{ms['viewpoint_phrase']}」；递进意义：{ms['evolution_significance']}"
                    )

            conf = rep.get("conflict_analysis") or {}
            if conf.get("has_material_conflict") or conf.get("conflict_points") or conf.get("change_drivers"):
                lines.extend(["", "#### 矛盾冲突与观点变化归因论据", ""])
                if conf.get("conflict_summary"):
                    lines.append(f"- **冲突概述**：{conf['conflict_summary']}")
                if conf.get("prior_position") or conf.get("current_position"):
                    lines.append(f"- **立场对比**：早期「{conf.get('prior_position', '—')}」 → 当前「{conf.get('current_position', '—')}」")
                for cp in conf.get("conflict_points") or []:
                    lines.append(
                        f"- **冲突点 [{cp['dimension']} · {cp['shift_type']}]**："
                        f"早期（{cp.get('earlier_date') or '前期'}）“{cp['earlier_statement']}” vs "
                        f"近期（{cp.get('later_date') or '当前'}）“{cp['later_statement']}”"
                    )
                for dr in conf.get("change_drivers") or []:
                    lines.append(f"- **变化原因 [{dr['driver_category']}]**：{dr['reason']}")
                    for arg in dr.get("supporting_arguments") or []:
                        lines.append(f"  - 论据：{arg}")
            lines.append("")

        # 100% Real-Source Citation Registry Table
        lines.extend(
            [
                "## 三、100% 真实溯源引用清单",
                "",
                "| 证据编号 | 关联实体 | 来源类型 | 日期 | 来源名称 | 标题与原始链接 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        seen_cite_rows: set[str] = set()
        for rep in report.get("entity_reports") or []:
            for ev in rep.get("evidence_registry") or []:
                row_key = f"{rep['entity_name']}::{ev['evidence_id']}"
                if row_key in seen_cite_rows:
                    continue
                seen_cite_rows.add(row_key)
                title_clean = str(ev.get("title") or "").replace("|", "\\|")
                url = str(ev.get("original_url") or "")
                title_cell = f"[{title_clean}]({url})" if url.startswith("http") else title_clean
                lines.append(
                    f"| `{ev['evidence_id']}` | {rep['entity_name']} | `{ev['source_origin']}` "
                    f"| {ev.get('published_date') or '-'} | {ev['source_name']} | {title_cell} |"
                )

        return "\n".join(lines).strip() + "\n"
