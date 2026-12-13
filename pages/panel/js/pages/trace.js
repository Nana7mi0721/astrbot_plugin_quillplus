/* pages/trace.js — M1a/M1b 注入诊断页：会话下拉 + 最近轮次列表 + 模块行展开
   + 三阶漏斗 + 裁剪事件 + 脱敏预览 + 模拟检索 + 静态体检 + SSE 实时视图。
   数据与 /quill debug 同源（后端 trace/recent 端点，同一 TraceStore）。
   展开渲染直接复用列表响应里的完整结构，不再按 id 二次请求——
   trace/detail 端点留给按 id 的精确查询（E2E / 外部工具 / 模拟锚点）。 */
import { api, apiPost, getBridge } from "../api.js";
import { $, esc, fmtTime, withBusy } from "../utils.js";
import {
  CACHE_CAPABILITY_LABELS, CACHE_LAYOUT_LABELS, CACHE_SEGMENT_CHANGE_LABELS,
  TRACE_ACTIVATION_LABELS, TRACE_DEGRADED_LABELS, TRACE_SECTION_LABELS,
  formatFilterReason, labelOf,
} from "../labels.js";

export {
  loadTracePage, onTraceSessionChange, refreshTrace, toggleTraceTurn,
  runSimulate, runLint, toggleTraceLive, copyPreviewText, disposeTrace,
};

const TRACE_LIMIT = 20;

/* SSE/轮询订阅的重入锁：快速连点「实时」按钮时，等待 subscribeSSE 期间
   再次进入会创建第二条订阅、泄漏第一条。用同步锁把整个切换过程串起来。 */
let _traceLiveBusy = false;
/* subscribeSSE 是异步的：等待期间用户可能切页。disposeTrace 会递增 epoch，
   迟到的订阅在恢复后立即退订，避免切页后残留后台 SSE。 */
let _traceLiveEpoch = 0;

/* 模块名 → 展示名（与后端 TraceModuleResult.module 的取值一一对应；
   新增模块时两边同步改） */
const MODULE_LABEL = {
  worldbook: "世界书",
  wr: "素材库",
  rag_doc: "文档",
  memory: "记忆",
  core_memory: "核心记忆",
  persona: "角色卡",
  context_restore: "上下文恢复",
  statusbar: "状态栏",
  decision: "剧情决策",
  /* inject_stats 的短键（_remember_inject_report 合并后的标准键） */
  wb: "世界书",
  mem: "记忆",
  core_mem: "核心记忆",
  doc: "文档",
};

/* SSE 实时视图状态（页面级内存；离开页面不自动断开——面板是 SPA，
   切回本页仍能看到推入的新轮次） */
let _sseSubId = null;
let _pollTimer = null;

/* ── 加载 ─────────────────────────────────────────────────────────── */

async function loadTracePage() {
  const sel = $("#traceSession");
  if (!sel) return;
  // M1a-Fix 1.4：重建 option 列表前记住当前选中会话，刷新/重进不再被
  // 重置回第一项（该会话仍在列表中时恢复选中）。
  const prev = sel.value;
  _loadSimPersonas();
  try {
    const data = await api("/trace/recent");
    const sessions = data.sessions || [];
    const sub = $("#traceSub");
    if (sub) sub.textContent = data.enabled
      ? `${sessions.length} 个会话有记录`
      : "追踪已关闭";
    if (!sessions.length) {
      sel.innerHTML = '<option value="">暂无会话</option>';
      _renderEmpty(data.enabled);
      return;
    }
    const nameCounts = new Map();
    for (const s of sessions) {
      const w = s.persona_name || s.persona_id || "未命名角色";
      nameCounts.set(w, (nameCounts.get(w) || 0) + 1);
    }
    const dupNames = new Set([...nameCounts.entries()].filter(([, c]) => c > 1).map(([w]) => w));
    sel.innerHTML = sessions.map(s =>
      `<option value="${esc(s.target_id_hash)}" title="会话哈希：${esc(s.target_id_hash)}">${esc(_sessionLabel(s, dupNames))}</option>`).join("");
    if (prev && sessions.some(s => s.target_id_hash === prev)) sel.value = prev;
    await _loadTurns();
  } catch (e) {
    $("#traceList").innerHTML =
      `<div class="note">加载失败：${esc(e.message || String(e))}</div>`;
  }
}

