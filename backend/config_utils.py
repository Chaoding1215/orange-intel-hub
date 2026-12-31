"""Shared configuration, path management, UTC time helpers, and compatibility re-exports."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from backend.config_io import (  # noqa: F401
    DEFAULT_TERMINOLOGY_MAP,
    TRACKING_QUERY_PARAMS,
    _get_cloud_config_storage,
    _load_cloud_list_config,
    _save_cloud_list_config,
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_npy,
    atomic_write_parquet,
    atomic_write_text,
    load_dimensions,
    load_taxonomy,
    load_watchlist,
    normalize_event_terminology,
    normalize_terminology,
    normalize_url,
    read_json,
    read_jsonl,
    save_dimensions,
    save_watchlist,
    short_hash,
    slugify,
    sync_configs_to_cloud,
    url_hash,
)

DEFAULT_BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env once on module import (does not override already-set shell variables)
load_dotenv(DEFAULT_BASE_DIR / ".env")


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
