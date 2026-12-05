"""Shared configuration, path management, atomic I/O, and normalization utilities."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from dotenv import load_dotenv

DEFAULT_BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env once on module import (does not override already-set shell variables)
load_dotenv(DEFAULT_BASE_DIR / ".env")

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "spm",
}


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    gemini_api_key: str
    gemini_model_fast: str
    gemini_model_deep: str
    tavily_api_key: str
    brave_search_api_key: str
    embedding_provider: str
    gemini_embedding_model: str
    ollama_base_url: str
    ollama_embedding_model: str
    app_host: str
    app_port: int
    active_window_days: int
    watchlist_expire_days: int
    dedup_similarity_threshold: float
    auto_archive_days: int = 7
    storage_backend: str = "local"
    gdrive_root_folder_id: str = ""
    gdrive_root_folder_name: str = "orange-intel-hub-data"
    gdrive_account: str = ""

    @property
    def config_dir(self) -> Path:
        return self.base_dir / "config"

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def feed_dir(self) -> Path:
        return self.data_dir / "feed"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_dir / "snapshots"

    @property
    def analytics_dir(self) -> Path:
        return self.data_dir / "analytics"

    @property
    def reports_dir(self) -> Path:
        return self.analytics_dir / "reports"

    @property
    def frontend_dir(self) -> Path:
        return self.base_dir / "frontend"


def load_settings(base_dir: Path | str | None = None) -> Settings:
    root = Path(base_dir).resolve() if base_dir else DEFAULT_BASE_DIR
    env_file = root / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)

    return Settings(
        base_dir=root,
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model_fast=os.getenv("GEMINI_MODEL_FAST", "gemini-2.5-flash").strip() or "gemini-2.5-flash",
        gemini_model_deep=os.getenv("GEMINI_MODEL_DEEP", "gemini-2.5-pro").strip() or "gemini-2.5-pro",
        tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
        brave_search_api_key=os.getenv("BRAVE_SEARCH_API_KEY", "").strip(),
        embedding_provider=(os.getenv("EMBEDDING_PROVIDER", "gemini").strip() or "gemini").lower(),
        gemini_embedding_model=os.getenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004").strip() or "text-embedding-004",
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/"),
        ollama_embedding_model=os.getenv("OLLAMA_EMBEDDING_MODEL", "bge-m3").strip() or "bge-m3",
        app_host=os.getenv("APP_HOST", "127.0.0.1").strip() or "127.0.0.1",
        app_port=int(os.getenv("APP_PORT", "8765")),
        active_window_days=int(os.getenv("ACTIVE_WINDOW_DAYS", "30")),
        watchlist_expire_days=int(os.getenv("WATCHLIST_EXPIRE_DAYS", "7")),
        dedup_similarity_threshold=float(os.getenv("DEDUP_SIMILARITY_THRESHOLD", "0.88")),
        auto_archive_days=int(os.getenv("AUTO_ARCHIVE_DAYS", "7")),
        storage_backend=(os.getenv("STORAGE_BACKEND", "local").strip() or "local").lower(),
        gdrive_root_folder_id=os.getenv("GDRIVE_ROOT_FOLDER_ID", "").strip(),
        gdrive_root_folder_name=os.getenv("GDRIVE_ROOT_FOLDER_NAME", "orange-intel-hub-data").strip() or "orange-intel-hub-data",
        gdrive_account=os.getenv("GDRIVE_ACCOUNT", "").strip(),
    )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc() -> date:
    return utc_now().date()


def parse_iso_date(value: str | date | datetime | None) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return today_utc()
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(raw[:25], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        match = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw)
        if match:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return today_utc()


def parse_iso_datetime(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return utc_now()
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        d = parse_iso_date(raw)
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Atomic File I/O (Write .tmp -> Verify -> os.replace)
# ---------------------------------------------------------------------------


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding=encoding, newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=indent)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        # Verify written JSON is valid before replacing target
        with open(tmp_path, "r", encoding="utf-8") as f:
            json.load(f)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            for rec in records:
                line = json.dumps(rec, ensure_ascii=False)
                f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        # Verify every line parses cleanly as JSON
        with open(tmp_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    json.loads(line)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_npy(path: Path, array: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # np.save appends .npy automatically if not ending with .npy, so name ends with .tmp.npy
    tmp_path = path.with_name(f"{path.stem}.{os.getpid()}.tmp.npy")
    try:
        with open(tmp_path, "wb") as f:
            np.save(f, array)
            f.flush()
            os.fsync(f.fileno())
        # Verify readable
        loaded = np.load(tmp_path, allow_pickle=False)
        if loaded.shape != array.shape:
            raise ValueError(f"Atomic npy verification shape mismatch: {loaded.shape} != {array.shape}")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_parquet(path: Path, table: pa.Table) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp_path)
        # Verify readable
        pf = pq.ParquetFile(tmp_path)
        if pf.metadata.num_rows != table.num_rows:
            raise ValueError("Atomic parquet verification row count mismatch")
        del pf
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))
    return records


# ---------------------------------------------------------------------------
# URL Normalization, Hashing, Slugification, Terminology Normalization
# ---------------------------------------------------------------------------


def normalize_url(url: str) -> str:
    if not url:
        return ""
    raw = url.strip()
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)
    return urlunparse((scheme, netloc, path, "", query, ""))


def url_hash(url: str) -> str:
    norm = normalize_url(url)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def slugify(text: str, max_length: int = 64) -> str:
    if not text:
        return "event"
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    if not slug:
        slug = f"intel-{short_hash(text, 8)}"
    return slug[:max_length].rstrip("-") or "event"


DEFAULT_TERMINOLOGY_MAP: dict[str, str] = {
    "Orange Business Services": "Orange Business",
    "Orange Middle East and Africa": "OMEA",
    "Orange MEA": "OMEA",
    "MASORANGE": "Orange España",
    "MasOrange": "Orange España",
    "OBS": "Orange Business",
}


def normalize_terminology(text: str, terminology_map: dict[str, str] | None = None) -> str:
    """Strictly enforce Orange terminology normalization without corrupting substrings."""
    if not text:
        return text
    mapping = terminology_map or DEFAULT_TERMINOLOGY_MAP
    result = text
    # Sort longest source term first to avoid partial replacements
    for old, new in sorted(mapping.items(), key=lambda kv: len(kv[0]), reverse=True):
        if old.isascii() and old.replace(" ", "").isalnum():
            # Word-boundary aware replacement; case-sensitive for short acronyms like OBS
            flags = 0 if (old.isupper() and len(old) <= 4) else re.IGNORECASE
            pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![A-Za-z0-9])", flags)
            result = pattern.sub(new, result)
        else:
            result = result.replace(old, new)
    return result


def normalize_event_terminology(event: dict[str, Any], terminology_map: dict[str, str] | None = None) -> dict[str, Any]:
    """Normalize terminology in key text fields of an event dict (never touching original_url)."""
    for field in (
        "title",
        "summary",
        "evidence_quote",
        "evidence_quote_zh",
        "strategic_significance",
        "future_impact",
        "cross_source_synthesis",
    ):
        if isinstance(event.get(field), str):
            event[field] = normalize_terminology(event[field], terminology_map)
    if isinstance(event.get("summary_points"), list):
        event["summary_points"] = [
            normalize_terminology(p, terminology_map) if isinstance(p, str) else p
            for p in event["summary_points"]
        ]
    return event


# ---------------------------------------------------------------------------
# Config Loaders & Savers
# ---------------------------------------------------------------------------


def load_taxonomy(settings: Settings) -> dict[str, Any]:
    return read_json(settings.config_dir / "orange_taxonomy.json", default={})


def load_dimensions(settings: Settings) -> list[dict[str, Any]]:
    return read_json(settings.config_dir / "dimensions.json", default=[])


def save_dimensions(settings: Settings, dimensions: list[dict[str, Any]]) -> None:
    atomic_write_json(settings.config_dir / "dimensions.json", dimensions)


def load_watchlist(settings: Settings) -> list[dict[str, Any]]:
    return read_json(settings.config_dir / "watchlist.json", default=[])


def save_watchlist(settings: Settings, watchlist: list[dict[str, Any]]) -> None:
    atomic_write_json(settings.config_dir / "watchlist.json", watchlist)


def load_state(settings: Settings) -> dict[str, Any]:
    return read_json(
        settings.feed_dir / "state.json",
        default={
            "last_run_at": None,
            "last_mode": None,
            "last_window_hours": 0,
            "last_new_events_count": 0,
            "last_merged_events_count": 0,
            "last_bu_breakdown": {},
            "last_watchlist_hits": [],
            "last_expired_watchlist_ids": [],
            "total_active_30d": 0,
        },
    )


def save_state(settings: Settings, state: dict[str, Any]) -> None:
    atomic_write_json(settings.feed_dir / "state.json", state)
