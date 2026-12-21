"""Adaptive Event Analysis Engine for Standalone /analysis Reading View.

Generates two structured reading modes for any archived or active event:
1. ``news`` (新闻): Content-adaptive executive summary + bold-lead bullets + attributed
   original-language source quote + ultra-concise keyword-phrase ``strategic_outlook``
   (shown ONLY on the News tab).
2. ``detail`` (对照): No full-text superset translation and no strategic outlook footer.
   - ``MULTI_SOURCE_GRAPH``: When ``source_count >= DETAIL_GRAPH_MIN_SOURCES`` (default ``4``,
     configurable via env ``DETAIL_GRAPH_MIN_SOURCES``), render convergence-to-divergence
     visual graph data (unified shared facts hub + per-source differentiated branches +
     optional discrepancies).
   - ``MULTI_SOURCE_LIST``: When ``2 <= source_count < DETAIL_GRAPH_MIN_SOURCES``, render
     a compact consensus + per-source incremental comparison list without heavy graph lines.
   - ``SINGLE_SOURCE_DETAIL``: When ``source_count == 1``, render structured factual
     breakdown points from the single source with direct original link and evidence quote.

Performance optimizations (v5):
- BOTH News and Detail (对照) tabs are pre-generated together during the daily scheduled batch
  job (and scoped refresh for newly touched events) via ``pregenerate_event_analyses()``,
  persisted per event under ``analytics/analysis_views/{event_id}.json`` AND bundled into a
  single lightweight ``analytics/analysis_bundle_30d.json`` for instant 0ms frontend hydration.
- Metadata-based fingerprint avoids downloading snapshot files on cache hits (zero extra
  Google Drive snapshot I/O when serving pre-generated views).
- Parallel LLM generation of ``news`` and ``detail`` when generating both on demand.
- Two-tier caching: process-level in-memory LRU + bundle cache + persisted JSON cache.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Literal

from pydantic import BaseModel, Field

from .archive_engine import ArchiveEngine
from .config_utils import (
    Settings,
    load_dimensions,
    normalize_terminology as normalize_orange_terms,
    utc_now_iso,
)

logger = logging.getLogger("orange.event_analysis")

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
    """Clear process-level in-memory analysis and bundle caches (useful for isolated tests or fresh reload)."""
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
    """Patch a single event entry into the in-memory bundle cache if present."""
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


# ---------------------------------------------------------------------------
# Pydantic Schemas for Gemini Structured Output
# ---------------------------------------------------------------------------


class NewsBulletSchema(BaseModel):
    phrase: str = Field(description="2-10字加粗短语结论（根据内容动态提炼，禁止套用固定模板）")
    detail: str = Field(description="完整、高信息密度的事实展开描述，保留关键数字、主体、因果与时间节点，不强行截断")


class NewsViewSchema(BaseModel):
    source_quote: str = Field(
        default="",
        description="对官方或主信源媒体原始观点的一句话原语种引用，末尾附“ – 出处简称”，如：AI speeds up attacks but doesn't change cybersecurity basics – Orange",
    )
    lead_summary: str = Field(description="导语摘要，根据内容复杂度自然决定长度，清晰交代核心事件、主体、规模与节点")
    bullets: list[NewsBulletSchema] = Field(
        default_factory=list,
        description="根据实际信源内容丰富度自然决定要点个数（不强行凑数、也不限制在4-5个，简讯2-3条，重磅报告/财报可展开至8-12+条）",
    )


class StrategicPhraseSchema(BaseModel):
    keyword: str = Field(description="2-6字高凝练关键词标签（如：降本增效、防御竞对、反垄断窗口、主权云壁垒）")
    note: str = Field(description="6-18字极简短语（非长句），一眼扫读核心含义")


class StrategicOutlookSchema(BaseModel):
    strategic_significance: str = Field(default="", description="30-55字精炼总述（兼容保留）")
    future_impact: str = Field(default="", description="30-55字精炼总述（兼容保留）")
    significance_phrases: list[StrategicPhraseSchema] = Field(
        default_factory=list,
        description="2-4条核心战略意义关键词短语，每条仅含2-6字keyword与6-18字极简note",
    )
    impact_phrases: list[StrategicPhraseSchema] = Field(
        default_factory=list,
        description="2-4条未来影响与研判关键词短语，每条仅含2-6字keyword与6-18字极简note",
    )


class ConsensusPointSchema(BaseModel):
    label: str = Field(description="2-8字归一共识短语")
    statement: str = Field(description="多信源共同印证的统一事实陈述")
    confirmed_by: list[str] = Field(default_factory=list, description="印证该事实的信源名称列表")


class DiffPointSchema(BaseModel):
    tag: str = Field(default="独家细节", description="标签：独家细节 / 数据补充 / 背景延伸 / 口径差异 / 核心事实")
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


# ---------------------------------------------------------------------------
# Text Cleaning, Phrase Extraction & Deterministic Diff Helpers
# ---------------------------------------------------------------------------


_SNAPSHOT_META_PREFIXES = (
    "# ",
    "- **Source**:",
    "- **URL**:",
    "- **Source URL**:",
    "- **Source Name**:",
    "- **Published At**:",
    "- **Captured At**:",
    "- **Fetched At**:",
    "- **Title**:",
    "- **Content Type**:",
)

_NAV_BOILERPLATE_RE = re.compile(
    r"^(?:\[[^\]]{1,80}\]\(/[^)]*\)|All our sites|Our international presence|Our innovation approach|"
    r"Our governance|On the planet|On society|On our ecosystems|Orange Foundation|Orange Share|"
    r"Investors|Shareholders|Cookie|Accept all|Privacy policy|Terms of use|Skip to content|"
    r"ORA\s+\d+[.,]\d+\s*€)",
    re.IGNORECASE,
)


def _is_predominantly_chinese(text: str) -> bool:
    """Return True when text contains meaningful Chinese prose (avoids mixing raw English/French into Chinese bullets)."""
    if not text:
        return False
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    if cjk_count >= 8:
        return True
    non_ws = len(re.sub(r"\s+", "", text))
    return non_ws > 0 and (cjk_count / non_ws) >= 0.25


def _strip_snapshot_boilerplate(raw_text: str) -> str:
    """Remove snapshot metadata headers, webpage nav chrome, and return clean article body text."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").strip()
    if text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx > 4:
            text = text[end_idx + 5 :].strip()

    lines = text.splitlines()
    body_lines: list[str] = []
    skip_header = True
    for ln in lines:
        s = ln.strip()
        if not s:
            if not skip_header and body_lines and body_lines[-1] != "":
                body_lines.append("")
            continue
        if skip_header:
            if s == "---" or any(s.startswith(pfx) for pfx in _SNAPSHOT_META_PREFIXES):
                continue
            skip_header = False

        # Drop leftover metadata lines or obvious website header/footer navigation chrome
        if s == "---" or any(s.startswith(pfx) for pfx in _SNAPSHOT_META_PREFIXES):
            continue
        if _NAV_BOILERPLATE_RE.search(s):
            continue
        # Drop lines dominated by relative navigation links like "[About us](/en/about-us)"
        rel_links = re.findall(r"\[[^\]]+\]\(/[^)]*\)", s)
        if rel_links and (len(rel_links) >= 2 or len("".join(rel_links)) >= len(s) * 0.45):
            continue
        # Clean remaining inline Markdown links/images and heading markers
        cleaned_ln = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", ln)
        cleaned_ln = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned_ln)
        cleaned_ln = re.sub(r"^\s*#{1,6}\s+", "", cleaned_ln)
        cleaned_ln = re.sub(r"\*\*", "", cleaned_ln).strip()
        if cleaned_ln:
            body_lines.append(cleaned_ln)

    return "\n".join(body_lines).strip()


def _split_paragraphs(text: str) -> list[str]:
    """Split article text into clean non-empty paragraphs."""
    cleaned = _strip_snapshot_boilerplate(text)
    if not cleaned:
        return []
    raw_paras = re.split(r"\n\s*\n+", cleaned)
    out: list[str] = []
    for p in raw_paras:
        one = re.sub(r"\s+", " ", p).strip()
        if len(one) >= 8:
            out.append(one)
    if not out and cleaned:
        out = [re.sub(r"\s+", " ", cleaned).strip()]
    return out


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "was", "were", "will",
    "are", "its", "their", "into", "over", "also", "been", "being", "about", "after", "before",
    "more", "than", "said", "says", "orange", "group", "telecom", "company",
    "以及", "已经", "通过", "进行", "表示", "相关", "方面", "目前", "进一步", "同时", "其中",
}


