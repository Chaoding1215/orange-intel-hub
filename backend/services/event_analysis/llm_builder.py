"""LLM News & Detail structured builders for Adaptive Event Analysis (100% authentic URL binding)."""

from __future__ import annotations

from typing import Any

from backend.config_utils import normalize_terminology as normalize_orange_terms
from backend.services.event_analysis.heuristics import (
    _normalize_news_content,
    _normalize_source_quote,
    _normalize_strategic_phrases,
    _short_source_attribution,
)
from backend.services.event_analysis.schemas import (
    DetailOnlyLLMOutput,
    NewsOnlyLLMOutput,
    _resolve_detail_mode,
)


def _build_llm_news(
    llm: Any,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Fast LLM call generating content-driven News briefing, attributed quote, and keyword-phrase outlook."""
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
2. `news.source_quote`：从官方或主信源媒体原文中选取/提炼一句原语种核心观点引述，末尾以 ` – {attr_hint}` 落款。严禁虚构。
3. `news.lead_summary`：一段清晰完整的导语摘要。
4. `news.bullets`：完全根据信源实际内容丰富度自然决定要点个数与展开长度，每条含 `phrase`（2-10字）+ `detail`（完整事实展开）。
5. `strategic_outlook`：`significance_phrases`（2-3条）+ `impact_phrases`（2-3条）+ `strategic_significance` / `future_impact` 一句话总述。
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
    sig_text = normalize_orange_terms(str(outlook_raw.get("strategic_significance") or existing_sig)).strip()
    imp_text = normalize_orange_terms(str(outlook_raw.get("future_impact") or existing_imp)).strip()
    outlook = {
        "strategic_significance": sig_text,
        "future_impact": imp_text,
        "significance_phrases": _normalize_strategic_phrases(outlook_raw.get("significance_phrases"), sig_text, "sig"),
        "impact_phrases": _normalize_strategic_phrases(outlook_raw.get("impact_phrases"), imp_text, "imp"),
    }
    char_count = len(lead_summary) + sum(len(b["phrase"]) + len(b["detail"]) for b in bullets)
    return (
        {"source_quote": source_quote, "lead_summary": lead_summary, "bullets": bullets, "char_count": char_count},
        outlook,
    )


def _build_llm_detail(
    llm: Any,
    event: dict[str, Any],
    source_docs: list[dict[str, Any]],
    *,
    graph_min_sources: int,
) -> dict[str, Any] | None:
    """Dedicated LLM call for Detail tab with strict source-ID binding to authentic original_url."""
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
            "放入 `source_differences` 的第一项 `unique_points`，`consensus_points` 与 `discrepancies` 留空即可。"
        )
    else:
        task_instructions = (
            f"请对比全部 {source_count} 个真实信源，不要做整篇全文翻译：\n"
            "- `consensus_points`：提炼 2-4 条多信源共同印证的相同点（注明 `confirmed_by`）；\n"
            "- `source_differences`：按信源分别提炼每个信源独有的增量细节（保留对应的 `source_id`/`source_name`）；\n"
            "- `discrepancies`：若存在明显口径分歧则列出，无分歧留空列表。"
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
