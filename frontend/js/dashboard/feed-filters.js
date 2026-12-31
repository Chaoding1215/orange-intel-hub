/**
 * Dynamic 3-Axis Filters: BU Split-Pill Tabs + Sub-Unit Dropdowns,
 * Dynamic Source Channel & BU Selects, Dimension Checkboxes, Quick Filters, Active Filter Chips.
 * 100% driven by taxonomy-store.js (zero hardcoded BU/channel/dimension arrays).
 */

import { esc, jsArg, showToast } from "../core/api.js";
import {
  findSubUnit,
  getBuCodes,
  getBuLabel,
  getBuSubUnits,
  getChannelLabel,
  getDimensions,
  renderBuOptionsHtml,
  renderChannelOptionsHtml,
} from "../core/taxonomy-store.js";
import { APP, eventMatchesSubUnit, savePrefs } from "./state.js";
import { renderAnalyticsStrip } from "./analytics-strip.js";
import { getWatchlistById, renderWatchlistPanel, updateBatchArchiveButton } from "./watchlist-strip.js";

export function populateDynamicTaxonomySelects() {
  const liveChan = document.getElementById("live-channel");
  if (liveChan) {
    const prev = liveChan.value || "ALL";
    liveChan.innerHTML = `<option value="ALL">全部渠道</option>` + renderChannelOptionsHtml({ includeAllLabel: "" });
    if ([...liveChan.options].some((o) => o.value === prev)) liveChan.value = prev;
  }

  const archChan = document.getElementById("arch-channel");
  if (archChan) {
    const prev = archChan.value || "ALL";
    archChan.innerHTML = `<option value="ALL">全部渠道</option>` + renderChannelOptionsHtml({ includeAllLabel: "" });
    if ([...archChan.options].some((o) => o.value === prev)) archChan.value = prev;
  }

  const archBu = document.getElementById("arch-bu");
  if (archBu) {
    const prev = archBu.value || "ALL";
    archBu.innerHTML = `<option value="ALL">全部板块</option>` + renderBuOptionsHtml({ includeAllLabel: "" });
    if ([...archBu.options].some((o) => o.value === prev)) archBu.value = prev;
  }

  const wlBu = document.getElementById("wl-input-bu");
  if (wlBu) {
    const prev = wlBu.value || "";
    wlBu.innerHTML = renderBuOptionsHtml({ selected: prev, includeAllLabel: "" });
  }
}

