/**
 * Cross-Cutting Contract 5 — WorkbenchShell
 * Shared local/session caches, dirty-state sync, same-tab navigation,
 * safe Markdown & authentic original_url rendering, light/dark theme toggle,
 * and unified page bootstrapper mounting GlobalJobDock + BudgetBadge + TaxonomyStore.
 */

import { esc, safeHttpUrl, showToast } from "./api.js";
import { mountSubpageBudgetBadge } from "./budget-ui.js";
import { mountGlobalJobDock } from "./job-dock.js";
import { ensureTaxonomyLoaded } from "./taxonomy-store.js";

export const PREFS_KEY = "orange_intel_prefs_v1";
export const PREVIEW_CACHE_PREFIX = "oih_event_preview_";
export const ANALYSIS_CACHE_PREFIX = "oih_analysis_cache_v5_";
export const ANALYSIS_BUNDLE_CACHE_KEY = "oih_analysis_bundle_v5";
export const AUDIT_CACHE_PREFIX = "oih_audit_doc_v1_";
export const DASHBOARD_CACHE_KEY = "oih_dashboard_cache_v1";
export const NAV_STATE_KEY = "oih_dashboard_nav_state_v1";
export const BRIEF_DRAFT_PREFIX = "oih_brief_draft_";
export const DASHBOARD_DIRTY_KEY = "oih_dashboard_dirty_at";
export const THEME_KEY = "oih_theme_v1";

const SUBPAGE_CACHE_TTL_MS = 10 * 60 * 1000;
const ANALYSIS_BUNDLE_TTL_MS = 30 * 60 * 1000;

/* ======================== THEME SWITCHING ======================== */
export function getTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "dark" || saved === "light") return saved;
  } catch {
    // ignore
  }
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

export function applyTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch {
    // ignore
  }
  document.querySelectorAll("[data-oih-theme-toggle='1']").forEach((btn) => {
    btn.textContent = next === "dark" ? "☀️ 浅色" : "🌙 深色";
    btn.title = next === "dark" ? "切换为浅色主题" : "切换为深色主题";
  });
  window.dispatchEvent(new CustomEvent("oih:themechange", { detail: { theme: next } }));
  return next;
}

export function toggleTheme() {
  return applyTheme(getTheme() === "dark" ? "light" : "dark");
}

export function mountThemeToggle(targetSelector = ".subpage-nav-actions, .command-actions") {
  applyTheme(getTheme());
  const host = document.querySelector(targetSelector);
  if (!host || host.querySelector("[data-oih-theme-toggle='1']")) return;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "oih-theme-toggle-btn";
  btn.setAttribute("data-oih-theme-toggle", "1");
  btn.textContent = getTheme() === "dark" ? "☀️ 浅色" : "🌙 深色";
  btn.addEventListener("click", () => toggleTheme());
  host.appendChild(btn);
}

/* ======================== PREFERENCES & PERSONAL MARKS ======================== */
export function loadPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

export function savePrefsPatch(patch) {
  try {
    const cur = loadPrefs();
    localStorage.setItem(PREFS_KEY, JSON.stringify({ ...cur, ...patch }));
  } catch {
    // ignore quota errors
  }
}

export function getReadSet() {
  const p = loadPrefs();
  return new Set(Array.isArray(p.readIds) ? p.readIds : []);
}

export function getStarredSet() {
  const p = loadPrefs();
  return new Set(Array.isArray(p.starredIds) ? p.starredIds : []);
}

export function markEventReadLocal(eventId) {
  if (!eventId) return false;
  const set = getReadSet();
  if (set.has(eventId)) return false;
  set.add(eventId);
  savePrefsPatch({ readIds: [...set].slice(-500) });
  return true;
}

export function toggleReadLocal(eventId) {
  const set = getReadSet();
  const isRead = !set.has(eventId);
  if (isRead) set.add(eventId);
  else set.delete(eventId);
  savePrefsPatch({ readIds: [...set].slice(-500) });
  return isRead;
}

export function toggleStarLocal(eventId) {
  const set = getStarredSet();
  const isStarred = !set.has(eventId);
  if (isStarred) set.add(eventId);
  else set.delete(eventId);
  savePrefsPatch({ starredIds: [...set].slice(-300) });
  return isStarred;
}