/* 模拟检索的角色卡下拉（决定 wb/wr/rag 绑定模式；一次拉全量列表，
   失败静默——下拉空着只是少一层绑定模拟，不阻断模拟本体） */
async function _loadSimPersonas() {
  const sel = $("#simPersona");
  if (!sel || sel.options.length > 1) return;
  const emptyLabel = "不选角色卡（不加载世界书、素材和文档）";
  // index.html 的静态占位先同步换成中文，避免资料拉取较慢或失败时英文回闪。
  if (sel.options.length === 1) sel.options[0].textContent = emptyLabel;
  try {
    const personas = await api("/persona/list");
    sel.innerHTML = `<option value="">${emptyLabel}</option>` +
      (personas || []).map(p =>
        `<option value="${esc(p.id || "")}">${esc(p.name || p.id || "?")}</option>`).join("");
  } catch (_) { /* 静默降级 */ }
}

function _sessionLabel(s, dupNames) {
  const who = s.persona_name || s.persona_id || "未命名角色";
  const hash = String(s.target_id_hash || "").slice(0, 6);
  const tag = dupNames && dupNames.has(who) && hash ? ` #${hash}` : "";
  return `${who}${tag}（${s.count} 轮）`;
}

function _renderEmpty(enabled) {
  $("#traceList").innerHTML = enabled
    ? '<div class="t3 tc p-5">暂无追踪记录，发起一轮对话后点「刷新」。</div>'
    : '<div class="note">注入追踪已关闭，当前不记录对话诊断。<div class="mt-2"><button type="button" class="btn btn--filled btn--sm" data-action="trace-config-open">前往开启</button></div></div>';
}

async function _loadTurns() {
  const target = $("#traceSession")?.value || "";
  const box = $("#traceList");
  if (!box) return;
  if (!target) { _renderEmpty(true); return; }
  box.innerHTML = '<div class="skeleton w-300"></div>';
  try {
    const data = await api(`/trace/recent?target=${encodeURIComponent(target)}&limit=${TRACE_LIMIT}`);
    _renderTurns(data.items || [], !!data.enabled);
  } catch (e) {
    box.innerHTML = `<div class="note">加载失败：${esc(e.message || String(e))}</div>`;
  }
}

async function onTraceSessionChange() {
  await _loadTurns();
}

async function refreshTrace(el) {
  await withBusy(el, "", loadTracePage);
}

/* ── 渲染 ─────────────────────────────────────────────────────────── */

function _renderTurns(turns, enabled) {
  const box = $("#traceList");
  if (!turns.length) { _renderEmpty(enabled); return; }
  box.innerHTML = turns.map(_turnCard).join("");
}

