/**
 * Watchlist Horizontal Sliding Strip, Watchlist State Transitions (extend/unfollow/reactivate),
 * Manual Event Archiving Confirmation, Batch Manual Archive, and Archived Watchlist Recovery.
 */

import { apiFetch, esc, formatTime, jsArg, showToast } from "../core/api.js";
import { getBuBadgeClass } from "../core/taxonomy-store.js";
import { APP, closeModal, openModal, syncStickySidebarTop } from "./state.js";

export function getWatchlistById(wlId) {
  if (!wlId || !APP.dashboard) return null;
  return (APP.dashboard.watchlist || []).find((w) => w.id === wlId) || null;
}

export function eventMatchesWatchlist(ev, wlId) {
  if (!wlId || !ev) return true;
  if (ev.watchlist_id === wlId || (ev.watchlist_ids || []).includes(wlId)) return true;
  const wl = getWatchlistById(wlId);
  return Boolean(wl && Array.isArray(wl.linked_event_ids) && wl.linked_event_ids.includes(ev.event_id));
}

function renderWatchlistCardHtml(item, isRecalled) {
  const statusBadge =
    item.status === "ACTIVE"
      ? `<span class="badge badge-active">● ACTIVE 活跃</span>`
      : item.status === "WATCHING"
        ? `<span class="badge badge-watching">◉ WATCHING 观察中</span>`
        : `<span class="badge badge-expired">⚠ 到期沉底 · 待决策</span>`;

  const dueText =
    item.days_until_due < 0
      ? `<span style="color:var(--accent-brand-text);font-weight:700">已超期 ${Math.abs(item.days_until_due)} 天</span>`
      : `距到期 ${item.days_until_due} 天 (${esc(item.observation_due_date)})`;

  const isSelected = APP.selectedWatchlistId === item.id;
  const isProtected = Number(item.extended_count || 0) > 0 && !item.is_expired_sink;
  const linkedCount = Number(item.active_linked_count ?? (item.linked_event_ids || []).length);
  const linkedSrcCount = Number(item.linked_sources_count ?? 0);
  const countText =
    linkedCount > 0
      ? `🎯 关联 ${linkedCount} 条情报${linkedSrcCount > 0 ? ` · ${linkedSrcCount} 信源` : ""}`
      : `🎯 暂无活跃关联`;

  return `
    <div class="wl-card status-${esc(item.status)} ${isRecalled ? "recalled-pulse" : ""} ${isSelected ? "active-filter" : ""}"
         data-wl-id="${esc(item.id)}"
         onclick="toggleWatchlistFilter(${jsArg(item.id)}, ${jsArg(item.title)})"
         title="${isSelected ? "点击取消热点筛选" : "点击卡片整体筛选该热点的关联情报与信源"}">
      <div>
        <div class="wl-card-top">
          <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
            <span class="${getBuBadgeClass(item.primary_bu)}">${esc(item.primary_bu)}</span>
            ${statusBadge}
            ${isProtected ? `<span class="badge badge-active" title="已点击保持关注，关联情报免受 7 天自动归档">🛡️ 保护中</span>` : ""}
          </div>
          <span style="font-size:11px;color:var(--text-muted)">静默 ${item.silent_days} 天</span>
        </div>
        <div class="wl-title" style="margin-top:6px">${esc(item.title)}</div>
        <div class="wl-meta" style="margin-top:5px">
          <span>${dueText}</span>
          ${item.extended_count > 0 ? `<span>· 已保持 ${item.extended_count} 次</span>` : ""}
          <span class="wl-filter-hint-pill">${isSelected ? "✓ 筛选中 · 点击取消" : countText}</span>
        </div>
        <div class="wl-keywords" style="margin-top:6px">
          ${(item.keywords || []).slice(0, 4).map((k) => `<span class="kw-chip">${esc(k)}</span>`).join("")}
        </div>
      </div>
      <div class="wl-actions" onclick="event.stopPropagation()">
        <button class="btn btn-xs btn-emerald" onclick="event.stopPropagation(); extendWatchlist(${jsArg(item.id)}, this)" title="顺延观察期 +7 天，并保护关联情报免于 7 天自动归档">保持关注</button>
        <button class="btn btn-xs btn-outline" onclick="event.stopPropagation(); unfollowWatchlist(${jsArg(item.id)}, ${jsArg(item.title)}, this)" title="取消关注并将该热点卡片从热点区移除">取消关注</button>
      </div>
    </div>
  `;
}

