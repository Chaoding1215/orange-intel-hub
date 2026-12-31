"""Monthly JSONL budget ledger persistence, 14-day hot summary aggregation, and webhook alerts."""

from __future__ import annotations

import logging
import os
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from backend.budget.models import BUDGET_SUMMARY_REL, TASK_TYPE_LABELS
from backend.budget.session import CostSession
from backend.config_utils import today_utc, utc_now_iso
from backend.core.security import (
    OutboundURLBlockedError,
    safe_http_fetch,
    validate_safe_outbound_url,
)
from backend.storage.base import StorageReadError

logger = logging.getLogger(__name__)


class BudgetLedgerMixin:
    """Mixin for monthly JSONL ledger I/O, EWMA baselines, hot summaries, and alert webhooks."""

    _ledger_lock: threading.Lock

    if TYPE_CHECKING:

        def _get_storage(self) -> Any: ...
        def load_policy(self, *, force_reload: bool = False) -> dict[str, Any]: ...

    def _ledger_rel(self, ym: str) -> str:
        return f"analytics/budget/{ym}/ledger.jsonl"

    def _read_month_ledger(self, ym: str) -> list[dict[str, Any]]:
        try:
            store = self._get_storage()
            rows = store.read_jsonl(self._ledger_rel(ym))
            return [r for r in rows if isinstance(r, dict)]
        except StorageReadError:
            raise
        except Exception as exc:
            logger.warning("Failed reading month ledger %s: %s", ym, exc)
            return []

    def _get_historical_task_avg_eur(self, task_type: str, limit: int = 7) -> float | None:
        ym = today_utc().strftime("%Y-%m")
        try:
            rows = self._read_month_ledger(ym)
            # Also peek previous month if early in the month
            if len(rows) < limit:
                first_of_month = today_utc().replace(day=1)
                prev_ym = (first_of_month - timedelta(days=1)).strftime("%Y-%m")
                rows = self._read_month_ledger(prev_ym) + rows
        except StorageReadError:
            return None
        matched = [
            float(r.get("actual_eur", 0.0))
            for r in rows
            if r.get("task_type") == task_type
            and r.get("status") == "completed"
            and not r.get("degraded_mode")
            and float(r.get("actual_eur", 0.0)) > 0
        ]
        if not matched:
            return None
        tail = matched[-limit:]
        # Exponentially weighted moving average (recent runs weigh more)
        alpha = 0.35
        ewma = tail[0]
        for v in tail[1:]:
            ewma = alpha * v + (1.0 - alpha) * ewma
        return ewma

    def record_session(self, session: CostSession) -> dict[str, Any]:
        """Persist finalized CostSession to monthly ledger.jsonl and refresh summary_current.json."""
        summary_entry = session.summarize(include_calls=True, max_calls_detail=60)
        ts_str = str(summary_entry.get("finished_at") or utc_now_iso())
        ym = ts_str[:7] if len(ts_str) >= 7 else today_utc().strftime("%Y-%m")
        rel = self._ledger_rel(ym)

        with self._ledger_lock:
            store = self._get_storage()
            with store.write_lock(
                owner="budget.record_session",
                domain="analytics_budget",
                ttl_seconds=90,
                wait_timeout_seconds=25.0,
                invalidate_paths=[rel, BUDGET_SUMMARY_REL],
            ):
                # StorageReadError MUST abort write so remote ledger is never overwritten with a 1-row file
                existing = store.read_jsonl(rel)
                existing.append(summary_entry)
                hot_summary = self._rebuild_summary_unlocked(ym=ym, current_month_rows=existing)
                store.write_jsonl(rel, existing)
                store.write_json(BUDGET_SUMMARY_REL, hot_summary)

        self._maybe_send_alerts(summary_entry, hot_summary)
        return summary_entry

    def record_skipped_batch(
        self,
        *,
        task_type: str,
        label: str,
        evaluation: dict[str, Any],
    ) -> dict[str, Any]:
        """Record a skipped scheduled job due to strict_skip budget policy."""
        pol = self.load_policy()
        est = evaluation.get("full_estimate") or {}
        session = CostSession(
            task_type=task_type,
            label=label,
            policy=pol,
            trigger_source="scheduled",
            estimated_eur=float(est.get("estimated_eur", 0.0)),
            estimated_high_eur=float(est.get("estimated_high_eur", 0.0)),
            hard_cap_eur=float(evaluation.get("effective_hard_cap_eur", 0.0)),
            budget_actions=list(evaluation.get("actions") or ["preflight_skip_over_cap"]),
            meta={"skip_reason": evaluation.get("reason")},
        )
        session.status = "skipped_over_budget"
        session.finished_at = utc_now_iso()
        return self.record_session(session)

    def _rebuild_summary_unlocked(
        self,
        *,
        ym: str,
        current_month_rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        pol = self.load_policy()
        bp = pol.get("batch_policy") or {}
        today_str = today_utc().isoformat()
        now_d = today_utc()

        # Gather last 14 days (may span previous month)
        all_rows = list(current_month_rows)
        if now_d.day <= 14:
            prev_ym = (now_d.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            if prev_ym != ym:
                all_rows = self._read_month_ledger(prev_ym) + all_rows

        today_eur = 0.0
        today_calls = 0
        today_tasks = 0
        month_eur = 0.0
        month_usd = 0.0
        month_calls = 0
        month_tasks = 0

        by_task_map: dict[str, dict[str, Any]] = {}
        by_model_map: dict[str, dict[str, Any]] = {}
        by_source_map: dict[str, float] = {"interactive": 0.0, "scheduled": 0.0, "cli": 0.0}
        last_daily_job: dict[str, Any] | None = None

        for r in current_month_rows:
            eur = float(r.get("actual_eur", 0.0))
            usd = float(r.get("actual_usd", 0.0))
            calls = int(r.get("total_calls", 0))
            d_str = str(r.get("finished_at") or r.get("started_at") or "")[:10]
            src = str(r.get("trigger_source") or "interactive")

            month_eur += eur
            month_usd += usd
            month_calls += calls
            month_tasks += 1
            by_source_map[src] = round(by_source_map.get(src, 0.0) + eur, 6)

            if d_str == today_str:
                today_eur += eur
                today_calls += calls
                today_tasks += 1

            tt = str(r.get("task_type") or "unknown")
            bt = by_task_map.setdefault(
                tt,
                {
                    "task_type": tt,
                    "label": TASK_TYPE_LABELS.get(tt, tt),
                    "tasks": 0,
                    "calls": 0,
                    "cost_eur": 0.0,
                },
            )
            bt["tasks"] += 1
            bt["calls"] += calls
            bt["cost_eur"] = round(bt["cost_eur"] + eur, 6)

            for m_item in r.get("by_model") or []:
                m_name = str(m_item.get("model") or "unknown")
                bm = by_model_map.setdefault(
                    m_name,
                    {
                        "model": m_name,
                        "calls": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "thoughts_tokens": 0,
                        "cost_eur": 0.0,
                    },
                )
                bm["calls"] += int(m_item.get("calls", 0))
                bm["input_tokens"] += int(m_item.get("input_tokens", 0))
                bm["output_tokens"] += int(m_item.get("output_tokens", 0))
                bm["thoughts_tokens"] += int(m_item.get("thoughts_tokens", 0))
                bm["cost_eur"] = round(bm["cost_eur"] + float(m_item.get("cost_eur", 0.0)), 6)

            if tt == "daily":
                last_daily_job = {
                    "task_id": r.get("task_id"),
                    "finished_at": r.get("finished_at"),
                    "status": r.get("status"),
                    "estimated_eur": r.get("estimated_eur", 0.0),
                    "actual_eur": eur,
                    "degraded_mode": bool(r.get("degraded_mode", False)),
                    "hard_capped": bool(r.get("hard_capped", False)),
                    "budget_actions": r.get("budget_actions") or [],
                }

        # Build 14-day daily series
        day_buckets: dict[str, dict[str, Any]] = {}
        for offset in range(13, -1, -1):
            d_iso = (now_d - timedelta(days=offset)).isoformat()
            day_buckets[d_iso] = {
                "date": d_iso,
                "total_eur": 0.0,
                "interactive_eur": 0.0,
                "scheduled_eur": 0.0,
                "calls": 0,
                "tasks": 0,
            }
        for r in all_rows:
            d_str = str(r.get("finished_at") or r.get("started_at") or "")[:10]
            if d_str in day_buckets:
                eur = float(r.get("actual_eur", 0.0))
                src = str(r.get("trigger_source") or "interactive")
                b = day_buckets[d_str]
                b["total_eur"] = round(b["total_eur"] + eur, 6)
                if src == "scheduled":
                    b["scheduled_eur"] = round(b["scheduled_eur"] + eur, 6)
                else:
                    b["interactive_eur"] = round(b["interactive_eur"] + eur, 6)
                b["calls"] += int(r.get("total_calls", 0))
                b["tasks"] += 1

        monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
        daily_cap = float(bp.get("daily_total_cap_eur", 3.0))
        monthly_ratio = round(month_eur / monthly_cap, 4) if monthly_cap > 0 else 0.0
        daily_ratio = round(today_eur / daily_cap, 4) if daily_cap > 0 else 0.0

        alerts: list[dict[str, Any]] = []
        if monthly_ratio >= 1.0:
            alerts.append(
                {
                    "level": "danger",
                    "code": "MONTHLY_CAP_REACHED",
                    "message": f"本月 LLM 消耗已达上限（€{month_eur:.2f} / €{monthly_cap:.2f}）",
                }
            )
        elif monthly_ratio >= float(bp.get("monthly_warn_ratio", 0.8)):
            alerts.append(
                {
                    "level": "warn",
                    "code": "MONTHLY_WARN",
                    "message": f"本月 LLM 消耗已达 {monthly_ratio * 100:.0f}%（€{month_eur:.2f} / €{monthly_cap:.2f}）",
                }
            )
        if daily_ratio >= 1.0:
            alerts.append(
                {
                    "level": "danger",
                    "code": "DAILY_CAP_REACHED",
                    "message": f"今日 LLM 消耗已达日上限（€{today_eur:.2f} / €{daily_cap:.2f}）",
                }
            )
        if last_daily_job and (
            last_daily_job.get("degraded_mode")
            or last_daily_job.get("hard_capped")
            or last_daily_job.get("status") == "skipped_over_budget"
        ):
            alerts.append(
                {
                    "level": "warn",
                    "code": "DAILY_JOB_GUARDRAIL",
                    "message": (
                        f"最近一次每日批处理触发预算保护（实耗 €{float(last_daily_job.get('actual_eur', 0)):.3f}，"
                        f"状态：{last_daily_job.get('status')}）"
                    ),
                }
            )

        return {
            "month": ym,
            "today": today_str,
            "updated_at": utc_now_iso(),
            "currency": "EUR",
            "today_eur": round(today_eur, 6),
            "today_calls": today_calls,
            "today_tasks": today_tasks,
            "month_eur": round(month_eur, 6),
            "month_usd": round(month_usd, 6),
            "month_calls": month_calls,
            "month_tasks": month_tasks,
            "monthly_cap_eur": monthly_cap,
            "daily_cap_eur": daily_cap,
            "daily_run_hard_cap_eur": float(bp.get("daily_run_hard_cap_eur", 1.5)),
            "confirm_threshold_eur": float(pol.get("confirm_threshold_eur", 1.0)),
            "monthly_ratio": monthly_ratio,
            "daily_ratio": daily_ratio,
            "by_trigger_source": by_source_map,
            "by_task_type": sorted(by_task_map.values(), key=lambda x: x["cost_eur"], reverse=True),
            "by_model": sorted(by_model_map.values(), key=lambda x: x["cost_eur"], reverse=True),
            "daily_series_14d": list(day_buckets.values()),
            "last_daily_job": last_daily_job,
            "alerts": alerts,
        }

    def get_summary(self, *, include_recent: bool = True, recent_limit: int = 20) -> dict[str, Any]:
        ym = today_utc().strftime("%Y-%m")
        today_str = today_utc().isoformat()
        pol = self.load_policy()
        bp = pol.get("batch_policy") or {}

        store = self._get_storage()
        snap = store.read_json(BUDGET_SUMMARY_REL, default=None)
        if not isinstance(snap, dict) or snap.get("month") != ym or snap.get("today") != today_str:
            rows = self._read_month_ledger(ym)
            snap = self._rebuild_summary_unlocked(ym=ym, current_month_rows=rows)
        else:
            # Always keep live policy caps synchronized in view
            monthly_cap = float(bp.get("monthly_total_cap_eur", 30.0))
            daily_cap = float(bp.get("daily_total_cap_eur", 3.0))
            snap["monthly_cap_eur"] = monthly_cap
            snap["daily_cap_eur"] = daily_cap
            snap["daily_run_hard_cap_eur"] = float(bp.get("daily_run_hard_cap_eur", 1.5))
            snap["confirm_threshold_eur"] = float(pol.get("confirm_threshold_eur", 1.0))
            snap["monthly_ratio"] = (
                round(float(snap.get("month_eur", 0.0)) / monthly_cap, 4) if monthly_cap > 0 else 0.0
            )
            snap["daily_ratio"] = round(float(snap.get("today_eur", 0.0)) / daily_cap, 4) if daily_cap > 0 else 0.0

        if include_recent:
            snap["recent_ledger"] = self.get_ledger(month=ym, limit=recent_limit)["items"]
        return snap

    def get_ledger(
        self,
        *,
        month: str | None = None,
        limit: int = 50,
        task_type: str | None = None,
        trigger_source: str | None = None,
    ) -> dict[str, Any]:
        ym = (month or "").strip() or today_utc().strftime("%Y-%m")
        rows = self._read_month_ledger(ym)
        if task_type:
            rows = [r for r in rows if r.get("task_type") == task_type]
        if trigger_source:
            rows = [r for r in rows if r.get("trigger_source") == trigger_source]
        ordered = list(reversed(rows))[: max(1, min(200, int(limit)))]
        return {
            "month": ym,
            "total": len(rows),
            "items": ordered,
        }

    def _maybe_send_alerts(self, task_entry: dict[str, Any], hot_summary: dict[str, Any]) -> None:
        pol = self.load_policy()
        webhook = str(pol.get("alert_webhook_url") or os.getenv("BUDGET_ALERT_WEBHOOK_URL") or "").strip()
        if not webhook or not webhook.startswith(("http://", "https://")):
            return
        should_notify = bool(
            task_entry.get("degraded_mode")
            or task_entry.get("hard_capped")
            or task_entry.get("status") == "skipped_over_budget"
            or any(a.get("level") in ("warn", "danger") for a in (hot_summary.get("alerts") or []))
        )
        if not should_notify:
            return
        payload = {
            "source": "orange-intel-hub-budget",
            "timestamp": utc_now_iso(),
            "task": {
                "task_id": task_entry.get("task_id"),
                "task_type": task_entry.get("task_type"),
                "label": task_entry.get("label"),
                "actual_eur": task_entry.get("actual_eur"),
                "degraded_mode": task_entry.get("degraded_mode"),
                "hard_capped": task_entry.get("hard_capped"),
                "budget_actions": task_entry.get("budget_actions"),
            },
            "month_eur": hot_summary.get("month_eur"),
            "monthly_cap_eur": hot_summary.get("monthly_cap_eur"),
            "alerts": hot_summary.get("alerts"),
        }
        try:
            validate_safe_outbound_url(webhook)
            safe_http_fetch(
                webhook,
                method="POST",
                json_body=payload,
                timeout=5.0,
                connect_timeout=4.0,
                max_bytes=256 * 1024,
            )
        except OutboundURLBlockedError as exc:
            logger.warning("Blocked unsafe budget alert webhook URL (%s): %s", webhook, exc)
        except Exception as exc:
            logger.debug("Budget alert webhook delivery skipped/failed: %s", exc)
