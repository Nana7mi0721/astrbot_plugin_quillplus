import { loadTasks, cancelTask, inspectScope, retryOperation } from "./pages/tasks.js";
import { applyProjectImport, confirmProjectModal, deleteSceneTemplate, exportProjectPack, loadProjectPage, openPresetPreviewModal, previewProjectZip, projectExportSelectGroup, projectImportBulkAction, switchProjectSubtab, toggleExportSnapshots } from "./pages/project.js";
import { loadGroups, editGroup, previewGroup, saveGroup, archiveGroup, showGroupRecent, closeGroupRecent, linkGroupActors } from "./pages/groups.js";
import { changeLedgerPage, endScene, loadNarrative, onNarrativeScopeChange, openFactEditor, openSceneEditor, refreshNarrative, reviewFact, saveNarrativeModal, setClueStatus, showFactDetail, showSceneDetail, switchNarrativeSubtab, switchScene } from "./pages/ledger.js";
import { confirmSnapshotModal, deleteSnapshot, openSnapshotCreateModal, openSnapshotLoadWizard, openSnapshotReplay, openSnapshotUndoWizard, refreshSnapshots, runSnapshotDiff } from "./components/snapshots.js";
import { loadUsage, usagePage, clearUsage, closeUsageTrend } from "./pages/usage.js";
/* app.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "./state.js";
import { backupExport, backupRestore } from "./components/backup.js";
import { bindOverlayEvents, closeCtxMenu } from "./components/contextmenu.js";
import { closeCropDialog, handleAvatarFile, recropAvatar } from "./components/cropper.js";
import { closeAlert, copyText, dismissBanner } from "./components/feedback.js";
import { initListKeys } from "./components/listkeys.js";
import { SCRIM_STACK, closeModal } from "./components/modal.js";
import { dismissQuickStart, initQuickStart } from "./components/onboarding.js";
import { closeSelMenus, enhanceSelects } from "./components/select.js";
import { discardChanges, filterConfig, initConfigNavObserver, loadGlobalSettings, loadHealth, markDirty, probeDecisionModel, saveAllChanges, scrollToSection, setStreamModeAll, switchTab, syncSidebarBadges, toggleConfigAdvanced } from "./pages/config.js";
import { archiveMemory, changeMemoryPage, createKnowledgePage, deleteEvalCase, deleteMemory, exportChatLogs, exportMemories, importMemories, loadChatLogs, loadEvalCases, loadEvalSnapshots, loadKnowledgePages, loadMemoryBrowser, onMemorySessionChange, pruneMemories, refreshKnowledgePage, restoreMemory, runEval, saveEvalCase, saveKnowledgePinned, summarizeMemory, showMemoryDetail, showMemorySource, switchMemorySub, testMemoryVectorSearch, toggleMemoryPin } from "./pages/memory.js";
import { closeAstrbotImportModal, closeExportModal, closeImportTextModal, deletePersona, filterCheckboxes, filterWBEntries, importFromAstrbot, importPersona, importPersonaFromText, loadPersonas, onRagGroupToggle, openAstrbotImportModal, openExportModal, openImportTextModal, openPersonaModal, renderPersonaPage, runExport, savePersona, selectAstrbotPersona, setAllExportBooks, switchPersonaView, syncExtList, syncRagGroup, toggleExportBook, toggleExtBig, toggleExtGroup } from "./pages/persona.js";
import { reindexRAG, deleteRAGDocument, deleteRAGGroup, loadRAG, loadRAGModelInfo, moveRAGDocument, newRAGGroup, pickRAGForGroup, processRAGFiles, renameRAGGroup, setRAGKbEnabled, testRAGSearch, toggleRAGBig, toggleRAGGroup } from "./pages/rag.js";
import { loadTracePage, onTraceSessionChange, refreshTrace, toggleTraceTurn,
         runSimulate, runLint, toggleTraceLive, copyPreviewText } from "./pages/trace.js";
import { deleteWB, deleteWBEntry, exportWBSt, importWBSt, onWBSearchInput, openWBCreateModal, openWBEntryModal, reloadWB, saveWBCreate, saveWBEntry, setWBOnlyConst, toggleWB, toggleWBEntry } from "./pages/worldbook.js";
import { repairWRSelected, openWRLint, openWRPresetModal, saveWRPreset, _wrSelected, calcPerPage, deleteWREntry, exportWR, goWRPage, importWR, loadWR, loadWRCategories, openWRModal, openWRTestModal, saveWREntry, toggleWREntry, updateWRBatchBar, wrBatchClear, wrBatchDelete, wrBatchToggle, wrState } from "./pages/writing.js";
import { $, debounce, withBusy } from "./utils.js";

export { ACTIONS, bindEvents, debouncedMemLoad, debouncedWBFilter, debouncedWRLoad, quillInit, saveModal };

/* ── 动作分发表 ────────────────────────────────────────────────────── */

