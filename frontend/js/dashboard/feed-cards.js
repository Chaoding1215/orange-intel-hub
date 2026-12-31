/**
 * Live Intelligence Feed Cards, Pure Date/Daily-Priority Ordering Functions,
 * Pagination, Personal Marks (Star/Read), and Multi-Select Brief Export.
 */

import { esc, showToast } from "../core/api.js";
import { findSubUnit } from "../core/taxonomy-store.js";
import { openBriefPage } from "../core/workbench-shell.js";
import { APP, eventMatchesSubUnit, saveDashboardNavState, savePrefs } from "./state.js";
import { renderActiveFilterBar } from "./feed-filters.js";
import { eventMatchesWatchlist, updateBatchArchiveButton } from "./watchlist-strip.js";
import { renderSingleEventCardHtml as _renderSingleEventCardHtml } from "./feed-card-template.js";

/* ======================== PURE LOGIC (EXPORTED FOR UNIT/E2E PROBES) ======================== */
export function computeCardDateDisplay(ev, cardMeta = {}) {
  const isoDateRe = /^\d{4}-\d{2}-\d{2}/;
  const pickDate = (val) => {
    const s = String(val || "").trim();
    return isoDateRe.test(s) ? s.slice(0, 10) : "";
  };

  const basePub = pickDate(ev.published_date) || pickDate(ev.published_at) || "";
  const dates = [];
  if (basePub) dates.push(basePub);
  const explicitEarliest = pickDate(ev.earliest_source_date);
  const explicitLatest = pickDate(ev.latest_source_date);
  if (explicitEarliest) dates.push(explicitEarliest);
  if (explicitLatest) dates.push(explicitLatest);

  const sources = Array.isArray(ev.sources) ? ev.sources : [];
  sources.forEach((s) => {
    if (!s || String(s.role || "").toUpperCase() === "CROSS_REFERENCE") return;
    const sd = pickDate(s.published_date) || pickDate(s.published_at);
    if (sd) dates.push(sd);
    const md = pickDate(s.merged_on_date);
    if (md) dates.push(md);
  });

  const lastDailyMergeDate = pickDate(ev.last_daily_source_merge_date);
  if (lastDailyMergeDate) dates.push(lastDailyMergeDate);

  dates.sort();
  let earliestDate = dates.length ? dates[0] : basePub;
  let latestDate = dates.length ? dates[dates.length - 1] : basePub;

  const serverDate = pickDate(cardMeta.serverDate);
  const dailyContentDate = pickDate(cardMeta.dailyContentDate);
  const isDailyMerged = Boolean(cardMeta.isDailyMerged);
  const hasTodayDailyRefresh = cardMeta.hasTodayDailyRefresh !== false;
  const isTodayDailyMerged = Boolean(
    (isDailyMerged && hasTodayDailyRefresh) ||
      (lastDailyMergeDate && serverDate && lastDailyMergeDate === serverDate)
  );
  const todayDate = (hasTodayDailyRefresh ? (dailyContentDate || serverDate) : "") || serverDate || dailyContentDate;
  if (isTodayDailyMerged && todayDate) {
    latestDate = todayDate;
    if (!earliestDate || earliestDate > latestDate) {
      earliestDate = basePub && basePub <= latestDate ? basePub : latestDate;
    }
  }

  const isExistingDailyRefreshed = Boolean(
    isDailyMerged ||
      ev.daily_refreshed_merge ||
      Boolean(lastDailyMergeDate) ||
      sources.some((s) => s && s.merged_via_daily)
  );

  return {
    isRange: isExistingDailyRefreshed && Boolean(earliestDate && latestDate),
    earliestDate: earliestDate || basePub,
    latestDate: latestDate || basePub,
    isTodayDailyMerged,
  };
}

