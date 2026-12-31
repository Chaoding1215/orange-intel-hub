"""Pydantic schemas, cache stores, and detail-mode routing for Adaptive Event Analysis."""

from __future__ import annotations

from collections import OrderedDict
import os
import threading
import time
from typing import Any

from pydantic import BaseModel, Field

from backend.archive_engine import ArchiveEngine

ANALYSIS_SCHEMA_VERSION = "v5"
ANALYSIS_CACHE_DIR_REL = "analytics/analysis_views"
ANALYSIS_BUNDLE_REL = "analytics/analysis_bundle_30d.json"
DEFAULT_DETAIL_GRAPH_MIN_SOURCES = 4

_MEM_CACHE_LOCK = threading.RLock()
_MEM_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MEM_CACHE_MAX = 192
_BUNDLE_MEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BUNDLE_MEM_TTL_SECONDS = 30.0


def get_detail_graph_min_sources() -> int:
    """Minimum source count required to render Detail in visual graph mode (default: 4)."""
    raw = (os.getenv("DETAIL_GRAPH_MIN_SOURCES") or "").strip()
    if raw:
        try:
            return max(2, int(raw))
        except ValueError:
            pass
    return DEFAULT_DETAIL_GRAPH_MIN_SOURCES


def clear_analysis_mem_cache() -> None:
    """Clear process-level in-memory analysis and bundle caches."""
    with _MEM_CACHE_LOCK:
        _MEM_CACHE.clear()
        _BUNDLE_MEM_CACHE.clear()


def _mem_cache_get(key: str) -> dict[str, Any] | None:
    with _MEM_CACHE_LOCK:
        val = _MEM_CACHE.get(key)
        if val is None:
            return None
        _MEM_CACHE.move_to_end(key)
        return dict(val)


def _mem_cache_put(key: str, val: dict[str, Any]) -> None:
    with _MEM_CACHE_LOCK:
        _MEM_CACHE[key] = dict(val)
        _MEM_CACHE.move_to_end(key)
        while len(_MEM_CACHE) > _MEM_CACHE_MAX:
            _MEM_CACHE.popitem(last=False)


def _bundle_cache_key(archive: ArchiveEngine) -> str:
    return f"{archive.storage.backend_name}:{archive.settings.base_dir}"


def _bundle_mem_get(archive: ArchiveEngine) -> dict[str, Any] | None:
    key = _bundle_cache_key(archive)
    with _MEM_CACHE_LOCK:
        hit = _BUNDLE_MEM_CACHE.get(key)
        if not hit:
            return None
        ts, payload = hit
        if (time.monotonic() - ts) > _BUNDLE_MEM_TTL_SECONDS:
            _BUNDLE_MEM_CACHE.pop(key, None)
            return None
        return payload


def _bundle_mem_put(archive: ArchiveEngine, payload: dict[str, Any]) -> None:
    key = _bundle_cache_key(archive)
    with _MEM_CACHE_LOCK:
        _BUNDLE_MEM_CACHE[key] = (time.monotonic(), payload)


def _bundle_mem_patch_item(archive: ArchiveEngine, event_id: str, item: dict[str, Any]) -> None:
    key = _bundle_cache_key(archive)
    with _MEM_CACHE_LOCK:
        hit = _BUNDLE_MEM_CACHE.get(key)
        if not hit:
            return
        _, payload = hit
        items = payload.get("items")
        if isinstance(items, dict):
            items[event_id] = item
            payload["ready_count"] = len(items)
            _BUNDLE_MEM_CACHE[key] = (time.monotonic(), payload)


def _resolve_detail_mode(source_count: int, graph_min_sources: int) -> tuple[str, str]:
    """Determine detail rendering mode strictly by source count (no superset translation)."""
    if source_count <= 1:
        return (
            "SINGLE_SOURCE_DETAIL",
            "当前事件为单信源记录，展示结构化原文要点与溯源引据",
        )
    if source_count >= graph_min_sources:
        return (
            "MULTI_SOURCE_GRAPH",
            f"聚合 {source_count} 个信源（≥ {graph_min_sources} 源阈值），启用「归一共识中心 + 差异分叉」图谱模式",
        )
    return (
        "MULTI_SOURCE_LIST",
        f"聚合 {source_count} 个信源（未达 {graph_min_sources} 源图谱阈值），采用精简多源对照列表呈现",
    )


class NewsBulletSchema(BaseModel):
    phrase: str = Field(description="2-10字加粗短语结论")
    detail: str = Field(description="完整、高信息密度的事实展开描述")


class NewsViewSchema(BaseModel):
    source_quote: str = Field(default="", description="原语种核心观点一句话引述，附出处简称")
    lead_summary: str = Field(description="导语摘要")
    bullets: list[NewsBulletSchema] = Field(default_factory=list, description="自适应数量核心要点")


class StrategicPhraseSchema(BaseModel):
    keyword: str = Field(description="2-6字高凝练关键词标签")
    note: str = Field(description="6-18字极简短语")


class StrategicOutlookSchema(BaseModel):
    strategic_significance: str = Field(default="", description="精炼总述")
    future_impact: str = Field(default="", description="精炼总述")
    significance_phrases: list[StrategicPhraseSchema] = Field(default_factory=list)
    impact_phrases: list[StrategicPhraseSchema] = Field(default_factory=list)


class ConsensusPointSchema(BaseModel):
    label: str = Field(description="2-8字归一共识短语")
    statement: str = Field(description="多信源共同印证的统一事实陈述")
    confirmed_by: list[str] = Field(default_factory=list)


class DiffPointSchema(BaseModel):
    tag: str = Field(default="独家细节")
    phrase: str = Field(description="2-8字加粗要点短语")
    detail: str = Field(description="该信源独有或差异化的具体事实内容")


class SourceDiffBranchSchema(BaseModel):
    source_id: str = ""
    source_name: str = ""
    unique_points: list[DiffPointSchema] = Field(default_factory=list)


class DiscrepancyClaimSchema(BaseModel):
    source_name: str
    claim: str


class DiscrepancySchema(BaseModel):
    aspect: str = Field(description="存在口径分歧的具体维度")
    items: list[DiscrepancyClaimSchema] = Field(default_factory=list)


class DetailViewSchema(BaseModel):
    mode_reason: str = Field(description="一句话中文说明本事件的多信源差异特征或单源要点结构")
    consensus_points: list[ConsensusPointSchema] = Field(default_factory=list)
    source_differences: list[SourceDiffBranchSchema] = Field(default_factory=list)
    discrepancies: list[DiscrepancySchema] = Field(default_factory=list)


class NewsOnlyLLMOutput(BaseModel):
    news: NewsViewSchema
    strategic_outlook: StrategicOutlookSchema = Field(default_factory=StrategicOutlookSchema)


class DetailOnlyLLMOutput(BaseModel):
    detail: DetailViewSchema
