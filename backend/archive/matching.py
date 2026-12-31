"""Pure matching, date-span, content-overlap, and vector-similarity helpers for ArchiveEngine."""

from __future__ import annotations

import logging
import re
from datetime import date
from difflib import SequenceMatcher
from typing import Any

import numpy as np

from backend.config_utils import parse_iso_date, today_utc

logger = logging.getLogger(__name__)

_GENERIC_ENTITY_NAMES = {"orange", "orange group", "orange sa"}


def _extract_valid_date_str(value: Any) -> str | None:
    """Parse an explicit YYYY-MM-DD date string without silently falling back to today."""
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()[:10]
    raw = str(value).strip()
    if not raw:
        return None
    m = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", raw)
    if not m:
        return None
    try:
        parsed = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return parsed.isoformat()
    except ValueError:
        return None


def compute_event_source_date_span(
    event: dict[str, Any],
    *,
    merge_date: date | str | None = None,
) -> tuple[str, str]:
    """Compute (earliest_source_date, latest_source_date) across an event and its merged sources.

    If a source was merged during a daily refresh (via `merged_on_date` or `last_daily_source_merge_date`
    or `merge_date`), `latest_source_date` reflects at least that merge day so UI always highlights today's merge.
    """
    base_pub = (
        _extract_valid_date_str(event.get("published_date") or event.get("published_at"))
        or today_utc().isoformat()
    )
    dates: list[str] = [base_pub]
    for src in event.get("sources") or []:
        if not isinstance(src, dict):
            continue
        if str(src.get("role") or "").upper() == "CROSS_REFERENCE":
            continue
        sd = _extract_valid_date_str(src.get("published_date") or src.get("published_at"))
        if sd:
            dates.append(sd)
        md = _extract_valid_date_str(src.get("merged_on_date"))
        if md:
            dates.append(md)

    earliest = min(dates) if dates else base_pub
    latest = max(dates) if dates else base_pub

    for extra_latest in (
        _extract_valid_date_str(event.get("last_daily_source_merge_date")),
        _extract_valid_date_str(merge_date),
    ):
        if extra_latest and extra_latest > latest:
            latest = extra_latest

    if earliest > latest:
        earliest = latest
    return earliest, latest


def _tokenize_for_overlap(text: str) -> set[str]:
    """Extract normalized alphanumeric words and CJK bigrams for fast content duplication detection."""
    cleaned = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not cleaned:
        return set()
    latin_tokens = {
        w
        for w in re.findall(r"[a-z0-9]{3,}", cleaned)
        if w not in {"orange", "the", "and", "for", "with", "that", "this", "from"}
    }
    cjk_chars = "".join(re.findall(r"[\u4e00-\u9fff]", cleaned))
    cjk_bigrams = {cjk_chars[i : i + 2] for i in range(max(0, len(cjk_chars) - 1))}
    return latin_tokens | cjk_bigrams


def compute_content_overlap_score(incoming: dict[str, Any], existing: dict[str, Any]) -> float:
    """Measure content duplication between an incoming source/event and an existing card (0.0 - 1.0)."""
    inc_title = f"{incoming.get('title') or ''} {incoming.get('title_original') or ''}".strip()
    inc_body = f"{inc_title} {incoming.get('summary') or ''} {incoming.get('evidence_quote') or ''}".strip()
    inc_tokens = _tokenize_for_overlap(inc_body)

    ex_title = f"{existing.get('title') or ''} {existing.get('title_original') or ''}".strip()
    ex_body = f"{ex_title} {existing.get('summary') or ''} {existing.get('evidence_quote') or ''}".strip()

    best_score = 0.0
    if inc_title and ex_title:
        title_ratio = SequenceMatcher(None, inc_title.lower()[:240], ex_title.lower()[:240]).ratio()
        best_score = max(best_score, title_ratio)

    candidate_texts = [ex_body]
    for src in existing.get("sources") or []:
        if not isinstance(src, dict):
            continue
        q = str(src.get("evidence_quote") or "").strip()
        if q:
            candidate_texts.append(f"{ex_title} {q}")

    for cand_text in candidate_texts:
        cand_tokens = _tokenize_for_overlap(cand_text)
        if inc_tokens and cand_tokens:
            inter = len(inc_tokens & cand_tokens)
            union = len(inc_tokens | cand_tokens)
            if union > 0:
                best_score = max(best_score, inter / union)
            min_sz = min(len(inc_tokens), len(cand_tokens))
            if min_sz >= 6:
                # Containment ratio catches verbatim syndication inside shorter/longer articles
                containment = inter / min_sz
                best_score = max(best_score, containment * 0.92)
    return round(min(1.0, max(0.0, best_score)), 4)


