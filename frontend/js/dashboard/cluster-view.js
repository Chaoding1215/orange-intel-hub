/**
 * Secondary Clustering View:
 * - UMAP 2D Interactive Bubble SVG (themed via .viz-canvas-scope tokens)
 * - Phase 3 Dimension-Guided Lens (`dimension_lens_alpha`, 0.00..0.25) & Force Refresh
 * - Steady-Cluster Zero-Cost Cache Reuse Indicators (`reused_cluster_insights_count`)
 * - Dynamic BU x Active Dimensions Heatmap (100% driven by taxonomy-store.js)
 * - Top Entities Bar Chart
 */

import { apiFetch, esc, jsArg, showToast } from "../core/api.js";
import { registerAsyncJob } from "../core/job-dock.js";
import {
  getBuBadgeClass,
  getBuCodes,
  getBuLabel,
  getDefaultBuCode,
  getDimensionLabel,
  getDimensions,
} from "../core/taxonomy-store.js";
import { APP, getVizPalette, savePrefs } from "./state.js";
import { exportBriefByIds } from "./feed-cards.js";
import { renderBuTabs, renderDimensionFilters, resetLiveFilters } from "./feed-filters.js";
import { openWatchlistModal } from "./modals.js";

export function onDimensionLensChange(val) {
  const num = Math.max(0, Math.min(0.25, Number(val) || 0));
  APP.dimensionLensAlpha = Number(num.toFixed(2));
  const out = document.getElementById("cluster-lens-alpha-val");
  if (out) out.textContent = APP.dimensionLensAlpha.toFixed(2);
  savePrefs();
}

export async function triggerClustering() {
  const btn = document.getElementById("btn-run-cluster");
  const months = Number(document.getElementById("cluster-months")?.value || 3);
  const lensEl = document.getElementById("cluster-lens-alpha");
  const alpha = lensEl ? Math.max(0, Math.min(0.25, Number(lensEl.value) || 0)) : APP.dimensionLensAlpha;
  const forceRefresh = Boolean(document.getElementById("cluster-force-refresh")?.checked);

  if (btn) { btn.disabled = true; btn.textContent = "⏳ 后台聚类运行中..."; }
  try {
    const job = await apiFetch("/api/analytics/cluster/async", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        months,
        use_llm_insights: true,
        force_refresh: forceRefresh,
        dimension_lens_alpha: Number(alpha.toFixed(2)),
      }),
    });
    const lensHint = alpha > 0 ? ` · 维度透镜 α=${alpha.toFixed(2)}` : "";
    showToast(`已启动近 ${months} 个月二次聚类后台任务${lensHint}，切换页面不中断`, "info");
    registerAsyncJob(job, {
      onComplete: (done) => {
        const res = done.result;
        if (btn) { btn.disabled = false; btn.textContent = "🧬 重新运行二次聚类"; }
        if (res && APP.dashboard) {
          APP.dashboard.clusters_summary = res;
          APP.selectedClusterId = res.clusters && res.clusters[0] ? res.clusters[0].cluster_id : null;
          APP.hooks.renderHeaderAndKpis?.();
          renderClusterView();
          const reused = Number(res.reused_cluster_insights_count || 0);
          showToast(
            `二次聚类完成：${res.total_events} 条聚为 ${res.cluster_count} 簇${reused > 0 ? `（♻️ 稳态簇零成本复用 ${reused} 个）` : ""}`,
            "success"
          );
        }
      },
      onError: (fail) => {
        if (btn) { btn.disabled = false; btn.textContent = "🧬 重新运行二次聚类"; }
        showToast(`二次聚类失败: ${fail.error || "未知错误"}`, "error");
      },
    });
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = "🧬 重新运行二次聚类"; }
    if (!err.budgetCancelled) showToast(`启动二次聚类失败: ${err.message}`, "error");
  }
}

export function toggleHideClusterNoise(checked) {
  APP.hideClusterNoise = Boolean(checked);
  savePrefs();
  renderClusterView();
}

export function zoomUmap(factor) {
  APP.umapZoom = Math.max(0.75, Math.min(2.6, Number((APP.umapZoom * factor).toFixed(2))));
  renderClusterView();
}

export function resetUmapZoom() {
  APP.umapZoom = 1;
  renderClusterView();
}

export function onUmapBubbleClick(eventId, clusterId) {
  if (APP.selectedClusterId === clusterId && eventId) APP.hooks.openAuditDrawer?.(eventId);
  else selectCluster(clusterId);
}

