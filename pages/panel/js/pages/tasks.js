/* M3 长任务面板：只轮询真实路由，离开页面即停止轮询。 */
import { api, apiPost } from "../api.js";
import { $, esc, formatSessionId, withBusy } from "../utils.js";
import { sandboxConfirm, showToast } from "../components/feedback.js";
import { fetchOriginRows, fillOriginSelect, originDisplayName, readSelectOrManual } from "../components/sessioncatalog.js";
import {
  labelOf, ORIGIN_KIND_LABELS, STORE_LABELS,
  TASK_ACTIVE_STATUSES, TASK_KIND_LABELS, TASK_STATUS_LABELS,
} from "../labels.js";
import { S } from "../state.js";
let timer = null, serial = 0, storageLoading = false;
let originCatalogLoaded = false, originCatalogLoading = false;
let _originRows = [];
const active = row => TASK_ACTIVE_STATUSES.includes(row.status);
const cardContent = (title, body) => `<div class="card-head"><h3>${esc(title)}</h3></div><div class="card-body"><div class="card-body-inner">${body}</div></div>`;

function _taskBadge(status) {
  const label = esc(labelOf(status, TASK_STATUS_LABELS));
  if (status === "running") return `<span class="badge badge--accent"><span class="dot dot--accent dot--pulse" aria-hidden="true"></span>${label}</span>`;
  if (status === "cancelling") return `<span class="badge badge--orange">${label}</span>`;
  if (status === "completed") return `<span class="badge badge--green">${label}</span>`;
  if (status === "failed") return `<span class="badge badge--red">${label}</span>`;
  if (status === "cancelled") return `<span class="badge badge--off">${label}</span>`;
  return `<span class="badge">${label}</span>`;
}

function _taskProgress(row) {
  const cur = Number(row.progress || 0);
  const total = row.total != null && Number(row.total) > 0 ? Number(row.total) : null;
  if (total != null) {
    const pct = Math.max(0, Math.min(100, Math.round((cur / total) * 100)));
    const done = row.status === "completed";
    const fail = row.status === "failed";
    const tone = fail ? "is-danger" : done ? "is-good" : "";
    return `<div class="ux-prog" title="${cur} / ${total}（${pct}%）"><span class="ux-prog-track"><i class="${tone}" style="width:${pct}%"></i></span><span class="ux-prog-label">${cur}/${total}</span></div>`;
  }
  if (active(row)) {
    return `<div class="ux-prog" title="总量计算中"><span class="ux-prog-track is-indeterminate"><i></i></span><span class="ux-prog-label">${cur > 0 ? cur : "处理中"}</span></div>`;
  }
  return cur > 0 ? `<span class="fs-12 t2">${cur} 项</span>` : '<span class="t3">—</span>';
}

function _personaLabel(pid) {
  if (!pid) return "默认角色卡";
  const card = (S._personas || []).find(p => p && p.id === pid);
  return card?.name ? card.name : pid;
}