export function selectDefaultDailyFeedOrder({
  filtered,
  dailySet,
  dailyInsertedSet = new Set(),
  dailyMergedSet = new Set(),
  hasTodayDailyRefresh = true,
  carryoverIds = [],
  carryoverDates = {},
  readIds = new Set(),
  randomOrder = [],
  pageSize = 6,
  compareEvents,
}) {
  const sortByMode = (arr) => [...arr].sort(compareEvents);
  const tier1Set = new Set([...dailyInsertedSet, ...dailyMergedSet, ...dailySet]);
  const tier1Rank = (ev) => {
    if (hasTodayDailyRefresh) {
      if (dailyInsertedSet.has(ev.event_id)) return 0;
      if (dailyMergedSet.has(ev.event_id)) return 1;
      if (dailySet.has(ev.event_id)) return 2;
    }
    return dailySet.has(ev.event_id) ? 3 : 9;
  };
  const dailyCards = filtered
    .filter((ev) => tier1Set.has(ev.event_id))
    .sort((a, b) => {
      const cmp = compareEvents(a, b);
      return cmp !== 0 ? cmp : tier1Rank(a) - tier1Rank(b);
    });
  const nonDailyCards = filtered.filter((ev) => !tier1Set.has(ev.event_id));

  if (dailyCards.length >= pageSize) {
    return {
      ordered: [...dailyCards, ...sortByMode(nonDailyCards)],
      carryoverBackfillIds: new Set(),
      randomBackfillIds: new Set(),
    };
  }

  const carryoverRank = new Map((carryoverIds || []).map((id, idx) => [id, idx]));
  let need = Math.max(0, pageSize - dailyCards.length);

  const unreadCarryover = nonDailyCards
    .filter((ev) => carryoverRank.has(ev.event_id) && !readIds.has(ev.event_id))
    .sort((a, b) => {
      const da = String(carryoverDates[a.event_id] || "");
      const db = String(carryoverDates[b.event_id] || "");
      return da !== db ? db.localeCompare(da) : compareEvents(a, b);
    });
  const carryoverFill = unreadCarryover.slice(0, Math.min(need, unreadCarryover.length));
  const carryoverBackfillIds = new Set(carryoverFill.map((e) => e.event_id));
  need = Math.max(0, need - carryoverFill.length);

  const remainingPool = nonDailyCards.filter((e) => !carryoverBackfillIds.has(e.event_id));
  let randomFill = [];
  let randomBackfillIds = new Set();
  if (need > 0 && remainingPool.length > 0) {
    const rankMap = new Map((randomOrder || []).map((id, idx) => [id, idx]));
    const isReplacedReadDaily = (ev) => carryoverRank.has(ev.event_id) && readIds.has(ev.event_id);
    const shuffledOthers = [...remainingPool].sort((a, b) => {
      const depA = isReplacedReadDaily(a) ? 1 : 0;
      const depB = isReplacedReadDaily(b) ? 1 : 0;
      if (depA !== depB) return depA - depB;
      const ra = rankMap.has(a.event_id) ? rankMap.get(a.event_id) : 999999;
      const rb = rankMap.has(b.event_id) ? rankMap.get(b.event_id) : 999999;
      return ra - rb;
    });
    randomFill = shuffledOthers.slice(0, Math.min(need, shuffledOthers.length));
    randomBackfillIds = new Set(randomFill.map((e) => e.event_id));
  }

  const remainingOthers = sortByMode(remainingPool.filter((e) => !randomBackfillIds.has(e.event_id)));
  return {
    ordered: [...dailyCards, ...carryoverFill, ...randomFill, ...remainingOthers],
    carryoverBackfillIds,
    randomBackfillIds,
  };
}

/* ======================== SELECTION & PERSONAL MARKS ======================== */
export function buildLiveRandomOrder(events) {
  const ids = (events || []).map((e) => e.event_id).filter(Boolean);
  for (let i = ids.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [ids[i], ids[j]] = [ids[j], ids[i]];
  }
  APP.liveRandomOrder = ids;
}

export function reshuffleRandomBackfill() {
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  buildLiveRandomOrder(events);
  APP.livePage = 1;
  renderLiveFeed(true);
}

