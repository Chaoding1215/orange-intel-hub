"""Adaptive Event Analysis Engine for Standalone /analysis Reading View.

Generates two structured reading modes for any archived or active event:
1. ``news`` (新闻): One-screen concise executive summary + content-adaptive bold-lead bullets
   (no rigid fixed template; word count budgeted for single-screen reading).
2. ``detail`` (详细):
   - ``MULTI_SOURCE_COMPARE``: Convergence-to-divergence graph data (unified shared facts
     + per-source differentiated points + optional discrepancies) when 2+ sources contribute
     materially distinct facts.
   - ``SUPERSET_TRANSLATION``: Paragraph-by-paragraph Chinese full translation of the superset
     source when there is only 1 source, all sources are convergent/identical, or one source
     is a superset covering all material facts of the others without meaningful differentiation.
3. ``strategic_outlook``: Strategic significance & future impact (placed at the bottom of the page).
"""

from __future__ import annotations

import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor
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

ANALYSIS_SCHEMA_VERSION = "v1"
ANALYSIS_CACHE_DIR_REL = "analytics/analysis_views"


# ---------------------------------------------------------------------------
# Pydantic Schemas for Gemini Structured Output
# ---------------------------------------------------------------------------


class NewsBulletSchema(BaseModel):
    phrase: str = Field(description="2-8字加粗结论或议题短语（根据内容动态提炼，禁止套用固定模板）")
    detail: str = Field(description="25-85字高信息密度事实陈述，保留关键数字、主体与时间节点")


class NewsViewSchema(BaseModel):
    lead_summary: str = Field(description="60-130字导语摘要，一段话交代核心事件、主体、规模与节点")
    bullets: list[NewsBulletSchema] = Field(
        default_factory=list,
        description="4-7条灵活适配内容的要点，总字数（含导语）严格控制在280-480字以确保一屏完整呈现",
    )


class ConsensusPointSchema(BaseModel):
    label: str = Field(description="2-8字归一共识短语")
    statement: str = Field(description="多信源共同印证的统一事实陈述")
    confirmed_by: list[str] = Field(default_factory=list, description="印证该事实的信源名称列表")


class DiffPointSchema(BaseModel):
    tag: str = Field(default="独家细节", description="标签：独家细节 / 数据补充 / 背景延伸 / 口径差异")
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
    detail_mode: Literal["MULTI_SOURCE_COMPARE", "SUPERSET_TRANSLATION"]
    mode_reason: str = Field(description="一句话中文说明为何采用多源对比模式或超集全文翻译模式")
    superset_source_id: str = Field(default="", description="若为超集翻译模式，指明作为超集的信源 source_id")
    superset_source_name: str = Field(default="", description="超集信源名称")
    consensus_points: list[ConsensusPointSchema] = Field(default_factory=list)
    source_differences: list[SourceDiffBranchSchema] = Field(default_factory=list)
    discrepancies: list[DiscrepancySchema] = Field(default_factory=list)
    translation_paragraphs: list[str] = Field(
        default_factory=list,
        description="若为 SUPERSET_TRANSLATION 模式，按段落完整准确翻译超集信源正文为流畅中文",
    )


class StrategicOutlookSchema(BaseModel):
    strategic_significance: str = ""
    future_impact: str = ""


class EventAnalysisLLMOutput(BaseModel):
    news: NewsViewSchema
    detail: DetailViewSchema
    strategic_outlook: StrategicOutlookSchema = Field(default_factory=StrategicOutlookSchema)


# ---------------------------------------------------------------------------
# Text Cleaning & Deterministic Containment / Diff Helpers
# ---------------------------------------------------------------------------


