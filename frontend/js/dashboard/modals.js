/**
 * Dashboard Modals:
 * 1) Create Watchlist + 1-to-N Lightweight Cluster Preview
 * 2) Custom Dimension Overlap Analysis, Creation, and Phase 3 One-Click
 *    Zero-Refetch Historical Backfill (`POST /api/dimensions/reclassify/async`)
 */

import { apiFetch, esc, jsArg, showToast } from "../core/api.js";
import { registerAsyncJob } from "../core/job-dock.js";
import {
  getBuBadgeClass,
  getDefaultBuCode,
  getDimensions,
  setDimensions,
} from "../core/taxonomy-store.js";
import { APP, closeModal, getVizPalette, openModal } from "./state.js";
import { populateDynamicTaxonomySelects, renderDimensionFilters } from "./feed-filters.js";
import { applyLocalWatchlistState, scrollWatchlistTo } from "./watchlist-strip.js";

/* ======================== WATCHLIST CREATE & CLUSTER PREVIEW ======================== */
export function openWatchlistModal(prefill = null) {
  populateDynamicTaxonomySelects();
  APP.wlPreviewData = null;
  APP.wlPreviewSelectedIds = new Set();
  const linkedId = prefill && prefill.event_id ? prefill.event_id : "";
  if (linkedId) APP.wlPreviewSelectedIds.add(linkedId);

  const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  setVal("wl-linked-event-id", linkedId);
  setVal("wl-input-title", prefill && prefill.title ? prefill.title : "");
  setVal("wl-input-bu", (prefill && prefill.primary_bu) || getDefaultBuCode());
  setVal("wl-input-keywords", prefill && prefill.keywords ? prefill.keywords.join(", ") : "");
  const sumEl = document.getElementById("wl-cluster-summary");
  if (sumEl) sumEl.textContent = "🧬 轻量 1-to-N 聚类关联预览";
  updateWlPreviewCounts();
  const listEl = document.getElementById("wl-cluster-list");
  if (listEl) {
    listEl.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:10px;text-align:center">点击上方「🧬 轻量聚类扫描活跃情报」自动发现并关联所有相关活跃情报。</div>`;
  }
  openModal("modal-watchlist");

  if (linkedId || (prefill && (prefill.title || (prefill.keywords && prefill.keywords.length)))) {
    runWatchlistClusterPreview(true);
  }
}

export function pinEventToWatchlist(eventId) {
  const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
  const ev = events.find((e) => e.event_id === eventId);
  if (!ev) return;
  const ent = ev.entities || {};
  const kws = [
    ...(ent.executives || []).slice(0, 2),
    ...(ent.vendors_partners || []).slice(0, 2),
    ...(ent.regulators || []).slice(0, 1),
  ].filter(Boolean);
  openWatchlistModal({ event_id: ev.event_id, title: ev.title, primary_bu: ev.primary_bu, keywords: kws });
}