const SCRIM_CLOSERS = {
  cropScrim: closeCropDialog,
  alertScrim: closeAlert,
  usageTrendScrim: closeUsageTrend,
  groupRecentScrim: closeGroupRecent,
  exportScrim: closeExportModal,
  astrbotScrim: closeAstrbotImportModal,
  textScrim: closeImportTextModal,
  scrim: closeModal,
};

const ACTIONS = {
  "narrative-refresh": el => refreshNarrative(el),
  "narrative-scene-new": () => openSceneEditor(),
  "narrative-fact-new": () => openFactEditor(),
  "narrative-scene-edit": el => openSceneEditor(el),
  "narrative-scene-detail": el => showSceneDetail(el),
  "narrative-scene-switch": el => switchScene(el),
  "narrative-scene-end": el => endScene(el),
  "narrative-clue-status": el => setClueStatus(el),
  "narrative-fact-detail": el => showFactDetail(el),
  "narrative-fact-review": el => reviewFact(el),
  "narrative-ledger-page": el => changeLedgerPage(el),
  "narrative-subtab": el => switchNarrativeSubtab(el),
  "snapshot-create": () => openSnapshotCreateModal(),
  "snapshot-refresh": el => refreshSnapshots(el),
  "snapshot-replay": el => openSnapshotReplay(el),
  "snapshot-diff": el => runSnapshotDiff(el),
  "snapshot-load-preview": el => openSnapshotLoadWizard(el),
  "snapshot-undo-preview": () => openSnapshotUndoWizard(),
  "snapshot-delete": el => deleteSnapshot(el),
  "operation-retry": el => retryOperation(el.dataset.id, el),
  "project-subtab": el => switchProjectSubtab(el),
  "project-refresh": el => loadProjectPage(el),
  "project-preset-preview": el => openPresetPreviewModal(el),
  "project-export-group": el => projectExportSelectGroup(el),
  "project-export-run": el => exportProjectPack(el),
  "project-scene-tpl-delete": el => deleteSceneTemplate(el),
  "project-import-bulk": el => projectImportBulkAction(el),
  "project-import-apply": el => applyProjectImport(el),
  "tasks-refresh": () => loadTasks(true),
  "groups-refresh": () => loadGroups(),
  "group-new": () => editGroup(),
  "group-edit": el => editGroup(el.dataset.id),
  "group-preview": () => previewGroup(),
  "group-save": () => saveGroup(),
  "group-recent-close": () => closeGroupRecent(),
  "group-recent-scrim": (el, e) => { if (e.target === el) closeGroupRecent(); },
  "group-archive": el => archiveGroup(el.dataset.id),
  "group-recent": el => showGroupRecent(el.dataset.id),
  "group-actors-link": () => linkGroupActors(),
  "group-actors-unlink": () => linkGroupActors(true),
  "tasks-cancel": el => cancelTask(el.dataset.taskId),
  "scope-inspect": () => inspectScope(),
  "mem-summarize": () => summarizeMemory(),
  "usage-refresh": () => loadUsage(),
  "usage-prev": () => usagePage(-1),
  "usage-next": () => usagePage(1),
  "usage-settings-open": () => { switchTab("config"); scrollToSection("sec-usage-cache"); },
  "usage-trend-close": () => closeUsageTrend(),
  "usage-trend-scrim": (el, e) => { if (e.target === el) closeUsageTrend(); },
  "usage-clear": () => clearUsage(),
  "config-advanced-toggle": () => toggleConfigAdvanced(),
  "quick-start-dismiss": () => dismissQuickStart(),
  "quick-start-persona": () => switchTab("persona"),
  "quick-start-worldbook": () => { switchTab("wb"); openWBCreateModal(); },
  "quick-start-copy": () => copyText("/quill"),
  // 通用
  "tab": (el) => switchTab(el.dataset.tab),
  "to-top": () => $("#content")?.scrollTo({ top: 0, behavior: "smooth" }),
  "clear-search": (el) => {
    // 世界书内联搜索框每册一个，没法给唯一 id；用作用域就近取，
    // 否则 getElementById 只会命中展开列表里的第一个，清错别人的框。
    const input = el.dataset.scope === "wb-filter"
      ? el.closest(".wb-item")?.querySelector("[data-wb-filter]")
      : document.getElementById(el.dataset.target);
    if (!input) return;
    input.value = "";
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
  },
  "banner-close": (el) => dismissBanner(el.closest(".banner")),
  "scrim-close": (el, e) => { if (e.target === el) closeModal(); },
  "modal-close": () => closeModal(),
  "modal-save": () => saveModal(),
  "text-close": () => closeImportTextModal(),
  // 背景点击只在点中 scrim 本体时关闭：委托用 closest("[data-action]")，
  // 不守卫的话点弹窗内部的 textarea / 标题也会冒泡到遮罩上把弹窗关掉。
  "text-scrim": (el, e) => { if (e.target === el) closeImportTextModal(); },
  "text-import": (el) => importPersonaFromText(el),
  // 由 AstrBot 人格导入：背景点击只在点中 scrim 本体时关闭（同 scrim-close 守卫）
  "astrbot-scrim": (el, e) => { if (e.target === el) closeAstrbotImportModal(); },
  "astrbot-close": () => closeAstrbotImportModal(),
  "astrbot-pick": (el) => selectAstrbotPersona(el.dataset.pid),
  "astrbot-import": (el) => importFromAstrbot(el),
  "alert-cancel": () => closeAlert(),
  "crop-close": () => closeCropDialog(),

  // 写作素材库
  "wr-new": () => openWRModal(null),
  "wr-edit": (el) => openWRModal(el.closest(".wr-card").dataset.eid),
  "wr-delete": (el) => deleteWREntry(el.closest(".wr-card").dataset.eid, el),
  "wr-test": () => openWRTestModal(),
  "wr-lint": () => openWRLint(),
  "wr-presets": () => openWRPresetModal(),
  "wr-lint-edit": (el) => openWRModal(el.dataset.eid),
  "wr-repair-selected": () => repairWRSelected(),
  "wr-export": (el) => exportWR(el),
  "wr-batch-toggle": (el) => wrBatchToggle(el.dataset.value === "1"),
  "wr-batch-delete": () => wrBatchDelete(),
  "wr-batch-clear": () => wrBatchClear(),
  "wr-page": (el) => goWRPage(el.dataset.value),
  // 右键菜单专用：只补「复制 ID」「切换启用」两个缺失动作，
  // 编辑 / 删除直接复用上面的 wr-edit / wr-delete（菜单项挂在 .wr-card 内）。
  "wr-copy-id": (el) => {
    const card = el.closest(".wr-card");
    if (card) copyText(card.dataset.eid);
  },
  "wr-ctx-toggle": (el) => {
    const card = el.closest(".wr-card");
    if (!card) return;
    const sw = card.querySelector("[data-wr-toggle]");
    const next = !(sw && sw.checked);
    if (sw) sw.checked = next;             // 切完重渲染，这里只是给用户即时反馈
    toggleWREntry(card.dataset.eid, next, sw);
  },

  // 世界书
  "wb-new": () => openWBCreateModal(),
  "wb-toggle": (el) => toggleWB(el.closest(".wb-item").dataset.wb),
  "wb-delete": (el) => deleteWB(el.closest(".wb-item").dataset.wb, el),
  "wb-reload": (el) => reloadWB(el),
  "wb-export-st": () => exportWBSt(),
  "wb-export-one": (el, e) => { e?.stopPropagation(); exportWBSt(el.closest(".wb-item")?.dataset.wb); },
  "wb-entry-new": (el) => openWBEntryModal(el.closest(".wb-item").dataset.wb, null),
  "wb-entry-edit": (el) => {
    const card = el.closest(".wb-entry");
    openWBEntryModal(card.dataset.wb, card.dataset.eid);
  },
  "wb-entry-delete": (el) => {
    const card = el.closest(".wb-entry");
    deleteWBEntry(card.dataset.wb, card.dataset.eid, el);
  },

  // 角色卡
  "persona-new": () => openPersonaModal(null),
  "persona-edit": (el) => openPersonaModal(window.__pids[Number(el.dataset.idx)]),
  "persona-export": (el) => openExportModal(window.__pids[Number(el.dataset.idx)]),
  "export-close": () => closeExportModal(),
  // 背景关闭只在点中遮罩本体时生效，否则弹窗内任意点击都会冒泡误关
  "export-scrim": (el, e) => { if (e.target === el) closeExportModal(); },
  "export-go": (el) => runExport(el),
  "export-books-all": () => setAllExportBooks(true),
  "export-books-none": () => setAllExportBooks(false),
  "export-book-toggle": (el) => toggleExportBook(el.dataset.book),
  "persona-delete": (el) => deletePersona(window.__pids[Number(el.dataset.idx)], el),
  "persona-refresh": (el) => withBusy(el, "", loadPersonas),
  "persona-view": (el) => switchPersonaView(el.dataset.value),
  "persona-import-text": () => openImportTextModal(),
  "persona-import-astrbot": () => openAstrbotImportModal(),
  "persona-recrop": () => recropAvatar(),

  // 文档知识库
  "rag-refresh": (el) => withBusy(el, "", () => Promise.all([loadRAG(), loadRAGModelInfo()])),
  "rag-pick": () => $("#ragFile")?.click(),
  "rag-pick-group": (el) => pickRAGForGroup(el.dataset.value || ""),
  "rag-config-open": () => { switchTab("config"); setTimeout(() => scrollToSection("sec-rag"), 0); },
  "rag-search": (el) => testRAGSearch(el),
  "rag-reindex": () => reindexRAG(),
  "rag-delete": (el) => deleteRAGDocument(el.dataset.value, el),
  // 大组（插件文档库 / AstrBot 兼容）与子知识库组的展开
  "rag-big-toggle": (el) => toggleRAGBig(el),
  "rag-group-toggle": (el) => toggleRAGGroup(el),
  // 插件文档分组：新建 / 改名 / 删除（仅插件内上传的文档）
  "rag-group-new": () => newRAGGroup(),
  "rag-group-rename": (el) => renameRAGGroup(el),
  "rag-group-delete": (el) => deleteRAGGroup(el),
  // 角色卡「高级扩展」里的子知识库组展开 / 大组（插件文档库、AstrBot 兼容）展开
  "ext-group-toggle": (el) => toggleExtGroup(el),
  "ext-big-toggle": (el) => toggleExtBig(el),

  // 动态记忆
  "mem-page": (el) => changeMemoryPage(el.dataset.value),
  "mem-open-logs": () => switchMemorySub("logs"),
  "mem-detail": (el) => showMemoryDetail(el.dataset.id),
  "mem-source": (el) => showMemorySource(el.dataset.id),
  "mem-archive": (el) => archiveMemory(el.dataset.id),
  "mem-restore": (el) => restoreMemory(el.dataset.id),
  "mem-delete": (el) => deleteMemory(el.dataset.id),
  "mem-pin": (el) => toggleMemoryPin(el.dataset.id, el.dataset.core === "1"),
  "mem-pages-load": () => loadKnowledgePages(),
  "mem-page-save": (el) => saveKnowledgePinned(el),
  "mem-page-refresh": (el) => refreshKnowledgePage(el),
  "mem-page-create": (el) => createKnowledgePage(el),
  "eval-load": () => { loadEvalCases(); loadEvalSnapshots(); },
  "eval-save": (el) => saveEvalCase(el),
  "eval-delete": (el) => deleteEvalCase(el.dataset.id),
  "eval-run": (el) => runEval(el),
  "mem-prune": (el) => pruneMemories(el),
  "mem-export": (el) => exportMemories(el),
  "log-load": (el) => loadChatLogs(el),
  "log-export": (el) => exportChatLogs(el.dataset.value, el),
  "vec-search": (el) => testMemoryVectorSearch(el),

  // 注入诊断（M1a）
  "trace-refresh": (el) => refreshTrace(el),
  "trace-toggle": (el) => toggleTraceTurn(el),
  // 注入实验室（M1b）：模拟检索 / 静态体检 / SSE 实时 / 预览复制
  "trace-simulate": (el) => runSimulate(el),
  "trace-lint": (el) => runLint(el),
  "trace-live": (el) => toggleTraceLive(el),
  "trace-copy-preview": (el) => copyPreviewText(el),
  "trace-config-open": () => {
    switchTab("config");
    const search = $("#configSearchInput");
    if (search) search.value = "";
    const toggle = $("#pane-config [data-action='config-advanced-toggle']");
    if (toggle?.getAttribute("aria-pressed") !== "true") toggleConfigAdvanced();
    else filterConfig("");
    setTimeout(() => scrollToSection("sec-system"), 0);
  },

  // 配置
  "config-save": (el) => saveAllChanges(el),
  "config-discard": () => discardChanges(),
  "decision-probe": (el) => probeDecisionModel(el),
  "stream-all": (el) => setStreamModeAll(el.dataset.value, el),
  "backup-export": (el) => backupExport(el),
  "cfg-nav": (el) => scrollToSection(el.dataset.target),
};

