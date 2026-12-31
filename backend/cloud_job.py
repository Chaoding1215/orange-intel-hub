"""Unified Google Cloud Run Job entrypoint for Orange Group Global Intelligence Hub.

Supported tasks (--task or JOB_TASK env var):
  - daily           : Full daily morning brief collection + localization + enrichment + 7-day auto-archive
  - monthly-cluster : Secondary UMAP/HDBSCAN clustering & cross-BU evolution report over recent months
  - auto-archive    : Standalone 7-day time-based batch auto-archive sweep (protects '保持关注' watchlists)
  - sync-config     : Ensure config/watchlist.json & config/dimensions.json exist on Google Drive
  - healthcheck     : Verify Drive API v3 OAuth2 connectivity & active_30d readability without mutating data
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.archive_engine import ArchiveEngine
from backend.collector import IntelCollector
from backend.config_utils import (
    Settings,
    load_dimensions,
    load_settings,
    load_watchlist,
    save_watchlist,
    sync_configs_to_cloud,
    today_utc,
)
from backend.core.task_runner import TaskRunner, compute_task_fingerprint
from backend.llm_search_client import LLMSearchClient
from backend.retrieval_cluster import RetrievalClusterEngine

logger = logging.getLogger("orange.cloud_job")


def _configure_logging() -> None:
    level_name = (os.getenv("LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )


def run_job_task(
    task: str,
    *,
    bu: str = "ALL",
    months: int = 3,
    skip_rss: bool = False,
    skip_search: bool = False,
    no_followup: bool = False,
    force_sync_config: bool = False,
    auto_archive_days: int | None = None,
    settings: Settings | None = None,
    llm_client: Any | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    cfg = settings or load_settings()
    archive = ArchiveEngine(cfg)
    storage_desc = archive.storage.describe()

    logger.info(
        "Cloud Run Job starting: task=%s job=%s execution=%s storage=%s",
        task,
        os.getenv("CLOUD_RUN_JOB", "local"),
        os.getenv("CLOUD_RUN_EXECUTION", "dev"),
        storage_desc,
    )

    if task == "healthcheck":
        feed, embs = archive.load_active_feed()
        wl = load_watchlist(cfg, storage=archive.storage)
        dims = load_dimensions(cfg, storage=archive.storage)
        result: dict[str, Any] = {
            "status": "ok",
            "task": "healthcheck",
            "storage": storage_desc,
            "active_events": len(feed.get("events") or []),
            "embeddings_shape": list(embs.shape),
            "watchlist_count": len(wl),
            "dimensions_count": len(dims),
        }
        result["elapsed_seconds"] = round(time.monotonic() - started, 2)
        logger.info("Cloud Run Job completed: %s", json.dumps(result, ensure_ascii=False))
        return result

    supported_mutating_tasks = {
        "sync-config",
        "auto-archive",
        "monthly-cluster",
        "daily",
        "pregenerate-analysis",
        "pregenerate-news",
    }
    if task not in supported_mutating_tasks:
        raise ValueError(f"Unsupported Cloud Run Job task: {task}")

    job_kind = task.replace("-", "_")
    job_meta: dict[str, Any] = {
        "task": task,
        "bu": bu,
        "months": int(months),
        "cloud_run_job": os.getenv("CLOUD_RUN_JOB", "local"),
        "cloud_run_execution": os.getenv("CLOUD_RUN_EXECUTION", "dev"),
    }
    job_label = f"Cloud Run Job · {task}" + (f" ({bu})" if task == "daily" else "")
    job_fp = compute_task_fingerprint(job_kind, job_meta)
    runner = TaskRunner(archive.storage)

    try:
        if task == "sync-config":
            with archive.storage.write_lock(
                owner="cloud_job.sync_config",
                domain="config",
                ttl_seconds=180,
                wait_timeout_seconds=60.0,
            ):
                res = sync_configs_to_cloud(cfg, force_overwrite=force_sync_config, storage=archive.storage)
            result = {"status": "ok", "task": "sync-config", "storage": storage_desc, **res}
        elif task == "auto-archive":
            with archive.storage.write_lock(owner="cloud_job.auto_archive", ttl_seconds=600, wait_timeout_seconds=90.0):
                wl = load_watchlist(cfg, storage=archive.storage)
                arc_res = archive.run_auto_archive(
                    wl,
                    reference_date=today_utc(),
                    auto_archive_days=auto_archive_days,
                )
                if arc_res.get("archived_watchlists_count", 0) > 0:
                    save_watchlist(cfg, wl, storage=archive.storage)
            result = {"status": "ok", "task": "auto-archive", "storage": storage_desc, **arc_res}
        elif task == "monthly-cluster":
            from backend.budget_manager import BudgetManager

            llm = llm_client or LLMSearchClient(cfg)
            bm = BudgetManager(cfg, storage=archive.storage, archive=archive, llm_client=llm)
            eval_res = bm.evaluate_scheduled_batch("cluster", {"months": max(1, int(months)), "use_llm_insights": True})
            if eval_res["decision"] == "skip":
                skipped_entry = bm.record_skipped_batch(
                    task_type="cluster",
                    label=f"月度二次语义聚类（近 {months} 个月）",
                    evaluation=eval_res,
                )
                result = {
                    "status": "skipped_over_budget",
                    "task": "monthly-cluster",
                    "storage": storage_desc,
                    "budget_evaluation": eval_res,
                    "llm_cost": skipped_entry,
                }
            else:
                cluster_engine = RetrievalClusterEngine(cfg, archive=archive, llm_client=llm)
                with bm.track_task(
                    task_type="cluster",
                    label=f"月度二次语义聚类（近 {months} 个月）",
                    trigger_source="scheduled",
                    estimate=eval_res["active_estimate"],
                    soft_cap_eur=eval_res["effective_soft_cap_eur"],
                    hard_cap_eur=eval_res["effective_hard_cap_eur"],
                    initial_degraded_mode=bool(eval_res["economy_mode"]),
                    budget_actions=list(eval_res["actions"]),
                    persist_if_zero=True,
                ) as cost_session:
                    cl = cluster_engine.run_clustering(months=max(1, int(months)), use_llm_insights=True)
                result = {
                    "status": "ok",
                    "task": "monthly-cluster",
                    "storage": storage_desc,
                    "algorithm": cl.get("algorithm"),
                    "total_events": cl.get("total_events", 0),
                    "cluster_count": cl.get("cluster_count", 0),
                    "report_path": cl.get("report_path"),
                    "budget_evaluation": {
                        "strategy": eval_res["strategy"],
                        "decision": eval_res["decision"],
                        "economy_mode": eval_res["economy_mode"],
                        "reason": eval_res["reason"],
                    },
                    "llm_cost": cost_session.summarize(include_calls=False),
                }
        elif task == "daily":
            from backend.budget_manager import BudgetManager

            # Ensure dynamic configs exist on Drive before collection starts (acquires short config lock internally)
            if cfg.storage_backend == "gdrive":
                sync_configs_to_cloud(cfg, force_overwrite=False, storage=archive.storage)
            llm = llm_client or LLMSearchClient(cfg)
            collector = IntelCollector(cfg, archive=archive, llm_client=llm)
            bm = BudgetManager(cfg, storage=archive.storage, archive=archive, llm_client=llm, collector=collector)
            eval_res = bm.evaluate_scheduled_batch(
                "daily",
                {"bu": bu, "skip_rss": skip_rss, "skip_search": skip_search, "no_followup": no_followup},
            )
            logger.info(
                "Daily budget preflight: decision=%s economy_mode=%s est_high=€%.3f cap=€%.2f (%s)",
                eval_res["decision"],
                eval_res["economy_mode"],
                float(eval_res["active_estimate"].get("estimated_high_eur", 0.0)),
                float(eval_res["effective_hard_cap_eur"]),
                eval_res["reason"],
            )
            if eval_res["decision"] == "skip":
                skipped_entry = bm.record_skipped_batch(
                    task_type="daily",
                    label=f"每日定时批处理 · {bu}",
                    evaluation=eval_res,
                )
                result = {
                    "status": "skipped_over_budget",
                    "task": "daily",
                    "storage": storage_desc,
                    "budget_evaluation": eval_res,
                    "llm_cost": skipped_entry,
                }
            else:
                with bm.track_task(
                    task_type="daily",
                    label=f"每日定时批处理 · {bu}",
                    trigger_source="scheduled",
                    estimate=eval_res["active_estimate"],
                    soft_cap_eur=eval_res["effective_soft_cap_eur"],
                    hard_cap_eur=eval_res["effective_hard_cap_eur"],
                    initial_degraded_mode=bool(eval_res["economy_mode"]),
                    budget_actions=list(eval_res["actions"]),
                    persist_if_zero=True,
                ) as cost_session:
                    daily = collector.run_daily(
                        bu_filter=bu,
                        skip_rss=skip_rss,
                        skip_search=skip_search,
                        enable_followup=(not no_followup) and (not eval_res["economy_mode"]),
                        economy_mode=bool(eval_res["economy_mode"]),
                    )
                cost_summary = cost_session.summarize(include_calls=False)
                result = {
                    "status": "ok",
                    "task": "daily",
                    "storage": storage_desc,
                    "new_events_count": daily.get("new_events_count", 0),
                    "merged_events_count": daily.get("merged_events_count", 0),
                    "followup_hits_count": daily.get("followup_hits_count", 0),
                    "watchlist_hits": len(daily.get("watchlist_hits") or []),
                    "auto_archive": daily.get("auto_archive"),
                    "news_pregen": daily.get("news_pregen"),
                    "analysis_pregen": daily.get("analysis_pregen") or daily.get("news_pregen"),
                    "total_active_30d": daily.get("total_active_30d", 0),
                    "optimization_stats": daily.get("optimization_stats"),
                    "error_count": len(daily.get("errors") or []),
                    "budget_evaluation": {
                        "strategy": eval_res["strategy"],
                        "decision": eval_res["decision"],
                        "economy_mode": eval_res["economy_mode"],
                        "reason": eval_res["reason"],
                    },
                    "llm_cost": cost_summary,
                }
        else:
            # pregenerate-analysis / pregenerate-news
            from backend.budget_manager import BudgetManager
            from .event_analysis import pregenerate_event_analyses

            llm = llm_client or LLMSearchClient(cfg)
            bm = BudgetManager(cfg, storage=archive.storage, archive=archive, llm_client=llm)
            feed, _ = archive.load_active_feed(include_embeddings=False)
            event_ids = [
                str(ev.get("event_id") or "")
                for ev in (feed.get("events") or [])
                if ev.get("event_id")
            ]
            eval_res = bm.evaluate_scheduled_batch("pregenerate_analysis", {"pending_count": len(event_ids)})
            if eval_res["decision"] == "skip":
                skipped_entry = bm.record_skipped_batch(
                    task_type="pregenerate_analysis",
                    label=f"批量研判预生成（{len(event_ids)} 条）",
                    evaluation=eval_res,
                )
                result = {
                    "status": "skipped_over_budget",
                    "task": task,
                    "storage": storage_desc,
                    "budget_evaluation": eval_res,
                    "llm_cost": skipped_entry,
                }
            else:
                with bm.track_task(
                    task_type="pregenerate_analysis",
                    label=f"批量研判预生成（{len(event_ids)} 条）",
                    trigger_source="scheduled",
                    estimate=eval_res["active_estimate"],
                    soft_cap_eur=eval_res["effective_soft_cap_eur"],
                    hard_cap_eur=eval_res["effective_hard_cap_eur"],
                    initial_degraded_mode=bool(eval_res["economy_mode"]),
                    budget_actions=list(eval_res["actions"]),
                    persist_if_zero=True,
                ) as cost_session:
                    pregen = pregenerate_event_analyses(
                        archive,
                        llm,
                        cfg,
                        event_ids,
                        section="all",
                        max_events=None,
                        max_workers=2,
                        budget_seconds=600.0,
                        rebuild_bundle=True,
                    )
                result = {
                    "status": "ok",
                    "task": task,
                    "storage": storage_desc,
                    "news_pregen": pregen,
                    "analysis_pregen": pregen,
                    "llm_cost": cost_session.summarize(include_calls=False),
                }
    except Exception as exc:
        runner.record_sync_envelope(
            kind=job_kind,
            label=job_label,
            fingerprint=job_fp,
            status="failed",
            error=str(exc),
            meta={**job_meta, "elapsed_seconds": round(time.monotonic() - started, 2)},
        )
        raise

    result["elapsed_seconds"] = round(time.monotonic() - started, 2)
    envelope = runner.record_sync_envelope(
        kind=job_kind,
        label=job_label,
        fingerprint=job_fp,
        status="completed",
        result=result,
        meta=job_meta,
        degraded_fallback=bool(result.get("degraded_fallback", False)),
    )
    result["job_id"] = envelope["job_id"]
    logger.info("Cloud Run Job completed: %s", json.dumps(result, ensure_ascii=False))
    return result


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    default_task = (os.getenv("JOB_TASK") or "daily").strip().lower()
    valid_tasks = (
        "daily",
        "monthly-cluster",
        "auto-archive",
        "sync-config",
        "pregenerate-analysis",
        "pregenerate-news",
        "healthcheck",
    )
    parser = argparse.ArgumentParser(description="Orange Group Intelligence Hub Cloud Run Job Runner")
    parser.add_argument(
        "--task",
        choices=list(valid_tasks),
        default=default_task if default_task in valid_tasks else "daily",
        help="Job task to execute (overrides JOB_TASK env var)",
    )
    parser.add_argument("--bu", default=os.getenv("JOB_BU", "ALL"), help="BU filter for daily task")
    parser.add_argument("--months", type=int, default=int(os.getenv("JOB_CLUSTER_MONTHS", "3")), help="Lookback months for monthly-cluster")
    parser.add_argument("--skip-rss", action="store_true", help="Skip RSS feeds in daily task")
    parser.add_argument("--skip-search", action="store_true", help="Skip web search in daily task")
    parser.add_argument("--no-followup", action="store_true", help="Disable round-2 follow-up fanout")
    parser.add_argument("--force-sync-config", action="store_true", help="Overwrite Drive config/watchlist.json & dimensions.json from image")
    parser.add_argument("--auto-archive-days", type=int, default=None, help="Override AUTO_ARCHIVE_DAYS for auto-archive task")
    args = parser.parse_args(argv)

    try:
        res = run_job_task(
            args.task,
            bu=args.bu,
            months=args.months,
            skip_rss=args.skip_rss,
            skip_search=args.skip_search,
            no_followup=args.no_followup,
            force_sync_config=args.force_sync_config,
            auto_archive_days=args.auto_archive_days,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception:
        logger.exception("Cloud Run Job failed (task=%s)", args.task)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