function _turnCard(t, opts = {}) {
  const sim = opts.simulate || t.simulate;
  const actReason = t.activation_reason ? labelOf(t.activation_reason, TRACE_ACTIVATION_LABELS) : "";
  const act = t.activated
    ? `<span class="badge badge--green">激活${actReason ? " · " + esc(actReason) : ""}</span>`
    : '<span class="badge badge--off">未激活</span>';
  const simBadge = sim
    ? '<span class="badge badge--accent" title="模拟检索结果，不写入记录">模拟</span>'
    : "";
  const sb = t.statusbar_level
    ? `<span class="badge badge--accent" title="状态栏解析层级">${esc(t.statusbar_level)}</span>`
    : "";
  const warn = (t.warnings || []).length
    ? `<span class="badge badge--yellow" title="${esc((t.warnings || []).join("；"))}">${t.warnings.length} 警告</span>`
    : "";
  const hitParts = (t.module_results || [])
    .filter(m => (m.hits || 0) > 0)
    .map(m => `${MODULE_LABEL[m.module] || m.module}×${m.hits}`);
  const durText = t.duration_ms != null ? `${t.duration_ms}ms` : "—";
  return `
  <div class="trace-turn" data-trace-id="${esc(t.trace_id)}">
    <button type="button" class="trace-turn-head" data-action="trace-toggle" data-id="${esc(t.trace_id)}" aria-expanded="false">
      <svg class="icon icon--sm trace-caret" aria-hidden="true"><use href="#i-chevron-right"/></svg>
      <span class="mono fs-12 t3">#${t.seq ?? "—"}</span>
      ${act}${simBadge}
      <span class="fs-12">${esc(t.persona_name_at_turn || t.persona_id || "")}</span>
      <span class="fs-12 t3">${hitParts.length ? esc(hitParts.join(" · ")) : "无命中"}</span>
      <span class="grow"></span>
      ${sb}${warn}
      <span class="fs-12 t3" title="追踪编号：${esc(String(t.trace_id || ""))}（与 /quill debug 对应）">${esc(fmtTime(t.started_at))}</span>
      <span class="fs-12 t3">${esc(durText)}</span>
    </button>
    <div class="trace-turn-body" hidden>
      ${_moduleTable(t)}
      ${_orderAndTokens(t)}
      ${_truncEvents(t)}
      ${_preview(t, opts)}
    </div>
  </div>`;
}

/* 候选→命中列：candidates=0 或缺省时只显示 hits（老轮次/降级行不给假零） */
function _funnelCell(m) {
  const c = m.candidates ?? 0;
  const h = m.hits ?? 0;
  if (c > 0) {
    return `<span class="mono fs-12" title="候选 ${c} 条 → 最终注入 ${h} 条">${c}→${h}</span>`;
  }
  return `<span class="fs-12">${h}</span>`;
}