/* 统一的保存入口（供模态框分派与全局快捷键复用） */
async function saveModal() {
  const st = S._modalState;
  if (st && st.type === "group") return saveGroup();
  if (st && String(st.type || "").startsWith("narrative-")) return saveNarrativeModal();
  if (st && String(st.type || "").startsWith("snapshot-")) return confirmSnapshotModal(() => refreshNarrative());
  if (st && st.type === "project-preset-apply") return confirmProjectModal();
  if (st && st.type === "persona") return savePersona();
  if (st && st.type === "wb-entry") return saveWBEntry();
  if (st && st.type === "wb-create") return saveWBCreate();
  if (st && st.type === "wr-preset") return saveWRPreset();
  if (S._modalMode === "create" || S._modalMode === "edit") return saveWREntry();
  return;   // 无模态状态时不保存（原实现会误调 saveWREntry）
}

/* ── 全局事件绑定 ──────────────────────────────────────────────────── */

function bindEvents() {
  // 1) 点击委托：所有 data-action 与折叠头、标签页
  document.addEventListener("click", (e) => {
    const actEl = e.target.closest("[data-action]");
    if (actEl) {
      const action = actEl.dataset.action;
      const fn = ACTIONS[action];
      if (fn) { fn(actEl, e); return; }
    }
    const tabEl = e.target.closest("[data-tab]");
    if (tabEl && tabEl.classList.contains("sl-item")) {
      switchTab(tabEl.dataset.tab);
      return;
    }
    const navBtn = e.target.closest("#cfgNav > button");
    if (navBtn) { scrollToSection(navBtn.dataset.target); return; }
    const memBtn = e.target.closest("[data-memsub]");
    if (memBtn) { switchMemorySub(memBtn.dataset.memsub); return; }
    const del = e.target.closest(".tag-del[data-idx]");
    if (del) return; // 由标签输入内部处理
  });

  // 1b) 双击委托：PC 肌肉记忆 —— 双击卡片主体直接编辑。
  // 素材卡在单击层已由标题按钮直接进模态（无延迟语义），故这里只剩
  // 角色卡与记忆表两处双击加速。
  document.addEventListener("dblclick", (e) => {
    // 双击行内按钮 / 开关 / 输入控件时不触发编辑：它们已有各自的单击语义，
    // 例如卡片 footer 的启停开关、删除按钮，双击不应弹编辑窗。
    if (e.target.closest("button, input, select, textarea, a, label, .switch, .check, .menu, .ctx-menu, .sel-menu")) return;
    // 有浮层时（模态 / 自绘下拉 / 右键菜单）不接管双击
    if ($("#scrim")?.classList.contains("is-open") || S._ctxOpen || S._selOpen) return;

    // 按 action 名分派，沿用 ACTIONS 里既有的 (el, e) 签名：
    // wr-edit 取 el.closest(".wr-card").dataset.eid；
    // persona-edit 取 el.dataset.idx；mem-detail 取 el.dataset.id。
    // 三个 handler 都从真实元素上取值，故直接复用列表里已有的
    // [data-action] 按钮元素（真元素，无需伪造 dataset，最不容易猜错）。
    const run = (action, el) => { const fn = ACTIONS[action]; if (fn) fn(el, e); };

    const pcard = e.target.closest(".persona-card");
    if (pcard) {
      e.preventDefault();
      const editBtn = pcard.querySelector("[data-action='persona-edit']");
      if (editBtn) run("persona-edit", editBtn);
      return;
    }

    const row = e.target.closest("#memTbody tr");
    if (row) {
      const detail = row.querySelector("[data-action='mem-detail']");
      if (!detail) return;                          // 加载中 / 空态行不响应
      e.preventDefault();
      window.getSelection()?.removeAllRanges();     // 清掉双击产生的文字选区
      run("mem-detail", detail);
    }
  });

  // 2) 变更委托：素材库选择/启停
  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.matches("#pf-wb-mode, #pf-rag-mode, #pf-wr-mode")) {
      const sys = { "pf-wb-mode": "wb", "pf-rag-mode": "rag", "pf-wr-mode": "wr" }[t.id];
      if (sys) syncExtList(sys);
      return;
    }
    if (t.matches("[data-wr-select]")) {
      const card = t.closest(".wr-card");
      if (!card) return;
      if (t.checked) _wrSelected.add(card.dataset.eid);
      else _wrSelected.delete(card.dataset.eid);
      card.classList.toggle("is-selected", t.checked);
      updateWRBatchBar();
      return;
    }
    if (t.matches("[data-wr-toggle]")) {
      toggleWREntry(t.closest(".wr-card").dataset.eid, t.checked, t);
      return;
    }
    if (t.matches("[data-wb-entry-toggle]")) {
      const card = t.closest(".wb-entry");
      if (card) toggleWBEntry(card.dataset.wb, card.dataset.eid, t.checked, t);
      return;
    }
    if (t.id === "wrOnlyConst") { wrState.page = 1; loadWR(); return; }
    // 分类筛选：必须限定 SELECT —— 新建/编辑条目弹窗里也有一个同名的 #wrCat 文本输入框，
    // 若不加判断，在弹窗里改分类会误触发列表重载并把正在编辑的分页重置掉。
    if (t.id === "wrCat" && t.tagName === "SELECT") { wrState.page = 1; loadWR(); return; }
    if (t.id === "wbOnlyConst") { setWBOnlyConst(t.checked); return; }
    if (t.id === "memSession") { onMemorySessionChange(); return; }
    if (t.id === "narrativeScope") { onNarrativeScopeChange(); return; }
    if (t.id === "memPageSession") { const manual = $("#memPageSessionManual"); if (manual) manual.value = ""; return; }
    if (t.id === "logSession") { const manual = $("#logSessionManual"); if (manual) manual.value = ""; return; }
    if (t.id === "scope-umo") { const manual = $("#scope-umo-manual"); if (manual) manual.value = ""; return; }
    if (t.id === "memStatus") { S._memPage = 1; loadMemoryBrowser(); return; }
    if (t.id === "traceSession") { onTraceSessionChange(); return; }
    // 文档知识库页的「兼容 AstrBot 知识库」开关：单独落盘一个配置键
    if (t.id === "ragKbToggle") { setRAGKbEnabled(t.checked, t); return; }
    // 文档行里的「移动到分组」下拉（仅插件内上传的文档）
    if (t.classList.contains("doc-group-select")) { moveRAGDocument(t); return; }
    // 角色卡高级扩展：子知识库组勾选（整库/全选）与组内文档勾选联动
    if (t.classList.contains("cb-rag-grp") || t.classList.contains("cb-rag-all")) { onRagGroupToggle(t); return; }
    if (t.classList.contains("cb-rag-bind") && t.closest(".ext-group")) { syncRagGroup(t.closest(".ext-group")); return; }
    if (t.id === "projExpIncludeSnapshots") { toggleExportSnapshots(t); return; }
    if (t.classList.contains("proj-action-select")) {
      const row = t.closest("tr[data-proj-item-key]");
      const cb = row && row.querySelector(".proj-imp-cb");
      if (cb && !cb.disabled) cb.checked = t.value !== "keep_local";
      return;
    }
    // 配置表单变化 → 标记未保存
    if (t.closest("#pane-config") && t.matches("input, select, textarea")) markDirty();
  });

  // 3) 输入委托：搜索框即时过滤 + 滑块联动 + 标签输入回车
  document.addEventListener("input", (e) => {
    const t = e.target;
    if (t.matches("#modalBody textarea.field")) {
      t.style.height = "auto";
      t.style.height = Math.min(240, Math.max(64, t.scrollHeight)) + "px";
    }
    if (t.id === "wrSearch") { wrState.page = 1; debouncedWRLoad(); return; }
    if (t.id === "wbSearch") { debouncedWBFilter(); return; }
    if (t.id === "personaSearch") {
      S._personaQuery = (t.value || "").trim().toLowerCase();
      S._personaShowCount = 20;
      renderPersonaPage();
      return;
    }
    if (t.id === "memFilter") { debouncedMemLoad(); return; }
    if (t.id === "memPageSessionManual") { const select = $("#memPageSession"); if (select) select.value = ""; return; }
    if (t.id === "logSessionManual") { const select = $("#logSession"); if (select) select.value = ""; return; }
    if (t.id === "scope-umo-manual") { const select = $("#scope-umo"); if (select) select.value = ""; return; }
    if (t.id === "configSearchInput") { filterConfig(t.value); return; }
    if (t.id === "c-wb-sens") {
      const v = $("#c-wb-sens-val");
      if (v) v.textContent = t.value;
      markDirty();
      return;
    }
    if (t.matches("[data-ext-filter]")) {
      filterCheckboxes(t, t.dataset.extFilter);
      return;
    }
    if (t.matches("[data-wb-filter]")) { filterWBEntries(t); return; }
    if (t.closest("#pane-config") && t.matches("input, select, textarea")) markDirty();
  });

  // 搜索清除按钮的可见性
  document.addEventListener("input", (e) => {
    const wrap = e.target.closest && e.target.closest(".search");
    if (wrap && e.target.tagName === "INPUT") wrap.classList.toggle("has-value", !!e.target.value);
  });

  // 3b) 滑块进度：macOS 的滑块轨道把已填充段画成强调色，而原生 range
  //     不会把这个比例暴露给 CSS，所以由 JS 同步 --slider-progress
  //     （kit 里叫 --mac-slider-progress，缺省回退 50%）。
  const syncSlider = (el) => {
    if (!el || el.type !== "range") return;
    const min = Number(el.min === "" ? 0 : el.min);
    const max = Number(el.max === "" ? 100 : el.max);
    const pct = max > min ? ((Number(el.value) - min) / (max - min)) * 100 : 0;
    el.style.setProperty("--slider-progress", pct.toFixed(4).replace(/\.?0+$/, "") + "%");
  };
  const syncSlidersIn = (root) => {
    if (!root || root.nodeType !== 1) return;
    if (root.matches('input[type="range"]')) syncSlider(root);
    root.querySelectorAll('input[type="range"]').forEach(syncSlider);
  };
  document.addEventListener("input", (e) => {
    if (e.target && e.target.type === "range") syncSlider(e.target);
  });
  if (document.body) {
    syncSlidersIn(document.body);
    // 弹窗/配置页的滑块是动态注入的，跟着补一次
    new MutationObserver((muts) => {
      for (const m of muts) for (const n of m.addedNodes) syncSlidersIn(n);
    }).observe(document.body, { childList: true, subtree: true });
  }

  // 4) 键盘委托：回车触发、Esc 关闭、快捷键
  document.addEventListener("keydown", (e) => {
    const t = e.target;
    // Esc：自顶向下关闭最上层弹层
    if (e.key === "Escape") {
      // 自绘浮层优先于模态：它们挂得最靠前，Esc 应先收起它们
      if (S._ctxOpen) { closeCtxMenu(); return; }
      if (S._selOpen) { const b = S._selOpen.wrap.querySelector(".sel-btn"); closeSelMenus(null); if (b) b.focus({ preventScroll: true }); return; }
      const openScrimId = SCRIM_STACK.find(id =>
        document.getElementById(id)?.classList.contains("is-open"));
      if (openScrimId) { SCRIM_CLOSERS[openScrimId]?.(); return; }
      return;
    }
    // Tab 循环：有弹层打开时把焦点限制在最上层弹窗内（focus trap）。
    // 必须放在 typing 早返回之前，否则输入框内 Tab 不受约束。
    if (e.key === "Tab") {
      const scrim = SCRIM_STACK
        .map(id => document.getElementById(id))
        .find(s => s && s.classList.contains("is-open"));
      if (scrim) {
        const box = scrim.querySelector(".modal, .alert");
        if (box) {
          const f = [...box.querySelectorAll("input:not([type=hidden]):not([disabled]), textarea:not([disabled]), select:not([disabled]), button:not([disabled]), a[href], [tabindex]:not([tabindex='-1'])")]
            .filter(el => el.offsetParent !== null);
          if (f.length) {
            const first = f[0], last = f[f.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
          }
        }
      }
    }
    // Alt+数字按侧栏视觉顺序切页：前五项是内容/知识系统，后五项是系统组。
    // 不能再用「旧 Alt+1..7 + 新页排末尾」的兼容数组——那会让 Alt+6/7 指向
    // 屏幕上看不见对应位置的页面（C2）。Alt+8 仍是模型用量，与侧栏 title 一致。
    // 必须放在 typing 早返回之前：面板里几乎总有输入框持有焦点
    // （搜索框、配置项），否则用户在任意输入框内都无法用快捷键切页。
    if (e.altKey && /^[0-9]$/.test(e.key)) {
      e.preventDefault();
      const tabs = ["wr", "wb", "persona", "rag", "memory", "groups", "tasks", "usage", "trace", "config"];
      switchTab(tabs[(Number(e.key) + 9) % 10]);
      return;
    }
    const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    if (typing) {
      // 输入框内：Ctrl/Cmd+Enter 提交
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        if ($("#scrim")?.classList.contains("is-open")) { e.preventDefault(); saveModal(); }
        return;
      }
      // 确认框内回车提交：输入法组合中（isComposing）不触发，避免中文候选词回车误提交
      if (e.key === "Enter" && !e.isComposing) {
        if (t.id === "promptInput") { e.preventDefault(); $("#alertOk")?.click(); return; }
        if (t.id === "dangerInput") {
          e.preventDefault();
          const ok = $("#alertOk");
          if (ok && !ok.disabled) ok.click();
          return;
        }
      }
      // 世界书条目内联搜索：回车不提交
      if (e.key === "Enter" && t.matches("[data-wb-filter]")) { e.preventDefault(); return; }
      if (e.key === "Enter" && t.id === "ragQuery") { e.preventDefault(); testRAGSearch($("[data-action='rag-search']")); return; }
      if (e.key === "Enter" && t.id === "logSession") { e.preventDefault(); loadChatLogs($("[data-action='log-load']")); return; }
      if (e.key === "Enter" && t.id === "logSessionManual") { e.preventDefault(); loadChatLogs($("[data-action='log-load']")); return; }
      if (e.key === "Enter" && t.id === "memPageSessionManual") { e.preventDefault(); loadKnowledgePages(); return; }
      if (e.key === "Enter" && t.id === "vecQuery") { e.preventDefault(); testMemoryVectorSearch($("[data-action='vec-search']")); return; }
      return;
    }
    if (e.ctrlKey || e.metaKey) {
      if (e.key.toLowerCase() === "s") {
        e.preventDefault();
        if ($("#pane-config")?.classList.contains("is-active")) saveAllChanges($("[data-action='config-save']"));
        return;
      }
      return;
    }
    // "/" 聚焦当前页搜索框
    if (e.key === "/") {
      e.preventDefault();
      const pane = $(".tab-pane.is-active");
      const box = pane && pane.querySelector("input[type='search']");
      if (box) { box.focus(); box.select && box.select(); }
    }
  });

  // 5) 文件选择委托
  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.tagName !== "INPUT" || t.type !== "file") return;
    switch (t.dataset.file) {
      case "wr-import": importWR(t); break;
      case "wb-import": importWBSt(t); break;
      case "persona-import": importPersona(t); break;
      case "mem-import": importMemories(t); break;
      case "backup-restore": backupRestore(t); break;
      case "project-import-zip": previewProjectZip(t); break;
      default: break;
    }
  });

  // 6) 头像相关（file / 点击 / 键盘）
  // #pf-avatar-zone 由 openPersonaModal 的模板字符串动态生成，绑定时并不存在，
  // 故改为委托到 document（与下面 pf-avatar-file 的 change 委托同处）。
  document.addEventListener("click", (e) => {
    if (e.target.closest("#pf-avatar-zone")) { $("#pf-avatar-file")?.click(); return; }
  });
  document.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && e.target.closest("#pf-avatar-zone")) {
      e.preventDefault();
      $("#pf-avatar-file")?.click();
    }
  });
  document.addEventListener("change", (e) => {
    if (e.target.id === "pf-avatar-file") handleAvatarFile(e.target);
  });

  // 7) RAG 上传区（点击 / 拖拽 / 键盘）
  const drop = $("#ragDrop");
  if (drop) {
    drop.addEventListener("click", () => $("#ragFile")?.click());
    drop.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#ragFile")?.click(); }
    });
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("is-over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("is-over"));
    drop.addEventListener("drop", async (e) => {
      e.preventDefault();
      drop.classList.remove("is-over");
      if (e.dataTransfer && e.dataTransfer.files.length) await processRAGFiles(e.dataTransfer.files);
    });
  }
  document.addEventListener("change", (e) => {
    if (e.target.id === "ragFile" && e.target.files.length) {
      processRAGFiles(e.target.files);
      e.target.value = "";
    }
  });

  // 8) 回到顶部按钮随滚动显隐
  $("#content")?.addEventListener("scroll", () => {
    const btn = $("#toTop");
    if (btn) btn.classList.toggle("is-visible", ($("#content").scrollTop || 0) > 320);
  }, { passive: true });

  // 9) 弹层遮罩关闭（点击空白处）
  $("#scrim")?.addEventListener("click", (e) => { if (e.target.id === "scrim") closeModal(); });
  $("#textScrim")?.addEventListener("click", (e) => { if (e.target.id === "textScrim") closeImportTextModal(); });
  $("#alertScrim")?.addEventListener("click", (e) => { if (e.target.id === "alertScrim") closeAlert(); });
  $("#cropScrim")?.addEventListener("click", (e) => { if (e.target.id === "cropScrim") closeCropDialog(); });

  // 10) 窗口尺寸变化：网格分页重算
  window.addEventListener("resize", debounce(() => {
    if ($("#pane-wr")?.classList.contains("is-active")) {
      const next = calcPerPage();
      if (next !== wrState.perPage) { wrState.perPage = next; loadWR(); }
    }
  }, 320));
}

