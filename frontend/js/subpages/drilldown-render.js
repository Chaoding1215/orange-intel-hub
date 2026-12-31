/**
 * Drilldown Subpage Renderer: Entity cards, timeline, consistency & conflict panels,
 * 100% authentic original_url citations, and global history table.
 * Zero bare Hex literals; uses semantic design tokens.
 */

import { esc, jsArg, safeHttpUrl } from "../core/api.js";
import { buildAuditUrl, buildDrilldownUrl, renderMarkdownRich } from "../core/workbench-shell.js";

export const DD_VERDICT_META = {
  CONSISTENT_EVOLUTION: { label: "一致性演进为主基调", icon: "🟢", badgeCls: "badge-active" },
  CONFLICT_OR_SHIFT: { label: "存在明显矛盾冲突 / 立场转向", icon: "🔴", badgeCls: "badge-expired" },
  MIXED_EVOLUTION: { label: "总体延续但局部口径分化", icon: "🟠", badgeCls: "badge-watching" },
  INSUFFICIENT_HISTORY: { label: "过去一年历史样本偏少（已建立基线）", icon: "⚪", badgeCls: "badge-cooling" },
};

export const DD_POLARITY_LABELS = {
  SUPPORTIVE: "积极推进",
  CAUTIOUS: "审慎观望",
  CRITICAL: "质疑 / 警示",
  NEUTRAL: "客观中性",
  MIXED: "双向平衡",
};

export const DD_SHIFT_LABELS = {
  REVERSAL: "立场反转",
  SOFTENING: "口径软化",
  ESCALATION: "措辞升级",
  SCOPE_CHANGE: "边界调整",
};