function _moduleTable(t) {
  const mods = t.module_results || [];
  if (!mods.length) {
    return '<div class="t3 fs-12 mb-2">未激活轮次，仅执行上下文恢复。</div>';
  }
  const rows = mods.map(m => {
    const state = m.error
      ? `<span class="badge badge--red" title="错误：${esc(m.error)}">异常</span>`
      : m.degraded
        ? `<span class="badge badge--yellow" title="${esc(m.degraded)}">${esc(labelOf(m.degraded, TRACE_DEGRADED_LABELS))}</span>`
        : '<span class="badge badge--green">正常</span>';
    const parts = (m.items || []).map(i => {
      const reason = i.filtered_reason ? formatFilterReason(i.filtered_reason) : "";
      const score = i.score_or_kw ? `<span class="t3">（${esc(i.score_or_kw)}）</span>` : "";
      if (reason) {
        const ref = i.source_ref ? `${esc(i.source_ref)} · ` : "";
        return `<span class="badge badge--yellow" title="${esc(i.filtered_reason)}">${ref}${esc(reason)}</span>`;
      }
      return `<span class="fs-12">${esc(i.source_ref || "")}${score}</span>`;
    });
    const stageMs = m.stage_ms != null ? `${m.stage_ms}ms` : "—";
    return `<tr>
      <td>${esc(MODULE_LABEL[m.module] || m.module)}</td>
      <td>${state}</td>
      <td>${_funnelCell(m)}</td>
      <td class="fs-12">${esc(stageMs)}</td>
      <td class="fs-12">${parts.length ? parts.map(p => `<div>${p}</div>`).join("") : '<span class="t3">—</span>'}</td>
    </tr>`;
  }).join("");
  return `<div class="table-wrap"><table class="data">
    <thead><tr><th>模块</th><th class="w-96">状态</th><th class="w-76">候选→命中</th><th class="w-64">耗时</th><th>命中 / 未入选原因</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function _orderAndTokens(t) {
  const parts = [];
  const order = t.injection_order || [];
  if (order.length) {
    const pills = order.map(name =>
      `<span class="badge" title="${esc(name)}">${esc(labelOf(name, TRACE_SECTION_LABELS))}</span>`
    ).join('<span class="t3 fs-11" aria-hidden="true">→</span>');
    parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">注入顺序</span><div class="trace-flow">${pills}</div></div>`);
  }
  const cache = t.cache_diagnostics;
  if (cache) {
    const capability = cache.temporary_capability || {};
    const layout = labelOf(cache.mode || "legacy", CACHE_LAYOUT_LABELS);
    const capabilityReason = labelOf(capability.reason || "disabled", CACHE_CAPABILITY_LABELS);
    parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">缓存布局</span><div class="row-wrap"><span class="badge badge--accent">${esc(layout)}</span><span class="badge badge--off">动态尾段：${esc(capabilityReason)}</span></div></div>`);
    if ((cache.segments || []).length) {
      const segTone = { added: "badge--green", changed: "badge--orange", removed: "badge--red", unchanged: "" };
      const segPills = cache.segments.map(s => {
        const ch = s.change ? labelOf(s.change, CACHE_SEGMENT_CHANGE_LABELS) : "";
        const tone = segTone[s.change] || "";
        const label = labelOf(s.name, TRACE_SECTION_LABELS);
        return `<span class="badge ${tone}" title="${esc(s.name)}：${s.chars} 字符${ch ? "（" + esc(ch) + "）" : ""}">${esc(label)} · ${s.chars}字${ch && s.change !== "unchanged" ? " " + esc(ch) : ""}</span>`;
      }).join("");
      parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">分段变化</span><div class="row-wrap">${segPills}</div></div>`);
    }
    if (cache.note) parts.push(`<div class="fs-12 t3">${esc(cache.note)}</div>`);
    if (cache.legacy_scrub) {
      const ls = cache.legacy_scrub;
      if (typeof ls === "object") {
        const st = ls.status || "disabled";
        if (st === "active_outbound_only" || st === "active_model_context") {
          const n = Number(ls.scrubbed_messages) || 0;
          const ch = Number(ls.scrubbed_chars) || 0;
          const modeLabel = st === "active_outbound_only"
            ? "仅出站视图生效（原始会话流保留）"
            : "已清理旧布局尾段（展示记录/日志/检查点保留）";
          parts.push(`<div class="fs-12 t3">旧尾段清理：${esc(modeLabel)} · 本轮命中 ${n} 条（${ch} 字）。</div>`);
        } else if (st === "pending_after_compaction") {
          parts.push('<div class="fs-12 t3">旧尾段清理：已开启，待上下文压缩完成后执行。</div>');
        } else if (st === "error") {
          parts.push(`<div class="fs-12 t3">旧尾段清理异常已跳过（${esc(ls.error_class || "Error")}）。</div>`);
        } else {
          parts.push('<div class="fs-12 t3">旧尾段清理：未开启（保留历史提醒原文）。</div>');
        }
      } else {
        parts.push('<div class="fs-12 t3">历史提醒暂保留（未自动清理）。</div>');
      }
    }
  }
  const tk = t.token_estimate || {};
  if (tk.est_tokens !== undefined) {
    parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">估算用量</span><span class="fs-12" title="按中文约 2 字符/token 粗估，仅供参考">约 <b>${tk.est_tokens}</b> Token <span class="t3">（稳定 ${tk.stable_chars ?? 0} + 动态 ${tk.dynamic_chars ?? 0} 字符）</span></span></div>`);
  }
  if (tk.simulated_chars !== undefined) {
    const maxLen = Number(tk.max_prompt_length) || 0;
    const pct = maxLen > 0 ? Math.min(100, Math.round((tk.simulated_chars / maxLen) * 100)) : 0;
    const over = tk.over_budget
      ? '<span class="badge badge--yellow">超预算</span>'
      : '<span class="badge badge--green">预算内</span>';
    parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">预算占用</span><div class="ux-prog ux-prog--wide"><span class="ux-prog-track"><i class="${tk.over_budget ? "is-warn" : "is-good"}" style="width:${pct}%"></i></span><span class="ux-prog-label">${tk.simulated_chars} / ${tk.max_prompt_length} 字符</span></div>${over}</div>`);
  }
  const stats = t.inject_stats || {};
  const statKeys = ["wb", "mem", "core_mem", "wr", "doc"];
  const statParts = statKeys.filter(k => stats[k] !== undefined)
    .map(k => `<span class="badge">${esc(MODULE_LABEL[k] || k)}×${stats[k]}</span>`);
  if (statParts.length) {
    parts.push(`<div class="trace-meta-row"><span class="fs-12 t3 nowrap">注入构成</span><div class="row-wrap">${statParts.join("")}</div></div>`);
  }
  const warns = t.warnings || [];
  if (warns.length) {
    parts.push(`<div class="note note--warn mt-2"><svg class="icon" aria-hidden="true"><use href="#i-warn"/></svg><span>${warns.map(esc).join("；")}</span></div>`);
  }
  return parts.join("");
}

