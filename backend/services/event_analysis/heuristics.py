"""Text normalization, phrase extraction, and deterministic heuristic builders for event analysis."""

from __future__ import annotations

import re
from typing import Any, Literal

from backend.config_utils import normalize_terminology as normalize_orange_terms
from backend.core.context_loader import strip_snapshot_boilerplate as _strip_snapshot_boilerplate
from backend.services.event_analysis.schemas import _resolve_detail_mode

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "was", "were", "will",
    "are", "its", "their", "into", "over", "also", "been", "being", "about", "after", "before",
    "more", "than", "said", "says", "orange", "group", "telecom", "company",
    "以及", "已经", "通过", "进行", "表示", "相关", "方面", "目前", "进一步", "同时", "其中",
}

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


def _is_predominantly_chinese(text: str) -> bool:
    if not text:
        return False
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    if cjk_count >= 8:
        return True
    non_ws = len(re.sub(r"\s+", "", text))
    return non_ws > 0 and (cjk_count / non_ws) >= 0.25


def _split_paragraphs(text: str) -> list[str]:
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


def _substantive_tokens(text: str) -> set[str]:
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
    cleaned = re.sub(r"\s+", " ", _strip_snapshot_boilerplate(text)).strip()
    if not cleaned:
        return []
    parts = re.split(r"(?<=[。！？.!?;；])\s+|\n+", cleaned)
    return [p.strip() for p in parts if len(p.strip()) >= 12]


def _derive_adaptive_phrase(sentence: str, used_phrases: set[str], idx: int) -> tuple[str, str]:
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

    for lbl in ("核心进展", "关键细节", "业务动向", "补充信息", "背景脉络", "延伸要点"):
        if lbl not in used_phrases:
            return lbl, s
    return f"要点{idx + 1}", s


def _compact_note(text: str, max_len: int = 20) -> str:
    s = re.sub(r"^(显著|进一步|持续|有望|将|能够|预计|若|如果|带动|强化|巩固|重塑|推动)\s*", "", text.strip())
    s = s.strip("，,。.;；：: ")
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip("，,、 ") + "…"


def _extract_strategic_phrases(text: str, kind: Literal["sig", "imp"]) -> list[dict[str, str]]:
    cleaned = normalize_orange_terms((text or "").strip())
    if not cleaned:
        return []
    raw_clauses = [
        c.strip("•-* \t")
        for c in re.split(r"[。！？；;\n]+|(?<=[\u4e00-\u9fff0-9])[，,](?=[\u4e00-\u9fff])", cleaned)
        if len(c.strip()) >= 4
    ] or [cleaned]

    phrases: list[dict[str, str]] = []
    used_kw: set[str] = set()
    default_pool = ["战略卡位", "核心价值", "能力强化"] if kind == "sig" else ["趋势研判", "业务影响", "后续观察"]

    for clause in raw_clauses:
        if len(phrases) >= 3:
            break
        m = re.match(r"^([^：:，,。]{2,7})[：:]\s*(.+)$", clause)
        if m:
            kw, note = m.group(1).strip()[:7], _compact_note(m.group(2).strip(), 22)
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
        matched_kw = matched_kw or clause[:4]
        used_kw.add(matched_kw)
        phrases.append({"keyword": matched_kw, "note": _compact_note(clause, 22)})
    return phrases