export function goToLivePage(page) {
  APP.livePage = Math.max(1, Number(page) || 1);
  renderLiveFeed(true);
  document.querySelector("#view-live .feed-toolbar")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

export function toggleStarEvent(eventId) {
  if (APP.starredIds.has(eventId)) {
    APP.starredIds.delete(eventId);
    showToast("已取消重点收藏", "info");
  } else {
    APP.starredIds.add(eventId);
    showToast("已加入 ⭐ 重点收藏（本地持久保存）", "success");
  }
  savePrefs();
  renderLiveFeed(true);
}

export function toggleReadEvent(eventId) {
  if (APP.readIds.has(eventId)) APP.readIds.delete(eventId);
  else APP.readIds.add(eventId);
  savePrefs();
  renderLiveFeed(true);
}

export function markEventRead(eventId, rerender = true) {
  if (!eventId || APP.readIds.has(eventId)) return;
  APP.readIds.add(eventId);
  savePrefs();
  if (rerender && APP.activeView === "live") renderLiveFeed(true);
}

export function markAllFilteredRead() {
  const list = APP.lastFilteredEvents || [];
  if (!list.length) return;
  list.forEach((ev) => APP.readIds.add(ev.event_id));
  savePrefs();
  renderLiveFeed(true);
  showToast(`已将当前 ${list.length} 条情报标记为已读`, "success");
}

export function toggleLiveSelect(eventId, checked) {
  if (checked) APP.liveSelectedIds.add(eventId);
  else APP.liveSelectedIds.delete(eventId);
  updateLiveSelectionBar();
}

export function toggleLiveSelectAll(checked) {
  const list = APP.lastFilteredEvents || [];
  if (checked) list.forEach((ev) => APP.liveSelectedIds.add(ev.event_id));
  else list.forEach((ev) => APP.liveSelectedIds.delete(ev.event_id));
  renderLiveFeed(true);
}

export function updateLiveSelectionBar() {
  const cnt = APP.liveSelectedIds.size;
  const btn = document.getElementById("btn-live-export-brief");
  const cntEl = document.getElementById("live-selected-count");
  const allCb = document.getElementById("live-select-all");
  if (cntEl) cntEl.textContent = String(cnt);
  if (btn) btn.style.display = cnt > 0 ? "inline-flex" : "none";
  if (allCb) {
    const vis = APP.lastFilteredEvents || [];
    allCb.checked = vis.length > 0 && vis.every((ev) => APP.liveSelectedIds.has(ev.event_id));
  }
  APP.hooks.updateRefreshButtonLabel?.();
  updateBatchArchiveButton();
}

export function exportBriefByIds(ids, customTitle = null) {
  if (!ids || !ids.length) return showToast("请先勾选至少一条情报", "error");
  saveDashboardNavState();
  openBriefPage(ids, customTitle || `Orange 实时情报简报 (${new Date().toISOString().slice(0, 10)})`, false);
}

export function exportLiveSelectedBrief() {
  exportBriefByIds([...APP.liveSelectedIds], `Orange 实时情报简报 (${new Date().toISOString().slice(0, 10)})`);
  updateLiveSelectionBar();
}

/* ======================== CARD & PAGINATION RENDERING ======================== */
function renderLivePaginationBar(opts) {
  const { page, totalPages, totalItems, pageSize, hasFilter, dailyCountOnPage, carryoverCountOnPage = 0, randomCountOnPage, totalUpdatedMatched, hasTodayDailyRefresh = true, dailyContentDate = "" } = opts;
  const bar = document.getElementById("live-pagination-bar");
  if (!bar) return;
  if (!totalItems || totalPages <= 1) {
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
    pageBtns += `<button type="button" class="pagination-btn ${p === page ? "active" : ""}" onclick="goToLivePage(${p})">${p}</button>`;
    prevP = p;
  }

  let compositionNote = "";
  if (!hasFilter && page === 1) {
    const parts = [];
    if (dailyCountOnPage > 0) parts.push(hasTodayDailyRefresh ? `✨ 今日定时刷新 ${dailyCountOnPage} 张` : `✨ 沿用定时刷新${dailyContentDate ? `(${dailyContentDate})` : ""} ${dailyCountOnPage} 张`);
    if (carryoverCountOnPage > 0) parts.push(`📌 往日未读补位 ${carryoverCountOnPage} 张`);
    if (randomCountOnPage > 0) parts.push(`🎲 随机补充 ${randomCountOnPage} 张`);
    compositionNote = `<span>${parts.length ? parts.join(" + ") : `✨ 首屏焦点 (${pageSize} 张/页)`}</span>`;
  } else if (hasFilter && totalUpdatedMatched > 0) {
    compositionNote = `<span>🆕 匹配结果中 ${totalUpdatedMatched} 条最新更新已置顶</span>`;
  }

  bar.style.display = "flex";
  bar.innerHTML = `
    <div class="pagination-meta">
      <span>显示第 <strong>${startNum}–${endNum}</strong> 条 / 共 <strong>${totalItems}</strong> 条（第 <strong>${page}</strong> / ${totalPages} 页）</span>
      ${compositionNote}
    </div>
    <div class="pagination-controls">
      <button type="button" class="pagination-btn" onclick="goToLivePage(1)" ${page <= 1 ? "disabled" : ""}>«</button>
      <button type="button" class="pagination-btn" onclick="goToLivePage(${page - 1})" ${page <= 1 ? "disabled" : ""}>‹ 上一页</button>
      ${pageBtns}
      <button type="button" class="pagination-btn" onclick="goToLivePage(${page + 1})" ${page >= totalPages ? "disabled" : ""}>下一页 ›</button>
      <button type="button" class="pagination-btn" onclick="goToLivePage(${totalPages})" ${page >= totalPages ? "disabled" : ""}>»</button>
    </div>
  `;
}

export function renderSingleEventCardHtml(ev, dimMap, kw, isCompact, cardMeta = {}) {
  return _renderSingleEventCardHtml(ev, dimMap, kw, isCompact, cardMeta, computeCardDateDisplay);
}

export function renderLiveFeed(keepPage = false) {
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  const dimMap = Object.fromEntries(((APP.dashboard && APP.dashboard.dimensions) || []).map((d) => [d.code, d]));
  const refreshMeta = (APP.dashboard && APP.dashboard.daily_refresh_meta) || {};
  const dailySet = new Set(Array.isArray(refreshMeta.daily_refreshed_event_ids) ? refreshMeta.daily_refreshed_event_ids : []);
  const dailyInsertedSet = new Set(Array.isArray(refreshMeta.daily_inserted_event_ids) ? refreshMeta.daily_inserted_event_ids : []);
  const dailyMergedSet = new Set(Array.isArray(refreshMeta.daily_merged_event_ids) ? refreshMeta.daily_merged_event_ids : []);
  const carryoverIds = Array.isArray(refreshMeta.carryover_daily_event_ids) ? refreshMeta.carryover_daily_event_ids : [];
  const carryoverDates = refreshMeta.carryover_daily_dates || {};
  const hasTodayDailyRefresh = refreshMeta.has_today_daily_refresh !== false;
  const dailyContentDate = String(refreshMeta.daily_content_date || "").slice(0, 10);
  const serverDate = String(refreshMeta.server_date || "").slice(0, 10);
  const optStats = refreshMeta.optimization_stats || {};
  const updatedSet = new Set(Array.isArray(refreshMeta.updated_event_ids) ? refreshMeta.updated_event_ids : [...dailyInsertedSet, ...dailyMergedSet, ...dailySet]);
  const pageSize = Math.max(1, Number(APP.livePageSize || 6));

  const kwRaw = (document.getElementById("live-keyword")?.value || "").trim();
  const kw = kwRaw.toLowerCase();
  const heat = document.getElementById("live-heat")?.value || "ALL";
  const minImp = Number(document.getElementById("live-importance")?.value || 1);
  const minDensity = Number(document.getElementById("live-density")?.value || 0);
  const chan = document.getElementById("live-channel")?.value || "ALL";
  const readState = document.getElementById("live-read-state")?.value || "ALL";
  const sortMode = document.getElementById("live-sort")?.value || "date_desc";

  const hasFilter = Boolean(
    APP.selectedBU !== "ALL" || APP.selectedSubUnit || kwRaw || heat !== "ALL" || minImp > 1 ||
    minDensity > 0 || chan !== "ALL" || readState !== "ALL" || APP.onlyMultiSource ||
    APP.onlyPdf || APP.selectedDate || APP.selectedSourceKey || APP.selectedWatchlistId || APP.selectedDims.size > 0
  );

  const filterSig = JSON.stringify({
    bu: APP.selectedBU, sub: APP.selectedSubUnit || "", kw: kwRaw, heat, minImp, minDensity,
    chan, readState, multi: APP.onlyMultiSource, pdf: APP.onlyPdf, dt: APP.selectedDate || "",
    src: APP.selectedSourceKey || "", wl: APP.selectedWatchlistId || "", dims: [...APP.selectedDims].sort(), sortMode,
  });
  if (!keepPage && filterSig !== APP.liveFilterSignature) APP.livePage = 1;
  APP.liveFilterSignature = filterSig;

  const rawTax = APP.dashboard && APP.dashboard.taxonomy;
  const activeSubObj = APP.selectedSubUnit ? findSubUnit(APP.selectedSubUnit, APP.selectedBU !== "ALL" ? APP.selectedBU : null, rawTax) : null;

  const effectiveSortTime = (ev) => {
    const isTodayMerged = hasTodayDailyRefresh && dailyMergedSet.has(ev.event_id);
    const latestDay = isTodayMerged
      ? (dailyContentDate || serverDate || ev.latest_source_date || ev.published_date || "")
      : (ev.latest_source_date || ev.published_date || "");
    const pubAt = String(ev.published_at || "");
    if (latestDay && (!pubAt || latestDay > pubAt.slice(0, 10))) return `${latestDay}T23:59:59Z`;
    return pubAt || (latestDay ? `${latestDay}T00:00:00Z` : "");
  };

  const compareEvents = (a, b) => {
    if (sortMode === "imp_desc") return (Number(b.importance || 0) - Number(a.importance || 0)) || (Number(b.info_density_score || 0) - Number(a.info_density_score || 0));
    if (sortMode === "density_desc") return (Number(b.info_density_score || 0) - Number(a.info_density_score || 0)) || effectiveSortTime(b).localeCompare(effectiveSortTime(a));
    return effectiveSortTime(b).localeCompare(effectiveSortTime(a)) || (Number(b.importance || 0) - Number(a.importance || 0));
  };

  const filtered = events.filter((ev) => {
    if (APP.selectedBU !== "ALL" && ev.primary_bu !== APP.selectedBU && !(ev.related_bus || []).includes(APP.selectedBU)) return false;
    if (activeSubObj && !eventMatchesSubUnit(ev, activeSubObj)) return false;
    if (heat !== "ALL" && ev.heat_status !== heat) return false;
    if (Number(ev.importance || 0) < minImp) return false;
    if (Number(ev.info_density_score ?? 60) < minDensity) return false;
    if (chan !== "ALL" && ev.source_channel !== chan) return false;
    if (APP.onlyMultiSource && (ev.sources || []).length < 2) return false;
    if (APP.onlyPdf && ev.content_type !== "pdf" && !(ev.sources || []).some((s) => s.content_type === "pdf")) return false;
    if (APP.selectedDate) {
      const pubD = (ev.published_date || "").slice(0, 10);
      const latestD = (ev.latest_source_date || "").slice(0, 10);
      if (pubD !== APP.selectedDate && latestD !== APP.selectedDate) return false;
    }
    if (APP.selectedSourceKey) {
      const srcs = ev.sources && ev.sources.length ? ev.sources : [{ source_name: ev.source_name }];
      if (!srcs.some((s) => String(s.source_name || "").trim().toLowerCase() === APP.selectedSourceKey)) return false;
    }
    if (readState === "UNREAD" && APP.readIds.has(ev.event_id)) return false;
    if (readState === "READ" && !APP.readIds.has(ev.event_id)) return false;
    if (readState === "STARRED" && !APP.starredIds.has(ev.event_id)) return false;
    if (APP.selectedWatchlistId && !eventMatchesWatchlist(ev, APP.selectedWatchlistId)) return false;
    if (APP.selectedDims.size > 0 && ![...APP.selectedDims].some((d) => (ev.dimensions || []).includes(d))) return false;
    if (kw) {
      const ents = ev.entities || {};
      const entStr = [...(ents.executives || []), ...(ents.vendors_partners || []), ...(ents.regulators || []), ...(ents.competitors || [])].join(" ");
      const hay = `${ev.title || ""} ${ev.title_original || ""} ${ev.summary || ""} ${(ev.summary_points || []).join(" ")} ${ev.strategic_significance || ""} ${ev.future_impact || ""} ${ev.evidence_quote_zh || ""} ${ev.evidence_quote || ""} ${ev.source_name || ""} ${entStr}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  let ordered = [];
  let carryoverBackfillIds = new Set();
  let randomBackfillIds = new Set();
  let totalUpdatedMatched = 0;

  if (!hasFilter) {
    if (!APP.liveRandomOrder.length && events.length) buildLiveRandomOrder(events);
    const res = selectDefaultDailyFeedOrder({
      filtered, dailySet, dailyInsertedSet, dailyMergedSet, hasTodayDailyRefresh,
      carryoverIds, carryoverDates, readIds: APP.readIds, randomOrder: APP.liveRandomOrder, pageSize, compareEvents,
    });
    ordered = res.ordered;
    carryoverBackfillIds = res.carryoverBackfillIds;
    randomBackfillIds = res.randomBackfillIds;
  } else {
    const sortEvents = (arr) => [...arr].sort(compareEvents);
    const todayPrioritySet = hasTodayDailyRefresh ? new Set([...dailyInsertedSet, ...dailyMergedSet]) : new Set();
    const todayPriorityCards = sortEvents(filtered.filter((ev) => todayPrioritySet.has(ev.event_id)));
    const otherUpdatedCards = sortEvents(filtered.filter((ev) => !todayPrioritySet.has(ev.event_id) && updatedSet.has(ev.event_id)));
    const regularCards = sortEvents(filtered.filter((ev) => !todayPrioritySet.has(ev.event_id) && !updatedSet.has(ev.event_id)));
    totalUpdatedMatched = todayPriorityCards.length + otherUpdatedCards.length;
    ordered = [...todayPriorityCards, ...otherUpdatedCards, ...regularCards];
  }

  APP.lastFilteredEvents = ordered;
  renderActiveFilterBar(dimMap);

  const unreadCount = ordered.filter((e) => !APP.readIds.has(e.event_id)).length;
  const starredCount = ordered.filter((e) => APP.starredIds.has(e.event_id)).length;
  const cntEl = document.getElementById("live-result-count");
  if (cntEl) cntEl.textContent = String(ordered.length);
  const unreadHint = document.getElementById("live-unread-hint");
  if (unreadHint) unreadHint.textContent = `(未读 ${unreadCount} · 收藏 ${starredCount})`;
  updateLiveSelectionBar();

  const listEl = document.getElementById("live-feed-list");
  const bannerEl = document.getElementById("live-page-banner");
  const pagBar = document.getElementById("live-pagination-bar");
  if (!listEl) return;

  if (!ordered.length) {
    if (bannerEl) { bannerEl.style.display = "none"; bannerEl.innerHTML = ""; }
    if (pagBar) { pagBar.style.display = "none"; pagBar.innerHTML = ""; }
    listEl.innerHTML = `<div class="empty-state">当前筛选条件下暂无匹配情报。可点击「清空全部」重置筛选，或点击右上角刷新采集最新动态。</div>`;
    return;
  }

  const totalPages = Math.max(1, Math.ceil(ordered.length / pageSize));
  APP.livePage = Math.max(1, Math.min(APP.livePage, totalPages));
  const startIdx = (APP.livePage - 1) * pageSize;
  const pageEvents = ordered.slice(startIdx, startIdx + pageSize);

  const dailyCountOnPage = pageEvents.filter((e) => dailySet.has(e.event_id) || dailyInsertedSet.has(e.event_id) || dailyMergedSet.has(e.event_id)).length;
  const carryoverCountOnPage = pageEvents.filter((e) => carryoverBackfillIds.has(e.event_id)).length;
  const randomCountOnPage = pageEvents.filter((e) => randomBackfillIds.has(e.event_id)).length;

  if (bannerEl) {
    if (!hasFilter && APP.livePage === 1) {
      bannerEl.className = "live-feed-page-banner";
      bannerEl.style.display = "flex";
      const noiseDropped = Number(optStats.noise_filtered_count || 0);
      const noiseHint = noiseDropped > 0 ? ` · 🧹 已过滤噪音 ${noiseDropped} 条` : "";
      bannerEl.innerHTML = `<span>✨ 首屏焦点（${pageSize}张/页）：定时刷新 <strong>${dailyCountOnPage}</strong> 张${carryoverCountOnPage ? ` + 往日补位 <strong>${carryoverCountOnPage}</strong> 张` : ""}${randomCountOnPage ? ` + 随机补充 <strong>${randomCountOnPage}</strong> 张` : ""}${noiseHint}</span>${randomCountOnPage > 0 ? `<button type="button" class="btn btn-xs btn-outline" onclick="reshuffleRandomBackfill()">🎲 换一批补充</button>` : ""}`;
    } else if (hasFilter && totalUpdatedMatched > 0) {
      bannerEl.className = "live-feed-page-banner filtered-mode";
      bannerEl.style.display = "flex";
      bannerEl.innerHTML = `<span>🆕 已将本轮更新的 <strong>${totalUpdatedMatched}</strong> 张卡片置顶于筛选结果首位（共 ${ordered.length} 张）</span>`;
    } else {
      bannerEl.style.display = "none";
      bannerEl.innerHTML = "";
    }
  }

  const renderCard = (ev, compactFlag) =>
    renderSingleEventCardHtml(ev, dimMap, kwRaw, compactFlag, {
      isDailyRefreshed: dailySet.has(ev.event_id) || dailyInsertedSet.has(ev.event_id) || dailyMergedSet.has(ev.event_id),
      isDailyInserted: dailyInsertedSet.has(ev.event_id),
      isDailyMerged: dailyMergedSet.has(ev.event_id),
      isDailyCarryover: !hasFilter && APP.livePage === 1 && carryoverBackfillIds.has(ev.event_id),
      dailyCarryoverDate: carryoverDates[ev.event_id] || "",
      hasTodayDailyRefresh, dailyContentDate, serverDate, pageSize,
      isUpdatedPinned: hasFilter && updatedSet.has(ev.event_id),
      isRandomBackfill: !hasFilter && APP.livePage === 1 && randomBackfillIds.has(ev.event_id),
    });

  if (APP.cardMode === "by_day") {
    const grouped = new Map();
    pageEvents.forEach((ev) => {
      const dd = computeCardDateDisplay(ev, { isDailyMerged: dailyMergedSet.has(ev.event_id), hasTodayDailyRefresh, dailyContentDate, serverDate });
      const d = (dd.isRange ? dd.latestDate : (ev.published_date || "未知日期")).slice(0, 10);
      if (!grouped.has(d)) grouped.set(d, []);
      grouped.get(d).push(ev);
    });
    let html = "";
    for (const [day, list] of grouped.entries()) {
      const dayHigh = list.filter((e) => Number(e.importance || 0) >= 4).length;
      html += `<div class="day-group-header"><span>📅 ${esc(day)}</span><span style="font-size:11.5px;color:var(--text-secondary)">${list.length} 条动态${dayHigh ? ` · <span style="color:var(--accent-brand-text)">★4–5 高优 ${dayHigh} 条</span>` : ""}</span></div>`;
      html += list.map((ev) => renderCard(ev, true)).join("");
    }
    listEl.innerHTML = html;
  } else {
    listEl.innerHTML = pageEvents.map((ev) => renderCard(ev, APP.cardMode === "compact")).join("");
  }

  renderLivePaginationBar({
    page: APP.livePage, totalPages, totalItems: ordered.length, pageSize, hasFilter,
    dailyCountOnPage, carryoverCountOnPage, randomCountOnPage, totalUpdatedMatched,
    hasTodayDailyRefresh, dailyContentDate,
  });
}