export function getSelectedClusterObj() {
  const clusters = (APP.dashboard && APP.dashboard.clusters_summary && APP.dashboard.clusters_summary.clusters) || [];
  return clusters.find((c) => c.cluster_id === APP.selectedClusterId) || clusters[0] || null;
}

export function exportCurrentClusterBrief() {
  const target = getSelectedClusterObj();
  if (!target || !(target.timeline || []).length) return showToast("当前专题簇暂无可导出事件", "error");
  const ids = target.timeline.map((t) => t.event_id).filter(Boolean);
  exportBriefByIds(ids, `Orange 专题聚类简报：${target.cluster_name}`);
}

export function trackCurrentCluster() {
  const target = getSelectedClusterObj();
  if (!target) return;
  const primaryBu = (target.bus && target.bus[0]) || getDefaultBuCode();
  const kws = [target.cluster_name, ...(target.next_month_kpis || []).slice(0, 2)].filter(Boolean);
  openWatchlistModal({ title: target.cluster_name, primary_bu: primaryBu, keywords: kws });
}

export function renderClusterView() {
  const data = (APP.dashboard && APP.dashboard.clusters_summary) || {};
  const allClusters = data.clusters || [];
  const allPoints = data.points || [];
  const clusters = APP.hideClusterNoise ? allClusters.filter((c) => Number(c.cluster_id) >= 0) : allClusters;
  const points = APP.hideClusterNoise ? allPoints.filter((p) => Number(p.cluster_id) >= 0) : allPoints;

  const algoEl = document.getElementById("cluster-algo-badge");
  const metaEl = document.getElementById("cluster-meta-badge");
  const reuseEl = document.getElementById("cluster-reuse-badge");
  if (algoEl) algoEl.textContent = `算法: ${data.algorithm || "未运行"}`;
  if (metaEl) metaEl.textContent = `样本: ${data.total_events || 0} · 专题簇: ${data.cluster_count || 0}`;
  if (reuseEl) {
    const reused = Number(data.reused_cluster_insights_count || 0);
    const alphaUsed = Number(data.dimension_lens_alpha || 0);
    const badges = [];
    if (reused > 0) badges.push(`♻️ 稳态簇零成本复用 ${reused} 个`);
    if (alphaUsed > 0) badges.push(`🔭 维度透镜 α=${alphaUsed.toFixed(2)}`);
    if (badges.length) {
      reuseEl.style.display = "inline-flex";
      reuseEl.textContent = badges.join(" · ");
    } else {
      reuseEl.style.display = "none";
    }
  }

  const lensEl = document.getElementById("cluster-lens-alpha");
  const lensVal = document.getElementById("cluster-lens-alpha-val");
  if (lensEl && lensVal) {
    lensEl.value = String(APP.dimensionLensAlpha);
    lensVal.textContent = Number(APP.dimensionLensAlpha || 0).toFixed(2);
  }

  if ((APP.selectedClusterId === null || !clusters.some((c) => c.cluster_id === APP.selectedClusterId)) && clusters.length > 0) {
    APP.selectedClusterId = clusters[0].cluster_id;
  }

  renderUmapSvg(points, clusters, allPoints);
  renderClusterDetail(clusters);
  renderBuDimHeatmap(data.bu_dimension_matrix || {});
  renderTopEntities(data.top_entities || {});
}

