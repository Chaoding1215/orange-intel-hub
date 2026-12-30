"""Quality density scoring, pre-fetch reranking, and Max-Pooling multi-anchor cosine noise gate.

Multi-anchor cosine gate:
Computes candidate similarity against `[primary_anchor_vec ∪ active_dimension_anchor_vecs]`
and takes the **Max-Pooling maximum cosine similarity**, ensuring articles matching newly added
or custom dimensions are never rejected by legacy BU anchors.
"""

from __future__ import annotations

from datetime import date, timedelta
import logging
import re
from typing import Any
from urllib.parse import urlparse

import numpy as np

from backend.archive_engine import _extract_valid_date_str
from backend.collector.recall import infer_source_channel
from backend.config_utils import parse_iso_date, today_utc
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult
from backend.pdf_extractor import is_pdf_url

logger = logging.getLogger(__name__)

NOISE_TITLE_OR_URL_PATTERNS = [
    r"forfait\s+sans\s+engagement",
    r"\bbon(?:s)?\s+plan(?:s)?\b",
    r"\bblack\s+friday\b",
    r"\bcode\s+promo\b",
    r"\bpromo(?:tion)?\s+mobile\b",
    r"\bbull\s+call\b",
    r"\bstock\s+(?:surge|rally|soars|jumps)\b",
    r"\bprice\s+target\b",
    r"\bbuy\s+or\s+sell\b",
    r"\bhow\s+to\s+(?:cancel|activate|reset)\b",
    r"无合约套餐",
    r"终端优惠活动",
    r"手机套餐.*优惠",
    r"股票看涨",
    r"看涨呼吁",
    r"优惠促销",
    r"套餐推荐",
    r"/cartes-de-couverture",
    r"/boutique/",
    r"/shop/",
    r"/assistance/",
    r"/aide/",
    r"/tarifs/",
    r"/forfait",
    r"/knowledge/company/",
    r"/login",
    r"/signup",
    r"/auteurs?/",
    r"/authors?/",
    r"/page/\d+(?:/|\?|\s|$)",
    r"/la-revue-de-presse/",
    r"les-titres-de-la-presse",
    r"/(?:tag|tags|category|categories|topic|topics|dossier|dossiers)/[^/\s]+/?(?:\?|\s|$)",
    r"/search(?:/|\?|\s|$)",
]

_INDEX_LANDING_PATH_RE = re.compile(
    r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?(?:/(?:insights|news|press|media|corporate|group|about|resources|ressources))?"
    r"/(?:newsroom|news|press|press-releases|media|actualites|actualités|"
    r"communiques-de-presse|blog|articles|insights|investors|publications|releases)$",
    flags=re.IGNORECASE,
)

STRATEGIC_SIGNAL_TERMS = [
    "strategy", "stratégie", "estrategia", "trust the future", "capex", "ebitda",
    "revenue", "chiffre d'affaires", "m&a", "acquisition", "buyout", "consolidation",
    "synerg", "sovereign cloud", "cloud souverain", "bleu", "live intelligence",
    "alternative wan", "evolution platform", "cyberdefense", "5g sa", "ai-ran",
    "open ran", "ai-native", "cuivre", "copper", "extinction 2g", "2g shutdown",
    "arcep", "anfr", "cnmc", "anrt", "uke", "digital networks act", "european commission",
    "regulator", "spectrum", "fréquences", "satellite", "leo", "telesat", "eutelsat",
    "starlink", "subsea", "câble sous-marin", "totem", "fiberco", "ftth",
    "orange money", "max it", "sonatel", "contract", "partnership", "consortium",
    "joint venture", "investment", "investissement", "inversión", "ceo", "heydemann",
    "mousnier-lompré", "hénique", "spenger", "shaker", "ericsson", "nokia", "huawei",
    "mistral", "aws", "microsoft", "google cloud", "quantum", "data center",
]


def _is_low_value_page(url: str, title: str, blocked_domains: list[str] | None = None) -> bool:
    """Reject consumer retail promo pages, directory/author/digest index pages, and blocked domains."""
    lower_u = (url or "").lower()
    lower_t = (title or "").lower()
    parsed = urlparse(lower_u)
    host = parsed.netloc
    if host.startswith("www."):
        host = host[4:]

    for bd in (blocked_domains or []):
        bd_l = bd.lower()
        if host == bd_l or host.endswith("." + bd_l):
            return True

    combined = f"{lower_u} {lower_t}"
    for pat in NOISE_TITLE_OR_URL_PATTERNS:
        if re.search(pat, combined, flags=re.IGNORECASE):
            return True

    clean_path = (parsed.path or "").rstrip("/")
    if _INDEX_LANDING_PATH_RE.match(clean_path):
        return True
    if re.search(r"(?:^|&)(?:page|paged)=\d+", parsed.query or "") and clean_path.count("/") <= 2:
        return True
    if parsed.path in ("", "/") and len(title or "") < 35:
        return True
    return False