export async function runWatchlistClusterPreview(autoFillKeywords = false) {
  const anchor_event_id = document.getElementById("wl-linked-event-id")?.value || null;
  const title = (document.getElementById("wl-input-title")?.value || "").trim();
  const primary_bu = document.getElementById("wl-input-bu")?.value || getDefaultBuCode();
  const kwRaw = document.getElementById("wl-input-keywords")?.value || "";
  const keywords = kwRaw.split(/[\n,，;；]+/).map((s) => s.trim()).filter(Boolean);
  if (!anchor_event_id && !title && !keywords.length) return showToast("请先输入热点主题或关键词再扫描", "error");

  const btn = document.getElementById("btn-wl-rescan");
  const listEl = document.getElementById("wl-cluster-list");
  const sumEl = document.getElementById("wl-cluster-summary");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 聚类扫描中..."; }
  if (sumEl) sumEl.textContent = "⏳ 正在对 30 日活跃情报执行轻量向量 + 实体聚类...";
  if (listEl) listEl.innerHTML = `<div style="padding:14px;text-align:center;font-size:12px;color:var(--text-muted)"><span class="spinner"></span> 正在检索同主题关联情报...</div>`;

  try {
    const res = await apiFetch("/api/watchlist/preview-cluster", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ anchor_event_id, title, primary_bu, keywords, max_matches: 15 }),
    });
    APP.wlPreviewData = res;
    APP.wlPreviewSelectedIds = new Set((res.matched_events || []).map((m) => m.event_id));
    if (autoFillKeywords && res.suggested_keywords && res.suggested_keywords.length) {
      const kwInp = document.getElementById("wl-input-keywords");
      if (kwInp) kwInp.value = res.suggested_keywords.join(", ");
    }
    renderWatchlistClusterPreview();
  } catch (err) {
    if (sumEl) sumEl.textContent = "⚠️ 轻量聚类扫描失败";
    if (listEl) listEl.innerHTML = `<div style="padding:10px;font-size:12px;color:var(--status-danger)">${esc(err.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🧬 轻量聚类扫描活跃情报"; }
  }
}

export function toggleWlPreviewEvent(eventId, checked) {
  if (checked) APP.wlPreviewSelectedIds.add(eventId);
  else APP.wlPreviewSelectedIds.delete(eventId);
  updateWlPreviewCounts();
}

export function updateWlPreviewCounts() {
  const n = APP.wlPreviewSelectedIds.size;
  const cntEl = document.getElementById("wl-cluster-selected-count");
  const footEl = document.getElementById("wl-modal-foot-hint");
  const btn = document.getElementById("btn-submit-watchlist");
  if (cntEl) cntEl.textContent = `已勾选 ${n} 条关联情报`;
  if (footEl) footEl.textContent = n > 0 ? `提交后将双向绑定 1 个热点 → ${n} 条活跃情报` : "未勾选历史情报，仅创建热点追踪规则";
  if (btn) btn.textContent = n > 0 ? `创建热点并绑定 ${n} 条情报` : "创建并加入首屏监控";
}

function renderWatchlistClusterPreview() {
  const res = APP.wlPreviewData;
  const listEl = document.getElementById("wl-cluster-list");
  const sumEl = document.getElementById("wl-cluster-summary");
  if (!res || !listEl || !sumEl) return;

  const matched = res.matched_events || [];
  const candidates = res.candidate_events || [];
  const stats = res.cluster_stats || {};
  sumEl.innerHTML = `🧬 轻量聚类命中 <strong style="color:var(--accent-brand-text)">${matched.length}</strong> 条活跃情报 · 覆盖 <strong>${stats.unique_sources_count || 0}</strong> 个独立信源${res.embedding_used ? ` <span class="badge badge-active" style="margin-left:4px">向量+实体</span>` : ""}`;

  if (!matched.length && !candidates.length) {
    listEl.innerHTML = `<div style="padding:12px;text-align:center;font-size:12px;color:var(--text-muted)">近 30 天活跃区暂未发现高相关情报，后续刷新将按关键词自动定向捕获。</div>`;
    updateWlPreviewCounts();
    return;
  }

  const renderRow = (it, isCand) => {
    const checked = APP.wlPreviewSelectedIds.has(it.event_id);
    return `
      <label class="wl-cluster-row ${it.is_anchor ? "is-anchor" : ""} ${isCand ? "is-candidate" : ""}">
        <input type="checkbox" style="margin-top:3px;accent-color:var(--accent-brand)" ${checked ? "checked" : ""} onchange="toggleWlPreviewEvent(${jsArg(it.event_id)}, this.checked)" />
        <div style="flex:1;min-width:0">
          <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-bottom:2px">
            <span class="${getBuBadgeClass(it.primary_bu)}">${esc(it.primary_bu)}</span>
            ${it.is_anchor ? `<span class="badge badge-expired">📌 主锚点</span>` : `<span class="badge ${isCand ? "badge-dim" : "badge-active"}">${isCand ? "可选候选" : "聚类命中"} ${it.similarity_pct}%</span>`}
            <span style="font-family:var(--font-mono);font-size:10.5px;color:var(--text-muted)">${esc(it.published_date)}</span>
            <span style="font-size:10.5px;color:var(--text-muted)">· ${it.sources_count || 1} 信源</span>
          </div>
          <div style="font-weight:700;line-height:1.35">${esc(it.title)}</div>
          <div style="font-size:11px;color:var(--text-muted);margin-top:2px">${esc((it.match_reasons || []).join(" · "))}</div>
        </div>
      </label>
    `;
  };

  let html = matched.map((m) => renderRow(m, false)).join("");
  if (candidates.length) {
    html += `<div style="font-size:11px;font-weight:700;color:var(--text-muted);margin:4px 2px 0">其他弱相关候选（可手动勾选）：</div>`;
    html += candidates.map((c) => renderRow(c, true)).join("");
  }
  listEl.innerHTML = html;
  updateWlPreviewCounts();
}

export async function submitNewWatchlist() {
  const title = (document.getElementById("wl-input-title")?.value || "").trim();
  if (!title) return showToast("请输入热点主题名称", "error");
  const bu = document.getElementById("wl-input-bu")?.value || getDefaultBuCode();
  const kwRaw = document.getElementById("wl-input-keywords")?.value || "";
  const keywords = kwRaw.split(/[\n,，;；]+/).map((s) => s.trim()).filter(Boolean);
  const linked_event_id = document.getElementById("wl-linked-event-id")?.value || null;
  const linked_event_ids = [...APP.wlPreviewSelectedIds];
  const btn = document.getElementById("btn-submit-watchlist");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 正在创建并回写关联..."; }

  try {
    const res = await apiFetch("/api/watchlist", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title,
        primary_bu: bu,
        keywords,
        linked_event_id,
        linked_event_ids,
        auto_cluster: linked_event_ids.length === 0,
      }),
    });
    closeModal("modal-watchlist");
    const linkedCnt = Number(res.linked_count ?? (res.item.linked_event_ids || []).length);
    if (Array.isArray(res.watchlist)) {
      applyLocalWatchlistState(res.watchlist, {
        recalledId: res.item.id,
        linkedWatchlistId: res.item.id,
        linkedEventIds: res.item.linked_event_ids || linked_event_ids,
      });
    } else {
      await APP.hooks.loadDashboard?.();
    }
    scrollWatchlistTo("front");
    showToast(`已创建热点「${res.item.title}」（共 ${linkedCnt} 条关联情报）`, "success");
  } catch (err) {
    showToast(`创建热点失败: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "创建热点并绑定关联情报"; }
  }
}

