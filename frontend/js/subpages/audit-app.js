/**
 * Source Audit Subpage Controller (Contract 5 WorkbenchShell).
 * Zero bare Hex literals; uses semantic design tokens and taxonomy-store.
 */

import { apiFetch, copyText, downloadTextFile, esc, safeHttpUrl } from "../core/api.js";
import { getChannelLabel } from "../core/taxonomy-store.js";
import {
  buildAnalysisUrl,
  buildAuditUrl,
  buildDrilldownUrl,
  cacheAuditDoc,
  cacheEventPreview,
  getCachedAuditDoc,
  getCachedEventPreview,
  goBackToDashboard,
  initWorkbenchShell,
  markEventReadLocal,
  renderMarkdownRich,
} from "../core/workbench-shell.js";

const params = new URLSearchParams(window.location.search);
const EVENT_ID = (params.get("event_id") || "").trim();

const STATE = {
  event: null,
  md: "",
  snap: "",
  activeTab: "rich",
  currentCode: "",
  storageBackend: "local",
};

function prepareCrossPageNav() {
  if (STATE.event) cacheEventPreview(STATE.event);
}

function buildSourcesRows(ev, sourcesList) {
  const roleLabelMap = { PRIMARY: "主信源", CORROBORATING: "同事件印证", CROSS_REFERENCE: "跨卡片交叉引用" };
  return (sourcesList || [])
    .map((s) => {
      const citedOthers = (s.referenced_events || []).filter((r) => r.event_id !== ev.event_id);
      const citedHtml = citedOthers.length
        ? `<div style="margin-top:5px;font-size:11.5px;color:var(--status-violet)">
             📚 高密度信源 · 另被 <strong>${citedOthers.length}</strong> 张卡片共同引用：
             ${citedOthers.map((r) => `<a href="${esc(buildAuditUrl(r.event_id))}" style="display:inline-block;margin-right:8px;color:var(--status-violet)">[${esc(r.primary_bu)}] ${esc((r.title || "").slice(0, 32))}…</a>`).join("")}
           </div>`
        : "";
      const fmtBadge =
        s.content_type === "pdf"
          ? `<span class="badge" style="background:var(--status-danger-soft);color:var(--status-danger-hover);border:1px solid var(--status-danger-border)">📄 PDF${s.page_count ? ` ${s.page_count}页` : ""}</span>`
          : `<span class="badge badge-dim">🌐 HTML</span>`;
      const safeUrl = safeHttpUrl(s.original_url);
      const chCode = s.source_channel || ev.source_channel || "";
      return `
        <tr>
          <td>
            <strong>${esc(s.source_name || "Source")}</strong>
            <div style="margin-top:4px;display:flex;gap:5px;flex-wrap:wrap">
              ${fmtBadge}
              <span class="badge badge-watching">${esc(roleLabelMap[s.role] || s.role || "主信源")}</span>
            </div>
            ${citedHtml}
          </td>
          <td><code>${esc(getChannelLabel(chCode))}</code></td>
          <td style="font-family:var(--font-mono);font-size:11.5px">${esc((s.published_at || ev.published_date || "").slice(0, 10))}</td>
          <td>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              ${safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">打开原始链接 ↗</a>` : `<code>${esc(s.original_url || "private")}</code>`}
              <a class="btn btn-xs btn-drilldown" href="${esc(buildDrilldownUrl(ev.event_id, s.source_id || ""))}" onclick="prepareCrossPageNav()">🔬 钻取此信源</a>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderShell(ev, sourcesList, loadingText = "") {
  const body = document.getElementById("audit-body");
  const origQuoteBlock =
    ev.title_original || ev.evidence_quote
      ? `
        <div class="audit-quote-box">
          <div style="font-weight:800;color:var(--text-secondary);margin-bottom:4px">原语种标题与引句（保留溯源原文）</div>
          ${ev.title_original ? `<div style="margin-bottom:4px"><strong>原标题：</strong>${esc(ev.title_original)}</div>` : ""}
          ${ev.evidence_quote ? `<div style="font-style:italic;color:var(--text-secondary)">“${esc(ev.evidence_quote)}”</div>` : ""}
        </div>
      `
      : "";

  body.innerHTML = `
    ${origQuoteBlock}
    <section class="panel-card">
      <div class="panel-card-head">
        <div class="panel-card-title">🔗 100% 溯源信源清单（共 ${(sourcesList || []).length} 条）</div>
        <span style="font-size:11.5px;color:var(--text-muted)">所有 URL 均由采集器原始透传，严禁改写或伪造</span>
      </div>
      <div style="overflow-x:auto">
        <table class="archive-table">
          <thead><tr><th>信源名称</th><th>渠道</th><th>时间</th><th>真实链接与钻取</th></tr></thead>
          <tbody id="audit-sources-tbody">${buildSourcesRows(ev, sourcesList)}</tbody>
        </table>
      </div>
    </section>

    <section class="panel-card">
      <div class="audit-tab-bar">
        <div class="audit-tab-group">
          <button type="button" class="btn btn-sm btn-primary" id="tab-audit-rich" onclick="switchAuditTab('rich')">📖 富文本阅读</button>
          <button type="button" class="btn btn-sm btn-outline" id="tab-audit-md" onclick="switchAuditTab('md')">📝 YAML / MD 源码</button>
          <button type="button" class="btn btn-sm btn-outline" id="tab-audit-snap" onclick="switchAuditTab('snap')">🌐 原文网页快照</button>
        </div>
        <div style="display:flex;gap:6px">
          <button type="button" class="btn btn-xs btn-outline" onclick="copyCurrentCode()">📋 复制当前内容</button>
          <button type="button" class="btn btn-xs btn-outline" onclick="downloadCurrentMd()">⬇️ 下载 .md</button>
        </div>
      </div>
      <div class="md-reader" id="audit-rich-view">${loadingText ? `<div style="padding:22px;text-align:center;font-size:12.5px;color:var(--text-muted)"><span class="spinner"></span> ${esc(loadingText)}</div>` : ""}</div>
      <pre class="code-pre" id="audit-code-view" style="display:none"></pre>
    </section>
  `;
}

function switchAuditTab(tab) {
  STATE.activeTab = tab;
  const richEl = document.getElementById("audit-rich-view");
  const codeEl = document.getElementById("audit-code-view");
  const btnRich = document.getElementById("tab-audit-rich");
  const btnMd = document.getElementById("tab-audit-md");
  const btnSnap = document.getElementById("tab-audit-snap");
  if (!richEl || !codeEl) return;

  btnRich.className = tab === "rich" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  btnMd.className = tab === "md" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  btnSnap.className = tab === "snap" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";

  if (tab === "rich") {
    richEl.style.display = "block";
    codeEl.style.display = "none";
    richEl.innerHTML = renderMarkdownRich(STATE.md || "");
    STATE.currentCode = STATE.md || "";
  } else if (tab === "md") {
    richEl.style.display = "none";
    codeEl.style.display = "block";
    codeEl.textContent = STATE.md || "";
    STATE.currentCode = STATE.md || "";
  } else {
    richEl.style.display = "block";
    codeEl.style.display = "none";
    richEl.innerHTML = renderMarkdownRich(STATE.snap || "（该事件暂无独立网页快照文件）");
    STATE.currentCode = STATE.snap || "";
  }
}

function updateHeader(ev, mdPath) {
  document.title = `${ev.title || EVENT_ID} · 信源审计 · Orange Intel Hub`;
  document.getElementById("audit-title").textContent = ev.title || EVENT_ID;
  document.getElementById("audit-sub").textContent =
    `${STATE.storageBackend === "gdrive" ? "☁️ Google Drive · " : ""}${ev.primary_bu || ""} · ${ev.published_date || ""} · ${mdPath || ev.markdown_path || ""}`;
  const anaLink = document.getElementById("nav-analysis-link");
  anaLink.href = buildAnalysisUrl(EVENT_ID);
  anaLink.style.display = "inline-flex";
  const ddLink = document.getElementById("nav-drilldown-link");
  ddLink.href = buildDrilldownUrl(EVENT_ID);
  ddLink.style.display = "inline-flex";
}

function applyAuditDoc(doc, cachedPreview = null) {
  STATE.storageBackend = doc.storage_backend || "local";
  const ev = doc.event || cachedPreview || { event_id: EVENT_ID };
  STATE.event = ev;
  STATE.md = doc.markdown || "";
  STATE.snap = doc.snapshot || "（该事件暂无独立网页快照文件）";
  cacheEventPreview(ev);
  updateHeader(ev, doc.markdown_path || "");

  const sourcesList = doc.sources_enriched || ev.sources || [];
  if (document.getElementById("audit-sources-tbody") && document.getElementById("audit-rich-view")) {
    document.getElementById("audit-sources-tbody").innerHTML = buildSourcesRows(ev, sourcesList);
  } else {
    renderShell(ev, sourcesList, "");
  }
  document.getElementById("btn-copy-code").disabled = false;
  document.getElementById("btn-download-md").disabled = false;
  switchAuditTab(STATE.activeTab);
}

Object.assign(window, {
  prepareCrossPageNav,
  switchAuditTab,
  copyCurrentCode: () => copyText(STATE.currentCode, "已复制当前归档内容"),
  downloadCurrentMd: () => { if (STATE.md) downloadTextFile(`${EVENT_ID || "orange-intel-audit"}.md`, STATE.md); },
  goBackToDashboard,
});

async function init() {
  await initWorkbenchShell({ isSubpage: true });
  if (!EVENT_ID) {
    document.getElementById("audit-body").innerHTML =
      `<div class="empty-state">缺少 <code>event_id</code> 参数，请从看板选择情报卡片进入信源审计。<div style="margin-top:12px"><a href="/" class="btn btn-orange" onclick="return goBackToDashboard(event)">← 返回情报看板</a></div></div>`;
    return;
  }
  markEventReadLocal(EVENT_ID);

  const cachedDoc = getCachedAuditDoc(EVENT_ID);
  if (cachedDoc) {
    applyAuditDoc(cachedDoc);
    return;
  }

  const cached = getCachedEventPreview(EVENT_ID);
  if (cached) {
    STATE.event = cached;
    updateHeader(cached, cached.markdown_path || "");
    const localSources =
      cached.sources && cached.sources.length
        ? cached.sources
        : [{ source_name: cached.source_name || "Source", source_channel: cached.source_channel || "", published_at: cached.published_at || "", original_url: cached.original_url || "", role: "PRIMARY" }];
    renderShell(cached, localSources, "正在读取归档 Markdown 与原文网页快照...");
  }

  try {
    const doc = await apiFetch(`/api/events/${encodeURIComponent(EVENT_ID)}/markdown`);
    cacheAuditDoc(EVENT_ID, doc);
    applyAuditDoc(doc, cached);
  } catch (err) {
    const richEl = document.getElementById("audit-rich-view");
    if (cached && richEl) {
      richEl.innerHTML = `<div class="empty-state">归档原文加载失败：${esc(err.message)}</div>`;
    } else {
      document.getElementById("audit-body").innerHTML =
        `<div class="empty-state">加载信源审计失败：${esc(err.message)}<div style="margin-top:12px"><a href="/" class="btn btn-orange" onclick="return goBackToDashboard(event)">← 返回情报看板</a></div></div>`;
    }
  }
}

init();
