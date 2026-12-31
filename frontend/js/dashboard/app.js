/**
 * Main Dashboard Application Bootstrapper & Coordinator.
 * Mounts WorkbenchShell, GlobalJobDock, TaxonomyStore, Theme Toggle,
 * Instant SWR Cache Hydration, and Cross-Tab Dirty-State Sync.
 */

import { apiFetch, copyText, esc, formatTime, safeHttpUrl, showToast } from "../core/api.js";
import { openBudgetCenterModal, updateBudgetBadge } from "../core/budget-ui.js";
import { hydrateTaxonomy } from "../core/taxonomy-store.js";
import {
  DASHBOARD_DIRTY_KEY,
  PREFS_KEY,
  initWorkbenchShell,
  loadAnalysisBundleCache,
  loadDashboardCache,
  loadPrefs,
  openAnalysisPage as navAnalysisPage,
  openAuditPage as navAuditPage,
  openDrilldownPage as navDrilldownPage,
  openPrivatePage as navPrivatePage,
  saveAnalysisBundleCache,
  saveDashboardCache,
} from "../core/workbench-shell.js";
import {
  APP,
  DASHBOARD_CACHE_FRESH_MS,
  closeModal,
  findEventInClientState,
  initStickyHeaderObserver,
  openModal,
  restoreDashboardNavState,
  saveDashboardNavState,
  savePrefs,
  scrollBackToKpiTop,
  syncStickySidebarTop,
  toggleFilterDrawer,
} from "./state.js";
import {
  hideTrendTooltip,
  renderAnalyticsStrip,
  showTrendTooltip,
  toggleDateFilter,
  toggleSourceFilter,
} from "./analytics-strip.js";
import {
  exportSelectedBrief,
  goToArchivePage,
  markArchiveFiltersDirty,
  onArchivePageSizeChange,
  onArchiveSortChange,
  resetArchiveFilters,
  runArchiveQuery,
  setArchiveMode,
  toggleArchiveSelect,
  toggleArchiveSelectAll,
} from "./archive-view.js";
import {
  exportCurrentClusterBrief,
  hideUmapTooltip,
  jumpFromHeatmap,
  onDimensionLensChange,
  onUmapBubbleClick,
  renderClusterView,
  resetUmapZoom,
  selectCluster,
  showUmapTooltip,
  toggleHideClusterNoise,
  trackCurrentCluster,
  triggerClustering,
  zoomUmap,
} from "./cluster-view.js";
import {
  buildLiveRandomOrder,
  exportLiveSelectedBrief,
  goToLivePage,
  markAllFilteredRead,
  markEventRead,
  renderLiveFeed,
  reshuffleRandomBackfill,
  toggleLiveSelect,
  toggleLiveSelectAll,
  toggleReadEvent,
  toggleStarEvent,
} from "./feed-cards.js";
import {
  clearWatchlistFilter,
  closeAllBuDropdowns,
  filterByDimension,
  filterByEntity,
  populateDynamicTaxonomySelects,
  renderBuTabs,
  renderDimensionFilters,
  resetLiveFilters,
  selectBuTab,
  selectSubUnit,
  setCardMode,
  toggleBuDropdown,
  toggleDimFilter,
  toggleQuickFilter,
  toggleWatchlistFilter,
} from "./feed-filters.js";
import {
  adoptSuggestionAndRetest,
  analyzeDimension,
  openDimensionModal,
  openWatchlistModal,
  pinEventToWatchlist,
  runWatchlistClusterPreview,
  saveNewDimension,
  submitNewWatchlist,
  toggleWlPreviewEvent,
  triggerDimensionReclassify,
} from "./modals.js";
import {
  addRefreshKeywordFromInput,
  confirmScopedRefresh,
  openLastRefreshAuditModal,
  openRefreshResultModal,
  removeRefreshKeyword,
  repreviewRefreshEstimate,
  resetRefreshKeywordsToDefault,
  triggerRefresh,
  updateRefreshButtonLabel,
} from "./refresh-flow.js";
import {
  bindWatchlistViewportScroll,
  executeBatchManualArchive,
  executeManualArchiveEvent,
  extendWatchlist,
  openManualArchiveEventModal,
  reactivateWatchlist,
  renderArchivedWatchlist,
  renderWatchlistPanel,
  scrollWatchlistTo,
  unfollowWatchlist,
  updateBatchArchiveButton,
} from "./watchlist-strip.js";

