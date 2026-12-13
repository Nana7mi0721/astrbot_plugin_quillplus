/* M10 可靠存读档、撤销读档、双档对比与纯只读章节回放组件。 */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { closeModal, openModal } from "./modal.js";
import { sandboxConfirm, showToast } from "./feedback.js";
import { $, esc, fmtTime, withBusy } from "../utils.js";

export {
  confirmSnapshotModal,
  deleteSnapshot,
  loadSnapshots,
  openSnapshotCreateModal,
  openSnapshotLoadWizard,
  openSnapshotReplay,
  openSnapshotUndoWizard,
  refreshSnapshots,
  runSnapshotDiff,
};

const KIND_LABELS = Object.freeze({
  manual: "手动存档",
  auto_pre_load: "读档前自动备份",
  scene_milestone: "场景里程碑",
});

const SCENE_STATUS_LABELS = Object.freeze({
  active: "进行中",
  paused: "已暂停",
  completed: "已结束",
  ended: "已结束",
});

const CLUE_STATUS_LABELS = Object.freeze({
  open: "未解",
  resolved: "已收束",
});

const DIFF_KIND_LABELS = Object.freeze({
  added: "新增",
  removed: "移除",
  changed: "变更",
  modified: "修改",
  status_changed: "状态变化",
});

function _statusLabel(status) {
  return SCENE_STATUS_LABELS[status] || CLUE_STATUS_LABELS[status] || status || "—";
}

function _diffKindLabel(kind) {
  return DIFF_KIND_LABELS[kind] || kind || "变更";
}

let currentScope = null;
let currentScopeKey = "";
let snapshotItems = [];
let latestQuota = null;
let undoAvailable = false;
let loadEpoch = 0;
let replayEpoch = 0;
let diffEpoch = 0;
let modalEpoch = 0;

function _scopeKey(scope) {
  if (!scope || !scope.scope_id) return "";
  return `${scope.scope_id}::${scope.persona_id ?? ""}`;
}

function _isModalOpen() {
  const scrim = $("#scrim");
  return Boolean(scrim && scrim.classList.contains("is-open") && !scrim.classList.contains("is-closing"));
}

function _setHtml(selector, html) {
  const el = $(selector);
  if (el) el.innerHTML = html;
}

function _scopeQuery(scope) {
  const p = new URLSearchParams();
  if (scope?.scope_id) p.set("scope_id", String(scope.scope_id));
  // P2-5：默认空角色（persona_id=""）也必须显式传递，避免后端按全作用域混入异角色存档。
  if (scope && scope.persona_id !== undefined && scope.persona_id !== null) {
    p.set("persona_id", String(scope.persona_id));
  }
  return p.toString();
}

function _fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}

function _kindBadge(kind) {
  const tone = kind === "auto_pre_load" ? "badge--yellow"
    : kind === "scene_milestone" ? "badge--green" : "badge--accent";
  return `<span class="badge ${tone}">${esc(KIND_LABELS[kind] || kind || "存档")}</span>`;
}

function _resetDetailPanels() {
  replayEpoch++;
  diffEpoch++;
  _setHtml("#snapshotReplayView", `<div class="fs-13 t3">点击任意存档的「章节回放」可只读浏览当时场景、事实与对话摘要（不触发读档）。</div>`);
  _setHtml("#snapshotDiffResult", `<div class="fs-13 t3">选择两份存档后点击「对比差异」查看变量、账本、线索与记忆变化。</div>`);
}

function _clearView(message = "请先在上方选择会话与角色范围。") {
  currentScopeKey = "";
  snapshotItems = [];
  latestQuota = null;
  undoAvailable = false;
  _setHtml("#snapshotQuotaBar", `<span class="t3 fs-13">${esc(message)}</span>`);
  _setHtml("#snapshotListBody", `<tr><td colspan="5" class="t3 tc">${esc(message)}</td></tr>`);
  _resetDetailPanels();
  const undoBtn = $("#snapshotUndoBtn");
  if (undoBtn) undoBtn.disabled = true;
  const fromSel = $("#snapDiffFrom"), toSel = $("#snapDiffTo");
  if (fromSel) fromSel.innerHTML = '<option value="">选择起始存档…</option>';
  if (toSel) toSel.innerHTML = '<option value="">选择对比存档…</option>';
}

