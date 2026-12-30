"""Cross-cutting EventContextLoader & EvidenceCitationRegistry kernel.

Responsibilities:
1. Batch event lookup (`load_events_by_ids`) checking `active_30d` first and grouping
   missing `evt_YYYYMMDD_*` IDs by `YYYY-MM` month to eliminate O(K x M) N+1 scans.
2. Recent event counting (`count_recent_events`) across the latest N archive months.
3. Unified snapshot boilerplate/nav cleaning (`strip_snapshot_boilerplate`).
4. Deterministic evidence citation registry (`EvidenceCitationRegistry`) binding `E1, E2...`
   strictly to real `original_url` values (never LLM-generated or rewritten URLs).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any

from backend.config_utils import normalize_url

_EVENT_ID_MONTH_RE = re.compile(r"^evt_(\d{4})(\d{2})\d{2}_", re.IGNORECASE)

_SNAPSHOT_META_PREFIXES = (
    "# ",
    "- **Source**:",
    "- **URL**:",
    "- **Source URL**:",
    "- **Source Name**:",
    "- **Published At**:",
    "- **Captured At**:",
    "- **Fetched At**:",
    "- **Title**:",
    "- **Content Type**:",
)

_NAV_BOILERPLATE_RE = re.compile(
    r"^(?:\[[^\]]{1,80}\]\(/[^)]*\)|All our sites|Our international presence|Our innovation approach|"
    r"Our governance|On the planet|On society|On our ecosystems|Orange Foundation|Orange Share|"
    r"Investors|Shareholders|Cookie|Accept all|Privacy policy|Terms of use|Skip to content|"
    r"ORA\s+\d+[.,]\d+\s*€)",
    re.IGNORECASE,
)


def strip_snapshot_boilerplate(raw_text: str) -> str:
    """Remove snapshot metadata headers and webpage navigation chrome, returning clean body text."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").strip()
    if text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx > 4:
            text = text[end_idx + 5 :].strip()

    lines = text.splitlines()
    body_lines: list[str] = []
    skip_header = True
    for ln in lines:
        s = ln.strip()
        if not s:
            if not skip_header and body_lines and body_lines[-1] != "":
                body_lines.append("")
            continue
        if skip_header:
            if s == "---" or any(s.startswith(pfx) for pfx in _SNAPSHOT_META_PREFIXES):
                continue
            skip_header = False

        if s == "---" or any(s.startswith(pfx) for pfx in _SNAPSHOT_META_PREFIXES):
            continue
        if _NAV_BOILERPLATE_RE.search(s):
            continue
        rel_links = re.findall(r"\[[^\]]+\]\(/[^)]*\)", s)
        if rel_links and (len(rel_links) >= 2 or len("".join(rel_links)) >= len(s) * 0.45):
            continue
        cleaned_ln = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", ln)
        cleaned_ln = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned_ln)
        cleaned_ln = re.sub(r"^\s*#{1,6}\s+", "", cleaned_ln)
        cleaned_ln = re.sub(r"\*\*", "", cleaned_ln).strip()
        if cleaned_ln:
            body_lines.append(cleaned_ln)

    return "\n".join(body_lines).strip()


# Backward-compatible internal alias
_strip_snapshot_boilerplate = strip_snapshot_boilerplate


def infer_month_from_event_id(event_id: str) -> str | None:
    """Derive `YYYY-MM` archive partition from standard `evt_YYYYMMDD_*` event IDs."""
    m = _EVENT_ID_MONTH_RE.match(str(event_id or "").strip())
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    if 1990 <= year <= 2100 and 1 <= month <= 12:
        return f"{year:04d}-{month:02d}"
    return None


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    original_url: str
    source_name: str
    source_channel: str
    published_date: str
    title: str
    origin: str = "archive"
    event_id: str = ""
    snippet: str = ""

    def to_citation_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "title": self.title,
            "source_name": self.source_name,
            "source_channel": self.source_channel,
            "published_date": self.published_date,
            "original_url": self.original_url,
            "origin": self.origin,
            "event_id": self.event_id,
        }


