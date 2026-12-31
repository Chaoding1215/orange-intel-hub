/**
 * Scoped Refresh Workflow: Scope Detection, Review/Keyword Wall Modal,
 * Async Submission to GlobalJobDock, and Refresh Source-Audit Result Modal.
 */

import { apiFetch, esc, formatEur, formatTime, jsArg, safeHttpUrl, showToast } from "../core/api.js";
import { registerAsyncJob } from "../core/job-dock.js";
import { findSubUnit, getBuLabel } from "../core/taxonomy-store.js";
import { APP, closeModal, formatDurationZh, openModal } from "./state.js";
import { getWatchlistById } from "./watchlist-strip.js";

export function formatLookbackLabelZh(days) {
  const d = Number(days || 7);
  return d >= 365 ? `近 1 年（${d} 天）` : `最近 ${d} 天`;
}

export function getCurrentRefreshScope() {
  const rawTax = APP.dashboard && APP.dashboard.taxonomy;
  const suCfg = APP.selectedSubUnit ? findSubUnit(APP.selectedSubUnit, APP.selectedBU !== "ALL" ? APP.selectedBU : null, rawTax) : null;
  const suCode = suCfg ? suCfg.code : null;
  const suShort = suCfg ? (suCfg.short_label || suCfg.label || suCfg.code) : "";

  if (APP.selectedWatchlistId) {
    const wl = getWatchlistById(APP.selectedWatchlistId);
    return {
      scope_type: "watchlist",
      bu: (wl && wl.primary_bu) || "ALL",
      sub_unit: suCode,
      watchlist_id: APP.selectedWatchlistId,
      label: "刷新当前热点",
      tooltip: `点击复核检索词并定向刷新热点「${(wl && wl.title) || APP.selectedWatchlistId}」`,
    };
  }

  if (APP.liveSelectedIds.size > 0) {
    const ids = [...APP.liveSelectedIds];
    return {
      scope_type: "filtered_subset",
      bu: APP.selectedBU,
      sub_unit: suCode,
      event_ids: ids,
      matched_count: ids.length,
      label: `刷新已勾选 (${ids.length}条)`,
      tooltip: `点击复核检索词并对已勾选的 ${ids.length} 条情报关联议题执行定向刷新`,
    };
  }

  const kw = (document.getElementById("live-keyword")?.value || "").trim();
  const heat = document.getElementById("live-heat")?.value || "ALL";
  const minImp = Number(document.getElementById("live-importance")?.value || 1);
  const minDensity = Number(document.getElementById("live-density")?.value || 0);
  const chan = document.getElementById("live-channel")?.value || "ALL";
  const readState = document.getElementById("live-read-state")?.value || "ALL";

  const hasFilter = Boolean(
    kw || APP.selectedDims.size > 0 || APP.selectedSourceKey || APP.selectedDate ||
    chan !== "ALL" || APP.onlyMultiSource || APP.onlyPdf || heat !== "ALL" ||
    minImp > 1 || minDensity > 0 || readState !== "ALL"
  );

  if (hasFilter) {
    const vis = APP.lastFilteredEvents || [];
    return {
      scope_type: "filtered_subset",
      bu: APP.selectedBU,
      sub_unit: suCode,
      keyword: kw || null,
      dimensions: [...APP.selectedDims],
      source_name: APP.selectedSourceLabel || null,
      source_channel: chan,
      date_filter: APP.selectedDate || null,
      only_multi_source: APP.onlyMultiSource,
      only_pdf: APP.onlyPdf,
      event_ids: vis.slice(0, 8).map((e) => e.event_id),
      matched_count: vis.length,
      label: suShort ? `刷新 ${suShort} 子集 (${vis.length}条)` : `刷新筛选子集 (${vis.length}条)`,
      tooltip: `点击复核检索词并对当前筛选子集（${vis.length} 条）执行定向刷新`,
    };
  }

  if (suCfg && APP.selectedBU && APP.selectedBU !== "ALL") {
    return {
      scope_type: "sub_unit",
      bu: APP.selectedBU,
      sub_unit: suCode,
      label: `刷新 ${APP.selectedBU} · ${suShort}`,
      tooltip: `点击复核检索词并定向刷新 ${APP.selectedBU} · ${suCfg.label || suShort}`,
    };
  }

  if (APP.selectedBU && APP.selectedBU !== "ALL") {
    return {
      scope_type: "bu",
      bu: APP.selectedBU,
      sub_unit: null,
      label: `刷新 ${APP.selectedBU} 板块`,
      tooltip: `点击复核检索词并对 ${APP.selectedBU} (${getBuLabel(APP.selectedBU)}) 板块执行定向刷新`,
    };
  }
  return null;
}