def _normalize_strategic_phrases(raw_items: Any, fallback_text: str, kind: Literal["sig", "imp"]) -> list[dict[str, str]]:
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
    primary_doc = source_docs[0] if source_docs else {}
    raw_name = str(primary_doc.get("source_name") or event.get("source_name") or "").strip()
    low = raw_name.lower()
    if not raw_name:
        return "Orange"
    for needle, label in (
        ("orange-cyberdefense", "Orange Cyberdefense"),
        ("cyberdefense", "Orange Cyberdefense"),
        ("orange-business", "Orange Business"),
        ("arcep", "ARCEP"),
        ("cnmc", "CNMC"),
        ("reuters", "Reuters"),
        ("bloomberg", "Bloomberg"),
        ("expansion", "Expansion"),
        ("mobileworldlive", "Mobile World Live"),
        ("lightreading", "Light Reading"),
        ("telecoms.com", "Telecoms.com"),
        ("capacitymedia", "Capacity Media"),
    ):
        if needle in low:
            return label
    if low == "obs":
        return "Orange Business"
    if "newsroom.orange" in low or "orange.com" in low or low.startswith("orange "):
        return "Orange"
    if "." in raw_name and " " not in raw_name:
        host = re.sub(r"^www\.", "", raw_name, flags=re.IGNORECASE)
        base = host.split(".")[0]
        return base.capitalize() if base.islower() else base
    return raw_name


def _normalize_source_quote(raw_quote: str, event: dict[str, Any], source_docs: list[dict[str, Any]]) -> str:
    cand = re.sub(r"\s+", " ", str(raw_quote or "")).strip().strip('"\'“”‘’')
    if not cand:
        primary_doc = source_docs[0] if source_docs else {}
        for fallback in (event.get("evidence_quote"), primary_doc.get("evidence_quote"), event.get("title_original"), primary_doc.get("title")):
            s = re.sub(r"\s+", " ", str(fallback or "")).strip().strip('"\'“”‘’')
            if s:
                cand = s
                break
    if not cand:
        return ""
    if len(cand) > 190:
        first_sent = re.split(r"(?<=[.!?。！？])\s+", cand)[0].strip()
        cand = first_sent if len(first_sent) >= 20 else cand[:187].rstrip(" ,;，；") + "…"
    if not re.search(r"\s[–—-]\s[^–—-]{2,40}$", cand):
        attr = _short_source_attribution(event, source_docs)
        cand = cand.rstrip(".。")
        if attr:
            cand = f"{cand} – {attr}"
    return cand


def _normalize_news_content(lead_summary: str, bullets: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    lead = normalize_orange_terms(lead_summary or "").strip()
    kept: list[dict[str, str]] = []
    for b in bullets:
        if not isinstance(b, dict):
            continue
        phrase = normalize_orange_terms(str(b.get("phrase") or "")).strip().rstrip("：:")
        detail = normalize_orange_terms(str(b.get("detail") or "")).strip()
        if detail:
            kept.append({"phrase": phrase or "要点", "detail": detail})
    return lead, kept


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
        for sent in _split_sentences(source_docs[0].get("analysis_text") or "")[:14]:
            s_clean = sent.strip()
            if not s_clean or s_clean in seen or (has_zh_points and not _is_predominantly_chinese(s_clean)):
                continue
            s_toks = _substantive_tokens(s_clean)
            if not s_toks:
                continue
            if len(bullet_candidates) < 3 or (len(s_toks - existing_tokens) / len(s_toks)) >= 0.45:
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
            consensus_points.append({"label": b["phrase"], "statement": b["detail"], "confirmed_by": confirming})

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
                if s_toks and (len(s_toks - other_union) / len(s_toks)) >= 0.35:
                    phrase, detail = _derive_adaptive_phrase(sent, local_used, s_idx)
                    local_used.add(phrase)
                    tag = "数据补充" if re.search(r"\d+%|\d+\s?(?:亿|万|M|B|GHz|€|\$)", detail) else "独家细节"
                    unique_pts.append({"tag": tag, "phrase": phrase, "detail": normalize_orange_terms(detail[:160])})
                if len(unique_pts) >= 4:
                    break
            if not unique_pts:
                fallback_quote = (doc.get("evidence_quote") or doc.get("title") or "").strip()
                if fallback_quote:
                    unique_pts.append({"tag": "信源印证", "phrase": "侧重表述", "detail": normalize_orange_terms(fallback_quote[:160])})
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