/* M1b 模块 3：裁剪事件（丢段/硬切/撤回/预算预警） */
function _truncEvents(t) {
  const evs = t.truncation_events || [];
  if (!evs.length) return "";
  const KIND_LABEL = {
    section_dropped: "丢弃整段", section_trimmed: "裁减检索条目", char_slice: "尾部截断",
    trigger_log_withdrawn: "自动撤回触发日志", rag_tail_trimmed: "自动裁剪检索尾部",
    budget_projection: "预算预警",
    protected_floor_reached: "核心段超出预算", fixed_or_user_floor_reached: "系统与正文超出预算",
  };
  const rows = evs.map(e => {
    const kind = KIND_LABEL[e.kind] || e.kind;
    const sec = e.section ? ` · ${esc(labelOf(e.section, TRACE_SECTION_LABELS))}` : "";
    const extra = e.core_memory_protected ? '<span class="badge badge--green">核心记忆已保护</span>' : "";
    return `<div class="row-wrap fs-12 mb-1"><span class="badge badge--orange" title="${esc(e.where || "")}">${esc(kind)}${sec}</span><span class="t2">−${e.dropped_chars ?? "?"} 字符</span>${extra}</div>`;
  }).join("");
  return `<div class="trace-trunc">
    <div class="fs-12 t3 mb-1">裁剪记录（${evs.length}）</div>
    ${rows}
  </div>`;
}

/* M1b 模块 7：脱敏注入预览（仅每会话最新一条保留；RAG 段只给长度） */
function _preview(t, opts = {}) {
  const sections = t.prompt_preview || [];
  if (!sections.length) return "";
  const copyTarget = opts.simulate ? "sim" : t.trace_id;
  const rows = sections.map(s => {
    const note = s.note ? `<div class="t3 fs-12">${esc(s.note)}</div>` : "";
    const text = s.text
      ? `<pre class="trace-preview-text">${esc(s.text)}</pre>`
      : '<div class="t3 fs-12">（检索原文不展示）</div>';
    return `<div class="trace-preview-sec">
      <div class="fs-12 mb-1"><b title="${esc(s.name)}">${esc(labelOf(s.name, TRACE_SECTION_LABELS))}</b> <span class="t3">${s.chars ?? 0} 字符</span></div>
      ${note}${text}
    </div>`;
  }).join("");
  return `<div class="trace-preview">
    <div class="row-wrap mb-2">
      <span class="fs-12"><span class="t3">脱敏预览（分段；RAG 检索段不展示原文）：</span></span>
      <span class="grow"></span>
      <button type="button" class="btn btn--sm btn--gray" data-action="trace-copy-preview" data-target="${esc(copyTarget)}">复制全部段落文本</button>
    </div>
    ${rows}
  </div>`;
}

/* ── 模拟检索（M1b 模块 4）────────────────────────────────────────── */

async function runSimulate(el) {
  const text = ($("#simText")?.value || "").trim();
  const box = $("#simResult");
  if (!box) return;
  if (!text) {
    box.hidden = false;
    box.innerHTML = '<div class="note">请输入要模拟的文本。</div>';
    return;
  }
  let svars;
  const rawVars = ($("#simVars")?.value || "").trim();
  if (rawVars) {
    try { svars = JSON.parse(rawVars); }
    catch (e) {
      box.hidden = false;
      box.innerHTML = `<div class="note">会话变量不是合法 JSON：${esc(e.message)}</div>`;
      return;
    }
  }
  await withBusy(el, "运行中…", async () => {
    try {
      const data = await apiPost("/trace/simulate", {
        text,
        persona_id: $("#simPersona")?.value || "",
        session_vars: svars || null,
        dry_run: true,
      });
      box.hidden = false;
      box.innerHTML = _turnCard((data && data.data) || data, { simulate: true });
    } catch (e) {
      box.hidden = false;
      box.innerHTML = `<div class="note">模拟失败：${esc(e.message || String(e))}</div>`;
    }
  });
}

