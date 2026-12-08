/* pages/worldbook.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { closeAlert, sandboxConfirm, sandboxPrompt, showErrorDetail, showToast } from "../components/feedback.js";
import { autoSizeModalTextareas, closeModal, openModal, openScrim, renderEmptyState } from "../components/modal.js";
import { createTagInput } from "../components/taginput.js";
import { updateBadge } from "../pages/config.js";
import { reapplyWBEntryFilter, wbEntryHit } from "../pages/persona.js";
import { $, $$, downloadJSON, esc, withBusy } from "../utils.js";
import { MESSAGE_ROLE_LABELS } from "../labels.js";

export { _wbFilterQuery, deleteWB, deleteWBEntry, exportWBSt, importWBSt, loadWB, onWBSearchInput, openWBCreateModal, openWBEntryModal, reloadSingleWB, reloadWB, renderWBEntry, renderWBInner, renderWBList, saveWBCreate, saveWBEntry, setWBOnlyConst, toggleWB, toggleWBEntry, updateWBStats };






/* 每本世界书内联搜索框当前的关键词（按世界书名索引）。
   条目列表会被整体重建，DOM 里的 <input> 也跟着换新，词若只存在节点上就会
   随重建一起消失；放在这里渲染期可直接取用。 */
const _wbFilterQuery = Object.create(null);

async function loadWB(forceOpenName) {
  const el = $("#wbList");
  let openName = forceOpenName || null;
  if (!openName && S._wbOpenItem) {
    const h = S._wbOpenItem.querySelector(".wb-head");
    if (h) openName = h.dataset.wbName;
  }
  try {
    const data = await api("/wb/list");
    const list = data.worldbooks || [];
    S.wbCache = {};
    S.wbAll = list;
    updateWBStats(list);
    renderWBList(list, openName);
  } catch (e) {
    el.innerHTML = renderEmptyState("worldbook", "加载失败", e.message);
  }
}

function updateWBStats(list) {
  const total = list.length;
  const entries = list.reduce((s, w) => s + ((w.entries && w.entries.length) || 0), 0);
  const constant = list.reduce((s, w) => s + ((w.entries || []).filter(e => e.is_constant).length), 0);
  const bar = $("#wbStats");
  if (bar) {
    bar.innerHTML =
      `<span>共 <span class="num">${total}</span> 本</span><span class="sep"></span>` +
      `<span>条目 <span class="num">${entries}</span></span><span class="sep"></span>` +
      `<span>常驻 <span class="num">${constant}</span></span>`;
  }
  const sub = $("#wbSub");
  if (sub) sub.textContent = total ? `· ${total} 本 · ${entries} 条` : "";
  updateBadge("badge-wb", total);
}

function renderWBList(list, openName) {
  const el = $("#wbList");
  if (!list.length) {
    el.innerHTML = renderEmptyState("worldbook", "还没有世界书", "先创建一本世界书，再加入角色、地点与规则设定。",
      '<button type="button" class="btn btn--filled" data-action="wb-new"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-plus"/></svg>新建世界书</button>');
    S._wbOpenItem = null;
    return;
  }
  el.innerHTML = list.map(wb => {
    S.wbCache[wb.name] = wb;
    const n = (wb.entries && wb.entries.length) || 0;
    return `<section class="wb-item" data-wb="${esc(wb.name)}">
      <div class="wb-head" data-wb-name="${esc(wb.name)}" data-action="wb-toggle" role="button" tabindex="0">
        <svg class="icon chev" aria-hidden="true"><use href="#i-chevron-right"/></svg>
        <div class="grow">
          <div class="wb-name">${esc(wb.name)}</div>
          ${wb.description ? `<div class="wb-desc">${esc(wb.description)}</div>` : ""}
        </div>
        <span class="badge" data-wb-count>${n} 条</span>
        <button type="button" class="icon-btn" data-action="wb-export-one" title="导出此世界书（JSON）" aria-label="导出世界书">
          <svg class="icon icon--sm" aria-hidden="true"><use href="#i-download"/></svg>
        </button>
        <button type="button" class="icon-btn icon-btn--danger" data-action="wb-delete" title="删除世界书" aria-label="删除世界书">
          <svg class="icon icon--sm" aria-hidden="true"><use href="#i-trash"/></svg>
        </button>
      </div>
      <div class="wb-body"><div class="wb-body-inner" data-wb-inner></div></div>
    </section>`;
  }).join("");
  S._wbOpenItem = null;
  if (openName && list.some(w => w.name === openName)) toggleWB(openName);
}