export function renderWatchlistPanel(recalledId = null) {
  const groups = (APP.dashboard && APP.dashboard.watchlist_groups) || { front_screen: [], expired_sink: [] };
  const front = groups.front_screen || [];
  const sink = groups.expired_sink || [];

  const frontBadge = document.getElementById("wl-front-count-badge");
  const sinkCount = document.getElementById("wl-sink-count");
  const sinkBtn = document.getElementById("btn-scroll-sink");
  if (frontBadge) frontBadge.textContent = `首屏监控: ${front.length} 项`;
  if (sinkCount) sinkCount.textContent = String(sink.length);
  if (sinkBtn) sinkBtn.style.display = sink.length > 0 ? "inline-flex" : "none";

  const frontZone = document.getElementById("watchlist-front-zone");
  if (frontZone) {
    frontZone.innerHTML = front.length
      ? front.map((item) => renderWatchlistCardHtml(item, item.id === recalledId)).join("")
      : `<div class="empty-state" style="grid-column:1/-1;padding:20px">首屏暂无活跃监控热点，点击右上角「+ 设置关注热点」或将末端到期热点延期召回。</div>`;
  }

  const sinkZone = document.getElementById("watchlist-sink-zone");
  const sinkCards = document.getElementById("watchlist-sink-cards");
  if (sinkZone && sinkCards) {
    if (sink.length > 0) {
      sinkZone.style.display = "flex";
      sinkCards.innerHTML = sink.map((item) => renderWatchlistCardHtml(item, false)).join("");
    } else {
      sinkZone.style.display = "none";
      sinkCards.innerHTML = "";
    }
  }
}

export function scrollWatchlistTo(target) {
  if (APP.watchlistCollapsed && APP.hooks.toggleWatchlistCollapse) {
    APP.hooks.toggleWatchlistCollapse(false);
  }
  const vp = document.getElementById("watchlist-viewport");
  const frontBtn = document.getElementById("btn-scroll-front");
  if (!vp) return;
  if (target === "sink") {
    vp.scrollTo({ left: vp.scrollWidth, behavior: "smooth" });
    if (frontBtn) frontBtn.style.display = "inline-flex";
  } else {
    vp.scrollTo({ left: 0, behavior: "smooth" });
    if (frontBtn) frontBtn.style.display = "none";
  }
}

export function bindWatchlistViewportScroll() {
  const vp = document.getElementById("watchlist-viewport");
  if (!vp || vp.dataset.bound === "1") return;
  vp.dataset.bound = "1";
  vp.addEventListener("scroll", () => {
    const frontBtn = document.getElementById("btn-scroll-front");
    if (frontBtn) frontBtn.style.display = vp.scrollLeft > 80 ? "inline-flex" : "none";
  });
}

