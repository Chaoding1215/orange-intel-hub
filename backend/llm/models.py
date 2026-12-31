"""SearchResult dataclass, engine locale/domain maps, and pure formatting/normalization helpers."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlparse

import numpy as np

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
