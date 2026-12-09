/* pages/writing.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { sandboxConfirm, showErrorDetail, showToast, showToastWithAction } from "../components/feedback.js";
import { autoSizeModalTextareas, closeModal, openModal, openScrim, renderEmptyState } from "../components/modal.js";
import { createTagInput } from "../components/taginput.js";
import { updateBadge } from "../pages/config.js";
import { $, $$, catTone, downloadJSON, esc, withBusy } from "../utils.js";

export { repairWRSelected, openWRLint, openWRPresetModal, saveWRPreset, WR_FALLBACK_GAP, WR_FALLBACK_ROW_H, WR_MIN_CARD_W, WR_MIN_PER_PAGE, WR_PAGER_BLOCK, _wrSelected, calcPerPage, deleteWREntry, exportWR, goWRPage, importWR, loadWR, loadWRCategories, openWRModal, openWRTestModal, renderWRGrid, renderWRPager, saveWREntry, toggleWREntry, updateWRBatchBar, updateWRStats, wrBatchClear, wrBatchDelete, wrBatchToggle, wrState };

const wrState = { entries: [], total: 0, page: 1, perPage: 9 };
const _wrSelected = new Set();
/* 卡片不再内联展开：单击卡片标题直接进编辑模态（openWRModal）。
   因而卡片高度恒定，网格不会被单张卡撑高，
   calcPerPage() 按真实几何算出的每页条数才站得住。 */


/** 每页条数 = 列数 × 行数，两侧都按真实几何反推。
    旧实现用 (innerHeight-260)/200 这类常数估算：窗口高度没变就不会重算，
    于是 1280×800 与 2560×1440 都得到同一组 rows，屏幕上明明还剩一大块
    空白却只渲染 9 张卡。这里改为量真实容器：列数由网格可用宽度对
    minmax(330px) 取整，行数由「内容区可滚动高度 - 头部 - 统计条 -
    分页栏」对实测卡片高度取整。 */
const WR_MIN_CARD_W = 330;      // 与 .wr-grid 的 minmax(330px, 1fr) 一致
const WR_FALLBACK_GAP = 16;     // --sp-4 兜底（columnGap 解析失败时用）
const WR_PAGER_BLOCK = 52;      // .pager-bar 高度（8 + 32 + 8）与 4px 余量
const WR_MIN_PER_PAGE = 4;
const WR_FALLBACK_ROW_H = 132;  // --wr-row-h 兜底（gridAutoRows 解析失败时用）

function calcPerPage() {
  const grid = $("#wrGrid");
  const content = $("#content");
  if (!grid || !content) return 9;

  // 列数：列宽下限 + 列间距决定一行能放几张。
  // 间距同样读 CSS（columnGap 会被解析成 px），避免改 gap 时漏改 JS。
  const gap = parseFloat(getComputedStyle(grid).columnGap) || WR_FALLBACK_GAP;
  const gridW = grid.clientWidth || content.clientWidth;
  const cols = Math.max(1, Math.floor((gridW + gap) / (WR_MIN_CARD_W + gap)));

  // 可用高度：直接量「网格顶边 → 内容区可视底边」的距离，而不是逐个
  // 累加头部 / 统计条的高度——累加会漏掉各自的 margin-bottom，任何一处
  // 改间距都要回来同步常数。两处 rect 相减后 scrollTop 自然抵消，
  // 结果与当前滚动位置无关（分页可能从任意滚动位置触发）。
  const padBottom = parseFloat(getComputedStyle(content).paddingBottom) || 0;
  // + scrollTop 把「视口坐标」还原成「内容坐标」：滚动到中途时网格顶边
  // 会跑到可视区上方，只相减会得到一个偏小的距离。
  const gridTop = grid.getBoundingClientRect().top
                - content.getBoundingClientRect().top
                + content.scrollTop;
  // 网格下方要留出分页栏（margin-top + min-height）
  const availH = Math.max(0, content.clientHeight - padBottom - gridTop) - WR_PAGER_BLOCK;

  // 行高唯一来源：直接读 CSS 的 grid-auto-rows（即 --wr-row-h）。
  // 量第一张卡会在空态 / 首屏骨架屏时量不到（那时 grid 里只有 skeleton），
  // 也会在将来卡片高度变化时与 CSS 脱节。读计算样式则始终与布局一致。
  const cardH = parseFloat(getComputedStyle(grid).gridAutoRows) || WR_FALLBACK_ROW_H;
  const rows = Math.max(1, Math.floor((availH + gap) / (cardH + gap)));

  return Math.min(60, Math.max(WR_MIN_PER_PAGE, cols * rows));
}

