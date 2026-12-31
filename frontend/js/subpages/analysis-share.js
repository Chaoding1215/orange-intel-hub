/**
 * Analysis Share Card HTML / Plain-Text / Markdown Builders.
 * Re-exports Canvas 2D screenshot helper from analysis-share-canvas.js.
 */

import { esc, safeHttpUrl } from "../core/api.js";
import { clientFallbackPhrases, renderOutlookPhraseList, resolveHeadlineQuote } from "./analysis-render.js";
export { exportShareCardScreenshot, renderPureShareCardToPngBlob } from "./analysis-share-canvas.js";

function _resolveSources(ev, sources) {
  if (sources && sources.length) return sources;
  if (ev && ev.sources && ev.sources.length) return ev.sources;
  return [
    {
      source_name: ev && ev.source_name,
      original_url: ev && ev.original_url,
      published_at: (ev && (ev.published_at || ev.published_date)) || "",
    },
  ];
}

export function resolveShareSourceMeta(ev, sourcesList) {
  const primary = (sourcesList && sourcesList[0]) || {};
  const primaryName = primary.source_name || ev.source_name || "Orange / 主信源";
  const primaryUrl = primary.original_url || ev.original_url || "";
  const rawTime = primary.published_at || ev.published_at || ev.published_date || "";
  let sourceTime = ev.published_date || "";
  if (rawTime) {
    const s = String(rawTime).trim();
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s)) {
      sourceTime = `${s.slice(0, 16).replace("T", " ")} UTC`;
    } else {
      sourceTime = s.slice(0, 10) || sourceTime;
    }
  }
  const uniqueOthers = [
    ...new Set(
      (sourcesList || [])
        .slice(1)
        .map((s) => s.source_name)
        .filter((n) => n && n !== primaryName)
    ),
  ];
  const sourceDisplay = uniqueOthers.length
    ? `${primaryName}（另参考：${uniqueOthers.join("、")}）`
    : primaryName;
  return { primaryName, primaryUrl, sourceTime: sourceTime || "--", sourceDisplay };
}

export function extractShareNewsModel(ev, analysis) {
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
  const outlook = (analysis && analysis.strategic_outlook) || {};
  const sigText = (outlook.strategic_significance || ev.strategic_significance || "").trim();
  const impText = (outlook.future_impact || ev.future_impact || "").trim();
  const sigPhrases =
    Array.isArray(outlook.significance_phrases) && outlook.significance_phrases.length
      ? outlook.significance_phrases
      : clientFallbackPhrases(sigText, "战略价值");
  const impPhrases =
    Array.isArray(outlook.impact_phrases) && outlook.impact_phrases.length
      ? outlook.impact_phrases
      : clientFallbackPhrases(impText, "趋势研判");
  return { lead, bullets, sigPhrases, impPhrases };
}

export function buildPureShareCardHtml(ev, analysis, { sources = [], activeTab = "news" } = {}) {
  const sourcesList = _resolveSources(ev, sources);
  const quote = resolveHeadlineQuote(ev, analysis, sourcesList);
  const meta = resolveShareSourceMeta(ev, sourcesList);

  let pureBodyHtml = "";
  if (activeTab === "detail" && analysis && analysis.detail_ready && analysis.detail) {
    const detail = analysis.detail;
    const consensus = detail.consensus_points || [];
    const branches = detail.source_differences || [];
    const discrepancies = detail.discrepancies || [];

    const consensusBlock = consensus.length
      ? `
        <div style="margin-bottom:16px">
          <div class="ed-section-eyebrow">多信源归一共识</div>
          <ul class="news-bullet-list">
            ${consensus.map((cp) => `<li><span class="news-bullet-phrase">${esc(cp.label || "共识")}：</span>${esc(cp.statement || "")}</li>`).join("")}
          </ul>
        </div>
      `
      : "";

    const branchesBlock = branches
      .map(
        (br) => `
          <div style="margin-bottom:14px">
            <div style="font-size:13.5px;font-weight:800;color:var(--text-primary);margin-bottom:6px">${esc(br.source_name || "信源")}${br.published_at ? ` · ${esc(String(br.published_at).slice(0, 10))}` : ""}</div>
            <ul class="news-bullet-list">
              ${(br.unique_points || []).map((pt) => `<li><span class="news-bullet-phrase">${esc(pt.phrase || "要点")}：</span>${esc(pt.detail || "")}</li>`).join("")}
            </ul>
          </div>
        `
      )
      .join("");

    const discBlock = discrepancies.length
      ? `
        <div style="margin-top:14px;padding-top:12px;border-top:1px dashed var(--border-subtle)">
          <div class="ed-section-eyebrow">关键口径差异</div>
          ${discrepancies
            .map(
              (d) => `
                <div style="margin-bottom:8px;font-size:13.2px;line-height:1.65;color:var(--text-secondary)">
                  <strong style="color:var(--text-primary)">${esc(d.aspect || "差异")}：</strong>
                  ${(d.items || []).map((it) => `${esc(it.source_name)}称「${esc(it.claim)}」`).join("；")}
                </div>
              `
            )
            .join("")}
        </div>
      `
      : "";

    pureBodyHtml = `${consensusBlock}${branchesBlock}${discBlock}`;
  } else {
    const { lead, bullets, sigPhrases, impPhrases } = extractShareNewsModel(ev, analysis);
    const bulletsHtml = bullets
      .map((b) => {
        const phrase = String(b.phrase || "").trim().replace(/[：:]$/, "");
        const detail = String(b.detail || "").trim();
        return `<li>${phrase ? `<span class="news-bullet-phrase">${esc(phrase)}：</span>` : ""}${esc(detail)}</li>`;
      })
      .join("");

    const outlookBlock =
      sigPhrases.length || impPhrases.length
        ? `
          <hr class="outlook-divider" />
          <div class="ed-section-eyebrow">核心战略意义与未来影响与研判</div>
          <div class="outlook-grid">
            <div class="outlook-card sig">
              <div class="outlook-card-title">核心战略意义</div>
              ${renderOutlookPhraseList(sigPhrases, "", "战略价值")}
            </div>
            <div class="outlook-card imp">
              <div class="outlook-card-title">未来影响与研判</div>
              ${renderOutlookPhraseList(impPhrases, "", "趋势研判")}
            </div>
          </div>
        `
        : "";

    pureBodyHtml = `
      <div class="ed-section-eyebrow">摘要</div>
      <p class="news-lead-summary">${esc(lead)}</p>
      ${bulletsHtml ? `<ul class="news-bullet-list">${bulletsHtml}</ul>` : ""}
      ${outlookBlock}
    `;
  }

  const safePrimary = safeHttpUrl(meta.primaryUrl);
  return `
    <div class="share-card-brand">Orange Intel Hub</div>
    <h2 class="share-card-headline">${esc(ev.title || ev.event_id)}</h2>
    ${quote ? `<div class="share-card-quote">${esc(quote)}</div>` : ""}
    ${pureBodyHtml}
    <div class="share-card-source-footer">
      <div class="share-source-row"><span class="share-source-label">发布时间</span><span>${esc(meta.sourceTime)}</span></div>
      <div class="share-source-row"><span class="share-source-label">信息出处</span><span>${esc(meta.sourceDisplay)}</span></div>
      <div class="share-source-row">
        <span class="share-source-label">主源链接</span>
        ${safePrimary
          ? `<a class="share-source-url" href="${esc(safePrimary)}" target="_blank" rel="noopener noreferrer">${esc(safePrimary)}</a>`
          : `<span>${esc(meta.primaryUrl || "—")}</span>`}
      </div>
    </div>
  `;
}