export function applyLocalWatchlistState(rawWatchlist, opts = {}) {
  if (!APP.dashboard || !Array.isArray(rawWatchlist)) return;
  const { unfollowedId = null, recalledId = null, linkedWatchlistId = null, linkedEventIds = null } = opts;
  const activeEvents = (APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];

  if (unfollowedId) {
    for (const ev of activeEvents) {
      const oldIds = Array.isArray(ev.watchlist_ids) ? ev.watchlist_ids : [];
      const newIds = oldIds.filter((w) => w !== unfollowedId);
      const oldPrimary = ev.watchlist_id || null;
      const newPrimary = oldPrimary && oldPrimary !== unfollowedId ? oldPrimary : (newIds[0] || null);
      if (newIds.length !== oldIds.length || newPrimary !== oldPrimary) {
        ev.watchlist_ids = newIds;
        ev.watchlist_id = newPrimary;
      }
    }
  }

  if (linkedWatchlistId && Array.isArray(linkedEventIds) && linkedEventIds.length) {
    const linkSet = new Set(linkedEventIds);
    for (const ev of activeEvents) {
      if (!ev || !linkSet.has(ev.event_id)) continue;
      const oldIds = Array.isArray(ev.watchlist_ids) ? ev.watchlist_ids : [];
      if (!oldIds.includes(linkedWatchlistId)) ev.watchlist_ids = [...oldIds, linkedWatchlistId];
      if (!ev.watchlist_id) ev.watchlist_id = linkedWatchlistId;
    }
  }

  const activeById = new Map();
  for (const ev of activeEvents) {
    if (ev && ev.event_id) activeById.set(ev.event_id, ev);
  }

  const enriched = rawWatchlist.map((raw) => {
    const item = { ...raw };
    const wid = item.id;
    const mergedIds = Array.isArray(item.linked_event_ids) ? [...item.linked_event_ids] : [];
    const mergedSet = new Set(mergedIds);
    for (const ev of activeEvents) {
      const eid = ev && ev.event_id;
      if (eid && (ev.watchlist_id === wid || (Array.isArray(ev.watchlist_ids) && ev.watchlist_ids.includes(wid)))) {
        if (!mergedSet.has(eid)) {
          mergedSet.add(eid);
          mergedIds.push(eid);
        }
      }
    }
    item.linked_event_ids = mergedIds;
    const activeLinked = mergedIds.map((eid) => activeById.get(eid)).filter(Boolean);
    const linkedSrcNames = new Set();
    for (const ev of activeLinked) {
      const srcs = Array.isArray(ev.sources) && ev.sources.length ? ev.sources : [{ source_name: ev.source_name || "" }];
      for (const src of srcs) {
        const sn = String((src && src.source_name) || ev.source_name || "").trim();
        if (sn) linkedSrcNames.add(sn);
      }
    }
    item.active_linked_count = activeLinked.length;
    item.linked_sources_count = linkedSrcNames.size;
    return item;
  });

  APP.dashboard.watchlist = enriched;
  APP.dashboard.watchlist_groups = {
    front_screen: enriched.filter((w) => w.status === "ACTIVE" || w.status === "WATCHING"),
    expired_sink: enriched.filter((w) => w.status === "EXPIRED_PENDING_ARCHIVE"),
    archived: enriched.filter((w) => w.status === "ARCHIVED"),
  };

  APP.hooks.renderHeaderAndKpis?.();
  renderWatchlistPanel(recalledId);
  APP.hooks.renderLiveFeed?.();
  renderArchivedWatchlist();
  syncStickySidebarTop();
}

export async function extendWatchlist(id, btnEl = null) {
  if (APP.pendingWatchlistIds.has(id)) return;
  APP.pendingWatchlistIds.add(id);
  const origText = btnEl ? btnEl.textContent : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "⏳ 处理中...";
  }
  try {
    const res = await apiFetch(`/api/watchlist/${encodeURIComponent(id)}/extend`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days: 7 }),
    });
    if (Array.isArray(res.watchlist)) applyLocalWatchlistState(res.watchlist, { recalledId: id });
    else await APP.hooks.loadDashboard?.();
    scrollWatchlistTo("front");
    showToast(`已保持关注「${res.item.title}」（观察期顺延至 ${res.item.observation_due_date}）`, "success");
  } catch (err) {
    showToast(`保持关注失败: ${err.message}`, "error");
    if (btnEl && btnEl.isConnected) {
      btnEl.disabled = false;
      btnEl.textContent = origText;
    }
  } finally {
    APP.pendingWatchlistIds.delete(id);
  }
}

export async function unfollowWatchlist(id, title, btnEl = null) {
  if (APP.pendingWatchlistIds.has(id)) return;
  APP.pendingWatchlistIds.add(id);
  if (btnEl) btnEl.disabled = true;

  const prevWatchlist = APP.dashboard?.watchlist?.map((w) => ({ ...w, linked_event_ids: [...(w.linked_event_ids || [])] })) || null;
  const prevEvents = APP.dashboard?.active_30d?.events?.map((ev) => ({
    ...ev,
    watchlist_ids: Array.isArray(ev.watchlist_ids) ? [...ev.watchlist_ids] : ev.watchlist_ids,
  })) || null;
  const prevSelectedWlId = APP.selectedWatchlistId;
  const banner = document.getElementById("active-wl-filter-banner");
  const prevBannerDisplay = banner ? banner.style.display : "none";

  if (APP.selectedWatchlistId === id) {
    APP.selectedWatchlistId = null;
    if (banner) banner.style.display = "none";
  }
  if (prevWatchlist) {
    const nowIso = new Date().toISOString();
    applyLocalWatchlistState(
      prevWatchlist.map((w) => (w.id === id ? { ...w, status: "ARCHIVED", archive_reason: "UNFOLLOWED", archived_at: nowIso } : w)),
      { unfollowedId: id }
    );
  }

  try {
    const res = await apiFetch(`/api/watchlist/${encodeURIComponent(id)}/unfollow`, { method: "POST" });
    if (Array.isArray(res.watchlist)) applyLocalWatchlistState(res.watchlist, { unfollowedId: id });
    showToast(`已取消关注热点「${title}」并移出热点区`, "success");
  } catch (err) {
    if (APP.dashboard) {
      if (prevEvents && APP.dashboard.active_30d) APP.dashboard.active_30d.events = prevEvents;
      APP.selectedWatchlistId = prevSelectedWlId;
      if (banner) banner.style.display = prevBannerDisplay;
      if (prevWatchlist) applyLocalWatchlistState(prevWatchlist);
    }
    showToast(`取消关注失败: ${err.message}`, "error");
  } finally {
    APP.pendingWatchlistIds.delete(id);
  }
}