def evaluate_source_quality(
    *,
    url: str,
    title: str,
    text: str,
    source_name: str = "",
    quality_policy: dict[str, Any] | None = None,
    is_watchlist_hit: bool = False,
    registry: TaxonomyRegistry | None = None,
) -> dict[str, Any]:
    """Score source information density (0-100) and reject thin/retail/clickbait noise."""
    policy = quality_policy or (registry.quality_policy if registry is not None else {})
    min_score = int(policy.get("min_density_score", 45))
    blocked = policy.get("blocked_domains") or []
    tier1_domains = [d.lower() for d in (policy.get("tier1_authority_domains") or [])]
    corroborating_only_domains = [d.lower() for d in (policy.get("corroborating_only_domains") or [])]

    if _is_low_value_page(url, title, blocked_domains=blocked):
        return {
            "passed": False,
            "density_score": 10,
            "authority_tier": "BLOCKED",
            "corroborating_only": False,
            "reason": "blocked_domain_or_retail_promo_pattern",
        }

    host = urlparse((url or "").lower()).netloc
    if host.startswith("www."):
        host = host[4:]
    lower_src = (source_name or "").lower()

    is_corroborating_domain = any(host == d or host.endswith("." + d) for d in corroborating_only_domains)

    score = 22
    is_tier1 = any(host == d or host.endswith("." + d) for d in tier1_domains) or any(
        brand in lower_src
        for brand in (
            "orange newsroom", "orange business", "reuters", "bloomberg", "financial times",
            "les echos", "les échos", "light reading", "mobile world live", "telecomtv",
            "capacity", "total telecom", "euractiv", "agence ecofin", "cinco días",
            "developing telecoms", "arcep", "anfr", "isg",
        )
    )
    channel = infer_source_channel(url, source_name, registry=registry)
    ch_tier = registry.channel_tier(channel) if registry is not None else (
        1.0 if channel == "OFFICIAL" else (1.5 if channel in ("VENDOR", "PARTNER") else 2.0)
    )
    if is_tier1 or ch_tier <= 1.0:
        score += 30
        authority_tier = "TIER1"
    elif ch_tier <= 1.5:
        score += 22
        authority_tier = "TIER1_5"
    elif is_corroborating_domain:
        score -= 4
        authority_tier = "TIER3_CORROBORATING_ONLY"
    else:
        score += 10
        authority_tier = "TIER2"

    body_len = len((text or "").strip())
    if body_len >= 1500:
        score += 22
    elif body_len >= 700:
        score += 16
    elif body_len >= 320:
        score += 10
    elif body_len >= 160:
        score += 3
    else:
        score -= 15

    combined = f"{title} {text[:4000]}"
    quant_hits = len(
        re.findall(
            r"(?:\d+(?:[\.,]\d+)?\s*(?:%|€|\$|million|billion|milliard|M€|B€|GHz|Gbps|sites|abonnés|clients|万|亿))",
            combined,
            flags=re.IGNORECASE,
        )
    )
    score += min(12, quant_hits * 3)

    lower_comb = combined.lower()
    strat_hits = sum(1 for term in STRATEGIC_SIGNAL_TERMS if term in lower_comb)
    score += min(16, strat_hits * 3)

    if is_watchlist_hit:
        score += 8

    density_score = max(0, min(100, int(score)))
    corroborating_only = bool(is_corroborating_domain and not is_watchlist_hit and density_score < 76)
    if body_len < 140 and authority_tier in ("TIER2", "TIER3_CORROBORATING_ONLY") and not is_watchlist_hit:
        return {
            "passed": False,
            "density_score": min(density_score, 35),
            "authority_tier": authority_tier,
            "corroborating_only": corroborating_only,
            "reason": "too_thin_non_authoritative_blurb",
        }

    passed = density_score >= min_score
    return {
        "passed": passed,
        "density_score": density_score,
        "authority_tier": authority_tier,
        "corroborating_only": corroborating_only,
        "reason": "ok" if passed else f"density_below_threshold({density_score}<{min_score})",
    }