function onWBSearchInput() {
  const q = ($("#wbSearch")?.value || "").trim().toLowerCase();
  if (!q) { renderWBList(S.wbAll, null); return; }
  renderWBList(S.wbAll.filter(wb =>
    (wb.name || "").toLowerCase().includes(q) || (wb.description || "").toLowerCase().includes(q)
  ), null);
}

async function reloadWB(btn) {
  await withBusy(btn, "", async () => {
    try {
      await api("/wb/reload", { method: "POST" });
      await loadWB();
      showToast("世界书已重新加载", "success");
    } catch (e) { showToast(e.message); }
  });
}

function setWBOnlyConst(on) {
  S._wbOnlyConst = !!on;
  if (S._wbOpenItem) {
    const h = S._wbOpenItem.querySelector(".wb-head");
    if (h) reloadSingleWB(h.dataset.wbName);
  }
  $$("[data-wb-inner]").forEach(inner => {
    if (!S._wbOpenItem || inner.closest(".wb-item") !== S._wbOpenItem) delete inner.dataset.loaded;
  });
}

/** 局部刷新单本世界书的条目列表，保留展开状态与滚动位置。 */
async function reloadSingleWB(name) {
  try {
    const wb = await apiPost("/wb/get", { name });
    if (!wb) return;
    S.wbCache[name] = wb;
    const head = document.querySelector(`.wb-head[data-wb-name="${CSS.escape(name)}"]`) ||
                 document.querySelector(`.wb-item[data-wb="${CSS.escape(name)}"] .wb-head`);
    const item = head && head.closest(".wb-item");
    if (!item) return;
    const inner = item.querySelector("[data-wb-inner]");
    const count = head.querySelector("[data-wb-count]");
    const entries = wb.entries || [];
    const shown = S._wbOnlyConst ? entries.filter(e => e.is_constant) : entries;
    if (count) count.textContent = S._wbOnlyConst ? `显示 ${shown.length} 条常驻` : `${entries.length} 条`;
    if (inner) {
      inner.innerHTML = renderWBInner(name, entries, shown);
      inner.dataset.loaded = "1";
      reapplyWBEntryFilter(name);
    }
  } catch (e) { showToast("刷新失败：" + e.message); }
}

function renderWBInner(name, entries, shown) {
  const n = esc(name);
  // 关键词存在模块级 map 里，而不是只活在 <input> 上：条目列表会被整体
  // 重渲染（切换「仅常驻」、增删条目后重建），重建时输入框是新节点、value
  // 为空，之前靠 reapplyWBEntryFilter 读 input.value 恢复会直接提前返回，
  // 表现成「一重渲染筛选就丢」。渲染时直接从 map 取词并把命中标记一起
  // 写进 HTML，重建后既不丢词也不闪一下全量。
  const q = (_wbFilterQuery[name] || "").toLowerCase().trim();
  const vis = q ? shown.filter(e => wbEntryHit(e, q)) : shown;
  const inner = vis.length
    ? vis.map(e => renderWBEntry(name, e)).join("")
    : renderEmptyState("book", "没有条目", "点击上方「新建条目」添加第一条设定");
  // 提示只在「本来有条目、但零命中」时出现；一册本就空着时由上面的空状态
  // 独占说明，两条提示叠着出现会互相打架。
  const tip = q && shown.length && !vis.length
    ? `<div class="wb-filter-empty">没有匹配「<b>${esc(_wbFilterQuery[name])}</b>」的条目</div>`
    : "";
  return `<div class="wb-toolbar">
      <button type="button" class="btn btn--sm btn--filled" data-action="wb-entry-new">
        <svg class="icon icon--sm" aria-hidden="true"><use href="#i-plus"/></svg>新建条目
      </button>
      <label class="search grow">
        <svg class="icon" aria-hidden="true"><use href="#i-search"/></svg>
        <input type="search" data-wb-filter placeholder="搜索本世界书的设定…" aria-label="搜索本世界书条目" value="${esc(_wbFilterQuery[name] || "")}">
        <button type="button" class="search-clear" data-action="clear-search" data-scope="wb-filter" aria-label="清除搜索">
          <svg class="icon" aria-hidden="true"><use href="#i-x"/></svg>
        </button>
      </label>
      <span class="fs-12 t3 nowrap">${S._wbOnlyConst ? `显示 ${shown.length} 条常驻 / ` : ""}共 ${entries.length} 条</span>
    </div>
    ${inner}${tip}`;
}

