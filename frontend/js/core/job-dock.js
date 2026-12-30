/**
 * Cross-Page Persistent GlobalJobDock (`sessionStorage` + `/api/jobs` idempotent poller).
 * Mounted across Dashboard and all 5 subpages so background tasks (refresh, cluster,
 * dimension_reclassify, drilldown) remain continuously tracked across page navigation.
 */

import { apiFetch, esc, formatEur, showToast } from "./api.js";
import { notifyTaskCost, openCostDetailModal } from "./budget-ui.js";

const JOB_DOCK_STORAGE_KEY = "oih_global_job_dock_v1";
const POLL_INTERVAL_MS = 1800;

const _jobs = {};
const _handlers = {};
const _kindHandlers = {};
const _listeners = new Set();
let _seq = 0;
let _pollTimer = null;
let _dockMounted = false;

function _persistJobs() {
  try {
    const compact = {};
    Object.values(_jobs)
      .sort((a, b) => (b._seq || 0) - (a._seq || 0))
      .slice(0, 10)
      .forEach((j) => {
        if (!j || !j.job_id) return;
        compact[j.job_id] = {
          job_id: j.job_id,
          kind: j.kind,
          label: j.label,
          status: j.status,
          stage: j.stage,
          progress: j.progress,
          elapsed_seconds: j.elapsed_seconds,
          estimated_seconds: j.estimated_seconds,
          live_cost_eur: j.live_cost_eur,
          error: j.error,
          meta: j.meta || {},
          _seq: j._seq || 0,
          _dismissed: Boolean(j._dismissed),
          _actionLabel: j._actionLabel || "",
          _notified: Boolean(j._notified),
        };
      });
    sessionStorage.setItem(JOB_DOCK_STORAGE_KEY, JSON.stringify(compact));
  } catch {
    // Ignore storage quota errors
  }
}

