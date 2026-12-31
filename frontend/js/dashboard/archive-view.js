/**
 * Historical Archive View: DuckDB Month-Pruned + Semantic Rerank Hybrid Recall,
 * Dynamic 3-Axis Filter Summary, Sort/Pagination, Timeline/Table Modes, Brief Export.
 */

import { apiFetch, esc, jsArg, showToast, starsHtml } from "../core/api.js";
import { getBuBadgeClass, getChannelLabel, getDimensionLabel } from "../core/taxonomy-store.js";
import { openBriefPage } from "../core/workbench-shell.js";
import { APP, saveDashboardNavState, savePrefs } from "./state.js";

export function markArchiveFiltersDirty() {
  const hint = document.getElementById("arch-dirty-hint");
  if (hint && APP.archiveQueriedOnce) hint.style.display = "inline-flex";
}

export function clearArchiveFiltersDirty() {
  const hint = document.getElementById("arch-dirty-hint");
  if (hint) hint.style.display = "none";
}

export function resetArchiveFilters() {
  const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
  setVal("arch-bu", "ALL");
  setVal("arch-dim", "ALL");
  setVal("arch-channel", "ALL");
  setVal("arch-date-from", "");
  setVal("arch-date-to", "");
  setVal("arch-min-imp", "1");
  setVal("arch-keyword", "");
  setVal("arch-semantic", "");
  const incEl = document.getElementById("arch-include-related");
  if (incEl) incEl.checked = false;
  APP.pendingArchDim = null;
  clearArchiveFiltersDirty();
  runArchiveQuery();
}

function renderArchiveAppliedSummary(applied) {
  const el = document.getElementById("arch-applied-summary");
  if (!el) return;
  if (!applied || typeof applied !== "object") {
    el.innerHTML = "";
    return;
  }
  const tags = [];
  if (applied.bu && applied.bu !== "ALL") {
    tags.push(`${applied.include_related_bu ? "主/关联板块" : "主板块"}: ${applied.bu}`);
  }
  if (applied.dimension && applied.dimension !== "ALL") tags.push(`维度: ${getDimensionLabel(applied.dimension)}`);
  if (applied.source_channel && applied.source_channel !== "ALL") tags.push(`渠道: ${getChannelLabel(applied.source_channel)}`);
  if (applied.date_from || applied.date_to) tags.push(`日期: ${applied.date_from || "不限"} ~ ${applied.date_to || "不限"}`);
  if (Number(applied.min_importance || 1) > 1) tags.push(`星级: ★${applied.min_importance}+`);
  if (applied.keyword) tags.push(`关键词: ${applied.keyword}`);
  if (applied.semantic_query) tags.push(`语义重排: ${applied.semantic_query}`);
  el.innerHTML = tags.length
    ? tags.map((t) => `<span class="badge badge-dim">${esc(t)}</span>`).join("")
    : `<span class="badge badge-dim">条件: 全量历史归档</span>`;
}

export function getArchiveSortMode() {
  return document.getElementById("arch-sort")?.value || APP.archiveSort || "date_desc";
}

function syncArchiveSortSelect(semanticReranked, autoSelectSemantic = false) {
  APP.archiveSemanticReranked = Boolean(semanticReranked);
  const sel = document.getElementById("arch-sort");
  const semOpt = document.getElementById("arch-sort-semantic-opt");
  if (!sel || !semOpt) return;
  if (APP.archiveSemanticReranked) {
    semOpt.style.display = "";
    semOpt.disabled = false;
    if (autoSelectSemantic) sel.value = "semantic_desc";
  } else {
    semOpt.style.display = "none";
    semOpt.disabled = true;
    if (sel.value === "semantic_desc") {
      sel.value = ["date_desc", "imp_desc", "density_desc"].includes(APP.archiveSort) ? APP.archiveSort : "date_desc";
    }
  }
}

export function onArchiveSortChange() {
  const mode = getArchiveSortMode();
  if (["date_desc", "imp_desc", "density_desc"].includes(mode)) {
    APP.archiveSort = mode;
    savePrefs();
  }
  APP.archivePage = 1;
  renderArchiveResults();
}

