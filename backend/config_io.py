"""Atomic local file I/O, URL/terminology normalization, and cloud list-config persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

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

DEFAULT_TERMINOLOGY_MAP: dict[str, str] = {
    "Orange Business Services": "Orange Business",
    "Orange Middle East and Africa": "OMEA",
    "Orange MEA": "OMEA",
    "MASORANGE": "Orange España",
    "MasOrange": "Orange España",
    "OBS": "Orange Business",
}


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
    tmp_path = path.with_name(f"{path.stem}.{os.getpid()}.tmp.npy")
    try:
        with open(tmp_path, "wb") as f:
            np.save(f, array)
            f.flush()
            os.fsync(f.fileno())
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


def normalize_terminology(text: str, terminology_map: dict[str, str] | None = None) -> str:
    """Strictly enforce Orange terminology normalization without corrupting substrings."""
    if not text:
        return text
    mapping = terminology_map or DEFAULT_TERMINOLOGY_MAP
    result = text
    for old, new in sorted(mapping.items(), key=lambda kv: len(kv[0]), reverse=True):
        if old.isascii() and old.replace(" ", "").isalnum():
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


def _get_cloud_config_storage(settings: Any) -> Any | None:
    """Return shared Google Drive StorageBackend when STORAGE_BACKEND=gdrive, else None."""
    if (settings.storage_backend or "local").strip().lower() != "gdrive":
        return None
    from backend.storage import get_shared_storage_backend

    return get_shared_storage_backend(settings)


def load_taxonomy(settings: Any) -> dict[str, Any]:
    return read_json(settings.config_dir / "orange_taxonomy.json", default={})


def _normalize_cloud_config_storage(settings: Any, storage: Any | None) -> Any | None:
    """Treat LocalStorageBackend (`backend_name == 'local'`) as None so local mode always uses `settings.config_dir`."""
    if storage is not None:
        if getattr(storage, "backend_name", None) == "local":
            return None
        return storage
    return _get_cloud_config_storage(settings)


def _load_cloud_list_config(
    settings: Any,
    *,
    rel_path: str,
    local_filename: str,
    storage: Any | None = None,
) -> list[dict[str, Any]]:
    """Load a list config from cloud storage without ever swallowing StorageReadError to overwrite remote data."""
    store = _normalize_cloud_config_storage(settings, storage)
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
    settings: Any,
    data: list[dict[str, Any]],
    *,
    rel_path: str,
    local_filename: str,
    storage: Any | None = None,
) -> None:
    store = _normalize_cloud_config_storage(settings, storage)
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


def load_dimensions(settings: Any, *, storage: Any | None = None) -> list[dict[str, Any]]:
    return _load_cloud_list_config(
        settings,
        rel_path="config/dimensions.json",
        local_filename="dimensions.json",
        storage=storage,
    )


def save_dimensions(settings: Any, dimensions: list[dict[str, Any]], *, storage: Any | None = None) -> None:
    _save_cloud_list_config(
        settings,
        dimensions,
        rel_path="config/dimensions.json",
        local_filename="dimensions.json",
        storage=storage,
    )


def load_watchlist(settings: Any, *, storage: Any | None = None) -> list[dict[str, Any]]:
    return _load_cloud_list_config(
        settings,
        rel_path="config/watchlist.json",
        local_filename="watchlist.json",
        storage=storage,
    )


def save_watchlist(settings: Any, watchlist: list[dict[str, Any]], *, storage: Any | None = None) -> None:
    _save_cloud_list_config(
        settings,
        watchlist,
        rel_path="config/watchlist.json",
        local_filename="watchlist.json",
        storage=storage,
    )


def sync_configs_to_cloud(settings: Any, *, force_overwrite: bool = False, storage: Any | None = None) -> dict[str, Any]:
    """Ensure dynamic configs (watchlist.json, dimensions.json, and budget_policy.json if present) exist on Google Drive."""
    store = _normalize_cloud_config_storage(settings, storage)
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