export function findLinkedActiveWatchlistsForEvent(eventId) {
  const groups = (APP.dashboard && APP.dashboard.watchlist_groups) || { front_screen: [], expired_sink: [] };
  const activeWls = [...(groups.front_screen || []), ...(groups.expired_sink || [])];
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  const ev = events.find((e) => e.event_id === eventId) || {};
  const evWlIds = new Set(ev.watchlist_ids || []);
  if (ev.watchlist_id) evWlIds.add(ev.watchlist_id);
  return activeWls.filter((w) => (Array.isArray(w.linked_event_ids) && w.linked_event_ids.includes(eventId)) || evWlIds.has(w.id));
}

export function openManualArchiveEventModal(eventId) {
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  const ev = events.find((e) => e.event_id === eventId);
  if (!ev) return;

  APP.pendingArchiveEventId = eventId;
  const titleEl = document.getElementById("confirm-event-archive-title");
  if (titleEl) {
    titleEl.innerHTML = `<span class="${getBuBadgeClass(ev.primary_bu)}" style="margin-right:6px">${esc(ev.primary_bu)}</span>${esc(ev.title)}`;
  }

  const linkedWls = findLinkedActiveWatchlistsForEvent(eventId);
  const warnBox = document.getElementById("confirm-event-wl-warning");
  const plainHint = document.getElementById("confirm-event-plain-hint");
  const execBtn = document.getElementById("btn-confirm-event-archive-exec");

  if (linkedWls.length > 0) {
    if (warnBox) warnBox.style.display = "block";
    if (plainHint) plainHint.style.display = "none";
    const head = document.getElementById("confirm-event-wl-warning-head");
    if (head) head.textContent = `⚠️ 该活跃情报已被 ${linkedWls.length} 张热点卡片关联`;
    const list = document.getElementById("confirm-event-wl-list");
    if (list) {
      list.innerHTML = linkedWls
        .map((w) => `<div style="padding:6px 8px;background:var(--bg-surface);border:1px solid var(--status-danger-border);border-radius:5px;font-size:12px;display:flex;align-items:center;gap:6px"><span class="${getBuBadgeClass(w.primary_bu)}">${esc(w.primary_bu)}</span><strong style="color:var(--status-danger-text)">${esc(w.title)}</strong></div>`)
        .join("");
    }
    if (execBtn) execBtn.textContent = `确认手动归档并移除 ${linkedWls.length} 张关联热点`;
  } else {
    if (warnBox) warnBox.style.display = "none";
    if (plainHint) plainHint.style.display = "block";
    if (execBtn) execBtn.textContent = "确认手动归档";
  }
  openModal("modal-confirm-event-archive");
}