def _substantive_tokens(text: str) -> set[str]:
    """Extract normalized multilingual content tokens + numbers for diff analysis."""
    if not text:
        return set()
    low = text.lower()
    tokens: set[str] = set()
    for tok in re.findall(r"[a-z0-9][a-z0-9.\-%]{1,}", low):
        if tok not in _STOPWORDS and not re.fullmatch(r"\d{1}", tok):
            tokens.add(tok)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        if len(run) <= 4:
            if run not in _STOPWORDS:
                tokens.add(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in _STOPWORDS:
                    tokens.add(bg)
    return tokens


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences across Chinese and Western punctuation."""
    cleaned = re.sub(r"\s+", " ", _strip_snapshot_boilerplate(text)).strip()
    if not cleaned:
        return []
    parts = re.split(r"(?<=[。！？.!?;；])\s+|\n+", cleaned)
    return [p.strip() for p in parts if len(p.strip()) >= 12]


def _derive_adaptive_phrase(sentence: str, used_phrases: set[str], idx: int) -> tuple[str, str]:
    """Extract or derive a content-adaptive bold lead phrase for a bullet (no fixed template)."""
    s = sentence.strip().lstrip("•-* ").strip()
    m = re.match(r"^([^：:，,。]{2,10})[：:]\s*(.+)$", s)
    if m:
        phrase = m.group(1).strip()
        detail = m.group(2).strip()
        if phrase and detail:
            return phrase, detail

    rules = [
        (r"收购|并购|合资|股权|持股|控股|出售|剥离|估值|交易", "交易结构"),
        (r"营收|收入|EBITDA|利润|现金流|派息|股息|债务|资本开支|亿欧元|百万欧元|财报", "财务规模"),
        (r"用户|客户|份额|竞争|流失|净增|排名|对手|市场", "市场格局"),
        (r"基站|频段|5G|6G|光纤|退铜|铜网|核心网|RAN|卫星|AI|主权云|算力|网络", "网络与技术"),
        (r"监管|审批|反垄断|牌照|ARCEP|CNMC|欧盟|政策|合规|罚款", "监管动态"),
        (r"降本|协同|成本|效率|裁员|人员|铁塔|共享|批发", "协同与降本"),
        (r"合作|签署|协议|伙伴|供应商|生态|联合", "合作进展"),
        (r"回应|表示|称|拒绝置评|CEO|高管|声明|强调", "各方表态"),
        (r"202[5-9]|203\d|预计|计划|路线图|阶段|落地|Q[1-4]|年底|时间表", "推进节奏"),
    ]
    for pattern, label in rules:
        if re.search(pattern, s, flags=re.IGNORECASE) and label not in used_phrases:
            return label, s

    fallback_labels = ["核心进展", "关键细节", "业务动向", "补充信息", "背景脉络", "延伸要点"]
    for lbl in fallback_labels:
        if lbl not in used_phrases:
            return lbl, s
    return f"要点{idx + 1}", s


_STRATEGIC_KW_RULES: list[tuple[str, str]] = [
    (r"降本|成本|铁塔|运维|资本开支|Capex|效率|协同", "降本增效"),
    (r"Digi|竞对|竞争|对手|防线|份额|流失|护城河|壁垒", "竞对防御"),
    (r"主权云|SecNumCloud|ANSSI|AI|算力|云迁移|数字化|政企", "主权云/政企"),
    (r"监管|反垄断|审批|ARCEP|CNMC|欧盟|合规|政策|牌照", "监管审批"),
    (r"并购|收购|合资|控股|股权|整合|出售|剥离|RANco", "资本整合"),
    (r"5G|6G|光纤|退铜|退网|网络共享|频谱|基础设施", "网络演进"),
    (r"现金流|营收|利润|EBITDA|债务|派息|业绩|增长|订单", "财务增厚"),
    (r"202[6-9]|203\d|落地|窗口|里程碑|节点|时间表|Q[1-4]", "落地窗口"),
    (r"欧洲|范式|复制|扩张|非洲|中东|全球|布局|先发", "区域扩张"),
    (r"风险|压力|不确定|挑战|拖累|冲击|流失|诉讼", "风险提示"),
]


def _compact_note(text: str, max_len: int = 20) -> str:
    s = re.sub(r"^(显著|进一步|持续|有望|将|能够|预计|若|如果|带动|强化|巩固|重塑|推动)\s*", "", text.strip())
    s = s.strip("，,。.;；：: ")
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip("，,、 ") + "…"


def _extract_strategic_phrases(text: str, kind: Literal["sig", "imp"]) -> list[dict[str, str]]:
    """Deterministically condense strategic significance / future impact prose into keyword-phrase chips."""
    cleaned = normalize_orange_terms((text or "").strip())
    if not cleaned:
        return []

    raw_clauses = [
        c.strip("•-* \t")
        for c in re.split(r"[。！？；;\n]+|(?<=[\u4e00-\u9fff0-9])[，,](?=[\u4e00-\u9fff])", cleaned)
        if len(c.strip()) >= 4
    ]
    if not raw_clauses:
        raw_clauses = [cleaned]

    phrases: list[dict[str, str]] = []
    used_kw: set[str] = set()
    default_pool = (
        ["战略卡位", "核心价值", "能力强化"]
        if kind == "sig"
        else ["趋势研判", "业务影响", "后续观察"]
    )

    for clause in raw_clauses:
        if len(phrases) >= 3:
            break
        m = re.match(r"^([^：:，,。]{2,7})[：:]\s*(.+)$", clause)
        if m:
            kw = m.group(1).strip()[:7]
            note = _compact_note(m.group(2).strip(), 22)
            if kw and note:
                used_kw.add(kw)
                phrases.append({"keyword": kw, "note": note})
                continue

        matched_kw = ""
        for pattern, kw_label in _STRATEGIC_KW_RULES:
            if re.search(pattern, clause, flags=re.IGNORECASE) and kw_label not in used_kw:
                matched_kw = kw_label
                break
        if not matched_kw:
            for cand in default_pool:
                if cand not in used_kw:
                    matched_kw = cand
                    break
        if not matched_kw:
            matched_kw = clause[:4]

        used_kw.add(matched_kw)
        phrases.append({"keyword": matched_kw, "note": _compact_note(clause, 22)})

    return phrases


def _normalize_strategic_phrases(
    raw_items: Any,
    fallback_text: str,
    kind: Literal["sig", "imp"],
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if isinstance(raw_items, list):
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            kw = normalize_orange_terms(str(it.get("keyword") or "")).strip().rstrip("：:")
            note = normalize_orange_terms(str(it.get("note") or "")).strip()
            if not kw and not note:
                continue
            if len(kw) > 8:
                kw = kw[:8]
            if len(note) > 26:
                note = note[:25].rstrip("，,；; ") + "…"
            out.append({"keyword": kw or ("战略要点" if kind == "sig" else "研判要点"), "note": note})
            if len(out) >= 4:
                break
    if not out and fallback_text:
        out = _extract_strategic_phrases(fallback_text, kind)
    return out


def _short_source_attribution(event: dict[str, Any], source_docs: list[dict[str, Any]]) -> str:
    """Derive a crisp official or media attribution name (e.g. 'Orange', 'Reuters', 'ARCEP')."""
    primary_doc = source_docs[0] if source_docs else {}
    raw_name = str(primary_doc.get("source_name") or event.get("source_name") or "").strip()
    low = raw_name.lower()
    if not raw_name:
        return "Orange"
    if "orange-cyberdefense" in low or "cyberdefense" in low:
        return "Orange Cyberdefense"
    if "orange-business" in low or low == "obs":
        return "Orange Business"
    if "newsroom.orange" in low or "orange.com" in low or low.startswith("orange "):
        return "Orange"
    if "arcep" in low:
        return "ARCEP"
    if "cnmc" in low:
        return "CNMC"
    if "reuters" in low:
        return "Reuters"
    if "bloomberg" in low:
        return "Bloomberg"
    if "expansion" in low:
        return "Expansion"
    if "mobileworldlive" in low:
        return "Mobile World Live"
    if "lightreading" in low:
        return "Light Reading"
    if "telecoms.com" in low:
        return "Telecoms.com"
    if "capacitymedia" in low:
        return "Capacity Media"
    # Strip bare domain suffix if it's a hostname like "example.fr"
    if "." in raw_name and " " not in raw_name:
        host = re.sub(r"^www\.", "", raw_name, flags=re.IGNORECASE)
        base = host.split(".")[0]
        return base.capitalize() if base.islower() else base
    return raw_name


def _normalize_source_quote(
    raw_quote: str,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> str:
    """Format a one-sentence original-language viewpoint quote attributed to the official/media source."""
    cand = re.sub(r"\s+", " ", str(raw_quote or "")).strip().strip('"\'“”‘’')
    if not cand:
        primary_doc = source_docs[0] if source_docs else {}
        for fallback in (
            event.get("evidence_quote"),
            primary_doc.get("evidence_quote"),
            event.get("title_original"),
            primary_doc.get("title"),
        ):
            s = re.sub(r"\s+", " ", str(fallback or "")).strip().strip('"\'“”‘’')
            if s:
                cand = s
                break
    if not cand:
        return ""

    # Keep to a single crisp sentence if multi-sentence quote was passed
    if len(cand) > 190:
        first_sent = re.split(r"(?<=[.!?。！？])\s+", cand)[0].strip()
        cand = first_sent if len(first_sent) >= 20 else cand[:187].rstrip(" ,;，；") + "…"

    # Append attribution (" – <Source>") unless already present
    if not re.search(r"\s[–—-]\s[^–—-]{2,40}$", cand):
        attr = _short_source_attribution(event, source_docs)
        cand = cand.rstrip(".。")
        if attr:
            cand = f"{cand} – {attr}"
    return cand


def _normalize_news_content(
    lead_summary: str,
    bullets: list[dict[str, str]],
) -> tuple[str, list[dict[str, str]]]:
    """Normalize News lead and bullets without artificial one-screen char or bullet-count caps."""
    lead = normalize_orange_terms(lead_summary or "").strip()
    kept: list[dict[str, str]] = []
    for b in bullets:
        if not isinstance(b, dict):
            continue
        phrase = normalize_orange_terms(str(b.get("phrase") or "")).strip().rstrip("：:")
        detail = normalize_orange_terms(str(b.get("detail") or "")).strip()
        if not detail:
            continue
        kept.append({"phrase": phrase or "要点", "detail": detail})
    return lead, kept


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


# ---------------------------------------------------------------------------
# Heuristic Builders (Fast / Deterministic Fallback)
# ---------------------------------------------------------------------------


def _build_heuristic_news(
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_points = [str(p).strip() for p in (event.get("summary_points") or []) if str(p).strip()]
    summary = str(event.get("summary") or "").strip()

    joined_points = "；".join(raw_points)
    if summary and summary != joined_points:
        lead_summary = summary
        bullet_candidates = list(raw_points)
    elif raw_points:
        first_clean = re.sub(r"^[^：:，,。]{2,10}[：:]\s*", "", raw_points[0]).strip()
        lead_summary = first_clean or raw_points[0]
        bullet_candidates = list(raw_points)
    else:
        lead_summary = str(event.get("title") or "")
        bullet_candidates = []

    has_zh_points = any(_is_predominantly_chinese(p) for p in raw_points)

    if source_docs:
        seen = {c.strip() for c in bullet_candidates}
        existing_tokens = _substantive_tokens(" ".join([lead_summary, *bullet_candidates]))
        if lead_summary:
            seen.add(lead_summary.strip())
        # Expand bullets from primary snapshot sentences ONLY when language matches:
        # never mix raw English/French webpage sentences into Chinese summary bullets.
        for sent in _split_sentences(source_docs[0].get("analysis_text") or "")[:14]:
            s_clean = sent.strip()
            if not s_clean or s_clean in seen:
                continue
            if has_zh_points and not _is_predominantly_chinese(s_clean):
                continue
            s_toks = _substantive_tokens(s_clean)
            if not s_toks:
                continue
            novel_ratio = len(s_toks - existing_tokens) / len(s_toks)
            if len(bullet_candidates) < 3 or novel_ratio >= 0.45:
                seen.add(s_clean)
                existing_tokens |= s_toks
                bullet_candidates.append(s_clean)

    used_phrases: set[str] = set()
    bullets: list[dict[str, str]] = []
    for idx, item in enumerate(bullet_candidates):
        phrase, detail = _derive_adaptive_phrase(item, used_phrases, idx)
        used_phrases.add(phrase)
        bullets.append({"phrase": phrase, "detail": detail})

    lead_summary, bullets = _normalize_news_content(lead_summary, bullets)
    source_quote = _normalize_source_quote("", event, source_docs)
    char_count = len(lead_summary) + sum(len(b["phrase"]) + len(b["detail"]) for b in bullets)

    sig_text = normalize_orange_terms((event.get("strategic_significance") or "").strip())
    imp_text = normalize_orange_terms((event.get("future_impact") or "").strip())
    outlook = {
        "strategic_significance": sig_text,
        "future_impact": imp_text,
        "significance_phrases": _extract_strategic_phrases(sig_text, "sig"),
        "impact_phrases": _extract_strategic_phrases(imp_text, "imp"),
    }
    return (
        {
            "source_quote": source_quote,
            "lead_summary": lead_summary,
            "bullets": bullets,
            "char_count": char_count,
        },
        outlook,
    )


def _build_heuristic_detail(
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
    news_section: dict[str, Any],
    *,
    graph_min_sources: int,
) -> dict[str, Any]:
    source_count = len(source_docs)
    detail_mode, reason = _resolve_detail_mode(source_count, graph_min_sources)

    consensus_points: list[dict[str, Any]] = []
    source_differences: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    bullets = news_section.get("bullets") or []

    if detail_mode == "SINGLE_SOURCE_DETAIL":
        doc = source_docs[0] if source_docs else {}
        sents = _split_sentences(doc.get("analysis_text") or "")
        pts: list[dict[str, str]] = []
        used: set[str] = set()
        for idx, sent in enumerate(sents[:6]):
            phrase, detail = _derive_adaptive_phrase(sent, used, idx)
            used.add(phrase)
            tag = "数据要点" if re.search(r"\d+%|\d+\s?(?:亿|万|M|B|GHz|€|\$)", detail) else "核心事实"
            pts.append({"tag": tag, "phrase": phrase, "detail": normalize_orange_terms(detail[:180])})
        if not pts:
            for b in bullets[:5]:
                pts.append({"tag": "核心事实", "phrase": b["phrase"], "detail": b["detail"]})
        source_differences.append(
            {
                "source_id": doc.get("source_id", "src_1"),
                "source_name": doc.get("source_name") or event.get("source_name") or "Source",
                "original_url": doc.get("original_url") or event.get("original_url") or "",
                "source_channel": doc.get("source_channel") or event.get("source_channel") or "",
                "published_at": doc.get("published_at") or event.get("published_at") or "",
                "role": doc.get("role") or "PRIMARY",
                "evidence_quote": doc.get("evidence_quote") or event.get("evidence_quote") or "",
                "unique_points": pts,
            }
        )
    else:
        all_names = [d["source_name"] for d in source_docs]
        source_token_sets = {d["source_id"]: _substantive_tokens(d.get("analysis_text") or "") for d in source_docs}

        for b in bullets[:4]:
            b_toks = _substantive_tokens(f"{b['phrase']} {b['detail']}")
            confirming = [
                d["source_name"]
                for d in source_docs
                if not b_toks or len(b_toks & source_token_sets[d["source_id"]]) >= max(1, min(2, len(b_toks)))
            ]
            if len(confirming) < 2:
                confirming = all_names[:2]
            consensus_points.append(
                {
                    "label": b["phrase"],
                    "statement": b["detail"],
                    "confirmed_by": confirming,
                }
            )

        for doc in source_docs:
            sid = doc["source_id"]
            other_union: set[str] = set()
            for o_doc in source_docs:
                if o_doc["source_id"] != sid:
                    other_union |= source_token_sets[o_doc["source_id"]]

            sents = _split_sentences(doc.get("analysis_text") or "")
            unique_pts: list[dict[str, str]] = []
            local_used: set[str] = set()
            for s_idx, sent in enumerate(sents):
                s_toks = _substantive_tokens(sent)
                if not s_toks:
                    continue
                novel_ratio = len(s_toks - other_union) / len(s_toks)
                if novel_ratio >= 0.35:
                    phrase, detail = _derive_adaptive_phrase(sent, local_used, s_idx)
                    local_used.add(phrase)
                    tag = "数据补充" if re.search(r"\d+%|\d+\s?(?:亿|万|M|B|GHz|€|\$)", detail) else "独家细节"
                    unique_pts.append({"tag": tag, "phrase": phrase, "detail": normalize_orange_terms(detail[:160])})
                if len(unique_pts) >= 4:
                    break

            if not unique_pts:
                fallback_quote = (doc.get("evidence_quote") or doc.get("title") or "").strip()
                if fallback_quote:
                    unique_pts.append(
                        {
                            "tag": "信源印证",
                            "phrase": "侧重表述",
                            "detail": normalize_orange_terms(fallback_quote[:160]),
                        }
                    )

            source_differences.append(
                {
                    "source_id": sid,
                    "source_name": doc["source_name"],
                    "original_url": doc.get("original_url") or "",
                    "source_channel": doc.get("source_channel") or "",
                    "published_at": doc.get("published_at") or "",
                    "role": doc.get("role") or "PRIMARY",
                    "evidence_quote": doc.get("evidence_quote") or "",
                    "unique_points": unique_pts,
                }
            )

    return {
        "detail_mode": detail_mode,
        "graph_min_sources": graph_min_sources,
        "source_count": source_count,
        "mode_reason": reason,
        "covered_sources": [
            {
                "source_id": d["source_id"],
                "source_name": d["source_name"],
                "original_url": d.get("original_url", ""),
                "source_channel": d.get("source_channel", ""),
                "published_at": d.get("published_at", ""),
                "role": d.get("role", "PRIMARY"),
            }
            for d in source_docs
        ],
        "consensus_points": consensus_points,
        "source_differences": source_differences,
        "discrepancies": discrepancies,
    }


# ---------------------------------------------------------------------------
# Split Fast LLM Builders (News-Only ~1.5s vs Detail-Only Structured Compare)
# ---------------------------------------------------------------------------


def _build_llm_news(
    llm: Any,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Fast LLM call generating content-driven News briefing, attributed original quote, and keyword-phrase outlook."""
    if not getattr(llm, "has_gemini_key", False):
        return None

    source_snippets: list[str] = []
    for idx, doc in enumerate(source_docs[:5], start=1):
        limit = 3400 if idx == 1 else 1800
        body = (doc.get("snapshot_text") or doc.get("analysis_text") or "").strip()[:limit]
        source_snippets.append(f"[{idx}] {doc['source_name']} ({doc.get('published_at', '')[:10]}): {body}")

    existing_sig = (event.get("strategic_significance") or "").strip()
    existing_imp = (event.get("future_impact") or "").strip()
    existing_quote = (event.get("evidence_quote") or "").strip()
    attr_hint = _short_source_attribution(event, source_docs)

    prompt = f"""请基于以下 Orange Group 情报事件及真实信源，输出「新闻」研判 JSON（100% 忠于真实信源事实，严禁杜撰）。

- 标题：{event.get("title", "")}
- 原语种标题：{event.get("title_original", "")}
- 原文引句参考：{existing_quote}
- 主信源出处简称：{attr_hint}
- 核心板块：{event.get("primary_bu", "GROUP")} | 发布日期：{event.get("published_date", "")}
- 现有摘要：{event.get("summary", "")}
- 现有要点：{event.get("summary_points", [])}
- 现有战略意义：{existing_sig}
- 现有未来影响：{existing_imp}

信源摘录：
{chr(10).join(source_snippets)}

严格要求：
1. 术语归一化：`MasOrange` → `Orange España`（或 `Orange 西班牙`），`OBS` → `Orange Business`，`Orange MEA` → `OMEA`。
2. `news.source_quote`：从官方或主信源媒体原文中选取/提炼**一句原语种（优先英文，或原文语种）的核心观点引述**，末尾以 ` – {attr_hint}`（或原文实际发声主体/媒体简称）落款。样例：`AI speeds up attacks but doesn't change cybersecurity basics – Orange`。必须真实反映原文核心观点，严禁虚构。
3. `news.lead_summary`：一段清晰完整的导语摘要，根据内容信息量自然决定篇幅，准确交代核心事件、主体、关键规模与节点。
4. `news.bullets`：**不再受一屏字数限制，也不再强制 4-5 条！请完全根据信源实际内容丰富度自然决定要点个数与展开长度**（简讯 2-3 条即可，深度安全报告/财报/重磅交易可充分展开至 8-12+ 条，不要为了压字数丢弃重要数据、细分指标或背景事实）。每条保持「加粗短语结论 `phrase`（2-10字，随内容灵活命名，禁止套用固定模板）+ 完整事实展开描述 `detail`」结构。
5. `strategic_outlook`（仅用于新闻页底部快速扫读）：
   - `significance_phrases`：提炼 **2-3 条**核心战略意义关键词短语，每条含 `keyword`（2-6字短标签）+ `note`（6-18字极简短语）；
   - `impact_phrases`：提炼 **2-3 条**未来影响与研判关键词短语，每条含 `keyword`（2-6字短标签）+ `note`（6-18字极简短语）；
   - 同时保留极简的 `strategic_significance` 与 `future_impact` 一句话总述。
"""

    parsed = llm.generate_json(
        prompt,
        system_instruction="你是 Orange Group 集团战略情报首席编辑，输出完整、高信息密度、结构灵活的中文新闻简报 JSON。",
        response_schema=NewsOnlyLLMOutput,
        deep=False,
        temperature=0.2,
        purpose="analysis_news",
    )
    if not isinstance(parsed, dict):
        return None
    news_raw = parsed.get("news") or {}
    lead_summary, bullets = _normalize_news_content(
        str(news_raw.get("lead_summary") or ""),
        news_raw.get("bullets") or [],
    )
    if not lead_summary or not bullets:
        return None

    source_quote = _normalize_source_quote(str(news_raw.get("source_quote") or ""), event, source_docs)

    outlook_raw = parsed.get("strategic_outlook") or {}
    sig_text = normalize_orange_terms(
        str(outlook_raw.get("strategic_significance") or existing_sig)
    ).strip()
    imp_text = normalize_orange_terms(
        str(outlook_raw.get("future_impact") or existing_imp)
    ).strip()
    outlook = {
        "strategic_significance": sig_text,
        "future_impact": imp_text,
        "significance_phrases": _normalize_strategic_phrases(
            outlook_raw.get("significance_phrases"), sig_text, "sig"
        ),
        "impact_phrases": _normalize_strategic_phrases(
            outlook_raw.get("impact_phrases"), imp_text, "imp"
        ),
    }
    char_count = len(lead_summary) + sum(len(b["phrase"]) + len(b["detail"]) for b in bullets)
    return (
        {
            "source_quote": source_quote,
            "lead_summary": lead_summary,
            "bullets": bullets,
            "char_count": char_count,
        },
        outlook,
    )


def _build_llm_detail(
    llm: Any,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
    *,
    graph_min_sources: int,
) -> dict[str, Any] | None:
    """Dedicated LLM call for Detail tab: structured source comparison/breakdown (no full-text translation)."""
    if not getattr(llm, "has_gemini_key", False):
        return None

    source_count = len(source_docs)
    detail_mode, default_reason = _resolve_detail_mode(source_count, graph_min_sources)

    max_docs = 8 if detail_mode == "MULTI_SOURCE_GRAPH" else max(1, source_count)
    source_blocks: list[str] = []
    for idx, doc in enumerate(source_docs[:max_docs], start=1):
        body = (doc.get("snapshot_text") or doc.get("analysis_text") or "").strip()
        limit = 3200 if source_count <= 2 else 1800
        source_blocks.append(
            f"### 信源 {idx}\n"
            f"- source_id: {doc['source_id']}\n"
            f"- source_name: {doc['source_name']}\n"
            f"- role: {doc.get('role', 'PRIMARY')}\n"
            f"- source_channel: {doc.get('source_channel', '')}\n"
            f"- published_at: {doc.get('published_at', '')}\n"
            f"- original_url: {doc.get('original_url', '')}\n"
            f"- 原文摘录:\n{body[:limit]}\n"
        )

    if detail_mode == "SINGLE_SOURCE_DETAIL":
        task_instructions = (
            "当前仅 1 个信源，不需要全文翻译。请将该信源的核心事实、关键数字、主体表态与背景细节拆解为 4-6 条高密度要点，"
            "放入 `source_differences` 的第一项 `unique_points`（每条带 `tag` 如「核心事实」「数据要点」「背景延伸」「官方表态」），"
            "`consensus_points` 与 `discrepancies` 留空即可。"
        )
    else:
        task_instructions = (
            f"请对比全部 {source_count} 个真实信源，不要做整篇全文翻译：\n"
            "- `consensus_points`：提炼 2-4 条多信源共同印证的相同点（归一呈现，并注明 `confirmed_by` 信源名称）；\n"
            "- `source_differences`：按信源分别提炼每个信源独有的增量细节、数据补充、背景视角或差异化表述（保留对应的 `source_id`/`source_name`，若某信源纯属重复印证可给出 1 条 `tag='信源印证'` 的简短侧重说明）；\n"
            "- `discrepancies`：若不同信源对同一数字、时间线或立场存在明显口径分歧则列出，无分歧留空列表。"
        )

    prompt = f"""请基于以下 Orange Group 情报事件的真实信源，生成「详细」信源结构对照 JSON（严禁杜撰任何原文未出现的数据或链接，严禁输出战略意义/未来研判，严禁做整篇逐段翻译）。

- 标题：{event.get("title", "")}
- 原语种标题：{event.get("title_original", "")}
- 全部真实信源（共 {source_count} 个）：
{"".join(source_blocks)}

严格要求：
1. 术语归一化：`MasOrange` → `Orange España`（或 `Orange 西班牙`），`OBS` → `Orange Business`，`Orange MEA` → `OMEA`。
2. {task_instructions}
"""

    parsed = llm.generate_json(
        prompt,
        system_instruction="你是 Orange Group 情报多源比对专家，只输出高密度结构化事实对照，严禁杜撰事实或逐段翻译。",
        response_schema=DetailOnlyLLMOutput,
        deep=False,
        temperature=0.2,
        purpose="analysis_detail",
    )
    if not isinstance(parsed, dict):
        return None
    detail_raw = parsed.get("detail") or {}

    source_by_id = {d["source_id"]: d for d in source_docs}
    source_by_name = {d["source_name"].lower(): d for d in source_docs}

    consensus_points = []
    if detail_mode != "SINGLE_SOURCE_DETAIL":
        for cp in (detail_raw.get("consensus_points") or []):
            stmt = normalize_orange_terms(str(cp.get("statement") or "")).strip()
            if not stmt:
                continue
            consensus_points.append(
                {
                    "label": normalize_orange_terms(str(cp.get("label") or "共同事实")).strip(),
                    "statement": stmt,
                    "confirmed_by": [str(x) for x in (cp.get("confirmed_by") or []) if x],
                }
            )

    source_differences = []
    seen_sids: set[str] = set()
    for br in (detail_raw.get("source_differences") or []):
        b_doc = source_by_id.get(str(br.get("source_id") or "")) or source_by_name.get(str(br.get("source_name") or "").lower())
        pts = []
        for up in (br.get("unique_points") or []):
            det = normalize_orange_terms(str(up.get("detail") or "")).strip()
            if not det:
                continue
            pts.append(
                {
                    "tag": str(up.get("tag") or ("核心事实" if detail_mode == "SINGLE_SOURCE_DETAIL" else "独家细节")).strip(),
                    "phrase": normalize_orange_terms(str(up.get("phrase") or "增量要点")).strip().rstrip("：:"),
                    "detail": det,
                }
            )
        if not pts:
            continue
        sid = (b_doc or {}).get("source_id") or str(br.get("source_id") or "")
        if sid:
            seen_sids.add(sid)
        source_differences.append(
            {
                "source_id": sid,
                "source_name": (b_doc or {}).get("source_name") or str(br.get("source_name") or "Source"),
                "original_url": (b_doc or {}).get("original_url") or "",
                "source_channel": (b_doc or {}).get("source_channel") or "",
                "published_at": (b_doc or {}).get("published_at") or "",
                "role": (b_doc or {}).get("role") or "PRIMARY",
                "evidence_quote": (b_doc or {}).get("evidence_quote") or "",
                "unique_points": pts,
            }
        )

    # Ensure every source appears in multi-source list/graph so none are silently dropped
    if detail_mode != "SINGLE_SOURCE_DETAIL":
        for d in source_docs:
            if d["source_id"] not in seen_sids:
                quote = (d.get("evidence_quote") or d.get("title") or "").strip()
                source_differences.append(
                    {
                        "source_id": d["source_id"],
                        "source_name": d["source_name"],
                        "original_url": d.get("original_url") or "",
                        "source_channel": d.get("source_channel") or "",
                        "published_at": d.get("published_at") or "",
                        "role": d.get("role") or "PRIMARY",
                        "evidence_quote": d.get("evidence_quote") or "",
                        "unique_points": [
                            {
                                "tag": "信源印证",
                                "phrase": "交叉印证",
                                "detail": normalize_orange_terms(quote[:140]) if quote else "该信源印证本事件核心事实主线。",
                            }
                        ],
                    }
                )

    discrepancies = []
    for disc in (detail_raw.get("discrepancies") or []):
        items = [
            {
                "source_name": str(it.get("source_name") or ""),
                "claim": normalize_orange_terms(str(it.get("claim") or "")).strip(),
            }
            for it in (disc.get("items") or [])
            if str(it.get("claim") or "").strip()
        ]
        if items:
            discrepancies.append(
                {
                    "aspect": normalize_orange_terms(str(disc.get("aspect") or "口径分歧")).strip(),
                    "items": items,
                }
            )

    if not source_differences:
        return None

    return {
        "detail_mode": detail_mode,
        "graph_min_sources": graph_min_sources,
        "source_count": source_count,
        "mode_reason": normalize_orange_terms(str(detail_raw.get("mode_reason") or default_reason)).strip(),
        "covered_sources": [
            {
                "source_id": d["source_id"],
                "source_name": d["source_name"],
                "original_url": d.get("original_url", ""),
                "source_channel": d.get("source_channel", ""),
                "published_at": d.get("published_at", ""),
                "role": d.get("role", "PRIMARY"),
            }
            for d in source_docs
        ],
        "consensus_points": consensus_points,
        "source_differences": source_differences,
        "discrepancies": discrepancies,
    }


def _load_source_documents(archive: ArchiveEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect all sources for an event and load their snapshot bodies in parallel."""
    raw_sources = event.get("sources") or []
    if not raw_sources:
        raw_sources = [
            {
                "source_id": f"{event.get('event_id', 'evt')}_s1",
                "source_name": event.get("source_name") or "Source",
                "source_channel": event.get("source_channel") or "MAINSTREAM_MEDIA",
                "published_at": event.get("published_at") or event.get("published_date") or "",
                "original_url": event.get("original_url") or "",
                "snapshot_path": event.get("snapshot_path") or "",
                "role": "PRIMARY",
                "content_type": event.get("content_type") or "html",
                "title": event.get("title_original") or event.get("title") or "",
                "evidence_quote": event.get("evidence_quote") or "",
            }
        ]

    snap_paths: list[str] = []
    for idx, src in enumerate(raw_sources):
        sp = str(src.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "").strip()
        snap_paths.append(sp)

    def _read_snap(rel: str) -> str:
        if not rel:
            return ""
        try:
            raw = archive.storage.read_text(rel) or ""
            return _strip_snapshot_boilerplate(raw)
        except Exception:
            return ""

    unique_paths = list(dict.fromkeys(p for p in snap_paths if p))
    snap_map: dict[str, str] = {}
    if len(unique_paths) > 1 and archive.storage.backend_name == "gdrive":
        with ThreadPoolExecutor(max_workers=min(4, len(unique_paths))) as pool:
            futs = {pool.submit(_read_snap, p): p for p in unique_paths}
            for fut, p in futs.items():
                try:
                    snap_map[p] = fut.result()
                except Exception:
                    snap_map[p] = ""
    else:
        for p in unique_paths:
            snap_map[p] = _read_snap(p)

    docs: list[dict[str, Any]] = []
    for idx, src in enumerate(raw_sources):
        sp = snap_paths[idx]
        snap_text = snap_map.get(sp, "")
        fallback_parts = [
            str(src.get("title") or ""),
            str(src.get("evidence_quote") or ""),
            str(event.get("summary") or "") if idx == 0 else "",
            " ".join(str(x) for x in (event.get("summary_points") or [])) if idx == 0 else "",
        ]
        analysis_text = snap_text or "\n".join(p.strip() for p in fallback_parts if p and p.strip())
        paras = _split_paragraphs(snap_text or analysis_text)
        docs.append(
            {
                "source_id": str(src.get("source_id") or f"{event.get('event_id', 'evt')}_s{idx + 1}"),
                "source_name": str(src.get("source_name") or f"Source {idx + 1}"),
                "source_channel": str(src.get("source_channel") or event.get("source_channel") or ""),
                "published_at": str(src.get("published_at") or event.get("published_at") or ""),
                "original_url": str(src.get("original_url") or ""),
                "snapshot_path": sp,
                "role": str(src.get("role") or ("PRIMARY" if idx == 0 else "CORROBORATING")),
                "content_type": str(src.get("content_type") or event.get("content_type") or "html"),
                "title": str(src.get("title") or ""),
                "evidence_quote": str(src.get("evidence_quote") or ""),
                "snapshot_text": snap_text,
                "analysis_text": analysis_text,
                "has_snapshot": bool(snap_text),
                "char_count": len(analysis_text),
                "paragraph_count": len(paras),
            }
        )
    return docs


def _extract_sources_meta_light(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Build lightweight sources metadata from event record without reading snapshot bodies."""
    raw_sources = event.get("sources") or []
    if not raw_sources:
        raw_sources = [
            {
                "source_id": f"{event.get('event_id', 'evt')}_s1",
                "source_name": event.get("source_name") or "Source",
                "source_channel": event.get("source_channel") or "MAINSTREAM_MEDIA",
                "published_at": event.get("published_at") or event.get("published_date") or "",
                "original_url": event.get("original_url") or "",
                "snapshot_path": event.get("snapshot_path") or "",
                "role": "PRIMARY",
                "content_type": event.get("content_type") or "html",
            }
        ]
    out: list[dict[str, Any]] = []
    for idx, src in enumerate(raw_sources):
        sp = str(src.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "").strip()
        out.append(
            {
                "source_id": str(src.get("source_id") or f"{event.get('event_id', 'evt')}_s{idx + 1}"),
                "source_name": str(src.get("source_name") or f"Source {idx + 1}"),
                "source_channel": str(src.get("source_channel") or event.get("source_channel") or ""),
                "published_at": str(src.get("published_at") or event.get("published_at") or ""),
                "original_url": str(src.get("original_url") or ""),
                "role": str(src.get("role") or ("PRIMARY" if idx == 0 else "CORROBORATING")),
                "content_type": str(src.get("content_type") or event.get("content_type") or "html"),
                "has_snapshot": bool(sp),
                "char_count": 0,
                "paragraph_count": 0,
            }
        )
    return out


def _build_sources_meta_from_docs(source_docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "source_id": d["source_id"],
            "source_name": d["source_name"],
            "source_channel": d["source_channel"],
            "published_at": d["published_at"],
            "original_url": d["original_url"],
            "role": d["role"],
            "content_type": d["content_type"],
            "has_snapshot": d["has_snapshot"],
            "char_count": d["char_count"],
            "paragraph_count": d["paragraph_count"],
        }
        for d in source_docs
    ]


def _compute_fingerprint(
    event: dict[str, Any],
    *,
    has_llm: bool,
    graph_min_sources: int,
) -> str:
    """Compute a deterministic cache fingerprint purely from event metadata (zero snapshot I/O)."""
    h = hashlib.sha256()
    h.update(f"{ANALYSIS_SCHEMA_VERSION}|gmin={graph_min_sources}".encode("utf-8"))
    h.update(b"|llm=" + (b"1" if has_llm else b"0"))
    h.update(
        f"|{event.get('event_id', '')}|{event.get('last_updated_at', '')}|{event.get('title', '')}".encode("utf-8")
    )
    raw_sources = event.get("sources") or []
    if raw_sources:
        for idx, s in enumerate(raw_sources):
            sid = str(s.get("source_id") or f"{event.get('event_id', 'evt')}_s{idx + 1}")
            sname = str(s.get("source_name") or "")
            surl = str(s.get("original_url") or "")
            sp = str(s.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "")
            spub = str(s.get("published_at") or "")
            h.update(f"|{sid}:{sname}:{surl}:{sp}:{spub}".encode("utf-8"))
    else:
        h.update(
            f"|{event.get('source_name', '')}:{event.get('original_url', '')}:{event.get('snapshot_path', '')}".encode(
                "utf-8"
            )
        )
    return h.hexdigest()[:20]


def _make_bundle_item(
    event: dict[str, Any],
    fingerprint: str,
    analysis_data: dict[str, Any],
    sources_meta: list[dict[str, Any]],
) -> dict[str, Any]:
    clean_analysis = dict(analysis_data)
    clean_analysis["from_cache"] = True
    return {
        "event_id": str(event.get("event_id") or ""),
        "fingerprint": fingerprint,
        "last_updated_at": str(event.get("last_updated_at") or ""),
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "sources": sources_meta,
        "analysis": clean_analysis,
    }


def _is_analysis_cache_acceptable(analysis: dict[str, Any], *, require_llm: bool) -> bool:
    """When an LLM key is configured, reject degraded heuristic fallback caches so they auto-heal."""
    if not isinstance(analysis, dict):
        return False
    if bool(analysis.get("degraded_fallback")):
        return False
    if require_llm and analysis.get("analysis_mode") != "llm":
        return False
    return True


def _extract_cached_payload(
    raw_record: dict[str, Any] | None,
    fingerprint: str,
    *,
    require_llm: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]] | None] | None:
    if not isinstance(raw_record, dict):
        return None
    if raw_record.get("fingerprint") != fingerprint:
        return None
    analysis = raw_record.get("analysis")
    if not isinstance(analysis, dict):
        return None
    if not _is_analysis_cache_acceptable(analysis, require_llm=require_llm):
        return None
    sources = raw_record.get("sources")
    return dict(analysis), (list(sources) if isinstance(sources, list) and sources else None)


