"""Lock-free post-ingest enrichment: localization, strategic audit & M:N multi-source resynthesis.

All LLM calls execute strictly OUTSIDE any storage write lock; modified events and pruned
embeddings are persisted in a single short `SegmentedLock("feed_archive")` batch commit via
`ArchiveBatchWriter`.
"""

from __future__ import annotations

import logging
import re
from typing import Any


from backend.archive_engine import ArchiveEngine
from backend.collector.extractor import (
    LocalizedBatchSchema,
    StrategicEnrichBatchSchema,
)
from backend.collector.quality_gate import evaluate_source_quality
from backend.config_utils import (
    Settings,
    load_watchlist,
    normalize_terminology,
    save_watchlist,
)
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.storage import ArchiveBatchWriter, normalize_rel_data_path

logger = logging.getLogger(__name__)


def needs_chinese(text: str | None) -> bool:
    if not text or not text.strip():
        return False
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    return cjk_count < 2


def localize_archive_to_chinese(
    archive: ArchiveEngine,
    llm: Any,
    registry: TaxonomyRegistry,
    *,
    months: int = 2,
    batch_size: int = 8,
) -> dict[str, Any]:
    """Batch-translate non-Chinese titles/summaries/quotes outside write lock, then commit via ArchiveBatchWriter."""
    if not llm.has_gemini_key:
        return {"translated_count": 0, "skipped_reason": "no_gemini_key"}

    terminology_map = registry.terminology_map
    translated_total = 0
    target_months = archive.list_archive_months()[: max(1, int(months))]
    writer = ArchiveBatchWriter(archive.storage, owner="collector.localize")

    for ym in target_months:
        records = archive.read_month_events(ym)
        if not records:
            continue

        pending_indices: list[int] = []
        for idx, ev in enumerate(records):
            needs_title = needs_chinese(ev.get("title"))
            needs_summary = needs_chinese(ev.get("summary"))
            ev_quote = (ev.get("evidence_quote") or "").strip()
            ev_quote_zh = (ev.get("evidence_quote_zh") or "").strip()
            needs_quote = bool(ev_quote) and (not ev_quote_zh or needs_chinese(ev_quote_zh))
            if needs_title or needs_summary or needs_quote:
                pending_indices.append(idx)

        if not pending_indices:
            continue

        for start in range(0, len(pending_indices), batch_size):
            batch_idxs = pending_indices[start : start + batch_size]
            batch_payload = [
                {
                    "event_id": records[idx]["event_id"],
                    "primary_bu": records[idx].get("primary_bu", registry.default_bu),
                    "title_original": records[idx].get("title_original") or records[idx].get("title", ""),
                    "summary_points": records[idx].get("summary_points") or [records[idx].get("summary", "")],
                    "evidence_quote": (records[idx].get("evidence_quote") or "")[:500],
                }
                for idx in batch_idxs
            ]
            prompt = (
                "你是一位资深通信行业双语情报编辑。请将下方每条 Orange Group 情报的标题、要点和原文引句全部翻译/改写为流畅、专业、简洁的【简体中文】。\n"
                "严格要求：\n"
                "1. 每条返回对应的 `event_id`；\n"
                "2. `title_zh`：精准新闻风格简体中文标题（保留品牌名如 Orange España / Orange Business / OMEA / 5G SA / AI-RAN，禁止留存整句外文）；\n"
                "3. `summary_points_zh`：2-3 条高信息密度简体中文核心要点（客观还原事实，不编造数据）；\n"
                "4. `evidence_quote_zh`：将 `evidence_quote` 忠实直译为自然流畅的简体中文；\n"
                "5. 术语强制规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。\n\n"
                f"待翻译条目 JSON：\n{batch_payload}"
            )
            try:
                res = llm.generate_json(
                    prompt,
                    response_schema=LocalizedBatchSchema,
                    deep=False,
                    temperature=0.1,
                    purpose="archive_localize",
                )
                by_id = {it["event_id"]: it for it in (res.get("items") or []) if it.get("event_id")}
                for idx in batch_idxs:
                    ev = records[idx]
                    loc = by_id.get(ev["event_id"])
                    if not loc:
                        continue
                    if loc.get("title_zh"):
                        ev["title"] = normalize_terminology(loc["title_zh"].strip(), terminology_map)
                    pts = [
                        normalize_terminology(str(p).strip(), terminology_map)
                        for p in (loc.get("summary_points_zh") or [])
                        if str(p).strip()
                    ][:3]
                    if pts:
                        ev["summary_points"] = pts
                        ev["summary"] = "；".join(pts)
                    if loc.get("evidence_quote_zh"):
                        ev["evidence_quote_zh"] = normalize_terminology(
                            loc["evidence_quote_zh"].strip(), terminology_map
                        )
                    md_path = ev.get("markdown_path") or ""
                    if md_path:
                        writer.stage_text_file(
                            normalize_rel_data_path(md_path),
                            archive.render_event_markdown(ev),
                            mime_type="text/markdown; charset=utf-8",
                        )
                    writer.stage_event(ev)
                    translated_total += 1
            except Exception as exc:
                logger.warning("Batch Chinese localization failed for month %s batch %d: %s", ym, start, exc)
                break

    if writer.has_pending():
        writer.commit()
    if translated_total > 0:
        with archive.storage.write_lock(owner="collector.localize.rebuild", domain="feed_archive", ttl_seconds=60):
            archive.rebuild_active_feed()

    return {"translated_count": translated_total}