export function renderCitationsInline(citations) {
  const list = citations || [];
  if (!list.length) return "";
  return `
    <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:6px">
      ${list
        .map((c) => {
          const originTag =
            c.source_origin === "CURRENT_SOURCE" ? "锚点" : c.source_origin === "ARCHIVE" ? "归档" : "联网";
          const label = `[${c.evidence_id}] ${originTag} · ${c.source_name || "Source"}${c.published_date ? ` (${c.published_date})` : ""}`;
          const safeUrl = safeHttpUrl(c.original_url);
          if (safeUrl) {
            return `<a class="source-pill" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" title="${esc(c.title || "")}">${esc(label)} ↗</a>`;
          }
          if (c.event_id) {
            return `<a class="source-pill" href="${esc(buildAuditUrl(c.event_id))}">${esc(label)}</a>`;
          }
          return `<span class="source-pill">${esc(label)}</span>`;
        })
        .join("")}
    </div>
  `;
}

export function renderDrilldownEntitiesHtml(ext, selectedEntities) {
  if (!ext || !ext.entities || !ext.entities.length) return "";
  const modeBadge =
    ext.analysis_mode === "llm"
      ? `<span class="badge badge-active">✨ Gemini 深度语义识别</span>`
      : `<span class="badge badge-cooling">⚡ 规则引擎本地提炼</span>`;
  const kwHtml = (ext.topic_keywords || []).map((k) => `<span class="kw-chip">${esc(k)}</span>`).join("");

  const cardsHtml = ext.entities
    .map((ent) => {
      const isSel = selectedEntities.has(ent.entity_name);
      const typeIcon = ent.entity_type === "PERSON" ? "👤 自然人" : "🏢 实体单位";
      const polLabel = DD_POLARITY_LABELS[ent.stance_polarity] || ent.stance_polarity || "客观中性";
      return `
        <div class="dd-entity-card ${isSel ? "selected" : ""}">
          <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin-bottom:6px">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-weight:800;font-size:13px;color:var(--text-primary)">
              <input type="checkbox" ${isSel ? "checked" : ""} onchange="toggleDrilldownEntitySelection(${jsArg(ent.entity_name)}, this.checked)" />
              <span>${esc(ent.entity_name)}</span>
            </label>
            <span class="badge badge-dim">${typeIcon}</span>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:6px">
            ${ent.role_or_title ? `<span class="badge badge-watching">${esc(ent.role_or_title)}</span>` : ""}
            <span class="badge badge-official">立场: ${esc(polLabel)}</span>
          </div>
          <div style="font-size:12px;color:var(--text-secondary);line-height:1.5">${esc(ent.core_stance || "")}</div>
          ${ent.evidence_quote ? `<div style="margin-top:6px;font-size:11px;color:var(--text-muted);border-left:2px solid var(--border-strong);padding-left:7px;font-style:italic">“${esc(ent.evidence_quote.slice(0, 140))}${ent.evidence_quote.length > 140 ? "…" : ""}”</div>` : ""}
        </div>
      `;
    })
    .join("");

  return `
    <div class="panel-card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <div style="font-size:13.5px;font-weight:800">① 指定信源核心共识与关键实体识别（已勾选 ${selectedEntities.size} 个钻取对象）</div>
        <div style="display:flex;gap:6px;align-items:center">${modeBadge}</div>
      </div>
      <div style="background:var(--bg-elevated);border:1px solid var(--border-subtle);border-radius:6px;padding:10px 12px;font-size:12.5px;margin-bottom:8px">
        <div><strong>聚焦话题：</strong>${esc(ext.topic_focus || "--")}</div>
        <div style="margin-top:4px;color:var(--text-secondary)"><strong>信源核心共识：</strong>${esc(ext.source_core_consensus || "--")}</div>
        ${kwHtml ? `<div style="margin-top:6px;display:flex;gap:5px;flex-wrap:wrap;align-items:center"><span style="font-size:11px;color:var(--text-muted)">历史检索词：</span>${kwHtml}</div>` : ""}
      </div>
      <div class="dd-entity-grid">${cardsHtml}</div>
    </div>
  `;
}

export function renderDrilldownReportHtml(report, { activeEntityIdx = 0, showMd = false } = {}) {
  if (!report) return "";
  if (showMd) {
    return `<div class="panel-card"><div class="md-reader">${renderMarkdownRich(report.markdown || "")}</div></div>`;
  }
  const reports = report.entity_reports || [];
  if (!reports.length) {
    return `<div class="empty-state">未能从目标信源中提取可追溯实体，请尝试填写「自定义聚焦话题」后重试。</div>`;
  }

  const activeIdx = Math.min(activeEntityIdx || 0, reports.length - 1);
  const cur = reports[activeIdx];
  const overallMeta = DD_VERDICT_META[report.overall_verdict] || DD_VERDICT_META.INSUFFICIENT_HISTORY;
  const curMeta = DD_VERDICT_META[cur.evolution_verdict] || DD_VERDICT_META.INSUFFICIENT_HISTORY;

  const tabsHtml = reports
    .map((r, i) => {
      const vm = DD_VERDICT_META[r.evolution_verdict] || { icon: "📌" };
      const etIcon = r.entity_type === "PERSON" ? "👤" : "🏢";
      return `
        <button type="button" class="dd-entity-tab ${i === activeIdx ? "active" : ""}" onclick="selectDrilldownEntityTab(${i})">
          <span>${etIcon} ${esc(r.entity_name)}</span>
          <span>${vm.icon}</span>
          <span style="opacity:0.78;font-size:11px">(${(r.timeline || []).length}节点)</span>
        </button>
      `;
    })
    .join("");

  const timelineHtml = (cur.timeline || [])
    .map((node) => {
      const originBadge = node.is_current_source
        ? `<span class="badge badge-active">★ 当前活跃信源</span>`
        : node.source_origin === "ARCHIVE"
          ? `<span class="badge badge-watching">📚 历史归档</span>`
          : `<span class="badge badge-private">🌐 联网追溯</span>`;
      const safeUrl = safeHttpUrl(node.original_url);
      const srcLink = safeUrl
        ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" style="font-size:11.5px;font-weight:700">${esc(node.source_name || "Source")} ↗</a>`
        : node.event_id
          ? `<a href="${esc(buildAuditUrl(node.event_id))}" style="font-size:11.5px;font-weight:700">${esc(node.source_name || "归档卡片")}</a>`
          : `<span style="font-size:11.5px;color:var(--text-muted)">${esc(node.source_name || "Source")}</span>`;

      return `
        <div class="dd-tl-item ${node.is_current_source ? "is-anchor" : ""}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:5px">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span style="font-family:var(--font-mono);font-size:12px;font-weight:800;color:var(--text-primary)">${esc(node.date || "日期未明")}</span>
              <span class="badge badge-official">${esc(node.stance_tag || "阶段表态")}</span>
              ${originBadge}
            </div>
            <div>${srcLink}</div>
          </div>
          <div style="font-weight:800;font-size:13px;color:var(--text-primary);margin-bottom:4px">${esc(node.headline || "")}</div>
          <div style="font-size:12.5px;color:var(--text-secondary);line-height:1.55">${esc(node.stance_summary || "")}</div>
          ${node.quote ? `<div style="margin-top:6px;font-size:11.5px;color:var(--text-secondary);background:var(--bg-elevated);border-left:2px solid var(--border-strong);padding:5px 8px;border-radius:4px;font-style:italic">“${esc(node.quote)}”</div>` : ""}
        </div>
      `;
    })
    .join("");

  const cons = cur.consistency_analysis || {};
  const showConsistency =
    cur.evolution_verdict === "CONSISTENT_EVOLUTION" ||
    cur.evolution_verdict === "MIXED_EVOLUTION" ||
    (cons.milestones && cons.milestones.length) ||
    (cons.key_viewpoint_phrases && cons.key_viewpoint_phrases.length);

  const consistencyHtml = showConsistency
    ? `
      <div class="panel-card" style="border-top:3px solid var(--status-success-bright)">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
          <strong style="font-size:13.5px;color:var(--status-success-text)">③ 一致性演进提炼：关键里程碑与观点短语</strong>
          <span class="badge badge-active">点击短语即可复制引用</span>
        </div>
        ${cons.core_thread ? `<div style="font-size:12.5px;color:var(--text-primary);background:var(--status-success-soft);padding:9px 12px;border-radius:6px;margin-bottom:8px"><strong>核心演进主线：</strong>${esc(cons.core_thread)}</div>` : ""}
        ${
          cons.key_viewpoint_phrases && cons.key_viewpoint_phrases.length
            ? `
              <div class="filter-label">凝练观点短语</div>
              <div class="dd-phrase-wall">
                ${cons.key_viewpoint_phrases.map((p) => `<button type="button" class="dd-phrase-chip" onclick="copyPhraseChip(${jsArg(p)})" title="点击复制短语">“${esc(p)}”</button>`).join("")}
              </div>
            `
            : ""
        }
        ${
          cons.milestones && cons.milestones.length
            ? `
              <div class="filter-label">关键演进里程碑（${cons.milestones.length}）</div>
              <div class="dd-milestone-grid">
                ${cons.milestones
                  .map(
                    (ms) => `
                      <div class="dd-milestone-card">
                        <div style="font-family:var(--font-mono);font-size:11px;font-weight:700;color:var(--status-success)">${esc(ms.date || "阶段节点")}</div>
                        <div style="font-weight:800;font-size:12.5px;color:var(--text-primary);margin:3px 0">${esc(ms.milestone_title || "")}</div>
                        <div style="display:inline-block;background:var(--status-success-soft);color:var(--status-success-text);padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:700;margin:4px 0">「${esc(ms.viewpoint_phrase || "")}」</div>
                        <div style="font-size:12px;color:var(--text-secondary);margin-top:4px;line-height:1.5">${esc(ms.evolution_significance || "")}</div>
                        ${renderCitationsInline(ms.citations)}
                      </div>
                    `
                  )
                  .join("")}
              </div>
            `
            : ""
        }
      </div>
    `
    : "";

  const conf = cur.conflict_analysis || {};
  const showConflict =
    conf.has_material_conflict ||
    cur.evolution_verdict === "CONFLICT_OR_SHIFT" ||
    cur.evolution_verdict === "MIXED_EVOLUTION" ||
    (conf.conflict_points && conf.conflict_points.length) ||
    (conf.change_drivers && conf.change_drivers.length);

  const conflictHtml = showConflict
    ? `
      <div class="panel-card" style="border-top:3px solid var(--status-danger)">
        <strong style="font-size:13.5px;color:var(--status-danger-text);display:block;margin-bottom:8px">④ 矛盾冲突研判：观点变化原因与真实论据</strong>
        ${conf.conflict_summary ? `<div style="font-size:12.5px;color:var(--status-danger-text);background:var(--status-danger-soft);padding:9px 12px;border-radius:6px;margin-bottom:8px"><strong>核心冲突概述：</strong>${esc(conf.conflict_summary)}</div>` : ""}
        ${
          conf.prior_position || conf.current_position
            ? `
              <div class="dd-conflict-compare">
                <div class="dd-conflict-box prior">
                  <div style="font-size:11px;font-weight:800;color:var(--text-secondary);margin-bottom:4px">⏪ 早期立场基线</div>
                  <div>${esc(conf.prior_position || "—")}</div>
                </div>
                <div class="dd-conflict-box current">
                  <div style="font-size:11px;font-weight:800;color:var(--status-danger-text);margin-bottom:4px">⏩ 近期 / 当前立场</div>
                  <div>${esc(conf.current_position || "—")}</div>
                </div>
              </div>
            `
            : ""
        }
        ${
          conf.conflict_points && conf.conflict_points.length
            ? `
              <div class="filter-label">具体矛盾 / 转向对比点</div>
              ${conf.conflict_points
                .map(
                  (cp) => `
                    <div style="background:var(--status-danger-soft);border:1px solid var(--status-danger-border);border-radius:8px;padding:10px 12px;margin-bottom:8px;font-size:12px">
                      <div style="display:flex;align-items:center;gap:6px;margin-bottom:6px;flex-wrap:wrap">
                        <strong>${esc(cp.dimension || "分歧维度")}</strong>
                        <span class="badge badge-expired">${esc(DD_SHIFT_LABELS[cp.shift_type] || cp.shift_type || "口径变化")}</span>
                      </div>
                      <div style="margin-bottom:4px"><strong>早期（${esc(cp.earlier_date || "前期")}）：</strong>${esc(cp.earlier_statement || "")}${renderCitationsInline(cp.earlier_citations)}</div>
                      <div><strong>近期（${esc(cp.later_date || "当前")}）：</strong>${esc(cp.later_statement || "")}${renderCitationsInline(cp.later_citations)}</div>
                    </div>
                  `
                )
                .join("")}
            `
            : ""
        }
        ${
          conf.change_drivers && conf.change_drivers.length
            ? `
              <div class="filter-label" style="margin-top:8px">观点变化原因归因与论据支撑</div>
              ${conf.change_drivers
                .map(
                  (dr) => `
                    <div class="dd-driver-card">
                      <div style="display:flex;align-items:center;gap:6px;margin-bottom:5px">
                        <span class="badge" style="background:var(--accent-brand-soft);color:var(--accent-brand-text);border:1px solid var(--accent-brand-border-strong)">${esc(dr.driver_category || "变化动因")}</span>
                      </div>
                      <div style="font-size:12.5px;font-weight:700;color:var(--text-primary);margin-bottom:5px">${esc(dr.reason || "")}</div>
                      ${
                        dr.supporting_arguments && dr.supporting_arguments.length
                          ? `<ul style="margin:4px 0 4px 18px;font-size:12px;color:var(--text-secondary);line-height:1.55">${dr.supporting_arguments.map((arg) => `<li>${esc(arg)}</li>`).join("")}</ul>`
                          : ""
                      }
                      ${renderCitationsInline(dr.citations)}
                    </div>
                  `
                )
                .join("")}
            `
            : ""
        }
      </div>
    `
    : `
      <div style="padding:11px 14px;background:var(--bg-elevated);border:1px solid var(--border-subtle);border-radius:8px;font-size:12.5px;color:var(--text-secondary);margin-bottom:14px">
        ④ 冲突性排查结论：${esc(conf.conflict_summary || "过去一年未检出显著矛盾冲突或立场反转。")}
      </div>
    `;

  const evidenceRows = (cur.evidence_registry || [])
    .map((ev) => {
      const safeUrl = safeHttpUrl(ev.original_url);
      const link = safeUrl
        ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(ev.title || safeUrl)} ↗</a>`
        : ev.event_id
          ? `<a href="${esc(buildAuditUrl(ev.event_id))}">${esc(ev.title || ev.event_id)}</a>`
          : esc(ev.title || "");
      return `
        <tr>
          <td><code>${esc(ev.evidence_id)}</code></td>
          <td><code>${esc(ev.source_origin)}</code></td>
          <td style="font-family:var(--font-mono);font-size:11px">${esc(ev.published_date || "-")}</td>
          <td>${esc(ev.source_name || "")}</td>
          <td>${link}</td>
        </tr>
      `;
    })
    .join("");

  return `
    <div style="padding:11px 14px;background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:8px;font-size:13px;margin-bottom:10px">
      <strong>${overallMeta.icon} 综合钻取摘要：</strong>${esc(report.overall_summary || "")}
    </div>
    <div class="dd-entity-tabs">${tabsHtml}</div>
    <div class="dd-verdict-banner verdict-${esc(cur.evolution_verdict)}">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px">
        <div style="font-size:14.5px;font-weight:800">${curMeta.icon} ${esc(cur.entity_name)} · ${esc(curMeta.label)}</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;font-size:11.5px">
          <span class="badge badge-dim">置信度 ${Math.round(Number(cur.verdict_confidence || 0) * 100)}%</span>
          <span class="badge badge-watching">归档命中 ${(cur.evidence_stats || {}).archive_count || 0} 条</span>
          <span class="badge badge-private">联网溯源 ${(cur.evidence_stats || {}).web_trace_count || 0} 条</span>
        </div>
      </div>
      <div style="font-size:12.8px;color:var(--text-primary);line-height:1.55;margin-bottom:5px"><strong>时间线综述：</strong>${esc(cur.timeline_overview || "")}</div>
      <div style="font-size:12.2px;color:var(--text-secondary)"><strong>判定依据：</strong>${esc(cur.verdict_rationale || "")}</div>
    </div>
    <div class="panel-card">
      <strong style="font-size:13.5px;display:block;margin-bottom:6px">② 过去 ${report.lookback_days || 365} 天时间线发声与观点演进（共 ${(cur.timeline || []).length} 个节点）</strong>
      <div class="dd-timeline">${timelineHtml}</div>
    </div>
    ${consistencyHtml}
    ${conflictHtml}
    <details style="background:var(--bg-surface);border:1px solid var(--border-subtle);border-radius:10px;padding:12px 14px">
      <summary style="cursor:pointer;font-size:12.8px;font-weight:800;color:var(--text-primary)">
        📎 100% 真实溯源引用清单（${(cur.evidence_registry || []).length} 条原始证据）
      </summary>
      <div style="margin-top:10px;overflow-x:auto">
        <table class="archive-table">
          <thead><tr><th>编号</th><th>来源类型</th><th>日期</th><th>媒体 / 来源</th><th>标题与真实链接</th></tr></thead>
          <tbody>${evidenceRows}</tbody>
        </table>
      </div>
    </details>
  `;
}

export function renderGlobalHistoryTableHtml(items) {
  if (!items || !items.length) {
    return `<div class="empty-state">暂无历史定向钻取报告，请返回看板点击任意卡片上的「🔬 定向钻取」发起分析。</div>`;
  }
  return `
    <table class="archive-table">
      <thead><tr><th>生成时间</th><th>聚焦话题 / 实体</th><th>结论</th><th>操作</th></tr></thead>
      <tbody>
        ${items
          .map((it) => {
            const vm = DD_VERDICT_META[it.overall_verdict] || { icon: "📌", label: it.overall_verdict || "--" };
            return `
              <tr>
                <td style="font-family:var(--font-mono);font-size:11.5px">${esc(String(it.generated_at || "").slice(0, 16).replace("T", " "))}</td>
                <td><strong>${esc(it.topic_focus || it.event_id)}</strong><div style="font-size:11.5px;color:var(--text-muted)">${esc((it.entities || []).join(" · "))}</div></td>
                <td>${vm.icon} ${esc(vm.label)}</td>
                <td><a class="btn btn-xs btn-orange" href="${esc(buildDrilldownUrl(it.event_id || "", "", it.drilldown_id))}">打开报告</a></td>
              </tr>
            `;
          })
          .join("")}
      </tbody>
    </table>
  `;
}