async function refreshStorage() {
  if (storageLoading) return;
  storageLoading = true;
  const host = $("#tasks-storage"); host.setAttribute("aria-busy","true");
  try {
    const storage = await api("storage/status");
    const rows = Object.entries(storage.stores || {}).map(([name,s]) => {
      const ver = s.version ?? s.schema_version;
      const parts = [];
      if (ver != null) parts.push(`数据格式 v${ver}`);
      if (s.backup_verified) parts.push("备份已校验");
      if (!s.available && s.error) parts.push(s.error);
      const detail = parts.join(" · ") || "—";
      return `<div class="cfg-row"><div class="cfg-row-text"><span class="cfg-row-title">${esc(labelOf(name, STORE_LABELS, name))}</span><span class="row-desc">${esc(detail)}</span></div><div class="cfg-row-control"><span class="badge ${s.available ? "badge--green" : "badge--red"}">${s.available ? "正常" : "异常"}</span></div></div>`;
    }).join("");
    const pending=storage.pending_operations || [];
    const recovery=pending.length
      ? `<div class="note note--warn mt-3"><svg class="icon" aria-hidden="true"><use href="#i-warn"/></svg><span>有 ${pending.length} 项中断操作等待恢复，相关会话已暂缓写入。</span></div>` +
        `<ul class="task-recovery">${pending.map(r=>`<li title="${esc(r.operation_id)}">任务 #${esc(String(r.operation_id || "").slice(0,6))}（${esc(r.kind || "op")} · ${esc(r.phase || "")}）${r.failure_count ? `：重试失败 ${esc(String(r.failure_count))} 次` : ""}${r.error_class ? `<span class="t3" title="内部错误类型">（${esc(r.error_class)}）</span>` : ""} <button type="button" class="btn btn--sm btn--gray ml-2" data-action="operation-retry" data-id="${esc(r.operation_id)}">重试恢复</button></li>`).join("")}</ul>`
      : "";
    const roBanner = storage.state_read_only
      ? '<div class="note note--warn mt-3"><svg class="icon" aria-hidden="true"><use href="#i-warn"/></svg><span>会话状态当前为只读保护，暂不写入原文件。</span></div>'
      : "";
    host.innerHTML = cardContent("存储状态", rows + recovery + roBanner);
  } catch (error) { host.innerHTML = cardContent("存储状态", `<p class="row-desc">暂不可读：${esc(error.message)}</p>`); }
  finally { storageLoading = false; host.setAttribute("aria-busy","false"); }
}
async function ensureOriginCatalog(force = false) {
  if ((originCatalogLoaded && !force) || originCatalogLoading) return;
  originCatalogLoading = true;
  try {
    const rows = await fetchOriginRows();
    _originRows = rows;
    fillOriginSelect($("#scope-umo"), rows, { placeholder: "选择会话入口…" });
    originCatalogLoaded = true;
  } catch (_) {
    // 失败时保留手动输入路径，下次进入任务页再重试。
  } finally {
    originCatalogLoading = false;
  }
}
export async function loadTasks(forceOriginCatalog = false) {
  clearTimeout(timer);
  const id = ++serial;
  const host = $("#tasks-list"); host.setAttribute("aria-busy","true");
  try {
    // 存储锁等待不能挡住任务列表与取消按钮。
    refreshStorage();
    ensureOriginCatalog(forceOriginCatalog);
    const tasks = await api("tasks/list");
    if (id !== serial) return;
    const rows = tasks.items || [];
    host.innerHTML = cardContent("任务列表", `<div class="table-wrap"><table class="data" aria-label="后台任务"><thead><tr><th scope="col">任务</th><th scope="col">目标</th><th scope="col">状态</th><th scope="col">进度</th><th scope="col">结果</th><th scope="col">操作</th></tr></thead><tbody>${rows.length ? rows.map(row => {
      const result = row.result || {};
      const summary = Object.entries(result).filter(([key]) => ["processed","stored","imported","failed","duplicates"].includes(key)).map(([key,value]) => `${({processed:"处理",stored:"写入",imported:"新增",failed:"失败",duplicates:"重复"})[key]} ${typeof value === "boolean" ? Number(value) : value}`).join(" · ");
      const rawKey = String(row.key || "");
      const target = rawKey.includes("::") ? formatSessionId(rawKey) : (rawKey ? originDisplayName({ umo: rawKey }, rawKey) : "—");
      return `<tr><td title="任务 ID：${esc(row.task_id)}">${esc(labelOf(row.kind, TASK_KIND_LABELS, "后台处理"))}</td><td><span class="cell-truncate task-target" title="${esc(rawKey)}">${esc(target)}</span></td><td class="task-state">${_taskBadge(row.status)}</td><td>${_taskProgress(row)}</td><td><span class="cell-truncate task-result" title="${esc(summary || row.message || "")}">${esc(summary || row.message || "—")}</span></td><td>${active(row) && row.status !== "cancelling" ? `<button type="button" class="btn btn--sm btn--gray" data-action="tasks-cancel" data-task-id="${esc(row.task_id)}">取消</button>` : ""}</td></tr>`;
    }).join("") : '<tr><td colspan="6" class="t3 tc">暂无后台任务。发起记忆总结、知识页刷新或检索评估后会在此显示进度。<div class="mt-2"><button type="button" class="btn btn--sm btn--gray" data-action="tab" data-tab="memory">前往动态记忆</button></div></td></tr>'}</tbody></table></div>`);
    if (rows.some(active)) timer = setTimeout(() => {
      if (document.querySelector("#pane-tasks")?.classList.contains("is-active") && !document.hidden) loadTasks();
    }, 1500);
  } catch (error) {
    if (id === serial) host.innerHTML = cardContent("任务列表", `<p class="row-desc">任务查询失败：${esc(error.message)}</p>`);
  } finally { if (id===serial) host.setAttribute("aria-busy","false"); }
}
export function cancelTask(taskId) {
  sandboxConfirm("当前步骤结束后停止，已写入的结果会保留。", async () => {
    try { await apiPost("tasks/cancel",{task_id:taskId}); await loadTasks(); }
    catch (error) { showToast(error.message); }
  }, false, "", { title: "取消后台任务", okText: "确认取消" });
}
export async function retryOperation(opId, btn) {
  if (!opId) return;
  return withBusy(btn, "重试中…", async () => {
    try {
      await apiPost("operations/retry", { operation_id: opId });
      showToast("中断操作已恢复完成", "success");
      await loadTasks();
    } catch (error) {
      showToast(`重试恢复失败：${error.message}`, "error");
      await refreshStorage();
    }
  });
}
export async function inspectScope() {
  const umo = readSelectOrManual($("#scope-umo"), $("#scope-umo-manual"));
  const persona = $("#scope-persona").value.trim();
  if (!umo) { showToast("请选择会话入口", "warning"); return; }
  const query = new URLSearchParams({umo});
  if (persona) query.set("persona_id",persona);
  const box = $("#scope-result");
  try {
    const res = await api("scope/resolve?" + query);
    const id = res?.identity || {};
    const isGroup = String(id.scope_id || "").startsWith("scope:");
    const matchedOrigin = _originRows.find(o => o.umo === id.origin_umo || o.umo === umo);
    const entryName = originDisplayName(matchedOrigin || { umo: id.origin_umo || umo });
    const vars = res?.session_vars && typeof res.session_vars === "object" ? Object.entries(res.session_vars) : [];
    const kindLabel = labelOf(id.message_type, ORIGIN_KIND_LABELS, id.message_type || "—");
    const personaText = _personaLabel(id.persona_id || res?.selected_persona_id);
    const selectedText = _personaLabel(res?.selected_persona_id);
    const overrideNote = persona && persona !== res?.selected_persona_id
      ? ` <span class="badge badge--orange">指定查询</span>`
      : "";
    box.innerHTML = `
      <div class="ux-diag-card">
        <div class="ux-diag-head">
          <span class="badge ${isGroup ? "badge--accent" : "badge--green"}">${isGroup ? "会话组共享" : "独立会话"}</span>
          <strong class="fs-13">${esc(entryName)}</strong>
          ${id.scope_revision ? `<span class="fs-12 t3">修订 v${esc(String(id.scope_revision))}</span>` : ""}
        </div>
        <dl class="ux-kv-grid">
          <div><dt>当前角色卡</dt><dd>${esc(personaText)}${overrideNote}</dd></div>
          <div><dt>入口默认角色</dt><dd>${esc(selectedText)}</dd></div>
          <div><dt>入口类型</dt><dd>${esc(kindLabel)}${id.platform_instance_id ? ` · ${esc(id.platform_instance_id)}` : ""}</dd></div>
          <div><dt>记忆归属</dt><dd title="${esc(res?.memory_session_id || "")}">${esc(formatSessionId(res?.memory_session_id || ""))}</dd></div>
        </dl>
        <div class="ux-diag-vars">
          <div class="fs-12 t2 mb-1">当前状态变量（${vars.length}）</div>
          ${vars.length
            ? `<div class="row-wrap">${vars.map(([k, v]) => `<span class="badge">${esc(k)}：<b>${esc(String(v))}</b></span>`).join("")}</div>`
            : '<span class="fs-12 t3">暂无已记录变量</span>'}
        </div>
        <details class="advanced-field mt-3">
          <summary>查看原始 JSON</summary>
          <pre class="mono fs-12 scroll-x ux-raw-pre">${esc(JSON.stringify(res, null, 2))}</pre>
        </details>
      </div>`;
  } catch (error) {
    box.innerHTML = `<div class="note note--danger mt-2"><svg class="icon" aria-hidden="true"><use href="#i-x-circle"/></svg><span>查询失败：${esc(error.message)}</span></div>`;
  }
}