/* P2-10：null / 空串不能折算成 0；优先级、组权重、深度等非零默认值
   必须按缺省处理，同时保留用户显式填写的 0。 */
function _wbNum(value, fallback = null, min = 0) {
  if (value === null || value === undefined || (typeof value === "string" && !value.trim())) return fallback;
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(min, n) : fallback;
}

function renderWBEntry(wbName, e) {
  const keys = e.keys || [];
  const enabled = e.enabled !== false;
  const ruleBadges = [];
  const addRule = (text, tip) => ruleBadges.push(`<span class="badge badge--rule" title="${esc(tip || text)}">${esc(text)}</span>`);
  if (e.group) addRule("组 " + e.group + (Number(e.group_max) > 1 ? "/" + e.group_max : ""), "同互斥组共享本轮名额");
  const prio = _wbNum(e.priority) ?? _wbNum(e.order);
  if (prio !== null && prio !== 100) addRule("优先级 " + prio, "数值越大越优先（默认 100）");
  const sticky = Number(e.sticky ?? e.sticky_rounds);
  if (sticky > 0) addRule("粘性 " + sticky + " 轮", `命中后继续保留 ${sticky} 轮`);
  const cooldown = Number(e.cooldown ?? e.cooldown_rounds);
  if (cooldown > 0) addRule("冷却 " + cooldown + " 轮", `退场后暂停 ${cooldown} 轮`);
  const delay = Number(e.delay ?? e.delay_rounds);
  if (delay > 0) addRule("延迟 " + delay + " 轮", `前 ${delay} 轮不触发`);
  if (e.exclude_recursion) addRule("不被连锁触发", "其他条目正文不会递归激活本条");
  if (e.prevent_recursion) addRule("不连锁触发他人", "本条正文不会递归激活其他条目");
  else if (e.recursive) addRule("允许连锁触发", "本条正文可继续触发其他条目");
  if (e.use_regex) addRule("正则", "关键词按正则表达式匹配");
  if (Number(e.inject_position) === 3) {
    addRule("深度 " + _wbNum(e.depth, 4), "按倒数消息深度插入历史");
  }
  return `<article class="wb-entry${enabled ? "" : " is-disabled"}" data-wb="${esc(wbName)}" data-eid="${esc(e.id || "")}">
    <div class="wb-entry-head">
      <div class="grow">
        <div class="wb-entry-title" title="ID：${esc(e.id || "")}">${esc(e.title || e.id || "(无标题)")}</div>
      </div>
      <div class="wb-entry-aside">
        ${e.is_constant ? '<span class="badge badge--const">常驻</span>' : ""}
        ${enabled ? "" : '<span class="badge badge--off">已停用</span>'}
        <label class="switch switch--sm" title="${enabled ? "点击停用" : "点击启用"}">
          <input type="checkbox" data-wb-entry-toggle ${enabled ? "checked" : ""} aria-label="启用 ${esc(e.title || e.id || "条目")}">
          <span class="switch-track"></span>
        </label>
        <div class="wb-entry-actions">
          <button type="button" class="icon-btn" data-action="wb-entry-edit" title="编辑条目" aria-label="编辑条目">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-pencil"/></svg>
          </button>
          <button type="button" class="icon-btn icon-btn--danger" data-action="wb-entry-delete" title="删除条目" aria-label="删除条目">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-trash"/></svg>
          </button>
        </div>
      </div>
    </div>
    ${keys.length ? `<div class="wb-entry-keys">${keys.map(k => `<span class="tag">${esc(k)}</span>`).join("")}</div>` : ""}
    ${ruleBadges.length ? `<div class="wb-entry-rules">${ruleBadges.join("")}</div>` : ""}
    ${e.content ? `<div class="wb-entry-content">${esc(String(e.content).slice(0, 240))}${String(e.content).length > 240 ? "…" : ""}</div>` : ""}
  </article>`;
}