def build_event_analysis(
    archive: ArchiveEngine,
    llm: Any,
    cfg: Settings,
    event_id: str,
    *,
    section: str = "all",
    force_refresh: bool = False,
    graph_min_sources: int | None = None,
    preloaded_event: dict[str, Any] | None = None,
    preloaded_dimensions: list[dict[str, Any]] | None = None,
    preloaded_cache: dict[str, Any] | None = None,
    mark_pregenerated: bool = False,
    parallel_sections: bool = True,
) -> dict[str, Any] | None:
    """Build or load cached adaptive reading analysis with zero-snapshot-I/O cache fast-path.

    ``section``:
      - ``"all"`` (default): Ensures BOTH News (新闻) and Detail (对照) are ready.
      - ``"news"``: News summary, adaptive bullets, attributed quote, and keyword-phrase outlook.
      - ``"detail"``: Structured source comparison/breakdown (graph mode only when
        ``source_count >= graph_min_sources``, no superset translation, no strategic outlook).
    """
    req_section = str(section or "all").strip().lower()
    if req_section not in ("news", "detail", "all"):
        req_section = "all"

    gmin = max(2, int(graph_min_sources)) if graph_min_sources is not None else get_detail_graph_min_sources()
    has_llm = bool(getattr(llm, "has_gemini_key", False))
    cache_rel = f"{ANALYSIS_CACHE_DIR_REL}/{event_id}.json"

    should_read_cache = (not force_refresh) or (req_section == "detail")
    event = preloaded_event
    dimensions = preloaded_dimensions
    disk_cache: dict[str, Any] | None = None

    # Fast-check in-memory bundle / LRU before reading disk cache if event is already preloaded
    want_news_pre = req_section in ("news", "all")
    want_detail_pre = req_section in ("detail", "all")
    if event is not None and dimensions is not None:
        fp_pre = _compute_fingerprint(event, has_llm=has_llm, graph_min_sources=gmin)
        mem_key_pre = f"{archive.settings.base_dir}:{event_id}:{fp_pre}"
        quick_hit = _mem_cache_get(mem_key_pre) if should_read_cache else None
        if quick_hit is not None and not _is_analysis_cache_acceptable(
            quick_hit.get("analysis") if isinstance(quick_hit, dict) else {},
            require_llm=has_llm,
        ):
            quick_hit = None
        if quick_hit is None and should_read_cache and preloaded_cache is not None:
            parsed_pre = _extract_cached_payload(preloaded_cache, fp_pre, require_llm=has_llm)
            if parsed_pre is not None:
                quick_hit = {"analysis": parsed_pre[0], "sources": parsed_pre[1]}
        quick_an = (quick_hit or {}).get("analysis") if isinstance(quick_hit, dict) else None
        quick_complete = bool(
            isinstance(quick_an, dict)
            and _is_analysis_cache_acceptable(quick_an, require_llm=has_llm)
            and ((not want_news_pre) or (quick_an.get("news_ready") and quick_an.get("news")))
            and ((not want_detail_pre) or (quick_an.get("detail_ready") and quick_an.get("detail")))
        )
        if not quick_complete and should_read_cache:
            try:
                disk_cache = archive.storage.read_json(cache_rel)
            except Exception:
                disk_cache = None
    elif archive.storage.backend_name == "gdrive":
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_ev = pool.submit(archive.find_event_by_id, event_id) if event is None else None
            fut_dims = pool.submit(load_dimensions, cfg) if dimensions is None else None
            fut_cache = (
                pool.submit(archive.storage.read_json, cache_rel)
                if (should_read_cache and preloaded_cache is None)
                else None
            )
            if fut_ev is not None:
                event = fut_ev.result()
            if fut_dims is not None:
                dimensions = fut_dims.result()
            if fut_cache is not None:
                try:
                    disk_cache = fut_cache.result()
                except Exception:
                    disk_cache = None
    else:
        if event is None:
            event = archive.find_event_by_id(event_id)
        if dimensions is None:
            dimensions = load_dimensions(cfg)
        if should_read_cache and preloaded_cache is None:
            try:
                disk_cache = archive.storage.read_json(cache_rel)
            except Exception:
                disk_cache = None

    if not event:
        return None
    if dimensions is None:
        dimensions = load_dimensions(cfg)

    fingerprint = _compute_fingerprint(event, has_llm=has_llm, graph_min_sources=gmin)
    mem_key = f"{archive.settings.base_dir}:{event_id}:{fingerprint}"

    cached_entry: dict[str, Any] | None = None
    cached_sources: list[dict[str, Any]] | None = None
    if should_read_cache:
        mem_hit = _mem_cache_get(mem_key)
        if (
            mem_hit is not None
            and isinstance(mem_hit.get("analysis"), dict)
            and _is_analysis_cache_acceptable(mem_hit["analysis"], require_llm=has_llm)
        ):
            cached_entry = dict(mem_hit["analysis"])
            if isinstance(mem_hit.get("sources"), list) and mem_hit["sources"]:
                cached_sources = list(mem_hit["sources"])

        if cached_entry is None and preloaded_cache is not None:
            parsed = _extract_cached_payload(preloaded_cache, fingerprint, require_llm=has_llm)
            if parsed is not None:
                cached_entry, cached_sources = parsed
                _mem_cache_put(mem_key, {"analysis": cached_entry, "sources": cached_sources})

        if cached_entry is None:
            mem_bundle = _bundle_mem_get(archive)
            if isinstance(mem_bundle, dict) and mem_bundle.get("graph_min_sources") == gmin:
                b_item = (mem_bundle.get("items") or {}).get(event_id)
                parsed = _extract_cached_payload(b_item, fingerprint, require_llm=has_llm)
                if parsed is not None:
                    cached_entry, cached_sources = parsed
                    _mem_cache_put(mem_key, {"analysis": cached_entry, "sources": cached_sources})

        if cached_entry is None and disk_cache is not None:
            parsed = _extract_cached_payload(disk_cache, fingerprint, require_llm=has_llm)
            if parsed is not None:
                cached_entry, cached_sources = parsed
                _mem_cache_put(mem_key, {"analysis": cached_entry, "sources": cached_sources})

    want_news = req_section in ("news", "all")
    want_detail = req_section in ("detail", "all")

    news_ready = bool(cached_entry and cached_entry.get("news_ready") and cached_entry.get("news"))
    detail_ready = bool(cached_entry and cached_entry.get("detail_ready") and cached_entry.get("detail"))

    need_gen_news = want_news and (force_refresh or not news_ready)
    need_gen_detail = want_detail and (force_refresh or not detail_ready)

    analysis_data: dict[str, Any] = dict(cached_entry) if cached_entry else {}
    cached_was_llm = bool(cached_entry and cached_entry.get("analysis_mode") == "llm")

    if not need_gen_news and not need_gen_detail:
        # Zero-snapshot-I/O fast-path cache hit
        analysis_data["from_cache"] = True
        sources_meta = cached_sources or _extract_sources_meta_light(event)
    else:
        # Load snapshot bodies ONLY when generation is actually needed
        source_docs = _load_source_documents(archive, event)
        sources_meta = _build_sources_meta_from_docs(source_docs)

        news_res: tuple[dict[str, Any], dict[str, Any]] | None = None
        detail_res: dict[str, Any] | None = None
        news_llm_ok = bool(news_ready and cached_was_llm)
        detail_llm_ok = bool(detail_ready and cached_was_llm)

        if has_llm and need_gen_news and need_gen_detail and parallel_sections:
            # Interactive single-event load: generate News and Detail concurrently to halve latency
            from backend.budget_manager import bind_cost_session, get_active_cost_session

            parent_cost_session = get_active_cost_session()

            def _run_news_bound() -> tuple[dict[str, Any], dict[str, Any]] | None:
                with bind_cost_session(parent_cost_session):
                    return _build_llm_news(llm, event, source_docs)

            def _run_detail_bound() -> dict[str, Any] | None:
                with bind_cost_session(parent_cost_session):
                    return _build_llm_detail(llm, event, source_docs, graph_min_sources=gmin)

            with ThreadPoolExecutor(max_workers=2) as gen_pool:
                fut_news = gen_pool.submit(_run_news_bound)
                fut_detail = gen_pool.submit(_run_detail_bound)
                try:
                    news_res = fut_news.result()
                    if news_res is not None:
                        news_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM news analysis failed for %s: %s", event_id, exc)
                    news_res = None
                try:
                    detail_res = fut_detail.result()
                    if detail_res is not None:
                        detail_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM detail analysis failed for %s: %s", event_id, exc)
                    detail_res = None
        else:
            if has_llm and need_gen_news:
                try:
                    news_res = _build_llm_news(llm, event, source_docs)
                    if news_res is not None:
                        news_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM news analysis failed for %s: %s", event_id, exc)
                    news_res = None
            if has_llm and need_gen_detail:
                try:
                    detail_res = _build_llm_detail(llm, event, source_docs, graph_min_sources=gmin)
                    if detail_res is not None:
                        detail_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM detail analysis failed for %s: %s", event_id, exc)
                    detail_res = None

        # 1. Finalize News if needed (or if Detail needs baseline news bullets for heuristic fallback)
        if need_gen_news or not analysis_data.get("news"):
            if news_res is None:
                news_res = _build_heuristic_news(event, source_docs)
            analysis_data["news"] = news_res[0]
            analysis_data["strategic_outlook"] = news_res[1]
            analysis_data["news_ready"] = True

        # 2. Finalize Detail if needed
        if need_gen_detail:
            if detail_res is None:
                detail_res = _build_heuristic_detail(
                    event,
                    source_docs,
                    analysis_data["news"],
                    graph_min_sources=gmin,
                )
            analysis_data["detail"] = detail_res
            analysis_data["detail_ready"] = True

        is_degraded_fallback = has_llm and (
            (want_news and not news_llm_ok) or (want_detail and not detail_llm_ok)
        )
        all_requested_llm = has_llm and (not is_degraded_fallback)

        analysis_data["analysis_mode"] = "llm" if all_requested_llm else "heuristic"
        analysis_data["degraded_fallback"] = bool(is_degraded_fallback)
        analysis_data["from_cache"] = False
        analysis_data["pregenerated"] = bool(mark_pregenerated and not is_degraded_fallback)
        analysis_data["generated_at"] = utc_now_iso()

        if is_degraded_fallback:
            # Never poison persistent Drive cache or 30d bundle with a transient LLM failure fallback
            logger.warning(
                "Skipping persistent cache write for degraded heuristic fallback on %s "
                "(news_llm_ok=%s, detail_llm_ok=%s)",
                event_id,
                news_llm_ok,
                detail_llm_ok,
            )
        else:
            _mem_cache_put(mem_key, {"analysis": analysis_data, "sources": sources_meta})
            persisted_doc = {
                "event_id": event_id,
                "fingerprint": fingerprint,
                "last_updated_at": str(event.get("last_updated_at") or ""),
                "schema_version": ANALYSIS_SCHEMA_VERSION,
                "sources": sources_meta,
                "analysis": analysis_data,
            }
            try:
                archive.storage.write_json(cache_rel, persisted_doc, indent=2)
            except Exception as exc:
                logger.debug("Skipping analysis cache write for %s: %s", event_id, exc)

            if analysis_data.get("news_ready") and analysis_data.get("detail_ready"):
                _bundle_mem_patch_item(
                    archive,
                    event_id,
                    _make_bundle_item(event, fingerprint, analysis_data, sources_meta),
                )

    return {
        "event_id": event_id,
        "event": event,
        "dimensions": dimensions,
        "storage_backend": archive.storage.backend_name,
        "sources": sources_meta,
        "analysis": analysis_data,
    }