async function loadWR(_retried) {
  const search = $("#wrSearch")?.value || "";
  const category = $("#wrCat")?.value || "";
  const onlyConst = $("#wrOnlyConst")?.checked || false;
  wrState.perPage = calcPerPage();
  // 重新拉取后选择集合作废，避免批量操作命中已不可见的条目
  if (_wrSelected.size) { _wrSelected.clear(); updateWRBatchBar(); }
  try {
    const params = new URLSearchParams({ page: wrState.page, per_page: wrState.perPage });
    if (search) params.set("search", search);
    if (category) params.set("category", category);
    if (onlyConst) params.set("is_constant", "true");
    const data = await api("/wr/list?" + params.toString());
    const lint=$('[data-action="wr-lint"]');
    if(lint){
      const repairPending = Math.max(0, Number(data.repair_pending) || 0);
      const badge = repairPending ? ` <span class="badge badge--orange">${repairPending}</span>` : "";
      lint.innerHTML=`<svg class="icon icon--sm" aria-hidden="true"><use href="#i-shield"/></svg>素材体检${badge}`;
      lint.title=repairPending?`有 ${repairPending} 条素材待核对确认`:"检查关键词冲突与控制指令";
    }
    wrState.entries = data.items || [];
    wrState.total = data.total || 0;
    // 页码夹紧：窗口 resize / 筛选 / 删除 / 批量删除都会改变总页数，
    // 而 wrState.page 只在 goWRPage() 里受约束。若当前页已越界，
    // 后端会返回空列表，界面就停在「第 10 / 8 页 · 共 0 条」的空白页。
    // 夹紧后重取一次（_retried 防死循环：page 被夹到合法值后必然命中）。
    const pages = Math.max(1, Math.ceil(wrState.total / wrState.perPage));
    if (wrState.page > pages) {
      wrState.page = pages;
      if (!_retried) return loadWR(true);
    }
    if (wrState.page < 1) wrState.page = 1;
    renderWRGrid();
    renderWRPager();
    updateWRStats(data);
  } catch (e) { showToast(e.message); }
}

function updateWRStats(data) {
  const total = data.total ?? 0;
  const items = data.items || [];
  const enabled = items.filter(e => e.enabled !== false).length;
  const constant = items.filter(e => e.is_constant).length;
  const bar = $("#wrStats");
  if (bar) {
    bar.innerHTML =
      `<span>共 <span class="num">${total}</span> 条</span><span class="sep"></span>` +
      `<span>本页 <span class="num">${items.length}</span> 条</span><span class="sep"></span>` +
      `<span>启用 <span class="num">${enabled}</span></span><span class="sep"></span>` +
      `<span>常驻 <span class="num">${constant}</span></span>`;
  }
  const sub = $("#wrSub");
  if (sub) sub.textContent = total ? `· ${total} 条` : "";
  updateBadge("badge-wr", total);
}