def audit_and_enrich_archive(
    archive: ArchiveEngine,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    *,
    months: int = 3,
    batch_size: int = 6,
    force: bool = False,
) -> dict[str, Any]:
    """Filter low-density noise & enrich strategic significance/future impact lock-free, then batch commit."""
    pruned_ids: list[str] = []
    pruned_reasons: list[dict[str, str]] = []
    md_files_to_delete: list[str] = []
    enriched_count = 0
    quality_policy = registry.quality_policy
    terminology_map = registry.terminology_map
    min_density = int(quality_policy.get("min_density_score", 45))
    target_months = archive.list_archive_months()[: max(1, int(months))]
    writer = ArchiveBatchWriter(archive.storage, owner="collector.audit_enrich")

    for ym in target_months:
        records = archive.read_month_events(ym)
        if not records:
            continue

        kept: list[dict[str, Any]] = []
        month_dirty = False
        for ev in records:
            if registry.is_private_channel(ev.get("source_channel")):
                ev.setdefault("info_density_score", 80)
                kept.append(ev)
                continue

            if (
                not force
                and ev.get("verification_status") == "VERIFIED"
                and (ev.get("strategic_significance") or "").strip()
                and (ev.get("future_impact") or "").strip()
                and int(ev.get("info_density_score") or 0) >= min_density
            ):
                kept.append(ev)
                continue

            snap_text = archive.read_snapshot_text(ev.get("snapshot_path") or "")
            combined_body = snap_text or f"{ev.get('summary', '')}\n{ev.get('evidence_quote', '')}"

            q = evaluate_source_quality(
                url=ev.get("original_url", ""),
                title=f"{ev.get('title_original', '')} {ev.get('title', '')}",
                text=combined_body,
                source_name=ev.get("source_name", ""),
                quality_policy=quality_policy,
                is_watchlist_hit=bool(ev.get("watchlist_id")),
                registry=registry,
            )
            ev["info_density_score"] = q["density_score"]
            if not q["passed"]:
                writer.stage_event_delete(ym, ev["event_id"])
                pruned_ids.append(ev["event_id"])
                pruned_reasons.append({"event_id": ev["event_id"], "title": ev.get("title", ""), "reason": q["reason"]})
                if ev.get("markdown_path"):
                    md_files_to_delete.append(ev["markdown_path"])
                month_dirty = True
            else:
                kept.append(ev)

        if llm.has_gemini_key and kept:
            needs_enrich = [
                i
                for i, ev in enumerate(kept)
                if not (ev.get("strategic_significance") or "").strip()
                or not (ev.get("future_impact") or "").strip()
            ]
            for start in range(0, len(needs_enrich), batch_size):
                batch_idxs = needs_enrich[start : start + batch_size]
                batch_items = [
                    {
                        "event_id": kept[idx]["event_id"],
                        "bu": kept[idx].get("primary_bu", registry.default_bu),
                        "source_name": kept[idx].get("source_name", ""),
                        "published_date": kept[idx].get("published_date", ""),
                        "title": kept[idx].get("title", ""),
                        "title_original": kept[idx].get("title_original", ""),
                        "summary": kept[idx].get("summary", ""),
                        "rule_density_score": kept[idx].get("info_density_score", 60),
                        "raw_excerpt": archive.read_snapshot_text(kept[idx].get("snapshot_path") or "")[:1000],
                    }
                    for idx in batch_idxs
                ]
                prompt = (
                    "你是 Orange Group 集团战略与产业竞争首席分析师（战略周期：Trust the Future 2026-2028）。\n"
                    "请逐条审查以下待入库情报，完成两项核心任务：\n"
                    "1. **高信息密度筛选（`keep`）**：若条目属于消费级套餐广告、手机促销、静态产品/资费介绍页、纯股市行情噱头贴、或毫无战略/商业/技术/监管分析价值的单薄水文，将 `keep=false` 并写明 `drop_reason`；\n"
                    "2. **深度战略意义与未来影响研判（`keep=true` 时必填，全部简体中文）**：\n"
                    "   - `title_zh`：精准新闻风格简体中文标题；\n"
                    "   - `summary_points_zh`：3 条高信息密度简体中文要点；\n"
                    "   - `strategic_significance`（70-120字）：深刻剖析事件本身的战略意义；\n"
                    "   - `future_impact`（70-120字）：前瞻研判未来 6-18 个月具体影响并点出 1 个关键观察指标；\n"
                    "   - `importance`（1-5）与 `info_density_score`（0-100）。\n"
                    "术语强制规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。\n\n"
                    f"待审查条目：\n{batch_items}"
                )
                try:
                    res = llm.generate_json(
                        prompt,
                        response_schema=StrategicEnrichBatchSchema,
                        deep=False,
                        temperature=0.2,
                        purpose="archive_enrich",
                    )
                    by_id = {it["event_id"]: it for it in (res.get("items") or []) if it.get("event_id")}
                    for idx in batch_idxs:
                        ev = kept[idx]
                        item = by_id.get(ev["event_id"])
                        if not item:
                            continue
                        if not item.get("keep", True) and not registry.is_private_channel(ev.get("source_channel")):
                            writer.stage_event_delete(ym, ev["event_id"])
                            pruned_ids.append(ev["event_id"])
                            pruned_reasons.append(
                                {
                                    "event_id": ev["event_id"],
                                    "title": ev.get("title", ""),
                                    "reason": f"llm_low_signal: {item.get('drop_reason', 'thin_content')}",
                                }
                            )
                            if ev.get("markdown_path"):
                                md_files_to_delete.append(ev["markdown_path"])
                            month_dirty = True
                            continue

                        if item.get("title_zh"):
                            ev["title"] = normalize_terminology(item["title_zh"].strip(), terminology_map)
                        pts = [
                            normalize_terminology(str(p).strip(), terminology_map)
                            for p in (item.get("summary_points_zh") or [])
                            if str(p).strip()
                        ][:3]
                        if pts:
                            ev["summary_points"] = pts
                            ev["summary"] = "；".join(pts)
                        if item.get("strategic_significance"):
                            ev["strategic_significance"] = normalize_terminology(
                                item["strategic_significance"].strip(), terminology_map
                            )
                        if item.get("future_impact"):
                            ev["future_impact"] = normalize_terminology(
                                item["future_impact"].strip(), terminology_map
                            )
                        if item.get("importance"):
                            ev["importance"] = max(1, min(5, int(item["importance"])))
                        if item.get("info_density_score"):
                            ev["info_density_score"] = max(0, min(100, int(item["info_density_score"])))
                        ev["verification_status"] = "VERIFIED"
                        if ev.get("markdown_path"):
                            writer.stage_text_file(
                                normalize_rel_data_path(ev["markdown_path"]),
                                archive.render_event_markdown(ev),
                                mime_type="text/markdown; charset=utf-8",
                            )
                        writer.stage_event(ev)
                        enriched_count += 1
                        month_dirty = True
                except Exception as exc:
                    logger.warning("Strategic enrichment batch failed (%s batch %d): %s", ym, start, exc)
                    break

        if month_dirty and not writer.has_pending():
            for ev in kept:
                writer.stage_event(ev)

    if writer.has_pending():
        writer.commit()
    for md_p in md_files_to_delete:
        archive.delete_stored_file(md_p)

    if pruned_ids:
        pruned_set = set(pruned_ids)
        wl = load_watchlist(settings, storage=archive.storage)
        wl_changed = False
        for item in wl:
            links = item.get("linked_event_ids") or []
            new_links = [eid for eid in links if eid not in pruned_set]
            if len(new_links) != len(links):
                item["linked_event_ids"] = new_links
                wl_changed = True
        if wl_changed:
            save_watchlist(settings, wl, storage=archive.storage)

    with archive.storage.write_lock(owner="collector.audit_enrich.rebuild", domain="feed_archive", ttl_seconds=60):
        active_payload = archive.rebuild_active_feed()

    return {
        "pruned_count": len(pruned_ids),
        "pruned_samples": pruned_reasons[:20],
        "enriched_count": enriched_count,
        "remaining_active_30d": active_payload["total"],
    }


from backend.collector.resynthesizer import cross_link_and_resynthesize  # noqa: E402, F401

