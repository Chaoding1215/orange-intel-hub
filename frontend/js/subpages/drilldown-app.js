/**
 * Drilldown Subpage Controller.
 * Delegates async drilldown progress tracking to cross-page GlobalJobDock
 * (`registerAsyncJob` + `subscribeJobEvents`) so progress persists across pages.
 */

import { apiFetch, copyText, downloadTextFile, esc, formatEur, showToast } from "../core/api.js";
import { getTrackedJobs, registerAsyncJob, subscribeJobEvents } from "../core/job-dock.js";
import { getDefaultBuCode } from "../core/taxonomy-store.js";
import {
  buildAnalysisUrl,
  buildAuditUrl,
  cacheEventPreview,
  getCachedEventPreview,
  initWorkbenchShell,
  markEventReadLocal,
} from "../core/workbench-shell.js";
import {
  DD_VERDICT_META,
  renderDrilldownEntitiesHtml,
  renderDrilldownReportHtml,
  renderGlobalHistoryTableHtml,
} from "./drilldown-render.js";

const params = new URLSearchParams(window.location.search);
const STATE = {
  eventId: (params.get("event_id") || "").trim(),
  presetSourceId: (params.get("source_id") || "").trim(),
  presetDrilldownId: (params.get("drilldown_id") || "").trim(),
  event: null,
  extracted: null,
  selectedEntities: new Set(),
  report: null,
  activeEntityIdx: 0,
  showMd: false,
  activeJobId: "",
};

function setDrilldownSteps(activeStep, doneUpTo) {
  for (let i = 1; i <= 4; i += 1) {
    const el = document.getElementById(`dd-step-${i}`);
    if (!el) continue;
    el.className = "step-pill";
    if (i <= doneUpTo) el.classList.add("done");
    else if (i === activeStep) el.classList.add("active");
  }
}

function setRunButtonsDisabled(disabled) {
  const btnRun = document.getElementById("btn-dd-run");
  const btnForce = document.getElementById("btn-dd-force");
  const btnExt = document.getElementById("btn-dd-extract");
  if (btnRun) {
    btnRun.disabled = disabled;
    btnRun.textContent = disabled ? "⏳ 后台钻取运行中..." : "🔬 执行全流程定向钻取";
  }
  if (btnForce) btnForce.disabled = disabled;
  if (btnExt) btnExt.disabled = disabled;
}

function populateEventBanner(ev) {
  if (!ev) return;
  STATE.event = ev;
  document.title = `${ev.title || STATE.eventId} · 定向钻取 · Orange Intel Hub`;
  const titleEl = document.getElementById("dd-target-title");
  if (titleEl) titleEl.textContent = ev.title || STATE.eventId;
  const metaEl = document.getElementById("dd-target-meta");
  if (metaEl) {
    metaEl.textContent = `${ev.primary_bu || getDefaultBuCode()} · ${ev.published_date || ""} · 主信源: ${ev.source_name || "Source"} · 共 ${(ev.sources || []).length || 1} 条引用信源`;
  }

  const anaLink = document.getElementById("nav-analysis-link");
  if (anaLink) { anaLink.href = buildAnalysisUrl(STATE.eventId); anaLink.style.display = "inline-flex"; }
  const auditLink = document.getElementById("nav-audit-link");
  if (auditLink) { auditLink.href = buildAuditUrl(STATE.eventId); auditLink.style.display = "inline-flex"; }

  const srcSelect = document.getElementById("dd-source-select");
  if (!srcSelect) return;
  const srcs =
    ev.sources && ev.sources.length
      ? ev.sources
      : [{ source_id: "", source_name: ev.source_name || "当前主信源", role: "PRIMARY" }];
  const opts = [`<option value="">全事件综合信源（${srcs.length} 条）</option>`];
  srcs.forEach((s) => {
    if (s.source_id) {
      const roleTag = s.role === "PRIMARY" ? "主信源" : s.role === "CROSS_REFERENCE" ? "交叉引用" : "印证信源";
      opts.push(`<option value="${esc(s.source_id)}">[${roleTag}] ${esc(s.source_name || s.source_id)}</option>`);
    }
  });
  srcSelect.innerHTML = opts.join("");
  if (STATE.presetSourceId) srcSelect.value = STATE.presetSourceId;
}