export function renderBuTabs() {
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  const rawTax = APP.dashboard && APP.dashboard.taxonomy;
  const buOrder = getBuCodes(true);
  const counts = { ALL: events.length };
  const buEventsMap = {};

  for (const b of buOrder.slice(1)) {
    const list = events.filter((e) => e.primary_bu === b || (e.related_bus || []).includes(b));
    buEventsMap[b] = list;
    counts[b] = list.length;
  }

  const bar = document.getElementById("bu-tabs-bar");
  if (bar) {
    bar.innerHTML = buOrder
      .map((code) => {
        if (code === "ALL") {
          return `
            <button type="button" class="bu-tab ${APP.selectedBU === "ALL" ? "active" : ""}" onclick="selectBuTab('ALL')">
              <span>${esc(getBuLabel(code))}</span>
              <span class="tab-count">${counts[code] || 0}</span>
            </button>
          `;
        }

        const subUnits = getBuSubUnits(code, rawTax);
        const isActive = APP.selectedBU === code;
        const activeSub = isActive && APP.selectedSubUnit ? findSubUnit(APP.selectedSubUnit, code, rawTax) : null;
        const isOpen = APP.openBuDropdown === code;
        const buEvents = buEventsMap[code] || [];

        const groupedItems = [];
        let lastGroup = null;
        subUnits.forEach((su) => {
          const grp = su.group || "";
          if (grp && grp !== lastGroup) {
            groupedItems.push(`<div class="bu-dd-group">${esc(grp)}</div>`);
            lastGroup = grp;
          }
          const subCnt = buEvents.filter((ev) => eventMatchesSubUnit(ev, su)).length;
          const isSubSel = isActive && APP.selectedSubUnit === su.code;
          groupedItems.push(`
            <button type="button" class="bu-dd-item ${isSubSel ? "selected" : ""}" onclick="selectSubUnit(${jsArg(code)}, ${jsArg(su.code)}, event)">
              <span>${esc(su.label || su.short_label || su.code)}</span>
              <span class="dd-cnt">${subCnt}</span>
            </button>
          `);
        });

        const activeSubBadge = activeSub
          ? `<span class="bu-tab-sub-pill" title="${esc(activeSub.label || activeSub.short_label)}">${esc(activeSub.short_label || activeSub.code)}</span>`
          : "";
        const buLbl = getBuLabel(code);

        return `
          <div class="bu-tab-wrap" data-bu-wrap="${esc(code)}">
            <div class="bu-tab-split ${isActive ? "active" : ""}">
              <button type="button" class="bu-tab-main-btn" onclick="selectBuTab(${jsArg(code)})" title="点击查看 ${esc(buLbl)} 全部情报">
                <span>${esc(buLbl)}</span>
                ${activeSubBadge}
                <span class="tab-count">${counts[code] || 0}</span>
              </button>
              ${subUnits.length ? `<button type="button" class="bu-tab-caret-btn" onclick="toggleBuDropdown(${jsArg(code)}, event)" aria-expanded="${isOpen}" title="展开 ${esc(buLbl)} 细分业务/子网列表">▾</button>` : ""}
            </div>
            ${subUnits.length ? `
              <div class="bu-dropdown-menu ${isOpen ? "open" : ""}" onclick="event.stopPropagation()">
                <button type="button" class="bu-dd-item ${isActive && !APP.selectedSubUnit ? "selected" : ""}" onclick="selectSubUnit(${jsArg(code)}, null, event)">
                  <span>📌 全部 ${esc(buLbl)}</span>
                  <span class="dd-cnt">${counts[code] || 0}</span>
                </button>
                ${groupedItems.join("")}
              </div>
            ` : ""}
          </div>
        `;
      })
      .join("");
  }

  APP.hooks.updateRefreshButtonLabel?.();
  updateBatchArchiveButton();
}

export function toggleBuDropdown(bu, evt) {
  if (evt) evt.stopPropagation();
  APP.openBuDropdown = APP.openBuDropdown === bu ? null : bu;
  renderBuTabs();
}

export function closeAllBuDropdowns() {
  if (!APP.openBuDropdown) return;
  APP.openBuDropdown = null;
  renderBuTabs();
}

export function selectBuTab(bu) {
  APP.selectedBU = bu;
  APP.selectedSubUnit = null;
  APP.openBuDropdown = null;
  renderBuTabs();
  APP.hooks.renderLiveFeed?.();
}

export function selectSubUnit(bu, subUnitCode, evt) {
  if (evt) evt.stopPropagation();
  APP.selectedBU = bu;
  APP.selectedSubUnit = subUnitCode || null;
  APP.openBuDropdown = null;
  renderBuTabs();
  APP.hooks.renderLiveFeed?.();
}

export function renderDimensionFilters() {
  const dims = (APP.dashboard && APP.dashboard.dimensions) || getDimensions();
  const cntLbl = document.getElementById("dim-count-label");
  if (cntLbl) cntLbl.textContent = `${dims.length} 维度`;

  const container = document.getElementById("live-dimensions-filter");
  if (container) {
    container.innerHTML = dims
      .map(
        (d) => `
      <div class="check-row">
        <label>
          <input type="checkbox" value="${esc(d.code)}" ${APP.selectedDims.has(d.code) ? "checked" : ""}
            onchange="toggleDimFilter(${jsArg(d.code)}, this.checked)" />
          <span>${esc(d.label)}</span>
        </label>
        ${d.is_custom ? `<span class="badge badge-custom-dim">自定义</span>` : ""}
      </div>
    `
      )
      .join("");
  }

  const archDimSel = document.getElementById("arch-dim");
  if (archDimSel) {
    const prevVal = APP.pendingArchDim || archDimSel.value || "ALL";
    archDimSel.innerHTML =
      `<option value="ALL">全部维度</option>` +
      dims.map((d) => `<option value="${esc(d.code)}">${esc(d.label)} (${esc(d.code)})</option>`).join("");
    archDimSel.value = [...archDimSel.options].some((o) => o.value === prevVal) ? prevVal : "ALL";
    APP.pendingArchDim = null;
  }
}