/* ── 静态体检（M1b 模块 5）────────────────────────────────────────── */

const LINT_CHECK_LABEL = {
  duplicate_keyword: "重复关键词", broad_keyword: "宽泛关键词",
  empty_keys: "无法触发", unreachable_entry: "灵敏度过低",
  condition_syntax: "条件语法错误", ghost_binding: "失效绑定",
  budget_ratio: "常驻占用偏高",
};

async function runLint(el) {
  const box = $("#lintResult");
  if (!box) return;
  await withBusy(el, "体检中…", async () => {
    try {
      const data = await api("/worldbook/lint");
      const findings = (data && data.findings) || [];
      const summary = (data && data.summary) || {};
      if (!findings.length) {
        box.innerHTML = '<span class="badge badge--green">全部通过</span> <span class="fs-12 t3">未发现关键词、条件、绑定或预算异常。</span>';
        return;
      }
      const chips = Object.entries(summary)
        .map(([k, n]) => `<span class="badge badge--yellow">${esc(LINT_CHECK_LABEL[k] || k)}×${n}</span>`).join(" ");
      const rows = findings.map(f => `
        <div class="trace-lint-row">
          <span class="badge ${f.level === "warn" ? "badge--yellow" : ""}">${esc(LINT_CHECK_LABEL[f.check] || f.check)}</span>
          <span class="fs-12">${f.worldbook ? `<span class="mono t3">${esc(f.worldbook)}</span> / ` : ""}<b>${esc(f.title)}</b></span>
          <span class="fs-12 t3">${esc(f.detail)}</span>
        </div>`).join("");
      box.innerHTML = `<div class="mb-2">${chips}</div>${rows}`;
    } catch (e) {
      box.innerHTML = `<div class="note">体检失败：${esc(e.message || String(e))}</div>`;
    }
  });
}

/* ── SSE 实时视图（M1b 模块 7）──────────────────────────────────────
   优先宿主桥 subscribeSSE（面板沙箱内唯一带鉴权的 EventSource 通道）；
   桥不可用（独立打开/直连模式）时降级为 15 秒轮询——面板最常见姿势是
   「开着看一眼」，轮询延迟可接受。 */

function _setLiveBtn(el, mode) {
  if (!el) return;
  el.classList.toggle("is-live", mode === "on" || mode === "poll");
  if (mode === "connecting") {
    el.innerHTML = '<span class="dot dot--orange dot--pulse" aria-hidden="true"></span>连接中…';
    el.title = "正在连接实时推送…";
  } else if (mode === "on") {
    el.innerHTML = '<span class="dot dot--green dot--pulse" aria-hidden="true"></span>实时追踪：开';
    el.title = "新轮次将实时推入列表，点击关闭";
  } else if (mode === "poll") {
    el.innerHTML = '<span class="dot dot--green" aria-hidden="true"></span>实时追踪：开';
    el.title = "当前每 15 秒自动刷新一次，点击关闭";
  } else {
    el.innerHTML = '<span class="dot" aria-hidden="true"></span>实时追踪：关';
    el.title = "开启后自动更新最新轮次的诊断记录";
  }
}

