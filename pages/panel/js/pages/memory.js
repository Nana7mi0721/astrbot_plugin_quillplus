/* pages/memory.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { sandboxConfirm, showErrorDetail, showToast, showToastWithAction } from "../components/feedback.js";
import { openModal } from "../components/modal.js";
import { fillMemorySessionSelect, fetchMemorySessionRows, readSelectOrManual } from "../components/sessioncatalog.js";
import { updateBadge, switchTab } from "../pages/config.js";
import { getRAGConfig, providerRows } from "../pages/rag.js";
import { KNOWLEDGE_STATUS_LABELS, MEMORY_STATUS_LABELS, MESSAGE_ROLE_LABELS, labelOf } from "../labels.js";
import { $, $$, downloadBlob, downloadJSON, esc, fmtTime, formatSessionId, withBusy } from "../utils.js";

export { MEM_PER_PAGE, archiveMemory, changeMemoryPage, createKnowledgePage, deleteEvalCase, deleteMemory, exportChatLogs, exportMemories, importMemories, loadChatLogs, loadEvalCases, loadEvalSnapshots, loadKnowledgePages, loadMemoryBrowser, loadMemoryOverview, loadMemorySessions, onMemorySessionChange, pruneMemories, refreshKnowledgePage, restoreMemory, runEval, saveEvalCase, saveKnowledgePinned, summarizeMemory, showMemoryDetail, showMemorySource, switchMemorySub, testMemoryVectorSearch, toggleMemoryPin, updateMemPager };



const MEM_PER_PAGE = 50;
let _kpEpoch = 0;
let _evalEpoch = 0;
let _snapEpoch = 0;
let _memEpoch = 0;
let _memModalEpoch = 0;
const MEM_SUB_TITLES = {
  overview: "· 统计、提供商与备份",
  browser: "· 检索、筛选与总结",
  pages: "· 角色知识页",
  logs: "· 原始对话回看",
  diagnostics: "· 检索评估与向量排查",
};
const EVAL_ROUTE_LABELS = Object.freeze({ doc: "文档", memory: "记忆", worldbook: "世界书" });

function switchMemorySub(sub) {
  // 旧深链接与书签继续可用：评估/向量并入「检索诊断」，导入导出并入「概览与备份」。
  sub = ({ eval: "diagnostics", vector: "diagnostics", io: "overview" })[sub] || sub;
  $$("[data-memsub]").forEach(b => {
    const on = b.dataset.memsub === sub;
    b.classList.toggle("is-selected", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  $$(".mem-sub").forEach(p => p.classList.toggle("is-active", p.id === "mem-" + sub));
  const subTitle = $("#memSub");
  if (subTitle) subTitle.textContent = MEM_SUB_TITLES[sub] || "";
  if (["browser", "pages", "logs", "diagnostics"].includes(sub)) loadMemorySessions();
  if (sub === "overview") loadMemoryOverview();
  if (sub === "browser") { S._memPage = 1; loadMemoryBrowser(); }
  if (sub === "pages") loadKnowledgePages();
  if (sub === "diagnostics") { loadEvalCases(); loadEvalSnapshots(); }
}

async function loadMemoryOverview() {
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  try {
    const data = await api("/memory/stats");
    const d = data.data || data;
    const total = d.total_memories ?? 0;
    const sessions = d.total_sessions ?? 0;
    const today = d.today_count ?? 0;
    set("#dashTotal", total);
    set("#dashSessions", sessions);
    set("#dashToday", today);
    set("#dashIndex", total);
    updateBadge("badge-memory", total);
    // 进度条按各自维度归一化；延迟一帧以便过渡动画生效
    requestAnimationFrame(() => {
      const bar = (id, pct) => { const el = $(id); if (el) el.style.width = Math.max(4, Math.min(100, pct)) + "%"; };
      bar("#dashBarTotal", (total / Math.max(total, 100)) * 100);
      bar("#dashBarSessions", (sessions / Math.max(sessions, 50)) * 100);
      bar("#dashBarIndex", total > 0 ? 100 : 12);
      bar("#dashBarToday", (today / Math.max(today, 20)) * 100);
    });
    try {
      const cfg = await getRAGConfig();
      $("#memProvider").innerHTML = providerRows(cfg);
    } catch (_) {}
  } catch (e) {
    ["#dashTotal", "#dashSessions", "#dashToday", "#dashIndex"].forEach(id => set(id, "—"));
  }
}

async function loadMemorySessions() {
  try {
    const sessions = await fetchMemorySessionRows();
    _fillSessionCatalog(sessions);
  } catch (_) { /* 保留已有选项与占位项 */ }
}