function renderWRGrid() {
  const grid = $("#wrGrid");
  if (!wrState.entries.length) {
    grid.innerHTML = renderEmptyState("book", "还没有素材条目", "新建一条写作指引，或在工具栏导入素材包。",
      '<button type="button" class="btn btn--filled" data-action="wr-new">新建条目</button>');
    return;
  }
  grid.innerHTML = wrState.entries.map(e => {
    const eid = esc(e.entry_id);
    const displayName = esc(e.name || e.entry_id);
    const enabled = e.enabled !== false;
    const kws = e.keywords || [];
    const shown = kws.slice(0, 6);
    const rest = kws.length - shown.length;
    const selected = _wrSelected.has(e.entry_id);
    const tagsHtml = shown.length
      ? `<div class="wr-card-tags">${shown.map(k => `<span class="tag">${esc(k)}</span>`).join("")}` +
        (rest > 0 ? `<span class="tag t3">+${rest}</span>` : "") + `</div>`
      : "";
    return `<article class="wr-card${selected ? " is-selected" : ""}${enabled ? "" : " is-disabled"}" data-eid="${eid}">
      <div class="wr-card-head">
        <label class="check" title="选择此条目">
          <input type="checkbox" data-wr-select ${selected ? "checked" : ""} aria-label="选择 ${displayName}">
        </label>
        <button type="button" class="wr-card-title" data-action="wr-edit" title="点击编辑（ID：${eid}）">
          <div class="wr-card-name">${displayName}</div>
        </button>
        <div class="wr-card-meta">
          ${e.is_constant ? '<span class="badge badge--const">常驻</span>' : ""}
          ${enabled ? "" : '<span class="badge badge--off">已停用</span>'}
          <span class="badge badge--${catTone(e.category)}">${esc(e.category || "未分类")}</span>
          <span class="badge" title="注入权重（1–10，越大越优先）">权重 ${e.priority != null ? e.priority : "—"}</span>
        </div>
      </div>
      ${tagsHtml}
      <div class="wr-card-foot">
        <label class="switch switch--sm" title="${enabled ? "点击停用" : "点击启用"}">
          <input type="checkbox" data-wr-toggle ${enabled ? "checked" : ""} aria-label="启用 ${displayName}">
          <span class="switch-track"></span>
        </label>
        <div class="wr-actions">
          <button type="button" class="icon-btn" data-action="wr-edit" title="编辑条目" aria-label="编辑条目">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-pencil"/></svg>
          </button>
          <button type="button" class="icon-btn icon-btn--danger" data-action="wr-delete" title="删除条目" aria-label="删除条目">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-trash"/></svg>
          </button>
        </div>
      </div>
    </article>`;
  }).join("");
}

function renderWRPager() {
  const el = $("#wrPager");
  const { page, perPage, total } = wrState;
  const pages = Math.ceil(total / perPage) || 1;
  el.innerHTML =
    `<span class="pager-info">第 ${page} / ${pages} 页 · 共 ${total} 条</span>
     <span class="pager-nav">
       <button type="button" class="btn btn--sm btn--gray" data-action="wr-page" data-value="1" ${page <= 1 ? "disabled" : ""}>首页</button>
       <button type="button" class="btn btn--sm btn--gray" data-action="wr-page" data-value="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>
       <button type="button" class="btn btn--sm btn--gray" data-action="wr-page" data-value="${page + 1}" ${page >= pages ? "disabled" : ""}>下一页</button>
       <button type="button" class="btn btn--sm btn--gray" data-action="wr-page" data-value="${pages}" ${page >= pages ? "disabled" : ""}>末页</button>
     </span>`;
}

function goWRPage(p) {
  const pages = Math.ceil(wrState.total / wrState.perPage) || 1;
  let target = parseInt(p, 10) || 1;
  target = Math.min(pages, Math.max(1, target));
  if (target === wrState.page) return;
  wrState.page = target;
  // 先置顶再取数：calcPerPage() 读的是内容坐标，置顶后环境与首次进入一致。
  // 用直接赋值而非 smooth —— 连续点「下一页」时平滑滚动会把每页的动画
  // 串成一条，页面一直在飘；分页栏已钉在底栏，用户视线不受影响。
  const content = $("#content");
  if (content) content.scrollTop = 0;
  loadWR();
}

// ── 批量选择 ──
/* 选中态驱动：计数胶囊显示「已选 N」，批量操作作为同级按钮在选中后出现。 */
function updateWRBatchBar() {
  const n = _wrSelected.size;
  const pill = $("#wrSelectPill");
  if (pill) {
    pill.hidden = n === 0;
    pill.textContent = `已选 ${n}`;
  }
  $$("[data-batch-action]").forEach(el => {
    el.disabled = n === 0;
  });
}

function wrBatchClear() {
  _wrSelected.clear();
  updateWRBatchBar();
  renderWRGrid();
}

