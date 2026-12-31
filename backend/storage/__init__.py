"""Zero-DB storage package exporting Local/GDrive backends, segmented locks, batch writer, and factory."""

from __future__ import annotations

import threading

from backend.config_utils import Settings
from backend.storage.base import (
    DOMAIN_LOCK_PATHS,
    FOLDER_MIME,
    VALID_LOCK_DOMAINS,
    WRITE_LOCK_REL_PATH,
    LockDomain,
    StorageBackend,
    StorageReadError,
    StorageWriteLockError,
    _guess_mime_type,
    normalize_lock_domain,
    normalize_rel_data_path,
    to_canonical_data_path,
)
from backend.storage.batch_writer import ArchiveBatchWriter, BatchCommitStats
from backend.storage.gdrive import (
    DEFAULT_DRIVE_SCOPES,
    DEFAULT_TOKEN_URI,
    GDriveStorageBackend,
    load_gdrive_oauth_credentials,
    parse_oauth_token_payload,
)
from backend.storage.local import LocalStorageBackend
from backend.storage.segmented_lock import SegmentedDriveLockManager

_SHARED_STORAGE_LOCK = threading.RLock()
_SHARED_STORAGE_CACHE: dict[tuple[str, ...], StorageBackend] = {}


def build_storage_backend(settings: Settings) -> StorageBackend:
    """Factory creating LocalStorageBackend or GDriveStorageBackend from Settings."""
    mode = (settings.storage_backend or "local").strip().lower()
    if mode == "gdrive":
        return GDriveStorageBackend(
            root_folder_id=settings.gdrive_root_folder_id,
            root_folder_name=settings.gdrive_root_folder_name,
            account=settings.gdrive_account,
            transport=settings.gdrive_transport,
            oauth_token_json=settings.gdrive_oauth_token_json,
            oauth_token_file=settings.gdrive_oauth_token_file,
            oauth_client_id=settings.gdrive_oauth_client_id,
            oauth_client_secret=settings.gdrive_oauth_client_secret,
            oauth_refresh_token=settings.gdrive_oauth_refresh_token,
            oauth_token_uri=settings.gdrive_oauth_token_uri,
            allow_local_plugin_fallback=settings.allow_local_plugin_gdrive_token,
        )
    return LocalStorageBackend(settings.data_dir)


def get_shared_storage_backend(settings: Settings) -> StorageBackend:
    """Return a process-wide cached StorageBackend so ArchiveEngine, BudgetManager, and configs share caches."""
    key = (
        (settings.storage_backend or "local").strip().lower(),
        str(settings.base_dir),
        settings.gdrive_root_folder_id,
        settings.gdrive_root_folder_name,
        settings.gdrive_transport,
        settings.gdrive_account,
    )
    with _SHARED_STORAGE_LOCK:
        cached = _SHARED_STORAGE_CACHE.get(key)
        if cached is not None:
            return cached
        backend = build_storage_backend(settings)
        _SHARED_STORAGE_CACHE[key] = backend
        return backend


def reset_shared_storage_cache() -> None:
    with _SHARED_STORAGE_LOCK:
        _SHARED_STORAGE_CACHE.clear()


__all__ = [
    "ArchiveBatchWriter",
    "BatchCommitStats",
    "DEFAULT_DRIVE_SCOPES",
    "DEFAULT_TOKEN_URI",
    "DOMAIN_LOCK_PATHS",
    "FOLDER_MIME",
    "GDriveStorageBackend",
    "LocalStorageBackend",
    "LockDomain",
    "SegmentedDriveLockManager",
    "StorageBackend",
    "StorageReadError",
    "StorageWriteLockError",
    "VALID_LOCK_DOMAINS",
    "WRITE_LOCK_REL_PATH",
    "_SHARED_STORAGE_CACHE",
    "_SHARED_STORAGE_LOCK",
    "_guess_mime_type",
    "build_storage_backend",
    "get_shared_storage_backend",
    "load_gdrive_oauth_credentials",
    "normalize_lock_domain",
    "normalize_rel_data_path",
    "parse_oauth_token_payload",
    "reset_shared_storage_cache",
    "to_canonical_data_path",
]