export function onArchivePageSizeChange(newSize) {
  const sz = Number(newSize);
  APP.archivePageSize = [10, 20, 50].includes(sz) ? sz : 10;
  APP.archivePage = 1;
  savePrefs();
  renderArchiveResults();
}

export function goToArchivePage(page) {
  APP.archivePage = Math.max(1, Number(page) || 1);
  renderArchiveResults();
  document.querySelector("#view-archive .feed-toolbar")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function sortArchiveResults(rows) {
  const sortMode = getArchiveSortMode();
  const effectiveSortTime = (ev) => {
    const latestDay = String(ev.latest_source_date || ev.published_date || "").slice(0, 10);
    const pubAt = String(ev.published_at || "");
    if (latestDay && (!pubAt || latestDay > pubAt.slice(0, 10))) return `${latestDay}T23:59:59Z`;
    return pubAt || (latestDay ? `${latestDay}T00:00:00Z` : "");
  };
  return [...rows].sort((a, b) => {
    if (sortMode === "semantic_desc" && APP.archiveSemanticReranked) {
      const sa = a.semantic_score != null ? Number(a.semantic_score) : -1;
      const sb = b.semantic_score != null ? Number(b.semantic_score) : -1;
      if (sb !== sa) return sb - sa;
      return effectiveSortTime(b).localeCompare(effectiveSortTime(a));
    }
    if (sortMode === "imp_desc") {
      return (Number(b.importance || 0) - Number(a.importance || 0)) ||
        (Number(b.info_density_score || 0) - Number(a.info_density_score || 0)) ||
        effectiveSortTime(b).localeCompare(effectiveSortTime(a));
    }
    if (sortMode === "density_desc") {
      return (Number(b.info_density_score || 0) - Number(a.info_density_score || 0)) ||
        effectiveSortTime(b).localeCompare(effectiveSortTime(a));
    }
    return effectiveSortTime(b).localeCompare(effectiveSortTime(a)) || (Number(b.importance || 0) - Number(a.importance || 0));
  });
}

function renderArchivePaginationBar({ page, totalPages, totalItems, pageSize }) {
  const bar = document.getElementById("arch-pagination-bar");
  if (!bar) return;
  if (!totalItems) {
    bar.style.display = "none";
    bar.innerHTML = "";
    return;
  }
  const startNum = (page - 1) * pageSize + 1;
  const endNum = Math.min(totalItems, page * pageSize);
  const sortedPages = [...new Set([1, totalPages, page - 1, page, page + 1].filter((p) => p >= 1 && p <= totalPages))].sort((a, b) => a - b);
  let pageBtns = "";
  let prevP = 0;
  for (const p of sortedPages) {
    if (prevP && p - prevP > 1) pageBtns += `<span class="pagination-ellipsis">…</span>`;
    pageBtns += `<button type="button" class="pagination-btn ${p === page ? "active" : ""}" onclick="goToArchivePage(${p})">${p}</button>`;
    prevP = p;
  }
  const sortLabels = { date_desc: "按发布时间降序", imp_desc: "按重要度星级降序", density_desc: "按信息密度降序", semantic_desc: "按语义相似度降序" };

  bar.style.display = "flex";
  bar.innerHTML = `
    <div class="pagination-meta">
      <span>显示第 <strong>${startNum}–${endNum}</strong> 条 / 共 <strong>${totalItems}</strong> 条（第 <strong>${page}</strong> / ${totalPages} 页）</span>
      <span>排序：${esc(sortLabels[getArchiveSortMode()] || "按发布时间降序")}</span>
      <label style="display:inline-flex;align-items:center;gap:4px">
        每页
        <select class="select" style="width:auto;padding:2px 6px;font-size:11.5px;height:26px" onchange="onArchivePageSizeChange(this.value)">
          <option value="10" ${pageSize === 10 ? "selected" : ""}>10 条</option>
          <option value="20" ${pageSize === 20 ? "selected" : ""}>20 条</option>
          <option value="50" ${pageSize === 50 ? "selected" : ""}>50 条</option>
        </select>
      </label>
    </div>
    <div class="pagination-controls">
      <button type="button" class="pagination-btn" onclick="goToArchivePage(1)" ${page <= 1 ? "disabled" : ""}>«</button>
      <button type="button" class="pagination-btn" onclick="goToArchivePage(${page - 1})" ${page <= 1 ? "disabled" : ""}>‹ 上一页</button>
      ${pageBtns}
      <button type="button" class="pagination-btn" onclick="goToArchivePage(${page + 1})" ${page >= totalPages ? "disabled" : ""}>下一页 ›</button>
      <button type="button" class="pagination-btn" onclick="goToArchivePage(${totalPages})" ${page >= totalPages ? "disabled" : ""}>»</button>
    </div>
  `;
}

export async function runArchiveQuery(options = {}) {
  const keepPage = Boolean(options && options.keepPage);
  const preserveSort = Boolean(options && options.preserveSort);
  const dateFrom = (document.getElementById("arch-date-from")?.value || "").trim();
  const dateTo = (document.getElementById("arch-date-to")?.value || "").trim();
  if (dateFrom && dateTo && dateFrom > dateTo) return showToast("起始日期不能晚于截止日期", "error");

  const btn = document.getElementById("btn-run-archive-query");
  const seq = ++APP.archiveQuerySeq;
  if (APP.archiveAbortController) {
    try { APP.archiveAbortController.abort(); } catch { /* ignore */ }
  }
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  APP.archiveAbortController = controller;
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 查询中..."; }
  clearArchiveFiltersDirty();

  try {
    const curSort = getArchiveSortMode();
    const sqlSortBy = ["date_desc", "imp_desc", "density_desc"].includes(curSort) ? curSort : "date_desc";
    const body = {
      bu: document.getElementById("arch-bu")?.value || "ALL",
      include_related_bu: Boolean(document.getElementById("arch-include-related")?.checked),
      dimension: document.getElementById("arch-dim")?.value || APP.pendingArchDim || "ALL",
      source_channel: document.getElementById("arch-channel")?.value || "ALL",
      date_from: dateFrom || null,
      date_to: dateTo || null,
      min_importance: Number(document.getElementById("arch-min-imp")?.value || 1),
      keyword: (document.getElementById("arch-keyword")?.value || "").trim() || null,
      semantic_query: (document.getElementById("arch-semantic")?.value || "").trim() || null,
      sort_by: sqlSortBy,
      limit: 500,
    };
    const res = await apiFetch("/api/archive/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      ...(controller ? { signal: controller.signal } : {}),
    });
    if (seq !== APP.archiveQuerySeq) return;

    APP.archiveQueriedOnce = true;
    APP.archiveResults = Array.isArray(res.events) ? res.events : [];
    APP.archiveTotalMatched = Number(res.total_matched ?? res.total ?? APP.archiveResults.length);
    APP.archiveAppliedFilters = res.applied_filters || body;
    if (!keepPage) APP.archivePage = 1;
    syncArchiveSortSelect(Boolean(res.semantic_reranked), Boolean(res.semantic_reranked) && !preserveSort);
    APP.archiveSelectedIds.clear();
    const selAll = document.getElementById("arch-select-all");
    if (selAll) selAll.checked = false;
    const sqlEl = document.getElementById("arch-sql-display");
    if (sqlEl) sqlEl.textContent = res.executed_sql || "";
    const semBadge = document.getElementById("arch-semantic-badge");
    if (semBadge) semBadge.style.display = res.semantic_reranked ? "inline-flex" : "none";
    const totalEl = document.getElementById("arch-total-count");
    if (totalEl) totalEl.textContent = String(res.total || 0);
    const truncEl = document.getElementById("arch-truncated-hint");
    if (truncEl) {
      if (res.truncated && APP.archiveTotalMatched > APP.archiveResults.length) {
        truncEl.textContent = `（仅展示前 ${APP.archiveResults.length} / 共 ${APP.archiveTotalMatched} 条）`;
        truncEl.style.display = "inline";
      } else {
        truncEl.textContent = "";
        truncEl.style.display = "none";
      }
    }
    renderArchiveAppliedSummary(APP.archiveAppliedFilters);
    renderArchiveResults();
  } catch (err) {
    if (seq !== APP.archiveQuerySeq) return;
    if (err && (err.name === "AbortError" || err.budgetCancelled)) {
      if (err.budgetCancelled) showToast(err.message || "已取消语义重排检索", "info");
      return;
    }
    showToast(`归档查询失败: ${err.message}`, "error");
  } finally {
    if (seq === APP.archiveQuerySeq) {
      APP.archiveAbortController = null;
      if (btn) { btn.disabled = false; btn.textContent = "🔍 执行 DuckDB 混合回调"; }
    }
  }
}