export function updateRefreshButtonLabel() {
  const btn = document.getElementById("btn-refresh");
  if (!btn || APP.refreshInProgress) return;
  const scope = getCurrentRefreshScope();
  if (!scope) {
    btn.disabled = true;
    btn.textContent = "🔄 请先选定刷新范围";
    btn.title = "未选定范围时不可点击：请先选择业务板块、点击热点卡片、设置筛选条件或勾选情报子集";
  } else {
    btn.disabled = false;
    btn.textContent = `🔄 ${scope.label}`;
    btn.title = scope.tooltip;
  }
}

export function renderRefreshKeywordWall() {
  const wall = document.getElementById("refresh-kw-wall");
  if (!wall) return;
  const kws = APP.pendingRefreshKeywords || [];
  if (!kws.length) {
    wall.innerHTML = `<span style="font-size:11.5px;color:var(--text-muted)">（当前无自定义关键词，将按默认范围或下方补充焦点检索）</span>`;
    return;
  }
  wall.innerHTML = kws
    .map((kw, idx) => `<span class="rf-kw-chip"><span>${esc(kw)}</span><button type="button" onclick="removeRefreshKeyword(${idx})" title="移除">×</button></span>`)
    .join("");
}

export function removeRefreshKeyword(idx) {
  APP.pendingRefreshKeywords.splice(idx, 1);
  renderRefreshKeywordWall();
  repreviewRefreshEstimate();
}

export function addRefreshKeywordFromInput() {
  const inp = document.getElementById("refresh-kw-add-input");
  if (!inp) return;
  const raw = inp.value.trim();
  if (!raw) return;
  const parts = raw.split(/[,，;\n]+/).map((s) => s.trim()).filter(Boolean);
  const existingLow = new Set((APP.pendingRefreshKeywords || []).map((k) => k.toLowerCase()));
  parts.forEach((p) => {
    if (!existingLow.has(p.toLowerCase())) {
      APP.pendingRefreshKeywords.push(p);
      existingLow.add(p.toLowerCase());
    }
  });
  inp.value = "";
  renderRefreshKeywordWall();
  repreviewRefreshEstimate();
}

export function resetRefreshKeywordsToDefault() {
  APP.pendingRefreshKeywords = [...(APP.pendingRefreshDefaultKeywords || [])];
  renderRefreshKeywordWall();
  repreviewRefreshEstimate();
}

function getPendingRefreshOverrides() {
  const cur = (APP.pendingRefreshKeywords || []).map((k) => String(k).trim()).filter(Boolean);
  const def = (APP.pendingRefreshDefaultKeywords || []).map((k) => String(k).trim()).filter(Boolean);
  const kwChanged = cur.length !== def.length || cur.some((k, i) => k !== def[i]);
  const extraFocus = (document.getElementById("refresh-extra-focus")?.value || "").trim();
  const lookbackDays = Number(document.getElementById("refresh-lookback-days")?.value || 7);
  const includeDefaultQueries = Boolean(document.getElementById("refresh-include-defaults")?.checked);
  return {
    custom_keywords: kwChanged ? cur : [],
    extra_focus: extraFocus || null,
    lookback_days: Number.isFinite(lookbackDays) && lookbackDays > 0 ? lookbackDays : 7,
    include_default_queries: includeDefaultQueries,
  };
}

