/**
 * Private Source Workbench Subpage Controller (Contract 5 WorkbenchShell).
 * Dynamically hydrates BU options from taxonomy-store.js (zero hardcoded BU enums or Hex).
 */

import { apiFetch, esc, safeHttpUrl, showToast } from "../core/api.js";
import { getBuBadgeClass, getDefaultBuCode, renderBuOptionsHtml } from "../core/taxonomy-store.js";
import {
  buildAnalysisUrl,
  buildAuditUrl,
  goBackToDashboard,
  initWorkbenchShell,
  markDashboardDirty,
} from "../core/workbench-shell.js";

const STATE = {
  file: null,
  inspectedItems: [],
};

function handlePrivateFileSelected(file) {
  if (!file) return;
  STATE.file = file;
  document.getElementById("private-file-name").textContent = `已选择文件: ${file.name} (${Math.ceil(file.size / 1024)} KB)`;
}

function setPrivateStepState(stage) {
  ["priv-step-1", "priv-step-2", "priv-step-3"].forEach((id, idx) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.className = "step-pill";
    if (stage === 4 || idx + 1 < stage) el.classList.add("done");
    else if (idx + 1 === stage) el.classList.add("running");
  });
}

function resetWorkbench() {
  STATE.file = null;
  STATE.inspectedItems = [];
  document.getElementById("private-file-input").value = "";
  document.getElementById("private-file-name").textContent = "";
  document.getElementById("private-paste-text").value = "";
  document.getElementById("private-inspect-results").innerHTML = "";
  document.getElementById("private-commit-bar").style.display = "none";
  document.getElementById("commit-success-banner").style.display = "none";
  setPrivateStepState(0);
}

function updatePrivateCommitSummary() {
  const items = STATE.inspectedItems;
  const app = items.filter((x) => x.user_decision === "approve").length;
  const unv = items.filter((x) => x.user_decision === "unverified").length;
  const dis = items.filter((x) => x.user_decision === "discard").length;
  document.getElementById("private-commit-summary").textContent =
    `待提交：放行 ${app} 条 · 内部待核实 ${unv} 条 · 放弃 ${dis} 条`;
  document.getElementById("btn-commit-private").disabled = app + unv === 0;
}

function setPrivateItemDecision(idx, val) {
  if (STATE.inspectedItems[idx]) {
    STATE.inspectedItems[idx].user_decision = val;
    updatePrivateCommitSummary();
  }
}

