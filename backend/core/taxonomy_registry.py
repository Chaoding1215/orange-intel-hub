"""Three-axis taxonomy Single Source of Truth (SSOT) registry.

Unifies:
1. Business Units (`business_units` in `config/orange_taxonomy.json`)
2. Source Channels (`source_channels` in `config/orange_taxonomy.json`)
3. Content Dimensions (`config/dimensions.json`)

Eliminates all hardcoded backend enums (`VALID_BUS`, `BU_LABELS`, `OFFICIAL_DOMAINS`,
`"STRATEGY_TECH"` default fallback, and hardcoded channel merge/cap checks).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from backend.config_utils import Settings, load_dimensions, load_taxonomy


def _clean_host(url: str) -> str:
    if not url:
        return ""
    host = (urlparse(url).netloc or "").lower().strip()
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def _domain_matches(host: str, domain: str) -> bool:
    d = str(domain or "").lower().strip().lstrip(".")
    if not host or not d:
        return False
    return host == d or host.endswith("." + d)


@dataclass(frozen=True)
class SourceChannelSpec:
    code: str
    label: str
    tier: float
    match_priority: float
    match_domains: tuple[str, ...]
    url_patterns: tuple[str, ...]
    match_name_keywords: tuple[str, ...]
    match_name_all_of: tuple[tuple[str, ...], ...]
    allow_high_dup_merge: bool
    bypass_source_cap: bool
    is_private: bool
    is_default: bool
    badge_token: str

    def to_meta(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "tier": self.tier,
            "match_priority": self.match_priority,
            "match_domains": list(self.match_domains),
            "url_patterns": list(self.url_patterns),
            "allow_high_dup_merge": self.allow_high_dup_merge,
            "bypass_source_cap": self.bypass_source_cap,
            "is_private": self.is_private,
            "is_default": self.is_default,
            "badge_token": self.badge_token,
        }


class TaxonomyRegistry:
    """In-memory view over the 3-axis SSOT configs (BU, source_channel, dimensions)."""

    def __init__(
        self,
        taxonomy: dict[str, Any] | None = None,
        dimensions: list[dict[str, Any]] | None = None,
    ) -> None:
        self._taxonomy: dict[str, Any] = taxonomy if isinstance(taxonomy, dict) else {}
        self._dimensions: list[dict[str, Any]] = [
            dict(d) for d in (dimensions or []) if isinstance(d, dict) and str(d.get("code") or "").strip()
        ]
        self._bu_map: dict[str, dict[str, Any]] = {}
        raw_bus = self._taxonomy.get("business_units")
        if isinstance(raw_bus, dict):
            for k, v in raw_bus.items():
                code = str(k or "").strip().upper()
                if code and isinstance(v, dict):
                    self._bu_map[code] = v

        self._channels: dict[str, SourceChannelSpec] = {}
        self._ordered_channels: list[SourceChannelSpec] = []
        self._parse_source_channels()

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        storage: Any | None = None,
        taxonomy: dict[str, Any] | None = None,
        dimensions: list[dict[str, Any]] | None = None,
    ) -> TaxonomyRegistry:
        tax = taxonomy if taxonomy is not None else load_taxonomy(settings)
        dims = dimensions if dimensions is not None else load_dimensions(settings, storage=storage)
        return cls(tax, dims)

    def _parse_source_channels(self) -> None:
        raw_channels = self._taxonomy.get("source_channels")
        if not isinstance(raw_channels, dict):
            return
        specs: list[SourceChannelSpec] = []
        for idx, (raw_code, cfg) in enumerate(raw_channels.items()):
            code = str(raw_code or "").strip().upper()
            if not code or not isinstance(cfg, dict):
                continue
            tier = float(cfg.get("tier", 2.0))
            priority = float(cfg.get("match_priority", tier + idx * 0.001))
            domains = tuple(
                str(d).strip().lower() for d in (cfg.get("match_domains") or []) if str(d).strip()
            )
            url_patterns = tuple(
                str(p).strip().lower() for p in (cfg.get("url_patterns") or []) if str(p).strip()
            )
            name_kws = tuple(
                str(k).strip().lower() for k in (cfg.get("match_name_keywords") or []) if str(k).strip()
            )
            all_of_groups: list[tuple[str, ...]] = []
            for grp in cfg.get("match_name_all_of") or []:
                if isinstance(grp, list):
                    cleaned = tuple(str(t).strip().lower() for t in grp if str(t).strip())
                    if cleaned:
                        all_of_groups.append(cleaned)
            spec = SourceChannelSpec(
                code=code,
                label=str(cfg.get("label") or code),
                tier=tier,
                match_priority=priority,
                match_domains=domains,
                url_patterns=url_patterns,
                match_name_keywords=name_kws,
                match_name_all_of=tuple(all_of_groups),
                allow_high_dup_merge=bool(cfg.get("allow_high_dup_merge", False)),
                bypass_source_cap=bool(cfg.get("bypass_source_cap", False)),
                is_private=bool(cfg.get("is_private", False)),
                is_default=bool(cfg.get("is_default", False)),
                badge_token=str(cfg.get("badge_token") or f"channel-{code.lower()}"),
            )
            self._channels[code] = spec
            specs.append(spec)
        self._ordered_channels = sorted(specs, key=lambda s: (s.match_priority, s.tier, s.code))

    # ------------------------------------------------------------------
    # Axis 1: Business Units
    # ------------------------------------------------------------------

    @property
    def raw_taxonomy(self) -> dict[str, Any]:
        return self._taxonomy

    @property
    def business_units(self) -> dict[str, dict[str, Any]]:
        return self._bu_map

    @property
    def valid_bus(self) -> set[str]:
        return set(self._bu_map.keys())

    @property
    def ordered_bu_codes(self) -> list[str]:
        return list(self._bu_map.keys())

    @property
    def bu_labels(self) -> dict[str, str]:
        return {code: str(cfg.get("label") or code) for code, cfg in self._bu_map.items()}

    @property
    def default_bu(self) -> str:
        if "GROUP" in self._bu_map:
            return "GROUP"
        if self._bu_map:
            return next(iter(self._bu_map.keys()))
        return "GROUP"

    def normalize_bu(self, bu: str | None, *, fallback: str | None = None) -> str:
        candidate = str(bu or "").strip().upper()
        if candidate and candidate in self._bu_map:
            return candidate
        fb = str(fallback or "").strip().upper()
        if fb and fb in self._bu_map:
            return fb
        return self.default_bu

    def normalize_related_bus(self, related: list[Any] | None, *, primary_bu: str) -> list[str]:
        primary = self.normalize_bu(primary_bu)
        out: list[str] = []
        for item in related or []:
            code = str(item or "").strip().upper()
            if code in self._bu_map and code not in out:
                out.append(code)
        if primary not in out:
            out.insert(0, primary)
        return out

    # ------------------------------------------------------------------
    # Axis 2: Source Channels & Quality Policy
    # ------------------------------------------------------------------

    @property
    def quality_policy(self) -> dict[str, Any]:
        qp = self._taxonomy.get("quality_policy")
        return qp if isinstance(qp, dict) else {}

    @property
    def terminology_map(self) -> dict[str, str]:
        tm = self._taxonomy.get("terminology_map")
        return tm if isinstance(tm, dict) else {}

    @property
    def source_channels(self) -> dict[str, SourceChannelSpec]:
        return self._channels

    @property
    def channel_codes(self) -> list[str]:
        return [spec.code for spec in self._ordered_channels]

    @property
    def default_channel_code(self) -> str:
        for spec in self._ordered_channels:
            if spec.is_default:
                return spec.code
        if "MAINSTREAM_MEDIA" in self._channels:
            return "MAINSTREAM_MEDIA"
        for spec in self._ordered_channels:
            if not spec.is_private:
                return spec.code
        return "MAINSTREAM_MEDIA"

    def get_channel(self, code: str | None) -> SourceChannelSpec | None:
        key = str(code or "").strip().upper()
        return self._channels.get(key)

    def normalize_channel(self, code: str | None) -> str:
        key = str(code or "").strip().upper()
        if key and key in self._channels:
            return key
        return self.default_channel_code

    def is_private_channel(self, code: str | None) -> bool:
        spec = self.get_channel(code)
        if spec is not None:
            return spec.is_private
        return str(code or "").strip().upper() == "PRIVATE_LOCAL"

    def channel_allows_high_dup_merge(self, code: str | None) -> bool:
        spec = self.get_channel(code)
        if spec is not None:
            return spec.allow_high_dup_merge
        return False

    def channel_bypasses_source_cap(self, code: str | None) -> bool:
        spec = self.get_channel(code)
        if spec is not None:
            return spec.bypass_source_cap
        return False

    def channel_tier(self, code: str | None) -> float:
        spec = self.get_channel(code)
        return spec.tier if spec is not None else 2.0

    def is_primary_authority_channel(self, code: str | None) -> bool:
        spec = self.get_channel(code)
        if spec is None:
            return False
        return (not spec.is_private) and spec.tier <= 1.0

    def is_corroborating_priority_channel(self, code: str | None) -> bool:
        spec = self.get_channel(code)
        if spec is None:
            return False
        return (not spec.is_private) and spec.tier <= 1.5

    def skip_local_fetch_domains(self) -> set[str]:
        raw = self.quality_policy.get("skip_local_fetch_domains")
        if isinstance(raw, list) and raw:
            return {str(d).strip().lower() for d in raw if str(d).strip()}
        return set()

    def infer_source_channel(self, url: str, source_name: str = "") -> str:
        host = _clean_host(url)
        url_low = (url or "").lower()
        name_low = (source_name or "").lower()

        candidates = [s for s in self._ordered_channels if not s.is_private and not s.is_default]

        # Pass 1: domain and explicit URL pattern rules (highest precision)
        for spec in candidates:
            if host and any(_domain_matches(host, d) for d in spec.match_domains):
                return spec.code
            if url_low and any(pat in url_low for pat in spec.url_patterns):
                return spec.code

        # Pass 2: source name rules (all-of phrases and single keywords)
        if name_low:
            for spec in candidates:
                if any(all(tok in name_low for tok in grp) for grp in spec.match_name_all_of):
                    return spec.code
                if any(kw in name_low for kw in spec.match_name_keywords):
                    return spec.code

        return self.default_channel_code

    def channel_domains(self, code: str) -> list[str]:
        spec = self.get_channel(code)
        return list(spec.match_domains) if spec is not None else []

    # ------------------------------------------------------------------
    # Axis 3: Content Dimensions
    # ------------------------------------------------------------------

    @property
    def active_dimensions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, d in enumerate(self._dimensions):
            code = str(d.get("code") or "").strip().upper()
            if not code:
                continue
            item = dict(d)
            item["code"] = code
            item["label"] = str(d.get("label") or code)
            item["description"] = str(d.get("description") or "")
            item["keywords"] = [str(k).strip() for k in (d.get("keywords") or []) if str(k).strip()]
            item["is_custom"] = bool(d.get("is_custom", False))
            item["is_default_fallback"] = bool(d.get("is_default_fallback", False))
            item["daily_search_enabled"] = bool(d.get("daily_search_enabled", False))
            item["daily_query_templates"] = [
                q for q in (d.get("daily_query_templates") or []) if q
            ]
            item["badge_token"] = str(d.get("badge_token") or f"dim-custom-{(idx % 6) + 1}")
            out.append(item)
        return out

    @property
    def dimension_codes(self) -> set[str]:
        return {d["code"] for d in self.active_dimensions}

    @property
    def default_dimension_code(self) -> str:
        dims = self.active_dimensions
        for d in dims:
            if d.get("is_default_fallback"):
                return str(d["code"])
        if dims:
            return str(dims[0]["code"])
        return "GENERAL"

    def normalize_dimensions(self, dims: list[Any] | None) -> list[str]:
        allowed = self.dimension_codes
        cleaned: list[str] = []
        for raw in dims or []:
            code = str(raw or "").strip().upper()
            if code in allowed and code not in cleaned:
                cleaned.append(code)
        if not cleaned:
            cleaned = [self.default_dimension_code]
        return cleaned

    @property
    def daily_search_dimensions(self) -> list[dict[str, Any]]:
        return [d for d in self.active_dimensions if d.get("daily_search_enabled")]

    def build_dimension_daily_queries(self, *, max_per_dim: int = 2) -> list[dict[str, str]]:
        """Generate lightweight daily supplementary queries for dimensions with daily_search_enabled=True."""
        queries: list[dict[str, str]] = []
        seen: set[str] = set()
        for dim in self.daily_search_dimensions:
            code = str(dim["code"])
            label = str(dim.get("label") or code)
            added_for_dim = 0
            templates = dim.get("daily_query_templates") or []
            for tpl in templates:
                if added_for_dim >= max_per_dim:
                    break
                if isinstance(tpl, dict):
                    q_str = str(tpl.get("q") or "").strip()
                    lang = str(tpl.get("lang") or "en").strip() or "en"
                else:
                    q_str = str(tpl or "").strip()
                    lang = "en"
                if not q_str:
                    continue
                key = q_str.lower()
                if key in seen:
                    continue
                seen.add(key)
                queries.append({"dimension_code": code, "dimension_label": label, "q": q_str, "lang": lang})
                added_for_dim += 1

            # Fallback: synthesize a compact Orange-anchored query from keywords if templates omitted
            if added_for_dim == 0:
                kws = [k for k in (dim.get("keywords") or []) if len(k) >= 2][:4]
                if kws:
                    joined = " OR ".join(f'"{k}"' if " " in k else k for k in kws)
                    q_str = f'"Orange" ({joined})'
                    key = q_str.lower()
                    if key not in seen:
                        seen.add(key)
                        queries.append({"dimension_code": code, "dimension_label": label, "q": q_str, "lang": "en"})
        return queries

    def build_dimension_semantic_anchors(self) -> list[tuple[str, str]]:
        """Build semantic anchor texts for every active dimension (used in Max-Pooling cosine gate)."""
        anchors: list[tuple[str, str]] = []
        for dim in self.active_dimensions:
            code = str(dim["code"])
            label = str(dim.get("label") or code)
            desc = str(dim.get("description") or "").strip()
            kws = ", ".join(str(k) for k in (dim.get("keywords") or [])[:12])
            parts = [f"Orange Group telecom intelligence dimension {code} ({label})."]
            if desc:
                parts.append(desc)
            if kws:
                parts.append(f"Keywords: {kws}.")
            anchors.append((code, " ".join(parts)))
        return anchors

    # ------------------------------------------------------------------
    # Unified API Metadata Payload (`GET /api/taxonomy/meta`)
    # ------------------------------------------------------------------

    def to_meta_payload(self) -> dict[str, Any]:
        bu_items: list[dict[str, Any]] = []
        for code, cfg in self._bu_map.items():
            sub_units = [
                {
                    "code": str(su.get("code") or ""),
                    "label": str(su.get("label") or su.get("code") or ""),
                    "short_label": str(su.get("short_label") or su.get("label") or su.get("code") or ""),
                    "group": str(su.get("group") or ""),
                }
                for su in (cfg.get("sub_units") or [])
                if isinstance(su, dict) and su.get("code")
            ]
            bu_items.append(
                {
                    "code": code,
                    "label": str(cfg.get("label") or code),
                    "badge_token": str(cfg.get("badge_token") or f"bu-{code.lower()}"),
                    "executives": list(cfg.get("executives") or []),
                    "languages": list(cfg.get("languages") or []),
                    "sub_units": sub_units,
                }
            )
        return {
            "strategy_cycle": str(self._taxonomy.get("strategy_cycle") or ""),
            "default_bu": self.default_bu,
            "default_channel": self.default_channel_code,
            "default_dimension": self.default_dimension_code,
            "business_units": bu_items,
            "source_channels": [spec.to_meta() for spec in self._ordered_channels],
            "dimensions": self.active_dimensions,
            "terminology_map": dict(self.terminology_map),
        }
