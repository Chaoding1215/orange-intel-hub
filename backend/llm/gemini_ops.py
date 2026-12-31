"""Gemini structured JSON/text generation and Gemini/Ollama embedding mixin."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

import httpx
import numpy as np
from google import genai
from google.genai import types
from pydantic import BaseModel

from backend.config_utils import Settings
from backend.llm.models import _l2_normalize, _strip_json_fences

logger = logging.getLogger(__name__)


class GeminiOpsMixin:
    settings: Settings
    _genai_local: threading.local
    _resolved_gemini_embed_model: str | None
    _exhausted_models: set[str]
    _http: httpx.Client

    @property
    def has_gemini_key(self) -> bool:
        key = self.settings.gemini_api_key
        return bool(key and key != "your_gemini_api_key_here")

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
            dict.fromkeys([model, self.settings.gemini_model_fast, "gemini-3.5-flash-lite"])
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
