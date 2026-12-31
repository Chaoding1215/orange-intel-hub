"""Daily batch policy, vendor schedule, sub-unit resolution, and scoped refresh query planner."""

from __future__ import annotations

from datetime import date
import logging
import re
from typing import Any

from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, load_dimensions
from backend.core.taxonomy_registry import TaxonomyRegistry

logger = logging.getLogger(__name__)


def load_daily_batch_policy(
    settings: Settings,
    archive: ArchiveEngine,
    llm: Any,
) -> dict[str, Any]:
    """Load active daily batch optimization & cosine noise filter policy (Drive/Local synced)."""
    defaults: dict[str, Any] = {
        "daily_search_days": int(getattr(settings, "daily_search_days", 1)),
        "daily_block_stale_merge": True,
        "daily_high_dup_official_only": True,
        "daily_high_dup_similarity_threshold": float(getattr(settings, "daily_high_dup_similarity_threshold", 0.90)),
        "daily_high_dup_text_overlap_threshold": float(getattr(settings, "daily_high_dup_text_overlap_threshold", 0.72)),
        "daily_max_sources_per_card": int(getattr(settings, "daily_max_sources_per_card", 5)),
        "daily_noise_cosine_threshold": float(getattr(settings, "daily_noise_cosine_threshold", 0.55)),
        "daily_resynthesis_deep_min_importance": 4,
        "daily_tavily_open_web_depth": "basic",
        "daily_vendor_lane_schedule": "alternate_days",
        "daily_pregen_tiered_enabled": True,
        "daily_pregen_detail_min_importance": 4,
        "daily_allow_gemini_grounding": bool(getattr(settings, "daily_allow_gemini_grounding", False)),
        "interactive_allow_gemini_grounding": bool(getattr(settings, "interactive_allow_gemini_grounding", True)),
    }
    try:
        from backend.budget_manager import BudgetManager

        bm = BudgetManager(settings, storage=archive.storage, archive=archive, llm_client=llm)
        pol = bm.load_policy(force_reload=False)
        bp = pol.get("batch_policy") or {}
        merged = dict(defaults)
        for k in defaults:
            if k in bp and bp[k] is not None:
                merged[k] = bp[k]
        return merged
    except Exception as exc:
        logger.debug("Fallback to Settings defaults for daily batch policy: %s", exc)
        return defaults


def should_run_vendor_lane(
    schedule: str,
    ref_date: date,
    *,
    missed_run_recovery: bool = False,
) -> bool:
    mode = str(schedule or "alternate_days").strip().lower()
    if mode == "off":
        return False
    if mode == "daily":
        return True
    if missed_run_recovery:
        return True
    if mode == "weekly":
        return ref_date.weekday() in (0, 3)
    return (ref_date.toordinal() % 2) == 0


def resolve_sub_unit(
    registry: TaxonomyRegistry,
    bu_code: str,
    sub_unit_code: str | None,
) -> tuple[str, dict[str, Any] | None]:
    code = str(sub_unit_code or "").strip().upper()
    if not code:
        return bu_code, None
    bus = registry.business_units
    if bu_code in bus:
        for su in bus[bu_code].get("sub_units") or []:
            if str(su.get("code") or "").strip().upper() == code:
                return bu_code, su
    for b_key, b_cfg in bus.items():
        for su in b_cfg.get("sub_units") or []:
            if str(su.get("code") or "").strip().upper() == code:
                return b_key, su
    return bu_code, None