def rebuild_analysis_bundle_30d(
    archive: ArchiveEngine,
    llm: Any,
    cfg: Settings,
    *,
    active_events: list[dict[str, Any]] | None = None,
    generated_items: dict[str, dict[str, Any]] | None = None,
    existing_bundle: dict[str, Any] | None = None,
    graph_min_sources: int | None = None,
) -> dict[str, Any]:
    """Build and persist the consolidated ``analytics/analysis_bundle_30d.json`` for active events."""
    gmin = max(2, int(graph_min_sources)) if graph_min_sources is not None else get_detail_graph_min_sources()
    has_llm = bool(getattr(llm, "has_gemini_key", False))

    if active_events is None:
        feed, _ = archive.load_active_feed(include_embeddings=False)
        active_events = list(feed.get("events") or [])

    if existing_bundle is None:
        try:
            existing_bundle = archive.storage.read_json(ANALYSIS_BUNDLE_REL)
        except Exception:
            existing_bundle = None

    existing_items = (
        existing_bundle.get("items")
        if isinstance(existing_bundle, dict) and isinstance(existing_bundle.get("items"), dict)
        else {}
    )
    fresh_items = generated_items or {}

    items: dict[str, dict[str, Any]] = {}
    missing_for_disk: list[tuple[dict[str, Any], str]] = []

    for ev in active_events:
        eid = str(ev.get("event_id") or "").strip()
        if not eid:
            continue
        fp = _compute_fingerprint(ev, has_llm=has_llm, graph_min_sources=gmin)

        cand = fresh_items.get(eid) or existing_items.get(eid)
        parsed = _extract_cached_payload(cand, fp, require_llm=has_llm)
        if parsed is not None:
            an, srcs = parsed
            if an.get("news_ready") or an.get("detail_ready"):
                items[eid] = _make_bundle_item(ev, fp, an, srcs or _extract_sources_meta_light(ev))
                continue

        mem_hit = _mem_cache_get(f"{archive.settings.base_dir}:{eid}:{fp}")
        if (
            mem_hit is not None
            and isinstance(mem_hit.get("analysis"), dict)
            and _is_analysis_cache_acceptable(mem_hit["analysis"], require_llm=has_llm)
        ):
            an = mem_hit["analysis"]
            if an.get("news_ready") or an.get("detail_ready"):
                srcs = mem_hit.get("sources") or _extract_sources_meta_light(ev)
                items[eid] = _make_bundle_item(ev, fp, an, srcs)
                continue

        missing_for_disk.append((ev, fp))

    if missing_for_disk:
        def _read_disk_entry(pair: tuple[dict[str, Any], str]) -> tuple[str, dict[str, Any] | None]:
            ev_obj, fp_val = pair
            eid_val = str(ev_obj.get("event_id") or "")
            try:
                raw = archive.storage.read_json(f"{ANALYSIS_CACHE_DIR_REL}/{eid_val}.json")
            except Exception:
                return eid_val, None
            parsed_d = _extract_cached_payload(raw, fp_val, require_llm=has_llm)
            if parsed_d is None:
                return eid_val, None
            an_d, srcs_d = parsed_d
            if not (an_d.get("news_ready") or an_d.get("detail_ready")):
                return eid_val, None
            return eid_val, _make_bundle_item(ev_obj, fp_val, an_d, srcs_d or _extract_sources_meta_light(ev_obj))

        if len(missing_for_disk) > 1 and archive.storage.backend_name == "gdrive":
            with ThreadPoolExecutor(max_workers=min(4, len(missing_for_disk))) as pool:
                for eid_val, item_obj in pool.map(_read_disk_entry, missing_for_disk):
                    if item_obj is not None:
                        items[eid_val] = item_obj
        else:
            for pair in missing_for_disk:
                eid_val, item_obj = _read_disk_entry(pair)
                if item_obj is not None:
                    items[eid_val] = item_obj

    bundle_payload: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "graph_min_sources": gmin,
        "has_llm": has_llm,
        "total_active": len(active_events),
        "ready_count": len(items),
        "items": items,
    }
    try:
        archive.storage.write_json(ANALYSIS_BUNDLE_REL, bundle_payload, indent=None)
    except Exception as exc:
        logger.warning("Failed to persist analysis bundle %s: %s", ANALYSIS_BUNDLE_REL, exc)
    _bundle_mem_put(archive, bundle_payload)
    return bundle_payload