function _hydrateStoredJobs() {
  try {
    const raw = sessionStorage.getItem(JOB_DOCK_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return;
    Object.values(parsed).forEach((j) => {
      if (!j || !j.job_id || _jobs[j.job_id]) return;
      _seq = Math.max(_seq, Number(j._seq || 0));
      _jobs[j.job_id] = j;
    });
  } catch {
    // Ignore corrupt session data
  }
}

function _estimateDisplayProgress(job) {
  if (job.status === "completed") return 100;
  if (job.status === "failed") return Math.max(15, Number(job.progress || 20));
  const base = Number(job.progress || 10);
  const elapsed = Number(job.elapsed_seconds || 0);
  const est = Math.max(10, Number(job.estimated_seconds || 35));
  const smooth = Math.min(92, Math.round(12 + (elapsed / est) * 80));
  return Math.max(base, smooth);
}

function _ensureDockElement() {
  let dock = document.getElementById("async-job-dock");
  if (!dock) {
    dock = document.createElement("div");
    dock.id = "async-job-dock";
    dock.className = "async-job-dock";
    dock.setAttribute("aria-live", "polite");
    document.body.appendChild(dock);
  }
  if (!_dockMounted) {
    dock.addEventListener("click", (e) => {
      const closeBtn = e.target.closest("[data-job-dismiss]");
      if (closeBtn) {
        dismissAsyncJob(closeBtn.getAttribute("data-job-dismiss"));
        return;
      }
      const costBtn = e.target.closest("[data-job-cost]");
      if (costBtn) {
        openAsyncJobCostDetail(costBtn.getAttribute("data-job-cost"));
        return;
      }
      const actBtn = e.target.closest("[data-job-action]");
      if (actBtn) {
        triggerAsyncJobAction(actBtn.getAttribute("data-job-action"));
      }
    });
    _dockMounted = true;
  }
  return dock;
}

export function renderGlobalJobDock() {
  const dock = _ensureDockElement();
  const visible = Object.values(_jobs)
    .filter((j) => j && !j._dismissed)
    .sort((a, b) => (b._seq || 0) - (a._seq || 0))
    .slice(0, 3);

  if (!visible.length) {
    dock.innerHTML = "";
    return;
  }

  dock.innerHTML = visible
    .map((j) => {
      const pct = _estimateDisplayProgress(j);
      const icon =
        j.status === "completed"
          ? "✅"
          : j.status === "failed"
            ? "⚠️"
            : `<span class="spinner" style="width:12px;height:12px;border-width:2px;margin-right:4px"></span>`;
      const elapsedText = `${Math.round(Number(j.elapsed_seconds || 0))}s`;
      const costObj = j.llm_cost || (j.result && j.result.llm_cost) || null;
      const liveCostTag =
        j.status === "running" && j.live_cost_eur != null && Number(j.live_cost_eur) > 0
          ? ` · 已耗 ${formatEur(j.live_cost_eur)}`
          : "";
      const costBtn =
        j.status === "completed" &&
        costObj &&
        (Number(costObj.total_calls || 0) > 0 || Number(costObj.actual_eur || 0) > 0)
          ? `<button type="button" class="async-job-btn" data-job-cost="${esc(j.job_id)}">💰 ${formatEur(costObj.actual_eur)} 明细</button>`
          : "";
      const actionLabel = j._actionLabel || (_kindHandlers[j.kind] && _kindHandlers[j.kind].actionLabel) || "";
      const actionBtn =
        j.status === "completed" && actionLabel
          ? `<button type="button" class="async-job-btn" data-job-action="${esc(j.job_id)}">${esc(actionLabel)}</button>`
          : "";
      return `
        <div class="async-job-card ${esc(j.status)}" data-job-id="${esc(j.job_id)}">
          <div class="async-job-head">
            <div style="display:flex;align-items:center;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
              ${icon}<span>${esc(j.label || j.kind)}</span>
            </div>
            <button type="button" class="async-job-close" title="关闭提示" data-job-dismiss="${esc(j.job_id)}">×</button>
          </div>
          <div class="async-job-stage">${esc(j.status === "failed" ? (j.error || j.stage || "执行失败") : (j.stage || "处理中..."))}</div>
          <div class="async-job-bar"><div class="async-job-bar-fill" style="width:${pct}%"></div></div>
          <div class="async-job-actions">
            <span>${j.status === "running" ? `后台运行中（切换页面不中断）· ${elapsedText}${liveCostTag}` : `耗时 ${elapsedText}`}</span>
            <span style="display:inline-flex;gap:6px;align-items:center">${costBtn}${actionBtn}</span>
          </div>
        </div>
      `;
    })
    .join("");
}

export function openAsyncJobCostDetail(jobId) {
  const job = _jobs[jobId];
  const costObj = job && (job.llm_cost || (job.result && job.result.llm_cost));
  if (costObj) openCostDetailModal(costObj);
}

export function dismissAsyncJob(jobId) {
  if (_jobs[jobId]) {
    _jobs[jobId]._dismissed = true;
    _persistJobs();
  }
  renderGlobalJobDock();
}

export function triggerAsyncJobAction(jobId) {
  const job = _jobs[jobId];
  if (!job) return;
  const h = _handlers[jobId] || _kindHandlers[job.kind];
  if (h && typeof h.onAction === "function") {
    h.onAction(job);
  } else if (job.kind === "drilldown" && job.result) {
    const rep = job.result;
    const qs = new URLSearchParams();
    if (rep.event_id) qs.set("event_id", rep.event_id);
    if (rep.drilldown_id) qs.set("drilldown_id", rep.drilldown_id);
    window.location.href = `/drilldown?${qs.toString()}`;
  } else {
    window.location.href = "/";
  }
  dismissAsyncJob(jobId);
}

function _ensurePoller() {
  if (_pollTimer) return;
  _pollTimer = setInterval(() => {
    pollActiveAsyncJobs();
  }, POLL_INTERVAL_MS);
}

function _emitJobEvent(type, job) {
  _listeners.forEach((cb) => {
    try {
      cb(type, job);
    } catch {
      // Ignore subscriber errors
    }
  });
}

export function subscribeJobEvents(cb) {
  if (typeof cb === "function") _listeners.add(cb);
  return () => _listeners.delete(cb);
}

export function setKindJobHandlers(kindHandlers = {}) {
  Object.entries(kindHandlers || {}).forEach(([kind, h]) => {
    if (h && typeof h === "object") _kindHandlers[kind] = h;
  });
}

export async function pollActiveAsyncJobs() {
  const running = Object.values(_jobs).filter((j) => j && j.status === "running");
  if (!running.length) {
    if (_pollTimer) {
      clearInterval(_pollTimer);
      _pollTimer = null;
    }
    return;
  }

  await Promise.all(
    running.map(async (localJob) => {
      try {
        const fresh = await apiFetch(`/api/jobs/${encodeURIComponent(localJob.job_id)}`, {
          silentCost: true,
          skipBudgetConfirm: true,
        });
        const prev = _jobs[localJob.job_id] || {};
        const merged = {
          ...prev,
          ...fresh,
          _seq: prev._seq,
          _dismissed: prev._dismissed,
          _actionLabel: prev._actionLabel,
          _notified: prev._notified,
        };
        _jobs[localJob.job_id] = merged;
        _emitJobEvent("progress", merged);

        if ((fresh.status === "completed" || fresh.status === "failed") && !merged._notified) {
          merged._notified = true;
          const h = _handlers[localJob.job_id] || _kindHandlers[merged.kind];
          if (fresh.status === "completed") {
            const costObj = merged.llm_cost || (merged.result && merged.result.llm_cost);
            if (costObj && (Number(costObj.total_calls || 0) > 0 || Number(costObj.actual_eur || 0) > 0)) {
              notifyTaskCost(costObj);
            }
            if (h && typeof h.onComplete === "function") {
              await h.onComplete(merged);
            } else {
              showToast(`后台任务已完成：${merged.label || merged.kind}`, "success");
            }
            _emitJobEvent("completed", merged);
            if (!merged._actionLabel && !(h && h.actionLabel)) {
              setTimeout(() => dismissAsyncJob(localJob.job_id), 10000);
            }
          } else {
            if (h && typeof h.onError === "function") {
              h.onError(merged);
            } else {
              showToast(`后台任务失败：${merged.error || merged.label || merged.kind}`, "error");
            }
            _emitJobEvent("failed", merged);
          }
        }
      } catch (err) {
        if (err && (err.status === 404 || String(err.message || "").includes("not found"))) {
          const prev = _jobs[localJob.job_id];
          if (prev && !prev._notified) {
            prev.status = "failed";
            prev.error = "后台任务状态已过期，请刷新页面确认最新数据";
            prev._notified = true;
            const h = _handlers[localJob.job_id] || _kindHandlers[prev.kind];
            if (h && typeof h.onError === "function") h.onError(prev);
            _emitJobEvent("failed", prev);
          }
        }
      }
    })
  );

  _persistJobs();
  renderGlobalJobDock();
}

export function registerAsyncJob(job, handlers = {}) {
  if (!job || !job.job_id) return null;
  _seq += 1;
  _jobs[job.job_id] = {
    ...job,
    _seq,
    _dismissed: false,
    _actionLabel: handlers.actionLabel || "",
    _notified: false,
  };
  if (handlers && Object.keys(handlers).length) {
    _handlers[job.job_id] = handlers;
  }
  _persistJobs();
  renderGlobalJobDock();
  if (job.status === "running") _ensurePoller();
  return _jobs[job.job_id];
}

export function getTrackedJobs() {
  return { ..._jobs };
}

export async function restoreRunningAsyncJobs(kindHandlers = {}) {
  setKindJobHandlers(kindHandlers);
  _hydrateStoredJobs();
  renderGlobalJobDock();

  try {
    const res = await apiFetch("/api/jobs?limit=8", { silentCost: true, skipBudgetConfirm: true });
    for (const j of res.items || []) {
      if (!j || !j.job_id) continue;
      if (j.status === "running") {
        if (!_jobs[j.job_id]) {
          const kh = _kindHandlers[j.kind] || {};
          registerAsyncJob(j, kh);
        } else {
          _jobs[j.job_id] = { ..._jobs[j.job_id], ...j, _dismissed: false };
        }
      } else if (_jobs[j.job_id] && _jobs[j.job_id].status === "running") {
        // Trigger one poll cycle to fetch full result & fire completion handler
        _ensurePoller();
      }
    }
  } catch {
    // Ignore silent restore errors on boot
  }

  if (Object.values(_jobs).some((j) => j && j.status === "running")) {
    _ensurePoller();
    pollActiveAsyncJobs();
  }
  _persistJobs();
  renderGlobalJobDock();
}

export function mountGlobalJobDock(kindHandlers = {}) {
  _ensureDockElement();
  return restoreRunningAsyncJobs(kindHandlers);
}
