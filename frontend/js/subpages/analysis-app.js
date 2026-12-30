/**
 * Analysis Subpage Controller (Contract 5 WorkbenchShell + 0ms bundle hydrate).
 */

import { apiFetch, copyText, esc, safeHttpUrl, showToast } from "../core/api.js";
import { getBuLabel, getChannelLabel, getDefaultBuCode } from "../core/taxonomy-store.js";
import {
  buildAuditUrl,
  buildDrilldownUrl,
  cacheAnalysisResult,
  cacheEventPreview,
  getCachedAnalysisResult,
  getCachedBundleAnalysis,
  getCachedEventPreview,
  getReadSet,
  getStarredSet,
  goBackToDashboard,
  initWorkbenchShell,
  loadDashboardCache,
  markEventReadLocal,
  patchCachedBundleAnalysis,
  toggleReadLocal,
  toggleStarLocal,
} from "../core/workbench-shell.js";
import {
  renderDetailBody,
  renderNewsBody,
  renderStrategicFooter,
  resolveHeadlineQuote,
  toggleConsensusSources,
} from "./analysis-render.js";
import {
  buildPureShareCardHtml,
  buildPureShareMarkdown,
  buildPureSharePlainText,
  exportShareCardScreenshot,
} from "./analysis-share.js";

const params = new URLSearchParams(window.location.search);
const EVENT_ID = (params.get("event_id") || "").trim();

const STATE = {
  event: null,
  dimensions: [],
  dimMap: {},
  sources: [],
  analysis: null,
  loadingEvent: Boolean(EVENT_ID),
  loadingNews: false,
  loadingDetail: false,
  loadError: "",
  allPromise: null,
  detailPromise: null,
  activeTab: params.get("tab") === "detail" || params.get("tab") === "compare" ? "detail" : "news",
  wideMode: false,
};

function prepareCrossPageNav() {
  if (STATE.event) cacheEventPreview(STATE.event);
}

function toggleWideMode() {
  STATE.wideMode = !STATE.wideMode;
  const shell = document.getElementById("reader-shell");
  if (shell) shell.classList.toggle("wide-mode", STATE.wideMode);
  renderSheet();
}

function handleBackOrClose(evt) {
  return goBackToDashboard(evt);
}

function switchModeTab(tab) {
  if (tab !== "news" && tab !== "detail") return;
  STATE.activeTab = tab;
  if (tab === "detail" && !(STATE.analysis && STATE.analysis.detail_ready && STATE.analysis.detail)) {
    ensureDetailLoaded(false);
  }
  renderSheet();
}

function handleToggleStar() {
  if (!STATE.event) return;
  const starred = toggleStarLocal(STATE.event.event_id);
  showToast(starred ? "已加入 ⭐ 重点收藏（与看板同步）" : "已取消重点收藏", starred ? "success" : "info");
  renderSheet();
}

function handleToggleRead() {
  if (!STATE.event) return;
  const isRead = toggleReadLocal(STATE.event.event_id);
  showToast(isRead ? "已标记为已读" : "已恢复为未读", "info");
  renderSheet();
}

function closeShareCardModal() {
  const modal = document.getElementById("share-card-modal");
  if (modal) modal.classList.remove("open");
}

function openShareCardModal() {
  if (!STATE.event) return;
  const pureEl = document.getElementById("share-card-pure");
  const modal = document.getElementById("share-card-modal");
  if (!pureEl || !modal) return;
  pureEl.innerHTML = buildPureShareCardHtml(STATE.event, STATE.analysis, {
    sources: STATE.sources,
    activeTab: STATE.activeTab,
  });
  modal.classList.add("open");
}

function copyShareCardText() {
  if (!STATE.event) return;
  copyText(buildPureSharePlainText(STATE.event, STATE.analysis, STATE.sources), "已复制纯净版分享卡片（纯文本）");
}

function copyShareCardMarkdown() {
  if (!STATE.event) return;
  copyText(buildPureShareMarkdown(STATE.event, STATE.analysis, STATE.sources), "已复制纯净版分享卡片（Markdown）");
}

async function shareCardScreenshot() {
  if (!STATE.event) return;
  await exportShareCardScreenshot(STATE.event, STATE.analysis, {
    sources: STATE.sources,
    activeTab: STATE.activeTab,
  });
}