function _fillSessionCatalog(sessions) {
  fillMemorySessionSelect($("#memSession"), sessions, { allLabel: "全部会话" });
  fillMemorySessionSelect($("#memPageSession"), sessions, { placeholder: "选择角色会话…" });
  fillMemorySessionSelect($("#logSession"), sessions, { placeholder: "选择要查看的会话…" });
}

async function loadMemoryBrowser() {
  const epoch = ++_memEpoch;
  const tbody = $("#memTbody");
  const sessionId = $("#memSession")?.value || "";
  const search = ($("#memFilter")?.value || "").trim();
  const status = ($("#memStatus")?.value || "").trim();
  tbody.innerHTML = '<tr><td colspan="4" class="t3 tc">加载中…</td></tr>';
  try {
    // FUNC-P1-6：会话/搜索路径此前无分页参数，后端只回最新 50 条且不带
    // total，页脚把截断数冒充总数。现在与 list_all 同一契约带上分页。
    const url = sessionId
      ? `/memory/list?session_id=${encodeURIComponent(sessionId)}&page=${S._memPage}&per_page=${MEM_PER_PAGE}${status ? `&status=${encodeURIComponent(status)}` : ""}`
      : search
        ? `/memory/list?session_id=${encodeURIComponent(search)}&page=${S._memPage}&per_page=${MEM_PER_PAGE}${status ? `&status=${encodeURIComponent(status)}` : ""}`
        : `/memory/list_all?page=${S._memPage}&per_page=${MEM_PER_PAGE}${status ? `&status=${encodeURIComponent(status)}` : ""}`;
    const resp = await api(url);
    if (epoch !== _memEpoch) return;
    const data = resp.data || resp;
    const mems = data.memories || [];
    const total = data.total || mems.length;
    S._memPages = data.total_pages || Math.max(1, Math.ceil(total / MEM_PER_PAGE));
    S._memPage = data.page || S._memPage;

    if (!mems.length) {
      const hint = sessionId
        ? "该会话暂无记忆，可立即从近期对话生成。"
        : "还没有动态记忆，可选择上方会话生成，或查看对话日志。";
      const cta = sessionId
        ? '<button type="button" class="btn btn--sm btn--filled mt-2" data-action="mem-summarize">生成记忆</button>'
        : '<button type="button" class="btn btn--sm btn--gray mt-2" data-action="mem-open-logs">查看对话日志</button>';
      tbody.innerHTML = `<tr><td colspan="4" class="t3 tc">${hint}<div>${cta}</div></td></tr>`;
      updateMemPager(0, total);
      return;
    }
    tbody.innerHTML = mems.map(m => {
      const isCore = !!m.is_core;
      const low = (m.useful_score || 0) < 3 && !m.is_active;
      const scoreTone = low ? "badge--red" : "badge--green";
      const metaBits = [`强度 ${m.strength || 10}`, `引用 ${m.useful_count || 0} 次`];
      if (m.is_active) metaBits.push("主动记忆");
      return `<tr>
        <td><span class="fs-12" title="${esc(m.session_id || "")}">${esc(formatSessionId(m.session_id))}</span></td>
        <td>
          <div class="mem-summary mb-1">${esc((m.summary || "—").slice(0, 88))}${(m.summary || "").length > 88 ? "…" : ""}</div>
          <div class="mem-tags">
            <span class="badge ${scoreTone}" title="综合价值分（越高越容易保留）">${(m.useful_score || 0).toFixed(1)} 分</span>
            ${m.status && m.status !== "active" ? `<span class="badge badge--orange">${esc(labelOf(m.status, MEMORY_STATUS_LABELS))}</span>` : ""}
            ${m.near_duplicate_of ? `<span class="badge badge--yellow" title="与记忆 #${esc(m.near_duplicate_of)} 高度相似（未自动合并）">疑似重复</span>` : ""}
            <span class="fs-11 t3">${metaBits.join(" · ")}</span>
          </div>
        </td>
        <td class="fs-12 t3 nowrap">${esc(fmtTime(m.timestamp))}</td>
        <td class="cell-actions">
          <button type="button" class="icon-btn ${isCore ? "is-core-star" : ""}" data-action="mem-pin" data-id="${esc(m.id)}" data-core="${isCore ? "1" : "0"}"
            aria-pressed="${isCore ? "true" : "false"}"
            title="${isCore ? "核心记忆（每轮固定带入）· 点击取消" : "设为核心记忆（每轮固定带入）"}" aria-label="${isCore ? "取消核心记忆" : "设为核心记忆"}">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-star"/></svg>
          </button>
          <button type="button" class="btn btn--sm btn--gray" data-action="mem-detail" data-id="${esc(m.id)}">详情</button>
          <button type="button" class="btn btn--sm btn--gray" data-action="mem-source" data-id="${esc(m.id)}" title="查看原始对话来源">来源</button>
          ${!isCore && m.status !== "archived" ? `<button type="button" class="btn btn--sm btn--gray" data-action="mem-archive" data-id="${esc(m.id)}">归档</button>` : ""}
          ${!isCore && m.status !== "active" ? `<button type="button" class="btn btn--sm btn--gray" data-action="mem-restore" data-id="${esc(m.id)}">恢复</button>` : ""}
          <button type="button" class="icon-btn icon-btn--danger" data-action="mem-delete" data-id="${esc(m.id)}" title="删除记忆" aria-label="删除记忆">
            <svg class="icon icon--sm" aria-hidden="true"><use href="#i-trash"/></svg>
          </button>
        </td>
      </tr>`;
    }).join("");
    updateMemPager(mems.length, total);
  } catch (e) {
    if (epoch !== _memEpoch) return;
    tbody.innerHTML = `<tr><td colspan="4" class="tc t-danger">${esc(e.message)}</td></tr>`;
  }
}

