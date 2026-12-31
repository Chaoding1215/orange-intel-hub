"""Abstract zero-DB StorageBackend interface, typed helpers, path utilities, and storage exceptions."""

from __future__ import annotations

import io
import json
import mimetypes
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

FOLDER_MIME = "application/vnd.google-apps.folder"

LockDomain = Literal["feed_archive", "config", "analytics_budget"]
VALID_LOCK_DOMAINS: tuple[LockDomain, ...] = ("feed_archive", "config", "analytics_budget")

DOMAIN_LOCK_PATHS: dict[LockDomain, str] = {
    "feed_archive": "feed/.lock_feed_archive.json",
    "config": "config/.lock_config.json",
    "analytics_budget": "analytics/.lock_analytics_budget.json",
}
WRITE_LOCK_REL_PATH = DOMAIN_LOCK_PATHS["feed_archive"]


class StorageReadError(RuntimeError):
    """Raised when a storage read fails due to transport/auth/rate-limit errors (NOT 404)."""

    def __init__(
        self,
        message: str,
        *,
        rel_path: str = "",
        status_code: int | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.rel_path = rel_path
        self.status_code = status_code
        self.cause = cause


class StorageWriteLockError(RuntimeError):
    """Raised when a segmented distributed or local write lock cannot be acquired within timeout."""

    def __init__(self, message: str, *, holder: dict[str, Any] | None = None, domain: str = "feed_archive") -> None:
        super().__init__(message)
        self.holder = holder or {}
        self.domain = domain


def normalize_lock_domain(domain: str | None) -> LockDomain:
    val = (domain or "feed_archive").strip().lower()
    if val == "feed_archive":
        return "feed_archive"
    if val == "config":
        return "config"
    if val == "analytics_budget":
        return "analytics_budget"
    raise ValueError(f"Invalid storage lock domain '{domain}'; expected one of {VALID_LOCK_DOMAINS}")


def normalize_rel_data_path(rel_path: str) -> str:
    """Normalize a logical path relative to data/ (e.g. 'data/feed/state.json' -> 'feed/state.json')."""
    p = str(rel_path or "").replace("\\", "/").strip().lstrip("/")
    if p.startswith("data/"):
        p = p[5:]
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if ".." in parts:
        raise ValueError(f"Invalid relative storage path: {rel_path}")
    return "/".join(parts)


def to_canonical_data_path(rel_path: str) -> str:
    norm = normalize_rel_data_path(rel_path)
    return f"data/{norm}" if norm else "data"


def _guess_mime_type(rel_path: str) -> str:
    lower = rel_path.lower()
    if lower.endswith(".json"):
        return "application/json"
    if lower.endswith(".jsonl"):
        return "application/x-ndjson"
    if lower.endswith(".md"):
        return "text/markdown"
    if lower.endswith(".parquet") or lower.endswith(".npy"):
        return "application/octet-stream"
    mt, _ = mimetypes.guess_type(rel_path)
    return mt or "application/octet-stream"


class StorageBackend(ABC):
    """Abstract storage layer used by ArchiveEngine, RetrievalClusterEngine, Collector, BudgetManager, and App."""

    backend_name: str = "abstract"

    @abstractmethod
    def exists(self, rel_path: str) -> bool: ...

    @abstractmethod
    def read_bytes(self, rel_path: str) -> bytes | None: ...

    @abstractmethod
    def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str: ...

    @abstractmethod
    def delete(self, rel_path: str) -> bool: ...

    @abstractmethod
    def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]: ...

    def describe(self) -> dict[str, Any]:
        return {"backend": self.backend_name}

    def invalidate_cache(self, *, clear_ids: bool = False, paths: list[str] | None = None) -> None:
        """Clear any in-memory caches before a read-modify-write cycle (no-op for uncached backends)."""
        return None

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
        """Process-local or distributed segmented write lock + pre-write cache invalidation."""
        norm_domain = normalize_lock_domain(domain)
        self.invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)
        yield {"lock_id": f"local:{norm_domain}", "owner": owner, "domain": norm_domain, "distributed": False}

    # --- High-level typed helpers (with pre-write integrity verification in RAM) ---

    def read_text(self, rel_path: str) -> str | None:
        raw = self.read_bytes(rel_path)
        return raw.decode("utf-8", errors="replace") if raw is not None else None

    def write_text(self, rel_path: str, text: str) -> str:
        return self.write_bytes(rel_path, text.encode("utf-8"), mime_type=_guess_mime_type(rel_path))

    def read_json(self, rel_path: str, default: Any = None) -> Any:
        raw = self.read_text(rel_path)
        if raw is None or not raw.strip():
            return default
        return json.loads(raw)

    def write_json(self, rel_path: str, data: Any, indent: int | None = 2) -> str:
        serialized = json.dumps(data, ensure_ascii=False, indent=indent)
        json.loads(serialized)
        return self.write_bytes(rel_path, serialized.encode("utf-8"), mime_type="application/json")

    def read_jsonl(self, rel_path: str) -> list[dict[str, Any]]:
        raw = self.read_text(rel_path)
        if not raw:
            return []
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def write_jsonl(self, rel_path: str, records: list[dict[str, Any]]) -> str:
        lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
        body = ("\n".join(lines) + "\n") if lines else ""
        for ln in lines:
            json.loads(ln)
        return self.write_bytes(rel_path, body.encode("utf-8"), mime_type="application/x-ndjson")

    def read_npy(self, rel_path: str) -> np.ndarray | None:
        raw = self.read_bytes(rel_path)
        if raw is None:
            return None
        return np.load(io.BytesIO(raw), allow_pickle=False)

    def write_npy(self, rel_path: str, array: np.ndarray) -> str:
        buf = io.BytesIO()
        np.save(buf, array)
        payload = buf.getvalue()
        loaded = np.load(io.BytesIO(payload), allow_pickle=False)
        if loaded.shape != array.shape:
            raise ValueError(f"npy verification shape mismatch: {loaded.shape} != {array.shape}")
        return self.write_bytes(rel_path, payload, mime_type="application/octet-stream")

    def read_parquet(self, rel_path: str) -> pa.Table | None:
        raw = self.read_bytes(rel_path)
        if raw is None:
            return None
        return pq.read_table(pa.BufferReader(raw))

    def write_parquet(self, rel_path: str, table: pa.Table) -> str:
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink)
        payload = sink.getvalue().to_pybytes()
        pf = pq.ParquetFile(pa.BufferReader(payload))
        if pf.metadata.num_rows != table.num_rows:
            raise ValueError("parquet verification row count mismatch")
        return self.write_bytes(rel_path, payload, mime_type="application/octet-stream")

    def list_archive_months(self) -> list[str]:
        """List YYYY-MM folders under archive/<YYYY>/<YYYY-MM> containing events.jsonl (newest first)."""
        months: list[str] = []
        years = self.list_dir("archive")
        for y_item in years:
            if not y_item.get("is_dir") or not re.match(r"^\d{4}$", str(y_item.get("name") or "")):
                continue
            y_name = str(y_item["name"])
            for m_item in self.list_dir(f"archive/{y_name}"):
                m_name = str(m_item.get("name") or "")
                if m_item.get("is_dir") and re.match(r"^\d{4}-\d{2}$", m_name):
                    if self.exists(f"archive/{y_name}/{m_name}/events.jsonl"):
                        months.append(m_name)
        return sorted(set(months), reverse=True)