let _analysisBundlePrefetchPromise = null;
let _lastSeenDirtyAt = "";
try { _lastSeenDirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || ""; } catch { /* ignore */ }

export function toggleWatchlistCollapse(forceCollapsed = null) {
  APP.watchlistCollapsed = forceCollapsed !== null ? Boolean(forceCollapsed) : !APP.watchlistCollapsed;
  document.getElementById("watchlist-panel")?.classList.toggle("collapsed", APP.watchlistCollapsed);
  const btn = document.getElementById("btn-toggle-watchlist");
  if (btn) btn.textContent = APP.watchlistCollapsed ? "▾ 展开专区" : "▴ 收起专区";
  savePrefs();
}

export function toggleAnalyticsCollapse(forceCollapsed = null) {
  APP.analyticsCollapsed = forceCollapsed !== null ? Boolean(forceCollapsed) : !APP.analyticsCollapsed;
  document.getElementById("analytics-strip")?.classList.toggle("collapsed", APP.analyticsCollapsed);
  const btn = document.getElementById("btn-toggle-analytics");
  if (btn) btn.textContent = APP.analyticsCollapsed ? "▾ 展开态势条" : "▴ 收起态势条";
  savePrefs();
}

export function renderHeaderAndKpis() {
  const d = APP.dashboard;
  if (!d) return;
  if (d.budget_summary) updateBudgetBadge(d.budget_summary);
  const st = d.state || {};
  const feed = d.active_30d || { events: [], total: 0, active_count: 0, cooling_count: 0 };
  const events = feed.events || [];
  const cfg = d.config_status || {};
  const stor = d.storage_status || {};
  const groups = d.watchlist_groups || { front_screen: [], expired_sink: [], archived: [] };
  const cluster = d.clusters_summary || {};

  const storBadge = document.getElementById("hdr-storage-badge");
  const archStorHint = document.getElementById("arch-storage-hint");
  if (storBadge) {
    if (stor.backend === "gdrive") {
      const safeFolder = safeHttpUrl(stor.web_url);
      const folderLink = safeFolder
        ? `<a href="${esc(safeFolder)}" target="_blank" rel="noopener noreferrer" style="color:var(--status-success-bright);font-weight:700">☁️ Google Drive 直连归档 (${esc(stor.root_folder_name || "orange-intel-hub-data")}) ↗</a>`
        : `<span style="color:var(--status-success-bright);font-weight:700">☁️ Google Drive 直连归档</span>`;
      storBadge.innerHTML = `<span class="status-dot"></span>${folderLink}`;
      if (archStorHint) archStorHint.innerHTML = `☁️ 直连 Google Drive 云端 <code>${esc(stor.root_folder_name || "orange-intel-hub-data")}/archive/*/*/events.jsonl</code>`;
    } else {
      storBadge.innerHTML = `<span class="status-dot"></span>本地零数据库双轨引擎`;
      if (archStorHint) archStorHint.innerHTML = `直查 <code>data/archive/*/*/events.jsonl</code> 与 <code>embeddings.parquet</code>`;
    }
  }

  const setText = (id, txt) => { const el = document.getElementById(id); if (el) el.textContent = String(txt); };
  setText("hdr-last-refresh", formatTime(st.last_run_at || feed.generated_at));
  setText("hdr-provider-badge", `检索: ${cfg.search_provider || "gemini_grounding"} · 向量: ${cfg.embedding_provider || "gemini"}`);

  const auditBtn = document.getElementById("btn-last-refresh-audit");
  if (auditBtn) {
    const hasAudit = Boolean(APP.lastRefreshResult || (st.last_executed_queries || []).length || (st.last_added_sources || []).length);
    auditBtn.style.display = hasAudit ? "inline-flex" : "none";
    const cnt = APP.lastRefreshResult ? (APP.lastRefreshResult.added_sources || []).length : (st.last_added_sources || []).length;
    auditBtn.textContent = cnt > 0 ? `📋 最近刷新明细 (+${cnt})` : "📋 最近刷新明细";
  }

  const highCount = events.filter((e) => Number(e.importance || 0) >= 4).length;
  const privCount = events.filter((e) => e.source_channel === "PRIVATE_LOCAL").length;
  const wlTotal = (groups.front_screen || []).length + (groups.expired_sink || []).length;

  setText("kpi-total-val", feed.total || events.length);
  setText("kpi-total-sub", `0–14d 活跃 ${feed.active_count || 0} · 15–30d 冷却 ${feed.cooling_count || 0}`);
  setText("kpi-high-val", highCount);
  setText("kpi-wl-val", wlTotal);
  setText("kpi-wl-sub", `首屏 ${(groups.front_screen || []).length} · 末端沉底 ${(groups.expired_sink || []).length}`);
  setText("kpi-priv-val", privCount);
  setText("kpi-priv-sub", `最新专题簇: ${cluster.cluster_count || 0} 个`);
  setText("ckpi-total", feed.total || events.length);
  setText("ckpi-high", highCount);
  setText("ckpi-wl", wlTotal);
}