/* ======================== CUSTOM DIMENSION + PHASE 3 BACKFILL ======================== */
export function renderDimensionReclassifyPanel(preselectCode = "") {
  const host = document.getElementById("dim-reclassify-dim-chips");
  if (!host) return;
  const dims = (APP.dashboard && APP.dashboard.dimensions) || getDimensions();
  host.innerHTML = dims
    .map((d) => {
      const checked = preselectCode ? d.code === preselectCode : Boolean(d.is_custom);
      return `
        <label style="display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;border:1px solid var(--border-strong);background:var(--bg-surface);font-size:11.5px;cursor:pointer">
          <input type="checkbox" class="dim-reclassify-cb" value="${esc(d.code)}" ${checked ? "checked" : ""} style="accent-color:var(--accent-brand)" />
          <span>${esc(d.label)}</span>
          ${d.is_custom ? `<span class="badge badge-custom-dim" style="padding:0 5px">自定义</span>` : ""}
        </label>
      `;
    })
    .join("");
}

export function openDimensionModal() {
  APP.lastDimAnalysis = null;
  const out = document.getElementById("dim-analysis-output");
  if (out) out.style.display = "none";
  const dailyCb = document.getElementById("dim-input-daily-search");
  if (dailyCb) dailyCb.checked = false;
  renderDimensionReclassifyPanel(APP.lastCreatedDimCode || "");
  openModal("modal-dimension");
}

