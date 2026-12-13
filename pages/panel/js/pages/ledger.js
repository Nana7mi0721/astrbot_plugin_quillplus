/* M8 剧情工作台：场景、事实台账与共享时间线；写操作均以 revision 防止覆盖并发修改。 */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { closeModal, openModal } from "../components/modal.js";
import { sandboxConfirm, showToast } from "../components/feedback.js";
import { loadSnapshots } from "../components/snapshots.js";
import { $, $$, esc, fmtTime, withBusy } from "../utils.js";

export {
  changeLedgerPage, endScene, loadNarrative, onNarrativeScopeChange,
  openFactEditor, openSceneEditor, refreshNarrative, reviewFact, saveFact,
  saveNarrativeModal, saveScene, setClueStatus, showFactDetail,
  showSceneDetail, switchNarrativeSubtab, switchScene,
};

const LEDGER_PER_PAGE = 50;
const STATUS_LABELS = Object.freeze({
  pending: "待确认", confirmed: "已确认", conflict: "冲突",
  rejected: "已拒绝", superseded: "已替代",
});
const KIND_LABELS = Object.freeze({ goal: "目标", fact: "事实" });

let scopes = [];
let selectedScope = null;
let scenes = [];
let currentSceneId = "";
let ledgerItems = [];
let ledgerPage = 1;
let ledgerPages = 1;
let ledgerTotal = 0;
let detailEvent = null;
let refreshEpoch = 0;
let sceneDetailEpoch = 0;
let modalEpoch = 0;
let activeSubtab = "workspace";

function switchNarrativeSubtab(elOrTab) {
  const tab = typeof elOrTab === "string"
    ? elOrTab
    : (elOrTab?.dataset?.subtab || "workspace");
  activeSubtab = tab === "snapshots" ? "snapshots" : "workspace";
  const wsView = $("#narrativeViewWorkspace");
  const snapView = $("#narrativeViewSnapshots");
  const wsBtn = $("#narrativeTabWorkspace");
  const snapBtn = $("#narrativeTabSnapshots");
  if (wsView) wsView.hidden = activeSubtab !== "workspace";
  if (snapView) snapView.hidden = activeSubtab !== "snapshots";
  if (wsBtn) {
    wsBtn.classList.toggle("btn--filled", activeSubtab === "workspace");
    wsBtn.classList.toggle("btn--gray", activeSubtab !== "workspace");
    wsBtn.setAttribute("aria-selected", activeSubtab === "workspace" ? "true" : "false");
  }
  if (snapBtn) {
    snapBtn.classList.toggle("btn--filled", activeSubtab === "snapshots");
    snapBtn.classList.toggle("btn--gray", activeSubtab !== "snapshots");
    snapBtn.setAttribute("aria-selected", activeSubtab === "snapshots" ? "true" : "false");
  }
  if (activeSubtab === "snapshots") {
    loadSnapshots(selectedScope);
  }
}

function _scopeKey(scope) {
  return JSON.stringify([String(scope?.scope_id || ""), String(scope?.persona_id || "")]);
}

function _query(scope, extra = {}) {
  const params = new URLSearchParams({
    scope_id: scope?.scope_id || "",
    persona_id: scope?.persona_id || "",
    ...extra,
  });
  return params.toString();
}