function renderUmapSvg(points, clusters, allPointsRef = null) {
  const svg = document.getElementById("umap-svg");
  const pills = document.getElementById("cluster-pills");
  if (!svg || !pills) return;
  const pal = getVizPalette();
  const W = 640;
  const H = 390;
  const PAD_X = 96;
  const PAD_Y = 56;

  if (!points.length) {
    svg.innerHTML = `<text x="320" y="195" text-anchor="middle" fill="${pal.label}" font-size="13">暂无聚类坐标数据，请点击右上角「🧬 重新运行二次聚类」或取消勾选隐藏噪点</text>`;
    pills.innerHTML = "";
    return;
  }

  const fullPts = allPointsRef || points;
  const xs = points.map((p) => Number(p.x || 0));
  const ys = points.map((p) => Number(p.y || 0));
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  const spanX = maxX - minX || 1;
  const spanY = maxY - minY || 1;
  const sx = (x) => PAD_X + ((x - minX) / spanX) * (W - PAD_X * 2);
  const sy = (y) => H - PAD_Y - ((y - minY) / spanY) * (H - PAD_Y * 2);

  let content = "";
  for (let i = 1; i <= 4; i += 1) {
    const gx = PAD_X + ((W - PAD_X * 2) * i) / 5;
    const gy = PAD_Y + ((H - PAD_Y * 2) * i) / 5;
    content += `<line x1="${gx}" y1="${PAD_Y - 14}" x2="${gx}" y2="${H - PAD_Y + 14}" stroke="${pal.grid}" stroke-dasharray="3 4" />`;
    content += `<line x1="${PAD_X - 18}" y1="${gy}" x2="${W - PAD_X + 18}" y2="${gy}" stroke="${pal.grid}" stroke-dasharray="3 4" />`;
  }

  const clusterMeta = clusters.map((c, idx) => {
    const col = c.cluster_id < 0 ? pal.noise : pal.series[idx % pal.series.length];
    const cx = sx(c.centroid.x);
    const cy = sy(c.centroid.y);
    const r = Math.min(64, 22 + c.size * 4.5);
    return { c, col, cx, cy, r, lx: Math.max(88, Math.min(W - 88, cx)), ly: Math.max(22, cy - r - 6) };
  });

  const sortedLabels = [...clusterMeta].sort((a, b) => a.ly - b.ly);
  for (let pass = 0; pass < 4; pass += 1) {
    for (let i = 1; i < sortedLabels.length; i += 1) {
      const prev = sortedLabels[i - 1];
      const curr = sortedLabels[i];
      if (Math.abs(curr.lx - prev.lx) < 128 && curr.ly - prev.ly < 18) {
        curr.ly = Math.min(H - 14, prev.ly + 18);
      }
    }
  }

  clusterMeta.forEach(({ c, col, cx, cy, r, lx, ly }) => {
    const isSel = c.cluster_id === APP.selectedClusterId;
    const shortName = c.cluster_name.length > 16 ? `${c.cluster_name.slice(0, 15)}…` : c.cluster_name;
    const labelStr = `${shortName} (${c.size})`;
    const boxW = Math.max(120, Math.min(204, labelStr.length * 8.2 + 20));
    const clampedLx = Math.max(boxW / 2 + 6, Math.min(W - boxW / 2 - 6, lx));
    content += `
      <g style="cursor:pointer" onclick="selectCluster(${c.cluster_id})">
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="${col}" fill-opacity="${isSel ? 0.16 : 0.08}" stroke="${col}" stroke-width="${isSel ? 2.2 : 1.1}" stroke-dasharray="${isSel ? "" : "4 3"}"></circle>
        <rect x="${(clampedLx - boxW / 2).toFixed(1)}" y="${ly - 12}" width="${boxW.toFixed(1)}" height="17" rx="4" fill="${pal.surface}" fill-opacity="0.92" stroke="${isSel ? col : pal.border}" stroke-width="${isSel ? 1.2 : 0.8}" />
        <text x="${clampedLx.toFixed(1)}" y="${ly}" text-anchor="middle" font-size="10.5" font-weight="700" fill="${isSel ? pal.textPrimary : pal.textSecondary}">${esc(labelStr)}</text>
      </g>
    `;
  });

  const colorByCid = {};
  clusters.forEach((c, idx) => {
    colorByCid[c.cluster_id] = c.cluster_id < 0 ? pal.noise : pal.series[idx % pal.series.length];
  });

  points.forEach((pt) => {
    const origIdx = fullPts.indexOf(pt);
    const cx = sx(pt.x);
    const cy = sy(pt.y);
    const col = colorByCid[pt.cluster_id] || pal.barAccent;
    const r = 5.5 + Number(pt.importance || 3) * 1.6;
    const isSel = pt.cluster_id === APP.selectedClusterId;
    content += `
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="${col}" fill-opacity="${isSel ? 0.94 : 0.62}"
        stroke="${pal.surface}" stroke-width="1.8" style="cursor:pointer"
        data-pt-idx="${origIdx}"
        onmouseenter="showUmapTooltip(event, ${origIdx})"
        onmouseleave="hideUmapTooltip()"
        onclick="onUmapBubbleClick(${jsArg(pt.event_id)}, ${pt.cluster_id})"
        ondblclick="openAuditDrawer(${jsArg(pt.event_id)})"></circle>
    `;
  });

  const z = APP.umapZoom || 1;
  const tx = (W / 2) * (1 - z);
  const ty = (H / 2) * (1 - z);
  svg.innerHTML = `<g id="umap-viewport-g" transform="translate(${tx.toFixed(1)}, ${ty.toFixed(1)}) scale(${z})">${content}</g>`;

  pills.innerHTML = clusters
    .map((c, idx) => {
      const col = c.cluster_id < 0 ? pal.noise : pal.series[idx % pal.series.length];
      return `
        <button class="cluster-pill ${c.cluster_id === APP.selectedClusterId ? "active" : ""}" onclick="selectCluster(${c.cluster_id})">
          <span style="width:9px;height:9px;border-radius:50%;background:${col};display:inline-block"></span>
          <span>${esc(c.cluster_name)} (${c.size})${c.insight_reused ? " ♻️" : ""}</span>
        </button>
      `;
    })
    .join("");
}