async function showMemorySource(id) {
  const modalState = { type: "memory-source", id: String(id) };
  S._modalState = modalState;
  const epoch = ++_memModalEpoch;
  try {
    const resp = await api(`/memory/source_logs?id=${encodeURIComponent(id)}`);
    if (epoch !== _memModalEpoch || S._modalState !== modalState) return;
    const data = resp.data || resp;
    const logs = data.logs || [];
    $("#modalTitle").textContent = `记忆来源日志 #${id}`;
    $("#modalBody").innerHTML = logs.length
      ? logs.map(l => `<div class="form-group"><div class="row-desc mb-2">${esc(labelOf(l.role, MESSAGE_ROLE_LABELS))} · ${esc(l.timestamp || "")}</div><textarea class="field field--wide" rows="3" readonly aria-label="来源日志内容">${esc(l.content || "")}</textarea></div>`).join("")
      : '<div class="fs-13 t3">该记忆没有可追溯的日志区间。</div>';
    $("#modalSaveBtn").hidden = true;
    openModal();
  } catch (e) {
    const current = S._modalState === modalState;
    if (current) S._modalState = null;
    if (epoch !== _memModalEpoch || !current) return;
    showToast("读取来源失败：" + e.message);
  }
}

async function archiveMemory(id) {
  sandboxConfirm("归档后该记忆不再参与检索，可随时在状态筛选中恢复。", async () => {
    try {
      await apiPost("/memory/status", { id, status: "archived" });
      showToast("已归档", "success");
      loadMemoryBrowser();
    } catch (e) { showToast(e.message); }
  }, false, "", { title: "归档记忆", okText: "归档" });
}

async function restoreMemory(id) {
  try {
    await apiPost("/memory/status", { id, status: "active" });
    showToast("已恢复为生效中", "success");
    loadMemoryBrowser();
  } catch (e) { showToast(e.message); }
}

function updateMemPager(shown, total) {
  const info = $("#memPageInfo");
  if (info) info.textContent = `共 ${total} 条 · 第 ${S._memPage}/${S._memPages} 页`;
  const prev = $("#memPrev"), next = $("#memNext");
  if (prev) prev.disabled = S._memPage <= 1;
  if (next) next.disabled = S._memPage >= S._memPages;
}

function changeMemoryPage(delta) {
  S._memPage = Math.max(1, Math.min(S._memPages, S._memPage + Number(delta)));
  loadMemoryBrowser();
}

