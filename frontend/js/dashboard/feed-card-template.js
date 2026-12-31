/**
 * Single Live Event Card HTML Template Renderer.
 * Extracted from feed-cards.js to keep every frontend module <= 550 lines.
 */

import { esc, jsArg, safeHttpUrl, starsHtml } from "../core/api.js";
import { getBuBadgeClass, getBuLabel, getChannelBadgeClass, getChannelLabel } from "../core/taxonomy-store.js";
import { APP, highlightText } from "./state.js";

export function renderSingleEventCardHtml(ev, dimMap, kw, isCompact, cardMeta = {}, computeDateFn = null) {
  const isHigh = Number(ev.importance || 0) >= 4;
  const isPriv = ev.source_channel === "PRIVATE_LOCAL";
  const srcCount = (ev.sources || []).length;
  const isStarred = APP.starredIds.has(ev.event_id);
  const isRead = APP.readIds.has(ev.event_id);
  const isChecked = APP.liveSelectedIds.has(ev.event_id);
  const hasTodayDailyRefresh = cardMeta.hasTodayDailyRefresh !== false;
  const dailyContentDate = String(cardMeta.dailyContentDate || "").slice(0, 10);
  const pinPageSize = Math.max(1, Number(cardMeta.pageSize || 6));

  let pinStatusBadgeHtml = "";
  if (cardMeta.isUpdatedPinned || cardMeta.isDailyRefreshed) {
    if (hasTodayDailyRefresh && cardMeta.isDailyInserted) pinStatusBadgeHtml = `<span class="badge badge-daily-inserted">🆕 今日新增</span>`;
    else if (hasTodayDailyRefresh && cardMeta.isDailyMerged) pinStatusBadgeHtml = `<span class="badge badge-daily-merged">🔄 今日新增信源</span>`;
    else if (cardMeta.isUpdatedPinned) pinStatusBadgeHtml = `<span class="badge badge-updated-pin">🆕 最新更新置顶</span>`;
    else pinStatusBadgeHtml = `<span class="badge badge-daily-new">✨ 定时刷新${dailyContentDate ? ` (${esc(dailyContentDate)})` : ""}</span>`;
  } else if (cardMeta.isDailyCarryover) {
    pinStatusBadgeHtml = `<span class="badge badge-daily-carryover">📌 往日未读补位</span>`;
  } else if (cardMeta.isRandomBackfill) {
    pinStatusBadgeHtml = `<span class="badge badge-random-fill" title="不足 ${pinPageSize} 张时的随机补充">🎲 随机补充</span>`;
  }

  const dateDisplay = computeDateFn ? computeDateFn(ev, cardMeta) : { isRange: false };
  const dateHtml = dateDisplay.isRange
    ? `<span class="card-date-range"><span>${esc(dateDisplay.earliestDate)}</span><span class="date-arrow">→</span><span class="${dateDisplay.isTodayDailyMerged ? "date-latest-today" : ""}">${esc(dateDisplay.latestDate)}</span></span>`
    : `<span style="font-size:11.5px;color:var(--text-muted);font-family:var(--font-mono)">${esc(ev.published_date)}</span>`;

  const dimBadges = (ev.dimensions || [])
    .map((code) => {
      const dm = dimMap[code];
      const cls = dm && dm.is_custom ? "badge-custom-dim" : "badge-dim";
      return `<span class="badge ${cls} badge-clickable" onclick="filterByDimension(${jsArg(code)})">${esc(dm ? dm.label : code)}</span>`;
    })
    .join("");

  const ents = ev.entities || {};
  const entChips = [
    ...(ents.executives || []).slice(0, 2).map((x) => `<span class="kw-chip clickable" onclick="filterByEntity(${jsArg(x)})">👤 ${esc(x)}</span>`),
    ...(ents.vendors_partners || []).slice(0, 2).map((x) => `<span class="kw-chip clickable" onclick="filterByEntity(${jsArg(x)})">🤝 ${esc(x)}</span>`),
    ...(ents.regulators || []).slice(0, 1).map((x) => `<span class="kw-chip clickable" onclick="filterByEntity(${jsArg(x)})">⚖️ ${esc(x)}</span>`),
  ].join("");

  const safeOrig = safeHttpUrl(ev.original_url);
  const origLink = safeOrig
    ? `<a class="btn btn-xs btn-outline" href="${esc(safeOrig)}" target="_blank" rel="noopener noreferrer" onclick="markEventRead(${jsArg(ev.event_id)})">↗ 原始信源</a>`
    : `<span class="badge badge-private">本地私有留档</span>`;

  const crossText = (ev.cross_source_synthesis || "").trim();
  const density = Number(ev.info_density_score ?? 60);
  const densityCls = density >= 80 ? "badge-density-high" : (density >= 65 ? "badge-density-mid" : "badge-density-low");
  const points = ev.summary_points && ev.summary_points.length ? ev.summary_points : [ev.summary || ""];
  const hasPdf = ev.content_type === "pdf" || (ev.sources || []).some((s) => s.content_type === "pdf");

  const multiSrcPills = srcCount >= 2
    ? `<div class="source-pill-row"><span style="font-size:11px;font-weight:700;color:var(--text-muted)">引用信源 (${srcCount})：</span>${(ev.sources || []).map((s) => {
        const cls = s.content_type === "pdf" ? "pdf-pill" : (s.role === "CROSS_REFERENCE" ? "cross-pill" : "");
        const prefix = s.content_type === "pdf" ? "📄 PDF · " : (s.role === "CROSS_REFERENCE" ? "🔀 " : "● ");
        const href = safeHttpUrl(s.original_url);
        return href
          ? `<a class="source-pill ${cls}" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${prefix}${esc(s.source_name || "Source")} ↗</a>`
          : `<span class="source-pill ${cls}">${prefix}${esc(s.source_name || "Source")}</span>`;
      }).join("")}</div>`
    : "";

  const cardClasses = [
    "event-card",
    isHigh ? "high-importance" : "",
    isPriv ? "private-card" : "",
    isCompact ? "compact-card" : "",
    isRead ? "is-read-card" : "",
    isStarred ? "is-starred-card" : "",
  ].filter(Boolean).join(" ");

  return `
    <article class="${cardClasses}">
      <div class="event-card-head">
        <div class="event-badges">
          <input type="checkbox" class="event-select-cb" ${isChecked ? "checked" : ""} onchange="toggleLiveSelect(${jsArg(ev.event_id)}, this.checked)" title="勾选以导出简报" />
          ${pinStatusBadgeHtml}
          <span class="${getBuBadgeClass(ev.primary_bu)} badge-clickable" onclick="selectBuTab(${jsArg(ev.primary_bu)})">${esc(ev.primary_bu)} · ${esc(getBuLabel(ev.primary_bu))}</span>
          <span class="badge ${ev.heat_status === "ACTIVE" ? "badge-active" : "badge-cooling"}">${ev.heat_status === "ACTIVE" ? "🔥 活跃" : "❄️ 冷却"} (${ev.age_days ?? 0}d)</span>
          <span class="${getChannelBadgeClass(ev.source_channel)}">${isPriv ? "🔒 " : ""}${esc(getChannelLabel(ev.source_channel))}</span>
          <span class="badge ${densityCls}">📊 密度 ${density}</span>
          ${hasPdf ? `<span class="source-pill pdf-pill">📄 PDF 报告</span>` : ""}
          ${srcCount > 1 ? `<span class="badge badge-private">🔗 ${srcCount} 信源交叉综合</span>` : ""}
          ${ev.watchlist_id ? `<span class="badge badge-expired">🎯 热点续报</span>` : ""}
          ${ev.verification_status === "INTERNAL_UNVERIFIED" ? `<span class="badge badge-cooling">⚠ 内部待核实</span>` : ""}
        </div>
        <div style="display:flex;align-items:center;gap:7px">
          <button type="button" class="btn-star ${isStarred ? "starred" : ""}" onclick="toggleStarEvent(${jsArg(ev.event_id)})">${isStarred ? "★" : "☆"}</button>
          <button type="button" class="btn-read-toggle ${isRead ? "is-read" : ""}" onclick="toggleReadEvent(${jsArg(ev.event_id)})">${isRead ? "✓ 已读" : "● 未读"}</button>
          ${starsHtml(ev.importance)}
          ${dateHtml}
        </div>
      </div>
      <div class="event-title">${highlightText(ev.title, kw)}</div>
      ${isCompact ? `<div class="compact-lead">${highlightText(points[0] || ev.summary || "", kw)}</div>` : ""}
      <div class="compact-details">
        <ul class="summary-bullets">${points.map((p) => `<li>${highlightText(p, kw)}</li>`).join("")}</ul>
        ${crossText ? `<div class="insight-cross"><div class="insight-title">🔀 多源交叉综合视角（${srcCount} 独立信源印证与互补）</div><div>${highlightText(crossText, kw)}</div></div>` : ""}
        ${multiSrcPills}
      </div>
      <div class="event-card-footer">
        <div class="event-tags-row">${dimBadges}${entChips}</div>
        <div class="event-actions-row">
          <button class="btn btn-xs btn-outline" onclick="openAnalysisPage(${jsArg(ev.event_id)})">🔎 展开研判</button>
          ${origLink}
          <button class="btn btn-xs btn-drilldown" onclick="openDrilldownModal(${jsArg(ev.event_id)})">🔬 定向钻取</button>
          <button class="btn btn-xs btn-outline" onclick="openAuditDrawer(${jsArg(ev.event_id)})">📄 信源审计 / 原文快照</button>
          <button class="btn btn-xs btn-outline" onclick="pinEventToWatchlist(${jsArg(ev.event_id)})">📌 设为持续关注</button>
          <button class="btn btn-xs btn-outline" onclick="openManualArchiveEventModal(${jsArg(ev.event_id)})">📦 手动归档</button>
        </div>
      </div>
    </article>
  `;
}
