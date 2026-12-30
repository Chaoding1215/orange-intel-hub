/**
 * Core HTTP client, CSRF protection, 409 budget confirmation interceptor,
 * and low-level formatting / escaping / clipboard utilities.
 */

let _budgetConfirmHandler = null;
let _taskCostNotifyHandler = null;

export function registerBudgetHooks({ openBudgetConfirmModal, notifyTaskCost } = {}) {
  if (typeof openBudgetConfirmModal === "function") {
    _budgetConfirmHandler = openBudgetConfirmModal;
  }
  if (typeof notifyTaskCost === "function") {
    _taskCostNotifyHandler = notifyTaskCost;
  }
}

export function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function jsArg(val) {
  return JSON.stringify(String(val ?? "")).replace(/"/g, "&quot;");
}

export function safeHttpUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  try {
    const parsed = new URL(s, window.location.origin);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.href;
    }
  } catch {
    // Reject malformed or non-http(s) URLs
  }
  return "";
}

export function starsHtml(n) {
  const k = Math.max(1, Math.min(5, Number(n) || 3));
  return `<span class="stars" title="重要度 ${k}/5">${"★".repeat(k)}${"☆".repeat(5 - k)}</span>`;
}

export function formatTime(iso) {
  if (!iso) return "--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("zh-CN", { hour12: false });
}

export function formatEur(val, digits = 4) {
  const n = Number(val || 0);
  if (!Number.isFinite(n)) return "€0.00";
  if (Math.abs(n) >= 1) return `€${n.toFixed(2)}`;
  if (Math.abs(n) >= 0.01) return `€${n.toFixed(3)}`;
  return `€${n.toFixed(digits)}`;
}

export function formatTokens(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  return String(Math.round(v));
}

export function showToast(msg, type = "info") {
  let stack = document.getElementById("toast-stack");
  if (!stack) {
    stack = document.createElement("div");
    stack.id = "toast-stack";
    stack.className = "toast-stack";
    document.body.appendChild(stack);
  }
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = String(msg ?? "");
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s";
    setTimeout(() => el.remove(), 260);
  }, 3400);
}

export async function copyText(text, successMsg = "已复制到剪贴板") {
  try {
    await navigator.clipboard.writeText(String(text ?? ""));
    showToast(successMsg, "success");
  } catch {
    const ta = document.createElement("textarea");
    ta.value = String(text ?? "");
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast(successMsg, "success");
  }
}

export function downloadTextFile(filename, content, mime = "text/markdown;charset=utf-8") {
  const blob = new Blob([String(content ?? "")], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 500);
}

function mergeHeaders(baseHeaders, extraHeaders) {
  const out = {};
  if (baseHeaders instanceof Headers) {
    baseHeaders.forEach((v, k) => {
      out[k] = v;
    });
  } else if (Array.isArray(baseHeaders)) {
    baseHeaders.forEach(([k, v]) => {
      out[k] = v;
    });
  } else if (baseHeaders && typeof baseHeaders === "object") {
    Object.assign(out, baseHeaders);
  }
  Object.assign(out, extraHeaders || {});
  return out;
}

export async function apiFetch(url, options = {}) {
  const { silentCost = false, skipBudgetConfirm = false, ...fetchOpts } = options || {};
  const headers = mergeHeaders(fetchOpts.headers, { "X-OIH-Client": "1" });
  const resp = await fetch(url, { ...fetchOpts, headers });
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }

  if (
    resp.status === 409 &&
    !skipBudgetConfirm &&
    data &&
    data.detail &&
    typeof data.detail === "object" &&
    data.detail.code === "BUDGET_CONFIRMATION_REQUIRED" &&
    typeof _budgetConfirmHandler === "function"
  ) {
    const approved = await _budgetConfirmHandler(data.detail.estimate || {}, data.detail.message || "");
    if (!approved) {
      const cancelErr = new Error("已取消执行（未确认超额预算）");
      cancelErr.budgetCancelled = true;
      throw cancelErr;
    }
    const token = (data.detail.estimate && data.detail.estimate.confirm_token) || "";
    const retryHeaders = mergeHeaders(headers, {
      "X-Budget-Confirmed": "true",
      ...(token ? { "X-Budget-Confirm-Token": token } : {}),
    });
    return apiFetch(url, {
      ...fetchOpts,
      headers: retryHeaders,
      silentCost,
      skipBudgetConfirm: true,
    });
  }

  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    if (typeof data.detail === "string" && data.detail) {
      detail = data.detail;
    } else if (data.detail && typeof data.detail === "object" && data.detail.message) {
      detail = data.detail.message;
    } else if (data && data.raw) {
      detail = data.raw;
    }
    const err = new Error(detail);
    err.status = resp.status;
    err.payload = data;
    throw err;
  }

  if (
    !silentCost &&
    typeof _taskCostNotifyHandler === "function" &&
    data &&
    data.llm_cost &&
    (Number(data.llm_cost.total_calls || 0) > 0 || Number(data.llm_cost.actual_eur || 0) > 0)
  ) {
    _taskCostNotifyHandler(data.llm_cost);
  }
  return data;
}
