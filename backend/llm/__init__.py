"""Modular LLM generation, multi-engine web search, and embedding subpackage."""

from backend.llm.models import (
    BRAVE_COUNTRY_MAP,
    BRAVE_LANG_MAP,
    SERPAPI_LOCALE_MAP,
    TAVILY_EXCLUDE_DOMAINS,
    SearchResult,
    _domain_to_source_name,
    _l2_normalize,
    _strip_json_fences,
)

__all__ = [
    "BRAVE_COUNTRY_MAP",
    "BRAVE_LANG_MAP",
    "SERPAPI_LOCALE_MAP",
    "TAVILY_EXCLUDE_DOMAINS",
    "SearchResult",
    "_domain_to_source_name",
    "_l2_normalize",
    "_strip_json_fences",
]
