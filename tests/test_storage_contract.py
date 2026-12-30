"""Symmetric Local + FakeDrive storage contract tests, segmented locks, BatchWriter, and RMW fault-safety."""

from __future__ import annotations

import io
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from backend.budget_manager import BudgetManager, CostSession
from backend.config_utils import (
    Settings,
    load_dimensions,
    load_settings,
    load_watchlist,
    save_dimensions,
    save_watchlist,
)
from backend.storage import (
    FOLDER_MIME,
    ArchiveBatchWriter,
    GDriveStorageBackend,
    LocalStorageBackend,
    StorageBackend,
    StorageReadError,
    StorageWriteLockError,
    load_gdrive_oauth_credentials,
    reset_shared_storage_cache,
)


class _FakeHttpResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class _FakeDriveHttpError(RuntimeError):
    def __init__(self, status: int, message: str = "Simulated Drive error") -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.resp = _FakeHttpResponse(status)


class ContractFakeDriveServer:
    """In-memory Google Drive API v3 simulator with upload counting and HTTP error injection."""

    def __init__(self, root_id: str = "root_contract") -> None:
        self._lock = threading.RLock()
        self.root_id = root_id
        self.seq = 0
        self.items: dict[str, dict[str, Any]] = {
            root_id: {
                "id": root_id,
                "name": "orange-intel-hub-data-staging",
                "mimeType": FOLDER_MIME,
                "parents": [],
                "trashed": False,
                "data": b"",
            }
        }
        self.upload_counts: dict[str, int] = {}
        self.fail_read_status: int | None = None
        self.fail_list_status: int | None = None
        self.upload_delay_seconds: float = 0.0
        self.upload_started = threading.Event()
        self.allow_upload_finish = threading.Event()
        self.allow_upload_finish.set()

    def _next_id(self, prefix: str = "id") -> str:
        with self._lock:
            self.seq += 1
            return f"{prefix}_{self.seq:05d}"

    def make_service(self) -> Any:
        server = self

        class _Exec:
            def __init__(self, fn: Any) -> None:
                self._fn = fn

            def execute(self) -> Any:
                return self._fn()

        class _MediaReq:
            def __init__(self, file_id: str) -> None:
                self._file_id = file_id

            def execute(self) -> bytes:
                with server._lock:
                    if server.fail_read_status is not None:
                        raise _FakeDriveHttpError(server.fail_read_status, "injected read fault")
                    item = server.items.get(self._file_id)
                    if not item or item.get("trashed"):
                        raise _FakeDriveHttpError(404, f"File not found: {self._file_id}")
                    return bytes(item.get("data") or b"")

        class _FilesAPI:
            def list(self, **kwargs: Any) -> _Exec:
                def _run() -> dict[str, Any]:
                    with server._lock:
                        if server.fail_list_status is not None:
                            raise _FakeDriveHttpError(server.fail_list_status, "injected list fault")
                        q = str(kwargs.get("q") or "")
                        m_parent = re.search(r"'([^']+)' in parents", q)
                        m_name = re.search(r"name = '([^']+)'", q)
                        m_mime = re.search(r"mimeType = '([^']+)'", q)
                        out: list[dict[str, Any]] = []
                        for it in server.items.values():
                            if it.get("trashed"):
                                continue
                            if m_parent and m_parent.group(1) not in (it.get("parents") or []):
                                continue
                            if m_name and it.get("name") != m_name.group(1):
                                continue
                            if m_mime and it.get("mimeType") != m_mime.group(1):
                                continue
                            out.append(
                                {
                                    "id": it["id"],
                                    "name": it["name"],
                                    "mimeType": it["mimeType"],
                                    "modifiedTime": "2026-12-30T10:00:00Z",
                                }
                            )
                        return {"files": out}

                return _Exec(_run)

            def create(self, **kwargs: Any) -> _Exec:
                def _run() -> dict[str, Any]:
                    body = kwargs.get("body") or {}
                    media = kwargs.get("media_body")
                    raw = b""
                    if media is not None:
                        fd = getattr(media, "_fd", None)
                        if fd is not None:
                            fd.seek(0)
                            raw = fd.read()
                    name = str(body.get("name") or "")
                    mime = str(body.get("mimeType") or "application/octet-stream")
                    if mime != FOLDER_MIME and not name.startswith(".lock_"):
                        server.upload_started.set()
                        server.allow_upload_finish.wait(timeout=5.0)
                        if server.upload_delay_seconds > 0:
                            time.sleep(server.upload_delay_seconds)
                    with server._lock:
                        fid = server._next_id("dir" if mime == FOLDER_MIME else "file")
                        server.items[fid] = {
                            "id": fid,
                            "name": name,
                            "mimeType": mime,
                            "parents": list(body.get("parents") or []),
                            "trashed": False,
                            "data": raw,
                        }
                        if mime != FOLDER_MIME:
                            server.upload_counts[name] = server.upload_counts.get(name, 0) + 1
                        return {"id": fid}

                return _Exec(_run)

            def update(self, **kwargs: Any) -> _Exec:
                def _run() -> dict[str, Any]:
                    fid = str(kwargs.get("fileId") or "")
                    body = kwargs.get("body") or {}
                    media = kwargs.get("media_body")
                    raw: bytes | None = None
                    if media is not None:
                        fd = getattr(media, "_fd", None)
                        if fd is not None:
                            fd.seek(0)
                            raw = fd.read()
                        server.upload_started.set()
                        server.allow_upload_finish.wait(timeout=5.0)
                        if server.upload_delay_seconds > 0:
                            time.sleep(server.upload_delay_seconds)
                    with server._lock:
                        item = server.items.get(fid)
                        if not item or item.get("trashed"):
                            raise _FakeDriveHttpError(404, f"File not found: {fid}")
                        if body.get("trashed") is True:
                            item["trashed"] = True
                        if raw is not None:
                            item["data"] = raw
                            name = str(item.get("name") or "")
                            server.upload_counts[name] = server.upload_counts.get(name, 0) + 1
                        return {"id": fid}

                return _Exec(_run)

            def get_media(self, **kwargs: Any) -> _MediaReq:
                return _MediaReq(str(kwargs.get("fileId") or ""))

        class _Svc:
            def files(self) -> _FilesAPI:
                return _FilesAPI()

        return _Svc()