export function setArchiveMode(mode) {
  APP.archiveMode = mode;
  const tBtn = document.getElementById("btn-arch-mode-timeline");
  const tblBtn = document.getElementById("btn-arch-mode-table");
  if (tBtn) tBtn.className = mode === "timeline" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  if (tblBtn) tblBtn.className = mode === "table" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  savePrefs();
  renderArchiveResults();
}

export function toggleArchiveSelect(id, checked) {
  if (checked) APP.archiveSelectedIds.add(id);
  else APP.archiveSelectedIds.delete(id);
  const cntEl = document.getElementById("arch-selected-count");
  if (cntEl) cntEl.textContent = String(APP.archiveSelectedIds.size);
  const selAll = document.getElementById("arch-select-all");
  if (selAll) selAll.checked = APP.archiveResults.length > 0 && APP.archiveSelectedIds.size === APP.archiveResults.length;
}

export function toggleArchiveSelectAll(checked) {
  APP.archiveSelectedIds.clear();
  if (checked) APP.archiveResults.forEach((e) => APP.archiveSelectedIds.add(e.event_id));
  const cntEl = document.getElementById("arch-selected-count");
  if (cntEl) cntEl.textContent = String(APP.archiveSelectedIds.size);
  renderArchiveResults();
}

export function renderArchiveResults() {
  const cntEl = document.getElementById("arch-selected-count");
  if (cntEl) cntEl.textContent = String(APP.archiveSelectedIds.size);
  const container = document.getElementById("arch-results-container");
  if (!container) return;

  const rawRows = APP.archiveResults || [];
  if (!rawRows.length) {
    container.innerHTML = `<div class="empty-state">当前归档条件下暂无记录。</div>`;
    renderArchivePaginationBar({ page: 1, totalPages: 1, totalItems: 0, pageSize: APP.archivePageSize || 10 });
    return;
  }

  const sortedRows = sortArchiveResults(rawRows);
  const pageSize = Math.max(1, Number(APP.archivePageSize || 10));
  const totalPages = Math.max(1, Math.ceil(sortedRows.length / pageSize));
  APP.archivePage = Math.max(1, Math.min(Number(APP.archivePage || 1), totalPages));
  const rows = sortedRows.slice((APP.archivePage - 1) * pageSize, APP.archivePage * pageSize);

  const applied = APP.archiveAppliedFilters || {};
  const appliedBu = applied.bu && applied.bu !== "ALL" ? String(applied.bu).toUpperCase() : "";
  const hasSem = (ev) => ev.semantic_score != null && Number.isFinite(Number(ev.semantic_score));
  const hasDens = (ev) => ev.info_density_score != null && Number.isFinite(Number(ev.info_density_score));
  const crossBu = (ev) => (appliedBu && applied.include_related_bu && String(ev.primary_bu || "").toUpperCase() !== appliedBu ? `<span class="badge badge-cooling" style="margin-left:4px">关联: ${esc(appliedBu)}</span>` : "");
  const dimBadges = (ev) => (ev.dimensions || []).slice(0, 3).map((d) => `<span class="badge badge-dim" style="font-size:10.5px">${esc(getDimensionLabel(d))}</span>`).join("");

  if (APP.archiveMode === "table") {
    container.innerHTML = `
      <table class="archive-table">
        <thead><tr><th style="width:34px">选</th><th style="width:95px">日期</th><th style="width:96px">板块</th><th>标题与要点</th><th style="width:94px">重要度 / 密度</th><th style="width:110px">渠道 / 信源</th><th style="width:90px">操作</th></tr></thead>
        <tbody>
          ${rows.map((ev) => `
            <tr>
              <td><input type="checkbox" ${APP.archiveSelectedIds.has(ev.event_id) ? "checked" : ""} onchange="toggleArchiveSelect(${jsArg(ev.event_id)}, this.checked)" /></td>
              <td style="font-family:var(--font-mono);font-size:11.5px">${esc(ev.published_date)}</td>
              <td><span class="${getBuBadgeClass(ev.primary_bu)}">${esc(ev.primary_bu)}</span>${crossBu(ev)}</td>
              <td>
                <div style="font-weight:700">${esc(ev.title)}</div>
                <div style="font-size:11.5px;color:var(--text-secondary);margin-top:2px">${esc((ev.summary || "").slice(0, 140))}</div>
                <div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px">${dimBadges(ev)}${hasSem(ev) ? `<span class="badge badge-active">语义分 ${(Number(ev.semantic_score) * 100).toFixed(1)}%</span>` : ""}</div>
              </td>
              <td><div>${starsHtml(ev.importance)}</div>${hasDens(ev) ? `<div style="font-size:11px;color:var(--text-muted);margin-top:2px">密度 ${Number(ev.info_density_score)}</div>` : ""}</td>
              <td style="font-size:11.5px">${esc(ev.source_name || "")}<br><span style="color:var(--text-muted)">${esc(getChannelLabel(ev.source_channel))}</span></td>
              <td><button class="btn btn-xs btn-outline" onclick="openAuditDrawer(${jsArg(ev.event_id)})">审计 MD</button></td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  } else {
    container.innerHTML = `<div class="feed-list">` + rows.map((ev) => `
      <div class="event-card" style="padding:12px 16px">
        <div style="display:flex;align-items:flex-start;gap:10px">
          <input type="checkbox" style="margin-top:4px;accent-color:var(--accent-brand)" ${APP.archiveSelectedIds.has(ev.event_id) ? "checked" : ""} onchange="toggleArchiveSelect(${jsArg(ev.event_id)}, this.checked)" />
          <div style="flex:1">
            <div class="event-card-head">
              <div class="event-badges">
                <span style="font-family:var(--font-mono);font-weight:700;font-size:12px;color:var(--accent-brand-text)">${esc(ev.published_date)}</span>
                <span class="${getBuBadgeClass(ev.primary_bu)}">${esc(ev.primary_bu)}</span>
                ${crossBu(ev)}
                <span class="badge badge-dim">${esc(getChannelLabel(ev.source_channel))}</span>
                ${dimBadges(ev)}
                ${hasDens(ev) ? `<span class="badge badge-dim">密度 ${Number(ev.info_density_score)}</span>` : ""}
                ${hasSem(ev) ? `<span class="badge badge-active">语义相似度 ${(Number(ev.semantic_score) * 100).toFixed(1)}%</span>` : ""}
              </div>
              <div style="display:flex;align-items:center;gap:8px">
                ${starsHtml(ev.importance)}
                <button class="btn btn-xs btn-outline" onclick="openAuditDrawer(${jsArg(ev.event_id)})">📄 审计 MD</button>
              </div>
            </div>
            <div style="font-weight:800;font-size:14px;margin-bottom:4px">${esc(ev.title)}</div>
            <div style="font-size:12.5px;color:var(--text-secondary)">${esc(ev.summary || "")}</div>
          </div>
        </div>
      </div>
    `).join("") + `</div>`;
  }

  renderArchivePaginationBar({ page: APP.archivePage, totalPages, totalItems: sortedRows.length, pageSize });
}

export function exportSelectedBrief() {
  const ids = [...APP.archiveSelectedIds];
  if (!ids.length) return showToast("请先勾选至少一条历史情报", "error");
  saveDashboardNavState();
  openBriefPage(ids, `Orange 历史归档专题简报 (${new Date().toISOString().slice(0, 10)})`, false);
}