async function refreshDrilldownHistorySelect(eventId, selectId = "") {
  const sel = document.getElementById("dd-history-select");
  if (!sel || !eventId) return;
  try {
    const res = await apiFetch(`/api/events/${encodeURIComponent(eventId)}/drilldowns`);
    const items = res.items || [];
    if (!items.length) {
      sel.innerHTML = `<option value="">📂 历史钻取记录（暂无）</option>`;
      return;
    }
    sel.innerHTML = [
      `<option value="">📂 历史钻取记录（${items.length} 份）</option>`,
      ...items.map((it) => {
        const ts = String(it.generated_at || "").slice(0, 16).replace("T", " ");
        const vm = DD_VERDICT_META[it.overall_verdict] || { icon: "📌" };
        return `<option value="${esc(it.drilldown_id)}">${vm.icon} ${esc(ts)} · ${esc((it.entities || []).slice(0, 2).join("/"))} (${it.lookback_days}d)</option>`;
      }),
    ].join("");
    if (selectId) sel.value = selectId;
  } catch {
    sel.innerHTML = `<option value="">📂 历史钻取记录</option>`;
  }
}

function renderDrilldownEntitiesStage() {
  const container = document.getElementById("dd-stage-entities");
  if (container) container.innerHTML = renderDrilldownEntitiesHtml(STATE.extracted, STATE.selectedEntities);
}

function renderDrilldownReportStage() {
  const report = STATE.report;
  const container = document.getElementById("dd-stage-report");
  const btnMd = document.getElementById("btn-dd-toggle-md");
  const btnCopy = document.getElementById("btn-dd-copy-md");
  const btnDl = document.getElementById("btn-dd-dl-md");

  if (!report) {
    if (container) container.innerHTML = "";
    if (btnMd) btnMd.style.display = "none";
    if (btnCopy) btnCopy.style.display = "none";
    if (btnDl) btnDl.style.display = "none";
    return;
  }

  if (btnMd) {
    btnMd.style.display = "inline-flex";
    btnMd.textContent = STATE.showMd ? "📊 返回结构化研判视图" : "📝 查看 Markdown 报告";
  }
  if (btnCopy) btnCopy.style.display = "inline-flex";
  if (btnDl) btnDl.style.display = "inline-flex";
  const hintEl = document.getElementById("dd-foot-hint");
  if (hintEl) {
    hintEl.textContent = `${report.from_cache ? "⚡ 缓存命中 · " : ""}归档路径：${report.markdown_path || "--"}`;
  }
  if (container) {
    container.innerHTML = renderDrilldownReportHtml(report, {
      activeEntityIdx: STATE.activeEntityIdx,
      showMd: STATE.showMd,
    });
  }
}

async function applyCompletedReport(report) {
  if (!report) return;
  if (!STATE.eventId && report.event_id) {
    STATE.eventId = report.event_id;
    const noEv = document.getElementById("dd-no-event-panel");
    const wb = document.getElementById("dd-workbench");
    if (noEv) noEv.style.display = "none";
    if (wb) wb.style.display = "block";
    try {
      const evRes = await apiFetch(`/api/events/${encodeURIComponent(STATE.eventId)}`);
      populateEventBanner(evRes.event);
    } catch {
      populateEventBanner({ event_id: STATE.eventId, title: report.topic_focus || STATE.eventId });
    }
  }
  STATE.report = report;
  STATE.extracted = {
    topic_focus: report.topic_focus,
    topic_keywords: report.topic_keywords || [],
    source_core_consensus: report.source_core_consensus,
    entities: report.extracted_entities || [],
    analysis_mode: (report.stats || {}).analysis_mode || "heuristic",
  };
  STATE.selectedEntities = new Set((report.entity_reports || []).map((r) => r.entity_name));
  STATE.activeEntityIdx = 0;
  STATE.showMd = false;

  setDrilldownSteps(0, 4);
  renderDrilldownEntitiesStage();
  renderDrilldownReportStage();
  if (STATE.eventId) await refreshDrilldownHistorySelect(STATE.eventId, report.drilldown_id || "");
}

async function loadSelectedSavedDrilldown(drilldownId) {
  if (!drilldownId) return;
  const reportEl = document.getElementById("dd-stage-report");
  if (reportEl) reportEl.innerHTML = `<div class="empty-state" style="padding:22px"><span class="spinner"></span> 正在加载历史钻取报告...</div>`;
  try {
    const report = await apiFetch(`/api/drilldowns/${encodeURIComponent(drilldownId)}`);
    await applyCompletedReport(report);
    showToast("已加载历史定向钻取报告", "success");
  } catch (err) {
    if (reportEl) reportEl.innerHTML = `<div class="empty-state">加载历史报告失败：${esc(err.message)}</div>`;
  }
}

function toggleDrilldownEntitySelection(entityName, checked) {
  if (checked) STATE.selectedEntities.add(entityName);
  else STATE.selectedEntities.delete(entityName);
  renderDrilldownEntitiesStage();
}

