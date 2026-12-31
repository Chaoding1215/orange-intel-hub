/**
 * 3-Axis Dynamic Taxonomy Store (BU, Source Channels, Content Dimensions).
 * Single Source of Truth hydrated from GET /api/taxonomy/meta or /api/dashboard.
 * Zero hardcoded BU / channel / default-dimension enumerations.
 */

import { apiFetch, esc } from "./api.js";

const TAXONOMY_CACHE_KEY = "oih_taxonomy_meta_v1";
const TAXONOMY_CACHE_TTL_MS = 15 * 60 * 1000;

let _meta = {
  strategy_cycle: "",
  default_bu: "",
  default_channel: "",
  default_dimension: "",
  business_units: [],
  source_channels: [],
  dimensions: [],
  terminology_map: {},
};
let _loaded = false;
let _inflight = null;

function _saveSessionCache(meta) {
  try {
    sessionStorage.setItem(TAXONOMY_CACHE_KEY, JSON.stringify({ savedAt: Date.now(), meta }));
  } catch {
    // Ignore storage quota errors
  }
}

function _loadSessionCache() {
  try {
    const raw = sessionStorage.getItem(TAXONOMY_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.meta) return null;
    if (Date.now() - Number(parsed.savedAt || 0) > TAXONOMY_CACHE_TTL_MS) {
      sessionStorage.removeItem(TAXONOMY_CACHE_KEY);
      return null;
    }
    return parsed.meta;
  } catch {
    return null;
  }
}

export function hydrateTaxonomy(meta, dimensionsOverride = null) {
  if (!meta || typeof meta !== "object") return _meta;
  const businessUnits = Array.isArray(meta.business_units) ? meta.business_units : [];
  const sourceChannels = Array.isArray(meta.source_channels) ? meta.source_channels : [];
  const dimensions = Array.isArray(dimensionsOverride)
    ? dimensionsOverride
    : (Array.isArray(meta.dimensions) ? meta.dimensions : _meta.dimensions);

  _meta = {
    strategy_cycle: String(meta.strategy_cycle || _meta.strategy_cycle || ""),
    default_bu: String(meta.default_bu || (businessUnits[0] && businessUnits[0].code) || ""),
    default_channel: String(meta.default_channel || (sourceChannels[0] && sourceChannels[0].code) || ""),
    default_dimension: String(meta.default_dimension || (dimensions[0] && dimensions[0].code) || ""),
    business_units: businessUnits,
    source_channels: sourceChannels,
    dimensions,
    terminology_map: meta.terminology_map && typeof meta.terminology_map === "object" ? meta.terminology_map : {},
  };
  _loaded = businessUnits.length > 0 || sourceChannels.length > 0 || dimensions.length > 0;
  if (_loaded) _saveSessionCache(_meta);
  return _meta;
}

export async function ensureTaxonomyLoaded(force = false) {
  if (!force && _loaded) return _meta;
  if (!force) {
    const cached = _loadSessionCache();
    if (cached && Array.isArray(cached.business_units) && cached.business_units.length) {
      return hydrateTaxonomy(cached);
    }
  }
  if (_inflight && !force) return _inflight;
  _inflight = apiFetch(`/api/taxonomy/meta${force ? "?fresh=true" : ""}`, {
    silentCost: true,
    skipBudgetConfirm: true,
  })
    .then((res) => hydrateTaxonomy(res))
    .catch(() => _meta)
    .finally(() => {
      _inflight = null;
    });
  return _inflight;
}

export function getTaxonomyMeta() {
  return _meta;
}

export function getBusinessUnits() {
  return Array.isArray(_meta.business_units) ? _meta.business_units : [];
}

export function getBuCodes(includeAll = false) {
  const codes = getBusinessUnits().map((b) => String(b.code || "")).filter(Boolean);
  return includeAll ? ["ALL", ...codes] : codes;
}

export function getDefaultBuCode() {
  return _meta.default_bu || getBuCodes(false)[0] || "";
}

export function getBuMeta(code) {
  const upper = String(code || "").toUpperCase();
  return getBusinessUnits().find((b) => String(b.code || "").toUpperCase() === upper) || null;
}

export function getBuLabel(code) {
  const upper = String(code || "").toUpperCase();
  if (!upper || upper === "ALL") return "全部板块";
  const found = getBuMeta(upper);
  return (found && found.label) || upper;
}

export function getBuBadgeClass(code) {
  const found = getBuMeta(code);
  const tok = found && found.badge_token ? String(found.badge_token) : `bu-${String(code || "").toLowerCase()}`;
  const safeTok = tok.replace(/[^a-zA-Z0-9_-]/g, "");
  return `badge badge-bu-default tok-${safeTok} badge-bu-${String(code || "").replace(/[^a-zA-Z0-9_-]/g, "")}`;
}

