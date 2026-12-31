/**
 * Analysis Subpage Renderer: News body, Multi-source Compare Graph / List,
 * Single-source breakdown, Collapsible Consensus sources, Discrepancy box,
 * and Strategic Outlook footer. Zero bare Hex literals; uses CSS tokens.
 */

import { esc, safeHttpUrl } from "../core/api.js";
import { getChannelLabel } from "../core/taxonomy-store.js";
import { buildDrilldownUrl } from "../core/workbench-shell.js";

const BRANCH_COLOR_VARS = [
  "var(--viz-series-1)",
  "var(--viz-series-2)",
  "var(--viz-series-3)",
  "var(--viz-series-4)",
  "var(--viz-series-7)",
];

export const CONSENSUS_COLLAPSE_THRESHOLD = 4;
export const CONSENSUS_VISIBLE_PREVIEW = 3;

export function shortSourceAttribution(ev, sourcesList) {
  const primary = (sourcesList && sourcesList[0]) || {};
  const raw = String(primary.source_name || (ev && ev.source_name) || "").trim();
  const low = raw.toLowerCase();
  if (!raw) return "Orange";
  if (low.includes("cyberdefense")) return "Orange Cyberdefense";
  if (low.includes("orange-business") || low === "obs") return "Orange Business";
  if (low.includes("newsroom.orange") || low.includes("orange.com") || low.startsWith("orange ")) return "Orange";
  if (low.includes("arcep")) return "ARCEP";
  if (low.includes("cnmc")) return "CNMC";
  if (low.includes("reuters")) return "Reuters";
  if (low.includes("bloomberg")) return "Bloomberg";
  if (low.includes("expansion")) return "Expansion";
  if (low.includes("mobileworldlive")) return "Mobile World Live";
  if (raw.includes(".") && !raw.includes(" ")) {
    const base = raw.replace(/^www\./i, "").split(".")[0];
    return base.charAt(0).toUpperCase() + base.slice(1);
  }
  return raw;
}