function renderPrivateInspectionResults() {
  const container = document.getElementById("private-inspect-results");
  const commitBar = document.getElementById("private-commit-bar");
  const items = STATE.inspectedItems;
  if (!items.length) {
    container.innerHTML = `<div class="empty-state">未解析出有效情报条目。</div>`;
    commitBar.style.display = "none";
    return;
  }

  container.innerHTML = items
    .map((it, idx) => {
      const dupInfo = it.step1_local_dedup || {};
      const webInfo = it.step2_web_verification || {};
      const confInfo = it.step3_conflict_analysis || {};

      const verdictBadge =
        it.verdict === "DUPLICATE"
          ? `<span class="badge badge-cooling">⛔ 重复建议剔除 (本地相似度 ${Math.round((dupInfo.max_similarity || 0) * 100)}%)</span>`
          : it.verdict === "CONFLICT"
            ? `<span class="badge badge-expired">⚠️ 存在明显冲突 · 请人工核对</span>`
            : `<span class="badge badge-active">✅ 验证通过 / 独家信息</span>`;

      const dupMatches = (dupInfo.matches || [])
        .slice(0, 2)
        .map(
          (m) => `
            <div style="font-size:12px;color:var(--text-secondary);margin-top:3px">
              • 相似度 <strong>${Math.round(m.similarity * 100)}%</strong>: [${esc(m.published_date)}][${esc(m.primary_bu)}] ${esc(m.title)}
            </div>
          `
        )
        .join("");

      const conflictsHtml = (confInfo.conflicts || [])
        .map((cf) => {
          const safeUrl = safeHttpUrl(cf.web_url);
          return `
            <div class="conflict-compare">
              <div class="conflict-col-local">
                <div style="font-weight:700;color:var(--status-warn-text);margin-bottom:3px">📝 本地私有表述（${esc(cf.aspect)}）</div>
                <div>${esc(cf.local_claim)}</div>
              </div>
              <div class="conflict-col-web">
                <div style="font-weight:700;color:var(--status-info-text);margin-bottom:3px">🌐 联网权威信源</div>
                <div>${esc(cf.web_evidence)}</div>
                ${safeUrl ? `<div style="margin-top:4px"><a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">↗ ${esc(cf.web_source_name || safeUrl)}</a></div>` : ""}
              </div>
            </div>
          `;
        })
        .join("");

      const webLinks = (webInfo.sources || [])
        .map((ws) => {
          const safeUrl = safeHttpUrl(ws.url);
          if (!safeUrl) return "";
          return `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="kw-chip" style="color:var(--status-info)">↗ ${esc(ws.source_name)}: ${esc((ws.title || "").slice(0, 42))}</a>`;
        })
        .join("");

      return `
        <div class="inspect-item-card verdict-${esc(it.verdict)}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="${getBuBadgeClass(it.primary_bu)}">${esc(it.primary_bu)}</span>
              ${verdictBadge}
              <strong style="font-size:14px">#${idx + 1} ${esc(it.title)}</strong>
            </div>
            <select class="select" style="width:auto;font-weight:700" onchange="setPrivateItemDecision(${idx}, this.value)">
              <option value="approve" ${it.user_decision === "approve" ? "selected" : ""}>✅ 放行入库 (PRIVATE_LOCAL)</option>
              <option value="unverified" ${it.user_decision === "unverified" ? "selected" : ""}>🟡 标为内部待核实入库</option>
              <option value="discard" ${it.user_decision === "discard" ? "selected" : ""}>🗑️ 放弃剔除</option>
            </select>
          </div>
          <div style="font-size:12.5px;color:var(--text-secondary);margin-bottom:8px">${esc(confInfo.note || "")}</div>
          ${dupMatches ? `<div style="background:var(--bg-elevated);padding:8px 10px;border-radius:6px;margin-bottom:8px"><strong style="font-size:11.5px">本地库相似条目：</strong>${dupMatches}</div>` : ""}
          ${conflictsHtml}
          ${webLinks ? `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;align-items:center"><span style="font-size:11.5px;color:var(--text-muted)">联网复核信源：</span>${webLinks}</div>` : ""}
        </div>
      `;
    })
    .join("");

  commitBar.style.display = "flex";
  updatePrivateCommitSummary();
}

async function runPrivateInspection() {
  const text = document.getElementById("private-paste-text").value.trim();
  const sourceLabel = document.getElementById("private-source-label").value.trim() || "本地私有信源";
  const defaultBu = document.getElementById("private-default-bu").value || getDefaultBuCode();
  if (!STATE.file && !text) {
    return showToast("请上传 .txt/.md/.json/.pdf 文件或粘贴文本", "error");
  }

  const btn = document.getElementById("btn-inspect-private");
  btn.disabled = true;
  btn.textContent = "⏳ 正在串行执行三步全面检查...";
  document.getElementById("commit-success-banner").style.display = "none";
  setPrivateStepState(1);
  const t1 = setTimeout(() => setPrivateStepState(2), 500);
  const t2 = setTimeout(() => setPrivateStepState(3), 1100);

  try {
    let res;
    if (STATE.file) {
      const fd = new FormData();
      fd.append("file", STATE.file);
      if (text) fd.append("text", text);
      fd.append("source_label", sourceLabel);
      fd.append("primary_bu", defaultBu);
      res = await apiFetch("/api/private-source/inspect", { method: "POST", body: fd });
    } else {
      res = await apiFetch("/api/private-source/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, source_label: sourceLabel, primary_bu: defaultBu }),
      });
    }
    clearTimeout(t1);
    clearTimeout(t2);
    setPrivateStepState(4);
    STATE.inspectedItems = (res.items || []).map((it) => ({
      ...it,
      user_decision: it.recommended_decision || "approve",
    }));
    renderPrivateInspectionResults();
  } catch (err) {
    clearTimeout(t1);
    clearTimeout(t2);
    setPrivateStepState(0);
    showToast(`检查失败: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "🛡️ 执行入库前全面检查";
  }
}

async function commitPrivateDecisions() {
  const btn = document.getElementById("btn-commit-private");
  btn.disabled = true;
  btn.textContent = "⏳ 正在写入归档库...";
  const fallbackBu = getDefaultBuCode();
  const payloadItems = STATE.inspectedItems.map((it) => ({
    decision: it.user_decision,
    title: it.title,
    content: it.content,
    summary_points: it.summary_points || [],
    primary_bu: it.primary_bu || fallbackBu,
    dimensions: it.dimensions || [],
    importance: it.importance || 3,
    published_date: it.published_date,
    source_name: it.source_name || "本地私有信源",
    evidence_quote: it.evidence_quote || "",
    conflict_note: it.step3_conflict_analysis ? it.step3_conflict_analysis.note : "",
  }));

  try {
    const res = await apiFetch("/api/private-source/commit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items: payloadItems }),
    });
    markDashboardDirty();
    const committedIds = res.committed_event_ids || [];
    const banner = document.getElementById("commit-success-banner");
    const linksHtml = committedIds
      .map(
        (eid) => `
          <a class="btn btn-xs btn-outline" href="${esc(buildAnalysisUrl(eid))}">🔎 研判 ${esc(eid)}</a>
          <a class="btn btn-xs btn-outline" href="${esc(buildAuditUrl(eid))}">📄 审计 ${esc(eid)}</a>
        `
      )
      .join("");
    banner.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
        <div>
          <strong style="color:var(--status-success-text)">✅ 私有信源入库完成：已入库 ${res.committed_count || 0} 条，剔除 ${res.discarded_count || 0} 条</strong>
          <div style="font-size:12px;color:var(--status-success-hover);margin-top:3px">已通知主看板刷新活跃情报，可直接返回查看或点击下方链接审阅新入库卡片。</div>
        </div>
        <a href="/" class="btn btn-sm btn-emerald" onclick="return goBackToDashboard(event)">← 返回情报看板查看</a>
      </div>
      ${linksHtml ? `<div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap">${linksHtml}</div>` : ""}
    `;
    banner.style.display = "block";
    STATE.inspectedItems = [];
    document.getElementById("private-inspect-results").innerHTML = "";
    document.getElementById("private-commit-bar").style.display = "none";
    showToast(`私有信源入库完成：已入库 ${res.committed_count} 条，剔除 ${res.discarded_count} 条`, "success");
  } catch (err) {
    showToast(`入库失败: ${err.message}`, "error");
    updatePrivateCommitSummary();
  } finally {
    btn.textContent = "📥 按逐条裁决提交入库";
  }
}

Object.assign(window, {
  handlePrivateFileSelected,
  resetWorkbench,
  runPrivateInspection,
  setPrivateItemDecision,
  commitPrivateDecisions,
  goBackToDashboard,
});

async function init() {
  await initWorkbenchShell({ isSubpage: true });
  const buSel = document.getElementById("private-default-bu");
  if (buSel) {
    buSel.innerHTML = renderBuOptionsHtml({ selected: getDefaultBuCode() });
  }
  const dropZone = document.getElementById("private-drop-zone");
  if (dropZone) {
    dropZone.addEventListener("dragover", (e) => { e.preventDefault(); dropZone.classList.add("dragover"); });
    dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
    dropZone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropZone.classList.remove("dragover");
      if (e.dataTransfer.files && e.dataTransfer.files[0]) handlePrivateFileSelected(e.dataTransfer.files[0]);
    });
  }
}

init();