function _renderQuota(quota) {
  if (!quota) {
    _setHtml("#snapshotQuotaBar", "");
    return;
  }
  const usedMb = ((Number(quota.total_compressed_bytes) || 0) / 1024 / 1024).toFixed(2);
  const totalMb = Number(quota.total_quota_mb) || 100;
  const pct = Math.min(100, Math.round((Number(quota.usage_ratio) || 0) * 100));
  const tone = pct >= 90 ? "is-warn" : "is-good";
  _setHtml(
    "#snapshotQuotaBar",
    `<div class="row-wrap">`
      + `<span class="badge badge--off">本会话存档：${Number(quota.scope_manual_count || 0)} / ${Number(quota.max_per_scope || 20)}（自动撤销 ${Number(quota.scope_auto_count || 0)} 份）</span>`
      + `<span class="badge badge--off">单档上限：${Number(quota.max_bytes_mb || 5)} MB</span>`
      + `<span class="fs-12 t3 nowrap">全实例配额</span>`
      + `<div class="ux-prog ux-prog--wide"><span class="ux-prog-track"><i class="${tone}" style="width:${pct}%"></i></span><span class="ux-prog-label">${usedMb} / ${totalMb} MB（${pct}%）</span></div>`
      + `</div>`
  );
}

function _renderDiffSelects(items) {
  const fromSel = $("#snapDiffFrom"), toSel = $("#snapDiffTo");
  if (!fromSel || !toSel) return;
  const prevFrom = fromSel.value, prevTo = toSel.value;
  const opts = items.map(it =>
    `<option value="${esc(it.snapshot_id)}">${esc(it.title || it.snapshot_id)} (${esc(fmtTime(it.created_at))})</option>`
  ).join("");
  fromSel.innerHTML = '<option value="">选择起始存档…</option>' + opts;
  toSel.innerHTML = '<option value="">选择对比存档…</option>' + opts;
  if (items.some(i => i.snapshot_id === prevFrom)) fromSel.value = prevFrom;
  else if (items.length >= 2) fromSel.value = items[1].snapshot_id;
  if (items.some(i => i.snapshot_id === prevTo)) toSel.value = prevTo;
  else if (items.length >= 1) toSel.value = items[0].snapshot_id;
}

function _renderList(items) {
  if (!items.length) {
    _setHtml("#snapshotListBody", '<tr><td colspan="5" class="t3 tc">当前会话暂无存档，点击「新建存档」创建第一个节点。</td></tr>');
    return;
  }
  const rows = items.map(it => {
    const s = it.summary || {};
    const logSuffix = s.chat_logs ? `（日志 ${s.chat_logs}）` : "";
    const summaryText = `记忆 ${s.memories ?? 0}（核心 ${s.core_memories ?? 0}） · 账本 ${s.ledger_events ?? 0} · 场景 ${s.scenes ?? 0} · 对话 ${s.host_messages ?? 0}${logSuffix}`;
    return `<tr>`
      + `<td><div><b>${esc(it.title || it.snapshot_id)}</b></div><div class="fs-12 t3">${_kindBadge(it.kind)} <span class="mono">${esc(it.snapshot_id)}</span></div>${it.note ? `<div class="fs-12 t3 mt-1">${esc(it.note)}</div>` : ""}</td>`
      + `<td class="fs-12">${esc(summaryText)}${s.active_scene_title ? `<div class="t3">当时场景：${esc(s.active_scene_title)}</div>` : ""}</td>`
      + `<td class="fs-12 nowrap">${esc(_fmtBytes(it.compressed_bytes))}</td>`
      + `<td class="fs-12 nowrap">${esc(fmtTime(it.created_at))}</td>`
      + `<td><div class="row-wrap">`
      + `<button type="button" class="btn btn--sm btn--gray" data-action="snapshot-replay" data-id="${esc(it.snapshot_id)}">章节回放</button>`
      + `<button type="button" class="btn btn--sm btn--filled" data-action="snapshot-load-preview" data-id="${esc(it.snapshot_id)}">读档</button>`
      + `<button type="button" class="btn btn--sm btn--gray" data-action="snapshot-delete" data-id="${esc(it.snapshot_id)}" data-kind="${esc(it.kind)}">删除</button>`
      + `</div></td>`
      + `</tr>`;
  }).join("");
  _setHtml("#snapshotListBody", rows);
}

