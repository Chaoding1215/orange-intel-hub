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

  function _mergeHeaders(baseHeaders, extraHeaders) {
    const out = {};
    if (baseHeaders instanceof Headers) {
      baseHeaders.forEach((v, k) => { out[k] = v; });
    } else if (Array.isArray(baseHeaders)) {
      baseHeaders.forEach(([k, v]) => { out[k] = v; });
    } else if (baseHeaders && typeof baseHeaders === "object") {
      Object.assign(out, baseHeaders);
    }
    Object.assign(out, extraHeaders || {});
    return out;
  }

  async function apiFetch(url, options = {}) {
    const { silentCost = false, skipBudgetConfirm = false, ...fetchOpts } = options || {};
    const resp = await fetch(url, fetchOpts);
    const text = await resp.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }

    if (
      resp.status === 409 &&
      !skipBudgetConfirm &&
      data &&
      data.detail &&
      typeof data.detail === "object" &&
      data.detail.code === "BUDGET_CONFIRMATION_REQUIRED"
    ) {
      const approved = await openBudgetConfirmModal(data.detail.estimate || {}, data.detail.message || "");
      if (!approved) {
        const cancelErr = new Error("已取消执行（未确认超额预算）");
        cancelErr.budgetCancelled = true;
        throw cancelErr;
      }
      const token = (data.detail.estimate && data.detail.estimate.confirm_token) || "";
      const retryHeaders = _mergeHeaders(fetchOpts.headers, {
        "X-Budget-Confirmed": "true",
        ...(token ? { "X-Budget-Confirm-Token": token } : {}),
      });
      return apiFetch(url, {
        ...fetchOpts,
        headers: retryHeaders,
        silentCost,
        skipBudgetConfirm: true,
      });
    }

    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      if (typeof data.detail === "string" && data.detail) {
        detail = data.detail;
      } else if (data.detail && typeof data.detail === "object" && data.detail.message) {
        detail = data.detail.message;
      } else if (data && data.raw) {
        detail = data.raw;
      }
      throw new Error(detail);
    }

    if (!silentCost && data && data.llm_cost && (Number(data.llm_cost.total_calls || 0) > 0 || Number(data.llm_cost.actual_eur || 0) > 0)) {
      notifyTaskCost(data.llm_cost);
    }
    return data;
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

  // =========================================================================
  // LLM Budget Management UI Subsystem (Shared across Dashboard & All Subpages)
  // =========================================================================

  let _lastBudgetSummary = null;
  let _lastTaskCost = null;

  function formatEur(val, digits = 4) {
    const n = Number(val || 0);
    if (!Number.isFinite(n)) return "€0.00";
    if (Math.abs(n) >= 1) return `€${n.toFixed(2)}`;
    if (Math.abs(n) >= 0.01) return `€${n.toFixed(3)}`;
    return `€${n.toFixed(digits)}`;
  }

  function formatTokens(n) {
    const v = Number(n || 0);
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
    if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
    return String(Math.round(v));
  }

  function ensureBudgetStyles() {
    if (document.getElementById("oih-budget-styles")) return;
    const style = document.createElement("style");
    style.id = "oih-budget-styles";
    style.textContent = `
      .oih-bgt-backdrop {
        position: fixed; inset: 0; z-index: 1200;
        background: rgba(11, 15, 23, 0.62); backdrop-filter: blur(4px);
        display: flex; align-items: center; justify-content: center; padding: 16px;
        animation: oihBgtFade .15s ease;
      }
      @keyframes oihBgtFade { from { opacity: 0; } to { opacity: 1; } }
      .oih-bgt-dialog {
        background: #FFFFFF; color: #0F172A; border-radius: 14px;
        width: min(860px, 96vw); max-height: 90vh; display: flex; flex-direction: column;
        box-shadow: 0 24px 60px rgba(15, 23, 42, 0.32); overflow: hidden;
        font-family: "Plus Jakarta Sans", "Noto Sans SC", "PingFang SC", sans-serif;
      }
      .oih-bgt-dialog.narrow { width: min(620px, 95vw); }
      .oih-bgt-head {
        background: linear-gradient(135deg, #0D1117 0%, #161E2E 100%);
        color: #F8FAFC; padding: 14px 18px; display: flex; align-items: center;
        justify-content: space-between; gap: 12px; border-bottom: 1px solid rgba(255,255,255,0.1);
      }
      .oih-bgt-head h3 { font-size: 15px; font-weight: 800; margin: 0; color: #FFFFFF; }
      .oih-bgt-head-sub { font-size: 11.5px; color: #94A3B8; margin-top: 2px; }
      .oih-bgt-close {
        background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.14);
        color: #E2E8F0; width: 28px; height: 28px; border-radius: 7px; font-size: 17px;
        cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
      }
      .oih-bgt-close:hover { background: rgba(255,255,255,0.18); color: #FFF; }
      .oih-bgt-body { padding: 16px 18px; overflow-y: auto; flex: 1; font-size: 13px; line-height: 1.5; }
      .oih-bgt-foot {
        padding: 12px 18px; border-top: 1px solid #E2E8F0; background: #F8FAFC;
        display: flex; align-items: center; justify-content: flex-end; gap: 10px; flex-wrap: wrap;
      }
      .oih-bgt-btn {
        padding: 7px 14px; border-radius: 8px; font-size: 12.5px; font-weight: 700;
        cursor: pointer; border: 1px solid #CBD5E1; background: #FFFFFF; color: #0F172A;
        transition: all .14s;
      }
      .oih-bgt-btn:hover { background: #F1F5F9; }
      .oih-bgt-btn.primary { background: #FF7900; border-color: #FF7900; color: #FFFFFF; }
      .oih-bgt-btn.primary:hover { background: #E06800; }
      .oih-bgt-btn.danger { background: #DC2626; border-color: #DC2626; color: #FFFFFF; }
      .oih-bgt-btn.danger:hover { background: #B91C1C; }
      .oih-bgt-alert {
        padding: 11px 13px; border-radius: 9px; margin-bottom: 12px;
        background: #FFFBEB; border: 1px solid #FDE68A; border-left: 4px solid #D97706;
        color: #92400E; font-size: 12.5px;
      }
      .oih-bgt-alert.danger { background: #FEF2F2; border-color: #FECACA; border-left-color: #DC2626; color: #991B1B; }
      .oih-bgt-alert.ok { background: #ECFDF5; border-color: #A7F3D0; border-left-color: #059669; color: #065F46; }
      .oih-bgt-kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 14px; }
      @media (max-width: 720px) { .oih-bgt-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
      .oih-bgt-kpi {
        background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 10px; padding: 10px 12px;
      }
      .oih-bgt-kpi-lbl { font-size: 11px; color: #64748B; font-weight: 700; }
      .oih-bgt-kpi-val { font-size: 18px; font-weight: 800; color: #0F172A; font-family: "JetBrains Mono", monospace; margin-top: 2px; }
      .oih-bgt-kpi-sub { font-size: 11px; color: #475569; margin-top: 2px; }
      .oih-bgt-bar { height: 7px; background: #E2E8F0; border-radius: 99px; overflow: hidden; margin-top: 6px; }
      .oih-bgt-bar-fill { height: 100%; background: #059669; transition: width .25s; }
      .oih-bgt-bar-fill.warn { background: #D97706; }
      .oih-bgt-bar-fill.danger { background: #DC2626; }
      .oih-bgt-tabs { display: flex; gap: 6px; border-bottom: 1px solid #E2E8F0; margin-bottom: 14px; }
      .oih-bgt-tab {
        padding: 8px 14px; font-size: 12.5px; font-weight: 700; color: #64748B;
        border: none; background: transparent; cursor: pointer; border-bottom: 2px solid transparent;
      }
      .oih-bgt-tab.active { color: #FF7900; border-bottom-color: #FF7900; }
      .oih-bgt-table { width: 100%; border-collapse: collapse; font-size: 12px; margin-bottom: 12px; }
      .oih-bgt-table th {
        text-align: left; padding: 7px 8px; background: #F8FAFC; color: #475569;
        border-bottom: 1px solid #E2E8F0; font-weight: 700; white-space: nowrap;
      }
      .oih-bgt-table td { padding: 7px 8px; border-bottom: 1px solid #F1F5F9; vertical-align: middle; }
      .oih-bgt-table tr.clickable:hover { background: #FFF7ED; cursor: pointer; }
      .oih-bgt-mono { font-family: "JetBrains Mono", ui-monospace, monospace; font-variant-numeric: tabular-nums; }
      .oih-bgt-pill {
        display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 99px;
        font-size: 10.5px; font-weight: 700; background: #F1F5F9; color: #334155;
      }
      .oih-bgt-pill.scheduled { background: #EFF6FF; color: #1D4ED8; }
      .oih-bgt-pill.interactive { background: #FFF4EA; color: #C2410C; }
      .oih-bgt-pill.degraded { background: #FFFBEB; color: #B45309; }
      .oih-bgt-pill.capped { background: #FEF2F2; color: #B91C1C; }
      .oih-bgt-chart {
        display: flex; align-items: flex-end; gap: 6px; height: 96px; padding: 8px 6px 4px;
        background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 10px; margin-bottom: 14px;
      }
      .oih-bgt-col { flex: 1; display: flex; flex-direction: column; align-items: center; height: 100%; justify-content: flex-end; min-width: 0; }
      .oih-bgt-col-stack { width: 100%; max-width: 26px; display: flex; flex-direction: column-reverse; border-radius: 4px 4px 0 0; overflow: hidden; min-height: 2px; background: #E2E8F0; }
      .oih-bgt-seg-sched { background: #2563EB; width: 100%; }
      .oih-bgt-seg-inter { background: #FF7900; width: 100%; }
      .oih-bgt-col-lbl { font-size: 9.5px; color: #64748B; margin-top: 4px; font-family: "JetBrains Mono", monospace; }
      .oih-bgt-form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 14px; margin-bottom: 14px; }
      @media (max-width: 640px) { .oih-bgt-form-grid { grid-template-columns: 1fr; } }
      .oih-bgt-field label { display: block; font-size: 11.5px; font-weight: 700; color: #334155; margin-bottom: 4px; }
      .oih-bgt-field input, .oih-bgt-field select {
        width: 100%; padding: 6px 9px; border: 1px solid #CBD5E1; border-radius: 7px;
        font-size: 12.5px; color: #0F172A; background: #FFFFFF;
      }
      .oih-cost-toast {
        position: fixed; right: 18px; bottom: 18px; z-index: 1150;
        background: #0F172A; color: #F8FAFC; border: 1px solid rgba(255, 121, 0, 0.45);
        border-radius: 10px; padding: 10px 14px; box-shadow: 0 12px 30px rgba(15,23,42,0.28);
        display: flex; align-items: center; gap: 10px; font-size: 12.5px; max-width: 440px;
        animation: oihBgtFade .18s ease;
      }
      .oih-cost-toast button {
        background: #FF7900; color: #FFF; border: none; border-radius: 6px; padding: 4px 9px;
        font-size: 11.5px; font-weight: 700; cursor: pointer; white-space: nowrap;
      }
      .oih-cost-toast button:hover { background: #E06800; }
      .oih-cost-toast .oih-ct-x { background: transparent; color: #94A3B8; padding: 2px 5px; font-size: 14px; }
      .oih-cost-toast .oih-ct-x:hover { background: transparent; color: #FFF; }
      .oih-budget-badge-btn {
        display: inline-flex; align-items: center; gap: 5px; padding: 5px 10px; border-radius: 7px;
        font-size: 12px; font-weight: 700; cursor: pointer;
        background: rgba(255,255,255,0.08); color: #F8FAFC; border: 1px solid rgba(255,255,255,0.16);
        font-family: "JetBrains Mono", "Plus Jakarta Sans", sans-serif; white-space: nowrap;
      }
      .oih-budget-badge-btn:hover { background: rgba(255,121,0,0.22); border-color: rgba(255,121,0,0.55); }
      .oih-budget-badge-btn.warn { border-color: #F59E0B; color: #FDE68A; }
      .oih-budget-badge-btn.danger { border-color: #EF4444; color: #FECACA; background: rgba(220,38,38,0.22); }
    `;
    document.head.appendChild(style);
  }

  function openBudgetConfirmModal(estimate, message) {
    ensureBudgetStyles();
    return new Promise((resolve) => {
      const existing = document.getElementById("oih-bgt-confirm-backdrop");
      if (existing) existing.remove();

      const est = estimate || {};
      const highEur = Number(est.estimated_high_eur ?? est.estimated_eur ?? 0);
      const midEur = Number(est.estimated_eur ?? 0);
      const lowEur = Number(est.estimated_low_eur ?? 0);
      const threshold = Number(est.confirm_threshold_eur ?? 1.0);
      const steps = Array.isArray(est.breakdown) ? est.breakdown : [];
      const ctx = est.budget_context || {};
      const monthAfterPct = ctx.monthly_cap_eur ? Math.min(100, Math.round((Number(ctx.monthly_ratio_after || 0)) * 100)) : 0;

      const backdrop = document.createElement("div");
      backdrop.id = "oih-bgt-confirm-backdrop";
      backdrop.className = "oih-bgt-backdrop";
      backdrop.innerHTML = `
        <div class="oih-bgt-dialog narrow" role="dialog" aria-modal="true">
          <div class="oih-bgt-head">
            <div>
              <h3>💰 LLM 调用成本超额确认（> €${threshold.toFixed(2)}）</h3>
              <div class="oih-bgt-head-sub">任务类型：${esc(est.task_type_label || est.task_type || "LLM 任务")} · 口径：保守上界预估</div>
            </div>
            <button type="button" class="oih-bgt-close" data-bgt-cancel="1">×</button>
          </div>
          <div class="oih-bgt-body">
            <div class="oih-bgt-alert">
              <strong>⚠️ ${esc(message || `预计本次任务保守上界成本约 €${highEur.toFixed(2)}，已超过 €${threshold.toFixed(2)} 确认阈值。`)}</strong>
            </div>
            <div class="oih-bgt-kpi-grid" style="grid-template-columns:repeat(3,minmax(0,1fr))">
              <div class="oih-bgt-kpi">
                <div class="oih-bgt-kpi-lbl">保守上界预估（判定值）</div>
                <div class="oih-bgt-kpi-val" style="color:#B45309">${formatEur(highEur)}</div>
                <div class="oih-bgt-kpi-sub">阈值 €${threshold.toFixed(2)}</div>
              </div>
              <div class="oih-bgt-kpi">
                <div class="oih-bgt-kpi-lbl">预计基准 / 区间</div>
                <div class="oih-bgt-kpi-val">${formatEur(midEur)}</div>
                <div class="oih-bgt-kpi-sub">${formatEur(lowEur)} ~ ${formatEur(highEur)}</div>
              </div>
              <div class="oih-bgt-kpi">
                <div class="oih-bgt-kpi-lbl">预计调用次数</div>
                <div class="oih-bgt-kpi-val">${Number(est.total_estimated_calls || 0)}</div>
                <div class="oih-bgt-kpi-sub">汇率 1 USD = ${Number(est.usd_to_eur_rate || 0.92).toFixed(2)} EUR</div>
              </div>
            </div>
            ${steps.length ? `
              <table class="oih-bgt-table">
                <thead>
                  <tr><th>步骤</th><th>模型</th><th>次数</th><th>预计 Token (入/出)</th><th style="text-align:right">预计 €</th></tr>
                </thead>
                <tbody>
                  ${steps.map((s) => `
                    <tr>
                      <td>${esc(s.step || s.purpose || "--")}</td>
                      <td class="oih-bgt-mono">${esc(s.model || "--")}</td>
                      <td class="oih-bgt-mono">${Number(s.calls || 0)}</td>
                      <td class="oih-bgt-mono">${formatTokens(s.input_tokens)} / ${formatTokens((s.output_tokens || 0) + (s.thoughts_tokens || 0))}</td>
                      <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(s.cost_eur)}</td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            ` : ""}
            ${ctx.monthly_cap_eur ? `
              <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:9px 11px;font-size:12px">
                <div style="display:flex;justify-content:space-between">
                  <span>本月当前已耗：<strong>${formatEur(ctx.month_eur)}</strong>（执行后预计占月预算 <strong>${monthAfterPct}%</strong>）</span>
                  <span class="oih-bgt-mono">月上限 €${Number(ctx.monthly_cap_eur).toFixed(2)}</span>
                </div>
                <div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${monthAfterPct >= 100 ? "danger" : (monthAfterPct >= 80 ? "warn" : "")}" style="width:${monthAfterPct}%"></div></div>
              </div>
            ` : ""}
          </div>
          <div class="oih-bgt-foot">
            <button type="button" class="oih-bgt-btn" data-bgt-cancel="1">取消任务</button>
            <button type="button" class="oih-bgt-btn primary" data-bgt-approve="1">✅ 确认支出（保守上界 ${formatEur(highEur)}）并执行</button>
          </div>
        </div>
      `;

      const cleanup = (val) => {
        backdrop.remove();
        resolve(val);
      };
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop || e.target.closest("[data-bgt-cancel]")) cleanup(false);
        else if (e.target.closest("[data-bgt-approve]")) cleanup(true);
      });
      document.body.appendChild(backdrop);
    });
  }

  function openCostDetailModal(costObj) {
    if (!costObj) return;
    ensureBudgetStyles();
    const existing = document.getElementById("oih-bgt-detail-backdrop");
    if (existing) existing.remove();

    const tokens = costObj.tokens || {};
    const byModel = Array.isArray(costObj.by_model) ? costObj.by_model : [];
    const byPurpose = Array.isArray(costObj.by_purpose) ? costObj.by_purpose : [];
    const calls = Array.isArray(costObj.calls) ? costObj.calls : [];
    const variance = Number(costObj.variance_eur || 0);
    const varSign = variance > 0 ? "+" : "";
    const actions = Array.isArray(costObj.budget_actions) ? costObj.budget_actions : [];

    const backdrop = document.createElement("div");
    backdrop.id = "oih-bgt-detail-backdrop";
    backdrop.className = "oih-bgt-backdrop";
    backdrop.innerHTML = `
      <div class="oih-bgt-dialog" role="dialog" aria-modal="true">
        <div class="oih-bgt-head">
          <div>
            <h3>🧾 LLM 实际调用成本明细</h3>
            <div class="oih-bgt-head-sub">${esc(costObj.label || costObj.task_type_label || costObj.task_type || "--")} · ${esc(formatTime(costObj.finished_at || costObj.started_at))} · 耗时 ${Number(costObj.elapsed_seconds || 0).toFixed(1)}s</div>
          </div>
          <button type="button" class="oih-bgt-close" data-bgt-close="1">×</button>
        </div>
        <div class="oih-bgt-body">
          ${(costObj.degraded_mode || costObj.hard_capped) ? `
            <div class="oih-bgt-alert ${costObj.hard_capped ? "danger" : ""}">
              <strong>${costObj.hard_capped ? "🛑 已触发批处理硬熔断上限" : "⚡ 已启用经济降级模式"}</strong>
              ${actions.length ? `（触发动作：${esc(actions.join(", "))}）` : ""}
            </div>
          ` : ""}
          <div class="oih-bgt-kpi-grid">
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">实际产生费用</div>
              <div class="oih-bgt-kpi-val" style="color:#0F172A">${formatEur(costObj.actual_eur)}</div>
              <div class="oih-bgt-kpi-sub">≈ $${Number(costObj.actual_usd || 0).toFixed(4)} USD</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">事前预估 vs 偏差</div>
              <div class="oih-bgt-kpi-val">${formatEur(costObj.estimated_eur)}</div>
              <div class="oih-bgt-kpi-sub">偏差 ${varSign}${formatEur(variance)}</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">LLM 调用总次数</div>
              <div class="oih-bgt-kpi-val">${Number(costObj.total_calls || 0)}</div>
              <div class="oih-bgt-kpi-sub">${costObj.has_fallback_estimate ? "含少量字符回退估算" : "SDK usage_metadata 实测"}</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">总 Token 消耗</div>
              <div class="oih-bgt-kpi-val">${formatTokens(tokens.total || 0)}</div>
              <div class="oih-bgt-kpi-sub">入 ${formatTokens(tokens.input)} / 出 ${formatTokens(tokens.output)}${tokens.thoughts ? ` / 思 ${formatTokens(tokens.thoughts)}` : ""}${tokens.embedding ? ` / 向量 ${formatTokens(tokens.embedding)}` : ""}</div>
            </div>
          </div>

          <h4 style="font-size:12.5px;font-weight:800;margin:8px 0 6px;color:#334155">按模型成本分布</h4>
          <table class="oih-bgt-table">
            <thead>
              <tr><th>实际计费模型</th><th>调用次数</th><th>输入 Token</th><th>缓存命中</th><th>输出 / 思考 Token</th><th style="text-align:right">费用 €</th></tr>
            </thead>
            <tbody>
              ${byModel.length ? byModel.map((m) => `
                <tr>
                  <td class="oih-bgt-mono" style="font-weight:700">${esc(m.model)}</td>
                  <td class="oih-bgt-mono">${Number(m.calls || 0)}</td>
                  <td class="oih-bgt-mono">${formatTokens(m.input_tokens)}</td>
                  <td class="oih-bgt-mono">${formatTokens(m.cached_input_tokens)}</td>
                  <td class="oih-bgt-mono">${formatTokens(m.output_tokens)}${m.thoughts_tokens ? ` (+${formatTokens(m.thoughts_tokens)} 思)` : ""}</td>
                  <td class="oih-bgt-mono" style="text-align:right;font-weight:800">${formatEur(m.cost_eur)}</td>
                </tr>
              `).join("") : `<tr><td colspan="6" style="text-align:center;color:#64748B">本次任务未产生付费模型调用（€0.00）</td></tr>`}
            </tbody>
          </table>

          ${byPurpose.length ? `
            <h4 style="font-size:12.5px;font-weight:800;margin:10px 0 6px;color:#334155">按业务环节成本分布</h4>
            <table class="oih-bgt-table">
              <thead>
                <tr><th>业务环节</th><th>调用次数</th><th>输入 Token</th><th>输出 + 思考</th><th style="text-align:right">费用 €</th></tr>
              </thead>
              <tbody>
                ${byPurpose.map((p) => `
                  <tr>
                    <td>${esc(p.label || p.purpose)}</td>
                    <td class="oih-bgt-mono">${Number(p.calls || 0)}</td>
                    <td class="oih-bgt-mono">${formatTokens(p.input_tokens)}</td>
                    <td class="oih-bgt-mono">${formatTokens((p.output_tokens || 0) + (p.thoughts_tokens || 0))}</td>
                    <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(p.cost_eur)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          ` : ""}

          ${calls.length ? `
            <details style="margin-top:8px">
              <summary style="cursor:pointer;font-size:12px;font-weight:700;color:#475569">🔎 展开逐次调用明细（共 ${calls.length} 条${costObj.calls_truncated ? "，仅展示最新" : ""}）</summary>
              <table class="oih-bgt-table" style="margin-top:6px">
                <thead>
                  <tr><th>环节</th><th>模型</th><th>入 / 出(思)</th><th>耗时</th><th style="text-align:right">费用 €</th></tr>
                </thead>
                <tbody>
                  ${calls.map((c) => `
                    <tr>
                      <td>${esc(c.purpose_label || c.purpose)}${c.degraded_from ? ` <span class="oih-bgt-pill degraded">降级自 ${esc(c.degraded_from)}</span>` : ""}</td>
                      <td class="oih-bgt-mono">${esc(c.model)}</td>
                      <td class="oih-bgt-mono">${formatTokens(c.input_tokens)} / ${formatTokens(c.output_tokens)}${c.thoughts_tokens ? `(+${formatTokens(c.thoughts_tokens)})` : ""}</td>
                      <td class="oih-bgt-mono">${Number(c.latency_ms || 0)}ms</td>
                      <td class="oih-bgt-mono" style="text-align:right">${formatEur(c.cost_eur)}</td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            </details>
          ` : ""}
        </div>
        <div class="oih-bgt-foot">
          <button type="button" class="oih-bgt-btn" data-bgt-open-center="1">📊 打开预算中心</button>
          <button type="button" class="oih-bgt-btn primary" data-bgt-close="1">关闭</button>
        </div>
      </div>
    `;

    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop || e.target.closest("[data-bgt-close]")) {
        backdrop.remove();
      } else if (e.target.closest("[data-bgt-open-center]")) {
        backdrop.remove();
        openBudgetCenterModal();
      }
    });
    document.body.appendChild(backdrop);
  }

  function notifyTaskCost(costObj) {
    if (!costObj) return;
    _lastTaskCost = costObj;
    ensureBudgetStyles();
    const prev = document.getElementById("oih-cost-toast");
    if (prev) prev.remove();

    const el = document.createElement("div");
    el.id = "oih-cost-toast";
    el.className = "oih-cost-toast";
    el.innerHTML = `
      <span>💰 <strong>${esc(costObj.task_type_label || costObj.label || "LLM 任务")}</strong> 实际消耗 <strong class="oih-bgt-mono" style="color:#FDBA74">${formatEur(costObj.actual_eur)}</strong>（${Number(costObj.total_calls || 0)} 次调用）</span>
      <button type="button" data-ct-detail="1">查看明细</button>
      <button type="button" class="oih-ct-x" data-ct-close="1" title="关闭">×</button>
    `;
    el.addEventListener("click", (e) => {
      if (e.target.closest("[data-ct-detail]")) {
        el.remove();
        openCostDetailModal(costObj);
      } else if (e.target.closest("[data-ct-close]")) {
        el.remove();
      }
    });
    document.body.appendChild(el);
    setTimeout(() => { if (el.parentNode) el.remove(); }, 8500);
    refreshBudgetBadge();
  }

  function updateBudgetBadge(summary) {
    if (!summary || typeof summary !== "object") return;
    _lastBudgetSummary = summary;
    const monthEur = Number(summary.month_eur || 0);
    const monthCap = Number(summary.monthly_cap_eur || 30);
    const ratio = Number(summary.monthly_ratio || (monthCap > 0 ? monthEur / monthCap : 0));
    const els = document.querySelectorAll("[data-oih-budget-badge='1'], #btn-open-budget");
    els.forEach((btn) => {
      btn.textContent = `💰 €${monthEur.toFixed(2)} / €${monthCap.toFixed(0)}`;
      btn.title = `本月 LLM 消耗 €${monthEur.toFixed(4)} / 月上限 €${monthCap.toFixed(2)}（今日 €${Number(summary.today_eur || 0).toFixed(4)}）· 点击打开预算中心`;
      btn.classList.remove("warn", "danger");
      if (ratio >= 1.0) btn.classList.add("danger");
      else if (ratio >= 0.8) btn.classList.add("warn");
    });
  }

  async function refreshBudgetBadge() {
    try {
      const sum = await apiFetch("/api/budget/summary?recent_limit=5", { silentCost: true, skipBudgetConfirm: true });
      updateBudgetBadge(sum);
      return sum;
    } catch {
      return null;
    }
  }

  async function openBudgetCenterModal(initialTab = "overview") {
    ensureBudgetStyles();
    const existing = document.getElementById("oih-bgt-center-backdrop");
    if (existing) existing.remove();

    const backdrop = document.createElement("div");
    backdrop.id = "oih-bgt-center-backdrop";
    backdrop.className = "oih-bgt-backdrop";
    backdrop.innerHTML = `
      <div class="oih-bgt-dialog" role="dialog" aria-modal="true">
        <div class="oih-bgt-head">
          <div>
            <h3>💰 LLM 预算管理中心</h3>
            <div class="oih-bgt-head-sub">事前保守上界预测拦截 · 事后 Token 实测核算 · 每日批处理策略 A（自动经济降级）</div>
          </div>
          <button type="button" class="oih-bgt-close" data-bgt-close="1">×</button>
        </div>
        <div class="oih-bgt-body" id="oih-bgt-center-body">
          <div style="padding:30px;text-align:center;color:#64748B">⏳ 正在加载预算统计与策略配置...</div>
        </div>
        <div class="oih-bgt-foot">
          <button type="button" class="oih-bgt-btn" id="oih-bgt-refresh-btn">🔄 刷新数据</button>
          <button type="button" class="oih-bgt-btn primary" data-bgt-close="1">关闭</button>
        </div>
      </div>
    `;

    let activeTab = initialTab;
    let curSummary = null;
    let curPolicy = null;

    async function loadAndRender() {
      const body = backdrop.querySelector("#oih-bgt-center-body");
      try {
        const [sum, pol] = await Promise.all([
          apiFetch("/api/budget/summary?recent_limit=40", { silentCost: true, skipBudgetConfirm: true }),
          apiFetch("/api/budget/policy", { silentCost: true, skipBudgetConfirm: true }),
        ]);
        curSummary = sum;
        curPolicy = pol;
        updateBudgetBadge(sum);
        renderBody();
      } catch (err) {
        if (body) body.innerHTML = `<div class="oih-bgt-alert danger">加载预算数据失败：${esc(err.message)}</div>`;
      }
    }

    function renderBody() {
      const body = backdrop.querySelector("#oih-bgt-center-body");
      if (!body || !curSummary || !curPolicy) return;
      const bp = curPolicy.batch_policy || {};
      const mPct = Math.min(100, Math.round(Number(curSummary.monthly_ratio || 0) * 100));
      const dPct = Math.min(100, Math.round(Number(curSummary.daily_ratio || 0) * 100));
      const series = Array.isArray(curSummary.daily_series_14d) ? curSummary.daily_series_14d : [];
      const maxDay = Math.max(0.05, ...series.map((d) => Number(d.total_eur || 0)));
      const alerts = Array.isArray(curSummary.alerts) ? curSummary.alerts : [];
      const ledger = Array.isArray(curSummary.recent_ledger) ? curSummary.recent_ledger : [];
      const byTask = Array.isArray(curSummary.by_task_type) ? curSummary.by_task_type : [];
      const byModel = Array.isArray(curSummary.by_model) ? curSummary.by_model : [];
      const lastDaily = curSummary.last_daily_job;

      let tabContent = "";
      if (activeTab === "overview") {
        tabContent = `
          ${alerts.map((a) => `<div class="oih-bgt-alert ${a.level === "danger" ? "danger" : ""}">${a.level === "danger" ? "🛑" : "⚠️"} ${esc(a.message)}</div>`).join("")}
          <div class="oih-bgt-kpi-grid">
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">本月累计消耗</div>
              <div class="oih-bgt-kpi-val">${formatEur(curSummary.month_eur)}</div>
              <div class="oih-bgt-kpi-sub">上限 €${Number(curSummary.monthly_cap_eur || 30).toFixed(2)} (${mPct}%)</div>
              <div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${mPct >= 100 ? "danger" : (mPct >= 80 ? "warn" : "")}" style="width:${mPct}%"></div></div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">今日累计消耗</div>
              <div class="oih-bgt-kpi-val">${formatEur(curSummary.today_eur)}</div>
              <div class="oih-bgt-kpi-sub">日上限 €${Number(curSummary.daily_cap_eur || 3).toFixed(2)} · ${Number(curSummary.today_calls || 0)} 次调用</div>
              <div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${dPct >= 100 ? "danger" : (dPct >= 80 ? "warn" : "")}" style="width:${dPct}%"></div></div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">定时批处理 vs 手动交互</div>
              <div class="oih-bgt-kpi-val" style="font-size:15px">${formatEur((curSummary.by_trigger_source || {}).scheduled || 0)} / ${formatEur((curSummary.by_trigger_source || {}).interactive || 0)}</div>
              <div class="oih-bgt-kpi-sub">策略：${esc(bp.strategy || "auto_degrade")} · 单次上限 €${Number(bp.daily_run_hard_cap_eur || 1.5).toFixed(2)}</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">交互确认门禁阈值</div>
              <div class="oih-bgt-kpi-val">€${Number(curPolicy.confirm_threshold_eur || 1).toFixed(2)}</div>
              <div class="oih-bgt-kpi-sub">口径：保守上界（×${Number(curPolicy.upper_bound_multiplier || 1.35).toFixed(2)}）</div>
            </div>
          </div>

          ${lastDaily ? `
            <div class="oih-bgt-alert ${lastDaily.hard_capped ? "danger" : (lastDaily.degraded_mode ? "" : "ok")}">
              <strong>⏰ 最近一次每日定时批处理：</strong>${esc(formatTime(lastDaily.finished_at))} · 实耗 <strong class="oih-bgt-mono">${formatEur(lastDaily.actual_eur)}</strong>（预估 ${formatEur(lastDaily.estimated_eur)}）·
              ${lastDaily.hard_capped ? "触发硬熔断截断" : (lastDaily.degraded_mode ? "已启用经济降级模式" : "标准全量完成")}
            </div>
          ` : ""}

          <div style="display:flex;justify-content:space-between;align-items:center;margin:6px 0">
            <h4 style="font-size:12.5px;font-weight:800;color:#334155">近 14 天每日成本趋势（€）</h4>
            <span style="font-size:11px;color:#64748B"><span style="color:#2563EB">■</span> 定时批处理 &nbsp; <span style="color:#FF7900">■</span> 交互触发</span>
          </div>
          <div class="oih-bgt-chart">
            ${series.map((d) => {
              const tot = Number(d.total_eur || 0);
              const sH = Math.round((Number(d.scheduled_eur || 0) / maxDay) * 68);
              const iH = Math.round((Number(d.interactive_eur || 0) / maxDay) * 68);
              return `
                <div class="oih-bgt-col" title="${esc(d.date)} · 总计 ${formatEur(tot)}（定时 ${formatEur(d.scheduled_eur)} / 交互 ${formatEur(d.interactive_eur)} · ${Number(d.calls || 0)} 次调用）">
                  <div class="oih-bgt-col-stack" style="height:${Math.max(2, sH + iH)}px">
                    ${sH > 0 ? `<div class="oih-bgt-seg-sched" style="height:${sH}px"></div>` : ""}
                    ${iH > 0 ? `<div class="oih-bgt-seg-inter" style="height:${iH}px"></div>` : ""}
                  </div>
                  <div class="oih-bgt-col-lbl">${esc(String(d.date || "").slice(5))}</div>
                </div>
              `;
            }).join("")}
          </div>

          <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px">
            <div>
              <h4 style="font-size:12.5px;font-weight:800;color:#334155;margin-bottom:6px">本月按任务类型分布</h4>
              <table class="oih-bgt-table">
                <thead><tr><th>任务类型</th><th>次数</th><th style="text-align:right">费用 €</th></tr></thead>
                <tbody>
                  ${byTask.length ? byTask.map((t) => `
                    <tr>
                      <td>${esc(t.label || t.task_type)}</td>
                      <td class="oih-bgt-mono">${Number(t.tasks || 0)} (${Number(t.calls || 0)}次)</td>
                      <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(t.cost_eur)}</td>
                    </tr>
                  `).join("") : `<tr><td colspan="3" style="color:#64748B;text-align:center">暂无消费记录</td></tr>`}
                </tbody>
              </table>
            </div>
            <div>
              <h4 style="font-size:12.5px;font-weight:800;color:#334155;margin-bottom:6px">本月按模型分布</h4>
              <table class="oih-bgt-table">
                <thead><tr><th>模型</th><th>调用</th><th style="text-align:right">费用 €</th></tr></thead>
                <tbody>
                  ${byModel.length ? byModel.map((m) => `
                    <tr>
                      <td class="oih-bgt-mono">${esc(m.model)}</td>
                      <td class="oih-bgt-mono">${Number(m.calls || 0)}</td>
                      <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(m.cost_eur)}</td>
                    </tr>
                  `).join("") : `<tr><td colspan="3" style="color:#64748B;text-align:center">暂无消费记录</td></tr>`}
                </tbody>
              </table>
            </div>
          </div>
        `;
      } else if (activeTab === "ledger") {
        tabContent = `
          <div style="font-size:12px;color:#64748B;margin-bottom:8px">点击任意任务行可查看该次任务的完整模型与业务环节调用明细：</div>
          <table class="oih-bgt-table">
            <thead>
              <tr><th>完成时间</th><th>来源</th><th>任务</th><th>调用</th><th>预估 €</th><th style="text-align:right">实际 €</th><th>状态</th></tr>
            </thead>
            <tbody>
              ${ledger.length ? ledger.map((r, idx) => `
                <tr class="clickable" data-ledger-idx="${idx}">
                  <td class="oih-bgt-mono" style="font-size:11px">${esc(formatTime(r.finished_at || r.started_at))}</td>
                  <td><span class="oih-bgt-pill ${r.trigger_source === "scheduled" ? "scheduled" : "interactive"}">${r.trigger_source === "scheduled" ? "⏰ 定时" : "👆 交互"}</span></td>
                  <td>${esc(r.label || r.task_type_label || r.task_type)}</td>
                  <td class="oih-bgt-mono">${Number(r.total_calls || 0)}</td>
                  <td class="oih-bgt-mono" style="color:#64748B">${formatEur(r.estimated_eur)}</td>
                  <td class="oih-bgt-mono" style="text-align:right;font-weight:800">${formatEur(r.actual_eur)}</td>
                  <td>
                    ${r.hard_capped ? `<span class="oih-bgt-pill capped">硬熔断</span>`
                      : (r.degraded_mode ? `<span class="oih-bgt-pill degraded">经济降级</span>`
                        : `<span class="oih-bgt-pill">${esc(r.status || "ok")}</span>`)}
                  </td>
                </tr>
              `).join("") : `<tr><td colspan="7" style="text-align:center;color:#64748B;padding:24px">本月尚未产生 LLM 调用账单</td></tr>`}
            </tbody>
          </table>
        `;
      } else {
        const pricing = curPolicy.pricing_usd_per_1m || {};
        const editableModels = Object.keys(pricing).filter((k) => !k.startsWith("_"));
        tabContent = `
          <form id="oih-bgt-policy-form">
            <h4 style="font-size:12.5px;font-weight:800;color:#334155;margin-bottom:8px">1. 全局确认门禁与批处理限额</h4>
            <div class="oih-bgt-form-grid">
              <div class="oih-bgt-field">
                <label>交互确认阈值（€，超出需弹窗确认）</label>
                <input type="number" step="0.05" min="0.05" name="confirm_threshold_eur" value="${Number(curPolicy.confirm_threshold_eur || 1).toFixed(2)}" />
              </div>
              <div class="oih-bgt-field">
                <label>USD → EUR 结算汇率</label>
                <input type="number" step="0.01" min="0.1" name="usd_to_eur_rate" value="${Number(curPolicy.usd_to_eur_rate || 0.92).toFixed(3)}" />
              </div>
              <div class="oih-bgt-field">
                <label>每日定时批处理超预算策略</label>
                <select name="batch_strategy">
                  <option value="auto_degrade" ${bp.strategy === "auto_degrade" ? "selected" : ""}>策略 A · 自动经济降级（保早报不断流）</option>
                  <option value="strict_skip" ${bp.strategy === "strict_skip" ? "selected" : ""}>策略 B · 严格暂停等待人工补跑</option>
                  <option value="cap_runtime" ${bp.strategy === "cap_runtime" ? "selected" : ""}>策略 C · 正常启动 + 运行时硬截断</option>
                </select>
              </div>
              <div class="oih-bgt-field">
                <label>保守上界预估乘数（默认 1.35）</label>
                <input type="number" step="0.05" min="1.0" max="2.5" name="upper_bound_multiplier" value="${Number(curPolicy.upper_bound_multiplier || 1.35).toFixed(2)}" />
              </div>
              <div class="oih-bgt-field">
                <label>单次 Daily 软警戒线 / 硬上限（€）</label>
                <div style="display:flex;gap:8px">
                  <input type="number" step="0.1" min="0.1" name="daily_run_soft_warn_eur" value="${Number(bp.daily_run_soft_warn_eur || 1.0).toFixed(2)}" placeholder="软警戒" />
                  <input type="number" step="0.1" min="0.1" name="daily_run_hard_cap_eur" value="${Number(bp.daily_run_hard_cap_eur || 1.5).toFixed(2)}" placeholder="硬上限" />
                </div>
              </div>
              <div class="oih-bgt-field">
                <label>每日总上限 / 每月总上限（€）</label>
                <div style="display:flex;gap:8px">
                  <input type="number" step="0.5" min="0.5" name="daily_total_cap_eur" value="${Number(bp.daily_total_cap_eur || 3.0).toFixed(2)}" placeholder="日上限" />
                  <input type="number" step="1" min="1" name="monthly_total_cap_eur" value="${Number(bp.monthly_total_cap_eur || 30.0).toFixed(2)}" placeholder="月上限" />
                </div>
              </div>
              <div class="oih-bgt-field" style="grid-column:1 / -1">
                <label>预算告警 Webhook URL（可选，触发降级/熔断/80%预警时 POST JSON）</label>
                <input type="url" name="alert_webhook_url" value="${esc(curPolicy.alert_webhook_url || "")}" placeholder="https://hooks.slack.com/... 或飞书/通用 Webhook（留空则仅看板展示）" />
              </div>
            </div>

            <h4 style="font-size:12.5px;font-weight:800;color:#334155;margin:12px 0 6px">2. 定时任务降本与语义噪音过滤策略（Daily Job 生效）</h4>
            <div class="oih-bgt-form-grid">
              <div class="oih-bgt-field">
                <label>定时任务默认检索天数（1=仅搜当日，减少旧闻）</label>
                <input type="number" step="1" min="1" max="7" name="daily_search_days" value="${Number(bp.daily_search_days ?? 1)}" />
              </div>
              <div class="oih-bgt-field">
                <label>语义余弦相似度噪音过滤阈值（0.00–0.95，0 为关闭）</label>
                <input type="number" step="0.01" min="0" max="0.95" name="daily_noise_cosine_threshold" value="${Number(bp.daily_noise_cosine_threshold ?? 0.55).toFixed(2)}" />
              </div>
              <div class="oih-bgt-field">
                <label>高度重复判定余弦阈值（仅官方渠道可合并）</label>
                <input type="number" step="0.01" min="0.75" max="0.99" name="daily_high_dup_similarity_threshold" value="${Number(bp.daily_high_dup_similarity_threshold ?? 0.90).toFixed(2)}" />
              </div>
              <div class="oih-bgt-field">
                <label>单卡片最大信源上限 / Open-Web 搜索深度</label>
                <div style="display:flex;gap:8px">
                  <input type="number" step="1" min="2" max="15" name="daily_max_sources_per_card" value="${Number(bp.daily_max_sources_per_card ?? 5)}" style="width:82px" title="单卡片非官方信源聚合上限" />
                  <select name="daily_tavily_open_web_depth" style="flex:1">
                    <option value="basic" ${(bp.daily_tavily_open_web_depth || "basic") === "basic" ? "selected" : ""}>basic（省 50% 额度）</option>
                    <option value="advanced" ${bp.daily_tavily_open_web_depth === "advanced" ? "selected" : ""}>advanced（深度全文）</option>
                  </select>
                </div>
              </div>
              <div class="oih-bgt-field">
                <label>Vendor 联合通稿车道（Lane B）轮询频率</label>
                <select name="daily_vendor_lane_schedule">
                  <option value="alternate_days" ${(bp.daily_vendor_lane_schedule || "alternate_days") === "alternate_days" ? "selected" : ""}>隔日轮询（推荐 · 省 50% Lane B）</option>
                  <option value="weekly" ${bp.daily_vendor_lane_schedule === "weekly" ? "selected" : ""}>按周轮询（每周一 / 周四）</option>
                  <option value="daily" ${bp.daily_vendor_lane_schedule === "daily" ? "selected" : ""}>每日执行</option>
                  <option value="off" ${bp.daily_vendor_lane_schedule === "off" ? "selected" : ""}>关闭 Lane B</option>
                </select>
              </div>
              <div class="oih-bgt-field">
                <label>双 Tab 研判全量预生成重要度门槛（低优仅预生成新闻 Tab）</label>
                <select name="daily_pregen_detail_min_importance">
                  <option value="4" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 4 ? "selected" : ""}>★4–5 高优 + 当日增量双 Tab（推荐）</option>
                  <option value="5" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 5 ? "selected" : ""}>仅 ★5 + 当日增量双 Tab（极致省费）</option>
                  <option value="3" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 3 ? "selected" : ""}>★3–5 + 当日增量双 Tab</option>
                </select>
              </div>
              <div class="oih-bgt-field" style="grid-column:1 / -1;display:flex;flex-wrap:wrap;gap:14px;padding-top:4px">
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#1E293B">
                  <input type="checkbox" name="daily_block_stale_merge" ${bp.daily_block_stale_merge !== false ? "checked" : ""} />
                  <span>发布日期早于定时任务当天的信源不参与合并（漏跑 &gt;30h 自动平滑放宽至最多 3 天）</span>
                </label>
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#1E293B">
                  <input type="checkbox" name="daily_high_dup_official_only" ${bp.daily_high_dup_official_only !== false ? "checked" : ""} />
                  <span>新信源与已有信源内容高度重复时，仅保留官方渠道参与合并</span>
                </label>
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#1E293B">
                  <input type="checkbox" name="daily_pregen_tiered_enabled" ${bp.daily_pregen_tiered_enabled !== false ? "checked" : ""} />
                  <span>启用双 Tab 研判分级预生成（普通卡片仅预生成「新闻」，「对照」点开按需生成）</span>
                </label>
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#1E293B">
                  <input type="checkbox" name="daily_allow_gemini_grounding" ${bp.daily_allow_gemini_grounding === true ? "checked" : ""} />
                  <span>允许每日定时任务在主搜索引擎全部异常时使用 Gemini Grounding（默认关闭，防旧闻穿透与高额费用）</span>
                </label>
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#1E293B">
                  <input type="checkbox" name="interactive_allow_gemini_grounding" ${bp.interactive_allow_gemini_grounding !== false ? "checked" : ""} />
                  <span>允许前端界面主动触发（定向刷新 / 溯源深挖 / 私有校验）使用 Gemini Grounding（默认开启）</span>
                </label>
              </div>
            </div>

            <h4 style="font-size:12.5px;font-weight:800;color:#334155;margin:10px 0 6px">3. 模型单价基准表（USD / 1M tokens，保存后立即生效）</h4>
            <table class="oih-bgt-table">
              <thead><tr><th>模型名</th><th>输入 \$/1M</th><th>输出/思考 \$/1M</th><th>缓存输入 \$/1M</th></tr></thead>
              <tbody>
                ${editableModels.map((m) => {
                  const sp = pricing[m] || {};
                  return `
                    <tr>
                      <td class="oih-bgt-mono" style="font-weight:700">${esc(m)}</td>
                      <td><input type="number" step="0.01" min="0" data-price-model="${esc(m)}" data-price-field="input" value="${Number(sp.input || 0)}" style="width:92px;padding:4px 6px;border:1px solid #CBD5E1;border-radius:6px" /></td>
                      <td><input type="number" step="0.05" min="0" data-price-model="${esc(m)}" data-price-field="output" value="${Number(sp.output || 0)}" style="width:92px;padding:4px 6px;border:1px solid #CBD5E1;border-radius:6px" /></td>
                      <td><input type="number" step="0.005" min="0" data-price-model="${esc(m)}" data-price-field="cached_input" value="${Number(sp.cached_input || 0)}" style="width:92px;padding:4px 6px;border:1px solid #CBD5E1;border-radius:6px" /></td>
                    </tr>
                  `;
                }).join("")}
              </tbody>
            </table>
            <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:8px">
              <button type="submit" class="oih-bgt-btn primary">💾 保存预算策略与单价表</button>
            </div>
          </form>
        `;
      }

      body.innerHTML = `
        <div class="oih-bgt-tabs">
          <button type="button" class="oih-bgt-tab ${activeTab === "overview" ? "active" : ""}" data-tab="overview">📊 预算总览</button>
          <button type="button" class="oih-bgt-tab ${activeTab === "ledger" ? "active" : ""}" data-tab="ledger">🧾 任务账单流水 (${ledger.length})</button>
          <button type="button" class="oih-bgt-tab ${activeTab === "policy" ? "active" : ""}" data-tab="policy">⚙️ 策略与单价设置</button>
        </div>
        ${tabContent}
      `;

      body.querySelectorAll(".oih-bgt-tab").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeTab = btn.getAttribute("data-tab") || "overview";
          renderBody();
        });
      });

      body.querySelectorAll("tr[data-ledger-idx]").forEach((tr) => {
        tr.addEventListener("click", () => {
          const idx = Number(tr.getAttribute("data-ledger-idx"));
          if (ledger[idx]) openCostDetailModal(ledger[idx]);
        });
      });

      const form = body.querySelector("#oih-bgt-policy-form");
      if (form) {
        form.addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(form);
          const pricingPatch = {};
          form.querySelectorAll("input[data-price-model]").forEach((inp) => {
            const m = inp.getAttribute("data-price-model");
            const f = inp.getAttribute("data-price-field");
            if (!m || !f) return;
            pricingPatch[m] = pricingPatch[m] || {};
            pricingPatch[m][f] = Number(inp.value || 0);
          });
          const payload = {
            confirm_threshold_eur: Number(fd.get("confirm_threshold_eur") || 1.0),
            usd_to_eur_rate: Number(fd.get("usd_to_eur_rate") || 0.92),
            upper_bound_multiplier: Number(fd.get("upper_bound_multiplier") || 1.35),
            alert_webhook_url: String(fd.get("alert_webhook_url") || "").trim(),
            batch_policy: {
              strategy: String(fd.get("batch_strategy") || "auto_degrade"),
              daily_run_soft_warn_eur: Number(fd.get("daily_run_soft_warn_eur") || 1.0),
              daily_run_hard_cap_eur: Number(fd.get("daily_run_hard_cap_eur") || 1.5),
              daily_total_cap_eur: Number(fd.get("daily_total_cap_eur") || 3.0),
              monthly_total_cap_eur: Number(fd.get("monthly_total_cap_eur") || 30.0),
              daily_search_days: Number(fd.get("daily_search_days") || 1),
              daily_noise_cosine_threshold: Number(fd.get("daily_noise_cosine_threshold") ?? 0.55),
              daily_high_dup_similarity_threshold: Number(fd.get("daily_high_dup_similarity_threshold") || 0.90),
              daily_max_sources_per_card: Number(fd.get("daily_max_sources_per_card") || 5),
              daily_tavily_open_web_depth: String(fd.get("daily_tavily_open_web_depth") || "basic"),
              daily_vendor_lane_schedule: String(fd.get("daily_vendor_lane_schedule") || "alternate_days"),
              daily_pregen_detail_min_importance: Number(fd.get("daily_pregen_detail_min_importance") || 4),
              daily_block_stale_merge: Boolean(form.querySelector('input[name="daily_block_stale_merge"]')?.checked),
              daily_high_dup_official_only: Boolean(form.querySelector('input[name="daily_high_dup_official_only"]')?.checked),
              daily_pregen_tiered_enabled: Boolean(form.querySelector('input[name="daily_pregen_tiered_enabled"]')?.checked),
              daily_allow_gemini_grounding: Boolean(form.querySelector('input[name="daily_allow_gemini_grounding"]')?.checked),
              interactive_allow_gemini_grounding: Boolean(form.querySelector('input[name="interactive_allow_gemini_grounding"]')?.checked),
            },
            pricing_usd_per_1m: pricingPatch,
          };
          try {
            await apiFetch("/api/budget/policy", {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
              silentCost: true,
              skipBudgetConfirm: true,
            });
            showToast("预算策略与模型单价已保存并立即生效", "success");
            await loadAndRender();
          } catch (err) {
            showToast(`保存策略失败: ${err.message}`, "error");
          }
        });
      }
    }

    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop || e.target.closest("[data-bgt-close]")) {
        backdrop.remove();
      } else if (e.target.closest("#oih-bgt-refresh-btn")) {
        loadAndRender();
      }
    });
    document.body.appendChild(backdrop);
    await loadAndRender();
  }

  function mountSubpageBudgetBadge() {
    ensureBudgetStyles();
    const navActions = document.querySelector(".subpage-nav-actions");
    if (navActions && !navActions.querySelector("[data-oih-budget-badge='1']")) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "oih-budget-badge-btn";
      btn.setAttribute("data-oih-budget-badge", "1");
      btn.textContent = "💰 预算";
      btn.addEventListener("click", () => openBudgetCenterModal());
      navActions.insertBefore(btn, navActions.firstChild);
      refreshBudgetBadge();
    }
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", mountSubpageBudgetBadge);
    } else {
      mountSubpageBudgetBadge();
    }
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
    formatEur,
    formatTokens,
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
    openBudgetConfirmModal,
    openCostDetailModal,
    openBudgetCenterModal,
    notifyTaskCost,
    updateBudgetBadge,
    refreshBudgetBadge,
    getLastTaskCost: () => _lastTaskCost,
    getLastBudgetSummary: () => _lastBudgetSummary,
  };
})(window);