function onMemorySessionChange() {
  S._memPage = 1;
  // 后端按 session_id 精确匹配，选定会话时禁用筛选框，避免用户误以为两个条件同时生效
  const filter = $("#memFilter");
  const locked = !!($("#memSession")?.value);
  if (filter) {
    filter.disabled = locked;
    if (locked) filter.value = "";
  }
  const lockBadge = $("#memFilterLock");
  if (lockBadge) lockBadge.hidden = !locked;
  loadMemoryBrowser();
}

async function showMemoryDetail(id) {
  const modalState = { type: "memory-detail", id: String(id) };
  S._modalState = modalState;
  const epoch = ++_memModalEpoch;
  try {
    const resp = await api("/memory/get?id=" + id);
    if (epoch !== _memModalEpoch || S._modalState !== modalState) return;
    const m = resp.data || resp;
    if (!m || resp.status === "error") { showToast(resp.message || "获取详情失败"); return; }
    $("#modalTitle").textContent = `记忆详情 #${m.id}`;
    $("#modalBody").innerHTML = `
      <div class="form-group"><label for="memDetailSession">会话</label><input class="field field--wide" id="memDetailSession" readonly value="${esc(formatSessionId(m.session_id))}"></div>
      <div class="form-group"><label for="memDetailSummary">摘要</label><textarea class="field field--wide" id="memDetailSummary" rows="3" readonly>${esc(m.summary || "")}</textarea></div>
      <div class="form-group"><label for="memDetailContent">完整内容</label><textarea class="field field--wide" id="memDetailContent" rows="10" readonly>${esc(m.chat_summary || "（无）")}</textarea></div>
      <div class="form-group"><label for="memDetailCreated">创建时间</label><input class="field field--wide" id="memDetailCreated" readonly value="${esc(fmtTime(m.timestamp))}"></div>
      <div class="stat-grid">
        <div class="stat-cell"><div class="stat-cell-value">${m.strength || 10}</div><div class="stat-cell-label">强度</div></div>
        <div class="stat-cell"><div class="stat-cell-value">${m.useful_count || 0}</div><div class="stat-cell-label">引用次数</div></div>
        <div class="stat-cell"><div class="stat-cell-value">${(m.useful_score || 0).toFixed(1)}</div><div class="stat-cell-label">价值分</div></div>
        <div class="stat-cell"><div class="stat-cell-value">${m.is_core ? "是" : "否"}</div><div class="stat-cell-label">核心记忆</div></div>
      </div>`;
    $("#modalSaveBtn").hidden = true;
    openModal();
  } catch (e) {
    const current = S._modalState === modalState;
    if (current) S._modalState = null;
    if (epoch !== _memModalEpoch || !current) return;
    showToast("获取详情失败：" + e.message);
  }
}

async function deleteMemory(id) {
  let shared;
  try { shared = (await api("/memory/get?id=" + id)).shared_scope; }
  catch (error) { showToast("无法核对记忆归属：" + error.message); return; }
  const message = shared ? `删除会话组「${shared.name}」的这条记忆？以下入口都会受影响：\n${shared.affected.join("\n")}` : "确定删除这条记忆？";
  sandboxConfirm(message, async () => {
    try {
      await apiPost("/memory/delete", { memory_id: id, ...(shared ? {scope_revision:shared.revision,confirm_scope:shared.scope_id} : {}) });
      showToast("已删除", "success");
      loadMemoryBrowser();
    } catch (e) { showToast(e.message); }
  }, true);
}

async function toggleMemoryPin(id, isCore) {
  const next = !isCore;
  try {
    await apiPost("/memory/pin", { memory_id: id, is_core: next });
    showToast(next ? "已设为核心记忆，将每轮固定带入" : "已取消核心记忆", "success");
    loadMemoryBrowser();
  } catch (e) { showToast("设置失败：" + e.message); }
}

function pruneMemories(btn) {
  sandboxConfirm("低价值记忆会先标为过期（可恢复）；仅超过 180 天的已归档/过期条目会被永久清理。", async () => {
    await withBusy(btn, "", async () => {
      try {
        const res = await api("/memory/prune", { method: "POST" });
        showToast(res.message || "修剪完成", "success");
        loadMemoryBrowser();
      } catch (e) { showToast(e.message); }
    });
  }, true, "修剪", { title: "修剪低分记忆", okText: "确认修剪" });
}