async function loadSnapshots(scope) {
  const nextKey = _scopeKey(scope);
  // P2-6：切换会话/角色作用域时立即清空旧回放与双档对比并递增 replayEpoch，防晚到响应串页。
  if (nextKey !== currentScopeKey) {
    _resetDetailPanels();
  }
  currentScope = scope || null;
  currentScopeKey = nextKey;
  if (!currentScope || !currentScope.scope_id) {
    _clearView();
    return;
  }
  const epoch = ++loadEpoch;
  _setHtml("#snapshotListBody", '<tr><td colspan="5" class="t3 tc">正在加载存档列表…</td></tr>');
  try {
    const data = await api(`/snapshots/list?${_scopeQuery(currentScope)}`);
    if (epoch !== loadEpoch) return;
    snapshotItems = Array.isArray(data?.items) ? data.items : [];
    latestQuota = data?.quota || null;
    undoAvailable = Boolean(data?.undo_available);
    _renderQuota(latestQuota);
    _renderList(snapshotItems);
    _renderDiffSelects(snapshotItems);
    const undoBtn = $("#snapshotUndoBtn");
    if (undoBtn) undoBtn.disabled = !undoAvailable;
  } catch (err) {
    if (epoch !== loadEpoch) return;
    _setHtml("#snapshotListBody", `<tr><td colspan="5" class="t-danger tc">读取存档列表失败：${esc(err.message)}</td></tr>`);
  }
}

async function refreshSnapshots(btn) {
  return withBusy(btn, "刷新中…", () => loadSnapshots(currentScope));
}

function openSnapshotCreateModal() {
  if (!currentScope?.scope_id) {
    showToast("请先在上方选择会话与角色范围", "warning");
    return;
  }
  modalEpoch++;
  S._modalState = { type: "snapshot-create", scope: currentScope };
  $("#modalTitle").textContent = "新建剧情存档";
  $("#modalSaveBtn").textContent = "创建存档";
  $("#modalSaveBtn").hidden = false;
  $("#modalBody").innerHTML = `<div class="note mb-3"><span>将完整捕获当前会话与角色的全部记忆、账本、场景、规则定时状态、变量与对话历史（按单作用域隔离，不影响其他会话与用量账单）。</span></div>`
    + `<div class="form-group"><label for="snapCreateTitle">存档标题</label><input class="field field--wide" id="snapCreateTitle" maxlength="120" placeholder="例如：第一章 · 进入缘缘庄之前"></div>`
    + `<div class="form-group"><label for="snapCreateNote">备注（可选）</label><textarea class="field field--wide" id="snapCreateNote" rows="3" maxlength="500" placeholder="记录当前剧情节点或打算尝试的分支"></textarea></div>`;
  openModal();
}