export function showUmapTooltip(evt, ptIdx) {
  const points = (APP.dashboard?.clusters_summary?.points) || [];
  const pt = points[ptIdx];
  const tip = document.getElementById("umap-tooltip");
  const wrap = document.getElementById("umap-svg-wrap")?.getBoundingClientRect();
  if (!pt || !tip || !wrap) return;
  tip.innerHTML = `
    <div style="font-weight:700;margin-bottom:2px">${esc(pt.title)}</div>
    <div style="color:var(--text-on-dark-soft);font-size:11px">${esc(pt.published_date)} · ${esc(pt.primary_bu)} · ★${pt.importance}</div>
    <div style="color:var(--accent-brand-tint);font-size:10.5px;margin-top:2px">双击打开事件审计抽屉</div>
  `;
  tip.style.display = "block";
  tip.style.left = `${Math.min(wrap.width - 250, Math.max(8, evt.clientX - wrap.left + 12))}px`;
  tip.style.top = `${Math.max(8, evt.clientY - wrap.top - 64)}px`;
}

export function hideUmapTooltip() {
  const tip = document.getElementById("umap-tooltip");
  if (tip) tip.style.display = "none";
}

export function selectCluster(cid) {
  APP.selectedClusterId = cid;
  renderClusterView();
}

function renderClusterDetail(clusters) {
  const target = clusters.find((c) => c.cluster_id === APP.selectedClusterId) || clusters[0];
  const body = document.getElementById("cluster-detail-body");
  const titleEl = document.getElementById("cluster-detail-title");
  const sizeEl = document.getElementById("cluster-detail-size");
  const btnExp = document.getElementById("btn-cluster-export");
  const btnTrk = document.getElementById("btn-cluster-track");
  if (!body) return;

  if (!target) {
    if (titleEl) titleEl.textContent = "专题簇跨板块演进时间轴";
    if (sizeEl) sizeEl.textContent = "暂无数据";
    if (btnExp) btnExp.style.display = "none";
    if (btnTrk) btnTrk.style.display = "none";
    body.innerHTML = `<div class="empty-state" style="padding:28px 16px">点击「重新运行二次聚类」生成专题簇洞察。</div>`;
    return;
  }

  if (titleEl) titleEl.textContent = target.cluster_name;
  if (sizeEl) sizeEl.textContent = `${target.size} 条事件 · 均星 ★${target.avg_importance}`;
  if (btnExp) btnExp.style.display = "inline-flex";
  if (btnTrk) btnTrk.style.display = "inline-flex";

  body.innerHTML = `
    <div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:8px">
      ${(target.bus || []).map((b) => `<span class="${getBuBadgeClass(b)}">${esc(b)}</span>`).join("")}
      ${(target.dimensions || []).map((d) => `<span class="badge badge-dim badge-clickable" onclick="filterByDimension(${jsArg(d)})">${esc(getDimensionLabel(d))}</span>`).join("")}
      ${target.date_range && target.date_range.length ? `<span class="badge badge-watching">${esc(target.date_range.join(" → "))}</span>` : ""}
      ${target.insight_reused ? `<span class="cluster-reuse-badge" title="与上一版簇成员 Jaccard ≥ 0.90，直接零成本复用洞察">♻️ 稳态簇零成本复用</span>` : ""}
    </div>
    <div class="insight-box insight-significance" style="margin-bottom:10px">
      <div class="insight-title">跨板块演进洞察</div>
      <div>${esc(target.evolution_insight || "")}</div>
    </div>
    <div style="margin-bottom:12px">
      <div class="filter-label">下月重点跟踪指标</div>
      <ul class="summary-bullets">${(target.next_month_kpis || []).map((k) => `<li>${esc(k)}</li>`).join("")}</ul>
    </div>
    <div class="filter-label">事件演进时间轴</div>
    <div style="max-height:210px;overflow-y:auto;display:flex;flex-direction:column;gap:6px">
      ${(target.timeline || []).map((t) => `
        <div style="padding:7px 9px;background:var(--bg-elevated);border:1px solid var(--border-subtle);border-radius:6px;display:flex;align-items:center;justify-content:space-between;gap:8px">
          <div>
            <span style="font-family:var(--font-mono);font-size:11px;color:var(--accent-brand-text);font-weight:700">${esc(t.published_date)}</span>
            <span class="${getBuBadgeClass(t.primary_bu)}" style="margin:0 5px">${esc(t.primary_bu)}</span>
            <button type="button" style="background:none;border:none;padding:0;font-weight:700;color:var(--text-primary);cursor:pointer;text-align:left" onclick="openAuditDrawer(${jsArg(t.event_id)})">${esc(t.title)}</button>
          </div>
          <span class="stars" style="font-size:11px;white-space:nowrap">★${t.importance}</span>
        </div>
      `).join("")}
    </div>
  `;
}