async function wrBatchToggle(enabled) {
  const ids = [..._wrSelected];
  if (!ids.length) return;
  // 菜单在执行前已收起，忙态反馈落在标题带的选中胶囊上
  await withBusy($("#wrSelectPill"), "处理中…", async () => {
    try {
      const res = await apiPost("/wr/batch_toggle", { entry_ids: ids, enabled });
      const failed = (res && res.failed) || 0;
      showToast(failed ? `批量操作：${res.toggled} 成功，${failed} 失败` : "批量操作完成", failed ? "warning" : "success");
      _wrSelected.clear();
      updateWRBatchBar();
      loadWR();
    } catch (e) { showToast("批量操作失败：" + e.message); }
  });
}

async function wrBatchDelete() {
  const ids = [..._wrSelected];
  if (!ids.length) return;
  sandboxConfirm(`确定批量删除 ${ids.length} 个条目？`, async () => {
    await withBusy($("#wrSelectPill"), "删除中…", async () => {
      try {
        const snapshot = wrState.entries.filter(e => _wrSelected.has(e.entry_id));
        const res = await apiPost("/wr/batch_delete", { entry_ids: ids });
        const failed = (res && res.failed) || 0;
        showToastWithAction(
          failed ? `批量删除：${res.deleted} 成功，${failed} 失败` : `已删除 ${ids.length} 个条目`,
          failed ? "warning" : "success", "撤销",
          async () => {
            let ok = 0, bad = 0;
            for (const e of snapshot) {
              try { await apiPost("/wr/create", e); ok++; } catch (_) { bad++; }
            }
            showToast(`撤销完成：恢复 ${ok} 条${bad ? `，${bad} 条失败` : ""}`, bad ? "warning" : "success");
            loadWR();
          }
        );
        _wrSelected.clear();
        updateWRBatchBar();
        loadWR();
      } catch (e) { showToast("批量删除失败：" + e.message); }
    });
  }, true);
}

// ── 单条增删改 ──
function deleteWREntry(entryId, btn) {
  const cached = wrState.entries.find(e => e.entry_id === entryId);
  const label = (cached && cached.name) || entryId;
  sandboxConfirm(`确定删除素材「${label}」？`, async () => {
    await withBusy(btn, "", async () => {
      try {
        const entry = cached || wrState.entries.find(e => e.entry_id === entryId);
        await apiPost("/wr/delete", { entry_id: entryId });
        showToastWithAction(`已删除「${label}」`, "success", "撤销", async () => {
          if (!entry) { showToast("原条目数据已不可用，无法撤销"); return; }
          try {
            await apiPost("/wr/create", entry);
            showToast("已撤销删除", "success");
            loadWR();
          } catch (e) { showToast("撤销失败：" + e.message); }
        });
        loadWR();
      } catch (e) { showToast(e.message); }
    });
  }, true, "", { title: "删除素材条目", okText: "删除" });
}

async function toggleWREntry(entryId, enabled, cbEl) {
  if (cbEl) cbEl.disabled = true;
  try {
    await apiPost("/wr/toggle", { entry_id: entryId, enabled });
    loadWR();
  } catch (e) {
    showToast(e.message);
    if (cbEl) cbEl.checked = !enabled;
  } finally { if (cbEl) cbEl.disabled = false; }
}

async function loadWRCategories() {
  try {
    const data = await api("/wr/categories");
    const sel = $("#wrCat");
    if (!sel) return;
    sel.innerHTML = '<option value="">全部分类</option>' +
      (data.categories || []).map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  } catch (_) { /* 分类列表不可用时保留「全部分类」 */ }
}