export function toggleDimFilter(code, checked) {
  if (checked) APP.selectedDims.add(code);
  else APP.selectedDims.delete(code);
  APP.hooks.renderLiveFeed?.();
}

export function filterByDimension(code) {
  APP.hooks.switchView?.("live");
  if (APP.selectedDims.has(code)) APP.selectedDims.delete(code);
  else APP.selectedDims.add(code);
  renderDimensionFilters();
  APP.hooks.renderLiveFeed?.();
  document.getElementById("live-feed-list")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

export function filterByEntity(entityName) {
  APP.hooks.switchView?.("live");
  const inp = document.getElementById("live-keyword");
  if (inp) inp.value = entityName || "";
  APP.hooks.renderLiveFeed?.();
  showToast(`已按实体「${entityName}」筛选实时情报`, "info");
  document.getElementById("bu-tabs-bar")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

export function toggleQuickFilter(kind) {
  if (kind === "multi") {
    APP.onlyMultiSource = !APP.onlyMultiSource;
    document.getElementById("toggle-multi-source")?.classList.toggle("active", APP.onlyMultiSource);
  } else if (kind === "pdf") {
    APP.onlyPdf = !APP.onlyPdf;
    document.getElementById("toggle-pdf-only")?.classList.toggle("active", APP.onlyPdf);
  }
  APP.hooks.renderLiveFeed?.();
}

export function setCardMode(mode) {
  APP.cardMode = mode;
  document.querySelectorAll("#card-mode-switch .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode);
  });
  savePrefs();
  APP.hooks.renderLiveFeed?.();
}

export function toggleWatchlistFilter(wlId, title) {
  if (APP.selectedWatchlistId === wlId) {
    clearWatchlistFilter();
    return;
  }
  filterByWatchlist(wlId, title);
}

export function filterByWatchlist(wlId, title) {
  APP.selectedBU = "ALL";
  APP.selectedDims.clear();
  APP.selectedDate = null;
  APP.selectedSourceKey = null;
  APP.selectedSourceLabel = "";
  APP.selectedWatchlistId = wlId;
  const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  setVal("live-keyword", "");
  setVal("live-heat", "ALL");
  setVal("live-importance", "1");
  setVal("live-density", "0");
  setVal("live-channel", "ALL");
  document.querySelectorAll("#live-dimensions-filter input[type='checkbox']").forEach((cb) => { cb.checked = false; });

  const banner = document.getElementById("active-wl-filter-banner");
  const nameEl = document.getElementById("active-wl-filter-name");
  if (banner) banner.style.display = "block";
  if (nameEl) nameEl.textContent = title;
  renderWatchlistPanel();
  renderBuTabs();
  renderAnalyticsStrip();
  APP.hooks.renderLiveFeed?.();
}

export function clearWatchlistFilter() {
  APP.selectedWatchlistId = null;
  const banner = document.getElementById("active-wl-filter-banner");
  if (banner) banner.style.display = "none";
  renderWatchlistPanel();
  renderAnalyticsStrip();
  APP.hooks.renderLiveFeed?.();
}

export function resetLiveFilters(rerender = true) {
  APP.selectedBU = "ALL";
  APP.selectedSubUnit = null;
  APP.openBuDropdown = null;
  APP.selectedDims.clear();
  APP.selectedWatchlistId = null;
  APP.selectedDate = null;
  APP.selectedSourceKey = null;
  APP.selectedSourceLabel = "";
  APP.onlyMultiSource = false;
  APP.onlyPdf = false;
  const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  const banner = document.getElementById("active-wl-filter-banner");
  if (banner) banner.style.display = "none";
  setVal("live-keyword", "");
  setVal("live-heat", "ALL");
  setVal("live-importance", "1");
  setVal("live-density", "0");
  setVal("live-channel", "ALL");
  setVal("live-read-state", "ALL");
  document.getElementById("toggle-multi-source")?.classList.remove("active");
  document.getElementById("toggle-pdf-only")?.classList.remove("active");
  document.querySelectorAll("#live-dimensions-filter input[type='checkbox']").forEach((cb) => { cb.checked = false; });
  renderWatchlistPanel();
  renderBuTabs();
  renderAnalyticsStrip();
  if (rerender) APP.hooks.renderLiveFeed?.();
}

export function renderActiveFilterBar(dimMap) {
  const bar = document.getElementById("active-filter-bar");
  if (!bar) return;
  const chips = [];
  const rawTax = APP.dashboard && APP.dashboard.taxonomy;
  const kw = (document.getElementById("live-keyword")?.value || "").trim();
  const heat = document.getElementById("live-heat")?.value || "ALL";
  const minImp = Number(document.getElementById("live-importance")?.value || 1);
  const minDensity = Number(document.getElementById("live-density")?.value || 0);
  const chan = document.getElementById("live-channel")?.value || "ALL";
  const readState = document.getElementById("live-read-state")?.value || "ALL";

  if (APP.selectedBU !== "ALL") chips.push({ label: `板块: ${APP.selectedBU}`, clear: `selectBuTab('ALL')` });
  if (APP.selectedSubUnit) {
    const suObj = findSubUnit(APP.selectedSubUnit, APP.selectedBU !== "ALL" ? APP.selectedBU : null, rawTax);
    const suTxt = suObj ? (suObj.short_label || suObj.label || APP.selectedSubUnit) : APP.selectedSubUnit;
    chips.push({ label: `细分/子网: ${suTxt}`, clear: `selectSubUnit(${jsArg(APP.selectedBU)}, null)` });
  }
  if (kw) chips.push({ label: `关键词/实体: ${kw}`, clear: `document.getElementById('live-keyword').value='';renderLiveFeed()` });
  if (heat !== "ALL") chips.push({ label: `窗口: ${heat}`, clear: `document.getElementById('live-heat').value='ALL';renderLiveFeed()` });
  if (minImp > 1) chips.push({ label: `星级: ★${minImp}+`, clear: `document.getElementById('live-importance').value='1';renderLiveFeed()` });
  if (minDensity > 0) chips.push({ label: `密度: ≥${minDensity}`, clear: `document.getElementById('live-density').value='0';renderLiveFeed()` });
  if (chan !== "ALL") chips.push({ label: `渠道: ${getChannelLabel(chan)}`, clear: `document.getElementById('live-channel').value='ALL';renderLiveFeed()` });
  if (readState !== "ALL") {
    const rl = { UNREAD: "仅未读", STARRED: "⭐ 重点收藏", READ: "已读" }[readState] || readState;
    chips.push({ label: `标记: ${rl}`, clear: `document.getElementById('live-read-state').value='ALL';renderLiveFeed()` });
  }
  if (APP.onlyMultiSource) chips.push({ label: "🔗 仅多源交叉", clear: `toggleQuickFilter('multi')` });
  if (APP.onlyPdf) chips.push({ label: "📄 仅 PDF 报告", clear: `toggleQuickFilter('pdf')` });
  if (APP.selectedDate) chips.push({ label: `📅 日期: ${APP.selectedDate}`, clear: `toggleDateFilter(${jsArg(APP.selectedDate)})` });
  if (APP.selectedSourceKey) chips.push({ label: `📰 信源: ${APP.selectedSourceLabel}`, clear: `toggleSourceFilter(${jsArg(APP.selectedSourceLabel)})` });
  if (APP.selectedWatchlistId) {
    const wlObj = getWatchlistById(APP.selectedWatchlistId);
    chips.push({ label: wlObj ? `🎯 热点: ${wlObj.title.slice(0, 18)}` : "🎯 热点筛选", clear: `clearWatchlistFilter()` });
  }
  for (const dc of APP.selectedDims) {
    chips.push({ label: `维度: ${dimMap[dc] ? dimMap[dc].label : dc}`, clear: `filterByDimension(${jsArg(dc)})` });
  }

  if (!chips.length) {
    bar.classList.remove("visible");
    bar.innerHTML = "";
    return;
  }

  bar.classList.add("visible");
  bar.innerHTML =
    `<span style="font-weight:700;color:var(--accent-brand-text-deep)">当前生效筛选：</span>` +
    chips.map((c) => `<span class="filter-chip">${esc(c.label)} <button type="button" onclick="${c.clear}" title="移除该筛选">×</button></span>`).join("") +
    `<button type="button" class="btn btn-xs btn-outline" style="margin-left:auto" onclick="resetLiveFilters()">清空全部</button>`;
}