async function openSnapshotReplay(el) {
  const id = el?.dataset?.id || "";
  if (!id) return;
  const epoch = ++replayEpoch;
  _setHtml("#snapshotReplayView", '<div class="fs-13 t3">正在加载只读章节回放…</div>');
  try {
    const data = await api(`/snapshots/replay?snapshot_id=${encodeURIComponent(id)}`);
    if (epoch !== replayEpoch) return;
    const chapters = Array.isArray(data?.chapters) ? data.chapters : [];
    const facts = Array.isArray(data?.confirmed_facts) ? data.confirmed_facts : [];
    const dialogue = Array.isArray(data?.dialogue_excerpt) ? data.dialogue_excerpt : [];
    const vars = data?.session_vars || {};
    const varEntries = Object.entries(vars);
    const chaptersHtml = chapters.length
      ? chapters.map(ch => {
          const clues = (ch.clues || []).map(c => `<span class="badge ${c.status === "resolved" ? "badge--green" : "badge--yellow"}">${esc(c.title)}（${c.status === "resolved" ? "已收束" : "未解"}）</span>`).join(" ");
          return `<div class="result-card mb-2">`
            + `<div class="row-wrap"><b>${esc(ch.title)}</b><span class="badge badge--off">${esc(_statusLabel(ch.status))}</span>${ch.location ? `<span class="fs-12 t3">地点：${esc(ch.location)}</span>` : ""}${ch.story_time ? `<span class="fs-12 t3">剧情时间：${esc(ch.story_time)}</span>` : ""}</div>`
            + `${ch.goal ? `<div class="fs-12 mt-1">目标：${esc(ch.goal)}</div>` : ""}`
            + `${clues ? `<div class="row-wrap mt-1">${clues}</div>` : ""}`
            + `${ch.recap?.summary ? `<div class="fs-12 t3 mt-1">回顾：${esc(ch.recap.summary)}</div>` : ""}`
            + `</div>`;
        }).join("")
      : '<div class="fs-13 t3">该存档点暂无场景记录。</div>';
    const factsHtml = facts.length
      ? facts.map(f => `<div class="fs-12 mb-1"><b>${esc(f.subject)}</b> ${esc(f.predicate)} ${esc(f.object)} <span class="t3">${esc(f.story_time || "")}</span></div>`).join("")
      : '<div class="fs-13 t3">暂无已确认账本事实。</div>';
    const dlgHtml = dialogue.length
      ? dialogue.map(d => `<div class="result-card mb-1"><span class="badge ${d.role === "user" ? "badge--accent" : "badge--off"}">${d.role === "user" ? "玩家" : "角色"}</span> <span class="fs-12">${esc(d.excerpt)}</span></div>`).join("")
      : '<div class="fs-13 t3">暂无对话摘要。</div>';
    _setHtml(
      "#snapshotReplayView",
      `<div class="note mb-3"><span><b>只读回放</b>：当前仅浏览存档「${esc(data.title || id)}」（${esc(fmtTime(data.created_at))}）的历史内容，绝不修改当前剧情或触发读档。</span></div>`
        + (varEntries.length ? `<div class="row-wrap mb-3">${varEntries.map(([k, v]) => `<span class="badge badge--off">${esc(k)}：${esc(String(v))}</span>`).join("")}</div>` : "")
        + `<div class="mb-3"><div class="cfg-field-label mb-1">场景与线索（${chapters.length}）</div>${chaptersHtml}</div>`
        + `<div class="mb-3"><div class="cfg-field-label mb-1">已确认账本事实（${facts.length}）</div>${factsHtml}</div>`
        + `<div><div class="cfg-field-label mb-1">近期对话摘要（${dialogue.length}）</div>${dlgHtml}</div>`
    );
    $("#snapshotReplayView")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) {
    if (epoch !== replayEpoch) return;
    _setHtml("#snapshotReplayView", `<div class="fs-13 t-danger">读取章节回放失败：${esc(err.message)}</div>`);
    showToast(`读取回放失败：${err.message}`, "error");
  }
}