async function openWRModal(entryId) {
  S._modalMode = entryId ? "edit" : "create";
  let data = { category: "", entry_id: "", name: "", keywords: [], content: "", priority: 5, is_constant: false, enabled: true };
  if (entryId) {
    try {
      data = await apiPost("/wr/get", { entry_id: entryId });
      if (typeof data.keywords === "string") data.keywords = data.keywords.split(/[,，\s]+/).filter(Boolean);
    } catch (e) { showToast(e.message); return; }
  }
  $("#modalTitle").textContent = entryId ? "编辑条目" : "新建条目";
  $("#modalBody").innerHTML = `
    <div class="form-row">
      <div class="form-group flex-2">
        <label for="wrName">名称</label>
        <input class="field" type="text" id="wrName" value="${esc(data.name || "")}" placeholder="如：林间氛围描写">
      </div>
      <div class="form-group flex-1">
        <label for="wrCat">分类</label>
        <input class="field" type="text" id="wrCat" value="${esc(data.category || "")}" placeholder="如：场景">
      </div>
    </div>
    <div class="form-row">
      <div class="form-group">
        <label for="wrPrio">权重（1–10，越大越优先）</label>
        <div class="slider">
          <input type="range" id="wrPrio" min="1" max="10" value="${data.priority || 5}">
          <span class="slider-value" id="wrPrioVal">${data.priority || 5}</span>
        </div>
      </div>
    </div>
    <div class="form-group">
      <div class="cfg-field-label">触发关键词</div>
      <div id="wrTagHost"></div>
    </div>
    <div class="form-group">
      <label for="wrContent">正文指引</label>
      <textarea class="field field--wide" id="wrContent" rows="6">${esc(data.content || "")}</textarea>
    </div>
    <div class="row-wrap mb-3">
      <label class="check"><input type="checkbox" id="wrConst" ${data.is_constant ? "checked" : ""}><span>常驻（每轮自动注入）</span></label>
      <label class="check"><input type="checkbox" id="wrEnabled" ${data.enabled !== false ? "checked" : ""}><span>启用</span></label>
    </div>
    <details class="advanced-field">
      <summary>高级：自定义条目 ID${entryId ? `（${esc(data.entry_id)}）` : "（留空自动生成）"}</summary>
      <input class="field field--wide" type="text" id="wrEid" value="${esc(data.entry_id || "")}" ${entryId ? "readonly" : ""} placeholder="留空自动生成唯一标识">
    </details>`;
  // 表单 id 与页面搜索框 id 撞名（wrCat），此处用局部查询避免误伤
  $("#modalBody #wrCat").value = data.category || "";
  const prioInput = $("#wrPrio");
  if (prioInput) prioInput.addEventListener("input", () => {
    const out = $("#wrPrioVal");
    if (out) out.textContent = prioInput.value;
  });
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) { saveBtn.hidden = false; saveBtn.disabled = false; saveBtn.textContent = "保存"; }
  openModal();
  autoSizeModalTextareas($("#modalBody"));
  setTimeout(() => { S._wrTagInput = createTagInput("wrTagHost", data.keywords || [], "输入后回车添加关键词"); }, 40);
}