// 防抖包装（在 bindEvents 之外定义，供多处复用）
const debouncedWRLoad = debounce(loadWR, 300);
const debouncedWBFilter = debounce(onWBSearchInput, 200);
const debouncedMemLoad = debounce(loadMemoryBrowser, 300);

/* ── 初始化 ────────────────────────────────────────────────────────── */

async function quillInit() {
  bindEvents();
  bindOverlayEvents();
  // 静态原生下拉 → 自绘 listbox（select 仍留在 DOM 里作为值存储）
  enhanceSelects();
  initConfigNavObserver();

  // 列表方向键导航：容器常驻，内容重建不影响委托绑定。
  // 角色卡有网格 / 列表两种视图，grid 的列数由实际渲染结果实时计算，两者通用。
  initListKeys($("#wrGrid"), ".wr-card", { grid: true });
  initListKeys($("#wbList"), ".wb-item", {});
  initListKeys($("#personaList"), ".persona-card", { grid: true });
  // 记忆表用显式 id：面板里有两个 table.data（记忆 / 日志），
  // 按标签序取第一个会在将来插入新表格时静默指错。
  initListKeys($("#memTbody"), "tr", {});

  // 侧栏分组与配置卡片都不再有可折叠项，无需恢复界面状态。

  // 主题：服务端已在 <html data-theme> 上写好；bridge 亦会推送 isDark。
  // 锁住系统偏好的自动跟随，避免覆盖面板主题。
  if (window.AstrBotPluginPage) {
    window.__quillThemeLocked = true;
    try {
      const ctx = window.AstrBotPluginPage.getContext && window.AstrBotPluginPage.getContext();
      if (ctx && typeof ctx.isDark === "boolean") {
        document.documentElement.setAttribute("data-theme", ctx.isDark ? "dark" : "light");
      }
      if (window.AstrBotPluginPage.onContext) {
        window.AstrBotPluginPage.onContext((next) => {
          if (next && typeof next.isDark === "boolean") {
            document.documentElement.setAttribute("data-theme", next.isDark ? "dark" : "light");
          }
        });
      }
    } catch (_) { /* 旧版 bridge 无 getContext 时忽略 */ }
  } else if (!document.documentElement.hasAttribute("data-theme")) {
    // 直连面板没有宿主主题桥：跟随系统深浅色，宿主页面存在时不抢配置。
    const media = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)");
    if (media) {
      const apply = () => document.documentElement.setAttribute(
        "data-theme", media.matches ? "dark" : "light");
      apply();
      if (media.addEventListener) media.addEventListener("change", apply);
    }
  }

  // 版本徽章与健康度（顺带首屏拿到版本号）
  loadHealth();
  initQuickStart();

  // 深链接：#tab=memory&sub=logs
  try {
    const hm = (location.hash || "").match(/tab=([a-zA-Z]+)/);
    if (hm) {
      const tab = hm[1].toLowerCase();
      if (["wr", "wb", "persona", "rag", "memory", "narrative", "groups", "tasks", "usage", "trace", "config"].includes(tab)) switchTab(tab);
      const sm = (location.hash || "").match(/sub=([a-zA-Z]+)/);
      if (sm && tab === "memory") switchMemorySub(sm[1].toLowerCase());
    } else {
      loadWR();
    }
  } catch (_) { loadWR(); }

  loadWRCategories();
  loadGlobalSettings();
  syncSidebarBadges();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", quillInit);
else quillInit();