export function applyLocalEventArchiveState(archivedIds, updatedWatchlist = null, removedWlIds = []) {
  if (!APP.dashboard || !APP.dashboard.active_30d) return;
  const archSet = new Set((archivedIds || []).map(String));
  const remWlSet = new Set((removedWlIds || []).map(String));
  const prevEvents = Array.isArray(APP.dashboard.active_30d.events) ? APP.dashboard.active_30d.events : [];
  const keptEvents = prevEvents.filter((ev) => !archSet.has(String(ev.event_id || "")));
  if (remWlSet.size > 0) {
    for (const ev of keptEvents) {
      const oldIds = Array.isArray(ev.watchlist_ids) ? ev.watchlist_ids : [];
      const newIds = oldIds.filter((w) => !remWlSet.has(String(w)));
      const oldPrimary = ev.watchlist_id || null;
      const newPrimary = oldPrimary && !remWlSet.has(String(oldPrimary)) ? oldPrimary : (newIds[0] || null);
      if (newIds.length !== oldIds.length || newPrimary !== oldPrimary) {
        ev.watchlist_ids = newIds;
        ev.watchlist_id = newPrimary;
      }
    }
  }
  APP.dashboard.active_30d.events = keptEvents;
  APP.dashboard.active_30d.event_ids = keptEvents.map((e) => e.event_id).filter(Boolean);
  APP.dashboard.active_30d.total = keptEvents.length;
  APP.dashboard.active_30d.active_count = keptEvents.filter((e) => e.heat_status === "ACTIVE").length;
  APP.dashboard.active_30d.cooling_count = keptEvents.filter((e) => e.heat_status === "COOLING").length;

  if (APP.selectedWatchlistId && remWlSet.has(String(APP.selectedWatchlistId))) {
    APP.selectedWatchlistId = null;
    const banner = document.getElementById("active-wl-filter-banner");
    if (banner) banner.style.display = "none";
  }

  if (Array.isArray(updatedWatchlist)) {
    applyLocalWatchlistState(updatedWatchlist);
  } else if (remWlSet.size > 0 && Array.isArray(APP.dashboard.watchlist)) {
    const nowIso = new Date().toISOString();
    applyLocalWatchlistState(
      APP.dashboard.watchlist.map((w) =>
        remWlSet.has(String(w.id)) ? { ...w, status: "ARCHIVED", archive_reason: "EVENT_MANUAL_ARCHIVE", archived_at: nowIso } : w
      )
    );
  } else {
    APP.hooks.renderHeaderAndKpis?.();
    renderWatchlistPanel();
    APP.hooks.renderLiveFeed?.();
    syncStickySidebarTop();
  }
  APP.hooks.renderBuTabs?.();
  APP.hooks.renderAnalyticsStrip?.();
}

