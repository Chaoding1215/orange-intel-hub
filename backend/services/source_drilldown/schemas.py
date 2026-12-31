"""Schemas, constants, and deterministic helpers for Source Drill-Down service."""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.config_utils import normalize_terminology
from backend.core.context_loader import EvidenceCitationRegistry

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


def build_citation_registry(evidence_registry: list[dict[str, Any]]) -> EvidenceCitationRegistry:
    """Populate a deterministic EvidenceCitationRegistry from raw evidence dicts."""
    reg = EvidenceCitationRegistry(prefix="E")
    for ev in evidence_registry:
        reg.register(
            original_url=str(ev.get("original_url") or ""),
            source_name=str(ev.get("source_name") or "Source"),
            source_channel=str(ev.get("source_channel") or ""),
            published_date=str(ev.get("published_date") or ""),
            title=str(ev.get("title") or ""),
            origin=str(ev.get("source_origin") or "ARCHIVE"),
            event_id=str(ev.get("event_id") or ""),
            snippet=str(ev.get("snippet") or ""),
            explicit_id=str(ev.get("evidence_id") or "") or None,
        )
    return reg


def _bind_citations(
    evidence_ids: list[str],
    evidence_map: dict[str, dict[str, Any]],
    fallback_id: str | None = None,
    citation_registry: EvidenceCitationRegistry | None = None,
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
        reg_rec = citation_registry.get(eid) if citation_registry is not None else None
        citations.append(
            {
                "evidence_id": eid,
                "source_origin": ev["source_origin"],
                "published_date": (reg_rec.published_date if reg_rec else None) or ev.get("published_date") or "",
                "source_name": (reg_rec.source_name if reg_rec else None) or ev.get("source_name") or "Source",
                "title": (reg_rec.title if reg_rec else None) or ev.get("title") or "",
                "original_url": (reg_rec.original_url if reg_rec else None) or ev.get("original_url") or "",
                "event_id": ev.get("event_id"),
            }
        )
    return citations
