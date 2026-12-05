"""Pluggable zero-DB storage abstraction: Local filesystem OR direct Google Drive (zero local archive files)."""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from backend.config_utils import (
    Settings,
    atomic_write_json,
    atomic_write_jsonl,
    atomic_write_npy,
    atomic_write_parquet,
    atomic_write_text,
)

logger = logging.getLogger(__name__)

FOLDER_MIME = "application/vnd.google-apps.folder"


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
    if lower.endswith(".parquet"):
        return "application/octet-stream"
    if lower.endswith(".npy"):
        return "application/octet-stream"
    mt, _ = mimetypes.guess_type(rel_path)
    return mt or "application/octet-stream"


class StorageBackend(ABC):
    """Abstract storage layer used by ArchiveEngine, RetrievalClusterEngine, Collector, and App."""

    backend_name: str = "abstract"

    @abstractmethod
    def exists(self, rel_path: str) -> bool:
        ...

    @abstractmethod
    def read_bytes(self, rel_path: str) -> bytes | None:
        ...

    @abstractmethod
    def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str:
        ...

    @abstractmethod
    def delete(self, rel_path: str) -> bool:
        ...

    @abstractmethod
    def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]:
        ...

    def describe(self) -> dict[str, Any]:
        return {"backend": self.backend_name}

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

    def write_json(self, rel_path: str, data: Any, indent: int = 2) -> str:
        serialized = json.dumps(data, ensure_ascii=False, indent=indent)
        # Verify valid JSON before uploading/writing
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
        # Verify every line parses cleanly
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
        # Verify shape round-trip in RAM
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
        # Verify row count round-trip in RAM
        pf = pq.ParquetFile(pa.BufferReader(payload))
        if pf.metadata.num_rows != table.num_rows:
            raise ValueError("parquet verification row count mismatch")
        return self.write_bytes(rel_path, payload, mime_type="application/octet-stream")

    def list_archive_months(self) -> list[str]:
        """List YYYY-MM folders under archive/<YYYY>/<YYYY-MM> containing events.jsonl (newest first)."""
        months: list[str] = []
        years = self.list_dir("archive")
        for y_item in years:
            if not y_item.get("is_dir") or not re.match(r"^\d{4}$", y_item["name"]):
                continue
            y_name = y_item["name"]
            for m_item in self.list_dir(f"archive/{y_name}"):
                m_name = m_item["name"]
                if m_item.get("is_dir") and re.match(r"^\d{4}-\d{2}$", m_name):
                    if self.exists(f"archive/{y_name}/{m_name}/events.jsonl"):
                        months.append(m_name)
        return sorted(set(months), reverse=True)


# ---------------------------------------------------------------------------
# 1. Local Filesystem Storage Backend (Atomic .tmp + os.replace)
# ---------------------------------------------------------------------------


class LocalStorageBackend(StorageBackend):
    backend_name = "local"

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _full_path(self, rel_path: str) -> Path:
        norm = normalize_rel_data_path(rel_path)
        return self.data_dir / norm if norm else self.data_dir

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
        tmp_path = fp.with_name(f"{fp.name}.{os.getpid()}.tmp")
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

    def write_json(self, rel_path: str, data: Any, indent: int = 2) -> str:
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


# ---------------------------------------------------------------------------
# 2. Google Drive Storage Backend (Zero Local Workspace Files!)
# ---------------------------------------------------------------------------


