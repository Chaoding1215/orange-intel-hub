"""Zero-refetch two-stage historical dimension backfilling engine (Vector+Lexical Screen -> Fast LLM Batch Review).

Guarantees:
  - 0 external web fetches (reads only persisted monthly `events.jsonl` and `embeddings.parquet`).
  - 0 LLM calls on non-candidate historical events.
  - All vector screening and LLM multi-label review run strictly outside storage write locks.
  - Atomic single-pass batch writeback via `ArchiveBatchWriter` under `SegmentedLock("feed_archive")`,
    preserving `sources`, `original_url`, snapshots, embeddings, and all non-dimension fields losslessly.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from typing import Any

import numpy as np
from pydantic import BaseModel, Field

from backend.archive_engine import ArchiveEngine
from backend.config_utils import Settings, utc_now_iso
from backend.core.taxonomy_registry import TaxonomyRegistry
from backend.storage.batch_writer import ArchiveBatchWriter

logger = logging.getLogger("orange.dimension_retagger")

DEFAULT_SIMILARITY_THRESHOLD = 0.56
DEFAULT_BATCH_SIZE = 15


class RetagEventDecision(BaseModel):
    event_id: str
    dimensions: list[str] = Field(default_factory=list)
    reason: str = ""


class RetagBatchResponse(BaseModel):
    decisions: list[RetagEventDecision] = Field(default_factory=list)


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm > 1e-12:
        return (arr / norm).astype(np.float32)
    return arr


def _event_lexical_text(ev: dict[str, Any]) -> str:
    parts: list[str] = [
        str(ev.get("title") or ""),
        str(ev.get("title_original") or ""),
        str(ev.get("summary") or ""),
    ]
    for pt in ev.get("summary_points") or []:
        if pt:
            parts.append(str(pt))
    return " ".join(parts).lower()


def _match_dimension_keywords(text_low: str, dim: dict[str, Any]) -> list[str]:
    hits: list[str] = []
    for kw in dim.get("keywords") or []:
        k = str(kw or "").strip()
        if len(k) >= 2 and k.lower() in text_low:
            hits.append(k)
    return hits


class DimensionRetagger:
    """Two-stage zero-refetch historical event dimension backfiller."""

    def __init__(
        self,
        archive: ArchiveEngine,
        llm_client: Any,
        settings: Settings | None = None,
    ) -> None:
        self.archive = archive
        self.llm = llm_client
        self.settings = settings or archive.settings

    def _load_registry(self) -> TaxonomyRegistry:
        cfg_storage = self.archive.storage if self.archive.storage.backend_name != "local" else None
        return TaxonomyRegistry.from_settings(self.settings, storage=cfg_storage)

    def _resolve_target_dimensions(
        self,
        registry: TaxonomyRegistry,
        dimension_codes: list[str] | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        active = registry.active_dimensions
        by_code = {str(d["code"]).upper(): d for d in active}
        if not dimension_codes:
            return active, False
        requested: list[dict[str, Any]] = []
        seen: set[str] = set()
        unknown: list[str] = []
        for raw in dimension_codes:
            code = str(raw or "").strip().upper()
            if not code or code in seen:
                continue
            seen.add(code)
            if code not in by_code:
                unknown.append(code)
            else:
                requested.append(by_code[code])
        if unknown:
            raise ValueError(f"Unknown dimension codes: {', '.join(unknown)}")
        if not requested:
            return active, False
        return requested, True

    def _embed_target_dimensions(
        self,
        registry: TaxonomyRegistry,
        target_dims: list[dict[str, Any]],
    ) -> dict[str, np.ndarray]:
        anchor_by_code = dict(registry.build_dimension_semantic_anchors())
        codes: list[str] = []
        texts: list[str] = []
        for dim in target_dims:
            code = str(dim["code"]).upper()
            codes.append(code)
            texts.append(anchor_by_code.get(code) or f"{code} {dim.get('label', '')} {dim.get('description', '')}")
        if not texts:
            return {}

        vectors: list[np.ndarray] = []
        if hasattr(self.llm, "embed_texts"):
            raw_mat = np.asarray(self.llm.embed_texts(texts), dtype=np.float32)
            if raw_mat.ndim == 2 and raw_mat.shape[0] == len(texts):
                vectors = [_l2_normalize(raw_mat[i]) for i in range(len(texts))]
        if not vectors:
            vectors = [_l2_normalize(np.asarray(self.llm.embed_text(t), dtype=np.float32)) for t in texts]
        return {code: vec for code, vec in zip(codes, vectors)}

    def _load_months_lock_free(
        self,
        months_list: list[str],
    ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, np.ndarray]]:
        """Read monthly events and persisted embeddings without acquiring write locks."""
        events_out: list[tuple[str, dict[str, Any]]] = []
        embs_by_id: dict[str, np.ndarray] = {}
        seen_ids: set[str] = set()

        def _load_pair(ym_str: str) -> tuple[str, list[dict[str, Any]], dict[str, np.ndarray]]:
            return (
                ym_str,
                self.archive.read_month_events(ym_str),
                self.archive.read_month_embeddings(ym_str),
            )

        if len(months_list) > 1 and self.archive.storage.backend_name == "gdrive":
            with ThreadPoolExecutor(max_workers=min(4, len(months_list))) as pool:
                pairs = list(pool.map(_load_pair, months_list))
        else:
            pairs = [_load_pair(ym) for ym in months_list]

        for ym, m_events, m_embs in pairs:
            for ev in m_events:
                eid = str(ev.get("event_id") or "").strip()
                if not eid or eid in seen_ids:
                    continue
                seen_ids.add(eid)
                events_out.append((ym, ev))
                if eid in m_embs:
                    embs_by_id[eid] = _l2_normalize(m_embs[eid])

        return events_out, embs_by_id

    def screen_candidates(
        self,
        *,
        months: int = 3,
        dimension_codes: list[str] | None = None,
        similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    ) -> dict[str, Any]:
        """Stage 1: zero-cost vector dot-product + lexical screen over persisted monthly archives."""
        registry = self._load_registry()
        target_dims, scoped_targets = self._resolve_target_dimensions(registry, dimension_codes)
        target_codes = [str(d["code"]).upper() for d in target_dims]
        months_clamped = max(1, min(12, int(months or 3)))
        threshold = max(0.0, min(1.0, float(similarity_threshold)))

        months_scanned = self.archive.list_archive_months()[:months_clamped]
        if not months_scanned:
            return {
                "registry": registry,
                "target_dims": target_dims,
                "target_codes": target_codes,
                "scoped_targets": scoped_targets,
                "months_scanned": [],
                "total_events_scanned": 0,
                "candidates": [],
                "skipped_non_candidate_count": 0,
            }

        dim_vecs = self._embed_target_dimensions(registry, target_dims)
        event_rows, embs_by_id = self._load_months_lock_free(months_scanned)

        candidates: list[dict[str, Any]] = []
        for ym, ev in event_rows:
            eid = str(ev.get("event_id") or "")
            ev_vec = embs_by_id.get(eid)
            text_low = _event_lexical_text(ev)

            matched_dims: dict[str, dict[str, Any]] = {}
            max_sim = -1.0
            for dim in target_dims:
                code = str(dim["code"]).upper()
                d_vec = dim_vecs.get(code)
                sim = 0.0
                if ev_vec is not None and d_vec is not None and ev_vec.shape == d_vec.shape and ev_vec.size > 0:
                    sim = float(np.dot(ev_vec, d_vec))
                    if sim > max_sim:
                        max_sim = sim
                kw_hits = _match_dimension_keywords(text_low, dim)
                if sim >= threshold or kw_hits:
                    matched_dims[code] = {
                        "cosine": round(sim, 4),
                        "keyword_hits": kw_hits[:5],
                    }

            if matched_dims:
                candidates.append(
                    {
                        "archive_month": str(ev.get("archive_month") or ym),
                        "event": ev,
                        "matched_dims": matched_dims,
                        "max_cosine": round(max(max_sim, 0.0), 4),
                    }
                )

        return {
            "registry": registry,
            "target_dims": target_dims,
            "target_codes": target_codes,
            "scoped_targets": scoped_targets,
            "months_scanned": months_scanned,
            "total_events_scanned": len(event_rows),
            "candidates": candidates,
            "skipped_non_candidate_count": len(event_rows) - len(candidates),
        }

    def _deterministic_retag_event(
        self,
        cand: dict[str, Any],
        *,
        registry: TaxonomyRegistry,
        scoped_targets: bool,
    ) -> list[str]:
        ev = cand["event"]
        existing_valid = [
            str(d).strip().upper()
            for d in (ev.get("dimensions") or [])
            if str(d).strip().upper() in registry.dimension_codes
        ]
        matched_codes = sorted(
            cand["matched_dims"].keys(),
            key=lambda c: (-float(cand["matched_dims"][c]["cosine"]), c),
        )
        if scoped_targets:
            merged = list(dict.fromkeys(existing_valid + matched_codes))
        else:
            merged = list(dict.fromkeys(existing_valid + matched_codes))
        return registry.normalize_dimensions(merged)

    def _review_batch_with_llm(
        self,
        batch: list[dict[str, Any]],
        *,
        registry: TaxonomyRegistry,
        target_dims: list[dict[str, Any]],
        target_codes: list[str],
        scoped_targets: bool,
    ) -> dict[str, list[str]]:
        """Stage 2: fast-model multi-label review passing only event_id + title + summary_points."""
        active_dims = registry.active_dimensions
        dim_catalog = [
            {
                "code": d["code"],
                "label": d["label"],
                "description": d.get("description", ""),
                "keywords": (d.get("keywords") or [])[:10],
            }
            for d in active_dims
        ]
        items_payload = [
            {
                "event_id": str(c["event"].get("event_id") or ""),
                "title": str(c["event"].get("title") or ""),
                "summary_points": [str(p) for p in (c["event"].get("summary_points") or []) if p][:4],
                "existing_dimensions": [str(d) for d in (c["event"].get("dimensions") or []) if d],
                "stage1_signals": c["matched_dims"],
            }
            for c in batch
        ]
        scope_note = (
            f"本次重点复核的目标维度为 {target_codes}：若事件确实归属目标维度，请在保留仍适用的既有维度基础上补充对应目标维度代码；若不相关则保持原维度不变。"
            if scoped_targets
            else "请基于完整活跃维度词表，为每条事件输出精准的多标签维度代码列表（1-3个最贴切维度）。"
        )
        prompt = (
            "你正在为 Orange Group 全球情报归档库执行存量事件的多标签维度回填复核。\n"
            f"{scope_note}\n"
            "严格规则：\n"
            "1. 仅可输出下方 active_dimensions 中存在的维度 `code`；\n"
            "2. 禁止编造或修改事件内容，仅按 event_id 返回其准确的多标签 `dimensions` 数组。\n\n"
            f"active_dimensions:\n{json.dumps(dim_catalog, ensure_ascii=False)}\n\n"
            f"candidate_events:\n{json.dumps(items_payload, ensure_ascii=False)}"
        )

        decisions_map: dict[str, list[str]] = {}
        try:
            raw = self.llm.generate_json(
                prompt,
                response_schema=RetagBatchResponse,
                deep=False,
                temperature=0.1,
                purpose="dimension_reclassify",
            )
            raw_decisions = raw.get("decisions") if isinstance(raw, dict) else []
            if isinstance(raw_decisions, list):
                for item in raw_decisions:
                    if not isinstance(item, dict):
                        continue
                    eid = str(item.get("event_id") or "").strip()
                    dims = item.get("dimensions")
                    if eid and isinstance(dims, list):
                        valid_dims = [
                            str(d).strip().upper()
                            for d in dims
                            if str(d).strip().upper() in registry.dimension_codes
                        ]
                        if valid_dims:
                            decisions_map[eid] = list(dict.fromkeys(valid_dims))
        except Exception as exc:
            logger.warning("Fast-model batch dimension review failed (falling back to deterministic): %s", exc)

        resolved: dict[str, list[str]] = {}
        target_set = set(target_codes)
        for cand in batch:
            eid = str(cand["event"].get("event_id") or "")
            if eid in decisions_map:
                chosen = decisions_map[eid]
                if scoped_targets:
                    # Preserve existing valid non-target dimensions unless already included
                    existing_non_target = [
                        str(d).strip().upper()
                        for d in (cand["event"].get("dimensions") or [])
                        if str(d).strip().upper() in registry.dimension_codes
                        and str(d).strip().upper() not in target_set
                    ]
                    chosen = list(dict.fromkeys(existing_non_target + chosen))
                resolved[eid] = registry.normalize_dimensions(chosen)
            else:
                resolved[eid] = self._deterministic_retag_event(
                    cand,
                    registry=registry,
                    scoped_targets=scoped_targets,
                )
        return resolved

    def reclassify(
        self,
        *,
        months: int = 3,
        dimension_codes: list[str] | None = None,
        similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
        batch_size: int = DEFAULT_BATCH_SIZE,
        dry_run: bool = False,
        progress_cb: Callable[[str, int], None] | None = None,
    ) -> dict[str, Any]:
        """Run lock-free Stage 1 + Stage 2 dimension backfill and commit atomically via ArchiveBatchWriter."""
        if progress_cb:
            progress_cb("Stage 1：基于存量向量与关键词执行零成本候选初筛...", 15)

        screen = self.screen_candidates(
            months=months,
            dimension_codes=dimension_codes,
            similarity_threshold=similarity_threshold,
        )
        registry: TaxonomyRegistry = screen["registry"]
        target_dims: list[dict[str, Any]] = screen["target_dims"]
        target_codes: list[str] = screen["target_codes"]
        scoped_targets: bool = screen["scoped_targets"]
        candidates: list[dict[str, Any]] = screen["candidates"]

        b_size = max(1, min(30, int(batch_size or DEFAULT_BATCH_SIZE)))
        has_llm = bool(getattr(self.llm, "has_gemini_key", False))
        llm_batches = 0
        reviewed_dims_by_id: dict[str, list[str]] = {}

        if candidates:
            total_batches = (len(candidates) + b_size - 1) // b_size
            for b_idx in range(0, len(candidates), b_size):
                chunk = candidates[b_idx : b_idx + b_size]
                batch_no = (b_idx // b_size) + 1
                if progress_cb:
                    pct = 25 + int(55 * (batch_no / max(1, total_batches)))
                    progress_cb(
                        f"Stage 2：正在复核候选事件维度（第 {batch_no}/{total_batches} 批，共 {len(candidates)} 条候选）...",
                        min(82, pct),
                    )
                if has_llm:
                    llm_batches += 1
                    chunk_res = self._review_batch_with_llm(
                        chunk,
                        registry=registry,
                        target_dims=target_dims,
                        target_codes=target_codes,
                        scoped_targets=scoped_targets,
                    )
                    reviewed_dims_by_id.update(chunk_res)
                else:
                    for cand in chunk:
                        eid = str(cand["event"].get("event_id") or "")
                        reviewed_dims_by_id[eid] = self._deterministic_retag_event(
                            cand,
                            registry=registry,
                            scoped_targets=scoped_targets,
                        )

        updated_records: list[tuple[str, dict[str, Any], list[str], list[str]]] = []
        for cand in candidates:
            ev = cand["event"]
            eid = str(ev.get("event_id") or "")
            old_dims = [str(d).strip().upper() for d in (ev.get("dimensions") or []) if str(d).strip()]
            new_dims = reviewed_dims_by_id.get(eid)
            if not new_dims:
                continue
            if sorted(set(new_dims)) != sorted(set(old_dims)):
                updated_ev = dict(ev)
                updated_ev["dimensions"] = list(new_dims)
                if not updated_ev.get("archive_month"):
                    updated_ev["archive_month"] = cand["archive_month"]
                updated_records.append((cand["archive_month"], updated_ev, old_dims, list(new_dims)))

        affected_months = sorted({ym for ym, _, _, _ in updated_records})
        files_written = 0
        written_paths: list[str] = []

        if updated_records and not dry_run:
            if progress_cb:
                progress_cb(f"正在通过批量事务原子写回 {len(updated_records)} 条更新事件...", 88)
            writer = ArchiveBatchWriter(self.archive.storage, owner="archive.dimension_retagger")
            for _ym, updated_ev, _old_d, new_d in updated_records:
                # Never pass embedding -> embeddings.parquet stays 100% untouched
                writer.stage_event(updated_ev)
                writer.stage_active_event_patch(str(updated_ev["event_id"]), {"dimensions": new_d})
            commit_stats = writer.commit(ttl_seconds=180, wait_timeout_seconds=30.0)
            files_written = commit_stats.files_written
            written_paths = list(commit_stats.written_paths)

        if progress_cb:
            progress_cb("存量维度回填完成", 98)

        return {
            "status": "ok",
            "generated_at": utc_now_iso(),
            "dry_run": bool(dry_run),
            "months_scanned": screen["months_scanned"],
            "target_dimension_codes": target_codes,
            "similarity_threshold": float(similarity_threshold),
            "batch_size": b_size,
            "total_events_scanned": int(screen["total_events_scanned"]),
            "stage1_candidate_count": len(candidates),
            "skipped_non_candidate_count": int(screen["skipped_non_candidate_count"]),
            "llm_batches": llm_batches,
            "review_mode": "llm_fast" if (has_llm and candidates) else "deterministic",
            "updated_count": len(updated_records),
            "updated_event_ids": [str(ev["event_id"]) for _, ev, _, _ in updated_records],
            "affected_months": affected_months,
            "files_written": files_written,
            "written_paths": written_paths,
            "changes_preview": [
                {
                    "event_id": str(ev["event_id"]),
                    "title": str(ev.get("title") or ""),
                    "old_dimensions": old_d,
                    "new_dimensions": new_d,
                }
                for _, ev, old_d, new_d in updated_records[:25]
            ],
        }
