/**
 * Collapsible 30-Day Trend SVG (themed via .viz-canvas-scope tokens) & Top Sources Matrix.
 */

import { esc, jsArg } from "../core/api.js";
import { APP, getVizPalette } from "./state.js";
import { eventMatchesWatchlist, getWatchlistById, updateBatchArchiveButton } from "./watchlist-strip.js";

let _trendDaysCache = [];

export function renderAnalyticsStrip() {
  const feed = (APP.dashboard && APP.dashboard.active_30d) || { events: [] };
  const allEvents = feed.events || [];
  const srcSummary = (APP.dashboard && APP.dashboard.sources_summary) || {};
  const activeWl = APP.selectedWatchlistId ? getWatchlistById(APP.selectedWatchlistId) : null;
  const scopedEvents = activeWl ? allEvents.filter((ev) => eventMatchesWatchlist(ev, APP.selectedWatchlistId)) : allEvents;

  const totalEl = document.getElementById("src-summary-total");
  const multiEl = document.getElementById("src-summary-multi");
  const pdfEl = document.getElementById("src-summary-pdf");

  if (activeWl) {
    const uniqueSrcSet = new Set();
    let pdfCnt = 0;
    let multiCnt = 0;
    scopedEvents.forEach((ev) => {
      const srcs = ev.sources && ev.sources.length ? ev.sources : [{ source_name: ev.source_name, content_type: ev.content_type }];
      if (srcs.length >= 2) multiCnt += 1;
      srcs.forEach((s) => {
        if (s.source_name) uniqueSrcSet.add(s.source_name);
        if (s.content_type === "pdf" || ev.content_type === "pdf") pdfCnt += 1;
      });
    });
    if (totalEl) totalEl.textContent = `热点关联信源: ${uniqueSrcSet.size}`;
    if (multiEl) multiEl.textContent = `热点多源卡: ${multiCnt}`;
    if (pdfEl) pdfEl.textContent = `热点 PDF: ${pdfCnt}`;
  } else {
    if (totalEl) totalEl.textContent = `总信源: ${srcSummary.total_sources || 0}`;
    if (multiEl) multiEl.textContent = `多卡共引: ${srcSummary.multi_cited_sources_count || 0}`;
    if (pdfEl) pdfEl.textContent = `PDF 报告: ${srcSummary.pdf_sources_count || 0}`;
  }

  const autoArc = (APP.dashboard && APP.dashboard.auto_archive_status) || {};
  const protBadge = document.getElementById("auto-archive-protected-badge");
  if (protBadge) protBadge.textContent = `🛡️ 保持关注保护: ${autoArc.protected_count || 0}`;
  const highImpBadge = document.getElementById("auto-archive-highimp-badge");
  if (highImpBadge) {
    highImpBadge.textContent = `⭐ 高优${Number(autoArc.high_importance_retention_days || 30)}d留存: ${Number(autoArc.high_importance_protected_count || 0)}`;
  }
  updateBatchArchiveButton();

  renderTrendSvg(scopedEvents);
  renderTopSourcesMatrix(scopedEvents, srcSummary, activeWl);
}

export function renderTrendSvg(events) {
  const svg = document.getElementById("trend-svg");
  if (!svg) return;
  const pal = getVizPalette();

  const dayMap = {};
  events.forEach((ev) => {
    const d = (ev.published_date || "").slice(0, 10);
    if (!d) return;
    if (!dayMap[d]) dayMap[d] = { date: d, total: 0, high: 0 };
    dayMap[d].total += 1;
    if (Number(ev.importance || 0) >= 4) dayMap[d].high += 1;
  });
  const days = Object.values(dayMap).sort((a, b) => a.date.localeCompare(b.date));
  _trendDaysCache = days;

  if (!days.length) {
    svg.innerHTML = `<text x="280" y="56" text-anchor="middle" fill="${pal.axis}" font-size="12">近 30 天暂无发布趋势数据</text>`;
    return;
  }

  const W = 560;
  const H = 104;
  const PAD_L = 10;
  const PAD_R = 10;
  const PAD_T = 10;
  const PAD_B = 20;
  const plotW = W - PAD_L - PAD_R;
  const plotH = H - PAD_T - PAD_B;
  const maxTotal = Math.max(1, ...days.map((d) => d.total));
  const slotW = plotW / days.length;
  const barW = Math.max(6, Math.min(26, slotW - 5));

  let html = `<line x1="${PAD_L}" y1="${PAD_T + plotH}" x2="${W - PAD_R}" y2="${PAD_T + plotH}" stroke="${pal.grid}" stroke-width="1" />`;
  const labelStep = days.length > 14 ? Math.ceil(days.length / 7) : (days.length > 8 ? 2 : 1);

  days.forEach((d, idx) => {
    const xCenter = PAD_L + slotW * idx + slotW / 2;
    const xBar = xCenter - barW / 2;
    const totalH = Math.max(4, (d.total / maxTotal) * (plotH - 6));
    const highH = d.high > 0 ? Math.max(3, (d.high / d.total) * totalH) : 0;
    const normH = Math.max(0, totalH - highH);
    const yTop = PAD_T + plotH - totalH;
    const yHigh = PAD_T + plotH - highH;
    const isSel = APP.selectedDate === d.date;
    const showLabel = idx === 0 || idx === days.length - 1 || idx % labelStep === 0 || isSel;

    html += `
      <g class="trend-bar-group ${isSel ? "active-day" : ""}"
         onclick="toggleDateFilter(${jsArg(d.date)})"
         onmouseenter="showTrendTooltip(event, ${idx})"
         onmouseleave="hideTrendTooltip()">
        <rect class="trend-bar-bg" x="${xCenter - slotW / 2 + 1}" y="${PAD_T - 2}" width="${Math.max(4, slotW - 2)}" height="${plotH + 2}" rx="3" fill="transparent" />
        ${normH > 0 ? `<rect x="${xBar}" y="${yTop}" width="${barW}" height="${normH}" rx="2" fill="${isSel ? pal.textPrimary : pal.barBase}" />` : ""}
        ${highH > 0 ? `<rect x="${xBar}" y="${yHigh}" width="${barW}" height="${highH}" rx="2" fill="${pal.barAccent}" />` : ""}
        ${showLabel ? `<text x="${xCenter}" y="${H - 5}" text-anchor="middle" font-size="9.5" font-family="var(--font-mono)" fill="${isSel ? pal.brandText : pal.label}" font-weight="${isSel ? "700" : "500"}">${esc(d.date.slice(5))}</text>` : ""}
      </g>
    `;
  });
  svg.innerHTML = html;
}

