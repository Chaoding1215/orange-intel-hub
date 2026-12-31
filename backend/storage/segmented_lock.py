"""Cross-client 3-domain segmented distributed lock coordinator for Google Drive."""

from __future__ import annotations

import io
import json
import logging
import os
import random
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.storage.base import (
    DOMAIN_LOCK_PATHS,
    LockDomain,
    StorageWriteLockError,
    normalize_lock_domain,
)

if TYPE_CHECKING:
    from backend.storage.gdrive import GDriveStorageBackend

logger = logging.getLogger(__name__)


def _escape_query(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


class SegmentedDriveLockManager:
    """Manages 3 physically independent distributed lock files on Google Drive.

    Domains:
      - ``feed_archive``     -> ``feed/.lock_feed_archive.json``
      - ``config``           -> ``config/.lock_config.json``
      - ``analytics_budget`` -> ``analytics/.lock_analytics_budget.json``
    """

    def __init__(self, backend: GDriveStorageBackend) -> None:
        self._backend = backend
        self._tls = threading.local()

    def _thread_depths(self) -> dict[LockDomain, int]:
        depths: dict[LockDomain, int] | None = getattr(self._tls, "domain_depths", None)
        if depths is None:
            depths = {}
            self._tls.domain_depths = depths
        return depths

    def _thread_infos(self) -> dict[LockDomain, dict[str, Any]]:
        infos: dict[LockDomain, dict[str, Any]] | None = getattr(self._tls, "domain_infos", None)
        if infos is None:
            infos = {}
            self._tls.domain_infos = infos
        return infos

    @staticmethod
    def lock_rel_path(domain: LockDomain) -> str:
        return DOMAIN_LOCK_PATHS[domain]

    def list_lock_files_uncached(self, folder_id: str, lock_name: str) -> list[dict[str, Any]]:
        """List all lock files directly from Drive (bypassing cache) to detect concurrent writers."""
        b = self._backend
        if b.active_transport == "sdk_v3":
            esc_parent = _escape_query(folder_id)
            esc_name = _escape_query(lock_name)
            q = f"'{esc_parent}' in parents and name = '{esc_name}' and trashed = false"

            def _list() -> Any:
                return (
                    b._get_sdk_service()
                    .files()
                    .list(
                        q=q,
                        pageSize=50,
                        fields="files(id, name, createdTime, modifiedTime)",
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute()
                )

            resp = b._sdk_call_with_retry(_list, op_name=f"list_write_locks({lock_name})")
            return list(resp.get("files") or [])

        raw_items = b._run_gdrive(["readonly", "ls", folder_id, "--max", "0"], expect_json=True) or []
        return [it for it in raw_items if str(it.get("name") or "") == lock_name and it.get("id")]

    def read_lock_payload_by_id(self, file_id: str) -> dict[str, Any] | None:
        b = self._backend
        try:
            if b.active_transport == "sdk_v3":

                def _dl() -> bytes:
                    from googleapiclient.http import MediaIoBaseDownload

                    req = b._get_sdk_service().files().get_media(fileId=file_id, supportsAllDrives=True)
                    buf = io.BytesIO()
                    dl = MediaIoBaseDownload(buf, req)
                    done = False
                    while not done:
                        _, done = dl.next_chunk()
                    return buf.getvalue()

                raw = b._sdk_call_with_retry(_dl, op_name="read_write_lock")
            else:
                with tempfile.TemporaryDirectory(prefix="orange_gd_lk_") as tmpdir:
                    out_file = Path(tmpdir) / "lock.json"
                    b._run_gdrive(["readonly", "download", file_id, "--out", str(out_file)], expect_json=False)
                    raw = out_file.read_bytes()
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            logger.debug("Could not read Drive lock file %s (may have been released): %s", file_id, exc)
            return None

    def create_lock_file_raw(
        self,
        folder_id: str,
        payload: dict[str, Any],
        *,
        lock_name: str | None = None,
    ) -> str:
        b = self._backend
        target_name = lock_name or DOMAIN_LOCK_PATHS["feed_archive"].split("/")[-1]
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if b.active_transport == "sdk_v3":

            def _create() -> str:
                from googleapiclient.http import MediaIoBaseUpload

                media = MediaIoBaseUpload(io.BytesIO(raw), mimetype="application/json", resumable=False)
                created = (
                    b._get_sdk_service()
                    .files()
                    .create(
                        body={"name": target_name, "parents": [folder_id]},
                        media_body=media,
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                return str(created.get("id") or "")

            fid = b._sdk_call_with_retry(_create, op_name=f"create_write_lock({target_name})")
            if not fid:
                raise RuntimeError("Drive API returned empty file ID when creating write lock")
            return fid

        with tempfile.TemporaryDirectory(prefix="orange_gd_lkwr_") as tmpdir:
            stage = Path(tmpdir) / target_name
            stage.write_bytes(raw)
            out = b._run_gdrive(
                ["mutate", "upload", str(stage), "--parent", folder_id, "--mime-type", "application/json"],
                expect_json=False,
            )
            fid = b._extract_id_from_output(out)
            if not fid:
                locks = self.list_lock_files_uncached(folder_id, target_name)
                for item in locks:
                    p = self.read_lock_payload_by_id(str(item["id"]))
                    if p and p.get("lock_id") == payload["lock_id"]:
                        fid = str(item["id"])
                        break
            if not fid:
                raise RuntimeError(f"Failed resolving created Drive write lock ID: {out}")
            return fid

    def trash_file_by_id_quiet(self, file_id: str) -> None:
        if not file_id:
            return
        b = self._backend
        try:
            if b.active_transport == "sdk_v3":

                def _trash() -> Any:
                    return (
                        b._get_sdk_service()
                        .files()
                        .update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True)
                        .execute()
                    )

                b._sdk_call_with_retry(_trash, op_name="release_write_lock", max_retries=2)
            else:
                b._run_gdrive(["mutate", "trash", file_id], expect_json=False, max_retries=2)
        except Exception as exc:
            logger.debug("Ignoring non-fatal error releasing Drive lock %s: %s", file_id, exc)

    @contextmanager
    def acquire(
        self,
        *,
        owner: str = "app",
        domain: LockDomain = "feed_archive",
        ttl_seconds: int = 180,
        wait_timeout_seconds: float = 30.0,
        invalidate_paths: list[str] | None = None,
        clear_ids: bool = False,
    ) -> Iterator[dict[str, Any]]:
        norm_domain = normalize_lock_domain(domain)
        depths = self._thread_depths()
        infos = self._thread_infos()

        # Re-entrant per-thread within the SAME domain (other domains acquire independently)
        cur_depth = depths.get(norm_domain, 0)
        if cur_depth > 0:
            depths[norm_domain] = cur_depth + 1
            try:
                yield infos.get(
                    norm_domain,
                    {"lock_id": "reentrant", "owner": owner, "domain": norm_domain, "distributed": True},
                )
            finally:
                depths[norm_domain] = max(0, depths.get(norm_domain, 1) - 1)
            return

        lock_rel = DOMAIN_LOCK_PATHS[norm_domain]
        lock_dir, lock_name = lock_rel.rsplit("/", 1)
        runtime_tag = os.getenv("CLOUD_RUN_EXECUTION") or os.getenv("K_REVISION") or socket.gethostname()
        full_owner = f"{runtime_tag}:{os.getpid()}:{owner}"
        lock_id = uuid.uuid4().hex[:16]
        ttl = max(30, int(ttl_seconds))
        deadline = time.monotonic() + max(0.0, float(wait_timeout_seconds))

        folder_id = self._backend._resolve_folder_id(lock_dir, create=True)
        if not folder_id:
            raise RuntimeError(f"Could not resolve '{lock_dir}' folder on Google Drive for segmented lock '{norm_domain}'")

        acquired_file_id: str | None = None
        acquired_payload: dict[str, Any] = {}
        last_holder: dict[str, Any] | None = None
        attempt = 0

        while True:
            attempt += 1
            now_epoch = time.time()
            existing = self.list_lock_files_uncached(folder_id, lock_name)

            active_others: list[tuple[float, str, dict[str, Any]]] = []
            for item in existing:
                fid = str(item.get("id") or "")
                if not fid:
                    continue
                payload = self.read_lock_payload_by_id(fid)
                if payload is None:
                    continue
                exp = float(payload.get("expires_epoch") or 0.0)
                if exp > 0 and now_epoch > exp:
                    logger.warning(
                        "Reaping expired Drive %s lock %s (owner=%s, expired %.1fs ago)",
                        norm_domain,
                        fid,
                        payload.get("owner"),
                        now_epoch - exp,
                    )
                    self.trash_file_by_id_quiet(fid)
                    continue
                active_others.append((float(payload.get("acquired_epoch") or now_epoch), fid, payload))

            if active_others:
                active_others.sort(key=lambda t: (t[0], t[1]))
                last_holder = active_others[0][2]
                if time.monotonic() >= deadline:
                    raise StorageWriteLockError(
                        f"Google Drive 云端写锁 ({norm_domain}) 被其他任务占用"
                        f"（持有者: {last_holder.get('owner', 'unknown')}），请稍后重试。",
                        holder=last_holder,
                        domain=norm_domain,
                    )
                sleep_s = min(2.0, 0.25 + attempt * 0.2) + random.uniform(0.0, 0.15)
                time.sleep(sleep_s)
                continue

            now_epoch = time.time()
            candidate_payload: dict[str, Any] = {
                "lock_id": lock_id,
                "domain": norm_domain,
                "owner": full_owner,
                "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch)),
                "acquired_epoch": now_epoch,
                "expires_epoch": now_epoch + ttl,
                "ttl_seconds": ttl,
            }
            my_fid = self.create_lock_file_raw(folder_id, candidate_payload, lock_name=lock_name)

            verify_list = self.list_lock_files_uncached(folder_id, lock_name)
            contenders: list[tuple[float, str, dict[str, Any]]] = []
            for item in verify_list:
                fid = str(item.get("id") or "")
                if not fid:
                    continue
                p = candidate_payload if fid == my_fid else self.read_lock_payload_by_id(fid)
                if not p:
                    continue
                exp = float(p.get("expires_epoch") or 0.0)
                if exp > 0 and time.time() > exp:
                    self.trash_file_by_id_quiet(fid)
                    continue
                contenders.append((float(p.get("acquired_epoch") or now_epoch), fid, p))

            contenders.sort(key=lambda t: (t[0], t[1]))
            if contenders and contenders[0][1] == my_fid:
                acquired_file_id = my_fid
                acquired_payload = {**candidate_payload, "file_id": my_fid, "distributed": True}
                break

            self.trash_file_by_id_quiet(my_fid)
            if contenders:
                last_holder = contenders[0][2]
            if time.monotonic() >= deadline:
                raise StorageWriteLockError(
                    f"Google Drive 云端写锁 ({norm_domain}) 竞争超时"
                    f"（持有者: {(last_holder or {}).get('owner', 'unknown')}），请稍后重试。",
                    holder=last_holder,
                    domain=norm_domain,
                )
            time.sleep(min(1.5, 0.2 + random.uniform(0.05, 0.25)))

        # Purge stale content caches ONLY for the target paths (or full content cache if unspecified)
        self._backend.invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)
        depths[norm_domain] = 1
        infos[norm_domain] = acquired_payload
        logger.info("Acquired Drive segmented lock [%s] %s (owner=%s, ttl=%ds)", norm_domain, acquired_file_id, full_owner, ttl)
        try:
            yield acquired_payload
        finally:
            depths[norm_domain] = 0
            infos.pop(norm_domain, None)
            if acquired_file_id:
                self.trash_file_by_id_quiet(acquired_file_id)
                logger.info("Released Drive segmented lock [%s] %s (owner=%s)", norm_domain, acquired_file_id, full_owner)
