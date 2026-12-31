"""Multi-engine search orchestration, safe wrappers, and ensemble result deduplication."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from backend.config_utils import Settings, normalize_url
from backend.llm.models import SearchResult

logger = logging.getLogger(__name__)


class SearchRouterMixin:
    settings: Settings
    _genai_local: threading.local

    if TYPE_CHECKING:
        def can_use_serpapi(self) -> bool: ...
        def _search_tavily(self, query: str, **kwargs: Any) -> list[SearchResult]: ...
        def _search_brave(self, query: str, **kwargs: Any) -> list[SearchResult]: ...
        def _search_serpapi(self, query: str, **kwargs: Any) -> list[SearchResult]: ...
        def _search_gemini_grounding(self, query: str, **kwargs: Any) -> list[SearchResult]: ...

    def web_search(
        self,
        query: str,
        *,
        max_results: int = 6,
        days: int | None = 7,
        language: str | None = None,
        ensemble: bool = True,
        include_raw_content: bool = True,
        include_domains: list[str] | None = None,
        use_serpapi: bool = False,
        search_depth: str = "advanced",
        allow_gemini_grounding: bool | None = None,
    ) -> list[SearchResult]:
        """Execute live web search returning strictly verified source URLs (never LLM-fabricated)."""
        has_tavily = bool(self.settings.tavily_api_key)
        has_brave = bool(self.settings.brave_search_api_key)
        run_serpapi = bool(use_serpapi and self.can_use_serpapi())
        cleaned_domains = [str(d).strip().lower() for d in (include_domains or []) if str(d).strip()]
        eff_depth = "basic" if str(search_depth or "").strip().lower() == "basic" else "advanced"
        eff_allow_grounding = (
            bool(allow_gemini_grounding)
            if allow_gemini_grounding is not None
            else bool(getattr(self.settings, "interactive_allow_gemini_grounding", True))
        )

        if cleaned_domains and has_tavily:
            return self._safe_tavily(
                query,
                max_results=max_results,
                days=days,
                include_raw_content=include_raw_content,
                include_domains=cleaned_domains,
                search_depth=eff_depth,
            )

        def _invoke_primary(fn: Any, *args: Any, **kwargs: Any) -> tuple[list[SearchResult], bool]:
            self._genai_local.last_search_failed = False
            res = fn(*args, **kwargs)
            ok = not bool(getattr(self._genai_local, "last_search_failed", False))
            return (res or []), ok

        active_engines = int(has_tavily) + int(has_brave) + int(run_serpapi)
        if active_engines >= 2 and (ensemble or run_serpapi):
            per_engine = max(3, max_results)
            engine_lists: list[list[SearchResult]] = []
            any_succeeded = False
            with ThreadPoolExecutor(max_workers=active_engines) as pool:
                futs: list[tuple[str, Any]] = []
                if run_serpapi:
                    futs.append(
                        (
                            "serpapi",
                            pool.submit(
                                _invoke_primary,
                                self._safe_serpapi,
                                query,
                                max_results=per_engine,
                                days=days,
                                language=language,
                            ),
                        )
                    )
                if has_tavily:
                    futs.append(
                        (
                            "tavily",
                            pool.submit(
                                _invoke_primary,
                                self._safe_tavily,
                                query,
                                max_results=per_engine,
                                days=days,
                                include_raw_content=include_raw_content,
                                search_depth=eff_depth,
                            ),
                        )
                    )
                if has_brave:
                    futs.append(
                        (
                            "brave",
                            pool.submit(
                                _invoke_primary,
                                self._safe_brave,
                                query,
                                max_results=per_engine,
                                days=days,
                                language=language,
                            ),
                        )
                    )
                for _name, fut in futs:
                    res_list, ok = fut.result()
                    if ok:
                        any_succeeded = True
                    engine_lists.append(res_list)

            merged = self._merge_ensemble_results(*engine_lists, max_results=max_results)
            if merged:
                return merged
            if any_succeeded:
                return []
            if not eff_allow_grounding:
                logger.info("Gemini Grounding disabled by config; skipping fallback for '%s'.", query)
                return []
            return self._search_gemini_grounding(query, max_results=max_results, days=days, language=language)

        any_succeeded = False
        if run_serpapi:
            results, ok = _invoke_primary(
                self._safe_serpapi,
                query,
                max_results=max_results,
                days=days,
                language=language,
            )
            if ok:
                any_succeeded = True
            if results:
                return results

        if has_tavily:
            results, ok = _invoke_primary(
                self._safe_tavily,
                query,
                max_results=max_results,
                days=days,
                include_raw_content=include_raw_content,
                include_domains=cleaned_domains or None,
                search_depth=eff_depth,
            )
            if ok:
                any_succeeded = True
            if results:
                return results

        if has_brave:
            results, ok = _invoke_primary(
                self._safe_brave,
                query,
                max_results=max_results,
                days=days,
                language=language,
            )
            if ok:
                any_succeeded = True
            if results:
                return results

        if any_succeeded:
            return []
        if not eff_allow_grounding:
            logger.info("Gemini Grounding disabled by config; skipping fallback for '%s'.", query)
            return []
        return self._search_gemini_grounding(query, max_results=max_results, days=days, language=language)

    def _safe_tavily(
        self,
        query: str,
        *,
        max_results: int,
        days: int | None,
        include_raw_content: bool,
        include_domains: list[str] | None = None,
        search_depth: str = "advanced",
    ) -> list[SearchResult]:
        try:
            return self._search_tavily(
                query,
                max_results=max_results,
                days=days,
                include_raw_content=include_raw_content,
                include_domains=include_domains,
                search_depth=search_depth,
            )
        except Exception as exc:
            self._genai_local.last_search_failed = True
            logger.warning("Tavily search failed for '%s': %s", query, exc)
            return []

    def _safe_brave(
        self,
        query: str,
        *,
        max_results: int,
        days: int | None,
        language: str | None,
    ) -> list[SearchResult]:
        try:
            return self._search_brave(query, max_results=max_results, days=days, language=language)
        except Exception as exc:
            self._genai_local.last_search_failed = True
            logger.warning("Brave search failed for '%s': %s", query, exc)
            return []

    def _safe_serpapi(
        self,
        query: str,
        *,
        max_results: int,
        days: int | None,
        language: str | None,
    ) -> list[SearchResult]:
        if not self.can_use_serpapi():
            self._genai_local.last_search_failed = True
            return []
        try:
            return self._search_serpapi(query, max_results=max_results, days=days, language=language)
        except Exception as exc:
            self._genai_local.last_search_failed = True
            logger.warning("SerpApi search failed for '%s': %s", query, exc)
            return []

    @staticmethod
    def _merge_ensemble_results(
        *result_lists: list[SearchResult],
        max_results: int,
    ) -> list[SearchResult]:
        """Interleave and deduplicate multi-engine results by normalized URL, keeping richer content."""
        by_norm: dict[str, SearchResult] = {}
        order: list[str] = []

        non_empty = [lst for lst in result_lists if lst]
        max_len = max((len(lst) for lst in non_empty), default=0)
        interleaved: list[SearchResult] = []
        for i in range(max_len):
            for lst in non_empty:
                if i < len(lst):
                    interleaved.append(lst[i])

        def _engine_family(tag: str) -> str:
            t = (tag or "").lower()
            if "serpapi" in t:
                return "serpapi"
            if "tavily" in t:
                return "tavily"
            if "brave" in t:
                return "brave"
            return t

        for item in interleaved:
            norm = normalize_url(item.url)
            if not norm:
                continue
            if norm not in by_norm:
                by_norm[norm] = item
                order.append(norm)
            else:
                existing = by_norm[norm]
                fams = list(
                    dict.fromkeys(
                        _engine_family(p)
                        for p in f"{existing.provider}+{item.provider}".split("+")
                        if p.strip()
                    )
                )
                if len(fams) >= 2:
                    existing.provider = "+".join(fams)
                if len(item.raw_content) > len(existing.raw_content):
                    existing.raw_content = item.raw_content
                if len(item.snippet) > len(existing.snippet):
                    existing.snippet = item.snippet
                if not existing.published_at and item.published_at:
                    existing.published_at = item.published_at

        return [by_norm[k] for k in order[:max_results]]
