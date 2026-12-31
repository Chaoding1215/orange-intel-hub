"""Structured LLM extraction & deterministic quota-fallback extractor (zero hardcoded taxonomy enums)."""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from backend.collector.recall import _normalize_plausible_date, infer_source_channel
from backend.config_utils import normalize_terminology, today_utc
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger(__name__)


class ExtractedEntities(BaseModel):
    executives: list[str] = Field(default_factory=list)
    vendors_partners: list[str] = Field(default_factory=list)
    regulators: list[str] = Field(default_factory=list)
    competitors: list[str] = Field(default_factory=list)


class ExtractedEventSchema(BaseModel):
    is_relevant_to_orange: bool = True
    is_relevant_to_watchlist: bool = False
    is_high_signal_intelligence: bool = True
    title: str
    primary_bu: str = "GROUP"
    related_bus: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    importance: int = 3
    summary_points: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    evidence_quote: str = ""
    evidence_quote_zh: str = ""
    language: str = "en"
    published_date: str | None = None
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)


class LocalizedEventItem(BaseModel):
    event_id: str
    title_zh: str
    summary_points_zh: list[str] = Field(default_factory=list)
    evidence_quote_zh: str = ""


class LocalizedBatchSchema(BaseModel):
    items: list[LocalizedEventItem] = Field(default_factory=list)


class StrategicEnrichItem(BaseModel):
    event_id: str
    keep: bool = True
    drop_reason: str = ""
    title_zh: str = ""
    summary_points_zh: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    importance: int = 3
    info_density_score: int = 70


class StrategicEnrichBatchSchema(BaseModel):
    items: list[StrategicEnrichItem] = Field(default_factory=list)


class MultiSourceSynthesisSchema(BaseModel):
    title_zh: str = ""
    summary_points_zh: list[str] = Field(default_factory=list)
    strategic_significance: str = ""
    future_impact: str = ""
    cross_source_synthesis: str = ""
    importance: int = 4
    info_density_score: int = 85


class FollowupQueryItem(BaseModel):
    query: str
    language: str = "en"
    primary_bu: str = "GROUP"


class FollowupQueriesSchema(BaseModel):
    queries: list[FollowupQueryItem] = Field(default_factory=list)