async function exportMemories(btn) {
  await withBusy(btn, "导出中…", async () => {
    try {
      const data = await api("/memory/export");
      downloadJSON(data, "quill_memories_export.json");
      showToast("已导出记忆库", "success");
    } catch (e) { showToast("导出失败：" + e.message); }
  });
}

async function summarizeMemory() {
  const session = $("#memSession")?.value || "";
  if (!session) { showToast("请先选择一个会话", "warning"); return; }
  try {
    const task = await apiPost("memory/summarize_task", { session_id:session });
    showToastWithAction(task.reused ? "已有总结任务正在处理" : "总结任务已创建", "info",
      "查看进度", () => switchTab("tasks"));
  } catch (error) { showToast(error.message); }
}

async function importMemories(input) {
  const file = input.files && input.files[0];
  if (!file) return;
  const btn = input.closest(".file-btn");
  let data;
  try {
    const text = await file.text();
    data = JSON.parse(text);
    if (!data || typeof data !== "object") throw new Error("JSON 格式无效");
    if (!Array.isArray(data.memories)) throw new Error("文件格式不支持：未找到记忆列表");
  } catch (e) {
    input.value = "";
    showErrorDetail("导入失败", e.message);
    return;
  }
  input.value = "";
  sandboxConfirm(`确认从「${file.name}」导入 ${data.memories.length} 条记忆并合并到当前记忆库？`, async () => {
    await withBusy(btn, "导入中…", async () => {
      try {
        await apiPost("/memory/import_task", data);
        showToastWithAction("记忆导入任务已提交", "info",
          "查看进度", () => switchTab("tasks"));
      } catch (e) { showErrorDetail("导入失败", e.message); }
    });
  });
}

async function loadChatLogs(btn) {
  const sid = readSelectOrManual($("#logSession"), $("#logSessionManual"));
  const tbody = $("#logTbody");
  if (!sid) { showToast("请选择会话", "warning"); return; }
  await withBusy(btn, "", async () => {
    tbody.innerHTML = '<tr><td colspan="3" class="t3 tc">加载中…</td></tr>';
    try {
      const data = await api(`/chatlog/list?session_id=${encodeURIComponent(sid)}&limit=200`);
      const logs = (data && (data.logs || (data.data && data.data.logs))) || [];
      if (!logs.length) {
        tbody.innerHTML = '<tr><td colspan="3" class="t3 tc">该会话暂无对话日志。<div class="mt-2"><button type="button" class="btn btn--sm btn--gray" data-action="rag-config-open">检查日志开关</button></div></td></tr>';
        return;
      }
      tbody.innerHTML = logs.map(l => `<tr>
        <td><span class="badge ${l.role === "assistant" ? "badge--accent" : ""}">${esc(labelOf(l.role, MESSAGE_ROLE_LABELS))}</span></td>
        <td class="cell-pre">${esc(String(l.content || "").slice(0, 500))}${String(l.content || "").length > 500 ? "…" : ""}</td>
        <td class="fs-12 t3">${esc(l.timestamp || "")}</td>
      </tr>`).join("");
      showToast(`已加载 ${logs.length} 条日志`, "success");
    } catch (e) {
      tbody.innerHTML = `<tr><td colspan="3" class="tc t-danger">${esc(e.message)}</td></tr>`;
    }
  });
}

async function exportChatLogs(fmt, btn) {
  const sid = readSelectOrManual($("#logSession"), $("#logSessionManual"));
  if (!sid) { showToast("请选择会话", "warning"); return; }
  await withBusy(btn, "导出中…", async () => {
    try {
      const data = await api(`/chatlog/export?session_id=${encodeURIComponent(sid)}&format=${fmt}`);
      const content = (data && (data.content || (data.data && data.data.content))) || "";
      if (!content) { showToast("该会话暂无可导出的日志", "warning"); return; }
      const safe = sid.replace(/[^a-zA-Z0-9_:.-]/g, "_");
      downloadBlob(new Blob([content], { type: "text/plain;charset=utf-8" }), `quill_chatlog_${safe}.${fmt === "txt" ? "txt" : "md"}`);
      showToast("已导出日志", "success");
    } catch (e) { showToast("导出失败：" + e.message); }
  });
}

