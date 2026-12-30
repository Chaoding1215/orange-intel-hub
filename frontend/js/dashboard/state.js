/**
 * Shared Dashboard Reactive State Container, Preferences, Nav-State Cache,
 * Sticky Header Observer, Single-Instance Filter Drawer, and Visualization Token Reader.
 */

import { esc } from "../core/api.js";
import {
  loadNavState,
  loadPrefs,
  saveDashboardCache,
  saveNavState,
  savePrefsPatch,
} from "../core/workbench-shell.js";

const INITIAL_PREFS = loadPrefs();
export const DASHBOARD_CACHE_FRESH_MS = 60 * 1000;
export const NAV_STATE_TTL_MS = 30 * 60 * 1000;

export const APP = {
  dashboard: null,
  activeView: "live",
  selectedBU: "ALL",
  selectedSubUnit: null,
  openBuDropdown: null,
  selectedWatchlistId: null,
  selectedDims: new Set(),
  selectedDate: null,
  selectedSourceKey: null,
  selectedSourceLabel: "",
  onlyMultiSource: false,
  onlyPdf: false,
  cardMode: INITIAL_PREFS.cardMode || "full",
  liveSelectedIds: new Set(),
  livePage: 1,
  livePageSize: 6,
  liveFilterSignature: "",
  liveRandomOrder: [],
  lastFilteredEvents: [],
  starredIds: new Set(Array.isArray(INITIAL_PREFS.starredIds) ? INITIAL_PREFS.starredIds : []),
  readIds: new Set(Array.isArray(INITIAL_PREFS.readIds) ? INITIAL_PREFS.readIds : []),
  watchlistCollapsed: Boolean(INITIAL_PREFS.watchlistCollapsed),
  analyticsCollapsed: Boolean(INITIAL_PREFS.analyticsCollapsed),
  archiveResults: [],
  archiveTotalMatched: 0,
  archiveAppliedFilters: null,
  archiveSemanticReranked: false,
  archivePage: 1,
  archivePageSize: [10, 20, 50].includes(Number(INITIAL_PREFS.archivePageSize)) ? Number(INITIAL_PREFS.archivePageSize) : 10,
  archiveSort: ["date_desc", "imp_desc", "density_desc"].includes(INITIAL_PREFS.archiveSort) ? INITIAL_PREFS.archiveSort : "date_desc",
  archiveQueriedOnce: false,
  archiveQuerySeq: 0,
  archiveAbortController: null,
  pendingArchDim: null,
  archiveMode: INITIAL_PREFS.archiveMode || "timeline",
  archiveSelectedIds: new Set(),
  selectedClusterId: null,
  hideClusterNoise: Boolean(INITIAL_PREFS.hideClusterNoise),
  dimensionLensAlpha: Number.isFinite(Number(INITIAL_PREFS.dimensionLensAlpha)) ? Number(INITIAL_PREFS.dimensionLensAlpha) : 0,
  umapZoom: 1,
  pendingArchiveWlId: null,
  pendingArchiveEventId: null,
  refreshInProgress: false,
  pendingRefreshScope: null,
  pendingRefreshEstimate: null,
  pendingRefreshKeywords: [],
  pendingRefreshDefaultKeywords: [],
  lastRefreshResult: null,
  wlPreviewData: null,
  wlPreviewSelectedIds: new Set(),
  pendingWatchlistIds: new Set(),
  lastDimAnalysis: null,
  lastCreatedDimCode: "",
  // Cross-module callbacks registered by dashboard/app.js
  hooks: {},
};

export function savePrefs() {
  savePrefsPatch({
    cardMode: APP.cardMode,
    watchlistCollapsed: APP.watchlistCollapsed,
    analyticsCollapsed: APP.analyticsCollapsed,
    archiveMode: APP.archiveMode,
    archivePageSize: APP.archivePageSize,
    archiveSort: ["date_desc", "imp_desc", "density_desc"].includes(APP.archiveSort) ? APP.archiveSort : "date_desc",
    hideClusterNoise: APP.hideClusterNoise,
    dimensionLensAlpha: APP.dimensionLensAlpha,
    starredIds: [...APP.starredIds].slice(-300),
    readIds: [...APP.readIds].slice(-500),
  });
}

export function escapeRegex(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function highlightText(raw, kw) {
  const text = String(raw ?? "");
  const q = String(kw ?? "").trim();
  if (!q) return esc(text);
  const re = new RegExp(`(${escapeRegex(q)})`, "gi");
  return text
    .split(re)
    .map((part, idx) => (idx % 2 === 1 ? `<mark class="hl-mark">${esc(part)}</mark>` : esc(part)))
    .join("");
}

export function formatDurationZh(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return r > 0 ? `${m} 分 ${r} 秒` : `${m} 分钟`;
}

export function openModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.add("open");
}

