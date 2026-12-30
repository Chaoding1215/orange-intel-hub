"""Cross-cutting TaskRunner kernel: persistent job envelopes, idempotency, budget & anti-poisoning.

Key contracts:
1. Unified Job Envelope written-through to `feed/jobs/<job_id>.json` (retaining latest 40 jobs)
   so job status survives across HTTP requests and single-instance restarts (eliminating 404s).
2. Running-task idempotency by `(kind, fingerprint)`: duplicate submissions while an identical
   task is `running` immediately return the existing envelope with `reused_existing: True`.
3. Anti-Degraded-Cache-Poisoning guardrail: whenever `has_gemini_key=True` and a task falls back
   to heuristic output (`degraded_fallback=True`), callers MUST NOT persist to permanent cache or
   `analysis_bundle_30d.json`.
4. Unified interactive 409 confirmation vs batch auto-degrade budget enforcement.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable
import uuid

from backend.config_utils import utc_now_iso
from backend.storage import StorageBackend, StorageWriteLockError

logger = logging.getLogger(__name__)

JOBS_DIR_REL = "feed/jobs"
MAX_PERSISTED_JOBS = 40


def compute_task_fingerprint(kind: str, payload: dict[str, Any] | None = None) -> str:
    """Compute a deterministic fingerprint for `(kind, payload)` idempotency & caching."""
    body = json.dumps({"kind": str(kind or ""), "payload": payload or {}}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:20]


def should_persist_cache(*, has_gemini_key: bool, degraded_fallback: bool) -> bool:
    """Anti-poisoning gate: degraded heuristic fallback under configured Gemini key MUST NOT be cached."""
    if has_gemini_key and degraded_fallback:
        return False
    return True


def evaluate_degraded_fallback(*, has_gemini_key: bool, used_llm: bool) -> bool:
    """Return True when Gemini is configured but execution degraded to heuristic fallback."""
    return bool(has_gemini_key and not used_llm)


class TaskRunner:
    """Unified background & synchronous task runner with write-through job persistence."""

    def __init__(
        self,
        storage: StorageBackend,
        budget_manager: Any | None = None,
        *,
        max_workers: int = 3,
        max_persisted_jobs: int = MAX_PERSISTED_JOBS,
    ) -> None:
        self.storage = storage
        self.budget_manager = budget_manager
        self._max_workers = max(1, int(max_workers))
        self._max_persisted_jobs = max(5, int(max_persisted_jobs))
        self._pool: ThreadPoolExecutor | None = None
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def _get_pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="oih_task_runner",
                )
            return self._pool

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=False)

    # ------------------------------------------------------------------
    # Storage Write-Through Helpers (`feed/jobs/<job_id>.json`)
    # ------------------------------------------------------------------

    @staticmethod
    def job_rel_path(job_id: str) -> str:
        safe_id = "".join(ch for ch in str(job_id or "") if ch.isalnum() or ch in ("_", "-"))
        return f"{JOBS_DIR_REL}/{safe_id}.json"

    def _serialize_envelope(
        self,
        rec: dict[str, Any],
        *,
        include_result: bool = True,
        reused_existing: bool | None = None,
    ) -> dict[str, Any]:
        started_mono = rec.get("_started_mono")
        ended_mono = rec.get("_ended_mono")
        if started_mono is not None:
            end_val = float(ended_mono) if ended_mono is not None else time.monotonic()
            elapsed = round(max(0.0, end_val - float(started_mono)), 1)
        else:
            elapsed = float(rec.get("elapsed_seconds") or 0.0)

        cost_session_ref = rec.get("_cost_session")
        live_cost_eur = (
            cost_session_ref.actual_eur
            if cost_session_ref is not None
            else rec.get("live_cost_eur")
        )
        live_calls = (
            cost_session_ref.total_calls
            if cost_session_ref is not None
            else rec.get("live_calls")
        )

        out: dict[str, Any] = {
            "job_id": rec["job_id"],
            "kind": rec["kind"],
            "fingerprint": rec.get("fingerprint") or "",
            "label": rec["label"],
            "status": rec["status"],
            "stage": rec["stage"],
            "progress": rec["progress"],
            "reused_existing": bool(rec.get("reused_existing", False) if reused_existing is None else reused_existing),
            "degraded_fallback": bool(rec.get("degraded_fallback", False)),
            "created_at": rec["created_at"],
            "updated_at": rec["updated_at"],
            "elapsed_seconds": elapsed,
            "estimated_seconds": rec.get("estimated_seconds"),
            "estimated_cost_eur": rec.get("estimated_cost_eur"),
            "live_cost_eur": live_cost_eur,
            "live_calls": live_calls,
            "llm_cost": rec.get("llm_cost"),
            "meta": rec.get("meta") or {},
            "error": rec.get("error"),
            "error_status": rec.get("error_status"),
        }
        if include_result:
            out["result"] = rec.get("result")
        return out

    def _persist_job_quiet(self, rec: dict[str, Any]) -> None:
        """Write-through job envelope to `feed/jobs/<job_id>.json` without holding archive locks."""
        payload = self._serialize_envelope(rec, include_result=True, reused_existing=False)
        try:
            self.storage.write_json(self.job_rel_path(rec["job_id"]), payload)
        except Exception as exc:
            logger.warning("TaskRunner failed to persist job %s: %s", rec.get("job_id"), exc)

    def _prune_persisted_jobs_quiet(self, *, keep_job_id: str | None = None) -> None:
        """Keep at most `self._max_persisted_jobs` (default 40) job envelopes in storage."""
        try:
            raw_entries = self.storage.list_dir(JOBS_DIR_REL)
            names = [
                str(e.get("name") or "")
                for e in raw_entries
                if isinstance(e, dict) and str(e.get("name") or "").endswith(".json")
            ]
        except Exception:
            return
        if len(names) <= self._max_persisted_jobs:
            return

        entries: list[tuple[str, str, str]] = []
        for name in names:
            rel = f"{JOBS_DIR_REL}/{name}"
            job_id = name[:-5]
            if keep_job_id and job_id == keep_job_id:
                continue
            try:
                doc = self.storage.read_json(rel, default=None)
            except Exception:
                doc = None
            status = str((doc or {}).get("status") or "") if isinstance(doc, dict) else ""
            updated = str((doc or {}).get("updated_at") or (doc or {}).get("created_at") or "") if isinstance(doc, dict) else ""
            if status == "running":
                continue
            entries.append((updated, rel, job_id))

        entries.sort(key=lambda item: item[0])
        to_remove = len(names) - self._max_persisted_jobs
        for _, rel, jid in entries[: max(0, to_remove)]:
            try:
                self.storage.delete(rel)
            except Exception:
                pass
            with self._lock:
                self._jobs.pop(jid, None)

    def _load_persisted_job(self, job_id: str) -> dict[str, Any] | None:
        try:
            doc = self.storage.read_json(self.job_rel_path(job_id), default=None)
        except Exception as exc:
            logger.warning("TaskRunner failed to read persisted job %s: %s", job_id, exc)
            return None
        return doc if isinstance(doc, dict) and doc.get("job_id") else None

    # ------------------------------------------------------------------
    # Budget Gate Convergence (Interactive 409 vs Batch Auto-Degrade)
    # ------------------------------------------------------------------

    def enforce_budget(
        self,
        *,
        task_type: str,
        params: dict[str, Any],
        mode: str = "interactive",
        confirmed: bool = False,
        confirm_token: str | None = None,
    ) -> dict[str, Any] | None:
        """Converge interactive 409 confirmation gate and batch pre-estimation."""
        if self.budget_manager is None:
            return None
        if mode == "interactive":
            return self.budget_manager.enforce_confirmation_gate(
                task_type,
                params,
                confirmed=confirmed,
                confirm_token=confirm_token,
            )
        return self.budget_manager.estimate_task(task_type, params)

    # ------------------------------------------------------------------
    # Async Job Submission, Idempotency & Retrieval
    # ------------------------------------------------------------------

    def find_running_by_fingerprint(self, kind: str, fingerprint: str) -> dict[str, Any] | None:
        if not fingerprint:
            return None
        with self._lock:
            for rec in self._jobs.values():
                if (
                    rec.get("kind") == kind
                    and rec.get("fingerprint") == fingerprint
                    and rec.get("status") == "running"
                ):
                    return rec
        return None

    def submit_async(
        self,
        *,
        kind: str,
        label: str,
        initial_stage: str,
        estimated_seconds: int | None,
        runner: Callable[[Callable[[str, int], None]], Any],
        meta: dict[str, Any] | None = None,
        cost_estimate: dict[str, Any] | None = None,
        fingerprint: str | None = None,
        trigger_source: str = "interactive",
    ) -> dict[str, Any]:
        """Submit an async job with running `(kind, fingerprint)` idempotency & write-through persistence."""
        fp = fingerprint or compute_task_fingerprint(kind, meta or {})

        with self._lock:
            existing = self.find_running_by_fingerprint(kind, fp)
            if existing is not None:
                return self._serialize_envelope(existing, include_result=False, reused_existing=True)

            job_id = f"job_{kind}_{uuid.uuid4().hex[:10]}"
            now_iso = utc_now_iso()
            est_cost = float((cost_estimate or {}).get("estimated_eur", 0.0))
            rec: dict[str, Any] = {
                "job_id": job_id,
                "kind": kind,
                "fingerprint": fp,
                "label": label,
                "status": "running",
                "stage": initial_stage,
                "progress": 10,
                "reused_existing": False,
                "degraded_fallback": False,
                "created_at": now_iso,
                "updated_at": now_iso,
                "_started_mono": time.monotonic(),
                "_ended_mono": None,
                "_cost_session": None,
                "estimated_seconds": estimated_seconds,
                "estimated_cost_eur": est_cost,
                "live_cost_eur": None,
                "live_calls": None,
                "llm_cost": None,
                "meta": dict(meta or {}),
                "result": None,
                "error": None,
                "error_status": None,
            }
            self._jobs[job_id] = rec
            if len(self._jobs) > self._max_persisted_jobs:
                finished_keys = [
                    k for k, v in self._jobs.items() if v.get("status") != "running" and k != job_id
                ]
                for old_k in finished_keys[: max(0, len(self._jobs) - self._max_persisted_jobs + 10)]:
                    self._jobs.pop(old_k, None)

        # Write-through initial running envelope immediately
        self._persist_job_quiet(rec)
        self._prune_persisted_jobs_quiet(keep_job_id=job_id)

        def _set_stage(stage: str, progress: int) -> None:
            with self._lock:
                cur = self._jobs.get(job_id)
                if cur and cur["status"] == "running":
                    cur["stage"] = stage
                    cur["progress"] = max(0, min(99, int(progress)))
                    cur["updated_at"] = utc_now_iso()
                    snap = dict(cur)
                else:
                    snap = None
            if snap is not None:
                self._persist_job_quiet(snap)

        def _worker() -> None:
            cost_summary: dict[str, Any] | None = None
            try:
                if self.budget_manager is not None:
                    with self.budget_manager.track_task(
                        task_type=kind,
                        label=label,
                        trigger_source=trigger_source,
                        estimate=cost_estimate,
                    ) as cost_session:
                        with self._lock:
                            cur = self._jobs.get(job_id)
                            if cur:
                                cur["_cost_session"] = cost_session
                        res = runner(_set_stage)
                    cost_summary = cost_session.summarize(include_calls=True)
                else:
                    res = runner(_set_stage)

                degraded = False
                if isinstance(res, dict):
                    if cost_summary is not None:
                        res["llm_cost"] = cost_summary
                    degraded = bool(res.get("degraded_fallback", False))

                with self._lock:
                    cur = self._jobs.get(job_id)
                    if cur:
                        final_snap = dict(cur)
                        final_snap["status"] = "completed"
                        final_snap["stage"] = "执行完成"
                        final_snap["progress"] = 100
                        final_snap["degraded_fallback"] = degraded
                        final_snap["result"] = res
                        final_snap["llm_cost"] = cost_summary
                        final_snap["live_cost_eur"] = (cost_summary or {}).get("actual_eur")
                        final_snap["live_calls"] = (cost_summary or {}).get("total_calls")
                        final_snap["_cost_session"] = None
                        final_snap["updated_at"] = utc_now_iso()
                        final_snap["_ended_mono"] = time.monotonic()
                    else:
                        final_snap = None
                if final_snap is not None:
                    self._persist_job_quiet(final_snap)
                    self._prune_persisted_jobs_quiet(keep_job_id=job_id)
                    with self._lock:
                        cur = self._jobs.get(job_id)
                        if cur:
                            cur.update(final_snap)
            except StorageWriteLockError as exc:
                self._mark_failed(job_id, stage="云端写锁占用", error=str(exc), error_status=409)
            except LookupError as exc:
                self._mark_failed(job_id, stage="目标不存在", error=str(exc), error_status=404)
            except Exception as exc:
                logger.exception("TaskRunner async job %s (%s) failed", job_id, kind)
                self._mark_failed(job_id, stage="执行失败", error=str(exc), error_status=500)

        self._get_pool().submit(_worker)
        return self._serialize_envelope(rec, include_result=False, reused_existing=False)

    def _mark_failed(self, job_id: str, *, stage: str, error: str, error_status: int) -> None:
        with self._lock:
            cur = self._jobs.get(job_id)
            if cur:
                snap = dict(cur)
                snap["status"] = "failed"
                snap["stage"] = stage
                snap["error"] = error
                snap["error_status"] = error_status
                snap["_cost_session"] = None
                snap["updated_at"] = utc_now_iso()
                snap["_ended_mono"] = time.monotonic()
            else:
                snap = None
        if snap is not None:
            self._persist_job_quiet(snap)
            with self._lock:
                cur = self._jobs.get(job_id)
                if cur:
                    cur.update(snap)

    def get_job(self, job_id: str, *, include_result: bool = True) -> dict[str, Any] | None:
        """Fetch live in-memory job or recover persisted job envelope from `feed/jobs/<job_id>.json`."""
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None:
                return self._serialize_envelope(rec, include_result=include_result)

        persisted = self._load_persisted_job(job_id)
        if persisted is None:
            return None
        out = dict(persisted)
        if not include_result:
            out.pop("result", None)
        return out

    def list_jobs(self, *, limit: int = 15) -> dict[str, Any]:
        """List recent jobs merging in-memory live state with persisted `feed/jobs/*.json` envelopes."""
        eff_limit = max(1, min(self._max_persisted_jobs, int(limit)))
        merged: dict[str, dict[str, Any]] = {}

        # Load persisted envelopes first (so cross-restart history is always visible)
        try:
            raw_entries = self.storage.list_dir(JOBS_DIR_REL)
            names = [
                str(e.get("name") or "")
                for e in raw_entries
                if isinstance(e, dict) and str(e.get("name") or "").endswith(".json")
            ]
        except Exception:
            names = []
        for name in names:
            doc = self._load_persisted_job(name[:-5])
            if doc is not None:
                doc_copy = dict(doc)
                doc_copy.pop("result", None)
                merged[str(doc_copy["job_id"])] = doc_copy

        # Overlay live in-memory jobs (authoritative for live_cost_eur and monotonic elapsed)
        with self._lock:
            for jid, rec in self._jobs.items():
                merged[jid] = self._serialize_envelope(rec, include_result=False)

        ordered = sorted(
            merged.values(),
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("job_id") or "")),
            reverse=True,
        )
        running_count = sum(1 for item in merged.values() if item.get("status") == "running")
        return {"running_count": running_count, "items": ordered[:eff_limit]}

    def record_sync_envelope(
        self,
        *,
        kind: str,
        label: str,
        fingerprint: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        meta: dict[str, Any] | None = None,
        degraded_fallback: bool = False,
    ) -> dict[str, Any]:
        """Persist a lightweight envelope for synchronous/CLI Cloud Run Jobs."""
        job_id = f"job_{kind}_{uuid.uuid4().hex[:10]}"
        now_iso = utc_now_iso()
        rec: dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "fingerprint": fingerprint,
            "label": label,
            "status": status,
            "stage": "执行完成" if status == "completed" else "执行失败",
            "progress": 100 if status == "completed" else 0,
            "reused_existing": False,
            "degraded_fallback": degraded_fallback,
            "created_at": now_iso,
            "updated_at": now_iso,
            "elapsed_seconds": 0.0,
            "estimated_seconds": None,
            "estimated_cost_eur": None,
            "live_cost_eur": None,
            "live_calls": None,
            "llm_cost": (result or {}).get("llm_cost") if isinstance(result, dict) else None,
            "meta": dict(meta or {}),
            "result": result,
            "error": error,
            "error_status": None if status == "completed" else 500,
        }
        self._persist_job_quiet(rec)
        self._prune_persisted_jobs_quiet(keep_job_id=job_id)
        return self._serialize_envelope(rec, include_result=False)