async function testMemoryVectorSearch(btn) {
  const q = ($("#vecQuery")?.value || "").trim();
  const host = $("#vecResults");
  const raw = $("#vecRaw");
  if (!q) { host.innerHTML = '<div class="fs-13 t3">请输入查询文本</div>'; return; }
  await withBusy(btn, "检索中…", async () => {
    try {
      const data = await apiPost("/memory/vector_search", { query: q, top_k: 5 });
      if (raw) {
        raw.textContent = JSON.stringify(data, null, 2);
        raw.closest("details")?.removeAttribute("hidden");
      }
      const items = data.results || [];
      host.innerHTML = items.length
        ? items.map((r, i) => {
            const sc = Number(r.score || 0);
            const pct = Math.max(0, Math.min(100, Math.round(sc * 100)));
            return `<div class="result-card">
            <div class="result-head">
              <span class="result-rank">${i + 1}</span>
              <span class="result-source">${esc(String(r.summary || "").slice(0, 72))}</span>
              <div class="ux-prog" title="向量相似度 ${sc.toFixed(4)}"><span class="ux-prog-track"><i class="${pct >= 70 ? "is-good" : ""}" style="width:${pct}%"></i></span><span class="ux-prog-label">${sc.toFixed(3)}</span></div>
            </div>
          </div>`;
          }).join("")
        : '<div class="fs-13 t3 tc p-3">没有匹配结果</div>';
    } catch (e) { host.innerHTML = `<div class="fs-13 t-danger">${esc(e.message)}</div>`; }
  });
}

/* ── M6.2 角色知识页 ─────────────────────────────────────────── */

async function loadKnowledgePages() {
  const epoch = ++_kpEpoch;
  const sid = readSelectOrManual($("#memPageSession"), $("#memPageSessionManual")) ||
    ($("#memSession")?.value || "").trim();
  const host = $("#memPagesBody");
  if (!host) return;
  if (!sid) { host.innerHTML = '<div class="fs-13 t3">选择会话后加载知识页。</div>'; return; }
  host.innerHTML = '<div class="fs-13 t3">加载中…</div>';
  try {
    const resp = await api(`/memory/pages?session_id=${encodeURIComponent(sid)}`);
    if (epoch !== _kpEpoch) return;
    const data = resp.data || resp;
    const pages = data.pages || [];
    const templates = data.templates || [];
    const tplHost = $("#memPageTemplates");
    if (tplHost) {
      tplHost.innerHTML = templates.map(t =>
        `<button type="button" class="btn btn--sm btn--gray" data-action="mem-page-create" data-key="${esc(t.key)}" data-title="${esc(t.title)}" data-question="${esc(t.question || "")}">新建：${esc(t.title)}</button>`
      ).join("");
    }
    if (!pages.length) {
      host.innerHTML = '<div class="empty-state"><div class="empty-title">该会话暂无角色知识页</div><div class="empty-desc">点击上方任一模板按钮即可新建。</div></div>';
      return;
    }
    host.innerHTML = pages.map((p, pageIndex) => {
      const pinnedId = `kp-pinned-${pageIndex}`;
      return `<div class="card kp-card mb-3" data-key="${esc(p.template_key)}" data-title="${esc(p.title)}">
      <div class="card-head">
        <h4>${esc(p.title || p.template_key)}</h4>
        <span class="badge ${p.freshness_status === "fresh" ? "badge--green" : "badge--orange"}" title="知识页内容的更新状态">${esc(labelOf(p.freshness_status || "fresh", KNOWLEDGE_STATUS_LABELS))}</span>
        <span class="grow"></span>
        <button type="button" class="btn btn--sm btn--gray" data-action="mem-page-refresh">刷新</button>
      </div>
      <div class="card-body"><div class="card-body-inner">
        <div class="form-group"><label for="${pinnedId}">固定设定（后台刷新不会覆盖）</label>
          <textarea class="field field--wide" id="${pinnedId}" rows="4" data-kp-pinned>${esc(p.pinned_section || "")}</textarea>
        </div>
        <button type="button" class="btn btn--sm btn--gray" data-action="mem-page-save">保存固定设定</button>
        <div class="form-group mt-3"><div class="row-wrap mb-2"><span class="fs-12 t2">自动整理内容</span><span class="badge badge--off">v${Number(p.generation_version || 1)}</span></div>
          <pre class="cell-pre pre-wrap">${esc(p.generated_body || "（尚未生成）")}</pre>
        </div>
      </div></div>
    </div>`;
    }).join("");
  } catch (e) {
    if (epoch !== _kpEpoch) return;
    host.innerHTML = `<div class="fs-13 t-danger">${esc(e.message)}</div>`;
  }
}