def _extract_non_generic_entities(ev: dict[str, Any]) -> set[str]:
    """Extract normalized non-generic named entities for soft-band same-event verification."""
    ents = ev.get("entities") or {}
    out: set[str] = set()
    for key in ("executives", "vendors_partners", "regulators", "competitors"):
        for val in ents.get(key) or []:
            cleaned = re.sub(r"\s+", " ", str(val or "").strip()).lower()
            if cleaned and len(cleaned) >= 2 and cleaned not in _GENERIC_ENTITY_NAMES:
                out.add(cleaned)
    return out


def is_same_event_match(
    sim: float,
    ev_a: dict[str, Any],
    ev_b: dict[str, Any],
    *,
    hard_threshold: float = 0.84,
    soft_threshold: float | None = None,
    max_day_gap: int = 10,
    hard_max_day_gap: int = 21,
) -> bool:
    """Two-tier same-event matcher: hard cosine threshold (<=21d gap) OR soft threshold with compatible BU, <=10d gap, and shared entity."""
    try:
        da = parse_iso_date(ev_a.get("published_date") or ev_a.get("published_at"))
        db = parse_iso_date(ev_b.get("published_date") or ev_b.get("published_at"))
        day_gap = abs((da - db).days)
    except Exception:
        day_gap = 0

    if sim >= hard_threshold:
        return day_gap <= hard_max_day_gap
    eff_soft = soft_threshold if soft_threshold is not None else max(0.78, round(hard_threshold - 0.025, 4))
    if sim < eff_soft or day_gap > max_day_gap:
        return False
    bu_a = str(ev_a.get("primary_bu") or "GROUP").upper()
    bu_b = str(ev_b.get("primary_bu") or "GROUP").upper()
    rel_a = {str(x).upper() for x in (ev_a.get("related_bus") or [])}
    rel_b = {str(x).upper() for x in (ev_b.get("related_bus") or [])}
    if not (bu_a == bu_b or bu_a in rel_b or bu_b in rel_a):
        return False
    return bool(_extract_non_generic_entities(ev_a) & _extract_non_generic_entities(ev_b))


def _clean_snapshot_markdown(raw_text: str) -> str:
    """Clean raw webpage / document text into readable Markdown."""
    if not raw_text:
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _l2_normalize_vec(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    return (arr / norm).astype(np.float32) if norm > 1e-12 else arr


def _cosine_similarities(query_vec: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    if matrix.size == 0 or matrix.shape[0] == 0:
        return np.zeros((0,), dtype=np.float32)
    q = _l2_normalize_vec(query_vec)
    if matrix.shape[1] != q.shape[0]:
        logger.warning(
            "Embedding dimension mismatch (%d vs %d); skipping similarity comparison",
            matrix.shape[1],
            q.shape[0],
        )
        return np.zeros((matrix.shape[0],), dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    normed = matrix / norms
    return (normed @ q).astype(np.float32)


def _recent_year_months(ref_date: date, num_months: int = 2) -> list[str]:
    """Return list of YYYY-MM strings for the most recent `num_months` calendar months."""
    months: list[str] = []
    y, m = ref_date.year, ref_date.month
    for _ in range(max(1, num_months)):
        months.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return months