export async function executeManualArchiveEvent() {
  const eventId = APP.pendingArchiveEventId;
  if (!eventId) return;
  const btn = document.getElementById("btn-confirm-event-archive-exec");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 正在归档...";
  }
  const linkedWlIds = findLinkedActiveWatchlistsForEvent(eventId).map((w) => w.id);
  const prevEvents = APP.dashboard?.active_30d?.events?.map((e) => ({ ...e, watchlist_ids: Array.isArray(e.watchlist_ids) ? [...e.watchlist_ids] : e.watchlist_ids })) || null;
  const prevWatchlist = APP.dashboard?.watchlist?.map((w) => ({ ...w, linked_event_ids: [...(w.linked_event_ids || [])] })) || null;
  const prevSelectedWl = APP.selectedWatchlistId;
  const banner = document.getElementById("active-wl-filter-banner");
  const prevBannerDisplay = banner ? banner.style.display : "none";

  closeModal("modal-confirm-event-archive");
  APP.pendingArchiveEventId = null;
  APP.liveSelectedIds.delete(eventId);
  updateBatchArchiveButton();
  applyLocalEventArchiveState([eventId], null, linkedWlIds);

  try {
    const res = await apiFetch(`/api/events/${encodeURIComponent(eventId)}/archive`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirmed: true, remove_linked_watchlists: true }),
    });
    const removedIds = (res.removed_watchlists || []).map((w) => w.id);
    if (Array.isArray(res.watchlist)) applyLocalEventArchiveState([eventId], res.watchlist, removedIds);
    const rmCnt = Number(res.removed_watchlists_count || 0);
    showToast(rmCnt > 0 ? `已手动归档该情报，并同步移除 ${rmCnt} 张关联热点` : "已手动归档该情报", "success");
  } catch (err) {
    if (APP.dashboard && prevEvents) {
      APP.dashboard.active_30d.events = prevEvents;
      APP.dashboard.active_30d.total = prevEvents.length;
      APP.selectedWatchlistId = prevSelectedWl;
      if (banner) banner.style.display = prevBannerDisplay;
      applyLocalEventArchiveState([], prevWatchlist, []);
    }
    showToast(`手动归档失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

export function updateBatchArchiveButton() {
  const btn = document.getElementById("btn-batch-archive-selected");
  if (!btn || btn.dataset.busy === "1") return;
  const cnt = APP.liveSelectedIds.size;
  btn.disabled = cnt === 0;
  btn.className = cnt === 0 ? "btn btn-xs btn-outline" : "btn btn-xs btn-orange";
  btn.textContent = cnt === 0 ? "📦 批量手动归档" : `📦 批量手动归档 (${cnt})`;
}

export async function executeBatchManualArchive() {
  const ids = [...APP.liveSelectedIds];
  if (!ids.length) return;
  const btn = document.getElementById("btn-batch-archive-selected");
  if (btn) {
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.textContent = `⏳ 正在批量归档 (${ids.length})...`;
  }
  const prevEvents = APP.dashboard?.active_30d?.events?.map((e) => ({ ...e, watchlist_ids: Array.isArray(e.watchlist_ids) ? [...e.watchlist_ids] : e.watchlist_ids })) || null;
  const prevWatchlist = APP.dashboard?.watchlist?.map((w) => ({ ...w, linked_event_ids: [...(w.linked_event_ids || [])] })) || null;
  const affectedWlIds = [...new Set(ids.flatMap((eid) => findLinkedActiveWatchlistsForEvent(eid).map((w) => w.id)))];

  APP.liveSelectedIds.clear();
  applyLocalEventArchiveState(ids, null, affectedWlIds);

  try {
    const res = await apiFetch("/api/events/batch-archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event_ids: ids }),
    });
    const removedIds = (res.removed_watchlists || []).map((w) => w.id);
    if (Array.isArray(res.watchlist)) applyLocalEventArchiveState(res.archived_event_ids || ids, res.watchlist, removedIds);
    showToast(`批量手动归档完成：已归档 ${res.archived_count} 条活跃情报`, "success");
  } catch (err) {
    if (APP.dashboard && prevEvents) {
      APP.dashboard.active_30d.events = prevEvents;
      APP.dashboard.active_30d.total = prevEvents.length;
      applyLocalEventArchiveState([], prevWatchlist, []);
    }
    showToast(`批量手动归档失败: ${err.message}`, "error");
  } finally {
    if (btn) btn.dataset.busy = "0";
    updateBatchArchiveButton();
  }
}

export async function reactivateWatchlist(id, btnEl = null) {
  if (APP.pendingWatchlistIds.has(id)) return;
  APP.pendingWatchlistIds.add(id);
  const origText = btnEl ? btnEl.textContent : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "⏳ 激活中...";
  }
  try {
    const res = await apiFetch(`/api/watchlist/${encodeURIComponent(id)}/reactivate`, { method: "POST" });
    if (Array.isArray(res.watchlist)) applyLocalWatchlistState(res.watchlist, { recalledId: id });
    else await APP.hooks.loadDashboard?.();
    showToast(`已重新激活热点「${res.item.title}」并恢复至首屏监控`, "success");
  } catch (err) {
    showToast(`重新激活失败: ${err.message}`, "error");
    if (btnEl && btnEl.isConnected) {
      btnEl.disabled = false;
      btnEl.textContent = origText;
    }
  } finally {
    APP.pendingWatchlistIds.delete(id);
  }
}

export function renderArchivedWatchlist() {
  const archived = (APP.dashboard && APP.dashboard.watchlist_groups && APP.dashboard.watchlist_groups.archived) || [];
  const cntEl = document.getElementById("archived-wl-count");
  if (cntEl) cntEl.textContent = `${archived.length} 项`;
  const el = document.getElementById("archived-wl-list");
  if (!el) return;
  if (!archived.length) {
    el.innerHTML = `<div style="font-size:12px;color:var(--text-muted)">暂无已手动归档的热点。</div>`;
    return;
  }
  const reasonLabels = {
    UNFOLLOWED: "取消关注",
    EVENT_MANUAL_ARCHIVE: "关联情报手动归档",
    AUTO_7D_EXPIRED: "7天自动归档",
    MANUAL: "手动归档",
  };
  el.innerHTML = archived
    .map(
      (w) => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px dashed var(--border-subtle)">
        <div>
          <span class="${getBuBadgeClass(w.primary_bu)}">${esc(w.primary_bu)}</span>
          <span class="badge badge-dim" style="margin-left:4px">${esc(reasonLabels[w.archive_reason] || "已移出")}</span>
          <strong style="margin-left:6px">${esc(w.title)}</strong>
          <span style="font-size:11px;color:var(--text-muted);margin-left:8px">移出于 ${esc(formatTime(w.archived_at))}</span>
        </div>
        <button class="btn btn-xs btn-emerald" onclick="reactivateWatchlist(${jsArg(w.id)}, this)">♻️ 重新激活 (+7天)</button>
      </div>
    `
    )
    .join("");
}
