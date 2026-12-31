/**
 * Native Canvas 2D HiDPI Share Card PNG Renderer (Zero CORS / Zero CDN).
 * Zero bare Hex literals: reads active theme colors from CSS custom properties.
 */

import { safeHttpUrl, showToast } from "../core/api.js";
import { resolveHeadlineQuote } from "./analysis-render.js";
import { extractShareNewsModel, resolveShareSourceMeta } from "./analysis-share.js";

const _SHARE_SANS_FONT =
  '"Plus Jakarta Sans", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, sans-serif';
const _SHARE_MONO_FONT = '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace';

function _cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "currentColor";
}

function _readShareThemeTokens() {
  return {
    canvasBg: _cssVar("--bg-canvas"),
    cardBg: _cssVar("--bg-surface"),
    border: _cssVar("--border-subtle"),
    brand: _cssVar("--accent-brand"),
    brandText: _cssVar("--accent-brand-text"),
    textPrimary: _cssVar("--text-primary"),
    textSecondary: _cssVar("--text-secondary"),
    textMuted: _cssVar("--text-muted"),
    linkColor: _cssVar("--status-info"),
    dangerText: _cssVar("--status-danger-text"),
    sigPalette: {
      bg: _cssVar("--accent-brand-soft"),
      border: _cssVar("--accent-brand-border"),
      titleColor: _cssVar("--accent-brand-text"),
      pillBg: _cssVar("--accent-brand-soft-alt"),
      pillBorder: _cssVar("--accent-brand-border-strong"),
      pillText: _cssVar("--accent-brand-text-deep"),
      noteColor: _cssVar("--accent-brand-ink"),
    },
    impPalette: {
      bg: _cssVar("--status-info-sky-bg"),
      border: _cssVar("--status-info-sky-border"),
      titleColor: _cssVar("--status-info-text"),
      pillBg: _cssVar("--status-info-soft-alt"),
      pillBorder: _cssVar("--status-info-border"),
      pillText: _cssVar("--status-info-text"),
      noteColor: _cssVar("--status-info-ink"),
    },
  };
}

function _resolveSources(ev, sources) {
  if (sources && sources.length) return sources;
  if (ev && ev.sources && ev.sources.length) return ev.sources;
  return [{ source_name: ev && ev.source_name, original_url: ev && ev.original_url, published_at: (ev && (ev.published_at || ev.published_date)) || "" }];
}