def _make_fake_gdrive_backend(
    server: ContractFakeDriveServer,
    *,
    cache_ttl_seconds: float = 30.0,
) -> GDriveStorageBackend:
    return GDriveStorageBackend(
        root_folder_id=server.root_id,
        root_folder_name="orange-intel-hub-data-staging",
        transport="sdk",
        drive_service_factory=server.make_service,
        cache_ttl_seconds=cache_ttl_seconds,
        retry_max_attempts=2,
        retry_base_delay=0.005,
        quota_retry_base_delay=0.005,
    )


def _patch_media_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make MediaIoBaseDownload work directly with our in-memory _MediaReq without real HTTP transport."""
    import googleapiclient.http as ghttp

    class _SimpleDownloader:
        def __init__(self, buf: io.BytesIO, req: Any) -> None:
            self._buf = buf
            self._req = req

        def next_chunk(self) -> tuple[None, bool]:
            self._buf.write(self._req.execute())
            return None, True

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _SimpleDownloader)


def _make_settings(tmp_path: Path, *, storage_backend: str = "local") -> Settings:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "watchlist.json").write_text(
        json.dumps([{"id": "wl_seed", "title": "Local Seed Watchlist"}]), encoding="utf-8"
    )
    (cfg_dir / "dimensions.json").write_text(
        json.dumps([{"code": "SEED_DIM", "label": "Local Seed Dim"}]), encoding="utf-8"
    )
    (cfg_dir / "budget_policy.json").write_text(
        json.dumps({"confirm_threshold_eur": 0.99}), encoding="utf-8"
    )
    (cfg_dir / "orange_taxonomy.json").write_text(json.dumps({}), encoding="utf-8")
    return Settings(
        base_dir=tmp_path,
        gemini_api_key="",
        gemini_model_fast="gemini-4-hydrogen",
        gemini_model_deep="gemini-4-neon",
        tavily_api_key="",
        brave_search_api_key="",
        embedding_provider="gemini",
        gemini_embedding_model="text-embedding-004",
        ollama_base_url="http://127.0.0.1:11434",
        ollama_embedding_model="bge-m3",
        app_host="127.0.0.1",
        app_port=8765,
        active_window_days=30,
        watchlist_expire_days=7,
        dedup_similarity_threshold=0.84,
        storage_backend=storage_backend,
        gdrive_root_folder_id="root_contract" if storage_backend == "gdrive" else "",
    )


@pytest.mark.parametrize("backend_kind", ["local", "gdrive"])
def test_storage_crud_typed_roundtrip_and_path_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_kind: str,
) -> None:
    _patch_media_download(monkeypatch)
    server = ContractFakeDriveServer()
    store: StorageBackend = (
        LocalStorageBackend(tmp_path / "data")
        if backend_kind == "local"
        else _make_fake_gdrive_backend(server)
    )

    assert not store.exists("feed/missing.json")
    assert store.read_bytes("feed/missing.json") is None
    assert store.read_json("feed/missing.json", default={"fallback": True}) == {"fallback": True}

    store.write_text("snapshots/2026-12/sample.md", "# Orange Snapshot\nBody")
    assert store.exists("snapshots/2026-12/sample.md")
    assert store.read_text("snapshots/2026-12/sample.md") == "# Orange Snapshot\nBody"

    store.write_json("feed/state.json", {"total_active_30d": 12})
    assert store.read_json("feed/state.json") == {"total_active_30d": 12}

    store.write_jsonl("archive/2026/2026-12/events.jsonl", [{"event_id": "evt_1"}, {"event_id": "evt_2"}])
    assert store.read_jsonl("archive/2026/2026-12/events.jsonl") == [{"event_id": "evt_1"}, {"event_id": "evt_2"}]
    assert store.list_archive_months() == ["2026-12"]

    arr = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    store.write_npy("feed/embeddings_30d.npy", arr)
    loaded_arr = store.read_npy("feed/embeddings_30d.npy")
    assert loaded_arr is not None and np.allclose(loaded_arr, arr)

    tbl = pa.table({"event_id": ["evt_1"], "primary_bu": ["GROUP"]})
    store.write_parquet("archive/2026/2026-12/test.parquet", tbl)
    loaded_tbl = store.read_parquet("archive/2026/2026-12/test.parquet")
    assert loaded_tbl is not None and loaded_tbl.num_rows == 1

    entries = store.list_dir("archive/2026/2026-12")
    assert {e["name"] for e in entries} >= {"events.jsonl", "test.parquet"}

    assert store.delete("snapshots/2026-12/sample.md") is True
    assert store.delete("snapshots/2026-12/sample.md") is False
    assert not store.exists("snapshots/2026-12/sample.md")

    with pytest.raises(ValueError):
        store.read_bytes("../etc/passwd")


@pytest.mark.parametrize("backend_kind", ["local", "gdrive"])
def test_segmented_locks_independent_domains_and_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_kind: str,
) -> None:
    _patch_media_download(monkeypatch)
    server = ContractFakeDriveServer()
    if backend_kind == "local":
        client_a: StorageBackend = LocalStorageBackend(tmp_path / "data")
        client_b: StorageBackend = client_a
    else:
        client_a = _make_fake_gdrive_backend(server)
        client_b = _make_fake_gdrive_backend(server)

    holder_ready = threading.Event()
    release_holder = threading.Event()
    holder_errors: list[Exception] = []

    def _hold_analytics_lock() -> None:
        try:
            with client_a.write_lock(owner="analytics_worker", domain="analytics_budget", ttl_seconds=60, wait_timeout_seconds=2.0):
                # Same-thread re-entrancy within analytics_budget must succeed
                with client_a.write_lock(owner="analytics_nested", domain="analytics_budget", ttl_seconds=60, wait_timeout_seconds=1.0):
                    holder_ready.set()
                    release_holder.wait(timeout=5.0)
        except Exception as exc:
            holder_errors.append(exc)
            holder_ready.set()

    t = threading.Thread(target=_hold_analytics_lock)
    t.start()
    assert holder_ready.wait(timeout=3.0)
    assert not holder_errors

    try:
        # Different domains (config & feed_archive) MUST acquire without blocking!
        with client_b.write_lock(owner="config_editor", domain="config", ttl_seconds=60, wait_timeout_seconds=1.0) as lk_cfg:
            assert lk_cfg["domain"] == "config"
        with client_b.write_lock(owner="feed_writer", domain="feed_archive", ttl_seconds=60, wait_timeout_seconds=1.0) as lk_feed:
            assert lk_feed["domain"] == "feed_archive"

        # Same domain (analytics_budget) from another thread/client MUST contend and raise StorageWriteLockError
        with pytest.raises(StorageWriteLockError) as exc_info:
            with client_b.write_lock(owner="budget_competitor", domain="analytics_budget", ttl_seconds=60, wait_timeout_seconds=0.15):
                pass
        assert exc_info.value.domain == "analytics_budget"
    finally:
        release_holder.set()
        t.join(timeout=5.0)

    assert not holder_errors
    # After release, analytics_budget acquires cleanly
    with client_b.write_lock(owner="budget_after", domain="analytics_budget", ttl_seconds=60, wait_timeout_seconds=1.0):
        pass


@pytest.mark.parametrize("backend_kind", ["local", "gdrive"])
def test_archive_batch_writer_single_upload_per_month(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_kind: str,
) -> None:
    _patch_media_download(monkeypatch)
    server = ContractFakeDriveServer()
    store: StorageBackend = (
        LocalStorageBackend(tmp_path / "data")
        if backend_kind == "local"
        else _make_fake_gdrive_backend(server)
    )

    writer = ArchiveBatchWriter(store, owner="test.batch")
    for i in range(10):
        ev = {
            "event_id": f"evt_20261201_{i:04d}",
            "archive_month": "2026-12",
            "published_date": "2026-12-01",
            "primary_bu": "GROUP",
            "title": f"Orange batch event {i}",
            "original_url": f"https://newsroom.orange.com/article-{i}",
        }
        vec = np.array([1.0, float(i), 0.5], dtype=np.float32)
        writer.stage_event(ev, embedding=vec, url_dedup_entries={f"hash_{i}": {"event_id": ev["event_id"]}})

    writer.stage_state({"total_active_30d": 10})
    stats = writer.commit()

    assert stats.events_upserted == 10
    assert stats.embeddings_written == 10
    assert stats.months_written == ["2026-12"]
    assert not writer.has_pending()

    rows = store.read_jsonl("archive/2026/2026-12/events.jsonl")
    assert len(rows) == 10
    tbl = store.read_parquet("archive/2026/2026-12/embeddings.parquet")
    assert tbl is not None and tbl.num_rows == 10
    dedup = store.read_json("feed/url_dedup_index.json")
    assert len(dedup) == 10

    if backend_kind == "gdrive":
        # CRITICAL: 10 staged events MUST produce ONLY 1 upload of events.jsonl and 1 upload of embeddings.parquet
        assert server.upload_counts.get("events.jsonl") == 1
        assert server.upload_counts.get("embeddings.parquet") == 1
        assert server.upload_counts.get("url_dedup_index.json") == 1

    # Verify stage_event_delete removes target event & embedding cleanly
    writer.stage_event_delete("2026-12", "evt_20261201_0000")
    del_stats = writer.commit()
    assert del_stats.events_deleted == 1
    assert len(store.read_jsonl("archive/2026/2026-12/events.jsonl")) == 9
    tbl2 = store.read_parquet("archive/2026/2026-12/embeddings.parquet")
    assert tbl2 is not None and tbl2.num_rows == 9


def test_gdrive_concurrent_read_not_blocked_by_upload_and_no_1800s_ttl_pollution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_media_download(monkeypatch)
    server = ContractFakeDriveServer()
    client_a = _make_fake_gdrive_backend(server, cache_ttl_seconds=0.05)
    client_b = _make_fake_gdrive_backend(server, cache_ttl_seconds=0.05)

    client_a.write_json("feed/hot.json", {"v": 1})
    assert client_a.read_json("feed/hot.json") == {"v": 1}

    # Block an upload in Thread 1 and verify Thread 2 can still read immediately without waiting for upload lock
    server.allow_upload_finish.clear()
    upload_done = threading.Event()

    def _slow_upload() -> None:
        client_a.write_bytes("archive/2026/2026-12/heavy.bin", b"x" * 1024)
        upload_done.set()

    t = threading.Thread(target=_slow_upload)
    t.start()
    assert server.upload_started.wait(timeout=3.0)

    t0 = time.monotonic()
    read_val = client_a.read_json("feed/hot.json")
    elapsed = time.monotonic() - t0
    assert read_val == {"v": 1}
    assert elapsed < 0.5, f"Concurrent read was blocked by upload ({elapsed:.2f}s)"

    server.allow_upload_finish.set()
    t.join(timeout=5.0)
    assert upload_done.is_set()

    # Verify short TTL works even if another client writes during/after write_lock (no 1800s global cache freeze)
    client_b.write_json("feed/hot.json", {"v": 2})
    time.sleep(0.08)
    assert client_a.read_json("feed/hot.json") == {"v": 2}


def test_gdrive_oauth_plugin_token_disabled_by_default_and_threadsafe_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    plugin_token = fake_home / ".gemini" / "antigravity" / "plugin_data" / "gdrive" / "token.json"
    plugin_token.parent.mkdir(parents=True, exist_ok=True)
    plugin_token.write_text(
        json.dumps(
            {
                "client_id": "cid-123",
                "client_secret": "sec-456",
                "token": {"refresh_token": "rt-789", "access_token": "at-000"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("ALLOW_LOCAL_PLUGIN_GDRIVE_TOKEN", raising=False)

    # Default MUST NOT auto-load host plugin token.json
    assert load_gdrive_oauth_credentials() is None

    # Explicit opt-in loads it cleanly
    creds = load_gdrive_oauth_credentials(allow_local_plugin_fallback=True)
    assert creds is not None
    assert creds.refresh_token == "rt-789"

    # Concurrent OAuth refresh must happen exactly ONCE across parallel threads
    refresh_calls = 0
    refresh_lock = threading.Lock()

    class _FakeCreds:
        valid = False
        expired = True

        def refresh(self, _req: Any) -> None:
            nonlocal refresh_calls
            time.sleep(0.05)
            with refresh_lock:
                refresh_calls += 1
            self.valid = True
            self.expired = False

    fake_creds = _FakeCreds()
    import googleapiclient.discovery as gdisc

    monkeypatch.setattr(gdisc, "build", lambda *a, **kw: object())

    backend = GDriveStorageBackend(
        root_folder_id="root_x",
        transport="sdk",
        credentials=fake_creds,
    )
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(backend._get_sdk_service) for _ in range(6)]
        for f in futs:
            assert f.result() is not None
    assert refresh_calls == 1


@pytest.mark.parametrize("fault_status", [503, 429])
def test_gdrive_read_error_aborts_rmw_and_preserves_cloud_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_status: int,
) -> None:
    """CRITICAL DoD: Drive 503/429 MUST abort record_session, save_policy, load_watchlist, load_dimensions, and BatchWriter with 0 corruption."""
    _patch_media_download(monkeypatch)
    reset_shared_storage_cache()

    server = ContractFakeDriveServer()
    store = _make_fake_gdrive_backend(server, cache_ttl_seconds=0.0)
    settings = _make_settings(tmp_path, storage_backend="gdrive")

    # Seed remote cloud data representing production/staging truth
    orig_ledger = [
        {"task_id": "t1", "task_type": "daily_collect", "actual_eur": 0.42, "status": "completed", "finished_at": "2026-12-29T08:00:00Z"},
        {"task_id": "t2", "task_type": "event_analysis", "actual_eur": 0.15, "status": "completed", "finished_at": "2026-12-30T08:00:00Z"},
    ]
    orig_policy = {"confirm_threshold_eur": 4.25, "usd_to_eur_rate": 0.91}
    orig_watchlist = [{"id": "wl_cloud_1", "title": "Cloud Live Hot Topic"}]
    orig_dims = [{"code": "CLOUD_DIM", "label": "Cloud Live Dimension"}]
    orig_events = [{"event_id": "evt_cloud_1", "archive_month": "2026-12", "title": "Cloud Event 1"}]

    store.write_jsonl("analytics/budget/2026-12/ledger.jsonl", orig_ledger)
    store.write_json("config/budget_policy.json", orig_policy)
    store.write_json("config/watchlist.json", orig_watchlist)
    store.write_json("config/dimensions.json", orig_dims)
    store.write_jsonl("archive/2026/2026-12/events.jsonl", orig_events)
    store.invalidate_cache()

    bm = BudgetManager(settings, storage=store)
    # Inject Drive 503/429 fault on reads
    server.fail_read_status = fault_status

    # 1. BudgetManager.record_session MUST raise StorageReadError and abort write
    sess = CostSession(task_type="daily_collect", label="Daily", policy=orig_policy, trigger_source="scheduled")
    sess.finished_at = "2026-12-30T09:00:00Z"
    with pytest.raises(StorageReadError) as exc_rec:
        bm.record_session(sess)
    assert exc_rec.value.status_code == fault_status

    # 2. BudgetManager.save_policy MUST raise StorageReadError and abort write
    with pytest.raises(StorageReadError):
        bm.save_policy({"confirm_threshold_eur": 9.99})

    # 3. load_watchlist MUST raise StorageReadError (NEVER overwrite cloud with local seed)
    with pytest.raises(StorageReadError):
        load_watchlist(settings, storage=store)

    # 4. load_dimensions MUST raise StorageReadError (NEVER overwrite cloud with local seed)
    with pytest.raises(StorageReadError):
        load_dimensions(settings, storage=store)

    # 5. ArchiveBatchWriter.commit MUST raise StorageReadError with zero writes
    writer = ArchiveBatchWriter(store, owner="test.fault")
    writer.stage_event({"event_id": "evt_new", "archive_month": "2026-12", "title": "New"})
    with pytest.raises(StorageReadError):
        writer.commit()

    # Clear fault and verify 100% of original cloud data is completely untouched!
    server.fail_read_status = None
    store.invalidate_cache()
    assert store.read_jsonl("analytics/budget/2026-12/ledger.jsonl") == orig_ledger
    assert store.read_json("config/budget_policy.json") == orig_policy
    assert store.read_json("config/watchlist.json") == orig_watchlist
    assert store.read_json("config/dimensions.json") == orig_dims
    assert store.read_jsonl("archive/2026/2026-12/events.jsonl") == orig_events

    # Verify save_watchlist & save_dimensions work cleanly once Drive recovers
    save_watchlist(settings, [*orig_watchlist, {"id": "wl_cloud_2", "title": "Second"}], storage=store)
    save_dimensions(settings, [*orig_dims, {"code": "CLOUD_DIM_2", "label": "Second"}], storage=store)
    assert len(load_watchlist(settings, storage=store)) == 2
    assert len(load_dimensions(settings, storage=store)) == 2


def test_settings_strict_env_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "postgresql")
    with pytest.raises(ValueError, match="STORAGE_BACKEND"):
        load_settings(tmp_path)

    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("DAILY_ALLOW_GEMINI_GROUNDING", "not_a_bool")
    with pytest.raises(ValueError, match="DAILY_ALLOW_GEMINI_GROUNDING"):
        load_settings(tmp_path)

    monkeypatch.setenv("DAILY_ALLOW_GEMINI_GROUNDING", "false")
    monkeypatch.setenv("APP_PORT", "99999")
    monkeypatch.delenv("PORT", raising=False)
    with pytest.raises(ValueError, match="PORT"):
        load_settings(tmp_path)