function renderBuDimHeatmap(matrix) {
  const dims = (APP.dashboard && APP.dashboard.dimensions) || getDimensions();
  const bus = getBuCodes(false);
  const container = document.getElementById("bu-dim-heatmap");
  if (!container) return;

  let mat = matrix;
  if (!Object.keys(mat || {}).length) {
    mat = {};
    const events = (APP.dashboard && APP.dashboard.active_30d && APP.dashboard.active_30d.events) || [];
    for (const b of bus) {
      mat[b] = {};
      for (const d of dims) mat[b][d.code] = 0;
    }
    const defBu = getDefaultBuCode();
    events.forEach((ev) => {
      const b = ev.primary_bu || defBu;
      if (!mat[b]) mat[b] = {};
      (ev.dimensions || []).forEach((dc) => { mat[b][dc] = (mat[b][dc] || 0) + 1; });
    });
  }

  let maxVal = 1;
  bus.forEach((b) => dims.forEach((d) => { maxVal = Math.max(maxVal, (mat[b] && mat[b][d.code]) || 0); }));

  container.innerHTML = `
    <table class="heatmap-table">
      <thead>
        <tr>
          <th>板块 \\ 维度</th>
          ${dims.map((d) => `<th title="${esc(d.description || d.label)}">${esc(d.label.slice(0, 8))}${d.is_custom ? " ★" : ""}</th>`).join("")}
        </tr>
      </thead>
      <tbody>
        ${bus.map((b) => `
          <tr>
            <td><span class="${getBuBadgeClass(b)}">${esc(b)}</span> <span style="font-size:11px;color:var(--text-muted)">${esc(getBuLabel(b))}</span></td>
            ${dims.map((d) => {
              const val = (mat[b] && mat[b][d.code]) || 0;
              const ratio = val / maxVal;
              const bg = val === 0 ? "var(--bg-elevated)" : `rgba(255, 121, 0, ${(0.18 + ratio * 0.75).toFixed(2)})`;
              const fg = ratio > 0.55 ? "var(--text-on-brand)" : (val === 0 ? "var(--text-muted)" : "var(--accent-brand-ink)");
              return `<td class="heatmap-cell" style="background:${bg};color:${fg}" onclick="jumpFromHeatmap(${jsArg(b)}, ${jsArg(d.code)})">${val}</td>`;
            }).join("")}
          </tr>
        `).join("")}
      </tbody>
    </table>
  `;
}

export function jumpFromHeatmap(bu, dimCode) {
  APP.hooks.switchView?.("live");
  resetLiveFilters(false);
  APP.selectedBU = bu;
  APP.selectedDims.add(dimCode);
  renderBuTabs();
  renderDimensionFilters();
  APP.hooks.renderLiveFeed?.();
}

function renderTopEntities(top) {
  const pal = getVizPalette();
  const groups = [
    { title: "核心高管 (Executives)", items: top.executives || [], color: pal.barAccent },
    { title: "供应商与生态伙伴 (Vendors & Partners)", items: top.vendors_partners || [], color: pal.info },
    { title: "监管机构 (Regulators)", items: top.regulators || [], color: pal.success },
  ];
  const container = document.getElementById("top-entities-panel");
  if (!container) return;
  container.innerHTML = groups
    .map((g) => {
      const maxC = g.items.length ? Math.max(...g.items.map((x) => x.count)) : 1;
      const rows = g.items.length
        ? g.items.slice(0, 5).map((it) => `
            <div class="entity-bar-row clickable" onclick="filterByEntity(${jsArg(it.name)})" title="点击筛选「${esc(it.name)}」">
              <div class="entity-bar-name">${esc(it.name)}</div>
              <div class="entity-bar-track"><div class="entity-bar-fill" style="width:${Math.round((it.count / maxC) * 100)}%;background:${g.color}"></div></div>
              <span style="width:26px;text-align:right;font-weight:700">${it.count}</span>
            </div>
          `).join("")
        : `<div style="font-size:11.5px;color:var(--text-muted);margin-bottom:8px">暂无统计数据</div>`;
      return `<div style="margin-bottom:12px"><div class="filter-label">${g.title}</div>${rows}</div>`;
    })
    .join("");
}