export async function analyzeDimension() {
  const label = (document.getElementById("dim-input-label")?.value || "").trim();
  if (!label) return showToast("请先输入维度中文名称", "error");
  const code = (document.getElementById("dim-input-code")?.value || "").trim();
  const description = (document.getElementById("dim-input-desc")?.value || "").trim();
  const keywords = (document.getElementById("dim-input-keywords")?.value || "").split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean);

  const btn = document.getElementById("btn-analyze-dim");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 正在测算交叉重叠率..."; }
  try {
    const res = await apiFetch("/api/dimensions/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, label, description, keywords }),
    });
    APP.lastDimAnalysis = res;
    if (!code && res.candidate && res.candidate.code) {
      const codeEl = document.getElementById("dim-input-code");
      if (codeEl) codeEl.value = res.candidate.code;
    }
    renderDimensionAnalysis(res);
  } catch (err) {
    if (!err.budgetCancelled) showToast(`测算失败: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "📊 提交前分析主题交叉重叠率"; }
  }
}

function renderDimensionAnalysis(res) {
  const box = document.getElementById("dim-analysis-output");
  if (!box) return;
  box.style.display = "block";
  const pal = getVizPalette();
  const pct = Number(res.overlap_rate || 0);
  const color = res.tier === "LOW" ? pal.success : (res.tier === "MEDIUM" ? pal.warn : pal.danger);
  const dashTotal = 251.2;
  const dashOffset = dashTotal * (1 - Math.min(100, Math.max(0, pct)) / 100);

  const barsHtml = (res.per_dimension_overlaps || [])
    .map((d) => {
      const barCol = d.overlap_pct > 60 ? pal.danger : (d.overlap_pct >= 30 ? pal.warn : pal.success);
      return `<div class="entity-bar-row"><div class="entity-bar-name" title="${esc(d.label)}">${esc(d.label)}</div><div class="entity-bar-track"><div class="entity-bar-fill" style="width:${d.overlap_pct}%;background:${barCol}"></div></div><span style="width:48px;text-align:right;font-weight:700;font-size:11.5px">${d.overlap_pct}%</span></div>`;
    })
    .join("");

  const samplesHtml = (res.overlapping_samples || []).length
    ? (res.overlapping_samples || [])
        .slice(0, 4)
        .map((s) => `<div style="font-size:11.5px;padding:4px 0;border-bottom:1px dashed var(--border-subtle)"><span class="${getBuBadgeClass(s.primary_bu)}">${esc(s.primary_bu)}</span> <span class="badge badge-dim">${esc(s.existing_dimension_label)}</span> <strong>${esc(s.title)}</strong> (${esc(s.published_date)})</div>`)
        .join("")
    : `<div style="font-size:11.5px;color:var(--text-muted)">近 30 天样本中未发现明显交叉条目。</div>`;

  const sug = res.rewrite_suggestion || {};
  box.innerHTML = `
    <div class="overlap-top-grid">
      <div style="text-align:center">
        <svg viewBox="0 0 100 100" width="110" height="110">
          <circle cx="50" cy="50" r="40" fill="none" stroke="${pal.grid}" stroke-width="10"></circle>
          <circle cx="50" cy="50" r="40" fill="none" stroke="${color}" stroke-width="10" stroke-dasharray="${dashTotal}" stroke-dashoffset="${dashOffset}" stroke-linecap="round" transform="rotate(-90 50 50)"></circle>
          <text x="50" y="53" text-anchor="middle" font-size="20" font-weight="800" fill="${color}">${pct}%</text>
          <text x="50" y="69" text-anchor="middle" font-size="9" fill="${pal.label}">交叉重叠率</text>
        </svg>
      </div>
      <div>
        <div style="font-weight:800;font-size:13.5px;color:${color};margin-bottom:4px">${esc(res.recommendation_text)}</div>
        <div style="font-size:11.5px;color:var(--text-muted);margin-bottom:8px">已匹配近 30 天样本: ${res.matched_30d_sample_count || 0} 条 · 引擎: ${res.embedding_used ? "Embedding + 样本联合测算" : "关键词 + 样本测算"}</div>
        ${barsHtml}
      </div>
    </div>
    <div style="margin-top:12px"><div class="filter-label">交叉重叠历史样本</div>${samplesHtml}</div>
    <div style="margin-top:12px;padding:11px 13px;background:var(--bg-surface);border:1px solid var(--accent-brand-border);border-radius:8px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
        <strong style="font-size:12.5px;color:var(--accent-brand-text-deep)">✨ 边界改写建议</strong>
        <button class="btn btn-xs btn-orange" onclick="adoptSuggestionAndRetest()">✨ 一键采纳建议并重测</button>
      </div>
      <div style="font-size:12px"><strong>建议名称：</strong>${esc(sug.suggested_label || "")}</div>
      <div style="font-size:12px;margin-top:3px"><strong>建议说明：</strong>${esc(sug.suggested_description || "")}</div>
      <div style="font-size:12px;margin-top:3px"><strong>建议关键词：</strong>${esc((sug.suggested_keywords || []).join(", "))}</div>
      <div style="font-size:11.5px;color:var(--text-muted);margin-top:4px">${esc(sug.rationale || "")}</div>
    </div>
  `;
}

export function adoptSuggestionAndRetest() {
  const sug = APP.lastDimAnalysis && APP.lastDimAnalysis.rewrite_suggestion;
  if (!sug) return;
  const setVal = (id, v) => { const el = document.getElementById(id); if (el && v) el.value = v; };
  setVal("dim-input-label", sug.suggested_label);
  setVal("dim-input-desc", sug.suggested_description);
  if (sug.suggested_keywords && sug.suggested_keywords.length) {
    setVal("dim-input-keywords", sug.suggested_keywords.join(", "));
  }
  analyzeDimension();
}

export async function saveNewDimension() {
  const label = (document.getElementById("dim-input-label")?.value || "").trim();
  const code = (document.getElementById("dim-input-code")?.value || "").trim() || label;
  const description = (document.getElementById("dim-input-desc")?.value || "").trim();
  const keywords = (document.getElementById("dim-input-keywords")?.value || "").split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean);
  const daily_search_enabled = Boolean(document.getElementById("dim-input-daily-search")?.checked);
  if (!label) return showToast("请填写维度名称", "error");

  const btn = document.getElementById("btn-save-dim");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 正在保存维度..."; }
  try {
    const res = await apiFetch("/api/dimensions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, label, description, keywords, daily_search_enabled }),
    });
    APP.lastCreatedDimCode = (res.dimension && res.dimension.code) || "";
    if (APP.dashboard && Array.isArray(res.dimensions)) {
      APP.dashboard.dimensions = res.dimensions;
      setDimensions(res.dimensions);
      renderDimensionFilters();
      APP.hooks.renderClusterView?.();
    } else {
      await APP.hooks.loadDashboard?.();
    }
    renderDimensionReclassifyPanel(APP.lastCreatedDimCode);
    showToast(`已新增自定义维度「${res.dimension.label}」，可直接点击下方「存量历史一键无损回填」对近 N 月存量自动补打标`, "success");
  } catch (err) {
    showToast(`保存维度失败: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "✅ 确认保存维度"; }
  }
}