export function renderRefreshEstimateModal(est, isInitial = true) {
  if (isInitial) {
    APP.pendingRefreshDefaultKeywords = [...(est.default_keywords || [])];
    APP.pendingRefreshKeywords = [...(est.applied_keywords || est.default_keywords || [])];
    const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
    setVal("refresh-extra-focus", est.extra_focus || "");
    setVal("refresh-kw-add-input", "");
    setVal("refresh-lookback-days", String(est.lookback_days || 7));
    const incDefEl = document.getElementById("refresh-include-defaults");
    if (incDefEl) incDefEl.checked = Boolean(est.include_default_queries);
  }

  const scopeEl = document.getElementById("refresh-est-scope");
  const durEl = document.getElementById("refresh-est-duration");
  const durLbl = document.getElementById("refresh-est-duration-label");
  const banner = document.getElementById("refresh-est-banner");
  const overBox = document.getElementById("refresh-overlimit-box");

  if (scopeEl) scopeEl.textContent = est.scope_label || "--";
  if (durEl) durEl.textContent = `约 ${formatDurationZh(est.estimated_seconds)} (${est.estimated_seconds}s)`;

  if (est.exceeds_limit) {
    if (banner) {
      banner.style.background = "var(--accent-brand-soft)";
      banner.style.borderColor = "var(--accent-brand-border)";
      banner.style.borderLeftColor = "var(--accent-brand)";
    }
    if (durEl) durEl.style.color = "var(--accent-brand-text)";
    if (durLbl) durLbl.textContent = "预估总耗时（超过 2 分钟建议阈值）";
    if (overBox) overBox.style.display = "block";
  } else {
    if (banner) {
      banner.style.background = "var(--bg-elevated)";
      banner.style.borderColor = "var(--border-strong)";
      banner.style.borderLeftColor = "var(--status-info)";
    }
    if (durEl) durEl.style.color = "var(--status-info)";
    if (durLbl) durLbl.textContent = "预估总耗时（建议阈值 ≤ 2 分钟）";
    if (overBox) overBox.style.display = "none";
  }

  renderRefreshKeywordWall();

  const modeBadge = document.getElementById("refresh-focus-mode-badge");
  if (modeBadge) {
    const lbLbl = formatLookbackLabelZh(est.lookback_days || 7);
    if (est.focus_only_mode) {
      modeBadge.className = "rf-mode-pill focus-only";
      modeBadge.textContent = `🎯 聚焦优先模式 · ${lbLbl}`;
    } else if (est.extra_focus) {
      modeBadge.className = "rf-mode-pill";
      modeBadge.textContent = `🔀 补充焦点 + 默认词叠加 · ${lbLbl}`;
    } else {
      modeBadge.className = "rf-mode-pill";
      modeBadge.textContent = `🌐 常规范围模式 · ${lbLbl}`;
    }
  }

  const semEl = document.getElementById("refresh-semantic-intent");
  if (semEl) semEl.textContent = est.semantic_intent || "按当前选定范围执行多语种高密度情报采集";

  const qBox = document.getElementById("refresh-queries-preview");
  const qList = est.queries_preview || [];
  if (qBox) {
    qBox.innerHTML = qList.length
      ? qList.map((item) => `<div class="rf-query-row"><span class="rf-lang-tag">${esc(item.lang || "en")}</span><span>${esc(item.q || "")}</span></div>`).join("")
      : `<div style="font-size:11.5px;color:var(--text-muted)">将依据当前范围默认策略执行采集</div>`;
  }

  const bdEl = document.getElementById("refresh-est-breakdown");
  if (bdEl) {
    bdEl.innerHTML = (est.breakdown || [])
      .map((row) => `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px"><span style="color:var(--text-secondary)">• ${esc(row.step)}</span><span style="font-family:var(--font-mono);font-weight:700">${row.seconds > 0 ? `~${row.seconds}s` : "跳过"}</span></div>`)
      .join("");
  }

  const costEst = est.cost_estimate || null;
  const costEl = document.getElementById("refresh-est-cost");
  const costLbl = document.getElementById("refresh-est-cost-label");
  const warnBox = document.getElementById("refresh-budget-warn-box");
  const warnTxt = document.getElementById("refresh-budget-warn-text");
  const costBdEl = document.getElementById("refresh-est-cost-breakdown");
  if (costEst && costEl) {
    const highEur = Number(costEst.estimated_high_eur ?? costEst.estimated_eur ?? 0);
    const midEur = Number(costEst.estimated_eur ?? 0);
    const thr = Number(costEst.confirm_threshold_eur ?? 1.0);
    costEl.textContent = `${formatEur(midEur)}（上界 ${formatEur(highEur)}）`;
    costEl.style.color = costEst.requires_confirmation ? "var(--status-danger)" : "var(--status-success)";
    if (costLbl) costLbl.textContent = costEst.requires_confirmation ? `预计 LLM 成本（超 €${thr.toFixed(2)} 需确认）` : `预计 LLM 成本（阈值 ≤ €${thr.toFixed(2)}）`;
    if (warnBox) {
      warnBox.style.display = costEst.requires_confirmation ? "block" : "none";
      if (warnTxt && costEst.requires_confirmation) {
        warnTxt.textContent = `⚠️ 本次保守上界成本约 ${formatEur(highEur)}（超过 €${thr.toFixed(2)} 确认阈值），执行前将弹出二次确认。`;
      }
    }
    if (costBdEl) {
      const cSteps = Array.isArray(costEst.breakdown) ? costEst.breakdown : [];
      costBdEl.innerHTML = cSteps.length
        ? `<div style="font-weight:700;color:var(--text-secondary);margin-bottom:2px">💰 LLM 成本预测明细（预计 ${Number(costEst.total_estimated_calls || 0)} 次调用）：</div>` +
          cSteps.map((s) => `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px"><span style="color:var(--text-secondary)">• ${esc(s.step)} <code style="font-size:11px;color:var(--text-muted)">(${esc(s.model)})</code></span><span style="font-family:var(--font-mono);font-weight:700">${formatEur(s.cost_eur)}</span></div>`).join("")
        : `<div style="color:var(--text-muted)">无预计付费 LLM 调用（€0.00）</div>`;
    }
  } else {
    if (costEl) costEl.textContent = "--";
    if (warnBox) warnBox.style.display = "none";
    if (costBdEl) costBdEl.innerHTML = "";
  }

  const sugEl = document.getElementById("refresh-est-suggestions");
  if (sugEl) {
    const sugs = est.narrowing_suggestions || ["点击单张热点卡片或细分板块子网定向刷新（预计约 45 秒）", "填写补充焦点即可进入聚焦优先模式"];
    sugEl.innerHTML = sugs.map((s) => `<li>${esc(s)}</li>`).join("");
  }

  const fastBtn = document.getElementById("btn-confirm-fast-refresh");
  const fastSec = Number(est.fast_mode_estimated_seconds || 0);
  if (fastBtn) {
    if (fastSec > 0 && fastSec < Number(est.estimated_seconds || 0)) {
      fastBtn.style.display = "inline-flex";
      fastBtn.textContent = `⚡ 快速定向刷新（约 ${formatDurationZh(fastSec)}）`;
    } else {
      fastBtn.style.display = "none";
    }
  }
}