def build_extra_focus_queries(
    llm: Any,
    extra_focus: str,
    *,
    anchor: str,
    lang: str,
    site_prefix: str = "",
    expand_with_llm: bool = False,
) -> list[dict[str, str]]:
    focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
    if not focus:
        return []
    out: list[dict[str, str]] = []
    if expand_with_llm and llm.has_gemini_key:
        lang_hint = (
            f"Generate 2 concise web news search queries: 1 in English ('en') and 1 in the local market language ('{lang}')."
            if lang and lang != "en"
            else "Generate 1 to 2 concise English ('en') web news search queries."
        )
        try:
            raw = llm.generate_json(
                (
                    f"Target Orange entity/scope: {anchor}\n"
                    f"User supplementary focus: {focus}\n"
                    f"{lang_hint} Faithfully translate any Chinese or non-local terms in the user's focus into precise telecom/industry keywords "
                    "(e.g. '5G SA首发' -> '5G SA standalone launch'), strictly stay on the user's focus topic without adding unrelated generic topics, "
                    'and include the exact target Orange entity name. Return JSON: {"queries": [{"q": "...", "lang": "en"}]}'
                ),
                temperature=0.1,
                purpose="focus_expand",
            )
            for item in (raw.get("queries") or [])[:2]:
                q_txt = re.sub(r"\s+", " ", str(item.get("q") or "").strip())
                if q_txt:
                    out.append({"q": f"{site_prefix}{q_txt}".strip(), "lang": str(item.get("lang") or lang)})
        except Exception as exc:
            logger.debug("LLM focus expansion skipped, using deterministic query fusion: %s", exc)

    if not out:
        base_q = focus if "orange" in focus.lower() or anchor.lower() in focus.lower() else f'"{anchor}" {focus}'
        out.append({"q": f"{site_prefix}{base_q}".strip(), "lang": lang})
    return out