function _canvasTokenize(text) {
  const s = String(text || "");
  const tokens = [];
  let i = 0;
  while (i < s.length) {
    const ch = s[i];
    if (ch === "\n") { tokens.push("\n"); i += 1; }
    else if (/\s/.test(ch)) { tokens.push(" "); while (i < s.length && /\s/.test(s[i]) && s[i] !== "\n") i += 1; }
    else if (/[A-Za-z0-9._:/?=&%#+-]/.test(ch)) {
      let j = i + 1;
      while (j < s.length && /[A-Za-z0-9._:/?=&%#+-]/.test(s[j])) j += 1;
      tokens.push(s.slice(i, j));
      i = j;
    } else { tokens.push(ch); i += 1; }
  }
  return tokens;
}

function _canvasWrapRichRuns(ctx, segments, maxWidth) {
  const lines = [];
  let curLine = [];
  let curWidth = 0;
  const pushLine = () => { lines.push(curLine); curLine = []; curWidth = 0; };
  const appendPiece = (txt, font, color) => {
    ctx.font = font;
    const w = ctx.measureText(txt).width;
    if (curWidth === 0 && txt === " ") return;
    if (curWidth + w > maxWidth && curWidth > 0) { pushLine(); if (txt === " ") return; }
    if (curWidth === 0 && w > maxWidth) {
      let buf = "";
      for (const ch of txt) {
        const next = buf + ch;
        if (ctx.measureText(next).width > maxWidth && buf.length > 0) {
          curLine.push({ text: buf, font, color, x: curWidth });
          pushLine();
          buf = ch;
        } else buf = next;
      }
      if (buf) { curLine.push({ text: buf, font, color, x: curWidth }); curWidth += ctx.measureText(buf).width; }
      return;
    }
    curLine.push({ text: txt, font, color, x: curWidth });
    curWidth += w;
  };
  for (const seg of segments) {
    for (const tok of _canvasTokenize(seg.text)) {
      if (tok === "\n") pushLine();
      else appendPiece(tok, seg.font, seg.color);
    }
  }
  if (curLine.length || !lines.length) lines.push(curLine);
  return lines;
}

function _canvasDrawRichLines(ctx, lines, startX, startY, lineHeight) {
  let y = startY;
  ctx.textBaseline = "top";
  for (const line of lines) {
    for (const run of line) {
      ctx.font = run.font;
      ctx.fillStyle = run.color;
      ctx.fillText(run.text, startX + run.x, y);
    }
    y += lineHeight;
  }
  return y;
}

function _canvasRoundRect(ctx, x, y, w, h, r) {
  const radius = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.arcTo(x + w, y, x + w, y + h, radius);
  ctx.arcTo(x + w, y + h, x, y + h, radius);
  ctx.arcTo(x, y + h, x, y, radius);
  ctx.arcTo(x, y, x + w, y, radius);
  ctx.closePath();
}

function _measureOutlookCard(ctx, title, phrases, cardWidth, noteColor) {
  const padX = 16;
  const padY = 14;
  const innerW = cardWidth - padX * 2;
  const kwFont = `700 12.5px ${_SHARE_SANS_FONT}`;
  const noteFont = `500 13.5px ${_SHARE_SANS_FONT}`;
  const rowLayouts = [];
  let h = padY + 24;
  const items = phrases && phrases.length ? phrases : [{ keyword: "—", note: "" }];
  for (const it of items) {
    const kw = String(it.keyword || "").trim();
    const note = String(it.note || "").trim();
    ctx.font = kwFont;
    const pillW = Math.min(innerW, Math.ceil(ctx.measureText(kw).width) + 18);
    const pillH = 22;
    const noteGap = 8;
    const noteAvail = innerW - pillW - noteGap;
    let noteLines = [];
    let rowH = pillH;
    let noteInline = false;
    if (note) {
      if (noteAvail >= 110) {
        noteLines = _canvasWrapRichRuns(ctx, [{ text: note, font: noteFont, color: noteColor }], noteAvail);
        noteInline = true;
        rowH = Math.max(pillH, noteLines.length * 20);
      } else {
        noteLines = _canvasWrapRichRuns(ctx, [{ text: note, font: noteFont, color: noteColor }], innerW);
        rowH = pillH + 4 + noteLines.length * 20;
      }
    }
    rowLayouts.push({ kw, pillW, pillH, noteLines, noteInline, noteGap, rowH });
    h += rowH + 8;
  }
  return { height: h + padY - 4, padX, padY, kwFont, title, rowLayouts };
}

function _drawOutlookCard(ctx, layout, x, y, width, height, palette) {
  _canvasRoundRect(ctx, x, y, width, height, 10);
  ctx.fillStyle = palette.bg;
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = palette.border;
  ctx.stroke();

  ctx.textBaseline = "top";
  ctx.font = `800 13px ${_SHARE_SANS_FONT}`;
  ctx.fillStyle = palette.titleColor;
  ctx.fillText(layout.title, x + layout.padX, y + layout.padY);

  let cy = y + layout.padY + 24;
  for (const row of layout.rowLayouts) {
    _canvasRoundRect(ctx, x + layout.padX, cy, row.pillW, row.pillH, 11);
    ctx.fillStyle = palette.pillBg;
    ctx.fill();
    ctx.lineWidth = 1;
    ctx.strokeStyle = palette.pillBorder;
    ctx.stroke();

    ctx.font = layout.kwFont;
    ctx.fillStyle = palette.pillText;
    ctx.fillText(row.kw, x + layout.padX + 9, cy + 4);

    if (row.noteLines.length) {
      const nx = row.noteInline ? x + layout.padX + row.pillW + row.noteGap : x + layout.padX;
      const ny = row.noteInline ? cy + 2 : cy + row.pillH + 4;
      row.noteLines.forEach((ln, li) => {
        ln.forEach((run) => {
          ctx.font = run.font;
          ctx.fillStyle = palette.noteColor;
          ctx.fillText(run.text, nx + run.x, ny + li * 20);
        });
      });
    }
    cy += row.rowH + 8;
  }
}

export async function renderPureShareCardToPngBlob(ev, analysis, { sources = [], activeTab = "news" } = {}) {
  if (document.fonts && document.fonts.ready) {
    try { await document.fonts.ready; } catch { /* ignore */ }
  }
  const tok = _readShareThemeTokens();
  const sourcesList = _resolveSources(ev, sources);
  const quote = resolveHeadlineQuote(ev, analysis, sourcesList);
  const meta = resolveShareSourceMeta(ev, sourcesList);

  const CARD_W = 820;
  const OUTER_PAD = 24;
  const INNER_PAD_X = 36;
  const INNER_PAD_TOP = 32;
  const INNER_PAD_BOTTOM = 28;
  const CONTENT_W = CARD_W - OUTER_PAD * 2 - INNER_PAD_X * 2;
  const DPR = 2;

  const mctx = document.createElement("canvas").getContext("2d");
  const headlineFont = `800 23px ${_SHARE_SANS_FONT}`;
  const quoteFont = `italic 400 13.5px ${_SHARE_SANS_FONT}`;
  const eyebrowFont = `700 12.5px ${_SHARE_SANS_FONT}`;
  const leadFont = `500 15.5px ${_SHARE_SANS_FONT}`;
  const bulletBoldFont = `800 14.5px ${_SHARE_SANS_FONT}`;
  const bulletRegFont = `400 14.5px ${_SHARE_SANS_FONT}`;
  const subHeadFont = `800 14px ${_SHARE_SANS_FONT}`;
  const metaLabelFont = `700 12.5px ${_SHARE_SANS_FONT}`;
  const metaValFont = `400 12.5px ${_SHARE_SANS_FONT}`;
  const urlFont = `500 11.8px ${_SHARE_MONO_FONT}`;

  const headlineLines = _canvasWrapRichRuns(mctx, [{ text: ev.title || ev.event_id, font: headlineFont, color: tok.textPrimary }], CONTENT_W);
  const quoteLines = quote ? _canvasWrapRichRuns(mctx, [{ text: quote, font: quoteFont, color: tok.textMuted }], CONTENT_W) : [];

  const isCompareMode = Boolean(activeTab === "detail" && analysis && analysis.detail_ready && analysis.detail);
  const blocks = [];
  if (isCompareMode) {
    const detail = analysis.detail;
    const consensus = detail.consensus_points || [];
    const branches = detail.source_differences || [];
    const discrepancies = detail.discrepancies || [];
    if (consensus.length) {
      blocks.push({ type: "eyebrow", text: "多信源归一共识" });
      consensus.forEach((cp) => {
        blocks.push({
          type: "bullet",
          lines: _canvasWrapRichRuns(mctx, [
            { text: `${String(cp.label || "共识").replace(/[：:]$/, "")}：`, font: bulletBoldFont, color: tok.textPrimary },
            { text: String(cp.statement || ""), font: bulletRegFont, color: tok.textSecondary },
          ], CONTENT_W - 18),
        });
      });
      blocks.push({ type: "spacer", h: 10 });
    }
    branches.forEach((br) => {
      blocks.push({ type: "subhead", text: `${br.source_name || "信源"}${br.published_at ? ` · ${String(br.published_at).slice(0, 10)}` : ""}` });
      (br.unique_points || []).forEach((pt) => {
        blocks.push({
          type: "bullet",
          lines: _canvasWrapRichRuns(mctx, [
            { text: `${String(pt.phrase || "要点").replace(/[：:]$/, "")}：`, font: bulletBoldFont, color: tok.textPrimary },
            { text: String(pt.detail || ""), font: bulletRegFont, color: tok.textSecondary },
          ], CONTENT_W - 18),
        });
      });
      blocks.push({ type: "spacer", h: 8 });
    });
    if (discrepancies.length) {
      blocks.push({ type: "divider" }, { type: "eyebrow", text: "关键口径差异" });
      discrepancies.forEach((d) => {
        blocks.push({
          type: "bullet",
          lines: _canvasWrapRichRuns(mctx, [
            { text: `${d.aspect || "差异"}：`, font: bulletBoldFont, color: tok.dangerText },
            { text: (d.items || []).map((it) => `${it.source_name}称「${it.claim}」`).join("；"), font: bulletRegFont, color: tok.textSecondary },
          ], CONTENT_W - 18),
        });
      });
    }
  } else {
    const { lead, bullets, sigPhrases, impPhrases } = extractShareNewsModel(ev, analysis);
    blocks.push({ type: "eyebrow", text: "摘要" });
    blocks.push({ type: "lead", lines: _canvasWrapRichRuns(mctx, [{ text: lead, font: leadFont, color: tok.textPrimary }], CONTENT_W) });
    bullets.forEach((b) => {
      const phrase = String(b.phrase || "").trim().replace(/[：:]$/, "");
      const detail = String(b.detail || "").trim();
      const segs = [];
      if (phrase) segs.push({ text: `${phrase}：`, font: bulletBoldFont, color: tok.textPrimary });
      if (detail) segs.push({ text: detail, font: bulletRegFont, color: tok.textSecondary });
      if (segs.length) blocks.push({ type: "bullet", lines: _canvasWrapRichRuns(mctx, segs, CONTENT_W - 18) });
    });
    if (sigPhrases.length || impPhrases.length) {
      const colGap = 14;
      const colW = Math.floor((CONTENT_W - colGap) / 2);
      const leftLayout = _measureOutlookCard(mctx, "核心战略意义", sigPhrases, colW, tok.sigPalette.noteColor);
      const rightLayout = _measureOutlookCard(mctx, "未来影响与研判", impPhrases, colW, tok.impPalette.noteColor);
      blocks.push({ type: "divider" }, { type: "eyebrow", text: "核心战略意义与未来影响与研判" });
      blocks.push({ type: "outlook_grid", colW, colGap, rowHeight: Math.max(leftLayout.height, rightLayout.height), leftLayout, rightLayout });
    }
  }

  const metaValueW = CONTENT_W - 72;
  const metaTimeLines = _canvasWrapRichRuns(mctx, [{ text: meta.sourceTime, font: metaValFont, color: tok.textSecondary }], metaValueW);
  const metaSrcLines = _canvasWrapRichRuns(mctx, [{ text: meta.sourceDisplay, font: metaValFont, color: tok.textSecondary }], metaValueW);
  const metaUrlLines = _canvasWrapRichRuns(
    mctx,
    [{ text: meta.primaryUrl || "—", font: urlFont, color: safeHttpUrl(meta.primaryUrl) ? tok.linkColor : tok.textMuted }],
    metaValueW
  );

  let y = OUTER_PAD + INNER_PAD_TOP + 22 + headlineLines.length * 32 + 6 + (quoteLines.length ? quoteLines.length * 21 + 14 : 10);
  for (const blk of blocks) {
    if (blk.type === "eyebrow") y += 22;
    else if (blk.type === "subhead") y += 24;
    else if (blk.type === "lead") y += blk.lines.length * 26 + 14;
    else if (blk.type === "bullet") y += blk.lines.length * 25 + 9;
    else if (blk.type === "divider") y += 24;
    else if (blk.type === "spacer") y += blk.h;
    else if (blk.type === "outlook_grid") y += blk.rowHeight + 6;
  }
  y += 22 + metaTimeLines.length * 20 + 5 + metaSrcLines.length * 20 + 5 + metaUrlLines.length * 19 + INNER_PAD_BOTTOM + OUTER_PAD;

  const totalH = Math.min(Math.ceil(y), 12000);
  const canvas = document.createElement("canvas");
  canvas.width = CARD_W * DPR;
  canvas.height = totalH * DPR;
  const ctx = canvas.getContext("2d");
  ctx.scale(DPR, DPR);

  ctx.fillStyle = tok.canvasBg;
  ctx.fillRect(0, 0, CARD_W, totalH);

  const cardX = OUTER_PAD;
  const cardY = OUTER_PAD;
  const cardW = CARD_W - OUTER_PAD * 2;
  const cardH = totalH - OUTER_PAD * 2;

  ctx.save();
  ctx.shadowColor = "rgba(15, 23, 42, 0.10)";
  ctx.shadowBlur = 18;
  ctx.shadowOffsetY = 6;
  _canvasRoundRect(ctx, cardX, cardY, cardW, cardH, 12);
  ctx.fillStyle = tok.cardBg;
  ctx.fill();
  ctx.restore();

  _canvasRoundRect(ctx, cardX, cardY, cardW, cardH, 12);
  ctx.lineWidth = 1;
  ctx.strokeStyle = tok.border;
  ctx.stroke();

  ctx.save();
  _canvasRoundRect(ctx, cardX, cardY, cardW, cardH, 12);
  ctx.clip();
  ctx.fillStyle = tok.brand;
  ctx.fillRect(cardX, cardY, cardW, 4);
  ctx.restore();

  const x0 = cardX + INNER_PAD_X;
  let cy = cardY + INNER_PAD_TOP;
  ctx.textBaseline = "top";
  ctx.font = `800 11px ${_SHARE_SANS_FONT}`;
  ctx.fillStyle = tok.brandText;
  ctx.fillText("ORANGE INTEL HUB", x0, cy);
  cy += 22;
  cy = _canvasDrawRichLines(ctx, headlineLines, x0, cy, 32) + 6;
  cy = quoteLines.length ? _canvasDrawRichLines(ctx, quoteLines, x0, cy, 21) + 14 : cy + 10;

  for (const blk of blocks) {
    if (blk.type === "eyebrow") { ctx.font = eyebrowFont; ctx.fillStyle = tok.textMuted; ctx.fillText(blk.text, x0, cy); cy += 22; }
    else if (blk.type === "subhead") { ctx.font = subHeadFont; ctx.fillStyle = tok.textPrimary; ctx.fillText(blk.text, x0, cy); cy += 24; }
    else if (blk.type === "lead") { cy = _canvasDrawRichLines(ctx, blk.lines, x0, cy, 26) + 14; }
    else if (blk.type === "bullet") {
      ctx.fillStyle = tok.brand;
      ctx.beginPath();
      ctx.arc(x0 + 5, cy + 10, 3, 0, Math.PI * 2);
      ctx.fill();
      cy = _canvasDrawRichLines(ctx, blk.lines, x0 + 18, cy, 25) + 9;
    } else if (blk.type === "divider") {
      ctx.strokeStyle = tok.border;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x0, cy + 10);
      ctx.lineTo(x0 + CONTENT_W, cy + 10);
      ctx.stroke();
      cy += 24;
    } else if (blk.type === "spacer") { cy += blk.h; }
    else if (blk.type === "outlook_grid") {
      _drawOutlookCard(ctx, blk.leftLayout, x0, cy, blk.colW, blk.rowHeight, tok.sigPalette);
      _drawOutlookCard(ctx, blk.rightLayout, x0 + blk.colW + blk.colGap, cy, blk.colW, blk.rowHeight, tok.impPalette);
      cy += blk.rowHeight + 6;
    }
  }

  ctx.strokeStyle = tok.border;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(x0, cy + 8);
  ctx.lineTo(x0 + CONTENT_W, cy + 8);
  ctx.stroke();
  cy += 22;

  const drawMetaRow = (label, lines, lh) => {
    ctx.font = metaLabelFont;
    ctx.fillStyle = tok.textMuted;
    ctx.fillText(label, x0, cy);
    cy = _canvasDrawRichLines(ctx, lines, x0 + 72, cy, lh);
  };
  drawMetaRow("发布时间", metaTimeLines, 20); cy += 5;
  drawMetaRow("信息出处", metaSrcLines, 20); cy += 5;
  drawMetaRow("主源链接", metaUrlLines, 19);

  return await new Promise((resolve, reject) => {
    canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("Canvas 生成 PNG 失败"))), "image/png");
  });
}