function _text(value, fallback = "") {
  if (value == null || value === "") return fallback;
  if (Array.isArray(value)) return value.map(v => _text(v)).filter(Boolean).join("、") || fallback;
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function _list(value) {
  return String(value || "").split(/[\n,，]/).map(v => v.trim()).filter(Boolean);
}

function _idOf(value) {
  if (value && typeof value === "object") {
    return value.dataset?.id || value.dataset?.sceneId || value.dataset?.eventId || "";
  }
  return value == null ? "" : String(value);
}

function _scopeFromControl() {
  const select = $("#narrativeScope");
  const index = Number(select?.value);
  return Number.isInteger(index) && scopes[index] ? scopes[index] : null;
}

function _setHtml(selector, html) {
  const el = $(selector);
  if (el) el.innerHTML = html;
}

function _setPager() {
  _setHtml("#ledgerPageInfo", esc(`共 ${ledgerTotal} 条 · 第 ${ledgerPage}/${ledgerPages} 页`));
  const prev = $("#ledgerPrev"), next = $("#ledgerNext");
  if (prev) prev.disabled = ledgerPage <= 1;
  if (next) next.disabled = ledgerPage >= ledgerPages;
}

function _statusBadge(status) {
  const tone = status === "confirmed" ? "badge--green"
    : status === "conflict" ? "badge--red"
      : status === "pending" ? "badge--yellow" : "badge--off";
  return `<span class="badge ${tone}">${esc(STATUS_LABELS[status] || status || "未知")}</span>`;
}

function _kindBadge(kind) {
  const goal = kind === "goal";
  return `<span class="badge ${goal ? "badge--accent" : "badge--green"}" title="${goal ? "剧情目标，不等同于已发生事实" : "已记录的事实条目"}">${esc(KIND_LABELS[kind] || kind || "事实")}</span>`;
}

function _sceneStatusBadge(scene, current = false) {
  const status = scene?.status || "active";
  if (current) return `<span class="badge badge--accent">当前场景${status === "paused" ? " · 已暂停" : ""}</span>`;
  const label = status === "active" ? "可切换" : status === "paused" ? "已暂停" : status === "completed" ? "已结束" : status;
  return `<span class="badge ${status === "active" ? "badge--green" : "badge--off"}">${esc(label)}</span>`;
}

function _knownBy(value, fallback = "未记录") {
  if (Array.isArray(value) && value.length === 0) return "本空间公开";
  return _text(value, fallback);
}

function _clearWorkspace(message = "请选择会话范围。") {
  sceneDetailEpoch++;
  scenes = [];
  currentSceneId = "";
  ledgerItems = [];
  ledgerTotal = 0;
  ledgerPage = ledgerPages = 1;
  _setHtml("#narrativeStatus", `<span class="t3">${esc(message)}</span>`);
  _setHtml("#sceneList", `<div class="empty-state"><div class="empty-title">暂无场景</div><div class="empty-desc">${esc(message)}</div></div>`);
  _setHtml("#currentScene", '<span class="t3">当前没有进行中的场景</span>');
  _setHtml("#sceneDetail", '<div class="fs-13 t3">选择场景后查看目标、线索与回顾。</div>');
  _setHtml("#ledgerBody", `<tr><td colspan="6" class="t3 tc">${esc(message)}</td></tr>`);
  _setHtml("#timelineList", `<div class="fs-13 t3 tc p-3">${esc(message)}</div>`);
  _setPager();
  for (const id of ["#narrativeNewScene", "#narrativeNewFact"]) {
    const button = $(id);
    if (button) button.disabled = true;
  }
}

function _renderStatus(status) {
  const feature = (enabled, label) => `<span class="badge ${enabled ? "badge--green" : "badge--off"}">${esc(label)}${enabled ? "已启用" : "未启用"}</span>`;
  _setHtml("#narrativeStatus", `<div class="row-wrap">
    ${feature(status?.ledger_enabled, "事实台账 ")}
    ${feature(status?.scene_enabled, "场景 ")}
    ${feature(status?.extract_enabled, "自动提取 ")}
    <span class="badge ${Number(status?.pending_count) ? "badge--yellow" : "badge--off"}">待确认 ${Number(status?.pending_count || 0)}</span>
    <span class="badge ${Number(status?.conflict_count) ? "badge--red" : "badge--off"}">冲突 ${Number(status?.conflict_count || 0)}</span>
  </div>`);
  // P3-6：关闭注入开关时仍保留离线管理能力，有选中会话即可新建场景或事实。
  const hasScope = Boolean(selectedScope);
  const newScene = $("#narrativeNewScene"), newFact = $("#narrativeNewFact");
  if (newScene) newScene.disabled = !hasScope;
  if (newFact) newFact.disabled = !hasScope;
}

function _renderScenes(data) {
  scenes = Array.isArray(data?.items) ? data.items : [];
  const current = data?.current_scene;
  currentSceneId = typeof current === "object" ? _text(current?.scene_id) : _text(current);
  if (!currentSceneId) currentSceneId = scenes.find(s => s.status === "active")?.scene_id || "";
  const currentScene = scenes.find(s => s.scene_id === currentSceneId);
  _setHtml("#currentScene", currentScene
    ? `<div class="row-wrap"><strong>${esc(currentScene.title || "未命名场景")}</strong>${_sceneStatusBadge(currentScene, true)}<span class="fs-12 t3">${esc(_text(currentScene.story_time, "未设定故事时间"))}</span></div>`
    : '<span class="t3">当前没有进行中的场景，可新建或切换场景。</span>');
  _setHtml("#sceneList", scenes.length ? scenes.map(scene => {
    const id = _text(scene.scene_id);
    const isCurrent = id === currentSceneId;
    const completed = scene.status === "completed";
    const clues = Array.isArray(scene.clues) ? scene.clues : [];
    const openClues = clues.filter(c => c.status !== "resolved").length;
    return `<article class="result-card">
      <div class="result-head mb-2">
        <span class="result-source">${esc(scene.title || "未命名场景")}</span>
        ${_sceneStatusBadge(scene, isCurrent)}
        <span class="badge ${openClues ? "badge--yellow" : "badge--off"}">未解线索 ${openClues}</span>
      </div>
      <div class="fs-12 t3 mb-2">${esc(_text(scene.location, "地点未定"))} · ${esc(_text(scene.story_time, "故事时间未定"))} · v${Number(scene.revision || 1)}</div>
      <div class="row-wrap">
        <button type="button" class="btn btn--sm btn--gray" data-action="narrative-scene-detail" data-id="${esc(id)}">详情</button>
        ${!completed ? `<button type="button" class="btn btn--sm btn--gray" data-action="narrative-scene-edit" data-id="${esc(id)}">编辑</button>` : ""}
        ${!completed && !isCurrent ? `<button type="button" class="btn btn--sm btn--filled" data-action="narrative-scene-switch" data-id="${esc(id)}">切换至此</button>` : ""}
        ${!completed && isCurrent ? `<button type="button" class="btn btn--sm btn--gray" data-action="narrative-scene-end" data-id="${esc(id)}">结束场景</button>` : ""}
      </div>
    </article>`;
  }).join("") : '<div class="empty-state"><div class="empty-title">暂无场景</div><div class="empty-desc">点击“新建场景”记录目标、参与者与线索。</div></div>');
}

function _recapLines(value) {
  if (value == null || value === "") return [];
  if (Array.isArray(value)) return value.flatMap(item => _recapLines(item));
  if (typeof value !== "object") return [String(value)];
  const direct = value.text ?? value.content ?? value.summary ?? value.description;
  if (direct != null && typeof direct !== "object") {
    const prefix = value.title || value.name || value.subject;
    return [prefix ? `${prefix}：${direct}` : String(direct)];
  }
  return Object.entries(value).flatMap(([key, item]) => {
    const lines = _recapLines(item);
    return lines.map(line => `${key}：${line}`);
  });
}

function _recapSection(title, value) {
  const lines = _recapLines(value);
  return lines.length ? `【${title}】\n${lines.map(line => `• ${line}`).join("\n")}` : "";
}

function _formatRecapContent(content) {
  if (!content || typeof content !== "object" || Array.isArray(content)) return _text(content, "尚未生成场景回顾。");
  const parts = [
    _recapSection("发生了什么", content.happened),
    _recapSection("关系、物品与任务变化", content.changes),
    _recapSection("未收束线索", content.open_clues),
  ];
  if (Array.isArray(content.sections)) {
    content.sections.forEach((section, index) => {
      if (section && typeof section === "object" && !Array.isArray(section)) {
        const title = section.title || section.name || `补充 ${index + 1}`;
        const body = section.content ?? section.items ?? section.text ?? section.summary ?? section;
        parts.push(_recapSection(title, body));
      } else parts.push(_recapSection(`补充 ${index + 1}`, section));
    });
  } else if (content.sections && typeof content.sections === "object") {
    Object.entries(content.sections).forEach(([title, body]) => {
      if (!["发生了什么", "变化", "未收束线索"].includes(title)) parts.push(_recapSection(title, body));
    });
  } else parts.push(_recapSection("补充", content.sections));
  parts.push(_recapSection("边界", content.boundary));
  return parts.filter(Boolean).join("\n\n") || "回顾已生成，但暂无可展示内容。";
}

function _recapInfo(recap) {
  if (!recap) return { text: "尚未生成场景回顾。", stale: false, reason: "" };
  if (typeof recap === "string") return { text: recap, stale: false, reason: "" };
  const content = recap.text ?? recap.content ?? recap.recap ?? recap.summary;
  return {
    text: recap.content && typeof recap.content === "object"
      ? _formatRecapContent(recap.content) : _text(content, "尚未生成场景回顾。"),
    stale: !!(recap.stale || recap.is_stale || recap.freshness === "stale"),
    reason: _text(recap.stale_reason || recap.reason),
  };
}

function _renderSceneDetail(scene, recap) {
  if (!scene) {
    _setHtml("#sceneDetail", '<div class="fs-13 t3">选择场景后查看目标、线索与回顾。</div>');
    return;
  }
  const id = _text(scene.scene_id);
  const clues = Array.isArray(scene.clues) ? scene.clues : [];
  const recapData = _recapInfo(recap);
  _setHtml("#sceneDetail", `<div class="card-body-inner">
    <div class="row-wrap mb-2"><strong>${esc(scene.title || "未命名场景")}</strong>${_sceneStatusBadge(scene, id === currentSceneId)}<span class="badge badge--off">v${Number(scene.revision || 1)}</span><span class="grow"></span>${scene.status !== "completed" ? `<button type="button" class="btn btn--sm btn--gray" data-action="narrative-scene-edit" data-id="${esc(id)}">编辑场景</button>` : ""}</div>
    <div class="stat-grid mb-3">
      <div class="stat-cell"><div class="fs-13">${esc(_text(scene.story_time, "—"))}</div><div class="stat-cell-label">故事时间</div></div>
      <div class="stat-cell"><div class="fs-13">${esc(_text(scene.location, "—"))}</div><div class="stat-cell-label">地点</div></div>
      <div class="stat-cell"><div class="fs-13">${esc(_text(scene.pov, "—"))}</div><div class="stat-cell-label">视角</div></div>
    </div>
    <div class="form-group"><div class="cfg-field-label">场景目标</div><div class="note"><span>${esc(_text(scene.goal, "尚未设定目标"))}</span></div></div>
    <div class="row-desc"><b>参与者：</b>${esc(_text(scene.participants, "未记录"))}</div>
    <div class="row-desc"><b>进入条件：</b>${esc(_text(scene.entry_condition, "未记录"))}</div>
    <div class="row-desc"><b>完成条件：</b>${esc(_text(scene.completion_condition, "未记录"))}</div>
    <div class="row-desc"><b>关联引用：</b>${esc(_text(scene.refs, "无"))}</div>
    <div class="form-group mt-3"><div class="cfg-field-label">线索（解决后可重开）</div>${clues.length ? clues.map(clue => {
      const resolved = clue.status === "resolved";
      return `<div class="row-wrap mb-2"><span class="badge ${resolved ? "badge--green" : "badge--yellow"}">${resolved ? "已解决" : "待解决"}</span><span class="grow">${esc(clue.text || "未命名线索")}</span><button type="button" class="btn btn--sm btn--gray" data-action="narrative-clue-status" data-scene-id="${esc(id)}" data-clue-id="${esc(clue.clue_id)}" data-status="${resolved ? "open" : "resolved"}">${resolved ? "重开" : "标记解决"}</button></div>`;
    }).join("") : '<div class="fs-13 t3">暂无线索，可在编辑场景时添加。</div>'}</div>
    <div class="form-group"><div class="cfg-field-label">场景回顾</div>${recapData.stale ? `<div class="note note--warn mb-2"><span>回顾可能已过期，场景内容在生成后发生变化。${esc(recapData.reason)}</span></div>` : ""}<pre class="cell-pre pre-wrap">${esc(recapData.text)}</pre></div>
  </div>`);
}

function _renderLedger() {
  _setHtml("#ledgerBody", ledgerItems.length ? ledgerItems.map(event => {
    const id = _text(event.event_id);
    const confidence = event.confidence == null ? "—" : `${Math.round(Number(event.confidence) * 100)}%`;
    return `<tr>
      <td>${_kindBadge(event.kind)}<div class="fs-11 t3 mt-1">#${esc(id)}</div></td>
      <td><div><b>${esc(_text(event.subject, "—"))}</b> ${esc(_text(event.predicate))}</div><div class="cell-pre">${esc(_text(event.object, "—"))}</div><div class="fs-11 t3 mt-1">知悉：${esc(_knownBy(event.known_by))}</div></td>
      <td>${_statusBadge(event.status)}${event.status === "conflict" ? '<div class="fs-11 t-danger mt-1">需要人工处理</div>' : ""}${event.superseded_by ? `<div class="fs-11 t3 mt-1">由 #${esc(event.superseded_by)} 替代</div>` : ""}</td>
      <td class="fs-12"><span title="置信度">${esc(confidence)}</span><div class="t3">v${Number(event.revision || 1)}</div></td>
      <td class="fs-12 t3"><div>故事：${esc(_text(event.story_time, "—"))}</div><div>事件：${esc(_text(event.event_time, "—"))}</div><div>记录：${esc(fmtTime(event.recorded_at))}</div></td>
      <td class="cell-actions"><button type="button" class="btn btn--sm btn--gray" data-action="narrative-fact-detail" data-id="${esc(id)}">详情 / 来源</button>
        ${["pending", "conflict"].includes(event.status) ? `<button type="button" class="btn btn--sm btn--filled" data-action="narrative-fact-review" data-id="${esc(id)}" data-review="confirm">确认</button><button type="button" class="btn btn--sm btn--gray" data-action="narrative-fact-review" data-id="${esc(id)}" data-review="reject">拒绝</button>` : ""}
      </td>
    </tr>`;
  }).join("") : '<tr><td colspan="6" class="t3 tc">暂无事实或目标。可点击“新建事实”手动记录，管理员创建即已确认。</td></tr>');
  _setPager();
}

function _timelineParts(item) {
  const type = item?.type || "event";
  const payload = item?.[type] && typeof item[type] === "object" ? item[type] : item;
  return { type, payload };
}

function _renderTimeline(items) {
  _setHtml("#timelineList", items.length ? items.map(item => {
    const { type, payload } = _timelineParts(item);
    const eventId = _text(payload.event_id || item.event_id);
    const sceneId = _text(payload.scene_id || payload.sceneId || payload.related_scene_id || payload.scene?.scene_id
      || item.scene_id || item.sceneId || item.related_scene_id || item.scene?.scene_id);
    const time = _text(payload.story_time || payload.event_time || payload.recorded_at || payload.created_at || payload.sort_time || item.sort_time, "时间未记录");
    if (type === "event") {
      return `<article class="result-card"><div class="result-head mb-1">${_kindBadge(payload.kind)}${_statusBadge(payload.status)}<span class="fs-11 t3">${esc(time)}</span></div><div class="fs-13"><b>${esc(_text(payload.subject))}</b> ${esc(_text(payload.predicate))} ${esc(_text(payload.object))}</div><button type="button" class="btn btn--sm btn--gray mt-2" data-action="narrative-fact-detail" data-id="${esc(eventId)}">查看事实证据与来源</button></article>`;
    }
    if (type === "scene") {
      return `<article class="result-card"><div class="result-head mb-1"><span class="badge badge--accent">场景</span><span class="result-source">${esc(payload.title || "未命名场景")}</span><span class="fs-11 t3">${esc(time)}</span></div><div class="fs-12 t3">${esc(_text(payload.goal, "无场景目标"))}</div>${sceneId ? `<button type="button" class="btn btn--sm btn--gray mt-2" data-action="narrative-scene-detail" data-id="${esc(sceneId)}">跳转场景证据</button>` : ""}</article>`;
    }
    const recap = _recapInfo(payload);
    return `<article class="result-card"><div class="result-head mb-1"><span class="badge">回顾</span>${recap.stale ? '<span class="badge badge--orange">可能过期</span>' : ""}<span class="fs-11 t3">${esc(time)}</span></div><div class="cell-pre">${esc(recap.text)}</div>${sceneId ? `<button type="button" class="btn btn--sm btn--gray mt-2" data-action="narrative-scene-detail" data-id="${esc(sceneId)}">查看关联场景</button>` : ""}</article>`;
  }).join("") : '<div class="empty-state"><div class="empty-title">时间线暂无内容</div><div class="empty-desc">确认事实或建立场景后，可从这里跳转原始证据。</div></div>');
}

async function _loadCurrentSceneDetail(scope, epoch) {
  const detailEpoch = ++sceneDetailEpoch;
  if (!currentSceneId) { _renderSceneDetail(null); return; }
  const scopeKey = _scopeKey(scope);
  try {
    const data = await api(`/scene/get?${_query(scope, { scene_id: currentSceneId })}`);
    if (epoch !== refreshEpoch || detailEpoch !== sceneDetailEpoch || _scopeKey(selectedScope) !== scopeKey) return;
    _renderSceneDetail(data?.scene, data?.recap);
  } catch (error) {
    if (epoch !== refreshEpoch || detailEpoch !== sceneDetailEpoch || _scopeKey(selectedScope) !== scopeKey) return;
    _setHtml("#sceneDetail", `<div class="fs-13 t-danger">场景详情加载失败：${esc(error.message)}</div>`);
  }
}

async function _refresh(scope) {
  if (!scope) {
    _clearWorkspace();
    if (activeSubtab === "snapshots") loadSnapshots(null);
    return;
  }
  const epoch = ++refreshEpoch;
  sceneDetailEpoch++;
  selectedScope = scope;
  if (activeSubtab === "snapshots") {
    loadSnapshots(scope);
  }
  _setHtml("#narrativeStatus", '<span class="t3">正在加载功能状态…</span>');
  _setHtml("#ledgerBody", '<tr><td colspan="6" class="t3 tc">事实台账加载中…</td></tr>');
  _setHtml("#timelineList", '<div class="fs-13 t3 tc p-3">时间线加载中…</div>');
  try {
    const [status, sceneData, ledger, timeline] = await Promise.all([
      api(`/narrative/status?${_query(scope)}`),
      api(`/scene/list?${_query(scope)}`),
      api(`/ledger/list?${_query(scope, { status: "", page: ledgerPage, per_page: LEDGER_PER_PAGE })}`),
      api(`/narrative/timeline?${_query(scope)}`),
    ]);
    if (epoch !== refreshEpoch || _scopeKey(selectedScope) !== _scopeKey(scope)) return;
    _renderStatus(status || {});
    _renderScenes(sceneData || {});
    ledgerItems = Array.isArray(ledger?.items) ? ledger.items : [];
    ledgerTotal = Number(ledger?.total || 0);
    ledgerPage = Math.max(1, Number(ledger?.page || ledgerPage));
    ledgerPages = Math.max(1, Number(ledger?.total_pages ?? Math.ceil(ledgerTotal / LEDGER_PER_PAGE) ?? 1));
    _renderLedger();
    _renderTimeline(Array.isArray(timeline?.items) ? timeline.items : []);
    await _loadCurrentSceneDetail(scope, epoch);
  } catch (error) {
    if (epoch !== refreshEpoch) return;
    const message = `剧情数据加载失败：${error.message}`;
    _setHtml("#narrativeStatus", `<span class="t-danger">${esc(message)}</span>`);
    _setHtml("#sceneList", `<div class="fs-13 t-danger">${esc(message)}</div>`);
    _setHtml("#sceneDetail", '<div class="fs-13 t3">加载失败，点击“刷新”重试。</div>');
    _setHtml("#ledgerBody", `<tr><td colspan="6" class="tc t-danger">${esc(message)}</td></tr>`);
    _setHtml("#timelineList", `<div class="fs-13 t-danger">${esc(message)}</div>`);
    ledgerItems = [];
    ledgerTotal = 0;
    _setPager();
  }
}

async function loadNarrative() {
  const epoch = ++refreshEpoch;
  const select = $("#narrativeScope");
  if (select) select.innerHTML = '<option value="">会话范围加载中…</option>';
  _clearWorkspace("正在读取可用会话范围…");
  try {
    const data = await api("/narrative/scopes");
    if (epoch !== refreshEpoch) return;
    // P0-3：过滤未绑定角色卡的会话入口，避免首屏携带空 persona_id 触发 400。
    scopes = (Array.isArray(data?.items) ? data.items : []).filter(
      row => row && String(row.scope_id || "").trim() && String(row.persona_id || "").trim()
    );
    if (!scopes.length) {
      if (select) select.innerHTML = '<option value="">暂无可用会话</option>';
      _clearWorkspace("暂无可用会话。请先在目标会话绑定角色卡并使用插件，再刷新此处。");
      return;
    }
    const previous = _scopeKey(selectedScope);
    const preferred = Math.max(0, scopes.findIndex(row => _scopeKey(row) === previous));
    if (select) {
      select.innerHTML = scopes.map((row, index) => `<option value="${index}">${esc(row.label || row.session_id || row.scope_id)}</option>`).join("");
      select.value = String(preferred);
    }
    selectedScope = scopes[preferred];
    ledgerPage = 1;
    await _refresh(selectedScope);
  } catch (error) {
    if (epoch !== refreshEpoch) return;
    if (select) select.innerHTML = '<option value="">会话范围加载失败</option>';
    _clearWorkspace(`会话范围加载失败：${error.message}`);
  }
}

function onNarrativeScopeChange() {
  sceneDetailEpoch++;
  selectedScope = _scopeFromControl();
  ledgerPage = 1;
  detailEvent = null;
  return _refresh(selectedScope);
}

async function refreshNarrative(btn) {
  if (!selectedScope) return loadNarrative();
  if (btn && typeof btn === "object") return withBusy(btn, "", () => _refresh(selectedScope));
  return _refresh(selectedScope);
}

function _sceneById(id) {
  return scenes.find(scene => String(scene.scene_id) === String(id));
}

function openSceneEditor(elOrId) {
  if (!selectedScope) { showToast("请先选择会话范围", "warning"); return; }
  const id = _idOf(elOrId);
  const scene = id ? _sceneById(id) : null;
  if (id && !scene) { showToast("场景已变化，请刷新后重试", "warning"); return; }
  if (scene?.status === "completed") { showToast("已结束场景不可编辑", "warning"); return; }
  const epoch = ++modalEpoch;
  S._modalState = { type: "narrative-scene", sceneId: id, scopeKey: _scopeKey(selectedScope) };
  $("#modalTitle").textContent = scene ? "编辑场景" : "新建场景";
  const clues = Array.isArray(scene?.clues) ? scene.clues : [];
  const tplBar = scene ? "" : '<div class="form-group" id="narrativeSceneTplBar" hidden><label for="narrativeSceneTplSelect">从项目场景模板填充（可选）</label><select class="field field--wide" id="narrativeSceneTplSelect"></select></div>';
  $("#modalBody").innerHTML = `<input type="hidden" id="narrativeSceneId" value="${esc(id)}">${tplBar}
    <div class="form-group"><label for="narrativeSceneTitle">场景标题</label><input class="field field--wide" id="narrativeSceneTitle" maxlength="120" value="${esc(scene?.title || "")}" placeholder="这一段剧情发生什么？"></div>
    <div class="form-row"><div class="form-group"><label for="narrativeSceneStoryTime">故事时间</label><input class="field" id="narrativeSceneStoryTime" value="${esc(_text(scene?.story_time))}"></div><div class="form-group"><label for="narrativeSceneLocation">地点</label><input class="field" id="narrativeSceneLocation" value="${esc(_text(scene?.location))}"></div></div>
    <div class="form-group"><label for="narrativeSceneParticipants">参与者（逗号或换行分隔）</label><textarea class="field field--wide" id="narrativeSceneParticipants" rows="2">${esc(Array.isArray(scene?.participants) ? scene.participants.join("\n") : _text(scene?.participants))}</textarea></div>
    <div class="form-row"><div class="form-group"><label for="narrativeScenePov">视角</label><input class="field" id="narrativeScenePov" value="${esc(_text(scene?.pov))}"></div><div class="form-group"><label for="narrativeSceneStatus">状态</label><select class="field" id="narrativeSceneStatus"><option value="active" ${scene?.status !== "paused" ? "selected" : ""}>进行中</option><option value="paused" ${scene?.status === "paused" ? "selected" : ""}>已暂停</option></select></div></div>
    <div class="form-group"><label for="narrativeSceneGoal">场景目标</label><textarea class="field field--wide" id="narrativeSceneGoal" rows="3" placeholder="目标是剧情意图，不会作为已发生事实写入台账">${esc(_text(scene?.goal))}</textarea></div>
    <div class="form-row"><div class="form-group"><label for="narrativeSceneEntry">进入条件</label><textarea class="field" id="narrativeSceneEntry" rows="2">${esc(_text(scene?.entry_condition))}</textarea></div><div class="form-group"><label for="narrativeSceneCompletion">完成条件</label><textarea class="field" id="narrativeSceneCompletion" rows="2">${esc(_text(scene?.completion_condition))}</textarea></div></div>
    <div class="form-group"><div class="cfg-field-label">已有线索</div>${clues.length ? clues.map((clue, index) => `<div class="row-wrap mb-2" data-scene-clue data-clue-id="${esc(clue.clue_id)}" data-clue-status="${esc(clue.status || "open")}"><input class="field grow" id="narrativeSceneClue-${index}" value="${esc(clue.text || "")}" aria-label="线索 ${index + 1}"><span class="badge ${clue.status === "resolved" ? "badge--green" : "badge--yellow"}">${clue.status === "resolved" ? "已解决" : "待解决"}</span></div>`).join("") : '<div class="fs-12 t3">暂无已有线索</div>'}</div>
    <div class="form-group"><label for="narrativeSceneNewClues">新增线索（每行一条）</label><textarea class="field field--wide" id="narrativeSceneNewClues" rows="3"></textarea></div>
    <div class="form-group"><label for="narrativeSceneRefs">关联引用（逗号或换行分隔）</label><textarea class="field field--wide" id="narrativeSceneRefs" rows="2">${esc(Array.isArray(scene?.refs) ? scene.refs.join("\n") : _text(scene?.refs))}</textarea></div>`;
  $("#modalSaveBtn").hidden = false;
  $("#modalSaveBtn").textContent = scene ? "保存场景" : "创建场景";
  openModal();
  if (!scene) {
    api("/project/scene_templates").then(res => {
      if (epoch !== modalEpoch || S._modalState?.type !== "narrative-scene") return;
      const items = (res && ((res.data && res.data.items) || res.items)) || [];
      const bar = $("#narrativeSceneTplBar");
      const sel = $("#narrativeSceneTplSelect");
      if (!bar || !sel || !items.length) return;
      bar.hidden = false;
      sel.innerHTML = '<option value="">不使用模板（手动填写）</option>'
        + items.map((t, i) => `<option value="${i}">${esc(t.title || t.template_id)}</option>`).join("");
      sel.onchange = () => {
        const idx = Number(sel.value);
        const tpl = Number.isInteger(idx) ? items[idx] : null;
        if (!tpl) return;
        const setVal = (s, v) => { const el = $(s); if (el) el.value = v || ""; };
        setVal("#narrativeSceneTitle", tpl.title);
        setVal("#narrativeSceneStoryTime", tpl.story_time);
        setVal("#narrativeSceneLocation", tpl.location);
        setVal("#narrativeSceneParticipants", Array.isArray(tpl.participants) ? tpl.participants.join("\n") : "");
        setVal("#narrativeScenePov", tpl.pov);
        setVal("#narrativeSceneGoal", tpl.goal);
        setVal("#narrativeSceneEntry", tpl.entry_condition);
        setVal("#narrativeSceneCompletion", tpl.completion_condition);
        setVal("#narrativeSceneNewClues", Array.isArray(tpl.clues) ? tpl.clues.map(c => c?.text || "").filter(Boolean).join("\n") : "");
        setVal("#narrativeSceneRefs", Array.isArray(tpl.refs) ? tpl.refs.join("\n") : "");
      };
    }).catch(() => {});
  }
}

async function saveScene() {
  const state = S._modalState;
  const scope = selectedScope;
  const scopeKey = _scopeKey(scope);
  if (!scope || state?.type !== "narrative-scene" || state.scopeKey !== scopeKey) { showToast("会话范围已变化，请关闭弹窗后重试", "warning"); return false; }
  const id = $("#narrativeSceneId")?.value || "";
  const original = id ? _sceneById(id) : null;
  const title = ($("#narrativeSceneTitle")?.value || "").trim();
  if (!title) { showToast("请填写场景标题", "warning"); return false; }
  const clues = $$("[data-scene-clue]", $("#modalBody")).map(row => ({
    clue_id: row.dataset.clueId,
    text: $("input", row)?.value.trim() || "",
    status: row.dataset.clueStatus || "open",
  })).filter(clue => clue.text);
  clues.push(..._list($("#narrativeSceneNewClues")?.value).map(text => ({ text, status: "open" })));
  const scene = {
    ...(id ? { scene_id: id } : {}),
    scope_id: scope.scope_id,
    persona_id: scope.persona_id,
    title,
    story_time: $("#narrativeSceneStoryTime")?.value.trim() || "",
    location: $("#narrativeSceneLocation")?.value.trim() || "",
    participants: _list($("#narrativeSceneParticipants")?.value),
    pov: $("#narrativeScenePov")?.value.trim() || "",
    goal: $("#narrativeSceneGoal")?.value.trim() || "",
    clues,
    entry_condition: $("#narrativeSceneEntry")?.value.trim() || "",
    completion_condition: $("#narrativeSceneCompletion")?.value.trim() || "",
    refs: _list($("#narrativeSceneRefs")?.value),
    status: $("#narrativeSceneStatus")?.value || "active",
    ...(id ? { revision: Number(original?.revision || 1) } : {}),
  };
  const save = $("#modalSaveBtn");
  try {
    if (save) save.disabled = true;
    const result = await apiPost("/scene/save", { scene });
    if (S._modalState === state) closeModal();
    showToast(id ? "场景已保存" : "场景已创建", "success");
    // P1-11：写操作返回后仅在仍停留同一会话范围时刷新与展开详情，防止切会话串页。
    if (_scopeKey(selectedScope) === scopeKey) {
      await _refresh(scope);
      const savedId = id || result?.scene?.scene_id || result?.scene_id;
      if (savedId && _scopeKey(selectedScope) === scopeKey) await showSceneDetail(savedId);
    }
    return true;
  } catch (error) {
    await _writeError("保存场景", error, scopeKey);
    return false;
  } finally {
    if (save) save.disabled = false;
  }
}

function openFactEditor() {
  if (!selectedScope) { showToast("请先选择会话范围", "warning"); return; }
  S._modalState = { type: "narrative-fact", scopeKey: _scopeKey(selectedScope) };
  $("#modalTitle").textContent = "新建事实或目标";
  $("#modalBody").innerHTML = `<div class="note mb-3"><span>管理员手动创建的条目会直接标记为“已确认”。“目标”表示剧情意图，与客观事实分开展示。</span></div>
    <div class="form-group"><label for="narrativeFactKind">条目类型</label><select class="field field--wide" id="narrativeFactKind"><option value="fact">事实：已经发生或成立</option><option value="goal">目标：角色或剧情意图</option></select></div>
    <div class="form-row"><div class="form-group"><label for="narrativeFactSubject">主体</label><input class="field" id="narrativeFactSubject" placeholder="谁 / 什么"></div><div class="form-group"><label for="narrativeFactPredicate">关系 / 行为</label><input class="field" id="narrativeFactPredicate" placeholder="例如：持有、前往、想要"></div></div>
    <div class="form-group"><label for="narrativeFactObject">客体 / 内容</label><textarea class="field field--wide" id="narrativeFactObject" rows="3"></textarea></div>
    <div class="form-group"><label for="narrativeFactKnownBy">知悉者（逗号或换行分隔）</label><input class="field field--wide" id="narrativeFactKnownBy" placeholder="留空表示本空间公开；填写后仅列出的角色知悉"></div>
    <div class="form-row"><div class="form-group"><label for="narrativeFactEventTime">现实 / 事件时间</label><input class="field" id="narrativeFactEventTime"></div><div class="form-group"><label for="narrativeFactStoryTime">故事时间</label><input class="field" id="narrativeFactStoryTime"></div></div>`;
  $("#modalSaveBtn").hidden = false;
  $("#modalSaveBtn").textContent = "创建并确认";
  openModal();
}

async function saveFact() {
  const state = S._modalState;
  const scope = selectedScope;
  const scopeKey = _scopeKey(scope);
  if (!scope || state?.type !== "narrative-fact" || state.scopeKey !== scopeKey) { showToast("会话范围已变化，请关闭弹窗后重试", "warning"); return false; }
  const subject = $("#narrativeFactSubject")?.value.trim() || "";
  const predicate = $("#narrativeFactPredicate")?.value.trim() || "";
  const object = $("#narrativeFactObject")?.value.trim() || "";
  if (!subject || !predicate || !object) { showToast("主体、关系和客体 / 内容均需填写", "warning"); return false; }
  const save = $("#modalSaveBtn");
  try {
    if (save) save.disabled = true;
    const result = await apiPost("/ledger/create", {
      scope_id: scope.scope_id,
      persona_id: scope.persona_id,
      kind: $("#narrativeFactKind")?.value || "fact",
      subject, predicate, object,
      known_by: _list($("#narrativeFactKnownBy")?.value),
      event_time: $("#narrativeFactEventTime")?.value.trim() || "",
      story_time: $("#narrativeFactStoryTime")?.value.trim() || "",
    });
    if (S._modalState === state) closeModal();
    const created = result?.event || {};
    showToast(created.status === "conflict" ? "已加入冲突队列，请在详情中选择要替代的旧事实" : "已创建并确认台账条目", created.status === "conflict" ? "warning" : "success");
    if (_scopeKey(selectedScope) === scopeKey) await _refresh(scope);
    return true;
  } catch (error) {
    await _writeError("创建事实", error, scopeKey);
    return false;
  } finally {
    if (save) save.disabled = false;
  }
}

async function saveNarrativeModal() {
  const type = S._modalState?.type;
  if (type === "narrative-scene") return saveScene();
  if (type === "narrative-fact") return saveFact();
  return false;
}

function _isRevisionConflict(error) {
  return /revision|修订|版本冲突|并发|已被更新|已变更|stale/i.test(String(error?.message || error));
}

async function _writeError(action, error, scopeKey = "") {
  showToast(`${action}失败：${error.message}`, "error");
  if (_isRevisionConflict(error) && selectedScope && (!scopeKey || _scopeKey(selectedScope) === scopeKey)) {
    await _refresh(selectedScope);
  }
}

async function switchScene(elOrId) {
  const scope = selectedScope;
  if (!scope) return;
  const scopeKey = _scopeKey(scope);
  const id = _idOf(elOrId);
  const scene = _sceneById(id);
  if (!scene) { showToast("场景已变化，请刷新后重试", "warning"); return; }
  if (scene.status === "completed") { showToast("已结束场景不可切换", "warning"); return; }
  try {
    await apiPost("/scene/switch", { scope_id: scope.scope_id, persona_id: scope.persona_id, scene_id: id, expected_revision: Number(scene.revision || 1) });
    showToast(`已切换至「${scene.title || "未命名场景"}」`, "success");
    if (_scopeKey(selectedScope) === scopeKey) await _refresh(scope);
  } catch (error) { await _writeError("切换场景", error, scopeKey); }
}

async function endScene(elOrId) {
  const scope = selectedScope;
  if (!scope) return;
  const scopeKey = _scopeKey(scope);
  const id = _idOf(elOrId);
  const scene = _sceneById(id);
  if (!scene) { showToast("场景已变化，请刷新后重试", "warning"); return; }
  if (scene.status === "completed") { showToast("场景已经结束", "warning"); return; }
  // P2-7：结束场景不可逆，设为危险确认以默认聚焦「取消」。
  sandboxConfirm(`结束场景「${scene.title || "未命名场景"}」？结束后不可重新激活，历史事实和回顾会保留。`, async () => {
    try {
      await apiPost("/scene/end", { scope_id: scope.scope_id, persona_id: scope.persona_id, scene_id: id, expected_revision: Number(scene.revision || 1) });
      showToast("场景已结束", "success");
      if (_scopeKey(selectedScope) === scopeKey) await _refresh(scope);
    } catch (error) { await _writeError("结束场景", error, scopeKey); }
  }, true, "", { title: "结束场景", okText: "结束场景" });
}

async function setClueStatus(elOrSceneId, clueId, status) {
  const scope = selectedScope;
  if (!scope) return;
  const scopeKey = _scopeKey(scope);
  const el = elOrSceneId && typeof elOrSceneId === "object" ? elOrSceneId : null;
  const sceneId = el ? el.dataset.sceneId : String(elOrSceneId || "");
  const clue = el ? el.dataset.clueId : clueId;
  const next = el ? el.dataset.status : status;
  const scene = _sceneById(sceneId);
  if (!scene || !clue || !["open", "resolved"].includes(next)) { showToast("线索状态参数无效，请刷新后重试", "warning"); return; }
  try {
    await apiPost("/scene/clue", { scope_id: scope.scope_id, persona_id: scope.persona_id, scene_id: sceneId, clue_id: clue, status: next, expected_revision: Number(scene.revision || 1) });
    showToast(next === "resolved" ? "线索已解决" : "线索已重开", "success");
    if (_scopeKey(selectedScope) === scopeKey) {
      await _refresh(scope);
      if (_scopeKey(selectedScope) === scopeKey) await showSceneDetail(sceneId);
    }
  } catch (error) { await _writeError("更新线索", error, scopeKey); }
}

async function reviewFact(elOrId, action) {
  const scope = selectedScope;
  if (!scope) return;
  const scopeKey = _scopeKey(scope);
  const el = elOrId && typeof elOrId === "object" ? elOrId : null;
  const id = el ? _idOf(el) : String(elOrId || "");
  const reviewAction = el ? (el.dataset.review || el.dataset.value) : action;
  if (!["confirm", "reject"].includes(reviewAction)) { showToast("未知的审查动作", "warning"); return; }
  const event = ledgerItems.find(item => String(item.event_id) === id) || (String(detailEvent?.event_id) === id ? detailEvent : null);
  if (!event) { showToast("事实已变化，请刷新后重试", "warning"); return; }
  if (event.status === "conflict" && reviewAction === "confirm" && !el?.closest("#modalBody")) {
    await showFactDetail(id);
    showToast("请核对冲突事实；存在同类型、同主体和同关系的已确认事实，请先选择要替代的旧事实。", "info");
    return;
  }
  const modalState = S._modalState;
  const inMatchingDetail = $("#modalBody") && modalState?.type === "narrative-fact-detail" && modalState.id === id;
  const replace = inMatchingDetail ? $("#narrativeReplaceEvent")?.value.trim() || "" : "";
  if (event.status === "conflict" && reviewAction === "confirm" && inMatchingDetail) {
    const candidateIds = modalState.candidateIds || [];
    if (candidateIds.length && !replace) {
      showToast("存在冲突的已确认事实，请先选择要替代的旧事实后再确认", "warning");
      $("#narrativeReplaceEvent")?.focus();
      return;
    }
    if (replace && !candidateIds.includes(replace)) {
      showToast("所选替代项不属于当前冲突的有效已确认事实，请重新选择", "warning");
      return;
    }
  }
  try {
    await apiPost("/ledger/review", {
      scope_id: scope.scope_id,
      persona_id: scope.persona_id,
      event_id: id,
      action: reviewAction,
      expected_revision: Number(event.revision || 1),
      ...(reviewAction === "confirm" && replace ? { replace_event_id: replace } : {}),
    });
    if (inMatchingDetail && S._modalState === modalState) closeModal();
    showToast(reviewAction === "confirm" ? (replace ? `已确认，并替代 #${replace}` : "事实已确认") : "条目已拒绝", "success");
    if (_scopeKey(selectedScope) === scopeKey) await _refresh(scope);
  } catch (error) { await _writeError("审查事实", error, scopeKey); }
}

async function showFactDetail(elOrId) {
  if (!selectedScope) { showToast("请先选择会话范围", "warning"); return; }
  const id = _idOf(elOrId);
  if (!id) return;
  const scope = selectedScope;
  const modalState = { type: "narrative-fact-detail", id, scopeKey: _scopeKey(scope) };
  S._modalState = modalState;
  const epoch = ++modalEpoch;
  $("#modalTitle").textContent = `事实详情 #${id}`;
  $("#modalBody").innerHTML = '<div class="fs-13 t3">正在读取事实、冲突候选与来源日志…</div>';
  $("#modalSaveBtn").hidden = true;
  openModal();
  try {
    const data = await api(`/ledger/detail?${_query(scope, { event_id: id })}`);
    if (epoch !== modalEpoch || S._modalState !== modalState) return;
    const event = data?.event || {};
    detailEvent = event;
    // P1-9：直接消费服务端按同主谓与可见性返回的全部 conflict_candidates，避免超过 50 条后冲突 UI 死锁。
    const candidates = (event.status === "conflict" && Array.isArray(data?.conflict_candidates))
      ? data.conflict_candidates.filter(item => String(item?.event_id || "") !== id
          && item.status === "confirmed" && !item.superseded_by)
      : [];
    modalState.candidateIds = candidates.map(item => String(item.event_id));
    const logs = Array.isArray(data?.logs) ? data.logs : [];
    const reviewable = ["pending", "conflict"].includes(event.status);
    $("#modalBody").innerHTML = `<div class="row-wrap mb-3">${_kindBadge(event.kind)}${_statusBadge(event.status)}<span class="badge badge--off">修订 v${Number(event.revision || 1)}</span></div>
      ${event.kind === "goal" ? '<div class="note mb-3"><span>这是剧情目标，不代表目标已经实现。</span></div>' : ""}
      <div class="form-group"><div class="cfg-field-label">事实内容</div><pre class="cell-pre pre-wrap">${esc(`${_text(event.subject, "—")} ${_text(event.predicate)} ${_text(event.object)}`)}</pre></div>
      <div class="stat-grid mb-3"><div class="stat-cell"><div class="fs-13">${esc(_knownBy(event.known_by, "—"))}</div><div class="stat-cell-label">知悉者</div></div><div class="stat-cell"><div class="fs-13">${esc(event.confidence == null ? "—" : Number(event.confidence).toFixed(2))}</div><div class="stat-cell-label">置信度</div></div><div class="stat-cell"><div class="fs-13">${esc(_text(event.extractor_version, "—"))}</div><div class="stat-cell-label">提取器版本</div></div></div>
      <div class="row-desc">事件时间：${esc(_text(event.event_time, "—"))}　故事时间：${esc(_text(event.story_time, "—"))}</div>
      <div class="row-desc">来源轮次：${esc(_text(event.source_turn_id, "无"))}　记录时间：${esc(fmtTime(event.recorded_at))}</div>
      ${event.superseded_by ? `<div class="row-desc">替代条目：#${esc(event.superseded_by)}</div>` : ""}
      ${event.status === "conflict" ? (candidates.length ? `<div class="note note--warn mt-3"><span>存在同类型、同主体和同关系的已确认事实。请先选择一条要替代的旧事实，再确认当前条目。</span></div><div class="form-group mt-2"><label for="narrativeReplaceEvent">要替代的旧事实</label><select class="field field--wide" id="narrativeReplaceEvent" required><option value="">请选择要替代的旧事实</option>${candidates.map(item => `<option value="${esc(item.event_id)}">#${esc(item.event_id)} · ${esc(`${_text(item.subject)} ${_text(item.predicate)} ${_text(item.object)}`)}</option>`).join("")}</select></div>` : '<div class="note note--warn mt-3"><span>未找到同类型、同主体和同关系且未被替代的已确认旧事实，可直接确认或拒绝当前条目。</span></div>') : ""}
      <div class="form-group mt-3"><div class="cfg-field-label">来源日志</div>${logs.length ? logs.map((log, index) => `<div class="result-card mb-2"><div class="fs-12 t3 mb-1">来源 ${index + 1} · ${esc(_text(log.role || log.sender_name || log.speaker, "原始日志"))} · ${esc(fmtTime(log.timestamp || log.created_at))}</div><pre class="cell-pre pre-wrap">${esc(_text(log.content ?? log.text ?? log.message, "（空日志）"))}</pre></div>`).join("") : '<div class="fs-13 t3">没有可追溯的来源日志。</div>'}</div>
      ${reviewable ? `<div class="row-wrap mt-3"><button type="button" class="btn btn--filled" data-action="narrative-fact-review" data-id="${esc(id)}" data-review="confirm">确认事实</button><button type="button" class="btn btn--gray" data-action="narrative-fact-review" data-id="${esc(id)}" data-review="reject">拒绝条目</button></div>` : ""}`;
  } catch (error) {
    if (epoch !== modalEpoch || S._modalState !== modalState) return;
    $("#modalBody").innerHTML = `<div class="fs-13 t-danger">事实详情加载失败：${esc(error.message)}</div>`;
    showToast(`读取事实详情失败：${error.message}`, "error");
  }
}

async function showSceneDetail(elOrId) {
  if (!selectedScope) { showToast("请先选择会话范围", "warning"); return; }
  const id = _idOf(elOrId);
  if (!id) return;
  const scope = selectedScope;
  const scopeKey = _scopeKey(scope);
  const rEpoch = refreshEpoch;
  // P1-11：独立 sceneDetailEpoch 防止快速切换场景详情时旧响应覆盖新详情。
  const detailEpoch = ++sceneDetailEpoch;
  _setHtml("#sceneDetail", '<div class="fs-13 t3">场景详情加载中…</div>');
  try {
    const data = await api(`/scene/get?${_query(scope, { scene_id: id })}`);
    if (detailEpoch !== sceneDetailEpoch || rEpoch !== refreshEpoch || _scopeKey(selectedScope) !== scopeKey) return;
    _renderSceneDetail(data?.scene, data?.recap);
    $("#sceneDetail")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (error) {
    if (detailEpoch !== sceneDetailEpoch || rEpoch !== refreshEpoch || _scopeKey(selectedScope) !== scopeKey) return;
    _setHtml("#sceneDetail", `<div class="fs-13 t-danger">场景详情加载失败：${esc(error.message)}</div>`);
  }
}

function changeLedgerPage(delta) {
  const value = delta && typeof delta === "object" ? delta.dataset.value : delta;
  const target = Math.max(1, Math.min(ledgerPages, ledgerPage + Number(value || 0)));
  if (!selectedScope || target === ledgerPage) return;
  ledgerPage = target;
  return _refresh(selectedScope);
}