async function toggleWBEntry(wbName, entryId, enabled, cbEl) {
  const wb = S.wbCache[wbName];
  const entry = wb && (wb.entries || []).find(e => e.id === entryId);
  if (!entry) return;
  if (cbEl) cbEl.disabled = true;
  try {
    await apiPost("/wb/entry/update", { name: wbName, entry_id: entryId, entry: { ...entry, enabled } });
    await reloadSingleWB(wbName);
  } catch (e) {
    showToast(e.message);
    if (cbEl) cbEl.checked = !enabled;
  } finally { if (cbEl) cbEl.disabled = false; }
}

function toggleWB(name) {
  const item = document.querySelector(`.wb-item[data-wb="${CSS.escape(name)}"]`);
  if (!item) return;
  if (S._wbOpenItem && S._wbOpenItem !== item) S._wbOpenItem.classList.remove("is-open");
  const isOpen = item.classList.contains("is-open");
  if (isOpen) { item.classList.remove("is-open"); S._wbOpenItem = null; return; }
  item.classList.add("is-open");
  S._wbOpenItem = item;
  const wb = S.wbCache[name];
  const inner = item.querySelector("[data-wb-inner]");
  if (wb && inner && !inner.dataset.loaded) {
    const entries = wb.entries || [];
    const shown = S._wbOnlyConst ? entries.filter(e => e.is_constant) : entries;
    inner.innerHTML = renderWBInner(name, entries, shown);
    inner.dataset.loaded = "1";
    reapplyWBEntryFilter(name);
  }
}

function deleteWB(name, btn) {
  sandboxConfirm(`删除世界书「${name}」后，所有绑定它的角色卡将自动解绑。`, async () => {
    await withBusy(btn, "", async () => {
      try {
        await apiPost("/wb/delete", { name });
        showToast("已删除世界书", "success");
        await loadWB();
      } catch (e) { showToast(e.message); }
    });
  }, true, name, { title: "删除世界书", okText: "删除世界书" });
}

function importWBSt(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  const defaultName = file.name.replace(/\.json$/i, "");
  sandboxPrompt("为导入的世界书命名", defaultName, async (name) => {
    if (!name) { input.value = ""; return; }
    const btn = input.closest(".file-btn");
    await withBusy(btn, "导入中…", async () => {
      try {
        // 读为文本走 JSON 传输，绕开沙箱对 FormData 的限制
        const text = await file.text();
        await apiPost("/wb/import_json", { name, data: text });
        showToast("导入成功", "success");
        await loadWB(name);
      } catch (e) { showErrorDetail("导入失败", e.message); }
      finally { input.value = ""; }
    });
  });
}