export function getBuSubUnits(buCode, rawTaxonomy = null) {
  const upper = String(buCode || "").toUpperCase();
  if (rawTaxonomy && rawTaxonomy.business_units && rawTaxonomy.business_units[upper]) {
    const subs = rawTaxonomy.business_units[upper].sub_units;
    if (Array.isArray(subs) && subs.length) return subs;
  }
  const found = getBuMeta(upper);
  return found && Array.isArray(found.sub_units) ? found.sub_units : [];
}

export function findSubUnit(subUnitCode, buHint = null, rawTaxonomy = null) {
  if (!subUnitCode) return null;
  const searchOrder = buHint && buHint !== "ALL"
    ? [String(buHint).toUpperCase(), ...getBuCodes(false).filter((b) => b !== String(buHint).toUpperCase())]
    : getBuCodes(false);
  for (const bu of searchOrder) {
    const found = getBuSubUnits(bu, rawTaxonomy).find((s) => s.code === subUnitCode);
    if (found) return { bu, ...found };
  }
  return null;
}

export function getSourceChannels() {
  return Array.isArray(_meta.source_channels) ? _meta.source_channels : [];
}

export function getChannelMeta(code) {
  const upper = String(code || "").toUpperCase();
  return getSourceChannels().find((c) => String(c.code || "").toUpperCase() === upper) || null;
}

export function getChannelLabel(code) {
  const upper = String(code || "").toUpperCase();
  const found = getChannelMeta(upper);
  return (found && found.label) || upper || "未知信源";
}

export function getChannelBadgeClass(code) {
  const found = getChannelMeta(code);
  const tok = found && found.badge_token ? String(found.badge_token) : `ch-${String(code || "").toLowerCase()}`;
  const safeTok = tok.replace(/[^a-zA-Z0-9_-]/g, "");
  return `badge tok-${safeTok}`;
}

export function getDimensions() {
  return Array.isArray(_meta.dimensions) ? _meta.dimensions : [];
}

export function setDimensions(dims) {
  if (Array.isArray(dims)) {
    _meta = { ..._meta, dimensions: dims };
    _saveSessionCache(_meta);
  }
}

export function getDimensionMap() {
  const map = {};
  getDimensions().forEach((d) => {
    if (d && d.code) map[d.code] = d;
  });
  return map;
}

export function getDimensionLabel(code) {
  const d = getDimensionMap()[code];
  return (d && d.label) || String(code || "");
}

export function getDefaultDimensionCode() {
  const dims = getDimensions();
  const explicit = dims.find((d) => d && d.is_default_fallback);
  if (explicit && explicit.code) return explicit.code;
  return _meta.default_dimension || (dims[0] && dims[0].code) || "";
}

export function renderBuOptionsHtml({ selected = "", includeAllLabel = "" } = {}) {
  const opts = [];
  if (includeAllLabel) {
    opts.push(`<option value="" ${!selected ? "selected" : ""}>${esc(includeAllLabel)}</option>`);
  }
  getBusinessUnits().forEach((bu) => {
    const isSel = selected === bu.code;
    opts.push(`<option value="${esc(bu.code)}" ${isSel ? "selected" : ""}>${esc(bu.code)} · ${esc(bu.label || bu.code)}</option>`);
  });
  return opts.join("");
}

export function renderChannelOptionsHtml({ selected = "", includeAllLabel = "全部信源渠道" } = {}) {
  const opts = [];
  if (includeAllLabel) {
    opts.push(`<option value="" ${!selected ? "selected" : ""}>${esc(includeAllLabel)}</option>`);
  }
  getSourceChannels().forEach((ch) => {
    const isSel = selected === ch.code;
    opts.push(`<option value="${esc(ch.code)}" ${isSel ? "selected" : ""}>${esc(ch.label || ch.code)}</option>`);
  });
  return opts.join("");
}

export function renderDimensionOptionsHtml({ selected = "", includeAllLabel = "全部内容维度" } = {}) {
  const opts = [];
  if (includeAllLabel) {
    opts.push(`<option value="" ${!selected ? "selected" : ""}>${esc(includeAllLabel)}</option>`);
  }
  getDimensions().forEach((d) => {
    const isSel = selected === d.code;
    opts.push(`<option value="${esc(d.code)}" ${isSel ? "selected" : ""}>${esc(d.label || d.code)}</option>`);
  });
  return opts.join("");
}
