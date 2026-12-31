"""Step 2 of Source Drill-Down: month-pruned archive trace + live web trace."""

from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import Any

from backend.archive.hybrid_recall import prune_archive_months
from backend.collector.recall import RecallPipeline
from backend.config_utils import normalize_terminology, normalize_url
from backend.core.context_loader import EvidenceCitationRegistry
from backend.services.source_drilldown.schemas import _parse_iso_date

logger = logging.getLogger(__name__)


def trace_entity_history(
    archive: Any,
    settings: Any,
    llm: Any,
    entity: dict[str, Any],
    *,
    topic_keywords: list[str],
    ctx: dict[str, Any],
    lookback_days: int = 365,
    enable_web_trace: bool = True,
) -> list[dict[str, Any]]:
    """Gather verified 1-year historical statements for one entity (Month-Pruned Archive + Live Web)."""
    anchor_ev = dict(ctx["anchor_evidence"])
    current_event_id = ctx["event"]["event_id"]
    anchor_dt = date.fromisoformat(ctx["anchor_date"])
    cutoff_dt = anchor_dt - timedelta(days=max(30, int(lookback_days)))

    aliases = [a.lower() for a in (entity.get("entity_aliases") or [entity["entity_name"]]) if str(a).strip()]
    kw_lowers = [k.lower() for k in (topic_keywords or []) if len(str(k).strip()) >= 2]

    seen_urls: set[str] = set()
    anchor_url_norm = normalize_url(anchor_ev.get("original_url") or "")
    if anchor_url_norm:
        seen_urls.add(anchor_url_norm)

    historical: list[dict[str, Any]] = []

    # 2A. Scan local / cloud archive months strictly pruned to [cutoff_dt, anchor_dt]
    pruned_months = prune_archive_months(
        archive.list_archive_months(),
        date_from=cutoff_dt.isoformat(),
        date_to=anchor_dt.isoformat(),
    )
    for ym in pruned_months:
        for rec in archive.read_month_events(ym):
            if rec.get("event_id") == current_event_id:
                continue
            pub_date = _parse_iso_date(rec.get("published_date") or rec.get("published_at"))
            if pub_date:
                try:
                    d_val = date.fromisoformat(pub_date)
                    if d_val < cutoff_dt or d_val > anchor_dt:
                        continue
                except ValueError:
                    pass

            ents = rec.get("entities") or {}
            ent_blob = " ".join(
                [
                    *(ents.get("executives") or []),
                    *(ents.get("vendors_partners") or []),
                    *(ents.get("regulators") or []),
                    *(ents.get("competitors") or []),
                ]
            )
            hay = " ".join(
                [
                    str(rec.get("title") or ""),
                    str(rec.get("title_original") or ""),
                    str(rec.get("summary") or ""),
                    " ".join(rec.get("summary_points") or []),
                    str(rec.get("evidence_quote") or ""),
                    str(rec.get("evidence_quote_zh") or ""),
                    ent_blob,
                ]
            ).lower()

            if not any(alias in hay for alias in aliases):
                continue

            kw_hits = sum(1 for kw in kw_lowers if kw in hay)
            same_bu = rec.get("primary_bu") == ctx["event"].get("primary_bu")
            same_dim = bool(set(rec.get("dimensions") or []) & set(ctx["event"].get("dimensions") or []))
            if kw_lowers and kw_hits == 0 and not (same_bu and same_dim):
                continue

            rec_url = str(rec.get("original_url") or "")
            rec_url_norm = normalize_url(rec_url)
            if rec_url_norm and rec_url_norm in seen_urls:
                continue
            if rec_url_norm:
                seen_urls.add(rec_url_norm)

            historical.append(
                {
                    "source_origin": "ARCHIVE",
                    "is_current_source": False,
                    "event_id": rec.get("event_id"),
                    "published_date": pub_date or f"{ym}-01",
                    "title": normalize_terminology(str(rec.get("title") or "")),
                    "title_original": str(rec.get("title_original") or ""),
                    "source_name": str(rec.get("source_name") or "Archive"),
                    "source_channel": str(rec.get("source_channel") or ""),
                    "original_url": rec_url,
                    "snippet": normalize_terminology(
                        " ".join(rec.get("summary_points") or []) or str(rec.get("summary") or "")
                    )[:900],
                    "quote": normalize_terminology(
                        str(rec.get("evidence_quote_zh") or rec.get("evidence_quote") or "")
                    )[:350],
                    "relevance_score": kw_hits * 2 + (1 if same_bu else 0) + (1 if same_dim else 0),
                }
            )

    # 2B. Live web historical trace via shared RecallPipeline (respecting interactive grounding budget policy)
    allow_ui_grounding = bool(getattr(settings, "interactive_allow_gemini_grounding", True))
    try:
        from backend.budget_manager import BudgetManager

        _bm = BudgetManager(settings, storage=archive.storage, archive=archive, llm_client=llm)
        _bp = _bm.load_policy(force_reload=False).get("batch_policy") or {}
        if "interactive_allow_gemini_grounding" in _bp:
            allow_ui_grounding = bool(_bp["interactive_allow_gemini_grounding"])
    except Exception:
        pass

    can_web_search = bool(
        enable_web_trace
        and (
            (llm.has_gemini_key and allow_ui_grounding)
            or bool(settings.tavily_api_key)
            or bool(settings.brave_search_api_key)
            or bool(getattr(settings, "serpapi_api_key", ""))
            or type(llm).__name__ != "LLMSearchClient"
        )
    )
    if can_web_search:
        recall = RecallPipeline(llm, archive.taxonomy_registry)
        queries = [q for q in (entity.get("search_queries") or []) if str(q).strip()][:2]
        if not queries:
            kw_str = " ".join((topic_keywords or [])[:3])
            queries = [f'"{entity["entity_name"]}" {kw_str}'.strip()]

        for q in queries:
            try:
                results = recall.web_search(
                    q,
                    max_results=6,
                    days=lookback_days,
                    language=ctx["event"].get("language") or None,
                    ensemble=True,
                    include_raw_content=False,
                    allow_gemini_grounding=allow_ui_grounding,
                )
            except Exception as exc:
                logger.warning("Web historical trace failed for query '%s': %s", q, exc)
                continue

            for sr in results:
                raw_url = str(sr.url or "").strip()
                if not raw_url.startswith(("http://", "https://")):
                    continue
                url_norm = normalize_url(raw_url)
                if url_norm in seen_urls:
                    continue
                seen_urls.add(url_norm)

                combined_text = f"{sr.title} {sr.snippet} {sr.raw_content[:1200]}"
                parsed_date = _parse_iso_date(sr.published_at) or _parse_iso_date(combined_text)
                if parsed_date:
                    try:
                        d_val = date.fromisoformat(parsed_date)
                        if d_val < cutoff_dt:
                            continue
                    except ValueError:
                        pass

                low_comb = combined_text.lower()
                kw_hits = sum(1 for kw in kw_lowers if kw in low_comb)
                ent_hit = any(alias in low_comb for alias in aliases)
                if not ent_hit and kw_hits == 0:
                    continue

                historical.append(
                    {
                        "source_origin": "WEB_TRACE",
                        "is_current_source": False,
                        "event_id": None,
                        "published_date": parsed_date or "",
                        "title": normalize_terminology(str(sr.title or raw_url)),
                        "title_original": str(sr.title or ""),
                        "source_name": str(sr.source_name or "Web Source"),
                        "source_channel": archive.taxonomy_registry.infer_source_channel(raw_url, sr.source_name),
                        "original_url": raw_url,
                        "snippet": normalize_terminology(str(sr.snippet or sr.raw_content[:600] or ""))[:900],
                        "quote": str(sr.snippet or "")[:320],
                        "provider": sr.provider,
                        "relevance_score": (2 if ent_hit else 0) + kw_hits,
                    }
                )

    historical.sort(
        key=lambda x: (-int(x.get("relevance_score", 0)), x.get("published_date") or "9999-99-99")
    )
    selected_hist = historical[:12]
    selected_hist.sort(key=lambda x: (x.get("published_date") or "9999-99-99", x.get("title") or ""))

    # Register all evidence deterministically through EvidenceCitationRegistry
    citation_reg = EvidenceCitationRegistry(prefix="E")
    citation_reg.register(
        original_url=str(anchor_ev.get("original_url") or ""),
        source_name=str(anchor_ev.get("source_name") or "Source"),
        source_channel=str(anchor_ev.get("source_channel") or ""),
        published_date=str(anchor_ev.get("published_date") or ""),
        title=str(anchor_ev.get("title") or ""),
        origin="CURRENT_SOURCE",
        event_id=str(anchor_ev.get("event_id") or ""),
        snippet=str(anchor_ev.get("snippet") or ""),
        explicit_id="E0",
    )
    registry: list[dict[str, Any]] = [anchor_ev]
    for idx, item in enumerate(selected_hist, start=1):
        eid = f"E{idx}"
        rec = dict(item)
        rec["evidence_id"] = eid
        rec.pop("relevance_score", None)
        citation_reg.register(
            original_url=str(rec.get("original_url") or ""),
            source_name=str(rec.get("source_name") or "Source"),
            source_channel=str(rec.get("source_channel") or ""),
            published_date=str(rec.get("published_date") or ""),
            title=str(rec.get("title") or ""),
            origin=str(rec.get("source_origin") or "ARCHIVE"),
            event_id=str(rec.get("event_id") or ""),
            snippet=str(rec.get("snippet") or ""),
            explicit_id=eid,
        )
        registry.append(rec)

    return registry