async function exportWBSt(directName) {
  const run = async (name) => {
    if (!name) return;
    try {
      const data = await api("/wb/export_st?name=" + encodeURIComponent(name));
      downloadJSON(data, `${name}_worldbook.json`);
      showToast(`已导出「${name}」`, "success");
    } catch (e) { showToast("导出失败：" + e.message); }
  };
  if (directName) return run(directName);
  const list = S.wbAll || [];
  if (!list.length) { showToast("当前没有可导出的世界书", "warning"); return; }
  if (list.length === 1) return run(list[0].name);
  const openName = S._wbOpenItem?.dataset.wb || list[0].name;
  const scrim = $("#alertScrim");
  $("#alertTitle").textContent = "导出世界书";
  $("#alertMsg").textContent = "选择要导出为通用 JSON（兼容 SillyTavern）的世界书：";
  $("#alertBody").innerHTML = `<select class="field field--wide" id="wbExportPick">${list.map(w => `<option value="${esc(w.name)}" ${w.name === openName ? "selected" : ""}>${esc(w.name)}（${(w.entries||[]).length} 条）</option>`).join("")}</select>`;
  const okBtn = $("#alertOk");
  $("#alertCancel").hidden = false;
  okBtn.disabled = false;
  okBtn.className = "btn btn--filled";
  okBtn.textContent = "导出";
  okBtn.onclick = () => {
    const picked = $("#wbExportPick")?.value || "";
    closeAlert();
    run(picked);
  };
  openScrim(scrim);
}

function deleteWBEntry(wbName, entryId, btn) {
  sandboxConfirm("确定删除该条设定？", async () => {
    await withBusy(btn, "", async () => {
      try {
        await apiPost("/wb/entry/delete", { name: wbName, entry_id: entryId });
        showToast("已删除", "success");
        await reloadSingleWB(wbName);
      } catch (e) { showToast(e.message); }
    });
  }, true);
}

function openWBCreateModal() {
  S._modalState = { type: "wb-create" };
  $("#modalTitle").textContent = "新建世界书";
  $("#modalBody").innerHTML = `
    <div class="form-group">
      <label for="wbNewName">名称</label>
      <input class="field field--wide" type="text" id="wbNewName" placeholder="如：现代校园、星际联邦">
    </div>
    <div class="form-group">
      <label for="wbNewDesc">描述（可选）</label>
      <input class="field field--wide" type="text" id="wbNewDesc" placeholder="一句话说明这本世界书的用途">
    </div>`;
  openModal();
}