export function buildPureSharePlainText(ev, analysis, sources = []) {
  const sourcesList = _resolveSources(ev, sources);
  const quote = resolveHeadlineQuote(ev, analysis, sourcesList);
  const meta = resolveShareSourceMeta(ev, sourcesList);
  const { lead, bullets, sigPhrases, impPhrases } = extractShareNewsModel(ev, analysis);

  const lines = [ev.title || ev.event_id];
  if (quote) lines.push(quote);
  lines.push("", `摘要：${lead}`);
  if (bullets.length) {
    lines.push("");
    bullets.forEach((b) => {
      const phrase = String(b.phrase || "").trim().replace(/[：:]$/, "");
      lines.push(`• ${phrase ? `${phrase}：` : ""}${String(b.detail || "").trim()}`);
    });
  }
  if (sigPhrases.length) {
    lines.push("", "核心战略意义：");
    sigPhrases.forEach((p) => lines.push(`- ${p.keyword}：${p.note}`));
  }
  if (impPhrases.length) {
    lines.push("", "未来影响与研判：");
    impPhrases.forEach((p) => lines.push(`- ${p.keyword}：${p.note}`));
  }
  lines.push("", `发布时间：${meta.sourceTime}`, `信息出处：${meta.sourceDisplay}`, `主源链接：${meta.primaryUrl || "—"}`);
  return lines.join("\n");
}

export function buildPureShareMarkdown(ev, analysis, sources = []) {
  const sourcesList = _resolveSources(ev, sources);
  const quote = resolveHeadlineQuote(ev, analysis, sourcesList);
  const meta = resolveShareSourceMeta(ev, sourcesList);
  const { lead, bullets, sigPhrases, impPhrases } = extractShareNewsModel(ev, analysis);

  const lines = [`# ${ev.title || ev.event_id}`];
  if (quote) lines.push(`> *${quote}*`);
  lines.push("", lead);
  if (bullets.length) {
    lines.push("");
    bullets.forEach((b) => {
      const phrase = String(b.phrase || "").trim().replace(/[：:]$/, "");
      lines.push(`- ${phrase ? `**${phrase}**：` : ""}${String(b.detail || "").trim()}`);
    });
  }
  if (sigPhrases.length || impPhrases.length) {
    lines.push("", "### 核心战略意义与未来影响与研判");
    if (sigPhrases.length) lines.push(`- **核心战略意义**：${sigPhrases.map((p) => `**${p.keyword}**（${p.note}）`).join("；")}`);
    if (impPhrases.length) lines.push(`- **未来影响与研判**：${impPhrases.map((p) => `**${p.keyword}**（${p.note}）`).join("；")}`);
  }
  const safePrimary = safeHttpUrl(meta.primaryUrl);
  lines.push(
    "",
    "---",
    `- **发布时间**：${meta.sourceTime}`,
    `- **信息出处**：${meta.sourceDisplay}`,
    `- **主源链接**：${safePrimary ? `[${meta.primaryName}](${safePrimary})` : meta.primaryUrl || "—"}`
  );
  return lines.join("\n");
}