/* ======================== SESSION / CROSS-PAGE CACHES ======================== */
function _safeSessionSet(key, value) {
  const serialized = typeof value === "string" ? value : JSON.stringify(value);
  try {
    sessionStorage.setItem(key, serialized);
    return true;
  } catch {
    try {
      const removable = [];
      for (let i = 0; i < sessionStorage.length; i += 1) {
        const k = sessionStorage.key(i);
        if (!k || k === key || k === DASHBOARD_CACHE_KEY || k === NAV_STATE_KEY) continue;
        if (
          k.startsWith(ANALYSIS_CACHE_PREFIX) ||
          k.startsWith(AUDIT_CACHE_PREFIX) ||
          k.startsWith(PREVIEW_CACHE_PREFIX)
        ) {
          removable.push(k);
        }
      }
      removable.forEach((k) => sessionStorage.removeItem(k));
      sessionStorage.setItem(key, serialized);
      return true;
    } catch {
      return false;
    }
  }
}

export function cacheEventPreview(ev) {
  if (!ev || !ev.event_id) return;
  _safeSessionSet(PREVIEW_CACHE_PREFIX + ev.event_id, ev);
}

export function getCachedEventPreview(eventId) {
  if (!eventId) return null;
  try {
    const raw = sessionStorage.getItem(PREVIEW_CACHE_PREFIX + eventId);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function saveDashboardCache(dashboard) {
  if (!dashboard || typeof dashboard !== "object") return;
  let dirtyAt = "";
  try {
    dirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || "";
  } catch {
    // ignore
  }
  _safeSessionSet(DASHBOARD_CACHE_KEY, { savedAt: Date.now(), dirtyAt, data: dashboard });
}

export function loadDashboardCache() {
  try {
    const raw = sessionStorage.getItem(DASHBOARD_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && parsed.data && typeof parsed.data === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function saveNavState(state) {
  if (!state || typeof state !== "object") return;
  _safeSessionSet(NAV_STATE_KEY, { savedAt: Date.now(), ...state });
}

export function loadNavState() {
  try {
    const raw = sessionStorage.getItem(NAV_STATE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function cacheAnalysisResult(eventId, payload) {
  if (!eventId || !payload) return;
  _safeSessionSet(ANALYSIS_CACHE_PREFIX + eventId, { savedAt: Date.now(), data: payload });
}

export function getCachedAnalysisResult(eventId) {
  if (!eventId) return null;
  try {
    const raw = sessionStorage.getItem(ANALYSIS_CACHE_PREFIX + eventId);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.data) return null;
    if (Date.now() - Number(parsed.savedAt || 0) > SUBPAGE_CACHE_TTL_MS) {
      sessionStorage.removeItem(ANALYSIS_CACHE_PREFIX + eventId);
      return null;
    }
    return parsed.data;
  } catch {
    return null;
  }
}

export function saveAnalysisBundleCache(bundle) {
  if (!bundle || typeof bundle !== "object" || !bundle.items || typeof bundle.items !== "object") return false;
  return _safeSessionSet(ANALYSIS_BUNDLE_CACHE_KEY, {
    savedAt: Date.now(),
    generated_at: bundle.generated_at || "",
    graph_min_sources: bundle.graph_min_sources || 4,
    dashboardLastRunAt: bundle.dashboardLastRunAt || "",
    items: bundle.items,
  });
}

export function loadAnalysisBundleCache() {
  try {
    const raw = sessionStorage.getItem(ANALYSIS_BUNDLE_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.items || typeof parsed.items !== "object") return null;
    if (Date.now() - Number(parsed.savedAt || 0) > ANALYSIS_BUNDLE_TTL_MS) {
      sessionStorage.removeItem(ANALYSIS_BUNDLE_CACHE_KEY);
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export function getCachedBundleAnalysis(eventId, expectedUpdatedAt = "") {
  if (!eventId) return null;
  const bundle = loadAnalysisBundleCache();
  if (!bundle || !bundle.items) return null;
  const item = bundle.items[eventId];
  if (!item || !item.analysis || typeof item.analysis !== "object") return null;
  if (expectedUpdatedAt && item.last_updated_at && String(item.last_updated_at) !== String(expectedUpdatedAt)) {
    return null;
  }
  return item;
}

export function patchCachedBundleAnalysis(eventId, item) {
  if (!eventId || !item || !item.analysis) return false;
  try {
    const existing = loadAnalysisBundleCache() || {
      savedAt: Date.now(),
      generated_at: "",
      graph_min_sources: 4,
      dashboardLastRunAt: "",
      items: {},
    };
    existing.items[eventId] = {
      event_id: eventId,
      last_updated_at: item.last_updated_at || "",
      sources: Array.isArray(item.sources) ? item.sources : [],
      analysis: item.analysis,
    };
    return saveAnalysisBundleCache(existing);
  } catch {
    return false;
  }
}

export function cacheAuditDoc(eventId, doc) {
  if (!eventId || !doc) return;
  _safeSessionSet(AUDIT_CACHE_PREFIX + eventId, { savedAt: Date.now(), data: doc });
}

export function getCachedAuditDoc(eventId) {
  if (!eventId) return null;
  try {
    const raw = sessionStorage.getItem(AUDIT_CACHE_PREFIX + eventId);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.data) return null;
    if (Date.now() - Number(parsed.savedAt || 0) > SUBPAGE_CACHE_TTL_MS) {
      sessionStorage.removeItem(AUDIT_CACHE_PREFIX + eventId);
      return null;
    }
    return parsed.data;
  } catch {
    return null;
  }
}

export function saveBriefDraft(eventIds, briefTitle = "") {
  const key = `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
  try {
    localStorage.setItem(
      BRIEF_DRAFT_PREFIX + key,
      JSON.stringify({
        event_ids: [...eventIds],
        brief_title: briefTitle || "",
        created_at: new Date().toISOString(),
      })
    );
  } catch {
    // fallback handled via query params
  }
  return key;
}

export function loadBriefDraft(key) {
  if (!key) return null;
  try {
    const raw = localStorage.getItem(BRIEF_DRAFT_PREFIX + key);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function markDashboardDirty() {
  try {
    localStorage.setItem(DASHBOARD_DIRTY_KEY, String(Date.now()));
  } catch {
    // ignore
  }
}

/* ======================== SAME-TAB NAVIGATION ======================== */
function _openUrl(url, newTab = false) {
  if (newTab) {
    const win = window.open(url, "_blank", "noopener");
    if (win) return;
  }
  window.location.href = url;
}

export function goBackToDashboard(evt) {
  if (evt && (evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey || evt.button === 1)) {
    return true;
  }
  if (evt && typeof evt.preventDefault === "function") evt.preventDefault();
  try {
    if (document.referrer && window.history.length > 1) {
      const refUrl = new URL(document.referrer);
      if (refUrl.origin === window.location.origin && (refUrl.pathname === "/" || refUrl.pathname === "/index.html")) {
        window.history.back();
        return false;
      }
    }
  } catch {
    // fallback to direct navigation
  }
  window.location.href = "/";
  return false;
}

export function buildAnalysisUrl(eventId) {
  return `/analysis?event_id=${encodeURIComponent(eventId || "")}`;
}

export function buildAuditUrl(eventId) {
  return `/audit?event_id=${encodeURIComponent(eventId || "")}`;
}

export function buildDrilldownUrl(eventId, sourceId = "", drilldownId = "") {
  const params = new URLSearchParams();
  if (eventId) params.set("event_id", eventId);
  if (sourceId) params.set("source_id", sourceId);
  if (drilldownId) params.set("drilldown_id", drilldownId);
  const qs = params.toString();
  return qs ? `/drilldown?${qs}` : "/drilldown";
}

export function buildBriefUrl(eventIds, briefTitle = "") {
  const ids = (eventIds || []).filter(Boolean);
  const draftKey = saveBriefDraft(ids, briefTitle);
  const params = new URLSearchParams();
  params.set("draft", draftKey);
  if (ids.length <= 25) {
    params.set("event_ids", ids.join(","));
    if (briefTitle) params.set("title", briefTitle);
  }
  return `/brief?${params.toString()}`;
}

export function openAnalysisPage(eventId, evPreview = null, newTab = false) {
  if (evPreview) cacheEventPreview(evPreview);
  markEventReadLocal(eventId);
  _openUrl(buildAnalysisUrl(eventId), newTab);
}

export function openAuditPage(eventId, evPreview = null, newTab = false) {
  if (evPreview) cacheEventPreview(evPreview);
  markEventReadLocal(eventId);
  _openUrl(buildAuditUrl(eventId), newTab);
}

export function openDrilldownPage(eventId, sourceId = "", drilldownId = "", evPreview = null, newTab = false) {
  if (evPreview) cacheEventPreview(evPreview);
  if (eventId) markEventReadLocal(eventId);
  _openUrl(buildDrilldownUrl(eventId, sourceId, drilldownId), newTab);
}

export function openBriefPage(eventIds, briefTitle = "", newTab = false) {
  if (!eventIds || !eventIds.length) {
    showToast("请先勾选至少一条情报", "error");
    return;
  }
  _openUrl(buildBriefUrl(eventIds, briefTitle), newTab);
}

export function openPrivatePage(newTab = false) {
  _openUrl("/private", newTab);
}

/* ======================== SAFE MARKDOWN & ORIGINAL_URL RENDERER ======================== */
export function renderSafeExternalLink(url, label, className = "") {
  const safe = safeHttpUrl(url);
  if (!safe) return `<span>${esc(label || "")}</span>`;
  const clsAttr = className ? ` class="${esc(className)}"` : "";
  return `<a href="${esc(safe)}" target="_blank" rel="noopener noreferrer"${clsAttr}>${esc(label || safe)}</a>`;
}

export function renderInlineMd(raw) {
  let s = esc(raw);
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_, lbl, href) => {
    const safe = safeHttpUrl(href);
    return safe
      ? `<a href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${lbl} ↗</a>`
      : lbl;
  });
  s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  return s;
}

export function renderMarkdownRich(mdText) {
  const text = String(mdText || "").replace(/\r\n/g, "\n");
  let bodyText = text;
  let yamlHtml = "";

  if (text.startsWith("---\n")) {
    const endIdx = text.indexOf("\n---\n", 4);
    if (endIdx > 4) {
      const yamlBlock = text.slice(4, endIdx);
      bodyText = text.slice(endIdx + 5).trim();
      const keepKeys = new Set([
        "event_id",
        "published_date",
        "primary_bu",
        "importance",
        "info_density_score",
        "source_channel",
        "source_name",
        "verification_status",
        "sources_count",
      ]);
      const pairs = [];
      yamlBlock.split("\n").forEach((ln) => {
        const m = ln.match(/^([a-zA-Z0-9_]+):\s*(.+)$/);
        if (m && keepKeys.has(m[1])) pairs.push([m[1], m[2].replace(/^['"]|['"]$/g, "")]);
      });
      if (pairs.length) {
        yamlHtml = `<div class="md-yaml-grid">${pairs
          .map(([k, v]) => `<div class="md-yaml-kv"><span class="md-yaml-k">${esc(k)}:</span><span class="md-yaml-v" title="${esc(v)}">${esc(v)}</span></div>`)
          .join("")}</div>`;
      }
    }
  }

  const lines = bodyText.split("\n");
  let out = yamlHtml;
  let inList = false;
  let inTable = false;
  const closeBlocks = () => {
    if (inList) { out += "</ul>"; inList = false; }
    if (inTable) { out += "</tbody></table>"; inTable = false; }
  };

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i].trim();
    if (!line) { closeBlocks(); continue; }
    if (line.startsWith("|") && line.endsWith("|")) {
      if (inList) { out += "</ul>"; inList = false; }
      const cells = line.slice(1, -1).split("|").map((c) => c.trim());
      if (cells.every((c) => /^[-:\s]+$/.test(c))) continue;
      if (!inTable) {
        out += `<table><thead><tr>${cells.map((c) => `<th>${renderInlineMd(c)}</th>`).join("")}</tr></thead><tbody>`;
        inTable = true;
      } else {
        out += `<tr>${cells.map((c) => `<td>${renderInlineMd(c)}</td>`).join("")}</tr>`;
      }
      continue;
    }
    if (inTable) { out += "</tbody></table>"; inTable = false; }
    if (line.startsWith("### ")) { if (inList) { out += "</ul>"; inList = false; } out += `<h3>${renderInlineMd(line.slice(4))}</h3>`; }
    else if (line.startsWith("## ")) { if (inList) { out += "</ul>"; inList = false; } out += `<h2>${renderInlineMd(line.slice(3))}</h2>`; }
    else if (line.startsWith("# ")) { if (inList) { out += "</ul>"; inList = false; } out += `<h1>${renderInlineMd(line.slice(2))}</h1>`; }
    else if (line.startsWith(">")) { if (inList) { out += "</ul>"; inList = false; } out += `<blockquote>${renderInlineMd(line.replace(/^>\s?/, ""))}</blockquote>`; }
    else if (/^[-*•]\s+/.test(line)) { if (!inList) { out += "<ul>"; inList = true; } out += `<li>${renderInlineMd(line.replace(/^[-*•]\s+/, ""))}</li>`; }
    else if (/^---+$/.test(line)) { closeBlocks(); out += `<hr style="border:none;border-top:1px solid var(--border-subtle);margin:10px 0" />`; }
    else { if (inList) { out += "</ul>"; inList = false; } out += `<p>${renderInlineMd(line)}</p>`; }
  }
  closeBlocks();
  return out || `<div class="empty-state" style="padding:18px">暂无内容</div>`;
}

/* ======================== SHELL BOOTSTRAPPER ======================== */
export async function initWorkbenchShell({
  isSubpage = true,
  kindHandlers = {},
  autoLoadTaxonomy = true,
} = {}) {
  mountThemeToggle(isSubpage ? ".subpage-nav-actions" : ".command-actions");
  if (isSubpage) {
    mountSubpageBudgetBadge();
    document.querySelectorAll("[data-oih-back='1']").forEach((el) => {
      el.addEventListener("click", (e) => goBackToDashboard(e));
    });
  }
  mountGlobalJobDock(kindHandlers);
  if (autoLoadTaxonomy) {
    await ensureTaxonomyLoaded(false);
  }
}