async function runSnapshotDiff(btn) {
  const fromId = $("#snapDiffFrom")?.value || "";
  const toId = $("#snapDiffTo")?.value || "";
  if (!fromId || !toId) {
    showToast("请先选择两份存档进行对比", "warning");
    return;
  }
  if (fromId === toId) {
    showToast("请选择两份不同的存档", "warning");
    return;
  }
  const epoch = ++diffEpoch;
  return withBusy(btn, "对比中…", async () => {
    try {
      const diff = await api(`/snapshots/diff?from=${encodeURIComponent(fromId)}&to=${encodeURIComponent(toId)}`);
      if (epoch !== diffEpoch) return;
      const d = diff?.counts_delta || {};
      const fmtDelta = n => (Number(n) > 0 ? `+${n}` : String(Number(n) || 0));
      const varsHtml = (diff.session_vars || []).length
        ? diff.session_vars.map(v => `<div class="fs-12"><b>${esc(v.key)}</b>：${esc(String(v.before ?? "（无）"))} → ${esc(String(v.after ?? "（已移除）"))}</div>`).join("")
        : '<div class="fs-12 t3">状态变量无变化</div>';
      const led = diff.ledger || {};
      const mem = diff.memories || {};
      const scHtml = (diff.scenes || []).length
        ? diff.scenes.map(s => `<div class="fs-12">${esc(s.title || s.scene_id)}（${esc(_diffKindLabel(s.kind))}${s.before_status ? `：${esc(_statusLabel(s.before_status))} → ${esc(_statusLabel(s.after_status))}` : ""}）</div>`).join("")
        : '<div class="fs-12 t3">场景无变化</div>';
      const clHtml = (diff.clues || []).length
        ? diff.clues.map(c => `<div class="fs-12">[${esc(c.scene_title)}] ${esc(c.text)}（${esc(_diffKindLabel(c.kind))}${c.before_status ? `：${esc(_statusLabel(c.before_status))} → ${esc(_statusLabel(c.after_status))}` : ""}）</div>`).join("")
        : '<div class="fs-12 t3">线索无变化</div>';
      _setHtml(
        "#snapshotDiffResult",
        `<div class="row-wrap mb-2">`
          + `<span class="badge badge--off">记忆：${fmtDelta(d.memories)}（核心 ${fmtDelta(d.core_memories)}）</span>`
          + `<span class="badge badge--off">账本：${fmtDelta(d.ledger_events)}（确认 ${fmtDelta(d.confirmed_events)}）</span>`
          + `<span class="badge badge--off">场景：${fmtDelta(d.scenes)}</span>`
          + `<span class="badge badge--off">未解线索：${fmtDelta(d.open_clues)}</span>`
          + `<span class="badge badge--off">对话：${fmtDelta(d.host_messages)}</span>`
          + `</div>`
          + `<div class="cfg-cols">`
          + `<div class="result-card"><div class="cfg-field-label mb-1">状态变量变化</div>${varsHtml}</div>`
          + `<div class="result-card"><div class="cfg-field-label mb-1">记忆变更明细</div><div class="fs-12">新增 ${Number(mem.added_total) || 0} · 移除 ${Number(mem.removed_total) || 0} · 内容/状态修改 ${Number(mem.modified_total) || 0}</div></div>`
          + `<div class="result-card"><div class="cfg-field-label mb-1">账本事件变化</div><div class="fs-12">新增 ${Number(led.added_total) || 0} · 移除 ${Number(led.removed_total) || 0} · 状态/内容变化 ${Number(led.changed_total) || 0}</div></div>`
          + `<div class="result-card"><div class="cfg-field-label mb-1">场景与线索变化</div>${scHtml}${clHtml}</div>`
          + `</div>`
      );
    } catch (err) {
      if (epoch !== diffEpoch) return;
      _setHtml("#snapshotDiffResult", `<div class="fs-13 t-danger">对比失败：${esc(err.message)}</div>`);
      showToast(`对比失败：${err.message}`, "error");
    }
  });
}

