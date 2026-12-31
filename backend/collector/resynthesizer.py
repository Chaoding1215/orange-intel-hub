"""Lock-free M:N cross-linking and multi-source synthesis committing via ArchiveBatchWriter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
from typing import Any

import numpy as np

from backend.archive_engine import ArchiveEngine, _cosine_similarities
from backend.collector.extractor import MultiSourceSynthesisSchema
from backend.config_utils import Settings, normalize_terminology, url_hash
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.storage import ArchiveBatchWriter, normalize_rel_data_path

logger = logging.getLogger(__name__)


def cross_link_and_resynthesize(
    archive: ArchiveEngine,
    llm: Any,
    settings: Settings,
    registry: TaxonomyRegistry,
    *,
    months: int = 2,
    sim_threshold: float = 0.76,
    max_sources_per_card: int = 4,
    force: bool = False,
    consolidate: bool = True,
    max_resynthesize_per_run: int = 6,
    target_event_ids: set[str] | None = None,
    skip_cross_link_phase: bool = False,
    deep_min_importance: int = 4,
    economy_mode: bool = False,
) -> dict[str, Any]:
    """Consolidate duplicate cards, cross-link M:N sources, and run lock-free multi-source resynthesis."""
    terminology_map = registry.terminology_map

    if consolidate:
        with archive.storage.write_lock(owner="collector.consolidate", domain="feed_archive", ttl_seconds=120):
            consolidation = archive.consolidate_duplicate_events(months=months)
    else:
        consolidation = {"merged_cards_count": 0, "clusters_consolidated": 0, "merges": []}

    target_months = archive.list_archive_months()[: max(1, int(months))]
    month_records: dict[str, list[dict[str, Any]]] = {}
    emb_by_id: dict[str, np.ndarray] = {}
    all_refs: list[tuple[str, int, dict[str, Any]]] = []

    for ym in target_months:
        recs = archive.read_month_events(ym)
        month_records[ym] = recs
        emb_by_id.update(archive.read_month_embeddings(ym))
        for idx, ev in enumerate(recs):
            all_refs.append((ym, idx, ev))

    links_added = 0
    writer = ArchiveBatchWriter(archive.storage, owner="collector.resynthesize")
    allowed_ids = {str(eid) for eid in target_event_ids if eid} if target_event_ids is not None else None

    embedded_refs = [
        (ym, idx, ev, emb_by_id[ev["event_id"]])
        for ym, idx, ev in all_refs
        if ev["event_id"] in emb_by_id and emb_by_id[ev["event_id"]].size > 0
    ]
    if not skip_cross_link_phase and len(embedded_refs) >= 2:
        mat = np.vstack([x[3] for x in embedded_refs]).astype(np.float32)
        for i, (_ym_i, _idx_i, ev_i, vec_i) in enumerate(embedded_refs):
            if allowed_ids is not None and str(ev_i.get("event_id") or "") not in allowed_ids:
                continue
            if len(ev_i.get("sources") or []) >= max_sources_per_card:
                continue
            sims = _cosine_similarities(vec_i, mat)
            neighbor_order = sorted(
                [(float(sims[j]), j) for j in range(len(embedded_refs)) if j != i and float(sims[j]) >= sim_threshold],
                reverse=True,
            )
            existing_sids = {
                s.get("source_id") or archive.make_source_id(s.get("url_hash", ""))
                for s in (ev_i.get("sources") or [])
            }
            for sim_val, j in neighbor_order:
                if len(ev_i.get("sources") or []) >= max_sources_per_card:
                    break
                _, _, ev_j, _ = embedded_refs[j]
                j_density = int(ev_j.get("info_density_score", 60))
                j_is_high = (
                    j_density >= 74
                    or ev_j.get("content_type") == "pdf"
                    or registry.is_corroborating_priority_channel(ev_j.get("source_channel"))
                )
                if not j_is_high:
                    continue
                j_primary = (ev_j.get("sources") or [None])[0]
                if not j_primary:
                    continue
                s_hash = j_primary.get("url_hash") or url_hash(j_primary.get("original_url", ""))
                s_id = j_primary.get("source_id") or archive.make_source_id(s_hash)
                if s_id in existing_sids:
                    continue

                cross_src = dict(j_primary)
                cross_src["source_id"] = s_id
                cross_src["url_hash"] = s_hash
                cross_src["role"] = "CROSS_REFERENCE"
                cross_src["cross_similarity"] = round(sim_val, 3)
                cross_src["cited_from_event_id"] = ev_j["event_id"]

                ev_i.setdefault("sources", []).append(cross_src)
                ev_i["source_ids"] = list(dict.fromkeys((ev_i.get("source_ids") or []) + [s_id]))
                ev_i["synthesis_mode"] = "MULTI_SOURCE"
                ev_i["needs_multisource_resynthesis"] = True
                existing_sids.add(s_id)
                links_added += 1
                writer.stage_event(ev_i)

    resynthesized_count = 0
    syn_cap = max(0, int(max_resynthesize_per_run))
    pending_tasks: list[tuple[str, int, dict[str, Any], str, bool]] = []
    for ym, recs in month_records.items():
        if len(pending_tasks) >= syn_cap:
            break
        for idx, ev in enumerate(recs):
            if len(pending_tasks) >= syn_cap:
                break
            if allowed_ids is not None and str(ev.get("event_id") or "") not in allowed_ids:
                continue
            sources = ev.get("sources") or []
            if len(sources) < 2:
                continue
            already_deep = ev.get("synthesized_by_model") == settings.gemini_model_deep
            needs_syn = (
                (force and not already_deep)
                or ev.get("needs_multisource_resynthesis")
                or not (ev.get("cross_source_synthesis") or "").strip()
            )
            if not needs_syn or not llm.has_gemini_key:
                continue

            source_blocks = []
            for s_i, src in enumerate(sources[:4], start=1):
                s_text = archive.read_snapshot_text(src.get("snapshot_path") or "")[:1600] or (src.get("evidence_quote") or "")
                source_blocks.append(
                    f"【信源 {s_i}】名称: {src.get('source_name')} | 渠道: {src.get('source_channel')} | "
                    f"类型: {src.get('content_type', 'html')} | 角色: {src.get('role', 'PRIMARY')}\n"
                    f"URL: {src.get('original_url')}\n内容节选:\n{s_text}"
                )

            prompt = (
                "你是 Orange Group 集团战略首席情报官。以下同一事件/议题已汇聚多个独立信源。\n"
                "请融合全部信源全文，输出【事件级多源交叉综合研判】（全部简体中文）：\n"
                "1. `title_zh`：精准新闻标题；\n"
                "2. `summary_points_zh`：3 条融合多方事实与量化数据的核心要点；\n"
                "3. `strategic_significance`（80-130字）：深度战略意义剖析；\n"
                "4. `future_impact`（80-130字）：未来 6-18 个月影响与关键观察指标；\n"
                "5. `cross_source_synthesis`（60-110字）：指出多信源间的相互印证点、数据互补或视角张力；\n"
                "6. `importance`（1-5）与 `info_density_score`（0-100）。\n"
                "术语规范：MasOrange -> Orange España，OBS -> Orange Business，Orange MEA -> OMEA。严禁编造 URL。\n\n"
                f"当前卡片标题: {ev.get('title')}\n所属板块: {ev.get('primary_bu')}\n\n"
                + "\n\n---\n\n".join(source_blocks)
            )
            use_deep = (not economy_mode) and (int(ev.get("importance", 3)) >= int(deep_min_importance))
            pending_tasks.append((ym, idx, ev, prompt, use_deep))

    from backend.budget_manager import bind_cost_session, get_active_cost_session

    parent_cost_session = get_active_cost_session()

    def _call_syn(task: tuple[str, int, dict[str, Any], str, bool]) -> tuple[str, int, dict[str, Any] | None, bool]:
        ym_t, idx_t, ev_t, pr_t, use_deep_t = task
        with bind_cost_session(parent_cost_session):
            try:
                syn = llm.generate_json(
                    pr_t,
                    response_schema=MultiSourceSynthesisSchema,
                    deep=use_deep_t,
                    temperature=0.2,
                    purpose="multi_source_resynthesis",
                )
                return ym_t, idx_t, syn, use_deep_t
            except Exception as exc:
                logger.warning("Multi-source synthesis failed for %s: %s", ev_t["event_id"], exc)
                return ym_t, idx_t, None, use_deep_t

    if pending_tasks:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_call_syn, t) for t in pending_tasks]
            for fut in as_completed(futs):
                ym, idx, syn, used_deep = fut.result()
                if not syn:
                    continue
                ev = month_records[ym][idx]
                if syn.get("title_zh"):
                    ev["title"] = normalize_terminology(syn["title_zh"].strip(), terminology_map)
                pts = [
                    normalize_terminology(str(p).strip(), terminology_map)
                    for p in (syn.get("summary_points_zh") or [])
                    if str(p).strip()
                ][:3]
                if pts:
                    ev["summary_points"] = pts
                    ev["summary"] = "；".join(pts)
                if syn.get("strategic_significance"):
                    ev["strategic_significance"] = normalize_terminology(
                        syn["strategic_significance"].strip(), terminology_map
                    )
                if syn.get("future_impact"):
                    ev["future_impact"] = normalize_terminology(syn["future_impact"].strip(), terminology_map)
                if syn.get("cross_source_synthesis"):
                    ev["cross_source_synthesis"] = normalize_terminology(
                        syn["cross_source_synthesis"].strip(), terminology_map
                    )
                if syn.get("importance"):
                    ev["importance"] = max(int(ev.get("importance", 3)), min(5, int(syn["importance"])))
                if syn.get("info_density_score"):
                    ev["info_density_score"] = max(
                        int(ev.get("info_density_score", 75)), min(100, int(syn["info_density_score"]))
                    )
                ev["synthesis_mode"] = "MULTI_SOURCE"
                ev["synthesized_by_model"] = (
                    settings.gemini_model_deep if used_deep else settings.gemini_model_fast
                )
                ev.pop("needs_multisource_resynthesis", None)
                if ev.get("markdown_path"):
                    writer.stage_text_file(
                        normalize_rel_data_path(ev["markdown_path"]),
                        archive.render_event_markdown(ev),
                        mime_type="text/markdown; charset=utf-8",
                    )
                writer.stage_event(ev)
                resynthesized_count += 1

    if writer.has_pending():
        writer.commit()

    with archive.storage.write_lock(owner="collector.resynthesize.rebuild", domain="feed_archive", ttl_seconds=60):
        active_payload = archive.rebuild_active_feed()
    src_reg = archive.load_sources_registry()
    return {
        "consolidated_cards_count": consolidation.get("merged_cards_count", 0),
        "consolidated_clusters_count": consolidation.get("clusters_consolidated", 0),
        "cross_links_added": links_added,
        "resynthesized_events": resynthesized_count,
        "total_active_30d": active_payload["total"],
        "total_sources": src_reg.get("total_sources", 0),
        "multi_cited_sources_count": src_reg.get("multi_cited_sources_count", 0),
        "pdf_sources_count": src_reg.get("pdf_sources_count", 0),
    }