export function renderMarquee() {
  const events = (APP.dashboard?.active_30d?.events) || [];
  const high = events.filter((e) => Number(e.importance || 0) >= 4);
  const track = document.getElementById("alert-marquee");
  if (!track) return;
  if (!high.length) {
    track.innerHTML = `<span class="marquee-item">暂无重要度 ≥ ★4 的高优战略预警。</span>`;
    track.style.animation = "none";
    return;
  }
  const itemsHtml = high
    .map(
      (e) => `<span class="marquee-item" onclick="openAuditDrawer('${esc(e.event_id)}')"><span class="marquee-bu">${esc(e.primary_bu)}</span><span>${"★".repeat(Math.min(5, e.importance || 4))} ${esc(e.title)}</span><span style="color:var(--text-on-dark-muted);font-size:11px">[${esc(e.published_date)}]</span></span>`
    )
    .join("");
  track.innerHTML = itemsHtml + itemsHtml;
  track.style.animation = "";
  requestAnimationFrame(() => {
    const halfWidth = track.scrollWidth / 2;
    if (halfWidth > 0) track.style.animationDuration = `${Math.max(36, Math.round(halfWidth / 42))}s`;
  });
}

export function renderDashboardData({ preserveRandomOrder = false, preservePage = false } = {}) {
  if (!APP.dashboard) return;
  if (APP.dashboard.taxonomy_meta) {
    hydrateTaxonomy(APP.dashboard.taxonomy_meta, APP.dashboard.dimensions);
  }
  populateDynamicTaxonomySelects();

  const meta = APP.dashboard.daily_refresh_meta || {};
  if (meta.page_size && Number(meta.page_size) > 0) APP.livePageSize = Number(meta.page_size);
  const events = (APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  if (!preserveRandomOrder || !APP.liveRandomOrder.length) {
    buildLiveRandomOrder(events);
  } else {
    const known = new Set(APP.liveRandomOrder);
    const extras = events.map((e) => e.event_id).filter((id) => id && !known.has(id));
    if (extras.length) APP.liveRandomOrder = [...extras, ...APP.liveRandomOrder];
  }

  renderHeaderAndKpis();
  renderMarquee();
  renderWatchlistPanel();
  renderAnalyticsStrip();
  renderBuTabs();
  renderDimensionFilters();
  renderLiveFeed(preservePage);
  renderArchivedWatchlist();
  renderClusterView();
  syncStickySidebarTop();
}

export async function prefetchAnalysisBundle({ force = false } = {}) {
  try {
    const dashLastRun = String((APP.dashboard?.state?.last_run_at) || "");
    if (!force) {
      const existing = loadAnalysisBundleCache();
      if (existing && existing.items && Object.keys(existing.items).length > 0) {
        if (!dashLastRun || (existing.dashboardLastRunAt || "") === dashLastRun) return;
      }
    }
    if (_analysisBundlePrefetchPromise) return _analysisBundlePrefetchPromise;
    _analysisBundlePrefetchPromise = apiFetch(force ? "/api/analysis/bundle?fresh=true" : "/api/analysis/bundle", { silentCost: true })
      .then((bundle) => {
        if (bundle && bundle.items && typeof bundle.items === "object") {
          saveAnalysisBundleCache({ ...bundle, dashboardLastRunAt: dashLastRun });
        }
      })
      .catch(() => {})
      .finally(() => { _analysisBundlePrefetchPromise = null; });
    return _analysisBundlePrefetchPromise;
  } catch { /* ignore */ }
}

export async function loadDashboard({ silent = false, preserveViewState = false } = {}) {
  try {
    APP.dashboard = await apiFetch("/api/dashboard", { silentCost: true });
    saveDashboardCache(APP.dashboard);
    try { _lastSeenDirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || ""; } catch { /* ignore */ }
    renderDashboardData({ preserveRandomOrder: preserveViewState, preservePage: preserveViewState });
    setTimeout(() => prefetchAnalysisBundle({ force: false }), 80);
  } catch (err) {
    if (!silent || !APP.dashboard) showToast(`加载看板数据失败: ${err.message}`, "error");
  }
}

export function switchView(viewName, options = {}) {
  APP.activeView = viewName;
  document.querySelectorAll(".view-tab").forEach((btn) => btn.classList.toggle("active", btn.dataset.view === viewName));
  document.querySelectorAll(".view-section").forEach((sec) => sec.classList.toggle("active", sec.id === `view-${viewName}`));
  if (viewName === "archive" && !APP.archiveQueriedOnce) {
    runArchiveQuery({ keepPage: Boolean(options.keepArchivePage), preserveSort: Boolean(options.preserveArchiveSort) });
  }
  if (viewName === "cluster") renderClusterView();
}

export function applyKpiFilter(kind) {
  document.querySelectorAll(".kpi-card").forEach((c) => c.classList.remove("active-kpi"));
  const map = { all: "kpi-all", high: "kpi-high", watchlist: "kpi-watchlist", private: "kpi-private" };
  if (map[kind]) document.getElementById(map[kind])?.classList.add("active-kpi");
  switchView("live");
  if (kind === "all") resetLiveFilters();
  else if (kind === "high") {
    resetLiveFilters(false);
    const imp = document.getElementById("live-importance");
    if (imp) imp.value = "4";
    renderLiveFeed();
  } else if (kind === "watchlist") {
    if (APP.watchlistCollapsed) toggleWatchlistCollapse(false);
    document.getElementById("watchlist-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
  } else if (kind === "private") {
    resetLiveFilters(false);
    const ch = document.getElementById("live-channel");
    if (ch) ch.value = "PRIVATE_LOCAL";
    renderLiveFeed();
  }
}

function openAnalysisNav(eventId) {
  if (!eventId) return;
  const ev = findEventInClientState(eventId);
  markEventRead(eventId, true);
  saveDashboardNavState();
  navAnalysisPage(eventId, ev, false);
}

function openAuditNav(eventId) {
  if (!eventId) return;
  const ev = findEventInClientState(eventId);
  markEventRead(eventId, true);
  saveDashboardNavState();
  navAuditPage(eventId, ev, false);
}

function openDrilldownNav(eventId, presetSourceId = "", presetDrilldownId = "") {
  if (!eventId && !presetDrilldownId) return;
  const ev = eventId ? findEventInClientState(eventId) : null;
  if (eventId) markEventRead(eventId, true);
  saveDashboardNavState();
  navDrilldownPage(eventId || "", presetSourceId || "", presetDrilldownId || "", ev, false);
}

function openPrivateNav() {
  saveDashboardNavState();
  navPrivatePage(false);
}

function syncCrossTabState() {
  try {
    const prefs = loadPrefs();
    if (Array.isArray(prefs.readIds)) APP.readIds = new Set(prefs.readIds);
    if (Array.isArray(prefs.starredIds)) APP.starredIds = new Set(prefs.starredIds);
    if (APP.dashboard && APP.activeView === "live") renderLiveFeed(true);
    const dirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || "";
    if (dirtyAt && dirtyAt !== _lastSeenDirtyAt) {
      _lastSeenDirtyAt = dirtyAt;
      loadDashboard({ silent: true, preserveViewState: true });
    }
  } catch { /* ignore */ }
}

function applyPrefsToUI() {
  toggleWatchlistCollapse(APP.watchlistCollapsed);
  toggleAnalyticsCollapse(APP.analyticsCollapsed);
  document.querySelectorAll("#card-mode-switch .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.mode === APP.cardMode));
  const noiseCb = document.getElementById("cluster-hide-noise");
  if (noiseCb) noiseCb.checked = APP.hideClusterNoise;
  const tBtn = document.getElementById("btn-arch-mode-timeline");
  const tblBtn = document.getElementById("btn-arch-mode-table");
  if (tBtn && tblBtn) {
    tBtn.className = APP.archiveMode === "timeline" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
    tblBtn.className = APP.archiveMode === "table" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  }
  const archSortEl = document.getElementById("arch-sort");
  if (archSortEl && ["date_desc", "imp_desc", "density_desc"].includes(APP.archiveSort)) archSortEl.value = APP.archiveSort;
  updateRefreshButtonLabel();
  updateBatchArchiveButton();
  initStickyHeaderObserver();
  bindWatchlistViewportScroll();
}

// Register internal cross-module hooks
APP.hooks = {
  loadDashboard,
  renderHeaderAndKpis,
  renderLiveFeed,
  renderBuTabs,
  renderAnalyticsStrip,
  renderClusterView,
  switchView,
  toggleWatchlistCollapse,
  updateRefreshButtonLabel,
  openAuditDrawer: openAuditNav,
};

// Expose declarative DOM event handlers on window
Object.assign(window, {
  openBudgetCenterModal, openModal, closeModal, copyText,
  scrollBackToKpiTop, toggleFilterDrawer, toggleWatchlistCollapse, toggleAnalyticsCollapse,
  applyKpiFilter, switchView,
  scrollWatchlistTo, extendWatchlist, unfollowWatchlist, reactivateWatchlist,
  openManualArchiveEventModal, executeManualArchiveEvent, executeBatchManualArchive,
  openWatchlistModal, pinEventToWatchlist, runWatchlistClusterPreview, toggleWlPreviewEvent, submitNewWatchlist,
  openDimensionModal, analyzeDimension, adoptSuggestionAndRetest, saveNewDimension, triggerDimensionReclassify,
  showTrendTooltip, hideTrendTooltip, toggleDateFilter, toggleSourceFilter,
  selectBuTab, selectSubUnit, toggleBuDropdown, toggleDimFilter, filterByDimension, filterByEntity,
  toggleQuickFilter, setCardMode, toggleWatchlistFilter, clearWatchlistFilter, resetLiveFilters,
  toggleStarEvent, toggleReadEvent, markEventRead, markAllFilteredRead,
  toggleLiveSelect, toggleLiveSelectAll, exportLiveSelectedBrief, reshuffleRandomBackfill, goToLivePage, renderLiveFeed,
  triggerRefresh, repreviewRefreshEstimate, confirmScopedRefresh, openLastRefreshAuditModal,
  removeRefreshKeyword, addRefreshKeywordFromInput, resetRefreshKeywordsToDefault,
  markArchiveFiltersDirty, resetArchiveFilters, runArchiveQuery, onArchiveSortChange,
  onArchivePageSizeChange, goToArchivePage, setArchiveMode, toggleArchiveSelect, toggleArchiveSelectAll, exportSelectedBrief,
  triggerClustering, onDimensionLensChange, toggleHideClusterNoise, zoomUmap, resetUmapZoom,
  onUmapBubbleClick, showUmapTooltip, hideUmapTooltip, selectCluster,
  exportCurrentClusterBrief, trackCurrentCluster, jumpFromHeatmap,
  openAnalysisPage: openAnalysisNav, openAuditDrawer: openAuditNav,
  openDrilldownModal: openDrilldownNav, openPrivateModal: openPrivateNav,
});

// Global UI listeners
document.addEventListener("click", (e) => {
  if (APP.openBuDropdown && !e.target.closest(".bu-tab-wrap")) closeAllBuDropdowns();
});
window.addEventListener("storage", (e) => {
  if (!e || e.key === PREFS_KEY || e.key === DASHBOARD_DIRTY_KEY) syncCrossTabState();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") syncCrossTabState();
});
window.addEventListener("pageshow", (e) => {
  if (e && e.persisted) syncCrossTabState();
});
window.addEventListener("pagehide", () => saveDashboardNavState());
window.addEventListener("oih:themechange", () => {
  if (APP.dashboard) {
    renderAnalyticsStrip();
    if (APP.activeView === "cluster") renderClusterView();
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (APP.openBuDropdown) return closeAllBuDropdowns();
    toggleFilterDrawer(false);
    const openModals = [...document.querySelectorAll(".modal-backdrop.open")];
    if (openModals.length) openModals[openModals.length - 1].classList.remove("open");
    return;
  }
  const tag = (document.activeElement?.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    if (APP.activeView === "archive") {
      document.getElementById("arch-keyword")?.focus();
    } else {
      if (APP.activeView !== "live") switchView("live");
      document.getElementById("live-keyword")?.focus();
    }
  }
});

async function bootDashboard() {
  applyPrefsToUI();
  await initWorkbenchShell({
    isSubpage: false,
    autoLoadTaxonomy: false,
    kindHandlers: {
      refresh: {
        actionLabel: "📋 查看明细",
        onComplete: async (done) => {
          APP.refreshInProgress = false;
          updateRefreshButtonLabel();
          const r = done.result || {};
          APP.lastRefreshResult = { ...r, run_at: (r.state && r.state.last_run_at) || new Date().toISOString() };
          showToast(`定向刷新完成：新增 ${r.new_events_count || 0} 条，合并 ${r.merged_events_count || 0} 条`, "success");
          await loadDashboard({ silent: true, preserveViewState: true });
        },
        onError: (fail) => { APP.refreshInProgress = false; updateRefreshButtonLabel(); showToast(`刷新失败: ${fail.error || "未知错误"}`, "error"); },
        onAction: () => { if (APP.lastRefreshResult) openRefreshResultModal(APP.lastRefreshResult); },
      },
      cluster: {
        onComplete: (done) => {
          if (!done.result || !APP.dashboard) return;
          APP.dashboard.clusters_summary = done.result;
          APP.selectedClusterId = done.result.clusters?.[0]?.cluster_id ?? null;
          renderHeaderAndKpis();
          renderClusterView();
          showToast(`二次聚类完成：${done.result.total_events} 条事件聚为 ${done.result.cluster_count} 个专题簇`, "success");
        },
      },
      dimension_reclassify: {
        onComplete: async (done) => {
          const r = done.result || {};
          showToast(`存量维度回填完成：更新 ${r.updated_events || 0} 条事件`, "success");
          if (!r.dry_run) await loadDashboard({ silent: true, preserveViewState: true });
        },
      },
      drilldown: {
        actionLabel: "🔬 查看报告",
        onAction: (done) => { const rep = done.result || {}; openDrilldownNav(rep.event_id || "", "", rep.drilldown_id || ""); },
      },
    },
  });

  const cached = loadDashboardCache();
  if (cached && cached.data) {
    APP.dashboard = cached.data;
    const prefs = loadPrefs();
    if (Array.isArray(prefs.readIds)) APP.readIds = new Set(prefs.readIds);
    if (Array.isArray(prefs.starredIds)) APP.starredIds = new Set(prefs.starredIds);
    const savedScrollY = restoreDashboardNavState(switchView);
    renderDashboardData({ preserveRandomOrder: true, preservePage: true });
    if (savedScrollY > 0) requestAnimationFrame(() => window.scrollTo(0, savedScrollY));
    let currentDirtyAt = "";
    try { currentDirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || ""; } catch { /* ignore */ }
    if ((currentDirtyAt && currentDirtyAt !== (cached.dirtyAt || "")) || Date.now() - Number(cached.savedAt || 0) >= DASHBOARD_CACHE_FRESH_MS) {
      await loadDashboard({ silent: true, preserveViewState: true });
    } else {
      setTimeout(() => prefetchAnalysisBundle({ force: false }), 120);
    }
    return;
  }
  await loadDashboard();
}

bootDashboard();