def _strip_snapshot_boilerplate(raw_text: str) -> str:
    """Remove snapshot metadata header lines and return clean article body text."""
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
        if skip_header:
            if not s:
                continue
            if (
                s.startswith("# ")
                or s.startswith("- **Source URL**")
                or s.startswith("- **Source Name**")
                or s.startswith("- **Published At**")
                or s.startswith("- **Captured At**")
                or s.startswith("- **Title**")
                or s == "---"
            ):
                continue
            skip_header = False
        body_lines.append(ln)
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
    """Extract normalized multilingual content tokens + numbers for containment analysis."""
    if not text:
        return set()
    low = text.lower()
    tokens: set[str] = set()
    # Latin/alphanumeric words & numbers (len >= 2)
    for tok in re.findall(r"[a-z0-9][a-z0-9.\-%]{1,}", low):
        if tok not in _STOPWORDS and not re.fullmatch(r"\d{1}", tok):
            tokens.add(tok)
    # Chinese character bigrams for CJK overlap estimation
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
    # 1. Respect explicit leading phrase like "交易结构：..." or "市场格局: ..."
    m = re.match(r"^([^：:，,。]{2,10})[：:]\s*(.+)$", s)
    if m:
        phrase = m.group(1).strip()
        detail = m.group(2).strip()
        if phrase and detail:
            return phrase, detail

    # 2. Content-adaptive keyword-to-phrase mapping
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


def detect_superset_or_convergent(
    source_docs: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any], str]:
    """Determine deterministically whether sources are single/convergent/superset-covered.

    Returns:
        (is_superset_mode, superset_source_doc, reason_zh)
    """
    if not source_docs:
        return True, {}, "当前仅存在主归档记录，展示中文全文内容"
    if len(source_docs) == 1:
        s0 = source_docs[0]
        return (
            True,
            s0,
            f"当前事件仅有 1 个核心信源（{s0['source_name']}），直接呈现该信源完整中文内容",
        )

    # Compute token sets & substantive length for each source
    enriched = []
    for doc in source_docs:
        toks = _substantive_tokens(doc.get("analysis_text") or "")
        enriched.append((doc, toks, len(doc.get("analysis_text") or "")))

    # Pick the richest source as superset candidate (by token richness, then char length, then PRIMARY role)
    enriched.sort(
        key=lambda x: (
            len(x[1]),
            x[2],
            1 if x[0].get("role") == "PRIMARY" else 0,
        ),
        reverse=True,
    )
    sup_doc, sup_tokens, _ = enriched[0]

    if not sup_tokens:
        return (
            True,
            sup_doc,
            f"多信源正文均较简短且内容趋同，呈现主信源（{sup_doc['source_name']}）中文内容",
        )

    max_novel_ratio = 0.0
    max_novel_count = 0
    for other_doc, other_tokens, _ in enriched[1:]:
        if not other_tokens:
            continue
        novel = other_tokens - sup_tokens
        ratio = len(novel) / max(1, len(other_tokens))
        if ratio > max_novel_ratio:
            max_novel_ratio = ratio
        if len(novel) > max_novel_count:
            max_novel_count = len(novel)

    # Convergent or superset criterion: other sources add < 22% novel tokens OR fewer than 6 novel substantive tokens
    if max_novel_ratio < 0.22 or max_novel_count < 6:
        if max_novel_ratio < 0.08:
            reason = (
                f"全部 {len(source_docs)} 个信源内容高度趋同，无实质差异化信息，"
                f"已选取内容最完整的「{sup_doc['source_name']}」作为超集信源呈现中文全文"
            )
        else:
            reason = (
                f"「{sup_doc['source_name']}」为全部 {len(source_docs)} 个信源的内容超集，"
                f"其余信源相比之下无显著差异化增量，直接呈现超集信源中文全文"
            )
        return True, sup_doc, reason

    return (
        False,
        sup_doc,
        f"检测到 {len(source_docs)} 个信源在事实细节与视角上存在差异化增量，已按“相同点归一 + 不同点分叉”图状对比呈现",
    )