async function previewDrilldownEntities() {
  if (!STATE.eventId) return;
  const btn = document.getElementById("btn-dd-extract");
  btn.disabled = true;
  btn.textContent = "⏳ 识别关键实体中...";
  setDrilldownSteps(1, 0);
  try {
    const res = await apiFetch(`/api/events/${encodeURIComponent(STATE.eventId)}/drilldown/entities`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_id: document.getElementById("dd-source-select").value || null,
        topic_override: document.getElementById("dd-topic-override").value.trim() || null,
        max_entities: 4,
      }),
    });
    STATE.extracted = res;
    STATE.selectedEntities = new Set((res.entities || []).slice(0, 3).map((e) => e.entity_name));
    setDrilldownSteps(2, 1);
    renderDrilldownEntitiesStage();
    showToast(`已识别 ${(res.entities || []).length} 个关键实体，可勾选后执行一年时间线钻取`, "success");
  } catch (err) {
    setDrilldownSteps(0, 0);
    showToast(`实体识别失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "① 识别关键实体与观点";
  }
}

function _renderRunningProgress(job) {
  const reportEl = document.getElementById("dd-stage-report");
  if (!reportEl) return;
  const pct = Math.min(92, Math.max(15, Number(job.progress || 20)));
  const stepIdx = pct < 40 ? 2 : pct < 70 ? 3 : 4;
  setDrilldownSteps(stepIdx, stepIdx - 1);
  const liveCostStr =
    job.live_cost_eur != null && Number(job.live_cost_eur) > 0
      ? ` · 当前累计 LLM 成本 ${formatEur(job.live_cost_eur)}（${Number(job.live_calls || 0)} 次调用）`
      : "";
  reportEl.innerHTML = `
    <div class="empty-state" style="padding:30px 18px">
      <div style="margin-bottom:8px"><span class="spinner"></span> ${esc(job.stage || "正在执行四步定向钻取...")}</div>
      <div style="font-size:11.5px;color:var(--text-muted)">后台任务已接入跨页任务托盘（切换看板或其他子页不中断）${esc(liveCostStr)}</div>
      <div class="dd-progress-bar"><div class="dd-progress-fill" style="width:${pct}%"></div></div>
    </div>
  `;
}

function _matchesCurrentDrilldown(job) {
  if (!job || job.kind !== "drilldown") return false;
  if (STATE.activeJobId && job.job_id === STATE.activeJobId) return true;
  const evId = (job.meta && job.meta.event_id) || (job.result && job.result.event_id) || "";
  return Boolean(STATE.eventId && evId === STATE.eventId);
}

async function runSourceDrilldown(forceRefresh = false) {
  if (!STATE.eventId) return;
  setRunButtonsDisabled(true);
  setDrilldownSteps(2, 1);
  _renderRunningProgress({
    stage: "正在启动后台四步定向钻取：识别实体 → 检索过去一年本地归档与实时联网发声 → 构建时间线与一致性/冲突归因...",
    progress: 15,
  });

  try {
    const focusEntities = [...STATE.selectedEntities];
    const payload = {
      source_id: document.getElementById("dd-source-select").value || null,
      focus_entities: focusEntities,
      topic_override: document.getElementById("dd-topic-override").value.trim() || null,
      lookback_days: Number(document.getElementById("dd-lookback-select").value || 365),
      max_entities: Math.max(3, Math.min(5, focusEntities.length || 3)),
      enable_web_trace: Boolean(document.getElementById("dd-enable-web").checked),
      force_refresh: Boolean(forceRefresh),
    };
    const job = await apiFetch(`/api/events/${encodeURIComponent(STATE.eventId)}/drilldown/async`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    STATE.activeJobId = job.job_id;
    registerAsyncJob(job, {
      actionLabel: "查看报告",
      onComplete: async (doneJob) => {
        setRunButtonsDisabled(false);
        if (doneJob.result) {
          await applyCompletedReport(doneJob.result);
          showToast(
            doneJob.result.from_cache
              ? "已命中同参数历史钻取缓存（可点击「🔄 强制重跑」刷新）"
              : `定向钻取完成并已归档至 ${doneJob.result.markdown_path || "归档库"}`,
            "success"
          );
        }
      },
      onError: (errJob) => {
        setRunButtonsDisabled(false);
        setDrilldownSteps(0, 0);
        const reportEl = document.getElementById("dd-stage-report");
        if (reportEl) reportEl.innerHTML = `<div class="empty-state">定向钻取失败：${esc(errJob.error || "未知错误")}</div>`;
        showToast(`定向钻取失败：${errJob.error || "未知错误"}`, "error");
      },
    });
    showToast("已启动后台信源深度钻取（跨页任务托盘持续追踪）", "info");
  } catch (err) {
    setRunButtonsDisabled(false);
    setDrilldownSteps(0, 0);
    const reportEl = document.getElementById("dd-stage-report");
    if (reportEl) reportEl.innerHTML = `<div class="empty-state">定向钻取启动失败：${esc(err.message)}</div>`;
    showToast(`定向钻取启动失败：${err.message}`, "error");
  }
}

async function loadGlobalHistoryList() {
  const box = document.getElementById("dd-global-history-list");
  if (!box) return;
  try {
    const res = await apiFetch("/api/drilldowns");
    box.innerHTML = renderGlobalHistoryTableHtml(res.items || []);
  } catch (err) {
    box.innerHTML = `<div class="empty-state">加载历史钻取列表失败：${esc(err.message)}</div>`;
  }
}

Object.assign(window, {
  previewDrilldownEntities,
  runSourceDrilldown,
  loadSelectedSavedDrilldown,
  toggleDrilldownEntitySelection,
  selectDrilldownEntityTab: (idx) => { STATE.activeEntityIdx = idx; renderDrilldownReportStage(); },
  toggleDrilldownMarkdownView: () => { STATE.showMd = !STATE.showMd; renderDrilldownReportStage(); },
  copyPhraseChip: (text) => copyText(text, "已复制观点短语"),
  copyDrilldownMarkdown: () => { if (STATE.report && STATE.report.markdown) copyText(STATE.report.markdown, "已复制完整定向钻取 Markdown 报告"); },
  downloadDrilldownMarkdown: () => { if (STATE.report && STATE.report.markdown) downloadTextFile(`${STATE.report.drilldown_id || "source-drilldown"}.md`, STATE.report.markdown); },
  prepareCrossPageNav: () => { if (STATE.event) cacheEventPreview(STATE.event); },
});

subscribeJobEvents((type, job) => {
  if (!_matchesCurrentDrilldown(job)) return;
  if (type === "progress" && job.status === "running") {
    STATE.activeJobId = job.job_id;
    setRunButtonsDisabled(true);
    _renderRunningProgress(job);
  } else if (type === "completed") {
    setRunButtonsDisabled(false);
    if (job.result && (!STATE.report || STATE.report.drilldown_id !== job.result.drilldown_id)) {
      applyCompletedReport(job.result);
    }
  } else if (type === "failed") {
    setRunButtonsDisabled(false);
    setDrilldownSteps(0, 0);
  }
});

async function init() {
  await initWorkbenchShell({
    isSubpage: true,
    kindHandlers: {
      drilldown: {
        actionLabel: "打开报告",
        onComplete: async (job) => {
          if (_matchesCurrentDrilldown(job) && job.result) {
            setRunButtonsDisabled(false);
            await applyCompletedReport(job.result);
          }
        },
        onAction: async (job) => {
          if (job.result) await applyCompletedReport(job.result);
        },
      },
    },
  });

  if (!STATE.eventId && !STATE.presetDrilldownId) {
    document.getElementById("dd-workbench").style.display = "none";
    document.getElementById("dd-no-event-panel").style.display = "block";
    await loadGlobalHistoryList();
    return;
  }

  if (STATE.eventId) {
    markEventReadLocal(STATE.eventId);
    const cached = getCachedEventPreview(STATE.eventId);
    if (cached) populateEventBanner(cached);

    const runningMatch = Object.values(getTrackedJobs()).find((j) => j && j.status === "running" && _matchesCurrentDrilldown(j));
    if (runningMatch) {
      STATE.activeJobId = runningMatch.job_id;
      setRunButtonsDisabled(true);
      _renderRunningProgress(runningMatch);
    } else {
      document.getElementById("dd-stage-report").innerHTML = `
        <div class="empty-state" style="padding:28px 18px">
          点击上方 <strong>「① 识别关键实体与观点」</strong> 可先预览并勾选聚焦实体，或直接点击 <strong>「🔬 执行全流程定向钻取」</strong> 自动完成过去一年时间线演进与共识/冲突归因。
        </div>
      `;
    }

    const evPromise = apiFetch(`/api/events/${encodeURIComponent(STATE.eventId)}`)
      .then((res) => { cacheEventPreview(res.event); populateEventBanner(res.event); })
      .catch((err) => {
        if (!cached) {
          document.getElementById("dd-target-title").textContent = STATE.eventId;
          document.getElementById("dd-target-meta").textContent = `加载情报详情失败：${err.message}`;
        }
      });
    await Promise.all([evPromise, refreshDrilldownHistorySelect(STATE.eventId, STATE.presetDrilldownId)]);
  }

  if (STATE.presetDrilldownId) {
    await loadSelectedSavedDrilldown(STATE.presetDrilldownId);
  }
}

init();