async function saveWREntry() {
  let entry_id = $("#wrEid")?.value.trim() || "";
  const category = $("#modalBody #wrCat")?.value.trim() || "";
  const name = $("#wrName")?.value.trim() || undefined;
  const content = $("#wrContent")?.value.trim() || "";
  const priority = parseInt($("#wrPrio")?.value, 10) || 5;
  const is_constant = !!$("#wrConst")?.checked;
  const enabled = $("#wrEnabled")?.checked !== false;
  const keywords = S._wrTagInput ? S._wrTagInput.getTags() : [];
  if (!category || !content) { showToast("请填写分类和正文指引", "warning"); return; }
  if (!entry_id && S._modalMode === "create") {
    entry_id = `wr_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
  }
  if (!entry_id) { showToast("条目 ID 不能为空", "warning"); return; }
  try {
    const body = { entry_id, category, name, keywords, content, priority, is_constant, enabled };
    if (S._modalMode === "create") { await apiPost("/wr/create", body); showToast("条目已创建", "success"); }
    else { await apiPost("/wr/update", body); showToast("条目已更新", "success"); }
    closeModal();
    loadWR();
  } catch (e) { showToast(e.message); }
}

async function exportWR(btn) {
  await withBusy(btn, "导出中…", async () => {
    try {
      const data = await api("/wr/export");
      downloadJSON(data, "quill_wr_export.json");
      showToast("已导出素材库", "success");
    } catch (e) { showToast("导出失败：" + e.message); }
  });
}

async function importWR(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  const btn = input.closest(".file-btn");
  await withBusy(btn, "导入中…", async () => {
    try {
      const text = await file.text();
      const data = JSON.parse(text);
      const entries = data.entries || (data.data && data.data.entries) ||
        (Array.isArray(data) ? data : (data.data ? [data.data] : [data]));
      if (!entries || !entries.length || typeof entries[0] !== "object" || !entries[0].content) {
        throw new Error("文件格式不支持：未找到包含正文的有效素材条目");
      }
      entries.forEach((e, i) => { if (!e.entry_id) e.entry_id = `import_${Date.now()}_${i}`; });
      const res = await apiPost("/wr/import", { entries });
      showToast(`导入完成：${res.imported} 条成功${res.failed ? `，${res.failed} 条失败` : ""}`, res.failed ? "warning" : "success");
      loadWR();
    } catch (e) { showErrorDetail("导入失败", e.message); }
    finally { input.value = ""; }
  });
}

/* ── M5.2 写作风格预设切换器 ────────────────────────────────────────
   预设只做「资源绑定 + 互斥维度选择」，不推断文风、不调用模型。这里展示
   每个维度的候选素材，用户显式选择全局预设；角色卡可在角色编辑页覆盖。 */
let wrPresetData = null;

async function openWRPresetModal() {
  S._modalMode = "wr-preset";
  S._modalState = { type: "wr-preset" };
  $("#modalTitle").textContent = "写作风格预设";
  $("#modalBody").textContent = "正在读取预设…";
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) { saveBtn.hidden = false; saveBtn.disabled = false; saveBtn.textContent = "应用预设"; }
  openModal();
  try {
    wrPresetData = await api("/wr/presets");
    renderWRPresetBody();
  } catch (e) {
    $("#modalBody").textContent = "读取失败：" + e.message;
  }
}

function renderWRPresetBody() {
  const data = wrPresetData || {};
  const current = data.global_preset || "";
  const presets = data.presets || [];
  const dims = data.dimensions || [];
  const dimLabel = Object.fromEntries(dims.map(d => [d.id, d.label]));
  const nameById = Object.fromEntries((wrState.entries || []).map(e => [e.entry_id, e.name || e.entry_id]));
  const row = (id, name, desc, choices) => {
    const pick = choices
      ? `<div class="row-wrap mt-1">${Object.entries(choices).map(([dim, eid]) => `<span class="badge" title="${esc(eid)}">${esc(dimLabel[dim] || dim)}：${esc(data.entry_names?.[eid] || nameById[eid] || eid)}</span>`).join("")}</div>`
      : "";
    return `<label class="check" style="align-items:flex-start;gap:var(--sp-2);padding:var(--sp-2) 0;border-bottom:1px solid var(--separator)">
      <input type="radio" name="wr-preset-choice" value="${esc(id)}" ${current === id ? "checked" : ""} class="mt-1">
      <span class="block">
        <span class="fw-600">${esc(name)}</span>
        <div class="fs-12 t3">${esc(desc || "")}</div>
        ${pick}
      </span>
    </label>`;
  };
  const loadErr = data.load_error
    ? `<div class="note note--warn">预设读取失败：${esc(data.load_error)}</div>`
    : "";
  $("#modalBody").innerHTML = `
    <div class="row-wrap mb-2 fs-12 t2"><span class="badge badge--accent">全局生效</span><span>每个文风维度仅注入一条，避免指令冲突；可在角色卡「高级扩展」单独覆盖。</span></div>
    ${loadErr}
    <div class="scroll-y" style="max-height:52vh">
      ${row("", "关闭预设（仅按关键词匹配素材）", "不固定任何文风维度", null)}
      ${presets.map(p => row(p.id, p.name, p.description, p.choices)).join("")}
    </div>`;
}

async function saveWRPreset() {
  const picked = document.querySelector('input[name="wr-preset-choice"]:checked');
  const presetId = picked ? picked.value : "";
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) saveBtn.disabled = true;
  try {
    const res = await apiPost("/wr/set_preset", { preset_id: presetId });
    wrPresetData = res || wrPresetData;
    showToast(presetId ? "已启用预设" : "已关闭写作预设", "success");
    closeModal();
    loadWR();
  } catch (e) {
    showToast(e.message);
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

function openWRTestModal() {
  const scrim = $("#alertScrim");
  $("#alertTitle").textContent = "素材库匹配测试";
  $("#alertMsg").textContent = "输入一段文本，查看会命中哪些素材条目。";
  $("#alertBody").innerHTML =
    `<textarea class="field field--wide" id="wrTestInput" rows="4" placeholder="在此粘贴一段正文……"></textarea>
     <div id="wrTestResult" class="mt-3 scroll-y" style="max-height:280px"></div>`;
  const okBtn = $("#alertOk");
  const cancelBtn = $("#alertCancel");
  cancelBtn.hidden = false;
  okBtn.disabled = false;
  okBtn.className = "btn btn--filled";
  okBtn.textContent = "测试匹配";
  okBtn.onclick = async () => {
    const text = ($("#wrTestInput").value || "").trim();
    if (!text) { showToast("请输入测试文本", "warning"); return; }
    const box = $("#wrTestResult");
    box.innerHTML = '<div class="fs-13 t3">匹配中…</div>';
    okBtn.disabled = true;
    try {
      const res = await apiPost("/wr/test", { text });
      const items = (res && res.results) || [];
      const maxScore = Math.max(1, ...items.map(r => Number(r.match_score) || 0));
      box.innerHTML = items.length
        ? items.map((r, i) => {
            const sc = Number(r.match_score) || 0;
            const pct = Math.min(100, Math.round((sc / maxScore) * 100));
            const kws = Array.isArray(r.keywords) ? r.keywords : String(r.keywords || "").split(/[,，、\s]+/).filter(Boolean);
            const kwHtml = kws.length
              ? `<div class="row-wrap mt-1">${kws.map(k => `<span class="tag">${esc(k)}</span>`).join("")}</div>`
              : '<span class="fs-12 t3">—</span>';
            return `<div class="result-card">
              <div class="result-head">
                <span class="result-rank">${i + 1}</span>
                <span class="result-source">${esc(r.name || "未命名")}</span>
                <div class="ux-prog" title="匹配得分 ${sc.toFixed(2)}"><span class="ux-prog-track"><i class="is-good" style="width:${pct}%"></i></span><span class="ux-prog-label">${sc.toFixed(2)}</span></div>
              </div>
              <div class="result-body">${kwHtml}</div>
            </div>`;
          }).join("")
        : '<div class="fs-13 t3 tc p-3">未匹配到任何条目</div>';
    } catch (e) {
      box.innerHTML = `<div class="fs-13 t-danger">匹配失败：${esc(e.message)}</div>`;
    } finally { okBtn.disabled = false; }
  };
  openScrim(scrim);
  setTimeout(() => $("#wrTestInput")?.focus(), 60);
}

/* ══ G. 世界书 ═══════════════════════════════════════════════════════ */

let wrLintEpoch=0, wrRepairFlight=false;
let wrLintRows=[];
async function openWRLint() {
  const epoch=++wrLintEpoch;
  const scrim=$("#scrim");
  S._modalMode="wr-lint";S._modalState=null;
  $("#modalTitle").textContent="写作素材体检";
  wrLintRows=[];
  $("#modalBody").textContent="正在检查…";
  $("#modalSaveBtn").hidden=true;
  openModal();
  try {
    const data=await api("/wr/lint");
    if(epoch!==wrLintEpoch||!scrim.classList.contains("is-open")||S._modalMode!=="wr-lint")return;
    wrLintRows=data.repair_candidates||[];
    const labels={broad_keyword:"关键词过宽",duplicate_keyword:"关键词重复",empty_effective_keys:"无有效触发词",control_instruction:"含流程控制指令"};
    const nameById = Object.fromEntries((wrState.entries || []).map(e => [e.entry_id, e.name || e.entry_id]));
    const summaryStrip = `<div class="row-wrap mb-3 fs-12"><span class="badge">已扫 ${esc(data.entries)} 条</span><span class="badge ${wrLintRows.length ? "badge--orange" : "badge--green"}">${wrLintRows.length} 条待确认</span><span class="badge ${(data.issues||[]).length ? "badge--yellow" : "badge--green"}">${(data.issues||[]).length} 项提示</span></div>`;
    $("#modalBody").innerHTML=`${summaryStrip}
      <h3 class="mb-2">待核对的流程素材</h3>
      ${wrLintRows.length ? '<div class="note mb-2"><svg class="icon" aria-hidden="true"><use href="#i-shield"/></svg><span>默认不勾选。确认后将<b>自动备份</b>，仅停用并取消常驻，<b>保留正文、关键词与命中次数</b>。</span></div>' : ""}
      ${wrLintRows.map((r,i)=>`<div class="result-card">
        <div class="row-wrap between">
          <label class="check grow"><input type="checkbox" name="wr-repair-choice" value="${i}"><span class="fw-600" title="${esc(r.entry_id)}">${esc(r.name || r.entry_id)}</span></label>
          <span class="badge ${r.enabled ? "badge--green" : "badge--off"}">${r.enabled ? "已启用" : "已停用"}</span>
          ${r.is_constant ? '<span class="badge badge--const">常驻</span>' : ""}
        </div>
        <div class="fs-12 t2 mt-1">${esc(r.reasons.join("；"))}</div>
        <details class="advanced-field mt-2"><summary>核对正文（${r.content_chars} 字）</summary><p class="result-body">${esc(r.preview)}</p></details>
      </div>`).join("")||'<p class="fs-13 t3 mb-3">没有待确认的流程素材。</p>'}
      <div class="toolbar mb-4"><button type="button" class="btn btn--destructive-tinted" data-action="wr-repair-selected" ${!wrLintRows.length||wrRepairFlight?"disabled":""}>备份并停用所选…</button><button type="button" class="btn btn--gray" data-action="wr-lint">重新体检</button></div>
      <h3 class="mb-2">匹配与内容检查</h3>
      <div class="table-wrap"><table class="data"><thead><tr><th>条目</th><th>问题</th><th>状态</th><th class="w-76">操作</th></tr></thead><tbody>${(data.issues||[]).map(x=>`<tr><td title="${esc(x.entry_id)}">${esc(x.name || nameById[x.entry_id] || x.entry_id)}</td><td><span class="badge badge--yellow">${esc(labels[x.code]||x.code)}</span>${x.keyword ? ` <span class="tag">${esc(x.keyword)}</span>` : ""}</td><td><span class="badge ${x.enabled ? "badge--green" : "badge--off"}">${x.enabled ? "已启用" : "已停用"}</span></td><td><button type="button" class="btn btn--sm btn--gray" data-action="wr-lint-edit" data-eid="${esc(x.entry_id)}">编辑</button></td></tr>`).join("")||'<tr><td colspan="4" class="t3 tc">未发现问题</td></tr>'}</tbody></table></div>`;
  } catch(error) { if(epoch===wrLintEpoch&&scrim.classList.contains("is-open")&&S._modalMode==="wr-lint")$("#modalBody").textContent="检查失败："+error.message; }
}

async function repairWRSelected() {
  if(wrRepairFlight||S._modalMode!=="wr-lint")return;
  const epoch=wrLintEpoch;
  const rows=Array.from(document.querySelectorAll('input[name="wr-repair-choice"]:checked')).map(e=>wrLintRows[Number(e.value)]).filter(Boolean);
  if(!rows.length){showToast("请先核对正文并勾选待停用条目","warning");return;}
  sandboxConfirm(`将先备份素材库，再停用所选 ${rows.length} 条并取消常驻；正文、关键词与命中计数均保留。`,async()=>{
    if(wrRepairFlight||epoch!==wrLintEpoch||S._modalMode!=="wr-lint"||!$("#scrim").classList.contains("is-open"))return;
    wrRepairFlight=true;
    const button=$('[data-action="wr-repair-selected"]');if(button)button.disabled=true;
    try{
      const result=await apiPost("/wr/repair",{confirm:"DISABLE_CONTROL_MATERIALS",selections:rows.map(r=>({entry_id:r.entry_id,fingerprint:r.fingerprint}))});
      showToast(`已备份并停用 ${result.updated} 条素材`, "success");
      await loadWR();
      if(epoch===wrLintEpoch&&S._modalMode==="wr-lint"&&$("#scrim").classList.contains("is-open"))await openWRLint();
    }catch(error){showToast(error.message);}
    finally{wrRepairFlight=false;const current=$('[data-action="wr-repair-selected"]');if(current)current.disabled=!wrLintRows.length;}
  },true,"",{title:"备份并停用所选素材",okText:"备份并停用"});
}
