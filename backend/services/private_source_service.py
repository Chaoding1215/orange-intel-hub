"""Private source parsing and 3-step inspection service (local dedup -> web verify -> conflict check)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from backend.config_utils import (
    load_dimensions,
    normalize_terminology,
    short_hash,
    today_utc,
    utc_now_iso,
)
from backend.schemas.requests import PrivateInspectLLMSchema

logger = logging.getLogger(__name__)


def _tokenize_keywords(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{2,}", text.lower()))


def split_private_source_entries(
    raw_text: str,
    *,
    filename: str = "",
    default_source_label: str = "本地私有信源",
    default_bu: str = "GROUP",
) -> list[dict[str, Any]]:
    """Split uploaded .json / .md / .txt or pasted text into discrete inspectable entries."""
    cleaned = raw_text.strip()
    if not cleaned:
        return []

    lower_fn = (filename or "").lower()
    if lower_fn.endswith(".json") or cleaned.startswith(("[", "{")):
        try:
            parsed = json.loads(cleaned)
            raw_list = parsed if isinstance(parsed, list) else (parsed.get("items") or parsed.get("events") or [parsed])
            entries: list[dict[str, Any]] = []
            for idx, obj in enumerate(raw_list):
                if isinstance(obj, str) and obj.strip():
                    entries.append(
                        {
                            "item_index": idx,
                            "title": obj.strip().splitlines()[0][:80],
                            "content": obj.strip(),
                            "published_date": today_utc().isoformat(),
                            "primary_bu": default_bu,
                            "source_name": default_source_label,
                        }
                    )
                elif isinstance(obj, dict):
                    content = str(obj.get("content") or obj.get("text") or obj.get("summary") or "").strip()
                    title = str(obj.get("title") or (content.splitlines()[0][:80] if content else f"条目 {idx + 1}")).strip()
                    if not content:
                        content = title
                    entries.append(
                        {
                            "item_index": idx,
                            "title": title,
                            "content": content,
                            "published_date": str(obj.get("published_date") or obj.get("date") or today_utc().isoformat()),
                            "primary_bu": str(obj.get("primary_bu") or default_bu).upper(),
                            "source_name": str(obj.get("source_name") or default_source_label),
                        }
                    )
            if entries:
                return entries
        except json.JSONDecodeError:
            pass

    blocks: list[str] = []
    if re.search(r"(?m)^#{1,3}\s+", cleaned):
        parts = re.split(r"(?m)(?=^#{1,3}\s+)", cleaned)
        blocks = [p.strip() for p in parts if p.strip()]
    elif re.search(r"(?m)^-{3,}\s*$", cleaned):
        parts = re.split(r"(?m)^-{3,}\s*$", cleaned)
        blocks = [p.strip() for p in parts if p.strip()]
    else:
        parts = re.split(r"\n\s*\n+", cleaned)
        blocks = [p.strip() for p in parts if len(p.strip()) >= 12]

    if not blocks:
        blocks = [cleaned]

    entries = []
    for idx, blk in enumerate(blocks[:30]):
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        first_line = re.sub(r"^#{1,6}\s*|^\d+[\.\)]\s*|^[-*•]\s*", "", lines[0]).strip()
        title = first_line[:90] or f"私有情报条目 #{idx + 1}"
        entries.append(
            {
                "item_index": idx,
                "title": title,
                "content": blk,
                "published_date": today_utc().isoformat(),
                "primary_bu": default_bu,
                "source_name": default_source_label,
            }
        )
    return entries


def inspect_private_entries(
    entries: list[dict[str, Any]],
    *,
    raw_text: str,
    cfg: Any,
    archive: Any,
    llm: Any,
    budget_manager: Any,
    registry: Any,
    cost_session: Any,
) -> dict[str, Any]:
    """Run 3-step serial verification on parsed private entries."""
    dimensions = load_dimensions(cfg)
    term_map = registry.terminology_map
    allowed_dims = [d["code"] for d in dimensions]
    dim_desc = ", ".join(f"{d['code']}({d['label']})" for d in dimensions)
    bu_choices = "/".join(registry.ordered_bu_codes)

    inspected_items: list[dict[str, Any]] = []
    for entry in entries:
        norm_title = normalize_terminology(entry["title"], term_map)
        norm_content = normalize_terminology(entry["content"], term_map)

        local_matches: list[dict[str, Any]] = []
        max_local_sim = 0.0
        try:
            vec = llm.embed_text(f"{norm_title}\n{norm_content[:1500]}")
            local_matches = archive.search_local_similarity(vec, top_k=3, months=6)
            if local_matches:
                max_local_sim = float(local_matches[0]["similarity"])
        except Exception as exc:
            logger.warning("Private source Step 1 embedding failed, falling back to lexical match: %s", exc)
            active_feed, _ = archive.load_active_feed(include_embeddings=False)
            e_tokens = _tokenize_keywords(f"{norm_title} {norm_content}")
            for ev in active_feed.get("events", []):
                ev_tokens = _tokenize_keywords(f"{ev.get('title', '')} {ev.get('summary', '')}")
                union = e_tokens | ev_tokens
                sim = (len(e_tokens & ev_tokens) / len(union)) if union else 0.0
                if sim >= 0.35:
                    local_matches.append(
                        {
                            "similarity": round(sim, 4),
                            "event_id": ev["event_id"],
                            "title": ev["title"],
                            "published_date": ev["published_date"],
                            "primary_bu": ev["primary_bu"],
                            "source_name": ev.get("source_name", ""),
                            "original_url": ev.get("original_url", ""),
                            "summary": ev.get("summary", ""),
                        }
                    )
            local_matches.sort(key=lambda x: x["similarity"], reverse=True)
            local_matches = local_matches[:3]
            if local_matches:
                max_local_sim = float(local_matches[0]["similarity"])

        is_local_dup = max_local_sim >= cfg.dedup_similarity_threshold

        web_sources: list[dict[str, Any]] = []
        web_error = ""
        try:
            search_query = f"Orange {norm_title[:100]}"
            bp_cur = budget_manager.load_policy(force_reload=False).get("batch_policy") or {}
            allow_ui_grounding = bool(
                bp_cur.get(
                    "interactive_allow_gemini_grounding",
                    getattr(cfg, "interactive_allow_gemini_grounding", True),
                )
            )
            try:
                sr_list = llm.web_search(
                    search_query,
                    max_results=3,
                    days=30,
                    allow_gemini_grounding=allow_ui_grounding,
                )
            except TypeError:
                sr_list = llm.web_search(search_query, max_results=3, days=30)
            web_sources = [sr.to_dict() for sr in sr_list]
        except Exception as exc:
            web_error = str(exc)
            logger.warning("Private source Step 2 web search failed: %s", exc)

        conflicts: list[dict[str, Any]] = []
        verdict = "DUPLICATE" if is_local_dup else "VERIFIED_OR_EXCLUSIVE"
        suggested_bu = registry.normalize_bu(entry["primary_bu"])
        suggested_dims = [registry.default_dimension_code] if allowed_dims else []
        suggested_importance = 3
        suggested_points = [norm_content[:200]]
        evidence_quote = norm_content[:240]
        verification_note = (
            f"与本地库事件高度重复（相似度 {round(max_local_sim * 100, 1)}%），建议剔除。"
            if is_local_dup
            else (
                "联网检索未发现冲突，判定为验证通过或独家内部情报。"
                if not web_error
                else f"联网复核受限（{web_error}），请人工核对。"
            )
        )

        if llm.has_gemini_key:
            try:
                web_context = (
                    "\n".join(
                        f"[{i}] {ws['title']} | Source: {ws['source_name']} | URL: {ws['url']}\nSnippet: {ws['snippet'][:400]}"
                        for i, ws in enumerate(web_sources)
                    )
                    if web_sources
                    else "(No public web reports matched this claim.)"
                )
                prompt = (
                    "你正在执行 Orange Group 本地私有信源入库前第三步【事实复核与冲突研判】。\n"
                    "请严格对比【本地私有表述】与【联网检索公开信源】：\n"
                    "1. 若存在明确事实冲突（如数字、时间节点、高管姓名、合作方或结论相反），将 verdict 设为 CONFLICT，并在 conflicts 中逐条并列输出 local_claim、web_evidence 及对应 web_source_index（必须为上方有效索引）。\n"
                    "2. 若与公开信源一致或属于公开网尚未报道的独家内部信息，将 verdict 设为 VERIFIED_OR_EXCLUSIVE。\n"
                    f"3. 同时完成术语归一化（Orange España / Orange Business / OMEA）、中文标题、3条中文摘要要点、板块({bu_choices})与维度打标。\n"
                    f"可用维度: {dim_desc}\n\n"
                    f"【本地私有表述】\n标题: {norm_title}\n正文: {norm_content[:3000]}\n\n"
                    f"【联网检索公开信源】\n{web_context}\n"
                )
                judged = llm.generate_json(
                    prompt,
                    response_schema=PrivateInspectLLMSchema,
                    deep=False,
                    temperature=0.1,
                    purpose="private_inspect",
                )
                norm_title = normalize_terminology(judged.get("normalized_title") or norm_title, term_map)
                if str(judged.get("primary_bu") or "").upper() in registry.valid_bus:
                    suggested_bu = registry.normalize_bu(judged["primary_bu"])
                valid_d = [d for d in (judged.get("dimensions") or []) if d in allowed_dims]
                if valid_d:
                    suggested_dims = valid_d
                suggested_importance = max(1, min(5, int(judged.get("importance") or 3)))
                if judged.get("summary_points"):
                    suggested_points = [
                        normalize_terminology(p, term_map) for p in judged["summary_points"][:3] if p
                    ]
                if judged.get("evidence_quote"):
                    evidence_quote = normalize_terminology(judged["evidence_quote"], term_map)
                if judged.get("verification_note"):
                    verification_note = judged["verification_note"]

                for cf in judged.get("conflicts") or []:
                    ws_idx = int(cf.get("web_source_index", 0))
                    ws_ref = web_sources[ws_idx] if 0 <= ws_idx < len(web_sources) else (web_sources[0] if web_sources else None)
                    conflicts.append(
                        {
                            "aspect": cf.get("aspect", "事实差异"),
                            "local_claim": cf.get("local_claim", ""),
                            "web_evidence": cf.get("web_evidence", ""),
                            "web_source_name": ws_ref["source_name"] if ws_ref else "",
                            "web_url": ws_ref["url"] if ws_ref else "",
                        }
                    )

                if is_local_dup:
                    verdict = "DUPLICATE"
                elif conflicts or judged.get("verdict") == "CONFLICT":
                    verdict = "CONFLICT"
                else:
                    verdict = "VERIFIED_OR_EXCLUSIVE"
            except Exception as exc:
                logger.warning("Private source Step 3 LLM conflict analysis failed: %s", exc)

        inspected_items.append(
            {
                "item_index": entry["item_index"],
                "verdict": verdict,
                "recommended_decision": "discard" if verdict == "DUPLICATE" else ("unverified" if verdict == "CONFLICT" else "approve"),
                "title": norm_title,
                "content": norm_content,
                "published_date": entry["published_date"],
                "source_name": entry["source_name"],
                "primary_bu": suggested_bu,
                "dimensions": suggested_dims,
                "importance": suggested_importance,
                "summary_points": suggested_points,
                "evidence_quote": evidence_quote,
                "step1_local_dedup": {
                    "is_duplicate": is_local_dup,
                    "max_similarity": round(max_local_sim, 4),
                    "threshold": cfg.dedup_similarity_threshold,
                    "matches": local_matches,
                },
                "step2_web_verification": {
                    "sources": web_sources,
                    "error": web_error or None,
                },
                "step3_conflict_analysis": {
                    "has_conflict": len(conflicts) > 0 or verdict == "CONFLICT",
                    "conflicts": conflicts,
                    "note": verification_note,
                },
            }
        )

    return {
        "inspection_id": f"insp_{short_hash(raw_text + utc_now_iso(), 10)}",
        "inspected_at": utc_now_iso(),
        "step_trace": ["local_dedup", "web_verify", "conflict_analysis"],
        "total_items": len(inspected_items),
        "summary_counts": {
            "duplicate": sum(1 for x in inspected_items if x["verdict"] == "DUPLICATE"),
            "conflict": sum(1 for x in inspected_items if x["verdict"] == "CONFLICT"),
            "verified_or_exclusive": sum(1 for x in inspected_items if x["verdict"] == "VERIFIED_OR_EXCLUSIVE"),
        },
        "items": inspected_items,
        "llm_cost": cost_session.summarize(include_calls=True),
    }
