"""Orchestrator for Targeted Active Source Drill-Down service.

All LLM/web work executes outside write locks; persistence uses a short
`analytics_budget` segmented lock and enforces the anti-degraded-cache-poisoning gate
(`has_gemini_key=True` + `degraded_fallback=True` => never persisted to permanent cache).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, load_settings, normalize_terminology
from backend.core.context_loader import EventContextLoader
from backend.core.task_runner import should_persist_cache
from backend.llm_search_client import LLMSearchClient
from backend.services.source_drilldown.entity_extractor import (
    extract_entities_heuristic,
    extract_entities_with_llm,
    load_target_context,
)
from backend.services.source_drilldown.evolution import analyze_entity_evolution
from backend.services.source_drilldown.renderer import render_drilldown_markdown
from backend.services.source_drilldown.schemas import DRILLDOWN_INDEX_REL, _expand_entity_aliases
from backend.services.source_drilldown.tracer import trace_entity_history

logger = logging.getLogger(__name__)


class SourceDrilldownEngine:
    """Targeted active-source entity extraction & 1-year stance evolution engine."""

    def __init__(
        self,
        settings: Settings | None = None,
        archive: ArchiveEngine | None = None,
        llm: Any = None,
        context_loader: EventContextLoader | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.archive = archive or ArchiveEngine(self.settings)
        self.llm = llm or LLMSearchClient(self.settings)
        self.context_loader = context_loader or EventContextLoader(self.archive)

    def _load_target_context(
        self,
        event_id: str,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        return load_target_context(self.archive, self.context_loader, event_id, source_id=source_id)

    def extract_source_entities(
        self,
        event_id: str,
        *,
        source_id: str | None = None,
        topic_override: str | None = None,
        max_entities: int = 4,
    ) -> dict[str, Any]:
        """Step 1: Identify key entities (organizations/persons) and distill core consensus."""
        ctx = self._load_target_context(event_id, source_id=source_id)
        max_entities = max(1, min(6, int(max_entities)))
        has_gemini_key = bool(getattr(self.llm, "has_gemini_key", False))

        if has_gemini_key:
            try:
                extracted = extract_entities_with_llm(
                    ctx,
                    self.llm,
                    topic_override=topic_override,
                    max_entities=max_entities,
                )
                if extracted.get("entities"):
                    return extracted
            except Exception as exc:
                logger.warning(
                    "LLM entity extraction failed for %s, falling back to deterministic extractor: %s",
                    event_id,
                    exc,
                )

        return extract_entities_heuristic(
            ctx,
            self.archive.taxonomy_registry,
            topic_override=topic_override,
            max_entities=max_entities,
            has_gemini_key=has_gemini_key,
        )

    def _trace_entity_history(
        self,
        entity: dict[str, Any],
        *,
        topic_keywords: list[str],
        ctx: dict[str, Any],
        lookback_days: int = 365,
        enable_web_trace: bool = True,
    ) -> list[dict[str, Any]]:
        return trace_entity_history(
            self.archive,
            self.settings,
            self.llm,
            entity,
            topic_keywords=topic_keywords,
            ctx=ctx,
            lookback_days=lookback_days,
            enable_web_trace=enable_web_trace,
        )

    def _analyze_entity_evolution(
        self,
        entity: dict[str, Any],
        *,
        topic_focus: str,
        evidence_registry: list[dict[str, Any]],
        lookback_days: int,
    ) -> dict[str, Any]:
        return analyze_entity_evolution(
            self.llm,
            entity,
            topic_focus=topic_focus,
            evidence_registry=evidence_registry,
            lookback_days=lookback_days,
        )

    def _compute_signature(
        self,
        *,
        event_id: str,
        source_id: str | None,
        focus_entities: list[str] | None,
        topic_override: str | None,
        lookback_days: int,
        enable_web_trace: bool,
    ) -> str:
        norm_ents = sorted(
            normalize_terminology(str(e)).strip().lower() for e in (focus_entities or []) if str(e).strip()
        )
        raw = "|".join(
            [
                event_id,
                str(source_id or ""),
                ",".join(norm_ents),
                normalize_terminology(str(topic_override or "")).strip().lower(),
                str(int(lookback_days)),
                "web1" if enable_web_trace else "web0",
            ]
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def run_drilldown(
        self,
        event_id: str,
        *,
        source_id: str | None = None,
        focus_entities: list[str] | None = None,
        topic_override: str | None = None,
        lookback_days: int = 365,
        max_entities: int = 3,
        enable_web_trace: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Execute full 4-step targeted active source drill-down and persist healthy results."""
        lookback_days = max(30, min(730, int(lookback_days)))
        max_entities = max(1, min(5, int(max_entities)))
        signature = self._compute_signature(
            event_id=event_id,
            source_id=source_id,
            focus_entities=focus_entities,
            topic_override=topic_override,
            lookback_days=lookback_days,
            enable_web_trace=enable_web_trace,
        )

        if not force_refresh:
            existing = self.find_cached_drilldown(event_id, signature)
            if existing is not None and not existing.get("degraded_fallback"):
                existing["from_cache"] = True
                return existing

        ctx = self._load_target_context(event_id, source_id=source_id)

        # Step 1: Extract key entities & core consensus (outside locks)
        step1 = self.extract_source_entities(
            event_id,
            source_id=source_id,
            topic_override=topic_override,
            max_entities=max(max_entities, 4),
        )
        extracted_entities = list(step1.get("entities") or [])

        selected_entities: list[dict[str, Any]] = []
        if focus_entities:
            wanted = [normalize_terminology(str(x)).strip() for x in focus_entities if str(x).strip()]
            extracted_by_low = {e["entity_name"].lower(): e for e in extracted_entities}
            for w in wanted:
                if w.lower() in extracted_by_low:
                    selected_entities.append(extracted_by_low[w.lower()])
                else:
                    aliases = _expand_entity_aliases(w)
                    kw_str = " ".join((step1.get("topic_keywords") or [])[:3])
                    selected_entities.append(
                        {
                            "entity_name": w,
                            "entity_aliases": aliases,
                            "entity_type": "ORGANIZATION",
                            "role_or_title": "用户指定钻取实体",
                            "core_stance": step1.get("source_core_consensus") or step1["event_title"],
                            "stance_polarity": "NEUTRAL",
                            "evidence_quote": ctx["anchor_evidence"]["quote"],
                            "search_queries": [f'"{aliases[0]}" {kw_str}'.strip()],
                        }
                    )
        else:
            selected_entities = extracted_entities[:max_entities]

        # Steps 2, 3, 4: Trace 1-year history & analyze stance evolution per entity (outside locks)
        entity_reports: list[dict[str, Any]] = []
        for ent in selected_entities[:max_entities]:
            ev_registry = self._trace_entity_history(
                ent,
                topic_keywords=step1.get("topic_keywords") or [],
                ctx=ctx,
                lookback_days=lookback_days,
                enable_web_trace=enable_web_trace,
            )
            rep = self._analyze_entity_evolution(
                ent,
                topic_focus=step1["topic_focus"],
                evidence_registry=ev_registry,
                lookback_days=lookback_days,
            )
            entity_reports.append(rep)

        verdicts = [r["evolution_verdict"] for r in entity_reports]
        if "CONFLICT_OR_SHIFT" in verdicts:
            overall_verdict = "CONFLICT_OR_SHIFT"
        elif "MIXED_EVOLUTION" in verdicts:
            overall_verdict = "MIXED_EVOLUTION"
        elif "CONSISTENT_EVOLUTION" in verdicts:
            overall_verdict = "CONSISTENT_EVOLUTION"
        else:
            overall_verdict = "INSUFFICIENT_HISTORY"

        verdict_zh = {
            "CONSISTENT_EVOLUTION": "一致性演进为主基调",
            "CONFLICT_OR_SHIFT": "存在明显矛盾冲突 / 立场转向",
            "MIXED_EVOLUTION": "总体延续但局部口径分化",
            "INSUFFICIENT_HISTORY": "过去一年历史样本偏少（已建立当前基线）",
        }

        total_archive_hits = sum(r["evidence_stats"]["archive_count"] for r in entity_reports)
        total_web_hits = sum(r["evidence_stats"]["web_trace_count"] for r in entity_reports)
        has_gemini_key = bool(getattr(self.llm, "has_gemini_key", False))
        degraded_fallback = bool(
            step1.get("degraded_fallback") or any(r.get("degraded_fallback") for r in entity_reports)
        )
        can_persist = should_persist_cache(has_gemini_key=has_gemini_key, degraded_fallback=degraded_fallback)

        overall_summary = (
            f"针对活跃信源「{step1['source_name']}」（{step1['event_title']}），"
            f"共对 {len(entity_reports)} 个核心实体执行了过去 {lookback_days} 天定向钻取"
            f"（命中本地归档 {total_archive_hits} 条、联网历史溯源 {total_web_hits} 条）。"
            f"综合演进基调：{verdict_zh.get(overall_verdict, overall_verdict)}。"
        )

        generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        drilldown_id = f"dd_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{signature[:6]}"
        json_rel = f"analytics/drilldowns/{event_id}/{drilldown_id}.json"
        md_rel = f"analytics/drilldowns/{event_id}/{drilldown_id}.md"

        report: dict[str, Any] = {
            "drilldown_id": drilldown_id,
            "signature": signature,
            "generated_at": generated_at,
            "from_cache": False,
            "degraded_fallback": degraded_fallback,
            "cache_persisted": can_persist,
            "event_id": event_id,
            "source_id": step1["source_id"],
            "source_name": step1["source_name"],
            "original_url": step1["original_url"],
            "published_date": step1["published_date"],
            "event_title": step1["event_title"],
            "primary_bu": step1["primary_bu"],
            "available_sources": step1["available_sources"],
            "lookback_days": lookback_days,
            "enable_web_trace": enable_web_trace,
            "topic_focus": step1["topic_focus"],
            "topic_keywords": step1["topic_keywords"],
            "source_core_consensus": step1["source_core_consensus"],
            "extracted_entities": extracted_entities,
            "entity_reports": entity_reports,
            "overall_verdict": overall_verdict,
            "overall_verdict_label": verdict_zh.get(overall_verdict, overall_verdict),
            "overall_summary": overall_summary,
            "stats": {
                "entities_extracted": len(extracted_entities),
                "entities_analyzed": len(entity_reports),
                "archive_evidence_count": total_archive_hits,
                "web_evidence_count": total_web_hits,
                "analysis_mode": "llm" if any(r.get("analysis_mode") == "llm" for r in entity_reports) else "heuristic",
                "degraded_fallback": degraded_fallback,
            },
            "json_path": f"data/{json_rel}" if can_persist else None,
            "markdown_path": f"data/{md_rel}" if can_persist else None,
        }
        report["markdown"] = self.render_drilldown_markdown(report)

        if can_persist:
            with self.archive.storage.write_lock(
                owner="source_drilldown.save",
                domain="analytics_budget",
                ttl_seconds=60,
                wait_timeout_seconds=15.0,
            ):
                self.archive.storage.write_json(json_rel, report, indent=2)
                self.archive.storage.write_text(md_rel, report["markdown"])
                self._update_index(report, json_rel=json_rel, md_rel=md_rel)
        else:
            logger.warning(
                "Skipping permanent drilldown cache persistence for %s (degraded_fallback=True under configured Gemini key)",
                event_id,
            )

        return report

    def _update_index(self, report: dict[str, Any], *, json_rel: str, md_rel: str) -> None:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        items = [x for x in items if x.get("drilldown_id") != report["drilldown_id"]]
        items.insert(
            0,
            {
                "drilldown_id": report["drilldown_id"],
                "signature": report["signature"],
                "event_id": report["event_id"],
                "source_id": report.get("source_id"),
                "source_name": report["source_name"],
                "event_title": report["event_title"],
                "primary_bu": report["primary_bu"],
                "topic_focus": report["topic_focus"],
                "lookback_days": report["lookback_days"],
                "overall_verdict": report["overall_verdict"],
                "overall_verdict_label": report["overall_verdict_label"],
                "entities": [r["entity_name"] for r in report.get("entity_reports") or []],
                "generated_at": report["generated_at"],
                "json_rel": json_rel,
                "md_rel": md_rel,
            },
        )
        self.archive.storage.write_json(
            DRILLDOWN_INDEX_REL,
            {"updated_at": report["generated_at"], "total": len(items[:200]), "items": items[:200]},
            indent=2,
        )

    def list_drilldowns(self, event_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        if event_id:
            items = [x for x in items if x.get("event_id") == event_id]
        return items[: max(1, min(100, int(limit)))]

    def get_drilldown(self, drilldown_id: str) -> dict[str, Any] | None:
        index = self.archive.storage.read_json(DRILLDOWN_INDEX_REL, default={"items": []})
        items = list(index.get("items") or []) if isinstance(index, dict) else []
        for entry in items:
            if entry.get("drilldown_id") == drilldown_id:
                json_rel = entry.get("json_rel") or f"analytics/drilldowns/{entry['event_id']}/{drilldown_id}.json"
                data = self.archive.storage.read_json(json_rel)
                if isinstance(data, dict):
                    return data
        return None

    def find_cached_drilldown(self, event_id: str, signature: str) -> dict[str, Any] | None:
        for entry in self.list_drilldowns(event_id=event_id, limit=20):
            if entry.get("signature") == signature:
                loaded = self.get_drilldown(entry["drilldown_id"])
                if loaded is not None:
                    return loaded
        return None

    def render_drilldown_markdown(self, report: dict[str, Any]) -> str:
        return render_drilldown_markdown(report)
