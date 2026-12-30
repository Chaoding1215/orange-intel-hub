/**
 * Export Brief Subpage Controller (Contract 5 WorkbenchShell).
 */

import { apiFetch, copyText, downloadTextFile, esc, showToast } from "../core/api.js";
import { goBackToDashboard, initWorkbenchShell, loadBriefDraft, renderMarkdownRich } from "../core/workbench-shell.js";

const params = new URLSearchParams(window.location.search);
const STATE = {
  eventIds: [],
  title: "",
  markdown: "",
  eventCount: 0,
  tab: "rich",
};

function resolveInputParams() {
  const draftKey = params.get("draft");
  if (draftKey) {
    const draft = loadBriefDraft(draftKey);
    if (draft && Array.isArray(draft.event_ids) && draft.event_ids.length) {
      STATE.eventIds = draft.event_ids.filter(Boolean);
      STATE.title = draft.brief_title || "";
      return;
    }
  }
  const rawIds = (params.get("event_ids") || "").trim();
  if (rawIds) {
    STATE.eventIds = rawIds.split(",").map((s) => s.trim()).filter(Boolean);
  }
  STATE.title = (params.get("title") || "").trim();
}

function switchBriefTab(tab) {
  STATE.tab = tab;
  const richEl = document.getElementById("brief-rich-view");
  const codeEl = document.getElementById("brief-code-view");
  document.getElementById("tab-brief-rich").className = tab === "rich" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  document.getElementById("tab-brief-code").className = tab === "code" ? "btn btn-sm btn-primary" : "btn btn-sm btn-outline";
  if (tab === "rich") {
    richEl.style.display = "block";
    codeEl.style.display = "none";
  } else {
    richEl.style.display = "none";
    codeEl.style.display = "block";
  }
}

function copyBrief() {
  if (!STATE.markdown) return showToast("暂无可复制的简报内容", "error");
  copyText(STATE.markdown, "已复制 Markdown 简报");
}

function downloadBrief() {
  if (!STATE.markdown) return showToast("暂无可下载的简报内容", "error");
  const today = new Date().toISOString().slice(0, 10);
  downloadTextFile(`orange-intel-brief-${today}.md`, STATE.markdown);
}

async function generateBrief() {
  if (!STATE.eventIds.length) {
    document.getElementById("brief-rich-view").innerHTML =
      `<div class="empty-state">尚未传入已选情报列表。请先在情报看板、历史归档或专题聚类中勾选情报后点击「导出已选简报」。<div style="margin-top:12px"><a href="/" class="btn btn-orange" onclick="return goBackToDashboard(event)">← 返回情报看板</a></div></div>`;
    return;
  }

  const btn = document.getElementById("btn-regen-brief");
  const loadingEl = document.getElementById("brief-loading");
  const richEl = document.getElementById("brief-rich-view");
  const codeEl = document.getElementById("brief-code-view");
  const customTitle = document.getElementById("brief-title-input").value.trim() || null;
  const useLlm = Boolean(document.getElementById("brief-use-llm").checked);

  btn.disabled = true;
  btn.textContent = "⏳ 正在合成简报...";
  loadingEl.style.display = "block";
  richEl.style.display = "none";
  codeEl.style.display = "none";

  try {
    const res = await apiFetch("/api/archive/export-brief", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event_ids: STATE.eventIds, brief_title: customTitle, use_llm: useLlm }),
    });
    STATE.markdown = res.markdown || "";
    STATE.eventCount = res.event_count || STATE.eventIds.length;
    const resolvedTitle = res.title || customTitle || "Orange 专题情报简报";
    document.title = `${resolvedTitle} · 导出简报 · Orange Intel Hub`;
    document.getElementById("brief-page-title").textContent = `📑 ${resolvedTitle}（${STATE.eventCount} 条）`;
    document.getElementById("brief-page-sub").textContent =
      `已合成 ${STATE.eventCount} 条情报 · 可切换富文本/源码视图、一键复制或下载 .md 文件`;

    richEl.innerHTML = renderMarkdownRich(STATE.markdown);
    codeEl.textContent = STATE.markdown;
    document.getElementById("btn-copy-brief").disabled = false;
    document.getElementById("btn-dl-brief").disabled = false;
    loadingEl.style.display = "none";
    switchBriefTab(STATE.tab);
    showToast(`简报已合成（共 ${STATE.eventCount} 条情报）`, "success");
  } catch (err) {
    loadingEl.style.display = "none";
    richEl.style.display = "block";
    richEl.innerHTML = `<div class="empty-state">导出简报失败：${esc(err.message)}</div>`;
    showToast(`导出简报失败: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "🔄 合成 / 重新生成简报";
  }
}

Object.assign(window, { switchBriefTab, copyBrief, downloadBrief, generateBrief, goBackToDashboard });

async function init() {
  await initWorkbenchShell({ isSubpage: true });
  resolveInputParams();
  document.getElementById("brief-title-input").value =
    STATE.title || `Orange 实时情报简报 (${new Date().toISOString().slice(0, 10)})`;
  document.getElementById("brief-selection-info").innerHTML = STATE.eventIds.length
    ? `已载入 <strong>${STATE.eventIds.length}</strong> 条勾选情报（ID 预览：<code>${esc(STATE.eventIds.slice(0, 4).join(", "))}${STATE.eventIds.length > 4 ? " …" : ""}</code>）`
    : "当前未检测到已选情报 ID。";
  await generateBrief();
}

init();