class GDriveStorageBackend(StorageBackend):
    """Direct Google Drive storage using authenticated `gdrive` plugin CLI (zero local `data/` writes)."""

    backend_name = "gdrive"

    def __init__(
        self,
        *,
        root_folder_id: str = "",
        root_folder_name: str = "orange-intel-hub-data",
        account: str = "",
        cache_ttl_seconds: float = 120.0,
        cli_executable: str = "gdrive",
    ) -> None:
        self.root_folder_name = root_folder_name.strip() or "orange-intel-hub-data"
        self.account = account.strip()
        self.cache_ttl = cache_ttl_seconds
        self.cli_executable = cli_executable

        self._lock = threading.RLock()
        self._root_folder_id: str = root_folder_id.strip()
        # rel_dir (e.g. "archive/2026") -> Drive folder ID
        self._folder_ids: dict[str, str] = {}
        # rel_file (e.g. "feed/state.json") -> Drive file ID
        self._file_ids: dict[str, str] = {}
        # rel_dir -> (timestamp, list of child dicts)
        self._dir_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # rel_file -> (timestamp, bytes)
        self._content_cache: dict[str, tuple[float, bytes]] = {}

        if self._root_folder_id:
            self._folder_ids[""] = self._root_folder_id

    @property
    def root_folder_id(self) -> str:
        return self._ensure_root_folder()

    def _run_gdrive(self, args: list[str], *, expect_json: bool = False, max_retries: int = 4) -> Any:
        cmd = [self.cli_executable, *args]
        if expect_json and "--json" not in cmd:
            cmd.append("--json")
        env = os.environ.copy()
        if self.account:
            env["AGY_ACCOUNT"] = self.account

        last_err = ""
        for attempt in range(max_retries):
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=90,
            )
            if proc.returncode == 0:
                if not expect_json:
                    return proc.stdout
                raw = proc.stdout.strip()
                if not raw:
                    return None
                return json.loads(raw)

            combined = f"{proc.stdout}\n{proc.stderr}".strip()
            last_err = combined
            transient = any(
                tok in combined.lower()
                for tok in ("ratelimitexceeded", "rate_limit_exceeded", "user_rate_limit", "429", "503", "500", "timeout")
            )
            if transient and attempt + 1 < max_retries:
                wait_s = min(1.5 * (2 ** attempt), 10.0)
                logger.warning("gdrive transient error (attempt %d/%d), retrying in %.1fs: %s", attempt + 1, max_retries, wait_s, combined[:200])
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"gdrive command failed ({' '.join(args[:3])}): {combined[:500]}")
        raise RuntimeError(f"gdrive command exhausted retries: {last_err[:500]}")

    @staticmethod
    def _extract_id_from_output(output: Any) -> str | None:
        if isinstance(output, dict) and output.get("id"):
            return str(output["id"])
        text = str(output or "").strip()
        if not text:
            return None
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict) and parsed.get("id"):
                    return str(parsed["id"])
            except json.JSONDecodeError:
                pass
        for pat in (
            r'"id"\s*:\s*"([A-Za-z0-9_-]{15,})"',
            r"(?:/folders/|/d/)([A-Za-z0-9_-]{15,})",
            r"\bID\s*[:=]\s*([A-Za-z0-9_-]{15,})",
            r"\(([A-Za-z0-9_-]{20,})\)",
        ):
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                return m.group(1)
        return None

    def _ensure_root_folder(self) -> str:
        with self._lock:
            if self._root_folder_id:
                self._folder_ids[""] = self._root_folder_id
                return self._root_folder_id

            found = self._run_gdrive(
                ["readonly", "search", "--name-exact", self.root_folder_name, "--type", "folder"],
                expect_json=True,
            )
            if isinstance(found, list) and found:
                self._root_folder_id = str(found[0]["id"])
                self._folder_ids[""] = self._root_folder_id
                return self._root_folder_id

            out = self._run_gdrive(["mutate", "mkdir", self.root_folder_name], expect_json=False)
            fid = self._extract_id_from_output(out)
            if not fid:
                found2 = self._run_gdrive(
                    ["readonly", "search", "--name-exact", self.root_folder_name, "--type", "folder"],
                    expect_json=True,
                )
                if isinstance(found2, list) and found2:
                    fid = str(found2[0]["id"])
            if fid:
                self._root_folder_id = fid
                self._folder_ids[""] = fid
                return fid
            raise RuntimeError(f"Failed to create Google Drive root folder '{self.root_folder_name}': {out}")

    def _list_folder_by_id(self, rel_dir: str, folder_id: str, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and rel_dir in self._dir_cache:
            ts, cached = self._dir_cache[rel_dir]
            if now - ts <= self.cache_ttl:
                return cached

        raw_items = self._run_gdrive(["readonly", "ls", folder_id, "--max", "0"], expect_json=True) or []
        entries: list[dict[str, Any]] = []
        for it in raw_items:
            name = str(it.get("name") or "")
            fid = str(it.get("id") or "")
            if not name or not fid:
                continue
            is_dir = it.get("mimeType") == FOLDER_MIME
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            if is_dir:
                self._folder_ids[child_rel] = fid
            else:
                self._file_ids[child_rel] = fid
            entries.append(
                {
                    "name": name,
                    "is_dir": is_dir,
                    "id": fid,
                    "mimeType": it.get("mimeType"),
                    "modifiedTime": it.get("modifiedTime"),
                }
            )
        self._dir_cache[rel_dir] = (now, entries)
        return entries

    def _resolve_folder_id(self, rel_dir: str, *, create: bool = False) -> str | None:
        norm = normalize_rel_data_path(rel_dir)
        with self._lock:
            root_id = self._ensure_root_folder()
            if not norm:
                return root_id
            if norm in self._folder_ids:
                return self._folder_ids[norm]

            parts = norm.split("/")
            curr_rel = ""
            curr_id = root_id
            for part in parts:
                next_rel = f"{curr_rel}/{part}" if curr_rel else part
                if next_rel in self._folder_ids:
                    curr_rel = next_rel
                    curr_id = self._folder_ids[next_rel]
                    continue
                # List current directory to check if subfolder already exists
                self._list_folder_by_id(curr_rel, curr_id)
                if next_rel in self._folder_ids:
                    curr_rel = next_rel
                    curr_id = self._folder_ids[next_rel]
                    continue
                if not create:
                    return None
                out = self._run_gdrive(
                    ["mutate", "mkdir", part, "--parent", curr_id],
                    expect_json=False,
                )
                new_id = self._extract_id_from_output(out)
                if not new_id:
                    self._list_folder_by_id(curr_rel, curr_id, force=True)
                    new_id = self._folder_ids.get(next_rel)
                if not new_id:
                    raise RuntimeError(f"Created folder '{part}' under {curr_id} but could not resolve ID: {out}")
                self._folder_ids[next_rel] = new_id
                self._dir_cache.pop(curr_rel, None)
                curr_rel = next_rel
                curr_id = new_id
            return curr_id

    def _resolve_file_id(self, rel_path: str) -> str | None:
        norm = normalize_rel_data_path(rel_path)
        if not norm:
            return None
        with self._lock:
            if norm in self._file_ids:
                return self._file_ids[norm]
            parent_dir = "/".join(norm.split("/")[:-1])
            parent_id = self._resolve_folder_id(parent_dir, create=False)
            if not parent_id:
                return None
            self._list_folder_by_id(parent_dir, parent_id)
            return self._file_ids.get(norm)

    def invalidate_cache(self) -> None:
        with self._lock:
            self._dir_cache.clear()
            self._content_cache.clear()

    def exists(self, rel_path: str) -> bool:
        norm = normalize_rel_data_path(rel_path)
        if not norm:
            return True
        if norm in self._file_ids or norm in self._folder_ids:
            return True
        return self._resolve_file_id(norm) is not None or self._resolve_folder_id(norm, create=False) is not None

    def read_bytes(self, rel_path: str) -> bytes | None:
        norm = normalize_rel_data_path(rel_path)
        now = time.monotonic()
        with self._lock:
            cached = self._content_cache.get(norm)
            if cached and (now - cached[0]) <= self.cache_ttl:
                return cached[1]

        fid = self._resolve_file_id(norm)
        if not fid:
            return None

        # Download via ephemeral OS temp dir (destroyed immediately; ZERO files written in workspace!)
        with tempfile.TemporaryDirectory(prefix="orange_gd_rd_") as tmpdir:
            out_file = Path(tmpdir) / "payload.bin"
            self._run_gdrive(["readonly", "download", fid, "--out", str(out_file)], expect_json=False)
            data = out_file.read_bytes()

        with self._lock:
            self._content_cache[norm] = (time.monotonic(), data)
        return data

    def write_bytes(self, rel_path: str, data: bytes, mime_type: str | None = None) -> str:
        norm = normalize_rel_data_path(rel_path)
        parts = norm.split("/")
        filename = parts[-1]
        parent_dir = "/".join(parts[:-1])
        mt = mime_type or _guess_mime_type(norm)

        with self._lock:
            parent_id = self._resolve_folder_id(parent_dir, create=True)
            existing_fid = self._resolve_file_id(norm)

            # Ephemeral OS temp file strictly wiped on exit; NEVER writes into project data/!
            with tempfile.TemporaryDirectory(prefix="orange_gd_wr_") as tmpdir:
                stage_file = Path(tmpdir) / filename
                stage_file.write_bytes(data)

                if existing_fid:
                    self._run_gdrive(
                        ["mutate", "update", existing_fid, str(stage_file), "--mime-type", mt],
                        expect_json=False,
                    )
                    fid = existing_fid
                else:
                    out = self._run_gdrive(
                        ["mutate", "upload", str(stage_file), "--parent", str(parent_id), "--mime-type", mt],
                        expect_json=False,
                    )
                    fid = self._extract_id_from_output(out)
                    if not fid:
                        self._list_folder_by_id(parent_dir, str(parent_id), force=True)
                        fid = self._file_ids.get(norm)
                    if not fid:
                        raise RuntimeError(f"Uploaded '{norm}' but could not resolve Drive file ID: {out}")
                    self._file_ids[norm] = fid
                    if parent_dir in self._dir_cache:
                        ts_c, entries_c = self._dir_cache[parent_dir]
                        entries_c = [e for e in entries_c if e["name"] != filename]
                        entries_c.append({"name": filename, "is_dir": False, "id": fid, "mimeType": mt})
                        self._dir_cache[parent_dir] = (time.monotonic(), entries_c)

            self._content_cache[norm] = (time.monotonic(), data)
            logger.debug("GDrive wrote %s (file_id=%s, %d bytes)", norm, fid, len(data))

        return to_canonical_data_path(norm)

    def delete(self, rel_path: str) -> bool:
        norm = normalize_rel_data_path(rel_path)
        with self._lock:
            fid = self._resolve_file_id(norm)
            if not fid:
                return False
            self._run_gdrive(["mutate", "trash", fid], expect_json=False)
            self._file_ids.pop(norm, None)
            self._content_cache.pop(norm, None)
            parent_dir = "/".join(norm.split("/")[:-1])
            self._dir_cache.pop(parent_dir, None)
            return True

    def list_dir(self, rel_dir: str = "") -> list[dict[str, Any]]:
        norm = normalize_rel_data_path(rel_dir)
        with self._lock:
            folder_id = self._resolve_folder_id(norm, create=False)
            if not folder_id:
                return []
            return list(self._list_folder_by_id(norm, folder_id))

    def describe(self) -> dict[str, Any]:
        fid = self._root_folder_id
        return {
            "backend": "gdrive",
            "root_folder_name": self.root_folder_name,
            "root_folder_id": fid,
            "web_url": f"https://drive.google.com/drive/folders/{fid}" if fid else None,
        }


def build_storage_backend(settings: Settings) -> StorageBackend:
    """Factory creating LocalStorageBackend or GDriveStorageBackend from Settings."""
    mode = (settings.storage_backend or "local").strip().lower()
    if mode == "gdrive":
        return GDriveStorageBackend(
            root_folder_id=settings.gdrive_root_folder_id,
            root_folder_name=settings.gdrive_root_folder_name,
            account=settings.gdrive_account,
        )
    return LocalStorageBackend(settings.data_dir)
