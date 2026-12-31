"""30-day analysis bundle builder, loader, and tiered batch pre-generation."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import logging
import threading
import time
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, load_dimensions, utc_now_iso
from backend.services.event_analysis.schemas import (
    ANALYSIS_BUNDLE_REL,
    ANALYSIS_CACHE_DIR_REL,
    ANALYSIS_SCHEMA_VERSION,
    _bundle_mem_get,
    _bundle_mem_put,
    _mem_cache_get,
    get_detail_graph_min_sources,
)
from backend.services.event_analysis.service import (
    _compute_fingerprint,
    _extract_cached_payload,
    _extract_sources_meta_light,
    _is_analysis_cache_acceptable,
    _make_bundle_item,
    build_event_analysis,
)

logger = logging.getLogger("orange.event_analysis")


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
    """Build and persist the consolidated `analytics/analysis_bundle_30d.json` excluding degraded fallbacks."""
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

    raw_existing_items = existing_bundle.get("items") if isinstance(existing_bundle, dict) else None
    existing_items: dict[str, Any] = raw_existing_items if isinstance(raw_existing_items, dict) else {}
    fresh_items: dict[str, Any] = generated_items or {}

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
                items[eid] = _make_bundle_item(ev, fp, an, mem_hit.get("sources") or _extract_sources_meta_light(ev))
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
        clean_items: dict[str, Any] = {}
        for eid, item in raw["items"].items():
            if not isinstance(item, dict):
                continue
            item_an = item.get("analysis")
            if _is_analysis_cache_acceptable(item_an if isinstance(item_an, dict) else {}, require_llm=has_llm):
                clean_items[eid] = item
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
    """Pre-generate News and/or Detail analyses during daily batch / scoped jobs."""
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

    if archive.storage.backend_name == "gdrive":
        with ThreadPoolExecutor(max_workers=3) as init_pool:
            fut_feed = init_pool.submit(archive.load_active_feed, include_embeddings=False)
            fut_dims = init_pool.submit(load_dimensions, cfg, storage=archive.storage)
            fut_bundle = init_pool.submit(archive.storage.read_json, ANALYSIS_BUNDLE_REL)
            active_feed, _ = fut_feed.result()
            dimensions = fut_dims.result()
            try:
                existing_bundle = fut_bundle.result()
            except Exception:
                existing_bundle = None
    else:
        active_feed, _ = archive.load_active_feed(include_embeddings=False)
        dimensions = load_dimensions(cfg, storage=archive.storage)
        try:
            existing_bundle = archive.storage.read_json(ANALYSIS_BUNDLE_REL)
        except Exception:
            existing_bundle = None

    active_events = list((active_feed or {}).get("events") or [])
    active_by_id = {str(ev.get("event_id") or ""): ev for ev in active_events if ev.get("event_id")}
    raw_bundle_items = (
        existing_bundle.get("items")
        if isinstance(existing_bundle, dict)
        and existing_bundle.get("schema_version") == ANALYSIS_SCHEMA_VERSION
        and existing_bundle.get("graph_min_sources") == gmin
        and bool(existing_bundle.get("has_llm", False)) == has_llm
        else None
    )
    bundle_items: dict[str, Any] = raw_bundle_items if isinstance(raw_bundle_items, dict) else {}

    generated = cache_hits = failed = skipped_budget = 0
    generated_items: dict[str, dict[str, Any]] = {}
    items_lock = threading.Lock()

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