export function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.remove("open");
}

export function toggleFilterDrawer(forceOpen = null) {
  const sidebar = document.getElementById("filter-sidebar");
  const backdrop = document.getElementById("filter-drawer-backdrop");
  if (!sidebar) return;
  const next = forceOpen !== null ? Boolean(forceOpen) : !sidebar.classList.contains("drawer-open");
  sidebar.classList.toggle("drawer-open", next);
  if (backdrop) backdrop.classList.toggle("open", next);
}

export function syncStickySidebarTop() {
  const hdr = document.getElementById("command-header");
  if (!hdr) return;
  const topVal = Math.max(60, hdr.offsetHeight + 12);
  document.documentElement.style.setProperty("--sticky-sidebar-top", `${topVal}px`);
}

export function scrollBackToKpiTop() {
  window.scrollTo({ top: 0, behavior: "smooth" });
}

export function initStickyHeaderObserver() {
  const hdr = document.getElementById("command-header");
  const hero = document.getElementById("command-hero-band");
  if (!hdr || !hero) return;
  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (!entry) return;
        hdr.classList.toggle("scrolled-compact", !entry.isIntersecting);
      },
      { root: null, threshold: 0.05 }
    );
    io.observe(hero);
  } else {
    window.addEventListener(
      "scroll",
      () => {
        const rect = hero.getBoundingClientRect();
        hdr.classList.toggle("scrolled-compact", rect.bottom <= hdr.offsetHeight);
      },
      { passive: true }
    );
  }
  syncStickySidebarTop();
  window.addEventListener("resize", syncStickySidebarTop, { passive: true });
}

export function eventMatchesSubUnit(ev, subUnitObj) {
  if (!subUnitObj) return true;
  const terms = (subUnitObj.match_terms || []).map((t) => String(t || "").trim().toLowerCase()).filter(Boolean);
  if (!terms.length) return true;
  const ents = ev.entities || {};
  const entStr = [
    ...(ents.executives || []),
    ...(ents.vendors_partners || []),
    ...(ents.regulators || []),
    ...(ents.competitors || []),
  ].join(" ");
  const hay = `${ev.title || ""} ${ev.title_original || ""} ${ev.summary || ""} ${(ev.summary_points || []).join(" ")} ${ev.strategic_significance || ""} ${ev.future_impact || ""} ${ev.evidence_quote_zh || ""} ${ev.evidence_quote || ""} ${ev.source_name || ""} ${entStr}`.toLowerCase();
  return terms.some((t) => hay.includes(t));
}

export function findEventInClientState(eventId) {
  const liveEvents = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  return liveEvents.find((e) => e.event_id === eventId) || (APP.archiveResults || []).find((e) => e.event_id === eventId) || null;
}

export function getVizPalette() {
  const cs = getComputedStyle(document.documentElement);
  const v = (name, fallback) => (cs.getPropertyValue(name) || "").trim() || fallback;
  const series = [];
  for (let i = 1; i <= 10; i += 1) {
    series.push(v(`--viz-series-${i}`, "currentColor"));
  }
  return {
    series,
    grid: v("--viz-grid", "currentColor"),
    axis: v("--viz-axis", "currentColor"),
    label: v("--viz-label", "currentColor"),
    barBase: v("--viz-bar-base", "currentColor"),
    barAccent: v("--viz-bar-accent", "currentColor"),
    noise: v("--viz-noise", "currentColor"),
    surface: v("--bg-surface", "transparent"),
    border: v("--border-subtle", "currentColor"),
    textPrimary: v("--text-primary", "currentColor"),
    textSecondary: v("--text-secondary", "currentColor"),
    textOnBrand: v("--text-on-brand", "currentColor"),
    brandText: v("--accent-brand-text", "currentColor"),
    success: v("--status-success", "currentColor"),
    warn: v("--status-warn", "currentColor"),
    danger: v("--status-danger", "currentColor"),
    info: v("--status-info", "currentColor"),
  };
}

