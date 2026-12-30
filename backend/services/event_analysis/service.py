"""Core Event Analysis service: zero-snapshot-I/O cache fast-path, EventContextLoader & anti-poisoning."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import sys
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, load_dimensions, utc_now_iso
from backend.core.context_loader import EventContextLoader, strip_snapshot_boilerplate
from backend.core.task_runner import should_persist_cache
from backend.services.event_analysis.heuristics import (
    _build_heuristic_detail,
    _build_heuristic_news,
    _split_paragraphs,
)
from backend.services.event_analysis.llm_builder import _build_llm_detail, _build_llm_news
from backend.services.event_analysis.schemas import (
    ANALYSIS_CACHE_DIR_REL,
    ANALYSIS_SCHEMA_VERSION,
    _bundle_mem_get,
    _bundle_mem_patch_item,
    _mem_cache_get,
    _mem_cache_put,
    get_detail_graph_min_sources,
)

logger = logging.getLogger("orange.event_analysis")


def _load_source_documents(archive: ArchiveEngine, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect all sources for an event and load their cleaned snapshot bodies in parallel."""
    raw_sources = event.get("sources") or []
    if not raw_sources:
        raw_sources = [
            {
                "source_id": f"{event.get('event_id', 'evt')}_s1",
                "source_name": event.get("source_name") or "Source",
                "source_channel": event.get("source_channel") or archive.taxonomy_registry.default_channel_code,
                "published_at": event.get("published_at") or event.get("published_date") or "",
                "original_url": event.get("original_url") or "",
                "snapshot_path": event.get("snapshot_path") or "",
                "role": "PRIMARY",
                "content_type": event.get("content_type") or "html",
                "title": event.get("title_original") or event.get("title") or "",
                "evidence_quote": event.get("evidence_quote") or "",
            }
        ]

    snap_paths: list[str] = [
        str(src.get("snapshot_path") or (event.get("snapshot_path") if idx == 0 else "") or "").strip()
        for idx, src in enumerate(raw_sources)
    ]

    def _read_snap(rel: str) -> str:
        if not rel:
            return ""
        try:
            raw = archive.storage.read_text(rel) or ""
            return strip_snapshot_boilerplate(raw)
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


def _resolve_load_source_documents() -> Any:
    """Honor monkeypatches applied to `backend.event_analysis._load_source_documents` in legacy tests."""
    shim = sys.modules.get("backend.event_analysis")
    if shim is not None:
        fn = getattr(shim, "_load_source_documents", None)
        if callable(fn) and fn is not _load_source_documents:
            return fn
    return _load_source_documents