export function showTrendTooltip(evt, idx) {
  const d = _trendDaysCache[idx];
  if (!d) return;
  const tip = document.getElementById("trend-tooltip");
  const wrap = document.getElementById("trend-svg-wrap")?.getBoundingClientRect();
  if (!tip || !wrap) return;
  tip.innerHTML = `<strong>${esc(d.date)}</strong> · 共 ${d.total} 条（★4–5 高优 ${d.high} 条）<br><span style="color:var(--accent-brand-tint)">点击筛选当天动态</span>`;
  tip.style.display = "block";
  tip.style.left = `${Math.min(wrap.width - 210, Math.max(6, evt.clientX - wrap.left + 10))}px`;
  tip.style.top = `${Math.max(4, evt.clientY - wrap.top - 48)}px`;
}

export function hideTrendTooltip() {
  const tip = document.getElementById("trend-tooltip");
  if (tip) tip.style.display = "none";
}

export function toggleDateFilter(dateStr) {
  APP.selectedDate = APP.selectedDate === dateStr ? null : dateStr;
  renderAnalyticsStrip();
  APP.hooks.renderLiveFeed?.();
}

export function renderTopSourcesMatrix(events, srcSummary, activeWl = null) {
  const container = document.getElementById("top-sources-list");
  const hint = document.getElementById("active-source-hint");
  if (!container) return;

  const outletMap = {};
  events.forEach((ev) => {
    const srcs = ev.sources && ev.sources.length ? ev.sources : [{ source_name: ev.source_name || "Unknown", content_type: ev.content_type }];
    const seen = new Set();
    srcs.forEach((s) => {
      const name = (s.source_name || "Unknown").trim();
      if (!name || seen.has(name)) return;
      seen.add(name);
      if (!outletMap[name]) outletMap[name] = { name, count: 0, hasPdf: false, maxDensity: 0 };
      outletMap[name].count += 1;
      if (s.content_type === "pdf" || ev.content_type === "pdf") outletMap[name].hasPdf = true;
      outletMap[name].maxDensity = Math.max(outletMap[name].maxDensity, Number(ev.info_density_score || 60));
    });
  });

  (srcSummary.top_sources || []).forEach((s) => {
    const name = (s.source_name || "").trim();
    if (name && outletMap[name]) {
      outletMap[name].maxDensity = Math.max(outletMap[name].maxDensity, Number(s.density_score || 60));
      if (s.content_type === "pdf") outletMap[name].hasPdf = true;
    }
  });

  const ranked = Object.values(outletMap).sort((a, b) => b.count - a.count || b.maxDensity - a.maxDensity).slice(0, 14);
  if (hint) {
    if (APP.selectedSourceKey) hint.textContent = `已筛信源: ${APP.selectedSourceLabel}`;
    else if (activeWl) hint.textContent = `🎯 已联动筛选热点「${activeWl.title.slice(0, 16)}」关联信源 (${ranked.length})`;
    else hint.textContent = "";
  }

  if (!ranked.length) {
    container.innerHTML = `<span style="font-size:11.5px;color:var(--text-muted)">暂无信源统计</span>`;
    return;
  }

  container.innerHTML = ranked
    .map((src) => {
      const key = src.name.toLowerCase();
      const isSel = APP.selectedSourceKey === key;
      return `
        <button type="button" class="top-source-chip ${isSel ? "active" : ""}" onclick="toggleSourceFilter(${jsArg(src.name)})" title="点击按信源「${esc(src.name)}」筛选">
          ${src.hasPdf ? "📄" : "📰"}
          <span class="src-name-trunc">${esc(src.name)}</span>
          <span class="src-cnt">${src.count}</span>
        </button>
      `;
    })
    .join("");
}

export function toggleSourceFilter(sourceName) {
  const key = String(sourceName || "").trim().toLowerCase();
  if (!key) return;
  if (APP.selectedSourceKey === key) {
    APP.selectedSourceKey = null;
    APP.selectedSourceLabel = "";
  } else {
    APP.selectedSourceKey = key;
    APP.selectedSourceLabel = sourceName;
  }
  renderAnalyticsStrip();
  APP.hooks.renderLiveFeed?.();
}