async function toggleTraceLive(el) {
  if (_traceLiveBusy) return;
  _traceLiveBusy = true;
  try {
    if (_sseSubId || _pollTimer) {
      _traceLiveEpoch += 1;
      await _stopLive();
      _setLiveBtn(el, "off");
      return;
    }
    _setLiveBtn(el, "connecting");
    const epoch = ++_traceLiveEpoch;
    const bridge = getBridge();
    if (bridge && typeof bridge.subscribeSSE === "function") {
      try {
        _sseSubId = await bridge.subscribeSSE("trace/events", {
          // P3-4：回调可能晚于切页/退订，先核对 epoch，避免旧订阅重启轮询或回填列表。
          onMessage: (msg) => { if (epoch !== _traceLiveEpoch) return; _onLiveTrace(msg?.parsed); },
          onError: () => {
            if (epoch !== _traceLiveEpoch) return;
            _sseSubId = null;
            _startPolling();
            _setLiveBtn($("#traceLiveBtn"), "poll");
          },
        });
        if (epoch !== _traceLiveEpoch) {
          try { bridge?.unsubscribeSSE?.(_sseSubId); } catch (_) { /* 已断开 */ }
          _sseSubId = null;
          return;
        }
        _setLiveBtn(el, "on");
        return;
      } catch (_) { _sseSubId = null; /* 落到轮询 */ }
    }
    if (epoch !== _traceLiveEpoch) return;
    _startPolling();
    _setLiveBtn(el, "poll");
  } finally {
    _traceLiveBusy = false;
  }
}

function _startPolling() {
  if (_pollTimer) return;
  _pollTimer = setInterval(async () => {
    if (!$("#traceList")) return;   // 页面已卸载
    try { await _loadTurns(); } catch (_) { /* 静默 */ }
  }, 15000);
}

async function _stopLive() {
  if (_sseSubId) {
    const bridge = getBridge();
    try { bridge?.unsubscribeSSE?.(_sseSubId); } catch (_) { /* 已断开 */ }
    _sseSubId = null;
  }
  if (_pollTimer) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

/* 离开诊断页时释放 SSE 订阅与 15s 轮询，并把「实时」按钮复位。
   SPA 切页不会卸载 DOM，不主动释放会让后台订阅/轮询一直跑。 */
function disposeTrace() {
  _traceLiveEpoch += 1;
  _stopLive();
  const btn = $("#traceLiveBtn");
  _setLiveBtn(btn, "off");
}

/* 实时推入：新轮次落库事件 → 会话匹配当前下拉时插到列表头 */
function _onLiveTrace(payload) {
  if (!payload || typeof payload !== "object") return;
  const box = $("#traceList");
  const sel = $("#traceSession");
  if (!box || !sel) return;
  if (sel.value && payload.target_id_hash && payload.target_id_hash !== sel.value) return;
  box.insertAdjacentHTML("afterbegin", _turnCard(payload));
  // 上限保护：列表超限砍尾部（与 TRACE_LIMIT 同口径）
  const cards = box.querySelectorAll(".trace-turn");
  if (cards.length > TRACE_LIMIT) cards[cards.length - 1].remove();
}

/* ── 交互 ─────────────────────────────────────────────────────────── */

function toggleTraceTurn(el) {
  const card = el.closest(".trace-turn");
  const body = card?.querySelector(".trace-turn-body");
  if (!body) return;
  const opening = body.hasAttribute("hidden");
  if (opening) body.removeAttribute("hidden");
  else body.setAttribute("hidden", "");
  el.setAttribute("aria-expanded", opening ? "true" : "false");
  card.classList.toggle("is-open", opening);
}

/* 预览复制：data-target="sim" 取模拟卡，否则按 trace_id 取对应卡片 */
async function copyPreviewText(el) {
  const key = el.dataset.target || "";
  const scope = key === "sim"
    ? $("#simResult")
    : document.querySelector(`.trace-turn[data-trace-id="${CSS.escape(key)}"]`);
  const text = [...(scope?.querySelectorAll(".trace-preview-sec pre.trace-preview-text") || [])]
    .map(pre => pre.textContent).join("\n\n");
  try {
    await navigator.clipboard.writeText(text);
    const orig = el.textContent;
    el.textContent = "已复制";
    setTimeout(() => { el.textContent = orig; }, 1500);
  } catch (e) {
    el.textContent = "复制失败，请手动复制";
    setTimeout(() => { el.textContent = "复制全部段落文本"; }, 2000);
  }
}
