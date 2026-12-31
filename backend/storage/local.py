"""Local filesystem StorageBackend with atomic .tmp + os.replace writes and domain-segmented locks."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa

from backend.config_utils import (
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_npy,
    atomic_write_parquet,
    atomic_write_text,
)
from backend.storage.base import (
    VALID_LOCK_DOMAINS,
    LockDomain,
    StorageBackend,
    StorageWriteLockError,
    normalize_lock_domain,
    normalize_rel_data_path,
    to_canonical_data_path,
)


class LocalStorageBackend(StorageBackend):
    """Atomic local filesystem backend with per-domain re-entrant thread locks."""

    backend_name = "local"

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._domain_locks: dict[LockDomain, threading.RLock] = {
            domain: threading.RLock() for domain in VALID_LOCK_DOMAINS
        }
        self._meta_lock = threading.Lock()
        self._domain_holders: dict[LockDomain, dict[str, Any]] = {}

    def _full_path(self, rel_path: str) -> Path:
        norm = normalize_rel_data_path(rel_path)
        return self.data_dir / norm if norm else self.data_dir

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
        norm_domain = normalize_lock_domain(domain)
        lock = self._domain_locks[norm_domain]
        timeout = max(0.0, float(wait_timeout_seconds))
        acquired = lock.acquire(timeout=timeout)
        if not acquired:
            with self._meta_lock:
                holder = dict(self._domain_holders.get(norm_domain) or {})
            raise StorageWriteLockError(
                f"Local write lock for domain '{norm_domain}' is busy (holder={holder.get('owner', 'unknown')}).",
                holder=holder,
                domain=norm_domain,
            )

        info = {
            "lock_id": f"local:{norm_domain}:{threading.get_ident()}",
            "owner": owner,
            "domain": norm_domain,
            "ttl_seconds": int(ttl_seconds),
            "acquired_epoch": time.time(),
            "distributed": False,
        }
        with self._meta_lock:
            prev_holder = self._domain_holders.get(norm_domain)
            self._domain_holders[norm_domain] = info
        try:
            self.invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)
            yield info
        finally:
            with self._meta_lock:
                if prev_holder is not None:
                    self._domain_holders[norm_domain] = prev_holder
                else:
                    self._domain_holders.pop(norm_domain, None)
            lock.release()

    def exists(self, rel_path: str) -> bool:
        return self._full_path(rel_path).exists()

    def read_bytes(self, rel_path: str) -> bytes | None:
        fp = self._full_path(rel_path)
        if not fp.exists() or fp.is_dir():
            return None
        return fp.read_bytes()

    def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str:
        fp = self._full_path(rel_path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = fp.with_name(f"{fp.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, fp)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return to_canonical_data_path(rel_path)

    def write_text(self, rel_path: str, text: str) -> str:
        atomic_write_text(self._full_path(rel_path), text)
        return to_canonical_data_path(rel_path)

    def write_json(self, rel_path: str, data: Any, indent: int | None = 2) -> str:
        atomic_write_json(self._full_path(rel_path), data, indent=indent)
        return to_canonical_data_path(rel_path)

    def write_jsonl(self, rel_path: str, records: list[dict[str, Any]]) -> str:
        atomic_write_jsonl(self._full_path(rel_path), records)
        return to_canonical_data_path(rel_path)

    def write_npy(self, rel_path: str, array: np.ndarray) -> str:
        atomic_write_npy(self._full_path(rel_path), array)
        return to_canonical_data_path(rel_path)

    def write_parquet(self, rel_path: str, table: pa.Table) -> str:
        atomic_write_parquet(self._full_path(rel_path), table)
        return to_canonical_data_path(rel_path)

    def delete(self, rel_path: str) -> bool:
        fp = self._full_path(rel_path)
        if fp.exists() and fp.is_file():
            fp.unlink(missing_ok=True)
            return True
        return False

    def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]:
        fp = self._full_path(rel_dir)
        if not fp.exists() or not fp.is_dir():
            return []
        return [
            {"name": child.name, "is_dir": child.is_dir(), "id": child.as_posix()}
            for child in sorted(fp.iterdir(), key=lambda c: c.name)
        ]

    def describe(self) -> dict[str, Any]:
        return {"backend": "local", "data_dir": self.data_dir.as_posix()}