def load_analysis_bundle_30d(
    archive: ArchiveEngine,
    cfg: Settings,
    llm: Any,
    *,
    force_reload: bool = False,
    graph_min_sources: int | None = None,
) -> dict[str, Any]:
    """Load the pre-generated active-30d dual-tab analysis bundle for instant frontend hydration."""
    gmin = max(2, int(graph_min_sources)) if graph_min_sources is not None else get_detail_graph_min_sources()
    has_llm = bool(getattr(llm, "has_gemini_key", False))

    if not force_reload:
        mem_bundle = _bundle_mem_get(archive)
        if (
            isinstance(mem_bundle, dict)
            and mem_bundle.get("schema_version") == ANALYSIS_SCHEMA_VERSION
            and mem_bundle.get("graph_min_sources") == gmin
            and bool(mem_bundle.get("has_llm", False)) == has_llm
        ):
            return mem_bundle

    try:
        raw = archive.storage.read_json(ANALYSIS_BUNDLE_REL)
    except Exception:
        raw = None

    if (
        isinstance(raw, dict)
        and raw.get("schema_version") == ANALYSIS_SCHEMA_VERSION
        and raw.get("graph_min_sources") == gmin
        and bool(raw.get("has_llm", False)) == has_llm
        and isinstance(raw.get("items"), dict)
    ):
        clean_items = {
            eid: item
            for eid, item in raw["items"].items()
            if isinstance(item, dict)
            and _is_analysis_cache_acceptable(
                item.get("analysis") if isinstance(item.get("analysis"), dict) else {},
                require_llm=has_llm,
            )
        }
        cleaned = {**raw, "items": clean_items, "ready_count": len(clean_items)}
        _bundle_mem_put(archive, cleaned)
        return cleaned

    empty_bundle = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "generated_at": "",
        "graph_min_sources": gmin,
        "has_llm": has_llm,
        "total_active": 0,
        "ready_count": 0,
        "items": {},
    }
    _bundle_mem_put(archive, empty_bundle)
    return empty_bundle