async function createKnowledgePage(btn) {
  const sid = readSelectOrManual($("#memPageSession"), $("#memPageSessionManual")) ||
    ($("#memSession")?.value || "").trim();
  if (!sid) { showToast("请先选择会话", "warning"); return; }
  await withBusy(btn, "创建中…", async () => {
    try {
      const task = await apiPost("/memory/pages/refresh_task", {
        session_id: sid,
        template_key: btn.dataset.key,
        title: btn.dataset.title,
        question: btn.dataset.question || "",
        force: true,
      });
      showToastWithAction(task.reused ? "已有知识页任务正在处理" : "知识页创建任务已提交", "info",
        "查看进度", () => switchTab("tasks"));
    } catch (e) { showToast(e.message); }
  });
}

async function saveKnowledgePinned(btn) {
  const card = btn.closest(".kp-card");
  const sid = readSelectOrManual($("#memPageSession"), $("#memPageSessionManual")) ||
    ($("#memSession")?.value || "").trim();
  if (!card || !sid) { showToast("请先选择会话", "warning"); return; }
  const pinned = card.querySelector("[data-kp-pinned]")?.value || "";
  await withBusy(btn, "保存中…", async () => {
    try {
      await apiPost("/memory/pages/save_pinned", {
        session_id: sid,
        template_key: card.dataset.key,
        title: card.dataset.title,
        pinned_section: pinned,
      });
      showToast("固定设定已保存", "success");
      loadKnowledgePages();
    } catch (e) { showToast(e.message); }
  });
}

async function refreshKnowledgePage(btn) {
  const card = btn.closest(".kp-card");
  const sid = readSelectOrManual($("#memPageSession"), $("#memPageSessionManual")) ||
    ($("#memSession")?.value || "").trim();
  if (!card || !sid) { showToast("请先选择会话", "warning"); return; }
  await withBusy(btn, "刷新中…", async () => {
    try {
      const task = await apiPost("/memory/pages/refresh_task", {
        session_id: sid,
        template_key: card.dataset.key,
        title: card.dataset.title,
        force: false,
      });
      showToastWithAction(task.reused ? "已有刷新任务正在处理" : "知识页刷新任务已提交", "info",
        "查看进度", () => switchTab("tasks"));
    } catch (e) { showToast(e.message); }
  });
}

/* ── M6.4 检索评估 ───────────────────────────────────────────── */

async function loadEvalCases() {
  const epoch = ++_evalEpoch;
  const tbody = $("#evalCasesBody");
  if (!tbody) return;
  tbody.innerHTML = '<tr><td colspan="4" class="t3">加载中…</td></tr>';
  try {
    const resp = await api("/eval/cases");
    if (epoch !== _evalEpoch) return;
    const data = resp.data || resp;
    const cases = data.cases || [];
    if (!cases.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="t3">暂无用例</td></tr>';
      return;
    }
    tbody.innerHTML = cases.map(c => `<tr>
      <td class="mono fs-12">${esc(c.case_id)}</td>
      <td>${esc(c.question)}<div class="fs-12 t3">${esc((c.tags || []).join(" · "))}</div></td>
      <td class="fs-12">${esc((c.expected_sources || []).join(", "))}</td>
      <td><button type="button" class="btn btn--sm btn--destructive-tinted" data-action="eval-delete" data-id="${esc(c.case_id)}">删除</button></td>
    </tr>`).join("");
  } catch (e) {
    if (epoch !== _evalEpoch) return;
    tbody.innerHTML = `<tr><td colspan="4" class="t-danger">${esc(e.message)}</td></tr>`;
  }
}

async function saveEvalCase(btn) {
  const caseId = ($("#evalCaseId")?.value || "").trim();
  const question = ($("#evalQuestion")?.value || "").trim();
  if (!caseId || !question) { showToast("需要用例 ID 与问题", "warning"); return; }
  const split = (value) => String(value || "").split(/[,，]/).map(x => x.trim()).filter(Boolean);
  await withBusy(btn, "保存中…", async () => {
    try {
      await apiPost("/eval/cases/save", {
        case_id: caseId,
        question,
        scope_id: ($("#evalScope")?.value || "").trim(),
        persona_id: ($("#evalPersona")?.value || "").trim(),
        expected_sources: split($("#evalExpected")?.value),
        tags: split($("#evalTags")?.value),
      });
      showToast("评估用例已保存", "success");
      loadEvalCases();
    } catch (e) { showToast(e.message); }
  });
}