function _downloadPngBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function exportShareCardScreenshot(ev, analysis, opts) {
  if (!ev) return;
  const btn = document.getElementById("btn-share-screenshot");
  const origLabel = btn ? btn.textContent : "📸 截图分享";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 生成截图中..."; }
  const blobPromise = renderPureShareCardToPngBlob(ev, analysis, opts);
  try {
    if (navigator.clipboard && typeof navigator.clipboard.write === "function" && typeof window.ClipboardItem === "function") {
      await navigator.clipboard.write([new window.ClipboardItem({ "image/png": blobPromise })]);
      showToast("✅ 卡片高清截图已复制到剪贴板，可直接粘贴（Ctrl+V / Cmd+V）分享", "success");
      if (btn) {
        btn.textContent = "✅ 已复制截图";
        setTimeout(() => { btn.textContent = origLabel; btn.disabled = false; }, 2200);
        return;
      }
    } else {
      _downloadPngBlob(await blobPromise, `orange-intel-card-${ev.published_date || "share"}.png`);
      showToast("当前环境不支持直接写入图片剪贴板，已自动下载 PNG 截图", "info");
    }
  } catch (err) {
    try {
      _downloadPngBlob(await blobPromise, `orange-intel-card-${ev.published_date || "share"}.png`);
      showToast(`剪贴板写入受限，已自动保存 PNG 截图（${(err && err.message) || "浏览器权限限制"}）`, "info");
    } catch (renderErr) {
      showToast(`生成截图失败：${renderErr.message || renderErr}`, "error");
    }
  }
  if (btn) { btn.textContent = origLabel; btn.disabled = false; }
}