function applyAnalysisResponse(res, { syncCaches = true } = {}) {
  if (!res) return;
  if (res.event) {
    STATE.event = res.event;
    if (syncCaches) cacheEventPreview(STATE.event);
  }
  if (Array.isArray(res.dimensions) && res.dimensions.length) {
    STATE.dimensions = res.dimensions;
    STATE.dimMap = Object.fromEntries(STATE.dimensions.map((d) => [d.code, d]));
  }
  if (Array.isArray(res.sources) && res.sources.length) {
    STATE.sources = res.sources;
  }
  if (res.analysis && typeof res.analysis === "object") {
    STATE.analysis = { ...(STATE.analysis || {}), ...res.analysis };
  }
  if (syncCaches && STATE.event && STATE.analysis) {
    cacheAnalysisResult(EVENT_ID, {
      event_id: EVENT_ID,
      event: STATE.event,
      dimensions: STATE.dimensions,
      sources: STATE.sources,
      analysis: STATE.analysis,
    });
    if (STATE.analysis.news_ready && STATE.analysis.detail_ready) {
      patchCachedBundleAnalysis(EVENT_ID, {
        event_id: EVENT_ID,
        last_updated_at: STATE.event.last_updated_at || "",
        sources: STATE.sources,
        analysis: STATE.analysis,
      });
    }
  }
}

function loadAllAnalysis(force = false) {
  if (!EVENT_ID) return Promise.resolve();
  if (!force && STATE.allPromise) return STATE.allPromise;

  STATE.loadingNews = force || !(STATE.analysis && STATE.analysis.news_ready && STATE.analysis.news);
  STATE.loadingDetail = force || !(STATE.analysis && STATE.analysis.detail_ready && STATE.analysis.detail);
  STATE.loadError = "";
  if (STATE.event) renderSheet();

  const qs = force ? "?section=all&force=true" : "?section=all";
  const promise = apiFetch(`/api/events/${encodeURIComponent(EVENT_ID)}/analysis${qs}`)
    .then((res) => {
      STATE.loadError = "";
      applyAnalysisResponse(res);
      return res;
    })
    .catch((err) => {
      if (!STATE.event) STATE.loadError = err.message || "加载失败";
      showToast(`加载研判视图失败：${err.message}`, "error");
    })
    .finally(() => {
      STATE.loadingNews = false;
      STATE.loadingDetail = false;
      STATE.loadingEvent = false;
      if (STATE.allPromise === promise) STATE.allPromise = null;
      renderSheet();
    });

  STATE.allPromise = promise;
  return promise;
}

function ensureDetailLoaded(force = false) {
  if (!EVENT_ID) return Promise.resolve();
  if (!force && STATE.analysis && STATE.analysis.detail_ready && STATE.analysis.detail) return Promise.resolve();
  if (!force && STATE.allPromise) return STATE.allPromise;
  if (!force && STATE.detailPromise) return STATE.detailPromise;

  STATE.loadingDetail = true;
  if (STATE.activeTab === "detail") renderSheet();

  const qs = force ? "?section=detail&force=true" : "?section=detail";
  const promise = apiFetch(`/api/events/${encodeURIComponent(EVENT_ID)}/analysis${qs}`)
    .then((res) => {
      STATE.loadError = "";
      applyAnalysisResponse(res);
      return res;
    })
    .catch((err) => {
      if (!STATE.event) STATE.loadError = err.message || "加载失败";
      if (STATE.activeTab === "detail" || force) showToast(`加载对照视图失败：${err.message}`, "error");
    })
    .finally(() => {
      STATE.loadingDetail = false;
      STATE.loadingEvent = false;
      if (STATE.detailPromise === promise) STATE.detailPromise = null;
      renderSheet();
    });

  STATE.detailPromise = promise;
  return promise;
}

async function refreshAnalysis(force = true) {
  if (!EVENT_ID) return;
  if (force) {
    STATE.allPromise = null;
    STATE.detailPromise = null;
  }
  await loadAllAnalysis(force);
  if (force && !STATE.loadError) {
    showToast("已按信源原文重新提炼新闻要点与多源对照", "success");
  }
}