function _renderPreviewBody(preview, heading) {
  const snap = preview.snapshot || {};
  const delta = (preview.diff || {}).counts_delta || {};
  const fmtDelta = n => (Number(n) > 0 ? `+${n}` : String(Number(n) || 0));
  const warnings = (preview.warnings || []).map(w => `<div class="note note--warn mb-2"><span>${esc(w)}</span></div>`).join("");
  const irrev = (preview.irreversible_external_items || []).map(item => `<li>${esc(item)}</li>`).join("");
  return `<div class="mb-3"><b>${esc(heading)}</b>：${esc(snap.title || snap.snapshot_id)} <span class="mono fs-12 t3">${esc(snap.snapshot_id || "")}</span></div>`
    + `<div class="row-wrap mb-3">`
    + `<span class="badge badge--off">受影响入口：${Number((preview.affected_origins || []).length) || 0} 个</span>`
    + `<span class="badge badge--off">记忆 ${fmtDelta(delta.memories)}（核心 ${fmtDelta(delta.core_memories)}）</span>`
    + `<span class="badge badge--off">账本 ${fmtDelta(delta.ledger_events)}</span>`
    + `<span class="badge badge--off">场景 ${fmtDelta(delta.scenes)}</span>`
    + `<span class="badge badge--off">对话 ${fmtDelta(delta.host_messages)}</span>`
    + `</div>`
    + warnings
    + (preview.auto_undo_snapshot ? '<div class="note mb-3"><span>执行读档前会自动拍取一份完整备份，后续可随时一键「撤销上次读档」复活当前全部数据。</span></div>' : "")
    + `<div class="result-card"><div class="cfg-field-label mb-1">不可恢复的外部项说明</div><ul class="fs-12 m-0" style="padding-left:18px">${irrev}</ul></div>`;
}

async function openSnapshotLoadWizard(el) {
  const id = el?.dataset?.id || "";
  if (!id || !currentScope?.scope_id) return;
  const epoch = ++modalEpoch;
  const scopeSnap = { scope_id: currentScope.scope_id, persona_id: currentScope.persona_id || "" };
  // P2-3：以独立占位对象标记加载态并按引用比对，防止 writing.js 等仅设 S._modalMode 且置空 S._modalState 的弹窗被晚到响应覆盖。
  const pendingState = { type: "snapshot-load-loading" };
  S._modalState = pendingState;
  $("#modalTitle").textContent = "读档影响预览";
  $("#modalBody").innerHTML = '<div class="fs-13 t3">正在计算当前运行态与目标存档的差异…</div>';
  $("#modalSaveBtn").hidden = true;
  openModal();
  try {
    const preview = await apiPost("/snapshots/preview-load", {
      snapshot_id: id,
      scope_id: scopeSnap.scope_id,
      persona_id: scopeSnap.persona_id,
    });
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== pendingState) return;
    S._modalState = {
      type: "snapshot-load",
      snapshot_id: id,
      scope_id: scopeSnap.scope_id,
      persona_id: scopeSnap.persona_id,
      expected_revision: preview.expected_revision,
    };
    $("#modalBody").innerHTML = _renderPreviewBody(preview, "目标存档");
    $("#modalSaveBtn").textContent = "确认读档";
    $("#modalSaveBtn").hidden = false;
  } catch (err) {
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== pendingState) return;
    $("#modalBody").innerHTML = `<div class="fs-13 t-danger">生成预览失败：${esc(err.message)}</div>`;
    showToast(`读档预览失败：${err.message}`, "error");
  }
}

async function openSnapshotUndoWizard() {
  if (!currentScope?.scope_id) return;
  const epoch = ++modalEpoch;
  const scopeSnap = { scope_id: currentScope.scope_id, persona_id: currentScope.persona_id || "" };
  // P2-3：同 openSnapshotLoadWizard，使用独立占位令牌按对象引用比对，拦截跨模块弹窗竞态。
  const pendingState = { type: "snapshot-undo-loading" };
  S._modalState = pendingState;
  $("#modalTitle").textContent = "撤销上次读档预览";
  $("#modalBody").innerHTML = '<div class="fs-13 t3">正在读取读档前自动备份…</div>';
  $("#modalSaveBtn").hidden = true;
  openModal();
  try {
    const preview = await apiPost("/snapshots/undo-load", {
      scope_id: scopeSnap.scope_id,
      persona_id: scopeSnap.persona_id,
      preview: true,
    });
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== pendingState) return;
    S._modalState = {
      type: "snapshot-undo",
      scope_id: scopeSnap.scope_id,
      persona_id: scopeSnap.persona_id,
      expected_revision: preview.expected_revision,
    };
    $("#modalBody").innerHTML = _renderPreviewBody(preview, "撤销恢复至读档前备份");
    $("#modalSaveBtn").textContent = "确认撤销读档";
    $("#modalSaveBtn").hidden = false;
  } catch (err) {
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== pendingState) return;
    $("#modalBody").innerHTML = `<div class="fs-13 t-danger">无法预览撤销读档：${esc(err.message)}</div>`;
    showToast(`撤销预览失败：${err.message}`, "error");
  }
}