function openWBEntryModal(wbName, entryId) {
  const wb = S.wbCache[wbName];
  if (!wb) return;
  const entry = entryId ? (wb.entries || []).find(e => e.id === entryId) : null;
  const isNew = !entry;
  S._modalState = { type: "wb-entry", mode: isNew ? "create" : "edit", wbName };
  // M5.1：读取时同时兼容规范字段（sticky/cooldown/...）与 v5.3.5 过渡字段
  // （sticky_rounds/...），存量世界书无需迁移即可编辑。
  const e = entry || {};
  const legacyLogic = { primary_and_secondary: "AND_ANY", primary_or_secondary: "AND_ANY", all: "AND_ALL", secondary_only: "AND_ANY" };
  const r = {
    sticky: Number(e.sticky ?? e.sticky_rounds) || 0,
    cooldown: Number(e.cooldown ?? e.cooldown_rounds) || 0,
    delay: Number(e.delay ?? e.delay_rounds) || 0,
    group: e.group || "",
    groupMax: Number(e.group_max) > 0 ? Number(e.group_max) : 1,
    groupWeight: _wbNum(e.group_weight, 100),
    priority: _wbNum(e.priority) ?? _wbNum(e.order) ?? 100,
    scanDepth: _wbNum(e.scan_depth, 0),
    excludeRecursion: !!e.exclude_recursion,
    preventRecursion: e.prevent_recursion !== undefined ? !!e.prevent_recursion : (e.recursive === false),
    useRegex: !!e.use_regex,
    injectPosition: [1, 2, 3].includes(Number(e.inject_position)) ? Number(e.inject_position) : 2,
    depth: _wbNum(e.depth, 4),
    role: ["system", "user", "assistant"].includes(e.role) ? e.role : "system",
    selectiveLogic: e.selective_logic || legacyLogic[e.key_mode] || "AND_ANY",
    secondary: e.secondary_keys || e.keys_secondary || [],
  };
  $("#modalTitle").textContent = `${isNew ? "新建" : "编辑"}条目 · ${wbName}`;
  $("#modalBody").innerHTML = `
    <div class="form-group">
      <label for="weTitle">标题</label>
      <input class="field field--wide" type="text" id="weTitle" value="${esc(entry?.title || "")}" placeholder="如：王城酒馆">
    </div>
    <div class="row-wrap mb-3">
      <label class="check"><input type="checkbox" id="weConst" ${entry?.is_constant ? "checked" : ""}><span>常驻（每轮自动带入）</span></label>
      <label class="check"><input type="checkbox" id="weEnabled" ${(entry ? entry.enabled : true) !== false ? "checked" : ""}><span>启用</span></label>
    </div>
    <div class="form-group">
      <div class="cfg-field-label">触发关键词（主）</div>
      <div id="weTagHost"></div>
    </div>
    <div class="form-group">
      <div class="cfg-field-label">次关键词（可选，用于组合条件）</div>
      <div id="weSecondTagHost"></div>
    </div>
    <div class="form-group" id="weKeyModeWrap" ${r.secondary.length ? "" : "hidden"}>
      <label for="weKeyMode">主次关键词组合</label>
      <select class="field field--wide" id="weKeyMode">
        <option value="AND_ANY">主命中 + 任一次词命中</option>
        <option value="AND_ALL">主命中 + 全部次词命中</option>
        <option value="NOT_ANY">主命中 + 全部次词未命中</option>
        <option value="NOT_ALL">主命中 + 并非全部次词命中</option>
      </select>
    </div>
    <div class="form-group">
      <label for="weContent">设定正文</label>
      <textarea class="field field--wide" id="weContent" rows="6">${esc(entry?.content || "")}</textarea>
    </div>
    <div class="form-group">
      <label for="weCond">解锁条件（可选）</label>
      <input class="field field--wide" type="text" id="weCond" value="${esc(entry?.condition || "")}" placeholder="如：好感度>=70 或 剧情阶段 in 约会,婚礼">
    </div>
    <details class="form-group wb-rules" ${(r.sticky || r.cooldown || r.delay || r.group || r.preventRecursion || r.excludeRecursion || r.useRegex || r.injectPosition === 3) ? "open" : ""}>
      <summary class="fs-12">高级规则（互斥组、轮次时机、连锁触发、插入位置）</summary>
      <div class="wb-rule-section">
        <div class="wb-rule-section-title">同组竞争与排序</div>
        <div class="row-wrap">
          <div class="form-group grow">
            <label for="weGroup">互斥组</label>
            <input class="field field--wide" type="text" id="weGroup" value="${esc(r.group)}" placeholder="留空表示不分组">
          </div>
          <div class="form-group" data-wb-group-dep ${r.group ? "" : "hidden"}>
            <label for="weGroupMax">组内上限</label>
            <input class="field" type="number" min="1" max="999" id="weGroupMax" value="${r.groupMax}">
          </div>
          <div class="form-group" data-wb-group-dep ${r.group ? "" : "hidden"}>
            <label for="weGroupWeight">组内权重</label>
            <input class="field" type="number" min="0" max="9999" id="weGroupWeight" value="${r.groupWeight}">
          </div>
          <div class="form-group">
            <label for="wePriority">优先级</label>
            <input class="field" type="number" min="0" max="9999" id="wePriority" value="${r.priority}" title="数字越大越优先，默认 100">
          </div>
        </div>
        <span class="hint">同互斥组共享本轮注入名额，优先级与权重越大越靠前。</span>
      </div>
      <div class="wb-rule-section">
        <div class="wb-rule-section-title">出现时机（0 = 默认）</div>
        <div class="row-wrap">
          <div class="form-group grow">
            <label for="weSticky">粘性（轮）</label>
            <input class="field" type="number" min="0" max="999" id="weSticky" value="${r.sticky}" title="命中后额外保留的轮数">
          </div>
          <div class="form-group grow">
            <label for="weCooldown">冷却（轮）</label>
            <input class="field" type="number" min="0" max="999" id="weCooldown" value="${r.cooldown}" title="退场后暂停触发的轮数">
          </div>
          <div class="form-group grow">
            <label for="weDelay">延迟（轮）</label>
            <input class="field" type="number" min="0" max="999" id="weDelay" value="${r.delay}" title="开局前 N 轮不触发">
          </div>
          <div class="form-group grow">
            <label for="weScan">回看消息数</label>
            <input class="field" type="number" min="0" max="999" id="weScan" value="${r.scanDepth}" title="0 表示沿用默认近期上下文">
          </div>
        </div>
        <span class="hint">粘性：命中后持续保留；冷却：退场后暂停；延迟：开局前 N 轮不触发。</span>
      </div>
      <div class="wb-rule-section">
        <div class="wb-rule-section-title">连锁触发与匹配</div>
        <div class="row-wrap">
          <label class="check"><input type="checkbox" id="weExcludeRecursion" ${r.excludeRecursion ? "checked" : ""}><span>不被其他条目连锁触发</span></label>
          <label class="check"><input type="checkbox" id="wePreventRecursion" ${r.preventRecursion ? "checked" : ""}><span>不连锁触发其他条目</span></label>
          <label class="check"><input type="checkbox" id="weRegex" ${r.useRegex ? "checked" : ""}><span>正则匹配关键词</span></label>
        </div>
      </div>
      <div class="wb-rule-section">
        <div class="wb-rule-section-title">插入位置</div>
        <div class="row-wrap">
          <div class="form-group">
            <label for="weInjectPos">位置</label>
            <select class="field" id="weInjectPos">
              <option value="1" ${r.injectPosition === 1 ? "selected" : ""}>常驻区</option>
              <option value="2" ${r.injectPosition === 2 ? "selected" : ""}>按需区（默认）</option>
              <option value="3" ${r.injectPosition === 3 ? "selected" : ""}>指定消息深度</option>
            </select>
          </div>
          <div class="form-group" data-wb-depth-dep ${r.injectPosition === 3 ? "" : "hidden"}>
            <label for="weDepth">倒数第几条</label>
            <input class="field" type="number" min="0" max="9999" id="weDepth" value="${r.depth}" title="0 表示插在历史末尾">
          </div>
          <div class="form-group" data-wb-depth-dep ${r.injectPosition === 3 ? "" : "hidden"}>
            <label for="weRole">以何身份插入</label>
            <select class="field" id="weRole">
              <option value="system" ${r.role === "system" ? "selected" : ""}>${MESSAGE_ROLE_LABELS.system}</option>
              <option value="user" ${r.role === "user" ? "selected" : ""}>${MESSAGE_ROLE_LABELS.user}</option>
              <option value="assistant" ${r.role === "assistant" ? "selected" : ""}>${MESSAGE_ROLE_LABELS.assistant}</option>
            </select>
          </div>
        </div>
        <span class="hint">是否每轮固定带入由上方「常驻」开关控制。</span>
      </div>
    </details>
    <details class="advanced-field">
      <summary>高级：条目 ID${isNew ? "（留空自动生成）" : `（${esc(entry?.id || "")}）`}</summary>
      <input class="field field--wide" type="text" id="weId" value="${esc(entry?.id || "")}" ${isNew ? "" : "readonly"} placeholder="留空自动生成唯一标识">
    </details>`;
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) { saveBtn.hidden = false; saveBtn.disabled = false; saveBtn.textContent = "保存"; }
  const syncDeps = () => {
    const hasGroup = !!($("#weGroup")?.value || "").trim();
    $$("[data-wb-group-dep]").forEach(el => { el.hidden = !hasGroup; });
    const isDepth = Number($("#weInjectPos")?.value) === 3;
    $$("[data-wb-depth-dep]").forEach(el => { el.hidden = !isDepth; });
    const wrap = $("#weKeyModeWrap");
    if (wrap && S._wbEntrySecondaryInput) wrap.hidden = S._wbEntrySecondaryInput.getTags().length === 0;
  };
  $("#weGroup")?.addEventListener("input", syncDeps);
  $("#weInjectPos")?.addEventListener("change", syncDeps);
  openModal();
  autoSizeModalTextareas($("#modalBody"));
  setTimeout(() => {
    S._wbEntryTagInput = createTagInput("weTagHost", entry?.keys || [], "输入后回车添加触发关键词");
    S._wbEntrySecondaryInput = createTagInput("weSecondTagHost", r.secondary || [], "输入后回车添加次关键词");
    const secHost = $("#weSecondTagHost");
    if (secHost) new MutationObserver(syncDeps).observe(secHost, { childList: true, subtree: true });
    const keyModeSel = $("#weKeyMode");
    if (keyModeSel) keyModeSel.value = r.selectiveLogic;
    syncDeps();
  }, 40);
}