export async function repreviewRefreshEstimate() {
  const scope = APP.pendingRefreshScope;
  if (!scope) return;
  const btn = document.getElementById("btn-refresh-repreview");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 更新预览中...";
  }
  try {
    const est = await apiFetch("/api/refresh/estimate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...scope, ...getPendingRefreshOverrides() }),
    });
    if (est && est.valid_scope) {
      APP.pendingRefreshEstimate = est;
      renderRefreshEstimateModal(est, false);
    }
  } catch (err) {
    showToast(`更新检索预览失败: ${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔄 刷新语义与查询预览";
    }
  }
}

export async function triggerRefresh() {
  const scope = getCurrentRefreshScope();
  if (!scope) {
    showToast("请先选定业务板块、子网/条线、热点卡片、筛选条件或勾选子集后再刷新", "error");
    updateRefreshButtonLabel();
    return;
  }
  const btn = document.getElementById("btn-refresh");
  APP.refreshInProgress = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 加载刷新复核...";
  }
  try {
    const est = await apiFetch("/api/refresh/estimate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(scope),
    });
    APP.refreshInProgress = false;
    updateRefreshButtonLabel();
    if (!est.valid_scope) return showToast(est.reason || "未选定有效刷新范围", "error");
    APP.pendingRefreshScope = scope;
    APP.pendingRefreshEstimate = est;
    renderRefreshEstimateModal(est, true);
    openModal("modal-refresh-estimate");
  } catch (err) {
    APP.refreshInProgress = false;
    updateRefreshButtonLabel();
    showToast(`加载刷新复核失败: ${err.message}`, "error");
  }
}

export async function confirmScopedRefresh(fastMode = false) {
  const baseScope = APP.pendingRefreshScope;
  const est = APP.pendingRefreshEstimate;
  if (!baseScope) return;
  const finalScope = { ...baseScope, ...getPendingRefreshOverrides() };
  closeModal("modal-refresh-estimate");
  APP.pendingRefreshScope = null;
  APP.pendingRefreshEstimate = null;
  await executeScopedRefresh(finalScope, est, fastMode, true);
}

export async function executeScopedRefresh(scope, est, fastMode, confirmedOverLimit) {
  const btn = document.getElementById("btn-refresh");
  const prog = document.getElementById("refresh-progress");
  const progText = document.getElementById("refresh-progress-text");
  const label = (est && est.scope_label) || scope.label || "选定范围";
  const focusSuffix = scope.extra_focus ? ` · 聚焦「${scope.extra_focus.slice(0, 18)}」` : "";
  const lbLbl = formatLookbackLabelZh(scope.lookback_days || (est && est.lookback_days) || 7);
  const estSec = fastMode && est && est.fast_mode_estimated_seconds ? est.fast_mode_estimated_seconds : (est && est.estimated_seconds) || 45;

  APP.refreshInProgress = true;
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 后台刷新中..."; }
  if (prog && progText) {
    prog.classList.add("visible");
    progText.textContent = `后台定向刷新「${label}${focusSuffix}」（${lbLbl} · 预计约 ${formatDurationZh(estSec)}）...`;
  }

  try {
    const job = await apiFetch("/api/refresh/async", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...scope, fast_mode: Boolean(fastMode), confirmed_over_limit: Boolean(confirmedOverLimit) }),
    });
    showToast(`已启动后台定向刷新「${label}」，切换任意子页均可持续追踪进度`, "info");
    registerAsyncJob(job, {
      actionLabel: "📋 查看明细",
      onComplete: async (done) => {
        const res = done.result || {};
        APP.refreshInProgress = false;
        updateRefreshButtonLabel();
        if (prog) prog.classList.remove("visible");
        APP.lastRefreshResult = { ...res, run_at: (res.state && res.state.last_run_at) || new Date().toISOString() };
        showToast(`定向刷新完成（${res.scope_label || label}）：新增 ${res.new_events_count || 0} 条，合并 ${res.merged_events_count || 0} 条`, "success");
        await APP.hooks.loadDashboard?.();
      },
      onError: (fail) => {
        APP.refreshInProgress = false;
        updateRefreshButtonLabel();
        if (prog) prog.classList.remove("visible");
        showToast(`刷新失败: ${fail.error || "未知错误"}`, "error");
      },
      onAction: () => {
        if (APP.lastRefreshResult) openRefreshResultModal(APP.lastRefreshResult);
      },
    });
  } catch (err) {
    APP.refreshInProgress = false;
    updateRefreshButtonLabel();
    if (prog) prog.classList.remove("visible");
    if (!err.budgetCancelled) showToast(`启动刷新失败: ${err.message}`, "error");
  }
}

export function openRefreshResultModal(audit) {
  if (!audit) return;
  const summaryEl = document.getElementById("refresh-res-summary");
  const metaBadgesEl = document.getElementById("refresh-res-meta-badges");
  const queriesEl = document.getElementById("refresh-res-queries");
  const titleEl = document.getElementById("refresh-res-sources-title");
  const listEl = document.getElementById("refresh-res-sources");

  const newCnt = Number(audit.new_events_count || 0);
  const mergedCnt = Number(audit.merged_events_count || 0);
  const totalAdded = newCnt + mergedCnt;
  const lbLbl = formatLookbackLabelZh(audit.lookback_days || 7);
  const extraFocus = String(audit.extra_focus || "").trim();
  const queries = Array.isArray(audit.executed_queries) ? audit.executed_queries : [];
  const sources = Array.isArray(audit.added_sources) ? audit.added_sources : [];
  const runAt = audit.run_at ? formatTime(audit.run_at) : "刚刚";

  if (summaryEl) {
    summaryEl.style.borderLeftColor = totalAdded > 0 ? "var(--status-success)" : "var(--status-info)";
    summaryEl.innerHTML = `
      <div>
        <div style="font-size:11px;color:var(--text-secondary);font-weight:700">执行范围 · ${esc(runAt)} · ${esc(audit.search_provider || "tavily+brave")}</div>
        <div style="font-size:13.5px;font-weight:800;margin-top:2px">${esc(audit.scope_label || "--")}</div>
        ${extraFocus ? `<div style="font-size:12px;color:var(--accent-brand-text);margin-top:3px;font-weight:700">🎯 补充焦点：${esc(extraFocus)}</div>` : ""}
      </div>
      <div style="text-align:right">
        <div style="font-size:11px;color:var(--text-secondary)">本轮入库结果</div>
        <div style="font-size:16px;font-weight:800;color:${totalAdded > 0 ? "var(--status-success)" : "var(--text-primary)"};font-family:var(--font-mono)">新增 ${newCnt} · 合并 ${mergedCnt}</div>
      </div>
    `;
  }
  if (metaBadgesEl) {
    const focusBadge = audit.focus_only_mode ? `<span class="rf-mode-pill focus-only">🎯 聚焦优先</span>` : (extraFocus ? `<span class="rf-mode-pill">🔀 叠加默认词</span>` : "");
    metaBadgesEl.innerHTML = `${focusBadge}<span class="rf-mode-pill">🕒 ${esc(lbLbl)}</span>`;
  }
  if (queriesEl) {
    queriesEl.innerHTML = queries.length
      ? queries.map((q, idx) => `<div class="rf-query-row"><span class="rf-lang-tag">Q${idx + 1}</span><span>${esc(typeof q === "string" ? q : (q.q || ""))}</span></div>`).join("")
      : `<div style="font-size:11.5px;color:var(--text-muted)">未记录到外部检索查询</div>`;
  }
  if (titleEl) titleEl.textContent = `本轮新增 / 合并信源明细（共 ${sources.length} 条）`;
  if (listEl) {
    listEl.innerHTML = sources.length
      ? sources.map((src, idx) => {
          const safeUrl = safeHttpUrl(src.original_url);
          const pubStr = src.published_date || (src.published_at ? String(src.published_at).slice(0, 10) : "--");
          return `
            <div class="rf-audit-src-row">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <span style="font-family:var(--font-mono);font-size:11px;font-weight:800;color:var(--text-muted)">#${idx + 1}</span>
                  <span class="badge ${src.action === "merged" ? "badge-watching" : "badge-active"}">${src.action === "merged" ? "合并佐证" : "新增事件"}</span>
                  ${src.in_active_30d === false ? `<span class="badge badge-cooling">🗄️ 归入历史月档</span>` : ""}
                  <span style="font-size:11.5px;font-weight:700;color:var(--status-info)">${esc(src.source_name || "Web Source")}</span>
                  <span style="font-size:11px;color:var(--text-muted);font-family:var(--font-mono)">${esc(pubStr)}</span>
                </div>
                <div style="display:flex;align-items:center;gap:6px">
                  ${src.event_id ? `<button type="button" class="btn btn-xs btn-outline" onclick="closeModal('modal-refresh-result');openAuditDrawer(${jsArg(src.event_id)})">📄 查看归档</button>` : ""}
                  ${safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs btn-outline">原文 ↗</a>` : ""}
                </div>
              </div>
              <div style="font-size:12.5px;font-weight:700">${esc(src.event_title || "--")}</div>
              ${safeUrl ? `<div style="font-size:11px;color:var(--text-muted);font-family:var(--font-mono);word-break:break-all">${esc(safeUrl)}</div>` : ""}
            </div>
          `;
        }).join("")
      : `<div style="padding:14px;border-radius:8px;background:var(--bg-elevated);border:1px dashed var(--border-strong);font-size:12.5px;color:var(--text-secondary)">本轮未发现新的高密度未去重信源。</div>`;
  }
  openModal("modal-refresh-result");
}

export function openLastRefreshAuditModal() {
  if (APP.lastRefreshResult) return openRefreshResultModal(APP.lastRefreshResult);
  const st = (APP.dashboard && APP.dashboard.state) || {};
  openRefreshResultModal({
    scope_label: st.last_scope_label || st.last_bu_filter || "最近一次刷新",
    extra_focus: st.last_extra_focus || "",
    lookback_days: st.last_lookback_days || 7,
    include_default_queries: Boolean(st.last_include_default_queries),
    focus_only_mode: Boolean(st.last_extra_focus && !st.last_include_default_queries),
    executed_queries: st.last_executed_queries || [],
    added_sources: st.last_added_sources || [],
    new_events_count: st.last_new_events_count || 0,
    merged_events_count: st.last_merged_events_count || 0,
    search_provider: st.last_search_provider || "tavily+brave",
    run_at: st.last_run_at || "",
  });
}
