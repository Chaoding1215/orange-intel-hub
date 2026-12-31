"""External search provider adapters (Tavily, Brave, SerpApi, Gemini Grounding)."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
from google.genai import types

from backend.config_utils import Settings, normalize_url, utc_now
from backend.llm.models import (
    BRAVE_COUNTRY_MAP,
    BRAVE_LANG_MAP,
    SERPAPI_LOCALE_MAP,
    TAVILY_EXCLUDE_DOMAINS,
    SearchResult,
    _domain_to_source_name,
)

logger = logging.getLogger(__name__)


class SearchProvidersMixin:
    settings: Settings
    _http: httpx.Client
    _brave_lock: threading.Lock
    _brave_last_call_ts: float
    _serpapi_lock: threading.Lock
    _serpapi_exhausted: bool
    _serpapi_month: str
    _serpapi_used_count: int

    if TYPE_CHECKING:
        @property
        def genai_client(self) -> Any: ...
        def _record_usage_to_session(self, **kwargs: Any) -> None: ...

    @property
    def has_serpapi_key(self) -> bool:
        return bool((self.settings.serpapi_api_key or "").strip())

    def sync_serpapi_usage(self, persisted: dict[str, Any] | None) -> None:
        """Load persisted monthly SerpApi counter from state.json so Cloud Run cold starts respect the 250/mo cap."""
        cur_ym = utc_now().strftime("%Y-%m")
        with self._serpapi_lock:
            if self._serpapi_month != cur_ym:
                self._serpapi_month = cur_ym
                self._serpapi_used_count = 0
                self._serpapi_exhausted = False
            if isinstance(persisted, dict) and str(persisted.get("month") or "") == cur_ym:
                try:
                    persisted_cnt = max(0, int(persisted.get("count") or 0))
                    if persisted_cnt > self._serpapi_used_count:
                        self._serpapi_used_count = persisted_cnt
                except Exception:
                    pass

    def get_serpapi_usage(self) -> dict[str, Any]:
        cur_ym = utc_now().strftime("%Y-%m")
        with self._serpapi_lock:
            if self._serpapi_month != cur_ym:
                self._serpapi_month = cur_ym
                self._serpapi_used_count = 0
                self._serpapi_exhausted = False
            budget = int(getattr(self.settings, "serpapi_monthly_budget", 240))
            return {
                "enabled": self.has_serpapi_key,
                "month": self._serpapi_month,
                "count": self._serpapi_used_count,
                "budget": budget,
                "remaining": max(0, budget - self._serpapi_used_count),
                "exhausted": self._serpapi_exhausted or (self._serpapi_used_count >= budget),
            }

    def can_use_serpapi(self) -> bool:
        if not self.has_serpapi_key:
            return False
        cur_ym = utc_now().strftime("%Y-%m")
        with self._serpapi_lock:
            if self._serpapi_month != cur_ym:
                self._serpapi_month = cur_ym
                self._serpapi_used_count = 0
                self._serpapi_exhausted = False
            budget = int(getattr(self.settings, "serpapi_monthly_budget", 240))
            return (not self._serpapi_exhausted) and (budget > 0) and (self._serpapi_used_count < budget)

    @property
    def search_provider_name(self) -> str:
        providers: list[str] = []
        if self.settings.tavily_api_key:
            providers.append("tavily")
        if self.settings.brave_search_api_key:
            providers.append("brave")
        if self.has_serpapi_key:
            providers.append("serpapi")
        return "+".join(providers) if providers else "gemini_grounding"

    def _search_serpapi(
        self,
        query: str,
        *,
        max_results: int = 6,
        days: int | None = 7,
        language: str | None = None,
    ) -> list[SearchResult]:
        """Query Google News / Google Search via SerpApi with strict monthly budget protection."""
        if not self.can_use_serpapi():
            return []

        use_news_tab = days is None or days <= 30
        params: dict[str, Any] = {
            "engine": "google",
            "q": query,
            "api_key": self.settings.serpapi_api_key,
            "num": min(10, max(3, max_results)),
            "no_cache": "false",
        }
        if use_news_tab:
            params["tbm"] = "nws"

        if days is not None:
            if days <= 1:
                params["tbs"] = "qdr:d"
            elif days <= 7:
                params["tbs"] = "qdr:w"
            elif days <= 30:
                params["tbs"] = "qdr:m"
            else:
                params["tbs"] = "qdr:y"

        locale = SERPAPI_LOCALE_MAP.get((language or "").lower())
        if locale:
            params["hl"], params["gl"] = locale

        resp = self._http.get("https://serpapi.com/search.json", params=params)
        if resp.status_code in (401, 403, 429):
            body_l = (resp.text or "").lower()
            if resp.status_code == 429 or any(
                tok in body_l for tok in ("run out of searches", "exceeded", "limit", "invalid api key")
            ):
                with self._serpapi_lock:
                    self._serpapi_exhausted = True
                logger.warning("SerpApi quota/auth exhausted (HTTP %d); auto-disabling for this process.", resp.status_code)
                raise RuntimeError(f"SerpApi quota/auth exhausted (HTTP {resp.status_code})")
            resp.raise_for_status()

        resp.raise_for_status()
        data = resp.json()
        err_msg = str(data.get("error") or "").strip()
        if err_msg:
            if "hasn't returned any results" in err_msg.lower() or "no results" in err_msg.lower():
                return []
            if any(tok in err_msg.lower() for tok in ("run out of searches", "exceeded", "limit", "invalid api key")):
                with self._serpapi_lock:
                    self._serpapi_exhausted = True
                logger.warning("SerpApi error indicates exhausted quota (%s); falling back to Tavily+Brave.", err_msg[:120])
                raise RuntimeError(f"SerpApi quota exhausted: {err_msg[:120]}")
            logger.warning("SerpApi returned error for '%s': %s", query, err_msg[:160])
            raise RuntimeError(f"SerpApi error: {err_msg[:160]}")

        meta = data.get("search_metadata") or {}
        if not bool(meta.get("cached")):
            cur_ym = utc_now().strftime("%Y-%m")
            with self._serpapi_lock:
                if self._serpapi_month != cur_ym:
                    self._serpapi_month = cur_ym
                    self._serpapi_used_count = 0
                self._serpapi_used_count += 1

        raw_items = data.get("news_results") if use_news_tab else data.get("organic_results")
        if not raw_items:
            raw_items = data.get("organic_results") or data.get("news_results") or []

        provider_tag = "serpapi_news" if use_news_tab and data.get("news_results") else "serpapi_web"
        out: list[SearchResult] = []
        seen_urls: set[str] = set()
        for item in raw_items:
            raw_url = str(item.get("link") or "").strip()
            if not raw_url.startswith(("http://", "https://")):
                continue
            norm = normalize_url(raw_url)
            if not norm or norm in seen_urls:
                continue
            seen_urls.add(norm)
            raw_src = item.get("source")
            src_fallback = (
                raw_src.get("name", "") if isinstance(raw_src, dict) else str(raw_src or "")
            ).strip()
            pub_raw = str(item.get("iso_date") or item.get("date") or "").strip()
            pub_at = pub_raw if re.match(r"^\d{4}-\d{2}-\d{2}", pub_raw) else None
            out.append(
                SearchResult(
                    title=(str(item.get("title") or "").strip() or raw_url),
                    url=raw_url,
                    snippet=str(item.get("snippet") or "").strip(),
                    source_name=_domain_to_source_name(raw_url, fallback=src_fallback),
                    published_at=pub_at,
                    provider=provider_tag,
                )
            )
            if len(out) >= max_results:
                break
        return out

    def _search_tavily(
        self,
        query: str,
        *,
        max_results: int = 5,
        days: int | None = 7,
        include_raw_content: bool = True,
        include_domains: list[str] | None = None,
        search_depth: str = "advanced",
    ) -> list[SearchResult]:
        is_news_window = bool(days and days <= 30)
        eff_depth = "basic" if str(search_depth or "").strip().lower() == "basic" else "advanced"
        payload: dict[str, Any] = {
            "api_key": self.settings.tavily_api_key,
            "query": query,
            "search_depth": eff_depth,
            "topic": "news" if is_news_window else "general",
            "max_results": max_results,
            "include_answer": False,
            "include_raw_content": include_raw_content,
            "exclude_domains": TAVILY_EXCLUDE_DOMAINS,
        }
        cleaned_inc = [str(d).strip().lower() for d in (include_domains or []) if str(d).strip()]
        if cleaned_inc:
            payload["include_domains"] = cleaned_inc[:100]
        if days:
            if is_news_window:
                payload["days"] = max(1, int(days))
            else:
                payload["time_range"] = "year"

        resp = self._http.post("https://api.tavily.com/search", json=payload)
        resp.raise_for_status()
        data = resp.json()
        out: list[SearchResult] = []
        for item in data.get("results", []):
            raw_url = (item.get("url") or "").strip()
            if not raw_url.startswith(("http://", "https://")):
                continue
            raw_body = (item.get("raw_content") or "").strip()
            snippet = (item.get("content") or "").strip()
            out.append(
                SearchResult(
                    title=(item.get("title") or "").strip() or raw_url,
                    url=raw_url,
                    snippet=snippet,
                    source_name=_domain_to_source_name(raw_url),
                    published_at=item.get("published_date"),
                    provider="tavily_authority" if cleaned_inc else "tavily",
                    raw_content=raw_body[:15000],
                )
            )
        return out[:max_results]

    def _throttle_brave(self) -> None:
        """Respect Brave Search free-tier ~1 req/sec rate limit cleanly across threads."""
        with self._brave_lock:
            now = time.monotonic()
            wait = 1.08 - (now - self._brave_last_call_ts)
            if wait > 0:
                time.sleep(wait)
            self._brave_last_call_ts = time.monotonic()

    def _search_brave(
        self,
        query: str,
        *,
        max_results: int = 5,
        days: int | None = 7,
        language: str | None = None,
    ) -> list[SearchResult]:
        headers = {
            "X-Subscription-Token": self.settings.brave_search_api_key,
            "Accept": "application/json",
        }
        base_params: dict[str, Any] = {"q": query, "count": max(1, min(20, max_results))}
        if days:
            if days <= 1:
                base_params["freshness"] = "pd"
            elif days <= 7:
                base_params["freshness"] = "pw"
            elif days <= 31:
                base_params["freshness"] = "pm"
            elif days <= 366:
                base_params["freshness"] = "py"
        lang_code = BRAVE_LANG_MAP.get((language or "").lower())
        if lang_code:
            base_params["search_lang"] = lang_code
            country = BRAVE_COUNTRY_MAP.get(lang_code)
            if country:
                base_params["country"] = country

        out: list[SearchResult] = []
        seen_urls: set[str] = set()

        try:
            self._throttle_brave()
            news_resp = self._http.get(
                "https://api.search.brave.com/res/v1/news/search",
                params=base_params,
                headers=headers,
            )
            if news_resp.status_code == 422 and ("search_lang" in base_params or "country" in base_params):
                fallback_params = {k: v for k, v in base_params.items() if k not in ("search_lang", "country")}
                self._throttle_brave()
                news_resp = self._http.get(
                    "https://api.search.brave.com/res/v1/news/search",
                    params=fallback_params,
                    headers=headers,
                )
            if news_resp.status_code == 200:
                for item in news_resp.json().get("results", []):
                    raw_url = (item.get("url") or "").strip()
                    if not raw_url.startswith(("http://", "https://")):
                        continue
                    norm = normalize_url(raw_url)
                    if norm in seen_urls:
                        continue
                    seen_urls.add(norm)
                    meta_url = item.get("meta_url") or {}
                    out.append(
                        SearchResult(
                            title=(item.get("title") or "").strip() or raw_url,
                            url=raw_url,
                            snippet=(item.get("description") or "").strip(),
                            source_name=_domain_to_source_name(raw_url, fallback=meta_url.get("hostname") or ""),
                            published_at=item.get("page_age"),
                            provider="brave_news",
                        )
                    )
        except Exception as exc:
            logger.debug("Brave news endpoint fallback to web search for '%s': %s", query, exc)

        if len(out) < max(2, max_results // 2):
            self._throttle_brave()
            web_resp = self._http.get(
                "https://api.search.brave.com/res/v1/web/search",
                params=base_params,
                headers=headers,
            )
            if web_resp.status_code == 422 and ("search_lang" in base_params or "country" in base_params):
                fallback_params = {k: v for k, v in base_params.items() if k not in ("search_lang", "country")}
                self._throttle_brave()
                web_resp = self._http.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params=fallback_params,
                    headers=headers,
                )
            web_resp.raise_for_status()
            for item in web_resp.json().get("web", {}).get("results", []):
                raw_url = (item.get("url") or "").strip()
                if not raw_url.startswith(("http://", "https://")):
                    continue
                norm = normalize_url(raw_url)
                if norm in seen_urls:
                    continue
                seen_urls.add(norm)
                out.append(
                    SearchResult(
                        title=(item.get("title") or "").strip() or raw_url,
                        url=raw_url,
                        snippet=(item.get("description") or "").strip(),
                        source_name=_domain_to_source_name(raw_url),
                        published_at=item.get("page_age"),
                        provider="brave_web",
                    )
                )
                if len(out) >= max_results:
                    break

        return out[:max_results]

    def _resolve_grounding_redirect(self, uri: str) -> str:
        """Resolve Vertex/Google grounding redirect URLs to final canonical publisher URL when reachable."""
        if "vertexaisearch.cloud.google.com" not in uri and "google.com/url" not in uri:
            return uri
        try:
            resp = self._http.head(uri, timeout=6.0, follow_redirects=True)
            final_url = str(resp.url)
            if final_url.startswith(("http://", "https://")) and "vertexaisearch.cloud.google.com" not in final_url:
                return final_url
        except Exception:
            try:
                with self._http.stream("GET", uri, timeout=6.0, follow_redirects=True) as resp:
                    final_url = str(resp.url)
                    if final_url.startswith(("http://", "https://")) and "vertexaisearch.cloud.google.com" not in final_url:
                        return final_url
            except Exception:
                pass
        return uri

    def _search_gemini_grounding(
        self,
        query: str,
        *,
        max_results: int = 5,
        days: int | None = 7,
        language: str | None = None,
    ) -> list[SearchResult]:
        """Use Gemini native Google Search Grounding; extract ONLY real URLs from grounding_metadata."""
        from backend.budget_manager import get_active_cost_session

        session = get_active_cost_session()
        if session is not None:
            session.check_can_invoke(purpose="gemini_grounding", operation="grounding")

        time_hint = f" Focus on news and official announcements from the last {days} days." if days else ""
        lang_hint = f" Search primarily in language '{language}'." if language else ""
        prompt = (
            f"Search the web for the latest factual news and announcements regarding: {query}.{time_hint}{lang_hint}\n"
            "Summarize the key verified developments concisely with dates and facts."
        )
        config = types.GenerateContentConfig(
            temperature=0.1,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        )
        candidate_models = list(dict.fromkeys([self.settings.gemini_model_fast, "gemini-3.5-flash-lite"]))
        response = None
        used_model = candidate_models[0]
        last_exc: Exception | None = None
        for model_name in candidate_models:
            t0 = time.monotonic()
            try:
                response = self.genai_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                used_model = model_name
                self._record_usage_to_session(
                    session=session,
                    model=used_model,
                    operation="grounding",
                    purpose="gemini_grounding",
                    response=response,
                    prompt_text=prompt,
                    output_text=(response.text or ""),
                    grounding_requests=1,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
                break
            except Exception as exc:
                last_exc = exc
                err_s = str(exc)
                if any(tok in err_s for tok in ("404", "NOT_FOUND", "429", "RESOURCE_EXHAUSTED")):
                    logger.warning("Gemini grounding model %s unavailable (%s); trying fallback", model_name, err_s[:120])
                    continue
                raise
        if response is None:
            if last_exc:
                raise last_exc
            return []

        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return []
        metadata = getattr(candidates[0], "grounding_metadata", None)
        if not metadata:
            return []

        chunks = getattr(metadata, "grounding_chunks", None) or []
        supports = getattr(metadata, "grounding_supports", None) or []
        chunk_snippets: dict[int, list[str]] = {}
        for support in supports:
            segment = getattr(support, "segment", None)
            seg_text = (getattr(segment, "text", None) or "").strip() if segment else ""
            indices = getattr(support, "grounding_chunk_indices", None) or []
            if seg_text:
                for idx in indices:
                    chunk_snippets.setdefault(int(idx), []).append(seg_text)

        fallback_summary = (response.text or "").strip()[:400]
        results: list[SearchResult] = []
        seen_urls: set[str] = set()
        for idx, chunk in enumerate(chunks):
            web = getattr(chunk, "web", None)
            if not web:
                continue
            raw_uri = (getattr(web, "uri", None) or "").strip()
            if not raw_uri.startswith(("http://", "https://")):
                continue
            resolved_url = self._resolve_grounding_redirect(raw_uri)
            if resolved_url in seen_urls:
                continue
            seen_urls.add(resolved_url)
            title = (getattr(web, "title", None) or "").strip() or _domain_to_source_name(resolved_url)
            domain = (getattr(web, "domain", None) or "").strip()
            snippet = " ".join(chunk_snippets.get(idx, [])).strip() or fallback_summary
            results.append(
                SearchResult(
                    title=title,
                    url=resolved_url,
                    snippet=snippet,
                    source_name=_domain_to_source_name(resolved_url, fallback=domain),
                    published_at=None,
                    provider="gemini_grounding",
                )
            )
            if len(results) >= max_results:
                break
        return results