export function resolveHeadlineQuote(ev, analysis, sourcesList) {
  const news = (analysis && analysis.news) || null;
  if (news && news.source_quote && String(news.source_quote).trim()) {
    return String(news.source_quote).trim();
  }
  const primary = (sourcesList && sourcesList[0]) || {};
  const raw = String(
    (ev && ev.evidence_quote) ||
      primary.evidence_quote ||
      (ev && ev.title_original) ||
      primary.title ||
      ""
  )
    .replace(/\s+/g, " ")
    .trim()
    .replace(/^["'“”‘’]+|["'“”‘’]+$/g, "");
  if (!raw) return "";
  if (/\s[–—-]\s[^–—-]{2,40}$/.test(raw)) return raw;
  const attr = shortSourceAttribution(ev, sourcesList);
  return attr ? `${raw.replace(/[.。]+$/, "")} – ${attr}` : raw;
}

export function clientFallbackPhrases(rawText, fallbackKw) {
  const cleaned = String(rawText || "").trim();
  if (!cleaned) return [];
  const clauses = cleaned
    .split(/[。！？；;\n，,]+/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 4);
  const list = (clauses.length ? clauses : [cleaned]).slice(0, 3);
  return list.map((c, idx) => {
    const m = c.match(/^([^：:]{2,7})[：:]\s*(.+)$/);
    if (m) return { keyword: m[1].trim(), note: m[2].trim().slice(0, 22) };
    const shortNote = c.length > 22 ? `${c.slice(0, 21)}…` : c;
    return { keyword: idx === 0 ? fallbackKw : `要点${idx + 1}`, note: shortNote };
  });
}

export function renderOutlookPhraseList(phrases, fallbackText, fallbackKw) {
  const items = Array.isArray(phrases) && phrases.length
    ? phrases
    : clientFallbackPhrases(fallbackText, fallbackKw);
  if (!items.length) return `<div style="color:var(--text-muted)">—</div>`;
  return `
    <ul class="outlook-phrase-list">
      ${items
        .map(
          (it) => `
            <li class="outlook-phrase-item">
              <span class="outlook-kw-pill">${esc(it.keyword || fallbackKw)}</span>
              ${it.note ? `<span class="outlook-kw-note">${esc(it.note)}</span>` : ""}
            </li>
          `
        )
        .join("")}
    </ul>
  `;
}

export function buildBranchConnectorSvg(branchCount) {
  const n = Math.max(1, Math.min(5, Number(branchCount) || 1));
  if (n === 1) {
    return `
      <svg class="graph-connector-svg-wrap" viewBox="0 0 1000 54" preserveAspectRatio="none" aria-hidden="true">
        <line x1="500" y1="0" x2="500" y2="54" stroke="var(--border-strong)" stroke-width="2.2" stroke-dasharray="4 3" />
        <circle cx="500" cy="4" r="4" fill="var(--status-success)" />
        <circle cx="500" cy="50" r="4" fill="${BRANCH_COLOR_VARS[0]}" />
      </svg>
    `;
  }
  const paths = [];
  for (let i = 0; i < n; i += 1) {
    const targetX = Math.round(((i + 0.5) / n) * 1000);
    const color = BRANCH_COLOR_VARS[i % BRANCH_COLOR_VARS.length];
    paths.push(
      `<path d="M 500 2 C 500 30, ${targetX} 24, ${targetX} 52" fill="none" stroke="${color}" stroke-opacity="0.58" stroke-width="2.4" />`,
      `<circle cx="${targetX}" cy="50" r="4" fill="${color}" />`
    );
  }
  return `
    <svg class="graph-connector-svg-wrap" viewBox="0 0 1000 54" preserveAspectRatio="none" aria-hidden="true">
      ${paths.join("")}
      <circle cx="500" cy="4" r="4.5" fill="var(--status-success)" />
    </svg>
  `;
}

export function renderNewsBody(ev, analysis, loadingNews = false) {
  const news = (analysis && analysis.news) || null;
  const lead =
    (news && news.lead_summary) ||
    ev.summary ||
    (ev.summary_points && ev.summary_points[0]) ||
    ev.title ||
    "";
  const bullets =
    news && Array.isArray(news.bullets) && news.bullets.length
      ? news.bullets
      : (ev.summary_points || []).map((p) => {
          const m = String(p).match(/^([^：:，,。]{2,10})[：:]\s*(.+)$/);
          return m ? { phrase: m[1].trim(), detail: m[2].trim() } : { phrase: "", detail: String(p) };
        });

  if (!lead && !bullets.length && loadingNews) {
    return `<div class="loading-inline"><span class="spinner"></span> 正在根据信源内容动态提炼新闻要点...</div>`;
  }

  const bulletsHtml = bullets
    .map((b) => {
      const phrase = String(b.phrase || "").trim().replace(/[：:]$/, "");
      const detail = String(b.detail || "").trim();
      return `<li>${phrase ? `<span class="news-bullet-phrase">${esc(phrase)}：</span>` : ""}${esc(detail)}</li>`;
    })
    .join("");

  const refiningBanner =
    loadingNews && !news
      ? `<div style="display:inline-flex;align-items:center;gap:6px;font-size:11.5px;color:var(--accent-brand-text);background:var(--accent-brand-soft);border:1px solid var(--accent-brand-border);padding:3px 10px;border-radius:999px;margin-bottom:10px"><span class="spinner" style="width:12px;height:12px;border-width:2px"></span> 已优先展示本地情报摘要，正在后台动态精炼要点...</div>`
      : "";

  return `
    <section aria-label="新闻摘要与要点">
      ${refiningBanner}
      <div class="ed-section-eyebrow">摘要</div>
      <p class="news-lead-summary">${esc(lead)}</p>
      ${bulletsHtml ? `<ul class="news-bullet-list">${bulletsHtml}</ul>` : ""}
    </section>
  `;
}

export function renderBranchCardsHtml(ev, branches) {
  return branches
    .map((br, idx) => {
      const color = BRANCH_COLOR_VARS[idx % BRANCH_COLOR_VARS.length];
      const safeUrl = safeHttpUrl(br.original_url);
      const linkHtml = safeUrl
        ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" style="font-size:12px;color:${color};font-weight:700">原文 ↗</a>`
        : "";
      const ptsHtml = (br.unique_points || [])
        .map((pt) => {
          const tagText = String(pt.tag || "独家细节");
          const tagCls =
            tagText.includes("口径") || tagText.includes("分歧")
              ? "tag-conflict"
              : tagText.includes("数据")
                ? "tag-data"
                : "";
          return `
            <li class="branch-point">
              <span class="diff-tag ${tagCls}">${esc(tagText)}</span>
              <strong style="color:var(--text-primary)">${esc(pt.phrase || "增量要点")}：</strong>
              <span>${esc(pt.detail || "")}</span>
            </li>
          `;
        })
        .join("");

      return `
        <div class="branch-card" style="--branch-color:${color}">
          <div class="branch-head">
            <div>
              <div class="branch-src-name">
                <span class="branch-dot"></span>
                <span>${esc(br.source_name || `信源 ${idx + 1}`)}</span>
              </div>
              <div class="branch-src-meta">
                ${esc(getChannelLabel(br.source_channel))}${br.published_at ? ` · ${esc(String(br.published_at).slice(0, 10))}` : ""}
              </div>
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
              ${linkHtml}
              ${br.source_id ? `<a class="ed-tool-chip" style="padding:2px 7px;font-size:11px" href="${esc(buildDrilldownUrl(ev.event_id, br.source_id))}" onclick="prepareCrossPageNav()">🔬 钻取</a>` : ""}
            </div>
          </div>
          <ul class="branch-points-list">${ptsHtml || `<li class="branch-point" style="color:var(--text-muted)">该信源以印证核心事实为主</li>`}</ul>
        </div>
      `;
    })
    .join("");
}

export function renderDiscrepancyBoxHtml(discrepancies) {
  if (!discrepancies || !discrepancies.length) return "";
  return `
    <div class="discrepancy-box">
      <div style="font-size:13px;font-weight:800;color:var(--status-danger-text)">⚡ 关键口径差异对照</div>
      ${discrepancies
        .map(
          (d) => `
            <div class="discrepancy-row">
              <div style="font-size:12.5px;font-weight:800;color:var(--status-danger-text)">${esc(d.aspect || "分歧维度")}</div>
              <div class="discrepancy-claims">
                ${(d.items || [])
                  .map(
                    (it) => `
                      <div class="discrepancy-claim-card">
                        <div style="font-size:11.5px;font-weight:800;color:var(--text-muted);margin-bottom:3px">${esc(it.source_name || "信源")}</div>
                        <div>${esc(it.claim || "")}</div>
                      </div>
                    `
                  )
                  .join("")}
              </div>
            </div>
          `
        )
        .join("")}
    </div>
  `;
}

export function toggleConsensusSources(btn) {
  const bar = btn && btn.closest(".compare-hub-confirm-bar");
  if (!bar) return;
  const expanded = bar.classList.toggle("expanded");
  const hiddenCount = Number(btn.dataset.hiddenCount || 0);
  btn.setAttribute("aria-expanded", expanded ? "true" : "false");
  btn.textContent = expanded ? "收起 ▴" : `+${hiddenCount} 源 ▾`;
}

export function renderConsensusItemsHtml(ev, consensus) {
  if (!consensus || !consensus.length) {
    return `<li class="compare-hub-item"><div class="compare-hub-body">各信源共同指向本事件核心主线：${esc(ev.title || "")}</div></li>`;
  }
  return consensus
    .map((cp) => {
      const rawSources = Array.isArray(cp.confirmed_by) ? cp.confirmed_by : [];
      const seenSrc = new Set();
      const confirmedSources = [];
      for (const s of rawSources) {
        const name = String(s || "").trim();
        if (!name) continue;
        const key = name.toLowerCase();
        if (seenSrc.has(key)) continue;
        seenSrc.add(key);
        confirmedSources.push(name);
      }
      const shouldCollapse = confirmedSources.length > CONSENSUS_COLLAPSE_THRESHOLD;
      const visibleCount = shouldCollapse ? CONSENSUS_VISIBLE_PREVIEW : confirmedSources.length;
      const hiddenSources = shouldCollapse ? confirmedSources.slice(visibleCount) : [];
      const tagsHtml = confirmedSources
        .map(
          (name, idx) =>
            `<span class="confirm-src-tag${idx >= visibleCount ? " is-extra" : ""}" title="${esc(name)}">${esc(name)}</span>`
        )
        .join("");
      const toggleHtml = shouldCollapse
        ? `<button type="button" class="confirm-src-toggle" data-hidden-count="${hiddenSources.length}" aria-expanded="false" title="点击展开其余 ${hiddenSources.length} 个印证信源：${esc(hiddenSources.join("、"))}" onclick="toggleConsensusSources(this)">+${hiddenSources.length} 源 ▾</button>`
        : "";
      return `
        <li class="compare-hub-item">
          <div class="compare-hub-body">
            <strong class="compare-hub-label">${esc(cp.label || "归一共识")}：</strong>
            <span>${esc(cp.statement || "")}</span>
          </div>
          ${
            confirmedSources.length
              ? `
                <div class="compare-hub-confirm-bar">
                  <span class="confirm-src-count">✓ ${confirmedSources.length} 源印证</span>
                  ${tagsHtml}
                  ${toggleHtml}
                </div>
              `
              : ""
          }
        </li>
      `;
    })
    .join("");
}

export function renderDetailBody(ev, analysis, { loadingDetail = false, loadingNews = false } = {}) {
  const detail = analysis && analysis.detail_ready && analysis.detail ? analysis.detail : null;
  if (!detail) {
    if (loadingDetail || loadingNews) {
      return `<div class="loading-inline"><span class="spinner"></span> 正在整理多信源事实对照结构...</div>`;
    }
    return `<div class="empty-state">暂无多信源对照内容，请点击上方「🔄 重新提炼」重试。</div>`;
  }

  const mode = detail.detail_mode || "SINGLE_SOURCE_DETAIL";
  const graphMin = Number(detail.graph_min_sources || 4);
  const consensus = detail.consensus_points || [];
  const branches = detail.source_differences || [];
  const discrepancies = detail.discrepancies || [];

  if (mode === "SINGLE_SOURCE_DETAIL") {
    const src = branches[0] || {
      source_name: ev.source_name || "Source",
      original_url: ev.original_url || "",
      source_channel: ev.source_channel || "",
      published_at: ev.published_date || "",
      evidence_quote: ev.evidence_quote || "",
      unique_points: [],
    };
    const safeUrl = safeHttpUrl(src.original_url);
    const linkHtml = safeUrl
      ? `<a class="ed-tool-chip" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">查看原始出处 (${esc(src.source_name || "Source")}) ↗</a>`
      : "";
    const ptsHtml = (src.unique_points || [])
      .map((pt) => {
        const tagText = String(pt.tag || "核心事实");
        const tagCls = tagText.includes("数据") ? "tag-data" : "";
        return `
          <li class="branch-point">
            <span class="diff-tag ${tagCls}">${esc(tagText)}</span>
            <strong style="color:var(--text-primary)">${esc(pt.phrase || "要点")}：</strong>
            <span>${esc(pt.detail || "")}</span>
          </li>
        `;
      })
      .join("");
    const quote = (src.evidence_quote || ev.evidence_quote || "").trim();

    return `
      <section aria-label="单信源事实拆解">
        <div class="detail-mode-banner">
          <span>📌 <strong>单信源结构拆解</strong> · ${esc(detail.mode_reason || `当前仅 1 个信源（≥ ${graphMin} 源自动切换图谱对比模式）`)}</span>
          ${linkHtml}
        </div>
        <div class="single-source-card">
          <div class="branch-head" style="margin-bottom:10px">
            <div>
              <div class="branch-src-name">
                <span class="branch-dot" style="background:var(--accent-brand)"></span>
                <span>${esc(src.source_name || ev.source_name || "Source")}</span>
              </div>
              <div class="branch-src-meta">
                ${esc(getChannelLabel(src.source_channel))}${src.published_at ? ` · ${esc(String(src.published_at).slice(0, 10))}` : ""}
              </div>
            </div>
            ${src.source_id ? `<a class="ed-tool-chip" href="${esc(buildDrilldownUrl(ev.event_id, src.source_id))}" onclick="prepareCrossPageNav()">🔬 钻取此信源</a>` : ""}
          </div>
          <ul class="branch-points-list">${ptsHtml || `<li class="branch-point" style="color:var(--text-muted)">暂无额外原文要点，请点击右上角直达原文。</li>`}</ul>
          ${quote ? `<div class="single-quote-strip"><strong>原语种关键引句：</strong>“${esc(quote)}”</div>` : ""}
        </div>
      </section>
    `;
  }

  const consensusHtml = renderConsensusItemsHtml(ev, consensus);
  const branchesHtml = renderBranchCardsHtml(ev, branches);
  const discrepancyHtml = renderDiscrepancyBoxHtml(discrepancies);

  if (mode === "MULTI_SOURCE_GRAPH") {
    const cols = Math.max(1, Math.min(3, branches.length || 2));
    return `
      <section aria-label="多信源对比图谱">
        <div class="detail-mode-banner">
          <span>🔀 <strong>多信源图谱模式</strong> · ${esc(detail.mode_reason || `信源数达 ≥ ${graphMin} 源阈值，相同点归一、不同点按信源分叉呈现`)}</span>
          <span style="font-size:11.5px;color:var(--text-muted)">共 ${branches.length} 路信源分支</span>
        </div>

        <div class="compare-graph-wrap viz-canvas-scope">
          <div class="compare-hub-card">
            <div class="compare-hub-head">
              <div class="compare-hub-title">🟢 相同点 · 多信源归一共识（${consensus.length} 项）</div>
              <span style="font-size:11.5px;color:var(--status-success-text);font-weight:600">多信源交叉印证事实</span>
            </div>
            <ul class="compare-hub-list">${consensusHtml}</ul>
          </div>

          ${buildBranchConnectorSvg(branches.length)}

          <div class="ed-section-eyebrow" style="margin-bottom:8px">不同点 · 各信源差异化增量与视角分叉</div>
          <div class="compare-branches-grid" style="--branch-cols:${cols}">
            ${branchesHtml}
          </div>

          ${discrepancyHtml}
        </div>
      </section>
    `;
  }

  return `
    <section aria-label="多信源精简对照">
      <div class="detail-mode-banner">
        <span>📑 <strong>多信源精简对照</strong> · ${esc(detail.mode_reason || `共 ${branches.length} 个信源（≥ ${graphMin} 源自动切换图谱模式）`)}</span>
        <span style="font-size:11.5px;color:var(--text-muted)">${branches.length} 源平铺对照</span>
      </div>

      <div class="compare-hub-card" style="margin-bottom:14px">
        <div class="compare-hub-head">
          <div class="compare-hub-title">🟢 相同点 · 归一共识（${consensus.length} 项）</div>
          <span style="font-size:11.5px;color:var(--status-success-text);font-weight:600">交叉印证事实</span>
        </div>
        <ul class="compare-hub-list">${consensusHtml}</ul>
      </div>

      <div class="ed-section-eyebrow" style="margin-bottom:4px">各信源差异化增量与补充细节</div>
      <div class="compare-list-grid">
        ${branchesHtml}
      </div>

      ${discrepancyHtml}
    </section>
  `;
}

export function renderStrategicFooter(ev, analysis, activeTab) {
  if (activeTab !== "news") return "";
  const outlook = (analysis && analysis.strategic_outlook) || {};
  const sigText = (outlook.strategic_significance || ev.strategic_significance || "").trim();
  const impactText = (outlook.future_impact || ev.future_impact || "").trim();
  const sigPhrases = outlook.significance_phrases || [];
  const impPhrases = outlook.impact_phrases || [];
  if (!sigText && !impactText && !sigPhrases.length && !impPhrases.length) return "";

  return `
    <hr class="outlook-divider" />
    <section aria-label="核心战略意义与未来影响与研判">
      <div class="ed-section-eyebrow">核心战略意义与未来影响与研判</div>
      <div class="outlook-grid">
        <div class="outlook-card sig">
          <div class="outlook-card-title">🎯 核心战略意义</div>
          ${renderOutlookPhraseList(sigPhrases, sigText, "战略价值")}
        </div>
        <div class="outlook-card imp">
          <div class="outlook-card-title">🔭 未来影响与研判</div>
          ${renderOutlookPhraseList(impPhrases, impactText, "趋势研判")}
        </div>
      </div>
    </section>
  `;
}