async function saveWBEntry() {
  const st = S._modalState;
  if (!st) return;
  const name = st.wbName;
  const title = $("#weTitle")?.value.trim() || "";
  const id = $("#weId")?.value.trim() || Math.random().toString(36).slice(2, 10);
  const keys = S._wbEntryTagInput ? S._wbEntryTagInput.getTags() : [];
  const secondary_keys = S._wbEntrySecondaryInput ? S._wbEntrySecondaryInput.getTags() : [];
  const content = $("#weContent")?.value || "";
  const is_constant = !!$("#weConst")?.checked;
  const enabled = $("#weEnabled")?.checked !== false;
  // M1b-Fix P1-d：条件字段恒随表单提交（空串 = 清除条件，后端
  // update_entry_in_worldbook 对空串 pop 键——不留删不掉的旧条件）。
  const condition = $("#weCond")?.value.trim() || "";
  // M5.1：规则字段恒提交；0 / 空串 = 关闭，后端按缺省等价旧行为。
  const num = (sel, def = 0) => {
    const raw = parseInt($(sel)?.value, 10);
    return Number.isFinite(raw) ? Math.max(0, raw) : def;
  };
  const selective_logic = $("#weKeyMode")?.value || "AND_ANY";
  const group = $("#weGroup")?.value.trim() || "";
  const group_max = Math.max(1, num("#weGroupMax", 1));
  const group_weight = num("#weGroupWeight", 100);
  const priority = num("#wePriority", 100);
  const sticky = num("#weSticky", 0);
  const cooldown = num("#weCooldown", 0);
  const delay = num("#weDelay", 0);
  const scan_depth = num("#weScan", 0);
  const exclude_recursion = !!$("#weExcludeRecursion")?.checked;
  const prevent_recursion = !!$("#wePreventRecursion")?.checked;
  const use_regex = !!$("#weRegex")?.checked;
  const inject_position = parseInt($("#weInjectPos")?.value, 10) || 2;
  const depth = num("#weDepth", 4);
  const role = $("#weRole")?.value || "system";
  const entry = {
    id, title, keys, secondary_keys, selective: secondary_keys.length > 0,
    selective_logic, content, is_constant, enabled, condition,
    group, group_max, group_weight, priority, sticky, cooldown, delay, scan_depth,
    exclude_recursion, prevent_recursion, use_regex, inject_position, depth, role,
  };
  try {
    if (st.mode === "create") await apiPost("/wb/entry/create", { name, entry });
    else await apiPost("/wb/entry/update", { name, entry_id: id, entry });
    showToast("条目已保存", "success");
    closeModal();
    await reloadSingleWB(name);
  } catch (e) { showToast(e.message); }
}

async function saveWBCreate() {
  const name = $("#wbNewName")?.value.trim() || "";
  const description = $("#wbNewDesc")?.value.trim() || "";
  if (!name) { showToast("请输入世界书名称", "warning"); return; }
  try {
    await apiPost("/wb/create", { name, description });
    showToast("世界书已创建", "success");
    closeModal();
    await loadWB(name);
  } catch (e) { showToast(e.message); }
}

/* ══ H. 角色卡 ═══════════════════════════════════════════════════════ */