function renderSheet() {
  const sheet = document.getElementById("analysis-sheet");
  const ev = STATE.event;
  if (!ev) {
    if (EVENT_ID && (STATE.loadingEvent || STATE.loadingNews || STATE.loadingDetail) && !STATE.loadError) {
      sheet.innerHTML = `<div class="loading-inline"><span class="spinner"></span> 正在加载情报研判与多信源对照视图...</div>`;
      return;
    }
    const reason = !EVENT_ID
      ? "缺少 event_id 参数，请从看板选择情报卡片进入深度研判。"
      : `未能找到对应情报事件（${STATE.loadError || EVENT_ID}）。`;
    sheet.innerHTML = `
      <div class="empty-state">
        <div>${esc(reason)}</div>
        <div style="margin-top:12px;display:flex;gap:8px;justify-content:center;flex-wrap:wrap">
          ${EVENT_ID ? `<button type="button" class="btn btn-outline" onclick="refreshAnalysis(false)">🔄 重试加载</button>` : ""}
          <a href="/" class="btn btn-orange" onclick="return handleBackOrClose(event)">← 返回情报看板</a>
        </div>
      </div>
    `;
    return;
  }

  document.title = `${ev.title || ev.event_id} · 展开研判 · Orange Intel Hub`;
  const subEl = document.getElementById("page-subtitle");
  const buCode = ev.primary_bu || getDefaultBuCode();
  if (subEl) subEl.textContent = `${buCode} · ${ev.published_date || "--"} · ${ev.source_name || "Source"} · ${ev.event_id}`;
  const navDd = document.getElementById("nav-drilldown-link");
  if (navDd) { navDd.href = buildDrilldownUrl(ev.event_id); navDd.style.display = "inline-flex"; }
  const navAudit = document.getElementById("nav-audit-link");
  if (navAudit) { navAudit.href = buildAuditUrl(ev.event_id); navAudit.style.display = "inline-flex"; }
  const navShare = document.getElementById("nav-share-btn");
  if (navShare) navShare.style.display = "inline-flex";

  const isRead = getReadSet().has(ev.event_id);
  const isStarred = getStarredSet().has(ev.event_id);
  const primaryDimCode = (ev.dimensions && ev.dimensions[0]) || "";
  const primaryDimLabel =
    (STATE.dimMap[primaryDimCode] && STATE.dimMap[primaryDimCode].label) ||
    primaryDimCode ||
    getBuLabel(buCode);

  const sourcesList = STATE.sources.length
    ? STATE.sources
    : ev.sources && ev.sources.length
      ? ev.sources
      : [{ source_name: ev.source_name, original_url: ev.original_url, source_channel: ev.source_channel, published_at: ev.published_at || ev.published_date }];
  const srcCount = sourcesList.length;
  const primarySrc = sourcesList[0] || {};
  const primarySrcName = primarySrc.source_name || ev.source_name || "Source";
  const safePrimaryUrl = safeHttpUrl(primarySrc.original_url || ev.original_url || "");
  const chanLabel = getChannelLabel(ev.source_channel);

  const analysis = STATE.analysis;
  const headlineQuote = resolveHeadlineQuote(ev, analysis, sourcesList);
  const detailReady = Boolean(analysis && analysis.detail_ready && analysis.detail);
  let modeMetaText = "";
  if (STATE.activeTab === "news") {
    const news = (analysis && analysis.news) || {};
    const bCnt = (news.bullets && news.bullets.length) || (ev.summary_points || []).length;
    const cCnt = news.char_count || 0;
    if (STATE.loadingNews && !analysis) {
      modeMetaText = "先显摘要 · 后台动态精炼中...";
    } else {
      const detailHint = STATE.loadingDetail ? " · 对照视图后台预载中" : detailReady ? " · 对照视图已就绪" : "";
      modeMetaText = (cCnt ? `新闻要点 · ${bCnt} 条 · 约 ${cCnt} 字` : `新闻要点 · ${bCnt} 条`) + detailHint;
    }
  } else if (!detailReady) {
    modeMetaText = STATE.loadingDetail ? "正在整理多信源事实对照..." : "点击重新提炼生成对照视图";
  } else {
    const detail = analysis.detail;
    const gMin = Number(detail.graph_min_sources || 4);
    if (detail.detail_mode === "MULTI_SOURCE_GRAPH") modeMetaText = `多信源图谱模式 · ${srcCount} 源（≥${gMin}源）· 共识归一 / 差异分叉`;
    else if (detail.detail_mode === "MULTI_SOURCE_LIST") modeMetaText = `多信源精简对照 · ${srcCount} 源（≥${gMin}源启用图谱）`;
    else modeMetaText = "单信源事实拆解 · 1 源";
  }

  const ents = ev.entities || {};
  const entChips = [
    ...(ents.executives || []).slice(0, 3).map((x) => `<span class="kw-chip">👤 ${esc(x)}</span>`),
    ...(ents.vendors_partners || []).slice(0, 3).map((x) => `<span class="kw-chip">🤝 ${esc(x)}</span>`),
    ...(ents.regulators || []).slice(0, 2).map((x) => `<span class="kw-chip">⚖️ ${esc(x)}</span>`),
    ...(ents.competitors || []).slice(0, 2).map((x) => `<span class="kw-chip">⚔️ ${esc(x)}</span>`),
  ].join("");

  const bodyHtml =
    STATE.activeTab === "news"
      ? renderNewsBody(ev, analysis, STATE.loadingNews)
      : renderDetailBody(ev, analysis, { loadingDetail: STATE.loadingDetail, loadingNews: STATE.loadingNews });
  const footerOutlookHtml = renderStrategicFooter(ev, analysis, STATE.activeTab);
  const isBusy = STATE.loadingNews || STATE.loadingDetail;

  sheet.innerHTML = `
    <header class="ed-top-bar">
      <div class="ed-meta-left">
        <span class="ed-cat-pill">${esc(primaryDimLabel)}</span>
        <span class="ed-src-count-pill" title="共聚合 ${srcCount} 个真实信源">
          <span class="ed-src-bars"><i></i><i></i><i></i></span>
          <span>${srcCount} 源</span>
        </span>
        <span class="ed-date">${esc(ev.published_date || "")}</span>
        ${safePrimaryUrl
          ? `<a class="ed-primary-source" href="${esc(safePrimaryUrl)}" target="_blank" rel="noopener noreferrer">${esc(primarySrcName)} ↗</a>`
          : `<span class="ed-primary-source">${esc(primarySrcName)}</span>`}
        <span>${esc(chanLabel)}</span>
        <span class="ed-bu-tag">${esc(buCode)} · ${esc(getBuLabel(buCode))}</span>
      </div>
      <div class="ed-top-controls">
        <button type="button" class="ed-icon-btn ${isStarred ? "active" : ""}" onclick="handleToggleStar()" title="${isStarred ? "取消收藏" : "加入重点收藏"}">${isStarred ? "★" : "☆"}</button>
        <button type="button" class="ed-icon-btn ${isRead ? "active" : ""}" onclick="handleToggleRead()" title="${isRead ? "已读（点击标为未读）" : "未读（点击标为已读）"}">${isRead ? "✓" : "●"}</button>
        <button type="button" class="ed-icon-btn ${STATE.wideMode ? "active" : ""}" onclick="toggleWideMode()" title="${STATE.wideMode ? "恢复标准阅读宽度" : "加宽阅读视图"}">⤢</button>
        <button type="button" class="ed-icon-btn" onclick="handleBackOrClose(event)" title="返回实时情报看板">×</button>
      </div>
    </header>

    <h1 class="ed-headline">${esc(ev.title || ev.event_id)}</h1>
    ${headlineQuote ? `<div class="ed-headline-orig">${esc(headlineQuote)}</div>` : ""}

    <div class="ed-mode-bar">
      <div class="ed-mode-left">
        <div class="mode-capsule" role="tablist" aria-label="研判阅读模式切换">
          <button type="button" role="tab" aria-selected="${STATE.activeTab === "news"}" class="mode-capsule-btn ${STATE.activeTab === "news" ? "active" : ""}" onclick="switchModeTab('news')">新闻</button>
          <button type="button" role="tab" aria-selected="${STATE.activeTab === "detail"}" class="mode-capsule-btn ${STATE.activeTab === "detail" ? "active" : ""}" onclick="switchModeTab('detail')">对照${STATE.loadingDetail && STATE.activeTab === "news" ? " · 预载中" : ""}</button>
        </div>
        <span class="ed-mode-meta">${esc(modeMetaText)}</span>
      </div>
      <div class="ed-tool-links">
        <button type="button" class="ed-tool-chip" onclick="refreshAnalysis(true)" ${isBusy ? "disabled" : ""} title="忽略缓存重新生成新闻要点与多源对照">🔄 重新提炼</button>
        <a class="ed-tool-chip" href="${esc(buildDrilldownUrl(ev.event_id))}" onclick="prepareCrossPageNav()">🔬 定向钻取</a>
        <a class="ed-tool-chip" href="${esc(buildAuditUrl(ev.event_id))}" onclick="prepareCrossPageNav()">📄 信源审计</a>
        <button type="button" class="ed-tool-chip" onclick="openShareCardModal()">📤 卡片分享</button>
        <a class="ed-tool-chip" href="/" onclick="return handleBackOrClose(event)">← 看板</a>
      </div>
    </div>

    <div id="ed-body-container">${bodyHtml}</div>
    ${footerOutlookHtml}

    <footer class="ed-footer-tags">
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        ${(ev.dimensions || []).map((code) => {
          const dm = STATE.dimMap[code];
          return `<span class="badge ${dm && dm.is_custom ? "badge-custom-dim" : "badge-dim"}">${esc(dm ? dm.label : code)}</span>`;
        }).join("")}
        ${entChips}
      </div>
      <div style="font-family:var(--font-mono);font-size:11px">
        ${analysis && analysis.pregenerated
          ? "⚡ 每日批处理预生成"
          : analysis && analysis.analysis_mode === "llm"
            ? "✨ Gemini 实时提炼"
            : analysis
              ? "⚡ 本地结构提炼"
              : "⚡ 即时预览"} · ${esc(ev.event_id)}
      </div>
    </footer>
  `;

  const shareModal = document.getElementById("share-card-modal");
  const sharePure = document.getElementById("share-card-pure");
  if (shareModal && shareModal.classList.contains("open") && sharePure) {
    sharePure.innerHTML = buildPureShareCardHtml(ev, analysis, { sources: STATE.sources, activeTab: STATE.activeTab });
  }
}

