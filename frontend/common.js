(function (global) {
  "use strict";

  const PREFS_KEY = "orange_intel_prefs_v1";
  const PREVIEW_CACHE_PREFIX = "oih_event_preview_";
  const ANALYSIS_CACHE_PREFIX = "oih_analysis_cache_v5_";
  const ANALYSIS_BUNDLE_CACHE_KEY = "oih_analysis_bundle_v5";
  const AUDIT_CACHE_PREFIX = "oih_audit_doc_v1_";
  const DASHBOARD_CACHE_KEY = "oih_dashboard_cache_v1";
  const NAV_STATE_KEY = "oih_dashboard_nav_state_v1";
  const BRIEF_DRAFT_PREFIX = "oih_brief_draft_";
  const DASHBOARD_DIRTY_KEY = "oih_dashboard_dirty_at";
  const SUBPAGE_CACHE_TTL_MS = 10 * 60 * 1000;
  const ANALYSIS_BUNDLE_TTL_MS = 30 * 60 * 1000;

  const BU_LABELS = {
    ALL: "全部板块",
    GROUP: "集团整体",
    FRANCE: "法国",
    EUROPE: "欧洲",
    OMEA: "中东与非洲",
    OB: "企业业务",
  };

  const CHANNEL_LABELS = {
    OFFICIAL: "官方发布",
    PARTNER: "合作伙伴/监管",
    VENDOR: "供应商通稿",
    MAINSTREAM_MEDIA: "主流媒体",
    PRIVATE_LOCAL: "本地私有信源",
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function jsArg(val) {
    return JSON.stringify(String(val ?? "")).replace(/"/g, "&quot;");
  }

  function starsHtml(n) {
    const k = Math.max(1, Math.min(5, Number(n) || 3));
    return `<span class="stars" title="重要度 ${k}/5">${"★".repeat(k)}${"☆".repeat(5 - k)}</span>`;
  }

  function formatTime(iso) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function showToast(msg, type = "info") {
    let stack = document.getElementById("toast-stack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "toast-stack";
      stack.className = "toast-stack";
      document.body.appendChild(stack);
    }
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s";
      setTimeout(() => el.remove(), 260);
    }, 3400);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        detail = j.detail || JSON.stringify(j);
      } catch {
        detail = (await resp.text()) || detail;
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  async function copyText(text, successMsg = "已复制到剪贴板") {
    try {
      await navigator.clipboard.writeText(String(text ?? ""));
      showToast(successMsg, "success");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = String(text ?? "");
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      showToast(successMsg, "success");
    }
  }

  function downloadTextFile(filename, content, mime = "text/markdown;charset=utf-8") {
    const blob = new Blob([String(content ?? "")], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
  }

  function loadPrefs() {
    try {
      const raw = localStorage.getItem(PREFS_KEY);
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch {
      return {};
    }
  }

  function savePrefsPatch(patch) {
    try {
      const cur = loadPrefs();
      localStorage.setItem(PREFS_KEY, JSON.stringify({ ...cur, ...patch }));
    } catch {
      // ignore quota/private errors
    }
  }

  function getReadSet() {
    const p = loadPrefs();
    return new Set(Array.isArray(p.readIds) ? p.readIds : []);
  }

  function getStarredSet() {
    const p = loadPrefs();
    return new Set(Array.isArray(p.starredIds) ? p.starredIds : []);
  }

  function markEventReadLocal(eventId) {
    if (!eventId) return false;
    const set = getReadSet();
    if (set.has(eventId)) return false;
    set.add(eventId);
    savePrefsPatch({ readIds: [...set].slice(-500) });
    return true;
  }

  function toggleReadLocal(eventId) {
    const set = getReadSet();
    let isRead;
    if (set.has(eventId)) {
      set.delete(eventId);
      isRead = false;
    } else {
      set.add(eventId);
      isRead = true;
    }
    savePrefsPatch({ readIds: [...set].slice(-500) });
    return isRead;
  }

  function toggleStarLocal(eventId) {
    const set = getStarredSet();
    let isStarred;
    if (set.has(eventId)) {
      set.delete(eventId);
      isStarred = false;
    } else {
      set.add(eventId);
      isStarred = true;
    }
    savePrefsPatch({ starredIds: [...set].slice(-300) });
    return isStarred;
  }

  function _safeSessionSet(key, value) {
    const serialized = typeof value === "string" ? value : JSON.stringify(value);
    try {
      sessionStorage.setItem(key, serialized);
      return true;
    } catch {
      // Prune older subpage caches if storage quota is tight, then retry once
      try {
        const removable = [];
        for (let i = 0; i < sessionStorage.length; i++) {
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
        removable.forEach(k => sessionStorage.removeItem(k));
        sessionStorage.setItem(key, serialized);
        return true;
      } catch {
        return false;
      }
    }
  }

  function cacheEventPreview(ev) {
    if (!ev || !ev.event_id) return;
    _safeSessionSet(PREVIEW_CACHE_PREFIX + ev.event_id, ev);
  }

  function getCachedEventPreview(eventId) {
    if (!eventId) return null;
    try {
      const raw = sessionStorage.getItem(PREVIEW_CACHE_PREFIX + eventId);
      return raw ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  }

  function saveDashboardCache(dashboard) {
    if (!dashboard || typeof dashboard !== "object") return;
    let dirtyAt = "";
    try { dirtyAt = localStorage.getItem(DASHBOARD_DIRTY_KEY) || ""; } catch {}
    _safeSessionSet(DASHBOARD_CACHE_KEY, {
      savedAt: Date.now(),
      dirtyAt,
      data: dashboard,
    });
  }

  function loadDashboardCache() {
    try {
      const raw = sessionStorage.getItem(DASHBOARD_CACHE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || !parsed.data || typeof parsed.data !== "object") return null;
      return parsed;
    } catch {
      return null;
    }
  }

  function saveNavState(state) {
    if (!state || typeof state !== "object") return;
    _safeSessionSet(NAV_STATE_KEY, { savedAt: Date.now(), ...state });
  }

  function loadNavState() {
    try {
      const raw = sessionStorage.getItem(NAV_STATE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch {
      return null;
    }
  }

  function cacheAnalysisResult(eventId, payload) {
    if (!eventId || !payload) return;
    _safeSessionSet(ANALYSIS_CACHE_PREFIX + eventId, {
      savedAt: Date.now(),
      data: payload,
    });
  }

  function getCachedAnalysisResult(eventId) {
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

  function saveAnalysisBundleCache(bundle) {
    if (!bundle || typeof bundle !== "object" || !bundle.items || typeof bundle.items !== "object") return false;
    return _safeSessionSet(ANALYSIS_BUNDLE_CACHE_KEY, {
      savedAt: Date.now(),
      generated_at: bundle.generated_at || "",
      graph_min_sources: bundle.graph_min_sources || 4,
      dashboardLastRunAt: bundle.dashboardLastRunAt || "",
      items: bundle.items,
    });
  }

  function loadAnalysisBundleCache() {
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

  function getCachedBundleAnalysis(eventId, expectedUpdatedAt = "") {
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

  function patchCachedBundleAnalysis(eventId, item) {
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

  function cacheAuditDoc(eventId, doc) {
    if (!eventId || !doc) return;
    _safeSessionSet(AUDIT_CACHE_PREFIX + eventId, {
      savedAt: Date.now(),
      data: doc,
    });
  }

  function getCachedAuditDoc(eventId) {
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

  function saveBriefDraft(eventIds, briefTitle = "") {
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

  function loadBriefDraft(key) {
    if (!key) return null;
    try {
      const raw = localStorage.getItem(BRIEF_DRAFT_PREFIX + key);
      return raw ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  }

  function markDashboardDirty() {
    try {
      localStorage.setItem(DASHBOARD_DIRTY_KEY, String(Date.now()));
    } catch {
      // ignore
    }
  }

  function _openUrl(url, newTab = false) {
    if (newTab) {
      const win = window.open(url, "_blank", "noopener");
      if (win) return;
    }
    window.location.href = url;
  }

  function goBackToDashboard(evt) {
    if (evt && (evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey || evt.button === 1)) {
      return true;
    }
    if (evt && typeof evt.preventDefault === "function") {
      evt.preventDefault();
    }
    try {
      if (document.referrer && window.history.length > 1) {
        const refUrl = new URL(document.referrer);
        if (refUrl.origin === window.location.origin && (refUrl.pathname === "/" || refUrl.pathname === "/index.html")) {
          window.history.back();
          return false;
        }
      }
    } catch {
      // fallback to direct same-tab navigation
    }
    window.location.href = "/";
    return false;
  }

  function buildAnalysisUrl(eventId) {
    return `/analysis?event_id=${encodeURIComponent(eventId || "")}`;
  }

  function buildAuditUrl(eventId) {
    return `/audit?event_id=${encodeURIComponent(eventId || "")}`;
  }

  function buildDrilldownUrl(eventId, sourceId = "", drilldownId = "") {
    const params = new URLSearchParams();
    if (eventId) params.set("event_id", eventId);
    if (sourceId) params.set("source_id", sourceId);
    if (drilldownId) params.set("drilldown_id", drilldownId);
    const qs = params.toString();
    return qs ? `/drilldown?${qs}` : "/drilldown";
  }

  function buildBriefUrl(eventIds, briefTitle = "") {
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

  function openAnalysisPage(eventId, evPreview = null, newTab = false) {
    if (evPreview) cacheEventPreview(evPreview);
    markEventReadLocal(eventId);
    _openUrl(buildAnalysisUrl(eventId), newTab);
  }

  function openAuditPage(eventId, evPreview = null, newTab = false) {
    if (evPreview) cacheEventPreview(evPreview);
    markEventReadLocal(eventId);
    _openUrl(buildAuditUrl(eventId), newTab);
  }

  function openDrilldownPage(eventId, sourceId = "", drilldownId = "", evPreview = null, newTab = false) {
    if (evPreview) cacheEventPreview(evPreview);
    if (eventId) markEventReadLocal(eventId);
    _openUrl(buildDrilldownUrl(eventId, sourceId, drilldownId), newTab);
  }

  function openBriefPage(eventIds, briefTitle = "", newTab = false) {
    if (!eventIds || !eventIds.length) {
      showToast("请先勾选至少一条情报", "error");
      return;
    }
    _openUrl(buildBriefUrl(eventIds, briefTitle), newTab);
  }

  function openPrivatePage(newTab = false) {
    _openUrl("/private", newTab);
  }

  function renderInlineMd(raw) {
    let s = esc(raw);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, `<a href="$2" target="_blank" rel="noopener noreferrer">$1 ↗</a>`);
    s = s.replace(/`([^`]+)`/g, `<code>$1</code>`);
    s = s.replace(/\*\*([^*]+)\*\*/g, `<strong>$1</strong>`);
    return s;
  }

  function renderMarkdownRich(mdText) {
    const text = String(mdText || "").replace(/\r\n/g, "\n");
    let bodyText = text;
    let yamlHtml = "";

    if (text.startsWith("---\n")) {
      const endIdx = text.indexOf("\n---\n", 4);
      if (endIdx > 4) {
        const yamlBlock = text.slice(4, endIdx);
        bodyText = text.slice(endIdx + 5).trim();
        const pairs = [];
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
        yamlBlock.split("\n").forEach(ln => {
          const m = ln.match(/^([a-zA-Z0-9_]+):\s*(.+)$/);
          if (m && keepKeys.has(m[1])) {
            pairs.push([m[1], m[2].replace(/^['"]|['"]$/g, "")]);
          }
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

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) {
        closeBlocks();
        continue;
      }
      if (line.startsWith("|") && line.endsWith("|")) {
        if (inList) { out += "</ul>"; inList = false; }
        const cells = line.slice(1, -1).split("|").map(c => c.trim());
        if (cells.every(c => /^[-:\s]+$/.test(c))) continue;
        if (!inTable) {
          out += `<table><thead><tr>${cells.map(c => `<th>${renderInlineMd(c)}</th>`).join("")}</tr></thead><tbody>`;
          inTable = true;
        } else {
          out += `<tr>${cells.map(c => `<td>${renderInlineMd(c)}</td>`).join("")}</tr>`;
        }
        continue;
      }
      if (inTable) { out += "</tbody></table>"; inTable = false; }

      if (line.startsWith("### ")) {
        if (inList) { out += "</ul>"; inList = false; }
        out += `<h3>${renderInlineMd(line.slice(4))}</h3>`;
      } else if (line.startsWith("## ")) {
        if (inList) { out += "</ul>"; inList = false; }
        out += `<h2>${renderInlineMd(line.slice(3))}</h2>`;
      } else if (line.startsWith("# ")) {
        if (inList) { out += "</ul>"; inList = false; }
        out += `<h1>${renderInlineMd(line.slice(2))}</h1>`;
      } else if (line.startsWith(">")) {
        if (inList) { out += "</ul>"; inList = false; }
        out += `<blockquote>${renderInlineMd(line.replace(/^>\s?/, ""))}</blockquote>`;
      } else if (/^[-*•]\s+/.test(line)) {
        if (!inList) { out += "<ul>"; inList = true; }
        out += `<li>${renderInlineMd(line.replace(/^[-*•]\s+/, ""))}</li>`;
      } else if (/^---+$/.test(line)) {
        closeBlocks();
        out += `<hr style="border:none;border-top:1px solid var(--border);margin:10px 0" />`;
      } else {
        if (inList) { out += "</ul>"; inList = false; }
        out += `<p>${renderInlineMd(line)}</p>`;
      }
    }
    closeBlocks();
    return out || `<div class="empty-state" style="padding:18px">暂无内容</div>`;
  }

  global.OIH = {
    PREFS_KEY,
    DASHBOARD_DIRTY_KEY,
    DASHBOARD_CACHE_KEY,
    ANALYSIS_BUNDLE_CACHE_KEY,
    NAV_STATE_KEY,
    BU_LABELS,
    CHANNEL_LABELS,
    esc,
    jsArg,
    starsHtml,
    formatTime,
    showToast,
    apiFetch,
    copyText,
    downloadTextFile,
    loadPrefs,
    savePrefsPatch,
    getReadSet,
    getStarredSet,
    markEventReadLocal,
    toggleReadLocal,
    toggleStarLocal,
    cacheEventPreview,
    getCachedEventPreview,
    saveDashboardCache,
    loadDashboardCache,
    saveNavState,
    loadNavState,
    cacheAnalysisResult,
    getCachedAnalysisResult,
    saveAnalysisBundleCache,
    loadAnalysisBundleCache,
    getCachedBundleAnalysis,
    patchCachedBundleAnalysis,
    cacheAuditDoc,
    getCachedAuditDoc,
    saveBriefDraft,
    loadBriefDraft,
    markDashboardDirty,
    goBackToDashboard,
    buildAnalysisUrl,
    buildAuditUrl,
    buildDrilldownUrl,
    buildBriefUrl,
    openAnalysisPage,
    openAuditPage,
    openDrilldownPage,
    openBriefPage,
    openPrivatePage,
    renderInlineMd,
    renderMarkdownRich,
  };
})(window);