def _trim_news_to_one_screen(
    lead_summary: str,
    bullets: list[dict[str, str]],
    max_total_chars: int = 520,
    max_bullets: int = 7,
) -> tuple[str, list[dict[str, str]]]:
    """Ensure the News tab stays compact and scannable within a single viewport."""
    lead = normalize_orange_terms(lead_summary or "").strip()
    if len(lead) > 165:
        lead = lead[:162].rstrip("，,；; ") + "…"

    kept: list[dict[str, str]] = []
    budget = max_total_chars - len(lead)
    for b in bullets[:max_bullets]:
        phrase = normalize_orange_terms(str(b.get("phrase") or "")).strip().rstrip("：:")
        detail = normalize_orange_terms(str(b.get("detail") or "")).strip()
        if not detail:
            continue
        if len(detail) > 115:
            detail = detail[:112].rstrip("，,；; ") + "…"
        cost = len(phrase) + len(detail) + 2
        if kept and cost > budget and len(kept) >= 3:
            break
        kept.append({"phrase": phrase or "要点", "detail": detail})
        budget -= cost
    return lead, kept


def _build_heuristic_analysis(
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministic fallback when Gemini key is absent or unavailable."""
    raw_points = [str(p).strip() for p in (event.get("summary_points") or []) if str(p).strip()]
    summary = str(event.get("summary") or "").strip()

    if summary:
        lead_summary = summary
        bullet_candidates = raw_points
    elif raw_points:
        lead_summary = raw_points[0]
        bullet_candidates = raw_points[1:] or raw_points
    else:
        lead_summary = str(event.get("title") or "")
        bullet_candidates = []

    # Supplement bullets from primary snapshot sentences if summary_points is sparse
    if len(bullet_candidates) < 3 and source_docs:
        for sent in _split_sentences(source_docs[0].get("analysis_text") or "")[:6]:
            if sent not in bullet_candidates and sent != lead_summary:
                bullet_candidates.append(sent)
            if len(bullet_candidates) >= 5:
                break

    used_phrases: set[str] = set()
    bullets: list[dict[str, str]] = []
    for idx, item in enumerate(bullet_candidates[:7]):
        phrase, detail = _derive_adaptive_phrase(item, used_phrases, idx)
        used_phrases.add(phrase)
        bullets.append({"phrase": phrase, "detail": detail})

    lead_summary, bullets = _trim_news_to_one_screen(lead_summary, bullets)

    is_superset, sup_doc, reason = detect_superset_or_convergent(source_docs)

    consensus_points: list[dict[str, Any]] = []
    source_differences: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []
    translation_paragraphs: list[str] = []

    if is_superset:
        paras = _split_paragraphs(sup_doc.get("snapshot_text") or sup_doc.get("analysis_text") or "")
        if not paras:
            paras = [p for p in [lead_summary, *[f"{b['phrase']}：{b['detail']}" for b in bullets]] if p]
        translation_paragraphs = [normalize_orange_terms(p) for p in paras[:24]]
    else:
        # Build consensus points from shared tokens / event summary points
        all_names = [d["source_name"] for d in source_docs]
        source_token_sets = {d["source_id"]: _substantive_tokens(d.get("analysis_text") or "") for d in source_docs}

        # Shared sentences / summary points confirmed by >= 2 sources
        for idx, b in enumerate(bullets[:4]):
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

        # Per-source unique sentences not heavily overlapping with other sources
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
                            "tag": "信源视角",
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
                    "unique_points": unique_pts,
                }
            )

    sig = normalize_orange_terms((event.get("strategic_significance") or "").strip())
    impact = normalize_orange_terms((event.get("future_impact") or "").strip())

    char_count = len(lead_summary) + sum(len(b["phrase"]) + len(b["detail"]) for b in bullets)
    return {
        "analysis_mode": "heuristic",
        "news": {
            "lead_summary": lead_summary,
            "bullets": bullets,
            "char_count": char_count,
        },
        "detail": {
            "detail_mode": "SUPERSET_TRANSLATION" if is_superset else "MULTI_SOURCE_COMPARE",
            "mode_reason": reason,
            "superset_source_id": sup_doc.get("source_id", ""),
            "superset_source_name": sup_doc.get("source_name", ""),
            "superset_original_url": sup_doc.get("original_url", ""),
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
            "translation_paragraphs": translation_paragraphs,
            "paragraph_count": len(translation_paragraphs),
        },
        "strategic_outlook": {
            "strategic_significance": sig,
            "future_impact": impact,
        },
    }


def _build_llm_analysis(
    llm: Any,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Use Gemini structured JSON to produce editorial News summary + adaptive Detail view."""
    if not getattr(llm, "has_gemini_key", False):
        return None

    is_single_source = len(source_docs) <= 1
    det_superset, det_sup_doc, _ = detect_superset_or_convergent(source_docs)

    source_blocks: list[str] = []
    for idx, doc in enumerate(source_docs[:5], start=1):
        body = (doc.get("snapshot_text") or doc.get("analysis_text") or "").strip()
        # Keep generous context for the primary/superset source so translation is rich & faithful
        limit = 5500 if (idx == 1 or doc["source_id"] == det_sup_doc.get("source_id")) else 2600
        snippet = body[:limit]
        source_blocks.append(
            f"### 信源 {idx}\n"
            f"- source_id: {doc['source_id']}\n"
            f"- source_name: {doc['source_name']}\n"
            f"- role: {doc.get('role', 'PRIMARY')}\n"
            f"- source_channel: {doc.get('source_channel', '')}\n"
            f"- published_at: {doc.get('published_at', '')}\n"
            f"- original_url: {doc.get('original_url', '')}\n"
            f"- 原文与内容:\n{snippet}\n"
        )

    existing_sig = (event.get("strategic_significance") or "").strip()
    existing_imp = (event.get("future_impact") or "").strip()

    prompt = f"""请基于以下 Orange Group 情报事件及其全部真实信源内容，输出面向电信高管的双视图深度研判 JSON。

## 事件元数据
- 标题：{event.get("title", "")}
- 原语种标题：{event.get("title_original", "")}
- 核心板块：{event.get("primary_bu", "GROUP")}
- 发布日期：{event.get("published_date", "")}
- 现有核心摘要：{event.get("summary", "")}
- 现有要点：{event.get("summary_points", [])}
- 现有战略意义：{existing_sig}
- 现有未来影响：{existing_imp}

## 全部真实信源（共 {len(source_docs)} 个）
{"".join(source_blocks)}

## 严格输出要求
1. **术语归一化（强制）**：`MasOrange` 统一译为 `Orange España`（或 `Orange 西班牙`），`OBS` 统一为 `Orange Business`，`Orange MEA` 统一为 `OMEA`。严禁编造任何未出现在原文中的数字、引语或链接。
2. **新闻视图 (`news`)**：
   - `lead_summary`：一段精炼导语（70-130字），一句话/两句话讲清谁、做了什么、核心规模与时间预期。
   - `bullets`：4-7 条要点，每条由 `phrase`（2-8字加粗短语结论，如「交易结构」「历史参照」「降本来源」「市场格局」「经营压力」「官方表态」「时间线」「技术参数」「监管审批」等）起头，**必须根据信源实际内容灵活提炼，严禁机械套用固定栏目模板**；`detail` 为 30-85 字高密度信息陈述。
   - `lead_summary` 与所有 `bullets` 总字数严格控制在 **300-480 中文字**，确保一屏即可完整扫读。
3. **详细视图 (`detail`)**：
   - {"当前仅 1 个信源，必须设为 `SUPERSET_TRANSLATION`，将超集信源正文按自然段落忠实、流畅地完整翻译为中文（放入 `translation_paragraphs`）。" if is_single_source else "请先严格比较所有信源的事实覆盖关系："}
   - 若多个信源存在实质性差异化内容（各自提供对方未提及的具体数据、背景细节、高管表态或口径分歧），设 `detail_mode = "MULTI_SOURCE_COMPARE"`：
     - `consensus_points`：将多信源共同印证的相同事实归一呈现（每条注明 `confirmed_by` 信源名称）；
     - `source_differences`：为每个有差异化增量的信源分别列出其独有要点（保留对应 `source_id` 与 `source_name`，标明 `tag` 为 `独家细节` / `数据补充` / `背景延伸` / `口径差异`）；
     - `discrepancies`：若不同信源对同一事实存在明显口径或数字分歧，补充到 `discrepancies`，无分歧则留空列表。
   - 若多个信源内容完全趋同，或其中某个信源是所有信源的内容超集（其余信源相比超集信源无实质性差异化信息），设 `detail_mode = "SUPERSET_TRANSLATION"`：
     - 指明 `superset_source_id` 与 `superset_source_name`，在 `mode_reason` 说明判定原因；
     - 将该超集信源的正文按自然段落完整忠实翻译为中文，输出到 `translation_paragraphs`（保留全部关键细节与结构段落，不要过度删减）。
4. **战略研判 (`strategic_outlook`)**：
   - 若现有战略意义/未来影响已很充实，可在其基础上润色保持一致；若为空则结合信源补充精炼的 `strategic_significance` 与 `future_impact`。
"""

    parsed = llm.generate_json(
        prompt,
        system_instruction=(
            "你是 Orange Group 集团战略情报首席编辑，擅长高密度中文财经新闻编辑、"
            "多信源交叉比对与忠实信雅达的电信行业全文翻译。"
            "严格遵循事实，严禁杜撰任何原文未出现的数据或观点。"
        ),
        response_schema=EventAnalysisLLMOutput,
        deep=False,
        temperature=0.2,
    )
    if not isinstance(parsed, dict):
        return None

    news_raw = parsed.get("news") or {}
    lead_summary, bullets = _trim_news_to_one_screen(
        str(news_raw.get("lead_summary") or ""),
        news_raw.get("bullets") or [],
    )
    if not lead_summary or not bullets:
        return None

    detail_raw = parsed.get("detail") or {}
    detail_mode = str(detail_raw.get("detail_mode") or "").upper()
    if is_single_source or detail_mode not in ("MULTI_SOURCE_COMPARE", "SUPERSET_TRANSLATION"):
        detail_mode = "SUPERSET_TRANSLATION" if (is_single_source or det_superset) else "MULTI_SOURCE_COMPARE"

    source_by_id = {d["source_id"]: d for d in source_docs}
    source_by_name = {d["source_name"].lower(): d for d in source_docs}

    sup_id = str(detail_raw.get("superset_source_id") or "")
    sup_doc = source_by_id.get(sup_id) or source_by_name.get(str(detail_raw.get("superset_source_name") or "").lower()) or det_sup_doc

    consensus_points = []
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
    for br in (detail_raw.get("source_differences") or []):
        b_doc = source_by_id.get(str(br.get("source_id") or "")) or source_by_name.get(str(br.get("source_name") or "").lower())
        pts = []
        for up in (br.get("unique_points") or []):
            det = normalize_orange_terms(str(up.get("detail") or "")).strip()
            if not det:
                continue
            pts.append(
                {
                    "tag": str(up.get("tag") or "独家细节").strip(),
                    "phrase": normalize_orange_terms(str(up.get("phrase") or "差异补充")).strip().rstrip("：:"),
                    "detail": det,
                }
            )
        if not pts:
            continue
        source_differences.append(
            {
                "source_id": (b_doc or {}).get("source_id") or str(br.get("source_id") or ""),
                "source_name": (b_doc or {}).get("source_name") or str(br.get("source_name") or "Source"),
                "original_url": (b_doc or {}).get("original_url") or "",
                "source_channel": (b_doc or {}).get("source_channel") or "",
                "published_at": (b_doc or {}).get("published_at") or "",
                "role": (b_doc or {}).get("role") or "PRIMARY",
                "unique_points": pts,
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

    translation_paragraphs = [
        normalize_orange_terms(str(p)).strip()
        for p in (detail_raw.get("translation_paragraphs") or [])
        if str(p).strip()
    ]

    # Guardrail: if MULTI_SOURCE_COMPARE came back with empty diffs, cleanly fall back to SUPERSET_TRANSLATION
    if detail_mode == "MULTI_SOURCE_COMPARE" and not source_differences:
        detail_mode = "SUPERSET_TRANSLATION"
    if detail_mode == "SUPERSET_TRANSLATION" and not translation_paragraphs:
        fallback_paras = _split_paragraphs((sup_doc or {}).get("snapshot_text") or (sup_doc or {}).get("analysis_text") or "")
        translation_paragraphs = [normalize_orange_terms(p) for p in fallback_paras[:24]] or [lead_summary]

    outlook_raw = parsed.get("strategic_outlook") or {}
    sig = normalize_orange_terms(str(outlook_raw.get("strategic_significance") or existing_sig)).strip()
    impact = normalize_orange_terms(str(outlook_raw.get("future_impact") or existing_imp)).strip()

    char_count = len(lead_summary) + sum(len(b["phrase"]) + len(b["detail"]) for b in bullets)
    return {
        "analysis_mode": "llm",
        "news": {
            "lead_summary": lead_summary,
            "bullets": bullets,
            "char_count": char_count,
        },
        "detail": {
            "detail_mode": detail_mode,
            "mode_reason": normalize_orange_terms(str(detail_raw.get("mode_reason") or "")).strip(),
            "superset_source_id": (sup_doc or {}).get("source_id", ""),
            "superset_source_name": (sup_doc or {}).get("source_name", ""),
            "superset_original_url": (sup_doc or {}).get("original_url", ""),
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
            "translation_paragraphs": translation_paragraphs,
            "paragraph_count": len(translation_paragraphs),
        },
        "strategic_outlook": {
            "strategic_significance": sig,
            "future_impact": impact,
        },
    }


def _load_source_documents(archive: ArchiveEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect all sources for an event and load their snapshot bodies in parallel."""
    raw_sources = event.get("sources") or []
    if not raw_sources:
        raw_sources = [
            {
                "source_id": "src_primary",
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

    # Collect unique snapshot paths to read in parallel
    snap_paths: list[str] = []
    for idx, src in enumerate(raw_sources):
        sp = str(src.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "")
        if sp and sp not in snap_paths:
            snap_paths.append(sp)

    snap_map: dict[str, str] = {}
    if snap_paths:
        if archive.storage.backend_name == "gdrive" and len(snap_paths) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(snap_paths))) as pool:
                futs = {sp: pool.submit(archive.read_snapshot_text, sp) for sp in snap_paths}
                for sp, fut in futs.items():
                    try:
                        snap_map[sp] = fut.result() or ""
                    except Exception:
                        snap_map[sp] = ""
        else:
            for sp in snap_paths:
                try:
                    snap_map[sp] = archive.read_snapshot_text(sp) or ""
                except Exception:
                    snap_map[sp] = ""

    docs: list[dict[str, Any]] = []
    for idx, src in enumerate(raw_sources):
        sid = str(src.get("source_id") or f"src_{idx}")
        sp = str(src.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "")
        snap_text = _strip_snapshot_boilerplate(snap_map.get(sp, ""))
        fallback_bits = [
            str(src.get("title") or ""),
            str(src.get("snippet") or src.get("summary") or ""),
            str(src.get("evidence_quote") or (event.get("evidence_quote") if idx == 0 else "") or ""),
        ]
        if idx == 0 and not snap_text:
            fallback_bits.append(str(event.get("summary") or ""))
            fallback_bits.extend(str(p) for p in (event.get("summary_points") or []))
        analysis_text = snap_text or "\n".join(b.strip() for b in fallback_bits if b and b.strip())
        paras = _split_paragraphs(analysis_text)
        docs.append(
            {
                "source_id": sid,
                "source_name": str(src.get("source_name") or event.get("source_name") or f"Source {idx + 1}"),
                "source_channel": str(src.get("source_channel") or event.get("source_channel") or "MAINSTREAM_MEDIA"),
                "published_at": str(src.get("published_at") or event.get("published_at") or event.get("published_date") or ""),
                "original_url": str(src.get("original_url") or (event.get("original_url") if idx == 0 else "") or ""),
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


def _compute_fingerprint(event: dict[str, Any], source_docs: list[dict[str, Any]], has_llm: bool) -> str:
    h = hashlib.sha256()
    h.update(ANALYSIS_SCHEMA_VERSION.encode("utf-8"))
    h.update(b"|llm=" + (b"1" if has_llm else b"0"))
    h.update(f"|{event.get('event_id', '')}|{event.get('last_updated_at', '')}|{event.get('title', '')}".encode("utf-8"))
    for d in source_docs:
        h.update(
            f"|{d['source_id']}:{d['source_name']}:{d['char_count']}:{d.get('original_url', '')}".encode("utf-8")
        )
    return h.hexdigest()[:20]


def build_event_analysis(
    archive: ArchiveEngine,
    llm: Any,
    cfg: Settings,
    event_id: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Build or load cached adaptive reading analysis (News + Detail Compare/Superset Translation)."""
    event = archive.find_event_by_id(event_id)
    if not event:
        return None

    source_docs = _load_source_documents(archive, event)
    has_llm = bool(getattr(llm, "has_gemini_key", False))
    fingerprint = _compute_fingerprint(event, source_docs, has_llm=has_llm)
    cache_rel = f"{ANALYSIS_CACHE_DIR_REL}/{event_id}.json"

    cached_analysis: dict[str, Any] | None = None
    if not force_refresh:
        try:
            cached = archive.storage.read_json(cache_rel)
            if isinstance(cached, dict) and cached.get("fingerprint") == fingerprint and isinstance(cached.get("analysis"), dict):
                cached_analysis = dict(cached["analysis"])
                cached_analysis["from_cache"] = True
        except Exception:
            cached_analysis = None

    if cached_analysis is None:
        analysis_data: dict[str, Any] | None = None
        if has_llm:
            try:
                analysis_data = _build_llm_analysis(llm, event, source_docs)
            except Exception as exc:
                logger.warning("LLM adaptive analysis failed for %s, falling back to heuristic: %s", event_id, exc)
                analysis_data = None
        if analysis_data is None:
            analysis_data = _build_heuristic_analysis(event, source_docs)
        analysis_data["from_cache"] = False
        analysis_data["generated_at"] = utc_now_iso()

        # Persist cache atomically (best-effort; never fail read request on cache write issue)
        try:
            archive.storage.write_json(
                cache_rel,
                {
                    "event_id": event_id,
                    "fingerprint": fingerprint,
                    "schema_version": ANALYSIS_SCHEMA_VERSION,
                    "analysis": analysis_data,
                },
                indent=2,
            )
        except Exception as exc:
            logger.debug("Skipping analysis cache write for %s: %s", event_id, exc)
    else:
        analysis_data = cached_analysis

    # Build clean source summaries (without dumping huge raw snapshot blobs into JSON response)
    sources_meta = [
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

    return {
        "event_id": event_id,
        "event": event,
        "dimensions": load_dimensions(cfg),
        "storage_backend": archive.storage.backend_name,
        "sources": sources_meta,
        "analysis": analysis_data,
    }
