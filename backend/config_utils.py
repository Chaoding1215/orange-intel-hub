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
    gdrive_transport: str = "auto"
    gdrive_oauth_token_json: str = ""
    gdrive_oauth_token_file: str = ""
    gdrive_oauth_client_id: str = ""
    gdrive_oauth_client_secret: str = ""
    gdrive_oauth_refresh_token: str = ""
    gdrive_oauth_token_uri: str = "https://oauth2.googleapis.com/token"
    dashboard_auth_user: str = ""
    dashboard_auth_pass: str = ""
    serpapi_api_key: str = ""
    serpapi_monthly_budget: int = 240
    daily_search_days: int = 1
    daily_noise_cosine_threshold: float = 0.55
    daily_high_dup_similarity_threshold: float = 0.90
    daily_high_dup_text_overlap_threshold: float = 0.72
    daily_max_sources_per_card: int = 5
    daily_allow_gemini_grounding: bool = False
    interactive_allow_gemini_grounding: bool = True
    allow_local_plugin_gdrive_token: bool = False
    cors_allowed_origins: str = ""
    max_fetch_bytes: int = 15 * 1024 * 1024
    max_upload_bytes: int = 10 * 1024 * 1024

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


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean environment variable {name}={raw!r}")


def _parse_int_env(name: str, default: int, *, min_value: int | None = None, max_value: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        val = default
    else:
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid integer environment variable {name}={raw!r}") from exc
    if min_value is not None and val < min_value:
        val = min_value
    if max_value is not None and val > max_value:
        val = max_value
    return val


def _parse_float_env(name: str, default: float, *, min_value: float | None = None, max_value: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        val = default
    else:
        try:
            val = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid float environment variable {name}={raw!r}") from exc
    if min_value is not None and val < min_value:
        val = min_value
    if max_value is not None and val > max_value:
        val = max_value
    return val


def _parse_choice_env(name: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = os.getenv(name)
    val = (raw.strip().lower() if raw and raw.strip() else default).lower()
    if val not in allowed:
        raise ValueError(f"Invalid {name}={raw!r}; expected one of {allowed}")
    return val


def load_settings(base_dir: Path | str | None = None) -> Settings:
    root = Path(base_dir).resolve() if base_dir else DEFAULT_BASE_DIR
    env_file = root / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)

    default_host = "0.0.0.0" if (os.getenv("K_SERVICE") or os.getenv("PORT")) else "127.0.0.1"
    port_raw = (os.getenv("PORT") or os.getenv("APP_PORT") or "8765").strip()
    try:
        app_port = int(port_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid PORT/APP_PORT={port_raw!r}") from exc
    if not (1 <= app_port <= 65535):
        raise ValueError(f"PORT/APP_PORT out of range: {app_port}")

    return Settings(
        base_dir=root,
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model_fast=os.getenv("GEMINI_MODEL_FAST", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen",
        gemini_model_deep=os.getenv("GEMINI_MODEL_DEEP", "gemini-4-neon").strip() or "gemini-4-neon",
        tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
        brave_search_api_key=os.getenv("BRAVE_SEARCH_API_KEY", "").strip(),
        embedding_provider=_parse_choice_env("EMBEDDING_PROVIDER", "gemini", ("gemini", "ollama")),
        gemini_embedding_model=os.getenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004").strip() or "text-embedding-004",
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/"),
        ollama_embedding_model=os.getenv("OLLAMA_EMBEDDING_MODEL", "bge-m3").strip() or "bge-m3",
        app_host=os.getenv("APP_HOST", default_host).strip() or default_host,
        app_port=app_port,
        active_window_days=_parse_int_env("ACTIVE_WINDOW_DAYS", 30, min_value=1, max_value=365),
        watchlist_expire_days=_parse_int_env("WATCHLIST_EXPIRE_DAYS", 7, min_value=1, max_value=90),
        dedup_similarity_threshold=_parse_float_env("DEDUP_SIMILARITY_THRESHOLD", 0.84, min_value=0.1, max_value=0.99),
        auto_archive_days=_parse_int_env("AUTO_ARCHIVE_DAYS", 7, min_value=1, max_value=365),
        storage_backend=_parse_choice_env("STORAGE_BACKEND", "local", ("local", "gdrive")),
        gdrive_root_folder_id=os.getenv("GDRIVE_ROOT_FOLDER_ID", "").strip(),
        gdrive_root_folder_name=os.getenv("GDRIVE_ROOT_FOLDER_NAME", "orange-intel-hub-data-staging").strip()
        or "orange-intel-hub-data-staging",
        gdrive_account=os.getenv("GDRIVE_ACCOUNT", "").strip(),
        gdrive_transport=_parse_choice_env("GDRIVE_TRANSPORT", "auto", ("auto", "sdk", "cli")),
        gdrive_oauth_token_json=os.getenv("GDRIVE_OAUTH_TOKEN_JSON", "").strip(),
        gdrive_oauth_token_file=os.getenv("GDRIVE_OAUTH_TOKEN_FILE", "").strip(),
        gdrive_oauth_client_id=os.getenv("GDRIVE_OAUTH_CLIENT_ID", "").strip(),
        gdrive_oauth_client_secret=os.getenv("GDRIVE_OAUTH_CLIENT_SECRET", "").strip(),
        gdrive_oauth_refresh_token=os.getenv("GDRIVE_OAUTH_REFRESH_TOKEN", "").strip(),
        gdrive_oauth_token_uri=os.getenv("GDRIVE_OAUTH_TOKEN_URI", "https://oauth2.googleapis.com/token").strip()
        or "https://oauth2.googleapis.com/token",
        dashboard_auth_user=os.getenv("DASHBOARD_AUTH_USER", "").strip(),
        dashboard_auth_pass=os.getenv("DASHBOARD_AUTH_PASS", "").strip(),
        serpapi_api_key=os.getenv("SERPAPI_API_KEY", "").strip(),
        serpapi_monthly_budget=_parse_int_env("SERPAPI_MONTHLY_BUDGET", 240, min_value=0),
        daily_search_days=_parse_int_env("DAILY_SEARCH_DAYS", 1, min_value=1, max_value=7),
        daily_noise_cosine_threshold=_parse_float_env("DAILY_NOISE_COSINE_THRESHOLD", 0.55, min_value=0.0, max_value=0.95),
        daily_high_dup_similarity_threshold=_parse_float_env(
            "DAILY_HIGH_DUP_SIMILARITY_THRESHOLD", 0.90, min_value=0.75, max_value=0.99
        ),
        daily_high_dup_text_overlap_threshold=_parse_float_env(
            "DAILY_HIGH_DUP_TEXT_OVERLAP_THRESHOLD", 0.72, min_value=0.40, max_value=0.98
        ),
        daily_max_sources_per_card=_parse_int_env("DAILY_MAX_SOURCES_PER_CARD", 5, min_value=2, max_value=15),
        daily_allow_gemini_grounding=_parse_bool_env("DAILY_ALLOW_GEMINI_GROUNDING", False),
        interactive_allow_gemini_grounding=_parse_bool_env("INTERACTIVE_ALLOW_GEMINI_GROUNDING", True),
        allow_local_plugin_gdrive_token=_parse_bool_env("ALLOW_LOCAL_PLUGIN_GDRIVE_TOKEN", False),
        cors_allowed_origins=os.getenv("CORS_ALLOWED_ORIGINS", "").strip(),
        max_fetch_bytes=_parse_int_env("MAX_FETCH_BYTES", 15 * 1024 * 1024, min_value=1024),
        max_upload_bytes=_parse_int_env("MAX_UPLOAD_BYTES", 10 * 1024 * 1024, min_value=1024),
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


def atomic_write_json(path: Path, data: Any, indent: int | None = 2) -> None:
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


def _get_cloud_config_storage(settings: Settings) -> Any | None:
    """Return shared Google Drive StorageBackend when STORAGE_BACKEND=gdrive, else None."""
    if (settings.storage_backend or "local").strip().lower() != "gdrive":
        return None
    from backend.storage import get_shared_storage_backend

    return get_shared_storage_backend(settings)


def load_taxonomy(settings: Settings) -> dict[str, Any]:
    return read_json(settings.config_dir / "orange_taxonomy.json", default={})


def _load_cloud_list_config(
    settings: Settings,
    *,
    rel_path: str,
    local_filename: str,
    storage: Any | None = None,
) -> list[dict[str, Any]]:
    """Load a list config from cloud storage without ever swallowing StorageReadError to overwrite remote data."""
    store = storage if storage is not None else _get_cloud_config_storage(settings)
    if store is None:
        val = read_json(settings.config_dir / local_filename, default=[])
        return val if isinstance(val, list) else []

    # StorageReadError MUST propagate (never fall back to local seed and overwrite cloud config!)
    cloud_val = store.read_json(rel_path, default=None)
    if isinstance(cloud_val, list):
        return cloud_val

    seed = read_json(settings.config_dir / local_filename, default=[])
    if not isinstance(seed, list):
        seed = []
    if seed:
        with store.write_lock(
            owner=f"config.seed:{local_filename}",
            domain="config",
            ttl_seconds=60,
            wait_timeout_seconds=15.0,
            invalidate_paths=[rel_path],
        ):
            rechecked = store.read_json(rel_path, default=None)
            if isinstance(rechecked, list):
                return rechecked
            store.write_json(rel_path, seed)
    return seed


def _save_cloud_list_config(
    settings: Settings,
    data: list[dict[str, Any]],
    *,
    rel_path: str,
    local_filename: str,
    storage: Any | None = None,
) -> None:
    store = storage if storage is not None else _get_cloud_config_storage(settings)
    if store is not None:
        with store.write_lock(
            owner=f"config.save:{local_filename}",
            domain="config",
            ttl_seconds=60,
            wait_timeout_seconds=15.0,
            invalidate_paths=[rel_path],
        ):
            store.write_json(rel_path, data)
        return
    atomic_write_json(settings.config_dir / local_filename, data)


def load_dimensions(settings: Settings, *, storage: Any | None = None) -> list[dict[str, Any]]:
    return _load_cloud_list_config(
        settings,
        rel_path="config/dimensions.json",
        local_filename="dimensions.json",
        storage=storage,
    )


def save_dimensions(settings: Settings, dimensions: list[dict[str, Any]], *, storage: Any | None = None) -> None:
    _save_cloud_list_config(
        settings,
        dimensions,
        rel_path="config/dimensions.json",
        local_filename="dimensions.json",
        storage=storage,
    )


def load_watchlist(settings: Settings, *, storage: Any | None = None) -> list[dict[str, Any]]:
    return _load_cloud_list_config(
        settings,
        rel_path="config/watchlist.json",
        local_filename="watchlist.json",
        storage=storage,
    )


def save_watchlist(settings: Settings, watchlist: list[dict[str, Any]], *, storage: Any | None = None) -> None:
    _save_cloud_list_config(
        settings,
        watchlist,
        rel_path="config/watchlist.json",
        local_filename="watchlist.json",
        storage=storage,
    )


def sync_configs_to_cloud(settings: Settings, *, force_overwrite: bool = False, storage: Any | None = None) -> dict[str, Any]:
    """Ensure dynamic configs (watchlist.json, dimensions.json, and budget_policy.json if present) exist on Google Drive."""
    store = storage if storage is not None else _get_cloud_config_storage(settings)
    if store is None:
        return {"synced": False, "reason": "STORAGE_BACKEND is not gdrive"}

    synced_files: list[str] = []
    targets: list[tuple[str, Any]] = [("watchlist.json", []), ("dimensions.json", [])]
    if (settings.config_dir / "budget_policy.json").exists():
        targets.append(("budget_policy.json", {}))
    with store.write_lock(
        owner="config.sync_to_cloud",
        domain="config",
        ttl_seconds=120,
        wait_timeout_seconds=30.0,
        invalidate_paths=[f"config/{name}" for name, _ in targets],
    ):
        for name, default_val in targets:
            rel = f"config/{name}"
            local_data = read_json(settings.config_dir / name, default=default_val)
            if force_overwrite or not store.exists(rel):
                store.write_json(rel, local_data)
                synced_files.append(rel)
    return {"synced": True, "uploaded": synced_files}
