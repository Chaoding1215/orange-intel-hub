"""Pluggable zero-DB storage abstraction: Local filesystem OR direct Google Drive (zero local archive files)."""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import random
import re
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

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
WRITE_LOCK_REL_PATH = "feed/.orange_write_lock.json"


class StorageWriteLockError(RuntimeError):
    """Raised when the distributed cross-client write lock cannot be acquired within timeout."""

    def __init__(self, message: str, *, holder: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.holder = holder or {}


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

    def invalidate_cache(self, *, clear_ids: bool = False, paths: list[str] | None = None) -> None:
        """Clear any in-memory caches before a read-modify-write cycle (no-op for uncached backends)."""
        return None

    @contextmanager
    def write_lock(
        self,
        *,
        owner: str = "app",
        ttl_seconds: int = 180,
        wait_timeout_seconds: float = 30.0,
        invalidate_paths: list[str] | None = None,
        clear_ids: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Process-local write lock + pre-write cache invalidation (overridden by GDrive for cross-client lock)."""
        self.invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)
        yield {"lock_id": "local", "owner": owner, "distributed": False}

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
# 2. Google Drive Storage Backend (Pure Python Drive API v3 SDK + OAuth2 Refresh Token)
# ---------------------------------------------------------------------------

DEFAULT_DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_SHARED_STORAGE_LOCK = threading.RLock()
_SHARED_STORAGE_CACHE: dict[tuple[str, ...], StorageBackend] = {}


def _escape_drive_query_literal(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def parse_oauth_token_payload(
    raw_json_or_dict: str | dict[str, Any],
    *,
    fallback_token_uri: str = DEFAULT_TOKEN_URI,
) -> dict[str, Any] | None:
    """Parse either standard Google authorized_user JSON or Antigravity nested token.json format."""
    if isinstance(raw_json_or_dict, str):
        text = raw_json_or_dict.strip()
        if not text:
            return None
        data = json.loads(text)
    elif isinstance(raw_json_or_dict, dict):
        data = raw_json_or_dict
    else:
        return None

    if not isinstance(data, dict):
        return None

    # Handle Antigravity gdrive plugin format: {client_id, client_secret, scopes, token: {refresh_token, access_token}}
    inner = data.get("token") if isinstance(data.get("token"), dict) else {}
    refresh_token = str(data.get("refresh_token") or inner.get("refresh_token") or "").strip()
    client_id = str(data.get("client_id") or inner.get("client_id") or "").strip()
    client_secret = str(data.get("client_secret") or inner.get("client_secret") or "").strip()
    access_token = str(
        (data.get("token") if isinstance(data.get("token"), str) else "")
        or data.get("access_token")
        or inner.get("access_token")
        or ""
    ).strip()
    token_uri = str(data.get("token_uri") or inner.get("token_uri") or fallback_token_uri).strip() or fallback_token_uri
    scopes = data.get("scopes") or inner.get("scopes") or DEFAULT_DRIVE_SCOPES
    if isinstance(scopes, str):
        scopes = [s for s in scopes.split() if s]

    if not (refresh_token and client_id and client_secret):
        return None

    return {
        "token": access_token or None,
        "refresh_token": refresh_token,
        "token_uri": token_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": list(scopes) if scopes else list(DEFAULT_DRIVE_SCOPES),
    }


def load_gdrive_oauth_credentials(
    *,
    oauth_token_json: str = "",
    oauth_token_file: str = "",
    oauth_client_id: str = "",
    oauth_client_secret: str = "",
    oauth_refresh_token: str = "",
    oauth_token_uri: str = DEFAULT_TOKEN_URI,
) -> Any | None:
    """Resolve Google OAuth2 Credentials from env vars, Secret Manager JSON/file, or local token.json."""
    try:
        from google.oauth2.credentials import Credentials
    except ImportError:
        return None

    parsed: dict[str, Any] | None = None

    # 1. Explicit split env vars
    if oauth_refresh_token and oauth_client_id and oauth_client_secret:
        parsed = {
            "token": None,
            "refresh_token": oauth_refresh_token.strip(),
            "token_uri": (oauth_token_uri or DEFAULT_TOKEN_URI).strip(),
            "client_id": oauth_client_id.strip(),
            "client_secret": oauth_client_secret.strip(),
            "scopes": list(DEFAULT_DRIVE_SCOPES),
        }

    # 2. Raw JSON string OR mounted Secret Manager file path in GDRIVE_OAUTH_TOKEN_JSON
    if parsed is None and oauth_token_json:
        raw_val = oauth_token_json.strip()
        if raw_val.startswith("{"):
            parsed = parse_oauth_token_payload(raw_val, fallback_token_uri=oauth_token_uri)
        else:
            candidate_path = Path(raw_val)
            if candidate_path.exists() and candidate_path.is_file():
                parsed = parse_oauth_token_payload(
                    candidate_path.read_text(encoding="utf-8"),
                    fallback_token_uri=oauth_token_uri,
                )

    # 3. Explicit token file path
    if parsed is None and oauth_token_file:
        tf = Path(oauth_token_file.strip())
        if tf.exists() and tf.is_file():
            parsed = parse_oauth_token_payload(tf.read_text(encoding="utf-8"), fallback_token_uri=oauth_token_uri)

    # 4. Local developer auto-discovery (~/.gemini/antigravity/plugin_data/gdrive/token.json)
    if parsed is None:
        default_local = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "gdrive" / "token.json"
        if default_local.exists() and default_local.is_file():
            try:
                parsed = parse_oauth_token_payload(
                    default_local.read_text(encoding="utf-8"),
                    fallback_token_uri=oauth_token_uri,
                )
            except Exception as exc:
                logger.warning("Failed parsing local default Drive token.json: %s", exc)

    if not parsed:
        return None

    return Credentials(
        token=parsed["token"],
        refresh_token=parsed["refresh_token"],
        token_uri=parsed["token_uri"],
        client_id=parsed["client_id"],
        client_secret=parsed["client_secret"],
        scopes=parsed["scopes"],
    )


class GDriveStorageBackend(StorageBackend):
    """Direct Google Drive storage via pure-Python Drive API v3 SDK (OAuth2 Refresh Token) or CLI fallback."""

    backend_name = "gdrive"

    def __init__(
        self,
        *,
        root_folder_id: str = "",
        root_folder_name: str = "orange-intel-hub-data",
        account: str = "",
        transport: str = "auto",
        oauth_token_json: str = "",
        oauth_token_file: str = "",
        oauth_client_id: str = "",
        oauth_client_secret: str = "",
        oauth_refresh_token: str = "",
        oauth_token_uri: str = DEFAULT_TOKEN_URI,
        credentials: Any | None = None,
        drive_service_factory: Any | None = None,
        cache_ttl_seconds: float = 30.0,
        cli_executable: str = "gdrive",
    ) -> None:
        self.root_folder_name = root_folder_name.strip() or "orange-intel-hub-data"
        self.account = account.strip()
        env_ttl = os.getenv("GDRIVE_CACHE_TTL_SECONDS", "").strip()
        self.cache_ttl = float(env_ttl) if env_ttl else cache_ttl_seconds
        self.cli_executable = cli_executable
        self._drive_service_factory = drive_service_factory

        self._lock = threading.RLock()
        self._cred_lock = threading.Lock()
        self._tls = threading.local()
        self._root_folder_id: str = root_folder_id.strip()
        # rel_dir (e.g. "archive/2026") -> Drive folder ID
        self._folder_ids: dict[str, str] = {}
        # rel_file (e.g. "feed/state.json") -> Drive file ID
        self._file_ids: dict[str, str] = {}
        # rel_dir -> (timestamp, list of child dicts)
        self._dir_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # rel_file -> (timestamp, bytes)
        self._content_cache: dict[str, tuple[float, bytes]] = {}
        self._write_lock_held_count: int = 0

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
            )

        sdk_available = False
        if self._drive_service_factory is not None:
            sdk_available = True
        elif self._credentials is not None:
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

        logger.info(
            "Initialized GDriveStorageBackend (transport=%s, root_folder_id=%s)",
            self.active_transport,
            self._root_folder_id or "<auto>",
        )

    @property
    def root_folder_id(self) -> str:
        return self._ensure_root_folder()

    # -----------------------------------------------------------------------
    # Pure Python Drive API v3 SDK Helpers (Thread-Safe + Retry)
    # -----------------------------------------------------------------------

    def _get_sdk_service(self) -> Any:
        if self._drive_service_factory is not None:
            return self._drive_service_factory()

        # Refresh OAuth2 access token if expired (serialized across threads)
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

    def _effective_cache_ttl(self) -> float:
        """Keep in-memory caches valid across an entire exclusive write lock (no other writer can mutate Drive)."""
        if self._write_lock_held_count > 0 or getattr(self._tls, "write_lock_depth", 0) > 0:
            return max(self.cache_ttl, 1800.0)
        return self.cache_ttl

    def _sdk_call_with_retry(self, fn: Any, *, op_name: str = "drive_api", max_retries: int = 5) -> Any:
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                return fn()
            except Exception as exc:
                last_exc = exc
                status = getattr(getattr(exc, "resp", None), "status", None)
                msg_lower = str(exc).lower()
                is_quota_limit = status == 429 or (
                    status == 403
                    and any(
                        tok in msg_lower
                        for tok in ("ratelimitexceeded", "userratelimitexceeded", "quota", "rate limit")
                    )
                )
                transient = (
                    status in (429, 500, 502, 503, 504)
                    or is_quota_limit
                    or any(tok in msg_lower for tok in ("timed out", "timeout", "connection reset", "temporarily"))
                )
                if transient and attempt + 1 < max_retries:
                    wait_s = min(6.0 * (2 ** attempt), 32.0) if is_quota_limit else min(1.2 * (2 ** attempt), 10.0)
                    logger.warning(
                        "Drive API v3 transient error in %s (attempt %d/%d), retrying in %.1fs: %s",
                        op_name,
                        attempt + 1,
                        max_retries,
                        wait_s,
                        str(exc)[:200],
                    )
                    time.sleep(wait_s)
                    continue
                raise
        raise RuntimeError(f"Drive API v3 {op_name} exhausted retries: {last_exc}")

    # -----------------------------------------------------------------------
    # Legacy CLI Fallback Helpers
    # -----------------------------------------------------------------------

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

    # -----------------------------------------------------------------------
    # Unified Folder & File Operations (SDK v3 primary, CLI fallback)
    # -----------------------------------------------------------------------

    def _ensure_root_folder(self) -> str:
        with self._lock:
            if self._root_folder_id:
                self._folder_ids[""] = self._root_folder_id
                return self._root_folder_id

            if self.active_transport == "sdk_v3":
                escaped = _escape_drive_query_literal(self.root_folder_name)
                q = f"name = '{escaped}' and mimeType = '{FOLDER_MIME}' and trashed = false"

                def _search() -> Any:
                    return (
                        self._get_sdk_service()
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

                resp = self._sdk_call_with_retry(_search, op_name="find_root_folder")
                files = resp.get("files") or []
                if files:
                    self._root_folder_id = str(files[0]["id"])
                    self._folder_ids[""] = self._root_folder_id
                    return self._root_folder_id

                def _create() -> Any:
                    return (
                        self._get_sdk_service()
                        .files()
                        .create(
                            body={"name": self.root_folder_name, "mimeType": FOLDER_MIME},
                            fields="id",
                            supportsAllDrives=True,
                        )
                        .execute()
                    )

                created = self._sdk_call_with_retry(_create, op_name="create_root_folder")
                fid = str(created.get("id") or "")
                if fid:
                    self._root_folder_id = fid
                    self._folder_ids[""] = fid
                    return fid
                raise RuntimeError(f"Failed to create Google Drive root folder '{self.root_folder_name}'")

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
        eff_ttl = self._effective_cache_ttl()
        if not force and rel_dir in self._dir_cache:
            ts, cached = self._dir_cache[rel_dir]
            if now - ts <= eff_ttl:
                return cached

        raw_items: list[dict[str, Any]] = []
        if self.active_transport == "sdk_v3":
            page_token: str | None = None
            escaped_id = _escape_drive_query_literal(folder_id)
            q = f"'{escaped_id}' in parents and trashed = false"
            while True:
                def _list_page(pt: str | None = page_token) -> Any:
                    return (
                        self._get_sdk_service()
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

                resp = self._sdk_call_with_retry(_list_page, op_name=f"list_folder({rel_dir or '/'})")
                raw_items.extend(resp.get("files") or [])
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        else:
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

    def _create_subfolder(self, name: str, parent_id: str) -> str:
        if self.active_transport == "sdk_v3":
            def _mkdir() -> Any:
                return (
                    self._get_sdk_service()
                    .files()
                    .create(
                        body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute()
                )

            created = self._sdk_call_with_retry(_mkdir, op_name=f"mkdir({name})")
            new_id = str(created.get("id") or "")
            if not new_id:
                raise RuntimeError(f"Drive API created folder '{name}' but returned empty id")
            return new_id

        out = self._run_gdrive(["mutate", "mkdir", name, "--parent", parent_id], expect_json=False)
        return self._extract_id_from_output(out) or ""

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
                new_id = self._create_subfolder(part, curr_id)
                if not new_id:
                    self._list_folder_by_id(curr_rel, curr_id, force=True)
                    new_id = self._folder_ids.get(next_rel) or ""
                if not new_id:
                    raise RuntimeError(f"Created folder '{part}' under {curr_id} but could not resolve ID")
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

    def invalidate_cache(self, *, clear_ids: bool = False, paths: list[str] | None = None) -> None:
        with self._lock:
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

    # -----------------------------------------------------------------------
    # Cross-Client Distributed Write Lock (Google Drive) + Pre-Write Cache Purge
    # -----------------------------------------------------------------------

    def _list_lock_files_uncached(self, feed_folder_id: str) -> list[dict[str, Any]]:
        """List all lock files directly from Drive (bypassing cache) to detect concurrent writers."""
        lock_name = WRITE_LOCK_REL_PATH.split("/")[-1]
        if self.active_transport == "sdk_v3":
            esc_parent = _escape_drive_query_literal(feed_folder_id)
            esc_name = _escape_drive_query_literal(lock_name)
            q = f"'{esc_parent}' in parents and name = '{esc_name}' and trashed = false"

            def _list() -> Any:
                return (
                    self._get_sdk_service()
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

            resp = self._sdk_call_with_retry(_list, op_name="list_write_locks")
            return list(resp.get("files") or [])

        raw_items = self._run_gdrive(["readonly", "ls", feed_folder_id, "--max", "0"], expect_json=True) or []
        return [it for it in raw_items if str(it.get("name") or "") == lock_name and it.get("id")]

    def _read_lock_payload_by_id(self, file_id: str) -> dict[str, Any] | None:
        try:
            if self.active_transport == "sdk_v3":
                def _dl() -> bytes:
                    from googleapiclient.http import MediaIoBaseDownload

                    req = self._get_sdk_service().files().get_media(fileId=file_id, supportsAllDrives=True)
                    buf = io.BytesIO()
                    dl = MediaIoBaseDownload(buf, req)
                    done = False
                    while not done:
                        _, done = dl.next_chunk()
                    return buf.getvalue()

                raw = self._sdk_call_with_retry(_dl, op_name="read_write_lock")
            else:
                with tempfile.TemporaryDirectory(prefix="orange_gd_lk_") as tmpdir:
                    out_file = Path(tmpdir) / "lock.json"
                    self._run_gdrive(["readonly", "download", file_id, "--out", str(out_file)], expect_json=False)
                    raw = out_file.read_bytes()
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            logger.debug("Could not read Drive lock file %s (may have been released): %s", file_id, exc)
            return None

    def _create_lock_file_raw(self, feed_folder_id: str, payload: dict[str, Any]) -> str:
        lock_name = WRITE_LOCK_REL_PATH.split("/")[-1]
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.active_transport == "sdk_v3":
            def _create() -> str:
                from googleapiclient.http import MediaIoBaseUpload

                media = MediaIoBaseUpload(io.BytesIO(raw), mimetype="application/json", resumable=False)
                created = (
                    self._get_sdk_service()
                    .files()
                    .create(
                        body={"name": lock_name, "parents": [feed_folder_id]},
                        media_body=media,
                        fields="id",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
                return str(created.get("id") or "")

            fid = self._sdk_call_with_retry(_create, op_name="create_write_lock")
            if not fid:
                raise RuntimeError("Drive API returned empty file ID when creating write lock")
            return fid

        with tempfile.TemporaryDirectory(prefix="orange_gd_lkwr_") as tmpdir:
            stage = Path(tmpdir) / lock_name
            stage.write_bytes(raw)
            out = self._run_gdrive(
                ["mutate", "upload", str(stage), "--parent", feed_folder_id, "--mime-type", "application/json"],
                expect_json=False,
            )
            fid = self._extract_id_from_output(out)
            if not fid:
                locks = self._list_lock_files_uncached(feed_folder_id)
                for item in locks:
                    p = self._read_lock_payload_by_id(str(item["id"]))
                    if p and p.get("lock_id") == payload["lock_id"]:
                        fid = str(item["id"])
                        break
            if not fid:
                raise RuntimeError(f"Failed resolving created Drive write lock ID: {out}")
            return fid

    def _trash_file_by_id_quiet(self, file_id: str) -> None:
        if not file_id:
            return
        try:
            if self.active_transport == "sdk_v3":
                def _trash() -> Any:
                    return (
                        self._get_sdk_service()
                        .files()
                        .update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True)
                        .execute()
                    )

                self._sdk_call_with_retry(_trash, op_name="release_write_lock", max_retries=2)
            else:
                self._run_gdrive(["mutate", "trash", file_id], expect_json=False, max_retries=2)
        except Exception as exc:
            logger.debug("Ignoring non-fatal error releasing Drive lock %s: %s", file_id, exc)

    @staticmethod
    def _is_not_found_error(exc: Exception) -> bool:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status == 404:
            return True
        msg = str(exc).lower()
        return "404" in msg or "not found" in msg or "notfound" in msg

    @contextmanager
    def write_lock(
        self,
        *,
        owner: str = "app",
        ttl_seconds: int = 180,
        wait_timeout_seconds: float = 30.0,
        invalidate_paths: list[str] | None = None,
        clear_ids: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Acquire a cross-client distributed Google Drive write lock and purge stale caches before writes.

        Protocol:
          1. Re-entrant per-thread: nested calls within the same thread reuse the active lock.
          2. Uncached scan of `feed/.orange_write_lock.json` on Drive; auto-reaps expired/crashed locks.
          3. Creates a unique lock file and runs deterministic winner arbitration `(acquired_epoch, file_id)`
             to handle Google Drive's duplicate-filename concurrency safely.
          4. Immediately executes `invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)` upon acquisition
             so read-modify-write operations start from fresh Drive state while preserving warm folder/file ID maps
             (with automatic 404 self-healing if another client replaced a file ID).
        """
        depth = int(getattr(self._tls, "write_lock_depth", 0))
        if depth > 0:
            self._tls.write_lock_depth = depth + 1
            try:
                yield getattr(self._tls, "write_lock_info", {"lock_id": "reentrant", "owner": owner, "distributed": True})
            finally:
                self._tls.write_lock_depth = max(0, int(getattr(self._tls, "write_lock_depth", 1)) - 1)
            return

        runtime_tag = os.getenv("CLOUD_RUN_EXECUTION") or os.getenv("K_REVISION") or socket.gethostname()
        full_owner = f"{runtime_tag}:{os.getpid()}:{owner}"
        lock_id = uuid.uuid4().hex[:16]
        ttl = max(30, int(ttl_seconds))
        deadline = time.monotonic() + max(0.0, float(wait_timeout_seconds))

        feed_folder_id = self._resolve_folder_id("feed", create=True)
        if not feed_folder_id:
            raise RuntimeError("Could not resolve 'feed' folder on Google Drive for distributed write lock")

        acquired_file_id: str | None = None
        acquired_payload: dict[str, Any] = {}
        last_holder: dict[str, Any] | None = None
        attempt = 0

        while True:
            attempt += 1
            now_epoch = time.time()
            existing = self._list_lock_files_uncached(feed_folder_id)

            active_others: list[tuple[float, str, dict[str, Any]]] = []
            for item in existing:
                fid = str(item.get("id") or "")
                if not fid:
                    continue
                payload = self._read_lock_payload_by_id(fid)
                if payload is None:
                    continue
                exp = float(payload.get("expires_epoch") or 0.0)
                if exp > 0 and now_epoch > exp:
                    logger.warning(
                        "Reaping expired Drive write lock %s (owner=%s, expired %.1fs ago)",
                        fid,
                        payload.get("owner"),
                        now_epoch - exp,
                    )
                    self._trash_file_by_id_quiet(fid)
                    continue
                active_others.append((float(payload.get("acquired_epoch") or now_epoch), fid, payload))

            if active_others:
                active_others.sort(key=lambda t: (t[0], t[1]))
                last_holder = active_others[0][2]
                if time.monotonic() >= deadline:
                    raise StorageWriteLockError(
                        f"Google Drive 云端写锁被其他任务占用（持有者: {last_holder.get('owner', 'unknown')}），请稍后重试。",
                        holder=last_holder,
                    )
                sleep_s = min(2.0, 0.35 + attempt * 0.25) + random.uniform(0.0, 0.2)
                time.sleep(sleep_s)
                continue

            # No active lock observed -> create our unique lock file, then verify winner via uncached list
            now_epoch = time.time()
            candidate_payload = {
                "lock_id": lock_id,
                "owner": full_owner,
                "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch)),
                "acquired_epoch": now_epoch,
                "expires_epoch": now_epoch + ttl,
                "ttl_seconds": ttl,
            }
            my_fid = self._create_lock_file_raw(feed_folder_id, candidate_payload)

            verify_list = self._list_lock_files_uncached(feed_folder_id)
            contenders: list[tuple[float, str, dict[str, Any]]] = []
            for item in verify_list:
                fid = str(item.get("id") or "")
                if not fid:
                    continue
                p = candidate_payload if fid == my_fid else self._read_lock_payload_by_id(fid)
                if not p:
                    continue
                exp = float(p.get("expires_epoch") or 0.0)
                if exp > 0 and time.time() > exp:
                    self._trash_file_by_id_quiet(fid)
                    continue
                contenders.append((float(p.get("acquired_epoch") or now_epoch), fid, p))

            contenders.sort(key=lambda t: (t[0], t[1]))
            if contenders and contenders[0][1] == my_fid:
                acquired_file_id = my_fid
                acquired_payload = {**candidate_payload, "file_id": my_fid, "distributed": True}
                break

            # Lost concurrent tie-breaker -> clean up our lock file immediately and retry
            self._trash_file_by_id_quiet(my_fid)
            if contenders:
                last_holder = contenders[0][2]
            if time.monotonic() >= deadline:
                raise StorageWriteLockError(
                    f"Google Drive 云端写锁竞争超时（持有者: {(last_holder or {}).get('owner', 'unknown')}），请稍后重试。",
                    holder=last_holder,
                )
            time.sleep(min(1.5, 0.25 + random.uniform(0.05, 0.35)))

        # CRITICAL: Purge stale content caches BEFORE any read-modify-write executes inside this lock.
        # Keep folder/file ID maps warm by default (404 self-heal handles replaced IDs) to cut Drive list RTTs.
        self.invalidate_cache(clear_ids=clear_ids, paths=invalidate_paths)
        with self._lock:
            self._write_lock_held_count += 1
        self._tls.write_lock_depth = 1
        self._tls.write_lock_info = acquired_payload
        logger.info("Acquired Google Drive write lock %s (owner=%s, ttl=%ds)", acquired_file_id, full_owner, ttl)
        try:
            yield acquired_payload
        finally:
            self._tls.write_lock_depth = 0
            self._tls.write_lock_info = None
            with self._lock:
                self._write_lock_held_count = max(0, self._write_lock_held_count - 1)
            if acquired_file_id:
                self._trash_file_by_id_quiet(acquired_file_id)
                logger.info("Released Google Drive write lock %s (owner=%s)", acquired_file_id, full_owner)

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
        eff_ttl = self._effective_cache_ttl()
        with self._lock:
            cached = self._content_cache.get(norm)
            if cached and (now - cached[0]) <= eff_ttl:
                return cached[1]
            was_cached_id = norm in self._file_ids

        fid = self._resolve_file_id(norm)
        if not fid:
            return None

        def _download_fid(target_fid: str) -> bytes:
            if self.active_transport == "sdk_v3":
                def _download() -> bytes:
                    from googleapiclient.http import MediaIoBaseDownload

                    request = self._get_sdk_service().files().get_media(fileId=target_fid, supportsAllDrives=True)
                    buf = io.BytesIO()
                    downloader = MediaIoBaseDownload(buf, request)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk()
                    return buf.getvalue()

                return self._sdk_call_with_retry(_download, op_name=f"download({norm})")

            # Download via ephemeral OS temp dir (destroyed immediately; ZERO files written in workspace!)
            with tempfile.TemporaryDirectory(prefix="orange_gd_rd_") as tmpdir:
                out_file = Path(tmpdir) / "payload.bin"
                self._run_gdrive(["readonly", "download", target_fid, "--out", str(out_file)], expect_json=False)
                return out_file.read_bytes()

        try:
            data = _download_fid(fid)
        except Exception as exc:
            if was_cached_id and self._is_not_found_error(exc):
                logger.info("Cached Drive file ID %s for '%s' returned 404; re-resolving once", fid, norm)
                self.invalidate_cache(clear_ids=True, paths=[norm])
                fid = self._resolve_file_id(norm)
                if not fid:
                    return None
                data = _download_fid(fid)
            else:
                raise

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
            was_cached_id = norm in self._file_ids
            parent_id = self._resolve_folder_id(parent_dir, create=True)
            existing_fid = self._resolve_file_id(norm)

            if self.active_transport == "sdk_v3":
                def _do_upload(target_fid: str | None, target_parent_id: str) -> str:
                    def _upload() -> str:
                        from googleapiclient.http import MediaIoBaseUpload

                        media = MediaIoBaseUpload(
                            io.BytesIO(data),
                            mimetype=mt,
                            resumable=len(data) > 5 * 1024 * 1024,
                        )
                        svc = self._get_sdk_service()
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

                    return self._sdk_call_with_retry(_upload, op_name=f"upload({norm})")

                try:
                    fid = _do_upload(existing_fid, str(parent_id))
                except Exception as exc:
                    if was_cached_id and existing_fid and self._is_not_found_error(exc):
                        logger.info("Cached Drive file ID %s for '%s' returned 404 on write; re-resolving once", existing_fid, norm)
                        self._file_ids.pop(norm, None)
                        self._dir_cache.pop(parent_dir, None)
                        parent_id = self._resolve_folder_id(parent_dir, create=True)
                        existing_fid = self._resolve_file_id(norm)
                        fid = _do_upload(existing_fid, str(parent_id))
                    else:
                        raise

                if not fid:
                    raise RuntimeError(f"Drive API v3 uploaded '{norm}' but returned empty id")
            else:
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
                _, entries_c = self._dir_cache[parent_dir]
                entries_c = [e for e in entries_c if e["name"] != filename]
                entries_c.append({"name": filename, "is_dir": False, "id": fid, "mimeType": mt})
                self._dir_cache[parent_dir] = (time.monotonic(), entries_c)

            self._content_cache[norm] = (time.monotonic(), data)
            logger.debug("GDrive (%s) wrote %s (file_id=%s, %d bytes)", self.active_transport, norm, fid, len(data))

        return to_canonical_data_path(norm)

    def delete(self, rel_path: str) -> bool:
        norm = normalize_rel_data_path(rel_path)
        with self._lock:
            fid = self._resolve_file_id(norm)
            if not fid:
                return False
            if self.active_transport == "sdk_v3":
                def _trash() -> Any:
                    return (
                        self._get_sdk_service()
                        .files()
                        .update(fileId=fid, body={"trashed": True}, supportsAllDrives=True)
                        .execute()
                    )

                self._sdk_call_with_retry(_trash, op_name=f"trash({norm})")
            else:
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
            "transport": self.active_transport,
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
            transport=settings.gdrive_transport,
            oauth_token_json=settings.gdrive_oauth_token_json,
            oauth_token_file=settings.gdrive_oauth_token_file,
            oauth_client_id=settings.gdrive_oauth_client_id,
            oauth_client_secret=settings.gdrive_oauth_client_secret,
            oauth_refresh_token=settings.gdrive_oauth_refresh_token,
            oauth_token_uri=settings.gdrive_oauth_token_uri,
        )
    return LocalStorageBackend(settings.data_dir)


def get_shared_storage_backend(settings: Settings) -> StorageBackend:
    """Return a process-wide cached StorageBackend so ArchiveEngine & cloud config share warm caches."""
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
