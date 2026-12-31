"""Direct Google Drive StorageBackend (Drive API v3 SDK + OAuth2 refresh + fine-grained locking)."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from backend.storage.base import (
    FOLDER_MIME,
    LockDomain,
    StorageBackend,
    StorageReadError,
    _guess_mime_type,
    normalize_rel_data_path,
    to_canonical_data_path,
)
from backend.storage.gdrive_auth import (
    DEFAULT_DRIVE_SCOPES,
    DEFAULT_TOKEN_URI,
    cli_download_file,
    cli_upload_file,
    extract_http_status,
    extract_id_from_cli_output,
    is_not_found_error,
    load_gdrive_oauth_credentials,
    parse_oauth_token_payload,
    run_gdrive_cli,
)
from backend.storage.gdrive_sdk import (
    sdk_call_with_retry,
    sdk_create_subfolder,
    sdk_download_file,
    sdk_find_or_create_root,
    sdk_list_folder,
    sdk_trash_file,
    sdk_upload_file,
)
from backend.storage.segmented_lock import SegmentedDriveLockManager

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_DRIVE_SCOPES",
    "DEFAULT_TOKEN_URI",
    "GDriveStorageBackend",
    "load_gdrive_oauth_credentials",
    "parse_oauth_token_payload",
]


class GDriveStorageBackend(StorageBackend):
    """Direct Google Drive storage via pure-Python Drive API v3 SDK (OAuth2) or CLI fallback."""

    backend_name = "gdrive"

    def __init__(
        self,
        *,
        root_folder_id: str = "",
        root_folder_name: str = "orange-intel-hub-data-staging",
        account: str = "",
        transport: str = "auto",
        oauth_token_json: str = "",
        oauth_token_file: str = "",
        oauth_client_id: str = "",
        oauth_client_secret: str = "",
        oauth_refresh_token: str = "",
        oauth_token_uri: str = DEFAULT_TOKEN_URI,
        allow_local_plugin_fallback: bool | None = None,
        credentials: Any | None = None,
        drive_service_factory: Any | None = None,
        cache_ttl_seconds: float = 30.0,
        cli_executable: str = "gdrive",
        retry_max_attempts: int = 5,
        retry_base_delay: float = 1.2,
        quota_retry_base_delay: float = 6.0,
    ) -> None:
        self.root_folder_name = root_folder_name.strip() or "orange-intel-hub-data-staging"
        self.account = account.strip()
        env_ttl = os.getenv("GDRIVE_CACHE_TTL_SECONDS", "").strip()
        self.cache_ttl = float(env_ttl) if env_ttl else float(cache_ttl_seconds)
        self.cli_executable = cli_executable
        self._drive_service_factory = drive_service_factory
        self._retry_max_attempts = max(1, int(retry_max_attempts))
        self._retry_base_delay = max(0.0, float(retry_base_delay))
        self._quota_retry_base_delay = max(0.0, float(quota_retry_base_delay))

        # Fine-grained locks: _cache_lock guards ONLY in-memory dicts (never network I/O)
        self._cache_lock = threading.RLock()
        self._cred_lock = threading.Lock()
        self._tls = threading.local()

        self._root_folder_id: str = root_folder_id.strip()
        self._folder_ids: dict[str, str] = {}
        self._file_ids: dict[str, str] = {}
        self._dir_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._content_cache: dict[str, tuple[float, bytes]] = {}
        if self._root_folder_id:
            self._folder_ids[""] = self._root_folder_id

        req_transport = (transport or "auto").strip().lower()
        self._credentials = credentials
        if self._credentials is None and self._drive_service_factory is None and req_transport in ("auto", "sdk"):
            self._credentials = load_gdrive_oauth_credentials(
                oauth_token_json=oauth_token_json,
                oauth_token_file=oauth_token_file,
                oauth_client_id=oauth_client_id,
                oauth_client_secret=oauth_client_secret,
                oauth_refresh_token=oauth_refresh_token,
                oauth_token_uri=oauth_token_uri,
                allow_local_plugin_fallback=allow_local_plugin_fallback,
            )

        sdk_available = self._drive_service_factory is not None
        if not sdk_available and self._credentials is not None:
            try:
                import googleapiclient.discovery  # noqa: F401

                sdk_available = True
            except ImportError:
                sdk_available = False

        if req_transport == "cli":
            self.active_transport = "cli"
        elif req_transport == "sdk":
            if not sdk_available:
                raise RuntimeError(
                    "GDRIVE_TRANSPORT=sdk requires google-api-python-client + OAuth2 Refresh Token credentials "
                    "(GDRIVE_OAUTH_TOKEN_JSON or GDRIVE_OAUTH_CLIENT_ID/SECRET/REFRESH_TOKEN)."
                )
            self.active_transport = "sdk_v3"
        else:
            self.active_transport = "sdk_v3" if sdk_available else "cli"

        self._lock_manager = SegmentedDriveLockManager(self)
        logger.info(
            "Initialized GDriveStorageBackend (transport=%s, root_folder_id=%s)",
            self.active_transport,
            self._root_folder_id or "<auto>",
        )

    @property
    def root_folder_id(self) -> str:
        return self._ensure_root_folder()

    def _get_sdk_service(self) -> Any:
        if self._drive_service_factory is not None:
            return self._drive_service_factory()

        with self._cred_lock:
            if self._credentials is None:
                raise RuntimeError("Google Drive OAuth2 credentials are not configured.")
            if not self._credentials.valid or self._credentials.expired:
                from google.auth.transport.requests import Request as GoogleAuthRequest

                self._credentials.refresh(GoogleAuthRequest())

        svc = getattr(self._tls, "drive_service", None)
        if svc is None:
            from googleapiclient.discovery import build

            svc = build("drive", "v3", credentials=self._credentials, cache_discovery=False)
            self._tls.drive_service = svc
        return svc

    def _sdk_call_with_retry(self, fn: Any, *, op_name: str = "drive_api", max_retries: int | None = None) -> Any:
        return sdk_call_with_retry(
            fn,
            op_name=op_name,
            max_retries=max_retries if max_retries is not None else self._retry_max_attempts,
            retry_base_delay=self._retry_base_delay,
            quota_retry_base_delay=self._quota_retry_base_delay,
        )

    def _run_gdrive(self, args: list[str], *, expect_json: bool = False, max_retries: int = 4) -> Any:
        return run_gdrive_cli(
            self.cli_executable, args, account=self.account, expect_json=expect_json,
            max_retries=max_retries, retry_base_delay=self._retry_base_delay,
        )

    @staticmethod
    def _extract_id_from_output(output: Any) -> str | None:
        return extract_id_from_cli_output(output)

    @staticmethod
    def _is_not_found_error(exc: Exception) -> bool:
        return is_not_found_error(exc)

    def _ensure_root_folder(self) -> str:
        with self._cache_lock:
            if self._root_folder_id:
                self._folder_ids[""] = self._root_folder_id
                return self._root_folder_id

        if self.active_transport == "sdk_v3":
            fid = sdk_find_or_create_root(self._get_sdk_service, self.root_folder_name, self._sdk_call_with_retry)
        else:
            found = self._run_gdrive(["readonly", "search", "--name-exact", self.root_folder_name, "--type", "folder"], expect_json=True)
            fid = str(found[0]["id"]) if (isinstance(found, list) and found) else (
                extract_id_from_cli_output(self._run_gdrive(["mutate", "mkdir", self.root_folder_name])) or ""
            )
        if not fid:
            raise RuntimeError(f"Failed to resolve or create Google Drive root folder '{self.root_folder_name}'")

        with self._cache_lock:
            self._root_folder_id = fid
            self._folder_ids[""] = fid
        return fid

    def _list_folder_by_id(self, rel_dir: str, folder_id: str, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force:
            with self._cache_lock:
                cached = self._dir_cache.get(rel_dir)
                if cached is not None and (now - cached[0]) <= self.cache_ttl:
                    return list(cached[1])

        raw_items = (
            sdk_list_folder(self._get_sdk_service, folder_id, rel_dir, self._sdk_call_with_retry)
            if self.active_transport == "sdk_v3"
            else (self._run_gdrive(["readonly", "ls", folder_id, "--max", "0"], expect_json=True) or [])
        )
        entries: list[dict[str, Any]] = []
        discovered_folders: dict[str, str] = {}
        discovered_files: dict[str, str] = {}
        for it in raw_items:
            name, fid = str(it.get("name") or ""), str(it.get("id") or "")
            if not name or not fid:
                continue
            is_dir = it.get("mimeType") == FOLDER_MIME
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            (discovered_folders if is_dir else discovered_files)[child_rel] = fid
            entries.append(
                {"name": name, "is_dir": is_dir, "id": fid, "mimeType": it.get("mimeType"), "modifiedTime": it.get("modifiedTime")}
            )

        with self._cache_lock:
            self._folder_ids.update(discovered_folders)
            self._file_ids.update(discovered_files)
            self._dir_cache[rel_dir] = (time.monotonic(), entries)
        return list(entries)

    def _create_subfolder(self, name: str, parent_id: str) -> str:
        if self.active_transport == "sdk_v3":
            return sdk_create_subfolder(self._get_sdk_service, name, parent_id, self._sdk_call_with_retry)
        return extract_id_from_cli_output(self._run_gdrive(["mutate", "mkdir", name, "--parent", parent_id])) or ""

    def _resolve_folder_id(self, rel_dir: str, *, create: bool = False) -> str | None:
        norm = normalize_rel_data_path(rel_dir)
        root_id = self._ensure_root_folder()
        if not norm:
            return root_id
        with self._cache_lock:
            cached = self._folder_ids.get(norm)
        if cached:
            return cached

        curr_rel = ""
        curr_id = root_id
        for part in norm.split("/"):
            next_rel = f"{curr_rel}/{part}" if curr_rel else part
            with self._cache_lock:
                next_id = self._folder_ids.get(next_rel)
            if next_id:
                curr_rel, curr_id = next_rel, next_id
                continue

            self._list_folder_by_id(curr_rel, curr_id)
            with self._cache_lock:
                next_id = self._folder_ids.get(next_rel)
            if next_id:
                curr_rel, curr_id = next_rel, next_id
                continue
            if not create:
                return None

            new_id = self._create_subfolder(part, curr_id)
            if not new_id:
                self._list_folder_by_id(curr_rel, curr_id, force=True)
                with self._cache_lock:
                    new_id = self._folder_ids.get(next_rel) or ""
            if not new_id:
                raise RuntimeError(f"Created folder '{part}' under {curr_id} but could not resolve ID")
            with self._cache_lock:
                self._folder_ids[next_rel] = new_id
                self._dir_cache.pop(curr_rel, None)
            curr_rel, curr_id = next_rel, new_id
        return curr_id

    def _resolve_file_id(self, rel_path: str) -> str | None:
        norm = normalize_rel_data_path(rel_path)
        if not norm:
            return None
        with self._cache_lock:
            cached = self._file_ids.get(norm)
        if cached:
            return cached

        parent_dir = "/".join(norm.split("/")[:-1])
        parent_id = self._resolve_folder_id(parent_dir, create=False)
        if not parent_id:
            return None
        self._list_folder_by_id(parent_dir, parent_id)
        with self._cache_lock:
            return self._file_ids.get(norm)

    def invalidate_cache(self, *, clear_ids: bool = False, paths: list[str] | None = None) -> None:
        with self._cache_lock:
            if paths:
                for p in paths:
                    norm = normalize_rel_data_path(p)
                    if not norm:
                        continue
                    self._content_cache.pop(norm, None)
                    if clear_ids:
                        self._file_ids.pop(norm, None)
                        parent_dir = "/".join(norm.split("/")[:-1])
                        self._dir_cache.pop(parent_dir, None)
                return

            self._dir_cache.clear()
            self._content_cache.clear()
            if clear_ids:
                self._file_ids.clear()
                root_id = self._root_folder_id
                self._folder_ids.clear()
                if root_id:
                    self._folder_ids[""] = root_id

    def _create_lock_file_raw(
        self,
        folder_id: str,
        payload: dict[str, Any],
        *,
        lock_name: str | None = None,
    ) -> str:
        return self._lock_manager.create_lock_file_raw(folder_id, payload, lock_name=lock_name)

    @contextmanager
    def write_lock(
        self,
        *,
        owner: str = "app",
        domain: LockDomain = "feed_archive",
        ttl_seconds: int = 180,
        wait_timeout_seconds: float = 30.0,
        invalidate_paths: list[str] | None = None,
        clear_ids: bool = False,
    ) -> Iterator[dict[str, Any]]:
        with self._lock_manager.acquire(
            owner=owner,
            domain=domain,
            ttl_seconds=ttl_seconds,
            wait_timeout_seconds=wait_timeout_seconds,
            invalidate_paths=invalidate_paths,
            clear_ids=clear_ids,
        ) as info:
            yield info

    def exists(self, rel_path: str) -> bool:
        norm = normalize_rel_data_path(rel_path)
        if not norm:
            return True
        with self._cache_lock:
            if norm in self._file_ids or norm in self._folder_ids:
                return True
        try:
            return self._resolve_file_id(norm) is not None or self._resolve_folder_id(norm, create=False) is not None
        except StorageReadError:
            raise
        except Exception as exc:
            raise StorageReadError(
                f"Drive exists() failed for '{norm}': {exc}",
                rel_path=norm,
                status_code=extract_http_status(exc),
                cause=exc,
            ) from exc

    def _download_fid(self, target_fid: str, norm: str) -> bytes:
        if self.active_transport == "sdk_v3":
            return sdk_download_file(self._get_sdk_service, target_fid, norm, self._sdk_call_with_retry)
        return cli_download_file(self._run_gdrive, target_fid)

    def read_bytes(self, rel_path: str) -> bytes | None:
        norm = normalize_rel_data_path(rel_path)
        now = time.monotonic()
        with self._cache_lock:
            cached = self._content_cache.get(norm)
            if cached is not None and (now - cached[0]) <= self.cache_ttl:
                return cached[1]
            was_cached_id = norm in self._file_ids

        try:
            fid = self._resolve_file_id(norm)
        except Exception as exc:
            if is_not_found_error(exc):
                return None
            raise StorageReadError(
                f"Drive metadata lookup failed for '{norm}': {exc}",
                rel_path=norm,
                status_code=extract_http_status(exc),
                cause=exc,
            ) from exc

        if not fid:
            return None

        try:
            data = self._download_fid(fid, norm)
        except Exception as exc:
            if is_not_found_error(exc):
                if was_cached_id:
                    logger.info("Cached Drive file ID %s for '%s' returned 404; re-resolving once", fid, norm)
                    self.invalidate_cache(clear_ids=True, paths=[norm])
                    try:
                        fid = self._resolve_file_id(norm)
                        if not fid:
                            return None
                        data = self._download_fid(fid, norm)
                    except Exception as retry_exc:
                        if is_not_found_error(retry_exc):
                            return None
                        raise StorageReadError(
                            f"Drive read retry failed for '{norm}': {retry_exc}",
                            rel_path=norm,
                            status_code=extract_http_status(retry_exc),
                            cause=retry_exc,
                        ) from retry_exc
                else:
                    return None
            else:
                raise StorageReadError(
                    f"Drive download failed for '{norm}': {exc}",
                    rel_path=norm,
                    status_code=extract_http_status(exc),
                    cause=exc,
                ) from exc

        with self._cache_lock:
            self._content_cache[norm] = (time.monotonic(), data)
        return data

    def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str:
        norm = normalize_rel_data_path(rel_path)
        parts = norm.split("/")
        filename = parts[-1]
        parent_dir = "/".join(parts[:-1])
        mt = mime_type or _guess_mime_type(norm)

        with self._cache_lock:
            was_cached_id = norm in self._file_ids

        parent_id = self._resolve_folder_id(parent_dir, create=True)
        existing_fid = self._resolve_file_id(norm)

        if self.active_transport == "sdk_v3":
            def _sdk_upload(target_fid: str | None, target_parent_id: str) -> str:
                return sdk_upload_file(
                    self._get_sdk_service, filename=filename, data=data, mime_type=mt,
                    target_fid=target_fid, target_parent_id=target_parent_id, norm=norm,
                    call_retry=self._sdk_call_with_retry,
                )

            try:
                fid = _sdk_upload(existing_fid, str(parent_id))
            except Exception as exc:
                if was_cached_id and existing_fid and is_not_found_error(exc):
                    logger.info("Cached Drive file ID %s for '%s' returned 404 on write; re-resolving once", existing_fid, norm)
                    self.invalidate_cache(clear_ids=True, paths=[norm])
                    parent_id = self._resolve_folder_id(parent_dir, create=True)
                    existing_fid = self._resolve_file_id(norm)
                    fid = _sdk_upload(existing_fid, str(parent_id))
                else:
                    raise
            if not fid:
                raise RuntimeError(f"Drive API v3 uploaded '{norm}' but returned empty id")
        else:
            fid, out = cli_upload_file(
                self._run_gdrive, filename=filename, data=data, mime_type=mt,
                existing_fid=existing_fid, parent_id=str(parent_id),
            )
            if not fid:
                self._list_folder_by_id(parent_dir, str(parent_id), force=True)
                with self._cache_lock:
                    fid = self._file_ids.get(norm)
            if not fid:
                raise RuntimeError(f"Uploaded '{norm}' but could not resolve Drive file ID: {out}")

        with self._cache_lock:
            self._file_ids[norm] = fid
            if parent_dir in self._dir_cache:
                _, entries_c = self._dir_cache[parent_dir]
                updated_entries = [e for e in entries_c if e["name"] != filename]
                updated_entries.append({"name": filename, "is_dir": False, "id": fid, "mimeType": mt})
                self._dir_cache[parent_dir] = (time.monotonic(), updated_entries)
            self._content_cache[norm] = (time.monotonic(), data)

        return to_canonical_data_path(norm)

    def delete(self, rel_path: str) -> bool:
        norm = normalize_rel_data_path(rel_path)
        fid = self._resolve_file_id(norm)
        if not fid:
            return False
        if self.active_transport == "sdk_v3":
            sdk_trash_file(self._get_sdk_service, fid, norm, self._sdk_call_with_retry)
        else:
            self._run_gdrive(["mutate", "trash", fid])

        with self._cache_lock:
            self._file_ids.pop(norm, None)
            self._content_cache.pop(norm, None)
            parent_dir = "/".join(norm.split("/")[:-1])
            self._dir_cache.pop(parent_dir, None)
        return True

    def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]:
        norm = normalize_rel_data_path(rel_dir)
        try:
            folder_id = self._resolve_folder_id(norm, create=False)
            if not folder_id:
                return []
            return list(self._list_folder_by_id(norm, folder_id))
        except Exception as exc:
            if is_not_found_error(exc):
                return []
            raise StorageReadError(
                f"Drive list_dir failed for '{norm}': {exc}",
                rel_path=norm,
                status_code=extract_http_status(exc),
                cause=exc,
            ) from exc

    def describe(self) -> dict[str, Any]:
        fid = self._root_folder_id
        return {
            "backend": "gdrive",
            "transport": self.active_transport,
            "root_folder_name": self.root_folder_name,
            "root_folder_id": fid,
            "web_url": f"https://drive.google.com/drive/folders/{fid}" if fid else None,
        }