async function confirmSnapshotModal(onReloadWorkspace) {
  const st = S._modalState;
  // P2-3：忽略 snapshot-load-loading / snapshot-undo-loading 等预览加载占位态，仅响应可提交态。
  if (!st || !["snapshot-create", "snapshot-load", "snapshot-undo"].includes(st.type)) return;
  const btn = $("#modalSaveBtn");
  const busyText = st.type === "snapshot-create" ? "创建中…"
    : st.type === "snapshot-load" ? "读档中…" : "撤销中…";
  // P2：withBusy 仅包裹网络请求，待其 finally 恢复按钮后再执行 closeModal()，
  // 避免 withBusy 的 el.innerHTML = orig 覆写 closeModal() 复位后的「保存」文案。
  if (st.type === "snapshot-create") {
    const title = ($("#snapCreateTitle")?.value || "").trim();
    const note = ($("#snapCreateNote")?.value || "").trim();
    const ok = await withBusy(btn, busyText, async () => {
      try {
        await apiPost("/snapshots/create", {
          scope_id: st.scope.scope_id,
          persona_id: st.scope.persona_id || "",
          title,
          note,
        });
        return true;
      } catch (err) {
        showToast(`创建存档失败：${err.message}`, "error");
        return false;
      }
    });
    if (ok) {
      closeModal();
      showToast("存档已创建（SHA-256 校验通过）", "success");
      await loadSnapshots(currentScope);
    }
    return;
  }
  if (st.type === "snapshot-load") {
    const ok = await withBusy(btn, busyText, async () => {
      try {
        await apiPost("/snapshots/load", {
          snapshot_id: st.snapshot_id,
          scope_id: st.scope_id,
          persona_id: st.persona_id,
          expected_revision: st.expected_revision,
          confirm: true,
        });
        return true;
      } catch (err) {
        showToast(`读档失败：${err.message}`, "error");
        return false;
      }
    });
    if (ok) {
      closeModal();
      showToast("读档已完成，已保留读档前自动撤销备份", "success");
      if (typeof onReloadWorkspace === "function") await onReloadWorkspace();
      else await loadSnapshots(currentScope);
    }
    return;
  }
  if (st.type === "snapshot-undo") {
    const ok = await withBusy(btn, busyText, async () => {
      try {
        await apiPost("/snapshots/undo-load", {
          scope_id: st.scope_id,
          persona_id: st.persona_id,
          expected_revision: st.expected_revision,
          confirm: true,
        });
        return true;
      } catch (err) {
        showToast(`撤销读档失败：${err.message}`, "error");
        return false;
      }
    });
    if (ok) {
      closeModal();
      showToast("已撤销上次读档并恢复读档前全部数据", "success");
      if (typeof onReloadWorkspace === "function") await onReloadWorkspace();
      else await loadSnapshots(currentScope);
    }
  }
}

function deleteSnapshot(el) {
  const id = el?.dataset?.id || "";
  const kind = el?.dataset?.kind || "manual";
  if (!id) return;
  const isAuto = kind === "auto_pre_load";
  const msg = isAuto
    ? "这是读档前自动撤销备份档，删除后将无法通过该档撤销上次读档。确定删除吗？"
    : "确定删除这份存档并释放磁盘配额吗？";
  sandboxConfirm(msg, async () => {
    try {
      await apiPost("/snapshots/delete", { snapshot_id: id, confirm_protected: isAuto });
      showToast("存档已删除", "success");
      await loadSnapshots(currentScope);
    } catch (err) {
      showToast(`删除失败：${err.message}`, "error");
    }
  }, true, "", { title: "删除存档", okText: "确认删除" });
}
