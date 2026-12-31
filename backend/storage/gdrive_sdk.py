"""Low-level Google Drive API v3 SDK transport helpers with retry and media streaming."""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from typing import Any

from backend.storage.base import FOLDER_MIME
from backend.storage.gdrive_auth import escape_drive_query_literal, extract_http_status

logger = logging.getLogger(__name__)


def sdk_call_with_retry(
    fn: Callable[[], Any],
    *,
    op_name: str = "drive_api",
    max_retries: int = 5,
    retry_base_delay: float = 1.2,
    quota_retry_base_delay: float = 6.0,
) -> Any:
    attempts = max(1, int(max_retries))
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            status = extract_http_status(exc)
            msg_lower = str(exc).lower()
            is_quota_limit = status == 429 or (
                status == 403
                and any(tok in msg_lower for tok in ("ratelimitexceeded", "userratelimitexceeded", "quota", "rate limit"))
            )
            transient = (
                status in (429, 500, 502, 503, 504)
                or is_quota_limit
                or any(tok in msg_lower for tok in ("timed out", "timeout", "connection reset", "temporarily"))
            )
            if transient and attempt + 1 < attempts:
                base = quota_retry_base_delay if is_quota_limit else retry_base_delay
                cap = 32.0 if is_quota_limit else 10.0
                wait_s = min(base * (2**attempt), cap)
                logger.warning(
                    "Drive API v3 transient error in %s (attempt %d/%d), retrying in %.2fs: %s",
                    op_name,
                    attempt + 1,
                    attempts,
                    wait_s,
                    str(exc)[:200],
                )
                if wait_s > 0:
                    time.sleep(wait_s)
                continue
            raise
    raise RuntimeError(f"Drive API v3 {op_name} exhausted retries: {last_exc}")


def sdk_find_or_create_root(get_service: Callable[[], Any], folder_name: str, call_retry: Callable[..., Any]) -> str:
    escaped = escape_drive_query_literal(folder_name)
    q = f"name = '{escaped}' and mimeType = '{FOLDER_MIME}' and trashed = false"

    def _search() -> Any:
        return (
            get_service()
            .files()
            .list(
                q=q,
                pageSize=10,
                fields="files(id, name)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )

    resp = call_retry(_search, op_name="find_root_folder")
    files = resp.get("files") or []
    if files:
        return str(files[0]["id"])

    def _create() -> Any:
        return (
            get_service()
            .files()
            .create(
                body={"name": folder_name, "mimeType": FOLDER_MIME},
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )

    created = call_retry(_create, op_name="create_root_folder")
    return str(created.get("id") or "")


def sdk_list_folder(
    get_service: Callable[[], Any],
    folder_id: str,
    rel_dir: str,
    call_retry: Callable[..., Any],
) -> list[dict[str, Any]]:
    raw_items: list[dict[str, Any]] = []
    page_token: str | None = None
    escaped_id = escape_drive_query_literal(folder_id)
    q = f"'{escaped_id}' in parents and trashed = false"
    while True:

        def _list_page(pt: str | None = page_token) -> Any:
            return (
                get_service()
                .files()
                .list(
                    q=q,
                    pageSize=1000,
                    pageToken=pt,
                    fields="nextPageToken, files(id, name, mimeType, modifiedTime)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )

        resp = call_retry(_list_page, op_name=f"list_folder({rel_dir or '/'})")
        raw_items.extend(resp.get("files") or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return raw_items


def sdk_create_subfolder(
    get_service: Callable[[], Any],
    name: str,
    parent_id: str,
    call_retry: Callable[..., Any],
) -> str:
    def _mkdir() -> Any:
        return (
            get_service()
            .files()
            .create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )

    created = call_retry(_mkdir, op_name=f"mkdir({name})")
    new_id = str(created.get("id") or "")
    if not new_id:
        raise RuntimeError(f"Drive API created folder '{name}' but returned empty id")
    return new_id


def sdk_download_file(
    get_service: Callable[[], Any],
    file_id: str,
    norm: str,
    call_retry: Callable[..., Any],
) -> bytes:
    def _download() -> bytes:
        from googleapiclient.http import MediaIoBaseDownload

        request = get_service().files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    return call_retry(_download, op_name=f"download({norm})")


def sdk_upload_file(
    get_service: Callable[[], Any],
    *,
    filename: str,
    data: bytes,
    mime_type: str,
    target_fid: str | None,
    target_parent_id: str,
    norm: str,
    call_retry: Callable[..., Any],
) -> str:
    def _upload() -> str:
        from googleapiclient.http import MediaIoBaseUpload

        media = MediaIoBaseUpload(
            io.BytesIO(data),
            mimetype=mime_type,
            resumable=len(data) > 5 * 1024 * 1024,
        )
        svc = get_service()
        if target_fid:
            svc.files().update(
                fileId=target_fid,
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            ).execute()
            return target_fid
        created = (
            svc.files()
            .create(
                body={"name": filename, "parents": [str(target_parent_id)]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        return str(created.get("id") or "")

    return call_retry(_upload, op_name=f"upload({norm})")


def sdk_trash_file(
    get_service: Callable[[], Any],
    file_id: str,
    norm: str,
    call_retry: Callable[..., Any],
) -> None:
    def _trash() -> Any:
        return (
            get_service()
            .files()
            .update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True)
            .execute()
        )

    call_retry(_trash, op_name=f"trash({norm})")