def extract_structured_event(
    *,
    llm_client: Any,
    registry: TaxonomyRegistry,
    raw_title: str,
    raw_text: str,
    source_name: str,
    original_url: str,
    published_at_hint: str | None,
    hint_bu: str,
    dimensions: list[dict[str, Any]],
    watchlist_item: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Call Gemini structured JSON output to normalize, summarize (3 CN bullets), tag, and extract quote."""
    eff_registry = TaxonomyRegistry(registry.raw_taxonomy, dimensions) if dimensions else registry
    eff_dims = eff_registry.active_dimensions
    terminology_map = eff_registry.terminology_map

    dim_desc = "\n".join(
        f"- {d['code']} ({d['label']}): {d.get('description', '')} | keywords: {', '.join(d.get('keywords', []))}"
        for d in eff_dims
    )
    bu_desc = "\n".join(
        f"- {code}: {cfg.get('label')} (executives: {', '.join(cfg.get('executives', []))})"
        for code, cfg in eff_registry.business_units.items()
    )
    wl_context = ""
    if watchlist_item:
        wl_context = (
            f"\nTARGET WATCHLIST TOPIC:\n"
            f"- ID: {watchlist_item['id']}\n"
            f"- Title: {watchlist_item['title']}\n"
            f"- Keywords: {', '.join(watchlist_item.get('keywords', []))}\n"
            "Set is_relevant_to_watchlist=true ONLY if this article genuinely reports on or advances this topic.\n"
        )

    system_instruction = (
        "You are a Chief Telecom Strategy Analyst advising Orange Group leadership (strategy cycle: Trust the Future 2026-2028).\n"
        "STRICT RULES:\n"
        "1. Set is_relevant_to_orange=false if Orange Group (including Orange France, Orange España/MasOrange, Orange Business, Orange Cyberdefense, OMEA/Sonatel/Jordan/Egypt/Morocco, Orange Polska/Belgium/Romania/Slovakia, TOTEM, Bleu, Orange Money/Max it, Orange Concessions, Mauritius Telecom) is NOT a primary subject, direct partner, or directly impacted regulated operator. Competitor-only announcements (e.g., Bell Canada, Vodafone, Telefónica, Deutsche Telekom, AT&T, Verizon, BT, SFR, Bouygues) where Orange is absent or only mentioned in passing/sidebar links MUST set is_relevant_to_orange=false.\n"
        "2. Set is_high_signal_intelligence=false for consumer mobile/broadband retail promos, handset discounts, generic product/tariff landing pages, stock-tip clickbait blogs, newsroom/author directory listing pages, daily multi-headline press roundups, or bare one-line fluff with no strategic/business/regulatory/technical significance.\n"
        "3. Terminology normalization MUST replace: MasOrange/MASORANGE -> Orange España; OBS/Orange Business Services -> Orange Business; Orange MEA -> OMEA.\n"
        "4. `title` MUST be in fluent Simplified Chinese (简体中文).\n"
        "5. `summary_points` MUST contain 3 high-density Simplified Chinese bullet points: [1] 核心事实与量化数据; [2] 背后动因与关键参与方; [3] 执行节奏或边界条件.\n"
        "6. `strategic_significance` (简体中文, 60-110字): 深度剖析该事件本身的战略意义——为何重要？反映了 Orange 在商业模式、区域布局、技术路线或竞争格局中的什么深层动向？（严禁简单复述标题或事实！）\n"
        "7. `future_impact` (简体中文, 60-110字): 前瞻研判未来 6-18 个月对 Orange 营收/CapEx、竞品策略、监管走势、供应商生态或跨板块复制的具体影响，并点明 1 个关键观察指标。\n"
        "8. `evidence_quote` MUST be a verbatim excerpt (1-2 sentences) copied directly from the original-language article text, AND `evidence_quote_zh` MUST be its accurate Simplified Chinese translation.\n"
        "9. Tag `dimensions` strictly from the allowed dimension codes below and score `importance` 1-5.\n"
        "10. NEVER output or modify URLs.\n"
        "11. Set `published_date` (YYYY-MM-DD) ONLY to the article's actual original publication date if explicitly present in the metadata or text; if not stated, return null (NEVER fabricate or guess today's date).\n"
    )

    clipped_text = raw_text[:7000]
    prompt = (
        f"BUSINESS UNITS:\n{bu_desc}\n\n"
        f"ALLOWED DIMENSIONS:\n{dim_desc}\n"
        f"{wl_context}\n"
        f"ARTICLE METADATA:\n"
        f"- Source: {source_name}\n"
        f"- Hint BU: {hint_bu}\n"
        f"- Published hint: {published_at_hint or 'unknown'}\n"
        f"- Original Title: {raw_title}\n\n"
        f"ARTICLE CONTENT:\n{clipped_text}\n"
    )

    try:
        parsed = llm_client.generate_json(
            prompt,
            system_instruction=system_instruction,
            response_schema=ExtractedEventSchema,
            deep=False,
            temperature=0.1,
            purpose="article_extract",
        )
    except Exception as exc:
        err_s = str(exc)
        if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s or "daily quota" in err_s.lower():
            logger.info("Gemini quota exhausted, using deterministic rule extractor for %s", original_url)
            return fallback_rule_extract(
                registry=eff_registry,
                raw_title=raw_title,
                raw_text=raw_text,
                source_name=source_name,
                original_url=original_url,
                published_at_hint=published_at_hint,
                hint_bu=hint_bu,
                dimensions=eff_dims,
                watchlist_item=watchlist_item,
            )
        raise

    if not parsed.get("is_relevant_to_orange", True):
        return None
    if not parsed.get("is_high_signal_intelligence", True):
        logger.info("LLM filtered out low-signal noise: %s", original_url)
        return None
    if watchlist_item and not parsed.get("is_relevant_to_watchlist", False):
        return None

    valid_dims = eff_registry.normalize_dimensions(parsed.get("dimensions"))
    primary_bu = eff_registry.normalize_bu(parsed.get("primary_bu"), fallback=hint_bu)
    related_bus = eff_registry.normalize_related_bus(parsed.get("related_bus"), primary_bu=primary_bu)

    hint_date_str = _normalize_plausible_date(published_at_hint)
    llm_date_str = _normalize_plausible_date(parsed.get("published_date"))
    verified_date_str = hint_date_str or llm_date_str
    date_verified = bool(verified_date_str)
    pub_date_str = verified_date_str or today_utc().isoformat()
    pub_at_final = published_at_hint if hint_date_str else f"{pub_date_str}T00:00:00Z"

    summary_points = [
        normalize_terminology(str(p).strip(), terminology_map)
        for p in (parsed.get("summary_points") or [])
        if str(p).strip()
    ][:3]

    return {
        "title": normalize_terminology(parsed.get("title") or raw_title, terminology_map),
        "title_original": raw_title,
        "published_at": pub_at_final,
        "published_date": pub_date_str,
        "date_verified": date_verified,
        "primary_bu": primary_bu,
        "related_bus": related_bus,
        "dimensions": valid_dims,
        "importance": max(1, min(5, int(parsed.get("importance") or 3))),
        "summary_points": summary_points,
        "summary": "；".join(summary_points),
        "strategic_significance": normalize_terminology(parsed.get("strategic_significance") or "", terminology_map),
        "future_impact": normalize_terminology(parsed.get("future_impact") or "", terminology_map),
        "entities": parsed.get("entities") or {},
        "evidence_quote": normalize_terminology(parsed.get("evidence_quote") or "", terminology_map),
        "evidence_quote_zh": normalize_terminology(parsed.get("evidence_quote_zh") or "", terminology_map),
        "language": (parsed.get("language") or "en").lower(),
        "source_channel": infer_source_channel(original_url, source_name, registry=eff_registry),
        "source_name": source_name,
        "original_url": original_url,
        "watchlist_id": watchlist_item["id"] if watchlist_item else None,
        "watchlist_ids": [watchlist_item["id"]] if watchlist_item else [],
        "verification_status": "VERIFIED",
    }


def fallback_rule_extract(
    *,
    registry: TaxonomyRegistry,
    raw_title: str,
    raw_text: str,
    source_name: str,
    original_url: str,
    published_at_hint: str | None,
    hint_bu: str,
    dimensions: list[dict[str, Any]],
    watchlist_item: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Quota-resilient deterministic extractor driven purely by SSOT TaxonomyRegistry."""
    eff_registry = TaxonomyRegistry(registry.raw_taxonomy, dimensions) if dimensions else registry
    eff_dims = eff_registry.active_dimensions
    terminology_map = eff_registry.terminology_map

    combined_lower = f"{raw_title} {raw_text[:2500]}".lower()
    if not any(t in combined_lower for t in ("orange", "masorange", "sonatel", "sosh", "totem", "أورنج")):
        return None

    if watchlist_item:
        wl_kws = [k.lower() for k in (watchlist_item.get("keywords") or []) if k]
        if wl_kws and not any(all(tok in combined_lower for tok in kw.split()[:2]) for kw in wl_kws):
            return None

    matched_dims: list[str] = []
    for dim in eff_dims:
        d_kws = [k.lower() for k in (dim.get("keywords") or []) if k]
        if any(kw in combined_lower for kw in d_kws):
            matched_dims.append(dim["code"])
    if not matched_dims and eff_dims:
        matched_dims = [eff_registry.default_dimension_code]

    all_execs = [
        ex
        for cfg in eff_registry.business_units.values()
        for ex in (cfg.get("executives") or [])
    ]
    known_vendors = [
        "Ericsson", "Nokia", "Huawei", "Cisco", "AWS", "Microsoft",
        "Google Cloud", "Mistral AI", "Telesat", "Eutelsat", "Capgemini", "Equitix",
    ]
    known_regs = ["ARCEP", "ANFR", "European Commission", "CNMC", "ANRT", "UKE"]

    found_execs = [e for e in all_execs if e.lower() in combined_lower]
    found_vendors = [v for v in known_vendors if v.lower() in combined_lower]
    found_regs = [r for r in known_regs if r.lower() in combined_lower]

    cleaned_lines = [
        re.sub(r"\s+", " ", ln).strip()
        for ln in re.split(r"(?<=[\.\!\?。！？])\s+|\n+", raw_text[:2500])
        if 35 <= len(ln.strip()) <= 320 and not ln.strip().startswith(("#", "http", "![", "[", "|"))
    ]
    points = [normalize_terminology(s, terminology_map) for s in cleaned_lines[:3]]
    if not points:
        points = [normalize_terminology(raw_title, terminology_map)]
    quote = next((s for s in cleaned_lines if "orange" in s.lower() or "masorange" in s.lower()), points[0])

    hint_date_str = _normalize_plausible_date(published_at_hint)
    date_verified = bool(hint_date_str)
    pub_date_str = hint_date_str or today_utc().isoformat()
    pub_at_final = published_at_hint if hint_date_str else f"{pub_date_str}T00:00:00Z"
    primary_bu = eff_registry.normalize_bu(hint_bu)
    source_channel = infer_source_channel(original_url, source_name, registry=eff_registry)
    importance = 4 if (eff_registry.is_primary_authority_channel(source_channel) or found_execs or watchlist_item) else 3

    return {
        "title": normalize_terminology(raw_title, terminology_map),
        "title_original": raw_title,
        "published_at": pub_at_final,
        "published_date": pub_date_str,
        "date_verified": date_verified,
        "primary_bu": primary_bu,
        "related_bus": [primary_bu],
        "dimensions": matched_dims[:3],
        "importance": importance,
        "summary_points": points,
        "summary": "；".join(points),
        "entities": {
            "executives": list(dict.fromkeys(found_execs)),
            "vendors_partners": list(dict.fromkeys(found_vendors)),
            "regulators": list(dict.fromkeys(found_regs)),
            "competitors": [],
        },
        "evidence_quote": normalize_terminology(quote, terminology_map),
        "evidence_quote_zh": "",
        "language": "fr" if primary_bu == "FRANCE" else ("es" if "españa" in combined_lower else "en"),
        "source_channel": source_channel,
        "source_name": source_name,
        "original_url": original_url,
        "watchlist_id": watchlist_item["id"] if watchlist_item else None,
        "watchlist_ids": [watchlist_item["id"]] if watchlist_item else [],
        "verification_status": "VERIFIED_QUOTA_FALLBACK",
    }