def pregenerate_event_analyses(
    archive: ArchiveEngine,
    llm: Any,
    cfg: Settings,
    event_ids: list[str],
    *,
    section: str = "all",
    section_by_event_id: dict[str, str] | None = None,
    max_events: int | None = None,
    max_workers: int = 2,
    budget_seconds: float = 360.0,
    rebuild_bundle: bool = True,
) -> dict[str, Any]:
    """Pre-generate News (新闻) and/or Detail (对照) analyses during daily batch / scoped jobs.

    Supports tiered per-event section routing via ``section_by_event_id`` (e.g. ``"all"`` for today's
    touched & ★4–5 high-priority cards, ``"news"`` for regular ★1–3 cards whose Detail tab loads on demand).
    """
    started = time.monotonic()
    req_section = str(section or "all").strip().lower()
    if req_section not in ("news", "detail", "all"):
        req_section = "all"

    sec_map: dict[str, str] = {}
    if isinstance(section_by_event_id, dict):
        for k, v in section_by_event_id.items():
            sv = str(v or "").strip().lower()
            if sv in ("news", "detail", "all"):
                sec_map[str(k).strip()] = sv

    def _section_for(eid: str) -> str:
        return sec_map.get(eid, req_section)

    unique_ids = list(dict.fromkeys(str(eid).strip() for eid in (event_ids or []) if str(eid).strip()))
    targets = unique_ids if max_events is None else unique_ids[: max(0, int(max_events))]
    tiered_mode = bool(sec_map) and len({_section_for(eid) for eid in targets}) > 1
    full_dual_targets_count = sum(1 for eid in targets if _section_for(eid) == "all")
    news_only_targets_count = sum(1 for eid in targets if _section_for(eid) == "news")

    if not targets:
        return {
            "section": "tiered" if tiered_mode else req_section,
            "tiered_mode": tiered_mode,
            "full_dual_targets_count": 0,
            "news_only_targets_count": 0,
            "attempted": 0,
            "generated": 0,
            "cache_hits": 0,
            "failed": 0,
            "skipped_budget": 0,
            "bundle_ready_count": 0,
            "elapsed_seconds": 0.0,
        }

    gmin = get_detail_graph_min_sources()
    has_llm = bool(getattr(llm, "has_gemini_key", False))

    # Preload shared metadata & existing bundle once to avoid N redundant Drive reads
    if archive.storage.backend_name == "gdrive":
        with ThreadPoolExecutor(max_workers=3) as init_pool:
            fut_feed = init_pool.submit(archive.load_active_feed, include_embeddings=False)
            fut_dims = init_pool.submit(load_dimensions, cfg)
            fut_bundle = init_pool.submit(archive.storage.read_json, ANALYSIS_BUNDLE_REL)
            active_feed, _ = fut_feed.result()
            dimensions = fut_dims.result()
            try:
                existing_bundle = fut_bundle.result()
            except Exception:
                existing_bundle = None
    else:
        active_feed, _ = archive.load_active_feed(include_embeddings=False)
        dimensions = load_dimensions(cfg)
        try:
            existing_bundle = archive.storage.read_json(ANALYSIS_BUNDLE_REL)
        except Exception:
            existing_bundle = None

    active_events = list((active_feed or {}).get("events") or [])
    active_by_id = {str(ev.get("event_id") or ""): ev for ev in active_events if ev.get("event_id")}
    bundle_items = (
        existing_bundle.get("items")
        if isinstance(existing_bundle, dict)
        and existing_bundle.get("schema_version") == ANALYSIS_SCHEMA_VERSION
        and existing_bundle.get("graph_min_sources") == gmin
        and bool(existing_bundle.get("has_llm", False)) == has_llm
        and isinstance(existing_bundle.get("items"), dict)
        else {}
    )

    generated = 0
    cache_hits = 0
    failed = 0
    skipped_budget = 0
    generated_items: dict[str, dict[str, Any]] = {}
    items_lock = threading.Lock()

    # Separate instant bundle hits from events that need disk check / generation
    pending_targets: list[str] = []
    for eid in targets:
        ev_sec = _section_for(eid)
        want_news = ev_sec in ("news", "all")
        want_detail = ev_sec in ("detail", "all")
        ev_obj = active_by_id.get(eid)
        if ev_obj is not None and eid in bundle_items:
            fp = _compute_fingerprint(ev_obj, has_llm=has_llm, graph_min_sources=gmin)
            parsed = _extract_cached_payload(bundle_items[eid], fp, require_llm=has_llm)
            if parsed is not None:
                an_cached, _ = parsed
                n_ok = (not want_news) or bool(an_cached.get("news_ready") and an_cached.get("news"))
                d_ok = (not want_detail) or bool(an_cached.get("detail_ready") and an_cached.get("detail"))
                if n_ok and d_ok:
                    cache_hits += 1
                    continue
        pending_targets.append(eid)

    from backend.budget_manager import bind_cost_session, get_active_cost_session

    parent_cost_session = get_active_cost_session()

    def _cost_capped() -> bool:
        return bool(parent_cost_session is not None and parent_cost_session.is_hard_capped())

    def _run_one(eid: str) -> str:
        with bind_cost_session(parent_cost_session):
            ev_sec = _section_for(eid)
            want_n = ev_sec in ("news", "all")
            want_d = ev_sec in ("detail", "all")
            ev_obj = active_by_id.get(eid)
            res = build_event_analysis(
                archive,
                llm,
                cfg,
                eid,
                section=ev_sec,
                force_refresh=False,
                graph_min_sources=gmin,
                preloaded_event=ev_obj,
                preloaded_dimensions=dimensions,
                preloaded_cache=bundle_items.get(eid),
                mark_pregenerated=True,
                parallel_sections=False,
            )
            if not res:
                return "failed"
            an_res = res.get("analysis") or {}
            if an_res.get("degraded_fallback"):
                return "failed"
            ev_res = res.get("event") or ev_obj
            n_ready = (not want_n) or bool(an_res.get("news_ready"))
            d_ready = (not want_d) or bool(an_res.get("detail_ready"))
            if (
                ev_res
                and n_ready
                and d_ready
                and (an_res.get("news_ready") or an_res.get("detail_ready"))
                and _is_analysis_cache_acceptable(an_res, require_llm=has_llm)
            ):
                fp_res = _compute_fingerprint(ev_res, has_llm=has_llm, graph_min_sources=gmin)
                with items_lock:
                    generated_items[eid] = _make_bundle_item(
                        ev_res, fp_res, an_res, res.get("sources") or _extract_sources_meta_light(ev_res)
                    )
            return "cache_hit" if an_res.get("from_cache") else "generated"

    def _record_status(status: str) -> None:
        nonlocal generated, cache_hits, failed
        if status == "generated":
            generated += 1
        elif status == "cache_hit":
            cache_hits += 1
        else:
            failed += 1

    workers = max(1, min(int(max_workers), len(pending_targets) or 1))
    if pending_targets:
        if workers == 1 or not has_llm:
            for idx, eid in enumerate(pending_targets):
                if (budget_seconds > 0 and (time.monotonic() - started) >= budget_seconds) or _cost_capped():
                    skipped_budget = len(pending_targets) - idx
                    break
                try:
                    _record_status(_run_one(eid))
                except Exception as exc:
                    logger.warning("Pre-generating analysis failed for %s: %s", eid, exc)
                    failed += 1
        else:
            # Bounded sliding-window pool: strictly enforces budget_seconds & cost hard cap
            with ThreadPoolExecutor(max_workers=workers) as pool:
                in_flight: dict[Any, str] = {}
                next_idx = 0
                total_pending = len(pending_targets)

                while next_idx < total_pending or in_flight:
                    while next_idx < total_pending and len(in_flight) < workers:
                        if (budget_seconds > 0 and (time.monotonic() - started) >= budget_seconds) or _cost_capped():
                            skipped_budget = total_pending - next_idx
                            next_idx = total_pending
                            break
                        eid = pending_targets[next_idx]
                        next_idx += 1
                        in_flight[pool.submit(_run_one, eid)] = eid

                    if not in_flight:
                        break

                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done:
                        eid = in_flight.pop(fut)
                        try:
                            _record_status(fut.result())
                        except Exception as exc:
                            logger.warning("Pre-generating analysis failed for %s: %s", eid, exc)
                            failed += 1

    bundle_ready_count = len(bundle_items)
    if rebuild_bundle and active_events:
        bundle_needs_write = (
            bool(generated_items)
            or not isinstance(existing_bundle, dict)
            or existing_bundle.get("schema_version") != ANALYSIS_SCHEMA_VERSION
            or existing_bundle.get("graph_min_sources") != gmin
            or len(bundle_items) != len(active_events)
        )
        if bundle_needs_write:
            rebuilt = rebuild_analysis_bundle_30d(
                archive,
                llm,
                cfg,
                active_events=active_events,
                generated_items=generated_items,
                existing_bundle=existing_bundle if bundle_items else None,
                graph_min_sources=gmin,
            )
            bundle_ready_count = int(rebuilt.get("ready_count", 0))

    elapsed = round(time.monotonic() - started, 2)
    summary = {
        "section": "tiered" if tiered_mode else req_section,
        "tiered_mode": tiered_mode,
        "full_dual_targets_count": full_dual_targets_count,
        "news_only_targets_count": news_only_targets_count,
        "attempted": generated + cache_hits + failed,
        "generated": generated,
        "cache_hits": cache_hits,
        "failed": failed,
        "skipped_budget": skipped_budget,
        "bundle_ready_count": bundle_ready_count,
        "elapsed_seconds": elapsed,
    }
    logger.info("Event analysis pre-generation finished: %s", summary)
    return summary


def pregenerate_news_analyses(
    archive: ArchiveEngine,
    llm: Any,
    cfg: Settings,
    event_ids: list[str],
    *,
    section: str = "all",
    max_events: int | None = None,
    max_workers: int = 2,
    budget_seconds: float = 360.0,
    rebuild_bundle: bool = True,
) -> dict[str, Any]:
    """Backwards-compatible alias for ``pregenerate_event_analyses()`` (now pre-generates News + Detail)."""
    return pregenerate_event_analyses(
        archive,
        llm,
        cfg,
        event_ids,
        section=section,
        max_events=max_events,
        max_workers=max_workers,
        budget_seconds=budget_seconds,
        rebuild_bundle=rebuild_bundle,
    )