async function deleteEvalCase(caseId) {
  sandboxConfirm(`删除评估用例「${caseId}」？`, async () => {
    try {
      await apiPost("/eval/cases/delete", { case_id: caseId });
      loadEvalCases();
    } catch (e) { showToast(e.message); }
  }, true);
}

async function runEval(btn) {
  await withBusy(btn, "评估中…", async () => {
    try {
      const task = await apiPost("/eval/run_task", {
        include_llm_rerank: !!$("#evalUseLLM")?.checked,
      });
      showToastWithAction(task.reused ? "已有评估任务正在处理" : "评估任务已提交", "info",
        "查看进度", () => switchTab("tasks"));
    } catch (e) { showToast(e.message); }
  });
}

async function loadEvalSnapshots() {
  const epoch = ++_snapEpoch;
  const host = $("#evalSnapshotsBody");
  if (!host) return;
  try {
    const resp = await api("/eval/snapshots");
    if (epoch !== _snapEpoch) return;
    const data = resp.data || resp;
    const snapshots = data.snapshots || [];
    if (!snapshots.length) {
      host.innerHTML = '<div class="fs-13 t3">尚未运行评估。</div>';
      return;
    }
    host.innerHTML = snapshots.slice().reverse().map(s => {
      const m = s.metrics || {};
      const cfg = s.settings || {};
      const diffCases = s.diff && Array.isArray(s.diff.cases) ? s.diff.cases : [];
      const routeRows = Object.entries(EVAL_ROUTE_LABELS).map(([route, routeLabel]) => {
        const item = m[route] || {};
        const hitPct = item.hit_rate == null ? null : Math.round(item.hit_rate * 100);
        const hitCell = hitPct == null
          ? '<span class="t3">—</span>'
          : `<div class="ux-prog"><span class="ux-prog-track"><i class="${hitPct >= 70 ? "is-good" : ""}" style="width:${hitPct}%"></i></span><span class="ux-prog-label">${hitPct}%</span></div>`;
        const mrrCell = item.mrr == null ? "—" : Number(item.mrr).toFixed(3);
        return `<tr><td>${esc(routeLabel)}</td><td>${hitCell}</td><td class="mono fs-12">${esc(mrrCell)}</td></tr>`;
      }).join("");
      const diffBadges = diffCases.slice(0, 6).map(item => {
        const routes = Object.keys(item.routes || {}).map(route => EVAL_ROUTE_LABELS[route] || route);
        const label = item.change === "new" ? `${item.case_id} 新增`
          : item.change === "removed" ? `${item.case_id} 移除`
          : `${item.case_id}（${routes.join("/") || "变化"}）`;
        return `<span class="badge badge--yellow">${esc(label)}</span>`;
      }).join("");
      return `<div class="result-card">
        <div class="result-head mb-2">
          <span class="result-source">${esc(fmtTime(s.created_at))}</span>
          <span class="badge">${Number(s.case_count || 0)} 例</span>
          <span class="badge badge--off" title="最终注入 ${Number(cfg.top_k || 0)} 条 / 向量初筛 ${Number(cfg.dense_top_k || 0)} 条">初筛 ${Number(cfg.dense_top_k || 0)} → 注入 ${Number(cfg.top_k || 0)}</span>
          ${cfg.allow_llm_fallback ? '<span class="badge badge--accent">含模型重排</span>' : ""}
          ${diffCases.length ? `<span class="badge badge--orange">变化 ${diffCases.length} 例</span>` : ""}
        </div>
        <div class="table-wrap"><table class="data"><thead><tr><th>检索路径</th><th>命中率</th><th class="w-96" title="平均倒数排名 MRR，越接近 1 越靠前">排序分</th></tr></thead><tbody>${routeRows}</tbody></table></div>
        ${diffBadges ? `<div class="row-wrap mt-2">${diffBadges}</div>` : ""}
      </div>`;
    }).join("");
  } catch (e) {
    if (epoch !== _snapEpoch) return;
    host.innerHTML = `<div class="fs-13 t-danger">${esc(e.message)}</div>`;
  }
}
