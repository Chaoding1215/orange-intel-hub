"""LLM structured generation, multi-engine real-time web search (Tavily + Brave Ensemble / Gemini Grounding), and Embedding client."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx
import numpy as np
from google import genai
from google.genai import types
from pydantic import BaseModel

from backend.config_utils import Settings, load_settings, normalize_url, utc_now

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

BRAVE_LANG_MAP = {
    "en": "en",
    "fr": "fr",
    "es": "es",
    "pl": "pl",
    "ar": "ar",
    "ro": "ro",
    "nl": "nl",
    "sk": "sk",
    "de": "de",
    "pt": "pt",
}

BRAVE_COUNTRY_MAP = {
    "fr": "FR",
    "es": "ES",
    "pl": "PL",
    "ar": "MA",
    "nl": "BE",
    "de": "DE",
    "pt": "PT",
    "ro": "ALL",
    "sk": "ALL",
    "en": "ALL",
}

SERPAPI_LOCALE_MAP = {
    "fr": ("fr", "fr"),
    "es": ("es", "es"),
    "pl": ("pl", "pl"),
    "ro": ("ro", "ro"),
    "sk": ("sk", "sk"),
    "nl": ("nl", "be"),
    "ar": ("ar", "ma"),
    "de": ("de", "de"),
    "pt": ("pt", "pt"),
    "en": ("en", "gb"),
}


TAVILY_EXCLUDE_DOMAINS = [
    "sosh.fr",
    "boutique.orange.fr",
    "assistance.orange.fr",
    "reseaux.orange.fr",
    "communaute.orange.fr",
    "tavily.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "pinterest.com",
    "reddit.com",
    "quora.com",
    "simplywall.st",
    "tipranks.com",
    "stockinvest.us",
    "dealabs.com",
]


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    source_name: str
    published_at: str | None = None
    provider: str = "gemini_grounding"
    raw_content: str = ""
    semantic_similarity: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _domain_to_source_name(url: str, fallback: str = "") -> str:
    if fallback and "." not in fallback and len(fallback) <= 40:
        return fallback.strip()
    try:
        host = urlparse(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host or fallback or "Web Source"
    except Exception:
        return fallback or "Web Source"


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _l2_normalize(mat: np.ndarray) -> np.ndarray:
    arr = np.asarray(mat, dtype=np.float32)
    if arr.ndim == 1:
        norm = float(np.linalg.norm(arr))
        return (arr / norm).astype(np.float32) if norm > 1e-12 else arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return (arr / norms).astype(np.float32)


class LLMSearchClient:
    """Unified wrapper over google-genai, Tavily+Brave ensemble / Gemini Grounding search, and Gemini/Ollama embeddings."""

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

    @property
    def has_gemini_key(self) -> bool:
        key = self.settings.gemini_api_key
        return bool(key and key != "your_gemini_api_key_here")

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

    @property
    def genai_client(self) -> genai.Client:
        if not self.has_gemini_key:
            raise RuntimeError(
                "GEMINI_API_KEY is missing or still set to placeholder in .env. "
                "Please configure a valid Google Gemini API key."
            )
        client = getattr(self._genai_local, "client", None)
        if client is None:
            client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options=types.HttpOptions(timeout=90_000),
            )
            self._genai_local.client = client
        return client

    def _model_name(self, deep: bool = False) -> str:
        return self.settings.gemini_model_deep if deep else self.settings.gemini_model_fast

    # -----------------------------------------------------------------------
    # 1. Structured JSON & Text Generation (google-genai)
    # -----------------------------------------------------------------------

    def _record_usage_to_session(
        self,
        *,
        session: Any | None,
        model: str,
        operation: str,
        purpose: str,
        response: Any | None = None,
        prompt_text: str = "",
        output_text: str = "",
        grounding_requests: int = 0,
        latency_ms: int = 0,
        degraded_from: str | None = None,
        is_local_free: bool = False,
    ) -> None:
        if session is None:
            return
        from backend.budget_manager import estimate_tokens_from_text, extract_usage_metadata

        meta = extract_usage_metadata(response) if response is not None else {}
        if meta and ("prompt_token_count" in meta or "candidates_token_count" in meta or "total_token_count" in meta):
            in_tok = int(meta.get("prompt_token_count", 0))
            cached_tok = int(meta.get("cached_content_token_count", 0))
            out_tok = int(meta.get("candidates_token_count", 0))
            th_tok = int(meta.get("thoughts_token_count", 0))
            if in_tok == 0 and out_tok == 0 and meta.get("total_token_count"):
                in_tok = estimate_tokens_from_text(prompt_text)
                out_tok = max(0, int(meta["total_token_count"]) - in_tok)
            token_source = "usage_metadata"
        else:
            in_tok = estimate_tokens_from_text(prompt_text)
            cached_tok = 0
            out_tok = estimate_tokens_from_text(output_text) if operation != "embedding" else 0
            th_tok = 0
            token_source = "local_free" if is_local_free else "fallback_estimated"

        try:
            session.record_call(
                model=model,
                operation=operation,
                purpose=purpose or "llm_call",
                input_tokens=in_tok,
                output_tokens=out_tok,
                thoughts_tokens=th_tok,
                cached_input_tokens=cached_tok,
                grounding_requests=grounding_requests,
                token_source=token_source,
                latency_ms=latency_ms,
                degraded_from=degraded_from,
                is_local_free=is_local_free,
            )
        except Exception as exc:
            logger.debug("Failed to record LLM cost to session: %s", exc)

    def generate_json(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        response_schema: type[BaseModel] | dict[str, Any] | None = None,
        deep: bool = False,
        temperature: float = 0.2,
        max_retries: int = 3,
        purpose: str | None = None,
    ) -> Any:
        """Invoke Gemini and return parsed structured JSON (dict/list)."""
        from backend.budget_manager import get_active_cost_session

        session = get_active_cost_session()
        eff_purpose = purpose or "llm_call"
        if session is not None:
            session.check_can_invoke(purpose=eff_purpose, operation="generate_json")

        requested_model = self._model_name(deep=deep)
        model = requested_model
        degraded_from: str | None = None
        if deep and session is not None and session.should_downgrade_deep():
            model = self.settings.gemini_model_fast
            if model != requested_model:
                degraded_from = requested_model
                logger.info(
                    "Budget guardrail degraded deep model %s -> %s (purpose=%s)",
                    requested_model,
                    model,
                    eff_purpose,
                )

        config_kwargs: dict[str, Any] = {
            "temperature": temperature,
            "response_mime_type": "application/json",
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if response_schema is not None:
            if isinstance(response_schema, dict):
                config_kwargs["response_json_schema"] = response_schema
            else:
                config_kwargs["response_schema"] = response_schema

        config = types.GenerateContentConfig(**config_kwargs)

        candidate_models = list(
            dict.fromkeys(
                [
                    model,
                    self.settings.gemini_model_fast,
                    "gemini-3.5-flash-lite",
                ]
            )
        )
        active_models = [m for m in candidate_models if m not in self._exhausted_models]
        if not active_models:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: all configured Gemini text models have reached daily quota")

        prompt_for_est = f"{system_instruction or ''}\n{prompt}"
        last_err: Exception | None = None
        for current_model in active_models:
            for attempt in range(max_retries):
                t0 = time.monotonic()
                try:
                    response = self.genai_client.models.generate_content(
                        model=current_model,
                        contents=prompt,
                        config=config,
                    )
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    raw_text = response.text or ""
                    self._record_usage_to_session(
                        session=session,
                        model=current_model,
                        operation="generate_json",
                        purpose=eff_purpose,
                        response=response,
                        prompt_text=prompt_for_est,
                        output_text=raw_text,
                        latency_ms=latency_ms,
                        degraded_from=degraded_from or (requested_model if current_model != requested_model else None),
                    )
                    cleaned = _strip_json_fences(raw_text)
                    if not cleaned:
                        raise ValueError("Empty JSON response from Gemini")
                    parsed = json.loads(cleaned)
                    if isinstance(response_schema, type) and issubclass(response_schema, BaseModel):
                        return response_schema.model_validate(parsed).model_dump()
                    return parsed
                except Exception as exc:
                    last_err = exc
                    err_str = str(exc)
                    logger.warning(
                        "Gemini generate_json attempt %d/%d (%s) failed: %s",
                        attempt + 1,
                        max_retries,
                        current_model,
                        exc,
                    )
                    is_daily_or_zero = (
                        ("429" in err_str or "RESOURCE_EXHAUSTED" in err_str)
                        and ("PerDay" in err_str or "limit: 0" in err_str or "quotaValue': '20'" in err_str)
                    )
                    is_not_found = "404" in err_str or "NOT_FOUND" in err_str
                    if is_daily_or_zero or is_not_found:
                        self._exhausted_models.add(current_model)
                        logger.info("Circuit-breaking model %s, switching to next fallback if available", current_model)
                        break
                    if attempt + 1 < max_retries:
                        time.sleep(min(2.0 ** attempt, 4.0))
        raise RuntimeError(f"Gemini generate_json failed: {last_err}") from last_err

    def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        deep: bool = False,
        temperature: float = 0.3,
        max_retries: int = 3,
        purpose: str | None = None,
    ) -> str:
        """Invoke Gemini for Markdown or narrative text generation."""
        from backend.budget_manager import get_active_cost_session

        session = get_active_cost_session()
        eff_purpose = purpose or "llm_call"
        if session is not None:
            session.check_can_invoke(purpose=eff_purpose, operation="generate_text")

        requested_model = self._model_name(deep=deep)
        model = requested_model
        degraded_from: str | None = None
        if deep and session is not None and session.should_downgrade_deep():
            model = self.settings.gemini_model_fast
            if model != requested_model:
                degraded_from = requested_model

        config_kwargs: dict[str, Any] = {"temperature": temperature}
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        config = types.GenerateContentConfig(**config_kwargs)

        prompt_for_est = f"{system_instruction or ''}\n{prompt}"
        last_err: Exception | None = None
        for attempt in range(max_retries):
            t0 = time.monotonic()
            try:
                response = self.genai_client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                )
                latency_ms = int((time.monotonic() - t0) * 1000)
                text_out = (response.text or "").strip()
                self._record_usage_to_session(
                    session=session,
                    model=model,
                    operation="generate_text",
                    purpose=eff_purpose,
                    response=response,
                    prompt_text=prompt_for_est,
                    output_text=text_out,
                    latency_ms=latency_ms,
                    degraded_from=degraded_from or (requested_model if model != requested_model else None),
                )
                return text_out
            except Exception as exc:
                last_err = exc
                err_str = str(exc)
                logger.warning("Gemini generate_text attempt %d/%d (%s) failed: %s", attempt + 1, max_retries, model, exc)
                if deep and model != self.settings.gemini_model_fast and ("429" in err_str or "RESOURCE_EXHAUSTED" in err_str):
                    model = self.settings.gemini_model_fast
                    continue
                if attempt + 1 < max_retries:
                    time.sleep(min(2.0 ** attempt, 4.0))
        raise RuntimeError(f"Gemini generate_text failed after {max_retries} attempts: {last_err}") from last_err

    # -----------------------------------------------------------------------
    # 2. Multi-Engine Web Search (Tavily + Brave Parallel Ensemble -> Gemini Grounding Fallback)
    # -----------------------------------------------------------------------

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
        """Execute live web search returning strictly verified source URLs (never LLM-fabricated).

        When `include_domains` is supplied and Tavily is configured, runs Tavily's domain-scoped
        search lane directly so official/regulatory/Tier-1 authority sources are never crowded out.
        When `use_serpapi=True` and SerpApi is configured within its monthly free-tier budget
        (default 240/month), runs SerpApi Google News/Search in parallel and merges/deduplicates
        with Tavily + Brave by normalized URL.
        When `allow_gemini_grounding=False` (default for scheduled daily tasks), Gemini Grounding
        is strictly disabled even if primary search engines fail or are unconfigured.
        """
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
            # When at least one primary search engine executed normally and returned 0 results
            # (e.g., quiet holiday inside a strict 1-day window), return [] instead of re-calling
            # the same engines or falling back to unbounded Gemini Grounding.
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

        # Track usage conservatively (cached hits inside 1h are free on SerpApi, non-cached consume 1 credit)
        meta = data.get("search_metadata") or {}
        is_cached = bool(meta.get("cached"))
        if not is_cached:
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
                # Merge corroboration & keep whichever has fuller raw_content / published_at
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

        # 1. Prefer Brave News Search endpoint for fresh editorial articles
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
                data = news_resp.json()
                for item in data.get("results", []):
                    raw_url = (item.get("url") or "").strip()
                    if not raw_url.startswith(("http://", "https://")):
                        continue
                    norm = normalize_url(raw_url)
                    if norm in seen_urls:
                        continue
                    seen_urls.add(norm)
                    meta_url = item.get("meta_url") or {}
                    src_fallback = meta_url.get("hostname") or ""
                    out.append(
                        SearchResult(
                            title=(item.get("title") or "").strip() or raw_url,
                            url=raw_url,
                            snippet=(item.get("description") or "").strip(),
                            source_name=_domain_to_source_name(raw_url, fallback=src_fallback),
                            published_at=item.get("page_age"),
                            provider="brave_news",
                        )
                    )
        except Exception as exc:
            logger.debug("Brave news endpoint fallback to web search for '%s': %s", query, exc)

        # 2. Top up via Brave Web Search if news results are scarce (e.g., official press/regulatory pages)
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
            data = web_resp.json()
            for item in data.get("web", {}).get("results", []):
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
        candidate_models = list(
            dict.fromkeys([self.settings.gemini_model_fast, "gemini-3.5-flash-lite"])
        )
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
                latency_ms = int((time.monotonic() - t0) * 1000)
                self._record_usage_to_session(
                    session=session,
                    model=used_model,
                    operation="grounding",
                    purpose="gemini_grounding",
                    response=response,
                    prompt_text=prompt,
                    output_text=(response.text or ""),
                    grounding_requests=1,
                    latency_ms=latency_ms,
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

    # -----------------------------------------------------------------------
    # 3. Embeddings (Gemini text-embedding-004/gemini-embedding-001 OR Ollama bge-m3)
    # -----------------------------------------------------------------------

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """Return L2-normalized float32 embeddings of shape (N, D)."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)

        cleaned = [t.strip() if t and t.strip() else "Orange Group intelligence" for t in texts]
        provider = self.settings.embedding_provider

        if provider == "ollama":
            return self._embed_ollama(cleaned)
        if provider == "gemini":
            return self._embed_gemini(cleaned)
        raise ValueError(f"Unsupported EMBEDDING_PROVIDER '{provider}'. Expected 'gemini' or 'ollama'.")

    def embed_text(self, text: str) -> np.ndarray:
        """Return single L2-normalized float32 embedding of shape (D,)."""
        mat = self.embed_texts([text])
        return mat[0]

    def _embed_gemini(self, texts: list[str]) -> np.ndarray:
        from backend.budget_manager import get_active_cost_session

        session = get_active_cost_session()
        model = self._resolved_gemini_embed_model or self.settings.gemini_embedding_model
        vectors: list[list[float]] = []
        batch_size = 32
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            t0 = time.monotonic()
            try:
                resp = self.genai_client.models.embed_content(model=model, contents=batch)
            except Exception as exc:
                if model == "text-embedding-004" and ("404" in str(exc) or "not found" in str(exc).lower()):
                    logger.warning("Model text-embedding-004 unavailable, falling back to gemini-embedding-001")
                    model = "gemini-embedding-001"
                    self._resolved_gemini_embed_model = model
                    resp = self.genai_client.models.embed_content(model=model, contents=batch)
                else:
                    raise
            latency_ms = int((time.monotonic() - t0) * 1000)
            if not resp.embeddings:
                raise RuntimeError("Gemini embed_content returned empty embeddings")
            self._record_usage_to_session(
                session=session,
                model=model,
                operation="embedding",
                purpose="embedding",
                response=resp,
                prompt_text="\n".join(batch),
                output_text="",
                latency_ms=latency_ms,
            )
            for emb in resp.embeddings or []:
                vectors.append(list(emb.values or []))
        return _l2_normalize(np.asarray(vectors, dtype=np.float32))

    def _embed_ollama(self, texts: list[str]) -> np.ndarray:
        from backend.budget_manager import get_active_cost_session

        session = get_active_cost_session()
        base = self.settings.ollama_base_url
        model = self.settings.ollama_embedding_model
        t0 = time.monotonic()
        try:
            resp = self._http.post(
                f"{base}/api/embed",
                json={"model": model, "input": texts},
                timeout=60.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                embs = data.get("embeddings")
                if embs and len(embs) == len(texts):
                    self._record_usage_to_session(
                        session=session,
                        model=f"ollama:{model}",
                        operation="embedding",
                        purpose="embedding",
                        prompt_text="\n".join(texts),
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        is_local_free=True,
                    )
                    return _l2_normalize(np.asarray(embs, dtype=np.float32))
        except Exception as exc:
            logger.debug("Ollama /api/embed failed, trying legacy /api/embeddings: %s", exc)

        vectors: list[list[float]] = []
        for text in texts:
            resp = self._http.post(
                f"{base}/api/embeddings",
                json={"model": model, "prompt": text},
                timeout=60.0,
            )
            resp.raise_for_status()
            data = resp.json()
            vec = data.get("embedding")
            if not vec:
                raise RuntimeError(f"Ollama returned empty embedding for model {model}")
            vectors.append(vec)
        self._record_usage_to_session(
            session=session,
            model=f"ollama:{model}",
            operation="embedding",
            purpose="embedding",
            prompt_text="\n".join(texts),
            latency_ms=int((time.monotonic() - t0) * 1000),
            is_local_free=True,
        )
        return _l2_normalize(np.asarray(vectors, dtype=np.float32))
