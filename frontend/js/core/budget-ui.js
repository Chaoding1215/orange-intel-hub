/**
 * Shared LLM Budget UI Subsystem (409 Confirmation Gate, Cost Detail Modal,
 * Budget Management Center, Cost Toast, and Header Budget Badge).
 * Zero inline <style> injection and zero raw Hex literals (styled via common.css).
 */

import {
  apiFetch,
  esc,
  formatEur,
  formatTime,
  formatTokens,
  registerBudgetHooks,
  showToast,
} from "./api.js";

let _lastBudgetSummary = null;
let _lastTaskCost = null;

export function getLastTaskCost() {
  return _lastTaskCost;
}

export function getLastBudgetSummary() {
  return _lastBudgetSummary;
}

export function openBudgetConfirmModal(estimate, message) {
  return new Promise((resolve) => {
    const existing = document.getElementById("oih-bgt-confirm-backdrop");
    if (existing) existing.remove();

    const est = estimate || {};
    const highEur = Number(est.estimated_high_eur ?? est.estimated_eur ?? 0);
    const midEur = Number(est.estimated_eur ?? 0);
    const lowEur = Number(est.estimated_low_eur ?? 0);
    const threshold = Number(est.confirm_threshold_eur ?? 1.0);
    const steps = Array.isArray(est.breakdown) ? est.breakdown : [];
    const ctx = est.budget_context || {};
    const monthAfterPct = ctx.monthly_cap_eur
      ? Math.min(100, Math.round(Number(ctx.monthly_ratio_after || 0) * 100))
      : 0;

    const backdrop = document.createElement("div");
    backdrop.id = "oih-bgt-confirm-backdrop";
    backdrop.className = "oih-bgt-backdrop";
    backdrop.innerHTML = `
      <div class="oih-bgt-dialog narrow" role="dialog" aria-modal="true">
        <div class="oih-bgt-head">
          <div>
            <h3>💰 LLM 调用成本超额确认（&gt; €${threshold.toFixed(2)}）</h3>
            <div class="oih-bgt-head-sub">任务类型：${esc(est.task_type_label || est.task_type || "LLM 任务")} · 口径：保守上界预估</div>
          </div>
          <button type="button" class="oih-bgt-close" data-bgt-cancel="1">×</button>
        </div>
        <div class="oih-bgt-body">
          <div class="oih-bgt-alert">
            <strong>⚠️ ${esc(message || `预计本次任务保守上界成本约 €${highEur.toFixed(2)}，已超过 €${threshold.toFixed(2)} 确认阈值。`)}</strong>
          </div>
          <div class="oih-bgt-kpi-grid" style="grid-template-columns:repeat(3,minmax(0,1fr))">
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">保守上界预估（判定值）</div>
              <div class="oih-bgt-kpi-val" style="color:var(--status-warn)">${formatEur(highEur)}</div>
              <div class="oih-bgt-kpi-sub">阈值 €${threshold.toFixed(2)}</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">预计基准 / 区间</div>
              <div class="oih-bgt-kpi-val">${formatEur(midEur)}</div>
              <div class="oih-bgt-kpi-sub">${formatEur(lowEur)} ~ ${formatEur(highEur)}</div>
            </div>
            <div class="oih-bgt-kpi">
              <div class="oih-bgt-kpi-lbl">预计调用次数</div>
              <div class="oih-bgt-kpi-val">${Number(est.total_estimated_calls || 0)}</div>
              <div class="oih-bgt-kpi-sub">汇率 1 USD = ${Number(est.usd_to_eur_rate || 0.92).toFixed(2)} EUR</div>
            </div>
          </div>
          ${steps.length ? `
            <table class="oih-bgt-table">
              <thead><tr><th>步骤</th><th>模型</th><th>次数</th><th>预计 Token (入/出)</th><th style="text-align:right">预计 €</th></tr></thead>
              <tbody>
                ${steps.map((s) => `
                  <tr>
                    <td>${esc(s.step || s.purpose || "--")}</td>
                    <td class="oih-bgt-mono">${esc(s.model || "--")}</td>
                    <td class="oih-bgt-mono">${Number(s.calls || 0)}</td>
                    <td class="oih-bgt-mono">${formatTokens(s.input_tokens)} / ${formatTokens((s.output_tokens || 0) + (s.thoughts_tokens || 0))}</td>
                    <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(s.cost_eur)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          ` : ""}
          ${ctx.monthly_cap_eur ? `
            <div class="oih-bgt-kpi" style="font-size:12px">
              <div style="display:flex;justify-content:space-between">
                <span>本月当前已耗：<strong>${formatEur(ctx.month_eur)}</strong>（执行后预计占月预算 <strong>${monthAfterPct}%</strong>）</span>
                <span class="oih-bgt-mono">月上限 €${Number(ctx.monthly_cap_eur).toFixed(2)}</span>
              </div>
              <div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${monthAfterPct >= 100 ? "danger" : (monthAfterPct >= 80 ? "warn" : "")}" style="width:${monthAfterPct}%"></div></div>
            </div>
          ` : ""}
        </div>
        <div class="oih-bgt-foot">
          <button type="button" class="oih-bgt-btn" data-bgt-cancel="1">取消任务</button>
          <button type="button" class="oih-bgt-btn primary" data-bgt-approve="1">✅ 确认支出（保守上界 ${formatEur(highEur)}）并执行</button>
        </div>
      </div>
    `;

    const cleanup = (val) => {
      backdrop.remove();
      resolve(val);
    };
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop || e.target.closest("[data-bgt-cancel]")) cleanup(false);
      else if (e.target.closest("[data-bgt-approve]")) cleanup(true);
    });
    document.body.appendChild(backdrop);
  });
}

export function openCostDetailModal(costObj) {
  if (!costObj) return;
  const existing = document.getElementById("oih-bgt-detail-backdrop");
  if (existing) existing.remove();

  const tokens = costObj.tokens || {};
  const byModel = Array.isArray(costObj.by_model) ? costObj.by_model : [];
  const byPurpose = Array.isArray(costObj.by_purpose) ? costObj.by_purpose : [];
  const calls = Array.isArray(costObj.calls) ? costObj.calls : [];
  const variance = Number(costObj.variance_eur || 0);
  const varSign = variance > 0 ? "+" : "";
  const actions = Array.isArray(costObj.budget_actions) ? costObj.budget_actions : [];

  const backdrop = document.createElement("div");
  backdrop.id = "oih-bgt-detail-backdrop";
  backdrop.className = "oih-bgt-backdrop";
  backdrop.innerHTML = `
    <div class="oih-bgt-dialog" role="dialog" aria-modal="true">
      <div class="oih-bgt-head">
        <div>
          <h3>🧾 LLM 实际调用成本明细</h3>
          <div class="oih-bgt-head-sub">${esc(costObj.label || costObj.task_type_label || costObj.task_type || "--")} · ${esc(formatTime(costObj.finished_at || costObj.started_at))} · 耗时 ${Number(costObj.elapsed_seconds || 0).toFixed(1)}s</div>
        </div>
        <button type="button" class="oih-bgt-close" data-bgt-close="1">×</button>
      </div>
      <div class="oih-bgt-body">
        ${(costObj.degraded_mode || costObj.hard_capped) ? `
          <div class="oih-bgt-alert ${costObj.hard_capped ? "danger" : ""}">
            <strong>${costObj.hard_capped ? "🛑 已触发批处理硬熔断上限" : "⚡ 已启用经济降级模式"}</strong>
            ${actions.length ? `（触发动作：${esc(actions.join(", "))}）` : ""}
          </div>
        ` : ""}
        <div class="oih-bgt-kpi-grid">
          <div class="oih-bgt-kpi">
            <div class="oih-bgt-kpi-lbl">实际产生费用</div>
            <div class="oih-bgt-kpi-val">${formatEur(costObj.actual_eur)}</div>
            <div class="oih-bgt-kpi-sub">≈ $${Number(costObj.actual_usd || 0).toFixed(4)} USD</div>
          </div>
          <div class="oih-bgt-kpi">
            <div class="oih-bgt-kpi-lbl">事前预估 vs 偏差</div>
            <div class="oih-bgt-kpi-val">${formatEur(costObj.estimated_eur)}</div>
            <div class="oih-bgt-kpi-sub">偏差 ${varSign}${formatEur(variance)}</div>
          </div>
          <div class="oih-bgt-kpi">
            <div class="oih-bgt-kpi-lbl">LLM 调用总次数</div>
            <div class="oih-bgt-kpi-val">${Number(costObj.total_calls || 0)}</div>
            <div class="oih-bgt-kpi-sub">${costObj.has_fallback_estimate ? "含少量字符回退估算" : "SDK usage_metadata 实测"}</div>
          </div>
          <div class="oih-bgt-kpi">
            <div class="oih-bgt-kpi-lbl">总 Token 消耗</div>
            <div class="oih-bgt-kpi-val">${formatTokens(tokens.total || 0)}</div>
            <div class="oih-bgt-kpi-sub">入 ${formatTokens(tokens.input)} / 出 ${formatTokens(tokens.output)}${tokens.thoughts ? ` / 思 ${formatTokens(tokens.thoughts)}` : ""}${tokens.embedding ? ` / 向量 ${formatTokens(tokens.embedding)}` : ""}</div>
          </div>
        </div>
        <h4 style="font-size:12.5px;font-weight:800;margin:8px 0 6px;color:var(--text-secondary)">按模型成本分布</h4>
        <table class="oih-bgt-table">
          <thead><tr><th>实际计费模型</th><th>调用次数</th><th>输入 Token</th><th>缓存命中</th><th>输出 / 思考 Token</th><th style="text-align:right">费用 €</th></tr></thead>
          <tbody>
            ${byModel.length ? byModel.map((m) => `
              <tr>
                <td class="oih-bgt-mono" style="font-weight:700">${esc(m.model)}</td>
                <td class="oih-bgt-mono">${Number(m.calls || 0)}</td>
                <td class="oih-bgt-mono">${formatTokens(m.input_tokens)}</td>
                <td class="oih-bgt-mono">${formatTokens(m.cached_input_tokens)}</td>
                <td class="oih-bgt-mono">${formatTokens(m.output_tokens)}${m.thoughts_tokens ? ` (+${formatTokens(m.thoughts_tokens)} 思)` : ""}</td>
                <td class="oih-bgt-mono" style="text-align:right;font-weight:800">${formatEur(m.cost_eur)}</td>
              </tr>
            `).join("") : `<tr><td colspan="6" style="text-align:center;color:var(--text-muted)">本次任务未产生付费模型调用（€0.00）</td></tr>`}
          </tbody>
        </table>
        ${byPurpose.length ? `
          <h4 style="font-size:12.5px;font-weight:800;margin:10px 0 6px;color:var(--text-secondary)">按业务环节成本分布</h4>
          <table class="oih-bgt-table">
            <thead><tr><th>业务环节</th><th>调用次数</th><th>输入 Token</th><th>输出 + 思考</th><th style="text-align:right">费用 €</th></tr></thead>
            <tbody>
              ${byPurpose.map((p) => `
                <tr>
                  <td>${esc(p.label || p.purpose)}</td>
                  <td class="oih-bgt-mono">${Number(p.calls || 0)}</td>
                  <td class="oih-bgt-mono">${formatTokens(p.input_tokens)}</td>
                  <td class="oih-bgt-mono">${formatTokens((p.output_tokens || 0) + (p.thoughts_tokens || 0))}</td>
                  <td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(p.cost_eur)}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        ` : ""}
        ${calls.length ? `
          <details style="margin-top:8px">
            <summary style="cursor:pointer;font-size:12px;font-weight:700;color:var(--text-secondary)">🔎 展开逐次调用明细（共 ${calls.length} 条${costObj.calls_truncated ? "，仅展示最新" : ""}）</summary>
            <table class="oih-bgt-table" style="margin-top:6px">
              <thead><tr><th>环节</th><th>模型</th><th>入 / 出(思)</th><th>耗时</th><th style="text-align:right">费用 €</th></tr></thead>
              <tbody>
                ${calls.map((c) => `
                  <tr>
                    <td>${esc(c.purpose_label || c.purpose)}${c.degraded_from ? ` <span class="oih-bgt-pill degraded">降级自 ${esc(c.degraded_from)}</span>` : ""}</td>
                    <td class="oih-bgt-mono">${esc(c.model)}</td>
                    <td class="oih-bgt-mono">${formatTokens(c.input_tokens)} / ${formatTokens(c.output_tokens)}${c.thoughts_tokens ? `(+${formatTokens(c.thoughts_tokens)})` : ""}</td>
                    <td class="oih-bgt-mono">${Number(c.latency_ms || 0)}ms</td>
                    <td class="oih-bgt-mono" style="text-align:right">${formatEur(c.cost_eur)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </details>
        ` : ""}
      </div>
      <div class="oih-bgt-foot">
        <button type="button" class="oih-bgt-btn" data-bgt-open-center="1">📊 打开预算中心</button>
        <button type="button" class="oih-bgt-btn primary" data-bgt-close="1">关闭</button>
      </div>
    </div>
  `;

  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop || e.target.closest("[data-bgt-close]")) {
      backdrop.remove();
    } else if (e.target.closest("[data-bgt-open-center]")) {
      backdrop.remove();
      openBudgetCenterModal();
    }
  });
  document.body.appendChild(backdrop);
}

export function notifyTaskCost(costObj) {
  if (!costObj) return;
  _lastTaskCost = costObj;
  const prev = document.getElementById("oih-cost-toast");
  if (prev) prev.remove();

  const el = document.createElement("div");
  el.id = "oih-cost-toast";
  el.className = "oih-cost-toast";
  el.innerHTML = `
    <span>💰 <strong>${esc(costObj.task_type_label || costObj.label || "LLM 任务")}</strong> 实际消耗 <strong class="oih-bgt-mono" style="color:var(--accent-brand-tint)">${formatEur(costObj.actual_eur)}</strong>（${Number(costObj.total_calls || 0)} 次调用）</span>
    <button type="button" data-ct-detail="1">查看明细</button>
    <button type="button" class="oih-ct-x" data-ct-close="1" title="关闭">×</button>
  `;
  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-ct-detail]")) {
      el.remove();
      openCostDetailModal(costObj);
    } else if (e.target.closest("[data-ct-close]")) {
      el.remove();
    }
  });
  document.body.appendChild(el);
  setTimeout(() => {
    if (el.parentNode) el.remove();
  }, 8500);
  refreshBudgetBadge();
}

export function updateBudgetBadge(summary) {
  if (!summary || typeof summary !== "object") return;
  _lastBudgetSummary = summary;
  const monthEur = Number(summary.month_eur || 0);
  const monthCap = Number(summary.monthly_cap_eur || 30);
  const ratio = Number(summary.monthly_ratio || (monthCap > 0 ? monthEur / monthCap : 0));
  document.querySelectorAll("[data-oih-budget-badge='1'], #btn-open-budget").forEach((btn) => {
    btn.textContent = `💰 €${monthEur.toFixed(2)} / €${monthCap.toFixed(0)}`;
    btn.title = `本月 LLM 消耗 €${monthEur.toFixed(4)} / 月上限 €${monthCap.toFixed(2)}（今日 €${Number(summary.today_eur || 0).toFixed(4)}）· 点击打开预算中心`;
    btn.classList.remove("warn", "danger");
    if (ratio >= 1.0) btn.classList.add("danger");
    else if (ratio >= 0.8) btn.classList.add("warn");
  });
}

export async function refreshBudgetBadge() {
  try {
    const sum = await apiFetch("/api/budget/summary?recent_limit=5", { silentCost: true, skipBudgetConfirm: true });
    updateBudgetBadge(sum);
    return sum;
  } catch {
    return null;
  }
}

function renderPolicyFormHtml(curPolicy) {
  const bp = curPolicy.batch_policy || {};
  const pricing = curPolicy.pricing_usd_per_1m || {};
  const editableModels = Object.keys(pricing).filter((k) => !k.startsWith("_"));
  return `
    <form id="oih-bgt-policy-form">
      <h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary);margin-bottom:8px">1. 全局确认门禁与批处理限额</h4>
      <div class="oih-bgt-form-grid">
        <div class="oih-bgt-field"><label>交互确认阈值（€）</label><input type="number" step="0.05" min="0.05" name="confirm_threshold_eur" value="${Number(curPolicy.confirm_threshold_eur || 1).toFixed(2)}" /></div>
        <div class="oih-bgt-field"><label>USD → EUR 结算汇率</label><input type="number" step="0.01" min="0.1" name="usd_to_eur_rate" value="${Number(curPolicy.usd_to_eur_rate || 0.92).toFixed(3)}" /></div>
        <div class="oih-bgt-field">
          <label>每日定时批处理超预算策略</label>
          <select name="batch_strategy">
            <option value="auto_degrade" ${bp.strategy === "auto_degrade" ? "selected" : ""}>策略 A · 自动经济降级</option>
            <option value="strict_skip" ${bp.strategy === "strict_skip" ? "selected" : ""}>策略 B · 严格暂停等待补跑</option>
            <option value="cap_runtime" ${bp.strategy === "cap_runtime" ? "selected" : ""}>策略 C · 正常启动 + 硬截断</option>
          </select>
        </div>
        <div class="oih-bgt-field"><label>保守上界预估乘数</label><input type="number" step="0.05" min="1.0" max="2.5" name="upper_bound_multiplier" value="${Number(curPolicy.upper_bound_multiplier || 1.35).toFixed(2)}" /></div>
        <div class="oih-bgt-field"><label>单次 Daily 软警戒 / 硬上限（€）</label><div style="display:flex;gap:8px"><input type="number" step="0.1" min="0.1" name="daily_run_soft_warn_eur" value="${Number(bp.daily_run_soft_warn_eur || 1.0).toFixed(2)}" /><input type="number" step="0.1" min="0.1" name="daily_run_hard_cap_eur" value="${Number(bp.daily_run_hard_cap_eur || 1.5).toFixed(2)}" /></div></div>
        <div class="oih-bgt-field"><label>每日总上限 / 每月总上限（€）</label><div style="display:flex;gap:8px"><input type="number" step="0.5" min="0.5" name="daily_total_cap_eur" value="${Number(bp.daily_total_cap_eur || 3.0).toFixed(2)}" /><input type="number" step="1" min="1" name="monthly_total_cap_eur" value="${Number(bp.monthly_total_cap_eur || 30.0).toFixed(2)}" /></div></div>
        <div class="oih-bgt-field" style="grid-column:1 / -1"><label>预算告警 Webhook URL（经 SSRF 防护校验）</label><input type="url" name="alert_webhook_url" value="${esc(curPolicy.alert_webhook_url || "")}" placeholder="https://hooks.slack.com/..." /></div>
      </div>
      <h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary);margin:12px 0 6px">2. 定时任务降本与语义过滤策略</h4>
      <div class="oih-bgt-form-grid">
        <div class="oih-bgt-field"><label>定时任务默认检索天数</label><input type="number" step="1" min="1" max="7" name="daily_search_days" value="${Number(bp.daily_search_days ?? 1)}" /></div>
        <div class="oih-bgt-field"><label>语义余弦噪音过滤阈值</label><input type="number" step="0.01" min="0" max="0.95" name="daily_noise_cosine_threshold" value="${Number(bp.daily_noise_cosine_threshold ?? 0.55).toFixed(2)}" /></div>
        <div class="oih-bgt-field"><label>高度重复判定余弦阈值</label><input type="number" step="0.01" min="0.75" max="0.99" name="daily_high_dup_similarity_threshold" value="${Number(bp.daily_high_dup_similarity_threshold ?? 0.90).toFixed(2)}" /></div>
        <div class="oih-bgt-field"><label>单卡片最大信源 / 搜索深度</label><div style="display:flex;gap:8px"><input type="number" step="1" min="2" max="15" name="daily_max_sources_per_card" value="${Number(bp.daily_max_sources_per_card ?? 5)}" style="width:82px" /><select name="daily_tavily_open_web_depth" style="flex:1"><option value="basic" ${(bp.daily_tavily_open_web_depth || "basic") === "basic" ? "selected" : ""}>basic</option><option value="advanced" ${bp.daily_tavily_open_web_depth === "advanced" ? "selected" : ""}>advanced</option></select></div></div>
        <div class="oih-bgt-field"><label>Vendor 车道轮询频率</label><select name="daily_vendor_lane_schedule"><option value="alternate_days" ${(bp.daily_vendor_lane_schedule || "alternate_days") === "alternate_days" ? "selected" : ""}>隔日轮询</option><option value="weekly" ${bp.daily_vendor_lane_schedule === "weekly" ? "selected" : ""}>按周轮询</option><option value="daily" ${bp.daily_vendor_lane_schedule === "daily" ? "selected" : ""}>每日执行</option><option value="off" ${bp.daily_vendor_lane_schedule === "off" ? "selected" : ""}>关闭</option></select></div>
        <div class="oih-bgt-field"><label>双 Tab 全量预生成重要度门槛</label><select name="daily_pregen_detail_min_importance"><option value="4" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 4 ? "selected" : ""}>★4–5 + 当日增量</option><option value="5" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 5 ? "selected" : ""}>仅 ★5 + 当日增量</option><option value="3" ${Number(bp.daily_pregen_detail_min_importance ?? 4) === 3 ? "selected" : ""}>★3–5 + 当日增量</option></select></div>
        <div class="oih-bgt-field" style="grid-column:1 / -1;display:flex;flex-wrap:wrap;gap:12px">
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" name="daily_block_stale_merge" ${bp.daily_block_stale_merge !== false ? "checked" : ""} /> 阻断陈旧信源合并</label>
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" name="daily_high_dup_official_only" ${bp.daily_high_dup_official_only !== false ? "checked" : ""} /> 高度重复仅保留官方渠道</label>
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" name="daily_pregen_tiered_enabled" ${bp.daily_pregen_tiered_enabled !== false ? "checked" : ""} /> 启用双 Tab 分级预生成</label>
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" name="daily_allow_gemini_grounding" ${bp.daily_allow_gemini_grounding === true ? "checked" : ""} /> 允许定时任务启用 Grounding</label>
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" name="interactive_allow_gemini_grounding" ${bp.interactive_allow_gemini_grounding !== false ? "checked" : ""} /> 允许交互触发启用 Grounding</label>
        </div>
      </div>
      <h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary);margin:10px 0 6px">3. 模型单价基准表（USD / 1M tokens）</h4>
      <table class="oih-bgt-table">
        <thead><tr><th>模型名</th><th>输入 $/1M</th><th>输出/思考 $/1M</th><th>缓存输入 $/1M</th></tr></thead>
        <tbody>
          ${editableModels.map((m) => {
            const sp = pricing[m] || {};
            return `<tr><td class="oih-bgt-mono" style="font-weight:700">${esc(m)}</td><td><input type="number" step="0.01" min="0" data-price-model="${esc(m)}" data-price-field="input" value="${Number(sp.input || 0)}" style="width:92px" /></td><td><input type="number" step="0.05" min="0" data-price-model="${esc(m)}" data-price-field="output" value="${Number(sp.output || 0)}" style="width:92px" /></td><td><input type="number" step="0.005" min="0" data-price-model="${esc(m)}" data-price-field="cached_input" value="${Number(sp.cached_input || 0)}" style="width:92px" /></td></tr>`;
          }).join("")}
        </tbody>
      </table>
      <div style="display:flex;justify-content:flex-end;margin-top:8px"><button type="submit" class="oih-bgt-btn primary">💾 保存预算策略与单价表</button></div>
    </form>
  `;
}

export async function openBudgetCenterModal(initialTab = "overview") {
  const existing = document.getElementById("oih-bgt-center-backdrop");
  if (existing) existing.remove();

  const backdrop = document.createElement("div");
  backdrop.id = "oih-bgt-center-backdrop";
  backdrop.className = "oih-bgt-backdrop";
  backdrop.innerHTML = `
    <div class="oih-bgt-dialog" role="dialog" aria-modal="true">
      <div class="oih-bgt-head">
        <div>
          <h3>💰 LLM 预算管理中心</h3>
          <div class="oih-bgt-head-sub">事前保守上界预测拦截 · 事后 Token 实测核算 · 每日批处理策略自动降级</div>
        </div>
        <button type="button" class="oih-bgt-close" data-bgt-close="1">×</button>
      </div>
      <div class="oih-bgt-body" id="oih-bgt-center-body">
        <div style="padding:30px;text-align:center;color:var(--text-muted)">⏳ 正在加载预算统计与策略配置...</div>
      </div>
      <div class="oih-bgt-foot">
        <button type="button" class="oih-bgt-btn" id="oih-bgt-refresh-btn">🔄 刷新数据</button>
        <button type="button" class="oih-bgt-btn primary" data-bgt-close="1">关闭</button>
      </div>
    </div>
  `;

  let activeTab = initialTab;
  let curSummary = null;
  let curPolicy = null;

  async function loadAndRender() {
    const body = backdrop.querySelector("#oih-bgt-center-body");
    try {
      const [sum, pol] = await Promise.all([
        apiFetch("/api/budget/summary?recent_limit=40", { silentCost: true, skipBudgetConfirm: true }),
        apiFetch("/api/budget/policy", { silentCost: true, skipBudgetConfirm: true }),
      ]);
      curSummary = sum;
      curPolicy = pol;
      updateBudgetBadge(sum);
      renderBody();
    } catch (err) {
      if (body) body.innerHTML = `<div class="oih-bgt-alert danger">加载预算数据失败：${esc(err.message)}</div>`;
    }
  }

  function renderBody() {
    const body = backdrop.querySelector("#oih-bgt-center-body");
    if (!body || !curSummary || !curPolicy) return;
    const bp = curPolicy.batch_policy || {};
    const mPct = Math.min(100, Math.round(Number(curSummary.monthly_ratio || 0) * 100));
    const dPct = Math.min(100, Math.round(Number(curSummary.daily_ratio || 0) * 100));
    const series = Array.isArray(curSummary.daily_series_14d) ? curSummary.daily_series_14d : [];
    const maxDay = Math.max(0.05, ...series.map((d) => Number(d.total_eur || 0)));
    const alerts = Array.isArray(curSummary.alerts) ? curSummary.alerts : [];
    const ledger = Array.isArray(curSummary.recent_ledger) ? curSummary.recent_ledger : [];
    const byTask = Array.isArray(curSummary.by_task_type) ? curSummary.by_task_type : [];
    const byModel = Array.isArray(curSummary.by_model) ? curSummary.by_model : [];
    const lastDaily = curSummary.last_daily_job;

    let tabContent = "";
    if (activeTab === "overview") {
      tabContent = `
        ${alerts.map((a) => `<div class="oih-bgt-alert ${a.level === "danger" ? "danger" : ""}">${a.level === "danger" ? "🛑" : "⚠️"} ${esc(a.message)}</div>`).join("")}
        <div class="oih-bgt-kpi-grid">
          <div class="oih-bgt-kpi"><div class="oih-bgt-kpi-lbl">本月累计消耗</div><div class="oih-bgt-kpi-val">${formatEur(curSummary.month_eur)}</div><div class="oih-bgt-kpi-sub">上限 €${Number(curSummary.monthly_cap_eur || 30).toFixed(2)} (${mPct}%)</div><div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${mPct >= 100 ? "danger" : (mPct >= 80 ? "warn" : "")}" style="width:${mPct}%"></div></div></div>
          <div class="oih-bgt-kpi"><div class="oih-bgt-kpi-lbl">今日累计消耗</div><div class="oih-bgt-kpi-val">${formatEur(curSummary.today_eur)}</div><div class="oih-bgt-kpi-sub">日上限 €${Number(curSummary.daily_cap_eur || 3).toFixed(2)} · ${Number(curSummary.today_calls || 0)} 次调用</div><div class="oih-bgt-bar"><div class="oih-bgt-bar-fill ${dPct >= 100 ? "danger" : (dPct >= 80 ? "warn" : "")}" style="width:${dPct}%"></div></div></div>
          <div class="oih-bgt-kpi"><div class="oih-bgt-kpi-lbl">定时批处理 / 手动交互</div><div class="oih-bgt-kpi-val" style="font-size:15px">${formatEur((curSummary.by_trigger_source || {}).scheduled || 0)} / ${formatEur((curSummary.by_trigger_source || {}).interactive || 0)}</div><div class="oih-bgt-kpi-sub">策略：${esc(bp.strategy || "auto_degrade")}</div></div>
          <div class="oih-bgt-kpi"><div class="oih-bgt-kpi-lbl">交互确认门禁阈值</div><div class="oih-bgt-kpi-val">€${Number(curPolicy.confirm_threshold_eur || 1).toFixed(2)}</div><div class="oih-bgt-kpi-sub">上界 ×${Number(curPolicy.upper_bound_multiplier || 1.35).toFixed(2)}</div></div>
        </div>
        ${lastDaily ? `<div class="oih-bgt-alert ${lastDaily.hard_capped ? "danger" : (lastDaily.degraded_mode ? "" : "ok")}"><strong>⏰ 最近一次每日批处理：</strong>${esc(formatTime(lastDaily.finished_at))} · 实耗 <strong class="oih-bgt-mono">${formatEur(lastDaily.actual_eur)}</strong></div>` : ""}
        <div style="display:flex;justify-content:space-between;align-items:center;margin:6px 0"><h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary)">近 14 天每日成本趋势（€）</h4><span style="font-size:11px;color:var(--text-muted)"><span style="color:var(--status-info)">■</span> 定时 &nbsp; <span style="color:var(--accent-brand)">■</span> 交互</span></div>
        <div class="oih-bgt-chart">
          ${series.map((d) => {
            const sH = Math.round((Number(d.scheduled_eur || 0) / maxDay) * 68);
            const iH = Math.round((Number(d.interactive_eur || 0) / maxDay) * 68);
            return `<div class="oih-bgt-col" title="${esc(d.date)} · ${formatEur(d.total_eur)}"><div class="oih-bgt-col-stack" style="height:${Math.max(2, sH + iH)}px">${sH > 0 ? `<div class="oih-bgt-seg-sched" style="height:${sH}px"></div>` : ""}${iH > 0 ? `<div class="oih-bgt-seg-inter" style="height:${iH}px"></div>` : ""}</div><div class="oih-bgt-col-lbl">${esc(String(d.date || "").slice(5))}</div></div>`;
          }).join("")}
        </div>
        <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px">
          <div><h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary);margin-bottom:6px">按任务类型分布</h4><table class="oih-bgt-table"><thead><tr><th>任务</th><th>次数</th><th style="text-align:right">€</th></tr></thead><tbody>${byTask.length ? byTask.map((t) => `<tr><td>${esc(t.label || t.task_type)}</td><td class="oih-bgt-mono">${Number(t.tasks || 0)}</td><td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(t.cost_eur)}</td></tr>`).join("") : `<tr><td colspan="3" style="text-align:center;color:var(--text-muted)">暂无记录</td></tr>`}</tbody></table></div>
          <div><h4 style="font-size:12.5px;font-weight:800;color:var(--text-secondary);margin-bottom:6px">按模型分布</h4><table class="oih-bgt-table"><thead><tr><th>模型</th><th>调用</th><th style="text-align:right">€</th></tr></thead><tbody>${byModel.length ? byModel.map((m) => `<tr><td class="oih-bgt-mono">${esc(m.model)}</td><td class="oih-bgt-mono">${Number(m.calls || 0)}</td><td class="oih-bgt-mono" style="text-align:right;font-weight:700">${formatEur(m.cost_eur)}</td></tr>`).join("") : `<tr><td colspan="3" style="text-align:center;color:var(--text-muted)">暂无记录</td></tr>`}</tbody></table></div>
        </div>
      `;
    } else if (activeTab === "ledger") {
      tabContent = `
        <div style="font-size:12px;color:var(--text-muted);margin-bottom:8px">点击任意任务行可查看该次任务的完整模型与业务环节调用明细：</div>
        <table class="oih-bgt-table">
          <thead><tr><th>完成时间</th><th>来源</th><th>任务</th><th>调用</th><th>预估 €</th><th style="text-align:right">实际 €</th><th>状态</th></tr></thead>
          <tbody>
            ${ledger.length ? ledger.map((r, idx) => `<tr class="clickable" data-ledger-idx="${idx}"><td class="oih-bgt-mono" style="font-size:11px">${esc(formatTime(r.finished_at || r.started_at))}</td><td><span class="oih-bgt-pill ${r.trigger_source === "scheduled" ? "scheduled" : "interactive"}">${r.trigger_source === "scheduled" ? "⏰ 定时" : "👆 交互"}</span></td><td>${esc(r.label || r.task_type_label || r.task_type)}</td><td class="oih-bgt-mono">${Number(r.total_calls || 0)}</td><td class="oih-bgt-mono" style="color:var(--text-muted)">${formatEur(r.estimated_eur)}</td><td class="oih-bgt-mono" style="text-align:right;font-weight:800">${formatEur(r.actual_eur)}</td><td>${r.hard_capped ? `<span class="oih-bgt-pill capped">硬熔断</span>` : (r.degraded_mode ? `<span class="oih-bgt-pill degraded">经济降级</span>` : `<span class="oih-bgt-pill">${esc(r.status || "ok")}</span>`)}</td></tr>`).join("") : `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px">本月尚未产生 LLM 调用账单</td></tr>`}
          </tbody>
        </table>
      `;
    } else {
      tabContent = renderPolicyFormHtml(curPolicy);
    }

    body.innerHTML = `
      <div class="oih-bgt-tabs">
        <button type="button" class="oih-bgt-tab ${activeTab === "overview" ? "active" : ""}" data-tab="overview">📊 预算总览</button>
        <button type="button" class="oih-bgt-tab ${activeTab === "ledger" ? "active" : ""}" data-tab="ledger">🧾 任务账单流水 (${ledger.length})</button>
        <button type="button" class="oih-bgt-tab ${activeTab === "policy" ? "active" : ""}" data-tab="policy">⚙️ 策略与单价设置</button>
      </div>
      ${tabContent}
    `;

    body.querySelectorAll(".oih-bgt-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTab = btn.getAttribute("data-tab") || "overview";
        renderBody();
      });
    });
    body.querySelectorAll("tr[data-ledger-idx]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const idx = Number(tr.getAttribute("data-ledger-idx"));
        if (ledger[idx]) openCostDetailModal(ledger[idx]);
      });
    });

    const form = body.querySelector("#oih-bgt-policy-form");
    if (form) {
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(form);
        const pricingPatch = {};
        form.querySelectorAll("input[data-price-model]").forEach((inp) => {
          const m = inp.getAttribute("data-price-model");
          const f = inp.getAttribute("data-price-field");
          if (!m || !f) return;
          pricingPatch[m] = pricingPatch[m] || {};
          pricingPatch[m][f] = Number(inp.value || 0);
        });
        const payload = {
          confirm_threshold_eur: Number(fd.get("confirm_threshold_eur") || 1.0),
          usd_to_eur_rate: Number(fd.get("usd_to_eur_rate") || 0.92),
          upper_bound_multiplier: Number(fd.get("upper_bound_multiplier") || 1.35),
          alert_webhook_url: String(fd.get("alert_webhook_url") || "").trim(),
          batch_policy: {
            strategy: String(fd.get("batch_strategy") || "auto_degrade"),
            daily_run_soft_warn_eur: Number(fd.get("daily_run_soft_warn_eur") || 1.0),
            daily_run_hard_cap_eur: Number(fd.get("daily_run_hard_cap_eur") || 1.5),
            daily_total_cap_eur: Number(fd.get("daily_total_cap_eur") || 3.0),
            monthly_total_cap_eur: Number(fd.get("monthly_total_cap_eur") || 30.0),
            daily_search_days: Number(fd.get("daily_search_days") || 1),
            daily_noise_cosine_threshold: Number(fd.get("daily_noise_cosine_threshold") ?? 0.55),
            daily_high_dup_similarity_threshold: Number(fd.get("daily_high_dup_similarity_threshold") || 0.90),
            daily_max_sources_per_card: Number(fd.get("daily_max_sources_per_card") || 5),
            daily_tavily_open_web_depth: String(fd.get("daily_tavily_open_web_depth") || "basic"),
            daily_vendor_lane_schedule: String(fd.get("daily_vendor_lane_schedule") || "alternate_days"),
            daily_pregen_detail_min_importance: Number(fd.get("daily_pregen_detail_min_importance") || 4),
            daily_block_stale_merge: Boolean(form.querySelector('input[name="daily_block_stale_merge"]')?.checked),
            daily_high_dup_official_only: Boolean(form.querySelector('input[name="daily_high_dup_official_only"]')?.checked),
            daily_pregen_tiered_enabled: Boolean(form.querySelector('input[name="daily_pregen_tiered_enabled"]')?.checked),
            daily_allow_gemini_grounding: Boolean(form.querySelector('input[name="daily_allow_gemini_grounding"]')?.checked),
            interactive_allow_gemini_grounding: Boolean(form.querySelector('input[name="interactive_allow_gemini_grounding"]')?.checked),
          },
          pricing_usd_per_1m: pricingPatch,
        };
        try {
          await apiFetch("/api/budget/policy", {
            method: "PUT", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload), silentCost: true, skipBudgetConfirm: true,
          });
          showToast("预算策略与模型单价已保存并立即生效", "success");
          await loadAndRender();
        } catch (err) {
          showToast(`保存策略失败: ${err.message}`, "error");
        }
      });
    }
  }

  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop || e.target.closest("[data-bgt-close]")) backdrop.remove();
    else if (e.target.closest("#oih-bgt-refresh-btn")) loadAndRender();
  });
  document.body.appendChild(backdrop);
  await loadAndRender();
}

export function mountSubpageBudgetBadge() {
  const navActions = document.querySelector(".subpage-nav-actions");
  if (!navActions || navActions.querySelector("[data-oih-budget-badge='1']")) return;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "oih-budget-badge-btn";
  btn.setAttribute("data-oih-budget-badge", "1");
  btn.textContent = "💰 预算";
  btn.addEventListener("click", () => openBudgetCenterModal());
  navActions.insertBefore(btn, navActions.firstChild);
  refreshBudgetBadge();
}

registerBudgetHooks({ openBudgetConfirmModal, notifyTaskCost });