def resolve_authority_domains(
    quality_policy: dict[str, Any],
    bu_code: str,
    sub_unit_cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Return targeted Tier-1 official/regulatory/trade domains for Tavily's Authority Whitelist lane."""
    by_bu = quality_policy.get("tier1_domains_by_bu") or {}
    base = list(by_bu.get((bu_code or "").upper()) or quality_policy.get("tier1_authority_domains") or [])
    extra: list[str] = []
    if sub_unit_cfg:
        su_code = str(sub_unit_cfg.get("code") or "").upper()
        su_domain_hints: dict[str, list[str]] = {
            "ORANGE_POLSKA": ["biuroprasowe.orange.pl", "telko.in", "telepolis.pl", "uke.gov.pl"],
            "ORANGE_ESPANA": ["saladecomunicacion.masorange.es", "masorange.es", "cincodias.elpais.com", "expansion.com", "eleconomista.es", "cnmc.es"],
            "ORANGE_BELGIUM": ["orange.be", "bipt.be"],
            "ORANGE_ROMANIA": ["orange.ro"],
            "ORANGE_SLOVAKIA": ["orange.sk"],
            "ORANGE_LUXEMBOURG": ["orange.lu"],
            "ORANGE_MOLDOVA": ["orange.md"],
            "ORANGE_SENEGAL": ["sonatel.sn", "agenceecofin.com"],
            "ORANGE_MOROCCO": ["orange.ma", "anrt.ma", "agenceecofin.com"],
            "ORANGE_EGYPT": ["orange.eg", "zawya.com"],
            "ORANGE_JORDAN": ["orange.jo", "zawya.com"],
            "MAURITIUS_TELECOM": ["telecom.mu"],
            "ORANGE_CYBERDEFENSE": ["orangecyberdefense.com", "orange-business.com"],
            "ORANGE_INNOVATION": ["techinsights.orange.com", "newsroom.orange.com"],
            "ORANGE_WHOLESALE": ["newsroom.orange.com", "subtelforum.com", "capacitymedia.com"],
            "TOTEM": ["totem-towers.com", "newsroom.orange.com"],
            "ORANGE_CONCESSIONS": ["newsroom.orange.com", "arcep.fr", "lesechos.fr"],
        }
        extra.extend(su_domain_hints.get(su_code, []))
    merged = list(dict.fromkeys(str(d).strip().lower() for d in (extra + base) if str(d).strip()))
    return merged[:25]


def resolve_vendor_domains(registry: TaxonomyRegistry) -> list[str]:
    """Return strategic vendor/partner newsroom domains derived purely from SSOT taxonomy."""
    cfg = registry.quality_policy.get("vendor_partner_domains") or registry.channel_domains("VENDOR")
    return list(dict.fromkeys(str(d).strip().lower() for d in cfg if str(d).strip()))[:20]


def rerank_candidates(
    candidates: list[SearchResult],
    *,
    registry: TaxonomyRegistry,
    focus_terms: list[str] | None = None,
    authority_domains: list[str] | None = None,
) -> list[SearchResult]:
    """Zero-LLM pre-fetch reranker prioritizing channel tier, focus relevance, freshness & depth."""
    if len(candidates) <= 1:
        return list(candidates)

    qp = registry.quality_policy
    tier1_set = {
        str(d).strip().lower()
        for d in ((qp.get("tier1_authority_domains") or []) + (authority_domains or []))
        if str(d).strip()
    }
    corrob_only_set = {
        str(d).strip().lower()
        for d in (qp.get("corroborating_only_domains") or [])
        if str(d).strip()
    }
    cleaned_focus = [
        tok.lower()
        for raw in (focus_terms or [])
        for tok in re.split(r"[\s,，;；/|+]+", str(raw or "").strip())
        if len(tok) >= 2 and tok.lower() not in {"orange", "the", "and", "for", "with", "from"}
    ]
    cleaned_focus = list(dict.fromkeys(cleaned_focus))[:12]
    today_d = today_utc()

    def _score(sr: SearchResult) -> tuple[float, int]:
        url_l = (sr.url or "").lower()
        host = urlparse(url_l).netloc
        if host.startswith("www."):
            host = host[4:]

        channel = registry.infer_source_channel(sr.url, sr.source_name)
        ch_tier = registry.channel_tier(channel)
        is_tier1 = any(host == d or host.endswith("." + d) for d in tier1_set)
        is_corrob = any(host == d or host.endswith("." + d) for d in corrob_only_set)

        pts = 0.0
        if ch_tier <= 1.0:
            pts += 40.0
        elif ch_tier <= 1.5:
            pts += 32.0
        elif is_tier1:
            pts += 26.0
        elif is_corrob:
            pts -= 18.0
        else:
            pts += 8.0

        if sr.provider == "tavily_authority":
            pts += 6.0
        if is_pdf_url(url_l):
            pts += 10.0
        if "news.google.com" in host:
            pts -= 4.0

        title_l = (sr.title or "").lower()
        snip_l = (sr.snippet or "").lower()
        if cleaned_focus:
            t_hits = sum(1 for t in cleaned_focus if t in title_l)
            s_hits = sum(1 for t in cleaned_focus if t in snip_l and t not in title_l)
            pts += min(24.0, t_hits * 8.0) + min(9.0, s_hits * 3.0)

        if sr.published_at:
            try:
                age_days = max(0, (today_d - parse_iso_date(sr.published_at)).days)
                if age_days <= 3:
                    pts += 10.0
                elif age_days <= 7:
                    pts += 7.0
                elif age_days <= 30:
                    pts += 4.0
            except Exception:
                pass

        if len(sr.raw_content or "") >= 600:
            pts += 6.0
        elif len(sr.snippet or "") >= 160:
            pts += 3.0

        if sr.semantic_similarity is not None:
            pts += max(0.0, float(sr.semantic_similarity)) * 22.0

        return (pts, len(sr.raw_content or ""))

    return sorted(candidates, key=_score, reverse=True)


def build_bu_semantic_anchor(bu_code: str, bu_cfg: dict[str, Any]) -> str:
    """Build a concise semantic anchor text representing a BU's strategic keywords and queries."""
    label = str(bu_cfg.get("label") or bu_code).strip()
    kws = [str(k).strip() for k in (bu_cfg.get("keywords") or []) if str(k).strip()][:14]
    execs = [str(e).strip() for e in (bu_cfg.get("executives") or []) if str(e).strip()][:6]
    queries = [
        (q.get("q") if isinstance(q, dict) else str(q)).strip()
        for q in (bu_cfg.get("search_queries") or [])
        if (q.get("q") if isinstance(q, dict) else str(q)).strip()
    ][:4]
    parts = [f"Orange Group {bu_code} ({label}) telecom strategic intelligence"]
    if kws:
        parts.append("Keywords: " + ", ".join(kws))
    if queries:
        parts.append("Focus queries: " + " | ".join(queries))
    if execs:
        parts.append("Executives: " + ", ".join(execs))
    return "\n".join(parts)


def build_watchlist_semantic_anchor(wl: dict[str, Any]) -> str:
    """Build a focused semantic anchor text for a Watchlist item."""
    title = str(wl.get("title") or "").strip()
    bu = str(wl.get("primary_bu") or "GROUP").strip()
    kws = [str(k).strip() for k in (wl.get("keywords") or []) if str(k).strip()][:10]
    parts = [f"Orange Group {bu} watchlist topic: {title}"]
    if kws:
        parts.append("Keywords: " + ", ".join(kws))
    return "\n".join(parts)


def _l2_normalize_matrix(mat: np.ndarray) -> np.ndarray:
    arr = np.asarray(mat, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return arr / norms


def filter_candidates_by_semantic_cosine(
    candidates: list[SearchResult],
    *,
    llm_client: Any,
    registry: TaxonomyRegistry,
    dedup_similarity_threshold: float,
    anchor_text: str,
    extra_anchor_texts: list[str] | None = None,
    cosine_threshold: float,
    ref_date: date,
    existing_active_mat: Any = None,
    existing_active_events: list[dict[str, Any]] | None = None,
    high_dup_official_only: bool = True,
    high_dup_similarity_threshold: float = 0.90,
    block_stale_merge: bool = True,
    merge_min_published_date: date | None = None,
    max_stale_age_days: int = 1,
    stats_bucket: dict[str, Any] | None = None,
) -> list[SearchResult]:
    """Pre-LLM active noise filter with Max-Pooling multi-anchor cosine (`[BU ∪ active dimensions]`)."""
    if not candidates:
        return []

    stats = stats_bucket if stats_bucket is not None else {}
    stale_cutoff = ref_date - timedelta(days=max(0, int(max_stale_age_days)))
    eff_merge_min_date = merge_min_published_date if merge_min_published_date is not None else ref_date

    # Step A: Zero-cost stale published_at pre-filter
    fresh_candidates: list[SearchResult] = []
    for sr in candidates:
        pub_str = _extract_valid_date_str(sr.published_at)
        if pub_str:
            try:
                if parse_iso_date(pub_str) < stale_cutoff:
                    stats["stale_pre_filtered_count"] = int(stats.get("stale_pre_filtered_count", 0)) + 1
                    continue
            except Exception:
                pass
        fresh_candidates.append(sr)

    if not fresh_candidates:
        return []

    eff_threshold = max(0.0, min(0.95, float(cosine_threshold or 0.0)))
    has_active_mat = (
        existing_active_mat is not None
        and hasattr(existing_active_mat, "size")
        and existing_active_mat.size > 0
        and existing_active_events
    )
    if eff_threshold <= 0.0 and not has_active_mat:
        return fresh_candidates

    # Step B: Single batched embedding for [primary_anchor, *extra_anchors, *candidates]
    anchor_list = [anchor_text] + [t for t in (extra_anchor_texts or []) if str(t).strip()]
    num_anchors = len(anchor_list)
    cand_texts = [
        f"{(sr.title or '').strip()}\n{(sr.snippet or '')[:600]}".strip() or sr.url
        for sr in fresh_candidates
    ]
    try:
        vecs = llm_client.embed_texts([*anchor_list, *cand_texts])
    except Exception as exc:
        logger.warning("Pre-LLM semantic cosine filter skipped due to embedding error: %s", exc)
        return fresh_candidates

    if vecs is None or getattr(vecs, "ndim", 0) != 2 or vecs.shape[0] != num_anchors + len(fresh_candidates):
        return fresh_candidates

    anchor_mat = _l2_normalize_matrix(vecs[:num_anchors])
    cand_mat = _l2_normalize_matrix(vecs[num_anchors:])
    # Max-Pooling across [BU anchor ∪ active dimension anchors]
    sim_to_anchors = cand_mat @ anchor_mat.T
    anchor_sims = np.max(sim_to_anchors, axis=1)

    active_max_sims: np.ndarray | None = None
    if existing_active_mat is not None and has_active_mat and existing_active_mat.shape[1] == cand_mat.shape[1]:
        try:
            sim_mat = cand_mat @ _l2_normalize_matrix(existing_active_mat).T
            if sim_mat.size > 0:
                active_max_sims = np.max(sim_mat, axis=1)
        except Exception as exc:
            logger.debug("Pre-LLM active matrix dot-product skipped: %s", exc)

    kept: list[SearchResult] = []
    samples = stats.setdefault("noise_filtered_samples", [])

    for idx, sr in enumerate(fresh_candidates):
        sim_val = float(anchor_sims[idx]) if idx < len(anchor_sims) else 1.0
        sr.semantic_similarity = round(sim_val, 4)

        if eff_threshold > 0.0 and sim_val < eff_threshold:
            stats["noise_filtered_count"] = int(stats.get("noise_filtered_count", 0)) + 1
            if len(samples) < 12:
                samples.append(
                    {
                        "title": (sr.title or "")[:100],
                        "url": sr.url,
                        "similarity": round(sim_val, 4),
                        "threshold": round(eff_threshold, 3),
                    }
                )
            continue

        if active_max_sims is not None and idx < len(active_max_sims):
            max_ex_sim = float(active_max_sims[idx])
            channel = registry.infer_source_channel(sr.url, sr.source_name)
            pub_str = _extract_valid_date_str(sr.published_at)
            is_stale_for_merge = bool(pub_str and parse_iso_date(pub_str) < eff_merge_min_date)

            if block_stale_merge and is_stale_for_merge and max_ex_sim >= float(dedup_similarity_threshold):
                stats["stale_pre_filtered_count"] = int(stats.get("stale_pre_filtered_count", 0)) + 1
                continue

            if (
                high_dup_official_only
                and not registry.channel_allows_high_dup_merge(channel)
                and max_ex_sim >= float(high_dup_similarity_threshold)
            ):
                stats["pre_dup_filtered_count"] = int(stats.get("pre_dup_filtered_count", 0)) + 1
                continue

        kept.append(sr)

    return kept