export async function triggerDimensionReclassify() {
  const months = Number(document.getElementById("dim-reclassify-months")?.value || 3);
  const dryRun = Boolean(document.getElementById("dim-reclassify-dryrun")?.checked);
  const selectedCodes = [...document.querySelectorAll(".dim-reclassify-cb:checked")]
    .map((el) => el.value)
    .filter(Boolean);

  const btn = document.getElementById("btn-dim-reclassify");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 提交存量回填任务..."; }

  try {
    const job = await apiFetch("/api/dimensions/reclassify/async", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        months,
        dimension_codes: selectedCodes,
        dry_run: dryRun,
      }),
    });
    closeModal("modal-dimension");
    const scopeTxt = selectedCodes.length ? selectedCodes.join(", ") : "全部活跃维度";
    showToast(`已启动零重抓存量维度回填（${scopeTxt} · 近 ${months} 月），进度可在左下角任务托盘跨页追踪`, "info");
    registerAsyncJob(job, {
      onComplete: async (done) => {
        const r = done.result || {};
        showToast(
          `存量维度回填完成：扫描 ${r.total_events_scanned ?? 0} 条，候选 ${r.stage1_candidate_count ?? 0} 条，${r.dry_run ? "预检命中" : "无损更新"} ${r.updated_count ?? 0} 条`,
          "success"
        );
        if (!r.dry_run) await APP.hooks.loadDashboard?.({ silent: true, preserveViewState: true });
      },
      onError: (fail) => showToast(`存量维度回填失败: ${fail.error || "未知错误"}`, "error"),
    });
  } catch (err) {
    if (!err.budgetCancelled) showToast(`启动存量维度回填失败: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🚀 存量历史一键无损回填"; }
  }
}
