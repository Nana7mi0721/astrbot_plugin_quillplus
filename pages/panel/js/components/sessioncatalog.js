/* components/sessioncatalog.js — 可读会话与入口选择器。
   会话 ID / UMO 对玩家不可读，只在高级手动输入中保留原始值。 */
import { api } from "../api.js";
import { S } from "../state.js";
import { formatSessionId } from "../utils.js";
import { ORIGIN_KIND_LABELS } from "../labels.js";

export {
  fetchMemorySessionRows,
  fetchOriginRows,
  fillMemorySessionSelect,
  fillOriginSelect,
  memorySessionLabel,
  originDisplayName,
  readSelectOrManual,
};

async function _ensurePersonaNames() {
  if (Array.isArray(S._personas) && S._personas.length) return;
  try {
    const rows = await api("/persona/list");
    if (Array.isArray(rows) && (!S._personas || !S._personas.length)) S._personas = rows;
  } catch (_) { /* 名称只影响可读性，失败保留原始 ID */ }
}

async function fetchMemorySessionRows() {
  const [resp] = await Promise.all([api("/memory/sessions"), _ensurePersonaNames()]);
  const data = resp?.data || resp || {};
  return Array.isArray(data.sessions) ? data.sessions : [];
}

function memorySessionLabel(row) {
  const count = Number(row?.mem_count || 0);
  const suffix = count > 0 ? `${count} 条记忆` : "仅日志";
  return `${formatSessionId(row?.session_id || "")} · ${suffix}`;
}

function _setOptions(select, entries, preferred) {
  if (!select) return;
  const frag = document.createDocumentFragment();
  for (const { value, label } of entries) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    frag.appendChild(option);
  }
  select.replaceChildren(frag);
  if (preferred && entries.some(item => item.value === preferred)) select.value = preferred;
  else if (!entries.some(item => item.value === select.value)) select.value = "";
}

function fillMemorySessionSelect(select, rows, { placeholder = "选择会话…", allLabel = "" } = {}) {
  const preferred = select?.value || "";
  const entries = [{ value: "", label: allLabel || placeholder }];
  for (const row of rows || []) {
    const value = String(row?.session_id || "");
    if (value) entries.push({ value, label: memorySessionLabel(row) });
  }
  if (preferred && !entries.some(item => item.value === preferred)) {
    entries.push({ value: preferred, label: formatSessionId(preferred) });
  }
  _setOptions(select, entries, preferred);
}

async function fetchOriginRows() {
  const resp = await api("/groups/list");
  const data = resp?.data || resp || {};
  return Array.isArray(data.origins) ? data.origins : [];
}

/* 统一入口显示名（供会话组、后台任务共用）：优先库内可读标签，
   否则从 UMO 拼接；仅对 UUID 形态截断，避免短测试名撞名。 */
function originDisplayName(origin, fallback = "未知入口") {
  const explicit = String(origin?.label || "").trim();
  if (explicit) return explicit;
  const umo = String(origin?.umo || origin?.origin_key || "");
  const [platform, kind, ...tail] = umo.split(":");
  const session = tail.join(":");
  if (!session) return umo || fallback;
  let short = session;
  if (session.startsWith("webchat!")) {
    const parts = session.split("!");
    let seg = parts[2] || "";
    if (seg.length > 12 && seg.slice(8).includes("-")) seg = seg.slice(0, 6);
    short = parts[2] ? `${parts[1] || ""}#${seg.slice(0, 12)}` : (parts[1] || session);
  } else if (session.length > 18) {
    short = `${session.slice(0, 10)}…${session.slice(-5)}`;
  }
  return [platform, ORIGIN_KIND_LABELS[kind] || kind, short].filter(Boolean).join(" · ") || umo || fallback;
}

function fillOriginSelect(select, rows, { placeholder = "选择会话入口…" } = {}) {
  const preferred = select?.value || "";
  const entries = [{ value: "", label: placeholder }];
  const seen = new Set([""]);
  for (const row of rows || []) {
    const value = String(row?.umo || row?.origin_key || "");
    if (!value || seen.has(value)) continue;
    seen.add(value);
    entries.push({ value, label: originDisplayName(row) });
  }
  if (preferred && !seen.has(preferred)) entries.push({ value: preferred, label: preferred });
  _setOptions(select, entries, preferred);
}

function readSelectOrManual(select, manual) {
  const details = manual?.closest("details");
  const manualEnabled = manual && (!details || details.open);
  const manualValue = manualEnabled ? String(manual.value || "").trim() : "";
  return (manualValue || String(select?.value || "")).trim();
}