Object.assign(window, {
  prepareCrossPageNav,
  toggleWideMode,
  handleBackOrClose,
  switchModeTab,
  handleToggleStar,
  handleToggleRead,
  openShareCardModal,
  closeShareCardModal,
  copyShareCardText,
  copyShareCardMarkdown,
  shareCardScreenshot,
  refreshAnalysis,
  toggleConsensusSources,
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeShareCardModal();
});

async function init() {
  await initWorkbenchShell({ isSubpage: true });
  if (!EVENT_ID) {
    STATE.loadingEvent = false;
    renderSheet();
    return;
  }
  markEventReadLocal(EVENT_ID);

  const preview = getCachedEventPreview(EVENT_ID);
  const dashCache = loadDashboardCache();
  const dashData = (dashCache && dashCache.data) || null;
  const dashDims = dashData && Array.isArray(dashData.dimensions) ? dashData.dimensions : [];
  const dashEvent =
    !preview && dashData && dashData.active_30d && Array.isArray(dashData.active_30d.events)
      ? dashData.active_30d.events.find((e) => e && e.event_id === EVENT_ID) || null
      : null;
  const seedEvent = preview || dashEvent;
  const expectedUpdatedAt = String((seedEvent && seedEvent.last_updated_at) || "");

  if (dashDims.length) {
    STATE.dimensions = dashDims;
    STATE.dimMap = Object.fromEntries(dashDims.map((d) => [d.code, d]));
  }

  // 1. Instant 0ms hydrate from per-event sessionStorage analysis cache
  const cachedFull = getCachedAnalysisResult(EVENT_ID);
  if (cachedFull && cachedFull.event) {
    const cachedUpd = String(cachedFull.event.last_updated_at || "");
    if (!expectedUpdatedAt || !cachedUpd || cachedUpd === expectedUpdatedAt) {
      applyAnalysisResponse(cachedFull, { syncCaches: false });
      STATE.loadingEvent = false;
      renderSheet();
      const hasNews = Boolean(STATE.analysis && STATE.analysis.news_ready && STATE.analysis.news);
      const hasDetail = Boolean(STATE.analysis && STATE.analysis.detail_ready && STATE.analysis.detail);
      if (hasNews && (STATE.activeTab !== "detail" || hasDetail)) return;
      if (hasNews && STATE.activeTab === "detail" && !hasDetail) {
        await ensureDetailLoaded(false);
        return;
      }
      await loadAllAnalysis(false);
      return;
    }
  }

  // 2. Instant 0ms hydrate from pre-generated daily batch bundle
  const bundleHit = getCachedBundleAnalysis(EVENT_ID, expectedUpdatedAt);
  if (bundleHit && bundleHit.analysis && seedEvent) {
    applyAnalysisResponse(
      { event_id: EVENT_ID, event: seedEvent, dimensions: STATE.dimensions, sources: bundleHit.sources || [], analysis: bundleHit.analysis },
      { syncCaches: false }
    );
    STATE.loadingEvent = false;
    renderSheet();
    const hasNews = Boolean(STATE.analysis && STATE.analysis.news_ready && STATE.analysis.news);
    const hasDetail = Boolean(STATE.analysis && STATE.analysis.detail_ready && STATE.analysis.detail);
    if (hasNews && (STATE.activeTab !== "detail" || hasDetail)) return;
    if (hasNews && STATE.activeTab === "detail" && !hasDetail) {
      await ensureDetailLoaded(false);
      return;
    }
    await loadAllAnalysis(false);
    return;
  }

  // 3. Fallback: preview immediately + single-call ?section=all fetch
  if (seedEvent) {
    STATE.event = seedEvent;
    STATE.loadingEvent = false;
    STATE.loadingNews = true;
    STATE.loadingDetail = true;
  } else {
    STATE.loadingEvent = true;
  }
  renderSheet();
  await loadAllAnalysis(false);
}

init();