export function saveDashboardNavState() {
  try {
    if (APP.dashboard) saveDashboardCache(APP.dashboard);
    const valOf = (id) => {
      const el = document.getElementById(id);
      return el ? el.value : "";
    };
    const checkedOf = (id) => {
      const el = document.getElementById(id);
      return Boolean(el && el.checked);
    };
    saveNavState({
      activeView: APP.activeView || "live",
      selectedBU: APP.selectedBU || "ALL",
      selectedSubUnit: APP.selectedSubUnit || null,
      selectedWatchlistId: APP.selectedWatchlistId || null,
      selectedDims: [...APP.selectedDims],
      selectedDate: APP.selectedDate || null,
      selectedSourceKey: APP.selectedSourceKey || null,
      selectedSourceLabel: APP.selectedSourceLabel || "",
      onlyMultiSource: Boolean(APP.onlyMultiSource),
      onlyPdf: Boolean(APP.onlyPdf),
      livePage: APP.livePage || 1,
      liveSelectedIds: [...APP.liveSelectedIds],
      liveRandomOrder: Array.isArray(APP.liveRandomOrder) ? APP.liveRandomOrder.slice(0, 400) : [],
      liveKeyword: valOf("live-keyword"),
      liveReadState: valOf("live-read-state") || "ALL",
      liveHeat: valOf("live-heat") || "ALL",
      liveImportance: valOf("live-importance") || "1",
      liveDensity: valOf("live-density") || "0",
      liveChannel: valOf("live-channel") || "ALL",
      liveSort: valOf("live-sort") || "date_desc",
      archBu: valOf("arch-bu") || "ALL",
      archIncludeRelated: checkedOf("arch-include-related"),
      archDim: valOf("arch-dim") || APP.pendingArchDim || "ALL",
      archChannel: valOf("arch-channel") || "ALL",
      archDateFrom: valOf("arch-date-from") || "",
      archDateTo: valOf("arch-date-to") || "",
      archMinImp: valOf("arch-min-imp") || "1",
      archKeyword: valOf("arch-keyword") || "",
      archSemantic: valOf("arch-semantic") || "",
      archSort: valOf("arch-sort") || APP.archiveSort || "date_desc",
      archPage: APP.archivePage || 1,
      scrollY: window.scrollY || 0,
    });
  } catch {
    // ignore storage errors
  }
}

export function restoreDashboardNavState(switchViewFn) {
  try {
    const st = loadNavState();
    if (!st || Date.now() - Number(st.savedAt || 0) > NAV_STATE_TTL_MS) return 0;

    APP.selectedBU = st.selectedBU || "ALL";
    APP.selectedSubUnit = st.selectedSubUnit || null;
    APP.selectedWatchlistId = st.selectedWatchlistId || null;
    APP.selectedDims = new Set(Array.isArray(st.selectedDims) ? st.selectedDims : []);
    APP.selectedDate = st.selectedDate || null;
    APP.selectedSourceKey = st.selectedSourceKey || null;
    APP.selectedSourceLabel = st.selectedSourceLabel || "";
    APP.onlyMultiSource = Boolean(st.onlyMultiSource);
    APP.onlyPdf = Boolean(st.onlyPdf);
    APP.livePage = Math.max(1, Number(st.livePage) || 1);
    APP.liveSelectedIds = new Set(Array.isArray(st.liveSelectedIds) ? st.liveSelectedIds : []);
    if (Array.isArray(st.liveRandomOrder) && st.liveRandomOrder.length) APP.liveRandomOrder = st.liveRandomOrder;

    const setVal = (id, val) => {
      const el = document.getElementById(id);
      if (el && val !== undefined && val !== null) el.value = String(val);
    };
    setVal("live-keyword", st.liveKeyword || "");
    setVal("live-read-state", st.liveReadState || "ALL");
    setVal("live-heat", st.liveHeat || "ALL");
    setVal("live-importance", st.liveImportance || "1");
    setVal("live-density", st.liveDensity || "0");
    setVal("live-channel", st.liveChannel || "ALL");
    setVal("live-sort", st.liveSort || "date_desc");

    setVal("arch-bu", st.archBu || "ALL");
    const incEl = document.getElementById("arch-include-related");
    if (incEl) incEl.checked = Boolean(st.archIncludeRelated);
    APP.pendingArchDim = st.archDim || "ALL";
    setVal("arch-dim", st.archDim || "ALL");
    setVal("arch-channel", st.archChannel || "ALL");
    setVal("arch-date-from", st.archDateFrom || "");
    setVal("arch-date-to", st.archDateTo || "");
    setVal("arch-min-imp", st.archMinImp || "1");
    setVal("arch-keyword", st.archKeyword || "");
    setVal("arch-semantic", st.archSemantic || "");
    APP.archivePage = Math.max(1, Number(st.archPage) || 1);
    if (st.archSort && ["date_desc", "imp_desc", "density_desc"].includes(st.archSort)) {
      APP.archiveSort = st.archSort;
      setVal("arch-sort", st.archSort);
    }

    if (st.activeView && st.activeView !== "live" && typeof switchViewFn === "function") {
      switchViewFn(st.activeView, {
        keepArchivePage: st.activeView === "archive",
        preserveArchiveSort: st.activeView === "archive" && Boolean(st.archSort && st.archSort !== "semantic_desc"),
      });
    }
    return Number(st.scrollY || 0);
  } catch {
    return 0;
  }
}