class EvidenceCitationRegistry:
    """Deterministic `E1, E2...` registry guaranteeing 100% authentic `original_url` binding."""

    def __init__(self, *, prefix: str = "E") -> None:
        self._prefix = prefix
        self._records: dict[str, EvidenceRecord] = {}
        self._url_to_id: dict[str, str] = {}

    def register(
        self,
        *,
        original_url: str,
        source_name: str = "",
        source_channel: str = "",
        published_date: str = "",
        title: str = "",
        origin: str = "archive",
        event_id: str = "",
        snippet: str = "",
        explicit_id: str | None = None,
    ) -> EvidenceRecord:
        url = str(original_url or "").strip()
        norm = normalize_url(url) if url else ""
        if norm and norm in self._url_to_id:
            return self._records[self._url_to_id[norm]]

        eid = explicit_id or f"{self._prefix}{len(self._records) + 1}"
        while eid in self._records:
            eid = f"{self._prefix}{len(self._records) + 1}"

        rec = EvidenceRecord(
            evidence_id=eid,
            original_url=url,
            source_name=str(source_name or ""),
            source_channel=str(source_channel or ""),
            published_date=str(published_date or ""),
            title=str(title or ""),
            origin=str(origin or "archive"),
            event_id=str(event_id or ""),
            snippet=str(snippet or ""),
        )
        self._records[eid] = rec
        if norm:
            self._url_to_id[norm] = eid
        return rec

    def register_dict(self, item: dict[str, Any], *, explicit_id: str | None = None) -> EvidenceRecord:
        return self.register(
            original_url=str(item.get("original_url") or item.get("url") or ""),
            source_name=str(item.get("source_name") or ""),
            source_channel=str(item.get("source_channel") or ""),
            published_date=str(item.get("published_date") or item.get("published_at") or ""),
            title=str(item.get("title") or ""),
            origin=str(item.get("origin") or "archive"),
            event_id=str(item.get("event_id") or ""),
            snippet=str(item.get("snippet") or ""),
            explicit_id=explicit_id or (str(item.get("evidence_id") or "") or None),
        )

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        return self._records.get(str(evidence_id or "").strip().upper())

    def all_records(self) -> list[EvidenceRecord]:
        return list(self._records.values())

    def as_dict_map(self) -> dict[str, dict[str, Any]]:
        return {eid: rec.to_citation_dict() for eid, rec in self._records.items()}

    def resolve_citations(
        self,
        evidence_ids: list[str] | None,
        *,
        fallback_first_n: int = 0,
    ) -> list[dict[str, Any]]:
        """Bind LLM-returned `E1, E2...` IDs strictly to registered authentic `original_url` records."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_id in evidence_ids or []:
            eid = str(raw_id or "").strip().upper()
            if not eid or eid in seen:
                continue
            rec = self._records.get(eid)
            if rec is None or not rec.original_url:
                continue
            seen.add(eid)
            out.append(rec.to_citation_dict())
        if not out and fallback_first_n > 0:
            for rec in list(self._records.values())[:fallback_first_n]:
                if rec.original_url:
                    out.append(rec.to_citation_dict())
        return out


class EventContextLoader:
    """Shared batch event & cleaned-snapshot loader over ArchiveEngine."""

    def __init__(self, archive: Any) -> None:
        self.archive = archive

    def load_events_by_ids(
        self,
        event_ids: list[str],
        *,
        include_archived: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Batch-resolve event_ids with O(affected_months) storage reads instead of O(K x M)."""
        wanted: list[str] = []
        seen: set[str] = set()
        for raw in event_ids or []:
            eid = str(raw or "").strip()
            if eid and eid not in seen:
                seen.add(eid)
                wanted.append(eid)
        if not wanted:
            return {}

        found: dict[str, dict[str, Any]] = {}
        wanted_set = set(wanted)

        # Pass 1: active_30d hot window (1 read, zero monthly scans for active events)
        active_feed, _ = self.archive.load_active_feed(include_embeddings=False)
        for ev in active_feed.get("events", []) or []:
            eid = str(ev.get("event_id") or "")
            if eid in wanted_set and eid not in found:
                found[eid] = ev

        remaining = [eid for eid in wanted if eid not in found]
        if not remaining or not include_archived:
            return found

        # Pass 2: group missing IDs by inferred YYYY-MM month prefix (1 read per affected month)
        by_month: dict[str, set[str]] = defaultdict(set)
        unmapped: set[str] = set()
        for eid in remaining:
            ym = infer_month_from_event_id(eid)
            if ym:
                by_month[ym].add(eid)
            else:
                unmapped.add(eid)

        available_months = set(self.archive.list_archive_months())
        read_months: set[str] = set()

        for ym, target_ids in sorted(by_month.items(), reverse=True):
            if ym not in available_months:
                unmapped.update(target_ids)
                continue
            read_months.add(ym)
            for ev in self.archive.read_month_events(ym):
                eid = str(ev.get("event_id") or "")
                if eid in wanted_set and eid not in found:
                    found[eid] = ev
            # If an ID still wasn't found in its prefix month (e.g. merged/re-dated), fall back
            for tid in target_ids:
                if tid not in found:
                    unmapped.add(tid)

        # Pass 3: only if non-standard or re-dated IDs remain, scan unread months newest-first
        if unmapped:
            for ym in self.archive.list_archive_months():
                if not unmapped:
                    break
                if ym in read_months:
                    continue
                read_months.add(ym)
                for ev in self.archive.read_month_events(ym):
                    eid = str(ev.get("event_id") or "")
                    if eid in unmapped:
                        found[eid] = ev
                        unmapped.discard(eid)

        return found

    def load_events_ordered(self, event_ids: list[str]) -> list[dict[str, Any]]:
        resolved = self.load_events_by_ids(event_ids)
        return [resolved[eid] for eid in event_ids if eid in resolved]

    def count_recent_events(self, *, months: int = 3, only_multi_source: bool = False) -> int:
        """Count distinct events across the latest N archive months (used by BudgetManager & analytics)."""
        month_list = self.archive.list_archive_months()[: max(1, int(months))]
        seen: set[str] = set()
        for ym in month_list:
            for ev in self.archive.read_month_events(ym):
                eid = str(ev.get("event_id") or "")
                if not eid or eid in seen:
                    continue
                if only_multi_source and len(ev.get("sources") or []) < 2:
                    continue
                seen.add(eid)
        return len(seen)

    def load_source_documents(
        self,
        event: dict[str, Any],
        *,
        max_chars: int = 4000,
    ) -> tuple[list[dict[str, Any]], EvidenceCitationRegistry]:
        """Load cleaned snapshots for every source of an event and return (docs, citation_registry)."""
        sources = event.get("sources") or []
        if not sources:
            sources = [
                {
                    "source_id": "src_primary",
                    "source_name": event.get("source_name") or "Primary Source",
                    "source_channel": event.get("source_channel") or "MAINSTREAM_MEDIA",
                    "original_url": event.get("original_url") or "",
                    "published_date": event.get("published_date") or "",
                    "snapshot_path": event.get("snapshot_path") or "",
                    "evidence_quote": event.get("evidence_quote") or "",
                    "evidence_quote_zh": event.get("evidence_quote_zh") or "",
                    "title": event.get("title") or "",
                    "role": "PRIMARY",
                }
            ]

        def _read_clean(snap_path: str) -> str:
            if not snap_path:
                return ""
            raw = self.archive.read_snapshot_text(snap_path)
            if not raw:
                return ""
            return strip_snapshot_boilerplate(raw)

        docs: list[dict[str, Any]] = []
        registry = EvidenceCitationRegistry(prefix="E")
        seen_urls: set[str] = set()

        for idx, src in enumerate(sources):
            if not isinstance(src, dict):
                continue
            url = str(src.get("original_url") or "").strip()
            norm_u = normalize_url(url) if url else ""
            if norm_u and norm_u in seen_urls:
                continue
            if norm_u:
                seen_urls.add(norm_u)

            snap_path = str(src.get("snapshot_path") or "")
            raw_text = _read_clean(snap_path)
            if not raw_text and idx == 0 and event.get("snapshot_path"):
                raw_text = _read_clean(str(event.get("snapshot_path") or ""))

            fallback_parts = [
                str(src.get("title") or ""),
                str(src.get("evidence_quote_zh") or src.get("evidence_quote") or ""),
            ]
            if not raw_text:
                raw_text = "\n".join(p for p in fallback_parts if p).strip()
            if not raw_text:
                raw_text = str(event.get("summary") or event.get("title") or "")

            rec = registry.register(
                original_url=url or str(event.get("original_url") or ""),
                source_name=str(src.get("source_name") or event.get("source_name") or f"Source {idx + 1}"),
                source_channel=str(src.get("source_channel") or event.get("source_channel") or ""),
                published_date=str(src.get("published_date") or event.get("published_date") or ""),
                title=str(src.get("title") or event.get("title") or ""),
                origin="archive",
                event_id=str(event.get("event_id") or ""),
                snippet=raw_text[:280],
            )
            docs.append(
                {
                    "evidence_id": rec.evidence_id,
                    "source_id": str(src.get("source_id") or f"src_{idx + 1}"),
                    "source_name": rec.source_name,
                    "source_channel": rec.source_channel,
                    "original_url": rec.original_url,
                    "published_date": rec.published_date,
                    "title": rec.title,
                    "role": str(src.get("role") or ("PRIMARY" if idx == 0 else "CORROBORATING")),
                    "evidence_quote": str(src.get("evidence_quote") or ""),
                    "evidence_quote_zh": str(src.get("evidence_quote_zh") or ""),
                    "snapshot_path": snap_path,
                    "text": raw_text[:max_chars],
                    "text_length": len(raw_text),
                }
            )
        return docs, registry
