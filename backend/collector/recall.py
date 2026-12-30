"""Cross-cutting RecallPipeline: SSRF-safe web/RSS/PDF fetching, date parsing & channel classification.

Guarantees:
1. All outbound HTTP fetches (HTML, PDF, RSS) pass through `backend.core.security.safe_http_fetch`
   (SSRF IP/DNS guard + redirect verification + 15MB streaming cap).
2. `infer_source_channel()` delegates 100% to `TaxonomyRegistry` (zero hardcoded domain sets).
3. Web search dispatch strictly honors the 0-result rule: when primary search engines execute
   cleanly and return `[]`, never fall back to Gemini Grounding.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
import logging
import re
import sys
from typing import Any
from urllib.parse import urlparse

import feedparser
import trafilatura

from backend.archive_engine import _extract_valid_date_str
from backend.config_utils import Settings, load_settings, load_taxonomy, today_utc
from backend.core.security import (
    DEFAULT_MAX_FETCH_BYTES,
    OutboundURLBlockedError,
    PayloadTooLargeError,
    safe_http_fetch,
)
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.llm_search_client import SearchResult
from backend.pdf_extractor import extract_pdf_bytes, is_pdf_response, is_pdf_url

logger = logging.getLogger(__name__)

_DEFAULT_REGISTRY_CACHE: tuple[str, float, TaxonomyRegistry] | None = None

_MONTH_NAME_MAP = {
    "jan": 1, "january": 1, "janvier": 1, "enero": 1, "styczeń": 1, "stycznia": 1,
    "feb": 2, "february": 2, "février": 2, "fevrier": 2, "febrero": 2,
    "mar": 3, "march": 3, "mars": 3, "marzo": 3,
    "apr": 4, "april": 4, "avril": 4, "abril": 4,
    "may": 5, "mai": 5, "mayo": 5,
    "jun": 6, "june": 6, "juin": 6, "junio": 6,
    "jul": 7, "july": 7, "juillet": 7, "julio": 7,
    "aug": 8, "august": 8, "août": 8, "aout": 8, "agosto": 8,
    "sep": 9, "sept": 9, "september": 9, "septembre": 9, "septiembre": 9,
    "oct": 10, "october": 10, "octobre": 10, "octubre": 10,
    "nov": 11, "november": 11, "novembre": 11, "noviembre": 11,
    "dec": 12, "december": 12, "décembre": 12, "decembre": 12, "diciembre": 12,
}

_DOMAIN_LIKE_TITLE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$", flags=re.IGNORECASE)

ORANGE_IDENTITY_REGEX = re.compile(
    r"(?:(?<![a-z])orange|masorange|\bsonatel\b|\bsosh\b|\btotem\b|\bmax\s+it\b|"
    r"\bbleu\s+cloud\b|\bcloud\s+souverain\s+bleu\b|\bmauritius\s+telecom\b|"
    r"\bheydemann\b|\bmousnier[- ]lompr[eé]\b|\bh[eé]nique\b|\bspenger\b|\byasser\s+shaker\b|"
    r"أورنج|橙色集团|奥兰治|玛斯奥兰治|毛里求斯电信|索纳特尔)",
    flags=re.IGNORECASE,
)


def _get_default_registry(settings: Settings | None = None) -> TaxonomyRegistry:
    global _DEFAULT_REGISTRY_CACHE
    cfg = settings or load_settings()
    tax_path = cfg.config_dir / "orange_taxonomy.json"
    mtime = tax_path.stat().st_mtime if tax_path.exists() else 0.0
    key = str(tax_path.resolve())
    if _DEFAULT_REGISTRY_CACHE is not None:
        c_key, c_mtime, c_reg = _DEFAULT_REGISTRY_CACHE
        if c_key == key and c_mtime == mtime:
            return c_reg
    reg = TaxonomyRegistry(load_taxonomy(cfg))
    _DEFAULT_REGISTRY_CACHE = (key, mtime, reg)
    return reg


def infer_source_channel(
    url: str,
    source_name: str = "",
    *,
    registry: TaxonomyRegistry | None = None,
) -> str:
    """Classify source channel purely from `orange_taxonomy.json` SSOT rules."""
    reg = registry if registry is not None else _get_default_registry()
    return reg.infer_source_channel(url, source_name)


def _normalize_plausible_date(raw: str | None) -> str | None:
    """Validate and normalize a date string to YYYY-MM-DD within plausible news range [2015-01-01, today+1d]."""
    if not raw:
        return None
    d_str = _extract_valid_date_str(raw)
    if not d_str:
        s = str(raw).strip()
        m_mdy = re.search(
            r"\b([A-Za-zÀ-ÿ]{3,12})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
            s,
            flags=re.IGNORECASE,
        )
        if m_mdy:
            mo = _MONTH_NAME_MAP.get(m_mdy.group(1).lower())
            if mo:
                try:
                    d_str = date(int(m_mdy.group(3)), mo, int(m_mdy.group(2))).isoformat()
                except ValueError:
                    d_str = None
        if not d_str:
            m_dmy = re.search(
                r"\b(\d{1,2})(?:er|st|nd|rd|th)?\s+([A-Za-zÀ-ÿ]{3,12})\.?,?\s+(20\d{2})\b",
                s,
                flags=re.IGNORECASE,
            )
            if m_dmy:
                mo = _MONTH_NAME_MAP.get(m_dmy.group(2).lower())
                if mo:
                    try:
                        d_str = date(int(m_dmy.group(3)), mo, int(m_dmy.group(1))).isoformat()
                    except ValueError:
                        d_str = None
    if not d_str:
        return None
    try:
        parsed = date.fromisoformat(d_str)
        max_allowed = today_utc() + timedelta(days=1)
        if date(2015, 1, 1) <= parsed <= max_allowed:
            return parsed.isoformat()
    except ValueError:
        return None
    return None


def extract_url_published_date(url: str) -> str | None:
    """Extract YYYY-MM-DD publication date embedded in a URL path."""
    if not url:
        return None
    path = urlparse(url).path or ""
    m = re.search(r"/(20\d{2})[-/](0[1-9]|1[0-2])[-/](0[1-9]|[12]\d|3[01])(?:/|-|_|\.| |$)", path)
    if m:
        return _normalize_plausible_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
    return None


def _extract_header_date_from_text(text: str) -> str | None:
    """Scan leading header lines of extracted cloud markdown for an explicit publication date."""
    if not text:
        return None
    head = text[:650]
    for ln in head.splitlines()[:12]:
        clean = ln.strip()
        if not clean or len(clean) > 120:
            continue
        if re.match(
            r"^(?:published(?:\s+on)?|posted(?:\s+on)?|date|publi[ée]\s+le|publicado(?:\s+el)?)?\s*[:\-|]?\s*"
            r"(?:[A-Za-zÀ-ÿ]{3,12}\.?\s+\d{1,2},?\s+20\d{2}|\d{1,2}\s+[A-Za-zÀ-ÿ]{3,12}\.?\s+20\d{2}|20\d{2}-\d{2}-\d{2})"
            r"(?:\s*[|·\-–•].{0,45})?$",
            clean,
            flags=re.IGNORECASE,
        ):
            d = _normalize_plausible_date(clean)
            if d:
                return d
    return None


def extract_html_publication_metadata(html: str, url: str = "") -> dict[str, str | None]:
    """Extract canonical publication date (YYYY-MM-DD) and page title from HTML metadata & trafilatura."""
    pub_date: str | None = None
    page_title: str | None = None
    if not html:
        return {"published_date": extract_url_published_date(url), "page_title": None}

    head_slice = html[:120000]

    m_ld = re.search(r'"datePublished"\s*:\s*"([^"]{8,45})"', head_slice, flags=re.IGNORECASE)
    if m_ld:
        pub_date = _normalize_plausible_date(m_ld.group(1))

    if not pub_date:
        meta_patterns = [
            r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|og:article:published_time|'
            r'pubdate|publishdate|publish-date|datePublished|DC\.date\.issued|sailthru\.date|parsely-pub-date|'
            r'cXenseParse:recs:publishtime)["\'][^>]+content=["\']([^"\']{8,45})["\']',
            r'<meta[^>]+content=["\']([^"\']{8,45})["\'][^>]+(?:property|name|itemprop)=["\']'
            r'(?:article:published_time|og:article:published_time|pubdate|publishdate|publish-date|'
            r'datePublished|DC\.date\.issued|sailthru\.date|parsely-pub-date|cXenseParse:recs:publishtime)["\']',
        ]
        for pat in meta_patterns:
            m_meta = re.search(pat, head_slice, flags=re.IGNORECASE)
            if m_meta:
                pub_date = _normalize_plausible_date(m_meta.group(1))
                if pub_date:
                    break

    try:
        meta = trafilatura.extract_metadata(html, default_url=url or None)
        if meta is not None:
            if not pub_date and getattr(meta, "date", None):
                pub_date = _normalize_plausible_date(str(meta.date))
            raw_t = getattr(meta, "title", None)
            if raw_t and str(raw_t).strip() and not _DOMAIN_LIKE_TITLE_RE.match(str(raw_t).strip()):
                page_title = str(raw_t).strip()[:240]
    except Exception as exc:
        logger.debug("trafilatura.extract_metadata failed for %s: %s", url, exc)

    if not pub_date:
        m_time = re.search(r'<time[^>]+datetime=["\']([^"\']{8,45})["\']', head_slice, flags=re.IGNORECASE)
        if m_time:
            pub_date = _normalize_plausible_date(m_time.group(1))

    if not pub_date and url:
        pub_date = extract_url_published_date(url)

    return {"published_date": pub_date, "page_title": page_title}


def fetch_article_document(
    url: str,
    fallback_text: str = "",
    *,
    raw_content_hint: str = "",
    timeout: float = 15.0,
    skip_domains: set[str] | None = None,
) -> dict[str, Any]:
    """Fetch HTML or PDF document text + publication date metadata via SSRF-safe streaming fetch."""
    cloud_text = (raw_content_hint or "").strip()
    url_date = extract_url_published_date(url)
    header_date = _extract_header_date_from_text(cloud_text) or _extract_header_date_from_text(fallback_text)
    inferred_date = url_date or header_date

    if not url or not url.startswith(("http://", "https://")):
        return {
            "text": cloud_text or fallback_text.strip(),
            "content_type": "html",
            "page_count": 0,
            "published_date": inferred_date,
            "page_title": None,
        }

    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    eff_skip = skip_domains if skip_domains is not None else _get_default_registry().skip_local_fetch_domains()
    url_looks_pdf = is_pdf_url(url)
    if not url_looks_pdf:
        if len(cloud_text) >= 450:
            return {
                "text": cloud_text,
                "content_type": "html",
                "page_count": 0,
                "published_date": inferred_date,
                "page_title": None,
            }
        if any(host == d or host.endswith("." + d) for d in eff_skip):
            return {
                "text": cloud_text or fallback_text.strip(),
                "content_type": "html",
                "page_count": 0,
                "published_date": inferred_date,
                "page_title": None,
            }

    html_meta: dict[str, str | None] = {"published_date": inferred_date, "page_title": None}
    try:
        resp = safe_http_fetch(
            url,
            method="GET",
            timeout=timeout,
            connect_timeout=8.0,
            max_bytes=DEFAULT_MAX_FETCH_BYTES,
            truncate_on_limit=False,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )
        if resp.status_code == 200 and resp.content:
            ct = resp.headers.get("content-type", "")
            if is_pdf_response(url, ct, resp.content):
                pdf_info = extract_pdf_bytes(resp.content, max_bytes=DEFAULT_MAX_FETCH_BYTES)
                if pdf_info["text"]:
                    return {
                        "text": pdf_info["text"],
                        "content_type": "pdf",
                        "page_count": pdf_info["page_count"],
                        "published_date": _normalize_plausible_date(pdf_info.get("published_date")) or inferred_date,
                        "page_title": (pdf_info.get("title") or "").strip() or None,
                    }
            elif resp.text:
                html_meta = extract_html_publication_metadata(resp.text, url=resp.url or url)
                extracted = trafilatura.extract(
                    resp.text,
                    url=url,
                    output_format="markdown",
                    include_comments=False,
                    include_tables=True,
                )
                if extracted and len(extracted.strip()) >= max(80, len(cloud_text)):
                    return {
                        "text": extracted.strip(),
                        "content_type": "html",
                        "page_count": 0,
                        "published_date": html_meta.get("published_date") or inferred_date,
                        "page_title": html_meta.get("page_title"),
                    }
    except (OutboundURLBlockedError, PayloadTooLargeError) as exc:
        logger.warning("Blocked or oversized outbound fetch for %s: %s", url, exc)
    except Exception as exc:
        logger.debug("fetch_article_document failed for %s: %s", url, exc)

    return {
        "text": cloud_text or fallback_text.strip(),
        "content_type": "pdf" if url_looks_pdf else "html",
        "page_count": 0,
        "published_date": html_meta.get("published_date") or inferred_date,
        "page_title": html_meta.get("page_title"),
    }


def fetch_article_text(
    url: str,
    fallback_text: str = "",
    *,
    raw_content_hint: str = "",
    timeout: float = 12.0,
) -> str:
    """Backward-compatible wrapper returning extracted text for HTML or PDF URLs."""
    return fetch_article_document(
        url,
        fallback_text=fallback_text,
        raw_content_hint=raw_content_hint,
        timeout=timeout,
    )["text"]


def _has_orange_identity_signal(text: str) -> bool:
    """Return True if text explicitly references Orange Group, its subsidiaries, or executives."""
    return bool(ORANGE_IDENTITY_REGEX.search(text or ""))


def _is_orange_keyword_hit(text: str, bu_keywords: list[str], executives: list[str]) -> bool:
    lowered = text.lower()
    if _has_orange_identity_signal(text):
        return True
    for kw in bu_keywords + executives:
        if kw and kw.lower() in lowered:
            return True
    return False


def resolve_fetch_document_callable() -> Any:
    """Resolve `fetch_article_document` honoring monkeypatches applied on `backend.collector`."""
    pkg = sys.modules.get("backend.collector")
    if pkg is not None:
        fn = getattr(pkg, "fetch_article_document", None)
        if callable(fn) and fn is not fetch_article_document:
            return fn
    return fetch_article_document


class RecallPipeline:
    """Shared lock-free public-web recall pipeline (search + RSS + streaming HTML/PDF fetch)."""

    def __init__(self, llm_client: Any, registry: TaxonomyRegistry) -> None:
        self.llm = llm_client
        self.registry = registry

    def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        """Call llm.web_search while staying compatible with test stubs that omit newer kwargs."""
        try:
            return self.llm.web_search(query, **kwargs)
        except TypeError:
            optional_keys = ("allow_gemini_grounding", "search_depth")
            trimmed = dict(kwargs)
            for opt_k in optional_keys:
                if opt_k in trimmed:
                    trimmed.pop(opt_k, None)
                    try:
                        return self.llm.web_search(query, **trimmed)
                    except TypeError:
                        continue
            raise

    def fetch_document(
        self,
        url: str,
        *,
        fallback_text: str = "",
        raw_content_hint: str = "",
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        fn = resolve_fetch_document_callable()
        if fn is fetch_article_document:
            return fetch_article_document(
                url,
                fallback_text=fallback_text,
                raw_content_hint=raw_content_hint,
                timeout=timeout,
                skip_domains=self.registry.skip_local_fetch_domains(),
            )
        try:
            return fn(
                url,
                fallback_text=fallback_text,
                raw_content_hint=raw_content_hint,
                timeout=timeout,
            )
        except TypeError:
            return fn(
                url,
                fallback_text=fallback_text,
                raw_content_hint=raw_content_hint,
            )

    def fetch_rss_candidates(
        self,
        bu_code: str,
        bu_cfg: dict[str, Any],
        cutoff_dt: datetime,
        *,
        max_per_feed: int = 5,
    ) -> list[SearchResult]:
        candidates: list[SearchResult] = []
        keywords = bu_cfg.get("keywords") or []
        executives = bu_cfg.get("executives") or []

        for feed_url in bu_cfg.get("rss_seeds") or []:
            is_gnews = "news.google.com/rss" in feed_url
            try:
                resp = safe_http_fetch(
                    feed_url,
                    method="GET",
                    timeout=15.0,
                    connect_timeout=8.0,
                    max_bytes=DEFAULT_MAX_FETCH_BYTES,
                    truncate_on_limit=False,
                    headers={"User-Agent": "OrangeIntelHub/1.0 (+local-collector)"},
                )
                if resp.status_code != 200:
                    logger.warning("RSS %s returned status %d", feed_url, resp.status_code)
                    continue
                parsed = feedparser.parse(resp.content)
                feed_title = (parsed.feed.get("title") or urlparse(feed_url).netloc).strip()
                taken = 0
                for entry in parsed.entries[:20]:
                    link = (entry.get("link") or "").strip()
                    title = (entry.get("title") or "").strip()
                    summary_html = (entry.get("summary") or entry.get("description") or "").strip()
                    summary_clean = re.sub(r"<[^>]+>", " ", summary_html)
                    summary_clean = re.sub(r"\s+", " ", summary_clean).strip()

                    if not link or not title:
                        continue

                    source_name = feed_title
                    if is_gnews:
                        src_obj = entry.get("source")
                        if isinstance(src_obj, dict) and src_obj.get("title"):
                            source_name = str(src_obj["title"]).strip()
                        elif " - " in title:
                            parts = title.rsplit(" - ", 1)
                            title, source_name = parts[0].strip(), parts[1].strip()

                    pub_iso: str | None = None
                    tm = entry.get("published_parsed") or entry.get("updated_parsed")
                    if tm:
                        pub_dt = datetime.fromtimestamp(calendar.timegm(tm), tz=timezone.utc)
                        if pub_dt < cutoff_dt:
                            continue
                        pub_iso = pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

                    if not _is_orange_keyword_hit(f"{title} {summary_clean}", keywords, executives):
                        continue

                    candidates.append(
                        SearchResult(
                            title=title,
                            url=link,
                            snippet=summary_clean[:1000],
                            source_name=source_name,
                            published_at=pub_iso,
                            provider="google_news_rss" if is_gnews else "rss",
                        )
                    )
                    taken += 1
                    if taken >= max_per_feed:
                        break
            except (OutboundURLBlockedError, PayloadTooLargeError) as exc:
                logger.warning("Blocked or oversized RSS feed %s for BU %s: %s", feed_url, bu_code, exc)
            except Exception as exc:
                logger.warning("Failed fetching RSS %s for BU %s: %s", feed_url, bu_code, exc)
        return candidates