def _extract_sources_meta_light(event: dict[str, Any]) -> list[dict[str, Any]]:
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
            f"|{event.get('source_name', '')}:{event.get('original_url', '')}:{event.get('snapshot_path', '')}".encode("utf-8")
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
    """Reject degraded heuristic fallback caches under TaskRunner anti-poisoning guardrail."""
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
    if not isinstance(raw_record, dict) or raw_record.get("fingerprint") != fingerprint:
        return None
    analysis = raw_record.get("analysis")
    if not isinstance(analysis, dict) or not _is_analysis_cache_acceptable(analysis, require_llm=require_llm):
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
    """Build or load cached adaptive reading analysis via EventContextLoader + TaskRunner anti-poisoning."""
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
    loader = EventContextLoader(archive)

    want_news_pre = req_section in ("news", "all")
    want_detail_pre = req_section in ("detail", "all")
    if event is not None and dimensions is not None:
        fp_pre = _compute_fingerprint(event, has_llm=has_llm, graph_min_sources=gmin)
        mem_key_pre = f"{archive.settings.base_dir}:{event_id}:{fp_pre}"
        quick_hit = _mem_cache_get(mem_key_pre) if should_read_cache else None
        quick_analysis = quick_hit.get("analysis") if isinstance(quick_hit, dict) else None
        if quick_hit is not None and not _is_analysis_cache_acceptable(
            quick_analysis if isinstance(quick_analysis, dict) else {}, require_llm=has_llm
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
            fut_ev = pool.submit(loader.load_events_by_ids, [event_id]) if event is None else None
            fut_dims = pool.submit(load_dimensions, cfg, storage=archive.storage) if dimensions is None else None
            fut_cache = (
                pool.submit(archive.storage.read_json, cache_rel)
                if (should_read_cache and preloaded_cache is None)
                else None
            )
            if fut_ev is not None:
                event = fut_ev.result().get(event_id)
            if fut_dims is not None:
                dimensions = fut_dims.result()
            if fut_cache is not None:
                try:
                    disk_cache = fut_cache.result()
                except Exception:
                    disk_cache = None
    else:
        if event is None:
            event = loader.load_events_by_ids([event_id]).get(event_id)
        if dimensions is None:
            dimensions = load_dimensions(cfg, storage=archive.storage)
        if should_read_cache and preloaded_cache is None:
            try:
                disk_cache = archive.storage.read_json(cache_rel)
            except Exception:
                disk_cache = None

    if not event:
        return None
    if dimensions is None:
        dimensions = load_dimensions(cfg, storage=archive.storage)

    fingerprint = _compute_fingerprint(event, has_llm=has_llm, graph_min_sources=gmin)
    mem_key = f"{archive.settings.base_dir}:{event_id}:{fingerprint}"

    cached_entry: dict[str, Any] | None = None
    cached_sources: list[dict[str, Any]] | None = None
    if should_read_cache:
        mem_hit = _mem_cache_get(mem_key)
        if mem_hit is not None and isinstance(mem_hit.get("analysis"), dict) and _is_analysis_cache_acceptable(mem_hit["analysis"], require_llm=has_llm):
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
                parsed = _extract_cached_payload((mem_bundle.get("items") or {}).get(event_id), fingerprint, require_llm=has_llm)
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
        analysis_data["from_cache"] = True
        sources_meta = cached_sources or _extract_sources_meta_light(event)
    else:
        load_docs_fn = _resolve_load_source_documents()
        source_docs = load_docs_fn(archive, event)
        sources_meta = _build_sources_meta_from_docs(source_docs)

        news_res: tuple[dict[str, Any], dict[str, Any]] | None = None
        detail_res: dict[str, Any] | None = None
        news_llm_ok = bool(news_ready and cached_was_llm)
        detail_llm_ok = bool(detail_ready and cached_was_llm)

        if has_llm and need_gen_news and need_gen_detail and parallel_sections:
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
                try:
                    detail_res = fut_detail.result()
                    if detail_res is not None:
                        detail_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM detail analysis failed for %s: %s", event_id, exc)
        else:
            if has_llm and need_gen_news:
                try:
                    news_res = _build_llm_news(llm, event, source_docs)
                    if news_res is not None:
                        news_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM news analysis failed for %s: %s", event_id, exc)
            if has_llm and need_gen_detail:
                try:
                    detail_res = _build_llm_detail(llm, event, source_docs, graph_min_sources=gmin)
                    if detail_res is not None:
                        detail_llm_ok = True
                except Exception as exc:
                    logger.warning("LLM detail analysis failed for %s: %s", event_id, exc)

        if need_gen_news or not analysis_data.get("news"):
            if news_res is None:
                news_res = _build_heuristic_news(event, source_docs)
            analysis_data["news"] = news_res[0]
            analysis_data["strategic_outlook"] = news_res[1]
            analysis_data["news_ready"] = True

        if need_gen_detail:
            if detail_res is None:
                detail_res = _build_heuristic_detail(event, source_docs, analysis_data["news"], graph_min_sources=gmin)
            analysis_data["detail"] = detail_res
            analysis_data["detail_ready"] = True

        is_degraded_fallback = has_llm and ((want_news and not news_llm_ok) or (want_detail and not detail_llm_ok))
        all_requested_llm = has_llm and not is_degraded_fallback

        analysis_data["analysis_mode"] = "llm" if all_requested_llm else "heuristic"
        analysis_data["degraded_fallback"] = bool(is_degraded_fallback)
        analysis_data["from_cache"] = False
        analysis_data["pregenerated"] = bool(mark_pregenerated and not is_degraded_fallback)
        analysis_data["generated_at"] = utc_now_iso()

        if not should_persist_cache(has_gemini_key=has_llm, degraded_fallback=bool(is_degraded_fallback)):
            logger.warning("Skipping persistent cache write for degraded heuristic fallback on %s", event_id)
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
                _bundle_mem_patch_item(archive, event_id, _make_bundle_item(event, fingerprint, analysis_data, sources_meta))

    return {
        "event_id": event_id,
        "event": event,
        "dimensions": dimensions,
        "storage_backend": archive.storage.backend_name,
        "degraded_fallback": bool(analysis_data.get("degraded_fallback", False)),
        "sources": sources_meta,
        "analysis": analysis_data,
    }
