"""Shared pytest fixtures and deterministic test doubles for Orange Intel Hub test suites."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
from typing import Any

import numpy as np
import pytest

from backend.config_utils import DEFAULT_BASE_DIR, Settings, load_settings
from backend.llm_search_client import SearchResult


class DeterministicStubLLM:
    """Deterministic test double for LLMSearchClient (zero external network calls)."""

    has_gemini_key = False

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        vecs = [self.embed_text(t) for t in texts]
        return np.vstack(vecs).astype(np.float32) if vecs else np.zeros((0, 16), dtype=np.float32)

    def embed_text(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.zeros((16,), dtype=np.float32)
        buckets = [
            ("sovereign", 0),
            ("cloud", 1),
            ("mistral", 2),
            ("satellite", 3),
            ("omea", 4),
            ("solar", 5),
            ("copper", 6),
            ("cuivre", 6),
            ("2g", 7),
            ("arcep", 8),
            ("españa", 9),
            ("masorange", 9),
            ("5g", 10),
            ("fiber", 11),
            ("orange", 12),
            ("ai", 13),
        ]
        for token, idx in buckets:
            if token in lower:
                vec[idx] += 1.0
        h = abs(hash(lower)) % 1000
        vec[14] = (h % 31) / 31.0 + 0.1
        vec[15] = ((h // 31) % 31) / 31.0 + 0.1
        norm = float(np.linalg.norm(vec))
        return (vec / norm).astype(np.float32) if norm > 1e-12 else vec

    def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        return [
            SearchResult(
                title="Orange Business Expands Sovereign Cloud in Europe",
                url="https://newsroom.orange.com/sovereign-cloud-update-2026/",
                snippet="Orange Business confirmed expansion of Bleu sovereign cloud services across France and Europe.",
                source_name="newsroom.orange.com",
                published_at="2026-12-03T10:00:00Z",
                provider="stub",
            )
        ]

    def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("LLM generate_json should not be invoked when has_gemini_key=False")

    def generate_text(self, prompt: str, **kwargs: Any) -> str:
        return "Summary text"


class VectorStubLLM:
    """Deterministic unit-vector embedding & controllable JSON stub LLM for kernel/recluster tests."""

    def __init__(self, *, has_gemini_key: bool = False, fail_json: bool = False) -> None:
        self.has_gemini_key = has_gemini_key
        self.fail_json = fail_json
        self.search_provider_name = "stub"
        self.has_serpapi_key = False
        self.web_search_calls: list[str] = []
        self.json_calls: int = 0

    def _vec(self, text: str) -> np.ndarray:
        low = str(text or "").lower()
        v = np.zeros(16, dtype=np.float32)
        if any(k in low for k in ("quantum", "qkd", "post-quantum", "pqc", "量子")):
            v[0] = 1.0
        elif any(k in low for k in ("5g", "fiber", "ftth", "orange france", "arcep")):
            v[1] = 1.0
        elif any(k in low for k in ("earnings", "ebitdaal", "revenue", "guidance")):
            v[2] = 1.0
        elif any(k in low for k in ("cooking", "recipe", "football", "unrelated")):
            v[15] = 1.0
        else:
            h = abs(hash(low)) % 12
            v[3 + h] = 1.0
        norm = float(np.linalg.norm(v))
        return v / norm if norm > 0 else v

    def embed_text(self, text: str) -> np.ndarray:
        return self._vec(text)

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 16), dtype=np.float32)
        return np.vstack([self._vec(t) for t in texts]).astype(np.float32)

    def web_search(self, query: str, **kwargs: Any) -> list[SearchResult]:
        self.web_search_calls.append(query)
        return []

    def generate_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.json_calls += 1
        if self.fail_json:
            raise RuntimeError("Simulated Gemini quota/timeout error")
        return {}


class FakeDriveServer:
    """In-memory Drive API v3 mock supporting folders, pagination, MediaIoBaseUpload/Download, and trash."""

    def __init__(self, root_id: str = "root_drive_folder") -> None:
        self.root_id = root_id
        self.seq = 0
        self.items: dict[str, dict[str, Any]] = {
            root_id: {
                "id": root_id,
                "name": "orange-intel-hub-data",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [],
                "trashed": False,
                "data": b"",
            }
        }

    def _next_id(self) -> str:
        self.seq += 1
        return f"gd_{self.seq:05d}"

    def make_service(self) -> Any:
        server = self

        class _Exec:
            def __init__(self, result: Any) -> None:
                self._result = result

            def execute(self) -> Any:
                return self._result

        class _FakeHttpResp:
            def __init__(self, status: int, content_len: int) -> None:
                self.status = status
                self._headers = {"content-length": str(content_len)}

            def get(self, key: str, default: Any = None) -> Any:
                return self._headers.get(key.lower(), default)

            def __contains__(self, key: str) -> bool:
                return key.lower() in self._headers

            def __getitem__(self, key: str) -> str:
                return self._headers[key.lower()]

        class _FakeMediaHttp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def request(self, uri: str, method: str = "GET", *args: Any, **kwargs: Any) -> tuple[Any, bytes]:
                return _FakeHttpResp(200, len(self._data)), self._data

        class _FakeMediaRequest:
            def __init__(self, data: bytes) -> None:
                self.uri = "https://www.googleapis.com/drive/v3/files/mock?alt=media"
                self.headers: dict[str, str] = {}
                self.http = _FakeMediaHttp(data)

        class _FilesResource:
            def list(self, q: str = "", pageSize: int = 100, pageToken: str | None = None, **kwargs: Any) -> _Exec:
                parent_match = re.search(r"'([^']+)' in parents", q)
                name_match = re.search(r"name = '([^']+)'", q)
                mime_match = re.search(r"mimeType = '([^']+)'", q)
                require_untrashed = "trashed = false" in q

                matched: list[dict[str, Any]] = []
                for it in server.items.values():
                    if require_untrashed and it["trashed"]:
                        continue
                    if parent_match and parent_match.group(1) not in it["parents"]:
                        continue
                    if name_match and it["name"] != name_match.group(1):
                        continue
                    if mime_match and it["mimeType"] != mime_match.group(1):
                        continue
                    matched.append(
                        {
                            "id": it["id"],
                            "name": it["name"],
                            "mimeType": it["mimeType"],
                            "modifiedTime": "2026-12-05T12:00:00Z",
                        }
                    )

                start = int(pageToken) if pageToken else 0
                limit = min(pageSize, 2)  # Force multi-page pagination coverage even with small datasets
                page = matched[start : start + limit]
                next_tok = str(start + limit) if (start + limit) < len(matched) else None
                res: dict[str, Any] = {"files": page}
                if next_tok:
                    res["nextPageToken"] = next_tok
                return _Exec(res)

            def create(self, body: dict[str, Any], media_body: Any = None, **kwargs: Any) -> _Exec:
                fid = server._next_id()
                raw = b""
                if media_body is not None:
                    stream = getattr(media_body, "_fd", None)
                    if stream is not None:
                        stream.seek(0)
                        raw = stream.read()
                server.items[fid] = {
                    "id": fid,
                    "name": body["name"],
                    "mimeType": body.get("mimeType") or (media_body.mimetype() if media_body else "application/octet-stream"),
                    "parents": list(body.get("parents") or []),
                    "trashed": False,
                    "data": raw,
                }
                return _Exec({"id": fid})

            def update(self, fileId: str, body: dict[str, Any] | None = None, media_body: Any = None, **kwargs: Any) -> _Exec:
                it = server.items[fileId]
                if body and "trashed" in body:
                    it["trashed"] = bool(body["trashed"])
                if media_body is not None:
                    stream = getattr(media_body, "_fd", None)
                    if stream is not None:
                        stream.seek(0)
                        it["data"] = stream.read()
                return _Exec({"id": fileId})

            def get_media(self, fileId: str, **kwargs: Any) -> _FakeMediaRequest:
                return _FakeMediaRequest(server.items[fileId]["data"])

        class _Service:
            def files(self) -> _FilesResource:
                return _FilesResource()

        return _Service()


_FakeDriveServer = FakeDriveServer
_VectorStubLLM = VectorStubLLM


def unit_vec(index: int, dim: int = 16, jitter: float = 0.0) -> np.ndarray:
    v = np.zeros((dim,), dtype=np.float32)
    v[index % dim] = 1.0
    if jitter:
        v[(index + 1) % dim] = jitter
    return (v / np.linalg.norm(v)).astype(np.float32)


_unit_vec = unit_vec


def make_isolated_settings(tmp_path: Path, *, gemini_api_key: str = "", tavily_api_key: str = "") -> Settings:
    """Create an isolated local Settings object with copied project config files."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("orange_taxonomy.json", "dimensions.json", "watchlist.json"):
        src = DEFAULT_BASE_DIR / "config" / fname
        if src.exists():
            (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return Settings(
        base_dir=tmp_path,
        gemini_api_key=gemini_api_key,
        gemini_model_fast="gemini-2.5-flash",
        gemini_model_deep="gemini-2.5-pro",
        tavily_api_key=tavily_api_key,
        brave_search_api_key="",
        embedding_provider="local_stub",
        gemini_embedding_model="gemini-embedding-001",
        ollama_base_url="http://localhost:11434",
        ollama_embedding_model="bge-m3",
        app_host="127.0.0.1",
        app_port=8000,
        active_window_days=30,
        watchlist_expire_days=7,
        dedup_similarity_threshold=0.88,
        storage_backend="local",
    )


@pytest.fixture()
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Create an isolated temporary project root with copied config files (always local storage)."""
    from backend.storage_backend import reset_shared_storage_cache

    reset_shared_storage_cache()
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "")
    monkeypatch.setenv("GDRIVE_TRANSPORT", "auto")
    monkeypatch.setenv("DASHBOARD_AUTH_USER", "")
    monkeypatch.setenv("DASHBOARD_AUTH_PASS", "")
    cfg_dst = tmp_path / "config"
    shutil.copytree(DEFAULT_BASE_DIR / "config", cfg_dst)
    (tmp_path / "frontend").mkdir(parents=True, exist_ok=True)
    return load_settings(base_dir=tmp_path)