def build_scoped_subset_queries(
    *,
    settings: Settings,
    archive: ArchiveEngine,
    llm: Any,
    registry: TaxonomyRegistry,
    bu: str = "ALL",
    sub_unit: str | None = None,
    keyword: str | None = None,
    custom_keywords: list[str] | None = None,
    extra_focus: str | None = None,
    include_default_queries: bool = False,
    dimensions: list[str] | None = None,
    source_name: str | None = None,
    event_ids: list[str] | None = None,
    active_events: list[dict[str, Any]] | None = None,
    expand_focus_with_llm: bool = False,
) -> list[dict[str, str]]:
    queries: list[dict[str, str]] = []
    seen_q: set[str] = set()
    bu_code, su_cfg = resolve_sub_unit(registry, (bu or "ALL").upper(), sub_unit)
    bu_lang = "fr" if bu_code == "FRANCE" else ("es" if bu_code == "EUROPE" else "en")
    if su_cfg and (su_cfg.get("search_queries") or []):
        first_sq = su_cfg["search_queries"][0]
        if isinstance(first_sq, dict) and first_sq.get("lang"):
            bu_lang = str(first_sq["lang"])

    anchor = (
        str(su_cfg.get("short_label") or su_cfg.get("code") or "Orange")
        if su_cfg
        else (
            "Orange Group"
            if bu_code in ("ALL", "GROUP")
            else ("Orange Business" if bu_code == "OB" else f"Orange {bu_code}")
        )
    )

    def _add_q(q_str: str, lang: str = "en") -> None:
        cleaned = re.sub(r"\s+", " ", str(q_str or "").strip())
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen_q:
            seen_q.add(key)
            queries.append({"q": cleaned, "lang": lang})

    site_prefix = ""
    if source_name:
        sn = str(source_name).strip()
        if "." in sn and " " not in sn:
            site_prefix = f"site:{sn} "
        elif sn:
            site_prefix = f'"{sn}" '

    cleaned_custom_kws = [str(k).strip() for k in (custom_keywords or []) if str(k).strip()]
    cleaned_extra_focus = re.sub(r"\s+", " ", str(extra_focus or "").strip())
    has_extra_focus = bool(cleaned_extra_focus)
    focus_only_mode = bool(has_extra_focus and not include_default_queries and not cleaned_custom_kws)

    if has_extra_focus:
        for fq in build_extra_focus_queries(
            llm,
            cleaned_extra_focus,
            anchor=anchor,
            lang=bu_lang,
            site_prefix=site_prefix,
            expand_with_llm=expand_focus_with_llm,
        ):
            _add_q(fq["q"], fq["lang"])

    if cleaned_custom_kws:
        for ck in cleaned_custom_kws[:4]:
            low_ck = ck.lower()
            if any(t in low_ck for t in ("orange", "totem", "sonatel", "masorange", "mauritius telecom")):
                q_body = ck
            else:
                q_body = f'"{anchor}" {ck}'
            _add_q(f"{site_prefix}{q_body}", bu_lang)

    bus = registry.business_units
    if su_cfg and not cleaned_custom_kws and (not has_extra_focus or include_default_queries):
        for item in (su_cfg.get("search_queries") or [])[:2]:
            q_s = item["q"] if isinstance(item, dict) else str(item)
            q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
            _add_q(f"{site_prefix}{q_s}", q_l)
    elif (
        not su_cfg
        and bu_code != "ALL"
        and bu_code in bus
        and has_extra_focus
        and include_default_queries
        and not cleaned_custom_kws
    ):
        for item in (bus[bu_code].get("search_queries") or [])[:2]:
            q_s = item["q"] if isinstance(item, dict) else str(item)
            q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
            _add_q(f"{site_prefix}{q_s}", q_l)

    if keyword and str(keyword).strip():
        kw_clean = str(keyword).strip()
        base = kw_clean if "orange" in kw_clean.lower() else f'"{anchor}" {kw_clean}'
        _add_q(f"{site_prefix}{base}", bu_lang)

    dim_list = [str(d).strip() for d in (dimensions or []) if str(d).strip()]
    if dim_list and not focus_only_mode:
        all_dims = {d["code"]: d for d in load_dimensions(settings, storage=archive.storage)}
        bu_hint = f"{anchor} " if su_cfg else ("" if bu_code in ("ALL", "GROUP") else f"{bu_code} ")
        for dc in dim_list[:3]:
            dm = all_dims.get(dc)
            if not dm:
                continue
            dkws = [str(k).strip() for k in (dm.get("keywords") or []) if str(k).strip()]
            q_body = " ".join(dkws[:2]) if dkws else dm.get("label", dc)
            base = f"{bu_hint}{q_body}" if "orange" in bu_hint.lower() else f"Orange {bu_hint}{q_body}"
            _add_q(f"{site_prefix}{base}", bu_lang)

    if source_name and not queries:
        bu_hint = "" if bu_code in ("ALL", "GROUP") else f"{bu_code} "
        _add_q(f"{site_prefix}Orange {bu_hint}telecom", bu_lang)

    if event_ids and not cleaned_custom_kws and not focus_only_mode:
        ev_list = active_events
        if ev_list is None:
            feed, _ = archive.load_active_feed(include_embeddings=False)
            ev_list = feed.get("events") or []
        ev_by_id = {e.get("event_id"): e for e in ev_list if e.get("event_id")}
        for eid in event_ids[:4]:
            ev = ev_by_id.get(eid)
            if not ev or len(queries) >= 5:
                break
            ents = ev.get("entities") or {}
            key_ents = [
                str(x).strip()
                for k in ("vendors_partners", "regulators", "executives")
                for x in (ents.get(k) or [])
                if str(x).strip() and str(x).strip().lower() != "orange"
            ]
            orig_t = (ev.get("title_original") or ev.get("title") or "").strip()
            ev_bu = ev.get("primary_bu", registry.default_bu)
            ev_lang = "fr" if ev_bu == "FRANCE" else "en"
            if key_ents:
                _add_q(f"{site_prefix}Orange {' '.join(key_ents[:2])}", ev_lang)
            elif orig_t:
                _add_q(f"{site_prefix}{orig_t[:68]}", ev_lang)

    if not queries:
        if bu_code != "ALL" and bu_code in bus:
            for item in (bus[bu_code].get("search_queries") or [])[:2]:
                q_s = item["q"] if isinstance(item, dict) else str(item)
                q_l = item.get("lang", bu_lang) if isinstance(item, dict) else bu_lang
                _add_q(f"{site_prefix}{q_s}", q_l)
        else:
            _add_q(f"{site_prefix}Orange Group telecom strategy 2026", "en")

    return queries[:6]


from backend.collector.scoped_estimator import estimate_scoped_refresh  # noqa: E402, F401

