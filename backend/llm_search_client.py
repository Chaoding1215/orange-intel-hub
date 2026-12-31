"""Thin compatibility facade for LLMSearchClient and SearchResult (modularized under backend/llm/)."""

from __future__ import annotations

import threading

import httpx

from backend.config_utils import Settings, load_settings, utc_now
from backend.llm.gemini_ops import GeminiOpsMixin
from backend.llm.models import (  # noqa: F401
    BRAVE_COUNTRY_MAP,
    BRAVE_LANG_MAP,
    SERPAPI_LOCALE_MAP,
    TAVILY_EXCLUDE_DOMAINS,
    SearchResult,
    _domain_to_source_name,
    _l2_normalize,
    _strip_json_fences,
)
from backend.llm.search_providers import SearchProvidersMixin
from backend.llm.search_router import SearchRouterMixin


class LLMSearchClient(SearchRouterMixin, SearchProvidersMixin, GeminiOpsMixin):
    """Unified wrapper over google-genai, Tavily+Brave+SerpApi ensemble / Gemini Grounding search, and embeddings."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or load_settings()
        self._genai_local = threading.local()
        self._resolved_gemini_embed_model: str | None = None
        self._exhausted_models: set[str] = set()
        self._brave_lock = threading.Lock()
        self._brave_last_call_ts = 0.0
        self._serpapi_lock = threading.Lock()
        self._serpapi_exhausted = False
        self._serpapi_month = utc_now().strftime("%Y-%m")
        self._serpapi_used_count = 0
        self._http = httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )

    def close(self) -> None:
        self._http.close()


__all__ = [
    "BRAVE_COUNTRY_MAP",
    "BRAVE_LANG_MAP",
    "LLMSearchClient",
    "SERPAPI_LOCALE_MAP",
    "SearchResult",
    "TAVILY_EXCLUDE_DOMAINS",
    "_domain_to_source_name",
    "_l2_normalize",
    "_strip_json_fences",
]
