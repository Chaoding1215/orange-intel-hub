"""In-memory transactional batch writer eliminating N+1 Drive uploads for monthly JSONL/Parquet/indices."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pyarrow as pa

from backend.storage.base import StorageBackend, normalize_rel_data_path


def _embeddings_parquet_schema() -> pa.Schema:
    return pa.schema(
        [
            ("event_id", pa.string()),
            ("archive_month", pa.string()),
            ("published_date", pa.string()),
            ("primary_bu", pa.string()),
            ("embedding", pa.list_(pa.float32())),
        ]
    )


def _l2_normalize_list(vec: np.ndarray) -> list[float]:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    normed = (arr / norm).astype(np.float32) if norm > 1e-12 else arr
    return normed.tolist()


def _events_jsonl_rel(year_month: str) -> str:
    year = year_month.split("-", 1)[0]
    return f"archive/{year}/{year_month}/events.jsonl"


def _embeddings_parquet_rel(year_month: str) -> str:
    year = year_month.split("-", 1)[0]
    return f"archive/{year}/{year_month}/embeddings.parquet"


@dataclass
class BatchCommitStats:
    """Summary metrics returned by ArchiveBatchWriter.commit()."""

    months_written: list[str] = field(default_factory=list)
    events_upserted: int = 0
    events_deleted: int = 0
    embeddings_written: int = 0
    files_written: int = 0
    written_paths: list[str] = field(default_factory=list)


class ArchiveBatchWriter:
    """Stage archive mutations in memory outside locks, then commit once per affected file under feed_archive lock.

    Guarantees:
      1. Each affected monthly ``events.jsonl`` and ``embeddings.parquet`` is read at most once
         and uploaded/written **exactly once** per ``commit()`` call.
      2. If any storage read raises ``StorageReadError``, ``commit()`` aborts BEFORE issuing any
         write so remote archive data is never corrupted or overwritten with empty state.
    """

    def __init__(self, storage: StorageBackend, *, owner: str = "archive.batch_writer") -> None:
        self.storage = storage
        self.owner = owner

        self._upserts_by_month: dict[str, dict[str, dict[str, Any]]] = {}
        self._deletes_by_month: dict[str, set[str]] = {}
        self._embeddings_by_month: dict[str, dict[str, tuple[dict[str, Any], np.ndarray]]] = {}
        self._url_dedup_updates: dict[str, dict[str, Any]] = {}
        self._url_dedup_deletes: set[str] = set()
        self._active_feed: list[dict[str, Any]] | None = None
        self._active_event_patches: dict[str, dict[str, Any]] = {}
        self._active_embeddings: np.ndarray | None = None
        self._state: dict[str, Any] | None = None
        self._raw_files: dict[str, tuple[bytes, str | None]] = {}

    def stage_event(
        self,
        event: dict[str, Any],
        *,
        embedding: np.ndarray | None = None,
        url_dedup_entries: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Stage a normalized event dict (and optional embedding + URL dedup entries) for batch commit."""
        eid = str(event.get("event_id") or "").strip()
        ym = str(event.get("archive_month") or "").strip()
        if not eid or not ym:
            raise ValueError("Staged event must contain non-empty 'event_id' and 'archive_month'")

        self._deletes_by_month.get(ym, set()).discard(eid)
        self._upserts_by_month.setdefault(ym, {})[eid] = dict(event)

        if embedding is not None:
            self._embeddings_by_month.setdefault(ym, {})[eid] = (dict(event), np.asarray(embedding, dtype=np.float32))

        if url_dedup_entries:
            for u_hash, entry in url_dedup_entries.items():
                self._url_dedup_deletes.discard(u_hash)
                self._url_dedup_updates[u_hash] = dict(entry)

    def stage_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            self.stage_event(ev)

    def stage_event_delete(self, year_month: str, event_id: str) -> None:
        ym = str(year_month or "").strip()
        eid = str(event_id or "").strip()
        if not ym or not eid:
            return
        self._upserts_by_month.get(ym, {}).pop(eid, None)
        self._embeddings_by_month.get(ym, {}).pop(eid, None)
        self._deletes_by_month.setdefault(ym, set()).add(eid)

    def stage_url_dedup(self, u_hash: str, entry: dict[str, Any]) -> None:
        self._url_dedup_deletes.discard(u_hash)
        self._url_dedup_updates[u_hash] = dict(entry)

    def stage_url_dedup_delete(self, u_hash: str) -> None:
        self._url_dedup_updates.pop(u_hash, None)
        self._url_dedup_deletes.add(u_hash)

    def stage_active_feed(
        self,
        active_events: list[dict[str, Any]],
        *,
        active_embeddings: np.ndarray | None = None,
    ) -> None:
        self._active_feed = [dict(ev) for ev in active_events]
        if active_embeddings is not None:
            self._active_embeddings = np.asarray(active_embeddings, dtype=np.float32)

    def stage_active_event_patch(self, event_id: str, fields: dict[str, Any]) -> None:
        """Stage lossless field updates to merge into matching events in feed/active_30d.json."""
        eid = str(event_id or "").strip()
        if not eid or not fields:
            return
        cur = self._active_event_patches.setdefault(eid, {})
        cur.update(dict(fields))

    def stage_state(self, state: dict[str, Any]) -> None:
        self._state = dict(state)

    def stage_raw_file(self, rel_path: str, data: bytes, *, mime_type: str | None = None) -> None:
        norm = normalize_rel_data_path(rel_path)
        if not norm:
            raise ValueError("rel_path must not be empty")
        self._raw_files[norm] = (bytes(data), mime_type)

    def stage_text_file(self, rel_path: str, text: str, *, mime_type: str | None = None) -> None:
        self.stage_raw_file(rel_path, text.encode("utf-8"), mime_type=mime_type)

    def has_pending(self) -> bool:
        return bool(
            self._upserts_by_month
            or self._deletes_by_month
            or self._embeddings_by_month
            or self._url_dedup_updates
            or self._url_dedup_deletes
            or self._active_feed is not None
            or self._active_event_patches
            or self._active_embeddings is not None
            or self._state is not None
            or self._raw_files
        )

    def clear(self) -> None:
        self._upserts_by_month.clear()
        self._deletes_by_month.clear()
        self._embeddings_by_month.clear()
        self._url_dedup_updates.clear()
        self._url_dedup_deletes.clear()
        self._active_feed = None
        self._active_event_patches.clear()
        self._active_embeddings = None
        self._state = None
        self._raw_files.clear()

    def _affected_paths(self) -> list[str]:
        paths: list[str] = []
        event_months = sorted(set(self._upserts_by_month) | set(self._deletes_by_month))
        for ym in event_months:
            paths.append(_events_jsonl_rel(ym))
        emb_months = sorted(set(self._embeddings_by_month) | set(self._deletes_by_month))
        for ym in emb_months:
            paths.append(_embeddings_parquet_rel(ym))
        if self._url_dedup_updates or self._url_dedup_deletes:
            paths.append("feed/url_dedup_index.json")
        if self._active_feed is not None or self._active_event_patches:
            paths.append("feed/active_30d.json")
        if self._active_embeddings is not None:
            paths.append("feed/embeddings_30d.npy")
        if self._state is not None:
            paths.append("feed/state.json")
        paths.extend(sorted(self._raw_files))
        return paths

    def commit(
        self,
        *,
        ttl_seconds: int = 180,
        wait_timeout_seconds: float = 30.0,
    ) -> BatchCommitStats:
        """Read-merge-write all staged mutations in a single feed_archive lock transaction."""
        stats = BatchCommitStats()
        if not self.has_pending():
            return stats

        affected = self._affected_paths()
        event_months = sorted(set(self._upserts_by_month) | set(self._deletes_by_month))
        emb_months = sorted(set(self._embeddings_by_month) | set(self._deletes_by_month))

        with self.storage.write_lock(
            owner=self.owner,
            domain="feed_archive",
            ttl_seconds=ttl_seconds,
            wait_timeout_seconds=wait_timeout_seconds,
            invalidate_paths=affected,
        ):
            # Phase A: Perform ALL reads & in-memory merges first so any StorageReadError aborts with ZERO writes.
            merged_events_plan: list[tuple[str, str, list[dict[str, Any]]]] = []
            for ym in event_months:
                rel = _events_jsonl_rel(ym)
                existing_rows = self.storage.read_jsonl(rel)
                by_id: dict[str, dict[str, Any]] = {}
                order: list[str] = []
                for row in existing_rows:
                    eid = str(row.get("event_id") or "")
                    if not eid:
                        continue
                    if eid not in by_id:
                        order.append(eid)
                    by_id[eid] = row

                del_ids = self._deletes_by_month.get(ym) or set()
                for eid in del_ids:
                    if eid in by_id:
                        by_id.pop(eid, None)
                        stats.events_deleted += 1

                upserts = self._upserts_by_month.get(ym) or {}
                for eid, ev in upserts.items():
                    if eid not in by_id:
                        order.append(eid)
                    by_id[eid] = ev
                    stats.events_upserted += 1

                final_rows = [by_id[eid] for eid in order if eid in by_id]
                merged_events_plan.append((ym, rel, final_rows))

            merged_emb_plan: list[tuple[str, str, pa.Table]] = []
            for ym in emb_months:
                staged_embs = self._embeddings_by_month.get(ym) or {}
                del_ids = self._deletes_by_month.get(ym) or set()
                if not staged_embs and not del_ids:
                    continue
                rel = _embeddings_parquet_rel(ym)
                existing_tbl = self.storage.read_parquet(rel)
                if existing_tbl is None and not staged_embs:
                    continue

                replace_or_delete = set(staged_embs.keys()) | del_ids
                kept_tbl: pa.Table | None = None
                if existing_tbl is not None and existing_tbl.num_rows > 0:
                    existing_ids = existing_tbl["event_id"].to_pylist()
                    mask = pa.array([eid not in replace_or_delete for eid in existing_ids])
                    kept_tbl = existing_tbl.filter(mask)

                if staged_embs:
                    new_tbl = pa.table(
                        {
                            "event_id": [eid for eid in staged_embs],
                            "archive_month": [ym for _ in staged_embs],
                            "published_date": [str(ev.get("published_date") or "") for ev, _ in staged_embs.values()],
                            "primary_bu": [str(ev.get("primary_bu") or "GROUP") for ev, _ in staged_embs.values()],
                            "embedding": [_l2_normalize_list(vec) for _, vec in staged_embs.values()],
                        },
                        schema=_embeddings_parquet_schema(),
                    )
                    combined_tbl = pa.concat_tables([kept_tbl, new_tbl]) if kept_tbl is not None and kept_tbl.num_rows > 0 else new_tbl
                    stats.embeddings_written += len(staged_embs)
                else:
                    combined_tbl = kept_tbl if kept_tbl is not None else pa.table(
                        {"event_id": [], "archive_month": [], "published_date": [], "primary_bu": [], "embedding": []},
                        schema=_embeddings_parquet_schema(),
                    )
                merged_emb_plan.append((ym, rel, combined_tbl))

            merged_dedup: dict[str, dict[str, Any]] | None = None
            if self._url_dedup_updates or self._url_dedup_deletes:
                raw_dedup = self.storage.read_json("feed/url_dedup_index.json", default={})
                merged_dedup = dict(raw_dedup) if isinstance(raw_dedup, dict) else {}
                for u_hash in self._url_dedup_deletes:
                    merged_dedup.pop(u_hash, None)
                merged_dedup.update(self._url_dedup_updates)

            patched_active_doc: dict[str, Any] | None = None
            if self._active_feed is None and self._active_event_patches:
                raw_active = self.storage.read_json("feed/active_30d.json", default=None)
                if isinstance(raw_active, dict) and isinstance(raw_active.get("events"), list):
                    changed_active = False
                    new_events: list[dict[str, Any]] = []
                    for ev in raw_active["events"]:
                        if isinstance(ev, dict):
                            eid = str(ev.get("event_id") or "")
                            patch = self._active_event_patches.get(eid)
                            if patch:
                                merged_ev = dict(ev)
                                merged_ev.update(patch)
                                new_events.append(merged_ev)
                                changed_active = True
                                continue
                        new_events.append(ev)
                    if changed_active:
                        patched_active_doc = dict(raw_active)
                        patched_active_doc["events"] = new_events

            # Phase B: Execute exactly ONE write per affected file
            for rel, (payload, mime_type) in sorted(self._raw_files.items()):
                self.storage.write_bytes(rel, payload, mime_type=mime_type)
                stats.written_paths.append(rel)

            written_months: set[str] = set()
            for ym, rel, rows in merged_events_plan:
                self.storage.write_jsonl(rel, rows)
                stats.written_paths.append(rel)
                written_months.add(ym)

            for ym, rel, tbl in merged_emb_plan:
                self.storage.write_parquet(rel, tbl)
                stats.written_paths.append(rel)
                written_months.add(ym)

            if merged_dedup is not None:
                self.storage.write_json("feed/url_dedup_index.json", merged_dedup)
                stats.written_paths.append("feed/url_dedup_index.json")

            if self._active_feed is not None:
                self.storage.write_json("feed/active_30d.json", self._active_feed)
                stats.written_paths.append("feed/active_30d.json")
            elif patched_active_doc is not None:
                self.storage.write_json("feed/active_30d.json", patched_active_doc)
                stats.written_paths.append("feed/active_30d.json")

            if self._active_embeddings is not None:
                self.storage.write_npy("feed/embeddings_30d.npy", self._active_embeddings)
                stats.written_paths.append("feed/embeddings_30d.npy")

            if self._state is not None:
                self.storage.write_json("feed/state.json", self._state)
                stats.written_paths.append("feed/state.json")

            stats.months_written = sorted(written_months)
            stats.files_written = len(stats.written_paths)

        self.clear()
        return stats
